"""Read-only team-managed drift check.

``stint check --dialect jira_cloud_tmp`` reflects one project, plans the
same reconcile ``stint apply --dry-run`` would print, and reports every
planned change as an error. Nothing is written.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from stint.check import CheckReport, check_declared_catalogs_from_client
from stint.dialects.jira.tmp.desired import build_tmp_desired
from stint.dialects.jira.tmp.reconcile import find_untracked_fields, plan_tmp, plan_tmp_automation, sort_tmp_changes
from stint.dialects.jira.tmp.state import TmpState, from_project_state
from stint.schema.project import Project
from stint.state.file import StateFile

if TYPE_CHECKING:
    from stint.engine import TmpEngine


async def check_tmp_project(
    engine: TmpEngine,
    project_cls: type[Project],
    state: StateFile,
    *,
    project_key: str,
) -> CheckReport:
    """Compare one declared team-managed project against the live tenant."""
    report = CheckReport(project=project_key)
    if getattr(project_cls, "__style__", "company-managed") != "team-managed":
        report.errors.append(
            f"project {project_key!r} is company-managed; stint check --dialect jira_cloud_tmp "
            "only supports team-managed projects"
        )
        return report
    desired = build_tmp_desired(project_cls)
    tmp_state = from_project_state(state.tmp_projects[project_key]) if project_key in state.tmp_projects else TmpState()
    snapshot = await engine.dialect.reflect(project_key=project_key)
    automation_changes: list[Any] = []
    if desired.automation_rules:
        reflected_rules = await engine.dialect.reflect_automation_rules()
        automation_changes, automation_warnings = plan_tmp_automation(
            desired.automation_rules,
            reflected_rules,
            state,
            tmp_state.fields,
            allow_delete=False,
        )
        report.warnings.extend(automation_warnings)
    changes = sort_tmp_changes(plan_tmp(desired, snapshot, tmp_state, allow_delete=False) + automation_changes)
    for change in changes:
        report.errors.append(f"team-managed drift: {type(change).__name__} {getattr(change, 'alias', '')}".rstrip())
    for untracked in find_untracked_fields(desired, snapshot, tmp_state):
        report.warnings.append(
            f"untracked field {untracked.field_id} ({untracked.name!r}) is on the project and not in schema"
        )
    await check_declared_catalogs_from_client(getattr(engine, "client", None), report)
    return report
