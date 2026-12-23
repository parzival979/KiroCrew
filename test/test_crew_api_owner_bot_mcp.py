"""The Owner routes of one Bot's MCP servers: ``/v1/crew/owner/bots/{slug}/mcp-servers``.

A command server is a program this machine runs, so these tests pin who may add one: the
machine owner, and no app, teammate, entry-port, internal or agent caller. They pin what
leaves: no value of an environment variable or a header is in any answer, log line, audit
row or memory line, through a write, a change, a removal and a failure. And they
pin what a write does to the Bot's file: the revision is compared, nothing is stored when
the audit log or the disk refuses, adding a server approves none of its tools, and the
approvals of a server whose launch changed are removed.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from guide_route_helpers import FakeState, run_guide_app
from member_goals_helpers import ORDINARY, _seed, _slug
from test_shared_crew_teammate_owner_access import TEAMMATES, _publish

from kiro_crew.config.loader import KiroCrewConfig, _invalidate_config_cache
from kiro_crew.config.paths import mate_agents_dir
from kiro_crew.dashboard import crew_api_owner_bot_mcp as bot_mcp
from kiro_crew.dashboard import route_access
from kiro_crew.dashboard import routes as routes_pkg
from kiro_crew.dashboard.crew_api_errors import answers_refusals_in_contract_shape
from kiro_crew.dashboard.crew_api_scopes import OWNER, ROUTES
from kiro_crew.mate_worker import MATE_WORKER_AGENT

BASE = "/v1/crew/owner/bots/{slug}/mcp-servers"
ONE = BASE + "/{server}"
SERVED = {("GET", BASE), ("GET", ONE), ("PUT", ONE), ("DELETE", ONE)}
#: Shapeless on purpose: no redaction rule can know it, so only the design keeps it in.
SECRET = "plum-harbor-ninety-two"
COMMAND = {"command": "/opt/tools/tickets", "args": ["--stdio"]}
#: An entry that only points at the organization's MCP registry.
REGISTRY = {"type": "registry"}


@functools.cache
def _routes() -> tuple[tuple[str, str, Any], ...]:
    app = web.Application()
    routes_pkg.register_all(app)
    return tuple(
        (route.method, route.resource.canonical, route.handler)
        for route in app.router.routes()
        if route.resource is not None
        and route.method != "HEAD"
        and route.resource.canonical.startswith(BASE)
    )


class _Log:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.fail_critical = False

    def log_api_access(self, **kw: Any) -> None:
        if kw.get("critical") and self.fail_critical:
            raise OSError("disk full")
        self.rows.append(kw)

    def ours(self) -> list[tuple[str, str, dict[str, Any]]]:
        return [
            (r["operation"].rsplit(".", 1)[1], r["outcome"], json.loads(r["resources"]))
            for r in self.rows
            if str(r.get("operation", "")).startswith("crew_api.owner_bots.mcp_servers.")
        ]


@pytest.fixture
def audit(monkeypatch) -> _Log:
    import kiro_crew.sel as sel_mod

    log = _Log()
    monkeypatch.setattr(sel_mod, "sel", lambda: log)
    monkeypatch.setattr(sel_mod, "sel_is_warm", lambda: True)
    return log


class _State(FakeState):
    def __init__(self) -> None:
        super().__init__()
        self.conversation_log = None
        self._agent_folder_signatures: dict[str, Any] = {}
        self.refreshed: list[str] = []

    def push_refresh(self, kind: str) -> None:
        self.refreshed.append(kind)


class Bot:
    """One Bot that owns its agent file, and the calls the tests make about it."""

    def __init__(self, reloads: list[str]) -> None:
        self.state = _State()
        self.slug = _slug(ORDINARY)
        self.path = mate_agents_dir() / f"{ORDINARY}.json"
        self.reloads = reloads

    def file(self) -> dict[str, Any]:
        return json.loads(self.path.read_text(encoding="utf-8"))

    def store(self, **spec: Any) -> None:
        self.path.write_text(json.dumps({"name": ORDINARY, **spec}), encoding="utf-8")

    def send(
        self, method: str, path: str = BASE, body: Any = None, *, server="tickets", who="owner", **q
    ) -> tuple[int, Any]:
        async def go(client):
            url = path.format(slug=self.slug, server=server)
            r = await client.request(method, url, json=body, params=q, headers={"X-Test-Auth": who})
            return r.status, await r.json()

        return run_guide_app(go, self.state, extra_routes=_routes())

    def revision(self) -> str:
        status, served = self.send("GET")
        assert status == 200, served
        return served["revision"]

    def put(self, body: dict[str, Any], server: str = "tickets", **kw: Any) -> tuple[int, Any]:
        return self.send("PUT", ONE, {"revision": self.revision(), **body}, server=server, **kw)


@pytest.fixture
def bot(audit, monkeypatch) -> Bot:
    from kiro_crew.dashboard import crewmate_worker_reload

    _seed()
    cfg = KiroCrewConfig.load()
    cfg.agents[ORDINARY].kiro_agent = ORDINARY
    cfg.save()
    _invalidate_config_cache()
    folder = mate_agents_dir()
    folder.mkdir(parents=True, exist_ok=True)
    base = {
        "name": MATE_WORKER_AGENT,
        "tools": ["@kirocrew-core", "@shared"],
        "mcpServers": {"kirocrew-core": {"command": "x"}, "shared": {"command": "y"}},
    }
    (folder / f"{MATE_WORKER_AGENT}.json").write_text(json.dumps(base), encoding="utf-8")
    reloads: list[str] = []
    monkeypatch.setattr(
        crewmate_worker_reload, "schedule_reload_workers", lambda _s, m, **_k: reloads.append(m)
    )
    made = Bot(reloads)
    made.store(tools=[], mcpServers={})
    return made


def _code(served: Any) -> str:
    return served["error"]["code"]


# ── who may call ─────────────────────────────────────────────────────────────

CALLS = [
    ("GET", BASE, None),
    ("GET", ONE, None),
    ("PUT", ONE, {"revision": "r", **COMMAND}),
    ("DELETE", ONE, None),
]


def test_no_route_tries_a_server_and_no_text_says_one_does() -> None:
    """The four routes are all there is, in every table and in the published contract."""
    root = Path(__file__).resolve().parents[1]
    spec = json.loads(
        (root / "packages/crew-sdk/spec/crew-api.openapi.json").read_text(encoding="utf-8")
    )
    published = {
        (method.upper(), path)
        for path, item in spec["paths"].items()
        if path.startswith(BASE)
        for method in item
        if method in ("get", "put", "post", "patch", "delete")
    }
    assert published == SERVED
    for table in (ROUTES, route_access.ROUTES):
        assert {key for key in table if key[1].startswith(BASE)} == SERVED
    assert not answers_refusals_in_contract_shape(f"{ONE}/check".format(slug="s", server="t"))
    said = json.dumps([item for path, item in spec["paths"].items() if path.startswith(BASE)])
    said += json.dumps(
        [s for name, s in spec["components"]["schemas"].items() if "BotMcpServer" in name]
    )
    said += Path(bot_mcp.__file__).read_text(encoding="utf-8")
    said += (root / "packages/crew-sdk/tools/operation_names.json").read_text(encoding="utf-8")
    for word in (
        "mcp-servers/{server}/check",
        "mcp_servers_server_check",
        "McpServerCheck",
        "check_in_progress",
        "needs_sign_in",
        "probe_server",
        "checked status",
    ):
        assert word not in said, word


def test_each_route_is_an_owner_row_that_refuses_in_the_contracts_shape() -> None:
    assert {(m, p) for m, p, _ in _routes()} == SERVED
    for key in SERVED:
        assert ROUTES[key].api_tier == OWNER, key
        assert key in route_access.ROUTES, key
        assert answers_refusals_in_contract_shape(key[1].format(slug="s", server="t")), key


@pytest.mark.parametrize("method,path,body", CALLS)
@pytest.mark.parametrize("who", ["app", "internal", "internal-unattested", "internal-app", ""])
def test_a_caller_that_is_not_the_owner_is_refused(bot, who, method, path, body) -> None:
    """An app, an agent's own tool call, a bare internal secret, and no credential."""
    before = bot.path.read_bytes()
    status, served = bot.send(method, path, body, who=who)
    assert (status, _code(served)) == (403, "owner_only")
    assert bot.path.read_bytes() == before


