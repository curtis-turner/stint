"""Jira Cloud Field Schemes API (v2) routing and shapes.

Atlassian retired classic field configurations on Cloud in May 2026 and
replaced them with the Field Schemes API at /rest/api/3/config/fieldschemes.
These tests cover capability detection, the v2 write/read translations, and
the classic fallback for tenants that have not been migrated.
"""

import json
import warnings
from typing import Any

import httpx
import pytest
import respx

from stint import APITokenAuth, ConfigurationError, create_engine
from stint.dialects.jira.cloud.fields_v2 import _warn_skipped_404_field_scheme_walks
from stint.exceptions import TransportError

BASE = "https://acme.atlassian.net"
ROOT = f"{BASE}/rest/api/3"
SCHEMES = f"{ROOT}/config/fieldschemes"


def _engine():
    return create_engine(
        f"jira_cloud+{BASE}",
        auth=APITokenAuth(email="user@acme.com", token="tok"),
    )


def _paginated(values: list[Any]) -> dict[str, Any]:
    return {"values": values, "isLast": True, "startAt": 0, "maxResults": len(values)}


def _paginated_security_schemes(values: list[Any]) -> dict[str, Any]:
    """Bare response shape of GET /issuesecurityschemes (Cloud v3 docs).

    No ``startAt``/``isLast`` -- the endpoint is not paginated. It must not
    go through ``common.paginate`` (page-2 requests are ignored; a fake
    metadata-bearing helper body here hid that for tests)."""
    return {"issueSecuritySchemes": values}


def _stub_probe(mock: respx.MockRouter, response: httpx.Response) -> None:
    mock.get(SCHEMES).mock(return_value=response)


# ── Capability detection ─────────────────────────────────────────────
@pytest.mark.asyncio
@respx.mock
async def test_probe_selects_field_schemes_when_available():
    _stub_probe(respx.mock, httpx.Response(200, json=_paginated([])))
    async with _engine() as eng:
        assert await eng.dialect.field_config_api() == "v2"
    # Cached: a second call must not re-probe.
    assert respx.calls.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_probe_falls_back_to_classic_when_feature_disabled():
    _stub_probe(respx.mock, httpx.Response(404, json={"errorMessages": ["not enabled"]}))
    async with _engine() as eng:
        assert await eng.dialect.field_config_api() == "v1"


# ── Writes ───────────────────────────────────────────────────────────
@pytest.mark.asyncio
@respx.mock
async def test_create_field_configuration_routes_to_field_schemes():
    _stub_probe(respx.mock, httpx.Response(200, json=_paginated([])))
    respx.get(f"{ROOT}/field").mock(return_value=httpx.Response(200, json=[{"id": "summary"}, {"id": "customfield_1"}]))
    respx.get(f"{ROOT}/field/search").mock(return_value=httpx.Response(200, json=_paginated([])))
    create = respx.post(
        SCHEMES,
        json__eq={"name": "Bug FC", "description": "desc"},
    ).mock(return_value=httpx.Response(200, json={"id": 10000, "name": "Bug FC"}))
    associate = respx.put(
        f"{SCHEMES}/fields",
        json__eq={
            "customfield_1": [{"schemeIds": [10000]}],
            "summary": [{"schemeIds": [10000]}],
        },
    ).mock(return_value=httpx.Response(204))
    async with _engine() as eng:
        new_id = await eng.dialect.create_field_configuration(name="Bug FC", description="desc")
    assert new_id == "10000"
    assert create.called
    # Classic configs show every field by default; v2 needs associations.
    assert associate.called


