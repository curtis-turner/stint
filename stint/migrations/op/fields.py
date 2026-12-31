"""Custom field, field configuration, and issue-type operations."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from stint.exceptions import ConfigurationError
from stint.fields import _FieldType, jira_system_field_wire_id
from stint.migrations.context import MigrationContext, get_context
from stint.migrations.op._helpers import (
    _clear_pending,
    _delete_tracked,
    _existing_id_or_none,
    _pending_marker,
    _require_alias,
    _require_existing,
    _resolve_scheme_mappings,
    _resume_named,
    _write_pending,
)
from stint.state.file import (
    CustomFieldContextMapping,
    CustomFieldMapping,
    FieldConfigurationMapping,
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

    Shared by the fresh-create and idempotent paths so a failed batch
    leaves the field plus already-persisted options on disk and a re-run
    fills exactly the gaps. Missing parents go in one POST, then each
    parent's missing children.
    """
    missing_parents = [opt_value for opt_value in (options or []) if opt_value not in mapping.options]
    if missing_parents:
        created = await ctx.engine.dialect.add_custom_field_options(field_id, missing_parents)
        mapping.options.update(created)
        ctx.persist()
    for parent_value, children in (child_options or {}).items():
        parent_id = mapping.options.get(parent_value)
        if not parent_id:
            raise ConfigurationError(
                f"create_custom_field: child_options references parent {parent_value!r}, which is not in options."
            )
        missing_children = [
            child_value for child_value in children if child_value not in mapping.child_options.get(parent_value, {})
        ]
        if not missing_children:
            continue
        created_children = await ctx.engine.dialect.add_custom_field_options(
            field_id,
            missing_children,
            parent_id=parent_id,
        )
        mapping.child_options.setdefault(parent_value, {}).update(created_children)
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


def _option_store(
    mapping: CustomFieldMapping, context: str | None
) -> tuple[dict[str, str], dict[str, dict[str, str]], str | None]:
    """Option maps and context id for a field-level or named-context edit."""
    if context is None:
        return mapping.options, mapping.child_options, None
    ctx_mapping = mapping.contexts.get(context)
    if ctx_mapping is None:
        raise ConfigurationError(
            f"custom field context {context!r} is not in state. Known contexts: {sorted(mapping.contexts)}"
        )
    return ctx_mapping.options, ctx_mapping.child_options, ctx_mapping.id


async def add_custom_field_option(
    *,
    field_alias: str,
    value: str,
    parent: str | None = None,
    context: str | None = None,
) -> str:
    """Add an option to an existing select-style custom field. Records the
    new option id in the mapping's ``options`` map, keyed by the option
    value. With ``parent`` (CascadingSelectField), adds a child option
    under the named parent option; the id lands in the mapping's
    ``child_options`` map under the parent, keyed by the child value.
    ``context`` names a declared FieldContext; omitted, the global context
    is used."""
    ctx = get_context()
    mapping = _require_existing(
        "add_custom_field_option",
        field_alias,
        ctx.state.custom_fields,
    )
    options, child_options, context_id = _option_store(mapping, context)
    if parent is None:
        if value in options:
            # Resume: a previous attempt persisted this option, then a later
            # op in the same migration failed. Re-running must continue.
            return options[value]
        opt_id = await ctx.engine.dialect.add_custom_field_option(mapping.id, value, context_id=context_id)
        options[value] = opt_id
        ctx.persist()
        return opt_id
    parent_id = options.get(parent)
    if not parent_id:
        raise ConfigurationError(
            f"add_custom_field_option: field {field_alias!r} has no parent "
            f"option {parent!r} to add a child under. Known parents: {sorted(options)}"
        )
    if value in child_options.get(parent, {}):
        return child_options[parent][value]
    opt_id = await ctx.engine.dialect.add_custom_field_option(
        mapping.id, value, parent_id=parent_id, context_id=context_id
    )
    child_options.setdefault(parent, {})[value] = opt_id
    ctx.persist()
    return opt_id


