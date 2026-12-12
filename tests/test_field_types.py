"""Coverage for the Jira custom field types added to close out GH #15.

Two things to check per type:
  - schema-plane: CustomField.__post_init__ options rules, and (for
    option-style types) the Literal-vs-options check in schema/issuetype.py.
  - data-plane: payload emission (write) and hydrate (read) round-trip the
    shape documented in stint/query/payload.py and stint/query/hydrate.py.

Deliberately not using `from __future__ import annotations` here -- see the
explanation at the top of test_m0_spike.py. Eager annotation evaluation lets
Annotated[Literal[...], some_cf] resolve `some_cf` from local scope.
"""

import sys
from typing import Annotated, Literal

import pytest

from stint import (
    CascadingSelectField,
    CheckboxesField,
    ConfigurationError,
    CustomField,
    GroupField,
    IssueType,
    LabelsField,
    MultiGroupField,
    MultiUserField,
    MultiVersionField,
    RadioButtonsField,
    ReadOnlyField,
    SelectField,
    StateFile,
    URLField,
    UserField,
    VersionField,
    registry,
)
from stint.fields import ProjectPickerField
from stint.query.hydrate import hydrate
from stint.query.payload import build_fields_payload
from stint.state.file import CustomFieldMapping


@pytest.fixture(autouse=True)
def _isolate_registry():
    registry.reset()
    sys.modules.pop("examples.company_managed.platform_schema", None)
    yield
    registry.reset()
    sys.modules.pop("examples.company_managed.platform_schema", None)


def _state_with(alias: str, field_id: str = "customfield_10099") -> StateFile:
    state = StateFile(env="dev", jira_url="https://jira.example.com")
    state.custom_fields[alias] = CustomFieldMapping(id=field_id)
    return state


# ── Option-style types: radiobuttons / checkboxes ─────────────────────
def test_radiobuttons_literal_matches_options_accepted():
    cf = CustomField(alias="rb_match", name="RB", type=RadioButtonsField, options=["A", "B"])

    class RBIT(IssueType):
        __alias__ = "rb_match_it"

        choice: Annotated[Literal["A", "B"], cf]


def test_radiobuttons_requires_options():
    with pytest.raises(ValueError, match="require options"):
        CustomField(alias="rb_no_opts", name="RB", type=RadioButtonsField)


def test_checkboxes_list_literal_accepted():
    cf = CustomField(alias="cb_match", name="CB", type=CheckboxesField, options=["x", "y", "z"])

    class CBIT(IssueType):
        __alias__ = "cb_match_it"

        choices: Annotated[list[Literal["x", "y", "z"]], cf]


def test_checkboxes_list_literal_mismatch_rejected():
    cf = CustomField(alias="cb_mismatch", name="CB", type=CheckboxesField, options=["x", "y"])
    with pytest.raises(ConfigurationError):

        class BadIT(IssueType):
            __alias__ = "cb_mismatch_it"

            choices: Annotated[list[Literal["x", "z"]], cf]


# ── Non-option types reject `options` ──────────────────────────────────
@pytest.mark.parametrize(
    "field_type",
    [
        LabelsField,
        URLField,
        VersionField,
        MultiVersionField,
        GroupField,
        MultiGroupField,
        MultiUserField,
        ReadOnlyField,
        ProjectPickerField,
    ],
)
def test_non_select_style_type_rejects_options(field_type):
    with pytest.raises(ValueError, match="options only valid for select-style types"):
        CustomField(alias="bad", name="Bad", type=field_type, options=["A"])


# ── Payload + hydrate round-trips ──────────────────────────────────────
def test_radiobuttons_round_trip():
    cf = CustomField(alias="rb", name="RB", type=RadioButtonsField, options=["A", "B"])

    class RBIT(IssueType):
        __alias__ = "rb_it"

        choice: Annotated[Literal["A", "B"] | None, cf] = None

    state = _state_with("rb")
    instance = RBIT(choice="A")
    fields = build_fields_payload(instance, state)
    assert fields["customfield_10099"] == {"value": "A"}

    back = hydrate(RBIT, {"key": "P-1", "fields": {"customfield_10099": {"value": "A"}}}, state)
    assert back.choice == "A"


