"""Workflows, workflow schemes, and the transition lockout guard.

Covers the schema declarations, reflection parsing, the diff families
(greenfield create / adoption / declarative update with preservation), emit
rendering, the ops (create/adopt/update, scheme create/associate/switch with
required-mapping discovery, task polling), and the lockout evaluators.
All HTTP is respx-mocked.
"""

from __future__ import annotations

import json
import textwrap
from typing import Any, ClassVar

import httpx
import pytest
import respx

from stint import (
    ConfigurationError,
    IssueType,
    PATAuth,
    Project,
    ProjectRole,
    RegistryError,
    StateFile,
    Status,
    Transition,
    User,
    Workflow,
    WorkflowScheme,
    create_engine,
    op,
    registry,
    validate,
)
from stint.autogen.desired import build_desired_snapshot
from stint.autogen.diff import (
    AdoptWorkflow,
    AdoptWorkflowScheme,
    CreateWorkflow,
    CreateWorkflowScheme,
    DeleteWorkflow,
    SetProjectWorkflowScheme,
    UpdateWorkflow,
    UpdateWorkflowScheme,
    diff,
)
from stint.autogen.emit import _render_one, sort_changes
from stint.dialects.jira import common
from stint.engine import Engine
from stint.lockout import account_can_transition, lost_transitions, restrict_rule_parameters
from stint.migrations.context import MigrationContext, reset_context, set_context
from stint.state.file import PendingCreate, ProjectMapping, WorkflowMapping, WorkflowSchemeMapping
from stint.state.snapshot import (
    ProjectSnapshot,
    ServerInfoSnapshot,
    Snapshot,
    TransitionSnapshot,
    WorkflowSchemeSnapshot,
    WorkflowSnapshot,
    WorkflowStatusSnapshot,
)
from tests._stubs import paginated, stub_project_roles_and_permission_schemes, stub_workflows

BASE = "https://jira.example.com"
CLOUD_ROOT = f"{BASE}/rest/api/3"


# ── Schema declarations ──────────────────────────────────────────────
def _flow(**overrides: Any) -> Workflow:
    open_ = Status("Open", "new")
    prog = Status("In Progress")
    done = Status("Done", "done")
    kwargs: dict[str, Any] = {
        "alias": "tracker_flow",
        "name": "Tracker Workflow",
        "statuses": [open_, prog, done],
        "initial": open_,
        "transitions": [
            Transition("Start", from_=[open_], to=prog),
            Transition("Close", from_=[prog], to=done, restrict_to=[ProjectRole("Administrators")]),
        ],
    }
    kwargs.update(overrides)
    return Workflow(**kwargs)


def test_workflow_registers():
    workflow = _flow()
    assert registry.workflows["tracker_flow"] is workflow
    assert workflow.name == "Tracker Workflow"


def test_workflow_rejects_initial_not_in_statuses():
    with pytest.raises(RegistryError, match="initial status"):
        _flow(initial=Status("Ghost"))


def test_workflow_status_properties_validation():
    """Properties are workflow-scoped (per status node), string-valued,
    and must name declared statuses."""
    workflow = _flow(status_properties={"Open": {"jira.issue.editable": "false"}})
    assert workflow.status_properties == {"Open": {"jira.issue.editable": "false"}}
    with pytest.raises(RegistryError, match="not a declared status"):
        _flow(status_properties={"Ghost": {"jira.issue.editable": "false"}})
    with pytest.raises(RegistryError, match="must be a string"):
        _flow(status_properties={"Open": {"jira.issue.editable": False}})
    with pytest.raises(RegistryError, match="empty property key"):
        _flow(status_properties={"Open": {"  ": "false"}})


def test_workflow_rejects_undeclared_transition_statuses():
    with pytest.raises(RegistryError, match="target status"):
        _flow(transitions=[Transition("Close", from_=[Status("In Progress")], to=Status("Nowhere"))])
    with pytest.raises(RegistryError, match="source status"):
        _flow(transitions=[Transition("Close", from_=[Status("Nowhere")], to=Status("Done", "done"))])


def test_workflow_rejects_duplicate_names():
    open_ = Status("Open", "new")
    prog = Status("In Progress")
    with pytest.raises(RegistryError, match="duplicate status names"):
        _flow(statuses=[open_, Status("Open")])
    with pytest.raises(RegistryError, match="duplicate transition names"):
        _flow(transitions=[Transition("Go", from_=[open_], to=prog), Transition("Go", from_=[prog], to=open_)])


def test_status_rejects_unknown_category():
    with pytest.raises(RegistryError, match="unknown category"):
        Status("Weird", category="limbo")


def test_workflow_scheme_registers_and_validates():
    scheme = WorkflowScheme(alias="tracker_wfs", name="Tracker WFS", default=_flow())
    assert registry.workflow_schemes["tracker_wfs"] is scheme
    with pytest.raises(RegistryError, match="default workflow is required"):
        WorkflowScheme(alias="bad", default=None)  # the None is caught by __post_init__
    with pytest.raises(RegistryError, match="must be a Workflow"):
        WorkflowScheme(alias="bad2", default=_flow(), mappings={"ticket": "not-a-workflow"})  # ty: ignore[invalid-argument-type]


def test_project_rejects_unknown_mapping_key():
    class Bug(IssueType):
        __alias__ = "bug"

    bad = WorkflowScheme(alias="wfs_bad", default=_flow(), mappings={"ghost": _flow(alias="ghost_flow")})
    with pytest.raises(ConfigurationError, match="not one of the project's declared issuetype aliases"):

        class Bad(Project):
            __key__ = "BAD"
            __issuetypes__: ClassVar[list] = [Bug]
            __workflow_scheme__ = bad


def test_validate_flags_undeclared_project_role_restrict():
    class Bug(IssueType):
        __alias__ = "bug"

    class Tracked(Project):
        __key__ = "TRK"
        __issuetypes__: ClassVar[list] = [Bug]
        __roles__: ClassVar[dict[str, list[Any]] | None] = {"Administrators": [User("svc@example.com")]}
        __workflow_scheme__ = WorkflowScheme(
            alias="wfs",
            default=_flow(
                transitions=[
                    Transition(
                        "Close",
                        from_=[Status("In Progress")],
                        to=Status("Done", "done"),
                        restrict_to=[ProjectRole("TypoRole")],
                    )
                ]
            ),
        )

    problems = validate()
    assert any("TypoRole" in p and "ProjectRole" in p for p in problems)


# ── Reflection parsing ───────────────────────────────────────────────
def _search_payload() -> dict[str, Any]:
    return {
        "values": [
            {
                "id": "c5ef565c-1b1e-427e-bc3b-e677b0dc027c",
                "name": "Tracker Workflow",
                "description": "",
                "scope": {"type": "GLOBAL"},
                "version": {"id": "v-1", "versionNumber": 3},
                "statuses": [
                    {"statusReference": "10001", "deprecated": False},
                    {"statusReference": "10002", "deprecated": False},
                ],
                "transitions": [
                    {
                        "id": "1",
                        "name": "Create",
                        "type": "INITIAL",
                        "toStatusReference": "10001",
                        "links": [],
                    },
                    {
                        "id": "31",
                        "name": "Done",
                        "type": "DIRECTED",
                        "toStatusReference": "10002",
                        "links": [{"fromStatusReference": "10001"}],
                        "conditions": {
                            "operation": "ALL",
                            "conditions": [
                                {
                                    "ruleKey": "system:restrict-issue-transition",
                                    "parameters": {"permissionKeys": "ADMINISTER_PROJECTS"},
                                }
                            ],
                        },
                        "validators": [{"ruleKey": "system:validate-field-value", "parameters": {}}],
                        "actions": [{"ruleKey": "system:update-field", "parameters": {}}],
                    },
                ],
            }
        ],
        "statuses": [
            {"id": "10001", "name": "Open", "statusCategory": "TODO", "scope": {"type": "GLOBAL"}},
            {"id": "10002", "name": "Done", "statusCategory": "DONE", "scope": {"type": "GLOBAL"}},
        ],
        "isLast": True,
    }


