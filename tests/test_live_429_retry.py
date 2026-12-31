"""Offline checks for the live suite's bounded 429 retry."""

from __future__ import annotations

import subprocess
from types import SimpleNamespace

import httpx
import pytest
import respx

from stint.client.auth import APITokenAuth
from stint.client.http import RETRY_AFTER_CAP_SECONDS, JiraHTTPClient
from stint.exceptions import NotFoundError, PermissionError, TransportError
from tests.integration.capabilities import _can_manage_rules, _can_read
from tests.integration.credentials import JiraCredentials
from tests.integration.retry import (
    LIVE_429_RETRIES,
    cli_output_is_rate_limited,
    install_live_429_retry,
    retry_after_delay,
)
from tests.integration.throwaway import run_stint

BASE = "https://acme.atlassian.net"


def _engine_with_client(*, max_retries: int = 0) -> SimpleNamespace:
    client = JiraHTTPClient(
        BASE,
        auth=APITokenAuth(email="user@acme.com", token="api-tok"),
        max_retries=max_retries,
        backoff_base=0.0,
    )
    engine = SimpleNamespace(client=client)
    install_live_429_retry(engine)
    return engine


def test_cli_output_detects_rate_limit_wording() -> None:
    assert cli_output_is_rate_limited("ERROR: Jira rate-limited the request (429 from /x)")
    assert cli_output_is_rate_limited("429 Too Many Requests")
    assert cli_output_is_rate_limited("429 The request has been rate limited")
    assert not cli_output_is_rate_limited("ERROR: 403 from /permissionscheme")
    assert not cli_output_is_rate_limited("all good")


def test_retry_after_delay_honors_header_and_cap() -> None:
    capped = httpx.Response(429, headers={"Retry-After": "3600"})
    assert retry_after_delay(capped, 0) == RETRY_AFTER_CAP_SECONDS
    zero = httpx.Response(429, headers={"Retry-After": "-3"})
    assert retry_after_delay(zero, 0) == 0.0
    dated = httpx.Response(429, headers={"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"})
    assert retry_after_delay(dated, 0) == 1.0
    plain = httpx.Response(429)
    assert retry_after_delay(plain, 1) == 2.0


@pytest.mark.asyncio
@respx.mock
async def test_live_client_retries_a_remaining_429_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    slept: list[float] = []

    async def _sleep(delay: float) -> None:
        slept.append(delay)

    monkeypatch.setattr("tests.integration.retry._sleep", _sleep)
    respx.get(f"{BASE}/plain").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "0"}),
            httpx.Response(200, json={"ok": True}),
        ]
    )
    engine = _engine_with_client(max_retries=0)
    try:
        assert await engine.client.get_json("/plain") == {"ok": True}
        install_live_429_retry(engine)
    finally:
        await engine.client.close()
    assert respx.calls.call_count == 2
    assert slept == [0.0]


@pytest.mark.asyncio
@respx.mock
async def test_live_client_gives_up_after_the_small_bound() -> None:
    respx.get(f"{BASE}/plain").mock(return_value=httpx.Response(429, headers={"Retry-After": "0"}))
    engine = _engine_with_client(max_retries=0)
    try:
        with pytest.raises(TransportError, match="Jira rate-limited the request") as exc_info:
            await engine.client.get_json("/plain")
        assert exc_info.value.status_code == 429
    finally:
        await engine.client.close()
    # Client bound is 0 here, so only the live-suite extra retries remain:
    # original + LIVE_429_RETRIES.
    assert respx.calls.call_count == LIVE_429_RETRIES + 1


@pytest.mark.asyncio
@respx.mock
async def test_live_client_does_not_retry_other_errors() -> None:
    respx.get(f"{BASE}/plain").mock(return_value=httpx.Response(404))
    engine = _engine_with_client(max_retries=0)
    try:
        with pytest.raises(NotFoundError):
            await engine.client.get_json("/plain")
    finally:
        await engine.client.close()
    assert respx.calls.call_count == 1


