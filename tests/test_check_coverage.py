"""Offline branch coverage for ``stint.check`` helpers the happy-path suite
does not reach: roles, schemes, guards, workflows, createmeta shapes, and
schema-drift reporting. Dialect methods are stubbed; nothing talks to Jira.
"""

from __future__ import annotations

import sys
from types import SimpleNamespace
from typing import Annotated, Any, ClassVar, Literal, cast

import pytest

from stint import StateFile
from stint.check import (
    CheckReport,
    _account_id,
    _check_createmeta_only,
    _check_field_configurations,
    _check_guards,
    _check_issuetype,
    _check_permission_scheme,
    _check_roles,
    _check_screen_lock_coverage,
    _check_security_scheme,
    _check_workflows,
    _createmeta_fields,
    _declared_restrict_parameters,
    _declared_workflow,
    _foreign_delete,
    _guard_field_refs,
    _live_edit_screen_fields,
    _report_schema_drift,
    _resolve_member_params,
    _role_named,
    check_project,
)
from stint.engine import Engine
from stint.exceptions import ConfigurationError, StintError
from stint.fields import CascadingSelectField, CustomField, SelectField, TextField
from stint.registry import registry
from stint.schema.automation import AutomationRuleScheme, ControlFieldGuard
from stint.schema.field_config import FieldConfiguration
from stint.schema.issuetype import IssueType
from stint.schema.permissions import Group, PermissionScheme, ProjectRole, User
from stint.schema.project import Project
from stint.schema.screen import Screen, ScreenScheme
from stint.schema.security import SecurityLevel, SecurityLevelMember, SecurityScheme
from stint.schema.workflows import Permission, Status, Transition, Workflow, WorkflowScheme
from stint.state.file import (
    AutomationRuleMapping,
    CustomFieldMapping,
    FieldConfigurationMapping,
    PermissionSchemeMapping,
    ProjectMapping,
    SecuritySchemeMapping,
    SimpleMapping,
    WorkflowMapping,
    WorkflowSchemeMapping,
)
from stint.state.snapshot import (
    AutomationRuleSnapshot,
    CustomFieldSnapshot,
    FieldConfigurationItemSnapshot,
    FieldConfigurationSnapshot,
    IssueTypeSchemeSnapshot,
    IssueTypeScreenSchemeMappingSnapshot,
    IssueTypeScreenSchemeSnapshot,
    IssueTypeSnapshot,
    PermissionGrantSnapshot,
    PermissionSchemeSnapshot,
    ProjectSnapshot,
    RoleActorSnapshot,
    ScreenSchemeSnapshot,
    ScreenSnapshot,
    ScreenTabSnapshot,
    SecurityLevelMemberSnapshot,
    SecurityLevelSnapshot,
    SecuritySchemeSnapshot,
    ServerInfoSnapshot,
    Snapshot,
    TransitionSnapshot,
    WorkflowSchemeSnapshot,
    WorkflowSnapshot,
    WorkflowStatusSnapshot,
)

BASE = "https://jira.example.com"


@pytest.fixture(autouse=True)
def _unload_example_modules():
    sys.modules.pop("examples.company_managed.platform_schema", None)
    yield
    sys.modules.pop("examples.company_managed.platform_schema", None)


severity_field = CustomField(
    alias="chk_cov_severity",
    name="Bug Severity",
    type=SelectField,
    options=["S1", "S2"],
    description="How bad is it",
)
notes_field = CustomField(alias="chk_cov_notes", name="Notes", type=TextField)
cascading_env_field = CustomField(
    alias="chk_cov_env",
    name="Environment",
    type=CascadingSelectField,
    options=["dev"],
    child_options={"dev": ["eu"]},
)


class Bug(IssueType):
    __alias__ = "chk_cov_bug"
    __title__ = "Bug"
    summary: str
    reporter: str | None = None
    severity: Annotated[Literal["S1", "S2"], severity_field]
    notes: Annotated[str | None, notes_field] = None


class Platform(Project):
    __key__ = "CHKCV"
    __issuetypes__: ClassVar[list] = [Bug]


def _state() -> StateFile:
    state = StateFile(env="dev", jira_url=BASE)
    state.custom_fields["chk_cov_severity"] = CustomFieldMapping(
        id="customfield_10044", options={"S1": "100", "S2": "101"}
    )
    state.custom_fields["chk_cov_notes"] = CustomFieldMapping(id="customfield_10045")
    state.issuetypes["chk_cov_bug"] = SimpleMapping(id="10010")
    state.projects["CHKCV"] = ProjectMapping(id="proj-1", key="CHKCV")
    return state


def _snap(**project_kw: Any) -> Snapshot:
    snap = Snapshot(server_info=ServerInfoSnapshot(deployment_type="Cloud", version="1000", base_url=BASE))
    kw: dict[str, Any] = {
        "id": "proj-1",
        "key": "CHKCV",
        "name": "Platform",
        "issuetype_scheme_id": "its-1",
        **project_kw,
    }
    snap.projects["CHKCV"] = ProjectSnapshot(**kw)
    snap.custom_fields["customfield_10044"] = CustomFieldSnapshot(
        id="customfield_10044",
        name="Bug Severity",
        type_id="customfieldtypes:select",
        options={"S1": "100", "S2": "101"},
        description="How bad is it",
    )
    snap.custom_fields["customfield_10045"] = CustomFieldSnapshot(
        id="customfield_10045",
        name="Notes",
        type_id="customfieldtypes:textfield",
    )
    snap.issuetypes["10010"] = IssueTypeSnapshot(id="10010", name="Bug")
    snap.issuetype_schemes["its-1"] = IssueTypeSchemeSnapshot(id="its-1", name="s", issuetype_ids=("10010",))
    return snap


def test_live_edit_skips_state_issuetype_missing_from_snapshot():
    state = _state()
    state.issuetypes["ghost"] = SimpleMapping(id="missing-it")
    snap = _snap(issuetype_screen_scheme_id="itss-ghost")
    snap.issuetype_screen_schemes["itss-ghost"] = IssueTypeScreenSchemeSnapshot(id="itss-ghost", name="G", mappings=())
    assert _live_edit_screen_fields(snap, snap.projects["CHKCV"], state) == {}


class _Dialect:
    def __init__(self) -> None:
        self.users: dict[str, str] = {"svc@example.com": "acct-svc", "lead@example.com": "acct-lead"}
        self.groups: dict[str, frozenset[str]] = {"acct-svc": frozenset({"jira-admins"}), "acct-me": frozenset()}
        self.memberships: set[str] = {"Administrators"}
        self.memberships_by_account: dict[str, set[str]] | None = None
        self.perms: dict[str, bool] | None = {
            "BROWSE_PROJECTS": True,
            "EDIT_ISSUES": True,
            "ADMINISTER_PROJECTS": True,
        }
        self.account_id: str | None = "acct-me"
        self.account_error: Exception | None = None
        self.resolve_error: Exception | None = None
        self.auto_actor: str = "acct-auto"
        self.auto_error: Exception | None = None
        self.groups_error: Exception | None = None
        self.createmeta: Any = {
            "projects": [
                {
                    "issuetypes": [
                        {
                            "id": "10010",
                            "fields": {"summary": {}, "reporter": {}, "customfield_10044": {}, "customfield_10045": {}},
                        }
                    ]
                }
            ]
        }
        self.snapshot: Snapshot | None = None
        self.held: dict[str, bool] = {}
        self.group_ids: dict[str, str] = {"jira-admins": "g-1"}
        self.global_roles: dict[str, str] = {"Administrators": "10360"}

    async def reflect(self, **_kwargs: Any) -> Snapshot:
        assert self.snapshot is not None
        return self.snapshot

    async def get_createmeta(self, project_key: str) -> Any:
        return self.createmeta

    async def resolve_user(self, value: str) -> str:
        if self.resolve_error is not None:
            raise self.resolve_error
        return self.users.get(value, value)

    async def resolve_permission_holder(self, holder_type: str, declared_value: str) -> str:
        if self.resolve_error is not None:
            raise self.resolve_error
        if holder_type == "user":
            return self.users.get(declared_value, declared_value)
        if holder_type == "projectRole":
            return self.global_roles.get(declared_value, declared_value)
        return declared_value

    async def resolve_security_level_member(self, *, member_type: str, member_value: str) -> str:
        if self.resolve_error is not None:
            raise self.resolve_error
        return member_value

    async def my_account_id(self) -> str:
        if self.account_error is not None:
            raise self.account_error
        assert self.account_id is not None
        return self.account_id

    async def user_groups(self, account_id: str) -> frozenset[str]:
        if self.groups_error is not None:
            raise self.groups_error
        return self.groups.get(account_id, frozenset())

    async def user_project_permissions(self, actor_id: str, project_id: str, keys: list[str]) -> dict[str, bool] | None:
        return self.perms

    async def find_automation_actor_id(self) -> str:
        if self.auto_error is not None:
            raise self.auto_error
        return self.auto_actor

    async def project_role_memberships(self, project_id: str, account_id: str) -> set[str]:
        if self.memberships_by_account is not None:
            return set(self.memberships_by_account.get(account_id, ()))
        return set(self.memberships)

    async def global_project_role_ids(self) -> dict[str, str]:
        return dict(self.global_roles)

    async def resolve_group_ids(self, names: list[str]) -> dict[str, str]:
        return {n: self.group_ids[n] for n in names if n in self.group_ids}

    async def my_project_permissions(self, project_id: str, keys: list[str]) -> dict[str, bool]:
        return {k: self.held.get(k, True) for k in keys}


