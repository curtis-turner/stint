"""Project component and version operations."""

from __future__ import annotations

from typing import Any

from stint.exceptions import ConfigurationError
from stint.migrations.context import get_context
from stint.migrations.exceptions import MigrationError
from stint.migrations.op._helpers import (
    _clear_pending,
    _delete_tracked,
    _existing_id_or_none,
    _pending_marker,
    _require_alias,
    _require_existing,
    _write_pending,
)
from stint.state.file import ProjectOwnedMapping


def _project_mapping(ctx: Any, project_alias: str, op_name: str) -> Any:
    return _require_existing(op_name, project_alias, ctx.state.projects)


async def _resolve_lead(ctx: Any, lead: str) -> str:
    if not lead:
        return ""
    if "@" not in lead:
        return lead
    return await ctx.engine.dialect.resolve_user(lead)


async def _live_component_id(ctx: Any, project_key: str, name: str) -> str | None:
    found = await ctx.engine.dialect.find_project_component_id(project_key, name)
    return str(found) if found else None


async def _live_version_id(ctx: Any, project_key: str, name: str) -> str | None:
    found = await ctx.engine.dialect.find_project_version_id(project_key, name)
    return str(found) if found else None


async def _live_component_has_id(ctx: Any, project_key: str, component_id: str) -> bool:
    return bool(await ctx.engine.dialect.project_has_component_id(project_key, component_id))


async def _live_version_has_id(ctx: Any, project_key: str, version_id: str) -> bool:
    return bool(await ctx.engine.dialect.project_has_version_id(project_key, version_id))


async def create_component(
    *,
    alias: str,
    name: str,
    project_alias: str,
    description: str = "",
    lead: str = "",
    assignee_type: str = "PROJECT_DEFAULT",
) -> str:
    """Create a project component. Idempotent on the alias mapping.

    A live same-named component on the project is adopted only when a
    pending marker from a prior create attempt is already in state.
    """
    ctx = get_context()
    _require_alias(alias, "create_component")
    existing = _existing_id_or_none(ctx.state.components, alias)
    if existing is not None:
        return existing
    project = _project_mapping(ctx, project_alias, "create_component")
    project_key = project.key or project_alias
    if _pending_marker(ctx.state, "component", alias) is not None:
        adopted = await _live_component_id(ctx, project_key, name)
        if adopted is not None:
            ctx.state.components[alias] = ProjectOwnedMapping(id=adopted, project=project_key)
            _clear_pending(ctx.state, "component", alias)
            ctx.persist()
            return adopted
    else:
        _write_pending(ctx.state, ctx.persist, "component", alias, name)
    lead_account_id = await _resolve_lead(ctx, lead)
    component_id = await ctx.engine.dialect.create_component(
        project_key=project_key,
        name=name,
        description=description,
        lead_account_id=lead_account_id,
        assignee_type=assignee_type,
    )
    ctx.state.components[alias] = ProjectOwnedMapping(id=component_id, project=project_key)
    _clear_pending(ctx.state, "component", alias)
    ctx.persist()
    return component_id


async def adopt_component(*, alias: str, name: str, project_alias: str, component_id: str) -> str:
    """Record an existing component's id. Does not create."""
    ctx = get_context()
    _require_alias(alias, "adopt_component")
    existing = ctx.state.components.get(alias)
    if existing is not None:
        if existing.id != component_id:
            raise ConfigurationError(
                f"adopt_component: alias {alias!r} is already mapped to {existing.id!r}, not {component_id!r}"
            )
        return existing.id
    project = _project_mapping(ctx, project_alias, "adopt_component")
    ctx.state.components[alias] = ProjectOwnedMapping(id=component_id, project=project.key or project_alias)
    ctx.persist()
    return component_id


async def update_component(
    *,
    alias: str,
    name: str | None = None,
    description: str | None = None,
    lead: str | None = None,
    assignee_type: str | None = None,
) -> None:
    """Rename or redescribe a tracked component."""
    ctx = get_context()
    mapping = _require_existing("update_component", alias, ctx.state.components)
    lead_account_id = None if lead is None else await _resolve_lead(ctx, lead)
    await ctx.engine.dialect.update_component(
        mapping.id,
        name=name,
        description=description,
        lead_account_id=lead_account_id,
        assignee_type=assignee_type,
    )


async def delete_component(*, alias: str, migrate_to: str = "") -> None:
    """Delete a tracked component. Idempotent: no-op when absent from state.

    ``migrate_to`` is a remaining component's alias, name, or id on the
    same project. When unset, apply refuses the delete if issues still
    use the component.
    """
    ctx = get_context()
    mapping = ctx.state.components.get(alias)
    if mapping is None:
        return
    move_id = ""
    if migrate_to:
        move_id = await _resolve_component_migrate_to(ctx, mapping, migrate_to)
        if move_id == mapping.id:
            raise ConfigurationError(f"delete_component: component {alias!r} cannot migrate onto itself")
    else:
        count = await ctx.engine.dialect.component_issue_count(mapping.id)
        if count:
            raise MigrationError(
                f"delete_component: component {alias!r} still has {count} issue(s) and no replacement "
                f"was declared. Set ComponentReplacement(dropped={alias!r}, migrate_to=...) to a remaining "
                f"component so those issues move, then re-run with --allow-delete."
            )
    await _delete_tracked(
        ctx.state.components,
        alias,
        ctx.persist,
        lambda stored: ctx.engine.dialect.delete_component(stored.id, move_issues_to=move_id or None),
    )


