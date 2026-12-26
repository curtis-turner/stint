"""Offline coverage for remaining query-plane branches.

New tests only: existing suites already cover the happy paths. No live
HTTP except respx-mocked session branches. Registry is isolated per test.
Do not add ``from __future__ import annotations``: IssueType Annotated
metadata needs eager evaluation (see tests/test_field_types.py).
"""

import sys
from datetime import UTC, date, datetime
from typing import Annotated, Literal

import httpx
import pytest
import respx
from pydantic import BaseModel, ValidationError

from stint import (
    AsyncSession,
    CustomField,
    IssueType,
    PATAuth,
    Project,
    SelectField,
    Session,
    StateFile,
    create_engine,
    not_,
    or_,
    select,
)
from stint.exceptions import ConfigurationError, PartialCommitError
from stint.fields import (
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
    TextAreaField,
    TextField,
    URLField,
    UserField,
    VersionField,
    _FieldType,
)
from stint.query.adf import (
    bold,
    bullet_list,
    code_block,
    paragraph,
    parse_text,
    wrap_plain_text,
)
from stint.query.columns import Columns
from stint.query.expr import (
    Column,
    Expression,
    _cascade_matches,
    _Cmp,
    _field_type_of,
    _MatchAll,
    _quote,
    and_,
    matches,
    needs_exact_text_match,
    rewrite_exact_text_for_search,
)
from stint.query.fields import (
    custom_field_ids_for_alias,
    missing_custom_field_message,
    project_key_from_issue_key,
    resolve_custom_field_id,
    team_managed_fields,
)
from stint.query.hydrate import _coerce_custom_field, _coerce_system_field, field_keys_for_model, hydrate
from stint.query.payload import (
    _emit_custom_field,
    _emit_system_field,
    build_fields_payload,
    build_insert_payload,
)
from stint.query.select import Select
from stint.query.session import _describe_transitions
from stint.registry import registry
from stint.schema.issuetype import TimeTracking
from stint.state.file import CustomFieldMapping, ProjectMapping, SimpleMapping, TmpProjectState

BASE = "https://jira.example.com"
CLOUD_ROOT = f"{BASE}/rest/api/3"


@pytest.fixture(autouse=True)
def _isolate_registry():
    registry.reset()
    sys.modules.pop("examples.company_managed.platform_schema", None)
    yield
    registry.reset()
    sys.modules.pop("examples.company_managed.platform_schema", None)


def _cloud_engine():
    return create_engine(f"jira_cloud+{BASE}", auth=PATAuth("tok"))


# ── ADF ──────────────────────────────────────────────────────────────
def test_wrap_plain_text_skips_empty_chunks_and_blank_hardbreak_pieces():
    wrapped = wrap_plain_text("hello\n\n\n\nworld")
    assert [p["content"][0]["text"] for p in wrapped["content"]] == ["hello", "world"]
    wrapped = wrap_plain_text("keep\n   \nstill")
    nodes = wrapped["content"][0]["content"]
    assert nodes[0]["text"] == "keep"
    assert {"type": "hardBreak"} in nodes
    assert nodes[-1]["text"] == "still"


def test_parse_text_rejects_non_documents_and_flattens_odd_inlines():
    assert parse_text("nope") == ""  # ty: ignore[invalid-argument-type]
    assert parse_text({"type": "paragraph"}) == ""
    assert parse_text({"type": "doc"}) == ""
    rich = {
        "type": "doc",
        "content": [
            {"type": "paragraph", "content": ["raw-leaf", {"type": "text", "text": "ok"}]},
            {"type": "paragraph", "content": []},
            {
                "type": "paragraph",
                "content": [
                    {"type": "emoji", "attrs": {"shortName": ":wave:"}},
                    {"type": "inlineCard", "attrs": {"url": "https://card.example"}},
                    {"type": "unknownInline"},
                ],
            },
            {"type": "panel", "content": [paragraph("in-panel")]},
            {"type": "expand", "content": [paragraph("in-expand")]},
            {
                "type": "bulletList",
                "content": [
                    {"type": "notAnItem"},
                    {"type": "listItem", "content": []},
                    {
                        "type": "listItem",
                        "content": [
                            paragraph("outer"),
                            {
                                "type": "bulletList",
                                "content": [{"type": "listItem", "content": [paragraph("inner")]}],
                            },
                        ],
                    },
                ],
            },
        ],
    }
    text = parse_text(rich)
    assert "raw-leafok" in text.replace("\n", "")
    assert ":wave:" in text
    assert "https://card.example" in text
    assert "in-panel" in text and "in-expand" in text
    assert "- outer" in text
    assert "inner" in text


