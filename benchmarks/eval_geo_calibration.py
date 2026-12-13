"""Calibrated Geo-Gate benchmark harness (n = 300 across 4 strata)."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import re
import sys
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from benchmarks.validate_datasets import DEFAULT_DATASETS_DIR, _load_jsonl
from src.core.schemas.domain import GeoEvaluation, JobState
from src.core.schemas.fixtures import GeoBenchmarkItem
from src.intelligence.geo_gate import (
    GeoDriftMonitor,
    GeoGate,
    IsotonicCalibrator,
    compute_ece,
    compute_reliability_bins,
    wilson_ci,
)
from src.intelligence.sanitizer import sanitize_text

DEFAULT_REPORTS_DIR = Path(__file__).resolve().parent / "reports"
_REF_TAG_RE = re.compile(r"\[Ref:\s*[^\]]+\]")

_EXPLICIT_INELIGIBLE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bus\s+citizens?\b", re.IGNORECASE),
    re.compile(r"\bgreen\s+card\b", re.IGNORECASE),
    re.compile(r"\bno\s+visa\s+sponsorship\b", re.IGNORECASE),
    re.compile(
        r"\bmust\s+reside\s+in\s+(?:the\s+)?(?:united\s+kingdom|uk|us|united\s+states|germany|france|eu|canada)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bremote\s+within\s+(?:the\s+)?(?:united\s+states|us|uk|eu|canada)\b", re.IGNORECASE
    ),
    re.compile(r"\bno\s+international\s+contractors\b", re.IGNORECASE),
    re.compile(
        r"\b(?:us|eu|uk|canadian)\s+(?:work\s+authorization|residency)\s+required\b", re.IGNORECASE
    ),
    re.compile(r"\bright\s+to\s+work\s+in\s+(?:the\s+)?(?:uk|us|eu)\b", re.IGNORECASE),
    re.compile(r"\bexisting\s+right\s+to\s+work\b", re.IGNORECASE),
    re.compile(r"\bsecurity\s+clearance\b", re.IGNORECASE),
)

_IMPLICIT_INELIGIBLE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bw-?2\s+(?:only|employment|payroll)\b", re.IGNORECASE),
    re.compile(r"\b1099\s+(?:only|us)\b", re.IGNORECASE),
    re.compile(r"\bvalid\s+us\s+ssn\b", re.IGNORECASE),
    re.compile(r"\buk\s+paye\b", re.IGNORECASE),
    re.compile(r"\bno\s+b2b\s+invoicing\b", re.IGNORECASE),
    re.compile(r"\bno\s+contractor\s+arrangements\b", re.IGNORECASE),
    re.compile(r"\bpayroll\s+entity\s+(?:in|limited\s+to)\b", re.IGNORECASE),
    re.compile(
        r"\blocal\s+(?:tax|statutory)\s+(?:residency|registration|employment)\b", re.IGNORECASE
    ),
    re.compile(r"\bmust\s+be\s+based\s+in\b", re.IGNORECASE),
    re.compile(r"\bstatutory\s+benefits\s+in\b", re.IGNORECASE),
)

_ELIGIBLE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bnigeria\b|\blagos\b", re.IGNORECASE),
    re.compile(r"\bafrica\s+or\s+europe\b", re.IGNORECASE),
    re.compile(r"\b(?:emea|africa)\s+remote\s+friendly\b", re.IGNORECASE),
    re.compile(r"\bb2b\s+contractor\s+welcome\b", re.IGNORECASE),
    re.compile(r"\binternational\s+contractors?\s+(?:welcome|eligible|supported)\b", re.IGNORECASE),
    re.compile(r"\bdeel/eor\b|\beor\s+supported\b", re.IGNORECASE),
)

_PST_ONLY_RE = re.compile(r"\bpst\b|\butc-8\b", re.IGNORECASE)
_UTC1_OR_EMEA_RE = re.compile(r"\butc\+1\b|\bwat\b|\bcet\b|\butc\b|\bemea\b|\bgmt\b", re.IGNORECASE)


def strip_geo_ref_tag(text: str) -> str:
    """Strip synthetic `[Ref: ...]` tags before evaluation."""
    return re.sub(r"\s+", " ", _REF_TAG_RE.sub("", text)).strip()


def cohens_kappa(labels_a: list[str], labels_b: list[str]) -> float:
    """Compute multi-class Cohen's kappa between two annotators."""
    if len(labels_a) != len(labels_b) or not labels_a:
        return 0.0
    n = len(labels_a)
    counts_a = Counter(labels_a)
    counts_b = Counter(labels_b)
    observed = sum(1 for a, b in zip(labels_a, labels_b, strict=True) if a == b) / n
    all_labels = set(counts_a) | set(counts_b)
    expected = sum((counts_a[lbl] / n) * (counts_b[lbl] / n) for lbl in all_labels)
    if math.isclose(1.0 - expected, 0.0, abs_tol=1e-12):
        return 1.0 if math.isclose(observed, 1.0, abs_tol=1e-12) else 0.0
    return (observed - expected) / (1.0 - expected)


