"""Offline coverage for TMP dialect modules that existing tests leave
partial: desired-state wiring, dialect identity/error branches, ops
delete/adopt/update, reconcile apply dispatch, precheck actor resolution,
and stamp mapping-preservation branches.

HTTP is respx-mocked. TmpDialect construction emits the experimental
warning; these tests ignore it the same way existing TMP tests do.
"""

from __future__ import annotations

import json
import warnings
from typing import Any

import httpx
import pytest
import respx

from stint import CustomField, IssueType, Project, Screen
from stint.autogen.desired import DesiredAutomationRule
from stint.client.auth import APITokenAuth
from stint.client.http import JiraHTTPClient
from stint.dialects.jira.tmp.desired import TmpDesired, TmpDesiredField, TmpDesiredWorkType, build_tmp_desired
from stint.dialects.jira.tmp.dialect import TmpDialect, _parse_field_option
from stint.dialects.jira.tmp.graphql import FIELDS_GATEWAY_PATH, LAYOUT_READ_PATH
from stint.dialects.jira.tmp.internal_rest import ISSUE_LAYOUTS_PATH, SIMPLIFIED_PATH
from stint.dialects.jira.tmp.models import (
    TmpLayout,
    TmpLayoutItem,
    TmpLayoutOwner,
    TmpProjectContext,
    TmpSnapshot,
)
from stint.dialects.jira.tmp.ops import (
    TmpApplyContext,
    _find_template_in_snapshot,
    tmp_delete_automation_rule,
    tmp_delete_field,
    tmp_delete_worktype,
    tmp_set_layout,
    tmp_upsert_automation_rule,
    tmp_upsert_worktype,
)
from stint.dialects.jira.tmp.precheck import precheck_guard_actors
from stint.dialects.jira.tmp.reconcile import (
    AdoptField,
    DeleteAutomationRule,
    DeleteField,
    DeleteWorkType,
    DropFieldMapping,
    SetLayout,
    TmpChange,
    UpdateField,
    UpsertAutomationRule,
    _field_drifted,
    _layout_drifted,
    _tmp_rule_payload_comparable,
    apply_tmp_plan,
    find_untracked_fields,
    plan_tmp,
    plan_tmp_automation,
)
from stint.dialects.jira.tmp.stamp import stamp_tmp
from stint.dialects.jira.tmp.state import TmpState
from stint.exceptions import ConfigurationError, ReflectionError, TmpApiError
from stint.fields import SelectField, TextField
from stint.registry import registry
from stint.schema.field_config import FieldConfiguration
from stint.state.file import AutomationRuleMapping, CustomFieldMapping, ProjectMapping, StateFile, TmpProjectState
from stint.state.snapshot import (
    AutomationRuleSnapshot,
    CustomFieldSnapshot,
    IssueTypeSnapshot,
    ProjectSnapshot,
    ServerInfoSnapshot,
    Snapshot,
)

BASE = "https://cumulusec.atlassian.net"
GATEWAY_URL = f"{BASE}{FIELDS_GATEWAY_PATH}"
GIRA_URL = f"{BASE}{LAYOUT_READ_PATH}"
SIMPLIFIED_URL = f"{BASE}{SIMPLIFIED_PATH}"
ISSUE_LAYOUTS_URL = f"{BASE}{ISSUE_LAYOUTS_PATH}"
API_ROOT = f"{BASE}/rest/api/3"
TENANT_INFO_URL = f"{BASE}/_edge/tenant_info"
ISSUETYPE_PROJECT_URL = f"{API_ROOT}/issuetype/project"
CLOUD_ID = "cloud-1"
AUTOMATION_ROOT = f"https://api.atlassian.com/automation/public/jira/{CLOUD_ID}/rest/v1"


@pytest.fixture(autouse=True)
def _isolate_registry():
    registry.reset()
    yield
    registry.reset()


def _client() -> JiraHTTPClient:
    return JiraHTTPClient(BASE, auth=APITokenAuth(email="you@example.com", token="tok"))


def _dialect() -> TmpDialect:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        return TmpDialect(_client())


def _project() -> TmpProjectContext:
    return TmpProjectContext(
        cloud_id=CLOUD_ID,
        project_id="10001",
        project_uuid="proj-uuid-1",
        key="VM",
        name="Vulnerability Management",
    )


def _ctx(
    state: TmpState | None = None,
    *,
    file_state: StateFile | None = None,
) -> TmpApplyContext:
    return TmpApplyContext(
        dialect=_dialect(),
        project=_project(),
        state=state or TmpState(),
        file_state=file_state,
    )


def _empty_core() -> Snapshot:
    return Snapshot(server_info=ServerInfoSnapshot(deployment_type="Cloud", version="x", base_url=BASE))


def _item(
    field_id: str,
    name: str,
    *,
    custom: bool = True,
    global_: bool = False,
    position: int = 100,
    type_key: str = TextField.jira_type_id,
) -> TmpLayoutItem:
    return TmpLayoutItem(
        field_id=field_id,
        key=field_id,
        name=name,
        type_key=type_key,
        custom=custom,
        global_=global_,
        required=False,
        section="primary",
        position=position,
        external_uuid="u",
        description="",
        operations={},
        provider={},
    )


def _layout(*items: TmpLayoutItem, layout_id: str = "layout-1", name: str = "Bug") -> TmpLayout:
    return TmpLayout(
        layout_id=layout_id,
        owner=TmpLayoutOwner(id="10007", name=name, description="A bug", avatar_id="1", icon_url="x"),
        items=items,
    )


def _put_response(layout_id: str = "layout-1") -> dict[str, Any]:
    return {
        "owners": [
            {
                "type": "ISSUE_TYPE",
                "data": {"id": 10007, "name": "Bug", "description": "A bug", "avatarId": 1, "iconUrl": "x"},
            }
        ],
        "issueLayoutConfig": {"items": []},
        "layoutId": layout_id,
    }


def _field_edit_response(field_id: str, name: str) -> dict[str, Any]:
    return {
        "data": {
            "jira": {
                "editCustomField": {
                    "success": True,
                    "fieldAssociationWithIssueTypes": {
                        "field": {"fieldId": field_id, "name": name, "description": "", "scope": "PROJECT"},
                        "fieldOptions": {"edges": [], "pageInfo": {"hasNextPage": False}},
                    },
                }
            }
        }
    }


