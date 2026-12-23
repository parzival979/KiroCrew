"""A gateway started outside the desktop login (the Linux service) finds the desktop."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from kiro_crew import platform_compat
from kiro_crew.browser_harness import discover, supervisor
from kiro_crew.browser_harness.supervisor import HarnessSupervisor

_SESSION = {"DISPLAY": ":0", "XAUTHORITY": "/run/user/1000/xauth"}
_CHROME = Path("/apps/chrome")
_HEADLESS = discover.BrowserChoice("kiro_chromium", None, True, None)
_USER_CHROME = discover.BrowserChoice("user_chrome", _CHROME, False, None)


def _log_in(monkeypatch: pytest.MonkeyPatch, session: dict[str, str] | None = None) -> None:
    named = _SESSION if session is None else session
    monkeypatch.setattr(platform_compat, "_user_manager_desktop_session", lambda: dict(named))


@pytest.mark.parametrize(
    ("choice", "kind", "headless"),
    [
        ("auto", "user_chrome", False),
        ("user_chrome", "user_chrome", False),
        ("kiro_chromium", "kiro_chromium", False),
        ("headless", "kiro_chromium", True),
    ],
)
def test_a_service_on_a_desktop_picks_as_the_desktop_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, choice: str, kind: str, headless: bool
) -> None:
    _log_in(monkeypatch)
    monkeypatch.setattr(discover, "_SYSTEM_ROOT", tmp_path)
    monkeypatch.setattr(discover, "_find_chrome", lambda *_a: _CHROME)
    facts = discover.probe_host("linux", home=tmp_path, env={"USER": "alice", "DISPLAY": ""})
    picked = discover.choose_browser({"choice": choice}, "linux", facts=facts)
    assert (picked.kind, picked.headless) == (kind, headless)


def test_no_live_session_is_still_a_host_with_no_display(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _log_in(monkeypatch, {})
    assert discover.probe_host("linux", home=tmp_path, env={}).has_display is False


def test_a_display_in_the_environment_never_asks_the_manager(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def never() -> dict[str, str]:
        raise AssertionError("the environment already names a display")

    monkeypatch.setattr(platform_compat, "_user_manager_desktop_session", never)
    env = {"WAYLAND_DISPLAY": "wayland-0"}
    assert discover.probe_host("linux", home=tmp_path, env=env).has_display is True


@pytest.mark.skipif(sys.platform == "win32", reason="the pipe launcher is POSIX-only")
@pytest.mark.parametrize("headless", [False, True])
@pytest.mark.asyncio
async def test_a_windowed_chromium_is_started_with_the_sessions_display(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, headless: bool
) -> None:
    _log_in(monkeypatch)
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/1000")
    sup = HarnessSupervisor(tmp_path, base_env={"PATH": "/usr/bin", "XAUTHORITY": "/own"})
    envs: list[dict[str, str]] = []

    async def spawn(_argv: list[str], **kw: Any) -> Any:
        envs.append(kw["env"])
        raise OSError("stop at the spawn")

    monkeypatch.setattr(sup, "_spawn", spawn)
    argv = ["chrome", *([supervisor._HEADLESS_ARG] if headless else [])]
    with pytest.raises(OSError, match="stop at the spawn"):
        await sup._launch_chromium_pipe(argv)
    (env,) = envs
    if headless:
        assert env == {"PATH": "/usr/bin", "XAUTHORITY": "/own"}
    else:
        assert env["DISPLAY"] == ":0" and env["XDG_RUNTIME_DIR"] == "/run/user/1000"
        assert env["XAUTHORITY"] == "/own", "a variable the gateway has is kept"


@pytest.mark.parametrize(
    ("logged_in", "used_by", "now", "replaced"),
    [
        (True, "", _USER_CHROME, True),
        (False, "", _USER_CHROME, False),
        (True, "worker", _USER_CHROME, False),
        (True, "tab", _USER_CHROME, False),
        (True, "context", _USER_CHROME, False),
        (True, "", _HEADLESS, False),
        (True, "", None, False),
    ],
)
@pytest.mark.asyncio
async def test_a_browser_warmed_before_the_login_gives_way_until_a_chat_uses_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    logged_in: bool,
    used_by: str,
    now: discover.BrowserChoice | None,
    replaced: bool,
) -> None:
    _log_in(monkeypatch, None if logged_in else {})
    relay: Any = SimpleNamespace(
        closed=False,
        client_count=1,
        agent_targets=lambda: ["t"] if used_by == "tab" else [],
        session_context_ids=lambda: ["c"] if used_by == "context" else [],
    )
    child: Any = SimpleNamespace(returncode=None)
    warmed = supervisor.HarnessHandle(_HEADLESS, relay, child, None, None)
    if used_by == "worker":
        warmed.workers["kc-chat"] = child
    fresh = supervisor.HarnessHandle(_USER_CHROME, relay, child, None, None)
    sup = HarnessSupervisor(tmp_path, base_env={}, config_reader=lambda: {})
    sup._handle = warmed
    monkeypatch.setattr(sup, "_choose", lambda _state: now)
    torn_down: list[Any] = []

    async def teardown() -> None:
        torn_down.append(sup._handle)

    async def start() -> supervisor.HarnessHandle:
        return fresh

    monkeypatch.setattr(sup, "_teardown", teardown)
    monkeypatch.setattr(sup, "_start", start)
    assert await sup.ensure() is (fresh if replaced else warmed)
    assert torn_down == ([warmed] if replaced else [])
