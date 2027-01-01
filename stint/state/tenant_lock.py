"""Optional tenant-side advisory lock stored as a Jira entity property.

The local ``StateLock`` serializes processes on one machine. This lock uses
the tenant as the coordination point so ``upgrade``, ``downgrade``, ``stamp``,
and ``apply`` can serialize across machines.

The marker lives on a global issue type: every Cloud tenant ships those
types before any project exists, and issue-type properties are tenant-wide.
The property key is ``stint.apply.lock``. Jira entity-property writes are
last-write-wins, so acquire writes a unique token and reads it back; a
mismatched token means another writer won the race.

This lock is advisory and opt-in (CLI ``--tenant-lock``). It does not
replace CI-on-``main`` as the supported multi-writer pattern. A crashed
holder leaves the property in place until ``--force-unlock``; remote PIDs
cannot be probed the way a same-host local lock can.
"""

from __future__ import annotations

import os
import socket
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Any

from stint.client.http import JiraHTTPClient
from stint.exceptions import ConfigurationError, NotFoundError
from stint.state.lock import StateLock, StateLockError

PROPERTY_KEY = "stint.apply.lock"
_API_ROOT = "/rest/api/3"
_ISSUE_TYPES_PATH = f"{_API_ROOT}/issuetype"


def _property_path(issue_type_id: str) -> str:
    return f"{_API_ROOT}/issuetype/{issue_type_id}/properties/{PROPERTY_KEY}"


def _is_global_issue_type(entry: dict[str, Any]) -> bool:
    scope = entry.get("scope")
    if scope is None:
        return True
    if isinstance(scope, dict):
        kind = str(scope.get("type") or "").upper()
        return kind in ("", "GLOBAL")
    return False


def _issue_type_sort_key(entry: dict[str, Any]) -> tuple[int, str]:
    raw = str(entry.get("id") or "")
    try:
        return (int(raw), raw)
    except ValueError:
        return (10**18, raw)


def choose_lock_issue_type_id(payload: object) -> str:
    """Pick a stable global issue type id to hold the tenant lock property."""
    if not isinstance(payload, list):
        raise StateLockError(f"GET {_ISSUE_TYPES_PATH} returned non-list: {type(payload).__name__}")
    typed = [entry for entry in payload if isinstance(entry, dict) and entry.get("id")]
    if not typed:
        raise StateLockError("tenant lock needs at least one Jira issue type to store the lock marker")
    global_types = [entry for entry in typed if _is_global_issue_type(entry)]
    chosen = min(global_types or typed, key=_issue_type_sort_key)
    return str(chosen["id"])


def _holder_text(value: object) -> str:
    if isinstance(value, dict):
        parts = [f"{key}={value[key]}" for key in ("hostname", "pid", "acquired_at", "token", "env") if key in value]
        if parts:
            return "; ".join(parts)
        return str(value)
    if value is None:
        return "(empty tenant lock)"
    return str(value)


def _token_of(value: object) -> str | None:
    if isinstance(value, dict):
        token = value.get("token")
        if isinstance(token, str) and token:
            return token
    return None


class TenantLock:
    """Async context manager. Acquire on enter, release on exit."""

    def __init__(self, client: JiraHTTPClient, *, force_unlock: bool = False, env: str | None = None) -> None:
        self.client = client
        self.force_unlock = force_unlock
        self.env = env
        self.issue_type_id: str | None = None
        self._token: str | None = None

    async def acquire(self) -> None:
        issue_type_id = choose_lock_issue_type_id(await self.client.get_json(_ISSUE_TYPES_PATH))
        path = _property_path(issue_type_id)
        if self.force_unlock:
            await _delete_property(self.client, path)
        existing = await _read_property(self.client, path)
        if existing is not None:
            raise StateLockError(
                f"tenant is locked by {_holder_text(existing)}. "
                f"Pass --force-unlock to break a tenant lock that is stuck."
            )
        token = uuid.uuid4().hex
        record = {
            "hostname": socket.gethostname(),
            "pid": os.getpid(),
            "acquired_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "token": token,
        }
        if self.env:
            record["env"] = self.env
        await self.client.put_json(path, json=record)
        try:
            confirmed = await _read_property(self.client, path)
        except Exception:
            self.issue_type_id = issue_type_id
            self._token = token
            await self.release()
            raise
        if _token_of(confirmed) != token:
            raise StateLockError(
                f"tenant lock race lost; holder is {_holder_text(confirmed)}. Retry after the other apply finishes."
            )
        self.issue_type_id = issue_type_id
        self._token = token

    async def release(self) -> None:
        """Delete the property only if it still carries this holder's token."""
        issue_type_id = self.issue_type_id
        token = self._token
        self.issue_type_id = None
        self._token = None
        if issue_type_id is None or token is None:
            return
        path = _property_path(issue_type_id)
        current = await _read_property(self.client, path)
        if current is None or _token_of(current) != token:
            return
        await _delete_property(self.client, path)

    async def __aenter__(self) -> TenantLock:
        await self.acquire()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.release()


async def _read_property(client: JiraHTTPClient, path: str) -> object | None:
    try:
        payload = await client.get_json(path)
    except NotFoundError:
        return None
    if isinstance(payload, dict) and "value" in payload:
        return payload["value"]
    return payload


async def _delete_property(client: JiraHTTPClient, path: str) -> None:
    try:
        await client.delete(path)
    except NotFoundError:
        return


@asynccontextmanager
async def hold_apply_locks(
    state_path: str | Path,
    *,
    force_unlock: bool = False,
    tenant_lock: bool = False,
    client: JiraHTTPClient | None = None,
    env: str | None = None,
) -> AsyncIterator[None]:
    """Hold the local state lock, and the tenant lock when requested.

    The local lock is taken first so a same-machine waiter fails without a
    Jira round-trip. The tenant lock is released first so a remote waiter
    can proceed while this process still holds the local file.
    """
    local = StateLock(state_path, force_unlock=force_unlock)
    local.acquire()
    remote: TenantLock | None = None
    try:
        if tenant_lock:
            if client is None:
                raise ConfigurationError("--tenant-lock requires a Jira connection")
            remote = TenantLock(client, force_unlock=force_unlock, env=env)
            await remote.acquire()
        yield
    finally:
        if remote is not None:
            await remote.release()
        local.release()
