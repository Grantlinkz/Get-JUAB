"""Local desktop helper to capture and atomically save Playwright `storage_state` sessions."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import Any, Literal

AuthPlatform = Literal["wellfound", "indeed", "myjobmag", "jobberman"]

_LOGIN_URLS: dict[AuthPlatform, str] = {
    "wellfound": "https://wellfound.com/login",
    "indeed": "https://secure.indeed.com/auth",
    "myjobmag": "https://www.myjobmag.com/login",
    "jobberman": "https://www.jobberman.com/login",
}

logger = logging.getLogger("juab_playwright.auth_refresh")


def _configure_logging() -> None:
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False


def get_login_url(platform: AuthPlatform) -> str:
    """Return the interactive login URL for the requested platform."""
    return _LOGIN_URLS[platform]


def get_session_state_path(platform: AuthPlatform, sessions_dir: Path) -> Path:
    """Return the canonical `<platform>_state.json` path inside `sessions_dir`."""
    return sessions_dir / f"{platform}_state.json"


def atomic_write_storage_state(state_data: dict[str, Any], target_path: Path) -> Path:
    """Atomically write Playwright `storage_state` JSON with `0600` permissions."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(state_data, indent=2, sort_keys=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target_path.name}.",
        suffix=".tmp",
        dir=target_path.parent,
    )
    tmp_path = Path(tmp_name)
    try:
        with suppress(OSError):
            os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
        os.replace(tmp_path, target_path)
        with suppress(OSError):
            os.chmod(target_path, 0o600)
    except BaseException:
        with suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise
    return target_path


async def refresh_auth_session(
    platform: AuthPlatform,
    *,
    sessions_dir: Path = Path("playwright_sessions"),
    browser_launcher: Any = None,
    wait_for_user: bool = True,
) -> Path:
    """Open a visible Chromium window for manual login/2FA/CAPTCHA and save `storage_state`."""
    _configure_logging()
    login_url = get_login_url(platform)
    target_path = get_session_state_path(platform, sessions_dir)

    if browser_launcher is not None:
        state_data = await browser_launcher(login_url)
        return atomic_write_storage_state(state_data, target_path)

    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=False)
        context = await browser.new_context()
        try:
            page = await context.new_page()
            await page.goto(login_url, wait_until="domcontentloaded")
            sys.stdout.write(
                f"Opened {login_url} in Chromium.\n"
                "Complete login / 2FA / CAPTCHA manually in the browser window, "
                "then press Enter here to save storage_state...\n"
            )
            sys.stdout.flush()
            if wait_for_user:
                await asyncio.to_thread(input)
            state_data = await context.storage_state()
            saved = atomic_write_storage_state(dict(state_data), target_path)
            logger.info("Saved %s storage_state to %s", platform, saved)
            return saved
        finally:
            await context.close()
            await browser.close()


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for `python -m playwright_runner.auth_refresh`."""
    parser = argparse.ArgumentParser(
        description="Manually refresh Playwright storage_state for Wellfound or Indeed."
    )
    parser.add_argument(
        "--platform",
        required=True,
        choices=["wellfound", "indeed", "myjobmag", "jobberman"],
        help="Target platform to authenticate.",
    )
    parser.add_argument(
        "--sessions-dir",
        type=Path,
        default=Path("playwright_sessions"),
        help="Directory to store <platform>_state.json (default: playwright_sessions).",
    )
    args = parser.parse_args(argv)
    saved_path = asyncio.run(refresh_auth_session(args.platform, sessions_dir=args.sessions_dir))
    sys.stdout.write(
        f"Session saved to {saved_path}.\n"
        f"Sync to VPS with: scp {saved_path} <vps-user>@<vps-host>:~/get-juab/playwright_sessions/\n"
    )
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
