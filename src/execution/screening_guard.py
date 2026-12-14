"""ScreeningGuard merging low-stakes autofill, custom answers, and sensitive-field gates."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from src.core.schemas.fixtures import CandidateFacts

SENSITIVE_FIELD_TOKENS: tuple[str, ...] = (
    "comp",
    "salary",
    "visa",
    "sponsorship",
    "work_auth",
    "notice",
    "relocat",
)


def is_sensitive_field(field_name: str) -> bool:
    """Return True if a screening field touches comp, visa, notice, or relocation."""
    lowered = field_name.strip().lower()
    return any(tok in lowered for tok in SENSITIVE_FIELD_TOKENS)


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
        approved_lower = {f.strip().lower() for f in approved_fields}

        if any(tok in approved_lower for tok in ("comp", "salary", "desired_salary")):
            sal = sens.desired_salary_range
            values["desired_salary"] = (
                f"{sal.currency_preference} {sal.usd_annual_min}-{sal.usd_annual_max}"
                if sal.currency_preference == "USD"
                else f"{sal.ngn_annual_min}-{sal.ngn_annual_max} NGN"
            )
        if any(tok in approved_lower for tok in ("visa", "sponsorship", "work_auth")):
            values["visa_sponsorship_required"] = "Yes" if sens.visa_sponsorship_required else "No"
        if any(tok in approved_lower for tok in ("notice", "notice_period")):
            values["notice_period_days"] = str(sens.notice_period.days)
        if any(tok in approved_lower for tok in ("relocat", "relocation")):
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
        approved = {f.strip().lower() for f in (approved_sensitive_fields or set())}
        merged = self._base_low_stakes_answers()
        merged.update(self._facts.custom_screening_answers)
        if ephemeral_answers:
            merged.update(ephemeral_answers)
        if approved:
            merged.update(self._approved_sensitive_values(approved))

        required = list(required_questions or [])
        unapproved_sensitive: list[str] = []
        for q in required:
            if is_sensitive_field(q):
                q_l = q.strip().lower()
                if q_l not in approved and not any(a in q_l or q_l in a for a in approved):
                    unapproved_sensitive.append(q)

        # Also block auto_submit if any ephemeral/custom answer key is sensitive and unapproved.
        for key in list(merged.keys()):
            if is_sensitive_field(key):
                k_l = key.strip().lower()
                if (
                    k_l not in approved
                    and not any(a in k_l or k_l in a for a in approved)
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
