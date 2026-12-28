"""State file load/save round-trip."""

import os
from pathlib import Path
from typing import Any, cast

import pytest

from stint import StateFile, StateFileCorruptError, StateFileWriteError
from stint.exceptions import ConfigurationError
from stint.state.file import (
    CustomFieldMapping,
    FieldConfigurationMapping,
    ProjectMapping,
    ScreenMapping,
    SimpleMapping,
    _fsync_directory,
)


def test_state_file_roundtrip_yaml():
    sf = StateFile(
        env="prod",
        jira_url="https://jira.example.com",
        jira_version="9.12.4",
        deployment_type="Cloud",
        last_applied="2026-05-19T14:22:11Z",
        custom_fields={
            "bug_severity": CustomFieldMapping(
                id="customfield_10042",
                options={"S1": "10100", "S2": "10101", "S3": "10102", "S4": "10103"},
            ),
            "bug_root_cause": CustomFieldMapping(id="customfield_10043"),
        },
    )
    text = sf.to_yaml()
    parsed = StateFile.from_yaml(text)
    assert parsed.env == sf.env
    assert parsed.jira_url == sf.jira_url
    assert parsed.jira_version == sf.jira_version
    assert parsed.deployment_type == sf.deployment_type
    assert parsed.last_applied == sf.last_applied
    assert set(parsed.custom_fields) == {"bug_severity", "bug_root_cause"}
    assert parsed.custom_fields["bug_severity"].id == "customfield_10042"
    assert parsed.custom_fields["bug_severity"].options["S1"] == "10100"
    assert parsed.custom_fields["bug_root_cause"].options == {}


def test_state_file_save_load_round_trip(tmp_path: Path):
    sf = StateFile(
        env="staging",
        jira_url="https://jira-staging.example.com",
        custom_fields={"x": CustomFieldMapping(id="customfield_99999")},
    )
    target = tmp_path / "staging.yaml"
    sf.save(target)
    loaded = StateFile.load(target)
    assert loaded.env == "staging"
    assert loaded.custom_fields["x"].id == "customfield_99999"


# ── H2: atomic, parent-dir-creating save() ────────────────────────────


def test_state_file_save_creates_parent_dirs(tmp_path: Path):
    """`stint upgrade --state state/dev.yaml` works when state/ is absent."""
    sf = StateFile(env="dev", jira_url="https://dev.example.com")
    target = tmp_path / "state" / "dev.yaml"
    sf.save(target)
    assert target.exists()
    assert StateFile.load(target).env == "dev"


def test_state_file_save_overwrites_and_leaves_no_temp_files(tmp_path: Path):
    save_dir = tmp_path / "state"
    sf = StateFile(env="dev", jira_url="https://dev.example.com")
    target = save_dir / "dev.yaml"
    sf.save(target)
    StateFile(env="prod", jira_url="https://prod.example.com").save(target)
    assert StateFile.load(target).env == "prod"
    assert [q.name for q in save_dir.iterdir()] == ["dev.yaml"]


def test_state_file_save_mid_write_crash_keeps_previous_file(tmp_path: Path, monkeypatch):
    """A failure between temp-file creation and os.replace must leave the
    previously saved state file byte-identical, with no temp file stranded."""

    def boom(_fileno: int) -> None:
        raise OSError("disk full")

    sf = StateFile(env="dev", jira_url="https://dev.example.com")
    target = tmp_path / "dev.yaml"
    sf.save(target)
    original = target.read_text(encoding="utf-8")
    sf.env = "prod"

    monkeypatch.setattr(os, "fsync", boom)
    with pytest.raises(StateFileWriteError):
        sf.save(target)

    assert target.read_text(encoding="utf-8") == original
    assert [q.name for q in tmp_path.iterdir()] == ["dev.yaml"]


def test_state_file_save_fsyncs_parent_directory(tmp_path: Path, monkeypatch):
    """After os.replace the parent directory is fsync()ed so the rename sticks."""
    seen: list[Path] = []
    real = _fsync_directory

    def spy(directory: Path) -> None:
        seen.append(directory)
        real(directory)

    monkeypatch.setattr("stint.state.file._fsync_directory", spy)
    target = tmp_path / "dev.yaml"
    StateFile(env="dev", jira_url="https://dev.example.com").save(target)
    assert seen == [tmp_path]
    assert target.exists()


