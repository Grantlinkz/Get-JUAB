"""Deterministic WeasyPrint resume synthesis and page-budget trimming loop."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from uuid import UUID

from jinja2 import Environment, FileSystemLoader, select_autoescape

from src.core.logging import get_logger
from src.core.schemas.domain import StrictModel, TailoredBulletDiff
from src.core.schemas.fixtures import CandidateProfile, EducationEntry, MasterResume

logger = get_logger(__name__)

_DEFAULT_TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
_DEFAULT_TEMPLATE_NAME = "resume.html.j2"
_WEASYPRINT_SEMAPHORE = asyncio.Semaphore(1)
_WEASYPRINT_THREAD_LOCK = threading.Lock()


class PostTrimBullet(StrictModel):
    """Retained bullet included in the post-trim rendered resume."""

    bullet_id: str
    text: str
    relevance_score: float


class PostTrimRole(StrictModel):
    """Role entry after page-budget trimming."""

    role_id: str
    company: str
    title: str
    location: str
    start_date: str
    end_date: str | None = None
    is_recent: bool
    bullets: list[PostTrimBullet]


class PostTrimResumePayload(StrictModel):
    """Exact post-trim JSON payload used for HTML rendering and ATS parse verification."""

    profile: CandidateProfile
    roles: list[PostTrimRole]
    skills: list[str]
    education: list[EducationEntry]


@dataclass(frozen=True, slots=True)
class RenderedPDF:
    """Raw PDF bytes and rendered page count from a `PDFRenderer`."""

    pdf_bytes: bytes
    page_count: int


@dataclass(frozen=True, slots=True)
class SynthesizedResume:
    """Output artifact and metadata from `ResumeSynthesizer.synthesize`."""

    pdf_bytes: bytes
    pdf_path: Path | None
    page_count: int
    retained_bullet_ids: tuple[str, ...]
    trimmed_bullet_ids: tuple[str, ...]
    floor_reached: bool
    post_trim_payload: PostTrimResumePayload


class PDFRenderer(Protocol):
    """Protocol abstracting HTML-to-PDF rendering for testability and platform isolation."""

    def render_pdf(self, html: str) -> RenderedPDF:
        """Render HTML into PDF bytes and return `(pdf_bytes, page_count)`."""
        ...


class WeasyPrintPDFRenderer:
    """Lazy-importing WeasyPrint PDF renderer (requires GTK3/Pango on host)."""

    def render_pdf(self, html: str) -> RenderedPDF:
        """Render HTML to PDF via WeasyPrint with deterministic font embedding."""
        import weasyprint  # Lazy import so Windows unit tests without GTK3 can import module

        doc = weasyprint.HTML(string=html).render()
        page_count = len(doc.pages)
        pdf_bytes = doc.write_pdf()
        return RenderedPDF(pdf_bytes=pdf_bytes, page_count=page_count)


@dataclass
class _WorkingBullet:
    bullet_id: str
    text: str
    relevance_score: float
    role_idx: int
    bullet_idx: int
    is_recent: bool


@dataclass
class _WorkingRole:
    role_id: str
    company: str
    title: str
    location: str
    start_date: str
    end_date: str | None
    is_recent: bool
    bullets: list[_WorkingBullet]


class ResumeSynthesizer:
    """Renders single-column resumes and trims lowest-relevance bullets to fit 1-2 pages."""

    def __init__(
        self,
        *,
        pdf_renderer: PDFRenderer | None = None,
        templates_dir: Path | None = None,
        template_name: str = _DEFAULT_TEMPLATE_NAME,
        max_pages: int = 2,
        min_recent_bullets: int = 2,
        semaphore: asyncio.Semaphore | None = None,
        render_lock: threading.Lock | None = None,
    ) -> None:
        if max_pages < 1:
            raise ValueError("max_pages must be >= 1")
        if min_recent_bullets < 1:
            raise ValueError("min_recent_bullets must be >= 1")
        self._pdf_renderer: PDFRenderer = pdf_renderer or WeasyPrintPDFRenderer()
        self._templates_dir = templates_dir or _DEFAULT_TEMPLATES_DIR
        self._template_name = template_name
        self._max_pages = max_pages
        self._min_recent_bullets = min_recent_bullets
        self._semaphore = semaphore or _WEASYPRINT_SEMAPHORE
        self._render_lock = render_lock or _WEASYPRINT_THREAD_LOCK
        self._jinja_env = Environment(
            loader=FileSystemLoader(str(self._templates_dir)),
            autoescape=select_autoescape(enabled_extensions=("html", "j2")),
        )

    def _build_working_roles(
        self,
        resume: MasterResume,
        diffs: Sequence[TailoredBulletDiff],
    ) -> list[_WorkingRole]:
        diff_map = {d.bullet_id: d for d in diffs}
        working_roles: list[_WorkingRole] = []
        for r_idx, role in enumerate(resume.roles):
            w_bullets: list[_WorkingBullet] = []
            for b_idx, bullet in enumerate(role.bullets):
                diff = diff_map.get(bullet.bullet_id)
                text = diff.tailored_text if diff is not None else bullet.text
                relevance = diff.relevance_score if diff is not None else 0.5
                w_bullets.append(
                    _WorkingBullet(
                        bullet_id=bullet.bullet_id,
                        text=text,
                        relevance_score=relevance,
                        role_idx=r_idx,
                        bullet_idx=b_idx,
                        is_recent=role.is_recent,
                    )
                )
            working_roles.append(
                _WorkingRole(
                    role_id=role.role_id,
                    company=role.company,
                    title=role.title,
                    location=role.location,
                    start_date=role.start_date,
                    end_date=role.end_date,
                    is_recent=role.is_recent,
                    bullets=w_bullets,
                )
            )
        return working_roles

    @staticmethod
    def _to_payload(
        resume: MasterResume,
        working_roles: list[_WorkingRole],
    ) -> PostTrimResumePayload:
        roles_out: list[PostTrimRole] = []
        for role in working_roles:
            if not role.bullets:
                continue
            roles_out.append(
                PostTrimRole(
                    role_id=role.role_id,
                    company=role.company,
                    title=role.title,
                    location=role.location,
                    start_date=role.start_date,
                    end_date=role.end_date,
                    is_recent=role.is_recent,
                    bullets=[
                        PostTrimBullet(
                            bullet_id=b.bullet_id,
                            text=b.text,
                            relevance_score=b.relevance_score,
                        )
                        for b in role.bullets
                    ],
                )
            )
        return PostTrimResumePayload(
            profile=resume.profile,
            roles=roles_out,
            skills=list(resume.skills),
            education=list(resume.education),
        )

    def _select_next_trim_target(self, working_roles: list[_WorkingRole]) -> _WorkingBullet | None:
        """Select lowest-relevance trimmable bullet: non-recent first, then recent (>2 bullets)."""
        candidates: list[tuple[tuple[int, float, int, int, str], _WorkingBullet]] = []
        for role in working_roles:
            if role.is_recent and len(role.bullets) <= self._min_recent_bullets:
                continue
            tier = 1 if role.is_recent else 0
            for bullet in role.bullets:
                sort_key = (
                    tier,
                    bullet.relevance_score,
                    bullet.role_idx,
                    bullet.bullet_idx,
                    bullet.bullet_id,
                )
                candidates.append((sort_key, bullet))
        if not candidates:
            return None
        candidates.sort(key=lambda item: item[0])
        return candidates[0][1]

    def render_html(self, payload: PostTrimResumePayload) -> str:
        """Render a `PostTrimResumePayload` to deterministic ATS-friendly HTML."""
        template = self._jinja_env.get_template(self._template_name)
        return template.render(payload=payload)

    async def synthesize(
        self,
        *,
        resume: MasterResume,
        diffs: Sequence[TailoredBulletDiff],
        output_path: Path | None = None,
        job_id: UUID | None = None,
        trace_id: str | None = None,
    ) -> SynthesizedResume:
        """Render resume and deterministically trim bullets until within page budget."""
        working_roles = self._build_working_roles(resume, diffs)
        trimmed_ids: list[str] = []
        floor_reached = False

        def _render_sync(rendered_html: str) -> RenderedPDF:
            with self._render_lock:
                return self._pdf_renderer.render_pdf(rendered_html)

        async with self._semaphore:
            while True:
                payload = self._to_payload(resume, working_roles)
                html = self.render_html(payload)
                rendered = await asyncio.to_thread(_render_sync, html)
                if rendered.page_count <= self._max_pages:
                    break

                target = self._select_next_trim_target(working_roles)
                if target is None:
                    floor_reached = True
                    logger.warning(
                        "page_budget_floor_reached",
                        trace_id=trace_id,
                        job_id=str(job_id) if job_id else None,
                        page_count=rendered.page_count,
                        max_pages=self._max_pages,
                        trimmed_count=len(trimmed_ids),
                    )
                    break

                role_obj = working_roles[target.role_idx]
                role_obj.bullets = [b for b in role_obj.bullets if b.bullet_id != target.bullet_id]
                trimmed_ids.append(target.bullet_id)

        if output_path is not None:
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_bytes(rendered.pdf_bytes)

        retained_ids = tuple(b.bullet_id for role in payload.roles for b in role.bullets)
        logger.info(
            "resume_synthesized",
            trace_id=trace_id,
            job_id=str(job_id) if job_id else None,
            page_count=rendered.page_count,
            retained_count=len(retained_ids),
            trimmed_count=len(trimmed_ids),
            floor_reached=floor_reached,
        )
        return SynthesizedResume(
            pdf_bytes=rendered.pdf_bytes,
            pdf_path=output_path,
            page_count=rendered.page_count,
            retained_bullet_ids=retained_ids,
            trimmed_bullet_ids=tuple(trimmed_ids),
            floor_reached=floor_reached,
            post_trim_payload=payload,
        )
