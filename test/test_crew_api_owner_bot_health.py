"""``GET /v1/crew/owner/bots/{slug}/health`` and ``bot.health.changed``.

Each row of the health state table over a real chat slot: what the read says, that the
stalled verdict is the dashboard's own, that the event carries words only and goes to the
owner alone, and that nothing looks at a chat while no turn runs in it.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from aiohttp import web
from guide_route_helpers import run_guide_app
from member_goals_helpers import ORDINARY, _seed, _slug

from kiro_crew import members as members_mod
from kiro_crew.dashboard import crew_api_instance_events as instance_events
from kiro_crew.dashboard import crew_api_owner_bot_health as health
from kiro_crew.dashboard import routes as routes_pkg
from kiro_crew.dashboard import session_health
from kiro_crew.dashboard.chat_utils import (
    TRANSIENT_NOTICE_META_KEY,
    TRANSIENT_NOTICE_RETRYING,
    TRANSIENT_NOTICE_THROTTLE_RETRYING,
)
from kiro_crew.dashboard.state import _ChatSlot
from kiro_crew.testing.wait import async_wait_until

PATH = "/v1/crew/owner/bots/{slug}/health"
KEY = members_mod.DM_SLOT_KEY_PREFIX + "scout"


class _Turn:
    """A turn's task that has not ended."""

    def done(self) -> bool:
        return False


def _provider(alive: bool = True) -> Any:
    return SimpleNamespace(is_process_alive=lambda: alive)


@pytest.fixture
def chat(monkeypatch) -> SimpleNamespace:
    monkeypatch.setattr(
        health, "_MONITOR", session_health.SessionHealthMonitor(include_log_scan=False)
    )
    slot = _ChatSlot(KEY)
    slot.mode, slot.agent = members_mod.DM_SLOT_MODE, ORDINARY
    sessions = SimpleNamespace(
        get_provider=lambda _key: _provider(), start_in_flight=lambda _key: False
    )
    state = SimpleNamespace(
        owner_id="", _slots={KEY: slot}, sessions=sessions, subagents=None, _background_tasks=set()
    )
    return SimpleNamespace(slot=slot, state=state)


def _run(slot: _ChatSlot, *, answered: bool = True) -> None:
    """Put a running turn on *slot*, whose engine has answered unless told otherwise."""
    slot.task = _Turn()  # type: ignore[assignment]
    handle = SimpleNamespace(
        first_event_due_since=None if answered else 12.0, is_turn_active=True, _ingress_seq=1
    )
    slot._acp_client = SimpleNamespace(_handle=handle)


def _waiting_for(chat) -> str:
    turn = health._turn(chat.state, chat.slot)
    assert turn is not None and turn["stalled"] is False
    return turn["waiting_for"]


# ── the state table ──────────────────────────────────────────────────────────


def test_an_idle_chat_has_no_turn(chat) -> None:
    assert health._turn(chat.state, chat.slot) is None


def test_a_turn_that_moves_waits_for_nothing(chat) -> None:
    _run(chat.slot)
    assert _waiting_for(chat) == "none"


def test_an_open_approval(chat) -> None:
    _run(chat.slot)
    chat.slot._approval_futures["r"] = SimpleNamespace(done=lambda: False)  # type: ignore[assignment]
    assert _waiting_for(chat) == "approval"


def test_a_question(chat) -> None:
    _run(chat.slot)
    chat.slot._question_pending = True
    assert _waiting_for(chat) == "question"


@pytest.mark.parametrize(
    ("notice", "said"),
    [(TRANSIENT_NOTICE_THROTTLE_RETRYING, "rate_limit"), (TRANSIENT_NOTICE_RETRYING, "retry")],
)
def test_a_retry_says_whether_a_rate_limit_caused_it(chat, notice, said) -> None:
    _run(chat.slot)
    chat.slot._transient_5xx_retries = 1
    chat.slot.append("error", "retrying", "msg msg-err", meta={TRANSIENT_NOTICE_META_KEY: notice})
    assert _waiting_for(chat) == said


