"""``PATCH /v1/crew/chats/{chat_id}``: change one thing about one of the user's chats.

The machine owner only: the route is not in ``APP_SERVED_ROUTES``, so the owner gate
refuses an app credential, and a Shared Crew teammate gets ``403 owner_only``. Which
chats: exactly the ids ``GET /v1/crew/chats`` lists to the owner now; any other, a closed
chat's included, is ``404 not_found``.

The body holds exactly one field, and each takes the dashboard's own path for it, so what
the dashboard refuses is refused here with its code:

* ``title``: ``chat_title.apply_manual_title``. Stricter than the rename box: a title past
  :data:`TITLE_MAX_CHARS` is refused where the box cuts it, and so is a control character.
* ``model``: the agent or Bot that runs the chat, an id ``GET /v1/models`` lists, through
  ``switch_slot_agent``. Never the language model: ``model`` means the agent on every
  ``/v1`` route. Naming the one the chat already runs changes nothing, so a retry does not
  reset the chat's session. While a turn runs it is ``409 turn_in_flight``.
* ``llm``: the language model, through ``switch_slot_model``; ``""`` follows the default.
  While a turn runs it is taken, and starts with the next turn.

The answer is the chat's ``ChatSummary`` with ``crew``: ``llm``, the language model the chat
is set to, and ``deferred``, whether that one still waits for a running turn to end. It is
read after the change and while no switch runs, so of two changes at once the answer to the
first can show the second, and never one that a switch then takes back.

The ``200`` comes only once the change is on disk. The dashboard keeps a title or a
language model it could not save in memory and saves it later, so the answer is then
``503`` and a retry with the same body is safe. An agent it could not save it takes back.
"""

from __future__ import annotations

import contextlib
import functools
import json
import logging
import unicodedata
from collections.abc import AsyncIterator, Callable, Mapping
from typing import Any, Final, NamedTuple

from aiohttp import web

from kiro_crew.dashboard.crew_api_auth import OWNER_ONLY_PUBLIC_ROUTES
from kiro_crew.dashboard.crew_api_chat_names import CHAT_PATH
from kiro_crew.dashboard.crew_api_errors import contract_error, request_id_for
from kiro_crew.dashboard.crew_api_owner import owner_route

logger = logging.getLogger(__name__)

#: The audit operation, from the map the app-scope refusal reads.
OPERATION: Final = OWNER_ONLY_PUBLIC_ROUTES[CHAT_PATH]
#: Room for the longest title with every character escaped, and no more than a small body.
BODY_MAX: Final = 16 * 1024
#: The length the dashboard's rename box cuts a title to (``api_chat_slot_rename``).
TITLE_MAX_CHARS: Final = 200
FIELDS: Final = frozenset({"title", "model", "llm"})
#: Control characters, lone surrogates (no file can hold one) and line separators.
_NOT_IN_A_TITLE: Final = frozenset({"Cc", "Cs", "Zl", "Zp"})


def _bad(request: web.Request, message: str) -> web.Response:
    return contract_error(400, "invalid_request", message, request_id_for(request))


def _not_found(request: web.Request) -> web.Response:
    return contract_error(404, "not_found", "no chat has that id", request_id_for(request))


def _unavailable(request: web.Request, message: str = "the chat is unavailable") -> web.Response:
    return contract_error(503, "instance_unavailable", message, request_id_for(request))


def _not_saved(request: web.Request) -> web.Response:
    return _unavailable(
        request,
        "the change is not confirmed as saved; the dashboard can already show it, and a"
        " retry with the same body is safe",
    )


def _refused(request: web.Request, response: web.Response) -> web.Response:
    """The dashboard path's refusal, under this contract's own code where it has one;
    ``owner_route`` writes the others in the contract shape."""
    from kiro_crew.dashboard.relay_archive import CRON_RUN_READ_ONLY_CODE, RELAY_ARCHIVE_CODE

    fields = json.loads(response.text or "{}")
    code = fields.get("code")
    if code in ("slot_not_found", "caller_not_permitted"):  # the second is _still_asked_for's
        return _not_found(request)
    if code in (CRON_RUN_READ_ONLY_CODE, RELAY_ARCHIVE_CODE):
        return contract_error(
            409, "chat_read_only", str(fields.get("error") or ""), request_id_for(request)
        )
    return response