@pytest.mark.asyncio
@respx.mock
async def test_create_retries_on_field_schemes_after_retired_400():
    """A tenant migrated after the initial probe gets a retry on v2 instead
    of the retirement ConfigurationError."""
    probe = respx.get(SCHEMES).mock(
        side_effect=[
            httpx.Response(404, json={"errorMessages": ["not enabled"]}),
            httpx.Response(200, json=_paginated([])),
        ]
    )
    respx.post(f"{ROOT}/fieldconfiguration").mock(
        return_value=httpx.Response(
            400,
            json={
                "errorMessages": [
                    "Cannot create a new field configuration. Please use Field Scheme instead.",
                ],
                "errors": {},
            },
        )
    )
    create = respx.post(SCHEMES).mock(return_value=httpx.Response(200, json={"id": 10001}))
    respx.get(f"{ROOT}/field").mock(return_value=httpx.Response(200, json=[{"id": "summary"}]))
    respx.get(f"{ROOT}/field/search").mock(return_value=httpx.Response(200, json=_paginated([])))
    associate = respx.put(
        f"{SCHEMES}/fields",
        json__eq={"summary": [{"schemeIds": [10001]}]},
    ).mock(return_value=httpx.Response(204))
    async with _engine() as eng:
        new_id = await eng.dialect.create_field_configuration(name="Bug FC")
    assert new_id == "10001"
    assert probe.call_count == 2
    assert create.called
    # The fallback has to associate fields the same way a v2 create does.
    # A new field scheme otherwise keeps only the minimal seeded set.
    assert associate.called


@pytest.mark.asyncio
@respx.mock
async def test_v2_required_item_associates_field_and_sets_parameters():
    _stub_probe(respx.mock, httpx.Response(200, json=_paginated([])))
    association = respx.put(
        f"{SCHEMES}/fields",
        json__eq={"customfield_10042": [{"schemeIds": [10000]}]},
    ).mock(return_value=httpx.Response(204))
    parameters = respx.put(
        f"{SCHEMES}/fields/parameters",
        json__eq={
            "customfield_10042": [
                {
                    "schemeIds": [10000],
                    "parameters": {"isRequired": True, "description": "triage"},
                }
            ]
        },
    ).mock(return_value=httpx.Response(204))
    async with _engine() as eng:
        await eng.dialect.set_field_configuration_item(
            "10000",
            field_id="customfield_10042",
            required=True,
            description="triage",
        )
    assert association.called
    assert parameters.called


@pytest.mark.asyncio
@respx.mock
async def test_v2_hidden_item_removes_field_association():
    """v2 has no isHidden flag; hidden means 'not associated'."""
    _stub_probe(respx.mock, httpx.Response(200, json=_paginated([])))
    removal = respx.delete(
        f"{SCHEMES}/fields",
        json__eq={"customfield_10042": {"schemeIds": [10000]}},
    ).mock(return_value=httpx.Response(204))
    parameters = respx.put(f"{SCHEMES}/fields/parameters").mock(return_value=httpx.Response(204))
    async with _engine() as eng:
        await eng.dialect.set_field_configuration_item(
            "10000",
            field_id="customfield_10042",
            hidden=True,
        )
    assert removal.called
    assert not parameters.called


@pytest.mark.asyncio
@respx.mock
async def test_v2_binds_project_to_field_scheme():
    _stub_probe(respx.mock, httpx.Response(200, json=_paginated([])))
    bind = respx.put(
        f"{SCHEMES}/projects",
        json__eq={"10000": {"projectIds": [20000]}},
    ).mock(return_value=httpx.Response(204))
    async with _engine() as eng:
        await eng.dialect.set_project_field_configuration_scheme(
            project_id="20000",
            scheme_id="10000",
        )
    assert bind.called


@pytest.mark.asyncio
@respx.mock
async def test_v2_field_association_chunks_at_api_limit():
    _stub_probe(respx.mock, httpx.Response(200, json=_paginated([])))
    association = respx.put(f"{SCHEMES}/fields").mock(return_value=httpx.Response(204))
    field_ids = [f"customfield_{index}" for index in range(101)]
    async with _engine() as eng:
        await eng.dialect.associate_fields_with_field_scheme("10000", field_ids=field_ids)
    assert association.call_count == 2
    sizes = [len(json.loads(call.request.content)) for call in association.calls]
    assert sizes == [100, 1]


