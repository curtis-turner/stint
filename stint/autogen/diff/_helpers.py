"""Shared helpers for schema diff."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from stint.fields import jira_system_field_id

if TYPE_CHECKING:
    from stint.state.file import StateFile
    from stint.state.snapshot import Snapshot

from stint.autogen.diff.changes import (
    DiffResult,
    SetFieldConfigurationItem,
)


def _maybe_emit_set_scheme(
    r: DiffResult,
    *,
    project_alias: str,
    desired_scheme: str | None,
    state_table: dict,
    actual_id: str | None,
    change_cls: type,
) -> None:
    """Emit a SetProject*Scheme change when the existing project's binding
    differs from what the schema declares.

    Skipped only when the binding is already in sync. When the desired
    scheme's alias is not yet in state (it's being created in the same
    migration, by a lower-phase op), the RE-BIND still must fire: this is the
    brownfield path (a Project that already exists in Jira gains a new
    scheme), and here no create-side change will ever emit the binding that
    a brand-new project's create path emits. Phase ordering guarantees the
    create op runs (and records its id in state) before the binding op
    resolves it at apply time."""
    if desired_scheme is None:
        return
    desired_mapping = state_table.get(desired_scheme)
    if actual_id is not None and desired_mapping is not None and actual_id == desired_mapping.id:
        return  # in-sync
    r.changes.append(change_cls(project_alias=project_alias, scheme_alias=desired_scheme))


def _find_project_by_id(snapshot: Snapshot, project_id: str):
    for proj in snapshot.projects.values():
        if proj.id == project_id:
            return proj
    return None


def _itss_mappings_changed(want, actual, state: StateFile) -> dict[str, str] | None:
    """Resolve desired mappings (alias→alias) to id-comparable form and compare
    with the snapshot's mappings tuple. Return desired mappings if different,
    None if identical."""
    want_resolved: dict[str, str] = {}
    for it_alias, ss_alias in want.mappings.items():
        ss_mapping = state.screen_schemes.get(ss_alias)
        if ss_mapping is None:
            # Not yet in state (probably being created in same migration).
            # Skip mapping comparison; we'll re-emit on next autogen run.
            return None
        if it_alias == "default":
            it_id = "default"
        else:
            it_mapping = state.issuetypes.get(it_alias)
            if it_mapping is None:
                return None
            it_id = it_mapping.id
        want_resolved[it_id] = ss_mapping.id
    actual_resolved = {m.issuetype_id: m.screen_scheme_id for m in actual.mappings}
    if want_resolved == actual_resolved:
        return None
    return dict(want.mappings)


def _fcs_mappings_changed(want, actual, state: StateFile) -> dict[str, str] | None:
    """Same as _itss_mappings_changed for field configuration schemes."""
    # v2 Field Schemes have no work-type → configuration mapping table: the
    # dialect reflects an empty tuple, and per-work-type behavior lives in
    # the scheme's inline field parameters. Treat that as "cannot compare"
    # rather than emitting a rebind on every autogenerate run.
    if not actual.mappings:
        return None
    want_resolved: dict[str, str] = {}
    for it_alias, fc_alias in want.mappings.items():
        fc_mapping = state.field_configurations.get(fc_alias)
        if fc_mapping is None:
            return None
        if it_alias == "default":
            it_id = "default"
        else:
            it_mapping = state.issuetypes.get(it_alias)
            if it_mapping is None:
                return None
            it_id = it_mapping.id
        want_resolved[it_id] = fc_mapping.id
    actual_resolved = {m.issuetype_id: m.field_configuration_id for m in actual.mappings}
    if want_resolved == actual_resolved:
        return None
    return dict(want.mappings)


# ── Helpers ──────────────────────────────────────────────────────────
def _warn_orphans(
    r: DiffResult,
    type_name: str,
    state_table: dict,
    desired_table: dict,
) -> None:
    for alias in sorted(state_table):
        if alias not in desired_table:
            r.warnings.append(
                f"{type_name} {alias!r} is in state but not in schema. "
                f"Re-run with --allow-delete to drop, or restore it to the schema."
            )


def _screen_field_key(state: StateFile, ref: str) -> str:
    """Declared screen field ref in the same space reflection stores.

    Custom fields resolve through state. System names normalize with
    ``jira_system_field_id``, so ``Fix Versions`` matches live ``fixVersions``.
    """
    mapping = state.custom_fields.get(ref)
    if mapping is not None:
        return mapping.id
    return jira_system_field_id(ref)


def _screen_field_keys(field_ids: tuple[str, ...] | list[str]) -> set[str]:
    keys: set[str] = set()
    for field_id in field_ids:
        keys.add(field_id)
        keys.add(jira_system_field_id(field_id))
    return keys


def _screen_field_key_from_live(field_id: str) -> str:
    if field_id.startswith("customfield_"):
        return field_id
    return jira_system_field_id(field_id)


def _missing_screen_fields(
    want: Any,
    actual: Any,
    state: StateFile,
) -> list[str]:
    """L21 helper: declared screen fields (aliases) whose resolved Jira field
    id is missing from the reflected screen. Implicit ``fields=`` screens
    match across every live tab. Named ``tabs=`` screens match the live tab
    of the same name. Resolution goes through state (custom-field alias →
    id); anything else is normalized to Jira's system-field id the same way
    ``op.add_screen_tab_field`` writes it."""
    missing: list[str] = []
    explicit = bool(getattr(want, "explicit_tabs", False))
    live_by_name = {tab.name: tab for tab in actual.tabs}
    screen_fields: set[str] = set()
    for tab in actual.tabs:
        screen_fields.update(tab.fields)
    for tab in want.tabs:
        if explicit:
            live = live_by_name.get(tab.name)
            actual_fields = set(live.fields) if live is not None else set()
        else:
            actual_fields = screen_fields
        live_keys = {jira_system_field_id(live_id) for live_id in actual_fields}
        for ref in tab.field_refs:
            mapping = state.custom_fields.get(ref)
            field_id = mapping.id if mapping is not None else jira_system_field_id(ref)
            if field_id not in live_keys and field_id not in actual_fields:
                missing.append(f"{ref!r} ({field_id!r})")
    return missing


def _fc_field_key(state: StateFile, ref: str) -> str:
    """Key a declared field ref in the same space reflection stores.

    Custom fields resolve through state. System names normalize the way
    ``jira_system_field_id`` does, so ``Summary`` matches a live ``summary``
    and ``Fix Versions`` matches ``fixVersions``.
    """
    mapping = state.custom_fields.get(ref)
    if mapping is not None:
        return mapping.id
    return jira_system_field_id(ref)


def _index_fc_items(actual: Any) -> dict[str, tuple[str, Any]]:
    """Map both the raw field id and its normalized form to ``(raw id, item)``.

    Reflection stores Jira's id (``summary``, ``fixVersions``,
    ``customfield_10042``). Declared system names normalize to the lowercase
    form. Indexing both lets the two meet without stripping underscores out
    of a custom-field id.
    """
    indexed: dict[str, tuple[str, Any]] = {}
    for field_id, item in actual.items.items():
        indexed[field_id] = (field_id, item)
        indexed[jira_system_field_id(field_id)] = (field_id, item)
    return indexed


def _alias_by_custom_field_id(state: StateFile) -> tuple[dict[str, str], set[str]]:
    """``(id → alias, ambiguous ids)``. An id owned by two aliases cannot
    be named portably, so the caller warns and skips it."""
    by_id: dict[str, str] = {}
    ambiguous: set[str] = set()
    for alias, mapping in state.custom_fields.items():
        previous = by_id.get(mapping.id)
        if previous is not None and previous != alias:
            ambiguous.add(mapping.id)
            continue
        by_id[mapping.id] = alias
    for field_id in ambiguous:
        by_id.pop(field_id, None)
    return by_id, ambiguous


def field_configuration_item_changes(
    fc_alias: str,
    want: Any,
    actual: Any,
    state: StateFile,
) -> tuple[list[SetFieldConfigurationItem], list[str]]:
    """Required and hidden flags the next revision must write.

    ``required`` and ``hidden`` are the full desired set. A declared flag
    that Jira does not have is set. A live required or hidden flag the
    schema dropped is cleared. Item descriptions are not managed: a flag
    change carries the live description so the classic PUT does not wipe it.

    A custom field that is required or hidden in Jira but not in state is
    warned and left alone. The migration would have to name a tenant id,
    and that id is not portable.

    Field schemes hide by omission. Reflection records each unassociated
    field as hidden, so a UI hide and a dropped ``hidden`` entry both clear
    through the same path. The alias recorded at apply time is the backstop
    when that registry lookup failed and the snapshot still omits the field.
    """
    indexed = _index_fc_items(actual)
    desired: dict[str, tuple[str, bool, bool]] = {}
    warnings: list[str] = []
    for item in want.items:
        key = _fc_field_key(state, item.field_alias)
        previous = desired.get(key)
        if previous is None:
            desired[key] = (item.field_alias, item.required, item.hidden)
            continue
        alias, required, hidden = previous
        if (required or item.required) and (hidden or item.hidden):
            warnings.append(
                f"field_configuration {fc_alias!r}: {item.field_alias!r} is both required and hidden; hidden wins"
            )
        hidden = hidden or item.hidden
        required = False if hidden else required or item.required
        desired[key] = (alias, required, hidden)

    changes: list[SetFieldConfigurationItem] = []
    seen_raw: set[str] = set()
    for key, (alias, required, hidden) in desired.items():
        live = indexed.get(key)
        description = ""
        if live is not None:
            raw_id, item = live
            seen_raw.add(raw_id)
            if item.required == required and item.hidden == hidden:
                continue
            description = item.description
        changes.append(
            SetFieldConfigurationItem(
                fc_alias=fc_alias,
                field_alias=alias,
                required=required,
                hidden=hidden,
                description=description,
            )
        )

    alias_by_id, ambiguous = _alias_by_custom_field_id(state)
    for raw_id, item in actual.items.items():
        if raw_id in seen_raw or (not item.required and not item.hidden):
            continue
        if raw_id in ambiguous:
            warnings.append(
                f"field_configuration {fc_alias!r}: field id {raw_id!r} is required or hidden in Jira "
                "and maps to more than one alias. Left in place."
            )
            continue
        alias = alias_by_id.get(raw_id)
        if alias is None:
            if raw_id.startswith("customfield_"):
                warnings.append(
                    f"field_configuration {fc_alias!r}: custom field {raw_id!r} is required or hidden "
                    "in Jira but not in state, so the flag cannot be cleared by alias. "
                    "Stamp the field or add it to the schema."
                )
                continue
            alias = raw_id
        changes.append(
            SetFieldConfigurationItem(
                fc_alias=fc_alias,
                field_alias=alias,
                required=False,
                hidden=False,
                description=item.description,
            )
        )
    _emit_remembered_unhides(fc_alias, desired, state, changes)
    changes.sort(key=lambda change: (change.field_alias, change.required, change.hidden))
    return changes, warnings


def _emit_remembered_unhides(
    fc_alias: str,
    desired: dict[str, tuple[str, bool, bool]],
    state: StateFile,
    changes: list[SetFieldConfigurationItem],
) -> None:
    """Re-associate a field stint hid and the schema no longer hides.

    The snapshot on a field scheme does not contain that field. The alias
    recorded at apply time is the only handle that still names it.
    """
    mapping = state.field_configurations.get(fc_alias)
    remembered = tuple(getattr(mapping, "hidden", ()) or ())
    if not remembered:
        return
    still_hidden = {alias for alias, _required, hidden in desired.values() if hidden}
    already = {change.field_alias for change in changes}
    for alias in remembered:
        if alias in still_hidden or alias in already:
            continue
        key = _fc_field_key(state, alias)
        entry = desired.get(key)
        if entry is not None and entry[2]:
            continue
        changes.append(
            SetFieldConfigurationItem(
                fc_alias=fc_alias,
                field_alias=alias,
                required=False,
                hidden=False,
            )
        )


__all__ = [
    "_alias_by_custom_field_id",
    "_emit_remembered_unhides",
    "_fc_field_key",
    "_fcs_mappings_changed",
    "_find_project_by_id",
    "_index_fc_items",
    "_itss_mappings_changed",
    "_maybe_emit_set_scheme",
    "_missing_screen_fields",
    "_screen_field_key",
    "_screen_field_key_from_live",
    "_screen_field_keys",
    "_warn_orphans",
    "field_configuration_item_changes",
]
