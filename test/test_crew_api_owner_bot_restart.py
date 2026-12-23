"""``POST /v1/crew/owner/bots/{slug}/restart``: a new engine session for one Bot's chat.

The turns here are real (``_run_chat``) over a real ``SessionManager``; only the engine
is scripted. Its stream waits until the test lets it finish or its session is shut down,
which is how an engine that never answers looks to the gateway.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from aiohttp import web
from guide_route_helpers import run_guide_app
from member_goals_helpers import ORDINARY, _seed, _slug
from test_local_turn_restart_marker import _provider_mock, _state_for_run_chat

from kiro_crew import members as members_mod
from kiro_crew.acp.transport_errors import AcpProcessDied
from kiro_crew.config import KiroCrewConfig
from kiro_crew.dashboard import chat_runner
from kiro_crew.dashboard import crew_api_owner_bot_restart as restart
from kiro_crew.dashboard import engine_restart_hold
from kiro_crew.dashboard import routes as routes_pkg
from kiro_crew.dashboard import turn_end_event
from kiro_crew.dashboard.chat import _run_chat
from kiro_crew.providers.base import EVENT_COMPLETE, EVENT_TEXT_CHUNK, LLMEvent
from kiro_crew.runtime_ownership import RUNTIME_OWNERSHIP
from kiro_crew.session import SessionManager
from kiro_crew.shared_crew import admission_entry, admission_gate
from kiro_crew.shared_crew.admission import OperationState
from kiro_crew.testing.wait import FALLBACK_TIMEOUT_SECS, async_wait_until

PATH = "/v1/crew/owner/bots/{slug}/restart"
#: An ordinary chat key: only the member-thread endpoint makes a Bot's own.
KEY = "chat-scout"
SESSION = f"dashboard:{KEY}"


class Engine:
    """The scripted engine: each session it starts, in order, and what each was asked."""

    def __init__(self) -> None:
        self.providers: list[Any] = []
        self.asked: list[tuple[int, str]] = []
        self.blocks = True
        self.fail_starts = False
        self.start_gate: asyncio.Event | None = None
        self.shutdown_gate: asyncio.Event | None = None
        self.aborts: list[str] = []

    def factory(self, session_key=None, agent=None, channel_id=None, **kwargs):
        number = len(self.providers)
        p = _provider_mock()
        p.number, p.dead, p.finish = number, asyncio.Event(), asyncio.Event()
        p.memory_mode = kwargs.get("memory_mode", "persistent")
        p.spawn_identity, p._runtime = "", None
        p.disown_work_dir = MagicMock()
        p.has_active_turn = lambda: False
        p.is_process_alive = lambda: not p.dead.is_set()
        p.is_alive = p.is_process_alive
        p.runtime_abort_target = lambda: None
        p.client._pid = None
        p.exit_code = None

        async def start(*_a, **_k):
            if self.start_gate is not None:
                await self.start_gate.wait()
            if self.fail_starts:
                raise RuntimeError("the engine is not installed")

        async def shutdown(*_a, **_k):
            if self.shutdown_gate is not None:
                await self.shutdown_gate.wait()
            p.dead.set()

        async def stream(message, *_a, **_k):
            self.asked.append((number, message if isinstance(message, str) else str(message)))
            if self.blocks and number == 0:
                yield LLMEvent(kind=EVENT_TEXT_CHUNK, text="partial")
                waits = [asyncio.ensure_future(e.wait()) for e in (p.dead, p.finish)]
                await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
                [w.cancel() for w in waits]
                if p.dead.is_set():
                    raise AcpProcessDied("the engine process exited")
            else:
                yield LLMEvent(kind=EVENT_TEXT_CHUNK, text="done")
            yield LLMEvent(kind=EVENT_COMPLETE, stop_reason="end_turn")

        p.start, p.shutdown = AsyncMock(side_effect=start), AsyncMock(side_effect=shutdown)
        p.stream, p.stream_command = stream, stream
        self.providers.append(p)
        return p


def _ends(chat) -> list[str]:
    """The result word of every turn end the gateway sent."""
    return [
        call.args[1]["result"]
        for call in chat.state.broadcast_ws.call_args_list
        if call.args[0] == turn_end_event.CHAT_TURN_COMPLETED
    ]


@pytest_asyncio.fixture
async def chat(tmp_path, monkeypatch):
    """A Bot's chat over a real session manager, idle and with no engine yet."""
    _seed()
    engine = Engine()
    state = _state_for_run_chat(tmp_path, monkeypatch)
    cfg = KiroCrewConfig()
    state.sessions = SessionManager(cfg, provider_factory=engine.factory)
    slot = state.get_or_create_slot(KEY)
    slot.mode, slot.agent, slot._titled = members_mod.DM_SLOT_MODE, ORDINARY, True
    yield SimpleNamespace(state=state, slot=slot, engine=engine)
    for provider in engine.providers:
        provider.finish.set()
    if slot.task is not None:
        await asyncio.wait({slot.task}, timeout=FALLBACK_TIMEOUT_SECS)
    await state.sessions.close_all()


