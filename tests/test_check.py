"""Runtime schema check: engine.check(Project, state) — issue #50.

Read-only: one reflect plus one createmeta GET, then compare the declared
project against the snapshot. The dialect is stubbed (no HTTP) so the tests
exercise the comparison logic.
"""

from __future__ import annotations

import sys
from typing import Annotated, Any, ClassVar, Literal, cast

import pytest
import respx

from stint import StateFile
from stint.engine import Engine
from stint.exceptions import ConfigurationError
from stint.fields import CascadingSelectField, CustomField, SelectField
from stint.registry import registry
from stint.schema.issuetype import IssueType
from stint.schema.project import Project
from stint.state.file import (
    CustomFieldMapping,
    FieldConfigurationMapping,
    ProjectMapping,
    SimpleMapping,
)
from stint.state.snapshot import (
    CustomFieldSnapshot,
    IssueTypeSchemeSnapshot,
    IssueTypeSnapshot,
    ProjectSnapshot,
    ServerInfoSnapshot,
    Snapshot,
)

BASE = "https://jira.example.com"


@pytest.fixture(autouse=True)
def _unload_example_modules():
    sys.modules.pop("examples.company_managed.platform_schema", None)
    yield
    sys.modules.pop("examples.company_managed.platform_schema", None)


severity_field = CustomField(
    alias="bug_severity",
    name="Bug Severity",
    type=SelectField,
    options=["S1", "S2"],
    description="How bad is it",
)


class Bug(IssueType):
    __alias__ = "bug"
    __title__ = "Bug"
    summary: str
    severity: Annotated[Literal["S1", "S2"], severity_field]


class Platform(Project):
    __key__ = "PLAT"
    __issuetypes__: ClassVar[list] = [Bug]


cascading_env_field = CustomField(
    alias="deployment_env",
    name="Environment",
    type=CascadingSelectField,
    options=["dev"],
    child_options={"dev": ["eu"]},
)


class CascBug(IssueType):
    __alias__ = "casc_bug"
    __title__ = "Casc Bug"
    summary: str
    env: Annotated[tuple[Literal["dev"], Literal["eu"]] | None, cascading_env_field]


class CascProject(Project):
    __key__ = "CASC"
    __issuetypes__: ClassVar[list] = [CascBug]


class _StubDialect:
    name = "jira_cloud"

    def __init__(self, snapshot: Any, createmeta: dict[str, set[str]]) -> None:
        self._snapshot = snapshot
        self._createmeta = createmeta
        self.reflect_calls = 0

    async def reflect(self, **_kwargs: Any) -> Any:
        self.reflect_calls += 1
        return self._snapshot

    async def get_createmeta(self, project_key: str) -> dict[str, Any]:
        # Return raw-shape createmeta: issuetype id -> fields dict.
        return {
            "projects": [
                {
                    "key": project_key,
                    "issuetypes": [
                        {"id": it_id, "fields": {k: {} for k in keys}} for it_id, keys in self._createmeta.items()
                    ],
                }
            ]
        }

    async def resolve_user(self, value: str) -> str:
        return {"svc@example.com": "acct-svc"}.get(value, value)

    async def resolve_security_level_member(self, *, member_type: str, member_value: str) -> str:
        return await self.resolve_user(member_value)

    async def resolve_permission_holder(self, holder_type: str, declared_value: str) -> str:
        if holder_type == "user":
            return await self.resolve_user(declared_value)
        return declared_value


def _engine_with(snapshot: Any, createmeta: dict[str, set[str]]) -> tuple[Engine, _StubDialect]:
    stub = _StubDialect(snapshot, createmeta)
    engine = Engine(
        base_url=BASE,
        dialect=cast("Any", stub),
        client=cast("Any", None),
    )
    return engine, stub


