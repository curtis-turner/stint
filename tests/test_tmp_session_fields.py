"""Team-managed Session field resolution (#101).

Schema apply stays on the team-managed dialect. Session keeps the
company-managed engine and the public issue API. Custom-field ids come
from ``state.tmp_projects[key].fields``.
"""

import sys
from typing import Annotated, Literal

import httpx
import pytest
import respx

from stint import (
    AsyncSession,
    CustomField,
    IssueType,
    PATAuth,
    Project,
    SelectField,
    StateFile,
    create_engine,
    select,
)
from stint.exceptions import ConfigurationError
from stint.query.hydrate import field_keys_for_model, hydrate
from stint.query.payload import build_insert_payload, build_update_payload
from stint.registry import registry
from stint.state.file import CustomFieldMapping, ProjectMapping, SimpleMapping, TmpProjectState

BASE = "https://jira.example.com"
CLOUD_ROOT = f"{BASE}/rest/api/3"


@pytest.fixture(autouse=True)
def _isolate_registry():
    registry.reset()
    sys.modules.pop("examples.team_managed.vuln_management", None)
    sys.modules.pop("examples.company_managed.platform_schema", None)
    yield
    registry.reset()
    sys.modules.pop("examples.team_managed.vuln_management", None)
    sys.modules.pop("examples.company_managed.platform_schema", None)


def _cloud_engine():
    return create_engine(f"jira_cloud+{BASE}", auth=PATAuth("tok"))


def _vm_state(*, severity_id: str = "customfield_20001") -> StateFile:
    state = StateFile(env="dev", jira_url=BASE)
    state.projects["VM"] = ProjectMapping(id="p-vm", key="VM", style="team-managed")
    state.tmp_projects["VM"] = TmpProjectState(
        fields={"vuln_severity": severity_id, "vuln_root_cause": "customfield_20002"},
        worktypes={"vulnerability": "10007"},
    )
    # A company-managed id for the same alias must not win on a TMP write.
    state.custom_fields["vuln_severity"] = CustomFieldMapping(id="customfield_10042")
    state.custom_fields["vuln_root_cause"] = CustomFieldMapping(id="customfield_10043")
    return state


def test_tmp_insert_uses_project_field_id():
    import examples.team_managed.vuln_management as vm

    state = _vm_state()
    issue = vm.Vulnerability(severity="S1", root_cause="input")
    body = build_insert_payload(issue, state, project_key="VM")
    assert body["fields"]["customfield_20001"] == {"value": "S1"}
    assert body["fields"]["customfield_20002"] == "input"
    assert "customfield_10042" not in body["fields"]
    assert body["fields"]["issuetype"] == {"id": "10007"}
    assert body["fields"]["project"] == {"key": "VM"}


def test_tmp_missing_field_names_apply_or_stamp():
    import examples.team_managed.vuln_management as vm

    state = _vm_state()
    del state.tmp_projects["VM"].fields["vuln_severity"]
    issue = vm.Vulnerability(severity="S1")
    with pytest.raises(ConfigurationError) as exc:
        build_insert_payload(issue, state, project_key="VM")
    message = str(exc.value)
    assert "vuln_severity" in message
    assert "VM" in message
    assert "stint apply" in message
    assert "stint stamp" in message
    assert "stint upgrade" not in message


def test_tmp_update_uses_issue_key_project():
    import examples.team_managed.vuln_management as vm

    state = _vm_state()
    issue = vm.Vulnerability(key="VM-3", severity="S2", root_cause="input")
    body = build_update_payload(issue, state, dirty={"severity"})
    assert body["fields"] == {"customfield_20001": {"value": "S2"}}


def test_tmp_jql_compiles_project_field_id():
    import examples.team_managed.vuln_management as vm

    jql = select(vm.Vulnerability).where(vm.Vulnerability.c.severity == "S1").compile(_vm_state())
    assert jql == 'cf[20001] = "S1"'


def test_tmp_hydrate_reads_project_field_id():
    import examples.team_managed.vuln_management as vm

    issue = {
        "key": "VM-9",
        "fields": {
            "summary": "xss",
            "customfield_20001": {"value": "S3"},
            "customfield_20002": "parser",
            "customfield_10042": {"value": "S1"},
        },
    }
    hydrated = hydrate(vm.Vulnerability, issue, _vm_state())
    assert hydrated.severity == "S3"
    assert hydrated.root_cause == "parser"


def test_tmp_field_keys_request_project_ids():
    import examples.team_managed.vuln_management as vm

    keys = field_keys_for_model(vm.Vulnerability, _vm_state())
    assert "customfield_20001" in keys
    assert "customfield_20002" in keys
    assert "customfield_10042" not in keys