async def remove_custom_field_option(
    *,
    field_alias: str,
    value: str,
    parent: str | None = None,
    context: str | None = None,
) -> None:
    """Delete an option from a select-style custom field. Destroys all uses
    of that option on existing issues; downgrade-style guard with op.unsupported
    in destructive downgrades. With ``parent`` (CascadingSelectField), deletes
    that child option; without it, deletes the parent option (its child
    options go first — Jira refuses to delete a parent that still has
    children). ``context`` names a declared FieldContext."""
    ctx = get_context()
    mapping = _require_existing(
        "remove_custom_field_option",
        field_alias,
        ctx.state.custom_fields,
    )
    options, child_options, context_id = _option_store(mapping, context)
    if parent is not None:
        child_id = child_options.get(parent, {}).get(value)
        if child_id is None:
            # Resume: a previous attempt deleted this child and persisted.
            return
        await ctx.engine.dialect.delete_custom_field_option(mapping.id, child_id, context_id=context_id)
        del child_options[parent][value]
        if not child_options[parent]:
            del child_options[parent]
        ctx.persist()
        return
    opt_id = options.get(value)
    if opt_id is None:
        # Resume: a previous attempt deleted this option and persisted.
        return
    # Children first: Jira rejects deleting a parent that still has cascading
    # options. Persist after each child so a later failure does not leave
    # state pointing at children Jira already deleted.
    for child_value, child_id in list(child_options.get(value, {}).items()):
        await ctx.engine.dialect.delete_custom_field_option(mapping.id, child_id, context_id=context_id)
        del child_options[value][child_value]
        if not child_options[value]:
            del child_options[value]
        ctx.persist()
    await ctx.engine.dialect.delete_custom_field_option(mapping.id, opt_id, context_id=context_id)
    del options[value]
    ctx.persist()


def _resolve_project_ids(ctx: MigrationContext, projects: Iterable[str], *, op_name: str) -> list[str]:
    ids: list[str] = []
    for key in projects:
        mapping = ctx.state.projects.get(key)
        if mapping is None:
            raise ConfigurationError(f"{op_name}: project {key!r} is not in state")
        ids.append(mapping.id)
    return ids


def _resolve_issue_type_ids(ctx: MigrationContext, issue_types: Iterable[str], *, op_name: str) -> list[str]:
    ids: list[str] = []
    for alias in issue_types:
        mapping = ctx.state.issuetypes.get(alias)
        if mapping is None:
            raise ConfigurationError(f"{op_name}: issuetype {alias!r} is not in state")
        ids.append(mapping.id)
    return ids


async def _adopt_field_context_id(ctx: MigrationContext, field_id: str, name: str) -> str | None:
    contexts = await ctx.engine.dialect.list_field_contexts(field_id)
    matches = [str(item.get("id")) for item in contexts if str(item.get("name") or "") == name and item.get("id")]
    if not matches:
        matches = [
            str(item.get("id"))
            for item in contexts
            if str(item.get("name") or "").casefold() == name.casefold() and item.get("id")
        ]
    if not matches:
        return None
    if len(matches) > 1:
        raise ConfigurationError(
            f"custom field context name {name!r} matches multiple Jira contexts "
            f"({', '.join(matches)}); refusing to guess"
        )
    return matches[0]


async def _fill_context_options(
    ctx: MigrationContext,
    field_id: str,
    context_mapping: CustomFieldContextMapping,
    options: Iterable[str] | None,
    child_options: Mapping[str, Iterable[str]] | None,
) -> None:
    missing_parents = [opt_value for opt_value in (options or []) if opt_value not in context_mapping.options]
    if missing_parents:
        created = await ctx.engine.dialect.add_custom_field_options(
            field_id, missing_parents, context_id=context_mapping.id
        )
        context_mapping.options.update(created)
        ctx.persist()
    for parent_value, children in (child_options or {}).items():
        parent_id = context_mapping.options.get(parent_value)
        if not parent_id:
            raise ConfigurationError(
                f"create_custom_field_context: child_options references parent {parent_value!r}, "
                "which is not in options."
            )
        missing_children = [
            child_value
            for child_value in children
            if child_value not in context_mapping.child_options.get(parent_value, {})
        ]
        if not missing_children:
            continue
        created_children = await ctx.engine.dialect.add_custom_field_options(
            field_id,
            missing_children,
            parent_id=parent_id,
            context_id=context_mapping.id,
        )
        context_mapping.child_options.setdefault(parent_value, {}).update(created_children)
        ctx.persist()