@pytest.mark.parametrize("method,path,body", CALLS)
@pytest.mark.parametrize("who", TEAMMATES)
def test_a_shared_crew_teammate_is_refused(bot, monkeypatch, who, method, path, body) -> None:
    monkeypatch.setenv("KIROCREW_SHARED_CREW_PREVIEW", "1")
    before = bot.path.read_bytes()
    app = web.Application()
    bot.state.owner_id = "U_HOST_OWNER"
    app["state"] = bot.state
    names = {"slug": bot.slug, "server": "tickets"}
    request = make_mocked_request(method, path.format(**names), app=app, match_info=names)
    _publish(request, who)
    handler = {(m, p): h for m, p, h in _routes()}[(method, path)]
    response = asyncio.run(handler(request))
    assert (response.status, _code(json.loads(response.body))) == (403, "owner_only")
    assert bot.path.read_bytes() == before


@pytest.mark.parametrize("method,path,body", CALLS)
def test_the_entry_port_refuses_the_owners_own_credential(bot, method, path, body):
    """The gate of the entry port, in front of the routes the gateway registers."""
    from kiro_crew.dashboard import entry_gate

    class _Gate(entry_gate.EntryGate):
        def __init__(self) -> None:
            pass

        def owns(self, _request: web.Request) -> bool:
            return True

    before = bot.path.read_bytes()

    async def go() -> tuple[int, Any]:
        from aiohttp.test_utils import TestClient, TestServer

        ref = entry_gate.GateRef()
        ref.gate = _Gate()
        app = web.Application(middlewares=[entry_gate.entry_gate_middleware])
        app["state"] = bot.state
        app[entry_gate.ENTRY_GATE_APP_KEY] = ref
        for m, p, handler in _routes():
            app.router.add_route(m, p, handler)
        async with TestClient(TestServer(app)) as client:
            url = path.format(slug=bot.slug, server="tickets")
            r = await client.request(method, url, json=body, headers={"Authorization": "Bearer x"})
            return r.status, await r.json()

    status, served = asyncio.run(go())
    assert (status, _code(served)) == (403, "owner_only")
    assert served["error"]["message"] == "Owner routes are answered on the Crew's own computer."
    assert bot.path.read_bytes() == before


