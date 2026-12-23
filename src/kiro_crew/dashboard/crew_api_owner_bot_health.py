"""``GET /v1/crew/owner/bots/{slug}/health``: whether one Bot's own chat is moving.

The answer says whether a turn runs in the Bot's chat, the state of its engine process
and how many messages wait. For a running turn it also says when the turn started, when
something last happened in it, what it waits for and whether it is stalled.

The verdict is the dashboard's own: ``session_health.SessionHealthMonitor`` classifies the
same snapshot ``GET /api/sessions/health`` is made from, with its threshold
(``STALL_AFTER_SECS``). Nothing here decides on its own that a turn is stuck. The log scan
that route adds as a second source is left out: it names log lines, not states.

"When something last happened" needs a look at the turn from time to time, because the
monitor remembers when a turn's progress marks last moved only from one look to the next.
A gateway with no dashboard open has no timer that looks, so :func:`watch` starts one with
each turn of a Bot's chat, and it ends with the turn. No timer runs while no Bot turn does.

The same timer writes ``bot.health.changed`` to the machine owner's instance stream when
``status``, ``waiting_for`` or ``stalled`` changed since the last look. The first look can
find a turn still waiting for its engine and write that. ``chat.turn.started`` and
``chat.turn.completed`` tell a turn's start and end. A wait shorter than :data:`SAMPLE_SECS` can pass between two looks, so
the event says when to read and this route says what is so.

Who may call: the machine owner alone, as on the other owner Bot routes. No app's stream
gets the event.
"""

from __future__ import annotations

import asyncio
import logging
import time
import weakref
from typing import TYPE_CHECKING, Any, Final

from aiohttp import web

from kiro_crew.dashboard import session_health
from kiro_crew.dashboard.crew_api_grant_requests import _host_owner_refusal
from kiro_crew.dashboard.crew_api_owner import Handler, owner_route
from kiro_crew.dashboard.crew_api_owner_bot_config import _resolve_bot, audit_gated

if TYPE_CHECKING:
    from kiro_crew.dashboard.state import DashboardState, _ChatSlot

logger = logging.getLogger(__name__)

OPERATION: Final = "crew_api.owner_bots.health"

#: How often a running Bot turn is looked at.
SAMPLE_SECS: Final = 5.0

IDLE: Final = "idle"
RUNNING: Final = "running"

NONE: Final = "none"
APPROVAL: Final = "approval"
QUESTION: Final = "question"
WORKERS: Final = "workers"
TIMER: Final = "timer"
RATE_LIMIT: Final = "rate_limit"
RETRY: Final = "retry"
ENGINE: Final = "engine"
#: Everything ``waiting_for`` can say.
WAITS: Final = (NONE, APPROVAL, QUESTION, WORKERS, TIMER, RATE_LIMIT, RETRY, ENGINE)

_WAIT_OF: Final = {
    session_health.HEALTH_WAITING_PERMISSION: APPROVAL,
    session_health.HEALTH_WAITING_INPUT: QUESTION,
    session_health.HEALTH_WAITING_CHILDREN: WORKERS,
    session_health.HEALTH_WAITING_DEPENDENCY: TIMER,
}

#: The verdicts' memory of when each Bot chat last moved. Its own monitor: the
#: dashboard's forgets a chat its own snapshot leaves out.
_MONITOR = session_health.SessionHealthMonitor(include_log_scan=False)
_WATCHES: weakref.WeakKeyDictionary[Any, asyncio.Task[None]] = weakref.WeakKeyDictionary()


def _engine_state(state: DashboardState, slot: _ChatSlot) -> str:
    """``running``, ``stopped`` (the process is dead), ``starting`` or ``not_started``."""
    from kiro_crew.dashboard.chat_handlers import _cancel_target

    key = _cancel_target(slot)
    provider = state.sessions.get_provider(key)
    if provider is None:
        return "starting" if state.sessions.start_in_flight(key) else "not_started"
    try:
        return "running" if provider.is_process_alive() else "stopped"
    except Exception:  # noqa: BLE001 - a provider that cannot say is not usable
        return "stopped"


def _throttled(slot: _ChatSlot) -> bool:
    """Whether the retry in flight answers a rate limit: the notice row it wrote says so."""
    from kiro_crew.dashboard.chat_utils import (
        TRANSIENT_NOTICE_META_KEY,
        TRANSIENT_NOTICE_THROTTLE_RETRYING,
    )

    for row in reversed(slot.messages[-20:]):
        if row.get("role") == "error":
            notice = (row.get("meta") or {}).get(TRANSIENT_NOTICE_META_KEY)
            return notice == TRANSIENT_NOTICE_THROTTLE_RETRYING
    return False


def _engine_silent(slot: _ChatSlot) -> bool:
    """Whether the turn has no word from its engine yet: it is starting, or was asked
    and has sent nothing back."""
    client = getattr(slot, "_acp_client", None)
    if client is None:
        return True
    handle = getattr(client, "_handle", None) or client
    return isinstance(getattr(handle, "first_event_due_since", None), (int, float))


