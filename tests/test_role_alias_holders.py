"""Holders bind a declared Role by alias so a rename follows the tracked id."""

from __future__ import annotations

from typing import Any, ClassVar
from unittest.mock import AsyncMock

import httpx
import pytest
import respx

from stint import (
    IssueType,
    NotificationScheme,
    PATAuth,
    PermissionScheme,
    Project,
    ProjectRole,
    Role,
    StateFile,
    User,
    create_engine,
    op,
    registry,
    validate,
)
from stint.autogen.desired import build_desired_snapshot
from stint.autogen.diff import AddPermissionGrant, AddProjectRoleActor, UpdateProjectRole, diff
from stint.check import (
    CheckReport,
    _check_notification_scheme,
    _check_permission_scheme,
    _check_security_scheme,
    _declared_restrict_parameters,
)
from stint.client.auth import APITokenAuth
from stint.client.http import JiraHTTPClient
from stint.dialects.jira.cloud import JiraCloudDialect
from stint.migrations.context import MigrationContext, reset_context, set_context
from stint.migrations.op._guards import _guard_account_exempt
from stint.migrations.op._helpers import live_apply_role_name
from stint.migrations.op.automation import _resolve_automation_refs
from stint.roles import (
    declared_holder_keys,
    declared_role_for,
    live_role_name,
    mapping_named,
    resolve_declared_role_id,
    role_ids_by_declared,
    tracked_role_id,
)
from stint.schema.security import SecurityLevel, SecurityLevelMember, SecurityScheme
from stint.schema.workflows import Status, Transition, Workflow
from stint.state.file import (
    NotificationSchemeMapping,
    PermissionSchemeMapping,
    ProjectMapping,
    SecuritySchemeMapping,
    SimpleMapping,
)
from stint.state.snapshot import (
    NotificationSchemeSnapshot,
    NotificationSnapshot,
    PermissionGrantSnapshot,
    PermissionSchemeSnapshot,
    ProjectSnapshot,
    RoleActorSnapshot,
    SecurityLevelMemberSnapshot,
    SecurityLevelSnapshot,
    SecuritySchemeSnapshot,
    ServerInfoSnapshot,
    Snapshot,
)
from tests.test_autogen import _empty_snapshot

BASE = "https://jira.example.com"
CLOUD_ROOT = f"{BASE}/rest/api/3"


def _engine():
    return create_engine(f"jira_cloud+{BASE}", auth=PATAuth("tok"))


async def _run(engine, state, body):
    ctx = MigrationContext(engine=engine, state=state, direction="upgrade")
    token = set_context(ctx)
    try:
        return await body()
    finally:
        reset_context(token)


def test_declared_role_resolution_prefers_alias_then_name_then_brownfield():
    declared = {"agents": type("R", (), {"alias": "agents", "name": "Support"})()}
    state_roles = {"agents": SimpleMapping(id="10099")}
    live = {"Support": "10099", "Administrators": "10002"}

    assert mapping_named({"Agents": "x"}, "agents") == "x"
    assert mapping_named({"Agents": "x"}, "") is None
    assert mapping_named({"Agents": "x"}, "missing") is None
    by_alias = declared_role_for("agents", declared)
    by_name = declared_role_for("Support", declared)
    assert by_alias is not None
    assert by_alias.name == "Support"
    assert by_name is not None
    assert by_name.alias == "agents"
    assert declared_role_for("Ghost", declared) is None
    assert declared_role_for("agents", None) is None
    assert tracked_role_id("agents", state_roles) == "10099"
    assert tracked_role_id("AGENTS", state_roles) == "10099"
    assert tracked_role_id("Support", state_roles) is None
    assert tracked_role_id("agents", None) is None
    assert tracked_role_id("agents", {"agents": SimpleMapping(id="")}) is None

    lookup = role_ids_by_declared(live, state_roles=state_roles, declared_roles=declared)
    assert lookup["agents"] == "10099"
    assert lookup["Support"] == "10099"
    unnamed = role_ids_by_declared(
        {"Support": "10099"},
        state_roles={"empty": SimpleMapping(id="10099")},
        declared_roles={
            "empty": type("R", (), {"alias": "empty", "name": ""})(),
            "ghost": type("R", (), {"alias": "ghost", "name": "Missing"})(),
        },
    )
    assert unnamed["empty"] == "10099"
    assert "ghost" not in unnamed
    stale_state = role_ids_by_declared({}, state_roles={"": SimpleMapping(id="1"), "blank": SimpleMapping(id="")})
    assert stale_state == {}
    assert (
        resolve_declared_role_id("agents", live_roles=live, state_roles=state_roles, declared_roles=declared) == "10099"
    )
    assert resolve_declared_role_id("Support", live_roles=live, declared_roles=declared) == "10099"
    assert resolve_declared_role_id("Administrators", live_roles=live) == "10002"
    assert resolve_declared_role_id("", live_roles=live) is None
    assert resolve_declared_role_id("Ghost", live_roles=live) is None
    assert live_role_name("agents", live_roles=live, state_roles=state_roles, declared_roles=declared) == "Support"
    assert live_role_name("Ghost", live_roles=live) == "Ghost"
    assert live_role_name("agents", declared_roles=declared) == "Support"
    assert (
        live_role_name(
            "agents",
            live_roles={"Other": "1", "Support": "10099"},
            state_roles=state_roles,
            declared_roles=declared,
        )
        == "Support"
    )
    unnamed_role = {"blank": type("R", (), {"alias": "blank", "name": ""})()}
    assert live_role_name("blank", declared_roles=unnamed_role) == "blank"
    assert (
        live_role_name(
            "agents",
            live_roles={"Other": "1"},
            state_roles=state_roles,
            declared_roles=declared,
        )
        == "Support"
    )
    keys = declared_holder_keys(["admins", ""], declared)
    assert "agents" in keys
    assert "support" in keys
    assert "admins" in keys
    sparse = declared_holder_keys([], {"": type("R", (), {"name": ""})(), "named": type("R", (), {"name": ""})()})
    assert "named" in sparse


