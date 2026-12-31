"""Deterministic Telegram group-chat job ingestion (`tier_c` / Safe Bot)."""

from __future__ import annotations

import re
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4

import httpx
from pydantic import TypeAdapter
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import Settings, get_settings
from src.core.db import TelegramIngestCursorRow, TelegramSeenMessageRow
from src.core.logging import get_logger
from src.core.schemas.domain import JobSpec, JobState
from src.ingestion.health import ConnectorHealthMonitor
from src.intelligence.sanitizer import sanitize_text
from src.queue.employer import canonicalize_url, extract_employer_entity, infer_ats_platform

logger = get_logger(__name__)

_ANY_URL_ADAPTER = TypeAdapter(str)
_URL_RE = re.compile(r"https?://[^\s<>\"'\)\]]+", re.IGNORECASE)
_MAILTO_RE = re.compile(r"mailto:([A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,})", re.IGNORECASE)
_EMAIL_RE = re.compile(r"\b([A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,})\b")

_TELEGRAM_HOSTS: frozenset[str] = frozenset({"t.me", "telegram.me", "telegram.dog"})
_FREEMAIL_DOMAINS: frozenset[str] = frozenset(
    {
        "gmail.com",
        "yahoo.com",
        "outlook.com",
        "hotmail.com",
        "icloud.com",
        "proton.me",
        "protonmail.com",
    }
)

_COMPANY_LINE_RE = re.compile(r"^\s*(?:company|employer|org|organization)\s*:\s*(.+)$", re.I)
_ROLE_LINE_RE = re.compile(r"^\s*(?:role|position|title|job\s*title)\s*:\s*(.+)$", re.I)
_HIRING_RE = re.compile(
    r"^\s*([A-Z][A-Za-z0-9&.,' \-]{1,60}?)\s+(?:is\s+hiring|is\s+looking\s+for)\s+(?:(?:an|a)\s+)?(.+?)(?:[!.]|$)",
    re.IGNORECASE,
)


def is_synthetic_telegram_permalink(url: str) -> bool:
    """Return True when `url` is a Telegram permalink (`t.me` / `telegram.me`)."""
    host = urlparse(url.strip()).netloc.lower().split(":")[0]
    return host in _TELEGRAM_HOSTS or any(host.endswith(f".{h}") for h in _TELEGRAM_HOSTS)


def _is_telegram_host(url: str) -> bool:
    return is_synthetic_telegram_permalink(url)


def _build_telegram_permalink(
    chat: Mapping[str, Any],
    message_id: int | str,
) -> str:
    username = str(chat.get("username") or "").strip().lstrip("@")
    if username:
        return f"https://t.me/{username}/{message_id}"
    raw_chat_id = str(chat.get("id") or "0").strip()
    numeric_str = raw_chat_id.lstrip("-")
    if raw_chat_id.startswith("-100") and len(raw_chat_id) > 4:
        numeric_str = raw_chat_id[4:]
    return f"https://t.me/c/{numeric_str or '0'}/{message_id}"


def _extract_urls_and_emails(message: Mapping[str, Any], text: str) -> tuple[list[str], list[str]]:
    raw_urls: list[str] = list(_URL_RE.findall(text))
    emails: list[str] = []

    for match in _MAILTO_RE.findall(text):
        cleaned_email = match.strip().lower()
        if cleaned_email not in emails:
            emails.append(cleaned_email)

    entities = message.get("entities") or message.get("caption_entities") or []
    if isinstance(entities, Sequence):
        for ent in entities:
            if not isinstance(ent, Mapping):
                continue
            if ent.get("type") == "text_link":
                ent_url = str(ent.get("url") or "").strip()
                if ent_url.lower().startswith("mailto:"):
                    addr = ent_url[7:].split("?", 1)[0].strip().lower()
                    if _EMAIL_RE.fullmatch(addr) and addr not in emails:
                        emails.append(addr)
                elif ent_url.lower().startswith(("http://", "https://")):
                    raw_urls.append(ent_url)

    for match in _EMAIL_RE.findall(text):
        cleaned_email = match.strip().lower()
        if cleaned_email not in emails:
            emails.append(cleaned_email)

    canonical_urls: list[str] = []
    seen_urls: set[str] = set()
    for raw_url in raw_urls:
        cleaned = raw_url.rstrip(".,;:!?")
        try:
            canon = canonicalize_url(cleaned)
        except ValueError:
            continue
        if canon not in seen_urls and not _is_telegram_host(canon):
            seen_urls.add(canon)
            canonical_urls.append(canon)

    return canonical_urls, emails


