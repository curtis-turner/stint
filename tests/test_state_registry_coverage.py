"""Offline coverage for state, lock, registry, engine, and CustomField gaps."""

import sys
from types import SimpleNamespace

import pytest

from stint import CustomField, PATAuth, TextField, create_engine, create_tmp_engine
from stint.exceptions import RegistryError, StateFileCorruptError
from stint.registry import Registry, _declaring_module
from stint.schema.field_config import FieldConfiguration
from stint.schema.permissions import PermissionScheme
from stint.schema.roles import Role
from stint.schema.screen import Screen, ScreenScheme
from stint.schema.security import SecurityScheme
from stint.schema.workflows import Status, Workflow, WorkflowScheme
from stint.state.file import (
    FieldConfigurationMapping,
    PermissionSchemeMapping,
    ProjectMapping,
    SecuritySchemeMapping,
    StateFile,
    WorkflowMapping,
    WorkflowSchemeMapping,
)
from stint.state.lock import StateLock, _lock_file_is_ours, _read_holder


@pytest.fixture(autouse=True)
def _unload_example_modules():
    sys.modules.pop("examples.company_managed.platform_schema", None)
    yield
    sys.modules.pop("examples.company_managed.platform_schema", None)


def test_custom_field_requires_alias_and_name():
    with pytest.raises(ValueError, match="alias"):
        CustomField(alias="", name="N", type=TextField)
    with pytest.raises(ValueError, match="name"):
        CustomField(alias="cf", name="", type=TextField)


@pytest.mark.asyncio
async def test_engine_audit_and_context_managers(monkeypatch):
    async def _fake_audit(*_a, **_k):
        return "audit-ok"

    monkeypatch.setattr("stint.audit.audit_control_fields", _fake_audit)
    engine = create_engine("jira_cloud+https://jira.example.com", auth=PATAuth("tok"))
    async with engine as entered:
        assert entered is engine
        result = await engine.audit_control_fields(
            object(),  # ty: ignore[invalid-argument-type]
            StateFile(env="dev", jira_url="https://jira.example.com"),
            since="2026-01-01",
        )
        assert result == "audit-ok"

    tmp = create_tmp_engine("jira_cloud_tmp+https://jira.example.com", auth=PATAuth("tok"))
    async with tmp as entered_tmp:
        assert entered_tmp is tmp


def test_state_mapping_round_trips_and_corrupt_shapes():
    fc = FieldConfigurationMapping.from_dict({"id": "1", "hidden": ["a"]})
    assert fc.hidden == ("a",)
    with pytest.raises(StateFileCorruptError, match="hidden"):
        FieldConfigurationMapping.from_dict({"id": "1", "hidden": "a"})

    project = ProjectMapping(
        id="p",
        style="team-managed",
        key="TM",
        role_actors={"Admins": [{"type": "user", "parameter": "acc"}]},
        workflow_scheme_id="9",
    )
    dumped = project.to_dict()
    assert dumped["style"] == "team-managed"
    assert dumped["key"] == "TM"
    assert dumped["workflow_scheme_id"] == "9"
    with pytest.raises(StateFileCorruptError, match="role_actors"):
        ProjectMapping.from_dict({"id": "p", "role_actors": ["nope"]})

    security = SecuritySchemeMapping(
        id="s",
        default_level_id="10",
        level_ids={"Internal": "10"},
        member_values={"Internal": ["acc"]},
    )
    assert security.to_dict()["default_level_id"] == "10"
    assert SecuritySchemeMapping(id="s", default_level_id="10").to_dict() == {"id": "s", "default_level_id": "10"}
    assert SecuritySchemeMapping(id="s", level_ids={"A": "1"}).to_dict()["level_ids"] == {"A": "1"}
    assert SecuritySchemeMapping(id="s", member_values={"A": ["x"]}).to_dict()["member_values"] == {"A": ["x"]}
    assert SecuritySchemeMapping.from_dict({"id": "s"}).id == "s"

    grants = PermissionSchemeMapping(
        id="ps",
        grants=[{"permission": "BROWSE_PROJECTS", "type": "projectRole", "parameter": "1"}],
        grant_ids={"k": "g"},
    )
    assert grants.to_dict()["id"] == "ps"
    copied = PermissionSchemeMapping(id="ps", copy_from="Default")
    assert copied.to_dict()["copy_from"] == "Default"
    assert PermissionSchemeMapping.from_dict({"id": "ps", "copy_from": "Default"}).copy_from == "Default"
    with pytest.raises(StateFileCorruptError, match="grants"):
        PermissionSchemeMapping.from_dict({"id": "ps", "grants": "nope"})
    PermissionSchemeMapping.from_dict({"id": "ps", "grants": [{"permission": "BROWSE_PROJECTS"}, "skip"]})

    workflow = WorkflowMapping(id="w", name="Bug", version_id="v", version_number=2, status_ids={"Open": "1"})
    assert workflow.to_dict()["name"] == "Bug"
    assert WorkflowMapping.from_dict({"id": "w"}).id == "w"

    scheme = WorkflowSchemeMapping(
        id="ws",
        workflows={"bug": "w"},
        issue_type_ids={"bug": "1"},
        mappings={"bug": "bug"},
        default_workflow="bug",
    )
    assert scheme.to_dict()["default_workflow"] == "bug"
    assert WorkflowSchemeMapping.from_dict({"id": "ws"}).id == "ws"

    with pytest.raises(StateFileCorruptError, match="not valid YAML"):
        StateFile.from_yaml(":\n  -")


