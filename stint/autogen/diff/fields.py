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
    _warn_orphans,
)
from stint.autogen.diff.changes import (
    AddCustomFieldOption,
    CreateCustomField,
    DeleteCustomField,
    DiffResult,
    RemoveCustomFieldOption,
    UpdateCustomField,
)
from stint.autogen.diff.simple import diff_kind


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
