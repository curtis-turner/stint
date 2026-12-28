"""Offline coverage for remaining automation mixin and common dialect helpers."""

from __future__ import annotations

import uuid
import warnings
from collections.abc import AsyncIterator

import httpx
import pytest
import respx

from stint.client.auth import APITokenAuth
from stint.client.http import JiraHTTPClient
from stint.dialects.jira import common
from stint.dialects.jira.automation import (
    _next_cursor,
    complete_rule_payload,
    mint_rule_uuid,
)
from stint.dialects.jira.cloud import JiraCloudDialect
from stint.exceptions import PermissionError, ReflectionError, TransportError

BASE = "https://jira.example.com"
ROOT = f"{BASE}/rest/api/3"
TEST_PATH = "/rest/api/3/widgets"


def _client() -> JiraHTTPClient:
    return JiraHTTPClient(BASE, auth=APITokenAuth(email="you@example.com", token="tok"), backoff_base=0.0)


def _dialect() -> JiraCloudDialect:
    return JiraCloudDialect(_client())


def _paginated(values: list, *, start_at: int = 0, is_last: bool = True) -> dict:
    return {"values": values, "isLast": is_last, "startAt": start_at, "maxResults": len(values)}


async def _collect(async_iter: AsyncIterator[dict]) -> list[dict]:
    out: list[dict] = []
    async for item in async_iter:
        out.append(item)
    return out


# ── common.paginate leftover branches ────────────────────────────────
@pytest.mark.asyncio
@respx.mock
async def test_paginate_unparsable_echo_is_treated_as_aligned():
    respx.get(f"{BASE}{TEST_PATH}").mock(
        return_value=httpx.Response(200, json={"values": [{"id": "a"}], "isLast": True, "startAt": "nope"})
    )
    items = await _collect(common.paginate(_client(), TEST_PATH))
    assert [i["id"] for i in items] == ["a"]


@pytest.mark.asyncio
@respx.mock
async def test_paginate_echo_mismatch_recovers_to_requested_start():
    """A transient ahead-echo that refetches in sync takes the 202->210 branch."""
    respx.get(f"{BASE}{TEST_PATH}").mock(
        side_effect=[
            httpx.Response(200, json={"values": [{"id": "a"}], "isLast": True, "startAt": 50}),
            httpx.Response(200, json={"values": [{"id": "a"}], "isLast": True, "startAt": 0}),
        ]
    )
    items = await _collect(common.paginate(_client(), TEST_PATH))
    assert [i["id"] for i in items] == ["a"]


@pytest.mark.asyncio
@respx.mock
async def test_paginate_second_persistent_echo_mismatch_skips_repeat_warning():
    """After the first cursor warning, a later ahead-echo aligns without warning again."""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        # First page + two refetches: persistent echo 1 while startAt=0.
        if calls["n"] <= 3:
            return httpx.Response(200, json={"values": [{"id": "a"}], "isLast": False, "startAt": 1, "maxResults": 1})
        # Second page + two refetches: persistent echo 3 while aligned start is 2.
        return httpx.Response(200, json={"values": [{"id": "b"}], "isLast": True, "startAt": 3, "maxResults": 1})

    respx.get(f"{BASE}{TEST_PATH}").mock(side_effect=handler)
    with pytest.warns(UserWarning, match="echoes startAt"):
        items = await _collect(common.paginate(_client(), TEST_PATH, page_size=1))
    assert [i["id"] for i in items] == ["a", "b"]


@pytest.mark.asyncio
@respx.mock
async def test_paginate_echo_mismatch_refetch_with_extra_params_and_bad_shape():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(200, json={"values": [{"id": "a"}], "isLast": False, "startAt": 50})
        if calls["n"] == 2:
            return httpx.Response(200, json={"unexpected": True})
        return httpx.Response(200, json=_paginated([{"id": "a"}], is_last=True))

    respx.get(f"{BASE}{TEST_PATH}").mock(side_effect=handler)
    # Refetch returning a non-envelope breaks out of the mismatch loop; the
    # current page then yields whatever ``values`` it can (none) and stops.
    items = await _collect(common.paginate(_client(), TEST_PATH, extra_params={"q": "x"}))
    assert items == []


