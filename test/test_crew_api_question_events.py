"""``question.requested`` and ``question.resolved`` on the owner's instance stream and on
the chat's own stream: ids and state words, one start and one end per question, nothing
of a chat the chat list leaves out, and a ``410`` after a restart that lost an end."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest
import test_crew_api_questions as kit
from aiohttp import web

from kiro_crew.dashboard import crew_api_chat_event_records as chat_records
from kiro_crew.dashboard import crew_api_chat_events as chat_events
from kiro_crew.dashboard import crew_api_chat_list_events as list_events
from kiro_crew.dashboard import crew_api_chat_turn_events as turn_events
from kiro_crew.dashboard import crew_api_events as events
from kiro_crew.dashboard import crew_api_instance_events as instance_events
from kiro_crew.dashboard import crew_api_question_index as index
from kiro_crew.dashboard import question_receivers
from kiro_crew.dashboard.crew_api_chat_event_records import ChatLog
from kiro_crew.dashboard.crew_api_event_records import Resync
from kiro_crew.dashboard.crew_api_instance_events import OWNER_STREAM, InstanceLog
from kiro_crew.testing.wait import await_until

client = kit.client  # the route fixture of the question routes
_hermetic_home = kit._hermetic_home


@pytest.fixture
def logs(client, tmp_path, monkeypatch) -> SimpleNamespace:
    """The two streams' logs of a gateway that publishes, with no chat stream open."""
    owner = InstanceLog(directory=tmp_path / "instance")
    chat = ChatLog(directory=tmp_path / "chat")
    monkeypatch.setattr(instance_events, "gateway_instance_log", lambda: owner)
    monkeypatch.setattr(chat_events, "gateway_chat_log", lambda: chat)
    monkeypatch.setattr(chat_records, "gateway_chat_log", lambda: chat)
    monkeypatch.setattr(chat_records, "_gateway", chat)
    monkeypatch.setattr(list_events, "_book_path", lambda: tmp_path / list_events.BOOK_FILE)
    list_events.serve(client.state)
    chat_events._chats(client.state).loaded = True
    return SimpleNamespace(owner=owner, chat=chat)


async def _settle(state: Any) -> None:
    while (task := turn_events._NEWEST.get(state)) is not None and not task.done():
        await await_until(task, what="the queued event lines")


async def _open_chat_stream(client, logs) -> str:
    chats = await index.owner_chats(client.state)
    chat = question_receivers._listed_chat(client.state, chats, kit.SLOT)
    logs.chat.create(chat)
    chat_events.opened(client.state, chat)
    return chat


def _about_questions(log: Any, key: str) -> list[tuple[str, dict[str, Any]]]:
    lines = log.events_after(key, 0, 1000)["events"]
    return [(e["type"], e["data"]) for e in lines if e["type"].startswith("question.")]


async def _shut_down(client, logs) -> None:
    app = web.Application()
    app[events.CONVERSATIONS_KEY] = SimpleNamespace(events=InstanceLog(), instance=logs.owner)
    app["state"] = client.state
    await events.close_event_waits(app)


# -- what is written ---------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", index.KINDS)
@pytest.mark.parametrize("action", ["accept", "decline"])
async def test_a_start_and_an_end_reach_both_streams_as_ids(client, logs, kind, action):
    chat = await _open_chat_stream(client, logs)
    question = await kit._ask(client, kind)
    body = kit.ACCEPT[kind] if action == "accept" else {"action": action}
    status, row = await kit._answer(client, question, body)
    assert status == 200
    await _settle(client.state)
    ending = {"question_id": question, "state": row["state"]}
    if row["ended_reason"] is not None:
        ending["ended_reason"] = row["ended_reason"]
    asked = {"question_id": question, "kind": kind}
    assert _about_questions(logs.chat, chat) == [
        ("question.requested", asked),
        ("question.resolved", ending),
    ]
    assert _about_questions(logs.owner, OWNER_STREAM) == [
        ("question.requested", {"chat": chat, **asked}),
        ("question.resolved", {"chat": chat, **ending}),
    ]
    written = json.dumps(
        [logs.owner.events_after(OWNER_STREAM, 0, 99), logs.chat.events_after(chat, 0, 99)]
    )
    for text in (kit.LINK, "Really?", "Which colour?", "Red", "confirm", "probe", "deploy"):
        assert text not in written


@pytest.mark.asyncio
async def test_a_question_of_a_running_turn_names_the_turn_on_the_chats_stream(client, logs):
    chat = await _open_chat_stream(client, logs)
    slot = client.state._slots[kit.SLOT]
    chat_events.turn_started(client.state, slot, 7)
    question = await kit._ask(client, index.FORM)
    await kit._answer(client, question, {"action": "decline"})
    await _settle(client.state)
    assert [data["turn"] for _kind, data in _about_questions(logs.chat, chat)] == [7, 7]
    assert all("turn" not in data for _k, data in _about_questions(logs.owner, OWNER_STREAM))
    chat_events.turn_ended(client.state, slot, 7, "completed", replied=False)
    await _settle(client.state)


