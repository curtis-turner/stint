# Lock it for users, not for the service

The common pattern: a service account manages a Jira project end to end
through stint (schema, issues, transitions), while **regular users must not
change certain things** — the status, or the "control" fields the automation
depends on. They can still read the issues and work in them.

Each row below names the Jira mechanism and how stint expresses it.

| Want to stop regular users from... | Mechanism | stint |
|---|---|---|
| editing specific fields in the UI | restricted Edit screen in the `ScreenScheme` | supported — but see the guard warning below: a guard can only restore fields that sit ON the Edit screen |
| editing issues at all | permission scheme `EDIT_ISSUES` | `PermissionScheme` |
| changing status, or using a specific transition | workflow transition conditions; permission scheme `TRANSITION_ISSUES` | `TRANSITION_ISSUES` via `PermissionScheme`; transition restrict rules via `Workflow` (`restrict_to` — project role, group, user, or permission key; see [schema](schema.md)) |
| seeing issues | issue security level / permission scheme `BROWSE_PROJECTS` | security schemes / `PermissionScheme` |
| (keep the service account able to do all of it) | project role actors + lockout guards | `__roles__` + the lockout guard |

!!! warning
    The restricted-Edit-screen **plus a derived ControlFieldGuard
    combination does not work**. Automation's "Edit issue" action only
    writes fields the issue's Edit screen exposes (`editmeta` follows the
    Edit screen), so a guard on a field OFF the Edit screen fires, posts
    its comment, and never restores anything — the rule API reports it as
    healthy the whole time (measured live 2026-12-01). `stint validate`
    rejects such guards. The working shape: put every guarded field ON
    the Edit screen, declare the guard with an explicit `fields=`, and
    make the permission scheme's `EDIT_ISSUES` grant the enforced half.
    The UI loses its "locked" look for those fields; the guard reverts
    anyone's edit, in the UI and over REST alike.

!!! note
    A restricted Edit screen locks fields in the UI (the UI drives inline
    editing from `editmeta`, so locked fields drop out of it). Privileged
    REST callers can still write those fields — which is desirable for the
    owning service account, and is exactly why the permission scheme, not
    the screen, is the real control for API clients.

## Pinned platform behavior: the screen lock is UI-only

