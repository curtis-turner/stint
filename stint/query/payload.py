"""Construct Jira `{"fields": ...}` payloads from Pydantic model instances.

Cloud-only wire shapes (the DC/v2 branches were removed — the engine only
ever registers ``jira_cloud``).

Per-field-type rules:
  - Text / URL / ReadOnly: bare string
  - TextArea: ADF document (a dict value passes through as raw ADF),
    like the system ``description``
  - Select / RadioButtons: ``{"value": "S1"}``
  - MultiSelect / Checkboxes: ``[{"value": "S1"}, ...]``
  - Labels:        bare list of strings, no ``value`` wrapping: ``["a", "b"]``
  - User:          ``{"accountId": "..."}``
  - MultiUser:     list of the same shape
  - Version:       ``{"name": "1.0"}``
  - MultiVersion:  ``[{"name": "1.0"}, ...]``
  - Group:         ``{"name": "jira-admins"}``
  - MultiGroup:    ``[{"name": "jira-admins"}, ...]``
  - ProjectPicker: ``{"key": "KEY"}``
  - Number:        bare number
  - Date:          ``"YYYY-MM-DD"``
  - DateTime:      ``"YYYY-MM-DDTHH:MM:SS.sss+0000"`` (UTC)
  - System fields (summary, reporter, assignee, priority, description,
    environment, duedate, parent): per-attr

The function emits ``fields`` only for attributes the caller asked for via
``only=`` (used on UPDATE for dirty fields). For INSERT, the caller passes
``only=None`` to include everything that isn't ``key``. Unset optional
fields are skipped only on INSERT; on UPDATE (``only=`` given) an explicit
None is emitted so Jira clears the field.

Insert-specific system fields (project, issuetype) are added by
``build_insert_payload`` based on the model class. ``reporter`` is stripped
from inserts (Jira sets it from the caller identity; see the insert builder).
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any

from stint.exceptions import ConfigurationError
from stint.fields import (
    _LIST_OF_NAME_SYSTEM_FIELDS,
    CascadingSelectField,
    CheckboxesField,
    DateField,
    DateTimeField,
    GroupField,
    LabelsField,
    MultiGroupField,
    MultiSelectField,
    MultiUserField,
    MultiVersionField,
    NumberField,
    ProjectPickerField,
    RadioButtonsField,
    ReadOnlyField,
    SelectField,
    TextAreaField,
    TextField,
    URLField,
    UserField,
    VersionField,
    _FieldType,
    jira_system_field_id,
    jira_system_field_wire_id,
)
from stint.query._meta import custom_field_meta as _custom_field_meta
from stint.query.adf import SYSTEM_TEXT_FIELDS, wrap_plain_text
from stint.query.fields import missing_custom_field_message, project_key_from_issue_key, resolve_custom_field_id
from stint.registry import registry
from stint.state.file import SimpleMapping

if TYPE_CHECKING:
    from pydantic import BaseModel

    from stint.state.file import StateFile

# System attributes that hydrate on reads and must not be written.
_READ_ONLY_SYSTEM_FIELDS = frozenset({"status_category", "created", "updated", "status"})


def build_fields_payload(
    instance: BaseModel,
    state: StateFile,
    *,
    only: set[str] | None = None,
    project_key: str | None = None,
) -> dict[str, Any]:
    """Return the ``fields`` mapping. Caller wraps as ``{"fields": ...}``.

    ``only``: attribute names to include. ``None`` means everything except
    ``key``. Use ``only={...}`` on update with the dirty set; the update path
    also admits explicit ``None`` values (null clears the field in Jira)
    instead of skipping them like the insert path does.
    """
    model = type(instance)
    payload: dict[str, Any] = {}
    for attr_name, field_info in model.model_fields.items():
        if attr_name == "key":
            continue
        if attr_name in _READ_ONLY_SYSTEM_FIELDS:
            # Hydrated for reads; Jira rejects writes. status_category is
            # derived from fields.status. created/updated/status are
            # server-owned (status moves through session.transition()).
            continue
        if only is not None and attr_name not in only:
            continue
        value = getattr(instance, attr_name, None)
        if value is None and not field_info.is_required() and only is None:
            # INSERT path: skip unset optionals to avoid clearing existing
            # Jira data. On UPDATE (`only` is the caller's dirty set) a None
            # is a deliberate clear — emit null, which Jira accepts for most
            # fields.
            continue
        cf = _custom_field_meta(field_info)
        if cf is None:
            _raise_on_shadows_declared_custom_field(model, attr_name, field_info)
            key, val = _emit_system_field(attr_name, value)
            payload[key] = val
            continue
        field_id = resolve_custom_field_id(state, cf.alias, project_key=project_key, model=model)
        if field_id is None:
            message_project = project_key
            if message_project is None:
                projects = tuple(getattr(model, "__projects__", ()) or ())
                if len(projects) == 1:
                    message_project = projects[0]
            raise ConfigurationError(
                "build_fields_payload: " + missing_custom_field_message(state, cf.alias, project_key=message_project)
            )
        if issubclass(cf.type, ReadOnlyField) and (value is not None or only is not None):
            # Live-verified 2026-12-12 (scripts/probe_write_traps.py): Jira
            # rejects writes to a Text Field (read only) custom field even
            # with the field ON the edit screen ("Field 'customfield_NNN'
            # cannot be set") -- on Cloud the type is read-only for the API
            # too. A None on update (deliberate clear) is equally
            # impossible; the raise covers both. Declare the field to
            # reflect and hydrate it; its values are set out-of-band
            # (apps, CSV import, database tooling).
            raise ConfigurationError(
                f"build_fields_payload: {model.__name__}.{attr_name} is a "
                f"ReadOnlyField ({cf.alias!r}); Jira rejects writes to read-only "
                "text fields (even with the field on the edit screen). It is "
                "hydrated on reads; its values are managed out-of-band."
            )
        payload[field_id] = _emit_custom_field(cf.type, value)
    return payload


def _raise_on_shadows_declared_custom_field(model: type[BaseModel], attr_name: str, field_info: Any) -> None:
    """Refuse a payload key that silently shadows a declared CustomField.

    The failure mode (live tenant, 2026-11): a model attribute named like an
    existing CustomField's declaration but WITHOUT ``Annotated[T, cf]`` is
    emitted as a literal system-field key (``test_text_field``) instead of
    resolving to ``customfield_10321`` — Jira answers "Field 'test_text_field'
    cannot be set ... or unknown" and the real bug stays invisible.

    The collision matches on the declaration's *name* and *alias*, compared
    after stripping separators (``TestTextField`` ↔ ``test_text_field``).
    Real system fields are unaffected: they carry no matching declaration.

    There is a second, subtler form of the same failure: the attribute *is*
    Annotated, but with a name that is also the module-level CustomField
    variable's name. Under ``from __future__ import annotations`` the
    annotation string is resolved against the class namespace, where that name
    now holds the attribute's default (``None``), so the metadata is ``[None]``
    and the declaration is lost. Renaming the *variable* (not the attribute)
    fixes it; say so explicitly rather than blaming a missing annotation.
    """

    def _norm(value: str) -> str:
        return value.replace("_", "").replace("-", "").lower()

    shadowed_by_default = any(item is None for item in field_info.metadata)
    target = _norm(attr_name)
    for alias, declared in registry.custom_fields.items():
        if target in (_norm(declared.name), _norm(alias), _norm(alias + "_field")):
            if shadowed_by_default:
                raise ConfigurationError(
                    f"payload builder: attribute {attr_name!r} on {model.__name__!r} "
                    f"is annotated with a name that resolves to None instead of the "
                    f"CustomField {alias!r} ({declared.name!r}): the annotation's "
                    f"second argument has the same name as the attribute itself, so "
                    f"Python finds the attribute's default (None) first. Rename the "
                    f"CustomField *variable* (e.g. {attr_name}_cf or a _field suffix) "
                    f"and annotate with that, leaving the attribute name unchanged."
                )
            raise ConfigurationError(
                f"payload builder: attribute {attr_name!r} on {model.__name__!r} "
                f"matches declared CustomField {alias!r} ({declared.name!r}) but is "
                f"not Annotated with it, so it would be sent to Jira as a literal "
                f"{attr_name!r} field key (Jira rejects it as unknown) instead of "
                f"resolving through the state file. Annotate the attribute: "
                f"{attr_name}: Annotated[<type>, <the CustomField declared as "
                f"{declared.name!r}>] = None"
            )


def build_insert_payload(
    instance: BaseModel,
    state: StateFile,
    *,
    project_key: str,
) -> dict[str, Any]:
    """Build the full POST /issue body. Pulls project + issuetype ids from state.

    ``reporter`` and ``creator`` are never sent on inserts: Jira Cloud
    derives both from the caller's identity at creation and rejects an
    explicit one ("Field 'reporter' cannot be set. It is not on the
    appropriate screen, or unknown" -- live-verified for creator too,
    scripts/probe_write_traps.py 2026-12-12). The model keeps the
    attributes — hydration fills them (as accountIds) when issues are
    read back, and UPDATE payloads (PUT) accept real reporter changes
    (creator is dropped on updates as well; Jira never accepts it).
    """
    model = type(instance)
    fields = build_fields_payload(instance, state, project_key=project_key)
    fields.pop("reporter", None)
    fields.pop("creator", None)

    # Sub-task guard: fail in-payload, before the request. A parentless
    # sub-task create reaches Jira and 400s there; the declared flag makes
    # the failure early and local. A model without __subtask__ (the default)
    # is not affected — parent is then just another optional field.
    if getattr(model, "__subtask__", False) and not fields.get("parent"):
        raise ConfigurationError(
            f"build_insert_payload: {model.__name__!r} declares "
            f'__subtask__ = True but has no parent. Set `parent="<KEY>-<n>"` '
            f"(the parent issue key) on the instance before add()."
        )

    project_mapping = state.projects.get(project_key)
    if project_mapping is None:
        raise ConfigurationError(
            f"build_insert_payload: project {project_key!r} is not in state. "
            f"Run `stint stamp` or `stint upgrade` first."
        )
    fields["project"] = {"key": project_mapping.key}

    issuetype_alias = getattr(model, "__alias__", None)
    if not issuetype_alias:
        raise ConfigurationError(f"build_insert_payload: model {model.__name__!r} has no __alias__")
    it_mapping = None
    # Prefer project-scoped ID for TMP projects
    if project_key in state.tmp_projects:
        for alias_key, wt_id in state.tmp_projects[project_key].worktypes.items():
            if alias_key.lower() == issuetype_alias.lower():
                it_mapping = SimpleMapping(id=wt_id)
                break
    if it_mapping is None:
        it_mapping = next((state.issuetypes[k] for k in state.issuetypes if k.lower() == issuetype_alias.lower()), None)
    if it_mapping is None:
        known = ", ".join(sorted(state.issuetypes)) or "(none)"
        raise ConfigurationError(
            f"build_insert_payload: issuetype {issuetype_alias!r} is not in state. "
            f"Run `stint stamp` or `stint upgrade` first; known issue types: {known}."
        )
    fields["issuetype"] = {"id": it_mapping.id}
    return {"fields": fields}


def build_update_payload(
    instance: BaseModel,
    state: StateFile,
    *,
    dirty: set[str],
) -> dict[str, Any]:
    """Build a PUT /issue/{key} body with only the dirty fields."""
    if "status" in dirty:
        # Jira has no status edit path: PUT with a status field 400s (the
        # field is not in editmeta). A dirty status means the user assigned
        # the attribute directly -- steer to the workflow verb instead of
        # failing per-issue inside PartialCommitError. `session.transition()`
        # re-baselines the dirty tracker after moving the issue, so a
        # manual assignment is always deliberate.
        raise ConfigurationError(
            f"{type(instance).__name__}.status was assigned directly, but Jira "
            "cannot edit status via PUT. Move the issue through its workflow "
            "instead: session.transition(issue, to_status=...)."
        )
    fields = build_fields_payload(
        instance,
        state,
        only=dirty,
        project_key=project_key_from_issue_key(getattr(instance, "key", None)),
    )
    # creator is never settable on Cloud -- not on create screens
    # (live-verified 2026-12-12: "Field 'creator' cannot be set", same
    # error class as reporter) and not in editmeta either. The attribute
    # exists for hydration; Jira derives it and nobody edits it. Unlike
    # reporter (whose UPDATE changes ARE accepted), there is no path where
    # sending creator is right, so it is dropped on both write paths.
    fields.pop("creator", None)
    return {"fields": fields}


# ── Internal: per-type emission ──────────────────────────────────────
def _jira_datetime(value: datetime) -> str:
    """Jira Cloud datetime wire format: UTC with milliseconds and ``+0000``.

    Naive values are treated as UTC. Aware values convert to UTC so the
    stored instant does not depend on the caller's offset notation.
    """
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    else:
        value = value.astimezone(UTC)
    millis = value.microsecond // 1000
    return f"{value.strftime('%Y-%m-%dT%H:%M:%S')}.{millis:03d}+0000"


def _emit_custom_field(field_type: type[_FieldType], value: Any) -> Any:
    if value is None:
        # Null clears the field server-side; never wrap None in a shape
        # ({"value": "None"}, {"accountId": "None"}, ...).
        return None
    if field_type in (SelectField, RadioButtonsField):
        return {"value": str(value)}
    if field_type is CascadingSelectField:
        if isinstance(value, tuple):
            if len(value) != 2:
                raise ValueError(
                    f"CascadingSelectField value must be a (parent, child) tuple "
                    f"with child possibly None, got {value!r}"
                )
            parent, child = value
            if child is None:
                # Parent-only: Jira's child is optional.
                return {"value": str(parent)}
            return {"value": str(parent), "child": {"value": str(child)}}
        # Defensive: a bare parent string.
        return {"value": str(value)}
    if field_type in (MultiSelectField, CheckboxesField):
        if isinstance(value, (list, tuple)):
            return [{"value": str(v)} for v in value]
        return [{"value": str(value)}]
    if field_type is LabelsField:
        if isinstance(value, (list, tuple)):
            return [str(v) for v in value]
        return [str(value)]
    if field_type is UserField:
        return {"accountId": str(value)}
    if field_type is MultiUserField:
        values = value if isinstance(value, (list, tuple)) else [value]
        return [{"accountId": str(v)} for v in values]
    if field_type is VersionField:
        return {"name": str(value)}
    if field_type is MultiVersionField:
        if isinstance(value, (list, tuple)):
            return [{"name": str(v)} for v in value]
        return [{"name": str(value)}]
    if field_type is GroupField:
        return {"name": str(value)}
    if field_type is MultiGroupField:
        if isinstance(value, (list, tuple)):
            return [{"name": str(v)} for v in value]
        return [{"name": str(value)}]
    if field_type is ProjectPickerField:
        # Live-verified on Cloud: {"key": KEY} is accepted; {"value": KEY}
        # and a bare string 400 ("Specify a valid 'id' or 'key'").
        return {"key": str(value)}
    if field_type is DateField:
        if isinstance(value, datetime):
            return value.date().isoformat()
        if isinstance(value, date):
            return value.isoformat()
        return str(value)
    if field_type is DateTimeField:
        if isinstance(value, datetime):
            return _jira_datetime(value)
        return str(value)
    if field_type is NumberField:
        return value
    if field_type is TextAreaField:
        # Cloud v3 stores multi-line text custom fields as ADF; a bare
        # string answers 400 "Operation value must be an Atlassian Document".
        # A dict value is taken as raw ADF and sent as-is.
        if isinstance(value, dict):
            return value
        return wrap_plain_text(str(value))
    if field_type in (TextField, URLField, ReadOnlyField):
        return value
    # Unknown field type → pass through and hope Jira understands
    return value


def _emit_system_field(attr_name: str, value: Any) -> tuple[str, Any]:
    """System field translation. Returns (Jira-field-name, JSON-shaped value).

    Most system fields share the attribute name (summary, description, priority,
    reporter, assignee). A few need transformation:
      - None values pass through as null (deliberate clear on update).
      - description/environment: wrap in ADF (adf.SYSTEM_TEXT_FIELDS) --
        a bare string 400s "Operation value must be an Atlassian Document".
      - reporter/assignee: {"accountId":...}.
      - priority/resolution/issuetype/security: {"name": "..."}.
      - components/fixVersions/versions/affectsVersions: names wrapped as
        {"name": ...} objects (fields.jira_system_field_wire_id restores
        the camelCase ids; a bare list of strings 400s).
    """
    wire = jira_system_field_wire_id(attr_name)
    if attr_name == "timetracking" or jira_system_field_id(attr_name) == "timetracking":
        # Live-verified (notes/security_timetracking_research.md): Jira takes
        # {"originalEstimate": "30m", "remainingEstimate": ...} and derives
        # the seconds. A bare string would pass through and 400; a dict is
        # taken as the estimate object as-is. Deliberate clear (dirty None
        # on update) emits {} -- Jira rejects null ("Time tracking is
        # required").
        if value is None:
            return wire, {}
        if isinstance(value, dict):
            return wire, value
        return wire, {
            k: v
            for k, v in (
                ("originalEstimate", value.original_estimate),
                ("remainingEstimate", value.remaining_estimate),
            )
            if v is not None
        }
    if value is None:
        return wire, None
    if attr_name == "parent":
        # Sub-task parent link: Jira takes an object with a key, never a
        # bare string. Hydrate() reads fields.parent.key back
        # (hydrate._coerce_system_field).
        return wire, {"key": str(value)}
    if attr_name in SYSTEM_TEXT_FIELDS:
        # A bare string 400s ("Operation value must be an Atlassian
        # Document"); a dict is taken as raw ADF and sent as-is.
        if isinstance(value, dict):
            return wire, value
        return wire, wrap_plain_text(str(value))
    if attr_name in ("reporter", "assignee", "creator"):
        return wire, {"accountId": str(value)}
    if attr_name == "priority":
        return wire, {"name": str(value)}
    if attr_name in ("resolution", "issuetype", "security"):
        # Cloud reads these as objects. A bare string 400s. Hydration stores
        # the name, so writes use {"name": ...}; a dict passes through.
        if isinstance(value, dict):
            return wire, value
        return wire, {"name": str(value)}
    if jira_system_field_id(attr_name) in _LIST_OF_NAME_SYSTEM_FIELDS:
        # components/fixVersions/versions/affectsVersions take objects;
        # a bare list of strings 400s (live-verified). A single string is
        # wrapped defensively (Pydantic list attrs reject it, but this path
        # is reachable via model_construct).
        if isinstance(value, (list, tuple)):
            return wire, [{"name": str(v)} for v in value]
        return wire, [{"name": str(value)}]
    if attr_name == "duedate" and isinstance(value, datetime):
        # duedate is a date field; a timestamp 400s.
        return wire, value.date().isoformat()
    if isinstance(value, datetime):
        return wire, _jira_datetime(value)
    if isinstance(value, date):
        return wire, value.isoformat()
    return wire, value
