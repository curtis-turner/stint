"""Operations a migration body can perform.

Each op:
  - Reads the active MigrationContext (engine + state)
  - Calls the dialect to perform the change against Jira
  - Updates the state file with newly-assigned Jira IDs
  - Returns nothing (or the new ID, for ops that emit one)

All ops are alias-keyed. The migration body never references a Jira ID
directly; the op resolves parent aliases against state. This is what makes
migrations portable across environments (dev's customfield_10042 may be
prod's customfield_10501; the alias is the same).

Idempotency policy
------------------
Creates adopt a live object only when a pending marker for that alias was
already in state at the start of the call. The marker is written before the
Jira POST. A first attempt does not adopt a same-named object that was
already in the tenant; use the matching ``adopt_*`` op or ``stint stamp``.
A re-run after a crash between POST and persist sees the marker, adopts the
live object when it is present, and POSTs again when it is not. The marker
is cleared in the same persist that records the alias mapping.

Deletes treat a Jira 404 as already done and still drop the state mapping.
An alias already absent from state is a no-op.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Iterable, Mapping
from typing import Any

from stint.dialects.jira.automation import complete_rule_payload, mint_rule_uuid
from stint.exceptions import ConfigurationError, NotFoundError, StintError
from stint.fields import _FieldType, jira_system_field_wire_id
from stint.lockout import (
    DEFAULT_ROLE_GUARD_PERMISSIONS,
    DEFAULT_SCHEME_GUARD_PERMISSIONS,
    account_sees_security_level,
    missing_permissions,
    restrict_rule_parameters,
)
from stint.migrations.context import MigrationContext, get_context
from stint.migrations.exceptions import MigrationError, UnsupportedDowngradeError
from stint.roles import casefold_role_index, held_role_ids, role_named
from stint.schema.automation import ref_placeholder, substitute_refs, unresolved_refs
from stint.state.file import (
    AutomationRuleMapping,
    CustomFieldMapping,
    FieldConfigurationMapping,
    PendingCreate,
    PermissionSchemeMapping,
    ProjectMapping,
    ScreenMapping,
    SecuritySchemeMapping,
    SimpleMapping,
)


# ── Custom fields ────────────────────────────────────────────────────
async def create_custom_field(
    *,
    alias: str,
    name: str,
    type: type[_FieldType],
    description: str = "",
    options: Iterable[str] | None = None,
    child_options: Mapping[str, Iterable[str]] | None = None,
    searcher_key: str | None = None,
) -> str:
    """Create a Jira custom field and register its alias→ID mapping.

    For select-style fields, also creates each option and records the
    option-name → option-ID mapping in the state file. For
    CascadingSelectField, ``options`` are the parents and
    ``child_options`` maps parent value -> child values (children are
    created against their parent's option id).

    Returns the new Jira field id (e.g. "customfield_10042"). Idempotent:
    re-running with an alias already present in state returns the existing id
    without hitting Jira (also adds any missing options).
    """
    ctx = get_context()
    _require_alias(alias, "create_custom_field")
    existing = ctx.state.custom_fields.get(alias)
    if existing is not None:
        # Idempotent path: fill in any missing options (parents, then each
        # parent's missing children), return.
        await _fill_missing_options(ctx, existing.id, existing, options, child_options)
        return existing.id

    adopted = await _resume_named(ctx, "custom_field", alias, name)
    if adopted is not None:
        mapping = CustomFieldMapping(id=adopted, options={})
        reader = getattr(ctx.engine.dialect, "field_option_maps", None)
        if reader is not None:
            parents, children = await reader(adopted)
            mapping.options = dict(parents)
            mapping.child_options = {parent: dict(values) for parent, values in children.items()}
        ctx.state.custom_fields[alias] = mapping
        _clear_pending(ctx.state, "custom_field", alias)
        ctx.persist()
        if description:
            await ctx.engine.dialect.update_custom_field(adopted, description=description)
        await _fill_missing_options(ctx, adopted, mapping, options, child_options)
        return adopted

    field_id = await ctx.engine.dialect.create_custom_field(
        name=name,
        description=description,
        type_id=type.jira_type_id,
        # Omitting searcherKey creates a field with search template None:
        # writes/reads work but every JQL clause on it 400s. Default from the
        # declared field type; callers may override.
        searcher_key=searcher_key or type.searcher_key or None,
    )
    # Persist parent before any option create — a mid-loop failure leaves the
    # parent + already-created options on disk so a re-run gives the
    # alias-already-mapped error instead of silently duplicating the field.
    ctx.state.custom_fields[alias] = CustomFieldMapping(id=field_id, options={})
    _clear_pending(ctx.state, "custom_field", alias)
    ctx.persist()
    # POST /field does not accept a `description` parameter (only name/type/
    # searcherKey), so Jira creates the field with an empty description even
    # though we sent one — and the diff re-emits a description update on the
    # next autogenerate forever. Apply it through the documented update
    # endpoint now, so a freshly-created field matches the schema immediately.
    if description:
        await ctx.engine.dialect.update_custom_field(field_id, description=description)
    await _fill_missing_options(ctx, field_id, ctx.state.custom_fields[alias], options, child_options)
    return field_id


async def _fill_missing_options(
    ctx: MigrationContext,
    field_id: str,
    mapping: CustomFieldMapping,
    options: Iterable[str] | None,
    child_options: Mapping[str, Iterable[str]] | None,
) -> None:
    """Create any declared-but-unmapped parent and child options.

    Shared by the fresh-create and idempotent paths so a mid-loop failure
    always leaves the field plus already-created options on disk and a
    re-run fills exactly the gaps.
    """
    for opt_value in options or []:
        if opt_value in mapping.options:
            continue
        opt_id = await ctx.engine.dialect.add_custom_field_option(field_id, opt_value)
        mapping.options[opt_value] = opt_id
        ctx.persist()
    for parent_value, children in (child_options or {}).items():
        parent_id = mapping.options.get(parent_value)
        if not parent_id:
            raise ConfigurationError(
                f"create_custom_field: child_options references parent {parent_value!r}, which is not in options."
            )
        for child_value in children:
            if child_value in mapping.child_options.get(parent_value, {}):
                continue
            child_id = await ctx.engine.dialect.add_custom_field_option(
                field_id,
                child_value,
                parent_id=parent_id,
            )
            mapping.child_options.setdefault(parent_value, {})[child_value] = child_id
            ctx.persist()


async def update_custom_field(
    *,
    alias: str,
    name: str | None = None,
    description: str | None = None,
    searcher_key: str | None = None,
) -> None:
    """Rename, re-describe, or re-searcher an existing custom field."""
    ctx = get_context()
    mapping = _require_existing("update_custom_field", alias, ctx.state.custom_fields)
    await ctx.engine.dialect.update_custom_field(
        mapping.id,
        name=name,
        description=description,
        searcher_key=searcher_key,
    )


async def add_custom_field_option(
    *,
    field_alias: str,
    value: str,
    parent: str | None = None,
) -> str:
    """Add an option to an existing select-style custom field. Records the
    new option id in the mapping's ``options`` map, keyed by the option
    value. With ``parent`` (CascadingSelectField), adds a child option
    under the named parent option; the id lands in the mapping's
    ``child_options`` map under the parent, keyed by the child value."""
    ctx = get_context()
    mapping = _require_existing(
        "add_custom_field_option",
        field_alias,
        ctx.state.custom_fields,
    )
    if parent is None:
        if value in mapping.options:
            # Resume: a previous attempt persisted this option, then a later
            # op in the same migration failed. Re-running must continue.
            return mapping.options[value]
        opt_id = await ctx.engine.dialect.add_custom_field_option(mapping.id, value)
        mapping.options[value] = opt_id
        ctx.persist()
        return opt_id
    parent_id = mapping.options.get(parent)
    if not parent_id:
        raise ConfigurationError(
            f"add_custom_field_option: field {field_alias!r} has no parent "
            f"option {parent!r} to add a child under. Known parents: {sorted(mapping.options)}"
        )
    if value in mapping.child_options.get(parent, {}):
        return mapping.child_options[parent][value]
    opt_id = await ctx.engine.dialect.add_custom_field_option(mapping.id, value, parent_id=parent_id)
    mapping.child_options.setdefault(parent, {})[value] = opt_id
    ctx.persist()
    return opt_id


async def remove_custom_field_option(
    *,
    field_alias: str,
    value: str,
    parent: str | None = None,
) -> None:
    """Delete an option from a select-style custom field. Destroys all uses
    of that option on existing issues; downgrade-style guard with op.unsupported
    in destructive downgrades. With ``parent`` (CascadingSelectField), deletes
    that child option; without it, deletes the parent option (its child
    options go first — Jira refuses to delete a parent that still has
    children)."""
    ctx = get_context()
    mapping = _require_existing(
        "remove_custom_field_option",
        field_alias,
        ctx.state.custom_fields,
    )
    if parent is not None:
        child_id = mapping.child_options.get(parent, {}).get(value)
        if child_id is None:
            # Resume: a previous attempt deleted this child and persisted.
            return
        await ctx.engine.dialect.delete_custom_field_option(mapping.id, child_id)
        del mapping.child_options[parent][value]
        if not mapping.child_options[parent]:
            del mapping.child_options[parent]
        ctx.persist()
        return
    opt_id = mapping.options.get(value)
    if opt_id is None:
        # Resume: a previous attempt deleted this option and persisted.
        return
    # Children first: Jira rejects deleting a parent that still has cascading
    # options. Persist after each child so a later failure does not leave
    # state pointing at children Jira already deleted.
    for child_value, child_id in list(mapping.child_options.get(value, {}).items()):
        await ctx.engine.dialect.delete_custom_field_option(mapping.id, child_id)
        del mapping.child_options[value][child_value]
        if not mapping.child_options[value]:
            del mapping.child_options[value]
        ctx.persist()
    await ctx.engine.dialect.delete_custom_field_option(mapping.id, opt_id)
    del mapping.options[value]
    ctx.persist()


async def delete_custom_field(*, alias: str) -> None:
    """Delete a Jira custom field by alias. Removes the mapping from state.

    Jira destroys all data on the field. Generated downgrades wrap this with
    op.unsupported() by default. Authors can remove the guard to permit
    destruction. Idempotent: no-op when alias is absent from state.
    """
    ctx = get_context()
    mapping = ctx.state.custom_fields.get(alias)
    if mapping is None:
        return
    await _delete_tolerate_404(ctx.engine.dialect.delete_custom_field(mapping.id))
    del ctx.state.custom_fields[alias]
    ctx.persist()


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
    ctx.state.screens[alias] = ScreenMapping(id=screen_id, tab_ids={})
    _clear_pending(ctx.state, "screen", alias)
    ctx.persist()
    return screen_id


async def delete_screen(*, alias: str) -> None:
    """Idempotent: no-op when alias is absent from state."""
    ctx = get_context()
    mapping = ctx.state.screens.get(alias)
    if mapping is None:
        return
    await _delete_tolerate_404(ctx.engine.dialect.delete_screen(mapping.id))
    del ctx.state.screens[alias]
    ctx.persist()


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


async def add_screen_tab(*, screen_alias: str, tab_name: str) -> str:
    """Add a tab to an existing screen and record its tab id.
    Idempotent: returns existing tab id if tab_name is already known."""
    ctx = get_context()
    screen = _require_existing("add_screen_tab", screen_alias, ctx.state.screens)
    if tab_name in screen.tab_ids:
        return screen.tab_ids[tab_name]
    tab_id = await ctx.engine.dialect.add_screen_tab(screen.id, name=tab_name)
    screen.tab_ids[tab_name] = tab_id
    ctx.persist()
    return tab_id


async def add_screen_tab_field(
    *,
    screen_alias: str,
    tab_name: str,
    field_alias: str,
) -> None:
    """Add a custom field (by alias) to a screen tab (by name)."""
    ctx = get_context()
    screen = _require_existing("add_screen_tab_field", screen_alias, ctx.state.screens)
    tab_id = screen.tab_ids.get(tab_name)
    if tab_id is None and screen.tab_ids:
        # Stamped screens keep Jira's tab name. Autogenerated migrations
        # still name the implicit "Fields" tab, so fall back to the first
        # recorded tab rather than refusing the add.
        tab_id = next(iter(screen.tab_ids.values()))
    if tab_id is None:
        raise ConfigurationError(
            f"add_screen_tab_field: screen {screen_alias!r} has no tab "
            f"named {tab_name!r}. Known tabs: {list(screen.tab_ids)}"
        )
    # Custom fields resolve through state by alias; system fields ("Summary",
    # "Fix Versions", ...) are not in state and go on the wire as Jira's ids
    # ("summary", "fixVersions").
    if field_alias in ctx.state.custom_fields:
        field_id = ctx.state.custom_fields[field_alias].id
    else:
        field_id = jira_system_field_wire_id(field_alias)
    await ctx.engine.dialect.add_screen_tab_field(
        screen.id,
        tab_id,
        field_id=field_id,
    )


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
    mapping = ctx.state.screen_schemes.get(alias)
    if mapping is None:
        return
    await _delete_tolerate_404(ctx.engine.dialect.delete_screen_scheme(mapping.id))
    del ctx.state.screen_schemes[alias]
    ctx.persist()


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
    mapping = ctx.state.issuetype_screen_schemes.get(alias)
    if mapping is None:
        return
    await _delete_tolerate_404(ctx.engine.dialect.delete_issuetype_screen_scheme(mapping.id))
    del ctx.state.issuetype_screen_schemes[alias]
    ctx.persist()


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


# ── Field configurations ─────────────────────────────────────────────
async def create_field_configuration(
    *,
    alias: str,
    name: str,
    description: str = "",
) -> str:
    ctx = get_context()
    _require_alias(alias, "create_field_configuration")
    existing = _existing_id_or_none(ctx.state.field_configurations, alias)
    if existing is not None:
        return existing
    adopted = await _resume_named(ctx, "field_configuration", alias, name)
    if adopted is not None:
        ctx.state.field_configurations[alias] = FieldConfigurationMapping(id=adopted)
        _clear_pending(ctx.state, "field_configuration", alias)
        ctx.persist()
        return adopted
    fc_id = await ctx.engine.dialect.create_field_configuration(
        name=name,
        description=description,
    )
    ctx.state.field_configurations[alias] = FieldConfigurationMapping(id=fc_id)
    _clear_pending(ctx.state, "field_configuration", alias)
    ctx.persist()
    return fc_id


async def delete_field_configuration(*, alias: str) -> None:
    """Idempotent: no-op when alias is absent from state."""
    ctx = get_context()
    mapping = ctx.state.field_configurations.get(alias)
    if mapping is None:
        return
    await _delete_tolerate_404(ctx.engine.dialect.delete_field_configuration(mapping.id))
    del ctx.state.field_configurations[alias]
    ctx.persist()


async def update_field_configuration(
    *,
    alias: str,
    name: str | None = None,
    description: str | None = None,
) -> None:
    """Rename or re-describe an existing field configuration / field scheme."""
    ctx = get_context()
    mapping = _require_existing("update_field_configuration", alias, ctx.state.field_configurations)
    await ctx.engine.dialect.update_field_configuration(
        mapping.id,
        name=name,
        description=description,
    )


def _remember_field_configuration_hidden(
    ctx: MigrationContext,
    fc_alias: str,
    field_alias: str,
    *,
    hidden: bool,
) -> None:
    """Record a hide stint applied, or forget it when the field is shown again.

    Field schemes omit a hidden field from the listing. Without this record
    the next revision cannot tell a dropped ``hidden`` entry from a field
    that was never associated.
    """
    current = ctx.state.field_configurations[fc_alias]
    remembered: set[str] = set(getattr(current, "hidden", ()) or ())
    if hidden:
        remembered.add(field_alias)
    else:
        remembered.discard(field_alias)
    updated = tuple(sorted(remembered))
    if tuple(getattr(current, "hidden", ()) or ()) == updated and isinstance(current, FieldConfigurationMapping):
        return
    ctx.state.field_configurations[fc_alias] = FieldConfigurationMapping(id=current.id, hidden=updated)
    ctx.persist()


def _field_configuration_field_id(state: Any, ref: str) -> str:
    """Resolve a field-configuration item ref to the id Jira stores.

    A state alias wins. A ``customfield_`` id is already an id: running it
    through ``jira_system_field_id`` would strip the underscore. Anything
    else is a system-field name, written as Jira's wire id so
    ``Fix Versions`` and ``fixVersions`` both land on ``fixVersions``.
    """
    if ref in state.custom_fields:
        return state.custom_fields[ref].id
    if ref.startswith("customfield_"):
        return ref
    return jira_system_field_wire_id(ref)


async def set_field_configuration_item(
    *,
    fc_alias: str,
    field_alias: str,
    required: bool = False,
    hidden: bool = False,
    description: str = "",
) -> None:
    ctx = get_context()
    fc = _require_existing(
        "set_field_configuration_item",
        fc_alias,
        ctx.state.field_configurations,
    )
    field_id = _field_configuration_field_id(ctx.state, field_alias)
    await ctx.engine.dialect.set_field_configuration_item(
        fc.id,
        field_id=field_id,
        required=required,
        hidden=hidden,
        description=description,
    )
    _remember_field_configuration_hidden(ctx, fc_alias, field_alias, hidden=hidden)


# ── Field configuration schemes ──────────────────────────────────────
async def create_field_configuration_scheme(
    *,
    alias: str,
    name: str,
    mappings: Mapping[str, str],
    description: str = "",
) -> str:
    """`mappings` maps issuetype alias → field-configuration alias. Must
    include "default" (literal) as a fallback."""
    ctx = get_context()
    _require_alias(alias, "create_field_configuration_scheme")
    existing = _existing_id_or_none(ctx.state.field_configuration_schemes, alias)
    if existing is not None:
        # Resume path: the mappings PUT was deliberately ordered *after* the
        # state persist, so a failure there leaves the scheme tracked but
        # its merged associations unapplied. Re-apply before returning — the
        # mappings PUT is idempotent on both v1 and v2 — otherwise a resumed
        # migration reports success while the project's field scheme is
        # missing its associations and issue creation fails later with
        # "not on the appropriate screen", pointing nowhere near the cause.
        if "default" not in mappings:
            raise ConfigurationError("create_field_configuration_scheme: `mappings` must include 'default' issuetype")
        resolved = _resolve_scheme_mappings(
            ctx,
            "create_field_configuration_scheme",
            mappings,
            scheme_table=ctx.state.field_configurations,
            scheme_key="fieldConfigurationId",
        )
        await ctx.engine.dialect.set_field_configuration_scheme_mappings(
            existing,
            mappings=resolved,
        )
        return existing
    if "default" not in mappings:
        raise ConfigurationError("create_field_configuration_scheme: `mappings` must include 'default' issuetype")
    resolved = _resolve_scheme_mappings(
        ctx,
        "create_field_configuration_scheme",
        mappings,
        scheme_table=ctx.state.field_configurations,
        scheme_key="fieldConfigurationId",
    )
    adopted = await _resume_named(ctx, "field_configuration_scheme", alias, name)
    if adopted is not None:
        ctx.state.field_configuration_schemes[alias] = SimpleMapping(id=adopted)
        _clear_pending(ctx.state, "field_configuration_scheme", alias)
        ctx.persist()
        await ctx.engine.dialect.set_field_configuration_scheme_mappings(adopted, mappings=resolved)
        return adopted
    scheme_id = await ctx.engine.dialect.create_field_configuration_scheme(
        name=name,
        description=description,
    )
    # Persist the FCS id before the mappings PUT so a network failure on the
    # PUT doesn't leak an untracked FCS into Jira.
    ctx.state.field_configuration_schemes[alias] = SimpleMapping(id=scheme_id)
    _clear_pending(ctx.state, "field_configuration_scheme", alias)
    ctx.persist()
    await ctx.engine.dialect.set_field_configuration_scheme_mappings(
        scheme_id,
        mappings=resolved,
    )
    return scheme_id


async def delete_field_configuration_scheme(*, alias: str) -> None:
    """Idempotent: no-op when alias is absent from state."""
    ctx = get_context()
    mapping = ctx.state.field_configuration_schemes.get(alias)
    if mapping is None:
        return
    await _delete_tolerate_404(ctx.engine.dialect.delete_field_configuration_scheme(mapping.id))
    del ctx.state.field_configuration_schemes[alias]
    ctx.persist()


async def update_field_configuration_scheme(
    *,
    alias: str,
    name: str | None = None,
    description: str | None = None,
    mappings: Mapping[str, str] | None = None,
) -> None:
    """Rename/re-describe and/or replace mappings on an FCS."""
    ctx = get_context()
    mapping = _require_existing(
        "update_field_configuration_scheme",
        alias,
        ctx.state.field_configuration_schemes,
    )
    if name is not None or description is not None:
        await ctx.engine.dialect.update_field_configuration_scheme(
            mapping.id,
            name=name,
            description=description,
        )
    if mappings is not None:
        if "default" not in mappings:
            raise ConfigurationError("update_field_configuration_scheme: `mappings` must include 'default' issuetype")
        resolved = _resolve_scheme_mappings(
            ctx,
            "update_field_configuration_scheme",
            mappings,
            scheme_table=ctx.state.field_configurations,
            scheme_key="fieldConfigurationId",
        )
        await ctx.engine.dialect.set_field_configuration_scheme_mappings(
            mapping.id,
            mappings=resolved,
        )


# ── Issue types ──────────────────────────────────────────────────────
async def create_issuetype(
    *,
    alias: str,
    name: str,
    description: str = "",
    subtask: bool = False,
) -> str:
    ctx = get_context()
    _require_alias(alias, "create_issuetype")
    existing = _existing_id_or_none(ctx.state.issuetypes, alias)
    if existing is not None:
        return existing
    # Built-in types (Bug, Task, ...) are adopted by stamp or adopt, not by a
    # first create. A pending marker means a prior create already POSTed.
    if _pending_marker(ctx.state, "issuetype", alias) is not None:
        adopted = await ctx.engine.dialect.find_issuetype_id_by_name(name)
        if adopted is not None:
            ctx.state.issuetypes[alias] = SimpleMapping(id=adopted)
            _clear_pending(ctx.state, "issuetype", alias)
            ctx.persist()
            return adopted
    else:
        _write_pending(ctx.state, ctx.persist, "issuetype", alias, name)
    it_id = await ctx.engine.dialect.create_issuetype(
        name=name,
        description=description,
        subtask=subtask,
    )
    ctx.state.issuetypes[alias] = SimpleMapping(id=it_id)
    _clear_pending(ctx.state, "issuetype", alias)
    ctx.persist()
    return it_id


async def delete_issuetype(*, alias: str) -> None:
    """Idempotent: no-op when alias is absent from state."""
    ctx = get_context()
    mapping = ctx.state.issuetypes.get(alias)
    if mapping is None:
        return
    await _delete_tolerate_404(ctx.engine.dialect.delete_issuetype(mapping.id))
    del ctx.state.issuetypes[alias]
    ctx.persist()


async def update_issuetype(
    *,
    alias: str,
    name: str | None = None,
    description: str | None = None,
) -> None:
    ctx = get_context()
    mapping = _require_existing("update_issuetype", alias, ctx.state.issuetypes)
    await ctx.engine.dialect.update_issuetype(
        mapping.id,
        name=name,
        description=description,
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
    await ctx.engine.dialect.add_project_role_actor(
        project_id,
        role_name=role_name,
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
    if actor_type not in ("user", "group"):
        raise ConfigurationError(
            f"add_project_role_actor: unknown actor_type {actor_type!r}; expected 'user' or 'group'"
        )
    parameter = await ctx.engine.dialect.resolve_user(actor_value) if actor_type == "user" else actor_value
    recorded = project.role_actors.setdefault(role_name, [])
    role_id = await ctx.engine.dialect.resolve_project_role_id(project.id, role_name)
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
    if actor_type == "user":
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
    if actor_type not in ("user", "group"):
        raise ConfigurationError(
            f"remove_project_role_actor: unknown actor_type {actor_type!r}; expected 'user' or 'group'"
        )
    dialect = ctx.engine.dialect
    if not allow_lockout:
        await _guard_role_removal(
            dialect,
            project_id=project.id,
            role_name=role_name,
            actor_type=actor_type,
            actor_parameter=actor_parameter,
            required=required_permissions or list(DEFAULT_ROLE_GUARD_PERMISSIONS),
        )
    role_id = await dialect.resolve_project_role_id(project.id, role_name)
    if actor_type == "user":
        await dialect.remove_project_role_actor(project.id, role_id=role_id, user=actor_parameter)
    else:
        await dialect.remove_project_role_actor(project.id, role_id=role_id, group=actor_parameter)
    recorded = project.role_actors.get(role_name, [])
    project.role_actors[role_name] = [
        m for m in recorded if not (m.get("type") == actor_type and m.get("parameter") == actor_parameter)
    ]
    # The account's cached role memberships are now stale (this run's later
    # guards must see the removal).
    dialect._role_membership_cache.pop((project.id, await dialect.my_account_id()), None)  # ty: ignore[unresolved-attribute]
    ctx.persist()


async def _guard_role_removal(
    dialect: Any,
    *,
    project_id: str,
    role_name: str,
    actor_type: str,
    actor_parameter: str,
    required: list[str],
) -> None:
    """Op-time lockout guard for role-actor removals (see ``stint.lockout``).

    Simulates the removal against the project's live permission-scheme
    grants and raises before any write when a required permission would be
    lost.
    """
    account_id = await dialect.my_account_id()
    groups = await dialect.user_groups(account_id)
    memberships = await dialect.project_role_memberships(project_id, account_id)
    touches_account = (actor_type == "user" and actor_parameter == account_id) or (
        actor_type == "group" and actor_parameter.casefold() in {name.casefold() for name in groups}
    )
    if not touches_account:
        return  # removing someone else's membership cannot lock us out
    # The removal resolves role_name case-insensitively, so simulate it the same way.
    surviving_roles = {name for name in memberships if name.casefold() != role_name.casefold()}
    scheme_id = await dialect.get_project_permission_scheme_id(project_id)
    if scheme_id is None:
        return
    scheme = await dialect.get_permission_scheme(scheme_id)
    grants = {(g.permission, g.holder_type, g.holder_parameter) for g in scheme.grants}
    roles_map = await dialect.get_project_roles(project_id)
    lead_id = await dialect.get_project_lead_account_id(project_id)
    missing = missing_permissions(
        required,
        {
            permission: [(t, p) for (perm, t, p) in grants if perm == permission]
            for permission in {g[0] for g in grants}
        },
        account_id=account_id,
        account_role_names=surviving_roles,
        account_groups=groups,
        project_lead_id=lead_id,
        role_name_to_id=roles_map,
    )
    if missing:
        raise MigrationError(
            f"remove_project_role_actor: removing {actor_type} {actor_parameter!r} from role "
            f"{role_name!r} of project {project_id} would leave the authenticated account "
            f"without: {', '.join(missing)} (per the project's permission scheme). "
            f"Pass allow_lockout=True to force it."
        )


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
    mapping = ctx.state.projects.get(alias)
    if mapping is None:
        return
    await _delete_tolerate_404(ctx.engine.dialect.delete_project(project_id=mapping.id, project_key=key))
    del ctx.state.projects[alias]
    ctx.persist()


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
    mapping = ctx.state.issuetype_schemes.get(alias)
    if mapping is None:
        return
    await _delete_tolerate_404(ctx.engine.dialect.delete_issuetype_scheme(mapping.id))
    del ctx.state.issuetype_schemes[alias]
    ctx.persist()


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
    dialect: Any,
    *,
    scheme_id: str,
    level_id: str,
    member_type: str,
    parameter: str,
) -> bool:
    from stint.schema.security import canonical_security_member_type

    want_type = (canonical_security_member_type(member_type) or member_type).lower()
    live = await dialect.get_issue_security_level_members(scheme_id, level_id)
    for member in live:
        live_type = (canonical_security_member_type(member.type) or member.type).lower()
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
    try:
        await ctx.engine.dialect.remove_issue_security_level_member(
            scheme_id=mapping.id,
            level_id=level_id,
            member_id=member_id,
        )
    except NotFoundError:
        pass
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
    dialect: Any,
    *,
    scheme_id: str,
    level_id: str,
    member_type: str,
    member_value: str,
) -> str:
    members = await dialect.get_issue_security_level_members(scheme_id, level_id)
    want = member_type.lower()
    for member in members:
        if member.type.lower() != want:
            continue
        if (member.parameter or "") != (member_value or ""):
            continue
        if member.id and not str(member.id).startswith("idx-"):
            return str(member.id)
    return ""


async def _bound_projects(
    ctx: Any,
    list_bound: Any,
    scheme_id: str,
) -> list[tuple[str, str, str | None]]:
    """Projects a scheme change actually applies to.

    Returns ``(project_id, label, state_alias or None)``. The listing is
    every classic project Jira has bound to the scheme, not the projects
    in state. A state project the search missed is confirmed with a
    direct binding read so a managed project is never skipped. The label
    names an unmanaged project as such, so the refusal says which project
    the schema does not own.
    """
    dialect = ctx.engine.dialect
    try:
        listed = await list_bound(scheme_id)
    except StintError as exc:
        raise MigrationError(
            "lockout guard could not list projects bound to this scheme, so the "
            f"change was refused rather than applied blind ({exc}). Retry, or pass "
            "allow_lockout=True if you accept the risk."
        ) from exc
    state_by_id = {
        project.id: alias
        for alias, project in ctx.state.projects.items()
        if getattr(project, "style", "company-managed") != "team-managed"
    }
    out: list[tuple[str, str, str | None]] = []
    seen: set[str] = set()
    for project_id, key in listed:
        seen.add(project_id)
        alias = state_by_id.get(project_id)
        if alias is not None:
            out.append((project_id, alias, alias))
        else:
            out.append((project_id, f"{key} (not in this schema)", None))
    for project_id, alias in state_by_id.items():
        if project_id in seen:
            continue
        if list_bound is dialect.projects_using_permission_scheme:
            live = await dialect.get_project_permission_scheme_id(project_id)
        else:
            live = (await dialect.project_security_scheme_bindings([project_id])).get(project_id)
        if live == scheme_id:
            out.append((project_id, alias, alias))
    return out


async def _guard_security_member_removal(
    ctx: Any,
    mapping: Any,
    *,
    level_id: str,
    member_type: str,
    member_value: str,
) -> None:
    """Refuse a member removal that would hide this level from the account.

    Evaluated for every classic project bound to the scheme, including
    projects the schema does not manage. A shared scheme's member list is
    tenant-wide: dropping the account's only membership hides the level
    on those projects too. With no bound project at all, the check still
    runs against the account's groups and user id so a direct self-removal
    is not skipped.
    """
    dialect = ctx.engine.dialect
    account_id = await dialect.my_account_id()
    groups = await dialect.user_groups(account_id)
    live_members = await dialect.get_issue_security_level_members(mapping.id, level_id)
    current = [(member.type, member.parameter) for member in live_members]
    surviving = [
        (member_type_, parameter)
        for member_type_, parameter in current
        if not (member_type_.lower() == member_type.lower() and (parameter or "") == (member_value or ""))
    ]
    bound = await _bound_projects(ctx, dialect.projects_using_security_scheme, mapping.id)
    role_map: dict[str, str] = {}
    problems: list[str] = []

    async def _sees(role_names: set[str], lead_id: str | None) -> tuple[bool, bool]:
        before = account_sees_security_level(
            current,
            account_id=account_id,
            account_role_names=role_names,
            account_groups=groups,
            project_lead_id=lead_id,
            role_name_to_id=role_map,
        )
        after = account_sees_security_level(
            surviving,
            account_id=account_id,
            account_role_names=role_names,
            account_groups=groups,
            project_lead_id=lead_id,
            role_name_to_id=role_map,
        )
        return before, after

    if not bound:
        before, after = await _sees(set(), None)
        if before and not after:
            problems.append("no project is bound; the account would lose this level")
    for project_id, label, _alias in bound:
        memberships = await dialect.project_role_memberships(project_id, account_id)
        role_map.update(await dialect.get_project_roles(project_id))
        lead_id = await dialect.get_project_lead_account_id(project_id)
        before, after = await _sees(memberships, lead_id)
        if before and not after:
            problems.append(f"project {label!r}")
    if problems:
        raise MigrationError(
            "this security-level member removal would hide the level from the authenticated account ("
            + "; ".join(problems)
            + "). Pass allow_lockout=True to force it."
        )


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


_TASK_POLL_TIMEOUT = 600.0
_ASSOCIATE_POLL_DELAY = 2.0
_TASK_IN_PROGRESS = frozenset({"ENQUEUED", "RUNNING", "CANCEL_REQUESTED"})
_TASK_TERMINAL_FAILURE = frozenset({"FAILED", "CANCELLED", "KILLED", "ERROR", "DEAD"})


def _task_status(task: dict[str, Any]) -> str | None:
    """Uppercased task status, or None when the bean omitted it."""
    raw = task.get("status")
    if raw is None or raw == "":
        return None
    return str(raw).upper()


async def _await_task(dialect: Any, task: Any, what: str) -> dict[str, Any]:
    """Poll a Jira task bean until COMPLETE, a terminal failure, or timeout.

    Missing status is not treated as COMPLETE. CANCEL_REQUESTED stays in
    progress until the task reaches CANCELLED or another terminal state.
    The deadline is wall-clock so a scheme switch that migrates issues can
    outlast the old 60s attempt cap.
    """
    if not isinstance(task, dict):
        return {}
    deadline = time.monotonic() + _TASK_POLL_TIMEOUT
    poll_path = task.get("self") or task.get("location")
    while True:
        status = _task_status(task)
        if status == "COMPLETE":
            return task
        if status in _TASK_TERMINAL_FAILURE:
            raise MigrationError(f"{what} task failed: {str(task)[:300]}")
        if not poll_path:
            detail = status or "no status"
            raise MigrationError(
                f"{what} is not complete ({detail}) and the response carries no "
                f"self/location link to poll; the task status must be checked "
                f"manually: {str(task)[:300]}"
            )
        if status is not None and status not in _TASK_IN_PROGRESS:
            raise MigrationError(f"{what} task failed: unexpected status {status}: {str(task)[:300]}")
        if time.monotonic() >= deadline:
            raise MigrationError(
                f"{what} task did not finish within {_TASK_POLL_TIMEOUT:.0f}s; check its "
                f"status at {poll_path} and re-run the migration if it failed."
            )
        await asyncio.sleep(_ASSOCIATE_POLL_DELAY)
        nxt = await dialect.client.get_json(str(poll_path))
        if isinstance(nxt, dict):
            task = nxt


async def _await_security_task(dialect: Any, task: Any) -> None:
    """Poll an associate task bean to a terminal state, bounded."""
    await _await_task(dialect, task, "security-scheme association")


async def delete_issue_security_scheme(*, alias: str) -> None:
    """Delete the scheme by id. Idempotent: no-op when absent from state.

    Jira refuses to delete a scheme still associated with a project — the
    emitted delete order handles that (DeleteProject → scheme deletes), and
    a hand-written migration must unbind first (its 400 error surfaces here).
    """
    ctx = get_context()
    mapping = ctx.state.security_schemes.get(alias)
    if mapping is None:
        return
    await _delete_tolerate_404(ctx.engine.dialect.delete_issue_security_scheme(mapping.id))
    del ctx.state.security_schemes[alias]
    ctx.persist()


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
    dialect: Any,
    holder_type: str,
    holder_parameter: str,
    *,
    project_id: str | None = None,
) -> str:
    """Resolve a declared holder value to Jira's ``holder.parameter`` form.

    Users resolve emails via user search. projectRole holders resolve the
    role *name* to a role id — Jira's projectRole holder parameter is the
    id, and role ids are tenant-global (resolved via the global role
    listing, no project needed).
    """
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
    dialect: Any,
    *,
    scheme_id: str,
    permission: str,
    holder_type: str,
    parameter: str,
) -> bool:
    scheme = await dialect.get_permission_scheme(scheme_id)
    return any(
        grant.permission == permission
        and grant.holder_type.casefold() == holder_type.casefold()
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
    mapping = ctx.state.permission_schemes.get(alias)
    if mapping is None:
        return
    await _delete_tolerate_404(ctx.engine.dialect.delete_permission_scheme(mapping.id))
    del ctx.state.permission_schemes[alias]
    ctx.persist()


async def set_project_permission_scheme(*, project_alias: str, scheme_alias: str) -> None:
    """Bind a permission scheme to a project (synchronous PUT)."""
    ctx = get_context()
    project = _require_existing("set_project_permission_scheme", project_alias, ctx.state.projects)
    _refuse_tmp(project, project_alias, "set_project_permission_scheme", ctx.state.jira_url)
    scheme = _require_existing("set_project_permission_scheme", scheme_alias, ctx.state.permission_schemes)
    await ctx.engine.dialect.assign_permission_scheme(project_id=project.id, scheme_id=scheme.id)


async def _guard_grant_change(
    ctx: Any,
    mapping: PermissionSchemeMapping,
    *,
    required: list[str],
    removed: tuple[str, str, str],
) -> None:
    """Op-time lockout guard for permission-scheme grant removals.

    Evaluated for every classic project bound to the scheme, including
    projects the schema does not manage. A grant removal applies to all
    of them. Skipping the unmanaged ones is how a shared scheme locks
    the account out of a project the repo never mentions.
    """
    dialect = ctx.engine.dialect
    scheme = await dialect.get_permission_scheme(mapping.id)
    surviving = [
        (g.permission, g.holder_type, g.holder_parameter)
        for g in scheme.grants
        if (g.permission, g.holder_type, g.holder_parameter) != removed
    ]
    grant_map: dict[str, list[tuple[str, str]]] = {}
    for perm, htype, hparam in surviving:
        grant_map.setdefault(perm, []).append((htype, hparam))
    account_id = await dialect.my_account_id()
    groups = await dialect.user_groups(account_id)
    roles_map: dict[str, str] = {}
    lead_cache: dict[str, str | None] = {}
    problems: list[str] = []
    for project_id, label, _alias in await _bound_projects(ctx, dialect.projects_using_permission_scheme, mapping.id):
        memberships = await dialect.project_role_memberships(project_id, account_id)
        if project_id not in roles_map:
            roles_map.update(await dialect.get_project_roles(project_id))
        if project_id not in lead_cache:
            lead_cache[project_id] = await dialect.get_project_lead_account_id(project_id)
        missing = missing_permissions(
            required,
            grant_map,
            account_id=account_id,
            account_role_names=memberships,
            account_groups=groups,
            project_lead_id=lead_cache[project_id],
            role_name_to_id=roles_map,
        )
        if missing:
            problems.append(f"project {label!r}: {', '.join(missing)}")
    if problems:
        raise MigrationError(
            "this permission-scheme change would leave the authenticated account without "
            + "; ".join(problems)
            + ". Pass allow_lockout=True to force it."
        )


# ── Escape hatch ─────────────────────────────────────────────────────
def unsupported(reason: str) -> None:
    """Signal that the surrounding migration cannot run safely.

    Use in downgrade() bodies for ops that would destroy data. Raises
    UnsupportedDowngradeError so the runner aborts cleanly.
    """
    raise UnsupportedDowngradeError(reason)


# ── Internal helpers ─────────────────────────────────────────────────
def _require_alias(alias: str, op_name: str) -> None:
    if not alias:
        raise ConfigurationError(f"{op_name} requires a non-empty alias")


def _existing_id_or_none(table: Mapping[str, Any], alias: str) -> str | None:
    """Return the existing id if alias is in state, else None. Used by
    create ops for idempotent re-run support."""
    mapping = table.get(alias)
    return mapping.id if mapping is not None else None


def _pending_key(kind: str, alias: str) -> str:
    return f"{kind}:{alias}"


def _pending_marker(state: Any, kind: str, alias: str) -> PendingCreate | None:
    """Marker already in state at the start of this create, else None."""
    return state.pending_creates.get(_pending_key(kind, alias))


def _write_pending(state: Any, persist: Any, kind: str, alias: str, name: str, token: str = "") -> PendingCreate:
    """Record the create attempt before the Jira POST."""
    key = _pending_key(kind, alias)
    marker = state.pending_creates.get(key)
    if marker is None:
        marker = PendingCreate(kind=kind, alias=alias, name=name, token=token)
        state.pending_creates[key] = marker
        persist()
        return marker
    if token and marker.token != token:
        marker.token = token
        persist()
    return marker


def _clear_pending(state: Any, kind: str, alias: str) -> None:
    state.pending_creates.pop(_pending_key(kind, alias), None)


async def _delete_tolerate_404(delete_call: Any) -> None:
    """Run a dialect delete. A 404 means the object is already gone."""
    try:
        await delete_call
    except NotFoundError:
        return


async def _resume_automation_uuid(dialect: Any, marker: PendingCreate, name: str) -> str | None:
    """Live rule uuid for a pending create, preferring the minted token."""
    if marker.token:
        getter = getattr(dialect, "get_rule", None)
        if getter is not None:
            try:
                await getter(marker.token)
            except NotFoundError:
                pass
            else:
                return marker.token
    finder = getattr(dialect, "find_rule_uuid_by_name", None)
    if finder is None:
        return None
    found = await finder(name)
    return str(found) if found else None


async def _adopt_named(ctx: MigrationContext, kind: str, name: str) -> str | None:
    """Live id for ``name`` when the dialect can look it up, else None.

    Callers adopt only when a pending marker for this create was already
    in state. A first attempt must not bind a pre-existing same-named object.
    """
    finder = getattr(ctx.engine.dialect, "find_named_id", None)
    if finder is None:
        return None
    found = await finder(kind, name)
    return str(found) if found else None


async def _resume_named(ctx: MigrationContext, kind: str, alias: str, name: str) -> str | None:
    """Adopt by name only when a pending marker was already present.

    A first attempt writes the marker and returns None so the caller POSTs.
    A resume looks up the live name and returns that id when Jira has it.
    """
    if _pending_marker(ctx.state, kind, alias) is not None:
        return await _adopt_named(ctx, kind, name)
    _write_pending(ctx.state, ctx.persist, kind, alias, name)
    return None


async def _live_role_id(ctx: MigrationContext, name: str) -> str | None:
    getter = getattr(ctx.engine.dialect, "get_global_role_id", None)
    if getter is None:
        return None
    try:
        found = await getter(name)
    except ConfigurationError:
        return None
    return str(found) if found else None


def _refuse_tmp(
    project: Any,
    project_alias: str,
    op_name: str,
    jira_url: str,
) -> None:
    """Raise UnsupportedTMPOpError if the target project is team-managed.

    Many CMP-style ops (scheme binding, screen scheme assignment) have no
    REST equivalent on TMP — Atlassian gates them to the project's "settings"
    UI. We surface that with a deep link so the user can finish manually.
    """
    from stint.exceptions import UnsupportedTMPOpError

    if getattr(project, "style", "company-managed") != "team-managed":
        return
    key = getattr(project, "key", "") or project_alias
    deep_link = f"{jira_url.rstrip('/')}/jira/software/projects/{key}/settings/details"
    raise UnsupportedTMPOpError(
        f"{op_name}: project {project_alias!r} is team-managed. CMP-style "
        f"scheme bindings have no REST equivalent on TMP. Complete this "
        f"change in the Jira UI: {deep_link}"
    )


def _require_existing(op_name: str, alias: str, table: Mapping[str, Any]) -> Any:
    mapping = table.get(alias)
    if mapping is None:
        raise ConfigurationError(f"{op_name}: alias {alias!r} not present in state. Known: {sorted(table)}")
    return mapping


def _resolve_scheme_mappings(
    ctx: Any,
    op_name: str,
    mappings: Mapping[str, str],
    *,
    scheme_table: Mapping[str, Any],
    scheme_key: str,
) -> list[dict[str, str]]:
    """Translate alias→alias mappings into Jira's [{issueTypeId, <key>: id}] shape.

    "default" (the literal string) is reserved as an issuetype alias and is
    passed through unchanged; other issuetype aliases must already be in state.
    """
    out: list[dict[str, str]] = []
    for it_alias, scheme_alias in mappings.items():
        if it_alias == "default":
            it_id = "default"
        else:
            it = _require_existing(op_name, it_alias, ctx.state.issuetypes)
            it_id = it.id
        scheme = _require_existing(op_name, scheme_alias, scheme_table)
        out.append({"issueTypeId": it_id, scheme_key: scheme.id})
    return out


# ── Workflows / workflow schemes ─────────────────────────────────────
async def _await_workflow_task(dialect: Any, task: Any, what: str) -> dict[str, Any]:
    """Poll a workflow-family task bean to a terminal state, bounded."""
    return await _await_task(dialect, task, what)


def _category_to_jira(category: str) -> str:
    return {"new": "TODO", "indeterminate": "IN_PROGRESS", "done": "DONE"}.get(category, category)


def _status_reference(name: str) -> str:
    """A caller-supplied statusReference for one create/update call.

    References are per-call correlation keys Jira resolves to real status
    ids in the response. This build rejects non-UUID references on BOTH
    project styles ("The reference stint-open is not a UUID." — probed
    live 2026-12-09, scripts/probe_status_properties.py; the old
    "UUIDs only for team-managed" doc claim is false on build
    1001.0.0-SNAPSHOT), so the key is a DETERMINISTIC UUID minted from
    the sanitized name: stable across retries, unique per status name,
    and the response maps it back to the numeric id."""
    cleaned = "".join(c if (c.isalnum() or c in "-_") else "-" for c in name)
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"https://stint.dev/status-reference/{cleaned.strip('-').lower()}"))


async def _resolve_restrict_parameters(
    dialect: Any,
    restrict_to: Iterable[Mapping[str, Any]],
    *,
    op_name: str,
) -> dict[str, Any] | None:
    """Resolve declared restrict holders into the aggregate
    ``system:restrict-issue-transition`` parameters.

    Holders: dict(holder_type=..., holder_parameter=...) with the *declared*
    values. Role names resolve via the global role map (``GET /role``),
    group names via ``GET /group/bulk``, users via account search;
    permission keys pass through. Returns None when nothing is declared."""
    holders = list(restrict_to)
    if not holders:
        return None
    role_names = [str(h.get("holder_parameter", "")) for h in holders if h.get("holder_type") == "projectRole"]
    group_names = [str(h.get("holder_parameter", "")) for h in holders if h.get("holder_type") == "group"]
    permission_keys = [str(h.get("holder_parameter", "")) for h in holders if h.get("holder_type") == "permission"]
    account_ids: list[str] = []
    for h in holders:
        if h.get("holder_type") == "user":
            account_ids.append(await dialect.resolve_user(str(h.get("holder_parameter", ""))))
    role_map = await dialect.global_project_role_ids() if role_names else {}
    folded_roles = casefold_role_index(role_map)
    unmatched_roles = sorted({n for n in role_names if n.casefold() not in folded_roles})
    if unmatched_roles:
        raise ConfigurationError(
            f"{op_name}: restrict holder project role(s) {unmatched_roles} do not exist "
            f"in Jira (resolved against GET /role). Create the role or fix the name."
        )
    group_map = await dialect.resolve_group_ids(sorted(set(group_names))) if group_names else {}
    unmatched_groups = sorted({n for n in group_names if n not in group_map})
    if unmatched_groups:
        raise ConfigurationError(
            f"{op_name}: restrict holder group(s) {unmatched_groups} do not exist in Jira "
            f"(resolved against GET /group/bulk)."
        )
    parameters: dict[str, str] = {}
    if role_map:
        parameters["roleIds"] = ",".join(folded_roles[n.casefold()] for n in role_names)
    if group_map:
        parameters["groupIds"] = ",".join(group_map[n] for n in group_names)
    if permission_keys:
        parameters["permissionKeys"] = ",".join(permission_keys)
    if account_ids:
        parameters["accountIds"] = ",".join(account_ids)
    return parameters or None


def _restrict_conditions(parameters: dict[str, Any] | None) -> dict[str, Any] | None:
    """The ``ConditionGroupUpdate`` wrapping one restrict rule. ``operation``
    is ANY: the restrict rule itself evaluates true when any criterion
    (role, group, permission, account) is met."""
    if not parameters:
        return None
    return {
        "operation": "ANY",
        "conditions": [{"ruleKey": "system:restrict-issue-transition", "parameters": parameters}],
    }


def _workflow_payload_transitions(
    transitions: Iterable[Mapping[str, Any]],
    reference_by_name: Mapping[str, str],
    resolved_restrict: Mapping[str, dict[str, Any] | None],
    *,
    initial: str,
    op_name: str,
) -> list[dict[str, Any]]:
    """Build the workflow's transitions array.

    Jira's INITIAL ``Create`` transition into ``initial`` is always sent
    explicitly (the API does not auto-add one — the official example sends
    it). Declared transitions become DIRECTED (or GLOBAL when no source
    statuses are declared) with their restrict rule, if any."""
    payload_transitions: list[dict[str, Any]] = [
        {
            "id": "1",
            "name": "Create",
            "type": "INITIAL",
            "toStatusReference": reference_by_name[initial],
            "links": [],
        }
    ]
    for t in transitions:
        to_name = str(t["to"])
        if to_name not in reference_by_name:
            raise ConfigurationError(
                f"{op_name}: transition {t.get('name')!r} targets status {to_name!r} "
                f"which is not among the workflow's statuses"
            )
        from_names = [str(f) for f in (t.get("from_") or [])]
        for f in from_names:
            if f not in reference_by_name:
                raise ConfigurationError(
                    f"{op_name}: transition {t.get('name')!r} declares source status {f!r} "
                    f"which is not among the workflow's statuses"
                )
        entry: dict[str, Any] = {
            "name": str(t["name"]),
            "type": "GLOBAL" if not from_names else "DIRECTED",
            "toStatusReference": reference_by_name[to_name],
        }
        if t.get("description"):
            entry["description"] = str(t["description"])
        if from_names:
            entry["links"] = [{"fromStatusReference": reference_by_name[f]} for f in from_names]
        else:
            entry["links"] = []
        conditions = _restrict_conditions(resolved_restrict.get(str(t.get("name", ""))))
        if conditions is not None:
            entry["conditions"] = conditions
        payload_transitions.append(entry)
    return payload_transitions


async def _resolve_workflow_statuses(
    dialect: Any,
    ctx: Any,
    statuses: Iterable[Mapping[str, Any]],
    *,
    workflow_alias: str,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Split declared statuses into (request-ready WorkflowStatusUpdate list,
    name → numeric-id-or-reference map).

    Statuses already known (the state file's recorded ids, or resolvable by
    name via ``GET /statuses/byNames``) are reused by id; new ones get a
    synthetic ``statusReference`` and are created inline by the bulk
    workflow call. A None lookup (unresolved name) is treated as a new
    status — status names are not tenant-unique and Jira decides."""
    names: list[str] = []
    seen: set[str] = set()
    for s in statuses:
        name = str(s["name"])
        if name not in seen:
            seen.add(name)
            names.append(name)
    recorded = ctx.state.workflows.get(workflow_alias)
    known_ids: dict[str, str] = dict(recorded.status_ids) if recorded is not None else {}
    live = await dialect.resolve_status_ids(names)
    for name, status_id in live.items():
        if status_id is not None and name not in known_ids:
            known_ids[name] = status_id
    out: list[dict[str, Any]] = []
    ids: dict[str, str] = {}
    for name in names:
        status = next(s for s in statuses if str(s["name"]) == name)
        body: dict[str, Any] = {
            "name": name,
            "statusCategory": _category_to_jira(str(status.get("category", "indeterminate"))),
        }
        if status.get("description"):
            body["description"] = str(status["description"])
        reference = _status_reference(name)
        status_id = known_ids.get(name)
        if status_id:
            out.append({"id": status_id, "statusReference": reference, **body})
            ids[name] = reference
        else:
            out.append({"statusReference": reference, **body})
            ids[name] = reference  # resolved to the numeric id by the response
    return out, ids


def _status_node_properties(status: Mapping[str, Any]) -> dict[str, str]:
    """The declared properties of one workflow status node (the op call's
    `statuses` entries carry an optional `properties` dict; everything
    else is ignored so hand-written migrations stay safe)."""
    raw = status.get("properties")
    return {str(k): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}


def _record_workflow_mapping(
    ctx: Any,
    alias: str,
    *,
    workflow_id: str,
    name: str,
    version_id: str,
    version_number: int,
    status_ids: Mapping[str, str] | None = None,
) -> None:
    from stint.state.file import WorkflowMapping

    mapping = ctx.state.workflows.get(alias)
    if mapping is None:
        mapping = WorkflowMapping(id=workflow_id)
        ctx.state.workflows[alias] = mapping
    mapping.id = workflow_id
    mapping.name = name
    mapping.version_id = version_id
    mapping.version_number = version_number
    if status_ids:
        for status_name, status_id in status_ids.items():
            mapping.status_ids[status_name] = status_id
    ctx.persist()


def _mapping_from_response(ctx: Any, alias: str, response: Mapping[str, Any], *, name_hint: str) -> str:
    """Record a workflow mapping from a create/update response body.

    Response ``statuses[]`` carry both the caller's ``statusReference`` and
    the real numeric ``id`` — synthetic references resolve to ids here."""
    workflows = response.get("workflows") if isinstance(response, dict) else None
    status_rows = response.get("statuses") if isinstance(response, dict) else None
    for entry in workflows or []:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("name", "")).lower() != name_hint.lower():
            continue
        version = entry.get("version") or {}
        mapping = ctx.state.workflows.get(alias)
        status_ids = dict(mapping.status_ids) if mapping is not None else {}
        for s in status_rows or []:
            if isinstance(s, dict) and s.get("id") and s.get("name"):
                status_ids[str(s["name"])] = str(s["id"])
        _record_workflow_mapping(
            ctx,
            alias,
            workflow_id=str(entry.get("id", "")),
            name=str(entry.get("name", name_hint)),
            version_id=str(version.get("id", "")),
            version_number=int(version.get("versionNumber", 0) or 0),
            status_ids=status_ids or None,
        )
        return str(entry["id"])
    raise MigrationError(
        f"workflow create/update response did not include the workflow {name_hint!r}; "
        f"cannot record its id and version: {str(response)[:300]}"
    )


