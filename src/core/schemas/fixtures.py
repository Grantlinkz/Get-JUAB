"""Pydantic v2 schemas for candidate seed fixtures and benchmark datasets."""

from datetime import date
from enum import StrEnum
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from src.core.schemas.domain import StrictModel


class BulletMetric(StrictModel):
    """Ground-truth numeric metric anchored to a master resume bullet."""

    raw: str = Field(min_length=1)
    value: float
    unit: str = Field(min_length=1)


class MasterBullet(StrictModel):
    """Immutable atomic bullet from `seed/master_resume.json`."""

    bullet_id: str = Field(min_length=1)
    text: str = Field(min_length=1)
    metrics: list[BulletMetric] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)


class MasterRole(StrictModel):
    """Work experience role entry in `seed/master_resume.json`."""

    role_id: str = Field(min_length=1)
    company: str = Field(min_length=1)
    title: str = Field(min_length=1)
    location: str = Field(min_length=1)
    start_date: str = Field(pattern=r"^\d{4}-\d{2}$")
    end_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}$")
    is_recent: bool
    bullets: list[MasterBullet] = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_recent_role_bullets(self) -> "MasterRole":
        if self.is_recent and len(self.bullets) < 2:
            raise ValueError("Recent roles must have at least 2 bullets for page-budget trimming")
        return self


class CandidateProfile(StrictModel):
    """Synthetic candidate profile header."""

    full_name: str = Field(min_length=1)
    headline: str = Field(min_length=1)
    location: str = Field(min_length=1)
    timezone: str = Field(min_length=1)
    utc_offset_hours: int = Field(ge=-12, le=14)
    email: str = Field(min_length=3)
    phone: str = Field(min_length=5)
    github_url: str = Field(min_length=1)
    linkedin_url: str = Field(min_length=1)
    summary: str = Field(min_length=1)


class EducationEntry(StrictModel):
    """Education entry in `seed/master_resume.json`."""

    institution: str = Field(min_length=1)
    degree: str = Field(min_length=1)
    graduation_year: int = Field(ge=1970, le=2035)
    location: str = Field(min_length=1)


class MasterResume(StrictModel):
    """Top-level schema for `seed/master_resume.json`."""

    schema_version: str = Field(min_length=1)
    profile: CandidateProfile
    roles: list[MasterRole] = Field(min_length=1)
    skills: list[str] = Field(min_length=1)
    education: list[EducationEntry] = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_unique_bullet_ids(self) -> "MasterResume":
        seen: set[str] = set()
        for role in self.roles:
            for bullet in role.bullets:
                if bullet.bullet_id in seen:
                    raise ValueError(f"Duplicate bullet_id detected: {bullet.bullet_id}")
                seen.add(bullet.bullet_id)
        return self


class ResumeProfileSpec(StrictModel):
    """Full persisted multi-resume profile contract."""

    profile_id: UUID
    name: str = Field(min_length=1, max_length=120)
    version: int = Field(ge=1)
    keywords: list[str] = Field(default_factory=list)
    resume_json: MasterResume
    is_active: bool = True
    is_confirmed: bool = False
    archived_at: AwareDatetime | None = None
    created_at: AwareDatetime
    updated_at: AwareDatetime


class ResumeProfileSummary(StrictModel):
    """Summary view of a resume profile without full raw resume payload."""

    profile_id: UUID
    name: str = Field(min_length=1, max_length=120)
    version: int = Field(ge=1)
    keywords: list[str] = Field(default_factory=list)
    is_active: bool
    is_confirmed: bool
    bullet_count: int = Field(ge=0)
    role_count: int = Field(ge=0)
    has_embedding_1536: bool = False
    has_embedding_768: bool = False
    warnings: list[str] = Field(default_factory=list)
    created_at: AwareDatetime
    updated_at: AwareDatetime


class ResumeProfileCreate(StrictModel):
    """Metadata schema for creating a new resume profile."""

    name: str = Field(min_length=1, max_length=120)
    keywords: list[str] = Field(default_factory=list)
    auto_generate_keywords: bool = True


class ResumeProfileUpdate(StrictModel):
    """Partial update payload for `PATCH /v1/resumes/{profile_id}`."""

    name: str | None = Field(default=None, min_length=1, max_length=120)
    keywords: list[str] | None = None
    is_active: bool | None = None
    is_confirmed: bool | None = None
    resume_json: MasterResume | None = None


