"""Priority and resolution catalogs: reflect, declare, and check."""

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
                {"id": "1", "name": "High", "description": "Major"},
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
