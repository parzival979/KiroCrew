"""``sudo -H kirocrew service install`` writes the unit and the AppArmor profile the
account's own install would.

Under ``sudo -H`` the process has root's ``HOME`` and no ``KIROCREW_HOME``, so its own
managed-venv layout is one beside root's data home. The unit then named one version's
tree, which no service start ever moved off and a later prune deleted.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest
from service_helpers import (  # noqa: F401 -- fixtures are found by name
    _clear_sudo_user,
    _no_host_env_file,
    _no_host_unit_files,
    durable_dir_fixture,
)

from kiro_crew.platform import tree_liveness, wheel_engine
from kiro_crew.platform.wheel_engine import ManagedVenvLayout
from kiro_crew.service import apparmor, common, linux, linux_systemctl

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="the systemd unit is Linux-only"
)


@pytest.fixture
def account(monkeypatch, durable_dir) -> Path:
    """A ``sudo -H`` process for ``alice``: her home, while ``HOME`` is root's."""
    alice, root = durable_dir / "home" / "alice", durable_dir / "root"
    alice.mkdir(parents=True)
    root.mkdir()
    for name in ("KIROCREW_HOME", "KIROCREW_VENV", "KIROCREW_SERVICE_BIN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SUDO_USER", "alice")
    monkeypatch.setenv("USER", "root")
    monkeypatch.setenv("HOME", str(root))
    monkeypatch.setattr(linux, "_home_for_user", lambda _user: str(alice))
    monkeypatch.setattr(linux, "_current_uid", lambda _user: os.getuid())
    own = _layout(root)
    monkeypatch.setattr(wheel_engine, "managed_venv_layout", lambda: own)
    monkeypatch.setattr(apparmor, "should_install", lambda: (True, "restricted"))
    return alice


def _layout(home: Path) -> ManagedVenvLayout:
    legacy = home / ".kiro" / "crew-venv"
    return ManagedVenvLayout(legacy=legacy, stable_link=legacy.with_name(f"{legacy.name}-current"))


def _tree(layout: ManagedVenvLayout, version: str | None) -> Path:
    """The installer's venv, or with *version* a completed tree an update built."""
    tree = layout.legacy if version is None else layout.versioned_tree(version)
    (tree / "bin").mkdir(parents=True)
    for name in ("kirocrew", "python3"):
        (tree / "bin" / name).write_text("#!/bin/sh\n", encoding="utf-8")
        (tree / "bin" / name).chmod(0o755)
    if version is not None:
        (tree / tree_liveness.TREE_MARKER).write_text(f"{layout.legacy}\n", encoding="utf-8")
        (tree / tree_liveness.LIVENESS_LOCK).touch()
        package = tree / "lib" / "python3.12" / "site-packages" / "kiro_crew" / "platform"
        package.mkdir(parents=True)
        (package / "tree_liveness.py").touch()
    return tree


def _run_from(monkeypatch, tree: Path) -> None:
    monkeypatch.setattr(common.sys, "executable", str(tree / "bin" / "python3"))


def _exec_start() -> str:
    unit = linux.render_unit()
    return next(line for line in unit.splitlines() if line.startswith("ExecStart="))


def _attachment() -> str:
    launcher = common.service_attach_path(common.kirocrew_bin())
    resolved, problem = apparmor.validate_exec_path(launcher, expected_uid=os.getuid())
    assert resolved is not None, problem
    return apparmor.service_attachment(resolved, os.getuid())


@pytest.mark.parametrize("version", ["0.18.0", None], ids=["update-tree", "installer-venv"])
def test_the_unit_names_the_stable_link_and_the_profile_covers_the_next_tree(
    account, monkeypatch, version
):
    layout = _layout(account)
    tree = _tree(layout, version)
    layout.stable_link.symlink_to(tree)
    _run_from(monkeypatch, tree)

    program = layout.stable_link / "bin" / "kirocrew"
    assert _exec_start() == f'ExecStart="{program}" gateway --no-open'

    attached = _attachment()
    promoted = _tree(layout, "0.18.1")
    assert apparmor.attachment_covers(attached, os.path.realpath(tree / "bin" / "kirocrew"))
    assert apparmor.attachment_covers(attached, os.path.realpath(promoted / "bin" / "kirocrew"))
    names = "crew-venv-*" if version else "crew-venv{,-*}"
    assert attached == f"{Path(os.path.realpath(account))}/.kiro/{names}/bin/kirocrew"