async def _turn(chat, text: str = "do something long"):
    """Start a turn and wait until the engine has the message and sent text."""
    chat.slot.append("user", text, "msg msg-u")
    chat.slot.task = asyncio.create_task(_run_chat(chat.state, chat.slot, text))
    await async_wait_until(lambda: chat.engine.asked)
    return chat.slot.task


async def _quiet(chat) -> None:
    await async_wait_until(lambda: not chat.slot.turn_running and not chat.slot._queue)


def _asked(chat, text: str) -> list[int]:
    return [number for number, message in chat.engine.asked if text in message]


# ── the state table ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_an_idle_chat_gets_a_new_engine_session(chat) -> None:
    await chat.state.sessions.get_or_create(SESSION)
    chat.state.sessions.release(SESSION)

    outcome = await restart.restart_chat(chat.state, chat.slot)

    assert (outcome.status, outcome.engine, outcome.stopped_turn) == (200, "running", False)
    assert chat.engine.providers[0].dead.is_set()
    assert chat.state.sessions.get_provider(SESSION) is chat.engine.providers[1]
    # Nothing was stopped, so the transcript says nothing of a stop.
    assert not chat.slot.messages


@pytest.mark.asyncio
async def test_a_running_turn_ends_cancelled_and_is_not_sent_again(chat) -> None:
    turn = await _turn(chat)

    outcome = await restart.restart_chat(chat.state, chat.slot)

    assert (outcome.status, outcome.engine, outcome.stopped_turn) == (200, "running", True)
    assert turn.done() and _ends(chat) == ["cancelled"]
    await _quiet(chat)
    # The old turn's own cleanup leaves the new session alone.
    assert chat.state.sessions.get_provider(SESSION) is chat.engine.providers[1]
    assert not chat.engine.providers[1].dead.is_set()
    assert not [m for m in chat.slot.messages if m["role"] == "error"]
    assert _asked(chat, "do something long") == [0]
    assert [m["content"] for m in chat.slot.messages if m["role"] == "user"] == [
        "do something long"
    ]
    assert any("partial" in str(m.get("content")) for m in chat.slot.messages)
    assert chat.slot._stop_state == "idle" and not chat.slot.running


@pytest.mark.asyncio
async def test_queued_messages_run_once_on_the_new_session(chat) -> None:
    await _turn(chat)
    chat.slot.queue_append("the next job")

    outcome = await restart.restart_chat(chat.state, chat.slot)

    assert outcome.status == 200
    await _quiet(chat)
    assert _asked(chat, "the next job") == [1]


@pytest.mark.asyncio
async def test_a_queued_message_waits_until_the_new_engine_is_there(chat, monkeypatch) -> None:
    """Started sooner, its turn would start a second engine beside the restart's."""
    await _turn(chat)
    chat.slot.queue_append("the next job")
    seen: list[tuple[int, int]] = []
    wait = restart._await_engine

    async def _watched(*args):
        before = len(chat.slot._queue)
        answer = await wait(*args)
        seen.append((before, len(chat.slot._queue)))
        return answer

    monkeypatch.setattr(restart, "_await_engine", _watched)
    assert (await restart.restart_chat(chat.state, chat.slot)).engine == "running"

    assert seen == [(1, 1)]
    await _quiet(chat)
    assert _asked(chat, "the next job") == [1] and len(chat.engine.providers) == 2


