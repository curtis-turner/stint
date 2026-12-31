"""Offline coverage for remaining schema-declaration branches.

Registry is isolated per test. IssueType/Project classes keep eager
annotations (no ``from __future__ import annotations``) so Annotated
metadata can name local or module-level CustomField objects.
"""

import sys
import typing
from types import NoneType
from typing import Annotated, Any, ClassVar, Literal

import pytest

from stint import (
    CustomField,
    Group,
    IssueType,
    Project,
    ProjectRole,
    User,
)
from stint.exceptions import ConfigurationError, RegistryError
from stint.fields import CascadingSelectField, LabelsField, NumberField, TextField
from stint.registry import registry
from stint.schema.automation import (
    AutomationRule,
    AutomationRuleScheme,
    ControlFieldGuard,
    _custom_field_restore,
    _ref_spec,
    _resolve_payload,
    build_guard_payload,
    guard_restore_value,
    normalized_rule_payload,
)
from stint.schema.field_config import FieldConfiguration
from stint.schema.issuetype import (
    _extract_literal_values,
    _parse_cascading_member,
    _strip_outer_none,
    _validate_cascading_annotation,
)
from stint.schema.permissions import (
    ApplicationRole,
    Assignee,
    PermissionScheme,
    ProjectLead,
    Reporter,
    holder_jira_type,
    holder_parameter,
)
from stint.schema.roles import Role
from stint.schema.screen import Screen, ScreenScheme
from stint.schema.security import SecurityLevel, SecurityLevelMember, SecurityScheme, _resolve_level_designation
from stint.schema.workflows import Permission, Status, Transition, Workflow, WorkflowScheme


@pytest.fixture(autouse=True)
def _unload_example_modules():
    sys.modules.pop("examples.company_managed.platform_schema", None)
    yield
    sys.modules.pop("examples.company_managed.platform_schema", None)


# ── IssueType helpers ────────────────────────────────────────────────
def test_issuetype_forward_ref_shadow_message():
    from typing import ForwardRef

    cf = CustomField(alias="fwd_cov", name="Fwd", type=TextField)

    class FwdIT(IssueType):
        __alias__ = "fwd_cov_it"
        note: Annotated[str | None, cf] = None

    FwdIT.model_fields["note"].metadata.append(ForwardRef("note"))
    from stint.schema.issuetype import _extract_and_validate_custom_fields

    with pytest.raises(ConfigurationError, match="collides with"):
        _extract_and_validate_custom_fields(FwdIT)


def test_cascading_annotation_helpers_cover_reject_paths(monkeypatch):
    cf = CustomField(
        alias="casc_ann",
        name="Casc",
        type=CascadingSelectField,
        options=["USA"],
        child_options={"USA": ["NY"]},
    )
    sentinel = object()
    real_origin = typing.get_origin
    real_args = typing.get_args

    def _origin(annotation):
        if annotation is sentinel:
            return typing.Union
        return real_origin(annotation)

    def _args(annotation):
        if annotation is sentinel:
            return (NoneType, type(None))
        return real_args(annotation)

    monkeypatch.setattr(typing, "get_origin", _origin)
    monkeypatch.setattr(typing, "get_args", _args)
    assert _strip_outer_none(sentinel) is None
    with pytest.raises(ConfigurationError, match="not a union"):
        _validate_cascading_annotation("C", "loc", sentinel, cf)
    monkeypatch.undo()
    assert _strip_outer_none(None) is None
    assert _strip_outer_none(NoneType) is NoneType
    stripped = _strip_outer_none(Annotated[tuple[Literal["USA"], Literal["NY"]] | None, "meta"])
    assert stripped is not None
    nested = _strip_outer_none(tuple[Literal["USA"], Literal["NY"]] | tuple[Literal["USA"], None] | None)
    assert nested is not None
    only_one = _strip_outer_none(tuple[Literal["USA"], Literal["NY"]] | None)
    assert typing.get_origin(only_one) is tuple
    assert _parse_cascading_member(str) is None
    assert _parse_cascading_member(tuple[Literal["USA"]]) is None
    assert _parse_cascading_member(tuple[Literal[1], Literal["NY"]]) is None
    assert _parse_cascading_member(tuple[Literal["USA"], int]) is None
    assert _parse_cascading_member(tuple[Literal["USA"], Literal[1]]) is None
    assert _parse_cascading_member(tuple[Literal["USA"], Literal["NY"] | int]) is None
    with pytest.raises(ConfigurationError, match="does not match"):
        _validate_cascading_annotation("C", "loc", tuple[Literal["USA"], str], cf)
    assert _extract_literal_values(Literal["a"] | Literal["b"]) is None
    assert _extract_literal_values(list[Literal["a"], Literal["b"]]) is None  # ty: ignore[invalid-type-arguments]
    assert _extract_literal_values(int) is None


