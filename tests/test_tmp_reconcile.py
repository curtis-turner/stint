"""TMP dialect build phase 5: reconcile (desired vs reflected+state) and the
TMP-local op set.

Reuses the same schema classes (Project/IssueType/CustomField) CMP uses --
there is no separate TMP schema DSL. HTTP is respx-mocked against the same
shapes exercised in test_m9_tmp_dialect.py; this file focuses on the
plan/apply layer built on top.
"""

import json
from typing import Annotated, ClassVar, Literal, cast
from unittest.mock import patch

import httpx
import pytest
import respx

from stint import CustomField, IssueType, Project
from stint.client.auth import APITokenAuth
from stint.client.http import JiraHTTPClient
from stint.dialects.jira.tmp import TmpDialect
from stint.dialects.jira.tmp.desired import TmpDesired, TmpDesiredField, TmpDesiredWorkType, build_tmp_desired
from stint.dialects.jira.tmp.graphql import FIELDS_GATEWAY_PATH, LAYOUT_READ_PATH
from stint.dialects.jira.tmp.internal_rest import ISSUE_LAYOUTS_PATH, SIMPLIFIED_PATH
from stint.dialects.jira.tmp.models import TmpLayout, TmpLayoutItem, TmpLayoutOwner, TmpProjectContext, TmpSnapshot
from stint.dialects.jira.tmp.ops import (
    TmpApplyContext,
    _worktype_external_uuid,
    tmp_delete_field,
    tmp_set_layout,
    tmp_upsert_field,
    tmp_upsert_worktype,
)
from stint.dialects.jira.tmp.reconcile import (
    AdoptField,
    CreateField,
    CreateWorkType,
    DeleteField,
    DeleteWorkType,
    DropFieldMapping,
    DropWorkTypeMapping,
    SetLayout,
    TmpAmbiguousFieldError,
    TmpChange,
    UpdateField,
    _patch_renamed_items,
    apply_tmp_plan,
    find_untracked_fields,
    plan_tmp,
    sort_tmp_changes,
)
from stint.dialects.jira.tmp.state import TmpState
from stint.exceptions import ConfigurationError, TransportError
from stint.fields import SelectField, TextField
from stint.state.snapshot import CustomFieldSnapshot, IssueTypeSnapshot, ServerInfoSnapshot, Snapshot

BASE = "https://cumulusec.atlassian.net"
GATEWAY_URL = f"{BASE}{FIELDS_GATEWAY_PATH}"
GIRA_URL = f"{BASE}{LAYOUT_READ_PATH}"
SIMPLIFIED_URL = f"{BASE}{SIMPLIFIED_PATH}"
ISSUE_LAYOUTS_URL = f"{BASE}{ISSUE_LAYOUTS_PATH}"


def _client() -> JiraHTTPClient:
    return JiraHTTPClient(BASE, auth=APITokenAuth(email="you@example.com", token="tok"))


def _ctx(state: TmpState | None = None) -> TmpApplyContext:
    return TmpApplyContext(
        dialect=TmpDialect(_client()),
        project=TmpProjectContext(
            cloud_id="cloud-1",
            project_id="10001",
            project_uuid="proj-uuid-1",
            key="VM",
            name="Vulnerability Management",
        ),
        state=state or TmpState(),
    )


def _empty_snapshot() -> Snapshot:
    return Snapshot(server_info=ServerInfoSnapshot(deployment_type="Cloud", version="x", base_url=BASE))


def _make_project() -> type[Project]:
    sev_cf = CustomField(alias="severity", name="Severity", type=SelectField, options=["S1", "S2"])
    root_cause_cf = CustomField(alias="root_cause", name="Root Cause", type=TextField)

    class _Bug(IssueType):
        __alias__ = "bug"
        __title__ = "Bug"
        __description__ = "A bug"

        severity: Annotated[Literal["S1", "S2"], sev_cf]
        root_cause: Annotated[str, root_cause_cf]

    class _Vuln(Project):
        __key__ = "VM"
        __style__ = "team-managed"
        __issuetypes__: ClassVar[list] = [_Bug]

    return _Vuln


# ── build_tmp_desired ────────────────────────────────────────────────
def test_build_tmp_desired_collects_fields_and_worktypes():
    desired = build_tmp_desired(_make_project())
    assert desired.project_key == "VM"
    assert set(desired.fields) == {"severity", "root_cause"}
    assert desired.fields["severity"].options == ("S1", "S2")
    assert desired.fields["severity"].type_key == SelectField.jira_type_id
    assert desired.fields["root_cause"].options == ()
    assert set(desired.worktypes) == {"bug"}
    assert desired.worktypes["bug"].name == "Bug"
    assert desired.worktypes["bug"].description == "A bug"
    assert desired.worktypes["bug"].field_aliases == ("severity", "root_cause")


# ── module-level fields on no layout (TMP_GLOBAL_FIELDS_ISSUE related #2) ──
def test_build_tmp_desired_includes_unwired_module_fields():
    """A module-level CustomField no schema wiring references is still
    managed: it can be created/adopted (and later deleted) without first
    being put on a work-type layout -- which would be a real change rather
    than an import. Its layout membership stays unmanaged."""
    orphan_cf = CustomField(alias="orphan", name="Orphan", type=TextField)
    assert orphan_cf is not None  # registration side effect is the point
    project_cls = _make_project()
    desired = build_tmp_desired(project_cls)
    assert desired.fields["orphan"].name == "Orphan"
    # Not on any work type's layout:
    assert all("orphan" not in wt.field_aliases for wt in desired.worktypes.values())
    # And it plans a create (or adoption) without any SetLayout touching it:
    changes = plan_tmp(desired, TmpSnapshot(snapshot=_empty_snapshot()), TmpState())
    assert CreateField("orphan") in changes


def test_build_tmp_desired_excludes_fields_wired_elsewhere():
    """A field referenced by another declaration (here: a company-managed
    project's IssueType declared in the same module) is not claimed for the
    team-managed project -- only unwired module-level declarations are.
    Claiming it would create a duplicate field in the TMP project."""
    cmp_cf = CustomField(alias="cmp_only", name="CMP Only", type=TextField)

    class _CmpThing(IssueType):
        __alias__ = "cmp_thing"
        __title__ = "CmpThing"
        cmp_only: Annotated[str, cmp_cf]

    class _CmpProject(Project):
        __key__ = "CMPP"
        __style__ = "company-managed"
        __issuetypes__: ClassVar[list] = [_CmpThing]

    desired = build_tmp_desired(_make_project())
    assert "cmp_only" not in desired.fields


# ── plan_tmp (pure) ──────────────────────────────────────────────────
def test_plan_tmp_creates_everything_when_state_empty():
    desired = build_tmp_desired(_make_project())
    changes = plan_tmp(desired, TmpSnapshot(snapshot=_empty_snapshot()), TmpState())
    assert CreateField("severity") in changes
    assert CreateField("root_cause") in changes
    assert CreateWorkType("bug") in changes
    assert SetLayout("bug") in changes
    assert not any(isinstance(c, DeleteField | DeleteWorkType) for c in changes)


def test_plan_tmp_updates_field_when_options_drift():
    desired = build_tmp_desired(_make_project())
    snap = _empty_snapshot()
    snap.custom_fields["customfield_1"] = CustomFieldSnapshot(
        id="customfield_1", name="Severity", type_id=SelectField.jira_type_id, options={"S1": "10001"}
    )  # missing S2
    state = TmpState(fields={"severity": "customfield_1"})
    changes = plan_tmp(desired, TmpSnapshot(snapshot=snap), state)
    assert UpdateField("severity") in changes


def test_plan_tmp_no_changes_when_everything_matches():
    desired = build_tmp_desired(_make_project())
    snap = _empty_snapshot()
    snap.custom_fields["customfield_1"] = CustomFieldSnapshot(
        id="customfield_1", name="Severity", type_id=SelectField.jira_type_id, options={"S1": "1", "S2": "2"}
    )
    snap.custom_fields["customfield_2"] = CustomFieldSnapshot(
        id="customfield_2", name="Root Cause", type_id=TextField.jira_type_id, options={}
    )
    common = {
        "external_uuid": "",
        "description": "",
        "operations": {},
        "provider": {},
    }
    layout = TmpLayout(
        layout_id="layout-1",
        owner=TmpLayoutOwner(id="10007", name="Bug", description="A bug", avatar_id="1", icon_url="x"),
        items=(
            TmpLayoutItem(
                field_id="customfield_1",
                key="customfield_1",
                name="Severity",
                type_key=SelectField.jira_type_id,
                custom=True,
                global_=False,
                required=False,
                section="primary",
                position=100,
                **common,
            ),
            TmpLayoutItem(
                field_id="customfield_2",
                key="customfield_2",
                name="Root Cause",
                type_key=TextField.jira_type_id,
                custom=True,
                global_=False,
                required=False,
                section="primary",
                position=200,
                **common,
            ),
        ),
    )
    snapshot = TmpSnapshot(snapshot=snap, layouts={"10007": layout})
    state = TmpState(fields={"severity": "customfield_1", "root_cause": "customfield_2"}, worktypes={"bug": "10007"})
    assert plan_tmp(desired, snapshot, state) == []


