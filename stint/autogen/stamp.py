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
  - Permission / security schemes, workflows, workflow schemes,
    automation rules, priorities, and resolutions: match by name
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from stint.autogen.desired import build_desired_snapshot
from stint.autogen.spec import OBJECT_SPECS
from stint.roles import casefold_role_index
from stint.schema.notifications import notification_type_key
from stint.state.file import (
    AutomationRuleMapping,
    NotificationSchemeMapping,
    PermissionSchemeMapping,
    ProjectMapping,
    ProjectOwnedMapping,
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
    for spec in OBJECT_SPECS:
        _stamp_spec(state, snapshot_to_use, desired, report, spec)
    _stamp_projects(state, snapshot_to_use, desired, report)
    _stamp_project_roles(state, snapshot_to_use, desired, report)
    _stamp_priorities(state, snapshot_to_use, desired, report)
    _stamp_resolutions(state, snapshot_to_use, desired, report)
    _stamp_permission_schemes(state, snapshot_to_use, desired, report)
    _stamp_notification_schemes(state, snapshot_to_use, desired, report)
    _stamp_security_schemes(state, snapshot_to_use, desired, report)
    _stamp_workflows(state, snapshot_to_use, desired, report)
    _stamp_workflow_schemes(state, snapshot_to_use, desired, report)
    _stamp_automation_rules(state, snapshot_to_use, desired, report)
    _stamp_custom_field_contexts(state, snapshot_to_use, desired, report)
    _stamp_components(state, snapshot_to_use, desired, report)
    _stamp_versions(state, snapshot_to_use, desired, report)
    return report


def _stamp_custom_field_contexts(state, snapshot, desired, report) -> None:
    """Record declared context aliases against live contexts on stamped fields."""
    from stint.state.file import CustomFieldContextMapping

    project_ids = {key: mapping.id for key, mapping in state.projects.items() if mapping.id}
    issue_ids = {alias: mapping.id for alias, mapping in state.issuetypes.items() if mapping.id}
    for alias, want in desired.custom_fields.items():
        field_mapping = state.custom_fields.get(alias)
        if field_mapping is None or not want.contexts:
            continue
        live_field = snapshot.custom_fields.get(field_mapping.id)
        if live_field is None:
            continue
        for ctx in want.contexts:
            if ctx.alias in field_mapping.contexts:
                continue
            match = _match_live_context(ctx, live_field, project_ids, issue_ids)
            if match is None:
                report.unmatched.append(("custom_field_context", f"{alias}.{ctx.alias}"))
                continue
            field_mapping.contexts[ctx.alias] = CustomFieldContextMapping(
                id=match.id,
                options=dict(match.options),
                child_options={p: dict(c) for p, c in match.child_options.items()},
            )
            report.matched.append(("custom_field_context", f"{alias}.{ctx.alias}", match.id))


def _match_live_context(want, live_field, project_ids, issue_ids):
    contexts = tuple(getattr(live_field, "contexts", ()) or ())
    named = [item for item in contexts if item.name == want.name]
    if len(named) == 1:
        return named[0]
    want_projects = {project_ids[key] for key in want.projects if key in project_ids}
    want_issues = {issue_ids[alias] for alias in want.issue_types if alias in issue_ids}
    if want.projects and len(want_projects) != len(set(want.projects)):
        return None
    if want.issue_types and len(want_issues) != len(set(want.issue_types)):
        return None
    bound = []
    for item in contexts:
        if want.projects:
            if set(item.project_ids) != want_projects:
                continue
        elif not item.is_global:
            continue
        if want.issue_types:
            if set(item.issue_type_ids) != want_issues:
                continue
        bound.append(item)
    if len(bound) == 1:
        return bound[0]
    return None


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


def _stamp_named_catalog(
    *,
    kind: str,
    desired_items: dict[str, Any],
    live_items: Any,
    state_table: dict[str, Any],
    report: StampReport,
) -> None:
    """Adopt declared catalog names that already exist. Does not create."""
    by_fold: dict[str, str] = {}
    for item in (live_items or {}).values():
        name = str(getattr(item, "name", "") or "")
        item_id = str(getattr(item, "id", "") or "")
        if name and item_id:
            by_fold[name.casefold()] = item_id
    for alias, want in desired_items.items():
        item_id = by_fold.get(want.name.casefold())
        if item_id is None:
            report.unmatched.append((kind, alias))
            continue
        if alias in state_table:
            existing = state_table[alias]
            if existing.id != item_id:
                report.skipped.append(
                    (
                        kind,
                        alias,
                        f"state already maps to {existing.id!r}, Jira has {item_id!r}",
                    )
                )
            continue
        state_table[alias] = SimpleMapping(id=item_id)
        report.matched.append((kind, alias, item_id))


def _stamp_priorities(state, snapshot, desired, report) -> None:
    _stamp_named_catalog(
        kind="priority",
        desired_items=desired.priorities,
        live_items=snapshot.priorities,
        state_table=state.priorities,
        report=report,
    )


def _stamp_resolutions(state, snapshot, desired, report) -> None:
    _stamp_named_catalog(
        kind="resolution",
        desired_items=desired.resolutions,
        live_items=snapshot.resolutions,
        state_table=state.resolutions,
        report=report,
    )


def _stamp_project_owned(
    *,
    kind: str,
    desired_items: dict[str, Any],
    live_items: dict[str, Any],
    state_table: dict[str, Any],
    report: StampReport,
) -> None:
    by_project_name: dict[tuple[str, str], list[Any]] = {}
    for item in live_items.values():
        by_project_name.setdefault((item.project_key, item.name.casefold()), []).append(item)
    for alias, want in desired_items.items():
        matches = by_project_name.get((want.project, want.name.casefold()), [])
        if not matches:
            report.unmatched.append((kind, alias))
            continue
        if len(matches) > 1:
            report.skipped.append((kind, alias, f"multiple live {kind}s named {want.name!r} on {want.project!r}"))
            continue
        match = matches[0]
        if alias in state_table:
            existing = state_table[alias]
            if existing.id != match.id:
                report.skipped.append((kind, alias, f"state already maps to {existing.id!r}, Jira has {match.id!r}"))
            continue
        state_table[alias] = ProjectOwnedMapping(id=match.id, project=want.project)
        report.matched.append((kind, alias, match.id))


def _stamp_components(state, snapshot, desired, report) -> None:
    _stamp_project_owned(
        kind="component",
        desired_items=desired.components,
        live_items=snapshot.components or {},
        state_table=state.components,
        report=report,
    )


def _stamp_versions(state, snapshot, desired, report) -> None:
    _stamp_project_owned(
        kind="version",
        desired_items=desired.versions,
        live_items=snapshot.versions or {},
        state_table=state.versions,
        report=report,
    )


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


def _stamp_spec(state, snapshot, desired, report, spec) -> None:
    """Adopt declared aliases for one spec row by unique display name.

    Issue types stamp only global snapshot rows: a tenant with team-managed
    projects also lists same-named project-scoped types, and matching one
    would record an id that 400s on any global update. (#8)
    """
    snapshot_table = getattr(snapshot, spec.snapshot_attr)
    entries = snapshot_table.values()
    if spec.stamp_entries is not None:
        entries = spec.stamp_entries(entries)
    by_name = _index_by_name(entries)
    desired_table = getattr(desired, spec.desired_attr)
    state_table = getattr(state, spec.state_attr)
    for alias, want in desired_table.items():
        match, conflict = _resolve_name(by_name, want.name)
        if match is None:
            if conflict:
                report.skipped.append((spec.kind, alias, conflict))
            else:
                report.unmatched.append((spec.kind, alias))
            continue
        if alias in state_table:
            existing = state_table[alias]
            if existing.id != match.id:
                report.skipped.append(
                    (
                        spec.kind,
                        alias,
                        f"state already maps to {existing.id!r}, Jira has {match.id!r}",
                    )
                )
            continue
        assert spec.stamp_mapping is not None
        state_table[alias] = spec.stamp_mapping(match)
        report.matched.append((spec.kind, alias, match.id))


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


def _stamp_notification_schemes(state, snapshot, desired, report) -> None:
    def record(alias: str, match: Any) -> None:
        notifications = [
            {"event": item.event_id, "type": item.notification_type, "parameter": item.parameter}
            for item in match.notifications
        ]
        notification_ids = {
            f"{item.event_id}|{notification_type_key(item.notification_type)}|{item.parameter}": item.id
            for item in match.notifications
            if item.id
        }
        state.notification_schemes[alias] = NotificationSchemeMapping(
            id=match.id,
            notifications=notifications,
            notification_ids=notification_ids,
        )

    _stamp_named(
        state.notification_schemes,
        snapshot.notification_schemes.values(),
        desired.notification_schemes,
        report,
        "notification_scheme",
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