def _reference_resolution_updates(
    ctx: Any, alias: str, references: Mapping[str, str], response: Mapping[str, Any]
) -> None:
    """After a create/update, replace the sent statusReferences (per-call
    correlation UUIDs) with the numeric ids the response assigned."""
    mapping = ctx.state.workflows.get(alias)
    if mapping is None:
        return
    for s in response.get("statuses") or []:
        if not isinstance(s, dict):
            continue
        reference = str(s.get("statusReference", ""))
        if not reference or not s.get("id"):
            continue
        for status_name, mapped in list(references.items()):
            if mapped == reference:
                mapping.status_ids[status_name] = str(s["id"])
    ctx.persist()


async def create_workflow(
    *,
    alias: str,
    name: str,
    description: str = "",
    statuses: Iterable[Mapping[str, Any]],
    initial: str,
    transitions: Iterable[Mapping[str, Any]],
) -> str:
    """Create one workflow (``POST /workflows/create``, single-workflow call)
    and register its alias→UUID mapping.

    ``statuses`` entries: dict(name, category, description). Statuses that
    already exist tenant-wide (resolved by name, plus the state file) are
    reused by id; new ones are created inline by the same call.
    ``transitions`` entries: dict(name, from=[status names], to) plus
    optional ``restrict_to=[dict(holder_type, holder_parameter)]`` carrying
    *declared* values — roles/groups/users/permissions resolve into the
    aggregate ``system:restrict-issue-transition`` rule at apply time.

    Synchronous: a 409 means another workflow-config task is running
    (surfaced as TransportError)."""
    ctx = get_context()
    _require_alias(alias, "create_workflow")
    existing = _existing_id_or_none(ctx.state.workflows, alias)
    if existing is not None:
        return existing
    dialect = ctx.engine.dialect
    if _pending_marker(ctx.state, "workflow", alias) is not None:
        live = await dialect.read_workflow_by_name(name)
        if live is not None:
            # A crash after POST and before persist leaves the workflow in Jira.
            # Adopt it so the same migration can resume.
            status_ids = {s.name: s.id for s in live.statuses if s.id}
            _clear_pending(ctx.state, "workflow", alias)
            _record_workflow_mapping(
                ctx,
                alias,
                workflow_id=live.id,
                name=live.name,
                version_id=live.version_id,
                version_number=live.version_number,
                status_ids=status_ids,
            )
            return live.id
    else:
        _write_pending(ctx.state, ctx.persist, "workflow", alias, name)
    statuses = list(statuses)
    transitions = list(transitions)
    resolved_restrict: dict[str, dict[str, Any] | None] = {}
    for t in transitions:
        resolved_restrict[str(t["name"])] = await _resolve_restrict_parameters(
            dialect, t.get("restrict_to") or [], op_name="create_workflow"
        )
    status_payload, status_ids = await _resolve_workflow_statuses(dialect, ctx, statuses, workflow_alias=alias)
    # The workflow's status NODES carry the declared properties (per the
    # StatusLayoutUpdate shape): every declared status sends its map,
    # empty when none — the declarative replace removes live properties
    # the schema does not declare.
    workflow_payload = {
        "name": name,
        "description": description,
        "statuses": [
            {
                "statusReference": status_ids[str(s["name"])],
                **({"properties": _status_node_properties(s)} if s.get("properties") else {}),
            }
            for s in statuses
        ],
        "transitions": _workflow_payload_transitions(
            transitions, status_ids, resolved_restrict, initial=initial, op_name="create_workflow"
        ),
    }
    response = await dialect.create_workflows(statuses=status_payload, workflows=[workflow_payload])
    _clear_pending(ctx.state, "workflow", alias)
    workflow_id = _mapping_from_response(ctx, alias, response, name_hint=name)
    _reference_resolution_updates(ctx, alias, status_ids, response)
    return workflow_id


