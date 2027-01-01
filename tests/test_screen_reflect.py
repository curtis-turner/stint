"""Screen reflection: one vanished screen does not fail the run."""

from __future__ import annotations

import warnings
from typing import Any

import httpx
import pytest
import respx

from stint.cli.main import main
from stint.dialects.jira.cloud.screens import _warn_skipped_404_screen_walks
from stint.exceptions import BadRequestError, NotFoundError, TransportError
from stint.registry import registry
from tests.test_cli import BASE as CLI_BASE
from tests.test_cli import CLOUD_ROOT as CLI_ROOT
from tests.test_cli import _stub_empty as _stub_cli_empty
from tests.test_cloud_coverage_reads import ROOT, _close, _dialect, _paginated
from tests.test_dialect import CLOUD_ROOT, _cloud_engine
from tests.test_project_role_reflect import _stub_account
from tests.test_reflect_scope import _declare_managed, _state_with_ids, _stub_two_of_everything

_TABS = [{"id": 10, "name": "Field Tab"}]
_FIELDS = [{"id": "summary", "name": "Summary"}]


def test_warn_skipped_404_screen_walks_is_silent_when_empty():
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        _warn_skipped_404_screen_walks("screen tab or field read(s)", [])


def test_warn_skipped_404_screen_walks_summarizes_overflow():
    skipped = ["1 (A)", "2 (B)", "3 (C)", "4 (D)"]
    with pytest.warns(UserWarning, match=r"4 screen tab or field read\(s\).*\(\+1 more\)"):
        _warn_skipped_404_screen_walks("screen tab or field read(s)", skipped)


def _stub_screen_listing(*headers: dict[str, Any], root: str = ROOT) -> None:
    respx.get(f"{root}/screens").mock(return_value=httpx.Response(200, json=_paginated(list(headers))))


def _stub_surviving_screen(screen_id: str = "1", *, root: str = ROOT) -> None:
    respx.get(f"{root}/screens/{screen_id}/tabs").mock(return_value=httpx.Response(200, json=_TABS))
    respx.get(f"{root}/screens/{screen_id}/tabs/10/fields").mock(return_value=httpx.Response(200, json=_FIELDS))


@pytest.mark.asyncio
@respx.mock
async def test_screen_walk_skips_screen_whose_tabs_404():
    _stub_screen_listing(
        {"id": 1, "name": "Create Screen", "description": ""},
        {"id": 2, "name": "Gone", "description": ""},
    )
    _stub_surviving_screen()
    respx.get(f"{ROOT}/screens/2/tabs").mock(
        return_value=httpx.Response(404, json={"errorMessages": ["The screen with id 2 does not exist."]})
    )
    dialect = _dialect()
    try:
        with pytest.warns(UserWarning, match=r"screen tab or field read"):
            screens = await dialect._reflect_screens()
    finally:
        await _close(dialect)
    assert screens["1"].name == "Create Screen"
    assert screens["1"].tabs[0].fields == ("summary",)
    assert "2" not in screens


@pytest.mark.asyncio
@respx.mock
async def test_screen_walk_skips_unnamed_screen_that_404s():
    _stub_screen_listing({"id": 2})
    respx.get(f"{ROOT}/screens/2/tabs").mock(return_value=httpx.Response(404, json={}))
    dialect = _dialect()
    try:
        with pytest.warns(UserWarning, match=r"1 screen tab or field read\(s\).*2"):
            screens = await dialect._reflect_screens()
    finally:
        await _close(dialect)
    assert screens == {}


@pytest.mark.asyncio
@respx.mock
async def test_screen_walk_skips_screen_whose_tab_fields_404():
    _stub_screen_listing(
        {"id": 1, "name": "Create Screen", "description": ""},
        {"id": 2, "name": "Gone Tab", "description": ""},
    )
    _stub_surviving_screen()
    respx.get(f"{ROOT}/screens/2/tabs").mock(return_value=httpx.Response(200, json=[{"id": 20, "name": "Field Tab"}]))
    respx.get(f"{ROOT}/screens/2/tabs/20/fields").mock(
        return_value=httpx.Response(404, json={"errorMessages": ["The screen tab was not found."]})
    )
    dialect = _dialect()
    try:
        with pytest.warns(UserWarning, match=r"screen tab or field read"):
            screens = await dialect._reflect_screens()
    finally:
        await _close(dialect)
    assert screens["1"].name == "Create Screen"
    assert "2" not in screens


@pytest.mark.asyncio
@respx.mock
async def test_screen_walk_still_skips_team_managed_synthetic_screens():
    _stub_screen_listing(
        {"id": 1, "name": "Create Screen", "description": ""},
        {"id": 2, "name": "TMP Screen", "description": ""},
    )
    _stub_surviving_screen()
    respx.get(f"{ROOT}/screens/2/tabs").mock(
        return_value=httpx.Response(400, json={"errorMessages": ["Screen with id 2 does not exist"]})
    )
    dialect = _dialect()
    try:
        with pytest.warns(UserWarning, match=r"team-managed synthetic screen"):
            screens = await dialect._reflect_screens()
    finally:
        await _close(dialect)
    assert screens["1"].name == "Create Screen"
    assert "2" not in screens


