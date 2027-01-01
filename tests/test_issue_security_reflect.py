"""Issue-security reflection: one vanished scheme does not fail the run."""

from __future__ import annotations

import warnings
from typing import Any

import httpx
import pytest
import respx

from stint.cli.main import main
from stint.dialects.jira.cloud.security import _warn_skipped_404_issue_security_walks
from stint.exceptions import NotFoundError, TransportError
from stint.registry import registry
from tests.test_cli import BASE as CLI_BASE
from tests.test_cli import CLOUD_ROOT as CLI_ROOT
from tests.test_cli import _stub_empty as _stub_cli_empty
from tests.test_cloud_coverage_reads import ROOT, _close, _dialect
from tests.test_dialect import CLOUD_ROOT, _cloud_engine, _paginated_security_schemes
from tests.test_project_role_reflect import _stub_account
from tests.test_reflect_scope import _declare_managed, _state_with_ids, _stub_two_of_everything

_INLINE_MEMBERS = [{"id": 1, "holder": {"type": "reporter"}}]


def test_warn_skipped_404_issue_security_walks_is_silent_when_empty():
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        _warn_skipped_404_issue_security_walks("issue security scheme level read(s)", [])


def test_warn_skipped_404_issue_security_walks_summarizes_overflow():
    skipped = ["1 (A)", "2 (B)", "3 (C)", "4 (D)"]
    with pytest.warns(UserWarning, match=r"4 issue security scheme level read\(s\).*\(\+1 more\)"):
        _warn_skipped_404_issue_security_walks("issue security scheme level read(s)", skipped)


def _stub_scheme_listing(*schemes: dict[str, Any], root: str = ROOT) -> None:
    respx.get(f"{root}/issuesecurityschemes").mock(
        return_value=httpx.Response(200, json=_paginated_security_schemes(list(schemes)))
    )


def _stub_surviving_scheme(scheme_id: str = "10000", *, root: str = ROOT) -> None:
    respx.get(f"{root}/issuesecurityschemes/{scheme_id}").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": int(scheme_id) if scheme_id.isdigit() else scheme_id,
                "levels": [
                    {
                        "id": 10021,
                        "name": "Admins",
                        "description": "",
                        "isDefault": True,
                        "members": _INLINE_MEMBERS,
                    }
                ],
            },
        )
    )


@pytest.mark.asyncio
@respx.mock
async def test_issue_security_walk_skips_scheme_that_404s():
    _stub_scheme_listing(
        {"id": 10000, "name": "Sec", "description": ""},
        {"id": 10001, "name": "Gone", "description": ""},
    )
    _stub_surviving_scheme()
    respx.get(f"{ROOT}/issuesecurityschemes/10001").mock(
        return_value=httpx.Response(404, json={"errorMessages": ["The issue security scheme was not found."]})
    )
    dialect = _dialect()
    try:
        with pytest.warns(UserWarning, match=r"issue security scheme level read"):
            schemes = await dialect._reflect_issue_security_schemes()
    finally:
        await _close(dialect)
    assert schemes["10000"].name == "Sec"
    assert schemes["10000"].levels[0].name == "Admins"
    assert "10001" not in schemes


@pytest.mark.asyncio
@respx.mock
async def test_issue_security_walk_skips_unnamed_scheme_that_404s():
    _stub_scheme_listing({"id": 10001})
    respx.get(f"{ROOT}/issuesecurityschemes/10001").mock(return_value=httpx.Response(404, json={}))
    dialect = _dialect()
    try:
        with pytest.warns(UserWarning, match=r"1 issue security scheme level read\(s\).*10001"):
            schemes = await dialect._reflect_issue_security_schemes()
    finally:
        await _close(dialect)
    assert schemes == {}


@pytest.mark.asyncio
@respx.mock
async def test_issue_security_walk_skips_scheme_whose_member_listing_404s():
    _stub_scheme_listing(
        {"id": 10000, "name": "Sec", "description": ""},
        {"id": 10001, "name": "Gone", "description": ""},
    )
    _stub_surviving_scheme()
    respx.get(f"{ROOT}/issuesecurityschemes/10001").mock(
        return_value=httpx.Response(
            200,
            json={"id": 10001, "levels": [{"id": 10022, "name": "Admins", "description": "", "isDefault": True}]},
        )
    )
    respx.get(f"{ROOT}/issuesecurityschemes/level/member").mock(return_value=httpx.Response(404, json={}))
    dialect = _dialect()
    try:
        with pytest.warns(UserWarning, match=r"issue security scheme level read"):
            schemes = await dialect._reflect_issue_security_schemes()
    finally:
        await _close(dialect)
    assert schemes["10000"].name == "Sec"
    assert "10001" not in schemes