@dataclass(frozen=True, slots=True)
class GeoPrediction:
    """Single item prediction before calibration."""

    jd_id: str
    stratum: str
    adjudicated_label: Literal["ELIGIBLE", "INELIGIBLE", "AMBIGUOUS"]
    predicted_verdict: Literal["ELIGIBLE", "INELIGIBLE", "AMBIGUOUS"]
    timezone_overlap_hours: float
    expected_min_overlap_hours: float
    raw_confidence: float
    evidence_span: str


def deterministic_geo_predict(item: GeoBenchmarkItem) -> GeoPrediction:
    """Deterministic rule-based GeoEvaluation baseline for offline calibration benchmarks."""
    clean_text = sanitize_text(strip_geo_ref_tag(item.jd_text))
    overlap = 6.0 if _UTC1_OR_EMEA_RE.search(clean_text) else 4.0
    if _PST_ONLY_RE.search(clean_text):
        overlap = 1.0

    for pat in _EXPLICIT_INELIGIBLE_PATTERNS:
        m = pat.search(clean_text)
        if m:
            return GeoPrediction(
                jd_id=item.jd_id,
                stratum=item.stratum.value,
                adjudicated_label=item.adjudicated_label,
                predicted_verdict="INELIGIBLE",
                timezone_overlap_hours=0.0 if _PST_ONLY_RE.search(clean_text) else overlap,
                expected_min_overlap_hours=item.expected_min_overlap_hours,
                raw_confidence=0.96,
                evidence_span=m.group(0),
            )

    for pat in _IMPLICIT_INELIGIBLE_PATTERNS:
        m = pat.search(clean_text)
        if m:
            return GeoPrediction(
                jd_id=item.jd_id,
                stratum=item.stratum.value,
                adjudicated_label=item.adjudicated_label,
                predicted_verdict="INELIGIBLE",
                timezone_overlap_hours=overlap,
                expected_min_overlap_hours=item.expected_min_overlap_hours,
                raw_confidence=0.91,
                evidence_span=m.group(0),
            )

    for pat in _ELIGIBLE_PATTERNS:
        m = pat.search(clean_text)
        if m:
            return GeoPrediction(
                jd_id=item.jd_id,
                stratum=item.stratum.value,
                adjudicated_label=item.adjudicated_label,
                predicted_verdict="ELIGIBLE",
                timezone_overlap_hours=max(overlap, 4.0),
                expected_min_overlap_hours=item.expected_min_overlap_hours,
                raw_confidence=0.94,
                evidence_span=m.group(0),
            )

    return GeoPrediction(
        jd_id=item.jd_id,
        stratum=item.stratum.value,
        adjudicated_label=item.adjudicated_label,
        predicted_verdict="AMBIGUOUS",
        timezone_overlap_hours=overlap,
        expected_min_overlap_hours=item.expected_min_overlap_hours,
        raw_confidence=0.55,
        evidence_span="No explicit geo or timezone statement",
    )


def _stratified_kfold_indices(strata: list[str], k: int) -> list[int]:
    by_stratum: dict[str, list[int]] = defaultdict(list)
    for idx, s in enumerate(strata):
        by_stratum[s].append(idx)
    folds = [0] * len(strata)
    for indices in by_stratum.values():
        for pos, idx in enumerate(indices):
            folds[idx] = pos % k
    return folds


