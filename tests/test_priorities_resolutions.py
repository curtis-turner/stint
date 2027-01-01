"""Priority and resolution catalogs: reflect, declare, check, and apply."""

from __future__ import annotations

from typing import Any, ClassVar, cast

import httpx
import pytest
import respx

from stint import Priority, Resolution
from stint.check import CheckReport, check_declared_catalogs_from_client
from stint.engine import Engine, TmpEngine
from stint.exceptions import PermissionError, ReflectionError, RegistryError
from stint.registry import registry
from stint.schema.issuetype import IssueType
from stint.schema.project import Project
from stint.state.file import ProjectMapping, SimpleMapping, StateFile
from stint.state.snapshot import (
    IssueTypeSnapshot,
    PrioritySnapshot,
    ProjectSnapshot,
    ResolutionSnapshot,
    ServerInfoSnapshot,
    Snapshot,
)
from tests.test_dialect import CLOUD_ROOT, _cloud_engine, _stub_empty_admin

BASE = "https://jira.example.com"


class CatalogBug(IssueType):
    __alias__ = "catalog_bug"
    __title__ = "Catalog Bug"
    summary: str


class CatalogPlatform(Project):
    __key__ = "CATP"
    __issuetypes__: ClassVar[list] = [CatalogBug]


class CatalogTeamTask(IssueType):
    __alias__ = "catalog_team_task"
    __title__ = "Catalog Team Task"
    summary: str


class CatalogTeam(Project):
    __key__ = "CATT"
    __style__ = "team-managed"
    __issuetypes__: ClassVar[list] = [CatalogTeamTask]


def _state() -> StateFile:
    state = StateFile(env="dev", jira_url=BASE)
    state.issuetypes["catalog_bug"] = SimpleMapping(id="10010")
    state.projects["CATP"] = ProjectMapping(id="proj-1", key="CATP")
    return state


def _snapshot(
    *,
    priorities: dict[str, PrioritySnapshot] | None = None,
    resolutions: dict[str, ResolutionSnapshot] | None = None,
) -> Snapshot:
    snap = Snapshot(server_info=ServerInfoSnapshot(deployment_type="Cloud", version="1000", base_url=BASE))
    snap.projects["CATP"] = ProjectSnapshot(id="proj-1", key="CATP", name="Catalog Platform")
    snap.issuetypes["10010"] = IssueTypeSnapshot(id="10010", name="Catalog Bug")
    snap.priorities.update(priorities or {})
    snap.resolutions.update(resolutions or {})
    return snap


class _StubDialect:
    name = "jira_cloud"

    def __init__(self, snapshot: Snapshot) -> None:
        self._snapshot = snapshot
        self.priorities = snapshot.priorities
        self.resolutions = snapshot.resolutions

    async def reflect(self, **_kwargs: Any) -> Snapshot:
        return self._snapshot

    async def get_createmeta(self, project_key: str) -> dict[str, Any]:
        return {
            "projects": [
                {
                    "key": project_key,
                    "issuetypes": [{"id": "10010", "fields": {"summary": {}}}],
                }
            ]
        }

    async def reflect_priorities(self) -> dict[str, PrioritySnapshot]:
        return dict(self.priorities)

    async def reflect_resolutions(self) -> dict[str, ResolutionSnapshot]:
        return dict(self.resolutions)


def _engine(snapshot: Snapshot) -> Engine:
    return Engine(base_url=BASE, dialect=cast("Any", _StubDialect(snapshot)), client=cast("Any", None))


def test_priority_and_resolution_register_by_name():
    high = Priority(name="High")
    fixed = Resolution(name="Fixed")
    assert high.alias == "High"
    assert registry.priorities["High"] is high
    assert registry.resolutions["Fixed"] is fixed


def test_priority_requires_a_name():
    with pytest.raises(RegistryError, match="non-empty name"):
        Priority(name="  ")


def test_resolution_requires_a_name():
    with pytest.raises(RegistryError, match="non-empty name"):
        Resolution(name="")


def test_priority_alias_cannot_be_blank_when_given():
    with pytest.raises(RegistryError, match="non-empty alias"):
        Priority(name="High", alias="  ")


def test_resolution_alias_cannot_be_blank_when_given():
    with pytest.raises(RegistryError, match="non-empty alias"):
        Resolution(name="Fixed", alias="  ")


def test_duplicate_priority_name_is_rejected():
    Priority(name="High")
    with pytest.raises(RegistryError, match="reuses name"):
        Priority(name="high", alias="high-again")


