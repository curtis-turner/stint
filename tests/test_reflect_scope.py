"""Reflection scope: nested reads follow state ids and declared names."""

from __future__ import annotations

from typing import Any, ClassVar

import httpx
import pytest
import respx

from stint.dialects.jira.cloud.reflect_scope import build_reflection_scope
from stint.fields import CustomField, SelectField
from stint.schema.issuetype import IssueType
from stint.schema.project import Project
from stint.schema.screen import Screen
from stint.schema.security import SecurityLevel, SecurityScheme
from stint.state.file import CustomFieldMapping, ProjectMapping, ScreenMapping, SecuritySchemeMapping, StateFile
from tests._stubs import stub_field_context_nested_reads, stub_project_components_and_versions, stub_workflows
from tests.test_dialect import (
    BASE,
    CLOUD_ROOT,
    _cloud_engine,
    _paginated,
    _paginated_security_schemes,
)

_SELECT = "com.atlassian.jira.plugin.system.customfieldtypes:select"


def _declare_managed() -> None:
    CustomField(alias="severity", name="Severity", type=SelectField, options=["S1"])
    Screen(alias="create", name="Create Screen", fields=["Summary"])
    SecurityScheme(alias="sec", name="Sec", levels=[SecurityLevel(name="Admins")])

    class Bug(IssueType):
        __alias__ = "bug"
        summary: str

    class Plat(Project):
        __key__ = "PLAT"
        __issuetypes__: ClassVar[list] = [Bug]


def _state_with_ids() -> StateFile:
    state = StateFile(env="dev", jira_url=BASE)
    state.custom_fields["severity"] = CustomFieldMapping(id="customfield_1")
    state.screens["create"] = ScreenMapping(id="10100")
    state.projects["plat"] = ProjectMapping(id="10000", key="PLAT")
    state.security_schemes["sec"] = SecuritySchemeMapping(id="10000")
    return state


def _stub_catalog(mock: respx.MockRouter) -> None:
    """Empty tenant listings, without the per-project role/permission regexes.

    Those regexes would swallow the managed/unmanaged project routes this
    module asserts were called or skipped.
    """
    mock.get(f"{CLOUD_ROOT}/serverInfo").mock(
        return_value=httpx.Response(
            200,
            json={"baseUrl": BASE, "version": "1001.0.0", "deploymentType": "Cloud"},
        )
    )
    mock.get(f"{CLOUD_ROOT}/field").mock(return_value=httpx.Response(200, json=[]))
    mock.get(f"{CLOUD_ROOT}/field/search").mock(return_value=httpx.Response(200, json=_paginated([])))
    mock.get(f"{CLOUD_ROOT}/issuetype").mock(return_value=httpx.Response(200, json=[]))
    mock.get(f"{CLOUD_ROOT}/project/search").mock(return_value=httpx.Response(200, json=_paginated([])))
    mock.get(f"{CLOUD_ROOT}/screens").mock(return_value=httpx.Response(200, json=_paginated([])))
    mock.get(f"{CLOUD_ROOT}/screenscheme").mock(return_value=httpx.Response(200, json=_paginated([])))
    mock.get(f"{CLOUD_ROOT}/issuetypescheme").mock(return_value=httpx.Response(200, json=_paginated([])))
    mock.get(f"{CLOUD_ROOT}/issuetypescheme/mapping").mock(return_value=httpx.Response(200, json=_paginated([])))
    mock.get(f"{CLOUD_ROOT}/issuetypescheme/project").mock(return_value=httpx.Response(200, json=_paginated([])))
    mock.get(f"{CLOUD_ROOT}/issuetypescreenscheme").mock(return_value=httpx.Response(200, json=_paginated([])))
    mock.get(f"{CLOUD_ROOT}/issuetypescreenscheme/project").mock(return_value=httpx.Response(200, json=_paginated([])))
    mock.get(f"{CLOUD_ROOT}/fieldconfiguration").mock(return_value=httpx.Response(200, json=_paginated([])))
    mock.get(f"{CLOUD_ROOT}/fieldconfigurationscheme").mock(return_value=httpx.Response(200, json=_paginated([])))
    mock.get(f"{CLOUD_ROOT}/fieldconfigurationscheme/project").mock(
        return_value=httpx.Response(200, json=_paginated([]))
    )
    mock.get(f"{CLOUD_ROOT}/issuesecurityschemes").mock(
        return_value=httpx.Response(200, json=_paginated_security_schemes([]))
    )
    mock.get(f"{CLOUD_ROOT}/issuesecurityschemes/project").mock(return_value=httpx.Response(200, json=_paginated([])))
    mock.get(f"{CLOUD_ROOT}/role").mock(return_value=httpx.Response(200, json=_paginated([])))
    mock.get(f"{CLOUD_ROOT}/permissionscheme").mock(return_value=httpx.Response(200, json={"permissionSchemes": []}))
    stub_workflows(mock, CLOUD_ROOT)
    stub_field_context_nested_reads(mock, CLOUD_ROOT)
    stub_project_components_and_versions(mock, CLOUD_ROOT)


