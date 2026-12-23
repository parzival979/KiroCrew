"""``POST /v1/crew/owner/bots/{slug}/restart``: a new engine session for one Bot's chat.

It stops the turn that runs in the Bot's own chat, ends that chat's engine session and
starts another one. The transcript, the memory, the queued messages and the Bot's
workers stay. It is the dashboard's hard Stop (``sessions.stop_turn(force=True)``) with
three differences:

- the chat's queue is kept. It waits (``engine_restart_hold``) until the new session is
  there or could not start, then drains;
- the other chats of a shared engine process are left alone (``spare_cotenants``). The
  hard Stop's abort names a process, so it would also cancel their tool calls. Here it
  is skipped, and the process takes no new chat, so the Bot gets a process of its own;
- the answer waits for the new session, and says so when it could not start.

The stopped turn ends as ``cancelled`` and its message is not sent again: a Stop moved
the stop count, which every automatic replay checks, and a retry queued before it is
dropped (:func:`_drop_retries`). The caller reads the transcript and
sends a new message if the work was not done.

Refused with nothing stopped: a chat that is being compacted (``409 chat_busy``), and one
whose sub-agents run inside the same live engine session (``409 workers_running``), since
they would end with it. A dead engine has no sub-agent left to protect.

A second call while a restart of the same chat runs waits for that restart and gets its
answer. A restart runs in its own task, so a caller that goes away does not leave it half
done. Who may call: the machine owner alone, as on the other owner Bot routes.
"""

from __future__ import annotations

import asyncio
import logging
import weakref
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from aiohttp import web

from kiro_crew.dashboard import engine_restart_hold
from kiro_crew.dashboard.crew_api_grant_requests import _host_owner_refusal
from kiro_crew.dashboard.crew_api_owner import Handler, owner_route
from kiro_crew.dashboard.crew_api_owner_bot_config import _error, _resolve_bot, audit_gated

if TYPE_CHECKING:
    from kiro_crew.dashboard.state import DashboardState, _ChatSlot

logger = logging.getLogger(__name__)

OPERATION: Final = "crew_api.owner_bots.restart"

#: How long a restart waits for a send, a switch or another short hold of the chat.
CLAIM_WAIT_SECS: Final = 10.0
#: How long the stopped turn may take to end once its engine session is gone.
TURN_END_WAIT_SECS: Final = 10.0
#: How long the answer waits for the new engine session before it says ``starting``.
START_WAIT_SECS: Final = 30.0
_POLL_SECS: Final = 0.05

#: The new session is live / still starting / starts with the next message, because
#: none is started ahead of it.
RUNNING: Final = "running"
STARTING: Final = "starting"
NOT_STARTED: Final = "not_started"


@dataclass(frozen=True)
class Outcome:
    """How one restart ended: an engine state, or a refusal's status and code."""

    engine: str = ""
    stopped_turn: bool = False
    status: int = 200
    code: str = ""
    message: str = ""


#: The restart in flight of each chat, so a second call joins it.
_IN_FLIGHT: weakref.WeakKeyDictionary[Any, asyncio.Task[Outcome]] = weakref.WeakKeyDictionary()


def _alive(provider: Any) -> bool:
    if provider is None:
        return False
    try:
        return bool(provider.is_process_alive())
    except Exception:  # noqa: BLE001 - a provider that cannot say is not usable
        return False


def _busy(message: str) -> Outcome:
    return Outcome(status=409, code="chat_busy", message=message)


@dataclass
class _Claim:
    key: str
    provider: Any
    running: bool
    preparing: Any
    generation: int
    card: str | None


async def _claim(state: DashboardState, slot: _ChatSlot) -> _Claim | Outcome:
    """Take the chat for a restart, or say why not. Nothing is stopped yet.

    Everything after the lock is taken runs with no await, so what was checked still
    holds as the queue is held and the stop is claimed. A send between its checks and
    its turn holds the reservation without a turn to stop: it is waited out.
    """
    from kiro_crew.dashboard import chat_handlers as turn_stop

    loop = asyncio.get_running_loop()
    deadline = loop.time() + CLAIM_WAIT_SECS
    while True:
        try:
            await asyncio.wait_for(slot._lock.acquire(), max(0.0, deadline - loop.time()))
        except (asyncio.TimeoutError, TimeoutError):
            return _busy("the chat is being changed; try again")
        try:
            if state._slots.get(slot.key) is not slot or slot.is_closing:
                return _busy("the chat is closing; try again")
            if not slot._turn_admission_reserved or slot.turn_running:
                key = turn_stop._cancel_target(slot)
                if turn_stop._compaction_in_flight(state, key):
                    return _busy("the chat is being compacted; try again when it ends")
                provider = state.sessions.get_provider(key)
                if _alive(provider):
                    workers = state.sessions.shared_child_ids(key)
                    if workers:
                        return Outcome(
                            status=409,
                            code="workers_running",
                            message="sub-agents run inside this engine session and would end"
                            " with it: " + ", ".join(workers),
                        )
                running = slot.turn_running
                engine_restart_hold.hold(slot)
                slot._turn_admission_reserved = True
                card = None
                if running:
                    slot._stop_state = "killing"
                    card = slot._stop_event_id or turn_stop._open_stop_event_card(slot, "stopping")
                    slot._stop_escalated_card_id = card
                return _Claim(
                    key=key,
                    provider=provider,
                    running=running,
                    preparing=getattr(slot, "_preparing_turn", None),
                    generation=slot._stop_generation,
                    card=card,
                )
        finally:
            slot._lock.release()
        if loop.time() >= deadline:
            return _busy("a message is being sent to the chat; try again")
        await asyncio.sleep(_POLL_SECS)