def _engine(dialect: _Dialect) -> Engine:
    return Engine(base_url=BASE, dialect=cast("Any", dialect), client=cast("Any", None))


# ── small helpers ────────────────────────────────────────────────────
def test_role_named_matches_case_insensitively_and_misses():
    assert _role_named({"Administrators": 1}, "Administrators") == 1
    assert _role_named({"administrators": 2}, "Administrators") == 2
    assert _role_named({"Viewers": 3}, "Administrators") is None


@pytest.mark.asyncio
async def test_account_id_returns_none_when_dialect_raises():
    dialect = _Dialect()
    dialect.account_error = RuntimeError("no identity")
    assert await _account_id(dialect) is None
    dialect.account_error = None
    assert await _account_id(dialect) == "acct-me"


@pytest.mark.asyncio
async def test_createmeta_fields_rejects_non_dict_and_reads_projects():
    dialect = _Dialect()
    dialect.createmeta = ["not", "a", "dict"]
    assert await _createmeta_fields(dialect, "CHKCV") == {}
    dialect.createmeta = {"projects": [{"issuetypes": [{"id": 10010, "fields": {"summary": {}}}]}]}
    assert await _createmeta_fields(dialect, "CHKCV") == {"10010": {"summary"}}


def test_declared_workflow_and_restrict_parameters():
    open_s = Status(name="Open", category="new")
    done_s = Status(name="Done", category="done")
    default = Workflow(
        alias="wf_default",
        statuses=[open_s, done_s],
        initial=open_s,
        transitions=[Transition(name="Close", from_=["Open"], to="Done")],
    )
    mapped = Workflow(
        alias="wf_bug",
        statuses=[open_s, done_s],
        initial=open_s,
        transitions=[Transition(name="Close", from_=["Open"], to="Done")],
    )
    scheme = WorkflowScheme(alias="ws", default=default, mappings={"chk_cov_bug": mapped})

    class P(Project):
        __key__ = "WF"
        __issuetypes__: ClassVar[list] = [Bug]
        __workflow_scheme__ = scheme

    class Bare(Project):
        __key__ = "BARE"
        __issuetypes__: ClassVar[list] = [Bug]

    assert _declared_workflow(Bare, "wf_default") is None
    assert _declared_workflow(P, "wf_default") is default
    assert _declared_workflow(P, "wf_bug") is mapped
    assert _declared_workflow(P, "missing") is None

    assert _declared_restrict_parameters([], {}, {}, {}) is None
    assert _declared_restrict_parameters([ProjectRole("Missing")], {}, {}, {}) is None
    assert _declared_restrict_parameters([Group("ops")], {}, {}, {}) is None
    resolved = _declared_restrict_parameters(
        [ProjectRole("Administrators"), Group("ops"), User("svc@example.com"), Permission("EDIT_ISSUES")],
        {"administrators": "10360"},
        {"ops": "g-ops"},
        {"svc@example.com": "acct-svc"},
    )
    assert resolved == {
        "roleIds": "10360",
        "groupIds": "g-ops",
        "accountIds": "acct-svc",
        "permissionKeys": "EDIT_ISSUES",
    }
    # Unresolved user values fall back to the declared string.
    users_only = _declared_restrict_parameters([User("acct-raw")], {}, {}, {})
    assert users_only == {"accountIds": "acct-raw"}
    # No user holders: skip the accountIds parameter.
    roles_only = _declared_restrict_parameters([ProjectRole("Administrators")], {"Administrators": "10360"}, {}, {})
    assert roles_only == {"roleIds": "10360"}


# ── check_project branches the happy-path suite skips ─────────────────
@pytest.mark.asyncio
async def test_scheme_id_without_live_scheme_skips_membership():
    dialect = _Dialect()
    snap = _snap()
    del snap.issuetype_schemes["its-1"]
    dialect.snapshot = snap
    report = await check_project(_engine(dialect), Platform, _state())
    assert all("issue-type scheme" not in e for e in report.errors)


@pytest.mark.asyncio
async def test_issuetype_missing_create_screen_and_custom_field_not_in_state():
    report = CheckReport(project="CHKCV")
    state = _state()
    del state.custom_fields["chk_cov_severity"]
    _check_issuetype(Bug, state, _snap(), report, None, {})
    assert any("no create screen" in e for e in report.errors)

    report = CheckReport(project="CHKCV")
    _check_issuetype(Bug, state, _snap(), report, None, {"10010": {"summary", "customfield_10045"}})
    assert any("chk_cov_severity" in e and "not in state" in e for e in report.errors)


@pytest.mark.asyncio
async def test_cascading_missing_child_option_is_an_error():
    class CascBug(IssueType):
        __alias__ = "casc_bug"
        __title__ = "Casc Bug"
        summary: str
        env: Annotated[tuple[Literal["dev"], Literal["eu"]] | None, cascading_env_field]

    snap = Snapshot(server_info=ServerInfoSnapshot(deployment_type="Cloud", version="1", base_url=BASE))
    snap.projects["CASC"] = ProjectSnapshot(id="p2", key="CASC", name="C")
    snap.custom_fields["customfield_10099"] = CustomFieldSnapshot(
        id="customfield_10099",
        name="Environment",
        type_id="cascadingselect",
        options={"dev": "200"},
        child_options={"dev": {}},
    )
    snap.issuetypes["10011"] = IssueTypeSnapshot(id="10011", name="Casc Bug")
    state = StateFile(env="dev", jira_url=BASE)
    state.custom_fields["chk_cov_env"] = CustomFieldMapping(id="customfield_10099")
    state.issuetypes["casc_bug"] = SimpleMapping(id="10011")
    report = CheckReport(project="CASC")
    _check_issuetype(CascBug, state, snap, report, None, {"10011": {"summary", "customfield_10099"}})
    assert any("child option" in e and "eu" in e for e in report.errors)


@pytest.mark.asyncio
async def test_degraded_check_covers_state_gaps_and_system_fields():
    class SysBug(IssueType):
        __alias__ = "sys_bug"
        __title__ = "Sys Bug"
        summary: str
        fix_versions: list[str] | None = None
        severity: Annotated[Literal["S1", "S2"], severity_field]

    class SysProject(Project):
        __key__ = "CHKCV"
        __issuetypes__: ClassVar[list] = [SysBug]

    dialect = _Dialect()
    state = _state()
    report = CheckReport(project="CHKCV")
    dialect.createmeta = {"projects": [{"issuetypes": [{"id": "10010", "fields": {"summary": {}}}]}]}
    await _check_createmeta_only(dialect, SysProject, state, report)
    assert any("not in state" in e and "sys_bug" in e for e in report.errors)

    state.issuetypes["sys_bug"] = SimpleMapping(id="10010")
    report = CheckReport(project="CHKCV")
    dialect.createmeta = {
        "projects": [{"issuetypes": [{"id": "10010", "fields": {"summary": {}, "customfield_10044": {}}}]}]
    }
    await _check_createmeta_only(dialect, SysProject, state, report)
    assert any("fix_versions" in e and "not on the create screen" in e for e in report.errors)

    report = CheckReport(project="CHKCV")
    dialect.createmeta = {
        "projects": [
            {
                "issuetypes": [
                    {"id": "10010", "fields": {"summary": {}, "fixVersions": {}, "customfield_10044": {}}},
                ]
            }
        ]
    }
    await _check_createmeta_only(dialect, SysProject, state, report)
    assert report.errors == []
    assert any("verified" in info for info in report.infos)


