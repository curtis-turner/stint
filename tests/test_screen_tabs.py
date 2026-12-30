"""Named screen tabs, field removal, and Screen(tabs=) declarations."""

from __future__ import annotations

import httpx
import pytest
import respx

from stint import PATAuth, Screen, ScreenTab, StateFile, create_engine, op
from stint.autogen.desired import DesiredScreen, DesiredScreenTab, DesiredSnapshot, build_desired_snapshot
from stint.autogen.diff import (
    AddScreenTab,
    AddScreenTabField,
    RemoveScreenTab,
    RemoveScreenTabField,
    diff,
)
from stint.engine import Engine
from stint.exceptions import ConfigurationError, NotFoundError
from stint.migrations.context import MigrationContext, reset_context, set_context
from stint.state.file import CustomFieldMapping, ScreenMapping
from stint.state.snapshot import ScreenSnapshot, ScreenTabSnapshot, ServerInfoSnapshot, Snapshot

BASE = "https://jira.example.com"
CLOUD_ROOT = f"{BASE}/rest/api/3"


def _cloud_engine() -> Engine:
    return create_engine(f"jira_cloud+{BASE}", auth=PATAuth("tok"))


async def _run_in_ctx(engine: Engine, state: StateFile, body) -> object:
    ctx = MigrationContext(engine=engine, state=state, direction="upgrade")
    token = set_context(ctx)
    try:
        return await body()
    finally:
        reset_context(token)


def _snap_with_screen(tabs: tuple[ScreenTabSnapshot, ...]) -> Snapshot:
    snap = Snapshot(server_info=ServerInfoSnapshot(deployment_type="Cloud", version="1", base_url="x"))
    snap.screens["scr-1"] = ScreenSnapshot(id="scr-1", name="TRK Edit", tabs=tabs)
    return snap


def test_screen_fields_form_synthesizes_implicit_fields_tab():
    screen = Screen(alias="edit", name="Edit", fields=["Summary", "Description"])
    assert screen._explicit_tabs is False
    assert [tab.name for tab in screen.tabs] == ["Fields"]
    assert screen.tabs[0].fields == ["Summary", "Description"]
    desired = build_desired_snapshot()
    assert desired.screens["edit"].explicit_tabs is False
    assert desired.screens["edit"].tabs[0].name == "Fields"
    assert desired.screens["edit"].tabs[0].field_refs == ("Summary", "Description")


def test_screen_tabs_form_flattens_fields_and_marks_explicit():
    screen = Screen(
        alias="view",
        name="View",
        tabs=[
            ScreenTab(name="Details", fields=["Summary"]),
            ScreenTab(name="Dates", fields=["Created"]),
        ],
    )
    assert screen._explicit_tabs is True
    assert screen.fields == ["Summary", "Created"]
    desired = build_desired_snapshot()
    assert desired.screens["view"].explicit_tabs is True
    assert [tab.name for tab in desired.screens["view"].tabs] == ["Details", "Dates"]


def test_screen_rejects_fields_and_tabs_together():
    with pytest.raises(ValueError, match="fields= or tabs="):
        Screen(alias="bad", name="Bad", fields=["Summary"], tabs=[ScreenTab(name="Details")])


def test_screen_rejects_duplicate_tab_names_and_fields():
    with pytest.raises(ValueError, match="more than once"):
        Screen(
            alias="dup_tab",
            name="Dup",
            tabs=[ScreenTab(name="Details"), ScreenTab(name="Details")],
        )
    with pytest.raises(ValueError, match="more than one tab"):
        Screen(
            alias="dup_field",
            name="Dup",
            tabs=[
                ScreenTab(name="A", fields=["Summary"]),
                ScreenTab(name="B", fields=["Summary"]),
            ],
        )
    with pytest.raises(ValueError, match="ScreenTab"):
        ScreenTab(name="")


