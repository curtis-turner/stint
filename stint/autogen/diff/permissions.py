"""Diff permission schemes and project roles."""

from __future__ import annotations

from typing import TYPE_CHECKING

from stint.autogen.desired import (
    DesiredSnapshot,
)
from stint.autogen.diff.notifications import live_notification_uses_role
from stint.holders import HolderKind, holder_kind_key, is_holder_kind
from stint.roles import casefold_role_index, live_role_name, resolve_declared_role_id, role_named
from stint.schema.notifications import notification_type_key

if TYPE_CHECKING:
    from stint.state.file import StateFile
    from stint.state.snapshot import Snapshot

from stint.autogen.diff._helpers import (
    _find_project_by_id,
    _warn_orphans,
)
from stint.autogen.diff.changes import (
    AddPermissionGrant,
    AddProjectRoleActor,
    AdoptProjectRole,
    CreatePermissionScheme,
    CreateProjectRole,
    DeletePermissionScheme,
    DeleteProjectRole,
    DiffResult,
    RemovePermissionGrant,
    RemoveProjectRoleActor,
    UpdatePermissionScheme,
    UpdateProjectRole,
)
from stint.lockout import restrict_rule_parameters


# ── Permission schemes ───────────────────────────────────────────────
def _diff_permission_schemes(
    r: DiffResult,
    desired: DesiredSnapshot,
    snapshot: Snapshot,
    state: StateFile,
    allow_delete: bool,
    member_params: dict[str, str] | None = None,
) -> None:
    """Diff desired permission schemes against reflection.

    Grant policy (explicit, documented): declared grants are always managed
    (added when missing). Live grants that are NOT declared are removed only
    when the scheme has no ``copy_from`` (exact policy, ``--allow-delete``
    gated); with ``copy_from`` they are inherited/unmanaged and only
    ``engine.check`` reports them.
    """
    for alias, want in desired.permission_schemes.items():
        if want.project is not None and want.project not in desired.projects:
            r.warnings.append(
                f"permission_scheme {alias!r}: link target project {want.project!r} "
                f"is not a declared Project key; the associate op will fail until "
                f"the schema declares it (Project alias is authoritative)."
            )
        if alias not in state.permission_schemes:
            r.changes.append(
                CreatePermissionScheme(
                    alias=alias,
                    name=want.name,
                    description=want.description,
                    copy_from=want.copy_from,
                    grants=tuple((g.permission, g.holder_type, g.holder_parameter) for g in want.grants),
                )
            )
            continue
        mapping = state.permission_schemes[alias]
        actual = snapshot.permission_schemes.get(mapping.id)
        if actual is None:
            r.warnings.append(
                f"permission_scheme {alias!r}: state references id {mapping.id!r} "
                f"but it's not present in Jira (out-of-band delete?)"
            )
            continue
        name_change = want.name if actual.name != want.name else None
        desc_change = want.description if actual.description != want.description else None
        if name_change is not None or desc_change is not None:
            r.changes.append(UpdatePermissionScheme(alias=alias, name=name_change, description=desc_change))
        actual_grants = {(g.permission, holder_kind_key(g.holder_type), g.holder_parameter): g for g in actual.grants}
        declared_resolved: set[tuple[str, str, str]] = set()
        unresolved_role_permissions: set[str] = set()
        for grant in want.grants:
            resolved = _resolve_grant_parameter(
                grant.holder_type, grant.holder_parameter, member_params, snapshot, desired, state
            )
            if resolved is None:
                # The role name is not in the snapshot, so the live role id
                # cannot be matched. Removing a live projectRole grant for
                # this permission could strip the holder the schema meant.
                unresolved_role_permissions.add(grant.permission)
                r.warnings.append(
                    f"permission_scheme {alias!r}: grant {grant.permission} to projectRole "
                    f"{grant.holder_parameter!r} could not be resolved, so live projectRole "
                    f"grants for that permission are not removed."
                )
            else:
                declared_resolved.add((grant.permission, holder_kind_key(grant.holder_type), resolved))
                if (grant.permission, holder_kind_key(grant.holder_type), resolved) in actual_grants:
                    continue
            r.changes.append(
                AddPermissionGrant(
                    scheme_alias=alias,
                    permission=grant.permission,
                    holder_type=grant.holder_type,
                    holder_parameter=grant.holder_parameter,
                )
            )
        if want.copy_from is None and not mapping.copy_from:
            # Exact policy: live grants that are not declared are drift.
            # A recorded copy_from keeps inherited grants unmanaged even
            # after the schema drops copy_from.
            for (permission, holder_type, holder_parameter), live_grant in sorted(actual_grants.items()):
                if (permission, holder_type, holder_parameter) in declared_resolved:
                    continue
                if is_holder_kind(holder_type, HolderKind.PROJECT_ROLE) and permission in unresolved_role_permissions:
                    continue
                if allow_delete:
                    r.changes.append(
                        RemovePermissionGrant(
                            scheme_alias=alias,
                            permission=permission,
                            holder_type=live_grant.holder_type,
                            holder_parameter=holder_parameter,
                        )
                    )
                else:
                    r.warnings.append(
                        f"permission_scheme {alias!r}: grant {permission} to "
                        f"{live_grant.holder_type} {holder_parameter!r} is in Jira but not in "
                        f"schema. Re-run with --allow-delete to remove."
                    )

    if allow_delete:
        for alias in sorted(state.permission_schemes):
            if alias not in desired.permission_schemes:
                r.changes.append(DeletePermissionScheme(alias=alias))
    else:
        _warn_orphans(r, "permission_scheme", state.permission_schemes, desired.permission_schemes)