def test_rename_follows_alias_holders():
    Role(alias="agents", name="Support")
    perm = PermissionScheme(
        alias="perm",
        name="Perm",
        grants={"BROWSE_PROJECTS": [ProjectRole("agents")]},
    )
    SecurityScheme(
        alias="sec",
        name="Sec",
        levels=[
            SecurityLevel(
                name="Internal",
                members=[SecurityLevelMember(type="projectRole", name="agents")],
            )
        ],
    )
    open_ = Status("Open", category="new")
    done = Status("Done", category="done")
    Workflow(
        alias="flow",
        name="Flow",
        statuses=[open_, done],
        initial=open_,
        transitions=[Transition("Close", from_=[open_], to=done, restrict_to=[ProjectRole("agents")])],
    )

    class Bug(IssueType):
        __alias__ = "bug_alias"
        __title__ = "Bug"

    class Tracker(Project):
        __key__ = "TRK"
        __issuetypes__: ClassVar[list] = [Bug]
        __permission_scheme__ = perm
        __roles__: ClassVar[dict[str, list[Any]] | None] = {"agents": [User("svc@example.com")]}

    desired = build_desired_snapshot()
    state = StateFile(env="dev", jira_url="x")
    state.project_roles["agents"] = SimpleMapping(id="10099")
    state.projects["TRK"] = ProjectMapping(id="p-1", key="TRK")
    state.permission_schemes["perm"] = PermissionSchemeMapping(id="ps-1")
    snapshot = _empty_snapshot()
    snapshot.project_roles = {"Support": "10099"}
    snapshot.projects["TRK"] = ProjectSnapshot(
        id="p-1",
        key="TRK",
        name="Tracker",
        lead="",
        project_type_key="software",
        permission_scheme_id="ps-1",
        roles={"Support": (RoleActorSnapshot(id="a1", type="user", parameter="acct-svc"),)},
    )
    snapshot.permission_schemes["ps-1"] = PermissionSchemeSnapshot(
        id="ps-1",
        name="Perm",
        grants=(
            PermissionGrantSnapshot(
                id="g1",
                permission="BROWSE_PROJECTS",
                holder_type="projectRole",
                holder_parameter="10099",
            ),
        ),
    )
    result = diff(desired=desired, snapshot=snapshot, state=state, member_params={"svc@example.com": "acct-svc"})
    assert not any(isinstance(c, AddPermissionGrant) for c in result.changes)
    assert not any(isinstance(c, AddProjectRoleActor) for c in result.changes)
    assert not any("agents" in w and "not found" in w for w in result.warnings)

    Role(alias="agents", name="Agents")
    desired_renamed = build_desired_snapshot()
    snapshot.project_roles = {"Support": "10099"}
    pending = diff(
        desired=desired_renamed,
        snapshot=snapshot,
        state=state,
        member_params={"svc@example.com": "acct-svc"},
    )
    updates = [c for c in pending.changes if isinstance(c, UpdateProjectRole)]
    assert [(c.alias, c.name) for c in updates] == [("agents", "Agents")]
    assert not any(isinstance(c, AddPermissionGrant) for c in pending.changes)
    assert not any(isinstance(c, AddProjectRoleActor) for c in pending.changes)
    registry.reset()


