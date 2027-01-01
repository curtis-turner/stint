# Changelog

All notable changes to stint are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the version
numbers follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Optional `--tenant-lock` on `upgrade`, `downgrade`, `stamp`, and `apply` writes an advisory lock marker to the Jira issue-type entity property `stint.apply.lock`, so applies can serialize across machines. The local `<state>.lock` stays the default. `--force-unlock` also clears a stuck tenant lock.
- `AutomationRule` accepts typed builders for the common Automation shapes: `FieldChanged`, `InitiatorNotIn`, `EditIssue` / `SetField` with `Smart` or `Id` values, `Comment`, and `IfBlock`. Builders validate at declaration and render the pinned wire shapes. The JSON payload path stays the escape hatch for the rest of the catalog.
- Team-managed work types write declared field order and, when a `FieldConfiguration` is bound, required flags. The internal layout PUT persists both. Order follows `IssueType` attribute order. `hidden` stays company-managed. Fields Jira marks `canModifyRequired: false` keep the live required flag. Omitting the field configuration leaves live required flags unmanaged.
- Notification schemes are declared with `NotificationScheme` and bound with `Project.__notification_scheme__`. Reflect reads `/rest/api/3/notificationscheme` with events and recipients. Declared recipients are added when missing; undeclared managed recipients are removed only with `--allow-delete`. Custom events and unmanaged recipient types stay in place.
- `IssueType.__avatar__` declares a Jira avatar id. Company-managed create PUTs the id after POST, because Cloud ignores `avatarId` on create. Team-managed create and layout writes send the declared id. Omitting `__avatar__` leaves the live avatar unmanaged.
- `ControlFieldGuard.on_violation` accepts `notify` and `webhook`. Notify emails `notify_to` (`initiator` by default). Webhook POSTs an empty body to `webhook_url`.
- Permission schemes accept app-defined `appKey__permission` keys. `stint check` rejects a declared key that `GET /permissions` does not list.
- Team-managed field enumeration pages with `first`/`after`. `stint check --dialect jira_cloud_tmp --project-key` reports team-managed drift.
- `stint check` pins a labels guard's live advancedFields restore form and warns that runtime restore is still build-dependent.
- `Screen(tabs=[ScreenTab(...)])` declares named screen tabs. Autogenerate diffs tabs by name, adds missing tabs, and maps the existing `fields=` form onto one implicit tab. Dropping a declared screen field or an undeclared named tab emits `remove_screen_tab_field` / `remove_screen_tab` when revision runs with `--allow-delete`; without that flag the extra membership stays a warning. The first declared tab still reuses Jira's default tab (`Field Tab` or `General`); a later named tab is added beside it.
- Dropping a declared `Role` deletes it from Jira when revision runs with `--allow-delete`. If grants, security members, workflow restricts, or project actors still use the role, declare `RoleReplacement(dropped=..., migrate_to=...)` so apply sends Jira's `swap` and those references move to the remaining role. Revision refuses the delete while the schema still names the dropped role, and apply refuses a live in-use role that has no replacement.
- `CustomField.contexts` declares Jira field contexts keyed by project and issue type. Autogenerate reflects every context, diffs options and defaults per context, and creates or updates project-scoped contexts after the project exists. Schemas that omit `contexts` still manage the global context.
- `Component` and `Version` declare project-scoped Jira components and versions. Reflect reads `/project/{key}/component` and `/project/{key}/version`. Autogenerate creates them after the project exists, adopts a same-named live object, and updates name, description, lead, assignee type, dates, released, and archived. `release_version` marks a version released. Dropping a declaration deletes it only with `--allow-delete`. Version delete uses Jira's `removeAndSwap` endpoint and raises `PermissionError` when Cloud refuses the call for missing Administer Projects. A component or version that still has issues needs `ComponentReplacement` / `VersionReplacement` so apply can move those issues.
- `Priority` and `Resolution` declare tenant catalog names the schema depends on. Reflect reads `GET /rest/api/3/priority` and `GET /rest/api/3/resolution`. `stint check` errors when a declared name is missing. Autogenerate creates a missing name, adopts a live name that already exists, and updates declared description or priority `status_color`. Priority create sends a system `avatarId` because Cloud requires an avatar. Dropping a declaration leaves the live catalog entry in place. Priority schemes (Premium) are out of scope.

### Changed

- `Project.__roles__`, `ProjectRole` grants, security-level members, workflow restricts, notification recipients, and automation allow-lists name a declared `Role` by alias. Renaming `Role.name` updates the Jira role and those holders follow the tracked id. A role the schema does not declare is still looked up by Jira name. The current declared name still matches a declared role, so existing schemas keep working until they rename.
- HTTP 429 responses are retried five times (was three) with the existing exponential backoff. `Retry-After` is still honored and capped at 60 seconds. After those retries the error says Jira rate-limited the request.

### Fixed