def _stub_two_of_everything(mock: respx.MockRouter) -> dict[str, Any]:
    """Managed and unmanaged twins for every nested reflect read."""
    _stub_catalog(mock)
    mock.get(f"{CLOUD_ROOT}/field/search").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {"id": "customfield_1", "name": "Severity", "schema": {"custom": _SELECT}},
                    {"id": "customfield_2", "name": "Other Select", "schema": {"custom": _SELECT}},
                ]
            ),
        )
    )
    managed_ctx = mock.get(f"{CLOUD_ROOT}/field/customfield_1/context").mock(
        return_value=httpx.Response(
            200, json=_paginated([{"id": "20000", "name": "Default Context", "isGlobalContext": True}])
        )
    )
    unmanaged_ctx = mock.get(f"{CLOUD_ROOT}/field/customfield_2/context").mock(
        return_value=httpx.Response(
            200, json=_paginated([{"id": "20001", "name": "Default Context", "isGlobalContext": True}])
        )
    )
    mock.get(f"{CLOUD_ROOT}/field/customfield_1/context/20000/option").mock(
        return_value=httpx.Response(200, json=_paginated([{"id": "30001", "value": "S1"}]))
    )
    mock.get(f"{CLOUD_ROOT}/field/customfield_2/context/20001/option").mock(
        return_value=httpx.Response(200, json=_paginated([{"id": "30002", "value": "X"}]))
    )
    mock.get(f"{CLOUD_ROOT}/screens").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {"id": "10100", "name": "Create Screen", "description": ""},
                    {"id": "10101", "name": "Other Screen", "description": ""},
                ]
            ),
        )
    )
    managed_tabs = mock.get(f"{CLOUD_ROOT}/screens/10100/tabs").mock(
        return_value=httpx.Response(200, json=[{"id": "11000", "name": "Field Tab"}])
    )
    unmanaged_tabs = mock.get(f"{CLOUD_ROOT}/screens/10101/tabs").mock(
        return_value=httpx.Response(200, json=[{"id": "11001", "name": "Field Tab"}])
    )
    mock.get(f"{CLOUD_ROOT}/screens/10100/tabs/11000/fields").mock(
        return_value=httpx.Response(200, json=[{"id": "summary", "name": "Summary"}])
    )
    mock.get(f"{CLOUD_ROOT}/screens/10101/tabs/11001/fields").mock(
        return_value=httpx.Response(200, json=[{"id": "summary", "name": "Summary"}])
    )
    mock.get(f"{CLOUD_ROOT}/project/search").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {"id": "10000", "key": "PLAT", "name": "Platform", "style": "classic"},
                    {"id": "10001", "key": "OTHER", "name": "Other", "style": "classic"},
                ]
            ),
        )
    )
    managed_roles = mock.get(f"{CLOUD_ROOT}/project/10000/role").mock(
        return_value=httpx.Response(200, json={"Administrators": f"{CLOUD_ROOT}/project/10000/role/10360"})
    )
    unmanaged_roles = mock.get(f"{CLOUD_ROOT}/project/10001/role").mock(
        return_value=httpx.Response(200, json={"Administrators": f"{CLOUD_ROOT}/project/10001/role/10360"})
    )
    mock.get(f"{CLOUD_ROOT}/project/10000/role/10360").mock(return_value=httpx.Response(200, json={"actors": []}))
    mock.get(f"{CLOUD_ROOT}/project/10001/role/10360").mock(return_value=httpx.Response(200, json={"actors": []}))
    managed_perm = mock.get(f"{CLOUD_ROOT}/project/10000/permissionscheme").mock(
        return_value=httpx.Response(200, json={"id": 20000, "name": "Perm"})
    )
    unmanaged_perm = mock.get(f"{CLOUD_ROOT}/project/10001/permissionscheme").mock(
        return_value=httpx.Response(200, json={"id": 20000, "name": "Perm"})
    )
    mock.get(f"{CLOUD_ROOT}/issuesecurityschemes").mock(
        return_value=httpx.Response(
            200,
            json=_paginated_security_schemes(
                [
                    {"id": 10000, "name": "Sec", "description": "", "defaultSecurityLevelId": 10021},
                    {"id": 10001, "name": "Other Sec", "description": "", "defaultSecurityLevelId": 10022},
                ]
            ),
        )
    )
    managed_sec = mock.get(f"{CLOUD_ROOT}/issuesecurityschemes/10000").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": 10000,
                "levels": [{"id": 10021, "name": "Admins", "description": "", "isDefault": True, "members": []}],
            },
        )
    )
    unmanaged_sec = mock.get(f"{CLOUD_ROOT}/issuesecurityschemes/10001").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": 10001,
                "levels": [{"id": 10022, "name": "Admins", "description": "", "isDefault": True, "members": []}],
            },
        )
    )
    mock.get(f"{CLOUD_ROOT}/issuesecurityschemes/level/member").mock(
        return_value=httpx.Response(200, json=_paginated([]))
    )
    return {
        "managed_ctx": managed_ctx,
        "unmanaged_ctx": unmanaged_ctx,
        "managed_tabs": managed_tabs,
        "unmanaged_tabs": unmanaged_tabs,
        "managed_roles": managed_roles,
        "unmanaged_roles": unmanaged_roles,
        "managed_perm": managed_perm,
        "unmanaged_perm": unmanaged_perm,
        "managed_sec": managed_sec,
        "unmanaged_sec": unmanaged_sec,
    }