async def adopt_workflow(*, alias: str, name: str) -> str:
    """Record an existing workflow into state without rewriting it.

    Reads ``GET /workflows/search?queryString=`` for the UUID id, version,
    and full status map. Adoption is non-destructive: undeclared
    transitions, validators and postfunctions stay; drift is reported by
    ``engine.check``."""
    ctx = get_context()
    _require_alias(alias, "adopt_workflow")
    existing = _existing_id_or_none(ctx.state.workflows, alias)
    if existing is not None:
        return existing
    dialect = ctx.engine.dialect
    live = await dialect.read_workflow_by_name(name)
    if live is None:
        raise ConfigurationError(f"adopt_workflow: no workflow named {name!r} exists in Jira.")
    status_ids = {s.name: s.id for s in live.statuses if s.id}
    _record_workflow_mapping(
        ctx,
        alias,
        workflow_id=live.id,
        name=live.name,
        version_id=live.version_id,
        version_number=live.version_number,
        status_ids=status_ids,
    )
    return live.id


async def update_workflow(
    *,
    alias: str,
    name: str,
    statuses: Iterable[Mapping[str, Any]],
    initial: str,
    transitions: Iterable[Mapping[str, Any]],
    preserve_statuses: Iterable[str] = (),
    preserve_transitions: Iterable[Mapping[str, Any]] = (),
    allow_lockout: bool = False,
    project_id: str | None = None,
) -> str:
    """Update a workflow's declared content (``POST /workflows/update``).

    Declarative but *preserving*: undeclared live statuses and transitions
    ride along (``preserve_statuses`` / ``preserve_transitions`` carry the
    reflected forms) so the replace never deletes them — Jira's exact
    replace-vs-merge semantics for omitted entries are undocumented. The
    workflow's current document ``version`` is read live (optimistic
    locking); a concurrent edit since reflection surfaces as a 409.

    Transition lockout guard: refuses to run when the authenticated
    account provably loses a transition (group/account holders are always
    verifiable; role/permission holders only when ``project_id`` is given,
    which scheme-switch ops provide), unless ``allow_lockout`` is passed.
    """
    ctx = get_context()
    mapping = _require_existing("update_workflow", alias, ctx.state.workflows)
    dialect = ctx.engine.dialect
    live = await dialect.read_workflow_by_name(name)
    if live is None:
        raise MigrationError(f"update_workflow: no workflow named {name!r} exists in Jira (out-of-band delete?).")
    if not live.version_id:
        raise MigrationError(f"update_workflow: Jira returned no document version for workflow {name!r}.")
    statuses = list(statuses)
    transitions = list(transitions)
    resolved_restrict: dict[str, dict[str, Any] | None] = {}
    for t in transitions:
        resolved_restrict[str(t["name"])] = await _resolve_restrict_parameters(
            dialect, t.get("restrict_to") or [], op_name="update_workflow"
        )
    if not allow_lockout:
        await _guard_transition_changes(
            dialect,
            live,
            workflow_name=name,
            resolved_restrict=resolved_restrict,
            declared_transition_names={str(t["name"]) for t in transitions},
            project_id=project_id,
        )
    status_payload, status_ids = await _resolve_workflow_statuses(dialect, ctx, statuses, workflow_alias=alias)
    # Preserved (undeclared) live statuses ride along with their id,
    # category, and live properties from the live read — the replace
    # would otherwise drop whatever the UI set on them. The properties
    # belong on the workflow's status NODE (StatusLayoutUpdate), which is
    # where preserve_nodes feed.
    live_status_by_name = {s.name: s for s in live.statuses}
    preserve_nodes: list[dict[str, Any]] = []
    for preserved_name in dict.fromkeys(preserve_statuses):
        preserved = live_status_by_name.get(preserved_name)
        if preserved is None or not preserved.id:
            raise MigrationError(
                f"update_workflow: preserved status {preserved_name!r} is no longer on the "
                f"live workflow (out-of-band rename?); regenerate the migration."
            )
        preserved_properties = live.status_properties.get(preserved_name) or {}
        preserved_reference = _status_reference(preserved.name)
        status_payload.append(
            {
                "id": preserved.id,
                "statusReference": preserved_reference,
                "name": preserved.name,
                "statusCategory": _category_to_jira(preserved.category),
            }
        )
        status_ids[preserved_name] = preserved_reference
        preserve_nodes.append(
            {
                "statusReference": preserved_reference,
                **({"properties": dict(preserved_properties)} if preserved_properties else {}),
            }
        )
    workflow_payload = {
        "id": mapping.id,
        "version": {"id": live.version_id, "versionNumber": live.version_number},
        "statuses": [
            {
                "statusReference": status_ids[str(s["name"])],
                **({"properties": _status_node_properties(s)} if s.get("properties") else {}),
            }
            for s in statuses
        ]
        + preserve_nodes,
        "transitions": _workflow_payload_transitions(
            transitions, status_ids, resolved_restrict, initial=initial, op_name="update_workflow"
        ),
    }
    for preserved in preserve_transitions:
        if isinstance(preserved, dict):
            workflow_payload["transitions"].append(dict(preserved))
    response = await dialect.update_workflows(statuses=status_payload, workflows=[workflow_payload])
    task_id = response.get("taskId") if isinstance(response, dict) else None
    if task_id:
        await _await_workflow_task(dialect, await dialect.get_task(str(task_id)), f"workflow {name!r} update")
    _mapping_from_response(ctx, alias, response, name_hint=name)
    _reference_resolution_updates(ctx, alias, status_ids, response)
    return ctx.state.workflows[alias].id


