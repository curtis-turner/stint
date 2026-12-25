"""Item 24: fail the Nth HTTP call, then re-run the migration (covers 13-20)."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from pathlib import Path

import httpx
import pytest
import respx

from stint import PATAuth, StateFile, create_engine, op
from stint.exceptions import TransportError
from stint.migrations.base import Migration, RevisionGraph
from stint.migrations.runner import upgrade as run_upgrade
from stint.state.file import (
    CustomFieldMapping,
    ProjectMapping,
    SimpleMapping,
    WorkflowMapping,
    WorkflowSchemeMapping,
)
from tests._stubs import paginated
from tests.fault_inject import (
    FailNthHttp,
    call_index,
    downgrade_failing_nth_then_rerun,
    record_upgrade_http_log,
    upgrade_failing_nth_then_rerun,
)
from tests.test_automation import AUTOMATION_ROOT, CLOUD_ID, _stub_automation
from tests.test_workflows import _CREATE_RESPONSE, _search_payload, _stub_restrict_facts, _stub_switch_flow

BASE = "https://jira.example.com"
CLOUD_ROOT = f"{BASE}/rest/api/3"


def _engine():
    return create_engine(f"jira_cloud+{BASE}", auth=PATAuth("tok"))


async def _noop() -> None:
    return None


def _one(
    upgrade: Callable[[], Awaitable[None]],
    downgrade: Callable[[], Awaitable[None]] | None = None,
) -> RevisionGraph:
    return RevisionGraph.from_migrations(
        [
            Migration(
                revision="r1",
                down_revision=None,
                description="r1",
                source_path="r1.py",
                upgrade=upgrade,
                downgrade=downgrade or _noop,
            )
        ]
    )


def _fresh_state(tmp_path: Path) -> tuple[StateFile, Path]:
    state = StateFile(env="dev", jira_url=BASE)
    path = tmp_path / "state.yaml"
    state.save(path)
    return state, path


async def _record_log(
    graph: RevisionGraph,
    tmp_path: Path,
    seed: Callable[[StateFile], None] | None = None,
) -> list[tuple[str, str]]:
    """Count HTTP calls on a throwaway engine so dialect caches stay cold."""
    engine = _engine()
    try:
        state, path = _fresh_state(tmp_path / "count")
        if seed is not None:
            seed(state)
            state.save(path)
        return await record_upgrade_http_log(engine, state, graph, path)
    finally:
        await engine.close()


def test_fail_nth_http_rejects_n_below_one():
    engine = _engine()
    try:
        with pytest.raises(ValueError, match="n must be >= 1"):
            FailNthHttp(engine, 0)
    finally:
        engine.client.close_sync()


def test_call_index_raises_when_the_call_is_missing():
    with pytest.raises(AssertionError, match="no POST call"):
        call_index([("GET", "/rest/api/3/myself")], method="POST", path_contains="/project")


@pytest.mark.asyncio
@respx.mock
async def test_fail_nth_http_raises_on_the_nth_call_and_restores():
    respx.get(f"{CLOUD_ROOT}/myself").mock(return_value=httpx.Response(200, json={"accountId": "a"}))
    engine = _engine()
    try:
        with FailNthHttp(engine, 2) as fault:
            await engine.client.get_json(f"{CLOUD_ROOT}/myself")
            with pytest.raises(TransportError, match="injected failure on HTTP call 2"):
                await engine.client.get_json(f"{CLOUD_ROOT}/myself")
        assert fault.calls == 2
        payload = await engine.client.get_json(f"{CLOUD_ROOT}/myself")
    finally:
        await engine.close()
    assert payload == {"accountId": "a"}


@pytest.mark.asyncio
@respx.mock
async def test_item_13_create_project_reruns_lead_role_after_role_post_fails(tmp_path):
    """Item 13: persist the project before the lead-role add, then re-run."""
    respx.post(f"{CLOUD_ROOT}/project").mock(return_value=httpx.Response(201, json={"id": "p-1"}))
    respx.get(f"{CLOUD_ROOT}/project/p-1/role").mock(
        return_value=httpx.Response(200, json={"Browse": f"{CLOUD_ROOT}/project/p-1/role/10001"})
    )
    role_post = respx.post(f"{CLOUD_ROOT}/project/p-1/role/10001").mock(return_value=httpx.Response(200, json={}))

    async def upgrade() -> None:
        await op.create_project(
            alias="bug_tracker",
            key="BUG",
            name="Bug Tracker",
            project_type_key="software",
            lead="acc-123",
            lead_role="Browse",
        )

    graph = _one(upgrade)
    log = await _record_log(graph, tmp_path)
    n = call_index(log, method="POST", path_contains="/project/p-1/role/10001")
    engine = _engine()
    try:
        state, path = _fresh_state(tmp_path)
        resumed = await upgrade_failing_nth_then_rerun(engine, state, graph, path, n)
    finally:
        await engine.close()
    assert resumed.projects["bug_tracker"].id == "p-1"
    assert resumed.revision == "r1"
    assert role_post.call_count >= 2


@pytest.mark.asyncio
@respx.mock
async def test_item_14_option_add_reruns_after_second_option_post_fails(tmp_path):
    """Item 14: a persisted option add is a no-op on re-run."""
    respx.get(f"{CLOUD_ROOT}/field/cf-1/context").mock(
        return_value=httpx.Response(
            200,
            json={
                "values": [{"id": "ctx-1", "isGlobalContext": True}],
                "isLast": True,
                "startAt": 0,
                "maxResults": 1,
            },
        )
    )

    def _option(request: httpx.Request) -> httpx.Response:
        value = json.loads(request.read())["options"][0]["value"]
        return httpx.Response(200, json={"options": [{"id": f"id-{value}", "value": value}]})

    option_post = respx.post(f"{CLOUD_ROOT}/field/cf-1/context/ctx-1/option").mock(side_effect=_option)

    async def upgrade() -> None:
        await op.add_custom_field_option(field_alias="sev", value="S5")
        await op.add_custom_field_option(field_alias="sev", value="S6")

    graph = _one(upgrade)

    def _seed(state: StateFile) -> None:
        state.custom_fields["sev"] = CustomFieldMapping(id="cf-1")

    log = await _record_log(graph, tmp_path, _seed)
    posts = [i for i, (method, path) in enumerate(log, start=1) if method == "POST" and path.endswith("/option")]
    n = posts[1]
    engine = _engine()
    try:
        state, path = _fresh_state(tmp_path)
        _seed(state)
        state.save(path)
        resumed = await upgrade_failing_nth_then_rerun(engine, state, graph, path, n)
    finally:
        await engine.close()
    assert resumed.custom_fields["sev"].options == {"S5": "id-S5", "S6": "id-S6"}
    assert resumed.revision == "r1"
    assert option_post.call_count >= 3


@pytest.mark.asyncio
@respx.mock
async def test_item_15_create_workflow_adopts_after_create_post_fails(tmp_path):
    """Item 15: a workflow POST that landed is adopted on re-run."""
    mock = respx.mock
    _stub_restrict_facts(mock)
    create = mock.post(f"{CLOUD_ROOT}/workflows/create").mock(return_value=httpx.Response(200, json=_CREATE_RESPONSE))
    search = _search_payload()
    search["values"][0]["id"] = "wf-uuid-1"
    mock.get(f"{CLOUD_ROOT}/workflows/search").mock(return_value=httpx.Response(200, json=search))

    async def upgrade() -> None:
        await op.create_workflow(
            alias="tracker_flow",
            name="Tracker Workflow",
            statuses=[
                {"name": "Open", "category": "new"},
                {"name": "In Progress", "category": "indeterminate"},
                {"name": "Done", "category": "done"},
            ],
            initial="Open",
            transitions=[
                {"name": "Start", "from_": ["Open"], "to": "In Progress"},
                {"name": "Done", "from_": ["In Progress"], "to": "Done"},
            ],
        )

    graph = _one(upgrade)
    log = await _record_log(graph, tmp_path)
    n = call_index(log, method="POST", path_contains="/workflows/create")
    engine = _engine()
    try:
        state, path = _fresh_state(tmp_path)
        resumed = await upgrade_failing_nth_then_rerun(engine, state, graph, path, n)
        assert resumed.workflows["tracker_flow"].id == "wf-uuid-1"
    finally:
        await engine.close()
    assert resumed.revision == "r1"
    assert create.call_count == 2  # count run + failed run; resume adopts


@pytest.mark.asyncio
@respx.mock
async def test_item_16_security_scheme_recaptures_levels_after_capture_get_fails(tmp_path):
    """Item 16: a failed level-id capture does not re-POST levels on re-run."""
    respx.post(f"{CLOUD_ROOT}/issuesecurityschemes").mock(return_value=httpx.Response(200, json={"id": "9001"}))
    scheme_get = respx.get(f"{CLOUD_ROOT}/issuesecurityschemes/9001").mock(
        return_value=httpx.Response(
            200,
            json={"id": 9001, "levels": [{"id": "10021", "name": "Public", "isDefault": True}]},
        )
    )
    level_put = respx.put(f"{CLOUD_ROOT}/issuesecurityschemes/9001/level").mock(return_value=httpx.Response(204))

    async def upgrade() -> None:
        await op.create_issue_security_scheme(
            alias="bug_security",
            name="Bug Security Scheme",
            levels=[dict(alias="level-public", name="Public", is_default=True)],
        )

    graph = _one(upgrade)
    log = await _record_log(graph, tmp_path)
    n = call_index(log, method="GET", path_contains="/issuesecurityschemes/9001")
    engine = _engine()
    try:
        state, path = _fresh_state(tmp_path)
        resumed = await upgrade_failing_nth_then_rerun(engine, state, graph, path, n)
    finally:
        await engine.close()
    assert resumed.security_schemes["bug_security"].level_ids == {"level-public": "10021"}
    assert resumed.revision == "r1"
    assert scheme_get.call_count >= 2
    assert not level_put.called


@pytest.mark.asyncio
@respx.mock
async def test_item_17_live_switch_reads_scheme_when_state_id_empty(tmp_path):
    """Item 17: empty workflow_scheme_id reads the live binding, then re-runs."""
    mock = respx.mock
    _stub_switch_flow(mock)
    # Same workflow on both schemes so the lockout guard can run and pass.
    mock.get(f"{CLOUD_ROOT}/workflowscheme/20000").mock(
        return_value=httpx.Response(
            200,
            json={"id": 20000, "name": "Old", "defaultWorkflow": "Tracker Workflow", "issueTypeMappings": {}},
        )
    )

    async def upgrade() -> None:
        await op.set_project_workflow_scheme(
            project_alias="TRK",
            scheme_alias="tracker_wfs",
            live=True,
            status_mappings={"Legacy Status": "Done"},
        )

    def _seed(state: StateFile) -> None:
        state.projects["TRK"] = ProjectMapping(id="10010", key="TRK", workflow_scheme_id="")
        state.workflow_schemes["tracker_wfs"] = WorkflowSchemeMapping(
            id="10000",
            workflows={"tracker_flow": "wf-uuid-1"},
            default_workflow="tracker_flow",
        )
        state.workflows["tracker_flow"] = WorkflowMapping(
            id="wf-uuid-1",
            name="Tracker Workflow",
            status_ids={"Open": "10001", "Done": "10003"},
        )

    graph = _one(upgrade)
    log = await _record_log(graph, tmp_path, _seed)
    n = call_index(log, method="GET", path_contains="/workflowscheme/project")
    engine = _engine()
    try:
        state, path = _fresh_state(tmp_path)
        _seed(state)
        state.save(path)
        resumed = await upgrade_failing_nth_then_rerun(engine, state, graph, path, n)
    finally:
        await engine.close()
    assert resumed.projects["TRK"].workflow_scheme_id == "10000"
    assert resumed.revision == "r1"


@pytest.mark.asyncio
@respx.mock
async def test_item_18_workflow_scheme_adopt_records_live_mappings(tmp_path):
    """Item 18: adopt records the live scheme mappings, not the unwritten declaration."""
    create = respx.post(f"{CLOUD_ROOT}/workflowscheme").mock(
        return_value=httpx.Response(201, json={"id": 10000, "name": "Tracker WFS"})
    )
    respx.get(f"{CLOUD_ROOT}/workflowscheme").mock(
        return_value=httpx.Response(200, json=paginated([{"id": 10000, "name": "Tracker WFS"}]))
    )
    respx.get(f"{CLOUD_ROOT}/workflowscheme/10000").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": 10000,
                "name": "Tracker WFS",
                "defaultWorkflow": "Tracker Workflow",
                "issueTypeMappings": {"10001": "Tracker Workflow"},
            },
        )
    )

    async def upgrade() -> None:
        await op.create_workflow_scheme(
            alias="tracker_wfs",
            name="Tracker WFS",
            default_workflow="tracker_flow",
            mappings=[{"issuetype": "bug", "workflow": "tracker_flow"}],
        )

    def _seed(state: StateFile) -> None:
        state.workflows["tracker_flow"] = WorkflowMapping(id="wf-uuid-1", name="Tracker Workflow")
        state.issuetypes["bug"] = SimpleMapping(id="10001")

    graph = _one(upgrade)
    log = await _record_log(graph, tmp_path, _seed)
    n = call_index(log, method="POST", path_contains="/workflowscheme")
    engine = _engine()
    try:
        state, path = _fresh_state(tmp_path)
        _seed(state)
        state.save(path)
        resumed = await upgrade_failing_nth_then_rerun(engine, state, graph, path, n)
        creates = create.call_count
    finally:
        await engine.close()
    scheme = resumed.workflow_schemes["tracker_wfs"]
    assert scheme.id == "10000"
    assert scheme.mappings == {"bug": "tracker_flow"}
    assert scheme.default_workflow == "tracker_flow"
    assert resumed.revision == "r1"
    assert creates == 2  # count run + failed run; resume adopts


@pytest.mark.asyncio
@respx.mock
async def test_item_19_generator_scope_survives_failed_create_and_rerun(tmp_path):
    """Item 19: generator scope_projects stay project-scoped across a failed run."""
    mock = respx.mock
    _stub_automation(mock)
    mock.get(url__regex=rf"^{AUTOMATION_ROOT}/rule/[^/]+$").mock(return_value=httpx.Response(404, json={}))
    create = mock.post(f"{AUTOMATION_ROOT}/rule").mock(return_value=httpx.Response(201, json={"ruleUuid": "uuid-new"}))
    payload = {
        "name": "TRK notify",
        "trigger": {"component": "TRIGGER", "type": "jira.issue.event.trigger:created", "value": {}},
        "components": [
            {
                "component": "ACTION",
                "type": "jira.issue.comment",
                "value": {"comment": "created", "publicComment": True},
            }
        ],
    }

    async def upgrade() -> None:
        await op.create_automation_rule(
            alias="trk_notify",
            name="TRK notify",
            payload=payload,
            scope_projects=(key for key in ["TRK"]),
            refs=(spec for spec in []),
        )

    graph = _one(upgrade)

    def _seed(state: StateFile) -> None:
        state.projects["TRK"] = ProjectMapping(id="10010", key="TRK")
        state.cloud_id = CLOUD_ID

    log = await _record_log(graph, tmp_path, _seed)
    n = call_index(log, method="POST", path_contains="/rule")
    engine = _engine()
    try:
        state, path = _fresh_state(tmp_path)
        _seed(state)
        state.save(path)
        resumed = await upgrade_failing_nth_then_rerun(engine, state, graph, path, n)
    finally:
        await engine.close()
    mapping = resumed.automation_rules["trk_notify"]
    assert mapping.id == "uuid-new"
    assert mapping.scope_projects == ["TRK"]
    assert resumed.revision == "r1"
    assert create.call_count >= 2
    posted = json.loads(create.calls.last.request.read())["rule"]
    assert posted["ruleScopeARIs"] == [f"ari:cloud:jira:{CLOUD_ID}:project/10010"]


@pytest.mark.asyncio
@respx.mock
async def test_item_20_downgrade_through_merge_reverses_both_parents(tmp_path):
    """Item 20: downgrade through a merge reverses both parents, then re-upgrade."""
    respx.post(f"{CLOUD_ROOT}/screens").mock(
        side_effect=lambda request: httpx.Response(
            201, json={"id": "scr-left" if json.loads(request.read())["name"] == "Left" else "scr-right"}
        )
    )
    respx.delete(f"{CLOUD_ROOT}/screens/scr-left").mock(return_value=httpx.Response(204))
    respx.delete(f"{CLOUD_ROOT}/screens/scr-right").mock(return_value=httpx.Response(204))
    respx.get(f"{CLOUD_ROOT}/screens").mock(
        return_value=httpx.Response(
            200,
            json={
                "values": [{"id": "scr-left", "name": "Left"}, {"id": "scr-right", "name": "Right"}],
                "isLast": True,
                "startAt": 0,
                "maxResults": 2,
            },
        )
    )
    respx.get(url__regex=rf"^{CLOUD_ROOT}/screens/.*/tabs$").mock(return_value=httpx.Response(200, json=[]))

    async def left_up() -> None:
        await op.create_screen(alias="left", name="Left")

    async def left_down() -> None:
        await op.delete_screen(alias="left")

    async def right_up() -> None:
        await op.create_screen(alias="right", name="Right")

    async def right_down() -> None:
        await op.delete_screen(alias="right")

    graph = RevisionGraph.from_migrations(
        [
            Migration("left", None, "left", "left.py", left_up, left_down),
            Migration("right", None, "right", "right.py", right_up, right_down),
            Migration("merge", ("left", "right"), "merge", "merge.py", _noop, _noop),
        ]
    )
    engine = _engine()
    try:
        state, path = _fresh_state(tmp_path)
        await run_upgrade(engine, state, graph, path)
        assert set(state.applied_heads()) == {"merge"}
        resumed = await downgrade_failing_nth_then_rerun(engine, state, graph, path, 1, target=None)
        assert resumed.screens == {}
        assert resumed.applied_heads() == ()
        await run_upgrade(engine, resumed, graph, path)
    finally:
        await engine.close()
    assert set(resumed.screens) == {"left", "right"}
    assert resumed.applied_heads() == ("merge",)