def test_create_desired_screen_emits_every_declared_tab():
    desired = DesiredSnapshot()
    desired.screens["view"] = DesiredScreen(
        alias="view",
        name="View",
        description="",
        tabs=(
            DesiredScreenTab(name="Details", field_refs=("Summary",)),
            DesiredScreenTab(name="Dates", field_refs=("Created",)),
        ),
        explicit_tabs=True,
    )
    result = diff(desired=desired, snapshot=_snap_with_screen(()), state=StateFile(env="dev", jira_url="x"))
    tabs = [c.tab_name for c in result.changes if isinstance(c, AddScreenTab)]
    fields = [(c.tab_name, c.field_alias) for c in result.changes if isinstance(c, AddScreenTabField)]
    assert tabs == ["Details", "Dates"]
    assert fields == [("Details", "Summary"), ("Dates", "Created")]


def test_named_tab_missing_field_adds_onto_that_tab():
    desired = DesiredSnapshot()
    desired.screens["trk_edit"] = DesiredScreen(
        alias="trk_edit",
        name="TRK Edit",
        description="",
        tabs=(DesiredScreenTab(name="Details", field_refs=("Summary", "Assignee")),),
        explicit_tabs=True,
    )
    state = StateFile(env="dev", jira_url="https://x.example.com")
    state.screens["trk_edit"] = ScreenMapping(id="scr-1", tab_ids={"Details": "t1"})
    result = diff(
        desired=desired,
        snapshot=_snap_with_screen((ScreenTabSnapshot(id="t1", name="Details", fields=("summary",)),)),
        state=state,
    )
    adds = [c for c in result.changes if isinstance(c, AddScreenTabField)]
    assert [(c.tab_name, c.field_alias) for c in adds] == [("Details", "Assignee")]
    assert not any(isinstance(c, AddScreenTab) for c in result.changes)


def test_missing_named_tab_is_added_before_its_fields():
    desired = DesiredSnapshot()
    desired.screens["trk_edit"] = DesiredScreen(
        alias="trk_edit",
        name="TRK Edit",
        description="",
        tabs=(
            DesiredScreenTab(name="Details", field_refs=("Summary",)),
            DesiredScreenTab(name="Dates", field_refs=("Created",)),
        ),
        explicit_tabs=True,
    )
    state = StateFile(env="dev", jira_url="https://x.example.com")
    state.screens["trk_edit"] = ScreenMapping(id="scr-1")
    result = diff(
        desired=desired,
        snapshot=_snap_with_screen((ScreenTabSnapshot(id="t1", name="Details", fields=("summary",)),)),
        state=state,
    )
    assert any(isinstance(c, AddScreenTab) and c.tab_name == "Dates" for c in result.changes)
    adds = [c for c in result.changes if isinstance(c, AddScreenTabField)]
    assert [(c.tab_name, c.field_alias) for c in adds] == [("Dates", "Created")]


def test_dropped_screen_field_warns_without_allow_delete_and_emits_with_it():
    desired = DesiredSnapshot()
    desired.screens["trk_edit"] = DesiredScreen(
        alias="trk_edit",
        name="TRK Edit",
        description="",
        tabs=(DesiredScreenTab(name="Fields", field_refs=("Summary",)),),
    )
    state = StateFile(env="dev", jira_url="https://x.example.com")
    state.screens["trk_edit"] = ScreenMapping(id="scr-1")
    snap = _snap_with_screen((ScreenTabSnapshot(id="t1", name="Fields", fields=("summary", "assignee")),))
    warned = diff(desired=desired, snapshot=snap, state=state, allow_delete=False)
    assert not any(isinstance(c, RemoveScreenTabField) for c in warned.changes)
    assert any("assignee" in w and "--allow-delete" in w for w in warned.warnings)
    removed = diff(desired=desired, snapshot=snap, state=state, allow_delete=True)
    removals = [c for c in removed.changes if isinstance(c, RemoveScreenTabField)]
    assert [(c.tab_name, c.field_alias) for c in removals] == [("Fields", "assignee")]


