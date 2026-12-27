"""Diff custom fields, issue types, and field configurations."""

from __future__ import annotations

from typing import TYPE_CHECKING

from stint.autogen.desired import (
    DesiredSnapshot,
)

if TYPE_CHECKING:
    from stint.state.file import StateFile
    from stint.state.snapshot import Snapshot

from stint.autogen.diff._helpers import (
    _fcs_mappings_changed,
    _warn_orphans,
    field_configuration_item_changes,
)
from stint.autogen.diff.changes import (
    AddCustomFieldOption,
    CreateCustomField,
    CreateFieldConfiguration,
    CreateFieldConfigurationScheme,
    CreateIssueType,
    DeleteCustomField,
    DeleteFieldConfiguration,
    DeleteFieldConfigurationScheme,
    DeleteIssueType,
    DiffResult,
    RemoveCustomFieldOption,
    SetFieldConfigurationItem,
    UpdateCustomField,
    UpdateFieldConfiguration,
    UpdateFieldConfigurationScheme,
    UpdateIssueType,
)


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
            r.changes.append(
                CreateCustomField(
                    alias=alias,
                    name=want.name,
                    type_id=want.type_id,
                    description=want.description,
                    options=want.options,
                    searcher_key=want.searcher_key,
                    child_options={p: c for p, c in want.child_options.items()},
                )
            )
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
        # Option diff (additions / removals). Parents first-class; each
        # parent's children diffed separately. Parent removals happen at the
        # op level (children deleted first), so a stale parent is emitted as
        # a single RemoveCustomFieldOption regardless of its children — child
        # diffs are skipped for parents that are themselves being removed.
        actual_opts = set(actual.options)
        want_opts = set(want.options)
        removed_parents = actual_opts - want_opts
        for new_val in (v for v in want.options if v not in actual_opts):
            r.changes.append(AddCustomFieldOption(field_alias=alias, value=new_val))
        for parent, children in want.child_options.items():
            actual_children = actual.child_options.get(parent, {})
            for child_val in (c for c in children if c not in actual_children):
                r.changes.append(AddCustomFieldOption(field_alias=alias, value=child_val, parent=parent))
        for old_val in sorted(actual_opts - want_opts):
            if allow_delete:
                r.changes.append(
                    RemoveCustomFieldOption(
                        field_alias=alias,
                        value=old_val,
                    )
                )
            else:
                r.warnings.append(
                    f"custom_field {alias!r}: option {old_val!r} is in Jira but "
                    f"not in schema. Re-run with --allow-delete to remove."
                )
        for parent, children in actual.child_options.items():
            if parent in removed_parents:
                continue
            declared = set(want.child_options.get(parent, ()))
            for old_child in sorted(set(children) - declared):
                if allow_delete:
                    r.changes.append(
                        RemoveCustomFieldOption(
                            field_alias=alias,
                            value=old_child,
                            parent=parent,
                        )
                    )
                else:
                    r.warnings.append(
                        f"custom_field {alias!r}: child option {old_child!r} under "
                        f"parent {parent!r} is in Jira but not in schema. "
                        f"Re-run with --allow-delete to remove."
                    )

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


# ── Issue types ──────────────────────────────────────────────────────
def _diff_issuetypes(
    r: DiffResult,
    desired: DesiredSnapshot,
    snapshot: Snapshot,
    state: StateFile,
    allow_delete: bool,
) -> None:
    for alias, want in desired.issuetypes.items():
        if alias not in state.issuetypes:
            r.changes.append(
                CreateIssueType(
                    alias=alias,
                    name=want.name,
                    description=want.description,
                    subtask=want.subtask,
                )
            )
            continue
        existing_id = state.issuetypes[alias].id
        actual = snapshot.issuetypes.get(existing_id)
        if actual is None:
            r.warnings.append(f"issuetype {alias!r}: state references id {existing_id!r} but it's not present in Jira")
            continue
        name_change = want.name if actual.name != want.name else None
        desc_change = want.description if actual.description != want.description else None
        if name_change is not None or desc_change is not None:
            r.changes.append(
                UpdateIssueType(
                    alias=alias,
                    name=name_change,
                    description=desc_change,
                )
            )

    if allow_delete:
        for alias in sorted(state.issuetypes):
            if alias not in desired.issuetypes:
                r.changes.append(DeleteIssueType(alias=alias))
    else:
        _warn_orphans(r, "issuetype", state.issuetypes, desired.issuetypes)