# ── GLOBAL-scope custom items are unmanaged (TMP_GLOBAL_FIELDS_ISSUE) ──
def _unmanaged_item(
    field_id: str,
    name: str,
    type_key: str,
    *,
    custom: bool,
    global_: bool,
    section: str = "primary",
    position: int = 100,
) -> TmpLayoutItem:
    return TmpLayoutItem(
        field_id=field_id,
        key=field_id,
        name=name,
        type_key=type_key,
        custom=custom,
        global_=global_,
        required=False,
        section=section,
        position=position,
        external_uuid="",
        description="",
        operations={},
        provider={},
    )


def _layout_with_global_item(*extra: TmpLayoutItem, layout_id: str = "layout-1") -> TmpLayout:
    """The fixture the issue report asked for: a reflected layout carrying a
    system ``summary`` item, a GLOBAL-scope custom item (Jira's Team field,
    ``custom=True, global_=True``), plus any project-scope items."""
    return TmpLayout(
        layout_id=layout_id,
        owner=TmpLayoutOwner(id="10007", name="Bug", description="A bug", avatar_id="1", icon_url="x"),
        items=(
            _unmanaged_item("summary", "Summary", "summary", custom=False, global_=True, section="content", position=0),
            _unmanaged_item(
                "customfield_10001", "Team", "userpicker", custom=True, global_=True, section="secondary", position=250
            ),
            *extra,
        ),
    )


def test_plan_tmp_global_custom_field_does_not_drift_layout():
    """A work type whose layout carries a GLOBAL custom item plus only
    declared PROJECT fields plans no SetLayout once state maps the work type
    and fields. Pre-fix, the GLOBAL ids counted as drift and a
    full-replacement write stripped them -- on every run, forever."""
    desired = build_tmp_desired(_make_project())
    snap = _empty_snapshot()
    snap.custom_fields["customfield_1"] = CustomFieldSnapshot(
        id="customfield_1", name="Severity", type_id=SelectField.jira_type_id, options={"S1": "1", "S2": "2"}
    )
    snap.custom_fields["customfield_2"] = CustomFieldSnapshot(
        id="customfield_2", name="Root Cause", type_id=TextField.jira_type_id, options={}
    )
    layout = _layout_with_global_item(
        _unmanaged_item(
            "customfield_1", "Severity", SelectField.jira_type_id, custom=True, global_=False, position=100
        ),
        _unmanaged_item(
            "customfield_2", "Root Cause", TextField.jira_type_id, custom=True, global_=False, position=200
        ),
    )
    snapshot = TmpSnapshot(snapshot=snap, layouts={"10007": layout})
    state = TmpState(fields={"severity": "customfield_1", "root_cause": "customfield_2"}, worktypes={"bug": "10007"})
    assert plan_tmp(desired, snapshot, state) == []


def test_plan_tmp_plans_set_layout_when_declared_field_is_unmapped():
    """The unconditional resync branch (a declared field not yet in state)
    still fires even though the GLOBAL items are ignored by the drift
    check: under-planning here would skip the field's layout add."""
    desired = build_tmp_desired(_make_project())
    snap = _empty_snapshot()
    snap.custom_fields["customfield_1"] = CustomFieldSnapshot(
        id="customfield_1", name="Severity", type_id=SelectField.jira_type_id, options={"S1": "1", "S2": "2"}
    )
    layout = _layout_with_global_item(
        _unmanaged_item(
            "customfield_1", "Severity", SelectField.jira_type_id, custom=True, global_=False, position=100
        ),
    )
    snapshot = TmpSnapshot(snapshot=snap, layouts={"10007": layout})
    state = TmpState(fields={"severity": "customfield_1"}, worktypes={"bug": "10007"})  # root_cause unmapped
    changes = plan_tmp(desired, snapshot, state)
    assert SetLayout("bug") in changes
    assert CreateField("root_cause") in changes


def test_plan_tmp_deletes_only_when_allow_delete():
    desired = TmpDesired(project_key="VM")  # nothing declared
    snapshot = TmpSnapshot(snapshot=_empty_snapshot())
    state = TmpState(fields={"gone": "customfield_9"}, worktypes={"gone_wt": "10099"})
    assert plan_tmp(desired, snapshot, state) == []
    changes = plan_tmp(desired, snapshot, state, allow_delete=True)
    # The mapped id customfield_9 is absent from the snapshot (hand-deleted
    # in Jira): dropping the stale bookkeeping is all that's left to do,
    # and a real DELETE would abort against the dead id on every run (M17).
    assert DropFieldMapping("gone") in changes
    assert DropWorkTypeMapping("gone_wt") in changes
    assert DeleteWorkType("gone_wt") not in changes


def test_plan_tmp_deletes_live_tracked_field_when_allow_delete():
    desired = TmpDesired(project_key="VM")
    snap = _empty_snapshot()
    snap.custom_fields["customfield_9"] = CustomFieldSnapshot(id="customfield_9", name="Gone", type_id="TextField")
    snapshot = TmpSnapshot(snapshot=snap)
    state = TmpState(fields={"gone": "customfield_9"})
    assert plan_tmp(desired, snapshot, state) == []
    changes = plan_tmp(desired, snapshot, state, allow_delete=True)
    assert DeleteField("gone") in changes
    assert DropFieldMapping("gone") not in changes


# ── adopt / report untracked fields (ISSUE_DRAFT delete-side gap) ────
def _snapshot_with(*fields: CustomFieldSnapshot) -> TmpSnapshot:
    snap = _empty_snapshot()
    for field in fields:
        snap.custom_fields[field.id] = field
    return TmpSnapshot(snapshot=snap)


def test_plan_tmp_adopts_matching_untracked_field_instead_of_creating():
    """A field present in Jira but missing from state (an orphan from a
    pre-per-op-persist run, or a hand-created field) is adopted by name and
    type instead of being created a second time under the same name."""
    desired = build_tmp_desired(_make_project())
    snapshot = _snapshot_with(
        CustomFieldSnapshot(
            id="customfield_9", name="Severity", type_id=SelectField.jira_type_id, options={"S1": "1", "S2": "2"}
        ),
        CustomFieldSnapshot(id="customfield_10", name="Root Cause", type_id=TextField.jira_type_id, options={}),
    )
    changes = plan_tmp(desired, snapshot, TmpState())
    assert AdoptField("severity", "customfield_9") in changes
    assert AdoptField("root_cause", "customfield_10") in changes
    assert not any(isinstance(c, CreateField) for c in changes)


def test_plan_tmp_adopts_then_updates_when_adopted_field_drifted():
    desired = build_tmp_desired(_make_project())
    snapshot = _snapshot_with(
        CustomFieldSnapshot(id="customfield_9", name="Severity", type_id=SelectField.jira_type_id, options={"S1": "1"}),
    )
    changes = plan_tmp(desired, snapshot, TmpState())
    assert changes.index(AdoptField("severity", "customfield_9")) < changes.index(UpdateField("severity"))


def test_plan_tmp_does_not_adopt_untracked_field_with_different_type():
    desired = build_tmp_desired(_make_project())
    snapshot = _snapshot_with(
        CustomFieldSnapshot(id="customfield_9", name="Severity", type_id=TextField.jira_type_id, options={}),
    )
    changes = plan_tmp(desired, snapshot, TmpState())
    assert CreateField("severity") in changes
    assert not any(isinstance(c, AdoptField) and c.alias == "severity" for c in changes)


def test_plan_tmp_rejects_ambiguous_untracked_field_matches():
    desired = build_tmp_desired(_make_project())
    snapshot = _snapshot_with(
        CustomFieldSnapshot(id="customfield_8", name="Severity", type_id=SelectField.jira_type_id, options={"S1": "1"}),
        CustomFieldSnapshot(id="customfield_9", name="Severity", type_id=SelectField.jira_type_id, options={"S1": "1"}),
    )
    with pytest.raises(TmpAmbiguousFieldError, match="customfield_8, customfield_9"):
        plan_tmp(desired, snapshot, TmpState())


def test_find_untracked_fields_reports_only_unclaimed_leftovers():
    desired = build_tmp_desired(_make_project())
    snapshot = _snapshot_with(
        CustomFieldSnapshot(
            id="customfield_9", name="Severity", type_id=SelectField.jira_type_id, options={"S1": "1", "S2": "2"}
        ),
        CustomFieldSnapshot(id="customfield_99", name="Leftover", type_id=TextField.jira_type_id, options={}),
    )
    state = TmpState(fields={"severity": "customfield_9"})
    untracked = find_untracked_fields(desired, snapshot, state)
    assert [(f.field_id, f.name) for f in untracked] == [("customfield_99", "Leftover")]


def test_find_untracked_fields_excludes_fields_about_to_be_adopted():
    desired = build_tmp_desired(_make_project())
    snapshot = _snapshot_with(
        CustomFieldSnapshot(
            id="customfield_9", name="Severity", type_id=SelectField.jira_type_id, options={"S1": "1", "S2": "2"}
        ),
    )
    # Root Cause has no matching untracked field, so only Severity is adoptable
    # -- and an adoptable field is not "untracked" in the warning sense.
    assert find_untracked_fields(desired, snapshot, TmpState()) == ()