def test_parse_workflow_resolves_references_and_rules():
    payload = _search_payload()
    statuses = common.parse_workflow_status_map(payload["statuses"])
    workflow = common.parse_workflow(payload["values"][0], statuses)
    assert workflow.id == "c5ef565c-1b1e-427e-bc3b-e677b0dc027c"
    assert [s.name for s in workflow.statuses] == ["Open", "Done"]
    assert workflow.version_id == "v-1"
    assert workflow.version_number == 3
    initial, done_transition = workflow.transitions[0], workflow.transitions[1]
    assert initial.is_initial
    assert initial.to_status == "Open"
    assert done_transition.from_statuses == ("Open",)
    assert done_transition.to_status == "Done"
    assert restrict_rule_parameters(done_transition.conditions) == {"permissionKeys": "ADMINISTER_PROJECTS"}
    assert done_transition.validators[0].raw["ruleKey"] == "system:validate-field-value"
    assert done_transition.postfunctions[0].raw["ruleKey"] == "system:update-field"


def test_parse_workflow_captures_status_properties():
    """Status properties live on the workflow's status NODES (the same
    status in another workflow carries its own); empty maps stay absent."""
    payload = _search_payload()
    payload["values"][0]["statuses"][0]["properties"] = {"jira.issue.editable": "false"}
    statuses = common.parse_workflow_status_map(payload["statuses"])
    workflow = common.parse_workflow(payload["values"][0], statuses)
    assert workflow.status_properties == {"Open": {"jira.issue.editable": "false"}}
    # No properties anywhere: the map is empty.
    workflow_bare = common.parse_workflow(_search_payload()["values"][0], statuses)
    assert workflow_bare.status_properties == {}


def test_parse_workflow_scheme_classic_shape():
    scheme = common.parse_workflow_scheme(
        {
            "id": 10000,
            "name": "Tracker WFS",
            "description": "",
            "defaultWorkflow": "Tracker Workflow",
            "issueTypeMappings": {"10001": "Tracker Workflow"},
        }
    )
    assert scheme.id == "10000"
    assert scheme.default_workflow == "Tracker Workflow"
    assert scheme.mappings == {"10001": "Tracker Workflow"}


# ── Desired snapshot ─────────────────────────────────────────────────
def _schema(**flow_overrides: Any) -> tuple[type[Project], Workflow, WorkflowScheme]:
    workflow = _flow(**flow_overrides)
    scheme = WorkflowScheme(alias="tracker_wfs", name="Tracker WFS", default=workflow)

    class Bug(IssueType):
        __alias__ = "bug"

    class Tracked(Project):
        __key__ = "TRK"
        __issuetypes__: ClassVar[list] = [Bug]
        __workflow_scheme__ = scheme

    return Tracked, workflow, scheme


def test_desired_snapshot_carries_workflows_and_scheme():
    _project_cls, _workflow, _scheme = _schema()
    desired = build_desired_snapshot()
    flow = desired.workflows["tracker_flow"]
    assert flow.name == "Tracker Workflow"
    assert flow.initial == "Open"
    assert [s.name for s in flow.statuses] == ["Open", "In Progress", "Done"]
    close = flow.transitions[1]
    assert close.to_status == "Done"
    assert close.restrict_to[0].holder_type == "projectRole"
    assert close.restrict_to[0].holder_parameter == "Administrators"
    scheme = desired.workflow_schemes["tracker_wfs"]
    assert scheme.default == "tracker_flow"
    assert desired.projects["TRK"].workflow_scheme == "tracker_wfs"


# ── Diff ─────────────────────────────────────────────────────────────
def _snapshot() -> Snapshot:
    snap = Snapshot(server_info=ServerInfoSnapshot(deployment_type="Cloud", version="1", base_url=BASE))
    snap.projects["TRK"] = ProjectSnapshot(id="10010", key="TRK", name="TRK", style="classic")
    return snap


def _state() -> StateFile:
    state = StateFile(env="dev", jira_url=BASE)
    state.projects["TRK"] = ProjectMapping(id="10010", key="TRK")
    return state


def test_diff_greenfield_emits_create_family():
    _project_cls, _workflow, _scheme = _schema()
    state = _state()
    del state.projects["TRK"]  # the project is created by this same migration
    result = diff(desired=build_desired_snapshot(), snapshot=_snapshot(), state=state)
    changes = sort_changes(result.changes)
    kinds = [type(c).__name__ for c in changes]
    assert kinds.index("CreateWorkflow") < kinds.index("CreateWorkflowScheme")
    assert kinds.index("CreateWorkflowScheme") < kinds.index("SetProjectWorkflowScheme")
    create = next(c for c in changes if isinstance(c, CreateWorkflow))
    assert create.name == "Tracker Workflow"
    assert create.initial == "Open"
    bind = next(c for c in changes if isinstance(c, SetProjectWorkflowScheme))
    assert bind.live is False  # project created in the same migration
    assert not result.warnings


def test_diff_adopts_existing_workflow_and_scheme_by_name():
    _project_cls, _workflow, _scheme = _schema()
    snap = _snapshot()
    payload = _search_payload()
    statuses = common.parse_workflow_status_map(payload["statuses"])
    snap.workflows["Tracker Workflow"] = common.parse_workflow(payload["values"][0], statuses)
    snap.workflow_schemes["10000"] = WorkflowSchemeSnapshot(
        id="10000", name="Tracker WFS", default_workflow="Tracker Workflow"
    )
    state = _state()
    result = diff(desired=build_desired_snapshot(), snapshot=snap, state=state)
    changes = result.changes
    assert any(isinstance(c, AdoptWorkflow) for c in changes)
    assert any(isinstance(c, AdoptWorkflowScheme) for c in changes)
    assert not any(isinstance(c, (CreateWorkflow, CreateWorkflowScheme)) for c in changes)


def test_diff_update_carries_declared_and_preserves_live():
    _project_cls, _workflow, _scheme = _schema()
    snap = _snapshot()
    payload = _search_payload()
    statuses = common.parse_workflow_status_map(payload["statuses"])
    live = common.parse_workflow(payload["values"][0], statuses)
    snap.workflows[live.name] = live
    state = _state()
    state.projects["TRK"] = ProjectMapping(id="10010", key="TRK")
    state.workflows["tracker_flow"] = WorkflowMapping(
        id=live.id, name=live.name, version_id=live.version_id, version_number=live.version_number
    )
    state.workflow_schemes["tracker_wfs"] = WorkflowSchemeMapping(id="10000")
    result = diff(desired=build_desired_snapshot(), snapshot=snap, state=state)
    update = next((c for c in result.changes if isinstance(c, UpdateWorkflow)), None)
    assert update is not None  # declared Close/Start/Create not all on live
    assert any(t.name == "Close" for t in update.transitions)
    assert update.version_id == "v-1"


def _matching_live_workflow(*, close_conditions: dict[str, Any] | None) -> WorkflowSnapshot:
    """Live workflow whose statuses and transitions match ``_flow``."""
    return WorkflowSnapshot(
        id="wf-uuid-1",
        name="Tracker Workflow",
        version_id="v-1",
        version_number=3,
        statuses=(
            WorkflowStatusSnapshot(id="10001", name="Open", category="new"),
            WorkflowStatusSnapshot(id="10002", name="In Progress", category="indeterminate"),
            WorkflowStatusSnapshot(id="10003", name="Done", category="done"),
        ),
        transitions=(
            TransitionSnapshot(id="1", name="Create", to_status="Open", is_initial=True),
            TransitionSnapshot(id="2", name="Start", from_statuses=("Open",), to_status="In Progress"),
            TransitionSnapshot(
                id="3",
                name="Close",
                from_statuses=("In Progress",),
                to_status="Done",
                conditions=close_conditions,
            ),
        ),
    )


