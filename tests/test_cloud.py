"""Jira Cloud dialect: detect, /rest/api/3 paths, field-context option lookup."""

import json
from typing import Any

import httpx
import pytest
import respx

from stint import APITokenAuth, create_engine
from stint.client.http import JiraHTTPClient
from stint.dialects.jira.cloud import JiraCloudDialect
from tests._stubs import stub_field_context_nested_reads as _stub_field_context_nested_reads
from tests._stubs import stub_project_components_and_versions as _stub_project_components_and_versions
from tests._stubs import stub_project_roles_and_permission_schemes as _stub_project_roles_and_permission_schemes
from tests._stubs import stub_workflows as _stub_workflows

BASE = "https://acme.atlassian.net"
CLOUD_ROOT = f"{BASE}/rest/api/3"


def _cloud_engine():
    return create_engine(
        f"jira_cloud+{BASE}",
        auth=APITokenAuth(email="user@acme.com", token="api-tok"),
    )


def _paginated(values: list[Any]) -> dict[str, Any]:
    return {"values": values, "isLast": True, "startAt": 0, "maxResults": len(values)}


def _paginated_security_schemes(values: list[Any]) -> dict[str, Any]:
    """Bare response shape of GET /issuesecurityschemes (Cloud v3 docs).

    The endpoint takes no query parameters and returns only
    ``{"issueSecuritySchemes": [...]}`` -- no ``startAt``/``isLast``. An
    earlier version of this helper fabricated PageBean metadata and thereby
    hid the reflect hang: the real (metadata-free) body fed back into
    ``paginate`` re-reads page 1 forever. See
    ``test_reflect_issue_security_schemes_bare_envelope_terminates``.
    """
    return {"issueSecuritySchemes": values}


def _stub_empty(mock: respx.MockRouter) -> None:
    mock.get(f"{CLOUD_ROOT}/serverInfo").mock(
        return_value=httpx.Response(
            200,
            json={
                "baseUrl": BASE,
                "version": "1001.0.0",
                "deploymentType": "Cloud",
            },
        )
    )
    mock.get(f"{CLOUD_ROOT}/field").mock(return_value=httpx.Response(200, json=[]))
    mock.get(f"{CLOUD_ROOT}/field/search").mock(return_value=httpx.Response(200, json=_paginated([])))
    mock.get(f"{CLOUD_ROOT}/issuetype").mock(return_value=httpx.Response(200, json=[]))
    mock.get(f"{CLOUD_ROOT}/project/search").mock(return_value=httpx.Response(200, json=_paginated([])))
    mock.get(f"{CLOUD_ROOT}/screens").mock(return_value=httpx.Response(200, json=_paginated([])))
    mock.get(f"{CLOUD_ROOT}/screenscheme").mock(return_value=httpx.Response(200, json=_paginated([])))
    mock.get(f"{CLOUD_ROOT}/issuetypescheme").mock(return_value=httpx.Response(200, json=_paginated([])))
    mock.get(f"{CLOUD_ROOT}/issuetypescheme/mapping").mock(return_value=httpx.Response(200, json=_paginated([])))
    respx.get(f"{CLOUD_ROOT}/issuetypescheme/project").mock(return_value=httpx.Response(200, json=_paginated([])))
    mock.get(f"{CLOUD_ROOT}/issuetypescreenscheme").mock(return_value=httpx.Response(200, json=_paginated([])))
    mock.get(f"{CLOUD_ROOT}/issuetypescreenscheme/project").mock(return_value=httpx.Response(200, json=_paginated([])))
    mock.get(f"{CLOUD_ROOT}/fieldconfiguration").mock(return_value=httpx.Response(200, json=_paginated([])))
    mock.get(f"{CLOUD_ROOT}/fieldconfigurationscheme").mock(return_value=httpx.Response(200, json=_paginated([])))
    mock.get(f"{CLOUD_ROOT}/fieldconfigurationscheme/project").mock(
        return_value=httpx.Response(200, json=_paginated([]))
    )
    mock.get(f"{CLOUD_ROOT}/issuesecurityschemes").mock(
        return_value=httpx.Response(200, json=_paginated_security_schemes([]))
    )
    # Project→scheme binding lookup (part of project reflection).
    mock.get(f"{CLOUD_ROOT}/issuesecurityschemes/project").mock(return_value=httpx.Response(200, json=_paginated([])))
    _stub_project_roles_and_permission_schemes(mock, CLOUD_ROOT)
    _stub_workflows(mock, CLOUD_ROOT)
    _stub_field_context_nested_reads(mock, CLOUD_ROOT)
    _stub_project_components_and_versions(mock, CLOUD_ROOT)


# ── Detection ────────────────────────────────────────────────────────
@pytest.mark.asyncio
@respx.mock
async def test_cloud_detect_true_for_cloud_server():
    respx.get(f"{CLOUD_ROOT}/serverInfo").mock(
        return_value=httpx.Response(
            200,
            json={
                "baseUrl": BASE,
                "version": "1001.0.0",
                "deploymentType": "Cloud",
            },
        )
    )
    async with _cloud_engine() as eng:
        assert await eng.detect() is True


@pytest.mark.asyncio
@respx.mock
async def test_cloud_detect_false_for_dc_server():
    respx.get(f"{CLOUD_ROOT}/serverInfo").mock(
        return_value=httpx.Response(
            200,
            json={
                "baseUrl": BASE,
                "version": "9.12.4",
                "deploymentType": "Server",
            },
        )
    )
    async with _cloud_engine() as eng:
        assert await eng.detect() is False


