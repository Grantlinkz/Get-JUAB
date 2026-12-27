"""Calibrated Geo-Gate (PAVA isotonic calibration, reliability metrics, and drift monitor)."""

from __future__ import annotations

import json
import math
from bisect import bisect_left
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

import httpx
from pydantic import Field, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.budget import BudgetExceededError
from src.core.candidate_profile import CandidateGeoProfile, resolve_candidate_geo_profile
from src.core.config import Settings, get_settings
from src.core.db import JobRow
from src.core.llm_router import LiteLLMRouter, is_local_transport_error
from src.core.logging import get_logger
from src.core.metrics import GEO_GATE_OUTCOMES_TOTAL
from src.core.schemas.domain import GeoEvaluation, JobState, StrictModel
from src.core.schemas.fixtures import CandidateFacts
from src.intelligence.sanitizer import wrap_untrusted_context
from src.queue.state_machine import retry_or_fail_job, transition_job_state

logger = get_logger(__name__)

_DEFAULT_GEO_PROMPT_PATH = Path(__file__).resolve().parents[2] / "prompts" / "geo_eval_v1.txt"


class _RawGeoResponse(StrictModel):
    eligible: bool
    authorization_verdict: Literal["ELIGIBLE", "INELIGIBLE", "AMBIGUOUS"]
    timezone_overlap_hours: float = Field(ge=0.0, le=24.0)
    evidence_span: str = Field(min_length=1)
    raw_confidence: float = Field(ge=0.0, le=1.0)


@dataclass(frozen=True, slots=True)
class ReliabilityBin:
    """Single reliability diagram bin with 95% Wilson confidence interval."""

    bin_index: int
    lower_bound: float
    upper_bound: float
    count: int
    mean_confidence: float
    empirical_accuracy: float
    ci_low: float
    ci_high: float


@dataclass(frozen=True, slots=True)
class DriftReport:
    """Population Stability Index (PSI) and ECE calibration drift report."""

    psi: float
    baseline_ece: float
    current_ece: float
    ece_delta: float
    drift_detected: bool


@dataclass(frozen=True, slots=True)
class GeoGateResult:
    """Result of running `GeoGate.evaluate_job`."""

    job_id: UUID | None
    evaluation: GeoEvaluation | None
    target_state: JobState
    raw_confidence: float
    cost_usd: float
    deferred_for_budget: bool = False


def wilson_ci(count: int, total: int, z: float = 1.959963984540054) -> tuple[float, float]:
    """Compute 95% Wilson score confidence interval for a binomial proportion."""
    if total <= 0:
        return (0.0, 1.0)
    p = count / total
    z2 = z * z
    denom = 1.0 + z2 / total
    center = (p + z2 / (2.0 * total)) / denom
    half_width = (z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * total)) / total)) / denom
    return (max(0.0, center - half_width), min(1.0, center + half_width))