@pytest.mark.asyncio
@respx.mock
async def test_apply_tmp_plan_adopts_and_persists_without_creating():
    desired = TmpDesired(
        project_key="VM",
        fields={
            "severity": TmpDesiredField(
                alias="severity", name="Severity", type_key=SelectField.jira_type_id, options=("S1", "S2")
            ),
            "root_cause": TmpDesiredField(alias="root_cause", name="Root Cause", type_key=TextField.jira_type_id),
        },
    )
    snapshot = _snapshot_with(
        CustomFieldSnapshot(
            id="customfield_9", name="Severity", type_id=SelectField.jira_type_id, options={"S1": "1", "S2": "2"}
        ),
        CustomFieldSnapshot(id="customfield_10", name="Root Cause", type_id=TextField.jira_type_id, options={}),
    )
    state = TmpState()
    changes = plan_tmp(desired, snapshot, state)

    checkpoints: list[dict[str, str]] = []
    ctx = _ctx(state)
    ctx.on_state_changed = lambda: checkpoints.append(dict(state.fields))

    # No HTTP routes registered: an accidental create would fail loudly.
    await apply_tmp_plan(ctx, changes, desired, snapshot)

    assert state.fields == {"severity": "customfield_9", "root_cause": "customfield_10"}
    assert checkpoints == [
        {"severity": "customfield_9"},
        {"severity": "customfield_9", "root_cause": "customfield_10"},
    ]


def test_sort_tmp_changes_orders_by_apply_phase():
    changes: list[TmpChange] = [
        DeleteField("a"),
        SetLayout("wt"),
        CreateField("a"),
        CreateWorkType("wt"),
        DeleteWorkType("wt2"),
        UpdateField("b"),
    ]
    kinds = [type(c).__name__ for c in sort_tmp_changes(changes)]
    assert kinds.index("CreateWorkType") < kinds.index("SetLayout")
    assert kinds.index("SetLayout") < kinds.index("DeleteWorkType")
    assert kinds.index("DeleteWorkType") < kinds.index("DeleteField")


# ── ops (respx-mocked) ───────────────────────────────────────────────
def _field_response(field_id: str, name: str) -> dict:
    return {
        "data": {
            "jira": {
                "createCustomFieldInProjectAndAddToAllIssueTypes": {
                    "success": True,
                    "fieldAssociationWithIssueTypes": {
                        "field": {"fieldId": field_id, "name": name, "description": "", "scope": "PROJECT"},
                        "fieldOptions": {"edges": [], "pageInfo": {"hasNextPage": False}},
                    },
                }
            }
        }
    }


@pytest.mark.asyncio
@respx.mock
async def test_tmp_upsert_field_creates_when_absent():
    respx.post(GATEWAY_URL).mock(return_value=httpx.Response(200, json=_field_response("customfield_1", "Severity")))
    ctx = _ctx()
    desired = TmpDesiredField(
        alias="severity", name="Severity", type_key=SelectField.jira_type_id, options=("S1", "S2")
    )
    await tmp_upsert_field(ctx, desired, current_field_id=None)
    assert ctx.state.fields["severity"] == "customfield_1"


@pytest.mark.asyncio
@respx.mock
async def test_tmp_upsert_field_preserves_existing_option_ids_on_edit():
    route = respx.post(GATEWAY_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {
                    "jira": {
                        "editCustomField": {
                            "success": True,
                            "fieldAssociationWithIssueTypes": {
                                "field": {
                                    "fieldId": "customfield_1",
                                    "name": "Severity",
                                    "description": "",
                                    "scope": "PROJECT",
                                },
                                "fieldOptions": {"edges": [], "pageInfo": {"hasNextPage": False}},
                            },
                        }
                    }
                }
            },
        )
    )
    ctx = _ctx()
    desired = TmpDesiredField(
        alias="severity", name="Severity", type_key=SelectField.jira_type_id, options=("S1", "S2")
    )
    await tmp_upsert_field(ctx, desired, current_field_id="customfield_1", current_options={"S1": "10001"})
    body = json.loads(route.calls.last.request.content)
    assert 'optionId: "10001"' in body["query"]  # S1 keeps its existing id
    assert "optionId: null" in body["query"]  # S2 is new


@pytest.mark.asyncio
@respx.mock
async def test_tmp_delete_field_noop_if_absent_from_state():
    ctx = _ctx()
    await tmp_delete_field(ctx, "nope")  # no route registered; a real call would fail loudly


@pytest.mark.asyncio
@respx.mock
async def test_tmp_upsert_worktype_noop_if_already_in_state():
    ctx = _ctx(TmpState(worktypes={"bug": "10007"}))
    with patch.object(
        ctx.dialect, "list_worktypes", return_value=[IssueTypeSnapshot(id="10007", name="Bug", project_scoped=True)]
    ):
        await tmp_upsert_worktype(ctx, TmpDesiredWorkType(alias="bug", name="Bug"))
    assert ctx.state.worktypes["bug"] == "10007"


@pytest.mark.asyncio
@respx.mock
async def test_tmp_set_layout_prunes_undeclared_fields_and_resyncs_owner():
    common = {"external_uuid": "u", "description": "", "operations": {}, "provider": {}}
    current = TmpLayout(
        layout_id="layout-1",
        owner=TmpLayoutOwner(id="10007", name="Bug", description="old desc", avatar_id="1", icon_url="x"),
        items=(
            TmpLayoutItem(
                field_id="summary",
                key="summary",
                name="Summary",
                type_key="summary",
                custom=False,
                global_=True,
                required=True,
                section="content",
                position=100,
                **common,
            ),
            TmpLayoutItem(
                field_id="customfield_1",
                key="customfield_1",
                name="Severity",
                type_key=SelectField.jira_type_id,
                custom=True,
                global_=False,
                required=False,
                section="primary",
                position=100,
                **common,
            ),
            TmpLayoutItem(
                field_id="customfield_2",
                key="customfield_2",
                name="Old Field",
                type_key=TextField.jira_type_id,
                custom=True,
                global_=False,
                required=False,
                section="primary",
                position=200,
                **common,
            ),
        ),
    )
    route = respx.put(f"{ISSUE_LAYOUTS_URL}/layout-1").mock(
        return_value=httpx.Response(
            200,
            json={
                "owners": [
                    {
                        "type": "ISSUE_TYPE",
                        "data": {"id": 10007, "name": "Bug", "description": "new desc", "avatarId": 1, "iconUrl": "x"},
                    }
                ],
                "issueLayoutConfig": {
                    "items": [
                        {
                            "type": "FIELD",
                            "key": "summary",
                            "sectionType": "CONTENT",
                            "data": {
                                "key": "summary",
                                "name": "Summary",
                                "type": "summary",
                                "custom": False,
                                "global": True,
                            },
                        },
                        {
                            "type": "FIELD",
                            "key": "customfield_1",
                            "sectionType": "PRIMARY",
                            "data": {
                                "key": "customfield_1",
                                "name": "Severity",
                                "type": SelectField.jira_type_id,
                                "custom": True,
                                "global": False,
                            },
                        },
                    ]
                },
            },
        )
    )
    ctx = _ctx(TmpState(fields={"severity": "customfield_1"}, worktypes={"bug": "10007"}))
    desired = TmpDesiredWorkType(alias="bug", name="Bug", description="new desc", field_aliases=("severity",))
    await tmp_set_layout(ctx, "bug", desired, current)

    body = json.loads(route.calls.last.request.content)
    sent_keys = [item["key"] for item in body["issueLayoutConfig"]["items"]]
    assert sent_keys == ["summary", "customfield_1"]  # customfield_2 (undeclared) pruned
    assert body["owners"][0]["data"]["description"] == "new desc"
    assert ctx.state.layout_ids["bug"] == "layout-1"


class _LayoutCapturingDialect:
    """Fake TMP dialect for offline ``tmp_set_layout`` tests: capture the
    layout a full-replacement write would send. No HTTP."""

    def __init__(self) -> None:
        self.written: TmpLayout | None = None

    async def write_layout(self, *, project_id: str, issuetype_id: int, layout: TmpLayout) -> TmpLayout:
        self.written = layout
        return layout


