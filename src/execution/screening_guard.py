"""ScreeningGuard merging low-stakes autofill, custom answers, and sensitive-field gates."""

from __future__ import annotations

import re
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Literal

from src.core.schemas.fixtures import CandidateFacts

CANONICAL_SENSITIVE_ALIASES: dict[str, frozenset[str]] = {
    "desired_salary": frozenset(
        {
            "desired_salary",
            "salary",
            "salary_expectation",
            "expected_salary",
            "compensation",
            "comp",
            "desired_compensation",
            "salary_range",
        }
    ),
    "visa_sponsorship_required": frozenset(
        {
            "visa_sponsorship_required",
            "visa",
            "visa_sponsorship",
            "sponsorship",
            "work_auth",
            "work_authorization",
        }
    ),
    "notice_period_days": frozenset(
        {
            "notice_period_days",
            "notice_period",
            "notice",
        }
    ),
    "willingness_to_relocate": frozenset(
        {
            "willingness_to_relocate",
            "relocate",
            "relocation",
            "open_to_relocation",
        }
    ),
}


def _normalize_field_name(field_name: str) -> str:
    split_camel = re.sub(
        r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])",
        "_",
        field_name.strip(),
    )
    return split_camel.lower().replace("-", "_").replace(" ", "_")


def canonical_sensitive_field(field_name: str) -> str | None:
    """Map a normalized field name or explicit alias to its canonical sensitive identity."""
    norm = _normalize_field_name(field_name)
    if not norm:
        return None
    for canonical, aliases in CANONICAL_SENSITIVE_ALIASES.items():
        if norm == canonical or norm in aliases:
            return canonical
    tokens = {tok for tok in norm.split("_") if tok}
    if tokens & {"salary", "compensation"}:
        return "desired_salary"
    if tokens & {"visa", "sponsorship"} or (
        "work" in tokens and bool(tokens & {"auth", "authorization"})
    ):
        return "visa_sponsorship_required"
    if "notice" in tokens:
        return "notice_period_days"
    if tokens & {"relocate", "relocation"}:
        return "willingness_to_relocate"
    return None


def is_sensitive_field(field_name: str) -> bool:
    """Return True if a screening field touches comp, visa, notice, or relocation."""
    return canonical_sensitive_field(field_name) is not None


def is_sensitive_field_approved(
    field_name: str,
    approved_fields: Collection[str] | None,
) -> bool:
    """Return True if `field_name` is explicitly approved by canonical identity or alias."""
    if not approved_fields:
        return False
    approved_raw = {_normalize_field_name(f) for f in approved_fields if f and f.strip()}
    if not approved_raw:
        return False
    field_norm = _normalize_field_name(field_name)
    if field_norm in approved_raw:
        return True
    canon = canonical_sensitive_field(field_norm)
    if canon is None:
        return False
    approved_canonicals = {
        c for f in approved_raw if (c := canonical_sensitive_field(f)) is not None
    }
    return canon in approved_canonicals


@dataclass(frozen=True, slots=True)
class ScreeningDecision:
    """Result of resolving screening answers and sensitive-field human approval."""

    status: Literal["READY", "PAUSED_QUESTION", "SENSITIVE_APPROVAL_REQUIRED"]
    answers: dict[str, str] = field(default_factory=dict)
    missing_question: str | None = None
    unapproved_sensitive_fields: tuple[str, ...] = ()
    can_auto_submit: bool = False