def test_bullet_list_wraps_inline_runs_and_list_typed_nodes():
    inline = bullet_list(bold("x"))
    assert inline["content"][0]["content"][0]["type"] == "paragraph"
    nested_kind = bullet_list({"type": "ListCustom", "content": []})
    assert nested_kind["content"][0]["content"][0]["type"] == "ListCustom"
    block = bullet_list(code_block("x"))
    assert block["content"][0]["content"][0]["type"] == "codeBlock"


# ── Columns / select / expr ──────────────────────────────────────────
class _Plain(IssueType):
    __alias__ = "plain_cov"
    summary: str
    created: str | None = None


def test_columns_rejects_private_names_and_lists_fields():
    cols = Columns(_Plain)
    with pytest.raises(AttributeError):
        _ = cols._secret
    assert "summary" in dir(_Plain.c)
    assert _Plain.c.summary.attr_name == "summary"


def test_select_order_by_validates_column_and_direction():
    stmt = select(_Plain)
    with pytest.raises(TypeError, match="Column"):
        stmt.order_by("created")  # ty: ignore[invalid-argument-type]
    with pytest.raises(ValueError, match="ASC or DESC"):
        stmt.order_by(_Plain.c.created, "SIDEWAYS")
    jql = stmt.order_by(_Plain.c.created, "desc").compile(StateFile(env="dev", jira_url=BASE))
    assert jql.endswith("ORDER BY created DESC")


def test_quote_helpers_and_expression_combinators():
    assert _quote(True) == "true"
    assert _quote(False) == "false"
    assert _quote(3) == "3"
    assert _quote(1.5) == "1.5"
    state = StateFile(env="dev", jira_url=BASE)
    left = _Plain.c.summary.contains("a")
    right = _Plain.c.created == "x"
    assert (left & right).compile(state).startswith("(")
    assert (left | right).compile(state).startswith("(")
    assert (~left).compile(state).startswith("NOT")
    with pytest.raises(NotImplementedError):
        Expression().compile(state)
    with pytest.raises(ValueError, match="and_"):
        and_()
    assert and_(left) is left
    assert and_(left, right).compile(state).startswith("(")
    with pytest.raises(ValueError, match="or_"):
        or_()
    assert or_(left) is left
    assert or_(left, right).compile(state).startswith("(")


def test_column_hash_comparisons_and_unmapped_field_shapes():
    assert hash(_Plain.c.summary) == hash(_Plain.c.summary)
    state = StateFile(env="dev", jira_url=BASE)
    assert _Plain.c.created.__le__("a").compile(state) == 'created <= "a"'
    assert _Plain.c.created.__gt__("a").compile(state) == 'created > "a"'
    assert _Plain.c.created.__ge__("a").compile(state) == 'created >= "a"'
    assert _Plain.c.summary.not_in(["x", "y"]).compile(state) == "created is not EMPTY"
    assert _Plain.c.created.not_in(["a", "b"]).compile(state) == 'created not in ("a", "b")'
    orphan = Column(model=_Plain, attr_name="not_a_field", cf_alias=None)
    assert _field_type_of(orphan) is None
    named = Column(model=_Plain, attr_name="summary", cf_alias="plain_alias")
    state.custom_fields["plain_alias"] = CustomFieldMapping(id="Severity")
    assert named.resolve_jql_field(state) == "Severity"


note_cf = CustomField(alias="note_alias", name="Note", type=TextField)


class TmpTicket(IssueType):
    __alias__ = "tmp_ticket_cov"
    summary: str
    note: Annotated[str | None, note_cf] = None


class TmpBoard(Project):
    __key__ = "QTM"
    __style__ = "team-managed"
    __issuetypes__ = [TmpTicket]


def test_unmapped_tmp_column_uses_team_managed_message():
    state = StateFile(env="dev", jira_url=BASE)
    state.projects["QTM"] = ProjectMapping(id="p-tm", key="QTM", style="team-managed")
    with pytest.raises(KeyError, match="team-managed project"):
        TmpTicket.c.note.resolve_jql_field(state)


