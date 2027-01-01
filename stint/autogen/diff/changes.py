"""Change records emitted by schema diff."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    pass


# ── Change records ──────────────────────────────────────────────────
@dataclass
class Change:
    """One operation that the emitted migration must run. Subclasses below
    are flat dataclasses; the emit module renders each to an op-call string.
    """

    pass


# Custom fields
@dataclass
class CreateCustomField(Change):
    alias: str
    name: str
    type_id: str
    description: str
    options: tuple[str, ...]
    searcher_key: str = ""
    child_options: Mapping[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass
class UpdateCustomField(Change):
    alias: str
    name: str | None = None
    description: str | None = None
    searcher_key: str | None = None


@dataclass
class AddCustomFieldOption(Change):
    field_alias: str
    value: str
    # Cascading child option: the parent option VALUE it hangs under.
    parent: str | None = None
    # Named FieldContext alias. None means the global/default context.
    context: str | None = None


@dataclass
class RemoveCustomFieldOption(Change):
    field_alias: str
    value: str
    # Cascading child option: the parent option VALUE it hangs under.
    parent: str | None = None
    context: str | None = None


@dataclass
class DeleteCustomField(Change):
    alias: str


@dataclass
class CreateCustomFieldContext(Change):
    field_alias: str
    alias: str
    name: str
    description: str = ""
    projects: tuple[str, ...] = ()
    issue_types: tuple[str, ...] = ()
    options: tuple[str, ...] = ()
    child_options: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    default: Any = None
    type_id: str = ""


@dataclass
class UpdateCustomFieldContext(Change):
    field_alias: str
    alias: str
    name: str | None = None
    description: str | None = None
    projects: tuple[str, ...] | None = None
    issue_types: tuple[str, ...] | None = None


@dataclass
class DeleteCustomFieldContext(Change):
    field_alias: str
    alias: str


@dataclass
class SetCustomFieldContextDefault(Change):
    field_alias: str
    value: Any
    type_id: str
    context: str | None = None


# Issue types
@dataclass
class CreateIssueType(Change):
    alias: str
    name: str
    description: str
    subtask: bool
    avatar: str | None = None


@dataclass
class UpdateIssueType(Change):
    alias: str
    name: str | None = None
    description: str | None = None
    avatar: str | None = None


@dataclass
class DeleteIssueType(Change):
    alias: str


# Screens
@dataclass
class CreateScreen(Change):
    alias: str
    name: str
    description: str


@dataclass
class AddScreenTab(Change):
    screen_alias: str
    tab_name: str


@dataclass
class AddScreenTabField(Change):
    screen_alias: str
    tab_name: str
    field_alias: str  # custom-field alias OR system field name (string)


@dataclass
class RemoveScreenTabField(Change):
    screen_alias: str
    tab_name: str
    field_alias: str  # custom-field alias, system field name, or live field id


@dataclass
class RemoveScreenTab(Change):
    screen_alias: str
    tab_name: str


@dataclass
class UpdateScreen(Change):
    alias: str
    name: str | None = None
    description: str | None = None


@dataclass
class DeleteScreen(Change):
    alias: str


# Screen schemes
@dataclass
class CreateScreenScheme(Change):
    alias: str
    name: str
    description: str
    screens: dict[str, str]  # op -> screen alias


@dataclass
class UpdateScreenScheme(Change):
    alias: str
    name: str | None = None
    description: str | None = None
    screens: dict[str, str] | None = None


@dataclass
class DeleteScreenScheme(Change):
    alias: str


# Field configurations
@dataclass
class CreateFieldConfiguration(Change):
    alias: str
    name: str
    description: str


@dataclass
class UpdateFieldConfiguration(Change):
    alias: str
    name: str | None = None
    description: str | None = None


@dataclass
class SetFieldConfigurationItem(Change):
    fc_alias: str
    field_alias: str
    required: bool
    hidden: bool
    description: str = ""


@dataclass
class DeleteFieldConfiguration(Change):
    alias: str


# Issue-type screen schemes
@dataclass
class CreateIssueTypeScheme(Change):
    alias: str
    name: str
    description: str
    issuetypes: tuple[str, ...]  # ordered issuetype aliases
    default_issuetype: str  # alias; must be in ``issuetypes``


@dataclass
class UpdateIssueTypeScheme(Change):
    alias: str
    name: str | None = None
    description: str | None = None
    default_issuetype: str | None = None
    issuetypes: tuple[str, ...] | None = None


@dataclass
class DeleteIssueTypeScheme(Change):
    alias: str


# Issue type screen schemes
@dataclass
class CreateIssueTypeScreenScheme(Change):
    alias: str
    name: str
    description: str
    mappings: dict[str, str]  # issuetype alias (or "default") -> screen-scheme alias


@dataclass
class UpdateIssueTypeScreenScheme(Change):
    alias: str
    name: str | None = None
    description: str | None = None
    mappings: dict[str, str] | None = None


@dataclass
class DeleteIssueTypeScreenScheme(Change):
    alias: str


# Field configuration schemes
@dataclass
class CreateFieldConfigurationScheme(Change):
    alias: str
    name: str
    description: str
    mappings: dict[str, str]


@dataclass
class UpdateFieldConfigurationScheme(Change):
    alias: str
    name: str | None = None
    description: str | None = None
    mappings: dict[str, str] | None = None


@dataclass
class DeleteFieldConfigurationScheme(Change):
    alias: str


@dataclass
class DeleteIssueSecurityScheme(Change):
    alias: str


# Projects
@dataclass
class CreateProject(Change):
    alias: str
    key: str
    name: str
    project_type_key: str
    lead: str
    description: str
    lead_role: str | None = None


@dataclass
class UpdateProject(Change):
    alias: str
    name: str | None = None
    lead: str | None = None
    description: str | None = None


@dataclass
class SetProjectIssueTypeScheme(Change):
    project_alias: str
    scheme_alias: str


@dataclass
class SetProjectIssueTypeScreenScheme(Change):
    project_alias: str
    scheme_alias: str


@dataclass
class SetProjectFieldConfigurationScheme(Change):
    project_alias: str
    scheme_alias: str


@dataclass
class SetProjectIssueSecurityScheme(Change):
    project_alias: str
    scheme_alias: str


@dataclass
class SetProjectPermissionScheme(Change):
    project_alias: str
    scheme_alias: str


@dataclass
class SetProjectNotificationScheme(Change):
    project_alias: str
    scheme_alias: str


# Workflows / workflow schemes
@dataclass(frozen=True)
class WorkflowTransitionSpec:
    """One declared transition inside a workflow change.

    ``restrict_to`` holders carry the *declared* values (role name, group
    name, email or accountId, permission key); ops resolve them to Jira's
    restrict-rule form (comma-separated roleIds/groupIds/permissionKeys)
    at apply time.
    """

    name: str
    from_statuses: tuple[str, ...]  # status names; empty = GLOBAL transition
    to_status: str  # status name
    restrict_to: tuple[tuple[str, str], ...] = ()  # (holder_type, declared parameter)
    description: str = ""


@dataclass
class CreateWorkflow(Change):
    alias: str
    name: str
    description: str
    statuses: tuple[tuple[str, str, str], ...]  # (name, category, description) declaration order
    initial: str  # status name
    transitions: tuple[WorkflowTransitionSpec, ...]  # declared order
    # Workflow-scoped status properties, sparse: only statuses the schema
    # declares properties for, as (status name, ((key, value), ...)).
    status_properties: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = ()


@dataclass
class AdoptWorkflow(Change):
    """Record an existing (reflected) workflow into state without rewriting
    it. Adoption is non-destructive: undeclared transitions, validators and
    postfunctions stay; drift is reported by engine.check."""

    alias: str
    name: str


@dataclass
class UpdateWorkflow(Change):
    alias: str
    name: str
    statuses: tuple[tuple[str, str, str], ...]  # declared statuses (name, category, description)
    initial: str
    transitions: tuple[WorkflowTransitionSpec, ...]
    version_id: str = ""  # optimistic-locking DocumentVersion from reflect
    version_number: int = 0
    preserve_statuses: tuple[str, ...] = ()  # live status names kept (undeclared)
    preserve_transitions: tuple[dict[str, Any], ...] = ()  # raw reflected transitions kept
    status_properties: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = ()  # sparse, declared only


@dataclass
class DeleteWorkflow(Change):
    alias: str


@dataclass
class CreateWorkflowScheme(Change):
    alias: str
    name: str
    description: str
    default_workflow: str  # workflow alias
    mappings: tuple[tuple[str, str], ...]  # (issuetype alias, workflow alias)


@dataclass
class AdoptWorkflowScheme(Change):
    alias: str
    name: str


@dataclass
class UpdateWorkflowScheme(Change):
    alias: str
    name: str | None = None
    description: str | None = None
    default_workflow: str | None = None
    mappings: tuple[tuple[str, str], ...] | None = None  # full desired mapping set


@dataclass
class DeleteWorkflowScheme(Change):
    alias: str


@dataclass
class SetProjectWorkflowScheme(Change):
    """Bind (or rebind) a project's workflow scheme.

    ``live=False`` — the project is being created in this same migration
    (no issues yet): the sync associate endpoint runs.

    ``live=True`` — the project already exists: Jira runs an async switch
    task. ``status_mappings`` maps old status name → new status name for
    issues that would otherwise be stranded; Jira dictates *which*
    statuses require mapping (the op reads it and refuses to guess), and
    the operator fills the values in the migration before applying.
    """

    project_alias: str
    scheme_alias: str
    live: bool = True
    status_mappings: tuple[tuple[str, str], ...] = ()  # (old status name, new status name)


# Automation rules
@dataclass
class CreateAutomationRule(Change):
    alias: str
    name: str
    description: str
    payload: dict[str, Any]  # rule JSON, {{stint.*}} placeholders intact
    scope_projects: tuple[str, ...] = ()  # bound project keys (ARIs resolved at apply)
    refs: tuple[tuple[str, str, str], ...] = ()  # (ref name, kind, declared value)
    enabled: bool = True
    is_guard: bool = False
    allowed_writers: tuple[tuple[str, str], ...] = ()  # guards: (kind, declared value)
    actor: str | None = None  # declared actor email/accountId (None = A4J app actor)


@dataclass
class AdoptAutomationRule(Change):
    """Record an existing (reflected, exact-name match) rule into state
    without rewriting it; drift is reported by engine.check."""

    alias: str
    name: str


@dataclass
class UpdateAutomationRule(Change):
    alias: str
    name: str
    description: str  # the op's description param overrides the payload's
    payload: dict[str, Any]  # declared payload, placeholders intact
    scope_projects: tuple[str, str] | tuple[str, ...] = ()
    refs: tuple[tuple[str, str, str], ...] = ()
    enabled: bool = True
    is_guard: bool = False
    allowed_writers: tuple[tuple[str, str], ...] = ()
    actor: str | None = None


@dataclass
class SetAutomationRuleState(Change):
    alias: str
    enabled: bool


@dataclass
class SetAutomationRuleScope(Change):
    """Pin a rule's project scope to the scheme's bound projects (one
    multi-project scope, never copies). Project ids resolve at apply."""

    alias: str
    scope_projects: tuple[str, ...] = ()  # project keys


@dataclass
class DeleteAutomationRule(Change):
    """Delete an undeclared rule: disable first (the API refuses enabled
    rules), then delete. Behind ``--allow-delete`` like every destructive
    op."""

    alias: str


# Project role actors
@dataclass
class AddProjectRoleActor(Change):
    project_alias: str
    role_name: str
    actor_type: str  # "user" or "group"
    actor_value: str  # declared email/accountId/group name (resolved at apply time)


@dataclass
class RemoveProjectRoleActor(Change):
    project_alias: str
    role_name: str
    actor_type: str  # "user" or "group"
    actor_parameter: str  # resolved accountId/group name (from reflection)


@dataclass
class CreateProjectRole(Change):
    """Create a tenant-global role. No default actors."""

    alias: str
    name: str
    description: str = ""


@dataclass
class AdoptProjectRole(Change):
    """Record an existing role's id. Does not create, and does not delete."""

    alias: str
    name: str
    role_id: str


