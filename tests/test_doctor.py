"""`stint doctor`: the least-privilege preflight.

Mocks the read endpoints the doctor probes and asserts the verdict
matrix: full admin token, least-privilege data-plane token, the
Browse-users-and-groups gap (empty user-search results), the
automation refusal, and the no-project and identity-failure paths.
"""

from __future__ import annotations

from typing import Any, cast

import httpx
import pytest
import respx

from stint.client.auth import APITokenAuth
from stint.client.http import JiraHTTPClient
from stint.dialects.jira.cloud import JiraCloudDialect
from stint.doctor import GLOBAL_ADMIN, GLOBAL_USER_PICKER, OPERATIONS, PROJECT_BROWSE, run_doctor
from stint.exceptions import AuthenticationError

BASE = "https://acme.atlassian.net"
CLOUD_ROOT = f"{BASE}/rest/api/3"
AUTOMATION_SUMMARY = "https://api.atlassian.com/automation/public/jira/cloud-id-1/rest/v1/rule/summary"

# The doctor's exact mypermissions queries — mirror its key derivation so
# the mocks cannot drift from the implementation.
_GLOBAL_KEYS = sorted({k for op in OPERATIONS for k in op.global_keys})
_PROJECT_KEYS = sorted({k for op in OPERATIONS for k in op.project_keys})

_VERDICT_BY_FRAGMENT = {
    "query issues": "query issues",
    "insert issues": "insert issues",
    "update issues": "update issues",
    "delete issues": "delete issues",
    "transition issues": "transition",
    "add comments": "add comments",
    "attach files": "attach files",
    "link issues": "link issues",
    "resolve users and groups": "resolve users",
    "verify guard actors": "verify guard actors",
    "reflect tenant structure": "reflect tenant",
    "check (full)": "check (full)",
    "apply configuration": "apply configuration",
    "automation rules": "automation rules",
}


def _verdicts(report: Any) -> dict[str, Any]:
    """operation fragment -> verdict, for readable assertions."""
    out: dict[str, Any] = {}
    for verdict in report.verdicts:
        for fragment, name in _VERDICT_BY_FRAGMENT.items():
            if fragment in verdict.op.operation:
                out[name] = verdict
                break
    return out


def _mypermissions_body(global_key_states: dict[str, bool], project_key_states: dict[str, bool]) -> dict:
    """The documented /mypermissions shape: a `permissions` map keyed by
    permission key, each entry carrying `havePermission`."""
    merged = {**global_key_states, **project_key_states}
    return {
        "permissions": {
            key: {"key": key, "havePermission": have, "name": key, "type": "GLOBAL"} for key, have in merged.items()
        }
    }


def _dialect() -> JiraCloudDialect:
    client = JiraHTTPClient(BASE, auth=APITokenAuth(email="u@acme.com", token="t"))
    return JiraCloudDialect(client)


def _stub_identity(*, field_schemes: int = 404) -> None:
    respx.get(f"{CLOUD_ROOT}/config/fieldschemes").mock(
        return_value=httpx.Response(field_schemes, json={"values": [], "isLast": True, "startAt": 0})
    )
    respx.get(f"{CLOUD_ROOT}/serverInfo").mock(
        return_value=httpx.Response(
            200,
            json={"baseUrl": BASE, "version": "1001.0.0", "deploymentType": "Cloud"},
        )
    )
    respx.get(f"{CLOUD_ROOT}/myself").mock(return_value=httpx.Response(200, json={"accountId": "acct-1"}))
    respx.get(f"{BASE}/_edge/tenant_info").mock(return_value=httpx.Response(200, json={"cloudId": "cloud-id-1"}))
    respx.get(f"{CLOUD_ROOT}/project/VULN").mock(return_value=httpx.Response(200, json={"id": "10001", "key": "VULN"}))


def _stub_permissions(global_states: dict[str, bool], project_states: dict[str, bool] | None) -> None:
    if project_states is not None:
        # Emulate Jira: entries for every requested key, granted or not
        # (missing entries would read as denied in the doctor's parser).
        states = {key: True for key in _PROJECT_KEYS} | project_states
        # Project route first: the global route's params would also
        # subset-match a projectKey request if params patterns are
        # lenient about extra keys.
        respx.get(
            f"{CLOUD_ROOT}/mypermissions", params={"permissions": ",".join(_PROJECT_KEYS), "projectKey": "VULN"}
        ).mock(return_value=httpx.Response(200, json=_mypermissions_body(global_states, states)))
    respx.get(f"{CLOUD_ROOT}/mypermissions", params={"permissions": ",".join(_GLOBAL_KEYS)}).mock(
        return_value=httpx.Response(200, json=_mypermissions_body(global_states, {}))
    )


def _stub_automation(ok: bool) -> None:
    respx.get(AUTOMATION_SUMMARY, params={"limit": 1}).mock(
        return_value=httpx.Response(200 if ok else 403, json={"message": "" if ok else "not allowed"})
    )


