"""Data-plane bulk create, bounded write gather, and search page size."""

from __future__ import annotations

import asyncio
import json
import sys

import httpx
import pytest
import respx

from stint import AsyncSession, PATAuth, StateFile, create_engine, select
from stint.client.auth import APITokenAuth
from stint.client.http import JiraHTTPClient
from stint.dialects.jira.cloud import JiraCloudDialect
from stint.engine import Engine
from stint.exceptions import (
    AuthenticationError,
    BadRequestError,
    ConfigurationError,
    ConflictError,
    NotFoundError,
    PartialCommitError,
    PermissionError,
    ReflectionError,
    StintError,
    TransportError,
)
from stint.query.session import (
    _bulk_create_outcomes,
    _bulk_element_error,
    _describe_bulk_element,
)
from stint.state.file import CustomFieldMapping, ProjectMapping, SimpleMapping

BASE = "https://jira.example.com"
CLOUD_ROOT = f"{BASE}/rest/api/3"


@pytest.fixture(autouse=True)
def _unload_example_modules():
    sys.modules.pop("examples.company_managed.platform_schema", None)
    yield
    sys.modules.pop("examples.company_managed.platform_schema", None)


def _cloud_engine() -> Engine:
    return create_engine(f"jira_cloud+{BASE}", auth=PATAuth("tok"))


def _platform_state() -> StateFile:
    state = StateFile(env="dev", jira_url=BASE)
    state.custom_fields["bug_severity"] = CustomFieldMapping(
        id="customfield_10044",
        options={"S1": "100", "S2": "101", "S3": "102", "S4": "103"},
    )
    state.issuetypes["bug"] = SimpleMapping(id="10010")
    state.projects["SEC"] = ProjectMapping(id="proj-1", key="SEC")
    return state


def _dialect() -> JiraCloudDialect:
    return JiraCloudDialect(JiraHTTPClient(BASE, auth=APITokenAuth(email="a@b.c", token="t"), backoff_base=0.0))


def _issue_json(key: str, summary: str = "x") -> dict:
    return {
        "key": key,
        "fields": {
            "summary": summary,
            "reporter": {"accountId": "a"},
            "customfield_10044": {"value": "S1"},
        },
    }