def test_dropped_custom_field_removal_uses_state_alias():
    desired = DesiredSnapshot()
    desired.screens["trk_edit"] = DesiredScreen(
        alias="trk_edit",
        name="TRK Edit",
        description="",
        tabs=(DesiredScreenTab(name="Fields", field_refs=("Summary",)),),
    )
    state = StateFile(env="dev", jira_url="https://x.example.com")
    state.screens["trk_edit"] = ScreenMapping(id="scr-1")
    state.custom_fields["severity"] = CustomFieldMapping(id="customfield_10056")
    snap = _snap_with_screen((ScreenTabSnapshot(id="t1", name="Field Tab", fields=("summary", "customfield_10056")),))
    result = diff(desired=desired, snapshot=snap, state=state, allow_delete=True)
    removals = [c for c in result.changes if isinstance(c, RemoveScreenTabField)]
    assert [(c.tab_name, c.field_alias) for c in removals] == [("Field Tab", "severity")]


def test_extra_named_tab_warns_or_removes():
    desired = DesiredSnapshot()
    desired.screens["trk_edit"] = DesiredScreen(
        alias="trk_edit",
        name="TRK Edit",
        description="",
        tabs=(DesiredScreenTab(name="Details", field_refs=("Summary",)),),
        explicit_tabs=True,
    )
    state = StateFile(env="dev", jira_url="https://x.example.com")
    state.screens["trk_edit"] = ScreenMapping(id="scr-1")
    snap = _snap_with_screen(
        (
            ScreenTabSnapshot(id="t1", name="Details", fields=("summary",)),
            ScreenTabSnapshot(id="t2", name="Old", fields=()),
        )
    )
    warned = diff(desired=desired, snapshot=snap, state=state, allow_delete=False)
    assert any("Old" in w and "--allow-delete" in w for w in warned.warnings)
    assert not any(isinstance(c, RemoveScreenTab) for c in warned.changes)
    removed = diff(desired=desired, snapshot=snap, state=state, allow_delete=True)
    assert any(isinstance(c, RemoveScreenTab) and c.tab_name == "Old" for c in removed.changes)


def test_last_undeclared_tab_is_kept_when_no_replacement_tab_exists():
    desired = DesiredSnapshot()
    desired.screens["trk_edit"] = DesiredScreen(
        alias="trk_edit",
        name="TRK Edit",
        description="",
        tabs=(),
        explicit_tabs=True,
    )
    state = StateFile(env="dev", jira_url="https://x.example.com")
    state.screens["trk_edit"] = ScreenMapping(id="scr-1")
    snap = _snap_with_screen((ScreenTabSnapshot(id="t1", name="Field Tab", fields=()),))
    result = diff(desired=desired, snapshot=snap, state=state, allow_delete=True)
    assert not any(isinstance(c, RemoveScreenTab) for c in result.changes)
    assert any("at least one tab" in w for w in result.warnings)


def test_field_on_the_wrong_named_tab_is_moved_without_allow_delete():
    desired = DesiredSnapshot()
    desired.screens["trk_edit"] = DesiredScreen(
        alias="trk_edit",
        name="TRK Edit",
        description="",
        tabs=(
            DesiredScreenTab(name="Details", field_refs=("Summary",)),
            DesiredScreenTab(name="Dates", field_refs=("Created",)),
        ),
        explicit_tabs=True,
    )
    state = StateFile(env="dev", jira_url="https://x.example.com")
    state.screens["trk_edit"] = ScreenMapping(id="scr-1")
    snap = _snap_with_screen(
        (
            ScreenTabSnapshot(id="t1", name="Details", fields=("summary", "created")),
            ScreenTabSnapshot(id="t2", name="Dates", fields=()),
        )
    )
    result = diff(desired=desired, snapshot=snap, state=state, allow_delete=False)
    removals = [c for c in result.changes if isinstance(c, RemoveScreenTabField)]
    adds = [c for c in result.changes if isinstance(c, AddScreenTabField)]
    assert [(c.tab_name, c.field_alias) for c in removals] == [("Details", "created")]
    assert [(c.tab_name, c.field_alias) for c in adds] == [("Dates", "Created")]


