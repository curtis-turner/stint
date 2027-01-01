"""Custom-field reflection: one vanished field or context does not fail the run."""

from __future__ import annotations

import warnings
from typing import Any

import httpx
import pytest
import respx

from stint.dialects.jira.cloud.fields_v2 import _warn_skipped_404_custom_field_walks
from stint.dialects.jira.cloud.reflect_scope import build_reflection_scope
from stint.exceptions import NotFoundError, TransportError
from stint.fields import SelectField, TextField
from stint.registry import registry
from tests._stubs import stub_field_context_nested_reads
from tests.test_cloud_coverage_reads import ROOT, _close, _dialect, _paginated
from tests.test_dialect import CLOUD_ROOT, _cloud_engine
from tests.test_project_role_reflect import _stub_account
from tests.test_reflect_scope import _declare_managed, _state_with_ids, _stub_two_of_everything

_SELECT = SelectField.jira_type_id
_TEXT = TextField.jira_type_id


def test_warn_skipped_404_custom_field_walks_is_silent_when_empty():
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        _warn_skipped_404_custom_field_walks("custom field context or option read(s)", [])


def test_warn_skipped_404_custom_field_walks_summarizes_overflow():
    skipped = ["1 (A)", "2 (B)", "3 (C)", "4 (D)"]
    with pytest.warns(UserWarning, match=r"4 custom field context or option read\(s\).*\(\+1 more\)"):
        _warn_skipped_404_custom_field_walks("custom field context or option read(s)", skipped)


def _field_payload(field_id: str, name: str, type_id: str = _SELECT) -> dict[str, Any]:
    return {"id": field_id, "name": name, "schema": {"custom": type_id}}


def _stub_field_search(*fields: dict[str, Any], root: str = ROOT) -> None:
    respx.get(f"{root}/field/search").mock(return_value=httpx.Response(200, json=_paginated(list(fields))))


def _stub_surviving_select(field_id: str = "customfield_1", *, root: str = ROOT, context_id: str = "10") -> None:
    stub_field_context_nested_reads(respx.mock, root)
    respx.get(f"{root}/field/{field_id}/context").mock(
        return_value=httpx.Response(
            200,
            json=_paginated([{"id": context_id, "name": "Default Context", "isGlobalContext": True}]),
        )
    )
    respx.get(f"{root}/field/{field_id}/context/{context_id}/option").mock(
        return_value=httpx.Response(200, json=_paginated([{"id": "1", "value": "S1"}]))
    )


@pytest.mark.asyncio
@respx.mock
async def test_custom_field_walk_skips_field_whose_context_listing_404s():
    _stub_field_search(
        _field_payload("customfield_1", "Severity"),
        _field_payload("customfield_2", "Gone"),
    )
    _stub_surviving_select()
    stub_field_context_nested_reads(respx.mock, ROOT)
    respx.get(f"{ROOT}/field/customfield_2/context").mock(
        return_value=httpx.Response(404, json={"errorMessages": ["The custom field was not found."]})
    )
    dialect = _dialect()
    try:
        with pytest.warns(UserWarning, match=r"custom field context or option read"):
            fields = await dialect._reflect_custom_fields()
    finally:
        await _close(dialect)
    assert fields["customfield_1"].options == {"S1": "1"}
    assert "customfield_2" not in fields


@pytest.mark.asyncio
@respx.mock
async def test_custom_field_walk_skips_unnamed_field_whose_context_listing_404s():
    _stub_field_search(_field_payload("customfield_9", ""))
    stub_field_context_nested_reads(respx.mock, ROOT)
    respx.get(f"{ROOT}/field/customfield_9/context").mock(return_value=httpx.Response(404, json={}))
    dialect = _dialect()
    try:
        with pytest.warns(UserWarning, match=r"1 custom field context or option read\(s\).*customfield_9"):
            fields = await dialect._reflect_custom_fields()
    finally:
        await _close(dialect)
    assert fields == {}


