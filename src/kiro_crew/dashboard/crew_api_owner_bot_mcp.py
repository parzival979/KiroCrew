"""The Owner routes of one Bot's MCP servers: ``/v1/crew/owner/bots/{slug}/mcp-servers``.

They read and write the servers in the Bot's own agent file through the service behind
the Bot's Capabilities page (``PUT /api/agents/{name}/capabilities``): the same revision
lock, governance filter, owner-only write, gateway overlay refresh and worker reload.
Only the servers the file adds to the worker's own are listed and changed here.

Who may call: the machine owner alone (``crew_api_owner_bot_config._bot_twin``). A command
server is a program this machine runs, so an app, a teammate, the entry port and an
internal caller are refused before the body is read.

What these routes add to the page's:

* No answer, error, log line or audit row holds the value of an environment variable or a
  header. A read says whether each one is set, and where its value is kept. A write
  keeps a stored value with ``{"keep": true}``.
* Adding a server approves nothing. When it is new, or what it launches changed, the
  approvals saved in the file for its tools are removed. A ``permissions`` rule there that
  allows them is not edited: the write is refused while it names the server.
* Every write is recorded before it is made, and is not made when the record cannot be
  written.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Final
from urllib.parse import urlsplit

from aiohttp import web

from kiro_crew.agent_capabilities import (
    CapabilityError,
    CapabilityService,
    _contains_mask,
    _retain_transport,
    _rows,
    safe_view,
)
from kiro_crew.dashboard.crew_api_owner import Handler
from kiro_crew.dashboard.crew_api_owner_bot_config import (
    _audit,
    _audit_soon,
    _bot_twin,
    _error,
    _memory_line,
)
from kiro_crew.mate_approval_revocations import RevocationsUnreadable
from kiro_crew.platform import redact_via_context

logger = logging.getLogger(__name__)

LIST_OPERATION: Final = "crew_api.owner_bots.mcp_servers.list"
READ_OPERATION: Final = "crew_api.owner_bots.mcp_servers.read"
WRITE_OPERATION: Final = "crew_api.owner_bots.mcp_servers.write"
REMOVE_OPERATION: Final = "crew_api.owner_bots.mcp_servers.remove"

#: What a read shows in place of an argument or a URL that holds a credential.
MASK: Final = "[REDACTED]"
_COMMAND_FIELDS: Final = frozenset({"command", "args", "env"})
_URL_FIELDS: Final = frozenset({"url", "headers"})
_WRITE_FIELDS: Final = _COMMAND_FIELDS | _URL_FIELDS | {"revision"}
#: Stored settings this API does not show that outlive a change of what is launched:
#: each only narrows the server. Any other (an OAuth client secret among them) belongs
#: to the program or address it was saved for.
_NARROWING_FIELDS: Final = frozenset({"disabled", "disabledTools", "timeout"})
#: A new server's name. No ``/``: ``@name/tool`` is how a rule names one of its tools.
_NAME_RE: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
#: Kiro Crew's own servers, some of which a session mounts beside the worker's file.
_RESERVED_PREFIX: Final = "kirocrew"
_CAPABILITIES_ROUTE: Final = ("PUT", "/api/agents/{name}/capabilities")


class _Refused(Exception):
    """A refusal of the request, with the contract's code. Never carries a value."""

    def __init__(self, status: int, code: str, message: str, param: str | None = None) -> None:
        super().__init__(code)
        self.status, self.code, self.message, self.param = status, code, message, param


def _bad(message: str, param: str | None = None) -> _Refused:
    return _Refused(400, "invalid_request", message, param)


class _File:
    """One read of a Bot's agent file: its spec, revision, rows and own servers. Blocking."""

    def __init__(self, bot: str) -> None:
        from kiro_crew import mate_capabilities
        from kiro_crew.agent_sdk import agent_specs
        from kiro_crew.config.paths import mate_agents_dir
        from kiro_crew.mate_worker import MATE_WORKER_AGENT, _use_registered_app_launch_lines

        if not mate_capabilities.binding_is_mate(bot):
            raise _Refused(
                409,
                "bot_file_required",
                "this Bot shares an agent template and has no agent file of its own to hold servers",
            )
        _path, self.spec = mate_capabilities._load_spec(bot)
        self.revision = mate_capabilities._revision(self.spec)
        self.rows = _rows(self.spec, {})
        try:
            base = agent_specs.load_agent_spec(mate_agents_dir(), MATE_WORKER_AGENT)
        except agent_specs.AgentSpecUnreadable as exc:
            raise OSError("the worker's agent file is unreadable") from exc
        servers = base.get("mcpServers")
        #: The worker's own servers, which win over a same-named one in the Bot's file.
        self.base = {str(n).casefold() for n in servers} if isinstance(servers, dict) else set()
        self.servers: dict[str, dict[str, Any]] = {
            name: entry
            for name, entry in self.rows["mcpServers"].items()
            if name.casefold() not in self.base
        }
        # An app's server starts as the app registers it now, whatever the file says.
        _use_registered_app_launch_lines(base, {"mcpServers": self.servers})


