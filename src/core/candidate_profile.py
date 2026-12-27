"""Non-PII candidate geographical and work-authorization profile loader."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from src.core.config import Settings
from src.core.logging import get_logger
from src.core.schemas.fixtures import CandidateFacts

logger = get_logger(__name__)

_DEFAULT_CANDIDATE_FACTS_PATH = Path("seed/candidate_facts.json")


def _sanitize_template_value(value: str) -> str:
    """Strip curly braces so untrusted/unexpected braces cannot break prompt formatting."""
    return value.replace("{", "(").replace("}", ")").strip()


@dataclass(frozen=True, slots=True)
class CandidateGeoProfile:
    """Non-PII geographical, timezone, and work-authorization profile for GeoGate."""

    country: str
    timezone: str
    working_hours: str
    min_overlap_hours: float
    work_authorization_by_country: dict[str, str]
    visa_sponsorship_required: bool
    preferred_regions: tuple[str, ...]
    remote_preferred: bool
    open_to_relocation_with_sponsorship: bool

    def format_work_authorization_summary(self) -> str:
        """Return a concise, brace-safe work-authorization summary for prompt interpolation."""
        if not self.work_authorization_by_country:
            sponsorship_note = (
                "requires visa sponsorship for foreign jurisdictions"
                if self.visa_sponsorship_required
                else "does not require visa sponsorship"
            )
            return f"Resident in {self.country}; {sponsorship_note}."

        entries = [
            f"{_sanitize_template_value(k)}: {_sanitize_template_value(v)}"
            for k, v in self.work_authorization_by_country.items()
        ]
        sponsorship_str = "yes" if self.visa_sponsorship_required else "no"
        return f"{'; '.join(entries)} (visa_sponsorship_required={sponsorship_str})"

    def format_preferred_regions(self) -> str:
        """Return a brace-safe comma-separated list of preferred regions."""
        if not self.preferred_regions:
            return f"Remote ({self.timezone} overlap >= {self.min_overlap_hours:.1f}h)"
        return ", ".join(_sanitize_template_value(r) for r in self.preferred_regions)


def load_candidate_facts_safe(path: Path | None = None) -> CandidateFacts | None:
    """Safely load and validate `seed/candidate_facts.json` without logging PII."""
    target = path or _DEFAULT_CANDIDATE_FACTS_PATH
    if not target.is_file():
        return None
    try:
        return CandidateFacts.model_validate_json(target.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning(
            "candidate_facts_load_failed",
            error_type=type(exc).__name__,
            stage="candidate_profile",
        )
        return None


def resolve_candidate_geo_profile(
    settings: Settings,
    facts: CandidateFacts | None = None,
    *,
    facts_path: Path | None = None,
) -> CandidateGeoProfile:
    """Merge `Settings` and `candidate_facts.json` into a non-PII `CandidateGeoProfile`."""
    resolved_facts = facts if facts is not None else load_candidate_facts_safe(facts_path)

    if resolved_facts is not None:
        facts_tz = resolved_facts.low_stakes_autofill.timezone
        if (
            settings.CANDIDATE_TIMEZONE not in facts_tz
            and facts_tz not in settings.CANDIDATE_TIMEZONE
        ):
            logger.warning(
                "candidate_timezone_config_divergence",
                configured_timezone=settings.CANDIDATE_TIMEZONE,
                configured_country=settings.CANDIDATE_COUNTRY,
                stage="candidate_profile",
            )
        sens = resolved_facts.human_gated_sensitive_fields
        reloc = sens.willingness_to_relocate
        return CandidateGeoProfile(
            country=settings.CANDIDATE_COUNTRY,
            timezone=settings.CANDIDATE_TIMEZONE,
            working_hours=settings.CANDIDATE_WORKING_HOURS,
            min_overlap_hours=settings.GEO_MIN_TIMEZONE_OVERLAP_HOURS,
            work_authorization_by_country=dict(sens.work_authorization_by_country),
            visa_sponsorship_required=sens.visa_sponsorship_required,
            preferred_regions=tuple(reloc.preferred_regions),
            remote_preferred=reloc.remote_preferred,
            open_to_relocation_with_sponsorship=reloc.open_to_relocation_with_sponsorship,
        )

    return CandidateGeoProfile(
        country=settings.CANDIDATE_COUNTRY,
        timezone=settings.CANDIDATE_TIMEZONE,
        working_hours=settings.CANDIDATE_WORKING_HOURS,
        min_overlap_hours=settings.GEO_MIN_TIMEZONE_OVERLAP_HOURS,
        work_authorization_by_country={settings.CANDIDATE_COUNTRY: "local_resident"},
        visa_sponsorship_required=True,
        preferred_regions=(
            f"Remote ({settings.CANDIDATE_TIMEZONE} overlap >= {settings.GEO_MIN_TIMEZONE_OVERLAP_HOURS:.1f}h)",
        ),
        remote_preferred=True,
        open_to_relocation_with_sponsorship=True,
    )
