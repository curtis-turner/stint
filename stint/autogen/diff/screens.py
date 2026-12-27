"""Diff screens and screen schemes."""

from __future__ import annotations

from typing import TYPE_CHECKING

from stint.autogen.desired import (
    DesiredSnapshot,
)

if TYPE_CHECKING:
    from stint.state.file import StateFile
    from stint.state.snapshot import Snapshot

from stint.autogen.diff.changes import DiffResult
from stint.autogen.diff.simple import diff_kind


# ── Screens ──────────────────────────────────────────────────────────
def _diff_screens(
    r: DiffResult,
    desired: DesiredSnapshot,
    snapshot: Snapshot,
    state: StateFile,
    allow_delete: bool,
) -> None:
    diff_kind(r, desired, snapshot, state, allow_delete, "screen")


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
