"""The questions the chats wait on, under the ``que_`` ids the Owner routes serve.

A question is one of two waits the gateway already holds: a question card a tool call
blocks on (``interaction_coordinator``), or a form or link an MCP server sent
(``chat_turn/elicitation_prompt.py``). Each tells this index when it starts to wait and
how it ended; the index settles nothing itself.

It is kept in memory only. A gateway restart ends the tool call that asked, so an id
from before it names nothing. Of an ended question only its id, kind, state, times and
chat stay: its text, fields and link go, and an answer never enters this module.

Each start and each end is announced as ``question.requested`` and
``question.resolved`` on the machine owner's instance stream, and on the chat's own
stream when one is open, for a chat ``GET /v1/crew/chats`` lists to the owner
(``crew_api_chat_rows.listed``) and no other, judged again when each is announced.
Both carry ids and state words only.

Everything here runs on the event loop but :func:`_write_requested` and
:func:`_write_resolved`, which the instance stream's chain runs in order in a thread.
The three calls the waits make never raise: a question never fails for its record.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import secrets
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Final

logger = logging.getLogger(__name__)

CHOICE: Final = "choice"
FORM: Final = "form"
LINK: Final = "link"
KINDS: Final = (CHOICE, FORM, LINK)

PENDING: Final = "pending"
STATES: Final = (PENDING, "answered", "declined", "expired", "withdrawn")

#: A state and the reason a question ended in it.
Ending = tuple[str, "str | None"]
ANSWERED: Final[Ending] = ("answered", None)
DISMISSED: Final[Ending] = ("declined", "dismissed")
DECLINED: Final[Ending] = ("declined", "declined")
CANCELLED: Final[Ending] = ("declined", "cancelled")
TIMED_OUT: Final[Ending] = ("expired", "timeout")
TURN_CANCELLED: Final[Ending] = ("withdrawn", "turn_cancelled")
SUPERSEDED: Final[Ending] = ("withdrawn", "superseded")
TOOL_CANCELLED: Final[Ending] = ("withdrawn", "tool_cancelled")

#: How a question card's own terminal reason reads here. ``composer`` and ``queued``
#: are a message the person sent in place of an answer.
_CARD_ENDINGS: Final = {
    "answered": ANSWERED,
    "dismissed": DISMISSED,
    "composer": SUPERSEDED,
    "queued": SUPERSEDED,
    "expired": TIMED_OUT,
    "withdrawn": TURN_CANCELLED,
    "tool_cancelled": TOOL_CANCELLED,
}

#: How each reason an elicitation's wait ends for reads here, but ``resolved``.
#: ``app_call_ended`` is ``kas_app_calls.ASK_CALL_ENDED``.
_WAIT_ENDINGS: Final = {
    "window_expired": TIMED_OUT,
    "turn_cancelled": TURN_CANCELLED,
    "stopped": TURN_CANCELLED,
    "app_call_ended": TOOL_CANCELLED,
}

#: A proposal, the approval record's own bound: past it the questions that ended first
#: are dropped, never one that waits.
MAX_ENDED: Final = 1000

#: The wall clock of the times served. Tests replace it.
clock: Callable[[], float] = time.time


@dataclass
class Question:
    """One question, from the moment it waits."""

    kind: str
    #: The chat's live slot while it waits; let go once it ended.
    slot: Any
    slot_key: str
    history_key: str
    created_at: int
    expires_at: int
    #: What a reader may see of it while it waits; empty once it ended.
    view: dict[str, Any]
    #: A card's ``ask_id``; an elicitation's ACP request id.
    request_id: str
    #: The row an elicitation is bound to, and the future its answer resolves.
    mid: str = ""
    future: Any = None
    id: str = field(default_factory=lambda: "que_" + secrets.token_hex(16))
    state: str = PENDING
    ended_reason: str | None = None
    ended_at: int | None = None
    #: The ``chat_`` id its events on the owner's instance stream carry.
    chat: str | None = None
    #: Whether ``question.requested`` was written to the owner's instance stream.
    announced: bool = False


def _elicitation_ending(question: Question) -> Ending:
    """How an elicitation whose future is done ended, read from the future.

    A Stop settles it in the permission registry's words and marks the id first
    (``turn_stop``). The registry's other words mean what
    ``elicitation_prompt.read_elicitation_answer`` sends the server for them.
    """
    future = question.future
    if question.request_id in getattr(question.slot, "_approval_stopped", ()):
        return TURN_CANCELLED
    if future.cancelled():
        return TIMED_OUT if clock() >= question.expires_at else TURN_CANCELLED
    result = future.result()
    if result == "accept":
        return ANSWERED
    return DECLINED if result in ("decline", "rejected", "rejected_once") else CANCELLED


class QuestionIndex:
    """The questions of one gateway, oldest first."""

    def __init__(self) -> None:
        self._questions: dict[str, Question] = {}
        #: The waiting question of each card's ``ask_id`` and each elicitation's future.
        self._waiting: dict[Any, Question] = {}
        #: The ids of the ended questions, in the order they ended.
        self._ended: deque[str] = deque()
        #: The questions that ended after shutdown stopped the event writes.
        self.unwritten: list[Question] = []
        #: Told of each ending once; :func:`gateway_question_index` announces it.
        self.on_end: Callable[[Question], None] = lambda question: None

    def questions(self) -> list[Question]:
        """Every question, oldest first, with the ending of one just settled."""
        for question in list(self._waiting.values()):
            self._observe(question)
        return list(self._questions.values())

    def get(self, question_id: str) -> Question | None:
        question = self._questions.get(question_id)
        if question is not None:
            self._observe(question)
        return question

    def waiting(self) -> list[Question]:
        return list(self._waiting.values())

    def _observe(self, question: Question) -> None:
        """End an elicitation something else settled whose turn has not woken yet."""
        if question.state == PENDING and question.future is not None and question.future.done():
            self._end(question, _elicitation_ending(question))

    def open(self, key: Any, question: Question) -> None:
        self._questions[question.id] = question
        self._waiting[key] = question

    def end(self, key: Any, ending: Ending) -> Question | None:
        """End the question waiting under *key*, or ``None``: the first ending stays."""
        question = self._waiting.get(key)
        if question is None:
            return None
        self._end(question, ending)
        return question

    def _end(self, question: Question, ending: Ending) -> None:
        for key, waiting in list(self._waiting.items()):
            if waiting is question:
                del self._waiting[key]
        question.state, question.ended_reason = ending
        question.ended_at = int(clock())
        question.view = {}
        self._ended.append(question.id)
        while len(self._ended) > MAX_ENDED:
            del self._questions[self._ended.popleft()]
        self.on_end(question)
        question.slot = question.future = None


def gateway_question_index(state: Any) -> QuestionIndex:
    """The gateway's own index, created on the event loop, one per *state*."""
    index = state.__dict__.get("_crew_api_question_index")
    if index is None:
        index = state.__dict__["_crew_api_question_index"] = QuestionIndex()
        index.on_end = functools.partial(_announce_end, state, index)
    return index