# ── field configurations ─────────────────────────────────────────────
def test_field_configuration_skips_missing_mapping_and_reports_absent_live_config():
    fc = FieldConfiguration(alias="bug_fc", name="Bug FC", required=["Summary"], hidden=["Summary"])

    class FcBug(IssueType):
        __alias__ = "fc_bug"
        __title__ = "FC Bug"
        summary: str
        __field_configuration__ = fc

    class FcBug2(IssueType):
        __alias__ = "fc_bug2"
        __title__ = "FC Bug 2"
        summary: str
        __field_configuration__ = fc

    class FcProject(Project):
        __key__ = "CHKCV"
        __issuetypes__: ClassVar[list] = [FcBug, FcBug2]

    report = CheckReport(project="CHKCV")
    _check_field_configurations(FcProject, _state(), _snap(), report)
    assert report.errors == []  # mapping missing: skip

    state = _state()
    state.field_configurations["bug_fc"] = FieldConfigurationMapping(id="fc-missing")
    report = CheckReport(project="CHKCV")
    _check_field_configurations(FcProject, state, _snap(), report)
    assert any("not in Jira" in e for e in report.errors)

    snap = _snap()
    snap.field_configurations["fc-1"] = FieldConfigurationSnapshot(
        id="fc-1",
        name="Bug FC",
        items={
            "summary": FieldConfigurationItemSnapshot(field_id="summary", required=True, hidden=False),
            "customfield_99999": FieldConfigurationItemSnapshot(field_id="customfield_99999", required=True),
        },
    )
    state.field_configurations["bug_fc"] = FieldConfigurationMapping(id="fc-1")
    report = CheckReport(project="CHKCV")
    _check_field_configurations(FcProject, state, snap, report)
    assert any("customfield_99999" in w for w in report.warnings)


# ── roles ────────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_roles_cover_missing_unresolvable_absent_and_extra_actors():
    class RoleProject(Project):
        __key__ = "CHKCV"
        __issuetypes__: ClassVar[list] = [Bug]
        __roles__: ClassVar[dict[str, list[Any]] | None] = {
            "Administrators": [User("svc@example.com"), Group("jira-admins")],
            "Viewers": [User("ghost@example.com")],
        }

    dialect = _Dialect()
    report = CheckReport(project="CHKCV")
    await _check_roles(dialect, Platform, _state(), _snap(), report)  # no __roles__

    snap = _snap()
    await _check_roles(dialect, RoleProject, _state(), Snapshot(server_info=snap.server_info), report)

    snap.projects["CHKCV"] = ProjectSnapshot(
        id="proj-1",
        key="CHKCV",
        name="Platform",
        roles={
            "administrators": (
                RoleActorSnapshot(id="a1", type="user", parameter="acct-svc"),
                RoleActorSnapshot(id="a2", type="group", parameter="other-group"),
                RoleActorSnapshot(id="a3", type="user", parameter=""),  # skipped: empty parameter
            )
        },
    )
    report = CheckReport(project="CHKCV")
    await _check_roles(dialect, RoleProject, _state(), snap, report)
    assert any("Viewers" in e and "does not exist" in e for e in report.errors)
    assert any("jira-admins" in e and "not in the live role" in e for e in report.errors)
    assert any("other-group" in w for w in report.warnings)

    dialect.resolve_error = ConfigurationError("no such user")
    report = CheckReport(project="CHKCV")
    await _check_roles(dialect, RoleProject, _state(), snap, report)
    assert any("cannot resolve actor" in w for w in report.warnings)


# ── permission scheme ────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_permission_scheme_reports_binding_resolution_and_grant_drift():
    scheme = PermissionScheme(
        alias="plat_perms",
        name="Plat Perms",
        grants={"BROWSE_PROJECTS": [User("svc@example.com"), ProjectRole("Administrators")]},
        copy_from="Default Permission Scheme",
    )

    class PermProject(Project):
        __key__ = "CHKCV"
        __issuetypes__: ClassVar[list] = [Bug]
        __permission_scheme__ = scheme

    dialect = _Dialect()
    report = CheckReport(project="CHKCV")
    await _check_permission_scheme(dialect, Platform, _state(), _snap(), report)

    empty = Snapshot(server_info=_snap().server_info)
    await _check_permission_scheme(dialect, PermProject, _state(), empty, report)

    report = CheckReport(project="CHKCV")
    await _check_permission_scheme(dialect, PermProject, _state(), _snap(), report)
    assert any("not in state" in e for e in report.errors)

    unbound = _snap(permission_scheme_id="ps-live")
    unbound.permission_schemes["ps-live"] = PermissionSchemeSnapshot(
        id="ps-live",
        name="Plat Perms",
        grants=(
            PermissionGrantSnapshot(id="g0", permission="EDIT_ISSUES", holder_type="group", holder_parameter="all"),
        ),
    )
    report = CheckReport(project="CHKCV")
    await _check_permission_scheme(dialect, PermProject, _state(), unbound, report)
    assert any("not in state" in e for e in report.errors)
    assert any("inherited/unmanaged" in w for w in report.warnings)

    state = _state()
    state.permission_schemes["plat_perms"] = PermissionSchemeMapping(id="ps-declared")
    snap = _snap(permission_scheme_id="ps-live")
    report = CheckReport(project="CHKCV")
    await _check_permission_scheme(dialect, PermProject, state, snap, report)
    assert any("bound to permission scheme" in e for e in report.errors)

    snap = _snap(permission_scheme_id="ps-declared")
    report = CheckReport(project="CHKCV")
    await _check_permission_scheme(dialect, PermProject, state, snap, report)  # scheme_snap missing
    assert not any("grant" in e for e in report.errors)

    snap.permission_schemes["ps-declared"] = PermissionSchemeSnapshot(
        id="ps-declared",
        name="Plat Perms",
        grants=(
            PermissionGrantSnapshot(id="g1", permission="EDIT_ISSUES", holder_type="group", holder_parameter="all"),
            PermissionGrantSnapshot(
                id="g2", permission="BROWSE_PROJECTS", holder_type="user", holder_parameter="acct-svc"
            ),
        ),
    )
    dialect.resolve_error = ConfigurationError("cannot resolve")
    report = CheckReport(project="CHKCV")
    await _check_permission_scheme(dialect, PermProject, state, snap, report)
    assert any("cannot resolve" in w for w in report.warnings)

    snap.permission_schemes["ps-declared"] = PermissionSchemeSnapshot(
        id="ps-declared",
        name="Plat Perms",
        grants=(
            PermissionGrantSnapshot(
                id="g3", permission="BROWSE_PROJECTS", holder_type="projectRole", holder_parameter="10360"
            ),
        ),
    )
    report = CheckReport(project="CHKCV")
    await _check_permission_scheme(dialect, PermProject, state, snap, report)
    assert any("cannot resolve" in w for w in report.warnings)
    assert not any("10360" in w for w in report.warnings)

    snap.permission_schemes["ps-declared"] = PermissionSchemeSnapshot(
        id="ps-declared",
        name="Plat Perms",
        grants=(
            PermissionGrantSnapshot(id="g1", permission="EDIT_ISSUES", holder_type="group", holder_parameter="all"),
            PermissionGrantSnapshot(
                id="g2", permission="BROWSE_PROJECTS", holder_type="user", holder_parameter="acct-svc"
            ),
        ),
    )
    dialect.resolve_error = None
    report = CheckReport(project="CHKCV")
    await _check_permission_scheme(dialect, PermProject, state, snap, report)
    assert any("Administrators" in e and "not in the live scheme" in e for e in report.errors)
    assert any("inherited/unmanaged" in w for w in report.warnings)

    scheme.copy_from = None
    report = CheckReport(project="CHKCV")
    await _check_permission_scheme(dialect, PermProject, state, snap, report)
    assert any("not declared in the schema" in w for w in report.warnings)

    state.permission_schemes["plat_perms"].copy_from = "Default Permission Scheme"
    report = CheckReport(project="CHKCV")
    await _check_permission_scheme(dialect, PermProject, state, snap, report)
    assert any("inherited/unmanaged" in w for w in report.warnings)
    assert not any("not declared in the schema" in w for w in report.warnings)


