"""Multi-context custom fields: declaration, reflect, diff, stamp, ops, check."""

from typing import Annotated, Any, ClassVar, Literal, cast
from unittest.mock import AsyncMock

import httpx
import pytest
import respx

from stint import (
    CustomField,
    FieldContext,
    PATAuth,
    SelectField,
    StateFile,
    TextField,
    create_engine,
    op,
)
from stint.autogen.desired import build_desired_snapshot
from stint.autogen.diff import (
    AddCustomFieldOption,
    CreateCustomField,
    CreateCustomFieldContext,
    DeleteCustomFieldContext,
    RemoveCustomFieldOption,
    SetCustomFieldContextDefault,
    UpdateCustomFieldContext,
    diff,
)
from stint.autogen.stamp import stamp
from stint.check import (
    _context_for_issue,
    _declared_child_options_for_check,
    _declared_options_for_check,
    _live_options_for_check,
)
from stint.dialects.jira.cloud.field_defaults import (
    build_default_bean,
    default_type_for_field,
    defaults_equal,
    parse_default_value,
)
from stint.exceptions import ConfigurationError, StateFileCorruptError
from stint.fields import CascadingSelectField
from stint.migrations.context import MigrationContext, reset_context, set_context
from stint.schema.issuetype import IssueType
from stint.schema.project import Project
from stint.state.file import CustomFieldContextMapping, CustomFieldMapping, ProjectMapping, SimpleMapping
from stint.state.snapshot import (
    CustomFieldContextSnapshot,
    CustomFieldSnapshot,
    IssueTypeSchemeSnapshot,
    IssueTypeSnapshot,
    ProjectSnapshot,
    ServerInfoSnapshot,
    Snapshot,
)
from stint.validate import validate
from tests._stubs import stub_field_context_nested_reads

BASE = "https://jira.example.com"
CLOUD_ROOT = f"{BASE}/rest/api/3"
SELECT = SelectField.jira_type_id


def _engine():
    return create_engine(f"jira_cloud+{BASE}", auth=PATAuth("tok"))


def _paginated(values: list[Any]) -> dict[str, Any]:
    return {"values": values, "isLast": True, "startAt": 0, "maxResults": len(values)}


def _empty_snapshot() -> Snapshot:
    return Snapshot(server_info=ServerInfoSnapshot(deployment_type="Cloud", version="9", base_url=BASE))


async def _run(engine, state, body):
    ctx = MigrationContext(engine=engine, state=state, direction="upgrade")
    token = set_context(ctx)
    try:
        return await body()
    finally:
        reset_context(token)


# ── Declaration ──────────────────────────────────────────────────────
def test_field_context_requires_alias_and_defaults_name():
    with pytest.raises(ValueError, match="non-empty alias"):
        FieldContext(alias="")
    ctx = FieldContext(alias="plat", projects=("PLAT",), issue_types=("bug",), options=["P0"])
    assert ctx.name == "plat"
    assert ctx.projects == ("PLAT",)
    assert ctx.options == ["P0"]


def test_custom_field_context_validation_errors():
    with pytest.raises(ValueError, match="must be FieldContext"):
        CustomField(
            alias="bad_ctx",
            name="Bad",
            type=SelectField,
            options=["A"],
            contexts=cast("Any", ["nope"]),
        )
    with pytest.raises(ValueError, match="duplicate context alias"):
        CustomField(
            alias="dup_ctx",
            name="Dup",
            type=SelectField,
            options=["A"],
            contexts=[FieldContext(alias="x", projects=("P1",)), FieldContext(alias="x", projects=("P2",))],
        )
    with pytest.raises(ValueError, match="cannot restrict issue types"):
        CustomField(
            alias="glob_it",
            name="Glob",
            type=SelectField,
            options=["A"],
            contexts=[FieldContext(alias="g", issue_types=("bug",))],
        )
    with pytest.raises(ValueError, match="bound to both"):
        CustomField(
            alias="overlap",
            name="Overlap",
            type=SelectField,
            options=["A"],
            contexts=[
                FieldContext(alias="a", projects=("PLAT",)),
                FieldContext(alias="b", projects=("PLAT",)),
            ],
        )
    with pytest.raises(ValueError, match="only one global context"):
        CustomField(
            alias="two_glob",
            name="Two",
            type=SelectField,
            options=["A"],
            contexts=[FieldContext(alias="g1"), FieldContext(alias="g2")],
        )
    with pytest.raises(ValueError, match="options only valid"):
        CustomField(
            alias="text_opts",
            name="Text",
            type=TextField,
            contexts=[FieldContext(alias="p", projects=("PLAT",), options=["A"])],
        )
    with pytest.raises(ValueError, match="cannot be empty"):
        CustomField(
            alias="empty_opts",
            name="Empty",
            type=SelectField,
            options=["A"],
            contexts=[FieldContext(alias="p", projects=("PLAT",), options=[])],
        )
    with pytest.raises(ValueError, match="child_options only valid"):
        CustomField(
            alias="sel_child",
            name="Sel",
            type=SelectField,
            options=["A"],
            contexts=[FieldContext(alias="p", projects=("PLAT",), child_options={"A": ["B"]})],
        )
    with pytest.raises(ValueError, match="not in options"):
        CustomField(
            alias="casc_bad",
            name="Casc",
            type=CascadingSelectField,
            options=["dev"],
            child_options={"dev": ["eu"]},
            contexts=[FieldContext(alias="p", projects=("PLAT",), child_options={"prod": ["us"]})],
        )
    with pytest.raises(ValueError, match="is empty"):
        CustomField(
            alias="casc_empty",
            name="Casc2",
            type=CascadingSelectField,
            options=["dev"],
            child_options={"dev": ["eu"]},
            contexts=[FieldContext(alias="p", projects=("PLAT",), child_options={"dev": []})],
        )


def test_validate_reports_unknown_context_project_and_issuetype():
    CustomField(
        alias="sev_val",
        name="Severity",
        type=SelectField,
        options=["S1"],
        contexts=[FieldContext(alias="x", projects=("NOPE",), issue_types=("ghost",))],
    )
    problems = validate()
    assert any("NOPE" in item for item in problems)
    assert any("ghost" in item for item in problems)

    class Bug(IssueType):
        __alias__ = "bug_val"
        __title__ = "Bug"
        summary: str

    class Plat(Project):
        __key__ = "PLAT"
        __issuetypes__: ClassVar[list] = [Bug]

    CustomField(
        alias="sev_ok",
        name="Severity",
        type=SelectField,
        options=["S1"],
        contexts=[FieldContext(alias="plat", projects=("PLAT",), issue_types=("bug_val",))],
    )
    problems = validate()
    assert not any("sev_ok" in item for item in problems)


def test_desired_snapshot_inherits_field_options_into_contexts():
    CustomField(
        alias="sev_des",
        name="Severity",
        type=SelectField,
        options=["S1", "S2"],
        contexts=[
            FieldContext(alias="plat", projects=("PLAT",)),
            FieldContext(alias="own", projects=("OTHER",), options=["P0"], default="P0"),
        ],
        default="S1",
    )
    desired = build_desired_snapshot()
    field = desired.custom_fields["sev_des"]
    assert field.default == "S1"
    by_alias = {ctx.alias: ctx for ctx in field.contexts}
    assert by_alias["plat"].options == ("S1", "S2")
    assert by_alias["own"].options == ("P0",)
    assert by_alias["own"].default == "P0"


def test_state_roundtrip_and_corrupt_contexts():
    mapping = CustomFieldMapping(
        id="customfield_1",
        options={"S1": "1"},
        contexts={"plat": CustomFieldContextMapping(id="9", options={"P0": "2"}, child_options={"P0": {"c": "3"}})},
    )
    restored = CustomFieldMapping.from_dict(mapping.to_dict())
    assert restored.contexts["plat"].id == "9"
    assert restored.contexts["plat"].child_options["P0"]["c"] == "3"
    with pytest.raises(StateFileCorruptError, match="contexts must be a mapping"):
        CustomFieldMapping.from_dict({"id": "customfield_1", "contexts": ["nope"]})


