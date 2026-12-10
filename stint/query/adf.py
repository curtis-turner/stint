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

    Fidelity vs the stored document: paragraphs are separated by two
    newlines and ``hardBreak`` becomes ``\\n`` (so documents written with
    ``wrap_plain_text`` round-trip); headings render with ``#`` prefixes,
    list items with ``-``/``1.`` markers (nested lists indented), code
    blocks as their raw content, block quotes with ``> ``, table rows
    joined with `` | ``, and mention/status/emoji/inlineCard nodes render
    their text/url. Link marks append the href in parentheses; other
    marks (bold, italic, code, strike) render their inner text. Genuinely
    unknown nodes are ignored.
    """
    if not isinstance(adf, dict) or adf.get("type") != "doc":
        return ""
    blocks: list[str] = []
    for node in adf.get("content", []):
        _render_block(node, blocks, depth=0)
    return "\n\n".join(b for b in blocks if b)


def _inline(content: Any) -> str:
    """Flatten a node's inline content (text leaves, hardBreaks, mention/
    status/emoji/inlineCard, marks) to a string."""
    if not content:
        return ""
    parts: list[str] = []
    for leaf in content:
        if not isinstance(leaf, dict):
            parts.append(str(leaf))
            continue
        kind = leaf.get("type")
        if kind == "text":
            body = leaf.get("text", "")
            marks = leaf.get("marks", [])
            link_mark = next((m for m in marks if isinstance(m, dict) and m.get("type") == "link"), None)
            if link_mark is not None:
                href = (link_mark.get("attrs") or {}).get("href", "")
                parts.append(f"{body} ({href})" if href else body)
            else:
                parts.append(body)
        elif kind == "hardBreak":
            parts.append("\n")
        elif kind in ("mention", "status"):
            attrs = leaf.get("attrs") or {}
            parts.append(str(attrs.get("text", "")))
        elif kind == "emoji":
            attrs = leaf.get("attrs") or {}
            parts.append(str(attrs.get("text") or attrs.get("shortName") or ""))
        elif kind == "inlineCard":
            attrs = leaf.get("attrs") or {}
            parts.append(str(attrs.get("url", "")))
        # unknown inline node: ignored
    return "".join(parts)


def _render_block(node: dict, blocks: list[str], depth: int) -> None:
    """Render one block node into ``blocks`` (each entry a multi-line string)."""
    kind = node.get("type")
    if kind == "paragraph":
        blocks.append(_inline(node.get("content")))
    elif kind == "heading":
        level = (node.get("attrs") or {}).get("level", 1)
        blocks.append(f"{'#' * level} {_inline(node.get('content'))}")
    elif kind in ("bulletList", "orderedList"):
        lines: list[str] = []
        _render_list(node, lines, depth=depth, ordered=kind == "orderedList")
        blocks.append("\n".join(lines))
    elif kind == "codeBlock":
        blocks.append("\n".join(leaf.get("text", "") for leaf in node.get("content", []) if leaf.get("type") == "text"))
    elif kind == "blockquote":
        inner: list[str] = []
        for sub in node.get("content", []):
            _render_block(sub, inner, depth=depth)
        blocks.append("\n".join(f"> {line}" for line in "\n\n".join(inner).split("\n")))
    elif kind == "table":
        rows: list[str] = []
        for row in node.get("content", []):
            cells: list[str] = []
            for cell in row.get("content", []):
                # cell content holds block nodes (paragraphs), not inline leaves
                cell_blocks: list[str] = []
                for sub in cell.get("content", []):
                    _render_block(sub, cell_blocks, depth=depth)
                cells.append(" ".join(" ".join(b.split("\n")) for b in cell_blocks if b))
            rows.append(" | ".join(cells))
        blocks.append("\n".join(rows))
    elif kind in ("panel", "expand"):
        for sub in node.get("content", []):
            _render_block(sub, blocks, depth=depth)
    # unknown block node: ignored


def _render_list(node: dict, lines: list[str], *, depth: int, ordered: bool) -> None:
    """Flatten bulletList/orderedList entries, recursing into nested lists."""
    number = 0
    for item in node.get("content", []):
        if item.get("type") != "listItem":
            continue
        number += 1
        marker = f"{number}." if ordered else "-"
        item_lines: list[str] = []
        for sub in item.get("content", []):
            sub_kind = sub.get("type")
            if sub_kind in ("bulletList", "orderedList"):
                _render_list(sub, item_lines, depth=depth + 1, ordered=sub_kind == "orderedList")
            else:
                _render_block(sub, item_lines, depth=depth)
        indent = "  " * depth
        if item_lines:
            joined = "\n".join(item_lines)
            first, *rest = joined.split("\n")
            lines.append(f"{indent}{marker} {first}")
            lines.extend(f"{indent}  {line}" for line in rest)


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


def _as_inline_node(node: str | dict) -> dict:
    """Accept a bare string as an unmarked text node in inline positions."""
    if isinstance(node, str):
        return text(node)
    return node


def paragraph(*inline: str | dict) -> dict:
    """A paragraph; entries are strings (plain text) or text/hardBreak
    nodes from the ``text``/``bold``/... helpers."""
    return {"type": "paragraph", "content": [_as_inline_node(n) for n in inline]}


def heading(level: int, *inline: str | dict) -> dict:
    """A heading (level 1-6)."""
    if not 1 <= level <= 6:
        raise ValueError(f"heading level must be 1-6, got {level}")
    return {"type": "heading", "attrs": {"level": level}, "content": [_as_inline_node(n) for n in inline]}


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
