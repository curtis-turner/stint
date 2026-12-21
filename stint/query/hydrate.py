"""Hydrate a Jira issue JSON payload into a Pydantic model instance.

The session needs to map each Pydantic attribute back to its slot in
``issue["fields"]``. For CustomField-linked attributes, the slot key is the
``customfield_X`` id resolved via the state file. For system fields, the
slot key is the attribute name itself (``summary``, ``description``, etc.).

The shape of each value also varies:
  - select / multiselect: ``{"value": "S1", "id": "100"}`` → extract ``.value``
  - reporter / assignee: ``{"accountId": "..."}`` (``name`` tolerated as a
    read fallback)
  - priority: ``{"name": "High"}``
  - text fields: bare string

For 0.1, hydration handled the common cases; datetime coercion and ADF
parsing are implemented below (see ``_coerce_system_field`` and the
``SYSTEM_TEXT_FIELDS`` branch).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, TypeVar

from stint.fields import (
    _LIST_OF_NAME_SYSTEM_FIELDS,
    CascadingSelectField,
    CheckboxesField,
    GroupField,
    MultiGroupField,
    MultiSelectField,
    MultiUserField,
    MultiVersionField,
    ProjectPickerField,
    RadioButtonsField,
    SelectField,
    TextAreaField,
    UserField,
    VersionField,
    _FieldType,
    jira_system_field_id,
    jira_system_field_wire_id,
)
from stint.query._meta import custom_field_meta
from stint.query.adf import SYSTEM_TEXT_FIELDS, parse_text
from stint.query.fields import custom_field_ids_for_alias, project_key_from_issue_key, resolve_custom_field_id
from stint.schema.issuetype import TimeTracking

if TYPE_CHECKING:
    from stint.schema.issuetype import IssueType
    from stint.state.file import StateFile

M = TypeVar("M", bound="IssueType")


def field_keys_for_model(model: type[IssueType], state: StateFile, *, project_key: str | None = None) -> list[str]:
    """Compute the Jira field keys to request when fetching this model.

    For each Pydantic attribute, returns either the Jira system field name
    or the resolved ``customfield_X`` id. Skips the ``key`` attribute (it
    comes from issue["key"], not issue["fields"]).
    """
    keys: list[str] = []
    for attr_name, field_info in model.model_fields.items():
        if attr_name == "key":
            continue
        cf = custom_field_meta(field_info)
        if cf is None:
            # status_category is not a Jira field of its own: it rides on the
            # status payload (fields.status.statusCategory). Request `status`
            # once for both attributes.
            keys.append("status" if attr_name == "status_category" else jira_system_field_wire_id(attr_name))
            continue
        field_ids = custom_field_ids_for_alias(state, cf.alias, project_key=project_key, model=model)
        if not field_ids:
            # Field not yet recorded in state. Skip — the resulting
            # instance will have the attribute set to its default.
            continue
        keys.extend(field_ids)
    # Dedupe, preserving order (status + status_category both map to status).
    return list(dict.fromkeys(keys))


def hydrate(
    model: type[M],
    issue: dict[str, Any],
    state: StateFile,
) -> M:
    """Construct a model instance from a Jira issue payload.

    Unknown fields and missing-in-payload fields fall back to the Pydantic
    default. The instance is fully validated by Pydantic on construction.
    """
    fields_data = issue.get("fields", {}) or {}
    kwargs: dict[str, Any] = {}
    if "key" in model.model_fields:
        kwargs["key"] = issue.get("key")
    for attr_name, field_info in model.model_fields.items():
        if attr_name == "key":
            continue
        cf = custom_field_meta(field_info)
        if cf is None:
            if attr_name == "status_category":
                # Derived, read-only: fields.status.statusCategory.key
                # ("new" / "indeterminate" / "done"). No payload of its own.
                status_raw = fields_data.get("status")
                if isinstance(status_raw, dict):
                    category = status_raw.get("statusCategory")
                    if isinstance(category, dict) and category.get("key") is not None:
                        kwargs[attr_name] = str(category["key"])
                continue
            raw = fields_data.get(jira_system_field_wire_id(attr_name))
            if raw is None and field_info.is_required():
                continue  # let Pydantic raise if truly required
            kwargs[attr_name] = _coerce_system_field(attr_name, raw)
            continue

        field_id = resolve_custom_field_id(
            state,
            cf.alias,
            project_key=project_key_from_issue_key(issue.get("key")),
            model=model,
        )
        if field_id is None:
            continue
        raw = fields_data.get(field_id)
        if raw is None:
            continue
        kwargs[attr_name] = _coerce_custom_field(cf.type, raw)
    return model(**kwargs)


# ── Coercion helpers ─────────────────────────────────────────────────
def _coerce_system_field(attr_name: str, raw: Any) -> Any:
    """Most system fields are objects with a ``name`` or ``displayName`` key.
    Strings and primitives pass through unchanged."""
    if raw is None:
        return None
    if attr_name == "timetracking" or jira_system_field_id(attr_name) == "timetracking":
        # Live-verified: Jira answers a derived object
        # {"originalEstimate", "remainingEstimate", "*Seconds"}; {} means no
        # tracking is set -> None (keeps read-modify-write baselines stable).
        if isinstance(raw, dict):
            if not raw:
                return None
            return TimeTracking(
                original_estimate=raw.get("originalEstimate"),
                remaining_estimate=raw.get("remainingEstimate"),
            )
        return raw
    if isinstance(raw, list) and jira_system_field_id(attr_name) in _LIST_OF_NAME_SYSTEM_FIELDS:
        # components/fixVersions/versions/affectsVersions answer as a list
        # of objects; the attribute stores the names (the same values the
        # write path takes).
        return [v.get("name") if isinstance(v, dict) else v for v in raw]
    if isinstance(raw, dict):
        # description/environment are ADF documents on Cloud (see
        # adf.SYSTEM_TEXT_FIELDS)
        if attr_name in SYSTEM_TEXT_FIELDS:
            return parse_text(raw)
        # Sub-task parent: fields.parent is {"id": ..., "key": "PROJ-123",
        # "fields": {...}} — the attribute stores the parent issue key.
        if attr_name == "parent":
            return raw.get("key")
        # Common cases:
        #   reporter/assignee/creator: {"name": "...", "accountId": "..."}
        #   priority/status/resolution: {"name": "..."}
        #   issuetype: {"name": "..."}
        if "accountId" in raw:
            return raw["accountId"]
        if "name" in raw:
            return raw["name"]
        if "value" in raw:
            return raw["value"]
        return raw
    return raw


def _coerce_custom_field(field_type: type[_FieldType], raw: Any) -> Any:
    """Custom-field shapes:
    - SelectField / RadioButtonsField:      {"value": "S1", "id": "100"}
    - CascadingSelectField:                 {"value": "P", "child": {"value": "C"}}
      (child optional; returns a (parent, child) tuple — the child element
      is None when no child is set)
    - MultiSelectField / CheckboxesField:   [{"value": "S1"}, {"value": "S2"}]
    - UserField:                            {"name": "..."} or {"accountId": "..."}
    - MultiUserField:                       list of the same shape
    - VersionField / GroupField:            {"name": "..."}
    - MultiVersionField / MultiGroupField:  list of the same shape
    - others (text, labels, url, number, date, datetime): bare scalar/list
    - TextAreaField: bare scalar; Cloud answers an ADF document, parsed
      back to plain text
    """
    if raw is None:
        return None
    if field_type in (SelectField, RadioButtonsField):
        if isinstance(raw, dict):
            return raw.get("value")
        return raw
    if field_type is CascadingSelectField:
        if isinstance(raw, dict):
            child = raw.get("child")
            child_val = child.get("value") if isinstance(child, dict) else None
            return (raw.get("value"), child_val)
        return raw
    if field_type in (MultiSelectField, CheckboxesField):
        if isinstance(raw, list):
            return [v.get("value") if isinstance(v, dict) else v for v in raw]
        return raw
    if field_type is UserField:
        if isinstance(raw, dict):
            return raw.get("accountId") or raw.get("name")
        return raw
    if field_type is MultiUserField:
        if isinstance(raw, list):
            return [v.get("accountId") or v.get("name") if isinstance(v, dict) else v for v in raw]
        return raw
    if field_type in (VersionField, GroupField):
        if isinstance(raw, dict):
            return raw.get("name")
        return raw
    if field_type is ProjectPickerField:
        # Cloud reads answer the full project object; the attribute stores
        # the project key (same key the write path takes).
        if isinstance(raw, dict):
            return raw.get("key") or raw.get("value")
        return raw
    if field_type in (MultiVersionField, MultiGroupField):
        if isinstance(raw, list):
            return [v.get("name") if isinstance(v, dict) else v for v in raw]
        return raw
    if field_type is TextAreaField:
        # Cloud stores textarea values as an ADF document; render it back to
        # plain text so read-modify-write comparisons don't flap. A bare
        # string (never ADF) passes through unchanged.
        if isinstance(raw, dict):
            return parse_text(raw)
        return raw
    return raw
