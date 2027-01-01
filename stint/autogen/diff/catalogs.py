"""Diff declared priorities and resolutions against the tenant catalogs."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from stint.autogen.desired import DesiredSnapshot
from stint.autogen.diff.changes import (
    AdoptPriority,
    AdoptResolution,
    CreatePriority,
    CreateResolution,
    DiffResult,
    UpdatePriority,
    UpdateResolution,
)

if TYPE_CHECKING:
    from stint.state.file import StateFile
    from stint.state.snapshot import Snapshot


def _live_by_fold(catalog: Any) -> dict[str, Any]:
    live: dict[str, Any] = {}
    for item in (catalog or {}).values():
        name = str(getattr(item, "name", "") or "")
        if name:
            live[name.casefold()] = item
    return live


def _diff_priorities(
    r: DiffResult,
    desired: DesiredSnapshot,
    snapshot: Snapshot,
    state: StateFile,
    allow_delete: bool = False,
) -> None:
    """Create, adopt, or update declared priorities. Dropping a declaration
    never deletes: catalog deletes need a replacement issue migration and
    are outside this slice.
    """
    live = _live_by_fold(snapshot.priorities)
    for alias, want in desired.priorities.items():
        match = live.get(want.name.casefold())
        if alias not in state.priorities:
            if match is None:
                r.changes.append(
                    CreatePriority(
                        alias=alias,
                        name=want.name,
                        description=want.description,
                        status_color=want.status_color,
                    )
                )
            else:
                r.changes.append(AdoptPriority(alias=alias, name=match.name, priority_id=match.id))
                name_change = want.name if match.name != want.name else None
                desc_change = want.description if want.description and want.description != match.description else None
                color_change = (
                    want.status_color if want.status_color and want.status_color != match.status_color else None
                )
                if name_change is not None or desc_change is not None or color_change is not None:
                    r.changes.append(
                        UpdatePriority(
                            alias=alias,
                            name=name_change,
                            description=desc_change,
                            status_color=color_change,
                        )
                    )
            continue
        stored_id = state.priorities[alias].id
        actual = snapshot.priorities.get(stored_id)
        if actual is None:
            r.warnings.append(
                f"priority {alias!r}: state references id {stored_id!r} but it is not in Jira (out-of-band delete?)."
            )
            continue
        name_change = want.name if actual.name != want.name else None
        desc_change = want.description if want.description and want.description != actual.description else None
        color_change = want.status_color if want.status_color and want.status_color != actual.status_color else None
        if name_change is not None or desc_change is not None or color_change is not None:
            r.changes.append(
                UpdatePriority(
                    alias=alias,
                    name=name_change,
                    description=desc_change,
                    status_color=color_change,
                )
            )
    for alias in sorted(state.priorities):
        if alias in desired.priorities:
            continue
        stored_id = state.priorities[alias].id
        if stored_id not in (snapshot.priorities or {}):
            r.warnings.append(
                f"priority {alias!r}: state references id {stored_id!r} but it is not in Jira (out-of-band delete?)."
            )
            continue
        extra = " --allow-delete does not remove catalog entries." if allow_delete else ""
        r.warnings.append(
            f"priority {alias!r} is in state but not in the schema. The live priority stays in place.{extra}"
        )


def _diff_resolutions(
    r: DiffResult,
    desired: DesiredSnapshot,
    snapshot: Snapshot,
    state: StateFile,
    allow_delete: bool = False,
) -> None:
    """Create, adopt, or update declared resolutions. Dropping a declaration
    never deletes.
    """
    live = _live_by_fold(snapshot.resolutions)
    for alias, want in desired.resolutions.items():
        match = live.get(want.name.casefold())
        if alias not in state.resolutions:
            if match is None:
                r.changes.append(CreateResolution(alias=alias, name=want.name, description=want.description))
            else:
                r.changes.append(AdoptResolution(alias=alias, name=match.name, resolution_id=match.id))
                name_change = want.name if match.name != want.name else None
                desc_change = want.description if want.description and want.description != match.description else None
                if name_change is not None or desc_change is not None:
                    r.changes.append(UpdateResolution(alias=alias, name=name_change, description=desc_change))
            continue
        stored_id = state.resolutions[alias].id
        actual = snapshot.resolutions.get(stored_id)
        if actual is None:
            r.warnings.append(
                f"resolution {alias!r}: state references id {stored_id!r} but it is not in Jira (out-of-band delete?)."
            )
            continue
        name_change = want.name if actual.name != want.name else None
        desc_change = want.description if want.description and want.description != actual.description else None
        if name_change is not None or desc_change is not None:
            r.changes.append(UpdateResolution(alias=alias, name=name_change, description=desc_change))
    for alias in sorted(state.resolutions):
        if alias in desired.resolutions:
            continue
        stored_id = state.resolutions[alias].id
        if stored_id not in (snapshot.resolutions or {}):
            r.warnings.append(
                f"resolution {alias!r}: state references id {stored_id!r} but it is not in Jira (out-of-band delete?)."
            )
            continue
        extra = " --allow-delete does not remove catalog entries." if allow_delete else ""
        r.warnings.append(
            f"resolution {alias!r} is in state but not in the schema. The live resolution stays in place.{extra}"
        )