def _managed_workflow_state(live: WorkflowSnapshot) -> StateFile:
    state = _state()
    state.workflows["tracker_flow"] = WorkflowMapping(
        id=live.id, name=live.name, version_id=live.version_id, version_number=live.version_number
    )
    state.workflow_schemes["tracker_wfs"] = WorkflowSchemeMapping(id="10000", default_workflow="tracker_flow")
    return state


def _role_restrict(role_id: str) -> dict[str, Any]:
    return {
        "operation": "ALL",
        "conditions": [
            {"ruleKey": "system:restrict-issue-transition", "parameters": {"roleIds": role_id}},
        ],
    }


def test_diff_matching_role_restrict_is_not_drift():
    """A declared projectRole restrict must compare against the live roleIds.
    The holder type is ``projectRole``; a case-sensitive miss treated the
    transition as unrestricted and either hid drift or rewrote every run."""
    _schema()
    live = _matching_live_workflow(close_conditions=_role_restrict("10360"))
    snap = _snapshot()
    snap.workflows[live.name] = live
    snap.project_roles["Administrators"] = "10360"
    snap.workflow_schemes["10000"] = WorkflowSchemeSnapshot(
        id="10000", name="Tracker WFS", default_workflow="Tracker Workflow"
    )
    result = diff(desired=build_desired_snapshot(), snapshot=snap, state=_managed_workflow_state(live))
    assert not any(isinstance(c, UpdateWorkflow) for c in result.changes)
    assert not any("restrict" in w for w in result.warnings)


def test_diff_missing_role_restrict_emits_update():
    _schema()
    live = _matching_live_workflow(close_conditions=None)
    snap = _snapshot()
    snap.workflows[live.name] = live
    snap.project_roles["Administrators"] = "10360"
    snap.workflow_schemes["10000"] = WorkflowSchemeSnapshot(
        id="10000", name="Tracker WFS", default_workflow="Tracker Workflow"
    )
    result = diff(desired=build_desired_snapshot(), snapshot=snap, state=_managed_workflow_state(live))
    update = next(c for c in result.changes if isinstance(c, UpdateWorkflow))
    close = next(t for t in update.transitions if t.name == "Close")
    assert close.restrict_to == (("projectRole", "Administrators"),)


def test_diff_role_restrict_matches_case_insensitive_role_name():
    _schema()
    live = _matching_live_workflow(close_conditions=_role_restrict("10360"))
    snap = _snapshot()
    snap.workflows[live.name] = live
    snap.project_roles["administrators"] = "10360"
    snap.workflow_schemes["10000"] = WorkflowSchemeSnapshot(
        id="10000", name="Tracker WFS", default_workflow="Tracker Workflow"
    )
    result = diff(desired=build_desired_snapshot(), snapshot=snap, state=_managed_workflow_state(live))
    assert not any(isinstance(c, UpdateWorkflow) for c in result.changes)


def test_diff_workflow_rename_is_detected():
    """A managed workflow is identified by id. A live name that no longer
    matches the declaration is drift, even when statuses and transitions
    still match."""
    _schema()
    live = _matching_live_workflow(close_conditions=_role_restrict("10360"))
    renamed = WorkflowSnapshot(
        id=live.id,
        name="Renamed Tracker Workflow",
        version_id=live.version_id,
        version_number=live.version_number,
        statuses=live.statuses,
        transitions=live.transitions,
    )
    snap = _snapshot()
    snap.workflows[renamed.name] = renamed
    snap.project_roles["Administrators"] = "10360"
    snap.workflow_schemes["10000"] = WorkflowSchemeSnapshot(
        id="10000", name="Tracker WFS", default_workflow="Renamed Tracker Workflow"
    )
    result = diff(desired=build_desired_snapshot(), snapshot=snap, state=_managed_workflow_state(live))
    assert any("Renamed Tracker Workflow" in w and "Tracker Workflow" in w for w in result.warnings)
    assert not any(isinstance(c, UpdateWorkflow) for c in result.changes)


def test_diff_workflow_rename_prefers_recorded_id_over_declared_name():
    """After a rename, another workflow can occupy the declared name. Diff
    must keep following the recorded id."""
    _schema()
    live = _matching_live_workflow(close_conditions=_role_restrict("10360"))
    renamed = WorkflowSnapshot(
        id=live.id,
        name="Renamed Tracker Workflow",
        version_id=live.version_id,
        version_number=live.version_number,
        statuses=live.statuses,
        transitions=live.transitions,
    )
    impostor = WorkflowSnapshot(
        id="wf-other",
        name="Tracker Workflow",
        statuses=(WorkflowStatusSnapshot(id="9", name="Open", category="new"),),
        transitions=(TransitionSnapshot(id="0", name="Create", to_status="Open", is_initial=True),),
    )
    snap = _snapshot()
    snap.workflows[renamed.name] = renamed
    snap.workflows[impostor.name] = impostor
    snap.project_roles["Administrators"] = "10360"
    snap.workflow_schemes["10000"] = WorkflowSchemeSnapshot(
        id="10000", name="Tracker WFS", default_workflow="Renamed Tracker Workflow"
    )
    result = diff(desired=build_desired_snapshot(), snapshot=snap, state=_managed_workflow_state(live))
    assert any("Renamed Tracker Workflow" in w for w in result.warnings)
    assert not any(isinstance(c, UpdateWorkflow) for c in result.changes)


def test_diff_workflow_falls_back_to_declared_name_when_recorded_id_is_gone():
    _schema()
    live = _matching_live_workflow(close_conditions=_role_restrict("10360"))
    snap = _snapshot()
    snap.workflows[live.name] = live
    snap.project_roles["Administrators"] = "10360"
    snap.workflow_schemes["10000"] = WorkflowSchemeSnapshot(
        id="10000", name="Tracker WFS", default_workflow="Tracker Workflow"
    )
    state = _managed_workflow_state(live)
    state.workflows["tracker_flow"] = WorkflowMapping(id="wf-missing", name=live.name)
    result = diff(desired=build_desired_snapshot(), snapshot=snap, state=state)
    assert not any("out-of-band delete" in w for w in result.warnings)
    assert not any("name is" in w for w in result.warnings)


def test_diff_workflow_status_category_drift_emits_update():
    _schema()
    live = _matching_live_workflow(close_conditions=_role_restrict("10360"))
    drifted = WorkflowSnapshot(
        id=live.id,
        name=live.name,
        version_id=live.version_id,
        version_number=live.version_number,
        statuses=(
            WorkflowStatusSnapshot(id="10001", name="Open", category="done"),
            WorkflowStatusSnapshot(id="10002", name="In Progress", category="indeterminate"),
            WorkflowStatusSnapshot(id="10003", name="Done", category="done"),
        ),
        transitions=live.transitions,
    )
    snap = _snapshot()
    snap.workflows[drifted.name] = drifted
    snap.project_roles["Administrators"] = "10360"
    snap.workflow_schemes["10000"] = WorkflowSchemeSnapshot(
        id="10000", name="Tracker WFS", default_workflow="Tracker Workflow"
    )
    result = diff(desired=build_desired_snapshot(), snapshot=snap, state=_managed_workflow_state(drifted))
    assert any(isinstance(c, UpdateWorkflow) for c in result.changes)