@pytest.mark.asyncio
@respx.mock
async def test_two_inserts_use_bulk_create():
    import examples.company_managed.platform_schema as p

    captured: list[dict] = []

    def _record(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(
            201,
            json={"issues": [{"id": "1", "key": "PLAT-1"}, {"id": "2", "key": "PLAT-2"}], "errors": []},
        )

    bulk = respx.post(f"{CLOUD_ROOT}/issue/bulk").mock(side_effect=_record)
    single = respx.post(f"{CLOUD_ROOT}/issue").mock(return_value=httpx.Response(201, json={"key": "NOPE"}))
    respx.put(f"{CLOUD_ROOT}/issue/PLAT-1").mock(return_value=httpx.Response(204))
    respx.put(f"{CLOUD_ROOT}/issue/PLAT-2").mock(return_value=httpx.Response(204))

    first = p.Bug(summary="one", reporter="a", severity="S1")
    second = p.Bug(summary="two", reporter="a", severity="S1")
    engine = _cloud_engine()
    async with AsyncSession(engine, _platform_state()) as session:
        try:
            session.add(first)
            session.add(second)
            results = await session.commit()
        finally:
            await engine.close()

    assert bulk.call_count == 1
    assert single.call_count == 0
    assert [row.operation for row in results] == ["insert", "insert", "update", "update"]
    assert first.key == "PLAT-1"
    assert second.key == "PLAT-2"
    assert [item["fields"]["summary"] for item in captured[0]["issueUpdates"]] == ["one", "two"]


@pytest.mark.asyncio
@respx.mock
async def test_fifty_one_inserts_chunk_bulk_then_single():
    import examples.company_managed.platform_schema as p

    def _bulk(request: httpx.Request) -> httpx.Response:
        bodies = json.loads(request.content)["issueUpdates"]
        assert len(bodies) == 50
        return httpx.Response(
            201,
            json={"issues": [{"id": str(i), "key": f"PLAT-{i}"} for i in range(1, 51)], "errors": []},
        )

    bulk = respx.post(f"{CLOUD_ROOT}/issue/bulk").mock(side_effect=_bulk)
    single = respx.post(f"{CLOUD_ROOT}/issue").mock(
        return_value=httpx.Response(201, json={"id": "51", "key": "PLAT-51"})
    )
    for i in range(1, 52):
        respx.put(f"{CLOUD_ROOT}/issue/PLAT-{i}").mock(return_value=httpx.Response(204))

    engine = _cloud_engine()
    bugs = [p.Bug(summary=f"n{i}", reporter="a", severity="S1") for i in range(51)]
    async with AsyncSession(engine, _platform_state()) as session:
        try:
            for bug in bugs:
                session.add(bug)
            await session.commit()
        finally:
            await engine.close()

    assert bulk.call_count == 1
    assert single.call_count == 1
    assert [bug.key for bug in bugs] == [f"PLAT-{i}" for i in range(1, 52)]


@pytest.mark.asyncio
@respx.mock
async def test_bulk_http_failure_keeps_every_insert_pending():
    import examples.company_managed.platform_schema as p

    respx.post(f"{CLOUD_ROOT}/issue/bulk").mock(return_value=httpx.Response(400, json={"errorMessages": ["nope"]}))
    engine = _cloud_engine()
    first = p.Bug(summary="one", reporter="a", severity="S1")
    second = p.Bug(summary="two", reporter="a", severity="S1")
    async with AsyncSession(engine, _platform_state()) as session:
        try:
            session.add(first)
            session.add(second)
            with pytest.raises(PartialCommitError) as exc_info:
                await session.commit()
        finally:
            await engine.close()

    assert [result.success for result in exc_info.value.results] == [False, False]
    assert first.key is None
    assert second.key is None
    assert len(session._pending_inserts) == 2


@pytest.mark.asyncio
@respx.mock
async def test_payload_failure_leaves_the_other_insert_on_the_single_path():
    """A local payload error drops that row from the bulk call. The remaining
    prepared insert still uses POST /issue.
    """
    import examples.company_managed.platform_schema as p

    bulk = respx.post(f"{CLOUD_ROOT}/issue/bulk").mock(
        return_value=httpx.Response(201, json={"issues": [], "errors": []})
    )
    single = respx.post(f"{CLOUD_ROOT}/issue").mock(return_value=httpx.Response(201, json={"id": "1", "key": "PLAT-1"}))
    respx.put(f"{CLOUD_ROOT}/issue/PLAT-1").mock(return_value=httpx.Response(204))

    engine = _cloud_engine()
    good = p.Bug(summary="ok", reporter="a", severity="S1")
    bad = p.Bug(summary="bad", reporter="a", severity="S1")
    async with AsyncSession(engine, _platform_state()) as session:
        try:
            session.add(good)
            session.add(bad, project="MISSING")
            with pytest.raises(PartialCommitError) as exc_info:
                await session.commit()
        finally:
            await engine.close()

    assert bulk.call_count == 0
    assert single.call_count == 1
    assert good.key == "PLAT-1"
    assert bad.key is None
    assert [result.success for result in exc_info.value.failures] == [False]


@pytest.mark.asyncio
@respx.mock
async def test_updates_and_deletes_run_concurrently():
    import examples.company_managed.platform_schema as p

    state = {"in_flight": 0, "peak": 0}

    async def _track(request: httpx.Request) -> httpx.Response:
        state["in_flight"] += 1
        state["peak"] = max(state["peak"], state["in_flight"])
        await asyncio.sleep(0.02)
        state["in_flight"] -= 1
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(204)

    for key in ("PLAT-1", "PLAT-2", "PLAT-3", "PLAT-4"):
        respx.get(f"{CLOUD_ROOT}/issue/{key}").mock(return_value=httpx.Response(200, json=_issue_json(key)))
        respx.put(f"{CLOUD_ROOT}/issue/{key}").mock(side_effect=_track)
        respx.delete(f"{CLOUD_ROOT}/issue/{key}").mock(side_effect=_track)

    engine = _cloud_engine()
    async with AsyncSession(engine, _platform_state()) as session:
        try:
            first = await session.get(p.Bug, "PLAT-1")
            second = await session.get(p.Bug, "PLAT-2")
            third = await session.get(p.Bug, "PLAT-3")
            fourth = await session.get(p.Bug, "PLAT-4")
            assert first is not None
            assert second is not None
            assert third is not None
            assert fourth is not None
            first.severity = "S2"
            second.severity = "S3"
            session.delete(third)
            session.delete(fourth)
            results = await session.commit()
        finally:
            await engine.close()

    assert [result.operation for result in results] == ["update", "update", "delete", "delete"]
    assert all(result.success for result in results)
    assert state["peak"] > 1


@pytest.mark.asyncio
@respx.mock
async def test_dialect_bulk_create_posts_issue_updates():
    dialect = _dialect()
    captured: list[dict] = []

    def _record(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(201, json={"issues": [{"key": "K-1"}], "errors": []})

    respx.post(f"{CLOUD_ROOT}/issue/bulk").mock(side_effect=_record)
    try:
        payload = await dialect.create_issues_bulk([{"fields": {"summary": "one"}}, {"fields": {"summary": "two"}}])
        empty = await dialect.create_issues_bulk([])
    finally:
        await dialect.client.close()

    assert payload["issues"][0]["key"] == "K-1"
    assert empty == {"issues": [], "errors": []}
    assert captured == [{"issueUpdates": [{"fields": {"summary": "one"}}, {"fields": {"summary": "two"}}]}]


@pytest.mark.asyncio
@respx.mock
async def test_dialect_bulk_create_rejects_more_than_fifty():
    dialect = _dialect()
    try:
        with pytest.raises(ConfigurationError, match="at most 50"):
            await dialect.create_issues_bulk([{"fields": {}}] * 51)
    finally:
        await dialect.client.close()


@pytest.mark.asyncio
@respx.mock
async def test_dialect_bulk_create_rejects_non_object_body():
    dialect = _dialect()
    respx.post(f"{CLOUD_ROOT}/issue/bulk").mock(return_value=httpx.Response(201, json=["nope"]))
    try:
        with pytest.raises(ReflectionError, match="CreatedIssues"):
            await dialect.create_issues_bulk([{"fields": {"summary": "one"}}, {"fields": {"summary": "two"}}])
    finally:
        await dialect.client.close()


@pytest.mark.asyncio
@respx.mock
async def test_dialect_search_default_page_size_is_100():
    dialect = _dialect()
    captured: list[dict] = []

    def _record(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(200, json={"issues": []})

    respx.post(f"{CLOUD_ROOT}/search/jql").mock(side_effect=_record)
    try:
        assert [issue async for issue in dialect.search(jql="created is not EMPTY", fields=["summary"])] == []
    finally:
        await dialect.client.close()
    assert captured[0]["maxResults"] == 100


def test_bulk_create_outcomes_maps_partial_errors_in_request_order():
    outcomes = _bulk_create_outcomes(
        {
            "issues": [{"key": "PLAT-1"}, "skip-me", {"key": "PLAT-3"}],
            "errors": [
                {
                    "status": 400,
                    "elementErrors": {"errorMessages": ["bad input"], "errors": {}},
                    "failedElementNumber": 1,
                }
            ],
        },
        3,
    )
    assert outcomes[0] == {"key": "PLAT-1"}
    assert isinstance(outcomes[1], BadRequestError)
    assert "bad input" in str(outcomes[1])
    assert outcomes[2] == {"key": "PLAT-3"}


def test_bulk_create_outcomes_rejects_malformed_envelopes():
    omitted = _bulk_create_outcomes({"issues": "nope", "errors": []}, 1)
    assert isinstance(omitted[0], TransportError)

    bad_entry = _bulk_create_outcomes({"issues": [], "errors": ["nope"]}, 1)
    assert isinstance(bad_entry[0], TransportError)

    missing_index = _bulk_create_outcomes({"issues": [], "errors": [{"status": 400}]}, 1)
    assert isinstance(missing_index[0], TransportError)

    missing_issue = _bulk_create_outcomes({"issues": [], "errors": []}, 1)
    assert isinstance(missing_issue[0], TransportError)
    assert "omitted a created issue" in str(missing_issue[0])


def test_bulk_element_error_maps_status_codes():
    assert isinstance(
        _bulk_element_error({"status": 401, "elementErrors": {"errorMessages": ["auth"]}}), AuthenticationError
    )
    assert isinstance(
        _bulk_element_error({"status": 403, "elementErrors": {"errors": {"project": "no"}}}), PermissionError
    )
    assert isinstance(_bulk_element_error({"status": 404}), NotFoundError)
    assert isinstance(_bulk_element_error({"elementErrors": "raw"}), BadRequestError)
    assert isinstance(
        _bulk_element_error({"status": 409, "elementErrors": {"errorMessages": ["conflict"]}}), ConflictError
    )
    assert isinstance(
        _bulk_element_error({"status": 503, "elementErrors": {"errorMessages": ["down"]}}), TransportError
    )
    assert isinstance(_bulk_element_error({"status": 200, "elementErrors": {"errorMessages": ["odd"]}}), StintError)
    assert _describe_bulk_element("raw") == ""
    assert _describe_bulk_element({"errorMessages": ["", "keep"], "errors": {"summary": "required"}}) == (
        "keep; summary: required"
    )
    assert _describe_bulk_element({"errorMessages": ["keep"], "errors": "nope"}) == "keep"


@pytest.mark.asyncio
@respx.mock
async def test_unbounded_exact_text_search_still_uses_page_cap():
    import examples.company_managed.platform_schema as p

    captured: list[dict] = []

    def _capture(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(200, json={"issues": []})

    respx.post(f"{CLOUD_ROOT}/search/jql").mock(side_effect=_capture)
    engine = _cloud_engine()
    async with AsyncSession(engine, _platform_state()) as session:
        try:
            await session.scalars(select(p.Bug).where(p.Bug.c.summary == "boom"))
        finally:
            await engine.close()
    assert captured[0]["maxResults"] == 100
