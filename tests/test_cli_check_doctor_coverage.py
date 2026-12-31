"""Offline coverage for `stint check`, `stint doctor`, env-config, reflect, and main."""

from __future__ import annotations

import runpy
import sys
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
import respx
import yaml

from stint.check import CheckReport
from stint.cli.env_config import (
    default_state_path,
    find_env_config,
    load_env_config,
    require_resolved_connection,
    resolve_connection,
)
from stint.cli.main import main
from stint.doctor import GLOBAL_ADMIN, GLOBAL_USER_PICKER, OPERATIONS, PROJECT_BROWSE
from stint.exceptions import ConfigurationError, StintError
from stint.registry import registry
from stint.state.file import StateFile

BASE = "https://jira.example.com"
CLOUD_ROOT = f"{BASE}/rest/api/3"
DOCTOR_BASE = "https://acme.atlassian.net"
DOCTOR_ROOT = f"{DOCTOR_BASE}/rest/api/3"
AUTOMATION_SUMMARY = "https://api.atlassian.com/automation/public/jira/cloud-id-1/rest/v1/rule/summary"

_GLOBAL_KEYS = sorted({k for op in OPERATIONS for k in op.global_keys})
_PROJECT_KEYS = sorted({k for op in OPERATIONS for k in op.project_keys})

_MIN_SCHEMA = """
from typing import ClassVar

from stint import IssueType, Project

class Bug(IssueType):
    __alias__ = "bug"

class Platform(Project):
    __key__ = "PLAT"
    __issuetypes__: ClassVar[list] = [Bug]
"""

_SCHEMA_NO_KEY_PROJECT = """
from stint import IssueType

class Bug(IssueType):
    __alias__ = "lonely"
"""

_TWO_PROJECT_SCHEMA = """
from typing import ClassVar

from stint import IssueType, Project

class Bug(IssueType):
    __alias__ = "bug"

class Platform(Project):
    __key__ = "PLAT"
    __issuetypes__: ClassVar[list] = [Bug]

class Other(Project):
    __key__ = "OTHR"
    __issuetypes__: ClassVar[list] = [Bug]
"""


@pytest.fixture(autouse=True)
def _unload_example_modules():
    sys.modules.pop("examples.company_managed.platform_schema", None)
    yield
    sys.modules.pop("examples.company_managed.platform_schema", None)


def _write_schema(tmp_path, body: str = _MIN_SCHEMA, name: str = "schema.py") -> str:
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return str(path)


def _paginated(values: list[Any]) -> dict[str, Any]:
    return {"values": values, "isLast": True, "startAt": 0, "maxResults": len(values)}


def _stub_empty(mock: respx.MockRouter) -> None:
    mock.get(f"{CLOUD_ROOT}/serverInfo").mock(
        return_value=httpx.Response(
            200,
            json={"baseUrl": BASE, "version": "9.12.4", "deploymentType": "Cloud"},
        )
    )
    for path in (f"{CLOUD_ROOT}/field", f"{CLOUD_ROOT}/issuetype"):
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
    mock.get(f"{CLOUD_ROOT}/issue/createmeta").mock(return_value=httpx.Response(200, json={"projects": []}))
    from tests._stubs import stub_field_context_nested_reads, stub_project_roles_and_permission_schemes, stub_workflows

    stub_project_roles_and_permission_schemes(mock, CLOUD_ROOT)
    stub_workflows(mock, CLOUD_ROOT)
    stub_field_context_nested_reads(mock, CLOUD_ROOT)


def _mypermissions_body(global_key_states: dict[str, bool], project_key_states: dict[str, bool]) -> dict:
    merged = {**global_key_states, **project_key_states}
    return {
        "permissions": {
            key: {"key": key, "havePermission": have, "name": key, "type": "GLOBAL"} for key, have in merged.items()
        }
    }