def test_implicit_screen_does_not_delete_extra_brownfield_tabs():
    desired = DesiredSnapshot()
    desired.screens["trk_edit"] = DesiredScreen(
        alias="trk_edit",
        name="TRK Edit",
        description="",
        tabs=(DesiredScreenTab(name="Fields", field_refs=("Summary", "Assignee")),),
    )
    state = StateFile(env="dev", jira_url="https://x.example.com")
    state.screens["trk_edit"] = ScreenMapping(id="scr-1")
    snap = _snap_with_screen(
        (
            ScreenTabSnapshot(id="t1", name="Field Tab", fields=("summary",)),
            ScreenTabSnapshot(id="t2", name="People", fields=("assignee",)),
        )
    )
    result = diff(desired=desired, snapshot=snap, state=state, allow_delete=True)
    assert not any(isinstance(c, RemoveScreenTab) for c in result.changes)
    assert not any(isinstance(c, AddScreenTabField) for c in result.changes)


@pytest.mark.asyncio
@respx.mock
async def test_add_screen_tab_renames_the_default_tab():
    respx.get(f"{CLOUD_ROOT}/screens/scr-1/tabs").mock(
        return_value=httpx.Response(200, json=[{"id": "tab-1", "name": "Field Tab"}])
    )
    respx.get(f"{CLOUD_ROOT}/screens/scr-1/tabs/tab-1/fields").mock(return_value=httpx.Response(200, json=[]))
    rename = respx.put(
        f"{CLOUD_ROOT}/screens/scr-1/tabs/tab-1",
        json__eq={"name": "Fields"},
    ).mock(return_value=httpx.Response(200, json={"id": "tab-1", "name": "Fields"}))
    state = StateFile(env="dev", jira_url=BASE)
    state.screens["bug_screen"] = ScreenMapping(id="scr-1")
    engine = _cloud_engine()
    try:
        tab_id = await _run_in_ctx(
            engine,
            state,
            lambda: op.add_screen_tab(screen_alias="bug_screen", tab_name="Fields"),
        )
    finally:
        await engine.close()
    assert tab_id == "tab-1"
    assert rename.called
    assert state.screens["bug_screen"].tab_ids == {"Fields": "tab-1"}


@pytest.mark.asyncio
@respx.mock
async def test_add_screen_tab_renames_jira_general_default_tab():
    respx.get(f"{CLOUD_ROOT}/screens/scr-1/tabs").mock(
        return_value=httpx.Response(200, json=[{"id": "tab-1", "name": "General"}])
    )
    respx.get(f"{CLOUD_ROOT}/screens/scr-1/tabs/tab-1/fields").mock(return_value=httpx.Response(200, json=[]))
    rename = respx.put(
        f"{CLOUD_ROOT}/screens/scr-1/tabs/tab-1",
        json__eq={"name": "Details"},
    ).mock(return_value=httpx.Response(200, json={"id": "tab-1", "name": "Details"}))
    state = StateFile(env="dev", jira_url=BASE)
    state.screens["bug_screen"] = ScreenMapping(id="scr-1")
    engine = _cloud_engine()
    try:
        tab_id = await _run_in_ctx(
            engine,
            state,
            lambda: op.add_screen_tab(screen_alias="bug_screen", tab_name="Details"),
        )
    finally:
        await engine.close()
    assert tab_id == "tab-1"
    assert rename.called
    assert state.screens["bug_screen"].tab_ids == {"Details": "tab-1"}


@pytest.mark.asyncio
@respx.mock
async def test_add_screen_tab_posts_a_second_named_tab_instead_of_renaming():
    respx.get(f"{CLOUD_ROOT}/screens/scr-1/tabs").mock(
        return_value=httpx.Response(200, json=[{"id": "tab-1", "name": "Details"}])
    )
    respx.get(f"{CLOUD_ROOT}/screens/scr-1/tabs/tab-1/fields").mock(return_value=httpx.Response(200, json=[]))
    rename = respx.put(f"{CLOUD_ROOT}/screens/scr-1/tabs/tab-1").mock(
        return_value=httpx.Response(200, json={"id": "tab-1", "name": "Dates"})
    )
    created = respx.post(f"{CLOUD_ROOT}/screens/scr-1/tabs", json__eq={"name": "Dates"}).mock(
        return_value=httpx.Response(201, json={"id": "tab-2"})
    )
    state = StateFile(env="dev", jira_url=BASE)
    state.screens["bug_screen"] = ScreenMapping(id="scr-1", tab_ids={"Details": "tab-1"})
    engine = _cloud_engine()
    try:
        tab_id = await _run_in_ctx(
            engine,
            state,
            lambda: op.add_screen_tab(screen_alias="bug_screen", tab_name="Dates"),
        )
    finally:
        await engine.close()
    assert tab_id == "tab-2"
    assert created.called
    assert not rename.called
    assert state.screens["bug_screen"].tab_ids == {"Details": "tab-1", "Dates": "tab-2"}


