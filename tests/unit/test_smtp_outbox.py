"""Unit tests for temporary `GmailSmtpOutbox` and `create_email_outbox` toggle."""

from __future__ import annotations

import smtplib
from email.message import EmailMessage
from unittest.mock import MagicMock, patch

import httpx
import pytest

from src.core.config import Settings
from src.execution.resend_outbox import ResendOutbox
from src.execution.smtp_outbox import GmailSmtpOutbox, create_email_outbox


def test_create_email_outbox_respects_toggle_and_imap_fallback() -> None:
    session_factory = MagicMock()

    resend_cfg = Settings(
        EMAIL_TRANSPORT="resend",
        RESEND_API_KEY="re_test_123",
        RESEND_FROM_EMAIL="apply@apply.example.com",
    )
    default_outbox = create_email_outbox(settings=resend_cfg, session_factory=session_factory)
    assert type(default_outbox) is ResendOutbox

    smtp_cfg = Settings(
        EMAIL_TRANSPORT="gmail_smtp",
        IMAP_USER="user@gmail.com",
        IMAP_PASSWORD="app-password-1234",
    )
    smtp_outbox = create_email_outbox(settings=smtp_cfg, session_factory=session_factory)
    assert isinstance(smtp_outbox, GmailSmtpOutbox)
    assert smtp_outbox._smtp_user == "user@gmail.com"
    assert smtp_outbox._smtp_password == "app-password-1234"
    assert smtp_outbox._from_email == "user@gmail.com"


@pytest.mark.asyncio
async def test_gmail_smtp_outbox_sends_ssl_message_and_returns_provider_id() -> None:
    session_factory = MagicMock()
    outbox = GmailSmtpOutbox(
        session_factory=session_factory,
        smtp_host="smtp.gmail.com",
        smtp_port=465,
        smtp_user="sender@gmail.com",
        smtp_password="app-password",
        from_email="sender@gmail.com",
    )

    sent_messages: list[EmailMessage] = []
    mock_server = MagicMock()
    mock_server.__enter__.return_value = mock_server
    mock_server.__exit__.return_value = None
    mock_server.send_message.side_effect = lambda msg: sent_messages.append(msg)

    with patch("src.execution.smtp_outbox.smtplib.SMTP_SSL", return_value=mock_server) as ssl_cls:
        resp = await outbox._post_email(
            payload={
                "from": "sender@gmail.com",
                "to": ["jobs@acme.com"],
                "subject": "Application: Backend Engineer",
                "text": "Hello team",
                "headers": {"Message-ID": "<juab-123@gmail.com>"},
            },
            headers={},
        )

    assert resp.status_code == 200
    assert resp.json() == {"id": "smtp:<juab-123@gmail.com>"}
    ssl_cls.assert_called_once()
    mock_server.login.assert_called_once_with("sender@gmail.com", "app-password")
    assert len(sent_messages) == 1
    assert sent_messages[0]["To"] == "jobs@acme.com"
    assert sent_messages[0]["Message-ID"] == "<juab-123@gmail.com>"


@pytest.mark.asyncio
async def test_gmail_smtp_outbox_sends_starttls_on_port_587() -> None:
    outbox = GmailSmtpOutbox(
        session_factory=MagicMock(),
        smtp_host="smtp.gmail.com",
        smtp_port=587,
        smtp_user="sender@gmail.com",
        smtp_password="app-password",
        from_email="sender@gmail.com",
    )

    mock_server = MagicMock()
    mock_server.__enter__.return_value = mock_server
    mock_server.__exit__.return_value = None

    with patch("src.execution.smtp_outbox.smtplib.SMTP", return_value=mock_server):
        resp = await outbox._post_email(
            payload={
                "to": ["jobs@acme.com"],
                "subject": "Test",
                "text": "Body",
                "headers": {"Message-ID": "<juab-587@gmail.com>"},
            },
            headers={},
        )

    assert resp.status_code == 200
    mock_server.starttls.assert_called_once()
    mock_server.login.assert_called_once_with("sender@gmail.com", "app-password")
    mock_server.send_message.assert_called_once()


@pytest.mark.asyncio
async def test_gmail_smtp_outbox_error_mapping() -> None:
    missing_creds = GmailSmtpOutbox(
        session_factory=MagicMock(),
        smtp_host="smtp.gmail.com",
        smtp_port=465,
        smtp_user="",
        smtp_password="",
        from_email="",
    )
    resp_missing = await missing_creds._post_email(
        payload={"to": ["jobs@acme.com"], "subject": "S", "text": "B"},
        headers={},
    )
    assert resp_missing.status_code == 422

    outbox = GmailSmtpOutbox(
        session_factory=MagicMock(),
        smtp_host="smtp.gmail.com",
        smtp_port=465,
        smtp_user="sender@gmail.com",
        smtp_password="bad-password",
        from_email="sender@gmail.com",
    )
    payload = {"to": ["jobs@acme.com"], "subject": "S", "text": "B"}

    with patch(
        "src.execution.smtp_outbox._send_smtp_sync",
        side_effect=smtplib.SMTPAuthenticationError(535, b"Bad credentials"),
    ):
        resp_auth = await outbox._post_email(payload=payload, headers={})
    assert resp_auth.status_code == 422

    with patch(
        "src.execution.smtp_outbox._send_smtp_sync",
        side_effect=smtplib.SMTPResponseException(550, b"Mailbox unavailable"),
    ):
        resp_5xx = await outbox._post_email(payload=payload, headers={})
    assert resp_5xx.status_code == 422

    with (
        patch(
            "src.execution.smtp_outbox._send_smtp_sync",
            side_effect=smtplib.SMTPResponseException(421, b"Try again later"),
        ),
        pytest.raises(httpx.ConnectError),
    ):
        await outbox._post_email(payload=payload, headers={})

    with (
        patch("src.execution.smtp_outbox._send_smtp_sync", side_effect=OSError("network down")),
        pytest.raises(httpx.ConnectError),
    ):
        await outbox._post_email(payload=payload, headers={})
