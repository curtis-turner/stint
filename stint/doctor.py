"""`stint doctor`: a read-only preflight for the token you are about to run with.

Answers, before a run and not by a 403 mid-run, which operations the
authenticated account can do on this tenant. The follow-up report's
section 5 (least privilege): stint's data plane needs only project
permissions, its tenant-structure reads and config writes need the
Administer Jira global permission, and the automation rule API needs a
product-level admin account — a token missing a piece sails through
configuration and dies mid-run, or (the nastiest case) user resolution
silently finds nobody because the user endpoints return EMPTY results
without the Browse users and groups permission instead of erroring.

The verdicts are derived from a permission matrix built from Jira's
documented per-endpoint requirements (docs/guides/permissions.md), and
verified live against GET /mypermissions — a doctor that claims "ok"
from a hand-maintained list would be worse than the 403.

Everything here is a read: serverInfo, myself, mypermissions, one
rule-management probe. Nothing is written.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from stint.exceptions import PermissionError, StintError

if TYPE_CHECKING:
    from stint.dialects.jira.cloud import JiraCloudDialect

# Global permission keys stint's surfaces care about (GET /mypermissions
# keys). USER_PICKER is Jira's "Browse users and groups" global
# permission; without it the user-search endpoints answer 200 with an
# EMPTY list, so user resolution fails with "no such user" instead of a
# permission error.
GLOBAL_ADMIN = "ADMINISTER"
GLOBAL_USER_PICKER = "USER_PICKER"

# Project permission keys the data plane and checks need (GET
# /mypermissions?projectKey=...).
PROJECT_BROWSE = "BROWSE_PROJECTS"
PROJECT_CREATE_ISSUES = "CREATE_ISSUES"
PROJECT_EDIT_ISSUES = "EDIT_ISSUES"
PROJECT_DELETE_ISSUES = "DELETE_ISSUES"
PROJECT_TRANSITION = "TRANSITION_ISSUES"
PROJECT_ADD_COMMENTS = "ADD_COMMENTS"
PROJECT_CREATE_ATTACHMENTS = "CREATE_ATTACHMENTS"
PROJECT_LINK_ISSUES = "LINK_ISSUES"
PROJECT_ADMIN = "ADMINISTER_PROJECTS"

Status = Literal["ok", "denied", "unknown"]

_GLOBAL_NAMES = {
    GLOBAL_ADMIN: "Administer Jira (global permission)",
    GLOBAL_USER_PICKER: "Browse users and groups (global permission)",
}
_PROJECT_NAMES = {
    PROJECT_BROWSE: "Browse projects",
    PROJECT_CREATE_ISSUES: "Create issues",
    PROJECT_EDIT_ISSUES: "Edit issues",
    PROJECT_DELETE_ISSUES: "Delete issues",
    PROJECT_TRANSITION: "Transition issues",
    PROJECT_ADD_COMMENTS: "Add comments",
    PROJECT_CREATE_ATTACHMENTS: "Create attachments",
    PROJECT_LINK_ISSUES: "Link issues",
    PROJECT_ADMIN: "Administer projects",
}


@dataclass(frozen=True)
class OperationRequirement:
    """One stint operation and the permission floor it sits on.

    ``project_keys`` are verified per declared project (GET
    /mypermissions?projectKey=...); ``global_keys`` are verified once
    (GET /mypermissions). ``automation`` verdicts come from a live probe
    of the rule-management API (no documented permission key exists).
    """

    operation: str
    surface: str
    project_keys: tuple[str, ...] = ()
    global_keys: tuple[str, ...] = ()
    automation: bool = False
    note: str = ""


# The matrix, in command order. Backed by docs/guides/permissions.md,
# which maps each row to the endpoint families that impose the
# requirement. Keep the two files in step when a row changes.
OPERATIONS: tuple[OperationRequirement, ...] = (
    OperationRequirement(
        operation="query issues (ORM scalars, audit scans)",
        surface="Session/AsyncSession reads, engine.audit_control_fields",
        project_keys=(PROJECT_BROWSE,),
    ),
    OperationRequirement(
        operation="insert issues",
        surface="Session commit (new objects)",
        project_keys=(PROJECT_BROWSE, PROJECT_CREATE_ISSUES),
    ),
    OperationRequirement(
        operation="update issues",
        surface="Session commit (dirty objects)",
        project_keys=(PROJECT_BROWSE, PROJECT_EDIT_ISSUES),
    ),
    OperationRequirement(
        operation="delete issues",
        surface="Session commit (removed objects)",
        project_keys=(PROJECT_BROWSE, PROJECT_DELETE_ISSUES),
    ),
    OperationRequirement(
        operation="transition issues",
        surface="session transitions",
        project_keys=(PROJECT_BROWSE, PROJECT_TRANSITION),
        note="Transition-level conditions (validators, restrict rules) can still deny a specific transition.",
    ),
    OperationRequirement(
        operation="add comments",
        surface="session comments",
        project_keys=(PROJECT_BROWSE, PROJECT_ADD_COMMENTS),
    ),
    OperationRequirement(
        operation="attach files",
        surface="session attachments",
        project_keys=(PROJECT_BROWSE, PROJECT_CREATE_ATTACHMENTS),
    ),
    OperationRequirement(
        operation="link issues",
        surface="session issue links",
        project_keys=(PROJECT_BROWSE, PROJECT_LINK_ISSUES),
        note="Needs the link permission on the project of the FROM issue (and Browse on both).",
    ),
    OperationRequirement(
        operation="resolve users and groups (role actors, permission holders, guard actors)",
        surface="stint revision, upgrade, check, apply",
        global_keys=(GLOBAL_USER_PICKER,),
        note=(
            "Without this the user-search endpoints return an EMPTY list (HTTP 200), "
            "so user resolution fails with 'no such user' — a permission gap wearing "
            "a data-problem costume."
        ),
    ),
    OperationRequirement(
        operation="verify guard actors on a project (POST /permissions/check for another account)",
        surface="stint check guard health",
        global_keys=(GLOBAL_ADMIN,),
        note=(
            "Without Administer Jira the check reports actor permissions as 'could not be verified' instead of failing."
        ),
    ),
    OperationRequirement(
        operation="reflect tenant structure (screens, schemes, workflows, field contexts/options)",
        surface="stint reflect, stamp, full check, revision --autogenerate",
        global_keys=(GLOBAL_ADMIN,),
        note=(
            "GET /field/search, /issuetype, /project/search and /permissionscheme need "
            "only access to Jira, but the rest of reflection needs Administer Jira."
        ),
    ),
    OperationRequirement(
        operation="check (full)",
        surface="stint check",
        project_keys=(PROJECT_BROWSE, PROJECT_CREATE_ISSUES),
        global_keys=(GLOBAL_ADMIN,),
        note=(
            "createmeta needs Create issues; the tenant-wide snapshot needs Administer "
            "Jira. Without it check degrades to create-screen coverage only."
        ),
    ),
    OperationRequirement(
        operation="apply configuration (custom fields, screens, schemes, workflows, projects)",
        surface="stint upgrade, downgrade",
        global_keys=(GLOBAL_ADMIN,),
        note="Every config write endpoint requires Administer Jira.",
    ),
    OperationRequirement(
        operation="automation rules (read, create, update, delete)",
        surface="guards in upgrade/apply/check, reflect with declared rules",
        automation=True,
        note=(
            "The rule-management API has no documented permission key; Atlassian "
            "documents that it applies product-level admin checks, and OAuth2 apps "
            "cannot use it (API-token auth)."
        ),
    ),
)


@dataclass
class Verdict:
    """One operation's status for this token, with the IT-askable detail."""

    op: OperationRequirement
    status: Status
    missing: list[str] = field(default_factory=list)  # human-readable asks
    detail: str = ""

    @property
    def ask(self) -> str:
        """The sentence to hand an IT team."""
        if self.status == "ok":
            return "granted"
        if self.missing:
            return "; ".join(self.missing)
        return self.detail or "unknown"