async def _guard_transition_changes(
    dialect: Any,
    live: Any,
    *,
    workflow_name: str,
    resolved_restrict: Mapping[str, dict[str, Any] | None],
    declared_transition_names: set[str],
    project_id: str | None = None,
) -> None:
    """Op-time transition lockout guard for workflow updates.

    Simulates the declared transition set against the live one via
    ``stint.lockout.lost_transitions``. Group/account holders are always
    verifiable; role ids (the account's project-role memberships) and
    permission keys (``GET /mypermissions``) are verifiable only with
    ``project_id`` — scheme-switch ops supply it, bare workflow updates
    degrade to group/account verification (documented conservative
    direction: unprovable holders never produce a violation)."""
    from stint.lockout import lost_transitions

    account_id = await dialect.my_account_id()
    account_groups = await dialect.user_groups(account_id)
    group_ids = await dialect.resolve_group_ids(sorted(account_groups)) if account_groups else {}
    role_ids: set[str] = set()
    held_permissions: set[str] = set()
    if project_id is not None:
        memberships = await dialect.project_role_memberships(project_id, account_id)
        global_roles = await dialect.global_project_role_ids()
        role_ids = held_role_ids(memberships, global_roles)
        permission_keys = sorted(
            {
                key.strip()
                for params in list(resolved_restrict.values())
                for key in str((params or {}).get("permissionKeys", "")).split(",")
                if key.strip()
            }
        )
        if permission_keys:
            have = await dialect.my_project_permissions(project_id, permission_keys)
            held_permissions = {key for key, ok in have.items() if ok}
    before: dict[str, dict[str, str] | None] = {}
    for t in live.transitions:
        before[f"{workflow_name}:{t.name}"] = restrict_rule_parameters(t.conditions)
    after: dict[str, dict[str, str] | None] = dict(before)
    # The INITIAL Create transition is always preserved.
    for name, params in resolved_restrict.items():
        key = f"{workflow_name}:{name}"
        after[key] = dict(params) if params is not None else None
    # Undeclared live transitions ride along in the payload unchanged.
    for t in live.transitions:
        key = f"{workflow_name}:{t.name}"
        if t.name not in declared_transition_names:
            after[key] = before.get(key)
    lost = lost_transitions(
        before,
        after,
        account_id=account_id,
        account_role_ids=role_ids,
        account_group_ids=set(group_ids.values()),
        held_permission_keys=held_permissions,
    )
    if lost:
        raise MigrationError(
            f"update_workflow: the authenticated account would lose the ability to use "
            f"transition(s) {sorted(lost)} on workflow {workflow_name!r}. Pass "
            f"allow_lockout=True to force it."
        )


