"""Automation rule schemes and the ControlFieldGuard.

Covers the schema declarations (AutomationRule from a payload file with
``{{stint.*}}`` refs, the generated ControlFieldGuard, AutomationRuleScheme,
the Project binding), ref substitution, the diff family (greenfield create /
adoption by name / normalized-payload idempotence / state and scope flips /
orphan deletes behind --allow-delete), emit rendering, the ops against
respx-mocked rule-management endpoints (probe, create, adopt, update, state,
scope, delete), guard allow-list enforcement, and the check/audit
integration.
"""

from __future__ import annotations

import dataclasses
import json
import re
from typing import Any, ClassVar

import httpx
import pytest
import respx

from stint import (
    ConfigurationError,
    CustomField,
    Group,
    IssueType,
    LabelsField,
    NumberField,
    PATAuth,
    Project,
    ProjectRole,
    RegistryError,
    Screen,
    ScreenScheme,
    SelectField,
    StateFile,
    User,
    create_engine,
    op,
    registry,
    validate,
)
from stint.autogen.desired import build_desired_snapshot
from stint.autogen.diff import (
    AdoptAutomationRule,
    CreateAutomationRule,
    DeleteAutomationRule,
    SetAutomationRuleScope,
    SetAutomationRuleState,
    UpdateAutomationRule,
    diff,
)
from stint.autogen.emit import _render_one, sort_changes
from stint.dialects.jira.cloud import JiraCloudDialect
from stint.migrations.context import MigrationContext, reset_context, set_context
from stint.schema.automation import (
    AutomationRule,
    AutomationRuleScheme,
    ControlFieldGuard,
    _custom_field_restore,
    labels_restore_entry,
    normalized_rule_payload,
    ref_placeholder,
    substitute_refs,
    unresolved_refs,
)
from stint.state.file import AutomationRuleMapping, CustomFieldMapping, PendingCreate, ProjectMapping, SimpleMapping
from stint.state.snapshot import (
    AutomationRuleSnapshot,
    PermissionGrantSnapshot,
    PermissionSchemeSnapshot,
    ProjectSnapshot,
    ServerInfoSnapshot,
    Snapshot,
)
from tests._stubs import paginated, stub_project_roles_and_permission_schemes

BASE = "https://jira.example.com"
CLOUD_ROOT = f"{BASE}/rest/api/3"
CLOUD_ID = "182b9218-d56a-453d-9659-3f29ea2aa7eb"
AUTOMATION_ROOT = f"https://api.atlassian.com/automation/public/jira/{CLOUD_ID}/rest/v1"


# ── Schema declarations ──────────────────────────────────────────────
def _notify_payload_file(tmp_path: Any) -> Any:
    payload = {
        "name": "will be overridden",
        "trigger": {"component": "TRIGGER", "type": "jira.issue.event.trigger:updated", "value": {}},
        "components": [
            {
                "component": "ACTION",
                "type": "jira.issue.comment",
                "value": {"comment": "severity: {{stint.field.severity}} owner: {{stint.user.owner}}"},
            }
        ],
    }
    path = tmp_path / "notify_on_close.json"
    path.write_text(json.dumps(payload))
    return path


def _rule(tmp_path: Any, **overrides: Any) -> AutomationRule:
    severity = CustomField(alias="severity", name="Severity", type=SelectField, options=["Low", "High"])
    kwargs: dict[str, Any] = {
        "alias": "trk_notify_on_close",
        "name": "TRK: notify owner on close",
        "payload": _notify_payload_file(tmp_path),
        "refs": {"severity": severity, "owner": User("owner@example.com")},
    }
    kwargs.update(overrides)
    return AutomationRule(**kwargs)


def test_automation_rule_registers_and_loads_payload(tmp_path: Any):
    rule = _rule(tmp_path)
    assert registry.automation_rules["trk_notify_on_close"] is rule
    assert rule.name == "TRK: notify owner on close"
    assert rule.payload_data["components"][0]["value"]["comment"].startswith("severity: {{stint.field.severity}}")
    # refs validate and keep declaration order
    assert rule.ref_specs() == [
        ("severity", "field", "severity"),
        ("owner", "user", "owner@example.com"),
    ]


def test_automation_rule_rejects_bad_payload_and_refs(tmp_path: Any):
    with pytest.raises(RegistryError, match="non-empty alias"):
        _rule(tmp_path, alias="")
    with pytest.raises(ConfigurationError, match="cannot read payload"):
        AutomationRule(alias="x", payload=tmp_path / "missing.json")
    bad = tmp_path / "bad.json"
    bad.write_text("[]")
    with pytest.raises(ConfigurationError, match="must be a JSON object"):
        AutomationRule(alias="x", payload=bad)
    with pytest.raises(RegistryError, match="unsupported refs value"):
        AutomationRule(alias="x", payload=_notify_payload_file(tmp_path), refs={"f": 123})


def test_control_field_guard_registers_and_validates():
    guard = _guard()
    assert registry.automation_rules["trk_control_guard"] is guard
    assert guard.is_guard
    assert guard.name == "TRK: revert control-field edits"
    with pytest.raises(RegistryError, match="allowed_writers is required"):
        ControlFieldGuard(alias="bad", allowed_writers=[])
    with pytest.raises(RegistryError, match="unsupported on_violation"):
        ControlFieldGuard(alias="bad", allowed_writers=[User("svc@example.com")], on_violation=["revert", "sms"])
    with pytest.raises(RegistryError, match="webhook_url"):
        ControlFieldGuard(alias="bad", allowed_writers=[User("svc@example.com")], on_violation=["revert", "webhook"])
    with pytest.raises(RegistryError, match="must include 'revert'"):
        ControlFieldGuard(alias="bad", allowed_writers=[User("svc@example.com")], on_violation=["comment"])


def _guard(**overrides: Any) -> ControlFieldGuard:
    kwargs: dict[str, Any] = {
        "alias": "trk_control_guard",
        "name": "TRK: revert control-field edits",
        "allowed_writers": [User("svc-automation@example.com"), ProjectRole("Administrators")],
    }
    kwargs.update(overrides)
    return ControlFieldGuard(**kwargs)


def test_automation_rule_mapping_allow_lockout_round_trips():
    """--allow-lockout is recorded per rule mapping and survives the state
    file; a normal apply (False) drops the key entirely."""
    from stint.state.file import AutomationRuleMapping

    locked = AutomationRuleMapping(id="u1", name="rule", allow_lockout=True)
    raw = locked.to_dict()
    assert raw["allow_lockout"] is True
    assert AutomationRuleMapping.from_dict(raw).allow_lockout is True
    plain = AutomationRuleMapping(id="u2")
    assert "allow_lockout" not in plain.to_dict()
    assert AutomationRuleMapping.from_dict({"id": "u2"}).allow_lockout is False


def test_automation_rule_scheme_registers():
    guard = _guard()
    scheme = AutomationRuleScheme(alias="trk_rules", name="TRK Automation", rules=[guard])
    assert registry.automation_rule_schemes["trk_rules"] is scheme
    with pytest.raises(RegistryError, match="duplicate rule names"):
        AutomationRuleScheme(alias="bad", rules=[_guard(), _guard(alias="other_guard")])


def test_team_managed_guard_requirements():
    """Team-managed bindings are supported with two requirements: the guard
    declares its fields explicitly (no screens to derive control fields
    from) and its writers are users/groups (no classic project roles)."""
    severity = CustomField(alias="tmp_severity", name="Severity", type=SelectField, options=["Low", "High"])

    class Bug(IssueType):
        __alias__ = "bug"

    scheme = AutomationRuleScheme(alias="trk_rules", rules=[_guard()])

    with pytest.raises(ConfigurationError, match="must declare fields="):

        class Bad(Project):
            __key__ = "BAD"
            __issuetypes__: ClassVar[list] = [Bug]
            __style__ = "team-managed"
            __automation_rule_scheme__ = scheme

    role_scheme = AutomationRuleScheme(
        alias="trk_rules_role",
        rules=[_guard(fields=[severity], allowed_writers=[User("svc@example.com"), ProjectRole("Administrators")])],
    )
    with pytest.raises(ConfigurationError, match="no classic project roles"):

        class AlsoBad(Project):
            __key__ = "ALSO_BAD"
            __issuetypes__: ClassVar[list] = [Bug]
            __style__ = "team-managed"
            __automation_rule_scheme__ = role_scheme

    ok_scheme = AutomationRuleScheme(
        alias="trk_rules_ok",
        rules=[_guard(fields=[severity], allowed_writers=[User("svc@example.com")])],
    )

    class Good(Project):
        __key__ = "GOOD"
        __issuetypes__: ClassVar[list] = [Bug]
        __style__ = "team-managed"
        __automation_rule_scheme__ = ok_scheme

    assert Good.__automation_rule_scheme__ is ok_scheme


def test_validate_flags_undeclared_guard_role():
    scheme = AutomationRuleScheme(alias="trk_rules", rules=[_guard()])

    class Bug(IssueType):
        __alias__ = "bug"

    class Tracked(Project):
        __key__ = "TRK"
        __issuetypes__: ClassVar[list] = [Bug]
        __automation_rule_scheme__ = scheme

    problems = validate()
    assert any("trk_control_guard" in p and "Administrators" in p for p in problems)


# ── Ref substitution ─────────────────────────────────────────────────
def test_ref_placeholder_kinds():
    assert ref_placeholder("field", "severity") == "{{stint.field.severity}}"
    assert ref_placeholder("user", "owner") == "{{stint.user.owner}}"
    with pytest.raises(RegistryError, match="unknown stint ref kind"):
        ref_placeholder("galaxy", "x")


def test_substitute_refs_handles_keys_and_nested_smart_values():
    payload = {
        "{{stint.field.severity}}": "{{#changelog.{{stint.field.severity}}}}{{from}}{{/}}",
        "components": [{"value": "owner {{stint.user.owner}}"}],
    }
    resolved = {
        "{{stint.field.severity}}": "customfield_10056",
        "{{stint.user.owner}}": "acc-123",
    }
    out = substitute_refs(payload, resolved)
    assert out["customfield_10056"] == "{{#changelog.customfield_10056}}{{from}}{{/}}"
    assert out["components"][0]["value"] == "owner acc-123"


def test_unresolved_refs_reports_leftovers():
    assert unresolved_refs({"a": "{{stint.field.ghost}}"}) == ["{{stint.field.ghost}}"]
    assert unresolved_refs({"a": "clean"}) == []


