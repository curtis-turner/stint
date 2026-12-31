"""`stint reflect` CLI: argument parsing, auth wiring, output format."""

from typing import Any

import httpx
import pytest
import respx
import yaml

from stint import StateFile
from stint.cli.main import main
from stint.exceptions import ConfigurationError

BASE = "https://jira.example.com"
CLOUD_ROOT = f"{BASE}/rest/api/3"


def _paginated(values: list[Any]) -> dict[str, Any]:
    return {"values": values, "isLast": True, "startAt": 0, "maxResults": len(values)}


def _stub_empty(mock: respx.MockRouter) -> None:
    mock.get(f"{CLOUD_ROOT}/serverInfo").mock(
        return_value=httpx.Response(
            200,
            json={
                "baseUrl": BASE,
                "version": "9.12.4",
                "deploymentType": "Cloud",
            },
        )
    )
    for path in (
        f"{CLOUD_ROOT}/field",
        f"{CLOUD_ROOT}/issuetype",
    ):
        mock.get(path).mock(return_value=httpx.Response(200, json=[]))
    for path in (
        f"{CLOUD_ROOT}/field/search",
        f"{CLOUD_ROOT}/project/search",
        f"{CLOUD_ROOT}/screens",
        f"{CLOUD_ROOT}/screenscheme",
        f"{CLOUD_ROOT}/issuetypescheme",
        f"{CLOUD_ROOT}/issuetypescheme/mapping",
        f"{CLOUD_ROOT}/issuetypescheme/project",
        f"{CLOUD_ROOT}/issuetypescreenscheme",
        f"{CLOUD_ROOT}/issuetypescreenscheme/project",
        f"{CLOUD_ROOT}/fieldconfiguration",
        f"{CLOUD_ROOT}/fieldconfigurationscheme",
        f"{CLOUD_ROOT}/fieldconfigurationscheme/project",
    ):
        mock.get(path).mock(return_value=httpx.Response(200, json=_paginated([])))
    mock.get(f"{CLOUD_ROOT}/issuesecurityschemes").mock(
        return_value=httpx.Response(200, json={"issueSecuritySchemes": []})
    )
    from tests._stubs import stub_field_context_nested_reads, stub_project_roles_and_permission_schemes, stub_workflows

    stub_project_roles_and_permission_schemes(mock, CLOUD_ROOT)
    stub_workflows(mock, CLOUD_ROOT)
    stub_field_context_nested_reads(mock, CLOUD_ROOT)