# ── Cloud-specific: option fetch via field context ───────────────────
@pytest.mark.asyncio
@respx.mock
async def test_cloud_select_options_fetched_via_default_context():
    """Cloud option lookup: list contexts, take the first, list its options."""
    _stub_empty(respx.mock)
    respx.get(f"{CLOUD_ROOT}/field/search").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {
                        "id": "customfield_10501",
                        "name": "Severity",
                        "schema": {"custom": "com.atlassian.jira.plugin.system.customfieldtypes:select"},
                    },
                ]
            ),
        )
    )
    respx.get(f"{CLOUD_ROOT}/field/customfield_10501/context").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {"id": "20000", "name": "Default Context", "isGlobalContext": True},
                ]
            ),
        )
    )
    respx.get(f"{CLOUD_ROOT}/field/customfield_10501/context/20000/option").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {"id": "30001", "value": "S1"},
                    {"id": "30002", "value": "S2"},
                ]
            ),
        )
    )
    async with _cloud_engine() as eng:
        snap = await eng.reflect()
    sev = snap.custom_fields["customfield_10501"]
    assert sev.options == {"S1": "30001", "S2": "30002"}


@pytest.mark.asyncio
@respx.mock
async def test_cloud_field_search_expands_searcher_key():
    """``searcherKey`` is an expandable attribute of ``GET /field/search``:
    without ``expand=searcherKey`` the listing omits it, so every field
    reflected with an empty searcher and the diff re-emitted each declared
    searcher as a phantom update on every revision — even though the earlier
    PUT had succeeded and Jira was in sync."""
    _stub_empty(respx.mock)
    route = respx.get(f"{CLOUD_ROOT}/field/search").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {
                        "id": "customfield_10503",
                        "name": "Env",
                        "schema": {"custom": "com.atlassian.jira.plugin.system.customfieldtypes:textfield"},
                        "searcherKey": "com.atlassian.jira.plugin.system.customfieldtypes:textsearcher",
                    },
                ]
            ),
        )
    )
    respx.get(f"{CLOUD_ROOT}/field/customfield_10503/context").mock(
        return_value=httpx.Response(200, json=_paginated([{"id": "ctx-text", "isGlobalContext": True}]))
    )
    async with _cloud_engine() as eng:
        snap = await eng.reflect()
    assert snap.custom_fields["customfield_10503"].searcher_key == (
        "com.atlassian.jira.plugin.system.customfieldtypes:textsearcher"
    )
    for call in route.calls:
        assert call.request.url.params.get("expand") == "searcherKey"


@pytest.mark.asyncio
@respx.mock
async def test_cloud_select_field_without_context_yields_empty_options():
    """Defensive: a select field with no contexts at all (edge case) is allowed."""
    _stub_empty(respx.mock)
    respx.get(f"{CLOUD_ROOT}/field/search").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {
                        "id": "customfield_10502",
                        "name": "Empty Select",
                        "schema": {"custom": "com.atlassian.jira.plugin.system.customfieldtypes:select"},
                    },
                ]
            ),
        )
    )
    respx.get(f"{CLOUD_ROOT}/field/customfield_10502/context").mock(
        return_value=httpx.Response(200, json=_paginated([]))
    )
    async with _cloud_engine() as eng:
        snap = await eng.reflect()
    assert snap.custom_fields["customfield_10502"].options == {}


# ── TMP detection in project reflection ──────────────────────────────
@pytest.mark.asyncio
@respx.mock
async def test_cloud_reflects_tmp_project_style():
    _stub_empty(respx.mock)
    respx.get(f"{CLOUD_ROOT}/project/search").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {
                        "id": "10000",
                        "key": "PLAT",
                        "name": "Platform",
                        "projectTypeKey": "software",
                        "style": "classic",
                        "lead": {"accountId": "abc123"},
                    },
                    {
                        "id": "10010",
                        "key": "TMP1",
                        "name": "Team One",
                        "projectTypeKey": "software",
                        "style": "next-gen",
                        "lead": {"accountId": "def456"},
                    },
                ]
            ),
        )
    )
    async with _cloud_engine() as eng:
        snap = await eng.reflect()
    assert snap.projects["PLAT"].style == "classic"
    assert snap.projects["TMP1"].style == "next-gen"
    assert snap.projects["PLAT"].lead == "abc123"


# ── Cloud reads field-config items at /fields, not /items ────────────
@pytest.mark.asyncio
@respx.mock
async def test_cloud_reads_field_configuration_items_at_fields_endpoint():
    """Cloud's field-configuration items endpoint is documented as
    /rest/api/3/fieldconfiguration/{id}/fields (verified against the Cloud
    Platform OpenAPI). This test confirms the dialect routes to that
    segment."""
    _stub_empty(respx.mock)
    respx.get(f"{CLOUD_ROOT}/fieldconfiguration").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {"id": "10000", "name": "Default Field Configuration", "description": ""},
                ]
            ),
        )
    )
    fields_route = respx.get(f"{CLOUD_ROOT}/fieldconfiguration/10000/fields").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {"id": "summary", "isRequired": True, "isHidden": False},
                    {"id": "customfield_10042", "isRequired": False, "isHidden": False},
                ]
            ),
        )
    )
    # /items must NOT be called on Cloud.
    items_route = respx.get(f"{CLOUD_ROOT}/fieldconfiguration/10000/items").mock(
        return_value=httpx.Response(
            404,
            json={"errorMessages": ["No endpoint"], "errors": {}},
        )
    )
    async with _cloud_engine() as eng:
        snap = await eng.reflect()
    fc = snap.field_configurations["10000"]
    assert set(fc.items) == {"summary", "customfield_10042"}
    assert fc.items["summary"].required is True
    assert fields_route.called
    assert not items_route.called