@dataclass
class UpdateProjectRole(Change):
    """Rename or redescribe a role stint already tracks.

    ``description`` is None when the declaration left it empty (do not
    manage). A name change is a schema-driven rename of a role we own
    by alias, not a delete-and-recreate.
    """

    alias: str
    name: str | None = None
    description: str | None = None


@dataclass
class DeleteProjectRole(Change):
    """Delete a tracked role the schema dropped.

    ``migrate_to`` is the remaining role's alias or name when
    ``RoleReplacement`` names one. Empty means apply deletes the role
    only when Jira reports it is unused; otherwise the migration fails.
    """

    alias: str
    migrate_to: str = ""


@dataclass
class CreatePriority(Change):
    """Create a tenant priority. Cloud requires a status color."""

    alias: str
    name: str
    description: str = ""
    status_color: str = ""


@dataclass
class AdoptPriority(Change):
    """Record an existing priority's id. Does not create."""

    alias: str
    name: str
    priority_id: str


@dataclass
class UpdatePriority(Change):
    """Rename, redescribe, or recolor a priority stint already tracks.

    ``description`` and ``status_color`` are None when the declaration
    left them empty (do not manage).
    """

    alias: str
    name: str | None = None
    description: str | None = None
    status_color: str | None = None


@dataclass
class CreateResolution(Change):
    """Create a tenant resolution."""

    alias: str
    name: str
    description: str = ""


