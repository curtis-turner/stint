"""Migration runner. Walks the revision graph and executes each migration's
upgrade/downgrade body, persisting the state file after each successful step.

Failure handling: a migration that raises mid-body leaves the state file at
the LAST successful revision. The partially-applied migration's already-issued
API calls are NOT rolled back (Jira admin REST has no transactions). Re-running
upgrade will re-execute the failed migration from the top; ops must therefore
either be idempotent or fail loudly on duplicate (the alias-already-in-state
check in op functions handles the latter).

Downgrade is best-effort. UnsupportedDowngradeError aborts cleanly without
mutating state.revision; the migration that raised it is still considered
applied. Authors guard data-destroying downgrades with op.unsupported().
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from stint.engine import Engine
from stint.migrations.base import Migration, RevisionGraph
from stint.migrations.context import MigrationContext, reset_context, set_context
from stint.migrations.exceptions import MigrationGraphError
from stint.state.file import StateFile

Direction = Literal["upgrade", "downgrade"]


async def upgrade(
    engine: Engine,
    state: StateFile,
    graph: RevisionGraph,
    state_path: str | Path,
    *,
    target: str | None = None,
) -> list[Migration]:
    """Apply migrations from the recorded heads → target (or head if target is None).

    Returns the list of migrations that ran. Empty list means already at target.
    Persists state file after each successful migration.
    """
    heads = state.applied_heads()
    pending = graph.chain_from_heads(heads)
    if target is not None:
        if heads == (target,):
            # Alembic-style no-op: upgrade --to <current revision> has
            # nothing to do instead of erroring (L15).
            return []
        pending = _truncate_to_target(pending, target)
    if not pending:
        return []
    # Fail (before any Jira write) if the state file path cannot be recorded.
    StateFile.ensure_writable(state_path)
    applied_revisions = graph.applied_revisions(heads)
    applied: list[Migration] = []
    for migration in pending:
        await _run_one(
            engine,
            state,
            migration,
            direction="upgrade",
            state_path=state_path,
        )
        applied_revisions.add(migration.revision)
        state.set_applied_heads(graph.heads_for(applied_revisions))
        state.last_applied = _now_iso()
        state.save(state_path)
        applied.append(migration)
    return applied


def _truncate_to_target(chain: list[Migration], target: str) -> list[Migration]:
    out: list[Migration] = []
    for m in chain:
        out.append(m)
        if m.revision == target:
            return out
    raise MigrationGraphError(f"target revision {target!r} is not in the pending chain ({[m.revision for m in chain]})")


async def downgrade(
    engine: Engine,
    state: StateFile,
    graph: RevisionGraph,
    state_path: str | Path,
    *,
    target: str | None,
) -> list[Migration]:
    """Roll back from the recorded heads → target (None means all the way to base).

    Walks backward through every applied branch. After a merge is reversed,
    both parents stay recorded as heads until each branch that the target
    does not keep is reversed. State is persisted after each step.

    target must be a revision that is an ancestor of the current heads, or None.
    Returns the migrations that were reversed, in the order they ran.
    """
    heads = state.applied_heads()
    if not heads:
        return []
    if target is not None and heads == (target,):
        return []
    chain = _build_downgrade_chain(graph, heads, target)
    # Fail (before any Jira write) if the state file path cannot be recorded.
    StateFile.ensure_writable(state_path)
    applied_revisions = graph.applied_revisions(heads)
    reversed_migrations: list[Migration] = []
    for migration in chain:
        await _run_one(
            engine,
            state,
            migration,
            direction="downgrade",
            state_path=state_path,
        )
        applied_revisions.discard(migration.revision)
        state.set_applied_heads(graph.heads_for(applied_revisions))
        state.last_applied = _now_iso()
        state.save(state_path)
        reversed_migrations.append(migration)
    return reversed_migrations


def _build_downgrade_chain(
    graph: RevisionGraph,
    current: str | tuple[str, ...],
    target: str | None,
) -> list[Migration]:
    """Migrations to reverse, heads first, to go from current to target.

    A merge contributes every parent. ``target`` is kept, along with its
    ancestors. ``target=None`` reverses every applied revision."""
    heads = (current,) if isinstance(current, str) else tuple(current)
    applied = graph.applied_revisions(heads)
    if target is not None:
        if target not in applied:
            raise MigrationGraphError(f"target revision {target!r} is not an ancestor of current revision {current!r}")
        keep = graph.applied_revisions((target,))
    else:
        keep = set()
    remaining = set(applied - keep)
    chain: list[Migration] = []
    while remaining:
        ready = [
            graph.by_revision[revision]
            for revision in remaining
            if not any(revision in graph.by_revision[other].parents() for other in remaining)
        ]
        if not ready:
            raise MigrationGraphError(f"deadlock walking downgrade graph from {heads!r}; remaining={sorted(remaining)}")
        ready.sort(key=lambda m: m.revision)
        migration = ready[0]
        chain.append(migration)
        remaining.remove(migration.revision)
    return chain


async def _run_one(
    engine: Engine,
    state: StateFile,
    migration: Migration,
    *,
    direction: Direction,
    state_path: str | Path | None = None,
) -> None:
    ctx = MigrationContext(
        engine=engine,
        state=state,
        direction=direction,
        state_path=state_path,
    )
    token = set_context(ctx)
    try:
        body = migration.upgrade if direction == "upgrade" else migration.downgrade
        await body()
    finally:
        reset_context(token)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")