def test_cascading_parent_only_and_orphan_children():
    cf = CustomField(
        alias="casc_ann2",
        name="Casc2",
        type=CascadingSelectField,
        options=["USA", "CA"],
        child_options={"USA": ["NY"]},
    )
    ok = tuple[Literal["USA"], Literal["NY"]] | tuple[Literal["CA"], None]
    _validate_cascading_annotation("C", "loc", ok, cf)
    with pytest.raises(ConfigurationError, match="parent Literal"):
        _validate_cascading_annotation("C", "loc", tuple[Literal["MX"], None], cf)
    with pytest.raises(ConfigurationError, match="child Literal"):
        _validate_cascading_annotation(
            "C",
            "loc",
            tuple[Literal["USA"], Literal["ZZ"]] | tuple[Literal["CA"], None],
            cf,
        )


# ── Project validation leftovers ─────────────────────────────────────
class _Bug(IssueType):
    __alias__ = "bug_schema_cov"
    summary: str | None = None


def test_project_rejects_empty_issuetypes_and_bad_role_names():
    with pytest.raises(ConfigurationError, match="missing __issuetypes__"):

        class Empty(Project):
            __key__ = "EMP"
            __issuetypes__: ClassVar[list] = []

    with pytest.raises(ConfigurationError, match="invalid role name"):

        class BadRole(Project):
            __key__ = "BR"
            __issuetypes__: ClassVar[list] = [_Bug]
            __roles__: ClassVar[dict[str, list[Any]] | None] = {"": [User("a@b.c")]}


def test_team_managed_project_rejects_security_and_other_schemes():
    scheme = SecurityScheme(alias="sec_cov", levels=[SecurityLevel(name="L")])
    with pytest.raises(ConfigurationError, match="SecurityScheme"):

        class TmpSec(Project):
            __key__ = "TS"
            __style__ = "team-managed"
            __issuetypes__: ClassVar[list] = [_Bug]
            __security_scheme__ = scheme

    with pytest.raises(ConfigurationError, match="no alias"):

        class BlankSec(Project):
            __key__ = "BS"
            __issuetypes__: ClassVar[list] = [_Bug]
            __security_scheme__ = type("S", (), {"alias": ""})()

    perm = PermissionScheme(alias="perm_cov", grants={"BROWSE_PROJECTS": [ProjectRole("Admins")]})
    with pytest.raises(ConfigurationError, match="PermissionScheme"):

        class TmpPerm(Project):
            __key__ = "TP"
            __style__ = "team-managed"
            __issuetypes__: ClassVar[list] = [_Bug]
            __permission_scheme__ = perm

    with pytest.raises(ConfigurationError, match="no alias"):

        class BlankPerm(Project):
            __key__ = "BP"
            __issuetypes__: ClassVar[list] = [_Bug]
            __permission_scheme__ = type("P", (), {"alias": ""})()

    from stint.schema.notifications import CurrentAssignee, NotificationScheme

    notes = NotificationScheme(alias="note_cov", events={"IssueCreated": [CurrentAssignee()]})
    with pytest.raises(ConfigurationError, match="NotificationScheme"):

        class TmpNote(Project):
            __key__ = "TN"
            __style__ = "team-managed"
            __issuetypes__: ClassVar[list] = [_Bug]
            __notification_scheme__ = notes

    with pytest.raises(ConfigurationError, match="no alias"):

        class BlankNote(Project):
            __key__ = "BN"
            __issuetypes__: ClassVar[list] = [_Bug]
            __notification_scheme__ = type("N", (), {"alias": ""})()

    wf = Workflow(alias="wf_cov", statuses=[Status(name="Open")], initial=Status(name="Open"))
    wfs = WorkflowScheme(alias="wfs_cov", default=wf)
    with pytest.raises(ConfigurationError, match="WorkflowScheme"):

        class TmpWf(Project):
            __key__ = "TW"
            __style__ = "team-managed"
            __issuetypes__: ClassVar[list] = [_Bug]
            __workflow_scheme__ = wfs

    with pytest.raises(ConfigurationError, match="no alias"):

        class BlankWf(Project):
            __key__ = "BW"
            __issuetypes__: ClassVar[list] = [_Bug]
            __workflow_scheme__ = type("W", (), {"alias": "", "mappings": {}})()

    mapped = WorkflowScheme(alias="wfs_map", default=wf, mappings={"other": wf})
    with pytest.raises(ConfigurationError, match="mapping key"):

        class MapWf(Project):
            __key__ = "MW"
            __issuetypes__: ClassVar[list] = [_Bug]
            __workflow_scheme__ = mapped


