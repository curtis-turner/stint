"""Fail the Nth HTTP call, then re-run the migration.

The failed call still reaches the mock server, then raises
``TransportError``. That is the crash-after-commit case resume safety
has to survive: Jira kept the write, and the next run must converge.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from stint.engine import Engine
from stint.exceptions import TransportError
from stint.migrations.base import RevisionGraph
from stint.migrations.runner import downgrade as run_downgrade
from stint.migrations.runner import upgrade as run_upgrade
from stint.state.file import StateFile


def _load_state_if_present(state_path: str | Path, fallback: StateFile) -> StateFile:
    if Path(state_path).exists():
        return StateFile.load(state_path)
    return fallback


class FailNthHttp:
    """Count HTTP calls on ``engine.client`` and fail call ``n``.

    ``n=None`` counts without failing, so a test can record the call log
    of a successful run and then pick the crash point.
    """

    def __init__(self, engine: Engine, n: int | None) -> None:
        if n is not None and n < 1:
            raise ValueError("n must be >= 1")
        self.engine = engine
        self.n = n
        self.calls = 0
        self.log: list[tuple[str, str]] = []
        self._orig: Any = None

    def __enter__(self) -> FailNthHttp:
        client = self.engine.client
        self._orig = client._send_with_retry
        orig = self._orig
        helper = self

        async def wrapped(method: str, path: str, **kwargs: Any) -> Any:
            helper.calls += 1
            helper.log.append((method, str(path)))
            response = await orig(method, path, **kwargs)
            if helper.n is not None and helper.calls == helper.n:
                raise TransportError(
                    f"injected failure on HTTP call {helper.n}: {method} {path}",
                    status_code=599,
                )
            return response

        client._send_with_retry = wrapped  # type: ignore[method-assign]
        return self

    def __exit__(self, *_exc: object) -> None:
        if self._orig is not None:
            self.engine.client._send_with_retry = self._orig  # type: ignore[method-assign]
            self._orig = None


def call_index(log: list[tuple[str, str]], *, method: str, path_contains: str) -> int:
    """1-based index of the first logged call matching ``method`` and path."""
    for index, (seen_method, path) in enumerate(log, start=1):
        if seen_method == method and path_contains in path:
            return index
    raise AssertionError(f"no {method} call containing {path_contains!r} in {log!r}")


async def record_upgrade_http_log(
    engine: Engine,
    state: StateFile,
    graph: RevisionGraph,
    state_path: str | Path,
) -> list[tuple[str, str]]:
    """Run upgrade with counting only and return the HTTP call log."""
    probe = FailNthHttp(engine, None)
    with probe:
        await run_upgrade(engine, state, graph, state_path)
    return list(probe.log)


async def upgrade_failing_nth_then_rerun(
    engine: Engine,
    state: StateFile,
    graph: RevisionGraph,
    state_path: str | Path,
    n: int,
) -> StateFile:
    """Upgrade, fail HTTP call ``n``, reload state from disk, upgrade again."""
    with FailNthHttp(engine, n):
        with pytest.raises(TransportError, match="injected failure"):
            await run_upgrade(engine, state, graph, state_path)
    resumed = _load_state_if_present(state_path, state)
    await run_upgrade(engine, resumed, graph, state_path)
    return resumed


async def downgrade_failing_nth_then_rerun(
    engine: Engine,
    state: StateFile,
    graph: RevisionGraph,
    state_path: str | Path,
    n: int,
    *,
    target: str | None,
) -> StateFile:
    """Downgrade, fail HTTP call ``n``, reload state from disk, downgrade again."""
    with FailNthHttp(engine, n):
        with pytest.raises(TransportError, match="injected failure"):
            await run_downgrade(engine, state, graph, state_path, target=target)
    resumed = _load_state_if_present(state_path, state)
    await run_downgrade(engine, resumed, graph, state_path, target=target)
    return resumed