# ── what a write does ────────────────────────────────────────────────────────


def test_adding_a_command_server_stores_and_mounts_it_and_approves_nothing(bot, audit) -> None:
    status, served = bot.put({**COMMAND, "env": {"TICKETS_TOKEN": {"value": SECRET}}})
    assert status == 201, served
    stored = bot.file()
    assert stored["mcpServers"] == {"tickets": {**COMMAND, "env": {"TICKETS_TOKEN": SECRET}}}
    assert stored["tools"] == ["@tickets"]
    assert not stored.get("allowedTools") and not stored.get("autoApprove")
    assert served == {
        "object": "crew.bot_mcp_server",
        "name": "tickets",
        "revision": bot.revision(),
        **COMMAND,
        "env": {"TICKETS_TOKEN": {"set": True, "stored_in": "agent_file"}},
        "status": {"state": "not_checked"},
        "gateway_restart_required": False,
    }
    # The Bot's idle workers take the file now, a busy one when its turn ends.
    assert (bot.reloads, bot.state.refreshed) == ([ORDINARY], ["agents"])
    row = {
        "bot": ORDINARY,
        "server": "tickets",
        "action": "add",
        "kind": "command",
        "launch_changed": True,
    }
    assert audit.ours() == [("write", "requested", row), ("write", "ok", row)]


def test_adding_a_url_server(bot) -> None:
    url = "https://mcp.example.com/v1"
    status, served = bot.put({"url": url, "headers": {"X-Key": {"value": SECRET}}})
    assert status == 201, served
    assert bot.file()["mcpServers"]["tickets"] == {"url": url, "headers": {"X-Key": SECRET}}
    assert served["url"] == url and "command" not in served
    assert served["headers"] == {"X-Key": {"set": True, "stored_in": "agent_file"}}


def test_a_change_replaces_the_server_and_keeps_what_it_says_to_keep(bot) -> None:
    bot.put({**COMMAND, "env": {"A": {"value": SECRET}, "B": {"value": "b"}}})
    status, served = bot.put({**COMMAND, "env": {"A": {"keep": True}, "C": {"value": "c"}}})
    assert status == 200, served
    assert bot.file()["mcpServers"]["tickets"]["env"] == {"A": SECRET, "C": "c"}


def test_a_kept_value_that_looks_like_a_mask_is_kept(bot) -> None:
    bot.store(tools=["@tickets"], mcpServers={"tickets": {**COMMAND, "env": {"A": "***"}}})
    status, served = bot.put({**COMMAND, "env": {"A": {"keep": True}}})
    assert status == 200, served
    assert bot.file()["mcpServers"]["tickets"]["env"] == {"A": "***"}


def test_a_masked_argument_sent_back_keeps_the_stored_one(bot) -> None:
    args = ["--api-key", SECRET, "--stdio"]
    bot.store(tools=["@tickets"], mcpServers={"tickets": {"command": "t", "args": args}})
    _, served = bot.send("GET", ONE)
    assert SECRET not in json.dumps(served) and bot_mcp.MASK in served["args"]
    status, served = bot.put({"command": "t", "args": served["args"]})
    assert status == 200, served
    assert bot.file()["mcpServers"]["tickets"]["args"] == args


@pytest.mark.parametrize(
    "sent",
    [
        ["--token", bot_mcp.MASK],
        ["--api-key", "new", "--token", bot_mcp.MASK],
        ["--api-key", bot_mcp.MASK, "--token", bot_mcp.MASK, bot_mcp.MASK],
    ],
    ids=["one-removed-before-it", "one-changed-before-it", "one-the-read-never-showed"],
)
def test_a_masked_argument_never_stands_for_another_ones_secret(bot, sent) -> None:
    args = ["--api-key", SECRET, "--token", f"{SECRET}-2"]
    bot.store(tools=["@tickets"], mcpServers={"tickets": {"command": "t", "args": args}})
    shown = bot.send("GET", ONE)[1]["args"]
    assert shown == ["--api-key", bot_mcp.MASK, "--token", bot_mcp.MASK]
    status, served = bot.put({"command": "t", "args": sent})
    assert (status, _code(served)) == (400, "invalid_request"), served
    assert bot.file()["mcpServers"]["tickets"]["args"] == args