# ── Guard payload generation ─────────────────────────────────────────
# One rule per guarded field: fieldChange carries only the first changed
# value, so a single multi-field rule would write the first change's old
# value into every guarded field (measured live 2026-11-30).
def test_build_guard_payload_per_field_trigger_condition_actions():
    severity = CustomField(alias="severity", name="Severity", type=SelectField, options=["Low", "High"])
    cve = CustomField(alias="cve_ids", name="CVE Ids", type=LabelsField, options=[])
    guard = ControlFieldGuard(
        alias="guard",
        name="TRK: revert control-field edits",
        fields=[severity, cve, "Priority"],
        allowed_writers=[User("svc@example.com"), Group("on-call"), ProjectRole("Administrators")],
        on_violation=["revert", "comment"],
    )
    payload = guard.build_payload([severity])
    assert payload["name"] == "TRK: revert control-field edits"
    assert payload["canOtherRuleTrigger"] is False
    trigger = payload["trigger"]
    assert trigger["type"] == "jira.issue.field.changed"
    assert trigger["value"]["actions"] == ["edit"]  # create stays allowed
    assert trigger["value"]["fields"] == [{"value": "{{stint.field.severity}}", "type": "field"}]
    condition_components = [c for c in payload["components"] if c["type"] == "jira.user.condition"]
    # One condition component per writer kind (mixing checks crashes the
    # create on this build); chained components AND implicitly = the AND of
    # negations (De Morgan for "not any allowed writer").
    assert len(condition_components) == 3
    checks: dict[str, Any] = {}
    for c in condition_components:
        (entry,) = c["value"]["conditions"]
        checks[entry["check"]] = entry["criteria"]
        assert c["value"]["operator"] == "OR"
    assert checks["USER_IS_NOT"] == [{"type": "ID", "value": "{{stint.user.writer0}}"}]
    assert checks["NOT_IN_GROUP"] == [{"type": "ID", "value": "{{stint.group.writer1}}"}]
    assert checks["NOT_IN_ROLE"] == [{"type": "ID", "value": "{{stint.role.writer2}}"}]
    (edit,) = [c for c in payload["components"] if c["type"] == "jira.issue.edit"]
    # The restore rides the operations form with a SMART-typed value and
    # the field referenced by ID — verified live (revert in ~2s, authored
    # by the Automation actor). The ID reference is deterministic where
    # the NAME form (the UI's own) is ambiguous: this tenant carries three
    # select fields named "Severity", and NAME-based edits fail at runtime.
    assert edit["value"]["advancedFields"] is None
    (severity_op,) = edit["value"]["operations"]
    assert severity_op["field"] == {"type": "ID", "value": "{{stint.field.severity}}"}
    assert severity_op["fieldType"] == "com.atlassian.jira.plugin.system.customfieldtypes:select"
    assert severity_op["value"] == {"type": "SMART", "value": "{{fieldChange.from}}"}
    assert edit["value"]["sendNotifications"] is False  # the bad value must not page watchers twice
    (comment,) = [c for c in payload["components"] if c["type"] == "jira.issue.comment"]
    assert "[~accountid:{{initiator.accountId}}]" in comment["value"]["comment"]


def test_multi_field_guard_builds_one_payload_per_field():
    severity = CustomField(alias="severity", name="Severity", type=SelectField, options=["Low", "High"])
    guard = ControlFieldGuard(alias="guard", fields=[severity, "Summary"], allowed_writers=[User("svc@example.com")])
    with pytest.raises(RegistryError, match="ONE rule for ONE guarded field"):
        guard.build_payload([severity, "Summary"])


def test_guard_labels_restore_rides_advanced_fields():
    cve = CustomField(alias="cve_ids", name="CVE Ids", type=LabelsField, options=[])
    guard = ControlFieldGuard(alias="guard", fields=[cve], allowed_writers=[User("svc@example.com")])
    payload = guard.build_payload([cve])
    (edit,) = [c for c in payload["components"] if c["type"] == "jira.issue.edit"]
    # Labels never restore through an operation: every operation form writes
    # the space-joined fromString as ONE label, which Jira rejects ("The
    # label 'A B' can't contain spaces"). The verified form is the Edit
    # action's advancedFields with asJsonStringArray (live 2026-12-01).
    assert edit["value"]["operations"] == []
    # The smart value is CONCATENATED into the JSON-shaped string, not
    # quoted: json.dumps quoted it and the field received the literal
    # string "[\"CVE-1\",\"CVE-2\"]" instead of the array (reported live
    # 2026-12-04). Spaces pad the smart value so its closing braces stay
    # separate from the JSON object's.
    assert edit["value"]["advancedFields"] == (
        '{"fields": {"{{stint.field.cve_ids}}": {{fieldChange.fromString.split(" ").asJsonStringArray}} }}'
    )
    assert edit["value"]["sendNotifications"] is False


def test_guard_without_comment_omits_comment_action():
    guard = _guard(on_violation=["revert"])
    payload = guard.build_payload(["Priority"])
    assert not [c for c in payload["components"] if c["type"] == "jira.issue.comment"]


def test_guard_default_comment_uses_display_name():
    """The default comment names the field watchers see: a custom field's
    DISPLAY name, not the schema alias (023 feedback §2 — trackers don't
    recognize `tracker_asset_identifier`). The smart value passes through
    double-braced."""
    asset = CustomField(alias="tracker_asset_identifier", name="Asset Identifier", type=SelectField, options=["A", "B"])
    guard = ControlFieldGuard(alias="guard", fields=[asset], allowed_writers=[User("svc@example.com")])
    payload = guard.build_payload([asset])
    (comment,) = [c for c in payload["components"] if c["type"] == "jira.issue.comment"]
    text = comment["value"]["comment"]
    assert "Attempted to revert an edit to Asset Identifier by" in text
    assert "tracker_asset_identifier" not in text
    assert "[~accountid:{{initiator.accountId}}]" in text


def test_guard_comment_template_placeholders_and_smart_values():
    severity = CustomField(alias="severity", name="Severity", type=SelectField, options=["Low", "High"])
    guard = ControlFieldGuard(
        alias="guard",
        name="TRK guard",
        fields=[severity],
        allowed_writers=[User("svc@example.com")],
        comment=(
            "{field} is managed by the {project} pipeline; your edit by "
            "[~accountid:{{initiator.accountId}}] ({{fieldChange.fromString}}) was "
            "reverted. Alias {field_alias}, guard {guard}."
        ),
    )
    payload = guard.build_payload([severity], project="VULN")
    (comment,) = [c for c in payload["components"] if c["type"] == "jira.issue.comment"]
    assert comment["value"]["comment"] == (
        "Severity is managed by the VULN pipeline; your edit by "
        "[~accountid:{{initiator.accountId}}] ({{fieldChange.fromString}}) was "
        "reverted. Alias severity, guard TRK guard."
    )


def test_guard_comment_template_project_without_binding_raises():
    severity = CustomField(alias="severity", name="Severity", type=SelectField, options=["Low", "High"])
    guard = ControlFieldGuard(
        alias="guard", fields=[severity], allowed_writers=[User("svc@example.com")], comment="reverted on {project}"
    )
    with pytest.raises(RegistryError, match="bound project"):
        guard.build_payload([severity])


def test_guard_comment_template_validated_at_declaration():
    with pytest.raises(RegistryError, match="comment template is empty"):
        ControlFieldGuard(alias="g", allowed_writers=[User("s@example.com")], comment="   ")
    with pytest.raises(RegistryError, match=r"unknown placeholder \{token\}"):
        ControlFieldGuard(alias="g", allowed_writers=[User("s@example.com")], comment="bad {token} here")
    with pytest.raises(RegistryError, match="unbalanced braces"):
        ControlFieldGuard(alias="g", allowed_writers=[User("s@example.com")], comment="stray } brace")
    # Smart values are exempt from token matching ({{...}} spans mask out).
    ControlFieldGuard(alias="g", allowed_writers=[User("s@example.com")], comment="{{initiator.accountId}} {field}")


def test_guard_comment_visibility_payload_and_refs():
    """comment_visibility rides the comment action's commentVisibility as a
    ref placeholder — the role id / group id resolve at apply time like
    every other ref (shape probed live: {type, value} with ROLE=role id,
    GROUP=group id; scripts/probe_comment_visibility.py)."""
    severity = CustomField(alias="severity", name="Severity", type=SelectField, options=["Low", "High"])
    role_guard = ControlFieldGuard(
        alias="g_role",
        fields=[severity],
        allowed_writers=[User("svc@example.com")],
        comment_visibility=ProjectRole("Administrators"),
    )
    payload = role_guard.build_payload([severity])
    (comment,) = [c for c in payload["components"] if c["type"] == "jira.issue.comment"]
    assert comment["value"]["commentVisibility"] == {"type": "ROLE", "value": "{{stint.role.commentVisibility}}"}
    assert ("commentVisibility", "role", "Administrators") in role_guard.ref_specs()

    group_guard = ControlFieldGuard(
        alias="g_group",
        fields=[severity],
        allowed_writers=[User("svc@example.com")],
        comment_visibility=Group("on-call"),
    )
    (comment,) = [c for c in group_guard.build_payload([severity])["components"] if c["type"] == "jira.issue.comment"]
    assert comment["value"]["commentVisibility"] == {"type": "GROUP", "value": "{{stint.group.commentVisibility}}"}
    assert ("commentVisibility", "group", "on-call") in group_guard.ref_specs()

    with pytest.raises(RegistryError, match="comment_visibility must be"):
        ControlFieldGuard(
            alias="g_bad",
            fields=[severity],
            allowed_writers=[User("svc@example.com")],
            comment_visibility=User("x@example.com"),
        )


def test_desired_guard_carries_visibility_ref_and_filled_project():
    _controlled_schema(
        comment="{project}: {field} is managed; edits are reverted ({guard}).",
        comment_visibility=ProjectRole("Administrators"),
    )
    rule = build_desired_snapshot().automation_rules["trk_control_guard"]
    assert ("commentVisibility", "role", "Administrators") in rule.refs
    (comment,) = [c for c in rule.payload["components"] if c["type"] == "jira.issue.comment"]
    assert comment["value"]["comment"] == (
        "TRK: Severity is managed; edits are reverted (TRK: revert control-field edits)."
    )
    assert comment["value"]["commentVisibility"] == {"type": "ROLE", "value": "{{stint.role.commentVisibility}}"}


def test_guard_conditional_comment_comparator():
    """conditional_comment=True inserts the compare condition between the
    restore's Edit action and the Comment action: the field's current
    value (the {{stint.field.*}} placeholder nested inside the smart
    value, substituted at apply) vs the restore source, NOT_EQUALS. The
    default (off) emits no comparator — existing guards are unchanged.

    EXPERIMENTAL: accepted at create (8/8 echo passes, 2026-12-08) but
    the runtime gating is unpinned — see the flag's docstring and the
    probe script."""
    severity = CustomField(alias="severity", name="Severity", type=SelectField, options=["Low", "High"])
    guarded = ControlFieldGuard(
        alias="g_cond",
        fields=[severity],
        allowed_writers=[User("svc@example.com")],
        conditional_comment=True,
    )
    payload = guarded.build_payload([severity])
    types = [c["type"] for c in payload["components"]]
    assert "jira.comparator.condition" in types
    edit_index = types.index("jira.issue.edit")
    comment_index = types.index("jira.issue.comment")
    comparator = payload["components"][types.index("jira.comparator.condition")]
    assert (
        edit_index < types.index("jira.issue.refresh.issue") < types.index("jira.comparator.condition") < comment_index
    )
    (refresh,) = [c for c in payload["components"] if c["type"] == "jira.issue.refresh.issue"]
    assert refresh["value"] is None  # the echo canonicalizes to {"delayMs": None}
    assert comparator["value"] == {
        "first": "{{issue.{{stint.field.severity}}}}",
        "second": "{{fieldChange.from}}",  # the scalar restore writes the raw previous value
        "operator": "NOT_EQUALS",
    }
    # String-backed restores compare against the display text instead.
    from stint.fields import TextField

    text_field = CustomField(alias="notes", name="Notes", type=TextField, options=[])
    text_guard = ControlFieldGuard(
        alias="g_cond_text",
        fields=[text_field],
        allowed_writers=[User("svc@example.com")],
        conditional_comment=True,
    )
    text_payload = text_guard.build_payload([text_field])
    (comparator,) = [c for c in text_payload["components"] if c["type"] == "jira.comparator.condition"]
    assert comparator["value"]["second"] == "{{fieldChange.fromString}}"
    # Off (the default): no comparator, the historical payload shape.
    plain = ControlFieldGuard(alias="g_plain", fields=[severity], allowed_writers=[User("svc@example.com")])
    assert "jira.comparator.condition" not in [c["type"] for c in plain.build_payload([severity])["components"]]


