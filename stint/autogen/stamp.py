"""Brownfield: bring existing Jira objects under stint management.

Reads schema declarations (registry) and a reflected snapshot, matches each
declared alias to an existing Jira object by display name (or `key` for
projects), and populates the state file with the matched id mappings.

Performs NO writes to Jira. The result is a state file that subsequent
`stint revision --autogenerate` calls can diff against.

Matching strategy:
  - CustomField:        match by name
  - IssueType:          match by name
  - Screen:             match by name (populates tab_ids from snapshot)
  - ScreenScheme:       match by name
  - FieldConfiguration: match by name
  - Project:            match by key (more reliable than name)
  - ITSS / FCS:         match by the synthesized name from desired snapshot
                        (e.g. "PLAT Issue Type Screen Scheme")
  - Permission / security schemes, workflows, workflow schemes, and
    automation rules: match by name
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from stint.autogen.desired import build_desired_snapshot
from stint.roles import casefold_role_index
from stint.state.file import (
    AutomationRuleMapping,
    CustomFieldMapping,
    FieldConfigurationMapping,
    PermissionSchemeMapping,
    ProjectMapping,
    ScreenMapping,
    SecuritySchemeMapping,
    SimpleMapping,
    WorkflowMapping,
    WorkflowSchemeMapping,
)

if TYPE_CHECKING:
    from stint.registry import Registry
    from stint.state.file import StateFile
    from stint.state.snapshot import Snapshot


@dataclass
class StampReport:
    matched: list[tuple[str, str, str]] = field(default_factory=list)
    # (object_type, alias, jira_id)
    unmatched: list[tuple[str, str]] = field(default_factory=list)
    # (object_type, alias)
    skipped: list[tuple[str, str, str]] = field(default_factory=list)
    # (object_type, alias, reason) — already in state with different id, etc.


def stamp(
    state: StateFile,
    snapshot: Snapshot,
    *,
    registry: Registry | None = None,
) -> StampReport:
    """Mutate `state` in place to absorb existing Jira objects that match
    aliases declared in the registry. Returns a report of what happened.
    """
    desired = build_desired_snapshot(registry)
    report = StampReport()

    snapshot_to_use = snapshot.snapshot if hasattr(snapshot, "snapshot") else snapshot
    _stamp_custom_fields(state, snapshot_to_use, desired, report)
    _stamp_issuetypes(state, snapshot_to_use, desired, report)
    _stamp_screens(state, snapshot_to_use, desired, report)
    _stamp_screen_schemes(state, snapshot_to_use, desired, report)
    _stamp_field_configurations(state, snapshot_to_use, desired, report)
    _stamp_issuetype_schemes(state, snapshot_to_use, desired, report)
    _stamp_itss(state, snapshot_to_use, desired, report)
    _stamp_fcs(state, snapshot_to_use, desired, report)
    _stamp_projects(state, snapshot_to_use, desired, report)
    _stamp_project_roles(state, snapshot_to_use, desired, report)
    _stamp_permission_schemes(state, snapshot_to_use, desired, report)
    _stamp_security_schemes(state, snapshot_to_use, desired, report)
    _stamp_workflows(state, snapshot_to_use, desired, report)
    _stamp_workflow_schemes(state, snapshot_to_use, desired, report)
    _stamp_automation_rules(state, snapshot_to_use, desired, report)
    return report


def _stamp_project_roles(state, snapshot, desired, report) -> None:
    """Adopt declared roles whose names already exist. Does not create."""
    by_fold = casefold_role_index({name: (name, role_id) for name, role_id in (snapshot.project_roles or {}).items()})
    for alias, want in desired.project_roles.items():
        match = by_fold.get(want.name.casefold())
        if match is None:
            report.unmatched.append(("project_role", alias))
            continue
        _name, role_id = match
        if alias in state.project_roles:
            existing = state.project_roles[alias]
            if existing.id != role_id:
                report.skipped.append(
                    (
                        "project_role",
                        alias,
                        f"state already maps to {existing.id!r}, Jira has {role_id!r}",
                    )
                )
            continue
        state.project_roles[alias] = SimpleMapping(id=role_id)
        report.matched.append(("project_role", alias, role_id))


def _index_by_name(entries: Iterable[Any]) -> dict[str, list[Any]]:
    """Group Jira objects by display name (L20).

    Jira does not enforce global display-name uniqueness, so a plain
    ``{name: obj}`` was last-wins: stamp bound an arbitrary duplicate with
    no ``skipped`` entry. Returning the list per name lets each matcher
    treat an ambiguous name as "not stampable" and report all candidates.
    """
    by_name: dict[str, list[Any]] = {}
    for entry in entries:
        by_name.setdefault(entry.name, []).append(entry)
    return by_name


def _resolve_name(by_name: dict[str, list[Any]], name: str) -> tuple[Any, str | None]:
    """(match, conflict_reason). Match is None for "absent" and when the
    name is ambiguous (multiple candidates)."""
    candidates = by_name.get(name) or []
    if not candidates:
        return None, None
    if len(candidates) > 1:
        ids = ", ".join(str(candidate.id) for candidate in candidates)
        return None, f"display name {name!r} matches multiple Jira objects ({ids}); refusing to guess"
    return candidates[0], None


# ── Custom fields ────────────────────────────────────────────────────
def _stamp_custom_fields(state, snapshot, desired, report) -> None:
    by_name = _index_by_name(snapshot.custom_fields.values())
    for alias, want in desired.custom_fields.items():
        match, conflict = _resolve_name(by_name, want.name)
        if match is None:
            if conflict:
                report.skipped.append(("custom_field", alias, conflict))
            else:
                report.unmatched.append(("custom_field", alias))
            continue
        if alias in state.custom_fields:
            existing = state.custom_fields[alias]
            if existing.id != match.id:
                report.skipped.append(
                    (
                        "custom_field",
                        alias,
                        f"state already maps to {existing.id!r}, Jira has {match.id!r}",
                    )
                )
            continue
        options = dict(match.options)
        state.custom_fields[alias] = CustomFieldMapping(
            id=match.id,
            options=options,
            child_options={p: dict(c) for p, c in match.child_options.items()},
        )
        report.matched.append(("custom_field", alias, match.id))


# ── Issue types ──────────────────────────────────────────────────────
def _stamp_issuetypes(state, snapshot, desired, report) -> None:
    # Only global issue types are adoptable. A tenant with team-managed projects
    # also lists same-named project-scoped types in the snapshot; matching one
    # would record an id that 400s on any global update. (#8)
    by_name = _index_by_name(it for it in snapshot.issuetypes.values() if not it.project_scoped)
    for alias, want in desired.issuetypes.items():
        match, conflict = _resolve_name(by_name, want.name)
        if match is None:
            if conflict:
                report.skipped.append(("issuetype", alias, conflict))
            else:
                report.unmatched.append(("issuetype", alias))
            continue
        if alias in state.issuetypes:
            existing = state.issuetypes[alias]
            if existing.id != match.id:
                report.skipped.append(
                    (
                        "issuetype",
                        alias,
                        f"state already maps to {existing.id!r}, Jira has {match.id!r}",
                    )
                )
            continue
        state.issuetypes[alias] = SimpleMapping(id=match.id)
        report.matched.append(("issuetype", alias, match.id))


# ── Screens ──────────────────────────────────────────────────────────
def _stamp_screens(state, snapshot, desired, report) -> None:
    by_name = _index_by_name(snapshot.screens.values())
    for alias, want in desired.screens.items():
        match, conflict = _resolve_name(by_name, want.name)
        if match is None:
            if conflict:
                report.skipped.append(("screen", alias, conflict))
            else:
                report.unmatched.append(("screen", alias))
            continue
        if alias in state.screens:
            existing = state.screens[alias]
            if existing.id != match.id:
                report.skipped.append(
                    (
                        "screen",
                        alias,
                        f"state already maps to {existing.id!r}, Jira has {match.id!r}",
                    )
                )
            continue
        tab_ids = {tab.name: tab.id for tab in match.tabs}
        state.screens[alias] = ScreenMapping(id=match.id, tab_ids=tab_ids)
        report.matched.append(("screen", alias, match.id))


# ── Screen schemes ───────────────────────────────────────────────────
def _stamp_screen_schemes(state, snapshot, desired, report) -> None:
    by_name = _index_by_name(snapshot.screen_schemes.values())
    for alias, want in desired.screen_schemes.items():
        match, conflict = _resolve_name(by_name, want.name)
        if match is None:
            if conflict:
                report.skipped.append(("screen_scheme", alias, conflict))
            else:
                report.unmatched.append(("screen_scheme", alias))
            continue
        if alias in state.screen_schemes:
            existing = state.screen_schemes[alias]
            if existing.id != match.id:
                report.skipped.append(
                    (
                        "screen_scheme",
                        alias,
                        f"state already maps to {existing.id!r}, Jira has {match.id!r}",
                    )
                )
            continue
        state.screen_schemes[alias] = SimpleMapping(id=match.id)
        report.matched.append(("screen_scheme", alias, match.id))


# ── Field configurations ─────────────────────────────────────────────
def _stamp_field_configurations(state, snapshot, desired, report) -> None:
    by_name = _index_by_name(snapshot.field_configurations.values())
    for alias, want in desired.field_configurations.items():
        match, conflict = _resolve_name(by_name, want.name)
        if match is None:
            if conflict:
                report.skipped.append(("field_configuration", alias, conflict))
            else:
                report.unmatched.append(("field_configuration", alias))
            continue
        if alias in state.field_configurations:
            existing = state.field_configurations[alias]
            if existing.id != match.id:
                report.skipped.append(
                    (
                        "field_configuration",
                        alias,
                        f"state already maps to {existing.id!r}, Jira has {match.id!r}",
                    )
                )
            continue
        state.field_configurations[alias] = FieldConfigurationMapping(id=match.id)
        report.matched.append(("field_configuration", alias, match.id))


# ── Issue type schemes ───────────────────────────────────────────────
def _stamp_issuetype_schemes(state, snapshot, desired, report) -> None:
    by_name = _index_by_name(snapshot.issuetype_schemes.values())
    for alias, want in desired.issuetype_schemes.items():
        match, conflict = _resolve_name(by_name, want.name)
        if match is None:
            if conflict:
                report.skipped.append(("issuetype_scheme", alias, conflict))
            else:
                report.unmatched.append(("issuetype_scheme", alias))
            continue
        if alias in state.issuetype_schemes:
            existing = state.issuetype_schemes[alias]
            if existing.id != match.id:
                report.skipped.append(
                    (
                        "issuetype_scheme",
                        alias,
                        f"state already maps to {existing.id!r}, Jira has {match.id!r}",
                    )
                )
            continue
        state.issuetype_schemes[alias] = SimpleMapping(id=match.id)
        report.matched.append(("issuetype_scheme", alias, match.id))


# ── ITSS ─────────────────────────────────────────────────────────────
def _stamp_itss(state, snapshot, desired, report) -> None:
    by_name = _index_by_name(snapshot.issuetype_screen_schemes.values())
    for alias, want in desired.issuetype_screen_schemes.items():
        match, conflict = _resolve_name(by_name, want.name)
        if match is None:
            if conflict:
                report.skipped.append(("issuetype_screen_scheme", alias, conflict))
            else:
                report.unmatched.append(("issuetype_screen_scheme", alias))
            continue
        if alias in state.issuetype_screen_schemes:
            existing = state.issuetype_screen_schemes[alias]
            if existing.id != match.id:
                report.skipped.append(
                    (
                        "issuetype_screen_scheme",
                        alias,
                        f"state already maps to {existing.id!r}, Jira has {match.id!r}",
                    )
                )
            continue
        state.issuetype_screen_schemes[alias] = SimpleMapping(id=match.id)
        report.matched.append(("issuetype_screen_scheme", alias, match.id))


# ── FCS ──────────────────────────────────────────────────────────────
def _stamp_fcs(state, snapshot, desired, report) -> None:
    by_name = _index_by_name(snapshot.field_configuration_schemes.values())
    for alias, want in desired.field_configuration_schemes.items():
        match, conflict = _resolve_name(by_name, want.name)
        if match is None:
            if conflict:
                report.skipped.append(("field_configuration_scheme", alias, conflict))
            else:
                report.unmatched.append(("field_configuration_scheme", alias))
            continue
        if alias in state.field_configuration_schemes:
            existing = state.field_configuration_schemes[alias]
            if existing.id != match.id:
                report.skipped.append(
                    (
                        "field_configuration_scheme",
                        alias,
                        f"state already maps to {existing.id!r}, Jira has {match.id!r}",
                    )
                )
            continue
        state.field_configuration_schemes[alias] = SimpleMapping(id=match.id)
        report.matched.append(("field_configuration_scheme", alias, match.id))


# ── Projects (matched by key) ────────────────────────────────────────
def _stamp_projects(state, snapshot, desired, report) -> None:
    by_key = {p.key: p for p in snapshot.projects.values()}
    for alias, want in desired.projects.items():
        match = by_key.get(want.key)
        if match is None:
            report.unmatched.append(("project", alias))
            continue
        # ProjectSnapshot.style is "classic" (CMP) or "next-gen" (TMP).
        # Normalize to stint's vocabulary.
        style = "team-managed" if match.style == "next-gen" else "company-managed"
        if alias in state.projects:
            existing = state.projects[alias]
            if existing.id != match.id:
                report.skipped.append(
                    (
                        "project",
                        alias,
                        f"state already maps to {existing.id!r}, Jira has {match.id!r}",
                    )
                )
                continue
            # Same id — backfill style/key if missing or wrong. Pre-M7 state
            # files default style to "company-managed" without observing Jira.
            if existing.style != style or existing.key != match.key:
                state.projects[alias] = ProjectMapping(
                    id=existing.id,
                    style=style,
                    key=match.key,
                    role_actors=existing.role_actors,
                    workflow_scheme_id=existing.workflow_scheme_id,
                )
            continue
        state.projects[alias] = ProjectMapping(
            id=match.id,
            style=style,
            key=match.key,
        )
        report.matched.append(("project", alias, match.id))


def _stamp_named(state_table, entries, desired_items, report, kind, record) -> None:
    """Adopt each declared alias whose Jira name matches exactly one object."""
    by_name = _index_by_name(entries)
    for alias, want in desired_items.items():
        match, conflict = _resolve_name(by_name, want.name)
        if match is None:
            if conflict:
                report.skipped.append((kind, alias, conflict))
            else:
                report.unmatched.append((kind, alias))
            continue
        match_id = str(getattr(match, "id", None) or getattr(match, "uuid", ""))
        if alias in state_table:
            existing = state_table[alias]
            if existing.id != match_id:
                report.skipped.append((kind, alias, f"state already maps to {existing.id!r}, Jira has {match_id!r}"))
            continue
        record(alias, match)
        report.matched.append((kind, alias, match_id))


def _stamp_permission_schemes(state, snapshot, desired, report) -> None:
    def record(alias: str, match: Any) -> None:
        grants = [
            {"permission": g.permission, "type": g.holder_type, "parameter": g.holder_parameter} for g in match.grants
        ]
        state.permission_schemes[alias] = PermissionSchemeMapping(
            id=match.id,
            grants=grants,
            copy_from=desired.permission_schemes[alias].copy_from,
        )

    _stamp_named(
        state.permission_schemes,
        snapshot.permission_schemes.values(),
        desired.permission_schemes,
        report,
        "permission_scheme",
        record,
    )


def _stamp_security_schemes(state, snapshot, desired, report) -> None:
    def record(alias: str, match: Any) -> None:
        want = desired.security_schemes[alias]
        by_level_name = {level.name: level for level in match.levels}
        level_ids: dict[str, str] = {}
        default_level_id = match.default_security_level_id
        for level in want.levels:
            live = by_level_name.get(level.name)
            if live is None:
                continue
            level_ids[level.alias] = live.id
            if live.is_default:
                default_level_id = live.id
        state.security_schemes[alias] = SecuritySchemeMapping(
            id=match.id,
            default_level_id=default_level_id,
            level_ids=level_ids,
        )

    _stamp_named(
        state.security_schemes,
        snapshot.security_schemes.values(),
        desired.security_schemes,
        report,
        "security_scheme",
        record,
    )


def _stamp_workflows(state, snapshot, desired, report) -> None:
    def record(alias: str, match: Any) -> None:
        state.workflows[alias] = WorkflowMapping(
            id=match.id,
            name=match.name,
            version_id=match.version_id,
            version_number=match.version_number,
            status_ids={status.name: status.id for status in match.statuses if status.id},
        )

    _stamp_named(state.workflows, snapshot.workflows.values(), desired.workflows, report, "workflow", record)


def _stamp_workflow_schemes(state, snapshot, desired, report) -> None:
    wf_alias_by_name = {mapping.name.casefold(): alias for alias, mapping in state.workflows.items() if mapping.name}
    for alias, want in desired.workflows.items():
        wf_alias_by_name.setdefault(want.name.casefold(), alias)
    it_alias_by_id = {mapping.id: alias for alias, mapping in state.issuetypes.items()}

    def record(alias: str, match: Any) -> None:
        want = desired.workflow_schemes[alias]
        mapping = WorkflowSchemeMapping(id=match.id, default_workflow=want.default)
        for it_alias, wf_alias in want.mappings:
            mapping.mappings[it_alias] = wf_alias
            workflow = state.workflows.get(wf_alias)
            issuetype = state.issuetypes.get(it_alias)
            if workflow is not None:
                mapping.workflows[wf_alias] = workflow.id
            if issuetype is not None:
                mapping.issue_type_ids[it_alias] = issuetype.id
        # Live mappings fill ids the declaration did not name, when the
        # issuetype and workflow are already in state.
        for issue_type_id, workflow_name in match.mappings.items():
            it_alias = it_alias_by_id.get(str(issue_type_id))
            wf_alias = wf_alias_by_name.get(str(workflow_name).casefold())
            if it_alias and wf_alias:
                mapping.mappings.setdefault(it_alias, wf_alias)
        state.workflow_schemes[alias] = mapping

    _stamp_named(
        state.workflow_schemes,
        snapshot.workflow_schemes.values(),
        desired.workflow_schemes,
        report,
        "workflow_scheme",
        record,
    )


def _stamp_automation_rules(state, snapshot, desired, report) -> None:
    def record(alias: str, match: Any) -> None:
        state.automation_rules[alias] = AutomationRuleMapping(
            id=match.uuid,
            name=match.name,
            enabled=match.state == "ENABLED",
        )

    _stamp_named(
        state.automation_rules,
        snapshot.automation_rules.values(),
        desired.automation_rules,
        report,
        "automation_rule",
        record,
    )