def _rule(
    alias: str = "rule_a",
    *,
    name: str = "Rule A",
    refs: tuple[tuple[str, str, str], ...] = (),
    payload: dict[str, Any] | None = None,
    enabled: bool = True,
    scope: tuple[str, ...] = ("VM",),
) -> DesiredAutomationRule:
    return DesiredAutomationRule(
        alias=alias,
        name=name,
        description="",
        payload=payload
        if payload is not None
        else {"components": [{"component": "ACTION", "type": "jira.issue.comment"}]},
        refs=refs,
        enabled=enabled,
        scope_projects=scope,
    )


def _layout_read_payload(
    *,
    include_non_field: bool = False,
    drop_config_page_info: bool = False,
) -> dict[str, Any]:
    nodes: list[dict[str, Any]] = [
        {"__typename": "JiraIssueItemFieldItem", "fieldItemId": "summary", "containerPosition": 100}
    ]
    if include_non_field:
        nodes.insert(0, {"__typename": "JiraIssueItemTabItem", "fieldItemId": "tab-1"})
    config_items: dict[str, Any] = {
        "nodes": [
            {
                "__typename": "JiraIssueLayoutFieldItemConfiguration",
                "fieldItemId": "summary",
                "key": "summary",
                "name": "Summary",
                "type": "summary",
                "custom": False,
                "global": True,
                "required": True,
                "externalUuid": "1ddf370e",
                "description": "",
                "operations": {},
                "provider": {},
            }
        ]
    }
    if not drop_config_page_info:
        config_items["pageInfo"] = {"hasNextPage": False}
    return {
        "data": {
            "issueLayoutConfiguration": {
                "__typename": "JiraIssueLayoutConfigurationResult",
                "issueLayoutResult": {
                    "id": "layout-1",
                    "usageInfo": {
                        "edges": [
                            {
                                "currentProject": True,
                                "node": {
                                    "layoutOwners": [
                                        {
                                            "__typename": "JiraIssueLayoutIssueTypeOwner",
                                            "id": "10007",
                                            "name": "Task",
                                            "description": "",
                                            "avatarId": "1",
                                            "iconUrl": "x",
                                        }
                                    ]
                                },
                            }
                        ]
                    },
                    "containers": [
                        {
                            "containerType": "CONTENT",
                            "items": {"nodes": nodes, "pageInfo": {"hasNextPage": False}},
                        }
                    ],
                },
                "metadata": {"configuration": {"items": config_items}},
            }
        }
    }


# ── desired.py ──────────────────────────────────────────────────────
def test_wired_fields_on_screens_and_field_configurations_are_excluded():
    """Screen and FieldConfiguration references count as wiring, so a
    mixed module's CMP-facing fields are not claimed by the TMP builder."""
    screen_cf = CustomField(alias="on_screen", name="On Screen", type=TextField)
    required_cf = CustomField(alias="fc_required", name="FC Required", type=TextField)
    hidden_cf = CustomField(alias="fc_hidden", name="FC Hidden", type=TextField)
    Screen(alias="bug_screen", name="Bug Screen", fields=["summary", screen_cf])
    FieldConfiguration(
        alias="bug_fc",
        name="Bug FC",
        required=[required_cf, "summary"],
        hidden=[hidden_cf],
    )

    class _Bug(IssueType):
        __alias__ = "bug"
        __title__ = "Bug"

    class _Vuln(Project):
        __key__ = "VM"
        __style__ = "team-managed"
        __issuetypes__ = [_Bug]

    desired = build_tmp_desired(_Vuln)
    assert "on_screen" not in desired.fields
    assert "fc_required" not in desired.fields
    assert "fc_hidden" not in desired.fields


def test_unwired_field_from_another_module_is_not_claimed():
    leaked = CustomField(alias="other_mod", name="Other", type=TextField)
    leaked._declared_module = "sibling_schema"

    class _Bug(IssueType):
        __alias__ = "bug"
        __title__ = "Bug"

    class _Vuln(Project):
        __key__ = "VM"
        __style__ = "team-managed"
        __issuetypes__ = [_Bug]
        _declared_module = "this_schema"

    desired = build_tmp_desired(_Vuln)
    assert "other_mod" not in desired.fields


def test_issuetype_without_description_defaults_to_empty():
    class _Bare(IssueType):
        __alias__ = "bare"
        __title__ = "Bare"

    class _Vuln(Project):
        __key__ = "VM"
        __style__ = "team-managed"
        __issuetypes__ = [_Bare]

    desired = build_tmp_desired(_Vuln)
    assert desired.worktypes["bare"].description == ""


# ── dialect.py identity helpers ─────────────────────────────────────
@pytest.mark.asyncio
@respx.mock
async def test_my_account_id_caches_and_rejects_missing_account():
    route = respx.get(f"{API_ROOT}/myself").mock(return_value=httpx.Response(200, json={"accountId": "acc-1"}))
    dialect = _dialect()
    assert await dialect.my_account_id() == "acc-1"
    assert await dialect.my_account_id() == "acc-1"
    assert route.call_count == 1

    respx.get(f"{API_ROOT}/myself").mock(return_value=httpx.Response(200, json={"displayName": "nope"}))
    with pytest.raises(ReflectionError, match="no accountId"):
        await _dialect().my_account_id()

    respx.get(f"{API_ROOT}/myself").mock(return_value=httpx.Response(200, json=[]))
    with pytest.raises(ReflectionError, match="no accountId"):
        await _dialect().my_account_id()