def test_removing_a_server_takes_its_values_and_its_tools_rows_with_it(bot, audit) -> None:
    bot.put({**COMMAND, "env": {"A": {"value": SECRET}}})
    spec = bot.file()
    spec["allowedTools"] = ["@tickets/read"]
    bot.path.write_text(json.dumps(spec), encoding="utf-8")
    audit.rows.clear()
    status, served = bot.send("DELETE", ONE, revision=bot.revision())
    assert status == 200, served
    assert served == {
        "object": "crew.bot_mcp_server.deleted",
        "name": "tickets",
        "revision": bot.revision(),
        "deleted": True,
    }
    text = bot.path.read_text(encoding="utf-8")
    assert SECRET not in text and "tickets" not in text
    row = {"bot": ORDINARY, "server": "tickets", "action": "remove"}
    assert audit.ours() == [("remove", "requested", row), ("remove", "ok", row)]


# ── approvals ────────────────────────────────────────────────────────────────

APPROVED = {
    "tools": ["@tickets"],
    "allowedTools": ["@tickets/write", "@other/read"],
}


@pytest.mark.parametrize(
    "stored,body",
    [
        (COMMAND, {**COMMAND, "command": "/opt/tools/new"}),
        (COMMAND, {**COMMAND, "args": ["--other"]}),
        ({"url": "https://a.example.com/"}, {"url": "https://b.example.com/"}),
        (COMMAND, {"url": "https://a.example.com/"}),
    ],
    ids=["command", "args", "url", "kind"],
)
def test_a_changed_launch_loses_the_approvals_saved_for_the_old_one(bot, stored, body) -> None:
    bot.store(**APPROVED, mcpServers={"tickets": stored, "other": {"command": "o"}})
    status, served = bot.put(body)
    assert status == 200, served
    assert bot.file()["allowedTools"] == ["@other/read"]


def _rule(effect: str, *match: str) -> dict[str, Any]:
    return {"rules": [{"capability": "mcp", "effect": effect, "match": list(match)}]}


@pytest.mark.parametrize("pattern", ["tickets/*", "tickets/read", "tickets"])
@pytest.mark.parametrize("servers", [{}, {"tickets": {"command": "old"}}], ids=["new", "changed"])
def test_a_launch_an_allow_rule_already_covers_is_refused(bot, audit, servers, pattern) -> None:
    rules = _rule("allow", "other/*", pattern)
    bot.store(tools=[], mcpServers=servers, permissions=rules)
    before = bot.path.read_bytes()
    status, served = bot.put(COMMAND)
    assert (status, _code(served)) == (409, "approval_rule_exists"), served
    assert bot.path.read_bytes() == before
    assert [row for row in audit.ours() if row[1] == "ok"] == []


@pytest.mark.parametrize(
    "rules",
    [_rule("deny", "tickets/*"), _rule("ask", "tickets/*"), _rule("allow", "other/*")],
    ids=["deny", "ask", "another-server"],
)
def test_a_rule_that_allows_none_of_its_tools_stops_no_write_and_stays(bot, rules) -> None:
    bot.store(tools=[], mcpServers={}, permissions=rules)
    status, served = bot.put(COMMAND)
    assert status == 201, served
    assert bot.file()["permissions"] == rules


def test_an_allow_rule_does_not_stop_a_write_that_keeps_the_launch(bot) -> None:
    rules = _rule("allow", "tickets/*")
    bot.store(tools=["@tickets"], mcpServers={"tickets": COMMAND}, permissions=rules)
    status, served = bot.put({**COMMAND, "env": {"A": {"value": "a"}}})
    assert status == 200, served
    assert bot.file()["permissions"] == rules


def test_an_unchanged_launch_keeps_its_approvals_and_hidden_settings(bot) -> None:
    entry = {**COMMAND, "disabledTools": ["wipe"], "timeout": 9}
    bot.store(**APPROVED, mcpServers={"tickets": entry})
    status, served = bot.put({**COMMAND, "env": {"A": {"value": "a"}}})
    assert status == 200, served
    stored = bot.file()
    assert stored["allowedTools"] == APPROVED["allowedTools"]
    assert stored["mcpServers"]["tickets"] == {**entry, "env": {"A": "a"}}


def test_a_new_launch_keeps_only_the_settings_that_narrow_the_server(bot) -> None:
    entry = {
        "url": "https://a.example.com/",
        "disabledTools": ["wipe"],
        "oauth": {"clientId": "c", "clientSecret": SECRET},
    }
    bot.store(tools=["@tickets"], mcpServers={"tickets": entry})
    status, served = bot.put({"url": "https://b.example.com/"})
    assert status == 200, served
    assert bot.file()["mcpServers"]["tickets"]["disabledTools"] == ["wipe"]
    assert SECRET not in bot.path.read_text(encoding="utf-8")


def test_a_new_server_takes_no_approval_left_from_an_old_one_of_its_name(bot) -> None:
    bot.store(tools=["@tickets/read"], allowedTools=["@tickets"], mcpServers={})
    status, served = bot.put(COMMAND)
    assert status == 201, served
    stored = bot.file()
    assert (stored["tools"], stored.get("allowedTools") or []) == (["@tickets"], [])