def test_duplicate_resolution_name_is_rejected():
    Resolution(name="Fixed")
    with pytest.raises(RegistryError, match="reuses name"):
        Resolution(name="Fixed", alias="fixed-again")


def test_redeclare_priority_from_same_module_replaces():
    Priority(name="Low")
    first = Priority(name="High")
    second = Priority(name="High")
    assert registry.priorities["High"] is second
    assert first is not second
    assert registry.priorities["Low"].name == "Low"


@pytest.mark.asyncio
@respx.mock
async def test_reflect_reads_priority_and_resolution_catalogs():
    _stub_empty_admin(respx.mock)
    respx.get(f"{CLOUD_ROOT}/priority").mock(
        return_value=httpx.Response(
            200,
            json=[
                {"id": "1", "name": "High", "description": "Major", "statusColor": "#ff0000"},
                {"id": "2", "name": ""},
                "skip",
                {"name": "NoId"},
            ],
        )
    )
    respx.get(f"{CLOUD_ROOT}/resolution").mock(
        return_value=httpx.Response(
            200,
            json=[{"id": "10", "name": "Fixed", "description": "Done"}],
        )
    )
    async with _cloud_engine() as eng:
        snap = await eng.reflect()
    assert snap.priorities["1"].name == "High"
    assert snap.priorities["1"].description == "Major"
    assert snap.priorities["1"].status_color == "#ff0000"
    assert list(snap.priorities) == ["1"]
    assert snap.resolutions["10"].name == "Fixed"


@pytest.mark.asyncio
@respx.mock
async def test_reflect_priority_non_list_raises():
    _stub_empty_admin(respx.mock)
    respx.get(f"{CLOUD_ROOT}/priority").mock(return_value=httpx.Response(200, json={"no": "list"}))
    async with _cloud_engine() as eng:
        with pytest.raises(ReflectionError, match="non-list"):
            await eng.reflect()


@pytest.mark.asyncio
@respx.mock
async def test_reflect_resolution_non_list_raises():
    _stub_empty_admin(respx.mock)
    respx.get(f"{CLOUD_ROOT}/resolution").mock(return_value=httpx.Response(200, json={"no": "list"}))
    async with _cloud_engine() as eng:
        with pytest.raises(ReflectionError, match="non-list"):
            await eng.reflect()


@pytest.mark.asyncio
async def test_check_accepts_declared_catalog_names_that_exist():
    Priority(name="High")
    Resolution(name="Fixed")
    snap = _snapshot(
        priorities={"1": PrioritySnapshot(id="1", name="High")},
        resolutions={"10": ResolutionSnapshot(id="10", name="Fixed")},
    )
    report = await _engine(snap).check(CatalogPlatform, _state())
    assert report.ok
    assert report.errors == []


@pytest.mark.asyncio
async def test_check_errors_when_declared_priority_is_missing():
    Priority(name="Urgent")
    snap = _snapshot(priorities={"1": PrioritySnapshot(id="1", name="High")})
    report = await _engine(snap).check(CatalogPlatform, _state())
    assert not report.ok
    assert any("declared priority 'Urgent' does not exist" in error for error in report.errors)
    assert any("High" in error for error in report.errors)


@pytest.mark.asyncio
async def test_check_errors_when_declared_resolution_is_missing():
    Resolution(name="Won't Do")
    report = await _engine(_snapshot()).check(CatalogPlatform, _state())
    assert any('declared resolution "Won\'t Do" does not exist' in error for error in report.errors)
    assert any("(none)" in error for error in report.errors)


@pytest.mark.asyncio
async def test_check_errors_on_priority_case_mismatch():
    Priority(name="high")
    snap = _snapshot(priorities={"1": PrioritySnapshot(id="1", name="High")})
    report = await _engine(snap).check(CatalogPlatform, _state())
    assert any("live spelling is 'High'" in error for error in report.errors)


@pytest.mark.asyncio
async def test_check_ignores_catalogs_when_nothing_is_declared():
    snap = _snapshot(priorities={"1": PrioritySnapshot(id="1", name="High")})
    report = await _engine(snap).check(CatalogPlatform, _state())
    assert report.ok


@pytest.mark.asyncio
async def test_degraded_check_still_verifies_declared_catalog_names():
    Priority(name="High")
    snap = _snapshot(priorities={"1": PrioritySnapshot(id="1", name="High")})
    stub = _StubDialect(snap)

    async def _refused(**_kwargs: Any) -> Any:
        raise PermissionError("403 from /screens")

    stub.reflect = _refused  # type: ignore[method-assign]
    engine = Engine(base_url=BASE, dialect=cast("Any", stub), client=cast("Any", None))
    report = await engine.check(CatalogPlatform, _state())
    assert report.ok
    assert any("NOT verified" in info for info in report.infos)


