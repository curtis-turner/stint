# System list-field research (GH #79, live-verified 2026-12-10)

Probes: `scripts/probe_system_list_fields.py` (+ one inline follow-up for
the fixVersions-by-name variant) on the verify tenant. REST reads/writes
on the scratch issue; originals restored; the version created for the
probe was deleted. No automation rules, nothing billed.

## Verdicts

1. **components**: `[{"name": "<component name>"}]` accepted; stored
   object echoes `self`/`id`/`name`.
2. **fixVersions**: BOTH `[{"id": "<version id>"}]` and `[{"name":
   "<version name>"}]` accepted (stored object echoes the version). A
   bare list of strings 400s (`fixVersions: expected Object`) — stint
   emits `{"name"}`.
3. **labels**: bare list of strings, no wrapping needed.
4. `versions` / `affectsVersions` share the version-object shape
   (same field family; emitted identically to fixVersions).

## Implementation consequences (0.34.0)

- Naming convention (user decision): **Python attrs are snake_case;
  Jira gets camelCase.** `jira_system_field_id` strips spaces AND
  underscores, so `fix_versions`, `fixversions`, and `fixVersions` all
  normalize to the same reference-space id ("fixversions");
  `jira_system_field_wire_id` restores Jira's camelCase ids at the wire
  boundary (`fixversions` -> `fixVersions`, `affectsversions` ->
  `affectsVersions`). camelCase Jira ids in stint's scope:
  fixVersions, affectsVersions (all other relevant system ids are
  lowercase single words).
- `_LIST_OF_NAME_SYSTEM_FIELDS` (components, fixversions, versions,
  affectsversions): payload wraps names into `{"name": ...}` objects
  (single values wrapped defensively), hydrate flattens object lists
  down to names, `field_keys_for_model` requests the wire ids, and
  `check()` compares attrs against createmeta ids case-folded in the
  reference space (createmeta answers "fixVersions").
- Single-word attrs (summary, description, ...) keep the identical
  behavior they had; `jira_system_field_id` now also stripping
  underscores only changes the spelling accepted, not existing ids.
