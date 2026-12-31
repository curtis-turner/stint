"""IssueType base. Dual role: schema declaration + Pydantic-validated data container."""

from __future__ import annotations

import functools
import typing
from types import NoneType, UnionType
from typing import Any, cast

from pydantic import BaseModel

from stint.exceptions import ConfigurationError
from stint.fields import (
    CascadingSelectField,
    CheckboxesField,
    CustomField,
    MultiSelectField,
    RadioButtonsField,
    SelectField,
)
from stint.registry import registry
from stint.schema._meta import StintMeta

if typing.TYPE_CHECKING:
    from stint.query.columns import Columns

# Types whose values are constrained to a fixed, field-owned option list.
_SELECT_FIELD_TYPES: tuple[type, ...] = (SelectField, MultiSelectField, RadioButtonsField, CheckboxesField)


class TimeTracking(BaseModel):
    """Value type for the ``timetracking`` system field (GH #80).

    Attribute: ``time_tracking: TimeTracking | None`` (or ``timetracking`` —
    both normalize to the same system field). ``original_estimate`` /
    ``remaining_estimate`` are Jira estimate strings ("30m", "1h 30m").
    Writes emit only the set fields (``{"timetracking": {"originalEstimate":
    ...}}``); a deliberate clear (dirty None on update) emits ``{}`` —
    Jira rejects ``null`` ("Time tracking is required", live-verified).
    Reads hydrate Jira's derived object (which also carries ``*Seconds``);
    note ``remaining_estimate`` is Jira-derived when unset — clearing it
    re-derives from ``original_estimate`` on the next read.
    """

    original_estimate: str | None = None
    remaining_estimate: str | None = None


class IssueTypeMeta(StintMeta):
    """Validates and registers IssueType subclasses after dunders are reattached."""

    def __new__(
        mcs,
        name: str,
        bases: tuple[type, ...],
        namespace: dict[str, Any],
        **kwargs: Any,
    ) -> type[IssueType]:
        cls = cast("type[IssueType]", super().__new__(mcs, name, bases, namespace, **kwargs))
        if name == "IssueType":
            return cls
        if not getattr(cls, "__alias__", None):
            raise ConfigurationError(f"IssueType {name!r} is missing __alias__")
        if getattr(cls, "__title__", None) is None:
            cls.__title__ = name
        avatar = getattr(cls, "__avatar__", None)
        if avatar is not None and (not isinstance(avatar, int) or isinstance(avatar, bool) or avatar <= 0):
            raise ConfigurationError(f"IssueType {name!r}: __avatar__ must be a positive Jira avatar id")
        cls.__custom_field_map__ = _extract_and_validate_custom_fields(cls)
        # Attach a `c` accessor so users can build queries with class-level
        # field references (e.g. ``Bug.c.severity == "S1"``). Imported lazily
        # to avoid a cycle (query/ depends on schema/).
        from stint.query.columns import Columns

        cls.c = Columns(cls)
        registry.register_issuetype(cls)
        return cls


def _extract_and_validate_custom_fields(cls: type[BaseModel]) -> dict[str, CustomField]:
    """Walk Pydantic field metadata and pick out CustomField instances from Annotated.

    For select-style CustomFields, also verifies the Pydantic annotation is a
    Literal (or list[Literal] for multiselect) whose values exactly match the
    CustomField's options. Raises ConfigurationError on mismatch so option-list
    drift is caught at class-definition time, not at apply time.

    Also catches the common shadowing trap: when the module-level CustomField
    has the same Python name as the class attribute, Pydantic's metadata
    processor sees an unresolvable ForwardRef instead of the CustomField.
    Detect that case and explain the fix.

    Returns a map of Python attribute name -> CustomField. Attributes without
    a CustomField in their Annotated metadata are treated as system fields by
    the dialect and do not appear here.
    """
    from typing import ForwardRef

    result: dict[str, CustomField] = {}
    for attr_name, field_info in cls.model_fields.items():
        for meta in field_info.metadata:
            if isinstance(meta, ForwardRef) and meta.__forward_arg__ == attr_name:
                raise ConfigurationError(
                    f"{cls.__name__}.{attr_name}: the Annotated metadata "
                    f"references the name {attr_name!r}, which collides with "
                    f"the class attribute. Pydantic resolves it as an "
                    f"unresolvable ForwardRef instead of the intended "
                    f"CustomField. Rename the module-level CustomField using "
                    f"a distinct name (convention: `{attr_name}_field` or "
                    f"`{attr_name}_cf`) and reference that in Annotated."
                )
        cf = next((m for m in field_info.metadata if isinstance(m, CustomField)), None)
        if cf is None:
            continue
        if cf.type in _SELECT_FIELD_TYPES:
            _validate_select_annotation(cls.__name__, attr_name, field_info.annotation, cf)
        elif cf.type is CascadingSelectField:
            _validate_cascading_annotation(cls.__name__, attr_name, field_info.annotation, cf)
        result[attr_name] = cf
    return result


