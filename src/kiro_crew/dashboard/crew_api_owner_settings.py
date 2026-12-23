"""The Owner routes of the gateway-wide settings: ``/v1/crew/owner/settings``.

The dashboard's Settings pages are the usual way to change these. A gateway started
with ``--headless`` has no dashboard, so its owner had to edit ``config.json`` by hand.

- ``GET`` answers each setting in :data:`SETTINGS` with its value, what ``config.json``
  stores, its default, where the value comes from and when a change takes effect, and
  one ``version`` for all of them.
- ``PATCH`` takes that ``version`` and one or more settings, and saves all of them in
  one write or none of them.

The list is closed. Any other key is ``400 setting_not_available``: the answer does not
say whether such a key exists, and never holds its value. Nothing about sign-in,
credentials, listeners, sandboxing, approval, deny rules, policy, MCP servers or
commands is on it, nor any setting that lets an agent do more without asking.

A value passes the check the dashboard makes for the same key
(``handlers.core._check_config_value``, and the two rules the Logs and Sub-agents
controls keep), and is saved through the same locked write. The change is compared with
``version`` inside that lock, so of two callers that read the same version one gets
``409 settings_changed``. It is applied to the running gateway only after it is on disk.

Who may call: the machine owner alone. :func:`owner_route` refuses an app credential
``403 owner_only`` and :func:`_host_owner_refusal` refuses a Shared Crew teammate and a
loopback internal caller, both before the body is read.

Every changed key files two rows in the security event log, with the real caller and the
stored value before and after: ``requested`` before the save, and ``ok`` after it. When a
``requested`` row cannot be written, nothing is saved and the answer is ``503
audit_unavailable``. A refused change files one row with the key and the reason. A log
level that is stored already and only moves the running logger files the same two rows,
with the level the logger ran at as the value before.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import operator
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final

from aiohttp import web

from kiro_crew.dashboard.crew_api_grant_requests import _host_owner_refusal
from kiro_crew.dashboard.crew_api_owner import Handler, owner_route
from kiro_crew.dashboard.crew_api_owner_bot_config import (
    _VIA,
    _audit,
    _audit_soon,
    _error,
    _same_json,
    _shown,
    audit_gated,
)

READ_OPERATION: Final = "crew_api.owner_settings.read"
UPDATE_OPERATION: Final = "crew_api.owner_settings.update"

NOW: Final = "now"
NEW_SESSIONS: Final = "new_sessions"
RESTART: Final = "restart"

#: Every setting these routes read and write, and when a change reaches the running
#: gateway. A test holds ``restart`` to ``config.schema.requires_restart``.
SETTINGS: Final[Mapping[str, str]] = {
    "agent.model": NEW_SESSIONS,
    "agent.fallback_model": NOW,
    "agent.acp_backend": NEW_SESSIONS,
    "agent.max_subagents": NOW,
    "cron.max_workers": RESTART,
    "agent.log_level": NOW,
    "timezone": NOW,
}

_BACKEND: Final = "agent.acp_backend"
_LOG_LEVEL: Final = "agent.log_level"
_MAX_SUBAGENTS: Final = "agent.max_subagents"
_SUBAGENT_CAP: Final = "subagent_auto_max"
_BODY_FIELDS: Final = frozenset({"version", "settings"})
_BODY_MAX: Final = 16384
#: How much of a key the caller sent an answer or an audit row repeats.
_KEY_CHARS: Final = 100

#: The value before and after, by key.
_Changes = dict[str, tuple[Any, Any]]


@dataclass(frozen=True)
class _Stored:
    """One setting as the two files hold it."""

    in_config: bool
    saved: Any
    in_overlay: bool
    overlay: Any


class _Refused(Exception):
    """A change this route does not make: the contract error's parts."""

    def __init__(self, status: int, code: str, message: str, param: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.param = param


def _in_doc(doc: Mapping[str, Any], key: str) -> tuple[bool, Any]:
    node: Any = doc
    *sections, leaf = key.split(".")
    for section in sections:
        node = node.get(section) if isinstance(node, dict) else None
    return (True, node[leaf]) if isinstance(node, dict) and leaf in node else (False, None)


def _stored(doc: Mapping[str, Any]) -> dict[str, _Stored]:
    """Every listed setting as ``config.json`` (*doc*) and ``config.local.json`` hold it. BLOCKING."""
    from kiro_crew.config.loader_locations import overlay_entry

    return {key: _Stored(*_in_doc(doc, key), *overlay_entry(*key.split("."))) for key in SETTINGS}


def _version(stored: Mapping[str, _Stored]) -> str:
    """A digest of the listed settings alone, so another setting's save does not move it."""
    rows = [
        [key, s.in_config, s.saved, s.in_overlay, s.overlay] for key, s in sorted(stored.items())
    ]
    return hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()[:32]


def _loaded_values() -> dict[str, Any]:
    """The value of each listed setting the gateway reads: both files merged. BLOCKING."""
    from kiro_crew.agent_sdk.backends import backend_to_stored
    from kiro_crew.config.loader import KiroCrewConfig

    cfg = KiroCrewConfig.load()
    values = {key: operator.attrgetter(key)(cfg) for key in SETTINGS}
    values[_BACKEND] = backend_to_stored(str(values[_BACKEND]))
    return values


def _defaults() -> dict[str, Any]:
    from kiro_crew.config.schema import SCHEMA_REGISTRY

    return {e.path: e.default_value for e in SCHEMA_REGISTRY if e.path in SETTINGS}


def _running() -> dict[str, Callable[[], Any]]:
    """For each listed setting read once at start: what this process started with."""
    from kiro_crew.executors import cron_pool_size

    return {"cron.max_workers": cron_pool_size}


def _snapshot() -> dict[str, Any]:
    """The body both routes answer. BLOCKING: reads both files."""
    from kiro_crew.agent_sdk.backends import selectable_stored_backend_values
    from kiro_crew.config.loader import read_config_for_update
    from kiro_crew.edition_locks import config_path_locked

    # The files first, the merged values second: a save between the two leaves this
    # answer with the older version, which a later PATCH is refused for.
    stored = _stored(read_config_for_update())
    values = _loaded_values()
    defaults = _defaults()
    running = _running()
    settings: dict[str, dict[str, Any]] = {}
    for key, s in stored.items():
        settings[key] = {
            "value": values[key],
            "saved": s.saved,
            "default": defaults[key],
            "source": (
                "local_override" if s.in_overlay else "config" if s.in_config else "default"
            ),
            "writable": not s.in_overlay and not config_path_locked(key),
            "takes_effect": SETTINGS[key],
            "restart_pending": key in running and not _same_json(values[key], running[key]()),
        }
    settings[_BACKEND]["choices"] = selectable_stored_backend_values()
    return {"version": _version(stored), "settings": settings}


async def _unreadable(request: web.Request, *, saved: bool = False) -> web.Response:
    from kiro_crew.notifications.config_syntax_note import ring_for_refused_save

    await ring_for_refused_save(request.app.get("state"))
    return _error(
        request,
        500,
        "config_unreadable",
        (
            "the settings were saved, but config.json could not be read back as settings"
            if saved
            else "config.json could not be read as settings; nothing was saved"
        ),
    )


async def _answer(request: web.Request, *, saved: bool = False) -> web.Response:
    from kiro_crew.config.loader import ConfigReadError

    try:
        return web.json_response(await asyncio.to_thread(_snapshot))
    except ConfigReadError:
        return await _unreadable(request, saved=saved)


async def _read(request: web.Request) -> web.StreamResponse:
    if (denied := await _host_owner_refusal(request, READ_OPERATION)) is not None:
        return denied
    return await _answer(request)


# ── the change ────────────────────────────────────────────────────────────────


async def _body(request: web.Request) -> tuple[str, dict[str, Any]]:
    """``(version, settings)`` of the request, or :class:`_Refused`."""

    def bad(message: str, param: str | None = None) -> _Refused:
        return _Refused(400, "invalid_request", message, param)

    raw = bytearray()
    while len(raw) <= _BODY_MAX:
        chunk = await request.content.read(_BODY_MAX + 1 - len(raw))
        if not chunk:
            break
        raw.extend(chunk)
    if len(raw) > _BODY_MAX:
        raise bad("the body is too large")
    try:
        body = json.loads(raw.decode(request.charset or "utf-8"))
    except (ValueError, LookupError, RecursionError):
        # LookupError: a Content-Type charset Python does not know.
        raise bad("the body is not JSON") from None
    if not isinstance(body, dict):
        raise bad("the body must be a JSON object")
    unknown = sorted(set(body) - _BODY_FIELDS)
    if unknown:
        name = unknown[0][:_KEY_CHARS]
        raise bad(f"unknown field {name!r}", name)
    version = body.get("version")
    if not isinstance(version, str) or not version:
        raise bad("version must be the version the last read answered", "version")
    settings = body.get("settings")
    if not isinstance(settings, dict) or not settings:
        raise bad("settings must be an object that names at least one setting", "settings")
    return version, settings


def _overlay_owned(key: str) -> _Refused:
    return _Refused(
        409,
        "config_overlay_owned",
        f"{key} is set in config.local.json, which overrides this setting;"
        " change or remove it there",
        key,
    )


def _refuse_backend_policy(value: Any) -> None:
    """Refuse a harness this build has and this machine's policy does not allow."""
    from kiro_crew.agent_sdk.backends import (
        backend_to_stored,
        registered_backends,
        selectable_stored_backend_values,
    )

    built = {backend_to_stored(b) for b in registered_backends()}
    if (
        isinstance(value, str)
        and value in built
        and value not in selectable_stored_backend_values()
    ):
        raise _Refused(
            403,
            "locked_by_policy",
            f"this machine's policy does not allow the harness {value!r}",
            _BACKEND,
        )


def _new_backend(value: str) -> str:
    """The harness the stored *value* makes the gateway run."""
    from kiro_crew.agent_sdk.backends import backend_from_stored, resolve_selected_backend

    return resolve_selected_backend(backend_from_stored(value))


def _spec(key: str) -> dict[str, Any]:
    from kiro_crew.dashboard.handlers.core import _editable_config_spec
    from kiro_crew.dashboard.handlers.updates_streams import _LOG_LEVELS

    if key == _LOG_LEVEL:
        # The Logs page's own control keeps this key out of the PATCH's rules.
        return {"type": "enum", "values": list(_LOG_LEVELS)}
    return _editable_config_spec(key) or {}


async def _checked(request: web.Request, settings: dict[str, Any]) -> dict[str, Any]:
    """The values to store for *settings*, or :class:`_Refused`. Writes nothing.

    ``agent.max_subagents`` is returned as sent: its cap is a stored setting, so it is
    judged under the lock (:func:`_save`).
    """
    from kiro_crew.config.loader_locations import overlay_pins
    from kiro_crew.dashboard.handlers.core import _check_config_value, _ConfigValueRefusal
    from kiro_crew.edition_locks import LOCKED_BY_POLICY, config_path_locked

    for key in sorted(settings):
        if key not in SETTINGS:
            name = key[:_KEY_CHARS]
            raise _Refused(
                400, "setting_not_available", f"{name!r} is not a setting this API serves", name
            )
    for key in sorted(settings):
        if config_path_locked(key):
            raise _Refused(403, "locked_by_policy", LOCKED_BY_POLICY, key)
        if await asyncio.to_thread(overlay_pins, *key.split(".")):
            raise _overlay_owned(key)
    if _BACKEND in settings:
        _refuse_backend_policy(settings[_BACKEND])
    out: dict[str, Any] = {}
    new_backend: str | None = None
    # The harness first: a model sent beside it is judged on the harness it will run on.
    for key in sorted(settings, key=lambda k: (k != _BACKEND, k)):
        value = settings[key]
        if key == _MAX_SUBAGENTS:
            out[key] = value
            continue
        if key == _LOG_LEVEL and isinstance(value, str):
            value = value.upper()  # as the Logs page's route reads it
        checked = await _check_config_value(
            request, key, _spec(key), value, new_backend=new_backend
        )
        if isinstance(checked, _ConfigValueRefusal):
            raise _Refused(checked.status, checked.code or "invalid_request", checked.message, key)
        out[key] = checked.value
        if key == _BACKEND:
            new_backend = _new_backend(checked.value)
    return out


def _change_row(key: str, before: Any, after: Any) -> dict[str, Any]:
    return {"field": key, "before": _shown(before), "after": _shown(after)}


def _record_request(request: web.Request, changes: Mapping[str, tuple[Any, Any]]) -> None:
    """One ``requested`` row per key about to change, or :class:`_Refused`. BLOCKING.

    Fail closed: a log that started can stop taking rows later, and only a critical
    write reports that.
    """
    try:
        for key in sorted(changes):
            _audit(
                request,
                UPDATE_OPERATION,
                "requested",
                _change_row(key, *changes[key]),
                critical=True,
            )
    except (OSError, RuntimeError):
        # RuntimeError: the log cannot sign a row (a damaged key, SelHmacKeyTooShort).
        raise _Refused(
            503, "audit_unavailable", "the change could not be recorded; nothing was saved"
        ) from None


def _subagent_cap(doc: Mapping[str, Any]) -> int:
    """The cap on ``agent.max_subagents`` that *doc* and the overlay set. BLOCKING.

    The overlay's cap wins. Either is read as the loader reads it: a number out of range
    is clamped, and a value that is no number is the default.
    """
    from kiro_crew.config.fields import _safe_int, field_default
    from kiro_crew.config.loader import (
        MAX_SUBAGENTS_FIXED_FLOOR,
        SUBAGENT_AUTO_MAX_CEILING,
        AgentConfig,
    )
    from kiro_crew.config.loader_locations import overlay_entry

    in_overlay, cap = overlay_entry("agent", _SUBAGENT_CAP)
    if not in_overlay:
        _in_config, cap = _in_doc(doc, f"agent.{_SUBAGENT_CAP}")
    default = field_default(AgentConfig, _SUBAGENT_CAP)
    return _safe_int(cap, default, MAX_SUBAGENTS_FIXED_FLOOR, SUBAGENT_AUTO_MAX_CEILING)


def _logger_change(level: str) -> _Changes:
    """The ``agent.log_level`` change that *level* makes to the running logger alone."""
    running = logging.getLevelName(logging.getLogger("kiro_crew").level)
    return {} if running == level else {_LOG_LEVEL: (running, level)}


def _save(
    request: web.Request, version: str, values: Mapping[str, Any]
) -> tuple[_Changes, _Changes]:
    """Save *values* in one locked write: ``(changes, logger_change)``.

    ``changes`` is the ``(before, after)`` of each key that moved on disk.
    ``logger_change`` is the log level when it did not, and the logger runs at another.

    BLOCKING. The version, the overlay and the sub-agent cap are read inside the lock
    the write holds, so nothing can move between the check and the save. The change is
    recorded there too, before it is made.
    """
    from kiro_crew.config.loader import config_path, update_config_locked
    from kiro_crew.config.superseded_defaults import ack_explicit_write_tree
    from kiro_crew.dashboard.handlers.core import (
        _config_leaf_section,
        _max_subagents_problem,
    )

    changes: _Changes = {}
    logger_change: _Changes = {}

    def mutate(doc: dict[str, Any]) -> dict[str, Any] | None:
        stored = _stored(doc)
        if _version(stored) != version:
            raise _Refused(
                409,
                "settings_changed",
                "a setting changed since this version was read; read the settings again",
                "version",
            )
        for key in values:
            if stored[key].in_overlay:
                raise _overlay_owned(key)
        if _MAX_SUBAGENTS in values:
            if problem := _max_subagents_problem(values[_MAX_SUBAGENTS], _subagent_cap(doc)):
                raise _Refused(400, "invalid_request", problem, _MAX_SUBAGENTS)
        for key, value in values.items():
            old = stored[key]
            if not (old.in_config and _same_json(old.saved, value)):
                changes[key] = (old.saved, value)
        if _LOG_LEVEL in values and _LOG_LEVEL not in changes:
            logger_change.update(_logger_change(values[_LOG_LEVEL]))
        _record_request(request, {**changes, **logger_change})
        for key, (_before, value) in changes.items():
            parts = key.split(".")
            _config_leaf_section(doc, parts)[parts[-1]] = value
            ack_explicit_write_tree(key, value)
        return doc if changes else None

    update_config_locked(config_path(), mutate=mutate)
    return changes, logger_change


async def _write(
    request: web.Request, version: str, values: Mapping[str, Any]
) -> tuple[_Changes, _Changes] | web.Response:
    from kiro_crew.config.loader import (
        ConfigReadError,
        ConfigWriteRefused,
        PendingEditBlocksSave,
    )
    from kiro_crew.dashboard.handlers.agents import _get_config_lock

    try:
        async with _get_config_lock():
            return await asyncio.to_thread(_save, request, version, values)
    except ConfigReadError:
        pass  # answered below, once the lock is released
    except PendingEditBlocksSave as exc:
        raise _Refused(409, exc.code, str(exc)) from None
    except ConfigWriteRefused as exc:
        # Not one of these settings: the document already holds a value no save may keep.
        raise _Refused(500, "config_write_failed", str(exc)) from None
    except (OSError, ValueError):
        # ValueError: a section of config.json that is not an object.
        raise _Refused(
            500, "config_write_failed", "config.json could not be written; nothing was saved"
        ) from None
    await _refusal_row(request, "", "config_unreadable")
    return await _unreadable(request)


async def _refusal_row(request: web.Request, key: str, code: str) -> None:
    await _audit_soon(request, UPDATE_OPERATION, "denied", {"field": key}, error=code)


async def _record(
    request: web.Request, changes: Mapping[str, tuple[Any, Any]], shown_before: Mapping[str, Any]
) -> None:
    """One ``ok`` row per changed key, and the Global memory line the dashboard's save writes."""
    from kiro_crew.dashboard.handlers import change_cards

    for key in sorted(changes):
        before, after = changes[key]
        await _audit_soon(request, UPDATE_OPERATION, "ok", _change_row(key, before, after))
        change_cards._record_memory(
            ("PATCH", "/api/config/kirocrew"),
            {},
            {"path": key, "value": after},
            shown_before.get(key),
            _VIA,
        )


async def _apply_log_level() -> None:
    """Give the logger the configured level, as the Logs page's route does.

    ``-v`` starts the logger at another level than the configured one, and the config
    watcher skips a save that leaves the configured one as it was. The level is read
    back, not taken from the request, so a later save is not undone.
    """
    from kiro_crew.dashboard.handlers.updates_streams import apply_log_level

    values = await asyncio.to_thread(_loaded_values)
    apply_log_level(values[_LOG_LEVEL], source="Crew API")


async def _update(request: web.Request) -> web.StreamResponse:
    if (denied := await _host_owner_refusal(request, UPDATE_OPERATION)) is not None:
        return denied
    from kiro_crew.dashboard.handlers.core import _hot_apply_after_write, _record_backend_setup
    from kiro_crew.dashboard.origin import mark_audit_claimed

    mark_audit_claimed(request)
    try:
        version, settings = await _body(request)
        values = await _checked(request, settings)
        shown_before = await asyncio.to_thread(_loaded_values)
        written = await _write(request, version, values)
    except _Refused as exc:
        await _refusal_row(request, exc.param or "", exc.code)
        return _error(request, exc.status, exc.code, exc.message, exc.param)
    if isinstance(written, web.Response):
        return written
    changes, logger_change = written
    await _record(request, changes, shown_before)
    if changes:
        await _hot_apply_after_write()
    if _LOG_LEVEL in values:
        await _apply_log_level()
    for key, change in logger_change.items():
        await _audit_soon(request, UPDATE_OPERATION, "ok", _change_row(key, *change))
    if _BACKEND in values and not await _record_backend_setup(
        request, _new_backend(values[_BACKEND])
    ):
        return _error(
            request,
            503,
            "setup_marker_write_failed",
            "the settings were saved, but the record that setup is complete was not;"
            " read the settings, then send agent.acp_backend again",
            _BACKEND,
        )
    return await _answer(request, saved=True)


def _route(step: Handler, operation: str) -> Handler:
    return audit_gated(owner_route(step, operation), step)


#: ``GET /v1/crew/owner/settings``.
api_owner_settings_read = _route(_read, READ_OPERATION)
#: ``PATCH /v1/crew/owner/settings``.
api_owner_settings_update = _route(_update, UPDATE_OPERATION)
