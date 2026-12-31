"""Module-level registry of every declared schema object.

Populated by class definition (the IssueType / Project metaclasses) and by
direct instantiation (CustomField, Screen, ScreenScheme, FieldConfiguration,
SecurityScheme, Workflow, PermissionScheme, NotificationScheme, AutomationRule, and the rest).
It is one process-wide singleton by design: validation, autogeneration,
``check``, and the audit all compare against the same declared set, and the
test suite resets it between cases (``registry.reset()``).
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from stint.exceptions import RegistryError

if TYPE_CHECKING:
    from stint.fields import CustomField
    from stint.schema.field_config import FieldConfiguration
    from stint.schema.issuetype import IssueType
    from stint.schema.notifications import NotificationScheme
    from stint.schema.permissions import PermissionScheme
    from stint.schema.project import Project
    from stint.schema.screen import Screen, ScreenScheme
    from stint.schema.security import SecurityScheme
    from stint.schema.workflows import Workflow
    from stint.schema.workflows import WorkflowScheme as WorkflowSchemeDeclaration


def _check_replace_on_reload(
    *,
    kind: str,
    alias: str,
    known: object,
    incoming_module: str,
) -> None:
    """Reload semantics for duplicate registration (L18).

    Re-executing a schema module (file path loading re-execs; dot-imported
    modules can be re-imported) re-declares its own objects: the alias is
    already taken by *the same declaring module*, and the new objects must
    replace the old ones instead of raising ``Duplicate ... alias``. Only a
    declaration of the same alias from a *different* module is a real
    duplicate and keeps raising.
    """
    known_module = getattr(known, "_declared_module", None)
    if known_module == incoming_module:
        return
    raise RegistryError(
        f"Duplicate {kind} alias {alias!r}"
        + (f" (already declared by module {known_module!r})" if known_module else "")
    )


def _declaring_module() -> str:
    """Best-effort dotted name of the module that created the declared object.

    Registration is invoked from ``__post_init__`` hooks inside stint, so
    walk outward to the first frame that is not stint-internal. Frames from
    synthetic loader names (``stint_schema_<stem>``) count as user schema
    code, as does ``__main__`` (inline declarations in a script). Used by
    scoped autogenerate to attribute declared-but-unreferenced objects to
    their defining module (M5).
    """
    frame = sys._getframe(1)
    while frame is not None:
        name = frame.f_globals.get("__name__", "")
        if not name:
            frame = frame.f_back
            continue
        if name == "stint" or name.startswith("stint."):
            frame = frame.f_back
            continue
        if name == "dataclasses":
            # dataclasses' generated __init__ runs user __post_init__ from
            # inside the dataclasses module globals — skip past it.
            frame = frame.f_back
            continue
        return name
    return ""


@dataclass(frozen=True)
class RegistryKind:
    """One registry table. The copies of register_* walk this row."""

    attr: str
    kind: str
    alias_of: Callable[[Any], Any]
    missing: Callable[[Any], str] | None = None
    class_module: bool = False
    kind_from_type: bool = False


def _alias_attr(obj: Any) -> Any:
    return getattr(obj, "alias", "")


REGISTRY_KINDS: tuple[RegistryKind, ...] = (
    RegistryKind(
        attr="issuetypes",
        kind="IssueType",
        alias_of=lambda cls: getattr(cls, "__alias__", None),
        missing=lambda cls: f"IssueType {cls.__name__} is missing __alias__",
        class_module=True,
    ),
    RegistryKind(
        attr="projects",
        kind="Project",
        alias_of=lambda cls: getattr(cls, "__key__", None),
        missing=lambda cls: f"Project {cls.__name__} is missing __key__",
        class_module=True,
    ),
    RegistryKind(attr="custom_fields", kind="CustomField", alias_of=_alias_attr),
    RegistryKind(attr="screens", kind="Screen", alias_of=_alias_attr),
    RegistryKind(attr="screen_schemes", kind="ScreenScheme", alias_of=_alias_attr),
    RegistryKind(attr="field_configurations", kind="FieldConfiguration", alias_of=_alias_attr),
    RegistryKind(
        attr="security_schemes",
        kind="SecurityScheme",
        alias_of=_alias_attr,
        missing=lambda _obj: "SecurityScheme declaration requires a non-empty alias",
    ),
    RegistryKind(
        attr="permission_schemes",
        kind="PermissionScheme",
        alias_of=_alias_attr,
        missing=lambda _obj: "PermissionScheme declaration requires a non-empty alias",
    ),
    RegistryKind(
        attr="notification_schemes",
        kind="NotificationScheme",
        alias_of=_alias_attr,
        missing=lambda _obj: "NotificationScheme declaration requires a non-empty alias",
    ),
    RegistryKind(
        attr="workflows",
        kind="Workflow",
        alias_of=_alias_attr,
        missing=lambda _obj: "Workflow declaration requires a non-empty alias",
    ),
    RegistryKind(
        attr="automation_rules",
        kind="AutomationRule",
        alias_of=_alias_attr,
        missing=lambda obj: f"{type(obj).__name__} declaration requires a non-empty alias",
        kind_from_type=True,
    ),
    RegistryKind(
        attr="automation_rule_schemes",
        kind="AutomationRuleScheme",
        alias_of=_alias_attr,
        missing=lambda _obj: "AutomationRuleScheme declaration requires a non-empty alias",
    ),
    RegistryKind(
        attr="workflow_schemes",
        kind="WorkflowScheme",
        alias_of=_alias_attr,
        missing=lambda _obj: "WorkflowScheme declaration requires a non-empty alias",
    ),
)

REGISTRY_KIND_BY_ATTR: dict[str, RegistryKind] = {kind.attr: kind for kind in REGISTRY_KINDS}


class Registry:
    """Tracks declared schema objects by alias and by Python class."""

    def __init__(self) -> None:
        self.issuetypes: dict[str, type[IssueType]] = {}
        self.projects: dict[str, type[Project]] = {}
        self.custom_fields: dict[str, CustomField] = {}
        self.screens: dict[str, Screen] = {}
        self.screen_schemes: dict[str, ScreenScheme] = {}
        self.field_configurations: dict[str, FieldConfiguration] = {}
        self.security_schemes: dict[str, SecurityScheme] = {}
        self.permission_schemes: dict[str, PermissionScheme] = {}
        self.notification_schemes: dict[str, NotificationScheme] = {}
        self.workflows: dict[str, Workflow] = {}
        self.workflow_schemes: dict[str, WorkflowSchemeDeclaration] = {}
        # Automation rules and their schemes. Rule values are AutomationRule /
        # ControlFieldGuard declarations (a union; the diff/emit layers branch
        # on the declaration's is_guard flag).
        self.automation_rules: dict[str, Any] = {}
        self.automation_rule_schemes: dict[str, Any] = {}
        # Tenant-global project roles stint creates or adopts. Distinct from
        # the ProjectRole holder used inside grants.
        self.roles: dict[str, Any] = {}
        # dropped alias/name -> RoleReplacement. Declared after the Role is
        # removed so autogenerate can emit delete with a swap target.
        self.role_replacements: dict[str, Any] = {}
        # Project-scoped components and versions, plus delete replacements.
        self.components: dict[str, Any] = {}
        self.versions: dict[str, Any] = {}
        self.component_replacements: dict[str, Any] = {}
        self.version_replacements: dict[str, Any] = {}
        # Tenant-global priority and resolution names the schema depends on.
        # Read-only catalog: check verifies the names exist; no create ops.
        self.priorities: dict[str, Any] = {}
        self.resolutions: dict[str, Any] = {}

    def _register(self, spec: RegistryKind, obj: Any) -> None:
        alias = spec.alias_of(obj)
        if spec.missing is not None and not alias:
            raise RegistryError(spec.missing(obj))
        kind = type(obj).__name__ if spec.kind_from_type else spec.kind
        module = obj.__module__ if spec.class_module else _declaring_module()
        table = getattr(self, spec.attr)
        known = table.get(alias)
        if known is not None and known is not obj:
            _check_replace_on_reload(kind=kind, alias=alias, known=known, incoming_module=module)
        table[alias] = obj
        obj._declared_module = module

    def register_issuetype(self, cls: type[IssueType]) -> None:
        self._register(REGISTRY_KIND_BY_ATTR["issuetypes"], cls)

    def register_project(self, cls: type[Project]) -> None:
        self._register(REGISTRY_KIND_BY_ATTR["projects"], cls)

    def register_custom_field(self, field: CustomField) -> None:
        self._register(REGISTRY_KIND_BY_ATTR["custom_fields"], field)

    def register_screen(self, screen: Screen) -> None:
        self._register(REGISTRY_KIND_BY_ATTR["screens"], screen)

    def register_screen_scheme(self, scheme: ScreenScheme) -> None:
        self._register(REGISTRY_KIND_BY_ATTR["screen_schemes"], scheme)

    def register_field_configuration(self, fc: FieldConfiguration) -> None:
        self._register(REGISTRY_KIND_BY_ATTR["field_configurations"], fc)

    def register_security_scheme(self, scheme: SecurityScheme) -> None:
        """Register a schema-declared ``SecurityScheme`` (from its
        ``__post_init__``; reflection-built snapshots never touch the registry)."""
        self._register(REGISTRY_KIND_BY_ATTR["security_schemes"], scheme)

    def register_permission_scheme(self, scheme: PermissionScheme) -> None:
        """Register a schema-declared ``PermissionScheme`` (from its
        ``__post_init__``; reflection-built snapshots never touch the registry)."""
        self._register(REGISTRY_KIND_BY_ATTR["permission_schemes"], scheme)

    def register_notification_scheme(self, scheme: NotificationScheme) -> None:
        """Register a schema-declared ``NotificationScheme`` (from its
        ``__post_init__``; reflection-built snapshots never touch the registry)."""
        self._register(REGISTRY_KIND_BY_ATTR["notification_schemes"], scheme)

    def register_workflow(self, workflow: Workflow) -> None:
        """Register a schema-declared ``Workflow`` (from its ``__post_init__``;
        reflection-built snapshots never touch the registry)."""
        self._register(REGISTRY_KIND_BY_ATTR["workflows"], workflow)

    def register_automation_rule(self, rule: Any) -> None:
        """Register a schema-declared ``AutomationRule``/``ControlFieldGuard``
        (from its ``__post_init__``; reflection-built snapshots never touch
        the registry)."""
        self._register(REGISTRY_KIND_BY_ATTR["automation_rules"], rule)

    def register_automation_rule_scheme(self, scheme: Any) -> None:
        """Register a schema-declared ``AutomationRuleScheme`` (from its
        ``__post_init__``; reflection-built snapshots never touch the registry)."""
        self._register(REGISTRY_KIND_BY_ATTR["automation_rule_schemes"], scheme)

    def register_workflow_scheme(self, scheme: WorkflowSchemeDeclaration) -> None:
        """Register a schema-declared ``WorkflowScheme`` (from its
        ``__post_init__``; reflection-built snapshots never touch the registry)."""
        self._register(REGISTRY_KIND_BY_ATTR["workflow_schemes"], scheme)

    def register_role(self, role: Any) -> None:
        """Register a ``Role`` declaration. Names are unique on the tenant."""
        alias = getattr(role, "alias", "")
        if not alias:
            raise RegistryError("Role declaration requires a non-empty alias")
        module = _declaring_module()
        known = self.roles.get(alias)
        if known is not None and known is not role:
            _check_replace_on_reload(kind="Role", alias=alias, known=known, incoming_module=module)
        name = str(getattr(role, "name", "")).casefold()
        for other_alias, other in self.roles.items():
            if other is role or other_alias == alias:
                continue
            if str(getattr(other, "name", "")).casefold() == name:
                raise RegistryError(
                    f"Role {alias!r} reuses name {role.name!r}, already declared as {other_alias!r}. "
                    "Project role names are unique on the tenant."
                )
        self.roles[alias] = role
        role._declared_module = module

    def register_role_replacement(self, replacement: Any) -> None:
        """Register a ``RoleReplacement``. The dropped key is unique."""
        dropped = str(getattr(replacement, "dropped", "")).strip()
        if not dropped:
            raise RegistryError("RoleReplacement requires a non-empty dropped role")
        module = _declaring_module()
        known = self.role_replacements.get(dropped)
        if known is not None and known is not replacement:
            _check_replace_on_reload(
                kind="RoleReplacement",
                alias=dropped,
                known=known,
                incoming_module=module,
            )
        self.role_replacements[dropped] = replacement
        replacement._declared_module = module

    def register_component(self, component: Any) -> None:
        """Register a ``Component``. Names are unique per project."""
        self._register_project_owned(
            table=self.components,
            obj=component,
            kind="Component",
        )

    def register_version(self, version: Any) -> None:
        """Register a ``Version``. Names are unique per project."""
        self._register_project_owned(
            table=self.versions,
            obj=version,
            kind="Version",
        )

    def register_component_replacement(self, replacement: Any) -> None:
        """Register a ``ComponentReplacement``. The dropped key is unique."""
        self._register_replacement(
            table=self.component_replacements,
            replacement=replacement,
            kind="ComponentReplacement",
            noun="component",
        )

    def register_version_replacement(self, replacement: Any) -> None:
        """Register a ``VersionReplacement``. The dropped key is unique."""
        self._register_replacement(
            table=self.version_replacements,
            replacement=replacement,
            kind="VersionReplacement",
            noun="version",
        )

    def _register_project_owned(self, *, table: dict[str, Any], obj: Any, kind: str) -> None:
        alias = str(getattr(obj, "alias", "")).strip()
        if not alias:
            raise RegistryError(f"{kind} declaration requires a non-empty alias")
        module = _declaring_module()
        known = table.get(alias)
        if known is not None and known is not obj:
            _check_replace_on_reload(kind=kind, alias=alias, known=known, incoming_module=module)
        project = str(getattr(obj, "project", ""))
        name = str(getattr(obj, "name", "")).casefold()
        for other_alias, other in table.items():
            if other is obj or other_alias == alias:
                continue
            if str(getattr(other, "project", "")) == project and str(getattr(other, "name", "")).casefold() == name:
                raise RegistryError(
                    f"{kind} {alias!r} reuses name {obj.name!r} on project {project!r}, "
                    f"already declared as {other_alias!r}."
                )
        table[alias] = obj
        obj._declared_module = module

    def _register_replacement(self, *, table: dict[str, Any], replacement: Any, kind: str, noun: str) -> None:
        dropped = str(getattr(replacement, "dropped", "")).strip()
        if not dropped:
            raise RegistryError(f"{kind} requires a non-empty dropped {noun}")
        module = _declaring_module()
        known = table.get(dropped)
        if known is not None and known is not replacement:
            _check_replace_on_reload(
                kind=kind,
                alias=dropped,
                known=known,
                incoming_module=module,
            )
        table[dropped] = replacement
        replacement._declared_module = module

    def register_priority(self, priority: Any) -> None:
        """Register a ``Priority``. Names are unique on the tenant."""
        self._register_named_catalog(table=self.priorities, obj=priority, kind="Priority")

    def register_resolution(self, resolution: Any) -> None:
        """Register a ``Resolution``. Names are unique on the tenant."""
        self._register_named_catalog(table=self.resolutions, obj=resolution, kind="Resolution")

    def _register_named_catalog(self, *, table: dict[str, Any], obj: Any, kind: str) -> None:
        alias = str(getattr(obj, "alias", "")).strip()
        if not alias:
            raise RegistryError(f"{kind} declaration requires a non-empty alias")
        module = _declaring_module()
        known = table.get(alias)
        if known is not None and known is not obj:
            _check_replace_on_reload(kind=kind, alias=alias, known=known, incoming_module=module)
        name = str(getattr(obj, "name", "")).casefold()
        for other_alias, other in table.items():
            if other is obj or other_alias == alias:
                continue
            if str(getattr(other, "name", "")).casefold() == name:
                raise RegistryError(f"{kind} {alias!r} reuses name {obj.name!r}, already declared as {other_alias!r}.")
        table[alias] = obj
        obj._declared_module = module

    def reset(self) -> None:
        """Used by tests to isolate state."""
        for spec in REGISTRY_KINDS:
            getattr(self, spec.attr).clear()
        self.roles.clear()
        self.role_replacements.clear()
        self.components.clear()
        self.versions.clear()
        self.component_replacements.clear()
        self.version_replacements.clear()
        self.priorities.clear()
        self.resolutions.clear()


registry = Registry()
