"""`stint upgrade`, `downgrade`, `current`, `history`: migration runners."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal

from cyclopts import Parameter

from stint.cli.app import app
from stint.cli.cmd_reflect import _build_auth
from stint.cli.env_config import (
    DEFAULT_MIGRATIONS_DIR,
    default_state_path,
    require_resolved_connection,
    resolve_connection,
)
from stint.engine import base_url_of, create_engine
from stint.exceptions import ConfigurationError
from stint.migrations.loader import load_migrations
from stint.migrations.runner import downgrade as run_downgrade
from stint.migrations.runner import upgrade as run_upgrade
from stint.state.file import StateFile
from stint.state.tenant_lock import hold_apply_locks

AuthMode = Literal["pat", "basic", "api-token"]
DialectName = Literal["jira_cloud", "jira_cloud_tmp"]


@app.command
async def upgrade(
    *,
    migrations_dir: Annotated[str, Parameter(help="Path to the migrations directory.")] = DEFAULT_MIGRATIONS_DIR,
    state: Annotated[str | None, Parameter(help="Path to the state file (created if absent).")] = None,
    env: Annotated[str, Parameter(help="Logical environment name; recorded in state.")],
    url: Annotated[str | None, Parameter(help="Jira URL. Read from env config if omitted.")] = None,
    dialect: Annotated[DialectName | None, Parameter(help="Dialect override for the URL-less case.")] = None,
    auth: Annotated[
        AuthMode | None,
        Parameter(help="Auth scheme. Read from env config if omitted."),
    ] = None,
    token_env: Annotated[
        str | None,
        Parameter(help="Env var holding the secret. Read from env config if omitted."),
    ] = None,
    user_env: Annotated[
        str | None,
        Parameter(help="Env var holding the username/email. Read from env config if omitted."),
    ] = None,
    no_verify_ssl: Annotated[bool, Parameter(negative=())] = False,
    to: Annotated[str | None, Parameter(help="Stop at a specific revision (default: head).")] = None,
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
    """Run pending migrations against an env."""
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
    graph = load_migrations(migrations_dir)
    auth_obj = _build_auth(auth, token_env, user_env)
    engine = create_engine(url, auth=auth_obj, dialect=dialect, verify_ssl=not no_verify_ssl)
    try:
        # Lock before load (H3): a state file read before the lock can be
        # stale by the time we hold it, and this file's whole-file saves
        # would clobber whatever another process applied in between.
        async with hold_apply_locks(
            state,
            force_unlock=force_unlock,
            tenant_lock=tenant_lock,
            client=engine.client,
            env=env,
        ):
            state_file = _load_or_init_state(state, env=env, jira_url=url)
            applied = await run_upgrade(engine, state_file, graph, state, target=to)
    finally:
        await engine.close()
    if not applied:
        print(f"already at revision {state_file.applied_revision_label()!r}; nothing to do")
        return 0
    for m in applied:
        print(f"applied {m.revision[:8]} ({m.description})")
    print(f"now at revision {state_file.applied_revision_label()!r}")
    return 0


@app.command
async def downgrade(
    *,
    migrations_dir: Annotated[str, Parameter(help="Path to the migrations directory.")] = DEFAULT_MIGRATIONS_DIR,
    state: Annotated[str | None, Parameter(help="Path to the state file.")] = None,
    env: Annotated[str, Parameter(help="Logical environment name; recorded in state.")],
    revision: Annotated[
        str,
        Parameter(name=("--revision", "-r"), help="Target revision. Use 'base' to roll back everything."),
    ],
    url: Annotated[str | None, Parameter(help="Jira URL. Read from env config if omitted.")] = None,
    dialect: Annotated[DialectName | None, Parameter(help="Dialect override for the URL-less case.")] = None,
    auth: Annotated[
        AuthMode | None,
        Parameter(help="Auth scheme. Read from env config if omitted."),
    ] = None,
    token_env: Annotated[
        str | None,
        Parameter(help="Env var holding the secret. Read from env config if omitted."),
    ] = None,
    user_env: Annotated[
        str | None,
        Parameter(help="Env var holding the username/email. Read from env config if omitted."),
    ] = None,
    no_verify_ssl: Annotated[bool, Parameter(negative=())] = False,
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
    """Roll back to a prior revision."""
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
    graph = load_migrations(migrations_dir)
    auth_obj = _build_auth(auth, token_env, user_env)
    engine = create_engine(url, auth=auth_obj, dialect=dialect, verify_ssl=not no_verify_ssl)
    target: str | None = None if revision == "base" else revision
    try:
        # Lock before load (H3) — same stale-state hazard as `upgrade` above.
        async with hold_apply_locks(
            state,
            force_unlock=force_unlock,
            tenant_lock=tenant_lock,
            client=engine.client,
            env=env,
        ):
            state_file = _load_or_init_state(state, env=env, jira_url=url)
            reversed_migrations = await run_downgrade(
                engine,
                state_file,
                graph,
                state,
                target=target,
            )
    finally:
        await engine.close()
    if not reversed_migrations:
        print(f"already at revision {state_file.applied_revision_label()!r}; nothing to do")
        return 0
    for m in reversed_migrations:
        print(f"reversed {m.revision[:8]} ({m.description})")
    print(f"now at revision {state_file.applied_revision_label()!r}")
    return 0


@app.command
def current(*, state: Annotated[str | None, Parameter(help="Path to the state file.")] = None) -> int:
    """Show the current revision recorded in the state file."""
    state_path = _resolve_current_state(state)
    if not state_path.exists():
        print("(no state file; treat as base / before any migrations)")
        return 0
    state_file = StateFile.load(state_path)
    heads = state_file.applied_heads()
    if not heads:
        print("(base)")
    elif len(heads) == 1:
        print(heads[0])
    else:
        print(" ".join(heads))
    return 0


def _resolve_current_state(state: str | None) -> Path:
    """Pick the state file for `current`: explicit flag, else a lone `state/*.yaml`.

    `current` takes no --env, so there is no `<env>` to derive a path from;
    but the conventional layout (`state/dev.yaml`, `state/prod.yaml`) makes
    a single state file unambiguous, and exactly-one is worth guessing.
    Anything else is an error that names the candidates.
    """
    if state:
        return Path(state)
    candidates = sorted(Path("state").glob("*.yaml")) if Path("state").is_dir() else []
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        raise ConfigurationError(
            "--state not given and no state/*.yaml found in the current directory. "
            "Pass --state <path> or run from the repo root."
        )
    names = ", ".join(str(c) for c in candidates)
    raise ConfigurationError(f"--state not given and multiple state files found: {names}. Pass --state <path>.")


@app.command
def history(
    *, migrations_dir: Annotated[str, Parameter(help="Path to the migrations directory.")] = DEFAULT_MIGRATIONS_DIR
) -> int:
    """List all migrations in revision order."""
    graph = load_migrations(migrations_dir)
    for m in graph.all_ordered():
        # Merge migrations carry a tuple of parents; slicing a tuple prints
        # full IDs in parenthesis — normalize through .parents() (L16).
        parents = m.parents()
        parent = ", ".join(p[:8] for p in parents) if parents else "(base)"
        print(f"{m.revision[:8]}  parent={parent}  {m.description}")
    return 0


def _load_or_init_state(path: str, *, env: str, jira_url: str) -> StateFile:
    p = Path(path)
    if p.exists():
        state_file = StateFile.load(p)
        # Refuse a tenant/env mismatch (M7): this file's id mappings belong
        # to the recorded tenant; running other tenants with them can create
        # or clobber the wrong project objects.
        state_file.validate_target(env=env, jira_url=jira_url, state_path=p)
        return state_file
    # Record the base URL without any dialect prefix (M9), matching what
    # cmd_apply writes — prefixed urls make deep links and env checks wrong.
    return StateFile(env=env, jira_url=base_url_of(jira_url))
