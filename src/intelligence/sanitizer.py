"""Prompt-hardened XML-delimited sanitizer for untrusted job descriptions and metadata."""

from __future__ import annotations

import html
import re
from html.parser import HTMLParser

UNTRUSTED_OPEN_TAG = "<untrusted_job_description>"
UNTRUSTED_CLOSE_TAG = "</untrusted_job_description>"
MAX_SANITIZE_INPUT_CHARS = 50_000

_HIDDEN_STYLE_RE = re.compile(
    r"(?:display\s*:\s*none"
    r"|visibility\s*:\s*hidden"
    r"|opacity\s*:\s*0(?:\.0+)?(?:\s*;|$)"
    r"|font-size\s*:\s*0(?:px|pt|em|rem)?(?:\s*;|$))",
    re.IGNORECASE,
)
_VOID_HTML_TAGS: frozenset[str] = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)
_IGNORED_SUBTREE_TAGS: frozenset[str] = frozenset({"script", "style", "noscript", "template"})


def _is_hidden_attrs(attrs: list[tuple[str, str | None]]) -> bool:
    for name, value in attrs:
        attr_name = name.lower()
        attr_val = (value or "").strip()
        if attr_name == "hidden":
            return True
        if attr_name == "aria-hidden" and attr_val.lower() == "true":
            return True
        if attr_name == "style" and _HIDDEN_STYLE_RE.search(attr_val):
            return True
    return False


class _SanitizingHTMLParser(HTMLParser):
    """Single-pass HTML parser that drops hidden/script subtrees and keeps visible text."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self._chunks: list[str] = []
        self._skip_stack: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lowered = tag.lower()
        if self._skip_stack:
            if lowered not in _VOID_HTML_TAGS:
                self._skip_stack.append(lowered)
            return
        if lowered in _IGNORED_SUBTREE_TAGS or _is_hidden_attrs(attrs):
            if lowered not in _VOID_HTML_TAGS:
                self._skip_stack.append(lowered)
            return
        self._chunks.append(" ")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if not self._skip_stack:
            self._chunks.append(" ")

    def handle_endtag(self, tag: str) -> None:
        lowered = tag.lower()
        if self._skip_stack:
            if lowered in self._skip_stack:
                while self._skip_stack:
                    popped = self._skip_stack.pop()
                    if popped == lowered:
                        break
            return
        self._chunks.append(" ")

    def handle_data(self, data: str) -> None:
        if not self._skip_stack:
            self._chunks.append(data)

    def handle_entityref(self, name: str) -> None:
        if not self._skip_stack:
            self._chunks.append(html.unescape(f"&{name};"))

    def handle_charref(self, name: str) -> None:
        if not self._skip_stack:
            self._chunks.append(html.unescape(f"&#{name};"))

    def handle_comment(self, data: str) -> None:
        return

    def get_text(self) -> str:
        return "".join(self._chunks)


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


def _escape_unclosed_brackets(text: str) -> str:
    """Escape unclosed `<` in O(n) so HTMLParser never rescans trailing suffixes."""
    if "<" not in text:
        return text
    out: list[str] = []
    idx = 0
    n = len(text)
    gt = text.find(">")
    while idx < n:
        lt = text.find("<", idx)
        if lt == -1:
            out.append(text[idx:])
            break
        out.append(text[idx:lt])
        while gt != -1 and gt < lt:
            gt = text.find(">", gt + 1)
        if gt == -1:
            out.append(text[lt:].replace("<", "&lt;"))
            break
        next_lt = text.find("<", lt + 1)
        if next_lt != -1 and next_lt < gt:
            out.append("&lt;")
            idx = lt + 1
        else:
            out.append(text[lt : gt + 1])
            idx = gt + 1
    return "".join(out)


def sanitize_text(raw: str, *, max_chars: int = MAX_SANITIZE_INPUT_CHARS) -> str:
    """Strip hidden HTML, invisible/bidi chars, and XML breakout tags from untrusted text.

    Intended for clean storage (e.g., `JobSpec.raw_description_sanitized`) without
    adding XML wrapper delimiters.
    """
    if not raw:
        return ""
    if len(raw) > max_chars:
        raw = raw[:max_chars]

    cleaned = _INVISIBLE_CHARS_RE.sub("", raw)
    cleaned = _CONTROL_CHARS_RE.sub("", cleaned)

    # Neutralize breakout attempts before and after HTML unescaping so encoded variants are caught.
    cleaned = _TAG_BREAKOUT_RE.sub("[ESCAPED_UNTRUSTED_TAG]", cleaned)
    unescaped = html.unescape(cleaned)
    cleaned = _TAG_BREAKOUT_RE.sub("[ESCAPED_UNTRUSTED_TAG]", unescaped)

    if "<" in cleaned and ">" in cleaned:
        cleaned = _escape_unclosed_brackets(cleaned)
        parser = _SanitizingHTMLParser()
        parser.feed(cleaned)
        parser.close()
        cleaned = parser.get_text()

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