@pytest.mark.asyncio
@respx.mock
async def test_resolve_user_passthrough_cache_and_error_shapes():
    dialect = _dialect()
    assert await dialect.resolve_user("already-an-id") == "already-an-id"

    route = respx.get(f"{API_ROOT}/user/search").mock(
        return_value=httpx.Response(
            200,
            json=[
                {"accountId": "acc-other", "emailAddress": "other@example.com"},
                {"accountId": "acc-me", "emailAddress": "Me@example.com"},
            ],
        )
    )
    assert await dialect.resolve_user("me@example.com") == "acc-me"
    assert await dialect.resolve_user("me@example.com") == "acc-me"
    assert route.call_count == 1

    respx.get(f"{API_ROOT}/user/search").mock(return_value=httpx.Response(200, json=[{"accountId": "acc-only"}]))
    assert await dialect.resolve_user("nobody@example.com") == "acc-only"

    respx.get(f"{API_ROOT}/user/search").mock(return_value=httpx.Response(200, json=[]))
    with pytest.raises(ConfigurationError, match="No Jira user found"):
        await dialect.resolve_user("missing@example.com")

    respx.get(f"{API_ROOT}/user/search").mock(
        return_value=httpx.Response(
            200,
            json=[
                {"accountId": "a", "emailAddress": "a@example.com"},
                {"accountId": "b", "emailAddress": "b@example.com"},
            ],
        )
    )
    with pytest.raises(ConfigurationError, match="cannot disambiguate"):
        await dialect.resolve_user("c@example.com")

    respx.get(f"{API_ROOT}/user/search").mock(
        return_value=httpx.Response(200, json=[{"emailAddress": "no-id@example.com"}])
    )
    with pytest.raises(ConfigurationError, match="cannot disambiguate"):
        await dialect.resolve_user("no-id@example.com")


@pytest.mark.asyncio
@respx.mock
async def test_user_groups_caches_and_skips_nameless_items():
    route = respx.get(f"{API_ROOT}/user").mock(
        return_value=httpx.Response(
            200,
            json={
                "groups": {
                    "items": [
                        {"name": "jira-admins"},
                        {"name": ""},
                        "not-a-dict",
                        {"id": "x"},
                    ]
                }
            },
        )
    )
    dialect = _dialect()
    assert await dialect.user_groups("acc-1") == frozenset({"jira-admins"})
    assert await dialect.user_groups("acc-1") == frozenset({"jira-admins"})
    assert route.call_count == 1

    respx.get(f"{API_ROOT}/user").mock(return_value=httpx.Response(200, json=[]))
    assert await dialect.user_groups("acc-2") == frozenset()


def test_parse_field_option_accepts_string_color():
    parsed = _parse_field_option({"value": "S1", "optionId": "1", "color": "ORANGE_DARKER"})
    assert parsed.color == "ORANGE_DARKER"
    parsed_none = _parse_field_option({"value": "S1"})
    assert parsed_none.option_id is None


# ── dialect.py remaining error branches ─────────────────────────────
@pytest.mark.asyncio
@respx.mock
async def test_edit_field_raises_when_success_false():
    respx.post(GATEWAY_URL).mock(
        return_value=httpx.Response(
            200,
            json={"data": {"jira": {"editCustomField": {"success": False, "fieldAssociationWithIssueTypes": None}}}},
        )
    )
    with pytest.raises(TmpApiError, match="success != true"):
        await _dialect().edit_field(cloud_id=CLOUD_ID, project_id="10001", field_id="customfield_1", name="Severity")


@pytest.mark.asyncio
@respx.mock
async def test_enumerate_fields_raises_when_options_pageinfo_missing():
    node = {
        "node": {
            "field": {
                "fieldId": "customfield_1",
                "name": "Severity",
                "scope": "PROJECT",
                "typeKey": SelectField.jira_type_id,
            },
            "fieldOptions": {"edges": []},
        }
    }
    respx.post(GATEWAY_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {
                    "jira": {
                        "jiraProjectByKey": {
                            "projectWithVisibleIssueTypeIds": {
                                "fieldAssociationWithIssueTypes": {
                                    "edges": [node],
                                    "pageInfo": {"hasNextPage": False},
                                }
                            }
                        }
                    }
                }
            },
        )
    )
    with pytest.raises(TmpApiError, match="no pageInfo"):
        await _dialect().enumerate_fields(cloud_id=CLOUD_ID, project_key="VM")


@pytest.mark.asyncio
@respx.mock
async def test_read_layout_skips_non_field_nodes():
    respx.post(GIRA_URL).mock(return_value=httpx.Response(200, json=_layout_read_payload(include_non_field=True)))
    layout = await _dialect().read_layout(project_id="10001", issuetype_id=10007)
    assert [i.field_id for i in layout.items] == ["summary"]


@pytest.mark.asyncio
@respx.mock
async def test_read_layout_raises_when_configuration_pageinfo_missing():
    respx.post(GIRA_URL).mock(return_value=httpx.Response(200, json=_layout_read_payload(drop_config_page_info=True)))
    with pytest.raises(TmpApiError, match="no pageInfo"):
        await _dialect().read_layout(project_id="10001", issuetype_id=10007)


@pytest.mark.asyncio
@respx.mock
async def test_write_layout_raises_on_non_dict_body():
    layout = _layout(_item("summary", "Summary", custom=False, global_=True))
    respx.put(f"{ISSUE_LAYOUTS_URL}/{layout.layout_id}").mock(return_value=httpx.Response(200, json=["nope"]))
    with pytest.raises(TmpApiError, match="unexpected body"):
        await _dialect().write_layout(project_id="10001", issuetype_id=10007, layout=layout)


@pytest.mark.asyncio
@respx.mock
async def test_resolve_project_and_cloud_id_error_shapes():
    respx.get(TENANT_INFO_URL).mock(return_value=httpx.Response(200, json={"cloudId": ""}))
    with pytest.raises(TmpApiError, match="no cloudId"):
        await _dialect().resolve_project(project_key="VM")

    respx.get(TENANT_INFO_URL).mock(return_value=httpx.Response(200, json=[]))
    with pytest.raises(TmpApiError, match="no cloudId"):
        await _dialect().resolve_project(project_key="VM")

    respx.get(TENANT_INFO_URL).mock(return_value=httpx.Response(200, json={"cloudId": CLOUD_ID}))
    respx.post(GATEWAY_URL).mock(return_value=httpx.Response(200, json={"data": {"jira_projectByIdOrKey": None}}))
    with pytest.raises(TmpApiError, match="not found"):
        await _dialect().resolve_project(project_key="NOPE")