async def _reconcile_context_bindings(
    ctx: MigrationContext,
    *,
    field_id: str,
    context_id: str,
    projects: Iterable[str],
    issue_types: Iterable[str],
    op_name: str,
) -> None:
    want_projects = set(_resolve_project_ids(ctx, projects, op_name=op_name))
    want_issue_types = set(_resolve_issue_type_ids(ctx, issue_types, op_name=op_name))
    live_projects, live_issue_types, any_issue_type = await ctx.engine.dialect.context_binding_ids(field_id, context_id)
    extra_projects = sorted(set(live_projects) - want_projects)
    missing_projects = sorted(want_projects - set(live_projects))
    if extra_projects:
        await ctx.engine.dialect.remove_field_context_projects(field_id, context_id, project_ids=extra_projects)
    if missing_projects:
        await ctx.engine.dialect.assign_field_context_projects(field_id, context_id, project_ids=missing_projects)
    if not want_issue_types:
        if not any_issue_type and live_issue_types:
            await ctx.engine.dialect.remove_field_context_issue_types(
                field_id, context_id, issue_type_ids=list(live_issue_types)
            )
        return
    extra_types = sorted(set(live_issue_types) - want_issue_types)
    missing_types = sorted(want_issue_types - set(live_issue_types))
    if extra_types:
        await ctx.engine.dialect.remove_field_context_issue_types(field_id, context_id, issue_type_ids=extra_types)
    if missing_types:
        await ctx.engine.dialect.add_field_context_issue_types(field_id, context_id, issue_type_ids=missing_types)


async def create_custom_field_context(
    *,
    field_alias: str,
    alias: str,
    name: str,
    description: str = "",
    projects: Iterable[str] | None = None,
    issue_types: Iterable[str] | None = None,
    options: Iterable[str] | None = None,
    child_options: Mapping[str, Iterable[str]] | None = None,
    default: Any = None,
    type_id: str | None = None,
) -> str:
    """Create one custom-field context and record its alias mapping.

    Empty ``projects`` adopts the field's global context instead of posting
    a second global context, which Jira rejects. Project-scoped contexts
    resolve project keys and issue-type aliases through state, so this op
    runs after those objects exist.
    """
    ctx = get_context()
    _require_alias(alias, "create_custom_field_context")
    field = _require_existing("create_custom_field_context", field_alias, ctx.state.custom_fields)
    existing = field.contexts.get(alias)
    project_keys = list(projects or [])
    issue_aliases = list(issue_types or [])
    if existing is not None:
        await _reconcile_context_bindings(
            ctx,
            field_id=field.id,
            context_id=existing.id,
            projects=project_keys,
            issue_types=issue_aliases,
            op_name="create_custom_field_context",
        )
        await _fill_context_options(ctx, field.id, existing, options, child_options)
        if default is not None and type_id:
            await ctx.engine.dialect.set_field_context_default(
                field.id,
                existing.id,
                type_id=type_id,
                value=default,
                options=dict(existing.options),
                child_options={p: dict(c) for p, c in existing.child_options.items()},
            )
        return existing.id

    pending_alias = f"{field_alias}.{alias}"
    adopted: str | None = None
    if _pending_marker(ctx.state, "custom_field_context", pending_alias) is not None:
        adopted = await _adopt_field_context_id(ctx, field.id, name)
    else:
        _write_pending(ctx.state, ctx.persist, "custom_field_context", pending_alias, name)

    if adopted is None and not project_keys:
        live = await ctx.engine.dialect.list_field_contexts(field.id)
        global_ids = [str(item.get("id")) for item in live if item.get("isGlobalContext") is True and item.get("id")]
        if len(global_ids) == 1:
            adopted = global_ids[0]
        elif len(global_ids) > 1:
            raise ConfigurationError(
                f"create_custom_field_context: field {field_alias!r} has multiple global contexts; refusing to guess"
            )

    if adopted is None:
        adopted = await ctx.engine.dialect.create_field_context(
            field.id,
            name=name,
            description=description,
            project_ids=_resolve_project_ids(ctx, project_keys, op_name="create_custom_field_context"),
            issue_type_ids=_resolve_issue_type_ids(ctx, issue_aliases, op_name="create_custom_field_context"),
        )
    mapping = CustomFieldContextMapping(id=adopted, options={})
    reader = getattr(ctx.engine.dialect, "field_context_option_maps", None)
    if reader is not None:
        parents, children = await reader(field.id, adopted)
        mapping.options = dict(parents)
        mapping.child_options = {parent: dict(values) for parent, values in children.items()}
    field.contexts[alias] = mapping
    _clear_pending(ctx.state, "custom_field_context", pending_alias)
    ctx.persist()
    if description or name:
        await ctx.engine.dialect.update_field_context(field.id, adopted, name=name, description=description or None)
    await _reconcile_context_bindings(
        ctx,
        field_id=field.id,
        context_id=adopted,
        projects=project_keys,
        issue_types=issue_aliases,
        op_name="create_custom_field_context",
    )
    await _fill_context_options(ctx, field.id, mapping, options, child_options)
    if default is not None and type_id:
        await ctx.engine.dialect.set_field_context_default(
            field.id,
            adopted,
            type_id=type_id,
            value=default,
            options=dict(mapping.options),
            child_options={p: dict(c) for p, c in mapping.child_options.items()},
        )
    return adopted


