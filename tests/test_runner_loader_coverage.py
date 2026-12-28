"""Offline coverage for loader, revision graph, runner, and migration context."""

from __future__ import annotations

import importlib.util

import pytest

from stint import PATAuth, StateFile, create_engine, load_migrations
from stint.migrations.base import Migration, RevisionGraph
from stint.migrations.context import MigrationContext, get_context, reset_context, set_context
from stint.migrations.exceptions import MigrationError, MigrationGraphError
from stint.migrations.loader import _extract_description
from stint.migrations.runner import _build_downgrade_chain, _truncate_to_target
from stint.migrations.runner import downgrade as run_downgrade
from stint.migrations.runner import upgrade as run_upgrade

BASE = "https://jira.example.com"


def _engine():
    return create_engine(f"jira_cloud+{BASE}", auth=PATAuth("tok"))


async def _noop() -> None:
    return None


def _migration(
    revision: str,
    down_revision: str | tuple[str, ...] | None,
    *,
    source: str = "x.py",
) -> Migration:
    return Migration(
        revision=revision,
        down_revision=down_revision,
        description=revision,
        source_path=source,
        upgrade=_noop,
        downgrade=_noop,
    )


# ── Loader ───────────────────────────────────────────────────────────
def test_loader_missing_directory_raises(tmp_path):
    missing = tmp_path / "no-such-migrations"
    with pytest.raises(MigrationError, match="does not exist"):
        load_migrations(missing)


def test_loader_skips_underscore_prefixed_modules(tmp_path):
    (tmp_path / "_helpers.py").write_text("this is not a migration\n", encoding="utf-8")
    (tmp_path / "a.py").write_text(
        "revision = 'base'\ndown_revision = None\nasync def upgrade(): pass\nasync def downgrade(): pass\n",
        encoding="utf-8",
    )
    graph = load_migrations(tmp_path)
    assert set(graph.by_revision) == {"base"}


def test_loader_missing_required_global_raises(tmp_path):
    (tmp_path / "a.py").write_text(
        "revision = 'base'\ndown_revision = None\nasync def upgrade(): pass\n",
        encoding="utf-8",
    )
    with pytest.raises(MigrationError, match="missing required global"):
        load_migrations(tmp_path)