# ── Bulk projectId filter chunking (M10) ─────────────────────────────
@pytest.mark.asyncio
@respx.mock
async def test_reflect_project_scheme_bindings_chunk_project_ids():
    """A tenant with more projects than one request's projectId cap must
    still reflect: ids are chunked (batch 50) and results merged, instead
    of one oversized request that 400s or silently truncates (M10)."""
    _stub_empty(respx.mock)
    respx.get(f"{CLOUD_ROOT}/config/fieldschemes").mock(
        return_value=httpx.Response(404, json={"errorMessages": ["not enabled"]})
    )
    projects = [{"id": str(100 + i), "key": f"P{i}", "name": f"Project {i}"} for i in range(55)]
    respx.get(f"{CLOUD_ROOT}/project/search").mock(return_value=httpx.Response(200, json=_paginated(projects)))
    # last page startAt extends; simple full-page single response is fine
    its_route = respx.get(f"{CLOUD_ROOT}/issuetypescheme/project").mock(
        return_value=httpx.Response(200, json=_paginated([{"issueTypeScheme": {"id": "900"}, "projectIds": ["100"]}]))
    )
    async with _cloud_engine() as eng:
        snap = await eng.reflect()
    # 55 ids / batch 50 → 2 requests per binding endpoint.
    assert its_route.call_count == 2
    assert snap.projects["P0"].issuetype_scheme_id == "900"


@pytest.mark.asyncio
@respx.mock
async def test_reflect_sends_each_chunk_with_its_own_ids():
    """Guard the actual failure mode: a single request carrying all ids
    would 400. Assert the per-request ids stay within the batch size."""
    _stub_empty(respx.mock)
    respx.get(f"{CLOUD_ROOT}/config/fieldschemes").mock(
        return_value=httpx.Response(404, json={"errorMessages": ["not enabled"]})
    )
    projects = [{"id": str(100 + i), "key": f"P{i}", "name": f"Project {i}"} for i in range(55)]
    respx.get(f"{CLOUD_ROOT}/project/search").mock(return_value=httpx.Response(200, json=_paginated(projects)))
    route = respx.get(f"{CLOUD_ROOT}/issuetypescheme/project").mock(
        return_value=httpx.Response(200, json=_paginated([]))
    )
    async with _cloud_engine() as eng:
        await eng.reflect()
    id_counts = []
    for call in route.calls:
        request_url = str(call.request.url)
        id_counts.append(request_url.count("projectId="))
    assert len(id_counts) == 2
    assert id_counts[0] == 50
    assert id_counts[1] == 5


# ── Issue security schemes: levels actually reflected (H8, M16) ──────
@pytest.mark.asyncio
@respx.mock
async def test_reflect_issue_security_schemes_embeds_levels_and_members():
    """The list endpoint never carries levels; without the per-scheme GET
    every reflect produced levels=[] and declared levels diffed as eternal
    phantom drift (H8)."""
    _stub_empty(respx.mock)
    respx.get(f"{CLOUD_ROOT}/issuesecurityschemes").mock(
        return_value=httpx.Response(
            200,
            json=_paginated_security_schemes(
                [{"id": 10000, "name": "Sec", "description": "", "defaultSecurityLevelId": 10021}]
            ),
        )
    )
    respx.get(f"{CLOUD_ROOT}/issuesecurityschemes/10000").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": 10000,
                "levels": [
                    {
                        "id": 10021,
                        "name": "Admins",
                        "description": "Only admins see it",
                        "isDefault": True,
                        "members": [{"id": 1, "holder": {"type": "user", "name": "acct-1"}}],
                    },
                    {
                        "id": 10022,
                        "name": "Groups",
                        "description": "",
                        "isDefault": False,
                        # No inline members: the level-member endpoint fills in.
                    },
                ],
            },
        )
    )
    respx.get(f"{CLOUD_ROOT}/issuesecurityschemes/level/member").mock(
        return_value=httpx.Response(
            200,
            json={
                "values": [
                    {"id": 2, "holder": {"type": "group", "name": "admins"}},
                    {"id": 3, "holder": {"type": "user", "name": "acct-2"}},
                ]
            },
        )
    )
    async with _cloud_engine() as eng:
        snap = await eng.reflect()
    scheme = snap.security_schemes["10000"]
    assert [lv.id for lv in scheme.levels] == ["10021", "10022"]
    assert scheme.levels[0].members[0].type == "user"
    assert scheme.levels[1].members[0].type == "group"
    assert scheme.default_security_level_id == "10021"


@pytest.mark.asyncio
@respx.mock
async def test_add_issue_security_level_member_tolerates_duplicate_400():
    """Jira 400s with this exact body when the member is already in the
    level (added out-of-band, or by a run that crashed before its state
    persist). That member is present, so the add must act as a no-op —
    aborting made every mixed-scheme upgrade repeat forever."""
    from stint.exceptions import BadRequestError

    duplicate_body = {
        "errorMessages": ["Issue security scheme level member with the type user already exists."],
        "errors": {},
    }
    put = respx.put(f"{CLOUD_ROOT}/issuesecurityschemes/sc-9/level/10022/member").mock(
        side_effect=[
            httpx.Response(400, json=duplicate_body),  # tolerated: the member is present
            httpx.Response(400, json={"errorMessages": ["Unknown member"], "errors": {}}),
        ]
    )
    async with _cloud_engine() as eng:
        await eng.dialect.add_issue_security_level_member(
            scheme_id="sc-9", level_id="10022", member_type="user", member_id_or_name="acct-1"
        )
        # Any unrecognized 400 must still propagate:
        with pytest.raises(BadRequestError):
            await eng.dialect.add_issue_security_level_member(
                scheme_id="sc-9", level_id="10022", member_type="user", member_id_or_name="acct-1"
            )
    assert len(put.calls) == 2


