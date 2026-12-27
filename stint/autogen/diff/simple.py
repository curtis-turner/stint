"""Table-driven simple diffs.

Walks ``OBJECT_SPECS`` for kinds whose create/update/delete path is
attribute comparison plus optional hooks (screen membership, field
configuration items, scheme mappings).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import stint.autogen.diff.changes as change_mod
from stint.autogen.desired import DesiredSnapshot
from stint.autogen.diff._helpers import (
    _fcs_mappings_changed,
    _itss_mappings_changed,
    _screen_field_key,
    _screen_field_key_from_live,
    _screen_field_keys,
    _warn_orphans,
    field_configuration_item_changes,
)
from stint.autogen.diff.changes import (
    AddScreenTab,
    AddScreenTabField,
    DiffResult,
    SetFieldConfigurationItem,
)
from stint.autogen.spec import OBJECT_SPEC_BY_KIND, ObjectSpec


def _change_cls(name: str | None) -> type:
    assert name is not None
    return getattr(change_mod, name)


if TYPE_CHECKING:
    from stint.state.file import StateFile
    from stint.state.snapshot import Snapshot

ExtraUpdate = Callable[[Any, Any, Any], dict[str, Any]]
Hook = Callable[..., None]


def _create_change(spec: ObjectSpec, alias: str, want: Any) -> Any:
    kwargs: dict[str, Any] = {"alias": alias}
    for field in spec.create_fields:
        value = getattr(want, field)
        if field in spec.copy_create_fields:
            value = dict(value)
        kwargs[field] = value
    return _change_cls(spec.create_cls)(**kwargs)


def _screen_scheme_screens(want: Any, actual: Any, state: Any) -> dict[str, Any]:
    want_screens_ids: dict[str, str] = {}
    for screen_op, screen_alias in want.screens.items():
        screen_mapping = state.screens.get(screen_alias)
        if screen_mapping is not None:
            want_screens_ids[screen_op] = screen_mapping.id
    screens_change = dict(want.screens) if want_screens_ids != actual.mappings else None
    return {"screens": screens_change}


def _itss_mappings(want: Any, actual: Any, state: Any) -> dict[str, Any]:
    return {"mappings": _itss_mappings_changed(want, actual, state)}


def _fcs_mappings(want: Any, actual: Any, state: Any) -> dict[str, Any]:
    return {"mappings": _fcs_mappings_changed(want, actual, state)}


def _its_members(want: Any, actual: Any, state: Any) -> dict[str, Any]:
    desired_ids: list[str] = []
    for it_alias in want.issuetypes:
        mapping = state.issuetypes.get(it_alias)
        if mapping is None:
            desired_ids = []
            break
        desired_ids.append(mapping.id)
    members_change: tuple[str, ...] | None = None
    if desired_ids and tuple(desired_ids) != tuple(actual.issuetype_ids):
        members_change = want.issuetypes
    default_m = state.issuetypes.get(want.default_issuetype)
    default_change: str | None = None
    if default_m is not None and actual.default_issuetype_id != default_m.id:
        default_change = want.default_issuetype
    return {"issuetypes": members_change, "default_issuetype": default_change}


def _after_create_screen(r: DiffResult, alias: str, want: Any, _state: Any) -> None:
    tab = want.tabs[0]
    r.changes.append(AddScreenTab(screen_alias=alias, tab_name=tab.name))
    for field_ref in tab.field_refs:
        r.changes.append(
            AddScreenTabField(
                screen_alias=alias,
                tab_name=tab.name,
                field_alias=field_ref,
            )
        )


def _after_create_field_configuration(r: DiffResult, alias: str, want: Any, _state: Any) -> None:
    for item in want.items:
        r.changes.append(
            SetFieldConfigurationItem(
                fc_alias=alias,
                field_alias=item.field_alias,
                required=item.required,
                hidden=item.hidden,
            )
        )


def _before_update_field_configuration(
    r: DiffResult,
    alias: str,
    want: Any,
    actual: Any,
    state: Any,
) -> None:
    item_changes, item_warnings = field_configuration_item_changes(alias, want, actual, state)
    r.changes.extend(item_changes)
    r.warnings.extend(item_warnings)


def _after_update_screen(
    r: DiffResult,
    alias: str,
    want: Any,
    actual: Any,
    state: Any,
) -> None:
    missing_adds: list[tuple[str, str]] = []
    missing_only: list[str] = []
    for tab in want.tabs:
        for ref in tab.field_refs:
            field_id = _screen_field_key(state, ref)
            on_screen = any(field_id in _screen_field_keys(t.fields) for t in actual.tabs)
            if not on_screen:
                missing_adds.append((tab.name, ref))
                missing_only.append(f"{ref!r} ({field_id!r})")
    live_tab_names = {tab.name for tab in actual.tabs}
    first_live_tab = actual.tabs[0].name if actual.tabs else None
    for tab_name, ref in missing_adds:
        target_tab = tab_name
        if tab_name not in live_tab_names and first_live_tab is not None:
            target_tab = first_live_tab
        r.changes.append(
            AddScreenTabField(
                screen_alias=alias,
                tab_name=target_tab,
                field_alias=ref,
            )
        )
    if missing_only:
        r.warnings.append(
            f"screen {alias!r}: declared field(s) {', '.join(missing_only)} "
            f"were not on the reflected screen in Jira — add(s) were emitted "
            f"onto their declared tab(s)"
        )
    declared_keys = {_screen_field_key(state, ref) for tab in want.tabs for ref in tab.field_refs}
    extras = sorted(
        {
            field_id
            for tab in actual.tabs
            for field_id in tab.fields
            if _screen_field_key_from_live(field_id) not in declared_keys
        }
    )
    if extras:
        r.warnings.append(
            f"screen {alias!r}: field(s) {', '.join(extras)} are on the live screen "
            f"but not declared — removals are not emitted; the live screen keeps them"
        )


_AFTER_CREATE: dict[str, Hook] = {
    "screen": _after_create_screen,
    "field_configuration": _after_create_field_configuration,
}
_BEFORE_UPDATE: dict[str, Hook] = {
    "field_configuration": _before_update_field_configuration,
}
_AFTER_UPDATE: dict[str, Hook] = {
    "screen": _after_update_screen,
}
_EXTRA_UPDATE: dict[str, ExtraUpdate] = {
    "screen_scheme": _screen_scheme_screens,
    "issuetype_scheme": _its_members,
    "issuetype_screen_scheme": _itss_mappings,
    "field_configuration_scheme": _fcs_mappings,
}


def diff_simple(
    r: DiffResult,
    desired: DesiredSnapshot,
    snapshot: Snapshot,
    state: StateFile,
    allow_delete: bool,
    spec: ObjectSpec,
) -> None:
    """Create / compare / delete one simple object kind from its spec."""
    desired_table = getattr(desired, spec.desired_attr)
    state_table = getattr(state, spec.state_attr)
    snapshot_table = getattr(snapshot, spec.snapshot_attr)
    after_create = _AFTER_CREATE.get(spec.kind)
    before_update = _BEFORE_UPDATE.get(spec.kind)
    after_update = _AFTER_UPDATE.get(spec.kind)
    extra_update = _EXTRA_UPDATE.get(spec.kind)

    for alias, want in desired_table.items():
        if alias not in state_table:
            r.changes.append(_create_change(spec, alias, want))
            if after_create is not None:
                after_create(r, alias, want, state)
            continue
        existing_id = state_table[alias].id
        actual = snapshot_table.get(existing_id)
        if actual is None:
            r.warnings.append(
                f"{spec.kind} {alias!r}: state references id {existing_id!r} but it's not present in Jira"
            )
            continue
        if before_update is not None:
            before_update(r, alias, want, actual, state)
        update_kwargs: dict[str, Any] = {"alias": alias}
        changed = False
        for field in spec.compare_fields:
            want_val = getattr(want, field)
            actual_val = getattr(actual, field)
            if actual_val != want_val:
                update_kwargs[field] = want_val
                changed = True
            else:
                update_kwargs[field] = None
        if extra_update is not None:
            extra = extra_update(want, actual, state)
            update_kwargs.update(extra)
            if any(value is not None for value in extra.values()):
                changed = True
        if changed:
            r.changes.append(_change_cls(spec.update_cls)(**update_kwargs))
        if after_update is not None:
            after_update(r, alias, want, actual, state)

    if allow_delete:
        delete_cls = _change_cls(spec.delete_cls)
        for alias in sorted(state_table):
            if alias not in desired_table:
                r.changes.append(delete_cls(alias=alias))
    else:
        _warn_orphans(r, spec.kind, state_table, desired_table)


def diff_kind(
    r: DiffResult,
    desired: DesiredSnapshot,
    snapshot: Snapshot,
    state: StateFile,
    allow_delete: bool,
    kind: str,
) -> None:
    diff_simple(r, desired, snapshot, state, allow_delete, OBJECT_SPEC_BY_KIND[kind])
