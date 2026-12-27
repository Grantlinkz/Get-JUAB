"""Unit tests for Milestone 3 Calibrated Geo-Gate, PAVA calibrator, and drift monitor."""

from __future__ import annotations

from uuid import uuid4

import pytest

from src.core.config import Settings
from src.core.schemas.domain import GeoEvaluation, JobState
from src.intelligence.geo_gate import (
    GeoDriftMonitor,
    GeoGate,
    IsotonicCalibrator,
    compute_ece,
    compute_reliability_bins,
    wilson_ci,
)


def test_isotonic_calibrator_monotonicity_and_roundtrip() -> None:
    """PAVA produces monotonically non-decreasing probabilities and round-trips via dict."""
    raw_scores = [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9]
    labels = [0, 0, 1, 0, 1, 1, 0, 1, 1]
    cal = IsotonicCalibrator.fit(raw_scores, labels)
    preds = cal.predict_batch([0.05, 0.25, 0.45, 0.65, 0.85, 0.95])
    assert all(preds[i] <= preds[i + 1] for i in range(len(preds) - 1))
    assert all(0.0 <= p <= 1.0 for p in preds)

    restored = IsotonicCalibrator.from_dict(cal.to_dict())
    assert restored.predict_batch(raw_scores) == cal.predict_batch(raw_scores)

    # Merged block lookup: scores=[0.1, 0.2, 0.3], labels=[0, 1, 0] -> upper bounds [0.1, 0.3], values [0.0, 0.5]
    merged_cal = IsotonicCalibrator.fit([0.1, 0.2, 0.3], [0, 1, 0])
    assert merged_cal.predict(0.0) == pytest.approx(0.0)
    assert merged_cal.predict(0.1) == pytest.approx(0.0)
    assert merged_cal.predict(0.2) == pytest.approx(0.5)
    assert merged_cal.predict(0.3) == pytest.approx(0.5)
    assert merged_cal.predict(0.9) == pytest.approx(0.5)


def test_reliability_bins_wilson_ci_and_drift_monitor() -> None:
    """Verify reliability bins, ECE, and PSI drift detection."""
    low, high = wilson_ci(95, 100)
    assert 0.88 <= low <= 0.95 <= high <= 0.99

    base_scores = [0.9] * 50 + [0.1] * 50
    base_labels = [1] * 48 + [0] * 2 + [0] * 48 + [1] * 2
    bins = compute_reliability_bins(base_scores, base_labels, n_bins=10)
    ece = compute_ece(bins, len(base_scores))
    assert 0.0 <= ece < 0.1

    monitor = GeoDriftMonitor(psi_threshold=0.25, ece_threshold=0.10)
    no_drift = monitor.evaluate_drift(
        baseline_scores=base_scores,
        baseline_labels=base_labels,
        current_scores=base_scores,
        current_labels=base_labels,
    )
    assert no_drift.psi == pytest.approx(0.0, abs=1e-6)
    assert no_drift.drift_detected is False

    shifted_scores = [0.9] * 95 + [0.1] * 5
    shifted_labels = [0] * 50 + [1] * 50
    with_drift = monitor.evaluate_drift(
        baseline_scores=base_scores,
        baseline_labels=base_labels,
        current_scores=shifted_scores,
        current_labels=shifted_labels,
    )
    assert with_drift.psi >= 0.25
    assert with_drift.drift_detected is True


def test_geo_gate_three_way_routing() -> None:
    """Verify GeoGate routes ELIGIBLE/INELIGIBLE/AMBIGUOUS with overlap and confidence gates."""
    gate = GeoGate(settings=Settings(_env_file=None))

    approved = GeoEvaluation(
        eligible=True,
        authorization_verdict="ELIGIBLE",
        timezone_overlap_hours=5.0,
        evidence_span="Worldwide remote",
        confidence_method="isotonic_pava_v1",
        calibrated_score=0.92,
    )
    assert gate.route_evaluation(approved) == JobState.GEO_APPROVED

    # INELIGIBLE with < 3h overlap still routes to GEO_REJECTED (not GEO_REVIEW)
    rejected = GeoEvaluation(
        eligible=False,
        authorization_verdict="INELIGIBLE",
        timezone_overlap_hours=0.0,
        evidence_span="US Citizens only, PST",
        confidence_method="isotonic_pava_v1",
        calibrated_score=0.95,
    )
    assert gate.route_evaluation(rejected) == JobState.GEO_REJECTED

    low_overlap = GeoEvaluation(
        eligible=True,
        authorization_verdict="ELIGIBLE",
        timezone_overlap_hours=2.0,
        evidence_span="Remote EST",
        confidence_method="isotonic_pava_v1",
        calibrated_score=0.92,
    )
    assert gate.route_evaluation(low_overlap) == JobState.GEO_REVIEW

    low_conf = GeoEvaluation(
        eligible=True,
        authorization_verdict="ELIGIBLE",
        timezone_overlap_hours=6.0,
        evidence_span="Remote",
        confidence_method="isotonic_pava_v1",
        calibrated_score=0.75,
    )
    assert gate.route_evaluation(low_conf) == JobState.GEO_REVIEW

    ambiguous = GeoEvaluation(
        eligible=False,
        authorization_verdict="AMBIGUOUS",
        timezone_overlap_hours=6.0,
        evidence_span="No geo stated",
        confidence_method="isotonic_pava_v1",
        calibrated_score=0.95,
    )
    assert gate.route_evaluation(ambiguous) == JobState.GEO_REVIEW