def test_diff_workflow_initial_status_drift_emits_update():
    _schema()
    live = _matching_live_workflow(close_conditions=_role_restrict("10360"))
    drifted = WorkflowSnapshot(
        id=live.id,
        name=live.name,
        version_id=live.version_id,
        version_number=live.version_number,
        statuses=live.statuses,
        transitions=(
            TransitionSnapshot(id="1", name="Create", to_status="In Progress", is_initial=True),
            TransitionSnapshot(id="2", name="Start", from_statuses=("Open",), to_status="In Progress"),
            TransitionSnapshot(
                id="3",
                name="Close",
                from_statuses=("In Progress",),
                to_status="Done",
                conditions=_role_restrict("10360"),
            ),
        ),
    )
    snap = _snapshot()
    snap.workflows[drifted.name] = drifted
    snap.project_roles["Administrators"] = "10360"
    snap.workflow_schemes["10000"] = WorkflowSchemeSnapshot(
        id="10000", name="Tracker WFS", default_workflow="Tracker Workflow"
    )
    result = diff(desired=build_desired_snapshot(), snapshot=snap, state=_managed_workflow_state(drifted))
    update = next(c for c in result.changes if isinstance(c, UpdateWorkflow))
    assert update.initial == "Open"


def test_diff_workflow_scheme_default_compares_names_not_aliases():
    """Reflection stores the default as a workflow name. An in-sync scheme
    whose alias differs from that name must not emit an update."""
    _schema()
    live = _matching_live_workflow(close_conditions=_role_restrict("10360"))
    snap = _snapshot()
    snap.workflows[live.name] = live
    snap.project_roles["Administrators"] = "10360"
    snap.workflow_schemes["10000"] = WorkflowSchemeSnapshot(
        id="10000", name="Tracker WFS", default_workflow="Tracker Workflow"
    )
    result = diff(desired=build_desired_snapshot(), snapshot=snap, state=_managed_workflow_state(live))
    assert not any(isinstance(c, UpdateWorkflowScheme) for c in result.changes)

    snap.workflow_schemes["10000"] = WorkflowSchemeSnapshot(
        id="10000", name="Tracker WFS", default_workflow="Some Other Workflow"
    )
    result = diff(desired=build_desired_snapshot(), snapshot=snap, state=_managed_workflow_state(live))
    update = next(c for c in result.changes if isinstance(c, UpdateWorkflowScheme))
    assert update.default_workflow == "tracker_flow"


def test_diff_orphan_deletes_behind_allow_delete():
    _project_cls, _workflow, _scheme = _schema()
    state = _state()
    state.workflows["orphan_flow"] = WorkflowMapping(id="dead-beef", name="Orphan")
    state.workflow_schemes["orphan_wfs"] = WorkflowSchemeMapping(id="20000")
    result = diff(desired=build_desired_snapshot(), snapshot=_snapshot(), state=state, allow_delete=False)
    assert not any(isinstance(c, (DeleteWorkflow,)) for c in result.changes)
    assert any("orphan_flow" in w for w in result.warnings)
    result = diff(desired=build_desired_snapshot(), snapshot=_snapshot(), state=state, allow_delete=True)
    assert any(isinstance(c, DeleteWorkflow) for c in result.changes)


def test_desired_and_diff_carry_status_properties():
    """Declared status properties ride the desired record and the emitted
    changes, sparse (only statuses the schema declares properties for)."""
    _schema(status_properties={"Open": {"jira.issue.editable": "false"}})
    desired = build_desired_snapshot()
    (status,) = [s for s in desired.workflows["tracker_flow"].statuses if s.name == "Open"]
    assert status.properties == (("jira.issue.editable", "false"),)
    # No drift against an empty live workflow: greenfield create carries them.
    state = _state()
    result = diff(desired=desired, snapshot=_snapshot(), state=state)
    create = next(c for c in result.changes if isinstance(c, CreateWorkflow))
    assert create.status_properties == (("Open", (("jira.issue.editable", "false"),)),)


def _live_workflow_snapshot(properties: dict[str, dict[str, str]] | None = None) -> WorkflowSnapshot:
    """A reflected form of the declared tracker workflow (all declared
    statuses/transitions present, restrict provably equal), with the
    given status properties."""
    from stint.state.snapshot import (
        TransitionSnapshot,
        WorkflowSnapshot,
        WorkflowStatusSnapshot,
    )

    return WorkflowSnapshot(
        id="c5ef565c-1b1e-427e-bc3b-e677b0dc027c",
        name="Tracker Workflow",
        version_id="v-1",
        version_number=3,
        statuses=(
            WorkflowStatusSnapshot(id="10001", name="Open", category="new"),
            WorkflowStatusSnapshot(id="10002", name="In Progress", category="indeterminate"),
            WorkflowStatusSnapshot(id="10003", name="Done", category="done"),
        ),
        transitions=(
            TransitionSnapshot(id="1", name="Create", from_statuses=(), to_status="Open", is_initial=True, raw={}),
            TransitionSnapshot(id="11", name="Start", from_statuses=("Open",), to_status="In Progress", raw={}),
            TransitionSnapshot(
                id="31",
                name="Close",
                from_statuses=("In Progress",),
                to_status="Done",
                conditions={
                    "operation": "ALL",
                    "conditions": [{"ruleKey": "system:restrict-issue-transition", "parameters": {"roleIds": "10360"}}],
                },
                raw={
                    "conditions": {
                        "operation": "ALL",
                        "conditions": [
                            {"ruleKey": "system:restrict-issue-transition", "parameters": {"roleIds": "10360"}}
                        ],
                    }
                },
            ),
        ),
        status_properties=properties or {},
    )


def _adopted_state(live: WorkflowSnapshot) -> StateFile:
    state = _state()
    state.workflows["tracker_flow"] = WorkflowMapping(
        id=live.id, name=live.name, version_id=live.version_id, version_number=live.version_number
    )
    state.workflow_schemes["tracker_wfs"] = WorkflowSchemeMapping(id="10000")
    return state


def test_diff_flags_status_property_drift():
    """Live properties that differ from declared (different values, or
    properties where the schema declares none) emit an UpdateWorkflow
    carrying the declared maps; exact match emits none."""
    _project_cls, _workflow, _scheme = _schema(status_properties={"Open": {"jira.issue.editable": "false"}})
    snap = _snapshot()
    snap.project_roles["Administrators"] = "10360"  # role name resolvable for the restrict comparison

    # Different value on a declared status → update.
    live = _live_workflow_snapshot({"Open": {"jira.issue.editable": "true"}})
    snap.workflows[live.name] = live
    result = diff(desired=build_desired_snapshot(), snapshot=snap, state=_adopted_state(live))
    update = next(c for c in result.changes if isinstance(c, UpdateWorkflow))
    assert update.status_properties == (("Open", (("jira.issue.editable", "false"),)),)

    # Properties where the schema declares none → update (removal).
    live = _live_workflow_snapshot({"In Progress": {"legacy": "x"}})
    snap.workflows[live.name] = live
    result = diff(desired=build_desired_snapshot(), snapshot=snap, state=_adopted_state(live))
    update = next(c for c in result.changes if isinstance(c, UpdateWorkflow))
    assert update.status_properties == (("Open", (("jira.issue.editable", "false"),)),)

    # Exact match → no workflow update emitted.
    live = _live_workflow_snapshot({"Open": {"jira.issue.editable": "false"}})
    snap.workflows[live.name] = live
    result = diff(desired=build_desired_snapshot(), snapshot=snap, state=_adopted_state(live))
    assert not any(isinstance(c, UpdateWorkflow) for c in result.changes)


# ── Emit ─────────────────────────────────────────────────────────────
def test_render_create_workflow_roundtrips_through_compile():
    _project_cls, _workflow, _scheme = _schema()
    result = diff(desired=build_desired_snapshot(), snapshot=_snapshot(), state=_state())
    workflow_changes = [
        c for c in result.changes if isinstance(c, (CreateWorkflow, CreateWorkflowScheme, SetProjectWorkflowScheme))
    ]
    rendered = "\n".join(_render_one(c) for c in workflow_changes)
    compile(textwrap.dedent(f"async def upgrade():\n{rendered}"), "<migration>", "exec")
    assert "op.create_workflow(" in rendered
    assert "op.create_workflow_scheme(" in rendered
    assert "op.set_project_workflow_scheme(" in rendered