def test_run_stint_retries_a_cli_429_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"n": 0}
    slept: list[float] = []

    def _run(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls["n"] += 1
        if calls["n"] == 1:
            return subprocess.CompletedProcess(
                args=["stint"],
                returncode=1,
                stdout="",
                stderr="ERROR: Jira rate-limited the request (429 from /rest/api/3/role)\n",
            )
        return subprocess.CompletedProcess(args=["stint"], returncode=0, stdout="ok\n", stderr="")

    monkeypatch.setattr("tests.integration.throwaway.subprocess.run", _run)
    monkeypatch.setattr("tests.integration.throwaway.cli_sleep", slept.append)
    creds = JiraCredentials(url="https://example.atlassian.net", email="bot@example.com", token="secret-token")
    completed = run_stint(["current"], credentials=creds)
    assert completed.returncode == 0
    assert calls["n"] == 2
    assert slept == [2.0]


def test_run_stint_raises_after_cli_429_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    def _run(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=["stint"],
            returncode=1,
            stdout="",
            stderr="ERROR: Jira rate-limited the request (429 from /rest/api/3/role)\n",
        )

    monkeypatch.setattr("tests.integration.throwaway.subprocess.run", _run)
    monkeypatch.setattr("tests.integration.throwaway.cli_sleep", lambda _delay: None)
    creds = JiraCredentials(url="https://example.atlassian.net", email="bot@example.com", token="secret-token")
    with pytest.raises(AssertionError, match="Jira rate-limited the request"):
        run_stint(["upgrade"], credentials=creds, check=False)


def test_run_stint_does_not_retry_other_cli_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"n": 0}

    def _run(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls["n"] += 1
        return subprocess.CompletedProcess(
            args=["stint"],
            returncode=1,
            stdout="",
            stderr="ERROR: 403 from /permissionscheme\n",
        )

    monkeypatch.setattr("tests.integration.throwaway.subprocess.run", _run)
    creds = JiraCredentials(url="https://example.atlassian.net", email="bot@example.com", token="secret-token")
    completed = run_stint(["upgrade"], credentials=creds, check=False)
    assert completed.returncode == 1
    assert calls["n"] == 1


@pytest.mark.asyncio
async def test_feature_probes_reraise_a_remaining_429() -> None:
    class _Client:
        async def get_json(self, _path: str) -> None:
            raise TransportError("Jira rate-limited the request", status_code=429)

    class _Dialect:
        async def probe_rule_management(self) -> None:
            raise TransportError("Jira rate-limited the request", status_code=429)

    engine = SimpleNamespace(client=_Client(), dialect=_Dialect())
    with pytest.raises(TransportError, match="rate-limited"):
        await _can_read(engine, "/rest/api/3/role")
    with pytest.raises(TransportError, match="rate-limited"):
        await _can_manage_rules(engine)


@pytest.mark.asyncio
async def test_feature_probes_still_treat_other_errors_as_unavailable() -> None:
    class _Denied:
        async def get_json(self, _path: str) -> None:
            raise PermissionError("no")

    class _Broken:
        async def get_json(self, _path: str) -> None:
            raise TransportError("boom", status_code=503)

        async def probe_rule_management(self) -> None:
            raise TransportError("boom", status_code=503)

    class _Ok:
        async def get_json(self, _path: str) -> dict[str, bool]:
            return {"ok": True}

        async def probe_rule_management(self) -> None:
            return None

    denied = SimpleNamespace(client=_Denied(), dialect=_Broken())
    broken = SimpleNamespace(client=_Broken(), dialect=_Broken())
    ok = SimpleNamespace(client=_Ok(), dialect=_Ok())
    assert await _can_read(denied, "/rest/api/3/role") is False
    assert await _can_read(broken, "/rest/api/3/role") is False
    assert await _can_read(ok, "/rest/api/3/role") is True
    assert await _can_manage_rules(broken) is False
    assert await _can_manage_rules(ok) is True
    missing = SimpleNamespace(dialect=SimpleNamespace())
    assert await _can_manage_rules(missing) is False
    denied_rules = SimpleNamespace(
        dialect=SimpleNamespace(probe_rule_management=_raise_permission),
    )
    assert await _can_manage_rules(denied_rules) is False


async def _raise_permission() -> None:
    raise PermissionError("no")