# ── Defaults ─────────────────────────────────────────────────────────
def test_default_type_and_parse_and_build_cover_field_kinds():
    assert default_type_for_field("") is None
    assert default_type_for_field(SELECT) == "option.single"
    options = {"S1": "10", "dev": "20"}
    children = {"dev": {"eu": "21"}}
    assert parse_default_value(None) is None
    assert parse_default_value({"type": "option.single"}) is None
    assert parse_default_value({"type": "option.single", "optionId": "10"}, options=options) == "S1"
    assert parse_default_value({"type": "option.single", "optionId": "99"}, options=options) == "99"
    assert parse_default_value({"type": "option.multiple", "optionIds": ["10"]}, options=options) == ["S1"]
    assert parse_default_value({"type": "option.multiple", "optionsIds": ["10"]}, options=options) == ["S1"]
    assert parse_default_value({"type": "option.cascading"}, options=options) is None
    assert parse_default_value({"type": "option.cascading", "optionId": "20"}, options=options) == ("dev", None)
    assert parse_default_value(
        {"type": "option.cascading", "optionId": "20", "cascadingOptionId": "21"},
        options=options,
        child_options=children,
    ) == ("dev", "eu")
    assert parse_default_value({"type": "textfield", "text": "hi"}) == "hi"
    assert parse_default_value({"type": "url"}) is None
    assert parse_default_value({"type": "float", "number": 3}) == 3
    assert parse_default_value({"type": "labels", "labels": ["a"]}) == ["a"]
    assert parse_default_value({"type": "project", "projectId": "1"}) == "1"
    assert parse_default_value({"type": "single.user.select"}) is None
    assert parse_default_value({"type": "version.multiple", "versionIds": [1]}) == ["1"]
    assert parse_default_value({"type": "multi.user.select"}) is None
    assert parse_default_value({"type": "unknown"}) is None

    bean = build_default_bean(type_id=SELECT, context_id="5", value=None, options=options, child_options={})
    assert bean == {"contextId": "5", "type": "option.single"}
    assert (
        build_default_bean(type_id=SELECT, context_id="5", value="S1", options=options, child_options={})["optionId"]
        == "10"
    )
    multi = build_default_bean(
        type_id="com.atlassian.jira.plugin.system.customfieldtypes:multiselect",
        context_id="5",
        value=["S1"],
        options=options,
        child_options={},
    )
    assert multi["optionIds"] == ["10"]
    casc = build_default_bean(
        type_id=CascadingSelectField.jira_type_id,
        context_id="5",
        value=("dev", "eu"),
        options=options,
        child_options=children,
    )
    assert casc["cascadingOptionId"] == "21"
    assert (
        build_default_bean(
            type_id=CascadingSelectField.jira_type_id,
            context_id="5",
            value="dev",
            options=options,
            child_options=children,
        )["optionId"]
        == "20"
    )
    assert (
        build_default_bean(type_id=TextField.jira_type_id, context_id="5", value="x", options={}, child_options={})[
            "text"
        ]
        == "x"
    )
    assert (
        build_default_bean(
            type_id="com.atlassian.jira.plugin.system.customfieldtypes:url",
            context_id="5",
            value="https://x",
            options={},
            child_options={},
        )["url"]
        == "https://x"
    )
    assert (
        build_default_bean(
            type_id="com.atlassian.jira.plugin.system.customfieldtypes:float",
            context_id="5",
            value=2,
            options={},
            child_options={},
        )["number"]
        == 2
    )
    assert (
        build_default_bean(
            type_id="com.atlassian.jira.plugin.system.customfieldtypes:datepicker",
            context_id="5",
            value="2026-01-01",
            options={},
            child_options={},
        )["date"]
        == "2026-01-01"
    )
    assert build_default_bean(
        type_id="com.atlassian.jira.plugin.system.customfieldtypes:datetime",
        context_id="5",
        value="2026-01-01T00:00:00.000+0000",
        options={},
        child_options={},
    )["dateTime"]
    assert build_default_bean(
        type_id="com.atlassian.jira.plugin.system.customfieldtypes:labels",
        context_id="5",
        value=["a"],
        options={},
        child_options={},
    )["labels"] == ["a"]
    assert (
        build_default_bean(
            type_id="com.atlassian.jira.plugin.system.customfieldtypes:userpicker",
            context_id="5",
            value="acct",
            options={},
            child_options={},
        )["accountId"]
        == "acct"
    )
    assert build_default_bean(
        type_id="com.atlassian.jira.plugin.system.customfieldtypes:multiuserpicker",
        context_id="5",
        value=["acct"],
        options={},
        child_options={},
    )["accountIds"] == ["acct"]
    assert (
        build_default_bean(
            type_id="com.atlassian.jira.plugin.system.customfieldtypes:grouppicker",
            context_id="5",
            value="g1",
            options={},
            child_options={},
        )["groupId"]
        == "g1"
    )
    assert build_default_bean(
        type_id="com.atlassian.jira.plugin.system.customfieldtypes:multigrouppicker",
        context_id="5",
        value=["g1"],
        options={},
        child_options={},
    )["groupIds"] == ["g1"]
    assert (
        build_default_bean(
            type_id="com.atlassian.jira.plugin.system.customfieldtypes:project",
            context_id="5",
            value="100",
            options={},
            child_options={},
        )["projectId"]
        == "100"
    )
    assert (
        build_default_bean(
            type_id="com.atlassian.jira.plugin.system.customfieldtypes:version",
            context_id="5",
            value="7",
            options={},
            child_options={},
        )["versionId"]
        == "7"
    )
    assert build_default_bean(
        type_id="com.atlassian.jira.plugin.system.customfieldtypes:multiversion",
        context_id="5",
        value=["7"],
        options={},
        child_options={},
    )["versionIds"] == ["7"]
    with pytest.raises(ValueError, match="no default-value type"):
        build_default_bean(type_id="plugin:unknown", context_id="5", value="x", options={}, child_options={})
    with pytest.raises(ValueError, match="not in this context"):
        build_default_bean(type_id=SELECT, context_id="5", value="Nope", options=options, child_options={})
    with pytest.raises(ValueError, match="not in this context"):
        build_default_bean(
            type_id="com.atlassian.jira.plugin.system.customfieldtypes:multiselect",
            context_id="5",
            value=["Nope"],
            options=options,
            child_options={},
        )
    with pytest.raises(ValueError, match="parent option"):
        build_default_bean(
            type_id=CascadingSelectField.jira_type_id,
            context_id="5",
            value=("prod", None),
            options=options,
            child_options=children,
        )
    with pytest.raises(ValueError, match="child option"):
        build_default_bean(
            type_id=CascadingSelectField.jira_type_id,
            context_id="5",
            value=("dev", "us"),
            options=options,
            child_options=children,
        )
    assert defaults_equal(("a", "b"), ["a", "b"])
    assert defaults_equal(["a"], ("a",))
    assert not defaults_equal(["a"], ["a", "b"])
    assert defaults_equal([["a"]], [["a"]])
    assert defaults_equal("x", "x")


def test_build_default_bean_returns_unrecognized_kind(monkeypatch):
    monkeypatch.setattr(
        "stint.dialects.jira.cloud.field_defaults.default_type_for_field",
        lambda _type_id: "unrecognized",
    )
    assert build_default_bean(type_id=SELECT, context_id="5", value="x", options={}, child_options={}) == {
        "contextId": "5",
        "type": "unrecognized",
    }


# ── Diff ─────────────────────────────────────────────────────────────
def test_diff_creates_contexts_after_new_field():
    CustomField(
        alias="sev_new",
        name="Severity",
        type=SelectField,
        options=["S1"],
        default="S1",
        contexts=[FieldContext(alias="plat", name="Platform", projects=("PLAT",), options=["P0"], default="P0")],
    )
    result = diff(
        desired=build_desired_snapshot(), snapshot=_empty_snapshot(), state=StateFile(env="dev", jira_url=BASE)
    )
    assert any(isinstance(c, CreateCustomField) and c.alias == "sev_new" for c in result.changes)
    created = [c for c in result.changes if isinstance(c, CreateCustomFieldContext)]
    assert created[0].alias == "plat"
    assert created[0].options == ("P0",)
    defaults = [c for c in result.changes if isinstance(c, SetCustomFieldContextDefault)]
    assert defaults[0].value == "S1"