@pytest.mark.asyncio
async def test_geo_gate_evaluate_job_handles_budget_exceeded() -> None:
    """BudgetExceededError defers evaluation without transitioning to FAILED."""
    from src.core.budget import BudgetExceededError

    class _BudgetRouter:
        async def call_cloud(self, *args: object, **kwargs: object) -> object:
            raise BudgetExceededError(scope="daily_hard", spent_usd=1.60, limit_usd=1.60)

        async def call_local_first(self, *args: object, **kwargs: object) -> object:
            raise BudgetExceededError(scope="daily_hard", spent_usd=1.60, limit_usd=1.60)

    class _DummySession:
        pass

    gate = GeoGate(llm_router=_BudgetRouter(), settings=Settings(_env_file=None))  # type: ignore[arg-type]
    res = await gate.evaluate_job(
        _DummySession(),  # type: ignore[arg-type]
        job_id=uuid4(),
        raw_description="Remote worldwide",
        persist=False,
    )
    assert res.deferred_for_budget is True
    assert res.target_state == JobState.LIVE_VERIFIED
    assert res.evaluation is None


@pytest.mark.asyncio
async def test_geo_gate_global_profile_prompt_and_calibrator_bypass() -> None:
    """Verify non-NG profiles render dynamically, bypass NG PAVA, and gate <0.90 to GEO_REVIEW."""
    from datetime import date

    from src.core.schemas.fixtures import CandidateFacts

    facts = CandidateFacts.model_validate(
        {
            "schema_version": "1.1.0",
            "updated_at": date(2026, 12, 13).isoformat(),
            "low_stakes_autofill": {
                "full_name": "Alex Rivera",
                "location": "New York, NY",
                "timezone": "America/New_York",
                "github_url": "https://github.com/alex",
                "linkedin_url": "https://linkedin.com/in/alex",
                "years_of_experience_per_technology": {"Python": 5},
            },
            "human_gated_sensitive_fields": {
                "requires_human_approval": True,
                "work_authorization_by_country": {"US": "citizen", "CA": "requires_sponsorship"},
                "visa_sponsorship_required": False,
                "desired_salary_range": {
                    "as_of_date": "2026-12-13",
                    "usd_annual_min": 140000,
                    "usd_annual_max": 180000,
                    "currency_preference": "USD",
                },
                "notice_period": {"days": 14, "negotiable": True},
                "willingness_to_relocate": {
                    "remote_preferred": True,
                    "open_to_relocation_with_sponsorship": False,
                    "preferred_regions": ["United States", "North America Remote"],
                },
            },
        }
    )

    class _MockResult:
        def __init__(self, content: str) -> None:
            self.content = content
            self.cost_usd = 0.001

    class _MockRouter:
        async def call_local_first(self, *args: object, **kwargs: object) -> _MockResult:
            return _MockResult(
                '{"eligible": true, "authorization_verdict": "ELIGIBLE", '
                '"timezone_overlap_hours": 6.0, "evidence_span": "US remote", "raw_confidence": 0.87}'
            )

    class _DummySession:
        pass

    ng_calibrator = IsotonicCalibrator.fit([0.2, 0.87], [0, 1])
    us_settings = Settings(
        _env_file=None,
        CANDIDATE_COUNTRY="US",
        CANDIDATE_TIMEZONE="America/New_York",
        CANDIDATE_WORKING_HOURS="09:00-17:30",
        GEO_MIN_TIMEZONE_OVERLAP_HOURS=4.0,
    )
    gate = GeoGate(
        llm_router=_MockRouter(),  # type: ignore[arg-type]
        calibrator=ng_calibrator,
        settings=us_settings,
        candidate_facts=facts,
    )

    assert "America/New_York" in gate.system_prompt
    assert "US: citizen" in gate.system_prompt
    assert "Nigeria" not in gate.system_prompt

    res = await gate.evaluate_job(
        _DummySession(),  # type: ignore[arg-type]
        job_id=uuid4(),
        raw_description="Remote US only",
        persist=False,
    )
    assert res.evaluation is not None
    # Nigeria calibrator was bypassed -> raw_cloud_v1, and 0.87 < 0.90 -> GEO_REVIEW
    assert res.evaluation.confidence_method == "raw_cloud_v1"
    assert res.evaluation.calibrated_score == pytest.approx(0.87)
    assert res.target_state == JobState.GEO_REVIEW