@pytest.mark.asyncio
@respx.mock
async def test_add_screen_tab_reuses_a_live_tab_of_the_same_name():
    respx.get(f"{CLOUD_ROOT}/screens/scr-1/tabs").mock(
        return_value=httpx.Response(200, json=[{"id": "tab-1", "name": "Details"}])
    )
    respx.get(f"{CLOUD_ROOT}/screens/scr-1/tabs/tab-1/fields").mock(return_value=httpx.Response(200, json=[]))
    state = StateFile(env="dev", jira_url=BASE)
    state.screens["bug_screen"] = ScreenMapping(id="scr-1")
    engine = _cloud_engine()
    try:
        tab_id = await _run_in_ctx(
            engine,
            state,
            lambda: op.add_screen_tab(screen_alias="bug_screen", tab_name="Details"),
        )
    finally:
        await engine.close()
    assert tab_id == "tab-1"
    assert state.screens["bug_screen"].tab_ids == {"Details": "tab-1"}


@pytest.mark.asyncio
@respx.mock
async def test_named_tab_field_add_does_not_fall_back_to_another_tab():
    respx.get(f"{CLOUD_ROOT}/screens/scr-1/tabs").mock(
        return_value=httpx.Response(200, json=[{"id": "tab-1", "name": "Details"}])
    )
    respx.get(f"{CLOUD_ROOT}/screens/scr-1/tabs/tab-1/fields").mock(return_value=httpx.Response(200, json=[]))
    state = StateFile(env="dev", jira_url=BASE)
    state.screens["bug_screen"] = ScreenMapping(id="scr-1", tab_ids={"Details": "tab-1"})
    engine = _cloud_engine()
    try:
        with pytest.raises(ConfigurationError, match="no tab named"):
            await _run_in_ctx(
                engine,
                state,
                lambda: op.add_screen_tab_field(
                    screen_alias="bug_screen",
                    tab_name="Dates",
                    field_alias="Created",
                ),
            )
    finally:
        await engine.close()


@pytest.mark.asyncio
@respx.mock
async def test_remove_screen_tab_field_deletes_and_tolerates_missing():
    route = respx.delete(f"{CLOUD_ROOT}/screens/scr-1/tabs/tab-7/fields/assignee").mock(
        return_value=httpx.Response(204)
    )
    missing = respx.delete(f"{CLOUD_ROOT}/screens/scr-1/tabs/tab-7/fields/summary").mock(
        return_value=httpx.Response(404, json={"errorMessages": ["gone"]})
    )
    state = StateFile(env="dev", jira_url=BASE)
    state.screens["bug_screen"] = ScreenMapping(id="scr-1", tab_ids={"Fields": "tab-7"})
    engine = _cloud_engine()
    try:
        await _run_in_ctx(
            engine,
            state,
            lambda: op.remove_screen_tab_field(
                screen_alias="bug_screen",
                tab_name="Fields",
                field_alias="Assignee",
            ),
        )
        await _run_in_ctx(
            engine,
            state,
            lambda: op.remove_screen_tab_field(
                screen_alias="bug_screen",
                tab_name="Fields",
                field_alias="Summary",
            ),
        )
    finally:
        await engine.close()
    assert route.called
    assert missing.called