@pytest.mark.asyncio
@respx.mock
async def test_paginate_echo_mismatch_unparsable_refetch_echo():
    respx.get(f"{BASE}{TEST_PATH}").mock(
        side_effect=[
            httpx.Response(200, json={"values": [{"id": "a"}], "isLast": True, "startAt": 50}),
            httpx.Response(200, json={"values": [{"id": "a"}], "isLast": True, "startAt": "bad"}),
        ]
    )
    items = await _collect(common.paginate(_client(), TEST_PATH))
    assert [i["id"] for i in items] == ["a"]


@pytest.mark.asyncio
@respx.mock
async def test_paginate_echo_ahead_then_refetch_aligns_without_warning():
    """After refetches the echo equals start, so the ahead-mismatch branch is skipped."""
    respx.get(f"{BASE}{TEST_PATH}").mock(
        side_effect=[
            httpx.Response(200, json={"values": [{"id": "a"}], "isLast": True, "startAt": 50}),
            httpx.Response(200, json={"values": [{"id": "a"}], "isLast": True, "startAt": 0}),
        ]
    )
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        items = await _collect(common.paginate(_client(), TEST_PATH))
    assert [i["id"] for i in items] == ["a"]


@pytest.mark.asyncio
@respx.mock
async def test_paginate_self_referential_cursor_recovers_with_unparsable_start():
    cursor = f"{BASE}{TEST_PATH}?startAt=50"
    respx.get(f"{BASE}{TEST_PATH}").mock(
        side_effect=[
            httpx.Response(
                200,
                json={"values": [{"id": "a"}], "startAt": 0, "nextPage": cursor, "isLast": False},
            ),
            # follow cursor: repeats itself
            httpx.Response(
                200,
                json={"values": [{"id": "a"}], "startAt": 50, "nextPage": cursor, "isLast": False},
            ),
            # recovery refetch: different nextPage, unparsable startAt
            httpx.Response(
                200,
                json={"values": [{"id": "b"}], "startAt": "x", "isLast": True},
            ),
        ]
    )
    # After the first page, next_url is followed; that response's nextPage
    # equals the seen cursor, triggering recovery refetches.
    items = await _collect(common.paginate(_client(), TEST_PATH))
    assert "a" in [i["id"] for i in items]