@pytest.mark.asyncio
@respx.mock
async def test_reflect_security_level_members_paginated():
    """The level-member endpoint is a PageBean: a single page silently
    truncates and the diff invents phantom member adds for everything past
    the cut. Members spread over two pages must all be reflected."""
    _stub_empty(respx.mock)
    respx.get(f"{CLOUD_ROOT}/issuesecurityschemes").mock(
        return_value=httpx.Response(
            200,
            json=_paginated_security_schemes([{"id": 10000, "name": "Sec", "description": ""}]),
        )
    )
    respx.get(f"{CLOUD_ROOT}/issuesecurityschemes/10000").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": 10000,
                "levels": [{"id": 10021, "name": "Admins", "description": "", "isDefault": False}],
            },
        )
    )
    page_one = httpx.Response(
        200,
        json={
            "values": [{"id": 1, "holder": {"type": "group", "parameter": "admins"}}],
            "startAt": 0,
            "maxResults": 1,
            "isLast": False,
        },
    )
    page_two = httpx.Response(
        200,
        json={
            "values": [{"id": 2, "holder": {"type": "user", "parameter": "acct-2"}}],
            "startAt": 1,
            "maxResults": 1,
            "isLast": True,
        },
    )
    respx.get(f"{CLOUD_ROOT}/issuesecurityschemes/level/member", params={"startAt": 0}).mock(return_value=page_one)
    respx.get(f"{CLOUD_ROOT}/issuesecurityschemes/level/member", params={"startAt": 1}).mock(return_value=page_two)
    async with _cloud_engine() as eng:
        snap = await eng.reflect()
    members = snap.security_schemes["10000"].levels[0].members
    assert [m.parameter for m in members] == ["admins", "acct-2"]


@pytest.mark.asyncio
@respx.mock
async def test_reflect_security_level_empty_inline_members_still_fetch():
    """Jira can strip inline ``members`` to an empty list on a level that
    does have members; treating that as "no members" hid them from the diff,
    which then re-emitted member adds Jira rejected as duplicates."""
    _stub_empty(respx.mock)
    respx.get(f"{CLOUD_ROOT}/issuesecurityschemes").mock(
        return_value=httpx.Response(
            200,
            json=_paginated_security_schemes([{"id": 10000, "name": "Sec", "description": ""}]),
        )
    )
    respx.get(f"{CLOUD_ROOT}/issuesecurityschemes/10000").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": 10000,
                "levels": [
                    {"id": 10021, "name": "Admins", "description": "", "isDefault": False, "members": []},
                ],
            },
        )
    )
    respx.get(f"{CLOUD_ROOT}/issuesecurityschemes/level/member").mock(
        return_value=httpx.Response(
            200,
            json={"values": [{"id": 2, "holder": {"type": "user", "parameter": "acct-2"}}]},
        )
    )
    async with _cloud_engine() as eng:
        snap = await eng.reflect()
    members = snap.security_schemes["10000"].levels[0].members
    assert [m.parameter for m in members] == ["acct-2"]


@pytest.mark.asyncio
@respx.mock
async def test_set_default_issue_security_levels_accepts_null_to_reset():
    """The API documents ``defaultLevelId: null`` as "reset the default
    level". Sending the key with a null value is the only way to unset it,
    and the body must still include the scheme id."""
    route = respx.put(f"{CLOUD_ROOT}/issuesecurityschemes/level/default").mock(return_value=httpx.Response(204))
    async with _cloud_engine() as eng:
        await eng.dialect.set_default_issue_security_levels({"sc-9": None})
    assert route.calls.call_count == 1
    body = json.loads(route.calls[0].request.content)
    assert body == {"defaultValues": [{"issueSecuritySchemeId": "sc-9", "defaultLevelId": None}]}


@pytest.mark.asyncio
@respx.mock
async def test_reflect_select_field_keeps_description_through_options_rebuild():
    """Select-style fields get their snapshot rebuilt to attach options; the
    rebuild dropped `description`, so every select field reflected "" and the
    diff re-emitted a description update on every autogenerate (the
    bug_severity phantom). The rebuild must carry the parsed description."""
    _stub_empty(respx.mock)
    respx.get(f"{CLOUD_ROOT}/field/search").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {
                        "id": "customfield_10040",
                        "name": "Severity",
                        "description": "Bug severity classification",
                        "schema": {"custom": "com.atlassian.jira.plugin.system.customfieldtypes:select"},
                    },
                    {
                        "id": "customfield_10041",
                        "name": "Plain",
                        "description": "Text payload kept",
                        "schema": {"custom": "com.atlassian.jira.plugin.system.customfieldtypes:textfield"},
                    },
                ]
            ),
        )
    )
    respx.get(f"{CLOUD_ROOT}/field/customfield_10040/context").mock(
        return_value=httpx.Response(
            200,
            json=_paginated([{"id": "ctx-1"}]),
        )
    )
    respx.get(f"{CLOUD_ROOT}/field/customfield_10040/context/ctx-1/option").mock(
        return_value=httpx.Response(
            200,
            json=_paginated([{"id": 1, "value": "S1"}, {"id": 2, "value": "S2"}]),
        )
    )
    respx.get(f"{CLOUD_ROOT}/field/customfield_10041/context").mock(
        return_value=httpx.Response(200, json=_paginated([{"id": "ctx-plain", "isGlobalContext": True}]))
    )
    async with _cloud_engine() as eng:
        snap = await eng.reflect()
    assert snap.custom_fields["customfield_10040"].description == "Bug severity classification"
    assert snap.custom_fields["customfield_10040"].options == {"S1": "1", "S2": "2"}
    # Non-rebuilt (text-style) fields keep theirs too — unchanged baseline.
    assert snap.custom_fields["customfield_10041"].description == "Text payload kept"


@pytest.mark.asyncio
@respx.mock
async def test_reflect_issue_security_levels_capture_holder_parameter():
    """Member comparison and member-add need ``holder.parameter`` (group name
    or accountId); the display name is often absent. Inline scheme payload
    members capture it too."""
    _stub_empty(respx.mock)
    respx.get(f"{CLOUD_ROOT}/issuesecurityschemes").mock(
        return_value=httpx.Response(
            200,
            json=_paginated_security_schemes([{"id": 10000, "name": "Sec", "description": ""}]),
        )
    )
    respx.get(f"{CLOUD_ROOT}/issuesecurityschemes/10000").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": 10000,
                "levels": [
                    {
                        "id": "10021",
                        "name": "Groups",
                        "members": [{"id": 2, "holder": {"type": "group", "parameter": "jira-admins"}}],
                    },
                ],
            },
        )
    )
    async with _cloud_engine() as eng:
        snap = await eng.reflect()
    member = snap.security_schemes["10000"].levels[0].members[0]
    assert member.parameter == "jira-admins"
    assert member.type == "group"