def _engine_reflect_403(createmeta: dict[str, set[str]]) -> tuple[Engine, _StubDialect]:
    """The least-privilege engine: tenant reflection 403s (Administer
    Jira missing); createmeta still answers."""
    stub = _StubDialect(None, createmeta)

    async def _refused(**_kwargs: Any) -> Any:
        from stint.exceptions import PermissionError

        raise PermissionError(
            "403 from /rest/api/3/screens: likely insufficient permission. Check the "
            "permission the endpoint needs (... Jira Site Admin ...)."
        )

    stub.reflect = _refused  # type: ignore[method-assign]
    engine = Engine(
        base_url=BASE,
        dialect=cast("Any", stub),
        client=cast("Any", None),
    )
    return engine, stub


def _state() -> StateFile:
    state = StateFile(env="dev", jira_url=BASE)
    state.custom_fields["bug_severity"] = CustomFieldMapping(id="customfield_10044", options={"S1": "100", "S2": "101"})
    state.issuetypes["bug"] = SimpleMapping(id="10010")
    state.projects["PLAT"] = ProjectMapping(id="proj-1", key="PLAT")
    return state


def _snapshot(
    *,
    severity_options: dict[str, str] | None = None,
    severity_description: str = "How bad is it",
    bug_name: str = "Bug",
    scheme_members: tuple[str, ...] = ("10010",),
    with_scheme: bool = True,
) -> Any:
    options = severity_options if severity_options is not None else {"S1": "100", "S2": "101"}
    proj = ProjectSnapshot(
        id="proj-1",
        key="PLAT",
        name="Platform",
        issuetype_scheme_id="its-1" if with_scheme else None,
    )
    return _make_snapshot(
        proj=proj,
        severity_options=options,
        severity_description=severity_description,
        bug_name=bug_name,
        scheme_members=scheme_members,
    )


def _make_snapshot(
    *, proj: Any, severity_options: dict, severity_description: str, bug_name: str, scheme_members: tuple[str, ...]
) -> Any:
    snap = Snapshot(server_info=ServerInfoSnapshot(deployment_type="Cloud", version="1000", base_url=BASE))
    snap.projects[proj.key] = proj
    snap.custom_fields["customfield_10044"] = CustomFieldSnapshot(
        id="customfield_10044",
        name="Bug Severity",
        type_id="customfieldtypes:select",
        options=dict(severity_options),
        description=severity_description,
    )
    snap.issuetypes["10010"] = IssueTypeSnapshot(id="10010", name=bug_name)
    snap.issuetype_schemes["its-1"] = IssueTypeSchemeSnapshot(id="its-1", name="s", issuetype_ids=tuple(scheme_members))
    return snap


_CREATE_FIELDS = {"10010": {"summary", "customfield_10044"}}


# ── happy path ───────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_in_sync_project_reports_no_errors_or_warnings():
    engine, stub = _engine_with(_snapshot(), _CREATE_FIELDS)
    report = await engine.check(Platform, _state())
    assert report.ok
    assert report.warnings == []
    # Read-only: exactly one reflect, no writes.
    assert stub.reflect_calls == 1


@pytest.mark.asyncio
async def test_check_reuses_a_provided_snapshot_without_reflecting():
    engine, stub = _engine_with(_snapshot(), _CREATE_FIELDS)
    snapshot = await engine.reflect()
    assert stub.reflect_calls == 1
    report = await engine.check(Platform, _state(), snapshot=snapshot)
    assert report.ok
    assert stub.reflect_calls == 1


@pytest.mark.asyncio
async def test_check_reuses_a_permission_error_without_reflecting():
    engine, stub = _engine_reflect_403(_CREATE_FIELDS)
    from stint.exceptions import PermissionError

    async def _should_not_reflect(**_kwargs: Any) -> Any:
        raise AssertionError("reflect should not run when permission_error is provided")

    stub.reflect = _should_not_reflect  # type: ignore[method-assign]
    error = PermissionError("403 from /rest/api/3/screens")
    report = await engine.check(Platform, _state(), permission_error=error)
    assert report.errors == []
    assert any("Administer Jira" in info for info in report.infos)


@pytest.mark.asyncio
async def test_raise_for_errors_passes_when_ok():
    engine, _ = _engine_with(_snapshot(), _CREATE_FIELDS)
    report = await engine.check(Platform, _state())
    report.raise_for_errors()  # must not raise


