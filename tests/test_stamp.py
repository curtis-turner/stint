"""Stamp (brownfield): match schema declarations to existing Jira objects."""

import json
import sys
from typing import ClassVar

import httpx
import pytest
import respx

from stint import StateFile
from stint.autogen.stamp import stamp
from stint.cli.main import main
from stint.dialects.jira.tmp.models import TmpSnapshot
from stint.fields import SelectField, TextField
from stint.state.snapshot import (
    AutomationRuleSnapshot,
    CustomFieldSnapshot,
    IssueTypeSnapshot,
    PermissionGrantSnapshot,
    PermissionSchemeSnapshot,
    ProjectSnapshot,
    ScreenSnapshot,
    ScreenTabSnapshot,
    SecurityLevelSnapshot,
    SecuritySchemeSnapshot,
    ServerInfoSnapshot,
    Snapshot,
    WorkflowSchemeSnapshot,
    WorkflowSnapshot,
    WorkflowStatusSnapshot,
)


@pytest.fixture(autouse=True)
def _unload_example_modules():
    sys.modules.pop("examples.company_managed.platform_schema", None)
    yield
    sys.modules.pop("examples.company_managed.platform_schema", None)


def _empty_snapshot() -> Snapshot:
    return Snapshot(
        server_info=ServerInfoSnapshot(
            deployment_type="Cloud",
            version="9",
            base_url="x",
        )
    )


# ── Match by name ────────────────────────────────────────────────────
def test_stamp_matches_custom_field_by_name():
    from stint.fields import CustomField

    CustomField(alias="bug_severity", name="Severity", type=TextField)
    state = StateFile(env="dev", jira_url="x")
    snap = _empty_snapshot()
    snap.custom_fields["customfield_10042"] = CustomFieldSnapshot(
        id="customfield_10042",
        name="Severity",
        type_id=TextField.jira_type_id,
    )
    report = stamp(state, snap)
    assert ("custom_field", "bug_severity", "customfield_10042") in report.matched
    assert state.custom_fields["bug_severity"].id == "customfield_10042"


def test_stamp_ambiguous_display_name_is_skipped_with_both_ids():
    """L20: Jira does not enforce global display-name uniqueness; the
    name-keyed dict was last-wins, binding stamp to an arbitrary duplicate
    with no skipped entry. Ambiguous names are now reported and not stamped."""
    from stint.fields import CustomField

    CustomField(alias="bug_severity", name="Severity", type=TextField)
    state = StateFile(env="dev", jira_url="x")
    snap = _empty_snapshot()
    snap.custom_fields["customfield_10042"] = CustomFieldSnapshot(
        id="customfield_10042",
        name="Severity",
        type_id=TextField.jira_type_id,
    )
    snap.custom_fields["customfield_10421"] = CustomFieldSnapshot(
        id="customfield_10421",
        name="Severity",  # second Jira object with the same display name
        type_id=TextField.jira_type_id,
    )
    report = stamp(state, snap)
    assert report.unmatched == []
    assert state.custom_fields == {}  # nothing was stamped
    conflict_entries = [s for s in report.skipped if s[1] == "bug_severity"]
    assert len(conflict_entries) == 1
    reason = conflict_entries[0][2]
    assert "customfield_10042" in reason
    assert "customfield_10421" in reason


def test_stamp_matches_select_field_with_options():
    from stint.fields import CustomField

    CustomField(
        alias="bug_severity",
        name="Severity",
        type=SelectField,
        options=["S1", "S2"],
    )
    state = StateFile(env="dev", jira_url="x")
    snap = _empty_snapshot()
    snap.custom_fields["customfield_10042"] = CustomFieldSnapshot(
        id="customfield_10042",
        name="Severity",
        type_id=SelectField.jira_type_id,
        options={"S1": "100", "S2": "101"},
    )
    stamp(state, snap)
    mapping = state.custom_fields["bug_severity"]
    assert mapping.id == "customfield_10042"
    assert mapping.options == {"S1": "100", "S2": "101"}


def test_stamp_matches_screen_and_populates_tab_ids():
    from stint.schema.screen import Screen

    Screen(alias="bug_screen", name="Bug Screen", fields=["Summary"])
    state = StateFile(env="dev", jira_url="x")
    snap = _empty_snapshot()
    snap.screens["scr-1"] = ScreenSnapshot(
        id="scr-1",
        name="Bug Screen",
        description="",
        tabs=(ScreenTabSnapshot(id="tab-7", name="Fields"),),
    )
    report = stamp(state, snap)
    assert ("screen", "bug_screen", "scr-1") in report.matched
    assert state.screens["bug_screen"].tab_ids == {"Fields": "tab-7"}