def _still_asked_for(state: Any, slot: Any, found: Mapping[str, Any], ctx: Any) -> bool:
    """Whether *slot* is still the chat the request named: open, listed to the owner, and
    on the transcript its id was made from. A scheduled job can link an open chat to its own
    transcript, and what is saved for *slot* then goes there."""
    from kiro_crew.dashboard.crew_api_chat_rows import listed

    if state._slots.get(slot.key) is not slot or slot.is_closing:
        return False
    row = state.serialize_slot(slot)
    return row.get("history_key") == found["history_key"] and listed(
        row, slot, ctx.is_owner(), shared=ctx.shared
    )


async def _set_title(
    request: web.Request, state: Any, slot: Any, raw: str, still: Callable[[], bool]
) -> web.Response | None:
    """Nothing here waits before the title is set, so the caller's check still holds."""
    from kiro_crew.dashboard import chat_title

    if any(unicodedata.category(char) in _NOT_IN_A_TITLE for char in raw):
        return _bad(request, "title must not hold a control character")
    title = raw.strip()
    if not 1 <= len(title) <= TITLE_MAX_CHARS:
        return _bad(request, f"title must be 1 to {TITLE_MAX_CHARS} characters")
    # As in the rename box, the same name is no rename: an automatic title stays automatic.
    if title != slot.title:
        await chat_title.apply_manual_title(
            state, slot, title, route="crew_api", caller="dashboard", source="crew_api"
        )
        if not still():
            return _not_found(request)
    # Saved again: the rename's own save, or an earlier one, can have failed, and it counts
    # a legacy file it skipped as saved.
    saved = await chat_title._persist_title(state, slot, require_write=True)
    return None if saved else _not_saved(request)


async def _set_agent(
    request: web.Request, state: Any, slot: Any, name: str, still: Callable[[], bool]
) -> web.Response | None:
    from kiro_crew.dashboard.chat_handlers import SlotAgentSwitchCaller, switch_slot_agent
    from kiro_crew.dashboard.crew_api_models import usable_models_off_loop

    row = next((row for row in await usable_models_off_loop() if row["id"] == name), None)
    if row is None:
        return contract_error(
            404,
            "model_not_found",
            "no agent or Bot has that id; GET /v1/models lists them, and a language model"
            " goes in llm",
            request_id_for(request),
        )
    # Named with its namespace: a bare name the switch cannot resolve is stored as it is.
    kind = "member" if row["crew"]["kind"] == "bot" else "template"
    # Under the switch's own lock, so a name another switch may still take back is not read.
    # A chat made by name alone, as a Bot's own is, holds no kind: its turns resolve the name
    # as the list does, a Bot first, so it already runs this one.
    async with slot._lock:
        if slot.agent == name and slot.agent_kind in ("", kind):
            return None
    caller = SlotAgentSwitchCaller.for_request(request)._replace(still_permitted=still)
    response = await switch_slot_agent(state, slot, slot.key, name, kind, caller)
    return None if response.status < 300 else _refused(request, response)


