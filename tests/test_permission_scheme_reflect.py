"""Permission-scheme binding reflection: one vanished project does not fail the run."""

from __future__ import annotations

import warnings

import httpx
import pytest
import respx

from stint.cli.main import main
from stint.dialects.jira.cloud.permissions import _warn_skipped_404_permission_scheme_walks
from stint.exceptions import NotFoundError, TransportError
from stint.registry import registry
from tests.test_cli import BASE as CLI_BASE
from tests.test_cli import CLOUD_ROOT as CLI_ROOT
from tests.test_cloud_coverage_reads import ROOT, _close, _dialect, _paginated
from tests.test_dialect import CLOUD_ROOT, _cloud_engine, _stub_empty_admin
from tests.test_project_role_reflect import _stub_account
from tests.test_reflect_scope import _declare_managed, _state_with_ids, _stub_two_of_everything


def test_warn_skipped_404_permission_scheme_walks_is_silent_when_empty():
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        _warn_skipped_404_permission_scheme_walks("project permission-scheme binding(s)", [])


def test_warn_skipped_404_permission_scheme_walks_summarizes_overflow():
    skipped = ["1", "2", "3", "4"]
    with pytest.warns(UserWarning, match=r"4 project permission-scheme binding\(s\).*\(\+1 more\)"):
        _warn_skipped_404_permission_scheme_walks("project permission-scheme binding(s)", skipped)


def _stub_surviving_binding(project_id: str = "1", *, scheme_id: int = 9, root: str = ROOT) -> None:
    respx.get(f"{root}/project/{project_id}/permissionscheme").mock(
        return_value=httpx.Response(200, json={"id": scheme_id, "name": "Perm"})
    )


@pytest.mark.asyncio
@respx.mock
async def test_permission_scheme_binding_walk_skips_project_that_404s():
    _stub_surviving_binding("1")
    respx.get(f"{ROOT}/project/2/permissionscheme").mock(
        return_value=httpx.Response(404, json={"errorMessages": ["No project could be found with id '2'."]})
    )
    dialect = _dialect()
    try:
        with pytest.warns(UserWarning, match=r"project permission-scheme binding"):
            bindings = await dialect._reflect_project_permission_scheme_bindings(["1", "2"])
        assert bindings == {"1": "9"}
        with pytest.raises(NotFoundError):
            await dialect.get_project_permission_scheme_id("2")
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_permission_scheme_binding_walk_reraises_non_404_errors():
    _stub_surviving_binding("1")
    respx.get(f"{ROOT}/project/2/permissionscheme").mock(return_value=httpx.Response(500, json={"error": "boom"}))
    dialect = _dialect()
    try:
        with pytest.raises(TransportError):
            await dialect._reflect_project_permission_scheme_bindings(["1", "2"])
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_direct_project_permission_scheme_read_still_raises_404():
    respx.get(f"{ROOT}/project/2/permissionscheme").mock(return_value=httpx.Response(404, json={}))
    dialect = _dialect()
    try:
        with pytest.raises(NotFoundError):
            await dialect.get_project_permission_scheme_id("2")
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_direct_permission_scheme_read_still_raises_404():
    respx.get(url__regex=rf"^{ROOT}/permissionscheme/9($|\?)").mock(return_value=httpx.Response(404, json={}))
    dialect = _dialect()
    try:
        with pytest.raises(NotFoundError):
            await dialect.get_permission_scheme("9")
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_projects_using_permission_scheme_skips_project_that_404s():
    respx.get(f"{ROOT}/project/search").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {"id": "1", "key": "KEEP", "style": "classic"},
                    {"id": "2", "key": "GONE", "style": "classic"},
                ]
            ),
        )
    )
    _stub_surviving_binding("1", scheme_id=100)
    respx.get(f"{ROOT}/project/2/permissionscheme").mock(return_value=httpx.Response(404, json={}))
    dialect = _dialect()
    try:
        with pytest.warns(UserWarning, match=r"project permission-scheme binding"):
            used = await dialect.projects_using_permission_scheme("100")
        assert used == [("1", "KEEP")]
    finally:
        await _close(dialect)


