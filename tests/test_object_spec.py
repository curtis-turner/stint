"""Object-spec tables drive simple diff, stamp, registry, and emit."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from stint.autogen.desired import DesiredIssueType, DesiredSnapshot
from stint.autogen.diff.changes import Change, CreateIssueType, DeleteIssueType, DiffResult, UpdateIssueType
from stint.autogen.diff.simple import diff_kind, diff_simple
from stint.autogen.emit import _RENDERERS, _render_one
from stint.autogen.spec import OBJECT_SPEC_BY_KIND, OBJECT_SPECS, SIMPLE_DIFF_KINDS, STAMP_KINDS
from stint.autogen.stamp import StampReport, _stamp_spec
from stint.exceptions import RegistryError
from stint.registry import REGISTRY_KINDS, Registry, RegistryKind
from stint.state.file import SimpleMapping, StateFile
from stint.state.snapshot import IssueTypeSnapshot, ServerInfoSnapshot, Snapshot


def test_object_spec_covers_simple_diffs_and_stamp_copies():
    assert SIMPLE_DIFF_KINDS == (
        "issuetype",
        "screen",
        "screen_scheme",
        "field_configuration",
        "issuetype_scheme",
        "issuetype_screen_scheme",
        "field_configuration_scheme",
    )
    assert STAMP_KINDS[0] == "custom_field"
    assert len(STAMP_KINDS) == 8
    assert len(SIMPLE_DIFF_KINDS) == 7
    for spec in OBJECT_SPECS:
        assert spec.desired_attr
        assert spec.state_attr
        assert spec.snapshot_attr
        if spec.simple_diff:
            assert spec.create_cls
            assert spec.update_cls
            assert spec.delete_cls
            assert spec.compare_fields
        assert spec.stamp
        assert spec.stamp_mapping is not None


def test_registry_kinds_cover_the_twelve_register_copies():
    assert len(REGISTRY_KINDS) == 12
    local = Registry()
    for spec in REGISTRY_KINDS:
        assert hasattr(local, spec.attr)


def test_emit_renderer_table_covers_every_change_subclass():
    missing = sorted(cls.__name__ for cls in Change.__subclasses__() if cls not in _RENDERERS)
    assert missing == []
    rendered = _render_one(DeleteIssueType(alias="gone"))
    assert "op.delete_issuetype" in rendered


def test_stamp_spec_records_simple_mapping():
    spec = OBJECT_SPEC_BY_KIND["screen_scheme"]
    state = StateFile(env="dev", jira_url="x")
    snapshot = SimpleNamespace(
        screen_schemes={"1": SimpleNamespace(id="1", name="SS")},
    )
    desired = SimpleNamespace(screen_schemes={"ss": SimpleNamespace(name="SS")})
    report = StampReport()
    _stamp_spec(state, snapshot, desired, report, spec)
    assert state.screen_schemes["ss"] == SimpleMapping(id="1")
    assert report.matched == [("screen_scheme", "ss", "1")]


def test_diff_simple_creates_updates_and_warns_missing():
    desired = DesiredSnapshot(
        issuetypes={"bug": DesiredIssueType(alias="bug", name="Bug", description="d", subtask=False)}
    )
    snapshot = Snapshot(server_info=ServerInfoSnapshot(deployment_type="Cloud", version="1", base_url="https://x"))
    state = StateFile(env="dev", jira_url="x")

    created = DiffResult()
    diff_kind(created, desired, snapshot, state, False, "issuetype")
    assert isinstance(created.changes[0], CreateIssueType)

    state.issuetypes["bug"] = SimpleMapping(id="10")
    missing = DiffResult()
    diff_simple(missing, desired, snapshot, state, False, OBJECT_SPEC_BY_KIND["issuetype"])
    assert missing.warnings
    assert not missing.changes

    snapshot.issuetypes["10"] = IssueTypeSnapshot(id="10", name="Bug 2", description="d")
    updated = DiffResult()
    diff_simple(updated, desired, snapshot, state, False, OBJECT_SPEC_BY_KIND["issuetype"])
    assert isinstance(updated.changes[0], UpdateIssueType)
    assert updated.changes[0].name == "Bug"


def test_registry_kind_duplicate_from_other_module_raises():
    local = Registry()
    spec = RegistryKind(attr="screens", kind="Screen", alias_of=lambda obj: obj.alias)
    first = SimpleNamespace(alias="s")
    local._register(spec, first)
    first._declared_module = "other.module"
    second = SimpleNamespace(alias="s")
    with pytest.raises(RegistryError, match="Duplicate Screen alias"):
        local._register(spec, second)
