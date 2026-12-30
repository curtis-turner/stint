"""Diff screens and screen schemes."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from stint.autogen.desired import (
    DesiredSnapshot,
)

if TYPE_CHECKING:
    from stint.state.file import StateFile
    from stint.state.snapshot import Snapshot

from stint.autogen.diff._helpers import (
    _alias_by_custom_field_id,
    _screen_field_key,
    _screen_field_key_from_live,
    _screen_field_keys,
)
from stint.autogen.diff.changes import (
    AddScreenTab,
    AddScreenTabField,
    DiffResult,
    RemoveScreenTab,
    RemoveScreenTabField,
)
from stint.autogen.diff.simple import diff_kind
from stint.schema.screen import IMPLICIT_SCREEN_TAB


def _live_alias_for_field(state: Any, field_id: str) -> str:
    alias_by_id, _ambiguous = _alias_by_custom_field_id(state)
    return alias_by_id.get(field_id, field_id)


def _target_live_tab(want: Any, actual: Any, declared_name: str) -> Any | None:
    for tab in actual.tabs:
        if tab.name == declared_name:
            return tab
    if not getattr(want, "explicit_tabs", False) and declared_name == IMPLICIT_SCREEN_TAB and actual.tabs:
        return actual.tabs[0]
    return None


def _emit_tab_creates(r: DiffResult, alias: str, want: Any) -> None:
    for tab in want.tabs:
        r.changes.append(AddScreenTab(screen_alias=alias, tab_name=tab.name))
        for field_ref in tab.field_refs:
            r.changes.append(
                AddScreenTabField(
                    screen_alias=alias,
                    tab_name=tab.name,
                    field_alias=field_ref,
                )
            )


def _sync_existing_screen(
    r: DiffResult,
    alias: str,
    want: Any,
    actual: Any,
    state: Any,
    allow_delete: bool,
) -> None:
    missing_adds: list[tuple[str, str]] = []
    missing_only: list[str] = []
    explicit = bool(getattr(want, "explicit_tabs", False))
    screen_keys: set[str] = set()
    if not explicit:
        for live_tab in actual.tabs:
            screen_keys.update(_screen_field_keys(live_tab.fields))

    for tab in want.tabs:
        live = _target_live_tab(want, actual, tab.name)
        if live is None:
            r.changes.append(AddScreenTab(screen_alias=alias, tab_name=tab.name))
            target_name = tab.name
            live_fields: tuple[str, ...] = ()
        else:
            target_name = live.name
            live_fields = live.fields
        live_keys = screen_keys if not explicit else _screen_field_keys(live_fields)
        for ref in tab.field_refs:
            field_id = _screen_field_key(state, ref)
            if field_id not in live_keys and _screen_field_key_from_live(field_id) not in live_keys:
                missing_adds.append((target_name, ref))
                missing_only.append(f"{ref!r} ({field_id!r})")

    for tab_name, ref in missing_adds:
        r.changes.append(
            AddScreenTabField(
                screen_alias=alias,
                tab_name=tab_name,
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
    extras: list[tuple[str, str]] = []
    extra_tabs: list[str] = []
    added_tabs = sum(1 for tab in want.tabs if _target_live_tab(want, actual, tab.name) is None)
    if explicit:
        declared_by_tab = {tab.name: {_screen_field_key(state, ref) for ref in tab.field_refs} for tab in want.tabs}
        for live_tab in actual.tabs:
            tab_declared = declared_by_tab.get(live_tab.name)
            if tab_declared is None:
                extra_tabs.append(live_tab.name)
                continue
            for field_id in live_tab.fields:
                live_key = _screen_field_key_from_live(field_id)
                if live_key in tab_declared:
                    continue
                if live_key in declared_keys:
                    # Declared on another tab: move it even without
                    # --allow-delete. Jira refuses to add a field that is
                    # already on the screen.
                    r.changes.append(
                        RemoveScreenTabField(
                            screen_alias=alias,
                            tab_name=live_tab.name,
                            field_alias=_live_alias_for_field(state, field_id),
                        )
                    )
                    continue
                extras.append((live_tab.name, field_id))
    else:
        for live_tab in actual.tabs:
            for field_id in live_tab.fields:
                if _screen_field_key_from_live(field_id) not in declared_keys:
                    extras.append((live_tab.name, field_id))

    extra_ids = sorted({field_id for _tab, field_id in extras})
    if extras:
        if allow_delete:
            for tab_name, field_id in extras:
                r.changes.append(
                    RemoveScreenTabField(
                        screen_alias=alias,
                        tab_name=tab_name,
                        field_alias=_live_alias_for_field(state, field_id),
                    )
                )
        else:
            r.warnings.append(
                f"screen {alias!r}: field(s) {', '.join(extra_ids)} are on the live screen "
                f"but not declared. Re-run with --allow-delete to remove."
            )
    if extra_tabs:
        extra_tabs_sorted = sorted(extra_tabs)
        if allow_delete:
            remaining = len(actual.tabs) + added_tabs - len(extra_tabs)
            if remaining < 1:
                r.warnings.append(
                    f"screen {alias!r}: tab(s) {', '.join(extra_tabs_sorted)} are on the live "
                    f"screen but not declared; Jira requires at least one tab, so they were kept"
                )
            else:
                for tab_name in extra_tabs_sorted:
                    r.changes.append(RemoveScreenTab(screen_alias=alias, tab_name=tab_name))
        else:
            r.warnings.append(
                f"screen {alias!r}: tab(s) {', '.join(extra_tabs_sorted)} are on the live "
                f"screen but not declared. Re-run with --allow-delete to remove."
            )


def _diff_screen_membership(
    r: DiffResult,
    desired: DesiredSnapshot,
    snapshot: Snapshot,
    state: StateFile,
    allow_delete: bool,
) -> None:
    for alias, want in desired.screens.items():
        if alias not in state.screens:
            _emit_tab_creates(r, alias, want)
            continue
        actual = snapshot.screens.get(state.screens[alias].id)
        if actual is None:
            continue
        _sync_existing_screen(r, alias, want, actual, state, allow_delete)


# ── Screens ──────────────────────────────────────────────────────────
def _diff_screens(
    r: DiffResult,
    desired: DesiredSnapshot,
    snapshot: Snapshot,
    state: StateFile,
    allow_delete: bool,
) -> None:
    diff_kind(r, desired, snapshot, state, allow_delete, "screen")
    _diff_screen_membership(r, desired, snapshot, state, allow_delete)


# ── Screen schemes ───────────────────────────────────────────────────
def _diff_screen_schemes(
    r: DiffResult,
    desired: DesiredSnapshot,
    snapshot: Snapshot,
    state: StateFile,
    allow_delete: bool,
) -> None:
    diff_kind(r, desired, snapshot, state, allow_delete, "screen_scheme")


# ── ITSS ─────────────────────────────────────────────────────────────
def _diff_itss(
    r: DiffResult,
    desired: DesiredSnapshot,
    snapshot: Snapshot,
    state: StateFile,
    allow_delete: bool,
) -> None:
    diff_kind(r, desired, snapshot, state, allow_delete, "issuetype_screen_scheme")


__all__ = [
    "_diff_itss",
    "_diff_screen_schemes",
    "_diff_screens",
]