# ── security scheme remainder ────────────────────────────────────────
@pytest.mark.asyncio
async def test_security_scheme_covers_binding_levels_members_and_resolution():
    scheme = SecurityScheme(
        alias="sec",
        name="Sec",
        levels=[
            SecurityLevel(
                id="pub",
                name="Public",
                description="open",
                members=[
                    SecurityLevelMember(type="group", name="jira-admins"),
                    SecurityLevelMember(type="user", name="svc@example.com"),
                ],
            ),
            SecurityLevel(id="priv", name="Private", members=[SecurityLevelMember(type="group", name="sec")]),
        ],
    )

    class SecProject(Project):
        __key__ = "CHKCV"
        __issuetypes__: ClassVar[list] = [Bug]
        __security_scheme__ = scheme

    dialect = _Dialect()
    report = CheckReport(project="CHKCV")
    await _check_security_scheme(dialect, Platform, _state(), _snap(), report)
    await _check_security_scheme(dialect, SecProject, _state(), Snapshot(server_info=_snap().server_info), report)

    report = CheckReport(project="CHKCV")
    await _check_security_scheme(dialect, SecProject, _state(), _snap(), report)
    assert any("not in state" in e for e in report.errors)

    state = _state()
    state.security_schemes["sec"] = SecuritySchemeMapping(id="sc-1", level_ids={"pub": "lv-1"})
    snap = _snap(issue_security_scheme_id="sc-other")
    report = CheckReport(project="CHKCV")
    await _check_security_scheme(dialect, SecProject, state, snap, report)
    assert any("bound to issue security scheme" in e for e in report.errors)

    snap = _snap(issue_security_scheme_id="sc-1")
    report = CheckReport(project="CHKCV")
    await _check_security_scheme(dialect, SecProject, state, snap, report)
    assert any("not in Jira" in e for e in report.errors)

    snap.security_schemes["sc-1"] = SecuritySchemeSnapshot(
        id="sc-1",
        name="Renamed",
        levels=[
            SecurityLevelSnapshot(
                id="lv-1",
                name="Public",
                description="closed",
                members=(
                    SecurityLevelMemberSnapshot(id="m-1", type="group", name="jira-admins", parameter="jira-admins"),
                    SecurityLevelMemberSnapshot(id="m-2", type="anyone", name="", parameter=""),
                    SecurityLevelMemberSnapshot(id="m-3", type="group", name="extra", parameter="extra"),
                ),
            )
        ],
    )
    dialect.resolve_error = ConfigurationError("no member")
    report = CheckReport(project="CHKCV")
    await _check_security_scheme(dialect, SecProject, state, snap, report)
    assert any("live name" in w for w in report.warnings)
    assert any("description differs" in w for w in report.warnings)
    assert any("cannot resolve" in w for w in report.warnings)

    dialect.resolve_error = None
    report = CheckReport(project="CHKCV")
    await _check_security_scheme(dialect, SecProject, state, snap, report)
    assert any("Private" in e and "not in the live scheme" in e for e in report.errors)
    assert any("svc@example.com" in e and "not in the live level" in e for e in report.errors)
    assert any("not declarable" in w for w in report.warnings)
    assert any("extra" in w and "not declared" in w for w in report.warnings)

    # Level matched by name when state has no level id; member matches raw declared value.
    state.security_schemes["sec"] = SecuritySchemeMapping(id="sc-1", level_ids={})
    snap.security_schemes["sc-1"].name = "Sec"
    snap.security_schemes["sc-1"].levels[0].description = "open"
    snap.security_schemes["sc-1"].levels[0].members = (
        SecurityLevelMemberSnapshot(id="m-1", type="group", name="jira-admins", parameter="jira-admins"),
        SecurityLevelMemberSnapshot(id="m-4", type="user", name="svc", parameter="svc@example.com"),
    )
    report = CheckReport(project="CHKCV")
    await _check_security_scheme(dialect, SecProject, state, snap, report)
    assert any("Private" in e for e in report.errors)


# ── screen lock + guards ─────────────────────────────────────────────
_LOCK_SEQ = 0


def _locked_schema(*, guards: list[Any] | None = None) -> type[Project]:
    global _LOCK_SEQ
    _LOCK_SEQ += 1
    n = _LOCK_SEQ
    view = Screen(alias=f"lk_view_{n}", name="V", fields=["Summary", severity_field, "Labels"])
    edit = Screen(alias=f"lk_edit_{n}", name="E", fields=["Summary", severity_field])
    scheme = ScreenScheme(alias=f"lk_ss_{n}", name="S", create=view, edit=edit, view=view)
    rules = None
    if guards is not None:
        rules = AutomationRuleScheme(alias=f"lk_rules_{n}", name=f"R{n}", rules=guards)

    ticket = type(
        f"Ticket{n}",
        (IssueType,),
        {
            "__alias__": f"bug_lk_{n}",
            "__title__": "Bug",
            "__screen_scheme__": scheme,
            "__annotations__": {"summary": str, "severity": Annotated[Literal["S1", "S2"], severity_field]},
        },
    )
    attrs: dict[str, Any] = {"__key__": "CHKCV", "__issuetypes__": [ticket]}
    if rules is not None:
        attrs["__automation_rule_scheme__"] = rules
    return type(f"Locked{n}", (Project,), attrs)


def _lock_snap(*, grants: tuple[PermissionGrantSnapshot, ...]) -> Snapshot:
    snap = _snap(permission_scheme_id="ps-1")
    snap.permission_schemes["ps-1"] = PermissionSchemeSnapshot(id="ps-1", name="P", grants=grants)
    snap.project_roles = {"Administrators": "10360"}
    return snap


@pytest.mark.asyncio
async def test_screen_lock_holder_rendering_and_early_returns():
    dialect = _Dialect()
    project = _locked_schema()
    report = CheckReport(project="CHKCV")
    await _check_screen_lock_coverage(dialect, project, _state(), Snapshot(server_info=_snap().server_info), report)

    snap = _snap()  # no permission scheme id
    await _check_screen_lock_coverage(dialect, project, _state(), snap, report)

    grants = (
        PermissionGrantSnapshot(id="g1", permission="EDIT_ISSUES", holder_type="group", holder_parameter="all-staff"),
        PermissionGrantSnapshot(id="g2", permission="EDIT_ISSUES", holder_type="user", holder_parameter="acct-1"),
        PermissionGrantSnapshot(
            id="g3", permission="EDIT_ISSUES", holder_type="applicationRole", holder_parameter="jira-software"
        ),
        PermissionGrantSnapshot(id="g4", permission="EDIT_ISSUES", holder_type="applicationRole", holder_parameter=""),
        PermissionGrantSnapshot(id="g5", permission="EDIT_ISSUES", holder_type="reporter", holder_parameter=""),
        PermissionGrantSnapshot(
            id="g6", permission="EDIT_ISSUES", holder_type="projectRole", holder_parameter="unknown-role"
        ),
    )
    report = CheckReport(project="CHKCV")
    await _check_screen_lock_coverage(dialect, project, _state(), _lock_snap(grants=grants), report)
    warning = next(w for w in report.warnings if "JRACLOUD-98054" in w)
    assert "group 'all-staff'" in warning
    assert "user 'acct-1'" in warning
    assert "application role 'jira-software'" in warning
    assert "any logged-in user" in warning
    assert "reporter" in warning
    assert "unknown-role" in warning


