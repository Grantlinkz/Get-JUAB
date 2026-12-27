"""Unit tests for DualGatekeeper and ResumeTailor orchestration."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.core.budget import BudgetExceededError, BudgetGovernor
from src.core.config import Settings
from src.core.db import JobRow
from src.core.llm_router import LLMCallResult
from src.core.schemas.domain import JobSpec, JobState
from src.core.schemas.fixtures import MasterResume
from src.intelligence.gatekeeper import BulletCandidate, DualGatekeeper
from src.intelligence.tailor import ResumeTailor


def _load_master_resume() -> MasterResume:
    with open("seed/master_resume.json", encoding="utf-8") as fh:
        return MasterResume.model_validate(json.load(fh))


def _make_job_spec_and_row(*, channel: str | None = "playwright_ats") -> tuple[JobSpec, JobRow]:
    job_id = uuid4()
    now = datetime.now(UTC)
    spec = JobSpec(
        job_id=job_id,
        source_tier="tier_a",
        connector="greenhouse",
        canonical_url="https://boards.greenhouse.io/acme/jobs/123",
        company_name="Acme",
        employer_entity="acme",
        role_title="Senior Python Engineer",
        raw_description_sanitized="Seeking Python and PostgreSQL engineer.",
        state=JobState.GEO_APPROVED,
        discovered_at=now,
        trace_id="trace-tailor-1",
    )
    row = JobRow(
        job_id=job_id,
        source_tier="tier_a",
        connector="greenhouse",
        canonical_url="https://boards.greenhouse.io/acme/jobs/123",
        content_hash="a" * 64,
        company_name="Acme",
        employer_entity="acme",
        role_title="Senior Python Engineer",
        normalized_role_title="senior python engineer",
        raw_description_sanitized="Seeking Python and PostgreSQL engineer.",
        state=JobState.GEO_APPROVED.value,
        retry_count=0,
        channel=channel,
        trace_id="trace-tailor-1",
        discovered_at=now,
        state_entered_at=now,
        updated_at=now,
    )
    return spec, row


@pytest.mark.asyncio
async def test_dual_gatekeeper_short_circuits_numeric_failures_before_nli() -> None:
    router = AsyncMock()
    gk = DualGatekeeper(llm_router=router, settings=Settings(_env_file=None))
    session = AsyncMock()

    cands = [
        BulletCandidate(
            bullet_id="b1",
            source_text="Served 10000 users.",
            claim_text="Served 99000 users.",
        ),
        BulletCandidate(
            bullet_id="b2",
            source_text="Built FastAPI services.",
            claim_text="Built FastAPI services.",
        ),
    ]
    router.call_cloud = AsyncMock(
        return_value=LLMCallResult(
            content=json.dumps(
                {"audits": [{"source_bullet_id": "b2", "verdict": "ENTAILED", "reason": "ok"}]}
            ),
            model="anthropic/claude-3-5-haiku-latest",
            route="nli_judge",
            cost_usd=0.001,
            duration_ms=10.0,
        )
    )

    audits = await gk.evaluate(session, cands, job_id=uuid4(), trace_id="t1")
    assert audits[0].verdict == "EXAGGERATED"
    assert audits[0].numeric_check_passed is False
    assert audits[1].verdict == "ENTAILED"
    assert audits[1].numeric_check_passed is True
    # Only b2 should have been sent to NLI judge
    sent_payload = json.loads(router.call_cloud.call_args.kwargs["messages"][1]["content"])
    assert [item["source_bullet_id"] for item in sent_payload["items"]] == ["b2"]


@pytest.mark.asyncio
async def test_tailor_retries_twice_then_falls_back_to_master_and_routes_channel() -> None:
    master = _load_master_resume()
    bullets = [b for r in master.roles for b in r.bullets]
    bad_id = bullets[0].bullet_id

    settings = Settings(_env_file=None)
    budget = AsyncMock(spec=BudgetGovernor)
    budget.check_tailoring_app_cap = AsyncMock(return_value=0.01)
    budget.check_cloud_call_allowed = AsyncMock()
    budget.get_job_tailoring_spend = AsyncMock(return_value=0.02)

    router = AsyncMock()

    # Generator always returns an inflated rewrite for bad_id, clean for others
    async def fake_gen_or_judge(*args: object, **kwargs: object) -> LLMCallResult:
        stage = kwargs.get("stage", "")
        if stage in ("tailor", "tailor_retry"):
            user_msg = kwargs["messages"][1]["content"]  # type: ignore[index]
            raw_list = json.loads(user_msg.split("IMMUTABLE_MASTER_BULLETS:\n", 1)[1])
            rewrites = []
            for item in raw_list:
                bid = item["bullet_id"]
                text = "Inflated 999999999x impact" if bid == bad_id else item["source_text"]
                rewrites.append({"bullet_id": bid, "tailored_text": text, "relevance_score": 0.8})
            return LLMCallResult(
                content=json.dumps({"rewrites": rewrites}),
                model=settings.TAILOR_MODEL,
                route="tailor_generator",
                cost_usd=0.005,
                duration_ms=15.0,
            )
        # NLI judge approves anything that survived numeric validator
        items = json.loads(kwargs["messages"][1]["content"])["items"]  # type: ignore[index]
        return LLMCallResult(
            content=json.dumps(
                {
                    "audits": [
                        {
                            "source_bullet_id": i["source_bullet_id"],
                            "verdict": "ENTAILED",
                            "reason": "ok",
                        }
                        for i in items
                    ]
                }
            ),
            model=settings.NLI_JUDGE_MODEL,
            route="nli_judge",
            cost_usd=0.002,
            duration_ms=10.0,
        )

    router.call_local_first = AsyncMock(side_effect=fake_gen_or_judge)
    router.call_cloud = AsyncMock(side_effect=fake_gen_or_judge)
    gk = DualGatekeeper(llm_router=router, settings=settings)
    tailor = ResumeTailor(
        llm_router=router, gatekeeper=gk, budget_governor=budget, settings=settings
    )

    spec, row = _make_job_spec_and_row(channel=None)
    session = AsyncMock()
    session.add = MagicMock()

    transitions: list[JobState] = []

    async def fake_transition(
        _sess: object, _jid: object, target: JobState, **_kw: object
    ) -> JobRow:
        transitions.append(target)
        row.state = target.value
        return row

    with patch("src.intelligence.tailor.transition_job_state", side_effect=fake_transition):
        res = await tailor.process_job(session, job_row=row, job_spec=spec, master_resume=master)

    assert res.fallback_count == 1
    assert res.diffs[0].bullet_id == bad_id
    assert res.diffs[0].tailored_text == bullets[0].text
    assert transitions == [JobState.TAILORED, JobState.VERIFIED, JobState.NO_CHANNEL]


@pytest.mark.asyncio
async def test_tailor_budget_exceeded_defers_without_incrementing_retry_count() -> None:
    master = _load_master_resume()
    spec, row = _make_job_spec_and_row(channel="playwright_ats")
    row.retry_count = 1

    budget = AsyncMock(spec=BudgetGovernor)
    budget.check_tailoring_app_cap = AsyncMock(return_value=0.0)
    budget.check_cloud_call_allowed = AsyncMock(
        side_effect=BudgetExceededError(scope="daily_hard", spent_usd=1.65, limit_usd=1.60)
    )
    budget.get_job_tailoring_spend = AsyncMock(return_value=0.0)

    tailor = ResumeTailor(budget_governor=budget, settings=Settings(_env_file=None))
    session = AsyncMock()

    captured_kwargs: list[dict[str, object]] = []

    async def fake_transition(
        _sess: object, _jid: object, target: JobState, **kw: object
    ) -> JobRow:
        captured_kwargs.append({"target": target, **kw})
        row.state = target.value
        return row

    with patch("src.intelligence.tailor.transition_job_state", side_effect=fake_transition):
        res = await tailor.process_job(session, job_row=row, job_spec=spec, master_resume=master)

    assert res.deferred_for_budget is True
    assert res.final_state == JobState.RETRY
    assert row.retry_count == 1  # Never incremented toward FAILED
    assert "retry_count" not in captured_kwargs[0]
    assert captured_kwargs[0]["next_retry_at"] is not None