@pytest.mark.asyncio
@respx.mock
async def test_issue_security_walk_reraises_non_404_errors():
    _stub_scheme_listing(
        {"id": 10000, "name": "Sec", "description": ""},
        {"id": 10001, "name": "Gone", "description": ""},
    )
    _stub_surviving_scheme()
    respx.get(f"{ROOT}/issuesecurityschemes/10001").mock(return_value=httpx.Response(500, json={"error": "boom"}))
    dialect = _dialect()
    try:
        with pytest.raises(TransportError):
            await dialect._reflect_issue_security_schemes()
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_direct_issue_security_level_read_still_raises_404():
    respx.get(f"{ROOT}/issuesecurityschemes/10001").mock(return_value=httpx.Response(404, json={}))
    dialect = _dialect()
    try:
        with pytest.raises(NotFoundError):
            await dialect._reflect_issue_security_levels("10001")
        with pytest.raises(NotFoundError):
            await dialect.get_issue_security_levels("10001")
    finally:
        await _close(dialect)


def _stub_two_security_schemes(*, vanished_id: str, root: str = CLOUD_ROOT) -> None:
    respx.get(f"{root}/issuesecurityschemes").mock(
        return_value=httpx.Response(
            200,
            json=_paginated_security_schemes(
                [
                    {"id": 10000, "name": "Sec", "description": "", "defaultSecurityLevelId": 10021},
                    {"id": 10001, "name": "Other Sec", "description": "", "defaultSecurityLevelId": 10022},
                ]
            ),
        )
    )
    surviving_id = "10001" if vanished_id == "10000" else "10000"
    _stub_surviving_scheme(surviving_id, root=root)
    respx.get(f"{root}/issuesecurityschemes/{vanished_id}").mock(
        return_value=httpx.Response(404, json={"errorMessages": ["The issue security scheme was not found."]})
    )


@pytest.mark.asyncio
@respx.mock
async def test_unscoped_engine_reflect_skips_issue_security_scheme_that_404s():
    _stub_two_of_everything(respx.mock)
    _stub_two_security_schemes(vanished_id="10001")
    async with _cloud_engine() as eng:
        with pytest.warns(UserWarning, match=r"issue security scheme level read"):
            snap = await eng.reflect()
    assert snap.security_schemes["10000"].name == "Sec"
    assert "10001" not in snap.security_schemes


@pytest.mark.asyncio
@respx.mock
async def test_scoped_engine_reflect_skips_issue_security_scheme_that_404s():
    _declare_managed()
    state = _state_with_ids()
    _stub_two_of_everything(respx.mock)
    _stub_two_security_schemes(vanished_id="10000")
    async with _cloud_engine() as eng:
        with pytest.warns(UserWarning, match=r"issue security scheme level read"):
            snap = await eng.reflect(state=state)
    assert "10000" not in snap.security_schemes
    assert snap.security_schemes["10001"].name == "Other Sec"
    assert snap.security_schemes["10001"].levels == []


@pytest.mark.asyncio
@respx.mock
async def test_engine_check_reflect_then_skips_issue_security_scheme_that_404s():
    _declare_managed()
    plat = registry.projects["PLAT"]
    state = _state_with_ids()
    _stub_two_of_everything(respx.mock)
    _stub_two_security_schemes(vanished_id="10000")
    _stub_account(CLOUD_ROOT)
    respx.get(f"{CLOUD_ROOT}/issue/createmeta").mock(
        return_value=httpx.Response(
            200,
            json={"projects": [{"key": "PLAT", "issuetypes": [{"id": "10010", "fields": {"summary": {}}}]}]},
        )
    )
    async with _cloud_engine() as eng:
        with pytest.warns(UserWarning, match=r"issue security scheme level read"):
            report = await eng.check(plat, state)
    assert report.project == "PLAT"


@respx.mock
def test_cli_reflect_skips_issue_security_scheme_that_404s(monkeypatch, capsys):
    _stub_cli_empty(respx.mock)
    _stub_scheme_listing(
        {"id": 10000, "name": "Sec", "description": ""},
        {"id": 10001, "name": "Gone", "description": ""},
        root=CLI_ROOT,
    )
    _stub_surviving_scheme(root=CLI_ROOT)
    respx.get(f"{CLI_ROOT}/issuesecurityschemes/10001").mock(
        return_value=httpx.Response(404, json={"errorMessages": ["The issue security scheme was not found."]})
    )
    monkeypatch.setenv("STINT_TOKEN", "test-pat")
    with pytest.warns(UserWarning, match=r"issue security scheme level read"):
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
    assert "Sec" in out
    assert "Gone" not in out
