"""A lock sidecar another Windows program holds for a moment is opened, not raised on.

On Windows a program that has ``<name>.lock`` open without write sharing (a scanner,
a backup client) refuses the read-write open with ``PermissionError`` although the
lock is free. The sidecar opens retry that inside the budget state-file reads use,
so the boot orphan sweep, which has no handler around it, does not end the gateway
start (GH-52487). POSIX has no such refusal, so ``os.open`` is a stand-in here that
refuses a set number of times and then opens the real file.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from kiro_crew import atomic_write as aw
from kiro_crew import platform_compat, session_pid
from kiro_crew.config import paths

_BUDGET = aw._REPLACE_MAX_ATTEMPTS


@pytest.fixture
def windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platform_compat, "IS_WINDOWS", True)
    monkeypatch.setattr(aw, "_REPLACE_BACKOFF_SECONDS", 0)


def _hold(monkeypatch: pytest.MonkeyPatch, name: str, *, times: int) -> dict[str, int]:
    """Refuse the first *times* opens of the existing file called *name*.

    The exclusive create still answers ``FileExistsError``, as Windows does for a
    name that exists whoever holds it.
    """
    real_open = os.open
    state = {"n": 0}

    def held_open(path, flags, *args, **kwargs):  # type: ignore[no-untyped-def]
        named = not isinstance(path, int) and os.path.basename(os.fspath(path)) == name
        if named and not flags & os.O_EXCL:
            state["n"] += 1
            if state["n"] <= times:
                raise PermissionError(13, "Permission denied", os.fspath(path))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", held_open)
    return state


@pytest.fixture
def lock(tmp_path: Path) -> Path:
    path = tmp_path / "store.lock"
    path.write_bytes(b"kept")
    return path


@pytest.mark.parametrize("create", [True, False])
def test_a_short_hold_is_waited_out(
    windows: None, lock: Path, monkeypatch: pytest.MonkeyPatch, create: bool
) -> None:
    held = _hold(monkeypatch, lock.name, times=_BUDGET - 1)
    with platform_compat.open_lock_file(lock, create=create) as fd:
        assert os.fstat(fd).st_ino == lock.stat().st_ino
    assert held["n"] == _BUDGET
    assert lock.read_bytes() == b"kept"


@pytest.mark.parametrize("create", [True, False])
def test_a_hold_past_the_budget_raises_the_same_error(
    windows: None, lock: Path, monkeypatch: pytest.MonkeyPatch, create: bool
) -> None:
    held = _hold(monkeypatch, lock.name, times=1000)
    with pytest.raises(PermissionError):
        with platform_compat.open_lock_file(lock, create=create):
            pass  # pragma: no cover - the open never succeeds
    assert held["n"] == _BUDGET


def test_posix_raises_on_the_first_refusal(lock: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platform_compat, "IS_WINDOWS", False)
    held = _hold(monkeypatch, lock.name, times=1)
    with pytest.raises(PermissionError):
        platform_compat.open_create_or_existing(lock, os.O_RDWR)
    assert held["n"] == 1


@pytest.mark.asyncio
async def test_the_event_loop_thread_never_waits(
    windows: None, lock: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = _hold(monkeypatch, lock.name, times=1)
    with pytest.raises(PermissionError):
        platform_compat.open_create_or_existing(lock, os.O_RDWR)
    assert held["n"] == 1


def test_the_no_reparse_lock_open_waits_out_a_short_hold(
    windows: None, lock: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``gateway.lock`` is opened through this one, by ``CreateFileW`` on Windows."""
    attempts: list[object] = []

    def win_open(path, *, directory, links_only):  # type: ignore[no-untyped-def]
        attempts.append(path)
        assert not directory and links_only
        if len(attempts) < _BUDGET:
            raise PermissionError(13, "being used by another process", os.fspath(path))
        return 7

    monkeypatch.setattr(platform_compat, "IS_POSIX", False)
    monkeypatch.setattr(platform_compat, "win_open_no_reparse", win_open)
    assert platform_compat.open_create_no_reparse(lock) == 7
    assert len(attempts) == _BUDGET


@pytest.mark.parametrize("which", ["lock", "txt"])
def test_the_boot_sweep_survives_a_short_hold(
    windows: None, monkeypatch: pytest.MonkeyPatch, which: str
) -> None:
    """The sweep opens the sidecar and then reads the file; either can be held."""
    home = paths.config_dir()
    home.mkdir(parents=True, exist_ok=True)
    tracking = home / "kiro_session_pids.txt"
    tracking.touch()
    tracking.with_suffix(".lock").touch()
    if which == "lock":
        held = _hold(monkeypatch, "kiro_session_pids.lock", times=2)
    else:
        held = {"n": 0}
        real_read = Path.read_text

        def held_read(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            if self.name == tracking.name:
                held["n"] += 1
                if held["n"] <= 2:
                    raise PermissionError(13, "Permission denied", str(self))
            return real_read(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", held_read)
    session_pid.cleanup_orphaned_sessions(narrow_with_leaders=False)
    assert held["n"] >= 3