def _resolve_grant_parameter(
    holder_type: str,
    holder_parameter: str,
    member_params: dict[str, str] | None,
    snapshot: Snapshot,
    desired: DesiredSnapshot | None = None,
    state: StateFile | None = None,
) -> str | None:
    """Resolve a declared grant holder parameter to Jira's holder form.

    Users: email → accountId via ``member_params`` (fallback: the declared
    value, assumed already-resolved). projectRole: alias or name → role id
    via the tracked id, declared Role, or snapshot name map. None when the
    holder is unresolved. An unresolved role still emits the grant so
    apply-time lookup can fail loudly, and the caller must not treat "" as
    that role's id. Everything else passes through.
    """
    if is_holder_kind(holder_type, HolderKind.USER):
        return (member_params or {}).get(holder_parameter, holder_parameter)
    if is_holder_kind(holder_type, HolderKind.PROJECT_ROLE):
        return _project_role_id(snapshot, holder_parameter, desired=desired, state=state)
    return holder_parameter


def _project_role_id(
    snapshot: Snapshot,
    name: str,
    *,
    desired: DesiredSnapshot | None = None,
    state: StateFile | None = None,
) -> str | None:
    """Role id for a declared alias or name.

    A declared ``Role`` alias follows the tracked id. The current declared
    name still matches. A role the schema does not declare is looked up by
    Jira name, case-insensitively.
    """
    return resolve_declared_role_id(
        name,
        live_roles=snapshot.project_roles or {},
        state_roles=getattr(state, "project_roles", None) if state is not None else None,
        declared_roles=desired.project_roles if desired is not None else None,
    )


# ── Project role actors ──────────────────────────────────────────────
def _live_role_by_name(snapshot: Snapshot) -> dict[str, tuple[str, str, str]]:
    """casefold(name) -> (live name, id, description)."""
    descriptions = getattr(snapshot, "project_role_descriptions", None) or {}
    return casefold_role_index(
        {name: (name, role_id, descriptions.get(name, "")) for name, role_id in (snapshot.project_roles or {}).items()}
    )


def _role_replacement(replacements: dict[str, str], alias: str, live_name: str | None) -> str:
    """Remaining-role designation for a tracked role the schema dropped."""
    if not replacements:
        return ""
    lowered = {key.casefold(): value for key, value in replacements.items()}
    for key in (alias, live_name or ""):
        if not key:
            continue
        if key in replacements:
            return replacements[key]
        found = lowered.get(key.casefold())
        if found:
            return found
    return ""


def _role_names_match(declared: str, alias: str, live_name: str | None) -> bool:
    """True when a declared holder names the dropped role."""
    folded = declared.casefold()
    if folded == alias.casefold():
        return True
    return bool(live_name and folded == live_name.casefold())


