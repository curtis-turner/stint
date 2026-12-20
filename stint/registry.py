"""Module-level registry of every declared schema object.

Populated by class definition (the IssueType / Project metaclasses) and by
direct instantiation (CustomField, Screen, ScreenScheme, FieldConfiguration,
SecurityScheme, Workflow, PermissionScheme, AutomationRule, and the rest).
It is one process-wide singleton by design: validation, autogeneration,
``check``, and the audit all compare against the same declared set, and the
test suite resets it between cases (``registry.reset()``).
"""

from __future__ import annotations

import inspect
from typing import TYPE_CHECKING, Any

from stint.exceptions import RegistryError

if TYPE_CHECKING:
    from stint.fields import CustomField
    from stint.schema.field_config import FieldConfiguration
    from stint.schema.issuetype import IssueType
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
    for frame_info in inspect.stack():
        name = frame_info.frame.f_globals.get("__name__", "")
        if not name:
            continue
        if name == "stint" or name.startswith("stint."):
            continue
        if name == "dataclasses":
            # dataclasses' generated __init__ runs user __post_init__ from
            # inside the dataclasses module globals — skip past it.
            continue
        return name
    return ""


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

    def register_issuetype(self, cls: type[IssueType]) -> None:
        alias = getattr(cls, "__alias__", None)
        if not alias:
            raise RegistryError(f"IssueType {cls.__name__} is missing __alias__")
        known = self.issuetypes.get(alias)
        if known is not None and known is not cls:
            _check_replace_on_reload(kind="IssueType", alias=alias, known=known, incoming_module=cls.__module__)
        self.issuetypes[alias] = cls
        # Declaring module for reload semantics / scoping (L18): classes get
        # it from the import machinery, instances from frame inspection.
        cls._declared_module = cls.__module__  # ty: ignore[unresolved-attribute]

    def register_project(self, cls: type[Project]) -> None:
        key = getattr(cls, "__key__", None)
        if not key:
            raise RegistryError(f"Project {cls.__name__} is missing __key__")
        known = self.projects.get(key)
        if known is not None and known is not cls:
            _check_replace_on_reload(kind="Project", alias=key, known=known, incoming_module=cls.__module__)
        self.projects[key] = cls
        # Declaring module for reload semantics / scoping (L18): classes get
        # it from the import machinery, instances from frame inspection.
        cls._declared_module = cls.__module__  # ty: ignore[unresolved-attribute]

    def register_custom_field(self, field: CustomField) -> None:
        module = _declaring_module()
        known = self.custom_fields.get(field.alias)
        if known is not None and known is not field:
            _check_replace_on_reload(kind="CustomField", alias=field.alias, known=known, incoming_module=module)
        self.custom_fields[field.alias] = field
        field._declared_module = module

    def register_screen(self, screen: Screen) -> None:
        module = _declaring_module()
        known = self.screens.get(screen.alias)
        if known is not None and known is not screen:
            _check_replace_on_reload(kind="Screen", alias=screen.alias, known=known, incoming_module=module)
        self.screens[screen.alias] = screen
        screen._declared_module = module

    def register_screen_scheme(self, scheme: ScreenScheme) -> None:
        module = _declaring_module()
        known = self.screen_schemes.get(scheme.alias)
        if known is not None and known is not scheme:
            _check_replace_on_reload(kind="ScreenScheme", alias=scheme.alias, known=known, incoming_module=module)
        self.screen_schemes[scheme.alias] = scheme
        scheme._declared_module = module

    def register_field_configuration(self, fc: FieldConfiguration) -> None:
        module = _declaring_module()
        known = self.field_configurations.get(fc.alias)
        if known is not None and known is not fc:
            _check_replace_on_reload(kind="FieldConfiguration", alias=fc.alias, known=known, incoming_module=module)
        self.field_configurations[fc.alias] = fc
        fc._declared_module = module

    def register_security_scheme(self, scheme: SecurityScheme) -> None:
        """Register a schema-declared ``SecurityScheme`` (from its
        ``__post_init__``; reflection-built snapshots never touch the registry)."""
        alias = getattr(scheme, "alias", "")
        if not alias:
            raise RegistryError("SecurityScheme declaration requires a non-empty alias")
        module = _declaring_module()
        known = self.security_schemes.get(alias)
        if known is not None and known is not scheme:
            _check_replace_on_reload(kind="SecurityScheme", alias=alias, known=known, incoming_module=module)
        self.security_schemes[alias] = scheme
        scheme._declared_module = module  # ty: ignore[unresolved-attribute]

    def register_permission_scheme(self, scheme: PermissionScheme) -> None:
        """Register a schema-declared ``PermissionScheme`` (from its
        ``__post_init__``; reflection-built snapshots never touch the registry)."""
        alias = getattr(scheme, "alias", "")
        if not alias:
            raise RegistryError("PermissionScheme declaration requires a non-empty alias")
        module = _declaring_module()
        known = self.permission_schemes.get(alias)
        if known is not None and known is not scheme:
            _check_replace_on_reload(kind="PermissionScheme", alias=alias, known=known, incoming_module=module)
        self.permission_schemes[alias] = scheme
        scheme._declared_module = module  # ty: ignore[unresolved-attribute]

    def register_workflow(self, workflow: Workflow) -> None:
        """Register a schema-declared ``Workflow`` (from its ``__post_init__``;
        reflection-built snapshots never touch the registry)."""
        alias = getattr(workflow, "alias", "")
        if not alias:
            raise RegistryError("Workflow declaration requires a non-empty alias")
        module = _declaring_module()
        known = self.workflows.get(alias)
        if known is not None and known is not workflow:
            _check_replace_on_reload(kind="Workflow", alias=alias, known=known, incoming_module=module)
        self.workflows[alias] = workflow
        workflow._declared_module = module  # ty: ignore[unresolved-attribute]

    def register_automation_rule(self, rule: Any) -> None:
        """Register a schema-declared ``AutomationRule``/``ControlFieldGuard``
        (from its ``__post_init__``; reflection-built snapshots never touch
        the registry)."""
        kind = type(rule).__name__
        alias = getattr(rule, "alias", "")
        if not alias:
            raise RegistryError(f"{kind} declaration requires a non-empty alias")
        module = _declaring_module()
        known = self.automation_rules.get(alias)
        if known is not None and known is not rule:
            _check_replace_on_reload(kind=kind, alias=alias, known=known, incoming_module=module)
        self.automation_rules[alias] = rule
        rule._declared_module = module

    def register_automation_rule_scheme(self, scheme: Any) -> None:
        """Register a schema-declared ``AutomationRuleScheme`` (from its
        ``__post_init__``; reflection-built snapshots never touch the registry)."""
        alias = getattr(scheme, "alias", "")
        if not alias:
            raise RegistryError("AutomationRuleScheme declaration requires a non-empty alias")
        module = _declaring_module()
        known = self.automation_rule_schemes.get(alias)
        if known is not None and known is not scheme:
            _check_replace_on_reload(kind="AutomationRuleScheme", alias=alias, known=known, incoming_module=module)
        self.automation_rule_schemes[alias] = scheme
        scheme._declared_module = module

    def register_workflow_scheme(self, scheme: WorkflowSchemeDeclaration) -> None:
        """Register a schema-declared ``WorkflowScheme`` (from its
        ``__post_init__``; reflection-built snapshots never touch the registry)."""
        alias = getattr(scheme, "alias", "")
        if not alias:
            raise RegistryError("WorkflowScheme declaration requires a non-empty alias")
        module = _declaring_module()
        known = self.workflow_schemes.get(alias)
        if known is not None and known is not scheme:
            _check_replace_on_reload(kind="WorkflowScheme", alias=alias, known=known, incoming_module=module)
        self.workflow_schemes[alias] = scheme
        scheme._declared_module = module  # ty: ignore[unresolved-attribute]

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

    def reset(self) -> None:
        """Used by tests to isolate state."""
        self.issuetypes.clear()
        self.projects.clear()
        self.custom_fields.clear()
        self.screens.clear()
        self.screen_schemes.clear()
        self.field_configurations.clear()
        self.security_schemes.clear()
        self.permission_schemes.clear()
        self.workflows.clear()
        self.workflow_schemes.clear()
        self.automation_rules.clear()
        self.automation_rule_schemes.clear()
        self.roles.clear()


registry = Registry()
