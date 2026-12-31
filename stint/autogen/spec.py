"""Object-spec table for managed schema kinds.

Each row names the desired/state/snapshot attributes, the fields a simple
diff compares, and the create/update/delete change classes. Stamp and the
simple diffs walk this table instead of copying one matcher per kind.
Phase 4 surfaces add a row (and a hook when the kind is not simple).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from stint.state.file import FieldConfigurationMapping, ScreenMapping, SimpleMapping


def _simple_mapping(match: Any, **_kwargs: Any) -> SimpleMapping:
    return SimpleMapping(id=match.id)


def _screen_mapping(match: Any, **_kwargs: Any) -> ScreenMapping:
    return ScreenMapping(id=match.id, tab_ids={tab.name: tab.id for tab in match.tabs})


def _field_configuration_mapping(match: Any, **_kwargs: Any) -> FieldConfigurationMapping:
    return FieldConfigurationMapping(id=match.id)


def _custom_field_mapping(match: Any, **_kwargs: Any) -> Any:
    from stint.state.file import CustomFieldMapping

    return CustomFieldMapping(
        id=match.id,
        options=dict(match.options),
        child_options={p: dict(c) for p, c in match.child_options.items()},
    )


def _global_issuetypes(entries: Any) -> Any:
    return (it for it in entries if not it.project_scoped)


@dataclass(frozen=True)
class ObjectSpec:
    """One managed object kind."""

    kind: str
    desired_attr: str
    state_attr: str
    snapshot_attr: str
    compare_fields: tuple[str, ...] = ("name", "description")
    create_cls: str | None = None
    update_cls: str | None = None
    delete_cls: str | None = None
    create_fields: tuple[str, ...] = ("name", "description")
    copy_create_fields: tuple[str, ...] = ()
    simple_diff: bool = False
    stamp: bool = False
    stamp_mapping: Callable[..., Any] | None = None
    stamp_entries: Callable[[Any], Any] | None = None


# Stamp order matches the historical matcher sequence. Custom fields stamp
# from this table; their diff stays custom because of option membership.
OBJECT_SPECS: tuple[ObjectSpec, ...] = (
    ObjectSpec(
        kind="custom_field",
        desired_attr="custom_fields",
        state_attr="custom_fields",
        snapshot_attr="custom_fields",
        stamp=True,
        stamp_mapping=_custom_field_mapping,
    ),
    ObjectSpec(
        kind="issuetype",
        desired_attr="issuetypes",
        state_attr="issuetypes",
        snapshot_attr="issuetypes",
        create_cls="CreateIssueType",
        update_cls="UpdateIssueType",
        delete_cls="DeleteIssueType",
        create_fields=("name", "description", "subtask", "avatar"),
        simple_diff=True,
        stamp=True,
        stamp_mapping=_simple_mapping,
        stamp_entries=_global_issuetypes,
    ),
    ObjectSpec(
        kind="screen",
        desired_attr="screens",
        state_attr="screens",
        snapshot_attr="screens",
        create_cls="CreateScreen",
        update_cls="UpdateScreen",
        delete_cls="DeleteScreen",
        simple_diff=True,
        stamp=True,
        stamp_mapping=_screen_mapping,
    ),
    ObjectSpec(
        kind="screen_scheme",
        desired_attr="screen_schemes",
        state_attr="screen_schemes",
        snapshot_attr="screen_schemes",
        create_cls="CreateScreenScheme",
        update_cls="UpdateScreenScheme",
        delete_cls="DeleteScreenScheme",
        create_fields=("name", "description", "screens"),
        copy_create_fields=("screens",),
        simple_diff=True,
        stamp=True,
        stamp_mapping=_simple_mapping,
    ),
    ObjectSpec(
        kind="field_configuration",
        desired_attr="field_configurations",
        state_attr="field_configurations",
        snapshot_attr="field_configurations",
        create_cls="CreateFieldConfiguration",
        update_cls="UpdateFieldConfiguration",
        delete_cls="DeleteFieldConfiguration",
        simple_diff=True,
        stamp=True,
        stamp_mapping=_field_configuration_mapping,
    ),
    ObjectSpec(
        kind="issuetype_scheme",
        desired_attr="issuetype_schemes",
        state_attr="issuetype_schemes",
        snapshot_attr="issuetype_schemes",
        create_cls="CreateIssueTypeScheme",
        update_cls="UpdateIssueTypeScheme",
        delete_cls="DeleteIssueTypeScheme",
        create_fields=("name", "description", "issuetypes", "default_issuetype"),
        simple_diff=True,
        stamp=True,
        stamp_mapping=_simple_mapping,
    ),
    ObjectSpec(
        kind="issuetype_screen_scheme",
        desired_attr="issuetype_screen_schemes",
        state_attr="issuetype_screen_schemes",
        snapshot_attr="issuetype_screen_schemes",
        create_cls="CreateIssueTypeScreenScheme",
        update_cls="UpdateIssueTypeScreenScheme",
        delete_cls="DeleteIssueTypeScreenScheme",
        create_fields=("name", "description", "mappings"),
        copy_create_fields=("mappings",),
        simple_diff=True,
        stamp=True,
        stamp_mapping=_simple_mapping,
    ),
    ObjectSpec(
        kind="field_configuration_scheme",
        desired_attr="field_configuration_schemes",
        state_attr="field_configuration_schemes",
        snapshot_attr="field_configuration_schemes",
        create_cls="CreateFieldConfigurationScheme",
        update_cls="UpdateFieldConfigurationScheme",
        delete_cls="DeleteFieldConfigurationScheme",
        create_fields=("name", "description", "mappings"),
        copy_create_fields=("mappings",),
        simple_diff=True,
        stamp=True,
        stamp_mapping=_simple_mapping,
    ),
)

OBJECT_SPEC_BY_KIND: dict[str, ObjectSpec] = {spec.kind: spec for spec in OBJECT_SPECS}

SIMPLE_DIFF_KINDS: tuple[str, ...] = tuple(spec.kind for spec in OBJECT_SPECS if spec.simple_diff)
STAMP_KINDS: tuple[str, ...] = tuple(spec.kind for spec in OBJECT_SPECS)
