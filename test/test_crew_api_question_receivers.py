"""Which API clients of the machine owner a question card may open for
(``question_receivers``): one that just read the waiting questions, or one that holds
an event stream open that asks for them, and only while its credential holds."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest
import test_crew_api_questions as kit
from test_crew_api_approvals import AS_APP, AS_OWNER, OWNER
from token_auth_helpers import _session_token, clear_nonces  # noqa: F401 -- autouse fixture

from kiro_crew.dashboard import crew_api_question_index as index
from kiro_crew.dashboard import question_receivers as receivers
from kiro_crew.dashboard import token_auth_tokens
from kiro_crew.dashboard.state import SlotOrigin
from kiro_crew.dashboard.token_auth import revoke_access_cookie
from kiro_crew.testing.wait import async_wait_until, await_until

client = kit.client  # the route fixture of the question routes
_hermetic_home = kit._hermetic_home

EVENTS = "/v1/crew/events"


class _Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch) -> _Clock:
    clock = _Clock()
    monkeypatch.setattr(receivers, "monotonic", clock)
    return clock


async def _chat_of(client, slot: str) -> str:
    chat = receivers._listed_chat(client.state, await index.owner_chats(client.state), slot)
    assert chat is not None
    return chat


async def _events(client, headers: dict[str, str] | None = None, **params: str):
    response = await client.get(EVENTS, params=params, headers=headers or AS_OWNER)
    return response.status, await response.json()


# -- a read of the list ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_list_read_counts_for_sixty_seconds(client, clock):
    assert await receivers.owner_client_watches(client.state, kit.SLOT) is False
    await kit._listed(client)
    clock.now += receivers.LIST_LIVE_SECS
    assert await receivers.owner_client_watches(client.state, kit.SLOT) is True
    clock.now += 1
    assert await receivers.owner_client_watches(client.state, kit.SLOT) is False


@pytest.mark.asyncio
async def test_a_read_of_ended_questions_or_of_one_question_does_not_count(client):
    await kit._listed(client, state="answered")
    await kit._get(client, f"{kit.LIST}/que_unknown")
    assert await receivers.owner_client_watches(client.state, kit.SLOT) is False


@pytest.mark.asyncio
async def test_a_client_that_names_a_chat_counts_for_that_chat_alone(client):
    client.state.get_or_create_slot("other", origin=SlotOrigin.USER)
    await kit._listed(client, chat=await _chat_of(client, "other"))
    assert await receivers.owner_client_watches(client.state, "other") is True
    assert await receivers.owner_client_watches(client.state, kit.SLOT) is False


@pytest.mark.asyncio
async def test_a_card_opened_for_a_client_that_left_waits_for_its_own_window(client, clock):
    question = await kit._ask(client, index.CHOICE)
    clock.now += receivers.LIST_LIVE_SECS + 1
    assert await receivers.owner_client_watches(client.state, kit.SLOT) is False
    outcome = await client.state.wait_agent_ask("a1", kit.SESSION, 0)
    assert outcome["status"] == "pending"
    assert (await kit._answer(client, question, kit.ACCEPT[index.CHOICE]))[0] == 200


@pytest.mark.asyncio
async def test_with_no_client_no_card_opens(client):
    asked = await client.state.open_agent_ask("a1", kit.SLOT, kit.SESSION, kit.ASKED)
    assert asked == 0
    assert index.gateway_question_index(client.state).questions() == []


# -- an open event stream ----------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", ["wait", "sse"])
async def test_an_open_stream_counts_until_it_closes(client, stream):
    headers = dict(AS_OWNER)
    if stream == "sse":
        headers["Accept"] = "text/event-stream"
    held = asyncio.ensure_future(
        client.get(
            EVENTS, params={"questions": "true", "since": "0", "wait": "30"}, headers=headers
        )
    )

    def streams() -> Any:
        return receivers._receivers(client.state).streams

    await async_wait_until(lambda: bool(streams()))
    assert await receivers.owner_client_watches(client.state, kit.SLOT) is True
    if stream == "sse":
        (await await_until(held, what="the stream's headers")).close()
    else:
        held.cancel()
    await async_wait_until(lambda: not streams())
    assert await receivers.owner_client_watches(client.state, kit.SLOT) is False


@pytest.mark.asyncio
async def test_a_stream_that_does_not_ask_for_questions_does_not_count(client, monkeypatch):
    def never(*_args: Any) -> Any:
        raise AssertionError("a client that shows no question was counted")

    monkeypatch.setattr(receivers, "watching", never)
    for params in ({}, {"questions": "false"}):
        assert (await _events(client, **params))[0] == 200


@pytest.mark.asyncio
async def test_the_parameter_is_the_owners_and_true_or_false(client):
    status, body = await _events(client, questions="1")
    assert (status, body["error"]["code"]) == (400, "invalid_request")
    status, body = await _events(client, questions="true", conversation="conv_" + "1" * 32)
    assert (status, body["error"]["code"]) == (400, "invalid_request")
    status, body = await _events(client, headers=AS_APP, questions="true")
    assert (status, body["error"]["code"]) == (403, "owner_only")
    assert await receivers.owner_client_watches(client.state, kit.SLOT) is False


# -- the credential ----------------------------------------------------------------------


def _read(client, token: str) -> None:
    receivers.note_list_read(client.state, {"auth_token": token}, None)


@pytest.mark.asyncio
async def test_a_signed_out_client_no_longer_counts(client):
    token = _session_token(OWNER)
    _read(client, token)
    assert await receivers.owner_client_watches(client.state, kit.SLOT) is True
    assert revoke_access_cookie(token) is True
    assert await receivers.owner_client_watches(client.state, kit.SLOT) is False
    # Another client whose credential holds still counts beside it.
    _read(client, _session_token(OWNER))
    assert await receivers.owner_client_watches(client.state, kit.SLOT) is True


@pytest.mark.asyncio
async def test_a_changed_signing_key_ends_every_client(client, monkeypatch):
    _read(client, _session_token(OWNER))
    monkeypatch.setattr(token_auth_tokens, "_get_secret", lambda: b"n" * 32)
    watchers = receivers._receivers(client.state).now()
    assert [await watcher.session.holds() for watcher in watchers] == [False]


@pytest.mark.asyncio
async def test_the_credential_is_not_kept_or_written_anywhere(client, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    token = _session_token(OWNER)
    _read(client, token)
    [watcher] = receivers._receivers(client.state).now()
    claims, signature = token.split(".")
    assert claims not in repr(watcher) and signature not in repr(watcher)
    assert signature not in "".join(vars(watcher.session).values())

    async def broken(_token: str) -> Any:
        raise RuntimeError(token)

    monkeypatch.setattr("kiro_crew.dashboard.crew_api_auth.verify_bearer", broken)
    assert await receivers.owner_client_watches(client.state, kit.SLOT) is False
    assert "RuntimeError" in caplog.text
    assert claims not in caplog.text and signature not in caplog.text


def _during(monkeypatch, step: str, happens: Any) -> list[str]:
    """Run *happens* once, inside one of the two awaits a check makes. Returns the list
    that names the step once it ran."""
    owner, name = (index, "owner_chats") if step == "chats" else (receivers.HeldSession, "holds")
    real, ran = getattr(owner, name), []

    async def interrupted(subject: Any) -> Any:
        result = await real(subject)
        if not ran:
            ran.append(step)
            happens()
        return result

    monkeypatch.setattr(owner, name, interrupted)
    return ran


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["chats", "credential"])
@pytest.mark.parametrize("change", ["stream-ends", "read-expires", "chat-hidden"])
async def test_no_card_opens_when_what_was_judged_changes_meanwhile(
    client, clock, monkeypatch, step, change
):
    token = _session_token(OWNER)
    if change == "stream-ends":
        held = receivers.watching(client.state, {"auth_token": token}, None)
        held.__enter__()
    else:
        _read(client, token)

    def happens() -> None:
        if change == "stream-ends":
            held.__exit__(None, None, None)
        elif change == "read-expires":
            clock.now += receivers.LIST_LIVE_SECS + 1
        else:
            kit._hide(client.state._slots[kit.SLOT], "incognito")

    ran = _during(monkeypatch, step, happens)
    assert await client.state.open_agent_ask("a1", kit.SLOT, kit.SESSION, kit.ASKED) == 0
    assert ran == [step]
    assert client.state._agent_asks == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["chats", "credential"])
async def test_a_client_that_stays_counts_when_another_leaves_meanwhile(client, monkeypatch, step):
    token = _session_token(OWNER)
    chat = await _chat_of(client, kit.SLOT)
    leaves = receivers.watching(client.state, {"auth_token": token}, None)
    with receivers.watching(client.state, {"auth_token": token}, chat):
        leaves.__enter__()
        ran = _during(monkeypatch, step, lambda: leaves.__exit__(None, None, None))
        assert await receivers.owner_client_watches(client.state, kit.SLOT) is True
    assert ran == [step]


@pytest.mark.asyncio
@pytest.mark.parametrize("watches", [True, False])
async def test_a_card_withdrawn_while_the_client_is_judged_is_not_shown(
    client, monkeypatch, watches
):
    async def withdrawn(state: Any, _slot: str) -> bool:
        assert state.withdraw_agent_ask("a1", kit.SESSION) is True
        return watches

    monkeypatch.setattr(
        "kiro_crew.dashboard.interaction_coordinator.owner_client_watches", withdrawn
    )
    assert await client.state.open_agent_ask("a1", kit.SLOT, kit.SESSION, kit.ASKED) == 0
    assert index.gateway_question_index(client.state).questions() == []