@respx.mock
def test_reflect_yaml_output(monkeypatch, capsys):
    _stub_empty(respx.mock)
    monkeypatch.setenv("STINT_TOKEN", "test-pat")
    rc = main(
        [
            "reflect",
            "--url",
            f"jira_cloud+{BASE}",
            "--auth",
            "pat",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    parsed = yaml.safe_load(out)
    assert parsed["server_info"]["deployment_type"] == "Cloud"
    assert parsed["server_info"]["version"] == "9.12.4"
    assert parsed["custom_fields"] == {}
    assert parsed["issuetypes"] == {}


@respx.mock
def test_reflect_json_output(monkeypatch, capsys):
    _stub_empty(respx.mock)
    monkeypatch.setenv("STINT_TOKEN", "test-pat")
    rc = main(
        [
            "reflect",
            "--url",
            f"jira_cloud+{BASE}",
            "--auth",
            "pat",
            "--format",
            "json",
        ]
    )
    assert rc == 0
    import json as _json

    parsed = _json.loads(capsys.readouterr().out)
    assert parsed["server_info"]["deployment_type"] == "Cloud"


@respx.mock
def test_domain_error_prints_clean_message_not_traceback(monkeypatch, capsys):
    """A backend error surfaces as one 'ERROR:' line with exit 1, not a Python
    traceback dumped at the user."""
    respx.get(f"{CLOUD_ROOT}/serverInfo").mock(return_value=httpx.Response(500, text="kaboom"))
    monkeypatch.setenv("STINT_TOKEN", "test-pat")
    rc = main(["reflect", "--url", f"jira_cloud+{BASE}", "--auth", "pat"])
    assert rc == 1
    captured = capsys.readouterr()
    assert captured.err.startswith("ERROR: ")
    assert "Traceback" not in captured.err
    assert "Traceback" not in captured.out


def test_reflect_missing_pat_env_exits(monkeypatch):
    monkeypatch.delenv("STINT_TOKEN", raising=False)
    with pytest.raises(SystemExit) as exc:
        main(
            [
                "reflect",
                "--url",
                f"jira_cloud+{BASE}",
                "--auth",
                "pat",
            ]
        )
    assert "STINT_TOKEN" in str(exc.value)


def test_reflect_missing_basic_auth_exits(monkeypatch):
    monkeypatch.delenv("STINT_TOKEN", raising=False)
    monkeypatch.delenv("STINT_USER", raising=False)
    with pytest.raises(SystemExit):
        main(
            [
                "reflect",
                "--url",
                f"jira_cloud+{BASE}",
                "--auth",
                "basic",
            ]
        )


@respx.mock
def test_reflect_dialect_kwarg_without_url_prefix(monkeypatch, capsys):
    _stub_empty(respx.mock)
    monkeypatch.setenv("STINT_TOKEN", "test-pat")
    rc = main(
        [
            "reflect",
            "--url",
            BASE,
            "--dialect",
            "jira_cloud",
            "--auth",
            "pat",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "Cloud" in out


def test_reflect_requires_url_argument():
    with pytest.raises(SystemExit):
        main(["reflect", "--auth", "pat"])


# ── stint current / history ──────────────────────────────────────────
def test_current_with_no_state_file(tmp_path, capsys):
    rc = main(["current", "--state", str(tmp_path / "missing.yaml")])
    assert rc == 0
    assert "no state file" in capsys.readouterr().out


def test_current_reads_revision_from_state_file(tmp_path, capsys):
    sf = StateFile(env="dev", jira_url="https://x", revision="abc12345")
    p = tmp_path / "state.yaml"
    sf.save(p)
    rc = main(["current", "--state", str(p)])
    assert rc == 0
    assert "abc12345" in capsys.readouterr().out


def test_current_prints_base_and_both_recorded_heads(tmp_path, capsys):
    base = tmp_path / "base.yaml"
    StateFile(env="dev", jira_url="https://x").save(base)
    assert main(["current", "--state", str(base)]) == 0
    assert capsys.readouterr().out.strip() == "(base)"

    both = tmp_path / "both.yaml"
    state = StateFile(env="dev", jira_url="https://x")
    state.set_applied_heads(("left", "right"))
    state.save(both)
    assert main(["current", "--state", str(both)]) == 0
    assert capsys.readouterr().out.strip() == "left right"


def test_cli_upgrade_to_one_branch_records_both_heads(tmp_path, monkeypatch, capsys):
    mig = tmp_path / "migrations"
    mig.mkdir()
    for name, down in (
        ("base", "None"),
        ("left", "'base'"),
        ("right", "'base'"),
        ("merge", "('left', 'right')"),
    ):
        (mig / f"{name}.py").write_text(
            f"revision = {name!r}\ndown_revision = {down}\nasync def upgrade(): pass\nasync def downgrade(): pass\n",
            encoding="utf-8",
        )
    state_path = tmp_path / "state.yaml"
    monkeypatch.setenv("STINT_TOKEN", "tok")
    rc = main(
        [
            "upgrade",
            "--migrations-dir",
            str(mig),
            "--state",
            str(state_path),
            "--env",
            "dev",
            "--url",
            "jira_cloud+https://jira.example.com",
            "--auth",
            "pat",
            "--to",
            "right",
        ]
    )
    assert rc == 0
    assert "left right" in capsys.readouterr().out
    loaded = StateFile.load(state_path)
    assert loaded.heads == ["left", "right"]
    assert loaded.revision is None


def test_history_lists_migrations_in_order(capsys):
    from pathlib import Path

    fixtures = str(Path(__file__).parent / "fixtures" / "migrations")
    rc = main(["history", "--migrations-dir", fixtures])
    assert rc == 0
    out = capsys.readouterr().out
    # Both revisions listed in chain order
    assert out.index("abc123de") < out.index("def789gh")
    assert "initial bug severity" in out
    assert "add root cause" in out


def test_history_renders_merge_parents_without_slicing_tuples(capsys, tmp_path):
    """L16: a merge migration's tuple down_revision used to be sliced like a
    string, printing full IDs in parentheses."""

    mig_dir = tmp_path / "migrations"
    mig_dir.mkdir()
    (mig_dir / "a.py").write_text(
        "revision = 'a_rev_1111'\ndown_revision = None\nasync def upgrade(): pass\nasync def downgrade(): pass\n",
        encoding="utf-8",
    )
    (mig_dir / "b.py").write_text(
        "revision = 'b_rev_2222'\ndown_revision = None\nasync def upgrade(): pass\nasync def downgrade(): pass\n",
        encoding="utf-8",
    )
    (mig_dir / "m.py").write_text(
        "revision = 'm_rev_3333'\n"
        "down_revision = ('a_rev_1111', 'b_rev_2222')\n"
        "async def upgrade(): pass\n"
        "async def downgrade(): pass\n",
        encoding="utf-8",
    )
    rc = main(["history", "--migrations-dir", str(mig_dir)])
    assert rc == 0
    out = capsys.readouterr().out
    # Parents are truncated to 8 chars, never printed as full tuple IDs.
    merge_line = next(line for line in out.splitlines() if line.startswith("m_rev"))
    assert merge_line == "m_rev_33  parent=a_rev_11, b_rev_22  m"


def test_upgrade_flags_have_defaults(tmp_path, monkeypatch):
    """`stint upgrade --env dev` parses (no cyclopts missing-argument error) and
    gets past flag resolution; with no tenant configured it fails on the URL,
    not on --migrations-dir/--state."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("STINT_TOKEN", raising=False)
    monkeypatch.delenv("STINT_USER", raising=False)
    with pytest.raises(SystemExit) as excinfo:
        main(["upgrade", "--env", "dev"])
    msg = str(excinfo.value)
    assert "requires an argument" not in msg
    assert "connection params" in msg


# ── state / migrations-dir defaults ─────────────────────────────────
def test_default_state_path_rules():
    """Explicit --state wins; otherwise state/<env>.yaml; neither is an error."""
    from stint.cli.env_config import default_state_path

    assert default_state_path("s.yaml", None) == "s.yaml"
    assert default_state_path(None, "dev") == "state/dev.yaml"
    assert default_state_path("s.yaml", "dev") == "s.yaml"
    with pytest.raises(ConfigurationError):
        default_state_path(None, None)


def test_history_defaults_migrations_dir(tmp_path, monkeypatch, capsys):
    """`stint history` with no --migrations-dir reads the conventional `migrations/`."""
    mig_dir = tmp_path / "migrations"
    mig_dir.mkdir()
    (mig_dir / "a.py").write_text(
        "revision = 'a_rev_1111'\ndown_revision = None\nasync def upgrade(): pass\nasync def downgrade(): pass\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    rc = main(["history"])
    assert rc == 0
    assert "a_rev_11" in capsys.readouterr().out


def test_current_derives_lone_state_file(tmp_path, monkeypatch, capsys):
    """`stint current` with no --state uses a single state/*.yaml; several is an error."""
    from stint import StateFile

    (tmp_path / "state").mkdir()
    StateFile(env="dev", jira_url="https://x", revision="abc12345").save(tmp_path / "state" / "dev.yaml")
    monkeypatch.chdir(tmp_path)
    rc = main(["current"])
    assert rc == 0
    assert "abc12345" in capsys.readouterr().out

    # Two files is ambiguous: clean domain error naming the candidates.
    StateFile(env="prod", jira_url="https://x").save(tmp_path / "state" / "prod.yaml")
    rc = main(["current"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "multiple state files" in err
    assert "dev.yaml" in err
    assert "prod.yaml" in err

    # No state dir at all: error says to pass --state.
    monkeypatch.chdir(tmp_path / "state")
    rc = main(["current"])
    assert rc == 1
    assert "--state" in capsys.readouterr().err
