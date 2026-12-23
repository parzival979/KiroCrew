"""How the Task Runner reads a self-review reply's verdict.

The review prompt asks for ``{"ok": true}`` or ``{"ok": false, "issue": "..."}``,
but a reviewer that explains before it answers can quote JSON from the step's
change first: a config line, a fixture, an API response. ``parse_llm_json``
returns the first object in such a reply, so a quote could decide the step.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from kiro_crew.llm_helpers import _extract_json_of_type, parse_llm_json, read_llm_flag


def _is_answer(value: Any) -> bool:
    """An object shaped like the answer the review prompt asks for."""
    if not isinstance(value, dict):
        return False
    return read_llm_flag(value.get("ok")) is not None and set(value) <= {"ok", "issue"}


def _is_rejection(value: Any) -> bool:
    """A rejection that names its issue, whatever else it carries.

    The text ``false`` and any falsy ``ok`` count, as they do where ``self_review``
    reads the verdict.
    """
    if not isinstance(value, dict) or "issue" not in value or "ok" not in value:
        return False
    return not value["ok"] or read_llm_flag(value["ok"]) is False


def _is_unreadable(value: Any) -> bool:
    """An object with an issue whose ``ok`` says neither pass nor rejection."""
    if not isinstance(value, dict) or "issue" not in value or not value.get("ok"):
        return False
    return read_llm_flag(value["ok"]) is None


def _first_of(wanted: Callable[[Any], bool]) -> Callable[[Any], bool]:
    """*wanted*, holding only for the first value it holds for (never ambiguous)."""
    seen: list[Any] = []

    def first(value: Any) -> bool:
        if seen or not wanted(value):
            return False
        seen.append(value)
        return True

    return first


def _find(text: str, wanted: Callable[[Any], bool]) -> dict | None:
    """The first object in *text* that *wanted* holds for."""
    found = _extract_json_of_type(text, dict, _first_of(wanted))
    return found if isinstance(found, dict) and wanted(found) else None


def read_review_verdict(text: str) -> dict | None:
    """The verdict in a self-review reply, not a JSON value the reply quotes.

    The first rejection that names its issue wins wherever it stands, so no quote
    before or after it passes or hides a step the reviewer rejected. With none, the
    first object in the answer's own shape decides, but an approval gives way to an
    object with an issue whose ``ok`` cannot be read: the approval may be the quote.
    A reply with none of these reads as ``parse_llm_json`` reads it, and so does a
    pure-JSON reply.
    """
    if rejection := _find(text, _is_rejection):
        return rejection
    answer = _find(text, _is_answer)
    if answer and read_llm_flag(answer["ok"]) is False:
        return answer
    return _find(text, _is_unreadable) or answer or parse_llm_json(text)
