"""Optional tenant-side advisory lock stored as a Jira issue-type property."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from stint.cli.main import main
from stint.client.auth import PATAuth
from stint.client.http import JiraHTTPClient
from stint.exceptions import ConfigurationError, TransportError
from stint.state.lock import StateLockError
from stint.state.tenant_lock import (
    PROPERTY_KEY,
    TenantLock,
    _holder_text,
    _token_of,
    choose_lock_issue_type_id,
    hold_apply_locks,
)

BASE = "https://jira.example.com"
ISSUE_TYPES = f"{BASE}/rest/api/3/issuetype"
LOCK_PATH = f"{BASE}/rest/api/3/issuetype/10000/properties/{PROPERTY_KEY}"


def _client() -> JiraHTTPClient:
    return JiraHTTPClient(BASE, auth=PATAuth(token="tok"))


def _issue_types(*rows: dict[str, Any]) -> list[dict[str, Any]]:
    return list(rows) or [{"id": "10000", "name": "Task"}]


def _stub_issue_types(mock: respx.MockRouter, payload: object | None = None) -> None:
    mock.get(ISSUE_TYPES).mock(
        return_value=httpx.Response(200, json=payload if payload is not None else _issue_types())
    )


@pytest.mark.asyncio
@respx.mock
async def test_tenant_lock_acquire_writes_and_release_deletes() -> None:
    store: dict[str, Any] = {}

    def put(request: httpx.Request) -> httpx.Response:
        store["value"] = request.content
        return httpx.Response(201, json={})

    def get(_request: httpx.Request) -> httpx.Response:
        if "value" not in store:
            return httpx.Response(404, json={"errorMessages": ["not found"]})
        return httpx.Response(200, json={"key": PROPERTY_KEY, "value": json.loads(store["value"])})

    def delete(_request: httpx.Request) -> httpx.Response:
        store.pop("value", None)
        return httpx.Response(204)

    _stub_issue_types(respx.mock)
    respx.put(LOCK_PATH).mock(side_effect=put)
    respx.get(LOCK_PATH).mock(side_effect=get)
    respx.delete(LOCK_PATH).mock(side_effect=delete)

    client = _client()
    try:
        async with TenantLock(client, env="prod") as held:
            assert held.issue_type_id == "10000"
            assert "value" in store
            body = json.loads(store["value"])
            assert body["env"] == "prod"
            assert body["token"]
        assert "value" not in store
    finally:
        await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_tenant_lock_refuses_when_held() -> None:
    _stub_issue_types(respx.mock)
    respx.get(LOCK_PATH).mock(
        return_value=httpx.Response(
            200,
            json={"key": PROPERTY_KEY, "value": {"hostname": "other", "pid": 9, "token": "abc"}},
        )
    )
    client = _client()
    try:
        with pytest.raises(StateLockError, match="tenant is locked by"):
            await TenantLock(client).acquire()
    finally:
        await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_tenant_lock_force_unlock_replaces_holder() -> None:
    store: dict[str, Any] = {"value": {"hostname": "other", "token": "old"}}

    def get(_request: httpx.Request) -> httpx.Response:
        if "value" not in store:
            return httpx.Response(404, json={})
        value = store["value"]
        return httpx.Response(200, json={"key": PROPERTY_KEY, "value": value})

    def put(request: httpx.Request) -> httpx.Response:

        store["value"] = json.loads(request.content)
        return httpx.Response(200, json={})

    def delete(_request: httpx.Request) -> httpx.Response:
        store.pop("value", None)
        return httpx.Response(204)

    _stub_issue_types(respx.mock)
    respx.get(LOCK_PATH).mock(side_effect=get)
    respx.put(LOCK_PATH).mock(side_effect=put)
    respx.delete(LOCK_PATH).mock(side_effect=delete)

    client = _client()
    try:
        async with TenantLock(client, force_unlock=True):
            assert store["value"]["token"] != "old"
        assert "value" not in store
    finally:
        await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_tenant_lock_loses_race_when_token_differs() -> None:
    reads = {"n": 0}

    def get(_request: httpx.Request) -> httpx.Response:
        reads["n"] += 1
        if reads["n"] == 1:
            return httpx.Response(404, json={})
        return httpx.Response(200, json={"key": PROPERTY_KEY, "value": {"token": "winner"}})

    _stub_issue_types(respx.mock)
    respx.get(LOCK_PATH).mock(side_effect=get)
    respx.put(LOCK_PATH).mock(return_value=httpx.Response(201, json={}))
    client = _client()
    try:
        with pytest.raises(StateLockError, match="race lost"):
            await TenantLock(client).acquire()
    finally:
        await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_tenant_lock_release_leaves_foreign_token() -> None:
    store: dict[str, Any] = {}

    def get(_request: httpx.Request) -> httpx.Response:
        if "value" not in store:
            return httpx.Response(404, json={})
        return httpx.Response(200, json={"key": PROPERTY_KEY, "value": store["value"]})

    def put(request: httpx.Request) -> httpx.Response:

        store["value"] = json.loads(request.content)
        return httpx.Response(201, json={})

    deleted = {"n": 0}

    def delete(_request: httpx.Request) -> httpx.Response:
        deleted["n"] += 1
        store.pop("value", None)
        return httpx.Response(204)

    _stub_issue_types(respx.mock)
    respx.get(LOCK_PATH).mock(side_effect=get)
    respx.put(LOCK_PATH).mock(side_effect=put)
    respx.delete(LOCK_PATH).mock(side_effect=delete)

    client = _client()
    lock = TenantLock(client)
    try:
        await lock.acquire()
        store["value"] = {"token": "someone-else"}
        await lock.release()
        assert deleted["n"] == 0
        assert store["value"]["token"] == "someone-else"
    finally:
        await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_tenant_lock_confirm_read_failure_releases() -> None:
    reads = {"n": 0}

    stored: dict[str, Any] = {}

    def get(_request: httpx.Request) -> httpx.Response:
        reads["n"] += 1
        if reads["n"] == 1:
            return httpx.Response(404, json={})
        if reads["n"] == 2:
            return httpx.Response(500, text="boom")
        return httpx.Response(200, json={"key": PROPERTY_KEY, "value": stored["value"]})

    deleted = {"n": 0}

    def delete(_request: httpx.Request) -> httpx.Response:
        deleted["n"] += 1
        return httpx.Response(204)

    _stub_issue_types(respx.mock)
    respx.get(LOCK_PATH).mock(side_effect=get)

    def put(request: httpx.Request) -> httpx.Response:
        stored["value"] = json.loads(request.content)
        return httpx.Response(201, json={})

    respx.put(LOCK_PATH).mock(side_effect=put)
    respx.delete(LOCK_PATH).mock(side_effect=delete)
    client = _client()
    try:
        with pytest.raises(TransportError, match="500"):
            await TenantLock(client).acquire()
        assert deleted["n"] == 1
    finally:
        await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_hold_apply_locks_without_tenant_skips_http(tmp_path: Path) -> None:
    state_path = tmp_path / "state.yaml"
    async with hold_apply_locks(state_path):
        assert (tmp_path / "state.yaml.lock").exists()
    assert not (tmp_path / "state.yaml.lock").exists()


@pytest.mark.asyncio
async def test_hold_apply_locks_tenant_requires_client(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="--tenant-lock"):
        async with hold_apply_locks(tmp_path / "state.yaml", tenant_lock=True):
            pass
    assert not (tmp_path / "state.yaml.lock").exists()


@pytest.mark.asyncio
@respx.mock
async def test_hold_apply_locks_releases_local_when_tenant_fails(tmp_path: Path) -> None:
    _stub_issue_types(respx.mock)
    respx.get(LOCK_PATH).mock(return_value=httpx.Response(200, json={"key": PROPERTY_KEY, "value": {"token": "held"}}))
    client = _client()
    try:
        with pytest.raises(StateLockError, match="tenant is locked"):
            async with hold_apply_locks(tmp_path / "state.yaml", tenant_lock=True, client=client):
                pass
        assert not (tmp_path / "state.yaml.lock").exists()
    finally:
        await client.close()


def test_choose_lock_issue_type_prefers_lowest_global_id() -> None:
    chosen = choose_lock_issue_type_id(
        [
            {"id": "10002", "name": "Story"},
            {"id": "9", "name": "Scoped", "scope": {"type": "PROJECT"}},
            {"id": "10000", "name": "Task", "scope": {"type": "GLOBAL"}},
            {"id": "10001", "name": "Bug", "scope": "weird"},
            "skip",
            {"name": "no-id"},
        ]
    )
    assert chosen == "10000"


def test_choose_lock_issue_type_falls_back_when_none_are_global() -> None:
    assert choose_lock_issue_type_id([{"id": "20", "scope": {"type": "PROJECT"}}]) == "20"


def test_choose_lock_issue_type_rejects_bad_payloads() -> None:
    with pytest.raises(StateLockError, match="non-list"):
        choose_lock_issue_type_id({"id": "1"})
    with pytest.raises(StateLockError, match="at least one"):
        choose_lock_issue_type_id([])


def test_choose_lock_issue_type_non_numeric_ids_sort_last() -> None:
    assert choose_lock_issue_type_id([{"id": "abc"}, {"id": "3"}]) == "3"


def test_holder_text_and_token_helpers() -> None:
    assert "hostname=h" in _holder_text({"hostname": "h", "pid": 1})
    assert _holder_text({"other": 1}) == "{'other': 1}"
    assert _holder_text(None) == "(empty tenant lock)"
    assert _holder_text("raw") == "raw"
    assert _token_of({"token": "abc"}) == "abc"
    assert _token_of({"token": ""}) is None
    assert _token_of("nope") is None


@pytest.mark.asyncio
@respx.mock
async def test_read_property_accepts_bare_payload_and_delete_404() -> None:
    _stub_issue_types(respx.mock)
    reads = {"n": 0}

    def get(_request: httpx.Request) -> httpx.Response:
        reads["n"] += 1
        if reads["n"] == 1:
            return httpx.Response(404, json={})
        return httpx.Response(200, json={"token": "bare"})

    respx.get(LOCK_PATH).mock(side_effect=get)
    respx.put(LOCK_PATH).mock(return_value=httpx.Response(201, json={}))
    respx.delete(LOCK_PATH).mock(return_value=httpx.Response(404, json={}))
    client = _client()
    lock = TenantLock(client)
    try:
        # First GET 404 (free). After PUT, confirm GET returns a bare object
        # without a matching token, so acquire loses the race.
        with pytest.raises(StateLockError, match="race lost"):
            await lock.acquire()
        lock.issue_type_id = "10000"
        lock._token = "bare"
        await lock.release()
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_release_without_acquire_is_noop() -> None:
    client = _client()
    try:
        await TenantLock(client).release()
    finally:
        await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_release_treats_missing_property_as_done() -> None:
    respx.get(LOCK_PATH).mock(return_value=httpx.Response(404, json={}))
    client = _client()
    lock = TenantLock(client)
    lock.issue_type_id = "10000"
    lock._token = "abc"
    try:
        await lock.release()
    finally:
        await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_force_unlock_delete_404_is_fine() -> None:
    store: dict[str, Any] = {}

    def get(_request: httpx.Request) -> httpx.Response:
        if "value" not in store:
            return httpx.Response(404, json={})
        return httpx.Response(200, json={"key": PROPERTY_KEY, "value": store["value"]})

    def put(request: httpx.Request) -> httpx.Response:

        store["value"] = json.loads(request.content)
        return httpx.Response(201, json={})

    def delete(_request: httpx.Request) -> httpx.Response:
        if "value" not in store:
            return httpx.Response(404, json={})
        store.pop("value", None)
        return httpx.Response(204)

    _stub_issue_types(respx.mock)
    respx.get(LOCK_PATH).mock(side_effect=get)
    respx.put(LOCK_PATH).mock(side_effect=put)
    respx.delete(LOCK_PATH).mock(side_effect=delete)
    client = _client()
    try:
        async with TenantLock(client, force_unlock=True):
            assert "value" in store
    finally:
        await client.close()


def test_cli_lock_commands_advertise_tenant_lock(capsys: pytest.CaptureFixture[str]) -> None:
    for command in ("upgrade", "downgrade", "stamp", "apply"):
        rc = main([command, "--help"])
        assert rc == 0
        assert "--tenant-lock" in capsys.readouterr().out


@respx.mock
def test_cli_upgrade_tenant_lock_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    store: dict[str, Any] = {}

    def get(_request: httpx.Request) -> httpx.Response:
        if "value" not in store:
            return httpx.Response(404, json={})
        return httpx.Response(200, json={"key": PROPERTY_KEY, "value": store["value"]})

    def put(request: httpx.Request) -> httpx.Response:

        store["value"] = json.loads(request.content)
        return httpx.Response(201, json={})

    def delete(_request: httpx.Request) -> httpx.Response:
        store.pop("value", None)
        return httpx.Response(204)

    _stub_issue_types(respx.mock)
    respx.get(LOCK_PATH).mock(side_effect=get)
    respx.put(LOCK_PATH).mock(side_effect=put)
    respx.delete(LOCK_PATH).mock(side_effect=delete)
    monkeypatch.setenv("STINT_TOKEN", "tok")
    mig_dir = tmp_path / "migrations"
    mig_dir.mkdir()
    (mig_dir / "a.py").write_text(
        "revision = 'r1'\ndown_revision = None\nasync def upgrade(): pass\nasync def downgrade(): pass\n",
        encoding="utf-8",
    )
    rc = main(
        [
            "upgrade",
            "--migrations-dir",
            str(mig_dir),
            "--state",
            str(tmp_path / "state.yaml"),
            "--env",
            "dev",
            "--url",
            f"jira_cloud+{BASE}",
            "--auth",
            "pat",
            "--tenant-lock",
        ]
    )
    assert rc == 0
    assert "value" not in store
    assert "applied" in capsys.readouterr().out


@respx.mock
def test_cli_upgrade_tenant_lock_held_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_issue_types(respx.mock)
    respx.get(LOCK_PATH).mock(
        return_value=httpx.Response(200, json={"key": PROPERTY_KEY, "value": {"token": "held", "hostname": "ci"}})
    )
    monkeypatch.setenv("STINT_TOKEN", "tok")
    mig_dir = tmp_path / "migrations"
    mig_dir.mkdir()
    (mig_dir / "a.py").write_text(
        "revision = 'r1'\ndown_revision = None\nasync def upgrade(): pass\nasync def downgrade(): pass\n",
        encoding="utf-8",
    )
    rc = main(
        [
            "upgrade",
            "--migrations-dir",
            str(mig_dir),
            "--state",
            str(tmp_path / "state.yaml"),
            "--env",
            "dev",
            "--url",
            f"jira_cloud+{BASE}",
            "--auth",
            "pat",
            "--tenant-lock",
        ]
    )
    assert rc == 1
    assert not (tmp_path / "state.yaml.lock").exists()