# ── what a read shows ────────────────────────────────────────────────────────


def _values_view(values: Any, *, vault: bool) -> dict[str, Any]:
    """Each name of an env or header map with whether it is set and where it is kept."""
    from kiro_crew.mcp_gateway.secret_uri import secret_reference_keys

    values = values if isinstance(values, dict) else {}
    referenced = set(secret_reference_keys(values)) if vault else set()
    return {
        redact_via_context(name): {
            "set": bool(value),
            "stored_in": "vault" if name in referenced else "agent_file",
        }
        for name, value in values.items()
    }


def _view(name: str, entry: dict[str, Any], revision: str) -> dict[str, Any]:
    from kiro_crew.mcp_cleanup import mcp_entry_is_muted, mcp_entry_is_remote

    shown = safe_view(entry)
    view: dict[str, Any] = {"object": "crew.bot_mcp_server", "name": name, "revision": revision}
    if mcp_entry_is_remote(entry):
        view["url"] = shown.get("url") or ""
        view["headers"] = _values_view(entry.get("headers"), vault=False)
    elif entry.get("command"):
        view["command"] = shown["command"]
        view["args"] = shown.get("args") or []
        view["env"] = _values_view(entry.get("env"), vault=True)
    # No route here tries a server, so none can say that one works.
    view["status"] = {"state": "disabled" if mcp_entry_is_muted(entry) else "not_checked"}
    return view


# ── what a write asks for ────────────────────────────────────────────────────