def _stub_doctor_identity() -> None:
    respx.get(f"{DOCTOR_ROOT}/config/fieldschemes").mock(
        return_value=httpx.Response(404, json={"values": [], "isLast": True, "startAt": 0})
    )
    respx.get(f"{DOCTOR_ROOT}/serverInfo").mock(
        return_value=httpx.Response(
            200,
            json={"baseUrl": DOCTOR_BASE, "version": "1001.0.0", "deploymentType": "Cloud"},
        )
    )
    respx.get(f"{DOCTOR_ROOT}/myself").mock(return_value=httpx.Response(200, json={"accountId": "acct-1"}))
    respx.get(f"{DOCTOR_BASE}/_edge/tenant_info").mock(return_value=httpx.Response(200, json={"cloudId": "cloud-id-1"}))
    respx.get(f"{DOCTOR_ROOT}/project/PLAT").mock(return_value=httpx.Response(200, json={"id": "10001", "key": "PLAT"}))
    respx.get(f"{DOCTOR_ROOT}/project/VULN").mock(return_value=httpx.Response(200, json={"id": "10002", "key": "VULN"}))


def _stub_doctor_permissions(*, granted: bool, project_keys: tuple[str, ...] = ()) -> None:
    global_states = {GLOBAL_ADMIN: granted, GLOBAL_USER_PICKER: granted}
    project_states = {key: granted for key in _PROJECT_KEYS} | {PROJECT_BROWSE: granted}
    for key in project_keys:
        respx.get(
            f"{DOCTOR_ROOT}/mypermissions",
            params={"permissions": ",".join(_PROJECT_KEYS), "projectKey": key},
        ).mock(return_value=httpx.Response(200, json=_mypermissions_body(global_states, project_states)))
    respx.get(f"{DOCTOR_ROOT}/mypermissions", params={"permissions": ",".join(_GLOBAL_KEYS)}).mock(
        return_value=httpx.Response(200, json=_mypermissions_body(global_states, {}))
    )
    respx.get(AUTOMATION_SUMMARY, params={"limit": 1}).mock(
        return_value=httpx.Response(200 if granted else 403, json={"message": "" if granted else "not allowed"})
    )


# ── env_config ───────────────────────────────────────────────────────
def test_default_state_path_and_validate_literal_none():
    assert default_state_path("s.yaml", None) == "s.yaml"
    from stint.cli.env_config import _validate_literal

    assert _validate_literal(None, ("pat",), "auth") is None