@pytest.mark.asyncio
async def test_tmp_set_layout_preserves_global_items_on_write():
    """When a SetLayout does run (here: a declared PROJECT field was added
    to an existing work type), the written layout still contains every
    GLOBAL item from ``current.items``, with its section and position
    intact. Pre-fix, the full-replacement write dropped them, breaking the
    live workflows that write those fields."""
    current = _layout_with_global_item(
        _unmanaged_item(
            "customfield_1", "Severity", SelectField.jira_type_id, custom=True, global_=False, position=100
        ),
    )
    desired_all = TmpDesired(
        project_key="VM",
        fields={
            "severity": TmpDesiredField(alias="severity", name="Severity", type_key=SelectField.jira_type_id),
            "root_cause": TmpDesiredField(alias="root_cause", name="Root Cause", type_key=TextField.jira_type_id),
        },
    )
    desired = TmpDesiredWorkType(alias="bug", name="Bug", field_aliases=("severity", "root_cause"))
    dialect = _LayoutCapturingDialect()
    ctx = TmpApplyContext(
        dialect=cast("TmpDialect", dialect),
        project=TmpProjectContext(
            cloud_id="cloud-1",
            project_id="10001",
            project_uuid="proj-uuid-1",
            key="VM",
            name="Vulnerability Management",
        ),
        state=TmpState(fields={"severity": "customfield_1", "root_cause": "customfield_2"}, worktypes={"bug": "10007"}),
    )
    await tmp_set_layout(ctx, "bug", desired, current, desired_all=desired_all)

    assert dialect.written is not None
    written = [(i.field_id, i.custom, i.global_, i.section, i.position) for i in dialect.written.items]
    # Every GLOBAL item from current.items survives, unchanged and in place.
    assert ("summary", False, True, "content", 0) in written
    assert ("customfield_10001", True, True, "secondary", 250) in written
    # The newly-declared PROJECT field is appended after the kept items
    # (synthesized: position = max kept position + 100 = 350).
    assert written[-1] == ("customfield_2", True, False, "primary", 350)
    assert ctx.state.layout_ids["bug"] == "layout-1"


# ── tmp_set_layout add-missing-items branch (TMP-A) ─────────────────
def _empty_worktype_layout(layout_id: str = "layout-new") -> TmpLayout:
    """The layout of a work type that was just created: no custom items,
    only the owner's metadata. Confirmed live (see ISSUE_DRAFT.md TMP-A):
    ``read_layout`` on a freshly created work type returns zero custom
    items, and the old ``tmp_set_layout`` would write that emptiness back
    -- the field would never appear on the work type's edit screen."""
    return TmpLayout(
        layout_id=layout_id,
        owner=TmpLayoutOwner(id="10007", name="Bug", description="A bug", avatar_id="1", icon_url="x"),
        items=(),
    )


@pytest.mark.asyncio
@respx.mock
async def test_tmp_set_layout_synthesizes_items_for_new_worktype():
    """A brand-new work type's current layout has zero custom items
    (confirmed live). ``tmp_set_layout`` must NOT write that emptiness
    back: it has to add layout items for every declared custom field.

    With no snapshot to harvest from and no other work type the apply
    run knows about, this exercises the synthesis fallback. The wire
    body must carry one synthesized item per declared field, with
    ``custom=True`` and ``section=primary``."""
    route = respx.put(f"{ISSUE_LAYOUTS_URL}/layout-new").mock(
        return_value=httpx.Response(
            200,
            json={
                "owners": [
                    {
                        "type": "ISSUE_TYPE",
                        "data": {"id": 10007, "name": "Bug", "description": "A bug", "avatarId": 1, "iconUrl": "x"},
                    }
                ],
                "issueLayoutConfig": {"items": []},
            },
        )
    )
    ctx = _ctx(
        TmpState(fields={"severity": "customfield_1", "root_cause": "customfield_2"}, worktypes={"bug": "10007"})
    )
    desired = TmpDesiredWorkType(alias="bug", name="Bug", description="A bug", field_aliases=("severity", "root_cause"))
    desired_all = TmpDesired(
        project_key="VM",
        fields={
            "severity": TmpDesiredField(alias="severity", name="Severity", type_key=SelectField.jira_type_id),
            "root_cause": TmpDesiredField(alias="root_cause", name="Root Cause", type_key=TextField.jira_type_id),
        },
        worktypes={"bug": desired},
    )
    await tmp_set_layout(ctx, "bug", desired, _empty_worktype_layout(), desired_all=desired_all)

    body = json.loads(route.calls.last.request.content)
    sent = body["issueLayoutConfig"]["items"]
    assert len(sent) == 2  # both fields attached, not the empty pre-fix write
    sent_by_key = {item["key"]: item for item in sent}
    assert sent_by_key["customfield_1"]["data"]["name"] == "Severity"
    assert sent_by_key["customfield_1"]["sectionType"] == "primary"
    assert sent_by_key["customfield_1"]["data"]["custom"] is True
    assert sent_by_key["customfield_1"]["data"]["global"] is False
    assert sent_by_key["customfield_1"]["data"]["required"] is False
    # Distinct externalUuid per field so Jira treats them as distinct items.
    assert sent_by_key["customfield_1"]["data"]["externalUuid"] != sent_by_key["customfield_2"]["data"]["externalUuid"]
    # Empty operations/provider maps are rejected live with 400.
    assert sent_by_key["customfield_1"]["data"]["operations"]
    assert sent_by_key["customfield_1"]["data"]["provider"] == {"key": "jira-platform", "name": "Jira"}
    assert sent_by_key["customfield_2"]["data"]["operations"]
    assert sent_by_key["customfield_2"]["data"]["provider"] == {"key": "jira-platform", "name": "Jira"}


def _layout_put_response(worktype_id: str, name: str) -> dict:
    return {
        "owners": [
            {
                "type": "ISSUE_TYPE",
                "data": {"id": int(worktype_id), "name": name, "description": "", "avatarId": 1, "iconUrl": "x"},
            }
        ],
        "issueLayoutConfig": {"items": []},
    }


@pytest.mark.asyncio
@respx.mock
async def test_tmp_set_layout_attaches_distinct_subsets_to_multiple_new_worktypes():
    """The draft's larger repro: several brand-new work types, each declaring
    a distinct, non-overlapping subset of fields. Every work type's layout
    must get exactly its own subset -- not an empty write, and not another
    work type's fields."""
    field_ids = {f"f{i}": f"customfield_{i}" for i in range(6)}
    desired_fields = {
        alias: TmpDesiredField(alias=alias, name=alias.upper(), type_key=TextField.jira_type_id) for alias in field_ids
    }
    subsets = {"a": ("f0", "f1"), "b": ("f2", "f3"), "c": ("f4", "f5")}
    worktype_ids = {"a": "10007", "b": "10008", "c": "10009"}
    desired_all = TmpDesired(
        project_key="VM",
        fields=desired_fields,
        worktypes={
            alias: TmpDesiredWorkType(alias=alias, name=alias.upper(), field_aliases=aliases)
            for alias, aliases in subsets.items()
        },
    )
    ctx = _ctx(TmpState(fields=field_ids, worktypes=worktype_ids))
    snapshot = TmpSnapshot(snapshot=_empty_snapshot())
    routes = {
        alias: respx.put(f"{ISSUE_LAYOUTS_URL}/layout-{alias}").mock(
            return_value=httpx.Response(200, json=_layout_put_response(wt_id, alias.upper()))
        )
        for alias, wt_id in worktype_ids.items()
    }
    # The template-hunt reads sibling layouts (L25: a read failure now
    # propagates instead of being swallowed), so mock the read POST with a
    # valid layout carrying no custom items.
    respx.post(GIRA_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {
                    "issueLayoutConfiguration": {
                        "__typename": "JiraIssueLayoutConfigurationResult",
                        "issueLayoutResult": {
                            "id": "layout-sibling",
                            "name": "Sibling",
                            "usageInfo": {
                                "edges": [
                                    {
                                        "currentProject": True,
                                        "node": {
                                            "layoutOwners": [
                                                {
                                                    "__typename": "JiraIssueLayoutIssueTypeOwner",
                                                    "id": "10008",
                                                    "name": "Other",
                                                    "description": "",
                                                    "avatarId": "1",
                                                    "iconUrl": "x",
                                                }
                                            ]
                                        },
                                    }
                                ]
                            },
                            "containers": [],
                        },
                        "metadata": {"configuration": {"items": {"nodes": [], "pageInfo": {"hasNextPage": False}}}},
                    }
                }
            },
        )
    )

    for alias in subsets:
        await tmp_set_layout(
            ctx,
            alias,
            desired_all.worktypes[alias],
            _empty_worktype_layout(f"layout-{alias}"),
            snapshot=snapshot,
            desired_all=desired_all,
        )

    for alias, aliases in subsets.items():
        body = json.loads(routes[alias].calls.last.request.content)
        sent_keys = [item["key"] for item in body["issueLayoutConfig"]["items"]]
        assert sent_keys == [field_ids[a] for a in aliases]


