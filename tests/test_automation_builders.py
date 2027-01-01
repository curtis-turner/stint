"""Typed Automation component builders (issue #65).

Builders validate at declaration, render the pinned wire shapes, fill
``{{stint.*}}`` refs from the declared objects they carry, and leave the
raw ``AutomationRule(payload=...)`` escape hatch in place.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from stint import (
    AutomationRule,
    Comment,
    CustomField,
    EditIssue,
    FieldChanged,
    Group,
    Id,
    IfBlock,
    InitiatorNotIn,
    LabelsField,
    MultiSelectField,
    ProjectRole,
    RegistryError,
    SelectField,
    SetField,
    Smart,
    TextField,
    User,
)
from stint.schema.automation import normalized_rule_payload
from stint.schema.automation_builders import _has_smart_value, _render_component, _RenderCtx, render_typed_rule


def _severity() -> CustomField:
    return CustomField(alias="severity", name="Severity", type=SelectField, options=["Low", "High"])


def _note() -> CustomField:
    return CustomField(alias="note", name="Note", type=TextField)


def test_typed_rule_renders_pinned_wire_shapes() -> None:
    severity = _severity()
    rule = AutomationRule(
        alias="restore_severity",
        name="Restore severity",
        trigger=FieldChanged(fields=[severity], actions=["edit"]),
        components=[
            InitiatorNotIn([Group("ops"), User("svc@example.com"), ProjectRole("Administrators")]),
            EditIssue(operations=[SetField(severity, Smart("{{fieldChange.from}}"))]),
            Comment("reverted"),
        ],
        refs={"severity": severity},
    )
    payload = rule.payload_data
    assert payload["trigger"]["type"] == "jira.issue.field.changed"
    assert payload["trigger"]["schemaVersion"] == 2
    assert payload["trigger"]["value"] == {
        "changeType": "ANY_CHANGE",
        "fields": [{"value": "{{stint.field.severity}}", "type": "field"}],
        "actions": ["edit"],
    }
    types = [component["type"] for component in payload["components"]]
    assert types == [
        "jira.user.condition",
        "jira.user.condition",
        "jira.user.condition",
        "jira.issue.edit",
        "jira.issue.comment",
    ]
    user_checks = [component["value"]["conditions"][0]["check"] for component in payload["components"][:3]]
    assert user_checks == ["USER_IS_NOT", "NOT_IN_GROUP", "NOT_IN_ROLE"]
    edit = payload["components"][3]
    assert edit["schemaVersion"] == 12
    assert edit["value"]["operations"] == [
        {
            "field": {"type": "ID", "value": "{{stint.field.severity}}"},
            "fieldType": SelectField.jira_type_id,
            "type": "SET",
            "value": {"type": "SMART", "value": "{{fieldChange.from}}"},
        }
    ]
    assert edit["value"]["advancedFields"] is None
    assert edit["value"]["sendNotifications"] is False
    comment = payload["components"][4]
    assert comment["schemaVersion"] == 2
    assert comment["value"]["comment"] == "reverted"
    assert comment["value"]["commentVisibility"] is None
    assert rule.ref_specs() == [
        ("severity", "field", "severity"),
        ("ops", "group", "ops"),
        ("svc@example.com", "user", "svc@example.com"),
        ("Administrators", "role", "Administrators"),
    ]
    assert normalized_rule_payload(payload, is_guard=False)["trigger"]["type"] == "jira.issue.field.changed"


def test_escape_hatch_payload_still_loads(tmp_path: Any) -> None:
    path = tmp_path / "rule.json"
    path.write_text(json.dumps({"name": "captured", "trigger": {"type": "jira.issue.event.trigger:updated"}}))
    rule = AutomationRule(alias="captured", payload=path)
    assert rule.payload_data["name"] == "captured"
    assert rule.trigger is None
    assert rule.components == []


def test_text_system_and_array_set_field_shapes() -> None:
    note = _note()
    multi = CustomField(alias="tags", name="Tags", type=MultiSelectField, options=["a", "b"])
    rule = AutomationRule(
        alias="shapes",
        trigger=FieldChanged(fields=["Summary", note], change_type="VALUE_CHANGED", actions=["edit", "transition"]),
        components=[
            EditIssue(
                operations=[
                    SetField("summary", "{{issue.summary}}"),
                    SetField(note, "plain"),
                    SetField(multi, [Smart("{{fieldChange.fromString}}"), Id("101"), "raw"]),
                    SetField(note, "x"),
                ]
            )
        ],
    )
    operations = rule.payload_data["components"][0]["value"]["operations"]
    assert operations[0]["field"] == {"type": "ID", "value": "summary"}
    assert operations[0]["fieldType"] == "summary"
    assert operations[0]["value"] == "{{issue.summary}}"
    assert operations[1]["value"] == "plain"
    assert operations[2]["value"] == [
        {"type": "SMART", "value": "{{fieldChange.fromString}}"},
        {"type": "ID", "value": "101"},
        "raw",
    ]
    assert rule.payload_data["trigger"]["value"]["fields"][0] == {"value": "summary", "type": "field"}


def test_if_block_and_comment_visibility() -> None:
    rule = AutomationRule(
        alias="gated",
        trigger=FieldChanged(fields=["priority"]),
        components=[
            IfBlock(
                match="ANY",
                conditions=[InitiatorNotIn([Group("blocked")])],
                children=[
                    Comment("nope", visibility=Group("auditors"), public=True, send_notifications=False, add_once=True),
                    IfBlock(
                        conditions=[InitiatorNotIn([User("other@example.com")])],
                        children=[Comment("nested")],
                    ),
                ],
            )
        ],
    )
    container = rule.payload_data["components"][0]
    assert container["type"] == "jira.condition.container.block"
    assert container["value"] is None
    if_block = container["children"][0]
    assert if_block["component"] == "CONDITION_BLOCK"
    assert if_block["type"] == "jira.condition.if.block"
    assert if_block["value"] == {"conditionMatchType": "ANY"}
    assert if_block["conditions"][0]["type"] == "jira.user.condition"
    comment = if_block["children"][0]
    assert comment["value"]["commentVisibility"] == {"type": "GROUP", "value": "{{stint.group.auditors}}"}
    assert comment["value"]["publicComment"] is True
    nested = if_block["children"][1]
    assert nested["type"] == "jira.condition.container.block"


def test_edit_issue_literal_advanced_fields() -> None:
    note = _note()
    rule = AutomationRule(
        alias="advanced",
        trigger=FieldChanged(fields=[note]),
        components=[EditIssue(advanced_fields={"summary": "Hello"})],
    )
    advanced = json.loads(rule.payload_data["components"][0]["value"]["advancedFields"])
    assert advanced == {"fields": {"summary": "Hello"}}


def test_role_comment_visibility() -> None:
    rule = AutomationRule(
        alias="role_comment",
        trigger=FieldChanged(fields=["priority"]),
        components=[Comment("secret", visibility=ProjectRole("Administrators"))],
    )
    visibility = rule.payload_data["components"][0]["value"]["commentVisibility"]
    assert visibility == {"type": "ROLE", "value": "{{stint.role.Administrators}}"}


def test_typed_rule_rejects_mixed_and_unknown_builders() -> None:
    severity = _severity()
    with pytest.raises(RegistryError, match="trigger must be FieldChanged"):
        AutomationRule(alias="bad_trigger", trigger=Comment("x"), components=[Comment("x")])
    with pytest.raises(RegistryError, match="at least one condition or action"):
        AutomationRule(alias="no_components", trigger=FieldChanged(fields=[severity]), components=[])
    with pytest.raises(RegistryError, match="FieldChanged is a trigger"):
        AutomationRule(
            alias="trigger_in_components",
            trigger=FieldChanged(fields=[severity]),
            components=[FieldChanged(fields=[severity])],
        )
    with pytest.raises(RegistryError, match="unknown component"):
        AutomationRule(
            alias="dict_component",
            trigger=FieldChanged(fields=[severity]),
            components=[{"type": "jira.issue.comment"}],
        )


def test_builder_declaration_validation() -> None:
    severity = _severity()
    note = _note()
    labels = CustomField(alias="labs", name="Labs", type=LabelsField)
    with pytest.raises(RegistryError, match="at least one field"):
        FieldChanged(fields=[])
    with pytest.raises(RegistryError, match="change_type"):
        FieldChanged(fields=[severity], change_type="SOMETIMES")
    with pytest.raises(RegistryError, match="non-empty list"):
        FieldChanged(fields=[severity], actions=[])
    with pytest.raises(RegistryError, match="not supported"):
        FieldChanged(fields=[severity], actions=["archive"])
    with pytest.raises(RegistryError, match="at least one User"):
        InitiatorNotIn([])
    with pytest.raises(RegistryError, match="User, Group, or ProjectRole"):
        InitiatorNotIn([severity])  # type: ignore[list-item]
    with pytest.raises(RegistryError, match="User, Group, or ProjectRole"):
        InitiatorNotIn(["summary"])  # system field is a valid ref, but not a writer
    with pytest.raises(RegistryError, match="User, Group, or ProjectRole"):
        InitiatorNotIn([123])  # type: ignore[list-item]
    with pytest.raises(RegistryError, match="non-empty template"):
        Smart("")
    with pytest.raises(RegistryError, match="non-empty identifier"):
        Id("")
    with pytest.raises(RegistryError, match="cannot carry a smart value"):
        Id("{{fieldChange.from}}")
    with pytest.raises(RegistryError, match="operations or advanced_fields"):
        EditIssue()
    with pytest.raises(RegistryError, match="SetField instances"):
        EditIssue(operations=["nope"])  # type: ignore[list-item]
    with pytest.raises(RegistryError, match="operations or advanced_fields"):
        EditIssue(advanced_fields={})
    with pytest.raises(RegistryError, match="non-empty dict"):
        EditIssue(operations=[SetField(note, "x")], advanced_fields={})
    with pytest.raises(RegistryError, match="non-empty dict"):
        EditIssue(advanced_fields=["summary"])  # type: ignore[arg-type]
    with pytest.raises(RegistryError, match="cannot carry a smart value"):
        EditIssue(advanced_fields={"summary": "{{issue.summary}}"})
    with pytest.raises(RegistryError, match="cannot carry a smart value"):
        EditIssue(advanced_fields={"summary": ["{{issue.summary}}"]})
    with pytest.raises(RegistryError, match="cannot carry a smart value"):
        EditIssue(advanced_fields={"summary": {"text": "{{issue.summary}}"}})
    with pytest.raises(RegistryError, match="non-empty"):
        Comment("  ")
    with pytest.raises(RegistryError, match="Group or ProjectRole"):
        Comment("x", visibility=User("a@b.c"))
    with pytest.raises(RegistryError, match="match"):
        IfBlock(conditions=[InitiatorNotIn([Group("g")])], children=[Comment("x")], match="SOME")
    with pytest.raises(RegistryError, match="at least one condition"):
        IfBlock(conditions=[], children=[Comment("x")])
    with pytest.raises(RegistryError, match="at least one child"):
        IfBlock(conditions=[InitiatorNotIn([Group("g")])], children=[])
    with pytest.raises(RegistryError, match="InitiatorNotIn"):
        IfBlock(conditions=[Comment("x")], children=[Comment("x")])  # type: ignore[list-item]
    with pytest.raises(RegistryError, match="EditIssue, Comment, or IfBlock"):
        IfBlock(conditions=[InitiatorNotIn([Group("g")])], children=[InitiatorNotIn([Group("g")])])
    with pytest.raises(RegistryError, match="labels field"):
        AutomationRule(
            alias="labels_op",
            trigger=FieldChanged(fields=[labels]),
            components=[EditIssue(operations=[SetField(labels, "x")])],
        )
    with pytest.raises(RegistryError, match="labels field"):
        AutomationRule(
            alias="system_labels_op",
            trigger=FieldChanged(fields=["labels"]),
            components=[EditIssue(operations=[SetField("labels", "x")])],
        )
    with pytest.raises(RegistryError, match="string-backed"):
        AutomationRule(
            alias="text_smart",
            trigger=FieldChanged(fields=[note]),
            components=[EditIssue(operations=[SetField(note, Smart("{{fieldChange.fromString}}"))])],
        )
    with pytest.raises(RegistryError, match="text value is empty"):
        AutomationRule(
            alias="text_empty",
            trigger=FieldChanged(fields=[note]),
            components=[EditIssue(operations=[SetField(note, "")])],
        )
    with pytest.raises(RegistryError, match="array-typed"):
        AutomationRule(
            alias="array_scalar",
            trigger=FieldChanged(fields=["components"]),
            components=[EditIssue(operations=[SetField("components", Smart("{{fieldChange.from}}"))])],
        )
    with pytest.raises(RegistryError, match="list items"):
        AutomationRule(
            alias="array_bad_item",
            trigger=FieldChanged(fields=["components"]),
            components=[EditIssue(operations=[SetField("components", [1])])],
        )
    with pytest.raises(RegistryError, match="id-backed"):
        AutomationRule(
            alias="scalar_string",
            trigger=FieldChanged(fields=[severity]),
            components=[EditIssue(operations=[SetField(severity, "Low")])],
        )
    with pytest.raises(RegistryError, match="CustomField or a system field name"):
        AutomationRule(
            alias="bad_field",
            trigger=FieldChanged(fields=[123]),  # type: ignore[list-item]
            components=[Comment("x")],
        )
    with pytest.raises(RegistryError, match="CustomField or a system field name"):
        AutomationRule(
            alias="blank_field",
            trigger=FieldChanged(fields=["  "]),
            components=[Comment("x")],
        )
    with pytest.raises(RegistryError, match="already bound"):
        AutomationRule(
            alias="ref_conflict",
            trigger=FieldChanged(fields=[severity]),
            components=[Comment("x")],
            refs={"severity": User("other@example.com")},
        )
    with pytest.raises(RegistryError, match="unknown stint refs"):
        AutomationRule(
            alias="missing_ref",
            trigger=FieldChanged(fields=["priority"]),
            components=[Comment("see {{stint.field.missing}}")],
        )
    with pytest.raises(RegistryError, match="does not match"):
        AutomationRule(
            alias="kind_mismatch",
            trigger=FieldChanged(fields=["priority"]),
            components=[Comment("see {{stint.user.severity}}")],
            refs={"severity": severity},
        )
    with pytest.raises(RegistryError, match="system field names"):
        EditIssue(advanced_fields={1: "x"})  # type: ignore[dict-item]
    with pytest.raises(RegistryError, match="system field names"):
        EditIssue(advanced_fields={"  ": "x"})


def test_render_typed_rule_reuses_explicit_ref_names() -> None:
    severity = _severity()
    payload, refs = render_typed_rule(
        alias="reuse",
        name="reuse",
        description="",
        trigger=FieldChanged(fields=[severity]),
        components=[EditIssue(operations=[SetField(severity, Id("5"))])],
        refs={"sev": severity},
    )
    assert refs["sev"] is severity
    assert payload["trigger"]["value"]["fields"][0]["value"] == "{{stint.field.sev}}"
    assert payload["components"][0]["value"]["operations"][0]["value"] == {"type": "ID", "value": "5"}


def test_system_array_and_scalar_id_fields() -> None:
    rule = AutomationRule(
        alias="system_shapes",
        trigger=FieldChanged(fields=["Fix Versions", "priority"]),
        components=[
            EditIssue(
                operations=[
                    SetField("Fix Versions", [Smart('{{fieldChange.fromString.split(", ")}}')]),
                    SetField("priority", Id("1")),
                    SetField("labels-not", Id("x")),
                ]
            )
        ],
    )
    # "labels-not" is treated as a scalar system field id, not labels.
    operations = rule.payload_data["components"][0]["value"]["operations"]
    assert operations[0]["fieldType"] == "fixversions"
    assert operations[1]["value"] == {"type": "ID", "value": "1"}
    assert operations[2]["field"]["value"] == "labels-not"


def test_smart_value_walker_and_unsupported_render() -> None:
    assert _has_smart_value(1) is False
    assert _has_smart_value(["ok", "{{issue.summary}}"]) is True
    ctx = _RenderCtx(alias="x", refs={})
    with pytest.raises(RegistryError, match="unsupported Automation component"):
        _render_component(object(), ctx)
    rule = AutomationRule(
        alias="literal_advanced_ok",
        trigger=FieldChanged(fields=["priority"]),
        components=[EditIssue(advanced_fields={"summary": 1})],
    )
    assert json.loads(rule.payload_data["components"][0]["value"]["advancedFields"]) == {"fields": {"summary": 1}}
    gated = AutomationRule(
        alias="if_edit",
        trigger=FieldChanged(fields=["priority"]),
        components=[
            IfBlock(
                conditions=[InitiatorNotIn([Group("ops")])],
                children=[EditIssue(operations=[SetField("priority", Id("1"))])],
            )
        ],
    )
    assert gated.payload_data["components"][0]["children"][0]["children"][0]["type"] == "jira.issue.edit"