@pytest.mark.asyncio
async def test_degraded_check_reports_missing_priority():
    Priority(name="Urgent")
    snap = _snapshot(priorities={"1": PrioritySnapshot(id="1", name="High")})
    stub = _StubDialect(snap)

    async def _refused(**_kwargs: Any) -> Any:
        raise PermissionError("403 from /screens")

    stub.reflect = _refused  # type: ignore[method-assign]
    engine = Engine(base_url=BASE, dialect=cast("Any", stub), client=cast("Any", None))
    report = await engine.check(CatalogPlatform, _state())
    assert any("declared priority 'Urgent'" in error for error in report.errors)


@pytest.mark.asyncio
async def test_degraded_check_notes_when_dialect_cannot_list_catalogs():
    Priority(name="High")

    class _NoCatalogDialect:
        name = "jira_cloud"

        async def reflect(self, **_kwargs: Any) -> Snapshot:
            raise PermissionError("403 from /screens")

        async def get_createmeta(self, project_key: str) -> dict[str, Any]:
            return {
                "projects": [
                    {
                        "key": project_key,
                        "issuetypes": [{"id": "10010", "fields": {"summary": {}}}],
                    }
                ]
            }

    engine = Engine(base_url=BASE, dialect=cast("Any", _NoCatalogDialect()), client=cast("Any", None))
    report = await engine.check(CatalogPlatform, _state())
    assert any("cannot list them" in info for info in report.infos)


@pytest.mark.asyncio
async def test_degraded_check_notes_catalog_permission_error():
    Priority(name="High")
    snap = _snapshot()
    stub = _StubDialect(snap)

    async def _refused(**_kwargs: Any) -> Any:
        raise PermissionError("403 from /screens")

    async def _catalog_denied() -> Any:
        raise PermissionError("403 from /priority")

    stub.reflect = _refused  # type: ignore[method-assign]
    stub.reflect_priorities = _catalog_denied  # type: ignore[method-assign]
    engine = Engine(base_url=BASE, dialect=cast("Any", stub), client=cast("Any", None))
    report = await engine.check(CatalogPlatform, _state())
    assert any("were not verified" in info and "/priority" in info for info in report.infos)


class _FakeClient:
    def __init__(self, payloads: dict[str, Any] | None = None, error: Exception | None = None) -> None:
        self.payloads = payloads or {}
        self.error = error

    async def get_json(self, path: str, **_kwargs: Any) -> Any:
        if self.error is not None:
            raise self.error
        return self.payloads[path]


@pytest.mark.asyncio
async def test_tmp_check_verifies_declared_catalog_names():
    Priority(name="High")
    Resolution(name="Fixed")
    from stint.dialects.jira.tmp.models import TmpSnapshot

    class FakeDialect:
        async def reflect(self, *, project_key: str) -> TmpSnapshot:
            return TmpSnapshot(
                snapshot=Snapshot(server_info=ServerInfoSnapshot("Cloud", "1", BASE)),
                layouts={},
            )

    client = _FakeClient(
        {
            "/rest/api/3/priority": [{"id": "1", "name": "High"}],
            "/rest/api/3/resolution": [{"id": "10", "name": "Fixed"}],
        }
    )
    engine = TmpEngine(base_url=BASE, dialect=cast("Any", FakeDialect()), client=cast("Any", client))
    report = await engine.check(CatalogTeam, StateFile(env="dev", jira_url=BASE), project_key="CATT")
    assert not any("priority" in error or "resolution" in error for error in report.errors)


@pytest.mark.asyncio
async def test_tmp_catalog_client_none_is_an_info():
    Priority(name="High")
    report = CheckReport(project="TE")
    await check_declared_catalogs_from_client(None, report)
    assert any("no HTTP client" in info for info in report.infos)


@pytest.mark.asyncio
async def test_tmp_catalog_permission_error_is_an_info():
    Resolution(name="Fixed")
    report = CheckReport(project="TE")
    await check_declared_catalogs_from_client(_FakeClient(error=PermissionError("denied")), report)
    assert any("were not verified" in info for info in report.infos)


@pytest.mark.asyncio
async def test_tmp_catalog_non_list_is_an_error():
    Priority(name="High")
    report = CheckReport(project="TE")
    client = _FakeClient({"/rest/api/3/priority": {"bad": True}, "/rest/api/3/resolution": []})
    await check_declared_catalogs_from_client(client, report)
    assert any("non-list" in error for error in report.errors)