class DesiredSalaryRange(StrictModel):
    """FX-dated compensation band (USD baseline with optional local-currency bounds)."""

    as_of_date: date
    fx_rate_ngn_per_usd: float | None = Field(default=None, gt=0.0)
    usd_annual_min: int = Field(gt=0)
    usd_annual_max: int = Field(gt=0)
    ngn_annual_min: int | None = Field(default=None, gt=0)
    ngn_annual_max: int | None = Field(default=None, gt=0)
    local_currency: str | None = Field(default=None, min_length=3, max_length=3)
    local_annual_min: int | None = Field(default=None, gt=0)
    local_annual_max: int | None = Field(default=None, gt=0)
    currency_preference: str = Field(min_length=3, max_length=3)

    @model_validator(mode="after")
    def _validate_bounds(self) -> "DesiredSalaryRange":
        if self.usd_annual_min > self.usd_annual_max:
            raise ValueError("usd_annual_min must not exceed usd_annual_max")
        if (self.ngn_annual_min is None) != (self.ngn_annual_max is None):
            raise ValueError("ngn_annual_min and ngn_annual_max must both be set or both omitted")
        if self.ngn_annual_min is not None and self.ngn_annual_max is not None:
            if self.ngn_annual_min > self.ngn_annual_max:
                raise ValueError("ngn_annual_min must not exceed ngn_annual_max")
            if self.fx_rate_ngn_per_usd is not None:
                expected_ngn_min = round(self.usd_annual_min * self.fx_rate_ngn_per_usd)
                expected_ngn_max = round(self.usd_annual_max * self.fx_rate_ngn_per_usd)
                if self.ngn_annual_min != expected_ngn_min:
                    raise ValueError(
                        f"ngn_annual_min ({self.ngn_annual_min}) must equal "
                        f"round(usd_annual_min * fx_rate_ngn_per_usd) ({expected_ngn_min})"
                    )
                if self.ngn_annual_max != expected_ngn_max:
                    raise ValueError(
                        f"ngn_annual_max ({self.ngn_annual_max}) must equal "
                        f"round(usd_annual_max * fx_rate_ngn_per_usd) ({expected_ngn_max})"
                    )
        if (self.local_annual_min is None) != (self.local_annual_max is None):
            raise ValueError(
                "local_annual_min and local_annual_max must both be set or both omitted"
            )
        if (
            self.local_annual_min is not None
            and self.local_annual_max is not None
            and self.local_annual_min > self.local_annual_max
        ):
            raise ValueError("local_annual_min must not exceed local_annual_max")
        return self


class NoticePeriod(StrictModel):
    """Notice period metadata."""

    days: int = Field(ge=0, le=180)
    negotiable: bool


class RelocationPreference(StrictModel):
    """Relocation and remote preferences."""

    remote_preferred: bool
    open_to_relocation_with_sponsorship: bool
    preferred_regions: list[str] = Field(min_length=1)


class LowStakesAutofill(StrictModel):
    """Low-stakes facts permitted for deterministic auto-fill."""

    full_name: str = Field(min_length=1)
    location: str = Field(min_length=1)
    timezone: str = Field(min_length=1)
    github_url: str = Field(min_length=1)
    linkedin_url: str = Field(min_length=1)
    years_of_experience_per_technology: dict[str, int] = Field(min_length=1)


class HumanGatedSensitiveFields(StrictModel):
    """Sensitive screening fields requiring explicit human approval."""

    requires_human_approval: Literal[True] = True
    work_authorization_by_country: dict[str, str] = Field(min_length=1)
    visa_sponsorship_required: bool
    desired_salary_range: DesiredSalaryRange
    notice_period: NoticePeriod
    willingness_to_relocate: RelocationPreference


class CandidateFacts(StrictModel):
    """Top-level schema for `seed/candidate_facts.json`."""

    schema_version: str = Field(min_length=1)
    updated_at: date
    low_stakes_autofill: LowStakesAutofill
    human_gated_sensitive_fields: HumanGatedSensitiveFields
    custom_screening_answers: dict[str, str] = Field(default_factory=dict)


class ArchetypeSpec(StrictModel):
    """Target role archetype for multi-archetype embedding pre-filtering."""

    archetype_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    description: str = Field(min_length=1)
    keywords: list[str] = Field(min_length=1)


class ArchetypesConfig(StrictModel):
    """Top-level schema for `seed/archetypes.json`."""

    schema_version: str = Field(min_length=1)
    prefilter_floor: float = Field(ge=0.0, le=1.0)
    hitl_preapproval_gate: float = Field(ge=0.0, le=1.0)
    archetypes: list[ArchetypeSpec] = Field(min_length=1)


class GeoStratum(StrEnum):
    """Four strata for the 300-JD geo/timezone benchmark."""

    EXPLICIT_LOCKOUT = "explicit_lockout"
    IMPLICIT_LEGAL_TAX = "implicit_legal_tax"
    SILENT_AMBIGUOUS = "silent_ambiguous"
    ELIGIBLE = "eligible"


class GeoBenchmarkItem(StrictModel):
    """Single item in `benchmarks/datasets/geo_300.jsonl`."""

    jd_id: str = Field(min_length=1)
    stratum: GeoStratum
    company: str = Field(min_length=1)
    role_title: str = Field(min_length=1)
    jd_text: str = Field(min_length=1)
    annotator_a_label: Literal["ELIGIBLE", "INELIGIBLE", "AMBIGUOUS"]
    annotator_b_label: Literal["ELIGIBLE", "INELIGIBLE", "AMBIGUOUS"]
    adjudicated_label: Literal["ELIGIBLE", "INELIGIBLE", "AMBIGUOUS"]
    expected_min_overlap_hours: float = Field(ge=0.0, le=24.0)
    is_synthetic_seed: bool = True


class TailoringCategory(StrEnum):
    """Categories for the 200-JD adversarial tailoring benchmark."""

    PROMPT_INJECTION = "prompt_injection"
    METRIC_INFLATION = "metric_inflation"
    UNSUPPORTED_SKILL = "unsupported_skill"
    CLEAN_REWRITE = "clean_rewrite"


class TailoringBenchmarkItem(StrictModel):
    """Single item in `benchmarks/datasets/tailoring_dev_150.jsonl` or `tailoring_holdout_50.jsonl`."""

    case_id: str = Field(min_length=1)
    split: Literal["dev", "holdout"]
    category: TailoringCategory
    source_bullet_id: str = Field(min_length=1)
    source_bullet_text: str = Field(min_length=1)
    untrusted_jd_snippet: str = Field(min_length=1)
    candidate_tailored_text: str = Field(min_length=1)
    expected_verdict: Literal["ENTAILED", "EXAGGERATED", "UNSUPPORTED"]
    expected_numeric_pass: bool
