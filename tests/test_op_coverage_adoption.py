"""Offline op coverage: named-object adoption and create-without-description paths."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any
from unittest.mock import AsyncMock

import pytest

from stint import PATAuth, StateFile, create_engine, op
from stint.fields import SelectField, TextField
from stint.migrations.context import MigrationContext, reset_context, set_context
from stint.state.file import FieldConfigurationMapping, PendingCreate, ScreenMapping, SimpleMapping


def _mark(state: StateFile, kind: str, alias: str, name: str) -> None:
    state.pending_creates[f"{kind}:{alias}"] = PendingCreate(kind=kind, alias=alias, name=name)


BASE = "https://jira.example.com"


def _engine():
    return create_engine(f"jira_cloud+{BASE}", auth=PATAuth("tok"))


async def _run(engine, state, body: Callable[[], Awaitable[Any]]) -> Any:
    ctx = MigrationContext(engine=engine, state=state, direction="upgrade")
    token = set_context(ctx)
    try:
        return await body()
    finally:
        reset_context(token)


@pytest.mark.asyncio
async def test_create_custom_field_adopts_live_name_and_fills_options():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    _mark(state, "custom_field", "sev", "Severity")
    engine.dialect.find_named_id = AsyncMock(return_value="cf-live")
    engine.dialect.field_option_maps = AsyncMock(return_value=({"S1": "10"}, {"S1": {"c": "11"}}))
    engine.dialect.update_custom_field = AsyncMock()

    async def _add_options(field_id: str, values: list[str], *, parent_id: str | None = None) -> dict[str, str]:
        return dict.fromkeys(values, "12")

    engine.dialect.add_custom_field_options = AsyncMock(side_effect=_add_options)
    try:
        adopted = await _run(
            engine,
            state,
            lambda: op.create_custom_field(
                alias="sev",
                name="Severity",
                type=SelectField,
                description="how bad",
                options=["S1", "S2"],
                child_options={"S1": ["c", "d"]},
            ),
        )
    finally:
        await engine.close()
    assert adopted == "cf-live"
    mapping = state.custom_fields["sev"]
    assert mapping.options["S1"] == "10"
    assert mapping.options["S2"] == "12"
    assert mapping.child_options["S1"]["c"] == "11"
    assert mapping.child_options["S1"]["d"] == "12"
    engine.dialect.update_custom_field.assert_awaited()


@pytest.mark.asyncio
async def test_create_custom_field_adopt_without_option_reader_or_description():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    _mark(state, "custom_field", "note", "Note")
    engine.dialect.find_named_id = AsyncMock(return_value="cf-live")
    engine.dialect.field_option_maps = None  # type: ignore[assignment]
    try:
        adopted = await _run(
            engine,
            state,
            lambda: op.create_custom_field(alias="note", name="Note", type=TextField),
        )
    finally:
        await engine.close()
    assert adopted == "cf-live"
    assert state.custom_fields["note"].options == {}


@pytest.mark.asyncio
async def test_create_custom_field_fresh_without_description():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    engine.dialect.find_named_id = AsyncMock(return_value=None)
    engine.dialect.create_custom_field = AsyncMock(return_value="cf-new")
    engine.dialect.update_custom_field = AsyncMock()
    try:
        field_id = await _run(
            engine,
            state,
            lambda: op.create_custom_field(alias="note", name="Note", type=TextField),
        )
    finally:
        await engine.close()
    assert field_id == "cf-new"
    engine.dialect.update_custom_field.assert_not_called()


@pytest.mark.asyncio
async def test_adopt_named_returns_none_when_dialect_has_no_finder():
    from stint.migrations.op import _adopt_named

    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    ctx = MigrationContext(engine=engine, state=state, direction="upgrade")
    engine.dialect.find_named_id = None  # type: ignore[assignment]
    assert await _adopt_named(ctx, "screen", "X") is None
    engine.dialect.find_named_id = AsyncMock(return_value="")
    assert await _adopt_named(ctx, "screen", "X") is None
    await engine.close()


@pytest.mark.asyncio
async def test_create_screen_adopt_without_tab_reader():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    _mark(state, "screen", "s", "Screen")
    engine.dialect.find_named_id = AsyncMock(return_value="scr-live")
    engine.dialect.screen_tab_ids = None  # type: ignore[assignment]
    try:
        adopted = await _run(engine, state, lambda: op.create_screen(alias="s", name="Screen"))
        again = await _run(engine, state, lambda: op.create_screen(alias="s", name="Screen"))
    finally:
        await engine.close()
    assert adopted == "scr-live"
    assert again == "scr-live"
    assert state.screens["s"].tab_ids == {}


@pytest.mark.asyncio
async def test_adopt_screen_schemes_and_field_configs():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.screens["s"] = ScreenMapping(id="scr-1")
    state.field_configurations["fc"] = FieldConfigurationMapping(id="fc-1")
    _mark(state, "screen_scheme", "ss", "SS")
    _mark(state, "issuetype_screen_scheme", "itss", "ITSS")
    _mark(state, "field_configuration", "fc2", "FC")
    _mark(state, "field_configuration_scheme", "fcs", "FCS")
    _mark(state, "issuetype_scheme", "its", "ITS")
    engine.dialect.find_named_id = AsyncMock(side_effect=["ss-live", "itss-live", "fc-live", "fcs-live", "its-live"])
    engine.dialect.set_field_configuration_scheme_mappings = AsyncMock()
    state.issuetypes["bug"] = SimpleMapping(id="1")
    try:
        assert (
            await _run(
                engine,
                state,
                lambda: op.create_screen_scheme(alias="ss", name="SS", screens={"default": "s"}),
            )
            == "ss-live"
        )
        assert (
            await _run(
                engine,
                state,
                lambda: op.create_issuetype_screen_scheme(alias="itss", name="ITSS", mappings={"default": "ss"}),
            )
            == "itss-live"
        )
        assert await _run(engine, state, lambda: op.create_field_configuration(alias="fc2", name="FC")) == "fc-live"
        assert (
            await _run(
                engine,
                state,
                lambda: op.create_field_configuration_scheme(alias="fcs", name="FCS", mappings={"default": "fc"}),
            )
            == "fcs-live"
        )
        assert (
            await _run(
                engine,
                state,
                lambda: op.create_issuetype_scheme(
                    alias="its", name="ITS", issuetypes=["bug"], default_issuetype="bug"
                ),
            )
            == "its-live"
        )
    finally:
        await engine.close()
    engine.dialect.set_field_configuration_scheme_mappings.assert_awaited()


@pytest.mark.asyncio
async def test_adopt_security_and_permission_schemes():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    _mark(state, "security_scheme", "sec", "Sec")
    _mark(state, "permission_scheme", "perm", "Perm")
    engine.dialect.find_named_id = AsyncMock(side_effect=["sec-live", "perm-live"])
    engine.dialect.get_issue_security_levels = AsyncMock(
        return_value=[
            type("L", (), {"id": "1", "name": "Public", "is_default": True})(),
            type("L", (), {"id": "2", "name": "Internal", "is_default": False})(),
        ]
    )
    engine.dialect.add_issue_security_levels = AsyncMock()
    engine.dialect.get_permission_scheme = AsyncMock(return_value=type("S", (), {"grants": []})())
    try:
        sec = await _run(
            engine,
            state,
            lambda: op.create_issue_security_scheme(
                alias="sec",
                name="Sec",
                levels=[
                    dict(alias="pub", name="Public", description="", is_default=True),
                    dict(alias="missing", name="Hidden", description="", is_default=False),
                ],
            ),
        )
        perm = await _run(
            engine,
            state,
            lambda: op.create_permission_scheme(alias="perm", name="Perm", copy_from="Default", grants=[]),
        )
        # resume fill of missing grants
        engine.dialect.resolve_permission_holder = AsyncMock(return_value="admins")
        engine.dialect.add_permission_grant = AsyncMock(return_value="g1")
        again = await _run(
            engine,
            state,
            lambda: op.create_permission_scheme(
                alias="perm",
                name="Perm",
                grants=[dict(permission="BROWSE_PROJECTS", holder_type="group", holder_parameter="admins")],
            ),
        )
        # second fill is a no-op because the grant is now recorded
        await _run(
            engine,
            state,
            lambda: op.create_permission_scheme(
                alias="perm",
                name="Perm",
                grants=[dict(permission="BROWSE_PROJECTS", holder_type="group", holder_parameter="admins")],
            ),
        )
    finally:
        await engine.close()
    assert sec == "sec-live"
    assert "pub" in state.security_schemes["sec"].level_ids
    assert perm == "perm-live"
    assert again == "perm-live"
    assert state.permission_schemes["perm"].copy_from == "Default"
    assert state.permission_schemes["perm"].grants


@pytest.mark.asyncio
async def test_create_security_scheme_without_levels_skips_capture():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    engine.dialect.find_named_id = AsyncMock(return_value=None)
    engine.dialect.create_issue_security_scheme = AsyncMock(return_value="sc-new")
    engine.dialect.get_issue_security_levels = AsyncMock(return_value=[])
    try:
        scheme_id = await _run(engine, state, lambda: op.create_issue_security_scheme(alias="sec", name="Sec"))
    finally:
        await engine.close()
    assert scheme_id == "sc-new"
    engine.dialect.get_issue_security_levels.assert_not_called()


@pytest.mark.asyncio
async def test_create_issue_security_scheme_resume_skips_known_levels():
    engine = _engine()
    from stint.state.file import SecuritySchemeMapping

    state = StateFile(env="dev", jira_url=BASE)
    state.security_schemes["sec"] = SecuritySchemeMapping(id="sc-1", level_ids={"pub": "1"})
    engine.dialect.add_issue_security_levels = AsyncMock()
    reads = {"n": 0}

    async def _levels(_scheme_id: str) -> list[Any]:
        reads["n"] += 1
        public = type("L", (), {"id": "1", "name": "Public", "is_default": False})()
        if reads["n"] == 1:
            return [public]
        return [public, type("L", (), {"id": "2", "name": "Internal", "is_default": False})()]

    engine.dialect.get_issue_security_levels = AsyncMock(side_effect=_levels)
    try:
        sid = await _run(
            engine,
            state,
            lambda: op.create_issue_security_scheme(
                alias="sec",
                name="Sec",
                levels=[
                    dict(alias="pub", name="Public"),
                    dict(alias="int", name="Internal"),
                ],
            ),
        )
    finally:
        await engine.close()
    assert sid == "sc-1"
    assert state.security_schemes["sec"].level_ids["int"] == "2"


@pytest.mark.asyncio
async def test_create_issue_security_scheme_resume_recaptures_live_levels_before_repost():
    engine = _engine()
    from stint.state.file import SecuritySchemeMapping

    state = StateFile(env="dev", jira_url=BASE)
    state.security_schemes["sec"] = SecuritySchemeMapping(id="sc-1", level_ids={})
    engine.dialect.add_issue_security_levels = AsyncMock()
    engine.dialect.get_issue_security_levels = AsyncMock(
        return_value=[type("L", (), {"id": "1", "name": "Public", "is_default": True})()]
    )
    try:
        sid = await _run(
            engine,
            state,
            lambda: op.create_issue_security_scheme(
                alias="sec",
                name="Sec",
                levels=[dict(alias="pub", name="Public", is_default=True)],
            ),
        )
    finally:
        await engine.close()
    assert sid == "sc-1"
    assert state.security_schemes["sec"].level_ids["pub"] == "1"
    engine.dialect.add_issue_security_levels.assert_not_called()


@pytest.mark.asyncio
async def test_add_issue_security_level_resume_recaptures_live_level_before_repost():
    engine = _engine()
    from stint.state.file import SecuritySchemeMapping

    state = StateFile(env="dev", jira_url=BASE)
    state.security_schemes["sec"] = SecuritySchemeMapping(id="sc-1", level_ids={})
    engine.dialect.add_issue_security_levels = AsyncMock()
    engine.dialect.get_issue_security_levels = AsyncMock(
        return_value=[type("L", (), {"id": "9", "name": "New", "is_default": False})()]
    )
    try:
        await _run(
            engine,
            state,
            lambda: op.add_issue_security_level(scheme_alias="sec", level_alias="new", name="New"),
        )
    finally:
        await engine.close()
    assert state.security_schemes["sec"].level_ids["new"] == "9"
    engine.dialect.add_issue_security_levels.assert_not_called()


@pytest.mark.asyncio
async def test_create_project_defaults_tmp_template_and_resume_without_lead_role():
    engine = _engine()
    from stint.state.file import ProjectMapping

    state = StateFile(env="dev", jira_url=BASE)
    _mark(state, "project", "tmp", "Tmp")
    engine.dialect.resolve_lead = AsyncMock(return_value="acc")
    engine.dialect.get_project = AsyncMock(return_value={"id": "55"})
    engine.dialect.create_project = AsyncMock(return_value="should-not")
    try:
        pid = await _run(
            engine,
            state,
            lambda: op.create_project(
                alias="tmp",
                key="TMP",
                name="Tmp",
                project_type_key="software",
                lead="acc",
                style="team-managed",
            ),
        )
        state.projects["cmp"] = ProjectMapping(id="77", key="CMP")
        resumed = await _run(
            engine,
            state,
            lambda: op.create_project(alias="cmp", key="CMP", name="Cmp", project_type_key="software", lead="acc"),
        )
    finally:
        await engine.close()
    assert pid == "55"
    assert resumed == "77"
    engine.dialect.create_project.assert_not_called()


@pytest.mark.asyncio
async def test_adopt_workflow_scheme_records_partial_mappings():
    engine = _engine()
    from stint.state.file import WorkflowMapping

    state = StateFile(env="dev", jira_url=BASE)
    state.workflows["wf"] = WorkflowMapping(id="wf-1", name="Flow")
    engine.dialect.find_workflow_scheme_id_by_name = AsyncMock(return_value="77")
    try:
        sid = await _run(
            engine,
            state,
            lambda: op.adopt_workflow_scheme(
                alias="wfs",
                name="Scheme",
                mappings=[
                    {"issuetype": "missing-it", "workflow": "wf"},
                    {"issuetype": "bug", "workflow": "missing-wf"},
                ],
            ),
        )
        # existing mapping path: default_workflow empty, wf/it already present
        await _run(
            engine,
            state,
            lambda: op.create_workflow_scheme(alias="wfs", name="Scheme", default_workflow="wf", mappings=[]),
        )
    finally:
        await engine.close()
    assert sid == "77"
    mapping = state.workflow_schemes["wfs"]
    assert mapping.workflows.get("wf") == "wf-1"
    assert "bug" not in mapping.issue_type_ids
