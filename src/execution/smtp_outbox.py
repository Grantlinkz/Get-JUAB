"""Temporary Gmail SMTP outbox transport (disabled via `EMAIL_TRANSPORT=resend`)."""

from __future__ import annotations

import asyncio
import smtplib
import ssl
from collections.abc import Mapping
from email.message import EmailMessage
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.core.config import Settings
from src.core.logging import get_logger
from src.execution.resend_outbox import ResendOutbox
from src.queue.reaper import ImapReconciler

logger = get_logger(__name__)


def _build_email_message(
    *,
    from_email: str,
    to_email: str,
    subject: str,
    text_body: str,
    message_id: str,
) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = from_email
    msg["To"] = to_email
    msg["Subject"] = subject
    if message_id:
        msg["Message-ID"] = message_id
    msg.set_content(text_body)
    return msg


class _UncertainSmtpDeliveryError(Exception):
    """Raised when an error occurs during `DATA`/send and delivery outcome is unknown."""


def _send_smtp_sync(
    *,
    host: str,
    port: int,
    username: str,
    password: str,
    message: EmailMessage,
    timeout_seconds: float,
) -> None:
    tls_context = ssl.create_default_context()
    sent = False
    try:
        if port == 465:
            with smtplib.SMTP_SSL(
                host=host,
                port=port,
                timeout=timeout_seconds,
                context=tls_context,
            ) as server:
                server.login(username, password)
                try:
                    server.send_message(message)
                    sent = True
                except (
                    smtplib.SMTPRecipientsRefused,
                    smtplib.SMTPSenderRefused,
                ):
                    raise
                except smtplib.SMTPResponseException as exc:
                    if exc.smtp_code >= 500 or exc.smtp_code < 400:
                        raise
                    raise _UncertainSmtpDeliveryError(type(exc).__name__) from exc
                except (smtplib.SMTPException, OSError, TimeoutError) as exc:
                    raise _UncertainSmtpDeliveryError(type(exc).__name__) from exc
            return

        with smtplib.SMTP(host=host, port=port, timeout=timeout_seconds) as server:
            server.ehlo()
            server.starttls(context=tls_context)
            server.ehlo()
            server.login(username, password)
            try:
                server.send_message(message)
                sent = True
            except (
                smtplib.SMTPRecipientsRefused,
                smtplib.SMTPSenderRefused,
            ):
                raise
            except smtplib.SMTPResponseException as exc:
                if exc.smtp_code >= 500 or exc.smtp_code < 400:
                    raise
                raise _UncertainSmtpDeliveryError(type(exc).__name__) from exc
            except (smtplib.SMTPException, OSError, TimeoutError) as exc:
                raise _UncertainSmtpDeliveryError(type(exc).__name__) from exc
    except (smtplib.SMTPException, OSError, TimeoutError) as exc:
        if sent:
            logger.warning(
                "gmail_smtp_cleanup_error_after_send",
                stage="gmail_smtp_send",
                error_type=type(exc).__name__,
            )
            return
        raise