@pytest.mark.asyncio
@respx.mock
async def test_check_capabilities_reports_layout_read_failure():
    respx.get(f"{API_ROOT}/myself").mock(return_value=httpx.Response(200, json={"accountId": "acc-1"}))
    respx.get(TENANT_INFO_URL).mock(return_value=httpx.Response(200, json={"cloudId": CLOUD_ID}))
    respx.post(GATEWAY_URL).mock(
        side_effect=lambda request: httpx.Response(
            200,
            json=(
                {
                    "data": {
                        "jira_projectByIdOrKey": {
                            "projectId": 10001,
                            "key": "VM",
                            "uuid": "proj-uuid-1",
                            "name": "VM",
                            "projectType": "software",
                            "projectStyle": "TEAM_MANAGED_PROJECT",
                        }
                    }
                }
                if json.loads(request.content).get("operationName") == "StintTmpResolveProject"
                else {
                    "data": {
                        "jira": {
                            "jiraProjectByKey": {
                                "projectWithVisibleIssueTypeIds": {
                                    "fieldAssociationWithIssueTypes": {
                                        "edges": [],
                                        "pageInfo": {"hasNextPage": False},
                                    }
                                }
                            }
                        }
                    }
                }
            ),
        )
    )
    respx.get(ISSUETYPE_PROJECT_URL).mock(
        return_value=httpx.Response(200, json=[{"id": "10007", "name": "Task", "description": "", "subtask": False}])
    )
    respx.post(GIRA_URL).mock(
        return_value=httpx.Response(200, json={"data": {"issueLayoutConfiguration": {"__typename": "SomethingElse"}}})
    )
    report = await _dialect().check_capabilities(project_key="VM")
    layout_check = next(c for c in report.checks if c.name == "layout_read")
    assert layout_check.ok is False
    assert "TmpApiError" in layout_check.detail


@pytest.mark.asyncio
@respx.mock
async def test_server_info_falls_back_to_client_base_url():
    respx.get(TENANT_INFO_URL).mock(return_value=httpx.Response(200, json={"cloudId": CLOUD_ID}))
    respx.get(f"{API_ROOT}/serverInfo").mock(return_value=httpx.Response(200, json={}))
    respx.post(GATEWAY_URL).mock(
        side_effect=lambda request: httpx.Response(
            200,
            json=(
                {
                    "data": {
                        "jira_projectByIdOrKey": {
                            "projectId": 10001,
                            "key": "VM",
                            "uuid": "proj-uuid-1",
                            "name": "VM",
                            "projectStyle": "TEAM_MANAGED_PROJECT",
                        }
                    }
                }
                if json.loads(request.content).get("operationName") == "StintTmpResolveProject"
                else {
                    "data": {
                        "jira": {
                            "jiraProjectByKey": {
                                "projectWithVisibleIssueTypeIds": {
                                    "fieldAssociationWithIssueTypes": {
                                        "edges": [],
                                        "pageInfo": {"hasNextPage": False},
                                    }
                                }
                            }
                        }
                    }
                }
            ),
        )
    )
    respx.get(ISSUETYPE_PROJECT_URL).mock(return_value=httpx.Response(200, json=[]))
    snapshot = await _dialect().reflect(project_key="VM")
    assert snapshot.snapshot.server_info.base_url == BASE


# ── ops.py ──────────────────────────────────────────────────────────
@pytest.mark.asyncio
@respx.mock
async def test_tmp_delete_field_and_worktype_when_mapped():
    respx.post(GATEWAY_URL).mock(
        return_value=httpx.Response(200, json={"data": {"jira": {"deleteCustomField": {"success": True}}}})
    )
    issuetype_url = f"{SIMPLIFIED_URL}/project/10001/settings/issuetype"
    respx.get(f"{issuetype_url}/checkDelete/10007").mock(
        return_value=httpx.Response(200, json={"safeToDelete": True, "issueCount": 0})
    )
    respx.delete(f"{issuetype_url}/10007").mock(return_value=httpx.Response(204))

    persisted: list[int] = []
    ctx = _ctx(TmpState(fields={"severity": "customfield_1"}, worktypes={"bug": "10007"}, layout_ids={"bug": "l1"}))
    ctx.on_state_changed = lambda: persisted.append(1)
    await tmp_delete_field(ctx, "severity")
    await tmp_delete_worktype(ctx, "bug")
    await tmp_delete_worktype(ctx, "missing")
    assert ctx.state.fields == {}
    assert ctx.state.worktypes == {}
    assert ctx.state.layout_ids == {}
    assert persisted == [1, 1]


@pytest.mark.asyncio
@respx.mock
async def test_upsert_worktype_skips_unrelated_names_then_adopts():
    ctx = _ctx()
    desired = TmpDesiredWorkType(alias="bug", name="Bug")
    respx.get(ISSUETYPE_PROJECT_URL).mock(
        return_value=httpx.Response(
            200,
            json=[
                {"id": "10000", "name": "Task", "description": "", "subtask": False},
                {"id": "10007", "name": "Bug", "description": "", "subtask": False},
            ],
        )
    )
    await tmp_upsert_worktype(ctx, desired)
    assert ctx.state.worktypes["bug"] == "10007"


def test_find_template_in_snapshot_scans_past_unrelated_items():
    sibling = _layout(_item("customfield_9", "Other", position=50), _item("customfield_1", "Severity", position=80))
    snap = TmpSnapshot(
        snapshot=_empty_core(), layouts={"10000": _layout(_item("summary", "Summary")), "10008": sibling}
    )
    found = _find_template_in_snapshot("customfield_1", snap)
    assert found is not None
    assert found.field_id == "customfield_1"
    assert _find_template_in_snapshot("missing", snap) is None
    assert _find_template_in_snapshot("customfield_1", None) is None