@pytest.mark.asyncio
@respx.mock
async def test_tmp_set_layout_harvests_template_from_snapshot():
    """If another work type in the snapshot already has the field, copy
    that item instead of synthesizing. The harvested item keeps its
    source-work-type operations/provider/externalUuid exactly as Jira
    returned them, so the wire shape round-trips without surprise."""
    sibling_layout = TmpLayout(
        layout_id="layout-sibling",
        owner=TmpLayoutOwner(id="10008", name="Other", description="", avatar_id="1", icon_url="x"),
        items=(
            TmpLayoutItem(
                field_id="customfield_1",
                key="customfield_1",
                name="Severity",
                type_key=SelectField.jira_type_id,
                custom=True,
                global_=False,
                required=False,
                section="secondary",  # distinct from default to prove it copied
                position=314,
                external_uuid="uuid-from-sibling",
                description="harvested",
                operations={"move": True},
                provider={"k": "v"},
            ),
        ),
    )
    snap = TmpSnapshot(snapshot=_empty_snapshot(), layouts={"10008": sibling_layout})

    put_route = respx.put(f"{ISSUE_LAYOUTS_URL}/layout-new").mock(
        return_value=httpx.Response(
            200,
            json={
                "owners": [
                    {
                        "type": "ISSUE_TYPE",
                        "data": {"id": 10007, "name": "Bug", "description": "A bug", "avatarId": 1, "iconUrl": "x"},
                    }
                ],
                "issueLayoutConfig": {"items": []},
            },
        )
    )
    ctx = _ctx(TmpState(fields={"severity": "customfield_1"}, worktypes={"bug": "10007"}))
    desired = TmpDesiredWorkType(alias="bug", name="Bug", description="A bug", field_aliases=("severity",))
    desired_all = TmpDesired(
        project_key="VM",
        fields={"severity": TmpDesiredField(alias="severity", name="Severity", type_key=SelectField.jira_type_id)},
        worktypes={"bug": desired},
    )
    await tmp_set_layout(ctx, "bug", desired, _empty_worktype_layout(), snapshot=snap, desired_all=desired_all)

    body = json.loads(put_route.calls.last.request.content)
    sent = body["issueLayoutConfig"]["items"]
    assert len(sent) == 1
    item = sent[0]
    # Harvested from sibling: the wire fields round-trip untouched.
    assert item["data"]["externalUuid"] == "uuid-from-sibling"
    assert item["sectionType"] == "secondary"
    assert item["data"]["operations"] == {"move": True}
    assert item["data"]["provider"] == {"k": "v"}


@pytest.mark.asyncio
async def test_tmp_set_layout_appends_harvested_item_instead_of_copying_sibling_position():
    """A sibling item's position belongs to that work type. Copying it can
    place the new field ahead of items already on this layout."""
    current = TmpLayout(
        layout_id="layout-new",
        owner=TmpLayoutOwner(id="10007", name="Bug", description="A bug", avatar_id="1", icon_url="x"),
        items=(
            TmpLayoutItem(
                field_id="summary",
                key="summary",
                name="Summary",
                type_key="",
                custom=False,
                global_=True,
                required=True,
                section="content",
                position=100,
                external_uuid="uuid-summary",
                description="",
                operations={},
                provider={},
            ),
        ),
    )
    sibling_layout = TmpLayout(
        layout_id="layout-sibling",
        owner=TmpLayoutOwner(id="10008", name="Other", description="", avatar_id="1", icon_url="x"),
        items=(
            TmpLayoutItem(
                field_id="customfield_1",
                key="customfield_1",
                name="Severity",
                type_key=SelectField.jira_type_id,
                custom=True,
                global_=False,
                required=False,
                section="secondary",
                position=10,
                external_uuid="uuid-from-sibling",
                description="",
                operations={},
                provider={},
            ),
        ),
    )
    snap = TmpSnapshot(snapshot=_empty_snapshot(), layouts={"10008": sibling_layout})
    dialect = _LayoutCapturingDialect()
    ctx = TmpApplyContext(
        dialect=cast("TmpDialect", dialect),
        project=TmpProjectContext(
            cloud_id="cloud-1",
            project_id="10001",
            project_uuid="proj-uuid-1",
            key="VM",
            name="Vulnerability Management",
        ),
        state=TmpState(fields={"severity": "customfield_1"}, worktypes={"bug": "10007"}),
    )
    desired = TmpDesiredWorkType(alias="bug", name="Bug", description="A bug", field_aliases=("severity",))
    await tmp_set_layout(ctx, "bug", desired, current, snapshot=snap)
    assert dialect.written is not None
    written = {item.field_id: item.position for item in dialect.written.items}
    assert written["summary"] == 100
    assert written["customfield_1"] == 200


@pytest.mark.asyncio
async def test_tmp_set_layout_does_not_copy_sibling_required_flag():
    """A sibling item's required flag belongs to that work type.
    Copying it would make the new field required on this layout when
    this work type did not declare required."""
    sibling_layout = TmpLayout(
        layout_id="layout-sibling",
        owner=TmpLayoutOwner(id="10008", name="Other", description="", avatar_id="1", icon_url="x"),
        items=(
            TmpLayoutItem(
                field_id="customfield_1",
                key="customfield_1",
                name="Severity",
                type_key=SelectField.jira_type_id,
                custom=True,
                global_=False,
                required=True,
                section="primary",
                position=100,
                external_uuid="uuid-from-sibling",
                description="",
                operations={},
                provider={},
            ),
        ),
    )
    snap = TmpSnapshot(snapshot=_empty_snapshot(), layouts={"10008": sibling_layout})
    dialect = _LayoutCapturingDialect()
    ctx = TmpApplyContext(
        dialect=cast("TmpDialect", dialect),
        project=TmpProjectContext(
            cloud_id="cloud-1",
            project_id="10001",
            project_uuid="proj-uuid-1",
            key="VM",
            name="Vulnerability Management",
        ),
        state=TmpState(fields={"severity": "customfield_1"}, worktypes={"bug": "10007"}),
    )
    desired = TmpDesiredWorkType(alias="bug", name="Bug", description="A bug", field_aliases=("severity",))
    await tmp_set_layout(ctx, "bug", desired, _empty_worktype_layout(), snapshot=snap)
    assert dialect.written is not None
    copied = next(item for item in dialect.written.items if item.field_id == "customfield_1")
    assert copied.required is False
    assert copied.position == 100
    assert copied.external_uuid == "uuid-from-sibling"


@pytest.mark.asyncio
@respx.mock
async def test_tmp_set_layout_falls_back_to_remote_read_when_snapshot_misses():
    """When the snapshot doesn't carry the field -- it was created in
    this same apply run, for instance -- try a fresh ``read_layout`` of
    a sibling work type the apply run knows about. First sibling that
    has it wins."""
    # Fresh sibling read returns an item for customfield_1 (positioned
    # in a PRIMARY container so the parser actually emits a TmpLayoutItem).
    respx.post(GIRA_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {
                    "issueLayoutConfiguration": {
                        "__typename": "JiraIssueLayoutConfigurationResult",
                        "issueLayoutResult": {
                            "id": "layout-sibling",
                            "usageInfo": {
                                "edges": [
                                    {
                                        "currentProject": True,
                                        "node": {
                                            "layoutOwners": [
                                                {
                                                    "__typename": "JiraIssueLayoutIssueTypeOwner",
                                                    "id": "10008",
                                                    "name": "Other",
                                                    "description": "",
                                                    "avatarId": "1",
                                                    "iconUrl": "x",
                                                }
                                            ]
                                        },
                                    }
                                ]
                            },
                            "containers": [
                                {
                                    "containerType": "PRIMARY",
                                    "items": {
                                        "nodes": [
                                            {
                                                "__typename": "JiraIssueItemFieldItem",
                                                "fieldItemId": "customfield_1",
                                                "containerPosition": 100,
                                            }
                                        ],
                                        "pageInfo": {"hasNextPage": False},
                                    },
                                }
                            ],
                        },
                        "metadata": {
                            "configuration": {
                                "items": {
                                    "nodes": [
                                        {
                                            "__typename": "JiraIssueLayoutFieldItemConfiguration",
                                            "fieldItemId": "customfield_1",
                                            "key": "customfield_1",
                                            "name": "Severity",
                                            "type": SelectField.jira_type_id,
                                            "custom": True,
                                            "global": False,
                                            "required": False,
                                            "externalUuid": "fresh-uuid",
                                        }
                                    ],
                                    "pageInfo": {"hasNextPage": False},
                                }
                            }
                        },
                    }
                }
            },
        )
    )

    put_route = respx.put(f"{ISSUE_LAYOUTS_URL}/layout-new").mock(
        return_value=httpx.Response(
            200,
            json={
                "owners": [
                    {
                        "type": "ISSUE_TYPE",
                        "data": {"id": 10007, "name": "Bug", "description": "A bug", "avatarId": 1, "iconUrl": "x"},
                    }
                ],
                "issueLayoutConfig": {"items": []},
            },
        )
    )
    ctx = _ctx(
        TmpState(
            fields={"severity": "customfield_1"},
            worktypes={"bug": "10007", "other": "10008"},  # other is the sibling we'll read
        )
    )
    desired = TmpDesiredWorkType(alias="bug", name="Bug", description="A bug", field_aliases=("severity",))
    desired_all = TmpDesired(
        project_key="VM",
        fields={"severity": TmpDesiredField(alias="severity", name="Severity", type_key=SelectField.jira_type_id)},
        worktypes={"bug": desired},
    )
    # Empty snapshot: the harvest-from-snapshot step finds nothing.
    snap = TmpSnapshot(snapshot=_empty_snapshot(), layouts={})
    await tmp_set_layout(ctx, "bug", desired, _empty_worktype_layout(), snapshot=snap, desired_all=desired_all)

    body = json.loads(put_route.calls.last.request.content)
    sent = body["issueLayoutConfig"]["items"]
    assert len(sent) == 1
    # Fresh-read item carries the UUID from the live sibling response.
    assert sent[0]["data"]["externalUuid"] == "fresh-uuid"


