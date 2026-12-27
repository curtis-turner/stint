"""Phase 2 item 6: shared helpers for deletes, bodies, roles, and lockout facts."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import respx

from stint.client.auth import APITokenAuth
from stint.client.http import JiraHTTPClient
from stint.dialects.jira.cloud import JiraCloudDialect
from stint.dialects.jira.cloud._helpers import _body
from stint.exceptions import NotFoundError
from stint.lockout import AccountFacts
from stint.migrations.op._helpers import _delete_tracked

BASE = "https://acme.atlassian.net"
ROOT = f"{BASE}/rest/api/3"


def _dialect() -> JiraCloudDialect:
    client = JiraHTTPClient(BASE, APITokenAuth("bot@acme.com", "tok"))
    return JiraCloudDialect(client)


async def _close(dialect: JiraCloudDialect) -> None:
    await dialect.client.close()


def test_body_drops_none_values():
    assert _body(name="N", description=None, leadAccountId="a") == {"name": "N", "leadAccountId": "a"}
    assert _body(name=None, description=None) == {}


@pytest.mark.asyncio
async def test_delete_tracked_skips_missing_alias_and_tolerates_404():
    table = {"keep": SimpleNamespace(id="1")}
    persisted = {"n": 0}

    def persist() -> None:
        persisted["n"] += 1

    await _delete_tracked(table, "gone", persist, AsyncMock())
    assert persisted["n"] == 0
    assert "keep" in table

    async def missing(_mapping: object) -> None:
        raise NotFoundError("gone")

    await _delete_tracked(table, "keep", persist, missing)
    assert table == {}
    assert persisted["n"] == 1


@pytest.mark.asyncio
async def test_delete_tracked_raises_when_404_is_not_tolerated():
    table = {"keep": SimpleNamespace(id="1")}

    async def missing(_mapping: object) -> None:
        raise NotFoundError("gone")

    with pytest.raises(NotFoundError):
        await _delete_tracked(table, "keep", lambda: None, missing, tolerate_404=False)
    assert "keep" in table


@pytest.mark.asyncio
async def test_account_facts_load_reads_id_and_groups():
    dialect = SimpleNamespace(
        my_account_id=AsyncMock(return_value="acct-1"),
        user_groups=AsyncMock(return_value=frozenset({"devs"})),
    )
    facts = await AccountFacts.load(dialect)
    assert facts.account_id == "acct-1"
    assert facts.groups == frozenset({"devs"})
    dialect.user_groups.assert_awaited_once_with("acct-1")


@pytest.mark.asyncio
@respx.mock
async def test_project_and_global_role_maps_are_cached_and_casefolded():
    dialect = _dialect()
    try:
        roles = respx.get(f"{ROOT}/project/1/role").mock(
            return_value=httpx.Response(200, json={"Developers": f"{ROOT}/project/1/role/10"})
        )
        assert await dialect.get_project_roles("1") == {"Developers": "10"}
        assert await dialect.resolve_project_role_id("1", "developers") == "10"
        assert roles.call_count == 1

        global_roles = respx.get(f"{ROOT}/role").mock(
            return_value=httpx.Response(200, json=[{"name": "Admins", "id": "7"}])
        )
        assert await dialect.get_global_role_id("admins") == "7"
        assert await dialect.global_project_role_ids() == {"Admins": "7"}
        assert global_roles.call_count == 1
    finally:
        await _close(dialect)


@pytest.mark.asyncio
async def test_v1_or_v2_routes_on_the_probed_api():
    dialect = _dialect()
    try:
        dialect._field_config_api_cache = dialect.FIELD_CONFIG_API_V1
        assert await dialect._v1_or_v2(AsyncMock(return_value="v1"), AsyncMock(return_value="v2")) == "v1"
        dialect._field_config_api_cache = dialect.FIELD_CONFIG_API_V2
        assert await dialect._v1_or_v2(AsyncMock(return_value="v1"), AsyncMock(return_value="v2")) == "v2"
    finally:
        await _close(dialect)