@pytest.mark.parametrize("field", ["autoApprove", "allowedTools", "disabled", "oauth"])
def test_a_field_the_route_does_not_know_is_400_and_not_repeated(bot, field) -> None:
    before = bot.path.read_bytes()
    status, served = bot.put({**COMMAND, field: ["*"]})
    assert (status, _code(served)) == (400, "invalid_request")
    assert field not in json.dumps(served)
    assert bot.path.read_bytes() == before


# ── what a write refuses ─────────────────────────────────────────────────────

URL = {"url": "https://a.example.com/"}


@pytest.mark.parametrize(
    "body,code",
    [
        ({}, "invalid_request"),
        ({**COMMAND, **URL}, "invalid_request"),
        ({**COMMAND, "headers": {}}, "invalid_request"),
        ({**URL, "args": []}, "invalid_request"),
        ({"command": ""}, "invalid_request"),
        ({"command": 7}, "invalid_request"),
        ({"command": "a\0b"}, "invalid_request"),
        ({"command": "a", "args": "b"}, "invalid_request"),
        ({"url": "ftp://a.example.com/"}, "invalid_request"),
        ({"url": "https:///nohost"}, "invalid_request"),
        ({"url": "https://[bad"}, "invalid_request"),
        ({**COMMAND, "env": []}, "invalid_request"),
        ({**COMMAND, "env": {"A": SECRET}}, "invalid_request"),
        ({**COMMAND, "env": {"A": {"value": 1}}}, "invalid_request"),
        ({**COMMAND, "env": {"A": {"value": "***"}}}, "invalid_request"),
        ({**COMMAND, "env": {"A": {"keep": False}}}, "invalid_request"),
        ({**COMMAND, "env": {"A": {"keep": True}}}, "invalid_request"),
        ({**COMMAND, "env": {"A=B": {"value": SECRET}}}, "invalid_request"),
        ({**COMMAND, "env": {"A": {"secret": SECRET}}}, "unsupported_parameter"),
        ({**COMMAND, "env": {"A": {"value": "secret://slack"}}}, "unsupported_parameter"),
        ({**URL, "headers": {"A": {"secret": SECRET}}}, "unsupported_parameter"),
        ({**URL, "headers": {"A": {"value": SECRET + "\r\nB: c"}}}, "invalid_request"),
    ],
)
def test_a_definition_that_is_not_valid_is_400_and_nothing_is_stored(bot, audit, body, code):
    before = bot.path.read_bytes()
    status, served = bot.put(body)
    assert (status, _code(served)) == (400, code), served
    assert SECRET not in json.dumps(served)
    assert bot.path.read_bytes() == before
    assert [outcome for _, outcome, _ in audit.ours()] == ["error"]


def test_a_kept_header_never_follows_the_server_to_a_new_address(bot) -> None:
    bot.put({**URL, "headers": {"X-Key": {"value": SECRET}}})
    before = bot.path.read_bytes()
    keep = {"headers": {"X-Key": {"keep": True}}}
    status, served = bot.put({"url": "https://b.example.com/", **keep})
    assert (status, _code(served), served["error"]["param"]) == (400, "invalid_request", "headers")
    assert bot.path.read_bytes() == before
    assert bot.put({**URL, **keep})[0] == 200


@pytest.mark.parametrize("name", ["shared", "SHARED", "kirocrew-core", "kirocrew-new"])
def test_a_name_of_kiro_crews_own_servers_is_409(bot, name) -> None:
    status, served = bot.put(COMMAND, server=name)
    assert (status, _code(served)) == (409, "name_taken")
    assert bot.send("DELETE", ONE, server=name, revision=bot.revision())[0] == 404
    assert bot.file()["mcpServers"] == {}


@pytest.mark.parametrize("name", ["a b", ".a", "a..b", "a" * 129, "a@b"])
def test_a_name_a_rule_cannot_carry_is_400(bot, name) -> None:
    status, served = bot.put(COMMAND, server=name)
    assert (status, _code(served), served["error"]["param"]) == (400, "invalid_request", "server")


def test_an_oddly_named_server_already_in_the_file_can_still_be_removed(bot) -> None:
    bot.store(tools=[], mcpServers={"a b": COMMAND})
    status, served = bot.send("DELETE", ONE, server="a b", revision=bot.revision())
    assert status == 200, served
    assert bot.file()["mcpServers"] == {}


# ── the revision, and what cannot be done ────────────────────────────────────

EXISTING = {"tools": ["@tickets"], "mcpServers": {"tickets": COMMAND}}


def _write(bot: Bot, action: str, revision: str | None) -> tuple[int, Any]:
    """One add, change or removal of ``tickets`` against *revision*."""
    if action == "remove":
        return bot.send("DELETE", ONE, **({"revision": revision} if revision else {}))
    body = {**COMMAND, **({"revision": revision} if revision else {})}
    return bot.send("PUT", ONE, body)