@pytest.mark.asyncio
@respx.mock
async def test_custom_field_walk_skips_field_whose_only_context_option_read_404s():
    _stub_field_search(
        _field_payload("customfield_1", "Severity"),
        _field_payload("customfield_2", "Gone"),
    )
    _stub_surviving_select()
    stub_field_context_nested_reads(respx.mock, ROOT)
    respx.get(f"{ROOT}/field/customfield_2/context").mock(
        return_value=httpx.Response(
            200,
            json=_paginated([{"id": "20", "name": "Default Context", "isGlobalContext": True}]),
        )
    )
    respx.get(f"{ROOT}/field/customfield_2/context/20/option").mock(
        return_value=httpx.Response(404, json={"errorMessages": ["The custom field was not found."]})
    )
    dialect = _dialect()
    try:
        with pytest.warns(UserWarning, match=r"custom field context or option read"):
            fields = await dialect._reflect_custom_fields()
    finally:
        await _close(dialect)
    assert fields["customfield_1"].name == "Severity"
    assert "customfield_2" not in fields


@pytest.mark.asyncio
@respx.mock
async def test_custom_field_walk_skips_one_context_whose_option_read_404s():
    _stub_field_search(_field_payload("customfield_1", "Severity"))
    stub_field_context_nested_reads(respx.mock, ROOT)
    respx.get(f"{ROOT}/field/customfield_1/context").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {"id": "10", "name": "Default Context", "isGlobalContext": True},
                    {"id": "20", "name": "Gone Context", "isGlobalContext": False},
                ]
            ),
        )
    )
    respx.get(f"{ROOT}/field/customfield_1/context/10/option").mock(
        return_value=httpx.Response(200, json=_paginated([{"id": "1", "value": "S1"}]))
    )
    respx.get(f"{ROOT}/field/customfield_1/context/20/option").mock(return_value=httpx.Response(404, json={}))
    dialect = _dialect()
    try:
        with pytest.warns(UserWarning, match=r"custom field context option read"):
            fields = await dialect._reflect_custom_fields()
    finally:
        await _close(dialect)
    assert [ctx.id for ctx in fields["customfield_1"].contexts] == ["10"]
    assert fields["customfield_1"].options == {"S1": "1"}


@pytest.mark.asyncio
@respx.mock
async def test_custom_field_walk_skips_text_field_whose_context_listing_404s():
    _stub_field_search(
        _field_payload("customfield_1", "Notes", _TEXT),
        _field_payload("customfield_2", "Gone", _TEXT),
    )
    stub_field_context_nested_reads(respx.mock, ROOT)
    respx.get(f"{ROOT}/field/customfield_1/context").mock(
        return_value=httpx.Response(
            200,
            json=_paginated([{"id": "10", "name": "Default Context", "isGlobalContext": True}]),
        )
    )
    respx.get(f"{ROOT}/field/customfield_2/context").mock(return_value=httpx.Response(404, json={}))
    dialect = _dialect()
    try:
        with pytest.warns(UserWarning, match=r"custom field context or option read"):
            fields = await dialect._reflect_custom_fields()
    finally:
        await _close(dialect)
    assert fields["customfield_1"].name == "Notes"
    assert "customfield_2" not in fields


@pytest.mark.asyncio
@respx.mock
async def test_custom_field_walk_reraises_non_404_context_errors():
    _stub_field_search(
        _field_payload("customfield_1", "Severity"),
        _field_payload("customfield_2", "Gone"),
    )
    _stub_surviving_select()
    stub_field_context_nested_reads(respx.mock, ROOT)
    respx.get(f"{ROOT}/field/customfield_2/context").mock(return_value=httpx.Response(500, json={"error": "boom"}))
    dialect = _dialect()
    try:
        with pytest.raises(TransportError):
            await dialect._reflect_custom_fields()
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_custom_field_walk_reraises_non_404_option_errors():
    _stub_field_search(_field_payload("customfield_1", "Severity"))
    stub_field_context_nested_reads(respx.mock, ROOT)
    respx.get(f"{ROOT}/field/customfield_1/context").mock(
        return_value=httpx.Response(
            200,
            json=_paginated([{"id": "10", "name": "Default Context", "isGlobalContext": True}]),
        )
    )
    respx.get(f"{ROOT}/field/customfield_1/context/10/option").mock(
        return_value=httpx.Response(500, json={"error": "boom"})
    )
    dialect = _dialect()
    try:
        with pytest.raises(TransportError):
            await dialect._reflect_custom_fields()
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_scoped_custom_field_walk_skips_managed_field_that_404s():
    _declare_managed()
    scope = build_reflection_scope(_state_with_ids())
    _stub_field_search(
        _field_payload("customfield_1", "Severity"),
        _field_payload("customfield_2", "Other Select"),
    )
    stub_field_context_nested_reads(respx.mock, ROOT)
    managed_ctx = respx.get(f"{ROOT}/field/customfield_1/context").mock(
        return_value=httpx.Response(404, json={"errorMessages": ["The custom field was not found."]})
    )
    unmanaged_ctx = respx.get(f"{ROOT}/field/customfield_2/context").mock(
        return_value=httpx.Response(
            200,
            json=_paginated([{"id": "20", "name": "Default Context", "isGlobalContext": True}]),
        )
    )
    dialect = _dialect()
    try:
        with pytest.warns(UserWarning, match=r"custom field context or option read"):
            fields = await dialect._reflect_custom_fields(scope)
    finally:
        await _close(dialect)
    assert "customfield_1" not in fields
    assert fields["customfield_2"].name == "Other Select"
    assert managed_ctx.called
    assert not unmanaged_ctx.called


