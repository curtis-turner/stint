"""Offline coverage for remaining Jira Cloud dialect read/reflect branches."""

from __future__ import annotations

import asyncio
import json
import warnings
from typing import Any

import httpx
import pytest
import respx

from stint.client.auth import APITokenAuth
from stint.client.http import JiraHTTPClient
from stint.dialects.jira import common
from stint.dialects.jira.cloud import (
    JiraCloudDialect,
    _anonymous_credentials_problem,
    _as_api_int,
    _failed_field_rows,
    _field_scheme_required,
    _is_duplicate_member_400,
    _is_retired_field_configuration_error,
    _maybe_wrap_retired_field_configuration,
    _transport_body,
    _unassociated_fields_as_hidden,
)
from stint.exceptions import (
    AuthenticationError,
    BadRequestError,
    ConfigurationError,
    PermissionError,
    ReflectionError,
    TransportError,
)

BASE = "https://acme.atlassian.net"
ROOT = f"{BASE}/rest/api/3"
SCHEMES = f"{ROOT}/config/fieldschemes"


def _paginated(values: list[Any], *, is_last: bool = True) -> dict[str, Any]:
    return {"values": values, "isLast": is_last, "startAt": 0, "maxResults": len(values) or 50}


def _dialect(*, api: str | None = "v1") -> JiraCloudDialect:
    dialect = JiraCloudDialect(JiraHTTPClient(BASE, auth=APITokenAuth(email="a@b.c", token="t"), backoff_base=0.0))
    if api is not None:
        dialect._field_config_api_cache = api
    return dialect


async def _close(dialect: JiraCloudDialect) -> None:
    await dialect.client.close()


class _ProbeClient:
    def __init__(self, payload: Any = None, exc: BaseException | None = None) -> None:
        self.payload = payload
        self.exc = exc

    async def get_json(self, path: str, **kwargs: Any) -> Any:
        if self.exc is not None:
            raise self.exc
        return self.payload


@pytest.mark.asyncio
async def test_anonymous_credentials_problem_branches():
    assert "401" in (await _anonymous_credentials_problem(_ProbeClient(exc=AuthenticationError("401"))) or "")
    assert await _anonymous_credentials_problem(_ProbeClient(exc=TransportError("net", status_code=None))) is None
    assert await _anonymous_credentials_problem(_ProbeClient(exc=PermissionError("403"))) is None
    assert await _anonymous_credentials_problem(_ProbeClient(payload={"accountId": "abc"})) is None
    assert "anonymous" in (await _anonymous_credentials_problem(_ProbeClient(payload={"name": "x"})) or "")
    assert "anonymous" in (await _anonymous_credentials_problem(_ProbeClient(payload=["x"])) or "")


