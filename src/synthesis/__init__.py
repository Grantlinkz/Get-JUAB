"""Deterministic ATS-friendly resume synthesis and page-budget trimming."""

from src.synthesis.renderer import (
    PDFRenderer,
    PostTrimBullet,
    PostTrimResumePayload,
    PostTrimRole,
    ResumeSynthesizer,
    SynthesizedResume,
    WeasyPrintPDFRenderer,
)

__all__ = [
    "PDFRenderer",
    "PostTrimBullet",
    "PostTrimResumePayload",
    "PostTrimRole",
    "ResumeSynthesizer",
    "SynthesizedResume",
    "WeasyPrintPDFRenderer",
]