def test_diff_global_context_owns_option_list():
    CustomField(
        alias="sev_g",
        name="Severity",
        type=SelectField,
        options=["S1"],
        contexts=[FieldContext(alias="glob", name="Global", options=["S1", "S2"], default="S2")],
    )
    state = StateFile(env="dev", jira_url=BASE)
    state.custom_fields["sev_g"] = CustomFieldMapping(
        id="customfield_1",
        options={"S1": "1"},
        contexts={"glob": CustomFieldContextMapping(id="10", options={"S1": "1"})},
    )
    snap = _empty_snapshot()
    snap.custom_fields["customfield_1"] = CustomFieldSnapshot(
        id="customfield_1",
        name="Severity",
        type_id=SELECT,
        options={"S1": "1"},
        contexts=(
            CustomFieldContextSnapshot(
                id="10",
                name="Global",
                is_global=True,
                options={"S1": "1"},
                default="S1",
            ),
        ),
        default="S1",
    )
    result = diff(desired=build_desired_snapshot(), snapshot=snap, state=state, allow_delete=False)
    adds = [c for c in result.changes if isinstance(c, AddCustomFieldOption)]
    assert adds[0].value == "S2"
    assert adds[0].context == "glob"
    defaults = [c for c in result.changes if isinstance(c, SetCustomFieldContextDefault)]
    assert defaults[0].context == "glob"


def test_diff_updates_bindings_and_warns_on_unmanaged_and_global_delete():
    CustomField(
        alias="sev_u",
        name="Severity",
        type=SelectField,
        options=["S1"],
        contexts=[
            FieldContext(alias="plat", name="Platform 2", description="d", projects=("PLAT",), issue_types=("bug",))
        ],
    )
    state = StateFile(env="dev", jira_url=BASE)
    state.custom_fields["sev_u"] = CustomFieldMapping(
        id="customfield_1",
        contexts={
            "plat": CustomFieldContextMapping(id="20"),
            "gone": CustomFieldContextMapping(id="10"),
            "old": CustomFieldContextMapping(id="30"),
        },
    )
    state.issuetypes["bug"] = SimpleMapping(id="100")
    snap = _empty_snapshot()
    snap.projects["PLAT"] = ProjectSnapshot(id="1", key="PLAT", name="Platform")
    snap.issuetypes["100"] = IssueTypeSnapshot(id="100", name="Bug")
    snap.custom_fields["customfield_1"] = CustomFieldSnapshot(
        id="customfield_1",
        name="Severity",
        type_id=SELECT,
        options={"S1": "1", "S9": "9"},
        contexts=(
            CustomFieldContextSnapshot(id="10", name="Default Context", is_global=True, options={"S1": "1", "S9": "9"}),
            CustomFieldContextSnapshot(
                id="20",
                name="Platform",
                description="",
                project_ids=("1",),
                issue_type_ids=(),
                options={"S1": "1"},
            ),
            CustomFieldContextSnapshot(id="30", name="Old", project_ids=("1",), options={"S1": "1"}),
            CustomFieldContextSnapshot(id="40", name="Unmanaged", project_ids=("1",), options={}),
        ),
    )
    warned = diff(desired=build_desired_snapshot(), snapshot=snap, state=state, allow_delete=False)
    assert any(isinstance(c, UpdateCustomFieldContext) and c.alias == "plat" for c in warned.changes)
    assert any("global context and cannot be deleted" in w for w in warned.warnings)
    assert any("not in schema" in w and "old" in w for w in warned.warnings)
    assert any("Unmanaged" in w for w in warned.warnings)
    deleted = diff(desired=build_desired_snapshot(), snapshot=snap, state=state, allow_delete=True)
    assert any(isinstance(c, DeleteCustomFieldContext) and c.alias == "old" for c in deleted.changes)
    assert any(isinstance(c, RemoveCustomFieldOption) and c.value == "S9" for c in deleted.changes)


def test_diff_matches_live_context_by_name_and_bindings():
    CustomField(
        alias="sev_m",
        name="Severity",
        type=SelectField,
        options=["S1"],
        contexts=[FieldContext(alias="plat", name="Platform", projects=("PLAT",))],
    )
    state = StateFile(env="dev", jira_url=BASE)
    state.custom_fields["sev_m"] = CustomFieldMapping(id="customfield_1")
    snap = _empty_snapshot()
    snap.projects["PLAT"] = ProjectSnapshot(id="1", key="PLAT", name="Platform")
    snap.custom_fields["customfield_1"] = CustomFieldSnapshot(
        id="customfield_1",
        name="Severity",
        type_id=SELECT,
        options={"S1": "1"},
        contexts=(
            CustomFieldContextSnapshot(id="10", name="Default Context", is_global=True, options={"S1": "1"}),
            CustomFieldContextSnapshot(id="20", name="Platform", project_ids=("1",), options={"S1": "1"}),
        ),
    )
    result = diff(desired=build_desired_snapshot(), snapshot=snap, state=state)
    assert not any(isinstance(c, CreateCustomFieldContext) for c in result.changes)


def test_diff_creates_missing_live_context():
    CustomField(
        alias="sev_miss",
        name="Severity",
        type=SelectField,
        options=["S1"],
        contexts=[FieldContext(alias="plat", projects=("PLAT",))],
    )
    state = StateFile(env="dev", jira_url=BASE)
    state.custom_fields["sev_miss"] = CustomFieldMapping(id="customfield_1")
    snap = _empty_snapshot()
    snap.custom_fields["customfield_1"] = CustomFieldSnapshot(
        id="customfield_1",
        name="Severity",
        type_id=SELECT,
        options={"S1": "1"},
        contexts=(CustomFieldContextSnapshot(id="10", name="Default Context", is_global=True, options={"S1": "1"}),),
    )
    result = diff(desired=build_desired_snapshot(), snapshot=snap, state=state)
    assert any(isinstance(c, CreateCustomFieldContext) and c.alias == "plat" for c in result.changes)


def test_diff_matches_context_by_bindings_when_state_id_is_stale():
    CustomField(
        alias="sev_bind",
        name="Severity",
        type=SelectField,
        options=["S1"],
        contexts=[
            FieldContext(alias="plat", name="Wanted", projects=("PLAT",), issue_types=("bug",)),
            FieldContext(alias="glob", name="GlobalWanted"),
        ],
    )
    state = StateFile(env="dev", jira_url=BASE)
    state.custom_fields["sev_bind"] = CustomFieldMapping(
        id="customfield_1",
        contexts={"plat": CustomFieldContextMapping(id="gone")},
    )
    state.issuetypes["bug"] = SimpleMapping(id="100")
    snap = _empty_snapshot()
    snap.projects["PLAT"] = ProjectSnapshot(id="1", key="PLAT", name="Platform")
    snap.custom_fields["customfield_1"] = CustomFieldSnapshot(
        id="customfield_1",
        name="Severity",
        type_id=SELECT,
        options={"S1": "1"},
        contexts=(
            CustomFieldContextSnapshot(id="10", name="Default Context", is_global=True, options={"S1": "1"}),
            CustomFieldContextSnapshot(
                id="20",
                name="Other",
                project_ids=("1",),
                issue_type_ids=("100",),
                options={"S1": "1"},
            ),
            CustomFieldContextSnapshot(id="30", name="Loose", project_ids=("1",), options={"S1": "1"}),
        ),
    )
    result = diff(desired=build_desired_snapshot(), snapshot=snap, state=state)
    assert not any(isinstance(c, CreateCustomFieldContext) and c.alias == "plat" for c in result.changes)
    assert any(isinstance(c, UpdateCustomFieldContext) and c.alias == "plat" for c in result.changes)
    assert not any(isinstance(c, CreateCustomFieldContext) and c.alias == "glob" for c in result.changes)