# ── errors ───────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_missing_custom_field_is_an_error():
    snap = _snapshot()
    del snap.custom_fields["customfield_10044"]
    engine, _ = _engine_with(snap, _CREATE_FIELDS)
    report = await engine.check(Platform, _state())
    assert not report.ok
    assert any("does not exist on the tenant" in e and "bug_severity" in e for e in report.errors)


@pytest.mark.asyncio
async def test_missing_option_is_an_error_naming_the_live_options():
    engine, _ = _engine_with(_snapshot(severity_options={"S1": "100"}), _CREATE_FIELDS)
    report = await engine.check(Platform, _state())
    assert any("missing from field" in e and "'S2'" in e for e in report.errors)


@pytest.mark.asyncio
async def test_missing_issuetype_is_an_error():
    snap = _snapshot()
    del snap.issuetypes["10010"]
    engine, _ = _engine_with(snap, _CREATE_FIELDS)
    report = await engine.check(Platform, _state())
    assert any("does not exist on the tenant" in e for e in report.errors)


@pytest.mark.asyncio
async def test_issuetype_not_on_the_project_scheme_is_an_error():
    engine, _ = _engine_with(_snapshot(scheme_members=("99999",)), _CREATE_FIELDS)
    report = await engine.check(Platform, _state())
    assert any("not on project PLAT's issue-type scheme" in e for e in report.errors)


@pytest.mark.asyncio
async def test_missing_project_is_an_error():
    snap = _snapshot()
    del snap.projects["PLAT"]
    engine, _ = _engine_with(snap, _CREATE_FIELDS)
    report = await engine.check(Platform, _state())
    assert any("does not exist on the tenant" in e for e in report.errors)


@pytest.mark.asyncio
async def test_field_not_on_the_create_screen_is_an_error():
    engine, _ = _engine_with(_snapshot(), {"10010": {"summary"}})  # no customfield
    report = await engine.check(Platform, _state())
    assert any("not on the create screen" in e and "customfield_10044" in e for e in report.errors)


@pytest.mark.asyncio
async def test_raise_for_errors_raises_a_configuration_error_naming_them():
    engine, _ = _engine_with(_snapshot(severity_options={"S1": "100"}), _CREATE_FIELDS)
    report = await engine.check(Platform, _state())
    with pytest.raises(ConfigurationError) as excinfo:
        report.raise_for_errors()
    assert "PLAT" in str(excinfo.value)
    assert "'S2'" in str(excinfo.value)


# ── warnings (drift that does not block) ─────────────────────────────
@pytest.mark.asyncio
async def test_extra_option_is_a_warning_not_an_error():
    engine, _ = _engine_with(_snapshot(severity_options={"S1": "100", "S2": "101", "S3": "102"}), _CREATE_FIELDS)
    report = await engine.check(Platform, _state())
    assert report.ok  # warnings do not block
    assert any("not declared in the schema" in w and "'S3'" in w for w in report.warnings)


@pytest.mark.asyncio
async def test_renamed_issuetype_is_a_warning():
    engine, _ = _engine_with(_snapshot(bug_name="Defect"), _CREATE_FIELDS)
    report = await engine.check(Platform, _state())
    assert report.ok
    assert any("renamed on the tenant" in w and "'Defect'" in w for w in report.warnings)


@pytest.mark.asyncio
async def test_renamed_field_description_is_a_warning():
    engine, _ = _engine_with(_snapshot(severity_description="Now with more detail"), _CREATE_FIELDS)
    report = await engine.check(Platform, _state())
    assert report.ok
    assert any("description changed" in w for w in report.warnings)


@pytest.mark.asyncio
async def test_no_scheme_binding_skips_the_on_project_check():
    engine, _ = _engine_with(_snapshot(with_scheme=False), _CREATE_FIELDS)
    report = await engine.check(Platform, _state())
    assert report.ok  # cannot determine membership: no false error