@pytest.mark.asyncio
async def test_a_retry_queued_before_the_restart_is_dropped(chat) -> None:
    """An engine that died has its message queued again before anyone presses."""
    from kiro_crew.dashboard.chat_utils import SYNTHETIC_RECOVERY_KIND
    from kiro_crew.subagent import SubagentDelivery

    await _turn(chat)
    chat.slot.queue_insert(0, "do something long", kind=SYNTHETIC_RECOVERY_KIND)
    chat.slot.queue_insert(1, "a worker's report", kind=SYNTHETIC_RECOVERY_KIND)
    chat.slot.note_pending_subagent_delivery(
        "a worker's report", [SubagentDelivery("w-1", 1.0, 0.0)]
    )
    chat.slot.queue_append("the next job")

    assert (await restart.restart_chat(chat.state, chat.slot)).status == 200

    await _quiet(chat)
    # The new session reads the old text as history, so the rows tell what was sent.
    rows = [r["role"] for r in chat.slot.messages if r["content"] == "do something long"]
    assert rows == ["user"]
    assert _asked(chat, "the next job") and _asked(chat, "a worker's report")


@pytest.mark.asyncio
async def test_a_turn_that_ends_by_itself_leaves_the_queue_for_the_new_session(chat) -> None:
    """The old turn may finish while its session is still being ended. Its tail then
    hands the queue on, and a message started there would die with the old session."""
    await _turn(chat)
    chat.slot.queue_append("the next job")
    chat.engine.shutdown_gate = asyncio.Event()
    real_abort = chat.state.sessions._send_abort_for_session
    entered, go_on = asyncio.Event(), asyncio.Event()

    async def slow_abort(key, session):
        entered.set()
        await go_on.wait()
        await real_abort(key, session)

    chat.state.sessions._send_abort_for_session = slow_abort
    running = asyncio.create_task(restart.restart_chat(chat.state, chat.slot))
    await async_wait_until(entered.is_set)
    chat.engine.providers[0].finish.set()
    await async_wait_until(lambda: not chat.slot.turn_running)
    assert _asked(chat, "the next job") == []
    go_on.set()
    chat.engine.shutdown_gate.set()

    assert (await running).status == 200
    await _quiet(chat)
    assert _asked(chat, "the next job") == [1]