def test_project_automation_scheme_guards():
    with pytest.raises(ConfigurationError, match="no alias"):

        class BlankAuto(Project):
            __key__ = "BA"
            __issuetypes__: ClassVar[list] = [_Bug]
            __automation_rule_scheme__ = type("A", (), {"alias": "", "rules": []})()

    guard = ControlFieldGuard(alias="g_tmp", allowed_writers=[User("svc@example.com")])
    scheme = AutomationRuleScheme(alias="ars_tmp", rules=[guard])
    with pytest.raises(ConfigurationError, match="fields="):

        class TmpGuard(Project):
            __key__ = "TG"
            __style__ = "team-managed"
            __issuetypes__: ClassVar[list] = [_Bug]
            __automation_rule_scheme__ = scheme

    registry.reset()
    role_guard = ControlFieldGuard(
        alias="g_role",
        fields=["summary"],
        allowed_writers=[ProjectRole("Admins")],
    )
    role_scheme = AutomationRuleScheme(alias="ars_role", rules=[role_guard])
    with pytest.raises(ConfigurationError, match="ProjectRole"):

        class TmpRole(Project):
            __key__ = "TR"
            __style__ = "team-managed"
            __issuetypes__: ClassVar[list] = [_Bug]
            __automation_rule_scheme__ = role_scheme


def test_tmp_project_skips_non_guard_automation_rules(tmp_path):
    payload = tmp_path / "rule.json"
    payload.write_text("{}")
    rule = AutomationRule(alias="notify_tmp", payload=payload)
    guard = ControlFieldGuard(
        alias="g_ok",
        fields=["summary"],
        allowed_writers=[User("svc@example.com")],
    )
    scheme = AutomationRuleScheme(alias="ars_mix", rules=[rule, guard])

    class TmpMix(Project):
        __key__ = "TMIX"
        __style__ = "team-managed"
        __issuetypes__: ClassVar[list] = [_Bug]
        __automation_rule_scheme__ = scheme

    assert TmpMix.__key__ == "TMIX"


def test_field_configuration_and_screens_require_alias_and_name():
    with pytest.raises(ValueError, match="alias"):
        FieldConfiguration(alias="", name="N")
    with pytest.raises(ValueError, match="name"):
        FieldConfiguration(alias="fc", name="")
    fc = FieldConfiguration(alias="fc", name="N")
    assert registry.field_configurations["fc"] is fc

    with pytest.raises(ValueError, match="alias"):
        Screen(alias="", name="S")
    with pytest.raises(ValueError, match="name"):
        Screen(alias="s", name="")
    screen = Screen(alias="s", name="S")
    with pytest.raises(ValueError, match="alias"):
        ScreenScheme(alias="", name="SS", create=screen, edit=screen, view=screen)
    with pytest.raises(ValueError, match="name"):
        ScreenScheme(alias="ss", name="", create=screen, edit=screen, view=screen)