@pytest.mark.asyncio
async def test_state_missing_issuetype_is_an_error_naming_the_fix():
    state = _state()
    del state.issuetypes["bug"]
    engine, _ = _engine_with(_snapshot(), _CREATE_FIELDS)
    report = await engine.check(Platform, state)
    assert any("not in state" in e and "stamp" in e for e in report.errors)


# ── CLI ───────────────────────────────────────────────────────────────
def test_cli_check_reports_an_unknown_schema_module():
    from stint.cli.main import main

    rc = main(["check", "--schema", "no.such.module", "--state", "/tmp/unused.yaml"])
    assert rc == 1


def test_cli_check_reports_a_schema_without_projects(tmp_path):
    schema_file = tmp_path / "schema_no_project.py"
    schema_file.write_text(
        "from stint import IssueType\n\n\nclass Plain(IssueType):\n    __alias__ = 'plain'\n",
        encoding="utf-8",
    )
    from stint.cli.main import main

    rc = main(["check", "--schema", str(schema_file), "--state", str(tmp_path / "unused.yaml")])
    assert rc == 1


# ── Cloud createmeta request shape ────────────────────────────────────
@pytest.mark.asyncio
@respx.mock
async def test_cloud_createmeta_asks_for_the_fields_expand():
    """``expand=projects.issuetypes.fields`` is the expand Jira honors for
    embedding each issuetype's create-screen fields: a bare ``expand=fields``
    answers the issue types WITHOUT them, so every declared field reported
    "not on the create screen" while inserts setting those fields succeeded
    (live tenant, 2026-11)."""
    import httpx

    from stint import PATAuth, create_engine

    respx.get(f"{BASE}/rest/api/3/issue/createmeta").mock(return_value=httpx.Response(200, json={"projects": []}))
    engine = create_engine(f"jira_cloud+{BASE}", auth=PATAuth("tok"))
    try:
        await engine.dialect.get_createmeta("PLAT")
    finally:
        await engine.close()
    route = respx.get(f"{BASE}/rest/api/3/issue/createmeta")
    params = route.calls[0].request.url.params
    assert params["projectKeys"] == "PLAT"
    assert params["expand"] == "projects.issuetypes.fields"


# ── degraded (least-privilege) check ─────────────────────────────────
@pytest.mark.asyncio
async def test_degraded_check_verifies_create_screen_coverage_without_snapshot():
    """reflect 403s (Administer Jira missing) -> the degraded check: no
    errors when the create-screen contract holds, and an info line naming
    what was NOT verified."""
    engine, _stub = _engine_reflect_403(_CREATE_FIELDS)
    report = await engine.check(Platform, _state())
    assert report.errors == []
    assert any("Administer Jira" in info for info in report.infos)
    assert any("NOT verified" in info for info in report.infos)
    assert not any("option" in e for e in report.errors)  # options were never compared


@pytest.mark.asyncio
async def test_degraded_check_still_reports_field_off_create_screen():
    engine, _ = _engine_reflect_403({"10010": {"summary"}})  # no customfield on create
    report = await engine.check(Platform, _state())
    assert any("not on the create screen" in e for e in report.errors)


@pytest.mark.asyncio
async def test_degraded_check_still_reports_issuetype_gone_from_project():
    engine, _ = _engine_reflect_403({})  # createmeta carries no issuetypes
    report = await engine.check(Platform, _state())
    assert any("is not on project" in e for e in report.errors)


@pytest.mark.asyncio
async def test_degraded_check_reports_custom_field_missing_from_state():
    state = _state()
    del state.custom_fields["bug_severity"]
    engine, _ = _engine_reflect_403(_CREATE_FIELDS)
    report = await engine.check(Platform, state)
    assert any("not in state" in e for e in report.errors)


