"""The chats whose engine session is being restarted: their queue waits for the new one.

A restart keeps what is queued, and the turn it stops hands the queue on as it ends.
That end can come before the old engine session is out of the registry (a rejected
approval lets the turn finish by itself), and a queued message started then would run
on the session the restart is about to end. So the drain
(``queue_drain._start_next_queued_turn``) starts nothing for a chat held here, and the
restart (``crew_api_owner_bot_restart``) drains the queue once the new session is there
or could not start.

In memory only: a gateway that stops during a restart restores the queue as it does
after any other stop.
"""

from __future__ import annotations

import weakref
from typing import Any

_HELD: weakref.WeakSet[Any] = weakref.WeakSet()


def hold(slot: Any) -> None:
    """Keep *slot*'s queue until :func:`release`."""
    _HELD.add(slot)


def release(slot: Any) -> None:
    """Let *slot*'s queue drain again."""
    _HELD.discard(slot)


def holds(slot: Any) -> bool:
    """Whether a restart keeps *slot*'s queue now."""
    try:
        return slot in _HELD
    except TypeError:  # a slot double with no weak reference is never held
        return False
