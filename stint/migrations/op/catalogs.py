"""Priority and resolution catalog operations."""

from __future__ import annotations

from stint.migrations.context import get_context
from stint.migrations.op._helpers import (
    _clear_pending,
    _existing_id_or_none,
    _require_alias,
    _require_existing,
    _resume_named,
)
from stint.state.file import SimpleMapping


async def create_priority(
    *,
    alias: str,
    name: str,
    description: str = "",
    status_color: str = "",
) -> str:
    """Create a tenant priority.

    Idempotent. If the alias is already in state, return that id. A live
    same-named priority is adopted only when a pending marker was already
    present. Seeded names such as High are recorded with ``adopt_priority``.
    """
    ctx = get_context()
    _require_alias(alias, "create_priority")
    existing = _existing_id_or_none(ctx.state.priorities, alias)
    if existing is not None:
        return existing
    adopted = await _resume_named(ctx, "priority", alias, name)
    if adopted is not None:
        ctx.state.priorities[alias] = SimpleMapping(id=adopted)
        _clear_pending(ctx.state, "priority", alias)
        ctx.persist()
        return adopted
    priority_id = await ctx.engine.dialect.create_priority(
        name=name, description=description, status_color=status_color
    )
    ctx.state.priorities[alias] = SimpleMapping(id=priority_id)
    _clear_pending(ctx.state, "priority", alias)
    ctx.persist()
    return priority_id


async def adopt_priority(*, alias: str, name: str, priority_id: str) -> str:
    """Record an existing priority's id. Does not create."""
    ctx = get_context()
    _require_alias(alias, "adopt_priority")
    existing = ctx.state.priorities.get(alias)
    if existing is not None:
        if existing.id != priority_id:
            from stint.exceptions import ConfigurationError

            raise ConfigurationError(
                f"adopt_priority: alias {alias!r} is already mapped to {existing.id!r}, not {priority_id!r}"
            )
        return existing.id
    ctx.state.priorities[alias] = SimpleMapping(id=priority_id)
    ctx.persist()
    return priority_id


async def update_priority(
    *,
    alias: str,
    name: str | None = None,
    description: str | None = None,
    status_color: str | None = None,
) -> None:
    """Rename, redescribe, or recolor a tracked priority."""
    ctx = get_context()
    mapping = _require_existing("update_priority", alias, ctx.state.priorities)
    if name is None and description is None and status_color is None:
        return
    await ctx.engine.dialect.update_priority(mapping.id, name=name, description=description, status_color=status_color)


async def create_resolution(*, alias: str, name: str, description: str = "") -> str:
    """Create a tenant resolution.

    Idempotent. If the alias is already in state, return that id. A live
    same-named resolution is adopted only when a pending marker was already
    present. Seeded names such as Fixed are recorded with ``adopt_resolution``.
    """
    ctx = get_context()
    _require_alias(alias, "create_resolution")
    existing = _existing_id_or_none(ctx.state.resolutions, alias)
    if existing is not None:
        return existing
    adopted = await _resume_named(ctx, "resolution", alias, name)
    if adopted is not None:
        ctx.state.resolutions[alias] = SimpleMapping(id=adopted)
        _clear_pending(ctx.state, "resolution", alias)
        ctx.persist()
        return adopted
    resolution_id = await ctx.engine.dialect.create_resolution(name=name, description=description)
    ctx.state.resolutions[alias] = SimpleMapping(id=resolution_id)
    _clear_pending(ctx.state, "resolution", alias)
    ctx.persist()
    return resolution_id


async def adopt_resolution(*, alias: str, name: str, resolution_id: str) -> str:
    """Record an existing resolution's id. Does not create."""
    ctx = get_context()
    _require_alias(alias, "adopt_resolution")
    existing = ctx.state.resolutions.get(alias)
    if existing is not None:
        if existing.id != resolution_id:
            from stint.exceptions import ConfigurationError

            raise ConfigurationError(
                f"adopt_resolution: alias {alias!r} is already mapped to {existing.id!r}, not {resolution_id!r}"
            )
        return existing.id
    ctx.state.resolutions[alias] = SimpleMapping(id=resolution_id)
    ctx.persist()
    return resolution_id


async def update_resolution(
    *,
    alias: str,
    name: str | None = None,
    description: str | None = None,
) -> None:
    """Rename or redescribe a tracked resolution. Cloud requires ``name``,
    so an omitted name is read back and sent unchanged."""
    ctx = get_context()
    mapping = _require_existing("update_resolution", alias, ctx.state.resolutions)
    if name is None and description is None:
        return
    if name is None:
        live_name, _live_description = await ctx.engine.dialect.get_resolution(mapping.id)
        name = live_name
    await ctx.engine.dialect.update_resolution(mapping.id, name=name, description=description)


__all__ = [
    "adopt_priority",
    "adopt_resolution",
    "create_priority",
    "create_resolution",
    "update_priority",
    "update_resolution",
]
