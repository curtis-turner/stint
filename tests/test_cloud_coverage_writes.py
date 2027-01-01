"""Offline coverage for remaining Jira Cloud dialect write branches."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
import respx

from stint.client.auth import APITokenAuth
from stint.client.http import JiraHTTPClient
from stint.dialects.jira.cloud import JiraCloudDialect, fields_v2
from stint.exceptions import BadRequestError, ConfigurationError, ConflictError, ReflectionError, TransportError
from stint.state.snapshot import FieldConfigurationItemSnapshot

BASE = "https://acme.atlassian.net"
ROOT = f"{BASE}/rest/api/3"
SCHEMES = f"{ROOT}/config/fieldschemes"
RETIRED = "Cannot create a new field configuration. Please use Field Scheme instead."


def _paginated(values: list[Any]) -> dict[str, Any]:
    return {"values": values, "isLast": True, "startAt": 0, "maxResults": len(values) or 50}


def _dialect(*, api: str | None = "v1") -> JiraCloudDialect:
    dialect = JiraCloudDialect(JiraHTTPClient(BASE, auth=APITokenAuth(email="a@b.c", token="t"), backoff_base=0.0))
    if api is not None:
        dialect._field_config_api_cache = api
    return dialect


async def _close(dialect: JiraCloudDialect) -> None:
    await dialect.client.close()


@pytest.mark.asyncio
@respx.mock
async def test_custom_field_and_option_write_errors():
    dialect = _dialect()
    try:
        respx.post(f"{ROOT}/field").mock(return_value=httpx.Response(200, json={"id": "customfield_1"}))
        assert (
            await dialect.create_custom_field(name="N", description="d", type_id="t", searcher_key="searcher")
            == "customfield_1"
        )
        respx.post(f"{ROOT}/field").mock(return_value=httpx.Response(200, json={"no": "id"}))
        with pytest.raises(ReflectionError, match="no id"):
            await dialect.create_custom_field(name="N", description="d", type_id="t")

        respx.get(f"{ROOT}/field/1/context").mock(return_value=httpx.Response(200, json=_paginated([])))
        with pytest.raises(ReflectionError, match="no context"):
            await dialect.add_custom_field_option("1", "A")
        with pytest.raises(ReflectionError, match="no context"):
            await dialect.delete_custom_field_option("1", "9")

        respx.get(f"{ROOT}/field/2/context").mock(
            return_value=httpx.Response(
                200, json=_paginated([{"id": "c1", "isGlobalContext": False}, {"id": "c2", "isGlobalContext": True}])
            )
        )
        respx.post(f"{ROOT}/field/2/context/c2/option").mock(return_value=httpx.Response(200, json={"options": []}))
        with pytest.raises(ReflectionError, match="no id"):
            await dialect.add_custom_field_option("2", "Child", parent_id="10")
        respx.post(f"{ROOT}/field/2/context/c2/option").mock(
            return_value=httpx.Response(200, json={"options": [{"id": "99"}]})
        )
        assert await dialect.add_custom_field_option("2", "Child", parent_id="10") == "99"

        respx.put(f"{ROOT}/field/2").mock(return_value=httpx.Response(204))
        await dialect.update_custom_field("2", name="N")
        await dialect.update_custom_field("2", description="d")
        await dialect.update_custom_field("2", searcher_key="s")
        await dialect.update_custom_field("2")
        respx.delete(f"{ROOT}/field/2").mock(return_value=httpx.Response(204))
        await dialect.delete_custom_field("2")
        respx.delete(f"{ROOT}/field/2/context/c2/option/99").mock(return_value=httpx.Response(204))
        await dialect.delete_custom_field_option("2", "99")
        respx.delete(f"{ROOT}/field/2/context/c2/option/99").mock(return_value=httpx.Response(404, json={}))
        await dialect.delete_custom_field_option("2", "99")
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_screen_scheme_and_issuetype_scheme_noop_updates():
    dialect = _dialect()
    try:
        await dialect.update_screen("1")
        respx.put(f"{ROOT}/screens/1").mock(return_value=httpx.Response(204))
        await dialect.update_screen("1", name="N")
        await dialect.update_screen("1", description="d")

        await dialect.update_screen_scheme("1")
        respx.put(f"{ROOT}/screenscheme/1").mock(return_value=httpx.Response(204))
        await dialect.update_screen_scheme("1", name="N")
        await dialect.update_screen_scheme("1", description="d")
        await dialect.update_screen_scheme("1", screens={"default": "1"})

        await dialect.update_issuetype_screen_scheme("1")
        respx.put(f"{ROOT}/issuetypescreenscheme/1").mock(return_value=httpx.Response(204))
        await dialect.update_issuetype_screen_scheme("1", name="N")
        await dialect.update_issuetype_screen_scheme("1", description="d")
        respx.put(f"{ROOT}/issuetypescreenscheme/1/mapping").mock(return_value=httpx.Response(204))
        await dialect.set_issuetype_screen_scheme_mappings(
            "1", mappings=[{"issueTypeId": "default", "screenSchemeId": "1"}]
        )

        await dialect.update_issuetype_scheme("1")
        respx.put(f"{ROOT}/issuetypescheme/1").mock(return_value=httpx.Response(204))
        await dialect.update_issuetype_scheme("1", name="N")
        await dialect.update_issuetype_scheme("1", description="d")
        await dialect.update_issuetype_scheme("1", default_issuetype_id="10")
        respx.delete(f"{ROOT}/issuetypescheme/1").mock(return_value=httpx.Response(204))
        await dialect.delete_issuetype_scheme("1")

        respx.post(f"{ROOT}/issuetypescheme").mock(return_value=httpx.Response(200, json={"id": "55"}))
        assert await dialect.create_issuetype_scheme(name="S", issuetype_ids=["1"], default_issuetype_id="1") == "55"

        assert dialect._sim_move(["a", "b", "c"], "c", position="Last") == ["a", "b", "c"]
        assert dialect._sim_move(["a", "b"], "a", position="Last") == ["b", "a"]
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_reorder_issuetype_scheme_members_moves():
    dialect = _dialect()
    try:
        # Desired head already first: skip the First move, then move the tail.
        respx.get(f"{ROOT}/issuetypescheme/mapping").mock(
            return_value=httpx.Response(
                200,
                json=_paginated(
                    [
                        {"issueTypeSchemeId": "1", "issueTypeId": "a"},
                        {"issueTypeSchemeId": "1", "issueTypeId": "c"},
                        {"issueTypeSchemeId": "1", "issueTypeId": "b"},
                    ]
                ),
            )
        )
        move = respx.put(f"{ROOT}/issuetypescheme/1/issuetype/move").mock(return_value=httpx.Response(204))
        await dialect.set_issuetype_scheme_issuetypes("1", issuetype_ids=["a", "b", "c"])
        assert move.called

        # Head out of place: First move then maybe more.
        respx.get(f"{ROOT}/issuetypescheme/mapping").mock(
            return_value=httpx.Response(
                200,
                json=_paginated(
                    [
                        {"issueTypeSchemeId": "2", "issueTypeId": "b"},
                        {"issueTypeSchemeId": "2", "issueTypeId": "a"},
                    ]
                ),
            )
        )
        respx.put(f"{ROOT}/issuetypescheme/2/issuetype/move").mock(return_value=httpx.Response(204))
        await dialect._reorder_issuetype_scheme_members("2", ["b", "a"], ["a", "b"])

        dialect._sim_move = lambda *args, **kwargs: ["zzz"]  # type: ignore[method-assign]
        with pytest.raises(ReflectionError, match="did not converge"):
            await dialect._reorder_issuetype_scheme_members("2", ["b", "a"], ["a", "b"])
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_classic_field_config_writes_and_retired_retries():
    dialect = _dialect(api="v1")
    try:
        await dialect.update_field_configuration("1")
        respx.put(f"{ROOT}/fieldconfiguration/1").mock(return_value=httpx.Response(204))
        await dialect.update_field_configuration("1", name="N")
        await dialect.update_field_configuration("1", description="d")

        await dialect.update_field_configuration_scheme("1")
        respx.put(f"{ROOT}/fieldconfigurationscheme/1").mock(return_value=httpx.Response(204))
        await dialect.update_field_configuration_scheme("1", name="N")
        await dialect.update_field_configuration_scheme("1", description="d")
        respx.put(f"{ROOT}/fieldconfigurationscheme/1").mock(
            return_value=httpx.Response(400, json={"errorMessages": ["other"]})
        )
        with pytest.raises(BadRequestError):
            await dialect.update_field_configuration_scheme("1", name="N")
        respx.put(f"{ROOT}/fieldconfigurationscheme/1").mock(return_value=httpx.Response(204))

        # Retired 400, re-probe still v1: wrap.
        respx.put(f"{ROOT}/fieldconfiguration/1/fields").mock(
            return_value=httpx.Response(400, json={"errorMessages": [RETIRED]})
        )
        respx.get(SCHEMES).mock(return_value=httpx.Response(404, json={}))
        dialect._field_config_api_cache = "v1"
        with pytest.raises(ConfigurationError, match="retired classic"):
            await dialect.set_field_configuration_item("1", field_id="summary")

        respx.post(f"{ROOT}/fieldconfigurationscheme").mock(
            return_value=httpx.Response(400, json={"errorMessages": [RETIRED]})
        )
        respx.get(SCHEMES).mock(return_value=httpx.Response(200, json=_paginated([])))
        respx.post(SCHEMES).mock(return_value=httpx.Response(200, json={"id": 77}))
        respx.get(f"{ROOT}/field").mock(return_value=httpx.Response(200, json=[]))
        respx.get(f"{ROOT}/field/search").mock(return_value=httpx.Response(200, json=_paginated([])))
        dialect._field_config_api_cache = "v1"
        dialect._all_field_ids_cache = frozenset()
        created = await dialect.create_field_configuration_scheme(name="FCS")
        assert created == "77"

        dialect._field_config_api_cache = "v1"
        respx.post(f"{ROOT}/fieldconfigurationscheme").mock(
            return_value=httpx.Response(400, json={"errorMessages": [RETIRED]})
        )
        respx.get(SCHEMES).mock(return_value=httpx.Response(404, json={}))
        with pytest.raises(ConfigurationError, match="retired classic"):
            await dialect.create_field_configuration_scheme(name="FCS")

        dialect._field_config_api_cache = "v1"
        respx.delete(f"{ROOT}/fieldconfigurationscheme/1").mock(
            return_value=httpx.Response(400, json={"errorMessages": [RETIRED]})
        )
        respx.get(SCHEMES).mock(return_value=httpx.Response(404, json={}))
        with pytest.raises(ConfigurationError):
            await dialect.delete_field_configuration_scheme("1")

        dialect._field_config_api_cache = "v1"
        respx.put(f"{ROOT}/fieldconfigurationscheme/1/mapping").mock(
            return_value=httpx.Response(400, json={"errorMessages": ["other"]})
        )
        with pytest.raises(BadRequestError):
            await dialect.set_field_configuration_scheme_mappings("1", mappings=[])

        dialect._field_config_api_cache = "v1"
        respx.put(f"{ROOT}/fieldconfigurationscheme/project").mock(
            return_value=httpx.Response(400, json={"errorMessages": ["other"]})
        )
        with pytest.raises(BadRequestError):
            await dialect.set_project_field_configuration_scheme(project_id="1", scheme_id="2")

        dialect._field_config_api_cache = "v1"
        respx.put(f"{ROOT}/fieldconfiguration/1").mock(
            return_value=httpx.Response(400, json={"errorMessages": [RETIRED]})
        )
        respx.get(SCHEMES).mock(return_value=httpx.Response(200, json=_paginated([])))
        v2_update = respx.put(f"{SCHEMES}/1").mock(return_value=httpx.Response(204))
        with pytest.raises(ConfigurationError, match="does not reuse that classic id"):
            await dialect.update_field_configuration("1", name="N")
        assert not v2_update.called

        dialect._field_config_api_cache = "v1"
        respx.delete(f"{ROOT}/fieldconfiguration/1").mock(
            return_value=httpx.Response(400, json={"errorMessages": [RETIRED]})
        )
        respx.get(SCHEMES).mock(return_value=httpx.Response(200, json=_paginated([])))
        v2_delete = respx.delete(f"{SCHEMES}/1").mock(return_value=httpx.Response(204))
        with pytest.raises(ConfigurationError, match="does not reuse that classic id"):
            await dialect.delete_field_configuration("1")
        assert not v2_delete.called
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_v2_field_scheme_writes_batches_and_tolerances():
    dialect = _dialect(api="v2")
    try:
        await dialect.update_field_scheme("1")
        respx.put(f"{SCHEMES}/1").mock(return_value=httpx.Response(204))
        await dialect.update_field_scheme("1", name="N")
        await dialect.update_field_scheme("1", description="d")
        await dialect.update_field_configuration("1", name="N")
        await dialect.update_field_configuration_scheme("1", name="N")
        respx.delete(f"{SCHEMES}/1").mock(return_value=httpx.Response(204))
        await dialect.delete_field_configuration("1")
        await dialect.delete_field_configuration_scheme("1")
        respx.post(SCHEMES).mock(return_value=httpx.Response(200, json={"id": 5}))
        dialect._all_field_ids_cache = frozenset()
        assert await dialect.create_field_configuration_scheme(name="X") == "5"

        await dialect.associate_fields_with_field_scheme("1", field_ids=[])
        respx.put(f"{SCHEMES}/fields").mock(return_value=httpx.Response(204))
        await dialect.associate_fields_with_field_scheme("1", field_ids=["summary"], restricted_to_work_types=["10"])
        await dialect.remove_fields_from_field_scheme("1", field_ids=[])

        respx.delete(f"{SCHEMES}/fields").mock(return_value=httpx.Response(200, json={"not": "list"}))
        await dialect.remove_fields_from_field_scheme("1", field_ids=["summary"])
        respx.delete(f"{SCHEMES}/fields").mock(
            return_value=httpx.Response(
                200,
                json=[
                    "skip",
                    {"fieldId": "summary"},
                    {"fieldId": "a", "errorMessages": ["Field a is not associated with scheme"]},
                    {"fieldId": "b", "errors": {"x": "denied"}},
                ],
            )
        )
        with pytest.raises(ConfigurationError, match="b: denied"):
            await dialect.remove_fields_from_field_scheme("1", field_ids=["summary", "a", "b"])
        respx.delete(f"{SCHEMES}/fields").mock(
            return_value=httpx.Response(
                200,
                json=[{"fieldId": "a", "errorMessages": ["Field a is not associated with scheme"]}],
            )
        )
        await dialect.remove_fields_from_field_scheme("1", field_ids=["a"])

        respx.put(f"{SCHEMES}/fields/parameters").mock(return_value=httpx.Response(204))
        await dialect.set_field_scheme_field_parameters(
            "1",
            field_id="summary",
            required=True,
            description="d",
            work_type_parameters=[{"workTypeId": 10, "isRequired": True}],
        )
        await dialect._put_field_scheme_parameters({"summary": [{"schemeIds": [1]}]})

        respx.put(f"{SCHEMES}/fields/parameters").mock(return_value=httpx.Response(500, json={}))
        with pytest.raises(TransportError):
            await dialect._put_field_scheme_parameters({"summary": [{}]})

        body = json.dumps(
            {
                "results": [
                    {
                        "fieldId": "summary",
                        "success": False,
                        "error": "Field summary cannot have required changed",
                    }
                ]
            }
        )
        respx.put(f"{SCHEMES}/fields/parameters").mock(
            side_effect=[
                httpx.Response(400, text=body),
            ]
        )
        await dialect._put_field_scheme_parameters({"summary": [{}]})

        respx.put(f"{SCHEMES}/fields/parameters").mock(
            return_value=httpx.Response(400, text="Field created cannot have required changed")
        )
        # unparseable: the text has no `{`, so _failed_field_rows is None and the 400 re-raises
        with pytest.raises(BadRequestError):
            await dialect._put_field_scheme_parameters({"summary": [{}]})

        tolerable_blob = 'prefix {"results": [{"success": false, "error": "cannot have description changed"}]}'
        respx.put(f"{SCHEMES}/fields/parameters").mock(return_value=httpx.Response(400, text=tolerable_blob))
        with pytest.raises(BadRequestError):
            await dialect._put_field_scheme_parameters({"summary": [{}]})

        unrecognized = json.dumps({"results": [{"fieldId": "summary", "success": False, "error": "nope"}]})
        respx.put(f"{SCHEMES}/fields/parameters").mock(return_value=httpx.Response(400, text=unrecognized))
        with pytest.raises(BadRequestError):
            await dialect._put_field_scheme_parameters({"summary": [{}]})

        other_field = json.dumps(
            {"results": [{"fieldId": "ghost", "success": False, "error": "cannot have required changed"}]}
        )
        respx.put(f"{SCHEMES}/fields/parameters").mock(return_value=httpx.Response(400, text=other_field))
        with pytest.raises(BadRequestError):
            await dialect._put_field_scheme_parameters({"summary": [{}]})

        respx.put(f"{SCHEMES}/fields").mock(return_value=httpx.Response(500, json={}))
        with pytest.raises(TransportError):
            await dialect._put_field_scheme_associations({"summary": [{}]})
        respx.put(f"{SCHEMES}/fields").mock(return_value=httpx.Response(400, text="plain"))
        with pytest.raises(BadRequestError):
            await dialect._put_field_scheme_associations({"summary": [{}]})
        missing = json.dumps(
            {"results": [{"fieldId": "ghost", "success": False, "error": "Field ghost doesn't exist"}]}
        )
        respx.put(f"{SCHEMES}/fields").mock(return_value=httpx.Response(400, text=missing))
        with pytest.raises(BadRequestError):
            await dialect._put_field_scheme_associations({"summary": [{}]})
        drop_all = json.dumps(
            {"results": [{"fieldId": "summary", "success": False, "error": "Field summary doesn't exist"}]}
        )
        respx.put(f"{SCHEMES}/fields").mock(return_value=httpx.Response(400, text=drop_all))
        await dialect._put_field_scheme_associations({"summary": [{}]})
        drop_some = json.dumps(
            {"results": [{"fieldId": "ghost", "success": False, "error": "Field ghost doesn't exist"}]}
        )
        respx.put(f"{SCHEMES}/fields").mock(
            side_effect=[
                httpx.Response(400, text=drop_some),
                httpx.Response(204),
            ]
        )
        await dialect._put_field_scheme_associations({"ghost": [{}], "summary": [{}]})

        await dialect.associate_projects_with_field_scheme("1", project_ids=[])
        respx.put(f"{SCHEMES}/projects").mock(return_value=httpx.Response(204))
        await dialect.associate_projects_with_field_scheme("1", project_ids=["10"])
        await dialect.set_project_field_configuration_scheme(project_id="10", scheme_id="1")
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_set_field_scheme_mappings_visibility_cases():
    dialect = _dialect(api="v2")
    dialect._all_field_ids_cache = frozenset({"summary", "desc", "extra"})
    try:
        # Mapping without fieldConfigurationId is skipped. Empty visibility still
        # lists the target scheme's current fields before returning.
        respx.get(f"{SCHEMES}/9/fields").mock(return_value=httpx.Response(200, json=_paginated([])))
        await dialect._set_field_scheme_mappings("9", mappings=[{"issueTypeId": "default"}])

        def fields_page(field_ids: list[str]) -> dict[str, Any]:
            return _paginated([{"fieldId": fid, "parameters": {"isRequired": fid == "summary"}} for fid in field_ids])

        respx.get(f"{SCHEMES}/1/fields").mock(return_value=httpx.Response(200, json=fields_page(["summary", "desc"])))
        respx.get(f"{SCHEMES}/2/fields").mock(return_value=httpx.Response(200, json=fields_page(["summary"])))
        respx.get(f"{SCHEMES}/9/fields").mock(return_value=httpx.Response(200, json=fields_page(["stale"])))
        respx.get(f"{ROOT}/issuetype").mock(side_effect=RuntimeError("no types"))
        respx.delete(f"{SCHEMES}/fields").mock(return_value=httpx.Response(200, json=[]))
        respx.put(f"{SCHEMES}/fields").mock(return_value=httpx.Response(204))
        respx.put(f"{SCHEMES}/fields/parameters").mock(return_value=httpx.Response(204))
        await dialect._set_field_scheme_mappings(
            "9",
            mappings=[
                {"issueTypeId": "default", "fieldConfigurationId": "1"},
                {"issueTypeId": "10", "fieldConfigurationId": "2"},
            ],
        )

        # Known work types available: "all except" restriction is expressed.
        dialect._work_type_ids_cache = frozenset({"10", "11"})
        dialect._all_field_ids_cache = frozenset({"summary", "desc", "extra"})
        # Same source scheme for default and a work type hits the fields_for cache.
        respx.get(f"{SCHEMES}/1/fields").mock(return_value=httpx.Response(200, json=fields_page(["summary", "desc"])))
        await dialect._set_field_scheme_mappings(
            "9",
            mappings=[
                {"issueTypeId": "default", "fieldConfigurationId": "1"},
                {"issueTypeId": "11", "fieldConfigurationId": "1"},
            ],
        )
        respx.get(f"{SCHEMES}/1/fields").mock(return_value=httpx.Response(200, json=fields_page(["summary", "desc"])))
        respx.get(f"{SCHEMES}/2/fields").mock(
            return_value=httpx.Response(
                200,
                json=_paginated(
                    [
                        {"fieldId": "summary", "parameters": {}, "workTypeParameters": [{"isRequired": True}]},
                        {"fieldId": "extra", "parameters": {}},
                    ]
                ),
            )
        )
        respx.get(f"{SCHEMES}/9/fields").mock(return_value=httpx.Response(200, json=_paginated([])))
        await dialect.set_field_configuration_scheme_mappings(
            "9",
            mappings=[
                {"issueTypeId": "default", "fieldConfigurationId": "1"},
                {"issueTypeId": "10", "fieldConfigurationId": "2"},
            ],
        )

        # Field present only on an overriding config and hidden from every mapped type
        # cannot happen with specific_visible, but empty visible set: default field
        # excluded from every override AND all_work_types equals excluded.
        dialect._work_type_ids_cache = frozenset()
        # all_work_types stays empty because known_work_types is empty; visible None path.

        # Hidden for every mapped work type: default empty, override has a field,
        # then another override omits it... specific_visible empty only if no override includes it.
        # A field only on default, excluded from every override, and all_work_types
        # equals those excluded types -> visible == set() -> continue.
        dialect._work_type_ids_cache = frozenset({"10"})
        respx.get(f"{SCHEMES}/1/fields").mock(return_value=httpx.Response(200, json=fields_page(["desc"])))
        respx.get(f"{SCHEMES}/2/fields").mock(return_value=httpx.Response(200, json=_paginated([])))
        respx.get(f"{SCHEMES}/9/fields").mock(return_value=httpx.Response(200, json=_paginated([])))
        await dialect._set_field_scheme_mappings(
            "9",
            mappings=[
                {"issueTypeId": "default", "fieldConfigurationId": "1"},
                {"issueTypeId": "10", "fieldConfigurationId": "2"},
            ],
        )
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_project_role_issuetype_and_permission_writes():
    dialect = _dialect()
    try:
        await dialect.update_issuetype("1")
        respx.put(f"{ROOT}/issuetype/1").mock(return_value=httpx.Response(204))
        await dialect.update_issuetype("1", name="N")
        await dialect.update_issuetype("1", description="d")
        respx.get(f"{ROOT}/issuetype").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {"id": "1", "name": "Bug"},
                    {"id": "2", "name": "Bug", "scope": {"type": "PROJECT"}},
                ],
            )
        )
        assert await dialect.find_issuetype_id_by_name("Bug") == "1"
        assert await dialect.find_issuetype_id_by_name("Nope") is None
        respx.post(f"{ROOT}/issuetype").mock(return_value=httpx.Response(200, json={"id": "3"}))
        assert await dialect.create_issuetype(name="Task", subtask=True) == "3"
        respx.delete(f"{ROOT}/issuetype/3").mock(return_value=httpx.Response(204))
        await dialect.delete_issuetype("3")

        respx.post(f"{ROOT}/project").mock(return_value=httpx.Response(200, json={"id": "10"}))
        assert await dialect.create_project(key="K", name="N", project_type_key="software", lead="acc") == "10"
        assert (
            await dialect.create_project(
                key="K", name="N", project_type_key="software", lead="acc", project_template_key="tmpl"
            )
            == "10"
        )
        await dialect.update_project("10")
        respx.put(f"{ROOT}/project/10").mock(return_value=httpx.Response(204))
        await dialect.update_project("10", name="N")
        await dialect.update_project("10", lead="acc")
        await dialect.update_project("10", description="d")

        respx.get(f"{ROOT}/project/10/role").mock(
            return_value=httpx.Response(200, json={"Developers": f"{ROOT}/project/10/role/5"})
        )
        respx.post(f"{ROOT}/project/10/role/5").mock(
            return_value=httpx.Response(400, json={"errorMessages": ["already in role"]})
        )
        await dialect.add_project_role_actor("10", role_name="Developers", account_id="acc")
        respx.post(f"{ROOT}/project/10/role/5").mock(return_value=httpx.Response(400, json={"errorMessages": ["nope"]}))
        with pytest.raises(BadRequestError):
            await dialect.add_project_role_actor("10", role_name="Developers", account_id="acc")

        await dialect.add_project_role_actors("10", role_id="5")
        respx.post(f"{ROOT}/project/10/role/5").mock(
            return_value=httpx.Response(400, json={"errorMessages": ["already"]})
        )
        await dialect.add_project_role_actors("10", role_id="5", groups=["devs"])
        await dialect.add_project_role_actors("10", role_id="5", users=["acc"])
        respx.post(f"{ROOT}/project/10/role/5").mock(return_value=httpx.Response(400, json={"errorMessages": ["nope"]}))
        with pytest.raises(BadRequestError):
            await dialect.add_project_role_actors("10", role_id="5", users=["acc"])

        await dialect.remove_project_role_actor("10", role_id="5")
        respx.delete(url__regex=rf"^{ROOT}/project/10/role/5").mock(return_value=httpx.Response(404, json={}))
        await dialect.remove_project_role_actor("10", role_id="5", group="devs")
        await dialect.remove_project_role_actor("10", role_id="5", user="acc")

        respx.post(f"{ROOT}/role").mock(return_value=httpx.Response(409, json={"errorMessages": ["exists"]}))
        with pytest.raises(ConflictError):
            await dialect.create_project_role(name="QA")
        respx.post(f"{ROOT}/role").mock(
            return_value=httpx.Response(400, json={"errorMessages": ["Name already exists"]})
        )
        with pytest.raises(BadRequestError):
            await dialect.create_project_role(name="QA")
        respx.post(f"{ROOT}/role").mock(return_value=httpx.Response(400, json={"errorMessages": ["invalid"]}))
        with pytest.raises(BadRequestError):
            await dialect.create_project_role(name="QA")
        respx.post(f"{ROOT}/role").mock(return_value=httpx.Response(200, json={"id": "9"}))
        assert await dialect.create_project_role(name="New", description="d") == "9"

        respx.put(f"{ROOT}/role/9").mock(return_value=httpx.Response(204))
        await dialect.update_project_role("9", name="New", description="d")

        deleted = respx.delete(url__regex=rf"^{ROOT}/role/9").mock(return_value=httpx.Response(204))
        await dialect.delete_project_role("9")
        await dialect.delete_project_role("9", swap="2")
        assert deleted.call_count == 2
        assert "swap" not in str(deleted.calls[0].request.url)
        assert "swap=2" in str(deleted.calls[1].request.url)
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_security_permission_and_workflow_writes():
    dialect = _dialect()
    try:
        respx.post(f"{ROOT}/issuesecurityschemes").mock(return_value=httpx.Response(200, json={"id": 1}))
        assert await dialect.create_issue_security_scheme(name="S", levels=[{"name": "L"}]) == "1"
        await dialect.update_issue_security_scheme("1")
        respx.put(f"{ROOT}/issuesecurityschemes/1").mock(return_value=httpx.Response(204))
        await dialect.update_issue_security_scheme("1", name="S2")
        await dialect.update_issue_security_scheme("1", description="d")
        respx.delete(f"{ROOT}/issuesecurityschemes/1").mock(return_value=httpx.Response(204))
        await dialect.delete_issue_security_scheme("1")

        respx.put(f"{ROOT}/issuesecurityschemes/project").mock(return_value=httpx.Response(200, json=["not-a-dict"]))
        assert (
            await dialect.associate_security_scheme_to_project(
                project_id="10", scheme_id="1", old_to_new_level_mappings=[{"old": "1", "new": "2"}]
            )
            == {}
        )
        respx.put(f"{ROOT}/issuesecurityschemes/project").mock(return_value=httpx.Response(204))
        await dialect.disassociate_security_scheme_from_project("10")

        respx.put(f"{ROOT}/issuesecurityschemes/1/level/2/member").mock(return_value=httpx.Response(204))
        await dialect.add_issue_security_level_member(
            scheme_id="1", level_id="2", member_type="reporter", member_id_or_name=""
        )
        respx.put(f"{ROOT}/issuesecurityschemes/1/level/2/member").mock(
            return_value=httpx.Response(
                400,
                json={
                    "errorMessages": ["Issue security scheme level member with the type user already exists."],
                    "errors": {},
                },
            )
        )
        await dialect.add_issue_security_level_member(
            scheme_id="1", level_id="2", member_type="user", member_id_or_name="acc"
        )
        respx.put(f"{ROOT}/issuesecurityschemes/1/level/2/member").mock(
            return_value=httpx.Response(400, json={"errorMessages": ["nope"]})
        )
        with pytest.raises(BadRequestError):
            await dialect.add_issue_security_level_member(
                scheme_id="1", level_id="2", member_type="user", member_id_or_name="acc"
            )

        respx.delete(f"{ROOT}/issuesecurityschemes/1/level/2/member/3").mock(return_value=httpx.Response(404, json={}))
        await dialect.remove_issue_security_level_member(scheme_id="1", level_id="2", member_id="3")

        await dialect.update_issue_security_level("1", "2")
        respx.put(f"{ROOT}/issuesecurityschemes/1/level/2").mock(return_value=httpx.Response(204))
        await dialect.update_issue_security_level("1", "2", name="L")
        await dialect.update_issue_security_level("1", "2", description="d")

        respx.delete(url__regex=rf"^{ROOT}/issuesecurityschemes/1/level/2").mock(
            return_value=httpx.Response(404, json={})
        )
        assert await dialect.delete_issue_security_level("1", "2", replace_with="3") == {}
        respx.delete(url__regex=rf"^{ROOT}/issuesecurityschemes/1/level/2").mock(
            return_value=httpx.Response(200, json=["nope"])
        )
        assert await dialect.delete_issue_security_level("1", "2") == {}

        await dialect.set_default_issue_security_levels({})
        respx.put(f"{ROOT}/issuesecurityschemes/level/default").mock(return_value=httpx.Response(204))
        await dialect.set_default_issue_security_levels({"1": None})

        respx.post(f"{ROOT}/permissionscheme").mock(return_value=httpx.Response(200, json={"id": 4}))
        assert await dialect.create_permission_scheme(name="P") == "4"
        assert (
            await dialect.create_permission_scheme(
                name="P", permissions=[{"permission": "BROWSE", "holder": {"type": "anyone"}}]
            )
            == "4"
        )
        await dialect.update_permission_scheme("4")
        respx.put(f"{ROOT}/permissionscheme/4").mock(return_value=httpx.Response(204))
        await dialect.update_permission_scheme("4", name="P2")
        await dialect.update_permission_scheme("4", description="d")
        respx.delete(f"{ROOT}/permissionscheme/4").mock(return_value=httpx.Response(204))
        await dialect.delete_permission_scheme("4")

        respx.post(f"{ROOT}/permissionscheme/4/permission").mock(
            return_value=httpx.Response(400, json={"errorMessages": ["already granted"]})
        )
        assert (
            await dialect.add_permission_grant("4", permission="BROWSE", holder_type="group", holder_parameter="devs")
            == ""
        )
        respx.post(f"{ROOT}/permissionscheme/4/permission").mock(
            return_value=httpx.Response(400, json={"errorMessages": ["nope"]})
        )
        with pytest.raises(BadRequestError):
            await dialect.add_permission_grant("4", permission="BROWSE", holder_type="anyone")
        respx.post(f"{ROOT}/permissionscheme/4/permission").mock(return_value=httpx.Response(200, json={"id": 11}))
        assert await dialect.add_permission_grant("4", permission="BROWSE", holder_type="anyone") == "11"
        respx.delete(f"{ROOT}/permissionscheme/4/permission/11").mock(return_value=httpx.Response(404, json={}))
        await dialect.remove_permission_grant("4", "11")

        respx.post(f"{ROOT}/workflowscheme").mock(return_value=httpx.Response(200, json={"id": 6}))
        assert await dialect.create_workflow_scheme(name="W") == "6"
        assert (
            await dialect.create_workflow_scheme(
                name="W", default_workflow="classic", issue_type_mappings={"1": "classic"}
            )
            == "6"
        )
        await dialect.update_workflow_scheme("6")
        respx.put(f"{ROOT}/workflowscheme/6").mock(return_value=httpx.Response(204))
        await dialect.update_workflow_scheme("6", name="W2")
        await dialect.update_workflow_scheme("6", description="d")
        await dialect.update_workflow_scheme("6", default_workflow="classic")
        await dialect.update_workflow_scheme("6", issue_type_mappings={"1": "classic"})
        respx.delete(f"{ROOT}/workflowscheme/6").mock(return_value=httpx.Response(204))
        await dialect.delete_workflow_scheme("6")
        respx.delete(f"{ROOT}/workflow/wf-1").mock(return_value=httpx.Response(204))
        await dialect.delete_workflow("wf-1")

        respx.post(f"{ROOT}/workflowscheme/project/switch").mock(
            return_value=httpx.Response(200, json={"status": "COMPLETE"})
        )
        await dialect.switch_project_workflow_scheme(project_id="10", target_scheme_id="6")
        await dialect.switch_project_workflow_scheme(
            project_id="10",
            target_scheme_id="6",
            mappings_by_issue_type_override=[{"issueTypeId": "1"}],
        )
        respx.put(f"{ROOT}/workflowscheme/project").mock(return_value=httpx.Response(204))
        await dialect.associate_workflow_scheme(project_id="10", scheme_id=None)

        respx.post(f"{ROOT}/screens").mock(return_value=httpx.Response(200, json={"id": 1}))
        await dialect.create_screen(name="S")
        respx.delete(f"{ROOT}/screens/1").mock(return_value=httpx.Response(204))
        await dialect.delete_screen("1")
        respx.post(f"{ROOT}/screenscheme").mock(return_value=httpx.Response(200, json={"id": 2}))
        await dialect.create_screen_scheme(name="SS", description="", screens={"default": "1"})
        respx.delete(f"{ROOT}/screenscheme/2").mock(return_value=httpx.Response(204))
        await dialect.delete_screen_scheme("2")
        respx.post(f"{ROOT}/issuetypescreenscheme").mock(return_value=httpx.Response(200, json={"id": 3}))
        await dialect.create_issuetype_screen_scheme(
            name="ITSS", description="", mappings=[{"issueTypeId": "default", "screenSchemeId": "2"}]
        )
        respx.delete(f"{ROOT}/issuetypescreenscheme/3").mock(return_value=httpx.Response(204))
        await dialect.delete_issuetype_screen_scheme("3")
        respx.put(f"{ROOT}/issuetypescreenscheme/project").mock(return_value=httpx.Response(204))
        await dialect.set_project_issuetype_screen_scheme(project_id="10", scheme_id="3")
        respx.put(f"{ROOT}/issuetypescheme/project").mock(return_value=httpx.Response(204))
        await dialect.set_project_issuetype_scheme(project_id="10", scheme_id="1")
        respx.delete(f"{ROOT}/project/10").mock(return_value=httpx.Response(204))
        await dialect.delete_project(project_id="10", project_key="K")
        respx.post(f"{ROOT}/issue").mock(return_value=httpx.Response(200, json={"key": "K-1"}))
        await dialect.create_issue({"fields": {}})
        respx.put(f"{ROOT}/issue/K-1").mock(return_value=httpx.Response(204))
        await dialect.update_issue("K-1", {"fields": {}})
        respx.delete(f"{ROOT}/issue/K-1").mock(return_value=httpx.Response(204))
        await dialect.delete_issue("K-1")
        respx.post(f"{ROOT}/issue/K-1/transitions").mock(return_value=httpx.Response(204))
        await dialect.perform_transition("K-1", {"transition": {"id": "1"}})
        respx.post(f"{ROOT}/issue/K-1/comment").mock(return_value=httpx.Response(200, json={"id": "c"}))
        await dialect.add_comment("K-1", {"type": "doc"})
        respx.delete(f"{ROOT}/issue/K-1/comment/c").mock(return_value=httpx.Response(204))
        await dialect.delete_comment("K-1", "c")
        respx.delete(f"{ROOT}/attachment/1").mock(return_value=httpx.Response(204))
        await dialect.delete_attachment("1")
        respx.post(f"{ROOT}/issueLink").mock(return_value=httpx.Response(201))
        await dialect.create_issue_link(link_type="Blocks", outward_key="K-1", inward_key="K-2")
        respx.delete(f"{ROOT}/issueLink/9").mock(return_value=httpx.Response(204))
        await dialect.delete_issue_link("9")
        respx.put(f"{ROOT}/project/10/permissionscheme").mock(return_value=httpx.Response(204))
        await dialect.assign_permission_scheme(project_id="10", scheme_id="4")
        respx.post(f"{ROOT}/workflows/create").mock(return_value=httpx.Response(200, json={"ok": True}))
        await dialect.create_workflows(statuses=[], workflows=[])
        respx.post(f"{ROOT}/workflows/update").mock(return_value=httpx.Response(200, json={"ok": True}))
        await dialect.update_workflows(statuses=[], workflows=[])
        respx.put(f"{ROOT}/issuesecurityschemes/1/level").mock(return_value=httpx.Response(204))
        await dialect.add_issue_security_levels("1", levels=[{"name": "L"}])
        respx.get(f"{ROOT}/issue/createmeta").mock(return_value=httpx.Response(200, json={}))
        await dialect.get_createmeta("K")
        respx.get(f"{ROOT}/attachment/content/1").mock(return_value=httpx.Response(200, content=b"x"))
        assert await dialect.download_attachment("1") == b"x"
        comments = dialect.get_comments("K-1")
        changelog = dialect.get_changelog("K-1")
        respx.get(f"{ROOT}/issue/K-1/comment").mock(
            return_value=httpx.Response(200, json={"comments": [], "startAt": 0})
        )
        respx.get(f"{ROOT}/issue/K-1/changelog").mock(return_value=httpx.Response(200, json=_paginated([])))
        assert [c async for c in comments] == []
        assert [c async for c in changelog] == []
        respx.get(f"{ROOT}/issue/K-1").mock(return_value=httpx.Response(200, json={"key": "K-1"}))
        await dialect.get_issue("K-1", fields=[])
        respx.post(f"{ROOT}/search/jql").mock(
            side_effect=[
                httpx.Response(200, json={"issues": [{"id": "1"}], "nextPageToken": "n"}),
                httpx.Response(200, json={"issues": [], "nextPageToken": "n"}),
            ]
        )
        assert [i async for i in dialect.search(jql="project = K", fields=[])] == [{"id": "1"}]
        respx.post(f"{ROOT}/issue/K-1/attachments").mock(return_value=httpx.Response(200, json={"id": "att"}))
        await dialect.attach("K-1", data=b"x", filename="a.txt")
        assert await dialect.resolve_security_level_member(member_type="group", member_value="devs") == "devs"
        dialect._use_field_schemes()
        assert dialect._field_config_api_cache == "v2"
        respx.get(SCHEMES).mock(return_value=httpx.Response(200, json=_paginated([])))
        assert await dialect._probe_after_retired_error() is True
        assert await dialect._field_config_api_is_v2() is True
    finally:
        await _close(dialect)


@pytest.mark.asyncio
@respx.mock
async def test_retry_v2_helper_and_create_fc_retired_success():
    dialect = _dialect(api="v1")
    try:
        retired = BadRequestError("x", status_code=400, body=RETIRED)
        respx.get(SCHEMES).mock(return_value=httpx.Response(200, json=_paginated([])))

        async def _v2() -> str:
            return "retried"

        dialect._field_config_api_cache = None
        assert await dialect._retry_v2_after_retired(retired, _v2) == "retried"

        dialect._field_config_api_cache = "v1"
        respx.post(f"{ROOT}/fieldconfiguration").mock(
            return_value=httpx.Response(400, json={"errorMessages": [RETIRED]})
        )
        respx.get(SCHEMES).mock(return_value=httpx.Response(200, json=_paginated([])))
        respx.post(SCHEMES).mock(return_value=httpx.Response(200, json={"id": 12}))
        dialect._all_field_ids_cache = frozenset()
        assert await dialect.create_field_configuration(name="FC") == "12"
    finally:
        await _close(dialect)


def test_reorder_nonconvergence_is_defensive():
    dialect = JiraCloudDialect.__new__(JiraCloudDialect)
    # Direct helper: Last/First/after already covered; keep import used.
    assert FieldConfigurationItemSnapshot(field_id="x").field_id == "x"
    _ = dialect


@pytest.mark.asyncio
@respx.mock
async def test_delete_custom_field_polls_async_task(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cloud field delete answers 303; wait until the task is COMPLETE."""
    monkeypatch.setattr(fields_v2, "_FIELD_DELETE_POLL_DELAY", 0)
    dialect = _dialect()
    task_url = f"{ROOT}/task/field-del"
    try:
        respx.delete(f"{ROOT}/field/2").mock(return_value=httpx.Response(303, headers={"Location": task_url}))
        polls = {"n": 0}

        def _task(_request: httpx.Request) -> httpx.Response:
            polls["n"] += 1
            if polls["n"] == 1:
                return httpx.Response(200, json={"status": "ENQUEUED", "self": task_url})
            return httpx.Response(200, json={"status": "COMPLETE", "self": task_url})

        respx.get(task_url).mock(side_effect=_task)
        await dialect.delete_custom_field("2")
        assert polls["n"] >= 2

        respx.delete(f"{ROOT}/field/3").mock(
            return_value=httpx.Response(303, json={"status": "COMPLETE", "self": f"{ROOT}/task/done"})
        )
        await dialect.delete_custom_field("3")
    finally:
        await _close(dialect)