def test_guard_restore_forms_by_field_type():
    from stint.fields import DateField, MultiSelectField, TextAreaField, TextField, VersionField

    text = CustomField(alias="asset_id", name="Asset Id", type=TextField, options=[])
    textarea = CustomField(alias="notes", name="Notes", type=TextAreaField, options=[])
    number = CustomField(alias="score", name="Score", type=NumberField, options=[])
    date = CustomField(alias="due", name="Due", type=DateField, options=[])
    # String-backed fields restore fromString as a BARE string: their raw
    # ``from`` is EMPTY (a restore from it wipes the field — measured live
    # 2026-12-01, the guard turned a user's edit into data loss and reported
    # success), and the SMART object form is REJECTED for them (live probe:
    # the bare string creates with 201, the SMART object answers the generic
    # type-mismatch 400). Number verified restoring (~3s); date/datetime
    # accept the form but do not restore on build 100297 — no form does.
    assert _custom_field_restore(text) == "{{fieldChange.fromString}}"
    assert _custom_field_restore(textarea) == "{{fieldChange.fromString}}"
    assert _custom_field_restore(number) == "{{fieldChange.fromString}}"
    assert _custom_field_restore(date) == "{{fieldChange.fromString}}"
    # Id-backed fields restore the raw from (select: option id; user: accountId).
    select = CustomField(alias="sev", name="Sev", type=SelectField, options=["Low", "High"])
    assert _custom_field_restore(select) == {"type": "SMART", "value": "{{fieldChange.from}}"}
    # Version restores the split-of-fromString SMART object (a name) — the
    # form verified live (~3s); the plain SMART-from object does NOT restore.
    version = CustomField(alias="target", name="Target", type=VersionField, options=[])
    assert _custom_field_restore(version) == {"type": "SMART", "value": '{{fieldChange.fromString.split(", ")}}'}
    # Array-typed customs restore the list-of-SMART split — the only shape
    # create accepts for arrays (the SMART-object split answers 400).
    multiselect = CustomField(alias="tags", name="Tags", type=MultiSelectField, options=["a", "b"])
    assert _custom_field_restore(multiselect) == [{"type": "SMART", "value": '{{fieldChange.fromString.split(", ")}}'}]
    assert labels_restore_entry("customfield_12084") == {
        "customfield_12084": '{{fieldChange.fromString.split(" ").asJsonStringArray}}'
    }


def test_restore_operations_carry_field_type_for_system_fields():
    from stint.fields import TextField
    from stint.schema.automation import _restore_operation

    summary_op = _restore_operation("Summary", "Summary")
    assert summary_op["field"] == {"type": "ID", "value": "summary"}
    assert summary_op["fieldType"] == "summary"  # a system op without fieldType 500s
    assert summary_op["value"] == "{{fieldChange.fromString}}"
    # System text fields (environment, duedate) restore fromString like the
    # summary family (both verified live ~3s).
    assert _restore_operation("Environment", "Environment")["value"] == "{{fieldChange.fromString}}"
    assert _restore_operation("DueDate", "DueDate")["value"] == "{{fieldChange.fromString}}"
    reporter_op = _restore_operation("Reporter", "Reporter")
    assert reporter_op["fieldType"] == "reporter"
    assert reporter_op["value"] == {"type": "SMART", "value": "{{fieldChange.from}}"}
    # System arrays (fixVersions, components) restore the list-of-SMART split.
    fix_versions_op = _restore_operation("Fix Versions", "Fix Versions")
    assert fix_versions_op["fieldType"] == "fixversions"
    assert fix_versions_op["value"] == [{"type": "SMART", "value": '{{fieldChange.fromString.split(", ")}}'}]
    # System labels never restore through an operation — advancedFields only.
    from stint.exceptions import RegistryError

    with pytest.raises(RegistryError, match="never restores through an operation"):
        _restore_operation("Labels", "Labels")
    text_op = _restore_operation("asset_id", CustomField(alias="asset_id", name="Asset", type=TextField, options=[]))
    assert text_op["value"] == "{{fieldChange.fromString}}"  # bare string: SMART is rejected for textfields


def test_guard_system_labels_restore_rides_advanced_fields():
    guard = ControlFieldGuard(alias="guard", fields=["Labels"], allowed_writers=[User("svc@example.com")])
    payload = guard.build_payload(["Labels"])
    (edit,) = [c for c in payload["components"] if c["type"] == "jira.issue.edit"]
    assert edit["value"]["operations"] == []
    assert edit["value"]["advancedFields"] == (
        '{"fields": {"labels": {{fieldChange.fromString.split(" ").asJsonStringArray}} }}'
    )


# ── Desired snapshot ─────────────────────────────────────────────────
def _controlled_schema(**guard_overrides: Any) -> tuple[type[Project], ControlFieldGuard]:
    screen_scheme = _screen_scheme()

    class Bug(IssueType):
        __alias__ = "bug"
        __screen_scheme__ = screen_scheme

    guard = _guard(**guard_overrides)
    scheme = AutomationRuleScheme(alias="trk_rules", name="TRK Automation", rules=[guard])

    class Tracked(Project):
        __key__ = "TRK"
        __issuetypes__: ClassVar[list] = [Bug]
        __automation_rule_scheme__ = scheme

    return Tracked, guard


def _screen_scheme() -> ScreenScheme:
    severity = CustomField(alias="severity", name="Severity", type=SelectField, options=["Low", "High"])
    create_screen = Screen(alias="trk_create", name="TRK Create", fields=["Summary", severity])
    edit_screen = Screen(alias="trk_edit", name="TRK Edit", fields=["Summary"])  # severity locked
    view_screen = Screen(alias="trk_view", name="TRK View", fields=["Summary", severity])
    return ScreenScheme(
        alias="trk_screens", name="TRK Screens", create=create_screen, edit=edit_screen, view=view_screen
    )


def test_desired_guard_derives_control_fields():
    _project_cls, _guard = _controlled_schema()
    desired = build_desired_snapshot()
    rule = desired.automation_rules["trk_control_guard"]
    assert rule.is_guard
    assert rule.payload["trigger"]["value"]["fields"] == [{"value": "{{stint.field.severity}}", "type": "field"}]
    assert rule.allowed_writers == (("user", "svc-automation@example.com"), ("role", "Administrators"))
    assert rule.scope_projects == ("TRK",)
    assert desired.projects["TRK"].automation_rule_scheme == "trk_rules"


def test_desired_multi_field_guard_expands_to_one_rule_per_field():
    """Two issue types sharing one ScreenScheme, one multi-field guard: one
    desired rule per guarded field (deduped across the issue types), each
    alias- and name-suffixed."""
    severity = CustomField(alias="severity", name="Severity", type=SelectField, options=["Low", "High"])
    cve = CustomField(alias="cve_ids", name="CVE Ids", type=LabelsField, options=[])
    # Fields sit on every screen (the Edit screen included): the new pattern
    # the guard can actually restore under.
    shared_screen = Screen(alias="trk_screen", name="TRK", fields=["Summary", severity, cve])
    screen_scheme = ScreenScheme(
        alias="trk_screens", name="TRK Screens", create=shared_screen, edit=shared_screen, view=shared_screen
    )
    guard = ControlFieldGuard(
        alias="trk_guard",
        name="TRK: revert control-field edits",
        fields=[severity, cve],
        allowed_writers=[User("svc@example.com")],
    )
    rules = AutomationRuleScheme(alias="trk_rules", name="TRK Automation", rules=[guard])

    class Bug(IssueType):
        __alias__ = "bug"
        __screen_scheme__ = screen_scheme

    class Task(IssueType):
        __alias__ = "task"
        __screen_scheme__ = screen_scheme  # same scheme: same fields, twice

    class Tracked(Project):
        __key__ = "TRK"
        __issuetypes__: ClassVar[list] = [Bug, Task]
        __automation_rule_scheme__ = rules

    desired = build_desired_snapshot()
    guard_rules = {a: r for a, r in desired.automation_rules.items() if a.startswith("trk_guard")}
    # Deduped (two issue types on one scheme do NOT duplicate the fields)
    # and one rule per field.
    assert set(guard_rules) == {"trk_guard.severity", "trk_guard.cve_ids"}
    severity_rule = guard_rules["trk_guard.severity"]
    assert severity_rule.name == "TRK: revert control-field edits (severity)"
    assert severity_rule.payload["trigger"]["value"]["fields"] == [
        {"value": "{{stint.field.severity}}", "type": "field"}
    ]
    assert severity_rule.is_guard
    assert severity_rule.scope_projects == ("TRK",)
    cve_rule = guard_rules["trk_guard.cve_ids"]
    assert cve_rule.payload["trigger"]["value"]["fields"] == [{"value": "{{stint.field.cve_ids}}", "type": "field"}]


def test_desired_guard_explicit_fields_win():
    _controlled_schema(fields=[CustomField(alias="explicit", name="Explicit", type=NumberField, options=[])])
    desired = build_desired_snapshot()
    rule = desired.automation_rules["trk_control_guard"]
    assert rule.payload["trigger"]["value"]["fields"] == [{"value": "{{stint.field.explicit}}", "type": "field"}]


def test_desired_guard_unbound_without_fields_raises():
    with pytest.raises(RegistryError, match="no bound project"):
        ControlFieldGuard(alias="loose", name="Loose", allowed_writers=[User("svc@example.com")]).field_refs()


def test_desired_guard_no_control_fields_raises():
    severity = CustomField(alias="severity", name="Severity", type=SelectField, options=["Low", "High"])
    screen = Screen(alias="one_screen", name="One", fields=["Summary", severity])
    screen_scheme = ScreenScheme(alias="same", name="Same", create=screen, edit=screen, view=screen)

    class Bug(IssueType):
        __alias__ = "bug"
        __screen_scheme__ = screen_scheme

    guard = _guard()
    scheme = AutomationRuleScheme(alias="rules", rules=[guard])

    class Flat(Project):
        __key__ = "FLT"
        __issuetypes__: ClassVar[list] = [Bug]
        __automation_rule_scheme__ = scheme

    with pytest.raises(RegistryError, match="derives no control fields"):
        build_desired_snapshot()


