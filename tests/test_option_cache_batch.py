"""Option writes reuse the field context id and batch parent/child POSTs."""

from __future__ import annotations

import json

import httpx
import pytest
import respx

from stint import PATAuth, StateFile, create_engine, op
from stint.exceptions import ReflectionError, TransportError
from stint.fields import CascadingSelectField, SelectField
from stint.migrations.context import MigrationContext, reset_context, set_context
from stint.state.file import CustomFieldMapping
from tests.test_cloud_coverage_writes import ROOT, _close, _dialect, _paginated

BASE = "https://jira.example.com"
CLOUD_ROOT = f"{BASE}/rest/api/3"


def _engine():
    return create_engine(f"jira_cloud+{BASE}", auth=PATAuth("tok"))


async def _in_ctx(engine, state, body):
    ctx = MigrationContext(engine=engine, state=state, direction="upgrade")
    token = set_context(ctx)
    try:
        return await body()
    finally:
        reset_context(token)


@pytest.mark.asyncio
@respx.mock
async def test_default_context_id_is_cached_per_field():
    dialect = _dialect()
    listing = respx.get(f"{ROOT}/field/2/context").mock(
        return_value=httpx.Response(200, json=_paginated([{"id": "c2", "isGlobalContext": True}]))
    )
    empty = respx.get(f"{ROOT}/field/1/context").mock(return_value=httpx.Response(200, json=_paginated([])))
    respx.post(f"{ROOT}/field/2/context/c2/option").mock(
        return_value=httpx.Response(200, json={"options": [{"id": "99", "value": "Child"}]})
    )
    respx.delete(f"{ROOT}/field/2/context/c2/option/99").mock(return_value=httpx.Response(204))
    try:
        assert await dialect._default_context_id("2") == "c2"
        assert await dialect._default_context_id("2") == "c2"
        assert await dialect.add_custom_field_option("2", "Child") == "99"
        await dialect.delete_custom_field_option("2", "99")
        assert await dialect._default_context_id("1") is None
        assert await dialect._default_context_id("1") is None
        with pytest.raises(ReflectionError, match="no context"):
            await dialect.add_custom_field_options("1", ["A"])
    finally:
        await _close(dialect)
    assert listing.call_count == 1
    assert empty.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_failed_context_lookup_is_not_cached():
    dialect = _dialect()
    listing = respx.get(f"{ROOT}/field/2/context").mock(
        side_effect=[
            httpx.Response(500, json={"errorMessages": ["boom"]}),
            httpx.Response(200, json=_paginated([{"id": "c2", "isGlobalContext": True}])),
        ]
    )
    try:
        with pytest.raises(TransportError):
            await dialect._default_context_id("2")
        assert await dialect._default_context_id("2") == "c2"
    finally:
        await _close(dialect)
    assert listing.call_count == 2


@pytest.mark.asyncio
@respx.mock
async def test_delete_custom_field_drops_cached_context_id():
    dialect = _dialect()
    listing = respx.get(f"{ROOT}/field/2/context").mock(
        return_value=httpx.Response(200, json=_paginated([{"id": "c2", "isGlobalContext": True}]))
    )
    respx.delete(f"{ROOT}/field/2").mock(return_value=httpx.Response(204))
    try:
        assert await dialect._default_context_id("2") == "c2"
        await dialect.delete_custom_field("2")
        assert await dialect._default_context_id("2") == "c2"
    finally:
        await _close(dialect)
    assert listing.call_count == 2


@pytest.mark.asyncio
@respx.mock
async def test_add_custom_field_options_posts_one_array():
    dialect = _dialect()
    respx.get(f"{ROOT}/field/2/context").mock(
        return_value=httpx.Response(200, json=_paginated([{"id": "c2", "isGlobalContext": True}]))
    )
    route = respx.post(f"{ROOT}/field/2/context/c2/option").mock(
        return_value=httpx.Response(
            200,
            json={"options": [{"id": "10", "value": "A"}, {"id": "11"}]},
        )
    )
    try:
        assert await dialect.add_custom_field_options("2", []) == {}
        created = await dialect.add_custom_field_options("2", ["A", "B"])
    finally:
        await _close(dialect)
    assert created == {"A": "10", "B": "11"}
    assert route.call_count == 1
    assert json.loads(route.calls.last.request.content) == {"options": [{"value": "A"}, {"value": "B"}]}