def test_stamp_matches_project_by_key():
    import examples.company_managed.platform_schema  # noqa: F401

    state = StateFile(env="dev", jira_url="x")
    snap = _empty_snapshot()
    snap.projects["SEC"] = ProjectSnapshot(
        id="p-1",
        key="SEC",
        name="Platform",
    )
    # Add the rest of the platform's expected objects so stamp doesn't choke;
    # but we only assert the project match here.
    report = stamp(state, snap)
    assert ("project", "SEC", "p-1") in report.matched
    assert state.projects["SEC"].id == "p-1"


def test_stamp_project_backfill_preserves_role_actors_and_workflow_scheme_id():
    """Re-stamping a project whose style/key need filling must keep the
    role actors and workflow scheme id already recorded in state."""
    from stint.schema.issuetype import IssueType
    from stint.schema.project import Project
    from stint.state.file import ProjectMapping

    class Bug(IssueType):
        __alias__ = "bug"

    class Plat(Project):
        __key__ = "PLAT"
        __issuetypes__: ClassVar[list] = [Bug]

    state = StateFile(env="dev", jira_url="x")
    actors = {"Administrators": [{"type": "user", "parameter": "acc-1"}]}
    state.projects["PLAT"] = ProjectMapping(
        id="p-plat",
        style="wrong",
        key="",
        role_actors=actors,
        workflow_scheme_id="wfs-9",
    )
    snap = _empty_snapshot()
    snap.projects["PLAT"] = ProjectSnapshot(id="p-plat", key="PLAT", name="Platform", style="classic")
    stamp(state, snap)
    mapping = state.projects["PLAT"]
    assert mapping.style == "company-managed"
    assert mapping.key == "PLAT"
    assert mapping.role_actors == actors
    assert mapping.workflow_scheme_id == "wfs-9"


# ── Unmatched ────────────────────────────────────────────────────────
def test_stamp_records_unmatched():
    from stint.fields import CustomField

    CustomField(alias="missing", name="Not In Jira", type=TextField)
    state = StateFile(env="dev", jira_url="x")
    snap = _empty_snapshot()
    report = stamp(state, snap)
    assert ("custom_field", "missing") in report.unmatched
    assert "missing" not in state.custom_fields


# ── Conflict ─────────────────────────────────────────────────────────
def test_stamp_skips_if_alias_already_mapped_to_different_id():
    from stint.fields import CustomField
    from stint.state.file import CustomFieldMapping

    CustomField(alias="bug_severity", name="Severity", type=TextField)
    state = StateFile(env="dev", jira_url="x")
    state.custom_fields["bug_severity"] = CustomFieldMapping(id="customfield_OLD")

    snap = _empty_snapshot()
    snap.custom_fields["customfield_NEW"] = CustomFieldSnapshot(
        id="customfield_NEW",
        name="Severity",
        type_id=TextField.jira_type_id,
    )
    report = stamp(state, snap)
    # No match recorded (state preserved); skipped emitted.
    assert state.custom_fields["bug_severity"].id == "customfield_OLD"
    assert any(kind == "custom_field" and alias == "bug_severity" for kind, alias, _ in report.skipped)


# ── Derived schemes (ITSS/FCS by synthesized name) ──────────────────
def test_stamp_matches_derived_itss_by_synthesized_name():
    import examples.company_managed.platform_schema  # noqa: F401

    state = StateFile(env="dev", jira_url="x")
    snap = _empty_snapshot()
    # The synthesized name comes from desired.py:
    # f"{project_key} Issue Type Screen Scheme"
    from stint.state.snapshot import IssueTypeScreenSchemeSnapshot

    snap.issuetype_screen_schemes["itss-1"] = IssueTypeScreenSchemeSnapshot(
        id="itss-1",
        name="SEC Issue Type Screen Scheme",
    )
    report = stamp(state, snap)
    assert ("issuetype_screen_scheme", "SEC_itss", "itss-1") in report.matched