def test_desired_plain_rule_carries_payload_and_refs(tmp_path: Any):
    rule = _rule(tmp_path)
    AutomationRuleScheme(alias="rules", rules=[rule])

    class Bug(IssueType):
        __alias__ = "bug"

    class Tracked(Project):
        __key__ = "TRK"
        __issuetypes__: ClassVar[list] = [Bug]
        __automation_rule_scheme__ = AutomationRuleScheme(alias="rules2", rules=[rule])

    desired = build_desired_snapshot()
    want = desired.automation_rules["trk_notify_on_close"]
    assert want.payload == rule.payload_data
    assert want.refs == (("severity", "field", "severity"), ("owner", "user", "owner@example.com"))
    assert not want.is_guard


# ── Diff ─────────────────────────────────────────────────────────────
def _snapshot() -> Snapshot:
    snap = Snapshot(server_info=ServerInfoSnapshot(deployment_type="Cloud", version="1", base_url=BASE))
    snap.projects["TRK"] = ProjectSnapshot(
        id="10010", key="TRK", name="TRK", style="classic", permission_scheme_id="10000"
    )
    snap.permission_schemes["10000"] = PermissionSchemeSnapshot(id="10000", name="Default")
    return snap


def _state() -> StateFile:
    state = StateFile(env="dev", jira_url=BASE, cloud_id=CLOUD_ID)
    state.projects["TRK"] = ProjectMapping(id="10010", key="TRK")
    return state


def _rule_snapshot(
    name: str, payload: dict[str, Any], *, state: str = "ENABLED", scope: tuple[str, ...] = ()
) -> AutomationRuleSnapshot:
    return AutomationRuleSnapshot(
        uuid="0192e5ac-0e25-71de-ba7b-d972e6a2049a", name=name, state=state, scope_apis=scope, payload=payload
    )


def test_diff_greenfield_emits_create_and_scope():
    _controlled_schema()
    result = diff(desired=build_desired_snapshot(), snapshot=_snapshot(), state=_state())
    changes = sort_changes(result.changes)
    kinds = [type(c).__name__ for c in changes]
    assert "CreateAutomationRule" in kinds
    assert "SetAutomationRuleScope" in kinds
    assert kinds.index("CreateAutomationRule") < kinds.index("SetAutomationRuleScope")
    (scope,) = [c for c in changes if isinstance(c, SetAutomationRuleScope)]
    assert scope.scope_projects == ("TRK",)
    assert not result.warnings


def test_diff_adopts_existing_rule_by_name():
    _controlled_schema()
    snap = _snapshot()
    guard_payload = build_desired_snapshot().automation_rules["trk_control_guard"].payload
    snap.automation_rules["uuid-1"] = _rule_snapshot("TRK: revert control-field edits", guard_payload)
    result = diff(desired=build_desired_snapshot(), snapshot=snap, state=_state())
    assert any(isinstance(c, AdoptAutomationRule) for c in result.changes)
    assert not any(isinstance(c, CreateAutomationRule) for c in result.changes)


def test_diff_idempotent_when_payload_matches():
    _controlled_schema()
    state = _state()
    want = build_desired_snapshot().automation_rules["trk_control_guard"]
    # The live rule: same shape, server ids/noise, real tenant ids in place
    # of the placeholders (as a GET rule/{uuid} would answer). The resolved
    # ids come from the state mapping's refs record (what the last apply
    # substituted).
    mapping_refs = {"severity": "customfield_10056", "writer0": "acct-svc", "writer1": "10360"}
    resolved = {ref_placeholder(kind, name): mapping_refs[name] for name, kind, _value in want.refs}
    reflected = substitute_refs(json.loads(json.dumps(want.payload)), resolved)
    reflected["name"] = want.name
    reflected["id"] = "151"
    reflected["created"] = 1743568964.174
    reflected["updated"] = 1743568964.174
    reflected["tags"] = [{"id": 1, "tagType": "IS_RULE_UPDATED", "tagValue": "true"}]
    reflected["components"] = [dict(c, id=str(100 + i)) for i, c in enumerate(reflected["components"])]
    reflected["actor"] = {"type": "ACCOUNT_ID", "value": "557058:automation"}
    state.automation_rules["trk_control_guard"] = AutomationRuleMapping(
        id="uuid-1", name=want.name, refs={"severity": "customfield_10056", "writer0": "acct-svc", "writer1": "10360"}
    )
    snap = _snapshot()
    snap.automation_rules["uuid-1"] = _rule_snapshot(
        want.name, reflected, scope=(f"ari:cloud:jira:{CLOUD_ID}:project/10010",)
    )
    result = diff(desired=build_desired_snapshot(), snapshot=snap, state=state)
    # No schema change: no payload update, no state flip, no scope churn.
    assert not [
        c
        for c in result.changes
        if isinstance(c, (UpdateAutomationRule, SetAutomationRuleState, SetAutomationRuleScope))
    ]
    assert not result.warnings


def test_diff_flags_actor_drift():
    """The payload normalizer drops ``actor`` (the ops send it from the
    declaration), so a declared actor change is only visible through an
    explicit comparison against the reflected ``actor.actor`` accountId."""
    severity = CustomField(alias="severity", name="Severity", type=SelectField, options=["Low", "High"])
    guard = _guard(fields=[severity], actor=User("new-actor@example.com"))
    AutomationRuleScheme(alias="trk_rules", name="TRK Automation", rules=[guard])

    class Bug(IssueType):
        __alias__ = "bug"

    class Tracked(Project):
        __key__ = "TRK"
        __issuetypes__: ClassVar[list] = [Bug]
        __automation_rule_scheme__ = AutomationRuleScheme(alias="trk_rules", rules=[guard])

    desired = build_desired_snapshot()
    want = desired.automation_rules["trk_control_guard"]
    state = _state()
    state.custom_fields["severity"] = CustomFieldMapping(id="customfield_10056")
    mapping_refs = {"severity": "customfield_10056", "writer0": "acct-svc", "writer1": "10360"}
    state.automation_rules["trk_control_guard"] = AutomationRuleMapping(id="uuid-1", name=want.name, refs=mapping_refs)
    resolved = {ref_placeholder(kind, name): mapping_refs[name] for name, kind, _value in want.refs}
    reflected = substitute_refs(json.loads(json.dumps(want.payload)), resolved)
    reflected["actor"] = {"type": "ACCOUNT_ID", "actor": "acct-old-actor"}  # runs as someone else
    snap = _snapshot()
    snap.automation_rules["uuid-1"] = _rule_snapshot(want.name, reflected)
    result = diff(
        desired=desired,
        snapshot=snap,
        state=state,
        member_params={"new-actor@example.com": "acct-new-actor", "svc-automation@example.com": "acct-svc"},
    )
    updates = [c for c in result.changes if isinstance(c, UpdateAutomationRule)]
    assert len(updates) == 1
    assert updates[0].actor == "new-actor@example.com"

    # Same actor on both sides: no update.
    reflected["actor"] = {"type": "ACCOUNT_ID", "actor": "acct-new-actor"}
    snap.automation_rules["uuid-1"] = _rule_snapshot(want.name, reflected)
    result = diff(
        desired=desired,
        snapshot=snap,
        state=state,
        member_params={"new-actor@example.com": "acct-new-actor", "svc-automation@example.com": "acct-svc"},
    )
    assert not [c for c in result.changes if isinstance(c, UpdateAutomationRule)]


def test_diff_user_ref_email_overrides_recorded_refs_when_group_blocks_resolve(tmp_path: Any):
    """A group ref makes ``_diff_resolve_refs`` return None, so the payload
    comparison falls back to the refs recorded at the last apply. A newly
    resolved user email must still replace that recorded accountId, or a
    declared owner change stays invisible.
    """
    payload = {
        "name": "TRK: notify owner",
        "trigger": {"component": "TRIGGER", "type": "jira.issue.event.trigger:updated", "value": {}},
        "components": [
            {
                "component": "ACTION",
                "type": "jira.issue.comment",
                "value": {"comment": "owner: {{stint.user.owner}} watchers: {{stint.group.watchers}}"},
            }
        ],
    }
    path = tmp_path / "notify.json"
    path.write_text(json.dumps(payload))
    rule = AutomationRule(
        alias="trk_notify",
        name="TRK: notify owner",
        payload=path,
        refs={"owner": User("new-owner@example.com"), "watchers": Group("watchers")},
        actor=User("actor@example.com"),
    )
    AutomationRuleScheme(alias="trk_rules", name="TRK Automation", rules=[rule])

    class Bug(IssueType):
        __alias__ = "bug"

    class Tracked(Project):
        __key__ = "TRK"
        __issuetypes__: ClassVar[list] = [Bug]
        __automation_rule_scheme__ = AutomationRuleScheme(alias="trk_rules", rules=[rule])

    desired = build_desired_snapshot()
    want = desired.automation_rules["trk_notify"]
    state = _state()
    state.automation_rules["trk_notify"] = AutomationRuleMapping(
        id="uuid-1",
        name=want.name,
        refs={"owner": "acct-old-owner", "watchers": "g-watchers"},
    )
    reflected = {
        "name": want.name,
        "trigger": payload["trigger"],
        "components": [
            {
                "component": "ACTION",
                "type": "jira.issue.comment",
                "value": {"comment": "owner: acct-old-owner watchers: g-watchers"},
            }
        ],
        "actor": {"type": "ACCOUNT_ID", "actor": "acct-actor"},
    }
    snap = _snapshot()
    snap.automation_rules["uuid-1"] = _rule_snapshot(
        want.name, reflected, scope=(f"ari:cloud:jira:{CLOUD_ID}:project/10010",)
    )
    result = diff(
        desired=desired,
        snapshot=snap,
        state=state,
        member_params={"new-owner@example.com": "acct-new-owner", "actor@example.com": "acct-actor"},
    )
    assert any(isinstance(c, UpdateAutomationRule) for c in result.changes)


def test_diff_flags_payload_drift():
    _controlled_schema()
    state = _state()
    want = build_desired_snapshot().automation_rules["trk_control_guard"]
    mapping_refs = {"severity": "customfield_10056", "writer0": "acct-svc", "writer1": "10360"}
    resolved = {ref_placeholder(kind, name): mapping_refs[name] for name, kind, _value in want.refs}
    reflected = substitute_refs(json.loads(json.dumps(want.payload)), resolved)
    reflected["components"][0]["value"]["conditions"][0]["check"] = "USER_IS"  # inverted: now allows nobody
    state.custom_fields["severity"] = CustomFieldMapping(id="customfield_10056")
    state.automation_rules["trk_control_guard"] = AutomationRuleMapping(id="uuid-1", name=want.name, refs=mapping_refs)
    snap = _snapshot()
    snap.automation_rules["uuid-1"] = _rule_snapshot(want.name, reflected)
    result = diff(desired=build_desired_snapshot(), snapshot=snap, state=state)
    assert any(isinstance(c, UpdateAutomationRule) for c in result.changes)