@pytest.mark.asyncio
async def test_screen_lock_guard_coverage_paths():
    empty_guard = ControlFieldGuard(
        alias="g_empty",
        name="Empty",
        fields=None,
        allowed_writers=[User("svc@example.com")],
    )
    # fields=None derives from control fields; a project with no locked
    # fields makes _guard_field_refs return [] and the loop continues.
    view = Screen(alias="open_v", name="V", fields=["Summary"])
    open_scheme = ScreenScheme(alias="open_ss", name="S", create=view, edit=view, view=view)
    rules = AutomationRuleScheme(alias="open_rules", name="R", rules=[empty_guard])

    class OpenTicket(IssueType):
        __alias__ = "bug"
        __screen_scheme__ = open_scheme
        summary: str

    class OpenProject(Project):
        __key__ = "OPEN"
        __issuetypes__: ClassVar[list] = [OpenTicket]
        __automation_rule_scheme__ = rules

    grants = (PermissionGrantSnapshot(id="g1", permission="EDIT_ISSUES", holder_type="group", holder_parameter="all"),)
    dialect = _Dialect()
    report = CheckReport(project="OPEN")
    open_snap = _lock_snap(grants=grants)
    open_snap.projects["OPEN"] = ProjectSnapshot(id="proj-open", key="OPEN", name="Open", permission_scheme_id="ps-1")
    await _check_screen_lock_coverage(dialect, OpenProject, _state(), open_snap, report)

    impact_guard = ControlFieldGuard(
        alias="g_impact",
        name="Guard Impact",
        fields=[severity_field, "Labels"],
        allowed_writers=[User("svc@example.com"), Group("jira-admins"), ProjectRole("Administrators")],
        actor=User("lead@example.com"),
    )
    project = _locked_schema(guards=[impact_guard])
    aliases = ["g_impact.chk_cov_severity", "g_impact.Labels"]

    report = CheckReport(project="CHKCV")
    await _check_screen_lock_coverage(dialect, project, _state(), _lock_snap(grants=grants), report)
    assert any("not fully applied" in w for w in report.warnings)

    state = _state()
    state.automation_rules[aliases[0]] = AutomationRuleMapping(id="uuid-1")
    report = CheckReport(project="CHKCV")
    await _check_screen_lock_coverage(dialect, project, state, _lock_snap(grants=grants), report)
    assert any("not fully applied" in w for w in report.warnings)

    state.automation_rules[aliases[1]] = AutomationRuleMapping(id="uuid-2")
    snap = _lock_snap(grants=grants)
    snap.automation_rules["uuid-1"] = AutomationRuleSnapshot(uuid="uuid-1", name="a", state="DISABLED")
    snap.automation_rules["uuid-2"] = AutomationRuleSnapshot(uuid="uuid-2", name="b", state="ENABLED")
    report = CheckReport(project="CHKCV")
    await _check_screen_lock_coverage(dialect, project, state, snap, report)
    assert any("disabled rule" in w for w in report.warnings)

    snap.automation_rules["uuid-1"].state = "ENABLED"
    dialect.groups["acct-lead"] = frozenset()
    dialect.memberships = set()
    report = CheckReport(project="CHKCV")
    await _check_screen_lock_coverage(dialect, project, state, snap, report)
    assert any("declared actor" in w for w in report.warnings)
    dialect.memberships = {"Administrators"}

    dialect.users["svc@example.com"] = "acct-svc"
    dialect.groups["acct-svc"] = frozenset({"jira-admins"})
    dialect.memberships_by_account = {"acct-svc": {"Administrators"}, "acct-lead": {"Administrators"}}
    dialect.account_id = "acct-me"
    dialect.groups["acct-me"] = frozenset()
    report = CheckReport(project="CHKCV")
    await _check_screen_lock_coverage(dialect, project, state, snap, report)
    assert any("authenticated account" in w for w in report.warnings)

    dialect.account_error = RuntimeError("nope")
    report = CheckReport(project="CHKCV")
    await _check_screen_lock_coverage(dialect, project, state, snap, report)
    # account_id is None: operator check is skipped, guard covers fields.
    assert any("covered by automation guard" in info for info in report.infos)

    dialect.account_error = None
    dialect.account_id = "acct-svc"
    dialect.memberships_by_account = None
    report = CheckReport(project="CHKCV")
    await _check_screen_lock_coverage(dialect, project, state, snap, report)
    assert any("covered by automation guard" in info for info in report.infos)

    # Guard with no declared actor skips the actor allow-list check.
    no_actor_guard = ControlFieldGuard(
        alias="g_no_actor",
        name="No actor",
        fields=["Labels"],
        allowed_writers=[User("svc@example.com")],
    )
    no_actor_project = _locked_schema(guards=[no_actor_guard])
    state.automation_rules["g_no_actor"] = AutomationRuleMapping(id="uuid-na")
    snap.automation_rules["uuid-na"] = AutomationRuleSnapshot(uuid="uuid-na", name="na", state="ENABLED")
    report = CheckReport(project="CHKCV")
    await _check_screen_lock_coverage(dialect, no_actor_project, state, snap, report)

    # Second guard reuses the already-fetched account id.
    second = ControlFieldGuard(
        alias="g_second",
        name="Second",
        fields=["Labels"],
        allowed_writers=[User("svc@example.com")],
        actor=User("svc@example.com"),
    )
    two = _locked_schema(guards=[impact_guard, second])
    state.automation_rules["g_second"] = AutomationRuleMapping(id="uuid-2b")
    snap.automation_rules["uuid-2b"] = AutomationRuleSnapshot(uuid="uuid-2b", name="s", state="ENABLED")
    report = CheckReport(project="CHKCV")
    await _check_screen_lock_coverage(dialect, two, state, snap, report)

    state.automation_rules[aliases[0]].allow_lockout = True
    state.automation_rules[aliases[1]].allow_lockout = True
    report = CheckReport(project="CHKCV")
    await _check_screen_lock_coverage(dialect, project, state, snap, report)
    assert any("--allow-lockout" in info for info in report.infos)


def test_live_edit_screen_fields_and_guard_field_refs():
    state = _state()
    snap = _snap()
    assert _live_edit_screen_fields(snap, snap.projects["CHKCV"], state) == {}

    snap.projects["CHKCV"] = ProjectSnapshot(
        id="proj-1", key="CHKCV", name="Platform", issuetype_screen_scheme_id="itss-1"
    )
    assert _live_edit_screen_fields(snap, snap.projects["CHKCV"], state) == {}

    snap.issuetype_screen_schemes["itss-1"] = IssueTypeScreenSchemeSnapshot(
        id="itss-1",
        name="ITSS",
        mappings=(
            IssueTypeScreenSchemeMappingSnapshot(issuetype_id="10010", screen_scheme_id="missing"),
            IssueTypeScreenSchemeMappingSnapshot(issuetype_id="default", screen_scheme_id="ss-no-edit"),
            IssueTypeScreenSchemeMappingSnapshot(issuetype_id="10010", screen_scheme_id="ss-missing-screen"),
            IssueTypeScreenSchemeMappingSnapshot(issuetype_id="10010", screen_scheme_id="ss-ok"),
            IssueTypeScreenSchemeMappingSnapshot(issuetype_id="default", screen_scheme_id="ss-ok"),
            IssueTypeScreenSchemeMappingSnapshot(issuetype_id="999", screen_scheme_id="ss-ok"),
        ),
    )
    snap.screen_schemes["ss-no-edit"] = ScreenSchemeSnapshot(id="ss-no-edit", name="n", mappings={"create": "scr-1"})
    snap.screen_schemes["ss-missing-screen"] = ScreenSchemeSnapshot(
        id="ss-missing-screen", name="m", mappings={"edit": "no-such"}
    )
    snap.screen_schemes["ss-ok"] = ScreenSchemeSnapshot(id="ss-ok", name="ok", mappings={"edit": "scr-edit"})
    snap.screens["scr-edit"] = ScreenSnapshot(
        id="scr-edit",
        name="Edit",
        tabs=(ScreenTabSnapshot(id="t1", name="F", fields=("summary", "customfield_10044")),),
    )
    fields = _live_edit_screen_fields(snap, snap.projects["CHKCV"], state)
    assert fields["Bug"] == {"summary", "customfield_10044"}
    assert fields["default"] == {"summary", "customfield_10044"}
    assert "999" in fields

    derived = ControlFieldGuard(alias="g_der", name="D", fields=None, allowed_writers=[User("svc@example.com")])
    project = _locked_schema()
    assert "Labels" in _guard_field_refs(derived, project)
    explicit = ControlFieldGuard(
        alias="g_ex", name="E", fields=[severity_field, "Labels"], allowed_writers=[User("svc@example.com")]
    )
    assert _guard_field_refs(explicit, project) == ["chk_cov_severity", "Labels"]


