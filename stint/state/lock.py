"""Advisory cross-process lock on a state file.

Implementation: atomic creation of ``<state>.lock`` containing the holder's
hostname, PID, acquired-at timestamp, and a random ownership token.
``os.open(..., O_CREAT|O_EXCL)`` is atomic on POSIX and on Windows for local
filesystems, so two processes racing for the same lock have exactly one
winner. The winner keeps the O_EXCL file descriptor open for the life of the
lock and uses it as the ownership proof: ``release()`` first verifies that
the on-disk lock file is still the one *this* holder created (same
device/inode pair as the retained fd) before unlinking. So the documented
stale-lock workflow — a crashed holder, or ``--force-unlock`` — cannot be
broken by the old holder's waking ``release()`` deleting the *new* holder's
lock. Likewise, a failed write in ``acquire()`` removes the fresh (empty)
lock file instead of stranding a lockout that only manual deletion can
clear.

Stale detection: a lock whose hostname is this machine (or a legacy lock
with no hostname) and whose PID is no longer running is reclaimed
automatically. A lock recorded on another host is left alone, because this
process cannot tell whether that PID is still alive. ``force_unlock=True``
(CLI ``--force-unlock``) breaks any existing lock, live or remote.

Limitations:
  - PID reuse can make a dead holder look alive until that PID exits.
  - Not safe across NFS without leases; the typical state file lives in a
    local git checkout, which is fine.
  - The lock is local. It does not serialize applies on different machines.
    Optional cross-machine serialization is ``--tenant-lock`` (see
    ``stint.state.tenant_lock``).
"""

from __future__ import annotations

import os
import socket
import uuid
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType

from stint.exceptions import StintError

_ACQUIRE_ATTEMPTS = 8


class StateLockError(StintError):
    """Raised when the state file lock cannot be acquired."""


@dataclass(frozen=True)
class _LockRecord:
    hostname: str | None
    pid: int | None
    raw: str


class StateLock:
    """Context manager. Acquire on enter, release on exit. ``acquire()`` /
    ``release()`` also exposed for explicit use."""

    def __init__(self, state_path: str | Path, *, force_unlock: bool = False) -> None:
        self.state_path = Path(state_path)
        self.lock_path = self.state_path.with_suffix(self.state_path.suffix + ".lock")
        self.force_unlock = force_unlock
        self._fd: int | None = None

    def acquire(self) -> None:
        if self.force_unlock:
            _break_lock(self.lock_path)
        fd: int | None = None
        for _ in range(_ACQUIRE_ATTEMPTS):
            try:
                fd = os.open(
                    self.lock_path,
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                    0o600,
                )
                break
            except FileExistsError:
                if _try_reclaim_stale(self.lock_path):
                    continue
                holder = _read_holder(self.lock_path)
                raise StateLockError(
                    f"state file {self.state_path!s} is locked by {holder}. "
                    f"If that process is gone on this host, retry and stint will reclaim "
                    f"the stale lock. Pass --force-unlock to break a lock that still looks live."
                ) from None
        if fd is None:
            holder = _read_holder(self.lock_path)
            raise StateLockError(
                f"state file {self.state_path!s} is locked by {holder}. "
                f"Could not acquire the lock after reclaiming a stale holder. "
                f"Pass --force-unlock if the lock is stuck."
            )
        token = uuid.uuid4().hex
        body = (
            f"hostname={socket.gethostname()}\n"
            f"pid={os.getpid()}\n"
            f"acquired_at={datetime.now(UTC).isoformat(timespec='seconds')}\n"
            f"token={token}\n"
        ).encode()
        try:
            os.write(fd, body)
            os.fsync(fd)
        except OSError:
            # A stranded empty lock file means every future acquire fails
            # with "locked" until someone deletes the file by hand. Remove
            # the just-created file: the O_EXCL creation that produced it
            # is ours by definition, so a best-effort unlink is safe.
            os.close(fd)
            with suppress(OSError):
                os.unlink(self.lock_path)
            raise
        self._fd = fd  # kept open as the ownership proof for release()

    def release(self) -> None:
        """Remove the lock file — but only if it is still ours.

        The on-disk file may no longer be ours: a stale reclaim or
        ``--force-unlock`` can replace it, and a new holder then acquires.
        Unlinking unconditionally would let the waking old holder destroy
        the new holder's lock and let a third process acquire while the new
        holder is still writing. So verify that the lock file is the same
        inode as the O_EXCL fd this holder created before removing it. If
        the file is gone, or is a different holder's, leave it alone.
        """
        fd = self._fd
        self._fd = None
        if fd is None:
            # Never acquired (or already released): nothing we can prove
            # ownership of, so nothing to remove.
            return
        ours = _lock_file_is_ours(self.lock_path, fd)
        with suppress(OSError):
            os.close(fd)
        if ours:
            with suppress(OSError):
                os.unlink(self.lock_path)

    def __enter__(self) -> StateLock:
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()


def _lock_file_is_ours(lock_path: Path, fd: int) -> bool:
    """True if the on-disk lock file is the one this holder created.

    Compares the device/inode pair of the on-disk file against the retained
    O_EXCL fd. A replacement by another holder (or a stale reclaim) always
    yields a different inode, so this closes the delete-and-replace race
    between "check it is mine" and "unlink it".
    ``st_ino``/``st_dev`` are populated on Windows for local files too.
    """
    try:
        disk = os.stat(lock_path)
        handle = os.fstat(fd)
        return (disk.st_dev, disk.st_ino) == (handle.st_dev, handle.st_ino)
    except OSError:
        return False


def _read_holder(lock_path: Path) -> str:
    try:
        return lock_path.read_text(encoding="utf-8").strip().replace("\n", "; ")
    except OSError:
        return "(unknown — cannot read lock file)"


def _parse_lock(text: str) -> _LockRecord:
    hostname: str | None = None
    pid: int | None = None
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if not sep:
            continue
        if key == "hostname" and value:
            hostname = value
        elif key == "pid":
            try:
                parsed = int(value)
            except ValueError:
                pid = None
            else:
                pid = parsed if parsed > 0 else None
    return _LockRecord(hostname=hostname, pid=pid, raw=text)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _lock_is_stale(record: _LockRecord) -> bool:
    """True when this host can prove the recorded holder is gone."""
    if record.pid is None:
        return False
    if record.hostname is not None and record.hostname != socket.gethostname():
        return False
    return not _pid_alive(record.pid)


def _read_record(lock_path: Path) -> tuple[_LockRecord, os.stat_result] | None:
    try:
        before = os.stat(lock_path)
        text = lock_path.read_text(encoding="utf-8")
        after = os.stat(lock_path)
    except OSError:
        return None
    if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
        return None
    return _parse_lock(text), after


def _try_reclaim_stale(lock_path: Path) -> bool:
    """Unlink ``lock_path`` if it is still the same stale lock. True if gone."""
    snapshot = _read_record(lock_path)
    if snapshot is None:
        return not lock_path.exists()
    record, st = snapshot
    if not _lock_is_stale(record):
        return False
    try:
        current = os.stat(lock_path)
        text = lock_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return True
    except OSError:
        return False
    if (current.st_dev, current.st_ino) != (st.st_dev, st.st_ino):
        return False
    if text != record.raw:
        return False
    if not _lock_is_stale(_parse_lock(text)):
        return False
    with suppress(OSError):
        os.unlink(lock_path)
    return not lock_path.exists()


def _break_lock(lock_path: Path) -> None:
    """Remove an existing lock for ``--force-unlock``. Missing is fine."""
    with suppress(OSError):
        os.unlink(lock_path)