def test_build_reflection_scope_is_none_without_schema_or_state():
    assert build_reflection_scope() is None
    assert build_reflection_scope(StateFile(env="dev", jira_url=BASE)) is None


def test_build_reflection_scope_collects_declared_names_and_state_ids():
    _declare_managed()
    scope = build_reflection_scope(_state_with_ids())
    assert scope is not None
    assert scope.includes_field("customfield_1", "Renamed")
    assert scope.includes_field("customfield_9", "Severity")
    assert not scope.includes_field("customfield_2", "Other Select")
    assert scope.includes_screen("10100", "Renamed Screen")
    assert scope.includes_screen("9", "Create Screen")
    assert not scope.includes_screen("10101", "Other Screen")
    assert scope.includes_project("10000", "OLD")
    assert scope.includes_project("9", "PLAT")
    assert not scope.includes_project("10001", "OTHER")
    assert scope.includes_security("10000", "Renamed Sec")
    assert scope.includes_security("9", "Sec")
    assert not scope.includes_security("10001", "Other Sec")


def test_build_reflection_scope_skips_empty_state_ids_and_keys():
    state = StateFile(env="dev", jira_url=BASE)
    state.custom_fields["blank"] = CustomFieldMapping(id="")
    state.screens["blank"] = ScreenMapping(id="")
    state.projects["no-id"] = ProjectMapping(id="", key="KEEP")
    state.projects["no-key"] = ProjectMapping(id="10000", key="")
    state.security_schemes["blank"] = SecuritySchemeMapping(id="")
    scope = build_reflection_scope(state)
    assert scope is not None
    assert scope.project_ids == frozenset({"10000"})
    assert scope.project_keys == frozenset({"KEEP"})
    assert scope.field_ids == frozenset()
    assert scope.screen_ids == frozenset()
    assert scope.security_ids == frozenset()


def test_build_reflection_scope_uses_security_alias_when_name_is_empty():
    SecurityScheme(alias="bug_security", levels=[SecurityLevel(name="Admins")])
    scope = build_reflection_scope()
    assert scope is not None
    assert scope.includes_security("1", "bug_security")


@pytest.mark.asyncio
@respx.mock
async def test_reflect_without_scope_still_reads_the_whole_tenant():
    routes = _stub_two_of_everything(respx.mock)
    async with _cloud_engine() as eng:
        snap = await eng.reflect()
    assert snap.custom_fields["customfield_2"].options == {"X": "30002"}
    assert snap.screens["10101"].tabs[0].fields == ("summary",)
    assert "Administrators" in snap.projects["OTHER"].roles
    assert snap.projects["OTHER"].permission_scheme_id == "20000"
    assert snap.security_schemes["10001"].levels[0].name == "Admins"
    assert routes["unmanaged_ctx"].called
    assert routes["unmanaged_tabs"].called
    assert routes["unmanaged_roles"].called
    assert routes["unmanaged_perm"].called
    assert routes["unmanaged_sec"].called


