"""State lock hostname+pid records, stale reclaim, and --force-unlock."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from stint.cli.main import main
from stint.state.lock import (
    StateLock,
    StateLockError,
    _break_lock,
    _lock_is_stale,
    _LockRecord,
    _parse_lock,
    _pid_alive,
    _read_record,
    _try_reclaim_stale,
)

BASE = "https://jira.example.com"


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    pid = proc.pid
    proc.wait()
    return pid


def _write_lock(path: Path, body: str) -> Path:
    lock_path = path.with_suffix(path.suffix + ".lock")
    lock_path.write_text(body, encoding="utf-8")
    return lock_path


def test_lock_records_hostname_and_pid(tmp_path: Path) -> None:
    state_path = tmp_path / "state.yaml"
    with StateLock(state_path):
        body = (tmp_path / "state.yaml.lock").read_text(encoding="utf-8")
    assert f"hostname={socket.gethostname()}" in body
    assert f"pid={os.getpid()}" in body


def test_stale_same_host_dead_pid_is_reclaimed(tmp_path: Path) -> None:
    state_path = tmp_path / "state.yaml"
    lock_path = _write_lock(
        state_path,
        f"hostname={socket.gethostname()}\npid={_dead_pid()}\nacquired_at=2000-01-01T00:00:00+00:00\n",
    )
    with StateLock(state_path):
        body = lock_path.read_text(encoding="utf-8")
        assert f"pid={os.getpid()}" in body
    assert not lock_path.exists()


def test_legacy_lock_without_hostname_reclaims_dead_pid(tmp_path: Path) -> None:
    state_path = tmp_path / "state.yaml"
    _write_lock(state_path, f"pid={_dead_pid()}\n")
    with StateLock(state_path):
        assert (tmp_path / "state.yaml.lock").exists()


def test_live_same_host_pid_is_not_stale(tmp_path: Path) -> None:
    state_path = tmp_path / "state.yaml"
    held = StateLock(state_path)
    held.acquire()
    try:
        with pytest.raises(StateLockError, match="--force-unlock"):
            StateLock(state_path).acquire()
    finally:
        held.release()


def test_remote_hostname_is_not_reclaimed_even_if_pid_is_dead(tmp_path: Path) -> None:
    state_path = tmp_path / "state.yaml"
    lock_path = _write_lock(state_path, f"hostname=other-host.example\npid={_dead_pid()}\n")
    with pytest.raises(StateLockError, match="locked by"):
        StateLock(state_path).acquire()
    assert "other-host.example" in lock_path.read_text(encoding="utf-8")


def test_unreadable_lock_is_not_reclaimed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state_path = tmp_path / "state.yaml"
    lock_path = _write_lock(state_path, "hostname=other-host.example\npid=1\n")

    def boom(*_a: object, **_k: object) -> str:
        raise OSError("denied")

    monkeypatch.setattr("stint.state.lock.Path.read_text", boom)
    with pytest.raises(StateLockError, match="unknown"):
        StateLock(state_path).acquire()
    monkeypatch.undo()
    assert lock_path.exists()


def test_unparseable_pid_is_not_stale(tmp_path: Path) -> None:
    state_path = tmp_path / "state.yaml"
    lock_path = _write_lock(state_path, f"hostname={socket.gethostname()}\npid=not-a-pid\n")
    with pytest.raises(StateLockError):
        StateLock(state_path).acquire()
    assert lock_path.exists()


def test_force_unlock_breaks_a_live_lock(tmp_path: Path) -> None:
    state_path = tmp_path / "state.yaml"
    held = StateLock(state_path)
    held.acquire()
    try:
        with StateLock(state_path, force_unlock=True):
            body = (tmp_path / "state.yaml.lock").read_text(encoding="utf-8")
            assert f"pid={os.getpid()}" in body
        # The original holder must not delete the replacement... the
        # replacement already released. Original release leaves nothing
        # if the file is gone, or leaves a newer lock if one exists.
    finally:
        held.release()
    assert not (tmp_path / "state.yaml.lock").exists()


def test_force_unlock_with_no_lock_just_acquires(tmp_path: Path) -> None:
    state_path = tmp_path / "state.yaml"
    with StateLock(state_path, force_unlock=True):
        assert (tmp_path / "state.yaml.lock").exists()


def test_parse_lock_skips_lines_without_equals_and_nonpositive_pid() -> None:
    record = _parse_lock("hostname=\nnope\npid=0\npid=-3\npid=12\n")
    assert record.hostname is None
    assert record.pid == 12
    empty = _parse_lock("pid=abc\n")
    assert empty.pid is None


def test_pid_alive_permission_error_means_alive(monkeypatch: pytest.MonkeyPatch) -> None:
    def denied(_pid: int, _sig: int) -> None:
        raise PermissionError("denied")

    monkeypatch.setattr("stint.state.lock.os.kill", denied)
    assert _pid_alive(1) is True


def test_pid_alive_oserror_means_dead(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(_pid: int, _sig: int) -> None:
        raise OSError("nope")

    monkeypatch.setattr("stint.state.lock.os.kill", boom)
    assert _pid_alive(1) is False


def test_lock_is_stale_requires_a_pid() -> None:
    assert _lock_is_stale(_parse_lock("hostname=x\n")) is False


def test_read_record_returns_none_when_unreadable(tmp_path: Path) -> None:
    assert _read_record(tmp_path / "missing.lock") is None


def test_read_record_returns_none_when_inode_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lock_path = tmp_path / "state.yaml.lock"
    lock_path.write_text("pid=1\n", encoding="utf-8")
    real_stat = os.stat
    calls = {"n": 0}

    def flipping_stat(
        path: str | os.PathLike[str], *, dir_fd: int | None = None, follow_symlinks: bool = True
    ) -> os.stat_result:
        result = real_stat(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
        calls["n"] += 1
        if calls["n"] == 2:
            return os.stat_result(
                (
                    result.st_mode,
                    result.st_ino + 1,
                    result.st_dev,
                    result.st_nlink,
                    result.st_uid,
                    result.st_gid,
                    result.st_size,
                    result.st_atime,
                    result.st_mtime,
                    result.st_ctime,
                )
            )
        return result

    monkeypatch.setattr("stint.state.lock.os.stat", flipping_stat)
    assert _read_record(lock_path) is None


def test_reclaim_returns_true_when_stale_lock_already_gone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lock_path = tmp_path / "gone.lock"
    monkeypatch.setattr("stint.state.lock._read_record", lambda _p: None)
    assert _try_reclaim_stale(lock_path) is True


def test_reclaim_returns_false_when_unreadable_lock_remains(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lock_path = tmp_path / "state.yaml.lock"
    lock_path.write_text("pid=1\n", encoding="utf-8")
    monkeypatch.setattr("stint.state.lock._read_record", lambda _p: None)
    assert _try_reclaim_stale(lock_path) is False


def test_reclaim_aborts_when_lock_vanishes_before_reread(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lock_path = tmp_path / "state.yaml.lock"
    lock_path.write_text(f"hostname={socket.gethostname()}\npid={_dead_pid()}\n", encoding="utf-8")
    real_stat = os.stat
    seen = {"n": 0}

    def vanish(
        path: str | os.PathLike[str], *, dir_fd: int | None = None, follow_symlinks: bool = True
    ) -> os.stat_result:
        seen["n"] += 1
        if seen["n"] > 2:
            raise FileNotFoundError(path)
        return real_stat(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)

    monkeypatch.setattr("stint.state.lock.os.stat", vanish)
    assert _try_reclaim_stale(lock_path) is True


def test_reclaim_aborts_when_inode_changes_on_reread(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lock_path = tmp_path / "state.yaml.lock"
    body = f"hostname={socket.gethostname()}\npid={_dead_pid()}\n"
    lock_path.write_text(body, encoding="utf-8")
    real_stat = os.stat
    seen = {"n": 0}

    def replace_inode(
        path: str | os.PathLike[str], *, dir_fd: int | None = None, follow_symlinks: bool = True
    ) -> os.stat_result:
        result = real_stat(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
        seen["n"] += 1
        if seen["n"] >= 3:
            return os.stat_result(
                (
                    result.st_mode,
                    result.st_ino + 7,
                    result.st_dev,
                    result.st_nlink,
                    result.st_uid,
                    result.st_gid,
                    result.st_size,
                    result.st_atime,
                    result.st_mtime,
                    result.st_ctime,
                )
            )
        return result

    monkeypatch.setattr("stint.state.lock.os.stat", replace_inode)
    assert _try_reclaim_stale(lock_path) is False
    assert lock_path.exists()


def test_reclaim_aborts_when_body_changes_on_reread(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lock_path = tmp_path / "state.yaml.lock"
    lock_path.write_text(f"hostname={socket.gethostname()}\npid={_dead_pid()}\n", encoding="utf-8")
    real_read = Path.read_text
    seen = {"n": 0}

    def changing(self: Path, encoding: str | None = None, errors: str | None = None) -> str:
        seen["n"] += 1
        text = real_read(self, encoding=encoding, errors=errors)
        if seen["n"] >= 2:
            return text + "token=other\n"
        return text

    monkeypatch.setattr("stint.state.lock.Path.read_text", changing)
    assert _try_reclaim_stale(lock_path) is False


def test_reclaim_aborts_when_reread_is_no_longer_stale(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lock_path = tmp_path / "state.yaml.lock"
    dead = _dead_pid()
    lock_path.write_text(f"hostname={socket.gethostname()}\npid={dead}\n", encoding="utf-8")
    # First parse sees a dead pid (stale). Force the second check to report live.
    calls = {"n": 0}
    real = _lock_is_stale

    def once(record: _LockRecord) -> bool:
        calls["n"] += 1
        if calls["n"] == 1:
            return real(record)
        return False

    monkeypatch.setattr("stint.state.lock._lock_is_stale", once)
    assert _try_reclaim_stale(lock_path) is False
    assert lock_path.exists()


def test_reclaim_false_when_reread_is_unreadable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lock_path = tmp_path / "state.yaml.lock"
    lock_path.write_text(f"hostname={socket.gethostname()}\npid={_dead_pid()}\n", encoding="utf-8")
    real_read = Path.read_text
    seen = {"n": 0}

    def boom(self: Path, encoding: str | None = None, errors: str | None = None) -> str:
        seen["n"] += 1
        if seen["n"] >= 2:
            raise PermissionError("denied")
        return real_read(self, encoding=encoding, errors=errors)

    monkeypatch.setattr("stint.state.lock.Path.read_text", boom)
    assert _try_reclaim_stale(lock_path) is False
    assert lock_path.exists()


def test_reclaim_false_when_unlink_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lock_path = tmp_path / "state.yaml.lock"
    lock_path.write_text(f"hostname={socket.gethostname()}\npid={_dead_pid()}\n", encoding="utf-8")

    def boom(_path: str | os.PathLike[str]) -> None:
        raise OSError("busy")

    monkeypatch.setattr("stint.state.lock.os.unlink", boom)
    assert _try_reclaim_stale(lock_path) is False
    assert lock_path.exists()


def test_acquire_retries_when_reclaim_reports_gone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state_path = tmp_path / "state.yaml"
    lock_path = tmp_path / "state.yaml.lock"
    lock_path.write_text("hostname=other-host.example\npid=1\n", encoding="utf-8")
    calls = {"n": 0}
    real_open = os.open

    def flaky_open(path: str | os.PathLike[str], flags: int, mode: int = 0o777) -> int:
        if Path(path) == lock_path and flags & os.O_EXCL:
            calls["n"] += 1
            if calls["n"] == 1:
                raise FileExistsError(path)
        return real_open(path, flags, mode)

    monkeypatch.setattr("stint.state.lock.os.open", flaky_open)
    monkeypatch.setattr("stint.state.lock._try_reclaim_stale", lambda _p: True)
    lock_path.unlink()
    with StateLock(state_path):
        assert lock_path.exists()


def test_acquire_gives_up_after_repeated_stale_races(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state_path = tmp_path / "state.yaml"
    _write_lock(state_path, "hostname=other-host.example\npid=1\n")

    def always_exists(path: str | os.PathLike[str], flags: int, mode: int = 0o777) -> int:
        raise FileExistsError(path)

    monkeypatch.setattr("stint.state.lock.os.open", always_exists)
    monkeypatch.setattr("stint.state.lock._try_reclaim_stale", lambda _p: True)
    with pytest.raises(StateLockError, match="after reclaiming"):
        StateLock(state_path).acquire()


def test_break_lock_ignores_missing_and_oserror(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _break_lock(tmp_path / "missing.lock")
    lock_path = tmp_path / "state.yaml.lock"
    lock_path.write_text("pid=1\n", encoding="utf-8")

    def boom(_path: str | os.PathLike[str]) -> None:
        raise OSError("busy")

    monkeypatch.setattr("stint.state.lock.os.unlink", boom)
    _break_lock(lock_path)
    assert lock_path.exists()


def test_cli_upgrade_reclaims_stale_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("STINT_TOKEN", "tok")
    mig_dir = tmp_path / "migrations"
    mig_dir.mkdir()
    (mig_dir / "a.py").write_text(
        "revision = 'r1'\ndown_revision = None\nasync def upgrade(): pass\nasync def downgrade(): pass\n",
        encoding="utf-8",
    )
    state_path = tmp_path / "state.yaml"
    _write_lock(state_path, f"hostname={socket.gethostname()}\npid={_dead_pid()}\n")
    rc = main(
        [
            "upgrade",
            "--migrations-dir",
            str(mig_dir),
            "--state",
            str(state_path),
            "--env",
            "dev",
            "--url",
            f"jira_cloud+{BASE}",
            "--auth",
            "pat",
        ]
    )
    err = capsys.readouterr().err
    assert "locked by" not in err
    assert rc == 0
    assert not (tmp_path / "state.yaml.lock").exists()


def test_cli_upgrade_force_unlock_breaks_remote_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("STINT_TOKEN", "tok")
    mig_dir = tmp_path / "migrations"
    mig_dir.mkdir()
    (mig_dir / "a.py").write_text(
        "revision = 'r1'\ndown_revision = None\nasync def upgrade(): pass\nasync def downgrade(): pass\n",
        encoding="utf-8",
    )
    state_path = tmp_path / "state.yaml"
    _write_lock(state_path, "hostname=other-host.example\npid=999999\n")
    rc = main(
        [
            "upgrade",
            "--migrations-dir",
            str(mig_dir),
            "--state",
            str(state_path),
            "--env",
            "dev",
            "--url",
            f"jira_cloud+{BASE}",
            "--auth",
            "pat",
            "--force-unlock",
        ]
    )
    err = capsys.readouterr().err
    assert "locked by" not in err
    assert rc == 0
    assert not (tmp_path / "state.yaml.lock").exists()


def test_cli_lock_commands_advertise_force_unlock(capsys: pytest.CaptureFixture[str]) -> None:
    for command in ("upgrade", "downgrade", "stamp", "apply"):
        rc = main([command, "--help"])
        assert rc == 0
        assert "--force-unlock" in capsys.readouterr().out