class ScreeningGuard:
    """Resolves ATS screening answers while enforcing per-job sensitive-field approval."""

    def __init__(self, candidate_facts: CandidateFacts) -> None:
        self._facts = candidate_facts

    def _base_low_stakes_answers(self) -> dict[str, str]:
        ls = self._facts.low_stakes_autofill
        parts = ls.full_name.strip().split(None, 1)
        first_name = parts[0] if parts else ls.full_name
        last_name = parts[1] if len(parts) > 1 else ""
        answers: dict[str, str] = {
            "full_name": ls.full_name,
            "first_name": first_name,
            "last_name": last_name,
            "location": ls.location,
            "timezone": ls.timezone,
            "github_url": ls.github_url,
            "linkedin_url": ls.linkedin_url,
        }
        for tech, years in ls.years_of_experience_per_technology.items():
            answers[f"years_of_experience_{tech.lower()}"] = str(years)
        return answers

    def _approved_sensitive_values(
        self,
        approved_fields: set[str],
    ) -> dict[str, str]:
        sens = self._facts.human_gated_sensitive_fields
        values: dict[str, str] = {}
        approved_canonicals = {
            c
            for f in approved_fields
            if f and f.strip() and (c := canonical_sensitive_field(f)) is not None
        }
        if "desired_salary" in approved_canonicals:
            sal = sens.desired_salary_range
            if sal.currency_preference == "USD":
                values["desired_salary"] = f"USD {sal.usd_annual_min}-{sal.usd_annual_max}"
            elif (
                sal.currency_preference == "NGN"
                and sal.ngn_annual_min is not None
                and sal.ngn_annual_max is not None
            ):
                values["desired_salary"] = f"{sal.ngn_annual_min}-{sal.ngn_annual_max} NGN"
            elif (
                sal.local_currency
                and sal.local_annual_min is not None
                and sal.local_annual_max is not None
            ):
                values["desired_salary"] = (
                    f"{sal.local_currency} {sal.local_annual_min}-{sal.local_annual_max}"
                )
            else:
                values["desired_salary"] = (
                    f"{sal.currency_preference} {sal.usd_annual_min}-{sal.usd_annual_max}"
                )
        if "visa_sponsorship_required" in approved_canonicals:
            values["visa_sponsorship_required"] = "Yes" if sens.visa_sponsorship_required else "No"
        if "notice_period_days" in approved_canonicals:
            values["notice_period_days"] = str(sens.notice_period.days)
        if "willingness_to_relocate" in approved_canonicals:
            rel = sens.willingness_to_relocate
            values["willing_to_relocate"] = (
                "Yes (with sponsorship)"
                if rel.open_to_relocation_with_sponsorship
                else "Remote only"
            )
        return values

    def evaluate(
        self,
        *,
        required_questions: list[str] | None = None,
        ephemeral_answers: dict[str, str] | None = None,
        approved_sensitive_fields: set[str] | None = None,
        auto_submit: bool = False,
    ) -> ScreeningDecision:
        """Merge answers and enforce human approval for sensitive fields and missing questions."""
        approved = {
            _normalize_field_name(f)
            for f in (approved_sensitive_fields or set())
            if f and f.strip()
        }
        merged = self._base_low_stakes_answers()
        merged.update(self._facts.custom_screening_answers)
        if ephemeral_answers:
            merged.update(ephemeral_answers)
        if approved:
            merged.update(self._approved_sensitive_values(approved))

        required = list(required_questions or [])
        unapproved_sensitive: list[str] = []
        for q in required:
            if is_sensitive_field(q) and not is_sensitive_field_approved(q, approved):
                unapproved_sensitive.append(q)

        # Also block auto_submit if any ephemeral/custom answer key is sensitive and unapproved.
        for key in list(merged.keys()):
            if (
                is_sensitive_field(key)
                and not is_sensitive_field_approved(key, approved)
                and key not in unapproved_sensitive
            ):
                unapproved_sensitive.append(key)

        if unapproved_sensitive and auto_submit:
            return ScreeningDecision(
                status="SENSITIVE_APPROVAL_REQUIRED",
                answers=merged,
                unapproved_sensitive_fields=tuple(sorted(unapproved_sensitive)),
                can_auto_submit=False,
            )

        for q in required:
            if not str(merged.get(q, "")).strip():
                return ScreeningDecision(
                    status="PAUSED_QUESTION",
                    answers=merged,
                    missing_question=q,
                    unapproved_sensitive_fields=tuple(sorted(unapproved_sensitive)),
                    can_auto_submit=False,
                )

        return ScreeningDecision(
            status="READY",
            answers=merged,
            unapproved_sensitive_fields=tuple(sorted(unapproved_sensitive)),
            can_auto_submit=bool(auto_submit and not unapproved_sensitive),
        )