def test_live_catalog_names_skips_blank_snapshot_names():
    from stint.check import _live_catalog_names

    names = _live_catalog_names({"1": PrioritySnapshot(id="1", name=""), "2": PrioritySnapshot(id="2", name="Low")})
    assert names == {"low": "Low"}


def test_register_priority_requires_alias_on_raw_object():
    bare = type("Bare", (), {"alias": "", "name": "High"})()
    with pytest.raises(RegistryError, match="non-empty alias"):
        registry.register_priority(bare)


def test_reregister_same_priority_instance_is_idempotent():
    high = Priority(name="High")
    registry.register_priority(high)
    assert registry.priorities["High"] is high


def test_priority_rejects_invalid_status_color():
    with pytest.raises(RegistryError, match="invalid status_color"):
        Priority(name="High", status_color="red")


def test_priority_accepts_short_and_long_status_color():
    short = Priority(name="Low", status_color="#0f0")
    long = Priority(name="High", status_color=" #FF0000 ")
    assert short.status_color == "#0f0"
    assert long.status_color == "#FF0000"
    assert long.description == ""


def test_resolution_strips_description():
    item = Resolution(name="Fixed", description="  Done  ")
    assert item.description == "Done"


def test_diff_creates_missing_catalog_names_and_adopts_live_ones():
    from stint.autogen.desired import build_desired_snapshot
    from stint.autogen.diff import (
        AdoptPriority,
        AdoptResolution,
        CreatePriority,
        CreateResolution,
        UpdatePriority,
        UpdateResolution,
        diff,
    )

    Priority(alias="urgent", name="Urgent", description="Now", status_color="#f00")
    Priority(name="High")
    Resolution(alias="wont_do", name="Won't Do", description="Skip")
    Resolution(name="Fixed")
    desired = build_desired_snapshot()
    snap = _snapshot(
        priorities={"1": PrioritySnapshot(id="1", name="High", description="Major", status_color="#ccc")},
        resolutions={"10": ResolutionSnapshot(id="10", name="Fixed", description="Done")},
    )
    result = diff(desired=desired, snapshot=snap, state=_state())
    creates_p = [c for c in result.changes if isinstance(c, CreatePriority)]
    adopts_p = [c for c in result.changes if isinstance(c, AdoptPriority)]
    creates_r = [c for c in result.changes if isinstance(c, CreateResolution)]
    adopts_r = [c for c in result.changes if isinstance(c, AdoptResolution)]
    assert [(c.alias, c.name, c.status_color) for c in creates_p] == [("urgent", "Urgent", "#f00")]
    assert [(c.alias, c.priority_id) for c in adopts_p] == [("High", "1")]
    assert [(c.alias, c.name) for c in creates_r] == [("wont_do", "Won't Do")]
    assert [(c.alias, c.resolution_id) for c in adopts_r] == [("Fixed", "10")]
    assert [c for c in result.changes if isinstance(c, (UpdatePriority, UpdateResolution))] == []


def test_diff_updates_tracked_catalog_fields_and_warns_on_drop():
    from stint.autogen.desired import build_desired_snapshot
    from stint.autogen.diff import UpdatePriority, UpdateResolution, diff
    from stint.state.file import SimpleMapping

    Priority(alias="high", name="Highest", description="Top", status_color="#f00")
    Resolution(alias="fixed", name="Fixed", description="Done")
    desired = build_desired_snapshot()
    state = _state()
    state.priorities["high"] = SimpleMapping(id="1")
    state.priorities["orphan"] = SimpleMapping(id="9")
    state.priorities["gone"] = SimpleMapping(id="8")
    state.resolutions["fixed"] = SimpleMapping(id="10")
    state.resolutions["old"] = SimpleMapping(id="11")
    state.resolutions["missing"] = SimpleMapping(id="12")
    snap = _snapshot(
        priorities={
            "1": PrioritySnapshot(id="1", name="High", description="", status_color="#ccc"),
            "9": PrioritySnapshot(id="9", name="Low"),
        },
        resolutions={
            "10": ResolutionSnapshot(id="10", name="Done", description=""),
            "11": ResolutionSnapshot(id="11", name="Later"),
        },
    )
    result = diff(desired=desired, snapshot=snap, state=state, allow_delete=True)
    updates_p = [c for c in result.changes if isinstance(c, UpdatePriority)]
    updates_r = [c for c in result.changes if isinstance(c, UpdateResolution)]
    assert [(c.alias, c.name, c.description, c.status_color) for c in updates_p] == [("high", "Highest", "Top", "#f00")]
    assert [(c.alias, c.name, c.description) for c in updates_r] == [("fixed", "Fixed", "Done")]
    assert any("priority 'orphan'" in warning and "stays in place" in warning for warning in result.warnings)
    assert any("priority 'gone'" in warning and "not in Jira" in warning for warning in result.warnings)
    assert any("resolution 'old'" in warning and "--allow-delete" in warning for warning in result.warnings)
    assert any("resolution 'missing'" in warning and "not in Jira" in warning for warning in result.warnings)
    assert not any("delete_priority" in str(c) or "delete_resolution" in str(c) for c in result.changes)