@pytest.mark.asyncio
@respx.mock
async def test_set_layout_remote_hunt_skips_unrelated_items():
    respx.post(GIRA_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {
                    "issueLayoutConfiguration": {
                        "__typename": "JiraIssueLayoutConfigurationResult",
                        "issueLayoutResult": {
                            "id": "layout-sibling",
                            "usageInfo": {
                                "edges": [
                                    {
                                        "currentProject": True,
                                        "node": {
                                            "layoutOwners": [
                                                {
                                                    "__typename": "JiraIssueLayoutIssueTypeOwner",
                                                    "id": "10008",
                                                    "name": "Other",
                                                    "description": "",
                                                    "avatarId": "1",
                                                    "iconUrl": "x",
                                                }
                                            ]
                                        },
                                    }
                                ]
                            },
                            "containers": [
                                {
                                    "containerType": "PRIMARY",
                                    "items": {
                                        "nodes": [
                                            {
                                                "__typename": "JiraIssueItemFieldItem",
                                                "fieldItemId": "customfield_9",
                                                "containerPosition": 10,
                                            },
                                            {
                                                "__typename": "JiraIssueItemFieldItem",
                                                "fieldItemId": "customfield_1",
                                                "containerPosition": 20,
                                            },
                                        ],
                                        "pageInfo": {"hasNextPage": False},
                                    },
                                }
                            ],
                        },
                        "metadata": {
                            "configuration": {
                                "items": {
                                    "nodes": [
                                        {
                                            "__typename": "JiraIssueLayoutFieldItemConfiguration",
                                            "fieldItemId": "customfield_9",
                                            "key": "customfield_9",
                                            "name": "Other",
                                            "type": TextField.jira_type_id,
                                            "custom": True,
                                            "global": False,
                                            "required": False,
                                            "externalUuid": "other-uuid",
                                        },
                                        {
                                            "__typename": "JiraIssueLayoutFieldItemConfiguration",
                                            "fieldItemId": "customfield_1",
                                            "key": "customfield_1",
                                            "name": "Severity",
                                            "type": SelectField.jira_type_id,
                                            "custom": True,
                                            "global": False,
                                            "required": False,
                                            "externalUuid": "fresh-uuid",
                                        },
                                    ],
                                    "pageInfo": {"hasNextPage": False},
                                }
                            }
                        },
                    }
                }
            },
        )
    )
    put_route = respx.put(f"{ISSUE_LAYOUTS_URL}/layout-new").mock(
        return_value=httpx.Response(200, json=_put_response("layout-new"))
    )
    ctx = _ctx(TmpState(fields={"severity": "customfield_1"}, worktypes={"bug": "10007", "other": "10008"}))
    desired = TmpDesiredWorkType(alias="bug", name="Bug", description="A bug", field_aliases=("severity",))
    current = _layout(layout_id="layout-new")
    await tmp_set_layout(ctx, "bug", desired, current, snapshot=TmpSnapshot(snapshot=_empty_core()), desired_all=None)
    body = json.loads(put_route.calls.last.request.content)
    assert body["issueLayoutConfig"]["items"][0]["data"]["externalUuid"] == "fresh-uuid"


def _stub_rule_identity(mock: Any) -> None:
    mock.get(TENANT_INFO_URL).mock(return_value=httpx.Response(200, json={"cloudId": CLOUD_ID}))
    mock.get(f"{API_ROOT}/myself").mock(return_value=httpx.Response(200, json={"accountId": "acct-me"}))
    mock.get(f"{API_ROOT}/users/search").mock(
        return_value=httpx.Response(
            200, json=[{"accountType": "app", "displayName": "Automation for Jira", "accountId": "557058:app"}]
        )
    )
    mock.get(f"{AUTOMATION_ROOT}/rule/summary").mock(return_value=httpx.Response(200, json={"links": {}, "data": []}))


@pytest.mark.asyncio
async def test_automation_ops_require_file_state():
    ctx = _ctx()
    with pytest.raises(ConfigurationError, match="file_state"):
        await tmp_upsert_automation_rule(
            ctx, UpsertAutomationRule(alias="rule_a", action="create"), {"rule_a": _rule()}, {}
        )
    with pytest.raises(ConfigurationError, match="file_state"):
        await tmp_delete_automation_rule(ctx, "rule_a")


@pytest.mark.asyncio
@respx.mock
async def test_upsert_automation_rule_adopt_update_and_missing_live_create():
    mock = respx.mock
    _stub_rule_identity(mock)
    mock.get(f"{AUTOMATION_ROOT}/rule/summary").mock(
        return_value=httpx.Response(200, json={"links": {}, "data": [{"name": "Rule A", "uuid": "uuid-live"}]})
    )
    scope_route = mock.put(f"{AUTOMATION_ROOT}/rule/uuid-live/rule-scope").mock(
        return_value=httpx.Response(200, json={})
    )
    update_route = mock.put(f"{AUTOMATION_ROOT}/rule/uuid-live").mock(return_value=httpx.Response(200, json={}))
    posted = mock.post(f"{AUTOMATION_ROOT}/rule").mock(return_value=httpx.Response(201, json={"ruleUuid": "uuid-new"}))

    file_state = StateFile(env="dev", jira_url=BASE)
    file_state.projects["VM"] = ProjectMapping(id="10001", style="team-managed", key="VM")
    ctx = _ctx(file_state=file_state)
    wanted = {"rule_a": _rule()}

    await tmp_upsert_automation_rule(ctx, UpsertAutomationRule(alias="rule_a", action="adopt"), wanted, {})
    assert file_state.automation_rules["rule_a"].id == "uuid-live"
    assert scope_route.called

    await tmp_upsert_automation_rule(ctx, UpsertAutomationRule(alias="rule_a", action="update"), wanted, {})
    assert update_route.called

    # Adopt with no live match falls through to create.
    mock.get(f"{AUTOMATION_ROOT}/rule/summary").mock(return_value=httpx.Response(200, json={"links": {}, "data": []}))
    wanted_b = {"rule_b": _rule("rule_b", name="Rule B", scope=())}
    await tmp_upsert_automation_rule(ctx, UpsertAutomationRule(alias="rule_b", action="adopt"), wanted_b, {})
    assert posted.called
    assert file_state.automation_rules["rule_b"].id == "uuid-new"


@pytest.mark.asyncio
@respx.mock
async def test_adopt_without_scope_skips_scope_write():
    mock = respx.mock
    _stub_rule_identity(mock)
    mock.get(f"{AUTOMATION_ROOT}/rule/summary").mock(
        return_value=httpx.Response(200, json={"links": {}, "data": [{"name": "Global", "uuid": "uuid-g"}]})
    )
    scope_route = mock.put(f"{AUTOMATION_ROOT}/rule/uuid-g/rule-scope").mock(return_value=httpx.Response(200, json={}))
    file_state = StateFile(env="dev", jira_url=BASE)
    ctx = _ctx(file_state=file_state)
    wanted = {"rule_g": _rule("rule_g", name="Global", scope=())}
    await tmp_upsert_automation_rule(ctx, UpsertAutomationRule(alias="rule_g", action="adopt"), wanted, {})
    assert file_state.automation_rules["rule_g"].id == "uuid-g"
    assert not scope_route.called