@pytest.mark.asyncio
@respx.mock
async def test_remove_screen_tab_drops_state_and_is_noop_when_absent():
    respx.get(f"{CLOUD_ROOT}/screens/scr-1/tabs").mock(
        return_value=httpx.Response(200, json=[{"id": "tab-1", "name": "Details"}])
    )
    respx.get(f"{CLOUD_ROOT}/screens/scr-1/tabs/tab-1/fields").mock(return_value=httpx.Response(200, json=[]))
    respx.delete(f"{CLOUD_ROOT}/screens/scr-1/tabs/tab-2").mock(return_value=httpx.Response(204))
    state = StateFile(env="dev", jira_url=BASE)
    state.screens["bug_screen"] = ScreenMapping(id="scr-1", tab_ids={"Details": "tab-1", "Old": "tab-2"})
    engine = _cloud_engine()
    try:
        await _run_in_ctx(
            engine,
            state,
            lambda: op.remove_screen_tab(screen_alias="bug_screen", tab_name="Old"),
        )
        await _run_in_ctx(
            engine,
            state,
            lambda: op.remove_screen_tab(screen_alias="bug_screen", tab_name="Gone"),
        )
    finally:
        await engine.close()
    assert state.screens["bug_screen"].tab_ids == {"Details": "tab-1"}


@pytest.mark.asyncio
@respx.mock
async def test_dialect_remove_screen_tab_field_treats_404_as_done():
    respx.delete(f"{CLOUD_ROOT}/screens/1/tabs/2/fields/summary").mock(
        return_value=httpx.Response(404, json={"errorMessages": ["gone"]})
    )
    respx.put(f"{CLOUD_ROOT}/screens/1/tabs/2").mock(
        return_value=httpx.Response(200, json={"id": 2, "name": "Details"})
    )
    respx.delete(f"{CLOUD_ROOT}/screens/1/tabs/2").mock(return_value=httpx.Response(204))
    engine = _cloud_engine()
    try:
        await engine.dialect.remove_screen_tab_field("1", "2", field_id="summary")
        with pytest.raises(NotFoundError):
            await engine.client.delete(f"{CLOUD_ROOT}/screens/1/tabs/2/fields/summary")
        await engine.dialect.rename_screen_tab("1", "2", name="Details")
        await engine.dialect.delete_screen_tab("1", "2")
    finally:
        await engine.close()


def test_missing_screen_fields_named_tab_absent_from_live_screen():
    from stint.autogen.diff._helpers import _missing_screen_fields

    want = DesiredScreen(
        alias="s",
        name="S",
        description="",
        tabs=(DesiredScreenTab(name="Dates", field_refs=("Created",)),),
        explicit_tabs=True,
    )
    actual = ScreenSnapshot(
        id="1",
        name="S",
        tabs=(ScreenTabSnapshot(id="t", name="Details", fields=("summary",)),),
    )
    assert _missing_screen_fields(want, actual, StateFile(env="dev", jira_url="x")) == ["'Created' ('created')"]


def test_explicit_tab_extra_field_is_reported():
    desired = DesiredSnapshot()
    desired.screens["trk_edit"] = DesiredScreen(
        alias="trk_edit",
        name="TRK Edit",
        description="",
        tabs=(DesiredScreenTab(name="Details", field_refs=("Summary",)),),
        explicit_tabs=True,
    )
    state = StateFile(env="dev", jira_url="https://x.example.com")
    state.screens["trk_edit"] = ScreenMapping(id="scr-1")
    snap = _snap_with_screen((ScreenTabSnapshot(id="t1", name="Details", fields=("summary", "assignee")),))
    result = diff(desired=desired, snapshot=snap, state=state, allow_delete=False)
    assert any("assignee" in w and "--allow-delete" in w for w in result.warnings)


def test_screen_membership_skips_missing_live_screen():
    desired = DesiredSnapshot()
    desired.screens["trk_edit"] = DesiredScreen(
        alias="trk_edit",
        name="TRK Edit",
        description="",
        tabs=(DesiredScreenTab(name="Fields", field_refs=("Summary",)),),
    )
    state = StateFile(env="dev", jira_url="https://x.example.com")
    state.screens["trk_edit"] = ScreenMapping(id="scr-missing")
    result = diff(desired=desired, snapshot=_snap_with_screen(()), state=state)
    assert not any(isinstance(c, AddScreenTabField) for c in result.changes)