# ------------------------------------------------------- what the waits report


def card_opened(state: Any, ask_id: str, expires_at: float) -> None:
    """The question card *ask_id* is on a screen or an owner client watches for it."""
    try:
        payload = state._pending_questions.get(ask_id)
        slot = state._slots.get(payload["slot"]) if payload else None
        if payload is None or slot is None:
            return
        view = {
            "questions": [
                {
                    "id": f"q{number}",
                    "question": str(asked.get("question", "")),
                    "header": str(asked.get("header", "")),
                    "options": [
                        {
                            "label": str(option.get("label", "")),
                            "description": str(option.get("description", "")),
                        }
                        for option in asked.get("options") or []
                    ],
                    "multi_select": bool(asked.get("multiSelect")),
                }
                for number, asked in enumerate(payload["questions"], start=1)
            ]
        }
        _open(state, ask_id, slot, CHOICE, expires_at, view, ask_id)
    except Exception as exc:  # noqa: BLE001 - the card never fails for its record
        logger.warning("Crew API question not recorded: %s", type(exc).__name__)


def card_ended(state: Any, ask_id: str, reason: str) -> None:
    """The question card *ask_id* stopped waiting for *reason*, its own word for why."""
    try:
        gateway_question_index(state).end(ask_id, _CARD_ENDINGS.get(reason, TURN_CANCELLED))
    except Exception as exc:  # noqa: BLE001
        logger.warning("Crew API question end not recorded: %s", type(exc).__name__)