@pytest.mark.asyncio
@respx.mock
async def test_delete_automation_rule_disables_then_deletes():
    mock = respx.mock
    _stub_rule_identity(mock)
    mock.get(f"{AUTOMATION_ROOT}/rule/summary", params={"limit": 1}).mock(
        return_value=httpx.Response(200, json={"links": {}, "data": []})
    )
    state_route = mock.put(f"{AUTOMATION_ROOT}/rule/uuid-live/state").mock(return_value=httpx.Response(200, json={}))
    delete_route = mock.delete(f"{AUTOMATION_ROOT}/rule/uuid-live").mock(return_value=httpx.Response(204))
    file_state = StateFile(env="dev", jira_url=BASE)
    file_state.automation_rules["rule_a"] = AutomationRuleMapping(id="uuid-live", name="Rule A")
    ctx = _ctx(file_state=file_state)
    await tmp_delete_automation_rule(ctx, "rule_a")
    assert state_route.called
    assert delete_route.called
    assert "rule_a" not in file_state.automation_rules


# ── reconcile.py planning ───────────────────────────────────────────
def test_field_drifted_detects_rename():
    current = CustomFieldSnapshot(id="customfield_1", name="Old", type_id=TextField.jira_type_id)
    assert _field_drifted(current, (), "New") is True
    assert _field_drifted(current, (), "Old") is False


def test_layout_drifted_detects_owner_rename():
    layout = _layout(name="Old")
    desired = TmpDesiredWorkType(alias="bug", name="Bug", description="A bug")
    assert _layout_drifted(layout, desired, set()) is True
    matching = _layout(name="Bug")
    assert _layout_drifted(matching, desired, set()) is False


def _desired_fields() -> TmpDesired:
    return TmpDesired(
        project_key="VM",
        fields={
            "severity": TmpDesiredField(
                alias="severity", name="Severity", type_key=SelectField.jira_type_id, options=("S1", "S2")
            ),
            "root_cause": TmpDesiredField(alias="root_cause", name="Root Cause", type_key=TextField.jira_type_id),
        },
        worktypes={
            "bug": TmpDesiredWorkType(
                alias="bug", name="Bug", description="A bug", field_aliases=("severity", "root_cause")
            )
        },
    )


def test_plan_tmp_rebind_then_update_when_replacement_drifted():
    desired = _desired_fields()
    snap = _empty_core()
    snap.custom_fields["customfield_9"] = CustomFieldSnapshot(
        id="customfield_9",
        name="Severity",
        type_id=SelectField.jira_type_id,
        options={"S1": "1"},
    )
    snap.custom_fields["customfield_2"] = CustomFieldSnapshot(
        id="customfield_2", name="Root Cause", type_id=TextField.jira_type_id
    )
    state = TmpState(fields={"severity": "customfield_1", "root_cause": "customfield_2"})
    changes = plan_tmp(desired, TmpSnapshot(snapshot=snap), state)
    assert AdoptField("severity", "customfield_9") in changes
    assert UpdateField("severity") in changes


def test_plan_tmp_allow_delete_keeps_still_declared_mappings():
    desired = _desired_fields()
    snap = _empty_core()
    snap.custom_fields["customfield_1"] = CustomFieldSnapshot(
        id="customfield_1",
        name="Severity",
        type_id=SelectField.jira_type_id,
        options={"S1": "1", "S2": "2"},
    )
    snap.custom_fields["customfield_2"] = CustomFieldSnapshot(
        id="customfield_2", name="Root Cause", type_id=TextField.jira_type_id
    )
    layout = _layout(
        _item("customfield_1", "Severity", type_key=SelectField.jira_type_id),
        _item("customfield_2", "Root Cause", position=200),
    )
    state = TmpState(
        fields={"severity": "customfield_1", "root_cause": "customfield_2", "gone": "customfield_9"},
        worktypes={"bug": "10007", "old": "10099"},
    )
    snap.issuetypes["10099"] = IssueTypeSnapshot(id="10099", name="Old", project_scoped=True)
    snapshot = TmpSnapshot(snapshot=snap, layouts={"10007": layout})
    changes = plan_tmp(desired, snapshot, state, allow_delete=True)
    assert DropFieldMapping("gone") in changes
    assert DeleteWorkType("old") in changes
    assert DeleteWorkType("bug") not in changes
    assert DeleteField("severity") not in changes


def test_plan_tmp_sets_layout_when_owner_or_fields_drift():
    desired = _desired_fields()
    snap = _empty_core()
    snap.custom_fields["customfield_1"] = CustomFieldSnapshot(
        id="customfield_1",
        name="Severity",
        type_id=SelectField.jira_type_id,
        options={"S1": "1", "S2": "2"},
    )
    snap.custom_fields["customfield_2"] = CustomFieldSnapshot(
        id="customfield_2", name="Root Cause", type_id=TextField.jira_type_id
    )
    drifted = _layout(
        _item("customfield_1", "Severity", type_key=SelectField.jira_type_id),
        name="Old Name",
    )
    state = TmpState(fields={"severity": "customfield_1", "root_cause": "customfield_2"}, worktypes={"bug": "10007"})
    changes = plan_tmp(desired, TmpSnapshot(snapshot=snap, layouts={"10007": drifted}), state)
    assert SetLayout("bug") in changes


def test_find_untracked_fields_reports_ambiguous_matches_as_leftovers():
    desired = _desired_fields()
    snap = _empty_core()
    snap.custom_fields["customfield_8"] = CustomFieldSnapshot(
        id="customfield_8", name="Severity", type_id=SelectField.jira_type_id
    )
    snap.custom_fields["customfield_9"] = CustomFieldSnapshot(
        id="customfield_9", name="Severity", type_id=SelectField.jira_type_id
    )
    untracked = find_untracked_fields(desired, TmpSnapshot(snapshot=snap), TmpState())
    assert {f.field_id for f in untracked} == {"customfield_8", "customfield_9"}