def _turn(state: DashboardState, slot: _ChatSlot) -> dict[str, Any] | None:
    """The running turn's fields, or ``None`` when no turn runs. On the loop."""
    from kiro_crew.dashboard.chat_utils_slots import session_key_for

    children = session_health._children_by_parent(state.subagents) if state.subagents else {}
    session_key = session_key_for(slot.key, getattr(slot, "linked_session_key", "") or "")
    mono_now = time.monotonic()
    snap = session_health.snapshot_slot(
        slot, children_running=children.get(session_key, 0), mono_now=mono_now
    )
    # An idle chat is classified too: that is how the monitor forgets the ended turn.
    health = _MONITOR.classify_slot(snap, mono_now=mono_now)
    if health is None or not slot.turn_running:
        return None
    kind = health.classification
    if kind in _WAIT_OF:
        waiting_for = _WAIT_OF[kind]
    elif kind == session_health.HEALTH_RECOVERING:
        waiting_for = RATE_LIMIT if _throttled(slot) else RETRY
    elif _engine_silent(slot):
        waiting_for = ENGINE
    else:
        waiting_for = NONE
    wall_now = time.time()
    started = slot.turn_started_wall() or wall_now
    return {
        "started_at": int(started),
        "last_activity_at": int(max(started, wall_now - health.age_secs)),
        "waiting_for": waiting_for,
        "stalled": kind == session_health.HEALTH_STALLED,
    }


def _words(turn: dict[str, Any] | None) -> tuple[str, str, bool]:
    if turn is None:
        return IDLE, NONE, False
    return RUNNING, turn["waiting_for"], turn["stalled"]


# ── the timer and its event ──────────────────────────────────────────────────


def watch(state: DashboardState, slot: _ChatSlot) -> None:
    """Look at *slot*'s turn until it ends, when *slot* is a Bot's own chat. Called as a
    turn starts, before its engine does. On the loop; never raises."""
    try:
        from kiro_crew.members import DM_SLOT_MODE

        if slot.mode != DM_SLOT_MODE or not slot.agent:
            return
        running = _WATCHES.get(slot)
        if running is not None and not running.done():
            return
        task = asyncio.get_running_loop().create_task(_watch(state, slot, slot.agent))
        _WATCHES[slot] = task
        state._background_tasks.add(task)
        task.add_done_callback(state._background_tasks.discard)
    except Exception as exc:  # noqa: BLE001 - the turn never fails for it
        logger.warning("Bot health watch not started: %s", type(exc).__name__)


async def _watch(state: DashboardState, slot: _ChatSlot, bot: str) -> None:
    told = (RUNNING, NONE, False)
    while True:
        try:
            turn = _turn(state, slot)
            now = _words(turn)
            # A turn that ends with nothing told is told by ``chat.turn.completed``.
            if now != told and not (turn is None and told == (RUNNING, NONE, False)):
                await asyncio.to_thread(_announce, bot, now)
                told = now
        except Exception as exc:  # noqa: BLE001 - a look that fails is tried again
            logger.warning("Bot health not read: %s", type(exc).__name__)
            turn = {} if slot.turn_running else None
        if turn is None and not slot.turn_running:
            return
        await asyncio.sleep(SAMPLE_SECS)


def _announce(bot: str, words: tuple[str, str, bool]) -> None:
    """Write one ``bot.health.changed`` line to the owner's stream. Blocks."""
    from kiro_crew.dashboard import crew_api_instance_events as instance_events
    from kiro_crew.dashboard.crew_api_response_records import RETENTION_LOCK

    status, waiting_for, stalled = words
    log = instance_events.gateway_instance_log()
    with RETENTION_LOCK:
        # After the shutdown step nothing is written: the next gateway has no such turn.
        if log.closed:
            return
        log.announce(
            instance_events.BOT_HEALTH_CHANGED,
            None,
            bot=bot,
            status=status,
            waiting_for=waiting_for,
            stalled=stalled,
        )


# ── the route ────────────────────────────────────────────────────────────────


async def _health(request: web.Request) -> web.StreamResponse:
    from kiro_crew import members
    from kiro_crew.dashboard.handlers.members import _thread_key

    denied = await _host_owner_refusal(request, OPERATION)
    if denied is not None:
        return denied
    resolved = await _resolve_bot(request)
    if isinstance(resolved, web.Response):
        return resolved
    name, cfg = resolved
    state: DashboardState = request.app["state"]
    key = await asyncio.to_thread(_thread_key, members.member_slug(name, cfg), name)
    slot = state._slots.get(key) if key else None
    turn = _turn(state, slot) if slot is not None else None
    return web.json_response(
        {
            "object": "bot.health",
            "bot": name,
            "status": IDLE if turn is None else RUNNING,
            "engine": "not_started" if slot is None else _engine_state(state, slot),
            "queued": 0 if slot is None else len(slot._queue),
            "stall_after_seconds": int(_MONITOR.stall_after_secs),
            "turn": turn,
        }
    )


def health_route() -> Handler:
    """``GET /v1/crew/owner/bots/{slug}/health``, for the machine owner alone."""
    return audit_gated(owner_route(_health, OPERATION), _health)