def test_loader_cannot_import_when_spec_is_none(tmp_path, monkeypatch):
    (tmp_path / "a.py").write_text(
        "revision = 'base'\ndown_revision = None\nasync def upgrade(): pass\nasync def downgrade(): pass\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(importlib.util, "spec_from_file_location", lambda *a, **k: None)
    with pytest.raises(MigrationError, match="cannot import"):
        load_migrations(tmp_path)


def test_loader_description_from_dated_filename(tmp_path):
    path = tmp_path / "2026_01_02_0304_add_severity.py"
    path.write_text(
        "revision = 'r1'\ndown_revision = None\nasync def upgrade(): pass\nasync def downgrade(): pass\n",
        encoding="utf-8",
    )
    graph = load_migrations(tmp_path)
    assert graph.by_revision["r1"].description == "add severity"


def test_extract_description_falls_back_to_stem(tmp_path):
    path = tmp_path / "plain.py"
    path.write_text("", encoding="utf-8")
    assert _extract_description(path) == "plain"


def test_loader_keeps_explicit_description(tmp_path):
    (tmp_path / "a.py").write_text(
        "revision = 'r1'\ndown_revision = None\ndescription = 'hand written'\n"
        "async def upgrade(): pass\nasync def downgrade(): pass\n",
        encoding="utf-8",
    )
    graph = load_migrations(tmp_path)
    assert graph.by_revision["r1"].description == "hand written"


# ── Revision graph ───────────────────────────────────────────────────
def test_graph_bases_returns_parentless_migrations():
    graph = RevisionGraph.from_migrations(
        [
            _migration("base", None),
            _migration("next", "base"),
        ]
    )
    assert [m.revision for m in graph.bases()] == ["base"]


def test_graph_deadlock_from_disconnected_cycle():
    """A disconnected cycle is not caught by the single-head check: the
    linear chain is walkable, then the leftover cycle has no ready node."""
    graph = RevisionGraph.from_migrations(
        [
            _migration("base", None),
            _migration("x", "y"),
            _migration("y", "x"),
        ]
    )
    with pytest.raises(MigrationGraphError, match="deadlock"):
        graph.chain_from(None)


def test_ancestors_skips_unknown_revision_and_revisits_diamond():
    graph = RevisionGraph.from_migrations(
        [
            _migration("a", None),
            _migration("b", "a"),
            _migration("c", "a"),
            _migration("d", ("b", "c")),
        ]
    )
    assert graph._ancestors("missing") == set()
    assert graph._ancestors("d") == {"a", "b", "c"}


def test_all_ordered_walks_from_base():
    graph = RevisionGraph.from_migrations(
        [
            _migration("base", None),
            _migration("next", "base"),
        ]
    )
    assert [m.revision for m in graph.all_ordered()] == ["base", "next"]


# ── Runner ───────────────────────────────────────────────────────────
def test_truncate_to_target_unknown_raises():
    chain = [_migration("a", None), _migration("b", "a")]
    with pytest.raises(MigrationGraphError, match="not in the pending chain"):
        _truncate_to_target(chain, "zzz")


@pytest.mark.asyncio
async def test_upgrade_truncates_to_intermediate_target(tmp_path):
    graph = RevisionGraph.from_migrations(
        [
            _migration("a", None),
            _migration("b", "a"),
            _migration("c", "b"),
        ]
    )
    state = StateFile(env="dev", jira_url=BASE)
    state_path = tmp_path / "state.yaml"
    engine = _engine()
    try:
        applied = await run_upgrade(engine, state, graph, state_path, target="b")
    finally:
        await engine.close()
    assert [m.revision for m in applied] == ["a", "b"]
    assert state.revision == "b"


@pytest.mark.asyncio
async def test_downgrade_current_revision_not_in_graph_raises(tmp_path):
    graph = RevisionGraph.from_migrations([_migration("a", None)])
    state = StateFile(env="dev", jira_url=BASE, revision="ghost")
    engine = _engine()
    try:
        with pytest.raises(MigrationGraphError, match="not in the migration graph"):
            await run_downgrade(engine, state, graph, tmp_path / "state.yaml", target=None)
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_downgrade_all_the_way_to_base(tmp_path):
    graph = RevisionGraph.from_migrations(
        [
            _migration("a", None),
            _migration("b", "a"),
        ]
    )
    state = StateFile(env="dev", jira_url=BASE, revision="b")
    state_path = tmp_path / "state.yaml"
    engine = _engine()
    try:
        reversed_migrations = await run_downgrade(engine, state, graph, state_path, target=None)
    finally:
        await engine.close()
    assert [m.revision for m in reversed_migrations] == ["b", "a"]
    assert state.revision is None


def test_downgrade_chain_stops_when_parent_missing_from_graph():
    orphan = _migration("child", "missing-parent")
    graph = RevisionGraph(by_revision={"child": orphan})
    chain = _build_downgrade_chain(graph, "child", None)
    assert [m.revision for m in chain] == ["child"]


@pytest.mark.asyncio
async def test_downgrade_merge_reverses_the_other_branch(tmp_path):
    ran: list[str] = []

    def _tracked(revision: str, down_revision: str | tuple[str, ...] | None) -> Migration:
        async def upgrade() -> None:
            ran.append(f"upgrade:{revision}")

        async def downgrade() -> None:
            ran.append(f"downgrade:{revision}")

        return Migration(
            revision=revision,
            down_revision=down_revision,
            description=revision,
            source_path=f"{revision}.py",
            upgrade=upgrade,
            downgrade=downgrade,
        )

    graph = RevisionGraph.from_migrations(
        [
            _tracked("base", None),
            _tracked("left", "base"),
            _tracked("right", "base"),
            _tracked("merge", ("left", "right")),
        ]
    )
    state = StateFile(env="dev", jira_url=BASE, revision="merge")
    state_path = tmp_path / "state.yaml"
    engine = _engine()
    try:
        reversed_migrations = await run_downgrade(engine, state, graph, state_path, target="left")
        assert [m.revision for m in reversed_migrations] == ["merge", "right"]
        assert state.revision == "left"
        ran.clear()
        applied = await run_upgrade(engine, state, graph, state_path)
    finally:
        await engine.close()
    assert [m.revision for m in applied] == ["right", "merge"]
    assert ran == ["upgrade:right", "upgrade:merge"]
    assert state.revision == "merge"


@pytest.mark.asyncio
async def test_upgrade_crash_before_merge_records_both_heads(tmp_path):
    async def boom() -> None:
        raise RuntimeError("merge failed")

    graph = RevisionGraph.from_migrations(
        [
            _migration("base", None),
            _migration("left", "base"),
            _migration("right", "base"),
            Migration(
                revision="merge",
                down_revision=("left", "right"),
                description="merge",
                source_path="merge.py",
                upgrade=boom,
                downgrade=_noop,
            ),
        ]
    )
    state = StateFile(env="dev", jira_url=BASE)
    state_path = tmp_path / "state.yaml"
    engine = _engine()
    try:
        with pytest.raises(RuntimeError, match="merge failed"):
            await run_upgrade(engine, state, graph, state_path)
        on_disk = StateFile.load(state_path)
        assert on_disk.revision is None
        assert on_disk.heads == ["left", "right"]
        graph.by_revision["merge"] = _migration("merge", ("left", "right"))
        applied = await run_upgrade(engine, on_disk, graph, state_path)
    finally:
        await engine.close()
    assert [m.revision for m in applied] == ["merge"]
    assert on_disk.revision == "merge"
    assert on_disk.heads == []


@pytest.mark.asyncio
async def test_downgrade_merge_to_the_other_parent_and_to_base(tmp_path):
    graph = RevisionGraph.from_migrations(
        [
            _migration("base", None),
            _migration("left", "base"),
            _migration("right", "base"),
            _migration("merge", ("left", "right")),
        ]
    )
    state = StateFile(env="dev", jira_url=BASE, revision="merge")
    state_path = tmp_path / "state.yaml"
    engine = _engine()
    try:
        reversed_migrations = await run_downgrade(engine, state, graph, state_path, target="right")
        assert [m.revision for m in reversed_migrations] == ["merge", "left"]
        assert state.revision == "right"
        state.set_applied_heads(("merge",))
        reversed_migrations = await run_downgrade(engine, state, graph, state_path, target=None)
    finally:
        await engine.close()
    assert [m.revision for m in reversed_migrations] == ["merge", "left", "right", "base"]
    assert state.revision is None
    assert state.heads == []


@pytest.mark.asyncio
async def test_downgrade_from_both_branch_heads_reverses_the_unkept_branch(tmp_path):
    graph = RevisionGraph.from_migrations(
        [
            _migration("base", None),
            _migration("left", "base"),
            _migration("right", "base"),
            _migration("merge", ("left", "right")),
        ]
    )
    state = StateFile(env="dev", jira_url=BASE)
    state.set_applied_heads(("left", "right"))
    state_path = tmp_path / "state.yaml"
    engine = _engine()
    try:
        reversed_migrations = await run_downgrade(engine, state, graph, state_path, target="left")
    finally:
        await engine.close()
    assert [m.revision for m in reversed_migrations] == ["right"]
    assert state.revision == "left"


def test_downgrade_chain_deadlocks_on_cycle():
    graph = RevisionGraph(
        by_revision={
            "a": _migration("a", "b"),
            "b": _migration("b", "a"),
        }
    )
    with pytest.raises(MigrationGraphError, match="deadlock"):
        _build_downgrade_chain(graph, ("a",), None)


@pytest.mark.asyncio
async def test_downgrade_unwritable_state_path_fails_before_body(tmp_path):
    graph = RevisionGraph.from_migrations([_migration("a", None)])
    state = StateFile(env="dev", jira_url=BASE, revision="a")
    blocker = tmp_path / "target"
    blocker.write_text("file", encoding="utf-8")
    engine = _engine()
    try:
        from stint import StateFileWriteError

        with pytest.raises(StateFileWriteError):
            await run_downgrade(engine, state, graph, blocker / "nested" / "state.yaml", target=None)
    finally:
        await engine.close()
    assert state.revision == "a"


# ── Context ──────────────────────────────────────────────────────────
def test_get_context_outside_migration_raises():
    with pytest.raises(LookupError, match="must be called from within"):
        get_context()


@pytest.mark.asyncio
async def test_persist_skips_when_state_path_unset(tmp_path):
    state = StateFile(env="dev", jira_url=BASE)
    engine = _engine()
    try:
        ctx = MigrationContext(engine=engine, state=state, direction="upgrade", state_path=None)
        ctx.persist()
        path = tmp_path / "state.yaml"
        ctx.state_path = path
        ctx.persist()
        assert path.exists()
        original = path.read_bytes()
        ctx.persist()
        assert path.read_bytes() == original
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_context_token_round_trip():
    state = StateFile(env="dev", jira_url=BASE)
    engine = _engine()
    try:
        ctx = MigrationContext(engine=engine, state=state, direction="downgrade", state_path=None)
        token = set_context(ctx)
        try:
            assert get_context() is ctx
        finally:
            reset_context(token)
        with pytest.raises(LookupError):
            get_context()
    finally:
        await engine.close()
