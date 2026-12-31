"""Project-role reflection: scoped GETs, and one 404 does not fail the run."""

from __future__ import annotations

import warnings

import httpx
import pytest
import respx

from stint.dialects.jira.cloud.projects import _warn_skipped_404_role_reads
from stint.exceptions import NotFoundError, TransportError
from tests.test_cloud_coverage_reads import ROOT, _close, _dialect, _paginated
from tests.test_dialect import _cloud_engine
from tests.test_reflect_scope import _declare_managed, _stub_two_of_everything


def test_warn_skipped_404_role_reads_is_silent_when_empty():
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        _warn_skipped_404_role_reads("project role listing(s)", [])


def test_warn_skipped_404_role_reads_summarizes_overflow():
    skipped = ["1 (A)", "2 (B)", "3 (C)", "4 (D)"]
    with pytest.warns(UserWarning, match=r"4 project role listing\(s\).*\(\+1 more\)"):
        _warn_skipped_404_role_reads("project role listing(s)", skipped)


@pytest.mark.asyncio
@respx.mock
async def test_reflect_project_roles_skips_one_404_actor_read():
    dialect = _dialect()
    try:
        respx.get(f"{ROOT}/project/2/role").mock(
            return_value=httpx.Response(
                200,
                json={
                    "Developers": f"{ROOT}/project/2/role/10",
                    "Viewers": f"{ROOT}/project/2/role/11",
                },
            )
        )
        respx.get(f"{ROOT}/project/2/role/10").mock(return_value=httpx.Response(404, json={}))
        respx.get(f"{ROOT}/project/2/role/11").mock(
            return_value=httpx.Response(
                200,
                json={"actors": [{"type": "atlassian-user-role-actor", "actorUser": {"accountId": "acct-1"}}]},
            )
        )
        with pytest.warns(UserWarning, match="project role actor read"):
            roles = await dialect._reflect_project_roles("2")
        assert "Developers" not in roles
        assert roles["Viewers"][0].parameter == "acct-1"
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_reflect_project_roles_reraises_non_404_actor_errors():
    dialect = _dialect()
    try:
        respx.get(f"{ROOT}/project/2/role").mock(
            return_value=httpx.Response(200, json={"Developers": f"{ROOT}/project/2/role/10"})
        )
        respx.get(f"{ROOT}/project/2/role/10").mock(return_value=httpx.Response(500, json={"error": "boom"}))
        with pytest.raises(TransportError):
            await dialect._reflect_project_roles("2")
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_reflect_project_roles_listing_404_raises_from_direct_call():
    dialect = _dialect()
    try:
        respx.get(f"{ROOT}/project/9/role").mock(return_value=httpx.Response(404, json={}))
        with pytest.raises(NotFoundError):
            await dialect._reflect_project_roles("9")
    finally:
        await _close(dialect)


def _stub_project_reflect_bindings() -> None:
    empty = httpx.Response(200, json=_paginated([]))
    respx.get(f"{ROOT}/issuetypescheme/project").mock(return_value=empty)
    respx.get(f"{ROOT}/issuetypescreenscheme/project").mock(return_value=empty)
    respx.get(f"{ROOT}/fieldconfigurationscheme/project").mock(return_value=empty)
    respx.get(f"{ROOT}/issuesecurityschemes/project").mock(return_value=empty)
    respx.get(f"{ROOT}/workflowscheme/project").mock(return_value=empty)
    respx.get(f"{ROOT}/notificationscheme/project").mock(return_value=empty)


def _stub_two_projects() -> None:
    respx.get(f"{ROOT}/project/search").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {"id": "10000", "key": "PLAT", "name": "Platform", "style": "classic"},
                    {"id": "10001", "key": "GONE", "name": "Gone", "style": "classic"},
                ]
            ),
        )
    )
    respx.get(f"{ROOT}/project/10000/permissionscheme").mock(
        return_value=httpx.Response(200, json={"id": 20000, "name": "Perm"})
    )
    respx.get(f"{ROOT}/project/10001/permissionscheme").mock(
        return_value=httpx.Response(200, json={"id": 20000, "name": "Perm"})
    )


@pytest.mark.asyncio
@respx.mock
async def test_reflect_projects_keeps_roles_when_one_project_listing_404s():
    dialect = _dialect()
    try:
        _stub_project_reflect_bindings()
        _stub_two_projects()
        respx.get(f"{ROOT}/project/10000/role").mock(
            return_value=httpx.Response(200, json={"Administrators": f"{ROOT}/project/10000/role/10360"})
        )
        respx.get(f"{ROOT}/project/10000/role/10360").mock(return_value=httpx.Response(200, json={"actors": []}))
        respx.get(f"{ROOT}/project/10001/role").mock(return_value=httpx.Response(404, json={}))
        with pytest.warns(UserWarning, match="project role listing"):
            projects = await dialect._reflect_projects()
        assert "Administrators" in projects["PLAT"].roles
        assert projects["GONE"].roles == {}
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_reflect_projects_reraises_non_404_listing_errors():
    dialect = _dialect()
    try:
        _stub_project_reflect_bindings()
        respx.get(f"{ROOT}/project/search").mock(
            return_value=httpx.Response(
                200,
                json=_paginated([{"id": "10000", "key": "PLAT", "name": "Platform", "style": "classic"}]),
            )
        )
        respx.get(f"{ROOT}/project/10000/permissionscheme").mock(
            return_value=httpx.Response(200, json={"id": 20000, "name": "Perm"})
        )
        respx.get(f"{ROOT}/project/10000/role").mock(return_value=httpx.Response(500, json={"error": "boom"}))
        with pytest.raises(TransportError):
            await dialect._reflect_projects()
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_scoped_reflect_still_skips_unmanaged_project_role_gets():
    _declare_managed()
    routes = _stub_two_of_everything(respx.mock)
    async with _cloud_engine() as eng:
        snap = await eng.reflect()
    assert "Administrators" in snap.projects["PLAT"].roles
    assert snap.projects["OTHER"].roles == {}
    assert routes["managed_roles"].called
    assert not routes["unmanaged_roles"].called


@pytest.mark.asyncio
@respx.mock
async def test_full_reflect_still_reads_every_project_role():
    routes = _stub_two_of_everything(respx.mock)
    async with _cloud_engine() as eng:
        snap = await eng.reflect()
    assert "Administrators" in snap.projects["PLAT"].roles
    assert "Administrators" in snap.projects["OTHER"].roles
    assert routes["managed_roles"].called
    assert routes["unmanaged_roles"].called
