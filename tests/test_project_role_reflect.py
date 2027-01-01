"""Project-role reflection: scoped GETs, and one 404 does not fail the run."""

from __future__ import annotations

import warnings
from typing import ClassVar

import httpx
import pytest
import respx

from stint.check import CheckReport, _check_workflows
from stint.dialects.jira.cloud.projects import _warn_skipped_404_role_reads
from stint.exceptions import NotFoundError, TransportError
from stint.schema.issuetype import IssueType
from stint.schema.project import Project
from stint.schema.workflows import Status, Transition, Workflow, WorkflowScheme
from stint.state.file import ProjectMapping, StateFile, WorkflowMapping, WorkflowSchemeMapping
from stint.state.snapshot import (
    ProjectSnapshot,
    ServerInfoSnapshot,
    Snapshot,
    TransitionSnapshot,
    WorkflowSchemeSnapshot,
    WorkflowSnapshot,
    WorkflowStatusSnapshot,
)
from tests.test_cloud_coverage_reads import ROOT, _close, _dialect, _paginated
from tests.test_dialect import BASE, CLOUD_ROOT, _cloud_engine
from tests.test_reflect_scope import _declare_managed, _state_with_ids, _stub_two_of_everything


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


def _stub_account(root: str = ROOT) -> None:
    respx.get(f"{root}/myself").mock(return_value=httpx.Response(200, json={"accountId": "acct-svc"}))
    respx.get(f"{root}/user").mock(
        return_value=httpx.Response(200, json={"accountId": "acct-svc", "groups": {"size": 0, "items": []}})
    )


@pytest.mark.asyncio
@respx.mock
async def test_project_role_memberships_skip_one_404_actor_read():
    dialect = _dialect()
    try:
        _stub_account()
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
                json={"actors": [{"type": "atlassian-user-role-actor", "actorUser": {"accountId": "acct-svc"}}]},
            )
        )
        with pytest.warns(UserWarning, match="project role actor read"):
            held = await dialect.project_role_memberships("2", "acct-svc")
        assert held == {"Viewers"}
        assert await dialect.project_role_memberships("2", "acct-svc") == {"Viewers"}
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_project_role_memberships_skip_listing_404():
    dialect = _dialect()
    try:
        _stub_account()
        respx.get(f"{ROOT}/project/9/role").mock(return_value=httpx.Response(404, json={}))
        with pytest.warns(UserWarning, match="project role listing"):
            held = await dialect.project_role_memberships("9", "acct-svc")
        assert held == set()
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_project_role_memberships_reraise_non_404_listing_errors():
    dialect = _dialect()
    try:
        _stub_account()
        respx.get(f"{ROOT}/project/2/role").mock(return_value=httpx.Response(500, json={"error": "boom"}))
        with pytest.raises(TransportError):
            await dialect.project_role_memberships("2", "acct-svc")
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_project_role_memberships_reraise_non_404_actor_errors():
    dialect = _dialect()
    try:
        _stub_account()
        respx.get(f"{ROOT}/project/2/role").mock(
            return_value=httpx.Response(200, json={"Developers": f"{ROOT}/project/2/role/10"})
        )
        respx.get(f"{ROOT}/project/2/role/10").mock(return_value=httpx.Response(500, json={"error": "boom"}))
        with pytest.raises(TransportError):
            await dialect.project_role_memberships("2", "acct-svc")
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_unscoped_engine_reflect_skips_role_actor_that_404s():
    _stub_two_of_everything(respx.mock)
    respx.get(f"{CLOUD_ROOT}/project/10001/role/10360").mock(return_value=httpx.Response(404, json={}))
    async with _cloud_engine() as eng:
        with pytest.warns(UserWarning, match="project role actor read"):
            snap = await eng.reflect()
    assert "Administrators" in snap.projects["PLAT"].roles
    assert snap.projects["OTHER"].roles == {}


@pytest.mark.asyncio
@respx.mock
async def test_scoped_engine_reflect_skips_role_actor_that_404s():
    _declare_managed()
    state = _state_with_ids()
    routes = _stub_two_of_everything(respx.mock)
    respx.get(f"{CLOUD_ROOT}/project/10000/role/10360").mock(return_value=httpx.Response(404, json={}))
    async with _cloud_engine() as eng:
        with pytest.warns(UserWarning, match="project role actor read"):
            snap = await eng.reflect(state=state)
    assert snap.projects["PLAT"].roles == {}
    assert snap.projects["OTHER"].roles == {}
    assert not routes["unmanaged_roles"].called


@pytest.mark.asyncio
@respx.mock
async def test_unscoped_engine_reflect_skips_project_role_listing_that_404s():
    _stub_two_of_everything(respx.mock)
    respx.get(f"{CLOUD_ROOT}/project/10001/role").mock(return_value=httpx.Response(404, json={}))
    async with _cloud_engine() as eng:
        with pytest.warns(UserWarning, match="project role listing"):
            snap = await eng.reflect()
    assert "Administrators" in snap.projects["PLAT"].roles
    assert snap.projects["OTHER"].roles == {}


