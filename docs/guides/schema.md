# Schema as code

Everything in the **schema plane** is a Python declaration in your repo. stint imports it, registers every object under its alias, validates cross-references, and turns it into migration operations. There are no decorators: declarativeness comes from base classes with metaclasses (`IssueType`, `Project`), and dataclasses that self-register on construction (`CustomField`, `Screen`, `ScreenScheme`, `FieldConfiguration`, `Component`, `Version`, `Priority`, `Resolution`, security-scheme types).

## Custom fields

`CustomField` binds a stable Python-side **alias** to a Jira custom field:

```python
from stint import CustomField, MultiSelectField, SelectField, TextField, UserField

severity_field = CustomField(
    alias="bug_severity",
    name="Severity",
    type=SelectField,  # a field-type class, not an instance
    description="Bug severity classification",
    options=["S1", "S2", "S3", "S4"],
)

tags_field = CustomField(alias="release_tags", name="Tags", type=MultiSelectField)
```

- `alias` is the stable name used in imports, state files, and migrations — Jira's numeric field ids change per domain.
- `type` maps to a Jira customfield type **plus** its JQL searcher key; without the right searcher, JQL clauses over the field fail.
- `options` may only be given to (and are required by) elective types: `SelectField`, `MultiSelectField`, `RadioButtonsField`, `CheckboxesField`. `CascadingSelectField` requires `options` (the parents) plus `child_options`.

### Field types

`stint.fields` provides 20 marker classes, each carrying its Jira type id and searcher key:

| Category | Types |
|---|---|
| Text | `TextField`, `TextAreaField`, `ReadOnlyField` |
| Selection (need `options`) | `SelectField`, `MultiSelectField`, `RadioButtonsField`, `CheckboxesField` |
| Cascading selection (need `options` + `child_options`) | `CascadingSelectField` |
| Numbers / dates | `NumberField`, `DateField`, `DateTimeField` |
| People | `UserField`, `MultiUserField`, `GroupField`, `MultiGroupField` |
| Links / versions / projects | `URLField`, `VersionField`, `MultiVersionField`, `ProjectPickerField` |
| Freeform | `LabelsField` |

### Cascading select

`CascadingSelectField` declares two option tiers: `options` (the parents)
and `child_options` (parent value -> child values). A parent with no
children is declared by simply leaving it out of `child_options`:

```python
env_field = CustomField(
    alias="env",
    name="Environment",
    type=CascadingSelectField,
    options=["dev", "prod", "stage"],
    child_options={"dev": ["eu", "us"], "prod": ["eu", "us", "apac"]},
)
```

The IssueType attribute is a union of per-parent `tuple` members — each
member validates a parent option together with one of THAT parent's child
options. A `None` second element selects the parent only (Jira's child is
optional):

```python
class Deployment(IssueType):
    __alias__ = "deployment"

    env: Annotated[
        tuple[Literal["dev"], Literal["eu", "us"]]
        | tuple[Literal["prod"], Literal["eu", "us", "apac"]]
        | tuple[Literal["stage"], None]
        | None,
        env_field,
    ] = None
```