@pytest.mark.asyncio
@respx.mock
async def test_reflect_projects_captures_issue_security_scheme_binding():
    """ProjectSnapshot.issue_security_scheme_id feeds the project-binding
    diff: a project associated with a scheme reflects it like its sibling
    issuetype/screen/FC bindings."""
    _stub_empty(respx.mock)
    respx.get(f"{CLOUD_ROOT}/project/search").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {
                        "id": "p-1",
                        "key": "SEC",
                        "name": "Sec",
                        "projectTypeKey": "software",
                    }
                ]
            ),
        )
    )
    respx.get(f"{CLOUD_ROOT}/issuesecurityschemes/project").mock(
        return_value=httpx.Response(
            200,
            json=_paginated([{"issueSecuritySchemeId": 10001, "projectId": "p-1"}]),
        )
    )
    async with _cloud_engine() as eng:
        snap = await eng.reflect()
    assert snap.projects["SEC"].issue_security_scheme_id == "10001"


@pytest.mark.asyncio
@respx.mock
async def test_reflect_issue_security_schemes_bare_envelope_terminates():
    """GET /issuesecurityschemes is not paginated (no parameters; bare
    ``{"issueSecuritySchemes": [...]}`` with no ``startAt``/``isLast``).
    Routing it through ``paginate`` made reflect re-request the same page
    with ``startAt=N`` forever — the reported ``revision --autogenerate``
    hang, silent after the synthetic-screens warning from the step before.
    The dialect must read the envelope once."""
    _stub_empty(respx.mock)
    list_route = respx.get(f"{CLOUD_ROOT}/issuesecurityschemes").mock(
        return_value=httpx.Response(
            200,
            json=_paginated_security_schemes([{"id": 10000, "name": "Sec", "description": ""}]),
        )
    )
    respx.get(f"{CLOUD_ROOT}/issuesecurityschemes/10000").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": 10000,
                "levels": [
                    {
                        "id": 10021,
                        "name": "Admins",
                        "description": "",
                        "isDefault": True,
                        "members": [{"id": 1, "holder": {"type": "user", "name": "acct-1"}}],
                    }
                ],
            },
        )
    )
    respx.get(f"{CLOUD_ROOT}/issuesecurityschemes/level/member").mock(
        return_value=httpx.Response(200, json={"values": []})
    )
    async with _cloud_engine() as eng:
        snap = await eng.reflect()
    assert list_route.call_count == 1
    assert set(snap.security_schemes) == {"10000"}
    assert [lv.id for lv in snap.security_schemes["10000"].levels] == ["10021"]


@pytest.mark.asyncio
@respx.mock
async def test_create_custom_field_sends_searcher_key():
    """Without searcherKey Jira creates a field with search template None:
    it can be written and read, but every JQL clause on it 400s (live tenant,
    2026-11). The create write must carry the searcher."""
    from stint.fields import SelectField

    route = respx.post(f"{CLOUD_ROOT}/field").mock(return_value=httpx.Response(201, json={"id": "customfield_10042"}))
    async with _cloud_engine() as eng:
        field_id = await eng.dialect.create_custom_field(
            name="Severity",
            description="",
            type_id=SelectField.jira_type_id,
            searcher_key=SelectField.searcher_key,
        )
    assert field_id == "customfield_10042"
    body = json.loads(route.calls[0].request.content)
    assert body["searcherKey"] == SelectField.searcher_key


@pytest.mark.asyncio
@respx.mock
async def test_set_field_scheme_item_tolerates_immutable_required_parameter():
    """v2 field schemes reject per-item parameter changes for system fields
    whose required-ness Jira fixes (e.g. summary: 400 + per-item results
    "Field summary cannot have required changed"). The field already behaves
    as required, so that denial is a no-op, not a migration failure
    (live-tenant observed, 2026-11). Unknown per-item errors still raise."""
    respx.get(f"{CLOUD_ROOT}/config/fieldschemes").mock(
        return_value=httpx.Response(200, json={"values": [], "startAt": 0, "isLast": True})
    )
    # association happens before the parameters write:
    respx.put(f"{CLOUD_ROOT}/config/fieldschemes/fields").mock(return_value=httpx.Response(200, json={}))
    respx.put(f"{CLOUD_ROOT}/config/fieldschemes/fields/parameters").mock(
        return_value=httpx.Response(
            400,
            json={
                "results": [
                    {
                        "fieldId": "summary",
                        "schemeId": 67,
                        "success": False,
                        "error": "Field summary cannot have required changed",
                    }
                ]
            },
        )
    )
    async with _cloud_engine() as eng:
        # No raise:
        await eng.dialect.set_field_configuration_item("53", field_id="summary", required=True)

    # A different, unrecognized error must still fail the migration:
    respx.put(f"{CLOUD_ROOT}/config/fieldschemes/fields/parameters").mock(
        return_value=httpx.Response(
            400,
            json={
                "results": [
                    {"fieldId": "summary", "schemeId": 67, "success": False, "error": "Field summary is cursed"}
                ]
            },
        )
    )
    from stint.exceptions import BadRequestError

    async with _cloud_engine() as eng:
        with pytest.raises(BadRequestError):
            await eng.dialect.set_field_configuration_item("53", field_id="summary", required=True)


@pytest.mark.asyncio
@respx.mock
async def test_create_issue_security_scheme_raises_on_missing_id():
    """Empty 2xx body → _expect_id's ReflectionError, not an AttributeError,
    and not a silently-untracked created scheme (M16)."""
    from stint.exceptions import ReflectionError

    respx.post(f"{CLOUD_ROOT}/issuesecurityschemes").mock(return_value=httpx.Response(200, json={}))
    async with _cloud_engine() as eng:
        with pytest.raises(ReflectionError):
            await eng.dialect.create_issue_security_scheme(name="S")