@pytest.mark.asyncio
@respx.mock
async def test_server_info_and_get_project_reject_non_objects():
    dialect = _dialect()
    try:
        respx.get(f"{ROOT}/serverInfo").mock(return_value=httpx.Response(200, json=["nope"]))
        with pytest.raises(ReflectionError, match="instead of a JSON object"):
            await dialect.server_info()
        respx.get(f"{ROOT}/project/ABC").mock(return_value=httpx.Response(200, json="nope"))
        with pytest.raises(ReflectionError, match="instead of a JSON object"):
            await dialect.get_project("ABC")
        respx.get(f"{ROOT}/serverInfo").mock(
            return_value=httpx.Response(200, json={"deploymentType": "Cloud", "version": "1", "baseUrl": BASE})
        )
        respx.get(SCHEMES).mock(return_value=httpx.Response(200, json=_paginated([])))
        dialect._field_config_api_cache = None
        assert await dialect.detect() is True
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_field_config_api_400_caches_v1_and_transient_does_not():
    dialect = _dialect(api=None)
    try:
        respx.get(SCHEMES).mock(return_value=httpx.Response(400, json={"errorMessages": ["no"]}))
        assert await dialect.field_config_api() == "v1"
        assert dialect._field_config_api_cache == "v1"

        dialect2 = _dialect(api=None)
        try:
            respx.get(SCHEMES).mock(return_value=httpx.Response(500, json={"errorMessages": ["boom"]}))
            assert await dialect2.field_config_api() == "v1"
            assert dialect2._field_config_api_cache is None
        finally:
            await _close(dialect2)

        dialect3 = _dialect(api=None)
        try:
            respx.get(SCHEMES).mock(side_effect=RuntimeError("boom"))
            assert await dialect3.field_config_api() == "v1"
            assert dialect3._field_config_api_cache is None
        finally:
            await _close(dialect3)
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_observe_field_config_api_maps_each_failure():
    dialect = _dialect(api=None)
    try:
        respx.get(SCHEMES).mock(return_value=httpx.Response(200, json=_paginated([])))
        assert await dialect.observe_field_config_api() == "v2"
        respx.get(SCHEMES).mock(return_value=httpx.Response(404, json={}))
        assert await dialect.observe_field_config_api() == "v1"
        respx.get(SCHEMES).mock(return_value=httpx.Response(400, json={}))
        assert await dialect.observe_field_config_api() == "v1"
        respx.get(SCHEMES).mock(return_value=httpx.Response(503, json={}))
        assert await dialect.observe_field_config_api() == "unknown"
        respx.get(SCHEMES).mock(return_value=httpx.Response(403, json={}))
        assert await dialect.observe_field_config_api() == "unknown"
        respx.get(SCHEMES).mock(side_effect=RuntimeError("x"))
        assert await dialect.observe_field_config_api() == "unknown"
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_reflect_issuetypes_projects_and_binding_skips():
    dialect = _dialect()
    try:
        respx.get(f"{ROOT}/issuetype").mock(return_value=httpx.Response(200, json={"not": "list"}))
        with pytest.raises(ReflectionError, match="non-list"):
            await dialect._reflect_issuetypes()

        respx.get(f"{ROOT}/project/search").mock(return_value=httpx.Response(200, json=_paginated([])))
        assert await dialect._reflect_projects() == {}

        assert await dialect._reflect_project_field_configuration_bindings([]) == {}
        dialect._field_config_api_cache = "v2"
        respx.get(f"{SCHEMES}/projects").mock(
            return_value=httpx.Response(
                200,
                json=_paginated([{"projectId": 1, "schemeId": 9}, {"projectId": 2}, {"schemeId": 3}]),
            )
        )
        assert await dialect._reflect_project_field_configuration_bindings(["1", "2"]) == {"1": "9"}

        respx.get(f"{ROOT}/issuetypescheme/project").mock(
            return_value=httpx.Response(
                200,
                json=_paginated(
                    [
                        {"issueTypeScheme": "nope", "projectIds": [1]},
                        {"issueTypeScheme": {"name": "x"}, "projectIds": [1]},
                        {"issueTypeScheme": {"id": 4}, "projectIds": [10]},
                    ]
                ),
            )
        )
        bindings = await dialect._reflect_project_scheme_bindings(
            f"{ROOT}/issuetypescheme/project", project_ids=["10"], scheme_key="issueTypeScheme"
        )
        assert bindings == {"10": "4"}

        respx.get(f"{ROOT}/issuesecurityschemes/project").mock(
            return_value=httpx.Response(
                200,
                json=_paginated(
                    [
                        {"issueSecuritySchemeId": 5, "projectId": 10},
                        {"issueSecuritySchemeId": 5},
                        {"projectId": 11},
                    ]
                ),
            )
        )
        assert await dialect.project_security_scheme_bindings(["10"]) == {"10": "5"}
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_list_company_managed_and_scheme_usage():
    dialect = _dialect()
    try:
        respx.get(f"{ROOT}/project/search").mock(
            return_value=httpx.Response(
                200,
                json=_paginated(
                    [
                        "skip",
                        {"id": "1", "key": "TMP", "style": "next-gen"},
                        {"id": "", "key": "X"},
                        {"id": "2", "key": ""},
                        {"id": "3", "key": "CLS", "style": "classic"},
                    ]
                ),
            )
        )
        assert await dialect.list_company_managed_projects() == [("3", "CLS")]

        empty = _dialect()
        try:
            respx.get(f"{ROOT}/project/search").mock(return_value=httpx.Response(200, json=_paginated([])))
            assert await empty.projects_using_permission_scheme("100") == []
            assert await empty.projects_using_security_scheme("100") == []
        finally:
            await _close(empty)

        respx.get(f"{ROOT}/project/3/permissionscheme").mock(return_value=httpx.Response(200, json={"id": 100}))
        assert await dialect.projects_using_permission_scheme("100") == [("3", "CLS")]

        respx.get(f"{ROOT}/issuesecurityschemes/project").mock(
            return_value=httpx.Response(200, json=_paginated([{"projectId": 3, "issueSecuritySchemeId": 200}]))
        )
        assert await dialect.projects_using_security_scheme("200") == [("3", "CLS")]
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_permission_scheme_bindings_roles_and_global_roles():
    dialect = _dialect()
    try:
        respx.get(f"{ROOT}/project/1/permissionscheme").mock(return_value=httpx.Response(200, json={"name": "no-id"}))
        respx.get(f"{ROOT}/project/2/permissionscheme").mock(return_value=httpx.Response(200, json={"id": 9}))
        assert await dialect._reflect_project_permission_scheme_bindings(["1", "2"]) == {"2": "9"}

        respx.get(f"{ROOT}/project/1/role").mock(return_value=httpx.Response(200, json=["nope"]))
        with pytest.raises(ReflectionError, match="role-name"):
            await dialect._reflect_project_roles("1")
        respx.get(f"{ROOT}/project/2/role").mock(
            return_value=httpx.Response(200, json={"Developers": f"{ROOT}/project/2/role/10"})
        )
        respx.get(f"{ROOT}/project/2/role/10").mock(return_value=httpx.Response(200, json=["nope"]))
        assert await dialect._reflect_project_roles("2") == {}

        respx.get(url__regex=rf"^{ROOT}/permissionscheme($|\?)").mock(return_value=httpx.Response(200, json=["nope"]))
        with pytest.raises(ReflectionError, match="permissionSchemes envelope"):
            await dialect._reflect_permission_schemes()
        respx.get(url__regex=rf"^{ROOT}/permissionscheme($|\?)").mock(
            return_value=httpx.Response(200, json={"permissionSchemes": ["bad"]})
        )
        with pytest.raises(ReflectionError, match="non-object scheme"):
            await dialect._reflect_permission_schemes()

        respx.get(f"{ROOT}/role").mock(
            return_value=httpx.Response(
                200,
                json=_paginated(["skip", {"name": "", "id": "1"}, {"name": "Admins", "id": "10", "description": "d"}]),
            )
        )
        names, descriptions = await dialect._reflect_global_project_roles()
        assert names == {"Admins": "10"}
        assert descriptions["Admins"] == "d"
        respx.get(f"{ROOT}/role").mock(return_value=httpx.Response(404, json={}))
        assert await dialect._reflect_global_project_roles() == ({}, {})
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_workflow_and_screen_reflect_error_shapes(monkeypatch: pytest.MonkeyPatch):
    dialect = _dialect()
    try:
        respx.get(f"{ROOT}/workflows/search").mock(return_value=httpx.Response(200, json=["nope"]))
        with pytest.raises(ReflectionError, match="unrecognized"):
            await dialect._reflect_workflows()

        respx.get(f"{ROOT}/workflows/search").mock(
            return_value=httpx.Response(
                200,
                json={
                    "values": ["skip", {"id": "w", "name": "WF", "statuses": [], "transitions": []}],
                    "statuses": [
                        {"id": "1", "name": "Todo", "statusCategory": "TODO"},
                        {"id": "2", "name": "Todo", "statusCategory": "TODO"},
                    ],
                    "isLast": True,
                },
            )
        )
        statuses, workflows = await dialect._reflect_workflows()
        assert "WF" in workflows
        assert list(statuses) == ["Todo"]
        assert respx.calls.last.request.url.params["expand"] == "values.transitions"

        monkeypatch.setattr(common, "_MAX_PAGES", 1)
        respx.get(f"{ROOT}/workflows/search").mock(
            return_value=httpx.Response(
                200,
                json={
                    "values": [{"id": f"w{i}", "name": f"W{i}", "statuses": [], "transitions": []} for i in range(50)],
                    "statuses": [],
                    "isLast": False,
                },
            )
        )
        with pytest.raises(ReflectionError, match="exceeded"):
            await dialect._reflect_workflows()

        respx.get(f"{ROOT}/workflowscheme").mock(
            return_value=httpx.Response(200, json=_paginated(["skip", {"id": 1, "name": "S"}]))
        )
        schemes = await dialect._reflect_workflow_schemes()
        assert "1" in schemes

        respx.get(f"{ROOT}/screens").mock(return_value=httpx.Response(200, json=_paginated([{"id": 1, "name": "S"}])))
        respx.get(f"{ROOT}/screens/1/tabs").mock(return_value=httpx.Response(500, json={}))
        with pytest.raises(TransportError):
            await dialect._reflect_screens()

        respx.get(f"{ROOT}/screens/1/tabs").mock(return_value=httpx.Response(400, json={"errorMessages": ["gone"]}))
        respx.get(f"{ROOT}/screens").mock(
            return_value=httpx.Response(
                200,
                json=_paginated(
                    [
                        {"id": 1, "name": "A"},
                        {"id": 2, "name": "B"},
                        {"id": 3, "name": "C"},
                        {"id": 4, "name": "D"},
                    ]
                ),
            )
        )
        for sid in ("2", "3", "4"):
            respx.get(f"{ROOT}/screens/{sid}/tabs").mock(return_value=httpx.Response(400, json={}))
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            assert await dialect._reflect_screens() == {}
        assert any("more" in str(w.message) for w in caught)

        respx.get(f"{ROOT}/screens/9/tabs").mock(return_value=httpx.Response(200, json={"no": "list"}))
        with pytest.raises(ReflectionError, match="non-list"):
            await dialect._reflect_screen_tabs("9")
        respx.get(f"{ROOT}/screens/8/tabs").mock(return_value=httpx.Response(200, json=[{"id": 1, "name": "T"}]))
        respx.get(f"{ROOT}/screens/8/tabs/1/fields").mock(return_value=httpx.Response(200, json={"no": "list"}))
        with pytest.raises(ReflectionError, match="non-list fields"):
            await dialect._reflect_screen_tabs("8")
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_field_configuration_item_skips_and_v2_scheme_reads():
    dialect = _dialect(api="v1")
    try:
        respx.get(f"{ROOT}/fieldconfiguration/1/fields").mock(
            return_value=httpx.Response(200, json=_paginated([{"id": ""}, {"id": "summary", "isRequired": True}]))
        )
        items = await dialect._reflect_field_configuration_items("1")
        assert "summary" in items

        dialect._field_config_api_cache = "v2"
        respx.get(f"{SCHEMES}/2/fields").mock(
            return_value=httpx.Response(200, json=_paginated([{"fieldId": ""}, {"fieldId": "summary"}]))
        )
        respx.get(f"{ROOT}/field").mock(return_value=httpx.Response(200, json=[{"id": "summary"}]))
        respx.get(f"{ROOT}/field/search").mock(return_value=httpx.Response(200, json=_paginated([])))
        items = await dialect._reflect_field_scheme_items("2")
        assert "summary" in items

        async def _rows(_scheme_id: str, **_kwargs: Any):
            yield {"fieldId": ""}
            yield {"fieldId": "summary", "parameters": {"isRequired": True}}

        dialect.get_field_scheme_fields = _rows  # ty: ignore[invalid-assignment]
        items = await dialect._reflect_field_scheme_items("2")
        assert list(items) == ["summary"]
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_field_scheme_payloads_caches_and_lookups():
    dialect = _dialect(api="v2")
    try:
        respx.get(SCHEMES).mock(return_value=httpx.Response(200, json=_paginated([{"id": 1, "name": "FS"}])))
        found = [entry async for entry in dialect._iter_field_scheme_payloads(project_ids=["10", "abc"])]
        # first call paginates without project filter when project_ids is set —
        # the chunked branch still hits GET fieldschemes with projectId.
        respx.get(SCHEMES).mock(return_value=httpx.Response(200, json=_paginated([{"id": 1}])))
        found = [entry async for entry in dialect._iter_field_scheme_payloads(project_ids=["10"])]
        assert found

        dialect._invalidate_all_field_ids()
        respx.get(f"{ROOT}/field").mock(side_effect=RuntimeError("nope"))
        assert await dialect._all_field_ids() == frozenset()
        assert dialect._all_field_ids_cache is None

        dialect._invalidate_all_field_ids()
        respx.get(f"{ROOT}/field").mock(return_value=httpx.Response(200, json={"not": "list"}))
        respx.get(f"{ROOT}/field/search").mock(side_effect=RuntimeError("search-down"))
        assert await dialect._all_field_ids() == frozenset()
        assert dialect._all_field_ids_cache is None

        dialect._invalidate_all_field_ids()
        respx.get(f"{ROOT}/field").mock(return_value=httpx.Response(200, json=[{"id": "summary"}]))
        respx.get(f"{ROOT}/field/search").mock(side_effect=RuntimeError("search-down"))
        assert await dialect._all_field_ids() == frozenset()
        assert dialect._all_field_ids_cache is None

        dialect._invalidate_all_field_ids()
        field_list = respx.get(f"{ROOT}/field").mock(
            return_value=httpx.Response(200, json=[{"id": "summary"}, "skip", {}])
        )
        respx.get(f"{ROOT}/field/search").mock(
            return_value=httpx.Response(200, json=_paginated([{"id": "customfield_1"}, {"no": "id"}]))
        )
        before = field_list.call_count
        first, second = await asyncio.gather(dialect._all_field_ids(), dialect._all_field_ids())
        assert first is second
        assert "summary" in first
        assert "customfield_1" in first
        assert field_list.call_count == before + 1
        assert await dialect._all_field_ids() is first
        dialect._all_field_ids_cache = None
        reloaded = await dialect._all_field_ids()
        assert "customfield_1" in reloaded

        dialect._all_field_ids_cache = frozenset()
        await dialect._associate_all_fields_best_effort("1")
        dialect._all_field_ids_cache = frozenset({"summary"})
        respx.put(f"{SCHEMES}/fields").mock(return_value=httpx.Response(500, json={}))
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            await dialect._associate_all_fields_best_effort("1")
        assert caught

        dialect._work_type_ids_cache = frozenset({"1"})
        assert await dialect._all_work_type_ids() == frozenset({"1"})
        dialect._work_type_ids_cache = None
        respx.get(f"{ROOT}/issuetype").mock(side_effect=RuntimeError("x"))
        assert await dialect._all_work_type_ids() == frozenset()
        dialect._work_type_ids_cache = None
        respx.get(f"{ROOT}/issuetype").mock(return_value=httpx.Response(200, json={"no": "list"}))
        assert await dialect._all_work_type_ids() == frozenset()
        dialect._work_type_ids_cache = None
        respx.get(f"{ROOT}/issuetype").mock(return_value=httpx.Response(200, json=[{"id": 10}, "skip", {}]))
        assert await dialect._all_work_type_ids() == frozenset({"10"})

        dialect._all_field_ids_cache = frozenset({"summary"})
        respx.get(f"{SCHEMES}/9/fields").mock(
            return_value=httpx.Response(
                200,
                json=_paginated(
                    [
                        {"no": "id"},
                        {"fieldId": "ghost"},
                        {"fieldId": "summary", "parameters": {"isRequired": True}},
                    ]
                ),
            )
        )
        rows = [row async for row in dialect.get_field_scheme_fields("9", field_ids=["summary"])]
        assert [r["fieldId"] for r in rows] == ["summary"]
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_field_scheme_project_lookups_and_user_resolution():
    dialect = _dialect(api="v2")
    try:
        assert await dialect.get_projects_with_field_schemes(project_ids=[]) == {}
        respx.get(f"{SCHEMES}/projects").mock(
            return_value=httpx.Response(
                200, json=_paginated([{"projectId": 1, "schemeId": 9}, {"projectId": 2}, {"schemeId": 3}])
            )
        )
        assert await dialect.get_projects_with_field_schemes(project_ids=["1", "2"]) == {"1": "9"}
        respx.get(f"{SCHEMES}/9/projects").mock(
            return_value=httpx.Response(200, json=_paginated([{"projectId": 1}, {"id": 2}, {}]))
        )
        assert await dialect.search_field_scheme_projects("9") == ["1", "2"]

        respx.get(f"{ROOT}/user/search").mock(return_value=httpx.Response(403, json={}))
        with pytest.raises(ConfigurationError, match="Browse users"):
            await dialect.resolve_user("ada@acme.com")

        respx.get(f"{ROOT}/user/search").mock(return_value=httpx.Response(200, json=[{"emailAddress": "ada@acme.com"}]))
        respx.get(f"{ROOT}/myself").mock(return_value=httpx.Response(200, json={"accountId": "me"}))
        with pytest.raises(ConfigurationError, match="has no accountId"):
            await dialect.resolve_lead("ada@acme.com")

        dialect._user_cache["cached@acme.com"] = "id-1"
        assert await dialect.resolve_user("cached@acme.com") == "id-1"
        assert await dialect.resolve_user("already-resolved") == "already-resolved"
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_roles_permissions_groups_and_task_reads():
    dialect = _dialect()
    try:
        respx.get(f"{ROOT}/project/1/role").mock(return_value=httpx.Response(200, json=["nope"]))
        with pytest.raises(ConfigurationError):
            await dialect.resolve_project_role_id("1", "Developers")
        respx.get(f"{ROOT}/project/1/role").mock(
            return_value=httpx.Response(200, json={"Developers": f"{ROOT}/project/1/role/10"})
        )
        assert await dialect.resolve_project_role_id("1", "developers") == "10"
        with pytest.raises(ConfigurationError, match="no project role"):
            await dialect.resolve_project_role_id("1", "Missing")
        respx.get(f"{ROOT}/project/2/role").mock(return_value=httpx.Response(200, json="x"))
        with pytest.raises(ReflectionError, match="role-name"):
            await dialect.get_project_roles("2")

        with pytest.raises(ConfigurationError, match="requires a role name"):
            await dialect.resolve_permission_holder("projectRole", "")
        assert await dialect.resolve_permission_holder("group", "devs") == "devs"
        assert await dialect.resolve_permission_holder("user", "") == ""

        respx.get(f"{ROOT}/role/10").mock(return_value=httpx.Response(200, json=["nope"]))
        with pytest.raises(ReflectionError):
            await dialect.get_project_role("10")
        respx.get(f"{ROOT}/role/10").mock(return_value=httpx.Response(200, json={"name": "Dev", "description": None}))
        assert await dialect.get_project_role("10") == ("Dev", "")

        respx.get(f"{ROOT}/role").mock(
            return_value=httpx.Response(200, json=_paginated([{"name": "", "id": ""}, {"name": "Admins", "id": "7"}]))
        )
        assert await dialect.get_global_role_id("admins") == "7"
        assert await dialect.get_global_role_id("ADMINS") == "7"
        with pytest.raises(ConfigurationError, match="No project role"):
            await dialect.get_global_role_id("Nope")

        respx.get(f"{ROOT}/project/1").mock(return_value=httpx.Response(200, json={"lead": {}}))
        assert await dialect.get_project_lead_account_id("1") is None
        respx.get(f"{ROOT}/project/1").mock(return_value=httpx.Response(200, json="x"))
        assert await dialect.get_project_lead_account_id("1") is None

        respx.get(f"{ROOT}/project/1/role/10").mock(return_value=httpx.Response(200, json=["nope"]))
        with pytest.raises(ReflectionError):
            await dialect.get_project_role_actors("1", "10")

        dialect._role_membership_cache[("1", "acc")] = {"Developers"}
        assert await dialect.project_role_memberships("1", "acc") == {"Developers"}

        respx.get(f"{ROOT}/myself").mock(return_value=httpx.Response(200, json={}))
        with pytest.raises(ReflectionError, match="no accountId"):
            await dialect.my_account_id()
        respx.get(f"{ROOT}/myself").mock(return_value=httpx.Response(200, json={"accountId": "me"}))
        assert await dialect.my_account_id() == "me"
        assert await dialect.my_account_id() == "me"

        respx.get(f"{ROOT}/user").mock(
            return_value=httpx.Response(
                200,
                json={"groups": {"items": [{"name": "a"}, "skip", {}], "size": "nope"}},
            )
        )
        assert await dialect.user_groups("acc2") == frozenset({"a"})
        assert await dialect.user_groups("acc2") == frozenset({"a"})

        dialect._user_groups_cache.clear()
        respx.get(f"{ROOT}/user").mock(
            return_value=httpx.Response(200, json={"groups": {"items": [{"name": "a"}], "size": 3}})
        )
        respx.get(f"{ROOT}/user/groups").mock(
            return_value=httpx.Response(200, json=[{"name": "a"}, {"name": "b"}, "skip", {}])
        )
        assert await dialect.user_groups("acc3") == frozenset({"a", "b"})
        dialect._user_groups_cache.clear()
        respx.get(f"{ROOT}/user").mock(
            return_value=httpx.Response(200, json={"groups": {"items": [{"name": "a"}], "size": 3}})
        )
        respx.get(f"{ROOT}/user/groups").mock(return_value=httpx.Response(200, json={"not": "a-list"}))
        assert await dialect.user_groups("acc4") == frozenset({"a"})

        respx.get(f"{ROOT}/mypermissions").mock(
            return_value=httpx.Response(
                200,
                json={"permissions": {"EDIT": {"havePermission": True}, "SKIP": "nope", "BROWSE": {}}},
            )
        )
        proj = await dialect.my_project_permissions("1", ["EDIT", "BROWSE"])
        assert proj["EDIT"] is True
        glob = await dialect.my_global_permissions(["EDIT", "ADMINISTER"])
        assert glob["EDIT"] is True
        assert glob["ADMINISTER"] is False
        by_key = await dialect.my_project_permissions_by_key("CLS", ["EDIT"])
        assert by_key["EDIT"] is True
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_data_plane_and_security_scheme_reads():
    dialect = _dialect()
    try:
        respx.get(f"{ROOT}/issue/ABC-1/transitions").mock(return_value=httpx.Response(200, json=["nope"]))
        with pytest.raises(ReflectionError, match="transitions envelope"):
            await dialect.get_transitions("ABC-1")
        respx.get(f"{ROOT}/issue/ABC-1/transitions").mock(
            return_value=httpx.Response(200, json={"transitions": [{"id": "1"}, "skip"]})
        )
        assert await dialect.get_transitions("ABC-1") == [{"id": "1"}]

        respx.get(f"{ROOT}/issue/ABC-1").mock(return_value=httpx.Response(200, json={"fields": {"attachment": "nope"}}))
        with pytest.raises(ReflectionError, match="attachment"):
            await dialect.get_attachments("ABC-1")
        respx.get(f"{ROOT}/issue/ABC-1").mock(
            return_value=httpx.Response(200, json={"fields": {"attachment": [{"id": "1"}, "skip"]}})
        )
        assert await dialect.get_attachments("ABC-1") == [{"id": "1"}]
        respx.get(f"{ROOT}/issue/ABC-2").mock(return_value=httpx.Response(200, json={"fields": {"issuelinks": "nope"}}))
        with pytest.raises(ReflectionError, match="issuelinks"):
            await dialect.get_issuelinks("ABC-2")
        respx.get(f"{ROOT}/issue/ABC-2").mock(
            return_value=httpx.Response(200, json={"fields": {"issuelinks": [{"id": "9"}, "skip"]}})
        )
        assert await dialect.get_issuelinks("ABC-2") == [{"id": "9"}]

        respx.get(f"{ROOT}/issuesecurityschemes").mock(return_value=httpx.Response(200, json=["nope"]))
        with pytest.raises(ReflectionError, match="issueSecuritySchemes envelope"):
            await dialect._reflect_issue_security_schemes()
        respx.get(f"{ROOT}/issuesecurityschemes").mock(
            return_value=httpx.Response(200, json={"issueSecuritySchemes": ["bad"]})
        )
        with pytest.raises(ReflectionError, match="non-object scheme"):
            await dialect._reflect_issue_security_schemes()

        respx.get(f"{ROOT}/issuesecurityschemes/1").mock(return_value=httpx.Response(200, json=["nope"]))
        with pytest.raises(ReflectionError, match="scheme payload"):
            await dialect.get_issue_security_levels("1")
        with pytest.raises(ReflectionError, match="scheme payload"):
            await dialect._reflect_issue_security_levels("1")
        respx.get(f"{ROOT}/issuesecurityschemes/1").mock(return_value=httpx.Response(200, json={"levels": ["bad"]}))
        with pytest.raises(ReflectionError, match="non-object level"):
            await dialect._reflect_issue_security_levels("1")
        respx.get(f"{ROOT}/issuesecurityschemes/1").mock(
            return_value=httpx.Response(
                200,
                json={"levels": [{"id": 2, "name": "L", "members": [{"id": 3, "holder": {"type": "user"}}]}]},
            )
        )
        levels = await dialect.get_issue_security_levels("1")
        assert levels[0].id == "2"
        reflected = await dialect._reflect_issue_security_levels("1")
        assert "2" in reflected

        respx.get(f"{ROOT}/issuesecurityschemes/level/member").mock(
            return_value=httpx.Response(200, json=_paginated(["bad"]))
        )
        with pytest.raises(ReflectionError, match="non-object member"):
            await dialect._reflect_issue_security_level_members("1", "2")
        respx.get(f"{ROOT}/issuesecurityschemes/level/member").mock(
            return_value=httpx.Response(
                200,
                json=_paginated([{"holder": {"type": "reporter"}}, {"id": 4, "holder": {"name": "Ada"}}]),
            )
        )
        members = await dialect.get_issue_security_level_members("1", "2")
        assert len(members) == 2
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_permission_workflow_named_and_search_reads(monkeypatch: pytest.MonkeyPatch):
    dialect = _dialect()
    try:
        respx.get(f"{ROOT}/permissionscheme/1").mock(return_value=httpx.Response(200, json=["nope"]))
        with pytest.raises(ReflectionError):
            await dialect.get_permission_scheme("1")
        respx.get(url__regex=rf"^{ROOT}/permissionscheme($|\?)").mock(return_value=httpx.Response(200, json=["nope"]))
        assert await dialect.find_permission_scheme_id_by_name("P") is None
        respx.get(url__regex=rf"^{ROOT}/permissionscheme($|\?)").mock(
            return_value=httpx.Response(
                200, json={"permissionSchemes": ["skip", {"name": "Other", "id": 1}, {"name": "Target", "id": 2}]}
            )
        )
        assert await dialect.find_permission_scheme_id_by_name("target") == "2"
        assert await dialect.find_permission_scheme_id_by_name("missing") is None

        respx.get(f"{ROOT}/project/1/permissionscheme").mock(return_value=httpx.Response(200, json={"name": "x"}))
        assert await dialect.get_project_permission_scheme_id("1") is None
        respx.get(f"{ROOT}/project/2/permissionscheme").mock(return_value=httpx.Response(200, json={"id": 8}))
        assert await dialect.get_project_permission_scheme_id("2") == "8"

        respx.get(f"{ROOT}/task/9").mock(return_value=httpx.Response(200, json=["nope"]))
        assert await dialect.get_task("9") == {}
        respx.get(f"{ROOT}/task/9").mock(return_value=httpx.Response(200, json={"status": "COMPLETE"}))
        assert await dialect.get_task("9") == {"status": "COMPLETE"}

        respx.get(f"{ROOT}/workflows/search").mock(return_value=httpx.Response(200, json=["nope"]))
        assert await dialect.read_workflow_by_name("WF") is None
        respx.get(f"{ROOT}/workflows/search").mock(
            return_value=httpx.Response(
                200,
                json={
                    "values": [{"name": "Other"}, {"name": "WF", "id": "w", "statuses": [], "transitions": []}],
                    "statuses": [],
                    "isLast": True,
                },
            )
        )
        found = await dialect.read_workflow_by_name("wf")
        assert found is not None
        assert found.name == "WF"
        respx.get(f"{ROOT}/workflows/search").mock(
            return_value=httpx.Response(200, json={"values": [], "statuses": [], "isLast": True})
        )
        assert await dialect.read_workflow_by_name("missing") is None

        monkeypatch.setattr(common, "_MAX_PAGES", 1)
        respx.get(f"{ROOT}/workflows/search").mock(
            return_value=httpx.Response(
                200,
                json={
                    "values": [{"name": f"W{i}"} for i in range(50)],
                    "statuses": [],
                    "isLast": False,
                },
            )
        )
        with pytest.raises(ReflectionError, match="exceeded"):
            await dialect.read_workflow_by_name("zzz")
        monkeypatch.setattr(common, "_MAX_PAGES", 1000)

        assert await dialect.resolve_status_ids([]) == {}
        respx.get(f"{ROOT}/statuses/byNames").mock(
            return_value=httpx.Response(200, json=["skip", {"name": "Todo"}, {"name": "Todo", "id": "1"}])
        )
        assert await dialect.resolve_status_ids(["Todo", "Missing"]) == {"Todo": "1", "Missing": None}

        respx.get(f"{ROOT}/role").mock(return_value=httpx.Response(404, json={}))
        assert await dialect.global_project_role_ids() == {}
        respx.get(f"{ROOT}/role").mock(
            return_value=httpx.Response(200, json=_paginated([{"name": "", "id": ""}, {"name": "Admins", "id": "7"}]))
        )
        assert await dialect.global_project_role_ids() == {"Admins": "7"}

        assert await dialect.resolve_group_ids([]) == {}
        group_route = respx.get(f"{ROOT}/group/bulk").mock(
            return_value=httpx.Response(
                200,
                json={
                    "values": [
                        "skip",
                        {"name": "Other"},
                        {"name": "", "groupId": "gx"},
                        {"name": "devs", "groupId": "g1"},
                    ]
                },
            )
        )
        assert await dialect.resolve_group_ids(["devs"]) == {"devs": "g1"}
        group_route.mock(
            return_value=httpx.Response(
                200,
                json={
                    "values": [
                        {"name": "DEVS", "groupId": "g1"},
                        {"name": "ops", "groupId": "g2"},
                    ],
                    "isLast": True,
                },
            )
        )
        assert await dialect.resolve_group_ids(["devs", "ops", "devs"]) == {"devs": "g1", "ops": "g2"}
        assert group_route.call_count == 2
        bulk_url = str(group_route.calls.last.request.url)
        assert "groupName=devs" in bulk_url
        assert "groupName=ops" in bulk_url

        group_route.mock(
            side_effect=[
                httpx.Response(
                    200,
                    json={
                        "values": [{"name": f"g{i}", "groupId": str(i)} for i in range(50)],
                        "isLast": False,
                    },
                ),
                httpx.Response(200, json={"values": [{"name": "tail", "groupId": "gt"}], "isLast": True}),
            ]
        )
        assert await dialect.resolve_group_ids(["g0", "tail"]) == {"g0": "0", "tail": "gt"}

        monkeypatch.setattr(common, "_MAX_PAGES", 1)
        group_route.mock(
            return_value=httpx.Response(
                200,
                json={"values": [{"name": f"g{i}", "groupId": str(i)} for i in range(50)], "isLast": False},
            )
        )
        with pytest.raises(ReflectionError, match="exceeded"):
            await dialect.resolve_group_ids(["missing"])
        monkeypatch.setattr(common, "_MAX_PAGES", 1000)

        respx.get(f"{ROOT}/workflowscheme").mock(
            return_value=httpx.Response(200, json=_paginated(["skip", {"name": "S", "id": 3}]))
        )
        assert await dialect.find_workflow_scheme_id_by_name("s") == "3"
        assert await dialect.find_workflow_scheme_id_by_name("missing") is None
        respx.get(f"{ROOT}/workflowscheme/project").mock(
            return_value=httpx.Response(
                200,
                json=_paginated([{"workflowScheme": {"id": 8}, "projectIds": ["100"]}]),
            )
        )
        assert await dialect.read_project_workflow_scheme_id("100") == "8"
        respx.get(f"{ROOT}/workflowscheme/project").mock(return_value=httpx.Response(200, json=_paginated([])))
        assert await dialect.read_project_workflow_scheme_id("100") == ""
        respx.get(f"{ROOT}/workflowscheme/3").mock(return_value=httpx.Response(200, json=["nope"]))
        with pytest.raises(ReflectionError):
            await dialect.get_workflow_scheme("3")

        mappings = respx.post(f"{ROOT}/workflowscheme/update/mappings").mock(
            return_value=httpx.Response(200, json=["nope"])
        )
        assert (
            await dialect.get_required_scheme_mappings(
                scheme_id="1", workflows_for_issue_types=[], default_workflow_id="wf"
            )
            == {}
        )
        assert json.loads(mappings.calls.last.request.read())["defaultWorkflowId"] == "wf"
        assert await dialect.get_required_scheme_mappings(scheme_id="1", workflows_for_issue_types=[]) == {}
        assert "defaultWorkflowId" not in json.loads(mappings.calls.last.request.read())

        respx.post(f"{ROOT}/search/jql").mock(
            return_value=httpx.Response(200, json={"issues": [{"id": "1"}], "nextPageToken": None})
        )
        assert await dialect.security_level_has_issues(level_name='Se"cret', project_keys=("CLS",)) is True
        respx.post(f"{ROOT}/search/jql").mock(return_value=httpx.Response(200, json={"issues": []}))
        assert await dialect.security_level_has_issues(level_name="Open") is False

        respx.get(f"{ROOT}/field/1/context").mock(return_value=httpx.Response(200, json=_paginated([])))
        assert await dialect.field_option_maps("1") == ({}, {})
        respx.get(f"{ROOT}/screens/1/tabs").mock(return_value=httpx.Response(200, json=[]))
        assert await dialect.screen_tab_ids("1") == {}
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_find_named_id_kinds_and_errors():
    dialect = _dialect(api="v1")
    try:
        respx.get(f"{ROOT}/field/search").mock(
            return_value=httpx.Response(
                200,
                json=_paginated(
                    [
                        {"id": "summary", "name": "Summary"},
                        {"id": "customfield_1", "name": "Cost"},
                        {"id": "customfield_2", "name": "cost"},
                    ]
                ),
            )
        )
        with pytest.raises(ConfigurationError, match="multiple"):
            await dialect.find_named_id("custom_field", "COST")
        assert await dialect.find_named_id("custom_field", "Cost") == "customfield_1"

        respx.get(f"{ROOT}/issuesecurityschemes").mock(
            return_value=httpx.Response(200, json={"issueSecuritySchemes": [{"id": 1, "name": "Sec"}, "skip"]})
        )
        assert await dialect.find_named_id("security_scheme", "Sec") == "1"
        respx.get(f"{ROOT}/issuesecurityschemes").mock(return_value=httpx.Response(200, json=["nope"]))
        assert await dialect.find_named_id("security_scheme", "Sec") is None

        respx.get(url__regex=rf"^{ROOT}/permissionscheme($|\?)").mock(
            return_value=httpx.Response(200, json={"permissionSchemes": [{"id": 4, "name": "P"}, "skip"]})
        )
        assert await dialect.find_named_id("permission_scheme", "p") == "4"
        respx.get(url__regex=rf"^{ROOT}/permissionscheme($|\?)").mock(return_value=httpx.Response(200, json={}))
        assert await dialect.find_named_id("permission_scheme", "p") is None

        respx.get(f"{ROOT}/fieldconfiguration").mock(
            return_value=httpx.Response(200, json=_paginated([{"id": 1, "name": "FC"}]))
        )
        respx.get(f"{ROOT}/fieldconfiguration/1/fields").mock(return_value=httpx.Response(200, json=_paginated([])))
        assert await dialect.find_named_id("field_configuration", "FC") == "1"

        respx.get(f"{ROOT}/fieldconfigurationscheme").mock(
            return_value=httpx.Response(200, json=_paginated([{"id": 2, "name": "FCS"}]))
        )
        respx.get(f"{ROOT}/fieldconfigurationscheme/mapping").mock(
            return_value=httpx.Response(200, json=_paginated([]))
        )
        assert await dialect.find_named_id("field_configuration_scheme", "FCS") == "2"

        respx.get(f"{ROOT}/screens").mock(
            return_value=httpx.Response(200, json=_paginated(["skip", {"id": 8, "name": "Scr"}]))
        )
        assert await dialect.find_named_id("screen", "scr") == "8"
        with pytest.raises(ConfigurationError, match="unknown object kind"):
            await dialect.find_named_id("nope", "x")
        assert await dialect.find_named_id("screen", "missing") is None
    finally:
        await _close(dialect)