def test_stamp_issuetype_ignores_project_scoped_same_name():
    """A team-managed project-scoped issue type with the schema's name must be
    ignored; stamp records the global one so later global updates don't 400. (#8)"""
    from stint.schema.issuetype import IssueType
    from stint.state.snapshot import IssueTypeSnapshot

    class Bug(IssueType):
        __alias__ = "bug"

    state = StateFile(env="dev", jira_url="x")
    snap = _empty_snapshot()
    # Global Bug first, project-scoped Bug second (dict-overwrite would pick the
    # project-scoped one without the scope filter).
    snap.issuetypes["10010"] = IssueTypeSnapshot(id="10010", name="Bug")
    snap.issuetypes["10008"] = IssueTypeSnapshot(id="10008", name="Bug", project_scoped=True)
    report = stamp(state, snap)
    assert state.issuetypes["bug"].id == "10010"
    assert ("issuetype", "bug", "10010") in report.matched


def test_stamp_matches_derived_issuetype_scheme_by_synthesized_name():
    """The derived IssueTypeScheme must be stamped too, else autogenerate keeps
    re-emitting create_issuetype_scheme after a clean stamp."""
    import examples.company_managed.platform_schema  # noqa: F401

    state = StateFile(env="dev", jira_url="x")
    snap = _empty_snapshot()
    from stint.state.snapshot import IssueTypeSchemeSnapshot

    snap.issuetype_schemes["its-1"] = IssueTypeSchemeSnapshot(
        id="its-1",
        name="SEC Issue Type Scheme",
    )
    report = stamp(state, snap)
    assert ("issuetype_scheme", "SEC_its", "its-1") in report.matched
    assert state.issuetype_schemes["SEC_its"].id == "its-1"


# ── CLI smoke ────────────────────────────────────────────────────────
BASE = "https://jira.example.com"
CLOUD_ROOT = f"{BASE}/rest/api/3"
CLOUD_ID = "1a2b3c4d-0000-4000-8000-000000000009"
AUTOMATION_ROOT = f"https://api.atlassian.com/automation/public/jira/{CLOUD_ID}/rest/v1"


def _paginated(values):
    return {"values": values, "isLast": True, "startAt": 0, "maxResults": len(values)}