# ── Work-type id cache invalidation (M11) ────────────────────────────
@pytest.mark.asyncio
@respx.mock
async def test_create_and_delete_issuetype_invalidate_work_type_cache():
    """Without the reset, "visible everywhere except X" restrictions are
    built from a stale set that silently excludes a freshly created
    issuetype (M11)."""
    respx.get(f"{CLOUD_ROOT}/issuetype").mock(
        side_effect=[
            httpx.Response(200, json=[{"id": "1"}]),
            httpx.Response(200, json=[{"id": "1"}, {"id": "2"}]),
            httpx.Response(200, json=[{"id": "1"}]),
        ]
    )
    respx.post(f"{CLOUD_ROOT}/issuetype").mock(return_value=httpx.Response(201, json={"id": "2"}))
    respx.delete(f"{CLOUD_ROOT}/issuetype/2").mock(return_value=httpx.Response(204))
    async with _cloud_engine() as eng:
        assert await eng.dialect._all_work_type_ids() == frozenset({"1"})
        await eng.dialect.create_issuetype(name="New")
        # The cache was reset after the create: the fresh id shows up.
        assert await eng.dialect._all_work_type_ids() == frozenset({"1", "2"})
        await eng.dialect.delete_issuetype("2")
        assert await eng.dialect._all_work_type_ids() == frozenset({"1"})


# ── L2: default context prefers the global context ───────────────────
@pytest.mark.asyncio
@respx.mock
async def test_default_context_id_prefers_global_context():
    """/field/{id}/context does not order the default context first; the API
    does not guarantee ordering, so prefer ``isGlobalContext: true``."""
    respx.get(f"{CLOUD_ROOT}/field/customfield_1/context").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {"id": "10100", "name": "Scoped", "isGlobalContext": False},
                    {"id": "10101", "name": "Global", "isGlobalContext": True},
                ]
            ),
        )
    )
    async with _cloud_engine() as eng:
        ctx_id = await eng.dialect._default_context_id("customfield_1")
    assert ctx_id == "10101"


@pytest.mark.asyncio
@respx.mock
async def test_default_context_id_falls_back_to_first_context():
    """No entry is the global context (e.g. a project-scoped field): keep
    the previous behavior and take the first entry."""
    respx.get(f"{CLOUD_ROOT}/field/customfield_1/context").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {"id": "10100", "name": "Scoped A", "isGlobalContext": False},
                    {"id": "10101", "name": "Scoped B", "isGlobalContext": False},
                ]
            ),
        )
    )
    async with _cloud_engine() as eng:
        assert await eng.dialect._default_context_id("customfield_1") == "10100"


# ── L3: no-op security scheme update must not PUT {} ─────────────────
@pytest.mark.asyncio
@respx.mock
async def test_update_issue_security_scheme_noop_puts_nothing():
    """A no-op apply (no name/description changes) would PUT an empty body;
    Jira rejects an empty ``{}`` with a 400, so the request must not be
    issued at all."""
    put_route = respx.put(f"{CLOUD_ROOT}/issuesecurityschemes/42").mock(return_value=httpx.Response(204))
    async with _cloud_engine() as eng:
        await eng.dialect.update_issue_security_scheme("42")
    assert put_route.call_count == 0


@pytest.mark.asyncio
@respx.mock
async def test_update_issue_security_scheme_sends_changed_fields():
    put_route = respx.put(f"{CLOUD_ROOT}/issuesecurityschemes/42").mock(return_value=httpx.Response(204))
    async with _cloud_engine() as eng:
        await eng.dialect.update_issue_security_scheme("42", name="New Name")
    assert put_route.call_count == 1
    assert json.loads(put_route.calls[0].request.read()) == {"name": "New Name"}


# ── SECURITY_SCHEME_ISSUE findings 3, 4, 7 ───────────────────────────
@pytest.mark.asyncio
@respx.mock
async def test_bad_request_error_carries_full_body_and_truncated_message():
    """Dialect helpers classify errors by parsing the JSON body; the message
    truncates at 200 chars, which made multi-item bodies unparseable and a
    tolerable error surfaced as a failure (finding 3)."""
    from stint.exceptions import BadRequestError

    long_results = {
        "results": [
            {"fieldId": f"field_{i}", "success": False, "error": "Field x cannot have required changed"}
            for i in range(40)
        ]
    }
    respx.post(f"{CLOUD_ROOT}/fieldconfiguration").mock(
        return_value=httpx.Response(400, json=long_results),
    )
    engine = _cloud_engine()
    try:
        with pytest.raises(BadRequestError) as exc_info:
            await engine.dialect.create_field_configuration(name="X")
    finally:
        await engine.close()
    body = exc_info.value.body or ""
    assert len(body) > 200  # full body kept
    # The human-readable message keeps its 200-char truncation.
    assert "field_39" not in str(exc_info.value)
    assert "field_39" in body


@pytest.mark.asyncio
@respx.mock
async def test_error_message_names_the_rejected_field_pointer():
    """Jira's 4xx bodies carry per-field pointers (the rule-management API
    answers {"errors": [{"title": ..., "field": "component:..."}]}). A raw
    200-char cut hid the pointer that names the rejected component — the
    report needed a wrapper printing the error body to find it. The
    message now extracts the pointers."""
    from stint.exceptions import BadRequestError

    respx.post(f"{CLOUD_ROOT}/anything").mock(
        return_value=httpx.Response(
            400,
            json={
                "errors": [
                    {
                        "id": "e1",
                        "status": 400,
                        "code": "FIELD_TYPE_MISMATCH",
                        "title": "It looks like this field's type doesn't match the type in your Jira instance.",
                        "field": "component:__NEW__ACTION__x.customfield_12084",
                    }
                ]
            },
        ),
    )
    engine = _cloud_engine()
    try:
        with pytest.raises(BadRequestError) as exc_info:
            await engine.dialect.client.post_json(f"{CLOUD_ROOT}/anything", json={})
    finally:
        await engine.close()
    message = str(exc_info.value)
    assert "component:__NEW__ACTION__x.customfield_12084" in message
    assert "field's type doesn't match" in message