async def _body(request: web.Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except (ValueError, UnicodeDecodeError, LookupError):
        # LookupError: a charset in Content-Type that Python does not know.
        raise _bad("the body is not JSON") from None
    if not isinstance(body, dict):
        raise _bad("the body must be a JSON object")
    if set(body) - _WRITE_FIELDS:
        # Not named: a secret put in the wrong place can be a key.
        raise _bad("the body has a field this route does not know")
    if not isinstance(body.get("revision"), str) or not body["revision"]:
        raise _bad("revision is required: send the one the read answered", "revision")
    if ("command" in body) == ("url" in body):
        raise _bad("send exactly one of command and url")
    allowed = _COMMAND_FIELDS if "command" in body else _URL_FIELDS
    for field in sorted(set(body) - allowed - {"revision"}):
        raise _bad(f"{field} does not belong to this kind of server", field)
    return body


def _pointer(*parts: str) -> str:
    return "".join("/" + p.replace("~", "~0").replace("/", "~1") for p in parts)


def _leaves(
    body: Mapping[str, Any], field: str, stored: Mapping[str, Any]
) -> tuple[dict[str, str], bool]:
    """``(the env or header map *body* asks for, whether it keeps a stored value)``."""
    wanted = body.get(field, {})
    if not isinstance(wanted, dict):
        raise _bad(f"{field} must be an object", field)
    held = stored.get(field)
    held = held if isinstance(held, dict) else {}
    shape = f'each entry of {field} is {{"value": "..."}} or {{"keep": true}}'
    out: dict[str, str] = {}
    keeps = False
    for name, leaf in wanted.items():
        if not isinstance(leaf, dict) or len(leaf) != 1:
            raise _bad(shape, field)
        if "secret" in leaf:
            raise _Refused(
                400, "unsupported_parameter", f"{field} cannot store a value in the vault", field
            )
        if leaf.get("keep") is True:
            if name not in held:
                raise _bad(f"an entry of {field} keeps a value that is not stored", field)
            out[name] = held[name]
            keeps = True
            continue
        value = leaf.get("value")
        if not isinstance(value, str):
            raise _bad(shape, field)
        if "secret://" in value:
            raise _Refused(
                400, "unsupported_parameter", f"{field} cannot refer to a vault secret", field
            )
        if _contains_mask(value):
            raise _bad(f"a value of {field} is a mask; send the value or keep it", field)
        out[name] = value
    return out, keeps


def _unmasked(field: str, value: Any, stored: Mapping[str, Any]) -> Any:
    """*value* of *field* with the masks the read showed there put back from *stored*.

    A masked argument stands for the stored one only while every argument before it is as
    the read showed it: after a removal the same place can hold another option's secret.
    """
    if field not in stored:
        return value
    shown = safe_view(stored)[field]
    if isinstance(value, list) and isinstance(shown, list):
        out = []
        for i, v in enumerate(value):
            if v == MASK:
                if value[: i + 1] != shown[: i + 1]:
                    raise _bad(
                        f"a masked entry of {field} is kept only while the ones before it stay"
                        " as the read showed them; send its value",
                        field,
                    )
                v = stored[field][i]
            out.append(v)
        return out
    return stored[field] if value == MASK and shown == MASK else value


def _entry(body: Mapping[str, Any], stored: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """``(the entry to store, whether what it launches changed)`` for a write over *stored*."""
    from kiro_crew.dashboard.handlers.mcp_custom import _validate_spec

    entry: dict[str, Any] = {}
    if "command" in body:
        entry["command"] = _unmasked("command", body["command"], stored)
        entry["args"] = _unmasked("args", body.get("args", []), stored)
        entry["env"], _ = _leaves(body, "env", stored)
        if any(not n or "=" in n or not n.isprintable() for n in entry["env"]):
            raise _bad("an environment variable's name is not valid", "env")
    else:
        entry["url"] = _unmasked("url", body["url"], stored)
        entry["headers"], keeps = _leaves(body, "headers", stored)
        if keeps and entry["url"] != stored.get("url"):
            # A stored header is a credential for the address it was typed for.
            raise _bad("a header is kept only while url stays the same; send its value", "headers")
    # The names tell the validator that a kept value may look like the page's own mask.
    if (problem := _validate_spec(entry, frozenset({"env", "headers"}))) is not None:
        raise _bad(problem)
    if "url" in entry:
        try:
            host = urlsplit(entry["url"]).hostname
        except ValueError:
            host = None
        if not host:
            raise _bad("url must name a host", "url")
    else:
        if any("\0" in t for t in (entry["command"], *entry["args"], *entry["env"].values())):
            raise _bad("a value holds a NUL character")

    changed = not stored or any(
        (entry.get(field) or None) != (stored.get(field) or None)
        for field in ("command", "args", "url")
    )
    hidden = {
        key: value
        for key, value in stored.items()
        if key not in _COMMAND_FIELDS | _URL_FIELDS and (not changed or key in _NARROWING_FIELDS)
    }
    return {**hidden, **entry}, changed


def _masked(value: Any, stored: Any, shown: Any, at: tuple[str, ...], retain: list[str]) -> Any:
    """*value* with each leaf equal to a *stored* one the read masks left masked.

    Their places go in *retain*: the capability edit restores them from the file itself,
    and it refuses any other value that looks like a mask.
    """
    if isinstance(value, dict) and isinstance(stored, dict) and isinstance(shown, dict):
        return {
            k: _masked(v, stored.get(k), shown.get(k), (*at, k), retain) for k, v in value.items()
        }
    if isinstance(value, list) and isinstance(stored, list) and isinstance(shown, list):
        kept = min(len(stored), len(shown))
        return [
            _masked(v, stored[i], shown[i], (*at, str(i)), retain) if i < kept else v
            for i, v in enumerate(value)
        ]
    if isinstance(value, str) and value == stored and shown == MASK and value != MASK:
        retain.append(_pointer(*at))
        return MASK
    return value


def _operations(file: _File, name: str, entry: dict[str, Any], changed: bool) -> list[dict]:
    """The capability edit that stores *entry*, mounts it and drops approvals it outgrew."""
    from kiro_crew.mate_worker import _server_of, server_selectors

    stored = file.servers.get(name, {})
    retain: list[str] = []
    value = _masked(entry, stored, safe_view(stored), (), retain)
    # Raises for a value the edit would refuse, before anything is recorded.
    _retain_transport(value, retain, stored)
    ops: list[dict] = [
        {
            "section": "mcpServers",
            "id": name,
            "action": "set",
            "value": value,
            "retain_paths": retain,
        }
    ]
    whole = f"@{name}"
    if not stored:
        # A selector left from an earlier server of this name would mount only part of it.
        ops += [
            {"section": "tools", "id": ref, "action": "remove"}
            for ref in file.rows["tools"]
            if ref != whole and _server_of(ref) == name
        ]
    if not stored or not server_selectors(file.spec, [name]):
        # Declaring a server does not mount it; selecting it does.
        ops.append({"section": "tools", "id": whole, "action": "set", "value": True})
    if changed:
        ops += [
            {"section": section, "id": ref, "action": "remove"}
            for section in ("allowedTools", "autoApprove")
            for ref in file.rows[section]
            if _server_of(ref) == name
        ]
    return ops


def _require_no_allow_rule(file: _File, name: str) -> None:
    """Refuse a new or changed launch while a ``permissions`` rule allows *name*'s tools.

    The worker turns such a rule into an approval, so the new program would run unasked.
    """
    from kiro_crew.mate_worker_kit import _allow_rules

    for rule in _allow_rules(file.spec):
        match = rule.get("match")
        if rule.get("capability") == "mcp" and any(
            str(pattern).partition("/")[0].casefold() == name.casefold()
            for pattern in (match if isinstance(match, list) else [match])
        ):
            raise _Refused(
                409,
                "approval_rule_exists",
                "a permissions rule in the Bot's agent file allows this server's tools without"
                " asking; remove the rule, or use another server name",
                "server",
            )


def _policy_refuses(name: str) -> bool:
    """Whether this machine's policy refuses every tool of the server *name*. Blocking.

    The tool gate asks the same question on every call; asking it here keeps a server no
    tool of which can run from being stored. A policy that cannot be read refuses.
    """
    from kiro_crew.platform import governance
    from kiro_crew.platform.context import current_context

    try:
        ceiling = getattr(current_context(), "governance", None)
        if governance.gate_decision(ceiling, None, f"mcp__{name}__any-tool").permitted:
            return False
        # A policy that names single tools of the server may allow one of them. A rule
        # that denies one is named here too, so each is asked about itself.
        rules = governance.policy_level_control(ceiling, "mcp")
        declared = getattr(rules, "declared_patterns", None)
        prefix = f"@{name}/".casefold()
        return not any(
            ref.casefold().startswith(prefix)
            and governance.resolve(ceiling, None, "mcp", ref).permitted
            for ref in (str(p).strip() for p in (declared() if declared else ()))
        )
    except Exception:  # noqa: BLE001 - what cannot be judged is refused
        logger.warning("Bot MCP servers: the policy could not be read")
        return True


async def _require_allowed(name: str) -> None:
    if await asyncio.to_thread(_policy_refuses, name):
        raise _Refused(
            403, "blocked_by_policy", "this machine's policy does not allow this MCP server"
        )


# ── the routes ───────────────────────────────────────────────────────────────


async def _recorded(request: web.Request, operation: str, resources: Mapping[str, Any]) -> None:
    """Record what is about to be done, or refuse it."""
    record = functools.partial(_audit, request, operation, "requested", resources, critical=True)
    try:
        await asyncio.to_thread(record)
    except (OSError, RuntimeError):
        # RuntimeError: the log cannot sign a row (a damaged key).
        raise _Refused(
            503, "audit_unavailable", "this could not be recorded, so it was not done"
        ) from None


def _refusal_of(exc: CapabilityError) -> _Refused:
    if exc.code == "stale_revision":
        return _Refused(
            409, exc.code, "the Bot's file changed since that revision; read it again", "revision"
        )
    if exc.code == "request_too_large":
        return _Refused(413, "payload_too_large", "the server's definition is too large")
    if exc.status == 400:
        return _bad("the server's definition is not valid")
    return _Refused(exc.status, exc.code, "the Bot's agent file cannot be used as it is")


#: One route's own work, run for the Bot the path names: (request, the Bot's config name).
Step = Callable[[web.Request, str], Awaitable[web.StreamResponse]]


def _route(step: Step, operation: str) -> Callable[[Handler], Handler]:
    """The builder of *step*'s Owner route, whose failures are answered without their text."""

    async def _run(request: web.Request, _twin: Handler, bot: str, _cfg: Any) -> web.StreamResponse:
        try:
            return await step(request, bot)
        except _Refused as exc:
            refused = exc
        except CapabilityError as exc:
            refused = _refusal_of(exc)
        except (OSError, ValueError, RevocationsUnreadable) as exc:
            # The error can quote the file, so only its type is logged.
            logger.warning("Bot MCP servers: %s failed: %s", operation, type(exc).__name__)
            refused = _Refused(
                503, "capabilities_unavailable", "the Bot's agent file could not be read or written"
            )
        if request.method != "GET":
            await _audit_soon(
                request,
                operation,
                "error",
                {"bot": bot, "server": request.match_info["server"]},
                error=refused.code,
            )
        return _error(request, refused.status, refused.code, refused.message, refused.param)

    return lambda twin: _bot_twin(twin, operation, _run)


def _found(file: _File, name: str) -> dict[str, Any]:
    if name not in file.servers:
        raise _Refused(404, "not_found", "this Bot has no MCP server of its own by that name")
    return file.servers[name]


async def _list(request: web.Request, bot: str) -> web.Response:
    file = await asyncio.to_thread(_File, bot)
    data = [_view(n, e, file.revision) for n, e in file.servers.items()]
    return web.json_response({"object": "list", "revision": file.revision, "data": data})


async def _read(request: web.Request, bot: str) -> web.Response:
    name = request.match_info["server"]
    file = await asyncio.to_thread(_File, bot)
    return web.json_response(_view(name, _found(file, name), file.revision))


async def _save(
    request: web.Request, bot: str, revision: str, operations: list[dict]
) -> dict[str, Any]:
    """Store the edit as the Capabilities page's save does, and reload the Bot's workers."""
    from kiro_crew.dashboard import agent_folders
    from kiro_crew.dashboard.crewmate_worker_reload import schedule_reload_workers
    from kiro_crew.dashboard.handlers.agent_capabilities import (
        _SERVICE,
        _catalog,
        _connections,
        _put_routed,
        save_and_refresh_overlays,
    )

    service = request.app.get(_SERVICE) or CapabilityService(_catalog, _connections)
    # The Bot's own file has no preview step to prove: its save compares the revision.
    edit = {"revision": revision, "operations": operations, "preview_token": ""}
    result = await save_and_refresh_overlays(functools.partial(_put_routed, service, bot, edit))
    state = request.app["state"]
    await agent_folders.announce_written(state)
    schedule_reload_workers(state, bot)
    _memory_line(_CAPABILITIES_ROUTE, bot, edit, None)
    return result


async def _write(request: web.Request, bot: str) -> web.Response:
    name = request.match_info["server"]
    body = await _body(request)
    file = await asyncio.to_thread(_File, bot)
    if name.casefold() in file.base or name.casefold().startswith(_RESERVED_PREFIX):
        raise _Refused(409, "name_taken", "Kiro Crew's own MCP servers use this name", "server")
    if ":" in name:
        # Workers start it with the app's own line, so a change here would do nothing.
        raise _Refused(409, "name_taken", "an app sets how this MCP server starts", "server")
    stored = file.servers.get(name)
    if stored is None and (not _NAME_RE.fullmatch(name) or ".." in name):
        raise _bad(
            "a server's name is 1 to 128 letters, digits, '.', '_' or '-',"
            " and starts with a letter or digit",
            "server",
        )
    if body["revision"] != file.revision:
        raise CapabilityError("stale_revision")
    entry, changed = _entry(body, stored or {})
    if changed:
        _require_no_allow_rule(file, name)
    operations = _operations(file, name, entry, changed)
    await _require_allowed(name)
    row = {
        "bot": bot,
        "server": name,
        "action": "add" if stored is None else "change",
        "kind": "command" if "command" in entry else "url",
        "launch_changed": changed,
    }
    await _recorded(request, WRITE_OPERATION, row)
    result = await _save(request, bot, file.revision, operations)
    await _audit_soon(request, WRITE_OPERATION, "ok", row)
    view = _view(name, entry, result["revision"])
    view["gateway_restart_required"] = bool(result.get("gateway_restart_required"))
    if stored is None:
        return web.json_response(view, status=201)
    return web.json_response(view)


async def _remove(request: web.Request, bot: str) -> web.Response:
    name = request.match_info["server"]
    revision = request.query.get("revision", "")
    if not revision:
        raise _bad("revision is required: send the one the read answered", "revision")
    file = await asyncio.to_thread(_File, bot)
    _found(file, name)
    if revision != file.revision:
        raise CapabilityError("stale_revision")
    row = {"bot": bot, "server": name, "action": "remove"}
    await _recorded(request, REMOVE_OPERATION, row)
    # Its tools' selectors and approvals leave the file with it.
    result = await _save(
        request, bot, revision, [{"section": "mcpServers", "id": name, "action": "remove"}]
    )
    await _audit_soon(request, REMOVE_OPERATION, "ok", row)
    return web.json_response(
        {
            "object": "crew.bot_mcp_server.deleted",
            "name": name,
            "revision": result["revision"],
            "deleted": True,
        }
    )


#: Each route's builder, given the handler of the Capabilities page's route.
list_route = _route(_list, LIST_OPERATION)
read_route = _route(_read, READ_OPERATION)
write_route = _route(_write, WRITE_OPERATION)
remove_route = _route(_remove, REMOVE_OPERATION)