def test_state_file_save_directory_fsync_failure_raises(tmp_path: Path, monkeypatch):
    def boom(_directory: Path) -> None:
        raise OSError("dir fsync failed")

    monkeypatch.setattr("stint.state.file._fsync_directory", boom)
    target = tmp_path / "dev.yaml"
    with pytest.raises(StateFileWriteError, match="dir fsync failed"):
        StateFile(env="dev", jira_url="https://dev.example.com").save(target)


def test_fsync_directory_opens_and_syncs(tmp_path: Path):
    _fsync_directory(tmp_path)


def test_fsync_directory_without_o_directory(tmp_path: Path, monkeypatch):
    monkeypatch.delattr(os, "O_DIRECTORY", raising=False)
    _fsync_directory(tmp_path)


def test_fsync_directory_open_failure_raises(tmp_path: Path, monkeypatch):
    def boom(*_a, **_k):
        raise OSError("cannot open dir")

    monkeypatch.setattr(os, "open", boom)
    with pytest.raises(OSError, match="cannot open dir"):
        _fsync_directory(tmp_path)


def test_state_file_save_skips_write_when_bytes_unchanged(tmp_path: Path, monkeypatch):
    """A checkpoint that serializes to the bytes already on disk skips the
    temp-file write and the parent-directory fsync."""
    seen: list[Path] = []
    real = _fsync_directory

    def spy(directory: Path) -> None:
        seen.append(directory)
        real(directory)

    monkeypatch.setattr("stint.state.file._fsync_directory", spy)
    sf = StateFile(env="dev", jira_url="https://dev.example.com")
    target = tmp_path / "dev.yaml"
    sf.save(target)
    original = target.read_bytes()
    mtime = target.stat().st_mtime_ns
    sf.save(target)
    assert seen == [tmp_path]
    assert target.read_bytes() == original
    assert target.stat().st_mtime_ns == mtime
    assert [q.name for q in tmp_path.iterdir()] == ["dev.yaml"]


def test_state_file_save_writes_when_bytes_change(tmp_path: Path, monkeypatch):
    seen: list[Path] = []
    real = _fsync_directory

    def spy(directory: Path) -> None:
        seen.append(directory)
        real(directory)

    monkeypatch.setattr("stint.state.file._fsync_directory", spy)
    sf = StateFile(env="dev", jira_url="https://dev.example.com")
    target = tmp_path / "dev.yaml"
    sf.save(target)
    sf.env = "prod"
    sf.save(target)
    assert seen == [tmp_path, tmp_path]
    assert StateFile.load(target).env == "prod"


def test_state_file_save_does_not_repeat_ensure_writable(tmp_path: Path, monkeypatch):
    """``save()`` still creates parent directories and writes the file.
    The throwaway writability probe stays on the CLI/runner preflight."""

    def boom(_path: str | Path) -> None:
        raise AssertionError("save() must not call ensure_writable")

    monkeypatch.setattr(StateFile, "ensure_writable", boom)
    target = tmp_path / "state" / "dev.yaml"
    StateFile(env="dev", jira_url="https://dev.example.com").save(target)
    assert StateFile.load(target).env == "dev"


def test_state_file_save_unwritable_path_raises_stint_error(tmp_path: Path):
    """OSError surfaces as StateFileWriteError, not a raw traceback."""
    blocker = tmp_path / "blocker"
    blocker.write_text("this is a file, not a directory", encoding="utf-8")
    sf = StateFile(env="dev", jira_url="https://dev.example.com")
    with pytest.raises(StateFileWriteError) as e:
        sf.save(blocker / "state" / "dev.yaml")
    assert "dev.yaml" in str(e.value)


def test_state_file_non_ascii_round_trips_utf8(tmp_path: Path):
    sf = StateFile(env="devé", jira_url="https://dé.example.com")
    target = tmp_path / "dev.yaml"
    sf.save(target)
    parsed = StateFile.load(target)
    assert parsed.env == "devé"
    assert parsed.jira_url == "https://dé.example.com"


def test_state_file_missing_path_raises():
    with pytest.raises(StateFileCorruptError):
        StateFile.load("/no/such/file/anywhere.yaml")