def test_a_parent_another_account_can_write_keeps_the_exact_attachment(account, monkeypatch):
    layout = _layout(account)
    tree = _tree(layout, "0.18.0")
    layout.stable_link.symlink_to(tree)
    _run_from(monkeypatch, tree)
    parent = Path(os.path.realpath(layout.legacy.parent))
    monkeypatch.setattr(
        apparmor,
        "_substitutable_by_others",
        lambda path, expected_uid=None, candidate=None: "writable" if path == parent else None,
    )

    assert _attachment() == os.path.realpath(tree / "bin" / "kirocrew")


@pytest.mark.parametrize("case", ["no-sudo", "crew-home", "crew-venv", "own-tree"])
def test_this_process_own_layout_wins_where_it_is_the_right_one(account, monkeypatch, case):
    own = wheel_engine.managed_venv_layout()
    if case == "no-sudo":
        monkeypatch.delenv("SUDO_USER")
    elif case == "crew-home":
        monkeypatch.setenv("KIROCREW_HOME", str(account / "elsewhere"))
    elif case == "crew-venv":
        monkeypatch.setenv("KIROCREW_VENV", str(account / "elsewhere"))
    else:
        _run_from(monkeypatch, _tree(own, "0.18.0"))

    assert common.service_venv_layout() == own


def _name_in_a_unit(tmp_path, monkeypatch, where: str, program: Path) -> None:
    """Install a unit that starts *program*, named by the file *where* says."""
    system, user = tmp_path / "etc-system", tmp_path / "etc-user"
    config = tmp_path / "xdg"
    for directory in (system, user, config / "systemd" / "user"):
        directory.mkdir(parents=True)
    monkeypatch.setattr(linux, "UNIT_PATH", system / "kirocrew.service")
    monkeypatch.setattr(linux, "user_unit_file_path", lambda: user / "kirocrew.service")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    named = f'[Service]\nExecStart=\nExecStart="{program}" gateway --no-open\n'
    if where in ("system", "user"):
        ((system if where == "system" else user) / "kirocrew.service").write_text(
            named, encoding="utf-8"
        )
        return
    # The base unit names a program outside the layout; only the drop-in names the tree.
    base = {
        "system-drop-in": system / "kirocrew.service",
        "user-drop-in": user / "kirocrew.service",
        "xdg-drop-in": config / "systemd" / "user" / "kirocrew-gateway.service",
    }[where]
    base.write_text("[Service]\nExecStart=/usr/bin/true\n", encoding="utf-8")
    drop_in = base.with_name(f"{base.name}.d") / "make-live.conf"
    drop_in.parent.mkdir()
    drop_in.write_text(named, encoding="utf-8")


@pytest.mark.parametrize(
    "where", ["system", "user", "system-drop-in", "user-drop-in", "xdg-drop-in"]
)
def test_a_prune_keeps_the_tree_an_installed_unit_starts(tmp_path, monkeypatch, where):
    """A unit or a drop-in names one version's tree, and no process holds it."""
    layout = _layout(tmp_path)
    now = time.time()
    trees = [_tree(layout, f"{n}.0") for n in range(1, 5)]
    for n, tree in enumerate(trees):
        os.utime(tree / "bin" / "kirocrew", (now + n, now + n))
    layout.stable_link.symlink_to(trees[-1])
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "elsewhere"))
    _name_in_a_unit(tmp_path, monkeypatch, where, trees[0] / "bin" / "kirocrew")

    wheel_engine._prune_superseded_trees(layout)

    assert [tree.exists() for tree in trees] == [True, False, True, True]


@pytest.mark.parametrize("where", ["system", "user-drop-in"])
def test_a_rebuild_refuses_the_tree_an_installed_unit_starts(tmp_path, monkeypatch, where):
    """A channel move back to that version must not delete what the next start runs."""
    layout = _layout(tmp_path)
    named = _tree(layout, "1.0")
    layout.stable_link.symlink_to(_tree(layout, "2.0"))
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "elsewhere"))
    _name_in_a_unit(tmp_path, monkeypatch, where, named / "bin" / "kirocrew")
    monkeypatch.setattr(wheel_engine, "_run", lambda *_a, **_kw: None)

    with pytest.raises(wheel_engine.WheelUpdateError, match="an installed service starts from it"):
        wheel_engine.build_shadow_venv(tmp_path / "w.whl", named, layout.stable_link)

    assert (named / "bin" / "kirocrew").exists()