async def delete_workflow(*, alias: str) -> None:
    """Delete a workflow by id. Idempotent: no-op when absent from state.
    Jira refuses for active/system/scheme-associated workflows — the
    emitted order deletes schemes (and unbinds projects) first."""
    ctx = get_context()
    mapping = ctx.state.workflows.get(alias)
    if mapping is None:
        return
    try:
        await ctx.engine.dialect.delete_workflow(mapping.id)
    except NotFoundError:
        pass
    del ctx.state.workflows[alias]
    ctx.persist()


async def create_workflow_scheme(
    *,
    alias: str,
    name: str,
    description: str = "",
    default_workflow: str,
    mappings: Iterable[Mapping[str, str]],
) -> str:
    """Create a workflow scheme (``POST /workflowscheme``) and register its
    alias→id mapping. ``mappings`` entries: dict(issuetype=<alias>,
    workflow=<alias>) — aliases resolve against the state file (the
    classic scheme APIs talk Jira issuetype ids and workflow names)."""
    ctx = get_context()
    _require_alias(alias, "create_workflow_scheme")
    existing = _existing_id_or_none(ctx.state.workflow_schemes, alias)
    if existing is not None:
        return existing
    dialect = ctx.engine.dialect
    if _pending_marker(ctx.state, "workflow_scheme", alias) is not None:
        adopted = await dialect.find_workflow_scheme_id_by_name(name)
        if adopted is not None:
            # The POST landed and persist failed. Record what Jira actually has.
            live = await dialect.get_workflow_scheme(adopted)
            live_mappings, live_default = _scheme_aliases_from_live(ctx, live)
            _clear_pending(ctx.state, "workflow_scheme", alias)
            _record_workflow_scheme_mapping(ctx, alias, adopted, live_mappings, default_workflow=live_default)
            return adopted
    else:
        _write_pending(ctx.state, ctx.persist, "workflow_scheme", alias, name)
    issue_type_mappings = {
        _require_existing("create_workflow_scheme", m["issuetype"], ctx.state.issuetypes).id: (
            _require_existing("create_workflow_scheme", m["workflow"], ctx.state.workflows).name
        )
        for m in mappings
    }
    default_workflow_name = _require_existing("create_workflow_scheme", default_workflow, ctx.state.workflows).name
    scheme_id = await dialect.create_workflow_scheme(
        name=name,
        description=description,
        default_workflow=default_workflow_name,
        issue_type_mappings=issue_type_mappings,
    )
    _clear_pending(ctx.state, "workflow_scheme", alias)
    _record_workflow_scheme_mapping(ctx, alias, scheme_id, mappings, default_workflow=default_workflow)
    return scheme_id