def test_company_managed_payload_still_uses_custom_fields():
    import examples.company_managed.platform_schema as platform

    state = StateFile(env="dev", jira_url=BASE)
    state.custom_fields["bug_severity"] = CustomFieldMapping(id="customfield_10044")
    state.issuetypes["bug"] = SimpleMapping(id="10010")
    state.projects["SEC"] = ProjectMapping(id="proj-1", key="SEC")
    bug = platform.Bug(summary="boom", reporter="alice", severity="S1")
    body = build_insert_payload(bug, state, project_key="SEC")
    assert body["fields"]["customfield_10044"] == {"value": "S1"}


def _two_project_models():
    severity_cf = CustomField(alias="shared_severity", name="Severity", type=SelectField, options=["S1", "S2"])

    class Ticket(IssueType):
        __alias__ = "ticket"
        summary: str
        severity: Annotated[Literal["S1", "S2"], severity_cf] = "S1"

    class Alpha(Project):
        __key__ = "AA"
        __style__ = "team-managed"
        __issuetypes__ = [Ticket]

    class Beta(Project):
        __key__ = "BB"
        __style__ = "team-managed"
        __issuetypes__ = [Ticket]

    return Ticket


def _two_project_state() -> StateFile:
    state = StateFile(env="dev", jira_url=BASE)
    state.projects["AA"] = ProjectMapping(id="p-aa", key="AA", style="team-managed")
    state.projects["BB"] = ProjectMapping(id="p-bb", key="BB", style="team-managed")
    state.tmp_projects["AA"] = TmpProjectState(
        fields={"shared_severity": "customfield_30001"},
        worktypes={"ticket": "10001"},
    )
    state.tmp_projects["BB"] = TmpProjectState(
        fields={"shared_severity": "customfield_30002"},
        worktypes={"ticket": "10002"},
    )
    return state


def test_shared_alias_insert_uses_explicit_project():
    ticket_cls = _two_project_models()
    state = _two_project_state()
    body = build_insert_payload(ticket_cls(summary="x", severity="S1"), state, project_key="BB")
    assert body["fields"]["customfield_30002"] == {"value": "S1"}
    assert "customfield_30001" not in body["fields"]
    assert body["fields"]["issuetype"] == {"id": "10002"}


def test_shared_alias_unscoped_query_raises():
    ticket_cls = _two_project_models()
    with pytest.raises(ConfigurationError, match="different field ids"):
        select(ticket_cls).where(ticket_cls.c.severity == "S1").compile(_two_project_state())


def test_shared_alias_search_requests_both_ids():
    ticket_cls = _two_project_models()
    keys = field_keys_for_model(ticket_cls, _two_project_state())
    assert "customfield_30001" in keys
    assert "customfield_30002" in keys


def test_shared_alias_hydrate_uses_issue_project():
    ticket_cls = _two_project_models()
    hydrated = hydrate(
        ticket_cls,
        {
            "key": "BB-4",
            "fields": {"summary": "x", "customfield_30002": {"value": "S2"}, "customfield_30001": {"value": "S1"}},
        },
        _two_project_state(),
    )
    assert hydrated.severity == "S2"


@pytest.mark.asyncio
@respx.mock
async def test_session_insert_and_changelog_use_tmp_ids():
    import examples.team_managed.vuln_management as vm

    captured: list[dict] = []

    def _record(request: httpx.Request) -> httpx.Response:
        import json

        captured.append(json.loads(request.content))
        return httpx.Response(201, json={"id": "issue-1", "key": "VM-7"})

    respx.post(f"{CLOUD_ROOT}/issue").mock(side_effect=_record)
    respx.get(f"{CLOUD_ROOT}/issue/VM-7/changelog").mock(
        return_value=httpx.Response(
            200,
            json={
                "values": [
                    {
                        "created": "2026-12-20T00:00:00.000+0000",
                        "author": {"displayName": "Ada"},
                        "items": [
                            {
                                "field": "Severity",
                                "fieldtype": "custom",
                                "fieldId": "customfield_20001",
                                "toString": "S1",
                            }
                        ],
                    }
                ],
                "startAt": 0,
                "total": 1,
                "isLast": True,
            },
        )
    )

    engine = _cloud_engine()
    issue = vm.Vulnerability(severity="S1")
    async with AsyncSession(engine, _vm_state()) as session:
        try:
            session.add(issue)
            await session.commit()
            changes = [change async for change in session.changelog("VM-7")]
        finally:
            await engine.close()

    assert captured[0]["fields"]["customfield_20001"] == {"value": "S1"}
    assert issue.key == "VM-7"
    assert changes[0].field == "vuln_severity"
