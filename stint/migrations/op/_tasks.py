"""Jira task polling helpers."""

from __future__ import annotations

import asyncio
import time
from typing import Any

from stint.dialects.base import CmpDialect
from stint.migrations.exceptions import MigrationError

_TASK_POLL_TIMEOUT = 600.0
_ASSOCIATE_POLL_DELAY = 2.0
_TASK_IN_PROGRESS = frozenset({"ENQUEUED", "RUNNING", "CANCEL_REQUESTED"})
_TASK_TERMINAL_FAILURE = frozenset({"FAILED", "CANCELLED", "KILLED", "ERROR", "DEAD"})


def _task_status(task: dict[str, Any]) -> str | None:
    """Uppercased task status, or None when the bean omitted it."""
    raw = task.get("status")
    if raw is None or raw == "":
        return None
    return str(raw).upper()


async def _await_task(dialect: CmpDialect, task: Any, what: str) -> dict[str, Any]:
    """Poll a Jira task bean until COMPLETE, a terminal failure, or timeout.

    Missing status is not treated as COMPLETE. CANCEL_REQUESTED stays in
    progress until the task reaches CANCELLED or another terminal state.
    The deadline is wall-clock so a scheme switch that migrates issues can
    outlast the old 60s attempt cap.
    """
    if not isinstance(task, dict):
        return {}
    # Read through the package so tests can still patch ``op._TASK_POLL_TIMEOUT``.
    from stint.migrations import op as op_pkg

    poll_timeout = op_pkg._TASK_POLL_TIMEOUT
    poll_delay = op_pkg._ASSOCIATE_POLL_DELAY
    deadline = time.monotonic() + poll_timeout
    poll_path = task.get("self") or task.get("location")
    while True:
        status = _task_status(task)
        if status == "COMPLETE":
            return task
        if status in _TASK_TERMINAL_FAILURE:
            raise MigrationError(f"{what} task failed: {str(task)[:300]}")
        if not poll_path:
            detail = status or "no status"
            raise MigrationError(
                f"{what} is not complete ({detail}) and the response carries no "
                f"self/location link to poll; the task status must be checked "
                f"manually: {str(task)[:300]}"
            )
        if status is not None and status not in _TASK_IN_PROGRESS:
            raise MigrationError(f"{what} task failed: unexpected status {status}: {str(task)[:300]}")
        if time.monotonic() >= deadline:
            raise MigrationError(
                f"{what} task did not finish within {poll_timeout:.0f}s; check its "
                f"status at {poll_path} and re-run the migration if it failed."
            )
        await asyncio.sleep(poll_delay)
        nxt = await dialect.client.get_json(str(poll_path))
        if isinstance(nxt, dict):
            task = nxt


async def _await_security_task(dialect: CmpDialect, task: Any) -> None:
    """Poll an associate task bean to a terminal state, bounded."""
    await _await_task(dialect, task, "security-scheme association")


async def _await_notification_task(dialect: CmpDialect, task: Any) -> None:
    """Poll a notification-scheme bind only when Jira returned a task.

    A synchronous project PUT returns the project body, which has ``self``
    and ``key`` and no ``status``. ``_await_task`` treats a body with
    ``self`` and no status as a broken task, so a project response must
    return here instead of being polled.
    """
    if not isinstance(task, dict) or not task:
        return
    if task.get("status") or task.get("location"):
        await _await_task(dialect, task, "notification-scheme association")
        return
    if "key" in task:
        return
    if task.get("self"):
        await _await_task(dialect, task, "notification-scheme association")


# ── Workflows / workflow schemes ─────────────────────────────────────
async def _await_workflow_task(dialect: CmpDialect, task: Any, what: str) -> dict[str, Any]:
    """Poll a workflow-family task bean to a terminal state, bounded."""
    return await _await_task(dialect, task, what)


__all__ = [
    "_ASSOCIATE_POLL_DELAY",
    "_TASK_IN_PROGRESS",
    "_TASK_POLL_TIMEOUT",
    "_TASK_TERMINAL_FAILURE",
    "_await_notification_task",
    "_await_security_task",
    "_await_task",
    "_await_workflow_task",
    "_task_status",
]
