"""Diff custom fields, issue types, and field configurations."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from stint.autogen.desired import (
    DesiredSnapshot,
)

if TYPE_CHECKING:
    from stint.state.file import StateFile
    from stint.state.snapshot import Snapshot

from stint.autogen.diff._helpers import (
    _warn_orphans,
)
from stint.autogen.diff.changes import (
    AddCustomFieldOption,
    CreateCustomField,
    CreateCustomFieldContext,
    DeleteCustomField,
    DeleteCustomFieldContext,
    DiffResult,
    RemoveCustomFieldOption,
    SetCustomFieldContextDefault,
    UpdateCustomField,
    UpdateCustomFieldContext,
)
from stint.autogen.diff.simple import diff_kind
from stint.dialects.jira.cloud.field_defaults import defaults_equal as _defaults_equal


# ── Custom fields ────────────────────────────────────────────────────
def _diff_custom_fields(
    r: DiffResult,
    desired: DesiredSnapshot,
    snapshot: Snapshot,
    state: StateFile,
    allow_delete: bool,
) -> None:
    """Diff desired custom fields against reflection.

    Field comments: ``POST /field`` ignores the ``description`` parameter
    (only name/type/searcherKey), so the create op applies the description
    via the documented ``PUT /field/{id}`` right after creating; that makes
    fresh fields match the schema immediately, no phantom re-emission."""
    for alias, want in desired.custom_fields.items():
        if alias not in state.custom_fields:
            global_ctx = next((ctx for ctx in want.contexts if not ctx.projects), None)
            create_options = global_ctx.options if global_ctx is not None else want.options
            create_children = global_ctx.child_options if global_ctx is not None else want.child_options
            r.changes.append(
                CreateCustomField(
                    alias=alias,
                    name=want.name,
                    type_id=want.type_id,
                    description=want.description,
                    options=create_options,
                    searcher_key=want.searcher_key,
                    child_options={p: c for p, c in create_children.items()},
                )
            )
            if want.default is not None and global_ctx is None:
                r.changes.append(
                    SetCustomFieldContextDefault(field_alias=alias, value=want.default, type_id=want.type_id)
                )
            for ctx in want.contexts:
                r.changes.append(_create_context_change(alias, want.type_id, ctx))
            continue
        existing_id = state.custom_fields[alias].id
        actual = snapshot.custom_fields.get(existing_id)
        if actual is None:
            r.warnings.append(
                f"custom_field {alias!r}: state references id {existing_id!r} "
                f"but it's not present in Jira (out-of-band delete?)"
            )
            continue
        # Attribute diff
        name_change = want.name if actual.name != want.name else None
        desc_change = want.description if actual.description != want.description else None
        # A field with no searcher (search template None) can be written and
        # read but never used in JQL. Repair it when the reflected value is
        # missing or different. Only compare when the declaration has one, so
        # an unknown type never emits a no-op churn update.
        searcher_change = (
            want.searcher_key
            if want.searcher_key and actual.searcher_key is not None and actual.searcher_key != want.searcher_key
            else None
        )
        if name_change is not None or desc_change is not None or searcher_change is not None:
            r.changes.append(
                UpdateCustomField(
                    alias=alias,
                    name=name_change,
                    description=desc_change,
                    searcher_key=searcher_change,
                )
            )
        # A declared global context owns the global option list and default.
        # Schemas that omit contexts keep the historical field-level diff.
        has_global = any(not ctx.projects for ctx in want.contexts)
        if not has_global:
            _diff_option_set(
                r,
                field_alias=alias,
                context=None,
                want_options=want.options,
                want_children=want.child_options,
                actual_options=actual.options,
                actual_children=actual.child_options,
                allow_delete=allow_delete,
            )
            if want.default is not None and not _defaults_equal(want.default, actual.default):
                r.changes.append(
                    SetCustomFieldContextDefault(field_alias=alias, value=want.default, type_id=want.type_id)
                )
        _diff_field_contexts(r, alias, want, actual, snapshot, state, allow_delete)

    if allow_delete:
        for alias in sorted(state.custom_fields):
            if alias not in desired.custom_fields:
                r.changes.append(DeleteCustomField(alias=alias))
    else:
        _warn_orphans(
            r,
            "custom_field",
            state.custom_fields,
            desired.custom_fields,
        )


def _create_context_change(field_alias: str, type_id: str, ctx: Any) -> CreateCustomFieldContext:
    return CreateCustomFieldContext(
        field_alias=field_alias,
        alias=ctx.alias,
        name=ctx.name,
        description=ctx.description,
        projects=tuple(ctx.projects),
        issue_types=tuple(ctx.issue_types),
        options=tuple(ctx.options),
        child_options={p: tuple(c) for p, c in ctx.child_options.items()},
        default=ctx.default,
        type_id=type_id,
    )


def _project_key_by_id(snapshot: Snapshot) -> dict[str, str]:
    return {project.id: key for key, project in snapshot.projects.items() if project.id}


def _issue_alias_by_id(snapshot: Snapshot, state: StateFile) -> dict[str, str]:
    by_id = {mapping.id: alias for alias, mapping in state.issuetypes.items()}
    for issue_id, issue in snapshot.issuetypes.items():
        by_id.setdefault(issue_id, issue.name)
    return by_id


def _live_context_for(
    want: Any,
    actual: Any,
    state_mapping: Any,
    snapshot: Snapshot,
    state: StateFile,
) -> Any:
    contexts = tuple(getattr(actual, "contexts", ()) or ())
    if state_mapping is not None:
        match = next((item for item in contexts if item.id == state_mapping.id), None)
        if match is not None:
            return match
    named = [item for item in contexts if item.name == want.name]
    if len(named) == 1:
        return named[0]
    project_ids = {
        snapshot.projects[key].id for key in want.projects if key in snapshot.projects and snapshot.projects[key].id
    }
    issue_ids = {state.issuetypes[alias].id for alias in want.issue_types if alias in state.issuetypes}
    bound = []
    for item in contexts:
        live_projects = set(item.project_ids)
        live_issues = set(item.issue_type_ids)
        if want.projects:
            if len(project_ids) != len(set(want.projects)) or live_projects != project_ids:
                continue
        elif not item.is_global:
            continue
        if want.issue_types:
            if len(issue_ids) != len(set(want.issue_types)) or live_issues != issue_ids:
                continue
        elif not item.is_any_issue_type and live_issues:
            continue
        bound.append(item)
    if len(bound) == 1:
        return bound[0]
    return None


def _diff_option_set(
    r: DiffResult,
    *,
    field_alias: str,
    context: str | None,
    want_options: tuple[str, ...] | list[str],
    want_children: Any,
    actual_options: Any,
    actual_children: Any,
    allow_delete: bool,
) -> None:
    actual_opts = set(actual_options)
    want_opts = set(want_options)
    removed_parents = actual_opts - want_opts
    label = f"custom_field {field_alias!r}" + (f" context {context!r}" if context else "")
    for new_val in (v for v in want_options if v not in actual_opts):
        r.changes.append(AddCustomFieldOption(field_alias=field_alias, value=new_val, context=context))
    for parent, children in want_children.items():
        actual_child = actual_children.get(parent, {})
        for child_val in (c for c in children if c not in actual_child):
            r.changes.append(
                AddCustomFieldOption(field_alias=field_alias, value=child_val, parent=parent, context=context)
            )
    for old_val in sorted(actual_opts - want_opts):
        if allow_delete:
            r.changes.append(RemoveCustomFieldOption(field_alias=field_alias, value=old_val, context=context))
        else:
            r.warnings.append(
                f"{label}: option {old_val!r} is in Jira but not in schema. Re-run with --allow-delete to remove."
            )
    for parent, children in actual_children.items():
        if parent in removed_parents:
            continue
        declared = set(want_children.get(parent, ()))
        for old_child in sorted(set(children) - declared):
            if allow_delete:
                r.changes.append(
                    RemoveCustomFieldOption(field_alias=field_alias, value=old_child, parent=parent, context=context)
                )
            else:
                r.warnings.append(
                    f"{label}: child option {old_child!r} under parent {parent!r} is in Jira but "
                    f"not in schema. Re-run with --allow-delete to remove."
                )


def _diff_field_contexts(
    r: DiffResult,
    alias: str,
    want: Any,
    actual: Any,
    snapshot: Snapshot,
    state: StateFile,
    allow_delete: bool,
) -> None:
    if not want.contexts:
        return
    field_state = state.custom_fields[alias]
    managed_ids: set[str] = set()
    project_keys = _project_key_by_id(snapshot)
    issue_aliases = _issue_alias_by_id(snapshot, state)
    for ctx in want.contexts:
        state_ctx = field_state.contexts.get(ctx.alias) if field_state is not None else None
        live = _live_context_for(ctx, actual, state_ctx, snapshot, state)
        if live is None:
            r.changes.append(_create_context_change(alias, want.type_id, ctx))
            continue
        managed_ids.add(live.id)
        name_change = ctx.name if live.name != ctx.name else None
        desc_change = ctx.description if live.description != ctx.description else None
        live_projects = tuple(sorted(project_keys.get(pid, pid) for pid in live.project_ids))
        want_projects = tuple(sorted(ctx.projects))
        live_issues = tuple(sorted(issue_aliases.get(iid, iid) for iid in live.issue_type_ids))
        want_issues = tuple(sorted(ctx.issue_types))
        projects_change = tuple(ctx.projects) if live_projects != want_projects else None
        issues_change = tuple(ctx.issue_types) if live_issues != want_issues else None
        if (
            name_change is not None
            or desc_change is not None
            or projects_change is not None
            or issues_change is not None
        ):
            r.changes.append(
                UpdateCustomFieldContext(
                    field_alias=alias,
                    alias=ctx.alias,
                    name=name_change,
                    description=desc_change,
                    projects=projects_change,
                    issue_types=issues_change,
                )
            )
        _diff_option_set(
            r,
            field_alias=alias,
            context=ctx.alias,
            want_options=ctx.options,
            want_children=ctx.child_options,
            actual_options=live.options,
            actual_children=live.child_options,
            allow_delete=allow_delete,
        )
        if ctx.default is not None and not _defaults_equal(ctx.default, live.default):
            r.changes.append(
                SetCustomFieldContextDefault(
                    field_alias=alias, value=ctx.default, type_id=want.type_id, context=ctx.alias
                )
            )
    declared = {ctx.alias for ctx in want.contexts}
    for context_alias, mapping in sorted(field_state.contexts.items()):
        if context_alias in declared:
            continue
        live = next((item for item in actual.contexts if item.id == mapping.id), None)
        if live is not None and live.is_global:
            r.warnings.append(
                f"custom_field {alias!r}: context {context_alias!r} is the global context and cannot be deleted"
            )
            continue
        if allow_delete:
            r.changes.append(DeleteCustomFieldContext(field_alias=alias, alias=context_alias))
        else:
            r.warnings.append(
                f"custom_field {alias!r}: context {context_alias!r} is in state but not in schema. "
                f"Re-run with --allow-delete to remove."
            )
    unmanaged = [
        item
        for item in actual.contexts
        if item.id not in managed_ids
        and not item.is_global
        and item.id not in {m.id for m in field_state.contexts.values()}
    ]
    for item in unmanaged:
        r.warnings.append(
            f"custom_field {alias!r}: live context {item.name!r} ({item.id}) is not declared in the schema"
        )


# ── Issue types ──────────────────────────────────────────────────────
def _diff_issuetypes(
    r: DiffResult,
    desired: DesiredSnapshot,
    snapshot: Snapshot,
    state: StateFile,
    allow_delete: bool,
) -> None:
    diff_kind(r, desired, snapshot, state, allow_delete, "issuetype")


# ── FCS ──────────────────────────────────────────────────────────────
def _diff_fcs(
    r: DiffResult,
    desired: DesiredSnapshot,
    snapshot: Snapshot,
    state: StateFile,
    allow_delete: bool,
) -> None:
    diff_kind(r, desired, snapshot, state, allow_delete, "field_configuration_scheme")


# ── Field configurations ─────────────────────────────────────────────
def _diff_field_configurations(
    r: DiffResult,
    desired: DesiredSnapshot,
    snapshot: Snapshot,
    state: StateFile,
    allow_delete: bool,
) -> None:
    diff_kind(r, desired, snapshot, state, allow_delete, "field_configuration")


__all__ = [
    "_diff_custom_fields",
    "_diff_fcs",
    "_diff_field_configurations",
    "_diff_issuetypes",
]
