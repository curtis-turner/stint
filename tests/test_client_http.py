"""JiraHTTPClient concurrency limiter.

Whole-tenant reflect fans out per-entity reads with asyncio.gather; the
client's semaphore is what bounds in-flight requests (and therefore 429
pressure) regardless of how wide the fan-out is. These tests pin the cap
and the env override.
"""

import asyncio

import httpx
import pytest
import respx

from stint import APITokenAuth
from stint.client.http import JiraHTTPClient, _default_max_concurrency

BASE = "https://acme.atlassian.net"


def _client(max_concurrency: int | None) -> JiraHTTPClient:
    return JiraHTTPClient(
        BASE,
        auth=APITokenAuth(email="user@acme.com", token="api-tok"),
        max_concurrency=max_concurrency,
    )


async def _fire(client: JiraHTTPClient, count: int) -> tuple[int, int]:
    """Run `count` concurrent GETs against a tracking mock; return
    (completed, peak in-flight)."""
    state = {"in_flight": 0, "peak": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        state["in_flight"] += 1
        state["peak"] = max(state["peak"], state["in_flight"])
        await asyncio.sleep(0.02)
        state["in_flight"] -= 1
        return httpx.Response(200, json={"ok": True})

    with respx.mock(assert_all_called=False) as mock:
        mock.get(path__startswith="/rest/api/3/").mock(side_effect=handler)
        results = await asyncio.gather(*(client.get_json(f"/rest/api/3/thing/{i}") for i in range(count)))
    assert all(r == {"ok": True} for r in results)
    return len(results), state["peak"]


@pytest.mark.asyncio
async def test_limiter_caps_in_flight_requests():
    async with _client(max_concurrency=3) as client:
        completed, peak = await _fire(client, 12)
    assert completed == 12
    # The fan-out is 12-wide; the semaphore must hold in-flight at the cap.
    assert peak == 3


@pytest.mark.asyncio
async def test_limiter_never_below_caller_width_when_requests_finish():
    async with _client(max_concurrency=8) as client:
        completed, peak = await _fire(client, 4)
    assert completed == 4
    # Fewer calls than the cap: no artificial serialization.
    assert peak == 4


def test_default_max_concurrency_env_override(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("STINT_HTTP_MAX_CONCURRENCY", raising=False)
    assert _default_max_concurrency() == 8
    monkeypatch.setenv("STINT_HTTP_MAX_CONCURRENCY", "16")
    assert _default_max_concurrency() == 16
    # Garbage and nonsense fall back to the default — an env typo must
    # not take down a startup check.
    monkeypatch.setenv("STINT_HTTP_MAX_CONCURRENCY", "abc")
    assert _default_max_concurrency() == 8
    monkeypatch.setenv("STINT_HTTP_MAX_CONCURRENCY", "0")
    assert _default_max_concurrency() == 8
