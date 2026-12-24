"""Migration model and revision graph.

A migration is a Python module with four module-level globals:
  - revision: str (unique identifier)
  - down_revision: str | None (parent revision, or None for the base)
  - upgrade: async () -> None
  - downgrade: async () -> None

The loader parses these into Migration instances. The runner walks the
resulting graph and executes upgrade/downgrade bodies via the op API.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from stint.migrations.exceptions import MigrationConflictError, MigrationGraphError


@dataclass(frozen=True)
class Migration:
    """One migration unit. Loaded from a Python file.

    `down_revision` is:
      - None for the base
      - a str for a normal single-parent migration
      - a tuple[str, ...] for a merge migration (joins two or more branches)
    """

    revision: str
    down_revision: str | tuple[str, ...] | None
    description: str
    source_path: str
    upgrade: Callable[[], Awaitable[None]]
    downgrade: Callable[[], Awaitable[None]]

    def parents(self) -> tuple[str, ...]:
        """Normalize down_revision into a parents tuple. () for the base."""
        dr = self.down_revision
        if dr is None:
            return ()
        if isinstance(dr, str):
            return (dr,)
        return tuple(dr)


@dataclass
class RevisionGraph:
    """DAG of migrations, keyed by revision. Supports single-parent and merge nodes."""

    by_revision: dict[str, Migration]

    @classmethod
    def from_migrations(cls, migrations: list[Migration]) -> RevisionGraph:
        by_revision: dict[str, Migration] = {}
        for m in migrations:
            if m.revision in by_revision:
                raise MigrationConflictError(
                    f"two migrations share revision {m.revision!r}: "
                    f"{by_revision[m.revision].source_path} and {m.source_path}"
                )
            by_revision[m.revision] = m
        # Validate parents exist
        for m in migrations:
            for parent in m.parents():
                if parent not in by_revision:
                    raise MigrationGraphError(
                        f"migration {m.revision!r} ({m.source_path}) has "
                        f"down_revision parent {parent!r} which does not exist"
                    )
        return cls(by_revision=by_revision)

    def bases(self) -> list[Migration]:
        """Migrations with no parent. Usually exactly one (the initial migration)."""
        return [m for m in self.by_revision.values() if not m.parents()]

    def heads(self) -> list[Migration]:
        """Migrations with no children. Usually exactly one. >1 means parallel branches.

        Raises MigrationGraphError when the graph is non-empty but every
        migration has children — only a revision cycle (a → b → a) produces
        that, and silently walking nothing ("already at revision") would hide
        an unloadable directory (M6)."""
        all_parents: set[str] = set()
        for m in self.by_revision.values():
            all_parents.update(m.parents())
        out = [m for r, m in self.by_revision.items() if r not in all_parents]
        if self.by_revision and not out:
            revisions = ", ".join(sorted(self.by_revision))
            raise MigrationGraphError(
                f"migration graph has no heads — every migration has children "
                f"({revisions}), which only a revision cycle (e.g. a → b → a) "
                f"can produce. Fix the down_revision in one of the files."
            )
        return out

    def chain_from(self, current: str | None) -> list[Migration]:
        """Return migrations to apply, in order, to go from current → single head."""
        return self.chain_from_heads(() if current is None else (current,))

    def chain_from_heads(self, current_heads: tuple[str, ...] | list[str]) -> list[Migration]:
        """Return migrations to apply from the recorded heads to the single graph head.

        Walks the DAG topologically. At each step, picks the unique unapplied
        migration whose parents are all applied. Errors if multiple heads exist
        (resolve with a merge migration) or if a fork without merge produces
        multiple unblocked candidates.
        """
        heads = self.heads()
        if not heads:
            return []
        if len(heads) > 1:
            head_revs = sorted(h.revision for h in heads)
            raise MigrationGraphError(
                f"multiple heads exist: {head_revs}. Run 'stint revision --merge <head1> <head2> -m ...' to merge."
            )
        applied = self.applied_revisions(current_heads)

        chain: list[Migration] = []
        remaining = {r: m for r, m in self.by_revision.items() if r not in applied}
        while remaining:
            ready = [m for m in remaining.values() if all(p in applied for p in m.parents())]
            if not ready:
                # Should be unreachable given the head-count check above.
                raise MigrationGraphError(
                    f"deadlock walking migration graph from {tuple(current_heads)!r}; remaining={sorted(remaining)}"
                )
            # If multiple are ready, both branches of a fork are unblocked.
            # That's expected when a merge migration sits ahead — heads()==1
            # already proved everything eventually rejoins. Pick deterministically
            # by revision id so runs are reproducible.
            ready.sort(key=lambda m: m.revision)
            m = ready[0]
            chain.append(m)
            applied.add(m.revision)
            del remaining[m.revision]
        return chain

    def all_ordered(self) -> list[Migration]:
        """All migrations from base → head, for `stint history`. Assumes single head."""
        return self.chain_from(None)

    def applied_revisions(self, current_heads: tuple[str, ...] | list[str]) -> set[str]:
        """Revisions applied when the recorded heads are ``current_heads``."""
        applied: set[str] = set()
        for current in current_heads:
            if current not in self.by_revision:
                raise MigrationGraphError(
                    f"current revision {current!r} is not in the migration graph. "
                    f"State file may be from a different repo or out of sync."
                )
            applied.add(current)
            applied |= {revision for revision in self._ancestors(current) if revision in self.by_revision}
        return applied

    def heads_for(self, applied: set[str]) -> tuple[str, ...]:
        """Applied revisions that no other applied revision names as a parent."""
        covered = {parent for revision in applied for parent in self.by_revision[revision].parents()}
        return tuple(sorted(revision for revision in applied if revision not in covered))

    def _ancestors(self, revision: str) -> set[str]:
        """All revisions reachable by walking parents from the given revision."""
        seen: set[str] = set()
        stack = [revision]
        while stack:
            r = stack.pop()
            m = self.by_revision.get(r)
            if m is None:
                continue
            for p in m.parents():
                if p not in seen:
                    seen.add(p)
                    stack.append(p)
        return seen