def test_lock_oserror_paths(tmp_path, monkeypatch):
    state_path = tmp_path / "state.yaml"
    lock = StateLock(state_path)
    lock.acquire()
    lock.lock_path.unlink()
    assert lock._fd is not None
    assert _lock_file_is_ours(lock.lock_path, lock._fd) is False
    lock.release()

    missing = tmp_path / "gone.lock"
    assert _read_holder(missing) == "(unknown — cannot read lock file)"

    held = StateLock(state_path)
    held.acquire()
    try:

        def boom(*_a, **_k):
            raise OSError("denied")

        monkeypatch.setattr(type(held.lock_path), "read_text", boom)
        assert "(unknown" in _read_holder(held.lock_path)
    finally:
        held.release()


def _frame_chain(*names: str) -> SimpleNamespace | None:
    frame: SimpleNamespace | None = None
    for name in reversed(names):
        frame = SimpleNamespace(f_globals={"__name__": name}, f_back=frame)
    return frame


def test_declaring_module_skips_internal_frames(monkeypatch):
    chain = _frame_chain("", "stint", "stint.registry", "dataclasses", "")
    monkeypatch.setattr(sys.modules["stint.registry"].sys, "_getframe", lambda _depth=0: chain)
    assert _declaring_module() == ""

    chain = _frame_chain("", "stint", "stint.registry", "dataclasses", "", "user_schema")
    monkeypatch.setattr(sys.modules["stint.registry"].sys, "_getframe", lambda _depth=0: chain)
    assert _declaring_module() == "user_schema"


def test_declaring_module_returns_caller_module():
    assert _declaring_module() == __name__
    field = CustomField(alias="walk_cf", name="Walk", type=TextField)
    assert field._declared_module == __name__


def _empty(**kwargs):
    return SimpleNamespace(**kwargs)


def test_registry_rejects_missing_aliases_and_reloads_duplicates():
    local = Registry()
    with pytest.raises(RegistryError, match="missing __alias__"):
        local.register_issuetype(type("X", (), {}))  # ty: ignore[invalid-argument-type]
    with pytest.raises(RegistryError, match="missing __key__"):
        local.register_project(type("P", (), {}))  # ty: ignore[invalid-argument-type]

    local.register_field_configuration(FieldConfiguration(alias="fc", name="FC"))
    replacement = FieldConfiguration(alias="fc2", name="FC2")
    replacement.alias = "fc"
    replacement._declared_module = local.field_configurations["fc"]._declared_module
    local.register_field_configuration(replacement)
    assert local.field_configurations["fc"] is replacement

    with pytest.raises(RegistryError, match="non-empty alias"):
        local.register_security_scheme(_empty(alias=""))
    sec = SecurityScheme(alias="sec")
    local.register_security_scheme(sec)
    other = SecurityScheme(alias="sec2")
    other.alias = "sec"
    other._declared_module = sec._declared_module  # ty: ignore[unresolved-attribute]
    local.register_security_scheme(other)
    assert local.security_schemes["sec"] is other

    with pytest.raises(RegistryError, match="non-empty alias"):
        local.register_permission_scheme(_empty(alias=""))
    perm = PermissionScheme(alias="perm")
    local.register_permission_scheme(perm)
    perm2 = PermissionScheme(alias="perm2")
    perm2.alias = "perm"
    perm2._declared_module = perm._declared_module  # ty: ignore[unresolved-attribute]
    local.register_permission_scheme(perm2)
    assert local.permission_schemes["perm"] is perm2

    with pytest.raises(RegistryError, match="non-empty alias"):
        local.register_workflow(_empty(alias=""))

    with pytest.raises(RegistryError, match="non-empty alias"):
        local.register_automation_rule(_empty(alias=""))
    with pytest.raises(RegistryError, match="non-empty alias"):
        local.register_automation_rule_scheme(_empty(alias=""))
    with pytest.raises(RegistryError, match="non-empty alias"):
        local.register_workflow_scheme(_empty(alias=""))

    status = Status(name="Open")
    wf = Workflow(alias="wf", statuses=[status], initial=status)
    scheme = WorkflowScheme(alias="wfs", default=wf)
    local.register_workflow_scheme(scheme)
    scheme2 = WorkflowScheme(alias="wfs2", default=wf)
    scheme2.alias = "wfs"
    scheme2._declared_module = scheme._declared_module  # ty: ignore[unresolved-attribute]
    local.register_workflow_scheme(scheme2)
    assert local.workflow_schemes["wfs"] is scheme2

    with pytest.raises(RegistryError, match="non-empty alias"):
        local.register_role(_empty(alias=""))
    role = Role(alias="keepers", name="Keepers")
    local.register_role(role)
    role_again = Role(alias="keepers2", name="Other")
    role_again.alias = "keepers"
    role_again._declared_module = role._declared_module
    local.register_role(role_again)
    assert local.roles["keepers"] is role_again
    with pytest.raises(RegistryError, match="reuses name"):
        Role(alias="other", name="Keepers")

    screen = Screen(alias="scr", name="Scr")
    ScreenScheme(alias="ss", name="SS", create=screen, edit=screen, view=screen)