async def _stop(state: DashboardState, slot: _ChatSlot, claim: _Claim) -> bool:
    """End the claimed engine session and its turn; whether the turn has ended."""
    from kiro_crew.dashboard import chat_handlers as turn_stop
    from kiro_crew.dashboard.chat_handlers import _unblock_pending_waits

    settle = None
    if claim.running:
        state.push_slots_update()
        settle = turn_stop._make_stop_resolver(state, slot, "hard", claim.card)
        _unblock_pending_waits(state, slot)
    outcome = await state.sessions.stop_turn(
        claim.key, force=True, preserve_queue=True, spare_cotenants=True, on_hard=settle
    )
    if not claim.running:
        return True
    # A turn that has not reached the engine does not end with the session: one that is
    # being prepared, or that waits for its admission. Both leave any other turn alone.
    if not turn_stop._cancel_preparing_runner(slot, claim.preparing):
        await turn_stop._cancel_admission_wait(slot)
    if outcome == "idle" and settle is not None:
        await settle()
    if not await _turn_ended(slot):
        await turn_stop._end_runner_past_its_provider_turn(slot, claim.preparing, claim.generation)
        return await _turn_ended(slot)
    return True


async def _turn_ended(slot: _ChatSlot) -> bool:
    deadline = asyncio.get_running_loop().time() + TURN_END_WAIT_SECS
    while slot.turn_running and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(_POLL_SECS)
    return not slot.turn_running


def _drop_retries(state: DashboardState, slot: _ChatSlot) -> None:
    """Take the automatic retry of the stopped turn off the queue.

    An engine that died before the restart has already queued one, with no Stop to
    see. A retry that still owes a worker's report stays: dropping it loses the report.
    """
    from kiro_crew.dashboard.chat_utils import (
        FALSE_TOOL_BLOCKER_REPLAY_KIND,
        SYNTHETIC_RECOVERY_KIND,
        _remove_queued_by_id,
    )

    for item in list(slot._queue):
        if item.get("kind") in (SYNTHETIC_RECOVERY_KIND, FALSE_TOOL_BLOCKER_REPLAY_KIND):
            if not slot.owes_subagent_delivery([item["content"]]):
                slot.queue_remove_by_id(item["id"])
                _remove_queued_by_id(slot.messages, item["id"])
                state.broadcast_ws(
                    "queue_pop", {"slot": slot.key, "content": "", "queue_id": item["id"]}
                )


async def _drain(state: DashboardState, slot: _ChatSlot) -> None:
    """Start the head of the kept queue, as a turn's end would have."""
    from kiro_crew.dashboard.chat_runner import (
        _start_next_queued_turn,
        idle_slot_admits_drain,
    )

    async with slot._lock:
        if not slot._queue or not idle_slot_admits_drain(state, slot):
            return
        slot._turn_admission_reserved = True
        try:
            await _start_next_queued_turn(state, slot)
        finally:
            slot._turn_admission_reserved = False
            state.push_slots_update()


def _ask_synthesis_again(state: DashboardState, slot: _ChatSlot) -> None:
    """Let the summary of the workers' results, held during the restart, start.

    It is asked on a timer, so the kept queue goes first: a message there takes over
    from the summary, as at any turn's end. The timer starts nothing beside a turn.
    """
    from kiro_crew.dashboard.chat_runner import _arm_synthesis_recheck

    if slot._pending_synthesis:
        slot._synthesis_rechecks = 0
        _arm_synthesis_recheck(state, slot)


async def _await_engine(state: DashboardState, slot: _ChatSlot, old: Any) -> str | None:
    """The new session's state, or ``None`` when it could not start.

    A hard stop has already begun the successor. With no session to stop, the start is
    the one a chat gets when it is opened. That start may stand down (no room for another
    idle engine, say), which is ``not_started`` and no failure.
    """
    from kiro_crew.dashboard.chat_runner import schedule_eager_spawn
    from kiro_crew.dashboard.chat_utils import effective_session_key
    from kiro_crew.start_priority import StartPriority

    key = effective_session_key(slot)
    task = None
    ended: list[Exception | None] = []
    if old is None and not slot.turn_running and state.sessions.get_provider(key) is None:
        if not state.sessions.start_in_flight(key):
            task = schedule_eager_spawn(
                state,
                slot,
                # With nothing to resume the resume start would do nothing.
                allow_resume=state.sessions.resumable_hint(key),
                start_priority=StartPriority.FOREGROUND,
                on_ended=ended.append,
                debounce=0.0,
            )
            if task is None:
                return NOT_STARTED
    loop = asyncio.get_running_loop()
    deadline = loop.time() + START_WAIT_SECS
    while True:
        provider = state.sessions.get_provider(key)
        if provider is not None and provider is not old and _alive(provider):
            return RUNNING
        pending = (
            state.sessions.start_in_flight(key)
            or slot.turn_running
            or (task is not None and not task.done())
        )
        if not pending:
            return NOT_STARTED if ended == [None] else None
        if loop.time() >= deadline:
            return STARTING
        await asyncio.sleep(_POLL_SECS)