def test_an_engine_that_has_not_answered(chat) -> None:
    _run(chat.slot, answered=False)
    assert _waiting_for(chat) == "engine"
    chat.slot._acp_client = None  # still starting
    assert _waiting_for(chat) == "engine"


def test_a_wait_for_workers(chat) -> None:
    _run(chat.slot)
    chat.slot._acp_client._handle._inflight_tool = SimpleNamespace(
        tool_name="wait", dispatch_ts=1.0
    )
    chat.state.subagents = SimpleNamespace(
        running=[SimpleNamespace(parent_session_key=f"dashboard:{KEY}")]
    )
    assert _waiting_for(chat) == "workers"


def test_a_wait_tool(chat) -> None:
    _run(chat.slot)
    chat.slot._wait_state = {"until": 1}
    assert _waiting_for(chat) == "timer"


def test_stalled_is_the_dashboards_verdict_at_its_threshold(chat, monkeypatch) -> None:
    now = [1000.0]
    clock = SimpleNamespace(monotonic=lambda: now[0], time=lambda: 50_000.0)
    monkeypatch.setattr(health, "time", clock)
    _run(chat.slot, answered=False)
    health._turn(chat.state, chat.slot)
    now[0] += session_health.STALL_AFTER_SECS - 1
    assert health._turn(chat.state, chat.slot)["stalled"] is False
    now[0] += 1
    turn = health._turn(chat.state, chat.slot)
    assert turn["stalled"] is True and turn["waiting_for"] == "engine"

    # A turn that waits for a person never is, however long it waits.
    chat.slot._question_pending = True
    assert health._turn(chat.state, chat.slot)["stalled"] is False


def test_last_activity_is_when_the_turn_last_moved(chat, monkeypatch) -> None:
    mono, wall = [1000.0], [50_000.0]
    clock = SimpleNamespace(monotonic=lambda: mono[0], time=lambda: wall[0])
    monkeypatch.setattr(health, "time", clock)
    monkeypatch.setattr(_ChatSlot, "turn_started_wall", lambda _self: 49_900.0)
    _run(chat.slot)
    health._turn(chat.state, chat.slot)
    mono[0] += 90
    wall[0] += 90
    turn = health._turn(chat.state, chat.slot)
    assert (turn["started_at"], turn["last_activity_at"]) == (49_900, 50_000)
    chat.slot._acp_client._handle._ingress_seq += 1
    assert health._turn(chat.state, chat.slot)["last_activity_at"] == 50_090


@pytest.mark.parametrize(
    ("provider", "starting", "said"),
    [
        (_provider(), False, "running"),
        (_provider(alive=False), False, "stopped"),
        (None, True, "starting"),
        (None, False, "not_started"),
    ],
)
def test_the_engine_state(chat, provider, starting, said) -> None:
    chat.state.sessions.get_provider = lambda _key: provider
    chat.state.sessions.start_in_flight = lambda _key: starting
    assert health._engine_state(chat.state, chat.slot) == said


# ── the event ────────────────────────────────────────────────────────────────


@pytest.fixture
def lines(monkeypatch) -> list[tuple[str, tuple[str, str, bool]]]:
    told: list[Any] = []
    monkeypatch.setattr(health, "_announce", lambda bot, words: told.append((bot, words)))
    monkeypatch.setattr(health, "SAMPLE_SECS", 0)
    return told


@pytest.mark.asyncio
async def test_a_wait_and_its_end_are_told_once_each(chat, lines) -> None:
    _run(chat.slot)
    health.watch(chat.state, chat.slot)
    watch = health._WATCHES[chat.slot]
    health.watch(chat.state, chat.slot)
    assert health._WATCHES[chat.slot] is watch, "one watch for one chat"
    chat.slot._question_pending = True
    await async_wait_until(lambda: lines)
    chat.slot._question_pending = False
    await async_wait_until(lambda: len(lines) == 2)
    chat.slot.task = None
    await asyncio.wait_for(watch, 5)
    assert lines == [
        (ORDINARY, ("running", "question", False)),
        (ORDINARY, ("running", "none", False)),
    ]


