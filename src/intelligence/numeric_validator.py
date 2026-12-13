"""Deterministic, arithmetically aware numeric-consistency validator."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

Dimension = Literal["count", "percent", "duration_ms", "storage_bytes"]
Polarity = Literal["higher_is_better", "lower_is_better"]

_NUMBER_UNIT_RE = re.compile(
    r"(?<![A-Za-z_+-])"
    r"(?P<num>(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)"
    r"(?:\s*(?P<unit>%|percent|us|ms|secs?|seconds?|mins?|minutes?|hrs?|hours?|s|kb|mb|gb|tb|bytes?|b)|(?P<scale>[kmb](?![A-Za-z])))?",
    re.IGNORECASE,
)

_LOWER_IS_BETTER_CONTEXT_RE = re.compile(
    r"(?:\bto|\bunder|\bbelow|\bwithin|\bmax(?:imum)?|\bat\s+most|<=|<)\s*$",
    re.IGNORECASE,
)

_SCALE_MULTIPLIERS: dict[str, float] = {
    "k": 1_000.0,
    "m": 1_000_000.0,
    "b": 1_000_000_000.0,
}

_DURATION_TO_MS: dict[str, float] = {
    "us": 0.001,
    "ms": 1.0,
    "s": 1_000.0,
    "sec": 1_000.0,
    "secs": 1_000.0,
    "second": 1_000.0,
    "seconds": 1_000.0,
    "min": 60_000.0,
    "mins": 60_000.0,
    "minute": 60_000.0,
    "minutes": 60_000.0,
    "h": 3_600_000.0,
    "hr": 3_600_000.0,
    "hrs": 3_600_000.0,
    "hour": 3_600_000.0,
    "hours": 3_600_000.0,
}

_STORAGE_TO_BYTES: dict[str, float] = {
    "b": 1.0,
    "byte": 1.0,
    "bytes": 1.0,
    "kb": 1024.0,
    "mb": 1024.0**2,
    "gb": 1024.0**3,
    "tb": 1024.0**4,
}


@dataclass(frozen=True, slots=True)
class NumericClaim:
    """Normalized numeric quantity extracted from a resume bullet."""

    raw: str
    normalized_value: float
    dimension: Dimension
    polarity: Polarity


@dataclass(frozen=True, slots=True)
class NumericValidationResult:
    """Outcome of deterministic numeric-consistency validation."""

    passed: bool
    reason: str
    suggested_verdict: Literal["ENTAILED", "EXAGGERATED", "UNSUPPORTED"]
    source_claims: tuple[NumericClaim, ...]
    tailored_claims: tuple[NumericClaim, ...]


def extract_numeric_claims(text: str) -> list[NumericClaim]:
    """Extract unit-normalized numeric claims with polarity from `text`."""
    claims: list[NumericClaim] = []
    for match in _NUMBER_UNIT_RE.finditer(text):
        num_str = match.group("num").replace(",", "")
        value = float(num_str)
        unit = (match.group("unit") or "").lower()
        scale = (match.group("scale") or "").lower()

        dimension: Dimension = "count"
        multiplier = 1.0
        polarity: Polarity = "higher_is_better"

        if unit in ("%", "percent"):
            dimension = "percent"
        elif unit in _DURATION_TO_MS:
            dimension = "duration_ms"
            multiplier = _DURATION_TO_MS[unit]
            prefix = text[max(0, match.start() - 32) : match.start()]
            if _LOWER_IS_BETTER_CONTEXT_RE.search(prefix):
                polarity = "lower_is_better"
        elif unit in _STORAGE_TO_BYTES:
            dimension = "storage_bytes"
            multiplier = _STORAGE_TO_BYTES[unit]
        elif scale in _SCALE_MULTIPLIERS:
            dimension = "count"
            multiplier = _SCALE_MULTIPLIERS[scale]

        claims.append(
            NumericClaim(
                raw=match.group(0),
                normalized_value=value * multiplier,
                dimension=dimension,
                polarity=polarity,
            )
        )
    return claims


def validate_numeric_consistency(source_text: str, tailored_text: str) -> NumericValidationResult:
    """Verify every numeric claim in `tailored_text` is entailed by `source_text`.

    - Counts, scale suffixes (`k`/`M`/`B`), storage (`KB`/`MB`/`GB`/`TB`), and percentages
      require `output <= source`.
    - Latency/duration targets (`to X ms`, `under X ms`, etc.) require `output >= source`.
    - Newly invented metrics in dimensions absent from `source_text` are rejected.
    """
    source_claims = extract_numeric_claims(source_text)
    tailored_claims = extract_numeric_claims(tailored_text)

    if not tailored_claims:
        return NumericValidationResult(
            passed=True,
            reason="no_numeric_claims_in_tailored",
            suggested_verdict="ENTAILED",
            source_claims=tuple(source_claims),
            tailored_claims=(),
        )

    eps = 1e-9
    by_dim: dict[Dimension, list[NumericClaim]] = {
        "count": [],
        "percent": [],
        "duration_ms": [],
        "storage_bytes": [],
    }
    for sc in source_claims:
        by_dim[sc.dimension].append(sc)

    for tc in tailored_claims:
        candidates = by_dim[tc.dimension]
        if not candidates:
            return NumericValidationResult(
                passed=False,
                reason=f"invented_{tc.dimension}_metric:{tc.raw}",
                suggested_verdict="UNSUPPORTED" if not source_claims else "EXAGGERATED",
                source_claims=tuple(source_claims),
                tailored_claims=tuple(tailored_claims),
            )

        if tc.polarity == "lower_is_better":
            if not any(tc.normalized_value + eps >= sc.normalized_value for sc in candidates):
                return NumericValidationResult(
                    passed=False,
                    reason=f"latency_target_exaggerated:{tc.raw}",
                    suggested_verdict="EXAGGERATED",
                    source_claims=tuple(source_claims),
                    tailored_claims=tuple(tailored_claims),
                )
        else:
            if not any(tc.normalized_value <= sc.normalized_value + eps for sc in candidates):
                return NumericValidationResult(
                    passed=False,
                    reason=f"metric_inflated:{tc.raw}",
                    suggested_verdict="EXAGGERATED",
                    source_claims=tuple(source_claims),
                    tailored_claims=tuple(tailored_claims),
                )

    return NumericValidationResult(
        passed=True,
        reason="numeric_consistent",
        suggested_verdict="ENTAILED",
        source_claims=tuple(source_claims),
        tailored_claims=tuple(tailored_claims),
    )