@pytest.mark.asyncio
@respx.mock
async def test_add_screen_tab_field_tolerates_already_exists_400():
    """Re-running a partially applied migration hits "The field with id
    summary already exists on the screen." for every field the first run
    added; resume must treat that as done, not fail (finding 4)."""
    from stint.exceptions import BadRequestError

    post = respx.post(f"{CLOUD_ROOT}/screens/11655/tabs/11661/fields").mock(
        side_effect=[
            httpx.Response(
                400,
                json={"errors": {"fieldId": "The field with id summary already exists on the screen."}},
            ),
            httpx.Response(400, json={"errors": {"fieldId": "Screen is locked"}}),
        ]
    )
    async with _cloud_engine() as eng:
        await eng.dialect.add_screen_tab_field("11655", "11661", field_id="summary")
        with pytest.raises(BadRequestError):
            await eng.dialect.add_screen_tab_field("11655", "11661", field_id="summary")
    assert len(post.calls) == 2


@pytest.mark.asyncio
@respx.mock
async def test_project_role_memberships_include_group_actors():
    """A role held only through a group still counts as membership."""
    respx.get(f"{CLOUD_ROOT}/project/10010/role").mock(
        return_value=httpx.Response(
            200,
            json={
                "Administrators": f"{CLOUD_ROOT}/project/10010/role/10360",
                "Viewers": f"{CLOUD_ROOT}/project/10010/role/10361",
            },
        )
    )
    respx.get(f"{CLOUD_ROOT}/project/10010/role/10360").mock(
        return_value=httpx.Response(
            200,
            json={
                "actors": [
                    {
                        "type": "atlassian-group-role-actor",
                        "actorGroup": {"name": "Developers"},
                    }
                ]
            },
        )
    )
    respx.get(f"{CLOUD_ROOT}/project/10010/role/10361").mock(return_value=httpx.Response(200, json={"actors": []}))
    respx.get(f"{CLOUD_ROOT}/user").mock(
        return_value=httpx.Response(
            200,
            json={"accountId": "acct-svc", "groups": {"size": 1, "items": [{"name": "developers"}]}},
        )
    )
    engine = _cloud_engine()
    async with engine:
        held = await engine.dialect.project_role_memberships("10010", "acct-svc")
    assert held == {"Administrators"}


@pytest.mark.asyncio
@respx.mock
async def test_role_writes_invalidate_cached_memberships():
    """Add, remove, and rename drop the membership cache so the next read is live."""
    roles = respx.get(f"{CLOUD_ROOT}/project/10010/role").mock(
        return_value=httpx.Response(
            200,
            json={"Administrators": f"{CLOUD_ROOT}/project/10010/role/10360"},
        )
    )
    actors = respx.get(f"{CLOUD_ROOT}/project/10010/role/10360").mock(
        return_value=httpx.Response(200, json={"actors": []})
    )
    respx.get(f"{CLOUD_ROOT}/user").mock(
        return_value=httpx.Response(200, json={"accountId": "acct-svc", "groups": {"size": 0, "items": []}})
    )
    respx.post(f"{CLOUD_ROOT}/project/10010/role/10360").mock(return_value=httpx.Response(200, json={}))
    respx.delete(url__regex=rf"^{CLOUD_ROOT}/project/10010/role/10360").mock(return_value=httpx.Response(204))
    respx.put(f"{CLOUD_ROOT}/role/10360").mock(return_value=httpx.Response(204))
    engine = _cloud_engine()
    async with engine:
        dialect = engine.dialect
        assert await dialect.project_role_memberships("10010", "acct-svc") == set()
        assert roles.call_count == 1
        actors.mock(
            return_value=httpx.Response(
                200,
                json={
                    "actors": [
                        {
                            "type": "atlassian-user-role-actor",
                            "actorUser": {"accountId": "acct-svc"},
                        }
                    ]
                },
            )
        )
        await dialect.add_project_role_actors("10010", role_id="10360", users=["acct-svc"])
        assert await dialect.project_role_memberships("10010", "acct-svc") == {"Administrators"}
        actors.mock(return_value=httpx.Response(200, json={"actors": []}))
        await dialect.remove_project_role_actor("10010", role_id="10360", user="acct-svc")
        assert await dialect.project_role_memberships("10010", "acct-svc") == set()
        dialect.invalidate_role_memberships()
        await dialect.update_project_role("10360", name="Admins", description="")
        assert dialect._role_membership_cache == {}
        await dialect.add_project_role_actor("10010", role_name="Administrators", account_id="acct-svc")
        assert dialect._role_membership_cache == {}
    assert roles.call_count >= 3


@pytest.mark.asyncio
@respx.mock
async def test_add_project_role_actor_resolves_role_by_name():
    """POST /project grants the lead no role; __lead_role__ adds the lead to
    a named role so tenants granting BROWSE_PROJECTS only through roles
    don't strand the lead (finding 7)."""
    roles_url = respx.get(f"{CLOUD_ROOT}/project/12345/role").mock(
        return_value=httpx.Response(
            200,
            json={
                "Browse": f"{CLOUD_ROOT}/project/12345/role/10001",
                "atlassian-addons-project-access": f"{CLOUD_ROOT}/project/12345/role/10002",
            },
        )
    )
    post = respx.post(f"{CLOUD_ROOT}/project/12345/role/10001").mock(return_value=httpx.Response(200, json={}))
    async with _cloud_engine() as eng:
        await eng.dialect.add_project_role_actor("12345", role_name="browse", account_id="acct-1")
    assert roles_url.called
    assert post.called
    assert json.loads(post.calls[0].request.content) == {"user": ["acct-1"]}