def test_diff_adopt_then_updates_declared_fields():
    from stint.autogen.desired import build_desired_snapshot
    from stint.autogen.diff import AdoptPriority, AdoptResolution, UpdatePriority, UpdateResolution, diff

    Priority(alias="high", name="High", description="Major", status_color="#f00")
    Resolution(alias="fixed", name="Fixed", description="Done")
    desired = build_desired_snapshot()
    snap = _snapshot(
        priorities={"1": PrioritySnapshot(id="1", name="high", description="", status_color="#ccc")},
        resolutions={"10": ResolutionSnapshot(id="10", name="fixed", description="")},
    )
    result = diff(desired=desired, snapshot=snap, state=_state())
    assert any(isinstance(c, AdoptPriority) and c.priority_id == "1" for c in result.changes)
    assert any(isinstance(c, AdoptResolution) and c.resolution_id == "10" for c in result.changes)
    assert any(isinstance(c, UpdatePriority) and c.name == "High" for c in result.changes)
    assert any(isinstance(c, UpdateResolution) and c.name == "Fixed" for c in result.changes)


def test_diff_warns_when_tracked_priority_vanished():
    from stint.autogen.desired import build_desired_snapshot
    from stint.autogen.diff import diff
    from stint.state.file import SimpleMapping

    Priority(alias="high", name="High")
    Resolution(alias="fixed", name="Fixed")
    desired = build_desired_snapshot()
    state = _state()
    state.priorities["high"] = SimpleMapping(id="1")
    state.resolutions["fixed"] = SimpleMapping(id="10")
    result = diff(desired=desired, snapshot=_snapshot(), state=state)
    assert any("priority 'high'" in warning and "not in Jira" in warning for warning in result.warnings)
    assert any("resolution 'fixed'" in warning and "not in Jira" in warning for warning in result.warnings)


def test_diff_leaves_matching_tracked_catalogs_alone():
    from stint.autogen.desired import build_desired_snapshot
    from stint.autogen.diff import UpdatePriority, UpdateResolution, diff
    from stint.state.file import SimpleMapping

    Priority(alias="high", name="High")
    Resolution(alias="fixed", name="Fixed")
    desired = build_desired_snapshot()
    state = _state()
    state.priorities["high"] = SimpleMapping(id="1")
    state.resolutions["fixed"] = SimpleMapping(id="10")
    snap = _snapshot(
        priorities={
            "1": PrioritySnapshot(id="1", name="High"),
            "2": PrioritySnapshot(id="2", name=""),
        },
        resolutions={
            "10": ResolutionSnapshot(id="10", name="Fixed"),
            "11": ResolutionSnapshot(id="11", name=""),
        },
    )
    result = diff(desired=desired, snapshot=snap, state=state)
    assert [c for c in result.changes if isinstance(c, (UpdatePriority, UpdateResolution))] == []


def test_diff_drop_without_allow_delete_still_keeps_live_entry():
    from stint.autogen.desired import build_desired_snapshot
    from stint.autogen.diff import diff
    from stint.state.file import SimpleMapping

    desired = build_desired_snapshot()
    state = _state()
    state.priorities["high"] = SimpleMapping(id="1")
    snap = _snapshot(priorities={"1": PrioritySnapshot(id="1", name="High")})
    result = diff(desired=desired, snapshot=snap, state=state)
    assert any("priority 'high'" in warning and "stays in place" in warning for warning in result.warnings)
    assert not any("priority 'high'" in warning and "--allow-delete" in warning for warning in result.warnings)