@pytest.mark.asyncio
@respx.mock
async def test_full_admin_token_gets_ok_on_every_operation():
    _stub_identity()
    _stub_permissions({GLOBAL_ADMIN: True, GLOBAL_USER_PICKER: True}, {PROJECT_BROWSE: True, "CREATE_ISSUES": True})
    _stub_automation(ok=True)

    report = await run_doctor(_dialect(), project_keys=["VULN"])
    verdicts = _verdicts(report)
    assert report.identity_lines[0].startswith("server:")
    assert "classic field configurations" in report.identity_lines[-1]
    assert all(verdict.status == "ok" for verdict in verdicts.values()), {
        name: verdict.ask for name, verdict in verdicts.items() if verdict.status != "ok"
    }
    assert not report.denied()


@pytest.mark.asyncio
@respx.mock
async def test_doctor_reports_field_schemes_when_the_probe_answers():
    _stub_identity(field_schemes=200)
    _stub_permissions({GLOBAL_ADMIN: True, GLOBAL_USER_PICKER: True}, {PROJECT_BROWSE: True})
    _stub_automation(ok=True)
    report = await run_doctor(_dialect(), project_keys=["VULN"])
    assert "Field Schemes" in report.identity_lines[-1]


@pytest.mark.asyncio
@respx.mock
async def test_data_plane_token_denied_on_admin_tier():
    """A least-privilege service account: project permissions fine,
    Administer Jira (and automation) not granted. The data-plane rows stay
    ok; reflect/config-writes/automation are denied."""
    _stub_identity()
    _stub_permissions(
        {GLOBAL_ADMIN: False, GLOBAL_USER_PICKER: True},
        {
            PROJECT_BROWSE: True,
            "CREATE_ISSUES": True,
            "EDIT_ISSUES": True,
            "DELETE_ISSUES": False,
            "TRANSITION_ISSUES": True,
            "ADD_COMMENTS": True,
            "CREATE_ATTACHMENTS": True,
            "LINK_ISSUES": True,
            "ADMINISTER_PROJECTS": False,
        },
    )
    _stub_automation(ok=False)

    report = await run_doctor(_dialect(), project_keys=["VULN"])
    verdicts = _verdicts(report)
    assert verdicts["insert issues"].status == "ok"
    assert verdicts["update issues"].status == "ok"
    assert verdicts["reflect tenant"].status == "denied"
    assert "Administer Jira" in verdicts["reflect tenant"].ask
    assert verdicts["apply configuration"].status == "denied"
    assert verdicts["automation rules"].status == "denied"
    # The full check needs both halves: denied because of the admin tier.
    assert verdicts["check (full)"].status == "denied"
    assert "Administer Jira" in verdicts["check (full)"].ask
    # Delete is a data-plane denial, asked per project.
    assert verdicts["delete issues"].status == "denied"
    assert "Delete issues on project VULN" in verdicts["delete issues"].ask


@pytest.mark.asyncio
@respx.mock
async def test_browse_users_gap_denies_user_resolution():
    """The silent failure: user endpoints answer 200 with an EMPTY list
    without USER_PICKER. The doctor names the permission, not the symptom."""
    _stub_identity()
    _stub_permissions({GLOBAL_ADMIN: False, GLOBAL_USER_PICKER: False}, {PROJECT_BROWSE: True, "CREATE_ISSUES": True})
    _stub_automation(ok=False)

    report = await run_doctor(_dialect(), project_keys=["VULN"])
    verdicts = _verdicts(report)
    assert verdicts["resolve users"].status == "denied"
    assert "Browse users and groups" in verdicts["resolve users"].ask


@pytest.mark.asyncio
@respx.mock
async def test_no_project_declared_leaves_project_rows_unknown():
    """Without --schema/--project-key, project-permission rows cannot be
    verified: they read 'unknown', not 'ok'."""
    _stub_identity()
    _stub_permissions({GLOBAL_ADMIN: True, GLOBAL_USER_PICKER: True}, None)
    _stub_automation(ok=True)

    report = await run_doctor(_dialect())
    verdicts = _verdicts(report)
    assert verdicts["reflect tenant"].status == "ok"  # global only: verifiable
    assert verdicts["insert issues"].status == "unknown"
    assert verdicts["query issues"].status == "unknown"


@pytest.mark.asyncio
@respx.mock
async def test_identity_failure_poisons_every_verdict():
    """No identity -> no verdict can be trusted: all rows read unknown."""

    class _FailingIdentityDialect:
        async def server_info(self) -> Any:
            from stint.state.snapshot import ServerInfoSnapshot

            return ServerInfoSnapshot(deployment_type="Cloud", version="1", base_url=BASE)

        async def my_account_id(self) -> str:
            raise AuthenticationError("401 from /myself")

    report = await run_doctor(cast("JiraCloudDialect", _FailingIdentityDialect()))
    assert all(verdict.status == "unknown" for verdict in report.verdicts)
    assert "identity check failed" in report.identity_lines[-1]