@pytest.mark.asyncio
@respx.mock
async def test_reflect_with_declared_names_skips_unmanaged_nested_reads():
    _declare_managed()
    routes = _stub_two_of_everything(respx.mock)
    async with _cloud_engine() as eng:
        snap = await eng.reflect()
    assert snap.custom_fields["customfield_1"].options == {"S1": "30001"}
    assert snap.custom_fields["customfield_2"].options == {}
    assert snap.custom_fields["customfield_2"].name == "Other Select"
    assert snap.screens["10100"].tabs[0].fields == ("summary",)
    assert snap.screens["10101"].name == "Other Screen"
    assert snap.screens["10101"].tabs == ()
    assert "Administrators" in snap.projects["PLAT"].roles
    assert snap.projects["PLAT"].permission_scheme_id == "20000"
    assert snap.projects["OTHER"].roles == {}
    assert snap.projects["OTHER"].permission_scheme_id is None
    assert snap.security_schemes["10000"].levels[0].name == "Admins"
    assert snap.security_schemes["10001"].name == "Other Sec"
    assert snap.security_schemes["10001"].levels == []
    assert routes["managed_ctx"].called
    assert not routes["unmanaged_ctx"].called
    assert routes["managed_tabs"].called
    assert not routes["unmanaged_tabs"].called
    assert routes["managed_roles"].called
    assert not routes["unmanaged_roles"].called
    assert routes["managed_perm"].called
    assert not routes["unmanaged_perm"].called
    assert routes["managed_sec"].called
    assert not routes["unmanaged_sec"].called


@pytest.mark.asyncio
@respx.mock
async def test_reflect_with_state_ids_reads_renamed_live_objects():
    state = _state_with_ids()
    routes = _stub_two_of_everything(respx.mock)
    # Live names no longer match the declarations; state ids still do.
    respx.get(f"{CLOUD_ROOT}/field/search").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {"id": "customfield_1", "name": "Renamed Severity", "schema": {"custom": _SELECT}},
                    {"id": "customfield_2", "name": "Other Select", "schema": {"custom": _SELECT}},
                ]
            ),
        )
    )
    respx.get(f"{CLOUD_ROOT}/screens").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {"id": "10100", "name": "Renamed Create", "description": ""},
                    {"id": "10101", "name": "Other Screen", "description": ""},
                ]
            ),
        )
    )
    respx.get(f"{CLOUD_ROOT}/project/search").mock(
        return_value=httpx.Response(
            200,
            json=_paginated(
                [
                    {"id": "10000", "key": "PLAT", "name": "Platform", "style": "classic"},
                    {"id": "10001", "key": "OTHER", "name": "Other", "style": "classic"},
                ]
            ),
        )
    )
    respx.get(f"{CLOUD_ROOT}/issuesecurityschemes").mock(
        return_value=httpx.Response(
            200,
            json=_paginated_security_schemes(
                [
                    {"id": 10000, "name": "Renamed Sec", "description": "", "defaultSecurityLevelId": 10021},
                    {"id": 10001, "name": "Other Sec", "description": "", "defaultSecurityLevelId": 10022},
                ]
            ),
        )
    )
    async with _cloud_engine() as eng:
        snap = await eng.reflect(state=state)
    assert snap.custom_fields["customfield_1"].options == {"S1": "30001"}
    assert snap.screens["10100"].tabs[0].name == "Field Tab"
    assert "Administrators" in snap.projects["PLAT"].roles
    assert snap.security_schemes["10000"].levels[0].name == "Admins"
    assert not routes["unmanaged_ctx"].called
    assert not routes["unmanaged_tabs"].called
    assert not routes["unmanaged_roles"].called
    assert not routes["unmanaged_perm"].called
    assert not routes["unmanaged_sec"].called


@pytest.mark.asyncio
async def test_check_project_passes_state_into_reflect():
    from stint.check import check_project
    from tests.test_check import _CREATE_FIELDS, Platform, _engine_with, _snapshot, _state

    engine, stub = _engine_with(_snapshot(), _CREATE_FIELDS)
    seen: dict[str, Any] = {}
    original = stub.reflect

    async def _record(**kwargs: Any) -> Any:
        seen.update(kwargs)
        return await original(**kwargs)

    stub.reflect = _record  # type: ignore[method-assign]
    state = _state()
    await check_project(engine, Platform, state)
    assert seen.get("state") is state