@pytest.mark.asyncio
@respx.mock
async def test_screen_walk_reraises_non_404_errors():
    _stub_screen_listing(
        {"id": 1, "name": "Create Screen", "description": ""},
        {"id": 2, "name": "Gone", "description": ""},
    )
    _stub_surviving_screen()
    respx.get(f"{ROOT}/screens/2/tabs").mock(return_value=httpx.Response(500, json={"error": "boom"}))
    dialect = _dialect()
    try:
        with pytest.raises(TransportError):
            await dialect._reflect_screens()
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_direct_screen_tab_read_still_raises_404():
    respx.get(f"{ROOT}/screens/2/tabs").mock(return_value=httpx.Response(404, json={}))
    dialect = _dialect()
    try:
        with pytest.raises(NotFoundError):
            await dialect._reflect_screen_tabs("2")
        with pytest.raises(NotFoundError):
            await dialect.screen_tab_ids("2")
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_direct_screen_tab_field_read_still_raises_404():
    respx.get(f"{ROOT}/screens/2/tabs").mock(return_value=httpx.Response(200, json=[{"id": 20, "name": "Field Tab"}]))
    respx.get(f"{ROOT}/screens/2/tabs/20/fields").mock(return_value=httpx.Response(404, json={}))
    dialect = _dialect()
    try:
        with pytest.raises(NotFoundError):
            await dialect._reflect_screen_tabs("2")
        with pytest.raises(NotFoundError):
            await dialect.screen_tab_ids("2")
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_direct_screen_tab_read_still_raises_bad_request():
    respx.get(f"{ROOT}/screens/2/tabs").mock(return_value=httpx.Response(400, json={}))
    dialect = _dialect()
    try:
        with pytest.raises(BadRequestError):
            await dialect._reflect_screen_tabs("2")
    finally:
        await _close(dialect)


def _stub_two_screens(*, vanished_id: str, vanished: str, root: str = CLOUD_ROOT) -> None:
    respx.get(f"{root}/screens").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {"id": "10100", "name": "Create Screen", "description": ""},
                    {"id": "10101", "name": "Other Screen", "description": ""},
                ]
            ),
        )
    )
    surviving_id = "10101" if vanished_id == "10100" else "10100"
    surviving_tab = "11001" if surviving_id == "10101" else "11000"
    respx.get(f"{root}/screens/{surviving_id}/tabs").mock(
        return_value=httpx.Response(200, json=[{"id": surviving_tab, "name": "Field Tab"}])
    )
    respx.get(f"{root}/screens/{surviving_id}/tabs/{surviving_tab}/fields").mock(
        return_value=httpx.Response(200, json=_FIELDS)
    )
    if vanished == "tabs":
        respx.get(f"{root}/screens/{vanished_id}/tabs").mock(
            return_value=httpx.Response(404, json={"errorMessages": ["The screen does not exist."]})
        )
        return
    vanished_tab = "11000" if vanished_id == "10100" else "11001"
    respx.get(f"{root}/screens/{vanished_id}/tabs").mock(
        return_value=httpx.Response(200, json=[{"id": vanished_tab, "name": "Field Tab"}])
    )
    respx.get(f"{root}/screens/{vanished_id}/tabs/{vanished_tab}/fields").mock(
        return_value=httpx.Response(404, json={"errorMessages": ["The screen tab was not found."]})
    )


@pytest.mark.asyncio
@respx.mock
async def test_unscoped_engine_reflect_skips_screen_that_404s():
    _stub_two_of_everything(respx.mock)
    _stub_two_screens(vanished_id="10101", vanished="tabs")
    async with _cloud_engine() as eng:
        with pytest.warns(UserWarning, match=r"screen tab or field read"):
            snap = await eng.reflect()
    assert snap.screens["10100"].name == "Create Screen"
    assert "10101" not in snap.screens


@pytest.mark.asyncio
@respx.mock
async def test_scoped_engine_reflect_skips_screen_that_404s():
    _declare_managed()
    state = _state_with_ids()
    _stub_two_of_everything(respx.mock)
    _stub_two_screens(vanished_id="10100", vanished="fields")
    async with _cloud_engine() as eng:
        with pytest.warns(UserWarning, match=r"screen tab or field read"):
            snap = await eng.reflect(state=state)
    assert "10100" not in snap.screens
    assert snap.screens["10101"].name == "Other Screen"
    assert snap.screens["10101"].tabs == ()


@pytest.mark.asyncio
@respx.mock
async def test_engine_check_reflect_then_skips_screen_that_404s():
    _declare_managed()
    plat = registry.projects["PLAT"]
    state = _state_with_ids()
    _stub_two_of_everything(respx.mock)
    _stub_two_screens(vanished_id="10100", vanished="tabs")
    _stub_account(CLOUD_ROOT)
    respx.get(f"{CLOUD_ROOT}/issue/createmeta").mock(
        return_value=httpx.Response(
            200,
            json={"projects": [{"key": "PLAT", "issuetypes": [{"id": "10010", "fields": {"summary": {}}}]}]},
        )
    )
    async with _cloud_engine() as eng:
        with pytest.warns(UserWarning, match=r"screen tab or field read"):
            report = await eng.check(plat, state)
    assert report.project == "PLAT"


@respx.mock
def test_cli_reflect_skips_screen_that_404s(monkeypatch, capsys):
    _stub_cli_empty(respx.mock)
    _stub_screen_listing(
        {"id": 10100, "name": "Create Screen", "description": ""},
        {"id": 10101, "name": "Gone", "description": ""},
        root=CLI_ROOT,
    )
    _stub_surviving_screen("10100", root=CLI_ROOT)
    respx.get(f"{CLI_ROOT}/screens/10101/tabs").mock(
        return_value=httpx.Response(404, json={"errorMessages": ["The screen does not exist."]})
    )
    monkeypatch.setenv("STINT_TOKEN", "test-pat")
    with pytest.warns(UserWarning, match=r"screen tab or field read"):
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
    assert "Create Screen" in out
    assert "Gone" not in out