@pytest.mark.asyncio
@respx.mock
async def test_add_custom_field_options_chunks_and_rejects_short_response(monkeypatch):
    dialect = _dialect()
    monkeypatch.setattr(type(dialect), "OPTION_CREATE_BATCH_SIZE", 2)
    respx.get(f"{ROOT}/field/2/context").mock(
        return_value=httpx.Response(200, json=_paginated([{"id": "c2", "isGlobalContext": True}]))
    )
    route = respx.post(f"{ROOT}/field/2/context/c2/option").mock(
        side_effect=[
            httpx.Response(200, json={"options": [{"id": "10", "value": "A"}, {"id": "11", "value": "B"}]}),
            httpx.Response(200, json={"options": [{"id": "12", "value": "C"}]}),
        ]
    )
    try:
        created = await dialect.add_custom_field_options("2", ["A", "B", "C"])
        route.mock(
            return_value=httpx.Response(
                200,
                json={"options": [{"value": "A"}, "skip", {"id": "99"}, {"id": "100", "value": "B"}]},
            )
        )
        with pytest.raises(ReflectionError, match="no id"):
            await dialect.add_custom_field_options("2", ["A"])
    finally:
        await _close(dialect)
    assert created == {"A": "10", "B": "11", "C": "12"}
    assert route.call_count == 3
    assert json.loads(route.calls[0].request.content) == {"options": [{"value": "A"}, {"value": "B"}]}
    assert json.loads(route.calls[1].request.content) == {"options": [{"value": "C"}]}


@pytest.mark.asyncio
@respx.mock
async def test_create_custom_field_batches_parent_and_child_options():
    respx.get(f"{CLOUD_ROOT}/field/search").mock(
        return_value=httpx.Response(200, json={"values": [], "isLast": True, "startAt": 0, "maxResults": 0})
    )
    respx.post(f"{CLOUD_ROOT}/field").mock(return_value=httpx.Response(201, json={"id": "customfield_10077"}))
    context = respx.get(f"{CLOUD_ROOT}/field/customfield_10077/context").mock(
        return_value=httpx.Response(200, json={"values": [{"id": "ctx-1"}], "isLast": True})
    )
    option_route = respx.post(f"{CLOUD_ROOT}/field/customfield_10077/context/ctx-1/option").mock(
        side_effect=[
            httpx.Response(
                200,
                json={"options": [{"id": "201", "value": "dev"}, {"id": "202", "value": "prod"}]},
            ),
            httpx.Response(
                200,
                json={
                    "options": [
                        {"id": "301", "value": "eu", "optionId": "201"},
                        {"id": "302", "value": "us", "optionId": "201"},
                    ]
                },
            ),
            httpx.Response(
                200,
                json={"options": [{"id": "303", "value": "east", "optionId": "202"}]},
            ),
        ]
    )

    state = StateFile(env="dev", jira_url=BASE)
    engine = _engine()
    try:
        await _in_ctx(
            engine,
            state,
            lambda: op.create_custom_field(
                alias="env",
                name="Environment",
                type=CascadingSelectField,
                options=["dev", "prod"],
                child_options={"dev": ["eu", "us"], "prod": ["east"]},
            ),
        )
    finally:
        await engine.close()

    mapping = state.custom_fields["env"]
    assert mapping.options == {"dev": "201", "prod": "202"}
    assert mapping.child_options == {"dev": {"eu": "301", "us": "302"}, "prod": {"east": "303"}}
    assert context.call_count == 1
    assert option_route.call_count == 3
    assert json.loads(option_route.calls[0].request.content) == {"options": [{"value": "dev"}, {"value": "prod"}]}
    assert json.loads(option_route.calls[1].request.content) == {
        "options": [{"value": "eu", "optionId": "201"}, {"value": "us", "optionId": "201"}]
    }
    assert json.loads(option_route.calls[2].request.content) == {"options": [{"value": "east", "optionId": "202"}]}


@pytest.mark.asyncio
@respx.mock
async def test_create_select_field_posts_missing_options_once():
    respx.get(f"{CLOUD_ROOT}/field/customfield_10042/context").mock(
        return_value=httpx.Response(
            200,
            json={"values": [{"id": "ctx-1"}], "isLast": True, "startAt": 0, "maxResults": 1},
        )
    )
    route = respx.post(
        f"{CLOUD_ROOT}/field/customfield_10042/context/ctx-1/option",
        json__eq={"options": [{"value": "S5"}, {"value": "S6"}]},
    ).mock(
        return_value=httpx.Response(
            200,
            json={"options": [{"id": "200", "value": "S5"}, {"id": "201", "value": "S6"}]},
        )
    )

    state = StateFile(env="dev", jira_url=BASE)
    state.custom_fields["bug_severity"] = CustomFieldMapping(
        id="customfield_10042",
        options={"S1": "100"},
    )
    engine = _engine()
    try:
        await _in_ctx(
            engine,
            state,
            lambda: op.create_custom_field(
                alias="bug_severity",
                name="Severity",
                type=SelectField,
                options=["S1", "S5", "S6"],
            ),
        )
    finally:
        await engine.close()
    assert state.custom_fields["bug_severity"].options == {"S1": "100", "S5": "200", "S6": "201"}
    assert route.call_count == 1