def _infer_company_and_role(
    text: str,
    *,
    canonical_url: str,
    recipient_email: str | None,
) -> tuple[str, str]:
    company = ""
    role = ""

    for raw_line in text.splitlines():
        line = sanitize_text(raw_line)
        if not line:
            continue
        if not company:
            m_comp = _COMPANY_LINE_RE.match(line)
            if m_comp:
                company = m_comp.group(1).strip()
                continue
        if not role:
            m_role = _ROLE_LINE_RE.match(line)
            if m_role:
                role = m_role.group(1).strip()
                continue
        if not company and not role:
            m_hire = _HIRING_RE.match(line)
            if m_hire:
                company = m_hire.group(1).strip()
                role = m_hire.group(2).strip()
                continue
        if not company and not role:
            for sep in (" @ ", " at ", " - ", " | "):
                if sep in line and len(line) <= 120:
                    left, right = line.split(sep, 1)
                    left_s, right_s = left.strip(), right.strip()
                    if left_s and right_s:
                        if sep in (" @ ", " at "):
                            role = role or left_s
                            company = company or right_s
                        else:
                            company = company or left_s
                            role = role or right_s
                        break

    if not company:
        if not is_synthetic_telegram_permalink(canonical_url):
            host = urlparse(canonical_url).netloc.lower().split(":")[0]
            if host.startswith("www."):
                host = host[4:]
            if host and infer_ats_platform(canonical_url) is None:
                company = host
        elif recipient_email and "@" in recipient_email:
            domain = recipient_email.split("@", 1)[1].lower()
            if domain not in _FREEMAIL_DOMAINS:
                company = domain

    if not role:
        for raw_line in text.splitlines():
            cleaned = sanitize_text(raw_line)
            if cleaned and not cleaned.lower().startswith(("http://", "https://")):
                role = cleaned[:100]
                break

    return (company or "Unknown")[:255], (role or "Software Engineer")[:255]


class TelegramJobParser:
    """100% deterministic parser converting Telegram messages into `JobSpec` leads."""

    def parse_message(
        self,
        message: Mapping[str, Any],
        *,
        trace_id: str | None = None,
    ) -> JobSpec | None:
        """Parse a Telegram `Message` dict into a `JobSpec`, or `None` for chatter."""
        raw_text = str(message.get("text") or message.get("caption") or "")
        raw_chat = message.get("chat")
        chat: Mapping[str, Any] = raw_chat if isinstance(raw_chat, Mapping) else {}
        chat_id = str(chat.get("id") or "0")
        message_id = str(message.get("message_id") or "0")

        urls, emails = _extract_urls_and_emails(message, raw_text)
        if not urls and not emails:
            logger.debug(
                "telegram_chatter_skipped",
                connector="telegram_group",
                chat_id=chat_id,
                message_id=message_id,
                stage="ingestion_tier_c",
            )
            return None

        selected_url: str
        if urls:
            ats_urls = [u for u in urls if infer_ats_platform(u) is not None]
            selected_url = ats_urls[0] if ats_urls else urls[0]
        else:
            selected_url = canonicalize_url(_build_telegram_permalink(chat, message_id))

        recipient_email = emails[0] if emails else None
        sanitized_desc = sanitize_text(raw_text) or "Telegram job lead"
        company, role_title = _infer_company_and_role(
            raw_text,
            canonical_url=selected_url,
            recipient_email=recipient_email,
        )

        employer = extract_employer_entity(company, selected_url)
        if is_synthetic_telegram_permalink(selected_url) and employer == "unknown":
            if recipient_email and "@" in recipient_email:
                domain = recipient_email.split("@", 1)[1].lower()
                employer = (
                    f"tg-{chat_id.lstrip('-')}-{message_id}"
                    if domain in _FREEMAIL_DOMAINS
                    else domain
                )
            else:
                employer = f"tg-{chat_id.lstrip('-')}-{message_id}"

        raw_ts = message.get("date")
        discovered_at = (
            datetime.fromtimestamp(int(raw_ts), tz=UTC)
            if isinstance(raw_ts, (int, float))
            else datetime.now(UTC)
        )

        return JobSpec(
            job_id=uuid4(),
            source_tier="tier_c",
            connector="telegram_group",
            canonical_url=_ANY_URL_ADAPTER.validate_python(selected_url),  # type: ignore[arg-type]
            ats_req_id=None,
            company_name=company,
            employer_entity=employer[:255],
            role_title=role_title,
            raw_description_sanitized=sanitized_desc,
            recipient_email=recipient_email,
            state=JobState.DISCOVERED,
            discovered_at=discovered_at,
            trace_id=trace_id or f"ingest-tg-{uuid4().hex[:12]}",
        )