def test_every_exec_start_spelling_counts(tmp_path, monkeypatch):
    """The home specifier, a continued line, and a file that is not all UTF-8."""
    _name_in_a_unit(tmp_path, monkeypatch, "system", Path("/opt/one/kirocrew"))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: cls("/home/alice")))
    linux.user_unit_file_path().write_bytes(
        b"# caf\xe9\n[Service]\nExecStart=-%h/two/kirocrew gateway\n"
        b"ExecStart=\\\n  /opt/three/kirocrew gateway\n"
    )

    assert {
        Path("/opt/one/kirocrew"),
        Path("/home/alice/two/kirocrew"),
        Path("/opt/three/kirocrew"),
    } <= common.installed_unit_programs()


@pytest.mark.parametrize("removed", [False, True], ids=["tree-present", "tree-removed"])
def test_status_names_a_unit_that_starts_one_versions_tree(tmp_path, monkeypatch, removed):
    layout = _layout(tmp_path)
    monkeypatch.setattr(wheel_engine, "managed_venv_layout", lambda: layout)
    current = _tree(layout, "0.18.1")
    layout.stable_link.symlink_to(current)
    if not removed:
        _tree(layout, "0.18.0")
    stable = layout.stable_link / "bin" / "kirocrew"
    state = linux_systemctl._UnitState(
        scope="system", load="loaded", active="active", sub="running", unit_id="kirocrew.service"
    )

    monkeypatch.setattr(linux_systemctl, "_loaded_property", lambda _name, *, user: "")

    def line(program: Path) -> str | None:
        monkeypatch.setattr(linux_systemctl, "_loaded_program", lambda _state: str(program))
        return linux_systemctl._exec_start_line(state)

    named = line(layout.legacy.with_name("crew-venv-0.18.0") / "bin" / "kirocrew")
    assert named is not None and "`crew-venv-0.18.0`" in named
    assert f"run `{stable} service install`" in named
    assert line(current / "bin" / "kirocrew") is not None, "the link's own target, by version"
    assert line(stable) is None
    launcher = tmp_path / "launcher"
    launcher.symlink_to(stable)
    assert line(launcher) is None, "a launcher that leads through the link follows updates"
    linked_dir = tmp_path / "linked-bin"
    linked_dir.symlink_to(os.path.relpath(stable.parent, tmp_path))
    assert line(linked_dir / "kirocrew") is None
    pinned = tmp_path / "pinned"
    pinned.symlink_to(current / "bin" / "kirocrew")
    assert line(pinned) is not None, "a launcher into one version's tree does not"
    # An unrelated venv that only shares the name's shape: this layout did not build it.
    foreign = layout.legacy.with_name("crew-venv-dev")
    foreign.mkdir()
    assert line(foreign / "bin" / "kirocrew") is None


def test_status_says_to_change_a_drop_in_that_sets_the_program(tmp_path, monkeypatch):
    """A re-install rewrites only the unit file, and the drop-in would still win."""
    layout = _layout(tmp_path)
    monkeypatch.setattr(wheel_engine, "managed_venv_layout", lambda: layout)
    tree = _tree(layout, "0.18.1")
    layout.stable_link.symlink_to(tree)
    loaded = {
        "ExecStart": f"{{ path={tree}/bin/kirocrew ; argv[]={tree}/bin/kirocrew gateway ; }}",
        "DropInPaths": "/etc/systemd/system/kirocrew.service.d/override.conf",
    }
    monkeypatch.setattr(linux_systemctl, "_loaded_property", lambda name, *, user: loaded[name])
    state = linux_systemctl._UnitState(
        scope="system", load="loaded", active="active", sub="running", unit_id="kirocrew.service"
    )

    line = linux_systemctl._exec_start_line(state)

    assert line is not None and f"({loaded['DropInPaths']}) sets `ExecStart=`" in line
    assert f"{layout.stable_link}/bin/kirocrew service install" in line