# ── v2 FCS → field-scheme merge ──────────────────────────────────────
@pytest.mark.asyncio
@respx.mock
async def test_v2_fcs_mappings_merge_into_one_scheme_with_work_type_overrides():
    _stub_probe(respx.mock, httpx.Response(200, json=_paginated([])))
    respx.get(f"{SCHEMES}/200/fields").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {"fieldId": "customfield_1", "parameters": {"isRequired": True}},
                ]
            ),
        )
    )
    respx.get(f"{SCHEMES}/201/fields").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {"fieldId": "customfield_1", "parameters": {"isRequired": False}},
                    {"fieldId": "customfield_2", "parameters": {"isRequired": False}},
                ]
            ),
        )
    )
    respx.get(f"{SCHEMES}/300/fields").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {"fieldId": "customfield_stale"},
                ]
            ),
        )
    )
    removal = respx.delete(
        f"{SCHEMES}/fields",
        json__eq={"customfield_stale": {"schemeIds": [300]}},
    ).mock(return_value=httpx.Response(204))
    association = respx.put(
        f"{SCHEMES}/fields",
        json__eq={
            "customfield_1": [{"schemeIds": [300]}],
            "customfield_2": [
                {"schemeIds": [300], "restrictedToWorkTypes": [42]},
            ],
        },
    ).mock(return_value=httpx.Response(204))
    parameters = respx.put(
        f"{SCHEMES}/fields/parameters",
        json__eq={
            "customfield_1": [
                {
                    "schemeIds": [300],
                    "parameters": {"isRequired": True},
                    "workTypeParameters": [{"workTypeId": 42, "isRequired": False}],
                }
            ],
            "customfield_2": [
                {
                    "schemeIds": [300],
                    "parameters": {"isRequired": False},
                    "workTypeParameters": [{"workTypeId": 42, "isRequired": False}],
                }
            ],
        },
    ).mock(return_value=httpx.Response(204))

    async with _engine() as eng:
        await eng.dialect.set_field_configuration_scheme_mappings(
            "300",
            mappings=[
                {"issueTypeId": "default", "fieldConfigurationId": "200"},
                {"issueTypeId": "42", "fieldConfigurationId": "201"},
            ],
        )
    assert removal.called
    assert association.called
    assert parameters.called


@pytest.mark.asyncio
@respx.mock
async def test_v2_fcs_merge_hides_default_field_from_excluded_work_type():
    """A field in the default configuration but omitted from one work type's
    configuration must be restricted to the *other* work types, not left
    visible everywhere."""
    _stub_probe(respx.mock, httpx.Response(200, json=_paginated([])))
    respx.get(f"{ROOT}/issuetype").mock(
        return_value=httpx.Response(
            200,
            json=[{"id": "42", "name": "Bug"}, {"id": "43", "name": "Task"}],
        )
    )
    respx.get(f"{SCHEMES}/200/fields").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {"fieldId": "customfield_1", "parameters": {"isRequired": True}},
                    {"fieldId": "customfield_2", "parameters": {"isRequired": True}},
                ]
            ),
        )
    )
    respx.get(f"{SCHEMES}/201/fields").mock(
        return_value=httpx.Response(
            200,
            json=_paginated([{"fieldId": "customfield_1", "parameters": {"isRequired": False}}]),
        )
    )
    respx.get(f"{SCHEMES}/300/fields").mock(return_value=httpx.Response(200, json=_paginated([])))
    association = respx.put(
        f"{SCHEMES}/fields",
        json__eq={
            "customfield_1": [{"schemeIds": [300]}],
            "customfield_2": [
                {"schemeIds": [300], "restrictedToWorkTypes": [43]},
            ],
        },
    ).mock(return_value=httpx.Response(204))
    parameters = respx.put(
        f"{SCHEMES}/fields/parameters",
        json__eq={
            "customfield_1": [
                {
                    "schemeIds": [300],
                    "parameters": {"isRequired": True},
                    "workTypeParameters": [{"workTypeId": 42, "isRequired": False}],
                }
            ],
            "customfield_2": [
                {
                    "schemeIds": [300],
                    "parameters": {"isRequired": True},
                }
            ],
        },
    ).mock(return_value=httpx.Response(204))

    async with _engine() as eng:
        await eng.dialect.set_field_configuration_scheme_mappings(
            "300",
            mappings=[
                {"issueTypeId": "default", "fieldConfigurationId": "200"},
                {"issueTypeId": "42", "fieldConfigurationId": "201"},
            ],
        )
    assert association.called
    assert parameters.called


@pytest.mark.asyncio
@respx.mock
async def test_update_field_configuration_routes_to_field_schemes():
    _stub_probe(respx.mock, httpx.Response(200, json=_paginated([])))
    update = respx.put(
        f"{SCHEMES}/10000",
        json__eq={"name": "Renamed", "description": "new"},
    ).mock(return_value=httpx.Response(200, json={}))
    async with _engine() as eng:
        await eng.dialect.update_field_configuration("10000", name="Renamed", description="new")
    assert update.called