@pytest.mark.asyncio
@respx.mock
async def test_paginate_max_pages_raises(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(common, "_MAX_PAGES", 1)
    respx.get(f"{BASE}{TEST_PATH}").mock(
        return_value=httpx.Response(200, json={"values": [{"id": "a"}], "startAt": 0, "isLast": False, "maxResults": 1})
    )
    with pytest.raises(ReflectionError, match="exceeded"):
        await _collect(common.paginate(_client(), TEST_PATH, page_size=1))


@pytest.mark.asyncio
@respx.mock
async def test_paginate_empty_values_terminates():
    respx.get(f"{BASE}{TEST_PATH}").mock(
        return_value=httpx.Response(200, json={"values": [], "startAt": 0, "isLast": False})
    )
    assert await _collect(common.paginate(_client(), TEST_PATH)) == []


def test_parse_field_options_skips_incomplete_and_orphans():
    parents, children = common.parse_field_options(
        [
            {"value": "", "id": "1"},
            {"value": "A", "id": ""},
            {"value": "Parent", "id": "10"},
            {"value": "Child", "id": "11", "optionId": "10"},
            {"value": "Orphan", "id": "12", "optionId": "99"},
            {"name": "Named", "id": "13"},
        ]
    )
    assert parents["Parent"] == "10"
    assert parents["Named"] == "13"
    assert children["Parent"]["Child"] == "11"
    assert "Orphan" not in children.get("Parent", {})


def test_parse_screen_scheme_ref_shapes():
    snap = common.parse_screen_scheme(
        {
            "id": 1,
            "name": "S",
            "screens": {
                "default": None,
                "create": {"id": 9},
                "edit": {"name": "no-id"},
                "view": 8,
                "empty": None,
            },
        }
    )
    assert snap.mappings == {"create": "9", "view": "8"}


def test_parse_role_actors_skips_unknown_and_non_dict():
    actors = common.parse_role_actors(
        [  # ty: ignore[invalid-argument-type]
            "skip",
            {"type": "user", "actorUser": {"accountId": "abc"}, "displayName": "Ada", "id": 1},
            {"type": "group", "actorGroup": {"name": "devs"}, "id": 2},
            {"type": "user", "displayName": "NoId"},  # user type, empty accountId still emitted
            {"actorUser": {"accountId": "z"}},
            {"actorGroup": {"name": "ops"}},
            {"type": "sd-customer", "displayName": "portal"},
        ]
    )
    types = {a.type for a in actors}
    assert "user" in types
    assert "group" in types
    assert all(a.name != "portal" for a in actors)


def test_parse_permission_scheme_and_grants():
    with pytest.raises(ReflectionError, match="no 'id'"):
        common.parse_permission_scheme({"name": "x"})
    scheme = common.parse_permission_scheme(
        {
            "id": 7,
            "name": "P",
            "permissions": ["skip", {"id": 1, "permission": "BROWSE", "holder": {"type": "group", "value": "devs"}}],
        }
    )
    assert scheme.grants[0].holder_parameter == "devs"


def test_parse_issue_security_scheme_levels_and_errors():
    with pytest.raises(ReflectionError, match="no 'id'"):
        common.parse_issue_security_scheme({"name": "x"})
    with pytest.raises(ReflectionError, match="non-object level"):
        common.parse_issue_security_scheme({"id": 1, "levels": ["bad"]})
    with pytest.raises(ReflectionError, match="non-object member"):
        common.parse_issue_security_scheme({"id": 1, "levels": [{"id": 2, "members": ["bad"]}]})
    parsed = common.parse_issue_security_scheme(
        {
            "id": 1,
            "name": "Sec",
            "defaultSecurityLevelId": 9,
            "levels": [
                {
                    "id": 2,
                    "name": "L",
                    "members": [{"id": 3, "holder": {"type": "group", "name": "devs"}}],
                }
            ],
        }
    )
    assert parsed.levels[0].members[0].parameter == "devs"
    assert parsed.default_security_level_id == "9"


def test_parse_workflow_skips_bad_entries_and_unknown_status_refs():
    statuses = common.parse_workflow_status_map(
        ["skip", {"id": "1", "name": "Todo", "statusCategory": "TODO"}]  # ty: ignore[invalid-argument-type]
    )
    assert "1" in statuses
    wf = common.parse_workflow(
        {
            "id": "w",
            "name": "WF",
            "statuses": ["skip", {"statusReference": "missing"}, {"statusReference": "1", "properties": {}}],
            "transitions": [
                "skip",
                {
                    "id": "t",
                    "name": "Go",
                    "type": "DIRECTED",
                    "links": ["skip", {"fromStatusReference": "1"}, {"fromStatusReference": "missing"}],
                    "toStatusReference": "missing",
                    "validators": ["skip", {"rule": "v"}],
                    "actions": ["skip", {"rule": "a"}],
                    "conditions": "not-a-dict",
                    "transitionScreen": {},
                },
            ],
            "scope": {"type": "PROJECT", "project": {"id": "100"}},
            "version": {"id": "v", "versionNumber": 0},
        },
        statuses,
    )
    assert wf.transitions[0].to_status == "missing"
    assert wf.scope.startswith("PROJECT:")


def test_is_select_style_and_custom_field_and_issuetype():
    assert common.is_select_style("com.atlassian:select")
    assert not common.is_custom_field({"id": "summary"})
    cf = common.parse_custom_field({"id": "customfield_1", "schema": {"type": "string"}})
    assert cf.type_id == "string"
    it = common.parse_issuetype({"id": "1", "scope": {"type": "PROJECT"}})
    assert it.project_scoped is True
    proj = common.parse_project({"id": "1", "lead": {"displayName": "Ada"}})
    assert proj.lead == "Ada"
    assert common.parse_screen_header({"id": 1}).id == "1"
    tab = common.parse_screen_tab({"id": 2}, [{"id": "summary"}, {}])
    assert tab.fields == ("summary",)
    assert common.parse_itss_header({"id": 3}).id == "3"
    mapping = common.parse_itss_mapping({})
    assert mapping.issuetype_id == "default"
    assert common.parse_field_configuration_header({"id": 4, "description": None}).description == ""
    item = common.parse_field_configuration_item({"id": "summary", "required": True, "hidden": True})
    assert item.required
    assert item.hidden
    scheme_item = common.parse_field_scheme_field(
        {"fieldId": "summary", "parameters": {"isRequired": False}, "workTypeParameters": [{"isRequired": True}]}
    )
    assert scheme_item.required is True
    assert common.parse_fcs_header({"id": 5, "description": None}).description == ""
    fcs_map = common.parse_fcs_mapping({})
    assert fcs_map.issuetype_id == "default"
    name, rid = common.parse_global_role({})
    assert name == ""
    assert rid == ""
    grant = common.parse_permission_grant({})
    assert grant.holder_type == ""
    scheme_header = common.parse_issuetype_scheme_header({"id": 6})
    assert scheme_header.default_issuetype_id is None
    assert common.parse_issuetype_scheme_mapping({}) == ("", "")
    assert common.stint_status_category("CUSTOM") == "CUSTOM"
    scoped = common.parse_workflow_status({"id": "9", "scope": {"type": "PROJECT", "project": {"id": "1"}}})
    assert scoped[1].scope.startswith("PROJECT:")
    scheme = common.parse_workflow_scheme({"id": 1, "draft": True})
    assert scheme.is_draft is True


# ── automation mixin ─────────────────────────────────────────────────
@pytest.mark.asyncio
@respx.mock
async def test_get_cloud_id_missing_and_cached():
    dialect = _dialect()
    respx.get(f"{BASE}/_edge/tenant_info").mock(return_value=httpx.Response(200, json={"no": "id"}))
    with pytest.raises(ReflectionError, match="no cloudId"):
        await dialect.get_cloud_id()
    respx.get(f"{BASE}/_edge/tenant_info").mock(return_value=httpx.Response(200, json={"cloudId": "cid"}))
    assert await dialect.get_cloud_id() == "cid"
    assert await dialect.get_cloud_id() == "cid"
    assert await dialect.get_cloud_id(force=True) == "cid"


@pytest.mark.asyncio
@respx.mock
async def test_probe_rule_management_403_and_cache():
    dialect = _dialect()
    dialect._cloud_id_cache = "cid"
    url = "https://api.atlassian.com/automation/public/jira/cid/rest/v1/rule/summary"
    respx.get(url).mock(return_value=httpx.Response(403, json={"errorMessages": ["no"]}))
    with pytest.raises(PermissionError, match="cannot read automation rules"):
        await dialect.probe_rule_management()
    dialect._probe_cache = True
    await dialect.probe_rule_management()


@pytest.mark.asyncio
@respx.mock
async def test_list_rule_summaries_cursor_empty_envelope_and_max_pages(monkeypatch: pytest.MonkeyPatch):
    dialect = _dialect()
    dialect._cloud_id_cache = "cid"
    url = "https://api.atlassian.com/automation/public/jira/cid/rest/v1/rule/summary"
    respx.get(url).mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "data": [{"uuid": "u1", "name": "A"}, "skip"],
                    "links": {"next": "?cursor=abc&limit=100"},
                },
            ),
            httpx.Response(200, json={"data": [{"uuid": "u2", "name": "B"}], "links": {}}),
        ]
    )
    summaries = await dialect.list_rule_summaries()
    assert [s["uuid"] for s in summaries] == ["u1", "u2"]

    encoded = respx.get(url).mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "data": [{"uuid": "u1", "name": "A"}],
                    "links": {"next": "?cursor=a%2Fb%3Dc&limit=100"},
                },
            ),
            httpx.Response(200, json={"data": [{"uuid": "u2", "name": "B"}], "links": {}}),
        ]
    )
    summaries = await dialect.list_rule_summaries()
    assert [s["uuid"] for s in summaries] == ["u1", "u2"]
    assert encoded.calls[-1].request.url.params["cursor"] == "a/b=c"

    respx.get(url).mock(
        return_value=httpx.Response(
            200,
            json={"data": [{"uuid": "u"}], "links": {"next": "?cursor=loop"}},
        )
    )
    with pytest.raises(ReflectionError, match="same cursor"):
        await dialect.list_rule_summaries()

    respx.get(url).mock(return_value=httpx.Response(200, json={"nope": True}))
    with pytest.raises(ReflectionError, match="unrecognized"):
        await dialect.list_rule_summaries()

    monkeypatch.setattr("stint.dialects.jira.automation._MAX_AUTOMATION_PAGES", 1)
    respx.get(url).mock(
        return_value=httpx.Response(200, json={"data": [{"uuid": "u"}], "links": {"next": "?cursor=more"}})
    )
    with pytest.raises(ReflectionError, match="exceeded"):
        await dialect.list_rule_summaries()


