"""Offline stamp, desired-snapshot, and schema-loader coverage."""

from __future__ import annotations

import sys
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest

from stint import FieldConfiguration, StateFile
from stint.autogen.desired import (
    DesiredSnapshot,
    _derive_its,
    _desired_roles,
    _field_ref_for_key,
    _guard_rule_records,
    automation_rule_records,
    build_desired_snapshot,
    declared_field_configuration_items,
)
from stint.autogen.loader import load_schema_module
from stint.autogen.stamp import stamp
from stint.dialects.jira.tmp.models import TmpSnapshot
from stint.exceptions import ConfigurationError, RegistryError
from stint.fields import CustomField, TextField
from stint.registry import registry
from stint.schema.automation import AutomationRule, AutomationRuleScheme, ControlFieldGuard
from stint.schema.issuetype import IssueType
from stint.schema.permissions import PermissionScheme, ProjectRole
from stint.schema.project import Project
from stint.schema.roles import Group, Role, User
from stint.schema.screen import Screen, ScreenScheme
from stint.schema.security import SecurityLevel, SecurityScheme
from stint.schema.workflows import Permission, Status, Transition, Workflow, WorkflowScheme
from stint.state.file import (
    AutomationRuleMapping,
    CustomFieldMapping,
    FieldConfigurationMapping,
    PermissionSchemeMapping,
    ProjectMapping,
    ScreenMapping,
    SecuritySchemeMapping,
    SimpleMapping,
    WorkflowMapping,
    WorkflowSchemeMapping,
)
from stint.state.snapshot import (
    AutomationRuleSnapshot,
    CustomFieldSnapshot,
    FieldConfigurationSchemeSnapshot,
    FieldConfigurationSnapshot,
    IssueTypeSchemeSnapshot,
    IssueTypeScreenSchemeSnapshot,
    IssueTypeSnapshot,
    PermissionGrantSnapshot,
    PermissionSchemeSnapshot,
    ProjectSnapshot,
    ScreenSchemeSnapshot,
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


def _empty_snapshot() -> Snapshot:
    return Snapshot(server_info=ServerInfoSnapshot(deployment_type="Cloud", version="9", base_url="x"))


def test_loader_dotted_import_failure_and_cwd_already_on_path(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "already.py").write_text("VALUE = 1\n", encoding="utf-8")
    if str(tmp_path) not in sys.path:
        sys.path.insert(0, str(tmp_path))
    sys.modules.pop("already", None)
    try:
        mod = load_schema_module("already")
        assert mod.VALUE == 1
    finally:
        sys.modules.pop("already", None)
    with pytest.raises(ConfigurationError, match="cannot import schema module"):
        load_schema_module("stint_missing_schema_module_xyz")


def test_loader_file_spec_without_loader_raises(tmp_path, monkeypatch):
    schema = tmp_path / "broken.py"
    schema.write_text("X = 1\n", encoding="utf-8")

    def _no_spec(name, path):
        return SimpleNamespace(loader=None)

    monkeypatch.setattr("stint.autogen.loader.importlib.util.spec_from_file_location", _no_spec)
    with pytest.raises(ConfigurationError, match="cannot import schema file"):
        load_schema_module(str(schema))


def test_loader_reuses_parent_already_on_sys_path(tmp_path):
    schema = tmp_path / "schema_once.py"
    schema.write_text("NAME = 'ok'\n", encoding="utf-8")
    parent = str(tmp_path.resolve())
    if parent not in sys.path:
        sys.path.insert(0, parent)
    assert load_schema_module(str(schema)).NAME == "ok"


def test_desired_declared_items_custom_field_and_system_name():
    field = CustomField(alias="sev_item", name="Severity", type=TextField)
    fc = FieldConfiguration(alias="item_fc", name="Item FC", required=[field], hidden=["Environment", field])
    items = declared_field_configuration_items(fc)
    assert items[0].field_alias == "sev_item"
    assert items[0].required is True
    assert items[1].field_alias == "Environment"
    assert items[1].hidden is True
    assert items[2].field_alias == "sev_item"
    assert items[2].hidden is True


def test_desired_roles_unknown_actor_is_skipped_and_field_ref_lookup():
    roles = _desired_roles({"Agents": [User("a@example.com"), Group("ops"), "skip-me"]})
    assert roles[0].actors == (("user", "a@example.com"), ("group", "ops"))
    assert _desired_roles(None) == ()
    field = CustomField(alias="lookup_cf", name="Lookup", type=TextField)
    assert _field_ref_for_key("lookup_cf") is field
    assert _field_ref_for_key("Summary") == "Summary"


def _declare_rich_schema(tmp_path):
    payload = tmp_path / "rule.json"
    payload.write_text('{"name": "Notify", "components": []}', encoding="utf-8")
    field = CustomField(alias="bug_sev", name="Severity", type=TextField)
    create = Screen(alias="create_s", name="Create S", fields=["Summary", "Description", field])
    edit = Screen(alias="edit_s", name="Edit S", fields=["Summary"])
    view = Screen(alias="view_s", name="View S", fields=["Summary", "Description", field])
    scheme = ScreenScheme(alias="bug_ss", name="Bug SS", create=create, edit=edit, view=view)
    fc = FieldConfiguration(alias="bug_fc", name="Bug FC", required=[field])
    perms = PermissionScheme(
        alias="bug_perms",
        name="Bug Perms",
        grants={"BROWSE_PROJECTS": [ProjectRole("Administrators")]},
        project="HINT",
    )
    security = SecurityScheme(
        alias="bug_sec",
        name="Bug Sec",
        levels=[SecurityLevel(id="pub", name="Public", is_default=True)],
        default_level="pub",
        project="HINT",
    )
    open_status = Status("Open", category="new", description="start")
    done = Status("Done", category="done")
    flow = Workflow(
        alias="bug_flow",
        name="Bug Flow",
        statuses=[open_status, done],
        initial=open_status,
        transitions=[
            Transition(
                name="Close",
                from_=[open_status],
                to=done,
                restrict_to=[
                    ProjectRole("Administrators"),
                    Group("ops"),
                    User("svc@example.com"),
                    Permission("TRANSITION_ISSUES"),
                ],
                description="finish",
            ),
            Transition(name="Reopen", from_=["Done"], to="Open"),
        ],
        status_properties={"Done": {"jira.issue.editable": "false"}},
    )
    wfs = WorkflowScheme(
        alias="bug_wfs",
        name="Bug WFS",
        default=flow,
        mappings={"bug_type": flow},
        project="HINT",
    )
    rule = AutomationRule(
        alias="bug_rule",
        name="Bug Rule",
        payload=payload,
        actor=User("actor@example.com"),
        refs={"severity": field},
    )
    guard = ControlFieldGuard(
        alias="bug_guard",
        fields=[field, "Summary"],
        allowed_writers=[User("svc@example.com")],
        actor=User("svc@example.com"),
    )
    AutomationRuleScheme(alias="bug_rules", rules=[rule, guard])
    Role(alias="agents", name="Agents", description="Agents")

    class Bug(IssueType):
        __alias__ = "bug_type"
        __title__ = "Bug"
        __screen_scheme__ = scheme
        __field_configuration__ = fc

    class Bug2(IssueType):
        __alias__ = "bug_type_2"
        __title__ = "Bug2"
        __screen_scheme__ = scheme
        __field_configuration__ = fc

    class Tracker(Project):
        __key__ = "TRK"
        __issuetypes__: ClassVar[list] = [Bug, Bug2]
        __security_scheme__ = security
        __permission_scheme__ = perms
        __workflow_scheme__ = wfs
        __roles__: ClassVar[dict[str, list[Any]] | None] = {"Agents": [User("lead@example.com"), Group("ops")]}
        __lead_role__ = "Administrators"

    return Tracker


def test_desired_snapshot_collects_workflows_permissions_guards_and_roles(tmp_path):
    _declare_rich_schema(tmp_path)
    desired = build_desired_snapshot()
    assert "bug_perms" in desired.permission_schemes
    assert desired.permission_schemes["bug_perms"].project == "TRK"
    assert desired.security_schemes["bug_sec"].project == "TRK"
    assert "bug_flow" in desired.workflows
    wf = desired.workflows["bug_flow"]
    assert wf.initial == "Open"
    assert wf.transitions[0].restrict_to[0].holder_type == "projectRole"
    assert wf.transitions[0].restrict_to[1].holder_type == "group"
    assert wf.transitions[0].restrict_to[2].holder_type == "user"
    assert wf.transitions[0].restrict_to[3].holder_type == "permission"
    assert wf.transitions[1].from_statuses == ("Done",)
    assert wf.statuses[1].properties == (("jira.issue.editable", "false"),)
    assert desired.workflow_schemes["bug_wfs"].mappings == (("bug_type", "bug_flow"),)
    assert desired.workflow_schemes["bug_wfs"].project == "TRK"
    assert "bug_rule" in desired.automation_rules
    assert desired.automation_rules["bug_rule"].actor == "actor@example.com"
    assert "bug_guard.bug_sev" in desired.automation_rules
    assert "bug_guard.Summary" in desired.automation_rules
    assert desired.projects["TRK"].lead_role == "Administrators"
    assert desired.projects["TRK"].roles[0].actors[0] == ("user", "lead@example.com")
    assert "agents" in desired.project_roles


def test_desired_scoped_includes_declared_schemes_workflows_and_rules(tmp_path):
    _declare_rich_schema(tmp_path)
    # Standalone declarations in this test module stay in a scoped snapshot.
    PermissionScheme(alias="loose_perm", name="Loose Perm", grants={"BROWSE_PROJECTS": [ProjectRole("Users")]})
    SecurityScheme(alias="loose_sec", name="Loose Sec", levels=[SecurityLevel(name="Open")])
    open_status = Status("Todo", category="new")
    loose_flow = Workflow(alias="loose_flow", name="Loose Flow", statuses=[open_status], initial=open_status)
    WorkflowScheme(alias="loose_wfs", name="Loose WFS", default=loose_flow)
    payload = tmp_path / "loose.json"
    payload.write_text('{"name": "Loose"}', encoding="utf-8")
    loose_rule = AutomationRule(alias="loose_rule", name="Loose Rule", payload=payload)
    AutomationRuleScheme(alias="loose_rules", rules=[loose_rule])
    Role(alias="loose_role", name="Loose Role")

    desired = build_desired_snapshot(project_module=__name__)
    assert "TRK" in desired.projects
    assert "loose_perm" in desired.permission_schemes
    assert "loose_sec" in desired.security_schemes
    assert "loose_flow" in desired.workflows
    assert "loose_wfs" in desired.workflow_schemes
    assert "loose_rule" in desired.automation_rules
    assert "loose_role" in desired.project_roles

    # Out-of-module declarations are dropped by the scoped skip paths.
    registry.permission_schemes["loose_perm"]._declared_module = "sibling"  # ty: ignore[unresolved-attribute]
    registry.security_schemes["loose_sec"]._declared_module = "sibling"  # ty: ignore[unresolved-attribute]
    registry.workflows["loose_flow"]._declared_module = "sibling"  # ty: ignore[unresolved-attribute]
    registry.workflow_schemes["loose_wfs"]._declared_module = "sibling"  # ty: ignore[unresolved-attribute]
    registry.automation_rules["loose_rule"]._declared_module = "sibling"
    registry.automation_rule_schemes["loose_rules"]._declared_module = "sibling"
    registry.roles["loose_role"]._declared_module = "sibling"
    scoped = build_desired_snapshot(project_module=__name__)
    assert "loose_perm" not in scoped.permission_schemes
    assert "loose_sec" not in scoped.security_schemes
    assert "loose_flow" not in scoped.workflows
    assert "loose_wfs" not in scoped.workflow_schemes
    assert "loose_rule" not in scoped.automation_rules
    assert "loose_role" not in scoped.project_roles


def test_desired_scoped_skips_workflow_when_scheme_default_is_none():
    class PType(IssueType):
        __alias__ = "scope_it"

    class ScopeProj(Project):
        __key__ = "SCP"
        __issuetypes__: ClassVar[list] = [PType]

    open_status = Status("Open", category="new")
    flow = Workflow(alias="scope_flow", name="Scope Flow", statuses=[open_status], initial=open_status)
    scheme = WorkflowScheme(alias="scope_wfs", name="Scope WFS", default=flow)
    ScopeProj.__workflow_scheme__ = scheme
    scheme.default = None
    desired = build_desired_snapshot(project_module=__name__)
    assert "scope_wfs" not in desired.workflow_schemes
    assert ScopeProj.__key__ == "SCP"

    class FlipRules(list):
        def __init__(self, first, second):
            super().__init__(first)
            self._second = second
            self._n = 0

        def __iter__(self):
            self._n += 1
            if self._n == 1:
                return super().__iter__()
            return iter(self._second)

    # The scheme is in scope, but the second walk sees a rule alias the
    # scope pass never recorded — the defensive continue on line 789.
    ghost = type("Ghost", (), {"alias": "ghost_rule", "is_guard": False})()
    scheme_rules = AutomationRuleScheme(alias="flip_rules", rules=[])
    scheme_rules.rules = FlipRules([], [ghost])
    flipped = build_desired_snapshot(project_module=__name__)
    assert "ghost_rule" not in flipped.automation_rules


def test_desired_skips_scheme_without_default_and_workflow_without_initial():
    open_status = Status("Open", category="new")
    flow = Workflow(alias="ok_flow", name="Ok Flow", statuses=[open_status], initial=open_status)
    scheme = WorkflowScheme(alias="ok_wfs", name="Ok WFS", default=flow)
    scheme.default = None
    flow.initial = None
    desired = build_desired_snapshot()
    assert "ok_wfs" not in desired.workflow_schemes
    assert "ok_flow" not in desired.workflows


def test_desired_unsupported_restrict_holder_raises():
    open_status = Status("Open", category="new")
    done = Status("Done", category="done")
    flow = Workflow(
        alias="bad_flow",
        name="Bad Flow",
        statuses=[open_status, done],
        initial=open_status,
        transitions=[
            Transition(name="Close", from_=[open_status], to=done, restrict_to=["nope"])  # ty: ignore[invalid-argument-type]
        ],
    )
    with pytest.raises(RegistryError, match="Unsupported transition restrict holder"):
        build_desired_snapshot()
    assert flow.alias == "bad_flow"


def test_desired_project_without_issuetypes_and_subtask_only():
    class Sub(IssueType):
        __alias__ = "only_sub"
        __subtask__ = True

    class SubProject(Project):
        __key__ = "SUBO"
        __issuetypes__: ClassVar[list] = [Sub]

    desired = build_desired_snapshot()
    assert desired.projects["SUBO"].issuetype_scheme is None
    assert "SUBO_its" not in desired.issuetype_schemes
    empty = DesiredSnapshot()
    assert _derive_its(empty, "EMPT", []) is None
    assert empty.issuetype_schemes == {}
    assert SubProject.__key__ == "SUBO"


def test_desired_guard_empty_fields_derived_fields_and_unreachable_else(tmp_path):
    field = CustomField(alias="g_field", name="Guard Field", type=TextField)
    create = Screen(alias="g_create", name="G Create", fields=["Summary", field])
    edit = Screen(alias="g_edit", name="G Edit", fields=["Summary"])
    view = Screen(alias="g_view", name="G View", fields=["Summary", field])
    scheme = ScreenScheme(alias="g_ss", name="G SS", create=create, edit=edit, view=view)

    class G1(IssueType):
        __alias__ = "g1"
        __screen_scheme__ = scheme

    class G2(IssueType):
        __alias__ = "g2"
        __screen_scheme__ = scheme

    class GProj(Project):
        __key__ = "GRD"
        __issuetypes__: ClassVar[list] = [G1, G2]

    guard = ControlFieldGuard(alias="derived_guard", allowed_writers=[User("svc@example.com")])
    records = _guard_rule_records(guard, bound_projects=("GRD",), proj_cls=GProj)
    assert len(records) == 1
    assert records[0].alias == "derived_guard"
    empty = ControlFieldGuard(alias="empty_guard", fields=[], allowed_writers=[User("svc@example.com")])
    with pytest.raises(RegistryError, match="fields= is empty"):
        _guard_rule_records(empty, bound_projects=("GRD",), proj_cls=GProj)

    with pytest.raises(RegistryError, match="no explicit fields"):
        _guard_rule_records(guard, bound_projects=(), proj_cls=None)
    with pytest.raises(RegistryError, match="no explicit fields"):
        guard.field_refs()

    create_full = Screen(alias="wide_create", name="Wide Create", fields=["Summary"])
    edit_full = Screen(alias="wide_edit", name="Wide Edit", fields=["Summary"])
    view_full = Screen(alias="wide_view", name="Wide View", fields=["Summary"])
    wide = ScreenScheme(alias="wide_ss", name="Wide", create=create_full, edit=edit_full, view=view_full)

    class Wide(IssueType):
        __alias__ = "wide"
        __screen_scheme__ = wide

    class WideProj(Project):
        __key__ = "WIDE"
        __issuetypes__: ClassVar[list] = [Wide]

    with pytest.raises(RegistryError, match="derives no control fields"):
        _guard_rule_records(guard, bound_projects=("WIDE",), proj_cls=WideProj)

    payload = tmp_path / "one.json"
    payload.write_text('{"name": "One"}', encoding="utf-8")
    rule = AutomationRule(alias="plain_rule", name="Plain Rule", payload=payload)
    plain = automation_rule_records(rule, bound_projects=("GRD",), proj_cls=GProj)
    assert plain[0].alias == "plain_rule"
    assert plain[0].is_guard is False


def test_stamp_unwraps_tmp_snapshot_and_matches_roles_and_already_mapped():
    CustomField(alias="sev_stamp", name="Severity", type=TextField)
    Screen(alias="bug_scr", name="Bug Screen", fields=["Summary"])
    FieldConfiguration(alias="bug_fc_s", name="Bug FC Stamp")

    class Bug(IssueType):
        __alias__ = "bug_stamp"

    class StampProj(Project):
        __key__ = "STP"
        __issuetypes__: ClassVar[list] = [Bug]

    Role(alias="admins", name="Administrators")
    Role(alias="fresh_role", name="Fresh Role")
    inner = _empty_snapshot()
    inner.custom_fields["cf-1"] = CustomFieldSnapshot(id="cf-1", name="Severity", type_id=TextField.jira_type_id)
    inner.issuetypes["10"] = IssueTypeSnapshot(id="10", name="Bug")
    inner.screens["scr-1"] = ScreenSnapshot(
        id="scr-1", name="Bug Screen", tabs=(ScreenTabSnapshot(id="t1", name="Fields"),)
    )
    inner.field_configurations["fc-1"] = FieldConfigurationSnapshot(id="fc-1", name="Bug FC Stamp")
    inner.projects["STP"] = ProjectSnapshot(id="p-stp", key="STP", name="Stamp", style="next-gen")
    inner.project_roles = {"ADMINISTRATORS": "10002", "Fresh Role": "10003"}
    wrapped = TmpSnapshot(snapshot=inner)

    state = StateFile(env="dev", jira_url="x")
    state.custom_fields["sev_stamp"] = CustomFieldMapping(id="cf-1")
    state.issuetypes["bug_stamp"] = SimpleMapping(id="10")
    state.screens["bug_scr"] = ScreenMapping(id="scr-1")
    state.field_configurations["bug_fc_s"] = FieldConfigurationMapping(id="fc-1")
    state.projects["STP"] = ProjectMapping(id="p-stp", style="team-managed", key="STP")
    state.project_roles["admins"] = SimpleMapping(id="10002")
    report = stamp(state, wrapped)  # ty: ignore[invalid-argument-type]
    assert ("project_role", "fresh_role", "10003") in report.matched
    assert state.project_roles["fresh_role"].id == "10003"
    assert report.skipped == []


def test_stamp_unmatched_conflicts_and_workflow_scheme_live_mappings(tmp_path):
    CustomField(alias="miss_cf", name="Missing CF", type=TextField)
    CustomField(alias="conflict_cf", name="Conflict CF", type=TextField)
    Screen(alias="miss_scr", name="Missing Screen", fields=["Summary"])
    Screen(alias="conflict_scr", name="Conflict Screen", fields=["Summary"])
    keep = Screen(alias="keep_scr", name="Keep Screen", fields=["Summary"])
    ScreenScheme(alias="miss_ss", name="Missing SS", create=keep, edit=keep, view=keep)
    ScreenScheme(alias="conflict_ss", name="Conflict SS", create=keep, edit=keep, view=keep)
    FieldConfiguration(alias="miss_fc", name="Missing FC")
    FieldConfiguration(alias="conflict_fc", name="Conflict FC")

    derived_screen = Screen(alias="derived_scr", name="Derived Screen", fields=["Summary"])
    derived_ss = ScreenScheme(
        alias="derived_ss", name="Derived SS", create=derived_screen, edit=derived_screen, view=derived_screen
    )
    derived_fc = FieldConfiguration(alias="derived_fc", name="Derived FC")

    class MissType(IssueType):
        __alias__ = "miss_it"
        __screen_scheme__ = derived_ss
        __field_configuration__ = derived_fc

    class ConflictType(IssueType):
        __alias__ = "conflict_it"
        __screen_scheme__ = derived_ss
        __field_configuration__ = derived_fc

    class StampP(Project):
        __key__ = "STM"
        __style__ = "company-managed"
        __issuetypes__: ClassVar[list] = [MissType, ConflictType]

    class GoneIts(Project):
        __key__ = "NOITS"
        __issuetypes__: ClassVar[list] = [MissType]

    Role(alias="miss_role", name="Missing Role")
    Role(alias="conflict_role", name="Conflict Role")
    PermissionScheme(alias="perm_s", name="Perm Stamp", grants={"BROWSE_PROJECTS": [ProjectRole("Administrators")]})
    SecurityScheme(
        alias="sec_s",
        name="Sec Stamp",
        levels=[
            SecurityLevel(id="keep", name="Keep"),
            SecurityLevel(id="gone", name="Gone"),
        ],
    )
    open_status = Status("Open", category="new")
    flow = Workflow(alias="flow_s", name="Flow Stamp", statuses=[open_status], initial=open_status)
    WorkflowScheme(alias="wfs_s", name="WFS Stamp", default=flow, mappings={"conflict_it": flow})
    payload = tmp_path / "stamp_rule.json"
    payload.write_text('{"name": "Stamp Rule"}', encoding="utf-8")
    AutomationRule(alias="rule_s", name="Stamp Rule", payload=payload)

    snap = _empty_snapshot()
    snap.custom_fields["cf-conflict"] = CustomFieldSnapshot(
        id="cf-conflict", name="Conflict CF", type_id=TextField.jira_type_id
    )
    snap.custom_fields["cf-a"] = CustomFieldSnapshot(id="cf-a", name="Dup", type_id=TextField.jira_type_id)
    snap.custom_fields["cf-b"] = CustomFieldSnapshot(id="cf-b", name="Dup", type_id=TextField.jira_type_id)
    snap.issuetypes["it-c"] = IssueTypeSnapshot(id="it-c", name="ConflictType")
    snap.issuetypes["it-d1"] = IssueTypeSnapshot(id="it-d1", name="MissType")
    snap.issuetypes["it-d2"] = IssueTypeSnapshot(id="it-d2", name="MissType")
    snap.screens["scr-c"] = ScreenSnapshot(id="scr-c", name="Conflict Screen")
    snap.screens["scr-d1"] = ScreenSnapshot(id="scr-d1", name="Missing Screen")
    snap.screens["scr-d2"] = ScreenSnapshot(id="scr-d2", name="Missing Screen")
    snap.screen_schemes["ss-c"] = ScreenSchemeSnapshot(id="ss-c", name="Conflict SS")
    snap.screen_schemes["ss-d1"] = ScreenSchemeSnapshot(id="ss-d1", name="Missing SS")
    snap.screen_schemes["ss-d2"] = ScreenSchemeSnapshot(id="ss-d2", name="Missing SS")
    snap.field_configurations["fc-c"] = FieldConfigurationSnapshot(id="fc-c", name="Conflict FC")
    snap.field_configurations["fc-d1"] = FieldConfigurationSnapshot(id="fc-d1", name="Missing FC")
    snap.field_configurations["fc-d2"] = FieldConfigurationSnapshot(id="fc-d2", name="Missing FC")
    snap.issuetype_schemes["its-d1"] = IssueTypeSchemeSnapshot(id="its-d1", name="STM Issue Type Scheme")
    snap.issuetype_schemes["its-d2"] = IssueTypeSchemeSnapshot(id="its-d2", name="STM Issue Type Scheme")
    snap.issuetype_screen_schemes["itss-d1"] = IssueTypeScreenSchemeSnapshot(
        id="itss-d1", name="STM Issue Type Screen Scheme"
    )
    snap.issuetype_screen_schemes["itss-d2"] = IssueTypeScreenSchemeSnapshot(
        id="itss-d2", name="STM Issue Type Screen Scheme"
    )
    snap.field_configuration_schemes["fcs-d1"] = FieldConfigurationSchemeSnapshot(
        id="fcs-d1", name="STM Field Configuration Scheme"
    )
    snap.field_configuration_schemes["fcs-d2"] = FieldConfigurationSchemeSnapshot(
        id="fcs-d2", name="STM Field Configuration Scheme"
    )
    snap.projects["STM"] = ProjectSnapshot(id="p-new", key="STM", name="Stamp", style="classic")
    snap.project_roles = {"Conflict Role": "r-live"}
    snap.permission_schemes["ps-1"] = PermissionSchemeSnapshot(id="ps-1", name="Perm Stamp")
    snap.permission_schemes["ps-dup-a"] = PermissionSchemeSnapshot(id="ps-dup-a", name="Dup Perm")
    snap.permission_schemes["ps-dup-b"] = PermissionSchemeSnapshot(id="ps-dup-b", name="Dup Perm")
    PermissionScheme(alias="dup_perm", name="Dup Perm", grants={"BROWSE_PROJECTS": [ProjectRole("Users")]})
    snap.security_schemes["ss-1"] = SecuritySchemeSnapshot(
        id="ss-1",
        name="Sec Stamp",
        default_security_level_id="lv-1",
        levels=[SecurityLevelSnapshot(id="lv-1", name="Keep", is_default=True)],
    )
    snap.workflows["Flow Stamp"] = WorkflowSnapshot(
        id="wf-1",
        name="Flow Stamp",
        statuses=(WorkflowStatusSnapshot(id="", name="Open"), WorkflowStatusSnapshot(id="st-1", name="Open2")),
    )
    snap.workflow_schemes["wfs-1"] = WorkflowSchemeSnapshot(
        id="wfs-1",
        name="WFS Stamp",
        default_workflow="Flow Stamp",
        mappings={"it-c": "Flow Stamp", "unknown": "Other"},
    )
    snap.automation_rules["rule-1"] = AutomationRuleSnapshot(uuid="rule-1", name="Stamp Rule", state="DISABLED")

    state = StateFile(env="dev", jira_url="x")
    state.custom_fields["conflict_cf"] = CustomFieldMapping(id="cf-old")
    state.issuetypes["conflict_it"] = SimpleMapping(id="it-old")
    state.screens["conflict_scr"] = ScreenMapping(id="scr-old")
    state.screen_schemes["conflict_ss"] = SimpleMapping(id="ss-old")
    state.field_configurations["conflict_fc"] = FieldConfigurationMapping(id="fc-old")
    state.issuetype_schemes["STM_its"] = SimpleMapping(id="its-old")
    state.issuetype_screen_schemes["STM_itss"] = SimpleMapping(id="itss-old")
    state.field_configuration_schemes["STM_fcs"] = SimpleMapping(id="fcs-old")
    state.projects["STM"] = ProjectMapping(id="p-old", style="company-managed", key="STM")
    state.project_roles["conflict_role"] = SimpleMapping(id="r-old")
    state.permission_schemes["perm_s"] = PermissionSchemeMapping(id="ps-old")
    state.security_schemes["sec_s"] = SecuritySchemeMapping(id="ss-old")
    state.workflows["flow_s"] = WorkflowMapping(id="wf-old", name="Flow Stamp")
    state.workflow_schemes["wfs_s"] = WorkflowSchemeMapping(id="wfs-old")
    state.automation_rules["rule_s"] = AutomationRuleMapping(id="rule-old", name="Stamp Rule")

    report = stamp(state, snap)
    unmatched_kinds = {kind for kind, _alias in report.unmatched}
    assert "custom_field" in unmatched_kinds or any(a == "miss_cf" for _k, a in report.unmatched)
    assert ("project_role", "miss_role") in report.unmatched
    skipped_aliases = {alias for _k, alias, _r in report.skipped}
    assert "conflict_cf" in skipped_aliases
    assert "conflict_it" in skipped_aliases
    assert "conflict_scr" in skipped_aliases
    assert "conflict_ss" in skipped_aliases
    assert "conflict_fc" in skipped_aliases
    assert "STM" in skipped_aliases
    assert "conflict_role" in skipped_aliases
    assert "perm_s" in skipped_aliases


def test_stamp_already_mapped_same_id_and_project_backfill_and_unmatched_project():
    class Bug(IssueType):
        __alias__ = "same_it"

    class SameProj(Project):
        __key__ = "SAME"
        __issuetypes__: ClassVar[list] = [Bug]

    class GoneProj(Project):
        __key__ = "GONE"
        __issuetypes__: ClassVar[list] = [Bug]

    CustomField(alias="same_cf", name="Same CF", type=TextField)
    Screen(alias="same_scr", name="Same Screen", fields=["Summary"])
    FieldConfiguration(alias="same_fc", name="Same FC")
    keep = Screen(alias="keep2", name="Keep2", fields=["Summary"])
    ScreenScheme(alias="same_ss", name="Same SS", create=keep, edit=keep, view=keep)
    Role(alias="same_role", name="Same Role")

    snap = _empty_snapshot()
    snap.custom_fields["cf"] = CustomFieldSnapshot(id="cf", name="Same CF", type_id=TextField.jira_type_id)
    snap.issuetypes["it"] = IssueTypeSnapshot(id="it", name="Bug")
    snap.screens["scr"] = ScreenSnapshot(id="scr", name="Same Screen")
    snap.screen_schemes["ss"] = ScreenSchemeSnapshot(id="ss", name="Same SS")
    snap.field_configurations["fc"] = FieldConfigurationSnapshot(id="fc", name="Same FC")
    snap.issuetype_schemes["its"] = IssueTypeSchemeSnapshot(id="its", name="SAME Issue Type Scheme")
    snap.issuetype_schemes["its2"] = IssueTypeSchemeSnapshot(id="its2", name="GONE Issue Type Scheme")
    snap.projects["SAME"] = ProjectSnapshot(id="p-same", key="SAME", name="Same", style="classic")
    snap.project_roles = {"Same Role": "r-same"}

    state = StateFile(env="dev", jira_url="x")
    state.custom_fields["same_cf"] = CustomFieldMapping(id="cf")
    state.issuetypes["same_it"] = SimpleMapping(id="it")
    state.screens["same_scr"] = ScreenMapping(id="scr")
    state.screen_schemes["same_ss"] = SimpleMapping(id="ss")
    state.field_configurations["same_fc"] = FieldConfigurationMapping(id="fc")
    state.issuetype_schemes["SAME_its"] = SimpleMapping(id="its")
    state.issuetype_screen_schemes["SAME_itss"] = SimpleMapping(id="itss-keep")
    state.field_configuration_schemes["SAME_fcs"] = SimpleMapping(id="fcs-keep")
    state.projects["SAME"] = ProjectMapping(id="p-same", style="wrong", key="")
    state.project_roles["same_role"] = SimpleMapping(id="r-same")
    report = stamp(state, snap)
    assert state.projects["SAME"].style == "company-managed"
    assert state.projects["SAME"].key == "SAME"
    assert ("project", "GONE") in report.unmatched
    assert ("issuetype_scheme", "GONE_its", "its2") in report.matched


def test_stamp_named_unmatched_and_same_id_continue(tmp_path):
    PermissionScheme(alias="perm_live", name="Perm Live", grants={"BROWSE_PROJECTS": [ProjectRole("Users")]})
    PermissionScheme(alias="perm_miss", name="Perm Miss", grants={"BROWSE_PROJECTS": [ProjectRole("Users")]})
    SecurityScheme(alias="sec_live", name="Sec Live", levels=[SecurityLevel(name="Public")])
    SecurityScheme(alias="sec_miss", name="Sec Miss", levels=[SecurityLevel(name="Public")])
    open_status = Status("Open", category="new")
    live_flow = Workflow(alias="wf_live", name="WF Live", statuses=[open_status], initial=open_status)
    miss_flow = Workflow(alias="wf_miss", name="WF Miss", statuses=[open_status], initial=open_status)
    WorkflowScheme(alias="wfs_live", name="WFS Live", default=live_flow)
    WorkflowScheme(alias="wfs_miss", name="WFS Miss", default=miss_flow)
    payload = tmp_path / "live.json"
    payload.write_text('{"name": "Live"}', encoding="utf-8")
    live_rule = AutomationRule(alias="rule_live", name="Rule Live", payload=payload)
    miss_rule = AutomationRule(alias="rule_miss", name="Rule Miss", payload=payload)
    AutomationRuleScheme(alias="stamp_rules", rules=[live_rule, miss_rule])

    snap = _empty_snapshot()
    snap.permission_schemes["ps"] = PermissionSchemeSnapshot(
        id="ps",
        name="Perm Live",
        grants=(
            PermissionGrantSnapshot(
                id="g", permission="BROWSE_PROJECTS", holder_type="projectRole", holder_parameter="1"
            ),
        ),
    )
    snap.security_schemes["sc"] = SecuritySchemeSnapshot(
        id="sc",
        name="Sec Live",
        levels=[SecurityLevelSnapshot(id="lv", name="Public", is_default=True)],
    )
    snap.workflows["WF Live"] = WorkflowSnapshot(
        id="wf",
        name="WF Live",
        version_id="v1",
        version_number=3,
        statuses=(WorkflowStatusSnapshot(id="st", name="Open"),),
    )
    snap.workflow_schemes["wfs"] = WorkflowSchemeSnapshot(id="wfs", name="WFS Live", default_workflow="WF Live")
    snap.automation_rules["ru"] = AutomationRuleSnapshot(uuid="ru", name="Rule Live", state="ENABLED")

    state = StateFile(env="dev", jira_url="x")
    state.permission_schemes["perm_live"] = PermissionSchemeMapping(id="ps")
    state.security_schemes["sec_live"] = SecuritySchemeMapping(id="sc")
    state.workflows["wf_live"] = WorkflowMapping(id="wf", name="WF Live")
    state.workflow_schemes["wfs_live"] = WorkflowSchemeMapping(id="wfs")
    state.automation_rules["rule_live"] = AutomationRuleMapping(id="ru", name="Rule Live")
    report = stamp(state, snap)
    unmatched = {(k, a) for k, a in report.unmatched}
    assert ("permission_scheme", "perm_miss") in unmatched
    assert ("security_scheme", "sec_miss") in unmatched
    assert ("workflow", "wf_miss") in unmatched
    assert ("workflow_scheme", "wfs_miss") in unmatched
    assert ("automation_rule", "rule_miss") in unmatched


def test_stamp_fresh_named_matches_fill_workflow_scheme_ids(tmp_path):
    class Bug(IssueType):
        __alias__ = "bug_w"

    class WProj(Project):
        __key__ = "WPR"
        __issuetypes__: ClassVar[list] = [Bug]

    open_status = Status("Open", category="new")
    flow = Workflow(alias="wf_fresh", name="WF Fresh", statuses=[open_status], initial=open_status)
    WorkflowScheme(alias="wfs_fresh", name="WFS Fresh", default=flow, mappings={"bug_w": flow})
    snap = _empty_snapshot()
    snap.issuetypes["55"] = IssueTypeSnapshot(id="55", name="Bug")
    snap.workflows["WF Fresh"] = WorkflowSnapshot(
        id="wf-fresh",
        name="WF Fresh",
        statuses=(WorkflowStatusSnapshot(id="st", name="Open"),),
    )
    snap.workflow_schemes["wfs-fresh"] = WorkflowSchemeSnapshot(
        id="wfs-fresh",
        name="WFS Fresh",
        default_workflow="WF Fresh",
        mappings={"55": "WF Fresh"},
    )
    snap.projects["WPR"] = ProjectSnapshot(id="p-w", key="WPR", name="W", style="classic")
    state = StateFile(env="dev", jira_url="x")
    report = stamp(state, snap)
    assert ("workflow", "wf_fresh", "wf-fresh") in report.matched
    assert ("workflow_scheme", "wfs_fresh", "wfs-fresh") in report.matched
    mapping = state.workflow_schemes["wfs_fresh"]
    assert mapping.mappings["bug_w"] == "wf_fresh"
    assert mapping.workflows["wf_fresh"] == "wf-fresh"
    assert mapping.issue_type_ids["bug_w"] == "55"
    assert WProj.__key__ == "WPR"

    # Record a scheme whose declared workflow/issuetype are not yet in state,
    # and whose live mapping cannot be resolved back to aliases.
    registry.reset()

    class Lonely(IssueType):
        __alias__ = "lonely_it"

    class LProj(Project):
        __key__ = "LNY"
        __issuetypes__: ClassVar[list] = [Lonely]

    open_status = Status("Open", category="new")
    lonely_flow = Workflow(alias="wf_lonely", name="WF Lonely", statuses=[open_status], initial=open_status)
    WorkflowScheme(alias="wfs_lonely", name="WFS Lonely", default=lonely_flow, mappings={"lonely_it": lonely_flow})
    lonely_snap = _empty_snapshot()
    lonely_snap.workflow_schemes["wfs-lonely"] = WorkflowSchemeSnapshot(
        id="wfs-lonely",
        name="WFS Lonely",
        default_workflow="WF Lonely",
        mappings={"999": "Unknown Flow"},
    )
    lonely_state = StateFile(env="dev", jira_url="x")
    stamp(lonely_state, lonely_snap)
    lonely_mapping = lonely_state.workflow_schemes["wfs_lonely"]
    assert lonely_mapping.mappings["lonely_it"] == "wf_lonely"
    assert lonely_mapping.workflows == {}
    assert lonely_mapping.issue_type_ids == {}
    assert LProj.__key__ == "LNY"


def test_stamp_issuetype_ambiguous_and_screen_conflicts_unmatched_schemes():
    class Bug(IssueType):
        __alias__ = "amb_it"

    class P(Project):
        __key__ = "AMB"
        __issuetypes__: ClassVar[list] = [Bug]

    Screen(alias="un_scr", name="Unmatched Screen", fields=["Summary"])
    snap = _empty_snapshot()
    snap.issuetypes["1"] = IssueTypeSnapshot(id="1", name="Bug")
    snap.issuetypes["2"] = IssueTypeSnapshot(id="2", name="Bug")
    state = StateFile(env="dev", jira_url="x")
    report = stamp(state, snap)
    assert any(alias == "amb_it" and "multiple" in reason for _k, alias, reason in report.skipped)
    assert ("screen", "un_scr") in report.unmatched
    assert ("project", "AMB") in report.unmatched
    assert P.__key__ == "AMB"


def test_stamp_derived_schemes_same_id_and_unmatched_itss_fcs():
    class Bug(IssueType):
        __alias__ = "sch_it"
        __screen_scheme__ = ScreenScheme(
            alias="sch_ss",
            name="Sch SS",
            create=Screen(alias="sch_scr", name="Sch Scr", fields=["Summary"]),
            edit=Screen(alias="sch_scr_e", name="Sch Scr E", fields=["Summary"]),
            view=Screen(alias="sch_scr_v", name="Sch Scr V", fields=["Summary"]),
        )
        __field_configuration__ = FieldConfiguration(alias="sch_fc", name="Sch FC")

    class SchProj(Project):
        __key__ = "SCH"
        __issuetypes__: ClassVar[list] = [Bug]

    class MissSch(Project):
        __key__ = "MSH"
        __issuetypes__: ClassVar[list] = [Bug]

    snap = _empty_snapshot()
    snap.issuetype_screen_schemes["itss"] = IssueTypeScreenSchemeSnapshot(
        id="itss", name="SCH Issue Type Screen Scheme"
    )
    snap.field_configuration_schemes["fcs"] = FieldConfigurationSchemeSnapshot(
        id="fcs", name="SCH Field Configuration Scheme"
    )
    snap.issuetype_schemes["its"] = IssueTypeSchemeSnapshot(id="its", name="SCH Issue Type Scheme")
    state = StateFile(env="dev", jira_url="x")
    state.issuetype_screen_schemes["SCH_itss"] = SimpleMapping(id="itss")
    state.field_configuration_schemes["SCH_fcs"] = SimpleMapping(id="fcs")
    state.issuetype_schemes["SCH_its"] = SimpleMapping(id="its")
    report = stamp(state, snap)
    assert ("issuetype_screen_scheme", "MSH_itss") in report.unmatched
    assert ("field_configuration_scheme", "MSH_fcs") in report.unmatched
    assert ("issuetype_scheme", "MSH_its") in report.unmatched
    assert SchProj.__key__ == "SCH"
    assert MissSch.__key__ == "MSH"

    state.issuetype_schemes["SCH_its"] = SimpleMapping(id="its-old")
    state.issuetype_screen_schemes["SCH_itss"] = SimpleMapping(id="itss-old")
    state.field_configuration_schemes["SCH_fcs"] = SimpleMapping(id="fcs-old")
    skipped = stamp(state, snap)
    skipped_aliases = {alias for _k, alias, _r in skipped.skipped}
    assert "SCH_its" in skipped_aliases
    assert "SCH_itss" in skipped_aliases
    assert "SCH_fcs" in skipped_aliases

    fresh = StateFile(env="dev", jira_url="x")
    matched = stamp(fresh, snap)
    assert ("field_configuration_scheme", "SCH_fcs", "fcs") in matched.matched
    assert ("issuetype_screen_scheme", "SCH_itss", "itss") in matched.matched


def test_stamp_security_scheme_skips_missing_level_and_records_default():
    SecurityScheme(
        alias="sec_fresh",
        name="Sec Fresh",
        levels=[
            SecurityLevel(id="keep", name="Keep", is_default=True),
            SecurityLevel(id="other", name="Other"),
            SecurityLevel(id="gone", name="Gone"),
        ],
        default_level="keep",
    )
    snap = _empty_snapshot()
    snap.security_schemes["sc"] = SecuritySchemeSnapshot(
        id="sc",
        name="Sec Fresh",
        default_security_level_id="lv-keep",
        levels=[
            SecurityLevelSnapshot(id="lv-keep", name="Keep", is_default=True),
            SecurityLevelSnapshot(id="lv-other", name="Other", is_default=False),
        ],
    )
    state = StateFile(env="dev", jira_url="x")
    report = stamp(state, snap)
    assert ("security_scheme", "sec_fresh", "sc") in report.matched
    mapping = state.security_schemes["sec_fresh"]
    assert mapping.level_ids == {"keep": "lv-keep", "other": "lv-other"}
    assert mapping.default_level_id == "lv-keep"
