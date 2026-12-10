# TMP type-probe verdicts (GH #83, live 2026-12-10, team-managed VM project)

Probes: `tools/tmp_type_probe.py` (12 types: 9 mapped + 3 candidates) and
`scripts/probe_tmp_cascading.py` (+ a variants follow-up). REST/GraphQL
writes on probe-named fields only, each deleted in a finally cleanup; no
automation rules, nothing billed.

## Probe-tool fixes found while running (worth keeping)

1. `graphql()` posted `content=json.dumps(...)` without a content-type
   header; newer httpx doesn't default it and the gateway 415s. Fixed to
   `json=` (the tool could not have run as-is since the last httpx bump).
2. The create mutation REQUIRES options for option-bearing types:
   `select` / `multicheckboxes` / `cascadingselect` fail with "must
   include atleast one option" when probed with `options: []`. The tool
   now seeds one option for those types (July's "9 of 18" table was
   confirmed again under that fix — the mapped 9 all pass).

## Verdicts

| Type | TMP create | Notes |
|---|---|---|
| textfield, textarea, labels, url, float, datepicker, datetime | ACCEPTED | mapped 9 re-confirmed (select/multicheckboxes with seeded option) |
| **cascadingselect** | ACCEPTED (parent option at create) | type recognized; see child-linkage below |
| project (ProjectPickerField) | REJECTED | "Invalid field type specified" — classic TMP-B failure; plan-time rejection stays |
| gh-sprint (plugin via `plugin_field_type`) | REJECTED | same; escape hatch stays company-managed only |

## CascadingSelectField: creatable, but children are NOT expressible

1. create with `[parent]` -> accepted, optionId assigned (e.g. 10341).
2. edit_field (full-replacement options) with `[parent(optionId),
   child(optionId=parent)]` -> **"Unknown Server error"** — twice, with
   and without `externalUuid` on the child entry.
3. Same edit with the child FLAT (optionId: null) -> accepted, but the
   child is an independent option, NOT linked to the parent.

So the TMP surface can create cascading fields with parent options only;
child linkage server-errors. Consequence: **CascadingSelectField stays
OUT of `TMP_FIELD_TYPE_KEYS`** — the plan-time rejection remains
correct, because admitting it would let TMP schemas manage cascading
fields as flat option lists (children unlinkable, `{"value", "child"}`
payloads unvalidatable). Full TMP cascading support is blocked on
Atlassian's internal API growing child linkage, not on stint work.

## Map state after this run (unchanged in code)

`TMP_FIELD_TYPE_KEYS`: textfield, textarea, select, multicheckboxes,
labels, url, float, datepicker, datetime (9). Candidates re-verified
rejected: cascadingselect (create-only), project, gh-sprint.