def test_checkboxes_round_trip():
    cf = CustomField(alias="cb", name="CB", type=CheckboxesField, options=["x", "y"])

    class CBIT(IssueType):
        __alias__ = "cb_it"

        choices: Annotated[list[Literal["x", "y"]] | None, cf] = None

    state = _state_with("cb")
    instance = CBIT(choices=["x", "y"])
    fields = build_fields_payload(instance, state)
    assert fields["customfield_10099"] == [{"value": "x"}, {"value": "y"}]

    raw = {"key": "P-1", "fields": {"customfield_10099": [{"value": "x"}, {"value": "y"}]}}
    back = hydrate(CBIT, raw, state)
    assert back.choices == ["x", "y"]


def test_labels_round_trip():
    cf = CustomField(alias="labels", name="Labels", type=LabelsField)

    class LabelIT(IssueType):
        __alias__ = "label_it"

        tags: Annotated[list[str] | None, cf] = None

    state = _state_with("labels")
    instance = LabelIT(tags=["backend", "urgent"])
    fields = build_fields_payload(instance, state)
    assert fields["customfield_10099"] == ["backend", "urgent"]

    raw = {"key": "P-1", "fields": {"customfield_10099": ["backend", "urgent"]}}
    back = hydrate(LabelIT, raw, state)
    assert back.tags == ["backend", "urgent"]


def test_url_round_trip():
    cf = CustomField(alias="link", name="Link", type=URLField)

    class LinkIT(IssueType):
        __alias__ = "link_it"

        link: Annotated[str | None, cf] = None

    state = _state_with("link")
    instance = LinkIT(link="https://example.com")
    fields = build_fields_payload(instance, state)
    assert fields["customfield_10099"] == "https://example.com"

    raw = {"key": "P-1", "fields": {"customfield_10099": "https://example.com"}}
    back = hydrate(LinkIT, raw, state)
    assert back.link == "https://example.com"


def test_readonly_write_raises():
    """ReadOnlyField cannot be written: Jira rejects writes to Text Field
    (read only) even with the field on the edit screen (live-verified
    2026-12-12, scripts/probe_write_traps.py). Build-time raise beats a
    per-issue 400 inside PartialCommitError."""
    cf = CustomField(alias="ro", name="RO", type=ReadOnlyField)

    class ROIT(IssueType):
        __alias__ = "ro_it"

        note: Annotated[str | None, cf] = None

    state = _state_with("ro")
    with pytest.raises(ConfigurationError) as e:
        build_fields_payload(ROIT(note="computed value"), state)
    assert "read-only" in str(e.value)
    assert "hydrated on reads" in str(e.value)

    # A deliberate clear on update is equally impossible.
    with pytest.raises(ConfigurationError):
        build_fields_payload(ROIT(), state, only={"note"})


def test_version_round_trip():
    cf = CustomField(alias="version", name="Version", type=VersionField)

    class VersionIT(IssueType):
        __alias__ = "version_it"

        v: Annotated[str | None, cf] = None

    state = _state_with("version")
    instance = VersionIT(v="1.0")
    fields = build_fields_payload(instance, state)
    assert fields["customfield_10099"] == {"name": "1.0"}

    raw = {"key": "P-1", "fields": {"customfield_10099": {"name": "1.0"}}}
    back = hydrate(VersionIT, raw, state)
    assert back.v == "1.0"


def test_project_picker_round_trip():
    """Live-verified shapes (notes/project_picker_research.md): Cloud write
    {'key': KEY}; read-back is the full project object -> hydrate to KEY."""
    cf = CustomField(alias="project", name="Project", type=ProjectPickerField)

    class PickerIT(IssueType):
        __alias__ = "picker_it"

        proj: Annotated[str | None, cf] = None

    state = _state_with("project")
    instance = PickerIT(proj="SEC")
    fields = build_fields_payload(instance, state)
    assert fields["customfield_10099"] == {"key": "SEC"}

    raw = {
        "key": "P-1",
        "fields": {
            "customfield_10099": {
                "self": "https://x/rest/api/3/project/10100",
                "id": "10100",
                "key": "SEC",
                "name": "SecurityPlatform",
            }
        },
    }
    back = hydrate(PickerIT, raw, state)
    assert back.proj == "SEC"


