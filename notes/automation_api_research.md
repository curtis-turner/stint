# Jira Automation — Rule management REST API research

Date: 2026-11-25. Sources: the official Automation REST API reference and
its OpenAPI spec, plus Atlassian KB articles that carry full import-ready
rule JSON (real exported payloads — the most authoritative public source
for component shapes, which the OpenAPI spec types only generically).

Primary source URLs (cited as [intro], [rules], [changelog], [kb-log],
[kb-comment], [kb-sync], [smartvals]):

- [intro] https://developer.atlassian.com/cloud/automation/rest/intro/
- [rules] https://developer.atlassian.com/cloud/automation/rest/api-group-rule-management/
- [changelog] https://developer.atlassian.com/cloud/automation/api/changelog/
- OpenAPI spec: https://dac-static.atlassian.com/cloud/automation/swagger.v3.json?_v=1.0.23
- [kb-log] https://support.atlassian.com/automation/kb/track-every-change-made-to-a-custom-field-on-an-issue-in-one-location/
- [kb-comment] https://support.atlassian.com/automation/kb/automation-to-search-some-phrases-in-the-comments-body/
- [kb-sync] https://scriptrunnerhq.com/inspiration/blog/how-to-sync-groups-with-the-team-field (full export with `jira.user.condition`)
- [smartvals] https://support.atlassian.com/cloud-automation/docs/jira-smart-values-issues/

## 0. Service facts

- GA 29 August 2025 (experimental 16 June 2025); `DELETE rule` added 3
  March 2026. From **8 December 2026** request paths must match the
  documented paths exactly or the API answers 403 ([changelog]).
- Base URL: `https://api.atlassian.com/automation/public/jira/{cloudId}/rest/v1/`.
  This is a different host from the tenant; stint resolves the cloudId
  once via `GET /_edge/tenant_info` (same host as the tenant, path-only —
  the call the TMP dialect already makes) and keeps it in the state file.
- **Auth: API token or browser session only.** Forge and OAuth-2.0 apps
  cannot access any rule-management endpoint ([rules]). stint's
  `APITokenAuth` (HTTP basic email:token) works — the same credential
  works across `api.atlassian.com`.
- Authorization level for managing rules is not documented; community
  reports say Jira admin. stint probes with the cheapest read
  (`GET rule/summary?limit=1`) and treats 403 as "cannot manage rules"
  before writing anything.
- Pagination: cursor-based. `links.next` carries the next page's *query
  string* (`?cursor=...&limit=...`) — the absolute-link form was
  deprecated 1 August 2025 ([rules]).
- Error body: `{"errors": [{id, status, code, title, field}]}`.

## 1. Endpoints (paths verbatim — see the 8 Dec 2026 note)

| Operation | Path (under the base URL) | Notes |
|---|---|---|
| List summaries | `GET rule/summary` | `cursor`, `limit` query params |
| Search summaries | `POST rule/summary` | body filters: `trigger`, `state`, `scope` (single ARI), `author`, `limit`, `cursor` |
| Read a rule | `GET rule/{ruleUuid}` | `?redactSensitiveFields=` optional |
| Create a rule | `POST rule` | body `{"rule": <payload>}` (+optional `connections`); 201 `{ruleUuid}`; a caller-supplied uuid must be V7 |
| Update a rule | `PUT rule/{ruleUuid}` | same body shape as the GET response; component ids required only for pre-existing components (new created / removed deleted) |
| Enable/disable | `PUT rule/{ruleUuid}/state` | body `{"value": "ENABLED"\|"DISABLED"}` |
| Change scope | `PUT rule/{ruleUuid}/rule-scope` | body `{"ruleScopeARIs": ["ari:cloud:jira:<cloudId>:project/<id>", ...]}` — multi-project scope is one rule, not copies |
| Delete | `DELETE rule/{ruleUuid}` | **disabled rules only**; 200 on success |

The rule payload (`CreateRulePayload` / `RuleConfigResponse.rule`):
`actor {actor, type: "ACCOUNT_ID"}`, `authorAccountId`,
`canOtherRuleTrigger`, `collaborators`, `components[]`, `description`,
`labels[]`, `name`, `notifyOnError` ("FIRSTERROR"), `ruleScopeARIs[]`,
`state`, `trigger`, `uuid`, `writeAccessType` ("OWNER_ONLY" |
"UNRESTRICTED"). Export/import JSON files wrap rules as
`{"cloud": true, "rules": [...]}` and spell the scope
`ruleScope: {resources: [...]}` — the REST payload uses `ruleScopeARIs`.
`projects: []` and `ruleHome`/`billingType`/`tags` are server-side
export noise, not create-payload fields.