@pytest.mark.asyncio
async def test_guard_runtime_health_paths():
    dialect = _Dialect()
    report = CheckReport(project="CHKCV")
    await _check_guards(dialect, Platform, _state(), Snapshot(server_info=_snap().server_info), report)
    await _check_guards(dialect, Platform, _state(), _snap(), report)  # no guards with fields

    guard = ControlFieldGuard(
        alias="g_health",
        name="Health",
        fields=[severity_field, "Labels"],
        allowed_writers=[User("svc@example.com")],
        actor=User("svc@example.com"),
    )
    project = _locked_schema(guards=[guard])
    # Put guarded fields on the declared Edit screen so validate-style
    # derivation is not the point; runtime compares live screens.
    report = CheckReport(project="CHKCV")
    await _check_guards(dialect, project, _state(), _snap(), report)  # not applied

    state = _state()
    state.automation_rules["g_health.chk_cov_severity"] = AutomationRuleMapping(id="u1")
    state.automation_rules["g_health.Labels"] = AutomationRuleMapping(id="u2")

    snap = _snap(issuetype_screen_scheme_id="itss-1", issue_security_scheme_id="sc-1")
    snap.issuetype_screen_schemes["itss-1"] = IssueTypeScreenSchemeSnapshot(
        id="itss-1",
        name="ITSS",
        mappings=(IssueTypeScreenSchemeMappingSnapshot(issuetype_id="10010", screen_scheme_id="ss-ok"),),
    )
    snap.screen_schemes["ss-ok"] = ScreenSchemeSnapshot(id="ss-ok", name="ok", mappings={"edit": "scr-edit"})
    snap.screens["scr-edit"] = ScreenSnapshot(
        id="scr-edit", name="Edit", tabs=(ScreenTabSnapshot(id="t1", name="F", fields=("summary",)),)
    )
    report = CheckReport(project="CHKCV")
    await _check_guards(dialect, project, state, snap, report)
    assert any("not on the live Edit screen" in e for e in report.errors)

    # No live Edit screens resolved: skip the off-screen comparison.
    bare = _snap()
    report = CheckReport(project="CHKCV")
    await _check_guards(dialect, project, state, bare, report)

    # Guarded fields present on the live Edit screen: no off-screen error.
    snap.screens["scr-edit"] = ScreenSnapshot(
        id="scr-edit",
        name="Edit",
        tabs=(ScreenTabSnapshot(id="t1", name="F", fields=("summary", "customfield_10044", "labels")),),
    )
    report = CheckReport(project="CHKCV")
    await _check_guards(dialect, project, state, snap, report)
    assert not any("not on the live Edit screen" in e for e in report.errors)

    dialect.resolve_error = ConfigurationError("no actor")
    report = CheckReport(project="CHKCV")
    await _check_guards(dialect, project, state, snap, report)
    assert any("cannot resolve guard" in w for w in report.warnings)

    dialect.resolve_error = None
    no_actor = ControlFieldGuard(
        alias="g_auto",
        name="Auto",
        fields=[severity_field],
        allowed_writers=[User("svc@example.com")],
    )
    auto_project = _locked_schema(guards=[no_actor])
    state.automation_rules["g_auto"] = AutomationRuleMapping(id="u3")
    dialect.auto_error = StintError("cannot find automation actor")
    report = CheckReport(project="CHKCV")
    await _check_guards(dialect, auto_project, state, snap, report)
    assert any("cannot find guard" in w for w in report.warnings)
    dialect.auto_error = None

    snap.security_schemes["sc-1"] = SecuritySchemeSnapshot(
        id="sc-1",
        name="Sec",
        default_security_level_id="lv-1",
        levels=[
            SecurityLevelSnapshot(
                id="lv-1",
                name="Default",
                members=(
                    SecurityLevelMemberSnapshot(id="m1", type="user", name="other", parameter="acct-other"),
                    SecurityLevelMemberSnapshot(id="m2", type="group", name="sec-group", parameter="sec-group"),
                ),
            )
        ],
    )
    dialect.groups["acct-svc"] = frozenset()
    report = CheckReport(project="CHKCV")
    await _check_guards(dialect, project, state, snap, report)
    assert any("default security level" in w for w in report.warnings)

    dialect.groups_error = StintError("groups failed")
    report = CheckReport(project="CHKCV")
    await _check_guards(dialect, project, state, snap, report)
    assert any("default security level" in w for w in report.warnings)
    dialect.groups_error = None

    dialect.groups["acct-svc"] = frozenset({"sec-group"})
    dialect.perms = None
    report = CheckReport(project="CHKCV")
    await _check_guards(dialect, project, state, snap, report)
    assert any("could not be verified" in info for info in report.infos)

    dialect.perms = {"BROWSE_PROJECTS": False, "EDIT_ISSUES": False, "ADMINISTER_PROJECTS": False}
    report = CheckReport(project="CHKCV")
    await _check_guards(dialect, project, state, snap, report)
    assert any("lacks" in w and "BROWSE_PROJECTS" in w for w in report.warnings)
    assert any("ADMINISTER_PROJECTS" in w for w in report.warnings)

    # default_security_level_id miss falls back to is_default; actor is a user member.
    snap.security_schemes["sc-1"].default_security_level_id = "nope"
    snap.security_schemes["sc-1"].levels[0].is_default = True
    snap.security_schemes["sc-1"].levels[0].members = (
        SecurityLevelMemberSnapshot(id="m1", type="user", name="svc", parameter="acct-svc"),
    )
    dialect.perms = {"BROWSE_PROJECTS": True, "EDIT_ISSUES": True, "ADMINISTER_PROJECTS": True}
    report = CheckReport(project="CHKCV")
    await _check_guards(dialect, project, state, snap, report)
    assert not any("default security level" in w for w in report.warnings)

    # No matching default level: skip membership check.
    snap.security_schemes["sc-1"].levels[0].is_default = False
    report = CheckReport(project="CHKCV")
    await _check_guards(dialect, project, state, snap, report)


# ── workflows ────────────────────────────────────────────────────────
def _wf_objects() -> tuple[Any, Workflow, WorkflowScheme]:
    open_s = Status(name="Open", category="new")
    done_s = Status(name="Done", category="done")
    wf = Workflow(
        alias="plat_wf",
        name="Plat WF",
        statuses=[open_s, done_s],
        initial=open_s,
        transitions=[
            Transition(
                name="Close",
                from_=["Open"],
                to="Done",
                restrict_to=[
                    User("svc@example.com"),
                    User("acct-raw"),
                    Group("jira-admins"),
                    Permission("EDIT_ISSUES"),
                ],
            )
        ],
        status_properties={"Done": {"jira.issue.editable": "false"}},
    )
    scheme = WorkflowScheme(alias="plat_ws", name="Plat WS", default=wf)
    return open_s, wf, scheme


@pytest.mark.asyncio
async def test_workflows_early_returns_and_drift():
    dialect = _Dialect()
    report = CheckReport(project="CHKCV")
    await _check_workflows(dialect, Platform, _state(), _snap(), report)

    _open_s, _wf, scheme = _wf_objects()

    class WfProject(Project):
        __key__ = "CHKCV"
        __issuetypes__: ClassVar[list] = [Bug]
        __workflow_scheme__ = scheme

    await _check_workflows(dialect, WfProject, _state(), Snapshot(server_info=_snap().server_info), report)
    await _check_workflows(dialect, WfProject, _state(), _snap(), report)  # not in state

    state = _state()
    state.workflow_schemes["plat_ws"] = WorkflowSchemeMapping(id="ws-1", default_workflow="plat_wf")
    await _check_workflows(dialect, WfProject, state, _snap(), report)  # scheme not live

    snap = _snap(workflow_scheme_id="ws-live")
    snap.workflow_schemes["ws-live"] = WorkflowSchemeSnapshot(id="ws-other", name="WS", default_workflow="Other")
    report = CheckReport(project="CHKCV")
    await _check_workflows(dialect, WfProject, state, snap, report)
    assert any("out-of-band rebind" in e for e in report.errors)
    assert any("default workflow" in e for e in report.errors)

    snap.workflow_schemes["ws-live"] = WorkflowSchemeSnapshot(id="ws-live", name="WS", default_workflow="Plat WF")
    report = CheckReport(project="CHKCV")
    await _check_workflows(dialect, WfProject, state, snap, report)  # wf not in state

    state.workflows["plat_wf"] = WorkflowMapping(id="wf-1", name="Plat WF")
    report = CheckReport(project="CHKCV")
    await _check_workflows(dialect, WfProject, state, snap, report)
    assert any("no workflow named" in e for e in report.errors)

    # Live workflow found by id when the recorded name drifted.
    state.workflows["plat_wf"] = WorkflowMapping(id="wf-1", name="Old Name")
    snap.workflows["Plat WF"] = WorkflowSnapshot(
        id="wf-1",
        name="Plat WF",
        statuses=(
            WorkflowStatusSnapshot(id="1", name="Open", category="indeterminate"),
            WorkflowStatusSnapshot(id="2", name="Done", category="done"),
        ),
        transitions=(
            TransitionSnapshot(id="t0", name="Create", to_status="Done", is_initial=True),
            TransitionSnapshot(
                id="t1",
                name="Close",
                conditions={
                    "conditions": [
                        {
                            "ruleKey": "system:restrict-issue-transition",
                            "parameters": {"permissionKeys": "TRANSITION_ISSUES"},
                        }
                    ]
                },
            ),
            TransitionSnapshot(id="t2", name="Reopen"),
        ),
        status_properties={"Done": {"jira.issue.editable": "true"}, "Open": {}},
    )
    dialect.resolve_error = ConfigurationError("email lookup failed")
    dialect.groups = {"acct-me": frozenset({"jira-admins"})}
    dialect.held = {"TRANSITION_ISSUES": True, "EDIT_ISSUES": True}
    dialect.memberships = {"Administrators"}
    report = CheckReport(project="CHKCV")
    await _check_workflows(dialect, WfProject, state, snap, report)
    assert any("declared status" in e or "category" in e or "initial status" in e for e in report.errors)
    assert any("properties drift" in w for w in report.warnings)
    assert any("Reopen" in w and "not declared" in w for w in report.warnings)

    # Missing declared transition + lost lockout.
    snap.workflows["Plat WF"] = WorkflowSnapshot(
        id="wf-1",
        name="Plat WF",
        statuses=(
            WorkflowStatusSnapshot(id="1", name="Open", category="new"),
            WorkflowStatusSnapshot(id="2", name="Done", category="done"),
        ),
        transitions=(TransitionSnapshot(id="t0", name="Create", to_status="Open", is_initial=True),),
        status_properties={"Done": {"jira.issue.editable": "false"}},
    )
    dialect.resolve_error = None
    dialect.account_id = "acct-me"
    dialect.groups = {}
    dialect.held = {}
    dialect.memberships = set()
    report = CheckReport(project="CHKCV")
    await _check_workflows(dialect, WfProject, state, snap, report)
    assert any("declared transition 'Close'" in e for e in report.errors)

    snap.workflows["Plat WF"] = WorkflowSnapshot(
        id="wf-1",
        name="Plat WF",
        statuses=(WorkflowStatusSnapshot(id="1", name="Open", category="new"),),
        transitions=(TransitionSnapshot(id="t0", name="Create", to_status="Open", is_initial=True),),
    )
    report = CheckReport(project="CHKCV")
    await _check_workflows(dialect, WfProject, state, snap, report)
    assert any("declared status 'Done'" in e for e in report.errors)

    # Scheme mapping workflow alias the project scheme does not declare.
    state.workflow_schemes["plat_ws"].mappings["bug"] = "ghost_wf"
    state.workflows["ghost_wf"] = WorkflowMapping(id="wf-ghost", name="Ghost")
    snap.workflows["Ghost"] = WorkflowSnapshot(id="wf-ghost", name="Ghost")
    report = CheckReport(project="CHKCV")
    await _check_workflows(dialect, WfProject, state, snap, report)