@pytest.mark.asyncio
@respx.mock
async def test_get_rule_and_find_by_name():
    dialect = _dialect()
    dialect._cloud_id_cache = "cid"
    respx.get("https://api.atlassian.com/automation/public/jira/cid/rest/v1/rule/u1").mock(
        return_value=httpx.Response(200, json={"rule": {"name": "A"}})
    )
    assert await dialect.get_rule("u1") == {"name": "A"}
    respx.get("https://api.atlassian.com/automation/public/jira/cid/rest/v1/rule/bad").mock(
        return_value=httpx.Response(200, json={"name": "no-envelope"})
    )
    with pytest.raises(ReflectionError, match="instead of a rule envelope"):
        await dialect.get_rule("bad")

    respx.get("https://api.atlassian.com/automation/public/jira/cid/rest/v1/rule/summary").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {"name": "Other", "uuid": "x"},
                    {"name": "Target"},
                    {"name": "target", "uuid": "found"},
                ],
                "links": {},
            },
        )
    )
    assert await dialect.find_rule_uuid_by_name("TARGET") == "found"
    assert await dialect.find_rule_uuid_by_name("missing") is None


@pytest.mark.asyncio
@respx.mock
async def test_create_rule_missing_uuid_and_transient_retry(monkeypatch: pytest.MonkeyPatch):
    dialect = _dialect()
    dialect._cloud_id_cache = "cid"
    slept: list[float] = []

    async def _sleep(delay: float) -> None:
        slept.append(delay)

    monkeypatch.setattr("stint.dialects.jira.automation._sleep", _sleep)
    url = "https://api.atlassian.com/automation/public/jira/cid/rest/v1/rule"
    respx.post(url).mock(return_value=httpx.Response(200, json={"no": "uuid"}))
    with pytest.raises(ReflectionError, match="no ruleUuid"):
        await dialect.create_rule({"name": "R", "components": [{"type": "x"}]})

    respx.post(url).mock(
        side_effect=[
            httpx.Response(400, json={"errorMessages": ["Failed to create rule"]}),
            httpx.Response(200, json={"ruleUuid": "new-id"}),
        ]
    )
    assert await dialect.create_rule({"name": "R", "components": [{"type": "x"}]}) == "new-id"
    assert slept


