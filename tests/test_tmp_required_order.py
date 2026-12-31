"""Team-managed required flags and declared field order."""

from typing import Annotated, ClassVar

import pytest

from stint import CustomField, FieldConfiguration, IssueType, Project
from stint.dialects.jira.tmp.desired import TmpDesiredWorkType, build_tmp_desired
from stint.dialects.jira.tmp.models import TmpLayout, TmpLayoutItem, TmpLayoutOwner, TmpProjectContext
from stint.dialects.jira.tmp.ops import TmpApplyContext, _order_managed_items, tmp_set_layout
from stint.dialects.jira.tmp.reconcile import SetLayout, _layout_drifted, plan_tmp
from stint.dialects.jira.tmp.state import TmpState
from stint.exceptions import ConfigurationError
from stint.fields import TextField
from stint.state.snapshot import CustomFieldSnapshot, ServerInfoSnapshot, Snapshot


def _item(
    field_id: str,
    *,
    name: str,
    custom: bool = True,
    global_: bool = False,
    required: bool = False,
    position: int = 100,
    can_modify_required: bool | None = True,
    key: str | None = None,
) -> TmpLayoutItem:
    operations: dict[str, object] = {}
    if can_modify_required is not None:
        operations["canModifyRequired"] = can_modify_required
    return TmpLayoutItem(
        field_id=field_id,
        key=key or field_id,
        name=name,
        type_key=TextField.jira_type_id if custom else field_id,
        custom=custom,
        global_=global_,
        required=required,
        section="primary",
        position=position,
        external_uuid=f"uuid-{field_id}",
        description="",
        operations=operations,
        provider={},
    )


def _layout(*items: TmpLayoutItem) -> TmpLayout:
    return TmpLayout(
        layout_id="layout-1",
        owner=TmpLayoutOwner(id="10007", name="Task", description="", avatar_id="1", icon_url="x"),
        items=items,
    )


class _CapturingDialect:
    def __init__(self) -> None:
        self.written: TmpLayout | None = None

    async def write_layout(self, *, project_id: str, issuetype_id: int, layout: TmpLayout) -> TmpLayout:
        self.written = layout
        return layout


def _ctx(dialect: _CapturingDialect) -> TmpApplyContext:
    from typing import cast

    from stint.dialects.jira.tmp.dialect import TmpDialect

    return TmpApplyContext(
        dialect=cast("TmpDialect", dialect),
        project=TmpProjectContext(
            cloud_id="cloud-1",
            project_id="10001",
            project_uuid="proj-uuid-1",
            key="TMP",
            name="TMP",
        ),
        state=TmpState(fields={"alpha": "customfield_1", "beta": "customfield_2"}, worktypes={"task": "10007"}),
    )


def test_build_tmp_desired_reads_required_from_field_configuration():
    alpha_field = CustomField(alias="alpha_req", name="Alpha", type=TextField)
    beta_field = CustomField(alias="beta_req", name="Beta", type=TextField)
    fc = FieldConfiguration(alias="task_req", name="Task required", required=[beta_field, "Summary"])

    class Task(IssueType):
        __alias__ = "task_req"
        __field_configuration__ = fc
        summary: str
        beta: Annotated[str | None, beta_field] = None
        alpha: Annotated[str | None, alpha_field] = None

    class Team(Project):
        __key__ = "TMPREQ"
        __style__ = "team-managed"
        __issuetypes__: ClassVar[list] = [Task]

    desired = build_tmp_desired(Team)
    worktype = desired.worktypes["task_req"]
    assert worktype.field_aliases == ("beta_req", "alpha_req")
    assert worktype.required_aliases == ("beta_req",)
    assert worktype.required_system == ("Summary",)


def test_build_tmp_desired_rejects_required_field_not_on_work_type():
    alpha_field = CustomField(alias="alpha_off", name="Alpha", type=TextField)
    stray = CustomField(alias="stray_off", name="Stray", type=TextField)
    fc = FieldConfiguration(alias="task_off", name="Task required", required=[stray])

    class Task(IssueType):
        __alias__ = "task_off"
        __field_configuration__ = fc
        alpha: Annotated[str | None, alpha_field] = None

    class Team(Project):
        __key__ = "TMPOFF"
        __style__ = "team-managed"
        __issuetypes__: ClassVar[list] = [Task]

    with pytest.raises(ConfigurationError, match="not on the work type"):
        build_tmp_desired(Team)


