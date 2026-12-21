"""`stint apply` CLI: schema/project validation, plan printing, the
interactive confirm/--auto-approve/--dry-run gates, and state-file
persistence. TmpDialect's individual operations and apply_tmp_plan's
dispatch are already covered by test_m9_tmp_dialect.py / test_m9_tmp_reconcile.py;
this file is about the CLI wiring layer on top of them.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import respx

from stint.cli.main import main
from stint.fields import TextField
from stint.registry import registry
from stint.state.file import StateFile

BASE = "https://cumulusec.atlassian.net"
API_ROOT = f"{BASE}/rest/api/3"
GATEWAY_URL = f"{BASE}/gateway/api/graphql"
GIRA_URL = f"{BASE}/rest/gira/1/"
SIMPLIFIED_URL = f"{BASE}/rest/internal/simplified/1.0"
ISSUE_LAYOUTS_URL = f"{BASE}/rest/internal/1.0/issueLayouts"
TENANT_INFO_URL = f"{BASE}/_edge/tenant_info"
ISSUETYPE_PROJECT_URL = f"{API_ROOT}/issuetype/project"

_TMP_SCHEMA = """
from typing import Annotated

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
    __issuetypes__ = [Bug]


class Widgets(Project):
    __key__ = "CMP"
    __issuetypes__ = [Bug]
"""

# Same project (VM) with a guard bound, for the precheck tests.
_GUARD_SCHEMA_PART = """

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
    __issuetypes__ = [Bug]
    __automation_rule_scheme__ = vuln_rules