# ── fields.py ────────────────────────────────────────────────────────
def test_project_key_and_team_managed_lookup_by_casefold():
    assert project_key_from_issue_key(None) is None
    assert project_key_from_issue_key("NOHYPHEN") is None
    state = StateFile(env="dev", jira_url=BASE)
    state.tmp_projects["Vm"] = TmpProjectState(fields={"note_alias": "customfield_9"})
    assert team_managed_fields(state, "VM") == {"note_alias": "customfield_9"}
    state.projects["Pl"] = ProjectMapping(id="p", key="PL", style="team-managed")
    assert team_managed_fields(state, "PL") == {}
    assert team_managed_fields(state, "OTHER") is None


def test_resolve_custom_field_id_unscoped_tmp_and_conflicts():
    state = StateFile(env="dev", jira_url=BASE)
    state.tmp_projects["AA"] = TmpProjectState(fields={"shared": "customfield_1"})
    assert resolve_custom_field_id(state, "shared") == "customfield_1"
    state.tmp_projects["BB"] = TmpProjectState(fields={"shared": "customfield_2"})
    with pytest.raises(ConfigurationError, match="different field ids"):
        resolve_custom_field_id(state, "shared")
    empty = StateFile(env="dev", jira_url=BASE)
    assert resolve_custom_field_id(empty, "missing") is None
    assert custom_field_ids_for_alias(empty, "missing") == []


def test_custom_field_ids_collects_company_and_tmp_without_duplicates():
    state = StateFile(env="dev", jira_url=BASE)
    state.custom_fields["shared"] = CustomFieldMapping(id="customfield_1")
    state.tmp_projects["AA"] = TmpProjectState(fields={"shared": "customfield_1"})
    state.tmp_projects["BB"] = TmpProjectState(fields={"shared": "customfield_2"})
    ids = custom_field_ids_for_alias(state, "shared")
    assert ids == ["customfield_1", "customfield_2"]

    class Multi(IssueType):
        __alias__ = "multi_cov"
        summary: str

    Multi.__projects__ = ("AA", "ZZ")
    ids = custom_field_ids_for_alias(state, "shared", model=Multi)
    assert "customfield_1" in ids
    assert custom_field_ids_for_alias(state, "shared", project_key="AA") == ["customfield_1"]
    assert "not recorded for team-managed" in missing_custom_field_message(state, "gone", project_key="AA")
    assert resolve_custom_field_id(state, "shared", project_key="AA") == "customfield_1"


# ── hydrate / payload ────────────────────────────────────────────────
class BareSummary(BaseModel):
    summary: str | None = None


class NeedSummary(IssueType):
    __alias__ = "need_sum_cov"
    summary: str
    status_category: str | None = None
    time_tracking: TimeTracking | None = None
    components: list[str] | None = None
    environment: str | None = None
    parent: str | None = None
    reporter: str | None = None
    priority: str | None = None
    odd: dict | None = None


def test_hydrate_skips_missing_key_required_and_partial_status():
    state = StateFile(env="dev", jira_url=BASE)
    bare = hydrate(BareSummary, {"fields": {"summary": "x"}}, state)  # ty: ignore[invalid-argument-type]
    assert bare.summary == "x"
    with pytest.raises(ValidationError):
        hydrate(NeedSummary, {"key": "PLAT-1", "fields": {}}, state)
    hydrated = hydrate(
        NeedSummary,
        {
            "key": "PLAT-1",
            "fields": {
                "summary": "s",
                "status": {"name": "Open"},
                "timetracking": {},
                "components": [{"name": "api"}, "plain"],
                "environment": {"type": "doc", "version": 1, "content": []},
                "parent": {"id": "1"},
                "reporter": {"accountId": "acc"},
                "priority": {"value": "High"},
                "odd": {"other": 1},
            },
        },
        state,
    )
    assert hydrated.time_tracking is None
    assert hydrated.components == ["api", "plain"]
    assert hydrated.reporter == "acc"
    assert hydrated.priority == "High"
    assert hydrated.odd == {"other": 1}
    assert _coerce_system_field("time_tracking", "raw") == "raw"
    assert _coerce_system_field("reporter", {"displayName": "Pat"}) == {"displayName": "Pat"}
    empty_tt = _coerce_system_field("time_tracking", {})
    assert empty_tt is None
    assert _coerce_system_field("summary", None) is None


