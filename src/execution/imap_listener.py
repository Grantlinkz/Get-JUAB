"""Non-blocking async IMAP listener (`aioimaplib`) for `Message-ID` & reply reconciliation."""

from __future__ import annotations

import inspect
from datetime import UTC, datetime
from email.parser import BytesHeaderParser

import aioimaplib
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.db import EmailOutboxRow, JobRow
from src.core.logging import get_logger
from src.core.schemas.domain import JobSpec, JobState
from src.ingestion.email_ingestion import parse_forwarded_job_email
from src.ingestion.health import ConnectorHealthMonitor
from src.queue.reaper import ImapMessageStatus
from src.queue.state_machine import transition_job_state

logger = get_logger(__name__)


class AsyncImapListener:
    """Async IMAP client checking Sent/INBOX for deterministic `Message-ID`s and replies."""

    def __init__(
        self,
        *,
        host: str,
        port: int,
        user: str,
        password: str,
        use_ssl: bool = True,
        sent_folder: str = "Sent",
        inbox_folder: str = "INBOX",
        forwarded_leads_folder: str = "JobLeads",
    ) -> None:
        self._host = host
        self._port = port
        self._user = user
        self._password = password
        self._use_ssl = use_ssl
        self._sent_folder = sent_folder
        self._inbox_folder = inbox_folder
        self._forwarded_leads_folder = forwarded_leads_folder
        self._processed_lead_uids: set[str] = set()

    @staticmethod
    def _close_client_transport(client: aioimaplib.IMAP4 | aioimaplib.IMAP4_SSL) -> None:
        client_task = getattr(client, "_client_task", None)
        if client_task is not None:
            done_fn = getattr(client_task, "done", None)
            is_done = done_fn() if callable(done_fn) else True
            if inspect.iscoroutine(is_done):
                is_done.close()
            elif not is_done:
                cancel_res = client_task.cancel()
                if inspect.iscoroutine(cancel_res):
                    cancel_res.close()
        protocol = getattr(client, "protocol", None)
        transport = getattr(protocol, "transport", None)
        if transport is not None:
            close_fn = getattr(transport, "close", None)
            if callable(close_fn):
                close_res = close_fn()
                if inspect.iscoroutine(close_res):
                    close_res.close()

    async def _connect(self) -> aioimaplib.IMAP4 | aioimaplib.IMAP4_SSL:
        client: aioimaplib.IMAP4 | aioimaplib.IMAP4_SSL
        if self._use_ssl:
            client = aioimaplib.IMAP4_SSL(host=self._host, port=self._port)
        else:
            client = aioimaplib.IMAP4(host=self._host, port=self._port)
        try:
            await client.wait_hello_from_server()
            login_resp = await client.login(self._user, self._password)
            if getattr(login_resp, "result", None) != "OK":
                raise RuntimeError("IMAP authentication failed")
            return client
        except BaseException:
            self._close_client_transport(client)
            raise

    async def _search_header(
        self,
        client: aioimaplib.IMAP4 | aioimaplib.IMAP4_SSL,
        folder: str,
        header_name: str,
        value: str,
    ) -> list[str]:
        sel_status, _ = await client.select(folder)
        if sel_status != "OK":
            return []
        status, data = await client.search(f'HEADER {header_name} "{value}"')
        if status != "OK" or not data:
            return []
        raw_line = data[0]
        if isinstance(raw_line, bytes):
            raw_text = raw_line.decode("utf-8", errors="ignore").strip()
        else:
            raw_text = str(raw_line).strip()
        return [tok for tok in raw_text.split() if tok]

    async def check_message_id(self, message_id: str) -> ImapMessageStatus:
        """Check Sent and INBOX for `Message-ID` and `In-Reply-To` matches."""
        clean_id = message_id.strip()
        client = await self._connect()
        try:
            sent_hits = await self._search_header(client, self._sent_folder, "Message-ID", clean_id)
            inbox_replies = await self._search_header(
                client, self._inbox_folder, "In-Reply-To", clean_id
            )
            if len(sent_hits) > 1:
                return ImapMessageStatus(
                    outcome="duplicate_detected",
                    match_count=len(sent_hits),
                )
            if inbox_replies:
                return ImapMessageStatus(
                    outcome="confirmed_reply",
                    match_count=len(inbox_replies),
                )
            if len(sent_hits) == 1:
                return ImapMessageStatus(
                    outcome="sent_or_confirmed",
                    match_count=1,
                )
            return ImapMessageStatus(outcome="not_found", match_count=0)
        finally:
            try:
                await client.logout()
            except Exception as exc:
                logger.debug("imap_logout_ignored", error=type(exc).__name__)

    async def poll_confirmations(self, session: AsyncSession) -> int:
        """Scan INBOX for replies to `SENT` outbox messages and promote to `CONFIRMED`."""
        sent_rows = (
            (await session.execute(select(EmailOutboxRow).where(EmailOutboxRow.status == "SENT")))
            .scalars()
            .all()
        )
        if not sent_rows:
            return 0

        confirmed_count = 0
        client = await self._connect()
        try:
            for outbox in sent_rows:
                replies = await self._search_header(
                    client, self._inbox_folder, "In-Reply-To", outbox.message_id
                )
                if not replies:
                    continue
                now = datetime.now(UTC)
                outbox.status = "CONFIRMED"
                outbox.updated_at = now

                job = (
                    await session.execute(
                        select(JobRow).where(JobRow.job_id == outbox.job_id).with_for_update()
                    )
                ).scalar_one_or_none()
                if job is not None and job.state == JobState.SUBMITTED.value:
                    await transition_job_state(
                        session,
                        job.job_id,
                        JobState.CONFIRMED,
                        stage="imap_listener_reply",
                        clear_lease=True,
                        channel="resend_email",
                    )
                confirmed_count += 1
        finally:
            try:
                await client.logout()
            except Exception as exc:
                logger.debug("imap_logout_ignored", error=type(exc).__name__)

        if confirmed_count > 0:
            logger.info(
                "imap_confirmations_reconciled",
                confirmed_count=confirmed_count,
                stage="imap_listener",
            )
        return confirmed_count

    async def poll_forwarded_leads(
        self,
        *,
        session: AsyncSession | None = None,
        health_monitor: ConnectorHealthMonitor | None = None,
    ) -> list[JobSpec]:
        """Fetch unseen forwarded job-lead emails without consuming ATS replies."""
        known_outbox_ids: set[str] = set()
        if session is not None:
            rows = (await session.execute(select(EmailOutboxRow.message_id))).scalars().all()
            known_outbox_ids = {mid.strip() for mid in rows if mid}

        extracted: list[JobSpec] = []
        client = await self._connect()
        try:
            sel_status, _ = await client.select(self._forwarded_leads_folder)
            if sel_status != "OK":
                return []

            criteria = (
                'UNSEEN HEADER Subject "[JUAB-LEAD]"'
                if self._forwarded_leads_folder == self._inbox_folder
                else "UNSEEN"
            )
            status, data = await client.search(criteria)
            if status != "OK" or not data:
                return []

            raw_line = data[0]
            uid_text = (
                raw_line.decode("utf-8", errors="ignore").strip()
                if isinstance(raw_line, bytes)
                else str(raw_line).strip()
            )
            uids = [tok for tok in uid_text.split() if tok and tok not in self._processed_lead_uids]

            for uid in uids:
                fetch_status, msg_data = await client.fetch(uid, "(RFC822)")
                if fetch_status != "OK" or not msg_data:
                    continue
                raw_bytes = next(
                    (
                        part
                        for part in msg_data
                        if isinstance(part, (bytes, bytearray)) and len(part) > 0
                    ),
                    None,
                )
                if raw_bytes is None:
                    continue

                raw_str = bytes(raw_bytes)
                # Coordinate with ATS reply reconciliation: check top-level reply headers only.
                if known_outbox_ids:
                    msg_headers = BytesHeaderParser().parsebytes(raw_str)
                    reply_header_text = " ".join(
                        str(val)
                        for header_name in ("In-Reply-To", "References")
                        for val in msg_headers.get_all(header_name, ())
                    )
                    if any(mid in reply_header_text for mid in known_outbox_ids):
                        continue

                specs = parse_forwarded_job_email(raw_str, health_monitor=health_monitor)
                extracted.extend(specs)
                self._processed_lead_uids.add(uid)
        finally:
            try:
                await client.logout()
            except Exception as exc:
                logger.debug("imap_logout_ignored", error=type(exc).__name__)
            finally:
                self._close_client_transport(client)

        return extracted