class GmailSmtpOutbox(ResendOutbox):
    """Temporary Gmail SMTP adapter reusing `ResendOutbox` state & IMAP reconciliation.

    Intended as a zero-cost temporary fallback when Resend + a custom domain are not
    configured yet. Disable by setting `EMAIL_TRANSPORT=resend`.
    """

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        smtp_host: str,
        smtp_port: int,
        smtp_user: str,
        smtp_password: str,
        from_email: str,
        imap_reconciler: ImapReconciler | None = None,
        timeout_seconds: float = 15.0,
    ) -> None:
        super().__init__(
            session_factory=session_factory,
            api_key="",
            from_email=from_email,
            imap_reconciler=imap_reconciler,
            timeout_seconds=timeout_seconds,
        )
        self._smtp_host = smtp_host
        self._smtp_port = smtp_port
        self._smtp_user = smtp_user
        self._smtp_password = smtp_password

    async def _post_email(
        self,
        *,
        payload: Mapping[str, Any],
        headers: dict[str, str],
    ) -> httpx.Response:
        del headers
        if not self._smtp_user.strip() or not self._smtp_password.strip():
            logger.warning("gmail_smtp_missing_credentials", stage="gmail_smtp_send")
            return httpx.Response(422, json={"error": "smtp_credentials_missing"})

        to_list = payload.get("to")
        recipient = str(to_list[0]) if isinstance(to_list, list) and to_list else ""
        subject = str(payload.get("subject", ""))
        text_body = str(payload.get("text", ""))
        msg_headers = payload.get("headers")
        message_id = (
            str(msg_headers.get("Message-ID", "")) if isinstance(msg_headers, Mapping) else ""
        )

        message = _build_email_message(
            from_email=self._from_email,
            to_email=recipient,
            subject=subject,
            text_body=text_body,
            message_id=message_id,
        )

        try:
            await asyncio.to_thread(
                _send_smtp_sync,
                host=self._smtp_host,
                port=self._smtp_port,
                username=self._smtp_user,
                password=self._smtp_password,
                message=message,
                timeout_seconds=self._timeout_seconds,
            )
        except _UncertainSmtpDeliveryError as exc:
            logger.warning(
                "gmail_smtp_uncertain_delivery",
                stage="gmail_smtp_send",
                error_type=str(exc),
            )
            # Return 200 without provider id so ResendOutbox routes to SUBMIT_UNKNOWN.
            return httpx.Response(200, json={})
        except smtplib.SMTPAuthenticationError as exc:
            if 400 <= exc.smtp_code < 500:
                logger.warning(
                    "gmail_smtp_transient_auth_error",
                    stage="gmail_smtp_send",
                    smtp_code=exc.smtp_code,
                )
                raise httpx.ConnectError(f"smtp_{exc.smtp_code}") from exc
            logger.warning(
                "gmail_smtp_permanent_error",
                stage="gmail_smtp_send",
                error_type=type(exc).__name__,
                smtp_code=exc.smtp_code,
            )
            return httpx.Response(422, json={"error": type(exc).__name__})
        except smtplib.SMTPRecipientsRefused as exc:
            codes = [int(code) for code, _msg in exc.recipients.values() if isinstance(code, int)]
            if codes and all(400 <= c < 500 for c in codes):
                logger.warning(
                    "gmail_smtp_transient_recipient_error",
                    stage="gmail_smtp_send",
                    smtp_codes=codes,
                )
                raise httpx.ConnectError(f"smtp_{codes[0]}") from exc
            logger.warning(
                "gmail_smtp_permanent_error",
                stage="gmail_smtp_send",
                error_type=type(exc).__name__,
                smtp_codes=codes,
            )
            return httpx.Response(422, json={"error": type(exc).__name__})
        except smtplib.SMTPResponseException as exc:
            if exc.smtp_code >= 500:
                logger.warning(
                    "gmail_smtp_5xx_error",
                    stage="gmail_smtp_send",
                    smtp_code=exc.smtp_code,
                )
                return httpx.Response(422, json={"error": f"smtp_{exc.smtp_code}"})
            logger.warning(
                "gmail_smtp_transient_error",
                stage="gmail_smtp_send",
                smtp_code=exc.smtp_code,
            )
            raise httpx.ConnectError(f"smtp_{exc.smtp_code}") from exc
        except (smtplib.SMTPException, OSError, TimeoutError) as exc:
            logger.warning(
                "gmail_smtp_transient_error",
                stage="gmail_smtp_send",
                error_type=type(exc).__name__,
            )
            raise httpx.ConnectError(type(exc).__name__) from exc

        provider_id = f"smtp:{message_id}"[:255] if message_id else "smtp:sent"
        logger.info("gmail_smtp_sent", stage="gmail_smtp_send", smtp_port=self._smtp_port)
        return httpx.Response(200, json={"id": provider_id})


def create_email_outbox(
    *,
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    http_client: httpx.AsyncClient | None = None,
    imap_reconciler: ImapReconciler | None = None,
) -> ResendOutbox:
    """Instantiate either `ResendOutbox` or temporary `GmailSmtpOutbox` from `Settings`."""
    if settings.EMAIL_TRANSPORT == "gmail_smtp":
        smtp_user = settings.SMTP_USER.strip() or settings.IMAP_USER.strip()
        smtp_password = settings.SMTP_PASSWORD.strip() or settings.IMAP_PASSWORD.strip()
        from_email = settings.SMTP_FROM_EMAIL.strip() or smtp_user
        return GmailSmtpOutbox(
            session_factory=session_factory,
            smtp_host=settings.SMTP_HOST.strip() or "smtp.gmail.com",
            smtp_port=settings.SMTP_PORT,
            smtp_user=smtp_user,
            smtp_password=smtp_password,
            from_email=from_email,
            imap_reconciler=imap_reconciler,
        )

    return ResendOutbox(
        session_factory=session_factory,
        api_key=settings.RESEND_API_KEY,
        from_email=settings.RESEND_FROM_EMAIL,
        http_client=http_client,
        imap_reconciler=imap_reconciler,
    )