@pytest.mark.asyncio
async def test_a_turn_that_ends_in_a_wait_is_told_idle(chat, lines) -> None:
    _run(chat.slot)
    chat.slot._question_pending = True
    health.watch(chat.state, chat.slot)
    await async_wait_until(lambda: lines)
    chat.slot.task = None
    await asyncio.wait_for(health._WATCHES[chat.slot], 5)
    assert lines[-1] == (ORDINARY, ("idle", "none", False))


@pytest.mark.asyncio
async def test_only_a_bots_own_chat_is_watched(chat, lines) -> None:
    chat.slot.mode = "chat"
    _run(chat.slot)
    health.watch(chat.state, chat.slot)
    assert chat.slot not in health._WATCHES and not chat.state._background_tasks


def test_the_line_reaches_the_owners_stream_alone(tmp_path, monkeypatch) -> None:
    log = instance_events.InstanceLog(directory=tmp_path / "instance")
    monkeypatch.setattr(instance_events, "gateway_instance_log", lambda: log)

    health._announce("scout", ("running", "approval", False))

    files = [p.name for p in (tmp_path / "instance").glob("*.jsonl")]
    assert files == [f"{instance_events.OWNER_STREAM}.jsonl"]
    text = (tmp_path / "instance" / files[0]).read_text()
    assert '"type": "bot.health.changed"' in text or '"type":"bot.health.changed"' in text


@pytest.mark.parametrize(
    "data",
    [
        {"bot": "b", "status": "idle", "waiting_for": "none"},
        {"bot": "b", "status": "idle", "waiting_for": "none", "stalled": "no"},
        {"bot": "b", "status": "idle", "waiting_for": "none", "stalled": False, "text": "x"},
    ],
)
def test_a_line_with_anything_else_is_not_believed(data) -> None:
    good = {"bot": "b", "status": "idle", "waiting_for": "none", "stalled": False}
    assert instance_events._bot_health_data(None, good)
    assert not instance_events._bot_health_data(None, data)


# ── the route ────────────────────────────────────────────────────────────────


def _route() -> tuple[str, str, Any]:
    app = web.Application()
    routes_pkg.register_all(app)
    return next(
        (r.method, r.resource.canonical, r.handler)
        for r in app.router.routes()
        if r.method == "GET" and r.resource is not None and r.resource.canonical == PATH
    )


def _get(state: Any, *, who: str = "owner", slug: str = ""):
    async def go(client):
        path = PATH.format(slug=slug or _slug(ORDINARY))
        r = await client.get(path, headers={"X-Test-Auth": who})
        return r.status, await r.json()

    return run_guide_app(go, state, extra_routes=[_route()])


def test_the_read_of_a_running_bot(chat) -> None:
    _seed()
    members_mod.write_dm_binding(_slug(ORDINARY), member=ORDINARY, slot_key=KEY)
    _run(chat.slot)
    chat.slot._question_pending = True
    chat.slot.queue_append("later")

    status, body = _get(chat.state)

    assert status == 200
    turn = body.pop("turn")
    assert body == {
        "object": "bot.health",
        "bot": ORDINARY,
        "status": "running",
        "engine": "running",
        "queued": 1,
        "stall_after_seconds": 600,
    }
    assert set(turn) == {"started_at", "last_activity_at", "waiting_for", "stalled"}
    assert turn["waiting_for"] == "question"


def test_the_read_of_a_bot_that_never_chatted(chat) -> None:
    _seed()
    status, body = _get(chat.state)
    assert status == 200
    assert (body["status"], body["engine"], body["queued"], body["turn"]) == (
        "idle",
        "not_started",
        0,
        None,
    )


def test_an_unknown_bot_is_not_found(chat) -> None:
    _seed()
    status, body = _get(chat.state, slug="nobody")
    assert (status, body["error"]["code"]) == (404, "not_found")


@pytest.mark.parametrize("who", ["app", "internal", "internal-app"])
def test_only_the_machine_owner_reads_it(chat, who) -> None:
    _seed()
    chat.state.sessions = MagicMock()
    status, body = _get(chat.state, who=who)
    assert (status, body["error"]["code"]) == (403, "owner_only")