def test_diff_binding_match_requires_resolved_issue_types_and_unique_hit():
    CustomField(
        alias="sev_amb",
        name="Severity",
        type=SelectField,
        options=["S1"],
        contexts=[
            FieldContext(alias="bugs", name="WantedBugs", projects=("OTHER",), issue_types=("bug",)),
            FieldContext(alias="dup", name="WantedDup", projects=("PLAT",)),
        ],
    )
    state = StateFile(env="dev", jira_url=BASE)
    state.custom_fields["sev_amb"] = CustomFieldMapping(id="customfield_1")
    snap = _empty_snapshot()
    snap.projects["PLAT"] = ProjectSnapshot(id="1", key="PLAT", name="Platform")
    snap.projects["OTHER"] = ProjectSnapshot(id="2", key="OTHER", name="Other")
    snap.custom_fields["customfield_1"] = CustomFieldSnapshot(
        id="customfield_1",
        name="Severity",
        type_id=SELECT,
        options={"S1": "1"},
        contexts=(
            CustomFieldContextSnapshot(id="10", name="Default Context", is_global=True, options={"S1": "1"}),
            CustomFieldContextSnapshot(id="20", name="A", project_ids=("1",), options={"S1": "1"}),
            CustomFieldContextSnapshot(id="21", name="B", project_ids=("1",), options={"S1": "1"}),
            CustomFieldContextSnapshot(
                id="30", name="Bugs", project_ids=("2",), issue_type_ids=("100",), options={"S1": "1"}
            ),
        ),
    )
    missing_issue = diff(desired=build_desired_snapshot(), snapshot=snap, state=state)
    assert any(isinstance(c, CreateCustomFieldContext) and c.alias == "bugs" for c in missing_issue.changes)
    assert any(isinstance(c, CreateCustomFieldContext) and c.alias == "dup" for c in missing_issue.changes)

    CustomField(
        alias="sev_any",
        name="Severity Any",
        type=SelectField,
        options=["S1"],
        contexts=[FieldContext(alias="plat", name="WantedAny", projects=("PLAT",))],
    )
    state.custom_fields["sev_any"] = CustomFieldMapping(id="customfield_2")
    snap.custom_fields["customfield_2"] = CustomFieldSnapshot(
        id="customfield_2",
        name="Severity Any",
        type_id=SELECT,
        options={"S1": "1"},
        contexts=(
            CustomFieldContextSnapshot(
                id="40",
                name="Restricted",
                project_ids=("1",),
                issue_type_ids=("100",),
                is_any_issue_type=False,
                options={"S1": "1"},
            ),
        ),
    )
    restricted = diff(desired=build_desired_snapshot(), snapshot=snap, state=state)
    assert any(isinstance(c, CreateCustomFieldContext) and c.alias == "plat" for c in restricted.changes)


def test_diff_field_level_default_when_no_contexts():
    CustomField(alias="sev_d", name="Severity", type=SelectField, options=["S1"], default="S1")
    state = StateFile(env="dev", jira_url=BASE)
    state.custom_fields["sev_d"] = CustomFieldMapping(id="customfield_1", options={"S1": "1"})
    snap = _empty_snapshot()
    snap.custom_fields["customfield_1"] = CustomFieldSnapshot(
        id="customfield_1", name="Severity", type_id=SELECT, options={"S1": "1"}, default=None
    )
    result = diff(desired=build_desired_snapshot(), snapshot=snap, state=state)
    assert any(isinstance(c, SetCustomFieldContextDefault) and c.context is None for c in result.changes)


# ── Stamp ────────────────────────────────────────────────────────────
def test_stamp_records_declared_contexts():
    CustomField(
        alias="sev_s",
        name="Severity",
        type=SelectField,
        options=["S1"],
        contexts=[
            FieldContext(alias="plat", name="Platform", projects=("PLAT",)),
            FieldContext(alias="missing", name="Missing", projects=("GONE",)),
        ],
    )
    state = StateFile(env="dev", jira_url=BASE)
    state.custom_fields["sev_s"] = CustomFieldMapping(id="customfield_1")
    state.projects["PLAT"] = ProjectMapping(id="1", key="PLAT")
    snap = _empty_snapshot()
    snap.custom_fields["customfield_1"] = CustomFieldSnapshot(
        id="customfield_1",
        name="Severity",
        type_id=SELECT,
        contexts=(
            CustomFieldContextSnapshot(id="10", name="Default Context", is_global=True),
            CustomFieldContextSnapshot(id="20", name="Platform", project_ids=("1",), options={"S1": "1"}),
        ),
    )
    report = stamp(state, snap)
    assert state.custom_fields["sev_s"].contexts["plat"].id == "20"
    assert ("custom_field_context", "sev_s.missing") in report.unmatched


def test_stamp_matches_context_by_bindings_when_name_differs():
    CustomField(
        alias="sev_b",
        name="Severity",
        type=SelectField,
        options=["S1"],
        contexts=[FieldContext(alias="plat", name="Wanted", projects=("PLAT",), issue_types=("bug",))],
    )
    state = StateFile(env="dev", jira_url=BASE)
    state.custom_fields["sev_b"] = CustomFieldMapping(id="customfield_1")
    state.projects["PLAT"] = ProjectMapping(id="1", key="PLAT")
    state.issuetypes["bug"] = SimpleMapping(id="100")
    snap = _empty_snapshot()
    snap.custom_fields["customfield_1"] = CustomFieldSnapshot(
        id="customfield_1",
        name="Severity",
        type_id=SELECT,
        contexts=(CustomFieldContextSnapshot(id="20", name="Other", project_ids=("1",), issue_type_ids=("100",)),),
    )
    stamp(state, snap)
    assert state.custom_fields["sev_b"].contexts["plat"].id == "20"


def test_stamp_skips_missing_live_field_and_already_recorded_contexts():
    CustomField(
        alias="sev_skip",
        name="Severity",
        type=SelectField,
        options=["S1"],
        contexts=[FieldContext(alias="plat", name="Platform", projects=("PLAT",))],
    )
    CustomField(
        alias="sev_gone",
        name="Gone",
        type=SelectField,
        options=["S1"],
        contexts=[FieldContext(alias="plat", name="Platform", projects=("PLAT",))],
    )
    state = StateFile(env="dev", jira_url=BASE)
    state.custom_fields["sev_skip"] = CustomFieldMapping(
        id="customfield_1", contexts={"plat": CustomFieldContextMapping(id="20")}
    )
    state.custom_fields["sev_gone"] = CustomFieldMapping(id="customfield_missing")
    snap = _empty_snapshot()
    snap.custom_fields["customfield_1"] = CustomFieldSnapshot(
        id="customfield_1",
        name="Severity",
        type_id=SELECT,
        contexts=(CustomFieldContextSnapshot(id="20", name="Platform", project_ids=("1",)),),
    )
    report = stamp(state, snap)
    assert state.custom_fields["sev_skip"].contexts["plat"].id == "20"
    assert ("custom_field_context", "sev_skip.plat", "20") not in report.matched


def test_stamp_binding_match_covers_unresolved_and_ambiguous_contexts():
    CustomField(
        alias="sev_u",
        name="Severity",
        type=SelectField,
        options=["S1"],
        contexts=[
            FieldContext(alias="bugs", name="WantedBugs", projects=("OTHER",), issue_types=("bug",)),
            FieldContext(alias="glob", name="WantedGlob"),
            FieldContext(alias="dup", name="WantedDup", projects=("PLAT",)),
            FieldContext(alias="mismatch", name="WantedMis", projects=("THIRD",), issue_types=("bug",)),
        ],
    )
    state = StateFile(env="dev", jira_url=BASE)
    state.custom_fields["sev_u"] = CustomFieldMapping(id="customfield_1")
    state.projects["PLAT"] = ProjectMapping(id="1", key="PLAT")
    state.projects["OTHER"] = ProjectMapping(id="2", key="OTHER")
    state.projects["THIRD"] = ProjectMapping(id="3", key="THIRD")
    snap = _empty_snapshot()
    snap.custom_fields["customfield_1"] = CustomFieldSnapshot(
        id="customfield_1",
        name="Severity",
        type_id=SELECT,
        contexts=(
            CustomFieldContextSnapshot(id="10", name="Default Context", is_global=True),
            CustomFieldContextSnapshot(id="20", name="A", project_ids=("1",)),
            CustomFieldContextSnapshot(id="21", name="B", project_ids=("1",)),
            CustomFieldContextSnapshot(id="30", name="Scoped", project_ids=("1",), issue_type_ids=("100",)),
        ),
    )
    report = stamp(state, snap)
    unmatched = {alias for kind, alias in report.unmatched if kind == "custom_field_context"}
    assert "sev_u.bugs" in unmatched
    assert "sev_u.dup" in unmatched
    assert "sev_u.mismatch" in unmatched
    assert state.custom_fields["sev_u"].contexts["glob"].id == "10"

    state.issuetypes["bug"] = SimpleMapping(id="100")
    state.custom_fields["sev_u"].contexts.clear()
    snap.custom_fields["customfield_1"] = CustomFieldSnapshot(
        id="customfield_1",
        name="Severity",
        type_id=SELECT,
        contexts=(
            CustomFieldContextSnapshot(id="10", name="Default Context", is_global=True),
            CustomFieldContextSnapshot(id="40", name="WrongProjects", project_ids=("9",), issue_type_ids=("100",)),
            CustomFieldContextSnapshot(id="41", name="WrongIssues", project_ids=("3",), issue_type_ids=("101",)),
        ),
    )
    report = stamp(state, snap)
    unmatched = {alias for kind, alias in report.unmatched if kind == "custom_field_context"}
    assert "sev_u.mismatch" in unmatched
    assert "sev_u.dup" in unmatched


