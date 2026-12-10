# ADF research (GH #82, live-verified 2026-12-10)

Probe: `scripts/probe_adf_roundtrip.py` (verify tenant, REST reads/writes on
the scratch issue, original restored; no automation rules, nothing billed).
Script: `scripts/probe_adf_system_fields.py` pinned the system-field shapes
(see GH #77).

## Verdicts

1. **hardBreak**: a paragraph containing `text / {"type": "hardBreak"} / text`
   is accepted and reads back **verbatim** (single paragraph, hardBreak
   node preserved). Jira does NOT split it into two paragraphs. So a bare
   `\n` in `wrap_plain_text` must become a hardBreak node — the current
   code emits one text node containing `\n`, which renders wrong.

2. **heading / bulletList / orderedList**: accepted verbatim with the
   standard shapes:
   - `{"type": "heading", "attrs": {"level": 2}, "content": [text nodes]}`
   - `{"type": "bulletList", "content": [{"type": "listItem",
     "content": [paragraph]}]}` (listItem always wraps a paragraph)
   - `orderedList` accepted with or without `attrs: {"order": 1}`;
     builder omits attrs (Jira fills the order).

3. **codeBlock**: `attrs: {"language": None}` is rejected with
   `400 {"errorMessages": ["INVALID_INPUT"]}` (no field detail). Omitting
   `attrs` entirely is accepted. The first combined-doc 400 in the probe
   was this one — bisected node-by-node; heading/lists are innocent.
   The builder emits attrs only when a language string is given.

4. Round-trip of everything above read back JSON-identical (modulo
   `attrs` the builder omitted).

## Implementation consequences (0.30.0)

- `wrap_plain_text` splits a paragraph chunk on `\n` and joins the pieces
  with hardBreak nodes (dropping empty edge pieces; `\n\n` still splits
  paragraphs).
- `parse_text` maps hardBreak → `\n` so wrap/parse round-trips. Broader
  read fidelity (headings, lists, marks, tables) stays with GH #81.
- Builder helpers in `stint.query.adf`: `doc`, `paragraph`, `heading`,
  `bullet_list`, `ordered_list`, `code_block`, `hard_break`, `text`,
  `bold`, `italic`, `code`, `strike`, `link`. Exported as the `adf`
  module from `stint` (`stint.adf.doc(...)`).
- System text fields (description/environment) and TextAreaField accept
  a raw ADF dict passthrough on Cloud writes (str still wraps).

## Read fidelity (GH #81, 0.31.0)

Same tenant; verdicts derive from the same probe runs plus unit tests:

- The structured nodes above are the read path's coverage list:
  headings render `#`-prefixed, bullet/ordered lists with `-`/`N.`
  markers and 2-space nesting indents, code blocks as raw content,
  blockquote lines `>`-prefixed, table rows joined with ` | `,
  mention/status/emoji/inlineCard render their text/url attrs.
- Link marks render `text (href)`; bold/italic/code/strike render inner
  text (mark styling is intentionally not reconstructed).
- `hydrate()` no longer carries its own parser: both the system-field
  path (description/environment) and TextAreaField custom fields call
  `stint.query.adf.parse_text` (the #82-era duplicate is gone).
- Raw escape hatch: `session.get_raw(key)` (sync + async) returns the
  untouched issue JSON, so the original ADF document stays reachable.
