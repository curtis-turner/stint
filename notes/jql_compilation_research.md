# JQL compilation research (tier-2 fix, live 2026-12-11)

Probe: `scripts/probe_jql_names.py` against `POST /rest/api/3/jql/parse`
(validation in the caller's context; no search executed, nothing billed).
Phase 2 created a real cascading-select and textfield custom field to
type-match the probe, then deleted both (shape probe, LIFO cleanup).

## Field-name verdicts

The snake_case Python attrs are invalid JQL verbatim ("Field
'fix_versions' does not exist"). The accepted JQL names:

| attr | JQL | live evidence |
|---|---|---|
| `fix_versions` | `fixVersion` | field recognized (error only on dummy value) |
| `components` | `component` | recognized |
| `versions`, `affects_versions` | `affectedVersion` | recognized |
| `duedate` | `due` | `due`, `dueDate`, AND `duedate` all parse (alias kept) |
| `status_category` | `statusCategory` | valid as-is |
| `time_tracking` | — | `timetracking` invalid ("Field ... does not exist"); compiler raises |
| summary, status, priority, labels, created, updated, reporter, assignee, creator, parent, security | as-is | field recognized (failures were dummy values only) |

## Operator matrix (by field TYPE, not name)

- **Text** (summary / description / environment; Text, TextArea,
  ReadOnly custom fields): `~`, `!~`, `IS`, `IS NOT` only.
  `summary = "x"` → "The operator '=' is not supported by the 'summary'
  field" (live). `summary in (...)` → "operator 'in' not supported".
  `summary ~ "x"` / `!~` / `is EMPTY` all VALID.
- **Cascading select**: only `IN`/`NOT IN` with `cascadeOption(parent[,
  child|none])` per the JQL function reference; `=`, IS, comparisons
  rejected. `cf[10001] in cascadeOption(...)` with a nonexistent cf id
  answered "The field 'cf[10001]' is not supported by the function
  'cascadeOption'" — i.e. the parse type-matches real fields, which is
  why the probe created real ones.
- **Number/date**: `=`, `!=`, `<`-family, IS, IN, NOT IN; `~` rejected.
- **Picker/select/checkbox/radio**: `=`, `!=`, IS, IN, NOT IN; `~` rejected.

## Probe-tool lessons

1. A made-up cf id proves nothing for operator checks: `cf[10001] =
   "parent"` parses VALID on this tenant despite the field not existing.
   Only `cascadeOption` type-matches (and failed with "not supported by
   the function" for the non-cascading id). Real fields of the target
   type are required — hence phase 2.
2. Freshly created fields are NOT parse-visible for at least ~12s
   ("Field 'cf[N]' does not exist or you do not have permission to view
   it"); the probe retries with a delay. Even after retries the fields
   stayed invisible until deletion — parse's existence validation lags
   field creation by more than the probe window, so custom-field
   operator verdicts lean on the docs' operator matrix plus the
   system-field live results.
3. Classic field create with an explicit
   `cascadingsearcher` searcherKey 400s "Unknown searcher chosen";
   omitting `searcherKey` works (Jira attaches the default).

## Compiler consequence (implemented in stint/query/expr.py)

- `Column.resolve_jql_field` maps system attrs through
  `fields.jira_system_field_jql_name` (raises for `time_tracking`).
- `_Cmp`/`_In`/`_NotIn` classify the column's field type and rewrite:
  text `=`/`!=` → `~`/`!~` (and `in`/`not in` → OR/AND of contains);
  cascading → `in`/`not in cascadeOption(...)` (`is`/`is not` →
  `cascadeOption(none)` forms; other ops raise).