def _validate_select_annotation(
    class_name: str,
    attr_name: str,
    annotation: Any,
    cf: CustomField,
) -> None:
    """Raise ConfigurationError if the annotation's Literal values don't match cf.options."""
    expected = set(cf.options)
    actual = _extract_literal_values(annotation)
    if actual is None:
        raise ConfigurationError(
            f"{class_name}.{attr_name} is linked to select-style CustomField "
            f"{cf.alias!r} with options {sorted(expected)}, but the Pydantic "
            f"annotation is not a Literal (or list[Literal] for MultiSelect). "
            f"Wrap the type so Pydantic validates the option values: "
            f"Annotated[Literal[{', '.join(repr(o) for o in cf.options)}], {cf.alias}_field]"
        )
    if actual != expected:
        only_in_annotation = sorted(actual - expected)
        only_in_options = sorted(expected - actual)
        detail = []
        if only_in_annotation:
            detail.append(f"in annotation but not in options: {only_in_annotation}")
        if only_in_options:
            detail.append(f"in options but not in annotation: {only_in_options}")
        raise ConfigurationError(
            f"{class_name}.{attr_name}: Pydantic Literal values do not match "
            f"CustomField {cf.alias!r} options. " + "; ".join(detail) + ". "
            "Keep them in sync or remove one source of truth."
        )


def _validate_cascading_annotation(
    class_name: str,
    attr_name: str,
    annotation: Any,
    cf: CustomField,
) -> None:
    """Raise ConfigurationError if the annotation doesn't match the option tree.

    The annotation is a union of per-parent ``tuple[Literal[...], ...]``
    members — each member sets a parent option plus one of its child
    options, with the child Literal scoped to that parent:

        tuple[Literal["dev"], Literal["eu", "us"]]
        | tuple[Literal["prod"], Literal["eu", "apac"]]
        | tuple[Literal["stage"], None]      # parent-only (child optional)

    Pairing is enforced structurally (Pydantic validates the exact member),
    and the form is valid under ty/mypy — a Literal of pair tuples is not
    (tuple values are rejected inside Literal by both).

    Rules mirror the select-style exact match: the member child values must
    together cover the declared child_options tree exactly, and parent-only
    members must name declared parents.
    """
    stripped = _strip_outer_none(annotation)
    if stripped is None:
        raise ConfigurationError(
            f"{class_name}.{attr_name} is linked to CascadingSelectField "
            f"{cf.alias!r} with parents {sorted(cf.options)}, but the Pydantic "
            f"annotation is not a union of (parent, child) tuple members. "
            f"Wrap the type so Pydantic validates the pairs per parent: "
            f"Annotated[tuple[Literal[{'|'.join(repr(p) for p in cf.options)}], "
            f"Literal[<children>] | None], {attr_name}_field]"
        )
    members = _union_members(stripped)
    declared_pairs = set(_declared_pairs(cf))
    declared_parents = set(cf.options)
    covered: set[tuple[str, str]] = set()
    parent_only: set[str] = set()
    detail = []
    for member in members:
        parsed = _parse_cascading_member(member)
        if parsed is None:
            detail.append(f"member {member!r} is not tuple[Literal[...], Literal[...] | None]")
            continue
        parents, children, allows_none = parsed
        orphan_p = sorted(parents - declared_parents)
        if orphan_p:
            detail.append(f"parent Literal values not in options: {orphan_p}")
        for p in parents & declared_parents:
            allowed = set(cf.child_options.get(p, ()))
            orphan_c = sorted(children - allowed)
            if orphan_c:
                detail.append(f"child Literal values not in child_options[{p!r}]: {orphan_c}")
            covered |= {(p, c) for c in children & allowed}
            if allows_none:
                parent_only |= parents
    unpaired = sorted(declared_pairs - covered)
    if unpaired:
        detail.append(f"child_options pairs not covered by any member: {unpaired}")
    if detail:
        raise ConfigurationError(
            f"{class_name}.{attr_name}: the annotation does not match the "
            f"CustomField {cf.alias!r} option tree. " + "; ".join(detail) + ". "
            "One tuple member per parent: tuple[Literal[<parent>], "
            "Literal[<children>] | None] — the child Literal must list exactly "
            "that parent's child_options, and every declared pair needs coverage."
        )