"""

_GUARD_SCHEMA = _TMP_SCHEMA + _GUARD_SCHEMA_PART


@pytest.fixture(autouse=True)
def _isolate_registry():
    registry.reset()
    yield
    registry.reset()


def _write_schema(tmp_path: Path) -> str:
    p = tmp_path / "schema.py"
    p.write_text(_TMP_SCHEMA, encoding="utf-8")
    return str(p)


def _write_guard_schema(tmp_path: Path) -> str:
    p = tmp_path / "schema_guarded.py"
    p.write_text(_GUARD_SCHEMA, encoding="utf-8")
    return str(p)


AUTOMATION_ROOT = "https://api.atlassian.com/automation/public/jira/cloud-1/rest/v1"


def _perm_check_response(granted: list[str]) -> dict:
    keys = ["BROWSE_PROJECTS", "EDIT_ISSUES", "ADMINISTER_PROJECTS"]
    return {
        "projectPermissions": [{"permission": key, "projects": ["10001"] if key in granted else []} for key in keys]
    }


def _stub_guard_reads(mock: respx.MockRouter, *, granted: list[str]) -> None:
    """The reads the guard plan + precheck need on top of _stub_reflect_only."""
    mock.get(f"{API_ROOT}/myself").mock(return_value=httpx.Response(200, json={"accountId": "acct-you"}))
    mock.get(f"{API_ROOT}/users/search").mock(
        return_value=httpx.Response(
            200, json=[{"accountType": "app", "displayName": "Automation for Jira", "accountId": "557058:app"}]
        )
    )
    mock.get(f"{API_ROOT}/user/search").mock(
        return_value=httpx.Response(200, json=[{"accountId": "acct-you", "emailAddress": "you@example.com"}])
    )
    mock.get(f"{AUTOMATION_ROOT}/rule/summary").mock(return_value=httpx.Response(200, json={"links": {}, "data": []}))
    mock.post(f"{API_ROOT}/permissions/check").mock(
        return_value=httpx.Response(200, json=_perm_check_response(granted))
    )


def _project_by_key_response(project_id: int, uuid: str, key: str, name: str, style: str) -> dict:
    return {
        "data": {
            "jira_projectByIdOrKey": {
                "projectId": project_id,
                "key": key,
                "uuid": uuid,
                "name": name,
                "projectType": "software",
                "projectStyle": style,
            }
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


def _field_create_response(field_id: str, name: str) -> dict:
    return {
        "data": {
            "jira": {
                "createCustomFieldInProjectAndAddToAllIssueTypes": {
                    "success": True,
                    "fieldAssociationWithIssueTypes": {
                        "field": {"fieldId": field_id, "name": name, "description": "", "scope": "PROJECT"},
                        "fieldOptions": {"edges": [], "pageInfo": {"hasNextPage": False}},
                    },
                }
            }
        }
    }


def _enumeration_edge(field_id: str, name: str, type_key: str) -> dict:
    return {
        "node": {
            "field": {"fieldId": field_id, "name": name, "scope": "PROJECT", "typeKey": type_key},
            "fieldOptions": {"edges": [], "pageInfo": {"hasNextPage": False}},
        }
    }


def _gateway_dispatch(untracked_edges: list[dict] | None = None):
    def _respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        op = body.get("operationName")
        if op == "StintTmpResolveProject":
            return httpx.Response(
                200,
                json=_project_by_key_response(
                    10001, "proj-uuid-1", "VM", "Vulnerability Management", "TEAM_MANAGED_PROJECT"
                ),
            )
        if op == "StintTmpFieldEnumeration":
            return httpx.Response(200, json=_enumeration_response(untracked_edges or []))
        if op == "StintTmpFieldCreate":
            return httpx.Response(200, json=_field_create_response("customfield_1", "Root Cause"))
        raise AssertionError(f"no mocked response for operationName {op!r}")

    return _respond


def _stub_reflect_only(mock: respx.MockRouter, *, untracked_edges: list[dict] | None = None) -> None:
    """Endpoints reflect() needs. Deliberately does NOT mock field-create,
    worktype-create, or layout read/write -- if apply proceeds to write
    anyway (e.g. a --dry-run or cancel bug), respx raises instead of
    silently succeeding."""
    mock.get(TENANT_INFO_URL).mock(return_value=httpx.Response(200, json={"cloudId": "cloud-1"}))
    mock.get(f"{API_ROOT}/serverInfo").mock(
        return_value=httpx.Response(200, json={"deploymentType": "Cloud", "version": "1001.0.0", "baseUrl": BASE})
    )
    mock.post(GATEWAY_URL).mock(side_effect=_gateway_dispatch(untracked_edges))
    mock.get(ISSUETYPE_PROJECT_URL).mock(return_value=httpx.Response(200, json=[]))


def _stub_full_apply(mock: respx.MockRouter) -> None:
    _stub_reflect_only(mock)
    mock.post(f"{SIMPLIFIED_URL}/project/10001/settings/issuetype").mock(
        return_value=httpx.Response(201, json={"id": "10007", "name": "Bug", "avatarId": 10321, "hierarchyLevel": 0})
    )
    mock.post(GIRA_URL).mock(
        return_value=httpx.Response(
            200,
            json={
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
                            "containers": [],
                        },
                        "metadata": {
                            "configuration": {
                                "items": {
                                    "nodes": [],
                                    "pageInfo": {"hasNextPage": False},
                                }
                            },
                        },
                    }
                }
            },
        )
    )
    mock.put(f"{ISSUE_LAYOUTS_URL}/layout-x").mock(
        return_value=httpx.Response(
            200,
            json={
                "owners": [
                    {
                        "type": "ISSUE_TYPE",
                        "data": {"id": 10007, "name": "Bug", "description": "A bug", "avatarId": 10321, "iconUrl": "x"},
                    }
                ],
                "issueLayoutConfig": {"items": []},
            },
        )
    )


def _base_args(schema: str, state_path: Path, *, extra: list[str] | None = None) -> list[str]:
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


def test_cli_apply_refuses_state_env_mismatch(tmp_path, monkeypatch, capsys):
    """M7: `stint apply` against a state file recorded for another env must
    refuse — TMP ops adopt/rename by id against the recorded tenant, so
    wrong-tenant ids corrupt the target project's configuration."""
    monkeypatch.setenv("STINT_TOKEN", "test-token")
    monkeypatch.setenv("STINT_USER", "you@example.com")
    schema = _write_schema(tmp_path)
    state_path = tmp_path / "state.yaml"
    StateFile(env="dev", jira_url=BASE).save(state_path)

    rc = main(_base_args(schema, state_path, extra=["--dry-run"]))
    assert rc == 1
    assert "records env 'dev'" in capsys.readouterr().err
    assert not state_path.with_suffix(".yaml.lock").exists()


@respx.mock
def test_cli_apply_dry_run_shows_plan_and_writes_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("STINT_TOKEN", "test-token")
    monkeypatch.setenv("STINT_USER", "you@example.com")
    _stub_reflect_only(respx.mock)
    schema = _write_schema(tmp_path)
    state_path = tmp_path / "state.yaml"

    rc = main(_base_args(schema, state_path, extra=["--dry-run"]))
    assert rc == 0
    out = capsys.readouterr().out
    assert "Plan: 2 to add, 1 to change, 0 to destroy." in out
    assert not state_path.exists()
    # The state lock is released even on the dry-run early return.
    assert not state_path.with_suffix(".yaml.lock").exists()


