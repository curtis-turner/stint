"""Offline op coverage: automation-rule resume, adoption misses, refs, and guards."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any
from unittest.mock import AsyncMock

import pytest

from stint import PATAuth, StateFile, create_engine, op
from stint.exceptions import ConfigurationError
from stint.migrations import op as op_mod
from stint.migrations.context import MigrationContext, reset_context, set_context
from stint.state.file import AutomationRuleMapping, CustomFieldMapping, PendingCreate, ProjectMapping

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
async def test_create_automation_rule_resume_and_adopt_paths():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.automation_rules["r"] = AutomationRuleMapping(id="uuid-1", name="R")
    state.pending_creates["automation_rule:live"] = PendingCreate(
        kind="automation_rule", alias="live", name="Live", token=""
    )
    dialect = engine.dialect
    dialect.probe_rule_management = AsyncMock()
    dialect.find_rule_uuid_by_name = AsyncMock(return_value="uuid-live")
    try:
        assert (
            await _run(
                engine,
                state,
                lambda: op.create_automation_rule(alias="r", name="R", payload={}),
            )
            == "uuid-1"
        )
        adopted = await _run(
            engine,
            state,
            lambda: op.create_automation_rule(alias="live", name="Live", payload={}),
        )
        assert await _run(engine, state, lambda: op.adopt_automation_rule(alias="r", name="R")) == "uuid-1"
        dialect.find_rule_uuid_by_name = AsyncMock(return_value=None)
        with pytest.raises(ConfigurationError, match="no rule named"):
            await _run(engine, state, lambda: op.adopt_automation_rule(alias="missing", name="Nope"))
    finally:
        await engine.close()
    assert adopted == "uuid-live"
    assert state.automation_rules["live"].id == "uuid-live"


@pytest.mark.asyncio
async def test_automation_ref_resolution_errors_and_tmp_fields():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.custom_fields["sev"] = CustomFieldMapping(id="customfield_1")
    dialect = engine.dialect
    dialect.global_project_role_ids = AsyncMock(return_value={"Admins": "10"})
    dialect.resolve_group_ids = AsyncMock(return_value={"devs": "g1"})
    dialect.resolve_user = AsyncMock(return_value="acct")
    try:
        with pytest.raises(ConfigurationError, match="invalid ref spec"):
            await op_mod._resolve_automation_refs(
                dialect, state, [{"ref": "", "kind": "field", "value": "sev"}], op_name="create_automation_rule"
            )
        with pytest.raises(ConfigurationError, match="invalid ref spec"):
            await op_mod._resolve_automation_refs(
                dialect, state, [{"ref": "x", "kind": "nope", "value": "sev"}], op_name="create_automation_rule"
            )
        with pytest.raises(ConfigurationError, match="not in state"):
            await op_mod._resolve_automation_refs(
                dialect,
                state,
                [{"ref": "f", "kind": "field", "value": "missing"}],
                op_name="create_automation_rule",
            )
        resolved = await op_mod._resolve_automation_refs(
            dialect,
            state,
            [
                {"ref": "f", "kind": "field", "value": "sev"},
                {"ref": "tf", "kind": "field", "value": "tmp_only"},
                {"ref": "sys", "kind": "system", "value": "priority"},
                {"ref": "role", "kind": "role", "value": "Admins"},
                {"ref": "grp", "kind": "group", "value": "devs"},
                {"ref": "usr", "kind": "user", "value": "me@example.com"},
            ],
            op_name="create_automation_rule",
            tmp_fields={"tmp_only": "customfield_tmp"},
        )
        with pytest.raises(ConfigurationError, match="does not exist"):
            await op_mod._resolve_automation_refs(
                dialect,
                state,
                [{"ref": "role", "kind": "role", "value": "Ghost"}],
                op_name="create_automation_rule",
            )
        dialect.resolve_group_ids = AsyncMock(return_value={})
        with pytest.raises(ConfigurationError, match="does not exist"):
            await op_mod._resolve_automation_refs(
                dialect,
                state,
                [{"ref": "grp", "kind": "group", "value": "ghosts"}],
                op_name="create_automation_rule",
            )
        recorded = op_mod.resolved_by_ref(
            [{"ref": "f", "kind": "field", "value": "sev"}, {"ref": "missing", "kind": "field", "value": "x"}],
            resolved,
        )
        with pytest.raises(ConfigurationError, match="still references"):
            op_mod._check_unresolved("r", {"body": "{{stint.field.unknown}}"})
    finally:
        await engine.close()
    assert resolved
    assert recorded["f"] == "customfield_1"


@pytest.mark.asyncio
async def test_automation_scope_missing_project_and_actor_override():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE, cloud_id="cloud-1")
    dialect = engine.dialect
    dialect.resolve_user = AsyncMock(return_value="actor-1")

    def persist() -> None:
        return None

    try:
        actor = await op_mod._automation_actor_id(dialect, "me@example.com")
        with pytest.raises(ConfigurationError, match="not in state"):
            await op_mod._scope_apis_for_keys(dialect, state, persist, ["MISSING"], op_name="create_automation_rule")
        state.projects["P"] = ProjectMapping(id="100", key="P")
        apis = await op_mod._scope_apis_for_keys(dialect, state, persist, ["P"], op_name="create_automation_rule")
        site = await op_mod._scope_apis_for_keys(dialect, state, persist, [], op_name="create_automation_rule")
    finally:
        await engine.close()
    assert actor == "actor-1"
    assert apis == ["ari:cloud:jira:cloud-1:project/100"]
    assert site == ["ari:cloud:jira::site/cloud-1"]


@pytest.mark.asyncio
async def test_delete_automation_rule_noop_and_guard_role_branches():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    dialect = engine.dialect
    dialect.resolve_user = AsyncMock(
        side_effect=lambda value: "acct" if "acct" in value or "@" not in value else "other"
    )
    dialect.user_groups = AsyncMock(return_value=["devs"])
    dialect.project_role_memberships = AsyncMock(return_value={"Admins"})
    try:
        await _run(engine, state, lambda: op.delete_automation_rule(alias="missing"))
        assert await op_mod._guard_account_exempt(dialect, "acct", [("user", "acct")]) is True
        assert await op_mod._guard_account_exempt(dialect, "acct", [("user", "me@example.com")]) is False
        assert await op_mod._guard_account_exempt(dialect, "acct", [("group", "devs")]) is True
        # role entry without a resolvable project never exempts
        assert (
            await op_mod._guard_account_exempt(dialect, "acct", [("role", "Admins")], scope_projects=["P"], state=state)
            is False
        )
        state.projects["P"] = ProjectMapping(id="", key="P")
        assert (
            await op_mod._guard_account_exempt(dialect, "acct", [("role", "Admins")], scope_projects=["P"], state=state)
            is False
        )
        state.projects["P"] = ProjectMapping(id="100", key="P")
        assert (
            await op_mod._guard_account_exempt(dialect, "acct", [("role", "Admins")], scope_projects=["P"], state=state)
            is True
        )
        dialect.project_role_memberships = AsyncMock(return_value=set())
        assert (
            await op_mod._guard_account_exempt(dialect, "acct", [("role", "Admins")], scope_projects=["P"], state=state)
            is False
        )
        dialect.my_account_id = AsyncMock(return_value="acct")
        dialect.resolve_user = AsyncMock(return_value="other-actor")
        with pytest.raises(Exception, match="not among the guard's allowed writers"):
            await op_mod._guard_allowed_writer_check(
                dialect,
                "guard",
                [("user", "acct")],
                allow_lockout=False,
                actor="actor@example.com",
            )
        dialect.resolve_user = AsyncMock(return_value="acct")
        with pytest.raises(Exception, match="ProjectRole"):
            await op_mod._guard_allowed_writer_check(
                dialect,
                "guard",
                [("role", "Admins")],
                allow_lockout=False,
                scope_projects=[],
                state=state,
            )
        await op_mod._guard_allowed_writer_check(dialect, "guard", [("user", "acct")], allow_lockout=True)
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_set_automation_rule_scope_and_create_cloud_id_persist():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.automation_rules["r"] = AutomationRuleMapping(id="uuid-1", name="R")
    dialect = engine.dialect
    dialect.probe_rule_management = AsyncMock()
    dialect.get_cloud_id = AsyncMock(return_value="cloud-9")
    dialect.set_rule_scope = AsyncMock()
    dialect.set_rule_state = AsyncMock()
    try:
        await _run(engine, state, lambda: op.set_automation_rule_scope(alias="r", scope_projects=[]))
        await _run(engine, state, lambda: op.set_automation_rule_state(alias="r", enabled=False))
    finally:
        await engine.close()
    assert state.cloud_id == "cloud-9"
    dialect.set_rule_scope.assert_awaited()
