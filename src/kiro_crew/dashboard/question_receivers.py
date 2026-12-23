"""Whether one of the machine owner's API clients is watching for a chat's questions.

A question card whose tool call blocks is opened only when someone can see it
(``interaction_coordinator.open_agent_ask``). A dashboard socket counts, and so does an
owner client that says it shows questions, in one of two ways:

* it read the waiting questions (``GET /v1/crew/owner/questions``) in the last
  :data:`LIST_LIVE_SECS`;
* it holds ``GET /v1/crew/events`` open with ``questions=true``.

A client that only reads events without that parameter does not count: it may not show
a question, and the tool call would wait for nobody until the card's window ends.

The credential a client was let in with is judged again when a card asks, so a revoked
one counts for nothing. The credential itself is not kept, only what it takes to judge
it again (``session_token_recheck``). A client that leaves while that is judged, or whose
chat leaves the chat list, counts for nothing either. A client that names a chat counts
for that chat alone. Event loop only; kept in memory.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Final

from aiohttp import web

from kiro_crew.dashboard.session_token_recheck import HeldSession

logger = logging.getLogger(__name__)

#: How long one read of the list counts. A chosen number, not a measured one: long
#: enough for a client that polls twice a minute to miss one poll.
LIST_LIVE_SECS: Final = 60.0

#: Tests replace it.
monotonic: Callable[[], float] = time.monotonic


@dataclass(frozen=True)
class _Watcher:
    #: What to judge again before it counts; ``None`` counts, as an open event stream
    #: of the same request goes on (``crew_api_event_sse.credential_still_valid``).
    session: HeldSession | None
    #: The ``chat_`` id it watches, or ``None`` for every chat.
    chat: str | None


class _Receivers:
    def __init__(self) -> None:
        #: When each watcher last read the list.
        self.reads: dict[_Watcher, float] = {}
        #: The event streams and waits open now.
        self.streams: dict[object, _Watcher] = {}

    def now(self) -> set[_Watcher]:
        oldest = monotonic() - LIST_LIVE_SECS
        self.reads = {who: at for who, at in self.reads.items() if at >= oldest}
        return set(self.reads) | set(self.streams.values())


def _receivers(state: Any) -> _Receivers:
    return state.__dict__.setdefault("_crew_api_question_receivers", _Receivers())


def _watcher(request: web.Request, chat: str | None) -> _Watcher:
    return _Watcher(HeldSession.of(str(request.get("auth_token") or "")), chat)


def note_list_read(state: Any, request: web.Request, chat: str | None) -> None:
    """The machine owner's *request* just read the waiting questions, of *chat* alone
    when it is given. Call it only after the owner check passed."""
    receivers = _receivers(state)
    receivers.now()
    receivers.reads[_watcher(request, chat)] = monotonic()


@contextmanager
def watching(state: Any, request: web.Request, chat: str | None) -> Iterator[None]:
    """The machine owner's *request* holds an event stream open that asks for questions."""
    receivers, mine = _receivers(state), object()
    receivers.streams[mine] = _watcher(request, chat)
    try:
        yield
    finally:
        receivers.streams.pop(mine, None)


async def owner_client_watches(state: Any, slot_key: str) -> bool:
    """Whether an owner client whose credential still holds watches the chat of
    *slot_key*, and the chat list shows the owner that chat. Never raises."""
    from kiro_crew.dashboard.crew_api_question_index import owner_chats

    try:
        for watcher in _receivers(state).now():
            chats = await owner_chats(state)
            if watcher.session is not None and not await watcher.session.holds():
                continue
            # Nothing awaits from here: the client may have left, or its chat may have
            # been hidden, during the awaits above.
            chat = _listed_chat(state, chats, slot_key)
            if chat is None:
                return False
            if watcher.chat in (None, chat) and watcher in _receivers(state).now():
                return True
    except Exception as exc:  # noqa: BLE001 - an unanswered check opens no card
        logger.warning("Crew API question watchers not read: %s", type(exc).__name__)
    return False


def _listed_chat(state: Any, chats: Any, slot_key: str) -> str | None:
    """The ``chat_`` id of the chat of *slot_key* when the chat list shows it to the owner
    now. *chats* is what ``owner_chats`` read."""
    from kiro_crew.dashboard import crew_api_chat_rows

    slot = state._slots.get(slot_key)
    if slot is None:
        return None
    row = state.serialize_slot(slot)
    if not crew_api_chat_rows.listed(row, slot, chats.is_owner(), shared=chats.shared):
        return None
    return crew_api_chat_rows.chat_id(chats.key, row["history_key"])


__all__ = ["LIST_LIVE_SECS", "note_list_read", "owner_client_watches", "watching"]