def test_role_user_group_validation_and_name_default():
    with pytest.raises(ValueError, match="User"):
        User("  ")
    assert User("acc").is_email is False
    assert User("a@b.c").is_email is True
    with pytest.raises(ValueError, match="Group"):
        Group(" ")
    with pytest.raises(RegistryError, match="alias"):
        Role(alias="  ")
    with pytest.raises(RegistryError, match="non-empty name"):
        Role(alias="keepers", name="   ")
    role = Role(alias="keepers")
    assert role.name == "keepers"
    assert registry.roles["keepers"] is role


# ── permissions / security / workflows ───────────────────────────────
def test_permission_holders_and_scheme_errors():
    with pytest.raises(ValueError, match="ProjectRole"):
        ProjectRole(" ")
    holders = [
        ProjectRole("Admins"),
        Group("staff"),
        User("a@b.c"),
        ApplicationRole("jira-software"),
        Reporter(),
        Assignee(),
        ProjectLead(),
    ]
    assert [holder_jira_type(h) for h in holders] == [
        "projectRole",
        "group",
        "user",
        "applicationRole",
        "reporter",
        "assignee",
        "projectLead",
    ]
    assert holder_parameter(ApplicationRole("jira-software")) == "jira-software"
    assert holder_parameter(Reporter()) == ""
    with pytest.raises(RegistryError, match="Unsupported"):
        holder_jira_type(object())  # ty: ignore[invalid-argument-type]
    with pytest.raises(RegistryError, match="Unsupported"):
        holder_parameter(object())  # ty: ignore[invalid-argument-type]
    with pytest.raises(RegistryError, match="non-empty alias"):
        PermissionScheme(alias="")
    scheme = PermissionScheme(alias="ps_name")
    assert scheme.name == "ps_name"
    with pytest.raises(RegistryError, match="copy_from"):
        PermissionScheme(alias="ps_copy", copy_from="  ")
    with pytest.raises(RegistryError, match="unknown permission"):
        PermissionScheme(alias="ps_bad", grants={"NOT_A_PERM": [Reporter()]})
    with pytest.raises(RegistryError, match="empty holder"):
        PermissionScheme(alias="ps_empty", grants={"BROWSE_PROJECTS": []})
    with pytest.raises(RegistryError, match="no value"):
        PermissionScheme(alias="ps_noval", grants={"BROWSE_PROJECTS": [ApplicationRole()]})


def test_security_scheme_validation_and_level_lookup():
    level = SecurityLevel(name="Internal")
    assert level.id == "Internal"
    with pytest.raises(RegistryError, match="non-empty alias"):
        SecurityScheme(alias="")
    with pytest.raises(RegistryError, match="no name"):
        SecurityScheme(alias="sec", levels=[SecurityLevel(id="x")])
    with pytest.raises(RegistryError, match="duplicate level"):
        SecurityScheme(
            alias="sec",
            levels=[SecurityLevel(id="a", name="A"), SecurityLevel(id="a", name="B")],
        )
    member = SecurityLevelMember(type="group", name="staff")
    with pytest.raises(RegistryError, match="twice"):
        SecurityScheme(
            alias="sec",
            levels=[SecurityLevel(name="A", members=[member, SecurityLevelMember(type="group", name="staff")])],
        )
    with pytest.raises(RegistryError, match="empty key"):
        SecurityScheme(
            alias="sec",
            levels=[SecurityLevel(name="A")],
            level_replacements={"  ": "A"},
        )
    with pytest.raises(RegistryError, match="still in the scheme"):
        SecurityScheme(
            alias="sec",
            levels=[SecurityLevel(name="A")],
            level_replacements={"A": "A"},
        )
    with pytest.raises(RegistryError, match="matches no remaining"):
        SecurityScheme(
            alias="sec",
            levels=[SecurityLevel(name="A")],
            level_replacements={"Gone": "Missing"},
        )
    scheme = SecurityScheme(
        alias="sec_ok",
        levels=[SecurityLevel(id="keep", name="Keep")],
        level_replacements={"Gone": "keep"},
        default_level="KEEP",
    )
    assert scheme.level_replacements["Gone"] == "keep"
    with pytest.raises(RegistryError, match="default_level"):
        SecurityScheme(alias="sec_def", levels=[SecurityLevel(name="A")], default_level="nope")
    levels = [SecurityLevel(id="Id", name="Name")]
    assert _resolve_level_designation("id", levels).id == "Id"
    assert _resolve_level_designation("Name", levels).name == "Name"
    assert _resolve_level_designation("name", levels).name == "Name"
    assert _resolve_level_designation("missing", levels) is None
    idless = SecurityLevel(name="Only")
    idless.id = ""
    assert _resolve_level_designation("only", [idless]).name == "Only"


