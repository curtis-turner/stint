"""`stint doctor`: what can this token do? (read-only preflight)

Prints, before a run: who is authenticated, which global and project
permissions the token holds, and one verdict per stint operation (the
matrix in stint/doctor.py, backed by docs/guides/permissions.md). The
point is to surface a permission gap as a preflight verdict instead of a
403 mid-run — or, for user resolution, instead of "no such user" (the
user endpoints answer 200 with an empty list without the Browse users
and groups permission).

Everything is a read (serverInfo, myself, mypermissions, project,
rule-management probe). Exit 0 when the probes complete — denials are
findings, not failures; exit 1 only when identity/connection fails,
since then no verdict is trustworthy.
"""

from __future__ import annotations

from typing import Annotated, Literal

from cyclopts import Parameter

from stint.autogen.loader import load_schema_module
from stint.cli.app import app
from stint.cli.cmd_reflect import _build_auth
from stint.cli.env_config import resolve_connection
from stint.dialects.jira.cloud import JiraCloudDialect
from stint.doctor import run_doctor
from stint.engine import create_engine
from stint.exceptions import ConfigurationError, StintError
from stint.registry import registry

AuthMode = Literal["pat", "basic", "api-token"]


@app.command(name="doctor")
async def doctor_cmd(
    *,
    schema: Annotated[
        str | None,
        Parameter(
            help="Schema module (dotted path or file path); its projects' keys become the project-permission checks."
        ),
    ] = None,
    project_key: Annotated[
        list[str] | None,
        Parameter(help="Project key(s) to check project permissions on (repeatable)."),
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
    no_verify_ssl: Annotated[
        bool,
        Parameter(negative=(), help="Skip TLS verification. Use only with internal/self-signed instances."),
    ] = False,
) -> int:
    """Preflight the authenticated account: which stint operations can it do?"""
    project_keys: list[str] = list(project_key or [])
    if schema is not None:
        try:
            load_schema_module(schema)
        except ConfigurationError as e:
            print(f"ERROR: {e}")
            return 1
        for project_cls in registry.projects.values():
            key = getattr(project_cls, "__key__", "")
            if key and key not in project_keys:
                project_keys.append(key)

    url_, auth_, dialect_, token_env_, user_env_, no_verify_ssl_ = resolve_connection(
        env=env,
        url=url,
        auth=auth,
        dialect=None,
        token_env=token_env,
        user_env=user_env,
        no_verify_ssl=no_verify_ssl,
    )
    if not url_ or not auth_:
        print("ERROR: stint doctor needs a connection: pass --env or --url/--auth.")
        return 1
    auth_obj = _build_auth(auth_, token_env_ or "STINT_TOKEN", user_env_ or "STINT_USER")
    try:
        engine = create_engine(url_, auth=auth_obj, dialect="jira_cloud", verify_ssl=not no_verify_ssl_)
    except ConfigurationError as e:
        print(f"ERROR: {e}")
        return 1
    # The doctor speaks the company-managed read surface only (the TMP
    # dialect drives undocumented internal APIs with no permission model).
    if not isinstance(engine.dialect, JiraCloudDialect):
        raise SystemExit("stint doctor supports company-managed projects only (jira_cloud).")

    try:
        report = await run_doctor(engine.dialect, project_keys=project_keys)
    except StintError as e:
        print(f"ERROR: {e}")
        return 1
    finally:
        await engine.close()

    # Rendering. Plain lines, copy-pasteable into an IT ticket.
    for line in report.identity_lines:
        print(line)
    if report.project_lines:
        print()
        for line in report.project_lines:
            print(line)
    print()
    for verdict in report.verdicts:
        marker = {"ok": "ok:", "denied": "denied:", "unknown": "unknown:"}[verdict.status]
        print(f"{marker} {verdict.op.operation}  [{verdict.op.surface}]")
        if verdict.missing:
            print(f"    need: {verdict.ask}")
        elif verdict.detail:
            print(f"    note: {verdict.detail}")
    print()
    denied = report.denied()
    if denied:
        print(f"{len(denied)} operation(s) are NOT granted to this token — see 'need:' lines above.")
    else:
        print("Every stint operation this token was asked about is granted (or not verifiable).")
    if not project_keys:
        print(
            "Project permissions were not verified: pass --schema or --project-key to check them "
            "(the data plane needs project permissions, not admin)."
        )
    return 0