@dataclass
class DoctorReport:
    """The preflight result, grouped for rendering (and tests)."""

    identity_lines: list[str] = field(default_factory=list)
    verdicts: list[Verdict] = field(default_factory=list)
    project_lines: list[str] = field(default_factory=list)

    def denied(self) -> list[Verdict]:
        return [v for v in self.verdicts if v.status == "denied"]


async def _field_config_api_line(dialect: JiraCloudDialect) -> str:
    observed = await dialect.observe_field_config_api()
    if observed == "v2":
        return "field configuration API: Field Schemes"
    if observed == "v1":
        return "field configuration API: classic field configurations"
    return "field configuration API: could not tell (need Administer Jira)"


async def run_doctor(
    dialect: JiraCloudDialect,
    *,
    project_keys: list[str] | None = None,
) -> DoctorReport:
    """Probe identity, global permissions, per-project permissions and the
    automation API; derive one Verdict per matrix row.

    Read-only: serverInfo, myself, mypermissions (once globally, once per
    project), GET /project/{key} for existence, and one rule/summary
    probe. A permission gap never raises — it lands in the verdict.
    """
    report = DoctorReport()

    # Identity.
    try:
        info = await dialect.server_info()
        account_id = await dialect.my_account_id()
        report.identity_lines.append(f"server: {info.base_url} ({info.deployment_type} v{info.version})")
        report.identity_lines.append(f"authenticated as accountId {account_id}")
        report.identity_lines.append(await _field_config_api_line(dialect))
    except StintError as e:
        # No identity, no verdicts: every row would be "unknown".
        report.identity_lines.append(f"identity check failed: {e}")
        report.verdicts = [Verdict(op, "unknown", detail="connection/identity check failed") for op in OPERATIONS]
        return report

    # Global permissions (one GET).
    global_keys_needed = sorted({k for op in OPERATIONS for k in op.global_keys})
    global_perms = await _tolerant(dialect.my_global_permissions(global_keys_needed))

    # Project permissions (one GET per declared project).
    projects: dict[str, dict[str, bool] | None] = {}
    for key in project_keys or []:
        try:
            await dialect.get_project(key)  # existence: needs Browse only
        except StintError as e:
            report.project_lines.append(f"project {key!r}: cannot read ({e})")
            projects[key] = None
            continue
        keys_needed = sorted({k for op in OPERATIONS for k in op.project_keys})
        projects[key] = await _tolerant(dialect.my_project_permissions_by_key(key, keys_needed))

    # Automation probe (rule/summary?limit=1).
    automation_ok: bool | None = None
    automation_detail = ""
    if any(op.automation for op in OPERATIONS):
        try:
            await dialect.probe_rule_management()
            automation_ok = True
        except PermissionError as e:
            automation_ok = False
            automation_detail = str(e)
        except StintError as e:
            automation_ok = None
            automation_detail = f"probe failed (not a permission answer): {e}"

    # Verdicts.
    for op in OPERATIONS:
        missing: list[str] = []
        unknown = False
        for key in op.global_keys:
            have = global_perms.get(key)
            if have is None:
                unknown = True
            elif not have:
                missing.append(_GLOBAL_NAMES.get(key, key))
        for key in op.project_keys:
            if not projects:
                unknown = True  # no project declared: cannot verify project permissions
                continue
            for project_key, perms in projects.items():
                have = (perms or {}).get(key)
                if perms is None or have is None:
                    unknown = True
                elif not have:
                    missing.append(f"{_PROJECT_NAMES.get(key, key)} on project {project_key}")
        if op.automation:
            if automation_ok is False:
                missing.append("automation rule management (product-level admin; API-token auth)")
            elif automation_ok is None:
                unknown = True
        status: Status = "denied" if missing else ("unknown" if unknown else "ok")
        detail = op.note
        if op.automation and automation_ok is False:
            detail = f"{op.note} Probe: {automation_detail}".strip()
        report.verdicts.append(Verdict(op, status, missing=missing, detail=detail))

    for key in project_keys or []:
        if projects.get(key) is not None:
            report.project_lines.append(f"project {key!r}: readable; permission check completed")
    return report


async def _tolerant(coro: Any) -> dict[str, bool]:
    """Permission reads must not fail the preflight: any transport/auth
    answer other than a verdict lands as "unknown" keys, not an error."""
    try:
        result = await coro
        return result if isinstance(result, dict) else {}
    except StintError:
        return {}
