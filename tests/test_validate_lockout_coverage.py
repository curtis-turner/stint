"""Offline branch coverage for ``stint.validate`` and ``stint.lockout``.

Registry problems are induced by mutating declarations after construction,
which is how a schema can still be inconsistent after import. Lockout
helpers are pure functions over holder data.
"""

from __future__ import annotations

from typing import Any, ClassVar

import pytest

from stint import CustomField, IssueType, Project, Screen, ScreenScheme, SelectField, registry
from stint.exceptions import ConfigurationError
from stint.lockout import (
    account_can_transition,
    account_sees_security_level,
    holder_grants_permission,
    lost_transitions,
    missing_permissions,
    restrict_rule_parameters,
)
from stint.schema.automation import AutomationRuleScheme, ControlFieldGuard
from stint.schema.field_config import FieldConfiguration
from stint.schema.permissions import PermissionScheme, ProjectRole
from stint.schema.roles import Group, Role, User
from stint.schema.security import SecurityLevel, SecurityScheme
from stint.schema.workflows import Status, Transition, Workflow, WorkflowScheme
from stint.validate import validate, validate_or_raise


def _cmp_bits(prefix: str, field: CustomField) -> tuple[ScreenScheme, FieldConfiguration]:
    create = Screen(alias=f"{prefix}_c", name="C", fields=["Summary", field])
    edit = Screen(alias=f"{prefix}_e", name="E", fields=["Summary", field])
    view = Screen(alias=f"{prefix}_v", name="V", fields=["Summary", field])
    scheme = ScreenScheme(alias=f"{prefix}_ss", name="SS", create=create, edit=edit, view=view)
    fc = FieldConfiguration(alias=f"{prefix}_fc", name="FC", required=["Summary"])
    return scheme, fc


# ── validate() remainder ─────────────────────────────────────────────
def test_validate_unregistered_issuetype_screens_schemes_and_hints():
    sev = CustomField(alias="sev_v", name="Sev", type=SelectField, options=["A"])
    scheme, fc = _cmp_bits("v1", sev)

    class Thing(IssueType):
        __alias__ = "thing_v"
        __screen_scheme__ = scheme
        __field_configuration__ = fc
        summary: str

    sec = SecurityScheme(alias="sec_v", name="Sec", levels=[SecurityLevel(name="Public")], project="OTHER")
    perms = PermissionScheme(
        alias="perm_v",
        name="Perm",
        grants={"BROWSE_PROJECTS": [ProjectRole("GhostRole")]},
        project="OTHER",
    )

    class Proj(Project):
        __key__ = "VAL"
        __lead__ = "x"
        __issuetypes__: ClassVar[list] = [Thing]
        __roles__: ClassVar[dict[str, list[Any]] | None] = {"Administrators": [User("svc@example.com")]}
        __security_scheme__ = sec
        __permission_scheme__ = perms

    registry.issuetypes.pop("thing_v")
    problems = validate()
    assert any("issuetype" in p and "not registered" in p for p in problems)
    registry.register_issuetype(Thing)

    registry.screens.pop("v1_c")
    problems = validate()
    assert any("ScreenScheme" in p and "v1_c" in p for p in problems)

    registry.screen_schemes.pop("v1_ss")
    problems = validate()
    assert any("ScreenScheme 'v1_ss'" in p and "not registered" in p for p in problems)

    registry.field_configurations.pop("v1_fc")
    problems = validate()
    assert any("FieldConfiguration 'v1_fc'" in p for p in problems)

    registry.security_schemes.pop("sec_v")
    problems = validate()
    assert any("SecurityScheme 'sec_v'" in p and "not registered" in p for p in problems)
    registry.security_schemes["sec_v"] = sec
    problems = validate()
    assert any("SecurityScheme 'sec_v'" in p and "'OTHER'" in p for p in problems)

    registry.permission_schemes.pop("perm_v")
    problems = validate()
    assert any("PermissionScheme 'perm_v'" in p and "not registered" in p for p in problems)
    registry.permission_schemes["perm_v"] = perms
    problems = validate()
    assert any("PermissionScheme 'perm_v'" in p and "'OTHER'" in p for p in problems)
    assert any("ProjectRole 'GhostRole'" in p for p in problems)

    perms.grants["NOT_A_REAL_PERMISSION"] = [User("svc@example.com")]
    problems = validate()
    assert any("unknown permission key" in p for p in problems)