def test_brownfield_name_lookup_still_works():
    perm = PermissionScheme(
        alias="perm",
        name="Perm",
        grants={"BROWSE_PROJECTS": [ProjectRole("Administrators")]},
    )

    class Bug(IssueType):
        __alias__ = "bug_brown"
        __title__ = "Bug"

    class Tracker(Project):
        __key__ = "TRK"
        __issuetypes__: ClassVar[list] = [Bug]
        __permission_scheme__ = perm
        __roles__: ClassVar[dict[str, list[Any]] | None] = {"Administrators": [User("svc@example.com")]}

    desired = build_desired_snapshot()
    state = StateFile(env="dev", jira_url="x")
    state.projects["TRK"] = ProjectMapping(id="p-1", key="TRK")
    state.permission_schemes["perm"] = PermissionSchemeMapping(id="ps-1")
    snapshot = _empty_snapshot()
    snapshot.project_roles = {"Administrators": "10002"}
    snapshot.projects["TRK"] = ProjectSnapshot(
        id="p-1",
        key="TRK",
        name="Tracker",
        lead="",
        project_type_key="software",
        permission_scheme_id="ps-1",
        roles={"Administrators": (RoleActorSnapshot(id="a1", type="user", parameter="acct-svc"),)},
    )
    snapshot.permission_schemes["ps-1"] = PermissionSchemeSnapshot(
        id="ps-1",
        name="Perm",
        grants=(
            PermissionGrantSnapshot(
                id="g1",
                permission="BROWSE_PROJECTS",
                holder_type="projectRole",
                holder_parameter="10002",
            ),
        ),
    )
    result = diff(desired=desired, snapshot=snapshot, state=state, member_params={"svc@example.com": "acct-svc"})
    assert not any(isinstance(c, AddPermissionGrant) for c in result.changes)
    assert not any(isinstance(c, AddProjectRoleActor) for c in result.changes)
    registry.reset()


def test_validate_accepts_role_alias_holders():
    Role(alias="reviewers", name="Reviewers")
    perm = PermissionScheme(
        alias="perm_alias",
        name="Perm Alias",
        grants={"BROWSE_PROJECTS": [ProjectRole("reviewers")]},
    )

    class Task(IssueType):
        __alias__ = "task_alias"
        __title__ = "Task"

    class Tracker(Project):
        __key__ = "VALA"
        __lead__ = "x"
        __issuetypes__: ClassVar[list] = [Task]
        __roles__: ClassVar[dict[str, list[Any]] | None] = {"reviewers": [User("svc@example.com")]}
        __permission_scheme__ = perm

    problems = validate()
    assert not any("ProjectRole 'reviewers'" in p for p in problems)
    registry.reset()


def test_check_restrict_resolves_alias_through_state():
    Role(alias="agents", name="Support")
    state = StateFile(env="dev", jira_url="x")
    state.project_roles["agents"] = SimpleMapping(id="10099")
    params = _declared_restrict_parameters(
        [ProjectRole("agents")],
        {"Support": "10099"},
        {},
        {},
        state=state,
    )
    assert params == {"roleIds": "10099"}
    registry.reset()


@pytest.mark.asyncio
async def test_apply_resolves_tracked_alias_without_schema():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.project_roles["agents"] = SimpleMapping(id="10099")
    state.permission_schemes["perm"] = PermissionSchemeMapping(id="ps-1")
    engine.dialect.get_global_role_id = AsyncMock(side_effect=AssertionError("alias must not look up by name"))
    engine.dialect.get_permission_scheme = AsyncMock(
        return_value=PermissionSchemeSnapshot(id="ps-1", name="Perm", grants=())
    )
    engine.dialect.add_permission_grant = AsyncMock(return_value="g-new")
    try:
        await _run(
            engine,
            state,
            lambda: op.add_permission_grant(
                scheme_alias="perm",
                permission="BROWSE_PROJECTS",
                holder_type="projectRole",
                holder_parameter="agents",
            ),
        )
    finally:
        await engine.close()
    engine.dialect.add_permission_grant.assert_awaited()
    assert state.permission_schemes["perm"].grants[0]["parameter"] == "10099"