def test_diff_content_update_keeps_a_disabled_rule_disabled():
    """A payload update must carry the declared run state.

    ``UpdateAutomationRule.enabled`` defaults to True, and the update op
    writes that state. Omitting it re-enables a rule the schema leaves
    disabled, which starts spending the tenant's paid automation steps.
    """
    _controlled_schema(enabled=False)
    state = _state()
    want = build_desired_snapshot().automation_rules["trk_control_guard"]
    assert want.enabled is False
    mapping_refs = {"severity": "customfield_10056", "writer0": "acct-svc", "writer1": "10360"}
    resolved = {ref_placeholder(kind, name): mapping_refs[name] for name, kind, _value in want.refs}
    reflected = substitute_refs(json.loads(json.dumps(want.payload)), resolved)
    reflected["components"][0]["value"]["conditions"][0]["check"] = "USER_IS"
    state.custom_fields["severity"] = CustomFieldMapping(id="customfield_10056")
    state.automation_rules["trk_control_guard"] = AutomationRuleMapping(
        id="uuid-1", name=want.name, enabled=False, refs=mapping_refs
    )
    snap = _snapshot()
    snap.automation_rules["uuid-1"] = _rule_snapshot(want.name, reflected, state="DISABLED")
    result = diff(desired=build_desired_snapshot(), snapshot=snap, state=state)
    (update,) = [c for c in result.changes if isinstance(c, UpdateAutomationRule)]
    assert update.enabled is False
    assert not [c for c in result.changes if isinstance(c, SetAutomationRuleState)]

    rendered = _render_one(update)
    assert "enabled=False" in rendered
    assert "enabled=True" not in rendered


def test_diff_state_flip_and_scope_drift():
    _controlled_schema()
    state = _state()
    want = build_desired_snapshot().automation_rules["trk_control_guard"]
    state.automation_rules["trk_control_guard"] = AutomationRuleMapping(id="uuid-1", name=want.name, enabled=False)
    snap = _snapshot()
    snap.automation_rules["uuid-1"] = _rule_snapshot(want.name, want.payload, state="DISABLED", scope=())
    result = diff(desired=build_desired_snapshot(), snapshot=snap, state=state)
    (flip,) = [c for c in result.changes if isinstance(c, SetAutomationRuleState)]
    assert flip.enabled is True
    assert any(isinstance(c, SetAutomationRuleScope) for c in result.changes)


def test_diff_unresolvable_refs_skip_with_warning(tmp_path: Any):
    _rule(tmp_path, refs={"severity": CustomField(alias="ghost", name="Ghost", type=NumberField, options=[])})
    AutomationRuleScheme(alias="rules", rules=[registry.automation_rules["trk_notify_on_close"]])
    state = _state()
    state.automation_rules["trk_notify_on_close"] = AutomationRuleMapping(
        id="uuid-9", name="TRK: notify owner on close"
    )
    snap = _snapshot()
    snap.automation_rules["uuid-9"] = _rule_snapshot("TRK: notify owner on close", {"name": "x", "components": []})
    result = diff(desired=build_desired_snapshot(), snapshot=snap, state=state, member_params={})
    assert not [c for c in result.changes if isinstance(c, UpdateAutomationRule)]
    assert any("payload comparison skipped" in w for w in result.warnings)


def test_diff_orphan_delete_behind_allow_delete():
    _controlled_schema()
    state = _state()
    state.automation_rules["orphan_rule"] = AutomationRuleMapping(id="dead-beef", name="Orphan")
    result = diff(desired=build_desired_snapshot(), snapshot=_snapshot(), state=state, allow_delete=False)
    assert not [c for c in result.changes if isinstance(c, DeleteAutomationRule)]
    assert any("orphan_rule" in w for w in result.warnings)
    result = diff(desired=build_desired_snapshot(), snapshot=_snapshot(), state=state, allow_delete=True)
    assert any(isinstance(c, DeleteAutomationRule) for c in result.changes)


def test_normalized_rule_payload_ignores_server_noise():
    declared = {"name": "R", "components": [{"type": "t", "value": "v"}]}
    reflected = {
        "name": "R",
        "id": "151",
        "created": 1,
        "updated": 2,
        "uuid": "u",
        "tags": [],
        "authorAccountId": "a",
        "collaborators": [],
        "state": "ENABLED",
        "ruleScopeARIs": ["ari"],
        "components": [{"id": "151", "type": "t", "value": "v"}],
    }
    assert normalized_rule_payload(declared, is_guard=False) == normalized_rule_payload(reflected, is_guard=False)
    # The actor is dropped for every rule: stint declares it through the op's
    # parameter, and the echo reports the server's resolved accountId.
    with_actor = dict(declared, actor={"type": "ACCOUNT_ID", "value": "557058:x"})
    assert normalized_rule_payload(with_actor, is_guard=True) == normalized_rule_payload(declared, is_guard=True)
    assert normalized_rule_payload(with_actor, is_guard=False) == normalized_rule_payload(declared, is_guard=False)
    # name/description ride the op's parameters too (the declaration wins);
    # a payload carrying the declaration-overridden placeholder compares
    # equal against the echo.
    overridden = dict(declared, name="will be overridden by the declaration", description="")
    assert normalized_rule_payload(overridden, is_guard=False) == normalized_rule_payload(declared, is_guard=False)


# ── Emit ─────────────────────────────────────────────────────────────
def test_render_automation_rule_roundtrips_through_compile():
    _controlled_schema()
    result = diff(desired=build_desired_snapshot(), snapshot=_snapshot(), state=_state())
    sources = []
    for change in result.changes:
        sources.append(_render_one(change))
    body = "\n".join(sources)
    compile(f"async def upgrade():\n{body}", "<gen>", "exec")  # syntax-valid op calls
    assert "op.create_automation_rule(" in body
    assert "__import__('json').loads(" in body
    assert "is_guard=True" in body
    assert "dict(kind='user', value='svc-automation@example.com')" in body


# ── Ops ──────────────────────────────────────────────────────────────
def _engine() -> Any:
    return create_engine(f"jira_cloud+{BASE}", auth=PATAuth("tok"))


async def _run_in_ctx(engine: Any, state: StateFile, body: Any) -> Any:
    ctx = MigrationContext(engine=engine, state=state, direction="upgrade")
    token = set_context(ctx)
    try:
        return await body()
    finally:
        reset_context(token)


def _stub_automation(mock: respx.MockRouter, *, summaries: list[dict[str, Any]] | None = None) -> None:
    """The rule-management reads every automation op starts with."""
    mock.get(f"{BASE}/_edge/tenant_info").mock(return_value=httpx.Response(200, json={"cloudId": CLOUD_ID}))
    mock.get(f"{AUTOMATION_ROOT}/rule/summary").mock(
        return_value=httpx.Response(200, json={"links": {}, "data": summaries or []})
    )
    stub_project_roles_and_permission_schemes(mock, CLOUD_ROOT)
    mock.get(f"{CLOUD_ROOT}/myself").mock(return_value=httpx.Response(200, json={"accountId": "acct-svc"}))
    mock.get(f"{CLOUD_ROOT}/user").mock(return_value=httpx.Response(200, json={"groups": {"size": 0, "items": []}}))
    mock.get(f"{CLOUD_ROOT}/role").mock(
        return_value=httpx.Response(200, json=paginated([{"id": "10360", "name": "Administrators"}]))
    )
    mock.get(f"{CLOUD_ROOT}/group/bulk").mock(
        return_value=httpx.Response(200, json={"values": [{"groupId": "g-1", "name": "on-call"}], "isLast": True})
    )
    # Query-aware: each email resolves to its own accountId (no GDPR
    # sole-result fallback masking an allow-list mismatch).
    mock.get(f"{CLOUD_ROOT}/user/search").mock(
        side_effect=lambda request: httpx.Response(
            200,
            json=(
                [
                    {
                        "accountId": "557058:a4j",
                        "accountType": "app",
                        "displayName": "Automation for Jira",
                        "active": True,
                    }
                ]
                if "Automation" in str(request.url)
                else [{"accountId": "acct-svc", "emailAddress": "svc-automation@example.com"}]
                if "svc-automation" in str(request.url)
                else [{"accountId": "acct-stranger", "emailAddress": "someone-else@example.com"}]
            ),
        )
    )


@pytest.mark.asyncio
@respx.mock
async def test_create_automation_rule_resolves_refs_and_records_state(tmp_path: Any):
    mock = respx.mock
    _stub_automation(mock)
    create_route = mock.post(f"{AUTOMATION_ROOT}/rule").mock(
        return_value=httpx.Response(201, json={"ruleUuid": "uuid-new"})
    )
    engine = _engine()
    state = _state()
    state.custom_fields["severity"] = CustomFieldMapping(id="customfield_10056")

    rule = _rule(tmp_path)
    AutomationRuleScheme(alias="rules", rules=[rule])
    async with engine:
        await _run_in_ctx(
            engine,
            state,
            lambda: op.create_automation_rule(
                alias="trk_notify_on_close",
                name="TRK: notify owner on close",
                description="",
                payload=rule.payload_data,
                refs=[
                    dict(ref="severity", kind="field", value="severity"),
                    dict(ref="owner", kind="user", value="owner@example.com"),
                ],
                enabled=True,
            ),
        )

    payload = json.loads(create_route.calls.last.request.read())["rule"]
    assert payload["name"] == "TRK: notify owner on close"  # declaration wins
    assert payload["state"] == "ENABLED"
    comment = payload["components"][0]["value"]["comment"]
    assert "customfield_10056" in comment
    assert "acc-svc-1" not in comment
    mapping = state.automation_rules["trk_notify_on_close"]
    assert mapping.id == "uuid-new"
    assert mapping.enabled is True
    assert mapping.refs["severity"] == "customfield_10056"


@pytest.mark.asyncio
@respx.mock
async def test_create_guard_rule_keeps_generator_scope_projects(tmp_path: Any):
    mock = respx.mock
    _stub_automation(mock)
    create_route = mock.post(f"{AUTOMATION_ROOT}/rule").mock(
        return_value=httpx.Response(201, json={"ruleUuid": "uuid-guard"})
    )
    engine = _engine()
    state = _state()
    state.custom_fields["severity"] = CustomFieldMapping(id="customfield_10056")
    rule = _rule(tmp_path)
    async with engine:
        await _run_in_ctx(
            engine,
            state,
            lambda: op.create_automation_rule(
                alias="trk_guard",
                name="TRK guard",
                payload=rule.payload_data,
                scope_projects=(key for key in ["TRK"]),
                refs=(
                    spec
                    for spec in [
                        dict(ref="severity", kind="field", value="severity"),
                        dict(ref="owner", kind="user", value="owner@example.com"),
                    ]
                ),
                is_guard=True,
                allowed_writers=(writer for writer in [{"kind": "user", "value": "someone-else@example.com"}]),
                allow_lockout=True,
            ),
        )
    payload = json.loads(create_route.calls.last.request.read())["rule"]
    assert payload["ruleScopeARIs"] == [f"ari:cloud:jira:{CLOUD_ID}:project/10010"]
    mapping = state.automation_rules["trk_guard"]
    assert mapping.scope_projects == ["TRK"]
    assert mapping.refs["severity"] == "customfield_10056"