def _workflow_check_objects() -> tuple[type[Project], StateFile, Snapshot]:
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

    class Bug(IssueType):
        __alias__ = "bug"
        summary: str

    class Plat(Project):
        __key__ = "PLAT"
        __issuetypes__: ClassVar[list] = [Bug]
        __workflow_scheme__ = scheme

    state = StateFile(env="dev", jira_url=BASE)
    state.projects["plat"] = ProjectMapping(id="10000", key="PLAT")
    state.workflow_schemes["plat_ws"] = WorkflowSchemeMapping(id="ws-1", default_workflow="plat_wf")
    state.workflows["plat_wf"] = WorkflowMapping(id="wf-1", name="Plat WF")
    snap = Snapshot(
        server_info=ServerInfoSnapshot(deployment_type="Cloud", version="1001.0.0", base_url=BASE),
        projects={
            "PLAT": ProjectSnapshot(id="10000", key="PLAT", name="Platform", workflow_scheme_id="ws-1"),
        },
        workflows={
            "Plat WF": WorkflowSnapshot(
                id="wf-1",
                name="Plat WF",
                statuses=(
                    WorkflowStatusSnapshot(id="1", name="Open", category="new"),
                    WorkflowStatusSnapshot(id="2", name="Done", category="done"),
                ),
                transitions=(
                    TransitionSnapshot(id="t0", name="Create", to_status="Open", is_initial=True),
                    TransitionSnapshot(id="t1", name="Close", from_statuses=("Open",), to_status="Done"),
                ),
            )
        },
        workflow_schemes={"ws-1": WorkflowSchemeSnapshot(id="ws-1", name="Plat WS", default_workflow="Plat WF")},
        project_roles={"Administrators": "10360"},
    )
    return Plat, state, snap


def _stub_check_role_reads(*, root: str = ROOT, actor_status: int = 404, listing_status: int = 200) -> None:
    _stub_account(root)
    respx.get(f"{root}/role").mock(return_value=httpx.Response(200, json={"values": [], "isLast": True}))
    listing = (
        httpx.Response(listing_status, json={})
        if listing_status != 200
        else httpx.Response(200, json={"Administrators": f"{root}/project/10000/role/10360"})
    )
    respx.get(f"{root}/project/10000/role").mock(return_value=listing)
    if listing_status == 200:
        respx.get(f"{root}/project/10000/role/10360").mock(
            return_value=httpx.Response(actor_status, json={"actors": []})
        )


@pytest.mark.asyncio
@respx.mock
async def test_check_workflows_skips_role_actor_that_404s():
    plat, state, snap = _workflow_check_objects()
    _stub_check_role_reads()
    dialect = _dialect()
    try:
        report = CheckReport(project="PLAT")
        with pytest.warns(UserWarning, match="project role actor read"):
            await _check_workflows(dialect, plat, state, snap, report)
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_check_workflows_skips_project_role_listing_that_404s():
    plat, state, snap = _workflow_check_objects()
    _stub_check_role_reads(listing_status=404)
    dialect = _dialect()
    try:
        report = CheckReport(project="PLAT")
        with pytest.warns(UserWarning, match="project role listing"):
            await _check_workflows(dialect, plat, state, snap, report)
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_engine_check_skips_role_actor_that_404s():
    plat, state, snap = _workflow_check_objects()
    _stub_check_role_reads(root=CLOUD_ROOT)
    respx.get(f"{CLOUD_ROOT}/issue/createmeta").mock(
        return_value=httpx.Response(
            200,
            json={"projects": [{"key": "PLAT", "issuetypes": [{"id": "10010", "fields": {"summary": {}}}]}]},
        )
    )
    async with _cloud_engine() as eng:
        with pytest.warns(UserWarning, match="project role actor read"):
            report = await eng.check(plat, state, snapshot=snap)
    assert report.project == "PLAT"


@pytest.mark.asyncio
@respx.mock
async def test_engine_check_reflect_then_skips_role_actor_that_404s():
    plat, state, _snap = _workflow_check_objects()
    _stub_two_of_everything(respx.mock)
    respx.get(f"{CLOUD_ROOT}/project/10000/role/10360").mock(return_value=httpx.Response(404, json={}))
    _stub_account(CLOUD_ROOT)
    respx.get(f"{CLOUD_ROOT}/issue/createmeta").mock(
        return_value=httpx.Response(
            200,
            json={"projects": [{"key": "PLAT", "issuetypes": [{"id": "10010", "fields": {"summary": {}}}]}]},
        )
    )
    async with _cloud_engine() as eng:
        with pytest.warns(UserWarning, match="project role actor read"):
            report = await eng.check(plat, state)
    assert report.project == "PLAT"


@pytest.mark.asyncio
@respx.mock
async def test_direct_project_role_actor_read_still_raises_404():
    dialect = _dialect()
    try:
        respx.get(f"{ROOT}/project/2/role/10").mock(return_value=httpx.Response(404, json={}))
        with pytest.raises(NotFoundError):
            await dialect.get_project_role_actors("2", "10")
    finally:
        await _close(dialect)