def _parse_allowlist(raw: str) -> set[str]:
    items: set[str] = set()
    for part in raw.split(","):
        cleaned = part.strip().lstrip("@").lower()
        if cleaned:
            items.add(cleaned)
    return items


class TelegramBotIngestor:
    """Safe Bot API (`getUpdates` & Tailscale webhook) ingestor for `tier_c` job leads."""

    _GLOBAL_OFFSET_KEY = "__bot_updates__"

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        client: httpx.AsyncClient | None = None,
        health_monitor: ConnectorHealthMonitor | None = None,
        parser: TelegramJobParser | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._client = client
        self._health_monitor = health_monitor
        self._parser = parser or TelegramJobParser()

    def _effective_token(self) -> str:
        return (
            self._settings.TELEGRAM_INGEST_BOT_TOKEN.strip()
            or self._settings.TELEGRAM_BOT_TOKEN.strip()
        )

    def is_authorized_message(self, message: Mapping[str, Any]) -> bool:
        """Fail-closed allowlist check against chat IDs/usernames and sender IDs."""
        allowed_chats = _parse_allowlist(self._settings.TELEGRAM_INGEST_CHAT_IDS)
        allowed_senders = _parse_allowlist(self._settings.TELEGRAM_ALLOWED_SENDER_IDS)
        if not allowed_chats and not allowed_senders:
            return False

        raw_chat = message.get("chat")
        chat: Mapping[str, Any] = raw_chat if isinstance(raw_chat, Mapping) else {}
        chat_id = str(chat.get("id") or "").strip().lower()
        chat_username = str(chat.get("username") or "").strip().lstrip("@").lower()
        chat_type = str(chat.get("type") or "").strip().lower()

        raw_sender = message.get("from")
        sender: Mapping[str, Any] = raw_sender if isinstance(raw_sender, Mapping) else {}
        sender_id = str(sender.get("id") or "").strip().lower()
        sender_username = str(sender.get("username") or "").strip().lstrip("@").lower()

        chat_ok = bool(allowed_chats) and (
            chat_id in allowed_chats or (bool(chat_username) and chat_username in allowed_chats)
        )
        sender_ok = bool(allowed_senders) and (
            sender_id in allowed_senders
            or (bool(sender_username) and sender_username in allowed_senders)
        )

        if chat_type == "private":
            return sender_ok
        if allowed_chats and allowed_senders:
            return chat_ok or sender_ok
        if allowed_chats:
            return chat_ok
        return sender_ok

    async def process_updates(
        self,
        session: AsyncSession,
        updates: Sequence[Mapping[str, Any]],
        *,
        trace_id: str | None = None,
    ) -> list[JobSpec]:
        """Filter, deduplicate by seen-message identity, and parse Telegram `Update` dicts."""
        specs: list[JobSpec] = []
        max_update_id: int | None = None
        chat_cursors: dict[str, int] = {}
        seen_in_batch: set[tuple[str, int]] = set()
        now = datetime.now(UTC)

        for upd in updates:
            raw_uid = upd.get("update_id")
            if isinstance(raw_uid, int):
                max_update_id = raw_uid if max_update_id is None else max(max_update_id, raw_uid)

            msg = upd.get("message") or upd.get("channel_post")
            if not isinstance(msg, Mapping):
                continue

            if not self.is_authorized_message(msg):
                logger.warning(
                    "telegram_ingest_unauthorized_dropped",
                    connector="telegram_group",
                    stage="ingestion_tier_c",
                )
                continue

            raw_chat = msg.get("chat")
            chat: Mapping[str, Any] = raw_chat if isinstance(raw_chat, Mapping) else {}
            chat_id = str(chat.get("id") or "0")
            raw_mid = msg.get("message_id")
            msg_id = raw_mid if isinstance(raw_mid, int) and not isinstance(raw_mid, bool) else 0

            if msg_id > 0:
                key = (chat_id, msg_id)
                if key in seen_in_batch:
                    continue
                seen_row = (
                    await session.execute(
                        select(TelegramSeenMessageRow).where(
                            TelegramSeenMessageRow.chat_id == chat_id,
                            TelegramSeenMessageRow.message_id == msg_id,
                        )
                    )
                ).scalar_one_or_none()
                if seen_row is not None:
                    continue
                seen_in_batch.add(key)
                session.add(
                    TelegramSeenMessageRow(
                        chat_id=chat_id,
                        message_id=msg_id,
                        seen_at=now,
                    )
                )
                if chat_id not in chat_cursors:
                    cursor_row = (
                        await session.execute(
                            select(TelegramIngestCursorRow).where(
                                TelegramIngestCursorRow.chat_id == chat_id
                            )
                        )
                    ).scalar_one_or_none()
                    chat_cursors[chat_id] = (
                        cursor_row.last_message_id if cursor_row is not None else 0
                    )
                if msg_id > chat_cursors[chat_id]:
                    chat_cursors[chat_id] = msg_id

            spec = self._parser.parse_message(msg, trace_id=trace_id)
            if spec is not None:
                specs.append(spec)
        for chat_id, last_mid in chat_cursors.items():
            row = (
                await session.execute(
                    select(TelegramIngestCursorRow).where(
                        TelegramIngestCursorRow.chat_id == chat_id
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                session.add(
                    TelegramIngestCursorRow(
                        chat_id=chat_id,
                        last_message_id=last_mid,
                        update_offset=0,
                        updated_at=now,
                    )
                )
            elif last_mid > row.last_message_id:
                row.last_message_id = last_mid
                row.updated_at = now

        if max_update_id is not None:
            global_row = (
                await session.execute(
                    select(TelegramIngestCursorRow).where(
                        TelegramIngestCursorRow.chat_id == self._GLOBAL_OFFSET_KEY
                    )
                )
            ).scalar_one_or_none()
            next_offset = max_update_id + 1
            if global_row is None:
                session.add(
                    TelegramIngestCursorRow(
                        chat_id=self._GLOBAL_OFFSET_KEY,
                        last_message_id=0,
                        update_offset=next_offset,
                        updated_at=now,
                    )
                )
            elif next_offset > global_row.update_offset:
                global_row.update_offset = next_offset
                global_row.updated_at = now

        return specs

    async def fetch_updates(
        self,
        session: AsyncSession,
        *,
        trace_id: str | None = None,
    ) -> list[JobSpec]:
        """Poll Bot API `getUpdates` using persisted `update_offset`."""
        if not self._settings.TELEGRAM_INGEST_ENABLED:
            return []

        token = self._effective_token()
        if not token:
            logger.warning(
                "telegram_ingest_missing_token",
                connector="telegram_group",
                stage="ingestion_tier_c",
            )
            return []

        allowed_chats = _parse_allowlist(self._settings.TELEGRAM_INGEST_CHAT_IDS)
        allowed_senders = _parse_allowlist(self._settings.TELEGRAM_ALLOWED_SENDER_IDS)
        if not allowed_chats and not allowed_senders:
            logger.warning(
                "telegram_ingest_allowlist_empty",
                connector="telegram_group",
                stage="ingestion_tier_c",
            )
            return []

        offset_row = (
            await session.execute(
                select(TelegramIngestCursorRow).where(
                    TelegramIngestCursorRow.chat_id == self._GLOBAL_OFFSET_KEY
                )
            )
        ).scalar_one_or_none()
        offset = offset_row.update_offset if offset_row is not None else 0

        url = f"https://api.telegram.org/bot{token}/getUpdates"
        params: dict[str, Any] = {"timeout": 0}
        if offset > 0:
            params["offset"] = offset

        start = time.monotonic()
        try:
            if self._client is not None:
                resp = await self._client.get(url, params=params, timeout=15.0)
            else:
                async with httpx.AsyncClient(timeout=15.0) as client:
                    resp = await client.get(url, params=params)
            resp.raise_for_status()
            payload = resp.json()
        except Exception as exc:
            latency_ms = (time.monotonic() - start) * 1000.0
            if self._health_monitor is not None:
                self._health_monitor.record_fetch(
                    "telegram_group",
                    status="http_error",
                    yielded=0,
                    latency_ms=latency_ms,
                )
            logger.warning(
                "telegram_ingest_poll_failed",
                connector="telegram_group",
                error_type=type(exc).__name__,
                stage="ingestion_tier_c",
            )
            return []

        latency_ms = (time.monotonic() - start) * 1000.0
        raw_updates = payload.get("result") if isinstance(payload, Mapping) else None
        updates: list[Any] = raw_updates if isinstance(raw_updates, list) else []

        specs = await self.process_updates(session, updates, trace_id=trace_id)
        if self._health_monitor is not None:
            self._health_monitor.record_fetch(
                "telegram_group",
                status="ok" if specs else "empty",
                yielded=len(specs),
                unique_yielded=len(specs),
                latency_ms=latency_ms,
            )
        return specs