def test_render_create_workflow_with_properties_roundtrips():
    _schema(status_properties={"Open": {"jira.issue.editable": "false"}})
    result = diff(desired=build_desired_snapshot(), snapshot=_snapshot(), state=_state())
    create = next(c for c in result.changes if isinstance(c, CreateWorkflow))
    rendered = _render_one(create)
    compile(textwrap.dedent(f"async def upgrade():\n{rendered}"), "<migration>", "exec")
    assert "properties={'jira.issue.editable': 'false'}" in rendered


# ── Ops ──────────────────────────────────────────────────────────────
def _engine() -> Engine:
    return create_engine(f"jira_cloud+{BASE}", auth=PATAuth("tok"))


async def _run_in_ctx(engine: Engine, state: StateFile, body: Any) -> Any:
    ctx = MigrationContext(engine=engine, state=state, direction="upgrade")
    token = set_context(ctx)
    try:
        return await body()
    finally:
        reset_context(token)


def _stub_restrict_facts(mock: respx.MockRouter) -> None:
    """Endpoints the restrict-holder resolution and guards read."""
    stub_workflows(mock, CLOUD_ROOT)
    mock.get(f"{CLOUD_ROOT}/myself").mock(return_value=httpx.Response(200, json={"accountId": "acct-svc"}))
    mock.get(f"{CLOUD_ROOT}/user").mock(
        return_value=httpx.Response(200, json={"groups": {"size": 1, "items": [{"name": "jira-users"}]}})
    )
    mock.get(f"{CLOUD_ROOT}/role").mock(
        return_value=httpx.Response(200, json=paginated([{"id": "10360", "name": "Administrators"}]))
    )
    mock.get(f"{CLOUD_ROOT}/group/bulk").mock(
        return_value=httpx.Response(200, json={"values": [{"groupId": "g-ops", "name": "ops"}], "isLast": True})
    )
    mock.get(f"{CLOUD_ROOT}/statuses/byNames").mock(return_value=httpx.Response(200, json=[]))


def _status_reference_for(name: str) -> str:
    """The deterministic UUID reference the ops now mint per status name."""
    from stint.migrations.op import _status_reference

    return _status_reference(name)


_CREATE_RESPONSE = {
    "statuses": [
        {"id": "10001", "name": "Open", "statusCategory": "TODO", "statusReference": _status_reference_for("Open")},
        {
            "id": "10002",
            "name": "In Progress",
            "statusCategory": "IN_PROGRESS",
            "statusReference": _status_reference_for("In Progress"),
        },
        {"id": "10003", "name": "Done", "statusCategory": "DONE", "statusReference": _status_reference_for("Done")},
    ],
    "workflows": [
        {
            "id": "wf-uuid-1",
            "name": "Tracker Workflow",
            "version": {"id": "ver-1", "versionNumber": 0},
        }
    ],
}


@pytest.mark.asyncio
@respx.mock
async def test_create_workflow_builds_payload_and_records_state():
    mock = respx.mock
    _stub_restrict_facts(mock)
    create_route = mock.post(f"{CLOUD_ROOT}/workflows/create").mock(
        return_value=httpx.Response(200, json=_CREATE_RESPONSE)
    )
    engine = _engine()
    state = _state()

    async with engine:
        await _run_in_ctx(
            engine,
            state,
            lambda: op.create_workflow(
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
                    {
                        "name": "Close",
                        "from_": ["In Progress"],
                        "to": "Done",
                        "restrict_to": [{"holder_type": "projectRole", "holder_parameter": "Administrators"}],
                    },
                ],
            ),
        )

    body = create_route.calls.last.request.read()
    import json as _json

    payload = _json.loads(body)
    assert payload["scope"] == {"type": "GLOBAL"}
    (wf,) = payload["workflows"]
    assert wf["name"] == "Tracker Workflow"
    references = {s["name"]: s["statusReference"] for s in payload["statuses"]}
    (create_transition,) = [t for t in wf["transitions"] if t["type"] == "INITIAL"]
    assert create_transition["name"] == "Create"
    assert create_transition["id"] == "1"
    assert create_transition["toStatusReference"] == references["Open"]
    assert all(isinstance(t.get("id"), str) and t["id"] for t in wf["transitions"])
    assert len({t["id"] for t in wf["transitions"]}) == len(wf["transitions"])
    assert all(node.get("properties") == {} or node.get("properties") for node in wf["statuses"])
    (close,) = [t for t in wf["transitions"] if t["name"] == "Close"]
    assert close["type"] == "DIRECTED"
    assert close["links"] == [{"fromStatusReference": references["In Progress"]}]
    assert close["conditions"]["operation"] == "ANY"
    assert close["conditions"]["conditions"] == [
        {"ruleKey": "system:restrict-issue-transition", "parameters": {"roleIds": "10360"}}
    ]
    mapping = state.workflows["tracker_flow"]
    assert mapping.id == "wf-uuid-1"
    assert mapping.version_id == "ver-1"
    assert mapping.status_ids == {"Open": "10001", "In Progress": "10002", "Done": "10003"}


@pytest.mark.asyncio
@respx.mock
async def test_create_workflow_sends_status_properties():
    """Declared status properties ride the workflow's status NODES (the
    StatusLayoutUpdate shape), not the top-level status definitions."""
    mock = respx.mock
    _stub_restrict_facts(mock)
    create_route = mock.post(f"{CLOUD_ROOT}/workflows/create").mock(
        return_value=httpx.Response(200, json=_CREATE_RESPONSE)
    )
    engine = _engine()
    state = _state()

    async with engine:
        await _run_in_ctx(
            engine,
            state,
            lambda: op.create_workflow(
                alias="tracker_flow",
                name="Tracker Workflow",
                statuses=[
                    {"name": "Open", "category": "new", "properties": {"jira.issue.editable": "false"}},
                    {"name": "In Progress", "category": "indeterminate"},
                    {"name": "Done", "category": "done"},
                ],
                initial="Open",
                transitions=[{"name": "Start", "from_": ["Open"], "to": "In Progress"}],
            ),
        )

    import json as _json

    payload = _json.loads(create_route.calls.last.request.read())
    # Top-level status definitions carry no properties (they are
    # tenant-global); the workflow's nodes carry them, keyed by the
    # caller's per-call UUID reference.
    assert all("properties" not in s for s in payload["statuses"])
    (wf,) = payload["workflows"]
    (open_node,) = [s for s in wf["statuses"] if s["statusReference"] == _status_reference_for("Open")]
    assert open_node["properties"] == {"jira.issue.editable": "false"}
    (progress_node,) = [s for s in wf["statuses"] if s["statusReference"] == _status_reference_for("In Progress")]
    assert progress_node["properties"] == {}