@pytest.mark.asyncio
@respx.mock
async def test_user_project_permissions_shapes_and_errors():
    dialect = _dialect()
    respx.post(f"{ROOT}/permissions/check").mock(return_value=httpx.Response(403, json={}))
    assert await dialect.user_project_permissions("acc", "10000", ["EDIT_ISSUES"]) is None
    respx.post(f"{ROOT}/permissions/check").mock(return_value=httpx.Response(400, json={}))
    assert await dialect.user_project_permissions("acc", "10000", ["EDIT_ISSUES"]) is None
    respx.post(f"{ROOT}/permissions/check").mock(return_value=httpx.Response(409, json={}))
    assert await dialect.user_project_permissions("acc", "10000", ["EDIT_ISSUES"]) is None
    respx.post(f"{ROOT}/permissions/check").mock(
        return_value=httpx.Response(
            200,
            json={
                "projectPermissions": [
                    "skip",
                    {"permission": "OTHER", "projects": [10000]},
                    {"permission": "EDIT_ISSUES", "projects": [10000]},
                ]
            },
        )
    )
    got = await dialect.user_project_permissions("acc", "10000", ["EDIT_ISSUES"])
    assert got == {"EDIT_ISSUES": True}


@pytest.mark.asyncio
@respx.mock
async def test_reflect_automation_rules_degrades_and_keeps_unreadable_bodies():
    dialect = _dialect()
    dialect._cloud_id_cache = "cid"
    summary = "https://api.atlassian.com/automation/public/jira/cid/rest/v1/rule/summary"
    respx.get(summary).mock(return_value=httpx.Response(403, json={}))
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assert await dialect.reflect_automation_rules() == {}
    assert caught

    respx.get(summary).mock(return_value=httpx.Response(400, json={}))
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assert await dialect.reflect_automation_rules() == {}
    assert caught

    respx.get(summary).mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {"uuid": "ok", "name": "Ok", "state": "ENABLED", "ruleScopeARIs": ["ari"]},
                    {"uuid": "missing", "name": "Gone"},
                    {"name": "no-uuid"},
                ],
                "links": {},
            },
        )
    )
    respx.get("https://api.atlassian.com/automation/public/jira/cid/rest/v1/rule/ok").mock(
        return_value=httpx.Response(200, json={"rule": {"name": "Ok"}})
    )
    respx.get("https://api.atlassian.com/automation/public/jira/cid/rest/v1/rule/missing").mock(
        return_value=httpx.Response(404, json={})
    )
    rules = await dialect.reflect_automation_rules()
    assert rules["ok"].payload["name"] == "Ok"
    assert rules["ok"].unreadable is False
    assert rules["missing"].payload == {}
    assert rules["missing"].unreadable is True

    respx.get("https://api.atlassian.com/automation/public/jira/cid/rest/v1/rule/missing").mock(
        return_value=httpx.Response(500, json={"error": "unavailable"})
    )
    with pytest.raises(TransportError):
        await dialect.reflect_automation_rules()

    respx.get("https://api.atlassian.com/automation/public/jira/cid/rest/v1/rule/missing").mock(
        return_value=httpx.Response(200, json={"not": "rule"})
    )
    with pytest.raises(ReflectionError):
        await dialect.reflect_automation_rules()