def _strip_outer_none(annotation: Any) -> Any | None:
    """Unwrap Annotated and drop NoneType members from a union.

    Returns the annotation with ``| None`` removed so the cascading member
    scan sees the tuple union. An annotation that is NoneType itself, or a
    union that reduces to nothing, returns None.
    """
    while True:
        origin = typing.get_origin(annotation)
        if origin is typing.Annotated:
            annotation = typing.get_args(annotation)[0]
            continue
        if origin in (typing.Union, UnionType):
            non_none = [a for a in typing.get_args(annotation) if a is not NoneType]
            if not non_none:
                return None
            annotation = non_none[0] if len(non_none) == 1 else functools.reduce(lambda a, b: a | b, non_none)
            if typing.get_origin(annotation) not in (typing.Union, UnionType):
                continue
            # Multi-member union, Nones stripped: members may still be
            # Annotated-wrapped individually, but the member parser handles
            # that; do not loop again (a rebuilt union is a fixed point).
            return annotation
        return annotation


def _union_members(annotation: Any) -> tuple[Any, ...]:
    """Union members of an annotation (a single non-union type is a 1-member union)."""
    origin = typing.get_origin(annotation)
    if origin in (typing.Union, UnionType):
        return typing.get_args(annotation)
    return (annotation,)


def _parse_cascading_member(
    member: Any,
) -> tuple[set[str], set[str], bool] | None:
    """Parse one union member: (parent values, child values, child may be None).

    Accepts tuple[Literal[...], Literal[...]], tuple[Literal[...], None], and
    tuple[Literal[...], Literal[...] | None]. Non-tuple members parse as None.
    """
    if typing.get_origin(member) is not tuple:
        return None
    args = typing.get_args(member)
    if len(args) != 2:
        return None
    parent_args = typing.get_args(args[0])
    if typing.get_origin(args[0]) is not typing.Literal or not parent_args:
        return None
    if not all(isinstance(a, str) for a in parent_args):
        return None
    # Child side: Literal, None, or Literal[...] | None.
    child_annotation = args[1]
    child_origin = typing.get_origin(child_annotation)
    child_args = typing.get_args(child_annotation)
    allows_none = False
    if child_annotation is None or child_annotation is NoneType:
        allows_none = True
        literal_args: tuple[Any, ...] = ()
    elif child_origin in (typing.Union, UnionType):
        parts = list(child_args)
        allows_none = NoneType in parts
        parts = [a for a in parts if a is not NoneType]
        if len(parts) != 1 or typing.get_origin(parts[0]) is not typing.Literal:
            return None
        literal_args = typing.get_args(parts[0])
    elif child_origin is typing.Literal:
        literal_args = child_args
    else:
        return None
    if not all(isinstance(a, str) for a in literal_args):
        return None
    return set(parent_args), set(literal_args), allows_none


