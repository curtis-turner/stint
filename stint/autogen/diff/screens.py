"""Diff screens and screen schemes."""

from __future__ import annotations

from typing import TYPE_CHECKING

from stint.autogen.desired import (
    DesiredSnapshot,
)

if TYPE_CHECKING:
    from stint.state.file import StateFile
    from stint.state.snapshot import Snapshot

from stint.autogen.diff._helpers import (
    _itss_mappings_changed,
    _screen_field_key,
    _screen_field_key_from_live,
    _screen_field_keys,
    _warn_orphans,
)
from stint.autogen.diff.changes import (
    AddScreenTab,
    AddScreenTabField,
    CreateIssueTypeScreenScheme,
    CreateScreen,
    CreateScreenScheme,
    DeleteIssueTypeScreenScheme,
    DeleteScreen,
    DeleteScreenScheme,
    DiffResult,
    UpdateIssueTypeScreenScheme,
    UpdateScreen,
    UpdateScreenScheme,
)


# ── Screens ──────────────────────────────────────────────────────────
def _diff_screens(
    r: DiffResult,
    desired: DesiredSnapshot,
    snapshot: Snapshot,
    state: StateFile,
    allow_delete: bool,
) -> None:
    for alias, want in desired.screens.items():
        if alias not in state.screens:
            r.changes.append(
                CreateScreen(
                    alias=alias,
                    name=want.name,
                    description=want.description,
                )
            )
            # Always one tab "Fields" in 0.1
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
            continue
        existing_id = state.screens[alias].id
        actual = snapshot.screens.get(existing_id)
        if actual is None:
            r.warnings.append(f"screen {alias!r}: state references id {existing_id!r} but it's not present in Jira")
            continue
        name_change = want.name if actual.name != want.name else None
        desc_change = want.description if actual.description != want.description else None
        if name_change is not None or desc_change is not None:
            r.changes.append(
                UpdateScreen(
                    alias=alias,
                    name=name_change,
                    description=desc_change,
                )
            )
        # L21: tab/field membership of existing screens used to be a silent
        # gap ("no changes detected" while members had drifted). Declared
        # fields missing from the reflected screen ARE actionable in the
        # add direction — emit AddScreenTabField so a guard's fields land
        # on the Edit screen without a hand-written migration (removals
        # stay warning-only: no op removes, and silently dropping a
        # reflected field would break adoption).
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
            # Declared screens still model one implicit "Fields" tab.
            # Stamped screens keep Jira's live tab name (often "Field Tab").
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

    if allow_delete:
        for alias in sorted(state.screens):
            if alias not in desired.screens:
                r.changes.append(DeleteScreen(alias=alias))
    else:
        _warn_orphans(r, "screen", state.screens, desired.screens)


# ── Screen schemes ───────────────────────────────────────────────────
def _diff_screen_schemes(
    r: DiffResult,
    desired: DesiredSnapshot,
    snapshot: Snapshot,
    state: StateFile,
    allow_delete: bool,
) -> None:
    for alias, want in desired.screen_schemes.items():
        if alias not in state.screen_schemes:
            r.changes.append(
                CreateScreenScheme(
                    alias=alias,
                    name=want.name,
                    description=want.description,
                    screens=dict(want.screens),
                )
            )
            continue
        existing_id = state.screen_schemes[alias].id
        actual = snapshot.screen_schemes.get(existing_id)
        if actual is None:
            r.warnings.append(
                f"screen_scheme {alias!r}: state references id {existing_id!r} but it's not present in Jira"
            )
            continue
        name_change = want.name if actual.name != want.name else None
        desc_change = want.description if actual.description != want.description else None
        # Resolve want.screens (op → screen alias) to Jira IDs for comparison
        want_screens_ids: dict[str, str] = {}
        for screen_op, screen_alias in want.screens.items():
            screen_mapping = state.screens.get(screen_alias)
            if screen_mapping is not None:
                want_screens_ids[screen_op] = screen_mapping.id
            # else: schema references a screen not in state — handled by
            # the screen's own diff (will be created in this same migration).
        screens_change = dict(want.screens) if want_screens_ids != actual.mappings else None
        if name_change is not None or desc_change is not None or screens_change is not None:
            r.changes.append(
                UpdateScreenScheme(
                    alias=alias,
                    name=name_change,
                    description=desc_change,
                    screens=screens_change,
                )
            )

    if allow_delete:
        for alias in sorted(state.screen_schemes):
            if alias not in desired.screen_schemes:
                r.changes.append(DeleteScreenScheme(alias=alias))
    else:
        _warn_orphans(r, "screen_scheme", state.screen_schemes, desired.screen_schemes)


# ── ITSS ─────────────────────────────────────────────────────────────
def _diff_itss(
    r: DiffResult,
    desired: DesiredSnapshot,
    snapshot: Snapshot,
    state: StateFile,
    allow_delete: bool,
) -> None:
    for alias, want in desired.issuetype_screen_schemes.items():
        if alias not in state.issuetype_screen_schemes:
            r.changes.append(
                CreateIssueTypeScreenScheme(
                    alias=alias,
                    name=want.name,
                    description=want.description,
                    mappings=dict(want.mappings),
                )
            )
            continue
        existing_id = state.issuetype_screen_schemes[alias].id
        actual = snapshot.issuetype_screen_schemes.get(existing_id)
        if actual is None:
            r.warnings.append(
                f"issuetype_screen_scheme {alias!r}: state references id {existing_id!r} but it's not present in Jira"
            )
            continue
        name_change = want.name if actual.name != want.name else None
        desc_change = want.description if actual.description != want.description else None
        mappings_change = _itss_mappings_changed(want, actual, state)
        if name_change is not None or desc_change is not None or mappings_change is not None:
            r.changes.append(
                UpdateIssueTypeScreenScheme(
                    alias=alias,
                    name=name_change,
                    description=desc_change,
                    mappings=mappings_change,
                )
            )

    if allow_delete:
        for alias in sorted(state.issuetype_screen_schemes):
            if alias not in desired.issuetype_screen_schemes:
                r.changes.append(DeleteIssueTypeScreenScheme(alias=alias))
    else:
        _warn_orphans(
            r,
            "issuetype_screen_scheme",
            state.issuetype_screen_schemes,
            desired.issuetype_screen_schemes,
        )


__all__ = [
    "_diff_screens",
    "_diff_screen_schemes",
    "_diff_itss",
]