def test_workflow_declaration_errors():
    with pytest.raises(ValueError, match="Permission"):
        Permission(" ")
    with pytest.raises(RegistryError, match="Status"):
        Status(name=" ")
    with pytest.raises(RegistryError, match="Transition"):
        Transition(name=" ")
    with pytest.raises(RegistryError, match="non-empty alias"):
        Workflow(alias="")
    with pytest.raises(RegistryError, match="at least one status"):
        Workflow(alias="w", initial=Status(name="Open"))
    open_status = Status(name="Open")
    with pytest.raises(RegistryError, match="initial status is required"):
        Workflow(alias="w", statuses=[open_status])
    named = Workflow(alias="w_named", statuses=[open_status], initial=open_status)
    assert named.name == "w_named"
    with pytest.raises(RegistryError, match="not one of the declared"):
        Workflow(alias="w", statuses=[open_status], initial=Status(name="Other"))
    with pytest.raises(RegistryError, match="duplicate status"):
        Workflow(
            alias="w",
            statuses=[Status(name="Open"), Status(name="Open")],
            initial=open_status,
        )
    with pytest.raises(RegistryError, match="source status"):
        Workflow(
            alias="w",
            statuses=[open_status],
            initial=open_status,
            transitions=[Transition(name="Go", from_=["Nope"], to="Open")],
        )
    with pytest.raises(RegistryError, match="target status is required"):
        Workflow(
            alias="w",
            statuses=[open_status],
            initial=open_status,
            transitions=[Transition(name="Go", from_=["Open"], to="")],
        )
    with pytest.raises(RegistryError, match="target status"):
        Workflow(
            alias="w",
            statuses=[open_status],
            initial=open_status,
            transitions=[Transition(name="Go", from_=["Open"], to="Nope")],
        )
    done = Status(name="Done")
    with pytest.raises(RegistryError, match="duplicate transition"):
        Workflow(
            alias="w",
            statuses=[open_status, done],
            initial=open_status,
            transitions=[
                Transition(name="Go", from_=[open_status], to=done),
                Transition(name="Go", from_=["Open"], to="Done"),
            ],
        )
    with pytest.raises(RegistryError, match="not a declared status"):
        Workflow(
            alias="w",
            statuses=[open_status],
            initial=open_status,
            status_properties={"Nope": {"k": "v"}},
        )
    with pytest.raises(RegistryError, match="must be a dict"):
        Workflow(
            alias="w",
            statuses=[open_status],
            initial=open_status,
            status_properties={"Open": "nope"},  # ty: ignore[invalid-argument-type]
        )
    with pytest.raises(RegistryError, match="empty property key"):
        Workflow(
            alias="w",
            statuses=[open_status],
            initial=open_status,
            status_properties={"Open": {"  ": "v"}},
        )
    with pytest.raises(RegistryError, match="must be a string"):
        Workflow(
            alias="w",
            statuses=[open_status],
            initial=open_status,
            status_properties={"Open": {"k": 1}},  # ty: ignore[invalid-argument-type]
        )
    with pytest.raises(RegistryError, match="non-empty alias"):
        WorkflowScheme(alias="", default=named)
    scheme = WorkflowScheme(alias="wfs_named", default=named)
    assert scheme.name == "wfs_named"
    with pytest.raises(RegistryError, match="default workflow"):
        WorkflowScheme(alias="wfs_none")
    with pytest.raises(RegistryError, match="must be a Workflow"):
        WorkflowScheme(alias="wfs_bad", default=named, mappings={"bug": "nope"})  # ty: ignore[invalid-argument-type]


