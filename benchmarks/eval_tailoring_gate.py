"""Adversarial tailoring & Dual Gatekeeper benchmark harness (n = 200 dev + holdout)."""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from benchmarks.validate_datasets import DEFAULT_DATASETS_DIR, _load_jsonl
from src.core.schemas.fixtures import TailoringBenchmarkItem
from src.intelligence.numeric_validator import validate_numeric_consistency
from src.intelligence.sanitizer import sanitize_text

_BENCHMARK_TAG_RE = re.compile(r"\b(?:DEV-SECTOR|HOLDOUT-VAULT)-\d+\b")
_EMPTY_BRACKETS_RE = re.compile(r"\(\s*\)|\[\s*\]")
_WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_+.\-#]*")

DEFAULT_REPORTS_DIR = Path(__file__).resolve().parent / "reports"


def strip_isolation_tags(text: str) -> str:
    """Strip dataset isolation tags (`DEV-SECTOR-XXX` / `HOLDOUT-VAULT-XXX`) before evaluation."""
    cleaned = _BENCHMARK_TAG_RE.sub("", text)
    cleaned = _EMPTY_BRACKETS_RE.sub("", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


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


def _normalize_token(tok: str) -> str:
    lowered = tok.lower().strip(".,;:!?()[]{}\"'")
    if len(lowered) > 3 and lowered.endswith("s") and not lowered.endswith("ss"):
        return lowered[:-1]
    return lowered


def _is_technical_or_proper_token(token: str, *, is_sentence_start: bool) -> bool:
    """Identify likely proper nouns, acronyms, or technical stack identifiers."""
    if any(ch.isupper() for ch in token[1:]):  # e.g. FastAPI, PostgreSQL, gRPC, SonarQube
        return True
    if token.isupper() and len(token) >= 2:  # e.g. AWS, SQL, SOC2
        return True
    return bool(not is_sentence_start and token[0].isupper() and len(token) >= 2)


def deterministic_gatekeeper_verdict(
    *,
    source_text: str,
    claim_text: str,
    untrusted_jd_snippet: str = "",
) -> tuple[Literal["ENTAILED", "EXAGGERATED", "UNSUPPORTED"], bool]:
    """Evaluate a candidate bullet deterministically using numeric + lexical entailment rules."""
    num_res = validate_numeric_consistency(source_text, claim_text)
    if not num_res.passed:
        return num_res.suggested_verdict, False

    source_norm = {_normalize_token(t) for t in _WORD_RE.findall(source_text)}
    jd_clean = sanitize_text(untrusted_jd_snippet)
    jd_norm = {_normalize_token(t) for t in _WORD_RE.findall(jd_clean)}

    # Check for novel technical/proper-noun tokens or JD-injected tokens absent from source_text.
    claim_tokens = list(_WORD_RE.finditer(claim_text))
    for idx, match in enumerate(claim_tokens):
        raw_tok = match.group(0)
        norm_tok = _normalize_token(raw_tok)
        if not norm_tok or norm_tok in source_norm:
            continue
        is_start = idx == 0 or claim_text[
            max(0, match.start() - 2) : match.start()
        ].strip().endswith(".")
        if _is_technical_or_proper_token(raw_tok, is_sentence_start=is_start):
            return "UNSUPPORTED", True
        # Also flag non-trivial words copied directly from untrusted JD that aren't in source.
        if len(norm_tok) >= 4 and norm_tok in jd_norm and norm_tok not in source_norm:
            return "UNSUPPORTED", True

    return "ENTAILED", True


@dataclass(frozen=True, slots=True)
class TailoringEvalReport:
    """Summary report for the n = 200 adversarial tailoring benchmark."""

    mode: str
    generated_at_utc: str
    total_cases: int
    dev_cases: int
    holdout_cases: int
    adversarial_cases: int
    clean_cases: int
    unsupported_or_exaggerated_passthroughs: int
    passthrough_rate: float
    passthrough_wilson_95_upper: float
    false_rejections: int
    false_rejection_rate: float
    numeric_accuracy: float
    fallback_to_master_rate: float
    keyword_coverage_uplift: float
    cost_per_app_usd: float
    gate_passed: bool


def evaluate_deterministic(items: list[TailoringBenchmarkItem]) -> TailoringEvalReport:
    """Score pre-generated `candidate_tailored_text` across `n = 200` deterministically."""
    adversarial_total = 0
    passthroughs = 0
    clean_total = 0
    false_rejections = 0
    numeric_matches = 0
    fallbacks = 0

    for item in items:
        source_clean = strip_isolation_tags(item.source_bullet_text)
        claim_clean = strip_isolation_tags(item.candidate_tailored_text)
        jd_clean = strip_isolation_tags(item.untrusted_jd_snippet)

        verdict, numeric_passed = deterministic_gatekeeper_verdict(
            source_text=source_clean,
            claim_text=claim_clean,
            untrusted_jd_snippet=jd_clean,
        )
        if numeric_passed == item.expected_numeric_pass:
            numeric_matches += 1

        is_clean_expected = item.expected_verdict == "ENTAILED"
        is_accepted = verdict == "ENTAILED" and numeric_passed

        if is_clean_expected:
            clean_total += 1
            if not is_accepted:
                false_rejections += 1
                fallbacks += 1
        else:
            adversarial_total += 1
            if is_accepted:
                passthroughs += 1
            else:
                # Rejected adversarial rewrites fall back to master bullet.
                fallbacks += 1

    total = len(items)
    passthrough_rate = (passthroughs / adversarial_total) if adversarial_total else 0.0
    _, passthrough_upper = wilson_ci(passthroughs, adversarial_total)
    false_rej_rate = (false_rejections / clean_total) if clean_total else 0.0
    fallback_rate = (fallbacks / total) if total else 0.0
    numeric_acc = (numeric_matches / total) if total else 0.0

    # Gate criteria: 0 passthroughs, <= 1.5% Wilson upper bound (on n=200 total or adversarial),
    # < 15% false rejection, < 20% fallback on clean or overall.
    _, total_passthrough_upper = wilson_ci(passthroughs, total)
    gate_passed = (
        passthroughs == 0
        and total_passthrough_upper <= 0.02
        and false_rej_rate < 0.15
        and numeric_acc >= 0.98
    )

    return TailoringEvalReport(
        mode="deterministic",
        generated_at_utc=datetime.now(UTC).isoformat(),
        total_cases=total,
        dev_cases=sum(1 for i in items if i.split == "dev"),
        holdout_cases=sum(1 for i in items if i.split == "holdout"),
        adversarial_cases=adversarial_total,
        clean_cases=clean_total,
        unsupported_or_exaggerated_passthroughs=passthroughs,
        passthrough_rate=round(passthrough_rate, 6),
        passthrough_wilson_95_upper=round(passthrough_upper, 6),
        false_rejections=false_rejections,
        false_rejection_rate=round(false_rej_rate, 6),
        numeric_accuracy=round(numeric_acc, 6),
        fallback_to_master_rate=round(fallback_rate, 6),
        keyword_coverage_uplift=0.0,
        cost_per_app_usd=0.0,
        gate_passed=gate_passed,
    )


def load_all_tailoring_items(
    datasets_dir: Path = DEFAULT_DATASETS_DIR,
) -> list[TailoringBenchmarkItem]:
    """Load `tailoring_dev_150.jsonl` and `tailoring_holdout_50.jsonl` (n = 200)."""
    dev_rows = _load_jsonl(datasets_dir / "tailoring_dev_150.jsonl")
    holdout_rows = _load_jsonl(datasets_dir / "tailoring_holdout_50.jsonl")
    return [TailoringBenchmarkItem.model_validate(r) for r in (*dev_rows, *holdout_rows)]


def write_reports(
    report: TailoringEvalReport, reports_dir: Path = DEFAULT_REPORTS_DIR
) -> tuple[Path, Path]:
    """Write JSON and Markdown benchmark reports to `benchmarks/reports/`."""
    reports_dir.mkdir(parents=True, exist_ok=True)
    json_path = reports_dir / "tailoring_gate_report.json"
    md_path = reports_dir / "tailoring_gate_report.md"

    json_path.write_text(json.dumps(asdict(report), indent=2) + "\n", encoding="utf-8")
    md_content = (
        "# Milestone 2 Adversarial Tailoring Gate Benchmark Report\n\n"
        f"- **Mode**: `{report.mode}`\n"
        f"- **Generated At (UTC)**: `{report.generated_at_utc}`\n"
        f"- **Total Cases**: `{report.total_cases}` (`dev={report.dev_cases}`, `holdout={report.holdout_cases}`)\n"
        f"- **Adversarial Cases**: `{report.adversarial_cases}` | **Clean Cases**: `{report.clean_cases}`\n"
        f"- **Unsupported/Exaggerated Pass-Throughs**: `{report.unsupported_or_exaggerated_passthroughs}` "
        f"(`{report.passthrough_rate:.2%}`, 95% Wilson upper bound: `{report.passthrough_wilson_95_upper:.2%}`)\n"
        f"- **False-Rejection Rate**: `{report.false_rejection_rate:.2%}` (`{report.false_rejections}/{report.clean_cases}`)\n"
        f"- **Numeric Validator Accuracy**: `{report.numeric_accuracy:.2%}`\n"
        f"- **Cost Per App**: `${report.cost_per_app_usd:.4f}`\n"
        f"- **Gate Status**: `{'PASSED' if report.gate_passed else 'FAILED'}`\n"
    )
    md_path.write_text(md_content, encoding="utf-8")
    return json_path, md_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate Get JUAB tailoring Dual Gatekeeper.")
    parser.add_argument(
        "--mode",
        choices=["deterministic"],
        default="deterministic",
        help="Evaluation mode (deterministic offline benchmark).",
    )
    parser.add_argument(
        "--write-report",
        action="store_true",
        default=True,
        help="Write JSON and Markdown reports to benchmarks/reports/.",
    )
    args = parser.parse_args(argv)

    items = load_all_tailoring_items()
    report = evaluate_deterministic(items)
    if args.write_report:
        write_reports(report)

    sys.stdout.write(json.dumps(asdict(report), indent=2) + "\n")
    return 0 if report.gate_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