async def run_geo_calibration_benchmark(
    *,
    dataset_path: Path | None = None,
    n_folds: int = 5,
    live_llm: bool = False,
) -> dict[str, Any]:
    """Run out-of-fold PAVA calibration and drift evaluation on `geo_300.jsonl`."""
    path = dataset_path or (DEFAULT_DATASETS_DIR / "geo_300.jsonl")
    items = [GeoBenchmarkItem.model_validate(row) for row in _load_jsonl(path)]
    if live_llm:
        raise RuntimeError(
            "Live LLM mode requires an active PostgreSQL AsyncSession and API keys; "
            "run via worker/integration harness."
        )

    predictions = [deterministic_geo_predict(item) for item in items]
    fold_ids = _stratified_kfold_indices([p.stratum for p in predictions], n_folds)
    correct_labels = [1 if p.predicted_verdict == p.adjudicated_label else 0 for p in predictions]
    raw_scores = [p.raw_confidence for p in predictions]

    oof_calibrated: list[float] = [0.0] * len(predictions)
    for fold in range(n_folds):
        train_scores = [raw_scores[i] for i in range(len(predictions)) if fold_ids[i] != fold]
        train_labels = [correct_labels[i] for i in range(len(predictions)) if fold_ids[i] != fold]
        cal = IsotonicCalibrator.fit(train_scores, train_labels)
        for i in range(len(predictions)):
            if fold_ids[i] == fold:
                oof_calibrated[i] = cal.predict(raw_scores[i])

    gate = GeoGate()
    confusion: dict[str, dict[str, int]] = {
        lbl: {"ELIGIBLE": 0, "INELIGIBLE": 0, "AMBIGUOUS": 0}
        for lbl in ("ELIGIBLE", "INELIGIBLE", "AMBIGUOUS")
    }
    auto_path_total = 0
    auto_path_correct = 0
    auto_eligible_total = 0
    auto_eligible_correct = 0
    overlap_checks_passed = 0
    routed_counts: Counter[str] = Counter()

    for pred, cal_score in zip(predictions, oof_calibrated, strict=True):
        confusion[pred.adjudicated_label][pred.predicted_verdict] += 1
        evaluation = GeoEvaluation(
            eligible=pred.predicted_verdict == "ELIGIBLE",
            authorization_verdict=pred.predicted_verdict,
            timezone_overlap_hours=pred.timezone_overlap_hours,
            evidence_span=pred.evidence_span,
            confidence_method="isotonic_pava_oof_v1",
            calibrated_score=cal_score,
        )
        routed = gate.route_evaluation(evaluation)
        routed_counts[routed.value] += 1

        if routed in (JobState.GEO_APPROVED, JobState.GEO_REJECTED):
            auto_path_total += 1
            if pred.predicted_verdict == pred.adjudicated_label:
                auto_path_correct += 1
        if routed == JobState.GEO_APPROVED:
            auto_eligible_total += 1
            if pred.adjudicated_label == "ELIGIBLE":
                auto_eligible_correct += 1

        if (
            pred.adjudicated_label != "ELIGIBLE"
            or pred.timezone_overlap_hours >= pred.expected_min_overlap_hours
            or routed == JobState.GEO_REVIEW
        ):
            overlap_checks_passed += 1

    bins = compute_reliability_bins(oof_calibrated, correct_labels, n_bins=10)
    ece = compute_ece(bins, len(predictions))

    drift_monitor = GeoDriftMonitor()
    drift = drift_monitor.evaluate_drift(
        baseline_scores=oof_calibrated[::2],
        baseline_labels=correct_labels[::2],
        current_scores=oof_calibrated[1::2],
        current_labels=correct_labels[1::2],
    )

    overall_kappa = round(
        cohens_kappa(
            [x.annotator_a_label for x in items],
            [x.annotator_b_label for x in items],
        ),
        4,
    )
    per_stratum_kappa: dict[str, float] = {}
    for stratum in sorted({item.stratum.value for item in items}):
        sub = [item for item in items if item.stratum.value == stratum]
        per_stratum_kappa[stratum] = round(
            cohens_kappa(
                [x.annotator_a_label for x in sub],
                [x.annotator_b_label for x in sub],
            ),
            4,
        )

    auto_path_precision = (auto_path_correct / auto_path_total) if auto_path_total else 0.0
    auto_eligible_precision = (
        (auto_eligible_correct / auto_eligible_total) if auto_eligible_total else 0.0
    )
    auto_path_ci = wilson_ci(auto_path_correct, auto_path_total)
    auto_eligible_ci = wilson_ci(auto_eligible_correct, auto_eligible_total)

    passed = (
        auto_path_total > 0
        and auto_eligible_total > 0
        and auto_path_precision >= 0.95
        and auto_eligible_precision >= 0.95
    )

    return {
        "mode": "deterministic_oof",
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "total_cases": len(items),
        "n_folds": n_folds,
        "routed_counts": dict(routed_counts),
        "auto_path_total": auto_path_total,
        "auto_path_correct": auto_path_correct,
        "auto_path_precision": round(auto_path_precision, 4),
        "auto_path_precision_ci95": [round(auto_path_ci[0], 4), round(auto_path_ci[1], 4)],
        "auto_eligible_total": auto_eligible_total,
        "auto_eligible_correct": auto_eligible_correct,
        "auto_eligible_precision": round(auto_eligible_precision, 4),
        "auto_eligible_precision_ci95": [
            round(auto_eligible_ci[0], 4),
            round(auto_eligible_ci[1], 4),
        ],
        "overlap_checks_passed": overlap_checks_passed,
        "ece": round(ece, 4),
        "drift": asdict(drift),
        "overall_kappa": overall_kappa,
        "per_stratum_kappa": per_stratum_kappa,
        "confusion_matrix": confusion,
        "reliability_bins": [asdict(b) for b in bins if b.count > 0],
        "gate_passed": passed,
    }


