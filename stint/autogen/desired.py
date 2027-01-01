"""Build a DesiredSnapshot from the schema registry.

The desired snapshot has the same shape as the reflected Snapshot but is built
from Pydantic class declarations rather than HTTP reflection. The diff
algorithm compares the two.

ITSS and FCS are derived per-project: each Project gets one synthesized ITSS
(alias `{project_key}_itss`) and one synthesized FCS (alias `{project_key}_fcs`),
with `default` mapped to the first issuetype's screen scheme / field config.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from stint.exceptions import RegistryError
from stint.fields import CustomField
from stint.holders import HolderKind
from stint.registry import registry as default_registry
from stint.schema.permissions import holder_jira_type, holder_parameter
from stint.schema.roles import Group, User
from stint.schema.workflows import Permission, ProjectRole, Status

if TYPE_CHECKING:
    from stint.registry import Registry
    from stint.schema.field_config import FieldConfiguration
    from stint.schema.project import Project
    from stint.schema.screen import Screen, ScreenScheme


@dataclass(frozen=True)
class DesiredFieldContext:
    alias: str
    name: str
    description: str
    projects: tuple[str, ...]
    issue_types: tuple[str, ...]
    options: tuple[str, ...]
    child_options: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    default: Any = None


@dataclass(frozen=True)
class DesiredCustomField:
    alias: str
    name: str
    type_id: str
    description: str
    options: tuple[str, ...]  # ordered
    searcher_key: str = ""
    # Cascading select: parent option value -> child option values (ordered).
    child_options: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    contexts: tuple[DesiredFieldContext, ...] = ()
    default: Any = None


@dataclass(frozen=True)
class DesiredIssueType:
    alias: str
    name: str
    description: str
    subtask: bool = False
    avatar: str | None = None


@dataclass(frozen=True)
class DesiredScreenTab:
    """One declared screen tab. Field order preserved."""

    name: str
    field_refs: tuple[str, ...]  # system field names OR custom-field aliases


@dataclass(frozen=True)
class DesiredScreen:
    alias: str
    name: str
    description: str
    tabs: tuple[DesiredScreenTab, ...]
    # False when the schema used ``fields=`` and stint synthesized one
    # implicit ``Fields`` tab. True when the schema declared ``tabs=``.
    explicit_tabs: bool = False


@dataclass(frozen=True)
class DesiredScreenScheme:
    alias: str
    name: str
    description: str
    screens: dict[str, str]  # op ("default","create","edit","view") -> screen alias


@dataclass(frozen=True)
class DesiredFieldConfigurationItem:
    field_alias: str
    required: bool = False
    hidden: bool = False


def declared_field_configuration_items(fc: Any) -> tuple[DesiredFieldConfigurationItem, ...]:
    """The required and hidden lists, as items.

    A field named in both lists is emitted twice. The diff collapses that
    pair and treats hidden as the winner, matching the dialect.
    """
    items: list[DesiredFieldConfigurationItem] = []
    for ref in fc.required:
        field_alias = ref.alias if isinstance(ref, CustomField) else str(ref)
        items.append(DesiredFieldConfigurationItem(field_alias=field_alias, required=True, hidden=False))
    for ref in fc.hidden:
        field_alias = ref.alias if isinstance(ref, CustomField) else str(ref)
        items.append(DesiredFieldConfigurationItem(field_alias=field_alias, required=False, hidden=True))
    return tuple(items)


@dataclass(frozen=True)
class DesiredFieldConfiguration:
    alias: str
    name: str
    description: str
    items: tuple[DesiredFieldConfigurationItem, ...]


@dataclass(frozen=True)
class DesiredIssueTypeScreenScheme:
    alias: str
    name: str
    description: str
    # issuetype alias (or "default") -> screen-scheme alias
    mappings: dict[str, str]


@dataclass(frozen=True)
class DesiredIssueTypeScheme:
    """An IssueTypeScheme: the set of issuetypes available in a project. Stint
    synthesizes one per Project from its ``__issuetypes__`` list."""

    alias: str
    name: str
    description: str
    issuetypes: tuple[str, ...]  # ordered issuetype aliases
    default_issuetype: str  # one of the entries in ``issuetypes``


@dataclass(frozen=True)
class DesiredFieldConfigurationScheme:
    alias: str
    name: str
    description: str
    # issuetype alias (or "default") -> field-configuration alias
    mappings: dict[str, str]


@dataclass(frozen=True)
class DesiredSecurityLevelMember:
    type: str  # canonical holder type (user, group, projectRole, ...)
    value: str  # declared parameter; "" for reporter/assignee/projectLead


@dataclass(frozen=True)
class DesiredSecurityLevel:
    alias: str  # declaration designation (SecurityLevel.id, or name)
    name: str  # Jira level name
    description: str
    is_default: bool
    members: tuple[DesiredSecurityLevelMember, ...]


@dataclass(frozen=True)
class DesiredSecurityScheme:
    alias: str
    name: str
    description: str
    levels: tuple[DesiredSecurityLevel, ...]  # declaration order
    default_level: str | None  # level alias, or None
    project: str | None  # project key (alias) hint from Project.__security_scheme__
    # removed level alias/name -> remaining level designation
    level_replacements: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class DesiredComponent:
    alias: str
    name: str
    project: str
    description: str
    lead: str
    assignee_type: str


@dataclass(frozen=True)
class DesiredVersion:
    alias: str
    name: str
    project: str
    description: str
    start_date: str
    release_date: str
    released: bool
    archived: bool


@dataclass(frozen=True)
class DesiredRole:
    """A declared ``Role``: the object, not the per-project actors."""

    alias: str
    name: str
    description: str


@dataclass(frozen=True)
class DesiredPriority:
    """A declared tenant priority."""

    alias: str
    name: str
    description: str
    status_color: str


@dataclass(frozen=True)
class DesiredResolution:
    """A declared tenant resolution."""

    alias: str
    name: str
    description: str


@dataclass(frozen=True)
class DesiredRoleActors:
    """A declared ``Project.__roles__`` entry: role alias or name -> declared actors.

    ``actors`` entries are ``(type, value)`` pairs where ``type`` is
    ``"user"`` or ``"group"`` and ``value`` is the declared email/accountId
    or group name (emails resolve at apply time).
    """

    role_name: str
    actors: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class DesiredPermissionGrant:
    """One declared permission-scheme grant.

    ``holder_parameter`` is the *declared* value: Role alias or brownfield
    project role name, user email/accountId, group name, or "" for
    parameterless holders. Ops resolve aliases through the tracked id,
    brownfield role names to role ids, and emails to accountIds at apply
    time.
    """

    permission: str
    holder_type: str
    holder_parameter: str


@dataclass(frozen=True)
class DesiredPermissionScheme:
    alias: str
    name: str
    description: str
    copy_from: str | None
    grants: tuple[DesiredPermissionGrant, ...]  # declaration order
    project: str | None  # project key (alias) hint from Project.__permission_scheme__


@dataclass(frozen=True)
class DesiredNotificationScheme:
    alias: str
    name: str
    description: str
    # (event_id, notification_type, declared parameter), declaration order
    notifications: tuple[tuple[str, str, str], ...]


@dataclass(frozen=True)
class DesiredWorkflowStatus:
    """One declared status on a workflow (tenant-global by name).

    ``properties`` carries the workflow-scoped status properties declared
    for this workflow's node of the status (Jira stores them per status
    *reference inside the workflow*, not on the tenant-global status).
    """

    name: str
    category: str  # new | indeterminate | done
    description: str = ""
    properties: tuple[tuple[str, str], ...] = ()  # (key, value), declaration order


@dataclass(frozen=True)
class DesiredTransitionRestrict:
    """One declared transition restrict holder.

    ``holder_type`` uses the permission-scheme vocabulary (``projectRole``,
    ``group``, ``user``, ``permission``); ``holder_parameter`` is the
    declared value (role name / group name / email or accountId /
    permission key). Ops resolve role names to role ids and emails to
    accountIds at apply time.
    """

    holder_type: str
    holder_parameter: str


@dataclass(frozen=True)
class DesiredTransition:
    """One declared workflow transition."""

    name: str
    from_statuses: tuple[str, ...]  # status names, declaration order
    to_status: str  # status name
    restrict_to: tuple[DesiredTransitionRestrict, ...] = ()
    description: str = ""


@dataclass(frozen=True)
class DesiredWorkflow:
    alias: str
    name: str
    description: str
    statuses: tuple[DesiredWorkflowStatus, ...]  # declaration order
    initial: str  # status name
    transitions: tuple[DesiredTransition, ...]  # declaration order


@dataclass(frozen=True)
class DesiredWorkflowScheme:
    alias: str
    name: str
    description: str
    default: str  # workflow alias
    mappings: tuple[tuple[str, str], ...]  # (issuetype alias, workflow alias), declaration order
    project: str | None  # project key (alias) hint from Project.__workflow_scheme__


@dataclass(frozen=True)
class DesiredAutomationRule:
    """One declared automation rule (``AutomationRule`` or the generated
    ``ControlFieldGuard`` payload).

    ``payload`` is the rule JSON with ``{{stint.*}}`` placeholders intact.
    ``refs`` are (name, kind, declared value) triples — ops resolve them at
    apply time (custom-field aliases from state, emails to accountIds,
    role/group names to ids). ``scope_projects`` comes from the scheme's
    bound projects (project keys); create and the scope op resolve ids at
    apply. Guards carry ``allowed_writers`` (kind, declared value) so apply
    can enforce the never-fight-the-service rule. ``actor`` is the declared
    "Run rule as" email/accountId, None = Jira's A4J app actor.
    """

    alias: str
    name: str
    description: str
    payload: dict[str, Any]
    refs: tuple[tuple[str, str, str], ...] = ()
    enabled: bool = True
    is_guard: bool = False
    allowed_writers: tuple[tuple[str, str], ...] = ()
    scope_projects: tuple[str, ...] = ()
    actor: str | None = None


@dataclass(frozen=True)
class DesiredProject:
    alias: str  # uses project key
    key: str
    name: str
    project_type_key: str
    lead: str
    description: str
    style: str  # "company-managed" or "team-managed"
    issuetype_scheme: str | None  # alias
    issuetype_screen_scheme: str | None  # alias
    field_configuration_scheme: str | None  # alias
    security_scheme: str | None  # alias
    permission_scheme: str | None = None  # alias
    workflow_scheme: str | None = None  # alias
    lead_role: str | None = None  # project role name the lead is added to (CMP only)
    roles: tuple[DesiredRoleActors, ...] = ()  # declared __roles__, declaration order
    automation_rule_scheme: str | None = None  # alias
    notification_scheme: str | None = None  # alias


@dataclass
class DesiredSnapshot:
    custom_fields: dict[str, DesiredCustomField] = field(default_factory=dict)
    issuetypes: dict[str, DesiredIssueType] = field(default_factory=dict)
    screens: dict[str, DesiredScreen] = field(default_factory=dict)
    screen_schemes: dict[str, DesiredScreenScheme] = field(default_factory=dict)
    issuetype_schemes: dict[str, DesiredIssueTypeScheme] = field(default_factory=dict)
    issuetype_screen_schemes: dict[str, DesiredIssueTypeScreenScheme] = field(
        default_factory=dict,
    )
    field_configurations: dict[str, DesiredFieldConfiguration] = field(
        default_factory=dict,
    )
    field_configuration_schemes: dict[str, DesiredFieldConfigurationScheme] = field(
        default_factory=dict,
    )
    security_schemes: dict[str, DesiredSecurityScheme] = field(default_factory=dict)
    project_roles: dict[str, DesiredRole] = field(default_factory=dict)
    priorities: dict[str, DesiredPriority] = field(default_factory=dict)
    resolutions: dict[str, DesiredResolution] = field(default_factory=dict)
    # dropped role alias/name -> remaining role alias/name
    role_replacements: dict[str, str] = field(default_factory=dict)
    components: dict[str, DesiredComponent] = field(default_factory=dict)
    versions: dict[str, DesiredVersion] = field(default_factory=dict)
    component_replacements: dict[str, str] = field(default_factory=dict)
    version_replacements: dict[str, str] = field(default_factory=dict)
    permission_schemes: dict[str, DesiredPermissionScheme] = field(default_factory=dict)
    notification_schemes: dict[str, DesiredNotificationScheme] = field(default_factory=dict)
    workflows: dict[str, DesiredWorkflow] = field(default_factory=dict)
    workflow_schemes: dict[str, DesiredWorkflowScheme] = field(default_factory=dict)
    automation_rules: dict[str, DesiredAutomationRule] = field(default_factory=dict)
    projects: dict[str, DesiredProject] = field(default_factory=dict)


SYSTEM_FIELD_NAMES = {
    "Summary",
    "Description",
    "Reporter",
    "Assignee",
    "Priority",
    "Created",
    "Updated",
    "Status",
    "Resolution",
    "Labels",
    "Components",
    "Fix Version/s",
    "Affects Version/s",
    "Due Date",
    "Environment",
    "Issue Type",
}


@dataclass(frozen=True)
class _Scope:
    """Which registry entries a desired snapshot may include."""

    projects: dict[str, type[Project]]
    issuetypes: frozenset[str]  # aliases
    custom_fields: frozenset[str]  # aliases
    screens: frozenset[str]  # aliases
    screen_schemes: frozenset[str]  # aliases
    field_configurations: frozenset[str]  # aliases
    security_schemes: frozenset[str]  # aliases
    permission_schemes: frozenset[str]  # aliases
    notification_schemes: frozenset[str]  # aliases
    workflows: frozenset[str]  # aliases
    workflow_schemes: frozenset[str]  # aliases
    automation_rules: frozenset[str]  # aliases
    automation_rule_schemes: frozenset[str]  # aliases
    project_roles: frozenset[str]  # Role aliases
    priorities: frozenset[str]
    resolutions: frozenset[str]
    components: frozenset[str]
    versions: frozenset[str]


def _scope_registry(reg: Registry, project_module: str | None) -> _Scope:
    """Compute the inclusion set for a desired snapshot.

    Unscoped (``project_module=None``): the whole registry, the historical
    behavior. Scoped: only the ``Project`` classes defined in
    ``project_module`` (matched on ``__module__``), plus everything reachable
    from them -- their issuetypes, the custom fields those issuetypes
    declare, and the screens/screen schemes/field configurations referenced
    along the way. Importing a sibling schema module (the documented reuse
    pattern) must not leak its projects into an autogenerated migration.

    Declared-but-not-yet-wired objects are also included when their
    declaring module matches ``project_module`` (M5): a Screen/CustomField
    declared in the schema but not referenced by any scheme must not be
    scoped out, or it lands in state as an "orphan" diff reports forever
    (and deletes under --allow-delete). Declaring module is recorded by the
    registry at registration time (``_declared_module``)."""
    if project_module is None:
        return _Scope(
            projects=dict(reg.projects),
            issuetypes=frozenset(reg.issuetypes),
            custom_fields=frozenset(reg.custom_fields),
            screens=frozenset(reg.screens),
            screen_schemes=frozenset(reg.screen_schemes),
            field_configurations=frozenset(reg.field_configurations),
            security_schemes=frozenset(reg.security_schemes),
            permission_schemes=frozenset(reg.permission_schemes),
            notification_schemes=frozenset(reg.notification_schemes),
            workflows=frozenset(reg.workflows),
            workflow_schemes=frozenset(reg.workflow_schemes),
            automation_rules=frozenset(reg.automation_rules),
            automation_rule_schemes=frozenset(reg.automation_rule_schemes),
            project_roles=frozenset(reg.roles),
            priorities=frozenset(reg.priorities),
            resolutions=frozenset(reg.resolutions),
            components=frozenset(reg.components),
            versions=frozenset(reg.versions),
        )
    projects = {k: cls for k, cls in reg.projects.items() if cls.__module__ == project_module}
    it_classes = [it for cls in projects.values() for it in getattr(cls, "__issuetypes__", [])]
    field_aliases = {cf.alias for it in it_classes for cf in it.__custom_field_map__.values()}
    # ScreenScheme / FieldConfiguration are mutable dataclasses (not hashable);
    # ScreenScheme / FieldConfiguration are mutable dataclasses (not hashable);
    # dedupe by id() and resolve aliases once at the end.
    schemes_by_id: dict[int, ScreenScheme] = {}
    for it in it_classes:
        ss: ScreenScheme | None = getattr(it, "__screen_scheme__", None)
        if ss is not None:
            schemes_by_id[id(ss)] = ss
    schemes = list(schemes_by_id.values())
    screens: list[Screen] = []
    for scheme in schemes:
        for s in (scheme.create, scheme.edit, scheme.view):
            if id(s) not in {id(x) for x in screens}:
                screens.append(s)
    field_aliases |= {ref.alias for s in screens for ref in s.fields if isinstance(ref, CustomField)}
    fcs_by_id: dict[int, FieldConfiguration] = {}
    for it in it_classes:
        fc: FieldConfiguration | None = getattr(it, "__field_configuration__", None)
        if fc is not None:
            fcs_by_id[id(fc)] = fc
    fcs = list(fcs_by_id.values())
    field_aliases |= {ref.alias for fc in fcs for ref in (*fc.required, *fc.hidden) if isinstance(ref, CustomField)}

    def _declared_in_module(obj: object) -> bool:
        return getattr(obj, "_declared_module", "") == project_module

    field_aliases |= {a for a, cf in reg.custom_fields.items() if _declared_in_module(cf)}
    # Standalone declarations must reach their CustomFields in turn (a local
    # Screen refers to them), or the screen's refs would not resolve.
    for scr in reg.screens.values():
        if _declared_in_module(scr):
            if scr.alias not in {s.alias for s in screens}:
                screens.append(scr)
            field_aliases |= {ref.alias for ref in scr.fields if isinstance(ref, CustomField)}
    schemes.extend(scheme for scheme in reg.screen_schemes.values() if _declared_in_module(scheme))
    fcs.extend(fc for fc in reg.field_configurations.values() if _declared_in_module(fc))
    # Security schemes reach the scope two ways: referenced by a scoped
    # Project's __security_scheme__, and declared-but-not-yet-wired in the
    # schema module itself (M5 rule, so a declared scheme is diffed instead
    # of silently ignored).
    security_schemes = {
        scheme.alias
        for proj_cls in projects.values()
        if (scheme := getattr(proj_cls, "__security_scheme__", None)) is not None
    }
    security_schemes |= {alias for alias, scheme in reg.security_schemes.items() if _declared_in_module(scheme)}
    # Permission schemes reach the scope the same two ways as security
    # schemes: referenced by a scoped Project's __permission_scheme__, and
    # declared-but-not-yet-wired in the schema module itself (M5 rule).
    permission_schemes = {
        scheme.alias
        for proj_cls in projects.values()
        if (scheme := getattr(proj_cls, "__permission_scheme__", None)) is not None
    }
    permission_schemes |= {alias for alias, scheme in reg.permission_schemes.items() if _declared_in_module(scheme)}
    notification_schemes = {
        scheme.alias
        for proj_cls in projects.values()
        if (scheme := getattr(proj_cls, "__notification_scheme__", None)) is not None
    }
    notification_schemes |= {alias for alias, scheme in reg.notification_schemes.items() if _declared_in_module(scheme)}
    # Workflows reach the scope like permission schemes: referenced by a
    # scoped Project's __workflow_scheme__ (via the scheme's default and
    # mappings), and declared-but-not-yet-wired in the schema module.
    workflow_schemes = {
        scheme.alias
        for proj_cls in projects.values()
        if (scheme := getattr(proj_cls, "__workflow_scheme__", None)) is not None
    }
    workflow_schemes |= {alias for alias, scheme in reg.workflow_schemes.items() if _declared_in_module(scheme)}
    workflows: set[str] = set()
    for alias in workflow_schemes:
        scheme = reg.workflow_schemes[alias]
        if scheme.default is not None:
            workflows.add(scheme.default.alias)
        workflows.update(w.alias for w in (scheme.mappings or {}).values())
    workflows |= {alias for alias, workflow in reg.workflows.items() if _declared_in_module(workflow)}
    # Automation rule schemes reach the scope like the other scheme families:
    # referenced by a scoped Project's __automation_rule_scheme__, plus
    # declared-but-not-yet-wired in the schema module (M5 rule). The rules a
    # scoped scheme carries come along with it.
    automation_rule_schemes = {
        scheme.alias
        for proj_cls in projects.values()
        if (scheme := getattr(proj_cls, "__automation_rule_scheme__", None)) is not None
    }
    automation_rule_schemes |= {
        alias for alias, scheme in reg.automation_rule_schemes.items() if _declared_in_module(scheme)
    }
    automation_rules: set[str] = set()
    for alias in automation_rule_schemes:
        automation_rules.update(rule.alias for rule in reg.automation_rule_schemes[alias].rules)
    automation_rules |= {alias for alias, rule in reg.automation_rules.items() if _declared_in_module(rule)}
    # Roles are tenant-global. A declaration in the schema module is in
    # scope even when no project references the name yet (M5). A grant that
    # merely mentions ProjectRole does not create a Role.
    project_roles = {alias for alias, role in reg.roles.items() if _declared_in_module(role)}
    # Priorities and resolutions are tenant-global, like roles. A declaration
    # in the schema module is in scope even when no project references it.
    priorities = {alias for alias, item in reg.priorities.items() if _declared_in_module(item)}
    resolutions = {alias for alias, item in reg.resolutions.items() if _declared_in_module(item)}
    scoped_keys = set(projects)
    components = {
        alias
        for alias, component in reg.components.items()
        if _declared_in_module(component) or str(getattr(component, "project", "")) in scoped_keys
    }
    versions = {
        alias
        for alias, version in reg.versions.items()
        if _declared_in_module(version) or str(getattr(version, "project", "")) in scoped_keys
    }
    return _Scope(
        projects=projects,
        issuetypes=frozenset(getattr(it, "__alias__", "") for it in it_classes),
        custom_fields=frozenset(field_aliases),
        screens=frozenset(s.alias for s in screens),
        screen_schemes=frozenset(scheme.alias for scheme in schemes),
        field_configurations=frozenset(fc.alias for fc in fcs),
        security_schemes=frozenset(security_schemes),
        permission_schemes=frozenset(permission_schemes),
        notification_schemes=frozenset(notification_schemes),
        workflows=frozenset(workflows),
        workflow_schemes=frozenset(workflow_schemes),
        automation_rules=frozenset(automation_rules),
        automation_rule_schemes=frozenset(automation_rule_schemes),
        project_roles=frozenset(project_roles),
        priorities=frozenset(priorities),
        resolutions=frozenset(resolutions),
        components=frozenset(components),
        versions=frozenset(versions),
    )


def build_desired_snapshot(
    registry: Registry | None = None,
    *,
    project_module: str | None = None,
) -> DesiredSnapshot:
    """Walk the registry and assemble a complete desired snapshot.

    The default registry is the process-wide one populated by class definition.
    Pass an explicit registry for isolation in tests. Pass ``project_module``
    to scope the snapshot to the Project classes defined in that module (see
    ``_scope_registry``).
    """
    reg = registry or default_registry
    scope = _scope_registry(reg, project_module)
    desired = DesiredSnapshot()

    # ── Custom fields ────────────────────────────────────────────────
    for alias, cf in reg.custom_fields.items():
        if alias not in scope.custom_fields:
            continue
        desired.custom_fields[alias] = DesiredCustomField(
            alias=alias,
            name=cf.name,
            type_id=cf.type.jira_type_id,
            description=cf.description,
            options=tuple(cf.options),
            searcher_key=cf.type.searcher_key,
            child_options={p: tuple(c) for p, c in cf.child_options.items()},
            contexts=tuple(
                DesiredFieldContext(
                    alias=ctx.alias,
                    name=ctx.name,
                    description=ctx.description,
                    projects=tuple(ctx.projects),
                    issue_types=tuple(ctx.issue_types),
                    options=tuple(cf.options if ctx.options is None else ctx.options),
                    child_options={
                        p: tuple(c)
                        for p, c in (cf.child_options if ctx.child_options is None else ctx.child_options).items()
                    },
                    default=ctx.default,
                )
                for ctx in cf.contexts
            ),
            default=cf.default,
        )

    # ── Issue types ──────────────────────────────────────────────────
    for alias, it_cls in reg.issuetypes.items():
        if alias not in scope.issuetypes:
            continue
        desired.issuetypes[alias] = DesiredIssueType(
            alias=alias,
            name=getattr(it_cls, "__title__", alias),
            description=getattr(it_cls, "__description__", "") or "",
            subtask=getattr(it_cls, "__subtask__", False),
            avatar=(str(avatar) if (avatar := getattr(it_cls, "__avatar__", None)) is not None else None),
        )

    # ── Screens ──────────────────────────────────────────────────────
    for alias, scr in reg.screens.items():
        if alias not in scope.screens:
            continue
        tabs: list[DesiredScreenTab] = []
        for tab in scr.tabs:
            field_refs: list[str] = []
            for ref in tab.fields:
                if isinstance(ref, CustomField):
                    field_refs.append(ref.alias)  # marker: resolve via state at apply time
                else:
                    field_refs.append(str(ref))  # system field
            tabs.append(DesiredScreenTab(name=tab.name, field_refs=tuple(field_refs)))
        desired.screens[alias] = DesiredScreen(
            alias=alias,
            name=scr.name,
            description=scr.description,
            tabs=tuple(tabs),
            explicit_tabs=scr._explicit_tabs,
        )

    # ── Screen schemes ───────────────────────────────────────────────
    for alias, ss in reg.screen_schemes.items():
        if alias not in scope.screen_schemes:
            continue
        # Map the user's create/edit/view to Jira's default/create/edit/view.
        # Default falls back to view (matches Jira's "no override" behavior).
        screens = {
            "default": ss.view.alias,
            "create": ss.create.alias,
            "edit": ss.edit.alias,
            "view": ss.view.alias,
        }
        desired.screen_schemes[alias] = DesiredScreenScheme(
            alias=alias,
            name=ss.name,
            description=ss.description,
            screens=screens,
        )

    # ── Field configurations ─────────────────────────────────────────
    for alias, fc in reg.field_configurations.items():
        if alias not in scope.field_configurations:
            continue
        desired.field_configurations[alias] = DesiredFieldConfiguration(
            alias=alias,
            name=fc.name,
            description=fc.description,
            items=declared_field_configuration_items(fc),
        )

    # ── Projects + derived IssueTypeScheme / ITSS / FCS / security ───
    security_scheme_of_project: dict[str, str] = {}
    permission_scheme_of_project: dict[str, str] = {}
    notification_scheme_of_project: dict[str, str] = {}
    workflow_scheme_of_project: dict[str, str] = {}
    automation_scheme_of_project: dict[str, str] = {}
    for project_key, proj_cls in scope.projects.items():
        if (linked := getattr(proj_cls, "__security_scheme__", None)) is not None:
            security_scheme_of_project[project_key] = linked.alias
        if (linked_perm := getattr(proj_cls, "__permission_scheme__", None)) is not None:
            permission_scheme_of_project[project_key] = linked_perm.alias
        if (linked_note := getattr(proj_cls, "__notification_scheme__", None)) is not None:
            notification_scheme_of_project[project_key] = linked_note.alias
        if (linked_flow := getattr(proj_cls, "__workflow_scheme__", None)) is not None:
            workflow_scheme_of_project[project_key] = linked_flow.alias
        if (linked_auto := getattr(proj_cls, "__automation_rule_scheme__", None)) is not None:
            automation_scheme_of_project[project_key] = linked_auto.alias
    for project_key, proj_cls in scope.projects.items():
        issuetypes = list(getattr(proj_cls, "__issuetypes__", []))
        its_alias = _derive_its(desired, project_key, issuetypes)
        itss_alias = _derive_itss(desired, project_key, issuetypes)
        fcs_alias = _derive_fcs(desired, project_key, issuetypes)
        desired.projects[project_key] = DesiredProject(
            alias=project_key,
            key=project_key,
            name=getattr(proj_cls, "__title__", project_key),
            project_type_key=getattr(proj_cls, "__project_type__", "software"),
            lead=getattr(proj_cls, "__lead__", "") or "",
            description=getattr(proj_cls, "__description__", "") or "",
            style=getattr(proj_cls, "__style__", "company-managed"),
            issuetype_scheme=its_alias,
            issuetype_screen_scheme=itss_alias,
            field_configuration_scheme=fcs_alias,
            security_scheme=security_scheme_of_project.get(project_key),
            permission_scheme=permission_scheme_of_project.get(project_key),
            notification_scheme=notification_scheme_of_project.get(project_key),
            workflow_scheme=workflow_scheme_of_project.get(project_key),
            automation_rule_scheme=automation_scheme_of_project.get(project_key),
            lead_role=getattr(proj_cls, "__lead_role__", None),
            roles=_desired_roles(getattr(proj_cls, "__roles__", None)),
        )
    # ── Project roles (the object, not the actors) ───────────────────
    for alias, role in reg.roles.items():
        if alias not in scope.project_roles:
            continue
        desired.project_roles[alias] = DesiredRole(
            alias=alias,
            name=role.name,
            description=role.description,
        )
    # ── Priorities and resolutions ───────────────────────────────────
    for alias, priority in reg.priorities.items():
        if alias not in scope.priorities:
            continue
        desired.priorities[alias] = DesiredPriority(
            alias=alias,
            name=priority.name,
            description=priority.description,
            status_color=priority.status_color,
        )
    for alias, resolution in reg.resolutions.items():
        if alias not in scope.resolutions:
            continue
        desired.resolutions[alias] = DesiredResolution(
            alias=alias,
            name=resolution.name,
            description=resolution.description,
        )
    replacements = getattr(reg, "role_replacements", {}) or {}
    for dropped, replacement in replacements.items():
        if project_module is not None and getattr(replacement, "_declared_module", "") != project_module:
            continue
        desired.role_replacements[dropped] = replacement.migrate_to

    # ── Components and versions ──────────────────────────────────────
    for alias, component in reg.components.items():
        if alias not in scope.components:
            continue
        desired.components[alias] = DesiredComponent(
            alias=alias,
            name=component.name,
            project=str(component.project),
            description=component.description,
            lead=component.lead,
            assignee_type=component.assignee_type,
        )
    for alias, version in reg.versions.items():
        if alias not in scope.versions:
            continue
        desired.versions[alias] = DesiredVersion(
            alias=alias,
            name=version.name,
            project=str(version.project),
            description=version.description,
            start_date=version.start_date,
            release_date=version.release_date,
            released=version.released,
            archived=version.archived,
        )
    for dropped, replacement in (getattr(reg, "component_replacements", {}) or {}).items():
        if project_module is not None and getattr(replacement, "_declared_module", "") != project_module:
            continue
        desired.component_replacements[dropped] = replacement.migrate_to
    for dropped, replacement in (getattr(reg, "version_replacements", {}) or {}).items():
        if project_module is not None and getattr(replacement, "_declared_module", "") != project_module:
            continue
        desired.version_replacements[dropped] = replacement.migrate_to

    # ── Security schemes ─────────────────────────────────────────────
    for alias, scheme in reg.security_schemes.items():
        if alias not in scope.security_schemes:
            continue
        # Authoritative linkage is Project.__security_scheme__; the scheme's
        # own ``project`` hint is the fallback (the diff warns when no
        # declared Project carries that key, e.g. a renamed project).
        bound_project = next(
            (pk for pk, scheme_alias in security_scheme_of_project.items() if scheme_alias == alias),
            None,
        )
        desired.security_schemes[alias] = DesiredSecurityScheme(
            alias=alias,
            name=scheme.name or alias,
            description=scheme.description or "",
            levels=tuple(
                DesiredSecurityLevel(
                    alias=level.id or level.name,
                    name=level.name,
                    description=level.description or "",
                    is_default=level.is_default or scheme.default_level_designation == (level.id or level.name),
                    members=tuple(DesiredSecurityLevelMember(type=m.type, value=m.name) for m in level.members),
                )
                for level in scheme.levels
            ),
            default_level=scheme.default_level_designation,
            project=bound_project or scheme.project,
            level_replacements=dict(scheme.level_replacements),
        )

    # ── Permission schemes ───────────────────────────────────────────
    for alias, scheme in reg.permission_schemes.items():
        if alias not in scope.permission_schemes:
            continue
        # Authoritative linkage is Project.__permission_scheme__; the
        # scheme's own ``project`` hint is the fallback (same as security
        # schemes).
        bound_project = next(
            (pk for pk, scheme_alias in permission_scheme_of_project.items() if scheme_alias == alias),
            None,
        )
        desired.permission_schemes[alias] = DesiredPermissionScheme(
            alias=alias,
            name=scheme.name or alias,
            description=scheme.description or "",
            copy_from=scheme.copy_from,
            grants=tuple(
                DesiredPermissionGrant(
                    permission=permission,
                    holder_type=holder_jira_type(holder),
                    holder_parameter=holder_parameter(holder),
                )
                for permission, holders in scheme.grants.items()
                for holder in holders
            ),
            project=bound_project or scheme.project,
        )

    # ── Notification schemes ─────────────────────────────────────────
    for alias, scheme in reg.notification_schemes.items():
        if alias not in scope.notification_schemes:
            continue
        desired.notification_schemes[alias] = DesiredNotificationScheme(
            alias=alias,
            name=scheme.name or alias,
            description=scheme.description or "",
            notifications=tuple(scheme.declared_notifications()),
        )

    # ── Workflows + workflow schemes ─────────────────────────────────
    def _restrict_holder(holder: Any) -> DesiredTransitionRestrict:
        if isinstance(holder, ProjectRole):
            return DesiredTransitionRestrict(holder_type=HolderKind.PROJECT_ROLE.value, holder_parameter=holder.name)
        if isinstance(holder, Group):
            return DesiredTransitionRestrict(holder_type=HolderKind.GROUP.value, holder_parameter=holder.name)
        if isinstance(holder, User):
            return DesiredTransitionRestrict(holder_type=HolderKind.USER.value, holder_parameter=holder.value)
        if isinstance(holder, Permission):
            return DesiredTransitionRestrict(holder_type=HolderKind.PERMISSION.value, holder_parameter=holder.key)
        raise RegistryError(
            f"Unsupported transition restrict holder {holder!r}. Supported holders: "
            "ProjectRole (project role), Group (group), User (account), Permission (permission key)."
        )

    for alias, scheme in reg.workflow_schemes.items():
        if alias not in scope.workflow_schemes:
            continue
        if scheme.default is None:
            continue  # validated non-None at declaration; narrow for the checker
        bound_project = next(
            (pk for pk, scheme_alias in workflow_scheme_of_project.items() if scheme_alias == alias),
            None,
        )
        desired.workflow_schemes[alias] = DesiredWorkflowScheme(
            alias=alias,
            name=scheme.name or alias,
            description=scheme.description or "",
            default=scheme.default.alias,
            mappings=tuple((it_alias, workflow.alias) for it_alias, workflow in (scheme.mappings or {}).items()),
            project=bound_project or scheme.project,
        )
    for alias, workflow in reg.workflows.items():
        if alias not in scope.workflows:
            continue
        if workflow.initial is None:
            continue  # validated non-None at declaration; narrow for the checker
        desired.workflows[alias] = DesiredWorkflow(
            alias=alias,
            name=workflow.name or alias,
            description=workflow.description or "",
            statuses=tuple(
                DesiredWorkflowStatus(
                    name=s.name,
                    category=s.category,
                    description=s.description or "",
                    properties=tuple(sorted((workflow.status_properties or {}).get(s.name, {}).items())),
                )
                for s in workflow.statuses
            ),
            initial=workflow.initial.name,
            transitions=tuple(
                DesiredTransition(
                    name=t.name,
                    from_statuses=tuple(s.name if isinstance(s, Status) else s for s in t.from_),
                    to_status=t.to.name if isinstance(t.to, Status) else t.to,
                    restrict_to=tuple(_restrict_holder(holder) for holder in t.restrict_to),
                    description=t.description or "",
                )
                for t in workflow.transitions
            ),
        )

    # ── Automation rules ─────────────────────────────────────────────
    for alias, scheme in reg.automation_rule_schemes.items():
        if alias not in scope.automation_rule_schemes:
            continue
        bound_projects = tuple(pk for pk, scheme_alias in automation_scheme_of_project.items() if scheme_alias == alias)
        for rule in scheme.rules:
            if rule.alias not in scope.automation_rules:
                continue
            for record in automation_rule_records(
                rule,
                bound_projects=bound_projects,
                proj_cls=(scope.projects.get(bound_projects[0]) if bound_projects else None),
            ):
                desired.automation_rules[record.alias] = record

    return desired


def automation_rule_records(
    rule: Any,
    *,
    bound_projects: tuple[str, ...],
    proj_cls: Any = None,
) -> list[DesiredAutomationRule]:
    """Every desired rule one declared rule expands to.

    An ``AutomationRule`` is one record. A ``ControlFieldGuard`` expands to
    ONE record per guarded field (aliases ``<guard>.<field>`` when the
    guard covers several fields — ``fieldChange`` carries only the first
    changed value, so one rule restoring N fields corrupts N-1 of them);
    a single-field guard keeps the guard's own alias and name.
    """
    if not getattr(rule, "is_guard", False):
        return [
            DesiredAutomationRule(
                alias=rule.alias,
                name=rule.name or rule.alias,
                description=rule.description or "",
                payload=dict(rule.payload_data),
                refs=tuple(rule.ref_specs()),
                enabled=rule.enabled,
                is_guard=False,
                allowed_writers=(),
                scope_projects=bound_projects,
                actor=rule.actor.value if rule.actor else None,
            )
        ]
    return _guard_rule_records(rule, bound_projects=bound_projects, proj_cls=proj_cls)


def _guard_rule_records(
    rule: Any,
    *,
    bound_projects: tuple[str, ...],
    proj_cls: Any = None,
) -> list[DesiredAutomationRule]:
    """A ``ControlFieldGuard`` as one desired rule per guarded field.

    Explicit ``fields=`` win; without them the control fields derive from
    the bound project's screens (create/view minus edit — the
    restricted-Edit-screen pattern; a field off the Edit screen cannot be
    restored by Automation's Edit action, which ``stint validate`` calls
    out). The team-managed path passes ``proj_cls=None`` (no screens exist
    there; declaration validation already required explicit fields).
    Derived keys dedupe while keeping order — two issue types sharing one
    ScreenScheme would otherwise list the same fields twice.
    """
    from stint.audit import declared_control_fields

    fields: list[Any]
    if rule.fields is not None:
        if not rule.fields:
            raise RegistryError(
                f"ControlFieldGuard {rule.alias!r}: fields= is empty — pass at "
                f"least one field, or omit fields= to derive the control fields."
            )
        fields = list(rule.fields)
    elif proj_cls is not None:
        derived = declared_control_fields(proj_cls)
        seen: set[str] = set()
        ref_keys: list[str] = []
        for keys in derived.values():
            for key in keys:
                if key not in seen:
                    seen.add(key)
                    ref_keys.append(key)
        if not ref_keys:
            raise RegistryError(
                f"ControlFieldGuard {rule.alias!r}: the bound project "
                f"{bound_projects[0]!r} derives no control fields (its "
                f"declared Edit screen is not narrower than create/view) — "
                f"there is nothing for the guard to protect. Pass fields= "
                f"or check the screen declarations."
            )
        fields = [_field_ref_for_key(key) for key in ref_keys]
    else:
        fields = rule.field_refs()  # unbound and no explicit fields: raises

    if len(fields) == 1:
        return [
            _guard_rule_record(
                rule, fields[0], alias=rule.alias, name=rule.name or rule.alias, bound_projects=bound_projects
            )
        ]

    records: list[DesiredAutomationRule] = []
    for field_obj in fields:
        key = field_obj.alias if isinstance(field_obj, CustomField) else str(field_obj)
        records.append(
            _guard_rule_record(
                rule,
                field_obj,
                alias=f"{rule.alias}.{key}",
                name=f"{rule.name or rule.alias} ({key})",
                bound_projects=bound_projects,
            )
        )
    return records


def _guard_rule_record(
    rule: Any,
    field_obj: Any,
    *,
    alias: str,
    name: str,
    bound_projects: tuple[str, ...],
) -> DesiredAutomationRule:
    """One per-field desired rule from a ``ControlFieldGuard``."""
    # The comment template's {project} fills from the bound scope (a
    # multi-project scope is one rule with an ARI list; the first bound
    # key names it).
    payload = rule.build_payload([field_obj], project=bound_projects[0] if bound_projects else None)
    # Refs cover every placeholder the payload carries: the guarded
    # custom field ({{stint.field.<alias>}}), the allowed writers, and
    # the comment visibility ({{stint.role|group.commentVisibility}}).
    # System fields are inlined (no placeholder, no ref).
    field_ref_specs = [(field_obj.alias, "field", field_obj.alias)] if isinstance(field_obj, CustomField) else []
    return DesiredAutomationRule(
        alias=alias,
        name=name,
        description=rule.description or "",
        payload=payload,
        refs=tuple(field_ref_specs) + tuple(rule.ref_specs()),
        enabled=rule.enabled,
        is_guard=True,
        allowed_writers=tuple((kind, declared) for _name, kind, declared in rule.writer_specs()),
        scope_projects=bound_projects,
        actor=rule.actor.value if rule.actor else None,
    )


def _desired_roles(roles: Any) -> tuple[DesiredRoleActors, ...]:
    """Normalize a declared ``__roles__`` mapping to DesiredRoleActors."""
    from stint.schema.roles import Group, User

    if not roles:
        return ()
    out: list[DesiredRoleActors] = []
    for role_name, actors in roles.items():
        pairs: list[tuple[str, str]] = []
        for actor in actors:
            if isinstance(actor, User):
                pairs.append(("user", actor.value))
            elif isinstance(actor, Group):
                pairs.append(("group", actor.name))
        out.append(DesiredRoleActors(role_name=role_name, actors=tuple(pairs)))
    return tuple(out)


def _field_ref_for_key(key: str) -> Any:
    """A derived control-field reference key -> the declared object.

    Derived keys are custom-field aliases or system field names; resolve the
    alias back to its CustomField so the guard payload keeps the
    ``{{stint.field.<alias>}}`` placeholder (system names inline directly).
    """
    return default_registry.custom_fields.get(key, key)


def _derive_its(
    desired: DesiredSnapshot,
    project_key: str,
    issuetypes: list,
) -> str | None:
    """Synthesize an IssueTypeScheme for the project from its ``__issuetypes__``
    list. None if the project has no issuetypes (the project will fall through
    to Jira's default scheme). Default issuetype is the first non-subtask
    entry (Atlassian requires at least one standard issuetype in a scheme)."""
    if not issuetypes:
        return None
    aliases = [it_cls.__alias__ for it_cls in issuetypes]
    standard = [it_cls.__alias__ for it_cls in issuetypes if not getattr(it_cls, "__subtask__", False)]
    if not standard:
        # Jira rejects schemes with only subtasks; skip derivation and let
        # the project use Jira's default scheme.
        return None
    alias = f"{project_key}_its"
    desired.issuetype_schemes[alias] = DesiredIssueTypeScheme(
        alias=alias,
        name=f"{project_key} Issue Type Scheme",
        description=f"Auto-derived for project {project_key}",
        issuetypes=tuple(aliases),
        default_issuetype=standard[0],
    )
    return alias


def _derive_itss(
    desired: DesiredSnapshot,
    project_key: str,
    issuetypes: list,
) -> str | None:
    """Synthesize an ITSS for the project. None if no issuetype carries a
    screen scheme. Mappings: each issuetype's __screen_scheme__ is its mapping;
    'default' = the first issuetype that carries one."""
    typed: list[tuple[str, str]] = []  # (issuetype_alias, ss_alias)
    for it_cls in issuetypes:
        ss = getattr(it_cls, "__screen_scheme__", None)
        if ss is not None:
            typed.append((it_cls.__alias__, ss.alias))
    if not typed:
        return None
    alias = f"{project_key}_itss"
    mappings: dict[str, str] = {"default": typed[0][1]}
    for it_alias, ss_alias in typed:
        mappings[it_alias] = ss_alias
    desired.issuetype_screen_schemes[alias] = DesiredIssueTypeScreenScheme(
        alias=alias,
        name=f"{project_key} Issue Type Screen Scheme",
        description=f"Auto-derived for project {project_key}",
        mappings=mappings,
    )
    return alias


def _derive_fcs(
    desired: DesiredSnapshot,
    project_key: str,
    issuetypes: list,
) -> str | None:
    """Same shape as _derive_itss but for FieldConfiguration."""
    typed: list[tuple[str, str]] = []
    for it_cls in issuetypes:
        fc = getattr(it_cls, "__field_configuration__", None)
        if fc is not None:
            typed.append((it_cls.__alias__, fc.alias))
    if not typed:
        return None
    alias = f"{project_key}_fcs"
    mappings: dict[str, str] = {"default": typed[0][1]}
    for it_alias, fc_alias in typed:
        mappings[it_alias] = fc_alias
    desired.field_configuration_schemes[alias] = DesiredFieldConfigurationScheme(
        alias=alias,
        name=f"{project_key} Field Configuration Scheme",
        description=f"Auto-derived for project {project_key}",
        mappings=mappings,
    )
    return alias
