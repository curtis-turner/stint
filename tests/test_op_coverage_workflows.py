"""Offline op coverage: workflow payload helpers, scheme updates, and live switches."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any
from unittest.mock import AsyncMock

import pytest

from stint import PATAuth, StateFile, create_engine, op
from stint.exceptions import ConfigurationError
from stint.migrations import op as op_mod
from stint.migrations.context import MigrationContext, reset_context, set_context
from stint.migrations.exceptions import MigrationError
from stint.state.file import PendingCreate, ProjectMapping, SimpleMapping, WorkflowMapping, WorkflowSchemeMapping
from stint.state.snapshot import TransitionSnapshot, WorkflowSnapshot, WorkflowStatusSnapshot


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


def _live_workflow(**overrides: Any) -> WorkflowSnapshot:
    kwargs: dict[str, Any] = {
        "id": "wf-1",
        "name": "Flow",
        "version_id": "v1",
        "version_number": 2,
        "statuses": (
            WorkflowStatusSnapshot(id="1", name="Open", category="new"),
            WorkflowStatusSnapshot(id="2", name="Done", category="done"),
            WorkflowStatusSnapshot(id="", name="Ghost", category="new"),
        ),
        "transitions": (
            TransitionSnapshot(id="1", name="Create", to_status="Open", is_initial=True),
            TransitionSnapshot(
                id="2",
                name="Close",
                to_status="Done",
                from_statuses=("Open",),
                conditions={
                    "operation": "ANY",
                    "conditions": [
                        {
                            "ruleKey": "system:restrict-issue-transition",
                            "parameters": {"accountIds": "acct"},
                        }
                    ],
                },
            ),
        ),
        "status_properties": {"Open": {"jira.x": "1"}},
    }
    kwargs.update(overrides)
    return WorkflowSnapshot(**kwargs)


@pytest.mark.asyncio
async def test_workflow_payload_helpers_error_and_preserve_paths():
    refs = {"Open": "ref-open", "Done": "ref-done"}
    with pytest.raises(ConfigurationError, match="targets status"):
        op_mod._workflow_payload_transitions(
            [{"name": "Go", "to": "Missing", "from_": ["Open"]}],
            refs,
            {},
            initial="Open",
            op_name="create_workflow",
        )
    with pytest.raises(ConfigurationError, match="source status"):
        op_mod._workflow_payload_transitions(
            [{"name": "Go", "to": "Done", "from_": ["Missing"]}],
            refs,
            {},
            initial="Open",
            op_name="create_workflow",
        )
    payload = op_mod._workflow_payload_transitions(
        [
            {"name": "Anywhere", "to": "Done", "from_": [], "description": "global"},
            {
                "name": "Close",
                "to": "Done",
                "from_": ["Open"],
            },
        ],
        refs,
        {"Close": {"accountIds": "acct"}},
        initial="Open",
        op_name="create_workflow",
    )
    assert payload[1]["type"] == "GLOBAL"
    assert payload[1]["links"] == []
    assert payload[1]["description"] == "global"
    assert payload[0]["id"] == "1"
    assert payload[1]["id"] == "11"
    assert payload[2]["id"] == "21"
    collided = op_mod._workflow_payload_transitions(
        [{"name": "Close", "to": "Done", "from_": ["Open"]}],
        refs,
        {},
        initial="Open",
        op_name="update_workflow",
        reserved_ids=["11"],
    )
    assert collided[1]["id"] == "21"
    assert "conditions" in payload[2]
    assert op_mod._category_to_jira("custom-cat") == "custom-cat"
    assert op_mod._restrict_conditions(None) is None
    assert op_mod._status_node_properties({"name": "Open"}) == {}
    assert op_mod._status_node_properties({"properties": {"a": 1}}) == {"a": "1"}


@pytest.mark.asyncio
async def test_mapping_from_response_skips_noise_and_raises_when_missing():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    ctx = MigrationContext(engine=engine, state=state, direction="upgrade")
    try:
        with pytest.raises(MigrationError, match="did not include"):
            op_mod._mapping_from_response(ctx, "wf", {"workflows": ["skip", {"name": "Other"}]}, name_hint="Flow")
        workflow_id = op_mod._mapping_from_response(
            ctx,
            "wf",
            {
                "workflows": [{"id": "wf-9", "name": "Flow", "version": {"id": "v", "versionNumber": 1}}],
                "statuses": ["skip", {"id": "", "name": "Open"}, {"id": "1", "name": "Open"}],
            },
            name_hint="Flow",
        )
        op_mod._reference_resolution_updates(ctx, "missing", {}, {"statuses": []})
        op_mod._reference_resolution_updates(
            ctx,
            "wf",
            {"Open": "ref-open"},
            {"statuses": ["skip", {"statusReference": "", "id": "1"}, {"statusReference": "ref-open", "id": "1"}]},
        )
    finally:
        await engine.close()
    assert workflow_id == "wf-9"
    assert state.workflows["wf"].status_ids["Open"] == "1"


@pytest.mark.asyncio
async def test_create_workflow_fresh_and_resolve_status_description():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    dialect = engine.dialect
    dialect.read_workflow_by_name = AsyncMock(return_value=None)
    dialect.resolve_status_ids = AsyncMock(return_value={"Open": "1", "OpenDup": None})
    dialect.resolve_user = AsyncMock(return_value="acct")
    dialect.create_workflows = AsyncMock(
        return_value={
            "workflows": [{"id": "wf-new", "name": "Flow", "version": {"id": "v", "versionNumber": 1}}],
            "statuses": [{"id": "1", "name": "Open", "statusReference": "x"}],
        }
    )
    try:
        wid = await _run(
            engine,
            state,
            lambda: op.create_workflow(
                alias="wf",
                name="Flow",
                statuses=[
                    {"name": "Open", "category": "new", "description": "start"},
                    {"name": "Open", "category": "new"},
                    {"name": "Later", "category": "indeterminate"},
                ],
                initial="Open",
                transitions=[{"name": "Go", "from_": ["Open"], "to": "Later"}],
            ),
        )
    finally:
        await engine.close()
    assert wid == "wf-new"


@pytest.mark.asyncio
async def test_update_workflow_preserve_lockout_and_task():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.workflows["wf"] = WorkflowMapping(id="wf-1", name="Flow", status_ids={"Open": "1"})
    dialect = engine.dialect
    live = _live_workflow()
    dialect.read_workflow_by_name = AsyncMock(return_value=live)
    dialect.resolve_status_ids = AsyncMock(return_value={"Open": "1", "Done": "2"})
    dialect.resolve_user = AsyncMock(return_value="acct")
    dialect.my_account_id = AsyncMock(return_value="acct")
    dialect.user_groups = AsyncMock(return_value=["devs"])
    dialect.resolve_group_ids = AsyncMock(return_value={"devs": "g1"})
    dialect.project_role_memberships = AsyncMock(return_value={"Admins"})
    dialect.global_project_role_ids = AsyncMock(return_value={"Admins": "10"})
    dialect.my_project_permissions = AsyncMock(return_value={"TRANSITION_ISSUES": True})
    dialect.update_workflows = AsyncMock(
        return_value={
            "taskId": "t1",
            "workflows": [{"id": "wf-1", "name": "Flow", "version": {"id": "v2", "versionNumber": 3}}],
            "statuses": [{"id": "1", "name": "Open", "statusReference": "r"}],
        }
    )
    dialect.get_task = AsyncMock(return_value={"status": "COMPLETE"})
    try:
        with pytest.raises(MigrationError, match="preserved status"):
            await _run(
                engine,
                state,
                lambda: op.update_workflow(
                    alias="wf",
                    name="Flow",
                    statuses=[{"name": "Open", "category": "new"}],
                    initial="Open",
                    transitions=[],
                    preserve_statuses=["Missing"],
                    allow_lockout=True,
                ),
            )
        with pytest.raises(MigrationError, match="preserved status"):
            await _run(
                engine,
                state,
                lambda: op.update_workflow(
                    alias="wf",
                    name="Flow",
                    statuses=[{"name": "Open", "category": "new"}],
                    initial="Open",
                    transitions=[],
                    preserve_statuses=["Ghost"],
                    allow_lockout=True,
                ),
            )
        wid = await _run(
            engine,
            state,
            lambda: op.update_workflow(
                alias="wf",
                name="Flow",
                statuses=[{"name": "Open", "category": "new", "properties": {"k": "v"}}],
                initial="Open",
                transitions=[
                    {
                        "name": "Close",
                        "from_": ["Open"],
                        "to": "Done",
                        "restrict_to": [
                            {"holder_type": "permission", "holder_parameter": "TRANSITION_ISSUES"},
                            {"holder_type": "user", "holder_parameter": "acct"},
                        ],
                    }
                ],
                preserve_statuses=["Done"],
                preserve_transitions=[{"name": "Legacy", "type": "GLOBAL"}, "skip-me"],  # ty: ignore[invalid-argument-type]
                project_id="100",
            ),
        )
        await _run(
            engine,
            state,
            lambda: op.update_workflow(
                alias="wf",
                name="Flow",
                statuses=[{"name": "Open", "category": "new"}, {"name": "Done", "category": "done"}],
                initial="Open",
                transitions=[{"name": "Close", "from_": ["Open"], "to": "Done"}],
                project_id="100",
            ),
        )
        # allow_lockout skips the guard entirely
        await _run(
            engine,
            state,
            lambda: op.update_workflow(
                alias="wf",
                name="Flow",
                statuses=[{"name": "Open", "category": "new"}],
                initial="Open",
                transitions=[],
                allow_lockout=True,
            ),
        )
    finally:
        await engine.close()
    assert wid == "wf-1"


@pytest.mark.asyncio
async def test_update_workflow_guard_refuses_lost_transition():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.workflows["wf"] = WorkflowMapping(id="wf-1", name="Flow")
    dialect = engine.dialect
    dialect.read_workflow_by_name = AsyncMock(return_value=_live_workflow())
    dialect.my_account_id = AsyncMock(return_value="acct")
    dialect.user_groups = AsyncMock(return_value=[])
    dialect.resolve_user = AsyncMock(return_value="someone-else")
    try:
        with pytest.raises(MigrationError, match="would lose"):
            await _run(
                engine,
                state,
                lambda: op.update_workflow(
                    alias="wf",
                    name="Flow",
                    statuses=[{"name": "Open", "category": "new"}, {"name": "Done", "category": "done"}],
                    initial="Open",
                    transitions=[
                        {
                            "name": "Close",
                            "from_": ["Open"],
                            "to": "Done",
                            "restrict_to": [{"holder_type": "user", "holder_parameter": "someone-else"}],
                        }
                    ],
                ),
            )
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_create_and_update_workflow_scheme_record_mappings():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.issuetypes["bug"] = SimpleMapping(id="1")
    state.workflows["wf"] = WorkflowMapping(id="wf-1", name="Flow")
    _mark(state, "workflow_scheme", "adopted", "Existing Scheme")
    dialect = engine.dialect
    dialect.find_workflow_scheme_id_by_name = AsyncMock(side_effect=["adopted-scheme", None])
    dialect.get_workflow_scheme = AsyncMock(
        return_value=type("S", (), {"default_workflow": "Flow", "mappings": {"1": "Flow"}})()
    )
    dialect.create_workflow_scheme = AsyncMock(return_value="88")
    dialect.update_workflow_scheme = AsyncMock()
    try:
        adopted = await _run(
            engine,
            state,
            lambda: op.create_workflow_scheme(
                alias="adopted",
                name="Existing Scheme",
                default_workflow="wf",
                mappings=[{"issuetype": "bug", "workflow": "wf"}],
            ),
        )
        sid = await _run(
            engine,
            state,
            lambda: op.create_workflow_scheme(
                alias="wfs",
                name="Scheme",
                default_workflow="wf",
                mappings=[{"issuetype": "bug", "workflow": "wf"}],
            ),
        )
        await _run(engine, state, lambda: op.update_workflow_scheme(alias="wfs", name="OnlyName"))
        await _run(
            engine,
            state,
            lambda: op.update_workflow_scheme(
                alias="wfs",
                name="N",
                description="D",
                default_workflow="wf",
            ),
        )
        await _run(
            engine,
            state,
            lambda: op.update_workflow_scheme(
                alias="wfs",
                mappings=[{"issuetype": "bug", "workflow": "wf"}],
            ),
        )
        # updating an existing mapping record (alias already in state)
        op_mod._record_workflow_scheme_mapping(
            MigrationContext(engine=engine, state=state, direction="upgrade"),
            "wfs",
            "88",
            [{"issuetype": "bug", "workflow": "wf"}],
            default_workflow="wf",
        )
    finally:
        await engine.close()
    assert adopted == "adopted-scheme"
    assert sid == "88"
    assert state.workflow_schemes["wfs"].default_workflow == "wf"


@pytest.mark.asyncio
async def test_create_workflow_scheme_adopt_records_live_mappings():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.issuetypes["bug"] = SimpleMapping(id="1")
    state.issuetypes["task"] = SimpleMapping(id="2")
    state.workflows["wf"] = WorkflowMapping(id="wf-1", name="Flow")
    state.workflows["old"] = WorkflowMapping(id="wf-old", name="Old Flow")
    _mark(state, "workflow_scheme", "adopted", "Existing Scheme")
    _mark(state, "workflow_scheme", "bare", "Bare Scheme")
    _mark(state, "workflow_scheme", "unknown", "Unknown Default")
    dialect = engine.dialect
    dialect.find_workflow_scheme_id_by_name = AsyncMock(return_value="adopted-scheme")
    dialect.get_workflow_scheme = AsyncMock(
        return_value=type(
            "S",
            (),
            {
                "default_workflow": "Old Flow",
                "mappings": {"1": "Old Flow", "2": "Ghost Flow", "99": "Old Flow"},
            },
        )()
    )
    dialect.create_workflow_scheme = AsyncMock()
    dialect.update_workflow_scheme = AsyncMock()
    try:
        adopted = await _run(
            engine,
            state,
            lambda: op.create_workflow_scheme(
                alias="adopted",
                name="Existing Scheme",
                default_workflow="wf",
                mappings=[{"issuetype": "bug", "workflow": "wf"}],
            ),
        )
        dialect.find_workflow_scheme_id_by_name = AsyncMock(return_value="bare-scheme")
        dialect.get_workflow_scheme = AsyncMock(return_value=type("S", (), {"default_workflow": "", "mappings": {}})())
        bare = await _run(
            engine,
            state,
            lambda: op.create_workflow_scheme(
                alias="bare",
                name="Bare Scheme",
                default_workflow="wf",
                mappings=[{"issuetype": "bug", "workflow": "wf"}],
            ),
        )
        dialect.find_workflow_scheme_id_by_name = AsyncMock(return_value="unknown-default")
        dialect.get_workflow_scheme = AsyncMock(
            return_value=type("S", (), {"default_workflow": "Missing Flow", "mappings": {}})()
        )
        unknown_default = await _run(
            engine,
            state,
            lambda: op.create_workflow_scheme(
                alias="unknown",
                name="Unknown Default",
                default_workflow="wf",
                mappings=[],
            ),
        )
    finally:
        await engine.close()
    assert adopted == "adopted-scheme"
    mapping = state.workflow_schemes["adopted"]
    assert mapping.mappings == {"bug": "old"}
    assert mapping.default_workflow == "old"
    assert mapping.workflows == {"old": "wf-old"}
    assert mapping.issue_type_ids == {"bug": "1"}
    assert bare == "bare-scheme"
    assert state.workflow_schemes["bare"].mappings == {}
    assert state.workflow_schemes["bare"].default_workflow == ""
    assert unknown_default == "unknown-default"
    assert state.workflow_schemes["unknown"].default_workflow == ""
    dialect.create_workflow_scheme.assert_not_called()
    dialect.update_workflow_scheme.assert_not_called()


@pytest.mark.asyncio
async def test_live_scheme_switch_mapping_errors_and_allow_lockout():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.projects["p"] = ProjectMapping(id="100", key="P", workflow_scheme_id="old")
    wf_mapping = WorkflowMapping(id="wf-1", name="Flow", status_ids={"Done": "2"})
    state.workflows["wf"] = wf_mapping
    scheme = WorkflowSchemeMapping(
        id="9",
        default_workflow="wf",
        workflows={"wf": "wf-1", "orphan": "missing-wf"},
        issue_type_ids={"bug": "1"},
        mappings={"bug": "wf", "ghost": "missing"},
    )
    state.workflow_schemes["wfs"] = scheme
    dialect = engine.dialect
    dialect.get_required_scheme_mappings = AsyncMock(
        return_value={"statusMappingsByIssueTypes": [{"issueTypeId": "1", "statusIds": ["99"]}]}
    )
    dialect.resolve_status_ids = AsyncMock(return_value={"Old": None, "Known": "99"})
    try:
        with pytest.raises(ConfigurationError, match="do not resolve"):
            await _run(
                engine,
                state,
                lambda: op.set_project_workflow_scheme(
                    project_alias="p",
                    scheme_alias="wfs",
                    live=True,
                    status_mappings={"Old": "Done"},
                ),
            )
        dialect.resolve_status_ids = AsyncMock(return_value={"Known": "99"})
        with pytest.raises(ConfigurationError, match="would strand"):
            await _run(
                engine,
                state,
                lambda: op.set_project_workflow_scheme(
                    project_alias="p",
                    scheme_alias="wfs",
                    live=True,
                    status_mappings={"Known": "MissingNew"},
                ),
            )
        dialect.switch_project_workflow_scheme = AsyncMock(return_value={"status": "COMPLETE"})
        dialect.get_workflow_scheme = AsyncMock(
            return_value=type("S", (), {"default_workflow": "Flow", "mappings": {"1": "Flow", "2": ""}})()
        )
        dialect.read_workflow_by_name = AsyncMock(return_value=_live_workflow())
        dialect.my_account_id = AsyncMock(return_value="acct")
        dialect.user_groups = AsyncMock(return_value=[])
        dialect.project_role_memberships = AsyncMock(return_value=set())
        dialect.global_project_role_ids = AsyncMock(return_value={})
        await _run(
            engine,
            state,
            lambda: op.set_project_workflow_scheme(
                project_alias="p",
                scheme_alias="wfs",
                live=True,
                status_mappings={"Known": "Done"},
                allow_lockout=True,
            ),
        )
    finally:
        await engine.close()
    assert state.projects["p"].workflow_scheme_id == "9"
    dialect.get_required_scheme_mappings.assert_awaited_with(
        scheme_id="9",
        workflows_for_issue_types=[{"workflowId": "wf-1", "issueTypeIds": ["1"]}],
        default_workflow_id="wf-1",
    )


@pytest.mark.asyncio
async def test_workflow_task_poll_and_scheme_transition_helpers(monkeypatch):
    engine = _engine()
    dialect = engine.dialect
    monkeypatch.setattr(op_mod, "_ASSOCIATE_POLL_DELAY", 0)
    monkeypatch.setattr(op_mod, "_TASK_POLL_TIMEOUT", 0.05)
    try:
        assert await op_mod._await_workflow_task(dialect, None, "update") == {}
        complete = await op_mod._await_workflow_task(dialect, {"status": "COMPLETE", "id": "1"}, "update")
        assert complete["id"] == "1"
        with pytest.raises(MigrationError, match="task failed"):
            await op_mod._await_workflow_task(dialect, {"status": "FAILED"}, "update")
        with pytest.raises(MigrationError, match="no self/location"):
            await op_mod._await_workflow_task(dialect, {"status": "RUNNING"}, "update")
        dialect.client.get_json = AsyncMock(return_value={"status": "RUNNING", "self": "/t"})
        with pytest.raises(MigrationError, match="did not finish"):
            await op_mod._await_workflow_task(dialect, {"status": "ENQUEUED", "self": "/t"}, "update")
        dialect.client.get_json = AsyncMock(return_value={"status": "KILLED"})
        with pytest.raises(MigrationError, match="task failed"):
            await op_mod._await_workflow_task(dialect, {"status": "ENQUEUED", "location": "/t"}, "update")
        dialect.client.get_json = AsyncMock(side_effect=["x", {"status": "COMPLETE", "ok": True}])
        done = await op_mod._await_workflow_task(dialect, {"status": "RUNNING", "self": "/t"}, "update")
        assert done["ok"] is True
        with pytest.raises(MigrationError, match="no self/location"):
            await op_mod._await_workflow_task(dialect, {"id": "1"}, "update")
        dialect.client.get_json = AsyncMock(
            side_effect=[
                {"status": "CANCEL_REQUESTED", "self": "/t"},
                {"status": "CANCELLED", "self": "/t"},
            ]
        )
        with pytest.raises(MigrationError, match="task failed"):
            await op_mod._await_workflow_task(dialect, {"status": "CANCEL_REQUESTED", "self": "/t"}, "update")
        monkeypatch.setattr(op_mod, "_TASK_POLL_TIMEOUT", 600.0)
        dialect.client.get_json = AsyncMock(
            side_effect=[{"status": "RUNNING", "self": "/t"}] * 40 + [{"status": "COMPLETE", "ok": True}]
        )
        done = await op_mod._await_workflow_task(dialect, {"status": "RUNNING", "self": "/t"}, "update")
        assert done["ok"] is True

        empty_params, empty_keys = await op_mod._scheme_transition_parameters(dialect, "")
        assert empty_params == {}
        assert empty_keys == set()
        dialect.get_workflow_scheme = AsyncMock(
            return_value=type("S", (), {"default_workflow": "Flow", "mappings": {"1": "Flow"}})()
        )
        dialect.read_workflow_by_name = AsyncMock(return_value=None)
        params, keys = await op_mod._scheme_transition_parameters(dialect, "9")
        assert params == {}
        dialect.read_workflow_by_name = AsyncMock(
            return_value=_live_workflow(
                transitions=(
                    TransitionSnapshot(
                        id="2",
                        name="Close",
                        to_status="Done",
                        conditions={
                            "conditions": [
                                {
                                    "ruleKey": "system:restrict-issue-transition",
                                    "parameters": {"permissionKeys": "TRANSITION_ISSUES"},
                                }
                            ]
                        },
                    ),
                )
            )
        )
        params, keys = await op_mod._scheme_transition_parameters(dialect, "9")
        assert "TRANSITION_ISSUES" in keys
        assert params
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_live_scheme_switch_reads_current_scheme_when_state_id_is_empty():
    engine = _engine()
    state = StateFile(env="dev", jira_url=BASE)
    state.projects["p"] = ProjectMapping(id="100", key="P", workflow_scheme_id="")
    state.workflows["wf"] = WorkflowMapping(id="wf-1", name="New", status_ids={"Done": "2"})
    state.workflow_schemes["wfs"] = WorkflowSchemeMapping(
        id="9",
        default_workflow="wf",
        workflows={"wf": "wf-1"},
        issue_type_ids={"bug": "1"},
        mappings={"bug": "wf"},
    )
    dialect = engine.dialect
    dialect.get_required_scheme_mappings = AsyncMock(return_value={"statusMappingsByIssueTypes": []})
    dialect.read_project_workflow_scheme_id = AsyncMock(return_value="old")
    dialect.switch_project_workflow_scheme = AsyncMock(return_value={"status": "COMPLETE"})
    dialect.my_account_id = AsyncMock(return_value="acct")
    dialect.user_groups = AsyncMock(return_value=[])
    dialect.project_role_memberships = AsyncMock(return_value=set())
    dialect.global_project_role_ids = AsyncMock(return_value={})
    dialect.my_project_permissions = AsyncMock(return_value={"TRANSITION_ISSUES": False})
    current = _live_workflow(
        name="Old",
        transitions=(TransitionSnapshot(id="1", name="Close", to_status="Done"),),
    )
    target = _live_workflow(
        name="New",
        transitions=(
            TransitionSnapshot(
                id="1",
                name="Close",
                to_status="Done",
                conditions={
                    "conditions": [
                        {
                            "ruleKey": "system:restrict-issue-transition",
                            "parameters": {"permissionKeys": "TRANSITION_ISSUES", "accountIds": "other"},
                        }
                    ]
                },
            ),
        ),
    )

    async def read(name: str):
        return current if name == "Old" else target

    dialect.get_workflow_scheme = AsyncMock(
        side_effect=[
            type("S", (), {"default_workflow": "Old", "mappings": {}})(),
            type("S", (), {"default_workflow": "New", "mappings": {}})(),
        ]
    )
    dialect.read_workflow_by_name = AsyncMock(side_effect=read)
    try:
        with pytest.raises(MigrationError, match="would take away"):
            await _run(
                engine,
                state,
                lambda: op.set_project_workflow_scheme(project_alias="p", scheme_alias="wfs", live=True),
            )
        dialect.read_project_workflow_scheme_id = AsyncMock(return_value="")
        with pytest.raises(MigrationError, match="no recorded workflow scheme"):
            await _run(
                engine,
                state,
                lambda: op.set_project_workflow_scheme(project_alias="p", scheme_alias="wfs", live=True),
            )
        dialect.read_project_workflow_scheme_id = AsyncMock(return_value="old")
        dialect.get_workflow_scheme = AsyncMock(
            side_effect=[
                type("S", (), {"default_workflow": "Old", "mappings": {}})(),
                type("S", (), {"default_workflow": "Old", "mappings": {}})(),
            ]
        )
        dialect.read_workflow_by_name = AsyncMock(return_value=current)
        await _run(
            engine,
            state,
            lambda: op.set_project_workflow_scheme(project_alias="p", scheme_alias="wfs", live=True),
        )
    finally:
        await engine.close()
    dialect.switch_project_workflow_scheme.assert_awaited()
    assert state.projects["p"].workflow_scheme_id == "9"


@pytest.mark.asyncio
async def test_scheme_switch_guard_refuses_lost_transition():
    engine = _engine()
    dialect = engine.dialect
    dialect.my_account_id = AsyncMock(return_value="acct")
    dialect.user_groups = AsyncMock(return_value=["devs"])
    dialect.resolve_group_ids = AsyncMock(return_value={"devs": "g1"})
    dialect.project_role_memberships = AsyncMock(return_value=set())
    dialect.global_project_role_ids = AsyncMock(return_value={})
    dialect.my_project_permissions = AsyncMock(return_value={"TRANSITION_ISSUES": True})

    current = _live_workflow(
        name="Old",
        transitions=(TransitionSnapshot(id="1", name="Close", to_status="Done"),),
    )
    target = _live_workflow(
        name="New",
        transitions=(
            TransitionSnapshot(
                id="1",
                name="Close",
                to_status="Done",
                conditions={
                    "conditions": [
                        {
                            "ruleKey": "system:restrict-issue-transition",
                            "parameters": {"permissionKeys": "TRANSITION_ISSUES", "accountIds": "other"},
                        }
                    ]
                },
            ),
        ),
    )

    async def read(name: str):
        return current if name == "Old" else target

    dialect.get_workflow_scheme = AsyncMock(
        side_effect=[
            type("S", (), {"default_workflow": "Old", "mappings": {}})(),
            type("S", (), {"default_workflow": "New", "mappings": {}})(),
        ]
    )
    dialect.read_workflow_by_name = AsyncMock(side_effect=read)
    dialect.my_project_permissions = AsyncMock(return_value={"TRANSITION_ISSUES": False})
    try:
        with pytest.raises(MigrationError, match="would take away"):
            await op_mod._guard_project_scheme_switch(
                dialect, project_id="100", current_scheme_id="old", target_scheme_id="new"
            )
    finally:
        await engine.close()