@pytest.mark.asyncio
@respx.mock
async def test_apply_tmp_plan_layout_items_appear_for_new_worktype_end_to_end():
    """The full end-to-end repro from ISSUE_DRAFT.md TMP-A: a brand-new
    project with one new field and one new work type that declares the
    field. Before the fix, ``apply`` silently wrote an empty layout;
    here the new layout's wire body carries the synthesized item."""
    desired = build_tmp_desired(_make_project())
    snapshot = TmpSnapshot(snapshot=_empty_snapshot())
    state = TmpState()
    changes = plan_tmp(desired, snapshot, state)

    respx.post(GATEWAY_URL).mock(side_effect=_field_create_dispatch())
    respx.get(f"{BASE}/rest/api/3/issuetype/project").mock(return_value=httpx.Response(200, json=[]))
    respx.post(f"{SIMPLIFIED_URL}/project/10001/settings/issuetype").mock(
        return_value=httpx.Response(201, json={"id": "10007", "name": "Bug", "avatarId": 10321, "hierarchyLevel": 0})
    )
    respx.post(GIRA_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {
                    "issueLayoutConfiguration": {
                        "__typename": "JiraIssueLayoutConfigurationResult",
                        "issueLayoutResult": {
                            "id": "layout-x",
                            "name": "VM-Bug",
                            "usageInfo": {
                                "edges": [
                                    {
                                        "currentProject": True,
                                        "node": {
                                            "layoutOwners": [
                                                {
                                                    "__typename": "JiraIssueLayoutIssueTypeOwner",
                                                    "id": "10007",
                                                    "name": "Bug",
                                                    "description": "A bug",
                                                    "avatarId": "10321",
                                                    "iconUrl": "x",
                                                }
                                            ]
                                        },
                                    }
                                ]
                            },
                            "containers": [],
                        },
                        "metadata": {"configuration": {"items": {"nodes": [], "pageInfo": {"hasNextPage": False}}}},
                    }
                }
            },
        )
    )
    put_route = respx.put(f"{ISSUE_LAYOUTS_URL}/layout-x").mock(
        return_value=httpx.Response(
            200,
            json={
                "owners": [
                    {
                        "type": "ISSUE_TYPE",
                        "data": {"id": 10007, "name": "Bug", "description": "A bug", "avatarId": 10321, "iconUrl": "x"},
                    }
                ],
                "issueLayoutConfig": {"items": []},
            },
        )
    )

    ctx = _ctx(state)
    await apply_tmp_plan(ctx, changes, desired, snapshot)

    # Two custom fields declared -> two layout items in the wire body.
    body = json.loads(put_route.calls.last.request.content)
    sent = body["issueLayoutConfig"]["items"]
    assert len(sent) == 2
    sent_field_ids = {item["data"]["key"] for item in sent}
    # Field ids (customfield_1 and customfield_2 from create dispatch) both attached.
    assert sent_field_ids == {"customfield_1", "customfield_2"}


# ── apply_tmp_plan end to end ────────────────────────────────────────
def _field_create_dispatch():
    def _respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        query = body["query"]
        if "Severity" in query:
            return httpx.Response(200, json=_field_response("customfield_1", "Severity"))
        if "Root Cause" in query:
            return httpx.Response(200, json=_field_response("customfield_2", "Root Cause"))
        raise AssertionError(f"unexpected field-create query: {query[:200]!r}")

    return _respond


@pytest.mark.asyncio
@respx.mock
async def test_apply_tmp_plan_end_to_end():
    desired = build_tmp_desired(_make_project())
    snapshot = TmpSnapshot(snapshot=_empty_snapshot())
    state = TmpState()
    changes = plan_tmp(desired, snapshot, state)

    respx.post(GATEWAY_URL).mock(side_effect=_field_create_dispatch())
    respx.get(f"{BASE}/rest/api/3/issuetype/project").mock(return_value=httpx.Response(200, json=[]))
    respx.post(f"{SIMPLIFIED_URL}/project/10001/settings/issuetype").mock(
        return_value=httpx.Response(201, json={"id": "10007", "name": "Bug", "avatarId": 10321, "hierarchyLevel": 0})
    )
    respx.post(GIRA_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {
                    "issueLayoutConfiguration": {
                        "__typename": "JiraIssueLayoutConfigurationResult",
                        "issueLayoutResult": {
                            "id": "layout-x",
                            "name": "VM-Bug",
                            "usageInfo": {
                                "edges": [
                                    {
                                        "currentProject": True,
                                        "node": {
                                            "layoutOwners": [
                                                {
                                                    "__typename": "JiraIssueLayoutIssueTypeOwner",
                                                    "id": "10007",
                                                    "name": "Bug",
                                                    "description": "A bug",
                                                    "avatarId": "10321",
                                                    "iconUrl": "x",
                                                }
                                            ]
                                        },
                                    }
                                ]
                            },
                            "containers": [],
                        },
                        "metadata": {"configuration": {"items": {"nodes": [], "pageInfo": {"hasNextPage": False}}}},
                    }
                }
            },
        )
    )
    respx.put(f"{ISSUE_LAYOUTS_URL}/layout-x").mock(
        return_value=httpx.Response(
            200,
            json={
                "owners": [
                    {
                        "type": "ISSUE_TYPE",
                        "data": {"id": 10007, "name": "Bug", "description": "A bug", "avatarId": 10321, "iconUrl": "x"},
                    }
                ],
                "issueLayoutConfig": {"items": []},
            },
        )
    )

    ctx = _ctx(state)
    await apply_tmp_plan(ctx, changes, desired, snapshot)

    assert ctx.state.fields["severity"] == "customfield_1"
    assert ctx.state.fields["root_cause"] == "customfield_2"
    assert ctx.state.worktypes["bug"] == "10007"
    assert ctx.state.layout_ids["bug"] == "layout-x"


# ── per-op persist (TMP-C fix-forward) ───────────────────────────────
@pytest.mark.asyncio
@respx.mock
async def test_apply_tmp_plan_persists_after_each_state_mutation():
    """``ctx.persist()`` runs once per successful state mutation, so a mid-plan
    failure leaves everything that already wrote to Jira recorded on disk.
    Verifies the callback fires 4 times for the canonical end-to-end plan:
    2 field creates + 1 worktype create + 1 layout write."""
    desired = build_tmp_desired(_make_project())
    snapshot = TmpSnapshot(snapshot=_empty_snapshot())
    state = TmpState()
    changes = plan_tmp(desired, snapshot, state)

    respx.post(GATEWAY_URL).mock(side_effect=_field_create_dispatch())
    respx.get(f"{BASE}/rest/api/3/issuetype/project").mock(return_value=httpx.Response(200, json=[]))
    respx.post(f"{SIMPLIFIED_URL}/project/10001/settings/issuetype").mock(
        return_value=httpx.Response(201, json={"id": "10007", "name": "Bug", "avatarId": 10321, "hierarchyLevel": 0})
    )
    respx.post(GIRA_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {
                    "issueLayoutConfiguration": {
                        "__typename": "JiraIssueLayoutConfigurationResult",
                        "issueLayoutResult": {
                            "id": "layout-x",
                            "name": "VM-Bug",
                            "usageInfo": {
                                "edges": [
                                    {
                                        "currentProject": True,
                                        "node": {
                                            "layoutOwners": [
                                                {
                                                    "__typename": "JiraIssueLayoutIssueTypeOwner",
                                                    "id": "10007",
                                                    "name": "Bug",
                                                    "description": "A bug",
                                                    "avatarId": "10321",
                                                    "iconUrl": "x",
                                                }
                                            ]
                                        },
                                    }
                                ]
                            },
                            "containers": [],
                        },
                        "metadata": {"configuration": {"items": {"nodes": [], "pageInfo": {"hasNextPage": False}}}},
                    }
                }
            },
        )
    )
    respx.put(f"{ISSUE_LAYOUTS_URL}/layout-x").mock(
        return_value=httpx.Response(
            200,
            json={
                "owners": [
                    {
                        "type": "ISSUE_TYPE",
                        "data": {"id": 10007, "name": "Bug", "description": "A bug", "avatarId": 10321, "iconUrl": "x"},
                    }
                ],
                "issueLayoutConfig": {"items": []},
            },
        )
    )

    checkpoints: list[TmpState] = []

    def _on_change() -> None:
        # Capture a copy of the state at each checkpoint so the assertion
        # below sees the cumulative-progress signal the CLI relies on.
        checkpoints.append(
            TmpState(
                fields=dict(state.fields),
                worktypes=dict(state.worktypes),
                layout_ids=dict(state.layout_ids),
            )
        )

    ctx = _ctx(state)
    ctx.on_state_changed = _on_change
    await apply_tmp_plan(ctx, changes, desired, snapshot)

    assert len(checkpoints) == 4
    # Each checkpoint reflects one more mutation than the previous one.
    assert checkpoints[0].fields == {"severity": "customfield_1"}
    assert "root_cause" not in checkpoints[0].fields
    assert checkpoints[1].fields == {"severity": "customfield_1", "root_cause": "customfield_2"}
    assert "bug" not in checkpoints[1].worktypes
    assert checkpoints[2].worktypes == {"bug": "10007"}
    assert "bug" not in checkpoints[2].layout_ids
    assert checkpoints[3].layout_ids == {"bug": "layout-x"}


