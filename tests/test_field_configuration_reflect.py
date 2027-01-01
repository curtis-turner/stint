"""Classic field-configuration reflection: one vanished configuration does not fail the run."""

from __future__ import annotations

import warnings
from typing import Any

import httpx
import pytest
import respx

from stint.cli.main import main
from stint.dialects.jira.cloud.fields_v2 import _warn_skipped_404_field_configuration_walks
from stint.exceptions import NotFoundError, TransportError
from stint.registry import registry
from tests.test_cli import BASE as CLI_BASE
from tests.test_cli import CLOUD_ROOT as CLI_ROOT
from tests.test_cli import _stub_empty as _stub_cli_empty
from tests.test_cloud_coverage_reads import ROOT, _close, _dialect, _paginated
from tests.test_dialect import CLOUD_ROOT, _cloud_engine
from tests.test_project_role_reflect import _stub_account
from tests.test_reflect_scope import _declare_managed, _state_with_ids, _stub_two_of_everything

_FIELDS = [{"id": "summary", "isRequired": True, "isHidden": False}]


def test_warn_skipped_404_field_configuration_walks_is_silent_when_empty():
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        _warn_skipped_404_field_configuration_walks("field configuration item listing(s)", [])


def test_warn_skipped_404_field_configuration_walks_summarizes_overflow():
    skipped = ["1 (A)", "2 (B)", "3 (C)", "4 (D)"]
    with pytest.warns(UserWarning, match=r"4 field configuration item listing\(s\).*\(\+1 more\)"):
        _warn_skipped_404_field_configuration_walks("field configuration item listing(s)", skipped)


def _stub_classic_probe(*, root: str = ROOT) -> None:
    respx.get(f"{root}/config/fieldschemes").mock(
        return_value=httpx.Response(404, json={"errorMessages": ["not enabled"]})
    )


def _stub_configuration_listing(*headers: dict[str, Any], root: str = ROOT) -> None:
    respx.get(f"{root}/fieldconfiguration").mock(return_value=httpx.Response(200, json=_paginated(list(headers))))


def _stub_surviving_configuration(fc_id: str = "10000", *, root: str = ROOT) -> None:
    respx.get(f"{root}/fieldconfiguration/{fc_id}/fields").mock(
        return_value=httpx.Response(200, json=_paginated(_FIELDS))
    )


@pytest.mark.asyncio
@respx.mock
async def test_classic_field_configuration_walk_skips_configuration_that_404s():
    _stub_classic_probe()
    _stub_configuration_listing(
        {"id": "10000", "name": "Default Field Configuration", "description": ""},
        {"id": "10001", "name": "Gone", "description": ""},
    )
    _stub_surviving_configuration()
    respx.get(f"{ROOT}/fieldconfiguration/10001/fields").mock(
        return_value=httpx.Response(404, json={"errorMessages": ["The field configuration was not found."]})
    )
    dialect = _dialect()
    try:
        with pytest.warns(UserWarning, match=r"field configuration item listing"):
            configurations = await dialect._reflect_field_configurations()
    finally:
        await _close(dialect)
    assert configurations["10000"].name == "Default Field Configuration"
    assert configurations["10000"].items["summary"].required is True
    assert "10001" not in configurations


@pytest.mark.asyncio
@respx.mock
async def test_classic_field_configuration_walk_skips_unnamed_configuration_that_404s():
    _stub_classic_probe()
    _stub_configuration_listing({"id": "10001"})
    respx.get(f"{ROOT}/fieldconfiguration/10001/fields").mock(return_value=httpx.Response(404, json={}))
    dialect = _dialect()
    try:
        with pytest.warns(UserWarning, match=r"1 field configuration item listing\(s\).*10001"):
            configurations = await dialect._reflect_field_configurations()
    finally:
        await _close(dialect)
    assert configurations == {}