sev_cf = CustomField(alias="sev_cov", name="Sev", type=SelectField, options=["S1"])
radio_cf = CustomField(alias="radio_cov", name="Radio", type=RadioButtonsField, options=["A"])
cascade_cf = CustomField(
    alias="casc_cov",
    name="Casc",
    type=CascadingSelectField,
    options=["USA"],
    child_options={"USA": ["NY"]},
)
multi_cf = CustomField(alias="multi_cov", name="Multi", type=MultiSelectField, options=["x"])
check_cf = CustomField(alias="check_cov", name="Check", type=CheckboxesField, options=["x"])
user_cf = CustomField(alias="user_cov", name="User", type=UserField)
musers_cf = CustomField(alias="musers_cov", name="MUsers", type=MultiUserField)
ver_cf = CustomField(alias="ver_cov", name="Ver", type=VersionField)
mver_cf = CustomField(alias="mver_cov", name="MVer", type=MultiVersionField)
grp_cf = CustomField(alias="grp_cov", name="Grp", type=GroupField)
mgrp_cf = CustomField(alias="mgrp_cov", name="MGrp", type=MultiGroupField)
proj_cf = CustomField(alias="proj_cov", name="Proj", type=ProjectPickerField)
area_cf = CustomField(alias="area_cov", name="Area", type=TextAreaField)
labels_cf = CustomField(alias="labels_cov", name="Labels", type=LabelsField)
date_cf = CustomField(alias="date_cov", name="Date", type=DateField)
dt_cf = CustomField(alias="dt_cov", name="DT", type=DateTimeField)
num_cf = CustomField(alias="num_cov", name="Num", type=NumberField)
url_cf = CustomField(alias="url_cov", name="Url", type=URLField)
ro_cf = CustomField(alias="ro_cov", name="RO", type=ReadOnlyField)


class TypedIssue(IssueType):
    __alias__ = "typed_cov"
    summary: str | None = None
    severity: Annotated[Literal["S1"] | None, sev_cf] = None
    radio: Annotated[Literal["A"] | None, radio_cf] = None
    casc: Annotated[tuple[Literal["USA"], Literal["NY"] | None] | None, cascade_cf] = None
    multi: Annotated[list[Literal["x"]] | None, multi_cf] = None
    checks: Annotated[list[Literal["x"]] | None, check_cf] = None
    owner: Annotated[str | None, user_cf] = None
    watchers: Annotated[list[str] | None, musers_cf] = None
    version: Annotated[str | None, ver_cf] = None
    versions: Annotated[list[str] | None, mver_cf] = None
    group: Annotated[str | None, grp_cf] = None
    groups: Annotated[list[str] | None, mgrp_cf] = None
    picked: Annotated[str | None, proj_cf] = None
    area: Annotated[str | None, area_cf] = None


def _typed_state() -> StateFile:
    state = StateFile(env="dev", jira_url=BASE)
    for alias, num in (
        ("sev_cov", "1"),
        ("radio_cov", "2"),
        ("casc_cov", "3"),
        ("multi_cov", "4"),
        ("check_cov", "5"),
        ("user_cov", "6"),
        ("musers_cov", "7"),
        ("ver_cov", "8"),
        ("mver_cov", "9"),
        ("grp_cov", "10"),
        ("mgrp_cov", "11"),
        ("proj_cov", "12"),
        ("area_cov", "13"),
        ("note_alias", "14"),
    ):
        state.custom_fields[alias] = CustomFieldMapping(id=f"customfield_{num}")
    return state


