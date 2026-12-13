"""Unit tests for Milestone 3 deterministic resume synthesis, page-budget loop, and ATS parse scorer."""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest

from benchmarks.eval_ats_parsers import (
    MinimalTextPDFRenderer,
    extract_text_pdfminer,
    extract_text_pymupdf,
    score_extracted_text,
)
from src.core.schemas.domain import TailoredBulletDiff
from src.core.schemas.fixtures import MasterResume
from src.synthesis.renderer import RenderedPDF, ResumeSynthesizer


def _load_seed_resume() -> MasterResume:
    path = Path(__file__).resolve().parents[2] / "seed" / "master_resume.json"
    return MasterResume.model_validate_json(path.read_text(encoding="utf-8"))


class _BulletBudgetFakeRenderer:
    """Fake PDFRenderer that exceeds 2 pages whenever total bullets > `max_bullets_for_2p`."""

    def __init__(self, *, max_bullets_for_2p: int) -> None:
        self._max_bullets = max_bullets_for_2p

    def render_pdf(self, html: str) -> RenderedPDF:
        bullet_count = html.count("<li>")
        pages = 3 if bullet_count > self._max_bullets else 2
        return RenderedPDF(pdf_bytes=b"%PDF-1.4\n%%EOF\n", page_count=pages)


@pytest.mark.asyncio
async def test_synthesizer_trims_non_recent_first_and_preserves_recent_floor(
    tmp_path: Path,
) -> None:
    """Page-budget loop trims lowest-relevance non-recent bullets first and keeps >= 2 per recent role."""
    resume = _load_seed_resume()
    diffs: list[TailoredBulletDiff] = []
    for r_idx, role in enumerate(resume.roles):
        for b_idx, bullet in enumerate(role.bullets):
            diffs.append(
                TailoredBulletDiff(
                    bullet_id=bullet.bullet_id,
                    original_text=bullet.text,
                    tailored_text=bullet.text,
                    entailment_verdict="ENTAILED",
                    relevance_score=0.95 - (r_idx * 0.1) - (b_idx * 0.05),
                )
            )

    # Seed resume has 2 recent roles (4 + 3 = 7 bullets) + 1 non-recent role.
    # Require <= 5 bullets so non-recent bullets are trimmed first, then excess recent bullets.
    synthesizer = ResumeSynthesizer(
        pdf_renderer=_BulletBudgetFakeRenderer(max_bullets_for_2p=5),
        max_pages=2,
        min_recent_bullets=2,
    )
    out_pdf = tmp_path / "resume.pdf"
    result = await synthesizer.synthesize(
        resume=resume,
        diffs=diffs,
        output_path=out_pdf,
        job_id=uuid4(),
        trace_id="t-synth",
    )

    assert result.page_count == 2
    assert result.floor_reached is False
    assert out_pdf.exists()
    assert len(result.trimmed_bullet_ids) > 0
    for role in result.post_trim_payload.roles:
        if role.is_recent:
            assert len(role.bullets) >= 2


@pytest.mark.asyncio
async def test_synthesizer_stops_cleanly_at_recent_bullet_floor() -> None:
    """If <= 2 pages cannot be reached without breaking >= 2 recent bullets, stop cleanly."""
    resume = _load_seed_resume()
    diffs = [
        TailoredBulletDiff(
            bullet_id=b.bullet_id,
            original_text=b.text,
            tailored_text=b.text,
            entailment_verdict="ENTAILED",
            relevance_score=0.8,
        )
        for role in resume.roles
        for b in role.bullets
    ]
    synthesizer = ResumeSynthesizer(
        pdf_renderer=_BulletBudgetFakeRenderer(max_bullets_for_2p=1),
        max_pages=2,
        min_recent_bullets=2,
    )
    result = await synthesizer.synthesize(resume=resume, diffs=diffs)
    assert result.floor_reached is True
    assert result.page_count == 3
    recent_roles = [r for r in result.post_trim_payload.roles if r.is_recent]
    assert len(recent_roles) == 2
    assert all(len(r.bullets) == 2 for r in recent_roles)


@pytest.mark.asyncio
async def test_ats_parse_scorer_achieves_95_percent_on_minimal_pdf() -> None:
    """Verify pdfminer.six and PyMuPDF extract >= 95% of post-trim fields from rendered PDF."""
    resume = _load_seed_resume()
    diffs = [
        TailoredBulletDiff(
            bullet_id=b.bullet_id,
            original_text=b.text,
            tailored_text=b.text,
            entailment_verdict="ENTAILED",
            relevance_score=0.85,
        )
        for role in resume.roles
        for b in role.bullets
    ]
    synthesizer = ResumeSynthesizer(pdf_renderer=MinimalTextPDFRenderer(), max_pages=2)
    synthesized = await synthesizer.synthesize(resume=resume, diffs=diffs)
    assert 1 <= synthesized.page_count <= 2

    pdfminer_res = score_extracted_text(
        parser_name="pdfminer.six",
        extracted_text=extract_text_pdfminer(synthesized.pdf_bytes),
        payload=synthesized.post_trim_payload,
    )
    pymupdf_res = score_extracted_text(
        parser_name="pymupdf",
        extracted_text=extract_text_pymupdf(synthesized.pdf_bytes),
        payload=synthesized.post_trim_payload,
    )
    assert pdfminer_res.accuracy >= 0.95
    assert pymupdf_res.accuracy >= 0.95