@pytest.mark.asyncio
@respx.mock
async def test_apply_tmp_plan_state_survives_mid_plan_failure():
    """If an op raises mid-plan, every prior mutation is reflected in
    ``ctx.state`` AND each prior op's ``on_state_changed`` already ran --
    exactly the signal the CLI needs to checkpoint the file. The retry
    below then plans against the updated state and produces no duplicate
    work, which is the fix-forward contract."""
    desired = build_tmp_desired(_make_project())
    snapshot = TmpSnapshot(snapshot=_empty_snapshot())
    state = TmpState()
    changes = plan_tmp(desired, snapshot, state)

    # First field create succeeds, second fails. Subsequent routes are
    # unreachable on this run; registering them keeps the test honest.
    def _field_dispatch(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if "Severity" in body["query"]:
            return httpx.Response(200, json=_field_response("customfield_1", "Severity"))
        if "Root Cause" in body["query"]:
            return httpx.Response(500, json={"errors": [{"message": "boom"}]})
        raise AssertionError(f"unexpected query: {body['query'][:80]!r}")

    respx.post(GATEWAY_URL).mock(side_effect=_field_dispatch)
    respx.post(f"{SIMPLIFIED_URL}/project/10001/settings/issuetype").mock(
        return_value=httpx.Response(201, json={"id": "10007", "name": "Bug", "avatarId": 10321, "hierarchyLevel": 0})
    )

    checkpoints: list[TmpState] = []
    ctx = _ctx(state)

    def _on_change() -> None:
        checkpoints.append(
            TmpState(
                fields=dict(state.fields),
                worktypes=dict(state.worktypes),
                layout_ids=dict(state.layout_ids),
            )
        )

    ctx.on_state_changed = _on_change
    with pytest.raises(TransportError):
        await apply_tmp_plan(ctx, changes, desired, snapshot)

    # First field was committed AND persisted; second was neither.
    assert state.fields == {"severity": "customfield_1"}
    assert "root_cause" not in state.fields
    assert state.worktypes == {}
    assert state.layout_ids == {}
    assert len(checkpoints) == 1

    # Retry sees the prior success and plans no duplicate work for it.
    # The retry plan runs against a fresh reflect, which now sees the
    # field the first run created (M17's dead-mapping recovery keys off a
    # full snapshot, so plan must get a complete one).
    retry_snap = _empty_snapshot()
    retry_snap.custom_fields["customfield_1"] = CustomFieldSnapshot(
        id="customfield_1",
        name="Severity",
        type_id=SelectField.jira_type_id,
    )
    changes_retry = plan_tmp(desired, TmpSnapshot(snapshot=retry_snap), state)
    assert CreateField("severity") not in changes_retry
    assert CreateField("root_cause") in changes_retry  # still missing


# ── Tracked field deleted in Jira recovers instead of dead-ending (M17) ──
def test_plan_tmp_recovers_tracked_field_whose_id_vanished():
    """A field deleted by hand in Jira leaves a stale state mapping; the
    plan used to emit UpdateField against the dead id, aborting
    identically on every run. Now it re-binds via the adoption scan or
    creates fresh."""
    desired = build_tmp_desired(_make_project())
    snapshot = TmpSnapshot(snapshot=_empty_snapshot())  # nothing in Jira
    state = TmpState(fields={"severity": "customfield_1"})
    changes = plan_tmp(desired, snapshot, state)
    assert UpdateField("severity") not in changes
    assert DeleteField("severity") not in changes
    assert CreateField("severity") in changes  # nothing same-name to adopt


def test_plan_tmp_rebinds_desired_field_to_live_same_name_field():
    desired = build_tmp_desired(_make_project())
    snap = _empty_snapshot()
    snap.custom_fields["customfield_9"] = CustomFieldSnapshot(
        id="customfield_9",
        name="Severity",
        type_id=SelectField.jira_type_id,
        options={"S1": "opt-1", "S2": "opt-2"},
    )
    snapshot = TmpSnapshot(snapshot=snap)
    state = TmpState(fields={"severity": "customfield_1"})  # stale dead mapping
    changes = plan_tmp(desired, snapshot, state)
    assert AdoptField("severity", "customfield_9") in changes
    assert UpdateField("severity") not in changes  # name/type/options match


def test_plan_tmp_dead_mapping_with_allow_delete_drops_bookkeeping():
    """--allow-delete on a field whose id is already gone from Jira must
    not DELETE the dead id (that aborts every run); only the state
    mapping needs removal."""
    desired = TmpDesired(project_key="VM")
    state = TmpState(fields={"gone": "customfield_9"})
    snapshot = TmpSnapshot(snapshot=_empty_snapshot())
    changes = plan_tmp(desired, snapshot, state, allow_delete=True)
    assert changes == [DropFieldMapping("gone")]


def test_plan_tmp_recovers_tracked_worktype_whose_id_vanished():
    """A work type deleted by hand in Jira leaves a stale state mapping.
    The plan used to emit SetLayout against the dead id, and apply then
    read that layout and aborted on every run. Re-create instead."""
    desired = build_tmp_desired(_make_project())
    snap = _empty_snapshot()
    snap.custom_fields["customfield_1"] = CustomFieldSnapshot(
        id="customfield_1", name="Severity", type_id=SelectField.jira_type_id, options={"S1": "1", "S2": "2"}
    )
    snap.custom_fields["customfield_2"] = CustomFieldSnapshot(
        id="customfield_2", name="Root Cause", type_id=TextField.jira_type_id, options={}
    )
    snapshot = TmpSnapshot(snapshot=snap)  # work type 10007 is gone from Jira
    state = TmpState(
        fields={"severity": "customfield_1", "root_cause": "customfield_2"},
        worktypes={"bug": "10007"},
    )
    changes = plan_tmp(desired, snapshot, state)
    assert CreateWorkType("bug") in changes
    assert SetLayout("bug") in changes
    assert DeleteWorkType("bug") not in changes


def test_plan_tmp_dead_worktype_with_allow_delete_drops_bookkeeping():
    """--allow-delete on a work type whose id is already gone from Jira
    must not DELETE the dead id. Only the state mapping remains."""
    desired = TmpDesired(project_key="VM")
    state = TmpState(worktypes={"gone_wt": "10099"}, layout_ids={"gone_wt": "layout-gone"})
    snapshot = TmpSnapshot(snapshot=_empty_snapshot())
    changes = plan_tmp(desired, snapshot, state, allow_delete=True)
    assert changes == [DropWorkTypeMapping("gone_wt")]


@pytest.mark.asyncio
@respx.mock
async def test_upsert_worktype_rebinds_stale_mapping_to_same_name_worktype():
    """Hand-deleted id, but a same-name work type is still in the project:
    adopt that live id instead of creating a duplicate."""
    create_route = respx.post(f"{SIMPLIFIED_URL}/project/10001/settings/issuetype").mock(
        return_value=httpx.Response(201, json={"id": "10099", "name": "Bug", "hierarchyLevel": 0})
    )
    state = TmpState(worktypes={"bug": "10007"})
    ctx = _ctx(state)
    desired = TmpDesiredWorkType(alias="bug", name="Bug", description="A bug", field_aliases=())
    with patch.object(
        ctx.dialect, "list_worktypes", return_value=[IssueTypeSnapshot(id="10008", name="Bug", project_scoped=True)]
    ):
        await tmp_upsert_worktype(ctx, desired)
    assert state.worktypes["bug"] == "10008"
    assert not create_route.called


@pytest.mark.asyncio
@respx.mock
async def test_upsert_worktype_recreates_when_stale_mapping_has_no_match():
    create_route = respx.post(f"{SIMPLIFIED_URL}/project/10001/settings/issuetype").mock(
        return_value=httpx.Response(201, json={"id": "10099", "name": "Bug", "hierarchyLevel": 0})
    )
    state = TmpState(worktypes={"bug": "10007"})
    ctx = _ctx(state)
    desired = TmpDesiredWorkType(alias="bug", name="Bug", description="A bug", field_aliases=())
    with patch.object(ctx.dialect, "list_worktypes", return_value=[]):
        await tmp_upsert_worktype(ctx, desired)
    assert state.worktypes["bug"] == "10099"
    assert create_route.called


def test_plan_tmp_live_worktype_without_layout_still_sets_layout():
    """A work type reflect listed but whose layout was not loaded is still
    live. Recreating it would duplicate the issue type."""
    desired = build_tmp_desired(_make_project())
    snap = _empty_snapshot()
    snap.custom_fields["customfield_1"] = CustomFieldSnapshot(
        id="customfield_1", name="Severity", type_id=SelectField.jira_type_id, options={"S1": "1", "S2": "2"}
    )
    snap.custom_fields["customfield_2"] = CustomFieldSnapshot(
        id="customfield_2", name="Root Cause", type_id=TextField.jira_type_id, options={}
    )
    snap.issuetypes["10007"] = IssueTypeSnapshot(id="10007", name="Bug", project_scoped=True)
    snapshot = TmpSnapshot(snapshot=snap)
    state = TmpState(
        fields={"severity": "customfield_1", "root_cause": "customfield_2"},
        worktypes={"bug": "10007"},
    )
    changes = plan_tmp(desired, snapshot, state)
    assert CreateWorkType("bug") not in changes
    assert SetLayout("bug") in changes


@pytest.mark.asyncio
async def test_apply_tmp_plan_drops_dead_worktype_mapping():
    desired = TmpDesired(project_key="VM")
    snapshot = TmpSnapshot(snapshot=_empty_snapshot())
    state = TmpState(worktypes={"gone_wt": "10099"}, layout_ids={"gone_wt": "layout-gone"})
    ctx = _ctx(state)
    await apply_tmp_plan(ctx, [DropWorkTypeMapping("gone_wt")], desired, snapshot)
    assert state.worktypes == {}
    assert state.layout_ids == {}


@pytest.mark.asyncio
@respx.mock
async def test_apply_tmp_plan_recreates_hand_deleted_worktype():
    """Apply used to read the stale work-type id and abort. It now creates
    a replacement and writes that work type's layout."""
    desired = build_tmp_desired(_make_project())
    snap = _empty_snapshot()
    snap.custom_fields["customfield_1"] = CustomFieldSnapshot(
        id="customfield_1", name="Severity", type_id=SelectField.jira_type_id, options={"S1": "1", "S2": "2"}
    )
    snap.custom_fields["customfield_2"] = CustomFieldSnapshot(
        id="customfield_2", name="Root Cause", type_id=TextField.jira_type_id, options={}
    )
    snapshot = TmpSnapshot(snapshot=snap)
    state = TmpState(
        fields={"severity": "customfield_1", "root_cause": "customfield_2"},
        worktypes={"bug": "10007"},
        layout_ids={"bug": "layout-old"},
    )
    changes = plan_tmp(desired, snapshot, state)

    respx.get(f"{BASE}/rest/api/3/issuetype/project").mock(return_value=httpx.Response(200, json=[]))
    respx.post(f"{SIMPLIFIED_URL}/project/10001/settings/issuetype").mock(
        return_value=httpx.Response(201, json={"id": "10099", "name": "Bug", "avatarId": 10321, "hierarchyLevel": 0})
    )
    respx.post(GIRA_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {
                    "issueLayoutConfiguration": {
                        "__typename": "JiraIssueLayoutConfigurationResult",
                        "issueLayoutResult": {
                            "id": "layout-new",
                            "name": "VM-Bug",
                            "usageInfo": {
                                "edges": [
                                    {
                                        "currentProject": True,
                                        "node": {
                                            "layoutOwners": [
                                                {
                                                    "__typename": "JiraIssueLayoutIssueTypeOwner",
                                                    "id": "10099",
                                                    "name": "Bug",
                                                    "description": "A bug",
                                                    "avatarId": "10321",
                                                    "iconUrl": "x",
                                                }
                                            ]
                                        },
                                    }
                                ]
                            },
                            "containers": [],
                        },
                        "metadata": {"configuration": {"items": {"nodes": [], "pageInfo": {"hasNextPage": False}}}},
                    }
                }
            },
        )
    )
    put_route = respx.put(f"{ISSUE_LAYOUTS_URL}/layout-new").mock(
        return_value=httpx.Response(
            200,
            json={
                "owners": [
                    {
                        "type": "ISSUE_TYPE",
                        "data": {
                            "id": 10099,
                            "name": "Bug",
                            "description": "A bug",
                            "avatarId": 10321,
                            "iconUrl": "x",
                        },
                    }
                ],
                "issueLayoutConfig": {"items": []},
            },
        )
    )

    ctx = _ctx(state)
    await apply_tmp_plan(ctx, changes, desired, snapshot)
    assert state.worktypes["bug"] == "10099"
    assert state.layout_ids["bug"] == "layout-new"
    assert put_route.called


