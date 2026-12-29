"""Live ORM exercises for throwaway company-managed and team-managed projects."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, date, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

from stint import (
    APITokenAuth,
    AsyncSession,
    Session,
    StateFile,
    adf,
    and_,
    create_engine,
    not_,
    or_,
    select,
)
from stint.autogen.loader import load_schema_module
from stint.engine import Engine
from stint.exceptions import NotFoundError, PartialCommitError, PermissionError
from stint.registry import registry
from tests.integration.capabilities import note_limit
from tests.integration.credentials import JiraCredentials
from tests.integration.throwaway import ThrowawayIds, delete_quietly


def load_throwaway_schema(schema: Path) -> ModuleType:
    """Import a generated schema file into a fresh process registry."""
    registry.reset()
    return load_schema_module(str(schema))


def is_delete_permission_failure(exc: BaseException) -> bool:
    """True when commit failed only because DELETE_ISSUES is missing."""
    if isinstance(exc, PermissionError):
        return True
    if isinstance(exc, PartialCommitError):
        return bool(exc.failures) and all(
            result.operation == "delete" and isinstance(result.error, PermissionError) for result in exc.failures
        )
    return False


def _note_missing_delete() -> None:
    note_limit("company-managed DELETE_ISSUES is not granted; leftover issues are removed by deleting the project")


async def _await_async_keys(session: AsyncSession, stmt: Any, keys: set[str]) -> list[Any]:
    """Retry select until Jira search indexes the new issues."""
    rows: list[Any] = []
    for _ in range(20):
        rows = list(await session.scalars(stmt))
        if keys <= {row.key for row in rows}:
            return rows
        await asyncio.sleep(1)
    found = [getattr(row, "key", None) for row in rows]
    raise AssertionError(f"select did not return {sorted(keys)}; got {found}")


def _await_sync_keys(session: Session, stmt: Any, keys: set[str]) -> list[Any]:
    """Retry a sync select until Jira search indexes the new issues."""
    rows: list[Any] = []
    for _ in range(20):
        rows = list(session.scalars(stmt))
        if keys <= {row.key for row in rows}:
            return rows
        time.sleep(1)
    found = [getattr(row, "key", None) for row in rows]
    raise AssertionError(f"select did not return {sorted(keys)}; got {found}")


async def exercise_cmp_orm(
    engine: Engine,
    *,
    schema: Path,
    state_path: Path,
    ids: ThrowawayIds,
    credentials: JiraCredentials,
    extra_fields: bool,
    workflow: bool,
) -> None:
    """Run the documented data-plane surface against a live CMP project."""
    module = load_throwaway_schema(schema)
    model = module.ThrowawayType
    state = StateFile.load(state_path)
    marker = f"orm-{ids.marker}"
    created_keys: list[str] = []
    try:
        async with AsyncSession(engine, state) as session:
            first = model(summary=f"{marker} one", description="first throwaway")
            second = model(summary=f"{marker} two", description="second throwaway")
            if extra_fields:
                _fill_safe_fields(first, ids, credentials.email)
                _fill_safe_fields(second, ids, credentials.email)
            session.add(first)
            session.add(second)
            results = await session.commit()
            assert all(result.success for result in results)
            assert first.key
            assert second.key
            created_keys.extend([first.key, second.key])

            fetched = await session.get(model, first.key, fresh=True)
            assert fetched is not None
            assert fetched.summary == first.summary
            if extra_fields:
                assert fetched.note == first.note
                assert fetched.severity == "S1"

            raw = await session.get_raw(first.key)
            assert raw.get("key") == first.key

            matched = await _await_async_keys(
                session,
                select(model).where(model.c.summary == first.summary).order_by(model.c.created, "DESC").limit(5),
                {first.key},
            )
            assert any(row.key == first.key for row in matched)

            combined = await _await_async_keys(
                session,
                select(model).where(
                    or_(
                        model.c.summary == first.summary,
                        and_(model.c.summary == second.summary, not_(model.c.summary == "missing")),
                    )
                ),
                {first.key, second.key},
            )
            keys = {row.key for row in combined}
            assert first.key in keys
            assert second.key in keys

            fetched.note = f"{marker} updated"
            if extra_fields:
                fetched.severity = "S2"
                fetched.area = "updated area"
            await session.commit()
            reread = await session.get(model, first.key, fresh=True)
            assert reread is not None
            assert reread.note == f"{marker} updated"

            transitions = await session.available_transitions(reread)
            assert transitions
            target = _transition_target(transitions, ids, workflow=workflow)
            if target:
                await session.transition(reread, to_status=target)

            comment = await session.add_comment(reread, f"{marker} comment")
            listed = await session.comments(reread)
            assert any(item.id == comment.id for item in listed)
            adf_comment = await session.add_comment(reread, adf.doc(adf.paragraph(adf.text(f"{marker} adf"))))
            await session.delete_comment(reread, adf_comment.id)
            await session.delete_comment(reread, comment.id)

            attached = await session.attach(reread, b"stint integration attachment\n", filename=f"{ids.marker}.txt")
            names = {item.filename for item in await session.attachments(reread)}
            assert attached.filename in names
            downloaded = await session.download_attachment(attached.id)
            assert downloaded.startswith(b"stint integration attachment")
            await session.delete_attachment(attached.id)

            await session.link(first, second, link_type="Relates")
            links = await session.links(first)
            assert any(link.other_key == second.key for link in links)
            for link in links:
                if link.other_key == second.key:
                    await session.unlink(link.id)

            changes = [item async for item in session.changelog(reread)]
            assert changes

            session.delete(first)
            session.delete(second)
            try:
                await session.commit()
                created_keys.clear()
            except (PermissionError, PartialCommitError) as exc:
                # Session.commit wraps the 403 in PartialCommitError.
                # Company-managed DELETE_ISSUES may still be missing; project
                # delete in the caller removes leftover issues.
                if not is_delete_permission_failure(exc):
                    raise
                _note_missing_delete()
    finally:
        for key in created_keys:
            await delete_quietly(lambda k=key: engine.dialect.delete_issue(k))

    await asyncio.to_thread(_sync_session_roundtrip, schema, state_path, credentials, ids, extra_fields)


async def exercise_tmp_orm(
    engine: Engine,
    *,
    schema: Path,
    state_path: Path,
    ids: ThrowawayIds,
) -> None:
    """Run select/write/delete against a live team-managed project."""
    module = load_throwaway_schema(schema)
    model = module.ThrowawayType
    state = StateFile.load(state_path)
    marker = f"tmp-orm-{ids.marker}"
    created_key: str | None = None
    deleted = False
    try:
        async with AsyncSession(engine, state) as session:
            issue = model(summary=marker, note=f"{marker} note")
            if hasattr(model, "severity"):
                issue.severity = "S1"
            session.add(issue, project=ids.key)
            results = await session.commit()
            assert all(result.success for result in results)
            assert issue.key
            created_key = issue.key
            fetched = await session.get(model, issue.key, fresh=True)
            assert fetched is not None
            assert fetched.summary == marker
            rows = await _await_async_keys(
                session,
                select(model).where(model.c.summary == marker).limit(5),
                {issue.key},
            )
            assert any(row.key == issue.key for row in rows)
            fetched.note = f"{marker} updated"
            await session.commit()
            session.delete(fetched)
            await session.commit()
            deleted = True
            gone = await session.get(model, issue.key, fresh=True)
            assert gone is None
    finally:
        if created_key and not deleted:
            leftover = created_key
            await delete_quietly(lambda: engine.dialect.delete_issue(leftover))


def _fill_safe_fields(issue: Any, ids: ThrowawayIds, email: str) -> None:
    """Set custom fields that do not need extra tenant objects."""
    issue.note = f"{ids.marker} note"
    issue.area = f"{ids.marker} area"
    issue.severity = "S1"
    issue.multi = ["alpha"]
    issue.radio = "red"
    issue.checks = ["one"]
    issue.cascade = ("Parent", "Child")
    issue.points = 3
    issue.due = date(2026, 12, 28)
    issue.when = datetime(2026, 12, 28, 12, 0, 0, tzinfo=UTC)
    issue.owner = email
    issue.watchers = [email]
    issue.homepage = "https://example.com/stint"
    issue.tags = [f"stint-{ids.marker}"]
    issue.project_pick = ids.key


def _transition_target(transitions: list[Any], ids: ThrowawayIds, *, workflow: bool) -> str | None:
    if workflow:
        wanted = ids.status_doing
        for transition in transitions:
            if transition.to_status == wanted:
                return wanted
    for transition in transitions:
        if transition.to_status:
            return str(transition.to_status)
    return None


def _sync_session_roundtrip(
    schema: Path,
    state_path: Path,
    credentials: JiraCredentials,
    ids: ThrowawayIds,
    extra_fields: bool,
) -> None:
    """Exercise the sync Session facade on a fresh engine and event loop."""
    module = load_throwaway_schema(schema)
    model = module.ThrowawayType
    state = StateFile.load(state_path)
    engine = create_engine(
        credentials.engine_url,
        auth=APITokenAuth(email=credentials.email, token=credentials.token),
    )
    marker = f"sync-{ids.marker}"
    created_key: str | None = None
    try:
        with Session(engine, state) as session:
            issue = model(summary=marker)
            if extra_fields:
                issue.note = marker
            session.add(issue)
            results = session.commit()
            assert all(result.success for result in results)
            assert issue.key
            created_key = issue.key
            fetched = session.get(model, issue.key, fresh=True)
            assert fetched is not None
            assert fetched.summary == marker
            rows = _await_sync_keys(
                session,
                select(model).where(model.c.summary == marker).limit(5),
                {issue.key},
            )
            assert any(row.key == issue.key for row in rows)
            comment = session.add_comment(fetched, f"{marker} comment")
            session.delete_comment(fetched, comment.id)
            session.delete(fetched)
            try:
                session.commit()
                created_key = None
            except (PermissionError, PartialCommitError) as exc:
                if not is_delete_permission_failure(exc):
                    raise
                _note_missing_delete()
    finally:
        if created_key:
            try:
                engine_cleanup = create_engine(
                    credentials.engine_url,
                    auth=APITokenAuth(email=credentials.email, token=credentials.token),
                )
                asyncio.run(_delete_issue(engine_cleanup, created_key))
            except (NotFoundError, PermissionError):
                pass


async def _delete_issue(engine: Engine, key: str) -> None:
    async with engine:
        await delete_quietly(lambda: engine.dialect.delete_issue(key))