# ── FCS ──────────────────────────────────────────────────────────────
def _diff_fcs(
    r: DiffResult,
    desired: DesiredSnapshot,
    snapshot: Snapshot,
    state: StateFile,
    allow_delete: bool,
) -> None:
    for alias, want in desired.field_configuration_schemes.items():
        if alias not in state.field_configuration_schemes:
            r.changes.append(
                CreateFieldConfigurationScheme(
                    alias=alias,
                    name=want.name,
                    description=want.description,
                    mappings=dict(want.mappings),
                )
            )
            continue
        existing_id = state.field_configuration_schemes[alias].id
        actual = snapshot.field_configuration_schemes.get(existing_id)
        if actual is None:
            r.warnings.append(
                f"field_configuration_scheme {alias!r}: state references id "
                f"{existing_id!r} but it's not present in Jira"
            )
            continue
        name_change = want.name if actual.name != want.name else None
        desc_change = want.description if actual.description != want.description else None
        mappings_change = _fcs_mappings_changed(want, actual, state)
        if name_change is not None or desc_change is not None or mappings_change is not None:
            r.changes.append(
                UpdateFieldConfigurationScheme(
                    alias=alias,
                    name=name_change,
                    description=desc_change,
                    mappings=mappings_change,
                )
            )

    if allow_delete:
        for alias in sorted(state.field_configuration_schemes):
            if alias not in desired.field_configuration_schemes:
                r.changes.append(DeleteFieldConfigurationScheme(alias=alias))
    else:
        _warn_orphans(
            r,
            "field_configuration_scheme",
            state.field_configuration_schemes,
            desired.field_configuration_schemes,
        )


# ── Field configurations ─────────────────────────────────────────────
def _diff_field_configurations(
    r: DiffResult,
    desired: DesiredSnapshot,
    snapshot: Snapshot,
    state: StateFile,
    allow_delete: bool,
) -> None:
    for alias, want in desired.field_configurations.items():
        if alias not in state.field_configurations:
            r.changes.append(
                CreateFieldConfiguration(
                    alias=alias,
                    name=want.name,
                    description=want.description,
                )
            )
            for item in want.items:
                r.changes.append(
                    SetFieldConfigurationItem(
                        fc_alias=alias,
                        field_alias=item.field_alias,
                        required=item.required,
                        hidden=item.hidden,
                    )
                )
            continue
        existing_id = state.field_configurations[alias].id
        actual = snapshot.field_configurations.get(existing_id)
        if actual is None:
            r.warnings.append(
                f"field_configuration {alias!r}: state references id {existing_id!r} but it's not present in Jira"
            )
            continue
        item_changes, item_warnings = field_configuration_item_changes(alias, want, actual, state)
        r.changes.extend(item_changes)
        r.warnings.extend(item_warnings)
        name_change = want.name if actual.name != want.name else None
        desc_change = want.description if actual.description != want.description else None
        if name_change is not None or desc_change is not None:
            r.changes.append(
                UpdateFieldConfiguration(
                    alias=alias,
                    name=name_change,
                    description=desc_change,
                )
            )

    if allow_delete:
        for alias in sorted(state.field_configurations):
            if alias not in desired.field_configurations:
                r.changes.append(DeleteFieldConfiguration(alias=alias))
    else:
        _warn_orphans(
            r,
            "field_configuration",
            state.field_configurations,
            desired.field_configurations,
        )


__all__ = [
    "_diff_custom_fields",
    "_diff_issuetypes",
    "_diff_fcs",
    "_diff_field_configurations",
]
