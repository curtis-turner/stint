"""Custom field declarations.

Standalone Pydantic-validated objects that describe a Jira custom field at the
schema level. The Pydantic-typed attribute on the IssueType class controls
data-plane validation. CustomField controls schema-plane planning and applying.

The two are linked at use time, not at declaration time: a Screen references
the CustomField, the IssueType declares a Pydantic attribute with the matching
name, and the dialect's reflection/state-file lookup ties them together.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, ClassVar

from stint.exceptions import ConfigurationError

_CFT = "com.atlassian.jira.plugin.system.customfieldtypes:"


class _FieldType:
    """Marker base for the Jira custom field type.

    ``jira_type_id`` is the field type; ``searcher_key`` is the JQL searcher
    Jira must attach to make the field searchable. Omitting ``searcherKey``
    on ``POST /field`` creates a field whose search template is None: writes
    and reads work, but any JQL clause on it fails with "Your query couldn't
    be processed" / "field is not searchable". Keys per Atlassian's
    "Essential parameters for custom field creation" table.
    """

    jira_type_id: ClassVar[str] = ""
    searcher_key: ClassVar[str] = ""


class TextField(_FieldType):
    jira_type_id = _CFT + "textfield"
    searcher_key = _CFT + "textsearcher"


class TextAreaField(_FieldType):
    jira_type_id = _CFT + "textarea"
    searcher_key = _CFT + "textsearcher"


class SelectField(_FieldType):
    jira_type_id = _CFT + "select"
    searcher_key = _CFT + "multiselectsearcher"


class MultiSelectField(_FieldType):
    jira_type_id = _CFT + "multiselect"
    searcher_key = _CFT + "multiselectsearcher"


class UserField(_FieldType):
    jira_type_id = _CFT + "userpicker"
    searcher_key = _CFT + "userpickergroupsearcher"


class NumberField(_FieldType):
    jira_type_id = _CFT + "float"
    searcher_key = _CFT + "numberrange"


class DateField(_FieldType):
    jira_type_id = _CFT + "datepicker"
    searcher_key = _CFT + "daterange"


class DateTimeField(_FieldType):
    jira_type_id = _CFT + "datetime"
    searcher_key = _CFT + "datetimerange"


class RadioButtonsField(_FieldType):
    jira_type_id = _CFT + "radiobuttons"
    searcher_key = _CFT + "multiselectsearcher"


class CheckboxesField(_FieldType):
    jira_type_id = _CFT + "multicheckboxes"
    searcher_key = _CFT + "multiselectsearcher"


class CascadingSelectField(_FieldType):
    jira_type_id = _CFT + "cascadingselect"
    searcher_key = _CFT + "cascadingselectsearcher"


class LabelsField(_FieldType):
    jira_type_id = _CFT + "labels"
    searcher_key = _CFT + "labelsearcher"


class URLField(_FieldType):
    jira_type_id = _CFT + "url"
    searcher_key = _CFT + "exacttextsearcher"


class VersionField(_FieldType):
    jira_type_id = _CFT + "version"
    searcher_key = _CFT + "versionsearcher"


class MultiVersionField(_FieldType):
    jira_type_id = _CFT + "multiversion"
    searcher_key = _CFT + "versionsearcher"


class GroupField(_FieldType):
    jira_type_id = _CFT + "grouppicker"
    searcher_key = _CFT + "grouppickersearcher"


class MultiGroupField(_FieldType):
    jira_type_id = _CFT + "multigrouppicker"
    searcher_key = _CFT + "grouppickersearcher"


class MultiUserField(_FieldType):
    jira_type_id = _CFT + "multiuserpicker"
    searcher_key = _CFT + "userpickergroupsearcher"


class ProjectPickerField(_FieldType):
    """Project Picker (single project). Like the other pickers, values are
    project keys validated against Jira-side projects; no ``options``.

    Wire shapes live-verified (notes/project_picker_research.md): Cloud
    writes take ``{"key": <KEY>}`` (``{"value"}`` and a bare string 400);
    reads answer the full project object and hydrate to the key.
    """

    jira_type_id = _CFT + "project"
    searcher_key = _CFT + "projectsearcher"


class ReadOnlyField(_FieldType):
    jira_type_id = _CFT + "readonlyfield"
    searcher_key = _CFT + "textsearcher"


# Option-style types: values must come from a fixed, field-owned option list
# (the same list the Jira "add option" API manages). Version/Group/User
# pickers validate against Jira-side objects (versions, groups, users) that
# exist independently of the field, so they don't take `options`.
_SELECT_TYPES = (SelectField, MultiSelectField, RadioButtonsField, CheckboxesField)


@dataclass(frozen=False)
class FieldContext:
    """One custom-field context: project and issue-type bindings, plus the
    options and default that apply inside those bindings.

    ``projects`` are project keys. An empty tuple means the global context
    (every project that no other context claims). ``issue_types`` are
    issue-type aliases. An empty tuple means every issue type.

    ``options`` / ``child_options`` of ``None`` inherit the field-level
    lists. A declared list replaces them for this context only.

    ``default`` of ``None`` leaves the live default unmanaged. Any other
    value is the default stint writes for this context.
    """

    alias: str
    name: str = ""
    description: str = ""
    projects: tuple[str, ...] = ()
    issue_types: tuple[str, ...] = ()
    options: list[str] | None = None
    child_options: dict[str, list[str]] | None = None
    default: Any = None

    def __post_init__(self) -> None:
        if not self.alias:
            raise ValueError("FieldContext requires a non-empty alias")
        if not self.name:
            self.name = self.alias
        self.projects = tuple(self.projects)
        self.issue_types = tuple(self.issue_types)
        if self.options is not None:
            self.options = list(self.options)
        if self.child_options is not None:
            self.child_options = {parent: list(children) for parent, children in self.child_options.items()}


def jira_system_field_id(ref: str) -> str:
    """Normalize a field reference that is not a state alias to stint's
    lowercase reference-space id.

    Custom fields resolve through state by alias; system fields ("Summary",
    "Description", ...) are not in state and are addressed by their Jira
    field id, which is the display name lowercased with spaces and
    underscores stripped ("Summary" -> "summary", "Fix Versions" and the
    snake_case attribute "fix_versions" both -> "fixversions"). Python
    attributes are snake_case (project style); the camelCase wire ids are
    restored by :func:`jira_system_field_wire_id` at the Jira boundary.
    Shared so the screen/field-configuration ops (which write this form)
    and the autogen drift helpers (which compare against it) can never
    disagree.
    """
    return ref.replace(" ", "").replace("_", "").lower()


_SYSTEM_FIELD_WIRE_NAMES: dict[str, str] = {
    "fixversions": "fixVersions",
    "affectsversions": "affectsVersions",
}

# System fields whose values are lists of ``{"name": ...}`` objects (the
# same shape Version/Group pickers use). Write: names wrapped into objects
# (a bare list of strings 400s, live-verified 2026-12-10,
# scripts/probe_system_list_fields.py); read: project objects down to names.
# Labels deliberately NOT here: it takes/stores a bare list of strings.
_LIST_OF_NAME_SYSTEM_FIELDS: frozenset[str] = frozenset({"components", "fixversions", "versions", "affectsversions"})

# Jira's wire field id -> the name JQL actually accepts, where the two
# differ (live-verified 2026-12-11, scripts/probe_jql_names.py against
# POST /rest/api/3/jql/parse: the snake_case attrs and the plural wire ids
# are all "Field ... does not exist" in JQL; JQL's names are singular for
# component/fixVersion and "affectedVersion" for the Affects Versions
# object). Everything else (summary, status, priority, labels, created,
# updated, reporter, assignee, creator, parent, security) already matches.
_JQL_FIELD_NAMES: dict[str, str] = {
    "components": "component",
    "fixversions": "fixVersion",
    "versions": "affectedVersion",
    "affectsversions": "affectedVersion",
    "duedate": "due",
    "statuscategory": "statusCategory",
}

# Modeled system fields with no direct JQL equivalent: comparing such an
# attribute can never compile, so the compiler raises instead of emitting
# garbage (time tracking splits across originalestimate/timespent fields;
# there is no single "timetracking" field -- live-confirmed).
_SYSTEM_FIELDS_WITHOUT_JQL: frozenset[str] = frozenset({"timetracking"})


def jira_system_field_jql_name(ref: str) -> str:
    """The JQL field name for a system-field reference, ready for a query.

    JQL names differ from Jira's wire field ids in a few places (JQL is
    singular for ``component``/``fixVersion`` and says ``affectedVersion``,
    ``due``). Restores exactly those; everything else passes through the
    same normalization as :func:`jira_system_field_id`. Raises for modeled
    system fields JQL cannot address at all (``time_tracking`` -- steer to
    the split originalestimate/timespent fields instead).
    """
    normalized = jira_system_field_id(ref)
    if normalized in _SYSTEM_FIELDS_WITHOUT_JQL:
        raise ConfigurationError(
            f"system field {ref!r} has no direct JQL equivalent "
            "(time tracking splits across the originalestimate/timespent fields); "
            "it cannot be compared in a query."
        )
    return _JQL_FIELD_NAMES.get(normalized, normalized)


def jira_system_field_wire_id(ref: str) -> str:
    """Jira's field id for a system-field reference, ready for the wire.

    ``jira_system_field_id`` is stint's lowercase reference space (Python
    attributes are snake_case); Jira's actual ids for a few fields are
    camelCase. Restores exactly those (``fix_versions`` -> ``fixVersions``);
    single-word lowercase ids (summary, components, duedate, ...) pass
    through unchanged. Both spellings of the attribute (``fix_versions``
    or ``fixVersions``) normalize to the same wire name.
    """
    normalized = jira_system_field_id(ref)
    return _SYSTEM_FIELD_WIRE_NAMES.get(normalized, normalized)


def plugin_field_type(jira_type_id: str, *, searcher_key: str = "") -> type[_FieldType]:
    """Escape hatch for plugin field types without a dedicated marker class
    (GH #80): sprint, epic link, and third-party app fields.

    Returns a fresh ``_FieldType`` subclass carrying the given ids, so it
    works anywhere a marker class does (``CustomField(type=...)``, screen
    ops, reflect/diff type-id comparison). Values pass through BOTH ways
    with no transformation or validation — the raw Jira wire shape in and
    out (e.g. sprint values are sprint objects ``{"id": ..., "name": ...}``).
    Not in the TMP type map, so TMP schemas reject it at plan time.

    Jira Software's built-ins (``gh-sprint``, ``gh-epic-link``) normally
    already exist as locked fields — declare and ``stint stamp``/``stamp``
    them so they alias into state instead of creating. Only pass
    ``searcher_key`` when creating a genuinely new field; omitting it makes
    the field unsearchable in JQL.

    Examples::

        SprintField = plugin_field_type("com.pyxis.greenhopper.jira:gh-sprint")
        InsightField = plugin_field_type(
            "com.riadalabs.jira.plugins.insight:rlabs-customfield-default-object",
        )

    Only pass ``searcher_key`` when you have verified it for your tenant
    (e.g. from a field your instance already created) — a wrong key 400s at
    create time.
    """
    name = f"PluginField[{jira_type_id.rsplit(':', 1)[-1]}]"
    return type(
        name,
        (_FieldType,),
        {"jira_type_id": jira_type_id, "searcher_key": searcher_key, "__module__": __name__},
    )


@dataclass(frozen=False)
class CustomField:
    """A custom field declaration. Auto-registers with the global registry on creation."""

    alias: str
    name: str
    type: type[_FieldType]
    description: str = ""
    options: list[str] = field(default_factory=list)
    # Cascading select only: parent option value -> child option values.
    # Keys must all appear in `options` (the parent list); a parent with an
    # empty list (or absent from the dict) is a legal childless parent.
    child_options: dict[str, list[str]] = field(default_factory=dict)
    # Extra contexts keyed by project / issue type. Empty means stint
    # manages only the global/default context, which is the historical
    # behavior. Field-level ``options`` still apply to that global context.
    contexts: list[FieldContext] = field(default_factory=list)
    # Default on the global context. None leaves the live default unmanaged.
    default: Any = None
    # Declaring module for scoped autogenerate; recorded by the registry at
    # registration time (frame inspection), used to keep a field declared by
    # the --schema module in scope even when no scheme references it yet (M5).
    _declared_module: str = field(default="", repr=False, compare=False)

    def __post_init__(self) -> None:
        if not self.alias:
            raise ValueError("CustomField requires a non-empty alias")
        if not self.name:
            raise ValueError("CustomField requires a non-empty name")
        if self.options and self.type not in _SELECT_TYPES and self.type is not CascadingSelectField:
            raise ValueError(
                f"CustomField {self.alias!r}: options only valid for select-style types, got {self.type.__name__}"
            )
        if self.type in _SELECT_TYPES and not self.options:
            raise ValueError(f"CustomField {self.alias!r}: select-style fields require options")
        if self.child_options and self.type is not CascadingSelectField:
            raise ValueError(
                f"CustomField {self.alias!r}: child_options only valid for CascadingSelectField, "
                f"got {self.type.__name__}"
            )
        if self.type is CascadingSelectField and not self.options:
            raise ValueError(f"CustomField {self.alias!r}: CascadingSelectField requires options (the parents)")
        for parent, children in self.child_options.items():
            if parent not in self.options:
                raise ValueError(
                    f"CustomField {self.alias!r}: child_options key {parent!r} is not in options {self.options!r}"
                )
            if not children:
                raise ValueError(
                    f"CustomField {self.alias!r}: child_options[{parent!r}] is empty; omit the key "
                    f"to declare a childless parent"
                )
        self._validate_contexts()
        # Lazy import to avoid cycles at module-load time.
        from stint.registry import registry

        registry.register_custom_field(self)

    def _validate_contexts(self) -> None:
        seen: set[str] = set()
        global_aliases: list[str] = []
        claimed_projects: dict[str, str] = {}
        select_like = self.type in _SELECT_TYPES or self.type is CascadingSelectField
        for ctx in self.contexts:
            if not isinstance(ctx, FieldContext):
                raise ValueError(f"CustomField {self.alias!r}: contexts entries must be FieldContext, got {ctx!r}")
            if ctx.alias in seen:
                raise ValueError(f"CustomField {self.alias!r}: duplicate context alias {ctx.alias!r}")
            seen.add(ctx.alias)
            if not ctx.projects:
                global_aliases.append(ctx.alias)
                if ctx.issue_types:
                    raise ValueError(
                        f"CustomField {self.alias!r}: global context {ctx.alias!r} cannot restrict issue types; "
                        "Jira rejects issue-type edits on the global context"
                    )
            for project in ctx.projects:
                previous = claimed_projects.get(project)
                if previous is not None:
                    raise ValueError(
                        f"CustomField {self.alias!r}: project {project!r} is bound to both "
                        f"context {previous!r} and {ctx.alias!r}"
                    )
                claimed_projects[project] = ctx.alias
            options = self.options if ctx.options is None else ctx.options
            child_options = self.child_options if ctx.child_options is None else ctx.child_options
            if ctx.options is not None and not select_like:
                raise ValueError(
                    f"CustomField {self.alias!r}: context {ctx.alias!r} options only valid for select-style types"
                )
            if ctx.options is not None and select_like and not ctx.options:
                raise ValueError(
                    f"CustomField {self.alias!r}: context {ctx.alias!r} select-style options cannot be empty"
                )
            if ctx.child_options and self.type is not CascadingSelectField:
                raise ValueError(
                    f"CustomField {self.alias!r}: context {ctx.alias!r} child_options only valid "
                    "for CascadingSelectField"
                )
            if self.type is CascadingSelectField:
                for parent, children in child_options.items():
                    if parent not in options:
                        raise ValueError(
                            f"CustomField {self.alias!r}: context {ctx.alias!r} child_options key {parent!r} "
                            f"is not in options {options!r}"
                        )
                    if not children:
                        raise ValueError(
                            f"CustomField {self.alias!r}: context {ctx.alias!r} child_options[{parent!r}] is empty; "
                            "omit the key to declare a childless parent"
                        )
        if len(global_aliases) > 1:
            raise ValueError(f"CustomField {self.alias!r}: only one global context is allowed, got {global_aliases!r}")