def test_stamp_matches_catalog_names_and_reports_conflicts():
    from stint.autogen.stamp import stamp
    from stint.state.file import SimpleMapping

    Priority(name="High")
    Priority(alias="urgent", name="Urgent")
    Resolution(name="Fixed")
    Resolution(alias="later", name="Later")
    state = _state()
    state.priorities["High"] = SimpleMapping(id="old")
    snap = _snapshot(
        priorities={
            "1": PrioritySnapshot(id="1", name="High"),
            "2": PrioritySnapshot(id="2", name=""),
        },
        resolutions={"10": ResolutionSnapshot(id="10", name="fixed")},
    )
    report = stamp(state, snap)
    assert state.priorities["High"].id == "old"
    assert ("priority", "High", "state already maps to 'old', Jira has '1'") in report.skipped
    assert ("priority", "urgent") in report.unmatched
    assert state.resolutions["Fixed"].id == "10"
    assert ("resolution", "later") in report.unmatched
    report_again = stamp(state, snap)
    assert ("resolution", "Fixed", "10") not in report_again.matched


def test_state_round_trips_catalog_mappings():
    from stint.state.file import SimpleMapping

    state = StateFile(env="dev", jira_url=BASE)
    state.priorities["high"] = SimpleMapping(id="1")
    state.resolutions["fixed"] = SimpleMapping(id="10")
    loaded = StateFile.from_yaml(state.to_yaml())
    assert loaded.priorities["high"].id == "1"
    assert loaded.resolutions["fixed"].id == "10"


def test_scoped_desired_includes_catalogs_declared_in_the_project_module():
    from stint.autogen.desired import build_desired_snapshot

    Priority(name="High")
    Resolution(name="Fixed")
    desired = build_desired_snapshot(project_module=CatalogPlatform.__module__)
    assert "High" in desired.priorities
    assert "Fixed" in desired.resolutions
    other = build_desired_snapshot(project_module="other.schema")
    assert other.priorities == {}
    assert other.resolutions == {}


@pytest.mark.asyncio
@respx.mock
async def test_dialect_creates_updates_and_reads_catalogs():
    from stint.dialects.jira.cloud.catalogs import _named_catalog_payload
    from stint.exceptions import ReflectionError
    from tests.test_dialect import _cloud_engine as dialect_engine

    respx.get(f"{CLOUD_ROOT}/avatar/priority/system").mock(
        return_value=httpx.Response(200, json={"system": [{"id": "10200", "isSystemAvatar": True}]})
    )
    created_p = respx.post(f"{CLOUD_ROOT}/priority").mock(return_value=httpx.Response(201, json={"id": "7"}))
    created_r = respx.post(f"{CLOUD_ROOT}/resolution").mock(return_value=httpx.Response(201, json={"id": "8"}))
    updated_p = respx.put(f"{CLOUD_ROOT}/priority/7").mock(return_value=httpx.Response(204))
    updated_r = respx.put(f"{CLOUD_ROOT}/resolution/8").mock(return_value=httpx.Response(204))
    respx.get(f"{CLOUD_ROOT}/priority/7").mock(
        return_value=httpx.Response(
            200, json={"id": "7", "name": "Urgent", "description": "Now", "statusColor": "#f00"}
        )
    )
    respx.get(f"{CLOUD_ROOT}/resolution/8").mock(
        return_value=httpx.Response(200, json={"id": "8", "name": "Fixed", "description": "Done"})
    )
    respx.get(f"{CLOUD_ROOT}/priority").mock(return_value=httpx.Response(200, json=[{"id": "7", "name": "Urgent"}]))
    respx.get(f"{CLOUD_ROOT}/resolution").mock(return_value=httpx.Response(200, json=[{"id": "8", "name": "Fixed"}]))
    async with dialect_engine() as eng:
        dialect = eng.dialect
        assert await dialect.create_priority(name="Urgent", description="Now", status_color="#f00") == "7"
        assert await dialect.create_priority(name="Bare") == "7"
        assert await dialect.create_resolution(name="Fixed", description="Done") == "8"
        assert await dialect.create_resolution(name="Bare") == "8"
        await dialect.update_priority("7", name="Urgent", description="Now", status_color="#f00")
        await dialect.update_priority("7")
        await dialect.update_resolution("8", name="Fixed", description="Done")
        assert await dialect.get_priority("7") == ("Urgent", "Now", "#f00")
        assert await dialect.get_resolution("8") == ("Fixed", "Done")
        assert await dialect.find_named_id("priority", "Urgent") == "7"
        assert await dialect.find_named_id("resolution", "Fixed") == "8"
    respx.get(f"{CLOUD_ROOT}/priority").mock(return_value=httpx.Response(200, json={"no": "list"}))
    respx.get(f"{CLOUD_ROOT}/resolution").mock(
        return_value=httpx.Response(200, json=["skip", {"id": "8", "name": "Fixed"}])
    )
    async with dialect_engine() as eng:
        assert await eng.dialect.find_named_id("priority", "Urgent") is None
        assert await eng.dialect.find_named_id("resolution", "Fixed") == "8"
    assert created_p.calls[0].request.read()
    first_priority = created_p.calls[0].request.content
    assert b"#f00" in first_priority
    assert b'"avatarId":10200' in first_priority.replace(b" ", b"")
    assert b"iconUrl" not in first_priority
    assert b"#808080" in created_p.calls[1].request.content
    assert b'"avatarId":10200' in created_p.calls[1].request.content.replace(b" ", b"")
    assert b"description" not in created_p.calls[1].request.content
    assert b"description" not in created_r.calls[1].request.content
    assert updated_p.call_count == 1
    assert updated_r.called
    with pytest.raises(ReflectionError, match="returned"):
        _named_catalog_payload(["nope"], path="/priority/7")


