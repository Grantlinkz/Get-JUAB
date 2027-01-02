"""Tailscale-only ingestion endpoints (Telegram Bot API Update webhook)."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.core.config import Settings, get_settings
from src.ingestion.telegram_ingestion import TelegramBotIngestor
from src.worker import enqueue_telegram_pending_leads, ingest_single_job_spec

router = APIRouter(prefix="/v1/ingest", tags=["ingest"])


class TelegramUpdatePayload(BaseModel):
    """Telegram Bot API `Update` payload."""

    model_config = ConfigDict(extra="allow")

    update_id: int | None = None
    message: dict[str, Any] | None = None
    channel_post: dict[str, Any] | None = None


class TelegramIngestResponse(BaseModel):
    """Response for `POST /v1/ingest/telegram`."""

    model_config = ConfigDict(extra="forbid")

    parsed: int
    accepted: int


def _get_session_factory(request: Request) -> async_sessionmaker[AsyncSession]:
    sf: async_sessionmaker[AsyncSession] | None = getattr(
        request.app.state, "session_factory", None
    )
    if sf is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database session factory is unavailable",
        )
    return sf


@router.post("/telegram", response_model=TelegramIngestResponse)
async def ingest_telegram_update(
    request: Request,
    body: TelegramUpdatePayload,
) -> TelegramIngestResponse:
    """Ingest a Telegram Bot API `Update` payload into `tier_c` discovery."""
    cfg: Settings = getattr(request.app.state, "settings", None) or get_settings()
    if not cfg.TELEGRAM_INGEST_ENABLED:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Telegram ingestion is disabled",
        )

    sf = _get_session_factory(request)
    trace_id = getattr(request.state, "trace_id", None) or f"ingest-tg-{uuid4().hex[:12]}"
    ingestor = TelegramBotIngestor(settings=cfg)

    async with sf() as session, session.begin():
        specs = await ingestor.process_updates(
            session,
            [body.model_dump(exclude_none=True)],
            trace_id=trace_id,
        )
        if not specs:
            return TelegramIngestResponse(parsed=0, accepted=0)
        inserted = 0
        transient_specs = []
        for spec in specs:
            outcome = await ingest_single_job_spec(
                session,
                spec,
                settings=cfg,
                check_freshness=True,
            )
            if outcome == "inserted":
                inserted += 1
            elif outcome == "transient_failure":
                transient_specs.append(spec)
        if transient_specs:
            await enqueue_telegram_pending_leads(session, transient_specs)
        return TelegramIngestResponse(parsed=len(specs), accepted=inserted)