def _declared_role_references(
    desired: DesiredSnapshot,
    alias: str,
    live_name: str | None,
) -> list[str]:
    """Schema holders that still name a role the schema dropped."""
    refs: list[str] = []
    for scheme in desired.permission_schemes.values():
        for grant in scheme.grants:
            if is_holder_kind(grant.holder_type, HolderKind.PROJECT_ROLE) and _role_names_match(
                grant.holder_parameter, alias, live_name
            ):
                refs.append(f"permission_scheme {scheme.alias!r} grant {grant.permission}")
    for scheme in desired.security_schemes.values():
        for level in scheme.levels:
            for member in level.members:
                if is_holder_kind(member.type, HolderKind.PROJECT_ROLE) and _role_names_match(
                    member.value, alias, live_name
                ):
                    refs.append(f"security_scheme {scheme.alias!r} level {level.name!r}")
    for workflow in desired.workflows.values():
        for transition in workflow.transitions:
            for holder in transition.restrict_to:
                if is_holder_kind(holder.holder_type, HolderKind.PROJECT_ROLE) and _role_names_match(
                    holder.holder_parameter, alias, live_name
                ):
                    refs.append(f"workflow {workflow.alias!r} transition {transition.name!r}")
    for project in desired.projects.values():
        if project.lead_role and _role_names_match(project.lead_role, alias, live_name):
            refs.append(f"project {project.alias!r} __lead_role__")
        for role in project.roles:
            if _role_names_match(role.role_name, alias, live_name):
                refs.append(f"project {project.alias!r} __roles__")
    for rule in desired.automation_rules.values():
        for kind, declared in rule.allowed_writers:
            if kind.casefold() in {"role", "projectrole"} and _role_names_match(declared, alias, live_name):
                refs.append(f"automation_rule {rule.alias!r} allowed_writers")
        for _name, kind, declared in rule.refs:
            if kind.casefold() in {"role", "projectrole"} and _role_names_match(declared, alias, live_name):
                refs.append(f"automation_rule {rule.alias!r} ref")
    for scheme in desired.notification_schemes.values():
        for _event_id, notification_type, parameter in scheme.notifications:
            if notification_type_key(notification_type) == "projectrole" and _role_names_match(
                parameter, alias, live_name
            ):
                refs.append(f"notification_scheme {scheme.alias!r} recipient")
    return refs


def _live_role_in_use(snapshot: Snapshot, role_id: str, live_name: str | None) -> bool:
    """True when reflection still stores this role id or name."""
    for scheme in (snapshot.permission_schemes or {}).values():
        for grant in scheme.grants:
            if is_holder_kind(grant.holder_type, HolderKind.PROJECT_ROLE) and grant.holder_parameter == role_id:
                return True
    for scheme in (snapshot.security_schemes or {}).values():
        for level in scheme.levels:
            for member in level.members:
                if not is_holder_kind(member.type, HolderKind.PROJECT_ROLE):
                    continue
                parameter = member.parameter or member.name
                if parameter == role_id or (live_name and parameter.casefold() == live_name.casefold()):
                    return True
    for workflow in (snapshot.workflows or {}).values():
        for transition in workflow.transitions:
            params = restrict_rule_parameters(transition.conditions)
            if not params:
                continue
            role_ids = {part.strip() for part in str(params.get("roleIds", "")).split(",") if part.strip()}
            if role_id in role_ids:
                return True
    if live_name:
        for project in (snapshot.projects or {}).values():
            actors = role_named(project.roles, live_name)
            if actors:
                return True
    return live_notification_uses_role(snapshot, role_id)


def _diff_role_objects(
    r: DiffResult,
    desired: DesiredSnapshot,
    snapshot: Snapshot,
    state: StateFile,
    allow_delete: bool = False,
) -> None:
    """Create, adopt, rename, or delete declared roles.

    A dropped role is deleted only with ``allow_delete``. Declared holders
    that still name it block the delete. Live grants, security members,
    restricts, and actors need a ``RoleReplacement`` so Jira can swap.
    """
    live = _live_role_by_name(snapshot)
    id_to_name = {role_id: name for name, role_id in (snapshot.project_roles or {}).items()}
    descriptions = getattr(snapshot, "project_role_descriptions", None) or {}
    for alias, want in desired.project_roles.items():
        match = live.get(want.name.casefold())
        if alias not in state.project_roles:
            if match is None:
                r.changes.append(CreateProjectRole(alias=alias, name=want.name, description=want.description))
            else:
                live_name, role_id, live_description = match
                r.changes.append(AdoptProjectRole(alias=alias, name=live_name, role_id=role_id))
                if want.description and want.description != live_description:
                    r.changes.append(UpdateProjectRole(alias=alias, description=want.description))
            continue
        stored_id = state.project_roles[alias].id
        live_name = id_to_name.get(stored_id)
        if live_name is None:
            r.warnings.append(
                f"project_role {alias!r}: state references id {stored_id!r} but it is not in Jira "
                "(out-of-band delete?)."
            )
            continue
        name_change = want.name if live_name.casefold() != want.name.casefold() else None
        live_description = descriptions.get(live_name, "")
        desc_change = want.description if want.description and want.description != live_description else None
        if name_change is not None or desc_change is not None:
            r.changes.append(UpdateProjectRole(alias=alias, name=name_change, description=desc_change))
    for alias in sorted(state.project_roles):
        if alias in desired.project_roles:
            continue
        stored_id = state.project_roles[alias].id
        live_name = id_to_name.get(stored_id)
        if live_name is None:
            r.warnings.append(
                f"project_role {alias!r}: state references id {stored_id!r} but it is not in Jira "
                "(out-of-band delete?)."
            )
            continue
        declared_refs = _declared_role_references(desired, alias, live_name)
        if declared_refs:
            r.warnings.append(
                f"project_role {alias!r} is in state but not in the schema, and the schema still "
                f"names it ({declared_refs[0]}). Drop those holders before deleting the role."
            )
            continue
        migrate_to = _role_replacement(desired.role_replacements, alias, live_name)
        in_use = _live_role_in_use(snapshot, stored_id, live_name)
        if not allow_delete:
            extra = ""
            if in_use and not migrate_to:
                extra = (
                    f" If Jira still uses it, set RoleReplacement(dropped={alias!r}, migrate_to=...) "
                    "to a remaining role so those references move."
                )
            elif migrate_to:
                extra = f" Apply will swap remaining references to {migrate_to!r}."
            r.warnings.append(
                f"project_role {alias!r} is in state but not in the schema. "
                f"Re-run with --allow-delete to remove.{extra}"
            )
            continue
        if in_use and not migrate_to:
            r.warnings.append(
                f"project_role {alias!r} is still used in Jira and has no RoleReplacement. "
                f"Set RoleReplacement(dropped={alias!r}, migrate_to=...) to a remaining role "
                "so grants, security members, restricts, and actors move, then re-run with "
                "--allow-delete."
            )
            continue
        r.changes.append(DeleteProjectRole(alias=alias, migrate_to=migrate_to))