@respx.mock
def test_cli_apply_loads_state_only_after_lock_acquired(tmp_path, monkeypatch, capsys):
    """H3 ('lock then load'): StateFile.load must run while this process
    already holds ``<state>.lock``; a stale pre-lock read would clobber a
    concurrent writer's mappings on the next whole-file save."""
    from stint.state.file import StateFile

    monkeypatch.setenv("STINT_TOKEN", "test-token")
    monkeypatch.setenv("STINT_USER", "you@example.com")
    _stub_reflect_only(respx.mock)
    schema = _write_schema(tmp_path)
    state_path = tmp_path / "state.yaml"
    StateFile(env="prod", jira_url=BASE).save(state_path)
    lock_path = state_path.with_suffix(".yaml.lock")

    real_load = StateFile.load.__func__

    def _spy(cls, route_path):
        body = lock_path.read_text(encoding="utf-8")  # FileNotFoundError = loaded too early
        import os

        assert f"pid={os.getpid()}" in body, "state loaded before the lock was acquired"
        return real_load(cls, route_path)

    monkeypatch.setattr(StateFile, "load", classmethod(_spy))
    rc = main(_base_args(schema, state_path, extra=["--dry-run"]))
    assert rc == 0
    assert not lock_path.exists()  # released on exit


@respx.mock
def test_cli_apply_reports_untracked_fields_that_allow_delete_cannot_reach(tmp_path, monkeypatch, capsys):
    """An untracked project field is in neither state nor schema, so
    --allow-delete cannot target it. apply must at least name it and give
    the adopt-then-delete recovery path instead of leaving it invisible."""
    monkeypatch.setenv("STINT_TOKEN", "test-token")
    monkeypatch.setenv("STINT_USER", "you@example.com")
    _stub_reflect_only(
        respx.mock,
        untracked_edges=[_enumeration_edge("customfield_999", "Leftover Field", TextField.jira_type_id)],
    )
    schema = _write_schema(tmp_path)
    state_path = tmp_path / "state.yaml"

    rc = main(_base_args(schema, state_path, extra=["--dry-run"]))
    assert rc == 0
    out = capsys.readouterr().out
    assert "Untracked project-scoped fields" in out
    assert "customfield_999" in out
    assert "Leftover Field" in out
    assert "--allow-delete cannot see these" in out


@respx.mock
def test_cli_apply_adopts_matching_untracked_field_instead_of_creating(tmp_path, monkeypatch, capsys):
    """The schema declares Root Cause, and reflect already sees a project
    field with that name/type. The plan adopts it rather than creating a
    duplicate, and the adoption is not reported as an untracked leftover."""
    monkeypatch.setenv("STINT_TOKEN", "test-token")
    monkeypatch.setenv("STINT_USER", "you@example.com")
    _stub_reflect_only(
        respx.mock,
        untracked_edges=[_enumeration_edge("customfield_1", "Root Cause", TextField.jira_type_id)],
    )
    schema = _write_schema(tmp_path)
    state_path = tmp_path / "state.yaml"

    rc = main(_base_args(schema, state_path, extra=["--dry-run"]))
    assert rc == 0
    out = capsys.readouterr().out
    assert "adopt_field" in out
    assert "create_field" not in out
    assert "Untracked project-scoped fields" not in out