def test_plan_tmp_automation_missing_rule_incomparable_and_keep_declared():
    want = _rule(refs=(("owner", "user", "owner@example.com"),))
    state = StateFile(env="dev", jira_url=BASE)
    state.automation_rules["rule_a"] = AutomationRuleMapping(
        id="uuid-gone", name="Rule A", enabled=True, scope_projects=["VM"]
    )
    changes, warnings = plan_tmp_automation({"rule_a": want}, {}, state, {})
    assert changes == []
    assert any("out-of-band delete" in w for w in warnings)

    reflected = {"uuid-gone": AutomationRuleSnapshot(uuid="uuid-gone", name="Rule A", payload={"components": []})}
    changes, warnings = plan_tmp_automation({"rule_a": want}, reflected, state, {})
    assert [(c.alias, c.action) for c in changes if isinstance(c, UpsertAutomationRule)] == [("rule_a", "update")]
    assert any("payload not comparable" in w for w in warnings)

    changes, _ = plan_tmp_automation({"rule_a": want}, reflected, state, {}, allow_delete=True)
    assert not any(isinstance(c, DeleteAutomationRule) for c in changes)


def test_rule_payload_comparable_resolves_tmp_fields_system_and_leftover_placeholders():
    placeholder_field = "{{stint.field.severity}}"
    placeholder_system = "{{stint.system.summary}}"
    want = _rule(
        refs=(("severity", "field", "severity"), ("summary", "system", "summary")),
        payload={"field": placeholder_field, "sys": placeholder_system},
    )
    state = StateFile(env="dev", jira_url=BASE)
    state.automation_rules["rule_a"] = AutomationRuleMapping(id="uuid-1", name="Rule A")
    actual = AutomationRuleSnapshot(
        uuid="uuid-1",
        name="Rule A",
        payload={"field": "customfield_1", "sys": "summary"},
    )
    assert _tmp_rule_payload_comparable(want, actual, state, {"severity": "customfield_1"}) is True

    state.custom_fields["severity"] = CustomFieldMapping(id="customfield_1")
    assert _tmp_rule_payload_comparable(want, actual, state, {}) is True

    leftover = _rule(
        refs=(("severity", "field", "severity"),),
        payload={"field": placeholder_field, "ghost": "{{stint.user.ghost}}"},
    )
    leftover_actual = AutomationRuleSnapshot(
        uuid="uuid-1",
        name="Rule A",
        payload={"field": "customfield_1", "ghost": "{{stint.user.ghost}}"},
    )
    assert _tmp_rule_payload_comparable(leftover, leftover_actual, state, {}) is None

    unresolved = _rule(refs=(("owner", "user", "owner@example.com"),), payload={"user": "{{stint.user.owner}}"})
    assert (
        _tmp_rule_payload_comparable(unresolved, AutomationRuleSnapshot(uuid="uuid-1", name="Rule A"), state, {})
        is None
    )


def test_plan_tmp_automation_enabled_and_scope_drift():
    want = _rule(enabled=False, scope=("VM",))
    state = StateFile(env="dev", jira_url=BASE)
    state.automation_rules["rule_a"] = AutomationRuleMapping(
        id="uuid-1", name="Rule A", enabled=True, scope_projects=["OTHER"]
    )
    reflected = {"uuid-1": AutomationRuleSnapshot(uuid="uuid-1", name="Rule A", payload={"components": []})}
    changes, _ = plan_tmp_automation({"rule_a": want}, reflected, state, {})
    assert [(c.alias, c.action) for c in changes if isinstance(c, UpsertAutomationRule)] == [("rule_a", "update")]


# ── reconcile.py apply dispatch ─────────────────────────────────────
@pytest.mark.asyncio
@respx.mock
async def test_apply_tmp_plan_update_delete_and_layout_from_snapshot():
    desired = TmpDesired(
        project_key="VM",
        fields={"severity": TmpDesiredField(alias="severity", name="Severity v2", type_key=TextField.jira_type_id)},
        worktypes={
            "bug": TmpDesiredWorkType(alias="bug", name="Bug", description="A bug", field_aliases=("severity",))
        },
    )
    snap = _empty_core()
    snap.custom_fields["customfield_1"] = CustomFieldSnapshot(
        id="customfield_1", name="Severity", type_id=TextField.jira_type_id
    )
    layout = _layout(_item("customfield_1", "Severity"))
    snapshot = TmpSnapshot(snapshot=snap, layouts={"10007": layout})
    state = TmpState(
        fields={"severity": "customfield_1", "gone": "customfield_9"},
        worktypes={"bug": "10007", "old": "10099"},
        layout_ids={"old": "layout-old"},
    )
    file_state = StateFile(env="dev", jira_url=BASE)
    file_state.projects["VM"] = ProjectMapping(id="10001", style="team-managed", key="VM")
    file_state.automation_rules["stale_rule"] = AutomationRuleMapping(id="uuid-stale", name="Stale")

    # Edit then delete share the fields gateway.
    def _field_ops(request: httpx.Request) -> httpx.Response:
        query = json.loads(request.content)["query"]
        if "deleteCustomField" in query:
            return httpx.Response(200, json={"data": {"jira": {"deleteCustomField": {"success": True}}}})
        return httpx.Response(200, json=_field_edit_response("customfield_1", "Severity v2"))

    respx.post(GATEWAY_URL).mock(side_effect=_field_ops)
    issuetype_url = f"{SIMPLIFIED_URL}/project/10001/settings/issuetype"
    respx.get(f"{issuetype_url}/checkDelete/10099").mock(
        return_value=httpx.Response(200, json={"safeToDelete": True, "issueCount": 0})
    )
    respx.delete(f"{issuetype_url}/10099").mock(return_value=httpx.Response(204))
    put_route = respx.put(f"{ISSUE_LAYOUTS_URL}/layout-1").mock(return_value=httpx.Response(200, json=_put_response()))
    _stub_rule_identity(respx.mock)
    respx.mock.get(f"{AUTOMATION_ROOT}/rule/summary", params={"limit": 1}).mock(
        return_value=httpx.Response(200, json={"links": {}, "data": []})
    )
    respx.mock.put(f"{AUTOMATION_ROOT}/rule/uuid-stale/state").mock(return_value=httpx.Response(200, json={}))
    respx.mock.delete(f"{AUTOMATION_ROOT}/rule/uuid-stale").mock(return_value=httpx.Response(204))

    ctx = _ctx(state, file_state=file_state)
    changes: list[TmpChange] = [
        UpdateField("severity"),
        SetLayout("bug"),
        DeleteWorkType("old"),
        DeleteField("gone"),
        DropFieldMapping("already-gone"),
        DeleteAutomationRule("stale_rule"),
        UpsertAutomationRule(alias="missing", action="update"),
    ]
    desired.automation_rules["missing"] = _rule("missing", name="Missing")
    file_state.automation_rules["missing"] = AutomationRuleMapping(id="uuid-live", name="Missing")
    respx.mock.put(f"{AUTOMATION_ROOT}/rule/uuid-live").mock(return_value=httpx.Response(200, json={}))

    await apply_tmp_plan(ctx, changes, desired, snapshot)
    assert state.fields == {"severity": "customfield_1"}
    assert "old" not in state.worktypes
    assert "stale_rule" not in file_state.automation_rules
    body = json.loads(put_route.calls.last.request.content)
    assert body["issueLayoutConfig"]["items"][0]["data"]["name"] == "Severity v2"


