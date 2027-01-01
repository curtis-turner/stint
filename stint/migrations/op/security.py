"""Issue security scheme operations."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from stint.dialects.base import CmpDialect
from stint.exceptions import ConfigurationError, StintError
from stint.holders import holder_kind_key
from stint.migrations.context import get_context
from stint.migrations.exceptions import MigrationError
from stint.migrations.op._guards import (
    _guard_security_member_removal,
)
from stint.migrations.op._helpers import (
    _clear_pending,
    _delete_tolerate_404,
    _delete_tracked,
    _existing_id_or_none,
    _refuse_tmp,
    _require_alias,
    _require_existing,
    _resume_named,
)
from stint.migrations.op._tasks import (
    _await_security_task,
)
from stint.state.file import (
    SecuritySchemeMapping,
)


# ── Issue security schemes ───────────────────────────────────────────
async def create_issue_security_scheme(
    *,
    alias: str,
    name: str,
    description: str = "",
    levels: Iterable[Mapping[str, Any]] | None = None,
) -> str:
    """Create an issue security scheme with inline levels.

    ``levels`` entries carry the declared shape:
    ``dict(alias=..., name=..., description=..., is_default=...)``.
    Member-bearing levels use ``op.add_issue_security_level_member`` after the
    scheme exists (the create endpoint accepts members inline, but resolving
    user emails to accountIds happens per-member, and the not-yet-scheme-id'd
    levels can't be tracked before the create returns anyway).

    Returns the new Jira scheme id. Idempotent: re-run returns the existing
    id; missing levels from the declaration are filled in (mirroring
    ``create_custom_field``'s option-fill behavior)."""
    ctx = get_context()
    _require_alias(alias, "create_issue_security_scheme")
    existing = _existing_id_or_none(ctx.state.security_schemes, alias)
    if existing is not None:
        mapping = ctx.state.security_schemes[alias]
        declared_entries = list(levels or [])
        declared = {entry["alias"]: entry for entry in declared_entries}
        # A create persists the scheme id before level ids are captured.
        # Re-read live levels first so a failed capture does not re-POST
        # levels Jira already has.
        await _capture_level_ids(
            ctx,
            alias,
            mapping,
            {e.get("alias", ""): e for e in declared_entries},
        )
        for entry_alias, entry in declared.items():
            if entry_alias not in mapping.level_ids:
                await _create_level_and_record(
                    ctx,
                    alias,
                    entry_alias,
                    name=str(entry.get("name", "")),
                    description=str(entry.get("description", "")),
                    is_default=bool(entry.get("is_default", False)),
                )
        return existing
    adopted = await _resume_named(ctx, "security_scheme", alias, name)
    if adopted is not None:
        mapping = SecuritySchemeMapping(id=adopted)
        ctx.state.security_schemes[alias] = mapping
        _clear_pending(ctx.state, "security_scheme", alias)
        ctx.persist()
        await _capture_level_ids(ctx, alias, mapping, {e.get("alias", ""): e for e in levels or []})
        declared = {entry["alias"]: entry for entry in levels or []}
        for entry_alias, entry in declared.items():
            if entry_alias not in mapping.level_ids:
                await _create_level_and_record(
                    ctx,
                    alias,
                    entry_alias,
                    name=str(entry.get("name", "")),
                    description=str(entry.get("description", "")),
                    is_default=bool(entry.get("is_default", False)),
                )
        return adopted
    body_levels: list[dict[str, Any]] = []
    for entry in levels or []:
        body_levels.append(
            {
                "name": entry.get("name", ""),
                "description": entry.get("description", ""),
                "isDefault": bool(entry.get("is_default", False)),
            }
        )
    scheme_id = await ctx.engine.dialect.create_issue_security_scheme(
        name=name,
        description=description,
        levels=body_levels or None,
    )
    mapping = SecuritySchemeMapping(id=scheme_id)
    ctx.state.security_schemes[alias] = mapping
    _clear_pending(ctx.state, "security_scheme", alias)
    ctx.persist()
    await _capture_level_ids(ctx, alias, mapping, {e.get("alias", ""): e for e in levels or []})
    return scheme_id


async def update_issue_security_scheme(
    *,
    alias: str,
    name: str | None = None,
    description: str | None = None,
) -> None:
    ctx = get_context()
    mapping = _require_existing("update_issue_security_scheme", alias, ctx.state.security_schemes)
    await ctx.engine.dialect.update_issue_security_scheme(
        mapping.id,
        name=name,
        description=description,
    )


async def add_issue_security_level(
    *,
    scheme_alias: str,
    level_alias: str,
    name: str,
    description: str = "",
    is_default: bool = False,
) -> None:
    """Add one level to an existing scheme. Persists the level id captured by
    a follow-up GET (the add-level endpoint returns 204 with no body)."""
    ctx = get_context()
    mapping = _require_existing("add_issue_security_level", scheme_alias, ctx.state.security_schemes)
    if level_alias in mapping.level_ids:
        return  # idempotent re-run
    declared = {level_alias: {"name": name, "description": description, "isDefault": is_default}}
    # The add can succeed and the follow-up capture can fail. Re-read first
    # so a resume records the live level instead of posting it again.
    await _capture_level_ids(ctx, scheme_alias, mapping, declared)
    if level_alias in mapping.level_ids:
        return
    await ctx.engine.dialect.add_issue_security_levels(
        mapping.id,
        levels=[{"name": name, "description": description, "isDefault": is_default}],
    )
    await _capture_level_ids(ctx, scheme_alias, mapping, declared)


async def add_issue_security_level_member(
    *,
    scheme_alias: str,
    level_alias: str,
    member_type: str,
    member_value: str,
) -> str:
    """Add a member to an existing level.

    ``member_value`` is a group name, or (for users) an email or raw
    accountId; emails resolve through the user-search API. Records the
    *resolved* parameter in state so re-runs stay idempotent even when the
    declared value is an email the reflection payload will only ever carry
    as an accountId.
    """
    ctx = get_context()
    mapping = _require_existing("add_issue_security_level_member", scheme_alias, ctx.state.security_schemes)
    members = mapping.member_values.setdefault(level_alias, [])
    level_id = mapping.level_ids.get(level_alias)
    if level_id is None:
        raise ConfigurationError(
            f"add_issue_security_level_member: scheme {scheme_alias!r} has no "
            f"tracked level {level_alias!r}. Known levels: {sorted(mapping.level_ids)}"
        )
    # Resolve *before* the recorded check: state stores resolved parameters,
    # so a re-run of a member declared as an email must compare its resolved
    # form — a raw email versus recorded accountIds never matches and would
    # re-send the add every upgrade.
    from stint.holders import HolderKind, is_holder_kind
    from stint.migrations.op._helpers import resolve_apply_role_id

    if is_holder_kind(member_type, HolderKind.PROJECT_ROLE) and member_value:
        parameter = await resolve_apply_role_id(ctx, member_value)
    else:
        parameter = await ctx.engine.dialect.resolve_security_level_member(
            member_type=member_type,
            member_value=member_value,
        )
    recorded_token = parameter or member_type
    recorded_now = member_value in members or parameter in members or recorded_token in members
    if recorded_now:
        if await _security_member_is_live(
            ctx.engine.dialect,
            scheme_id=mapping.id,
            level_id=level_id,
            member_type=member_type,
            parameter=parameter,
        ):
            return parameter
        stale = {token for token in (member_value, parameter, recorded_token) if token}
        mapping.member_values[level_alias] = [token for token in members if token not in stale]
        members = mapping.member_values[level_alias]
        ctx.persist()
    await ctx.engine.dialect.add_issue_security_level_member(
        scheme_id=mapping.id,
        level_id=level_id,
        member_type=member_type,
        member_id_or_name=parameter,
    )
    members.append(recorded_token)
    ctx.persist()
    return parameter


async def _security_member_is_live(
    dialect: CmpDialect,
    *,
    scheme_id: str,
    level_id: str,
    member_type: str,
    parameter: str,
) -> bool:
    from stint.schema.security import canonical_security_member_type

    want_type = holder_kind_key(canonical_security_member_type(member_type) or member_type)
    live = await dialect.get_issue_security_level_members(scheme_id, level_id)
    for member in live:
        live_type = holder_kind_key(canonical_security_member_type(member.type) or member.type)
        if live_type != want_type:
            continue
        if (member.parameter or "") == (parameter or ""):
            return True
        if not parameter:
            return True
    return False


async def update_issue_security_level(
    *,
    scheme_alias: str,
    level_alias: str,
    name: str | None = None,
    description: str | None = None,
) -> None:
    """Rename or redescribe a tracked level. The state key is the alias, so
    a rename does not move the level_ids entry."""
    ctx = get_context()
    mapping = _require_existing("update_issue_security_level", scheme_alias, ctx.state.security_schemes)
    level_id = mapping.level_ids.get(level_alias)
    if level_id is None:
        raise ConfigurationError(
            f"update_issue_security_level: scheme {scheme_alias!r} has no "
            f"tracked level {level_alias!r}. Known levels: {sorted(mapping.level_ids)}"
        )
    await ctx.engine.dialect.update_issue_security_level(
        mapping.id,
        level_id,
        name=name,
        description=description,
    )


async def remove_issue_security_level_member(
    *,
    scheme_alias: str,
    level_alias: str,
    member_type: str,
    member_value: str,
    member_id: str = "",
    allow_lockout: bool = False,
) -> None:
    """Remove one member from a level.

    ``member_value`` is the resolved holder parameter from reflection.
    ``member_id`` is Jira's member id; a missing or synthetic id is
    re-resolved against the live level. Lockout guard: refuses when the
    authenticated account would lose visibility of this level, unless
    ``allow_lockout`` is passed. A 404 is a no-op.
    """
    ctx = get_context()
    mapping = _require_existing("remove_issue_security_level_member", scheme_alias, ctx.state.security_schemes)
    level_id = mapping.level_ids.get(level_alias)
    if level_id is None:
        raise ConfigurationError(
            f"remove_issue_security_level_member: scheme {scheme_alias!r} has no "
            f"tracked level {level_alias!r}. Known levels: {sorted(mapping.level_ids)}"
        )
    if not member_id or member_id.startswith("idx-"):
        member_id = await _resolve_security_member_id(
            ctx.engine.dialect,
            scheme_id=mapping.id,
            level_id=level_id,
            member_type=member_type,
            member_value=member_value,
        )
    if not member_id:
        _drop_security_member_value(mapping, level_alias, member_type, member_value)
        ctx.persist()
        return
    if not allow_lockout:
        await _guard_security_member_removal(
            ctx,
            mapping,
            level_id=level_id,
            member_type=member_type,
            member_value=member_value,
        )
    await _delete_tolerate_404(
        ctx.engine.dialect.remove_issue_security_level_member(
            scheme_id=mapping.id,
            level_id=level_id,
            member_id=member_id,
        )
    )
    _drop_security_member_value(mapping, level_alias, member_type, member_value)
    ctx.persist()


async def remove_issue_security_level(
    *,
    scheme_alias: str,
    level_alias: str,
    level_id: str = "",
    level_name: str = "",
    replace_with: str = "",
    project_keys: tuple[str, ...] | list[str] = (),
) -> None:
    """Delete a level.

    ``replace_with`` is a remaining level's designation (alias or name).
    When set, issues on the deleted level move there (Jira's
    ``replaceWith``). When unset, the op searches for issues using the
    level and refuses if any exist — a delete with no move target either
    fails in Jira or clears the level, and both are the wrong default for
    a scheme that exists to hide issues.

    Idempotent: a level already absent from Jira is dropped from state.
    If the level is still the scheme default, the default moves to
    ``replace_with`` when one was given, otherwise it is cleared, so the
    delete is not rejected for pointing at a level that is about to go.
    """
    ctx = get_context()
    mapping = _require_existing("remove_issue_security_level", scheme_alias, ctx.state.security_schemes)
    resolved_id = level_id or mapping.level_ids.get(level_alias, "")
    if not resolved_id:
        return
    name = level_name or level_alias
    replace_id = ""
    if replace_with:
        replace_id = mapping.level_ids.get(replace_with, "")
        if not replace_id:
            live_levels = await ctx.engine.dialect.get_issue_security_levels(mapping.id)
            match = next((lv for lv in live_levels if lv.name == replace_with or lv.id == replace_with), None)
            if match is None:
                raise ConfigurationError(
                    f"remove_issue_security_level: scheme {scheme_alias!r} has no level "
                    f"{replace_with!r} to move issues to. Known levels: {sorted(mapping.level_ids)}"
                )
            replace_id = match.id
        if replace_id == resolved_id:
            raise ConfigurationError(f"remove_issue_security_level: level {name!r} cannot replace itself")
    if mapping.default_level_id == resolved_id:
        await ctx.engine.dialect.set_default_issue_security_levels({mapping.id: replace_id or None})
        mapping.default_level_id = replace_id or None
        ctx.persist()
    if not replace_id:
        try:
            in_use = await ctx.engine.dialect.security_level_has_issues(
                level_name=name,
                project_keys=tuple(project_keys),
            )
        except StintError as exc:
            raise MigrationError(
                f"remove_issue_security_level: refused to delete level {name!r} "
                f"because a search for issues using it failed ({exc}). Declare "
                f"level_replacements so the delete can move them, or retry."
            ) from exc
        if in_use:
            raise MigrationError(
                f"remove_issue_security_level: level {name!r} is still on one or more "
                f"issues and no replacement was declared. Set "
                f"SecurityScheme.level_replacements[{name!r}] to a remaining level "
                f"so those issues move, then re-run with --allow-delete."
            )
    task = await ctx.engine.dialect.delete_issue_security_level(
        mapping.id,
        resolved_id,
        replace_with=replace_id or None,
    )
    await _await_security_task(ctx.engine.dialect, task)
    _drop_security_level(mapping, level_alias, resolved_id)
    ctx.persist()


def _drop_security_member_value(mapping: Any, level_alias: str, member_type: str, member_value: str) -> None:
    values = mapping.member_values.get(level_alias)
    if not values:
        return
    drop = {member_value, member_type}
    if member_value:
        drop.add(member_value)
    mapping.member_values[level_alias] = [value for value in values if value not in drop]


def _drop_security_level(mapping: Any, level_alias: str, level_id: str) -> None:
    aliases = [alias for alias, stored in mapping.level_ids.items() if stored == level_id or alias == level_alias]
    if level_alias not in aliases:
        aliases.append(level_alias)
    for alias in aliases:
        mapping.level_ids.pop(alias, None)
        mapping.member_values.pop(alias, None)
    if mapping.default_level_id == level_id:
        mapping.default_level_id = None


async def _resolve_security_member_id(
    dialect: CmpDialect,
    *,
    scheme_id: str,
    level_id: str,
    member_type: str,
    member_value: str,
) -> str:
    members = await dialect.get_issue_security_level_members(scheme_id, level_id)
    want = holder_kind_key(member_type)
    for member in members:
        if holder_kind_key(member.type) != want:
            continue
        if (member.parameter or "") != (member_value or ""):
            continue
        if member.id and not str(member.id).startswith("idx-"):
            return str(member.id)
    return ""


async def set_default_issue_security_level(*, scheme_alias: str, level_alias: str) -> None:
    ctx = get_context()
    mapping = _require_existing("set_default_issue_security_level", scheme_alias, ctx.state.security_schemes)
    level_id = mapping.level_ids.get(level_alias)
    if level_id is None:
        raise ConfigurationError(
            f"set_default_issue_security_level: scheme {scheme_alias!r} has no "
            f"tracked level {level_alias!r}. Known levels: {sorted(mapping.level_ids)}"
        )
    await ctx.engine.dialect.set_default_issue_security_levels({mapping.id: level_id})
    mapping.default_level_id = level_id
    ctx.persist()


async def clear_default_issue_security_level(*, scheme_alias: str) -> None:
    """Reset a scheme's default level to none.

    New issues then carry no issue-security level. This is the only way to
    make a scheme's issues visible when its current default level has no
    members: such issues 404 on GET/PUT and never appear in JQL, even for
    the token that created them."""
    ctx = get_context()
    mapping = _require_existing("clear_default_issue_security_level", scheme_alias, ctx.state.security_schemes)
    await ctx.engine.dialect.set_default_issue_security_levels({mapping.id: None})
    mapping.default_level_id = None
    ctx.persist()


async def set_project_issue_security_scheme(*, project_alias: str, scheme_alias: str) -> None:
    """Associate a scheme with a project.

    Jira runs the association (and any issue remapping) asynchronously: the
    PUT answers 303 with a task bean. Poll the task to completion with a
    bounded wait so a failed association fails the migration instead of
    succeeding on the wire (and leaving the op untracked-without-binding)."""
    ctx = get_context()
    project = _require_existing("set_project_issue_security_scheme", project_alias, ctx.state.projects)
    _refuse_tmp(
        project,
        project_alias,
        "set_project_issue_security_scheme",
        ctx.state.jira_url,
    )
    scheme = _require_existing(
        "set_project_issue_security_scheme",
        scheme_alias,
        ctx.state.security_schemes,
    )
    task = await ctx.engine.dialect.associate_security_scheme_to_project(
        project_id=project.id,
        scheme_id=scheme.id,
    )
    await _await_security_task(ctx.engine.dialect, task)


async def delete_issue_security_scheme(*, alias: str) -> None:
    """Delete the scheme by id. Idempotent: no-op when absent from state.

    Jira refuses to delete a scheme still associated with a project — the
    emitted delete order handles that (DeleteProject → scheme deletes), and
    a hand-written migration must unbind first (its 400 error surfaces here).
    """
    ctx = get_context()
    await _delete_tracked(
        ctx.state.security_schemes,
        alias,
        ctx.persist,
        lambda mapping: ctx.engine.dialect.delete_issue_security_scheme(mapping.id),
    )


async def _capture_level_ids(
    ctx: Any,
    scheme_alias: str,
    mapping: SecuritySchemeMapping,
    declared: Mapping[str, Mapping[str, Any]],
) -> None:
    """Fill ``level_ids``/``default_level_id`` from the live scheme.

    Jira's create/add-level responses carry no level ids, so one GET after
    the write captures them. Levels are matched to declarations by level
    name (unique within a scheme).
    """
    if not declared:
        return
    levels = await ctx.engine.dialect.get_issue_security_levels(mapping.id)
    by_name: dict[str, tuple[str, bool]] = {}
    for lv in levels:
        by_name[lv.name] = (lv.id, lv.is_default)
        if lv.is_default:
            mapping.default_level_id = lv.id
    for level_alias, entry in declared.items():
        lv = by_name.get(str(entry.get("name", "")))
        if lv is not None:
            mapping.level_ids[level_alias] = lv[0]
            if lv[1]:
                mapping.default_level_id = lv[0]
    ctx.persist()


async def _create_level_and_record(
    ctx: Any,
    scheme_alias: str,
    level_alias: str,
    *,
    name: str,
    description: str,
    is_default: bool,
) -> None:
    mapping = ctx.state.security_schemes[scheme_alias]
    declared = {level_alias: {"name": name, "description": description, "isDefault": is_default}}
    if level_alias not in mapping.level_ids:
        await _capture_level_ids(ctx, scheme_alias, mapping, declared)
    if level_alias not in mapping.level_ids:
        await ctx.engine.dialect.add_issue_security_levels(
            mapping.id,
            levels=[{"name": name, "description": description, "isDefault": is_default}],
        )
        await _capture_level_ids(ctx, scheme_alias, mapping, declared)


__all__ = [
    "_capture_level_ids",
    "_create_level_and_record",
    "_drop_security_level",
    "_drop_security_member_value",
    "_resolve_security_member_id",
    "_security_member_is_live",
    "add_issue_security_level",
    "add_issue_security_level_member",
    "clear_default_issue_security_level",
    "create_issue_security_scheme",
    "delete_issue_security_scheme",
    "remove_issue_security_level",
    "remove_issue_security_level_member",
    "set_default_issue_security_level",
    "set_project_issue_security_scheme",
    "update_issue_security_level",
    "update_issue_security_scheme",
]
