"""Item 27: role names match without regard to case through one casefolded index."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from stint import PATAuth, StateFile, create_engine
from stint.check import _declared_restrict_parameters
from stint.migrations import op as op_mod
from stint.migrations.op import _resolve_restrict_parameters
from stint.roles import casefold_role_index, held_role_ids, role_named
from stint.schema.workflows import ProjectRole
from stint.state.file import ProjectMapping

BASE = "https://jira.example.com"


def _engine():
    return create_engine(f"jira_cloud+{BASE}", auth=PATAuth("tok"))


def test_casefold_role_index_and_lookup():
    roles = {"Administrators": "10002"}
    assert casefold_role_index(roles) == {"administrators": "10002"}
    assert role_named(roles, "Administrators") == "10002"
    assert role_named(roles, "administrators") == "10002"
    assert role_named(roles, "Viewers") is None
    assert held_role_ids({"administrators"}, {"Administrators": "10360"}) == {"10360"}
    assert held_role_ids({"Viewers"}, {"Administrators": "10360"}) == set()


def test_check_restrict_resolves_role_name_case_insensitively():
    params = _declared_restrict_parameters(
        [ProjectRole("administrators")],
        {"Administrators": "10360"},
        {},
        {},
    )
    assert params == {"roleIds": "10360"}


@pytest.mark.asyncio
async def test_apply_restrict_resolves_role_name_case_insensitively():
    engine = _engine()
    dialect = engine.dialect
    dialect.global_project_role_ids = AsyncMock(return_value={"Administrators": "10360"})
    try:
        params = await _resolve_restrict_parameters(
            dialect,
            [{"holder_type": "projectRole", "holder_parameter": "administrators"}],
            op_name="create_workflow",
        )
    finally:
        await engine.close()
    assert params == {"roleIds": "10360"}


@pytest.mark.asyncio
async def test_automation_role_ref_resolves_case_insensitively():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    dialect = engine.dialect
    dialect.global_project_role_ids = AsyncMock(return_value={"Administrators": "10360"})
    try:
        resolved = await op_mod._resolve_automation_refs(
            dialect,
            state,
            [{"ref": "role", "kind": "role", "value": "administrators"}],
            op_name="create_automation_rule",
        )
    finally:
        await engine.close()
    assert resolved == {"{{stint.role.role}}": "10360"}


@pytest.mark.asyncio
async def test_guard_role_writer_matches_membership_case_insensitively():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.projects["P"] = ProjectMapping(id="100", key="P")
    dialect = engine.dialect
    dialect.user_groups = AsyncMock(return_value=frozenset())
    dialect.project_role_memberships = AsyncMock(return_value={"Administrators"})
    try:
        exempt = await op_mod._guard_account_exempt(
            dialect,
            "acct",
            [("role", "administrators")],
            scope_projects=["P"],
            state=state,
        )
    finally:
        await engine.close()
    assert exempt is True