async def restart_chat(state: DashboardState, slot: _ChatSlot) -> Outcome:
    """Restart *slot*'s engine session (module docstring)."""
    claim = await _claim(state, slot)
    if isinstance(claim, Outcome):
        return claim
    engine: str | None = None
    try:
        ended = await _stop(state, slot, claim)
        _drop_retries(state, slot)
        if ended and claim.provider is not None:
            # Before the queue moves: a queued turn would not wait for the session the
            # stop has begun, and would start a second engine beside it.
            engine = await _await_engine(state, slot, claim.provider)
    finally:
        engine_restart_hold.release(slot)
        slot._turn_admission_reserved = False
        state.push_slots_update()
        _ask_synthesis_again(state, slot)
    if not ended:
        return Outcome(
            stopped_turn=False,
            status=503,
            code="restart_incomplete",
            message="the engine session was ended but its turn has not; read the Bot's health",
        )
    await _drain(state, slot)
    if claim.provider is None:
        engine = await _await_engine(state, slot, None)
    if engine is None:
        return Outcome(
            stopped_turn=claim.running,
            status=503,
            code="engine_start_failed",
            message="the old engine session was ended and a new one could not start;"
            " the next message tries again",
        )
    return Outcome(
        engine=engine, stopped_turn=claim.running, status=202 if engine == STARTING else 200
    )


async def _joined(state: DashboardState, slot: _ChatSlot) -> Outcome:
    """The answer of the restart in flight, starting one when there is none."""
    task = _IN_FLIGHT.get(slot)
    if task is None or task.done():
        task = asyncio.create_task(restart_chat(state, slot))
        _IN_FLIGHT[slot] = task
        state._background_tasks.add(task)
        task.add_done_callback(state._background_tasks.discard)
    return await asyncio.shield(task)


async def _bot_chat(
    request: web.Request, state: DashboardState, name: str, cfg: Any
) -> _ChatSlot | web.Response:
    """The Bot's own chat, opened from its history when no tab holds it."""
    from kiro_crew import members
    from kiro_crew.dashboard.handlers.members import _thread_key
    from kiro_crew.dashboard.handlers.members_thread import (
        open_member_thread,
        request_slot_origin,
    )

    slug = members.member_slug(name, cfg)
    key = await asyncio.to_thread(_thread_key, slug, name)
    slot = state._slots.get(key) if key else None
    if slot is not None:
        return slot
    opened = await open_member_thread(
        state, slug, caller=request.remote or "", origin=request_slot_origin("")
    )
    if opened.status >= 400:
        return opened
    key = await asyncio.to_thread(_thread_key, slug, name)
    slot = state._slots.get(key) if key else None
    if slot is None:
        # Bots that share a slug share one chat, and it belongs to another of them.
        return _error(request, 409, "bot_has_no_chat", "this Bot has no chat of its own")
    return slot


def _record(request: web.Request, name: str, outcome: Outcome) -> None:
    from kiro_crew.dashboard.origin import is_proxied_request
    from kiro_crew.dashboard.server import audit_actor
    from kiro_crew.sel import sel

    sel().log_api_access(
        caller=audit_actor(request, "dashboard_user"),
        forwarded=is_proxied_request(request),
        operation=OPERATION,
        outcome="ok" if outcome.status < 400 else "error",
        resources=f"bot={name} stopped_turn={outcome.stopped_turn}",
        error=outcome.code,
    )


async def _restart(request: web.Request) -> web.StreamResponse:
    denied = await _host_owner_refusal(request, OPERATION)
    if denied is not None:
        return denied
    resolved = await _resolve_bot(request)
    if isinstance(resolved, web.Response):
        return resolved
    name, cfg = resolved
    state: DashboardState = request.app["state"]
    slot = await _bot_chat(request, state, name, cfg)
    if isinstance(slot, web.Response):
        return slot
    outcome = await _joined(state, slot)
    _record(request, name, outcome)
    if outcome.code:
        return _error(request, outcome.status, outcome.code, outcome.message)
    body = {
        "object": "bot.restart",
        "bot": name,
        "engine": outcome.engine,
        "stopped_turn": outcome.stopped_turn,
        "queued": len(slot._queue),
    }
    if outcome.status == 202:
        return web.json_response(body, status=202)
    return web.json_response(body)


def restart_route() -> Handler:
    """``POST /v1/crew/owner/bots/{slug}/restart``, for the machine owner alone."""
    return audit_gated(owner_route(_restart, OPERATION), _restart)