@pytest.mark.asyncio
@respx.mock
async def test_update_workflow_declared_properties_and_preserved_ride_along():
    """The declarative update: declared statuses carry their declared
    properties (empty removes drift), and PRESERVED (undeclared) statuses
    ride their live properties so the replace never drops them."""
    mock = respx.mock
    _stub_restrict_facts(mock)
    # The live workflow has all three declared statuses plus an undeclared
    # "Archived" node carrying properties the apply must not drop.
    mock.get(f"{CLOUD_ROOT}/workflows/search").mock(
        return_value=httpx.Response(
            200,
            json={
                "values": [
                    {
                        "id": "wf-uuid-1",
                        "name": "Tracker Workflow",
                        "description": "",
                        "scope": {"type": "GLOBAL"},
                        "version": {"id": "ver-2", "versionNumber": 5},
                        "statuses": [
                            {"statusReference": "10001"},
                            {"statusReference": "10002"},
                            {"statusReference": "10003"},
                            {"statusReference": "10004", "properties": {"jira.issue.editable": "false"}},
                        ],
                        "transitions": [],
                    }
                ],
                "statuses": [
                    {"id": "10001", "name": "Open", "statusCategory": "TODO", "scope": {"type": "GLOBAL"}},
                    {
                        "id": "10002",
                        "name": "In Progress",
                        "statusCategory": "IN_PROGRESS",
                        "scope": {"type": "GLOBAL"},
                    },
                    {"id": "10003", "name": "Done", "statusCategory": "DONE", "scope": {"type": "GLOBAL"}},
                    {"id": "10004", "name": "Archived", "statusCategory": "DONE", "scope": {"type": "GLOBAL"}},
                ],
                "isLast": True,
            },
        )
    )
    update_route = mock.post(f"{CLOUD_ROOT}/workflows/update").mock(
        return_value=httpx.Response(
            200,
            json={
                "statuses": [],
                "workflows": [
                    {"id": "wf-uuid-1", "name": "Tracker Workflow", "version": {"id": "ver-3", "versionNumber": 6}}
                ],
            },
        )
    )
    engine = _engine()
    state = _state()
    state.workflows["tracker_flow"] = WorkflowMapping(
        id="wf-uuid-1", name="Tracker Workflow", status_ids={"Open": "10001"}
    )

    async with engine:
        await _run_in_ctx(
            engine,
            state,
            lambda: op.update_workflow(
                alias="tracker_flow",
                name="Tracker Workflow",
                statuses=[
                    {"name": "Open", "category": "new", "properties": {"jira.issue.editable": "false"}},
                    {"name": "In Progress", "category": "indeterminate"},
                    {"name": "Done", "category": "done"},
                ],
                initial="Open",
                transitions=[{"name": "Start", "from_": ["Open"], "to": "In Progress"}],
                preserve_statuses=["Archived"],
                allow_lockout=True,
            ),
        )

    import json as _json

    payload = _json.loads(update_route.calls.last.request.read())
    (wf,) = payload["workflows"]
    nodes = {s["statusReference"]: s for s in wf["statuses"]}
    # The workflow's nodes carry the caller's UUID references (the
    # numeric ids ride the top-level status definitions' `id` fields).
    open_ref, archived_ref = _status_reference_for("Open"), _status_reference_for("Archived")
    # Declared Open carries its declared properties; the preserved node
    # keeps its live properties; every other declared node sends an empty
    # properties map (declarative removal). StatusLayoutUpdate requires
    # the key. Top-level status definitions never carry properties.
    assert nodes[open_ref]["properties"] == {"jira.issue.editable": "false"}
    assert nodes[archived_ref]["properties"] == {"jira.issue.editable": "false"}
    for ref, node in nodes.items():
        if ref in (open_ref, archived_ref):
            continue
        assert node["properties"] == {}, (ref, node)
    assert all("properties" not in s for s in payload["statuses"])
    assert all(isinstance(t.get("id"), str) and t["id"] for t in wf["transitions"])
    assert len({t["id"] for t in wf["transitions"]}) == len(wf["transitions"])


@pytest.mark.asyncio
@respx.mock
async def test_create_workflow_reuses_existing_statuses():
    mock = respx.mock
    _stub_restrict_facts(mock)
    # byNames resolves Open/Done as existing global statuses.
    mock.get(f"{CLOUD_ROOT}/statuses/byNames").mock(
        return_value=httpx.Response(
            200,
            json=[
                {"id": "9001", "name": "Open", "statusCategory": "TODO"},
                {"id": "9003", "name": "Done", "statusCategory": "DONE"},
            ],
        )
    )
    create_route = mock.post(f"{CLOUD_ROOT}/workflows/create").mock(
        return_value=httpx.Response(
            200,
            json={
                "statuses": [
                    {
                        "id": "10002",
                        "name": "In Progress",
                        "statusCategory": "IN_PROGRESS",
                        "statusReference": "stint-in-progress",
                    },
                    {"id": "9001", "name": "Open", "statusCategory": "TODO", "statusReference": "9001"},
                    {"id": "9003", "name": "Done", "statusCategory": "DONE", "statusReference": "9003"},
                ],
                "workflows": _CREATE_RESPONSE["workflows"],
            },
        )
    )
    engine = _engine()
    state = _state()

    async with engine:
        await _run_in_ctx(
            engine,
            state,
            lambda: op.create_workflow(
                alias="tracker_flow",
                name="Tracker Workflow",
                statuses=[{"name": "Open", "category": "new"}, {"name": "Done", "category": "done"}],
                initial="Open",
                transitions=[{"name": "Done", "from_": ["Open"], "to": "Done"}],
            ),
        )

    import json as _json

    payload = _json.loads(create_route.calls.last.request.read())
    status_by_name = {s["name"]: s for s in payload["statuses"]}
    assert status_by_name["Open"]["id"] == "9001"  # reused, not re-created
    assert "In Progress" not in status_by_name
    assert state.workflows["tracker_flow"].status_ids["Open"] == "9001"
    assert state.workflows["tracker_flow"].status_ids["Done"] == "9003"


@pytest.mark.asyncio
@respx.mock
async def test_create_workflow_adopts_name_collision():
    mock = respx.mock
    _stub_restrict_facts(mock)
    mock.get(f"{CLOUD_ROOT}/workflows/search").mock(
        return_value=httpx.Response(
            200,
            json={
                "values": [{"id": "existing", "name": "Tracker Workflow", "scope": {"type": "GLOBAL"}}],
                "statuses": [],
                "isLast": True,
            },
        )
    )
    engine = _engine()
    state = _state()
    state.pending_creates["workflow:tracker_flow"] = PendingCreate(
        kind="workflow", alias="tracker_flow", name="Tracker Workflow"
    )
    async with engine:
        await _run_in_ctx(
            engine,
            state,
            lambda: op.create_workflow(
                alias="tracker_flow",
                name="Tracker Workflow",
                statuses=[{"name": "Open", "category": "new"}],
                initial="Open",
                transitions=[],
            ),
        )
    assert state.workflows["tracker_flow"].id == "existing"


@pytest.mark.asyncio
@respx.mock
async def test_adopt_workflow_records_without_rewrite():
    mock = respx.mock
    _stub_restrict_facts(mock)
    mock.get(f"{CLOUD_ROOT}/workflows/search").mock(return_value=httpx.Response(200, json=_search_payload()))
    engine = _engine()
    state = _state()
    async with engine:
        await _run_in_ctx(engine, state, lambda: op.adopt_workflow(alias="tracker_flow", name="Tracker Workflow"))
    mapping = state.workflows["tracker_flow"]
    assert mapping.id == "c5ef565c-1b1e-427e-bc3b-e677b0dc027c"
    assert mapping.version_id == "v-1"
    assert mapping.version_number == 3
    assert mapping.status_ids == {"Open": "10001", "Done": "10002"}
    # Nothing was written.
    assert not [c for c in mock.calls if c.request.method == "POST"]


def _stub_scheme_facts(mock: respx.MockRouter, *, project_in_state: bool = True) -> None:
    _stub_restrict_facts(mock)
    stub_project_roles_and_permission_schemes(mock, CLOUD_ROOT)
    mock.get(f"{CLOUD_ROOT}/mypermissions").mock(
        return_value=httpx.Response(
            200,
            json={
                "permissions": {
                    key: {"havePermission": True}
                    for key in ("ADMINISTER_PROJECTS", "BROWSE_PROJECTS", "TRANSITION_ISSUES")
                }
            },
        )
    )
    mock.get(f"{CLOUD_ROOT}/project/10010").mock(
        return_value=httpx.Response(200, json={"id": "10010", "lead": {"accountId": "acct-svc"}})
    )
    mock.get(f"{CLOUD_ROOT}/project/10010/role").mock(
        return_value=httpx.Response(
            200,
            json={
                "Administrators": f"{CLOUD_ROOT}/project/10010/role/10360",
                "Viewers": f"{CLOUD_ROOT}/project/10010/role/10361",
            },
        )
    )
    mock.get(f"{CLOUD_ROOT}/project/10010/role/10360").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "10360",
                "name": "Administrators",
                "actors": [{"id": "a1", "type": "atlassian-user-role-actor", "actorUser": {"accountId": "acct-svc"}}],
            },
        )
    )
    mock.get(f"{CLOUD_ROOT}/project/10010/role/10361").mock(
        return_value=httpx.Response(200, json={"id": "10361", "name": "Viewers", "actors": []})
    )
    mock.post(f"{CLOUD_ROOT}/workflowscheme/update/mappings").mock(
        return_value=httpx.Response(
            200,
            json={
                "statusMappingsByIssueTypes": [
                    {"issueTypeId": "10001", "statusIds": ["1"]},
                ],
                "statuses": [{"id": "1", "name": "Legacy Status", "category": "TODO"}],
            },
        )
    )
    mock.get(f"{CLOUD_ROOT}/statuses/byNames").mock(
        return_value=httpx.Response(200, json=[{"id": "1", "name": "Legacy Status", "statusCategory": "TODO"}])
    )
    if project_in_state:
        mock.put(f"{CLOUD_ROOT}/workflowscheme/project").mock(return_value=httpx.Response(204))