def test_validate_workflow_restrict_and_automation_guard_problems():
    open_s = Status(name="Open", category="new")
    done_s = Status(name="Done", category="done")
    wf = Workflow(
        alias="wf_val",
        statuses=[open_s, done_s],
        initial=open_s,
        transitions=[
            Transition(name="Close", from_=["Open"], to="Done", restrict_to=[Group("ops")]),
            Transition(
                name="Reopen",
                from_=["Done"],
                to="Open",
                restrict_to=[ProjectRole("GhostRole")],
            ),
            Transition(
                name="Hold",
                from_=["Open"],
                to="Open",
                restrict_to=[ProjectRole("Administrators")],
            ),
        ],
    )
    ws = WorkflowScheme(alias="ws_val", default=wf)

    class Task(IssueType):
        __alias__ = "task_val"
        summary: str

    class Proj(Project):
        __key__ = "VAL2"
        __lead__ = "x"
        __issuetypes__: ClassVar[list] = [Task]
        __roles__: ClassVar[dict[str, list[Any]] | None] = {"Administrators": [User("svc@example.com")]}
        __workflow_scheme__ = ws

    problems = validate()
    assert any("GhostRole" in p and "restricts to" in p for p in problems)
    assert not any("Administrators" in p and "restricts to" in p for p in problems)

    guard = ControlFieldGuard(
        alias="g_val",
        name="Guard",
        fields=["Summary"],
        allowed_writers=[ProjectRole("GhostRole")],
        comment="reverted {field}",
    )
    derived = ControlFieldGuard(
        alias="g_derived",
        name="Derived",
        fields=None,
        allowed_writers=[User("svc@example.com")],
    )
    dangling = CustomField(alias="gone_field", name="Gone", type=SelectField, options=["A"])
    off = ControlFieldGuard(
        alias="g_off",
        name="Off",
        fields=[dangling, "Description"],
        allowed_writers=[User("svc@example.com")],
    )
    scheme = AutomationRuleScheme(
        alias="ars_val",
        name="ARS",
        rules=[guard, derived, off],
        project="NOT_A_PROJECT",
    )

    class Guarded(IssueType):
        __alias__ = "guarded"
        summary: str
        # no screen scheme: edit_screens stays empty, missing_on is empty

    class Bound(Project):
        __key__ = "VAL3"
        __lead__ = "x"
        __issuetypes__: ClassVar[list] = [Guarded]
        __roles__: ClassVar[dict[str, list[Any]] | None] = {"Administrators": [User("svc@example.com")]}
        __automation_rule_scheme__ = scheme

    registry.automation_rules.pop("g_val")
    problems = validate()
    assert any("references rule 'g_val'" in p for p in problems)
    registry.automation_rules["g_val"] = guard

    registry.custom_fields.pop("gone_field")
    problems = validate()
    assert any("NOT_A_PROJECT" in p for p in problems)
    assert any("ControlFieldGuard 'g_val'" in p and "GhostRole" in p for p in problems)
    assert any("derives its fields" in p for p in problems)
    assert any("gone_field" in p and "not registered" in p for p in problems)

    Role(alias="reviewers", name="Reviewers")
    perms_ok = PermissionScheme(
        alias="perm_role",
        name="Perm Role",
        grants={"BROWSE_PROJECTS": [ProjectRole("Reviewers")]},
    )

    class RoleDeclared(Project):
        __key__ = "VALR"
        __lead__ = "x"
        __issuetypes__: ClassVar[list] = [Task]
        __roles__: ClassVar[dict[str, list[Any]] | None] = {"Administrators": [User("svc@example.com")]}
        __permission_scheme__ = perms_ok

    problems = validate()
    assert not any("ProjectRole 'Reviewers'" in p for p in problems)

    guard.comment = "{not_a_placeholder}"
    guard.on_violation = ["revert", "comment"]
    problems = validate()
    assert any("unknown placeholder" in p or "not_a_placeholder" in p for p in problems)

    # Guard field present on one issuetype's Edit screen and missing on another.
    sev = CustomField(alias="sev_edit", name="SevEdit", type=SelectField, options=["A"])
    on = Screen(alias="on_e", name="On", fields=["Summary", sev])
    off_screen = Screen(alias="off_e", name="Off", fields=["Summary"])
    view = Screen(alias="ed_v", name="V", fields=["Summary", sev])
    ss_on = ScreenScheme(alias="ss_on", name="On", create=view, edit=on, view=view)
    ss_off = ScreenScheme(alias="ss_off", name="Off", create=view, edit=off_screen, view=view)

    class WithField(IssueType):
        __alias__ = "with_field"
        __screen_scheme__ = ss_on
        summary: str

    class WithoutField(IssueType):
        __alias__ = "without_field"
        __screen_scheme__ = ss_off
        summary: str

    edit_guard = ControlFieldGuard(
        alias="g_edit",
        name="Edit guard",
        fields=[sev],
        allowed_writers=[User("svc@example.com")],
    )
    edit_scheme = AutomationRuleScheme(alias="ars_edit", name="Edit ARS", rules=[edit_guard])

    class EditProj(Project):
        __key__ = "VAL4"
        __lead__ = "x"
        __issuetypes__: ClassVar[list] = [WithField, WithoutField]
        __automation_rule_scheme__ = edit_scheme

    problems = validate()
    assert any("g_edit" in p and "without_field" in p for p in problems)

    class NoGuards(Project):
        __key__ = "VAL5"
        __lead__ = "x"
        __issuetypes__: ClassVar[list] = [Task]
        __automation_rule_scheme__ = AutomationRuleScheme(alias="ars_plain", name="Plain", rules=[])

    validate()  # scheme with no guards continues