def elicitation_opened(
    state: Any, slot: Any, future: Any, request_id: str, meta: dict[str, Any], expires_at: float
) -> None:
    """An MCP server's form or link waits on *future*. *meta* is its card's, whose text
    was redacted for display."""
    try:
        from kiro_crew.agent_sdk.elicitation import ELICITATION_MODE_URL

        view: dict[str, Any] = {
            "message": str(meta.get("message") or ""),
            "mcp_server": meta.get("mcp_server") or None,
            "tool_name": meta.get("tool_name") or None,
            "tool_call_id": meta.get("tool_call_id") or None,
        }
        link = meta.get("mode") == ELICITATION_MODE_URL
        if link:
            view["url"] = str(meta.get("url") or "")
        else:
            view["fields"] = [dict(item) for item in meta.get("fields") or []]
        kind = LINK if link else FORM
        mid = slot.approval_instance(request_id) or ""
        _open(state, future, slot, kind, expires_at, view, request_id, mid=mid, future=future)
    except Exception as exc:  # noqa: BLE001 - the ask never fails for its record
        logger.warning("Crew API question not recorded: %s", type(exc).__name__)


def elicitation_ended(state: Any, future: Any, ending: Ending | None = None) -> None:
    """The elicitation on *future* stopped waiting; *ending* when the caller knows why,
    else read from the future."""
    try:
        index = gateway_question_index(state)
        question = index._waiting.get(future)
        if question is not None:
            index.end(future, ending or _elicitation_ending(question))
    except Exception as exc:  # noqa: BLE001
        logger.warning("Crew API question end not recorded: %s", type(exc).__name__)


def elicitation_wait_ended(state: Any, future: Any, reason: str) -> None:
    """The wait on *future* is over for *reason*, the audit row's word for why. A
    ``resolved`` one was answered, or settled through the permission registry."""
    elicitation_ended(state, future, _WAIT_ENDINGS.get(reason))


def _open(
    state: Any,
    key: Any,
    slot: Any,
    kind: str,
    expires_at: float,
    view: dict[str, Any],
    request_id: str,
    *,
    mid: str = "",
    future: Any = None,
) -> None:
    from kiro_crew.dashboard.chat_utils_slots import slot_history_key

    question = Question(
        kind=kind,
        slot=slot,
        slot_key=slot.key,
        history_key=str(slot_history_key(slot) or ""),
        created_at=int(clock()),
        expires_at=int(expires_at),
        view=view,
        request_id=request_id,
        mid=mid,
        future=future,
    )
    gateway_question_index(state).open(key, question)
    try:
        _announce_start(state, question)
    except Exception as exc:  # noqa: BLE001 - it waits and can be answered all the same
        logger.warning("Crew API question not announced: %s", type(exc).__name__)


# ------------------------------------------------------------- which chat it is


async def owner_chats(state: Any) -> Any:
    """What :func:`visible_chat` reads the owner's chat list with. Raises what reading
    it raises."""
    from kiro_crew.dashboard.crew_api_chats import _Context

    owner_id = str(getattr(state, "owner_id", "") or "")
    return await asyncio.to_thread(_Context, None, owner_id)


def visible_chat(
    state: Any, chats: Any, question: Question, seen: dict[str, Any] | None = None
) -> str | None:
    """The ``chat_`` id of *question*'s chat, or ``None`` when the owner's clients are
    not shown it: the chat list does not hold the chat now, because the chat is closed
    or left out. *chats* is a ``crew_api_chats._Context``. *seen* keeps each chat's row
    for a caller that asks about many questions without awaiting between them. On the
    loop."""
    from kiro_crew.dashboard import crew_api_chat_rows

    slot = state._slots.get(question.slot_key)
    if slot is None:
        return None
    row = seen.get(slot.key) if seen is not None else None
    if row is None:
        row = state.serialize_slot(slot)
        if seen is not None:
            seen[slot.key] = row
    if row.get("history_key") != question.history_key:
        return None
    if not crew_api_chat_rows.listed(row, slot, chats.is_owner(), shared=chats.shared):
        return None
    return crew_api_chat_rows.chat_id(chats.key, question.history_key)


# -------------------------------------------------------------------- the events


