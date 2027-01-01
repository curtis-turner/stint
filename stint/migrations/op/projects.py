"""Project, project-role, and issue-type-scheme operations."""

from __future__ import annotations

from typing import Any

from stint.exceptions import ConfigurationError, ConflictError, NotFoundError
from stint.holders import HolderKind, canonical_holder_kind, is_holder_kind
from stint.lockout import (
    DEFAULT_ROLE_GUARD_PERMISSIONS,
)
from stint.migrations.context import MigrationContext, get_context
from stint.migrations.exceptions import MigrationError
from stint.migrations.op._guards import (
    _guard_role_removal,
)
from stint.migrations.op._helpers import (
    _clear_pending,
    _delete_tracked,
    _existing_id_or_none,
    _live_role_id,
    _pending_marker,
    _refuse_tmp,
    _require_alias,
    _require_existing,
    _resume_named,
    _write_pending,
    live_apply_role_name,
    resolve_apply_role_id,
)
from stint.state.file import (
    ProjectMapping,
    SimpleMapping,
)


# ── Projects ─────────────────────────────────────────────────────────
async def create_project(
    *,
    alias: str,
    key: str,
    name: str,
    project_type_key: str,
    lead: str,
    description: str = "",
    project_template_key: str | None = None,
    style: str = "company-managed",
    lead_role: str | None = None,
) -> str:
    """Create a Jira project. ``style`` selects CMP vs TMP (Cloud only).

    ``lead_role`` names an existing Jira project role the lead is added to
    after creation (rendered from ``Project.__lead_role__``): POST /project
    grants the lead no role, so tenants whose default permission scheme
    grants BROWSE_PROJECTS only through roles left the lead unable to see
    the project they own.

    On Cloud, TMP defaults a sensible project_template_key when one is not
    given (Atlassian's "next-gen" Kanban template). CMP now defaults too:
    **POST /project silently defaults to the same team-managed template when
    ``projectTemplateKey`` is omitted**, and a team-managed project ignores
    the entire scheme family (screens, ITSS, security schemes associate but
    no-op) — so an unplanned CMP create silently built a project the data
    plane couldn't use (the ``SEC`` incident: every create 400'd with "not
    on the appropriate screen" despite the migration chaining perfectly).

    Templates are matched to the declared style: a known team-managed
    template with ``style="company-managed"`` (or vice versa) raises before
    any wire call.
    """
    ctx = get_context()
    _require_alias(alias, "create_project")
    if style not in ("company-managed", "team-managed"):
        raise ConfigurationError(
            f"create_project: unknown style {style!r}; expected 'company-managed' or 'team-managed'"
        )
    if lead_role and style == "team-managed":
        raise ConfigurationError(
            "create_project: lead_role is a company-managed surface; "
            "team-managed projects do not support project-role actors"
        )
    existing = _existing_id_or_none(ctx.state.projects, alias)
    if existing is not None:
        # Resume path: a failed create may have persisted the project in
        # state without adding the lead to __lead_role__ (POST /project
        # grants no role). Re-apply — the role add is idempotent.
        if lead_role:
            resolved_lead = await ctx.engine.dialect.resolve_lead(lead)
            await _add_lead_to_role(ctx, existing, lead_role, resolved_lead)
        return existing
    _default_tmp_template_key = "com.pyxis.greenhopper.jira:gh-simplified-agility-kanban"
    _default_cmp_template_key = "com.pyxis.greenhopper.jira:gh-kanban-template"
    if style == "team-managed" and project_template_key is None:
        project_template_key = _default_tmp_template_key
    if style == "company-managed" and project_template_key is None:
        project_template_key = _default_cmp_template_key
    # Template/style mismatch is unforgeable at apply time: a project created
    # on the wrong template ignores its schemes entirely, and every later op
    # (and the style recorded in state) drifts forever.
    template_style = "team-managed" if "simplified-agility" in (project_template_key or "") else "company-managed"
    if project_template_key and template_style != style:
        raise ConfigurationError(
            f"create_project: template {project_template_key!r} creates a "
            f"{template_style} project but the schema declares style={style!r}. "
            f"Pass a matching project_template_key (for company-managed, "
            f"e.g. '{_default_cmp_template_key}')."
        )
    resolved_lead = await ctx.engine.dialect.resolve_lead(lead)
    # Adopt by key only when a pending marker was already present: a crash
    # between POST /project and persist leaves the key in Jira and the alias
    # absent from state. A first attempt POSTs even if that key is live.
    proj_id: str | None = None
    if _pending_marker(ctx.state, "project", alias) is not None:
        proj_id = await _existing_project_id(ctx, key)
    else:
        _write_pending(ctx.state, ctx.persist, "project", alias, name, token=key)
    if proj_id is None:
        proj_id = await ctx.engine.dialect.create_project(
            key=key,
            name=name,
            project_type_key=project_type_key,
            lead=resolved_lead,
            description=description,
            project_template_key=project_template_key,
        )
    if any(mapping.id == proj_id and other != alias for other, mapping in ctx.state.projects.items()):
        raise ConfigurationError(f"create_project: project key {key!r} is already recorded under another alias")
    # Persist before the lead-role add. If that add fails, the resume path
    # above sees the alias and re-applies the role.
    ctx.state.projects[alias] = ProjectMapping(id=proj_id, style=style, key=key)
    _clear_pending(ctx.state, "project", alias)
    ctx.persist()
    if lead_role:
        await _add_lead_to_role(ctx, proj_id, lead_role, resolved_lead)
    return proj_id