@dataclass
class AdoptResolution(Change):
    """Record an existing resolution's id. Does not create."""

    alias: str
    name: str
    resolution_id: str


@dataclass
class UpdateResolution(Change):
    """Rename or redescribe a resolution stint already tracks.

    ``description`` is None when the declaration left it empty.
    """

    alias: str
    name: str | None = None
    description: str | None = None


@dataclass
class CreateComponent(Change):
    alias: str
    name: str
    project_alias: str
    description: str = ""
    lead: str = ""
    assignee_type: str = "PROJECT_DEFAULT"


@dataclass
class AdoptComponent(Change):
    alias: str
    name: str
    project_alias: str
    component_id: str


@dataclass
class UpdateComponent(Change):
    alias: str
    name: str | None = None
    description: str | None = None
    lead: str | None = None
    assignee_type: str | None = None


@dataclass
class DeleteComponent(Change):
    alias: str
    migrate_to: str = ""


@dataclass
class CreateVersion(Change):
    alias: str
    name: str
    project_alias: str
    description: str = ""
    start_date: str = ""
    release_date: str = ""
    released: bool = False
    archived: bool = False


@dataclass
class AdoptVersion(Change):
    alias: str
    name: str
    project_alias: str
    version_id: str


@dataclass
class UpdateVersion(Change):
    alias: str
    name: str | None = None
    description: str | None = None
    start_date: str | None = None
    release_date: str | None = None
    released: bool | None = None
    archived: bool | None = None