def test_hydrate_custom_field_scalar_fallbacks_and_missing_ids():
    state = _typed_state()
    issue = {
        "key": "PLAT-1",
        "fields": {
            "customfield_1": {"value": "S1"},
            "customfield_2": {"value": "A"},
            "customfield_3": {"value": "USA", "child": {"value": "NY"}},
            "customfield_4": [{"value": "x"}],
            "customfield_5": [{"value": "x"}],
            "customfield_6": {"accountId": "acc"},
            "customfield_7": [{"accountId": "acc"}],
            "customfield_8": {"name": "1.0"},
            "customfield_9": [{"name": "1.0"}],
            "customfield_10": {"name": "admins"},
            "customfield_11": [{"name": "admins"}],
            "customfield_12": {"key": "PLAT"},
            "customfield_13": "plain",
        },
    }
    hydrated = hydrate(TypedIssue, issue, state)
    assert hydrated.severity == "S1"
    assert hydrated.radio == "A"
    assert hydrated.casc == ("USA", "NY")
    assert hydrated.multi == ["x"]
    assert hydrated.owner == "acc"
    assert hydrated.watchers == ["acc"]
    assert hydrated.version == "1.0"
    assert hydrated.versions == ["1.0"]
    assert hydrated.group == "admins"
    assert hydrated.picked == "PLAT"
    assert _coerce_custom_field(SelectField, None) is None
    assert _coerce_custom_field(SelectField, "S1") == "S1"
    assert _coerce_custom_field(RadioButtonsField, "A") == "A"
    assert _coerce_custom_field(CascadingSelectField, "USA") == "USA"
    assert _coerce_custom_field(MultiSelectField, "x") == "x"
    assert _coerce_custom_field(CheckboxesField, "x") == "x"
    assert _coerce_custom_field(UserField, "acc") == "acc"
    assert _coerce_custom_field(MultiUserField, "acc") == "acc"
    assert _coerce_custom_field(MultiUserField, ["acc", {"name": "n"}]) == ["acc", "n"]
    assert _coerce_custom_field(VersionField, "1.0") == "1.0"
    assert _coerce_custom_field(GroupField, "admins") == "admins"
    assert _coerce_custom_field(ProjectPickerField, "PLAT") == "PLAT"
    assert _coerce_custom_field(ProjectPickerField, {"value": "X"}) == "X"
    assert _coerce_custom_field(MultiVersionField, "1.0") == "1.0"
    assert _coerce_custom_field(MultiGroupField, ["g", {"name": "h"}]) == ["g", "h"]
    empty = StateFile(env="dev", jira_url=BASE)
    skipped = hydrate(TypedIssue, {"key": "PLAT-1", "fields": {"customfield_1": {"value": "S1"}}}, empty)
    assert skipped.severity is None
    keys = field_keys_for_model(TypedIssue, empty)
    assert "customfield_1" not in keys
    keys = field_keys_for_model(NeedSummary, state)
    assert "status" in keys


def test_payload_emits_remaining_custom_and_system_shapes():
    assert _emit_custom_field(SelectField, None) is None
    assert _emit_custom_field(CascadingSelectField, "USA") == {"value": "USA"}
    assert _emit_custom_field(MultiSelectField, "x") == [{"value": "x"}]
    assert _emit_custom_field(LabelsField, "a") == ["a"]
    assert _emit_custom_field(MultiVersionField, "1.0") == [{"name": "1.0"}]
    assert _emit_custom_field(MultiGroupField, "g") == [{"name": "g"}]
    assert _emit_custom_field(DateField, datetime(2026, 1, 2, 3, 4, tzinfo=UTC)) == "2026-01-02"
    assert _emit_custom_field(DateField, date(2026, 1, 2)) == "2026-01-02"
    assert _emit_custom_field(DateField, "2026-01-02") == "2026-01-02"
    assert _emit_custom_field(DateTimeField, datetime(2026, 1, 2, 3, 4, tzinfo=UTC)).startswith("2026-01-02")
    assert _emit_custom_field(DateTimeField, "soon") == "soon"
    assert _emit_custom_field(NumberField, 4) == 4

    class Weird(_FieldType):
        pass

    assert _emit_custom_field(Weird, {"k": 1}) == {"k": 1}
    assert _emit_system_field("time_tracking", {"originalEstimate": "1h"}) == (
        "timetracking",
        {"originalEstimate": "1h"},
    )
    assert _emit_system_field("priority", "High") == ("priority", {"name": "High"})
    assert _emit_system_field("created", datetime(2026, 1, 2, tzinfo=UTC))[1].startswith("2026")
    assert _emit_system_field("duedate", date(2026, 1, 2)) == ("duedate", "2026-01-02")
    assert _emit_system_field("components", "api") == ("components", [{"name": "api"}])