@pytest.mark.asyncio
async def test_apply_brownfield_name_still_looks_up_jira():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.permission_schemes["perm"] = PermissionSchemeMapping(id="ps-1")
    engine.dialect.get_global_role_id = AsyncMock(return_value="10002")
    engine.dialect.get_permission_scheme = AsyncMock(
        return_value=PermissionSchemeSnapshot(id="ps-1", name="Perm", grants=())
    )
    engine.dialect.add_permission_grant = AsyncMock(return_value="g-new")
    try:
        await _run(
            engine,
            state,
            lambda: op.add_permission_grant(
                scheme_alias="perm",
                permission="BROWSE_PROJECTS",
                holder_type="projectRole",
                holder_parameter="Administrators",
            ),
        )
    finally:
        await engine.close()
    engine.dialect.get_global_role_id.assert_awaited()
    assert state.permission_schemes["perm"].grants[0]["parameter"] == "10002"


@pytest.mark.asyncio
async def test_check_resolves_alias_holders_and_falls_back_to_dialect():
    Role(alias="agents", name="Support")
    perm = PermissionScheme(
        alias="perm",
        name="Perm",
        grants={"BROWSE_PROJECTS": [ProjectRole("agents")]},
    )
    notes = NotificationScheme(alias="notes", events={"IssueCreated": [ProjectRole("agents")]})
    sec = SecurityScheme(
        alias="sec",
        name="Sec",
        levels=[
            SecurityLevel(id="int", name="Internal", members=[SecurityLevelMember(type="projectRole", name="agents")])
        ],
    )

    class Bug(IssueType):
        __alias__ = "bug_check"
        __title__ = "Bug"

    class Tracker(Project):
        __key__ = "TRK"
        __issuetypes__: ClassVar[list] = [Bug]
        __permission_scheme__ = perm
        __notification_scheme__ = notes
        __security_scheme__ = sec

    class Dialect:
        async def resolve_permission_holder(self, holder_type: str, declared_value: str) -> str:
            return "fallback-perm"

        async def resolve_notification_recipient(self, notification_type: str, parameter: str) -> str:
            return "fallback-note"

        async def resolve_security_level_member(self, *, member_type: str, member_value: str) -> str:
            return "fallback-sec"

        async def list_permissions(self) -> None:
            return None

    state = StateFile(env="dev", jira_url=BASE)
    state.project_roles["agents"] = SimpleMapping(id="10099")
    state.permission_schemes["perm"] = PermissionSchemeMapping(id="ps-1")
    state.notification_schemes["notes"] = NotificationSchemeMapping(id="ns-1")
    state.security_schemes["sec"] = SecuritySchemeMapping(id="sc-1", level_ids={"int": "lv-1"})
    snap = Snapshot(server_info=ServerInfoSnapshot(deployment_type="Cloud", version="1", base_url=BASE))
    snap.project_roles = {"Support": "10099"}
    snap.projects["TRK"] = ProjectSnapshot(
        id="p-1",
        key="TRK",
        name="Tracker",
        permission_scheme_id="ps-1",
        notification_scheme_id="ns-1",
        issue_security_scheme_id="sc-1",
    )
    snap.permission_schemes["ps-1"] = PermissionSchemeSnapshot(
        id="ps-1",
        name="Perm",
        grants=(
            PermissionGrantSnapshot(
                id="g1", permission="BROWSE_PROJECTS", holder_type="projectRole", holder_parameter="10099"
            ),
        ),
    )
    snap.notification_schemes["ns-1"] = NotificationSchemeSnapshot(
        id="ns-1",
        name="Notes",
        notifications=(
            NotificationSnapshot(id="n1", event_id="1", notification_type="ProjectRole", parameter="10099"),
        ),
    )
    snap.security_schemes["sc-1"] = SecuritySchemeSnapshot(
        id="sc-1",
        name="Sec",
        levels=[
            SecurityLevelSnapshot(
                id="lv-1",
                name="Internal",
                members=(SecurityLevelMemberSnapshot(id="m1", type="projectRole", name="Support", parameter="10099"),),
            )
        ],
    )
    report = CheckReport(project="TRK")
    await _check_permission_scheme(Dialect(), Tracker, state, snap, report)
    await _check_notification_scheme(Dialect(), Tracker, state, snap, report)
    await _check_security_scheme(Dialect(), Tracker, state, snap, report)
    assert not any("not in the live" in error for error in report.errors)

    snap.project_roles = {}
    state.project_roles.clear()
    fallback = CheckReport(project="TRK")
    await _check_permission_scheme(Dialect(), Tracker, state, snap, fallback)
    await _check_notification_scheme(Dialect(), Tracker, state, snap, fallback)
    await _check_security_scheme(Dialect(), Tracker, state, snap, fallback)
    registry.reset()