@pytest.mark.asyncio
@respx.mock
async def test_find_automation_actor_pages_and_raises(monkeypatch: pytest.MonkeyPatch):
    dialect = _dialect()
    dialect._automation_actor_cache = "cached"
    assert await dialect.find_automation_actor_id() == "cached"
    dialect._automation_actor_cache = None

    page1 = [
        {"accountType": "atlassian", "displayName": "Human"},
        {"accountType": "app", "displayName": "Other", "accountId": "x"},
    ]
    # pad to page_size 50 so the scoped search pager continues
    page1 = page1 + [{"accountType": "atlassian"}] * (50 - len(page1))
    route = respx.get(f"{ROOT}/user/search").mock(
        side_effect=[
            httpx.Response(200, json=page1),
            httpx.Response(
                200,
                json=[
                    "skip",
                    {"accountType": "app", "displayName": "Automation for Jira"},
                    {"accountType": "app", "displayName": "Automation for Jira", "accountId": "app-1"},
                ],
            ),
        ]
    )
    assert await dialect.find_automation_actor_id() == "app-1"
    assert "query=Automation" in str(route.calls.last.request.url)
    assert "/users/search" not in str(route.calls.last.request.url)

    dialect._automation_actor_cache = None
    respx.get(f"{ROOT}/user/search").mock(return_value=httpx.Response(200, json={"not": "a-list"}))
    with pytest.raises(ReflectionError, match="Automation for Jira"):
        await dialect.find_automation_actor_id()

    monkeypatch.setattr("stint.dialects.jira.automation._MAX_AUTOMATION_PAGES", 1)
    dialect._automation_actor_cache = None
    full = [{"accountType": "atlassian"}] * 50
    respx.get(f"{ROOT}/user/search").mock(return_value=httpx.Response(200, json=full))
    with pytest.raises(ReflectionError):
        await dialect.find_automation_actor_id()