@pytest.mark.asyncio
@respx.mock
async def test_classic_field_configuration_walk_reraises_non_404_errors():
    _stub_classic_probe()
    _stub_configuration_listing(
        {"id": "10000", "name": "Default Field Configuration", "description": ""},
        {"id": "10001", "name": "Gone", "description": ""},
    )
    _stub_surviving_configuration()
    respx.get(f"{ROOT}/fieldconfiguration/10001/fields").mock(return_value=httpx.Response(500, json={"error": "boom"}))
    dialect = _dialect()
    try:
        with pytest.raises(TransportError):
            await dialect._reflect_field_configurations()
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_direct_field_configuration_item_listing_still_raises_404():
    respx.get(f"{ROOT}/fieldconfiguration/10001/fields").mock(return_value=httpx.Response(404, json={}))
    dialect = _dialect()
    try:
        with pytest.raises(NotFoundError):
            await dialect._reflect_field_configuration_items("10001")
    finally:
        await _close(dialect)


def _stub_two_classic_configurations() -> None:
    _stub_classic_probe(root=CLOUD_ROOT)
    _stub_configuration_listing(
        {"id": "10000", "name": "Default Field Configuration", "description": ""},
        {"id": "10001", "name": "Gone", "description": ""},
        root=CLOUD_ROOT,
    )
    _stub_surviving_configuration(root=CLOUD_ROOT)
    respx.get(f"{CLOUD_ROOT}/fieldconfiguration/10001/fields").mock(
        return_value=httpx.Response(404, json={"errorMessages": ["The field configuration was not found."]})
    )


@pytest.mark.asyncio
@respx.mock
async def test_unscoped_engine_reflect_skips_classic_field_configuration_that_404s():
    _stub_two_of_everything(respx.mock)
    _stub_two_classic_configurations()
    async with _cloud_engine() as eng:
        with pytest.warns(UserWarning, match=r"field configuration item listing"):
            snap = await eng.reflect()
    assert snap.field_configurations["10000"].name == "Default Field Configuration"
    assert "10001" not in snap.field_configurations


@pytest.mark.asyncio
@respx.mock
async def test_scoped_engine_reflect_skips_classic_field_configuration_that_404s():
    _declare_managed()
    state = _state_with_ids()
    _stub_two_of_everything(respx.mock)
    _stub_two_classic_configurations()
    async with _cloud_engine() as eng:
        with pytest.warns(UserWarning, match=r"field configuration item listing"):
            snap = await eng.reflect(state=state)
    assert snap.field_configurations["10000"].name == "Default Field Configuration"
    assert "10001" not in snap.field_configurations


@pytest.mark.asyncio
@respx.mock
async def test_engine_check_reflect_then_skips_classic_field_configuration_that_404s():
    _declare_managed()
    plat = registry.projects["PLAT"]
    state = _state_with_ids()
    _stub_two_of_everything(respx.mock)
    _stub_two_classic_configurations()
    _stub_account(CLOUD_ROOT)
    respx.get(f"{CLOUD_ROOT}/issue/createmeta").mock(
        return_value=httpx.Response(
            200,
            json={"projects": [{"key": "PLAT", "issuetypes": [{"id": "10010", "fields": {"summary": {}}}]}]},
        )
    )
    async with _cloud_engine() as eng:
        with pytest.warns(UserWarning, match=r"field configuration item listing"):
            report = await eng.check(plat, state)
    assert report.project == "PLAT"


@respx.mock
def test_cli_reflect_skips_classic_field_configuration_that_404s(monkeypatch, capsys):
    _stub_cli_empty(respx.mock)
    _stub_classic_probe(root=CLI_ROOT)
    _stub_configuration_listing(
        {"id": "10000", "name": "Default Field Configuration", "description": ""},
        {"id": "10001", "name": "Gone", "description": ""},
        root=CLI_ROOT,
    )
    _stub_surviving_configuration(root=CLI_ROOT)
    respx.get(f"{CLI_ROOT}/fieldconfiguration/10001/fields").mock(
        return_value=httpx.Response(404, json={"errorMessages": ["The field configuration was not found."]})
    )
    monkeypatch.setenv("STINT_TOKEN", "test-pat")
    with pytest.warns(UserWarning, match=r"field configuration item listing"):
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
    assert "Default Field Configuration" in out
    assert "Gone" not in out