def test_payload_missing_field_uses_explicit_project_and_insert_errors():
    state = StateFile(env="dev", jira_url=BASE)
    issue = TypedIssue(summary="s", severity="S1")
    with pytest.raises(ConfigurationError, match="sev_cov"):
        build_fields_payload(issue, state, project_key="PLAT")
    TypedIssue.__projects__ = ("AA", "BB")
    with pytest.raises(ConfigurationError, match="sev_cov"):
        build_fields_payload(issue, state)
    with pytest.raises(ConfigurationError, match="not in state"):
        build_insert_payload(TypedIssue(summary="s"), _typed_state(), project_key="NOPE")

    class NoAlias(IssueType):
        __alias__ = "noalias_cov"
        summary: str | None = None

    NoAlias.__alias__ = ""  # type: ignore[misc]
    state2 = _typed_state()
    state2.projects["PLAT"] = ProjectMapping(id="p", key="PLAT")
    with pytest.raises(ConfigurationError, match="no __alias__"):
        build_insert_payload(NoAlias(summary="s"), state2, project_key="PLAT")

    state3 = _typed_state()
    state3.projects["VM"] = ProjectMapping(id="p", key="VM", style="team-managed")
    state3.tmp_projects["VM"] = TmpProjectState(worktypes={"other": "1"})
    state3.issuetypes["typed_cov"] = SimpleMapping(id="10010")
    body = build_insert_payload(TypedIssue(summary="s"), state3, project_key="VM")
    assert body["fields"]["issuetype"] == {"id": "10010"}

    state4 = _typed_state()
    state4.projects["PLAT"] = ProjectMapping(id="p", key="PLAT")
    with pytest.raises(ConfigurationError, match="issuetype"):
        build_insert_payload(TypedIssue(summary="s"), state4, project_key="PLAT")


# ── sync Session facade ──────────────────────────────────────────────
def test_sync_session_properties_get_raw_and_delete():
    engine = _cloud_engine()
    state = StateFile(env="dev", jira_url=BASE)
    with Session(engine, state) as session:
        assert session.engine is engine
        assert session.state is state


@respx.mock
def test_sync_session_get_raw_and_delete_round_trip():
    state = StateFile(env="dev", jira_url=BASE)
    respx.get(f"{CLOUD_ROOT}/issue/PLAT-1").mock(
        return_value=httpx.Response(200, json={"key": "PLAT-1", "fields": {"summary": "s"}})
    )
    respx.delete(f"{CLOUD_ROOT}/issue/PLAT-1").mock(return_value=httpx.Response(204))
    engine = _cloud_engine()
    with Session(engine, state) as session:
        raw = session.get_raw("PLAT-1")
        assert raw["key"] == "PLAT-1"
        ticket = WatchTicket(summary="s", key="PLAT-1")
        session.delete(ticket)


# ── session defensive branches ───────────────────────────────────────
watchers_cf = CustomField(alias="watchers_cov", name="Watchers", type=MultiUserField)


class WatchTicket(IssueType):
    __alias__ = "watch_cov"
    summary: str
    watchers: Annotated[list[str] | None, watchers_cf] = None
    status: str | None = None
    status_category: str | None = None


class WatchProject(Project):
    __key__ = "QPL"
    __issuetypes__ = [WatchTicket]


def _watch_state() -> StateFile:
    state = StateFile(env="dev", jira_url=BASE)
    state.custom_fields["watchers_cov"] = CustomFieldMapping(id="customfield_77")
    state.issuetypes["watch_cov"] = SimpleMapping(id="10010")
    state.projects["PLAT"] = ProjectMapping(id="p", key="PLAT")
    return state


@respx.mock
@pytest.mark.asyncio
async def test_commit_insert_without_key_still_succeeds():
    respx.post(f"{CLOUD_ROOT}/issue").mock(return_value=httpx.Response(201, json={"id": "1"}))
    async with AsyncSession(_cloud_engine(), _watch_state()) as session:
        ticket = WatchTicket(summary="s")
        session.add(ticket, project="PLAT")
        results = await session.commit()
    assert results[0].success
    assert ticket.key is None