@pytest.mark.asyncio
@respx.mock
async def test_create_automation_rule_adopts_name_collision(tmp_path: Any):
    mock = respx.mock
    _stub_automation(mock, summaries=[{"uuid": "existing", "name": "TRK: notify owner on close", "state": "ENABLED"}])
    engine = _engine()
    state = _state()
    state.pending_creates["automation_rule:trk_notify_on_close"] = PendingCreate(
        kind="automation_rule", alias="trk_notify_on_close", name="TRK: notify owner on close"
    )
    rule = _rule(tmp_path)
    async with engine:
        await _run_in_ctx(
            engine,
            state,
            lambda: op.create_automation_rule(
                alias="trk_notify_on_close",
                name="TRK: notify owner on close",
                description="",
                payload=rule.payload_data,
                refs=[],
            ),
        )
    assert state.automation_rules["trk_notify_on_close"].id == "existing"


@pytest.mark.asyncio
@respx.mock
async def test_create_automation_rule_probe_403_fails_before_write(tmp_path: Any):
    mock = respx.mock
    mock.get(f"{BASE}/_edge/tenant_info").mock(return_value=httpx.Response(200, json={"cloudId": CLOUD_ID}))
    mock.get(f"{AUTOMATION_ROOT}/rule/summary").mock(return_value=httpx.Response(403, json={"errors": []}))
    create_route = mock.post(f"{AUTOMATION_ROOT}/rule").mock(return_value=httpx.Response(201, json={"ruleUuid": "x"}))
    engine = _engine()
    state = _state()
    rule = _rule(tmp_path)
    async with engine:
        with pytest.raises(Exception, match=r"cannot manage rules|403"):
            await _run_in_ctx(
                engine,
                state,
                lambda: op.create_automation_rule(
                    alias="r", name="R", description="", payload=rule.payload_data, refs=[]
                ),
            )
    assert not [c for c in create_route.calls]


@pytest.mark.asyncio
@respx.mock
async def test_guard_writer_check_refuses_and_allows():
    mock = respx.mock
    _stub_automation(mock)
    engine = _engine()
    state = _state()

    # acct-svc is the authenticated account (myself stub); the allow-list
    # names it directly, so the guard passes.
    async with engine:
        await _run_in_ctx(
            engine,
            state,
            lambda: op._guard_allowed_writer_check(
                engine.dialect,
                "guard",
                [("user", "svc-automation@example.com")],
                allow_lockout=False,
            ),
        )
        with pytest.raises(Exception, match="not among the guard's allowed writers"):
            await _run_in_ctx(
                engine,
                state,
                lambda: op._guard_allowed_writer_check(
                    engine.dialect,
                    "guard",
                    [("user", "someone-else@example.com")],
                    allow_lockout=False,
                ),
            )
        # Escape hatch, like the other guards.
        await _run_in_ctx(
            engine,
            state,
            lambda: op._guard_allowed_writer_check(
                engine.dialect,
                "guard",
                [("user", "someone-else@example.com")],
                allow_lockout=True,
            ),
        )


@pytest.mark.asyncio
@respx.mock
async def test_guard_writer_check_verifies_declared_actor():
    """The never-fight-the-service invariant (023 feedback §1): when the
    guard declares an actor, the ACTOR must be an allowed writer — the
    guard reverts writes made as its own actor. The operator is a
    separate check: an admin applying on the service's behalf is a real
    setup, covered by allow_lockout (which skips everything)."""
    mock = respx.mock
    _stub_automation(mock)
    engine = _engine()
    state = _state()

    # Actor IS an allowed user (the reporter's setup: actor == service
    # account == only allowed writer): passes.
    async with engine:
        await _run_in_ctx(
            engine,
            state,
            lambda: op._guard_allowed_writer_check(
                engine.dialect,
                "guard",
                [("user", "svc-automation@example.com")],
                allow_lockout=False,
                actor="svc-automation@example.com",
            ),
        )
        # Actor NOT an allowed writer: refuse even when the operator
        # itself is exempt.
        with pytest.raises(Exception, match="the rule's actor"):
            await _run_in_ctx(
                engine,
                state,
                lambda: op._guard_allowed_writer_check(
                    engine.dialect,
                    "guard",
                    [("user", "someone-else@example.com")],
                    allow_lockout=False,
                    actor="svc-automation@example.com",
                ),
            )
        # allow_lockout skips the actor check like everything else.
        await _run_in_ctx(
            engine,
            state,
            lambda: op._guard_allowed_writer_check(
                engine.dialect,
                "guard",
                [("user", "someone-else@example.com")],
                allow_lockout=True,
                actor="svc-automation@example.com",
            ),
        )


@pytest.mark.asyncio
@respx.mock
async def test_guard_lockout_choice_recorded_in_state():
    """--allow-lockout on create/update records the choice on the rule's
    mapping; a later update without the flag clears it (state mirrors the
    last apply)."""
    mock = respx.mock
    _stub_automation(mock)
    create_route = mock.post(f"{AUTOMATION_ROOT}/rule").mock(
        return_value=httpx.Response(201, json={"ruleUuid": "uuid-new"})
    )
    update_route = mock.put(f"{AUTOMATION_ROOT}/rule/uuid-new").mock(return_value=httpx.Response(200, json={}))
    engine = _engine()
    state = _state()
    severity = CustomField(alias="severity", name="Severity", type=SelectField, options=["Low", "High"])
    state.custom_fields["severity"] = CustomFieldMapping(id="customfield_10056")
    guard = ControlFieldGuard(
        alias="trk_guard",
        name="TRK guard",
        fields=[severity],
        allowed_writers=[User("someone-else@example.com")],  # NOT the operator
    )
    payload = guard.build_payload([severity])
    # ref_specs covers the writers; the guarded field's placeholder needs
    # its own ref (the desired expansion adds it the same way).
    guard_refs = [{"ref": "severity", "kind": "field", "value": "severity"}] + [
        {"ref": name, "kind": kind, "value": value} for name, kind, value in guard.ref_specs()
    ]

    async with engine:
        # The operator (acct-svc) is NOT an allowed writer here — only the
        # actor+flag path creates it.
        with pytest.raises(Exception, match="not among the guard's allowed writers"):
            await _run_in_ctx(
                engine,
                state,
                lambda: op._automation_create_core(
                    engine.dialect,
                    state,
                    lambda: None,
                    alias="trk_guard",
                    name="TRK guard",
                    payload=payload,
                    is_guard=True,
                    allowed_writers=[{"kind": "user", "value": "someone-else@example.com"}],
                    refs=guard_refs,
                    allow_lockout=False,
                ),
            )
        uuid = await _run_in_ctx(
            engine,
            state,
            lambda: op._automation_create_core(
                engine.dialect,
                state,
                lambda: None,
                alias="trk_guard",
                name="TRK guard",
                payload=payload,
                is_guard=True,
                allowed_writers=[{"kind": "user", "value": "someone-else@example.com"}],
                refs=guard_refs,
                allow_lockout=True,
            ),
        )
        assert uuid == "uuid-new"
        assert create_route.call_count == 1
        assert state.automation_rules["trk_guard"].allow_lockout is True
        # An update without the flag re-runs the operator check and
        # clears the recorded choice (it errored above; with an exempt
        # operator it would just record False).
        with pytest.raises(Exception, match="not among the guard's allowed writers"):
            await _run_in_ctx(
                engine,
                state,
                lambda: op._automation_update_core(
                    engine.dialect,
                    state,
                    lambda: None,
                    alias="trk_guard",
                    name="TRK guard",
                    payload=payload,
                    is_guard=True,
                    allowed_writers=[{"kind": "user", "value": "someone-else@example.com"}],
                    refs=guard_refs,
                    allow_lockout=False,
                ),
            )
        await _run_in_ctx(
            engine,
            state,
            lambda: op._automation_update_core(
                engine.dialect,
                state,
                lambda: None,
                alias="trk_guard",
                name="TRK guard",
                payload=payload,
                is_guard=True,
                allowed_writers=[{"kind": "user", "value": "someone-else@example.com"}],
                refs=guard_refs,
                allow_lockout=True,
            ),
        )
        assert update_route.call_count == 1
        assert state.automation_rules["trk_guard"].allow_lockout is True


@pytest.mark.asyncio
@respx.mock
async def test_guard_writer_check_verifies_project_role_membership():
    """A ProjectRole allowed writer exempts the account only when its
    membership in that role on the bound project is verifiable (state
    carries the project id). Without a resolvable project id, the role
    never exempts and the error says so (finding: a guard with
    allowed_writers=[ProjectRole(...)] always needed --allow-lockout even
    when the account was in the role)."""
    mock = respx.mock
    # Only what _guard_allowed_writer_check reads: myself, groups, and the
    # project-role reads (a full _stub_automation would answer /role first).
    mock.get(f"{CLOUD_ROOT}/myself").mock(return_value=httpx.Response(200, json={"accountId": "acct-svc"}))
    mock.get(f"{CLOUD_ROOT}/user").mock(return_value=httpx.Response(200, json={"groups": {"size": 0, "items": []}}))
    # acct-svc is in the Administrators role on project 10010.
    mock.get(f"{CLOUD_ROOT}/project/10010/role").mock(
        return_value=httpx.Response(200, json={"Administrators": f"{CLOUD_ROOT}/project/10010/role/10360"})
    )
    mock.get(f"{CLOUD_ROOT}/project/10010/role/10360").mock(
        return_value=httpx.Response(
            200,
            json={
                "name": "Administrators",
                "actors": [{"id": "a1", "type": "User", "actorUser": {"accountId": "acct-svc"}}],
            },
        )
    )
    engine = _engine()
    state = _state()  # projects["TRK"] -> id 10010

    async with engine:
        # Role membership verifiable and matching: exempt.
        await _run_in_ctx(
            engine,
            state,
            lambda: op._guard_allowed_writer_check(
                engine.dialect,
                "guard",
                [("role", "Administrators")],
                allow_lockout=False,
                scope_projects=["TRK"],
                state=state,
            ),
        )
        # No bound project resolvable: roles never exempt, and the error
        # names that limitation. (Fresh engine per case: memberships cache
        # on the dialect instance would otherwise pin the first answer.)
        engine2 = _engine()
        with pytest.raises(Exception, match="verifiable"):
            async with engine2:
                await _run_in_ctx(
                    engine2,
                    state,
                    lambda: op._guard_allowed_writer_check(
                        engine2.dialect,
                        "guard",
                        [("role", "Administrators")],
                        allow_lockout=False,
                        scope_projects=[],
                        state=state,
                    ),
                )
        # Role exists but the account is not a member: refuse.
        mock.get(f"{CLOUD_ROOT}/project/10010/role/10360").mock(
            return_value=httpx.Response(200, json={"name": "Administrators", "actors": []})
        )
        engine3 = _engine()
        with pytest.raises(Exception, match="not among the guard's allowed writers"):
            async with engine3:
                await _run_in_ctx(
                    engine3,
                    state,
                    lambda: op._guard_allowed_writer_check(
                        engine3.dialect,
                        "guard",
                        [("role", "Administrators")],
                        allow_lockout=False,
                        scope_projects=["TRK"],
                        state=state,
                    ),
                )


