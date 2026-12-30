"""Screen, screen-scheme, and issue-type screen-scheme operations."""

from __future__ import annotations

from collections.abc import Mapping

from stint.exceptions import ConfigurationError, NotFoundError
from stint.fields import jira_system_field_wire_id
from stint.migrations.context import get_context
from stint.migrations.op._helpers import (
    _clear_pending,
    _delete_tolerate_404,
    _delete_tracked,
    _existing_id_or_none,
    _require_alias,
    _require_existing,
    _resolve_scheme_mappings,
    _resume_named,
)
from stint.schema.screen import IMPLICIT_SCREEN_TAB
from stint.state.file import (
    ScreenMapping,
    SimpleMapping,
)

# Jira Cloud names the tab that ships on a newly created screen ``Field Tab``
# or ``General``, depending on the tenant's screen UI.
_DEFAULT_SCREEN_TABS = frozenset({"Field Tab", "General"})


# ── Screens ──────────────────────────────────────────────────────────
async def create_screen(*, alias: str, name: str, description: str = "") -> str:
    """Create a bare screen. Tabs are added with `add_screen_tab`.
    Idempotent: returns existing id when alias is already in state."""
    ctx = get_context()
    _require_alias(alias, "create_screen")
    existing = _existing_id_or_none(ctx.state.screens, alias)
    if existing is not None:
        return existing
    adopted = await _resume_named(ctx, "screen", alias, name)
    if adopted is not None:
        tab_ids: dict[str, str] = {}
        reader = getattr(ctx.engine.dialect, "screen_tab_ids", None)
        if reader is not None:
            tab_ids = dict(await reader(adopted))
        ctx.state.screens[alias] = ScreenMapping(id=adopted, tab_ids=tab_ids)
        _clear_pending(ctx.state, "screen", alias)
        ctx.persist()
        return adopted
    screen_id = await ctx.engine.dialect.create_screen(name=name, description=description)
    tab_ids: dict[str, str] = {}
    reader = getattr(ctx.engine.dialect, "screen_tab_ids", None)
    if reader is not None:
        tab_ids = dict(await reader(screen_id))
    ctx.state.screens[alias] = ScreenMapping(id=screen_id, tab_ids=tab_ids)
    _clear_pending(ctx.state, "screen", alias)
    ctx.persist()
    return screen_id


async def delete_screen(*, alias: str) -> None:
    """Idempotent: no-op when alias is absent from state."""
    ctx = get_context()
    await _delete_tracked(
        ctx.state.screens,
        alias,
        ctx.persist,
        lambda mapping: ctx.engine.dialect.delete_screen(mapping.id),
    )


async def update_screen(
    *,
    alias: str,
    name: str | None = None,
    description: str | None = None,
) -> None:
    ctx = get_context()
    mapping = _require_existing("update_screen", alias, ctx.state.screens)
    await ctx.engine.dialect.update_screen(
        mapping.id,
        name=name,
        description=description,
    )


async def _refresh_screen_tabs(screen: ScreenMapping) -> None:
    reader = getattr(get_context().engine.dialect, "screen_tab_ids", None)
    if reader is None:
        return
    live = dict(await reader(screen.id))
    if live:
        screen.tab_ids = live


def _field_id_for_screen(field_alias: str) -> str:
    ctx = get_context()
    if field_alias in ctx.state.custom_fields:
        return ctx.state.custom_fields[field_alias].id
    if field_alias.startswith("customfield_"):
        return field_alias
    return jira_system_field_wire_id(field_alias)


def _resolve_tab_id(op_name: str, screen_alias: str, screen: ScreenMapping, tab_name: str) -> str:
    tab_id = screen.tab_ids.get(tab_name)
    if tab_id is None and tab_name == IMPLICIT_SCREEN_TAB and screen.tab_ids:
        # Stamped screens keep Jira's tab name. The implicit ``fields=``
        # form still names that tab ``Fields``, so fall back to the first
        # recorded tab rather than refusing the write.
        tab_id = next(iter(screen.tab_ids.values()))
    if tab_id is None:
        raise ConfigurationError(
            f"{op_name}: screen {screen_alias!r} has no tab named {tab_name!r}. Known tabs: {list(screen.tab_ids)}"
        )
    return tab_id