@respx.mock
@pytest.mark.asyncio
async def test_commit_update_and_delete_failures_are_partial():
    respx.get(f"{CLOUD_ROOT}/issue/PLAT-1").mock(
        return_value=httpx.Response(
            200,
            json={"key": "PLAT-1", "fields": {"summary": "s", "status": {"name": "Open"}}},
        )
    )
    respx.put(f"{CLOUD_ROOT}/issue/PLAT-1").mock(return_value=httpx.Response(400, json={"errorMessages": ["no"]}))
    respx.delete(f"{CLOUD_ROOT}/issue/PLAT-1").mock(return_value=httpx.Response(400, json={"errorMessages": ["no"]}))
    async with AsyncSession(_cloud_engine(), _watch_state()) as session:
        ticket = await session.get(WatchTicket, "PLAT-1")
        assert ticket is not None
        ticket.summary = "changed"
        with pytest.raises(PartialCommitError):
            await session.commit()
        session.delete(ticket)
        with pytest.raises(PartialCommitError):
            await session.commit()


@respx.mock
@pytest.mark.asyncio
async def test_delete_skips_instance_whose_key_was_cleared():
    async with AsyncSession(_cloud_engine(), _watch_state()) as session:
        ticket = WatchTicket(summary="s", key="PLAT-1")
        session.delete(ticket)
        ticket.key = None
        results = await session.commit()
    assert results == []


@respx.mock
@pytest.mark.asyncio
async def test_transition_refresh_skips_unmanaged_and_missing_status_attrs():
    respx.get(f"{CLOUD_ROOT}/issue/PLAT-9/transitions").mock(
        return_value=httpx.Response(
            200,
            json={
                "transitions": [{"id": "11", "name": "Done", "to": {"name": "Done", "statusCategory": {"key": "done"}}}]
            },
        )
    )
    respx.post(f"{CLOUD_ROOT}/issue/PLAT-9/transitions").mock(return_value=httpx.Response(204))
    async with AsyncSession(_cloud_engine(), _watch_state()) as session:
        unmanaged = WatchTicket(summary="s", key="PLAT-9", status="Open")
        await session.transition(unmanaged, to_status="Done")
        session._refresh_after_transition(unmanaged, "PLAT-9", "Done", "done")

        class BareTicket(IssueType):
            __alias__ = "bare_tr_cov"
            summary: str

        session._originals[(BareTicket, "PLAT-9")] = {"summary": "s"}
        session._refresh_after_transition(BareTicket(summary="s"), "PLAT-9", None, None)


@respx.mock
@pytest.mark.asyncio
async def test_changelog_skips_non_dict_items_and_maps_tmp_ids():
    respx.get(f"{CLOUD_ROOT}/issue/VM-1/changelog").mock(
        return_value=httpx.Response(
            200,
            json={
                "values": [
                    {
                        "created": "t",
                        "author": {"accountId": "a"},
                        "items": ["skip", {"field": "Severity", "fieldId": "customfield_20001", "toString": "S1"}],
                    }
                ],
                "isLast": True,
            },
        )
    )
    state = StateFile(env="dev", jira_url=BASE)
    state.tmp_projects["VM"] = TmpProjectState(fields={"vuln_severity": "customfield_20001"})
    async with AsyncSession(_cloud_engine(), state) as session:
        items = [item async for item in session.changelog("VM-1")]
    assert items[0].field == "vuln_severity"
    assert items[0].author == "a"


@respx.mock
@pytest.mark.asyncio
async def test_attach_accepts_list_payload_and_links_skip_incomplete():
    respx.post(f"{CLOUD_ROOT}/issue/PLAT-1/attachments").mock(
        return_value=httpx.Response(200, json=[{"id": "9", "filename": "a.txt", "size": 1}])
    )
    respx.get(f"{CLOUD_ROOT}/issue/PLAT-1").mock(
        return_value=httpx.Response(
            200,
            json={"fields": {"issuelinks": [{"id": "1", "type": {"name": "Relates"}}]}},
        )
    )
    async with AsyncSession(_cloud_engine(), _watch_state()) as session:
        attached = await session.attach("PLAT-1", b"hi", filename="a.txt")
        assert attached.id == "9"
        links = await session.links("PLAT-1")
    assert links == []


