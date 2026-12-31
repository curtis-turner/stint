"""Diff project components and versions."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from stint.autogen.diff.changes import (
    AdoptComponent,
    AdoptVersion,
    CreateComponent,
    CreateVersion,
    DeleteComponent,
    DeleteVersion,
    DiffResult,
    ReleaseVersion,
    UpdateComponent,
    UpdateVersion,
)

if TYPE_CHECKING:
    from stint.autogen.desired import DesiredSnapshot
    from stint.state.file import StateFile
    from stint.state.snapshot import Snapshot


def _resolved_lead(lead: str, member_params: dict[str, str] | None) -> str:
    if not lead:
        return ""
    if member_params and lead in member_params:
        return member_params[lead]
    return lead


def _live_components_by_project_name(snapshot: Snapshot) -> dict[tuple[str, str], Any]:
    found: dict[tuple[str, str], Any] = {}
    for item in (snapshot.components or {}).values():
        found[(item.project_key, item.name.casefold())] = item
    return found


def _live_versions_by_project_name(snapshot: Snapshot) -> dict[tuple[str, str], Any]:
    found: dict[tuple[str, str], Any] = {}
    for item in (snapshot.versions or {}).values():
        found[(item.project_key, item.name.casefold())] = item
    return found


def _replacement(replacements: dict[str, str], alias: str, live_name: str) -> str:
    return replacements.get(alias) or replacements.get(live_name) or ""


def _diff_components(
    r: DiffResult,
    desired: DesiredSnapshot,
    snapshot: Snapshot,
    state: StateFile,
    allow_delete: bool = False,
    member_params: dict[str, str] | None = None,
) -> None:
    live_by_id = snapshot.components or {}
    live_by_name = _live_components_by_project_name(snapshot)
    for alias, want in desired.components.items():
        match = live_by_name.get((want.project, want.name.casefold()))
        if alias not in state.components:
            if match is None:
                r.changes.append(
                    CreateComponent(
                        alias=alias,
                        name=want.name,
                        project_alias=want.project,
                        description=want.description,
                        lead=want.lead,
                        assignee_type=want.assignee_type,
                    )
                )
            else:
                r.changes.append(
                    AdoptComponent(
                        alias=alias,
                        name=match.name,
                        project_alias=want.project,
                        component_id=match.id,
                    )
                )
                _append_component_update(r, alias, want, match, member_params)
            continue
        stored = state.components[alias]
        live = live_by_id.get(stored.id)
        if live is None:
            r.warnings.append(
                f"component {alias!r}: state references id {stored.id!r} but it is not in Jira (out-of-band delete?)."
            )
            continue
        if stored.project and stored.project != want.project:
            r.warnings.append(
                f"component {alias!r} is tracked on project {stored.project!r} but the schema "
                f"declares project {want.project!r}. Jira cannot move a component between projects."
            )
            continue
        _append_component_update(r, alias, want, live, member_params)
    for alias in sorted(state.components):
        if alias in desired.components:
            continue
        stored = state.components[alias]
        live = live_by_id.get(stored.id)
        if live is None:
            r.warnings.append(
                f"component {alias!r}: state references id {stored.id!r} but it is not in Jira (out-of-band delete?)."
            )
            continue
        migrate_to = _replacement(desired.component_replacements, alias, live.name)
        in_use = live.issue_count > 0
        if not allow_delete:
            extra = ""
            if in_use and not migrate_to:
                extra = (
                    f" If issues still use it, set ComponentReplacement(dropped={alias!r}, migrate_to=...) "
                    "to a remaining component so those issues move."
                )
            elif migrate_to:
                extra = f" Apply will move remaining issues to {migrate_to!r}."
            r.warnings.append(
                f"component {alias!r} is in state but not in the schema. Re-run with --allow-delete to remove.{extra}"
            )
            continue
        if in_use and not migrate_to:
            r.warnings.append(
                f"component {alias!r} still has issues and has no ComponentReplacement. "
                f"Set ComponentReplacement(dropped={alias!r}, migrate_to=...) to a remaining component "
                "so those issues move, then re-run with --allow-delete."
            )
            continue
        r.changes.append(DeleteComponent(alias=alias, migrate_to=migrate_to))


def _append_component_update(
    r: DiffResult,
    alias: str,
    want: Any,
    live: Any,
    member_params: dict[str, str] | None,
) -> None:
    name_change = want.name if live.name != want.name else None
    desc_change = want.description if want.description != live.description else None
    want_lead = _resolved_lead(want.lead, member_params)
    lead_change = want.lead if want.lead and want_lead != live.lead_account_id else None
    assignee_change = want.assignee_type if want.assignee_type != live.assignee_type else None
    if name_change is None and desc_change is None and lead_change is None and assignee_change is None:
        return
    r.changes.append(
        UpdateComponent(
            alias=alias,
            name=name_change,
            description=desc_change,
            lead=lead_change,
            assignee_type=assignee_change,
        )
    )


def _diff_versions(
    r: DiffResult,
    desired: DesiredSnapshot,
    snapshot: Snapshot,
    state: StateFile,
    allow_delete: bool = False,
) -> None:
    live_by_id = snapshot.versions or {}
    live_by_name = _live_versions_by_project_name(snapshot)
    for alias, want in desired.versions.items():
        match = live_by_name.get((want.project, want.name.casefold()))
        if alias not in state.versions:
            if match is None:
                r.changes.append(
                    CreateVersion(
                        alias=alias,
                        name=want.name,
                        project_alias=want.project,
                        description=want.description,
                        start_date=want.start_date,
                        release_date=want.release_date,
                        released=want.released,
                        archived=want.archived,
                    )
                )
            else:
                r.changes.append(
                    AdoptVersion(
                        alias=alias,
                        name=match.name,
                        project_alias=want.project,
                        version_id=match.id,
                    )
                )
                _append_version_update(r, alias, want, match)
            continue
        stored = state.versions[alias]
        live = live_by_id.get(stored.id)
        if live is None:
            r.warnings.append(
                f"version {alias!r}: state references id {stored.id!r} but it is not in Jira (out-of-band delete?)."
            )
            continue
        if stored.project and stored.project != want.project:
            r.warnings.append(
                f"version {alias!r} is tracked on project {stored.project!r} but the schema "
                f"declares project {want.project!r}. Jira cannot move a version between projects."
            )
            continue
        _append_version_update(r, alias, want, live)
    for alias in sorted(state.versions):
        if alias in desired.versions:
            continue
        stored = state.versions[alias]
        live = live_by_id.get(stored.id)
        if live is None:
            r.warnings.append(
                f"version {alias!r}: state references id {stored.id!r} but it is not in Jira (out-of-band delete?)."
            )
            continue
        migrate_to = _replacement(desired.version_replacements, alias, live.name)
        in_use = live.issue_count > 0
        if not allow_delete:
            extra = ""
            if in_use and not migrate_to:
                extra = (
                    f" If issues still use it, set VersionReplacement(dropped={alias!r}, migrate_to=...) "
                    "to a remaining version so those issues move."
                )
            elif migrate_to:
                extra = f" Apply will move remaining issues to {migrate_to!r}."
            r.warnings.append(
                f"version {alias!r} is in state but not in the schema. Re-run with --allow-delete to remove.{extra}"
            )
            continue
        if in_use and not migrate_to:
            r.warnings.append(
                f"version {alias!r} still has issues and has no VersionReplacement. "
                f"Set VersionReplacement(dropped={alias!r}, migrate_to=...) to a remaining version "
                "so those issues move, then re-run with --allow-delete."
            )
            continue
        r.changes.append(DeleteVersion(alias=alias, migrate_to=migrate_to))


def _append_version_update(r: DiffResult, alias: str, want: Any, live: Any) -> None:
    name_change = want.name if live.name != want.name else None
    desc_change = want.description if want.description != live.description else None
    start_change = want.start_date if want.start_date and want.start_date != live.start_date else None
    release_change = want.release_date if want.release_date and want.release_date != live.release_date else None
    archived_change = want.archived if want.archived != live.archived else None
    released_flip = want.released and not live.released
    other = any(
        value is not None for value in (name_change, desc_change, start_change, release_change, archived_change)
    )
    unrelease = (not want.released) and live.released
    if released_flip and not other and not unrelease:
        r.changes.append(ReleaseVersion(alias=alias, release_date=want.release_date or None))
        return
    released_change = want.released if want.released != live.released else None
    if not other and released_change is None:
        return
    r.changes.append(
        UpdateVersion(
            alias=alias,
            name=name_change,
            description=desc_change,
            start_date=start_change,
            release_date=release_change,
            released=released_change,
            archived=archived_change,
        )
    )
