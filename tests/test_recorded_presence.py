"""Item 25: recorded members, grants, and role actors are not proof of presence."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import respx

from stint import PATAuth, StateFile, create_engine, op, registry
from stint.autogen.desired import DesiredPermissionGrant, DesiredRoleActors, build_desired_snapshot
from stint.autogen.diff import AddPermissionGrant, AddProjectRoleActor, AddSecurityLevelMember, diff
from stint.migrations.context import MigrationContext, reset_context, set_context
from stint.state.file import PermissionSchemeMapping, ProjectMapping, SecuritySchemeMapping
from stint.state.snapshot import (
    PermissionGrantSnapshot,
    PermissionSchemeSnapshot,
    ProjectSnapshot,
    RoleActorSnapshot,
    SecurityLevelMemberSnapshot,
    SecurityLevelSnapshot,
    SecuritySchemeSnapshot,
)
from tests.test_autogen import _declare_security_schema, _empty_snapshot
from tests.test_permissions import _desired_scheme, _desired_with_roles, _snapshot_with_project, _state_with_project

BASE = "https://jira.example.com"
CLOUD_ROOT = f"{BASE}/rest/api/3"


def _engine():
    return create_engine(f"jira_cloud+{BASE}", auth=PATAuth("tok"))


async def _run(engine, state, body: Callable[[], Awaitable[Any]]) -> Any:
    ctx = MigrationContext(engine=engine, state=state, direction="upgrade")
    token = set_context(ctx)
    try:
        return await body()
    finally:
        reset_context(token)


def test_diff_readds_security_member_recorded_but_missing_live():
    alias = _declare_security_schema()
    desired = build_desired_snapshot()
    state = StateFile(env="dev", jira_url="x")
    state.projects["SEC"] = ProjectMapping(id="p-100", key="SEC")
    state.security_schemes[alias] = SecuritySchemeMapping(
        id="sc-1",
        default_level_id="lv-1",
        level_ids={"level-public": "lv-1", "level-internal": "lv-2"},
        member_values={"level-internal": ["jira-admins"]},
    )
    snapshot = _empty_snapshot()
    snapshot.projects["SEC"] = ProjectSnapshot(
        id="p-100",
        key="SEC",
        name="Sec",
        lead="",
        project_type_key="software",
        issue_security_scheme_id="sc-1",
    )
    snapshot.security_schemes["sc-1"] = SecuritySchemeSnapshot(
        id="sc-1",
        name="Bug Security Scheme",
        alias=alias,
        description="",
        default_security_level_id="lv-1",
        levels=[
            SecurityLevelSnapshot(id="lv-1", name="Public", description="Anyone can see these issues", is_default=True),
            SecurityLevelSnapshot(id="lv-2", name="Internal", members=()),
        ],
    )
    result = diff(desired=desired, snapshot=snapshot, state=state, allow_delete=False)
    adds = [c for c in result.changes if isinstance(c, AddSecurityLevelMember)]
    assert [(c.level_alias, c.member_type, c.member_value) for c in adds] == [
        ("level-internal", "group", "jira-admins")
    ]
    registry.reset()


def test_diff_readds_permission_grant_recorded_but_missing_live():
    desired = _desired_scheme(
        grants=(DesiredPermissionGrant("BROWSE_PROJECTS", "group", "admins"),),
    )
    state = _state_with_project()
    state.permission_schemes["perm"] = PermissionSchemeMapping(
        id="20000",
        grants=[{"permission": "BROWSE_PROJECTS", "type": "group", "parameter": "admins"}],
    )
    snapshot = _snapshot_with_project(
        permission_scheme_id="20000",
        permission_schemes={"20000": PermissionSchemeSnapshot(id="20000", name="Perm", grants=())},
    )
    result = diff(desired=desired, snapshot=snapshot, state=state, allow_delete=False)
    adds = [c for c in result.changes if isinstance(c, AddPermissionGrant)]
    assert [(c.permission, c.holder_type, c.holder_parameter) for c in adds] == [("BROWSE_PROJECTS", "group", "admins")]


def test_diff_readds_role_actor_recorded_but_missing_live():
    desired = _desired_with_roles(roles=(DesiredRoleActors("Administrators", (("user", "acct-svc"),)),))
    state = _state_with_project()
    state.projects["TRK"].role_actors = {"Administrators": [{"type": "user", "parameter": "acct-svc"}]}
    snapshot = _snapshot_with_project(roles={"Administrators": ()})
    result = diff(desired=desired, snapshot=snapshot, state=state, allow_delete=False)
    adds = [c for c in result.changes if isinstance(c, AddProjectRoleActor)]
    assert [(c.role_name, c.actor_type, c.actor_value) for c in adds] == [("Administrators", "user", "acct-svc")]


@pytest.mark.asyncio
@respx.mock
async def test_add_security_member_rereads_live_when_recorded_but_gone():
    put = respx.put(f"{CLOUD_ROOT}/issuesecurityschemes/sc-9/level/10022/member").mock(return_value=httpx.Response(204))
    respx.get(f"{CLOUD_ROOT}/issuesecurityschemes/level/member").mock(
        return_value=httpx.Response(200, json={"isLast": True, "values": []})
    )
    state = StateFile(env="dev", jira_url=BASE)
    state.security_schemes["bug_security"] = SecuritySchemeMapping(
        id="sc-9",
        level_ids={"level-internal": "10022"},
        member_values={"level-internal": ["jira-admins"]},
    )
    engine = _engine()
    try:
        await _run(
            engine,
            state,
            lambda: op.add_issue_security_level_member(
                scheme_alias="bug_security",
                level_alias="level-internal",
                member_type="group",
                member_value="jira-admins",
            ),
        )
    finally:
        await engine.close()
    assert put.called
    assert state.security_schemes["bug_security"].member_values["level-internal"] == ["jira-admins"]


@pytest.mark.asyncio
@respx.mock
async def test_add_security_member_skips_wire_when_recorded_and_live():
    put = respx.put(f"{CLOUD_ROOT}/issuesecurityschemes/sc-9/level/10022/member").mock(return_value=httpx.Response(204))
    respx.get(f"{CLOUD_ROOT}/issuesecurityschemes/level/member").mock(
        return_value=httpx.Response(
            200,
            json={
                "isLast": True,
                "values": [{"id": "m-1", "holder": {"type": "group", "parameter": "jira-admins"}}],
            },
        )
    )
    state = StateFile(env="dev", jira_url=BASE)
    state.security_schemes["bug_security"] = SecuritySchemeMapping(
        id="sc-9",
        level_ids={"level-internal": "10022"},
        member_values={"level-internal": ["jira-admins"]},
    )
    engine = _engine()
    try:
        returned = await _run(
            engine,
            state,
            lambda: op.add_issue_security_level_member(
                scheme_alias="bug_security",
                level_alias="level-internal",
                member_type="group",
                member_value="jira-admins",
            ),
        )
    finally:
        await engine.close()
    assert returned == "jira-admins"
    assert not put.called


@pytest.mark.asyncio
async def test_add_permission_grant_rereads_live_when_recorded_but_gone():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.permission_schemes["perm"] = PermissionSchemeMapping(
        id="ps",
        grants=[{"permission": "BROWSE_PROJECTS", "type": "group", "parameter": "admins"}],
    )
    engine.dialect.resolve_permission_holder = AsyncMock(return_value="admins")
    engine.dialect.get_permission_scheme = AsyncMock(
        return_value=PermissionSchemeSnapshot(id="ps", name="Perm", grants=())
    )
    engine.dialect.add_permission_grant = AsyncMock(return_value="g-new")
    try:
        await _run(
            engine,
            state,
            lambda: op.add_permission_grant(
                scheme_alias="perm",
                permission="BROWSE_PROJECTS",
                holder_type="group",
                holder_parameter="admins",
            ),
        )
    finally:
        await engine.close()
    engine.dialect.add_permission_grant.assert_awaited()
    assert state.permission_schemes["perm"].grants == [
        {"permission": "BROWSE_PROJECTS", "type": "group", "parameter": "admins"}
    ]


@pytest.mark.asyncio
async def test_add_permission_grant_skips_wire_when_recorded_and_live():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.permission_schemes["perm"] = PermissionSchemeMapping(
        id="ps",
        grants=[{"permission": "BROWSE_PROJECTS", "type": "group", "parameter": "admins"}],
    )
    engine.dialect.resolve_permission_holder = AsyncMock(return_value="admins")
    engine.dialect.get_permission_scheme = AsyncMock(
        return_value=PermissionSchemeSnapshot(
            id="ps",
            name="Perm",
            grants=(
                PermissionGrantSnapshot(
                    id="g1", permission="BROWSE_PROJECTS", holder_type="group", holder_parameter="admins"
                ),
            ),
        )
    )
    engine.dialect.add_permission_grant = AsyncMock(return_value="g-new")
    try:
        await _run(
            engine,
            state,
            lambda: op.add_permission_grant(
                scheme_alias="perm",
                permission="BROWSE_PROJECTS",
                holder_type="group",
                holder_parameter="admins",
            ),
        )
    finally:
        await engine.close()
    engine.dialect.add_permission_grant.assert_not_awaited()


@pytest.mark.asyncio
async def test_add_role_actor_rereads_live_when_recorded_but_gone():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.projects["p"] = ProjectMapping(
        id="100",
        key="P",
        role_actors={"R": [{"type": "group", "parameter": "devs"}]},
    )
    engine.dialect.resolve_project_role_id = AsyncMock(return_value="10")
    engine.dialect.get_project_role_actors = AsyncMock(return_value=())
    engine.dialect.add_project_role_actors = AsyncMock()
    try:
        await _run(
            engine,
            state,
            lambda: op.add_project_role_actor(project_alias="p", role_name="R", actor_type="group", actor_value="devs"),
        )
    finally:
        await engine.close()
    engine.dialect.add_project_role_actors.assert_awaited()
    assert state.projects["p"].role_actors["R"] == [{"type": "group", "parameter": "devs"}]


@pytest.mark.asyncio
async def test_add_role_actor_skips_wire_when_recorded_and_live():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.projects["p"] = ProjectMapping(
        id="100",
        key="P",
        role_actors={"R": [{"type": "group", "parameter": "devs"}]},
    )
    engine.dialect.resolve_project_role_id = AsyncMock(return_value="10")
    engine.dialect.get_project_role_actors = AsyncMock(
        return_value=(RoleActorSnapshot(id="a1", type="group", parameter="devs"),)
    )
    engine.dialect.add_project_role_actors = AsyncMock()
    try:
        await _run(
            engine,
            state,
            lambda: op.add_project_role_actor(project_alias="p", role_name="R", actor_type="group", actor_value="devs"),
        )
    finally:
        await engine.close()
    engine.dialect.add_project_role_actors.assert_not_awaited()


@pytest.mark.asyncio
async def test_add_security_member_ignores_live_holder_of_another_type():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.security_schemes["bug_security"] = SecuritySchemeMapping(
        id="sc-9",
        level_ids={"level-internal": "10022"},
        member_values={"level-internal": ["jira-admins"]},
    )
    engine.dialect.resolve_security_level_member = AsyncMock(return_value="jira-admins")
    engine.dialect.get_issue_security_level_members = AsyncMock(
        return_value=[SecurityLevelMemberSnapshot(type="user", id="m-u", name="", parameter="jira-admins")]
    )
    engine.dialect.add_issue_security_level_member = AsyncMock()
    try:
        await _run(
            engine,
            state,
            lambda: op.add_issue_security_level_member(
                scheme_alias="bug_security",
                level_alias="level-internal",
                member_type="group",
                member_value="jira-admins",
            ),
        )
    finally:
        await engine.close()
    engine.dialect.add_issue_security_level_member.assert_awaited()


@pytest.mark.asyncio
async def test_add_security_member_treats_parameterless_live_holder_as_present():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.security_schemes["sec"] = SecuritySchemeMapping(
        id="sc",
        level_ids={"lv": "1"},
        member_values={"lv": ["reporter"]},
    )
    engine.dialect.resolve_security_level_member = AsyncMock(return_value="")
    engine.dialect.get_issue_security_level_members = AsyncMock(
        return_value=[SecurityLevelMemberSnapshot(type="reporter", id="m-r", name="", parameter="live-reporter")]
    )
    engine.dialect.add_issue_security_level_member = AsyncMock()
    try:
        returned = await _run(
            engine,
            state,
            lambda: op.add_issue_security_level_member(
                scheme_alias="sec",
                level_alias="lv",
                member_type="reporter",
                member_value="declared",
            ),
        )
    finally:
        await engine.close()
    assert returned == ""
    engine.dialect.add_issue_security_level_member.assert_not_awaited()


@pytest.mark.asyncio
async def test_add_security_member_rereads_when_live_parameter_differs():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.security_schemes["bug_security"] = SecuritySchemeMapping(
        id="sc-9",
        level_ids={"level-internal": "10022"},
        member_values={"level-internal": ["jira-admins"]},
    )
    engine.dialect.resolve_security_level_member = AsyncMock(return_value="jira-admins")
    engine.dialect.get_issue_security_level_members = AsyncMock(
        return_value=[SecurityLevelMemberSnapshot(type="group", id="m-g", name="", parameter="other-group")]
    )
    engine.dialect.add_issue_security_level_member = AsyncMock()
    try:
        await _run(
            engine,
            state,
            lambda: op.add_issue_security_level_member(
                scheme_alias="bug_security",
                level_alias="level-internal",
                member_type="group",
                member_value="jira-admins",
            ),
        )
    finally:
        await engine.close()
    engine.dialect.add_issue_security_level_member.assert_awaited()