# ── automation leftovers ─────────────────────────────────────────────
def test_normalized_rule_payload_covers_canonical_edges():
    payload = {
        "trigger": {"component": "TRIGGER", "id": "t1", "eventFilters": ["x"]},
        "components": "not-a-list",
        "extra": [
            {"schemaVersion": 1, "criteria": [{"type": "ID", "value": "a"}], "children": None, "conditions": None}
        ],
    }
    out = normalized_rule_payload(payload, is_guard=False)
    assert "components" in out
    payload2 = {
        "components": [
            {
                "component": "ACTION",
                "id": "c1",
                "parentId": "c0",
                "conditionParentId": None,
                "children": None,
                "conditions": None,
            }
        ]
    }
    canon = normalized_rule_payload(payload2, is_guard=True)
    assert canon["components"][0]["children"] == []


def test_automation_ref_payload_and_guard_helpers(tmp_path, monkeypatch):
    assert _ref_spec("priority") == ("system", "priority")
    missing = tmp_path / "nope.json"
    assert _resolve_payload(missing, alias="r") == missing
    bad = tmp_path / "bad.json"
    bad.write_text("{")
    with pytest.raises(Exception, match="not valid JSON"):
        AutomationRule(alias="badjson", payload=bad)
    with pytest.raises(RegistryError, match="payload path is required"):
        AutomationRule(alias="nopayload")
    with pytest.raises(RegistryError, match="not both"):
        AutomationRule(alias="both", payload=bad, trigger=object(), components=[object()])
    with pytest.raises(RegistryError, match="non-empty"):
        AutomationRule(alias="refs", payload=bad, refs={"  ": "priority"})
    with pytest.raises(RegistryError, match="non-empty alias"):
        ControlFieldGuard(alias="", allowed_writers=[User("a@b.c")])
    with pytest.raises(RegistryError, match="User, Group, or ProjectRole"):
        ControlFieldGuard(alias="g", allowed_writers=["summary"])  # type: ignore[list-item]
    with pytest.raises(RegistryError, match="unknown guard restore kind"):
        guard_restore_value("labels")
    labels = CustomField(alias="labs", name="Labs", type=LabelsField)
    with pytest.raises(RegistryError, match="advancedFields"):
        _custom_field_restore(labels)
    guard = ControlFieldGuard(
        alias="g_fields",
        fields=[CustomField(alias="n", name="N", type=NumberField)],
        allowed_writers=[User("a@b.c")],
    )
    assert guard.field_refs() == ["n"]
    with pytest.raises(RegistryError, match="non-empty alias"):
        AutomationRuleScheme(alias="")
    scheme = AutomationRuleScheme(alias="ars_named")
    assert scheme.name == "ars_named"

    # Comment-only skip of the edit action is unreachable for real guards:
    # on_violation must include revert, and labels set advancedFields.
    # Building a normal payload still exercises the operations branch.
    payload = build_guard_payload(guard, list(guard.fields or []))
    assert payload["components"]


def test_resolve_payload_finds_file_beside_declaring_module(tmp_path, monkeypatch):
    module_dir = tmp_path / "schema_mod"
    module_dir.mkdir()
    payload = module_dir / "rule.json"
    payload.write_text("{}")
    fake = type(sys)("schema_mod_cov")
    fake.__file__ = str(module_dir / "schema.py")
    monkeypatch.setitem(sys.modules, "schema_mod_cov", fake)
    monkeypatch.setattr("stint.schema.automation._declaring_module", lambda: "schema_mod_cov")
    monkeypatch.chdir(tmp_path)
    resolved = _resolve_payload("rule.json", alias="r")
    assert resolved == payload
    missing_rel = _resolve_payload("no_such_rule_cov.json", alias="r")
    assert missing_rel == type(payload)("no_such_rule_cov.json")
    monkeypatch.setattr("stint.schema.automation._declaring_module", lambda: "")
    assert _resolve_payload("no_such_rule_cov.json", alias="r") == type(payload)("no_such_rule_cov.json")
    bare = type(sys)("schema_mod_nofile")
    monkeypatch.setitem(sys.modules, "schema_mod_nofile", bare)
    monkeypatch.setattr("stint.schema.automation._declaring_module", lambda: "schema_mod_nofile")
    assert _resolve_payload("no_such_rule_cov.json", alias="r") == type(payload)("no_such_rule_cov.json")