- CI `jira-integration` uses a repository-wide concurrency group, so a `main` push and a pull request cannot run the live Jira suite against the same tenant at the same time. A running live suite is not cancelled mid-run. Offline jobs keep the existing per-ref workflow concurrency.
- Docs index pages list the current schema objects, including field contexts, components, versions, priorities, resolutions, roles, permission schemes, notification schemes, workflows, and automation rules.
- Changelog history records that 0.41.1 was bumped in `47bbc95` (PR #191) and never tagged or released. Compare links cover every tagged version.
- Workflow README cut steps name `pyproject.toml`, `stint/__init__.py`, `uv.lock`, and `CHANGELOG.md`.
- The live tenant-lock round trip acquires without ``force_unlock``. The test no longer deletes a ``stint.apply.lock`` marker it does not own, so an overlapping live suite or ``--tenant-lock`` apply keeps its lock.
- Live-suite cleanup deletes every throwaway object that shares a name. Name lookup still refuses to guess when two Jira objects collide; cleanup now lists those copies and removes each one, and a listing error fails cleanup instead of leaving the leftovers in place.
- Custom field delete waits for Cloud's async task. `DELETE /rest/api/3/field/{id}` answers 303 with a task bean; treating that 303 as finished left the field visible to a later lookup, including the live suite's check that a downgraded throwaway field is gone.
- Company-managed reflect skips a project that returns 404 on `/project/{key}/component` or `/project/{key}/version` after the project listing, and warns. Unscoped `stint reflect` and scoped `reflect(state=...)` both keep going, matching project-role reflection.
- Field-scheme reflect skips a scheme that returns 404 on `/config/fieldschemes/{id}/fields` after the scheme listing, and warns. Unscoped `stint reflect` and scoped `reflect(state=...)` both keep going, matching the project component/version skip.
- `stint check` skips a project or project role that returns 404 on `/project/{id}/role` or `/project/{id}/role/{roleId}` during the lockout membership walk, and warns. Unscoped `stint reflect` and scoped `reflect(state=...)` already skip that 404 on the role walk.
- Company-managed reflect skips a custom field or context that returns 404 on `/field/{id}/context` or `/field/{id}/context/{contextId}/option` after the field listing, and warns. Unscoped `stint reflect` and scoped `reflect(state=...)` / `stint check` both keep going, matching the field-scheme skip.
- Classic field-configuration reflect skips a configuration that returns 404 on `/fieldconfiguration/{id}/fields` after the configuration listing, and warns. Unscoped `stint reflect` and scoped `reflect(state=...)` / `stint check` both keep going, matching the field-scheme skip. Direct reads of a named configuration still raise 404.
- Company-managed reflect skips an issue-security scheme that returns 404 on `/issuesecurityschemes/{id}` or `/issuesecurityschemes/level/member` after the scheme listing, and warns. It also skips a project that returns 404 on `/project/{id}/permissionscheme` after the project listing. Unscoped `stint reflect` and scoped `reflect(state=...)` / `stint check` both keep going, matching the field-scheme skip. Direct reads of a named scheme or project binding still raise 404.
- Company-managed reflect skips a screen that returns 404 on `/screens/{id}/tabs` or `/screens/{id}/tabs/{tabId}/fields` after the screen listing, and warns. Unscoped `stint reflect` and scoped `reflect(state=...)` / `stint check` both keep going, matching the field-scheme skip. Team-managed synthetic screens that return 400 on `/tabs` are still skipped. Direct reads of a named screen still raise 404.

## [0.41.2] - 2026-12-29

### Added

- Live Jira Cloud integration tests run in CI when `STINT_JIRA_URL`, `STINT_JIRA_EMAIL`, and `STINT_JIRA_TOKEN` are set. A credentials job maps those secrets into env because GitHub does not allow `secrets` in a job-level `if`. The live job skips when the secrets are absent, including on fork pull requests. The suite creates its own throwaway company-managed and team-managed projects, applies the field types and schema objects the tenant allows, exercises the documented CLI, `Engine.check` / `reflect` / `audit_control_fields`, and ORM session extras, then deletes every object it created. Automation rules stay disabled and are never executed. The unit suite stays offline.

### Fixed

- Workflow create and update now send the `properties` map OpenAPI requires on every status node, including an empty map when the schema declares none, and a unique transition `id` on every transition. Jira Cloud rejected company-managed workflow creates that omitted those fields.
- Workflow reflection now requests `expand=values.transitions` on `GET /workflows/search`. Search omits transitions without that expand, so `stint check` reported every declared transition as missing.
- `stint check` no longer treats undeclared live workflow transitions, including INITIAL Create, as deleted. Those transitions are preserved unmanaged, and the lockout comparison now keeps their live restrict set the same way workflow update already does.
- Autogenerated migrations create and adopt automation rules after `CreateProject`. Rule create resolves project-scoped ARIs from state, and the previous phase ran before the project row existed.
- The live company-managed ORM suite treats a missing `DELETE_ISSUES` grant as a LIVE LIMIT. `Session.commit` reports that 403 as `PartialCommitError`, and leftover issues are still removed by deleting the throwaway project.
- Team-managed field enumeration no longer requires `fieldOptions.pageInfo` on field types that have no options. Atlassian-managed fields such as Agent Sessions return an empty `fieldOptions` object, and `stint apply` can reflect a new team-managed project that includes them.
- Team-managed layout writes now send the operations and provider maps Jira Cloud requires when `stint apply` adds a newly created field. Empty maps were rejected with 400 Invalid request payload, so a new field never appeared on the work type.

### Changed

- Group-name lookups send every requested name on one `GET /group/bulk` (`groupName` repeated) instead of one call per name.
- The default automation actor is found with `GET /user/search?query=Automation for Jira` instead of paging every user on the tenant.
- `POST /search/jql` is treated as idempotent, so a 503 or a dropped read is retried like a GET. Create POSTs still are not retried after a possible write.
- Schema declarations record the declaring module by walking frames with `sys._getframe` instead of `inspect.stack()`. Importing a schema no longer builds a full stack listing for every registered object.
- `stint check` reflects the tenant once per run and reuses that snapshot for every declared project.
- Reflection fetches field contexts and options, screen tabs, project roles, permission bindings, and security-scheme members only for state ids and declared names. Catalog listings stay tenant-wide. `stint reflect` still dumps the whole tenant.
- Project-role reflection gathers scoped `GET /project/{id}/role` and per-role actor reads with `return_exceptions=True`. A 404 on one project or one role no longer fails the whole reflect.
- Reflection pages each scheme-mapping endpoint once and groups the rows by scheme. Issue-type schemes, issue-type screen schemes, and field-configuration schemes no longer issue one mapping call per scheme. Security-scheme reflection reads members once per scheme and groups them by level.
- Lockout guards reuse the classic project list and permission/security scheme bindings for the rest of the run. Independent guard reads run together, and a role-actor removal fetches memberships only when the actor is the authenticated account or one of its groups.
- Custom-field option reads and writes reuse the field's default context id for the rest of the run. Creating a select field posts missing parent options in one call, then each parent's missing children, instead of one POST per option.
- State-file saves skip the write when the serialized bytes already match the file on disk. `save()` still creates parent directories, and no longer repeats the `ensure_writable` probe on every checkpoint.
- `commit()` creates two or more pending issues with `POST /issue/bulk` in chunks of 50. A single insert still uses `POST /issue`. Updates and deletes in the same commit run in bounded waves. Unbounded `scalars()` reads ask for 100 issues per page.
- Team-managed reflect reads every work-type layout together. `read_layout` reuses a successful read for the rest of the run, and a field, layout, or work-type write drops the cached layouts it changed. Template hunt also reads sibling layouts together.
- The offline test suite skips HTTP retry sleeps, automation create-retry sleeps, and the 2s task-poll delay. Retry tests still assert the backoff schedule.

0.41.1 was never released. Commit `47bbc95` (PR #191) bumped the package from 0.41.0 to 0.41.1 on 2026-12-28. No `v0.41.1` tag or GitHub release was published. The notes that bump collected shipped in 0.41.2.

## [0.41.0] - 2026-12-27

### Added

- Team-managed risk record lives in the docs. The experimental `TmpDialect` warning cites that page instead of a gitignored spike note.

- The state lock records hostname and PID. A same-host lock whose PID is gone is reclaimed automatically. `upgrade`, `downgrade`, `stamp`, and `apply` accept `--force-unlock` to break a lock that still looks live. Docs describe this in State and locking, and name CI on `main` as the supported multi-writer pattern.
- Sync `Session` exposes the same issue operations as `AsyncSession`: `get(..., fresh=)`, transitions, comments, changelog, attachments, and links. `changelog()` returns the collected list.
- HTTP 400 raises `BadRequestError` and HTTP 409 raises `ConflictError`. Both keep `status_code` and the full response `body`.

### Fixed

- Saving the state file fsyncs the parent directory after `os.replace`, so the rename is durable across a crash.
- Constructing `Session` on a closed engine, or on an engine whose HTTP pool is still bound to another event loop, raises a clear error. Using a closed `Session` does the same.

### Changed

- Deletes, lockout guards, role lookups, JSON bodies, and field-configuration routing share helpers. A tracked delete still treats a Jira 404 as done. Role names resolve through one cached casefolded map. Field-configuration reads and writes go through one v1-or-v2 wrapper.
- Dialect helpers that classified a Jira 400 now catch `BadRequestError`. A 400 or 409 is no longer a `TransportError`.
- Permission, security, workflow-restrict, and role-actor holder types go through one `HolderKind`. Diff, check, and apply match `projectRole` without regard to case. `stint check` and `stint validate` identify declared `User`, `Group`, `ProjectRole`, and `Permission` holders with `isinstance`.
- `CmpDialect` declares the company-managed methods migration ops call, including role-membership cache invalidation. Adding, removing, or renaming a project-role actor drops the cached memberships so later lockout guards see the live roles.
- Schema diff, stamp, registry, and migration emit share object-spec tables. Adding a managed object no longer means copying a simple diff, a stamp matcher, a registry method, and an emit branch.
- Migration operations, the Jira Cloud dialect, and schema diff now live in packages. `from stint.migrations import op`, `from stint.dialects.jira.cloud import JiraCloudDialect`, and `from stint.autogen.diff import diff` still work.

## [0.40.2] - 2026-12-26

### Added

- Tests reset the process-wide registry from one autouse fixture in `tests/conftest.py`. Per-file copies are gone, and `test_adf.py` no longer leaks `SimpleIssue` into later tests.
- Pytest uses function-scoped asyncio fixture loops, requires pytest-asyncio 0.24 or newer, and fails on unknown config keys or unregistered markers.
- Fault-injection tests fail the Nth HTTP call, then re-run the migration. The helper covers the resume paths from items 13 through 20.
- Offline tests cover the package, and CI fails when combined line and branch coverage falls below 100%.
- The pre-commit hook runs the same 100% coverage gate when a commit changes `stint/`, `tests/`, or `pyproject.toml`. Install it with `uv run prek install`.
- Pull requests run `mkdocs build --strict`. The docs workflow previously ran only on `main`. Pages deploy still happens only after a merge to `main`.
- CI and the publish gate install with `uv sync --locked`. The publish gate runs the same Python 3.11–3.15 matrix and dependency-floor job as CI.
- CI runs with `contents: read` and leaves in-progress runs on `main` alone. Pull request runs still cancel when a newer commit lands.

### Fixed

- A layout item copied from a sibling work type is written as not required. The sibling's required flag belongs to that work type, and team-managed schema cannot declare a field required.
- Team-managed apply recovers a work type that was deleted by hand in Jira. The plan re-adopts a same-name work type or creates a fresh one, instead of reading the stale id and aborting every run. `--allow-delete` on a dead work-type mapping drops only the bookkeeping.
- Team-managed `read_layout` raises when a layout field has no configuration node. Dropping that field made the next full-replacement layout write delete it.
- Text `==` and `in_` no longer return fuzzy `~` hits. Search escapes Lucene specials in `~` operands, then `session.scalars()` keeps exact hydrated matches and continues paging until `limit` is filled. Text `!=` and `not_in` drop exact matches after search instead of compiling to `!~`.
- Issue write payloads send `resolution`, `issuetype`, and `security` as `{"name": ...}` objects instead of bare strings. Read-only system fields `created`, `updated`, and `status` are omitted from create and update payloads.
- After an insert, the dirty-tracking baseline records `reporter` as unset because create strips it. The same `commit()` then PUTs the reporter the caller set, instead of treating the dropped value as already written.
- `commit()` after `PartialCommitError` keeps failed inserts and deletes pending so the next `commit()` retries them. Mutating an issue and then deleting it sends DELETE only, with no pointless PUT of the dirty fields.
- `session.scalars()` resolves user-field emails to accountIds before search. Cloud JQL matches users by accountId, so an email filter no longer returns no rows. `compile()` raises if a user-field email is still unresolved.
- Datetime values compile to Jira's `yyyy/MM/dd HH:mm` JQL form. DateTime writes convert to UTC and emit `YYYY-MM-DDTHH:MM:SS.sss+0000`. A datetime `duedate` is sent as `YYYY-MM-DD`.
- Ordering comparisons and text `contains()` reject `None` instead of emitting `created > EMPTY` or `summary ~ EMPTY`. `field == None` still compiles to `is EMPTY`, including on text fields.
- `Select.where`, `limit`, and `order_by` return a new query. Branching from one base `select()` no longer mutates the shared original.
- Hydration skips a null or missing system field and keeps the model default, the same as a null custom field. A Jira `components: null` no longer crashes on a `list[str]` attribute.
- `stint check` reports the same `diff(..., allow_delete=True)` revision uses, including scheme bindings, workflow-scheme mappings, screen membership, project name, non-guard rules, `Role` drift, and destructive removals. Declared user emails are resolved before that diff, so an in-sync membership is not reported as a phantom add.
- Permission scheme create and stamp record `copy_from`. Dropping `copy_from` from the schema no longer plans removal of every inherited grant. `stint validate` treats a `Role` declaration as a known project role for grants, workflow restricts, and guard allow-lists.
- Autogenerate resolves automation rule actor emails and user-ref emails before diffing. A live actor change or a declared user-ref change is no longer reported as in sync.
- Screen field adds fall back to the first live tab when a stamped screen has no tab named `Fields`. Apply no longer fails looking up that implicit tab name.
- Diff and check follow a managed workflow by its recorded id and report a live name that no longer matches the declaration. Check also compares each declared transition's from- and to-statuses, not only its name.
- Autogenerate renames a project role before grants and actors that use the new name. Apply no longer looks up the new name while Jira still has the old one.
- Diff, check, and apply match project role names without regard to case through one casefolded index. A declared `administrators` now matches live `Administrators` for restrict holders, automation refs, and guard writers.
- Autogenerate and apply treat a recorded security member, permission grant, or role actor as present only when Jira still has it. A stale state record is dropped and the missing holder is added again.
- `stint stamp --revision` refuses an id that is not in the migrations graph. Re-stamping a project keeps the recorded role actors and workflow scheme id when it fills in style or key.
- Create ops adopt a live object only when a pending marker for that alias is already in state. A first create no longer binds a same-named object that was already in the tenant. Deletes treat a Jira 404 as already done and still drop the mapping.
- Creating or updating an automation rule from generator inputs keeps the declared project scope. A guard create no longer consumes the scope once and then posts the rule as site-wide.
- Creating a workflow scheme that already exists in Jira records the live mappings and default workflow. State no longer claims declared mappings that the adopt path never wrote.
- A live workflow-scheme switch reads the project's current scheme from Jira when state has no scheme id. If Jira also reports none, the lockout guard stops the switch instead of skipping the transition check.
- Re-running an issue-security scheme create or level add records levels that already exist in Jira. A failed level-id capture no longer posts those levels again.
- Re-running a custom-field option removal succeeds when the option is already gone. A parent removal records each child as it is deleted, and a delete that Jira answers with 404 is treated as already done.
- Automation rule listing decodes the summary cursor once and stops when the same cursor comes back. A percent-encoded cursor is no longer encoded a second time, and a repeated cursor raises instead of paging until the page limit.
- A field-scheme removal that Jira rejects now raises with the rejected field ids. Apply no longer records the field as removed while the association is still live. A repeat removal of a field that is already absent stays a no-op.
- A failed custom-field search no longer caches a partial field-id set. Field-scheme reflection retries the lookup, so custom fields stay visible, and concurrent callers share one in-flight read.
- An automation rule whose body returns 404 is marked unreadable, and the diff leaves that rule unchanged. A failed body read no longer looks like an empty rule, so autogenerate does not plan a PUT that would overwrite the live rule. Any other body-read failure raises.
- A field configuration created after the tenant moves to Field Schemes associates every field, the same as a create that finds Field Schemes on the first probe. An update or delete that still holds a classic id stops and asks for `stint stamp` instead of sending that id to the Field Schemes API.
- A live workflow-scheme switch asks Jira which statuses need mapping. The check looks up each mapped workflow by alias, so the request carries the workflow id and a status the target scheme lacks is refused until `status_mappings` names its replacement.
- An unresolved project-role permission grant is no longer planned for removal. The live role grant stays until the role name resolves, and `stint check` does not report that live grant as undeclared.
- An autogenerated content update keeps a disabled automation rule disabled. The update no longer defaults to enabled, which would re-enable the rule and spend paid automation steps.
- Autogenerated migrations for cascading child options parse. A child add or remove no longer writes a double comma, which made the migration loader reject every file in the directory.
- Workflow diff compares a declared `projectRole` transition restrict against the live `roleIds`. Role names resolve case-insensitively. A matching restrict is no longer treated as unrestricted.
- Workflow-scheme diff compares the default workflow by name. An in-sync scheme whose alias differs from the Jira workflow name no longer emits an update on every autogenerate. `stint check` reports a default that drifted in Jira.
- Screen diff matches system fields by Jira's wire id, so `Fix Versions` matches live `fixVersions`. Fields on the live screen that the schema dropped are reported. Removals are still not emitted.
- Lockout membership includes roles the account holds through a group. Group-name comparisons are case-insensitive. Renaming a project role clears the cached role and membership maps.
- Re-running `add_custom_field_option` returns the id already in state. `create_project` adopts a live project whose key is absent from state, and records the project before adding the lead to a role.
- Pagination follows a `nextPage` cursor without treating that page's `startAt` echo as a new page number. Workflow reflection continues when `isLast` is missing and the page is full. Workflow lookup pages `queryString` and matches the exact name. A truncated `user?expand=groups` list is replaced with `GET /user/groups`.
- `stamp` records permission schemes, security schemes, workflows, workflow schemes, and automation rules that already exist under the declared name.
- `stint check` reports schema drift that `revision --autogenerate` would emit, including screens, schemes, workflows, and rules.
- Unbounded `select()` compiles to `created is not EMPTY`, because `POST /search/jql` rejects an empty query. `field == None` compiles to `is EMPTY`. An empty `in_()` or `not_in()` raises.
- Associating an issue security scheme follows a 303 `Location` to the task bean. An empty 303 is no longer treated as a finished association.
- `Retry-After` is capped at 60 seconds.
- Workflow diff compares the initial status and each declared status category. Role-name lookups for permission grants, security members, role membership, transition restricts, and automation role refs are case-insensitive.
- Team-managed field enumeration fails when a field's options are truncated. A layout item copied from a sibling work type is appended at the next position on the target layout.
- Session resolves team-managed custom fields from `state.tmp_projects[key].fields`. Insert, update, JQL, hydration, and changelog use that project's field id. A missing id says apply or stamp has not recorded the field for that project. `state.custom_fields` stays the company-managed map.

## [0.40.1] - 2026-12-20

### Fixed

- Field configuration `required` and `hidden` flags on an existing configuration are applied. A flag the schema drops is cleared. Item descriptions are left as they are. A custom field that is required or hidden in Jira but not in state is reported and not cleared: the migration has no portable alias for it.
- A hide stint applies is recorded on the field configuration. On Field Schemes, reflection also records every field the scheme did not associate as hidden, so a hide made in the UI is cleared when the schema does not list it. That clear re-associates the field. A custom field with no alias is still left alone. `stint doctor` reports which field-configuration API the tenant answers.
- `POST` requests are only retried on pre-send transport failures (`ConnectError`, `ConnectTimeout`, `PoolTimeout`). Post-send failures (`ReadTimeout`, `ReadError`, protocol errors) raise `TransportError` immediately instead of risking duplicate writes in Jira.
- Project-role lockout checks (`stint.lockout`, `remove_project_role_actor`, and plan-time revision checks) match role names case-insensitively, matching `resolve_project_role_id` so a differently-cased role name cannot bypass the guard.
- `load_env_config` rejects non-string YAML values for `url`, `dialect`, `auth`, `token_env`, and `user_env` with `ConfigurationError` at load time.
- `stint validate` checks `Project.__workflow_scheme__` and `Project.__automation_rule_scheme__` bindings for unregistered schemes and mismatched `project=` hints, and verifies `WorkflowScheme` `default` and `mappings` workflow references are registered.

## [0.40.0] - 2026-12-20

### Added

- Lockout checks for permission-grant and security-member removals cover
  every classic project bound to the scheme, including projects the schema
  does not manage. A shared scheme can no longer lock the account out of
  an unmanaged project unnoticed.
- `Role` declarations create or adopt tenant-global project roles. A name
  that already exists is adopted. Create adds no default actors. Membership
  stays on `__roles__`. Role deletion is not emitted.
- Issue security schemes now shrink. A level or member the schema drops is
  reported by `stint check` and by `revision`, and removed with
  `--allow-delete`. Level deletion moves issues when `level_replacements`
  names the destination (`replaceWith`); with no destination, apply refuses
  if any issue still uses the level.
- Security level members accept the same holders permission grants do:
  `user`, `group`, `projectRole`, `applicationRole`, `reporter`,
  `assignee`, `projectLead`. Custom-field holders stay unmanaged and are
  never auto-removed.
- Removing a security-level member that would hide that level from the
  authenticated account is refused unless `--allow-lockout`.

### Fixed

- Level name and description drift is applied (`update_issue_security_level`)
  instead of being ignored once the level id was in state.

## [0.39.0] - 2026-12-12

### Added

- **`create_tmp_engine` and `TmpEngine` exported from `stint`** — the docs
  advertise the team-managed dialect at the package root; the pair was only
  reachable via `stint.engine` (ImportError at the documented import).
- **`ControlFieldViolationError`** — a dedicated subclass for the audit's
  alertable condition (unreverted out-of-band control-field writes), so
  services can `except` it specifically. Exported from `stint`.

### Changed

- Migration-time failures in `stint.migrations.op` raise `MigrationError`
  instead of bare `StintError` (19 sites) — graph errors vs op failures are
  now distinguishable; `StintError` handlers keep working (subclass).
- `Engine.audit_control_fields` carries the real contract types
  (`ControlFieldAuditReport` / `ControlFieldGuard` / `since: str | datetime`)
  instead of `Any`.
- The `_pool_loop_orphaned` flag is a declared `Engine` field; the
  `ty: ignore` + `getattr` smuggling across `stint.query.sync` is gone.

### Removed

- Dead helper `_refuse_existing` (`stint/migrations/op.py`) — defined,
  never called (ops route through `_existing_id_or_none`).

### Fixed

- Stale module docstrings: `stint/__init__.py` no longer describes the
  package as "M0/M1, validation only, no I/O"; `stint.client` now agrees
  with `stint.client.auth` that API-token is the supported Cloud auth
  (not PAT); `stint.migrations` no longer claims `--autogenerate` and
  `downgrade` are "deferred to next slice" (both shipped); `validate.py`
  and `registry.py` no longer read as M0 spike notes; `hydrate.py` no
  longer claims ADF parsing is "M6 territory" (it is implemented below).
- Error messages: a missing state file names the command to run; an
  issuetype not in state lists the known ones; unknown `--auth` modes list
  the valid modes; unsupported transition-restrict holders list the four
  supported holder types.

## [0.38.0] - 2026-12-12

### Changed

- **Write traps now fail early with a fix, not per-issue 400s**
  (live-verified 2026-12-12, `scripts/probe_write_traps.py`,
  `notes/write_traps_research.md`):
  - `creator` is stripped from insert and update payloads like
    `reporter`: Jira Cloud derives it from the caller's identity and
    rejects an explicit one on create ("Field 'creator' cannot be set",
    live), and it is not editable via PUT either (editmeta). The
    attribute hydrates on reads.
  - A manually assigned `status` raises a `ConfigurationError` at commit
    build time pointing at `session.transition(issue, to_status=...)`
    instead of PUTting a status field Jira always rejects. A dirty
    `status` is unambiguous: `transition()` re-baselines the dirty
    tracker.
  - `ReadOnlyField` custom fields raise at build time when a write is
    attempted: on Cloud, Jira rejects PUTs to *Text Field (read only)*
    even with the field on the edit screen (live-verified with the field
    on-screen against a throwaway issue; the "API-writable" behavior in
    Atlassian's KB is Data Center). Declare them to reflect and hydrate;
    values are managed out-of-band.

## [0.37.0] - 2026-12-11

### Fixed

- **JQL compilation now emits JQL Jira accepts** (live-verified 2026-12-11
  via `/rest/api/3/jql/parse`, `scripts/probe_jql_names.py`,
  `notes/jql_compilation_research.md`):
  - System attributes map to their JQL names — `fix_versions` →
    `fixVersion`, `components` → `component`, `versions` /
    `affects_versions` → `affectedVersion`, `duedate` → `due`,
    `status_category` → `statusCategory`. The raw snake_case spellings
    are invalid JQL ("Field ... does not exist"). `time_tracking` has no
    JQL equivalent and now raises a clear `ConfigurationError` at
    compile instead of emitting garbage.
  - Text fields (`summary`, `description`, `environment`, and
    Text/TextArea/ReadOnly custom fields) only accept `~` / `!~` / `IS`
    ("The operator '=' is not supported by the 'summary' field", live):
    `==` / `!=` rewrite to `~` / `!~`, `in_` / `not_in` become OR / AND
    chains of the same.
  - Cascading selects only accept `IN`/`NOT IN` with `cascadeOption()`:
    `location == ("USA", "New York")` compiles to
    `cf[N] in cascadeOption("USA", "New York")`, a bare string matches
    the parent tier, `is_null()` / `is_not_null()` use
    `cascadeOption(none)`, and unsupported comparison operators raise at
    compile time.
- **403/404 errors now include Jira's own error body** (`_describe_error_body`
  was computed and dropped): 404 messages name the missing object, and 403
  messages carry the described permission failure plus a `stint doctor`
  pointer, instead of "404 from <url>" with no context.
- Shared `custom_field_meta` helper (`stint.query._meta`); the three
  identical copies in payload/hydrate/session are gone.

## [0.36.0] - 2026-12-11

### Changed

- **CLI flag defaults** (the docs' "typical loop" is now literally true):
  `--migrations-dir` defaults to `migrations/` on `revision`, `upgrade`,
  `downgrade`, and `history`; `--state` defaults to `state/<env>.yaml`
  when `--env` is given (all of `upgrade`, `downgrade`, `revision
  --autogenerate`, `stamp`, `apply`, `check`); `stint current` accepts a
  lone `state/*.yaml` and errors naming the candidates when several
  exist. An explicit flag always wins.
- `--dialect` on `upgrade`/`downgrade` gained help text.

### Fixed

- Quick-start/README/CLI docs ran or claimed the wrong thing: the ORM
  snippet now imports `schemas.platform as schema` and `os`; the declared
  schema no longer requires `reporter` (Jira derives it on create and the
  write path strips it — previously the docs contradicted the code);
  every CLI snippet matches the real flag surface (`downgrade --revision`
  was presented as "roll back one step"; `upgrade` snippets omitted
  required flags); Python floor stated as 3.11+ everywhere (was 3.10 in
  three places); README status block no longer claims `0.6.1`; the
  schema.md automation example no longer references an undefined
  `severity`; locking.md no longer calls declarable workflow transition
  restrict rules "a future feature"; cli.md no longer says state files
  are committed to git.

## [0.35.0] - 2026-12-10

### Added

- **`TimeTracking` system field** (GH #80): declare
  `time_tracking: TimeTracking | None` (`original_estimate` /
  `remaining_estimate`, Jira estimate strings). Writes emit
  `{"timetracking": {"originalEstimate": ...}}` (only the set fields);
  a deliberate clear emits `{}` — Jira rejects `null` ("Time tracking
  is required", live-verified). Reads hydrate the derived object; a
  `{}` read is `None`.
- **`plugin_field_type` escape hatch** (GH #80): a factory returning a
  passthrough field class for plugin field types without a dedicated
  marker class — sprint (`gh-sprint`), epic link (`gh-epic-link`),
  third-party app fields. Values pass through both ways untransformed;
  optional `searcher_key` for genuinely new fields (only pass one you
  have verified for your tenant); TMP schemas reject at plan time.

### Not typed (decision recorded in #80)

- `security` left to the documented passthrough: the write shape is not
  verifiable on the available tenant (400 even with screen membership)
  and its value space is project-scoped.

## [0.34.0] - 2026-12-10

### Added

- **System-field write/read transforms for the list-of-name fields**
  (GH #79): `components`, `fix_versions`, `versions`,
  `affects_versions` take and return lists of names. Writes wrap names
  into `{"name": ...}` objects (a bare list of strings 400s,
  live-verified); reads flatten the objects back to names; the
  `?fields=` request and payload keys use Jira's camelCase ids.
- **Naming convention**: Python attributes are snake_case, Jira gets
  camelCase — `jira_system_field_id` strips spaces and underscores
  (so `fix_versions`/`fixversions`/`fixVersions` all normalize to the
  same reference-space id) and `jira_system_field_wire_id` restores
  Jira's camelCase at the wire boundary. `check()` compares attrs
  against createmeta ids case-folded.

## [0.33.0] - 2026-12-10

### Removed

- **Vestigial Data Center (v2) wire branches** — Jira DC was already out of
  scope (docs) and the engine only ever registers `jira_cloud`; the
  unreachable `is_cloud=False` paths stayed alive only through tests.
  `build_fields_payload` / `build_insert_payload` / `build_update_payload`
  (and the internal `_emit_*` helpers) no longer take `is_cloud`:
  user-typed values always emit `{"accountId": ...}`, TextAreaField and
  the `description`/`environment` system fields always ADF-wrap (dict
  values still pass through as raw ADF). Read-side coercion keeps
  tolerating `{"name": ...}` objects it sees in the wild. Calls that
  passed `is_cloud=...` need the argument removed (0.32.0-era call sites).

## [0.32.0] - 2026-12-10

### Added

- **`ProjectPickerField`** (GH #78): the one standard bundled custom field
  type without a marker class (`customfieldtypes:project`, searcher
  `projectsearcher`). Values are project keys (`str`); Cloud writes take
  `{"key": KEY}` and reads hydrate from the project object back to the
  key — both live-verified (`scripts/probe_project_picker.py`, verdicts
  in `notes/project_picker_research.md`). TMP deliberately rejects the
  type at plan time until the TMP probe answers (GH #83).

## [0.31.0] - 2026-12-10

### Added

- **ADF read fidelity** (GH #81): `adf.parse_text` now flattens rich
  documents instead of dropping them — headings render `#`-prefixed,
  list items get `-`/`1.` markers (nested lists indented), code blocks
  keep their raw content, block quotes get `>`, table rows join with
  ` | `, and mention/status/emoji/inlineCard nodes render their
  text/url. Link marks render `text (href)`; other marks render inner
  text. The wrap/parse round-trip from 0.30.0 is unchanged.
- **`session.get_raw(key)`** (sync + async): returns the untouched issue
  JSON — escape hatch for the original ADF document behind
  `description`/`environment`, changelog, or plugin fields.

### Fixed

- `hydrate()` no longer carries its own ADF parser: the system-field
  path (description/environment) and TextAreaField custom fields all go
  through `stint.query.adf.parse_text` — one parser implementation.

## [0.30.0] - 2026-12-10

### Added

- **ADF builder helpers** (GH #82): `stint.adf` is now public, with
  `doc`, `paragraph`, `heading`, `bullet_list`, `ordered_list`,
  `code_block`, `hard_break`, `text`, `bold`, `italic`, `code`,
  `strike`, `link` for authoring structured content. Node shapes
  live-verified (notes/adf_research.md); `codeBlock` deliberately omits
  `attrs` when no language is given — Jira 400s on
  `{"language": None}`.
- `description` / `environment` (and any ADF system text field) accept
  a raw ADF `dict` value on Cloud writes — sent as-is, like
  TextAreaField already did. Declare the attribute
  `str | dict[str, Any] | None`.

### Fixed

- **A single `\n` now renders as a line break**: `wrap_plain_text`
  emits ADF `hardBreak` nodes for intra-paragraph newlines instead of
  embedding `\n` in a text node (which Jira does not render as a break).
  Live-verified: text/hardBreak/text round-trips verbatim.
  `parse_text` maps `hardBreak` → `\n` so wrap/parse round-trips, and
  joins adjacent text leaves without inserting spaces (mark runs like
  `bold` no longer gain stray spaces).

## [0.29.1] - 2026-12-10

### Fixed

- **`environment` system field on Jira Cloud** (GH #77): a bare string write
  400s with "Operation value must be an Atlassian Document"
  (live-verified); `environment` now ADF-wraps on Cloud writes and
  hydrates ADF back to text on reads, like `description`.
- Removed the unused `_CLOUD_ADF_SYSTEM_FIELDS` constant; the set of
  Cloud ADF system fields now lives in one place
  (`stint.query.adf.SYSTEM_TEXT_FIELDS`) shared by the payload builder
  and hydrate.

## [0.29.0] - 2026-12-10

### Added

- **`CascadingSelectField`** (GH #21): the two-tier option field type.
  Declare `options` (parents) plus `child_options` (parent value ->
  child values; a parent absent from the dict is a legal childless
  parent). The IssueType attribute is a union of per-parent
  `tuple[Literal[<parent>], Literal[<children>] | None]` members —
  pairing validated structurally by Pydantic, ty/mypy-valid, with the
  option tree cross-checked at class-definition time. Values are
  2-tuples hydrating with `None` in the child slot when unset; writes
  use `{"value": P, "child": {"value": C}}`. Option ops and diff/emit
  handle per-parent children (`parent=` on
  `add`/`remove_custom_field_option`); parent removal deletes children
  first (Jira requires it). All shapes pinned live
  (`scripts/probe_cascading_select.py`; searcher key is
  `cascadingselectsearcher` — the docs table omits it; duplicate child
  values under different parents are allowed; parent deletes with
  children 400). Team-managed (TMP) projects reject the type at plan
  time.

## [0.28.0] - 2026-12-10

### Added

- **`conditional_comment` on `ControlFieldGuard`** (EXPERIMENTAL,
  opt-in): gate the revert comment on the restore actually landing.
  The payload chains restore -> Re-fetch issue -> compare condition
  (`jira.comparator.condition`, field's current value vs the restore
  source, NOT_EQUALS) -> comment, so a successful restore stops the run
  before the comment and a skipped/failed restore lets it through. The
  re-fetch is required: inside a rule run `{{issue.<field>}}` reflects
  the event-time snapshot (pinned live — the gate never gated without
  it). Shape evidence: the comparator and the re-fetch both create and
  echo cleanly (8/8 + 3/3); the runtime gating is UNPINNED — verify per
  tenant with `scripts/probe_conditional_comment.py` before trusting;
  worst case the flag degrades to the ungated default (a comment on
  every violation). The restore itself is unaffected either way.

## [0.27.0] - 2026-12-09

### Added

- **Workflow status properties** (plan item 6): declare the
  workflow-scoped status properties — the server-enforced whole-issue
  locks like `jira.issue.editable: "false"` (issues in that status are
  read-only for every caller, REST included) — per status with
  `Workflow(status_properties={"Open": {...}})`. Properties attach to
  the status *within the workflow* (the same tenant-global status in
  another workflow carries its own), so the declaration is keyed by
  status name and values must be strings. Reflected into the snapshot,
  diffed like any declared content (drift emits `UpdateWorkflow`; live
  properties on undeclared "preserved" statuses ride along untouched),
  sent on create and update payloads, and reported by `engine.check` on
  drift. **Live round-trip verified** (scripts/probe_status_properties.py,
  2026-12-09): set, flip, and remove all echo correctly on the real
  tenant; workflow configuration writes execute no automation rules, so
  no step cost.

### Fixed

- **Workflow create/update against the current Jira build** (caught by
  the status-properties probe): Jira now rejects stint's non-UUID
  statusReferences on BOTH project styles ("The reference stint-open is
  not a UUID." — the doc claim that company-managed references need not
  be UUIDs is false on build 1001.0.0-SNAPSHOT). stint mints a
  deterministic UUID per status name (uuid5, stable across retries) and
  reuses existing statuses via the numeric `id` field plus the UUID
  reference; state's reference-resolution accepts any reference, not
  just `stint-*` ones.

## [0.26.0] - 2026-12-08

### Added

- **Team-managed guard-actor precheck at `stint apply`** (least-privilege
  plan item 1, option a): `stint check` refuses team-managed projects, so
  nothing verified the guard actor's permissions before `apply` created
  the rules — a guard whose actor cannot reach the issues is a silent
  no-op the rule API reports as healthy. The apply flow (plan,
  `--dry-run`, real apply) now prechecks each declared guard's actor —
  the same permission set the company-managed `engine.check` verifies
  (`BROWSE_PROJECTS`/`EDIT_ISSUES`/`ADMINISTER_PROJECTS`, via
  `POST /permissions/check`), printed as findings with the plan. Missing
  Browse/Edit refuses the apply (`--allow-lockout` forces past it);
  missing Administer warns (every revert pages the watchers); an
  unusable `/permissions/check` degrades to "could not be verified".
  Probed live 2026-12-07: the endpoint works for team-managed projects
  and accepts the "Automation for Jira" app account on both project
  styles. `user_project_permissions` moved to the shared
  `AutomationRuleClient` mixin so both dialects read it.

### Changed

- `stint check`'s team-managed refusal points at the new
  `stint apply --dry-run` precheck instead of dead-ending.

## [0.25.0] - 2026-12-04

### Added

- **Guards can declare their revert comment** (023 feedback §2):
  `ControlFieldGuard(comment=...)` is a stint template filled at
  generate time — `{field}` (the field's display name; the old default
  showed the schema alias, which watchers don't recognize),
  `{field_alias}`, `{guard}`, `{project}` — while Jira smart values
  (`{{initiator.accountId}}`, `{{fieldChange.fromString}}`) pass through
  untouched. `stint validate` rejects unknown `{tokens}` and empty
  templates; the rendered text is part of the rule payload, so a
  template change emits `update_automation_rule` like any other drift.
  The default wording now names the display name too (existing guards'
  comments rewrite on the next `stint upgrade`, as with 0.22.1's wording
  change).
- **`comment_visibility` on `ControlFieldGuard`**: restrict the revert
  comment to a project role or group (the comment action's
  `commentVisibility`; shape probed live on build 1001.0.0-SNAPSHOT,
  scripts/probe_comment_visibility.py — ROLE takes the role id, GROUP
  the group id, both resolve at apply time like every other ref).

### Changed

- **The lockout check verifies the service, not the operator** (023
  feedback §1): a guard that declares an `actor` must list the actor in
  `allowed_writers` — the guard reverts writes made as its own actor
  (apply-time error, check-time warning). The authenticated operator is
  no longer assumed to be the service account: applying with
  `--allow-lockout` (the admin-manages-rules-on-the-service's-behalf
  setup) records the choice on the rule's state mapping, and
  `engine.check` then reports the operator's exclusion as an info
  instead of warning on every run. A fresh apply without the flag still
  refuses when the operator is excluded; re-applying without it re-runs
  the check.

## [0.24.0] - 2026-12-04

### Added

- **`stint doctor`: a read-only permission preflight.** Prints, before a
  run, which stint operations the authenticated account can do on the
  tenant — derived from a per-endpoint permission matrix (measured
  against Jira's documented requirements, see docs/guides/permissions.md)
  and verified live with GET /mypermissions, a project read, and one
  rule-management probe. Nothing is written; exit 0 when probes complete
  (denials are findings), 1 only when identity fails. The nastiest case
  it exists for: without the Browse users and groups global permission
  the user-search endpoints answer 200 with an EMPTY list, so user
  resolution fails with "no such user" — a permission gap wearing a
  data-problem costume. `--schema`/`--project-key` add per-project
  verdicts for the data plane (insert/update/transition/comment/attach/
  link need project permissions, not admin).

### Changed

- **`stint check` degrades under least privilege instead of failing.**
  The tenant-wide snapshot needs the Administer Jira global permission
  (screens, schemes, workflows, field contexts); a token without it now
  gets the degraded check — createmeta only (Create issues + Browse
  projects) — which still verifies the insert-critical contract
  (declared issuetypes on the project, every declared field on the
  create screen) and reports everything admin-tier as "not verified"
  info, never as drift. A finding the token could not verify no longer
  reads as a 403 mid-run or as phantom errors.
- **`probe_rule_management` is now actually cached** (its docstring said
  so): one rule/summary probe per dialect instance instead of one per
  automation op.
- **New public dialect reads** used by the doctor: `server_info()`,
  `get_project(key)`, `my_global_permissions(keys)`,
  `my_project_permissions_by_key(key, keys)`.

## [0.23.0] - 2026-12-04

### Changed

- **`engine.check` reflects the tenant concurrently.** Startup check pays a
  whole-tenant snapshot, and reflection ran fully serial: fifteen
  independent listing stages awaited one after another, and inside most
  stages every per-entity sub-fetch (screen tabs and their fields,
  per-project roles and permission schemes, select-field contexts and
  options, per-scheme mappings/members/items, one GET per automation rule)
  awaited one after another too. On the follow-up report's tenant that
  measured 113-123 s; on a small tenant 96 s. The stage list now runs as
  one `asyncio.gather` and every per-entity fan-out inside the stages is
  concurrent, bounded by a new client-level in-flight limiter (default 8
  requests, `STINT_HTTP_MAX_CONCURRENCY` overrides) that releases its slot
  during 429/503 backoff sleeps — the existing `Retry-After`-honoring
  retry policy still governs rate limits, so the fan-out cannot multiply
  429 pressure past the bound. Measured on the small tenant
  (2026-12-04, `scripts/bench_reflect.py`): reflect 96 s -> 6.3 s,
  automation rules 10.0 s -> 1.9 s; 96 s -> 3.3 s at concurrency 16.
  Snapshot shapes are unchanged, so diff/autogenerate/apply behavior is
  identical. Scoping reflection to the declared projects (report section
  6, items 1-2) remains the next lever if busy tenants need more.

## [0.22.1] - 2026-12-04

### Fixed

- **The labels restore emitted a QUOTED smart value.** The Edit action's
  `advancedFields` value is a JSON-shaped string the rule runtime
  evaluates, so the `{{fieldChange.fromString.split(" ")
  .asJsonStringArray}}` template must be concatenated into it unquoted.
  0.22.0 serialized it with `json.dumps`, which quoted the smart value and
  made the field receive the literal string `"["CVE-1","CVE-2"]"` instead
  of the array `asJsonStringArray` renders. The generated form now matches
  the one verified restoring live on the second report's tenant
  (2026-12-04). Re-pin labels guards per tenant with
  `scripts/probe_text_labels_restore.py` — the no-op previously seen on
  the probe tenant may have been this quoting, but the form is still
  build-dependent.
- **The guard comment claimed the restore landed.** The comment read
  "Reverted an edit ... The previous value was put back by this rule"
  even when the Edit step was skipped or failed (fields off the Edit
  screen, actor permissions) — the comment fires regardless. It now reads
  "Attempted to revert an edit ...", pointing at the rule's audit log for
  whether the previous value was put back. A success-conditional comment
  (an if-block re-checking the field value) needs a component shape
  verified live first; tracked for a follow-up.
- **A schema file imported by path could not import sibling modules.**
  `load_schema_module("./schema_x.py")` executed the file without adding
  its directory to `sys.path`, so `from sibling import ...` inside it —
  wrapping a generated schema without editing it is a natural use —
  failed with `ModuleNotFoundError`, while the dotted form worked (it adds
  cwd). The file's directory now joins `sys.path`, making both forms
  behave the same.
- **`stint apply` (team-managed) had no `--allow-lockout`.** The
  team-managed path hardcoded `allow_lockout=False`, so an admin applying
  a guard on the service account's behalf (the rule API needs a Jira-admin
  token; the service account is the allowed writer but cannot call it)
  had no escape: the refusal is aimed at the authenticated operator, and
  no account was left able to apply. The flag now threads through to the
  guard lockout check the same way `stint revision` accepts it. Note what
  forcing it means: the guard will revert the admin's own edits to the
  guarded fields unless the admin is also an allowed writer.

## [0.22.0] - 2026-12-02

### Fixed

- **ControlFieldGuard data corruption on multi-field guards.** The
  generated rule was one Edit action with one SET per guarded field, every
  operation restoring `{{fieldChange.from}}` — but `fieldChange` carries
  only the FIRST changed field, so editing one guarded field overwrote
  every other guarded field with that change's old value. A guard is now
  one rule per guarded field: aliases `<guard>.<field>` (single-field
  guards keep the plain alias and name), rule names suffixed with the
  field. Verified live: one edit changing two guarded fields
  simultaneously fires both per-field rules, and each restores its own
  field to its own previous value in ~3s. Guards spanning several rules
  check their state entries per alias, and `stint
  validate`/`engine.check` reject a guard whose fields are off the bound
  Edit screen (the restore cannot run there).
- **Guard restore wiped text and labels fields.** `fieldChange.from` is
  EMPTY for string-backed fields (text, textarea, url, number, and the
  system summary/description) — a restore "SET field = from" wrote an
  empty value, wiped the field, and the rule reported success. Those
  fields now restore from `{{fieldChange.fromString}}`; id-backed fields
  (select, user, version, group) keep the raw `from`. The text round
  trip is verified live: a violating write restored to its previous
  value in ~3s.
- **The restore table is exhausted per field type.** Every Jira field
  type stint can guard — 17 writable custom types and the writable
  system fields — was probed AND round-tripped live (see
  `notes/automation_api_research.md` section 8): per-type value shapes
  (bare string / SMART object / LIST value / advancedFields), each
  verified to create and, where the build restores, to round-trip in
  ~3s. Number/date/datetime and the single version picker join the
  table with their verified forms (version restores via the split-
  of-fromString SMART object). Types whose restore is dead on the probe
  build (date/datetime, the multi-value pickers except multiversion,
  group, labels, fixVersions/components) generate their only accepted
  form and are documented as build-dependent — pin per tenant with
  `scripts/probe_field_type_matrix.py`. `MultiGroupField.searcher_key`
  was also wrong (`multiselectsearcher` → `grouppickersearcher`) and
  field creation for multi-group pickers failed before the fix.
- **Guard restore rejected for text, labels, and system fields.** The
  value shape the rule API accepts depends on the field type (probed
  live on 2026-11-30/12-01 and again 2026-12-01): string-backed fields
  take a **bare string** value with `fieldType` kept (the SMART object
  is rejected there with the generic type-mismatch 400); system fields
  always need `fieldType` set to their own id (its absence answers 500);
  array-typed fields (multiselect/checkboxes/user-group-version pickers,
  fixVersions, components) accept only a LIST value. Labels never
  restore through an operation — every operation form is rejected at
  create or silently dead at runtime — so labels restore through the
  Edit action's advancedFields
  (`{{fieldChange.fromString.split(" ").asJsonStringArray}}`), the only
  form accepted everywhere. That form is build-dependent: it restored
  live on the second report's tenant and silently no-ops on the probe
  tenant, so a labels guard must be pinned per tenant with
  `scripts/probe_text_labels_restore.py` before it is trusted (no form
  corrupts the field). The live acceptance gate for the shapes is
  `scripts/live_gate_022.py`.
- **Expired API token read as "No Jira user found for email ...".** An
  expired/revoked token makes Jira Cloud run requests anonymously instead
  of 401-ing, so user searches return `[]` and the error blamed the
  address. An empty search now probes `GET /myself`; a 401 or an
  identity-less answer fails with "credentials rejected (token expired or
  revoked?)" before any resolution.
- **4xx error messages hid the rejected field pointer.** Jira's error
  bodies carry per-field pointers (`{"errors": [{"title": ..., "field":
  "component:..."}]}`) that the 200-character message cut swallowed — the
  report needed a wrapper printing `TransportError.body` to find which
  component a 400 named. Error messages now extract and print the
  pointers (the full body stays on the exception unchanged).
- **The rule diff ignored a declared actor change** (the payload
  normalizer drops `actor`, the ops own it): changing a declared guard's
  actor produced "no changes" and only a hand-written migration could
  re-send it. The diff now compares the declared actor (resolved through
  member params) against the reflected `actor.actor` accountId and emits
  an update on drift. An undeclared actor (the A4J app account) is not
  resolvable offline and stays out of the comparison.
- **Latency quoted two ways**: the guard's "select restore lands in
  ~58s" comment (a one-off measurement) contradicted the "~2s per revert"
  the changelog and live gate report; comments now all say ~2s.

### Changed

- **Control fields come from the guards when guards exist.** Once guard
  fields sit on the Edit screen (the only restorable arrangement), the
  create/view-minus-edit derivation finds nothing: `audit_control_fields`
  and `engine.check` now take the guarded space from the declared guards'
  explicit `fields` (the union) and fall back to the screen derivation
  only for projects without explicit guards. The cosmetic-lock warning
  still keys on the screen derivation — it is about the screens.
- **The allowed-writer check verifies ProjectRole membership.** A guard
  whose `allowed_writers` is a ProjectRole always needed
  `--allow-lockout`, even when the authenticated account was in that
  role. When a bound project's id is resolvable from state, the check
  evaluates role membership; the error names the limitation when roles
  cannot be verified yet.
- **Autogenerate emits screen-field adds.** Declared fields missing from
  a reflected screen now emit `add_screen_tab_field` (adds only — moving
  a guarded field onto an existing Edit screen no longer needs a
  hand-written migration; the warning covers removals, which no op emits).

## [0.21.0] - 2026-11-27

### Added

- **Automation rule schemes on team-managed projects.** The rules are
  tenant objects scoped by project id — nothing in the rule-management
  API cares about project style — so `Project.__automation_rule_scheme__`
  now binds on team-managed projects and the TMP apply path
  (`stint apply --dialect jira_cloud_tmp`) reconciles the bound rules
  with the same context-free cores the company-managed ops use (adopt by
  name, idempotent payload diff via the recorded refs, scope ARIs from
  the project id, delete behind `--allow-delete`). Two team-managed
  requirements enforced at declaration: the guard declares `fields=`
  explicitly (no screens to derive control fields from) and
  `allowed_writers` are users/groups (no classic project roles). The
  team-managed example (`examples/team_managed/vuln_management.py`) wires
  the guard end to end.
- **Automation rule schemes** (sections 1-2 of the automation-rules
  request). Declare `AutomationRule` (payload from a `GET rule/{uuid}`
  export with tenant ids replaced by `{{stint.<kind>.<name>}}` references,
  substituted at apply time — customfield ids from state, emails to
  accountIds, role/group names to ids — and `refs` failing validation on
  an unknown name) and `AutomationRuleScheme` with
  `Project.__automation_rule_scheme__`. Rules reflect via the rule-management
  API (`GET rule/summary` + `GET rule/{uuid}` on
  `api.atlassian.com/automation/public/jira/{cloudId}/rest/v1`; cloudId
  resolved once via `/_edge/tenant_info` and kept in state), match
  declared rules by uuid from state or by exact name on first adoption,
  and diff a normalized payload (server-generated ids, timestamps, tags,
  and billing metadata dropped) so a re-run with no schema change reports
  no changes. Ops: create (`POST rule`), update (`PUT rule/{uuid}`),
  enable/disable (`PUT rule/{uuid}/state`), scope (`PUT
  rule/{uuid}/rule-scope`; a scheme bound to several projects produces one
  multi-project scope, not copies), and delete behind `--allow-delete`
  (disable first). Undeclared rules are left unmanaged. The API needs an
  API token (Forge/OAuth cannot call it) and an administrator-level
  account — stint probes with a read and fails before writing anything on
  a 403.
- **ControlFieldGuard** (section 2): the detect-and-revert rule generated
  from the schema — trigger "Field value changed" on exactly the guarded
  fields (default: the control fields derived from the bound project's
  screens, create/view minus edit) filtered to edit operations, the native
  user condition (initiator not among the allowed users/groups/project
  roles, "Allow rule trigger" off), then one Edit issue action with one
  SET operation per guarded field restoring the raw previous value — a
  SMART-typed value with the field referenced by id (verified live at ~2s
  per revert; the NAME reference the Automation UI writes is ambiguous
  on tenants with duplicate field names, and the advancedFields form
  saves but the action silently never executes on this build) — with
  notifications off, then an optional comment.
  Cross-cutting rule enforced: the authenticated service account must be
  among `allowed_writers` (`stint validate`
  flags it; the ops refuse to apply a guard that would revert the
  service's own writes; `--allow-lockout` forces it). The rule's actor is
  always allowed. The generated shapes are verified against a live tenant
  (create → echo → update → revert → delete; see
  `notes/automation_api_research.md`): the trigger carries `fieldChange`
  (the `changelog` smart value is empty on this trigger — measured), and
  an edit that changes two guarded fields at once restores only the first
  (the trigger's own limit).

### Changed

- **`engine.check` splits the cosmetic-lock warning by guard coverage**
  (section 3): control fields covered by an enabled guard report as info
  naming the rule; drift (guard disabled in Jira, its fields no longer
  matching the derived control fields, or its allow-list no longer
  including the authenticated account) warns; uncovered fields keep the
  original warning. `CheckReport` gains `infos`, printed by
  `stint check` without affecting the exit code.
- **`engine.audit_control_fields` accepts a declared guard** as the
  source of `allowed_writers` (one shared allow-list with the check, via
  `stint.audit.allowed_writer_checker`: users, group membership, project
  role membership) and classifies each out-of-band write as **reverted**
  (a later changelog entry restored the value — the guard's signature) or
  **unreverted**. `raise_for_writes()` now alerts on the unreverted
  writes only; reverted ones stay visible on the report. Plain-string
  `allowed_writers` keeps its previous semantics.

## [0.20.0] - 2026-11-24

### Added

- **Workflows and workflow schemes** (feature 3 of the permissions-workflow
  request, all phases). Declare `Status`/`Transition`/`Workflow`/
  `WorkflowScheme` with `Project.__workflow_scheme__`; stint reflects
  tenant workflows/statuses/schemes and each project's binding
  (`GET /workflows/search`, `GET /workflowscheme`,
  `GET /workflowscheme/project`), diffs greenfield creates, non-destructive
  adoption, and declarative updates that preserve undeclared statuses and
  transitions, and applies them via the current bulk APIs
  (`POST /workflows/create`, `POST /workflows/update`, classic
  workflow-scheme endpoints). Transition `restrict_to` holders
  (`ProjectRole`/`Group`/`User`/`Permission`) compile to the aggregate
  `system:restrict-issue-transition` rule with apply-time
  role-id/group-id/accountId resolution.
- **Status mappings for live scheme switches** (phase 3): rebinding an
  existing project runs `POST /workflowscheme/project/switch` as an async
  task, polled to completion. stint reads Jira's required-mappings API
  first and refuses to guess: statuses that would be stranded require an
  explicit `status_mappings={"Old": "New"}` entry in the migration before
  anything is written. Empty projects use the synchronous associate path.
- **Transition lockout guard**: plan time (`engine.check`) and apply time
  (`op.update_workflow`, `op.set_project_workflow_scheme`) evaluate which
  transitions the authenticated account provably loses — roles via its
  project memberships, groups via group-id resolution, permissions via
  `/mypermissions` — and refuse when a service account's transitions would
  break. Escape with `--allow-lockout`, like every other guard.
- `stint validate` cross-checks workflow `ProjectRole` restrict holders
  against declared `__roles__`; `engine.check` reports workflow
  status/transition/binding drift.
- Worked example `examples/company_managed/workflow.py` and a Workflows
  section in the schema guide.

### Fixed

- `engine.check`'s cosmetic-lock rule no longer flags immutable
  system fields (`Created`, `Updated`) as control fields — Jira refuses
  writes to them for every caller regardless of `EDIT_ISSUES`, so they can
  never be cosmetic-lock candidates (found during live-tenant verification;
  #63).

## [0.19.0] - 2026-11-24

0.19.0 was never tagged or published as a GitHub release. There is no `v0.19.0` tag. The notes below shipped in 0.20.0.

### Added

- **Control-field audit**: the restricted-Edit-screen pattern is a UI guard
  only — since the override-screen-security deprecation, fields off the Edit
  screen are still editable through the REST API (JRACLOUD-98054), and Rovo
  exposes that to every licensed user. Two new read-only surfaces close the
  loop: `engine.check` warns when a declared Edit screen excludes control
  fields while the live permission scheme grants `EDIT_ISSUES` (the
  "cosmetic lock" combination, naming the exact holders), and
  `engine.audit_control_fields` derives the declared control fields
  (create/view-screen fields the Edit screen omits), scans changelog entries
  since a bound, and reports every writer outside an allow-list. The
  behavior is pinned in the new
  [Locking guide](docs/guides/locking.md) section, with
  `scripts/verify_screen_lock.py` to verify it on your own tenant with two
  identities.

- **Project role actors**: declare role memberships on a Project with
  `__roles__ = {"Administrators": [User("svc@example.com")], "Viewers":
  [Group("all-staff")]}`. stint reflects each declared role's live actors
  (`GET /project/{id}/role` + per-role detail), diffs membership into
  `op.add_project_role_actor` / `op.remove_project_role_actor` ops, and
  records resolved actors in the state file so re-runs stay idempotent after
  email → accountId resolution. Removals are destructive and gated behind
  `--allow-delete`; roles that are not declared are left unmanaged, so
  adopting stint on an existing project never wipes its memberships. This is
  the general form of `__lead_role__` (which stays supported; declaring the
  same role in both raises a configuration error).
- **Permission schemes**: declare a `PermissionScheme(alias, name, grants,
  copy_from)` with holder types `ProjectRole`, `Group`, `User`,
  `ApplicationRole`, `Reporter`, `Assignee`, `ProjectLead`, bind it with
  `Project.__permission_scheme__`, and stint reflects all tenant schemes
  (`GET /permissionscheme?expand=permissions`) and each project's binding,
  diffs into create-scheme / add-grant / remove-grant / rebind ops, and
  associates with `PUT /project/{key}/permissionscheme`. Declared grants are
  always managed; with `copy_from` inherited grants are unmanaged (reported
  by `engine.check`), without it the scheme is exactly what is declared and
  undeclared live grants are removed behind `--allow-delete`. `stint
  validate` rejects unknown permission keys and cross-checks `ProjectRole`
  holders against the project's declared `__roles__`.
- **Lockout guard**: never lock out the owning account. Plan time,
  `stint revision --autogenerate` simulates every planned role-actor and
  grant removal against the authenticated account's verifiable memberships
  (its project roles from reflection, its groups from the user API) and the
  surviving permission-scheme grants, and refuses to write the migration
  when the account would lose `BROWSE_PROJECTS`/`ADMINISTER_PROJECTS` (role
  removals) or additionally `EDIT_ISSUES`/`TRANSITION_ISSUES`/`CREATE_ISSUES`
  (grant removals). Apply time, the remove ops run the same evaluation
  against live data. Escape with `--allow-lockout` (baked into the rendered
  migration) or `allow_lockout=True` on the ops; override the required set
  with `--required-permissions`. Conservative by design: per-issue holders
  (`reporter`, `assignee`) never count as evidence of retention.
- `engine.check` now reports project-role and permission-scheme drift:
  declared roles missing from the project, declared actors missing from a
  live role, grant/binding drift against the declared `PermissionScheme`.
- `stint lockout` evaluation lives in `stint.lockout` (pure, reusable);
  dialect surface grew the guard fact reads (`myself`, user groups,
  project-role memberships, project permissions) plus the permission-scheme
  and role-actor write endpoints.
- New guide: [Lock it for users, not for the service](docs/guides/locking.md),
  plus worked example `examples/company_managed/permission_scheme.py`.

## [0.18.1] - 2026-11-23

### Fixed

- `session.link()` created issue links in the reverse direction: Jira's
  `POST /issueLink` gives the issue under `inwardIssue` the link type's
  *outward* description, so the old body made `link(A, B, "Blocks")` create
  "B blocks A" instead of "A blocks B" — silently inverted dependencies for
  sync loops that re-derive links every pass. The keys are swapped and the
  idempotency pre-check now matches what the create actually stores; a
  round-trip test pins `links(A)` to `direction="outward"`.
- Declared `TextAreaField` custom fields are written as an Atlassian Document
  on Jira Cloud (via `adf.wrap_plain_text`, raw ADF dicts pass through) the
  same way the system `description` already was: Cloud v3 answers 400
  "Operation value must be an Atlassian Document" for a bare string, on both
  insert and update. Hydration renders the stored ADF back to plain text so
  read-modify-write doesn't flap the field dirty. v2 / Data Center keeps
  plain strings.
- `engine.check` sent `expand=fields` on the createmeta GET, an expand Jira
  does not honor: it returns the issue types without their fields, so every
  declared system and custom field was reported "not on the create screen"
  while inserts setting those fields succeeded. Now
  `expand=projects.issuetypes.fields`.
- `session.changelog` never mapped custom fields back to their declared
  aliases on Jira Cloud: changelog items carry the display name in `field`
  ("Severity") and the id in `fieldId` ("customfield_NNNNN"), and only `field`
  was looked up. `fieldId` is now the primary lookup, with `field` kept for
  system fields, unknown ids and payloads that carry the raw id there.

## [0.18.0] - 2026-11-23

### Added

- Data plane: changelog / history reads
  ([#51](https://github.com/curtis-turner/stint/issues/51), lower priority).
  `session.changelog(issue)` paginates the changelog endpoint and yields
  `ChangeItem(created, author, field, from_value, to_value)` per changed
  field per event. Custom field ids map back to their declared aliases via
  the state file (`customfield_10044` -> `bug_severity`) where known, so
  audit and migration exports speak the schema's language;
  `from_value`/`to_value` prefer the human-readable strings Jira records,
  and a freshly-set value has `from_value=None`.

## [0.17.0] - 2026-11-23

### Added

- Runtime schema check ([#50](https://github.com/curtis-turner/stint/issues/50)):
  `engine.check(Project, state)` is the read-only call a running service
  makes at startup — one reflect plus one createmeta GET, compared against
  the declared project. Errors (missing field or option, issuetype gone or
  not on the project, field not on the create screen, alias not in state)
  are separated from warnings (extra options, renamed names/descriptions);
  `report.raise_for_errors()` raises a `ConfigurationError` naming every
  problem. Also exposed as `stint check --schema ... --state ...` with a
  non-zero exit on errors.

## [0.16.0] - 2026-11-23

### Added

- Data plane: email-to-user resolution for user fields
  ([#49](https://github.com/curtis-turner/stint/issues/49)). On commit,
  email values in user-typed fields (`assignee`, `reporter`, `creator`,
  custom `UserField`/`MultiUserField` attributes) resolve to platform user
  ids through the same user-search resolver the schema plane uses — one
  lookup per email per engine, cached. An email matching no active user, or
  several without an exact match, fails that issue's commit with an error
  naming the field and email (never silently dropped); the instance carries
  the resolved accountId after the write, so read-modify-write comparisons
  don't flap.

### Changed

- `resolve_lead` now delegates to the shared `_resolve_user_id` core
  (same behavior, neutral error wording); the new data-plane
  `resolve_user` uses the same rules and cache.

## [0.15.0] - 2026-11-23

### Added

- Data plane: issue links ([#48](https://github.com/curtis-turner/stint/issues/48)).
  `session.link(source, target, link_type="Blocks")` POSTs `/issueLink` with
  `source` as the outward subject and `target` as the inward object; link
  types are addressed by name and stint resolves the direction bookkeeping.
  Creating a link that already exists (same type, direction, pair) is a
  no-op — pre-checked from `fields.issuelinks` before the request, with a
  duplicate race tolerated server-side — so sync loops can re-derive
  dependencies every pass. `session.links(issue)` parses `fields.issuelinks`
  in one GET into `IssueLink(id, type, direction, other_key)`;
  `session.unlink(link_id)` deletes by id. Self-links fail locally, before
  any request.

## [0.14.0] - 2026-11-23

### Added

- Data plane: attachments
  ([#47](https://github.com/curtis-turner/stint/issues/47)). `session.attach(issue, path_or_bytes, filename=...)` uploads multipart with the required `X-Atlassian-Token: no-check` header; size limits and server errors surface as `StintError` subclasses. `session.attachments(issue)` lists in one GET (`fields=attachment`, no per-file request); `session.download_attachment(id)` returns bytes, following the CDN redirect the content endpoint may serve; `session.delete_attachment(id)` deletes. `session.replace_attachment(issue, file, filename=...)` offers the regenerated-export pattern: delete same-named attachments, then upload the new one.

## [0.13.0] - 2026-11-23

### Added

- Data plane: comments ([#46](https://github.com/curtis-turner/stint/issues/46)).
  `session.add_comment(issue, body)` wraps plain text in ADF on Cloud
  (reusing `stint.query.adf`) and sends raw ADF dicts untouched; returns a
  `Comment(id, author, created, body_text)`. `session.comments(issue)`
  paginates the comment endpoint and renders every body to plain text, so a
  sync loop can read first and post only when the message is not already
  there. `session.delete_comment(issue, comment_id)` deletes by id. All
  three accept a hydrated instance or a bare issue key.

## [0.12.0] - 2026-11-23

### Added

- Data plane: workflow transitions
  ([#44](https://github.com/curtis-turner/stint/issues/44)). `session.transition(issue, to_status=..., transition_id=..., resolution=..., fields=...)` addresses the destination by target status name (case-insensitive) or raw transition id, with `resolution` and transition-screen fields riding in the same POST. Moving an issue to its current status is a no-op, keeping sync loops idempotent; no reachable transition raises `TransitionError` naming the statuses that ARE reachable. `session.available_transitions(issue)` returns `(id, name, to_status)` triples. Models can declare the read-only `status_category` attribute (`"new"` / `"indeterminate"` / `"done"`), hydrated from the status payload and refused by the payload builder; after a transition a hydrated instance's status fields refresh in place with the dirty-tracking baseline adjusted, so a later `commit()` does not PUT the old status back.

## [0.11.0] - 2026-11-23

### Added

- Data plane: `parent` and `duedate` as typed system fields on issue models
  ([#45](https://github.com/curtis-turner/stint/issues/45)). `duedate:
  date | None` round-trips via the existing system-field passthrough (sent as
  `YYYY-MM-DD`, `null` clears it on update). `parent: str | None` is sent as
  `{"key": ...}` and hydrated back as the parent issue key, on create and on
  update. Sub-task models declare `__subtask__ = True`, which refuses a
  parentless insert with a clear error before the request is sent. The
  generic system-field passthrough is now documented
  (`docs/guides/querying.md`).

## [0.10.0] - 2026-11-22

### Fixed

- Field Schemes (v2): merging a FieldConfigurationScheme onto a project's
  scheme no longer fails on the ghost field rows Jira seeds into brand-new
  schemes (associations to custom fields the tenant has since deleted, plus
  `dataclassification`). Rows whose `fieldId` the field registry doesn't
  know are filtered out of scheme reads, and association PUTs drop the ids
  Jira per-item-reports as "doesn't exist" and retry instead of rejecting
  the whole batch.
- Field Schemes (v2): the FCS merge's required-flag PUT no longer aborts the
  migration on fields whose required flag Jira won't change (`created`,
  `updated`, `status`, `summary`, ...). The endpoint fails the whole request
  when any field is immutable; the denied fields are now dropped from the
  parsed per-item error body and the remainder re-sent, instead of applying
  the tolerance only to single-field requests.
- HTTP error bodies are no longer truncated to 200 characters inside the
  exception. `TransportError` now carries the full response body as
  `.body`; the human-readable message keeps its truncation, but stint's own
  error classifiers (tolerable parameter denials, retired-field-configuration,
  duplicate security-level member) parse `.body`, so a long multi-item
  response no longer becomes unparseable JSON and a tolerable error no
  longer surfaces as a failure.
- Re-running a partially applied migration no longer fails on the first
  screen field the previous run added: `add_screen_tab_field` treats Jira's
  "The field with id X already exists on the screen." 400 as done, so
  `upgrade` resumes where it left off.
- Re-running a migration whose `create_field_configuration_scheme` failed
  at the mappings PUT no longer silently skips the mappings: the
  existing-scheme path re-applies the (idempotent) mappings PUT instead of
  reporting success with the project's field scheme unpopulated.
- `create_project` now optionally adds the lead to a project role
  (`Project.__lead_role__`, e.g. `__lead_role__ = "Browse"`). `POST
  /project` grants the lead no role, so tenants whose default permission
  scheme grants `BROWSE_PROJECTS` only through project roles left the lead
  unable to see the project they own — Jira's own UI flow adds the creator
  to a role; the REST create does not.
- `revision --autogenerate` no longer warns that declared system fields
  (Summary, Description, Assignee, Reporter, Created, Updated) are "not on
  the reflected screen" / missing from a field configuration on every run:
  the drift helpers now normalize non-state field references the same way
  the ops write them.
- Pagination no longer yields duplicate rows when a lagging Jira endpoint
  serves the previous page under the next `startAt` (observed on `/screens`
  and `/config/fieldschemes/{id}/fields`, where reflection made about twice
  the per-screen `/tabs` calls): consecutive page overlap is detected and
  dropped. The "skipped team-managed synthetic screens" warning is now a
  count plus the first few names instead of one line listing every screen.

## [0.9.0] - 2026-11-22

### Fixed

- `stint apply` (jira_cloud_tmp) no longer strips GLOBAL-scope custom fields
  (Team, Start date, Sprint, tenant-wide fields) from existing work-type
  layouts. A TMP schema cannot declare a GLOBAL field, so the old kept-items
  filter dropped them on every full-replacement layout write, and the drift
  check then saw them as undeclared on every run — the plan never converged
  and a real apply broke live workflows. GLOBAL custom items are now
  unmanaged, like system fields: kept in place on write, ignored by the
  layout drift check.
- `stint stamp --dialect jira_cloud_tmp` now populates `tmp_projects` in the
  state file (fields matched by name and type, work types by name), which is
  the only state `stint apply` reads. It previously ran the company-managed
  stamp algorithm: matched fields landed in tables the TMP apply never
  consults, work types came back unmatched, and a CMP issue-type scheme was
  synthesized. `--url jira_cloud_tmp+…` also resolves the dialect from the
  prefix now, matching `reflect`/`apply`.
- `stint apply` (jira_cloud_tmp) can now manage project-scoped fields that
  sit on no work-type layout. A module-level `CustomField` no `IssueType`
  references is included in the desired state (created or adopted, and
  deletable with `--allow-delete`) without first being put on a layout;
  its layout membership stays unmanaged.
- `stint revision --autogenerate` no longer omits security-scheme level
  members from a new scheme's first migration. The create emitted levels
  only; the first `upgrade` then left the project's default level with no
  members, hiding every new issue from everyone (including the creating
  token) until a second revision/upgrade. Declared members now ride along
  as `add_issue_security_level_member` ops, phase-ordered after the scheme
  create and before the project binding.

## [0.8.0] - 2026-11-06

### Changed

- **Broke: swapped HTTP client from `httpx` to `httpx2`**. httpx2 is
  Pydantic's maintained continuation of httpx (same public API); requires
  Python 3.11+ (stint's floor moves to >=3.11 accordingly). `Auth`
  implementations that return an `httpx.Auth` via `to_httpx_auth()` now
  return `httpx2.Auth`; `exceptions.TransportError` wraps `httpx2.RequestError`.
  Because httpx2 verifies TLS against the OS trust store via `truststore`
  instead of httpx's bundled certifi roots, corporate-proxy users may observe
  different CA behavior; `verify_ssl` passthrough is unchanged.
- Test suite mocks httpx2 with the `pytest-httpx2` plugin, which registers a
  native `httpcore2` mocker with respx (respx 0.23 has no httpx2 support of
  its own). When respx ships native httpx2 support, the conftest bridge can
  be retired.

### Internal

- CI matrix now covers Python 3.11–3.15; the floors job resolves every
  direct dependency minimum on 3.11. To keep that honest the dev floor is
  `respx>=0.23.1`: 0.21.1 predates the mocker-registry shape the
  pytest-httpx2 bridge relies on (236 failures at minimums; 612 passing at
  0.23.1).
- Loggers renamed by the httpx2 switch: `httpx` → `httpx2`,
  `httpcore.*` → `httpcore2.*` (stint configures neither today).
- Default User-Agent preserved as `stint/<version>` (httpx2's own rename to
  `python-httpx2/...` never shows on the wire).
- `ty` is pinned `>=0.0.55,<0.0.99`: 0.0.99 regresses TypeVar inference for
  forward-referenced bounds (flags `stint/query/sync.py`'s passing
  `AsyncSession.get` call as `Never`); unpin once fixed upstream.

## [0.7.1] - 2026-11-01

### Fixed

- `stint reflect` (and YAML/JSON printing of any snapshot) no longer crashes
  with `TypeError: cannot pickle 'mappingproxy' object`: snapshots freeze
  mapping fields as `MappingProxyType`, which `dataclasses.asdict` cannot
  deepcopy; the serializer now decodes dataclasses field-by-field.
- `stint revision --autogenerate` no longer re-emits
  `update_custom_field(searcher_key=...)` on every run. `GET /field/search`
  only returns `searcherKey` when the request lists it under `expand`, so
  reflection saw every field with an empty searcher and diffed each declared
  searcher as phantom drift — even though Jira was in sync. The reflect
  request now sends `expand=searcherKey`, and my earlier PUTs had actually
  applied correctly all along.

- `stint revision --autogenerate` no longer re-emits
  `add_issue_security_level_member` for user members declared as emails on
  every run (and `stint upgrade` no longer then dies with Jira's
  `"Issue security scheme level member with the type user already exists."`
  400). The diff compared the declared email against recorded/reflect
  *accountIds*, which never match. `revision` now resolves member emails
  through the user-search API while the engine is open and passes the map to
  `diff(member_params=...)`; the op resolves before its idempotency check so
  an email-declared re-run stops before the wire; and the dialect treats
  Jira's exact duplicate-member 400 as the member being present instead of
  aborting upgrades that mixed fresh and existing members.
- Reflection of security-level members now paginates the
  `/issuesecurityschemes/level/member` endpoint (a single page silently
  truncated and generated phantom member adds past the cut), falls back to
  that endpoint when a scheme GET carries inline `"members": []`, and keys
  member entries without an `id` synthetically instead of collapsing them
  into one entry.

## [0.7.0] - 2026-11-01

### Added

- Issue security schemes are now schema-plane objects end to end:
  `SecurityLevel` (with `members=[SecurityLevelMember(...)]`), `SecurityMember`,
  and `SecurityScheme` declarations register with the schema, reflect with
  levels *and* holder-parametrized members (the list endpoint omits levels,
  so reflect follows up with the per-scheme GET and the level-member
  endpoint), and diff into `CreateIssueSecurityScheme` / `AddSecurityLevel` /
  `AddSecurityLevelMember` / `SetDefaultSecurityLevel` /
  `ClearDefaultSecurityLevel` / `SetProjectIssueSecurityScheme` ops. The
  state file tracks each scheme's `level_ids`, `default_level_id` and the
  *resolved* `member_values` (accountIds, not emails) so applied members stay
  idempotent across email→accountId resolution.
- `default_level=None` clears a scheme's live default
  (`op.clear_default_issue_security_level`, `PUT
  /issuesecurityschemes/level/default` with `defaultLevelId: null`). Before
  this the diff bailed out on a `None` desired default, so a default set
  earlier could never be unset.
- `AsyncSession.get(Model, key, fresh=True)` bypasses the identity map and
  refreshes the cached instance in place. Default `get()` still serves the
  cache, including instances just inserted.
- Runnable end-to-end ORM example:
  `examples/company_managed/create_and_query_issues.py` (insert → fresh
  read-back → JQL query → dirty update → delete, with `--keep`). The old
  `platform.py` example is renamed `platform_schema.py` so the module no
  longer shadows the stdlib `platform` for CLI imports that `sys.path`-load
  the file; `security_scheme.py` demonstrates the security-scheme feature
  alongside the data plane.

### Fixed

- Custom fields created via `op.create_custom_field` now carry Jira's
  `searcherKey`: every `_FieldType` declares the searcher its type needs
  (select → multiselectsearcher, text → textsearcher, …). Omitting it
  creates a field with search template None — writes and reads work, but
  every JQL clause on the field fails with "Your query couldn't be
  processed" (live tenant, 2026-11). Reflection carries `searcherKey` into
  `CustomFieldSnapshot`, and autogenerate repairs existing fields missing
  it with `op.update_custom_field(..., searcher_key=...)`.
- `POST /field`'s response carries no description, so the create op applies
  it with a follow-up `PUT` — previously the snapshot drifted from the
  declaration on the first apply (and select-style reflects rebuilt the
  snapshot without it).
- `reporter` is stripped from insert payloads (Jira fills it from the
  caller's identity and 400s on an explicit value) while staying
  settable on updates (`PUT`) and hydrated (as an accountId) on reads.
- Company-managed `create_project` now defaults Cloud CMP creates to the
  `gh-kanban-template` (Jira silently fell back to a *team-managed*
  template otherwise, and that project ignores its assigned schemes), and
  rejects a template whose style contradicts the declared `style` before
  the project is created in the wrong shape.
- `PUT /field`'s `parameters` errors list per-item "Field 'summary'
  cannot have required changed" as a tolerated no-op instead of failing
  the whole field-scheme item set (live tenant, 2026-11).

### Fixed

- `paginate()` no longer spin-detects only `startAt`-based pagination (L1):
  cursor-paginated responses carrying a `nextPage` URL are followed
  verbatim (with a self-referential-cursor guard), and a server that clamps
  an out-of-range `startAt` echo now terminates iteration instead of
  raising mid-reflect (L4). The docstring matches the implementation.
- `_default_context_id` prefers the context marked `isGlobalContext: true`
  (L2) — the API does not order the default context first, so option
  add/delete could target a scoped context.
- `update_issue_security_scheme` with no changes no longer PUTs an empty
  body (L3) — Jira rejects `{}` with a 400, turning a no-op apply into a
  spurious failure.
- `PartialCommitError` no longer masks its construction with an IndexError
  when there are no failures (L5).
- The default HTTP `User-Agent` tracks the installed version
  (`stint/<__version__>`) instead of the hardcoded `stint/0.1` (L8),
  overridable via the `user_agent` argument.
- HTTP error messages name the endpoint but no longer echo the query
  string (L7) — e.g. the user email passed to account search as `?query=`.
- A dialect/engine construction failure now closes the freshly opened
  httpx pool synchronously instead of leaking it until GC (L9).
- `Session.limit(0)` makes no HTTP call and returns `[]`; `limit(n)` page
  size is clamped to Jira's documented 100 (L10).
- JQL string literals escape `\n`/`\r`/`\t` (L11): multi-line values no
  longer produce an opaque 400.
- Snapshot dict fields (`CustomFieldSnapshot.options`,
  `ScreenSchemeSnapshot.mappings`, `FieldConfigurationSnapshot.items`) are
  read-only views so the `frozen=True` promise is real (L17); dict-typed
  state file data is untouched.
- Schema module loading: same-stem files in different directories no
  longer share one synthetic module slot (L18), and re-executing a schema
  module replaces its own registrations instead of raising `Duplicate ...
  alias` — same-alias declarations from distinct modules still raise.
- `stint revision --autogenerate` re-checks the migration graph's head
  after the (slow) network reflect (L19): two racing runs can no longer
  both parent to the same head and leave a branched graph.
- `stint stamp` now skips ambiguous display names with a `skipped`
  report naming every candidate id (L20) instead of silently binding an
  arbitrary Jira duplicate.
- Missed-drift gaps now surface as warnings instead of "no changes
  detected" (L21): declared screen fields absent from the reflected
  screen, declared FC items (with required/hidden flags) drifting from the
  reflected configuration; custom-field and project descriptions are now
  reflected and diffed (existing project description changes emit
  `op.update_project(description=...)`).
- `stint history` renders merge migrations' tuple parents as truncated IDs
  (L16) instead of printing a sliced tuple.
- `upgrade --to <current revision>` is an alembic-style no-op and
  `downgrade --to <current>` likewise; an unreachable `--to` target raises
  `MigrationGraphError` instead of a bare `ValueError` (L15).
- The env-config `verify_ssl` key must be a real YAML boolean; a quoted
  `"no"`/`"false"` string used to silently disable nothing (L23). The
  dead argparse-era `apply_env_defaults` helper is removed.
- TMP: `_find_template_remote` re-raises unexpected errors (dead token,
  5xx) instead of degrading the run to a synthesized template item (L25);
  a rename earlier in the same apply run is patched into the subsequent
  `SetLayout` write, so the server no longer echoes back the stale field
  name (L26); `resolve_project` raises on a missing uuid instead of
  failing later with an opaque 400 from `create_worktype` (L28); and
  `stint/dialects/base.py` no longer claims `BaseDialect` covers
  team-managed projects (L29).
- The public `stint` surface exports the `SecurityLevel`,
  `SecurityLevelMember`, `SecurityScheme` declaration aliases and their
  snapshot types via `__all__` (L14).

### Known behavior (documented, not a bug)

- TMP `SetLayout` is a full-replacement PUT with no version/etag
  precondition (L30): UI edits to a work type's layout between an apply's
  reflect and its write (a window that includes the interactive
  confirmation prompt) will be overwritten. This is inherent to the
  declarative model.

### Fixed

- `StateLock` release is ownership-verified (H3 residue): `release()`
  confirms the on-disk `<state>.lock` is still the file this process
  created (device/inode match of the retained `O_EXCL` fd) before
  unlinking. The stale-lock workflow — an operator deletes a stale lock
  and a new holder acquires — can no longer be broken by the old holder's
  late release deleting the new holder's lock. A failed write in
  `acquire()` also removes the fresh empty lock file instead of stranding
  a permanent lockout, and the lock body carries a `token=` ownership
  line for diagnostics.

- `DeleteProject` no longer shares an apply phase with
  `DeleteIssueTypeScheme` (M4): the alphabetical tie-break could order a
  generated migration to delete an issuetype scheme before the project
  still bound to it, which Jira rejects. Projects now delete first
  (phase 79, before all scheme deletes) in both hand-run and generated
  migrations.
- `-m` messages containing triple quotes or a trailing backslash no
  longer produce unloadable migration files (M2): all three generated
  renderers sanitize the message before embedding it in the file's
  docstring (backslash then 3+-quote runs escaped, value round-trips).
  One malformed docstring previously broke loader-side
  upgrade/downgrade/history/revision for the whole migrations directory.
- An unknown custom-field type no longer emits runtime-broken code (M3):
  the generated migration keeps the `op.create_custom_field` as a comment
  and raises a `StintError` naming alias and type id at apply, instead of
  an opaque `AttributeError` on a string. The supported-type map is
  discovered from `stint.fields`, so a newly added field type can no
  longer silently drop out of it.
- Scoped (`--schema`) autogenerate no longer drops declared-but-unreferenced
  Screens and CustomFields (M5): a loose declaration registered by the
  schema module stays in the desired snapshot instead of being scoped out
  and reported as a permanent orphan (and deleted under `--allow-delete`).
  Sibling-module declarations still cannot leak — the registry now records
  each declaration's defining module and scoping matches it.
- A cyclic revision graph now fails loudly instead of looking in-sync (M6):
  `upgrade`/`history`/`current` raise `MigrationGraphError` when the graph
  has no heads (only a revision cycle produces that), instead of silently
  walking nothing. An empty migrations directory remains a no-op.
- The state file's `jira_url` no longer records a dialect prefix (M9):
  `upgrade`/`downgrade`/`stamp`/`revision` now record the base URL the way
  `apply` always has, so state files agree across commands and deep links
  built from `jira_url` stay valid.
- State files are validated against the resolved connection (M7):
  `upgrade`/`downgrade`/`apply`/`stamp`/`revision` refuse to run when the
  loaded state file records a different `env` or `jira_url` than the
  connection resolves to — previously a prod state file pointed at a dev
  env (or a typo'd `--url`) migrated the wrong tenant using the other
  tenant's id mappings. URL comparison tolerates dialect prefixes and
  trailing slashes so pre-existing files keep working.
- Corrupt or incomplete state files raise `StateFileCorruptError` (M8):
  missing top-level `env`/`jira_url` keys or a mapping entry missing its
  `id` names the exact path (e.g. `mappings.custom_fields['sev']`)
  instead of escaping as a bare `KeyError` traceback; non-mapping values
  are caught the same way.

## [0.6.1] - 2026-10-31

### Fixed

- The HTTP client now maps transport-level failures (`httpx.RequestError`:
  connect errors, DNS failures, read timeouts) to `TransportError` with
  `status_code=None` after applying the existing backoff — library users
  can `except StintError` for every network failure, dialect handlers
  catching `TransportError` finally see network errors, and transient
  timeouts are retried like 429/503 (H7).
- Retry policy tightened (M12): 503 is retried only for idempotent methods
  (GET/PUT/DELETE). A 503 can arrive after Jira committed a POST write, so
  retrying `POST /project`, `/field`, or `/issue` could create duplicates
  the state file never learns about. 429 stays safe for all methods.
- The Field Schemes capability probe only caches positive determinations
  (H6): `v2` on a successful probe, `v1` only when the server itself
  answers 404/400. Timeouts, auth errors, and other transient failures are
  served as v1 for that call but never cached, so one network blip at
  startup can no longer pin a genuine Field Schemes tenant to retired v1
  endpoints for the lifetime of the engine.
- Issue security scheme reflection now actually reflects security levels
  and members (H8): the list endpoint never carries `levels`, so each
  scheme is fetched with the single-scheme GET (members inline, or via the
  level-member endpoint otherwise). Reflect no longer reports
  `levels=[]` for every scheme, which made declared levels diff as
  permanent phantom drift.
- Bulk `projectId` filters are chunked (batch 50) across reflection and
  the Field Schemes project endpoints (M10). Jira caps these filters
  around 100 ids; larger tenants failed reflection outright (400) or
  silently truncated bindings, fabricating scheme drift.
- The v2 bulk field-removal DELETE inspects the 200 response body (M14):
  only the tolerated "not associated" per-field failure is silent; any
  other per-field rejection is surfaced as a warning naming the field ids,
  instead of discarding the body and recording a wrong desired state.
- `new delete_json()` (M14) lets callers read DELETE response bodies.
- Non-JSON 2xx bodies (captive portals, proxies, wrong base URLs) raise
  `TransportError` instead of a raw `json.JSONDecodeError`.
- Every classic (v1) field-configuration write — delete, update, set-item,
  scheme-mapping, scheme-create, project-binding — now carries the same
  retired-API detection + re-probe/retry the create path had (M15). A
  tenant migrated between probe and write no longer fails mid-apply with
  a bare `TransportError 400`.
- The work-type id cache is invalidated on issuetype create/delete (M11),
  so "visible everywhere except X" field restrictions no longer silently
  exclude freshly created work types.
- `create_issue_security_scheme` validates the create response id with the
  shared helper (M16); an empty 2xx body raises a clear error instead of
  an untracked scheme plus `AttributeError`. `_server_info` and the
  security-level/member parsers also reject unexpected payload shapes
  with `ReflectionError` instead of raw `AttributeError`/`TypeError`/`KeyError`.
- TMP: `read_layout` selects `pageInfo { hasNextPage }` on both item
  connections and raises on truncation (H4) — the layout PUT is a
  full-replacement write built from this read, so truncated reads
  silently removed untouched fields from work-type layouts. A missing
  `pageInfo` is rejected too, rather than re-opening the silent hole.
- TMP: the GraphQL client validates that a 200 body carries a dict
  `data` object (M20). Envelope drift, `{"data": null}`, or non-dict
  bodies now raise `TmpApiError` at the client boundary — including
  inside `check_capabilities`' friendly broken-tenant report — instead of
  escaping as `TypeError`/`KeyError` tracebacks. `enumerate_fields` also
  guards the unknown-project-key (`jiraProjectByKey: null`) response.
- TMP: a tracked field whose id was deleted by hand in Jira is a
  recoverable dead end (M17): the plan re-binds a same-name field via the
  adoption scan, else creates fresh, instead of emitting an update that
  aborts identically on every run. `--allow-delete` on a dead mapping now
  drops only the bookkeeping (`DropFieldMapping`) instead of DELETEing an
  id Jira no longer knows.
- TMP: field drift now covers `description` (the enumeration read selects
  it and `CustomFieldSnapshot` carries it) and `type_id`, which raises a
  precise plan-time error since a field's type cannot change in place
  (M18). Description-only changes no longer report "No schema changes"
  forever.
- TMP: work-type creation is recoverable (M19): `externalUuid` is derived
  deterministically from `(project_uuid, alias)` so a re-run re-sends the
  same id for server-side dedup, and `tmp_upsert_worktype` adopts an
  existing same-name work type instead of duplicating it.

## [0.6.0] - 2026-10-31

### Added

- Jira Cloud's Field Schemes API (v2, `/rest/api/3/config/fieldschemes`)
  is now implemented alongside the classic field-configuration API, with
  per-tenant capability detection cached on the dialect instance. On a
  tenant that speaks Field Schemes, `create_field_configuration`,
  `set_field_configuration_item`, `create_field_configuration_scheme`,
  the scheme-mapping/binding calls, reflection, and project binding all
  route to the new endpoints automatically — no schema or migration
  changes. The classic API stays available for tenants still on the old
  rollout stage, and a classic create that hits the retired-API 400
  re-probes and retries on v2 before surfacing an error. This is the real
  fix for the CMP-A finding in `CMP_ISSUE_DRAFT.md`.
- New dialect surface for the Field Schemes API:
  `create_field_scheme`/`update_field_scheme`/`delete_field_scheme`,
  `get_field_scheme_fields`, `associate_fields_with_field_scheme`,
  `remove_fields_from_field_scheme`, `set_field_scheme_field_parameters`,
  `associate_projects_with_field_scheme`,
  `get_projects_with_field_schemes`, and
  `search_field_scheme_projects`. New field schemes associate every
  system/custom field up front, matching a classic configuration's
  "visible unless explicitly hidden" default. A synthesized
  field-configuration scheme is translated into one project field scheme,
  merging its member configurations' fields; a field omitted from an
  overriding configuration is restricted to the work types that still
  include it, and per-work-type required behavior becomes inline
  `workTypeParameters` overrides. Bulk field requests are chunked under
  the API's 100-field limit.
- `op.update_field_configuration` (and the matching diff/emit support)
  closes the previous "no update op, skip name/description drift" gap.
- `tests/test_field_schemes.py`: offline respx coverage for capability
  detection, the retired-400 retry, v2 reads/writes, project binding,
  and the member-configuration merge.
- `stint apply` (team-managed projects) now adopts an existing
  project-scoped field when a declared `CustomField` has no state
  mapping but a reflected field matches it by name *and* type. Adoption
  replaces a duplicate create and records the alias→id mapping in state,
  so a field orphaned by a pre-0.5.0 partial apply (or created by hand)
  becomes reachable by the normal `--allow-delete` path. More than one
  matching untracked field raises `TmpAmbiguousFieldError` instead of
  guessing.
- `stint apply` now reports project-scoped fields that exist in Jira but
  are in neither state nor schema. Previously these were completely
  invisible: `plan_tmp` only diffs state against desired, so
  `--allow-delete` could never target them. The warning names each field
  and explains the adopt-then-delete recovery path. (Closes the
  delete-side gap called out in `ISSUE_DRAFT.md` TMP-C, beyond the
  per-op persistence shipped in 0.5.0.)
- `tools/tmp_orphan_field_recovery_repro.py`: offline repro (no
  credentials) showing an orphan adopted without duplication, a
  leftover reported, and the adopted field reaching the normal
  `DeleteField` path.

### Fixed

- Auth secrets no longer leak through dataclass `repr()`. `PATAuth.token`,
  `BasicAuth.password`, and `APITokenAuth.token` are now declared with
  `field(repr=False)`, so logging or echoing a credential object shows
  `APITokenAuth(email='you@example.com')` instead of the raw token. The
  fields stay required, participate in equality/hash as before, and remain
  visible to `dataclasses.asdict()` for serialization paths that
  consciously want the value. `tests/test_auth.py` covers masking,
  equality semantics, and `asdict`.
- State file writes are now atomic and create parent directories.
  `StateFile.save()` previously used `Path.write_text` — truncating in
  place — so a crash, Ctrl-C, or full disk mid-write could corrupt the file
  that is the only record of alias→Jira-ID mappings, and
  `stint upgrade --state state/dev.yaml` mutated Jira first and then failed
  on a raw `FileNotFoundError` when `state/` did not exist yet. Writes now
  go through a fsync'd sibling temp file moved onto the target with
  `os.replace` (atomic on POSIX and Windows, no temp file abandoned next to
  the state file on failure), parent directories are created eagerly, and
  errors surface as `StateFileWriteError` (a `StintError`), not raw
  tracebacks. `stint upgrade`/`downgrade`, `stint stamp`, and `stint apply`
  additionally validate the state path is writable *before* issuing any
  Jira writes, and state/migration-file I/O is pinned to UTF-8 regardless
  of locale (cp1252 no longer corrupts non-ASCII schema names on Windows).
- IssueTypeScheme membership drift is now applied instead of silently
  dropped. Autogenerate detected the drift (reordering a Project's
  `__issuetypes__`, or removing a member already in Jira) and emitted
  `op.update_issuetype_scheme(alias=...)`, but the op had no membership
  handling and the Jira scheme-update endpoint only accepts
  name/description/default — the migration made zero HTTP calls,
  reported success, and every subsequent autogenerate re-detected the
  same drift forever. The emitter now renders the declared member list,
  `op.update_issuetype_scheme` accepts `issuetypes=[...]` (validated to
  be non-empty and to contain the default), and the Cloud dialect
  reconciles the scheme's members via Jira's add endpoint
  (`PUT /issuetypescheme/{id}/issuetype`), per-member removal
  (`DELETE /issuetypescheme/{id}/issuetype/{issueTypeId}`), and the
  reorder endpoint (`PUT /issuetypescheme/{id}/issuetype/move`), so
  applying the migration actually converges. Jira still refuses
  removals it cannot perform (member in use by issues, last standard
  member) — that 400 now surfaces at apply time instead of being
  silently swallowed.
- State file locking now covers state loading and all writer commands
  execute lock-safe. `stint upgrade`, `stint downgrade`, and `stint
  apply` previously read the state file *before* acquiring the
  `<state>.lock` file, so a process that loaded state, waited for the
  lock, and then held it would carry a stale in-memory copy and clobber
  — on its next whole-file save — whatever a concurrently finished
  process had written, for every project in the file. State is now
  loaded inside the locked region. `stint stamp` populated and saved
  the same state file without ever taking the lock; the lock now spans
  its load-reflect-stamp-save. Finally, `stint apply` constructed its
  TMP engine between lock acquisition and the cleanup handler, so a
  construction failure leaked the lock file permanently (no
  stale-lock detection); construction now happens before the lock is
  acquired.

## [0.5.0] - 2026-09-27

### Added

- `stint revision --autogenerate` now scopes the desired-snapshot diff to
  the `Project` classes defined in the module passed via `--schema`
  (matched on `__module__`), plus everything reachable from them:
  issuetypes, custom fields, screens, screen schemes, and field
  configurations. Importing a sibling schema module for reuse (the
  documented sharing pattern) no longer leaks its `Project`s into the
  generated migration. The migration file's preamble lists the project
  keys it covers, so a schema author notices at a glance if scope
  misbehaves. Unscoped invocations keep the historical behavior
  (`build_desired_snapshot()` without `project_module`). (Closes the
  CMP-B portion of `CMP_ISSUE_DRAFT.md`.)
- `stint apply` (team-managed projects) now persists the state file
  after every successful op, matching CMP's per-op `ctx.persist()`
  pattern. If a mid-plan op fails, every change that already wrote to
  Jira is on disk; a retry sees those ids in `tmp_state` and does not
  duplicate them, and a later `--allow-delete` run can target anything
  left orphaned from a previous attempt. (Closes the fix-forward
  half of the TMP-C finding in `ISSUE_DRAFT.md`.)
- Translates Jira Cloud's retired-classic-field-configurations 400
  (`Cannot create a new field configuration. Please use Field Scheme
instead.`) into a `ConfigurationError` that points at the Field Schemes
  API and RFC-103/104/105. The create path first re-probes the tenant and
  retries on the v2 API; this error is the last resort when the v2 probe
  also fails. (Pairs with the full v2 routing above for CMP-A in
  `CMP_ISSUE_DRAFT.md`.)
- `stint.dialects.jira.tmp.types` (`tmp_type_key_for`,
  `TMP_FIELD_TYPE_KEYS`) names the 9-of-18 subset of Jira custom-field
  type ids that the TMP `createCustomFieldInProjectAndAddToAllIssueTypes`
  mutation actually accepts. `build_tmp_desired` raises
  `TmpFieldTypeError` (a `ConfigurationError`) eagerly during
  `stint apply` plan time when a schema declares an unsupported type,
  surfacing the gap with a precise message naming the offending field
  alias and the supported set instead of a raw `400 Invalid field type
specified` from the live mutation. `tools/tmp_type_probe.py` is the
  live discovery tool to re-verify the count against a real tenant.
  (Closes TMP-B in `ISSUE_DRAFT.md`.)
- `tmp_set_layout` now adds layout items for newly-declared custom
  fields, not just prunes them. The previous behavior wrote the empty
  `current.items` of a freshly-created work type back unchanged, so
  declaring a new `IssueType` together with its fields in the same
  schema produced a work type whose edit screen showed none of the
  declared fields -- and `apply` reported full success. New items come
  from (1) another work type's layout in the snapshot, (2) a fresh
  `read_layout` of a sibling work type the apply run knows about, or
  (3) minimal synthesis from the desired-field metadata, in that order.
  (Closes TMP-A in `ISSUE_DRAFT.md`.)
- `stint.dialects.jira.common.paginate` now raises `ReflectionError`
  on (a) a dict response with no `values` key (an unrecognized
  pagination envelope), and (b) a paginated response that echoes a
  `startAt` different from the one we requested. Both used to be
  silent misbehavior: the first would leave live resources invisible
  to diff; the second would loop on the same page. (Closes DC-A in
  `DC_ISSUE_DRAFT.md`.)
- Four respx-driven offline repros in `tools/` exercising the
  Phase 0/1/2 fixes against a mocked Jira (no credentials required):
  `tools/tmp_apply_eager_error_repro.py`, `tools/tmp_apply_layout_repro.py`,
  `tools/cmp_autogenerate_scoping_repro.py`, `tools/cmp_retired_fc_repro.py`.
- `tools/tmp_type_probe.py`: live vocabulary probe for the TMP custom-
  field type mapping. Iterates every supported type against a real
  team-managed project, deletes each one it created, and exits non-zero
  with a clear drift message if the live tenant disagrees with the
  in-tree map.

### Changed

- Dropped dead dependencies from `pyproject.toml`:
  `pydantic-settings` (never imported), the duplicate `pydantic[email]`
  pin (the `email` extra and `EmailStr` are unused), and the `stint[jira]`
  optional extra (the official `jira` SDK is never imported — the client
  is built on `httpx`). Installed environments shrink accordingly with no
  behavior change.
- Collapses the Jira dialect layer to a single `JiraCloudDialect`
  class in `stint/dialects/jira/cloud.py` and deletes the legacy
  `JiraDialectBase` (`_base.py`). DC-specific ClassVar defaults
  (`/rest/api/2`, `expected_deployment_type="Server"`, etc.) are gone;
  Cloud's overridden behavior is now the only behavior. The DC vs
  Cloud split in `paginate()`, `add_custom_field_option`,
  `_reflect_field_options`, project CRUD, and search has been folded
  into the single class. The README + `common.py` docstrings stop
  mentioning DC. (Closes DC-B in `DC_ISSUE_DRAFT.md`.)
- Removes the remaining Data Center references from user-facing and
  internal documentation: CLI auth help, package/dialect/auth docstrings,
  snapshot and schema comments, and test fixtures now describe Jira Cloud
  only. No runtime behavior change; `detect()` still rejects non-Cloud
  deployments.

## [0.4.0] - 2026-07-31

### Added

- Ten more standard Jira custom field types in `stint.fields`, closing the
  gap between stint's declarative model and Jira's built-in field type
  catalog: `RadioButtonsField`, `CheckboxesField`, `LabelsField`,
  `URLField`, `VersionField`, `MultiVersionField`, `GroupField`,
  `MultiGroupField`, `MultiUserField`, `ReadOnlyField`. Each is wired
  through schema validation (`CustomField` options rules,
  Literal-vs-options checks for the option-style types), write payloads,
  read hydration, and autogenerate's reflect-back type lookup. (Closes
  #15.)
- Experimental support for Atlassian Data Format (ADF) rich text fields in
  `stint.fields.ADFTextField`. This field type enables storage and retrieval
  of ADF-formatted content in Jira custom fields, supporting complex formatting
  including inline styles, block types, and embedded content. (Closes #16.)

## [0.3.0] - 2026-07-05

### Added

- Experimental, opt-in support for Jira Cloud team-managed ("next-gen")
  projects via a new `jira_cloud_tmp` dialect (`stint.dialects.jira.tmp`).
  The public Jira Cloud REST API cannot author team-managed project config
  (fields, work types, layouts); this dialect drives Atlassian's
  undocumented internal APIs instead, isolated from the company-managed
  path so a CMP-only user's process never loads it. Covers project-scoped
  custom fields (create/edit/delete, including select options), work types
  (create/delete), and issue layouts (read/write field association), one
  project at a time. (Closes #13.)
  - `stint.engine.create_tmp_engine`/`TmpEngine`: a separate engine from
    `Engine`/`create_engine`, selected via a `jira_cloud_tmp+https://...`
    URL prefix or `dialect="jira_cloud_tmp"`.
  - `stint reflect --dialect jira_cloud_tmp --project-key <KEY>` reflects
    one team-managed project into a snapshot.
  - New `stint apply` command: reflects, diffs against schema, and writes
    in one run. Team-managed writes are full-replacement with no
    migration-file or downgrade equivalent, so `apply` reconciles live
    state directly against the schema on every run — terraform-style:
    prints a plan, then requires typing `yes` to write (or
    `--auto-approve`/`--dry-run`).
  - `StateFile.tmp_projects` persists each team-managed project's
    field/work-type/layout id mappings.
  - Emits a `UserWarning` on first use noting the dialect is experimental
    and unsupported.
  - Two example walkthroughs, split by dialect: `examples/company_managed/`
    (existing, moved) and `examples/team_managed/` (new), each with its
    own README.

### Changed

- README install instructions now lead with `uv add stint`; `pip install
stint` is kept as a documented alternative.

## [0.2.0] - 2026-07-02

### Changed

- Lowered the minimum Python version from 3.14 to **3.10**, so users on
  distro-shipped interpreters (RHEL, Ubuntu LTS) can install stint. PEP 695
  generics were rewritten as `TypeVar`/`Generic` and `datetime.UTC` as
  `timezone.utc`; behaviour is identical across 3.10–3.14. The one exception:
  the shadowed-CustomField diagnostic needs PEP 649 (3.14+); on older versions
  the same mistake surfaces as a `NameError` instead of stint's tailored
  message. CI now runs the full matrix, and `scripts/test-all.sh` reproduces it
  locally via uv.
- Corrected dependency floors that were too low to actually work: `pydantic`
  now requires `>=2.7` (older versions cannot resolve the schema models'
  deferred annotations) and `cyclopts` requires `>=4.0` (the CLI uses
  `result_action`, added in 4.0). A new CI `floors` job installs the declared
  minimums on Python 3.10 and runs the suite, so the `>=` bounds stay honest.

## [0.1.0] - 2026-06-30

### Added

- `examples/README.md`: a runnable end-to-end walkthrough (validate → stamp →
  autogenerate → upgrade) against a real Jira Cloud tenant, plus a committed
  env-config template `examples/devel.env.example.yaml` to copy into `.stint/`.

### Fixed

- Issue-type matching now considers **only global** issue types. A tenant with
  team-managed projects exposes same-named project-scoped types in
  `/issuetype`; `stamp` and `create_issuetype` could record one of those, and a
  later global update failed with `not a global issue type`. The reflected
  snapshot now carries `project_scoped` (from Jira's `scope`), and matching
  ignores project-scoped types. (Full CMP/TMP style-aware scoping tracked in
  #11.)
- `stamp` now adopts **issue type schemes** (it previously skipped them), so a
  clean stamp no longer leaves autogenerate re-emitting `create_issuetype_scheme`.
- `revision --autogenerate` no longer emits an `update_project` lead change on
  every run. The schema declares `__lead__` as an email but the snapshot
  reports an accountId, so the two were never comparable. Lead drift on an
  existing project is not auto-detected; set it on create or via a hand-written
  migration. (#7 follow-up)
- The CLI prints domain errors (transport, auth, config) as a single `ERROR:`
  line on stderr with exit 1, instead of dumping a Python traceback.
- Reflection collapses skipped team-managed synthetic screens into **one**
  consolidated warning instead of one per screen (a busy tenant produced dozens).
- A dotted `--schema` path (e.g. `schemas.platform`) now resolves from the
  working directory under the installed `stint` console script, matching the
  documented quickstart.
- `create_issuetype` now adopts an existing same-named issue type instead of
  POSTing a duplicate. Every Jira tenant ships built-in types (Bug, Task,
  Story, Epic, Subtask) and enforces globally-unique names, so a greenfield
  `upgrade` against a real tenant used to 409 on the first `create_issuetype`.
  The op reflects issue types, and on a name match records the existing id in
  state and skips the create. (#8)
- `revision --autogenerate` refuses to run when migrations are written but not
  yet applied, instead of stacking a duplicate migration that recreates the
  same objects. Apply the pending migrations with `stint upgrade` first, or
  pass `--force` to stack anyway. (#6)

## [0.1.0a2] - 2026-06-26

### Changed

- **Require Python 3.14+** (`requires-python = ">=3.14"`). stint depends on
  PEP 649 deferred annotation evaluation — the default from 3.14 — so the
  schema metaclass can inspect `Annotated` field metadata reliably (e.g.
  detecting a CustomField that shadows its attribute name). On 3.10–3.13 that
  same code path raised a raw `NameError` at class-definition time. CI now
  tests 3.14 only.
- `__lead__` now takes a project-lead **email** that stint resolves to the
  backend user id at apply time (DC username, Cloud `accountId`) via the
  user-search API. This fixes project create/update on Cloud, which rejects
  a username as `leadAccountId`. A raw username/accountId (no `@`) is passed
  through unchanged. Resolution requires the "Browse users and groups"
  permission; a 403 surfaces as a `ConfigurationError` with guidance. (#7)

## [0.1.0a1] - 2026-06-26

### Added

- Sync `Session` facade over `AsyncSession` for callers who do not want to
  manage an event loop.
- `stint validate` CLI subcommand for schema-level checks with no network
  calls.
- `stint/py.typed` PEP 561 marker, shipped via
  `[tool.setuptools.package-data]`. Type checkers now honor the inline
  annotations against the installed package.

### Changed

- CLI ported from `argparse` to [Cyclopts](https://cyclopts.readthedocs.io)
  for type-hint-driven parsing and Rich-rendered help. Subcommand names,
  flag names, and exit codes are unchanged. `--merge a b c` still accepts
  space-separated revisions.
- Repositioned 0.1 targets: **Jira Cloud (CMP + TMP) is primary**; **Jira
  DC is fast-follow**. The dialect code is unchanged and both still ship,
  but live-tenant validation will land on Cloud before DC. README and
  plan reflect the new ordering.

### Removed

- `[project.optional-dependencies].dev` block from `pyproject.toml`. It
  duplicated `[dependency-groups].dev` with stale lower bounds and leaked
  test/lint tooling into `pip install stint[dev]`. `uv sync --dev` only
  read the dependency group anyway.

### Fixed

- Cloud reflect now reads custom fields from the paginated
  `GET /rest/api/3/field/search`, not `GET /rest/api/3/field`. The latter
  returns only a subset of custom fields on Cloud (omitting fields not yet
  on a screen, including freshly created ones), so reflect missed fields
  stint had just created, which broke create-then-reflect round-trips
  (`autogenerate`/`stamp` reporting created fields as missing). (#9)

## [0.1.0a0]

Initial alpha. The schema plane and the data plane are both shippable
end-to-end against Jira Data Center and Jira Cloud.

### Added

- Declarative schema classes: `IssueType`, `Project`, `CustomField`, `Screen`,
  `ScreenScheme`, `FieldConfiguration`.
- Jira DC and Jira Cloud dialects sharing a common base.
- Reflection of all in-scope admin objects into a `Snapshot`.
- Migration package: `Migration`, `RevisionGraph`, op API (30 functions),
  runner with mid-op state persistence, `op.unsupported` escape hatch,
  multi-parent merges.
- `stint revision --autogenerate` for diffing schema against a live env.
- `stint stamp` for brownfield adoption.
- HTTP retry with `Retry-After` honoring, advisory lock on state file,
  env config loader.
- Async data plane: `AsyncSession` with identity map, dirty tracking,
  `select(...).where(...)` compiling to JQL, `session.add/delete/commit`.
- TMP awareness: project style tracked in state, CMP-only ops raise
  `UnsupportedTMPOpError` with a deep link to the Jira UI.

[Unreleased]: https://github.com/curtis-turner/stint/compare/v0.41.2...HEAD
[0.41.2]: https://github.com/curtis-turner/stint/compare/v0.41.0...v0.41.2
[0.41.0]: https://github.com/curtis-turner/stint/compare/v0.40.2...v0.41.0
[0.40.2]: https://github.com/curtis-turner/stint/compare/v0.40.1...v0.40.2
[0.40.1]: https://github.com/curtis-turner/stint/compare/v0.40.0...v0.40.1
[0.40.0]: https://github.com/curtis-turner/stint/compare/v0.39.0...v0.40.0
[0.39.0]: https://github.com/curtis-turner/stint/compare/v0.38.0...v0.39.0
[0.38.0]: https://github.com/curtis-turner/stint/compare/v0.37.0...v0.38.0
[0.37.0]: https://github.com/curtis-turner/stint/compare/v0.36.0...v0.37.0
[0.36.0]: https://github.com/curtis-turner/stint/compare/v0.35.0...v0.36.0
[0.35.0]: https://github.com/curtis-turner/stint/compare/v0.34.0...v0.35.0
[0.34.0]: https://github.com/curtis-turner/stint/compare/v0.33.0...v0.34.0
[0.33.0]: https://github.com/curtis-turner/stint/compare/v0.32.0...v0.33.0
[0.32.0]: https://github.com/curtis-turner/stint/compare/v0.31.0...v0.32.0
[0.31.0]: https://github.com/curtis-turner/stint/compare/v0.30.0...v0.31.0
[0.30.0]: https://github.com/curtis-turner/stint/compare/v0.29.1...v0.30.0
[0.29.1]: https://github.com/curtis-turner/stint/compare/v0.29.0...v0.29.1
[0.29.0]: https://github.com/curtis-turner/stint/compare/v0.28.0...v0.29.0
[0.28.0]: https://github.com/curtis-turner/stint/compare/v0.27.0...v0.28.0
[0.27.0]: https://github.com/curtis-turner/stint/compare/v0.26.0...v0.27.0
[0.26.0]: https://github.com/curtis-turner/stint/compare/v0.25.0...v0.26.0
[0.25.0]: https://github.com/curtis-turner/stint/compare/v0.24.0...v0.25.0
[0.24.0]: https://github.com/curtis-turner/stint/compare/v0.23.0...v0.24.0
[0.23.0]: https://github.com/curtis-turner/stint/compare/v0.22.1...v0.23.0
[0.22.1]: https://github.com/curtis-turner/stint/compare/v0.22.0...v0.22.1
[0.22.0]: https://github.com/curtis-turner/stint/compare/v0.21.0...v0.22.0
[0.21.0]: https://github.com/curtis-turner/stint/compare/v0.20.0...v0.21.0
[0.20.0]: https://github.com/curtis-turner/stint/compare/v0.18.1...v0.20.0
[0.18.1]: https://github.com/curtis-turner/stint/compare/v0.18.0...v0.18.1
[0.18.0]: https://github.com/curtis-turner/stint/compare/v0.17.0...v0.18.0
[0.17.0]: https://github.com/curtis-turner/stint/compare/v0.16.0...v0.17.0
[0.16.0]: https://github.com/curtis-turner/stint/compare/v0.15.0...v0.16.0
[0.15.0]: https://github.com/curtis-turner/stint/compare/v0.14.0...v0.15.0
[0.14.0]: https://github.com/curtis-turner/stint/compare/v0.13.0...v0.14.0
[0.13.0]: https://github.com/curtis-turner/stint/compare/v0.12.0...v0.13.0
[0.12.0]: https://github.com/curtis-turner/stint/compare/v0.11.0...v0.12.0
[0.11.0]: https://github.com/curtis-turner/stint/compare/v0.10.0...v0.11.0
[0.10.0]: https://github.com/curtis-turner/stint/compare/v0.9.0...v0.10.0
[0.9.0]: https://github.com/curtis-turner/stint/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/curtis-turner/stint/compare/v0.7.1...v0.8.0
[0.7.1]: https://github.com/curtis-turner/stint/compare/v0.7.0...v0.7.1
[0.7.0]: https://github.com/curtis-turner/stint/compare/v0.6.1...v0.7.0
[0.6.1]: https://github.com/curtis-turner/stint/compare/v0.6.0...v0.6.1
[0.6.0]: https://github.com/curtis-turner/stint/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/curtis-turner/stint/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/curtis-turner/stint/compare/0.3.0...v0.4.0
[0.3.0]: https://github.com/curtis-turner/stint/compare/0.2.0...0.3.0
[0.2.0]: https://github.com/curtis-turner/stint/compare/0.1.0...0.2.0
[0.1.0]: https://github.com/curtis-turner/stint/compare/v0.1.0a2...0.1.0
[0.1.0a2]: https://github.com/curtis-turner/stint/compare/v0.1.0a1...v0.1.0a2
[0.1.0a1]: https://github.com/curtis-turner/stint/releases/tag/v0.1.0a1
[0.1.0a0]: https://github.com/curtis-turner/stint/releases/tag/v0.1.0a0