def test_state_file_unknown_schema_version_rejected():
    bad = "schema_version: 99\nenv: prod\njira_url: x\nmappings:\n  custom_fields: {}\n"
    with pytest.raises(StateFileCorruptError) as e:
        StateFile.from_yaml(bad)
    assert "schema_version" in str(e.value)


def test_state_file_garbage_input_rejected():
    with pytest.raises(StateFileCorruptError):
        StateFile.from_yaml("[ this is not a mapping ]")


def test_state_file_heads_round_trip_and_reject_corrupt_values():
    sf = StateFile(env="dev", jira_url="https://dev.example.com")
    sf.set_applied_heads(("right", "left"))
    parsed = StateFile.from_yaml(sf.to_yaml())
    assert parsed.revision is None
    assert parsed.heads == ["left", "right"]
    assert parsed.applied_heads() == ("left", "right")
    assert parsed.applied_revision_label() == "left right"
    parsed.set_applied_heads(("left",))
    assert parsed.revision == "left"
    assert parsed.heads == []
    assert "heads:" not in parsed.to_yaml()

    bad = "schema_version: 1\nenv: dev\njira_url: https://x\nheads: left\nmappings: {}\n"
    with pytest.raises(StateFileCorruptError, match="heads must be a list"):
        StateFile.from_yaml(bad)
    bad_item = "schema_version: 1\nenv: dev\njira_url: https://x\nheads: ['']\nmappings: {}\n"
    with pytest.raises(StateFileCorruptError, match="heads must be a list"):
        StateFile.from_yaml(bad_item)


def test_empty_custom_fields_round_trips():
    sf = StateFile(env="dev", jira_url="https://dev.example.com")
    text = sf.to_yaml()
    parsed = StateFile.from_yaml(text)
    assert parsed.custom_fields == {}


# ── All admin object mappings round-trip ──────────────────────────────
def test_full_state_file_roundtrip():
    """Every admin mapping type the planner cares about survives YAML round-trip."""
    sf = StateFile(
        env="prod",
        jira_url="https://jira.example.com",
        jira_version="9.12.4",
        deployment_type="Cloud",
        custom_fields={
            "bug_severity": CustomFieldMapping(
                id="customfield_10042",
                options={"S1": "10100", "S2": "10101"},
            ),
        },
        issuetypes={"bug": SimpleMapping(id="10001")},
        projects={"PLAT": ProjectMapping(id="10000")},
        screens={
            "bug_create": ScreenMapping(id="10100", tab_ids={"Field Tab": "11000"}),
        },
        screen_schemes={"bug_screens": SimpleMapping(id="10200")},
        issuetype_screen_schemes={"bug_itss": SimpleMapping(id="10300")},
        field_configurations={"bug_fields": FieldConfigurationMapping(id="10400")},
        field_configuration_schemes={"bug_fcs": SimpleMapping(id="10500")},
    )
    parsed = StateFile.from_yaml(sf.to_yaml())
    assert parsed.custom_fields["bug_severity"].id == "customfield_10042"
    assert parsed.custom_fields["bug_severity"].options == {"S1": "10100", "S2": "10101"}
    assert parsed.issuetypes["bug"].id == "10001"
    assert parsed.projects["PLAT"].id == "10000"
    assert parsed.screens["bug_create"].id == "10100"
    assert parsed.screens["bug_create"].tab_ids == {"Field Tab": "11000"}
    assert parsed.screen_schemes["bug_screens"].id == "10200"
    assert parsed.issuetype_screen_schemes["bug_itss"].id == "10300"
    assert parsed.field_configurations["bug_fields"].id == "10400"
    assert parsed.field_configurations["bug_fields"].hidden == ()
    assert parsed.field_configuration_schemes["bug_fcs"].id == "10500"


def test_field_configuration_hidden_aliases_roundtrip():
    sf = StateFile(
        env="dev",
        jira_url="https://dev.example.com",
        field_configurations={
            "bug_fields": FieldConfigurationMapping(id="10400", hidden=("Environment", "bug_severity"))
        },
    )
    parsed = StateFile.from_yaml(sf.to_yaml())
    assert parsed.field_configurations["bug_fields"].hidden == ("Environment", "bug_severity")
    assert "hidden:" in sf.to_yaml()