def _waiting_for_admission(chat) -> asyncio.Task:
    """A send that waits for its turn's admission, as ``chat_send`` dispatches one."""
    cancelled = asyncio.Event()
    work = SimpleNamespace(
        work_id="w-1", revision=1, state=OperationState.CANCELLED, reason=None, to_public_dict=dict
    )

    async def cancel(_work_id, *, expected_revision):
        cancelled.set()

    async def run(turn, *, revalidate):
        await cancelled.wait()
        turn.close()
        raise admission_gate.AdmissionEnded(work)

    admission = SimpleNamespace(
        work=work, run=run, service=SimpleNamespace(live_work=lambda _id: work, cancel=cancel)
    )
    return asyncio.create_task(
        admission_entry.admitted_chat_turn(
            KEY,
            admission,
            _run_chat(chat.state, chat.slot, "not yet"),
            still_live=lambda: True,
            on_ended=lambda: None,
            stoppable=True,
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["admission", "preparing"])
async def test_a_turn_not_yet_at_the_engine_ends_with_a_live_session(
    chat, monkeypatch, stage
) -> None:
    """The session is ended under it, which alone does not end such a turn."""
    await chat.state.sessions.get_or_create(SESSION)
    chat.state.sessions.release(SESSION)
    if stage == "admission":
        chat.slot.task = _waiting_for_admission(chat)
        await async_wait_until(lambda: KEY in admission_entry._WAITING_SENDS)
    else:
        reached = asyncio.Event()

        async def _never(_turn):
            reached.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(chat_runner, "_turn_build_prompt", _never)
        chat.slot.task = asyncio.create_task(_run_chat(chat.state, chat.slot, "not yet"))
        await async_wait_until(reached.is_set)

    outcome = await restart.restart_chat(chat.state, chat.slot)

    assert (outcome.status, outcome.engine, outcome.stopped_turn) == (200, "running", True)
    assert not chat.slot.running and chat.slot._stop_state == "idle"
    assert _asked(chat, "not yet") == [] and len(chat.engine.providers) == 2


def _arm_synthesis(chat, monkeypatch) -> None:
    """The last of two workers' results is being taken: a summary turn is owed."""
    chat.state.subagents = MagicMock(
        running_agents_for=MagicMock(return_value=[]),
        has_in_memory_pending_work_for=MagicMock(return_value=False),
        queued_count_or_none_async=AsyncMock(return_value=0),
    )
    chat.slot._pending_synthesis, chat.slot._synthesis_completion_turns = True, 2
    monkeypatch.setattr(chat_runner, "_SYNTHESIS_RECHECK_SECS", 0)


def _summaries(chat) -> list[int]:
    return _asked(chat, chat_runner.SUBAGENT_SYNTHESIS_PROMPT)


@pytest.mark.asyncio
@pytest.mark.parametrize("queued", [[], ["the next job"]], ids=["empty", "queued"])
async def test_the_summary_of_workers_results_waits_for_the_new_engine(
    chat, monkeypatch, queued
) -> None:
    """Started by the stopped turn's end, it would run ahead of the kept queue and the
    restart would take its turn for the stopped one. A kept message takes its place, as
    at any other turn's end."""
    await _turn(chat)
    _arm_synthesis(chat, monkeypatch)
    for text in queued:
        chat.slot.queue_append(text)
    during: list[tuple[bool, bool]] = []
    wait = restart._await_engine

    async def _watched(*args):
        during.append((chat.slot.turn_running, chat.slot._pending_synthesis))
        return await wait(*args)

    monkeypatch.setattr(restart, "_await_engine", _watched)
    outcome = await restart.restart_chat(chat.state, chat.slot)

    assert (outcome.status, outcome.engine) == (200, "running")
    assert during == [(False, True)]
    await async_wait_until(lambda: len(chat.engine.asked) == 2)
    await _quiet(chat)
    assert len(chat.engine.providers) == 2 and not chat.slot._pending_synthesis
    assert _summaries(chat) == ([] if queued else [1])
    assert _asked(chat, "the next job") == ([1] if queued else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["timer", "launched"])
async def test_a_summary_already_on_its_way_stays_armed(chat, monkeypatch, path) -> None:
    """Its timer, or its task, was there before the restart took the chat."""
    _arm_synthesis(chat, monkeypatch)
    engine_restart_hold.hold(chat.slot)
    if path == "timer":
        chat_runner._arm_synthesis_recheck(chat.state, chat.slot)
        await async_wait_until(lambda: chat.slot._synthesis_recheck is None)
    else:
        chat_runner._launch_synthesis(chat.state, chat.slot)
    await asyncio.gather(*chat.state._background_tasks)
    engine_restart_hold.release(chat.slot)

    assert chat.slot._pending_synthesis and not chat.slot.turn_running
    assert _summaries(chat) == []


@pytest.mark.asyncio
async def test_a_pending_approval_is_released(chat) -> None:
    await _turn(chat)
    waiting = asyncio.get_running_loop().create_future()
    chat.slot._approval_futures["req-1"] = waiting

    outcome = await restart.restart_chat(chat.state, chat.slot)

    assert outcome.status == 200 and waiting.done()


@pytest.mark.asyncio
async def test_a_dead_engine_is_replaced(chat) -> None:
    turn = await _turn(chat)
    provider = chat.engine.providers[0]
    provider.is_process_alive = lambda: False  # dead, and its turn has not noticed

    outcome = await restart.restart_chat(chat.state, chat.slot)

    assert (outcome.status, outcome.engine) == (200, "running")
    assert turn.done() and _ends(chat) == ["cancelled"]


@pytest.mark.asyncio
async def test_two_presses_restart_once(chat) -> None:
    await _turn(chat)
    first, second = await asyncio.gather(
        restart._joined(chat.state, chat.slot), restart._joined(chat.state, chat.slot)
    )
    assert first is second and first.status == 200
    assert len(chat.engine.providers) == 2


@pytest.mark.asyncio
async def test_a_caller_that_goes_away_does_not_stop_the_restart(chat) -> None:
    await _turn(chat)
    caller = asyncio.create_task(restart._joined(chat.state, chat.slot))
    await async_wait_until(lambda: chat.slot in restart._IN_FLIGHT)
    caller.cancel()
    outcome = await restart._IN_FLIGHT[chat.slot]
    assert outcome.status == 200 and not chat.slot.running


@pytest.mark.asyncio
async def test_a_message_sent_during_the_restart_reads_the_chat_as_busy(chat) -> None:
    """A send looks at these two: either one makes it queue its message."""
    await _turn(chat)
    chat.engine.shutdown_gate = asyncio.Event()
    running = asyncio.create_task(restart.restart_chat(chat.state, chat.slot))
    await async_wait_until(lambda: engine_restart_hold.holds(chat.slot))
    assert chat.slot._turn_admission_reserved
    chat.slot.queue_append("sent meanwhile")
    chat.engine.shutdown_gate.set()
    assert (await running).status == 200
    await _quiet(chat)
    assert _asked(chat, "sent meanwhile") == [1]


@pytest.mark.asyncio
async def test_a_chat_being_compacted_is_refused_and_untouched(chat, monkeypatch) -> None:
    turn = await _turn(chat)
    monkeypatch.setattr(chat.state.sessions, "is_compacting", lambda _key: True)
    monkeypatch.setattr(chat.state.sessions, "compaction_waits_for_turn", lambda _key: False)

    outcome = await restart.restart_chat(chat.state, chat.slot)

    assert (outcome.status, outcome.code) == (409, "chat_busy")
    assert not turn.done() and not engine_restart_hold.holds(chat.slot)
    assert not chat.slot._turn_admission_reserved and chat.slot._stop_state == "idle"


@pytest.mark.asyncio
async def test_live_workers_in_the_same_session_refuse_it(chat, monkeypatch) -> None:
    turn = await _turn(chat)
    monkeypatch.setattr(chat.state.sessions, "shared_child_ids", lambda _key: ("a-1", "a-2"))

    outcome = await restart.restart_chat(chat.state, chat.slot)

    assert (outcome.status, outcome.code) == (409, "workers_running")
    assert "a-1, a-2" in outcome.message and not turn.done()

    # A dead engine has none left to protect.
    chat.engine.providers[0].is_process_alive = lambda: False
    assert (await restart.restart_chat(chat.state, chat.slot)).status == 200


@pytest.mark.asyncio
async def test_an_engine_that_cannot_start_is_said(chat) -> None:
    turn = await _turn(chat)
    chat.engine.fail_starts = True

    outcome = await restart.restart_chat(chat.state, chat.slot)

    assert (outcome.status, outcome.code) == (503, "engine_start_failed")
    assert turn.done() and outcome.stopped_turn and not chat.slot.running


@pytest.mark.asyncio
async def test_a_slow_start_is_said(chat, monkeypatch) -> None:
    await _turn(chat)
    monkeypatch.setattr(restart, "START_WAIT_SECS", 0)
    chat.engine.start_gate = asyncio.Event()

    outcome = await restart.restart_chat(chat.state, chat.slot)

    assert (outcome.status, outcome.engine) == (202, "starting")
    chat.engine.start_gate.set()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure, answer",
    [(None, (200, "not_started", "")), (RuntimeError("no"), (503, "", "engine_start_failed"))],
)
async def test_a_first_start_that_stands_down_is_not_a_failed_one(
    chat, monkeypatch, failure, answer
) -> None:
    from kiro_crew.dashboard import chat_runner

    asked: list[bool] = []

    def _start(state, slot, *, allow_resume, on_ended, **_kw):
        async def _run() -> None:
            on_ended(failure)

        asked.append(allow_resume)
        return asyncio.create_task(_run())

    monkeypatch.setattr(chat_runner, "schedule_eager_spawn", _start)
    outcome = await restart.restart_chat(chat.state, chat.slot)
    assert (outcome.status, outcome.engine, outcome.code) == answer
    # Nothing to resume: a resume start would do nothing and say nothing.
    assert asked == [False]


