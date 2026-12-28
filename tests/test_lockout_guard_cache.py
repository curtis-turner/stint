"""Lockout guards reuse the project list and scheme bindings for a run."""

from __future__ import annotations

from unittest.mock import AsyncMock

import httpx
import pytest
import respx

from stint import PATAuth, StateFile, create_engine, op
from stint.migrations.context import MigrationContext, reset_context, set_context
from stint.migrations.op import _guard_role_removal
from stint.state.file import PermissionSchemeMapping
from stint.state.snapshot import PermissionGrantSnapshot, PermissionSchemeSnapshot
from tests.test_cloud_coverage_reads import ROOT, _close, _dialect, _paginated
from tests.test_permissions import _engine, _run_in_ctx, _state_with_project, _stub_guard_facts

BASE = "https://jira.example.com"


def _mock_engine():
    return create_engine(f"jira_cloud+{BASE}", auth=PATAuth("tok"))


@pytest.mark.asyncio
@respx.mock
async def test_scheme_usage_reuses_project_list_and_bindings():
    dialect = _dialect()
    search = respx.get(f"{ROOT}/project/search").mock(
        return_value=httpx.Response(200, json=_paginated([{"id": "3", "key": "CLS", "style": "classic"}]))
    )
    permission = respx.get(f"{ROOT}/project/3/permissionscheme").mock(
        return_value=httpx.Response(200, json={"id": 100})
    )
    security = respx.get(f"{ROOT}/issuesecurityschemes/project").mock(
        return_value=httpx.Response(200, json=_paginated([{"projectId": 3, "issueSecuritySchemeId": 200}]))
    )
    try:
        assert await dialect.projects_using_permission_scheme("100") == [("3", "CLS")]
        assert await dialect.projects_using_permission_scheme("100") == [("3", "CLS")]
        assert await dialect.projects_using_security_scheme("200") == [("3", "CLS")]
        assert await dialect.projects_using_security_scheme("200") == [("3", "CLS")]
        assert await dialect.get_project_permission_scheme_id("3") == "100"
        assert await dialect.project_security_scheme_bindings(["3"]) == {"3": "200"}
        assert await dialect.project_security_scheme_bindings([]) == {}
        assert await dialect._reflect_project_permission_scheme_bindings(["3"]) == {"3": "100"}
    finally:
        await _close(dialect)
    assert search.call_count == 1
    assert permission.call_count == 1
    assert security.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_scheme_binding_writes_drop_cached_bindings():
    dialect = _dialect()
    respx.get(f"{ROOT}/project/search").mock(
        return_value=httpx.Response(200, json=_paginated([{"id": "3", "key": "CLS"}]))
    )
    permission = respx.get(f"{ROOT}/project/3/permissionscheme").mock(
        return_value=httpx.Response(200, json={"id": 100})
    )
    security = respx.get(f"{ROOT}/issuesecurityschemes/project").mock(
        return_value=httpx.Response(200, json=_paginated([{"projectId": 3, "issueSecuritySchemeId": 200}]))
    )
    respx.put(f"{ROOT}/project/3/permissionscheme").mock(return_value=httpx.Response(204))
    respx.put(f"{ROOT}/issuesecurityschemes/project").mock(
        return_value=httpx.Response(200, json={"status": "COMPLETE"})
    )
    try:
        assert await dialect.projects_using_permission_scheme("100") == [("3", "CLS")]
        permission.mock(return_value=httpx.Response(200, json={"id": 101}))
        await dialect.assign_permission_scheme(project_id="3", scheme_id="101")
        assert await dialect.projects_using_permission_scheme("101") == [("3", "CLS")]
        assert permission.call_count == 2

        assert await dialect.projects_using_security_scheme("200") == [("3", "CLS")]
        security.mock(
            return_value=httpx.Response(200, json=_paginated([{"projectId": 3, "issueSecuritySchemeId": 201}]))
        )
        await dialect.associate_security_scheme_to_project(project_id="3", scheme_id="201")
        assert await dialect.projects_using_security_scheme("201") == [("3", "CLS")]
        security.mock(return_value=httpx.Response(200, json=_paginated([])))
        await dialect.disassociate_security_scheme_from_project("3")
        assert await dialect.projects_using_security_scheme("201") == []
        assert security.call_count == 3
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_project_create_and_delete_drop_cached_project_list():
    dialect = _dialect()
    search = respx.get(f"{ROOT}/project/search").mock(
        return_value=httpx.Response(200, json=_paginated([{"id": "3", "key": "CLS"}]))
    )
    respx.post(f"{ROOT}/project").mock(return_value=httpx.Response(201, json={"id": "4"}))
    respx.delete(f"{ROOT}/project/3").mock(return_value=httpx.Response(204))
    try:
        assert await dialect.list_company_managed_projects() == [("3", "CLS")]
        search.mock(
            return_value=httpx.Response(200, json=_paginated([{"id": "3", "key": "CLS"}, {"id": "4", "key": "NEW"}]))
        )
        await dialect.create_project(key="NEW", name="New", project_type_key="software", lead="acc")
        assert await dialect.list_company_managed_projects() == [("3", "CLS"), ("4", "NEW")]
        search.mock(return_value=httpx.Response(200, json=_paginated([{"id": "4", "key": "NEW"}])))
        await dialect.delete_project(project_id="3", project_key="CLS")
        assert await dialect.list_company_managed_projects() == [("4", "NEW")]
    finally:
        await _close(dialect)
    assert search.call_count == 3