def _scheme_aliases_from_live(ctx: Any, live: Any) -> tuple[list[dict[str, str]], str]:
    """Translate a reflected scheme into issuetype/workflow aliases in state.

    Live mappings whose issuetype id or workflow name is not yet in state
    are omitted; a later stamp or autogenerate can fill them."""
    id_to_it = {mapping.id: alias for alias, mapping in ctx.state.issuetypes.items()}
    name_to_wf = {mapping.name.casefold(): alias for alias, mapping in ctx.state.workflows.items() if mapping.name}
    mappings: list[dict[str, str]] = []
    for issue_type_id, workflow_name in (getattr(live, "mappings", None) or {}).items():
        it_alias = id_to_it.get(str(issue_type_id))
        wf_alias = name_to_wf.get(str(workflow_name).casefold())
        if it_alias is not None and wf_alias is not None:
            mappings.append({"issuetype": it_alias, "workflow": wf_alias})
    default_name = str(getattr(live, "default_workflow", "") or "")
    default_alias = name_to_wf.get(default_name.casefold(), "") if default_name else ""
    return mappings, default_alias


def _record_workflow_scheme_mapping(
    ctx: Any,
    alias: str,
    scheme_id: str,
    mappings: Iterable[Mapping[str, str]],
    *,
    default_workflow: str = "",
) -> None:
    from stint.state.file import WorkflowSchemeMapping

    mapping = ctx.state.workflow_schemes.get(alias)
    if mapping is None:
        mapping = WorkflowSchemeMapping(id=scheme_id)
        ctx.state.workflow_schemes[alias] = mapping
    mapping.id = scheme_id
    if default_workflow:
        mapping.default_workflow = default_workflow
    for m in mappings:
        it_alias = str(m["issuetype"])
        wf_alias = str(m["workflow"])
        wf = ctx.state.workflows.get(wf_alias)
        it = ctx.state.issuetypes.get(it_alias)
        if wf is not None:
            mapping.workflows[wf_alias] = wf.id
        if it is not None:
            mapping.issue_type_ids[it_alias] = it.id
        mapping.mappings[it_alias] = wf_alias
    ctx.persist()


async def adopt_workflow_scheme(*, alias: str, name: str, mappings: Iterable[Mapping[str, str]] = ()) -> str:
    """Record an existing workflow scheme into state without rewriting it.

    Adoption is non-destructive: default/mapping drift is reported by
    ``engine.check`` and corrected only by an explicitly generated
    UpdateWorkflowScheme."""
    ctx = get_context()
    _require_alias(alias, "adopt_workflow_scheme")
    existing = _existing_id_or_none(ctx.state.workflow_schemes, alias)
    if existing is not None:
        return existing
    dialect = ctx.engine.dialect
    scheme_id = await dialect.find_workflow_scheme_id_by_name(name)
    if scheme_id is None:
        raise ConfigurationError(f"adopt_workflow_scheme: no workflow scheme named {name!r} exists in Jira.")
    _record_workflow_scheme_mapping(ctx, alias, scheme_id, mappings)
    return scheme_id


async def update_workflow_scheme(
    *,
    alias: str,
    name: str | None = None,
    description: str | None = None,
    default_workflow: str | None = None,
    mappings: Iterable[Mapping[str, str]] | None = None,
) -> None:
    """Update a workflow scheme's declared content
    (``PUT /workflowscheme/{id}``). Only changed fields are sent; a full
    ``mappings`` set replaces ``issueTypeMappings``. Idempotent re-runs
    resolve everything against state."""
    ctx = get_context()
    mapping = _require_existing("update_workflow_scheme", alias, ctx.state.workflow_schemes)
    dialect = ctx.engine.dialect
    body: dict[str, Any] = {}
    if name is not None:
        body["name"] = name
    if description is not None:
        body["description"] = description
    if default_workflow is not None:
        body["defaultWorkflow"] = _require_existing(
            "update_workflow_scheme", default_workflow, ctx.state.workflows
        ).name
    if mappings is not None:
        body["issueTypeMappings"] = {
            _require_existing("update_workflow_scheme", m["issuetype"], ctx.state.issuetypes).id: (
                _require_existing("update_workflow_scheme", m["workflow"], ctx.state.workflows).name
            )
            for m in mappings
        }
    if not body:
        return
    await dialect.update_workflow_scheme(mapping.id, **body)
    if mappings is not None:
        _record_workflow_scheme_mapping(ctx, alias, mapping.id, mappings, default_workflow=default_workflow or "")
    elif default_workflow is not None:
        mapping.default_workflow = default_workflow
        ctx.persist()


async def delete_workflow_scheme(*, alias: str) -> None:
    """Delete a workflow scheme. Idempotent: no-op when absent from state;
    Jira refuses while a project uses it (the emitted order unbinds
    projects first)."""
    ctx = get_context()
    mapping = ctx.state.workflow_schemes.get(alias)
    if mapping is None:
        return
    try:
        await ctx.engine.dialect.delete_workflow_scheme(mapping.id)
    except NotFoundError:
        pass
    del ctx.state.workflow_schemes[alias]
    ctx.persist()


async def set_project_workflow_scheme(
    *,
    project_alias: str,
    scheme_alias: str,
    live: bool,
    status_mappings: Mapping[str, str] | None = None,
    allow_lockout: bool = False,
) -> None:
    """Bind (``live=False``, empty projects: sync ``PUT
    /workflowscheme/project``) or switch (``live=True``: async ``POST
    /workflowscheme/project/switch`` with task polling) a project's
    workflow scheme.

    Never guesses a mapping: for live projects the op reads Jira's
    required-mappings API first. Statuses that would be stranded under the
    target scheme require an explicit ``status_mappings`` entry
    (``{"Old Status": "New Status"}``) — without one the op raises and
    lists exactly what it needs, before any write happens.

    Transition lockout guard (live projects): compares the transitions the
    authenticated account can use today (old scheme's workflows, judged
    from restrict holders vs its memberships, groups and permissions)
    against the target scheme's, and refuses when one would be lost,
    unless ``allow_lockout`` is passed."""
    ctx = get_context()
    project = _require_existing("set_project_workflow_scheme", project_alias, ctx.state.projects)
    _refuse_tmp(project, project_alias, "set_project_workflow_scheme", ctx.state.jira_url)
    scheme = _require_existing("set_project_workflow_scheme", scheme_alias, ctx.state.workflow_schemes)
    dialect = ctx.engine.dialect
    if not live:
        await dialect.associate_workflow_scheme(project_id=project.id, scheme_id=scheme.id)
        project.workflow_scheme_id = scheme.id
        ctx.persist()
        return

    # ── live project: required-mapping discovery ────────────────────
    workflows_for_issue_types: list[dict[str, Any]] = []
    for it_alias, wf_alias in scheme.mappings.items():
        it_id = scheme.issue_type_ids.get(it_alias)
        # scheme.workflows maps alias → workflow id. state.workflows is
        # keyed by alias, so the lookup uses the alias the mapping stores.
        wf_state = ctx.state.workflows.get(wf_alias)
        if it_id is None or wf_state is None:
            continue
        workflows_for_issue_types.append({"workflowId": wf_state.id, "issueTypeIds": [it_id]})
    default_wf_state = ctx.state.workflows.get(scheme.default_workflow) if scheme.default_workflow else None
    required = await dialect.get_required_scheme_mappings(
        scheme_id=scheme.id,
        workflows_for_issue_types=workflows_for_issue_types,
        default_workflow_id=default_wf_state.id if default_wf_state is not None else None,
    )
    required_rows = required.get("statusMappingsByIssueTypes") or []
    needing = {
        str(row.get("issueTypeId", "")): [str(sid) for sid in (row.get("statusIds") or [])]
        for row in required_rows
        if isinstance(row, dict) and row.get("statusIds")
    }
    mappings = dict(status_mappings or {})
    new_status_ids: dict[str, str] = {}
    for wf_alias in scheme.workflows:
        wf_state = ctx.state.workflows.get(wf_alias)
        if wf_state is not None:
            new_status_ids.update(wf_state.status_ids)
    old_names = sorted(mappings)
    old_ids = await dialect.resolve_status_ids(old_names) if old_names else {}
    unresolved = [n for n in old_names if not old_ids.get(n)]
    if unresolved:
        raise ConfigurationError(
            f"set_project_workflow_scheme: status_mappings key(s) {unresolved} do not "
            f"resolve to a status in Jira (GET /statuses/byNames, global scope)."
        )
    override_rows: list[dict[str, Any]] = []
    missing: list[str] = []
    for it_id, status_ids in needing.items():
        rows = []
        for old_status_id in status_ids:
            matched = [old_name for old_name, old_id in old_ids.items() if old_id == old_status_id]
            if not matched or matched[0] not in mappings:
                missing.append(matched[0] if matched else old_status_id)
                continue
            new_name = mappings[matched[0]]
            new_status_id = new_status_ids.get(new_name)
            if not new_status_id:
                missing.append(f"{old_status_id}->{new_name}")
                continue
            rows.append({"oldStatusId": old_status_id, "newStatusId": new_status_id})
        if rows:
            override_rows.append({"issueTypeId": it_id, "statusMappings": rows})
    if missing:
        raise ConfigurationError(
            f"set_project_workflow_scheme: switching project {project_alias!r} to scheme "
            f"{scheme_alias!r} would strand issues in status(es) that the target scheme "
            f"does not have: {sorted(set(missing))}. Add explicit status_mappings entries "
            f'({{"<old status name>": "<new status name>"}}) to the migration before '
            f"applying — stint never guesses a mapping."
        )
    if not allow_lockout:
        current_scheme_id = project.workflow_scheme_id
        if not current_scheme_id:
            # Stamped and older state files can omit the bound scheme.
            # Read it live so the lockout guard still compares transitions.
            current_scheme_id = await dialect.read_project_workflow_scheme_id(project.id)
        if not current_scheme_id:
            raise MigrationError(
                f"set_project_workflow_scheme: project {project_alias!r} has no recorded "
                f"workflow scheme, and Jira did not report one. The lockout guard cannot "
                f"compare transitions. Pass allow_lockout=True to force the switch."
            )
        await _guard_project_scheme_switch(
            dialect,
            project_id=project.id,
            current_scheme_id=current_scheme_id,
            target_scheme_id=scheme.id,
        )
    task = await dialect.switch_project_workflow_scheme(
        project_id=project.id,
        target_scheme_id=scheme.id,
        mappings_by_issue_type_override=override_rows or None,
    )
    await _await_workflow_task(dialect, task, f"workflow-scheme switch for project {project_alias!r}")
    project.workflow_scheme_id = scheme.id
    ctx.persist()