# ── Check helpers ────────────────────────────────────────────────────
def test_check_helpers_resolve_declared_and_live_context_options():
    cf = CustomField(
        alias="sev_c",
        name="Severity",
        type=SelectField,
        options=["S1"],
        contexts=[
            FieldContext(alias="plat", name="Platform", projects=("PLAT",), options=["P0"]),
            FieldContext(alias="other", name="Other", projects=("OTHER",), issue_types=("bug",), options=["B0"]),
        ],
    )
    assert _context_for_issue(cf, "NONE", "bug") is None
    assert _declared_options_for_check(cf, "PLAT", "task") == ("P0",)
    assert _declared_options_for_check(cf, "OTHER", "bug") == ("B0",)
    assert _declared_options_for_check(cf, "OTHER", "task") == ("S1",)
    casc = CustomField(
        alias="env_c",
        name="Env",
        type=CascadingSelectField,
        options=["dev"],
        child_options={"dev": ["eu"]},
        contexts=[FieldContext(alias="plat", projects=("PLAT",), child_options={"dev": ["us"]})],
    )
    assert _declared_child_options_for_check(casc, "PLAT", "bug") == {"dev": ["us"]}
    mapping = CustomFieldMapping(id="customfield_1", contexts={"plat": CustomFieldContextMapping(id="20")})
    snap = CustomFieldSnapshot(
        id="customfield_1",
        name="Severity",
        type_id=SELECT,
        options={"S1": "1"},
        contexts=(CustomFieldContextSnapshot(id="20", name="Platform", options={"P0": "2"}),),
    )
    options, _children, label = _live_options_for_check(cf, snap, mapping, "PLAT", "task")
    assert options == {"P0": "2"}
    assert "plat" in label
    bare = CustomFieldMapping(id="customfield_1")
    named_snap = CustomFieldSnapshot(
        id="customfield_1",
        name="Severity",
        type_id=SELECT,
        options={"S1": "1"},
        contexts=(CustomFieldContextSnapshot(id="20", name="Platform", options={"P0": "2"}),),
    )
    options, _children, _label = _live_options_for_check(cf, named_snap, bare, "PLAT", "task")
    assert options == {"P0": "2"}
    missing_snap = CustomFieldSnapshot(id="customfield_1", name="Severity", type_id=SELECT, options={"S1": "1"})
    options, _children, label = _live_options_for_check(cf, missing_snap, bare, "PLAT", "task")
    assert options == {"S1": "1"}
    plain = CustomField(alias="plain_c", name="Plain", type=SelectField, options=["S1"])
    options, _children, label = _live_options_for_check(plain, missing_snap, bare, "PLAT", "bug")
    assert label == ""


# ── Reflect / dialect writes ─────────────────────────────────────────
@pytest.mark.asyncio
@respx.mock
async def test_reflect_reads_all_contexts_bindings_options_and_defaults():
    respx.get(f"{CLOUD_ROOT}/field/customfield_1/context").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {"id": "", "name": "skip"},
                    {"id": "10", "name": "Default Context", "isGlobalContext": True, "isAnyIssueType": True},
                    {
                        "id": "20",
                        "name": "Platform",
                        "description": "scoped",
                        "isGlobalContext": False,
                        "isAnyIssueType": False,
                    },
                ]
            ),
        )
    )
    respx.get(f"{CLOUD_ROOT}/field/customfield_1/context/projectmapping").mock(
        return_value=httpx.Response(
            200, json=_paginated([{"contextId": "20", "projectId": "1"}, {"contextId": "", "projectId": "2"}])
        )
    )
    respx.get(f"{CLOUD_ROOT}/field/customfield_1/context/issuetypemapping").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {"contextId": "20", "issueTypeId": "100"},
                    {"contextId": "20", "isAnyIssueType": True, "issueTypeId": "101"},
                    {"contextId": "20"},
                    {"contextId": "", "issueTypeId": "102"},
                ]
            ),
        )
    )
    respx.get(f"{CLOUD_ROOT}/field/customfield_1/context/defaultValues").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {"contextId": "", "defaultValues": []},
                    {"contextId": "10", "defaultValues": "nope"},
                    {
                        "contextId": "10",
                        "defaultValues": [
                            {"isAnyIssueType": True, "value": {"type": "option.single", "optionId": "1"}},
                        ],
                    },
                    {
                        "contextId": "20",
                        "defaultValues": [{"value": {"type": "option.single", "optionId": "2"}}],
                    },
                    {"contextId": "30", "defaultValues": [{"value": "not-a-dict"}]},
                ]
            ),
        )
    )
    respx.get(f"{CLOUD_ROOT}/field/customfield_1/context/10/option").mock(
        return_value=httpx.Response(200, json=_paginated([{"id": "1", "value": "S1"}]))
    )
    respx.get(f"{CLOUD_ROOT}/field/customfield_1/context/20/option").mock(
        return_value=httpx.Response(200, json=_paginated([{"id": "2", "value": "P0"}]))
    )
    async with _engine() as eng:
        contexts = await eng.dialect._reflect_field_contexts("customfield_1", SELECT)
    assert [item.id for item in contexts] == ["10", "20"]
    assert contexts[0].options == {"S1": "1"}
    assert contexts[0].default == "S1"
    assert contexts[1].project_ids == ("1",)
    assert contexts[1].issue_type_ids == ("100",)
    assert contexts[1].default == "P0"


@pytest.mark.asyncio
@respx.mock
async def test_reflect_falls_back_to_deprecated_defaults_and_tolerates_mapping_errors():
    respx.get(f"{CLOUD_ROOT}/field/customfield_2/context").mock(
        return_value=httpx.Response(
            200, json=_paginated([{"id": "10", "name": "Default Context", "isGlobalContext": True}])
        )
    )
    respx.get(f"{CLOUD_ROOT}/field/customfield_2/context/projectmapping").mock(
        return_value=httpx.Response(404, json={})
    )
    respx.get(f"{CLOUD_ROOT}/field/customfield_2/context/issuetypemapping").mock(
        return_value=httpx.Response(404, json={})
    )
    respx.get(f"{CLOUD_ROOT}/field/customfield_2/context/defaultValues").mock(return_value=httpx.Response(404, json={}))
    respx.get(f"{CLOUD_ROOT}/field/customfield_2/context/defaultValue").mock(
        return_value=httpx.Response(
            200, json=_paginated([{"contextId": "10", "type": "textfield", "text": "hello"}, {"type": "textfield"}])
        )
    )
    async with _engine() as eng:
        contexts = await eng.dialect._reflect_field_contexts("customfield_2", TextField.jira_type_id)
    assert contexts[0].default == "hello"
    assert contexts[0].options == {}


@pytest.mark.asyncio
@respx.mock
async def test_reflect_default_reads_fail_soft_when_both_apis_are_absent():
    respx.get(f"{CLOUD_ROOT}/field/customfield_3/context").mock(
        return_value=httpx.Response(200, json=_paginated([{"id": "10", "isGlobalContext": True}]))
    )
    respx.get(f"{CLOUD_ROOT}/field/customfield_3/context/projectmapping").mock(
        return_value=httpx.Response(200, json=_paginated([]))
    )
    respx.get(f"{CLOUD_ROOT}/field/customfield_3/context/issuetypemapping").mock(
        return_value=httpx.Response(200, json=_paginated([]))
    )
    respx.get(f"{CLOUD_ROOT}/field/customfield_3/context/defaultValues").mock(return_value=httpx.Response(404, json={}))
    respx.get(f"{CLOUD_ROOT}/field/customfield_3/context/defaultValue").mock(return_value=httpx.Response(403, json={}))
    respx.get(f"{CLOUD_ROOT}/field/customfield_3/context/10/option").mock(
        return_value=httpx.Response(200, json=_paginated([{"id": "1", "value": "S1"}]))
    )
    async with _engine() as eng:
        contexts = await eng.dialect._reflect_field_contexts("customfield_3", TextField.jira_type_id)
        parents, children = await eng.dialect.field_option_maps("customfield_3")
    assert contexts[0].default is None
    assert parents == {"S1": "1"}
    assert children == {}