@pytest.mark.asyncio
@respx.mock
async def test_update_field_configuration_stays_classic_on_v1():
    _stub_probe(respx.mock, httpx.Response(404, json={"errorMessages": ["not enabled"]}))
    update = respx.put(
        f"{ROOT}/fieldconfiguration/10000",
        json__eq={"name": "Renamed"},
    ).mock(return_value=httpx.Response(204))
    async with _engine() as eng:
        await eng.dialect.update_field_configuration("10000", name="Renamed")
    assert update.called


# ── Reads ────────────────────────────────────────────────────────────
@pytest.mark.asyncio
@respx.mock
async def test_reflect_uses_v2_schemes_and_project_bindings():
    respx.get(f"{ROOT}/serverInfo").mock(
        return_value=httpx.Response(
            200,
            json={"baseUrl": BASE, "version": "1001.0.0", "deploymentType": "Cloud"},
        )
    )
    respx.get(f"{ROOT}/field/search").mock(return_value=httpx.Response(200, json=_paginated([])))
    respx.get(f"{ROOT}/issuetype").mock(return_value=httpx.Response(200, json=[]))
    respx.get(f"{ROOT}/project/search").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {
                        "id": "20000",
                        "key": "PLAT",
                        "name": "Platform",
                        "projectTypeKey": "software",
                        "style": "classic",
                    }
                ]
            ),
        )
    )
    for path in (
        "/issuetypescheme/project",
        "/issuetypescreenscheme/project",
        "/screens",
        "/screenscheme",
        "/issuetypescheme",
        "/issuetypescheme/mapping",
        "/issuetypescreenscheme",
        "/issuetypescreenscheme/mapping",
        "/issuesecurityschemes",
        "/issuesecurityschemes/project",
    ):
        if path == "/issuesecurityschemes":
            respx.get(f"{ROOT}{path}").mock(
                return_value=httpx.Response(status_code=200, json=_paginated_security_schemes([]))
            )
        else:
            respx.get(f"{ROOT}{path}").mock(return_value=httpx.Response(200, json=_paginated([])))

    _stub_probe(
        respx.mock,
        httpx.Response(
            200,
            json=_paginated([{"id": 10000, "name": "Platform Field Scheme", "description": ""}]),
        ),
    )
    from tests._stubs import stub_project_roles_and_permission_schemes, stub_workflows

    stub_project_roles_and_permission_schemes(respx.mock, ROOT)
    stub_workflows(respx.mock, ROOT)
    respx.get(f"{SCHEMES}/projects").mock(
        return_value=httpx.Response(
            200,
            json=_paginated([{"projectId": 20000, "schemeId": 10000}]),
        )
    )
    respx.get(f"{SCHEMES}/10000/fields").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {
                        "fieldId": "customfield_10042",
                        "parameters": {"isRequired": True},
                    }
                ]
            ),
        )
    )

    async with _engine() as eng:
        snap = await eng.reflect()

    assert snap.projects["PLAT"].field_configuration_scheme_id == "10000"
    assert snap.field_configurations["10000"].name == "Platform Field Scheme"
    assert snap.field_configurations["10000"].items["customfield_10042"].required is True
    assert snap.field_configuration_schemes["10000"].name == "Platform Field Scheme"
    # Classic endpoints must not be touched on a v2 tenant.
    assert not any("fieldconfiguration" in str(call.request.url) for call in respx.calls)


@pytest.mark.asyncio
@respx.mock
async def test_v2_reflect_records_unassociated_fields_as_hidden():
    """A field the scheme did not associate is a hide. The snapshot has to
    say so, or a UI hide never reaches the diff."""
    _stub_probe(
        respx.mock,
        httpx.Response(200, json=_paginated([{"id": 10000, "name": "Platform", "description": ""}])),
    )
    respx.get(f"{SCHEMES}/10000/fields").mock(
        return_value=httpx.Response(
            200,
            json=_paginated([{"fieldId": "summary", "parameters": {"isRequired": False}}]),
        )
    )
    respx.get(f"{ROOT}/field").mock(return_value=httpx.Response(200, json=[{"id": "summary"}, {"id": "environment"}]))
    respx.get(f"{ROOT}/field/search").mock(return_value=httpx.Response(200, json=_paginated([])))
    async with _engine() as eng:
        eng.dialect._use_field_schemes()
        configurations = await eng.dialect._reflect_field_schemes_as_configurations()
    items = configurations["10000"].items
    assert items["summary"].hidden is False
    assert items["environment"].hidden is True