@pytest.mark.asyncio
async def test_no_engine_and_none_started_ahead_of_a_message(chat) -> None:
    outcome = await restart.restart_chat(chat.state, chat.slot)
    assert (outcome.status, outcome.engine) == (200, "not_started")


# ── a process other chats share ──────────────────────────────────────────────


async def _hard_stop(chat, monkeypatch, *, leases: int, spare: bool) -> tuple[list, list]:
    await chat.state.sessions.get_or_create(SESSION)
    chat.state.sessions.release(SESSION)
    chat.engine.providers[0].client._pid = 4242
    closed: list[int] = []
    aborted: list[str] = []

    async def abort(key, _session):
        aborted.append(key)

    monkeypatch.setattr(RUNTIME_OWNERSHIP, "close_to_joins", lambda pid: closed.append(pid) or 1)
    monkeypatch.setattr(RUNTIME_OWNERSHIP, "leases_on_pid", lambda _pid: leases)
    chat.state.sessions._send_abort_for_session = abort
    await chat.state.sessions.stop_turn(
        SESSION, force=True, preserve_queue=True, spare_cotenants=spare
    )
    return closed, aborted


@pytest.mark.asyncio
async def test_a_shared_process_is_left_to_the_other_chats(chat, monkeypatch) -> None:
    # The abort names the process: it would cancel the other chats' tool calls too.
    assert await _hard_stop(chat, monkeypatch, leases=2, spare=True) == ([4242], [])