async def _guard_project_scheme_switch(
    dialect: Any,
    *,
    project_id: str,
    current_scheme_id: str,
    target_scheme_id: str,
) -> None:
    """Transition lockout guard for scheme switches (full verification).

    Reads the current and target schemes' workflows live, extracts every
    transition's restrict parameters, and evaluates which transitions the
    authenticated account provably loses (roles via its project
    memberships, groups via group-id resolution, permissions via
    ``GET /mypermissions``). Raises listing the lost transitions."""
    from stint.lockout import lost_transitions

    account_id = await dialect.my_account_id()
    account_groups = await dialect.user_groups(account_id)
    group_ids = await dialect.resolve_group_ids(sorted(account_groups)) if account_groups else {}
    memberships = await dialect.project_role_memberships(project_id, account_id)
    global_roles = await dialect.global_project_role_ids()
    role_ids = held_role_ids(memberships, global_roles)
    before_params, before_keys = await _scheme_transition_parameters(dialect, current_scheme_id)
    after_params, after_keys = await _scheme_transition_parameters(dialect, target_scheme_id)
    permission_keys = sorted(before_keys | after_keys)
    held: set[str] = set()
    if permission_keys:
        have = await dialect.my_project_permissions(project_id, permission_keys)
        held = {key for key, ok in have.items() if ok}
    lost = lost_transitions(
        before_params,
        after_params,
        account_id=account_id,
        account_role_ids=role_ids,
        account_group_ids=set(group_ids.values()),
        held_permission_keys=held,
    )
    if lost:
        raise MigrationError(
            f"set_project_workflow_scheme: switching the scheme of project {project_id} "
            f"would take away the authenticated account's ability to use transition(s) "
            f"{sorted(lost)}. Pass allow_lockout=True to force it."
        )


async def _scheme_transition_parameters(
    dialect: Any,
    scheme_id: str,
) -> tuple[dict[str, dict[str, str] | None], set[str]]:
    """Restrict parameters (and the union of permission keys involved) for
    every transition of every workflow referenced by a scheme."""
    from stint.lockout import restrict_rule_parameters

    params_by_key: dict[str, dict[str, str] | None] = {}
    permission_keys: set[str] = set()
    if not scheme_id:
        return params_by_key, permission_keys
    scheme = await dialect.get_workflow_scheme(scheme_id)
    workflow_names = {scheme.default_workflow} | set(scheme.mappings.values())
    workflow_names.discard("")
    for wf_name in sorted(workflow_names):
        workflow = await dialect.read_workflow_by_name(wf_name)
        if workflow is None:
            continue
        for t in workflow.transitions:
            params = restrict_rule_parameters(t.conditions)
            params_by_key[f"{wf_name}:{t.name}"] = params
            if params:
                permission_keys.update(k.strip() for k in str(params.get("permissionKeys", "")).split(",") if k.strip())
    return params_by_key, permission_keys


# ── Automation rules (rule-management API, api.atlassian.com) ────────


async def create_automation_rule(
    *,
    alias: str,
    name: str,
    description: str = "",
    payload: Mapping[str, Any],
    scope_projects: Iterable[str] = (),
    refs: Iterable[Mapping[str, str]] = (),
    enabled: bool = True,
    is_guard: bool = False,
    allowed_writers: Iterable[Mapping[str, str]] = (),
    actor: str | None = None,
    allow_lockout: bool = False,
) -> str:
    """Create one automation rule (``POST rule``) and register its
    alias→uuid mapping.

    The create payload must be complete: the rule-management API answers
    its generic "could not be parsed" 400 when any of ``actor``,
    ``authorAccountId``, ``components``, or ``ruleScopeARIs`` is missing
    (measured live). stint therefore resolves and sends the full shape:

    - ``uuid``: minted client-side, RFC 9562 UUIDv7 (create rejects an
      omitted or non-V7 uuid).
    - ``actor``: the declared ``actor=User('...')``, else Jira's
      "Automation for Jira" app account (found by ``accountType == "app"``
      + display name, never by an id prefix).
    - ``authorAccountId``: the authenticated account.
    - ``ruleScopeARIs``: the bound projects' ARIs (site ARI when the
      scheme has none), resolved from state after the project creates.

    ``scope_projects`` entries are project keys. ``refs`` entries are
    ``dict(ref=..., kind=..., value=...)`` triples in declared form —
    resolved at apply time and recorded in state so re-runs stay
    idempotent. The declaration's ``name``, ``description``, ``enabled``,
    and ``actor`` win over the payload's.

    Guards (``is_guard=True``) enforce the never-fight-the-service rule
    first: the declared rule actor must be one of the ``allowed_writers``
    (the guard would revert writes made as its own actor), and the
    authenticated account must be exempt too — the operator is usually
    the service token, but an admin applying on the service's behalf
    passes ``allow_lockout=True``, which records the choice on the rule's
    state mapping so ``engine.check`` stops flagging the operator's
    exclusion as drift.

    Plan-time permission probe: the cheapest rule-management read answers
    403 when the account cannot manage rules; stint stops before writing
    anything.
    """
    ctx = get_context()
    return await _automation_create_core(
        ctx.engine.dialect,
        ctx.state,
        ctx.persist,
        alias=alias,
        name=name,
        description=description,
        payload=payload,
        scope_projects=scope_projects,
        refs=refs,
        enabled=enabled,
        is_guard=is_guard,
        allowed_writers=allowed_writers,
        actor=actor,
        allow_lockout=allow_lockout,
    )


async def _automation_create_core(
    dialect: Any,
    state: Any,
    persist: Any,
    *,
    alias: str,
    name: str,
    description: str = "",
    payload: Mapping[str, Any],
    scope_projects: Iterable[str] = (),
    refs: Iterable[Mapping[str, str]] = (),
    enabled: bool = True,
    is_guard: bool = False,
    allowed_writers: Iterable[Mapping[str, str]] = (),
    actor: str | None = None,
    allow_lockout: bool = False,
    tmp_fields: Mapping[str, str] | None = None,
) -> str:
    """The create body, context-free: shared with the team-managed apply
    path (which has no ``MigrationContext``). ``tmp_fields`` is the
    team-managed project's alias→fieldId map, consulted for field refs
    when the shared custom-field mapping has no entry."""
    _require_alias(alias, "create_automation_rule")
    existing = _existing_id_or_none(state.automation_rules, alias)
    if existing is not None:
        return existing
    await dialect.probe_rule_management()
    marker = _pending_marker(state, "automation_rule", alias)
    if marker is not None:
        live_uuid = await _resume_automation_uuid(dialect, marker, name)
        if live_uuid is not None:
            # The POST landed and persist failed. Record the live rule.
            state.automation_rules[alias] = AutomationRuleMapping(id=live_uuid, name=name)
            _clear_pending(state, "automation_rule", alias)
            persist()
            return live_uuid
    # Callers may pass generators. Materialize once so the guard check,
    # scope resolution, and state record all see the same projects and refs.
    scope_projects = tuple(scope_projects)
    refs = tuple(refs)
    allowed_writers = tuple(allowed_writers)
    writer_specs = [(str(w["kind"]), str(w["value"])) for w in allowed_writers]
    if is_guard:
        await _guard_allowed_writer_check(
            dialect,
            alias,
            writer_specs,
            scope_projects=scope_projects,
            state=state,
            allow_lockout=allow_lockout,
            actor=actor,
        )
    resolved = await _resolve_automation_refs(
        dialect, state, refs, op_name="create_automation_rule", tmp_fields=tmp_fields
    )
    rule_payload = substitute_refs(json.loads(json.dumps(dict(payload))), resolved)
    _check_unresolved(alias, rule_payload)
    scope_apis = await _scope_apis_for_keys(dialect, state, persist, scope_projects, op_name="create_automation_rule")
    if marker is not None:
        rule_uuid_for_create = marker.token or mint_rule_uuid()
        if not marker.token:
            marker.token = rule_uuid_for_create
            persist()
    else:
        rule_uuid_for_create = mint_rule_uuid()
        _write_pending(state, persist, "automation_rule", alias, name, token=rule_uuid_for_create)
    rule_payload = complete_rule_payload(
        rule_payload,
        uuid=rule_uuid_for_create,
        name=name,
        description=description,
        state="ENABLED" if enabled else "DISABLED",
        author_account_id=await dialect.my_account_id(),
        actor_account_id=await _automation_actor_id(dialect, actor),
        scope_apis=scope_apis,
    )
    rule_uuid = await dialect.create_rule(rule_payload)
    state.automation_rules[alias] = AutomationRuleMapping(
        id=rule_uuid,
        name=name,
        enabled=enabled,
        scope_projects=list(scope_projects),
        refs=dict(resolved_by_ref(refs, resolved)),
        allow_lockout=allow_lockout if is_guard else False,
    )
    _clear_pending(state, "automation_rule", alias)
    persist()
    return rule_uuid


async def adopt_automation_rule(*, alias: str, name: str) -> str:
    """Record an existing rule into state without rewriting it.

    Matches by exact (case-insensitive) name from the rule-summary listing;
    the uuid is recorded so later diffs compare payloads by uuid. Adoption
    is non-destructive: hand-built trigger/condition/action content stays
    until a declared change updates it."""
    ctx = get_context()
    _require_alias(alias, "adopt_automation_rule")
    existing = _existing_id_or_none(ctx.state.automation_rules, alias)
    if existing is not None:
        return existing
    dialect = ctx.engine.dialect
    uuid = await dialect.find_rule_uuid_by_name(name)
    if uuid is None:
        raise ConfigurationError(f"adopt_automation_rule: no rule named {name!r} exists in Jira.")
    ctx.state.automation_rules[alias] = AutomationRuleMapping(id=uuid, name=name)
    ctx.persist()
    return uuid


async def update_automation_rule(
    *,
    alias: str,
    name: str,
    description: str = "",
    payload: Mapping[str, Any],
    scope_projects: Iterable[str] = (),
    refs: Iterable[Mapping[str, str]] = (),
    enabled: bool = True,
    is_guard: bool = False,
    allowed_writers: Iterable[Mapping[str, str]] = (),
    actor: str | None = None,
    allow_lockout: bool = False,
) -> str:
    """Replace a rule's declared content (``PUT rule/{uuid}``).

    The PUT body is the full declared payload with refs resolved — Jira
    replaces the rule's components (new ones created, removed ones
    deleted). The mandatory create fields (actor, authorAccountId,
    ruleScopeARIs, uuid) are re-sent: the update payload has the same
    shape. Same guard enforcement and permission probe as creation."""
    ctx = get_context()
    return await _automation_update_core(
        ctx.engine.dialect,
        ctx.state,
        ctx.persist,
        alias=alias,
        name=name,
        description=description,
        payload=payload,
        scope_projects=scope_projects,
        refs=refs,
        enabled=enabled,
        is_guard=is_guard,
        allowed_writers=allowed_writers,
        actor=actor,
        allow_lockout=allow_lockout,
    )


