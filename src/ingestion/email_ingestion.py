"""MIME and attachment parser for manually forwarded job-lead emails."""

from __future__ import annotations

import email
import email.policy
import re
from datetime import UTC, datetime
from email.message import Message
from urllib.parse import urlparse
from uuid import uuid4

from pydantic import TypeAdapter

from src.core.logging import get_logger
from src.core.schemas.domain import JobSpec, JobState
from src.ingestion.health import ConnectorHealthMonitor
from src.intelligence.sanitizer import sanitize_text
from src.queue.employer import canonicalize_url, extract_employer_entity

logger = get_logger(__name__)

_ANY_URL_ADAPTER = TypeAdapter(str)
_URL_RE = re.compile(r"https?://[^\s<>\"'\)\]]+", re.IGNORECASE)
_SUBJECT_PREFIX_RE = re.compile(r"^(?:(?:fwd?|re)\s*:\s*|\[juab-lead\]\s*)+", re.IGNORECASE)


def _decode_mime_bytes(raw_payload: bytes, charset: str | None) -> str:
    effective_charset = charset or "utf-8"
    try:
        return raw_payload.decode(effective_charset, errors="replace")
    except LookupError:
        return raw_payload.decode("utf-8", errors="replace")


def _extract_body_and_attachments(msg: Message) -> tuple[str, list[str]]:
    text_parts: list[str] = []
    html_parts: list[str] = []
    attachment_texts: list[str] = []

    if msg.is_multipart():
        for part in msg.walk():
            if part.is_multipart():
                continue
            ctype = (part.get_content_type() or "").lower()
            disposition = (part.get_content_disposition() or "").lower()
            raw_payload = part.get_payload(decode=True)
            if not isinstance(raw_payload, bytes):
                continue

            decoded = _decode_mime_bytes(raw_payload, part.get_content_charset())

            if disposition == "attachment":
                if ctype in {"text/plain", "text/html", "message/rfc822"}:
                    attachment_texts.append(decoded)
            elif ctype == "text/plain":
                text_parts.append(decoded)
            elif ctype == "text/html":
                html_parts.append(decoded)
    else:
        raw_payload = msg.get_payload(decode=True)
        if isinstance(raw_payload, bytes):
            decoded = _decode_mime_bytes(raw_payload, msg.get_content_charset())
            if (msg.get_content_type() or "").lower() == "text/html":
                html_parts.append(decoded)
            else:
                text_parts.append(decoded)

    primary = "\n".join(text_parts) if text_parts else "\n".join(html_parts)
    return primary, attachment_texts


def _infer_company_and_role(subject: str, primary_url: str) -> tuple[str, str]:
    cleaned_subj = _SUBJECT_PREFIX_RE.sub("", subject).strip()
    for sep in (" - ", " | ", " @ ", " at "):
        if sep in cleaned_subj:
            left, right = cleaned_subj.split(sep, 1)
            left_s = sanitize_text(left)
            right_s = sanitize_text(right)
            if sep in {" @ ", " at "}:
                return right_s or "Unknown", left_s or "Software Engineer"
            return left_s or "Unknown", right_s or "Software Engineer"

    parsed = urlparse(primary_url)
    host_guess = parsed.netloc.split(":")[0].replace("www.", "") or "Unknown"
    return host_guess, sanitize_text(cleaned_subj) or "Software Engineer"


def parse_forwarded_job_email(
    raw_bytes: bytes,
    *,
    health_monitor: ConnectorHealthMonitor | None = None,
    trace_id: str | None = None,
) -> list[JobSpec]:
    """Parse a raw RFC 5322 forwarded email into normalized `JobSpec` records."""
    msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)
    subject = str(msg.get("Subject") or "")
    primary_body, attachments = _extract_body_and_attachments(msg)
    combined_raw = "\n".join(part for part in (primary_body, *attachments) if part)

    urls: list[str] = []
    seen_urls: set[str] = set()
    for match in _URL_RE.findall(combined_raw):
        cleaned_url = match.rstrip(".,;:!?")
        canon = canonicalize_url(cleaned_url)
        if canon not in seen_urls:
            seen_urls.add(canon)
            urls.append(canon)

    if not urls:
        if health_monitor is not None:
            health_monitor.record_fetch("email_forward", status="empty", yielded=0)
        return []

    sanitized_desc = sanitize_text(combined_raw)
    if not sanitized_desc:
        sanitized_desc = sanitize_text(subject) or "Forwarded job lead"

    company, role_title = _infer_company_and_role(subject, urls[0])
    job_specs: list[JobSpec] = []
    for url in urls:
        employer = extract_employer_entity(company, url)
        job_specs.append(
            JobSpec(
                job_id=uuid4(),
                source_tier="tier_a",
                connector="email_forward",
                canonical_url=_ANY_URL_ADAPTER.validate_python(url),  # type: ignore[arg-type]
                ats_req_id=None,
                company_name=company,
                employer_entity=employer,
                role_title=role_title,
                raw_description_sanitized=sanitized_desc,
                state=JobState.DISCOVERED,
                discovered_at=datetime.now(UTC),
                trace_id=trace_id or f"ingest-email-{uuid4().hex[:12]}",
            )
        )

    if health_monitor is not None:
        health_monitor.record_fetch(
            "email_forward",
            status="ok",
            yielded=len(job_specs),
            unique_yielded=len(job_specs),
        )
    logger.info(
        "forwarded_email_parsed",
        connector="email_forward",
        leads_extracted=len(job_specs),
        stage="ingestion_tier_a",
    )
    return job_specs