async def _existing_project_id(ctx: MigrationContext, key: str) -> str | None:
    """Return the live project id for ``key``, or None when Jira has no such project."""
    getter = getattr(ctx.engine.dialect, "get_project", None)
    if getter is None:
        return None
    try:
        payload = await getter(key)
    except NotFoundError:
        return None
    project_id = payload.get("id") if isinstance(payload, dict) else None
    return str(project_id) if project_id else None


async def _add_lead_to_role(ctx: Any, project_id: str, role_name: str, account_id: str) -> None:
    """Add the resolved lead to a named project role.

    POST /project grants the lead no role; tenants whose default permission
    scheme grants BROWSE_PROJECTS only through project roles leave the lead
    unable to browse the project they own (see Project.__lead_role__)."""
    live_name = await live_apply_role_name(ctx, role_name, project_id=project_id)
    await ctx.engine.dialect.add_project_role_actor(
        project_id,
        role_name=live_name,
        account_id=account_id,
    )


# ── Project roles (the object) ───────────────────────────────────────
async def create_project_role(*, alias: str, name: str, description: str = "") -> str:
    """Create a tenant-global role with no default actors.

    Idempotent. If the alias is already in state, return that id. A live
    same-named role is adopted only when a pending marker was already
    present. Seeded roles such as Administrators are recorded with
    ``adopt_project_role``. Membership is not set here.
    """
    ctx = get_context()
    _require_alias(alias, "create_project_role")
    existing = _existing_id_or_none(ctx.state.project_roles, alias)
    if existing is not None:
        return existing
    if _pending_marker(ctx.state, "project_role", alias) is not None:
        adopted = await _live_role_id(ctx, name)
        if adopted is not None:
            ctx.state.project_roles[alias] = SimpleMapping(id=adopted)
            _clear_pending(ctx.state, "project_role", alias)
            ctx.persist()
            return adopted
    else:
        _write_pending(ctx.state, ctx.persist, "project_role", alias, name)
    role_id = await ctx.engine.dialect.create_project_role(name=name, description=description)
    ctx.state.project_roles[alias] = SimpleMapping(id=role_id)
    _clear_pending(ctx.state, "project_role", alias)
    ctx.persist()
    return role_id


async def adopt_project_role(*, alias: str, name: str, role_id: str) -> str:
    """Record an existing role's id. Does not create and does not add actors."""
    ctx = get_context()
    _require_alias(alias, "adopt_project_role")
    existing = ctx.state.project_roles.get(alias)
    if existing is not None:
        if existing.id != role_id:
            raise ConfigurationError(
                f"adopt_project_role: alias {alias!r} is already mapped to {existing.id!r}, not {role_id!r}"
            )
        return existing.id
    ctx.state.project_roles[alias] = SimpleMapping(id=role_id)
    ctx.persist()
    return role_id


async def update_project_role(
    *,
    alias: str,
    name: str | None = None,
    description: str | None = None,
) -> None:
    """Rename or redescribe a tracked role. The PUT requires both fields,
    so the omitted one is read back and sent unchanged."""
    ctx = get_context()
    mapping = _require_existing("update_project_role", alias, ctx.state.project_roles)
    if name is None or description is None:
        live_name, live_description = await ctx.engine.dialect.get_project_role(mapping.id)
        name = live_name if name is None else name
        description = live_description if description is None else description
    await ctx.engine.dialect.update_project_role(mapping.id, name=name, description=description)


