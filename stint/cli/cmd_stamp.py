"""`stint stamp`: brownfield — bring existing Jira objects into state.

Reflects the target env, matches each schema-declared alias to a Jira object
by name (or key for projects), populates the state file. Schema objects are
not written. ``--tenant-lock`` writes and then deletes the advisory lock
marker.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal, cast

from cyclopts import Parameter

from stint.autogen.loader import load_schema_module
from stint.autogen.stamp import stamp as run_stamp_alg
from stint.cli.app import app
from stint.cli.cmd_reflect import _build_auth
from stint.cli.env_config import (
    DEFAULT_MIGRATIONS_DIR,
    default_state_path,
    require_resolved_connection,
    resolve_connection,
)
from stint.engine import TmpEngine, create_engine, create_tmp_engine, resolve_dialect_name
from stint.exceptions import ConfigurationError
from stint.migrations.loader import load_migrations
from stint.registry import registry
from stint.state.file import StateFile
from stint.state.tenant_lock import hold_apply_locks

AuthMode = Literal["pat", "basic", "api-token"]
DialectName = Literal["jira_cloud", "jira_cloud_tmp"]


def _state_file_exists(path: Path) -> bool:
    return path.exists()


@app.command
async def stamp(
    *,
    schema: Annotated[str, Parameter(help="Schema module to import (dotted or file).")],
    state: Annotated[str | None, Parameter(help="State file to populate (created if absent).")] = None,
    env: Annotated[str, Parameter(help="Logical env name; recorded in state.")],
    url: Annotated[
        str | None,
        Parameter(help="Jira URL (with dialect prefix accepted). Read from env config if omitted."),
    ] = None,
    auth: Annotated[
        AuthMode | None,
        Parameter(help="Auth scheme. Read from env config if omitted."),
    ] = None,
    dialect: Annotated[DialectName | None, Parameter()] = None,
    token_env: Annotated[
        str | None,
        Parameter(help="Env var holding the secret. Read from env config if omitted."),
    ] = None,
    user_env: Annotated[
        str | None,
        Parameter(help="Env var holding the username/email. Read from env config if omitted."),
    ] = None,
    no_verify_ssl: Annotated[bool, Parameter(negative=())] = False,
    project_key: Annotated[str | None, Parameter(help="Project key for tmp dialect")] = None,
    migrations_dir: Annotated[
        str, Parameter(help="Path to the migrations directory (used to validate --revision).")
    ] = DEFAULT_MIGRATIONS_DIR,
    revision: Annotated[
        str | None,
        Parameter(help="Mark the state file at this revision id (default: leave unchanged)."),
    ] = None,
    force_unlock: Annotated[
        bool,
        Parameter(negative=(), help="Break an existing state lock before acquiring. Use when a lock is stuck."),
    ] = False,
    tenant_lock: Annotated[
        bool,
        Parameter(
            negative=(),
            help="Also take the optional tenant-side Jira lock so applies serialize across machines.",
        ),
    ] = False,
) -> int:
    """Brownfield: populate state by matching schema declarations to existing Jira objects."""
    if revision:
        graph = load_migrations(migrations_dir)
        if revision not in graph.by_revision:
            raise ConfigurationError(f"stamp --revision {revision!r} is not in the migrations graph")
    state = default_state_path(state, env)
    url, auth, dialect, token_env, user_env, no_verify_ssl = resolve_connection(
        env=env,
        url=url,
        auth=auth,
        dialect=dialect,
        token_env=token_env,
        user_env=user_env,
        no_verify_ssl=no_verify_ssl,
    )
    url, auth = require_resolved_connection(env=env, url=url, auth=auth)
    # Settle the dialect once from the URL prefix or the flag (same as
    # cmd_reflect/cmd_apply): the branch below picks the engine constructor
    # and the stamp algorithm from this name. New names -- the CLI params
    # keep their declared types.
    base_url, chosen_dialect = resolve_dialect_name(url, dialect)
    load_schema_module(schema)
    state_path = Path(state)
    # Fail before the (slow) reflect if the state can't be recorded.
    StateFile.ensure_writable(state_path)
    auth_obj = _build_auth(auth, token_env, user_env)
    tmp_project_key = project_key
    if chosen_dialect == "jira_cloud_tmp":
        if not tmp_project_key:
            raise SystemExit("--project-key is required for --dialect jira_cloud_tmp")
        # Validate the schema declaration before the (slow) reflect: both
        # checks need only the loaded schema module.
        project_cls = registry.projects.get(tmp_project_key)
        if project_cls is None:
            raise SystemExit(f"no Project with __key__ {tmp_project_key!r} found in schema {schema!r}")
        if getattr(project_cls, "__style__", "company-managed") != "team-managed":
            raise SystemExit(
                f"project {tmp_project_key!r} is company-managed; --dialect jira_cloud_tmp only "
                "stamps team-managed projects (run plain 'stint stamp' for those)."
            )
        engine = create_tmp_engine(base_url, auth=auth_obj, dialect=chosen_dialect, verify_ssl=not no_verify_ssl)
    else:
        engine = create_engine(base_url, auth=auth_obj, dialect=chosen_dialect, verify_ssl=not no_verify_ssl)
    try:
        # Lock before load (H3): stamp populates and saves the same
        # whole-file state the other commands lock, so the lock must span
        # load-stamp-save, not the reflect alone. That includes the (slow)
        # reflect; a narrow window between reflect and save would still let
        # a concurrent writer's mappings be clobbered by this save.
        # Engine construction stays outside the lock so a constructor
        # failure cannot leak the lock file.
        async with hold_apply_locks(
            state,
            force_unlock=force_unlock,
            tenant_lock=tenant_lock,
            client=engine.client,
            env=env,
        ):
            if _state_file_exists(state_path):
                state_file = StateFile.load(state_path)
                # Refuse a tenant/env mismatch (M7): stamp binds aliases to ids by
                # name-matching, so a wrong-tenant file would record foreign ids.
                state_file.validate_target(env=env, jira_url=base_url, state_path=state_path)
            else:
                state_file = StateFile(env=env, jira_url=base_url)
            if isinstance(engine, TmpEngine):
                tmp_key = cast("str", tmp_project_key)
                snapshot = await engine.reflect(project_key=tmp_key)
                # TMP state lives in tmp_projects, the only thing `apply` reads --
                # and the CMP stamp algorithm can't fill it: it matches against
                # CMP surfaces (global issue types, screens, schemes) a
                # team-managed project doesn't have, and synthesizes CMP scheme
                # objects. Route to the TMP stamp instead (imports deferred: see
                # cmd_apply's module docstring for the isolation rule).
                from stint.dialects.jira.tmp.desired import build_tmp_desired
                from stint.dialects.jira.tmp.stamp import stamp_tmp

                report = stamp_tmp(state_file, tmp_key, build_tmp_desired(project_cls), snapshot)
            else:
                snapshot = await engine.reflect(state=state_file)
                report = run_stamp_alg(state_file, snapshot)
            if revision:
                state_file.set_applied_heads((revision,))
            state_file.save(state_path)
    finally:
        await engine.close()

    for kind, alias, jira_id in report.matched:
        print(f"matched   {kind:<28} {alias!r:<30}-> {jira_id}")
    for kind, alias in report.unmatched:
        print(f"unmatched {kind:<28} {alias!r}")
    for kind, alias, reason in report.skipped:
        print(f"skipped   {kind:<28} {alias!r}: {reason}")
    print()
    print(f"matched={len(report.matched)} unmatched={len(report.unmatched)} skipped={len(report.skipped)}")
    print(f"wrote {state_path}")
    return 0
