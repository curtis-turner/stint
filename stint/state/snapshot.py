"""In-memory snapshots of Jira state. Dialect-agnostic shape.

A snapshot is what the dialect produces when asked to reflect. The planner
diffs the desired schema against a snapshot to produce a plan of operations.
The state file persists the alias-to-Jira-ID mappings between runs.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any


def _frozen_mapping(value: Mapping | None) -> Mapping:
    """A read-only view over a snapshot dict field.

    L17: snapshots were ``frozen=True`` but carried plain dicts — shallow
    immutability. In-place mutation would corrupt later comparisons within
    the same run. Wrap a copy at construction; every consumer reads only.
    """
    return MappingProxyType(dict(value or {}))


@dataclass(frozen=True)
class ServerInfoSnapshot:
    """Subset of `GET /rest/api/{2,3}/serverInfo` that stint cares about."""

    deployment_type: str  # "Cloud"; legacy state files may still hold "Server"
    version: str  # e.g. a Cloud build string
    base_url: str  # the server-reported base URL


@dataclass(frozen=True)
class CustomFieldContextSnapshot:
    """One live custom-field context, with its bindings, options, and default."""

    id: str
    name: str
    description: str = ""
    is_global: bool = False
    is_any_issue_type: bool = True
    project_ids: tuple[str, ...] = ()
    issue_type_ids: tuple[str, ...] = ()
    options: Mapping[str, str] = field(default_factory=dict)
    child_options: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    # Normalized Python default. None means Jira reported no default.
    default: Any = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "project_ids", tuple(self.project_ids))
        object.__setattr__(self, "issue_type_ids", tuple(self.issue_type_ids))
        object.__setattr__(self, "options", _frozen_mapping(self.options))
        object.__setattr__(
            self,
            "child_options",
            {p: _frozen_mapping(c) for p, c in self.child_options.items()},
        )


@dataclass(frozen=True)
class CustomFieldSnapshot:
    """One Jira custom field, with its options if it is a select-style type."""

    id: str  # e.g. "customfield_10042"
    name: str  # display name in Jira
    type_id: str  # e.g. "...customfieldtypes:select"
    options: Mapping[str, str] = field(default_factory=dict)  # option name -> option id
    # Cascading select only: parent option name -> (child option name -> child
    # option id), parsed from the flat option list via ``optionId``.
    child_options: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    description: str = ""  # TMP reflect fills this; CMP endpoints omit it
    # None = reflection did not report it (dialect gap; skip comparison).
    # ""   = reported as missing → field has search template None.
    searcher_key: str | None = None
    # Every live context. ``options`` / ``child_options`` stay the global
    # (or first) context so existing callers keep working.
    contexts: tuple[CustomFieldContextSnapshot, ...] = ()
    default: Any = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "options", _frozen_mapping(self.options))
        object.__setattr__(
            self,
            "child_options",
            {p: _frozen_mapping(c) for p, c in self.child_options.items()},
        )
        object.__setattr__(self, "contexts", tuple(self.contexts))


@dataclass(frozen=True)
class IssueTypeSnapshot:
    """A Jira global issuetype (CMP) or project-scoped issuetype (TMP).

    ``project_scoped`` is True for team-managed (next-gen) issue types, which
    Jira's ``scope`` field marks ``PROJECT``. They cannot be managed through the
    global ``/issuetype`` endpoints, and a tenant can hold several same-named
    project-scoped types (one per TMP project) alongside the global one, so
    name-matching must ignore them.
    """

    id: str
    name: str
    description: str = ""
    subtask: bool = False
    project_scoped: bool = False
    avatar_id: str = ""


@dataclass(frozen=True)
class ProjectSnapshot:
    """A Jira Cloud project. ``style`` is ``classic`` (CMP) or
    ``next-gen`` (TMP)."""

    id: str
    key: str
    name: str
    lead: str | None = None
    project_type_key: str = ""  # e.g. "software", "business"
    style: str = "classic"  # "classic" or "next-gen"
    # /project/search carries the description; populated by CMP reflect. TMP
    # snapshots (built from the work-type context) leave it "" — description
    # checks there are skipped (see diff's project section, L21).
    description: str = ""
    # Resolved separately via /project/{key}/issuetypescreenscheme and
    # /project/{key}/fieldconfigurationscheme. Empty on TMP and on projects
    # using the global defaults.
    issuetype_scheme_id: str | None = None
    issuetype_screen_scheme_id: str | None = None
    field_configuration_scheme_id: str | None = None
    issue_security_scheme_id: str | None = None
    permission_scheme_id: str | None = None
    notification_scheme_id: str | None = None
    # Bound workflow scheme id; "" when the project is on the Default
    # Workflow Scheme (which has no id in Jira).
    workflow_scheme_id: str = ""
    # role name -> actors; only roles stint reflects (all roles of the
    # project). Read-only view, frozen at construction.
    roles: Mapping[str, tuple[RoleActorSnapshot, ...]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "roles", _frozen_mapping(self.roles))


@dataclass(frozen=True)
class ScreenTabSnapshot:
    """A tab inside a screen. Field order matters and is preserved."""

    id: str
    name: str
    fields: tuple[str, ...] = ()  # ordered field IDs as they appear on the tab


@dataclass(frozen=True)
class ScreenSnapshot:
    id: str
    name: str
    description: str = ""
    tabs: tuple[ScreenTabSnapshot, ...] = ()


@dataclass(frozen=True)
class ScreenSchemeSnapshot:
    """Maps Jira screen operations (default/create/edit/view) to screen IDs."""

    id: str
    name: str
    description: str = ""
    # operation -> screen id; operations: "default", "create", "edit", "view"
    mappings: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "mappings", _frozen_mapping(self.mappings))


@dataclass(frozen=True)
class IssueTypeScreenSchemeMappingSnapshot:
    issuetype_id: str  # numeric issuetype id, or "default" for the fallback
    screen_scheme_id: str


@dataclass(frozen=True)
class IssueTypeScreenSchemeSnapshot:
    id: str
    name: str
    description: str = ""
    mappings: tuple[IssueTypeScreenSchemeMappingSnapshot, ...] = ()


@dataclass(frozen=True)
class FieldConfigurationItemSnapshot:
    field_id: str
    required: bool = False
    hidden: bool = False
    description: str = ""


@dataclass(frozen=True)
class FieldConfigurationSnapshot:
    id: str
    name: str
    description: str = ""
    items: Mapping[str, FieldConfigurationItemSnapshot] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "items", _frozen_mapping(self.items))


@dataclass(frozen=True)
class FieldConfigurationSchemeMappingSnapshot:
    issuetype_id: str
    field_configuration_id: str


@dataclass(frozen=True)
class FieldConfigurationSchemeSnapshot:
    id: str
    name: str
    description: str = ""
    mappings: tuple[FieldConfigurationSchemeMappingSnapshot, ...] = ()


@dataclass(frozen=True)
class IssueTypeSchemeSnapshot:
    """A Jira IssueTypeScheme: the set of issuetypes available within a
    project. Project ← IssueTypeScheme binding is reflected onto
    ``ProjectSnapshot.issuetype_scheme_id``.
    """

    id: str
    name: str
    description: str = ""
    issuetype_ids: tuple[str, ...] = ()  # ordered Jira issuetype IDs
    default_issuetype_id: str | None = None


@dataclass(frozen=True)
class RoleActorSnapshot:
    """One actor (user or group) of a project role.

    ``type`` is normalized to ``"user"`` or ``"group"`` (Jira reports
    ``atlassian-user-role-actor`` / ``atlassian-group-role-actor``).
    ``parameter`` is the accountId (user) or group name (group) that
    actor add/remove and diff compare against.
    """

    id: str  # Jira actor id
    type: str  # "user" or "group"
    name: str = ""  # display name
    parameter: str = ""  # accountId or group name


@dataclass(frozen=True)
class PermissionGrantSnapshot:
    """One grant of a permission scheme: holder + permission key."""

    id: str  # Jira grant id (needed for removals)
    permission: str  # e.g. "BROWSE_PROJECTS"
    holder_type: str  # e.g. "projectRole", "group", "user", "reporter"
    holder_parameter: str = ""  # role id, group name, accountId, ...


@dataclass(frozen=True)
class PermissionSchemeSnapshot:
    """A Jira permission scheme with its grants."""

    id: str
    name: str
    description: str = ""
    grants: tuple[PermissionGrantSnapshot, ...] = ()


@dataclass(frozen=True)
class NotificationSnapshot:
    """One recipient on one notification-scheme event."""

    id: str
    event_id: str
    notification_type: str
    parameter: str = ""


@dataclass(frozen=True)
class NotificationSchemeSnapshot:
    """A Jira notification scheme with its event recipients."""

    id: str
    name: str
    description: str = ""
    notifications: tuple[NotificationSnapshot, ...] = ()


@dataclass
class SecurityLevelMemberSnapshot:
    """A member (user or group) of an issue security level."""

    type: str  # "user" or "group"
    id: str  # e.g. "5b10ac8b86e24b0016d46e0f" or "12345" for groups
    name: str  # display name
    parameter: str = ""  # Jira's holder.parameter: group name or accountId
    # Jira internal holder format: {"type": "user", "parameter": "grace", "user": {...}}
    # or {"type": "group", "parameter": "administrators", "group": {...}}


@dataclass
class SecurityLevelSnapshot:
    """A security level within an issue security scheme.

    The ``id`` is optional in schema declarations; it is populated from Jira
    during ``reflect``.  When used as a plain declaration (e.g. in an example
    or test) the ``id`` may be omitted.
    """

    id: str  # e.g. "10021"
    name: str  # e.g. "Reporter Only"
    description: str = ""
    is_default: bool = False
    members: tuple[SecurityLevelMemberSnapshot, ...] = field(default_factory=tuple)


@dataclass
class SecuritySchemeSnapshot:
    """An issue security scheme with its security levels.

    The ``id`` is optional in schema declarations; it is populated from Jira
    during ``reflect``.

    Additional schema-declaration fields (not stored in Jira directly):
    - ``project``: links this scheme to a project
    - ``default_level``: the default security level name
    - ``alias``: a user-friendly alias/identifier for the scheme
    """

    id: str = ""  # e.g. "10000"; optional in schema declarations
    name: str = ""  # e.g. "Default Issue Security Scheme"
    alias: str | None = None  # user-friendly alias/identifier
    description: str = ""
    default_security_level_id: str | None = None
    levels: list[SecurityLevelSnapshot] = field(default_factory=list)  # ordered list of levels
    project: str | None = None  # project key this scheme is attached to
    default_level: str | None = None  # default security level name


@dataclass
class TransitionRuleSnapshot:
    """One condition/validator/postfunction rule on a transition, as
    reflected. Parsed into a tree by the reflector; only conditions are
    structured (validators/postfunctions are kept opaque so adoption
    preserves them)."""

    kind: str  # "condition" | "validator" | "postfunction"
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class TransitionSnapshot:
    """One workflow transition as reflected."""

    id: str
    name: str
    from_statuses: tuple[str, ...] = ()  # status names
    to_status: str = ""  # status name ("" on the create transition)
    is_initial: bool = False  # Jira's auto-added create transition
    conditions: dict[str, Any] | None = None  # raw rules.conditions payload
    validators: tuple[TransitionRuleSnapshot, ...] = ()
    postfunctions: tuple[TransitionRuleSnapshot, ...] = ()
    screen_id: str | None = None
    # The full reflected TransitionUpdateDTO payload, verbatim. Update ops
    # send undeclared transitions back in this form so the declarative
    # replace never deletes them (preservation, unmanaged).
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class WorkflowStatusSnapshot:
    """A status inside a workflow as reflected."""

    id: str
    name: str
    category: str = "indeterminate"  # new | indeterminate | done
    description: str = ""
    scope: str = "GLOBAL"  # GLOBAL or PROJECT:<projectId>


@dataclass
class WorkflowSnapshot:
    """A workflow as reflected (statuses + transitions + rules)."""

    id: str  # new-model UUID (company-managed bulk APIs reference by id)
    name: str
    description: str = ""
    scope: str = "GLOBAL"  # GLOBAL or PROJECT:<projectId>
    statuses: tuple[WorkflowStatusSnapshot, ...] = ()
    transitions: tuple[TransitionSnapshot, ...] = ()
    is_draft: bool = False
    # Optimistic-locking version (DocumentVersion). Required by
    # POST /workflows/update; captured from create/search responses.
    version_id: str = ""
    version_number: int = 0
    # Workflow-scoped status properties, keyed by status NAME (the
    # properties attach to the status reference *inside this workflow*;
    # the same status in another workflow carries its own). Empty maps
    # are omitted so the diff compares declared-vs-reflected cleanly.
    status_properties: dict[str, dict[str, str]] = field(default_factory=dict)


@dataclass
class WorkflowSchemeSnapshot:
    """A workflow scheme as reflected: default workflow + issuetype mappings.

    Reflected from the classic scheme APIs, which reference workflows by
    name; ``default_workflow``/``mappings`` values are workflow names.
    """

    id: str
    name: str
    description: str = ""
    default_workflow: str = ""  # workflow name
    mappings: dict[str, str] = field(default_factory=dict)  # issueTypeId -> workflow name
    is_draft: bool = False


@dataclass
class StatusSnapshot:
    """A tenant-global status."""

    id: str
    name: str
    category: str = "indeterminate"  # new | indeterminate | done
    description: str = ""
    scope: str = "GLOBAL"  # GLOBAL or PROJECT:<projectId>


@dataclass
class AutomationRuleSnapshot:
    """One automation rule as reflected.

    ``payload`` is the full ``GET rule/{uuid}`` rule body verbatim (the
    diff normalizes it). ``unreadable`` is set when that GET returned 404:
    the summary is kept, and the diff must not treat the empty payload as
    the live rule.
    """

    uuid: str
    name: str
    state: str = "ENABLED"  # ENABLED | DISABLED
    scope_apis: tuple[str, ...] = ()  # ruleScopeARIs, as returned
    payload: dict[str, Any] = field(default_factory=dict)
    unreadable: bool = False


@dataclass(frozen=True)
class PrioritySnapshot:
    """One live issue priority from ``GET /rest/api/3/priority``."""

    id: str
    name: str
    description: str = ""
    status_color: str = ""


@dataclass(frozen=True)
class ResolutionSnapshot:
    """One live issue resolution from ``GET /rest/api/3/resolution``."""

    id: str
    name: str
    description: str = ""


@dataclass(frozen=True)
class ComponentSnapshot:
    """One live project component."""

    id: str
    name: str
    description: str = ""
    project_key: str = ""
    project_id: str = ""
    lead_account_id: str = ""
    assignee_type: str = "PROJECT_DEFAULT"
    issue_count: int = 0


@dataclass(frozen=True)
class VersionSnapshot:
    """One live project version."""

    id: str
    name: str
    description: str = ""
    project_key: str = ""
    project_id: str = ""
    start_date: str = ""
    release_date: str = ""
    released: bool = False
    archived: bool = False
    issue_count: int = 0


@dataclass
class Snapshot:
    """Full reflected state of a Jira instance (subset stint manages)."""

    server_info: ServerInfoSnapshot
    custom_fields: dict[str, CustomFieldSnapshot] = field(default_factory=dict)
    issuetypes: dict[str, IssueTypeSnapshot] = field(default_factory=dict)
    projects: dict[str, ProjectSnapshot] = field(default_factory=dict)  # keyed by project key
    screens: dict[str, ScreenSnapshot] = field(default_factory=dict)
    screen_schemes: dict[str, ScreenSchemeSnapshot] = field(default_factory=dict)
    issuetype_schemes: dict[str, IssueTypeSchemeSnapshot] = field(default_factory=dict)
    issuetype_screen_schemes: dict[str, IssueTypeScreenSchemeSnapshot] = field(default_factory=dict)
    field_configurations: dict[str, FieldConfigurationSnapshot] = field(default_factory=dict)
    field_configuration_schemes: dict[str, FieldConfigurationSchemeSnapshot] = field(default_factory=dict)
    security_schemes: dict[str, SecuritySchemeSnapshot] = field(default_factory=dict)
    permission_schemes: dict[str, PermissionSchemeSnapshot] = field(default_factory=dict)
    notification_schemes: dict[str, NotificationSchemeSnapshot] = field(default_factory=dict)
    # Workflows keyed by name (the Cloud bulk APIs reference workflows by
    # name; ids exist but names are the stable handle across schemes).
    workflows: dict[str, WorkflowSnapshot] = field(default_factory=dict)
    workflow_schemes: dict[str, WorkflowSchemeSnapshot] = field(default_factory=dict)
    statuses: dict[str, StatusSnapshot] = field(default_factory=dict)  # keyed by name
    # Automation rules keyed by uuid (the rule-management APIs' handle; the
    # state file maps declared aliases to uuids).
    automation_rules: dict[str, AutomationRuleSnapshot] = field(default_factory=dict)
    # Global project-role name -> role id map (GET /rest/api/3/role). Used to
    # compare permission-scheme grants whose holder is a projectRole: Jira's
    # holder parameter is the role id, declarations name the role.
    project_roles: dict[str, str] = field(default_factory=dict)
    # Same keys as ``project_roles``. Empty string means the payload omitted
    # a description. A declared Role with an empty description does not
    # treat that as drift.
    project_role_descriptions: dict[str, str] = field(default_factory=dict)
    # Components and versions keyed by Jira id. Project-scoped; stamp and
    # diff match by (project key, name).
    components: dict[str, ComponentSnapshot] = field(default_factory=dict)
    versions: dict[str, VersionSnapshot] = field(default_factory=dict)
    # Tenant-global catalogs keyed by Jira id. Check matches declared
    # Priority / Resolution names against these; stint does not write them.
    priorities: dict[str, PrioritySnapshot] = field(default_factory=dict)
    resolutions: dict[str, ResolutionSnapshot] = field(default_factory=dict)
