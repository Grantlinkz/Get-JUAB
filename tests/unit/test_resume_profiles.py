"""Unit and API tests for multi-resume profiles, upload hardening, and snapshot safety."""

from __future__ import annotations

import io
import json
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pymupdf
import pytest

from src.core.config import Settings
from src.core.db import JobRow, ResumeProfileRow, TailoringAuditRow
from src.core.llm_router import LLMCallResult
from src.core.logging import redact_sensitive_fields
from src.core.schemas.domain import JobState
from src.intelligence.numeric_validator import extract_bullet_metrics
from src.intelligence.prefilter import DeterministicHashEmbedder
from src.intelligence.resume_parser import (
    MAX_PDF_PAGES,
    MAX_RESUME_UPLOAD_BYTES,
    ResumeUploadValidationError,
    normalize_resume_text,
    validate_upload_bytes,
)
from src.main import create_app
from src.synthesis.renderer import PDFRenderer, RenderedPDF, ResumeSynthesizer


class _FakePdfRenderer(PDFRenderer):
    def render_pdf(self, html: str) -> RenderedPDF:
        del html
        return RenderedPDF(pdf_bytes=b"%PDF-1.4\n%fake\n", page_count=1)


class _FakeLLMRouter:
    def __init__(self, parsed_payload: dict[str, Any]) -> None:
        self._payload = parsed_payload
        self.calls: list[str] = []

    async def call_local_first(self, _session: Any, *, stage: str, **_kwargs: Any) -> LLMCallResult:
        self.calls.append(stage)
        if stage == "resume_parse":
            return LLMCallResult(
                content=json.dumps(self._payload),
                model="fake-mini",
                route="cloud",
                cost_usd=0.001,
                duration_ms=12.0,
            )
        return LLMCallResult(
            content=json.dumps({"keywords": ["python", "fastapi", "pytorch", "hallucinated_rust"]}),
            model="fake-mini",
            route="cloud",
            cost_usd=0.0005,
            duration_ms=8.0,
        )


class _FakeResult:
    def __init__(self, rows: list[Any] | None = None, scalar: Any = None) -> None:
        self._rows = rows or []
        self._scalar = scalar

    def scalar_one(self) -> Any:
        return self._scalar

    def scalar_one_or_none(self) -> Any:
        if self._rows:
            return self._rows[0]
        return self._scalar

    def scalars(self) -> _FakeResult:
        return self

    def all(self) -> list[Any]:
        return list(self._rows)


class _FakeSession:
    def __init__(self, store: dict[str, Any]) -> None:
        self.store = store
        self.bind = None
        self.advisory_locks: list[int] = []

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *_args: Any) -> None:
        return None

    def begin(self) -> _FakeSession:
        return self

    def add(self, obj: Any) -> None:
        if isinstance(obj, ResumeProfileRow):
            self.store["profiles"].append(obj)
        elif isinstance(obj, JobRow):
            self.store["jobs"].append(obj)

    async def delete(self, obj: Any) -> None:
        if isinstance(obj, ResumeProfileRow):
            self.store["profiles"] = [
                p for p in self.store["profiles"] if p.profile_id != obj.profile_id
            ]

    async def flush(self) -> None:
        return None

    async def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> _FakeResult:
        sql_str = str(stmt)
        if "pg_advisory_xact_lock" in sql_str:
            if params and "key" in params:
                self.advisory_locks.append(int(params["key"]))
            return _FakeResult(scalar=1)

        if "FROM spend_ledger" in sql_str:
            return _FakeResult(scalar=self.store.get("parse_spend_count", 0))

        if "FROM applied_ledger" in sql_str:
            return _FakeResult(scalar=0)

        if "FROM jobs" in sql_str:
            if "count(" in sql_str.lower():
                pid = self._extract_uuid_param(stmt)
                cnt = sum(1 for j in self.store["jobs"] if j.matched_profile_id == pid)
                return _FakeResult(scalar=cnt)
            jid = self._extract_uuid_param(stmt)
            rows = [j for j in self.store["jobs"] if j.job_id == jid]
            return _FakeResult(rows=rows)

        if "FROM tailoring_audits" in sql_str:
            jid = self._extract_uuid_param(stmt)
            rows = [a for a in self.store["audits"] if a.job_id == jid]
            return _FakeResult(rows=rows)

        if "FROM resume_profiles" in sql_str:
            if "count(" in sql_str.lower():
                cnt = sum(1 for p in self.store["profiles"] if p.archived_at is None)
                return _FakeResult(scalar=cnt)
            pid = self._extract_uuid_param(stmt)
            if pid is not None:
                rows = [
                    p
                    for p in self.store["profiles"]
                    if p.profile_id == pid
                    and ("archived_at IS NULL" not in sql_str or p.archived_at is None)
                ]
                if sql_str.splitlines()[0].strip() == "SELECT resume_profiles.name":
                    return _FakeResult(rows=[r.name for r in rows])
                return _FakeResult(rows=rows)
            rows = [p for p in self.store["profiles"] if p.archived_at is None]
            return _FakeResult(rows=rows)

        return _FakeResult()

    @staticmethod
    def _extract_uuid_param(stmt: Any) -> UUID | None:
        try:
            compiled = stmt.compile()
            for val in compiled.params.values():
                if isinstance(val, UUID):
                    return val
        except Exception:
            pass
        return None