# ── Capability probe caching (H6) ────────────────────────────────────
@pytest.mark.asyncio
@respx.mock
async def test_probe_transient_failure_is_not_cached():
    """A server error must not pin a tenant to v1 permanently (H6): the
    value is served for this call only, and the next call re-probes, so a
    genuine Field Schemes tenant recovers from a transient blip instead of
    being stranded on retired endpoints."""
    probe = respx.get(SCHEMES).mock(
        side_effect=[
            httpx.Response(500, text="oops"),
            httpx.Response(200, json=_paginated([])),
        ]
    )
    async with _engine() as eng:
        assert await eng.dialect.field_config_api() == "v1"
        assert probe.call_count == 1
        assert await eng.dialect.field_config_api() == "v2"
    # After the re-probe finds v2, it is cached: no third request.
    assert probe.call_count == 2


@pytest.mark.asyncio
@respx.mock
async def test_probe_caches_v1_on_a_real_absence_answer():
    """404 is the server indicating the API is absent -- cache v1 (H6)."""
    probe = respx.get(SCHEMES).mock(return_value=httpx.Response(404, json={"errorMessages": ["not enabled"]}))
    async with _engine() as eng:
        assert await eng.dialect.field_config_api() == "v1"
        assert await eng.dialect.field_config_api() == "v1"  # served from cache
    assert probe.call_count == 1


# ── Retired-error handling on classic writes that carry an id ────────
@pytest.mark.asyncio
@respx.mock
async def test_delete_field_configuration_refuses_to_reuse_classic_id_on_field_schemes():
    """A classic id is not a field scheme id. After the tenant moves, the
    delete stops and asks for stamp instead of deleting /fieldschemes/9."""
    probe = respx.get(SCHEMES).mock(
        side_effect=[
            httpx.Response(404, json={"errorMessages": ["not enabled"]}),
            httpx.Response(200, json=_paginated([])),
        ]
    )
    respx.delete(f"{ROOT}/fieldconfiguration/9").mock(
        return_value=httpx.Response(
            400,
            json={"errorMessages": ["Cannot create a new field configuration. Please use Field Scheme instead."]},
        )
    )
    v2_delete = respx.delete(f"{SCHEMES}/9").mock(return_value=httpx.Response(204))
    async with _engine() as eng:
        with pytest.raises(ConfigurationError, match="does not reuse that classic id"):
            await eng.dialect.delete_field_configuration("9")
    assert not v2_delete.called
    assert probe.call_count == 2


@pytest.mark.asyncio
@respx.mock
async def test_update_field_configuration_refuses_to_reuse_classic_id_on_field_schemes():
    probe = respx.get(SCHEMES).mock(
        side_effect=[
            httpx.Response(404, json={"errorMessages": ["not enabled"]}),
            httpx.Response(200, json=_paginated([])),
        ]
    )
    respx.put(f"{ROOT}/fieldconfiguration/9").mock(
        return_value=httpx.Response(
            400,
            json={"errorMessages": ["Cannot create a new field configuration. Please use Field Scheme instead."]},
        )
    )
    v2_update = respx.put(f"{SCHEMES}/9").mock(return_value=httpx.Response(204))
    async with _engine() as eng:
        with pytest.raises(ConfigurationError, match="stint stamp"):
            await eng.dialect.update_field_configuration("9", name="Renamed", description="")
    assert not v2_update.called
    assert probe.call_count == 2