def test_empty_mapping_sections_omitted_from_yaml():
    """A state file with no custom fields should not emit a `custom_fields: {}`."""
    sf = StateFile(env="dev", jira_url="https://dev.example.com")
    text = sf.to_yaml()
    # Empty sections are dropped from the on-disk format to keep it readable.
    assert "custom_fields" not in text
    # But re-parsing still works and yields empty dicts.
    parsed = StateFile.from_yaml(text)
    assert parsed.custom_fields == {}
    assert parsed.projects == {}


# ── validate_target: env/connection mismatch refusal (M7) ─────────────
def test_validate_target_refuses_env_mismatch(tmp_path):
    sf = StateFile(env="prod", jira_url="https://jira.example.com")
    with pytest.raises(ConfigurationError) as e:
        sf.validate_target(env="dev", jira_url="https://jira.example.com", state_path=tmp_path / "dev.yaml")
    assert "records env 'prod'" in str(e.value)
    assert "dev.yaml" in str(e.value)


def test_validate_target_refuses_url_mismatch(tmp_path):
    sf = StateFile(env="dev", jira_url="https://jira.example.com")
    with pytest.raises(ConfigurationError) as e:
        sf.validate_target(env="dev", jira_url="https://other.example.com", state_path=tmp_path / "s.yaml")
    assert "https://jira.example.com" in str(e.value)
    assert "https://other.example.com" in str(e.value)


def test_validate_target_tolerates_prefix_and_trailing_slash(tmp_path):
    """Pre-M9 files may record a dialect-prefixed URL, and trailing slashes
    vary with how the env config spelled the URL. Neither is a mismatch."""
    sf = StateFile(env="dev", jira_url="jira_cloud+https://jira.example.com")
    sf.validate_target(env="dev", jira_url="https://jira.example.com/", state_path=tmp_path / "s.yaml")  # no raise
    sf.validate_target(env="dev", jira_url="https://jira.example.com", state_path=tmp_path / "s.yaml")


# ── M8: corrupt/incomplete state files raise StateFileCorruptError ────
def test_missing_top_level_keys_raise_corrupt_not_keyerror():
    """A state file missing `env`/`jira_url` used to escape from_yaml as a
    bare KeyError (a raw traceback, not a StintError). (M8)"""
    for text in ("schema_version: 1\n", "env: dev\n", "jira_url: https://x\n"):
        with pytest.raises(StateFileCorruptError) as e:
            StateFile.from_yaml(text)
        msg = str(e.value)
        assert "state file is corrupt" in msg
        assert "missing required key" in msg


def test_missing_mapping_id_raises_corrupt_with_path():
    """The corruption message must name the exact path: which mapping kind
    and which alias — not a bare 'id' from an unnamed dict."""
    text = "schema_version: 1\nenv: dev\njira_url: https://x\nmappings:\n  custom_fields:\n    sev: {}\n"
    with pytest.raises(StateFileCorruptError) as e:
        StateFile.from_yaml(text)
    assert "mappings.custom_fields['sev']" in str(e.value)
    assert "'id'" in str(e.value)


def test_missing_project_mapping_id_raises_corrupt_with_path():
    """ProjectMapping.from_dict is its own class-level path (M8)."""
    text = "schema_version: 1\nenv: dev\njira_url: https://x\nmappings:\n  projects:\n    PLAT: {style: team-managed}\n"
    with pytest.raises(StateFileCorruptError) as e:
        StateFile.from_yaml(text)
    assert "mappings.projects['PLAT']" in str(e.value)


def test_non_mapping_entry_raises_corrupt_with_path():
    """A mapping entry whose value is a scalar is corruption too — and must
    not escape as a TypeError from `key not in raw`."""
    text = "schema_version: 1\nenv: dev\njira_url: https://x\nmappings:\n  issuetypes:\n    bug: 10001\n"
    with pytest.raises(StateFileCorruptError) as e:
        StateFile.from_yaml(text)
    assert "mappings.issuetypes['bug'] must be a mapping, got int" in str(e.value)