def test_find_env_config_search_order(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("STINT_CONFIG_DIR", raising=False)
    assert find_env_config("prod") is None

    custom = tmp_path / "custom"
    custom.mkdir()
    (custom / "prod.yaml").write_text("url: https://custom\n", encoding="utf-8")
    monkeypatch.setenv("STINT_CONFIG_DIR", str(custom))
    assert find_env_config("prod") == custom / "prod.yaml"

    monkeypatch.delenv("STINT_CONFIG_DIR")
    local = tmp_path / ".stint"
    local.mkdir()
    (local / "prod.yaml").write_text("url: https://local\n", encoding="utf-8")
    assert find_env_config("prod") == local / "prod.yaml"


def test_load_env_config_yaml_shapes(tmp_path, monkeypatch):
    cfg_dir = tmp_path / "configs"
    cfg_dir.mkdir()
    monkeypatch.setenv("STINT_CONFIG_DIR", str(cfg_dir))
    assert load_env_config("missing") == {}

    (cfg_dir / "empty.yaml").write_text("", encoding="utf-8")
    assert load_env_config("empty") == {}

    (cfg_dir / "list.yaml").write_text("- just a list\n", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="must be a mapping"):
        load_env_config("list")

    (cfg_dir / "bad.yaml").write_text("url: [\n", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="not valid YAML"):
        load_env_config("bad")

    (cfg_dir / "unknown.yaml").write_text("url: x\nnonsense: 1\n", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="unknown keys"):
        load_env_config("unknown")

    (cfg_dir / "ssl.yaml").write_text('verify_ssl: "no"\n', encoding="utf-8")
    with pytest.raises(ConfigurationError, match="verify_ssl must be"):
        load_env_config("ssl")

    (cfg_dir / "nonstr.yaml").write_text("url: 8080\n", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="url must be a string"):
        load_env_config("nonstr")


def test_resolve_connection_merges_env_config(tmp_path, monkeypatch):
    cfg_dir = tmp_path / "configs"
    cfg_dir.mkdir()
    (cfg_dir / "prod.yaml").write_text(
        "url: https://from-config\n"
        "auth: api-token\n"
        "dialect: jira_cloud\n"
        "token_env: CFG_TOKEN\n"
        "user_env: CFG_USER\n"
        "verify_ssl: false\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("STINT_CONFIG_DIR", str(cfg_dir))

    url, auth, dialect, token_env, user_env, no_verify = resolve_connection(
        env="prod",
        url=None,
        auth=None,
        dialect=None,
        token_env=None,
        user_env=None,
        no_verify_ssl=False,
    )
    assert (url, auth, dialect, token_env, user_env, no_verify) == (
        "https://from-config",
        "api-token",
        "jira_cloud",
        "CFG_TOKEN",
        "CFG_USER",
        True,
    )

    # Explicit CLI flags win; verify_ssl already disabled stays disabled.
    url, auth, dialect, token_env, user_env, no_verify = resolve_connection(
        env="prod",
        url="https://cli",
        auth="pat",
        dialect="jira_cloud_tmp",
        token_env="CLI_TOKEN",
        user_env="CLI_USER",
        no_verify_ssl=True,
    )
    assert (url, auth, dialect, token_env, user_env, no_verify) == (
        "https://cli",
        "pat",
        "jira_cloud_tmp",
        "CLI_TOKEN",
        "CLI_USER",
        True,
    )

    # Config present but auth/dialect omitted: _validate_literal(None).
    (cfg_dir / "partial.yaml").write_text("url: https://partial\n", encoding="utf-8")
    url, auth, dialect, token_env, user_env, no_verify = resolve_connection(
        env="partial",
        url=None,
        auth=None,
        dialect=None,
        token_env=None,
        user_env=None,
        no_verify_ssl=False,
    )
    assert url == "https://partial"
    assert auth is None
    assert dialect is None
    assert token_env == "STINT_TOKEN"
    assert user_env == "STINT_USER"
    assert no_verify is False

    (cfg_dir / "bad-auth.yaml").write_text("auth: oauth\nurl: https://x\n", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="invalid auth"):
        resolve_connection(
            env="bad-auth",
            url=None,
            auth=None,
            dialect=None,
            token_env=None,
            user_env=None,
            no_verify_ssl=False,
        )


def test_require_resolved_connection_lists_missing():
    assert require_resolved_connection(env="dev", url="https://x", auth="pat") == ("https://x", "pat")
    with pytest.raises(SystemExit, match="missing required connection params"):
        require_resolved_connection(env=None, url=None, auth=None)
    with pytest.raises(SystemExit, match="url"):
        require_resolved_connection(env="prod", url=None, auth="pat")
    with pytest.raises(SystemExit, match="auth"):
        require_resolved_connection(env="prod", url="https://x", auth=None)


# ── check ────────────────────────────────────────────────────────────
def test_check_missing_connection_params(tmp_path):
    schema = _write_schema(tmp_path)
    with pytest.raises(SystemExit, match="missing required connection params"):
        main(["check", "--schema", schema, "--state", str(tmp_path / "state.yaml")])


def test_check_requires_state_without_env(tmp_path, monkeypatch):
    schema = _write_schema(tmp_path)
    monkeypatch.setenv("STINT_TOKEN", "tok")
    rc = main(["check", "--schema", schema, "--url", f"jira_cloud+{BASE}", "--auth", "pat"])
    assert rc == 1


def test_check_tmp_dialect_from_env_config(tmp_path, monkeypatch):
    schema = _write_schema(tmp_path)
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    (cfg_dir / "prod.yaml").write_text(
        f"url: {BASE}\nauth: pat\ndialect: jira_cloud_tmp\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("STINT_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("STINT_TOKEN", "tok")
    state_path = tmp_path / "state.yaml"
    StateFile(env="prod", jira_url=BASE).save(state_path)
    with pytest.raises(SystemExit, match="--project-key is required"):
        main(["check", "--schema", schema, "--env", "prod", "--state", str(state_path)])


def test_check_auth_modes(tmp_path, monkeypatch):
    from stint.cli.cmd_check import _build_auth
    from stint.client.auth import APITokenAuth, BasicAuth, PATAuth

    monkeypatch.setenv("STINT_TOKEN", "tok")
    monkeypatch.setenv("STINT_USER", "user@example.com")
    assert isinstance(_build_auth("pat", "STINT_TOKEN", "STINT_USER"), PATAuth)
    assert isinstance(_build_auth("basic", "STINT_TOKEN", "STINT_USER"), BasicAuth)
    assert isinstance(_build_auth("api-token", "STINT_TOKEN", "STINT_USER"), APITokenAuth)
    with pytest.raises(SystemExit, match="unknown auth mode"):
        _build_auth("oauth", "STINT_TOKEN", "STINT_USER")

    monkeypatch.delenv("STINT_TOKEN")
    with pytest.raises(SystemExit, match="STINT_TOKEN"):
        _build_auth("pat", "STINT_TOKEN", "STINT_USER")
    monkeypatch.setenv("STINT_TOKEN", "tok")
    monkeypatch.delenv("STINT_USER")
    with pytest.raises(SystemExit, match="STINT_USER"):
        _build_auth("basic", "STINT_TOKEN", "STINT_USER")
    with pytest.raises(SystemExit, match="STINT_USER"):
        _build_auth("api-token", "STINT_TOKEN", "STINT_USER")


def _patch_check_engine(monkeypatch, reports: list[CheckReport]):
    class _Engine:
        def __init__(self) -> None:
            self._reports = list(reports)

        async def reflect(self, **_kwargs):
            return None

        async def check(self, project_cls, state_file, **kwargs):
            return self._reports.pop(0)

        async def close(self) -> None:
            return None

    monkeypatch.setattr("stint.cli.cmd_check.create_engine", lambda *a, **k: _Engine())


def test_check_cli_prints_ok_findings_and_errors(tmp_path, monkeypatch, capsys):
    schema = _write_schema(tmp_path)
    state_path = tmp_path / "state.yaml"
    StateFile(env="dev", jira_url=BASE).save(state_path)
    monkeypatch.setenv("STINT_TOKEN", "tok")

    _patch_check_engine(monkeypatch, [CheckReport(project="PLAT")])
    rc = main(
        [
            "check",
            "--schema",
            schema,
            "--state",
            str(state_path),
            "--url",
            f"jira_cloud+{BASE}",
            "--auth",
            "pat",
            "--no-verify-ssl",
        ]
    )
    assert rc == 0
    assert "PLAT: OK" in capsys.readouterr().out

    registry.reset()
    _patch_check_engine(
        monkeypatch,
        [CheckReport(project="PLAT", warnings=["drift"], infos=["guard ok"])],
    )
    rc = main(
        [
            "check",
            "--schema",
            schema,
            "--state",
            str(state_path),
            "--url",
            f"jira_cloud+{BASE}",
            "--auth",
            "pat",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "PLAT: info: guard ok" in out
    assert "PLAT: warning: drift" in out
    assert "PLAT: OK (2 finding(s))" in out

    registry.reset()
    _patch_check_engine(monkeypatch, [CheckReport(project="PLAT", errors=["missing field"])])
    rc = main(
        [
            "check",
            "--schema",
            schema,
            "--state",
            str(state_path),
            "--url",
            f"jira_cloud+{BASE}",
            "--auth",
            "pat",
        ]
    )
    assert rc == 1
    out = capsys.readouterr().out
    assert "PLAT: error: missing field" in out
    assert "check failed" in out


@respx.mock
def test_check_cli_live_reflect_reports_missing_project(tmp_path, monkeypatch, capsys):
    _stub_empty(respx.mock)
    schema = _write_schema(tmp_path)
    monkeypatch.setenv("STINT_TOKEN", "tok")
    monkeypatch.setenv("STINT_USER", "you@example.com")
    rc = main(
        [
            "check",
            "--schema",
            schema,
            "--env",
            "dev",
            "--state",
            str(tmp_path / "state.yaml"),
            "--url",
            f"jira_cloud+{BASE}",
            "--auth",
            "api-token",
        ]
    )
    captured = capsys.readouterr()
    assert rc == 1
    combined = captured.out + captured.err
    assert "does not exist" in combined or "error:" in combined.lower() or "ERROR:" in combined


def _screens_calls() -> int:
    return sum(1 for call in respx.calls if call.request.url.path == "/rest/api/3/screens")


@respx.mock
def test_check_cli_reflects_once_for_every_project(tmp_path, monkeypatch, capsys):
    _stub_empty(respx.mock)
    schema = _write_schema(tmp_path, _TWO_PROJECT_SCHEMA)
    state_path = tmp_path / "state.yaml"
    StateFile(env="dev", jira_url=BASE).save(state_path)
    monkeypatch.setenv("STINT_TOKEN", "tok")
    monkeypatch.setenv("STINT_USER", "you@example.com")
    rc = main(
        [
            "check",
            "--schema",
            schema,
            "--state",
            str(state_path),
            "--url",
            f"jira_cloud+{BASE}",
            "--auth",
            "api-token",
        ]
    )
    captured = capsys.readouterr()
    assert rc == 1
    combined = captured.out + captured.err
    assert "PLAT" in combined
    assert "OTHR" in combined
    assert _screens_calls() == 1


@respx.mock
def test_check_cli_degraded_reflects_once_for_every_project(tmp_path, monkeypatch, capsys):
    _stub_empty(respx.mock)
    respx.get(f"{CLOUD_ROOT}/screens").mock(return_value=httpx.Response(403, json={"errorMessages": ["denied"]}))
    schema = _write_schema(tmp_path, _TWO_PROJECT_SCHEMA)
    state_path = tmp_path / "state.yaml"
    StateFile(env="dev", jira_url=BASE).save(state_path)
    monkeypatch.setenv("STINT_TOKEN", "tok")
    monkeypatch.setenv("STINT_USER", "you@example.com")
    rc = main(
        [
            "check",
            "--schema",
            schema,
            "--state",
            str(state_path),
            "--url",
            f"jira_cloud+{BASE}",
            "--auth",
            "api-token",
        ]
    )
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert "PLAT" in combined
    assert "OTHR" in combined
    assert "Administer Jira" in combined
    assert _screens_calls() == 1
    assert rc == 1


_TMP_SCHEMA = """
from typing import ClassVar

from stint import IssueType, Project

class Task(IssueType):
    __alias__ = "task"

class Team(Project):
    __key__ = "TEAM"
    __style__ = "team-managed"
    __issuetypes__: ClassVar[list] = [Task]
"""


def test_check_cmp_rejects_project_key(tmp_path, monkeypatch):
    schema = _write_schema(tmp_path)
    state_path = tmp_path / "state.yaml"
    StateFile(env="dev", jira_url=BASE).save(state_path)
    monkeypatch.setenv("STINT_TOKEN", "tok")
    with pytest.raises(SystemExit, match="only valid for --dialect jira_cloud_tmp"):
        main(
            [
                "check",
                "--schema",
                schema,
                "--state",
                str(state_path),
                "--url",
                f"jira_cloud+{BASE}",
                "--auth",
                "pat",
                "--project-key",
                "PLAT",
            ]
        )


def test_check_tmp_unknown_project_key(tmp_path, monkeypatch):
    schema = _write_schema(tmp_path, _TMP_SCHEMA)
    state_path = tmp_path / "state.yaml"
    StateFile(env="dev", jira_url=BASE).save(state_path)
    monkeypatch.setenv("STINT_TOKEN", "tok")
    with pytest.raises(SystemExit, match="no Project with __key__"):
        main(
            [
                "check",
                "--schema",
                schema,
                "--state",
                str(state_path),
                "--url",
                f"jira_cloud_tmp+{BASE}",
                "--auth",
                "pat",
                "--project-key",
                "NOPE",
            ]
        )


def test_check_tmp_cli_prints_report(tmp_path, monkeypatch, capsys):
    schema = _write_schema(tmp_path, _TMP_SCHEMA)
    state_path = tmp_path / "state.yaml"
    StateFile(env="dev", jira_url=BASE).save(state_path)
    monkeypatch.setenv("STINT_TOKEN", "tok")

    class _Engine:
        async def check(self, project_cls, state_file, **kwargs):
            return CheckReport(project="TEAM")

        async def close(self) -> None:
            return None

    monkeypatch.setattr("stint.cli.cmd_check.create_tmp_engine", lambda *a, **k: _Engine())
    rc = main(
        [
            "check",
            "--schema",
            schema,
            "--state",
            str(state_path),
            "--url",
            f"jira_cloud_tmp+{BASE}",
            "--auth",
            "pat",
            "--project-key",
            "TEAM",
        ]
    )
    assert rc == 0
    assert "TEAM: OK" in capsys.readouterr().out


def test_check_defaults_state_from_env(tmp_path, monkeypatch):
    schema = _write_schema(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("STINT_TOKEN", "tok")
    (tmp_path / "state").mkdir()
    StateFile(env="dev", jira_url=BASE).save(tmp_path / "state" / "dev.yaml")
    _patch_check_engine(monkeypatch, [CheckReport(project="PLAT")])
    rc = main(["check", "--schema", schema, "--env", "dev", "--url", f"jira_cloud+{BASE}", "--auth", "pat"])
    assert rc == 0


# ── doctor ───────────────────────────────────────────────────────────
def test_doctor_schema_load_failure():
    rc = main(["doctor", "--schema", "no.such.schema"])
    assert rc == 1


def test_doctor_missing_connection(capsys):
    rc = main(["doctor"])
    assert rc == 1
    assert "needs a connection" in capsys.readouterr().out


def test_doctor_schema_without_projects_and_duplicate_keys(tmp_path, monkeypatch, capsys):
    schema = _write_schema(tmp_path, _SCHEMA_NO_KEY_PROJECT)
    monkeypatch.setenv("STINT_TOKEN", "tok")
    # No HTTP: missing connection returns before probes, after schema load.
    rc = main(["doctor", "--schema", schema])
    assert rc == 1
    assert "needs a connection" in capsys.readouterr().out


def test_doctor_skips_project_without_key(tmp_path, monkeypatch, capsys):
    schema = _write_schema(tmp_path)
    monkeypatch.setenv("STINT_TOKEN", "tok")

    from stint.autogen.loader import load_schema_module as real_load

    def _load(target):
        mod = real_load(target)

        class _NoKey:
            __key__ = ""

        registry.projects["NOKEY"] = _NoKey  # ty: ignore[invalid-assignment]
        return mod

    monkeypatch.setattr("stint.cli.cmd_doctor.load_schema_module", _load)
    rc = main(["doctor", "--schema", schema])
    assert rc == 1
    assert "needs a connection" in capsys.readouterr().out


def test_doctor_engine_configuration_error(monkeypatch, capsys):
    monkeypatch.setenv("STINT_TOKEN", "tok")

    def _boom(*_a, **_k):
        raise ConfigurationError("bad engine")

    monkeypatch.setattr("stint.cli.cmd_doctor.create_engine", _boom)
    rc = main(["doctor", "--url", f"jira_cloud+{DOCTOR_BASE}", "--auth", "pat"])
    assert rc == 1
    assert "bad engine" in capsys.readouterr().out


def test_doctor_rejects_non_cloud_dialect(monkeypatch):
    monkeypatch.setenv("STINT_TOKEN", "tok")

    class _Engine:
        dialect = object()

        async def close(self) -> None:
            return None

    monkeypatch.setattr("stint.cli.cmd_doctor.create_engine", lambda *a, **k: _Engine())
    with pytest.raises(SystemExit, match="company-managed"):
        main(["doctor", "--url", f"jira_cloud+{DOCTOR_BASE}", "--auth", "pat"])


def test_doctor_run_doctor_stint_error(monkeypatch, capsys):
    monkeypatch.setenv("STINT_TOKEN", "tok")

    class _Engine:
        from stint.dialects.jira.cloud import JiraCloudDialect

        dialect = object.__new__(JiraCloudDialect)

        async def close(self) -> None:
            return None

    async def _fail(*_a, **_k):
        raise StintError("probe exploded")

    monkeypatch.setattr("stint.cli.cmd_doctor.create_engine", lambda *a, **k: _Engine())
    monkeypatch.setattr("stint.cli.cmd_doctor.run_doctor", _fail)
    rc = main(["doctor", "--url", f"jira_cloud+{DOCTOR_BASE}", "--auth", "pat"])
    assert rc == 1
    assert "probe exploded" in capsys.readouterr().out


@respx.mock
def test_doctor_cli_granted_with_schema_and_project_key(tmp_path, monkeypatch, capsys):
    schema = _write_schema(tmp_path)
    _stub_doctor_identity()
    _stub_doctor_permissions(granted=True, project_keys=("PLAT", "VULN"))
    monkeypatch.setenv("STINT_TOKEN", "tok")
    rc = main(
        [
            "doctor",
            "--schema",
            schema,
            "--project-key",
            "PLAT",
            "--project-key",
            "VULN",
            "--url",
            f"jira_cloud+{DOCTOR_BASE}",
            "--auth",
            "pat",
            "--no-verify-ssl",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "authenticated as accountId" in out
    assert "project 'PLAT'" in out
    assert "Every stint operation" in out
    assert "Project permissions were not verified" not in out


@respx.mock
def test_doctor_cli_denied_and_no_project(monkeypatch, capsys):
    _stub_doctor_identity()
    _stub_doctor_permissions(granted=False)
    monkeypatch.setenv("STINT_TOKEN", "tok")
    monkeypatch.setenv("STINT_USER", "you@example.com")
    rc = main(
        [
            "doctor",
            "--url",
            DOCTOR_BASE,
            "--auth",
            "api-token",
        ]
    )
    # URL without prefix still works because doctor hardcodes jira_cloud.
    assert rc == 0
    out = capsys.readouterr().out
    assert "denied:" in out
    assert "need:" in out
    assert "NOT granted" in out
    assert "Project permissions were not verified" in out
    assert "note:" in out or "unknown:" in out


# ── reflect leftovers ────────────────────────────────────────────────
def test_reflect_auth_helpers(monkeypatch):
    from stint.cli.cmd_reflect import _build_auth, _to_serializable
    from stint.client.auth import APITokenAuth, BasicAuth

    monkeypatch.setenv("STINT_TOKEN", "tok")
    monkeypatch.setenv("STINT_USER", "you@example.com")
    assert isinstance(_build_auth("basic", "STINT_TOKEN", "STINT_USER"), BasicAuth)
    assert isinstance(_build_auth("api-token", "STINT_TOKEN", "STINT_USER"), APITokenAuth)
    with pytest.raises(SystemExit, match="unknown auth mode"):
        _build_auth("oauth", "STINT_TOKEN", "STINT_USER")
    monkeypatch.delenv("STINT_USER")
    with pytest.raises(SystemExit, match="api-token"):
        _build_auth("api-token", "STINT_TOKEN", "STINT_USER")

    @dataclass
    class _Inner:
        values: tuple[int, ...]

    serialized = _to_serializable({"nested": _Inner((1, 2)), "plain": [3]})
    assert serialized == {"nested": {"values": [1, 2]}, "plain": [3]}
    assert _to_serializable(_Inner) is _Inner


@respx.mock
def test_reflect_basic_and_api_token_auth(monkeypatch, capsys):
    _stub_empty(respx.mock)
    monkeypatch.setenv("STINT_TOKEN", "tok")
    monkeypatch.setenv("STINT_USER", "you@example.com")
    rc = main(["reflect", "--url", f"jira_cloud+{BASE}", "--auth", "basic"])
    assert rc == 0
    rc = main(["reflect", "--url", f"jira_cloud+{BASE}", "--auth", "api-token", "--format", "json"])
    assert rc == 0
    capsys.readouterr()


def test_reflect_tmp_requires_project_key(monkeypatch):
    monkeypatch.setenv("STINT_TOKEN", "tok")
    with pytest.raises(SystemExit, match="--project-key is required"):
        main(["reflect", "--url", f"jira_cloud_tmp+{BASE}", "--auth", "pat"])


def test_reflect_cmp_rejects_project_key(monkeypatch):
    monkeypatch.setenv("STINT_TOKEN", "tok")
    with pytest.raises(SystemExit, match="only valid for --dialect jira_cloud_tmp"):
        main(
            [
                "reflect",
                "--url",
                f"jira_cloud+{BASE}",
                "--auth",
                "pat",
                "--project-key",
                "PLAT",
            ]
        )


@respx.mock
def test_reflect_tmp_yaml(monkeypatch, capsys):
    import json

    from stint.dialects.jira.tmp.graphql import FIELDS_GATEWAY_PATH

    respx.get(f"{BASE}/_edge/tenant_info").mock(return_value=httpx.Response(200, json={"cloudId": "cloud-1"}))
    respx.get(f"{CLOUD_ROOT}/serverInfo").mock(
        return_value=httpx.Response(200, json={"deploymentType": "Cloud", "version": "1", "baseUrl": BASE})
    )

    def _gateway(request: httpx.Request) -> httpx.Response:
        op = json.loads(request.content).get("operationName")
        if op == "StintTmpResolveProject":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "jira_projectByIdOrKey": {
                            "projectId": 10001,
                            "key": "VM",
                            "uuid": "u",
                            "name": "VM",
                            "projectType": "software",
                            "projectStyle": "TEAM_MANAGED_PROJECT",
                        }
                    }
                },
            )
        return httpx.Response(
            200,
            json={
                "data": {
                    "jira": {
                        "jiraProjectByKey": {
                            "projectWithVisibleIssueTypeIds": {
                                "fieldAssociationWithIssueTypes": {
                                    "edges": [],
                                    "pageInfo": {"hasNextPage": False},
                                }
                            }
                        }
                    }
                }
            },
        )

    respx.post(f"{BASE}{FIELDS_GATEWAY_PATH}").mock(side_effect=_gateway)
    respx.get(f"{CLOUD_ROOT}/issuetype/project").mock(return_value=httpx.Response(200, json=[]))
    monkeypatch.setenv("STINT_TOKEN", "tok")
    rc = main(
        [
            "reflect",
            "--url",
            f"jira_cloud_tmp+{BASE}",
            "--auth",
            "pat",
            "--project-key",
            "VM",
        ]
    )
    assert rc == 0
    parsed = yaml.safe_load(capsys.readouterr().out)
    assert parsed is not None


# ── main.py entrypoint ───────────────────────────────────────────────
def test_cli_main_module_entrypoint(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["stint"])
    sys.modules.pop("stint.cli.main", None)
    with pytest.raises(SystemExit) as exc:
        runpy.run_module("stint.cli.main", run_name="__main__")
    assert exc.value.code in (0, None)