On current Jira Cloud (company-managed projects), a field absent from the
Edit screen is **still editable through the REST API** by anyone holding
`EDIT_ISSUES`, and **Rovo** exposes that to every licensed user in plain
language. This changed with the deprecation of override screen security and
the project/field association changes; track it at
[JRACLOUD-98054](https://jira.atlassian.com/browse/JRACLOUD-98054). Native
per-field, per-identity permissions do not exist (the long-standing request
JRACLOUD-69298 was declined in December 2024); the Marketplace ecosystem
(Protected Custom Fields, Secure Fields, FieldLock) is the only source of
true field locks.

So the restricted Edit screen is a *behavioral* guard: it narrows `editmeta`,
so well-behaved agents (stint's own data plane, MCP servers that follow
metadata) never touch the field. It stops nothing hostile.

What IS enforced server-side for every caller:

- permission-scheme operations (`EDIT_ISSUES`, `TRANSITION_ISSUES`, ...),
- workflow transition conditions and validators,
- issue security levels,
- workflow status properties (`jira.permission.edit.denied`,
  `jira.issue.editable=false`, ... — status-scoped, whole-issue). stint
  declares these: `Workflow(status_properties={"Review":
  {"jira.issue.editable": "false"}})` makes every issue in Review
  read-only for every caller, REST included — see the
  [schema guide](schema.md#status-properties).
- the create screen (uniform, not per-identity).

Pin the behavior on your own tenant with the bundled script (run against a
throwaway issue; `--apply` writes):

```
python scripts/verify_screen_lock.py \
    --url https://you.atlassian.net \
    --issue SEC-1 \
    --field customfield_10042 \
    --value-json '{"value": "S1"}' \
    --apply
```

Expected today: the field is absent from `editmeta` for both identities, and
both `PUT`s succeed — the restricted identity included, whenever it holds
`EDIT_ISSUES`. If your tenant still rejects, record that instead of
assuming; re-run after Atlassian ships anything on JRACLOUD-98054.

`engine.audit_control_fields` closes the loop the schema cannot express: it
scans changelog entries since a bound for writes to the guarded fields (a
declared guard's explicit `fields=`, or the screen-locked set when no
guard declares one), and reports every writer outside the allow-list.
`engine.check` warns when a declared Edit screen excludes control fields
while the live permission scheme grants `EDIT_ISSUES` — the exact
combination where the UI lock looks real but is cosmetic for API clients.

## One complete example

```python
from stint import (
    FieldConfiguration,
    Group,
    PermissionScheme,
    Project,
    ProjectRole,
    Screen,
    ScreenScheme,
    User,
)

# 1. Screens: a narrow Edit screen keeps control fields out of the UI.
from stint import IssueType

view_screen = Screen(alias="tracker_view", name="Tracker View", fields=["Summary", "Description", "Status"])
edit_screen = Screen(alias="tracker_edit", name="Tracker Edit", fields=["Summary", "Description"])
screens = ScreenScheme(
    alias="tracker_screens", name="Tracker Screens", create=view_screen, edit=edit_screen, view=view_screen
)


class Bug(IssueType):
    __alias__ = "bug"
    __title__ = "Bug"
    __screen_scheme__ = screens


# 2. Permission scheme: users browse and comment; only the service role
#    creates/edits/transitions/administers.
tracker_permissions = PermissionScheme(
    alias="tracker_permissions",
    name="Tracker Permission Scheme",
    grants={
        "BROWSE_PROJECTS": [ProjectRole("Viewers"), ProjectRole("Members"), ProjectRole("Administrators")],
        "ADD_COMMENTS": [ProjectRole("Viewers"), ProjectRole("Administrators")],
        "CREATE_ISSUES": [ProjectRole("Administrators")],
        "EDIT_ISSUES": [ProjectRole("Administrators")],
        "TRANSITION_ISSUES": [ProjectRole("Administrators")],
        "ADMINISTER_PROJECTS": [ProjectRole("Administrators")],
    },
)


class Tracker(Project):
    __key__ = "TRK"
    __issuetypes__ = [Bug]
    __permission_scheme__ = tracker_permissions
    __roles__ = {
        "Administrators": [User("svc-automation@example.com")],  # the service account
        "Viewers": [Group("all-staff")],
    }
```

## Why the lockout guard is part of the recipe

Every piece above can remove the service account's own access: dropping it
from `Administrators`, or narrowing `BROWSE_PROJECTS`/`ADMINISTER_PROJECTS`
to holders it doesn't belong to, leaves stint unable to manage — or even
see — a project it owns. stint evaluates every planned role-actor removal
and grant change against the account's verifiable memberships (its roles in
the project, its groups) and refuses the plan when a required permission
would be lost. See [Schema as code](schema.md#lockout-guard-never-lock-out-the-owning-account).

## The guard: revert what the lock cannot stop

The screen lock hides the field in the UI; the REST API still accepts the
write, and `engine.check` says so. The enforcement layer that actually
works is an automation rule: fire on Field value changed for a guarded
field, check who edited, and put the old value back when the writer is
not allowed. stint generates that rule from the schema — one rule per
guarded field (the change record `fieldChange` carries only the first
changed value, so one rule restoring several fields would corrupt them),
with the field types it knows, the restore-value shape per type, and the
service account and roles it should allow:

```python
from stint import AutomationRuleScheme, ControlFieldGuard, ProjectRole, User

trk_guard = ControlFieldGuard(
    alias="trk_control_guard",
    name="TRK: revert control-field edits",
    fields=["Summary"],  # explicit, and ON the Edit screen (see step 1)
    allowed_writers=[User("svc-automation@example.com"), ProjectRole("Administrators")],
    on_violation=["revert", "comment"],
)
tracker_rules = AutomationRuleScheme(alias="trk_rules", name="TRK Automation", rules=[trk_guard])


class Tracker(Project):
    # ... permission scheme, roles, screens as above ...
    __automation_rule_scheme__ = tracker_rules
```

Every guarded field must sit on the Edit screen (Automation's restore
writes through it — `stint validate` rejects guards whose fields are off
it) and the guard's actor needs real access: it must see the issues
(`BROWSE_PROJECTS`, plus membership of the default security level when
one is stamped), hold `EDIT_ISSUES`, and hold `ADMINISTER_PROJECTS`
because the generated restore runs with notifications off and Jira only
lets a project admin suppress them. `engine.check` verifies each of
these and warns when the guard is a silent no-op. When the guard
declares an `actor`, stint also verifies the actor is an allowed writer
(the guard reverts writes made as its own actor — a guard that fights
itself). On team-managed projects, `stint check --dialect jira_cloud_tmp`
reports planned drift, and `stint apply` prechecks the same permission
set before creating the rules and refuses when the actor lacks
Browse/Edit — see the [schema guide](schema.md#team-managed-projects).

### The revert comment

The comment a revert posts is a template. Default wording names the
field by its display name (not the schema alias — watchers recognize the
former, not the latter):

```python
trk_guard = ControlFieldGuard(
    alias="trk_control_guard",
    fields=["Summary"],
    allowed_writers=[User("svc-automation@example.com")],
    comment=(
        "{field} is managed by the {project} pipeline, so your edit by "
        "[~accountid:{{initiator.accountId}}] was reverted. "
        "Request changes in #vuln-pipeline."
    ),
    comment_visibility=ProjectRole("Administrators"),  # optional
)
```

- **Placeholders** (filled at generate time): `{field}` (display name),
  `{field_alias}`, `{guard}` (the guard's name), `{project}` (the bound
  project key). `stint validate` rejects unknown `{tokens}` and empty
  templates.
- **Jira smart values pass through untouched**: write them double-braced
  (`{{initiator.accountId}}`, `{{fieldChange.fromString}}`) — stint only
  fills single-brace tokens.
- **`comment_visibility`** restricts the comment to a project role or
  group (optional; the comment is visible to every viewer by default).
- The rendered text is part of the rule payload, so changing the
  template produces an `update_automation_rule` like any other payload
  change — re-apply and the new wording lands on every guard.

The guard's apply-time check verifies the rule actor is exempt (above)
and that the operator is an allowed writer — usually the same token
applies and writes at runtime. When an admin manages the guard on the
service's behalf instead, apply with `--allow-lockout`: the choice is
recorded on the rule's state mapping, later applies skip the operator
check, and `engine.check` reports the operator's exclusion as an info
instead of drift. `engine.check`
reports which fields a guard covers (info), and warns when the guard is
disabled, missing from state or Jira, or excludes an identity it
shouldn't. `engine.audit_control_fields` shares the guard's allow-list
and
separates reverted writes from unreverted ones — the unreverted set is
what a service should page on, as a backstop for the rule failing, being
disabled, or hitting usage limits.

Known limits, to document rather than solve: the revert happens after the
fact, so the bad value exists for seconds and both changes appear in
history and webhooks; rule runs that perform actions are billed, so a
busy project pays one run per blocked edit; the comment action posts even
when the restore was skipped (Automation reports a skipped-field edit as
"successful", so the comment cannot be conditioned on it without an
unverified follow-up condition) — the rule's audit log is the source of
truth; and the revert shapes deserve a live acceptance pass per field
type on your own tenant — `scripts/live_gate_022.py` is that gate.