@pytest.mark.asyncio
@respx.mock
async def test_add_project_role_actor_unknown_role_raises_with_roles():
    respx.get(f"{CLOUD_ROOT}/project/12345/role").mock(
        return_value=httpx.Response(200, json={"Browse": f"{CLOUD_ROOT}/project/12345/role/10001"})
    )
    from stint.exceptions import ConfigurationError

    async with _cloud_engine() as eng:
        with pytest.raises(ConfigurationError, match="no project role named 'Admins'"):
            await eng.dialect.add_project_role_actor("12345", role_name="Admins", account_id="acct-1")


@pytest.mark.asyncio
@respx.mock
async def test_add_project_role_actor_tolerates_already_in_role():
    respx.get(f"{CLOUD_ROOT}/project/12345/role").mock(
        return_value=httpx.Response(200, json={"Browse": f"{CLOUD_ROOT}/project/12345/role/10001"})
    )
    post = respx.post(f"{CLOUD_ROOT}/project/12345/role/10001").mock(
        return_value=httpx.Response(400, json={"errorMessages": ["User 'acct-1' is already in the role."]})
    )
    async with _cloud_engine() as eng:
        await eng.dialect.add_project_role_actor("12345", role_name="Browse", account_id="acct-1")
    assert post.called


# ── Cascading select reflect + option create (GH #21) ─────────────────
@pytest.mark.asyncio
@respx.mock
async def test_cloud_reflect_cascading_child_options():
    """A cascading select field's flat option list is parsed into parents +
    nested children via optionId."""
    _stub_empty(respx.mock)
    respx.get(f"{CLOUD_ROOT}/field/search").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {
                        "id": "customfield_10503",
                        "name": "Environment",
                        "schema": {"custom": "com.atlassian.jira.plugin.system.customfieldtypes:cascadingselect"},
                    },
                ]
            ),
        )
    )
    respx.get(f"{CLOUD_ROOT}/field/customfield_10503/context").mock(
        return_value=httpx.Response(
            200,
            json=_paginated([{"id": "21000", "name": "Default", "isGlobalContext": True}]),
        )
    )
    respx.get(f"{CLOUD_ROOT}/field/customfield_10503/context/21000/option").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {"id": "30001", "value": "dev"},
                    {"id": "30002", "value": "prod"},
                    {"id": "30003", "value": "eu", "optionId": "30001"},
                    {"id": "30004", "value": "us", "optionId": "30001"},
                ]
            ),
        )
    )
    async with _cloud_engine() as eng:
        snap = await eng.reflect()
    cf = snap.custom_fields["customfield_10503"]
    assert cf.options == {"dev": "30001", "prod": "30002"}
    assert cf.child_options == {"dev": {"eu": "30003", "us": "30004"}}


@pytest.mark.asyncio
@respx.mock
async def test_cloud_add_custom_field_option_child_sends_optionid():
    """A child option create sends {value, optionId} against the parent's
    option id (pinned live; the v3 cascading shape)."""
    respx.get(f"{CLOUD_ROOT}/field/customfield_10503/context").mock(
        return_value=httpx.Response(
            200,
            json=_paginated([{"id": "21000", "name": "Default", "isGlobalContext": True}]),
        )
    )
    route = respx.post(f"{CLOUD_ROOT}/field/customfield_10503/context/21000/option").mock(
        return_value=httpx.Response(200, json={"options": [{"id": "30005", "value": "eu", "optionId": "30001"}]})
    )
    dialect = JiraCloudDialect(JiraHTTPClient(BASE, auth=APITokenAuth(email="a@b.c", token="t")))
    opt_id = await dialect.add_custom_field_option("customfield_10503", "eu", parent_id="30001")
    assert opt_id == "30005"
    assert route.calls.last.request.content.decode() == '{"options":[{"value":"eu","optionId":"30001"}]}'


@pytest.mark.asyncio
@respx.mock
async def test_read_workflow_by_name_pages_past_partial_matches():
    """``queryString`` is a partial match. A full first page of names that
    merely contain the requested name must not hide the exact match."""

    def _page(request: httpx.Request) -> httpx.Response:
        start = int(request.url.params.get("startAt", "0"))
        if start == 0:
            values = [{"id": f"other-{i}", "name": f"Tracker Workflow {i}"} for i in range(50)]
            return httpx.Response(200, json={"values": values, "statuses": [], "isLast": False})
        return httpx.Response(
            200,
            json={"values": [{"id": "exact", "name": "Tracker Workflow"}], "statuses": [], "isLast": True},
        )

    route = respx.get(f"{CLOUD_ROOT}/workflows/search").mock(side_effect=_page)
    dialect = JiraCloudDialect(JiraHTTPClient(BASE, auth=APITokenAuth(email="a@b.c", token="t")))
    found = await dialect.read_workflow_by_name("Tracker Workflow")
    assert found is not None
    assert found.id == "exact"
    assert route.calls.last.request.url.params["expand"] == "values.transitions"


@pytest.mark.asyncio
@respx.mock
async def test_user_groups_reads_full_list_when_expand_is_truncated():
    respx.get(f"{CLOUD_ROOT}/user").mock(
        return_value=httpx.Response(
            200,
            json={"groups": {"size": 2, "items": [{"name": "jira-users"}]}},
        )
    )
    groups_route = respx.get(f"{CLOUD_ROOT}/user/groups").mock(
        return_value=httpx.Response(200, json=[{"name": "jira-users"}, {"name": "ops"}])
    )
    dialect = JiraCloudDialect(JiraHTTPClient(BASE, auth=APITokenAuth(email="a@b.c", token="t")))
    names = await dialect.user_groups("acct-1")
    assert names == frozenset({"jira-users", "ops"})
    assert groups_route.called
