"""On a WSL host the kept profile answer is built from the newest listing of each folder.

A check that publishes after a later listing was published answers with that later one, so
a slow check never puts back a profile's old folder, on /mnt/c/Users or another drive (of two
checks that share one /mnt/c/Users listing, the one with a drive's older listing gives way),
and a users folder that went missing leaves no profile from before for a later failed
listing to fall back on. A listing that never returns is lost after a fixed time: the checks
after it list again and decide, its late answer replaces nothing, and lost listings hold a
capped number of threads.
"""

from __future__ import annotations

import errno
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from test_wsl_windows_profile_floor import _mounted, _wsl_profile

from kiro_crew import security
from kiro_crew.security import paths as security_paths
from kiro_crew.testing.wait import FALLBACK_TIMEOUT_SECS

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="WSL paths are POSIX")


@pytest.mark.parametrize(
    "newer_first",
    [
        pytest.param(True, id="newer-publishes-first"),
        pytest.param(False, id="older-publishes-first"),
    ],
)
def test_the_newest_listing_s_answer_is_kept_whichever_check_publishes_last(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, newer_first: bool
) -> None:
    users = _wsl_profile(monkeypatch, tmp_path).parent
    old, new = tmp_path / "D" / "alice", tmp_path / "E" / "alice"
    old.mkdir(parents=True)
    new.mkdir(parents=True)
    link = users / "alice"
    os.symlink(old, link)
    real = security_paths._wsl_users_folders
    entered, gate = threading.Event(), threading.Event()

    def _first_held() -> dict[str, frozenset[int] | None]:
        if not entered.is_set():  # the bounded check's read; the inline check's runs at once
            entered.set()
            assert gate.wait(FALLBACK_TIMEOUT_SECS)
        return real()

    monkeypatch.setattr(security_paths, "_wsl_users_folders", _first_held, raising=False)
    monkeypatch.setattr(
        security_paths,
        "_PATH_RESOLVE_REBUILD_TIMEOUT_SECS",
        3600.0,  # flake-ok: never waited on; it only has to outlast the bounded join
    )
    leaf = os.path.realpath(new / ".aws" / "credentials")
    bounded: list[str | None] = []
    checker = threading.Thread(target=lambda: bounded.append(security.sensitive_path_refusal(leaf)))
    try:
        checker.start()
        assert entered.wait(FALLBACK_TIMEOUT_SECS)
        # The check starts its listing before it reads the table.
        with security_paths._WSL_LISTING_LOCK:
            listing = security_paths._wsl_fixed[0][0]
        listing.result(FALLBACK_TIMEOUT_SECS)  # its listing still sees the old folder
        link.unlink()
        os.symlink(new, link)
        if not newer_first:
            gate.set()
            checker.join(FALLBACK_TIMEOUT_SECS)
        assert security.is_sensitive_resolved_path(leaf) is True  # lists the new folder
    finally:
        gate.set()
        if checker.ident is not None:
            checker.join(FALLBACK_TIMEOUT_SECS)
    assert not checker.is_alive()
    kept = security_paths._wsl_answered[0]
    assert kept is not None
    assert (str(link), os.path.realpath(new)) in kept[2][0]
    assert (str(link), os.path.realpath(old)) not in kept[2][0]
    (answer,) = bounded
    if newer_first:  # the newer answer it found published decides it
        assert answer is not None and not security.is_unverifiable_path_refusal(answer)
    else:  # it answered before the profile moved
        assert answer is None