def test_validate_or_raise_both_paths():
    validate_or_raise()
    sev = CustomField(alias="sev_raise", name="Sev", type=SelectField, options=["A"])
    Screen(alias="scr_raise", name="S", fields=[sev])
    registry.custom_fields.pop("sev_raise")
    with pytest.raises(ConfigurationError, match="Schema validation failed"):
        validate_or_raise()


# ── lockout remainder ────────────────────────────────────────────────
def test_holder_grants_permission_negative_and_security_level_empty():
    common = {
        "account_id": "acct-svc",
        "account_role_names": ["Viewers"],
        "account_groups": ["all-staff"],
        "project_lead_id": "acct-lead",
        "role_name_to_id": {"Viewers": "10360"},
    }
    assert holder_grants_permission("user", "", **common) is False
    assert holder_grants_permission("user", "acct-other", **common) is False
    assert holder_grants_permission("group", "", **common) is False
    assert holder_grants_permission("group", "other", **common) is False
    assert holder_grants_permission("projectrole", "999", **common) is False
    assert holder_grants_permission("projectlead", "", **common) is False
    assert (
        holder_grants_permission(
            "projectlead",
            "",
            account_id="acct-svc",
            account_role_names=["Viewers"],
            account_groups=["all-staff"],
            project_lead_id=None,
            role_name_to_id={"Viewers": "10360"},
        )
        is False
    )
    assert holder_grants_permission("unknown", "x", **common) is False
    assert holder_grants_permission("user", "acct-svc", **common) is True
    assert (
        holder_grants_permission(
            "projectlead",
            "",
            account_id="acct-svc",
            account_role_names=["Viewers"],
            account_groups=["all-staff"],
            project_lead_id="acct-svc",
            role_name_to_id={"Viewers": "10360"},
        )
        is True
    )

    assert account_sees_security_level([], **common) is False
    assert account_sees_security_level([("user", "acct-svc")], **common) is True
    assert account_sees_security_level([("reporter", "")], **common) is False


def test_restrict_parameters_merge_nested_and_block_all():
    assert restrict_rule_parameters("nope") is None  # ty: ignore[invalid-argument-type]
    merged = restrict_rule_parameters(
        {
            "conditions": [
                "skip",
                {
                    "ruleKey": "system:restrict-issue-transition",
                    "parameters": {"roleIds": "1,2"},
                },
                {
                    "ruleKey": "system:restrict-issue-transition",
                    "parameters": {"roleIds": "2,3", "groupIds": "g1"},
                },
                {"ruleKey": "system:restrict-from-all-users", "parameters": {}},
            ],
            "conditionGroups": [
                "skip-group",
                {
                    "conditions": [
                        {
                            "ruleKey": "system:restrict-issue-transition",
                            "parameters": {"accountIds": "acct-1"},
                        }
                    ]
                },
            ],
        }
    )
    assert merged is not None
    assert merged["roleIds"] == "1,2,3"
    assert merged["groupIds"] == "g1"
    assert merged["accountIds"] == "" or "acct-1" in merged["accountIds"]
    # restrict-from-all-users setdefault accountIds "" first; later union with acct-1
    # keeps acct-1 because merge unions comma-separated values... wait:
    # setdefault("accountIds", "") then later restrict-issue-transition merges accountIds.
    # The merge of "" and "acct-1" yields "acct-1". That's fine.

    blocked = restrict_rule_parameters({"conditions": [{"ruleKey": "system:restrict-from-all-users"}]})
    assert blocked == {"accountIds": ""}


def test_account_can_transition_by_account_id_and_lost_keeps_usable():
    params = {"accountIds": "acct-svc,acct-other"}
    assert account_can_transition(params, account_id="acct-svc", account_role_ids=[], account_group_ids=[]) is True
    assert account_can_transition(params, account_id="acct-x", account_role_ids=[], account_group_ids=[]) is False

    lost = lost_transitions(
        {"wf:Close": None, "wf:Stay": {"accountIds": "acct-svc"}},
        {"wf:Close": None, "wf:Stay": {"accountIds": "acct-svc"}},
        account_id="acct-svc",
        account_role_ids=[],
        account_group_ids=[],
    )
    assert lost == ()

    missing = missing_permissions(
        ("BROWSE_PROJECTS",),
        {},
        account_id="acct-svc",
        account_role_names=[],
        account_groups=[],
        project_lead_id=None,
        role_name_to_id={},
    )
    assert missing == ["BROWSE_PROJECTS"]