# ── v2 removal body inspection (M14) ─────────────────────────────────
@pytest.mark.asyncio
@respx.mock
async def test_remove_fields_raises_on_unexpected_per_field_failure():
    _stub_probe(respx.mock, httpx.Response(200, json=_paginated([])))
    respx.delete(f"{SCHEMES}/fields").mock(
        return_value=httpx.Response(
            200,
            json=[
                {"fieldId": "customfield_1", "errorMessages": [], "errors": {}},
                # "not associated" is the tolerated repeat-apply no-op.
                {"fieldId": "customfield_2", "errorMessages": ["field not associated"], "errors": {}},
                # Anything else would silently keep the desired state wrong.
                {
                    "fieldId": "customfield_3",
                    "errorMessages": [],
                    "errors": {"customfield_3": "field is locked by the scheme"},
                },
            ],
        )
    )
    async with _engine() as eng:
        with pytest.raises(ConfigurationError, match="customfield_3"):
            await eng.dialect.remove_fields_from_field_scheme(
                "7", field_ids=["customfield_1", "customfield_2", "customfield_3"]
            )


# ── Per-item 400 tolerance (SECURITY_SCHEME_ISSUE findings 1-3) ──────
@pytest.mark.asyncio
@respx.mock
async def test_associate_fields_drops_doesnt_exist_ids_and_retries():
    """Jira seeds a brand-new v2 field scheme with associations to fields
    its own registry no longer has (deleted custom fields). Re-associating
    such an id 400s the WHOLE batch with per-item "doesn't exist" rows; the
    stale ids must be dropped and the remainder re-sent (finding 1)."""
    _stub_probe(respx.mock, httpx.Response(200, json=_paginated([])))
    respx.get(f"{ROOT}/field").mock(return_value=httpx.Response(200, json=[{"id": "summary"}, {"id": "customfield_1"}]))
    respx.get(f"{ROOT}/field/search").mock(return_value=httpx.Response(200, json=_paginated([])))
    put = respx.put(f"{SCHEMES}/fields").mock(
        side_effect=[
            httpx.Response(
                400,
                json={
                    "results": [
                        {"fieldId": "summary", "schemeId": 1103, "success": True},
                        {
                            "fieldId": "customfield_1",
                            "schemeId": 1103,
                            "success": False,
                            "error": "Field customfield_1 doesn't exist",
                        },
                    ]
                },
            ),
            httpx.Response(204),
        ]
    )
    async with _engine() as eng:
        await eng.dialect.associate_fields_with_field_scheme("1103", field_ids=["summary", "customfield_1"])
    assert len(put.calls) == 2
    retried = json.loads(put.calls[-1].request.content)
    assert retried == {"summary": [{"schemeIds": [1103]}]}


@pytest.mark.asyncio
@respx.mock
async def test_associate_fields_raise_on_unrecognized_per_item_400():
    _stub_probe(respx.mock, httpx.Response(200, json=_paginated([])))
    respx.get(f"{ROOT}/field").mock(return_value=httpx.Response(200, json=[{"id": "summary"}]))
    respx.get(f"{ROOT}/field/search").mock(return_value=httpx.Response(200, json=_paginated([])))
    respx.put(f"{SCHEMES}/fields").mock(
        return_value=httpx.Response(
            400,
            json={"results": [{"fieldId": "summary", "success": False, "error": "scheme is locked"}]},
        )
    )
    from stint.exceptions import BadRequestError

    async with _engine() as eng:
        with pytest.raises(BadRequestError):
            await eng.dialect.associate_fields_with_field_scheme("1103", field_ids=["summary"])


@pytest.mark.asyncio
@respx.mock
async def test_parameter_batch_drops_immutable_denials_and_retries():
    """Jira rejects the whole parameters PUT whenever any field cannot have
    its required flag changed; the denied fields are dropped and the
    remainder re-sent instead of failing the migration (finding 2)."""
    _stub_probe(respx.mock, httpx.Response(200, json=_paginated([])))
    put = respx.put(f"{SCHEMES}/fields/parameters").mock(
        side_effect=[
            httpx.Response(
                400,
                json={
                    "results": [
                        {"fieldId": "summary", "success": False, "error": "Field summary cannot have required changed"},
                        {"fieldId": "created", "success": False, "error": "Field created cannot have required changed"},
                    ]
                },
            ),
            httpx.Response(204),
        ]
    )
    async with _engine() as eng:
        await eng.dialect.set_field_scheme_field_parameters("1103", field_id="summary", required=False)
    # The single-field caller tolerates its own denial without a retry:
    assert len(put.calls) == 1