@pytest.mark.asyncio
@respx.mock
async def test_reflect_custom_fields_uses_first_context_when_none_is_global():
    respx.get(f"{CLOUD_ROOT}/serverInfo").mock(
        return_value=httpx.Response(200, json={"baseUrl": BASE, "version": "9", "deploymentType": "Cloud"})
    )
    respx.get(f"{CLOUD_ROOT}/field").mock(return_value=httpx.Response(200, json=[]))
    respx.get(f"{CLOUD_ROOT}/field/search").mock(
        return_value=httpx.Response(
            200,
            json=_paginated([{"id": "customfield_9", "name": "Scoped", "schema": {"custom": SELECT}}]),
        )
    )
    respx.get(f"{CLOUD_ROOT}/issuetype").mock(return_value=httpx.Response(200, json=[]))
    for path in (
        "/project/search",
        "/screens",
        "/screenscheme",
        "/issuetypescheme",
        "/issuetypescheme/mapping",
        "/issuetypescheme/project",
        "/issuetypescreenscheme",
        "/issuetypescreenscheme/project",
        "/fieldconfiguration",
        "/fieldconfigurationscheme",
        "/fieldconfigurationscheme/project",
        "/issuesecurityschemes/project",
        "/role",
        "/workflowscheme",
        "/workflowscheme/project",
    ):
        respx.get(f"{CLOUD_ROOT}{path}").mock(return_value=httpx.Response(200, json=_paginated([])))
    respx.get(f"{CLOUD_ROOT}/issuesecurityschemes").mock(
        return_value=httpx.Response(200, json={"issueSecuritySchemes": []})
    )
    respx.get(f"{CLOUD_ROOT}/permissionscheme").mock(return_value=httpx.Response(200, json={"permissionSchemes": []}))
    respx.get(f"{CLOUD_ROOT}/workflows/search").mock(
        return_value=httpx.Response(200, json={"values": [], "statuses": [], "isLast": True})
    )
    respx.get(f"{CLOUD_ROOT}/field/customfield_9/context").mock(
        return_value=httpx.Response(200, json=_paginated([{"id": "20", "name": "Only", "isGlobalContext": False}]))
    )
    respx.get(f"{CLOUD_ROOT}/field/customfield_9/context/20/option").mock(
        return_value=httpx.Response(200, json=_paginated([{"id": "2", "value": "P0"}]))
    )
    stub_field_context_nested_reads(respx.mock, CLOUD_ROOT)
    from tests._stubs import stub_priority_and_resolution_catalogs

    stub_priority_and_resolution_catalogs(respx.mock, CLOUD_ROOT)
    async with _engine() as eng:
        snap = await eng.reflect()
    assert snap.custom_fields["customfield_9"].options == {"P0": "2"}


@pytest.mark.asyncio
@respx.mock
async def test_dialect_context_writes_and_default_fallback():
    respx.post(f"{CLOUD_ROOT}/field/customfield_1/context").mock(
        side_effect=[httpx.Response(201, json={"id": "20"}), httpx.Response(201, json={"id": "21"})]
    )
    put_ctx = respx.put(f"{CLOUD_ROOT}/field/customfield_1/context/20").mock(return_value=httpx.Response(204))
    respx.put(f"{CLOUD_ROOT}/field/customfield_1/context/20/project").mock(return_value=httpx.Response(204))
    respx.post(f"{CLOUD_ROOT}/field/customfield_1/context/20/project/remove").mock(return_value=httpx.Response(204))
    respx.put(f"{CLOUD_ROOT}/field/customfield_1/context/20/issuetype").mock(return_value=httpx.Response(204))
    respx.post(f"{CLOUD_ROOT}/field/customfield_1/context/20/issuetype/remove").mock(return_value=httpx.Response(204))
    respx.delete(f"{CLOUD_ROOT}/field/customfield_1/context/20").mock(return_value=httpx.Response(404, json={}))
    respx.get(f"{CLOUD_ROOT}/field/customfield_1/context").mock(
        return_value=httpx.Response(200, json=_paginated([{"id": "20", "name": "Platform"}]))
    )
    stub_field_context_nested_reads(respx.mock, CLOUD_ROOT)
    respx.get(f"{CLOUD_ROOT}/field/customfield_1/context/20/option").mock(
        return_value=httpx.Response(200, json=_paginated([{"id": "2", "value": "P0"}]))
    )
    respx.post(f"{CLOUD_ROOT}/field/customfield_1/context/20/option").mock(
        return_value=httpx.Response(200, json={"options": [{"id": "3", "value": "P1"}]})
    )
    respx.delete(f"{CLOUD_ROOT}/field/customfield_1/context/20/option/3").mock(return_value=httpx.Response(204))
    v2 = respx.put(f"{CLOUD_ROOT}/field/customfield_1/context/defaultValues").mock(
        side_effect=[httpx.Response(404, json={}), httpx.Response(204)]
    )
    v1 = respx.put(f"{CLOUD_ROOT}/field/customfield_1/context/defaultValue").mock(return_value=httpx.Response(204))
    async with _engine() as eng:
        dialect = eng.dialect
        assert await dialect.list_field_contexts("customfield_1")
        created = await dialect.create_field_context(
            "customfield_1", name="Platform", description="d", project_ids=["1"], issue_type_ids=["100"]
        )
        assert created == "20"
        await dialect.update_field_context("customfield_1", "20")
        assert not put_ctx.called
        await dialect.update_field_context("customfield_1", "20", name="Platform 2")
        await dialect.assign_field_context_projects("customfield_1", "20", project_ids=[])
        await dialect.assign_field_context_projects("customfield_1", "20", project_ids=["1"])
        await dialect.remove_field_context_projects("customfield_1", "20", project_ids=[])
        await dialect.remove_field_context_projects("customfield_1", "20", project_ids=["1"])
        await dialect.add_field_context_issue_types("customfield_1", "20")
        await dialect.add_field_context_issue_types("customfield_1", "20", any_issue_type=True)
        await dialect.add_field_context_issue_types("customfield_1", "20", issue_type_ids=["100"])
        await dialect.remove_field_context_issue_types("customfield_1", "20", issue_type_ids=[])
        await dialect.remove_field_context_issue_types("customfield_1", "20", issue_type_ids=["100"])
        projects, issues, any_issue = await dialect.context_binding_ids("customfield_1", "20")
        assert projects == ()
        assert issues == ()
        assert any_issue is True
        parents, _children = await dialect.field_context_option_maps("customfield_1", "20")
        assert parents == {"P0": "2"}
        assert await dialect.add_custom_field_option("customfield_1", "P1", context_id="20") == "3"
        await dialect.delete_custom_field_option("customfield_1", "3", context_id="20")
        await dialect.set_field_context_default(
            "customfield_1", "20", type_id=SELECT, value="P0", options={"P0": "2"}, child_options={}
        )
        assert v1.called
        await dialect.set_field_context_default(
            "customfield_1", "ctx", type_id=SELECT, value=None, options={}, child_options={}
        )
        assert v2.call_count == 2
        await dialect.delete_field_context("customfield_1", "20")
        await dialect.create_field_context("customfield_1", name="Global")


