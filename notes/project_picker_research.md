# Project Picker field research (GH #78, live-verified 2026-12-10)

Probe: `scripts/probe_project_picker.py` (verify tenant; REST create/write/
read/trash only — no automation rules, nothing billed).

## Verdicts

1. **Create**: `POST /rest/api/3/field` accepts
   `type: com.atlassian.jira.plugin.system.customfieldtypes:project` with
   `searcherKey: ...customfieldtypes:projectsearcher` — the searcher key is
   valid on Cloud (matches Atlassian's "Essential parameters" table).
2. **Write shape**: `{"key": "<PROJECT KEY>"}` is accepted.
   `{"value": "<KEY>"}` and a bare `"KEY"` string both 400 with
   `customfield_x: Specify a valid 'id' or 'key' for <field name>` — the
   same message for both, so Jira wants an object with `id` or `key`.
3. **Read shape**: the full project object
   (`{"self": ..., "id": "10100", "key": "SEC", "name": ..., "projectTypeKey":
   ..., "simplified": ..., "avatarUrls": {...}}`). The model attribute
   stores the project key; hydrate extracts `key` (falling back to `value`).
4. **Cleanup**: field trashed; original (unset) restored via null PUT.

## Implementation consequences (0.32.0)

- `ProjectPickerField(_FieldType)`: `jira_type_id = ...:project`,
  `searcher_key = ...:projectsearcher`; no `options` (validated against
  Jira-side projects like the version/group pickers).
- Payload emit: `{"key": str(value)}`. DC v2 shape unverified — no live DC
  tenant (same caveat as #4); the DC dialect is behind the live-DC smoke
  gate anyway.
- Hydrate: dict -> `key`. Annotation on IssueType attrs: plain `str`.
- TMP: NOT probed this round — no disposable team-managed project recorded
  in `.stint/`; the class is deliberately absent from
  `TMP_FIELD_TYPE_KEYS`, so TMP schemas reject it at plan time until the
  probe answers (tracked in GH #83 together with cascadingselect).
- ControlFieldGuard restore forms: not extended (the guard matrix probe
  runs ENABLED rules = billed runs; out of scope here).