@pytest.mark.asyncio
@respx.mock
async def test_merge_parameter_batch_retries_without_denied_fields():
    _stub_probe(respx.mock, httpx.Response(200, json=_paginated([])))
    put = respx.put(f"{SCHEMES}/fields/parameters").mock(
        side_effect=[
            httpx.Response(
                400,
                json={
                    "results": [
                        {"fieldId": "created", "success": False, "error": "Field created cannot have required changed"},
                    ]
                },
            ),
            httpx.Response(204),
        ]
    )
    body = {
        "created": [{"schemeIds": [1103], "parameters": {"isRequired": False}}],
        "customfield_1": [{"schemeIds": [1103], "parameters": {"isRequired": True}}],
    }
    async with _engine() as eng:
        await eng.dialect._put_field_scheme_parameters(body)
    assert len(put.calls) == 2
    retried = json.loads(put.calls[-1].request.content)
    assert retried == {"customfield_1": [{"schemeIds": [1103], "parameters": {"isRequired": True}}]}


@pytest.mark.asyncio
@respx.mock
async def test_get_field_scheme_fields_hides_unknown_field_rows():
    """Ghost rows (fields Jira seeded into a new scheme but no longer knows)
    must not flow into reflection or the FCS merge, which re-associates what
    it reads (finding 1)."""
    _stub_probe(respx.mock, httpx.Response(200, json=_paginated([])))
    respx.get(f"{ROOT}/field").mock(return_value=httpx.Response(200, json=[{"id": "summary"}]))
    respx.get(f"{ROOT}/field/search").mock(return_value=httpx.Response(200, json=_paginated([])))
    respx.get(f"{SCHEMES}/1103/fields").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {"fieldId": "summary"},
                    {"fieldId": "customfield_10033"},  # deleted custom field: ghost row
                    {"fieldId": "dataclassification"},
                ]
            ),
        )
    )
    async with _engine() as eng:
        rows = [row async for row in eng.dialect.get_field_scheme_fields("1103")]
    assert [row["fieldId"] for row in rows] == ["summary"]


def test_warn_skipped_404_field_scheme_walks_is_silent_when_empty():
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        _warn_skipped_404_field_scheme_walks("field scheme field listing(s)", [])


def test_warn_skipped_404_field_scheme_walks_summarizes_overflow():
    skipped = ["1 (A)", "2 (B)", "3 (C)", "4 (D)"]
    with pytest.warns(UserWarning, match=r"4 field scheme field listing\(s\).*\(\+1 more\)"):
        _warn_skipped_404_field_scheme_walks("field scheme field listing(s)", skipped)


def _stub_surviving_field_scheme(*, stub_search: bool = True) -> None:
    respx.get(f"{ROOT}/field").mock(return_value=httpx.Response(200, json=[{"id": "summary"}]))
    if stub_search:
        respx.get(f"{ROOT}/field/search").mock(return_value=httpx.Response(200, json=_paginated([])))
    respx.get(f"{SCHEMES}/10000/fields").mock(
        return_value=httpx.Response(
            200,
            json=_paginated([{"fieldId": "summary", "parameters": {"isRequired": True}}]),
        )
    )


@pytest.mark.asyncio
@respx.mock
async def test_field_scheme_walk_skips_scheme_that_404s():
    _stub_probe(
        respx.mock,
        httpx.Response(
            200,
            json=_paginated(
                [
                    {"id": 10000, "name": "Platform", "description": ""},
                    {"id": 10001, "name": "Gone", "description": ""},
                ]
            ),
        ),
    )
    _stub_surviving_field_scheme()
    respx.get(f"{SCHEMES}/10001/fields").mock(
        return_value=httpx.Response(404, json={"errorMessages": ["The field scheme was not found."]})
    )
    async with _engine() as eng:
        eng.dialect._use_field_schemes()
        with pytest.warns(UserWarning, match=r"field scheme field listing"):
            configurations = await eng.dialect._reflect_field_schemes_as_configurations()
    assert configurations["10000"].name == "Platform"
    assert configurations["10000"].items["summary"].required is True
    assert "10001" not in configurations