@respx.mock
def test_cli_apply_cancelled_when_not_confirmed(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("STINT_TOKEN", "test-token")
    monkeypatch.setenv("STINT_USER", "you@example.com")
    monkeypatch.setattr("builtins.input", lambda _: "no")
    _stub_reflect_only(respx.mock)
    schema = _write_schema(tmp_path)
    state_path = tmp_path / "state.yaml"

    rc = main(_base_args(schema, state_path))
    assert rc == 1
    assert "Apply cancelled." in capsys.readouterr().out
    assert not state_path.exists()


@respx.mock
def test_cli_apply_auto_approve_end_to_end(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("STINT_TOKEN", "test-token")
    monkeypatch.setenv("STINT_USER", "you@example.com")
    _stub_full_apply(respx.mock)
    schema = _write_schema(tmp_path)
    state_path = tmp_path / "state.yaml"

    rc = main(_base_args(schema, state_path, extra=["--auto-approve"]))
    assert rc == 0
    out = capsys.readouterr().out
    assert "Plan: 2 to add, 1 to change, 0 to destroy." in out
    assert "Apply complete! Resources: 2 added, 1 changed, 0 destroyed." in out

    reloaded = StateFile.load(state_path)
    tmp_state = reloaded.tmp_projects["VM"]
    assert tmp_state.fields["root_cause"] == "customfield_1"
    assert tmp_state.worktypes["bug"] == "10007"
    assert tmp_state.layout_ids["bug"] == "layout-x"
    assert reloaded.projects["VM"].style == "team-managed"
    assert reloaded.projects["VM"].id == "10001"


def test_cli_apply_rejects_non_team_managed_project(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("STINT_TOKEN", "test-token")
    monkeypatch.setenv("STINT_USER", "you@example.com")
    schema = _write_schema(tmp_path)
    state_path = tmp_path / "state.yaml"

    args = _base_args(schema, state_path)
    args[args.index("VM")] = "CMP"
    rc = main(args)
    assert rc == 1
    assert "team-managed" in capsys.readouterr().err


def test_cli_apply_rejects_unknown_project_key(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("STINT_TOKEN", "test-token")
    monkeypatch.setenv("STINT_USER", "you@example.com")
    schema = _write_schema(tmp_path)
    state_path = tmp_path / "state.yaml"

    args = _base_args(schema, state_path)
    args[args.index("VM")] = "MISSING"
    rc = main(args)
    assert rc == 1
    assert "no Project with __key__" in capsys.readouterr().err


def test_cli_apply_rejects_jira_cloud_dialect(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("STINT_TOKEN", "test-token")
    schema = _write_schema(tmp_path)
    state_path = tmp_path / "state.yaml"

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
        f"jira_cloud+{BASE}",
        "--auth",
        "pat",
    ]
    rc = main(args)
    assert rc == 1
    assert "jira_cloud_tmp" in capsys.readouterr().err


@respx.mock
def test_cli_apply_precheck_prints_findings_on_dry_run(tmp_path, monkeypatch, capsys):
    """The guard-actor precheck runs in the plan and the dry run: findings
    print with the plan, and a healthy actor notes as ok."""
    monkeypatch.setenv("STINT_TOKEN", "test-token")
    monkeypatch.setenv("STINT_USER", "you@example.com")
    mock = respx.mock
    _stub_reflect_only(mock)
    _stub_guard_reads(mock, granted=["BROWSE_PROJECTS", "EDIT_ISSUES", "ADMINISTER_PROJECTS"])
    schema = _write_guard_schema(tmp_path)
    state_path = tmp_path / "state.yaml"

    rc = main(_base_args(schema, state_path, extra=["--dry-run"]))
    assert rc == 0
    out = capsys.readouterr().out
    assert "guard actor precheck" in out
    assert "holds BROWSE_PROJECTS, EDIT_ISSUES and ADMINISTER_PROJECTS" in out


@respx.mock
def test_cli_apply_precheck_refuses_when_actor_cannot_reach(tmp_path, monkeypatch, capsys):
    """A guard actor without Browse/Edit cannot restore anything (the
    guard would be a silent no-op the rule API reports as healthy):
    the apply refuses — in the dry run too, since the real apply would."""
    monkeypatch.setenv("STINT_TOKEN", "test-token")
    monkeypatch.setenv("STINT_USER", "you@example.com")
    mock = respx.mock
    _stub_reflect_only(mock)
    _stub_guard_reads(mock, granted=["ADMINISTER_PROJECTS"])
    schema = _write_guard_schema(tmp_path)
    state_path = tmp_path / "state.yaml"

    rc = main(_base_args(schema, state_path, extra=["--dry-run"]))
    assert rc == 1
    out = capsys.readouterr().out
    assert "lacks ['BROWSE_PROJECTS', 'EDIT_ISSUES']" in out
    assert "Apply refused: guard actor cannot reach the issues" in out
    assert not state_path.exists()


@respx.mock
def test_cli_apply_precheck_allow_lockout_forces_past_refusal(tmp_path, monkeypatch, capsys):
    """--allow-lockout is the escape hatch for the precheck too (the plan
    principle: it forces everything): the apply proceeds and the rule
    lands."""
    monkeypatch.setenv("STINT_TOKEN", "test-token")
    monkeypatch.setenv("STINT_USER", "you@example.com")
    mock = respx.mock
    _stub_full_apply(mock)
    _stub_guard_reads(mock, granted=["ADMINISTER_PROJECTS"])
    posted = mock.post(f"{AUTOMATION_ROOT}/rule").mock(return_value=httpx.Response(201, json={"ruleUuid": "uuid-new"}))
    schema = _write_guard_schema(tmp_path)
    state_path = tmp_path / "state.yaml"

    rc = main(_base_args(schema, state_path, extra=["--auto-approve", "--allow-lockout"]))
    assert rc == 0
    out = capsys.readouterr().out
    assert "guard actor precheck" in out
    assert "lacks ['BROWSE_PROJECTS', 'EDIT_ISSUES']" in out
    assert posted.called
    saved = StateFile.load(state_path)
    assert saved.automation_rules["vuln_control_guard"].id == "uuid-new"