@pytest.mark.asyncio
@respx.mock
async def test_direct_field_context_listing_still_raises_404():
    stub_field_context_nested_reads(respx.mock, ROOT)
    respx.get(f"{ROOT}/field/customfield_9/context").mock(return_value=httpx.Response(404, json={}))
    dialect = _dialect()
    try:
        with pytest.raises(NotFoundError):
            await dialect._reflect_field_contexts("customfield_9", _SELECT)
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_direct_context_option_read_still_raises_404():
    respx.get(f"{ROOT}/field/customfield_9/context/10/option").mock(return_value=httpx.Response(404, json={}))
    dialect = _dialect()
    try:
        with pytest.raises(NotFoundError):
            await dialect._reflect_context_options("customfield_9", "10")
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_unscoped_engine_reflect_skips_custom_field_that_404s_on_context():
    _stub_two_of_everything(respx.mock)
    respx.get(f"{CLOUD_ROOT}/field/customfield_2/context").mock(
        return_value=httpx.Response(404, json={"errorMessages": ["The custom field was not found."]})
    )
    async with _cloud_engine() as eng:
        with pytest.warns(UserWarning, match=r"custom field context or option read"):
            snap = await eng.reflect()
    assert snap.custom_fields["customfield_1"].name == "Severity"
    assert "customfield_2" not in snap.custom_fields


@pytest.mark.asyncio
@respx.mock
async def test_unscoped_engine_reflect_skips_custom_field_that_404s_on_option():
    _stub_two_of_everything(respx.mock)
    respx.get(f"{CLOUD_ROOT}/field/customfield_2/context/20001/option").mock(
        return_value=httpx.Response(404, json={"errorMessages": ["The custom field was not found."]})
    )
    async with _cloud_engine() as eng:
        with pytest.warns(UserWarning, match=r"custom field context or option read"):
            snap = await eng.reflect()
    assert snap.custom_fields["customfield_1"].options == {"S1": "30001"}
    assert "customfield_2" not in snap.custom_fields


@pytest.mark.asyncio
@respx.mock
async def test_scoped_engine_reflect_skips_custom_field_that_404s_on_context():
    _declare_managed()
    state = _state_with_ids()
    routes = _stub_two_of_everything(respx.mock)
    respx.get(f"{CLOUD_ROOT}/field/customfield_1/context").mock(
        return_value=httpx.Response(404, json={"errorMessages": ["The custom field was not found."]})
    )
    async with _cloud_engine() as eng:
        with pytest.warns(UserWarning, match=r"custom field context or option read"):
            snap = await eng.reflect(state=state)
    assert "customfield_1" not in snap.custom_fields
    assert snap.custom_fields["customfield_2"].name == "Other Select"
    assert not routes["unmanaged_ctx"].called


@pytest.mark.asyncio
@respx.mock
async def test_engine_check_reflect_then_skips_custom_field_that_404s():
    _declare_managed()
    plat = registry.projects["PLAT"]
    state = _state_with_ids()
    _stub_two_of_everything(respx.mock)
    respx.get(f"{CLOUD_ROOT}/field/customfield_1/context").mock(
        return_value=httpx.Response(404, json={"errorMessages": ["The custom field was not found."]})
    )
    _stub_account(CLOUD_ROOT)
    respx.get(f"{CLOUD_ROOT}/issue/createmeta").mock(
        return_value=httpx.Response(
            200,
            json={"projects": [{"key": "PLAT", "issuetypes": [{"id": "10010", "fields": {"summary": {}}}]}]},
        )
    )
    async with _cloud_engine() as eng:
        with pytest.warns(UserWarning, match=r"custom field context or option read"):
            report = await eng.check(plat, state)
    assert report.project == "PLAT"
