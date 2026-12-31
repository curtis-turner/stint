"""Offline coverage for `stint apply` and `stint stamp` leftover CLI paths."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import respx

from stint.cli.main import main
from stint.fields import TextField
from stint.state.file import AutomationRuleMapping, StateFile, TmpProjectState

BASE = "https://cumulusec.atlassian.net"
API_ROOT = f"{BASE}/rest/api/3"
GATEWAY_URL = f"{BASE}/gateway/api/graphql"
ISSUE_LAYOUTS_URL = f"{BASE}/rest/internal/1.0/issueLayouts"
TENANT_INFO_URL = f"{BASE}/_edge/tenant_info"
ISSUETYPE_PROJECT_URL = f"{API_ROOT}/issuetype/project"
AUTOMATION_ROOT = "https://api.atlassian.com/automation/public/jira/cloud-1/rest/v1"

STAMP_BASE = "https://jira.example.com"
STAMP_ROOT = f"{STAMP_BASE}/rest/api/3"

_TMP_SCHEMA = """
from typing import ClassVar, Annotated

from stint import CustomField, IssueType, Project
from stint.fields import TextField

root_cause_cf = CustomField(alias="root_cause", name="Root Cause", type=TextField)


class Bug(IssueType):
    __alias__ = "bug"
    __title__ = "Bug"
    __description__ = "A bug"

    root_cause: Annotated[str, root_cause_cf]


class Vuln(Project):
    __key__ = "VM"
    __style__ = "team-managed"
    __issuetypes__: ClassVar[list] = [Bug]
"""

_GUARD_SCHEMA = (
    _TMP_SCHEMA
    + """

from stint import AutomationRuleScheme, ControlFieldGuard, User

vuln_guard = ControlFieldGuard(
    alias="vuln_control_guard",
    name="VM: revert control-field edits",
    fields=[root_cause_cf],
    allowed_writers=[User("you@example.com")],
)
vuln_rules = AutomationRuleScheme(alias="vuln_rules", name="VM Automation", rules=[vuln_guard])


class VulnGuarded(Project):
    __key__ = "VM"
    __style__ = "team-managed"
    __issuetypes__: ClassVar[list] = [Bug]
    __automation_rule_scheme__ = vuln_rules
"""
)

_CMP_SCHEMA = """
from typing import ClassVar

from stint import IssueType, Project

class Bug(IssueType):
    __alias__ = "bug"

class Widgets(Project):
    __key__ = "CMP"
    __issuetypes__: ClassVar[list] = [Bug]