# ── Ops ──────────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_context_ops_create_update_delete_and_defaults():
    engine = _engine()
    engine.dialect.list_field_contexts = AsyncMock(
        return_value=[{"id": "10", "name": "Default Context", "isGlobalContext": True}]
    )
    engine.dialect.create_field_context = AsyncMock(return_value="20")
    engine.dialect.update_field_context = AsyncMock()
    engine.dialect.context_binding_ids = AsyncMock(return_value=((), (), True))
    engine.dialect.assign_field_context_projects = AsyncMock()
    engine.dialect.remove_field_context_projects = AsyncMock()
    engine.dialect.add_field_context_issue_types = AsyncMock()
    engine.dialect.remove_field_context_issue_types = AsyncMock()
    engine.dialect.field_context_option_maps = AsyncMock(return_value=({}, {}))
    engine.dialect.add_custom_field_options = AsyncMock(return_value={"P0": "2"})
    engine.dialect.add_custom_field_option = AsyncMock(return_value="2")
    engine.dialect.delete_custom_field_option = AsyncMock()
    engine.dialect.set_field_context_default = AsyncMock()
    engine.dialect.delete_field_context = AsyncMock()
    state = StateFile(env="dev", jira_url=BASE)
    state.custom_fields["sev"] = CustomFieldMapping(id="customfield_1", options={"S1": "1"})
    state.projects["PLAT"] = ProjectMapping(id="1", key="PLAT")
    state.issuetypes["bug"] = SimpleMapping(id="100")
    try:
        created = await _run(
            engine,
            state,
            lambda: op.create_custom_field_context(
                field_alias="sev",
                alias="plat",
                name="Platform",
                projects=["PLAT"],
                issue_types=["bug"],
                options=["P0"],
                default="P0",
                type_id=SELECT,
            ),
        )
        assert created == "20"
        again = await _run(
            engine,
            state,
            lambda: op.create_custom_field_context(
                field_alias="sev",
                alias="plat",
                name="Platform",
                projects=["PLAT"],
                options=["P0"],
                default="P0",
                type_id=SELECT,
            ),
        )
        assert again == "20"
        await _run(
            engine,
            state,
            lambda: op.update_custom_field_context(field_alias="sev", alias="plat", name="Platform 2"),
        )
        engine.dialect.context_binding_ids = AsyncMock(return_value=(("1",), ("100",), False))
        await _run(
            engine,
            state,
            lambda: op.update_custom_field_context(
                field_alias="sev", alias="plat", projects=["PLAT"], issue_types=["bug"]
            ),
        )
        await _run(engine, state, lambda: op.add_custom_field_option(field_alias="sev", value="P0", context="plat"))
        await _run(
            engine, state, lambda: op.set_custom_field_context_default(field_alias="sev", value="S1", type_id=SELECT)
        )
        await _run(
            engine,
            state,
            lambda: op.set_custom_field_context_default(field_alias="sev", value="P0", type_id=SELECT, context="plat"),
        )
        engine.dialect.list_field_contexts = AsyncMock(
            return_value=[{"id": "20", "name": "Platform", "isGlobalContext": False}]
        )
        await _run(engine, state, lambda: op.delete_custom_field_context(field_alias="sev", alias="plat"))
        assert "plat" not in state.custom_fields["sev"].contexts
        await _run(engine, state, lambda: op.delete_custom_field_context(field_alias="sev", alias="plat"))
        await _run(engine, state, lambda: op.delete_custom_field_context(field_alias="missing", alias="plat"))
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_create_global_context_adopts_live_global_and_resume_paths():
    engine = _engine()
    engine.dialect.list_field_contexts = AsyncMock(
        side_effect=[
            [{"id": "10", "name": "Default Context", "isGlobalContext": True}],
            [{"id": "10", "name": "Global", "isGlobalContext": True}],
            [{"id": "10", "name": "Global", "isGlobalContext": True}],
        ]
    )
    engine.dialect.update_field_context = AsyncMock()
    engine.dialect.context_binding_ids = AsyncMock(return_value=((), (), True))
    engine.dialect.field_context_option_maps = AsyncMock(return_value=({"S1": "1"}, {}))
    engine.dialect.add_custom_field_options = AsyncMock(return_value={})
    engine.dialect.create_field_context = AsyncMock(return_value="99")
    state = StateFile(env="dev", jira_url=BASE)
    state.custom_fields["sev"] = CustomFieldMapping(id="customfield_1")
    try:
        adopted = await _run(
            engine,
            state,
            lambda: op.create_custom_field_context(field_alias="sev", alias="glob", name="Global"),
        )
        assert adopted == "10"
        engine.dialect.list_field_contexts = AsyncMock(
            return_value=[
                {"id": "10", "name": "A", "isGlobalContext": True},
                {"id": "11", "name": "B", "isGlobalContext": True},
            ]
        )
        state.custom_fields["sev"].contexts.clear()
        with pytest.raises(ConfigurationError, match="multiple global"):
            await _run(
                engine,
                state,
                lambda: op.create_custom_field_context(field_alias="sev", alias="glob2", name="Global"),
            )
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_context_op_errors_and_cascading_fill():
    engine = _engine()
    engine.dialect.list_field_contexts = AsyncMock(return_value=[{"id": "10", "isGlobalContext": True}])
    engine.dialect.context_binding_ids = AsyncMock(return_value=(("9",), ("8",), False))
    engine.dialect.remove_field_context_projects = AsyncMock()
    engine.dialect.assign_field_context_projects = AsyncMock()
    engine.dialect.remove_field_context_issue_types = AsyncMock()
    engine.dialect.add_field_context_issue_types = AsyncMock()
    engine.dialect.add_custom_field_options = AsyncMock(side_effect=[{"dev": "1"}, {"eu": "2"}])
    engine.dialect.field_context_option_maps = AsyncMock(return_value=({}, {}))
    engine.dialect.create_field_context = AsyncMock(return_value="20")
    engine.dialect.update_field_context = AsyncMock()
    engine.dialect.set_field_context_default = AsyncMock()
    engine.dialect.delete_field_context = AsyncMock()
    state = StateFile(env="dev", jira_url=BASE)
    state.custom_fields["env"] = CustomFieldMapping(id="customfield_1")
    state.projects["PLAT"] = ProjectMapping(id="1", key="PLAT")
    try:
        with pytest.raises(ConfigurationError, match="not in state"):
            await _run(
                engine,
                state,
                lambda: op.create_custom_field_context(
                    field_alias="env", alias="plat", name="Platform", projects=["NOPE"]
                ),
            )
        created = await _run(
            engine,
            state,
            lambda: op.create_custom_field_context(
                field_alias="env",
                alias="plat",
                name="Platform",
                projects=["PLAT"],
                options=["dev"],
                child_options={"dev": ["eu"]},
            ),
        )
        assert created == "20"
        again = await _run(
            engine,
            state,
            lambda: op.create_custom_field_context(
                field_alias="env",
                alias="plat",
                name="Platform",
                projects=["PLAT"],
                options=["dev"],
                child_options={"dev": ["eu"]},
            ),
        )
        assert again == "20"
        with pytest.raises(ConfigurationError, match="not in options"):
            await _run(
                engine,
                state,
                lambda: op.create_custom_field_context(
                    field_alias="env",
                    alias="plat",
                    name="Platform",
                    child_options={"missing": ["x"]},
                ),
            )
        with pytest.raises(ConfigurationError, match="not in state"):
            await _run(engine, state, lambda: op.update_custom_field_context(field_alias="env", alias="nope"))
        with pytest.raises(ConfigurationError, match="not in state"):
            await _run(
                engine,
                state,
                lambda: op.add_custom_field_option(field_alias="env", value="x", context="nope"),
            )
        engine.dialect.list_field_contexts = AsyncMock(
            return_value=[{"id": "10", "name": "Default Context", "isGlobalContext": True}]
        )
        state.custom_fields["env"].contexts["glob"] = CustomFieldContextMapping(id="10")
        with pytest.raises(ConfigurationError, match="global context"):
            await _run(engine, state, lambda: op.delete_custom_field_context(field_alias="env", alias="glob"))
        engine.dialect.list_field_contexts = AsyncMock(return_value=[])
        state.custom_fields["empty"] = CustomFieldMapping(id="customfield_2")
        with pytest.raises(ConfigurationError, match="no global context"):
            await _run(
                engine,
                state,
                lambda: op.set_custom_field_context_default(field_alias="empty", value="x", type_id=SELECT),
            )
        with pytest.raises(ConfigurationError, match="not in state"):
            await _run(
                engine,
                state,
                lambda: op.set_custom_field_context_default(
                    field_alias="env", value="x", type_id=SELECT, context="missing"
                ),
            )
        engine.dialect.list_field_contexts = AsyncMock(return_value=[{"id": "77", "name": "Platform"}])
        from stint.state.file import PendingCreate

        state.pending_creates["custom_field_context:env.resume"] = PendingCreate(
            kind="custom_field_context", alias="env.resume", name="Platform"
        )
        adopted = await _run(
            engine,
            state,
            lambda: op.create_custom_field_context(
                field_alias="env", alias="resume", name="Platform", projects=["PLAT"]
            ),
        )
        assert adopted == "77"
        engine.dialect.list_field_contexts = AsyncMock(
            return_value=[{"id": "1", "name": "Dup"}, {"id": "2", "name": "Dup"}]
        )
        state.pending_creates["custom_field_context:env.dup"] = PendingCreate(
            kind="custom_field_context", alias="env.dup", name="Dup"
        )
        with pytest.raises(ConfigurationError, match="multiple Jira contexts"):
            await _run(
                engine,
                state,
                lambda: op.create_custom_field_context(field_alias="env", alias="dup", name="Dup", projects=["PLAT"]),
            )
        engine.dialect.list_field_contexts = AsyncMock(return_value=[{"id": "3", "name": "platform"}])
        state.pending_creates["custom_field_context:env.fold"] = PendingCreate(
            kind="custom_field_context", alias="env.fold", name="Platform"
        )
        folded = await _run(
            engine,
            state,
            lambda: op.create_custom_field_context(field_alias="env", alias="fold", name="Platform", projects=["PLAT"]),
        )
        assert folded == "3"
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_reconcile_clears_issue_types_and_updates_bindings():
    engine = _engine()
    engine.dialect.context_binding_ids = AsyncMock(return_value=(("1", "2"), ("100",), False))
    engine.dialect.remove_field_context_projects = AsyncMock()
    engine.dialect.assign_field_context_projects = AsyncMock()
    engine.dialect.remove_field_context_issue_types = AsyncMock()
    engine.dialect.add_field_context_issue_types = AsyncMock()
    engine.dialect.update_field_context = AsyncMock()
    state = StateFile(env="dev", jira_url=BASE)
    state.custom_fields["sev"] = CustomFieldMapping(
        id="customfield_1", contexts={"plat": CustomFieldContextMapping(id="20")}
    )
    state.projects["PLAT"] = ProjectMapping(id="1", key="PLAT")
    try:
        await _run(
            engine,
            state,
            lambda: op.update_custom_field_context(field_alias="sev", alias="plat", projects=["PLAT"], issue_types=[]),
        )
        engine.dialect.remove_field_context_projects.assert_awaited()
        engine.dialect.remove_field_context_issue_types.assert_awaited()
        engine.dialect.context_binding_ids = AsyncMock(return_value=((), (), True))
        state.issuetypes["bug"] = SimpleMapping(id="100")
        await _run(
            engine,
            state,
            lambda: op.update_custom_field_context(field_alias="sev", alias="plat", issue_types=["bug"]),
        )
        engine.dialect.add_field_context_issue_types.assert_awaited()
        engine.dialect.context_binding_ids = AsyncMock(return_value=((), ("100", "101"), False))
        await _run(
            engine,
            state,
            lambda: op.update_custom_field_context(field_alias="sev", alias="plat", issue_types=["bug"]),
        )
        engine.dialect.remove_field_context_issue_types.assert_awaited()
        engine.dialect.context_binding_ids = AsyncMock(return_value=((), (), True))
        await _run(
            engine,
            state,
            lambda: op.update_custom_field_context(field_alias="sev", alias="plat", issue_types=[]),
        )
        engine.dialect.context_binding_ids = AsyncMock(return_value=((), (), False))
        state.projects["OTHER"] = ProjectMapping(id="2", key="OTHER")
        await _run(
            engine,
            state,
            lambda: op.update_custom_field_context(field_alias="sev", alias="plat", projects=["OTHER"]),
        )
        engine.dialect.assign_field_context_projects.assert_awaited()
        with pytest.raises(ConfigurationError, match="issuetype"):
            await _run(
                engine,
                state,
                lambda: op.update_custom_field_context(field_alias="sev", alias="plat", issue_types=["ghost"]),
            )
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_check_uses_context_options_for_declared_project():
    sev = CustomField(
        alias="bug_severity_ctx",
        name="Bug Severity",
        type=SelectField,
        options=["S1"],
        contexts=[FieldContext(alias="plat", name="Platform", projects=("PLAT",))],
    )

    class Bug(IssueType):
        __alias__ = "bug_ctx"
        __title__ = "Bug"
        summary: str
        severity: Annotated[Literal["S1"], sev]

    class Plat(Project):
        __key__ = "PLAT"
        __issuetypes__: ClassVar[list] = [Bug]

    state = StateFile(env="dev", jira_url=BASE)
    state.custom_fields["bug_severity_ctx"] = CustomFieldMapping(
        id="customfield_10044",
        options={"S1": "1"},
        contexts={"plat": CustomFieldContextMapping(id="20", options={"S1": "2"})},
    )
    state.issuetypes["bug_ctx"] = SimpleMapping(id="10010")
    state.projects["PLAT"] = ProjectMapping(id="proj-1", key="PLAT")
    snap = Snapshot(server_info=ServerInfoSnapshot(deployment_type="Cloud", version="1000", base_url=BASE))
    snap.projects["PLAT"] = ProjectSnapshot(id="proj-1", key="PLAT", name="Plat", issuetype_scheme_id="its-1")
    snap.custom_fields["customfield_10044"] = CustomFieldSnapshot(
        id="customfield_10044",
        name="Bug Severity",
        type_id=SELECT,
        options={"S1": "1"},
        contexts=(CustomFieldContextSnapshot(id="20", name="Platform", project_ids=("proj-1",), options={"S1": "2"}),),
    )
    snap.issuetypes["10010"] = IssueTypeSnapshot(id="10010", name="Bug")
    snap.issuetype_schemes["its-1"] = IssueTypeSchemeSnapshot(id="its-1", name="s", issuetype_ids=("10010",))

    class _Stub:
        name = "jira_cloud"

        async def reflect(self, **_kwargs: Any) -> Any:
            return snap

        async def get_createmeta(self, project_key: str) -> dict[str, Any]:
            return {
                "projects": [
                    {
                        "key": project_key,
                        "issuetypes": [{"id": "10010", "fields": {"summary": {}, "customfield_10044": {}}}],
                    }
                ]
            }

    from stint.engine import Engine

    engine = Engine(base_url=BASE, dialect=cast("Any", _Stub()), client=cast("Any", None))
    report = await engine.check(Plat, state)
    assert not any("option(s)" in error for error in report.errors)
    snap.custom_fields["customfield_10044"] = CustomFieldSnapshot(
        id="customfield_10044",
        name="Bug Severity",
        type_id=SELECT,
        options={"S1": "1"},
        contexts=(CustomFieldContextSnapshot(id="20", name="Platform", project_ids=("proj-1",), options={}),),
    )
    missing = await engine.check(Plat, state)
    assert any("missing from field" in error and "context 'plat'" in error for error in missing.errors)