## 2. Component shapes (verified live on 2026-11-25 + Atlassian KB exports)

Components: `{id?, component: TRIGGER|CONDITION|CONDITION_BLOCK|ACTION,
parentId, conditionParentId, schemaVersion, type, value, children[],
conditions[], connectionId}`. `value` may be an object or a JSON string
(both accepted; the echo returns objects). Live-verified on
cumulusec.atlassian.net (build 1001.0.0-SNAPSHOT): trigger, log, comment,
edit, user-condition components all create, echo verbatim, update via PUT,
and delete.

- **Field value changed** trigger ([kb-log], [kb-sync]; live-verified):
  `type: "jira.issue.field.changed"`, schemaVersion 2,
  `value: {"changeType": "ANY_CHANGE", "fields": [{"value": "<fieldId>",
  "type": "field"}], "actions": ["edit", "transition", "assign"]}`.
  `fields[].type` may be `"fieldName"` (display name) or `"field"` (id);
  `actions` is the operation filter ("For: Edit issue, ..."). stint
  generates ids and `["edit"]` (create stays allowed). **The server
  injects `eventFilters` (= the scope ARIs) into the trigger value on
  create — server-owned, the diff normalizer drops it.**
- **User condition** (live-verified): `type: "jira.user.condition"`,
  **schemaVersion 4**,
  `value: {"conditions": [{"field": "initiator", "check": "<CHECK>",
  "criteria": [{"type": "ID", "value": "<id>"}]}], "operator": "OR"}`.
  Live: `field: "initiator"` ("User who triggered the event"), checks
  `USER_IS_NOT` (users; criteria = accountIds), `NOT_IN_GROUP` (groups;
  group ids), `NOT_IN_ROLE` (roles; role ids) — all echoed verbatim.
  **One check per component**: mixing two checks in one component's
  `conditions` list 500s (empty body); chained components AND implicitly.
  Multiple criteria within one check = OR (any of). schemaVersion 6 with
  criteria typed `ACCOUNT_ID`/`NAME` (older exports) 500s on this build;
  criteria typed `ID` is the accepted form.
- **Edit issue** action ([kb-log], [kb-sync]; live-verified):
  `type: "jira.issue.edit"`, schemaVersion 12,
  `value: {"operations": [...], "advancedFields": "<json string>",
  "sendNotifications": bool}`. `advancedFields` carries the
  `{"fields": {...}}` edit JSON as a string; the changelog-restore smart
  value round-trips verbatim; `sendNotifications: false` is how the KB
  mutes watcher notifications.
- **Comment** action ([kb-comment], [kb-sync]; live-verified):
  `type: "jira.issue.comment"`, schemaVersion 2,
  `value: {"comment": "...", "publicComment": false,
  "commentVisibility": null, "sendNotifications": true,
  "addCommentOnce": false}`.
- **commentVisibility** (probed live 2026-12-04,
  scripts/probe_comment_visibility.py): the minimal
  `{"type": ..., "value": ...}` form is accepted and the echo canonicalizes
  it to `{"type": "ROLE"|"GROUP", "value": <sent value>, "label": null,
  "identifier": null}`. `ROLE` requires the **role id** (name not probed,
  id verified); `GROUP` accepts **both the group name and the group id**
  (stored verbatim either way — stint resolves the group id like its other
  group refs so the runtime gets an id). Anything else on the action stays
  as sent; `publicComment: false` composes with a restricted comment.