@pytest.mark.asyncio
@respx.mock
async def test_security_bindings_fetch_only_uncached_projects():
    dialect = _dialect()
    listing = respx.get(f"{ROOT}/issuesecurityschemes/project").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {"projectId": 3, "issueSecuritySchemeId": 200},
                    {"projectId": 4},
                    {"projectId": 9, "issueSecuritySchemeId": 209},
                ]
            ),
        )
    )
    try:
        assert await dialect.project_security_scheme_bindings(["3", "4"]) == {"3": "200"}
        listing.mock(
            return_value=httpx.Response(200, json=_paginated([{"projectId": 5, "issueSecuritySchemeId": 201}]))
        )
        assert await dialect.project_security_scheme_bindings(["3", "4", "5"]) == {"3": "200", "5": "201"}
        assert listing.call_count == 2
        assert "projectId=5" in str(listing.calls[1].request.url)
        assert "projectId=3" not in str(listing.calls[1].request.url)
        assert await dialect.project_security_scheme_bindings(["9"]) == {"9": "209"}
        assert listing.call_count == 2
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_permission_bindings_cache_projects_with_no_scheme_id():
    dialect = _dialect()
    listing = respx.get(f"{ROOT}/project/3/permissionscheme").mock(
        return_value=httpx.Response(200, json={"name": "no-id"})
    )
    try:
        assert await dialect.get_project_permission_scheme_id("3") is None
        assert await dialect.get_project_permission_scheme_id("3") is None
        assert await dialect._reflect_project_permission_scheme_bindings(["3"]) == {}
    finally:
        await _close(dialect)
    assert listing.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_role_removal_of_another_user_skips_membership_reads():
    mock = respx.mock
    _stub_guard_facts(
        mock,
        role_actors={
            "Administrators": [],
            "Viewers": [],
        },
    )
    mock.delete(url__regex=r"/role/10361\?user=acct-other").mock(return_value=httpx.Response(204))
    engine = _engine()
    state = _state_with_project()
    async with engine:
        await _run_in_ctx(
            engine,
            state,
            lambda: op.remove_project_role_actor(
                project_alias="TRK",
                role_name="Viewers",
                actor_type="user",
                actor_parameter="acct-other",
            ),
        )
    actor_reads = [
        call
        for call in mock.calls
        if call.request.method == "GET" and str(call.request.url).rstrip("/").endswith(("/role/10360", "/role/10361"))
    ]
    assert actor_reads == []
    assert state.projects["TRK"].role_actors == {"Viewers": []}


@pytest.mark.asyncio
async def test_role_removal_guard_skips_memberships_when_actor_is_unrelated():
    engine = _mock_engine()
    dialect = engine.dialect
    dialect.my_account_id = AsyncMock(return_value="acct")
    dialect.user_groups = AsyncMock(return_value=["devs"])
    dialect.project_role_memberships = AsyncMock(return_value={"Admins"})
    dialect.get_project_permission_scheme_id = AsyncMock(return_value="200")
    try:
        await _guard_role_removal(
            dialect,
            project_id="100",
            role_name="Admins",
            actor_type="user",
            actor_parameter="someone-else",
            required=["BROWSE_PROJECTS"],
        )
    finally:
        await engine.close()
    dialect.project_role_memberships.assert_not_awaited()
    dialect.get_project_permission_scheme_id.assert_not_awaited()


@pytest.mark.asyncio
async def test_grant_guard_reads_each_bound_project_once():
    engine = _mock_engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.permission_schemes["perm"] = PermissionSchemeMapping(id="200")
    dialect = engine.dialect
    dialect.get_permission_scheme = AsyncMock(
        return_value=PermissionSchemeSnapshot(
            id="200",
            name="Perm",
            grants=(
                PermissionGrantSnapshot(
                    id="g1", permission="BROWSE_PROJECTS", holder_type="anyone", holder_parameter=""
                ),
                PermissionGrantSnapshot(
                    id="g1b", permission="BROWSE_PROJECTS", holder_type="user", holder_parameter="acct"
                ),
                PermissionGrantSnapshot(
                    id="g2", permission="ADMINISTER_PROJECTS", holder_type="anyone", holder_parameter=""
                ),
            ),
        )
    )
    dialect.my_account_id = AsyncMock(return_value="acct")
    dialect.user_groups = AsyncMock(return_value=[])

    async def listed(_scheme_id: str):
        return [("100", "P"), ("101", "Q")]

    dialect.projects_using_permission_scheme = listed  # type: ignore[assignment]
    dialect.project_role_memberships = AsyncMock(return_value=set())
    dialect.get_project_roles = AsyncMock(return_value={"Admins": "10"})
    dialect.get_project_lead_account_id = AsyncMock(return_value="lead")
    dialect.remove_permission_grant = AsyncMock()
    ctx = MigrationContext(engine=engine, state=state, direction="upgrade")
    token = set_context(ctx)
    try:
        await op.remove_permission_grant(
            scheme_alias="perm",
            permission="BROWSE_PROJECTS",
            holder_type="user",
            holder_parameter="acct",
            required_permissions=["BROWSE_PROJECTS", "ADMINISTER_PROJECTS"],
        )
    finally:
        reset_context(token)
        await engine.close()
    assert dialect.project_role_memberships.await_count == 2
    assert dialect.get_project_roles.await_count == 2
    assert dialect.get_project_lead_account_id.await_count == 2