@pytest.fixture(params=["add", "change", "remove"])
def action(request, bot) -> str:
    if request.param != "add":
        bot.store(**EXISTING)
    return request.param


def test_a_stale_revision_is_409_and_nothing_is_written(bot, action) -> None:
    old = bot.revision()
    bot.path.write_text(json.dumps({**bot.file(), "prompt": "new"}), encoding="utf-8")
    before = bot.path.read_bytes()
    status, served = _write(bot, action, old)
    assert (status, _code(served)) == (409, "stale_revision")
    assert bot.path.read_bytes() == before


def test_a_save_that_lands_after_the_route_read_is_still_409(bot, action, monkeypatch) -> None:
    """The revision is compared again under the file's lock."""
    real = bot_mcp._save

    async def late(*args):
        bot.path.write_text(json.dumps({**bot.file(), "prompt": "new"}), encoding="utf-8")
        return await real(*args)

    monkeypatch.setattr(bot_mcp, "_save", late)
    status, served = _write(bot, action, bot.revision())
    assert (status, _code(served)) == (409, "stale_revision")
    assert bot.file()["prompt"] == "new"


def test_a_missing_revision_is_400(bot, action) -> None:
    before = bot.path.read_bytes()
    status, served = _write(bot, action, None)
    assert (status, _code(served), served["error"]["param"]) == (
        400,
        "invalid_request",
        "revision",
    )
    assert bot.path.read_bytes() == before


def test_a_bot_no_one_has_is_404(bot, action) -> None:
    bot.slug = "nobody"
    status, served = _write(bot, action, "r")
    assert (status, _code(served)) == (404, "not_found")


def test_a_slug_two_bots_share_is_409_until_one_is_named(bot, action) -> None:
    revision = bot.revision()
    cfg = KiroCrewConfig.load()
    twin = ORDINARY.upper()
    cfg.agents[twin] = type(cfg.agents[ORDINARY])(kiro_agent="kirocrew")
    cfg.save()
    _invalidate_config_cache()
    if _slug(twin) != bot.slug:
        pytest.skip("these two names do not share a slug")
    status, served = _write(bot, action, revision)
    assert (status, _code(served)) == (409, "ambiguous_slug")


def test_a_bot_with_no_file_of_its_own_is_409(bot, action) -> None:
    revision = bot.revision()
    cfg = KiroCrewConfig.load()
    cfg.agents[ORDINARY].kiro_agent = "kirocrew"
    cfg.save()
    _invalidate_config_cache()
    before = bot.path.read_bytes()
    status, served = _write(bot, action, revision)
    assert (status, _code(served)) == (409, "bot_file_required")
    assert bot.path.read_bytes() == before


def test_a_write_that_cannot_be_recorded_is_not_made(bot, action, audit) -> None:
    revision, before = bot.revision(), bot.path.read_bytes()
    audit.fail_critical = True
    status, served = _write(bot, action, revision)
    assert (status, _code(served)) == (503, "audit_unavailable")
    assert (bot.path.read_bytes(), bot.reloads) == (before, [])


def test_a_write_the_disk_refuses_is_503_and_the_old_file_stays(
    bot, action, audit, monkeypatch
) -> None:
    from kiro_crew import mate_capabilities

    def full(*_a, **_k):
        raise OSError(f"no space for {SECRET}")

    revision, before = bot.revision(), bot.path.read_bytes()
    monkeypatch.setattr(mate_capabilities, "atomic_write", full)
    status, served = _write(bot, action, revision)
    assert (status, _code(served)) == (503, "capabilities_unavailable")
    assert SECRET not in json.dumps(served)
    assert (bot.path.read_bytes(), bot.reloads) == (before, [])
    assert [outcome for _, outcome, _ in audit.ours()] == ["requested", "error"]


def test_an_unreadable_record_of_revoked_approvals_is_503(bot, action, audit, monkeypatch) -> None:
    from kiro_crew import mate_capabilities
    from kiro_crew.mate_approval_revocations import RevocationsUnreadable

    def damaged(*_a, **_k):
        raise RevocationsUnreadable("revoked-approvals.json is unreadable")

    revision, before = bot.revision(), bot.path.read_bytes()
    monkeypatch.setattr(mate_capabilities, "atomic_write", damaged)
    status, served = _write(bot, action, revision)
    assert (status, _code(served)) == (503, "capabilities_unavailable")
    assert bot.path.read_bytes() == before
    assert [outcome for _, outcome, _ in audit.ours()] == ["requested", "error"]


def test_a_server_the_policy_refuses_is_not_stored_but_can_go(bot, action, monkeypatch) -> None:
    monkeypatch.setattr(bot_mcp, "_policy_refuses", lambda name: name == "tickets")
    before = bot.path.read_bytes()
    status, served = _write(bot, action, bot.revision())
    if action == "remove":
        assert status == 200, served
        return
    assert (status, _code(served)) == (403, "blocked_by_policy")
    assert bot.path.read_bytes() == before