@pytest.mark.asyncio
@respx.mock
async def test_create_workflow_scheme_records_mappings():
    mock = respx.mock
    _stub_restrict_facts(mock)
    create_route = mock.post(f"{CLOUD_ROOT}/workflowscheme").mock(
        return_value=httpx.Response(201, json={"id": 10000, "name": "Tracker WFS"})
    )
    engine = _engine()
    state = _state()
    state.workflows["tracker_flow"] = WorkflowMapping(id="wf-uuid-1", name="Tracker Workflow")
    from stint.state.file import SimpleMapping

    state.issuetypes["bug"] = SimpleMapping(id="10001")

    async with engine:
        await _run_in_ctx(
            engine,
            state,
            lambda: op.create_workflow_scheme(
                alias="tracker_wfs",
                name="Tracker WFS",
                default_workflow="tracker_flow",
                mappings=[{"issuetype": "bug", "workflow": "tracker_flow"}],
            ),
        )

    import json as _json

    payload = _json.loads(create_route.calls.last.request.read())
    assert payload["defaultWorkflow"] == "Tracker Workflow"
    assert payload["issueTypeMappings"] == {"10001": "Tracker Workflow"}
    scheme = state.workflow_schemes["tracker_wfs"]
    assert scheme.id == "10000"
    assert scheme.workflows == {"tracker_flow": "wf-uuid-1"}
    assert scheme.issue_type_ids == {"bug": "10001"}
    assert scheme.mappings == {"bug": "tracker_flow"}
    assert scheme.default_workflow == "tracker_flow"


@pytest.mark.asyncio
@respx.mock
async def test_set_project_workflow_scheme_associates_empty_project():
    mock = respx.mock
    _stub_scheme_facts(mock)
    associate = mock.put(f"{CLOUD_ROOT}/workflowscheme/project").mock(return_value=httpx.Response(204))
    engine = _engine()
    state = _state()
    state.workflow_schemes["tracker_wfs"] = WorkflowSchemeMapping(id="10000")

    async with engine:
        await _run_in_ctx(
            engine,
            state,
            lambda: op.set_project_workflow_scheme(project_alias="TRK", scheme_alias="tracker_wfs", live=False),
        )
    assert associate.called
    assert state.projects["TRK"].workflow_scheme_id == "10000"


@pytest.mark.asyncio
@respx.mock
async def test_live_switch_refuses_unmapped_statuses():
    mock = respx.mock
    _stub_scheme_facts(mock)
    state = _state()
    state.workflow_schemes["tracker_wfs"] = WorkflowSchemeMapping(
        id="10000", workflows={"tracker_flow": "wf-uuid-1"}, default_workflow="tracker_flow"
    )
    state.workflows["tracker_flow"] = WorkflowMapping(
        id="wf-uuid-1", name="Tracker Workflow", status_ids={"Open": "10001", "Done": "10003"}
    )
    engine = _engine()
    async with engine:
        with pytest.raises(ConfigurationError, match="status_mappings"):
            await _run_in_ctx(
                engine,
                state,
                lambda: op.set_project_workflow_scheme(
                    project_alias="TRK",
                    scheme_alias="tracker_wfs",
                    live=True,
                    status_mappings={},
                ),
            )


def _stub_switch_flow(mock: respx.MockRouter) -> respx.Route:
    """Live-switch flow: current scheme + required mappings + task polling."""
    _stub_scheme_facts(mock)
    mock.get(f"{CLOUD_ROOT}/workflowscheme/project").mock(
        return_value=httpx.Response(
            200,
            json=paginated([{"workflowScheme": {"id": 20000}, "projectIds": ["10010"]}]),
        )
    )
    # Current (old) scheme: default = the live workflow read below.
    mock.get(f"{CLOUD_ROOT}/workflowscheme/20000").mock(
        return_value=httpx.Response(
            200,
            json={"id": 20000, "name": "Old", "defaultWorkflow": "Legacy Flow", "issueTypeMappings": {}},
        )
    )
    mock.get(f"{CLOUD_ROOT}/workflowscheme/10000").mock(
        return_value=httpx.Response(
            200,
            json={"id": 10000, "name": "Tracker WFS", "defaultWorkflow": "Tracker Workflow", "issueTypeMappings": {}},
        )
    )

    # Workflow reads: the search endpoint serves per-queryName payloads.
    def _search_response(request: httpx.Request) -> httpx.Response:
        name = request.url.params.get("queryString", "")
        if name == "Legacy Flow":
            return httpx.Response(
                200,
                json={
                    "values": [
                        {
                            "id": "wf-old",
                            "name": "Legacy Flow",
                            "scope": {"type": "GLOBAL"},
                            "version": {"id": "v-old", "versionNumber": 1},
                            "statuses": [{"statusReference": "1"}],
                            "transitions": [
                                {"id": "1", "name": "Create", "type": "INITIAL", "toStatusReference": "1", "links": []},
                                {
                                    "id": "2",
                                    "name": "Close",
                                    "type": "DIRECTED",
                                    "toStatusReference": "1",
                                    "links": [{"fromStatusReference": "1"}],
                                },
                            ],
                        }
                    ],
                    "statuses": [
                        {"id": "1", "name": "Legacy Status", "statusCategory": "TODO", "scope": {"type": "GLOBAL"}}
                    ],
                    "isLast": True,
                },
            )
        return httpx.Response(200, json=_search_payload())

    mock.get(f"{CLOUD_ROOT}/workflows/search").mock(side_effect=_search_response)
    switch = mock.post(f"{CLOUD_ROOT}/workflowscheme/project/switch").mock(
        return_value=httpx.Response(303, headers={"Location": f"{CLOUD_ROOT}/task/77"})
    )
    mock.get(f"{CLOUD_ROOT}/task/77").mock(
        return_value=httpx.Response(200, json={"id": "77", "status": "COMPLETE", "progress": 100})
    )
    return switch


@pytest.mark.asyncio
@respx.mock
async def test_live_switch_polls_task_and_records_binding():
    mock = respx.mock
    switch = _stub_switch_flow(mock)
    state = _state()
    state.workflow_schemes["tracker_wfs"] = WorkflowSchemeMapping(
        id="10000", workflows={"tracker_flow": "wf-uuid-1"}, default_workflow="tracker_flow"
    )
    state.workflows["tracker_flow"] = WorkflowMapping(
        id="wf-uuid-1", name="Tracker Workflow", status_ids={"Open": "10001", "Done": "10003"}
    )
    engine = _engine()
    async with engine:
        await _run_in_ctx(
            engine,
            state,
            lambda: op.set_project_workflow_scheme(
                project_alias="TRK",
                scheme_alias="tracker_wfs",
                live=True,
                status_mappings={"Legacy Status": "Done"},
                allow_lockout=True,
            ),
        )
    assert switch.called
    assert state.projects["TRK"].workflow_scheme_id == "10000"


