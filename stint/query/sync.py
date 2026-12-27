"""Synchronous facade over AsyncSession for users who don't want asyncio.

  from stint import Session, create_engine, StateFile, PATAuth, select

  state = StateFile.load("state/dev.yaml")
  engine = create_engine("jira_cloud+https://...", auth=APITokenAuth(email, token))

  with Session(engine, state) as session:
      bug = session.get(Bug, "PLAT-1")
      bug.severity = "S1"
      session.commit()

Session owns a private asyncio event loop and runs AsyncSession on it. The
engine's httpx2 client binds to that loop on first I/O, so by default closing
the Session also closes the engine. ``close_engine=False`` keeps the engine's
client *open* — but its connection pool stays bound to the Session's now-closed
loop, so the pool can never serve I/O again: a later ``Session(engine, ...)``
raises a precise error, not a raw httpx2 ``RuntimeError``. The only thing
``close_engine=False`` enables is closing the engine yourself afterwards via
``asyncio.run(engine.close())``.

The same bound-loop refusal applies when a previous ``AsyncSession`` left
keep-alive connections on a loop that has since closed, and when the engine's
HTTP client is already closed.

Refuses to construct inside a running event loop. Inside async code, use
AsyncSession directly.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from stint.query.session import (
    AsyncSession,
    Attachment,
    ChangeItem,
    Comment,
    CommitResult,
    IssueLink,
    Transition,
)

if TYPE_CHECKING:
    from stint.engine import Engine
    from stint.query.select import Select
    from stint.schema.issuetype import IssueType
    from stint.state.file import StateFile

M = TypeVar("M", bound="IssueType")


def _connection_bound_loop(conn: object) -> asyncio.AbstractEventLoop | None:
    """Event loop a pooled httpcore2 connection is bound to, if we can see it."""
    inner = getattr(conn, "_connection", None)
    stream = getattr(inner, "_network_stream", None)
    anyio_stream = getattr(stream, "_stream", None)
    transport = getattr(anyio_stream, "_transport", None)
    loop = getattr(transport, "_loop", None)
    return loop if isinstance(loop, asyncio.AbstractEventLoop) else None


def _pool_bound_loop(engine: Any) -> asyncio.AbstractEventLoop | None:
    """Loop of the first pooled connection that still names one, else None."""
    transport = getattr(engine.client._client, "_transport", None)
    pool = getattr(transport, "_pool", None)
    connections = getattr(pool, "connections", ()) or ()
    for conn in connections:
        loop = _connection_bound_loop(conn)
        if loop is not None:
            return loop
    return None


class Session:
    """Sync facade. Same surface as AsyncSession minus the ``await``."""

    def __init__(
        self,
        engine: Engine,
        state: StateFile,
        *,
        close_engine: bool = True,
    ) -> None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            raise RuntimeError(
                "Session cannot be created inside a running event loop. Use AsyncSession directly in async code."
            )
        if engine.client._client.is_closed:
            raise RuntimeError("this engine's HTTP client is closed. Create a fresh engine before opening a Session.")
        if engine._pool_loop_orphaned:
            # L12: a previous Session with close_engine=False died with the
            # engine's connection pool still bound to its (now closed) loop.
            # Any further I/O on that pool raises a raw
            # ``RuntimeError: Event loop is closed`` from inside httpx2 — say
            # so here instead of letting that escape at first request time.
            raise RuntimeError(
                "this engine's connection pool was bound to a Session that "
                "used close_engine=False, whose event loop is now closed. "
                "The pool cannot serve I/O again on a new loop. Its client "
                "can still be closed with asyncio.run(engine.close()); to "
                "keep using synchronous sessions, create a fresh engine."
            )
        bound = _pool_bound_loop(engine)
        if bound is not None:
            # Keep-alive connections from a previous AsyncSession (or any
            # other loop) cannot move onto this Session's private loop.
            state_word = "closed" if bound.is_closed() else "still running"
            raise RuntimeError(
                "this engine's connection pool is bound to an event loop "
                f"that is {state_word}. The pool cannot serve I/O on a new "
                "loop. Create a fresh engine before opening a Session."
            )
        self._loop = asyncio.new_event_loop()
        self._async = AsyncSession(engine, state)
        self._engine = engine
        self._close_engine = close_engine
        self._closed = False

    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeError("Session is closed.")

    def _run(self, coro: Any) -> Any:
        if self._closed:
            coro.close()
            raise RuntimeError("Session is closed.")
        return self._loop.run_until_complete(coro)

    # ── Pass-through accessors ──────────────────────────────────────
    @property
    def engine(self) -> Engine:
        return self._async.engine

    @property
    def state(self) -> StateFile:
        return self._async.state

    # ── Reads ────────────────────────────────────────────────────────
    def get(self, model: type[M], key: str, *, fresh: bool = False) -> M | None:
        return self._run(self._async.get(model, key, fresh=fresh))

    def get_raw(self, key: str) -> dict[str, Any]:
        """Fetch the raw issue JSON (all fields), bypassing model hydration.

        Escape hatch for shapes the typed models flatten — e.g. the
        original ADF document behind ``description``/``environment``
        (``issue["fields"]["description"]``), changelog, or plugin fields.
        The typed path: ``get(Model, key)``.
        """
        return self._run(self._async.get_raw(key))

    def scalars(self, stmt: Select[M]) -> list[M]:
        return self._run(self._async.scalars(stmt))

    # ── Writes ───────────────────────────────────────────────────────
    def add(self, instance: IssueType, *, project: str | None = None) -> None:
        self._ensure_open()
        self._async.add(instance, project=project)

    def delete(self, instance: IssueType) -> None:
        self._ensure_open()
        self._async.delete(instance)

    def commit(self) -> list[CommitResult]:
        return self._run(self._async.commit())

    # ── Workflow transitions ─────────────────────────────────────────
    def available_transitions(self, issue: IssueType | str) -> list[Transition]:
        return self._run(self._async.available_transitions(issue))

    def transition(
        self,
        issue: IssueType | str,
        *,
        to_status: str | None = None,
        transition_id: str | None = None,
        resolution: str | None = None,
        fields: dict[str, Any] | None = None,
    ) -> None:
        self._run(
            self._async.transition(
                issue,
                to_status=to_status,
                transition_id=transition_id,
                resolution=resolution,
                fields=fields,
            )
        )

    # ── Comments ─────────────────────────────────────────────────────
    def add_comment(self, issue: IssueType | str, body: str | dict[str, Any]) -> Comment:
        return self._run(self._async.add_comment(issue, body))

    def comments(self, issue: IssueType | str) -> list[Comment]:
        return self._run(self._async.comments(issue))

    def delete_comment(self, issue: IssueType | str, comment_id: str) -> None:
        self._run(self._async.delete_comment(issue, comment_id))

    # ── Changelog ────────────────────────────────────────────────────
    def changelog(self, issue: IssueType | str) -> list[ChangeItem]:
        """Collect the issue's field changes. AsyncSession yields these as
        an async iterator; the sync facade returns the full list."""

        async def _collect() -> list[ChangeItem]:
            return [item async for item in self._async.changelog(issue)]

        return self._run(_collect())

    # ── Attachments ──────────────────────────────────────────────────
    def attach(
        self,
        issue: IssueType | str,
        file: str | Path | bytes,
        *,
        filename: str | None = None,
    ) -> Attachment:
        return self._run(self._async.attach(issue, file, filename=filename))

    def attachments(self, issue: IssueType | str) -> list[Attachment]:
        return self._run(self._async.attachments(issue))

    def download_attachment(self, attachment_id: str) -> bytes:
        return self._run(self._async.download_attachment(attachment_id))

    def delete_attachment(self, attachment_id: str) -> None:
        self._run(self._async.delete_attachment(attachment_id))

    def replace_attachment(
        self,
        issue: IssueType | str,
        file: str | Path | bytes,
        *,
        filename: str | None = None,
    ) -> Attachment:
        return self._run(self._async.replace_attachment(issue, file, filename=filename))

    # ── Issue links ──────────────────────────────────────────────────
    def link(self, source: IssueType | str, target: IssueType | str, *, link_type: str) -> None:
        self._run(self._async.link(source, target, link_type=link_type))

    def links(self, issue: IssueType | str) -> list[IssueLink]:
        return self._run(self._async.links(issue))

    def unlink(self, link_id: str) -> None:
        self._run(self._async.unlink(link_id))

    # ── Lifecycle ────────────────────────────────────────────────────
    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self._close_engine:
                self._loop.run_until_complete(self._engine.close())
            else:
                # L12: the engine survives, but its connection pool's loop
                # does not — every pooled connection is now unusable. Record
                # that so future Sessions raise a precise error instead of
                # ``RuntimeError: Event loop is closed`` from inside httpx2.
                self._engine._pool_loop_orphaned = True
        finally:
            self._loop.close()

    def __enter__(self) -> Session:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