# ── Field drift now covers description and type (M18) ────────────────
def test_plan_tmp_detects_description_drift():
    desired = build_tmp_desired(_make_project())
    snap = _empty_snapshot()
    snap.custom_fields["customfield_1"] = CustomFieldSnapshot(
        id="customfield_1",
        name="Severity",
        type_id=SelectField.jira_type_id,
        options={"S1": "opt-1", "S2": "opt-2"},
        description="Legacy description",  # schema declares none -> drifted
    )
    snapshot = TmpSnapshot(snapshot=snap)
    state = TmpState(fields={"severity": "customfield_1"})
    changes = plan_tmp(desired, snapshot, state)
    assert UpdateField("severity") in changes


def test_plan_tmp_raises_when_tracked_field_type_changed():
    """A field's type cannot change in place under the same alias; the
    old code silently compared nothing and never pushed the change."""
    desired = build_tmp_desired(_make_project())
    snap = _empty_snapshot()
    snap.custom_fields["customfield_1"] = CustomFieldSnapshot(
        id="customfield_1",
        name="Severity",
        type_id=TextField.jira_type_id,  # schema: select
        options={},
    )
    snapshot = TmpSnapshot(snapshot=snap)
    state = TmpState(fields={"severity": "customfield_1"})
    with pytest.raises(ConfigurationError, match="type"):
        plan_tmp(desired, snapshot, state)


# ── Work-type create is recoverable (M19) ────────────────────────────
def test_worktype_external_uuid_is_deterministic():
    assert _worktype_external_uuid("p1", "bug") == _worktype_external_uuid("p1", "bug")
    assert _worktype_external_uuid("p1", "bug") != _worktype_external_uuid("p2", "bug")


@pytest.mark.asyncio
@respx.mock
async def test_upsert_worktype_adopts_existing_same_name_worktype():
    """A create whose response was lost (or a crash before persist) left
    the work type in Jira untracked; the next run used to duplicate it."""
    create_route = respx.post(f"{SIMPLIFIED_URL}/project/10001/settings/issuetype").mock(
        return_value=httpx.Response(201, json={"id": "10099", "name": "Bug", "hierarchyLevel": 0})
    )
    state = TmpState()
    ctx = _ctx(state)
    desired = TmpDesiredWorkType(alias="bug", name="Bug", description="A bug", field_aliases=())
    with patch.object(
        ctx.dialect, "list_worktypes", return_value=[IssueTypeSnapshot(id="10007", name="Bug", project_scoped=True)]
    ):
        await tmp_upsert_worktype(ctx, desired)
    assert state.worktypes["bug"] == "10007"
    assert not create_route.called


@pytest.mark.asyncio
@respx.mock
async def test_upsert_worktype_sends_deterministic_external_uuid():
    """Same (project, alias) must re-send the same externalUuid so the
    server can dedup a re-run after a lost response (M19)."""
    create_route = respx.post(f"{SIMPLIFIED_URL}/project/10001/settings/issuetype").mock(
        return_value=httpx.Response(201, json={"id": "10007", "name": "Bug", "hierarchyLevel": 0})
    )
    ctx = _ctx(TmpState())
    desired = TmpDesiredWorkType(alias="bug", name="Bug", description="A bug", field_aliases=())
    with patch.object(ctx.dialect, "list_worktypes", return_value=[]):
        await tmp_upsert_worktype(ctx, desired)

    body = json.loads(create_route.calls.last.request.content)
    assert body["externalUuid"] == _worktype_external_uuid("proj-uuid-1", "bug")


# ── L26: same-run rename must reach the layout write ─────────────────
def test_patch_renamed_items_updates_stale_names_in_layout():
    """SetLayout is a full-replacement PUT and the server echoes data.name
    back; a rename earlier in the same run must patch the item name or the
    layout reinstates the old display name."""
    item_old = TmpLayoutItem(
        field_id="customfield_1",
        key="customfield_1",
        name="Old Name",
        type_key=SelectField.jira_type_id,
        custom=True,
        global_=False,
        required=False,
        section="primary",
        position=0,
        external_uuid="u1",
        description="",
        operations={},
        provider={},
    )
    other = TmpLayoutItem(
        field_id="customfield_2",
        key="customfield_2",
        name="Untouched",
        type_key=SelectField.jira_type_id,
        custom=True,
        global_=False,
        required=False,
        section="primary",
        position=100,
        external_uuid="u2",
        description="",
        operations={},
        provider={},
    )
    layout = TmpLayout(
        layout_id="l1",
        owner=TmpLayoutOwner(id="10007", name="Bug", description="", avatar_id="1", icon_url="x"),
        items=(item_old, other),
    )
    patched = _patch_renamed_items(layout, {"customfield_1": "New Name"})
    names = {i.field_id: i.name for i in patched.items}
    assert names == {"customfield_1": "New Name", "customfield_2": "Untouched"}
    # Patchless ids are the original objects (positions untouched).
    assert patched.items[1] is other