@dataclass
class ReleaseVersion(Change):
    alias: str
    release_date: str | None = None


@dataclass
class DeleteVersion(Change):
    alias: str
    migrate_to: str = ""


# Permission schemes
@dataclass
class CreatePermissionScheme(Change):
    alias: str
    name: str
    description: str
    copy_from: str | None
    grants: tuple[tuple[str, str, str], ...]  # (permission, holder_type, declared parameter)


@dataclass
class UpdatePermissionScheme(Change):
    alias: str
    name: str | None = None
    description: str | None = None


@dataclass
class AddPermissionGrant(Change):
    scheme_alias: str
    permission: str
    holder_type: str
    holder_parameter: str  # declared value; resolved at apply time


@dataclass
class RemovePermissionGrant(Change):
    scheme_alias: str
    permission: str
    holder_type: str
    holder_parameter: str  # resolved value (from reflection)


@dataclass
class DeletePermissionScheme(Change):
    alias: str


# Notification schemes
@dataclass
class CreateNotificationScheme(Change):
    alias: str
    name: str
    description: str
    notifications: tuple[tuple[str, str, str], ...]  # (event_id, type, declared parameter)


@dataclass
class UpdateNotificationScheme(Change):
    alias: str
    name: str | None = None
    description: str | None = None


@dataclass
class AddNotification(Change):
    scheme: str
    event: str
    notification_type: str
    parameter: str