def test_layout_drift_detects_declared_order():
    desired = TmpDesiredWorkType(alias="task", name="Task", field_aliases=("beta", "alpha"))
    layout = _layout(
        _item("customfield_1", name="Alpha", position=100),
        _item("customfield_2", name="Beta", position=200),
    )
    field_ids = {"alpha": "customfield_1", "beta": "customfield_2"}
    assert _layout_drifted(layout, desired, {"customfield_1", "customfield_2"}, field_ids=field_ids) is True
    matching = TmpDesiredWorkType(alias="task", name="Task", field_aliases=("alpha", "beta"))
    assert _layout_drifted(layout, matching, {"customfield_1", "customfield_2"}, field_ids=field_ids) is False


def test_layout_drift_detects_required_when_declared():
    desired = TmpDesiredWorkType(
        alias="task",
        name="Task",
        field_aliases=("alpha",),
        required_aliases=("alpha",),
    )
    layout = _layout(_item("customfield_1", name="Alpha", required=False))
    field_ids = {"alpha": "customfield_1"}
    assert _layout_drifted(layout, desired, {"customfield_1"}, field_ids=field_ids) is True
    required_layout = _layout(_item("customfield_1", name="Alpha", required=True))
    assert _layout_drifted(required_layout, desired, {"customfield_1"}, field_ids=field_ids) is False


def test_layout_drift_ignores_required_when_unmanaged():
    desired = TmpDesiredWorkType(alias="task", name="Task", field_aliases=("alpha",))
    layout = _layout(_item("customfield_1", name="Alpha", required=True))
    assert _layout_drifted(layout, desired, {"customfield_1"}, field_ids={"alpha": "customfield_1"}) is False


def test_layout_drift_skips_fields_that_cannot_change_required():
    desired = TmpDesiredWorkType(
        alias="task",
        name="Task",
        field_aliases=("alpha",),
        required_aliases=(),
        required_system=(),
    )
    layout = _layout(
        _item(
            "summary",
            name="Summary",
            custom=False,
            global_=True,
            required=True,
            can_modify_required=False,
            key="summary",
        ),
        _item("customfield_1", name="Alpha", required=False),
    )
    assert _layout_drifted(layout, desired, {"customfield_1"}, field_ids={"alpha": "customfield_1"}) is False


def test_plan_tmp_sets_layout_when_order_drifts():
    alpha_field = CustomField(alias="alpha_plan", name="Alpha", type=TextField)
    beta_field = CustomField(alias="beta_plan", name="Beta", type=TextField)

    class Task(IssueType):
        __alias__ = "task_plan"
        __title__ = "Task"
        beta: Annotated[str | None, beta_field] = None
        alpha: Annotated[str | None, alpha_field] = None

    class Team(Project):
        __key__ = "TMPPLN"
        __style__ = "team-managed"
        __issuetypes__: ClassVar[list] = [Task]

    desired = build_tmp_desired(Team)
    snap = Snapshot(server_info=ServerInfoSnapshot(deployment_type="Cloud", version="x", base_url="https://example"))
    snap.custom_fields["customfield_1"] = CustomFieldSnapshot(
        id="customfield_1", name="Alpha", type_id=TextField.jira_type_id
    )
    snap.custom_fields["customfield_2"] = CustomFieldSnapshot(
        id="customfield_2", name="Beta", type_id=TextField.jira_type_id
    )
    from stint.dialects.jira.tmp.models import TmpSnapshot

    layout = _layout(
        _item("customfield_1", name="Alpha", position=100),
        _item("customfield_2", name="Beta", position=200),
    )
    snapshot = TmpSnapshot(snapshot=snap, layouts={"10007": layout})
    state = TmpState(
        fields={"alpha_plan": "customfield_1", "beta_plan": "customfield_2"},
        worktypes={"task_plan": "10007"},
    )
    changes = plan_tmp(desired, snapshot, state)
    assert SetLayout("task_plan") in changes


