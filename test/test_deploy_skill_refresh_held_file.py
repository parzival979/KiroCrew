"""The deploy-skill refresh while another process holds a file in the installed copy.

Windows refuses to delete an open file, and to rename a folder that holds one. The
refresh runs at every gateway start, so a hold must neither end the start nor cost the
copy its managed marker: an unmarked copy reads as user-placed and is never refreshed.

On Windows the hold is a real handle. Elsewhere ``_Hold`` makes ``os.unlink`` and
``os.rename`` refuse as Windows does, and ``IS_WINDOWS`` / ``IS_POSIX`` read as there.
"""

from __future__ import annotations

import errno
import logging
import os
import shutil
from pathlib import Path

import pytest

from kiro_crew import atomic_write, deploy, platform_compat
from kiro_crew.skills_uninstalled import mark_uninstalled


class _Hold:
    """An open handle on *path*, closed by itself after *refusals* refused renames."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, path: Path, refusals: int | None) -> None:
        self._path = path
        self._left = refusals
        self._handle = open(path, "rb")
        self.refused = 0
        self._rename, self._unlink = os.rename, os.unlink
        monkeypatch.setattr(os, "rename", self._renaming)
        if os.name != "nt":
            monkeypatch.setattr(os, "unlink", self._unlinking)
            monkeypatch.setattr(platform_compat, "IS_WINDOWS", True)
            monkeypatch.setattr(platform_compat, "IS_POSIX", False)

    def close(self) -> None:
        self._handle.close()

    def _renaming(self, src, dst, **kwargs):  # type: ignore[no-untyped-def]
        try:
            if os.name != "nt" and not self._handle.closed and Path(src) in self._path.parents:
                raise PermissionError(errno.EACCES, "simulated [WinError 5]", str(src))
            self._rename(src, dst, **kwargs)
        except PermissionError:
            self.refused += 1
            if self.refused == self._left:
                self.close()
            raise

    def _unlinking(self, path, *, dir_fd=None):  # type: ignore[no-untyped-def]
        if not self._handle.closed:
            found = os.stat(path, dir_fd=dir_fd, follow_symlinks=False)
            if os.path.samestat(found, os.fstat(self._handle.fileno())):
                raise PermissionError(errno.EACCES, "simulated [WinError 32]", str(path))
        self._unlink(path, dir_fd=dir_fd)


@pytest.fixture()
def copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An installed copy one release behind the package."""
    packaged = tmp_path / "packaged" / "artifact-deploy"
    (packaged / "scripts").mkdir(parents=True)
    (packaged / "SKILL.md").write_text("old", encoding="utf-8")
    (packaged / "scripts" / "deploy.sh").write_text("old", encoding="utf-8")
    home = tmp_path / "home"
    monkeypatch.setattr(deploy, "config_dir", lambda: home)
    monkeypatch.setattr(deploy, "_SKILLS_DIR", packaged.parent)
    monkeypatch.setattr(atomic_write, "_REPLACE_BACKOFF_SECONDS", 0)
    deploy._register_core_skills()
    (packaged / "SKILL.md").write_text("new", encoding="utf-8")
    (packaged / "scripts" / "deploy.sh").write_text("new", encoding="utf-8")
    return home / "skills" / "artifact-deploy"


def _tree(copy: Path) -> dict[str, str]:
    return {
        path.relative_to(copy).as_posix(): path.read_text(encoding="utf-8")
        for path in copy.rglob("*")
        if path.is_file()
    }


def _slot(copy: Path) -> Path:
    return copy.with_name(f".{copy.name}.kirocrew-refresh")


def _installed(text: str) -> dict[str, str]:
    return {deploy._MANAGED_MARKER: "", "SKILL.md": text, "scripts/deploy.sh": text}


@pytest.mark.parametrize("name", ["SKILL.md", "scripts/deploy.sh"])
def test_a_long_hold_keeps_the_whole_managed_copy_and_the_next_start_refreshes_it(
    copy: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, name: str
) -> None:
    hold = _Hold(monkeypatch, copy / name, refusals=None)
    try:
        with caplog.at_level(logging.WARNING, logger=deploy.logger.name):
            deploy._register_core_skills()  # must not raise: the gateway start awaits it
        assert hold.refused == atomic_write._REPLACE_MAX_ATTEMPTS
        assert _tree(copy) == _installed("old")
        assert "Did not refresh deploy skill artifact-deploy" in caplog.text
    finally:
        hold.close()

    deploy._register_core_skills()

    assert _tree(copy) == _installed("new")
    assert os.listdir(copy.parent) == ["artifact-deploy"]