@pytest.mark.asyncio
@respx.mock
async def test_dialect_resolves_named_project_role_holder():
    respx.get(f"{CLOUD_ROOT}/role").mock(
        return_value=httpx.Response(
            200,
            json={"values": [{"name": "Admins", "id": "7"}], "isLast": True, "startAt": 0, "maxResults": 50},
        )
    )
    dialect = JiraCloudDialect(JiraHTTPClient(BASE, auth=APITokenAuth(email="a@b.c", token="t"), backoff_base=0.0))
    try:
        assert await dialect.resolve_permission_holder("projectRole", "Admins") == "7"
    finally:
        await dialect.client.close()


@pytest.mark.asyncio
async def test_apply_live_name_and_security_member_follow_tracked_alias():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.project_roles["agents"] = SimpleMapping(id="10099")
    state.security_schemes["sec"] = SecuritySchemeMapping(id="sc-1", level_ids={"int": "lv-1"})
    engine.dialect.get_project_roles = AsyncMock(return_value={"Support": "10099"})
    engine.dialect.global_project_role_ids = AsyncMock(return_value={"Support": "10099"})
    engine.dialect.get_issue_security_level_members = AsyncMock(return_value=[])
    engine.dialect.add_issue_security_level_member = AsyncMock()
    try:
        named = await _run(
            engine,
            state,
            lambda: live_apply_role_name(
                MigrationContext(engine=engine, state=state, direction="upgrade"), "agents", project_id="p-1"
            ),
        )
        assert named == "Support"
        global_name = await _run(
            engine,
            state,
            lambda: live_apply_role_name(
                MigrationContext(engine=engine, state=state, direction="upgrade"),
                "agents",
            ),
        )
        assert global_name == "Support"
        engine.dialect.get_project_roles = AsyncMock(return_value={"Other": "1"})
        missing = await _run(
            engine,
            state,
            lambda: live_apply_role_name(
                MigrationContext(engine=engine, state=state, direction="upgrade"),
                "agents",
                project_id="p-1",
            ),
        )
        assert missing == "agents"
        await _run(
            engine,
            state,
            lambda: op.add_issue_security_level_member(
                scheme_alias="sec",
                level_alias="int",
                member_type="projectRole",
                member_value="agents",
            ),
        )
    finally:
        await engine.close()
    engine.dialect.add_issue_security_level_member.assert_awaited()
    assert state.security_schemes["sec"].member_values["int"] == ["10099"]


@pytest.mark.asyncio
async def test_guard_and_automation_refs_resolve_tracked_alias():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.projects["TRK"] = ProjectMapping(id="p-1", key="TRK")
    state.project_roles["agents"] = SimpleMapping(id="10099")
    dialect = engine.dialect
    dialect.user_groups = AsyncMock(return_value=frozenset())
    dialect.project_role_memberships = AsyncMock(return_value={"Support"})
    dialect.global_project_role_ids = AsyncMock(return_value={"Support": "10099"})
    try:
        exempt = await _guard_account_exempt(
            dialect,
            "acct",
            [("role", "agents")],
            scope_projects=["TRK"],
            state=state,
        )
        dialect.global_project_role_ids = None
        skipped = await _guard_account_exempt(
            dialect,
            "acct",
            [("role", "agents")],
            scope_projects=["TRK"],
            state=state,
        )
        resolved = await _resolve_automation_refs(
            dialect,
            state,
            [{"ref": "role", "kind": "role", "value": "agents"}],
            op_name="create_automation_rule",
        )
    finally:
        await engine.close()
    assert exempt is True
    assert skipped is False
    assert resolved["{{stint.role.role}}"] == "10099"