@dataclass
class RemoveNotification(Change):
    scheme: str
    event: str
    notification_type: str
    parameter: str


@dataclass
class DeleteNotificationScheme(Change):
    alias: str


# Issue security schemes
@dataclass
class CreateIssueSecurityScheme(Change):
    alias: str
    name: str
    description: str
    levels: tuple[tuple[str, str, str], ...]  # (alias, name, description), declaration order
    default_level: str | None  # level alias; applied inline as isDefault on create


@dataclass
class UpdateIssueSecurityScheme(Change):
    alias: str
    name: str | None = None
    description: str | None = None


@dataclass
class AddSecurityLevel(Change):
    scheme_alias: str
    level_alias: str
    level_name: str
    description: str = ""
    is_default: bool = False


@dataclass
class AddSecurityLevelMember(Change):
    scheme_alias: str
    level_alias: str
    member_type: str  # canonical holder type
    member_value: str  # declared parameter (role name, email, group name, or "")


@dataclass
class UpdateSecurityLevel(Change):
    """Rename or redescribe a level already tracked in state."""

    scheme_alias: str
    level_alias: str
    name: str | None = None
    description: str | None = None


@dataclass
class RemoveSecurityLevelMember(Change):
    """Drop one live member that the schema no longer declares.

    ``member_value`` is the resolved holder parameter from reflection (role
    id, accountId, group name, or "" for parameterless holders). ``member_id``
    is Jira's member id, which the delete endpoint requires. Emitted only
    with ``allow_delete``, and only for holder types the schema can declare.
    """

    scheme_alias: str
    level_alias: str
    member_type: str
    member_value: str
    member_id: str


@dataclass
class RemoveSecurityLevel(Change):
    """Delete a live level the schema no longer declares.

    ``replace_with`` is the remaining level's designation when
    ``SecurityScheme.level_replacements`` names one. Empty means the apply
    op deletes the level only after a search proves no issue uses it.
    ``project_keys`` scopes that search to projects bound to the scheme.
    """

    scheme_alias: str
    level_alias: str
    level_id: str
    level_name: str
    replace_with: str = ""
    project_keys: tuple[str, ...] = ()


@dataclass
class SetDefaultSecurityLevel(Change):
    scheme_alias: str
    level_alias: str


@dataclass
class ClearDefaultSecurityLevel(Change):
    """Reset a scheme's default level to *none*.

    Jira then creates issues with no issue-security level, which — unlike a
    level with no members — is visible to everyone who can browse the
    project. Needed because "remove the default" has no schema spelling
    other than ``default_level=None``; before this, a declared default could
    be set but never unset, so every new issue stayed locked behind it.
    """

    scheme_alias: str


@dataclass
class DeleteProject(Change):
    alias: str
    key: str


