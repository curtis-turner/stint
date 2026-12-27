import pytest

from stint.query.adf import (
    bold,
    bullet_list,
    code,
    code_block,
    doc,
    hard_break,
    heading,
    italic,
    link,
    ordered_list,
    paragraph,
    parse_text,
    strike,
    wrap_text,
)
from stint.query.hydrate import hydrate
from stint.schema.issuetype import IssueType
from stint.state.file import StateFile


# Minimal issue type for testing
class SimpleIssue(IssueType):
    __alias__ = "simple"
    summary: str
    description: str | None = None


# Helper to build a minimal state file


def make_state() -> StateFile:
    return StateFile(env="test", jira_url="http://example.com", custom_fields={}, issuetypes={}, projects={})


def test_wrap_and_parse_roundtrip():
    text = "Line one\n\nLine two"
    adf = wrap_text(text)
    # ADF should contain two paragraphs
    assert adf["type"] == "doc"
    assert len(adf["content"]) == 2
    # Parsing should recover original text
    recovered = parse_text(adf)
    assert recovered == text


def test_parse_text_unknown_node():
    adf = {
        "type": "doc",
        "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": "Hello"}]},
            {"type": "unknown", "content": [{"type": "text", "text": "Ignored"}]},
        ],
    }
    assert parse_text(adf) == "Hello"


def test_wrap_newline_becomes_hardbreak():
    """A single \\n is a hardBreak node inside one paragraph — ADF text
    nodes don't render embedded newlines (live-verified, GH #82)."""
    adf = wrap_text("line one\nline two")
    assert len(adf["content"]) == 1
    content = adf["content"][0]["content"]
    assert content == [
        {"type": "text", "text": "line one"},
        {"type": "hardBreak"},
        {"type": "text", "text": "line two"},
    ]
    assert parse_text(adf) == "line one\nline two"


def test_wrap_mixed_breaks_roundtrip():
    text = "a\nb\n\nc"
    assert parse_text(wrap_text(text)) == text


def test_builder_shapes():
    """Node shapes match what the live tenant accepted verbatim
    (notes/adf_research.md)."""
    assert heading(2, "Head") == {
        "type": "heading",
        "attrs": {"level": 2},
        "content": [{"type": "text", "text": "Head"}],
    }
    assert bullet_list("one", "two") == {
        "type": "bulletList",
        "content": [
            {"type": "listItem", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "one"}]}]},
            {"type": "listItem", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "two"}]}]},
        ],
    }
    assert ordered_list("first") == {
        "type": "orderedList",
        "content": [
            {"type": "listItem", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "first"}]}]},
        ],
    }
    assert code_block("print(1)") == {"type": "codeBlock", "content": [{"type": "text", "text": "print(1)"}]}
    assert code_block("print(1)", "python") == {
        "type": "codeBlock",
        "attrs": {"language": "python"},
        "content": [{"type": "text", "text": "print(1)"}],
    }
    assert paragraph("plain ", hard_break(), "end") == {
        "type": "paragraph",
        "content": [
            {"type": "text", "text": "plain "},
            {"type": "hardBreak"},
            {"type": "text", "text": "end"},
        ],
    }
    built = doc(heading(1, "Title"), bullet_list(paragraph("item")))
    assert built["type"] == "doc"
    assert built["version"] == 1
    assert len(built["content"]) == 2


def test_builder_marks():
    from stint.query.adf import bold, text

    assert bold("x") == {"type": "text", "text": "x", "marks": [{"type": "bold"}]}
    assert italic("x") == {"type": "text", "text": "x", "marks": [{"type": "italic"}]}
    assert code("x") == {"type": "text", "text": "x", "marks": [{"type": "code"}]}
    assert strike("x") == {"type": "text", "text": "x", "marks": [{"type": "strike"}]}
    assert link("docs", "https://a.b") == {
        "type": "text",
        "text": "docs",
        "marks": [{"type": "link", "attrs": {"href": "https://a.b"}}],
    }
    assert text("x", ["bold", "italic"]) == {
        "type": "text",
        "text": "x",
        "marks": [{"type": "bold"}, {"type": "italic"}],
    }
    # inline composition
    p = paragraph("plain ", bold("bold"), link("link", "https://a.b"))
    assert p["content"][1]["marks"] == [{"type": "bold"}]
    assert p["content"][2]["marks"][0]["type"] == "link"