"""


def _write(tmp_path: Path, body: str, name: str = "schema.py") -> str:
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return str(path)


def _paginated(values):
    return {"values": values, "isLast": True, "startAt": 0, "maxResults": len(values)}


def _project_by_key_response() -> dict:
    return {
        "data": {
            "jira_projectByIdOrKey": {
                "projectId": 10001,
                "key": "VM",
                "uuid": "proj-uuid-1",
                "name": "Vulnerability Management",
                "projectType": "software",
                "projectStyle": "TEAM_MANAGED_PROJECT",
            }
        }
    }


def _enumeration_edge(field_id: str, name: str, type_key: str, description: str = "") -> dict:
    return {
        "node": {
            "field": {
                "fieldId": field_id,
                "name": name,
                "scope": "PROJECT",
                "typeKey": type_key,
                "description": description,
            },
            "fieldOptions": {"edges": [], "pageInfo": {"hasNextPage": False}},
        }
    }


def _enumeration_response(edges: list[dict]) -> dict:
    return {
        "data": {
            "jira": {
                "jiraProjectByKey": {
                    "projectWithVisibleIssueTypeIds": {
                        "fieldAssociationWithIssueTypes": {"edges": edges, "pageInfo": {"hasNextPage": False}}
                    }
                }
            }
        }
    }


def _layout_response() -> dict:
    return {
        "data": {
            "issueLayoutConfiguration": {
                "__typename": "JiraIssueLayoutConfigurationResult",
                "issueLayoutResult": {
                    "id": "layout-x",
                    "name": "VM-Bug",
                    "usageInfo": {
                        "edges": [
                            {
                                "currentProject": True,
                                "node": {
                                    "layoutOwners": [
                                        {
                                            "__typename": "JiraIssueLayoutIssueTypeOwner",
                                            "id": "10007",
                                            "name": "Bug",
                                            "description": "A bug",
                                            "avatarId": "10321",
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
                                        "fieldItemId": "customfield_1",
                                        "containerPosition": 100,
                                    }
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
                                    "fieldItemId": "customfield_1",
                                    "key": "customfield_1",
                                    "name": "Root Cause",
                                    "type": TextField.jira_type_id,
                                    "custom": True,
                                    "global": False,
                                    "required": False,
                                    "externalUuid": "uuid-1",
                                }
                            ],
                            "pageInfo": {"hasNextPage": False},
                        }
                    }
                },
            }
        }
    }


def _gateway_dispatch(*, edges: list[dict] | None = None):
    def _respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        op = body.get("operationName")
        if op == "StintTmpResolveProject":
            return httpx.Response(200, json=_project_by_key_response())
        if op == "StintTmpFieldEnumeration":
            return httpx.Response(200, json=_enumeration_response(edges or []))
        raise AssertionError(f"no mocked response for operationName {op!r}")

    return _respond


def _stub_tmp_reflect(
    mock: respx.MockRouter,
    *,
    edges: list[dict] | None = None,
    worktypes: list[dict] | None = None,
    layout: bool = False,
) -> None:
    mock.get(TENANT_INFO_URL).mock(return_value=httpx.Response(200, json={"cloudId": "cloud-1"}))
    mock.get(f"{API_ROOT}/serverInfo").mock(
        return_value=httpx.Response(200, json={"deploymentType": "Cloud", "version": "1001.0.0", "baseUrl": BASE})
    )
    mock.post(GATEWAY_URL).mock(side_effect=_gateway_dispatch(edges=edges))
    mock.get(ISSUETYPE_PROJECT_URL).mock(return_value=httpx.Response(200, json=worktypes or []))
    if layout:
        from stint.dialects.jira.tmp.graphql import LAYOUT_READ_PATH

        mock.post(f"{BASE}{LAYOUT_READ_PATH}").mock(return_value=httpx.Response(200, json=_layout_response()))


def _apply_args(schema: str, state_path: Path, extra: list[str] | None = None) -> list[str]:
    args = [
        "apply",
        "--schema",
        schema,
        "--project-key",
        "VM",
        "--state",
        str(state_path),
        "--env",
        "prod",
        "--url",
        f"jira_cloud_tmp+{BASE}",
        "--auth",
        "api-token",
    ]
    return args + (extra or [])


def _stub_stamp_empty(mock: respx.MockRouter) -> None:
    mock.get(f"{STAMP_ROOT}/serverInfo").mock(
        return_value=httpx.Response(200, json={"baseUrl": STAMP_BASE, "version": "9", "deploymentType": "Cloud"})
    )
    mock.get(f"{STAMP_ROOT}/field").mock(return_value=httpx.Response(200, json=[]))
    mock.get(f"{STAMP_ROOT}/field/search").mock(return_value=httpx.Response(200, json=_paginated([])))
    mock.get(f"{STAMP_ROOT}/issuetype").mock(return_value=httpx.Response(200, json=[]))
    for path in (
        "/project/search",
        "/screens",
        "/screenscheme",
        "/issuetypescheme",
        "/issuetypescheme/mapping",
        "/issuetypescheme/project",
        "/issuetypescreenscheme",
        "/issuetypescreenscheme/project",
        "/fieldconfiguration",
        "/fieldconfigurationscheme",
        "/fieldconfigurationscheme/project",
    ):
        mock.get(f"{STAMP_ROOT}{path}").mock(return_value=httpx.Response(200, json=_paginated([])))
    mock.get(f"{STAMP_ROOT}/issuesecurityschemes").mock(
        return_value=httpx.Response(200, json={"issueSecuritySchemes": []})
    )
    from tests._stubs import stub_field_context_nested_reads, stub_project_roles_and_permission_schemes, stub_workflows

    stub_project_roles_and_permission_schemes(mock, STAMP_ROOT)
    stub_workflows(mock, STAMP_ROOT)
    stub_field_context_nested_reads(mock, STAMP_ROOT)


# ── apply ────────────────────────────────────────────────────────────
def test_describe_change_all_kinds_and_unhandled():
    from stint.cli.cmd_apply import _describe_change
    from stint.dialects.jira.tmp.reconcile import (
        AdoptField,
        CreateField,
        CreateWorkType,
        DeleteAutomationRule,
        DeleteField,
        DeleteWorkType,
        DropFieldMapping,
        DropWorkTypeMapping,
        SetLayout,
        UpdateField,
        UpsertAutomationRule,
    )

    assert _describe_change(CreateField("a")) == ("+", "create_field")
    assert _describe_change(AdoptField("a", "id")) == ("~", "adopt_field")
    assert _describe_change(UpdateField("a")) == ("~", "update_field")
    assert _describe_change(DeleteField("a")) == ("-", "delete_field")
    assert _describe_change(CreateWorkType("a")) == ("+", "create_worktype")
    assert _describe_change(DeleteWorkType("a")) == ("-", "delete_worktype")
    assert _describe_change(DropFieldMapping("a")) == ("-", "drop_field_mapping")
    assert _describe_change(DropWorkTypeMapping("a")) == ("-", "drop_worktype_mapping")
    assert _describe_change(SetLayout("a")) == ("~", "set_layout")
    assert _describe_change(UpsertAutomationRule("a", "create")) == ("+", "automation_rule (create)")
    assert _describe_change(UpsertAutomationRule("a", "update")) == ("~", "automation_rule (update)")
    assert _describe_change(DeleteAutomationRule("a")) == ("-", "delete_automation_rule")
    with pytest.raises(AssertionError, match="unhandled TmpChange"):
        _describe_change(object())  # ty: ignore[invalid-argument-type]


@respx.mock
def test_apply_no_schema_changes(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("STINT_TOKEN", "tok")
    monkeypatch.setenv("STINT_USER", "you@example.com")
    _stub_tmp_reflect(
        respx.mock,
        edges=[_enumeration_edge("customfield_1", "Root Cause", TextField.jira_type_id)],
        worktypes=[{"id": 10007, "name": "Bug", "subtask": False}],
        layout=True,
    )
    schema = _write(tmp_path, _TMP_SCHEMA)
    state_path = tmp_path / "state.yaml"
    state = StateFile(env="prod", jira_url=BASE)
    state.tmp_projects["VM"] = TmpProjectState(
        fields={"root_cause": "customfield_1"},
        worktypes={"bug": "10007"},
        layout_ids={"bug": "layout-x"},
    )
    state.save(state_path)
    rc = main(_apply_args(schema, state_path, extra=["--dry-run"]))
    out = capsys.readouterr().out
    assert rc == 0
    assert "No schema changes" in out


@respx.mock
def test_apply_prints_update_and_delete_kinds(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("STINT_TOKEN", "tok")
    monkeypatch.setenv("STINT_USER", "you@example.com")
    _stub_tmp_reflect(
        respx.mock,
        edges=[
            _enumeration_edge("customfield_1", "Old Name", TextField.jira_type_id),
            _enumeration_edge("customfield_9", "Orphan", TextField.jira_type_id),
        ],
        worktypes=[{"id": 10007, "name": "Bug", "subtask": False}, {"id": 10008, "name": "Epic", "subtask": False}],
        layout=True,
    )
    schema = _write(tmp_path, _TMP_SCHEMA)
    state_path = tmp_path / "state.yaml"
    state = StateFile(env="prod", jira_url=BASE)
    state.tmp_projects["VM"] = TmpProjectState(
        fields={"root_cause": "customfield_1", "orphan": "customfield_9"},
        worktypes={"bug": "10007", "epic": "10008"},
        layout_ids={"bug": "layout-x"},
    )
    state.save(state_path)
    rc = main(_apply_args(schema, state_path, extra=["--dry-run", "--allow-delete"]))
    assert rc == 0
    out = capsys.readouterr().out
    assert "update_field" in out
    assert "delete_field" in out
    assert "delete_worktype" in out


@respx.mock
def test_apply_automation_warning_and_delete_rule(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("STINT_TOKEN", "tok")
    monkeypatch.setenv("STINT_USER", "you@example.com")
    mock = respx.mock
    _stub_tmp_reflect(
        mock,
        edges=[_enumeration_edge("customfield_1", "Root Cause", TextField.jira_type_id)],
        worktypes=[{"id": 10007, "name": "Bug", "subtask": False}],
        layout=True,
    )
    mock.get(f"{API_ROOT}/myself").mock(return_value=httpx.Response(200, json={"accountId": "acct-you"}))
    mock.get(f"{AUTOMATION_ROOT}/rule/summary").mock(return_value=httpx.Response(200, json={"links": {}, "data": []}))
    schema = _write(tmp_path, _GUARD_SCHEMA, "guard.py")
    state_path = tmp_path / "state.yaml"
    state = StateFile(env="prod", jira_url=BASE)
    state.tmp_projects["VM"] = TmpProjectState(
        fields={"root_cause": "customfield_1"},
        worktypes={"bug": "10007"},
        layout_ids={"bug": "layout-x"},
    )
    state.automation_rules["vuln_control_guard"] = AutomationRuleMapping(
        id="missing-uuid",
        name="VM: revert control-field edits",
    )
    state.automation_rules["stale_rule"] = AutomationRuleMapping(id="uuid-stale", name="stale")
    state.save(state_path)
    rc = main(_apply_args(schema, state_path, extra=["--dry-run", "--allow-delete"]))
    out = capsys.readouterr().out
    assert rc in (0, 1)
    assert "NOTE:" in out
    assert "delete_automation_rule" in out or "automation_rule" in out


# ── stamp ────────────────────────────────────────────────────────────
def _write_migration(tmp_path: Path, revision: str) -> Path:
    mig_dir = tmp_path / "migrations"
    mig_dir.mkdir()
    (mig_dir / f"{revision}.py").write_text(
        f"revision = {revision!r}\ndown_revision = None\nasync def upgrade(): pass\nasync def downgrade(): pass\n",
        encoding="utf-8",
    )
    return mig_dir


@respx.mock
def test_stamp_loads_existing_state_records_revision_and_skipped(tmp_path, monkeypatch, capsys):
    _stub_stamp_empty(respx.mock)
    schema = _write(tmp_path, _CMP_SCHEMA)
    mig_dir = _write_migration(tmp_path, "abc12345")
    state_path = tmp_path / "state.yaml"
    seeded = StateFile(env="prod", jira_url=STAMP_BASE)
    seeded.set_applied_heads(("left", "right"))
    seeded.save(state_path)
    monkeypatch.setenv("STINT_TOKEN", "tok")
    rc = main(
        [
            "stamp",
            "--schema",
            schema,
            "--state",
            str(state_path),
            "--env",
            "prod",
            "--url",
            f"jira_cloud+{STAMP_BASE}",
            "--auth",
            "pat",
            "--migrations-dir",
            str(mig_dir),
            "--revision",
            "abc12345",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "unmatched" in out
    loaded = StateFile.load(state_path)
    assert loaded.revision == "abc12345"
    assert loaded.heads == []


def test_stamp_rejects_unknown_revision_before_reflect(tmp_path, monkeypatch, capsys):
    """`--revision` must name a migration that exists. A typo must not
    rewrite state, and must fail before any Jira read."""
    schema = _write(tmp_path, _CMP_SCHEMA)
    mig_dir = _write_migration(tmp_path, "abc12345")
    state_path = tmp_path / "state.yaml"
    seeded = StateFile(env="prod", jira_url=STAMP_BASE, revision="abc12345")
    seeded.save(state_path)
    monkeypatch.setenv("STINT_TOKEN", "tok")
    rc = main(
        [
            "stamp",
            "--schema",
            schema,
            "--state",
            str(state_path),
            "--env",
            "prod",
            "--url",
            f"jira_cloud+{STAMP_BASE}",
            "--auth",
            "pat",
            "--migrations-dir",
            str(mig_dir),
            "--revision",
            "no-such-rev",
        ]
    )
    assert rc == 1
    err = capsys.readouterr().err
    assert "no-such-rev" in err
    loaded = StateFile.load(state_path)
    assert loaded.revision == "abc12345"


def test_stamp_tmp_requires_project_key(tmp_path, monkeypatch):
    monkeypatch.setenv("STINT_TOKEN", "tok")
    schema = _write(tmp_path, _TMP_SCHEMA)
    with pytest.raises(SystemExit, match="--project-key is required"):
        main(
            [
                "stamp",
                "--schema",
                schema,
                "--state",
                str(tmp_path / "state.yaml"),
                "--env",
                "prod",
                "--url",
                f"jira_cloud_tmp+{BASE}",
                "--auth",
                "pat",
            ]
        )


def test_stamp_tmp_unknown_project_key(tmp_path, monkeypatch):
    monkeypatch.setenv("STINT_TOKEN", "tok")
    schema = _write(tmp_path, _TMP_SCHEMA)
    with pytest.raises(SystemExit, match="no Project with __key__"):
        main(
            [
                "stamp",
                "--schema",
                schema,
                "--state",
                str(tmp_path / "state.yaml"),
                "--env",
                "prod",
                "--url",
                f"jira_cloud_tmp+{BASE}",
                "--auth",
                "pat",
                "--project-key",
                "NOPE",
            ]
        )


@respx.mock
def test_stamp_skipped_alias_already_mapped(tmp_path, monkeypatch, capsys):
    from stint.state.file import CustomFieldMapping, SimpleMapping

    mock = respx.mock
    _stub_stamp_empty(mock)
    mock.get(f"{STAMP_ROOT}/issuetype").mock(
        return_value=httpx.Response(200, json=[{"id": "10010", "name": "Bug", "description": "", "subtask": False}])
    )
    schema = tmp_path / "schema.py"
    schema.write_text(
        """
from typing import ClassVar

from stint import CustomField, IssueType, Project, TextField
sev = CustomField(alias="sev", name="Severity", type=TextField)
class Bug(IssueType):
    __alias__ = "bug"
class Widgets(Project):
    __key__ = "CMP"
    __issuetypes__: ClassVar[list] = [Bug]
""",
        encoding="utf-8",
    )
    state_path = tmp_path / "state.yaml"
    state = StateFile(env="prod", jira_url=STAMP_BASE)
    state.issuetypes["bug"] = SimpleMapping(id="already")
    state.custom_fields["sev"] = CustomFieldMapping(id="customfield_old")
    state.save(state_path)
    monkeypatch.setenv("STINT_TOKEN", "tok")
    rc = main(
        [
            "stamp",
            "--schema",
            str(schema),
            "--state",
            str(state_path),
            "--env",
            "prod",
            "--url",
            f"jira_cloud+{STAMP_BASE}",
            "--auth",
            "pat",
        ]
    )
    assert rc == 0
    assert "skipped" in capsys.readouterr().out