@pytest.mark.asyncio
async def test_create_context_covers_adopt_create_and_reconcile_branches():
    engine = _engine()
    engine.dialect.list_field_contexts = AsyncMock(return_value=[])
    engine.dialect.create_field_context = AsyncMock(return_value="30")
    engine.dialect.update_field_context = AsyncMock()
    engine.dialect.context_binding_ids = AsyncMock(return_value=((), ("100", "101"), False))
    engine.dialect.remove_field_context_issue_types = AsyncMock()
    engine.dialect.add_field_context_issue_types = AsyncMock()
    engine.dialect.assign_field_context_projects = AsyncMock()
    engine.dialect.remove_field_context_projects = AsyncMock()
    engine.dialect.field_context_option_maps = None
    state = StateFile(env="dev", jira_url=BASE)
    state.custom_fields["sev"] = CustomFieldMapping(id="customfield_1")
    state.issuetypes["bug"] = SimpleMapping(id="100")
    try:
        created = await _run(
            engine,
            state,
            lambda: op.create_custom_field_context(field_alias="sev", alias="glob", name="", issue_types=["bug"]),
        )
        assert created == "30"
        engine.dialect.update_field_context.assert_not_awaited()
        engine.dialect.remove_field_context_issue_types.assert_awaited()
        engine.dialect.add_field_context_issue_types.assert_not_awaited()

        engine.dialect.list_field_contexts = AsyncMock(return_value=[])
        engine.dialect.context_binding_ids = AsyncMock(return_value=((), (), True))
        created = await _run(
            engine,
            state,
            lambda: op.create_custom_field_context(field_alias="sev", alias="plain", name="Plain"),
        )
        assert created == "30"
        engine.dialect.update_field_context.assert_awaited()
    finally:
        await engine.close()