def test_module_helpers_cover_error_classifiers():
    hidden = _unassociated_fields_as_hidden({}, frozenset({"summary"}))
    assert hidden["summary"].hidden is True
    assert _as_api_int("12") == 12
    assert _as_api_int("abc") == "abc"
    assert _field_scheme_required({"parameters": {"isRequired": True}}) is True
    assert _field_scheme_required({"workTypeParameters": [None, {"isRequired": True}]}) is True
    assert _field_scheme_required({}) is False

    exc = BadRequestError("msg", status_code=400, body='{"errorMessages":["x"]}')
    assert _transport_body(exc).startswith("{")
    exc2 = TransportError("only-message", status_code=400, body=None)
    assert _transport_body(exc2) == "only-message"
    bare = TransportError.__new__(TransportError)
    Exception.__init__(bare)
    bare.body = None
    assert _transport_body(bare) == ""

    assert _failed_field_rows("nope") is None
    assert _failed_field_rows("{") is None
    assert _failed_field_rows('{"results": "x"}') is None
    assert _failed_field_rows(
        '{"results": ["skip", {"success": true}, {"success": false, "fieldId": "a", "error": "e"}, {"success": false}]}'
    ) == {"a": "e"}

    retired = TransportError(
        "x",
        status_code=400,
        body="Cannot create a new field configuration. Please use Field Scheme instead.",
    )
    assert _is_retired_field_configuration_error(retired) is True
    assert _is_retired_field_configuration_error(TransportError("x", status_code=500, body="")) is False
    wrapped = _maybe_wrap_retired_field_configuration(retired)
    assert isinstance(wrapped, ConfigurationError)
    other = TransportError("x", status_code=400, body="other")
    assert _maybe_wrap_retired_field_configuration(other) is other

    assert _is_duplicate_member_400(TransportError("x", status_code=500, body="{}")) is False
    assert _is_duplicate_member_400(TransportError("x", status_code=400, body="plain")) is False
    assert _is_duplicate_member_400(TransportError("x", status_code=400, body="{")) is False
    assert _is_duplicate_member_400(TransportError("x", status_code=400, body="[1]")) is False
    assert _is_duplicate_member_400(TransportError("x", status_code=400, body='{"errorMessages": []}')) is False
    assert (
        _is_duplicate_member_400(TransportError("x", status_code=400, body='{"errorMessages": ["nope"], "errors": {}}'))
        is False
    )
    assert (
        _is_duplicate_member_400(
            TransportError(
                "x",
                status_code=400,
                body='{"errorMessages": ["already exists"], "errors": {"a": "b"}}',
            )
        )
        is False
    )
    assert (
        _is_duplicate_member_400(
            TransportError("x", status_code=400, body='{"errorMessages": ["already exists"], "errors": {}}')
        )
        is True
    )
    # JSON that is not a dict after the first brace — `{` inside a string array start.
    assert _is_duplicate_member_400(TransportError("x", status_code=400, body='{"errorMessages": "x"}')) is False
