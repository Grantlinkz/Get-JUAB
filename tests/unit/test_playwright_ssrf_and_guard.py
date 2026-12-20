"""Unit tests for SSRF blocklist, artifact path guard, ScreeningGuard, and AtsRpcClient."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest

from playwright_runner.server import resolve_artifact_path
from playwright_runner.ssrf import is_ip_blocked, validate_target_url
from src.core.config import Settings
from src.core.db import AppliedLedgerRow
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
        state=JobState.VERIFIED.value,
        channel="playwright_ats",
        approved_at=datetime.now(UTC),
        approve_sensitive_fields=False,
        pdf_path="resumes/1.pdf",
        ats_req_id="REQ-1",
        employer_entity="acme",
        canonical_url="https://boards.greenhouse.io/acme/jobs/1",
        role_title="Backend Engineer",
        description_embedding=None,
        retry_count=0,
    )

    added_rows: list[Any] = []

    def _execute_side_effect(stmt: Any, *_args: Any, **_kwargs: Any) -> MagicMock:
        if "applied_ledger" in str(stmt):
            return MagicMock(scalar_one_or_none=lambda: None, scalar_one=lambda: None)
        return MagicMock(scalar_one_or_none=lambda: job_row, scalar_one=lambda: job_row)

    session = AsyncMock()
    session.execute = AsyncMock(side_effect=_execute_side_effect)
    session.add = MagicMock(side_effect=added_rows.append)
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
    assert not [r for r in added_rows if isinstance(r, AppliedLedgerRow)]

    # 2. Transport error -> SUBMIT_UNKNOWN.
    job_row.state = JobState.VERIFIED.value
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
    assert not [r for r in added_rows if isinstance(r, AppliedLedgerRow)]

    # 3. SUBMITTED with auto_submit=True and confirmation_id -> SUBMITTED + single AppliedLedgerRow.
    job_row.state = JobState.VERIFIED.value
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
    ledger_inserts = [r for r in added_rows if isinstance(r, AppliedLedgerRow)]
    assert len(ledger_inserts) == 1
    assert ledger_inserts[0].job_id == job_id


def test_screening_guard_canonical_matching_and_company_size() -> None:
    guard = ScreeningGuard(_sample_facts())

    # Whitespace-only approval must not unlock sensitive fields.
    blank_blocked = guard.evaluate(
        required_questions=["desired_salary"],
        approved_sensitive_fields={"   "},
        auto_submit=True,
    )
    assert blank_blocked.status == "SENSITIVE_APPROVAL_REQUIRED"
    assert blank_blocked.can_auto_submit is False

    # company_size must not be misclassified as compensation.
    company_ok = guard.evaluate(
        required_questions=["company_size"],
        ephemeral_answers={"company_size": "50-200"},
        auto_submit=True,
    )
    assert company_ok.status == "READY"
    assert company_ok.can_auto_submit is True

    # notice_period_days approval populates notice_period_days.
    notice_ok = guard.evaluate(
        required_questions=["notice_period_days"],
        approved_sensitive_fields={"notice_period_days"},
        auto_submit=True,
    )
    assert notice_ok.status == "READY"
    assert notice_ok.can_auto_submit is True
    assert notice_ok.answers["notice_period_days"] == "30"


async def test_ats_rpc_rejects_concurrent_submitting_and_missing_confirmation() -> None:
    job_id = uuid4()
    job_row = MagicMock(
        job_id=job_id,
        state=JobState.SUBMITTING.value,
        channel="playwright_ats",
        approved_at=datetime.now(UTC),
        approve_sensitive_fields=False,
        pdf_path="resumes/2.pdf",
        lease_owner="existing-owner",
        ats_req_id="REQ-2",
        employer_entity="acme",
        canonical_url="https://boards.greenhouse.io/acme/jobs/2",
        role_title="Backend Engineer",
        description_embedding=None,
        retry_count=0,
    )

    def _exec(stmt: Any, *_a: Any, **_kw: Any) -> MagicMock:
        if "applied_ledger" in str(stmt):
            return MagicMock(scalar_one_or_none=lambda: None, scalar_one=lambda: None)
        return MagicMock(scalar_one_or_none=lambda: job_row, scalar_one=lambda: job_row)

    session = AsyncMock()
    session.execute = AsyncMock(side_effect=_exec)
    session.add = MagicMock()
    tx = AsyncMock()
    tx.__aenter__.return_value = session
    tx.__aexit__.return_value = None
    session.begin = MagicMock(return_value=tx)
    session_factory = MagicMock()
    session_factory.return_value.__aenter__ = AsyncMock(return_value=session)
    session_factory.return_value.__aexit__ = AsyncMock(return_value=None)

    rpc = AtsRpcClient(settings=Settings(ENVIRONMENT="test"))
    with pytest.raises(ValueError, match="already has an active or unreconciled SUBMITTING"):
        await rpc.submit_application(
            session_factory,
            job_id=job_id,
            ats_platform="greenhouse",
            target_url="https://boards.greenhouse.io/acme/jobs/2",
            pdf_path="resumes/2.pdf",
            screening_answers={"full_name": "Ada"},
            auto_submit=True,
        )

    # Unapproved sensitive field with auto_submit=True is rejected before dispatch.
    job_row.state = JobState.VERIFIED.value
    with pytest.raises(ValueError, match="Unapproved sensitive screening answers"):
        await rpc.submit_application(
            session_factory,
            job_id=job_id,
            ats_platform="greenhouse",
            target_url="https://boards.greenhouse.io/acme/jobs/2",
            pdf_path="resumes/2.pdf",
            screening_answers={"desired_salary": "120000"},
            auto_submit=True,
        )

    # SUBMITTED without confirmation_id routes to SUBMIT_UNKNOWN.
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, json={"status": "SUBMITTED", "confirmation_id": None})
        )
    ) as client:
        rpc_no_conf = AtsRpcClient(settings=Settings(ENVIRONMENT="test"), client=client)
        out = await rpc_no_conf.submit_application(
            session_factory,
            job_id=job_id,
            ats_platform="greenhouse",
            target_url="https://boards.greenhouse.io/acme/jobs/2",
            pdf_path="resumes/2.pdf",
            screening_answers={"full_name": "Ada"},
            auto_submit=True,
        )
    assert out.job_state == JobState.SUBMIT_UNKNOWN
    assert out.ledger_written is False


def test_sanitize_rendered_html_handles_nested_tags_and_comments() -> None:
    from playwright_runner.server import sanitize_rendered_html

    nested = "<noscript><style>a</style>job has expired</noscript><p>Open</p>"
    assert sanitize_rendered_html(nested) == "<p>Open</p>"

    comment_doc = "<!-- " + ("<noscript>" * 3000) + " --><p>Live</p>"
    cleaned = sanitize_rendered_html(comment_doc)
    assert cleaned.endswith("<p>Live</p>")


def test_camelcase_sensitive_field_normalization_in_core_and_runner() -> None:
    from playwright_runner.server import _canonical_sensitive_field as runner_canon
    from playwright_runner.server import _is_sensitive_approved as runner_approved

    guard = ScreeningGuard(_sample_facts())
    blocked = guard.evaluate(
        required_questions=["expectedSalary"],
        auto_submit=True,
    )
    assert blocked.status == "SENSITIVE_APPROVAL_REQUIRED"
    assert blocked.can_auto_submit is False
    assert "expectedSalary" in blocked.unapproved_sensitive_fields

    assert runner_canon("expectedSalary") == "desired_salary"
    assert runner_approved("expectedSalary", []) is False
    assert runner_approved("expectedSalary", ["desired_salary"]) is True
    assert runner_canon("companySize") is None


async def test_ats_rpc_merges_screening_answers_override_with_precedence() -> None:
    job_id = uuid4()
    job_row = MagicMock(
        job_id=job_id,
        state=JobState.VERIFIED.value,
        channel="playwright_ats",
        approved_at=datetime.now(UTC),
        approve_sensitive_fields=False,
        pdf_path="resumes/9.pdf",
        ats_req_id="REQ-OVR",
        employer_entity="acme",
        canonical_url="https://boards.greenhouse.io/acme/jobs/9",
        role_title="Backend Engineer",
        description_embedding=None,
        retry_count=0,
        screening_answers_override={"custom_q": "override_val", "shared_key": "per_job"},
    )

    def _exec(stmt: Any, *_a: Any, **_kw: Any) -> MagicMock:
        if "applied_ledger" in str(stmt):
            return MagicMock(scalar_one_or_none=lambda: None, scalar_one=lambda: None)
        return MagicMock(scalar_one_or_none=lambda: job_row, scalar_one=lambda: job_row)

    session = AsyncMock()
    session.execute = AsyncMock(side_effect=_exec)
    session.add = MagicMock()
    tx = AsyncMock()
    tx.__aenter__.return_value = session
    tx.__aexit__.return_value = None
    session.begin = MagicMock(return_value=tx)
    session_factory = MagicMock()
    session_factory.return_value.__aenter__ = AsyncMock(return_value=session)
    session_factory.return_value.__aexit__ = AsyncMock(return_value=None)

    captured_payloads: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        import json

        captured_payloads.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"status": "SUBMITTED", "confirmation_id": "CONF-OVR"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        rpc = AtsRpcClient(settings=Settings(ENVIRONMENT="test"), client=client)
        out = await rpc.submit_application(
            session_factory,
            job_id=job_id,
            ats_platform="greenhouse",
            target_url="https://boards.greenhouse.io/acme/jobs/9",
            pdf_path="resumes/9.pdf",
            screening_answers={"shared_key": "from_facts", "other": "val"},
            auto_submit=True,
        )

    assert out.job_state == JobState.SUBMITTED
    assert len(captured_payloads) == 1
    assert captured_payloads[0]["screening_answers"] == {
        "shared_key": "per_job",
        "other": "val",
        "custom_q": "override_val",
    }


async def test_ssrf_bounded_dns_pool_and_redirect_interceptor() -> None:
    import asyncio
    import threading
    import time

    from playwright_runner.ssrf import async_validate_target_url, attach_ssrf_route_interceptor

    # 1. Stalled lookup in dedicated DNS pool times out cleanly without blocking fast lookup.
    release_stall = threading.Event()

    def _stalled_resolver(host: str) -> list[str]:
        if host == "stalled.example.com":
            release_stall.wait(timeout=2.0)
        return ["93.184.216.34"]

    try:
        ok_stalled, reason_stalled = await async_validate_target_url(
            "https://stalled.example.com/jobs",
            dns_resolver=_stalled_resolver,
            dns_timeout_seconds=0.05,
        )
        assert ok_stalled is False
        assert reason_stalled == "dns_timeout"

        ok_fast, reason_fast = await async_validate_target_url(
            "https://fast.example.com/jobs",
            dns_resolver=_stalled_resolver,
            dns_timeout_seconds=0.5,
        )
        assert ok_fast is True
        assert reason_fast is None
    finally:
        release_stall.set()
        await asyncio.sleep(0.05)

    # 2. Route interceptor pins HTTP IP, fulfills allowed redirects, and aborts blocked redirects.
    class _FakeContext:
        def __init__(self) -> None:
            self.handler: Any = None

        async def route(self, _pattern: str, handler: Any) -> None:
            self.handler = handler

    class _FakeResponse:
        def __init__(self, status: int, headers: dict[str, str] | None = None) -> None:
            self.status = status
            self.headers = headers or {}

    class _FakeRoute:
        def __init__(self, url: str, resp: _FakeResponse) -> None:
            self.request = type(
                "Req",
                (),
                {"url": url, "method": "POST", "headers": {}, "post_data_buffer": b"a=1"},
            )()
            self._resp = resp
            self.fetch_calls: list[dict[str, Any]] = []
            self.fulfilled: list[_FakeResponse] = []
            self.aborted: list[str] = []

        async def fetch(self, **kwargs: Any) -> _FakeResponse:
            self.fetch_calls.append(kwargs)
            return self._resp

        async def fulfill(self, *, response: _FakeResponse) -> None:
            self.fulfilled.append(response)

        async def abort(self, reason: str) -> None:
            self.aborted.append(reason)

    ctx = _FakeContext()
    await attach_ssrf_route_interceptor(
        ctx,
        dns_resolver=lambda h: (
            ["93.184.216.34"] if h == "boards.example.com" else ["169.254.169.254"]
        ),
    )

    allowed_redirect = _FakeRoute(
        "http://boards.example.com/old",
        _FakeResponse(303, {"location": "http://boards.example.com/new"}),
    )
    await ctx.handler(allowed_redirect)
    assert allowed_redirect.fetch_calls[0]["url"] == "http://93.184.216.34/old"
    assert allowed_redirect.fetch_calls[0]["headers"]["Host"] == "boards.example.com"
    assert len(allowed_redirect.fulfilled) == 1
    assert allowed_redirect.aborted == []

    blocked_redirect = _FakeRoute(
        "http://boards.example.com/old",
        _FakeResponse(302, {"location": "http://169.254.169.254/latest/meta-data/"}),
    )
    await ctx.handler(blocked_redirect)
    assert blocked_redirect.aborted == ["accessdenied"]
    assert blocked_redirect.fulfilled == []
    _ = time.monotonic()


async def test_playwright_rpc_hmac_auth_binds_payload_and_rejects_unauthenticated(
    tmp_path: Path,
) -> None:
    import hashlib
    import hmac
    import json
    import time as time_mod

    from playwright_runner.server import create_playwright_app

    secret = "super-secret-rpc-key-32bytes"
    app = create_playwright_app(
        dns_resolver=lambda _h: ["127.0.0.1"],
        artifacts_dir=tmp_path,
        rpc_secret=secret,
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://juab-playwright:8100"
    ) as http:
        # 1. Unauthenticated caller is rejected with 401.
        unauth = await http.post(
            "/rpc/submit",
            json={
                "job_id": str(uuid4()),
                "ats_platform": "greenhouse",
                "target_url": "https://boards.greenhouse.io/acme/jobs/1",
                "pdf_path": "resume.pdf",
                "screening_answers": {},
                "auto_submit": False,
            },
        )
        assert unauth.status_code == 401

        # 2. Tampered payload with valid signature for a different payload is rejected with 401.
        original_body = json.dumps(
            {
                "job_id": str(uuid4()),
                "ats_platform": "greenhouse",
                "target_url": "https://boards.greenhouse.io/acme/jobs/1",
                "pdf_path": "resume.pdf",
                "screening_answers": {},
                "auto_submit": False,
            },
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        ts = str(int(time_mod.time()))
        sig = hmac.new(
            secret.encode("utf-8"),
            f"{ts}./rpc/submit.".encode() + original_body,
            hashlib.sha256,
        ).hexdigest()
        tampered_body = original_body.replace(b"resume.pdf", b"other.pdf")
        tampered = await http.post(
            "/rpc/submit",
            content=tampered_body,
            headers={
                "Content-Type": "application/json",
                "X-Juab-Timestamp": ts,
                "X-Juab-Signature": sig,
            },
        )
        assert tampered.status_code == 401

        # 3. Signed request from AtsRpcClient authenticates and reaches SSRF/playbook layer.
        client = AtsRpcClient(
            base_url="http://juab-playwright:8100",
            client=http,
            rpc_secret=secret,
        )
        res = await client.render_page("http://127.0.0.1:8000/healthz")
        assert res.status == "SSRF_BLOCKED"


async def test_ats_rpc_requires_committed_approval_and_persists_missing_question() -> None:
    job_id = uuid4()
    job_row = MagicMock(
        job_id=job_id,
        state=JobState.AWAITING_APPROVAL.value,
        channel="playwright_ats",
        approved_at=None,
        approve_sensitive_fields=False,
        pdf_path="resumes/approved.pdf",
        missing_question=None,
        ats_req_id="REQ-AUTH",
        employer_entity="acme",
        canonical_url="https://boards.greenhouse.io/acme/jobs/auth",
        role_title="Backend Engineer",
        description_embedding=None,
        retry_count=0,
        screening_answers_override=None,
    )

    def _exec(stmt: Any, *_a: Any, **_kw: Any) -> MagicMock:
        if "applied_ledger" in str(stmt):
            return MagicMock(scalar_one_or_none=lambda: None, scalar_one=lambda: None)
        return MagicMock(scalar_one_or_none=lambda: job_row, scalar_one=lambda: job_row)

    session = AsyncMock()
    session.execute = AsyncMock(side_effect=_exec)
    session.add = MagicMock()
    tx = AsyncMock()
    tx.__aenter__.return_value = session
    tx.__aexit__.return_value = None
    session.begin = MagicMock(return_value=tx)
    session_factory = MagicMock()
    session_factory.return_value.__aenter__ = AsyncMock(return_value=session)
    session_factory.return_value.__aexit__ = AsyncMock(return_value=None)

    rpc = AtsRpcClient(settings=Settings(ENVIRONMENT="test"))

    # 1. Unapproved job (approved_at=None) is rejected.
    with pytest.raises(ValueError, match="no committed operator approval"):
        await rpc.submit_application(
            session_factory,
            job_id=job_id,
            ats_platform="greenhouse",
            target_url="https://boards.greenhouse.io/acme/jobs/auth",
            pdf_path="resumes/approved.pdf",
            screening_answers={"full_name": "Ada"},
            auto_submit=False,
        )

    # 2. Approved job with mismatched destination or pdf_path is rejected.
    job_row.state = JobState.VERIFIED.value
    job_row.approved_at = datetime.now(UTC)
    with pytest.raises(ValueError, match="target_url does not match"):
        await rpc.submit_application(
            session_factory,
            job_id=job_id,
            ats_platform="greenhouse",
            target_url="https://boards.greenhouse.io/acme/jobs/other",
            pdf_path="resumes/approved.pdf",
            screening_answers={"full_name": "Ada"},
            auto_submit=False,
        )

    # 3. Caller cannot bypass approve_sensitive_fields=False via approved_sensitive_fields arg.
    with pytest.raises(ValueError, match="Unapproved sensitive screening answers"):
        await rpc.submit_application(
            session_factory,
            job_id=job_id,
            ats_platform="greenhouse",
            target_url="https://boards.greenhouse.io/acme/jobs/auth",
            pdf_path="resumes/approved.pdf",
            screening_answers={"desired_salary": "120000"},
            auto_submit=True,
            approved_sensitive_fields=["desired_salary"],
        )

    # 4. PAUSED_QUESTION persists missing_question and clears approved_at.
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(
                200,
                json={"status": "PAUSED_QUESTION", "missing_question": "custom_work_auth"},
            )
        )
    ) as client:
        rpc_paused = AtsRpcClient(settings=Settings(ENVIRONMENT="test"), client=client)
        out = await rpc_paused.submit_application(
            session_factory,
            job_id=job_id,
            ats_platform="greenhouse",
            target_url="https://boards.greenhouse.io/acme/jobs/auth",
            pdf_path="resumes/approved.pdf",
            screening_answers={"full_name": "Ada"},
            auto_submit=False,
        )
    assert out.job_state == JobState.PAUSED_QUESTION
    assert out.missing_question == "custom_work_auth"
    assert job_row.missing_question == "custom_work_auth"
    assert job_row.approved_at is None

    # 5. Missing committed pdf_path on job blocks ATS dispatch.
    job_row.state = JobState.VERIFIED.value
    job_row.approved_at = datetime.now(UTC)
    job_row.pdf_path = None
    with pytest.raises(ValueError, match="has no committed pdf_path"):
        await rpc.submit_application(
            session_factory,
            job_id=job_id,
            ats_platform="greenhouse",
            target_url="https://boards.greenhouse.io/acme/jobs/auth",
            pdf_path="resumes/unreviewed.pdf",
            screening_answers={"full_name": "Ada"},
            auto_submit=False,
        )

    # 6. Runner SUBMIT_UNKNOWN status maps to JobState.SUBMIT_UNKNOWN without writing ledger.
    job_row.pdf_path = "resumes/approved.pdf"
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, json={"status": "SUBMIT_UNKNOWN"})
        )
    ) as client:
        rpc_unknown = AtsRpcClient(settings=Settings(ENVIRONMENT="test"), client=client)
        out_unknown = await rpc_unknown.submit_application(
            session_factory,
            job_id=job_id,
            ats_platform="greenhouse",
            target_url="https://boards.greenhouse.io/acme/jobs/auth",
            pdf_path="resumes/approved.pdf",
            screening_answers={"full_name": "Ada"},
            auto_submit=True,
        )
    assert out_unknown.job_state == JobState.SUBMIT_UNKNOWN
    assert out_unknown.ledger_written is False