async def _judged_llm(state: Any, slot: Any, llm: str) -> tuple[str, str, str]:
    """*llm* as the chat's engine names it, then the code and the reason it cannot run there,
    or two empty strings.

    The dashboard's own switch asks a running session. A chat with none would store any
    text, and its next turn would run the default instead.
    """
    from kiro_crew import model_registry
    from kiro_crew.agent_sdk.capabilities import (
        MODEL_NAMESPACE_ACP,
        SessionCapabilities,
        capabilities_for,
    )
    from kiro_crew.agent_sdk.provider_identity import is_claude_code
    from kiro_crew.crewmate_harness import CrewmateHarnessUnavailable
    from kiro_crew.dashboard.chat_handlers import (
        _configured_backend_for_slot,
        _is_jev_route_pick,
        _normalize_model,
    )
    from kiro_crew.dashboard.chat_utils_slots import effective_session_key
    from kiro_crew.dashboard.session_control_parts.model_switch import _unserved_model_reason
    from kiro_crew.platform.context import redact_via_context
    from kiro_crew.security import refuses
    from kiro_crew.validation import MODEL_PICKER_HIDDEN_MODEL_ID_RE

    if not llm:
        return llm, "", ""
    # The per-turn routing entry is a setting of the picker, not a language model.
    if (
        _is_jev_route_pick(llm)
        or not MODEL_PICKER_HIDDEN_MODEL_ID_RE.fullmatch(llm)
        or refuses(llm, redact_via_context)
    ):
        return llm, "invalid_request", "llm is not a language model id"
    running = getattr(
        state.sessions.get_provider(effective_session_key(slot)), "capabilities", None
    )
    runs_on = running.backend if isinstance(running, SessionCapabilities) else None
    try:
        backend = await _configured_backend_for_slot(slot)
    except CrewmateHarnessUnavailable as exc:
        return (llm, exc.code, str(exc)) if runs_on is None else (llm, "", "")
    # A change of the engine in Settings leaves a running session on its own: that session
    # judges the model, not the engine the chat's next session starts on.
    if runs_on is not None and runs_on != backend:
        return llm, "", ""
    engine = capabilities_for(backend)
    if is_claude_code(engine.provider_seam):
        return llm, "", ""  # takes names its list does not hold
    llm = _normalize_model(llm)
    if engine.model_id_namespace == MODEL_NAMESPACE_ACP and not model_registry.is_canonical_key(
        llm
    ):
        # This engine does not take an alias: the next cold start would drop it and run the
        # default. A registry key stays as it is, for the switch to refuse.
        llm = model_registry.acp_id_correction(llm) or llm
    reason = _unserved_model_reason(llm, backend)
    return llm, "model_unavailable" if reason else "", reason


async def _set_llm(
    request: web.Request,
    state: Any,
    slot: Any,
    llm: str,
    history_key: str,
    still: Callable[[], bool],
) -> web.Response | _Shown:
    from kiro_crew.dashboard.chat_handlers import SlotAgentSwitchCaller, switch_slot_model

    llm, code, reason = await _judged_llm(state, slot, llm)
    if code:
        status = 400 if code in ("invalid_request", "model_unavailable") else 409
        return contract_error(status, code, reason, request_id_for(request))
    caller = SlotAgentSwitchCaller.for_request(request)._replace(still_permitted=still)
    response = await switch_slot_model(state, slot, slot.key, llm, caller)
    if response.status >= 300:
        return _refused(request, response)
    async with _no_switch_runs(slot):
        # Read with the write, so the answer names the language model that is on disk.
        saved = await _llm_saved(state, slot, history_key)
        return _shown(slot) if saved else _not_saved(request)


@contextlib.asynccontextmanager
async def _no_switch_runs(slot: Any) -> AsyncIterator[None]:
    """Hold the locks a switch of the chat holds, in its order. A switch shows its agent or
    language model before it is settled, and takes it back when it is refused; that one must
    be neither saved nor answered."""
    from kiro_crew.dashboard.chat_utils_slots import effective_session_key
    from kiro_crew.llm_helpers import slot_switch_session_lock

    async with slot._lock, slot_switch_session_lock(effective_session_key(slot)):
        yield


class _Shown(NamedTuple):
    """What a switch sets, read with :func:`_no_switch_runs` held."""

    agent: str
    crew: dict[str, Any]


def _shown(slot: Any) -> _Shown:
    from kiro_crew.platform.context import redact_via_context

    deferred = bool(slot._deferred_model_switch_key)
    return _Shown(str(slot.agent), {"llm": redact_via_context(slot.model), "deferred": deferred})