def _diff_project_roles(
    r: DiffResult,
    desired: DesiredSnapshot,
    snapshot: Snapshot,
    state: StateFile,
    allow_delete: bool,
    member_params: dict[str, str] | None = None,
) -> None:
    """Diff declared ``__roles__`` memberships against reflection.

    Roles that are not declared are left alone (unmanaged), so adopting
    stint on an existing project never wipes its memberships. Within a
    declared role, actors absent from the declaration are removed — gated
    behind ``allow_delete`` like every destructive change.
    """
    for alias, want in desired.projects.items():
        if not want.roles:
            continue
        if alias not in state.projects:
            # The project is being created in this same migration: only
            # adds exist (phase-ordered after CreateProject).
            for role in want.roles:
                for actor_type, actor_value in role.actors:
                    r.changes.append(
                        AddProjectRoleActor(
                            project_alias=alias,
                            role_name=role.role_name,
                            actor_type=actor_type,
                            actor_value=actor_value,
                        )
                    )
            continue
        existing_id = state.projects[alias].id
        actual = _find_project_by_id(snapshot, existing_id)
        if actual is None:
            r.warnings.append(f"project {alias!r}: state references id {existing_id!r} but it's not present in Jira")
            continue
        for role in want.roles:
            live_name = live_role_name(
                role.role_name,
                live_roles=snapshot.project_roles or {},
                state_roles=state.project_roles,
                declared_roles=desired.project_roles,
            )
            live_actors = role_named(actual.roles, live_name)
            actual_actors = {(a.type, a.parameter) for a in (live_actors or ()) if a.parameter}
            if not actual_actors and live_actors is None:
                r.warnings.append(
                    f"project {alias!r}: declared role {role.role_name!r} was not found "
                    f"on the project in Jira; the actor add(s) will fail at apply time "
                    f"unless the role exists (Jira templates create a default role set)."
                )
            declared: set[tuple[str, str]] = set()
            for actor_type, actor_value in role.actors:
                resolved = actor_value
                if is_holder_kind(actor_type, HolderKind.USER):
                    resolved = (member_params or {}).get(actor_value, actor_value)
                declared.add((actor_type, resolved))
                if (actor_type, resolved) not in actual_actors:
                    r.changes.append(
                        AddProjectRoleActor(
                            project_alias=alias,
                            role_name=role.role_name,
                            actor_type=actor_type,
                            actor_value=actor_value,
                        )
                    )
            for actor_type, parameter in sorted(actual_actors - declared):
                if allow_delete:
                    r.changes.append(
                        RemoveProjectRoleActor(
                            project_alias=alias,
                            role_name=role.role_name,
                            actor_type=actor_type,
                            actor_parameter=parameter,
                        )
                    )
                else:
                    r.warnings.append(
                        f"project {alias!r}: role {role.role_name!r} actor "
                        f"{actor_type} {parameter!r} is in Jira but not in the "
                        f"declared __roles__. Re-run with --allow-delete to remove."
                    )


def _resolve_project_key(
    alias: str,
    state: StateFile,
    snapshot: Snapshot,
) -> str | None:
    project_id = state.projects[alias].id
    for proj in snapshot.projects.values():
        if proj.id == project_id:
            return proj.key
    return None


__all__ = [
    "_declared_role_references",
    "_diff_permission_schemes",
    "_diff_project_roles",
    "_diff_role_objects",
    "_live_role_by_name",
    "_live_role_in_use",
    "_project_role_id",
    "_resolve_grant_parameter",
    "_resolve_project_key",
    "_role_replacement",
]
