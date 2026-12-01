"""Draft body layout: plain text to HTML, a styled wrapper, a signature, and placement above a reply quote.

Pure functions only (no Graph, no settings). Markers are data attributes, so a body this server already
laid out is recognised and never wrapped or signed twice.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass

BODY_ATTR = "data-mcp-body"
SIGNATURE_ATTR = "data-mcp-signature"
DEFAULT_BODY_STYLE = "font-family:Aptos,Calibri,Arial,sans-serif;font-size:11pt;color:#222222;line-height:1.45;"

_DOCUMENT_RE = re.compile(r"<\s*(?:html|body)\b", re.IGNORECASE)
_BODY_OPEN_RE = re.compile(r"<body\b[^>]*>", re.IGNORECASE)
_BODY_CLOSE_RE = re.compile(r"</body\s*>", re.IGNORECASE)
_URL_RE = re.compile(r"https?://[^\s<>\"']+")
_URL_TRAILING = ".,;:!?)]}»"


@dataclass(frozen=True)
class Signature:
    """One signature: ``html`` is the fragment inserted into drafts (the source's ``<body>`` content)."""

    id: str
    language: str
    html: str
    mailboxes: frozenset[str] | None = None  # lower-case addresses; None = any mailbox


def _linkify(escaped_line: str) -> str:
    def repl(m: re.Match[str]) -> str:
        url = m.group(0)
        tail = ""
        while url and url[-1] in _URL_TRAILING:
            tail = url[-1] + tail
            url = url[:-1]
        return f'<a href="{url}">{url}</a>{tail}' if url else m.group(0)

    return _URL_RE.sub(repl, escaped_line)


def text_to_html(text: str) -> str:
    """Escape plain text, keep every line break as ``<br>`` and make http(s) links clickable."""
    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return "<br>".join(_linkify(html.escape(line, quote=False)) for line in lines)


def is_document(markup: str) -> bool:
    """True when ``markup`` is a whole HTML document (has ``<html>`` or ``<body>``)."""
    return bool(_DOCUMENT_RE.search(markup or ""))


def body_inner(markup: str) -> str:
    """The content of ``<body>`` when present (attributes such as margins dropped), else ``markup``."""
    m = _BODY_OPEN_RE.search(markup or "")
    if not m:
        return (markup or "").strip()
    end = _BODY_CLOSE_RE.search(markup, m.end())
    return markup[m.end() : end.start() if end else len(markup)].strip()


def wrap_body(fragment: str, style: str) -> str:
    """Wrap ``fragment`` in the styled body ``<div>``; a fragment already wrapped is returned unchanged."""
    if BODY_ATTR in fragment:
        return fragment
    return f'<div {BODY_ATTR}="1" style="{style}">{fragment}</div>'


def signature_present(markup: str, markers: tuple[str, ...] = ()) -> bool:
    """True when ``markup`` already carries a signature (our attribute or a configured marker)."""
    if SIGNATURE_ATTR in markup:
        return True
    return any(m and m in markup for m in markers)


def signature_block(sig: Signature) -> str:
    return f'<div {SIGNATURE_ATTR}="{html.escape(sig.id)}" style="margin-top:12pt;">{sig.html}</div>'


def compose_body(
    body: str,
    content_type: str,
    *,
    style: str,
    signature: Signature | None,
    markers: tuple[str, ...] = (),
) -> str:
    """HTML for a new message: text converted, fragment wrapped, signature appended unless already there.

    A whole document (``<html>``/``<body>``) is kept as it is; the signature goes before ``</body>``.
    """
    is_text = (content_type or "Text").strip().lower() != "html"
    markup = text_to_html(body) if is_text else (body or "")
    sig = signature if signature and not signature_present(markup, markers) else None
    if not is_text and is_document(markup):
        if not sig:
            return markup
        end = _BODY_CLOSE_RE.search(markup)
        block = signature_block(sig)
        return markup[: end.start()] + block + markup[end.start() :] if end else markup + block
    out = wrap_body(markup, style)
    return out + signature_block(sig) if sig else out


def reply_block(
    comment: str | None,
    content_type: str,
    *,
    style: str,
    signature: Signature | None,
    markers: tuple[str, ...] = (),
) -> str:
    """Our part of a reply (text and signature), or '' when there is nothing to add."""
    if not (comment or "").strip() and signature is None:
        return ""
    is_text = (content_type or "Text").strip().lower() != "html"
    markup = text_to_html(comment or "") if is_text else body_inner(comment or "")
    sig = signature if signature and not signature_present(markup, markers) else None
    out = wrap_body(markup, style) if markup else ""
    return out + (signature_block(sig) if sig else "")


def insert_above_quote(draft_content: str, draft_content_type: str, block: str) -> str:
    """Put ``block`` at the top of a reply draft's body, above Graph's quote (``<hr>`` + ``divRplyFwdMsg``).

    A plain-text draft body (original sent as text) is converted to HTML first, keeping its line breaks.
    """
    content = draft_content or ""
    if (draft_content_type or "").strip().lower() != "html":
        content = f"<html><body>{text_to_html(content)}</body></html>"
    if not block:
        return content
    sep = block + "<br>"
    m = _BODY_OPEN_RE.search(content)
    if not m:
        return sep + content
    return content[: m.end()] + sep + content[m.end() :]


_BREAK_TAGS = re.compile(r"<\s*(?:br|/p|/div|/tr|/li|/h[1-6])\b[^>]*>", re.IGNORECASE)
_CELL_TAGS = re.compile(r"<\s*/t[dh]\s*>", re.IGNORECASE)
_DROP_BLOCKS = re.compile(r"<(style|script|head)\b.*?</\1\s*>", re.IGNORECASE | re.DOTALL)
_TAGS = re.compile(r"<[^>]+>")


def html_to_text(markup: str) -> str:
    """Readable plain text of an HTML fragment (for previews)."""
    s = _DROP_BLOCKS.sub("", markup or "")
    s = _BREAK_TAGS.sub("\n", s)
    s = _CELL_TAGS.sub(" ", s)
    s = html.unescape(_TAGS.sub("", s)).replace("\xa0", " ")
    lines = [" ".join(line.split()) for line in s.split("\n")]
    out: list[str] = []
    for line in lines:
        if line or (out and out[-1]):
            out.append(line)
    return "\n".join(out).strip()