async def add_screen_tab(*, screen_alias: str, tab_name: str) -> str:
    """Add a tab to an existing screen and record its tab id.

    Idempotent: returns existing tab id if tab_name is already known.
    A newly created Jira screen already has one default tab named
    ``Field Tab`` or ``General``; the first declared tab reuses that tab
    by renaming it instead of leaving an undeclared extra tab behind. A
    later named tab is posted. Renaming any sole tab would turn
    ``Details`` into ``Dates`` and then fail when a field is added to
    ``Details``.
    """
    ctx = get_context()
    screen = _require_existing("add_screen_tab", screen_alias, ctx.state.screens)
    if tab_name in screen.tab_ids:
        return screen.tab_ids[tab_name]
    await _refresh_screen_tabs(screen)
    if tab_name in screen.tab_ids:
        ctx.persist()
        return screen.tab_ids[tab_name]
    if len(screen.tab_ids) == 1:
        old_name, tab_id = next(iter(screen.tab_ids.items()))
        rename = getattr(ctx.engine.dialect, "rename_screen_tab", None)
        if old_name in _DEFAULT_SCREEN_TABS and rename is not None:
            await rename(screen.id, tab_id, name=tab_name)
            del screen.tab_ids[old_name]
            screen.tab_ids[tab_name] = tab_id
            ctx.persist()
            return tab_id
    tab_id = await ctx.engine.dialect.add_screen_tab(screen.id, name=tab_name)
    screen.tab_ids[tab_name] = tab_id
    ctx.persist()
    return tab_id


async def remove_screen_tab(*, screen_alias: str, tab_name: str) -> None:
    """Delete a named tab. Idempotent when the tab is already gone."""
    ctx = get_context()
    screen = _require_existing("remove_screen_tab", screen_alias, ctx.state.screens)
    tab_id = screen.tab_ids.get(tab_name)
    if tab_id is None:
        await _refresh_screen_tabs(screen)
        tab_id = screen.tab_ids.get(tab_name)
    if tab_id is None:
        return
    await _delete_tolerate_404(ctx.engine.dialect.delete_screen_tab(screen.id, tab_id))
    screen.tab_ids.pop(tab_name, None)
    ctx.persist()


async def add_screen_tab_field(
    *,
    screen_alias: str,
    tab_name: str,
    field_alias: str,
) -> None:
    """Add a custom field (by alias) to a screen tab (by name)."""
    ctx = get_context()
    screen = _require_existing("add_screen_tab_field", screen_alias, ctx.state.screens)
    if tab_name not in screen.tab_ids:
        await _refresh_screen_tabs(screen)
    tab_id = _resolve_tab_id("add_screen_tab_field", screen_alias, screen, tab_name)
    # Custom fields resolve through state by alias; system fields ("Summary",
    # "Fix Versions", ...) are not in state and go on the wire as Jira's ids
    # ("summary", "fixVersions").
    field_id = _field_id_for_screen(field_alias)
    await ctx.engine.dialect.add_screen_tab_field(
        screen.id,
        tab_id,
        field_id=field_id,
    )


async def remove_screen_tab_field(
    *,
    screen_alias: str,
    tab_name: str,
    field_alias: str,
) -> None:
    """Remove a field from a screen tab. Idempotent when the field is already gone."""
    ctx = get_context()
    screen = _require_existing("remove_screen_tab_field", screen_alias, ctx.state.screens)
    if tab_name not in screen.tab_ids:
        await _refresh_screen_tabs(screen)
    tab_id = _resolve_tab_id("remove_screen_tab_field", screen_alias, screen, tab_name)
    field_id = _field_id_for_screen(field_alias)
    try:
        await ctx.engine.dialect.remove_screen_tab_field(
            screen.id,
            tab_id,
            field_id=field_id,
        )
    except NotFoundError:
        return


# ── Screen schemes ───────────────────────────────────────────────────
async def create_screen_scheme(
    *,
    alias: str,
    name: str,
    screens: Mapping[str, str],
    description: str = "",
) -> str:
    """`screens` maps Jira screen op ("default", "create", "edit", "view") to
    a screen alias. Must include "default"."""
    ctx = get_context()
    _require_alias(alias, "create_screen_scheme")
    existing = _existing_id_or_none(ctx.state.screen_schemes, alias)
    if existing is not None:
        return existing
    if "default" not in screens:
        raise ConfigurationError("create_screen_scheme: `screens` must include a 'default' entry")
    resolved: dict[str, str] = {}
    for screen_op, screen_alias in screens.items():
        screen = _require_existing(
            "create_screen_scheme",
            screen_alias,
            ctx.state.screens,
        )
        resolved[screen_op] = screen.id
    adopted = await _resume_named(ctx, "screen_scheme", alias, name)
    if adopted is not None:
        ctx.state.screen_schemes[alias] = SimpleMapping(id=adopted)
        _clear_pending(ctx.state, "screen_scheme", alias)
        ctx.persist()
        return adopted
    scheme_id = await ctx.engine.dialect.create_screen_scheme(
        name=name,
        description=description,
        screens=resolved,
    )
    ctx.state.screen_schemes[alias] = SimpleMapping(id=scheme_id)
    _clear_pending(ctx.state, "screen_scheme", alias)
    ctx.persist()
    return scheme_id