- **Blocks** ([kb-sync]): a container `component: "CONDITION"` with
  `type: "jira.condition.container.block"`, `value: null`, children =
  `component: "CONDITION_BLOCK"`, `type: "jira.condition.if.block"`,
  `value: {"conditionMatchType": "ALL"}` — an if/elseif/else chain.
  (stint's guard avoids the block: chained flat conditions suffice.)
- Others seen in exports: `codebarrel.action.log` (smart-value string as
  value; live-verified), `jira.issue.refresh.issue` (re-fetch),
  `jira.create.variable`, `jira.create.mapping-variable`,
  `jira.issue.assign`, `jira.publish.event`. The echo nulls `schemaVersion`
  and omits/nulls `children` — server-owned, dropped by the diff
  normalizer.

## 2b. Create-payload requirements (measured live, 2026-11-25)

The generic `"The request body could not be parsed, please ensure the
values provided are valid."` 400 means **a required field is missing**,
not a wrong value (a wrong value gets a precise message). Required on
this build: `actor`, `authorAccountId`, `canOtherRuleTrigger`,
`collaborators`, `components` (>= 1; "Automation rule must contain at
least one valid condition or action."), `name`, `notifyOnError`, `state`,
`trigger`, `writeAccessType`, `ruleScopeARIs` ("The space scope for this
rule is invalid" when missing), `uuid`. Optional: `description`, `labels`.

Quirks measured live:

- `uuid` must be a client-minted RFC 9562 **UUIDv7** (Python 3.14+
  `uuid.uuid7`; stint hand-rolls it on older interpreters).
- `authorAccountId` = the authenticated account's id (the schema does not
  mark it required; the API refuses its absence with the generic 400).
- `actor` shape in the REST payload is `{"type": "ACCOUNT_ID", "actor":
  "<accountId>"}` — the id under the **`actor`** key. The export file's
  `{"type": "ACCOUNT_ID", "value": "<id>"}` shape reads as a missing
  actor ("Failed to create rule"). The default actor is the
  "Automation for Jira" app account: find it by
  `accountType == "app"` + display name (never the `557058:` id prefix —
  it misses 94% of app accounts and matches real humans).
- `state` is honored on create (ENABLED and DISABLED both) — a rule goes
  live the moment a create with `ENABLED` succeeds.
- **`POST /rule` intermittently answers 400 "Failed to create rule"** for
  identical valid payloads and then accepts a retry. stint retries that
  exact marker (2s/4s backoff, twice) and re-raises anything else.
- `DELETE rule/{uuid}` answers **415 without a Content-Type header** even
  though the request has no body; enabled rules answer 400 "Rule cannot
  be deleted unless it is already disabled."
- The trigger's `eventFilters` are rewritten from `ruleScopeARIs`
  silently on create (201, no warning) — a scope-vs-trigger disagreement
  is impossible after the fact, and a diff comparing the trigger filters
  proves nothing.
- Duplicate rule names are legal (201 for byte-identical names) —
  name-based idempotency is a stint-level convention, not API-enforced.

## 3. Revert smart values (live-measured 2026-11-25)

- On the **Field value changed** trigger the `changelog` smart value is
  **EMPTY** — the change arrives as `fieldChange`:
  `{{fieldChange.from}}` = the raw previous value (select: option id,
  `10165`-style), `{{fieldChange.fromString}}` = display text (S1),
  `{{fieldChange.toString}}` = the new display value. The documented
  changelog iteration (`{{#changelog.<field>}}{{from}}{{/}}`) evaluates
  empty on this trigger (measured in a live comment), so `fieldChange` is
  the only revert source — and it holds only the FIRST changed value:
  **an edit that changes two guarded fields at once restores only the
  first** (the trigger's own limit, documented, not solved).
- `{{fieldChange.from}}` is the RAW previous value exactly as the request
  asks: select restore = option id, labels = the previous set,
  user = the accountId.

## 3b. The edit action's smart-value forms (harvest + probes, 2026-11-25)

The Edit issue action accepts its field writes through two forms, and on
this build (1001.0.0-SNAPSHOT) a smart value only runs in one of them —
measured across seven live rules:

- **`advancedFields` (JSON string) with a smart value → silently dead.**
  `{{fieldChange.from}}` / `{{fieldChange.fromString}}` /
  `{{issue.summary}}` in any position: the rule saves ENABLED, the edit
  does nothing, and other actions in the same rule also stop (a marker
  comment after the edit never fires). Literal `advancedFields`
  (`{"fields": {field: {"value": "S1"}}}`) runs and restores in ~6s
  (changelog entries authored by "Automation for Jira").
- **`operations` with a plain-string smart value → rejected at create**:
  `"Error parsing template: Cannot construct instance of
  com.codebarrel.automation.api.component.SimpleValue ... no
  String-argument constructor ... ('{{fieldChange.fromString}}')"`.
- **`operations` with SimpleValue `{"type": "ID", "value":
  "{{fieldChange.from}}"}` → silently dead** (Jira reads the string as a
  literal option id, matches nothing, and the whole run stops).
- **`operations` with SimpleValue `{"type": "SMART", "value":
  "{{fieldChange.from}}"}` and the FIELD REFERENCED BY ID
  (`{"field": {"type": "ID", "value": "customfield_10320"}}`) → WORKS.**
  Verified live twice-clean (2026-11-25): the select restore landed in
  ~2s, authored by "Automation for Jira" in the issue changelog, with
  later actions in the rule (the comment) still firing.

**The NAME field reference (the form the Automation UI itself writes)
is a trap**: the harvest tenant carries three select fields all named
"Severity" (template leftovers `customfield_10108`/`customfield_10041`/
`customfield_10320`) and two "Root Cause" text fields. NAME-based edits
fail at runtime with `"We encountered multiple fields with the same
name and type: Severity (...); No fields or field values to edit for
work items"` — the rule runs (the comment action fires) but the edit
never lands. A UI-built guard rule on such a tenant cannot work at all;
the UI has no way to write the id form. stint references the field id
everywhere (trigger and operations), so duplicates are irrelevant. The
UI's trigger uses `{"type": "fieldName", ...}` (fires on any of the
same-named fields); stint's `{"type": "field", "value": <id>}` form is
exact.

Methodology note from the harvest: a concurrent human edit on the same
issue produced a false-positive revert (the value returned to the
original while the rule's edit was failing). A revert only counts when
the issue changelog carries the restore **authored by the Automation
actor** (`557058:...`); poll value + comments AND verify the author.

Other deltas between the UI-built rule and stint's generated payload
(stint choices verified live; kept deliberately):

- the UI's user condition is schemaVersion **6** (stint sends 4 — both
  create and echo cleanly with ID criteria; the earlier 500 was criteria
  typed ACCOUNT_ID/NAME, not the version);
- the UI rule is `writeAccessType: "OWNER_ONLY"` and its comment has
  `sendNotifications: true` (stint sends UNRESTRICTED / false).

Condition semantics (pinned 2026-11-26, from the harvest's audit log):
the user condition STOPS the rule before any action — an edit by an
allowed writer produces no comment, no revert, and (in the UI audit
log) a run that ends at the condition. The harvest's early confusion
("the rule didn't trigger") was this working by design: the UI-built
rule excludes the primary account, so trips made with it are correctly
ignored. A silent no-action on an allowed-writer edit is the guard
WORKING; verify through the audit log's run entry, not the issue.

Team-managed scope ARIs: confirmed live (2026-11-26) — the UI's own
rule scoped to a team-managed project carries
`ari:cloud:jira:{cloudId}:project/10001` (the same form stint
generates for any project id), and a stint-created probe rule scoped
to that project executed on a Priority edit within ~5s. The rule
API's trigger accepted the system field in the id form (`"priority"`),
the same shape stint writes.

## 4. stint wiring notes

- `cloudId` resolution: `GET /_edge/tenant_info` → `{"cloudId": ...}`
  (same response the TMP dialect parses). Cached on the dialect instance
  and persisted in the state file root (`cloud_id:`).
- Project ARIs: `ari:cloud:jira:{cloudId}:project/{projectId}` from the
  state file's project ids. Site-scoped exports show
  `ari:cloud:jira::site/<siteId>` (empty cloudId segment); stint only
  generates project scopes.
- Reflect cost: one summary page-loop + one GET per rule. stint only
  reflects rules when the schema declares any (the same laziness that
  keeps `engine.check` proportional to the project).
- Diff normalization drops: `id` (top-level and per-component, replaced
  by positions), `created`, `updated`, `uuid`, `tags` (IS_RULE_UPDATED),
  `ruleHome`, `billingType`, `authorAccountId`, `collaborators`,
  `state` (own op), `ruleScopeARIs` (own op), `projects` (export noise),
  `schemaVersion` (the echo nulls it), `eventFilters` (scope-derived),
  `actor` for guards (compared explicitly against the reflected
  `actor.actor` — the declaration's actor is re-sent by every create/
  update op), and defaults absent `children`/`conditions` to `[]`
  (the echo omits or nulls them where create sends `[]`).

## 5. Live-gate verdict (2026-11-25, scripts/live_gate_021.py)

- **Phase 0 (read)**: PASS — cloudId, permission probe, listing.
- **Phase 1 (round-trip)**: PASS — create DISABLED → GET echo (name,
  trigger type, components) → state flip ENABLED/DISABLED → delete. The
  diff normalizer reports declared == reflected on the real echo.
- **Phase 2 (guard shape)**: PASS — the generated ControlFieldGuard
  payload (trigger + user condition + edit + comment) creates, echoes
  verbatim (user condition: initiator / USER_IS_NOT / criteria type ID),
  and survives a PUT of the same payload with a zero diff after.
- **Phase 3 (live revert)**: **PASS** (after the id-form fix from the
  harvest, see section 3b) — the generated guard, ENABLED with an
  empty allow-list, restored a violating select write in ~2s, the
  changelog entry authored by "Automation for Jira", and the guard's
  comment fired. detect ✓ comment ✓ revert ✓.

## 6. Second tenant round (2026-11-30 / 2026-12-01): guard bugs found wiring
   a multi-field guard, and the shapes that fix them

Everything below was found offline by inspecting the payload stint
generates, then probed live with disabled, immediately-deleted rules (one
`POST rule` per variant) and, where noted, live reverts.

### 6a. `fieldChange` carries only the FIRST changed value — one rule per field

A single rule with one SET per guarded field restores **every** guarded
field to the first change's old value (data corruption; the 0.21 notes'
"an edit that changes two guarded fields restores only the first" was the
optimistic half). The compare-condition if-block (condition on
`{{fieldChange.fieldId}}`) would fix it inside one rule, but its component
shape is undocumented and unprobed — the fix stint ships is one rule per
guarded field (alias `<guard>.<field>`).

### 6b. The restore value shape depends on the field type (probe table)

All on a Jira Cloud company-managed project. `{"type": "SMART"}` value
forms unless noted; `fieldType` present as stint sends it.

| Field (type) | 0.21.0 form | Accepted form |
|---|---|---|
| single-line text custom (`:textfield`) | 400 type mismatch | bare string `"value": "{{...}}"`, keep `fieldType` |
| labels custom (`:labels`) | 400 type mismatch | list `[{"type": "SMART", ...}]` accepted at create — **but live it writes ONE label** (see 6c) |
| Summary (system) | 500 (no `fieldType`) | bare string + `"fieldType": "summary"` |
| Description (system) | 500 (no `fieldType`) | bare string + `"fieldType": "description"` |
| Reporter (system) | 500 (no `fieldType`) | SMART object + `"fieldType": "reporter"`; a bare string fails ("no String-argument constructor ... `SimpleValue`") |

Also rejected for labels: a bare string, a SMART object with or without
`.split(" ")`, a list of bare strings, and the KB export form (field by
NAME). A bare string without `fieldType` gives a 500 for system fields.
The generic error body carries the rejected component pointer under
`errors[].field` (`component:__NEW__ACTION__<id>.customfield_NNNNN`) —
the 200-char message cut hid it, which is why stint's error messages now
extract those pointers.

### 6c. `from` vs `fromString`, and labels (live reverts)

- For **id-backed** fields (select, user) `{{fieldChange.from}}` is the
  raw previous value (option id / accountId) — restore from it.
- For **string-backed** fields (text custom fields, summary,
  description) `from` is EMPTY and the old value is only in
  `{{fieldChange.fromString}}` — restoring from `from` writes an empty
  value and **wipes the field while the rule reports success** (measured
  live: text and labels both ended up `None`).
- For **labels**, `fromString` is the previous set joined by spaces. All
  operation forms are dead ends (cumulusec, 2026-12-01): the SMART object
  and a bare string are rejected at create with the generic type-mismatch
  400, and the create-accepted list-of-SMART
  `[{"type": "SMART", "value": "{{fieldChange.fromString}}"}]` silently
  does nothing at runtime. The split advancedFields form —
  `{"fields": {"<field>": {{fieldChange.fromString.split(" ").asJsonStringArray}}}}`
  — is accepted everywhere and **restored live on the second report's
  tenant (their 2026-12-01 probe) but silently no-ops on cumulusec**
  (comment fires, no changelog entry — the 2026-11-25 harvest's
  "advancedFields with a smart value" finding again).

  **Net: labels restore is build-dependent.** No probed form corrupts the
  field, but on a build where no form runs, the guard detects, comments,
  and does NOT restore labels. Pin a labels guard per tenant with
  `scripts/probe_text_labels_restore.py` (creates a throwaway labels
  field, adds it to the Edit screen, pre-sets a value, violates, and
  verifies the pre-set value returns; the text kind is the verified
  `fromString` round trip).

This section's acceptance evidence is why stint's restore table is
pinned by `scripts/live_gate_022.py` per field type: an accepted payload
and a successful audit-log run can still not restore anything.

### 6d. Automation's Edit action honors the Edit screen

"The Edit work item action only writes fields that are editable on the
issue, as `editmeta` reports" (audit log: "Edited issue successfully,
however some of the set fields aren't available. Fields ignored:
<field>"). The REST `PUT /issue` does not honor screens. Consequences:

- A guard derived from create/view-minus-edit guards exactly the fields
  Automation **cannot** write back — the default guard is a no-op by
  construction on every project using the restricted-Edit-screen pattern.
- The guard's comment posts even when the restore was skipped (the edit
  action "succeeds"); conditioning it on the restore would need a
  follow-up condition whose shape is unverified.
- stint now rejects (validate; check against the live editmeta chain) a
  guard whose fields are off the bound Edit screen, and autogenerate
  emits `add_screen_tab_field` for declared-but-missing screen fields.

### 6e. The rule actor needs real access (all silent in the rule API)

- **Default security level**: the project's security scheme stamps a
  default level whose members exclude "Automation for Jira" — the rule
  cannot see the event ("The flow actor doesn't have permission to view
  the event that triggered this flow") and does nothing. Fix: declare
  `actor=User(<account that can see the issues>)`.
- **Notification suppression**: the generated restore runs with
  `sendNotifications: false`; Jira only lets an account with
  `ADMINISTER_PROJECTS` (or a Jira admin) suppress the notification
  ("To discard the user notification either admin or project admin
  permissions are required").
- Together: a guard actor needs `BROWSE_PROJECTS`, default-level
  membership (if any), `EDIT_ISSUES`, and `ADMINISTER_PROJECTS`. The rule
  diff now compares the declared actor against the reflected
  `actor.actor`, and `engine.check` verifies each requirement.

### 6f. An expired API token runs anonymously

With an expired token, tenant reads come back as-if-unauthenticated
instead of 401-ing: `GET /project/{key}` misses, `GET /user/search`
returns `[]` — which stint misread as "No Jira user found for email".
`GET /myself` is the discriminator (401 or an identity-less body). stint
probes it when a user search comes back empty and names the credentials.

## 7. Live-gate verdict (2026-12-01, scripts/live_gate_022.py + probe)

Against cumulusec.atlassian.net (project SEC, id 10100):

- **Phase 0-1 (shapes)**: PASS 6/6 — select custom (SMART `from`),
  text custom (bare `fromString`, throwaway field created via
  `POST /field`, trashed + deleted after), labels custom
  (advancedFields split), system summary/description (bare `fromString`
  + own-id `fieldType`), system reporter (SMART `from` + `fieldType`).
  Every shape echoed verbatim and survived a PUT with a zero normalizer
  diff.
- **Phase 2 (token error)**: PASS — an invalid token: user/search `[]`,
  /myself 401; resolve_user raises the credentials error, not "No Jira
  user found".
- **Phase 3 (permissions/check shape)**: PASS — the endpoint is
  `POST /rest/api/3/permissions/check` with body
  `{"accountId", "globalPermissions": [], "projectPermissions":
  [{"permissions": [...], "projects": [<project int id>]}]}`; the answer
  lists `projectPermissions[].permission` with the granted project ids.
  (The first guess, a flat `accountAccountId` + `permissions` body, 400s
  with "Invalid request payload".) The service account holds
  BROWSE/EDIT/ADMINISTER on the probe project.
- **Phase 4 (live revert)**: PASS — the select guard restored the
  violating write in ~4s (changelog authored by "Automation for Jira").
- **Multi-field edit, one rule per field** (scripts/
  probe_multi_field_edit.py): PASS — ONE edit changing two guarded
  fields simultaneously fired BOTH per-field rules, and each restored
  its OWN field to its own previous value in ~3s (a: violation-a →
  orig-a; b: violation-b → orig-b). The event-global-fieldChange
  corruption risk did not materialize: each rule's ``fieldChange`` is
  scoped to the field whose change fired it. (First probe run looked
  like a failure — the rules restored correctly ~2s after the
  violation while the probe's poll loop, `all(restored.values())` over
  an empty dict, never ran and deleted the rules mid-flight.)
- **Text E2E** (scripts/probe_text_labels_restore.py): PASS — a violating
  text write restored to the pre-set value in ~3s.
- **Labels E2E**: FAIL on this build — see 6c (no form restores).

Notes learned on the way:

- Screen membership propagates lazily: a field added to a tab is not
  immediately writable ("not on the appropriate screen, or unknown");
  ~10s was enough.
- Trash custom field: `POST /field/{id}/trash`; delete is
  `DELETE /field/{id}` (async task, 303).

## 8. Restore-form matrix per field type (2026-12-01, scripts/probe_field_type_matrix.py)

Every field type stint can guard was probed AND round-tripped live on
cumulusec (Jira 1001.0.0-SNAPSHOT, build 100297): create the field (plus
options/versions/components/groups as needed), add it to the Edit
screen, pre-set a real value, guard it (allow-list matches nobody),
violate via REST, and poll for the PRE-SET value to come back. 857
tests pin the shapes offline; the matrix is the per-tenant re-pin.

**Restores (~3s each, verified end to end):**

| Field | Restore value (operations form, field by ID + fieldType) |
|---|---|
| select, radio | SMART object `{{fieldChange.from}}` |
| user (picker) | SMART object `{{fieldChange.from}}` (accountId) |
| version | SMART object `{{fieldChange.fromString.split(", ")}}` |
| multiversion | LIST `[{"type": "SMART", "value": "{{fieldChange.fromString.split(\", \")}}"}]` |
| text, textarea, url, number | bare string `{{fieldChange.fromString}}` |
| summary, description, environment, duedate (system) | bare string `{{fieldChange.fromString}}` |
| reporter, assignee, priority (system) | SMART object `{{fieldChange.from}}` |

**Accepted at create but does NOT restore on build 100297** (stint
generates the accepted form; pin per tenant):

| Field | Best accepted form | Tried and dead |
|---|---|---|
| date, datetime | bare string `fromString` | SMART `from`, SMART split object — all rejected at create |
| multiselect, checkboxes, multiuser, multigroup | LIST `[{"type": "SMART", "value": "{{fieldChange.fromString.split(\", \")}}"}]` | SMART/bare split (rejected at create — arrays accept only LIST values), from-split LIST (accepted, dead) |
| labels (custom and system) | advancedFields split | every operation form |
| group | SMART object `from` | name objects, bare strings (rejected), SMART fromString/split (accepted, dead) |
| fixVersions, components (system) | LIST split | same as the array family |

Build-dependence: the labels advancedFields form restored on the second
report's tenant the same day it silently no-ops here — per-tenant
pinning is mandatory before trusting any guard on the dead list. No
probed form corrupts a field (a dead form leaves the violating value in
place; the audit log shows the edit skipped).

Probe-script learnings: textarea/environment/description values are ADF
on PUT (plain strings 400 with "Operation value must be an Atlassian
Document"); priority PUT takes `{"id": ...}` (the string forms fail
with the inverted message "Specify the Priority (id or name) in the
string format"); fixVersions/components take arrays; multi-value picker
display names are NOT valid write refs (which is why the multiversion
restore works — version names ARE — and multiuser/multigroup do not);
screen membership propagates lazily (~10s). stint's
`MultiGroupField.searcher_key` was wrong (`multiselectsearcher` →
`grouppickersearcher`) and is fixed — field creation 400'd before.

## 9. Conditional guard comment (probe, 2026-12-08: shapes pinned, execution UNVERIFIED)

The follow-up: gate the guard's comment on the restore actually landing
(the Edit action "succeeds" even when it skips the field, §6d). Two
candidate structures, both **accepted at create** on this build (8/8
create+echo passes, disabled rules, immediately deleted):

- **Flat comparator chain** (preferred — no nesting): after the Edit
  action, before the Comment action,
  `{"component": "CONDITION", "type": "jira.comparator.condition",
  "schemaVersion": 1, "value": {"first": ..., "second": ...,
  "operator": "NOT_EQUALS"}}`. Semantics if conditions halt the run as
  the user condition does: a NOT_EQUALS compare (field's current value
  vs the restore source) stops a SUCCESSFUL run before the comment and
  continues a FAILED one into it — "comment only when the restore did
  not land" with zero nesting.
- **If-block nesting** (also accepted): container
  `jira.condition.container.block` (value null) wrapping an
  `jira.condition.if.block` (`value: {"conditionMatchType": "ALL"}`)
  whose `conditions` carry the comparator and whose `children` carry the
  comment action.

Candidate compare pairs for a select field (current-value side × restore
side): `{{issue.<fieldId>}}` / `{{issue.<fieldId>.value}}` /
`{{issue.<fieldId>.id}}` vs `{{fieldChange.fromString}}` / `{{fieldChange.from}}`.

Source for the comparator shape: a real UI export in the Atlassian KB
("Update some field values from Story issue to Epic issue") shows
`jira.comparator.condition` with `{"first": "{{issue.epic link}}",
"second": "", "operator": "NOT_EQUALS"}`.

**Execution verdict (2026-12-09, corrected after the user read the
Automation audit log — the first conclusion here was WRONG):**

The comment actions fired ALL ALONG. The campaign's "no comment"
verdicts were a probe bug: the comment reads sent `orderby` (lowercase)
which Jira's comment endpoint ignores, so every read returned the
DEFAULT order (oldest first) and small maxResults pages showed only the
Nov 25 comments. With full pagination the issue carries 73 marker
comments — every campaign run posted, in every shape, position, actor,
with and without the comparator. There is NO Atlassian comment-action
regression; that conclusion is withdrawn.

The join of changelog + comments gives the REAL mechanism verdict:

- The restore lands (~3s) and the run continues past it (a chained
  second Edit action also landed).
- The compare condition does NOT gate: comments fired after LANDED
  restores too (every scenario-1 trip). The reason is pinned by the
  ladder's rendered smart values: inside a rule run,
  `{{issue.<field>}}` reflects the EVENT-TIME snapshot (the violating
  value `probe-b`), not the post-restore state — LADDER-3 rendered it
  AFTER the restore had landed. So
  NOT_EQUALS(event-time value, previous value) is TRUE on every run and
  the comment always fires.
- **The fix: a Re-fetch issue action** (`jira.issue.refresh.issue`)
  between the restore and the compare — it re-reads the issue into the
  rule's context so the compare sees the post-restore state. Shape
  verified free (create + echo, three candidate value variants all
  canonicalized to `{"delayMs": None}`, component order preserved,
  2026-12-09). stint's `conditional_comment` payload now emits
  edit -> re-fetch -> compare -> comment.
- Still unpinned: whether the re-fetch makes the compare read the
  post-restore value at RUNTIME (the 2-trip check: landed restore ->
  no comment; skipped restore -> comment). End users pin per tenant
  with scripts/probe_conditional_comment.py before trusting the flag —
  same standard as the restore-form matrix. Worst case if the re-fetch
  does not refresh the compare's view: the comment fires on every
  violation exactly as the ungated default does (no enforcement
  impact — the restore happens before the compare either way).

Probe-method lessons (extended): (7) Jira's comment endpoint ignores
unknown query params silently — `orderby` is not `orderBy`; paginate
comments fully and never trust a first page as "the newest"; (8) smart
values inside a rule run see the EVENT-TIME issue snapshot — a
post-action check needs the Re-fetch issue action first.

Probe post-mortem (do not repeat): (1) every candidate's rule must be
disabled+deleted before the next candidate — leaving N rules live fans
every violation out to N runs (the run that exhausted the monthly
allowance); (2) the changelog endpoint is OLDEST-FIRST — read the LAST
page (startAt=total-N) or today's entries are invisible; (3) parse Jira
timestamps with an explicit %z offset — `mktime(strptime(...)) -
time.timezone` double-applies the offset and skewed every freshness
check by hours; (4) Automation's Edit action follows EDITMETA, not
screen membership — removing a field from the screen requires an
editmeta-verified wait before trusting "restore skipped"; (5) a
pre-set/violation write under a live rule is a billed run — pre-set
BEFORE enabling; (6) screen-membership propagation can lag past 10s
("not on the appropriate screen" 400s) — retry writes.

**Live-probe cost guardrail (2026-12-08):** automation rule RUNS consume
the org's paid steps allowance; this tenant was driven to 80% by live
gates. Ask the user before ANY probe that executes rules on their tenant
(rule create/delete/field REST calls are free; only rule EXECUTIONS
bill). Consider a scratch tenant for future probe campaigns
(.stint/verify.env selects the tenant).