@pytest.mark.asyncio
@respx.mock
async def test_field_scheme_walk_skips_unnamed_scheme_that_404s():
    _stub_probe(
        respx.mock,
        httpx.Response(200, json=_paginated([{"id": 10001}])),
    )
    respx.get(f"{ROOT}/field").mock(return_value=httpx.Response(200, json=[]))
    respx.get(f"{ROOT}/field/search").mock(return_value=httpx.Response(200, json=_paginated([])))
    respx.get(f"{SCHEMES}/10001/fields").mock(return_value=httpx.Response(404, json={}))
    async with _engine() as eng:
        eng.dialect._use_field_schemes()
        with pytest.warns(UserWarning, match=r"1 field scheme field listing\(s\).*10001"):
            configurations = await eng.dialect._reflect_field_schemes_as_configurations()
    assert configurations == {}


@pytest.mark.asyncio
@respx.mock
async def test_field_scheme_walk_reraises_non_404_errors():
    _stub_probe(
        respx.mock,
        httpx.Response(
            200,
            json=_paginated(
                [
                    {"id": 10000, "name": "Platform", "description": ""},
                    {"id": 10001, "name": "Gone", "description": ""},
                ]
            ),
        ),
    )
    _stub_surviving_field_scheme()
    respx.get(f"{SCHEMES}/10001/fields").mock(return_value=httpx.Response(500, json={"error": "boom"}))
    async with _engine() as eng:
        eng.dialect._use_field_schemes()
        with pytest.raises(TransportError):
            await eng.dialect._reflect_field_schemes_as_configurations()


@pytest.mark.asyncio
@respx.mock
async def test_v2_engine_reflect_skips_field_scheme_that_404s():
    respx.get(f"{ROOT}/serverInfo").mock(
        return_value=httpx.Response(
            200,
            json={"baseUrl": BASE, "version": "1001.0.0", "deploymentType": "Cloud"},
        )
    )
    respx.get(f"{ROOT}/field/search").mock(return_value=httpx.Response(200, json=_paginated([])))
    respx.get(f"{ROOT}/issuetype").mock(return_value=httpx.Response(200, json=[]))
    respx.get(f"{ROOT}/project/search").mock(return_value=httpx.Response(200, json=_paginated([])))
    for path in (
        "/issuetypescheme/project",
        "/issuetypescreenscheme/project",
        "/screens",
        "/screenscheme",
        "/issuetypescheme",
        "/issuetypescheme/mapping",
        "/issuetypescreenscheme",
        "/issuetypescreenscheme/mapping",
        "/issuesecurityschemes/project",
    ):
        respx.get(f"{ROOT}{path}").mock(return_value=httpx.Response(200, json=_paginated([])))
    respx.get(f"{ROOT}/issuesecurityschemes").mock(
        return_value=httpx.Response(status_code=200, json=_paginated_security_schemes([]))
    )
    _stub_probe(
        respx.mock,
        httpx.Response(
            200,
            json=_paginated(
                [
                    {"id": 10000, "name": "Platform Field Scheme", "description": ""},
                    {"id": 10001, "name": "Gone Field Scheme", "description": ""},
                ]
            ),
        ),
    )
    from tests._stubs import stub_project_roles_and_permission_schemes, stub_workflows

    stub_project_roles_and_permission_schemes(respx.mock, ROOT)
    stub_workflows(respx.mock, ROOT)
    respx.get(f"{SCHEMES}/projects").mock(return_value=httpx.Response(200, json=_paginated([])))
    _stub_surviving_field_scheme(stub_search=False)
    respx.get(f"{SCHEMES}/10001/fields").mock(
        return_value=httpx.Response(404, json={"errorMessages": ["The field scheme was not found."]})
    )

    from stint.state.file import StateFile

    async with _engine() as eng:
        with pytest.warns(UserWarning, match=r"field scheme field listing"):
            snap = await eng.reflect()
        with pytest.warns(UserWarning, match=r"field scheme field listing"):
            scoped = await eng.reflect(state=StateFile(env="dev", jira_url=BASE))

    assert snap.field_configurations["10000"].name == "Platform Field Scheme"
    assert "10001" not in snap.field_configurations
    assert snap.field_configuration_schemes["10000"].name == "Platform Field Scheme"
    assert scoped.field_configurations["10000"].name == "Platform Field Scheme"
    assert "10001" not in scoped.field_configurations
