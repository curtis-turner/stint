"""Schema-level validation. Catches inconsistencies a declarative author can miss.

``validate()`` checks the whole process-global registry (every declared
project/issuetype/field/scheme visible in the current interpreter). The CLI
scopes this to one module: ``stint validate --schema schemas/platform.py``
imports the module and runs the same checks against its registrations.
"""

from __future__ import annotations

from typing import Any

from stint.exceptions import ConfigurationError
from stint.fields import CustomField
from stint.registry import registry
from stint.schema.notifications import notification_type_key
from stint.schema.permissions import ProjectRole


def validate() -> list[str]:
    """Return a list of human-readable problems. Empty means schema is valid.

    Does not raise. Lets callers (CLI, tests) decide what to do with the list.
    """
    problems: list[str] = []

    # 1. Every IssueType referenced by a Project actually exists in the registry.
    for project_cls in registry.projects.values():
        for it in getattr(project_cls, "__issuetypes__", ()):
            alias = getattr(it, "__alias__", None)
            if not alias or alias not in registry.issuetypes:
                problems.append(
                    f"Project {project_cls.__name__!r} references issuetype {it.__name__!r} which is not registered."
                )

    # 2. Every CustomField referenced by a Screen exists in the registry.
    for screen in registry.screens.values():
        for ref in screen.fields:
            if isinstance(ref, str):
                continue  # system field, accept by convention
            if ref.alias not in registry.custom_fields:
                problems.append(
                    f"Screen {screen.alias!r} references CustomField {ref.alias!r} which is not registered."
                )

    # 3. Every Screen referenced by a ScreenScheme exists in the registry.
    for scheme in registry.screen_schemes.values():
        for slot_name in ("create", "edit", "view"):
            screen = getattr(scheme, slot_name)
            if screen.alias not in registry.screens:
                problems.append(
                    f"ScreenScheme {scheme.alias!r}.{slot_name} references "
                    f"Screen {screen.alias!r} which is not registered."
                )

    # 4. Every IssueType's __screen_scheme__ is registered.
    for it_cls in registry.issuetypes.values():
        ss = getattr(it_cls, "__screen_scheme__", None)
        if ss is not None and ss.alias not in registry.screen_schemes:
            problems.append(
                f"IssueType {it_cls.__name__!r} references ScreenScheme {ss.alias!r} which is not registered."
            )

    # 5. Every IssueType's __field_configuration__ is registered.
    for it_cls in registry.issuetypes.values():
        fc = getattr(it_cls, "__field_configuration__", None)
        if fc is not None and fc.alias not in registry.field_configurations:
            problems.append(
                f"IssueType {it_cls.__name__!r} references FieldConfiguration {fc.alias!r} which is not registered."
            )

    # 6. Every Project's __security_scheme__ is a registered declaration.
    for key, project_cls in registry.projects.items():
        ss = getattr(project_cls, "__security_scheme__", None)
        if ss is not None and getattr(ss, "alias", "") not in registry.security_schemes:
            problems.append(
                f"Project {key!r} references SecurityScheme {getattr(ss, 'alias', None)!r} which is not registered."
            )
        # 7. A scheme-side ``project=`` hint must name this project (or be
        # unset). A stale hint fails only the diff warning path — surface it
        # here too, where it's cheaper to fix.
        if ss is not None and getattr(ss, "project", None) not in (None, key):
            problems.append(
                f"Project {key!r} references SecurityScheme {ss.alias!r} whose "
                f"project hint is {ss.project!r}; expected None or {key!r}."
            )

        # 8. Every Project's __permission_scheme__ is a registered
        # declaration; a scheme-side ``project=`` hint must name this
        # project (or be unset) — same rules as the security scheme.
        ps = getattr(project_cls, "__permission_scheme__", None)
        if ps is not None and getattr(ps, "alias", "") not in registry.permission_schemes:
            problems.append(
                f"Project {key!r} references PermissionScheme {getattr(ps, 'alias', None)!r} which is not registered."
            )
        if ps is not None and getattr(ps, "project", None) not in (None, key):
            problems.append(
                f"Project {key!r} references PermissionScheme {ps.alias!r} whose "
                f"project hint is {ps.project!r}; expected None or {key!r}."
            )

        ns = getattr(project_cls, "__notification_scheme__", None)
        if ns is not None and getattr(ns, "alias", "") not in registry.notification_schemes:
            problems.append(
                f"Project {key!r} references NotificationScheme {getattr(ns, 'alias', None)!r} which is not registered."
            )

        # Every Project's __workflow_scheme__ is registered and its optional
        # ``project=`` hint names this project (or is unset).
        ws = getattr(project_cls, "__workflow_scheme__", None)
        if ws is not None and getattr(ws, "alias", "") not in registry.workflow_schemes:
            problems.append(
                f"Project {key!r} references WorkflowScheme {getattr(ws, 'alias', None)!r} which is not registered."
            )
        if ws is not None and getattr(ws, "project", None) not in (None, key):
            problems.append(
                f"Project {key!r} references WorkflowScheme {ws.alias!r} whose "
                f"project hint is {ws.project!r}; expected None or {key!r}."
            )

        # Every Project's __automation_rule_scheme__ is registered and its
        # optional ``project=`` hint names this project (or is unset).
        ars = getattr(project_cls, "__automation_rule_scheme__", None)
        if ars is not None and getattr(ars, "alias", "") not in registry.automation_rule_schemes:
            problems.append(
                f"Project {key!r} references AutomationRuleScheme "
                f"{getattr(ars, 'alias', None)!r} which is not registered."
            )
        if ars is not None and getattr(ars, "project", None) not in (None, key):
            problems.append(
                f"Project {key!r} references AutomationRuleScheme {ars.alias!r} whose "
                f"project hint is {ars.project!r}; expected None or {key!r}."
            )

        # 9. A Project's __permission_scheme__ may reference ProjectRole
        # holders by name; when the schema also declares those roles via
        # __roles__, the names must match exactly (case-insensitive), so a
        # typo'd holder does not silently grant to a different role.
        roles = getattr(project_cls, "__roles__", None) or {}
        from stint.roles import declared_holder_keys

        declared_role_names = declared_holder_keys(roles, registry.roles)
        if ps is not None and declared_role_names:
            for permission, holders in (getattr(ps, "grants", {}) or {}).items():
                for holder in holders:
                    if isinstance(holder, ProjectRole) and holder.name.lower() not in declared_role_names:
                        problems.append(
                            f"Project {key!r}: permission scheme {ps.alias!r} grants "
                            f"{permission} to ProjectRole {holder.name!r}, which the "
                            f"schema does not declare in __roles__; the role must exist "
                            f"in Jira (or be declared here) for the grant to hold anyone."
                        )
        if ns is not None and declared_role_names:
            for _event_id, notification_type, parameter in ns.declared_notifications():
                if (
                    notification_type_key(notification_type) == "projectrole"
                    and parameter.lower() not in declared_role_names
                ):
                    problems.append(
                        f"Project {key!r}: notification scheme {ns.alias!r} notifies "
                        f"ProjectRole {parameter!r}, which the schema does not declare in __roles__; "
                        f"the role must exist in Jira (or be declared here) for the recipient to hold anyone."
                    )

    # 10. Unknown permission keys in declared PermissionSchemes are already
    # rejected at declaration time (PermissionScheme.__post_init__ re-raises
    # RegistryError, which `stint validate` surfaces via the module import);
    # this loop catches schemes constructed with a mutated registry for
    # tests, and doubles as the documented "stint validate rejects unknown
    # permission keys" rule.
    from stint.schema.permissions import is_permission_key

    for alias, scheme in registry.permission_schemes.items():
        for permission in getattr(scheme, "grants", {}) or {}:
            if not is_permission_key(permission):
                problems.append(f"PermissionScheme {alias!r} grants unknown permission key {permission!r}.")

    # Every Workflow referenced by a WorkflowScheme (default or mappings)
    # exists in the registry.
    for ws_alias, ws in registry.workflow_schemes.items():
        default_wf = getattr(ws, "default", None)
        if default_wf is not None and getattr(default_wf, "alias", "") not in registry.workflows:
            problems.append(
                f"WorkflowScheme {ws_alias!r}.default references Workflow "
                f"{getattr(default_wf, 'alias', None)!r} which is not registered."
            )
        for it_alias, wf in (getattr(ws, "mappings", {}) or {}).items():
            if getattr(wf, "alias", "") not in registry.workflows:
                problems.append(
                    f"WorkflowScheme {ws_alias!r}.mappings[{it_alias!r}] references Workflow "
                    f"{getattr(wf, 'alias', None)!r} which is not registered."
                )

    # 11. Workflow restrict holders: a declared ProjectRole restrict must be
    # a role the schema declares in some project's __roles__ (same
    # case-insensitive cross-check as permission-scheme grants; project
    # roles are tenant-global), so a typo'd restrict does not silently
    # hand the transition to a different role.
    from stint.roles import declared_holder_keys

    declared_role_names = declared_holder_keys(
        (
            name
            for project_cls in registry.projects.values()
            for name in (getattr(project_cls, "__roles__", None) or {})
        ),
        registry.roles,
    )
    if declared_role_names:
        for wf_alias, workflow in registry.workflows.items():
            for transition in getattr(workflow, "transitions", ()) or ():
                for holder in getattr(transition, "restrict_to", ()) or ():
                    if isinstance(holder, ProjectRole) and holder.name.lower() not in declared_role_names:
                        problems.append(
                            f"Workflow {wf_alias!r} transition {transition.name!r} restricts to "
                            f"ProjectRole {holder.name!r}, which the schema does not declare "
                            f"in any project's __roles__; the role must exist in Jira (or be "
                            f"declared here) for the restrict to hold anyone."
                        )

    # 12. Automation rule schemes: registered bindings, guard allow-lists
    # cross-checked against __roles__, and guard field references
    # resolvable to declared custom fields.
    for scheme_alias, scheme in registry.automation_rule_schemes.items():
        for rule in getattr(scheme, "rules", ()) or ():
            if getattr(rule, "alias", "") not in registry.automation_rules:
                problems.append(
                    f"AutomationRuleScheme {scheme_alias!r} references rule {getattr(rule, 'alias', None)!r} "
                    f"which is not registered."
                )
        if getattr(scheme, "project", None) is not None and scheme.project not in registry.projects:
            problems.append(
                f"AutomationRuleScheme {scheme_alias!r} has project hint {scheme.project!r}, "
                f"which is not a declared Project key."
            )
    for guard_alias, guard in registry.automation_rules.items():
        if not getattr(guard, "is_guard", False):
            continue
        for _name, kind, declared in guard.writer_specs():
            if kind == "role" and declared.lower() not in declared_role_names:
                problems.append(
                    f"ControlFieldGuard {guard_alias!r} allows ProjectRole {declared!r}, which "
                    f"the schema does not declare in any project's __roles__; the role must "
                    f"exist in Jira (or be declared here) for the allow-list to hold anyone."
                )
        if guard.fields is not None:
            for field_ref in guard.fields:
                if isinstance(field_ref, CustomField) and field_ref.alias not in registry.custom_fields:
                    problems.append(
                        f"ControlFieldGuard {guard_alias!r} guards CustomField {field_ref.alias!r} "
                        f"which is not registered."
                    )
        if guard.comment is not None and "comment" in guard.on_violation:
            # Declaration time already rejects a bad template (the dataclass
            # raises); this re-checks for templates mutated after declaration.
            from stint.schema.automation import validate_guard_comment_template

            try:
                validate_guard_comment_template(guard.comment, guard_alias=guard_alias)
            except Exception as e:
                problems.append(str(e))

    # 13. Guard fields must sit on the bound project's Edit screen:
    # Automation's Edit issue action only writes fields the issue's edit
    # metadata exposes, and editmeta follows the Edit screen — a guard on a
    # field off it fires, posts its comment, and never restores (audit log:
    # "some of the set fields aren't available ... Fields ignored"; measured
    # live 2026-12-01). A guard that cannot restore is worse than none: its
    # comment still tells the editor the field was reverted.
    for project_cls in registry.projects.values():
        scheme = getattr(project_cls, "__automation_rule_scheme__", None)
        if scheme is None:
            continue
        guards = [rule for rule in (getattr(scheme, "rules", None) or ()) if getattr(rule, "is_guard", False)]
        if not guards:
            continue

        def _ref_key(ref: Any) -> str:
            return ref.alias if isinstance(ref, CustomField) else str(ref)

        edit_screens: dict[str, set[str]] = {}  # issuetype label -> edit-screen ref keys
        for it in getattr(project_cls, "__issuetypes__", ()) or ():
            ss = getattr(it, "__screen_scheme__", None)
            if ss is not None:
                edit_screens[getattr(it, "__alias__", it.__name__)] = {_ref_key(ref) for ref in ss.edit.fields}
        for guard in guards:
            if guard.fields is None:
                problems.append(
                    f"ControlFieldGuard {guard.alias!r} (bound to project {project_cls.__key__!r}) "
                    f"derives its fields from create/view minus edit — fields OFF the Edit "
                    f"screen. Automation's Edit issue action only writes fields the issue's "
                    f"Edit screen exposes, so such a guard fires, comments, and never "
                    f"restores. Put the guarded fields on the declared Edit screen and guard "
                    f"them with an explicit fields= list."
                )
                continue
            for field_ref in guard.fields:
                key = _ref_key(field_ref)
                missing_on = sorted(label for label, refs in edit_screens.items() if key not in refs)
                if missing_on:
                    problems.append(
                        f"ControlFieldGuard {guard.alias!r} guards {key!r}, which is not on the "
                        f"declared Edit screen of issuetype(s) {missing_on} on project "
                        f"{project_cls.__key__!r}. Automation's Edit issue action only writes "
                        f"fields the issue's Edit screen exposes (editmeta follows the Edit "
                        f"screen), so the guard cannot restore it there — it fires, comments, "
                        f"and the audit log shows the field ignored. Add {key!r} to the Edit "
                        f"screen(s) or drop it from fields=."
                    )

    # 12. A RoleReplacement is declared after the Role is dropped. The
    # migrate_to name may be a remaining declared Role or a live Jira role
    # the schema does not own (Administrators); apply resolves either.
    declared_role_keys = {alias.casefold() for alias in registry.roles}
    declared_role_keys.update(role.name.casefold() for role in registry.roles.values())
    for dropped, _replacement in registry.role_replacements.items():
        if dropped.casefold() in declared_role_keys:
            problems.append(
                f"RoleReplacement dropped={dropped!r} still matches a declared Role; "
                f"remove that Role before declaring the replacement."
            )

    # 12b. Components and versions name a registered project. Replacements
    # are declared after the object is dropped.
    for component in registry.components.values():
        if component.project not in registry.projects:
            problems.append(
                f"Component {component.alias!r} references project {component.project!r} which is not registered."
            )
    for version in registry.versions.values():
        if version.project not in registry.projects:
            problems.append(
                f"Version {version.alias!r} references project {version.project!r} which is not registered."
            )
    declared_component_keys = {alias.casefold() for alias in registry.components}
    declared_component_keys.update(item.name.casefold() for item in registry.components.values())
    for dropped, _replacement in registry.component_replacements.items():
        if dropped.casefold() in declared_component_keys:
            problems.append(
                f"ComponentReplacement dropped={dropped!r} still matches a declared Component; "
                f"remove that Component before declaring the replacement."
            )
    declared_version_keys = {alias.casefold() for alias in registry.versions}
    declared_version_keys.update(item.name.casefold() for item in registry.versions.values())
    for dropped, _replacement in registry.version_replacements.items():
        if dropped.casefold() in declared_version_keys:
            problems.append(
                f"VersionReplacement dropped={dropped!r} still matches a declared Version; "
                f"remove that Version before declaring the replacement."
            )

    # 13. Custom-field contexts name registered projects and issue types.
    for cf in registry.custom_fields.values():
        for ctx in cf.contexts:
            for project_key in ctx.projects:
                if project_key not in registry.projects:
                    problems.append(
                        f"CustomField {cf.alias!r} context {ctx.alias!r} references project "
                        f"{project_key!r} which is not registered."
                    )
            for issue_alias in ctx.issue_types:
                if issue_alias not in registry.issuetypes:
                    problems.append(
                        f"CustomField {cf.alias!r} context {ctx.alias!r} references issuetype "
                        f"{issue_alias!r} which is not registered."
                    )

    return problems


def validate_or_raise() -> None:
    """Run `validate()` and raise `ConfigurationError` if any problems found."""
    problems = validate()
    if problems:
        raise ConfigurationError("Schema validation failed:\n" + "\n".join(f"  - {p}" for p in problems))