def test_non_mapping_tmp_project_state_raises_corrupt():
    from stint.state.file import TmpProjectState

    with pytest.raises(StateFileCorruptError) as e:
        TmpProjectState.from_dict(cast("dict[str, Any]", "nope"), where="mappings.tmp_projects['VM']")
    assert "mappings.tmp_projects['VM'] must be a mapping, got str" in str(e.value)


def test_corrupt_state_file_cli_reports_stint_error(tmp_path, monkeypatch, capsys):
    """End to end: upgrade against a truncated state file exits 1 with the
    friendly message, not a raw KeyError traceback."""
    from stint.cli.main import main

    monkeypatch.setenv("STINT_TOKEN", "tok")
    mig_dir = tmp_path / "migrations"
    mig_dir.mkdir()
    (mig_dir / "a.py").write_text(
        "revision = 'r1'\ndown_revision = None\nasync def upgrade(): pass\nasync def downgrade(): pass\n",
        encoding="utf-8",
    )
    state_path = tmp_path / "state.yaml"
    state_path.write_text("schema_version: 1\n", encoding="utf-8")  # env/jira_url missing
    rc = main(
        [
            "upgrade",
            "--migrations-dir",
            str(mig_dir),
            "--state",
            str(state_path),
            "--env",
            "dev",
            "--url",
            "jira_cloud+https://jira.example.com",
            "--auth",
            "pat",
        ]
    )
    assert rc == 1
    err = capsys.readouterr().err
    assert "missing required key" in err
    assert "KeyError" not in err


# ── Snapshots are honestly immutable (L17) ───────────────────────────
def test_snapshot_dict_fields_reject_mutation():
    """frozen=True snapshots carried plain dicts (shallow immutability):
    an in-place mutation silently poisoned later comparisons in the same
    run. The mapping fields are now read-only views."""
    from types import MappingProxyType

    from stint.state.snapshot import (
        CustomFieldSnapshot,
        FieldConfigurationItemSnapshot,
        FieldConfigurationSnapshot,
        ScreenSchemeSnapshot,
    )

    cf = CustomFieldSnapshot(id="customfield_9", name="Severity", type_id="select", options={"S1": "1"})
    opts = cast("dict[str, str]", cf.options)
    with pytest.raises(TypeError):
        opts["S2"] = "2"
    assert isinstance(cf.options, MappingProxyType)
    # Consumers keep comparing against plain dicts.
    assert cf.options == {"S1": "1"}

    ss = ScreenSchemeSnapshot(id="1", name="S", mappings={"default": "10"})
    ss_maps = cast("dict[str, str]", ss.mappings)
    with pytest.raises(TypeError):
        ss_maps["create"] = "11"

    fc = FieldConfigurationSnapshot(
        id="1", name="F", items={"summary": FieldConfigurationItemSnapshot(field_id="summary")}
    )
    fc_items = cast("dict[str, FieldConfigurationItemSnapshot]", fc.items)
    with pytest.raises(TypeError):
        fc_items["customfield_9"] = FieldConfigurationItemSnapshot(field_id="customfield_9")


def test_custom_field_mapping_child_options_round_trip():
    """Cascading child option ids serialize under the parent's name and
    survive a save/load round trip (GH #21)."""
    sf = StateFile(
        env="dev",
        jira_url="https://jira.example.com",
        custom_fields={
            "env": CustomFieldMapping(
                id="customfield_10099",
                options={"dev": "201", "prod": "202"},
                child_options={"dev": {"eu": "301", "us": "302"}, "prod": {"eu": "303"}},
            ),
        },
    )
    parsed = StateFile.from_yaml(sf.to_yaml())
    mapping = parsed.custom_fields["env"]
    assert mapping.options == {"dev": "201", "prod": "202"}
    assert mapping.child_options == {"dev": {"eu": "301", "us": "302"}, "prod": {"eu": "303"}}


def test_custom_field_mapping_child_options_default_empty():
    """State files written before cascading support load unchanged."""
    sf = StateFile.from_yaml(
        "schema_version: 1\nenv: dev\njira_url: https://jira.example.com\n"
        "mappings:\n  custom_fields:\n    x: {id: customfield_10099, options: {S1: '10100'}}\n"
    )
    assert sf.custom_fields["x"].child_options == {}
