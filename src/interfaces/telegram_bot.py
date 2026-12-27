"""PII-free, volume-capped (<= 12/day candidate-local) Telegram summary bot for Get JUAB."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone, tzinfo
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import Settings, get_settings
from src.core.db import TelegramInterruptLogRow
from src.core.logging import get_logger, redact_value
from src.core.schemas.domain import JobState

logger = get_logger(__name__)

try:
    LAGOS_TZ: tzinfo = ZoneInfo("Africa/Lagos")
except ZoneInfoNotFoundError:
    LAGOS_TZ = timezone(timedelta(hours=1), name="Africa/Lagos")

HIGH_PRIORITY_STATES: frozenset[JobState] = frozenset(
    {
        JobState.CAPTCHA_PAUSED,
        JobState.SUBMIT_UNKNOWN,
        JobState.PAUSED_QUESTION,
    }
)

DIGEST_STATES: frozenset[JobState] = frozenset(
    {
        JobState.AWAITING_APPROVAL,
        JobState.GEO_REVIEW,
        JobState.NO_CHANNEL,
    }
)


@dataclass(frozen=True, slots=True)
class TelegramLeadSummary:
    """Strictly PII-free lead summary permitted in Telegram notifications."""

    job_id: UUID
    role_title: str
    company_name: str
    state: JobState
    matched_profile_id: UUID | None = None
    matched_profile_name: str | None = None
    matched_keywords: tuple[str, ...] = ()


def get_candidate_tz(timezone_name: str = "Africa/Lagos") -> tzinfo:
    """Resolve an IANA timezone name to a `tzinfo`, falling back safely if tzdata is absent."""
    try:
        return ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        if timezone_name == "Africa/Lagos":
            return timezone(timedelta(hours=1), name="Africa/Lagos")
        logger.warning(
            "candidate_timezone_fallback_to_utc",
            timezone=timezone_name,
            stage="telegram_notify",
        )
        return UTC


def current_local_date(
    timezone_name: str = "Africa/Lagos",
    now: datetime | None = None,
) -> date:
    """Return current calendar date in the configured candidate IANA timezone."""
    reference = now or datetime.now(UTC)
    return reference.astimezone(get_candidate_tz(timezone_name)).date()


def current_lagos_date(now: datetime | None = None) -> date:
    """Return current calendar date in `Africa/Lagos` (deprecated; use `current_local_date`)."""
    return current_local_date("Africa/Lagos", now=now)


def _sanitize_label(text: str) -> str:
    return str(redact_value(text)).strip()


def format_high_priority_alert(lead: TelegramLeadSummary, web_base_url: str) -> str:
    """Format a PII-free high-priority alert with Tailscale-only deep link."""
    base = web_base_url.rstrip("/")
    role = _sanitize_label(lead.role_title)
    company = _sanitize_label(lead.company_name)
    if lead.matched_profile_id is not None:
        profile_line = f"\nProfile ID: {lead.matched_profile_id}"
    elif lead.matched_profile_name:
        profile_line = "\nProfile: matched"
    else:
        profile_line = ""
    kw_line = (
        f"\nKeywords: {', '.join(_sanitize_label(k) for k in lead.matched_keywords[:5])}"
        if lead.matched_keywords
        else ""
    )
    return (
        f"[ACTION REQUIRED: {lead.state.value}]\n"
        f"Job ID: {lead.job_id}\n"
        f"Role: {role}\n"
        f"Company: {company}{profile_line}{kw_line}\n"
        f"Review: {base}/leads/{lead.job_id}"
    )


def format_digest_summary(leads: Sequence[TelegramLeadSummary], web_base_url: str) -> str:
    """Format a PII-free batched digest summary for `AWAITING_APPROVAL` / `GEO_REVIEW` / `NO_CHANNEL`."""
    base = web_base_url.rstrip("/")
    lines = [f"[GET JUAB DIGEST] {len(leads)} lead(s) awaiting review:"]
    for lead in leads:
        role = _sanitize_label(lead.role_title)
        company = _sanitize_label(lead.company_name)
        suffix = ""
        if lead.matched_profile_id is not None:
            suffix += f" [Profile ID: {lead.matched_profile_id}]"
        elif lead.matched_profile_name:
            suffix += " [Profile: matched]"
        if lead.matched_keywords:
            kws = ", ".join(_sanitize_label(k) for k in lead.matched_keywords[:4])
            suffix += f" [KW: {kws}]"
        lines.append(
            f"- [{lead.state.value}] {role} @ {company}{suffix} ({lead.job_id}) -> {base}/leads/{lead.job_id}"
        )
    return "\n".join(lines)


class TelegramSummaryBot:
    """Async Telegram Bot API client enforcing PII-free messages and <= 12/day local-date cap."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._external_client = client

    async def get_daily_interrupt_count(
        self,
        session: AsyncSession,
        *,
        local_day: date | None = None,
        lagos_day: date | None = None,
    ) -> int:
        """Return number of Telegram interrupts sent on `local_day` in `CANDIDATE_TIMEZONE`."""
        day = local_day or lagos_day or current_local_date(self._settings.CANDIDATE_TIMEZONE)
        stmt = (
            select(func.count())
            .select_from(TelegramInterruptLogRow)
            .where(TelegramInterruptLogRow.local_date == day)
        )
        return int((await session.execute(stmt)).scalar_one())

    async def _post_telegram_message(self, text: str) -> bool:
        token = self._settings.TELEGRAM_BOT_TOKEN.strip()
        chat_id = self._settings.TELEGRAM_CHAT_ID.strip()
        if not token or not chat_id:
            logger.info("telegram_not_configured_skipping_send", stage="telegram_notify")
            return False

        url = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = {
            "chat_id": chat_id,
            "text": text,
            "disable_web_page_preview": True,
        }
        try:
            if self._external_client is not None:
                resp = await self._external_client.post(url, json=payload, timeout=10.0)
            else:
                async with httpx.AsyncClient(timeout=10.0) as local:
                    resp = await local.post(url, json=payload)
            resp.raise_for_status()
            return True
        except Exception as exc:
            logger.warning(
                "telegram_send_failed",
                error_type=type(exc).__name__,
                stage="telegram_notify",
            )
            return False

    async def send_high_priority_alert(
        self,
        session: AsyncSession,
        lead: TelegramLeadSummary,
        *,
        now: datetime | None = None,
    ) -> bool:
        """Send an immediate high-priority alert if under the daily candidate-local interrupt cap."""
        if lead.state not in HIGH_PRIORITY_STATES:
            raise ValueError(f"State {lead.state.value} is not a high-priority Telegram state")

        day = current_local_date(self._settings.CANDIDATE_TIMEZONE, now)
        sent_today = await self.get_daily_interrupt_count(session, local_day=day)
        if sent_today >= self._settings.HITL_MAX_DAILY_INTERRUPTS:
            logger.warning(
                "telegram_daily_interrupt_cap_reached",
                local_date=day.isoformat(),
                candidate_timezone=self._settings.CANDIDATE_TIMEZONE,
                sent_today=sent_today,
                cap=self._settings.HITL_MAX_DAILY_INTERRUPTS,
                job_id=str(lead.job_id),
                stage="telegram_notify",
            )
            return False

        message = format_high_priority_alert(lead, self._settings.JUAB_WEB_BASE_URL)
        delivered = await self._post_telegram_message(message)
        if not delivered:
            return False

        session.add(
            TelegramInterruptLogRow(
                interrupt_id=uuid4(),
                local_date=day,
                job_id=lead.job_id,
                priority="high",
                message_kind=lead.state.value,
                sent_at=now or datetime.now(UTC),
            )
        )
        await session.flush()
        return True

    async def send_digest(
        self,
        session: AsyncSession,
        leads: Sequence[TelegramLeadSummary],
        *,
        now: datetime | None = None,
    ) -> bool:
        """Send a batched PII-free digest summary for `AWAITING_APPROVAL` / `GEO_REVIEW`."""
        if not leads:
            return False

        day = current_local_date(self._settings.CANDIDATE_TIMEZONE, now)
        sent_today = await self.get_daily_interrupt_count(session, local_day=day)
        if sent_today >= self._settings.HITL_MAX_DAILY_INTERRUPTS:
            logger.warning(
                "telegram_daily_interrupt_cap_reached",
                local_date=day.isoformat(),
                candidate_timezone=self._settings.CANDIDATE_TIMEZONE,
                sent_today=sent_today,
                cap=self._settings.HITL_MAX_DAILY_INTERRUPTS,
                stage="telegram_notify",
            )
            return False

        message = format_digest_summary(leads, self._settings.JUAB_WEB_BASE_URL)
        delivered = await self._post_telegram_message(message)
        if not delivered:
            return False

        session.add(
            TelegramInterruptLogRow(
                interrupt_id=uuid4(),
                local_date=day,
                job_id=leads[0].job_id,
                priority="digest",
                message_kind="HITL_DIGEST",
                sent_at=now or datetime.now(UTC),
            )
        )
        await session.flush()
        return True