def test_multiversion_round_trip():
    cf = CustomField(alias="multiversion", name="Versions", type=MultiVersionField)

    class MultiVersionIT(IssueType):
        __alias__ = "multiversion_it"

        vs: Annotated[list[str] | None, cf] = None

    state = _state_with("multiversion")
    instance = MultiVersionIT(vs=["1.0", "2.0"])
    fields = build_fields_payload(instance, state)
    assert fields["customfield_10099"] == [{"name": "1.0"}, {"name": "2.0"}]

    raw = {"key": "P-1", "fields": {"customfield_10099": [{"name": "1.0"}, {"name": "2.0"}]}}
    back = hydrate(MultiVersionIT, raw, state)
    assert back.vs == ["1.0", "2.0"]


def test_group_round_trip():
    cf = CustomField(alias="group", name="Group", type=GroupField)

    class GroupIT(IssueType):
        __alias__ = "group_it"

        g: Annotated[str | None, cf] = None

    state = _state_with("group")
    instance = GroupIT(g="jira-admins")
    fields = build_fields_payload(instance, state)
    assert fields["customfield_10099"] == {"name": "jira-admins"}

    raw = {"key": "P-1", "fields": {"customfield_10099": {"name": "jira-admins"}}}
    back = hydrate(GroupIT, raw, state)
    assert back.g == "jira-admins"


def test_multigroup_round_trip():
    cf = CustomField(alias="multigroup", name="Groups", type=MultiGroupField)

    class MultiGroupIT(IssueType):
        __alias__ = "multigroup_it"

        gs: Annotated[list[str] | None, cf] = None

    state = _state_with("multigroup")
    instance = MultiGroupIT(gs=["jira-admins", "devs"])
    fields = build_fields_payload(instance, state)
    assert fields["customfield_10099"] == [{"name": "jira-admins"}, {"name": "devs"}]

    raw = {"key": "P-1", "fields": {"customfield_10099": [{"name": "jira-admins"}, {"name": "devs"}]}}
    back = hydrate(MultiGroupIT, raw, state)
    assert back.gs == ["jira-admins", "devs"]


def test_multiuser_round_trip():
    cf = CustomField(alias="multiuser", name="Users", type=MultiUserField)

    class MultiUserIT(IssueType):
        __alias__ = "multiuser_it"

        watchers: Annotated[list[str] | None, cf] = None

    state = _state_with("multiuser")
    instance = MultiUserIT(watchers=["acc-1", "acc-2"])
    fields = build_fields_payload(instance, state)
    assert fields["customfield_10099"] == [{"accountId": "acc-1"}, {"accountId": "acc-2"}]

    raw = {"key": "P-1", "fields": {"customfield_10099": [{"accountId": "acc-1"}, {"name": "acc-2"}]}}
    back = hydrate(MultiUserIT, raw, state)
    assert back.watchers == ["acc-1", "acc-2"]


def test_user_field_unaffected_by_new_types():
    """Sanity check: existing UserField behavior is untouched by this pass."""
    cf = CustomField(alias="user", name="User", type=UserField)

    class UserIT(IssueType):
        __alias__ = "user_it"

        owner: Annotated[str | None, cf] = None

    state = _state_with("user")
    instance = UserIT(owner="acc-9")
    fields = build_fields_payload(instance, state)
    assert fields["customfield_10099"] == {"accountId": "acc-9"}


# ── Cascading select (GH #21) ──────────────────────────────────────────
def _cascade_cf() -> CustomField:
    return CustomField(
        alias="cascade",
        name="Cascade",
        type=CascadingSelectField,
        options=["dev", "prod"],
        child_options={"dev": ["eu", "us"], "prod": ["eu"]},
    )