def _sample_resume_dict(
    *, email: str = "dev@example.com", recent_bullets: int = 2
) -> dict[str, Any]:
    bullets = [
        {
            "bullet_id": "b1",
            "text": "Built FastAPI services handling 50k requests/day at 45 ms p99.",
            "metrics": [],
            "skills": ["Python", "FastAPI"],
        }
    ]
    if recent_bullets >= 2:
        bullets.append(
            {
                "bullet_id": "b2",
                "text": "Reduced PostgreSQL query latency by 30% across 12 tables.",
                "metrics": [],
                "skills": ["PostgreSQL"],
            }
        )
    return {
        "schema_version": "1.0.0",
        "profile": {
            "full_name": "Ada Lovelace",
            "headline": "Backend & AI Engineer",
            "location": "Lagos, Nigeria",
            "timezone": "Africa/Lagos",
            "utc_offset_hours": 1,
            "email": email,
            "phone": "+2348000000001",
            "github_url": "https://github.com/ada",
            "linkedin_url": "https://linkedin.com/in/ada",
            "summary": "Backend engineer specializing in Python and PostgreSQL.",
        },
        "roles": [
            {
                "role_id": "r1",
                "company": "Acme Corp",
                "title": "Senior Backend Engineer",
                "location": "Remote",
                "start_date": "2023-01",
                "end_date": None,
                "is_recent": True,
                "bullets": bullets,
            }
        ],
        "skills": ["Python", "FastAPI", "PostgreSQL", "PyTorch"],
        "education": [
            {
                "institution": "University of Lagos",
                "degree": "B.Sc. Computer Science",
                "graduation_year": 2020,
                "location": "Lagos",
            }
        ],
    }


def _make_app(
    store: dict[str, Any],
    tmp_path: Path,
    *,
    parse_dict: dict[str, Any] | None = None,
    tenant_id: UUID | None = None,
):
    settings = Settings(ENVIRONMENT="test", DATABASE_URL="postgresql+asyncpg://u:p@localhost/db")

    def _sf() -> _FakeSession:
        return _FakeSession(store)

    app = create_app(settings=settings, session_factory=_sf)  # type: ignore[arg-type]
    app.state.artifacts_dir = tmp_path / "artifacts"
    app.state.artifacts_dir.mkdir(parents=True, exist_ok=True)
    app.state.resume_synthesizer = ResumeSynthesizer(pdf_renderer=_FakePdfRenderer())
    app.state.profile_embedder = DeterministicHashEmbedder(dim=1536)
    app.state.llm_router = _FakeLLMRouter(parse_dict or _sample_resume_dict())
    master_path = tmp_path / "master_resume.json"
    master_path.write_text(json.dumps(_sample_resume_dict()), encoding="utf-8")
    app.state.master_resume_path = master_path

    from src.core.auth import AuthenticatedTenant, get_current_tenant
    from src.core.db import LEGACY_TENANT_UUID

    resolved_tenant_id = tenant_id if tenant_id is not None else LEGACY_TENANT_UUID

    async def _fake_tenant() -> AuthenticatedTenant:
        return AuthenticatedTenant(
            user_id=resolved_tenant_id,
            clerk_user_id="test_user",
            email="test@example.com",
            country="NG",
            timezone="Africa/Lagos",
            working_hours="09:00-18:00",
            onboarding_completed=True,
            plan="managed",
        )

    app.dependency_overrides[get_current_tenant] = _fake_tenant
    return app


def test_extract_bullet_metrics_normalizes_unitless_counts() -> None:
    metrics = extract_bullet_metrics("Led 4 engineers to process 12k jobs at 99.5% uptime in 45 ms")
    units = {m.raw: m.unit for m in metrics}
    assert units["4"] == "count"
    assert units["12k"] == "count"
    assert units["99.5%"] == "%"
    assert units["45 ms"] == "ms"
    assert all(len(m.unit) >= 1 for m in metrics)