def _matching_plat_workflow(*, name: str = "Plat WF", close_to: str = "Done", close_from: tuple[str, ...] = ("Open",)):
    return WorkflowSnapshot(
        id="wf-1",
        name=name,
        statuses=(
            WorkflowStatusSnapshot(id="1", name="Open", category="new"),
            WorkflowStatusSnapshot(id="2", name="Done", category="done"),
        ),
        transitions=(
            TransitionSnapshot(id="t0", name="Create", to_status="Open", is_initial=True),
            TransitionSnapshot(id="t1", name="Close", from_statuses=close_from, to_status=close_to),
        ),
        status_properties={"Done": {"jira.issue.editable": "false"}},
    )


def _plat_check_state() -> StateFile:
    state = _state()
    state.workflow_schemes["plat_ws"] = WorkflowSchemeMapping(id="ws-1", default_workflow="plat_wf")
    state.workflows["plat_wf"] = WorkflowMapping(id="wf-1", name="Plat WF")
    return state


def _plat_check_snap(live: WorkflowSnapshot) -> Snapshot:
    snap = _snap(workflow_scheme_id="ws-1")
    snap.workflow_schemes["ws-1"] = WorkflowSchemeSnapshot(id="ws-1", name="WS", default_workflow=live.name)
    snap.workflows[live.name] = live
    return snap


@pytest.mark.asyncio
async def test_check_reports_workflow_rename():
    _open_s, _wf, scheme = _wf_objects()

    class WfProject(Project):
        __key__ = "CHKCV"
        __issuetypes__: ClassVar[list] = [Bug]
        __workflow_scheme__ = scheme

    dialect = _Dialect()
    live = _matching_plat_workflow(name="Renamed Plat WF")
    report = CheckReport(project="CHKCV")
    await _check_workflows(dialect, WfProject, _plat_check_state(), _plat_check_snap(live), report)
    assert any("workflow 'plat_wf'" in e and "Renamed Plat WF" in e and "Plat WF" in e for e in report.errors)


@pytest.mark.asyncio
async def test_check_reports_transition_target_and_source_drift():
    open_s = Status(name="Open", category="new")
    done_s = Status(name="Done", category="done")
    wf = Workflow(
        alias="plat_wf",
        name="Plat WF",
        statuses=[open_s, done_s],
        initial=open_s,
        transitions=[Transition(name="Close", from_=["Open"], to="Done")],
    )
    scheme = WorkflowScheme(alias="plat_ws", name="Plat WS", default=wf)

    class WfProject(Project):
        __key__ = "CHKCV"
        __issuetypes__: ClassVar[list] = [Bug]
        __workflow_scheme__ = scheme

    dialect = _Dialect()
    report = CheckReport(project="CHKCV")
    await _check_workflows(
        dialect,
        WfProject,
        _plat_check_state(),
        _plat_check_snap(_matching_plat_workflow(close_to="Open")),
        report,
    )
    assert any("Close" in e and "Open" in e and "Done" in e for e in report.errors)

    report = CheckReport(project="CHKCV")
    await _check_workflows(
        dialect,
        WfProject,
        _plat_check_state(),
        _plat_check_snap(_matching_plat_workflow(close_from=("Done",))),
        report,
    )
    assert any("Close" in e and "Done" in e and "Open" in e for e in report.errors)

    report = CheckReport(project="CHKCV")
    await _check_workflows(
        dialect,
        WfProject,
        _plat_check_state(),
        _plat_check_snap(_matching_plat_workflow()),
        report,
    )
    assert not any("goes to" in e or "starts from" in e or "name is" in e for e in report.errors)
    assert not any("allow-lockout" in e for e in report.errors)
    assert any("Create" in w and "not declared" in w for w in report.warnings)

    _open_s, _status_wf, status_scheme = _wf_objects()

    class StatusWfProject(Project):
        __key__ = "CHKCV"
        __issuetypes__: ClassVar[list] = [Bug]
        __workflow_scheme__ = status_scheme

    report = CheckReport(project="CHKCV")
    await _check_workflows(
        dialect,
        StatusWfProject,
        _plat_check_state(),
        _plat_check_snap(_matching_plat_workflow()),
        report,
    )
    assert not any("goes to" in e or "starts from" in e for e in report.errors)


@pytest.mark.asyncio
async def test_check_finds_workflow_by_name_when_recorded_id_is_gone():
    _open_s, _wf, scheme = _wf_objects()

    class WfProject(Project):
        __key__ = "CHKCV"
        __issuetypes__: ClassVar[list] = [Bug]
        __workflow_scheme__ = scheme

    dialect = _Dialect()
    state = _plat_check_state()
    state.workflows["plat_wf"] = WorkflowMapping(id="wf-missing", name="Plat WF")
    live = _matching_plat_workflow()
    report = CheckReport(project="CHKCV")
    await _check_workflows(dialect, WfProject, state, _plat_check_snap(live), report)
    assert not any("no workflow named" in e for e in report.errors)


@pytest.mark.asyncio
async def test_workflow_lockout_error_when_restrict_strands_the_account():
    _open_s, _wf, scheme = _wf_objects()
    # Restrict Close to a user the account is not.
    assert scheme.default is not None
    scheme.default.transitions[0].restrict_to = [User("acct-other")]

    class WfProject(Project):
        __key__ = "CHKCV"
        __issuetypes__: ClassVar[list] = [Bug]
        __workflow_scheme__ = scheme

    dialect = _Dialect()
    dialect.account_id = "acct-me"
    dialect.groups = {}
    dialect.memberships = set()
    state = _state()
    state.workflow_schemes["plat_ws"] = WorkflowSchemeMapping(id="ws-1", default_workflow="plat_wf")
    state.workflows["plat_wf"] = WorkflowMapping(id="wf-1", name="Plat WF")
    snap = _snap(workflow_scheme_id="ws-1")
    snap.workflow_schemes["ws-1"] = WorkflowSchemeSnapshot(id="ws-1", name="WS", default_workflow="Plat WF")
    snap.workflows["Plat WF"] = WorkflowSnapshot(
        id="wf-1",
        name="Plat WF",
        statuses=(
            WorkflowStatusSnapshot(id="1", name="Open", category="new"),
            WorkflowStatusSnapshot(id="2", name="Done", category="done"),
        ),
        transitions=(
            TransitionSnapshot(id="t0", name="Create", to_status="Open", is_initial=True),
            TransitionSnapshot(id="t1", name="Close"),  # unrestricted today
        ),
    )
    report = CheckReport(project="CHKCV")
    await _check_workflows(dialect, WfProject, state, snap, report)
    assert any("allow-lockout" in e for e in report.errors)