@pytest.mark.asyncio
@respx.mock
async def test_update_automation_rule_puts_resolved_payload(tmp_path: Any):
    mock = respx.mock
    _stub_automation(mock)
    put_route = mock.put(url__regex=r"^" + re.escape(AUTOMATION_ROOT) + r"/rule/[^/]+$").mock(
        return_value=httpx.Response(200, json={"ruleUuid": "uuid-1"})
    )
    engine = _engine()
    state = _state()
    state.custom_fields["severity"] = CustomFieldMapping(id="customfield_10056")
    state.automation_rules["trk_notify_on_close"] = AutomationRuleMapping(id="uuid-1", name="old name")
    rule = _rule(tmp_path)
    async with engine:
        await _run_in_ctx(
            engine,
            state,
            lambda: op.update_automation_rule(
                alias="trk_notify_on_close",
                name="TRK: notify owner on close",
                description="updated",
                payload=rule.payload_data,
                refs=[
                    dict(ref="severity", kind="field", value="severity"),
                    dict(ref="owner", kind="user", value="owner@example.com"),
                ],
            ),
        )
    body = json.loads(put_route.calls.last.request.read())["rule"]
    assert body["name"] == "TRK: notify owner on close"
    assert "customfield_10056" in body["components"][0]["value"]["comment"]
    assert state.automation_rules["trk_notify_on_close"].name == "TRK: notify owner on close"


@pytest.mark.asyncio
@respx.mock
async def test_set_state_and_scope_and_delete():
    mock = respx.mock
    _stub_automation(mock)
    state_route = mock.put(f"{AUTOMATION_ROOT}/rule/uuid-1/state").mock(return_value=httpx.Response(200))
    scope_route = mock.put(f"{AUTOMATION_ROOT}/rule/uuid-1/rule-scope").mock(return_value=httpx.Response(200))
    delete_route = mock.delete(f"{AUTOMATION_ROOT}/rule/uuid-1").mock(return_value=httpx.Response(200))
    engine = _engine()
    state = _state()
    state.automation_rules["r"] = AutomationRuleMapping(id="uuid-1", name="R")
    async with engine:
        await _run_in_ctx(engine, state, lambda: op.set_automation_rule_state(alias="r", enabled=False))
        await _run_in_ctx(engine, state, lambda: op.set_automation_rule_scope(alias="r", scope_projects=["TRK"]))
        await _run_in_ctx(engine, state, lambda: op.delete_automation_rule(alias="r"))

    assert json.loads(state_route.calls.last.request.read())["value"] == "DISABLED"
    assert json.loads(scope_route.calls.last.request.read())["ruleScopeARIs"] == [
        f"ari:cloud:jira:{CLOUD_ID}:project/10010"
    ]
    assert state.cloud_id == CLOUD_ID  # resolved once, kept
    # Delete disables first, then deletes; state mapping is gone.
    assert [c.request.method for c in delete_route.calls] == ["DELETE"]
    assert "r" not in state.automation_rules


@pytest.mark.asyncio
@respx.mock
async def test_delete_idempotent_on_missing():
    mock = respx.mock
    _stub_automation(mock)
    mock.put(f"{AUTOMATION_ROOT}/rule/uuid-1/state").mock(return_value=httpx.Response(200))
    mock.delete(f"{AUTOMATION_ROOT}/rule/uuid-1").mock(return_value=httpx.Response(404))
    engine = _engine()
    state = _state()
    state.automation_rules["r"] = AutomationRuleMapping(id="uuid-1", name="R")
    async with engine:
        await _run_in_ctx(engine, state, lambda: op.delete_automation_rule(alias="r"))
    assert "r" not in state.automation_rules


@pytest.mark.asyncio
@respx.mock
async def test_adopt_automation_rule_records_uuid():
    mock = respx.mock
    _stub_automation(mock, summaries=[{"uuid": "uuid-live", "name": "TRK: notify owner on close", "state": "ENABLED"}])
    engine = _engine()
    state = _state()
    async with engine:
        await _run_in_ctx(engine, state, lambda: op.adopt_automation_rule(alias="r", name="TRK: notify owner on close"))
    assert state.automation_rules["r"].id == "uuid-live"
    assert not [c for c in mock.calls if c.request.method == "POST"]


# ── Reflection ───────────────────────────────────────────────────────
@pytest.mark.asyncio
@respx.mock
async def test_reflect_automation_rules_summaries_then_payloads():
    mock = respx.mock
    mock.get(f"{BASE}/_edge/tenant_info").mock(return_value=httpx.Response(200, json={"cloudId": CLOUD_ID}))
    mock.get(f"{AUTOMATION_ROOT}/rule/summary").mock(
        return_value=httpx.Response(
            200,
            json={
                "links": {},
                "data": [
                    {
                        "uuid": "uuid-1",
                        "name": "TRK: revert control-field edits",
                        "state": "ENABLED",
                        "ruleScopeARIs": [f"ari:cloud:jira:{CLOUD_ID}:project/10010"],
                    }
                ],
            },
        )
    )
    mock.get(f"{AUTOMATION_ROOT}/rule/uuid-1").mock(
        return_value=httpx.Response(200, json={"rule": {"name": "TRK: revert control-field edits", "components": []}})
    )
    dialect = JiraCloudDialect(_client_of(mock))
    rules = await dialect.reflect_automation_rules()
    rule = rules["uuid-1"]
    assert rule.name == "TRK: revert control-field edits"
    assert rule.state == "ENABLED"
    assert rule.scope_apis == (f"ari:cloud:jira:{CLOUD_ID}:project/10010",)
    assert rule.payload["name"] == "TRK: revert control-field edits"


@pytest.mark.asyncio
@respx.mock
async def test_reflect_automation_rules_degrades_on_403():
    mock = respx.mock
    mock.get(f"{BASE}/_edge/tenant_info").mock(return_value=httpx.Response(200, json={"cloudId": CLOUD_ID}))
    mock.get(f"{AUTOMATION_ROOT}/rule/summary").mock(return_value=httpx.Response(403, json={"errors": []}))
    dialect = JiraCloudDialect(_client_of(mock))
    with pytest.warns(UserWarning, match="automation rule reflection skipped"):
        rules = await dialect.reflect_automation_rules()
    assert rules == {}


def _client_of(mock: respx.MockRouter) -> Any:
    """A real client whose calls route through the respx mock."""
    from stint.client.auth import PATAuth
    from stint.client.http import JiraHTTPClient

    return JiraHTTPClient(BASE, PATAuth("tok"))


# ── Check integration ────────────────────────────────────────────────
def _check_snapshot_with_wide_grant() -> Snapshot:
    snap = _snapshot()
    snap.permission_schemes["10000"] = PermissionSchemeSnapshot(
        id="10000",
        name="Default",
        grants=(
            PermissionGrantSnapshot(
                id="g1", permission="EDIT_ISSUES", holder_type="ApplicationRole", holder_parameter=""
            ),
        ),
    )
    return snap


def _check_state_with_guard(*, enabled: bool = True) -> StateFile:
    state = _state()
    want = build_desired_snapshot().automation_rules["trk_control_guard"]
    state.automation_rules["trk_control_guard"] = AutomationRuleMapping(id="uuid-1", name=want.name, enabled=enabled)
    return state


async def _run_check(project_cls: type[Project], state: StateFile, snapshot: Snapshot) -> Any:
    from stint.check import CheckReport, _check_screen_lock_coverage

    report = CheckReport(project=project_cls.__key__)
    engine = _engine()
    async with engine:
        await _check_screen_lock_coverage(engine.dialect, project_cls, state, snapshot, report)
    return report


@pytest.mark.asyncio
@respx.mock
async def test_check_uncovered_control_fields_warn():
    mock = respx.mock
    _stub_automation(mock)
    project_cls, _guard = _controlled_schema()
    report = await _run_check(project_cls, _state(), _check_snapshot_with_wide_grant())
    assert not report.infos
    assert any("cosmetic for API clients" in w for w in report.warnings)
    assert any("severity" in w for w in report.warnings)


@pytest.mark.asyncio
@respx.mock
async def test_check_covered_control_fields_report_info():
    mock = respx.mock
    _stub_automation(mock)
    project_cls, _guard = _controlled_schema()
    state = _check_state_with_guard()
    snap = _check_snapshot_with_wide_grant()
    want = build_desired_snapshot().automation_rules["trk_control_guard"]
    snap.automation_rules["uuid-1"] = _rule_snapshot(want.name, want.payload)
    report = await _run_check(project_cls, state, snap)
    assert not [w for w in report.warnings if "cosmetic" in w]
    assert any("covered by automation guard" in i and "TRK: revert control-field edits" in i for i in report.infos)


@pytest.mark.asyncio
@respx.mock
async def test_check_guard_drift_disabled_and_allow_list():
    mock = respx.mock
    _stub_automation(mock)
    project_cls, _unused_guard = _controlled_schema()
    want = build_desired_snapshot().automation_rules["trk_control_guard"]

    # Disabled in Jira.
    state = _check_state_with_guard(enabled=False)
    snap = _check_snapshot_with_wide_grant()
    snap.automation_rules["uuid-1"] = _rule_snapshot(want.name, want.payload, state="DISABLED")
    report = await _run_check(project_cls, state, snap)
    assert any("guard 'trk_control_guard' has a disabled rule in Jira" in w for w in report.warnings)

    # Allow-list no longer covers the authenticated account.
    drift_guard = _guard(allowed_writers=[User("someone-else@example.com")])
    scheme = AutomationRuleScheme(alias="trk_rules_other", name="TRK Automation", rules=[drift_guard])

    class Bug2(IssueType):
        __alias__ = "bug2"
        __screen_scheme__ = _screen_scheme()

    class Other(Project):
        __key__ = "TRK"
        __issuetypes__: ClassVar[list] = [Bug2]
        __automation_rule_scheme__ = scheme

    state = _state()
    state.automation_rules["trk_control_guard"] = AutomationRuleMapping(id="uuid-1", name=want.name)
    snap = _check_snapshot_with_wide_grant()
    snap.automation_rules["uuid-1"] = _rule_snapshot(want.name, want.payload)
    report = await _run_check(Other, state, snap)
    assert any("does not include the authenticated account" in w for w in report.warnings)


@pytest.mark.asyncio
@respx.mock
async def test_check_lockout_recorded_is_info_not_drift():
    """A guard applied with --allow-lockout (recorded on the rule mapping)
    intends the operator to be excluded: an info line, never the
    operator-drift warning (023 feedback §1 — the admin-on-behalf setup
    must not warn on every run)."""
    mock = respx.mock
    _stub_automation(mock)
    _project_cls, _unused_guard = _controlled_schema()
    want = build_desired_snapshot().automation_rules["trk_control_guard"]
    drift_guard = _guard(allowed_writers=[User("someone-else@example.com")])
    scheme = AutomationRuleScheme(alias="trk_rules_other", name="TRK Automation", rules=[drift_guard])

    class Bug2(IssueType):
        __alias__ = "bug2"
        __screen_scheme__ = _screen_scheme()

    class Other(Project):
        __key__ = "TRK"
        __issuetypes__: ClassVar[list] = [Bug2]
        __automation_rule_scheme__ = scheme

    state = _state()
    state.automation_rules["trk_control_guard"] = AutomationRuleMapping(id="uuid-1", name=want.name, allow_lockout=True)
    snap = _check_snapshot_with_wide_grant()
    snap.automation_rules["uuid-1"] = _rule_snapshot(want.name, want.payload)
    report = await _run_check(Other, state, snap)
    assert not [w for w in report.warnings if "authenticated account" in w]
    assert any("applied with" in i and "--allow-lockout" in i for i in report.infos)