@pytest.mark.asyncio
async def test_a_process_of_its_own_is_aborted(chat, monkeypatch) -> None:
    closed, aborted = await _hard_stop(chat, monkeypatch, leases=1, spare=True)
    assert closed == [4242] and len(aborted) == 1


@pytest.mark.asyncio
async def test_the_dashboards_hard_stop_is_unchanged(chat, monkeypatch) -> None:
    closed, aborted = await _hard_stop(chat, monkeypatch, leases=2, spare=False)
    assert closed == [] and len(aborted) == 1


# ── the route ────────────────────────────────────────────────────────────────


def _route() -> tuple[str, str, Any]:
    app = web.Application()
    routes_pkg.register_all(app)
    return next(
        (r.method, r.resource.canonical, r.handler)
        for r in app.router.routes()
        if r.resource is not None and r.resource.canonical == PATH
    )


def _post(monkeypatch, outcome: restart.Outcome | None, *, who: str = "owner", slug: str = ""):
    """Call the route with the restart itself scripted; the answer and how often it ran."""
    _seed()
    ran: list[Any] = []
    slot = SimpleNamespace(_queue=[{"id": "q1"}])

    async def bot_chat(*_a):
        return slot

    async def joined(_state, _slot):
        ran.append(_slot)
        return outcome

    monkeypatch.setattr(restart, "_bot_chat", bot_chat)
    monkeypatch.setattr(restart, "_joined", joined)

    async def go(client):
        path = PATH.format(slug=slug or _slug(ORDINARY))
        r = await client.post(path, headers={"X-Test-Auth": who})
        return r.status, await r.json()

    state = SimpleNamespace(owner_id="", _slots={})
    return *run_guide_app(go, state, extra_routes=[_route()]), len(ran)  # type: ignore[arg-type]


def test_the_answer_names_the_bot_and_what_happened(monkeypatch) -> None:
    status, body, _ = _post(monkeypatch, restart.Outcome(engine="running", stopped_turn=True))
    assert status == 200
    assert body == {
        "object": "bot.restart",
        "bot": ORDINARY,
        "engine": "running",
        "stopped_turn": True,
        "queued": 1,
    }


def test_a_start_that_failed_is_not_a_success(monkeypatch) -> None:
    outcome = restart.Outcome(status=503, code="engine_start_failed", message="no engine")
    status, body, _ = _post(monkeypatch, outcome)
    assert status == 503 and body["error"]["code"] == "engine_start_failed"


def test_an_unknown_bot_is_not_found(monkeypatch) -> None:
    status, body, ran = _post(monkeypatch, None, slug="nobody")
    assert (status, body["error"]["code"], ran) == (404, "not_found", 0)


@pytest.mark.parametrize("who", ["app", "internal", "internal-app"])
def test_only_the_machine_owner_restarts(monkeypatch, who) -> None:
    status, body, ran = _post(monkeypatch, None, who=who)
    assert (status, body["error"]["code"], ran) == (403, "owner_only", 0)