# ── Diff result ──────────────────────────────────────────────────────
@dataclass
class DiffResult:
    changes: list[Change] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def __len__(self) -> int:
        return len(self.changes)

    def __bool__(self) -> bool:
        return bool(self.changes)

    def __iter__(self):
        return iter(self.changes)


__all__ = [
    "AddCustomFieldOption",
    "AddNotification",
    "AddPermissionGrant",
    "AddProjectRoleActor",
    "AddScreenTab",
    "AddScreenTabField",
    "AddSecurityLevel",
    "AddSecurityLevelMember",
    "AdoptAutomationRule",
    "AdoptComponent",
    "AdoptPriority",
    "AdoptProjectRole",
    "AdoptResolution",
    "AdoptVersion",
    "AdoptWorkflow",
    "AdoptWorkflowScheme",
    "Change",
    "ClearDefaultSecurityLevel",
    "CreateAutomationRule",
    "CreateComponent",
    "CreateCustomField",
    "CreateCustomFieldContext",
    "CreateFieldConfiguration",
    "CreateFieldConfigurationScheme",
    "CreateIssueSecurityScheme",
    "CreateIssueType",
    "CreateIssueTypeScheme",
    "CreateIssueTypeScreenScheme",
    "CreateNotificationScheme",
    "CreatePermissionScheme",
    "CreatePriority",
    "CreateProject",
    "CreateProjectRole",
    "CreateResolution",
    "CreateScreen",
    "CreateScreenScheme",
    "CreateVersion",
    "CreateWorkflow",
    "CreateWorkflowScheme",
    "DeleteAutomationRule",
    "DeleteComponent",
    "DeleteCustomField",
    "DeleteCustomFieldContext",
    "DeleteFieldConfiguration",
    "DeleteFieldConfigurationScheme",
    "DeleteIssueSecurityScheme",
    "DeleteIssueType",
    "DeleteIssueTypeScheme",
    "DeleteIssueTypeScreenScheme",
    "DeleteNotificationScheme",
    "DeletePermissionScheme",
    "DeleteProject",
    "DeleteProjectRole",
    "DeleteScreen",
    "DeleteScreenScheme",
    "DeleteVersion",
    "DeleteWorkflow",
    "DeleteWorkflowScheme",
    "DiffResult",
    "ReleaseVersion",
    "RemoveCustomFieldOption",
    "RemoveNotification",
    "RemovePermissionGrant",
    "RemoveProjectRoleActor",
    "RemoveScreenTab",
    "RemoveScreenTabField",
    "RemoveSecurityLevel",
    "RemoveSecurityLevelMember",
    "SetAutomationRuleScope",
    "SetAutomationRuleState",
    "SetCustomFieldContextDefault",
    "SetDefaultSecurityLevel",
    "SetFieldConfigurationItem",
    "SetProjectFieldConfigurationScheme",
    "SetProjectIssueSecurityScheme",
    "SetProjectIssueTypeScheme",
    "SetProjectIssueTypeScreenScheme",
    "SetProjectNotificationScheme",
    "SetProjectPermissionScheme",
    "SetProjectWorkflowScheme",
    "UpdateAutomationRule",
    "UpdateComponent",
    "UpdateCustomField",
    "UpdateCustomFieldContext",
    "UpdateFieldConfiguration",
    "UpdateFieldConfigurationScheme",
    "UpdateIssueSecurityScheme",
    "UpdateIssueType",
    "UpdateIssueTypeScheme",
    "UpdateIssueTypeScreenScheme",
    "UpdateNotificationScheme",
    "UpdatePermissionScheme",
    "UpdatePriority",
    "UpdateProject",
    "UpdateProjectRole",
    "UpdateResolution",
    "UpdateScreen",
    "UpdateScreenScheme",
    "UpdateSecurityLevel",
    "UpdateVersion",
    "UpdateWorkflow",
    "UpdateWorkflowScheme",
    "WorkflowTransitionSpec",
]