@pytest.mark.parametrize(
    "rules,refused",
    [
        ({"mode": "deny", "deny": ["@tickets"]}, True),
        ({"mode": "deny", "deny": ["@tickets", "@tickets/delete"]}, True),
        ({"mode": "deny", "deny": ["@tickets/delete"]}, False),
        ({"mode": "deny", "deny": ["@other"]}, False),
        ({"mode": "allow", "allow": ["@other", "@other/read"]}, True),
        ({"mode": "allow", "allow": ["@tickets"]}, False),
        ({"mode": "allow", "allow": ["@tickets/read"]}, False),
    ],
    ids=lambda v: "-".join(v.get("allow", v.get("deny"))) if isinstance(v, dict) else str(v),
)
def test_a_server_is_refused_when_the_policy_allows_none_of_its_tools(
    monkeypatch, rules, refused
) -> None:
    from kiro_crew.platform import context
    from kiro_crew.platform.governance import parse_policy

    ceiling = parse_policy({"version": 1, "boot": {}, "mcp": rules})
    monkeypatch.setattr(context, "current_context", lambda: SimpleNamespace(governance=ceiling))
    assert bot_mcp._policy_refuses("tickets") is refused


def test_a_policy_that_cannot_be_read_refuses(monkeypatch) -> None:
    from kiro_crew.platform import governance

    def broken(*_a, **_k):
        raise ValueError("bad policy")

    monkeypatch.setattr(governance, "gate_decision", broken)
    assert bot_mcp._policy_refuses("tickets") is True


def test_with_no_policy_a_server_is_allowed() -> None:
    assert bot_mcp._policy_refuses("tickets") is False


# ── reads ────────────────────────────────────────────────────────────────────


def test_a_read_lists_only_what_the_bots_file_adds(bot) -> None:
    bot.store(tools=[], mcpServers={"shared": {"command": "z"}, "tickets": COMMAND})
    status, served = bot.send("GET")
    assert status == 200, served
    assert (served["object"], [row["name"] for row in served["data"]]) == ("list", ["tickets"])
    assert bot.send("GET", ONE)[1] == served["data"][0]


@pytest.mark.parametrize("method,path", [("GET", ONE), ("DELETE", ONE)])
def test_a_server_the_bot_does_not_have_is_404(bot, method, path) -> None:
    query = {"revision": bot.revision()} if method == "DELETE" else {}
    status, served = bot.send(method, path, **query)
    assert (status, _code(served)) == (404, "not_found")


def test_a_url_shows_neither_its_password_nor_its_query(bot) -> None:
    bot.store(
        tools=[], mcpServers={"tickets": {"url": f"https://u:{SECRET}@a.example.com/?k={SECRET}"}}
    )
    status, served = bot.send("GET", ONE)
    assert status == 200 and SECRET not in json.dumps(served)


def test_a_vault_reference_the_page_stored_reads_as_kept_in_the_vault(bot) -> None:
    entry = {**COMMAND, "env": {"A": "secret://tickets", "B": ""}}
    bot.store(tools=[], mcpServers={"tickets": entry})
    _, served = bot.send("GET", ONE)
    assert served["env"] == {
        "A": {"set": True, "stored_in": "vault"},
        "B": {"set": False, "stored_in": "agent_file"},
    }


def test_a_secret_in_a_plain_argument_is_not_recognized(bot) -> None:
    """The documented limit: put a secret in ``env``, never in ``args``."""
    bot.store(tools=[], mcpServers={"tickets": {"command": "t", "args": [SECRET]}})
    assert bot.send("GET", ONE)[1]["args"] == [SECRET]


def test_a_file_that_cannot_be_read_is_503_without_its_text(bot, caplog) -> None:
    bot.path.write_text('{"mcpServers": ' + SECRET, encoding="utf-8")
    status, served = bot.send("GET")
    assert status in (409, 503), served
    assert SECRET not in json.dumps(served) + caplog.text


@pytest.mark.parametrize(
    "extra,shown", [({"type": "http"}, "url"), ({}, "command")], ids=["remote", "command"]
)
def test_an_entry_with_a_command_and_a_url_reads_as_what_is_started(bot, extra, shown) -> None:
    entry = {**COMMAND, "url": "https://a.example.com/", **extra}
    bot.store(tools=[], mcpServers={"tickets": entry})
    status, served = bot.send("GET", ONE)
    assert (status, {"command", "url"} & set(served)) == (200, {shown})


@pytest.fixture
def app_server(bot, monkeypatch) -> str:
    """A server an enabled app brought, which the app has moved since the Bot got it."""
    from kiro_crew import agent
    from kiro_crew.apps import bridges

    name = "notes:main"
    live = {name: {"command": "/apps/v2/notes", "args": ["serve"]}}
    monkeypatch.setattr(agent, "_app_owned_mcp_keys", lambda: {name: True})
    monkeypatch.setattr(bridges, "registered_app_mcp_servers", lambda **_kw: live)
    bot.store(tools=[f"@{name}"], mcpServers={name: {"command": "/apps/v1/notes"}})
    return name