def test_two_checks_sharing_one_listing_keep_the_newer_drive_listing_whichever_publishes_last(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fixed = str(_wsl_profile(monkeypatch, tmp_path).parent)
    users = _mounted(tmp_path)
    key = (str(users), frozenset({os.stat(users.parent).st_dev}))
    old, new = tmp_path / "old", tmp_path / "new"
    old.mkdir()
    new.mkdir()
    alice = users / "alice"
    os.symlink(old, alice)
    monkeypatch.setattr(
        security_paths,
        "_PATH_RESOLVE_REBUILD_TIMEOUT_SECS",
        3600.0,  # flake-ok: never waited out; every held listing is released by an event
        raising=False,
    )
    monkeypatch.setattr(
        security_paths,
        "_WSL_LISTING_LOST_SECS",
        3600.0,  # flake-ok: never waited out; the shared listing must stay the one in flight
        raising=False,
    )

    def _folders(answer: Any) -> set[tuple[str, str]]:
        return {(p, real) for p, real, _ in answer[1]}

    # A finished listing of the drive that resolved the profile link to its old folder.
    assert (str(alice), os.path.realpath(old)) in _folders(security_paths._wsl_windows_profiles())
    alice.unlink()
    os.symlink(new, alice)
    c_held, c_go = threading.Event(), threading.Event()
    x_ready, x_answered, x_go = threading.Event(), threading.Event(), threading.Event()
    listed, waited = security_paths._profiles_under, security_paths._fixed_waited
    answered = security_paths._answered
    inline_answers: list[Any] = []
    bounded_answers: list[Any] = []

    def _profiles_under(folder: str, devs: frozenset[int] | None) -> Any:
        if folder == fixed and not c_held.is_set():  # the shared /mnt/c/Users listing
            c_held.set()
            assert c_go.wait(FALLBACK_TIMEOUT_SECS)
        elif folder == str(users):  # the drive's refresh answers after the inline check asked
            assert x_answered.wait(FALLBACK_TIMEOUT_SECS)
        return listed(folder, devs)

    def _fixed_waited(slot: Any, deadline: float) -> Any:
        if threading.current_thread() is inline:  # it found the shared listing in flight
            x_ready.set()
        return waited(slot, deadline)

    def _answered(jobs: Any, deadline: float, *, carry: bool = False) -> Any:
        if carry and threading.current_thread() is inline:
            found = answered(jobs, deadline, carry=carry)  # the drive's old anchors
            x_answered.set()
            x_ready.set()
            assert x_go.wait(FALLBACK_TIMEOUT_SECS)
            return found
        if carry and threading.current_thread() is bounded:
            assert x_answered.wait(FALLBACK_TIMEOUT_SECS)
            # The drive's refresh the inline check started has listed the new folder.
            security_paths._wsl_listing[key][0].exception(FALLBACK_TIMEOUT_SECS)
        return answered(jobs, deadline, carry=carry)

    def _bounded() -> None:  # a check under a deadline of its own, on this thread alone
        budget = security_paths._child_budget
        budget.deadline = time.monotonic() + 3600.0  # flake-ok: a deadline no wait here reaches
        try:
            bounded_answers.append(security_paths._wsl_windows_profiles())
        finally:
            budget.deadline = None

    monkeypatch.setattr(security_paths, "_profiles_under", _profiles_under, raising=False)
    monkeypatch.setattr(security_paths, "_fixed_waited", _fixed_waited, raising=False)
    monkeypatch.setattr(security_paths, "_answered", _answered, raising=False)
    bounded = threading.Thread(target=_bounded)
    inline = threading.Thread(
        target=lambda: inline_answers.append(security_paths._wsl_windows_profiles())
    )
    try:
        bounded.start()  # it starts the shared /mnt/c/Users listing, held here
        assert c_held.wait(FALLBACK_TIMEOUT_SECS)
        inline.start()
        assert x_ready.wait(FALLBACK_TIMEOUT_SECS)
        c_go.set()
        bounded.join(FALLBACK_TIMEOUT_SECS)
        assert not bounded.is_alive()
        x_go.set()
        inline.join(FALLBACK_TIMEOUT_SECS)
        assert not inline.is_alive()
    finally:
        for event in (c_held, c_go, x_ready, x_answered, x_go):
            event.set()
        for thread in (bounded, inline):
            if thread.ident is not None:
                thread.join(FALLBACK_TIMEOUT_SECS)
    for slot_key, slot in list(security_paths._wsl_listing.items()):
        if isinstance(slot_key, tuple) and slot_key[0] == str(users):
            slot[0].exception(FALLBACK_TIMEOUT_SECS)
    shared = security_paths._wsl_fixed[0]
    if shared is not None:
        shared[0].exception(FALLBACK_TIMEOUT_SECS)
    kept = security_paths._wsl_answered[0]
    assert kept is not None
    assert (str(alice), os.path.realpath(new)) in _folders(kept[2])
    assert (str(alice), os.path.realpath(old)) not in _folders(kept[2])
    # The check that answered last answers with the kept answer, not its older one.
    (inline_answer,) = inline_answers
    assert (str(alice), os.path.realpath(new)) in _folders(inline_answer)
    assert (str(alice), os.path.realpath(old)) not in _folders(inline_answer)
    assert len(bounded_answers) == 1
    monkeypatch.setattr(
        security_paths,
        "_WSL_LISTING_TTL_SECS",
        3600.0,  # flake-ok: the kept answer decides the check below, which lists nothing
        raising=False,
    )
    security._home_targets_cache.clear()
    refusal = security.sensitive_path_refusal(os.path.realpath(new / ".aws" / "credentials"))
    assert refusal and not security.is_unverifiable_path_refusal(refusal)


def test_a_users_folder_that_went_missing_gives_no_old_profile_to_a_later_failed_listing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    profile = _wsl_profile(monkeypatch, tmp_path)
    users = profile.parent
    assert (str(profile), str(profile)) in security_paths._wsl_windows_profiles()[0]
    away = users.rename(tmp_path / "Away")  # rename-ok: the test takes the folder away
    assert security_paths._wsl_windows_profiles()[0] == ()
    away.rename(users)  # rename-ok: the test puts the folder back
    listed = security_paths._profiles_under

    def _fails(folder: str, devs: frozenset[int] | None) -> tuple[tuple[str, str], ...]:
        if folder == str(users):  # a remount whose folder cannot be listed
            raise OSError(errno.EIO, "Input/output error", folder)
        return listed(folder, devs)

    monkeypatch.setattr(security_paths, "_profiles_under", _fails, raising=False)
    # Its last listing is the empty one, not the profiles from before it went missing.
    assert security_paths._wsl_windows_profiles()[0] == ()


def test_a_mnt_c_users_listing_that_never_returns_is_lost_and_both_gates_decide_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    profile = _wsl_profile(monkeypatch, tmp_path)
    users = str(profile.parent)
    leaf, plain = str(profile / ".aws" / "credentials"), str(tmp_path / "home" / "notes.txt")
    assert security.is_sensitive_resolved_path(leaf) is True  # a listing that names the profile
    real_scandir, lock = os.scandir, threading.Lock()
    left, release, entered = [1], [threading.Event()], []
    arrivals = threading.Semaphore(0)  # one release per held listing that reached the folder

    def _scandir(path: Any = ".") -> Any:
        # A shared listing's lookup of the users folder that does not return until released.
        if path == users and threading.current_thread().name == "kirocrew-wsl-profiles":
            with lock:
                held = release[0] if left[0] > 0 else None
                left[0] -= held is not None
            if held is not None:
                entered.append(threading.current_thread())  # kept alive, so never reused
                arrivals.release()
                assert held.wait(FALLBACK_TIMEOUT_SECS)
        return real_scandir(path)

    def _inline(path: str) -> list[bool]:
        answers: list[bool] = []
        walker = threading.Thread(
            target=lambda: answers.append(security.is_sensitive_resolved_path(path))
        )
        walker.start()
        walker.join(FALLBACK_TIMEOUT_SECS)
        assert not walker.is_alive(), "a check with no deadline does not wait for a lost listing"
        return answers

    monkeypatch.setattr(os, "scandir", _scandir)
    monkeypatch.setattr(
        security_paths,
        "_PATH_RESOLVE_REBUILD_TIMEOUT_SECS",
        0.05,  # flake-ok: a held listing never returns, so every wait for one runs out
    )
    monkeypatch.setattr(
        security_paths,
        "_WSL_LISTING_LOST_SECS",
        3600.0,  # flake-ok: the held listing is never lost until the test sets 0
        raising=False,
    )
    first = release[0]
    try:
        assert security_paths._fixed_job() is not None  # a shared listing that does not return
        assert arrivals.acquire(timeout=FALLBACK_TIMEOUT_SECS) and len(entered) == 1
        # A check with no deadline waits out the budget for the listing in flight, then lists.
        assert _inline(leaf) == [True]
        for path in (plain, leaf):  # the file-tool gate refuses at once while it is held
            refusal = security.sensitive_path_refusal(path)
            assert refusal and security.is_unverifiable_path_refusal(refusal)
        assert _inline(leaf) == [True]  # it does not wait for a listing a check missed
        # Past the fixed time the held listing is lost: the next check lists again and decides.
        monkeypatch.setattr(
            security_paths,
            "_WSL_LISTING_LOST_SECS",
            0.0,  # flake-ok: every listing in flight is lost at the next check
            raising=False,
        )
        monkeypatch.setattr(
            security_paths,
            "_PATH_RESOLVE_REBUILD_TIMEOUT_SECS",
            3600.0,  # flake-ok: no listing is held now, so none is waited out
        )
        assert security.sensitive_path_refusal(plain) is None
        refusal = security.sensitive_path_refusal(leaf)
        assert refusal and not security.is_unverifiable_path_refusal(refusal)
        assert _inline(leaf) == [True] and _inline(plain) == [False]
        assert len(entered) == 1 and len(security_paths._wsl_lost) == 1
        # When the lost listing returns at last, it replaces neither the answer nor the listing.
        kept, listed = security_paths._wsl_answered[0], security_paths._wsl_listed[users]
        first.set()
        security_paths._wsl_lost[0].result(FALLBACK_TIMEOUT_SECS)
        assert security_paths._wsl_answered[0] is kept
        assert security_paths._wsl_listed[users] is listed
        # Listings that never return hold the cap's threads and the newest one's, no more.
        left[0], release[0] = 10**6, threading.Event()
        monkeypatch.setattr(
            security_paths,
            "_PATH_RESOLVE_REBUILD_TIMEOUT_SECS",
            0.05,  # flake-ok: every listing is held again, so every wait for one runs out
        )
        for _ in range(3 * security_paths._WSL_LOST_LISTINGS_MAX):
            refusal = security.sensitive_path_refusal(leaf)
            assert refusal and security.is_unverifiable_path_refusal(refusal)
        for _ in range(security_paths._WSL_LOST_LISTINGS_MAX + 1):
            assert arrivals.acquire(timeout=FALLBACK_TIMEOUT_SECS)
        assert len(entered) == 1 + security_paths._WSL_LOST_LISTINGS_MAX + 1
        assert len(set(entered)) == len(entered)
    finally:
        first.set()
        release[0].set()
    fixed = security_paths._wsl_fixed[0]
    for job in [*security_paths._wsl_lost, *([fixed[0]] if fixed else [])]:
        job.exception(FALLBACK_TIMEOUT_SECS)