async def delete_project_role(*, alias: str, migrate_to: str = "") -> None:
    """Delete a tracked role. Idempotent: no-op when absent from state.

    ``migrate_to`` is a remaining role's alias, name, or id. When set,
    Jira's ``swap`` moves grants, security members, workflow restricts,
    and actors onto that role. When unset, Jira refuses the delete if
    the role is still in use (409); that refusal asks for a replacement
    instead of stripping access the schema does not own.
    """
    ctx = get_context()
    mapping = ctx.state.project_roles.get(alias)
    if mapping is None:
        return
    swap_id = ""
    if migrate_to:
        swap_id = await _resolve_role_migrate_to(ctx, migrate_to)
        if swap_id == mapping.id:
            raise ConfigurationError(f"delete_project_role: role {alias!r} cannot migrate onto itself")
    try:
        await _delete_tracked(
            ctx.state.project_roles,
            alias,
            ctx.persist,
            lambda stored: ctx.engine.dialect.delete_project_role(stored.id, swap=swap_id or None),
        )
    except ConflictError as exc:
        if migrate_to:
            raise
        raise MigrationError(
            f"delete_project_role: role {alias!r} is still in use and no replacement was "
            f"declared. Set RoleReplacement(dropped={alias!r}, migrate_to=...) to a remaining "
            f"role so those references move, then re-run with --allow-delete."
        ) from exc


async def _resolve_role_migrate_to(ctx: Any, migrate_to: str) -> str:
    """Role id for a replacement alias, live name, or raw id."""
    mapped = ctx.state.project_roles.get(migrate_to)
    if mapped is not None:
        return mapped.id
    for stored in ctx.state.project_roles.values():
        if stored.id == migrate_to:
            return stored.id
    found = await _live_role_id(ctx, migrate_to)
    if found:
        return found
    raise ConfigurationError(
        f"delete_project_role: migrate_to {migrate_to!r} is not a tracked role alias or a live role name."
    )


# ── Project role actors (__roles__) ──────────────────────────────────
async def add_project_role_actor(
    *,
    project_alias: str,
    role_name: str,
    actor_type: str,
    actor_value: str,
) -> None:
    """Add one actor (user or group) to a project role.

    ``actor_value`` is a declared user email/accountId or group name; user
    emails resolve through the user-search API. Records the resolved actor
    in state so re-runs stay idempotent after resolution. Idempotent on the
    wire too: Jira's "already in role" 400 is treated as done.
    """
    ctx = get_context()
    project = _require_existing("add_project_role_actor", project_alias, ctx.state.projects)
    _refuse_tmp(project, project_alias, "add_project_role_actor", ctx.state.jira_url)
    kind = canonical_holder_kind(actor_type)
    if kind is None or kind not in (HolderKind.USER, HolderKind.GROUP):
        raise ConfigurationError(
            f"add_project_role_actor: unknown actor_type {actor_type!r}; expected 'user' or 'group'"
        )
    actor_type = kind.value
    parameter = await ctx.engine.dialect.resolve_user(actor_value) if kind is HolderKind.USER else actor_value
    recorded = project.role_actors.setdefault(role_name, [])
    role_id = await resolve_apply_role_id(ctx, role_name, project_id=project.id)
    recorded_now = any(m.get("type") == actor_type and m.get("parameter") == parameter for m in recorded)
    if recorded_now:
        live = await ctx.engine.dialect.get_project_role_actors(project.id, role_id)
        if any(actor.type == actor_type and actor.parameter == parameter for actor in live):
            return  # recorded and still present in Jira
        project.role_actors[role_name] = [
            m for m in recorded if not (m.get("type") == actor_type and m.get("parameter") == parameter)
        ]
        recorded = project.role_actors[role_name]
        ctx.persist()
    if is_holder_kind(actor_type, HolderKind.USER):
        await ctx.engine.dialect.add_project_role_actors(project.id, role_id=role_id, users=[parameter])
    else:
        await ctx.engine.dialect.add_project_role_actors(project.id, role_id=role_id, groups=[parameter])
    recorded.append({"type": actor_type, "parameter": parameter})
    ctx.persist()