class IsotonicCalibrator:
    """Pure-Python Pool Adjacent Violators Algorithm (PAVA) probability calibrator."""

    def __init__(
        self,
        *,
        x_thresholds: Sequence[float] = (0.0, 1.0),
        y_values: Sequence[float] = (0.0, 1.0),
    ) -> None:
        if len(x_thresholds) != len(y_values) or not x_thresholds:
            raise ValueError("x_thresholds and y_values must have equal non-zero length")
        self._x = tuple(float(v) for v in x_thresholds)
        self._y = tuple(max(0.0, min(1.0, float(v))) for v in y_values)

    @property
    def x_thresholds(self) -> tuple[float, ...]:
        """Sorted block upper-bound thresholds."""
        return self._x

    @property
    def y_values(self) -> tuple[float, ...]:
        """Monotonically non-decreasing calibrated probabilities."""
        return self._y

    @classmethod
    def fit(cls, scores: Sequence[float], labels: Sequence[int | bool]) -> IsotonicCalibrator:
        """Fit a monotonically non-decreasing step calibration via PAVA."""
        if len(scores) != len(labels) or not scores:
            raise ValueError("scores and labels must have equal non-zero length")

        paired = sorted(
            (max(0.0, min(1.0, float(s))), 1.0 if bool(lbl) else 0.0)
            for s, lbl in zip(scores, labels, strict=True)
        )

        # Each block is [sum_y, count, x_max]
        blocks: list[list[float]] = []
        for x_val, y_val in paired:
            if blocks and blocks[-1][2] == x_val:
                blocks[-1][0] += y_val
                blocks[-1][1] += 1.0
            else:
                blocks.append([y_val, 1.0, x_val])

            while len(blocks) >= 2:
                prev_mean = blocks[-2][0] / blocks[-2][1]
                curr_mean = blocks[-1][0] / blocks[-1][1]
                if prev_mean <= curr_mean:
                    break
                last = blocks.pop()
                blocks[-1][0] += last[0]
                blocks[-1][1] += last[1]
                blocks[-1][2] = last[2]

        x_thresholds = [b[2] for b in blocks]
        y_values = [b[0] / b[1] for b in blocks]
        return cls(x_thresholds=x_thresholds, y_values=y_values)

    def predict(self, score: float) -> float:
        """Map a raw score in `[0, 1]` to its calibrated probability."""
        clamped = max(0.0, min(1.0, float(score)))
        idx = bisect_left(self._x, clamped)
        if idx >= len(self._x):
            return self._y[-1]
        return self._y[idx]

    def predict_batch(self, scores: Sequence[float]) -> list[float]:
        """Calibrate a sequence of raw scores."""
        return [self.predict(s) for s in scores]

    def to_dict(self) -> dict[str, Any]:
        """Serialize calibrator parameters to a JSON-safe dictionary."""
        return {
            "x_thresholds": list(self._x),
            "y_values": list(self._y),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> IsotonicCalibrator:
        """Restore a serialized `IsotonicCalibrator`."""
        return cls(
            x_thresholds=payload["x_thresholds"],
            y_values=payload["y_values"],
        )


def compute_reliability_bins(
    calibrated_scores: Sequence[float],
    labels: Sequence[int | bool],
    *,
    n_bins: int = 10,
) -> list[ReliabilityBin]:
    """Bin calibrated probabilities into `[0, 1]` intervals with 95% Wilson CIs."""
    if len(calibrated_scores) != len(labels):
        raise ValueError("calibrated_scores and labels must have equal length")
    if n_bins <= 0:
        raise ValueError("n_bins must be positive")

    bin_scores: list[list[float]] = [[] for _ in range(n_bins)]
    bin_labels: list[list[int]] = [[] for _ in range(n_bins)]

    for score, label in zip(calibrated_scores, labels, strict=True):
        s = max(0.0, min(1.0, float(score)))
        idx = min(n_bins - 1, int(s * n_bins))
        bin_scores[idx].append(s)
        bin_labels[idx].append(1 if bool(label) else 0)

    bins: list[ReliabilityBin] = []
    for idx in range(n_bins):
        low = idx / n_bins
        high = (idx + 1) / n_bins
        count = len(bin_scores[idx])
        if count == 0:
            bins.append(
                ReliabilityBin(
                    bin_index=idx,
                    lower_bound=low,
                    upper_bound=high,
                    count=0,
                    mean_confidence=0.0,
                    empirical_accuracy=0.0,
                    ci_low=0.0,
                    ci_high=1.0,
                )
            )
            continue
        positives = sum(bin_labels[idx])
        mean_conf = sum(bin_scores[idx]) / count
        acc = positives / count
        ci_low, ci_high = wilson_ci(positives, count)
        bins.append(
            ReliabilityBin(
                bin_index=idx,
                lower_bound=low,
                upper_bound=high,
                count=count,
                mean_confidence=mean_conf,
                empirical_accuracy=acc,
                ci_low=ci_low,
                ci_high=ci_high,
            )
        )
    return bins


def compute_ece(bins: Sequence[ReliabilityBin], total: int) -> float:
    """Compute Expected Calibration Error (ECE) across reliability bins."""
    if total <= 0:
        return 0.0
    return sum((b.count / total) * abs(b.empirical_accuracy - b.mean_confidence) for b in bins)


def compute_psi(
    baseline_scores: Sequence[float],
    current_scores: Sequence[float],
    *,
    n_bins: int = 10,
    eps: float = 1e-6,
) -> float:
    """Compute Population Stability Index (PSI) between baseline and incoming score distributions."""
    if not baseline_scores or not current_scores:
        return 0.0
    if n_bins <= 0:
        raise ValueError("n_bins must be positive")

    base_counts = [0] * n_bins
    curr_counts = [0] * n_bins

    for s in baseline_scores:
        idx = min(n_bins - 1, int(max(0.0, min(1.0, float(s))) * n_bins))
        base_counts[idx] += 1
    for s in current_scores:
        idx = min(n_bins - 1, int(max(0.0, min(1.0, float(s))) * n_bins))
        curr_counts[idx] += 1

    base_total = len(baseline_scores)
    curr_total = len(current_scores)
    psi = 0.0
    for b_cnt, c_cnt in zip(base_counts, curr_counts, strict=True):
        p_base = max(eps, b_cnt / base_total)
        p_curr = max(eps, c_cnt / curr_total)
        psi += (p_curr - p_base) * math.log(p_curr / p_base)
    return max(0.0, psi)


class GeoDriftMonitor:
    """Monitors score-distribution shift (PSI) and calibration degradation (ECE)."""

    def __init__(self, *, psi_threshold: float = 0.25, ece_threshold: float = 0.10) -> None:
        self._psi_threshold = psi_threshold
        self._ece_threshold = ece_threshold

    def evaluate_drift(
        self,
        *,
        baseline_scores: Sequence[float],
        baseline_labels: Sequence[int | bool],
        current_scores: Sequence[float],
        current_labels: Sequence[int | bool],
        n_bins: int = 10,
    ) -> DriftReport:
        """Compare baseline and current batches for PSI and ECE drift."""
        base_bins = compute_reliability_bins(baseline_scores, baseline_labels, n_bins=n_bins)
        curr_bins = compute_reliability_bins(current_scores, current_labels, n_bins=n_bins)
        baseline_ece = compute_ece(base_bins, len(baseline_scores))
        current_ece = compute_ece(curr_bins, len(current_scores))
        psi = compute_psi(baseline_scores, current_scores, n_bins=n_bins)
        drift_detected = psi >= self._psi_threshold or current_ece >= self._ece_threshold
        return DriftReport(
            psi=psi,
            baseline_ece=baseline_ece,
            current_ece=current_ece,
            ece_delta=current_ece - baseline_ece,
            drift_detected=drift_detected,
        )


def _parse_geo_response(raw_json: str) -> _RawGeoResponse:
    cleaned = raw_json.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        if cleaned.lower().startswith("json"):
            cleaned = cleaned[4:].strip()
    return _RawGeoResponse.model_validate(json.loads(cleaned))


def _render_geo_prompt(template: str, profile: CandidateGeoProfile) -> str:
    """Render `geo_eval_v1.txt` placeholders safely without breaking literal JSON braces."""
    replacements = {
        "{candidate_country}": profile.country,
        "{candidate_timezone}": profile.timezone,
        "{candidate_working_hours}": profile.working_hours,
        "{min_overlap_hours}": f"{profile.min_overlap_hours:.1f}",
        "{work_authorization_summary}": profile.format_work_authorization_summary(),
        "{preferred_regions}": profile.format_preferred_regions(),
    }
    rendered = template
    for token, value in replacements.items():
        rendered = rendered.replace(token, value)
    return rendered


class GeoGate:
    """Calibrated GeoEvaluation gate routing leads to GEO_APPROVED, GEO_REVIEW, or GEO_REJECTED."""

    def __init__(
        self,
        *,
        llm_router: LiteLLMRouter | None = None,
        calibrator: IsotonicCalibrator | None = None,
        calibrator_is_custom: bool = False,
        settings: Settings | None = None,
        prompt_path: Path | None = None,
        candidate_facts: CandidateFacts | None = None,
        facts_path: Path | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._llm_router = llm_router or LiteLLMRouter(settings=self._settings)
        is_default_ng = (
            self._settings.CANDIDATE_TIMEZONE == "Africa/Lagos"
            and self._settings.CANDIDATE_COUNTRY == "NG"
        )
        if calibrator is not None and not is_default_ng and not calibrator_is_custom:
            logger.warning(
                "geo_calibrator_bypassed_for_non_default_region",
                candidate_country=self._settings.CANDIDATE_COUNTRY,
                candidate_timezone=self._settings.CANDIDATE_TIMEZONE,
                stage="geo_gate",
            )
            self._calibrator: IsotonicCalibrator | None = None
        else:
            self._calibrator = calibrator
        self._profile = resolve_candidate_geo_profile(
            self._settings,
            candidate_facts,
            facts_path=facts_path,
        )
        path = prompt_path or _DEFAULT_GEO_PROMPT_PATH
        self._system_prompt = _render_geo_prompt(path.read_text(encoding="utf-8"), self._profile)

    @property
    def system_prompt(self) -> str:
        """Return the rendered Geo-Gate system prompt."""
        return self._system_prompt

    def route_evaluation(self, evaluation: GeoEvaluation) -> JobState:
        """Route a `GeoEvaluation` deterministically to `GEO_APPROVED`, `GEO_REVIEW`, or `GEO_REJECTED`."""
        min_conf = self._settings.GEO_MIN_CONFIDENCE
        is_default_ng = (
            self._settings.CANDIDATE_TIMEZONE == "Africa/Lagos"
            and self._settings.CANDIDATE_COUNTRY == "NG"
        )
        if evaluation.confidence_method == "raw_cloud_v1" and not is_default_ng:
            min_conf = max(min_conf, 0.90)
        min_overlap = self._settings.GEO_MIN_TIMEZONE_OVERLAP_HOURS

        if (
            evaluation.authorization_verdict == "AMBIGUOUS"
            or evaluation.calibrated_score < min_conf
        ):
            return JobState.GEO_REVIEW
        if evaluation.authorization_verdict == "INELIGIBLE":
            return JobState.GEO_REJECTED
        if evaluation.timezone_overlap_hours >= min_overlap:
            return JobState.GEO_APPROVED
        return JobState.GEO_REVIEW

    async def evaluate_job(
        self,
        session: AsyncSession,
        *,
        job_id: UUID | None,
        raw_description: str,
        role_title: str = "",
        company_name: str = "",
        trace_id: str | None = None,
        persist: bool = True,
    ) -> GeoGateResult:
        """Evaluate geo/work-auth eligibility, calibrate confidence, and route the job state."""
        untrusted_block = wrap_untrusted_context(
            description=raw_description,
            company_name=company_name,
            role_title=role_title,
        )
        messages = [
            {"role": "system", "content": self._system_prompt},
            {"role": "user", "content": untrusted_block},
        ]

        llm_cost_usd = 0.0
        try:
            llm_res = await self._llm_router.call_local_first(
                session,
                messages=messages,
                stage="geo_eval",
                job_id=job_id,
                trace_id=trace_id,
                temperature=0.0,
                max_tokens=512,
                response_format={"type": "json_object"},
                fallback_model=self._settings.CLOUD_MINI_MODEL,
                timeout_seconds=self._settings.OLLAMA_TAILOR_TIMEOUT_SECONDS,
            )
            llm_cost_usd = llm_res.cost_usd
            parsed = _parse_geo_response(llm_res.content)
        except BudgetExceededError:
            logger.warning(
                "geo_eval_deferred_for_budget",
                trace_id=trace_id,
                job_id=str(job_id) if job_id else None,
            )
            return GeoGateResult(
                job_id=job_id,
                evaluation=None,
                target_state=JobState.LIVE_VERIFIED,
                raw_confidence=0.0,
                cost_usd=0.0,
                deferred_for_budget=True,
            )
        except Exception as exc:
            if self._settings.LLM_ROUTE_MODE == "local" and is_local_transport_error(exc):
                logger.warning(
                    "geo_eval_deferred_ollama_unavailable",
                    trace_id=trace_id,
                    job_id=str(job_id) if job_id else None,
                    error_type=type(exc).__name__,
                )
                if persist and job_id is not None:
                    defer_until = datetime.now(UTC) + timedelta(minutes=5)
                    row = (
                        await session.execute(
                            select(JobRow).where(JobRow.job_id == job_id).with_for_update()
                        )
                    ).scalar_one_or_none()
                    if row is not None and row.state == JobState.RETRY.value:
                        row.next_retry_at = defer_until
                        row.lease_owner = None
                        row.lease_expires_at = None
                        row.updated_at = datetime.now(UTC)
                    else:
                        await transition_job_state(
                            session,
                            job_id=job_id,
                            target_state=JobState.RETRY,
                            stage="geo_eval_ollama_defer",
                            next_retry_at=defer_until,
                            clear_lease=True,
                        )
                return GeoGateResult(
                    job_id=job_id,
                    evaluation=None,
                    target_state=JobState.RETRY,
                    raw_confidence=0.0,
                    cost_usd=llm_cost_usd,
                )
            if not isinstance(
                exc, (ValidationError, json.JSONDecodeError, httpx.HTTPError, TimeoutError)
            ) and not is_local_transport_error(exc):
                raise
            logger.warning(
                "geo_eval_transient_error",
                trace_id=trace_id,
                job_id=str(job_id) if job_id else None,
                error_type=type(exc).__name__,
            )
            next_state = JobState.RETRY
            if persist and job_id is not None:
                updated_row = await retry_or_fail_job(session, job_id=job_id)
                next_state = JobState(updated_row.state)
            return GeoGateResult(
                job_id=job_id,
                evaluation=None,
                target_state=next_state,
                raw_confidence=0.0,
                cost_usd=llm_cost_usd,
            )

        if self._calibrator is not None:
            calibrated_score = self._calibrator.predict(parsed.raw_confidence)
            confidence_method = "isotonic_pava_v1"
        else:
            calibrated_score = parsed.raw_confidence
            confidence_method = "raw_cloud_v1"

        evaluation = GeoEvaluation(
            eligible=parsed.eligible,
            authorization_verdict=parsed.authorization_verdict,
            timezone_overlap_hours=parsed.timezone_overlap_hours,
            evidence_span=parsed.evidence_span,
            confidence_method=confidence_method,
            calibrated_score=calibrated_score,
        )
        target_state = self.route_evaluation(evaluation)
        GEO_GATE_OUTCOMES_TOTAL.labels(verdict=target_state.value).inc()

        if persist and job_id is not None:
            await transition_job_state(
                session,
                job_id=job_id,
                target_state=target_state,
                human_reject_reason=(
                    f"geo_gate:{evaluation.authorization_verdict}"
                    if target_state == JobState.GEO_REJECTED
                    else None
                ),
            )

        logger.info(
            "geo_gate_evaluated",
            trace_id=trace_id,
            job_id=str(job_id) if job_id else None,
            verdict=evaluation.authorization_verdict,
            target_state=target_state.value,
            calibrated_score=round(evaluation.calibrated_score, 4),
            timezone_overlap_hours=evaluation.timezone_overlap_hours,
        )
        return GeoGateResult(
            job_id=job_id,
            evaluation=evaluation,
            target_state=target_state,
            raw_confidence=parsed.raw_confidence,
            cost_usd=llm_res.cost_usd,
        )