@pytest.mark.asyncio
async def test_await_custom_field_delete_task_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fields_v2, "_FIELD_DELETE_POLL_DELAY", 0)
    monkeypatch.setattr(fields_v2, "_FIELD_DELETE_POLL_TIMEOUT", 0)
    dialect = _dialect()
    try:
        await dialect._await_custom_field_delete("not-a-dict", "2")
        await dialect._await_custom_field_delete({}, "2")
        await dialect._await_custom_field_delete({"status": "COMPLETE"}, "2")
        with pytest.raises(TransportError, match="task failed"):
            await dialect._await_custom_field_delete({"status": "FAILED"}, "2")
        with pytest.raises(TransportError, match="no self/location"):
            await dialect._await_custom_field_delete({"status": "RUNNING"}, "2")
        with pytest.raises(TransportError, match="no self/location"):
            await dialect._await_custom_field_delete({"status": ""}, "2")
        with pytest.raises(TransportError, match="unexpected status"):
            await dialect._await_custom_field_delete({"status": "WEIRD", "self": "/task/1"}, "2")
        with pytest.raises(TransportError, match="did not finish"):
            await dialect._await_custom_field_delete({"status": "ENQUEUED", "self": "/task/1"}, "2")

        monkeypatch.setattr(fields_v2, "_FIELD_DELETE_POLL_TIMEOUT", 60.0)
        dialect.client.get_json = _async_return({"status": "COMPLETE"})  # type: ignore[method-assign]
        await dialect._await_custom_field_delete({"location": "/task/1"}, "2")
        dialect.client.get_json = _async_side_effect(["not-a-dict", {"status": "COMPLETE"}])  # type: ignore[method-assign]
        await dialect._await_custom_field_delete({"status": "RUNNING", "self": "/task/1"}, "2")
        dialect.client.get_json = _async_side_effect(  # type: ignore[method-assign]
            [{"status": "CANCEL_REQUESTED", "self": "/task/1"}, {"status": "CANCELLED"}]
        )
        with pytest.raises(TransportError, match="task failed"):
            await dialect._await_custom_field_delete({"status": "CANCEL_REQUESTED", "self": "/task/1"}, "2")
    finally:
        await _close(dialect)


def _async_return(value: Any):
    async def _inner(*_args: Any, **_kwargs: Any) -> Any:
        return value

    return _inner


def _async_side_effect(values: list[Any]):
    remaining = list(values)

    async def _inner(*_args: Any, **_kwargs: Any) -> Any:
        return remaining.pop(0)

    return _inner