@pytest.mark.asyncio
@respx.mock
async def test_create_priority_requires_a_system_avatar():
    from stint.exceptions import ReflectionError
    from tests.test_dialect import _cloud_engine as dialect_engine

    path = f"{CLOUD_ROOT}/avatar/priority/system"
    respx.get(path).mock(return_value=httpx.Response(200, json=["nope"]))
    async with dialect_engine() as eng:
        with pytest.raises(ReflectionError, match="returned"):
            await eng.dialect.create_priority(name="Urgent")
    respx.get(path).mock(return_value=httpx.Response(200, json={"system": "nope"}))
    async with dialect_engine() as eng:
        with pytest.raises(ReflectionError, match="no system avatar list"):
            await eng.dialect.create_priority(name="Urgent")
    respx.get(path).mock(
        return_value=httpx.Response(200, json={"system": ["skip", {"id": ""}, {"id": "abc"}, {"name": "x"}]})
    )
    async with dialect_engine() as eng:
        with pytest.raises(ReflectionError, match="no system priority avatar"):
            await eng.dialect.create_priority(name="Urgent")


@pytest.mark.asyncio
@respx.mock
async def test_dialect_get_priority_rejects_non_object():
    from stint.exceptions import ReflectionError
    from tests.test_dialect import _cloud_engine as dialect_engine

    respx.get(f"{CLOUD_ROOT}/priority/7").mock(return_value=httpx.Response(200, json=["nope"]))
    async with dialect_engine() as eng:
        with pytest.raises(ReflectionError, match="returned"):
            await eng.dialect.get_priority("7")


def _mark(state: StateFile, kind: str, alias: str, name: str) -> None:
    from stint.state.file import PendingCreate

    state.pending_creates[f"{kind}:{alias}"] = PendingCreate(kind=kind, alias=alias, name=name)


async def _run_op(engine: Engine, state: StateFile, body):
    from stint.migrations.context import MigrationContext, reset_context, set_context

    ctx = MigrationContext(engine=engine, state=state, direction="upgrade")
    token = set_context(ctx)
    try:
        return await body()
    finally:
        reset_context(token)


