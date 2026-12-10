# Cascading select research (GH #21)

Live probe: `scripts/probe_cascading_select.py` against cumulusec
(Jira Cloud, 2026-12-10), scratch field created + deleted inside the
probe, no automation rules involved (zero billed steps).

## Searcher key

- `...customfieldtypes:cascadingsearcher` → 400 `searcher: Unknown
  searcher chosen`.
- `...customfieldtypes:cascadingselectsearcher` → accepted. That is the
  correct searcher for cascading select on Cloud (pinned by trying the
  candidates; the docs' searcher table does not list it).

## Option shapes (POST /rest/api/3/field/{id}/context/{ctx}/option)

- Parent option: flat, same as select — `{"options": [{"value": P}]}`.
- Child option: `{"options": [{"value": C, "optionId": "<parent option
  id>"}]}`. The v3 shape is flat-with-optionId (the v2/DC API uses a
  nested `child` object for create — not applicable here).
- Echo: the option list is FLAT; children are the entries carrying
  `optionId` = parent option id. Parents first, then cascading options.

## Semantics pinned live

- Duplicate parent value in the same context → 400 (same-context
  uniqueness holds at the parent level).
- Duplicate child VALUE under a DIFFERENT parent → ALLOWED, separate
  option ids (child names are unique per parent only). State therefore
  keys child ids as parent → (child value → id).
- Delete parent with cascading options → 400 (`... has cascading
  options ...`); children must be deleted first, then the parent (204).

## Issue value shapes (verified write → read → restore on SEC-31)

- Pair: PUT `{"value": P, "child": {"value": C}}` → GET mirrors
  `{"value", "id", "child": {"value", "id", "self"}}`.
- Parent-only: PUT `{"value": P}` → GET returns the parent dict with NO
  `child` key.
- Both writes 400 when the field is not on the issue's edit screen or
  the option is not in the field's context (standard Jira rules).

## Design consequence (annotation form)

The first candidate annotation — a flat `Literal` of pair tuples — was
rejected: `Literal[("a","b")]` is invalid under ty AND mypy (tuple
values are not Literal-legal), so every user schema would fail type
checking. Also `Literal[("a","b")]` with a SINGLE tuple argument gets
flattened by typing to `Literal["a","b"]` (pair lost), breaking one-pair
trees. Final form: a union of per-parent
`tuple[Literal[<parent>], Literal[<children>] | None]` members —
pairing enforced structurally by Pydantic, ty/mypy-valid, and stint
cross-checks coverage against `child_options` at class-definition time.