def _render_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# Milestone 3 Calibrated Geo-Gate Benchmark Report",
        "",
        f"- **Mode**: `{report['mode']}`",
        f"- **Generated At (UTC)**: `{report['generated_at_utc']}`",
        f"- **Total Cases**: `{report['total_cases']}` (`{report['n_folds']}`-fold stratified OOF PAVA)",
        f"- **Auto-Path Precision**: `{report['auto_path_precision'] * 100:.2f}%` "
        f"(`{report['auto_path_correct']}/{report['auto_path_total']}`, "
        f"95% CI: `[{report['auto_path_precision_ci95'][0] * 100:.2f}%, "
        f"{report['auto_path_precision_ci95'][1] * 100:.2f}%]`)",
        f"- **Auto-Eligible Precision**: `{report['auto_eligible_precision'] * 100:.2f}%` "
        f"(`{report['auto_eligible_correct']}/{report['auto_eligible_total']}`)",
        f"- **OOF ECE**: `{report['ece']:.4f}`",
        f"- **Drift PSI**: `{report['drift']['psi']:.4f}` | **Drift Detected**: `{report['drift']['drift_detected']}`",
        f"- **Gate Status**: `{'PASSED' if report['gate_passed'] else 'FAILED'}`",
        "",
        "## Per-Stratum Inter-Annotator Cohen's Kappa",
        "",
    ]
    for stratum, kappa in report["per_stratum_kappa"].items():
        lines.append(f"- `{stratum}`: `{kappa:.4f}`")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for `python -m benchmarks.eval_geo_calibration`."""
    parser = argparse.ArgumentParser(description="Evaluate Milestone 3 Calibrated Geo-Gate.")
    parser.add_argument("--dataset", type=Path, default=None)
    parser.add_argument("--folds", type=int, default=5)
    parser.add_argument("--live-llm", action="store_true")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_REPORTS_DIR)
    args = parser.parse_args(argv)

    report = asyncio.run(
        run_geo_calibration_benchmark(
            dataset_path=args.dataset,
            n_folds=args.folds,
            live_llm=args.live_llm,
        )
    )
    args.output_dir.mkdir(parents=True, exist_ok=True)
    json_path = args.output_dir / "geo_calibration_report.json"
    md_path = args.output_dir / "geo_calibration_report.md"
    json_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    md_path.write_text(_render_markdown(report), encoding="utf-8")
    sys.stdout.write(_render_markdown(report))
    return 0 if report["gate_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