async def delete_screen_scheme(*, alias: str) -> None:
    """Idempotent: no-op when alias is absent from state."""
    ctx = get_context()
    await _delete_tracked(
        ctx.state.screen_schemes,
        alias,
        ctx.persist,
        lambda mapping: ctx.engine.dialect.delete_screen_scheme(mapping.id),
    )


async def update_screen_scheme(
    *,
    alias: str,
    name: str | None = None,
    description: str | None = None,
    screens: Mapping[str, str] | None = None,
) -> None:
    """Update name/description and/or rebind screen op→screen alias mappings."""
    ctx = get_context()
    mapping = _require_existing("update_screen_scheme", alias, ctx.state.screen_schemes)
    resolved: dict[str, str] | None = None
    if screens is not None:
        if "default" not in screens:
            raise ConfigurationError("update_screen_scheme: `screens` must include a 'default' entry")
        resolved = {}
        for screen_op, screen_alias in screens.items():
            screen = _require_existing(
                "update_screen_scheme",
                screen_alias,
                ctx.state.screens,
            )
            resolved[screen_op] = screen.id
    await ctx.engine.dialect.update_screen_scheme(
        mapping.id,
        name=name,
        description=description,
        screens=resolved,
    )


# ── Issue-type screen schemes ────────────────────────────────────────
async def create_issuetype_screen_scheme(
    *,
    alias: str,
    name: str,
    mappings: Mapping[str, str],
    description: str = "",
) -> str:
    """`mappings` maps issuetype alias → screen-scheme alias. Use "default"
    (literal) as the issuetype key for the fallback mapping; that is required.
    """
    ctx = get_context()
    _require_alias(alias, "create_issuetype_screen_scheme")
    existing = _existing_id_or_none(ctx.state.issuetype_screen_schemes, alias)
    if existing is not None:
        return existing
    if "default" not in mappings:
        raise ConfigurationError("create_issuetype_screen_scheme: `mappings` must include 'default' issuetype")
    resolved = _resolve_scheme_mappings(
        ctx,
        "create_issuetype_screen_scheme",
        mappings,
        scheme_table=ctx.state.screen_schemes,
        scheme_key="screenSchemeId",
    )
    adopted = await _resume_named(ctx, "issuetype_screen_scheme", alias, name)
    if adopted is not None:
        ctx.state.issuetype_screen_schemes[alias] = SimpleMapping(id=adopted)
        _clear_pending(ctx.state, "issuetype_screen_scheme", alias)
        ctx.persist()
        return adopted
    scheme_id = await ctx.engine.dialect.create_issuetype_screen_scheme(
        name=name,
        description=description,
        mappings=resolved,
    )
    ctx.state.issuetype_screen_schemes[alias] = SimpleMapping(id=scheme_id)
    _clear_pending(ctx.state, "issuetype_screen_scheme", alias)
    ctx.persist()
    return scheme_id


async def delete_issuetype_screen_scheme(*, alias: str) -> None:
    """Idempotent: no-op when alias is absent from state."""
    ctx = get_context()
    await _delete_tracked(
        ctx.state.issuetype_screen_schemes,
        alias,
        ctx.persist,
        lambda mapping: ctx.engine.dialect.delete_issuetype_screen_scheme(mapping.id),
    )


async def update_issuetype_screen_scheme(
    *,
    alias: str,
    name: str | None = None,
    description: str | None = None,
    mappings: Mapping[str, str] | None = None,
) -> None:
    """Rename/re-describe and/or replace mappings on an ITSS."""
    ctx = get_context()
    mapping = _require_existing(
        "update_issuetype_screen_scheme",
        alias,
        ctx.state.issuetype_screen_schemes,
    )
    if name is not None or description is not None:
        await ctx.engine.dialect.update_issuetype_screen_scheme(
            mapping.id,
            name=name,
            description=description,
        )
    if mappings is not None:
        if "default" not in mappings:
            raise ConfigurationError("update_issuetype_screen_scheme: `mappings` must include 'default' issuetype")
        resolved = _resolve_scheme_mappings(
            ctx,
            "update_issuetype_screen_scheme",
            mappings,
            scheme_table=ctx.state.screen_schemes,
            scheme_key="screenSchemeId",
        )
        await ctx.engine.dialect.set_issuetype_screen_scheme_mappings(
            mapping.id,
            mappings=resolved,
        )


__all__ = [
    "add_screen_tab",
    "add_screen_tab_field",
    "create_issuetype_screen_scheme",
    "create_screen",
    "create_screen_scheme",
    "delete_issuetype_screen_scheme",
    "delete_screen",
    "delete_screen_scheme",
    "remove_screen_tab",
    "remove_screen_tab_field",
    "update_issuetype_screen_scheme",
    "update_screen",
    "update_screen_scheme",
]