async def _automation_update_core(
    dialect: Any,
    state: Any,
    persist: Any,
    *,
    alias: str,
    name: str,
    description: str = "",
    payload: Mapping[str, Any],
    scope_projects: Iterable[str] = (),
    refs: Iterable[Mapping[str, str]] = (),
    enabled: bool = True,
    is_guard: bool = False,
    allowed_writers: Iterable[Mapping[str, str]] = (),
    actor: str | None = None,
    allow_lockout: bool = False,
    tmp_fields: Mapping[str, str] | None = None,
) -> str:
    """The update body, context-free: shared with the team-managed apply path."""
    mapping = _require_existing("update_automation_rule", alias, state.automation_rules)
    await dialect.probe_rule_management()
    # Same generator hazard as create: the guard check would otherwise
    # consume scope_projects and the PUT would send the site ARI.
    scope_projects = tuple(scope_projects)
    refs = tuple(refs)
    allowed_writers = tuple(allowed_writers)
    writer_specs = [(str(w["kind"]), str(w["value"])) for w in allowed_writers]
    if is_guard:
        await _guard_allowed_writer_check(
            dialect,
            alias,
            writer_specs,
            scope_projects=scope_projects,
            state=state,
            allow_lockout=allow_lockout,
            actor=actor,
        )
    resolved = await _resolve_automation_refs(
        dialect, state, refs, op_name="update_automation_rule", tmp_fields=tmp_fields
    )
    rule_payload = substitute_refs(json.loads(json.dumps(dict(payload))), resolved)
    _check_unresolved(alias, rule_payload)
    scope_apis = await _scope_apis_for_keys(dialect, state, persist, scope_projects, op_name="update_automation_rule")
    rule_payload = complete_rule_payload(
        rule_payload,
        uuid=mapping.id,
        name=name,
        description=description,
        state="ENABLED" if enabled else "DISABLED",
        author_account_id=await dialect.my_account_id(),
        actor_account_id=await _automation_actor_id(dialect, actor),
        scope_apis=scope_apis,
    )
    await dialect.update_rule(mapping.id, rule_payload)
    mapping.name = name
    mapping.enabled = enabled
    mapping.scope_projects = list(scope_projects)
    mapping.refs = dict(resolved_by_ref(refs, resolved))
    if is_guard:
        # State mirrors the last apply: an update without --allow-lockout
        # clears the recorded exemption (its operator check re-ran to get
        # here), one with the flag re-records it.
        mapping.allow_lockout = allow_lockout
    persist()
    return mapping.id


async def _automation_actor_id(dialect: Any, actor: str | None) -> str:
    """The rule actor's accountId: the declared User, else Jira's
    "Automation for Jira" app account."""
    if actor:
        return await dialect.resolve_user(actor)
    return await dialect.find_automation_actor_id()


async def _scope_apis_for_keys(
    dialect: Any,
    state: Any,
    persist: Any,
    scope_projects: Iterable[str],
    *,
    op_name: str,
) -> list[str]:
    """Project keys → ruleScopeARIs. An empty scope produces the site ARI
    (a global rule): ``ari:cloud:jira::site/<cloudId>``. The cloudId is
    resolved once and kept in state."""
    keys = list(scope_projects)
    cloud_id = state.cloud_id or await dialect.get_cloud_id()
    if state.cloud_id != cloud_id:
        state.cloud_id = cloud_id
        persist()
    if not keys:
        return [f"ari:cloud:jira::site/{cloud_id}"]
    missing = [key for key in keys if key not in state.projects]
    if missing:
        raise ConfigurationError(
            f"{op_name}: project key(s) {missing} are not in state — the rule's scope "
            f"cannot resolve. Create the projects first (phase order guarantees this) "
            f"or fix the scheme binding."
        )
    return [f"ari:cloud:jira:{cloud_id}:project/{state.projects[key].id}" for key in keys]


async def set_automation_rule_state(*, alias: str, enabled: bool) -> None:
    """Enable or disable a rule (``PUT rule/{uuid}/state``). Idempotent."""
    ctx = get_context()
    mapping = _require_existing("set_automation_rule_state", alias, ctx.state.automation_rules)
    dialect = ctx.engine.dialect
    await dialect.probe_rule_management()
    await dialect.set_rule_state(mapping.id, enabled=enabled)
    mapping.enabled = enabled
    ctx.persist()


async def set_automation_rule_scope(*, alias: str, scope_projects: Iterable[str]) -> None:
    """Pin a rule's project scope (``PUT rule/{uuid}/rule-scope``) to the
    scheme's bound projects: one multi-project scope, never copies.

    Project ARIs resolve from the state file's project ids and the tenant's
    cloudId (resolved once via ``GET /_edge/tenant_info`` and kept in
    state). Idempotent."""
    ctx = get_context()
    mapping = _require_existing("set_automation_rule_scope", alias, ctx.state.automation_rules)
    dialect = ctx.engine.dialect
    await dialect.probe_rule_management()
    scope_projects = tuple(scope_projects)
    apis = await _scope_apis_for_keys(
        dialect, ctx.state, ctx.persist, scope_projects, op_name="set_automation_rule_scope"
    )
    await dialect.set_rule_scope(mapping.id, apis)
    mapping.scope_projects = list(scope_projects)
    ctx.persist()


async def delete_automation_rule(*, alias: str) -> None:
    """Delete an automation rule. Idempotent: no-op when absent from state.

    The API refuses enabled rules, so the op disables first, then deletes;
    deleting an already-deleted rule (404) counts as done."""
    ctx = get_context()
    await _automation_delete_core(ctx.engine.dialect, ctx.state, ctx.persist, alias)


async def _automation_delete_core(dialect: Any, state: Any, persist: Any, alias: str) -> None:
    """The delete body, context-free: shared with the team-managed apply path."""
    mapping = state.automation_rules.get(alias)
    if mapping is None:
        return
    await dialect.probe_rule_management()
    try:
        await dialect.set_rule_state(mapping.id, enabled=False)
        await dialect.delete_rule(mapping.id)
    except NotFoundError:
        pass
    del state.automation_rules[alias]
    persist()


async def _guard_account_exempt(
    dialect: Any,
    account_id: str,
    writer_specs: list[tuple[str, str]],
    *,
    scope_projects: Iterable[str] = (),
    state: Any = None,
) -> bool:
    """Is this account exempt from the guard's condition (an allowed writer)?

    The same allow-list semantics as the lockout guard and
    ``allowed_writer_checker``: direct accountIds, group membership, and
    (roles) project memberships once the bound project's id is known.
    ProjectRole entries are checked against the bound project's id
    resolved from state (a guard's scope is its scheme's bound projects;
    the ids exist there by the time a rule op runs). When no project id
    is resolvable yet, the role entries cannot be verified — they never
    exempt, so the conservative direction always protects the service.
    """
    for kind, declared in writer_specs:
        if kind == "user":
            value = await dialect.resolve_user(declared) if "@" in declared else declared
            if value == account_id:
                return True
    account_groups = await dialect.user_groups(account_id)
    for kind, declared in writer_specs:
        if kind == "group" and declared in account_groups:
            return True
    role_names = [declared for kind, declared in writer_specs if kind == "role"]
    if role_names and state is not None:
        for key in scope_projects:
            mapping = state.projects.get(key) if hasattr(state, "projects") else None
            if mapping is not None and getattr(mapping, "id", ""):
                memberships = await dialect.project_role_memberships(mapping.id, account_id)
                held = {name.casefold() for name in memberships}
                if held & {name.casefold() for name in role_names}:
                    return True
                break  # the first resolvable bound project is authoritative
    return False


async def _guard_allowed_writer_check(
    dialect: Any,
    rule_alias: str,
    writer_specs: list[tuple[str, str]],
    *,
    allow_lockout: bool,
    scope_projects: Iterable[str] = (),
    state: Any = None,
    actor: str | None = None,
) -> None:
    """Refuse a guard that would fight the identities it must protect.

    Two checks, both skipped by ``allow_lockout`` (the escape hatch for
    everything):

    - **The declared actor is an allowed writer** (the never-fight-the-
      service invariant): the guard reverts writes its own actor makes —
      when the schema shares that actor with other automation, those
      writes get reverted. A fresh MigrationError.
    - **The authenticated account** — the historical operator lockout
      check. The operator is NOT assumed to be the service: an admin
      managing rules on the service's behalf is a real setup, and an
      operator's own edits being reverted is by design. So the check is
      advisory in direction: without ``--allow-lockout`` it still errors
      (the common case is the same token applying and writing at
      runtime), but passing the flag once records the choice on the
      rule's state mapping, and ``engine.check`` then reports the
      operator's exclusion as an info instead of drift.

    The recorded choice lives only in state (``AutomationRuleMapping
    .allow_lockout``); re-applying without the flag re-runs this check
    and re-records the flag, so state always mirrors the last apply.
    """
    if allow_lockout:
        return
    if actor:
        actor_id = await dialect.resolve_user(actor)
        if not await _guard_account_exempt(dialect, actor_id, writer_specs, scope_projects=scope_projects, state=state):
            raise MigrationError(
                f"ControlFieldGuard {rule_alias!r}: the rule's actor ({actor_id}) is not "
                f"among the guard's allowed writers {writer_specs} — the guard would "
                f"revert writes made as its own actor. Add the actor to allowed_writers, "
                f"or pass allow_lockout=True to force it."
            )
    account_id = await dialect.my_account_id()
    if await _guard_account_exempt(dialect, account_id, writer_specs, scope_projects=scope_projects, state=state):
        return
    role_names = [declared for kind, declared in writer_specs if kind == "role"]
    if role_names:
        raise MigrationError(
            f"ControlFieldGuard {rule_alias!r}: the authenticated account ({account_id}) is not "
            f"among the guard's allowed writers {writer_specs}. If this account also writes "
            f"the guarded fields at runtime, the guard would revert its own writes — add it "
            f"as a User in allowed_writers, or pass allow_lockout=True when an admin manages "
            f"the guard on the service's behalf (the choice is recorded in state, so later "
            f"applies and check runs stop flagging it). (ProjectRole entries only exempt "
            f"the account when its membership in that role on the bound project is "
            f"verifiable — no bound project id was resolvable here.)"
        )
    raise MigrationError(
        f"ControlFieldGuard {rule_alias!r}: the authenticated account ({account_id}) is not "
        f"among the guard's allowed writers {writer_specs}. If this account also writes "
        f"the guarded fields at runtime, the guard would revert its own writes — add it "
        f"as a User in allowed_writers, or pass allow_lockout=True when an admin manages "
        f"the guard on the service's behalf (the choice is recorded in state, so later "
        f"applies and check runs stop flagging it)."
    )


async def _resolve_automation_refs(
    dialect: Any,
    state: Any,
    refs: Iterable[Mapping[str, str]],
    *,
    op_name: str,
    tmp_fields: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Declared refs → placeholder → resolved value, at apply time.

    Custom-field aliases resolve through state (the field may be created in
    this same migration; ``tmp_fields`` — a team-managed project's
    alias→fieldId map — is consulted when the shared mapping has no entry);
    system field names normalize ("Priority" → "priority"); roles/groups
    resolve to ids and users to accountIds like the restrict-rule holders
    do. Unknown references fail with the offending name — the payload is
    never written half-resolved.
    """
    out: dict[str, str] = {}
    for spec in refs:
        ref_name = str(spec.get("ref", ""))
        kind = str(spec.get("kind", ""))
        declared = str(spec.get("value", ""))
        if not ref_name or kind not in ("field", "system", "role", "group", "user"):
            raise ConfigurationError(f"{op_name}: invalid ref spec {dict(spec)!r}")
        placeholder = ref_placeholder(kind, ref_name)
        if kind == "field":
            field_mapping = state.custom_fields.get(declared)
            if field_mapping is not None:
                out[placeholder] = field_mapping.id
            elif tmp_fields is not None and declared in tmp_fields:
                out[placeholder] = tmp_fields[declared]
            else:
                raise ConfigurationError(
                    f"{op_name}: ref {ref_name!r} -> custom field alias {declared!r} is not "
                    f"in state; declare the field (and create it) first."
                )
        elif kind == "system":
            out[placeholder] = declared
        elif kind == "role":
            roles = await dialect.global_project_role_ids()
            role_id = role_named(roles, declared)
            if role_id is None:
                raise ConfigurationError(
                    f"{op_name}: ref {ref_name!r} -> project role {declared!r} does not exist in Jira."
                )
            out[placeholder] = role_id
        elif kind == "group":
            group_ids = await dialect.resolve_group_ids([declared])
            group_id = group_ids.get(declared)
            if group_id is None:
                raise ConfigurationError(f"{op_name}: ref {ref_name!r} -> group {declared!r} does not exist in Jira.")
            out[placeholder] = group_id
        else:  # user
            out[placeholder] = await dialect.resolve_user(declared)
    return out


def resolved_by_ref(refs: Iterable[Mapping[str, str]], resolved: dict[str, str]) -> dict[str, str]:
    """Ref name → resolved value, for the state mapping's ``refs`` record."""
    out: dict[str, str] = {}
    for spec in refs:
        ref_name = str(spec.get("ref", ""))
        kind = str(spec.get("kind", ""))
        value = resolved.get(ref_placeholder(kind, ref_name))
        if value is not None:
            out[ref_name] = value
    return out


def _check_unresolved(rule_alias: str, rule_payload: Mapping[str, Any]) -> None:
    """Fail when a placeholder survived resolution (an unknown ref name)."""
    leftovers = unresolved_refs(dict(rule_payload))
    if leftovers:
        raise ConfigurationError(
            f"automation_rule {rule_alias!r}: payload still references {leftovers} after "
            f"ref resolution — add the missing refs to the declaration."
        )
