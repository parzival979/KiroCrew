"""The Linux desktop a gateway started outside the login can still reach.

The installed system service inherits no login environment, so its own environment
names no display while the person sits at one. The user's systemd manager knows the
live session (``platform_compat._user_manager_desktop_session``); discovery, the
launch of a windowed Kiro's Chromium and the supervisor's reuse of a running browser
all read it here. Every call can spawn ``systemctl`` for up to 2 s: run them off the
event loop.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING

from kiro_crew import platform_compat

if TYPE_CHECKING:
    from kiro_crew.browser_harness.discover import BrowserChoice
    from kiro_crew.browser_harness.supervisor import HarnessHandle

#: The display variables a Linux desktop session carries. Absent both, there is no
#: window to show a headed browser in.
_DISPLAY_ENVS: tuple[str, ...] = ("DISPLAY", "WAYLAND_DISPLAY")
#: What a client needs beside the display: where a Wayland socket name resolves, and
#: the session bus.
_RUNTIME_ENVS: tuple[str, ...] = ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")


def names_display(env: Mapping[str, str]) -> bool:
    return any(env.get(name, "").strip() for name in _DISPLAY_ENVS)


def with_session(env: Mapping[str, str]) -> dict[str, str]:
    """*env*, plus the live desktop session's variables when it names no display.

    Only variables *env* lacks or leaves empty are filled in. With no live session
    (a headless host, or any host but Linux) it is a plain copy.
    """
    out = dict(env)
    if names_display(env):
        return out
    session = platform_compat._user_manager_desktop_session()
    if session:
        from kiro_crew.service.common import systemctl_user_env

        runtime = systemctl_user_env()
        session = {**{k: runtime[k] for k in _RUNTIME_ENVS if runtime.get(k)}, **session}
        out.update({k: v for k, v in session.items() if not env.get(k)})
    return out


async def launch_env(env: Mapping[str, str], windowed: bool) -> dict[str, str]:
    """What Kiro's Chromium is started with: a window needs the session's display."""
    return await asyncio.to_thread(with_session, env) if windowed else dict(env)


async def outgrown(
    handle: HarnessHandle, env: Mapping[str, str], choose: Callable[[], BrowserChoice | None]
) -> bool:
    """Whether an unused headless browser predates the login that brought a desktop.

    A service starts at boot and warms headless Chromium before anyone signs in; kept,
    it would be the browser until the gateway restarts. *choose* answers which browser a
    start would use now. A browser any chat window has a worker, tab or context in is
    never outgrown, and neither is one whose gateway names a display itself.
    """
    if not handle.choice.headless or handle.workers or names_display(env):
        return False

    def windowed_now() -> bool:
        choice = choose() if names_display(with_session(env)) else None
        return choice is not None and not choice.headless

    if not await asyncio.to_thread(windowed_now):
        return False
    # Read after the await: a chat can have begun to use the browser during it.
    relay = handle.relay
    return not (handle.workers or relay.agent_targets() or relay.session_context_ids())
