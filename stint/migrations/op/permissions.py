"""Permission scheme operations."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from stint.dialects.base import CmpDialect
from stint.exceptions import ConfigurationError
from stint.holders import holder_kind_key
from stint.lockout import (
    DEFAULT_SCHEME_GUARD_PERMISSIONS,
)
from stint.migrations.context import get_context
from stint.migrations.op._guards import (
    _guard_grant_change,
)
from stint.migrations.op._helpers import (
    _clear_pending,
    _delete_tracked,
    _existing_id_or_none,
    _refuse_tmp,
    _require_alias,
    _require_existing,
    _resume_named,
)
from stint.state.file import (
    PermissionSchemeMapping,
)


# ── Permission schemes ───────────────────────────────────────────────
async def create_permission_scheme(
    *,
    alias: str,
    name: str,
    description: str = "",
    copy_from: str | None = None,
    grants: Iterable[Mapping[str, Any]] | None = None,
) -> str:
    """Create a Jira permission scheme and register its alias→id mapping.

    ``grants`` entries carry the declared shape:
    ``dict(permission=..., holder_type=..., holder_parameter=...)`` where
    ``holder_parameter`` is the *declared* value (role name, user email or
    accountId, group name, or "" for parameterless holders). Role names
    resolve to role ids and emails to accountIds at apply time.

    ``copy_from`` names an existing scheme (by Jira name) whose grants seed
    the new scheme before the declared grants are added; inherited grants
    are NOT managed afterwards.

    Returns the new Jira scheme id. Idempotent: re-run returns the existing
    id and adds any missing declared grants (mirroring
    ``create_issue_security_scheme``)."""
    ctx = get_context()
    _require_alias(alias, "create_permission_scheme")
    existing = _existing_id_or_none(ctx.state.permission_schemes, alias)
    if existing is not None:
        mapping = ctx.state.permission_schemes[alias]
        if copy_from and not mapping.copy_from:
            mapping.copy_from = copy_from
            ctx.persist()
        await _fill_missing_grants(ctx, alias, grants or [])
        return existing
    adopted = await _resume_named(ctx, "permission_scheme", alias, name)
    if adopted is not None:
        mapping = PermissionSchemeMapping(id=adopted, copy_from=copy_from)
        ctx.state.permission_schemes[alias] = mapping
        _clear_pending(ctx.state, "permission_scheme", alias)
        ctx.persist()
        await _capture_grant_state(ctx, alias, mapping, [])
        await _fill_missing_grants(ctx, alias, grants or [])
        return adopted
    resolved: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    if copy_from:
        source_id = await ctx.engine.dialect.find_permission_scheme_id_by_name(copy_from)
        if source_id is None:
            raise ConfigurationError(
                f"create_permission_scheme: copy_from scheme {copy_from!r} not found in Jira (matched by exact name)."
            )
        source = await ctx.engine.dialect.get_permission_scheme(source_id)
        for g in source.grants:
            key = (g.permission, g.holder_type, g.holder_parameter)
            if key not in seen:
                seen.add(key)
                resolved.append({"permission": g.permission, "holder": _holder_body(g.holder_type, g.holder_parameter)})
    for entry in grants or []:
        holder_type = str(entry.get("holder_type", ""))
        holder_parameter = str(entry.get("holder_parameter", ""))
        parameter = await _resolve_permission_holder(ctx.engine.dialect, holder_type, holder_parameter, project_id=None)
        key = (str(entry.get("permission", "")), holder_type, parameter)
        if key not in seen:
            seen.add(key)
            resolved.append({"permission": key[0], "holder": _holder_body(holder_type, parameter)})
    scheme_id = await ctx.engine.dialect.create_permission_scheme(
        name=name,
        description=description,
        permissions=resolved or None,
    )
    mapping = PermissionSchemeMapping(id=scheme_id, copy_from=copy_from)
    ctx.state.permission_schemes[alias] = mapping
    _clear_pending(ctx.state, "permission_scheme", alias)
    ctx.persist()
    await _capture_grant_state(ctx, alias, mapping, resolved)
    return scheme_id


def _holder_body(holder_type: str, parameter: str) -> dict[str, str]:
    body: dict[str, str] = {"type": holder_type}
    if parameter:
        body["parameter"] = parameter
    return body


async def _resolve_permission_holder(
    dialect: CmpDialect,
    holder_type: str,
    holder_parameter: str,
    *,
    project_id: str | None = None,
) -> str:
    """Resolve a declared holder value to Jira's ``holder.parameter`` form.

    Users resolve emails via user search. projectRole holders resolve a
    declared Role alias through state, or a brownfield role name through
    the global role listing. Jira's projectRole holder parameter is the id.
    """
    from stint.holders import HolderKind, is_holder_kind
    from stint.migrations.context import get_context
    from stint.migrations.op._helpers import resolve_apply_role_id

    if is_holder_kind(holder_type, HolderKind.PROJECT_ROLE) and holder_parameter:
        return await resolve_apply_role_id(get_context(), holder_parameter)
    return await dialect.resolve_permission_holder(holder_type, holder_parameter)


async def _capture_grant_state(
    ctx: Any,
    alias: str,
    mapping: PermissionSchemeMapping,
    resolved: list[dict[str, Any]],
) -> None:
    """Record resolved grants and their Jira grant ids in state."""
    scheme = await ctx.engine.dialect.get_permission_scheme(mapping.id)
    live: dict[tuple[str, str, str], str] = {
        (g.permission, g.holder_type, g.holder_parameter): g.id for g in scheme.grants
    }
    for entry in resolved:
        permission = entry["permission"]
        holder = entry["holder"]
        parameter = holder.get("parameter", "")
        key = (permission, holder["type"], parameter)
        if key in live:
            mapping.grant_ids[PermissionSchemeMapping.grant_key(*key)] = live[key]
        mapping.grants.append({"permission": permission, "type": holder["type"], "parameter": parameter})
    ctx.persist()


async def _fill_missing_grants(ctx: Any, alias: str, grants: Iterable[Mapping[str, Any]]) -> None:
    """Resume path: add declared grants that are missing from Jira."""
    for entry in grants or []:
        holder_type = str(entry.get("holder_type", ""))
        holder_parameter = str(entry.get("holder_parameter", ""))
        permission = str(entry.get("permission", ""))
        await add_permission_grant(
            scheme_alias=alias,
            permission=permission,
            holder_type=holder_type,
            holder_parameter=holder_parameter,
        )


async def update_permission_scheme(
    *,
    alias: str,
    name: str | None = None,
    description: str | None = None,
) -> None:
    """Update a permission scheme's name/description. Grant changes go
    through ``add_permission_grant``/``remove_permission_grant`` (a bare PUT
    with a permissions list would replace every grant)."""
    ctx = get_context()
    mapping = _require_existing("update_permission_scheme", alias, ctx.state.permission_schemes)
    await ctx.engine.dialect.update_permission_scheme(
        mapping.id,
        name=name,
        description=description,
    )


async def add_permission_grant(
    *,
    scheme_alias: str,
    permission: str,
    holder_type: str,
    holder_parameter: str = "",
) -> str:
    """Add one grant to an existing permission scheme.

    ``holder_parameter`` is the declared value (role name / user email or
    accountId / group name); it resolves at apply time. Records the
    resolved grant in state. Idempotent on the wire: Jira's "already
    exists" 400 is treated as done. Adding a grant can only widen access,
    so no lockout guard runs here.
    """
    ctx = get_context()
    mapping = _require_existing("add_permission_grant", scheme_alias, ctx.state.permission_schemes)
    parameter = await _resolve_permission_holder(ctx.engine.dialect, holder_type, holder_parameter, project_id=None)
    recorded = {(g["permission"], g["type"], g["parameter"]) for g in mapping.grants}
    if (permission, holder_type, parameter) in recorded:
        if await _permission_grant_is_live(
            ctx.engine.dialect,
            scheme_id=mapping.id,
            permission=permission,
            holder_type=holder_type,
            parameter=parameter,
        ):
            return parameter  # recorded and still present in Jira
        mapping.grants = [
            g
            for g in mapping.grants
            if not (g["permission"] == permission and g["type"] == holder_type and g["parameter"] == parameter)
        ]
        mapping.grant_ids.pop(PermissionSchemeMapping.grant_key(permission, holder_type, parameter), None)
        ctx.persist()
    # No lockout guard on adds: adding a grant can only widen access.
    grant_id = await ctx.engine.dialect.add_permission_grant(
        mapping.id,
        permission=permission,
        holder_type=holder_type,
        holder_parameter=parameter,
    )
    if grant_id:
        mapping.grant_ids[PermissionSchemeMapping.grant_key(permission, holder_type, parameter)] = grant_id
    mapping.grants.append({"permission": permission, "type": holder_type, "parameter": parameter})
    ctx.persist()
    return parameter


async def _permission_grant_is_live(
    dialect: CmpDialect,
    *,
    scheme_id: str,
    permission: str,
    holder_type: str,
    parameter: str,
) -> bool:
    scheme = await dialect.get_permission_scheme(scheme_id)
    return any(
        grant.permission == permission
        and holder_kind_key(grant.holder_type) == holder_kind_key(holder_type)
        and grant.holder_parameter == parameter
        for grant in scheme.grants
    )


async def remove_permission_grant(
    *,
    scheme_alias: str,
    permission: str,
    holder_type: str,
    holder_parameter: str,
    allow_lockout: bool = False,
    required_permissions: list[str] | None = None,
) -> None:
    """Remove one grant (matched by permission + holder) from a scheme.

    ``holder_parameter`` is the resolved value (accountId / role id / group
    name) from reflection. The grant id is resolved against the live scheme
    (state's id may predate an out-of-band edit). Lockout guard: refuses
    when the authenticated account would lose a required permission,
    unless ``allow_lockout`` is passed.
    """
    ctx = get_context()
    mapping = _require_existing("remove_permission_grant", scheme_alias, ctx.state.permission_schemes)
    if not allow_lockout:
        await _guard_grant_change(
            ctx,
            mapping,
            required=required_permissions or list(DEFAULT_SCHEME_GUARD_PERMISSIONS),
            removed=(permission, holder_type, holder_parameter),
        )
    live = await ctx.engine.dialect.get_permission_scheme(mapping.id)
    grant_id = ""
    for g in live.grants:
        if (g.permission, g.holder_type, g.holder_parameter) == (permission, holder_type, holder_parameter):
            grant_id = g.id
            break
    if not grant_id:
        stored = mapping.grant_ids.get(PermissionSchemeMapping.grant_key(permission, holder_type, holder_parameter))
        grant_id = stored or ""
    if not grant_id:
        # Already gone (idempotent re-run or out-of-band removal).
        mapping.grants = [
            g
            for g in mapping.grants
            if (g["permission"], g["type"], g["parameter"]) != (permission, holder_type, holder_parameter)
        ]
        ctx.persist()
        return
    await ctx.engine.dialect.remove_permission_grant(mapping.id, grant_id)
    mapping.grants = [
        g
        for g in mapping.grants
        if (g["permission"], g["type"], g["parameter"]) != (permission, holder_type, holder_parameter)
    ]
    ctx.persist()


async def delete_permission_scheme(*, alias: str) -> None:
    """Delete the scheme by id. Idempotent: no-op when absent from state.

    Jira refuses to delete a scheme still associated with a project — the
    emitted delete order handles that; a hand-written migration must unbind
    first (its 400 surfaces here)."""
    ctx = get_context()
    await _delete_tracked(
        ctx.state.permission_schemes,
        alias,
        ctx.persist,
        lambda mapping: ctx.engine.dialect.delete_permission_scheme(mapping.id),
    )


async def set_project_permission_scheme(*, project_alias: str, scheme_alias: str) -> None:
    """Bind a permission scheme to a project (synchronous PUT)."""
    ctx = get_context()
    project = _require_existing("set_project_permission_scheme", project_alias, ctx.state.projects)
    _refuse_tmp(project, project_alias, "set_project_permission_scheme", ctx.state.jira_url)
    scheme = _require_existing("set_project_permission_scheme", scheme_alias, ctx.state.permission_schemes)
    await ctx.engine.dialect.assign_permission_scheme(project_id=project.id, scheme_id=scheme.id)


__all__ = [
    "_capture_grant_state",
    "_fill_missing_grants",
    "_holder_body",
    "_permission_grant_is_live",
    "_resolve_permission_holder",
    "add_permission_grant",
    "create_permission_scheme",
    "delete_permission_scheme",
    "remove_permission_grant",
    "set_project_permission_scheme",
    "update_permission_scheme",
]
