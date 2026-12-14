"""Unit tests for SSRF blocklist, artifact path guard, ScreeningGuard, and AtsRpcClient."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest

from playwright_runner.server import resolve_artifact_path
from playwright_runner.ssrf import is_ip_blocked, validate_target_url
from src.core.config import Settings
from src.core.schemas.domain import JobState
from src.core.schemas.fixtures import CandidateFacts
from src.execution.ats_rpc_client import AtsRpcClient
from src.execution.screening_guard import ScreeningGuard


def _sample_facts() -> CandidateFacts:
    return CandidateFacts.model_validate(
        {
            "schema_version": "1.0",
            "updated_at": date(2026, 12, 1),
            "low_stakes_autofill": {
                "full_name": "Ada Lovelace",
                "location": "Lagos, Nigeria",
                "timezone": "Africa/Lagos",
                "github_url": "https://github.com/adalovelace",
                "linkedin_url": "https://linkedin.com/in/adalovelace",
                "years_of_experience_per_technology": {"python": 6},
            },
            "human_gated_sensitive_fields": {
                "requires_human_approval": True,
                "work_authorization_by_country": {"Nigeria": "Citizen"},
                "visa_sponsorship_required": True,
                "desired_salary_range": {
                    "as_of_date": date(2026, 12, 1),
                    "fx_rate_ngn_per_usd": 1500.0,
                    "usd_annual_min": 80000,
                    "usd_annual_max": 100000,
                    "ngn_annual_min": 120000000,
                    "ngn_annual_max": 150000000,
                    "currency_preference": "USD",
                },
                "notice_period": {"days": 30, "negotiable": True},
                "willingness_to_relocate": {
                    "remote_preferred": True,
                    "open_to_relocation_with_sponsorship": True,
                    "preferred_regions": ["EMEA"],
                },
            },
            "custom_screening_answers": {"how_did_you_hear": "Direct"},
        }
    )


@pytest.mark.parametrize(
    "blocked_ip",
    [
        "127.0.0.1",
        "127.0.1.1",
        "0.0.0.0",
        "10.0.0.5",
        "172.16.10.2",
        "192.168.1.50",
        "100.64.0.10",
        "169.254.169.254",
        "::1",
        "::ffff:127.0.0.1",
        "::ffff:169.254.169.254",
        "fe80::1",
        "fc00::1",
    ],
)
def test_ssrf_blocks_private_tailscale_and_metadata_ips(blocked_ip: str) -> None:
    assert is_ip_blocked(blocked_ip) is True


@pytest.mark.parametrize(
    "blocked_url",
    [
        "http://juab-core:8000/v1/leads",
        "http://juab-db:5432/",
        "http://localhost:8000/healthz",
        "http://127.0.0.1:8100/healthz",
        "http://[::ffff:127.0.0.1]/",
        "http://100.64.0.20:3000/",
        "http://169.254.169.254/latest/meta-data/",
        "file:///etc/passwd",
    ],
)
def test_ssrf_validate_target_url_rejects_internal_hosts_and_schemes(blocked_url: str) -> None:
    allowed, _reason = validate_target_url(blocked_url, dns_resolver=lambda _h: ["93.184.216.34"])
    assert allowed is False


def test_ssrf_blocks_dns_rebinding_to_private_ip_and_allows_public() -> None:
    ok_pub, _ = validate_target_url(
        "https://boards.greenhouse.io/acme/jobs/1",
        dns_resolver=lambda _h: ["93.184.216.34"],
    )
    ok_priv, reason = validate_target_url(
        "https://evil-rebind.example.com/jobs/1",
        dns_resolver=lambda _h: ["10.0.0.42"],
    )
    assert ok_pub is True
    assert ok_priv is False
    assert reason == "blocked_resolved_ip"


def test_resolve_artifact_path_blocks_traversal(tmp_path: Path) -> None:
    safe = resolve_artifact_path("resumes/job1.pdf", artifacts_dir=tmp_path)
    assert safe == (tmp_path / "resumes" / "job1.pdf").resolve()
    with pytest.raises(ValueError, match="escapes"):
        resolve_artifact_path("../../etc/passwd", artifacts_dir=tmp_path)


def test_screening_guard_enforces_sensitive_approval_and_missing_questions() -> None:
    guard = ScreeningGuard(_sample_facts())

    # Unapproved sensitive question blocks auto_submit.
    blocked = guard.evaluate(
        required_questions=["desired_salary"],
        auto_submit=True,
    )
    assert blocked.status == "SENSITIVE_APPROVAL_REQUIRED"
    assert blocked.can_auto_submit is False
    assert "desired_salary" in blocked.unapproved_sensitive_fields

    # Missing non-sensitive required question -> PAUSED_QUESTION.
    paused = guard.evaluate(required_questions=["favorite_language"], auto_submit=False)
    assert paused.status == "PAUSED_QUESTION"
    assert paused.missing_question == "favorite_language"

    # Ephemeral answer + explicit sensitive approval -> READY.
    ready = guard.evaluate(
        required_questions=["favorite_language", "desired_salary"],
        ephemeral_answers={"favorite_language": "Python"},
        approved_sensitive_fields={"desired_salary"},
        auto_submit=True,
    )
    assert ready.status == "READY"
    assert ready.can_auto_submit is True
    assert ready.answers["favorite_language"] == "Python"
    assert "USD" in ready.answers["desired_salary"]


async def test_ats_rpc_client_state_mapping_and_interruption_safety() -> None:
    job_id = uuid4()
    job_row = MagicMock(
        job_id=job_id,
        state=JobState.AWAITING_APPROVAL.value,
        ats_req_id="REQ-1",
        employer_entity="acme",
        canonical_url="https://boards.greenhouse.io/acme/jobs/1",
        role_title="Backend Engineer",
        description_embedding=None,
        retry_count=0,
    )

    session = AsyncMock()
    session.execute.return_value = MagicMock(
        scalar_one_or_none=lambda: job_row,
        scalar_one=lambda: job_row,
    )
    session.add = MagicMock()
    tx = AsyncMock()
    tx.__aenter__.return_value = session
    tx.__aexit__.return_value = None
    session.begin = MagicMock(return_value=tx)

    session_factory = MagicMock()
    session_factory.return_value.__aenter__ = AsyncMock(return_value=session)
    session_factory.return_value.__aexit__ = AsyncMock(return_value=None)

    def _make_client(status_payload: dict[str, str] | Exception) -> httpx.AsyncClient:
        def _handler(_request: httpx.Request) -> httpx.Response:
            if isinstance(status_payload, Exception):
                raise status_payload
            return httpx.Response(200, json=status_payload)

        return httpx.AsyncClient(transport=httpx.MockTransport(_handler))

    # 1. READY_TO_SUBMIT (auto_submit=False) -> CAPTCHA_PAUSED, zero ledger writes.
    async with _make_client(
        {"status": "READY_TO_SUBMIT", "handoff_url": "http://100.64.0.20:3000/handoff"}
    ) as c1:
        rpc1 = AtsRpcClient(settings=Settings(ENVIRONMENT="test"), client=c1)
        out1 = await rpc1.submit_application(
            session_factory,
            job_id=job_id,
            ats_platform="greenhouse",
            target_url="https://boards.greenhouse.io/acme/jobs/1",
            pdf_path="resumes/1.pdf",
            screening_answers={"full_name": "Ada"},
            auto_submit=False,
        )
    assert out1.job_state == JobState.CAPTCHA_PAUSED
    assert out1.ledger_written is False

    # 2. Transport error -> SUBMIT_UNKNOWN.
    job_row.state = JobState.AWAITING_APPROVAL.value
    async with _make_client(httpx.ReadTimeout("timeout")) as c2:
        rpc2 = AtsRpcClient(settings=Settings(ENVIRONMENT="test"), client=c2)
        out2 = await rpc2.submit_application(
            session_factory,
            job_id=job_id,
            ats_platform="greenhouse",
            target_url="https://boards.greenhouse.io/acme/jobs/1",
            pdf_path="resumes/1.pdf",
            screening_answers={"full_name": "Ada"},
            auto_submit=False,
        )
    assert out2.job_state == JobState.SUBMIT_UNKNOWN

    # 3. SUBMITTED with auto_submit=True -> SUBMITTED + AppliedLedgerRow.
    job_row.state = JobState.AWAITING_APPROVAL.value
    async with _make_client({"status": "SUBMITTED", "confirmation_id": "CONF-1"}) as c3:
        rpc3 = AtsRpcClient(settings=Settings(ENVIRONMENT="test"), client=c3)
        out3 = await rpc3.submit_application(
            session_factory,
            job_id=job_id,
            ats_platform="greenhouse",
            target_url="https://boards.greenhouse.io/acme/jobs/1",
            pdf_path="resumes/1.pdf",
            screening_answers={"full_name": "Ada"},
            auto_submit=True,
        )
    assert out3.job_state == JobState.SUBMITTED
    assert out3.ledger_written is True
    assert session.add.called