async def _llm_saved(state: Any, slot: Any, history_key: str) -> bool:
    """Write the chat's language model to its file, *history_key*, now; the switch leaves it
    to the next save of the chat, which nothing asks for. ``False`` when it is not on disk.
    Called with :func:`_no_switch_runs` held."""
    from kiro_crew.dashboard.chat_utils import slot_history_key
    from kiro_crew.dashboard.chat_utils_awaits import drained_to_thread

    log = state.conversation_log
    if not log:
        return True
    fields: dict[str, Any] = {}

    def _current(_line: dict[str, Any]) -> bool:
        # Under the file's lock too: a close or a new link does not wait for the switch's locks.
        if state._slots.get(slot.key) is not slot or slot.is_closing:
            return False
        if slot_history_key(slot) != history_key:
            return False
        fields["model"] = slot.model
        return True

    write = functools.partial(
        log.update_metadata_if, history_key, fields, _current, require_write=True
    )
    try:
        saved = await drained_to_thread(write)
    except Exception as exc:
        logger.warning("Crew API chat edit not saved: %s", type(exc).__name__)
        saved = False
    if not saved:
        slot._dirty = True  # the dashboard's next pass still owes it
    return bool(saved)


async def _answer(
    request: web.Request, state: Any, slot: Any, ctx: Any, shown: _Shown
) -> web.Response:
    from kiro_crew.dashboard.crew_api_chats import _rows

    # The whole list: a chat's ``parent_id`` is null unless its parent is listed too.
    rows = await _rows(state, ctx, titles=True)
    wanted = request.match_info["chat_id"]
    row = next((row for row in rows if row["id"] == wanted), None)
    if row is None or state._slots.get(slot.key) is not slot:
        return _not_found(request)  # closed since
    # The list is read without the switch's locks, so its agent can be one that is taken back.
    model = shown.agent if shown.agent in ctx.models else None
    return web.json_response({**row, "model": model, "crew": shown.crew})


async def _edit(request: web.Request) -> web.StreamResponse:
    from kiro_crew.dashboard.crew_api_chat_stream_route import _find
    from kiro_crew.dashboard.crew_api_conversations import audit
    from kiro_crew.dashboard.crew_api_grant_requests import _host_owner_refusal
    from kiro_crew.dashboard.handlers._shared import read_bounded_json

    if (denied := await _host_owner_refusal(request, OPERATION)) is not None:
        return denied
    body, error = await read_bounded_json(request, max_bytes=BODY_MAX)
    if body is None:
        if error is not None and error.status != 400:
            return error
        return _bad(request, "the body must be a JSON object")
    if len(body) != 1 or not FIELDS.issuperset(body):
        return _bad(request, "the body must hold exactly one of title, model and llm")
    ((field, value),) = body.items()
    if not isinstance(value, str) or (field == "model" and not value):
        return _bad(request, f"{field} must be a string")
    state = request.app.get("state")
    try:
        if state is None:
            raise RuntimeError("no dashboard state")
        found = await _find(state, request.match_info["chat_id"])
    except Exception as exc:
        logger.warning("Crew API chat edit read failed: %s", type(exc).__name__)
        return _unavailable(request)
    if found is None:
        await audit(request, OPERATION, "found=no")
        return _not_found(request)
    row, slot, ctx = found
    still = functools.partial(_still_asked_for, state, slot, row, ctx)
    # The field's name only: a title is the user's own text.
    await audit(request, OPERATION, f"found=yes field={field}")
    # The audit waited: a chat closed, replaced or linked meanwhile is not the one found.
    if not still():
        return _not_found(request)
    if field == "llm":
        done = await _set_llm(request, state, slot, value, row["history_key"], still)
        if isinstance(done, web.Response):
            return done
        return await _answer(request, state, slot, ctx, done)
    if field == "title":
        refusal = await _set_title(request, state, slot, value, still)
    else:
        refusal = await _set_agent(request, state, slot, value, still)
    if refusal is not None:
        return refusal
    async with _no_switch_runs(slot):
        shown = _shown(slot)
    return await _answer(request, state, slot, ctx, shown)


#: The machine owner only: no app credential reaches it.
api_chat_edit = owner_route(_edit, OPERATION)