def test_an_apps_server_is_read_as_the_workers_start_it(bot, app_server) -> None:
    status, served = bot.send("GET", f"{BASE}/{app_server}")
    assert (status, served["command"], served["args"]) == (200, "/apps/v2/notes", ["serve"])


def test_an_apps_server_is_removed_here_but_not_changed(bot, app_server) -> None:
    one, before = f"{BASE}/{app_server}", bot.path.read_bytes()
    status, served = bot.send("PUT", one, {"revision": bot.revision(), **COMMAND})
    assert (status, _code(served)) == (409, "name_taken"), served
    assert bot.path.read_bytes() == before
    assert bot.send("DELETE", one, revision=bot.revision())[0] == 200
    assert app_server not in bot.path.read_text(encoding="utf-8")


def test_a_disabled_server_says_so_and_no_other_is_called_working(bot) -> None:
    off = {**COMMAND, "disabled": True}
    bot.store(tools=[], mcpServers={"tickets": off, "on": COMMAND})
    status, served = bot.send("GET")
    assert status == 200, served
    assert {row["name"]: row["status"] for row in served["data"]} == {
        "tickets": {"state": "disabled"},
        "on": {"state": "not_checked"},
    }


def test_a_registry_server_reads_with_no_launch_line(bot) -> None:
    bot.store(tools=[], mcpServers={"tickets": REGISTRY})
    status, served = bot.send("GET", ONE)
    assert (status, served["status"]) == (200, {"state": "not_checked"})
    assert not {"command", "args", "env", "url", "headers"} & set(served)


@pytest.mark.parametrize(
    "body", [COMMAND, {"url": "https://a.example.com/"}], ids=["command", "url"]
)
def test_a_registry_server_is_changed_into_the_one_that_was_sent(bot, body) -> None:
    """The stored entry is the one sent, with no approval saved for the registry one."""
    bot.store(**APPROVED, mcpServers={"tickets": REGISTRY, "other": {"command": "o"}})
    status, served = bot.put(body)
    assert status == 200, served
    stored = bot.file()["mcpServers"]["tickets"]
    assert "type" not in stored and body.items() <= stored.items()
    assert bot.file()["allowedTools"] == ["@other/read"]


def test_a_registry_server_is_removed_with_its_tools_rows(bot) -> None:
    bot.store(**APPROVED, mcpServers={"tickets": REGISTRY, "other": {"command": "o"}})
    status, served = bot.send("DELETE", ONE, revision=bot.revision())
    assert (status, served.get("deleted")) == (200, True), served
    assert "tickets" not in bot.path.read_text(encoding="utf-8")
    assert bot.file()["mcpServers"] == {"other": {"command": "o"}}


# ── a secret goes in and never comes out ─────────────────────────────────────


@pytest.mark.parametrize(
    "body,field",
    [({**COMMAND}, "env"), ({**URL}, "headers")],
    ids=["command", "url"],
)
def test_a_value_is_in_no_answer_log_audit_row_event_or_memory_line(
    bot, audit, monkeypatch, caplog, body, field
) -> None:
    """Written, kept, changed, failed and removed; everything said is searched."""
    from kiro_crew import change_card_catalog, mate_capabilities
    from kiro_crew.dashboard.handlers import change_cards

    caplog.set_level(logging.DEBUG)
    memory: list[Any] = []

    def record(route, info, edit, before, via):
        memory.append(change_card_catalog.describe_manual_change(route, info, edit, before))

    monkeypatch.setattr(change_cards, "_record_memory", record)
    said: list[Any] = [
        bot.put({**body, field: {"K": {"value": SECRET}}}),
        bot.send("GET"),
        bot.send("GET", ONE),
        bot.put({**body, field: {"K": {"keep": True}}}),
        bot.put({**body, field: {"K": {"value": SECRET + "-2"}}}),
        bot.put({**body, field: {"K": SECRET}}),
        bot.put({**body, SECRET: 1}),
        bot.send("PUT", ONE, {"revision": "old", **body, field: {"K": {"value": SECRET}}}),
    ]
    assert [status for status, _ in said] == [201, 200, 200, 200, 200, 400, 400, 409]
    assert SECRET + "-2" in bot.path.read_text(encoding="utf-8")  # it did go in
    real = mate_capabilities.atomic_write

    def full(*_a, **_k):
        raise OSError(f"cannot write {SECRET}")

    monkeypatch.setattr(mate_capabilities, "atomic_write", full)
    said.append(bot.put({**body, field: {"K": {"value": SECRET}}}))
    assert said[-1][0] == 503
    monkeypatch.setattr(mate_capabilities, "atomic_write", real)
    said.append(bot.send("DELETE", ONE, revision=bot.revision()))
    assert said[-1][0] == 200
    assert SECRET not in bot.path.read_text(encoding="utf-8")
    assert len(memory) == 4 and len(audit.rows) >= 8
    everything = json.dumps([said, memory, bot.state.frames, bot.state.refreshed])
    assert SECRET not in everything
    assert SECRET not in repr(audit.rows)
    assert SECRET not in caplog.text
