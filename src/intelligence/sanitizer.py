"""Prompt-hardened XML-delimited sanitizer for untrusted job descriptions and metadata."""

from __future__ import annotations

import html
import re

UNTRUSTED_OPEN_TAG = "<untrusted_job_description>"
UNTRUSTED_CLOSE_TAG = "</untrusted_job_description>"

_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_SCRIPT_STYLE_RE = re.compile(
    r"<\s*(script|style)\b[^>]*>.*?<\s*/\s*\1\s*>", re.IGNORECASE | re.DOTALL
)
_HIDDEN_ELEMENT_RE = re.compile(
    r"<\s*(?P<tag>[a-zA-Z0-9]+)\b[^>]*(?:"
    r"display\s*:\s*none"
    r"|visibility\s*:\s*hidden"
    r"|opacity\s*:\s*0(?:\.0+)?(?:\s*;|\s*\"|\s*')"
    r"|font-size\s*:\s*0(?:px|pt|em|rem)?"
    r"|aria-hidden\s*=\s*[\"']?true[\"']?"
    r"|\bhidden\b"
    r")[^>]*>.*?<\s*/\s*(?P=tag)\s*>",
    re.IGNORECASE | re.DOTALL,
)
_HTML_TAG_RE = re.compile(r"<[^>]+>")

# Zero-width, directional/bidi, soft-hyphen, and invisible formatting characters.
_INVISIBLE_CHARS_RE = re.compile(
    r"[\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180e"
    r"\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff\uffa0]"
)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# Matches closing or opening untrusted_job_description tag variants (case, whitespace, entities).
_TAG_BREAKOUT_RE = re.compile(
    r"(?:<|&lt;|&#0*60;|&#x0*3c;)\s*/?\s*untrusted_job_description\s*(?:>|&gt;|&#0*62;|&#x0*3e;)",
    re.IGNORECASE,
)


def sanitize_text(raw: str) -> str:
    """Strip hidden HTML, invisible/bidi chars, and XML breakout tags from untrusted text.

    Intended for clean storage (e.g., `JobSpec.raw_description_sanitized`) without
    adding XML wrapper delimiters.
    """
    if not raw:
        return ""

    cleaned = _INVISIBLE_CHARS_RE.sub("", raw)
    cleaned = _CONTROL_CHARS_RE.sub("", cleaned)

    # Neutralize breakout attempts before and after HTML unescaping so encoded variants are caught.
    cleaned = _TAG_BREAKOUT_RE.sub("[ESCAPED_UNTRUSTED_TAG]", cleaned)
    unescaped = html.unescape(cleaned)
    cleaned = _TAG_BREAKOUT_RE.sub("[ESCAPED_UNTRUSTED_TAG]", unescaped)

    cleaned = _HTML_COMMENT_RE.sub(" ", cleaned)
    cleaned = _SCRIPT_STYLE_RE.sub(" ", cleaned)
    cleaned = _HIDDEN_ELEMENT_RE.sub(" ", cleaned)
    cleaned = _HTML_TAG_RE.sub(" ", cleaned)

    # Re-run invisible/control char and breakout check after HTML tag stripping.
    cleaned = _INVISIBLE_CHARS_RE.sub("", cleaned)
    cleaned = _CONTROL_CHARS_RE.sub("", cleaned)
    cleaned = _TAG_BREAKOUT_RE.sub("[ESCAPED_UNTRUSTED_TAG]", cleaned)

    # Normalize horizontal whitespace while preserving line structure.
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in cleaned.splitlines()]
    normalized = "\n".join(line for line in lines if line)
    return normalized.strip()


def wrap_untrusted_context(
    *,
    description: str,
    company_name: str = "",
    role_title: str = "",
    canonical_url: str = "",
    forwarded_email_body: str | None = None,
) -> str:
    """Sanitize all untrusted job fields and wrap them in a single XML delimiter block.

    Prevents double-wrapping even if inputs already contain escaped or raw XML delimiters.
    """
    sections: list[str] = []
    if company_name:
        sections.append(f"company_name: {sanitize_text(company_name)}")
    if role_title:
        sections.append(f"role_title: {sanitize_text(role_title)}")
    if canonical_url:
        sections.append(f"canonical_url: {sanitize_text(canonical_url)}")
    if forwarded_email_body:
        sections.append(f"forwarded_email_body:\n{sanitize_text(forwarded_email_body)}")
    sections.append(f"job_description:\n{sanitize_text(description)}")

    inner = "\n".join(sections)
    # Final defense-in-depth: ensure the inner payload cannot close the outer XML tag.
    inner = _TAG_BREAKOUT_RE.sub("[ESCAPED_UNTRUSTED_TAG]", inner)
    return f"{UNTRUSTED_OPEN_TAG}\n{inner}\n{UNTRUSTED_CLOSE_TAG}"