def test_normalize_resume_text_strips_ligatures_and_zero_width() -> None:
    raw = "Ef\ufb01cient work\u200bflows with \ufb02exible pipelines"
    cleaned = normalize_resume_text(raw)
    assert "Efficient" in cleaned
    assert "flexible" in cleaned
    assert "\u200b" not in cleaned


def test_upload_hardening_rejects_oversize_magic_bytes_zip_bomb_and_pages() -> None:
    with pytest.raises(ResumeUploadValidationError, match="maximum allowed size"):
        validate_upload_bytes("cv.txt", b"a" * (MAX_RESUME_UPLOAD_BYTES + 1))

    with pytest.raises(ResumeUploadValidationError, match="Invalid PDF magic bytes"):
        validate_upload_bytes("cv.pdf", b"NOTAPDF")

    with pytest.raises(ResumeUploadValidationError, match="Invalid DOCX ZIP magic bytes"):
        validate_upload_bytes("cv.docx", b"NOTAZIP")

    # DOCX ZIP bomb (> 20 MB uncompressed)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", b"<doc/>")
        zf.writestr("word/huge.bin", b"A" * (21 * 1024 * 1024))
    with pytest.raises(ResumeUploadValidationError, match="uncompressed payload"):
        validate_upload_bytes("bomb.docx", buf.getvalue())

    # PDF > 10 pages
    doc = pymupdf.open()
    for _ in range(MAX_PDF_PAGES + 1):
        doc.new_page()
    pdf_bytes = doc.tobytes()
    doc.close()
    from src.intelligence.resume_parser import _extract_pdf_text_sync

    with pytest.raises(ResumeUploadValidationError, match="exceeding limit"):
        _extract_pdf_text_sync(pdf_bytes)


def test_logging_redacts_resume_json_and_snapshot() -> None:
    event = redact_sensitive_fields(
        None,
        "info",
        {
            "event": "test",
            "resume_json": {"profile": {"email": "secret@example.com"}},
            "matched_profile_snapshot": {"roles": []},
            "profile_id": "abc",
        },
    )
    assert event["resume_json"] == "[REDACTED]"
    assert event["matched_profile_snapshot"] == "[REDACTED]"
    assert event["profile_id"] == "abc"