def test_next_cursor_shapes():
    assert _next_cursor(None) is None
    assert _next_cursor({}) is None
    assert _next_cursor({"next": ""}) is None
    assert _next_cursor({"next": "https://x/no-cursor"}) is None
    assert _next_cursor({"next": "?cursor="}) is None
    assert _next_cursor({"next": "?cursor=abc&limit=1"}) == "abc"
    assert _next_cursor({"next": "?limit=1&cursor=zzz"}) == "zzz"
    assert _next_cursor({"next": "?cursor=a%2Fb%3Dc&limit=1"}) == "a/b=c"
    assert _next_cursor({"next": "https://x/rule/summary?cursor=a%2Fb"}) == "a/b"
    assert _next_cursor({"next": "cursor=plain"}) == "plain"


def test_mint_rule_uuid_fallback_and_native(monkeypatch: pytest.MonkeyPatch):
    value = mint_rule_uuid()
    uuid.UUID(value)
    monkeypatch.setattr(uuid, "uuid7", lambda: uuid.UUID("018f0000-0000-7000-8000-000000000001"), raising=False)
    assert mint_rule_uuid() == "018f0000-0000-7000-8000-000000000001"
    monkeypatch.delattr(uuid, "uuid7", raising=False)
    fallback = mint_rule_uuid()
    parsed = uuid.UUID(fallback)
    assert parsed.version == 7


def test_complete_rule_payload_requires_components():
    with pytest.raises(ReflectionError, match="no components"):
        complete_rule_payload(
            {},
            uuid="u",
            name="n",
            description="",
            state="DISABLED",
            author_account_id="a",
            actor_account_id="b",
            scope_apis=[],
        )
    body = complete_rule_payload(
        {"components": [{"type": "x"}], "labels": ["keep"]},
        uuid="u",
        name="n",
        description="d",
        state="ENABLED",
        author_account_id="a",
        actor_account_id="b",
        scope_apis=["ari"],
    )
    assert body["actor"]["actor"] == "b"
    assert body["labels"] == ["keep"]


@pytest.mark.asyncio
@respx.mock
async def test_automation_writes():
    dialect = _dialect()
    dialect._cloud_id_cache = "cid"
    base = "https://api.atlassian.com/automation/public/jira/cid/rest/v1"
    respx.put(f"{base}/rule/u").mock(return_value=httpx.Response(200, json={}))
    respx.put(f"{base}/rule/u/state").mock(return_value=httpx.Response(200, json={}))
    respx.put(f"{base}/rule/u/rule-scope").mock(return_value=httpx.Response(200, json={}))
    respx.delete(f"{base}/rule/u").mock(return_value=httpx.Response(204))
    await dialect.update_rule("u", {"name": "n"})
    await dialect.set_rule_state("u", enabled=True)
    await dialect.set_rule_state("u", enabled=False)
    await dialect.set_rule_scope("u", ["ari"])
    await dialect.delete_rule("u")