async def remove_project_role_actor(
    *,
    project_alias: str,
    role_name: str,
    actor_type: str,
    actor_parameter: str,
    allow_lockout: bool = False,
    required_permissions: list[str] | None = None,
) -> None:
    """Remove one actor (by resolved accountId/group name) from a role.

    Lockout guard: when the actor is the authenticated account itself (or a
    group it belongs to), refuse to plan the removal if it would leave the
    account without a role granting the required permissions under the
    project's bound permission scheme — unless ``allow_lockout`` is passed.
    """
    ctx = get_context()
    project = _require_existing("remove_project_role_actor", project_alias, ctx.state.projects)
    _refuse_tmp(project, project_alias, "remove_project_role_actor", ctx.state.jira_url)
    kind = canonical_holder_kind(actor_type)
    if kind is None or kind not in (HolderKind.USER, HolderKind.GROUP):
        raise ConfigurationError(
            f"remove_project_role_actor: unknown actor_type {actor_type!r}; expected 'user' or 'group'"
        )
    actor_type = kind.value
    dialect = ctx.engine.dialect
    if not allow_lockout:
        live_name = await live_apply_role_name(ctx, role_name, project_id=project.id)
        await _guard_role_removal(
            dialect,
            project_id=project.id,
            role_name=live_name,
            actor_type=actor_type,
            actor_parameter=actor_parameter,
            required=required_permissions or list(DEFAULT_ROLE_GUARD_PERMISSIONS),
        )
    role_id = await resolve_apply_role_id(ctx, role_name, project_id=project.id)
    if is_holder_kind(actor_type, HolderKind.USER):
        await dialect.remove_project_role_actor(project.id, role_id=role_id, user=actor_parameter)
    else:
        await dialect.remove_project_role_actor(project.id, role_id=role_id, group=actor_parameter)
    recorded = project.role_actors.get(role_name, [])
    project.role_actors[role_name] = [
        m for m in recorded if not (m.get("type") == actor_type and m.get("parameter") == actor_parameter)
    ]
    ctx.persist()


async def update_project(
    *,
    alias: str,
    name: str | None = None,
    lead: str | None = None,
    description: str | None = None,
) -> None:
    """Rename or re-describe an existing project, or change its lead."""
    ctx = get_context()
    mapping = _require_existing("update_project", alias, ctx.state.projects)
    resolved_lead = await ctx.engine.dialect.resolve_lead(lead) if lead is not None else None
    await ctx.engine.dialect.update_project(
        mapping.id,
        name=name,
        lead=resolved_lead,
        description=description,
    )


async def delete_project(*, alias: str, key: str) -> None:
    """Delete takes both id and key; Jira Cloud deletes by id. The key stays
    part of the stable op surface. Idempotent: no-op when alias is absent from
    state."""
    ctx = get_context()
    await _delete_tracked(
        ctx.state.projects,
        alias,
        ctx.persist,
        lambda mapping: ctx.engine.dialect.delete_project(project_id=mapping.id, project_key=key),
    )


async def set_project_issuetype_screen_scheme(
    *,
    project_alias: str,
    scheme_alias: str,
) -> None:
    ctx = get_context()
    project = _require_existing(
        "set_project_issuetype_screen_scheme",
        project_alias,
        ctx.state.projects,
    )
    _refuse_tmp(
        project,
        project_alias,
        "set_project_issuetype_screen_scheme",
        ctx.state.jira_url,
    )
    scheme = _require_existing(
        "set_project_issuetype_screen_scheme",
        scheme_alias,
        ctx.state.issuetype_screen_schemes,
    )
    await ctx.engine.dialect.set_project_issuetype_screen_scheme(
        project_id=project.id,
        scheme_id=scheme.id,
    )


async def set_project_field_configuration_scheme(
    *,
    project_alias: str,
    scheme_alias: str,
) -> None:
    ctx = get_context()
    project = _require_existing(
        "set_project_field_configuration_scheme",
        project_alias,
        ctx.state.projects,
    )
    _refuse_tmp(
        project,
        project_alias,
        "set_project_field_configuration_scheme",
        ctx.state.jira_url,
    )
    scheme = _require_existing(
        "set_project_field_configuration_scheme",
        scheme_alias,
        ctx.state.field_configuration_schemes,
    )
    await ctx.engine.dialect.set_project_field_configuration_scheme(
        project_id=project.id,
        scheme_id=scheme.id,
    )