def _stub_two_permission_bindings(*, vanished_id: str, root: str = CLOUD_ROOT) -> None:
    surviving_id = "10001" if vanished_id == "10000" else "10000"
    _stub_surviving_binding(surviving_id, scheme_id=20000, root=root)
    respx.get(f"{root}/project/{vanished_id}/permissionscheme").mock(
        return_value=httpx.Response(
            404, json={"errorMessages": [f"No project could be found with id '{vanished_id}'."]}
        )
    )


@pytest.mark.asyncio
@respx.mock
async def test_unscoped_engine_reflect_skips_permission_scheme_binding_that_404s():
    _stub_two_of_everything(respx.mock)
    _stub_two_permission_bindings(vanished_id="10001")
    async with _cloud_engine() as eng:
        with pytest.warns(UserWarning, match=r"project permission-scheme binding"):
            snap = await eng.reflect()
    assert snap.projects["PLAT"].permission_scheme_id == "20000"
    assert snap.projects["OTHER"].permission_scheme_id is None


@pytest.mark.asyncio
@respx.mock
async def test_scoped_engine_reflect_skips_permission_scheme_binding_that_404s():
    _declare_managed()
    state = _state_with_ids()
    _stub_two_of_everything(respx.mock)
    _stub_two_permission_bindings(vanished_id="10000")
    async with _cloud_engine() as eng:
        with pytest.warns(UserWarning, match=r"project permission-scheme binding"):
            snap = await eng.reflect(state=state)
    assert snap.projects["PLAT"].permission_scheme_id is None
    assert "OTHER" in snap.projects


@pytest.mark.asyncio
@respx.mock
async def test_engine_check_reflect_then_skips_permission_scheme_binding_that_404s():
    _declare_managed()
    plat = registry.projects["PLAT"]
    state = _state_with_ids()
    _stub_two_of_everything(respx.mock)
    _stub_two_permission_bindings(vanished_id="10000")
    _stub_account(CLOUD_ROOT)
    respx.get(f"{CLOUD_ROOT}/issue/createmeta").mock(
        return_value=httpx.Response(
            200,
            json={"projects": [{"key": "PLAT", "issuetypes": [{"id": "10010", "fields": {"summary": {}}}]}]},
        )
    )
    async with _cloud_engine() as eng:
        with pytest.warns(UserWarning, match=r"project permission-scheme binding"):
            report = await eng.check(plat, state)
    assert report.project == "PLAT"


@respx.mock
def test_cli_reflect_skips_permission_scheme_binding_that_404s(monkeypatch, capsys):
    def _binding(request: httpx.Request) -> httpx.Response:
        if "/project/10001/" in str(request.url):
            return httpx.Response(404, json={"errorMessages": ["No project could be found with id '10001'."]})
        return httpx.Response(200, json={"id": 20000, "name": "Perm"})

    # Register the binding route first: respx matches the earliest route, and
    # ``_stub_empty_admin`` installs a catch-all permission-scheme regex.
    respx.get(url__regex=rf"^{CLI_ROOT}/project/[^/]+/permissionscheme$").mock(side_effect=_binding)
    _stub_empty_admin(respx.mock, CLI_ROOT)
    respx.get(f"{CLI_ROOT}/project/search").mock(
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
    monkeypatch.setenv("STINT_TOKEN", "test-pat")
    with pytest.warns(UserWarning, match=r"project permission-scheme binding"):
        rc = main(
            [
                "reflect",
                "--url",
                f"jira_cloud+{CLI_BASE}",
                "--auth",
                "pat",
            ]
        )
    assert rc == 0
    out = capsys.readouterr().out
    assert "PLAT" in out
    assert "GONE" in out
