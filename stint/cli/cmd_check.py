"""`stint check`: runtime schema check against a live tenant.

Imports the user's schema module, loads the state file, reflects the
tenant once, then runs `engine.check(project, state)` for every registered
project against that snapshot — plus createmeta per project, all reads,
nothing applied. Exits non-zero if any project has errors, so a service
can use it as a startup gate.

Distinct from `stint validate` (offline, no network) and
`revision --autogenerate` (writes a migration file): this is the read-only
call a running service makes to fail fast when the tenant drifted.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated, Literal

from cyclopts import Parameter

from stint.autogen.loader import load_schema_module
from stint.cli.app import app
from stint.cli.env_config import default_state_path, require_resolved_connection, resolve_connection
from stint.client.auth import APITokenAuth, Auth, BasicAuth, PATAuth
from stint.engine import create_engine, create_tmp_engine, resolve_dialect_name
from stint.exceptions import ConfigurationError, PermissionError
from stint.registry import registry
from stint.state.file import StateFile

AuthMode = Literal["pat", "basic", "api-token"]
DialectName = Literal["jira_cloud", "jira_cloud_tmp"]


@app.command(name="check")
async def check_cmd(
    *,
    schema: Annotated[
        str,
        Parameter(
            help="Dotted module path (e.g. examples.company_managed.platform) or file path (./schemas/platform.py)."
        ),
    ],
    state: Annotated[
        str | None,
        Parameter(help="Path to the state file for the environment being checked."),
    ] = None,
    env: Annotated[
        str | None,
        Parameter(help="Env config name; reads connection params from ~/.stint/envs/<env>.yaml."),
    ] = None,
    url: Annotated[str | None, Parameter(help="Base URL. Read from env config if omitted.")] = None,
    auth: Annotated[
        AuthMode | None,
        Parameter(help="Auth mode (pat / basic / api-token). Read from env config if omitted."),
    ] = None,
    token_env: Annotated[str | None, Parameter(help="Env var holding the secret.")] = None,
    user_env: Annotated[str | None, Parameter(help="Env var holding the username/email.")] = None,
    dialect: Annotated[
        DialectName | None,
        Parameter(help="Dialect to use. Overrides any prefix in --url. Read from env config if omitted."),
    ] = None,
    project_key: Annotated[
        str | None,
        Parameter(help="Project key. Required for --dialect jira_cloud_tmp; rejected for jira_cloud."),
    ] = None,
    no_verify_ssl: Annotated[
        bool,
        Parameter(negative=(), help="Skip TLS verification. Use only with internal/self-signed instances."),
    ] = False,
) -> int:
    """Check a declared project against the live tenant (read-only)."""
    try:
        load_schema_module(schema)
    except ConfigurationError as e:
        print(f"ERROR: {e}")
        return 1

    if not registry.projects:
        print(f"ERROR: {schema} declares no Project; nothing to check.")
        return 1

    url_, auth_, dialect_, token_env_, user_env_, no_verify_ssl_ = resolve_connection(
        env=env,
        url=url,
        auth=auth,
        dialect=dialect,
        token_env=token_env,
        user_env=user_env,
        no_verify_ssl=no_verify_ssl,
    )
    url_, auth_ = require_resolved_connection(env=env, url=url_, auth=auth_)
    auth_obj = _build_auth(auth_, token_env_ or "STINT_TOKEN", user_env_ or "STINT_USER")
    base_url, chosen_dialect = resolve_dialect_name(url_, dialect_)
    state_file = StateFile.load(Path(default_state_path(state, env)))

    any_errors = False
    if chosen_dialect == "jira_cloud_tmp":
        if project_key is None:
            raise SystemExit("--project-key is required for --dialect jira_cloud_tmp")
        project_cls = registry.projects.get(project_key)
        if project_cls is None:
            raise SystemExit(f"no Project with __key__ {project_key!r} found in schema {schema!r}")
        tmp_engine = create_tmp_engine(base_url, auth=auth_obj, dialect=chosen_dialect, verify_ssl=not no_verify_ssl_)
        try:
            report = await tmp_engine.check(project_cls, state_file, project_key=project_key)
            any_errors = _print_check_report(report)
        finally:
            await tmp_engine.close()
    else:
        if project_key is not None:
            raise SystemExit("--project-key is only valid for --dialect jira_cloud_tmp")
        engine = create_engine(base_url, auth=auth_obj, dialect="jira_cloud", verify_ssl=not no_verify_ssl_)
        try:
            snapshot = None
            permission_error = None
            try:
                snapshot = await engine.reflect(state=state_file)
            except PermissionError as exc:
                permission_error = exc
            for project_cls in registry.projects.values():
                report = await engine.check(
                    project_cls,
                    state_file,
                    snapshot=snapshot,
                    permission_error=permission_error,
                )
                if _print_check_report(report):
                    any_errors = True
        finally:
            await engine.close()

    if any_errors:
        print("check failed: see errors above.")
        return 1
    return 0


def _print_check_report(report: object) -> bool:
    """Print one CheckReport. Returns True when the report has errors."""
    from stint.check import CheckReport

    assert isinstance(report, CheckReport)
    if report.ok and not report.warnings and not report.infos:
        print(f"{report.project}: OK")
        return False
    for info in report.infos:
        print(f"{report.project}: info: {info}")
    for warning in report.warnings:
        print(f"{report.project}: warning: {warning}")
    for error in report.errors:
        print(f"{report.project}: error: {error}")
    if report.ok:
        extras = len(report.warnings) + len(report.infos)
        print(f"{report.project}: OK ({extras} finding(s))")
        return False
    return True


def _build_auth(auth: str, token_env: str, user_env: str) -> Auth:
    """Resolve the auth scheme to a concrete Auth instance from env vars."""
    token = os.environ.get(token_env)
    user = os.environ.get(user_env)
    if auth == "pat":
        if not token:
            raise SystemExit(f"--auth pat requires ${token_env} to be set")
        return PATAuth(token=token)
    if auth == "basic":
        if not (user and token):
            raise SystemExit(f"--auth basic requires ${user_env} and ${token_env} to be set")
        return BasicAuth(username=user, password=token)
    if auth == "api-token":
        if not (user and token):
            raise SystemExit(f"--auth api-token requires ${user_env} (email) and ${token_env} (token) to be set")
        return APITokenAuth(email=user, token=token)
    raise SystemExit(f"unknown auth mode: {auth}")
