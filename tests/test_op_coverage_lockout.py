"""Offline op coverage: lockout-guard branches that the happy-path tests skip."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any
from unittest.mock import AsyncMock

import pytest

from stint import PATAuth, StateFile, create_engine, op
from stint.exceptions import StintError
from stint.migrations.context import MigrationContext, reset_context, set_context
from stint.migrations.exceptions import MigrationError
from stint.migrations.op import (
    _bound_projects,
    _guard_role_removal,
    _guard_security_member_removal,
    _resolve_restrict_parameters,
)
from stint.state.file import PermissionSchemeMapping, ProjectMapping, SecuritySchemeMapping
from stint.state.snapshot import (
    PermissionGrantSnapshot,
    PermissionSchemeSnapshot,
    SecurityLevelMemberSnapshot,
)

BASE = "https://jira.example.com"


def _engine():
    return create_engine(f"jira_cloud+{BASE}", auth=PATAuth("tok"))


async def _run(engine, state, body: Callable[[], Awaitable[Any]]) -> Any:
    ctx = MigrationContext(engine=engine, state=state, direction="upgrade")
    token = set_context(ctx)
    try:
        return await body()
    finally:
        reset_context(token)


def _grant(permission: str, holder_type: str, holder_parameter: str, gid: str = "g") -> PermissionGrantSnapshot:
    return PermissionGrantSnapshot(
        id=gid, permission=permission, holder_type=holder_type, holder_parameter=holder_parameter
    )


@pytest.mark.asyncio
async def test_role_removal_skips_guard_when_scheme_unbound_or_lockout_allowed():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.projects["p"] = ProjectMapping(
        id="100",
        key="P",
        role_actors={"Admins": [{"type": "group", "parameter": "devs"}]},
    )
    dialect = engine.dialect
    dialect.my_account_id = AsyncMock(return_value="acct")
    dialect.user_groups = AsyncMock(return_value=["devs"])
    dialect.project_role_memberships = AsyncMock(return_value={"Admins"})
    dialect.get_project_permission_scheme_id = AsyncMock(return_value=None)
    dialect.resolve_project_role_id = AsyncMock(return_value="10")
    dialect.remove_project_role_actor = AsyncMock()
    dialect._role_membership_cache = {}
    try:
        await _guard_role_removal(
            dialect,
            project_id="100",
            role_name="Admins",
            actor_type="group",
            actor_parameter="devs",
            required=["BROWSE_PROJECTS"],
        )
        await _run(
            engine,
            state,
            lambda: op.remove_project_role_actor(
                project_alias="p",
                role_name="Admins",
                actor_type="group",
                actor_parameter="devs",
                allow_lockout=True,
            ),
        )
    finally:
        await engine.close()
    dialect.remove_project_role_actor.assert_awaited()
    assert state.projects["p"].role_actors["Admins"] == []


@pytest.mark.asyncio
async def test_bound_projects_list_failure_and_state_fallback():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.projects["p"] = ProjectMapping(id="100", key="P")
    state.projects["tmp"] = ProjectMapping(id="200", key="T", style="team-managed")
    ctx = MigrationContext(engine=engine, state=state, direction="upgrade")
    dialect = engine.dialect

    async def boom(_scheme_id: str):
        raise StintError("listing failed")

    try:
        with pytest.raises(MigrationError, match="could not list projects"):
            await _bound_projects(ctx, boom, "scheme-1")

        async def listed(_scheme_id: str):
            return [("999", "OTHER")]

        dialect.get_project_permission_scheme_id = AsyncMock(return_value="scheme-1")
        dialect.projects_using_permission_scheme = listed  # type: ignore[assignment]
        found = await _bound_projects(ctx, dialect.projects_using_permission_scheme, "scheme-1")
        labels = {label for _pid, label, _alias in found}
        assert "p" in labels
        assert any("not in this schema" in label for label in labels)

        dialect.project_security_scheme_bindings = AsyncMock(return_value={"100": "sec-1"})

        async def listed_none(_scheme_id: str):
            return []

        found_sec = await _bound_projects(ctx, listed_none, "sec-1")
        assert any(alias == "p" for _pid, _label, alias in found_sec)

        dialect.get_project_permission_scheme_id = AsyncMock(return_value="other")
        missed = await _bound_projects(ctx, dialect.projects_using_permission_scheme, "scheme-1")
        assert all(alias != "p" for _pid, _label, alias in missed)
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_security_member_guard_no_bound_project_and_bound_project():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    mapping = SecuritySchemeMapping(id="sc-1", level_ids={"lv": "1"})
    ctx = MigrationContext(engine=engine, state=state, direction="upgrade")
    dialect = engine.dialect
    dialect.my_account_id = AsyncMock(return_value="acct")
    dialect.user_groups = AsyncMock(return_value=[])
    dialect.get_issue_security_level_members = AsyncMock(
        return_value=[SecurityLevelMemberSnapshot(type="user", id="m1", name="me", parameter="acct")]
    )

    async def none_bound(_scheme_id: str):
        return []

    dialect.projects_using_security_scheme = none_bound  # type: ignore[assignment]
    try:
        with pytest.raises(MigrationError, match="no project is bound"):
            await _guard_security_member_removal(ctx, mapping, level_id="1", member_type="user", member_value="acct")

        state.projects["p"] = ProjectMapping(id="100", key="P")

        async def listed(_scheme_id: str):
            return [("100", "P")]

        dialect.projects_using_security_scheme = listed  # type: ignore[assignment]
        dialect.project_role_memberships = AsyncMock(return_value=set())
        dialect.get_project_roles = AsyncMock(return_value={})
        dialect.get_project_lead_account_id = AsyncMock(return_value="someone")
        with pytest.raises(MigrationError, match="project"):
            await _guard_security_member_removal(ctx, mapping, level_id="1", member_type="user", member_value="acct")
        # surviving membership: removing a different member is allowed
        dialect.get_issue_security_level_members = AsyncMock(
            return_value=[
                SecurityLevelMemberSnapshot(type="user", id="m1", name="me", parameter="acct"),
                SecurityLevelMemberSnapshot(type="group", id="m2", name="g", parameter="other"),
            ]
        )
        await _guard_security_member_removal(ctx, mapping, level_id="1", member_type="group", member_value="other")
        # empty bound list and account does not currently see the level
        dialect.get_issue_security_level_members = AsyncMock(return_value=[])
        dialect.projects_using_security_scheme = none_bound  # type: ignore[assignment]
        dialect.project_security_scheme_bindings = AsyncMock(return_value={})
        await _guard_security_member_removal(ctx, mapping, level_id="1", member_type="user", member_value="acct")
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_permission_grant_guard_reuses_role_and_lead_cache():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.permission_schemes["perm"] = PermissionSchemeMapping(id="200")
    dialect = engine.dialect
    dialect.get_permission_scheme = AsyncMock(
        return_value=PermissionSchemeSnapshot(
            id="200",
            name="Perm",
            grants=(
                _grant("BROWSE_PROJECTS", "anyone", "", "g1"),
                _grant("BROWSE_PROJECTS", "user", "acct", "g1b"),
                _grant("ADMINISTER_PROJECTS", "anyone", "", "g2"),
            ),
        )
    )
    dialect.my_account_id = AsyncMock(return_value="acct")
    dialect.user_groups = AsyncMock(return_value=[])

    async def listed(_scheme_id: str):
        return [("100", "P"), ("100", "P"), ("101", "Q")]

    dialect.projects_using_permission_scheme = listed  # type: ignore[assignment]
    dialect.project_role_memberships = AsyncMock(return_value=set())
    dialect.get_project_roles = AsyncMock(return_value={"101": "role-named-like-project"})
    dialect.get_project_lead_account_id = AsyncMock(return_value="lead")
    dialect.remove_permission_grant = AsyncMock()
    try:
        # Removing a grant that is not the last anyone-grant still leaves access.
        await _run(
            engine,
            state,
            lambda: op.remove_permission_grant(
                scheme_alias="perm",
                permission="BROWSE_PROJECTS",
                holder_type="user",
                holder_parameter="acct",
                required_permissions=["BROWSE_PROJECTS", "ADMINISTER_PROJECTS"],
            ),
        )
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_restrict_parameter_resolution_errors_and_all_holder_kinds():
    engine = _engine()
    dialect = engine.dialect
    dialect.resolve_user = AsyncMock(return_value="acct-1")
    dialect.global_project_role_ids = AsyncMock(return_value={"Admins": "10"})
    dialect.resolve_group_ids = AsyncMock(return_value={"devs": "g1"})
    try:
        with pytest.raises(Exception, match="project role"):
            await _resolve_restrict_parameters(
                dialect,
                [{"holder_type": "projectRole", "holder_parameter": "Missing"}],
                op_name="create_workflow",
            )
        dialect.global_project_role_ids = AsyncMock(return_value={"Admins": "10"})
        with pytest.raises(Exception, match="group"):
            await _resolve_restrict_parameters(
                dialect,
                [{"holder_type": "group", "holder_parameter": "ghosts"}],
                op_name="create_workflow",
            )
        dialect.resolve_group_ids = AsyncMock(return_value={"devs": "g1"})
        params = await _resolve_restrict_parameters(
            dialect,
            [
                {"holder_type": "projectRole", "holder_parameter": "Admins"},
                {"holder_type": "group", "holder_parameter": "devs"},
                {"holder_type": "permission", "holder_parameter": "TRANSITION_ISSUES"},
                {"holder_type": "user", "holder_parameter": "me@example.com"},
            ],
            op_name="create_workflow",
        )
        empty = await _resolve_restrict_parameters(dialect, [], op_name="create_workflow")
        noneish = await _resolve_restrict_parameters(
            dialect,
            [{"holder_type": "other", "holder_parameter": "x"}],
            op_name="create_workflow",
        )
    finally:
        await engine.close()
    assert params is not None
    assert params["roleIds"] == "10"
    assert params["groupIds"] == "g1"
    assert params["permissionKeys"] == "TRANSITION_ISSUES"
    assert params["accountIds"] == "acct-1"
    assert empty is None
    assert noneish is None