@pytest.mark.asyncio
async def test_cascading_child_options_checked_per_parent():
    """check() verifies cascading child options per parent: an extra child
    is a warning, not an error (GH #21)."""
    snap = Snapshot(server_info=ServerInfoSnapshot(deployment_type="Cloud", version="1000", base_url=BASE))
    proj = ProjectSnapshot(id="proj-2", key="CASC", name="Cascade", issuetype_scheme_id="its-2")
    snap.projects[proj.key] = proj
    snap.custom_fields["customfield_10099"] = CustomFieldSnapshot(
        id="customfield_10099",
        name="Environment",
        type_id="customfieldtypes:cascadingselect",
        options={"dev": "200"},
        child_options={"dev": {"eu": "300", "us": "301"}},  # extra child "us"
    )
    snap.issuetypes["10011"] = IssueTypeSnapshot(id="10011", name="Casc Bug")
    snap.issuetype_schemes["its-2"] = IssueTypeSchemeSnapshot(id="its-2", name="s", issuetype_ids=("10011",))

    state = StateFile(env="dev", jira_url=BASE)
    state.custom_fields["deployment_env"] = CustomFieldMapping(
        id="customfield_10099",
        options={"dev": "200"},
        child_options={"dev": {"eu": "300", "us": "301"}},
    )
    state.issuetypes["casc_bug"] = SimpleMapping(id="10011")
    state.projects["CASC"] = ProjectMapping(id="proj-2", key="CASC")

    engine, _ = _engine_with(snap, {"10011": {"summary", "customfield_10099"}})
    report = await engine.check(CascProject, state)
    # The declared tree covers "eu"; the extra "us" is the only mismatch.
    assert any("not declared in the schema: ['us']" in w for w in report.warnings)
    assert all("us" not in e for e in report.errors)


@pytest.mark.asyncio
async def test_snake_case_camelcase_system_field_matches_createmeta():
    """A snake_case attr (fix_versions) matches Jira's camelCase createmeta
    id (fixVersions) — the comparison is case-folded in stint's lowercase
    reference space (GH #79). A missing field is still an error."""
    from stint import Project

    class FixBug(IssueType):
        __alias__ = "fix_bug"
        __title__ = "Fix Bug"
        summary: str
        fix_versions: list[str] | None = None

    class FixProject(Project):
        __key__ = "FIXP"
        __issuetypes__: ClassVar[list] = [FixBug]

    snap = Snapshot(server_info=ServerInfoSnapshot(deployment_type="Cloud", version="1000", base_url=BASE))
    proj = ProjectSnapshot(id="proj-3", key="FIXP", name="Fixes", issuetype_scheme_id="its-3")
    snap.projects[proj.key] = proj
    snap.issuetypes["10012"] = IssueTypeSnapshot(id="10012", name="Fix Bug")
    snap.issuetype_schemes["its-3"] = IssueTypeSchemeSnapshot(id="its-3", name="s", issuetype_ids=("10012",))

    state = StateFile(env="dev", jira_url=BASE)
    state.issuetypes["fix_bug"] = SimpleMapping(id="10012")
    state.projects["FIXP"] = ProjectMapping(id="proj-3", key="FIXP")

    # camelCase createmeta id matches the snake_case attr: clean.
    engine, _ = _engine_with(snap, {"10012": {"summary", "fixVersions"}})
    report = await engine.check(FixProject, state)
    assert all("fix_versions" not in e for e in report.errors)

    # absent from createmeta: still an error
    engine, _ = _engine_with(snap, {"10012": {"summary"}})
    report = await engine.check(FixProject, state)
    assert any("fix_versions" in e and "not on the create screen" in e for e in report.errors)


def test_check_reports_field_configuration_flag_drift():
    from stint.check import CheckReport, _check_field_configurations
    from stint.schema.field_config import FieldConfiguration
    from stint.state.snapshot import FieldConfigurationItemSnapshot, FieldConfigurationSnapshot

    fc = FieldConfiguration(alias="bug_fc", name="Bug FC", required=["Summary"])

    class FcBug(IssueType):
        __alias__ = "fc_bug"
        __title__ = "FC Bug"
        summary: str
        __field_configuration__ = fc

    class FcProject(Project):
        __key__ = "PLAT"
        __issuetypes__: ClassVar[list] = [FcBug]

    state = _state()
    state.field_configurations["bug_fc"] = FieldConfigurationMapping(id="fc-1")
    snap = _snapshot()
    snap.field_configurations["fc-1"] = FieldConfigurationSnapshot(
        id="fc-1",
        name="Bug FC",
        items={
            "summary": FieldConfigurationItemSnapshot(field_id="summary", required=False, hidden=False),
            "assignee": FieldConfigurationItemSnapshot(field_id="assignee", required=True, hidden=False),
        },
    )
    report = CheckReport(project="PLAT")
    _check_field_configurations(FcProject, state, snap, report)
    assert any("Summary" in error and "required=True" in error for error in report.errors)
    assert any("assignee" in error and "not in the schema" in error for error in report.errors)


