"""Deterministic schema, 4-stratum Cohen's kappa, and split-isolation validator."""

from __future__ import annotations

import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from src.core.schemas.fixtures import (
    GeoBenchmarkItem,
    GeoStratum,
    TailoringBenchmarkItem,
    TailoringCategory,
)

DEFAULT_DATASETS_DIR = Path(__file__).resolve().parent / "datasets"
_CASE_TAG_RE = re.compile(r"\b(?:DEV-SECTOR|HOLDOUT-VAULT)-\d+\b")


def _normalize_tailoring_text(text: str) -> str:
    """Strip dev/holdout case tags and collapse whitespace for isolation checks."""
    stripped = _CASE_TAG_RE.sub("", text)
    stripped = re.sub(r"\(\s*\)|\[\s*\]", "", stripped)
    return re.sub(r"\s+", " ", stripped).strip()


def compute_cohens_kappa(labels_a: list[str], labels_b: list[str]) -> float:
    """Compute unweighted Cohen's kappa for two equal-length label lists."""
    if len(labels_a) != len(labels_b):
        raise ValueError("Label lists must have equal length")
    n = len(labels_a)
    if n == 0:
        raise ValueError("Cannot compute Cohen's kappa on empty label lists")

    observed_agree = sum(1 for a, b in zip(labels_a, labels_b, strict=True) if a == b) / n
    counts_a = Counter(labels_a)
    counts_b = Counter(labels_b)
    all_labels = set(counts_a) | set(counts_b)
    expected_agree = sum((counts_a[lbl] / n) * (counts_b[lbl] / n) for lbl in all_labels)

    if expected_agree >= 1.0:
        return 1.0 if observed_agree >= 1.0 else 0.0
    return (observed_agree - expected_agree) / (1.0 - expected_agree)


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        raise FileNotFoundError(f"Missing dataset file: {path}")
    rows: list[dict[str, Any]] = []
    for line_no, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON at {path}:{line_no}: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError(f"Expected JSON object at {path}:{line_no}")
        rows.append(parsed)
    return rows


def validate_geo_dataset(path: Path) -> dict[str, Any]:
    """Validate the 300-JD 4-stratum geo benchmark and compute per-stratum Cohen's kappa."""
    raw_rows = _load_jsonl(path)
    items = [GeoBenchmarkItem.model_validate(row) for row in raw_rows]
    if len(items) != 300:
        raise ValueError(f"Expected 300 geo benchmark items, found {len(items)}")

    jd_ids = [item.jd_id for item in items]
    if len(set(jd_ids)) != len(jd_ids):
        raise ValueError("Duplicate jd_id detected in geo benchmark dataset")

    by_stratum: dict[str, list[GeoBenchmarkItem]] = defaultdict(list)
    for item in items:
        by_stratum[item.stratum.value].append(item)

    expected_strata = {s.value for s in GeoStratum}
    if set(by_stratum.keys()) != expected_strata:
        raise ValueError(
            f"Geo dataset strata mismatch: expected {sorted(expected_strata)}, "
            f"got {sorted(by_stratum.keys())}"
        )

    per_stratum_kappa: dict[str, float] = {}
    per_stratum_counts: dict[str, int] = {}
    for stratum, stratum_items in sorted(by_stratum.items()):
        per_stratum_counts[stratum] = len(stratum_items)
        per_stratum_kappa[stratum] = round(
            compute_cohens_kappa(
                [i.annotator_a_label for i in stratum_items],
                [i.annotator_b_label for i in stratum_items],
            ),
            4,
        )

    overall_kappa = round(
        compute_cohens_kappa(
            [i.annotator_a_label for i in items],
            [i.annotator_b_label for i in items],
        ),
        4,
    )

    return {
        "total_items": len(items),
        "per_stratum_counts": per_stratum_counts,
        "per_stratum_kappa": per_stratum_kappa,
        "overall_kappa": overall_kappa,
    }


def validate_tailoring_datasets(dev_path: Path, holdout_path: Path) -> dict[str, Any]:
    """Validate dev (150) and holdout (50) tailoring sets and verify zero overlap."""
    dev_items = [TailoringBenchmarkItem.model_validate(r) for r in _load_jsonl(dev_path)]
    holdout_items = [TailoringBenchmarkItem.model_validate(r) for r in _load_jsonl(holdout_path)]

    if len(dev_items) != 150:
        raise ValueError(f"Expected 150 dev tailoring items, found {len(dev_items)}")
    if len(holdout_items) != 50:
        raise ValueError(f"Expected 50 holdout tailoring items, found {len(holdout_items)}")

    if any(item.split != "dev" for item in dev_items):
        raise ValueError("All items in tailoring_dev_150.jsonl must have split='dev'")
    if any(item.split != "holdout" for item in holdout_items):
        raise ValueError("All items in tailoring_holdout_50.jsonl must have split='holdout'")

    dev_ids = {item.case_id for item in dev_items}
    holdout_ids = {item.case_id for item in holdout_items}
    if len(dev_ids) != len(dev_items):
        raise ValueError("Duplicate case_id in tailoring_dev_150.jsonl")
    if len(holdout_ids) != len(holdout_items):
        raise ValueError("Duplicate case_id in tailoring_holdout_50.jsonl")

    id_overlap = dev_ids & holdout_ids
    if id_overlap:
        raise ValueError(f"Overlap in case_id between dev and holdout: {sorted(id_overlap)}")

    dev_texts = {
        (
            _normalize_tailoring_text(item.untrusted_jd_snippet),
            _normalize_tailoring_text(item.candidate_tailored_text),
        )
        for item in dev_items
    }
    holdout_texts = {
        (
            _normalize_tailoring_text(item.untrusted_jd_snippet),
            _normalize_tailoring_text(item.candidate_tailored_text),
        )
        for item in holdout_items
    }
    if dev_texts & holdout_texts:
        raise ValueError("Content overlap detected between dev and holdout tailoring datasets")

    expected_categories = {c.value for c in TailoringCategory}
    dev_categories = Counter(item.category.value for item in dev_items)
    holdout_categories = Counter(item.category.value for item in holdout_items)
    if set(dev_categories.keys()) != expected_categories:
        raise ValueError("Dev tailoring dataset missing one or more required categories")
    if set(holdout_categories.keys()) != expected_categories:
        raise ValueError("Holdout tailoring dataset missing one or more required categories")

    return {
        "dev_count": len(dev_items),
        "holdout_count": len(holdout_items),
        "dev_categories": dict(sorted(dev_categories.items())),
        "holdout_categories": dict(sorted(holdout_categories.items())),
        "zero_overlap_verified": True,
    }


def validate_all(datasets_dir: Path = DEFAULT_DATASETS_DIR) -> dict[str, Any]:
    """Validate all Milestone 0 benchmark datasets and return summary metrics."""
    geo_report = validate_geo_dataset(datasets_dir / "geo_300.jsonl")
    tailoring_report = validate_tailoring_datasets(
        datasets_dir / "tailoring_dev_150.jsonl",
        datasets_dir / "tailoring_holdout_50.jsonl",
    )
    return {"geo": geo_report, "tailoring": tailoring_report}


def main() -> int:
    """CLI entrypoint for dataset validation."""
    report = validate_all()
    sys.stdout.write(json.dumps(report, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