def test_cascading_requires_options():
    with pytest.raises(ValueError, match="CascadingSelectField requires options"):
        CustomField(alias="bad", name="Bad", type=CascadingSelectField)


def test_cascading_child_options_rejects_other_types():
    with pytest.raises(ValueError, match="child_options only valid for CascadingSelectField"):
        CustomField(alias="bad", name="Bad", type=SelectField, options=["A"], child_options={"A": ["B"]})


def test_cascading_child_options_keys_must_be_parents():
    with pytest.raises(ValueError, match="child_options key 'staging' is not in options"):
        CustomField(
            alias="bad",
            name="Bad",
            type=CascadingSelectField,
            options=["dev"],
            child_options={"staging": ["x"]},
        )


def test_cascading_empty_child_list_rejected():
    with pytest.raises(ValueError, match="omit the key to declare a childless parent"):
        CustomField(alias="bad", name="Bad", type=CascadingSelectField, options=["dev"], child_options={"dev": []})


def test_cascading_select_options_not_rejected():
    """CascadingSelectField takes options like the select-style types."""
    cf = _cascade_cf()
    assert cf.options == ["dev", "prod"]
    assert cf.child_options == {"dev": ["eu", "us"], "prod": ["eu"]}


def test_cascading_union_of_pairs_accepted():
    cf = _cascade_cf()

    class CascIT(IssueType):
        __alias__ = "casc_it"

        env: Annotated[
            tuple[Literal["dev"], Literal["eu", "us"]]
            | tuple[Literal["prod"], Literal["eu"]]
            | tuple[Literal["dev"], None]
            | None,
            cf,
        ] = None

    assert CascIT.__custom_field_map__["env"] is cf


def test_cascading_missing_pair_rejected():
    cf = _cascade_cf()
    with pytest.raises(ConfigurationError, match="child_options pairs not covered by any member"):

        class CascIT(IssueType):
            __alias__ = "casc_missing"

            env: Annotated[tuple[Literal["dev"], Literal["eu"]] | None, cf] = None


def test_cascading_child_outside_parent_rejected():
    cf = _cascade_cf()
    with pytest.raises(ConfigurationError, match=r"child Literal values not in child_options\['prod'\]"):

        class CascIT(IssueType):
            __alias__ = "casc_extra"

            env: Annotated[
                tuple[Literal["dev"], Literal["eu", "us"]]
                | tuple[Literal["prod"], Literal["eu", "x"]]
                | tuple[Literal["dev"], None]
                | None,
                cf,
            ] = None


def test_cascading_orphan_parent_rejected():
    cf = _cascade_cf()
    with pytest.raises(ConfigurationError, match="parent Literal values not in options"):

        class CascIT(IssueType):
            __alias__ = "casc_orphan"

            env: Annotated[
                tuple[Literal["dev"], Literal["eu", "us"]]
                | tuple[Literal["prod"], Literal["eu"]]
                | tuple[Literal["staging"], None]
                | None,
                cf,
            ] = None


def test_cascading_non_tuple_union_rejected():
    cf = _cascade_cf()
    with pytest.raises(ConfigurationError, match="member tuple\\[str, str\\] is not tuple\\[Literal"):

        class CascIT(IssueType):
            __alias__ = "casc_noliteral"

            env: Annotated[tuple[str, str] | None, cf] = None


def test_cascading_round_trip():
    cf = _cascade_cf()

    class CascIT(IssueType):
        __alias__ = "casc_rt"

        env: Annotated[
            tuple[Literal["dev"], Literal["eu", "us"]]
            | tuple[Literal["prod"], Literal["eu"]]
            | tuple[Literal["dev"], None]
            | None,
            cf,
        ] = None

    state = _state_with("cascade")
    instance = CascIT(env=("prod", "eu"))
    fields = build_fields_payload(instance, state)
    assert fields["customfield_10099"] == {"value": "prod", "child": {"value": "eu"}}

    raw = {
        "key": "P-1",
        "fields": {"customfield_10099": {"value": "prod", "child": {"value": "eu"}}},
    }
    back = hydrate(CascIT, raw, state)
    assert back.env == ("prod", "eu")

    # Parent-only: Jira's child is optional; hydrate keeps the None slot.
    fields = build_fields_payload(CascIT(env=("dev", None)), state)
    assert fields["customfield_10099"] == {"value": "dev"}
    raw = {"key": "P-1", "fields": {"customfield_10099": {"value": "dev"}}}
    back = hydrate(CascIT, raw, state)
    assert back.env == ("dev", None)


