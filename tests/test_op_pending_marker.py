"""Item 22: creates adopt only with a pending marker; deletes tolerate 404."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any
from unittest.mock import AsyncMock

import pytest

from stint import PATAuth, StateFile, create_engine, op
from stint.exceptions import ConfigurationError, NotFoundError, StateFileCorruptError
from stint.migrations import op as op_mod
from stint.migrations.context import MigrationContext, reset_context, set_context
from stint.state.file import PendingCreate, ScreenMapping, SimpleMapping, WorkflowMapping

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


def _mark(state: StateFile, kind: str, alias: str, name: str, token: str = "") -> None:
    state.pending_creates[f"{kind}:{alias}"] = PendingCreate(kind=kind, alias=alias, name=name, token=token)


@pytest.mark.asyncio
async def test_create_screen_does_not_adopt_live_name_without_pending_marker():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    engine.dialect.find_named_id = AsyncMock(return_value="scr-live")
    engine.dialect.create_screen = AsyncMock(return_value="scr-new")
    engine.dialect.screen_tab_ids = AsyncMock(return_value={})
    try:
        created = await _run(engine, state, lambda: op.create_screen(alias="s", name="Screen"))
    finally:
        await engine.close()
    assert created == "scr-new"
    engine.dialect.create_screen.assert_awaited()
    assert state.screens["s"].id == "scr-new"
    assert state.pending_creates == {}


@pytest.mark.asyncio
async def test_create_screen_adopts_live_name_when_pending_marker_was_already_present():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    _mark(state, "screen", "s", "Screen")
    engine.dialect.find_named_id = AsyncMock(return_value="scr-live")
    engine.dialect.screen_tab_ids = AsyncMock(return_value={"Fields": "tab-1"})
    engine.dialect.create_screen = AsyncMock(return_value="scr-new")
    try:
        adopted = await _run(engine, state, lambda: op.create_screen(alias="s", name="Screen"))
    finally:
        await engine.close()
    assert adopted == "scr-live"
    engine.dialect.create_screen.assert_not_called()
    assert state.screens["s"].tab_ids == {"Fields": "tab-1"}
    assert state.pending_creates == {}


@pytest.mark.asyncio
async def test_create_screen_writes_pending_marker_before_post_and_keeps_it_on_failure():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    engine.dialect.find_named_id = AsyncMock(return_value=None)
    engine.dialect.create_screen = AsyncMock(side_effect=RuntimeError("boom"))
    try:
        with pytest.raises(RuntimeError, match="boom"):
            await _run(engine, state, lambda: op.create_screen(alias="s", name="Screen"))
    finally:
        await engine.close()
    marker = state.pending_creates["screen:s"]
    assert marker.kind == "screen"
    assert marker.alias == "s"
    assert marker.name == "Screen"
    assert "s" not in state.screens


@pytest.mark.asyncio
async def test_delete_screen_tolerates_404_and_drops_mapping():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.screens["s"] = ScreenMapping(id="scr-1")
    engine.dialect.delete_screen = AsyncMock(side_effect=NotFoundError("gone"))
    try:
        await _run(engine, state, lambda: op.delete_screen(alias="s"))
    finally:
        await engine.close()
    assert "s" not in state.screens


def test_pending_creates_round_trip_and_reject_corrupt_values():
    sf = StateFile(env="dev", jira_url=BASE)
    sf.pending_creates["screen:s"] = PendingCreate(kind="screen", alias="s", name="Screen", token="tok")
    parsed = StateFile.from_yaml(sf.to_yaml())
    assert parsed.pending_creates["screen:s"].token == "tok"
    assert parsed.pending_creates["screen:s"].name == "Screen"
    empty = StateFile(env="dev", jira_url=BASE)
    assert "pending_creates:" not in empty.to_yaml()

    bad = "schema_version: 1\nenv: dev\njira_url: https://x\npending_creates: left\nmappings: {}\n"
    with pytest.raises(StateFileCorruptError, match="pending_creates"):
        StateFile.from_yaml(bad)
    bad_key = (
        "schema_version: 1\nenv: dev\njira_url: https://x\npending_creates:\n"
        "  '': {kind: screen, alias: s, name: S}\nmappings: {}\n"
    )
    with pytest.raises(StateFileCorruptError, match="pending_creates keys"):
        StateFile.from_yaml(bad_key)
    bad_value = "schema_version: 1\nenv: dev\njira_url: https://x\npending_creates:\n  screen:s: left\nmappings: {}\n"
    with pytest.raises(StateFileCorruptError, match="must be a mapping"):
        StateFile.from_yaml(bad_value)


@pytest.mark.asyncio
async def test_pending_resume_posts_when_live_object_is_absent():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    _mark(state, "issuetype", "bug", "Bug")
    _mark(state, "project_role", "admins", "Administrators")
    _mark(state, "workflow", "wf", "Flow")
    _mark(state, "workflow_scheme", "wfs", "Scheme")
    state.issuetypes["bug"] = SimpleMapping(id="1")
    state.workflows["flow"] = WorkflowMapping(id="wf-1", name="Flow")
    engine.dialect.find_issuetype_id_by_name = AsyncMock(return_value=None)
    engine.dialect.create_issuetype = AsyncMock(return_value="it-new")
    engine.dialect.get_global_role_id = AsyncMock(side_effect=ConfigurationError("missing"))
    engine.dialect.create_project_role = AsyncMock(return_value="role-new")
    engine.dialect.read_workflow_by_name = AsyncMock(return_value=None)
    engine.dialect.resolve_status_ids = AsyncMock(return_value={"Open": "1"})
    engine.dialect.create_workflows = AsyncMock(
        return_value={
            "workflows": [{"id": "wf-new", "name": "Flow", "version": {"id": "v", "versionNumber": 1}}],
            "statuses": [{"id": "1", "name": "Open", "statusReference": "x"}],
        }
    )
    engine.dialect.find_workflow_scheme_id_by_name = AsyncMock(return_value=None)
    engine.dialect.create_workflow_scheme = AsyncMock(return_value="wfs-new")
    try:
        assert await _run(engine, state, lambda: op.create_issuetype(alias="bug", name="Bug")) == "1"
        del state.issuetypes["bug"]
        _mark(state, "issuetype", "bug", "Bug")
        assert await _run(engine, state, lambda: op.create_issuetype(alias="bug", name="Bug")) == "it-new"
        assert (
            await _run(engine, state, lambda: op.create_project_role(alias="admins", name="Administrators"))
            == "role-new"
        )
        assert (
            await _run(
                engine,
                state,
                lambda: op.create_workflow(
                    alias="wf",
                    name="Flow",
                    statuses=[{"name": "Open", "category": "new"}],
                    initial="Open",
                    transitions=[],
                ),
            )
            == "wf-new"
        )
        assert (
            await _run(
                engine,
                state,
                lambda: op.create_workflow_scheme(
                    alias="wfs",
                    name="Scheme",
                    default_workflow="flow",
                    mappings=[],
                ),
            )
            == "wfs-new"
        )
    finally:
        await engine.close()
    assert state.pending_creates == {}


@pytest.mark.asyncio
async def test_automation_pending_resume_uuid_name_and_repost_paths():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE, cloud_id="cloud-1")
    dialect = engine.dialect
    dialect.probe_rule_management = AsyncMock()
    dialect.get_cloud_id = AsyncMock(return_value="cloud-1")
    dialect.my_account_id = AsyncMock(return_value="acct")
    dialect.find_automation_actor_id = AsyncMock(return_value="actor")
    dialect.create_rule = AsyncMock(return_value="uuid-posted")
    dialect.get_rule = AsyncMock(return_value={"uuid": "uuid-token"})
    dialect.find_rule_uuid_by_name = AsyncMock(return_value=None)
    try:
        state.pending_creates["automation_rule:by-token"] = PendingCreate(
            kind="automation_rule", alias="by-token", name="Token", token="uuid-token"
        )
        assert (
            await _run(engine, state, lambda: op.create_automation_rule(alias="by-token", name="Token", payload={}))
            == "uuid-token"
        )
        dialect.get_rule = AsyncMock(side_effect=NotFoundError("gone"))
        dialect.find_rule_uuid_by_name = AsyncMock(return_value="uuid-name")
        state.pending_creates["automation_rule:by-name"] = PendingCreate(
            kind="automation_rule", alias="by-name", name="Named", token="uuid-missing"
        )
        assert (
            await _run(engine, state, lambda: op.create_automation_rule(alias="by-name", name="Named", payload={}))
            == "uuid-name"
        )
        dialect.get_rule = AsyncMock(side_effect=NotFoundError("gone"))
        dialect.find_rule_uuid_by_name = AsyncMock(return_value=None)
        state.pending_creates["automation_rule:kept"] = PendingCreate(
            kind="automation_rule", alias="kept", name="Kept", token="uuid-kept"
        )
        dialect.create_rule = AsyncMock(return_value="uuid-kept")
        assert (
            await _run(
                engine,
                state,
                lambda: op.create_automation_rule(
                    alias="kept",
                    name="Kept",
                    payload={"components": [{"component": "ACTION", "type": "jira.issue.comment"}]},
                ),
            )
            == "uuid-kept"
        )
        dialect.get_rule = None  # type: ignore[assignment]
        dialect.create_rule = AsyncMock(return_value="uuid-posted")
        state.pending_creates["automation_rule:repost"] = PendingCreate(
            kind="automation_rule", alias="repost", name="Repost", token=""
        )
        assert (
            await _run(
                engine,
                state,
                lambda: op.create_automation_rule(
                    alias="repost",
                    name="Repost",
                    payload={"components": [{"component": "ACTION", "type": "jira.issue.comment"}]},
                ),
            )
            == "uuid-posted"
        )
        dialect.find_rule_uuid_by_name = None  # type: ignore[assignment]
        marker = PendingCreate(kind="automation_rule", alias="x", name="X", token="uuid-x")
        dialect.get_rule = AsyncMock(side_effect=NotFoundError("gone"))
        assert await op_mod._resume_automation_uuid(dialect, marker, "X") is None
        dialect.get_rule = None  # type: ignore[assignment]
        assert await op_mod._resume_automation_uuid(dialect, marker, "X") is None
    finally:
        await engine.close()
    assert state.automation_rules["repost"].id == "uuid-posted"
    assert "automation_rule:repost" not in state.pending_creates


@pytest.mark.asyncio
async def test_pending_helpers_cover_role_lookup_and_token_refresh():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    ctx = MigrationContext(engine=engine, state=state, direction="upgrade")
    persisted = {"n": 0}

    def persist() -> None:
        persisted["n"] += 1

    marker = op_mod._write_pending(state, persist, "automation_rule", "r", "R", token="one")
    assert marker.token == "one"
    same = op_mod._write_pending(state, persist, "automation_rule", "r", "R", token="one")
    assert same.token == "one"
    updated = op_mod._write_pending(state, persist, "automation_rule", "r", "R", token="two")
    assert updated.token == "two"
    engine.dialect.get_global_role_id = None  # type: ignore[assignment]
    assert await op_mod._live_role_id(ctx, "Administrators") is None
    engine.dialect.get_global_role_id = AsyncMock(return_value="")
    assert await op_mod._live_role_id(ctx, "Administrators") is None
    await engine.close()
    assert persisted["n"] == 2