@respx.mock
def test_cli_stamp_smoke(tmp_path, monkeypatch, capsys):
    """End-to-end: stamp loads schema, hits /reflect endpoints, writes state."""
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
    respx.get(f"{CLOUD_ROOT}/field/search").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {"id": "customfield_10042", "name": "Severity", "schema": {"custom": SelectField.jira_type_id}},
                    {"id": "customfield_10043", "name": "Root Cause", "schema": {"custom": TextField.jira_type_id}},
                ]
            ),
        )
    )
    respx.get(f"{CLOUD_ROOT}/field/customfield_10042/context").mock(
        return_value=httpx.Response(200, json=_paginated([{"id": "ctx-1"}]))
    )
    respx.get(f"{CLOUD_ROOT}/field/customfield_10043/context").mock(
        return_value=httpx.Response(200, json=_paginated([{"id": "ctx-text", "isGlobalContext": True}]))
    )
    from tests._stubs import stub_field_context_nested_reads

    stub_field_context_nested_reads(respx.mock, CLOUD_ROOT)
    respx.get(f"{CLOUD_ROOT}/field/customfield_10042/context/ctx-1/option").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {"id": "100", "value": "S1"},
                    {"id": "101", "value": "S2"},
                    {"id": "102", "value": "S3"},
                    {"id": "103", "value": "S4"},
                ]
            ),
        )
    )
    respx.get(f"{CLOUD_ROOT}/issuetype").mock(
        return_value=httpx.Response(
            200,
            json=[
                {"id": "10010", "name": "Bug", "description": "", "subtask": False},
            ],
        )
    )
    respx.get(f"{CLOUD_ROOT}/project/search").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {"id": "p-1", "key": "SEC", "name": "Platform"},
                ]
            ),
        )
    )
    respx.get(f"{CLOUD_ROOT}/screens").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {"id": "scr-1", "name": "SEC Create Screen"},
                    {"id": "scr-2", "name": "SEC Edit Screen"},
                    {"id": "scr-3", "name": "SEC View Screen"},
                ]
            ),
        )
    )
    for sid in ("scr-1", "scr-2", "scr-3"):
        respx.get(f"{CLOUD_ROOT}/screens/{sid}/tabs").mock(
            return_value=httpx.Response(200, json=[{"id": f"{sid}-tab", "name": "Fields"}])
        )
        respx.get(f"{CLOUD_ROOT}/screens/{sid}/tabs/{sid}-tab/fields").mock(return_value=httpx.Response(200, json=[]))
    respx.get(f"{CLOUD_ROOT}/screenscheme").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {
                        "id": "ss-1",
                        "name": "SEC Screen Scheme",
                        "screens": {"default": "scr-3", "create": "scr-1", "edit": "scr-2"},
                    },
                ]
            ),
        )
    )
    respx.get(f"{CLOUD_ROOT}/issuetypescheme").mock(return_value=httpx.Response(200, json=_paginated([])))
    respx.get(f"{CLOUD_ROOT}/issuetypescheme/mapping").mock(return_value=httpx.Response(200, json=_paginated([])))
    respx.get(f"{CLOUD_ROOT}/issuetypescheme/project").mock(return_value=httpx.Response(200, json=_paginated([])))
    respx.get(f"{CLOUD_ROOT}/issuetypescreenscheme").mock(return_value=httpx.Response(200, json=_paginated([])))
    respx.get(f"{CLOUD_ROOT}/issuetypescreenscheme/project").mock(return_value=httpx.Response(200, json=_paginated([])))
    respx.get(f"{CLOUD_ROOT}/fieldconfiguration").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {"id": "fc-1", "name": "SEC Field Configuration"},
                ]
            ),
        )
    )
    respx.get(f"{CLOUD_ROOT}/fieldconfiguration/fc-1/fields").mock(
        return_value=httpx.Response(200, json=_paginated([]))
    )
    respx.get(f"{CLOUD_ROOT}/fieldconfigurationscheme").mock(return_value=httpx.Response(200, json=_paginated([])))
    respx.get(f"{CLOUD_ROOT}/fieldconfigurationscheme/project").mock(
        return_value=httpx.Response(200, json=_paginated([]))
    )
    respx.get(f"{CLOUD_ROOT}/issuesecurityschemes").mock(
        return_value=httpx.Response(200, json={"issueSecuritySchemes": []})
    )
    # The automation reflect (fires when the schema declares rules).
    respx.get(f"{BASE}/_edge/tenant_info").mock(return_value=httpx.Response(200, json={"cloudId": CLOUD_ID}))
    respx.get(f"{AUTOMATION_ROOT}/rule/summary").mock(return_value=httpx.Response(200, json={"links": {}, "data": []}))
    respx.get(f"{CLOUD_ROOT}/issuesecurityschemes/project").mock(return_value=httpx.Response(200, json=_paginated([])))
    from tests._stubs import stub_project_roles_and_permission_schemes, stub_workflows

    stub_project_roles_and_permission_schemes(respx.mock, CLOUD_ROOT)
    stub_workflows(respx.mock, CLOUD_ROOT)

    state_path = tmp_path / "state.yaml"
    monkeypatch.setenv("STINT_TOKEN", "tok")
    rc = main(
        [
            "stamp",
            "--schema",
            "examples.company_managed.platform_schema",
            "--state",
            str(state_path),
            "--env",
            "prod",
            "--url",
            f"jira_cloud+{BASE}",
            "--auth",
            "pat",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "matched=" in out
    on_disk = StateFile.load(state_path)
    assert on_disk.custom_fields["bug_severity"].id == "customfield_10042"
    assert on_disk.custom_fields["bug_severity"].options == {
        "S1": "100",
        "S2": "101",
        "S3": "102",
        "S4": "103",
    }
    assert on_disk.issuetypes["bug"].id == "10010"
    assert on_disk.projects["SEC"].id == "p-1"
    assert on_disk.screens["bug_view"].id == "scr-3"
    assert not (tmp_path / "state.yaml.lock").exists()


def test_cli_stamp_refuses_when_state_lock_held(tmp_path, monkeypatch, capsys):
    """H3: stamp takes the state lock before loading the state file, before
    reflecting, and before saving — it writes the same whole-file state the
    other commands lock. No respx mocks: if the reflect ran before the lock
    check, an HTTP error would surface instead of StateLockError."""
    monkeypatch.setenv("STINT_TOKEN", "tok")
    state_path = tmp_path / "state.yaml"
    lock_path = tmp_path / "state.yaml.lock"
    lock_path.write_text(
        "hostname=other-host.example\npid=999999\nacquired_at=2000-01-01T00:00:00+00:00\n",
        encoding="utf-8",
    )

    rc = main(
        [
            "stamp",
            "--schema",
            "examples.company_managed.platform_schema",
            "--state",
            str(state_path),
            "--env",
            "prod",
            "--url",
            "jira_cloud+https://jira.example.com",
            "--auth",
            "pat",
        ]
    )
    assert rc == 1
    assert "locked by" in capsys.readouterr().err
    assert not state_path.exists()
    # The foreign holder's lock file is untouched (not unlinked/stolen).
    assert "pid=999999" in lock_path.read_text(encoding="utf-8")


# ── TMP stamp (jira_cloud_tmp): fill tmp_projects, not CMP tables ────
def _make_tmp_project():
    """Declare one team-managed project with a select + a text field."""
    from typing import Annotated, ClassVar, Literal

    from stint import CustomField, IssueType, Project

    sev = CustomField(alias="vuln_severity", name="Severity", type=SelectField, options=["S1", "S2"])
    root = CustomField(alias="vuln_root_cause", name="Root Cause", type=TextField)

    class Vuln(IssueType):
        __alias__ = "vulnerability"
        __title__ = "Vulnerability"
        severity: Annotated[Literal["S1", "S2"], sev]
        root_cause: Annotated[str, root] = ""

    class TmpProj(Project):
        __key__ = "VM"
        __style__ = "team-managed"
        __issuetypes__: ClassVar[list] = [Vuln]

    return TmpProj


def _tmp_snapshot(fields: dict[str, CustomFieldSnapshot], worktypes: dict[str, str]) -> TmpSnapshot:
    """A TmpSnapshot as the TMP reflect builds it: PROJECT-scope fields and
    the project's own work types (layouts left empty -- layout_ids are
    diagnostics-only in state)."""
    return TmpSnapshot(
        snapshot=Snapshot(
            server_info=ServerInfoSnapshot(deployment_type="Cloud", version="9", base_url="x"),
            custom_fields=fields,
            issuetypes={
                wt_id: IssueTypeSnapshot(id=wt_id, name=name, project_scoped=True) for wt_id, name in worktypes.items()
            },
            projects={"VM": ProjectSnapshot(id="p-1", key="VM", name="Vuln Management", style="next-gen")},
        )
    )


def test_stamp_tmp_populates_tmp_projects():
    """The whole point of the TMP route: aliases land in
    ``tmp_projects[key]`` -- the only state `apply` reads -- instead of the
    CMP tables the TMP apply never consults."""
    from stint.dialects.jira.tmp.desired import build_tmp_desired
    from stint.dialects.jira.tmp.stamp import stamp_tmp

    project_cls = _make_tmp_project()
    snapshot = _tmp_snapshot(
        fields={
            "customfield_1": CustomFieldSnapshot(id="customfield_1", name="Severity", type_id=SelectField.jira_type_id),
            "customfield_2": CustomFieldSnapshot(id="customfield_2", name="Root Cause", type_id=TextField.jira_type_id),
        },
        worktypes={"10007": "Vulnerability"},
    )
    state = StateFile(env="dev", jira_url="x")
    report = stamp_tmp(state, "VM", build_tmp_desired(project_cls), snapshot)
    assert ("custom_field", "vuln_severity", "customfield_1") in report.matched
    assert ("custom_field", "vuln_root_cause", "customfield_2") in report.matched
    assert ("worktype", "vulnerability", "10007") in report.matched
    assert ("project", "VM", "p-1") in report.matched
    entry = state.tmp_projects["VM"]
    assert entry.fields == {"vuln_severity": "customfield_1", "vuln_root_cause": "customfield_2"}
    assert entry.worktypes == {"vulnerability": "10007"}
    assert state.projects["VM"].style == "team-managed"


def test_stamp_tmp_matches_fields_by_name_and_type():
    """A same-named field of a different type is not a match: stamping it
    would bind the alias to an object the schema's type can't drive (the
    same discriminator as the apply-time adoption scan)."""
    from stint.dialects.jira.tmp.desired import build_tmp_desired
    from stint.dialects.jira.tmp.stamp import stamp_tmp

    project_cls = _make_tmp_project()
    snapshot = _tmp_snapshot(
        fields={
            # Name matches, type does not (text, not select).
            "customfield_7": CustomFieldSnapshot(id="customfield_7", name="Severity", type_id=TextField.jira_type_id),
            "customfield_2": CustomFieldSnapshot(id="customfield_2", name="Root Cause", type_id=TextField.jira_type_id),
        },
        worktypes={"10007": "Vulnerability"},
    )
    state = StateFile(env="dev", jira_url="x")
    report = stamp_tmp(state, "VM", build_tmp_desired(project_cls), snapshot)
    assert ("custom_field", "vuln_severity") in report.unmatched
    assert ("custom_field", "vuln_root_cause", "customfield_2") in report.matched
    assert state.tmp_projects["VM"].fields == {"vuln_root_cause": "customfield_2"}


def test_stamp_tmp_skips_ambiguous_and_conflicting_matches():
    """Ambiguity refuses to guess (L20); an existing mapping that disagrees
    with Jira is reported, not overwritten; unmatched work types are
    reported. Existing mappings survive untouched."""
    from stint.dialects.jira.tmp.desired import build_tmp_desired
    from stint.dialects.jira.tmp.stamp import stamp_tmp
    from stint.state.file import TmpProjectState

    project_cls = _make_tmp_project()
    snapshot = _tmp_snapshot(
        fields={
            "customfield_1": CustomFieldSnapshot(id="customfield_1", name="Severity", type_id=SelectField.jira_type_id),
            "customfield_2": CustomFieldSnapshot(id="customfield_2", name="Severity", type_id=SelectField.jira_type_id),
            "customfield_3": CustomFieldSnapshot(id="customfield_3", name="Root Cause", type_id=TextField.jira_type_id),
        },
        worktypes={},  # no "Vulnerability" work type in Jira
    )
    state = StateFile(env="dev", jira_url="x")
    state.tmp_projects["VM"] = TmpProjectState(fields={"vuln_root_cause": "customfield_99"})
    report = stamp_tmp(state, "VM", build_tmp_desired(project_cls), snapshot)
    assert (
        "custom_field",
        "vuln_severity",
        "matches multiple Jira objects (customfield_1, customfield_2); refusing to guess",
    ) in [(k, a, r) for k, a, r in report.skipped]
    assert ("custom_field", "vuln_root_cause", "state already maps to 'customfield_99', Jira has 'customfield_3'") in [
        (k, a, r) for k, a, r in report.skipped
    ]
    assert ("worktype", "vulnerability") in report.unmatched
    # Pre-existing mappings are preserved, not clobbered.
    assert state.tmp_projects["VM"].fields == {"vuln_root_cause": "customfield_99"}


@respx.mock
def test_cli_stamp_jira_cloud_tmp_end_to_end(tmp_path, monkeypatch, capsys):
    """`stint stamp --dialect jira_cloud_tmp` reflects the TMP project and
    writes tmp_projects. Pre-fix, this ran the CMP stamp algorithm: fields
    landed in state.custom_fields (which apply ignores), work types came
    back unmatched, and a CMP issue-type scheme was synthesized."""
    from stint.dialects.jira.tmp.graphql import FIELDS_GATEWAY_PATH, LAYOUT_READ_PATH

    base = "https://tmpstamp.example.com"
    api_root = f"{base}/rest/api/3"
    respx.get(f"{base}/_edge/tenant_info").mock(return_value=httpx.Response(200, json={"cloudId": "cloud-1"}))
    respx.get(f"{api_root}/serverInfo").mock(
        return_value=httpx.Response(200, json={"deploymentType": "Cloud", "version": "1001.0.0", "baseUrl": base})
    )

    def _gateway_dispatch(request: httpx.Request) -> httpx.Response:
        op = json.loads(request.content).get("operationName")
        if op == "StintTmpResolveProject":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "jira_projectByIdOrKey": {
                            "projectId": 10001,
                            "key": "VM",
                            "uuid": "proj-uuid-1",
                            "name": "Vuln Management",
                            "projectType": "software",
                            "projectStyle": "TEAM_MANAGED_PROJECT",
                        }
                    }
                },
            )
        return httpx.Response(
            200,
            json={
                "data": {
                    "jira": {
                        "jiraProjectByKey": {
                            "projectWithVisibleIssueTypeIds": {
                                "fieldAssociationWithIssueTypes": {
                                    "edges": [
                                        {
                                            "node": {
                                                "field": {
                                                    "fieldId": "customfield_1",
                                                    "name": "Severity",
                                                    "scope": "PROJECT",
                                                    "typeKey": SelectField.jira_type_id,
                                                    "description": "",
                                                },
                                                "fieldOptions": {"edges": [], "pageInfo": {"hasNextPage": False}},
                                            }
                                        },
                                        {
                                            "node": {
                                                "field": {
                                                    "fieldId": "customfield_2",
                                                    "name": "Root Cause",
                                                    "scope": "PROJECT",
                                                    "typeKey": TextField.jira_type_id,
                                                    "description": "",
                                                },
                                                "fieldOptions": {"edges": [], "pageInfo": {"hasNextPage": False}},
                                            }
                                        },
                                    ],
                                    "pageInfo": {"hasNextPage": False},
                                }
                            }
                        }
                    }
                },
            },
        )

    respx.post(f"{base}{FIELDS_GATEWAY_PATH}").mock(side_effect=_gateway_dispatch)
    respx.get(f"{api_root}/issuetype/project").mock(
        return_value=httpx.Response(200, json=[{"id": 10007, "name": "Vulnerability", "subtask": False}])
    )
    respx.post(f"{base}{LAYOUT_READ_PATH}").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {
                    "issueLayoutConfiguration": {
                        "__typename": "JiraIssueLayoutConfigurationResult",
                        "issueLayoutResult": {
                            "id": "lay-1",
                            "name": "KAN-Vulnerability",
                            "usageInfo": {
                                "edges": [
                                    {
                                        "currentProject": True,
                                        "node": {
                                            "layoutOwners": [
                                                {
                                                    "__typename": "JiraIssueLayoutIssueTypeOwner",
                                                    "id": "10007",
                                                    "name": "Vulnerability",
                                                    "description": "",
                                                    "avatarId": "1",
                                                    "iconUrl": "x",
                                                }
                                            ]
                                        },
                                    }
                                ]
                            },
                            "containers": [],
                        },
                        "metadata": {"configuration": {"items": {"nodes": [], "pageInfo": {"hasNextPage": False}}}},
                    }
                }
            },
        )
    )

    state_path = tmp_path / "state.yaml"
    monkeypatch.setenv("STINT_TOKEN", "tok")
    monkeypatch.setenv("STINT_USER", "you@example.com")
    rc = main(
        [
            "stamp",
            "--schema",
            "examples.team_managed.vuln_management",
            "--state",
            str(state_path),
            "--env",
            "dev",
            "--url",
            f"jira_cloud_tmp+{base}",
            "--auth",
            "api-token",
            "--project-key",
            "VM",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "matched=" in out
    on_disk = StateFile.load(state_path)
    entry = on_disk.tmp_projects["VM"]
    assert entry.fields == {"vuln_severity": "customfield_1", "vuln_root_cause": "customfield_2"}
    assert entry.worktypes == {"vulnerability": "10007"}
    # The CMP stamp tables stay out of it: no CMP issue-type scheme was
    # synthesized, no global-issuetype mapping recorded.
    assert on_disk.issuetype_schemes == {}
    assert on_disk.issuetypes == {}


@respx.mock
def test_cli_stamp_jira_cloud_tmp_requires_tmp_project(tmp_path, monkeypatch):
    """A company-managed project class under --dialect jira_cloud_tmp is a
    user error: fail before the reflect instead of stamping CMP tables."""
    monkeypatch.setenv("STINT_TOKEN", "tok")
    monkeypatch.setenv("STINT_USER", "you@example.com")
    with pytest.raises(SystemExit, match="company-managed"):
        main(
            [
                "stamp",
                "--schema",
                "examples.company_managed.platform_schema",
                "--state",
                str(tmp_path / "state.yaml"),
                "--env",
                "prod",
                "--url",
                "jira_cloud_tmp+https://tmpstamp.example.com",
                "--auth",
                "api-token",
                "--project-key",
                "SEC",
            ]
        )


def test_stamp_matches_cascading_field_with_child_options():
    from stint.fields import CascadingSelectField, CustomField

    CustomField(
        alias="env",
        name="Environment",
        type=CascadingSelectField,
        options=["dev", "prod"],
        child_options={"dev": ["eu", "us"], "prod": ["eu"]},
    )
    state = StateFile(env="dev", jira_url="x")
    snap = _empty_snapshot()
    snap.custom_fields["customfield_10077"] = CustomFieldSnapshot(
        id="customfield_10077",
        name="Environment",
        type_id=CascadingSelectField.jira_type_id,
        options={"dev": "200", "prod": "201"},
        child_options={"dev": {"eu": "300", "us": "301"}, "prod": {"eu": "302"}},
    )
    stamp(state, snap)
    mapping = state.custom_fields["env"]
    assert mapping.options == {"dev": "200", "prod": "201"}
    assert mapping.child_options == {"dev": {"eu": "300", "us": "301"}, "prod": {"eu": "302"}}


def test_stamp_matches_schemes_workflows_and_rules(tmp_path):
    from stint.schema.automation import AutomationRule, AutomationRuleScheme
    from stint.schema.permissions import PermissionScheme, ProjectRole
    from stint.schema.security import SecurityLevel, SecurityScheme
    from stint.schema.workflows import Status, Workflow, WorkflowScheme

    PermissionScheme(
        alias="bug_perms",
        name="Bug Permissions",
        grants={"BROWSE_PROJECTS": [ProjectRole("Administrators")]},
        copy_from="Default Permission Scheme",
    )
    SecurityScheme(
        alias="bug_security",
        name="Bug Security",
        levels=[SecurityLevel(id="public", name="Public", is_default=True)],
        default_level="public",
    )
    open_status = Status("Open", category="new")
    flow = Workflow(alias="bug_flow", name="Bug Flow", statuses=[open_status], initial=open_status)
    WorkflowScheme(alias="bug_wfs", name="Bug Workflow Scheme", default=flow)
    payload = tmp_path / "rule.json"
    payload.write_text('{"name": "Notify", "components": []}', encoding="utf-8")
    rule = AutomationRule(alias="bug_rule", name="Bug Rule", payload=payload)
    AutomationRuleScheme(alias="bug_rules", rules=[rule])

    state = StateFile(env="dev", jira_url="x")
    snap = _empty_snapshot()
    snap.permission_schemes["ps-1"] = PermissionSchemeSnapshot(
        id="ps-1",
        name="Bug Permissions",
        grants=(
            PermissionGrantSnapshot(
                id="g-1", permission="BROWSE_PROJECTS", holder_type="projectRole", holder_parameter="10002"
            ),
        ),
    )
    snap.security_schemes["ss-1"] = SecuritySchemeSnapshot(
        id="ss-1",
        name="Bug Security",
        default_security_level_id="lv-1",
        levels=[SecurityLevelSnapshot(id="lv-1", name="Public", is_default=True)],
    )
    snap.workflows["Bug Flow"] = WorkflowSnapshot(
        id="wf-1",
        name="Bug Flow",
        version_id="ver-1",
        version_number=2,
        statuses=(WorkflowStatusSnapshot(id="st-1", name="Open", category="new"),),
    )
    snap.workflow_schemes["wfs-1"] = WorkflowSchemeSnapshot(
        id="wfs-1",
        name="Bug Workflow Scheme",
        default_workflow="Bug Flow",
    )
    snap.automation_rules["rule-1"] = AutomationRuleSnapshot(uuid="rule-1", name="Bug Rule", state="ENABLED")

    report = stamp(state, snap)
    assert ("permission_scheme", "bug_perms", "ps-1") in report.matched
    assert state.permission_schemes["bug_perms"].grants == [
        {"permission": "BROWSE_PROJECTS", "type": "projectRole", "parameter": "10002"}
    ]
    assert state.permission_schemes["bug_perms"].copy_from == "Default Permission Scheme"
    assert ("security_scheme", "bug_security", "ss-1") in report.matched
    assert state.security_schemes["bug_security"].level_ids == {"public": "lv-1"}
    assert state.security_schemes["bug_security"].default_level_id == "lv-1"
    assert ("workflow", "bug_flow", "wf-1") in report.matched
    assert state.workflows["bug_flow"].status_ids == {"Open": "st-1"}
    assert state.workflows["bug_flow"].version_id == "ver-1"
    assert ("workflow_scheme", "bug_wfs", "wfs-1") in report.matched
    assert state.workflow_schemes["bug_wfs"].default_workflow == "bug_flow"
    assert ("automation_rule", "bug_rule", "rule-1") in report.matched
    assert state.automation_rules["bug_rule"].enabled is True
