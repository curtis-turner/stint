"""Typed builders for the common Jira Automation component shapes.

These cover the shapes issue #65 names: the Field-value-changed trigger,
the user condition plus if-block/container wrappers, Edit issue operations
(field by ID, ``SMART``/``ID`` values, ``fieldType``), and Comment. They
render the pinned wire shapes from ``notes/automation_api_research.md``.
The raw ``AutomationRule(payload=...)`` escape hatch stays for the long
tail of the Automation catalog.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from stint.exceptions import RegistryError
from stint.fields import (
    CheckboxesField,
    CustomField,
    DateField,
    DateTimeField,
    LabelsField,
    MultiGroupField,
    MultiSelectField,
    MultiUserField,
    MultiVersionField,
    NumberField,
    ReadOnlyField,
    TextAreaField,
    TextField,
    URLField,
    jira_system_field_id,
)
from stint.schema.automation import (
    ACTION_COMMENT,
    ACTION_EDIT_ISSUE,
    CHECK_NOT_IN_GROUP,
    CHECK_NOT_IN_ROLE,
    CHECK_USER_IS_NOT,
    CONDITION_CONTAINER_BLOCK,
    CONDITION_IF_BLOCK,
    CONDITION_USER,
    CONDITION_USER_SCHEMA_VERSION,
    TRIGGER_FIELD_CHANGED,
    _ref_spec,
    ref_placeholder,
)
from stint.schema.roles import Group, User

__all__ = [
    "Comment",
    "EditIssue",
    "FieldChanged",
    "Id",
    "IfBlock",
    "InitiatorNotIn",
    "SetField",
    "Smart",
    "render_typed_rule",
]

_SMART_SPAN = re.compile(r"\{\{[^{}]*\}\}")
_CHANGE_TYPES = frozenset({"ANY_CHANGE", "VALUE_ADDED", "VALUE_DELETED", "VALUE_CHANGED"})
_TRIGGER_ACTIONS = frozenset({"create", "edit", "assign", "transition"})
_MATCH_TYPES = frozenset({"ALL", "ANY"})
_STRING_BACKED_FIELD_TYPES: frozenset[type] = frozenset(
    {TextField, TextAreaField, URLField, NumberField, DateField, DateTimeField, ReadOnlyField}
)
_ARRAY_FIELD_TYPES: frozenset[type] = frozenset(
    {MultiSelectField, CheckboxesField, MultiUserField, MultiGroupField, MultiVersionField}
)
_SYSTEM_TEXT_FIELDS: frozenset[str] = frozenset({"summary", "description", "environment", "duedate"})
_SYSTEM_ARRAY_FIELDS: frozenset[str] = frozenset({"fixversions", "components"})
_PLACEHOLDER_RE = re.compile(r"\{\{stint\.([a-z]+)\.([^{}]+?)\}\}")


def _has_smart_value(value: Any) -> bool:
    if isinstance(value, str):
        return _SMART_SPAN.search(value) is not None
    if isinstance(value, dict):
        return any(_has_smart_value(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_smart_value(item) for item in value)
    return False


def _component_shell(*, component: str, schema_version: int, type_: str, value: Any) -> dict[str, Any]:
    return {
        "component": component,
        "parentId": None,
        "conditionParentId": None,
        "schemaVersion": schema_version,
        "type": type_,
        "value": value,
        "children": [],
        "conditions": [],
        "connectionId": None,
    }


@dataclass
class _RenderCtx:
    """Collects refs while builders render placeholders."""

    alias: str
    refs: dict[str, Any]

    def remember(self, obj: Any) -> str:
        for name, value in self.refs.items():
            if value is obj or value == obj:
                return str(name)
        kind, declared = _ref_spec(obj)
        name = obj.alias if kind == "field" else declared
        existing = self.refs.get(name)
        if existing is not None and existing is not obj and existing != obj:
            raise RegistryError(
                f"AutomationRule {self.alias!r}: ref {name!r} is already bound to {existing!r}, "
                f"cannot also bind {obj!r}"
            )
        self.refs[name] = obj
        return name

    def field_wire(self, field_ref: CustomField | str) -> tuple[str, str, str]:
        """Return (wire field id or placeholder, fieldType, restore kind)."""
        if isinstance(field_ref, CustomField):
            name = self.remember(field_ref)
            wire = ref_placeholder("field", name)
            field_type = field_ref.type.jira_type_id
            if field_ref.type is LabelsField:
                kind = "labels"
            elif field_ref.type in _ARRAY_FIELD_TYPES:
                kind = "array"
            elif field_ref.type in _STRING_BACKED_FIELD_TYPES:
                kind = "text"
            else:
                kind = "scalar"
            return wire, field_type, kind
        if not isinstance(field_ref, str) or not field_ref.strip():
            raise RegistryError(
                f"AutomationRule {self.alias!r}: field references must be a CustomField or a system field name, "
                f"got {field_ref!r}"
            )
        system_id = jira_system_field_id(field_ref)
        if system_id == "labels":
            kind = "labels"
        elif system_id in _SYSTEM_ARRAY_FIELDS:
            kind = "array"
        elif system_id in _SYSTEM_TEXT_FIELDS:
            kind = "text"
        else:
            kind = "scalar"
        return system_id, system_id, kind


@dataclass(frozen=True)
class Smart:
    """An Edit-issue operations value typed ``SMART`` (a smart-value template)."""

    value: str

    def __post_init__(self) -> None:
        if not self.value or not str(self.value).strip():
            raise RegistryError("Smart value must be a non-empty template")


@dataclass(frozen=True)
class Id:
    """An Edit-issue operations value typed ``ID`` (an option id, accountId, ...).

    A smart value in an ``ID`` slot saves and then silently never executes
    (measured live). ``Id`` rejects templates at declaration.
    """

    value: str

    def __post_init__(self) -> None:
        if not self.value or not str(self.value).strip():
            raise RegistryError("Id value must be a non-empty identifier")
        if _has_smart_value(self.value):
            raise RegistryError(
                "Id value cannot carry a smart value — an operations entry typed ID holding "
                "{{...}} saves and then silently never executes. Use Smart(...) instead."
            )


def _render_scalar_value(value: Any, *, kind: str, alias: str, field_label: str) -> Any:
    if kind == "text":
        if isinstance(value, str):
            if not value:
                raise RegistryError(f"AutomationRule {alias!r}: SetField {field_label!r} text value is empty")
            return value
        raise RegistryError(
            f"AutomationRule {alias!r}: SetField {field_label!r} is string-backed, so the operations "
            f"value must be a bare string (smart values included). A SMART or ID object is rejected "
            f"at create for these fields."
        )
    if kind == "array":
        if not isinstance(value, list) or not value:
            raise RegistryError(
                f"AutomationRule {alias!r}: SetField {field_label!r} is array-typed, so the operations "
                f"value must be a non-empty list"
            )
        return [_render_array_item(item, alias=alias, field_label=field_label) for item in value]
    if isinstance(value, Smart):
        return {"type": "SMART", "value": value.value}
    if isinstance(value, Id):
        return {"type": "ID", "value": value.value}
    raise RegistryError(
        f"AutomationRule {alias!r}: SetField {field_label!r} is id-backed, so the operations value "
        f"must be Smart(...) or Id(...). A bare string is rejected at create for these fields."
    )


def _render_array_item(item: Any, *, alias: str, field_label: str) -> Any:
    if isinstance(item, Smart):
        return {"type": "SMART", "value": item.value}
    if isinstance(item, Id):
        return {"type": "ID", "value": item.value}
    if isinstance(item, str) and item:
        return item
    raise RegistryError(
        f"AutomationRule {alias!r}: SetField {field_label!r} list items must be "
        f"Smart(...), Id(...), or a non-empty string"
    )


@dataclass
class SetField:
    """One Edit-issue ``operations`` SET, field referenced by ID."""

    field: CustomField | str
    value: Any

    def render(self, ctx: _RenderCtx) -> dict[str, Any]:
        wire, field_type, kind = ctx.field_wire(self.field)
        label = self.field.alias if isinstance(self.field, CustomField) else str(self.field)
        if kind == "labels":
            raise RegistryError(
                f"AutomationRule {ctx.alias!r}: labels field {label!r} cannot be set through an "
                f"operations entry — every operation form is rejected or silently dead. Use the "
                f"payload escape hatch with the advancedFields restore form."
            )
        return {
            "field": {"type": "ID", "value": wire},
            "fieldType": field_type,
            "type": "SET",
            "value": _render_scalar_value(self.value, kind=kind, alias=ctx.alias, field_label=label),
        }


@dataclass
class FieldChanged:
    """Trigger ``jira.issue.field.changed``."""

    fields: list[Any]
    change_type: str = "ANY_CHANGE"
    actions: list[str] = field(default_factory=lambda: ["edit"])

    def __post_init__(self) -> None:
        if not self.fields:
            raise RegistryError("FieldChanged requires at least one field")
        if self.change_type not in _CHANGE_TYPES:
            raise RegistryError(f"FieldChanged change_type {self.change_type!r} is not one of {sorted(_CHANGE_TYPES)}")
        if not self.actions:
            raise RegistryError("FieldChanged actions must be a non-empty list")
        unknown = [action for action in self.actions if action not in _TRIGGER_ACTIONS]
        if unknown:
            raise RegistryError(
                f"FieldChanged actions {unknown} are not supported; expected a subset of {sorted(_TRIGGER_ACTIONS)}"
            )

    def render(self, ctx: _RenderCtx) -> dict[str, Any]:
        trigger_fields = []
        for field_ref in self.fields:
            wire, _field_type, _kind = ctx.field_wire(field_ref)
            trigger_fields.append({"value": wire, "type": "field"})
        return _component_shell(
            component="TRIGGER",
            schema_version=2,
            type_=TRIGGER_FIELD_CHANGED,
            value={
                "changeType": self.change_type,
                "fields": trigger_fields,
                "actions": list(self.actions),
            },
        )


@dataclass
class InitiatorNotIn:
    """User condition: the initiator is not one of the given writers.

    Mixed writer kinds expand to one condition component per kind. This
    build 500s when different checks share one component's conditions list;
    chained components AND implicitly.
    """

    writers: list[User | Group | Any]

    def __post_init__(self) -> None:
        if not self.writers:
            raise RegistryError("InitiatorNotIn requires at least one User, Group, or ProjectRole")
        for writer in self.writers:
            try:
                kind, _declared = _ref_spec(writer)
            except RegistryError as e:
                raise RegistryError(
                    f"InitiatorNotIn writers must be User, Group, or ProjectRole, got {writer!r}"
                ) from e
            if kind not in {"user", "group", "role"}:
                raise RegistryError(f"InitiatorNotIn writers must be User, Group, or ProjectRole, got {writer!r}")

    def render(self, ctx: _RenderCtx) -> list[dict[str, Any]]:
        grouped: dict[str, list[dict[str, str]]] = {}
        checks = {"user": CHECK_USER_IS_NOT, "group": CHECK_NOT_IN_GROUP, "role": CHECK_NOT_IN_ROLE}
        for writer in self.writers:
            kind, _declared = _ref_spec(writer)
            name = ctx.remember(writer)
            grouped.setdefault(kind, []).append({"type": "ID", "value": ref_placeholder(kind, name)})
        components: list[dict[str, Any]] = []
        for kind in ("user", "group", "role"):
            criteria = grouped.get(kind)
            if not criteria:
                continue
            components.append(
                _component_shell(
                    component="CONDITION",
                    schema_version=CONDITION_USER_SCHEMA_VERSION,
                    type_=CONDITION_USER,
                    value={
                        "conditions": [{"field": "initiator", "check": checks[kind], "criteria": criteria}],
                        "operator": "OR",
                    },
                )
            )
        return components


@dataclass
class EditIssue:
    """Action ``jira.issue.edit`` in the operations form."""

    operations: list[Any] = field(default_factory=list)
    send_notifications: bool = False
    advanced_fields: Any = None

    def __post_init__(self) -> None:
        if not self.operations and not self.advanced_fields:
            raise RegistryError("EditIssue requires operations or advanced_fields")
        for operation in self.operations:
            if not isinstance(operation, SetField):
                raise RegistryError(f"EditIssue operations must be SetField instances, got {operation!r}")
        if self.advanced_fields is not None:
            if not isinstance(self.advanced_fields, dict) or not self.advanced_fields:
                raise RegistryError("EditIssue advanced_fields must be a non-empty dict of field writes")
            if any(not isinstance(key, str) or not key.strip() for key in self.advanced_fields):
                raise RegistryError("EditIssue advanced_fields keys must be system field names")
            if _has_smart_value(self.advanced_fields):
                raise RegistryError(
                    "EditIssue advanced_fields cannot carry a smart value — that form saves ENABLED "
                    "and the action silently never executes. Use operations with Smart(...) instead."
                )

    def render(self, ctx: _RenderCtx) -> dict[str, Any]:
        rendered_ops = [operation.render(ctx) for operation in self.operations]
        advanced = None
        if self.advanced_fields:
            wired: dict[str, Any] = {}
            for field_ref, value in self.advanced_fields.items():
                wire, _field_type, _kind = ctx.field_wire(field_ref)
                wired[wire] = value
            advanced = json.dumps({"fields": wired})
        return _component_shell(
            component="ACTION",
            schema_version=12,
            type_=ACTION_EDIT_ISSUE,
            value={
                "operations": rendered_ops,
                "advancedFields": advanced,
                "sendNotifications": self.send_notifications,
            },
        )


@dataclass
class Comment:
    """Action ``jira.issue.comment``."""

    text: str
    send_notifications: bool = True
    public: bool = False
    visibility: Group | Any | None = None
    add_once: bool = False

    def __post_init__(self) -> None:
        if not self.text or not str(self.text).strip():
            raise RegistryError("Comment text must be non-empty")
        if self.visibility is not None:
            kind = type(self.visibility).__name__
            if kind not in ("Group", "ProjectRole"):
                raise RegistryError(f"Comment visibility must be a Group or ProjectRole, got {self.visibility!r}")

    def render(self, ctx: _RenderCtx) -> dict[str, Any]:
        visibility = None
        if self.visibility is not None:
            kind = "role" if type(self.visibility).__name__ == "ProjectRole" else "group"
            name = ctx.remember(self.visibility)
            visibility = {"type": kind.upper(), "value": ref_placeholder(kind, name)}
        return _component_shell(
            component="ACTION",
            schema_version=2,
            type_=ACTION_COMMENT,
            value={
                "comment": self.text,
                "publicComment": self.public,
                "commentVisibility": visibility,
                "sendNotifications": self.send_notifications,
                "addCommentOnce": self.add_once,
            },
        )


_CONDITION_TYPES = (InitiatorNotIn,)
_ACTION_TYPES = (EditIssue, Comment)
_CHILD_TYPES = (EditIssue, Comment)


@dataclass
class IfBlock:
    """If-block wrapped in ``jira.condition.container.block``.

    Renders the container whose child is ``jira.condition.if.block`` with
    ``conditionMatchType`` ``ALL`` or ``ANY``. Conditions sit on the if-block;
    actions sit in its children.
    """

    conditions: list[Any]
    children: list[Any]
    match: str = "ALL"

    def __post_init__(self) -> None:
        if self.match not in _MATCH_TYPES:
            raise RegistryError(f"IfBlock match {self.match!r} is not one of {sorted(_MATCH_TYPES)}")
        if not self.conditions:
            raise RegistryError("IfBlock requires at least one condition")
        if not self.children:
            raise RegistryError("IfBlock requires at least one child action")
        for condition in self.conditions:
            if not isinstance(condition, _CONDITION_TYPES):
                raise RegistryError(f"IfBlock conditions must be InitiatorNotIn, got {condition!r}")
        for child in self.children:
            if not isinstance(child, (*_CHILD_TYPES, IfBlock)):
                raise RegistryError(f"IfBlock children must be EditIssue, Comment, or IfBlock, got {child!r}")

    def render(self, ctx: _RenderCtx) -> dict[str, Any]:
        rendered_conditions: list[dict[str, Any]] = []
        for condition in self.conditions:
            rendered_conditions.extend(condition.render(ctx))
        rendered_children = [_render_component(child, ctx) for child in self.children]
        if_block = _component_shell(
            component="CONDITION_BLOCK",
            schema_version=1,
            type_=CONDITION_IF_BLOCK,
            value={"conditionMatchType": self.match},
        )
        if_block["conditions"] = rendered_conditions
        if_block["children"] = rendered_children
        container = _component_shell(
            component="CONDITION",
            schema_version=1,
            type_=CONDITION_CONTAINER_BLOCK,
            value=None,
        )
        container["children"] = [if_block]
        return container


_TOP_LEVEL_TYPES = (InitiatorNotIn, EditIssue, Comment, IfBlock)


def _render_component(component: Any, ctx: _RenderCtx) -> dict[str, Any]:
    if isinstance(component, IfBlock):
        return component.render(ctx)
    if isinstance(component, _ACTION_TYPES):
        return component.render(ctx)
    raise RegistryError(f"unsupported Automation component builder {component!r}")


def _assert_known_placeholders(payload: dict[str, Any], refs: dict[str, Any], *, alias: str) -> None:
    missing: list[str] = []

    def _walk(node: Any) -> None:
        if isinstance(node, str):
            for match in _PLACEHOLDER_RE.finditer(node):
                kind, name = match.group(1), match.group(2)
                if name not in refs:
                    missing.append(match.group(0))
                    continue
                ref_kind, _declared = _ref_spec(refs[name])
                if ref_kind != kind:
                    raise RegistryError(
                        f"AutomationRule {alias!r}: placeholder {match.group(0)} does not match "
                        f"refs[{name!r}] kind {ref_kind!r}"
                    )
        elif isinstance(node, dict):
            for key, value in node.items():
                _walk(key)
                _walk(value)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(payload)
    if missing:
        raise RegistryError(
            f"AutomationRule {alias!r}: unknown stint refs {sorted(set(missing))} — add them to refs= "
            f"or use declared field/writer objects in the builders"
        )


def render_typed_rule(
    *,
    alias: str,
    name: str,
    description: str,
    trigger: Any,
    components: list[Any],
    refs: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Render typed builders to the pinned rule payload and merged refs."""
    if not isinstance(trigger, FieldChanged):
        raise RegistryError(
            f"AutomationRule {alias!r}: trigger must be FieldChanged, got {type(trigger).__name__}. "
            f"Other triggers stay on the payload escape hatch."
        )
    if not components:
        raise RegistryError(f"AutomationRule {alias!r}: typed components must include at least one condition or action")
    merged = dict(refs)
    ctx = _RenderCtx(alias=alias, refs=merged)
    rendered_components: list[dict[str, Any]] = []
    for component in components:
        if isinstance(component, FieldChanged):
            raise RegistryError(f"AutomationRule {alias!r}: FieldChanged is a trigger, not a component")
        if isinstance(component, InitiatorNotIn):
            rendered_components.extend(component.render(ctx))
            continue
        if isinstance(component, _TOP_LEVEL_TYPES):
            rendered_components.append(_render_component(component, ctx))
            continue
        raise RegistryError(
            f"AutomationRule {alias!r}: unknown component {component!r}. Use the typed builders "
            f"(InitiatorNotIn, EditIssue, Comment, IfBlock) or the payload escape hatch."
        )
    payload = {
        "name": name,
        "description": description,
        "trigger": trigger.render(ctx),
        "components": rendered_components,
        "canOtherRuleTrigger": False,
        "notifyOnError": "FIRSTERROR",
        "labels": [],
        "writeAccessType": "UNRESTRICTED",
    }
    _assert_known_placeholders(payload, merged, alias=alias)
    return payload, merged