def test_builder_heading_level_range():
    with pytest.raises(ValueError, match="heading level must be 1-6"):
        heading(0, "x")
    with pytest.raises(ValueError, match="heading level must be 1-6"):
        heading(7, "x")


# ── Read fidelity (GH #81) ───────────────────────────────────────────


def test_parse_rich_document():
    """Headings, lists (incl. nested), code blocks, quotes, tables flatten
    to recognizable text."""
    rich = doc(
        heading(2, "Repro"),
        bullet_list("step one", paragraph("step two", hard_break(), "continuation")),
        ordered_list("first", paragraph("second ", bold("bold"))),
        code_block("print('hi')\nprint('bye')"),
    )
    text = parse_text(rich)
    assert text == (
        "## Repro\n\n- step one\n- step two\n  continuation\n\n1. first\n2. second bold\n\nprint('hi')\nprint('bye')"
    )


def test_parse_table_and_quote():
    rich = doc(
        {
            "type": "table",
            "content": [
                {
                    "type": "tableRow",
                    "content": [
                        {"type": "tableHeader", "content": [paragraph("Name")]},
                        {"type": "tableHeader", "content": [paragraph("Value")]},
                    ],
                },
                {
                    "type": "tableRow",
                    "content": [
                        {"type": "tableCell", "content": [paragraph("a")]},
                        {"type": "tableCell", "content": [paragraph("b")]},
                    ],
                },
            ],
        },
        {"type": "blockquote", "content": [paragraph("quoted")]},
    )
    text = parse_text(rich)
    assert "Name | Value" in text
    assert "a | b" in text
    assert "> quoted" in text


def test_parse_marks_and_special_nodes():
    from stint.query.adf import bold

    rich = doc(
        paragraph(
            link("docs", "https://a.b"),
            " end",
            {"type": "mention", "attrs": {"text": "@Carol"}},
            {"type": "status", "attrs": {"text": "DONE"}},
            {"type": "emoji", "attrs": {"text": ":grinning:"}},
            {"type": "inlineCard", "attrs": {"url": "https://x.y"}},
            bold("b"),
            italic("i"),
            code("c"),
            strike("s"),
        ),
    )
    parts = parse_text(rich).split("\n")
    assert len(parts) == 1
    flat = parts[0]
    assert "docs (https://a.b)" in flat
    assert "@Carol" in flat
    assert "DONE" in flat
    assert ":grinning:" in flat
    assert "https://x.y" in flat
    assert flat.endswith("bics")


def test_parse_plain_roundtrip_unchanged():
    """The #82 wrap/parse round-trip guarantee holds with the rich parser."""
    text = "a\nb\n\nc"
    assert parse_text(wrap_text(text)) == text


def test_hydrate_textarea_and_description_share_one_parser():
    """hydrate() must not carry its own ADF parser: system text fields and
    TextAreaField both go through stint.query.adf.parse_text (GH #81)."""

    from stint.query import hydrate as hydrate_mod

    assert not hasattr(hydrate_mod, "_parse_adf_to_text")
    rich = doc(heading(2, "Env"), bullet_list("linux", "mac"))
    issue = {
        "key": "TEST-1",
        "fields": {"summary": "x", "description": rich, "environment": rich},
    }
    instance = hydrate(SimpleIssue, issue, make_state())
    # same doc object parsed twice -> identical text, via the shared parser
    expected = parse_text(rich)
    assert instance.description == expected
    # SimpleIssue has no environment attr; check the system-field path with
    # the ADF example schema instead
    import examples.adf.schema as adf_schema

    issue2 = {"key": "TEST-1", "fields": {"summary": "x", "environment": rich}}
    foo = hydrate(adf_schema.Foo, issue2, make_state())
    assert foo.environment == expected


def test_hydrate_description_from_adf():
    adf_doc = {
        "type": "doc",
        "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": "Hello"}]},
            {"type": "paragraph", "content": [{"type": "text", "text": "World"}]},
        ],
    }
    issue_payload = {
        "key": "TEST-1",
        "fields": {
            "summary": "Test summary",
            "description": adf_doc,
        },
    }
    state = make_state()
    instance = hydrate(SimpleIssue, issue_payload, state)
    assert instance.key == "TEST-1"
    assert instance.summary == "Test summary"
    assert instance.description == "Hello\n\nWorld"