@pytest.mark.asyncio
async def test_tmp_set_layout_writes_declared_order_and_required():
    dialect = _CapturingDialect()
    ctx = _ctx(dialect)
    current = _layout(
        _item("summary", name="Summary", custom=False, global_=True, required=True, position=100, key="summary"),
        _item("customfield_1", name="Alpha", position=200, required=False),
        _item("customfield_2", name="Beta", position=300, required=False),
    )
    desired = TmpDesiredWorkType(
        alias="task",
        name="Task",
        field_aliases=("beta", "alpha"),
        required_aliases=("beta",),
        required_system=("Summary",),
    )
    await tmp_set_layout(ctx, "task", desired, current)
    assert dialect.written is not None
    managed = [item for item in dialect.written.items if item.custom and not item.global_]
    assert [item.field_id for item in managed] == ["customfield_2", "customfield_1"]
    by_id = {item.field_id: item for item in dialect.written.items}
    assert by_id["customfield_2"].required is True
    assert by_id["customfield_1"].required is False
    assert by_id["summary"].required is True
    assert by_id["summary"].position == 100


@pytest.mark.asyncio
async def test_tmp_set_layout_keeps_unmanaged_required_on_existing_fields():
    dialect = _CapturingDialect()
    ctx = _ctx(dialect)
    current = _layout(_item("customfield_1", name="Alpha", required=True, position=100))
    desired = TmpDesiredWorkType(alias="task", name="Task", field_aliases=("alpha",))
    await tmp_set_layout(ctx, "task", desired, current)
    assert dialect.written is not None
    kept = next(item for item in dialect.written.items if item.field_id == "customfield_1")
    assert kept.required is True


def test_layout_drift_detects_membership_mismatch():
    desired = TmpDesiredWorkType(alias="task", name="Task", field_aliases=("alpha",))
    layout = _layout(_item("customfield_1", name="Alpha"), _item("customfield_2", name="Beta"))
    assert _layout_drifted(layout, desired, {"customfield_1"}, field_ids={"alpha": "customfield_1"}) is True


def test_order_managed_items_handles_empty_unmapped_duplicate_and_leftover():
    desired = TmpDesiredWorkType(alias="task", name="Task", field_aliases=("missing", "alpha", "alpha"))
    system_only = [_item("summary", name="Summary", custom=False, global_=True, key="summary")]
    assert _order_managed_items(system_only, desired, {"alpha": "customfield_1"}) == system_only
    leftover = _item("customfield_9", name="Leftover", position=300)
    items = [
        _item("customfield_1", name="Alpha", position=100),
        leftover,
    ]
    ordered = _order_managed_items(items, desired, {"alpha": "customfield_1"})
    managed = [item.field_id for item in ordered if item.custom and not item.global_]
    assert managed == ["customfield_1", "customfield_9"]


@pytest.mark.asyncio
async def test_tmp_set_layout_preserves_required_when_jira_forbids_change():
    dialect = _CapturingDialect()
    ctx = _ctx(dialect)
    current = _layout(
        _item(
            "summary",
            name="Summary",
            custom=False,
            global_=True,
            required=True,
            can_modify_required=False,
            key="summary",
        ),
        _item("customfield_1", name="Alpha", required=False, position=200),
    )
    desired = TmpDesiredWorkType(
        alias="task",
        name="Task",
        field_aliases=("alpha",),
        required_aliases=(),
        required_system=(),
    )
    await tmp_set_layout(ctx, "task", desired, current)
    assert dialect.written is not None
    summary = next(item for item in dialect.written.items if item.key == "summary")
    assert summary.required is True
    alpha = next(item for item in dialect.written.items if item.field_id == "customfield_1")
    assert alpha.required is False


def test_layout_drift_matches_required_system_name_and_custom_key():
    desired = TmpDesiredWorkType(
        alias="task",
        name="Task",
        field_aliases=("alpha",),
        required_aliases=("alpha",),
        required_system=("Reporter",),
    )
    layout = _layout(
        _item(
            "reporter",
            name="Reporter",
            custom=False,
            global_=True,
            required=True,
            key="reporter",
        ),
        _item("customfield_1", name="Alpha", required=True, key="customfield_1"),
    )
    assert (
        _layout_drifted(
            layout,
            desired,
            {"customfield_1"},
            field_ids={"alpha": "customfield_1"},
        )
        is False
    )