async def update_custom_field_context(
    *,
    field_alias: str,
    alias: str,
    name: str | None = None,
    description: str | None = None,
    projects: Iterable[str] | None = None,
    issue_types: Iterable[str] | None = None,
) -> None:
    ctx = get_context()
    field = _require_existing("update_custom_field_context", field_alias, ctx.state.custom_fields)
    mapping = field.contexts.get(alias)
    if mapping is None:
        raise ConfigurationError(
            f"update_custom_field_context: context {alias!r} is not in state for field {field_alias!r}"
        )
    if name is not None or description is not None:
        await ctx.engine.dialect.update_field_context(field.id, mapping.id, name=name, description=description)
    if projects is None and issue_types is None:
        return
    live_projects, live_issue_types, any_issue_type = await ctx.engine.dialect.context_binding_ids(field.id, mapping.id)
    want_projects = (
        set(_resolve_project_ids(ctx, projects, op_name="update_custom_field_context"))
        if projects is not None
        else set(live_projects)
    )
    want_issue_types = (
        set(_resolve_issue_type_ids(ctx, issue_types, op_name="update_custom_field_context"))
        if issue_types is not None
        else set(live_issue_types)
    )
    extra_projects = sorted(set(live_projects) - want_projects)
    missing_projects = sorted(want_projects - set(live_projects))
    if extra_projects:
        await ctx.engine.dialect.remove_field_context_projects(field.id, mapping.id, project_ids=extra_projects)
    if missing_projects:
        await ctx.engine.dialect.assign_field_context_projects(field.id, mapping.id, project_ids=missing_projects)
    if not want_issue_types:
        if not any_issue_type and live_issue_types:
            await ctx.engine.dialect.remove_field_context_issue_types(
                field.id, mapping.id, issue_type_ids=list(live_issue_types)
            )
        return
    extra_types = sorted(set(live_issue_types) - want_issue_types)
    missing_types = sorted(want_issue_types - set(live_issue_types))
    if extra_types:
        await ctx.engine.dialect.remove_field_context_issue_types(field.id, mapping.id, issue_type_ids=extra_types)
    if missing_types:
        await ctx.engine.dialect.add_field_context_issue_types(field.id, mapping.id, issue_type_ids=missing_types)


async def delete_custom_field_context(*, field_alias: str, alias: str) -> None:
    """Delete one custom-field context. The global context is left in place:
    Jira rejects that delete. Idempotent when the alias is already gone."""
    ctx = get_context()
    field = ctx.state.custom_fields.get(field_alias)
    if field is None:
        return
    mapping = field.contexts.get(alias)
    if mapping is None:
        return
    live = await ctx.engine.dialect.list_field_contexts(field.id)
    match = next((item for item in live if str(item.get("id")) == mapping.id), None)
    if match is not None and match.get("isGlobalContext") is True:
        raise ConfigurationError(
            f"delete_custom_field_context: context {alias!r} is the global context; Jira does not allow deleting it"
        )
    await ctx.engine.dialect.delete_field_context(field.id, mapping.id)
    del field.contexts[alias]
    ctx.persist()