async def _resolve_component_migrate_to(ctx: Any, mapping: Any, migrate_to: str) -> str:
    mapped = ctx.state.components.get(migrate_to)
    if mapped is not None:
        if mapped.project and mapping.project and mapped.project != mapping.project:
            raise ConfigurationError(
                f"delete_component: migrate_to {migrate_to!r} belongs to project {mapped.project!r}, "
                f"not {mapping.project!r}"
            )
        return mapped.id
    for stored in ctx.state.components.values():
        if stored.id == migrate_to:
            return stored.id
    found = await _live_component_id(ctx, mapping.project, migrate_to)
    if found:
        return found
    if await _live_component_has_id(ctx, mapping.project, migrate_to):
        return migrate_to
    raise ConfigurationError(
        f"delete_component: migrate_to {migrate_to!r} is not a tracked component alias, "
        "a live component name, or a live component id."
    )


async def create_version(
    *,
    alias: str,
    name: str,
    project_alias: str,
    description: str = "",
    start_date: str = "",
    release_date: str = "",
    released: bool = False,
    archived: bool = False,
) -> str:
    """Create a project version. Idempotent on the alias mapping."""
    ctx = get_context()
    _require_alias(alias, "create_version")
    existing = _existing_id_or_none(ctx.state.versions, alias)
    if existing is not None:
        return existing
    project = _project_mapping(ctx, project_alias, "create_version")
    project_key = project.key or project_alias
    if _pending_marker(ctx.state, "version", alias) is not None:
        adopted = await _live_version_id(ctx, project_key, name)
        if adopted is not None:
            ctx.state.versions[alias] = ProjectOwnedMapping(id=adopted, project=project_key)
            _clear_pending(ctx.state, "version", alias)
            ctx.persist()
            return adopted
    else:
        _write_pending(ctx.state, ctx.persist, "version", alias, name)
    version_id = await ctx.engine.dialect.create_version(
        project_key=project_key,
        name=name,
        description=description,
        start_date=start_date,
        release_date=release_date,
        released=released,
        archived=archived,
    )
    ctx.state.versions[alias] = ProjectOwnedMapping(id=version_id, project=project_key)
    _clear_pending(ctx.state, "version", alias)
    ctx.persist()
    return version_id


async def adopt_version(*, alias: str, name: str, project_alias: str, version_id: str) -> str:
    """Record an existing version's id. Does not create."""
    ctx = get_context()
    _require_alias(alias, "adopt_version")
    existing = ctx.state.versions.get(alias)
    if existing is not None:
        if existing.id != version_id:
            raise ConfigurationError(
                f"adopt_version: alias {alias!r} is already mapped to {existing.id!r}, not {version_id!r}"
            )
        return existing.id
    project = _project_mapping(ctx, project_alias, "adopt_version")
    ctx.state.versions[alias] = ProjectOwnedMapping(id=version_id, project=project.key or project_alias)
    ctx.persist()
    return version_id


async def update_version(
    *,
    alias: str,
    name: str | None = None,
    description: str | None = None,
    start_date: str | None = None,
    release_date: str | None = None,
    released: bool | None = None,
    archived: bool | None = None,
) -> None:
    """Rename, redescribe, or re-date a tracked version."""
    ctx = get_context()
    mapping = _require_existing("update_version", alias, ctx.state.versions)
    await ctx.engine.dialect.update_version(
        mapping.id,
        name=name,
        description=description,
        start_date=start_date,
        release_date=release_date,
        released=released,
        archived=archived,
    )


async def release_version(*, alias: str, release_date: str = "") -> None:
    """Mark a tracked version released. Optionally set ``release_date``."""
    ctx = get_context()
    mapping = _require_existing("release_version", alias, ctx.state.versions)
    await ctx.engine.dialect.update_version(
        mapping.id,
        released=True,
        release_date=release_date or None,
    )


async def delete_version(*, alias: str, migrate_to: str = "") -> None:
    """Delete a tracked version. Idempotent: no-op when absent from state.

    ``migrate_to`` is a remaining version's alias, name, or id on the same
    project. When unset, apply refuses the delete if issues still use the
    version as a fix or affects version.
    """
    ctx = get_context()
    mapping = ctx.state.versions.get(alias)
    if mapping is None:
        return
    move_id = ""
    if migrate_to:
        move_id = await _resolve_version_migrate_to(ctx, mapping, migrate_to)
        if move_id == mapping.id:
            raise ConfigurationError(f"delete_version: version {alias!r} cannot migrate onto itself")
    else:
        count = await ctx.engine.dialect.version_issue_count(mapping.id)
        if count:
            raise MigrationError(
                f"delete_version: version {alias!r} still has {count} issue(s) and no replacement "
                f"was declared. Set VersionReplacement(dropped={alias!r}, migrate_to=...) to a remaining "
                f"version so those issues move, then re-run with --allow-delete."
            )
    await _delete_tracked(
        ctx.state.versions,
        alias,
        ctx.persist,
        lambda stored: ctx.engine.dialect.delete_version(stored.id, move_issues_to=move_id or None),
    )


async def _resolve_version_migrate_to(ctx: Any, mapping: Any, migrate_to: str) -> str:
    mapped = ctx.state.versions.get(migrate_to)
    if mapped is not None:
        if mapped.project and mapping.project and mapped.project != mapping.project:
            raise ConfigurationError(
                f"delete_version: migrate_to {migrate_to!r} belongs to project {mapped.project!r}, "
                f"not {mapping.project!r}"
            )
        return mapped.id
    for stored in ctx.state.versions.values():
        if stored.id == migrate_to:
            return stored.id
    found = await _live_version_id(ctx, mapping.project, migrate_to)
    if found:
        return found
    if await _live_version_has_id(ctx, mapping.project, migrate_to):
        return migrate_to
    raise ConfigurationError(
        f"delete_version: migrate_to {migrate_to!r} is not a tracked version alias, "
        "a live version name, or a live version id."
    )
