"""Offline coverage for remaining ``stint.client.http`` and ``stint.client.auth`` branches."""

from __future__ import annotations

import httpx
import pytest
import respx

from stint.client.auth import APITokenAuth, BasicAuth, PATAuth
from stint.client.http import JiraHTTPClient, _describe_error_body
from stint.exceptions import TransportError

BASE = "https://acme.atlassian.net"


def _client(*, max_retries: int = 5) -> JiraHTTPClient:
    return JiraHTTPClient(
        BASE,
        auth=APITokenAuth(email="user@acme.com", token="api-tok"),
        max_retries=max_retries,
        backoff_base=0.0,
    )


def test_basic_auth_builds_httpx_basic() -> None:
    auth = BasicAuth("proxy-user", "proxy-pass")
    httpx_auth = auth.to_httpx_auth()
    assert httpx_auth is not None
    # PAT and API token already have tests; calling them here keeps the
    # auth module's to_httpx_auth methods on the coverage path together.
    assert PATAuth("tok").to_httpx_auth() is not None
    assert APITokenAuth("a@b.c", "t").to_httpx_auth() is not None


def test_describe_error_body_covers_envelopes() -> None:
    assert _describe_error_body("") == "(empty body)"
    assert _describe_error_body("not-json") == "not-json"
    assert _describe_error_body("[1, 2]") == "[1, 2]"
    listed = _describe_error_body('{"errors": [{"title": "bad", "field": "summary"}, "skip"]}')
    assert "summary: bad" in listed
    nested = _describe_error_body('{"errors": {"summary": "required"}, "fieldErrors": {"x": "y"}}')
    assert "summary: required" in nested
    assert "x: y" in nested
    titled = _describe_error_body('{"message": "nope"}')
    assert "nope" in titled
    field_only = _describe_error_body('{"field": "summary"}')
    assert "summary" in field_only
    empty_obj = _describe_error_body("{}")
    assert empty_obj == "{}"


@pytest.mark.asyncio
@respx.mock
async def test_post_for_task_303_without_location_raises():
    respx.post(f"{BASE}/task").mock(return_value=httpx.Response(303))
    async with _client() as client:
        with pytest.raises(TransportError, match="without a Location header"):
            await client.post_for_task("/task", json={"a": 1})


@pytest.mark.asyncio
@respx.mock
async def test_post_for_task_303_follows_location_and_sync_json():
    respx.post(f"{BASE}/switch").mock(
        return_value=httpx.Response(303, headers={"Location": f"{BASE}/rest/api/3/task/9"})
    )
    respx.get(f"{BASE}/rest/api/3/task/9").mock(return_value=httpx.Response(200, json={"status": "COMPLETE"}))
    respx.post(f"{BASE}/sync").mock(return_value=httpx.Response(200, json={"ok": True}))
    respx.post(f"{BASE}/empty").mock(return_value=httpx.Response(204))
    async with _client() as client:
        assert await client.post_for_task("/switch", json={}) == {"status": "COMPLETE"}
        assert await client.post_for_task("/sync", json={}) == {"ok": True}
        assert await client.post_for_task("/empty", json={}) == {}


@pytest.mark.asyncio
@respx.mock
async def test_put_for_task_303_variants():
    respx.put(f"{BASE}/with-loc").mock(return_value=httpx.Response(303, headers={"Location": f"{BASE}/task/1"}))
    respx.get(f"{BASE}/task/1").mock(return_value=httpx.Response(200, json={"id": "1"}))
    respx.put(f"{BASE}/with-body").mock(return_value=httpx.Response(303, json={"embedded": True}))
    respx.put(f"{BASE}/bare-303").mock(return_value=httpx.Response(303))
    respx.put(f"{BASE}/sync-put").mock(return_value=httpx.Response(200, json={"done": True}))
    respx.put(f"{BASE}/list-put").mock(return_value=httpx.Response(200, json=[1, 2]))
    async with _client() as client:
        assert await client.put_for_task("/with-loc", json={}) == {"id": "1"}
        assert await client.put_for_task("/with-body", json={}) == {"embedded": True}
        with pytest.raises(TransportError, match="without a Location header or body"):
            await client.put_for_task("/bare-303", json={})
        assert await client.put_for_task("/sync-put", json={}) == {"done": True}
        assert await client.put_for_task("/list-put", json={}) == {}


@pytest.mark.asyncio
@respx.mock
async def test_delete_for_task_303_variants():
    respx.delete(f"{BASE}/with-loc").mock(return_value=httpx.Response(303, headers={"Location": f"{BASE}/task/2"}))
    respx.get(f"{BASE}/task/2").mock(return_value=httpx.Response(200, json={"id": "2"}))
    respx.delete(f"{BASE}/with-body").mock(return_value=httpx.Response(303, json={"embedded": True}))
    respx.delete(f"{BASE}/bare-303").mock(return_value=httpx.Response(303))
    respx.delete(f"{BASE}/sync-del").mock(return_value=httpx.Response(200, json={"gone": True}))
    respx.delete(f"{BASE}/empty-del").mock(return_value=httpx.Response(204))
    respx.delete(f"{BASE}/list-del").mock(return_value=httpx.Response(200, json=["x"]))
    async with _client() as client:
        assert await client.delete_for_task("/with-loc") == {"id": "2"}
        assert await client.delete_for_task("/with-body") == {"embedded": True}
        with pytest.raises(TransportError, match="without a Location header or body"):
            await client.delete_for_task("/bare-303")
        assert await client.delete_for_task("/sync-del") == {"gone": True}
        assert await client.delete_for_task("/empty-del") == {}
        assert await client.delete_for_task("/list-del") == {}


