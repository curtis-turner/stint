"""Retry backoff schedule and the suite-wide wait shortcuts."""

from __future__ import annotations

import httpx
import httpx2
import pytest
import respx

from stint.client.auth import APITokenAuth
from stint.client.http import JiraHTTPClient
from stint.dialects.jira.cloud import JiraCloudDialect
from stint.exceptions import TransportError
from stint.migrations import op

BASE = "https://acme.atlassian.net"


def test_associate_poll_delay_is_zeroed() -> None:
    """The autouse fixture drops the 2s task-poll wait for the whole suite."""
    assert op._ASSOCIATE_POLL_DELAY == 0


def _client() -> JiraHTTPClient:
    return JiraHTTPClient(
        BASE,
        auth=APITokenAuth(email="user@acme.com", token="api-tok"),
    )


@pytest.mark.asyncio
@respx.mock
async def test_http_status_retry_backoff_schedule(monkeypatch: pytest.MonkeyPatch) -> None:
    """429 without Retry-After sleeps 0.5s, then 1.0s, 2.0s, 4.0s, and 8.0s."""
    slept: list[float] = []

    async def _sleep(delay: float) -> None:
        slept.append(delay)

    monkeypatch.setattr("stint.client.http._sleep", _sleep)
    monkeypatch.setattr("stint.client.http.random.uniform", lambda _a, _b: 0.0)
    respx.get(f"{BASE}/plain").mock(
        side_effect=[
            httpx.Response(429),
            httpx.Response(429),
            httpx.Response(429),
            httpx.Response(429),
            httpx.Response(429),
            httpx.Response(200, json={"ok": True}),
        ]
    )
    async with _client() as client:
        assert await client.get_json("/plain") == {"ok": True}
    assert slept == [0.5, 1.0, 2.0, 4.0, 8.0]


@pytest.mark.asyncio
@respx.mock
async def test_http_transport_retry_backoff_schedule(monkeypatch: pytest.MonkeyPatch) -> None:
    """Transport retries use the same 0.5s / 1.0s / 2.0s / 4.0s / 8.0s schedule."""
    slept: list[float] = []

    async def _sleep(delay: float) -> None:
        slept.append(delay)

    monkeypatch.setattr("stint.client.http._sleep", _sleep)
    monkeypatch.setattr("stint.client.http.random.uniform", lambda _a, _b: 0.0)
    respx.get(f"{BASE}/plain").mock(side_effect=httpx2.ConnectError("connection refused"))
    async with _client() as client:
        with pytest.raises(TransportError):
            await client.get_json("/plain")
    assert slept == [0.5, 1.0, 2.0, 4.0, 8.0]


@pytest.mark.asyncio
@respx.mock
async def test_automation_create_retry_backoff_schedule(monkeypatch: pytest.MonkeyPatch) -> None:
    """Transient automation create failures sleep 2s, then 4s."""
    slept: list[float] = []

    async def _sleep(delay: float) -> None:
        slept.append(delay)

    monkeypatch.setattr("stint.dialects.jira.automation._sleep", _sleep)
    dialect = JiraCloudDialect(_client())
    dialect._cloud_id_cache = "cid"
    url = "https://api.atlassian.com/automation/public/jira/cid/rest/v1/rule"
    respx.post(url).mock(
        side_effect=[
            httpx.Response(400, json={"errorMessages": ["Failed to create rule"]}),
            httpx.Response(400, json={"errorMessages": ["Failed to create rule"]}),
            httpx.Response(200, json={"ruleUuid": "new-id"}),
        ]
    )
    try:
        assert await dialect.create_rule({"name": "R", "components": [{"type": "x"}]}) == "new-id"
    finally:
        await dialect.client.close()
    assert slept == [2.0, 4.0]
