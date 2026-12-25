"""Offline op coverage: deletes, member-id fallbacks, grant capture, and task polling."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Literal
from unittest.mock import AsyncMock

import pytest

from stint import PATAuth, StateFile, create_engine, op
from stint.exceptions import ConfigurationError, NotFoundError
from stint.migrations import op as op_mod
from stint.migrations.context import MigrationContext, reset_context, set_context
from stint.migrations.exceptions import MigrationError
from stint.state.file import (
    PermissionSchemeMapping,
    ProjectMapping,
    ScreenMapping,
    SecuritySchemeMapping,
    SimpleMapping,
    WorkflowMapping,
    WorkflowSchemeMapping,
)
from stint.state.snapshot import PermissionGrantSnapshot, PermissionSchemeSnapshot, SecurityLevelMemberSnapshot

BASE = "https://jira.example.com"


def _engine():
    return create_engine(f"jira_cloud+{BASE}", auth=PATAuth("tok"))


async def _run(
    engine, state, body: Callable[[], Awaitable[Any]], *, direction: Literal["upgrade", "downgrade"] = "downgrade"
) -> Any:
    ctx = MigrationContext(engine=engine, state=state, direction=direction)
    token = set_context(ctx)
    try:
        return await body()
    finally:
        reset_context(token)


@pytest.mark.asyncio
async def test_delete_ops_are_noop_when_alias_absent_and_remove_when_present():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.screens["s"] = ScreenMapping(id="scr")
    state.screen_schemes["ss"] = SimpleMapping(id="ss")
    state.issuetype_screen_schemes["itss"] = SimpleMapping(id="itss")
    from stint.state.file import FieldConfigurationMapping

    state.field_configurations["fc"] = FieldConfigurationMapping(id="fc")
    state.field_configuration_schemes["fcs"] = SimpleMapping(id="fcs")
    state.issuetypes["bug"] = SimpleMapping(id="1")
    state.projects["p"] = ProjectMapping(id="100", key="P")
    state.security_schemes["sec"] = SecuritySchemeMapping(id="sc")
    state.permission_schemes["perm"] = PermissionSchemeMapping(id="ps")
    dialect = engine.dialect
    for name in (
        "delete_screen",
        "delete_screen_scheme",
        "delete_issuetype_screen_scheme",
        "delete_field_configuration",
        "delete_field_configuration_scheme",
        "delete_issuetype",
        "delete_project",
        "delete_issue_security_scheme",
        "delete_permission_scheme",
        "delete_custom_field",
    ):
        setattr(dialect, name, AsyncMock())
    try:
        await _run(engine, state, lambda: op.delete_screen(alias="missing"))
        await _run(engine, state, lambda: op.delete_screen_scheme(alias="missing"))
        await _run(engine, state, lambda: op.delete_issuetype_screen_scheme(alias="missing"))
        await _run(engine, state, lambda: op.delete_field_configuration(alias="missing"))
        await _run(engine, state, lambda: op.delete_field_configuration_scheme(alias="missing"))
        await _run(engine, state, lambda: op.delete_issuetype(alias="missing"))
        await _run(engine, state, lambda: op.delete_project(alias="missing", key="X"))
        await _run(engine, state, lambda: op.delete_issue_security_scheme(alias="missing"))
        await _run(engine, state, lambda: op.delete_permission_scheme(alias="missing"))
        await _run(engine, state, lambda: op.delete_screen(alias="s"))
        await _run(engine, state, lambda: op.delete_screen_scheme(alias="ss"))
        await _run(engine, state, lambda: op.delete_issuetype_screen_scheme(alias="itss"))
        await _run(engine, state, lambda: op.delete_field_configuration(alias="fc"))
        await _run(engine, state, lambda: op.delete_field_configuration_scheme(alias="fcs"))
        await _run(engine, state, lambda: op.delete_issuetype(alias="bug"))
        await _run(engine, state, lambda: op.delete_project(alias="p", key="P"))
        await _run(engine, state, lambda: op.delete_issue_security_scheme(alias="sec"))
        await _run(engine, state, lambda: op.delete_permission_scheme(alias="perm"))
        state.custom_fields["cf"] = __import__("stint.state.file", fromlist=["CustomFieldMapping"]).CustomFieldMapping(
            id="cf"
        )
        await _run(engine, state, lambda: op.delete_custom_field(alias="cf"))
    finally:
        await engine.close()
    assert state.screens == {}
    assert "cf" not in state.custom_fields


@pytest.mark.asyncio
async def test_security_member_remove_resolves_id_404_and_missing_member():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    mapping = SecuritySchemeMapping(
        id="sc",
        level_ids={"lv": "1"},
        member_values={"lv": ["devs", "group"]},
    )
    state.security_schemes["sec"] = mapping
    dialect = engine.dialect
    dialect.get_issue_security_level_members = AsyncMock(
        return_value=[
            SecurityLevelMemberSnapshot(type="user", id="idx-1", name="skip", parameter="acct"),
            SecurityLevelMemberSnapshot(type="GROUP", id="m-real", name="devs", parameter="devs"),
            SecurityLevelMemberSnapshot(type="group", id="", name="empty", parameter="later"),
            SecurityLevelMemberSnapshot(type="group", id="m-later", name="later", parameter="later"),
        ]
    )
    dialect.remove_issue_security_level_member = AsyncMock(side_effect=NotFoundError("gone"))
    try:
        await _run(
            engine,
            state,
            lambda: op.remove_issue_security_level_member(
                scheme_alias="sec",
                level_alias="lv",
                member_type="group",
                member_value="devs",
                member_id="idx-9",
                allow_lockout=True,
            ),
        )
        mapping.member_values["lv"] = ["later"]
        await _run(
            engine,
            state,
            lambda: op.remove_issue_security_level_member(
                scheme_alias="sec",
                level_alias="lv",
                member_type="group",
                member_value="later",
                allow_lockout=True,
            ),
        )
        mapping.member_values["lv"] = ["ghost"]
        dialect.get_issue_security_level_members = AsyncMock(return_value=[])
        await _run(
            engine,
            state,
            lambda: op.remove_issue_security_level_member(
                scheme_alias="sec",
                level_alias="lv",
                member_type="group",
                member_value="ghost",
                allow_lockout=True,
            ),
        )
        # drop helper when the level has no recorded members
        op_mod._drop_security_member_value(mapping, "missing-level", "group", "x")
        mapping.member_values["lv"] = ["keep", "group"]
        op_mod._drop_security_member_value(mapping, "lv", "group", "")
        # drop level whose alias was not stored under that name
        mapping.level_ids["other"] = "9"
        mapping.default_level_id = "9"
        op_mod._drop_security_level(mapping, "untracked", "9")
    finally:
        await engine.close()
    assert mapping.default_level_id is None


@pytest.mark.asyncio
async def test_security_member_add_parameterless_and_resolved_resume():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.security_schemes["sec"] = SecuritySchemeMapping(
        id="sc", level_ids={"lv": "1"}, member_values={"lv": ["reporter"]}
    )
    engine.dialect.resolve_security_level_member = AsyncMock(return_value="")
    engine.dialect.get_issue_security_level_members = AsyncMock(
        return_value=[SecurityLevelMemberSnapshot(type="reporter", id="m-r", name="", parameter="")]
    )
    try:
        value = await _run(
            engine,
            state,
            lambda: op.add_issue_security_level_member(
                scheme_alias="sec",
                level_alias="lv",
                member_type="reporter",
                member_value="declared",
            ),
            direction="upgrade",
        )
        state.security_schemes["sec"].member_values["lv"] = ["acct-1"]
        engine.dialect.resolve_security_level_member = AsyncMock(return_value="acct-1")
        engine.dialect.get_issue_security_level_members = AsyncMock(
            return_value=[SecurityLevelMemberSnapshot(type="user", id="m-u", name="", parameter="acct-1")]
        )
        resumed = await _run(
            engine,
            state,
            lambda: op.add_issue_security_level_member(
                scheme_alias="sec",
                level_alias="lv",
                member_type="user",
                member_value="me@example.com",
            ),
            direction="upgrade",
        )
    finally:
        await engine.close()
    assert value == ""
    assert resumed == "acct-1"


@pytest.mark.asyncio
async def test_security_task_poll_branches(monkeypatch):
    engine = _engine()
    dialect = engine.dialect
    monkeypatch.setattr(op_mod, "_ASSOCIATE_POLL_DELAY", 0)
    monkeypatch.setattr(op_mod, "_TASK_POLL_TIMEOUT", 0.05)
    try:
        await op_mod._await_security_task(dialect, "not-a-dict")
        await op_mod._await_security_task(dialect, {"status": "COMPLETE"})
        with pytest.raises(MigrationError, match="task failed"):
            await op_mod._await_security_task(dialect, {"status": "FAILED"})
        with pytest.raises(MigrationError, match="no self/location"):
            await op_mod._await_security_task(dialect, {"status": "RUNNING"})
        dialect.client.get_json = AsyncMock(return_value={"status": "RUNNING", "self": "/task/1"})
        with pytest.raises(MigrationError, match="did not finish"):
            await op_mod._await_security_task(dialect, {"status": "ENQUEUED", "self": "/task/1"})
        dialect.client.get_json = AsyncMock(return_value={"status": "FAILED"})
        with pytest.raises(MigrationError, match="task failed"):
            await op_mod._await_security_task(dialect, {"status": "ENQUEUED", "location": "/task/1"})
        dialect.client.get_json = AsyncMock(side_effect=["not-a-dict", {"status": "COMPLETE"}])
        await op_mod._await_security_task(dialect, {"status": "RUNNING", "self": "/task/1"})
        with pytest.raises(MigrationError, match="no self/location"):
            await op_mod._await_security_task(dialect, {"id": "1"})
        dialect.client.get_json = AsyncMock(side_effect=[{"id": "1"}, {"status": "COMPLETE"}])
        await op_mod._await_security_task(dialect, {"self": "/task/1"})
        dialect.client.get_json = AsyncMock(
            side_effect=[
                {"status": "CANCEL_REQUESTED", "self": "/task/1"},
                {"status": "CANCELLED", "self": "/task/1"},
            ]
        )
        with pytest.raises(MigrationError, match="task failed"):
            await op_mod._await_security_task(dialect, {"status": "CANCEL_REQUESTED", "self": "/task/1"})
        with pytest.raises(MigrationError, match="unexpected status"):
            await op_mod._await_security_task(dialect, {"status": "WEIRD", "self": "/task/1"})
        monkeypatch.setattr(op_mod, "_TASK_POLL_TIMEOUT", 600.0)
        dialect.client.get_json = AsyncMock(
            side_effect=[{"status": "RUNNING", "self": "/task/1"}] * 40 + [{"status": "COMPLETE"}]
        )
        await op_mod._await_security_task(dialect, {"status": "RUNNING", "self": "/task/1"})
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_permission_scheme_copy_from_and_grant_bookkeeping():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    dialect = engine.dialect
    dialect.find_named_id = AsyncMock(return_value=None)
    dialect.find_permission_scheme_id_by_name = AsyncMock(return_value=None)
    try:
        with pytest.raises(ConfigurationError, match="copy_from"):
            await _run(
                engine,
                state,
                lambda: op.create_permission_scheme(alias="perm", name="Perm", copy_from="Default"),
                direction="upgrade",
            )
        dialect.find_permission_scheme_id_by_name = AsyncMock(return_value="src")
        dialect.get_permission_scheme = AsyncMock(
            return_value=PermissionSchemeSnapshot(
                id="src",
                name="Default",
                grants=(
                    PermissionGrantSnapshot(id="g1", permission="BROWSE_PROJECTS", holder_type="anyone"),
                    PermissionGrantSnapshot(id="g1b", permission="BROWSE_PROJECTS", holder_type="anyone"),
                    PermissionGrantSnapshot(
                        id="g2", permission="ADMINISTER_PROJECTS", holder_type="group", holder_parameter="admins"
                    ),
                ),
            )
        )
        dialect.resolve_permission_holder = AsyncMock(side_effect=["admins", "admins"])
        dialect.create_permission_scheme = AsyncMock(return_value="ps-new")
        # After create, capture reads the live scheme again.
        live = PermissionSchemeSnapshot(
            id="ps-new",
            name="Perm",
            grants=(
                PermissionGrantSnapshot(id="live-1", permission="BROWSE_PROJECTS", holder_type="anyone"),
                PermissionGrantSnapshot(
                    id="live-2", permission="ADMINISTER_PROJECTS", holder_type="group", holder_parameter="admins"
                ),
            ),
        )
        dialect.get_permission_scheme = AsyncMock(
            side_effect=[
                PermissionSchemeSnapshot(
                    id="src",
                    name="Default",
                    grants=(
                        PermissionGrantSnapshot(id="g1", permission="BROWSE_PROJECTS", holder_type="anyone"),
                        PermissionGrantSnapshot(id="g1b", permission="BROWSE_PROJECTS", holder_type="anyone"),
                        PermissionGrantSnapshot(
                            id="g2",
                            permission="ADMINISTER_PROJECTS",
                            holder_type="group",
                            holder_parameter="admins",
                        ),
                    ),
                ),
                live,
            ]
        )
        sid = await _run(
            engine,
            state,
            lambda: op.create_permission_scheme(
                alias="perm",
                name="Perm",
                copy_from="Default",
                grants=[
                    dict(permission="ADMINISTER_PROJECTS", holder_type="group", holder_parameter="admins"),
                    dict(permission="EDIT_ISSUES", holder_type="anyone", holder_parameter=""),
                ],
            ),
            direction="upgrade",
        )
        assert state.permission_schemes["perm"].copy_from == "Default"
        await _run(
            engine,
            state,
            lambda: op.create_permission_scheme(alias="perm", name="Perm", copy_from="Default"),
            direction="upgrade",
        )
        assert state.permission_schemes["perm"].copy_from == "Default"
        state.permission_schemes["perm"].copy_from = None
        await _run(
            engine,
            state,
            lambda: op.create_permission_scheme(alias="perm", name="Perm", copy_from="Default"),
            direction="upgrade",
        )
        assert state.permission_schemes["perm"].copy_from == "Default"
        dialect.update_permission_scheme = AsyncMock()
        await _run(
            engine, state, lambda: op.update_permission_scheme(alias="perm", name="Renamed"), direction="upgrade"
        )
        dialect.add_permission_grant = AsyncMock(return_value="")
        dialect.resolve_permission_holder = AsyncMock(return_value="admins")
        dialect.get_permission_scheme = AsyncMock(
            return_value=PermissionSchemeSnapshot(
                id="ps-new",
                name="Perm",
                grants=(
                    PermissionGrantSnapshot(
                        id="g-browse",
                        permission="BROWSE_PROJECTS",
                        holder_type="group",
                        holder_parameter="admins",
                    ),
                ),
            )
        )
        await _run(
            engine,
            state,
            lambda: op.add_permission_grant(
                scheme_alias="perm",
                permission="BROWSE_PROJECTS",
                holder_type="group",
                holder_parameter="admins",
            ),
            direction="upgrade",
        )
        # idempotent add
        await _run(
            engine,
            state,
            lambda: op.add_permission_grant(
                scheme_alias="perm",
                permission="BROWSE_PROJECTS",
                holder_type="group",
                holder_parameter="admins",
            ),
            direction="upgrade",
        )
    finally:
        await engine.close()
    assert sid == "ps-new"
    # grant with empty id still recorded
    assert any(
        g["permission"] == "BROWSE_PROJECTS" and g["type"] == "group" for g in state.permission_schemes["perm"].grants
    )


@pytest.mark.asyncio
async def test_remove_permission_grant_falls_back_to_state_id_then_noop():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    mapping = PermissionSchemeMapping(
        id="ps",
        grants=[{"permission": "BROWSE_PROJECTS", "type": "user", "parameter": "acct"}],
        grant_ids={PermissionSchemeMapping.grant_key("BROWSE_PROJECTS", "user", "acct"): "stored"},
    )
    state.permission_schemes["perm"] = mapping
    dialect = engine.dialect
    dialect.get_permission_scheme = AsyncMock(return_value=PermissionSchemeSnapshot(id="ps", name="P", grants=()))
    dialect.remove_permission_grant = AsyncMock()
    try:
        await _run(
            engine,
            state,
            lambda: op.remove_permission_grant(
                scheme_alias="perm",
                permission="BROWSE_PROJECTS",
                holder_type="user",
                holder_parameter="acct",
                allow_lockout=True,
            ),
        )
        mapping.grants = [{"permission": "BROWSE_PROJECTS", "type": "user", "parameter": "acct"}]
        mapping.grant_ids.clear()
        await _run(
            engine,
            state,
            lambda: op.remove_permission_grant(
                scheme_alias="perm",
                permission="BROWSE_PROJECTS",
                holder_type="user",
                holder_parameter="acct",
                allow_lockout=True,
            ),
        )
    finally:
        await engine.close()
    dialect.remove_permission_grant.assert_awaited_once()
    assert mapping.grants == []


@pytest.mark.asyncio
async def test_workflow_delete_404_and_scheme_update_empty_body():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.workflows["wf"] = WorkflowMapping(id="wf-1", name="Flow")
    state.workflow_schemes["wfs"] = WorkflowSchemeMapping(id="9", default_workflow="wf")
    dialect = engine.dialect
    dialect.delete_workflow = AsyncMock(side_effect=NotFoundError("gone"))
    dialect.delete_workflow_scheme = AsyncMock(side_effect=NotFoundError("gone"))
    dialect.update_workflow_scheme = AsyncMock()
    try:
        await _run(engine, state, lambda: op.delete_workflow(alias="missing"))
        await _run(engine, state, lambda: op.delete_workflow(alias="wf"))
        await _run(engine, state, lambda: op.delete_workflow_scheme(alias="missing"))
        state.workflow_schemes["wfs"] = WorkflowSchemeMapping(id="9")
        await _run(engine, state, lambda: op.update_workflow_scheme(alias="wfs"))
        await _run(engine, state, lambda: op.delete_workflow_scheme(alias="wfs"))
    finally:
        await engine.close()
    assert "wf" not in state.workflows
    assert "wfs" not in state.workflow_schemes
    dialect.update_workflow_scheme.assert_not_called()


@pytest.mark.asyncio
async def test_capture_level_ids_skips_unmatched_declaration():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    mapping = SecuritySchemeMapping(id="sc")
    ctx = MigrationContext(engine=engine, state=state, direction="upgrade")
    engine.dialect.get_issue_security_levels = AsyncMock(
        return_value=[type("L", (), {"id": "1", "name": "Public", "is_default": False})()]
    )
    try:
        await op_mod._capture_level_ids(ctx, "sec", mapping, {"pub": {"name": "Public"}, "nope": {"name": "Missing"}})
        # already recorded level is a no-op on _create_level_and_record
        state.security_schemes["sec"] = mapping
        mapping.level_ids["pub"] = "1"
        engine.dialect.add_issue_security_levels = AsyncMock()
        await op_mod._create_level_and_record(ctx, "sec", "pub", name="Public", description="", is_default=False)
    finally:
        await engine.close()
    engine.dialect.add_issue_security_levels.assert_not_called()
    assert mapping.level_ids["pub"] == "1"
    assert "nope" not in mapping.level_ids