def _declared_pairs(cf: CustomField) -> list[tuple[str, str]]:
    """All (parent, child) pairs implied by cf.child_options, in declaration order."""
    return [(p, c) for p, children in cf.child_options.items() for c in children]


def _extract_literal_values(annotation: Any) -> set[Any] | None:
    """Find the inner Literal[...] values of an annotation. None if no Literal present.

    Handles:
      - Literal["a","b"]                              -> {"a","b"}
      - Literal["a","b"] | None                       -> {"a","b"}
      - Optional[Literal["a","b"]]                    -> {"a","b"}
      - list[Literal["a","b"]]                        -> {"a","b"}    (for MultiSelect)
      - list[Literal["a","b"]] | None                 -> {"a","b"}
    """
    origin = typing.get_origin(annotation)
    args = typing.get_args(annotation)

    if origin is typing.Literal:
        return set(args)

    if origin in (typing.Union, UnionType):
        non_none = [a for a in args if a is not NoneType]
        if len(non_none) == 1:
            return _extract_literal_values(non_none[0])
        return None

    if origin in (list, typing.List):  # noqa: UP006
        if len(args) == 1:
            return _extract_literal_values(args[0])
        return None

    return None


class IssueType(BaseModel, metaclass=IssueTypeMeta):
    """Base class for all issuetypes.

    Subclasses declare:

    - ``__alias__``: stable cross-environment identifier (required).
    - ``__title__``: Jira display name. Optional. Defaults to the class name.
    - ``__description__``: optional Jira description.
    - ``__screen_scheme__``: optional ScreenScheme reference (CMP only).
    - ``__field_configuration__``: optional FieldConfiguration reference.
      Company-managed projects provision it as a Jira field configuration.
      Team-managed projects use ``required`` as the work-type layout
      required set; ``hidden`` is rejected.
    - ``__subtask__``: optional boolean. Set True on sub-task issue types; the
      data plane then refuses an insert without a ``parent`` before sending
      the request (Jira rejects a parentless sub-task create anyway, but the
      guard fails early with a clear message).
    - ``__avatar__``: optional Jira issue-type avatar id. When omitted, the
      live avatar stays unmanaged. Company-managed create ignores
      ``avatarId`` on POST, so stint creates the type and then PUTs the
      declared id. Team-managed create and layout writes send the declared
      id.

    Pydantic-typed attributes declare the data-plane fields. The same class is
    used both as a schema-plane object (declaring what issuetype to provision
    in Jira) and as a data-plane container (Pydantic validates
    ``Bug(severity="S5")`` and rejects it without any network call).

    To link a Pydantic attribute to a custom field, use ``Annotated``:

        severity = CustomField(alias="bug_severity", name="Severity",
                               type=SelectField, options=["S1","S2","S3","S4"])

        class Bug(IssueType):
            __alias__ = "bug"
            severity: Annotated[Literal["S1","S2","S3","S4"], severity]

    Attributes without a CustomField in their Annotated metadata are treated
    as Jira system fields (``summary``, ``description``, ``reporter``, etc.).
    """

    # Jira's issue key (e.g. "PROJ-123"). None until the issue is created;
    # set on hydrate (reads) and after insert (writes). Skipped by payload
    # builders and dirty tracking — Jira assigns it, never the client.
    key: str | None = None

    # Set by IssueTypeMeta after class creation. Declared so the type checker
    # sees them; the metaclass populates the values.
    __title__: typing.ClassVar[str]
    __custom_field_map__: typing.ClassVar[dict[str, CustomField]]
    c: typing.ClassVar[Columns]
    # Project keys that include this issuetype; appended by ProjectMeta.
    __projects__: typing.ClassVar[tuple[str, ...]] = ()
    # Declared True on sub-task issuetypes (stint cannot infer subtask-ness
    # from the alias). Used by the insert payload builder to refuse a
    # parentless create before the request is sent.
    __subtask__: typing.ClassVar[bool] = False
    # Jira issue-type avatar id. None leaves the live avatar unmanaged.
    __avatar__: typing.ClassVar[int | None] = None