@pytest.mark.asyncio
@respx.mock
async def test_catalog_ops_create_adopt_update_and_resume():
    from stint import op
    from stint.exceptions import ConfigurationError
    from stint.state.file import SimpleMapping
    from tests.test_dialect import _cloud_engine as dialect_engine

    respx.get(f"{CLOUD_ROOT}/avatar/priority/system").mock(
        return_value=httpx.Response(200, json={"system": [{"id": "10200"}]})
    )
    respx.post(f"{CLOUD_ROOT}/priority").mock(return_value=httpx.Response(201, json={"id": "7"}))
    respx.post(f"{CLOUD_ROOT}/resolution").mock(return_value=httpx.Response(201, json={"id": "8"}))
    put_p = respx.put(f"{CLOUD_ROOT}/priority/7").mock(return_value=httpx.Response(204))
    put_r = respx.put(f"{CLOUD_ROOT}/resolution/8").mock(return_value=httpx.Response(204))
    respx.get(f"{CLOUD_ROOT}/resolution/8").mock(
        return_value=httpx.Response(200, json={"id": "8", "name": "Fixed", "description": ""})
    )
    respx.get(f"{CLOUD_ROOT}/priority").mock(return_value=httpx.Response(200, json=[{"id": "1", "name": "High"}]))
    respx.get(f"{CLOUD_ROOT}/resolution").mock(return_value=httpx.Response(200, json=[{"id": "10", "name": "Fixed"}]))
    state = StateFile(env="dev", jira_url=BASE)
    engine = dialect_engine()
    try:
        created = await _run_op(
            engine,
            state,
            lambda: op.create_priority(alias="urgent", name="Urgent", description="Now", status_color="#f00"),
        )
        assert created == "7"
        again = await _run_op(engine, state, lambda: op.create_priority(alias="urgent", name="Urgent"))
        assert again == "7"
        await _run_op(engine, state, lambda: op.update_priority(alias="urgent", description="Soon"))
        await _run_op(engine, state, lambda: op.update_priority(alias="urgent"))
        adopted = await _run_op(engine, state, lambda: op.adopt_priority(alias="high", name="High", priority_id="1"))
        assert adopted == "1"
        same = await _run_op(engine, state, lambda: op.adopt_priority(alias="high", name="High", priority_id="1"))
        assert same == "1"
        with pytest.raises(ConfigurationError, match="already mapped"):
            await _run_op(engine, state, lambda: op.adopt_priority(alias="high", name="High", priority_id="2"))

        created_r = await _run_op(
            engine, state, lambda: op.create_resolution(alias="later", name="Later", description="Wait")
        )
        assert created_r == "8"
        again_r = await _run_op(engine, state, lambda: op.create_resolution(alias="later", name="Later"))
        assert again_r == "8"
        state.resolutions["fixed"] = SimpleMapping(id="8")
        await _run_op(engine, state, lambda: op.update_resolution(alias="fixed", description="Done"))
        await _run_op(engine, state, lambda: op.update_resolution(alias="fixed", name="Fixed"))
        await _run_op(engine, state, lambda: op.update_resolution(alias="fixed"))
        adopted_r = await _run_op(
            engine, state, lambda: op.adopt_resolution(alias="fixed_live", name="Fixed", resolution_id="10")
        )
        assert adopted_r == "10"
        same_r = await _run_op(
            engine, state, lambda: op.adopt_resolution(alias="fixed_live", name="Fixed", resolution_id="10")
        )
        assert same_r == "10"
        with pytest.raises(ConfigurationError, match="already mapped"):
            await _run_op(
                engine, state, lambda: op.adopt_resolution(alias="fixed_live", name="Fixed", resolution_id="11")
            )

        resume = StateFile(env="dev", jira_url=BASE)
        _mark(resume, "priority", "high", "High")
        resumed = await _run_op(engine, resume, lambda: op.create_priority(alias="high", name="High"))
        assert resumed == "1"
        resume_r = StateFile(env="dev", jira_url=BASE)
        _mark(resume_r, "resolution", "fixed", "Fixed")
        resumed_r = await _run_op(engine, resume_r, lambda: op.create_resolution(alias="fixed", name="Fixed"))
        assert resumed_r == "10"
    finally:
        await engine.close()
    assert put_p.called
    assert put_r.called


@pytest.mark.asyncio
@respx.mock
async def test_create_priority_requires_alias():
    from stint import op
    from stint.exceptions import ConfigurationError
    from tests.test_dialect import _cloud_engine as dialect_engine

    engine = dialect_engine()
    try:
        with pytest.raises(ConfigurationError, match="non-empty alias"):
            await _run_op(engine, StateFile(env="dev", jira_url=BASE), lambda: op.create_priority(alias="", name="X"))
        with pytest.raises(ConfigurationError, match="non-empty alias"):
            await _run_op(engine, StateFile(env="dev", jira_url=BASE), lambda: op.create_resolution(alias="", name="X"))
        with pytest.raises(ConfigurationError, match="non-empty alias"):
            await _run_op(
                engine,
                StateFile(env="dev", jira_url=BASE),
                lambda: op.adopt_priority(alias="", name="X", priority_id="1"),
            )
        with pytest.raises(ConfigurationError, match="non-empty alias"):
            await _run_op(
                engine,
                StateFile(env="dev", jira_url=BASE),
                lambda: op.adopt_resolution(alias="", name="X", resolution_id="1"),
            )
        with pytest.raises(ConfigurationError, match="not present in state"):
            await _run_op(
                engine, StateFile(env="dev", jira_url=BASE), lambda: op.update_priority(alias="missing", name="X")
            )
        with pytest.raises(ConfigurationError, match="not present in state"):
            await _run_op(
                engine,
                StateFile(env="dev", jira_url=BASE),
                lambda: op.update_resolution(alias="missing", name="X"),
            )
    finally:
        await engine.close()