async def set_custom_field_context_default(
    *,
    field_alias: str,
    value: Any,
    type_id: str,
    context: str | None = None,
) -> None:
    """Set the default value on the global context or one named context."""
    ctx = get_context()
    field = _require_existing("set_custom_field_context_default", field_alias, ctx.state.custom_fields)
    if context is None:
        live = await ctx.engine.dialect.list_field_contexts(field.id)
        global_ids = [str(item.get("id")) for item in live if item.get("isGlobalContext") is True and item.get("id")]
        context_id = global_ids[0] if global_ids else (str(live[0].get("id")) if live and live[0].get("id") else "")
        options = dict(field.options)
        child_options = {p: dict(c) for p, c in field.child_options.items()}
        if not context_id:
            raise ConfigurationError(f"set_custom_field_context_default: field {field_alias!r} has no global context")
    else:
        mapping = field.contexts.get(context)
        if mapping is None:
            raise ConfigurationError(
                f"set_custom_field_context_default: context {context!r} is not in state for field {field_alias!r}"
            )
        context_id = mapping.id
        options = dict(mapping.options)
        child_options = {p: dict(c) for p, c in mapping.child_options.items()}
    await ctx.engine.dialect.set_field_context_default(
        field.id,
        context_id,
        type_id=type_id,
        value=value,
        options=options,
        child_options=child_options,
    )


async def delete_custom_field(*, alias: str) -> None:
    """Delete a Jira custom field by alias. Removes the mapping from state.

    Jira destroys all data on the field. Generated downgrades wrap this with
    op.unsupported() by default. Authors can remove the guard to permit
    destruction. Idempotent: no-op when alias is absent from state.
    """
    ctx = get_context()
    await _delete_tracked(
        ctx.state.custom_fields,
        alias,
        ctx.persist,
        lambda mapping: ctx.engine.dialect.delete_custom_field(mapping.id),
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
    await _delete_tracked(
        ctx.state.field_configurations,
        alias,
        ctx.persist,
        lambda mapping: ctx.engine.dialect.delete_field_configuration(mapping.id),
    )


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
    await _delete_tracked(
        ctx.state.field_configuration_schemes,
        alias,
        ctx.persist,
        lambda mapping: ctx.engine.dialect.delete_field_configuration_scheme(mapping.id),
    )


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
    avatar: str | None = None,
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
        avatar_id=avatar,
    )
    ctx.state.issuetypes[alias] = SimpleMapping(id=it_id)
    _clear_pending(ctx.state, "issuetype", alias)
    ctx.persist()
    return it_id


async def delete_issuetype(*, alias: str) -> None:
    """Idempotent: no-op when alias is absent from state."""
    ctx = get_context()
    await _delete_tracked(
        ctx.state.issuetypes,
        alias,
        ctx.persist,
        lambda mapping: ctx.engine.dialect.delete_issuetype(mapping.id),
    )


async def update_issuetype(
    *,
    alias: str,
    name: str | None = None,
    description: str | None = None,
    avatar: str | None = None,
) -> None:
    ctx = get_context()
    mapping = _require_existing("update_issuetype", alias, ctx.state.issuetypes)
    await ctx.engine.dialect.update_issuetype(
        mapping.id,
        name=name,
        description=description,
        avatar_id=avatar,
    )


__all__ = [
    "_adopt_field_context_id",
    "_field_configuration_field_id",
    "_fill_context_options",
    "_fill_missing_options",
    "_option_store",
    "_reconcile_context_bindings",
    "_remember_field_configuration_hidden",
    "_resolve_issue_type_ids",
    "_resolve_project_ids",
    "add_custom_field_option",
    "create_custom_field",
    "create_custom_field_context",
    "create_field_configuration",
    "create_field_configuration_scheme",
    "create_issuetype",
    "delete_custom_field",
    "delete_custom_field_context",
    "delete_field_configuration",
    "delete_field_configuration_scheme",
    "delete_issuetype",
    "remove_custom_field_option",
    "set_custom_field_context_default",
    "set_field_configuration_item",
    "update_custom_field",
    "update_custom_field_context",
    "update_field_configuration",
    "update_field_configuration_scheme",
    "update_issuetype",
]