@pytest.mark.asyncio
@pytest.mark.parametrize(("kind", "end", "ending"), kit.ENDINGS)
async def test_every_ending_is_announced_once(client, logs, kind, end, ending):
    question = await kit._ask(client, kind)
    await end(client)
    await await_until(asyncio.gather(*client.turns, return_exceptions=True), what="the turn")
    # A late answer is refused and announces nothing more.
    assert (await kit._answer(client, question, kit.ACCEPT[kind]))[0] == 409
    await _settle(client.state)
    [_start, (name, data)] = _about_questions(logs.owner, OWNER_STREAM)
    assert name == "question.resolved"
    assert (data["state"], data["ended_reason"]) == ending


@pytest.mark.asyncio
@pytest.mark.parametrize("how", kit.HIDDEN)
async def test_a_chat_the_list_leaves_out_gets_no_event(client, logs, how):
    chat = await _open_chat_stream(client, logs)
    kit._hide(client.state._slots[kit.SLOT], how)
    await kit._elicit(client)
    client.state._slots[kit.SLOT]._approval_futures["rid"].set_result("decline")
    await await_until(client.turns[0])
    await _settle(client.state)
    assert _about_questions(logs.owner, OWNER_STREAM) == []
    assert _about_questions(logs.chat, chat) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("closed", [False, True])
@pytest.mark.parametrize("how", kit.HIDDEN)
async def test_a_chat_hidden_while_its_question_waits_gets_no_end(client, logs, how, closed):
    chat = await _open_chat_stream(client, logs)
    await kit._ask(client, index.FORM)
    await _settle(client.state)
    slot = client.state._slots[kit.SLOT]
    kit._hide(slot, how)
    if closed:
        del client.state._slots[kit.SLOT]
    slot._approval_futures["rid"].set_result("decline")
    await await_until(client.turns[0])
    await _settle(client.state)
    [question] = index.gateway_question_index(client.state).questions()
    assert question.state == "declined"
    for log, key in ((logs.owner, OWNER_STREAM), (logs.chat, chat)):
        assert [name for name, _data in _about_questions(log, key)] == ["question.requested"]


@pytest.mark.asyncio
async def test_a_chat_closed_while_its_question_waits_still_gets_the_end(client, logs):
    question = await kit._ask(client, index.FORM)
    await _settle(client.state)
    slot = client.state._slots.pop(kit.SLOT)
    slot._approval_futures["rid"].set_result("decline")
    await await_until(client.turns[0])
    await _settle(client.state)
    [(_name, asked), (name, ended)] = _about_questions(logs.owner, OWNER_STREAM)
    assert name == "question.resolved"
    assert (ended["question_id"], ended["chat"]) == (question, asked["chat"])
    assert (ended["state"], ended["ended_reason"]) == index.DECLINED


@pytest.mark.asyncio
async def test_with_no_chat_stream_open_only_the_owners_stream_is_written(client, logs):
    await kit._ask(client, index.FORM)
    await _settle(client.state)
    assert len(_about_questions(logs.owner, OWNER_STREAM)) == 1
    assert not logs.chat.directory.exists() or not list(logs.chat.directory.iterdir())


def test_no_app_scope_reads_the_question_events() -> None:
    assert not {"question.requested", "question.resolved"} & set(events.INSTANCE_EVENT_SCOPES)


@pytest.mark.asyncio
async def test_an_event_that_cannot_be_written_never_changes_the_answer(client, logs, monkeypatch):
    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("no events")

    monkeypatch.setattr(list_events, "_chain", broken)
    monkeypatch.setattr(chat_events, "question_event", broken)
    await kit._elicit(client)
    [row] = await kit._listed(client)
    status, _body = await kit._answer(client, row["id"], kit.ACCEPT[index.FORM])
    assert status == 200
    await await_until(client.turns[0])
    client.sent.assert_awaited_once_with("rid", "accept", {"confirm": True})


# -- a gateway that stops ------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["waiting", "ended-while-stopping", "start-still-queued"])
async def test_a_question_without_a_written_end_makes_readers_resync(client, logs, when):
    chat = await _open_chat_stream(client, logs)
    gate = asyncio.Event()
    if when == "start-still-queued":
        list_events._chain(client.state, gate.wait, on_loop=True)
    question = await kit._ask(client, index.FORM)
    if when != "start-still-queued":
        await _settle(client.state)
    if when != "waiting":
        list_events.stop(client.state)
        await kit._answer(client, question, {"action": "decline"})
    gate.set()
    await _shut_down(client, logs)
    with pytest.raises(Resync):
        InstanceLog(directory=logs.owner.directory).events_after(OWNER_STREAM, 1, 10)
    with pytest.raises(Resync):
        ChatLog(directory=logs.chat.directory).events_after(chat, 1, 10)


@pytest.mark.asyncio
@pytest.mark.parametrize("asked", [False, True])
async def test_with_no_question_waiting_a_clean_stop_keeps_every_cursor(client, logs, asked):
    chat = await _open_chat_stream(client, logs)
    logs.owner.prepare_if_open()
    if asked:
        question = await kit._ask(client, index.FORM)
        await kit._answer(client, question, {"action": "decline"})
        await await_until(client.turns[0])
        await _settle(client.state)
    await _shut_down(client, logs)
    lines = 2 if asked else 0
    after = InstanceLog(directory=logs.owner.directory).events_after(OWNER_STREAM, lines, 10)
    assert (after["events"], after["latest_seq"]) == ([], lines)
    after = ChatLog(directory=logs.chat.directory).events_after(chat, lines, 10)
    assert (after["events"], after["latest_seq"]) == ([], lines)