# ── schema drift reporting ───────────────────────────────────────────
@pytest.mark.asyncio
async def test_schema_drift_formats_changes_and_filters_warnings(monkeypatch):
    from stint.autogen.diff import Change, CreateCustomField, DiffResult, SetProjectPermissionScheme

    registry.register_issuetype(Bug)
    registry.register_project(Platform)
    registry.register_custom_field(severity_field)

    class Other:
        __key__ = "CHKCV"

    registry.projects["OTHER"] = Other  # ty: ignore[invalid-assignment]
    report = CheckReport(project="CHKCV")
    await _report_schema_drift(_Dialect(), Platform, _snap(), _state(), report)

    report = CheckReport(project="GONE")

    class Gone(Project):
        __key__ = "GONE"
        __issuetypes__: ClassVar[list] = [Bug]

    await _report_schema_drift(_Dialect(), Gone, _snap(), _state(), report)  # not registered

    dup = CreateCustomField(alias="chk_cov_severity", name="Bug Severity", type_id="t", description="", options=())

    def fake_diff(*, desired, snapshot, state, allow_delete=False, member_params=None):
        return DiffResult(
            changes=[
                dup,
                dup,  # seen skip
                SetProjectPermissionScheme(project_alias="CHKCV", scheme_alias="plat_perms"),
                Change(),  # dataclass, no alias, empty detail
                cast("Any", SimpleNamespace()),  # not a dataclass
            ],
            warnings=[
                "screen 's': state references id '1' but it's not present in Jira",
                "screen 's': state references id '1' but it's not present in Jira",
                "custom_field 'orphan' is in state but not in schema. Re-run with --allow-delete",
            ],
        )

    monkeypatch.setattr("stint.autogen.diff.diff", fake_diff)
    report = CheckReport(project="CHKCV")
    report.warnings.append("schema drift: screen 's': state references id '1' but it's not present in Jira")
    await _report_schema_drift(_Dialect(), Platform, _snap(), _state(), report)
    report = CheckReport(project="CHKCV")
    await _report_schema_drift(_Dialect(), Platform, _snap(), _state(), report)
    assert any("not present in Jira" in w for w in report.warnings)
    assert any("CreateCustomField chk_cov_severity" in e for e in report.errors)
    assert any("SetProjectPermissionScheme plat_perms" in e for e in report.errors)
    assert any(e == "schema drift: Change" for e in report.errors)
    assert any(e == "schema drift: SimpleNamespace" for e in report.errors)
    assert not any("orphan" in w for w in report.warnings)


@pytest.mark.asyncio
async def test_check_resolves_every_declared_user_email_and_skips_foreign_deletes():
    from stint.autogen.desired import (
        DesiredAutomationRule,
        DesiredComponent,
        DesiredPermissionGrant,
        DesiredPermissionScheme,
        DesiredProject,
        DesiredRoleActors,
        DesiredSecurityLevel,
        DesiredSecurityLevelMember,
        DesiredSecurityScheme,
        DesiredSnapshot,
    )
    from stint.autogen.diff import CreateCustomField, DeleteScreen
    from stint.schema.screen import Screen

    desired = DesiredSnapshot(
        security_schemes={
            "sec": DesiredSecurityScheme(
                alias="sec",
                name="Sec",
                description="",
                levels=(
                    DesiredSecurityLevel(
                        alias="pub",
                        name="Public",
                        description="",
                        is_default=True,
                        members=(
                            DesiredSecurityLevelMember(type="group", value="jira-users"),
                            DesiredSecurityLevelMember(type="user", value="svc@example.com"),
                            DesiredSecurityLevelMember(type="user", value="svc@example.com"),
                            DesiredSecurityLevelMember(type="user", value="acct-already"),
                        ),
                    ),
                ),
                default_level="pub",
                project="CHKCV",
            )
        },
        projects={
            "CHKCV": DesiredProject(
                alias="CHKCV",
                key="CHKCV",
                name="Platform",
                project_type_key="software",
                lead="",
                description="",
                style="company-managed",
                issuetype_scheme=None,
                issuetype_screen_scheme=None,
                field_configuration_scheme=None,
                security_scheme="sec",
                roles=(
                    DesiredRoleActors(
                        role_name="Administrators",
                        actors=(("group", "jira-admins"), ("user", "svc@example.com"), ("user", "lead@example.com")),
                    ),
                ),
            )
        },
        permission_schemes={
            "perms": DesiredPermissionScheme(
                alias="perms",
                name="Perms",
                description="",
                copy_from=None,
                project="CHKCV",
                grants=(
                    DesiredPermissionGrant(
                        permission="BROWSE_PROJECTS", holder_type="group", holder_parameter="jira-users"
                    ),
                    DesiredPermissionGrant(
                        permission="BROWSE_PROJECTS", holder_type="user", holder_parameter="svc@example.com"
                    ),
                    DesiredPermissionGrant(
                        permission="ADMINISTER_PROJECTS", holder_type="user", holder_parameter="grant@example.com"
                    ),
                ),
            )
        },
        automation_rules={
            "rule": DesiredAutomationRule(
                alias="rule",
                name="Rule",
                description="",
                payload={},
                refs=(("owner", "user", "rule@example.com"), ("group", "group", "jira-users")),
                actor="actor@example.com",
            ),
            "plain": DesiredAutomationRule(
                alias="plain", name="Plain", description="", payload={}, actor="svc@example.com"
            ),
            "no_actor": DesiredAutomationRule(alias="no_actor", name="No Actor", description="", payload={}),
        },
        components={
            "api": DesiredComponent(
                alias="api",
                name="API",
                project="CHKCV",
                description="",
                lead="comp@example.com",
                assignee_type="COMPONENT_LEAD",
            ),
            "plain": DesiredComponent(
                alias="plain",
                name="Plain",
                project="CHKCV",
                description="",
                lead="",
                assignee_type="PROJECT_DEFAULT",
            ),
        },
    )

    class _Resolve:
        async def resolve_user(self, value: str) -> str:
            return {
                "svc@example.com": "acct-svc",
                "lead@example.com": "acct-lead",
                "grant@example.com": "acct-grant",
                "rule@example.com": "acct-rule",
                "actor@example.com": "acct-actor",
                "comp@example.com": "acct-comp",
            }.get(value, value)

        async def resolve_security_level_member(self, *, member_type: str, member_value: str) -> str:
            return await self.resolve_user(member_value)

    dialect = _Resolve()
    resolved = await _resolve_member_params(dialect, desired)
    assert resolved["svc@example.com"] == "acct-svc"
    assert resolved["lead@example.com"] == "acct-lead"
    assert resolved["grant@example.com"] == "acct-grant"
    assert resolved["rule@example.com"] == "acct-rule"
    assert resolved["actor@example.com"] == "acct-actor"
    assert resolved["comp@example.com"] == "acct-comp"

    class _UserOnly:
        async def resolve_user(self, value: str) -> str:
            return f"id:{value}"

    fallback = await _resolve_member_params(_UserOnly(), desired)
    assert fallback["svc@example.com"] == "id:svc@example.com"

    class _NoResolve:
        pass

    assert await _resolve_member_params(_NoResolve(), desired) == {}

    kept = Screen(alias="kept_screen", name="Kept", fields=["Summary"])
    kept._declared_module = "other.schema"
    empty = DesiredSnapshot()
    assert (
        _foreign_delete(CreateCustomField(alias="x", name="X", type_id="t", description="", options=()), empty) is False
    )
    assert _foreign_delete(DeleteScreen(alias=""), empty) is False
    assert _foreign_delete(DeleteScreen(alias="kept_screen"), empty) is True
    assert _foreign_delete(DeleteScreen(alias="gone_screen"), empty) is False

    registry.register_issuetype(Bug)
    registry.register_project(Platform)
    registry.register_custom_field(severity_field)

    def fake_diff(*, desired, snapshot, state, allow_delete=False, member_params=None):
        from stint.autogen.diff import DiffResult

        return DiffResult(changes=[DeleteScreen(alias="kept_screen"), DeleteScreen(alias="gone_screen")])

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr("stint.autogen.diff.diff", fake_diff)
    try:
        report = CheckReport(project="CHKCV")
        await _report_schema_drift(dialect, Platform, _snap(), _state(), report)
        assert not any("kept_screen" in e for e in report.errors)
        assert any("gone_screen" in e for e in report.errors)
    finally:
        monkeypatch.undo()