stint cross-checks the annotation against the option tree at class
definition time (every declared parent/child pair must be covered, child
Literals must only list their own parent's children). Values hydrate back
as the same 2-tuples with `None` in the child slot when no child is set.
Cascading option drift diffs per parent (`add_custom_field_option` /
`remove_custom_field_option` take `parent=`); removing a parent option
deletes its children first, which Jira requires. Team-managed (TMP)
projects do not support cascading select — the TMP write surface rejects
the type at plan time.

### Field contexts

Jira can scope a custom field to projects and issue types. Declare those
bindings with `FieldContext`. `projects` are project keys; an empty tuple
is the global context. `issue_types` are issue-type aliases; an empty
tuple means every issue type. Jira rejects issue-type edits on the global
context, so a global `FieldContext` cannot set `issue_types`.

```python
from stint import CustomField, FieldContext, SelectField

severity_field = CustomField(
    alias="bug_severity",
    name="Severity",
    type=SelectField,
    options=["S1", "S2", "S3", "S4"],
    contexts=[
        FieldContext(
            alias="plat",
            name="Platform",
            projects=("PLAT",),
            issue_types=("bug",),
            options=["P0", "P1", "P2"],
            default="P1",
        ),
    ],
)
```

Field-level `options` still manage the global context when `contexts` is
empty, which is the historical behavior. A context whose `options` is
omitted inherits the field-level list. `default=None` leaves the live
default unmanaged. Autogenerate creates project-scoped contexts after
`CreateProject`, diffs options per context, and refuses to delete the
global context.

## System fields

Attributes without a `CustomField` in their `Annotated` metadata are Jira
system fields. Naming and shapes:

- **Python style is snake_case; Jira gets its own ids.** `fix_versions` is
  sent as (and read from) Jira's `fixVersions`; single-word fields are
  identical both ways (`summary`, `components`, `duedate`). Both spellings
  of an attribute normalize to the same field, but snake_case is the
  convention.
- **List-of-name fields**: `components`, `fix_versions`, `versions`,
  `affects_versions` take and return lists of names (`["1.0"]`). stint
  wraps writes into `{"name": ...}` objects (a bare list of strings 400s,
  live-verified) and flattens reads down to names.
- **`labels`** takes and returns a bare list of strings, no wrapping.
- **ADF text fields**: `description` (and `environment`) wrap plain
  strings into ADF on write and parse back to text on read; a `dict`
  value is sent as raw ADF (build it with `stint.adf` helpers).
- **`time_tracking`** takes a `TimeTracking` value
  (`original_estimate` / `remaining_estimate`, Jira estimate strings
  like `"30m"`). Writes emit only the set fields; a deliberate clear
  emits `{}` (Jira rejects `null`). Reads hydrate Jira's derived
  object — `remaining_estimate` is Jira-derived when unset, so clearing
  it re-derives from `original_estimate`.
- Others: `reporter`/`assignee` take accountIds and emit
  `{"accountId": ...}`; `priority` takes a name and emits `{"name": ...}`;
  `duedate` takes a date; `parent` takes an issue key (sub-tasks).
- Anything else passes through bare — check the create screen in
  `stint check` catches a misspelling before a real write does.

### Plugin fields (escape hatch)

Field types without a dedicated marker class (sprint, epic link,
third-party app fields) use `plugin_field_type`, which returns a
passthrough field class carrying your type id:

```python
from stint import CustomField, plugin_field_type

SprintField = plugin_field_type("com.pyxis.greenhopper.jira:gh-sprint")
sprint_field = CustomField(alias="sprint", name="Sprint", type=SprintField)


class Task(IssueType):
    __alias__ = "task"
    summary: str
    sprint: Annotated[list[dict] | None, sprint_field] = None
```

Values pass through both ways with no transformation or validation —
the raw Jira wire shape in and out. Jira Software's built-ins
(`gh-sprint`, `gh-epic-link`) normally already exist as locked fields:
declare and `stint stamp` so they alias into state instead of creating.
Team-managed (TMP) schemas reject plugin types at plan time.

## Screens, screen schemes, field configuration

These are company-managed concepts. `Screen` is an ordered list of fields — strings are Jira system field names, `CustomField` instances are your declared fields. `fields=` is the single-tab form. `tabs=` declares named tabs:

```python
from stint import FieldConfiguration, Screen, ScreenScheme, ScreenTab

bug_create_screen = Screen(
    alias="bug_create",
    name="Bug Create Screen",
    fields=["Summary", "Description", "Reporter", severity_field],
)

bug_view_screen = Screen(
    alias="bug_view",
    name="Bug View Screen",
    tabs=[
        ScreenTab(name="Details", fields=["Summary", "Description", "Reporter"]),
        ScreenTab(name="Classification", fields=[severity_field]),
    ],
)

bug_screen_scheme = ScreenScheme(
    alias="bug_screens",
    name="Bug Screen Scheme",
    create=bug_create_screen,  # CMP: separate screens per operation
    edit=bug_edit_screen,
    view=bug_view_screen,
)

bug_field_config = FieldConfiguration(
    alias="bug_fields",
    name="Bug Field Configuration",
    required=["Summary", "Reporter", severity_field],
    hidden=[],  # optional
)
```

A field dropped from a declared screen stays on the live screen until revision runs with `--allow-delete`. Named tabs are matched by name.

`required` and `hidden` are the full set, not a list of additions. On an existing configuration the next revision sets a flag the lists name and clears a flag they drop. Item descriptions are left alone. A custom field that is required or hidden in Jira but not in state is reported and not cleared: the migration has no portable alias for it.

On field schemes a hidden field is absent from the listing. Reflection records every field the scheme did not associate as hidden, so a hide made in the UI is visible to `check` and to the next revision. A flag the schema does not list is cleared, which re-associates the field. A custom field that is not in state is reported and left alone: the migration has no portable alias for it. The first revision against a sparse field scheme therefore associates every other field the schema does not hide. Classic configurations already list every field, so the same clear comes from the listing itself. `stint doctor` prints which API the tenant answers.

## Issue types

`IssueType` subclasses play a **dual role**: Jira-side schema metadata (`__alias__`, `__screen_scheme__`, `__field_configuration__`, ...) and a Pydantic model for the [data plane](querying.md).

```python
from typing import Annotated, Literal
from stint import IssueType


class Bug(IssueType):
    __alias__ = "bug"  # required, stable identity
    __title__ = "Bug"  # defaults to the class name
    __description__ = "Defects in production"
    __avatar__ = 10303  # optional Jira avatar id; omitted leaves the live avatar unmanaged
    __screen_scheme__ = bug_screen_scheme
    __field_configuration__ = bug_field_config

    summary: str  # system field
    severity: Annotated[Literal["S1", "S2", "S3", "S4"], severity_field]  # custom field
    root_cause: Annotated[str | None, root_cause_field] = None  # optional custom field
```

Team-managed work types use the same attribute order as layout order. Bind `__field_configuration__` to mark fields required; `hidden` is company-managed only.

Rules the metaclass enforces at definition time:

- `__alias__` is required and must be unique (re-declaring from the *same module* replaces — that keeps imports from clobbering; a clash from a different module raises `RegistryError`).
- `__avatar__` is an optional positive Jira avatar id. Company-managed create ignores `avatarId` on POST, so stint creates the type and then PUTs the declared id. Team-managed create and layout writes send the declared id. `stint check` warns when a declared avatar drifts.
- Custom-field attributes **must** use `Annotated[T, <CustomField instance>]` so the schema plane can find them.
- Constraining literals (e.g. `Literal["S1", ...]`) ride along: constructed instances are Pydantic-validated against them.

## Projects

```python
from stint import Project


class Platform(Project):
    __key__ = "PLAT"  # required
    __title__ = "Platform"
    __lead__ = "cturner@example.com"
    __lead_role__ = "Browse"  # optional; see note below
    __style__ = "company-managed"  # or the experimental "team-managed"
    __issuetypes__ = [Bug]
```

!!! note
    `__lead__` requires the token owner to hold the "Browse users and groups" permission. Built-in issue types (`Bug`, `Task`, ...) that you reference are **adopted**, not recreated.

!!! note
    `POST /project` grants the lead no project role. Tenants whose default
    permission scheme grants `BROWSE_PROJECTS` only through project roles
    leave the lead unable to see the project they own (Jira's own UI flow
    adds the creator to a role; the REST create does not). Set
    `__lead_role__` to a declared Role alias (or a brownfield Jira role
    name) and stint adds the lead to it during apply. Company-managed
    projects only.

## Security schemes

Issue-security schemes are declared as dataclasses. Member emails resolve
to accountIds at apply time. A `projectRole` member names a declared Role
alias, or a brownfield Jira role name, and apply resolves that to the
role id. A level only grants visibility to its members.

```python
from stint import SecurityLevel, SecurityLevelMember, SecurityScheme

internal_level = SecurityLevel(
    name="Internal Only",
    members=[
        SecurityLevelMember(type="group", name="platform-team"),
        SecurityLevelMember(type="projectRole", name="Developers"),
    ],
)
reporter_level = SecurityLevel(
    name="Reporter Only",
    members=[SecurityLevelMember(type="reporter")],
)

bug_security = SecurityScheme(
    alias="bug_security",
    name="Bug Security",
    levels=[internal_level, reporter_level],
    default_level=internal_level,
)
```

Holders the schema round-trips: `user`, `group`, `projectRole`,
`applicationRole`, `reporter`, `assignee`, `projectLead`. Custom-field holders
(`groupCustomField`, `userCustomField`) are not declarable. `stint check` and
`revision` report them and leave them in place. Removing one would strip a
holder the next revision could not put back.

Removals are destructive. A level or member the schema drops is a warning
until you pass `--allow-delete`. Deleting a level that issues still use
requires a move target, because a delete with nowhere to send those issues
either fails or clears their security:

```python
bug_security = SecurityScheme(
    alias="bug_security",
    name="Bug Security",
    levels=[internal_level],
    default_level=internal_level,
    level_replacements={"Reporter Only": "Internal Only"},
)
```

The key is the removed level's alias or name. The value is a level that
remains. Apply sends that id as Jira's `replaceWith`. With no replacement,
apply deletes the level only after a search proves no issue uses it.

Wire the scheme to a project with `Project.__security_scheme__` (autogenerate
emits the associate) or `op.set_project_issue_security_scheme` in a migration.

## Components and versions

Components and versions belong to one project. Issue fields still store
names; these declarations own the admin objects:

```python
from stint import Component, Version

Component(
    alias="api",
    name="API",
    project="PLAT",
    description="Public API",
    lead="ada@example.com",
    assignee_type="COMPONENT_LEAD",
)
Version(
    alias="v1",
    name="1.0",
    project="PLAT",
    start_date="2026-01-15",
    release_date="2026-03-01",
)
```

`project` is the project key or the `Project` subclass. Apply creates the
object after the project exists. If a same-named object is already on that
project, autogenerate emits `adopt_component` / `adopt_version`. An empty
component `lead` or version date is left unmanaged. Reflect skips a project
that returns 404 on `/project/{key}/component` or `/project/{key}/version`
after the project listing, and warns.

A component or version the schema drops stays in Jira until revision runs
with `--allow-delete`. If issues still use it, declare the remaining object
that inherits those issues:

```python
from stint import ComponentReplacement, VersionReplacement

ComponentReplacement(dropped="api", migrate_to="platform")
VersionReplacement(dropped="v1", migrate_to="v2")
```

Apply sends that target as Jira's `moveIssuesTo` (components) or
`removeAndSwap` (versions). Version delete always uses `removeAndSwap`,
including when no replacement is set. With no replacement, revision warns
and leaves an in-use object in place; apply refuses the delete if issues
still use it.

## Priorities and resolutions

Priority and resolution names are tenant-global catalogs. Declare the
names the schema depends on. Apply creates a missing name, adopts a
live name that already exists, and updates declared description or
priority color. `stint check` still fails when a declared name is
missing:

```python
from stint import Priority, Resolution

Priority(name="High")
Priority(alias="urgent", name="Urgent", description="Drop everything", status_color="#FF0000")
Resolution(name="Fixed")
Resolution(alias="wont_do", name="Won't Do", description="Out of scope")
```

Reflect reads `GET /rest/api/3/priority` and `GET /rest/api/3/resolution`.
Check matches declared names exactly against that catalog. An empty
`description` or `status_color` leaves the live value unmanaged, so
adopting a seeded name does not rewrite Jira's text or color. Create
sends `status_color` or `#808080` because Cloud requires a color, and a
system priority `avatarId` because Cloud requires an avatar.
Keep a stable `alias` when renaming. Dropping a declaration leaves the
live catalog entry in place; `--allow-delete` does not remove it.
Priority schemes are a Jira Premium surface and are out of scope; check
uses the global catalog, not per-project scheme membership.

## Project roles

A role is tenant-global. Mentioning `ProjectRole("Name")` in a grant, a
security level, or `__roles__` does not create it. Declare the role when
stint should create it or adopt one that already exists:

```python
from stint import Role

Role(alias="service_desk", name="Service Desk", description="Customer-facing agents")
```

Holders name a declared role by alias: `ProjectRole("service_desk")`,
`__roles__ = {"service_desk": [...]}`. Renaming `Role.name` then updates
the Jira role, and grants, membership, security members, workflow
restricts, notification recipients, and automation allow-lists follow the
tracked id. The current declared name still matches, so an existing
schema keeps working until that rename. A role the schema does not
declare is still named by its Jira name.

Apply creates the role with no default actors. If the name already exists
(Jira seeds `Administrators`), autogenerate emits `adopt_project_role`
rather than create. A create adopts a live role only when a pending marker
from a prior create attempt is already in state. An empty description
is left alone, so adopting a seeded role does not clear its text.

A role the schema drops stays in Jira until revision runs with
`--allow-delete`. Drop every declared grant, security member, restrict,
`__roles__` entry, and automation writer that still names it first.
If Jira still uses the role, declare the remaining role that inherits
those references:

```python
from stint import Role, RoleReplacement

Role(alias="admins", name="Administrators")
RoleReplacement(dropped="service_desk", migrate_to="admins")
```

Apply sends that target as Jira's `swap`. With no replacement, revision
warns and leaves an in-use role in place; apply refuses the delete if
Jira reports the role is still in use.

## Project role actors (`__roles__`)

Permission schemes and workflow conditions grant access to *roles*, so role
membership is the lever that ties the security model together. Declare who is
in which role on the project:

```python
from stint import Project, Group, Role, User

Role(alias="admins", name="Administrators")
Role(alias="viewers", name="Viewers")


class Tracker(Project):
    __key__ = "TRK"
    __issuetypes__ = [Bug]
    __roles__ = {
        "admins": [User("svc-automation@example.com")],
        "viewers": [Group("all-staff")],
    }
```

Behavior:

- Emails resolve to accountIds at apply time (same user-search API as the
  project lead); a raw accountId passes through. Group names pass through.
- stint reflects each declared role's live actors and diffs membership into
  add/remove actor ops. Actor **removals are destructive**: they are emitted
  only with `--allow-delete`.
- Roles that are **not declared are left alone** (unmanaged), so adopting
  stint on an existing project never wipes its memberships.
- Declaring the lead's role here (with the lead as a `User` actor) is the
  general form of `__lead_role__` — don't set both for the same role.
- Company-managed projects only.

## Permission schemes

"Regular users can read and comment but not edit or transition" is a
permission-scheme statement: `EDIT_ISSUES` and `TRANSITION_ISSUES` granted to
a narrow role, `BROWSE_PROJECTS` and `ADD_COMMENTS` to a wide one.

```python
from stint import PermissionScheme, ProjectRole, Group, Role, User

Role(alias="admins", name="Administrators")
Role(alias="viewers", name="Viewers")

tracker_permissions = PermissionScheme(
    alias="tracker_permissions",
    name="Tracker Permission Scheme",
    copy_from="Default software scheme",  # optional: seed from an existing scheme
    grants={
        "BROWSE_PROJECTS": [ProjectRole("viewers"), ProjectRole("admins")],
        "ADD_COMMENTS": [ProjectRole("viewers"), ProjectRole("admins")],
        "CREATE_ISSUES": [ProjectRole("admins")],
        "EDIT_ISSUES": [ProjectRole("admins")],
        "TRANSITION_ISSUES": [ProjectRole("admins")],
        "ADMINISTER_PROJECTS": [ProjectRole("admins")],
    },
)


class Tracker(Project):
    __permission_scheme__ = tracker_permissions
    __roles__ = {
        "admins": [User("svc-automation@example.com")],
        "viewers": [Group("all-staff")],
    }
```

Holder types: `ProjectRole(alias-or-name)`, `Group(name)`, `User(email-or-accountId)`,
`ApplicationRole(name)` (any logged-in user when unnamed), `Reporter`,
`Assignee`, `ProjectLead`. Grant keys must be built-in Jira project permission
keys or app-defined `appKey__permission` keys; `stint validate` rejects unknown
ones. `stint check` also rejects a declared key that `GET /permissions` does
not list on the tenant.

Grant policy (explicit, no silent default):

- Declared grants are always managed: added when missing.
- With `copy_from`, grants inherited from the source scheme are **unmanaged**
  — they stay even when undeclared, and `engine.check` reports them.
- Without `copy_from`, the scheme is exactly what is declared: undeclared
  live grants are drift, and removing them needs `--allow-delete`.
- The project binding (`PUT /project/{key}/permissionscheme`) is diffed like
  every other scheme binding.

`stint validate` cross-checks `ProjectRole` holders against declared
`Role` aliases and names, and against the project's `__roles__`, so a
typo'd holder doesn't grant to nobody.

## Notification schemes

A notification scheme says who hears about an issue event. Company-managed
projects bind one with `Project.__notification_scheme__`. Team-managed
projects have no classic notification scheme.

```python
from stint import (
    AllWatchers,
    CurrentAssignee,
    Group,
    NotificationScheme,
    ProjectRole,
    Reporter,
    User,
)

tracker_notifications = NotificationScheme(
    alias="tracker_notifications",
    name="Tracker Notification Scheme",
    events={
        "IssueCreated": [CurrentAssignee(), Reporter(), ProjectRole("Administrators")],
        "IssueAssigned": [CurrentAssignee(), AllWatchers()],
        "IssueCommented": [Group("jira-administrators"), User("svc@example.com")],
    },
)


class Tracker(Project):
    __notification_scheme__ = tracker_notifications
```

Standard events are `IssueCreated`, `IssueUpdated`, `IssueAssigned`,
`IssueResolved`, `IssueClosed`, `IssueCommented`, `IssueCommentEdited`,
`IssueReopened`, `IssueDeleted`, `IssueMoved`, `WorkLogged`, `WorkStarted`,
`WorkStopped`, `WorklogUpdated`, `WorklogDeleted`, `GenericEvent`, and
`CommentDeleted`.

Recipient types: `User`, `Group`, `ProjectRole`, `Reporter`, `ProjectLead`,
`CurrentAssignee`, `CurrentUser`, `ComponentLead`, and `AllWatchers`.
Email-address and custom-field recipients are reflected and left unmanaged.

Declared recipients are added when missing. Undeclared managed recipients
are removed only with `--allow-delete`. The project binding uses the same
task-polling pattern as issue-security association: a task response is
polled, and a synchronous project response is treated as done.

## Workflows and workflow schemes

"Regular users can't move this to Done" is a *transition condition*: restrict
the transition to a role, group, user, or permission. Statuses are
tenant-global (referenced by name across workflows); workflows are
company-managed objects referenced by name; a workflow scheme binds a default
workflow plus per-issuetype overrides to the project.

```python
from stint import Status, Transition, Workflow, WorkflowScheme, ProjectRole, Permission, Role

Role(alias="admins", name="Administrators")

open_ = Status("Open", category="new")
in_progress = Status("In Progress")
done = Status("Done", category="done")

tracker_flow = Workflow(
    alias="tracker_flow",
    name="Tracker Workflow",
    statuses=[open_, in_progress, done],
    initial=open_,
    transitions=[
        Transition("Start", from_=[open_], to=in_progress),
        Transition("Close", from_=[in_progress], to=done, restrict_to=[ProjectRole("admins")]),
        Transition("Reopen", from_=[done], to=open_, restrict_to=[Permission("ADMINISTER_PROJECTS")]),
    ],
)

tracker_wfs = WorkflowScheme(alias="tracker_wfs", name="Tracker WFS", default=tracker_flow)


class Tracker(Project):
    __workflow_scheme__ = tracker_wfs
```

Restrict holders: `ProjectRole(alias-or-name)`, `Group(name)`, `User(email)`,
`Permission(key)`. They all map to one aggregate rule
(`system:restrict-issue-transition`) whose criteria are OR-ed — a role member
*or* a group member *or* someone holding the permission may transition.
Role aliases resolve through the tracked id, brownfield role names resolve
to Jira role ids, and group names resolve to group ids at apply time;
unknown holders fail loudly instead of restricting to nobody.

### Status properties

Statuses carry workflow-scoped *properties* — string maps that attach to the
status **within a workflow** (the same tenant-global status reused in another
workflow carries its own). The server-enforced ones make them the whole-issue
lock the Edit screen cannot provide:

```python
tracker_flow = Workflow(
    alias="tracker_flow",
    statuses=[open_, in_progress, done],
    initial=open_,
    transitions=[...],
    status_properties={
        "Open": {"jira.issue.editable": "false"},  # issues in Open are read-only for EVERY caller
    },
)
```

`jira.issue.editable: "false"` blocks issue edits (all fields, REST included)
while an issue sits in that status — enforced server-side, unlike the Edit
screen (see the [locking guide](locking.md)). Property keys are Jira's to
validate at apply time; stint requires string values and keys that name
declared statuses. Declared maps diff like any declared content: drift emits
an `UpdateWorkflow`, live properties on undeclared ("preserved") statuses
ride along untouched, and `engine.check` warns on property drift.

Declared vs. undeclared, per object:

- **Adoption is non-destructive.** A workflow or scheme that already exists
  in Jira is recorded into state without rewriting it: undeclared
  transitions, validators, and postfunctions are preserved (unmanaged), and
  `engine.check` reports drift.
- **Updates are declarative but preserving.** When declared content drifts,
  the update payload sends declared transitions plus every undeclared live
  status and transition verbatim, so Jira's full-replace update semantics
  never delete what the schema doesn't manage.
- **Orphans** (tracked in state, gone from the schema) delete behind
  `--allow-delete` — schemes first, then workflows.
- Jira's implicit `Create` transition into the initial status is always sent
  explicitly; the platform does not auto-add it.

## Workflow scheme binding and status mappings

Binding a scheme to a project being created in the same migration is the
synchronous associate path. Rebinding an **existing** project is different:
Jira runs an async switch task, and statuses that would vanish under the
target scheme require explicit `status_mappings` in the migration.

stint never guesses a mapping. Before any write, the op asks Jira which
statuses would be stranded (`POST /workflowscheme/update/mappings`); if any
are, the op refuses and lists them, and you fill the mapping:

```python
await op.set_project_workflow_scheme(
    project_alias="TRK",
    scheme_alias="tracker_wfs",
    live=True,
    status_mappings={"Legacy Status": "Done"},  # old status name -> new status name
)
```

The task is polled to completion (`GET /task/{id}`; COMPLETE/FAILED), so an
apply either finished the migration or failed visibly.

## Transition lockout guard

Workflow changes can take away a transition the account stint authenticates
as can use today — and services that drive `session.transition()` stop
working. Both the plan-time check (`engine.check`) and the apply-time ops
evaluate: of every transition the account provably can use under the current
restrict set (roles via its project memberships, groups via group-id
resolution, permissions via `/mypermissions`), none may become unusable.
Escape with `--allow-lockout`, like every other guard. Role and permission
holders are only verifiable with project context — bare
`op.update_workflow` calls verify group/account holders; scheme switches
verify everything.

## Lockout guard: never lock out the owning account

Every role-actor removal and permission-grant change can remove the account
stint authenticates as from the project it manages. stint refuses to plan
(and ops refuse to apply) a change that would leave that account without:

- `BROWSE_PROJECTS` and `ADMINISTER_PROJECTS` (role-actor removals), or
- `BROWSE_PROJECTS`, `ADMINISTER_PROJECTS`, `EDIT_ISSUES`,
  `TRANSITION_ISSUES`, `CREATE_ISSUES` (permission-scheme changes).

The evaluation is conservative: group holders count only when the account's
membership is verifiable (its groups are fetched via the user API), and
per-issue holders (`reporter`, `assignee`) never count as evidence of
retention. Escape hatch when you really mean it: `--allow-lockout` on
`stint revision --autogenerate` (baked into the migration's remove ops), or
`allow_lockout=True` on `op.remove_project_role_actor` /
`op.remove_permission_grant` in hand-written migrations. Override the
required set with `--required-permissions`.

## Automation rules and the control-field guard

Some fields are *control* fields the automation depends on. On Jira Cloud
the REST API ignores screens on edit (JRACLOUD-98054), so a screen lock is
cosmetic and anyone holding `EDIT_ISSUES` can write the field anyway. The
practical control left is detect-and-revert with Jira Automation, and
stint manages those rules like every other scheme object: declared,
reflected, diffed, applied, recorded in state by uuid.

Two hard requirements, both measured live (see
`notes/automation_api_research.md` section 6):

- **Every guarded field must sit on the Edit screen.** Automation's Edit
  issue action only writes fields the issue's edit metadata exposes, and
  editmeta follows the Edit screen — a guard on a field off it fires,
  comments, and never restores. `stint validate` rejects such guards.
- **One rule per guarded field.** `fieldChange` carries only the first
  changed value, so a single rule restoring several fields would write the
  first change's old value into all of them. stint expands a multi-field
  guard into one rule per field.

```python
from stint import (
    AutomationRule,
    AutomationRuleScheme,
    Comment,
    ControlFieldGuard,
    EditIssue,
    FieldChanged,
    Group,
    InitiatorNotIn,
    ProjectRole,
    SetField,
    Smart,
    User,
)

guard = ControlFieldGuard(
    alias="trk_control_guard",
    name="TRK: revert control-field edits",
    # Explicit fields, ON the Edit screen. A multi-field guard expands to
    # one rule per field (aliases trk_control_guard.<field>).
    fields=[severity_field],
    allowed_writers=[User("svc-automation@example.com"), ProjectRole("admins")],
    on_violation=["revert", "comment"],  # also "notify" and "webhook"
)

# Typed builders for the common shapes. Validated at declaration and
# rendered to the pinned wire forms (field by ID, SMART/ID operations).
restore_severity = AutomationRule(
    alias="trk_restore_severity",
    name="TRK: restore severity",
    trigger=FieldChanged(fields=[severity_field], actions=["edit"]),
    components=[
        InitiatorNotIn([Group("ops")]),
        EditIssue(operations=[SetField(severity_field, Smart("{{fieldChange.from}}"))]),
        Comment("reverted"),
    ],
    enabled=False,
)

# Escape hatch: a rule exported from the Automation UI, with tenant ids
# replaced by stint references. Use this for catalog shapes the builders
# do not cover.
notify_on_close = AutomationRule(
    alias="trk_notify_on_close",
    name="TRK: notify owner on close",
    payload="automation/notify_on_close.json",  # relative to this file
    refs={"severity": severity_field},  # "{{stint.field.severity}}" -> customfield_NNNNN
    enabled=True,
)

trk_rules = AutomationRuleScheme(
    alias="trk_rules", name="TRK Automation", rules=[guard, restore_severity, notify_on_close]
)


class Tracker(Project):
    __automation_rule_scheme__ = trk_rules  # every rule scopes to the bound projects
```

How the generated guard works:

- **Trigger**: Field value changed on exactly the guarded field ids,
  filtered to edit operations. Create stays allowed (the create screen is
  the authoring surface).
- **Condition**: the initiator is not one of the allowed writers — the
  native user condition (users, groups, project roles). "Allow rule
  trigger" stays off, so the revert cannot re-trigger the rule; Jira's
  loop detection (10 rapid triggers) is not a substitute.
- **Revert**: one Edit issue action restoring the guarded field's previous
  value, keyed by field type (each verified against a live tenant; see
  `scripts/live_gate_022.py`):
  - id-backed fields (selects, user, version, group) restore the raw
    `{{fieldChange.from}}` as a SMART-typed operations entry — ~2s per
    revert. The `changelog` smart value is empty on this trigger.
  - string-backed fields (text, textarea, url, number; the system
    summary/description) restore `{{fieldChange.fromString}}` as a bare
    string: their raw `from` is EMPTY, and a restore from it wipes the
    field while the rule reports success (the 0.21.0 form did exactly
    that — data loss reported as success).
- labels restore through the Edit action's advancedFields
    (`{"fields": {"<field>": {{fieldChange.fromString.split(" ")
    .asJsonStringArray}} }}`): no
    operation form restores labels (rejected at create, or accepted and
    silently dead at runtime). The advancedFields form is build-
    dependent — it restored live on one tenant and silently no-ops on
    another — so pin a labels guard per tenant with
    `scripts/probe_text_labels_restore.py`. `stint check` pins the live
    rule's advancedFields restore form and warns that runtime restore is
    still build-dependent. The full per-type matrix
    (every custom and writable system type, probed and round-tripped)
    is in `notes/automation_api_research.md` section 8; date/datetime,
    the multi-value pickers except multiversion, group, and
    fixVersions/components are dead on the probe build and pin per
    tenant with `scripts/probe_field_type_matrix.py`.
  - system fields always carry `fieldType` (its absence answers 500).
  The field is referenced by id everywhere — the NAME reference the
  Automation UI writes is ambiguous on tenants with duplicate field names
  (three same-named "Severity" fields break UI-built rules). Notifications
  are off, so the bad value does not page watchers twice (and the actor
  needs `ADMINISTER_PROJECTS` to suppress them). Then the optional
  comment, naming the field and the initiator — the comment says a revert
  was ATTEMPTED, not that it landed (Automation reports a skipped-field
  edit as "successful" and still fires the comment); the rule's audit log
  is the proof.

The revert happens after the fact: the bad value exists for seconds, and
both changes appear in history, webhooks, and notifications. Automation
usage is billed in rule runs that perform actions, so on a busy project a
guard costs one run per blocked edit.

Cross-cutting rule: **never let the guard fight the service.** The
authenticated account (the service account) must be among the guard's
`allowed_writers` — `stint validate` flags it and the ops refuse to apply
a guard that would revert the service's own writes (escape with
`--allow-lockout`). A `ProjectRole` writer exempts the account once its
membership in that role on the bound project is verifiable at apply time;
when no project id is resolvable yet, roles never exempt and the error
says so. The rule's actor is always allowed.

An admin managing rules on the service account's behalf — the rule API
needs a Jira-admin token, which service accounts usually should not hold —
is the setup `--allow-lockout` exists for: the guard WILL revert the
admin's own edits to the guarded fields unless the admin is also an
allowed writer. `stint apply` (team-managed), `stint upgrade` and
`stint revision` all accept the flag.

Diff and apply behavior, same rules as the other scheme families:
adoption by exact name (or uuid from state) never rewrites; the payload
diff normalizes server-generated noise so an unchanged schema re-runs
clean; enabled-state and project scope have their own ops (one
multi-project scope, never copies); orphans delete behind
`--allow-delete`, disabled first; undeclared rules on the tenant are left
unmanaged. The rule-management API requires an API token (Forge and OAuth
apps cannot call it) and an administrator-level account — stint probes
that with a read before writing anything and stops on a 403 with a clear
message.

Typed builders cover Field value changed, the initiator user condition
(plus if-block wrappers), Edit issue operations, and Comment. They reject
the forms that save and then silently never run: a smart value in
`advancedFields`, and an operations value typed `ID` that holds a smart
value. The generated `ControlFieldGuard` remains the detect-and-revert
path. The JSON payload stays the escape hatch for catalog shapes the
builders do not model.

### Team-managed projects

The rules are tenant objects scoped by project id — nothing in the
rule-management API distinguishes team-managed from company-managed
projects — so the guard binds to a team-managed `Project` the same way
(`__automation_rule_scheme__`) and reconciles through the team-managed
apply path (`stint apply --dialect jira_cloud_tmp`), reusing the same
cores. Two differences, enforced at declaration:

- **`fields=` is required.** Team-managed projects have no
  company-managed screen objects, so the control-field derivation
  (create/view minus edit) has nothing to derive from — the guard declares
  its fields explicitly.
- **Users and groups only in `allowed_writers`.** Team-managed projects
  have no classic project roles, so `ProjectRole` writers are rejected.

The guard is arguably more valuable there: a team-managed project has no
field-level lock at all (anyone who can edit an issue can edit every
editable field, UI and API alike), so detect-and-revert is the only
control. The runnable version lives in
[`examples/team_managed/vuln_management.py`](https://github.com/curtis-turner/stint/tree/main/examples/team_managed).

`engine.check` uses the guard to split the cosmetic-lock warning: fields
locked off the Edit screen with no guard protecting them warn as before,
guard-protected fields report as info naming the rules, and a drifted
guard warns. Three drift causes: the guard is disabled in Jira, missing
from state or Jira, its declared actor is not in the allow-list, or —
unless the rule was applied with `--allow-lockout` (the choice is
recorded on the rule's state mapping) — the authenticated account is not
in the allow-list, in which case check reports an info instead (an admin
managing the guard on the service's behalf leaves the operator out by
design). `engine.check`
additionally verifies each applied guard can actually restore: it errors
when a guarded field is off the live Edit screen, and warns when the
rule's actor cannot reach the issues (missing `BROWSE_PROJECTS`/
`EDIT_ISSUES`, not a member of the default security level, or lacking
`ADMINISTER_PROJECTS` while notifications are off).
`engine.audit_control_fields` accepts the guard as the allow-list source
and classifies each out-of-band write as reverted (a restore followed) or
unreverted — the ones a service should alert on.

Team-managed projects get the actor half of that at apply time: `stint
check --dialect jira_cloud_tmp --project-key KEY` reports planned drift,
and `stint apply` (plan, `--dry-run`, and the
real apply) runs a guard-actor precheck — the same permission set
(`BROWSE_PROJECTS`/`EDIT_ISSUES`/`ADMINISTER_PROJECTS`, verified with
`POST /permissions/check`), printed as findings with the plan. A missing
Browse/Edit refuses the apply (a guard whose actor cannot reach the
issues is a silent no-op the rule API reports as healthy); missing
Administer warns (every revert pages the watchers); `--allow-lockout`
forces past the refusal. The Edit-screen error cannot be prechecked
there — team-managed projects have no screen objects to verify against.

## Validation and the registry

- [`stint.validate()`](../api/validate.md) collects human-readable problems (project → issue type, screen → custom field, scheme → screen, ...) without raising.
- [`stint.validate_or_raise()`](../api/validate.md) raises `ConfigurationError` on the first batch of problems.
- The [`registry`](../api/registry.md) singleton tracks every declared object by alias; the CLI `stint validate` command runs checks against a schema module with **no network calls**.

Everything here lands in the [state file](migrations.md#the-state-file) when migrations apply — the alias → id map that powers migrations and JQL later.