@pytest.mark.asyncio
async def test_create_and_tab_ops_without_tab_reader_or_renamer():
    from unittest.mock import AsyncMock

    engine = _cloud_engine()
    engine.dialect.find_named_id = AsyncMock(return_value=None)  # ty: ignore[invalid-assignment]
    engine.dialect.create_screen = AsyncMock(return_value="scr-1")  # ty: ignore[invalid-assignment]
    engine.dialect.screen_tab_ids = None  # ty: ignore[invalid-assignment]
    engine.dialect.rename_screen_tab = None  # ty: ignore[invalid-assignment]
    engine.dialect.add_screen_tab = AsyncMock(return_value="tab-9")  # ty: ignore[invalid-assignment]
    engine.dialect.add_screen_tab_field = AsyncMock()  # ty: ignore[invalid-assignment]
    engine.dialect.remove_screen_tab_field = AsyncMock(side_effect=NotFoundError("gone"))  # ty: ignore[invalid-assignment]
    state = StateFile(env="dev", jira_url=BASE)
    try:
        await _run_in_ctx(engine, state, lambda: op.create_screen(alias="bug_screen", name="Bug"))
        assert state.screens["bug_screen"].tab_ids == {}
        state.screens["bug_screen"].tab_ids = {"Field Tab": "tab-1"}
        tab_id = await _run_in_ctx(
            engine,
            state,
            lambda: op.add_screen_tab(screen_alias="bug_screen", tab_name="Fields"),
        )
        assert tab_id == "tab-9"
        await _run_in_ctx(
            engine,
            state,
            lambda: op.remove_screen_tab_field(
                screen_alias="bug_screen",
                tab_name="Fields",
                field_alias="customfield_10042",
            ),
        )
        await _run_in_ctx(
            engine,
            state,
            lambda: op.add_screen_tab_field(
                screen_alias="bug_screen",
                tab_name="Fields",
                field_alias="customfield_10042",
            ),
        )
    finally:
        await engine.close()


@pytest.mark.asyncio
@respx.mock
async def test_remove_screen_tab_field_refreshes_missing_tab_name():
    respx.get(f"{CLOUD_ROOT}/screens/scr-1/tabs").mock(
        return_value=httpx.Response(200, json=[{"id": "tab-7", "name": "Fields"}])
    )
    respx.get(f"{CLOUD_ROOT}/screens/scr-1/tabs/tab-7/fields").mock(return_value=httpx.Response(200, json=[]))
    route = respx.delete(f"{CLOUD_ROOT}/screens/scr-1/tabs/tab-7/fields/summary").mock(return_value=httpx.Response(204))
    state = StateFile(env="dev", jira_url=BASE)
    state.screens["bug_screen"] = ScreenMapping(id="scr-1")
    engine = _cloud_engine()
    try:
        await _run_in_ctx(
            engine,
            state,
            lambda: op.remove_screen_tab_field(
                screen_alias="bug_screen",
                tab_name="Fields",
                field_alias="Summary",
            ),
        )
    finally:
        await engine.close()
    assert route.called


@pytest.mark.asyncio
@respx.mock
async def test_remove_screen_tab_refreshes_when_state_lacks_the_name():
    respx.get(f"{CLOUD_ROOT}/screens/scr-1/tabs").mock(
        return_value=httpx.Response(200, json=[{"id": "tab-2", "name": "Old"}])
    )
    respx.get(f"{CLOUD_ROOT}/screens/scr-1/tabs/tab-2/fields").mock(return_value=httpx.Response(200, json=[]))
    route = respx.delete(f"{CLOUD_ROOT}/screens/scr-1/tabs/tab-2").mock(return_value=httpx.Response(204))
    state = StateFile(env="dev", jira_url=BASE)
    state.screens["bug_screen"] = ScreenMapping(id="scr-1")
    engine = _cloud_engine()
    try:
        await _run_in_ctx(
            engine,
            state,
            lambda: op.remove_screen_tab(screen_alias="bug_screen", tab_name="Old"),
        )
    finally:
        await engine.close()
    assert route.called
    assert "Old" not in state.screens["bug_screen"].tab_ids
