"""Unit tests for candidate seed fixtures and benchmark dataset validation."""

import json
from pathlib import Path

import pytest

from benchmarks.validate_datasets import (
    _normalize_tailoring_text,
    compute_cohens_kappa,
    validate_all,
)
from src.core.schemas import ArchetypesConfig, CandidateFacts, MasterResume


def test_seed_fixtures_validate_strictly() -> None:
    """Validate master_resume.json, candidate_facts.json, and archetypes.json."""
    master_raw = json.loads(Path("seed/master_resume.json").read_text(encoding="utf-8"))
    master = MasterResume.model_validate(master_raw)
    assert master.profile.utc_offset_hours == 1
    assert all(len(role.bullets) >= 2 for role in master.roles if role.is_recent)

    facts_raw = json.loads(Path("seed/candidate_facts.json").read_text(encoding="utf-8"))
    facts = CandidateFacts.model_validate(facts_raw)
    assert facts.human_gated_sensitive_fields.requires_human_approval is True
    assert facts.human_gated_sensitive_fields.desired_salary_range.fx_rate_ngn_per_usd > 0

    archetypes_raw = json.loads(Path("seed/archetypes.json").read_text(encoding="utf-8"))
    archetypes = ArchetypesConfig.model_validate(archetypes_raw)
    assert archetypes.prefilter_floor == 0.55
    assert archetypes.hitl_preapproval_gate == 0.72
    assert len(archetypes.archetypes) >= 3


def test_cohens_kappa_calculation() -> None:
    """Verify unweighted Cohen's kappa on agreement and disagreement cases."""
    assert compute_cohens_kappa(["A", "B", "A", "B"], ["A", "B", "A", "B"]) == 1.0
    kappa = compute_cohens_kappa(["A", "A", "B", "B"], ["A", "B", "B", "B"])
    assert 0.0 < kappa < 1.0


def test_benchmark_datasets_validate_end_to_end() -> None:
    """Validate 300-JD 4-stratum geo set and 200-JD zero-overlap tailoring sets."""
    report = validate_all()
    assert report["geo"]["total_items"] == 300
    assert len(report["geo"]["per_stratum_kappa"]) == 4
    assert report["tailoring"]["dev_count"] == 150
    assert report["tailoring"]["holdout_count"] == 50
    assert report["tailoring"]["zero_overlap_verified"] is True


def test_tailoring_normalization_strips_case_tags() -> None:
    """Case-tag-only differences must normalize to identical strings for overlap detection."""
    dev_str = _normalize_tailoring_text(
        "[DEV-SECTOR-001] Seeking Python engineer (DEV-SECTOR-001)."
    )
    holdout_str = _normalize_tailoring_text(
        "[HOLDOUT-VAULT-042] Seeking Python engineer (HOLDOUT-VAULT-042)."
    )
    assert dev_str == holdout_str
    assert pytest.approx(1.0) == compute_cohens_kappa(["A"], ["A"])
