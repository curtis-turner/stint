"""Atlassian Document Format (ADF) support.

* ``wrap_plain_text`` – plain-text → ADF wrapper used by the Cloud write
  path (paragraphs on blank lines, ``hardBreak`` nodes within a
  paragraph).
* ``wrap_text`` – public alias for ``wrap_plain_text``.
* ``parse_text`` – convert an ADF document back to plain text (paragraphs,
  headings, hardBreaks; other nodes flattened).
* Builder helpers for structured content: ``doc``, ``paragraph``,
  ``heading``, ``bullet_list``, ``ordered_list``, ``code_block``,
  ``hard_break``, ``text``, ``bold``, ``italic``, ``code``, ``strike``,
  ``link``. Node shapes live-verified (notes/adf_research.md).

The parser handles paragraphs, text nodes, and ignores unknown nodes.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Literal

SYSTEM_TEXT_FIELDS: frozenset[str] = frozenset({"description", "environment"})
"""Cloud v3 system fields stored as ADF documents.

A bare string write for either 400s with ``Operation value must be an
Atlassian Document`` (live-verified 2026-12-10, scripts/probe_adf_system_fields.py).
Consumed by the payload builder (wrap on write) and hydrate (parse on read).
"""


# ---------------------------------------------------------------------------
#  Wrapping helpers
# ---------------------------------------------------------------------------


def wrap_plain_text(text: str) -> dict:
    """Wrap a plain string in the ADF document shape Cloud accepts.

    Blank lines (``\\n\\n``) split paragraphs. A single ``\\n`` becomes a
    ``hardBreak`` node inside the paragraph — ADF text nodes do not render
    embedded newlines (live-verified: a text/hardBreak/text paragraph
    round-trips verbatim, notes/adf_research.md).
    """
    if not text:
        return {"type": "doc", "version": 1, "content": []}
    content: list[dict] = []
    for chunk in text.split("\n\n"):
        chunk = chunk.strip()
        if not chunk:
            continue
        nodes: list[dict] = []
        for i, piece in enumerate(chunk.split("\n")):
            if i > 0:
                nodes.append({"type": "hardBreak"})
            piece = piece.strip()
            if piece:
                nodes.append({"type": "text", "text": piece})
        content.append({"type": "paragraph", "content": nodes})
    return {"type": "doc", "version": 1, "content": content}


# Public alias
wrap_text = wrap_plain_text

# ---------------------------------------------------------------------------
#  Parsing helpers
# ---------------------------------------------------------------------------


def parse_text(adf: dict) -> str:
    """Parse an ADF dict into plain text.

    Paragraphs are separated by two newlines; ``hardBreak`` nodes become a
    single ``\\n`` so documents written with ``wrap_plain_text`` round-trip.
    Other node types are ignored for now — full-fidelity flattening
    (headings, lists, marks, tables) is GH #81.
    """
    if not isinstance(adf, dict) or adf.get("type") != "doc":
        return ""
    paragraphs: list[str] = []
    for node in adf.get("content", []):
        if node.get("type") == "paragraph":
            texts: list[str] = []
            for leaf in node.get("content", []):
                if leaf.get("type") == "text":
                    texts.append(leaf.get("text", ""))
                elif leaf.get("type") == "hardBreak":
                    texts.append("\n")
            paragraphs.append("".join(texts))
    return "\n\n".join(paragraphs)


# ---------------------------------------------------------------------------
#  Builder helpers (structured content; see notes/adf_research.md)
# ---------------------------------------------------------------------------

MarkName = Literal["bold", "italic", "code", "strike"]


def text(body: str, marks: Sequence[MarkName] | None = None) -> dict:
    """An ADF text node, optionally with inline marks (bold, italic, code,
    strike)."""
    node: dict[str, Any] = {"type": "text", "text": body}
    if marks:
        node["marks"] = [{"type": m} for m in marks]
    return node


def bold(body: str) -> dict:
    """A bold-marked text node."""
    return text(body, ["bold"])


def italic(body: str) -> dict:
    """An italic-marked text node."""
    return text(body, ["italic"])


def code(body: str) -> dict:
    """An inline-code-marked text node."""
    return text(body, ["code"])


def strike(body: str) -> dict:
    """A strike-through-marked text node."""
    return text(body, ["strike"])


def link(body: str, href: str) -> dict:
    """A link-marked text node."""
    return {
        "type": "text",
        "text": body,
        "marks": [{"type": "link", "attrs": {"href": href}}],
    }


def hard_break() -> dict:
    """An intra-paragraph line break (a bare ``\\n`` in a text node does not
    render as one)."""
    return {"type": "hardBreak"}


def _inline(node: str | dict) -> dict:
    """Accept a bare string as an unmarked text node in inline positions."""
    if isinstance(node, str):
        return text(node)
    return node


def paragraph(*inline: str | dict) -> dict:
    """A paragraph; entries are strings (plain text) or text/hardBreak
    nodes from the ``text``/``bold``/... helpers."""
    return {"type": "paragraph", "content": [_inline(n) for n in inline]}


def heading(level: int, *inline: str | dict) -> dict:
    """A heading (level 1-6)."""
    if not 1 <= level <= 6:
        raise ValueError(f"heading level must be 1-6, got {level}")
    return {"type": "heading", "attrs": {"level": level}, "content": [_inline(n) for n in inline]}


def _list_item(item: str | dict) -> dict:
    """Wrap a list entry: a string or inline run (text/hardBreak) becomes a
    paragraph inside a listItem; a full block node (e.g. paragraph(...))
    is wrapped directly."""
    if isinstance(item, str):
        return {"type": "listItem", "content": [paragraph(item)]}
    kind = item.get("type", "")
    if kind == "paragraph" or kind.startswith("List") or kind == "codeBlock":
        return {"type": "listItem", "content": [item]}
    # inline run: text node(s) / hardBreak → wrap in a paragraph
    return {"type": "listItem", "content": [paragraph(item)]}


def bullet_list(*items: str | dict) -> dict:
    """A bullet list; each entry is a string, an inline run, or a paragraph."""
    return {"type": "bulletList", "content": [_list_item(i) for i in items]}


def ordered_list(*items: str | dict) -> dict:
    """An ordered list; each entry is a string, an inline run, or a paragraph."""
    return {"type": "orderedList", "content": [_list_item(i) for i in items]}


def code_block(body: str, language: str | None = None) -> dict:
    """A code block. Omitting ``language`` is deliberate: Jira 400s on
    ``attrs: {"language": None}`` (live-verified, notes/adf_research.md)."""
    node: dict[str, Any] = {"type": "codeBlock", "content": [{"type": "text", "text": body}]}
    if language is not None:
        node["attrs"] = {"language": language}
    return node


def doc(*blocks: dict) -> dict:
    """Assemble block nodes (paragraph/heading/lists/code_block output)
    into a full ADF document."""
    return {"type": "doc", "version": 1, "content": list(blocks)}