def test_an_ordinary_refresh_logs_no_warning(copy: Path, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        deploy._register_core_skills()

    assert _tree(copy) == _installed("new")
    loggers = {deploy.logger.name, "kiro_crew.platform_compat"}
    assert [r.getMessage() for r in caplog.records if r.name in loggers] == []


def test_a_brief_hold_only_delays_the_refresh(copy: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hold = _Hold(monkeypatch, copy / "SKILL.md", refusals=2)
    try:
        deploy._register_core_skills()
    finally:
        hold.close()

    assert hold.refused == 2
    assert _tree(copy) == _installed("new")


def test_a_replaced_copy_that_stays_does_not_stop_the_install_and_goes_later(
    copy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slot = _slot(copy)
    with monkeypatch.context() as patch:
        patch.setattr(deploy, "rmtree_force", lambda _path: False)
        deploy._register_core_skills()
        assert _tree(copy) == _installed("new")
        assert (slot / "old").is_dir()
        assert (slot / deploy._MANAGED_MARKER).is_file()

        # Still stuck: nowhere to build the next copy, so this one stays in use.
        deploy._register_core_skills()
        assert _tree(copy) == _installed("new")

    deploy._register_core_skills()

    assert _tree(copy) == _installed("new")
    assert not slot.exists()


@pytest.mark.parametrize("skill", ["installed", "absent", "uninstalled"])
def test_a_folder_of_the_users_at_the_work_name_is_left_alone(
    copy: Path, caplog: pytest.LogCaptureFixture, skill: str
) -> None:
    mine = _slot(copy) / "old" / "notes.txt"
    mine.parent.mkdir(parents=True)
    mine.write_text("mine", encoding="utf-8")
    if skill != "installed":
        shutil.rmtree(copy)
    if skill == "uninstalled":
        mark_uninstalled(copy.parent, copy.name)

    with caplog.at_level(logging.WARNING, logger=deploy.logger.name):
        deploy._register_core_skills()

    assert mine.read_text(encoding="utf-8") == "mine"
    assert _tree(copy) == (_installed("old") if skill == "installed" else {})
    assert ("is in the way" in caplog.text) == (skill != "uninstalled")


def test_a_link_at_the_work_name_is_not_followed(copy: Path, tmp_path: Path) -> None:
    target = tmp_path / "elsewhere"
    (target / "old").mkdir(parents=True)
    (target / deploy._MANAGED_MARKER).write_text("", encoding="utf-8")
    platform_compat.symlink_or_junction(str(target), str(_slot(copy)))

    deploy._register_core_skills()

    assert (target / "old").is_dir()
    assert platform_compat.is_link_or_junction(_slot(copy))


@pytest.mark.parametrize("fails_on", ["marker", "copy"])
@pytest.mark.parametrize("old_copy_stuck", [False, True])
def test_a_full_disk_leaves_the_installed_copy_whole_and_the_next_start_refreshes_it(
    copy: Path, monkeypatch: pytest.MonkeyPatch, fails_on: str, old_copy_stuck: bool
) -> None:
    def _full(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        raise OSError(errno.ENOSPC, "disk full")

    def _full_part_way(_src, dst, **_kwargs):  # type: ignore[no-untyped-def]
        Path(dst).mkdir(exist_ok=True)
        (Path(dst) / "SKILL.md").write_bytes(b"ne")
        _full()

    with monkeypatch.context() as patch:
        if old_copy_stuck:
            patch.setattr(deploy, "rmtree_force", lambda _path: False)
        if fails_on == "marker":
            patch.setattr(Path, "write_text", _full)
        else:
            patch.setattr(deploy.shutil, "copytree", _full_part_way)
        with pytest.raises(OSError, match="disk full"):
            deploy._register_core_skills()
    assert _tree(copy) == _installed("old")

    deploy._register_core_skills()

    assert _tree(copy) == _installed("new")
    assert os.listdir(copy.parent) == ["artifact-deploy"]


@pytest.mark.parametrize("windows", [False, True])
def test_a_refused_publish_puts_the_installed_copy_back(
    copy: Path, monkeypatch: pytest.MonkeyPatch, windows: bool
) -> None:
    rename = os.rename

    def _refuse_new(src, dst):  # type: ignore[no-untyped-def]
        if Path(src).name == "new":
            raise PermissionError(errno.EACCES, "refused", str(src))
        rename(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(os, "rename", _refuse_new)
        patch.setattr(platform_compat, "IS_WINDOWS", windows)
        if windows:
            deploy._register_core_skills()
        else:
            with pytest.raises(PermissionError, match="refused"):
                deploy._register_core_skills()

    assert _tree(copy) == _installed("old")
    assert os.listdir(copy.parent) == ["artifact-deploy"]


@pytest.mark.skipif(os.name == "nt", reason="a refused rename on Windows reads as a held file")
def test_a_refused_move_on_posix_still_fails_loud(
    copy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _refuse(src, _dst):  # type: ignore[no-untyped-def]
        raise PermissionError(errno.EACCES, "not yours", str(src))

    monkeypatch.setattr(os, "rename", _refuse)

    with pytest.raises(PermissionError, match="not yours"):
        deploy._register_core_skills()

    assert _tree(copy) == _installed("old")