@pytest.mark.asyncio
async def test_check_reports_security_level_the_schema_dropped():
    """stint check used to compare security levels additively, so a level
    removed from the schema still looked fine and kept guarding issues."""
    from stint.check import CheckReport, _check_security_scheme
    from stint.schema.security import SecurityLevel, SecurityLevelMember, SecurityScheme
    from stint.state.file import SecuritySchemeMapping
    from stint.state.snapshot import SecurityLevelMemberSnapshot, SecurityLevelSnapshot, SecuritySchemeSnapshot

    scheme = SecurityScheme(
        alias="sec",
        name="Sec",
        levels=[
            SecurityLevel(
                id="pub",
                name="Public",
                members=[SecurityLevelMember(type="group", name="jira-admins")],
            )
        ],
    )

    class SecProject(Project):
        __key__ = "PLAT"
        __issuetypes__: ClassVar[list] = [Bug]
        __security_scheme__ = scheme

    class _Dialect:
        async def resolve_security_level_member(self, *, member_type: str, member_value: str) -> str:
            return member_value

    state = _state()
    state.security_schemes["sec"] = SecuritySchemeMapping(
        id="sc-1",
        level_ids={"pub": "lv-1"},
    )
    snap = _snapshot()
    snap.projects["PLAT"] = ProjectSnapshot(
        id="proj-1",
        key="PLAT",
        name="Platform",
        issuetype_scheme_id="its-1",
        issue_security_scheme_id="sc-1",
    )
    snap.security_schemes["sc-1"] = SecuritySchemeSnapshot(
        id="sc-1",
        name="Sec",
        levels=[
            SecurityLevelSnapshot(
                id="lv-1",
                name="Public",
                members=(
                    SecurityLevelMemberSnapshot(id="m-1", type="group", name="jira-admins", parameter="jira-admins"),
                ),
            ),
            SecurityLevelSnapshot(id="lv-9", name="Legacy"),
        ],
    )
    report = CheckReport(project="PLAT")
    await _check_security_scheme(_Dialect(), SecProject, state, snap, report)
    assert any("Legacy" in warning and "level_replacements" in warning for warning in report.warnings)
    assert not any("Legacy" in error for error in report.errors)


@pytest.mark.asyncio
async def test_check_reports_schema_drift_from_diff():
    """Check's own comparisons cover the insert path. A declared screen that
    Jira does not have is still drift, and check reports it."""
    from stint.schema.screen import Screen

    registry.register_issuetype(Bug)
    registry.register_project(Platform)
    registry.register_custom_field(severity_field)
    Screen(alias="bug_screen", name="Bug Screen", fields=["Summary"])
    engine, _ = _engine_with(_snapshot(), _CREATE_FIELDS)
    report = await engine.check(Platform, _state())
    assert any(error.startswith("schema drift:") and "bug_screen" in error for error in report.errors)


def _stamped_platform_state() -> StateFile:
    state = _state()
    state.issuetype_schemes["PLAT_its"] = SimpleMapping(id="its-1")
    return state


def _stamped_platform_snapshot(**project_kw: Any) -> Any:
    snap = _snapshot()
    snap.projects["PLAT"] = ProjectSnapshot(
        id="proj-1",
        key="PLAT",
        name=project_kw.pop("name", "Platform"),
        issuetype_scheme_id="its-1",
        **project_kw,
    )
    snap.issuetype_schemes["its-1"] = IssueTypeSchemeSnapshot(
        id="its-1",
        name="PLAT Issue Type Scheme",
        description="Auto-derived for project PLAT",
        issuetype_ids=("10010",),
        default_issuetype_id="10010",
    )
    return snap