@pytest.mark.asyncio
async def test_resume_crud_cap_replace_archive_and_snapshot_safety(tmp_path: Path) -> None:
    store: dict[str, Any] = {"profiles": [], "jobs": [], "audits": [], "parse_spend_count": 0}
    app = _make_app(store, tmp_path)
    resume_bytes = json.dumps(_sample_resume_dict()).encode("utf-8")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Upload 5 profiles
        created_ids: list[str] = []
        for idx in range(5):
            resp = await client.post(
                "/v1/resumes",
                files={"file": (f"r{idx}.json", resume_bytes, "application/json")},
                data={
                    "name": f"Profile {idx}",
                    "keywords": "python, fastapi",
                    "auto_generate_keywords": "true",
                },
            )
            assert resp.status_code == 201, resp.text
            created_ids.append(resp.json()["profile"]["profile_id"])

        # 6th profile hits max-5 cap
        resp_6 = await client.post(
            "/v1/resumes",
            files={"file": ("r5.json", resume_bytes, "application/json")},
            data={"name": "Profile 5"},
        )
        assert resp_6.status_code == 422

        # Delete unreferenced profile -> hard deleted, frees slot
        del_unref = await client.delete(f"/v1/resumes/{created_ids[0]}")
        assert del_unref.status_code == 200
        assert del_unref.json()["action"] == "deleted"

        # Now we can upload another profile
        resp_readd = await client.post(
            "/v1/resumes",
            files={"file": ("r_new.json", resume_bytes, "application/json")},
            data={"name": "Profile Replacement"},
        )
        assert resp_readd.status_code == 201, resp_readd.text
        target_pid = UUID(created_ids[1])

        # Reference target_pid from a job with a frozen snapshot
        job_id = uuid4()
        snap_resume = _sample_resume_dict(email="snapshot@example.com")
        pdf_rel = f"{job_id}/resume.pdf"
        pdf_full = app.state.artifacts_dir / pdf_rel
        pdf_full.parent.mkdir(parents=True, exist_ok=True)
        pdf_full.write_bytes(b"%PDF-1.4\n%original\n")

        store["jobs"].append(
            JobRow(
                job_id=job_id,
                source_tier="tier_a",
                connector="greenhouse",
                canonical_url="https://boards.greenhouse.io/acme/jobs/1",
                content_hash="h" * 64,
                company_name="Acme",
                employer_entity="acme",
                role_title="Backend Engineer",
                normalized_role_title="backend engineer",
                raw_description_sanitized="Python FastAPI",
                state=JobState.AWAITING_APPROVAL.value,
                channel="playwright_ats",
                matched_profile_id=target_pid,
                matched_keywords=["python", "fastapi"],
                matched_profile_snapshot=snap_resume,
                pdf_path=pdf_rel,
                pdf_page_count=1,
                trace_id="trace-1",
                discovered_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )
        store["audits"].append(
            TailoringAuditRow(
                audit_id=uuid4(),
                job_id=job_id,
                bullet_id="b1",
                original_text="Built FastAPI services handling 50k requests/day at 45 ms p99.",
                tailored_text="Built FastAPI services handling 50k requests/day at 45 ms p99.",
                entailment_verdict="ENTAILED",
                numeric_check_passed=True,
                relevance_score=0.95,
                retry_count=0,
                fallback_to_master=False,
            )
        )

        # Replace profile in-place via PUT -> increments version
        put_resp = await client.put(
            f"/v1/resumes/{target_pid}",
            files={
                "file": (
                    "updated.json",
                    json.dumps(_sample_resume_dict(email="new@example.com")).encode("utf-8"),
                    "application/json",
                )
            },
            data={"auto_generate_keywords": "false"},
        )
        assert put_resp.status_code == 200
        assert put_resp.json()["profile"]["version"] == 2

        # Archive referenced profile -> soft-deleted (frees slot)
        del_ref = await client.delete(f"/v1/resumes/{target_pid}")
        assert del_ref.status_code == 200
        assert del_ref.json()["action"] == "archived"

        # Lead diff still preserves the frozen snapshot
        diff_resp = await client.get(f"/v1/leads/{job_id}/diff")
        assert diff_resp.status_code == 200
        diff_json = diff_resp.json()
        assert diff_json["matched_profile_snapshot"]["profile"]["email"] == "snapshot@example.com"
        assert diff_json["matched_keywords"] == ["python", "fastapi"]

        # Approve lead with edited bullet re-renders using snapshot
        approve_resp = await client.post(
            f"/v1/leads/{job_id}/approve",
            json={
                "edited_bullets": {
                    "b1": "Built FastAPI services handling 40k requests/day at 45 ms p99."
                },
                "approve_sensitive_fields": False,
                "dwell_seconds": 15.0,
            },
        )
        assert approve_resp.status_code == 200
        assert approve_resp.json()["state"] == "VERIFIED"

        # Serve rendered PDF safely
        pdf_resp = await client.get(f"/v1/leads/{job_id}/pdf")
        assert pdf_resp.status_code == 200
        assert pdf_resp.headers["content-type"] == "application/pdf"
        assert pdf_resp.content.startswith(b"%PDF-1.4")

        # Path traversal attempt blocked
        store["jobs"][0].pdf_path = "../../etc/passwd"
        bad_pdf_resp = await client.get(f"/v1/leads/{job_id}/pdf")
        assert bad_pdf_resp.status_code == 403


@pytest.mark.asyncio
async def test_recent_role_bullet_guard_and_daily_parse_quota(tmp_path: Path) -> None:
    store: dict[str, Any] = {"profiles": [], "jobs": [], "audits": [], "parse_spend_count": 0}
    app = _make_app(store, tmp_path, parse_dict=_sample_resume_dict(recent_bullets=1))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/v1/resumes",
            files={"file": ("cv.txt", b"Senior Backend Engineer at Acme Corp", "text/plain")},
            data={"name": "SWE"},
        )
        assert resp.status_code == 201
        data = resp.json()
        assert data["profile"]["is_confirmed"] is False
        assert data["profile"]["resume_json"]["roles"][0]["is_recent"] is False
        assert any("< 2 bullets" in w for w in data["warnings"])

        # Daily parse limit reached -> 429
        store["parse_spend_count"] = 20
        quota_resp = await client.post(
            "/v1/resumes",
            files={"file": ("cv2.txt", b"Another resume", "text/plain")},
            data={"name": "SWE 2"},
        )
        assert quota_resp.status_code == 429


@pytest.mark.asyncio
async def test_create_resume_assigns_authenticated_nonlegacy_tenant(tmp_path: Path) -> None:
    nonlegacy_tenant_id = UUID("00000000-0000-0000-0000-000000000042")
    store: dict[str, Any] = {"profiles": [], "jobs": [], "audits": [], "parse_spend_count": 0}
    app = _make_app(store, tmp_path, tenant_id=nonlegacy_tenant_id)
    resume_bytes = json.dumps(_sample_resume_dict()).encode("utf-8")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/v1/resumes",
            files={"file": ("tenant.json", resume_bytes, "application/json")},
            data={"name": "Tenant Profile"},
        )
        assert resp.status_code == 201, resp.text
        assert len(store["profiles"]) == 1
        assert store["profiles"][0].user_id == nonlegacy_tenant_id