def _announce_start(state: Any, question: Question) -> None:
    from kiro_crew.dashboard import crew_api_chat_events
    from kiro_crew.dashboard import crew_api_chat_list_events as list_events
    from kiro_crew.dashboard.crew_api_event_records import QUESTION_REQUESTED

    if state in list_events._SERVED:
        # The row is read now: its chat may close before the chain reaches the line.
        row = state.serialize_slot(question.slot)
        owner_id = str(getattr(state, "owner_id", "") or "")
        list_events._chain(
            state, functools.partial(_write_requested, owner_id, row, question.slot, question)
        )
    crew_api_chat_events.question_event(
        state, question.slot, QUESTION_REQUESTED, question_id=question.id, kind=question.kind
    )


def _listed_key(owner_id: str, row: dict[str, Any], slot: Any) -> bytes | None:
    """The key chat ids are made under when the chat list lists the chat of *row* to the
    owner, else ``None``. Blocks."""
    from kiro_crew.dashboard import crew_api_chat_list_events as list_events
    from kiro_crew.dashboard import crew_api_chat_rows

    key, _models, is_owner, shared, _instance = list_events._context(owner_id)
    return key if crew_api_chat_rows.listed(row, slot, is_owner, shared=shared) else None


def _write_requested(owner_id: str, row: dict[str, Any], slot: Any, question: Question) -> None:
    """Write ``question.requested`` when the chat list lists the chat. Blocks."""
    from kiro_crew.dashboard import crew_api_chat_list_events as list_events
    from kiro_crew.dashboard import crew_api_chat_rows
    from kiro_crew.dashboard import crew_api_instance_events as instance_events

    key = _listed_key(owner_id, row, slot)
    if key is None:
        return
    question.chat = crew_api_chat_rows.chat_id(key, question.history_key)
    keys = (instance_events.OWNER_STREAM,)
    instance_events.gateway_instance_log().prepare_if_open(keys)
    # Set first: a line that fails to be written still owes its reader the end.
    question.announced = True
    list_events._write(
        instance_events.QUESTION_REQUESTED,
        keys,
        chat=question.chat,
        question_id=question.id,
        kind=question.kind,
    )


def _announce_end(state: Any, index: QuestionIndex, question: Question) -> None:
    from kiro_crew.dashboard import crew_api_chat_events
    from kiro_crew.dashboard import crew_api_chat_list_events as list_events
    from kiro_crew.dashboard.crew_api_event_records import QUESTION_RESOLVED

    try:
        ending = {"question_id": question.id, "state": question.state}
        if question.ended_reason is not None:
            ending["ended_reason"] = question.ended_reason
        if state in list_events._SERVED:
            # Read from the slot itself: its tab may be closed already.
            slot = question.slot
            row = state.serialize_slot(slot)
            owner_id = str(getattr(state, "owner_id", "") or "")
            list_events._chain(
                state,
                functools.partial(_write_resolved, owner_id, row, slot, question, ending),
            )
        else:
            # Kept whether announced or not: its start may still be queued to be written.
            index.unwritten.append(question)
        crew_api_chat_events.question_event(state, question.slot, QUESTION_RESOLVED, **ending)
    except Exception as exc:  # noqa: BLE001 - an answer never fails for its event
        logger.warning("Crew API question end not announced: %s", type(exc).__name__)


def _write_resolved(
    owner_id: str, row: dict[str, Any], slot: Any, question: Question, ending: dict[str, Any]
) -> None:
    """Write ``question.resolved`` for a question the stream was told of, unless its chat
    was hidden meanwhile: ``chat.closed`` tells its reader that. Blocks."""
    from kiro_crew.dashboard import crew_api_chat_list_events as list_events
    from kiro_crew.dashboard import crew_api_instance_events as instance_events

    if question.announced and _listed_key(owner_id, row, slot) is not None:
        keys = (instance_events.OWNER_STREAM,)
        list_events._write(instance_events.QUESTION_RESOLVED, keys, chat=question.chat, **ending)


def unfinished_chats(state: Any) -> frozenset[str]:
    """The chats with a question whose start was announced and whose end was not written
    when shutdown stopped the event writes: the streams that hold them keep their open
    markers, so their readers are told ``410 resync_required`` after the restart."""
    index = getattr(state, "__dict__", {}).get("_crew_api_question_index")
    if index is None:
        return frozenset()
    return frozenset(
        str(question.chat)
        for question in [*index.unwritten, *index.waiting()]
        if question.announced
    )