@pytest.mark.asyncio
async def test_check_reports_undeclared_grant_as_allow_delete_drift():
    """An extra live grant is destructive drift. Check must report the same
    ``diff(..., allow_delete=True)`` removal revision would emit, not stay OK
    with a warning.
    """
    from stint.schema.permissions import Group, PermissionScheme
    from stint.state.file import PermissionSchemeMapping
    from stint.state.snapshot import PermissionGrantSnapshot, PermissionSchemeSnapshot

    scheme = PermissionScheme(
        alias="plat_perms",
        name="Plat Perms",
        grants={"BROWSE_PROJECTS": [Group("jira-users")]},
    )

    class GrantBug(IssueType):
        __alias__ = "grant_bug"
        __title__ = "Bug"
        summary: str
        severity: Annotated[Literal["S1", "S2"], severity_field]

    class GrantProject(Project):
        __key__ = "PLAT"
        __title__ = "Platform"
        __issuetypes__: ClassVar[list] = [GrantBug]
        __permission_scheme__ = scheme

    registry.register_custom_field(severity_field)
    state = _stamped_platform_state()
    state.issuetypes["grant_bug"] = SimpleMapping(id="10010")
    state.permission_schemes["plat_perms"] = PermissionSchemeMapping(id="ps-1")
    snap = _stamped_platform_snapshot(permission_scheme_id="ps-1")
    snap.issuetype_schemes["its-1"] = IssueTypeSchemeSnapshot(
        id="its-1",
        name="PLAT Issue Type Scheme",
        description="Auto-derived for project PLAT",
        issuetype_ids=("10010",),
        default_issuetype_id="10010",
    )
    snap.permission_schemes["ps-1"] = PermissionSchemeSnapshot(
        id="ps-1",
        name="Plat Perms",
        grants=(
            PermissionGrantSnapshot(
                id="g1", permission="BROWSE_PROJECTS", holder_type="group", holder_parameter="jira-users"
            ),
            PermissionGrantSnapshot(
                id="g2", permission="ADMINISTER_PROJECTS", holder_type="group", holder_parameter="jira-admins"
            ),
        ),
    )
    engine, _ = _engine_with(snap, _CREATE_FIELDS)
    report = await engine.check(GrantProject, state)
    assert not report.ok
    assert any("RemovePermissionGrant" in error and "jira-admins" in error for error in report.errors)


@pytest.mark.asyncio
async def test_check_resolves_role_actor_emails_before_diff():
    """Declared role actors are emails; live actors are accountIds. Check
    must resolve like revision, or an in-sync membership looks like drift.
    """
    from stint.schema.roles import User
    from stint.state.snapshot import RoleActorSnapshot

    class RoleBug(IssueType):
        __alias__ = "role_bug"
        __title__ = "Bug"
        summary: str
        severity: Annotated[Literal["S1", "S2"], severity_field]

    class RoleProject(Project):
        __key__ = "PLAT"
        __title__ = "Platform"
        __issuetypes__: ClassVar[list] = [RoleBug]
        __roles__: ClassVar[dict[str, list[Any]] | None] = {"Administrators": [User("svc@example.com")]}

    registry.register_custom_field(severity_field)
    state = _stamped_platform_state()
    state.issuetypes["role_bug"] = SimpleMapping(id="10010")
    snap = _stamped_platform_snapshot()
    snap.projects["PLAT"] = ProjectSnapshot(
        id="proj-1",
        key="PLAT",
        name="Platform",
        issuetype_scheme_id="its-1",
        roles={
            "Administrators": (RoleActorSnapshot(id="a1", type="user", parameter="acct-svc", name="svc"),),
        },
    )
    engine, _ = _engine_with(snap, _CREATE_FIELDS)
    report = await engine.check(RoleProject, state)
    assert not any("AddProjectRoleActor" in error for error in report.errors)
    assert not any("acct-svc" in warning and "not in the declared" in warning for warning in report.warnings)