# ── Issue type schemes ───────────────────────────────────────────────
async def create_issuetype_scheme(
    *,
    alias: str,
    name: str,
    issuetypes: list[str],
    default_issuetype: str,
    description: str = "",
) -> str:
    """``issuetypes`` is a list of issuetype aliases. ``default_issuetype`` is
    the alias used as the scheme's default; it must be in ``issuetypes``.
    Jira additionally requires at least one *standard* (non-subtask) issuetype
    in the list — the dialect surfaces that as a 400 if violated.
    """
    ctx = get_context()
    _require_alias(alias, "create_issuetype_scheme")
    existing = _existing_id_or_none(ctx.state.issuetype_schemes, alias)
    if existing is not None:
        return existing
    if not issuetypes:
        raise ConfigurationError("create_issuetype_scheme: `issuetypes` must be non-empty")
    if default_issuetype not in issuetypes:
        raise ConfigurationError(
            f"create_issuetype_scheme: default_issuetype {default_issuetype!r} must be one of {list(issuetypes)}"
        )
    issuetype_ids: list[str] = []
    for it_alias in issuetypes:
        m = _require_existing("create_issuetype_scheme", it_alias, ctx.state.issuetypes)
        issuetype_ids.append(m.id)
    default_id = ctx.state.issuetypes[default_issuetype].id
    adopted = await _resume_named(ctx, "issuetype_scheme", alias, name)
    if adopted is not None:
        ctx.state.issuetype_schemes[alias] = SimpleMapping(id=adopted)
        _clear_pending(ctx.state, "issuetype_scheme", alias)
        ctx.persist()
        return adopted
    scheme_id = await ctx.engine.dialect.create_issuetype_scheme(
        name=name,
        description=description,
        issuetype_ids=issuetype_ids,
        default_issuetype_id=default_id,
    )
    ctx.state.issuetype_schemes[alias] = SimpleMapping(id=scheme_id)
    _clear_pending(ctx.state, "issuetype_scheme", alias)
    ctx.persist()
    return scheme_id


async def update_issuetype_scheme(
    *,
    alias: str,
    name: str | None = None,
    description: str | None = None,
    default_issuetype: str | None = None,
    issuetypes: list[str] | None = None,
) -> None:
    """``issuetypes`` (when given) replaces the scheme's full member list;
    each entry is an issuetype alias resolved through ``state.issuetypes``.
    Members Jira holds that are not in the list are removed (Jira itself
    400s removals it cannot perform); the declared order is reconciled via
    the move endpoint.
    """
    ctx = get_context()
    mapping = _require_existing("update_issuetype_scheme", alias, ctx.state.issuetype_schemes)
    if issuetypes is not None:
        if not issuetypes:
            raise ConfigurationError("update_issuetype_scheme: `issuetypes` must be non-empty")
        if default_issuetype is not None and default_issuetype not in issuetypes:
            raise ConfigurationError(
                f"update_issuetype_scheme: default_issuetype {default_issuetype!r} must be one of {list(issuetypes)}"
            )
        issuetype_ids: list[str] | None = []
        for it_alias in issuetypes:
            m = _require_existing("update_issuetype_scheme", it_alias, ctx.state.issuetypes)
            issuetype_ids.append(m.id)
    else:
        issuetype_ids = None
    default_id: str | None = None
    if default_issuetype is not None:
        default_id = _require_existing(
            "update_issuetype_scheme",
            default_issuetype,
            ctx.state.issuetypes,
        ).id
    # Membership first: Jira requires the default issuetype to be a member of
    # the scheme, so a newly added default must land before the header update.
    if issuetype_ids is not None:
        await ctx.engine.dialect.set_issuetype_scheme_issuetypes(
            mapping.id,
            issuetype_ids=issuetype_ids,
        )
    if name is not None or description is not None or default_id is not None:
        await ctx.engine.dialect.update_issuetype_scheme(
            mapping.id,
            name=name,
            description=description,
            default_issuetype_id=default_id,
        )


async def delete_issuetype_scheme(*, alias: str) -> None:
    """Idempotent: no-op when alias is absent from state."""
    ctx = get_context()
    await _delete_tracked(
        ctx.state.issuetype_schemes,
        alias,
        ctx.persist,
        lambda mapping: ctx.engine.dialect.delete_issuetype_scheme(mapping.id),
    )


async def set_project_issuetype_scheme(
    *,
    project_alias: str,
    scheme_alias: str,
) -> None:
    ctx = get_context()
    project = _require_existing(
        "set_project_issuetype_scheme",
        project_alias,
        ctx.state.projects,
    )
    _refuse_tmp(
        project,
        project_alias,
        "set_project_issuetype_scheme",
        ctx.state.jira_url,
    )
    scheme = _require_existing(
        "set_project_issuetype_scheme",
        scheme_alias,
        ctx.state.issuetype_schemes,
    )
    await ctx.engine.dialect.set_project_issuetype_scheme(
        project_id=project.id,
        scheme_id=scheme.id,
    )


__all__ = [
    "_add_lead_to_role",
    "_existing_project_id",
    "add_project_role_actor",
    "adopt_project_role",
    "create_issuetype_scheme",
    "create_project",
    "create_project_role",
    "delete_issuetype_scheme",
    "delete_project",
    "delete_project_role",
    "remove_project_role_actor",
    "set_project_field_configuration_scheme",
    "set_project_issuetype_scheme",
    "set_project_issuetype_screen_scheme",
    "update_issuetype_scheme",
    "update_project",
    "update_project_role",
]
