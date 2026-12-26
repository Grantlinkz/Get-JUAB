"""Cross-family Dual Gatekeeper (deterministic numeric validator + NLI judge)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import Field, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import Settings, get_settings
from src.core.llm_router import LiteLLMRouter
from src.core.logging import get_logger
from src.core.metrics import NLI_GATEKEEPER_OUTCOMES_TOTAL
from src.core.schemas.domain import EntailmentAudit, StrictModel
from src.intelligence.numeric_validator import validate_numeric_consistency

logger = get_logger(__name__)

_DEFAULT_NLI_PROMPT_PATH = Path(__file__).resolve().parents[2] / "prompts" / "nli_judge_v1.txt"


class _NLIJudgeItem(StrictModel):
    source_bullet_id: str = Field(min_length=1)
    verdict: Literal["ENTAILED", "EXAGGERATED", "UNSUPPORTED"]
    reason: str = ""


class _NLIJudgeResponse(StrictModel):
    audits: list[_NLIJudgeItem]


@dataclass(frozen=True, slots=True)
class BulletCandidate:
    """Pair of immutable source bullet and candidate tailored claim."""

    bullet_id: str
    source_text: str
    claim_text: str


def _parse_nli_response(
    raw_json: str,
) -> dict[str, Literal["ENTAILED", "EXAGGERATED", "UNSUPPORTED"]]:
    cleaned = raw_json.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        if cleaned.lower().startswith("json"):
            cleaned = cleaned[4:].strip()
    parsed = _NLIJudgeResponse.model_validate(json.loads(cleaned))
    verdicts: dict[str, Literal["ENTAILED", "EXAGGERATED", "UNSUPPORTED"]] = {}
    for item in parsed.audits:
        if item.source_bullet_id in verdicts:
            raise ValueError(f"Duplicate source_bullet_id in NLI response: {item.source_bullet_id}")
        verdicts[item.source_bullet_id] = item.verdict
    return verdicts


class DualGatekeeper:
    """Enforces deterministic numeric consistency followed by cross-family NLI verification."""

    def __init__(
        self,
        *,
        llm_router: LiteLLMRouter | None = None,
        settings: Settings | None = None,
        prompt_path: Path | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._llm_router = llm_router
        path = prompt_path or _DEFAULT_NLI_PROMPT_PATH
        self._system_prompt = path.read_text(encoding="utf-8")

    def evaluate_numeric_only(
        self,
        candidates: list[BulletCandidate],
        *,
        retry_count: int = 0,
    ) -> list[EntailmentAudit]:
        """Run only the deterministic `$0` numeric validator (used in offline/deterministic mode)."""
        audits: list[EntailmentAudit] = []
        for cand in candidates:
            num_res = validate_numeric_consistency(cand.source_text, cand.claim_text)
            verdict = "ENTAILED" if num_res.passed else num_res.suggested_verdict
            audits.append(
                EntailmentAudit(
                    verdict=verdict,
                    claim_text=cand.claim_text,
                    source_bullet_id=cand.bullet_id,
                    numeric_check_passed=num_res.passed,
                    retry_count=retry_count,
                )
            )
        return audits

    async def evaluate(
        self,
        session: AsyncSession,
        candidates: list[BulletCandidate],
        *,
        job_id: UUID | None = None,
        trace_id: str | None = None,
        retry_count: int = 0,
    ) -> list[EntailmentAudit]:
        """Run numeric validator first, then batched cross-family NLI judge on survivors."""
        if not candidates:
            return []

        seen_ids: set[str] = set()
        for cand in candidates:
            if cand.bullet_id in seen_ids:
                raise ValueError(f"Duplicate bullet_id in candidates: {cand.bullet_id}")
            seen_ids.add(cand.bullet_id)

        numeric_results = {
            cand.bullet_id: validate_numeric_consistency(cand.source_text, cand.claim_text)
            for cand in candidates
        }
        survivors = [c for c in candidates if numeric_results[c.bullet_id].passed]

        nli_verdicts: dict[str, Literal["ENTAILED", "EXAGGERATED", "UNSUPPORTED"]] = {}
        if survivors:
            if self._llm_router is None:
                raise RuntimeError("LiteLLMRouter is required for live NLI evaluation")
            payload = [
                {
                    "source_bullet_id": c.bullet_id,
                    "source_text": c.source_text,
                    "claim_text": c.claim_text,
                }
                for c in survivors
            ]
            messages = [
                {"role": "system", "content": self._system_prompt},
                {"role": "user", "content": json.dumps({"items": payload}, ensure_ascii=False)},
            ]
            local_nli = self._settings.OLLAMA_NLI_MODEL.strip()
            if self._settings.LLM_ROUTE_MODE == "local" and local_nli:
                result = await self._llm_router.call_local_first(
                    session,
                    messages=messages,
                    stage="nli_gatekeeper",
                    job_id=job_id,
                    trace_id=trace_id,
                    temperature=0.0,
                    max_tokens=1024,
                    local_model=local_nli,
                    fallback_model=self._settings.NLI_JUDGE_MODEL,
                    timeout_seconds=self._settings.OLLAMA_TAILOR_TIMEOUT_SECONDS,
                )
            else:
                result = await self._llm_router.call_cloud(
                    session,
                    model=self._settings.NLI_JUDGE_MODEL,
                    messages=messages,
                    stage="nli_gatekeeper",
                    job_id=job_id,
                    trace_id=trace_id,
                    temperature=0.0,
                    max_tokens=1024,
                    route="nli_judge",
                )
            try:
                nli_verdicts = _parse_nli_response(result.content)
            except (json.JSONDecodeError, ValidationError, ValueError) as exc:
                logger.warning(
                    "nli_judge_parse_failed",
                    trace_id=trace_id,
                    job_id=str(job_id) if job_id else None,
                    error_type=type(exc).__name__,
                )
                nli_verdicts = {}

        audits: list[EntailmentAudit] = []
        for cand in candidates:
            num_res = numeric_results[cand.bullet_id]
            if not num_res.passed:
                verdict: Literal["ENTAILED", "EXAGGERATED", "UNSUPPORTED"] = (
                    num_res.suggested_verdict
                )
            else:
                # Fail closed to UNSUPPORTED if judge omitted this bullet_id or returned invalid JSON.
                verdict = nli_verdicts.get(cand.bullet_id, "UNSUPPORTED")

            audit = EntailmentAudit(
                verdict=verdict,
                claim_text=cand.claim_text,
                source_bullet_id=cand.bullet_id,
                numeric_check_passed=num_res.passed,
                retry_count=retry_count,
            )
            NLI_GATEKEEPER_OUTCOMES_TOTAL.labels(verdict=audit.verdict).inc()
            audits.append(audit)

        logger.info(
            "dual_gatekeeper_completed",
            trace_id=trace_id,
            job_id=str(job_id) if job_id else None,
            stage="nli_gatekeeper",
            total_bullets=len(audits),
            entailed_count=sum(1 for a in audits if a.verdict == "ENTAILED"),
            rejected_count=sum(1 for a in audits if a.verdict != "ENTAILED"),
            retry_count=retry_count,
        )
        return audits