@pytest.mark.asyncio
@respx.mock
async def test_retry_after_http_date_negative_and_missing(monkeypatch: pytest.MonkeyPatch):
    slept: list[float] = []

    async def _sleep(delay: float) -> None:
        slept.append(delay)

    monkeypatch.setattr("stint.client.http._sleep", _sleep)
    monkeypatch.setattr("stint.client.http.random.uniform", lambda _a, _b: 0.0)
    respx.get(f"{BASE}/date").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"}),
            httpx.Response(200, json={"ok": True}),
        ]
    )
    respx.get(f"{BASE}/neg").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "-4"}),
            httpx.Response(200, json={"ok": True}),
        ]
    )
    respx.get(f"{BASE}/plain").mock(
        side_effect=[
            httpx.Response(429),
            httpx.Response(200, json={"ok": True}),
        ]
    )
    async with _client() as client:
        assert await client.get_json("/date") == {"ok": True}
        assert await client.get_json("/neg") == {"ok": True}
        assert await client.get_json("/plain") == {"ok": True}
    assert slept[0] == 0.0  # backoff_base 0 + jitter 0 after HTTP-date fallthrough
    assert slept[1] == 0.0  # negative Retry-After clamped to 0
    assert slept[2] == 0.0


@pytest.mark.asyncio
@respx.mock
async def test_unwrap_error_statuses_and_non_json_success():
    from stint.exceptions import AuthenticationError, BadRequestError, ConflictError, NotFoundError, PermissionError

    respx.get(f"{BASE}/401").mock(return_value=httpx.Response(401, json={"errorMessages": ["no"]}))
    respx.get(f"{BASE}/403").mock(return_value=httpx.Response(403, text=""))
    respx.get(f"{BASE}/404").mock(return_value=httpx.Response(404, text=""))
    respx.get(f"{BASE}/400").mock(return_value=httpx.Response(400, json={"errorMessages": ["bad"]}))
    respx.get(f"{BASE}/409").mock(return_value=httpx.Response(409, json={"errorMessages": ["conflict"]}))
    respx.get(f"{BASE}/422").mock(return_value=httpx.Response(422, json={"errorMessages": ["unmapped"]}))
    respx.get(f"{BASE}/429").mock(return_value=httpx.Response(429, json={"errorMessages": ["slow down"]}))
    respx.get(f"{BASE}/html").mock(return_value=httpx.Response(200, text="<html>portal</html>"))
    respx.get(f"{BASE}/bytes").mock(return_value=httpx.Response(200, content=b"abc"))
    respx.delete(f"{BASE}/gone").mock(return_value=httpx.Response(204))
    respx.post(f"{BASE}/files").mock(return_value=httpx.Response(200, json={"id": "att"}))
    async with _client(max_retries=0) as client:
        with pytest.raises(AuthenticationError):
            await client.get_json("/401")
        with pytest.raises(PermissionError):
            await client.get_json("/403")
        with pytest.raises(NotFoundError):
            await client.get_json("/404")
        with pytest.raises(BadRequestError) as bad:
            await client.get_json("/400")
        assert bad.value.status_code == 400
        assert "bad" in (bad.value.body or "")
        with pytest.raises(ConflictError) as conflict:
            await client.get_json("/409")
        assert conflict.value.status_code == 409
        assert "conflict" in (conflict.value.body or "")
        with pytest.raises(TransportError) as unmapped:
            await client.get_json("/422")
        assert unmapped.value.status_code == 422
        with pytest.raises(TransportError, match="Jira rate-limited the request") as limited:
            await client.get_json("/429")
        assert limited.value.status_code == 429
        with pytest.raises(TransportError, match="non-JSON"):
            await client.get_json("/html")
        assert await client.get_bytes("/bytes") == b"abc"
        await client.delete("/gone")
        assert await client.post_files("/files", files={"file": ("a.txt", b"x")}) == {"id": "att"}
    respx.delete(f"{BASE}/empty-delete").mock(return_value=httpx.Response(204))
    respx.delete(f"{BASE}/body-del").mock(return_value=httpx.Response(200, json={"results": []}))
    async with _client() as client:
        assert await client.delete_json("/empty-delete") is None
        assert await client.delete_json("/body-del") == {"results": []}


def test_close_sync_outside_and_inside_loop() -> None:
    client = _client()
    client.close_sync()
    # Inside a running loop close_sync is a no-op: the pool is left for the loop.
    import asyncio

    async def _inside() -> None:
        inner = _client()
        inner.close_sync()
        await inner.close()

    asyncio.run(_inside())