def test_cascading_bad_tuple_shape_rejected_at_emit():
    cf = _cascade_cf()

    class CascIT(IssueType):
        __alias__ = "casc_badtuple"

        env: Annotated[
            tuple[Literal["dev"], Literal["eu", "us"]] | tuple[Literal["prod"], Literal["eu"]] | None,
            cf,
        ] = None

    state = _state_with("cascade")
    with pytest.raises(ValueError, match="parent, child"):
        build_fields_payload(CascIT.model_construct(env=("dev", "eu", "x")), state)


def test_cascading_single_pair_tree_accepted():
    """A one-pair tree needs no escape hatch: the union-of-tuples form has
    no Literal-single-tuple flattening trap."""
    cf = CustomField(
        alias="one_pair", name="OP", type=CascadingSelectField, options=["dev"], child_options={"dev": ["eu"]}
    )

    class CascIT(IssueType):
        __alias__ = "one_pair_ok"

        env: Annotated[tuple[Literal["dev"], Literal["eu"]] | None, cf] = None

    assert CascIT.__custom_field_map__["env"] is cf


def test_cascading_select_literal_not_confused_with_plain_select():
    """A select-style field rejects a two-tier annotation (set mismatch)."""
    cf = CustomField(alias="sel", name="Sel", type=SelectField, options=["A"])
    with pytest.raises(ConfigurationError, match="in annotation but not in options"):

        class SelIT(IssueType):
            __alias__ = "sel_bad"

            env: Annotated[Literal["A", "B"] | None, cf] = None


# ── plugin_field_type escape hatch (GH #80) ───────────────────────────


def test_plugin_field_type_carries_ids():
    from stint import plugin_field_type

    sprint = plugin_field_type("com.pyxis.greenhopper.jira:gh-sprint")
    assert sprint.jira_type_id == "com.pyxis.greenhopper.jira:gh-sprint"
    assert sprint.searcher_key == ""

    with_searcher = plugin_field_type("a:b", searcher_key="a:bsearcher")
    assert with_searcher.searcher_key == "a:bsearcher"


def test_plugin_field_create_payload_and_passthrough():
    from stint import plugin_field_type

    sprint = plugin_field_type("com.pyxis.greenhopper.jira:gh-sprint")
    cf = CustomField(alias="sprint", name="Sprint", type=sprint)
    state = _state_with("sprint")

    class SprintIT(IssueType):
        __alias__ = "sprint_it"

        sprint: Annotated[list[dict] | None, cf] = None

    # write: raw value passthrough (escape hatch = no transformation)
    fields = build_fields_payload(SprintIT(sprint=[{"id": 34}]), state)
    assert fields["customfield_10099"] == [{"id": 34}]

    # read: raw wire shape passthrough
    raw = {"key": "P-1", "fields": {"customfield_10099": [{"id": 34, "name": "Sprint 3"}]}}
    back = hydrate(SprintIT, raw, state)
    assert back.sprint == [{"id": 34, "name": "Sprint 3"}]


def test_plugin_field_rejects_options():
    from stint import plugin_field_type

    sprint = plugin_field_type("com.pyxis.greenhopper.jira:gh-sprint")
    with pytest.raises(ValueError, match="options only valid for select-style types"):
        CustomField(alias="sprint", name="Sprint", type=sprint, options=["S1"])


def test_plugin_field_rejected_on_tmp_at_plan_time():
    from stint import plugin_field_type
    from stint.dialects.jira.tmp.types import TmpFieldTypeError, tmp_type_key_for

    sprint = plugin_field_type("com.pyxis.greenhopper.jira:gh-sprint")
    with pytest.raises(TmpFieldTypeError):
        tmp_type_key_for(sprint)