@pytest.mark.asyncio
async def test_apply_tmp_plan_skips_unknown_change_then_continues():
    """The apply dispatcher is an if/elif chain; an unrecognized record is
    ignored so a later recognized change still runs."""
    desired = TmpDesired(project_key="VM")
    snapshot = TmpSnapshot(snapshot=_empty_core())
    state = TmpState(fields={"gone": "customfield_9"})
    ctx = _ctx(state)
    await apply_tmp_plan(ctx, [object(), DropFieldMapping("gone")], desired, snapshot)  # ty: ignore[invalid-argument-type]
    assert state.fields == {}


@pytest.mark.asyncio
@respx.mock
async def test_apply_update_field_without_snapshot_options():
    desired = TmpDesired(
        project_key="VM",
        fields={"severity": TmpDesiredField(alias="severity", name="Severity", type_key=TextField.jira_type_id)},
    )
    snapshot = TmpSnapshot(snapshot=_empty_core())
    state = TmpState(fields={"severity": "customfield_1"})
    respx.post(GATEWAY_URL).mock(
        return_value=httpx.Response(200, json=_field_edit_response("customfield_1", "Severity"))
    )
    ctx = _ctx(state)
    await apply_tmp_plan(ctx, [UpdateField("severity")], desired, snapshot)
    assert state.fields["severity"] == "customfield_1"


# ── precheck.py ─────────────────────────────────────────────────────
@pytest.mark.asyncio
@respx.mock
async def test_precheck_declared_actor_unresolvable_degrades():
    respx.get(f"{API_ROOT}/user/search").mock(return_value=httpx.Response(200, json=[]))
    dialect = _dialect()
    guards = [
        DesiredAutomationRule(
            alias="g1",
            name="G1",
            description="",
            payload={},
            is_guard=True,
            actor="missing@example.com",
        )
    ]
    findings = await precheck_guard_actors(dialect, "10001", guards)
    assert findings[0].severity == "unresolvable"


# ── stamp.py ────────────────────────────────────────────────────────
def test_stamp_tmp_preserves_agreeing_mappings_and_skips_project_mirror():
    desired = TmpDesired(
        project_key="VM",
        fields={"severity": TmpDesiredField(alias="severity", name="Severity", type_key=SelectField.jira_type_id)},
        worktypes={"bug": TmpDesiredWorkType(alias="bug", name="Bug")},
    )
    core = Snapshot(
        server_info=ServerInfoSnapshot(deployment_type="Cloud", version="x", base_url=BASE),
        custom_fields={
            "customfield_1": CustomFieldSnapshot(id="customfield_1", name="Severity", type_id=SelectField.jira_type_id)
        },
        issuetypes={"10007": IssueTypeSnapshot(id="10007", name="Bug", project_scoped=True)},
        projects={},
    )
    snapshot = TmpSnapshot(
        snapshot=core,
        layouts={"10007": _layout(_item("customfield_1", "Severity"), name="Bug")},
    )
    state = StateFile(env="dev", jira_url=BASE)
    state.tmp_projects["VM"] = TmpProjectState(fields={"severity": "customfield_1"}, worktypes={"bug": "10007"})
    state.projects["VM"] = ProjectMapping(id="already", style="team-managed", key="VM")
    report = stamp_tmp(state, "VM", desired, snapshot)
    assert report.matched == []
    assert report.skipped == []
    assert state.tmp_projects["VM"].fields == {"severity": "customfield_1"}
    assert state.tmp_projects["VM"].layout_ids == {}
    assert state.projects["VM"].id == "already"

    # Snapshot without a project record: still writes tmp_projects, no CMP mirror.
    state2 = StateFile(env="dev", jira_url=BASE)
    report2 = stamp_tmp(state2, "VM", desired, snapshot)
    assert ("custom_field", "severity", "customfield_1") in report2.matched
    assert ("worktype", "bug", "10007") in report2.matched
    assert "VM" not in state2.projects
    assert state2.tmp_projects["VM"].layout_ids["bug"] == "layout-1"


def test_stamp_tmp_matches_worktype_without_layout():
    desired = TmpDesired(
        project_key="VM",
        worktypes={"bug": TmpDesiredWorkType(alias="bug", name="Bug")},
    )
    core = Snapshot(
        server_info=ServerInfoSnapshot(deployment_type="Cloud", version="x", base_url=BASE),
        issuetypes={"10007": IssueTypeSnapshot(id="10007", name="Bug", project_scoped=True)},
        projects={"VM": ProjectSnapshot(id="p-1", key="VM", name="VM", style="next-gen")},
    )
    state = StateFile(env="dev", jira_url=BASE)
    report = stamp_tmp(state, "VM", desired, TmpSnapshot(snapshot=core))
    assert ("worktype", "bug", "10007") in report.matched
    assert state.tmp_projects["VM"].layout_ids == {}
    assert ("project", "VM", "p-1") in report.matched