@pytest.mark.asyncio
@respx.mock
async def test_check_actor_not_in_allow_list_warns():
    """The never-fight-the-service invariant at check time: a guard whose
    declared actor is not an allowed writer warns (the guard would revert
    writes made as its own actor) — even when the operator is exempt."""
    mock = respx.mock
    _stub_automation(mock)
    actor_guard = _guard(actor=User("someone-else@example.com"))  # acct-stranger
    scheme = AutomationRuleScheme(alias="trk_rules_actor", name="TRK Automation", rules=[actor_guard])

    class Bug3(IssueType):
        __alias__ = "bug3"
        __screen_scheme__ = _screen_scheme()

    class Other(Project):
        __key__ = "TRK"
        __issuetypes__: ClassVar[list] = [Bug3]
        __automation_rule_scheme__ = scheme

    want = build_desired_snapshot().automation_rules["trk_control_guard"]
    state = _state()
    state.automation_rules["trk_control_guard"] = AutomationRuleMapping(id="uuid-1", name=want.name)
    snap = _check_snapshot_with_wide_grant()
    snap.automation_rules["uuid-1"] = _rule_snapshot(want.name, want.payload)
    report = await _run_check(Other, state, snap)
    assert any("does not include its declared actor" in w for w in report.warnings)


# ── Guard runtime checks (edit screen + actor) ───────────────────────
def _guard_runtime_schema() -> tuple[type[Project], Any]:
    """Guard fields ON the Edit screen (the restorable pattern) with a
    declared actor; the snapshot helpers flip individual pieces."""
    severity = CustomField(alias="severity", name="Severity", type=SelectField, options=["Low", "High"])
    shared = Screen(alias="trk_screen", name="TRK", fields=["Summary", severity])
    screen_scheme = ScreenScheme(alias="trk_screens", name="TRK Screens", create=shared, edit=shared, view=shared)
    guard = _guard(fields=[severity], actor=User("svc-automation@example.com"))
    rules = AutomationRuleScheme(alias="trk_rules", name="TRK Automation", rules=[guard])

    class Bug(IssueType):
        __alias__ = "bug"
        __screen_scheme__ = screen_scheme

    class Tracked(Project):
        __key__ = "TRK"
        __issuetypes__: ClassVar[list] = [Bug]
        __automation_rule_scheme__ = rules

    return Tracked, guard


def _guard_runtime_snapshot(*, edit_fields: tuple[str, ...] = ("summary", "customfield_10056")) -> Snapshot:
    from stint.state.snapshot import (
        IssueTypeScreenSchemeMappingSnapshot,
        IssueTypeScreenSchemeSnapshot,
        IssueTypeSnapshot,
        ScreenSchemeSnapshot,
        ScreenSnapshot,
        ScreenTabSnapshot,
        SecurityLevelMemberSnapshot,
        SecurityLevelSnapshot,
        SecuritySchemeSnapshot,
    )

    snap = _check_snapshot_with_wide_grant()
    snap.issuetypes["10001"] = IssueTypeSnapshot(id="10001", name="Bug")
    snap.issuetype_screen_schemes["itss-1"] = IssueTypeScreenSchemeSnapshot(
        id="itss-1",
        name="TRK ITSS",
        mappings=(IssueTypeScreenSchemeMappingSnapshot(issuetype_id="10001", screen_scheme_id="ss-1"),),
    )
    snap.screen_schemes["ss-1"] = ScreenSchemeSnapshot(id="ss-1", name="TRK Screens", mappings={"edit": "scr-1"})
    snap.screens["scr-1"] = ScreenSnapshot(
        id="scr-1", name="Edit", tabs=(ScreenTabSnapshot(id="t1", name="Fields", fields=edit_fields),)
    )
    snap.security_schemes["sec-1"] = SecuritySchemeSnapshot(
        id="sec-1",
        default_security_level_id="10021",
        levels=[
            SecurityLevelSnapshot(
                id="10021",
                name="Sec",
                is_default=True,
                members=(SecurityLevelMemberSnapshot(type="user", id="m1", name="svc", parameter="acct-svc"),),
            ),
        ],
    )
    snap.projects["TRK"] = dataclasses.replace(
        snap.projects["TRK"], issuetype_screen_scheme_id="itss-1", issue_security_scheme_id="sec-1"
    )
    return snap


async def _run_guard_check(project_cls: type[Project], state: StateFile, snapshot: Snapshot) -> Any:
    from stint.check import CheckReport, _check_guards

    report = CheckReport(project=project_cls.__key__)
    engine = _engine()
    async with engine:
        await _check_guards(engine.dialect, project_cls, state, snapshot, report)
    return report


def _guard_runtime_state() -> StateFile:
    state = _state()
    state.issuetypes["bug"] = SimpleMapping(id="10001")
    state.custom_fields["severity"] = CustomFieldMapping(id="customfield_10056")
    want = build_desired_snapshot().automation_rules["trk_control_guard"]
    state.automation_rules["trk_control_guard"] = AutomationRuleMapping(id="uuid-1", name=want.name)
    return state


def _perms_check_response(*granted: str) -> dict[str, Any]:
    """The /permissions/check shape (live-pinned 2026-12-01): projectPermissions
    entries keyed by permission, each carrying the granted numeric project ids."""
    return {
        "globalPermissions": [],
        "projectPermissions": [{"permission": key, "projects": [10010], "issues": []} for key in granted],
    }


@pytest.mark.asyncio
@respx.mock
async def test_check_guard_field_on_live_edit_screen_is_clean():
    mock = respx.mock
    _stub_automation(mock)
    # The /permissions/check probe: the actor holds everything.
    mock.post(f"{CLOUD_ROOT}/permissions/check").mock(
        return_value=httpx.Response(
            200, json=_perms_check_response("BROWSE_PROJECTS", "EDIT_ISSUES", "ADMINISTER_PROJECTS")
        )
    )
    project_cls, _guard = _guard_runtime_schema()
    report = await _run_guard_check(project_cls, _guard_runtime_state(), _guard_runtime_snapshot())
    assert not report.errors
    assert not [w for w in report.warnings if "guard" in w]


@pytest.mark.asyncio
@respx.mock
async def test_check_guard_field_off_live_edit_screen_is_an_error():
    mock = respx.mock
    _stub_automation(mock)
    mock.post(f"{CLOUD_ROOT}/permissions/check").mock(
        return_value=httpx.Response(
            200, json=_perms_check_response("BROWSE_PROJECTS", "EDIT_ISSUES", "ADMINISTER_PROJECTS")
        )
    )
    project_cls, _guard = _guard_runtime_schema()
    # The Edit screen no longer exposes the guarded custom field.
    report = await _run_guard_check(
        project_cls, _guard_runtime_state(), _guard_runtime_snapshot(edit_fields=("summary",))
    )
    assert any("not on the live Edit screen" in e and "Automation's Edit issue action" in e for e in report.errors)


@pytest.mark.asyncio
@respx.mock
async def test_check_guard_actor_not_in_default_security_level_warns():
    mock = respx.mock
    _stub_automation(mock)
    mock.post(f"{CLOUD_ROOT}/permissions/check").mock(
        return_value=httpx.Response(
            200, json=_perms_check_response("BROWSE_PROJECTS", "EDIT_ISSUES", "ADMINISTER_PROJECTS")
        )
    )
    project_cls, _guard = _guard_runtime_schema()
    snap = _guard_runtime_snapshot()
    snap.security_schemes["sec-1"].levels[0].members = ()  # the actor is not a member
    report = await _run_guard_check(project_cls, _guard_runtime_state(), snap)
    assert any("default security level" in w and "never" in w for w in report.warnings)


@pytest.mark.asyncio
@respx.mock
async def test_check_guard_actor_without_project_admin_warns():
    mock = respx.mock
    _stub_automation(mock)
    mock.post(f"{CLOUD_ROOT}/permissions/check").mock(
        return_value=httpx.Response(200, json=_perms_check_response("BROWSE_PROJECTS", "EDIT_ISSUES"))
    )
    project_cls, _guard = _guard_runtime_schema()
    report = await _run_guard_check(project_cls, _guard_runtime_state(), _guard_runtime_snapshot())
    assert any("ADMINISTER_PROJECTS" in w for w in report.warnings)


# ── Audit integration ────────────────────────────────────────────────
@pytest.mark.asyncio
@respx.mock
async def test_audit_guard_allow_list_and_revert_classification():
    mock = respx.mock
    _stub_automation(mock)
    project_cls, guard = _controlled_schema()
    severity_id = "customfield_10056"

    # One issue: violator writes severity at T1; the guard restores it at T2.
    mock.post(f"{CLOUD_ROOT}/search/jql").mock(
        return_value=httpx.Response(200, json={"issues": [{"key": "TRK-1"}], "isLast": True})
    )
    changelog = {
        "values": [
            {
                "created": "2026-11-25T10:00:00.000+0000",
                "author": {"accountId": "acct-violator"},
                "items": [
                    {
                        "field": "Severity",
                        "fieldId": severity_id,
                        "from": "10001",
                        "fromString": "Low",
                        "to": "10002",
                        "toString": "High",
                    }
                ],
            },
            {
                "created": "2026-11-25T10:00:05.000+0000",
                "author": {"accountId": "acct-guard"},
                "items": [
                    {
                        "field": "Severity",
                        "fieldId": severity_id,
                        "from": "10002",
                        "fromString": "High",
                        "to": "10001",
                        "toString": "Low",
                    }
                ],
            },
        ]
    }
    mock.get(f"{CLOUD_ROOT}/issue/TRK-1/changelog").mock(
        side_effect=lambda request: httpx.Response(200, json={"values": changelog["values"]})
    )

    from stint.audit import audit_control_fields

    engine = _engine()
    state = _state()
    state.custom_fields["severity"] = CustomFieldMapping(id=severity_id)
    async with engine:
        report = await audit_control_fields(engine, project_cls, state, since="2026/11/20 00:00", guard=guard)

    assert [w.author for w in report.writes] == ["acct-violator"]
    assert report.writes[0].reverted is True  # the guard's restore followed
    # raise_for_writes alerts on unreverted only: a clean pass here.
    report.raise_for_writes()

    # Without the restore entry the write is unreverted and raises.
    changelog["values"] = changelog["values"][:1]
    engine2 = _engine()
    async with engine2:
        report = await audit_control_fields(engine2, project_cls, state, since="2026/11/20 00:00", guard=guard)
    assert report.writes[0].reverted is False
    with pytest.raises(Exception, match="unreverted"):
        report.raise_for_writes()