@pytest.mark.asyncio
@respx.mock
async def test_live_switch_asks_required_mappings_by_workflow_id():
    """scheme.workflows stores workflow ids, but state.workflows is keyed by
    alias. The required-mappings request has to carry the workflow UUID."""
    mock = respx.mock
    switch = _stub_switch_flow(mock)
    mappings = mock.post(f"{CLOUD_ROOT}/workflowscheme/update/mappings").mock(
        return_value=httpx.Response(
            200,
            json={
                "statusMappingsByIssueTypes": [{"issueTypeId": "10001", "statusIds": ["1"]}],
                "statuses": [{"id": "1", "name": "Legacy Status", "category": "TODO"}],
            },
        )
    )
    state = _state()
    state.workflow_schemes["tracker_wfs"] = WorkflowSchemeMapping(
        id="10000",
        workflows={"tracker_flow": "wf-uuid-1"},
        issue_type_ids={"bug": "10001"},
        mappings={"bug": "tracker_flow"},
        default_workflow="tracker_flow",
    )
    state.workflows["tracker_flow"] = WorkflowMapping(
        id="wf-uuid-1", name="Tracker Workflow", status_ids={"Open": "10001", "Done": "10003"}
    )
    engine = _engine()
    async with engine:
        await _run_in_ctx(
            engine,
            state,
            lambda: op.set_project_workflow_scheme(
                project_alias="TRK",
                scheme_alias="tracker_wfs",
                live=True,
                status_mappings={"Legacy Status": "Done"},
                allow_lockout=True,
            ),
        )
    body = json.loads(mappings.calls.last.request.read())
    assert body == {
        "id": "10000",
        "workflowsForIssueTypes": [{"workflowId": "wf-uuid-1", "issueTypeIds": ["10001"]}],
        "defaultWorkflowId": "wf-uuid-1",
    }
    assert switch.called


@pytest.mark.asyncio
@respx.mock
async def test_live_switch_guard_refuses_lost_transition():
    """The account can use Close on the current scheme (unrestricted); the
    target's live Close is restricted to a group it is not in → refused."""
    mock = respx.mock
    switch = _stub_switch_flow(mock)

    # Target workflow read: Close restricted to a group the account lacks
    # (group/bulk only knows "ops"; the account's group is "jira-users").
    def _search_response(request: httpx.Request) -> httpx.Response:
        name = request.url.params.get("queryString", "")
        if name == "Legacy Flow":
            return httpx.Response(
                200,
                json={
                    "values": [
                        {
                            "id": "wf-old",
                            "name": "Legacy Flow",
                            "scope": {"type": "GLOBAL"},
                            "version": {"id": "v-old", "versionNumber": 1},
                            "statuses": [{"statusReference": "1"}],
                            "transitions": [
                                {"id": "1", "name": "Create", "type": "INITIAL", "toStatusReference": "1", "links": []},
                                {
                                    "id": "2",
                                    "name": "Close",
                                    "type": "DIRECTED",
                                    "toStatusReference": "1",
                                    "links": [{"fromStatusReference": "1"}],
                                },
                            ],
                        }
                    ],
                    "statuses": [
                        {"id": "1", "name": "Legacy Status", "statusCategory": "TODO", "scope": {"type": "GLOBAL"}}
                    ],
                    "isLast": True,
                },
            )
        return httpx.Response(
            200,
            json={
                "values": [
                    {
                        "id": "wf-uuid-1",
                        "name": "Tracker Workflow",
                        "scope": {"type": "GLOBAL"},
                        "version": {"id": "v-1", "versionNumber": 3},
                        "statuses": [{"statusReference": "10001"}, {"statusReference": "10003"}],
                        "transitions": [
                            {"id": "1", "name": "Create", "type": "INITIAL", "toStatusReference": "10001", "links": []},
                            {
                                "id": "31",
                                "name": "Close",
                                "type": "DIRECTED",
                                "toStatusReference": "10003",
                                "links": [{"fromStatusReference": "10001"}],
                                "conditions": {
                                    "operation": "ANY",
                                    "conditions": [
                                        {
                                            "ruleKey": "system:restrict-issue-transition",
                                            "parameters": {"groupIds": "g-other"},
                                        }
                                    ],
                                },
                            },
                        ],
                    }
                ],
                "statuses": [
                    {"id": "10001", "name": "Open", "statusCategory": "TODO", "scope": {"type": "GLOBAL"}},
                    {"id": "10003", "name": "Done", "statusCategory": "DONE", "scope": {"type": "GLOBAL"}},
                ],
                "isLast": True,
            },
        )

    mock.get(f"{CLOUD_ROOT}/workflows/search").mock(side_effect=_search_response)
    state = _state()
    state.projects["TRK"] = ProjectMapping(id="10010", key="TRK", workflow_scheme_id="20000")
    state.workflow_schemes["tracker_wfs"] = WorkflowSchemeMapping(
        id="10000", workflows={"tracker_flow": "wf-uuid-1"}, default_workflow="tracker_flow"
    )
    state.workflows["tracker_flow"] = WorkflowMapping(
        id="wf-uuid-1", name="Tracker Workflow", status_ids={"Open": "10001", "Done": "10003"}
    )
    engine = _engine()
    async with engine:
        with pytest.raises(Exception, match="Close"):
            await _run_in_ctx(
                engine,
                state,
                lambda: op.set_project_workflow_scheme(
                    project_alias="TRK",
                    scheme_alias="tracker_wfs",
                    live=True,
                    status_mappings={"Legacy Status": "Done"},
                ),
            )
    # Nothing was switched.
    assert not switch.called


# ── Lockout evaluators ───────────────────────────────────────────────
def test_restrict_rule_parameters_merges_and_ignores_other_rules():
    conditions = {
        "operation": "ALL",
        "conditions": [
            {"ruleKey": "system:restrict-issue-transition", "parameters": {"roleIds": "1,2"}},
            {"ruleKey": "system:check-field-value", "parameters": {"fieldId": "5"}},
        ],
        "conditionGroups": [
            {
                "operation": "ANY",
                "conditions": [{"ruleKey": "system:restrict-issue-transition", "parameters": {"roleIds": "2,3"}}],
            }
        ],
    }
    assert restrict_rule_parameters(conditions) == {"roleIds": "1,2,3"}
    assert restrict_rule_parameters(None) is None
    assert restrict_rule_parameters({"operation": "ANY"}) is None


def test_account_can_transition_and_lost_transitions():
    params = {"roleIds": "10360", "groupIds": "g-ops"}
    assert account_can_transition(params, account_id="a", account_role_ids=[], account_group_ids=[]) is False
    assert account_can_transition(params, account_id="a", account_role_ids=["10360"], account_group_ids=[]) is True
    assert account_can_transition(params, account_id="a", account_role_ids=[], account_group_ids=["g-ops"]) is True
    assert account_can_transition(None, account_id="a", account_role_ids=[], account_group_ids=[]) is True
    # permissionKeys need the held set.
    perms = {"permissionKeys": "ADMINISTER_PROJECTS"}
    assert account_can_transition(perms, account_id="a", account_role_ids=[], account_group_ids=[]) is False
    assert (
        account_can_transition(
            perms,
            account_id="a",
            account_role_ids=[],
            account_group_ids=[],
            held_permission_keys=["ADMINISTER_PROJECTS"],
        )
        is True
    )
    lost = lost_transitions(
        {"wf:Close": None},
        {"wf:Close": params},
        account_id="a",
        account_role_ids=[],
        account_group_ids=[],
    )
    assert lost == ("wf:Close",)
    # Deleting a transition the account used counts as lost.
    assert lost_transitions({"wf:Close": None}, {}, account_id="a", account_role_ids=[], account_group_ids=[]) == (
        "wf:Close",
    )
    # No violation when the account never had access.
    assert (
        lost_transitions(
            {"wf:X": {"roleIds": "9"}}, {"wf:X": None}, account_id="a", account_role_ids=[], account_group_ids=[]
        )
        == ()
    )