@respx.mock
@pytest.mark.asyncio
async def test_multiuser_resolve_error_and_already_resolved_list():
    respx.get(f"{CLOUD_ROOT}/user/search").mock(return_value=httpx.Response(200, json=[]))
    respx.get(f"{CLOUD_ROOT}/myself").mock(
        return_value=httpx.Response(200, json={"accountId": "acc", "displayName": "Me"})
    )
    async with AsyncSession(_cloud_engine(), _watch_state()) as session:
        ticket = WatchTicket(summary="s", watchers=["nobody@example.com"])
        session.add(ticket, project="PLAT")
        with pytest.raises(PartialCommitError):
            await session.commit()
        unresolved = WatchTicket(summary="s", watchers=["nobody@example.com"])
        with pytest.raises(ConfigurationError, match="watchers"):
            await session._resolve_user_typed_values(unresolved, only={"watchers"})

    respx.get(f"{CLOUD_ROOT}/issue/PLAT-1").mock(
        return_value=httpx.Response(
            200,
            json={"key": "PLAT-1", "fields": {"summary": "s", "customfield_77": [{"accountId": "acc"}]}},
        )
    )
    put = respx.put(f"{CLOUD_ROOT}/issue/PLAT-1").mock(return_value=httpx.Response(204))
    async with AsyncSession(_cloud_engine(), _watch_state()) as session:
        ticket = await session.get(WatchTicket, "PLAT-1")
        assert ticket is not None
        ticket.watchers = ["acc", "acc2"]
        await session.commit()
    assert put.called


@respx.mock
@pytest.mark.asyncio
async def test_hydrate_identity_handles_missing_key_and_cache_hits():
    async with AsyncSession(_cloud_engine(), _watch_state()) as session:
        first = session._hydrate_with_identity(WatchTicket, {"fields": {"summary": "s"}})
        assert first.key is None
        cached = session._hydrate_with_identity(WatchTicket, {"key": "PLAT-2", "fields": {"summary": "a"}})
        again = session._hydrate_with_identity(WatchTicket, {"key": "PLAT-2", "fields": {"summary": "b"}})
        assert again is cached
        session._identity[(WatchTicket, "PLAT-3")] = cached
        assert session._dirty_fields(cached, (WatchTicket, "PLAT-3")) == set()


def test_describe_transitions_and_infer_project_errors():
    assert _describe_transitions([]) == "(none)"
    from stint.query.session import _infer_project

    class Lonely(IssueType):
        __alias__ = "lonely_cov"
        summary: str

    with pytest.raises(ConfigurationError, match="cannot infer"):
        _infer_project(Lonely(summary="s"))
    Lonely.__projects__ = ("A", "B")
    with pytest.raises(ConfigurationError, match="multiple projects"):
        _infer_project(Lonely(summary="s"))


def test_select_compile_ands_multiple_filters():
    stmt = Select(model=_Plain).where(_Plain.c.summary.contains("a"), _Plain.c.created == "x")
    jql = stmt.compile(StateFile(env="dev", jira_url=BASE))
    assert "AND" in jql
    assert not_(or_(_Plain.c.summary.contains("a"))).compile(StateFile(env="dev", jira_url=BASE)).startswith("NOT")


def test_exact_text_helpers_cover_match_all_and_unknown_nodes():
    match_all = _MatchAll()
    assert rewrite_exact_text_for_search(match_all) is match_all
    assert match_all.compile(StateFile(env="dev", jira_url=BASE)) == "created is not EMPTY"
    assert needs_exact_text_match(match_all) is False
    assert needs_exact_text_match(_Plain.c.summary.contains("a")) is False
    assert matches(match_all, _Plain(summary="x")) is True
    assert matches(Expression(), _Plain(summary="x")) is True
    rewritten_in = rewrite_exact_text_for_search(_Plain.c.summary.in_(["a"]))
    assert rewritten_in is not None
    rewritten_created_ne = rewrite_exact_text_for_search(_Plain.c.created.not_in(["a"]))
    assert rewritten_created_ne.compile(StateFile(env="dev", jira_url=BASE)) == 'created not in ("a")'
    unknown = Expression()
    assert rewrite_exact_text_for_search(unknown) is unknown
    assert _cascade_matches(None, "is", None) is True
    assert _cascade_matches((None, None), "is not", None) is False
    assert matches(_Cmp(_Plain.c.summary, "!~", "boom"), _Plain(summary="other")) is True
    assert matches(_Cmp(_Plain.c.created, "??", "x"), _Plain(summary="x", created="t")) is True
