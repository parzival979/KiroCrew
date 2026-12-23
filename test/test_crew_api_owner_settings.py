"""The Owner routes of the gateway-wide settings: ``/v1/crew/owner/settings``.

``GET`` answers a closed list of settings with one ``version``; ``PATCH`` saves one or
more of them in one write, or none. These tests serve the routes the gateway registers
over a real ``config.json``: what each answer says of a setting, every refusal and that it
wrote nothing, which file wins, what a restart-only setting reports, that a harness change
moves no approval, sandbox or deny rule, who is refused before the body is read, and the
audit row of each change.
"""

from __future__ import annotations

import asyncio
import functools
import importlib.util
import json
import logging
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request
from guide_route_helpers import FakeState, _fake_auth
from test_shared_crew_teammate_owner_access import TEAMMATES, _publish

from kiro_crew.agent_sdk.backends import ACP_BACKEND_CODEX, apply_selectable_denials
from kiro_crew.config.loader import (
    KiroCrewConfig,
    PendingEditBlocksSave,
    _invalidate_config_cache,
    config_path,
)
from kiro_crew.config.loader_locations import config_local_path
from kiro_crew.config.schema import SCHEMA_REGISTRY, requires_restart
from kiro_crew.dashboard import crew_api_instance as instance
from kiro_crew.dashboard import crew_api_owner_settings as settings_api
from kiro_crew.dashboard import handlers, route_access
from kiro_crew.dashboard import routes as routes_pkg
from kiro_crew.dashboard.crew_api_scopes import CREDENTIAL_KEY, OWNER, ROUTES, refusal_for

PATH = "/v1/crew/owner/settings"
KEYS = [("GET", PATH), ("PATCH", PATH)]
#: Refused as a display name on Kiro Agent, a model Claude Code takes.
CLAUDE_ONLY_MODEL = "opus-4.8-1m"

SEED: dict[str, Any] = {
    "agent": {
        "acp_backend": "kas",
        "approval_mode": "interactive",
        "sandbox": "auto",
        "log_level": "INFO",
    },
    "dashboard": {"port": 5476},
}


@functools.cache
def _routes() -> dict[str, Any]:
    """The handlers the gateway registers on the path, by method."""
    app = web.Application()
    routes_pkg.register_all(app)
    return {
        route.method: route.handler
        for route in app.router.routes()
        if route.resource is not None
        and route.resource.canonical == PATH
        and route.method != "HEAD"
    }


class _Log:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def log_api_access(self, **kw: Any) -> None:
        self.rows.append(kw)

    def ours(self) -> list[tuple[str, dict[str, Any], str]]:
        return [
            (r["outcome"], json.loads(r["resources"]), r.get("error", ""))
            for r in self.rows
            if r.get("operation") == settings_api.UPDATE_OPERATION
        ]


@pytest.fixture(autouse=True)
def audit(_floor_monkeypatch) -> _Log:
    import kiro_crew.sel as sel_mod

    log = _Log()
    _floor_monkeypatch.setattr(sel_mod, "sel", lambda: log)
    _floor_monkeypatch.setattr(sel_mod, "sel_is_warm", lambda: True)
    return log


@pytest.fixture(autouse=True)
def config() -> Path:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(SEED), encoding="utf-8")
    _invalidate_config_cache()
    KiroCrewConfig.load()  # the first load adds the default Bot, a write of its own
    return path


@pytest.fixture
def run_logger_at() -> Iterator[Callable[[str], None]]:
    """Set the level the gateway's logger runs at; put back afterwards."""
    logger = logging.getLogger("kiro_crew")
    before = logger.level
    yield logger.setLevel
    logger.setLevel(before)


def _running_level() -> str:
    return logging.getLevelName(logging.getLogger("kiro_crew").level)


def _serve(go, prepare=None) -> Any:
    """Run *go* against the two routes and the dashboard's config PATCH."""

    async def main() -> Any:
        app = web.Application(middlewares=[_fake_auth])
        app["state"] = FakeState()
        for method, handler in _routes().items():
            app.router.add_route(method, PATH, handler)
        app.router.add_patch("/api/config/kirocrew", handlers.api_kirocrew_config_patch)
        if prepare is not None:
            prepare(app)
        async with TestClient(TestServer(app)) as client:
            return await go(client)

    return asyncio.run(main())


async def _call(client, method: str, body: Any = None, who: str = "owner") -> tuple[int, Any]:
    r = await client.request(method, PATH, json=body, headers={"X-Test-Auth": who})
    return r.status, await r.json()


async def _change(client, settings: dict[str, Any], version: str = "") -> tuple[int, Any]:
    if not version:
        version = (await _call(client, "GET"))[1]["version"]
    return await _call(client, "PATCH", {"version": version, "settings": settings})


def _patch(settings: dict[str, Any], prepare=None) -> tuple[int, Any]:
    return _serve(lambda client: _change(client, settings), prepare)


def _read() -> dict[str, Any]:
    status, body = _serve(lambda client: _call(client, "GET"))
    assert status == 200, body
    return body


def _on_disk() -> dict[str, Any]:
    return json.loads(config_path().read_text(encoding="utf-8"))


def _seeded(doc: dict[str, Any]) -> dict[str, Any]:
    """The sections of *doc* the seed wrote: the loader adds its own ``meta``."""
    return {name: doc.get(name) for name in SEED}


def _refused(answer: tuple[int, Any], status: int, code: str, param: str | None) -> dict[str, Any]:
    """*answer* is that refusal in the contract's shape, and nothing was written."""
    got, body = answer
    error = body["error"]
    assert (got, error["code"], error["param"]) == (status, code, param), body
    assert _seeded(_on_disk()) == SEED
    return error


# ── the read ─────────────────────────────────────────────────────────────────


def test_the_owner_reads_the_whole_list_and_nothing_else() -> None:
    body = _read()
    assert set(body) == {"version", "settings"}
    assert set(body["settings"]) == {
        "agent.model",
        "agent.fallback_model",
        "agent.acp_backend",
        "agent.max_subagents",
        "cron.max_workers",
        "agent.log_level",
        "timezone",
    }
    engine = body["settings"]["agent.acp_backend"]
    choices = engine.pop("choices")
    assert {"kas", "claude"} <= set(choices)
    assert engine == {
        "value": "kas",
        "saved": "kas",
        "default": next(e.default_value for e in SCHEMA_REGISTRY if e.path == "agent.acp_backend"),
        "source": "config",
        "writable": True,
        "takes_effect": "new_sessions",
        "restart_pending": False,
    }
    # Never written: the value is the default, and there is no saved one.
    workers = body["settings"]["cron.max_workers"]
    assert (workers["saved"], workers["source"]) == (None, "default")
    assert workers["value"] == workers["default"]


def test_each_setting_says_restart_exactly_when_the_schema_does() -> None:
    for key, takes_effect in settings_api.SETTINGS.items():
        assert (takes_effect == settings_api.RESTART) is requires_restart(key), key
    # Each one read once at start has a reader of what this process started with.
    assert set(settings_api._running()) == {k for k in settings_api.SETTINGS if requires_restart(k)}


def test_no_listed_setting_is_one_the_schema_marks_sensitive() -> None:
    listed = {e.path: e for e in SCHEMA_REGISTRY if e.path in settings_api.SETTINGS}
    assert set(listed) == set(settings_api.SETTINGS)
    assert not [path for path, entry in listed.items() if entry.sensitive]


# ── a change that is made ────────────────────────────────────────────────────


def test_one_change_is_saved_and_answered_with_a_new_version(audit) -> None:
    async def go(client):
        before = (await _call(client, "GET"))[1]
        return before, await _change(client, {"timezone": "Europe/Paris"}, before["version"])

    before, (status, after) = _serve(go)
    assert status == 200, after
    assert after["version"] != before["version"]
    assert after["settings"]["timezone"]["value"] == "Europe/Paris"
    assert after["settings"]["timezone"]["source"] == "config"
    assert _on_disk()["timezone"] == "Europe/Paris"
    row = {"field": "timezone", "before": "null", "after": "Europe/Paris"}
    assert audit.ours() == [("requested", row, ""), ("ok", row, "")]
    assert [r["critical"] for r in audit.rows[-2:]] == [True, False]
    assert audit.rows[-1]["caller"] == "local-app"


def test_a_change_reaches_the_running_gateway_before_the_answer(monkeypatch) -> None:
    from kiro_crew.config import live
    from kiro_crew.dashboard.handlers.updates_streams import apply_log_level_from_config

    logger = logging.getLogger("kiro_crew")
    monkeypatch.setattr(logger, "level", logging.INFO)

    async def go(client):
        await live.watch().start(initial=KiroCrewConfig.load())
        sub = live.subscribe("agent.log_level", callback=apply_log_level_from_config, name="t")
        try:
            answer = await _change(client, {"agent.log_level": "debug"})
            return answer, logger.level
        finally:
            sub.cancel()
            await live.watch().stop()

    try:
        (status, body), level = _serve(go)
    finally:
        logger.setLevel(logging.INFO)
    assert (status, level) == (200, logging.DEBUG), body
    assert _on_disk()["agent"]["log_level"] == "DEBUG"


@pytest.mark.parametrize("stored", [True, False])
def test_a_level_the_config_already_gives_still_reaches_a_logger_started_at_another(
    monkeypatch, stored
) -> None:
    # ``kirocrew -vv gateway`` runs at DEBUG whatever the config says.
    from kiro_crew.config import live
    from kiro_crew.dashboard.handlers.updates_streams import apply_log_level_from_config

    if not stored:
        agent = {k: v for k, v in SEED["agent"].items() if k != "log_level"}
        config_path().write_text(json.dumps({**SEED, "agent": agent}), encoding="utf-8")
        _invalidate_config_cache()
    level = KiroCrewConfig.load().agent.log_level
    logger = logging.getLogger("kiro_crew")
    monkeypatch.setattr(logger, "level", logging.DEBUG)

    async def go(client):
        await live.watch().start(initial=KiroCrewConfig.load())
        sub = live.subscribe("agent.log_level", callback=apply_log_level_from_config, name="t")
        try:
            other = await _change(client, {"agent.max_subagents": 4})
            untouched = logger.level
            return other, untouched, await _change(client, {"agent.log_level": level}), logger.level
        finally:
            sub.cancel()
            await live.watch().stop()

    (other, _), untouched, (status, body), after = _serve(go)
    assert (other, untouched) == (200, logging.DEBUG)
    assert (status, logging.getLevelName(after)) == (200, level), body


def _refuse_critical_rows(monkeypatch, audit) -> None:
    """The log started, and takes no critical row any more."""
    write = audit.log_api_access

    def refused(**kw: Any) -> None:
        if kw.get("critical"):
            raise OSError("read-only")
        write(**kw)

    monkeypatch.setattr(audit, "log_api_access", refused)


@pytest.mark.parametrize("writable", [True, False], ids=["audit-ok", "audit-down"])
@pytest.mark.parametrize("running", ["DEBUG", "same"], ids=["logger-differs", "logger-same"])
@pytest.mark.parametrize("sent", ["ERROR", "INFO"], ids=["disk-changes", "disk-same"])
def test_a_log_level_change_is_recorded_whatever_it_moves(
    monkeypatch, audit, run_logger_at, sent, running, writable
) -> None:
    running = sent if running == "same" else running
    run_logger_at(running)
    writes = _count_writes(monkeypatch)
    if not writable:
        _refuse_critical_rows(monkeypatch, audit)
    answer = _patch({"agent.log_level": sent})

    saves = sent != "INFO"
    if (saves or running != sent) and not writable:
        _refused(answer, 503, "audit_unavailable", None)
        assert (writes, _running_level()) == ([], running)
        assert audit.ours() == [("denied", {"field": ""}, "audit_unavailable")]
        return
    assert answer[0] == 200, answer
    assert (_on_disk()["agent"]["log_level"], _running_level()) == (sent, sent)
    assert len(writes) == saves
    # What is stored when the disk changes, else what the logger ran at.
    before = "INFO" if saves else running
    row = {"field": "agent.log_level", "before": before, "after": sent}
    moved = saves or running != sent
    assert audit.ours() == ([("requested", row, ""), ("ok", row, "")] if moved else [])


def test_a_level_only_the_logger_takes_is_recorded_around_the_move(
    monkeypatch, audit, run_logger_at
) -> None:
    from kiro_crew.dashboard.handlers import change_cards

    remembered: list[str] = []
    monkeypatch.setattr(
        change_cards, "_record_memory", lambda _r, _q, body, *_a: remembered.append(body["path"])
    )
    write = audit.log_api_access
    monkeypatch.setattr(
        audit, "log_api_access", lambda **kw: write(**kw, running_level=_running_level())
    )
    run_logger_at("DEBUG")
    status, body = _patch({"agent.log_level": "INFO", "timezone": "UTC"})
    assert status == 200, body
    rows = [r for r in audit.rows if r["operation"] == settings_api.UPDATE_OPERATION]
    levels = [
        (r["outcome"], r["critical"], r["running_level"])
        for r in rows
        if json.loads(r["resources"])["field"] == "agent.log_level"
    ]
    assert levels == [("requested", True, "DEBUG"), ("ok", False, "INFO")]
    assert [json.loads(r["resources"])["field"] for r in rows].count("timezone") == 2
    # Global memory keeps what was saved.
    assert remembered == ["timezone"]


def _count_writes(monkeypatch) -> list[Any]:
    from kiro_crew.config import loader

    writes: list[Any] = []
    real = loader.write_config_atomically

    def counted(path, data, **kw):
        writes.append(data)
        return real(path, data, **kw)

    monkeypatch.setattr(loader, "write_config_atomically", counted)
    return writes


def test_several_changes_are_one_write_and_two_rows_each(audit, monkeypatch) -> None:
    writes = _count_writes(monkeypatch)
    status, body = _patch({"agent.model": "auto", "cron.max_workers": 8, "agent.max_subagents": 0})
    assert status == 200, body
    assert len(writes) == 1
    disk = _on_disk()
    assert (disk["agent"]["model"], disk["agent"]["max_subagents"]) == ("auto", 0)
    assert disk["cron"]["max_workers"] == 8
    keys = ["agent.max_subagents", "agent.model", "cron.max_workers"]
    assert [(outcome, row["field"]) for outcome, row, _e in audit.ours()] == [
        *(("requested", key) for key in keys),
        *(("ok", key) for key in keys),
    ]


def test_the_same_value_is_answered_and_not_written_again(
    audit, monkeypatch, run_logger_at
) -> None:
    run_logger_at("INFO")
    writes = _count_writes(monkeypatch)
    status, body = _patch({"agent.log_level": "INFO"})
    assert status == 200, body
    assert (writes, audit.ours()) == ([], [])


def test_each_change_leaves_the_memory_line_the_dashboards_save_leaves(monkeypatch) -> None:
    from kiro_crew.dashboard.handlers import change_cards

    lines: list[Any] = []
    monkeypatch.setattr(change_cards, "_record_memory", lambda *a: lines.append(a))
    assert _patch({"agent.log_level": "ERROR"})[0] == 200
    assert lines == [
        (
            ("PATCH", "/api/config/kirocrew"),
            {},
            {"path": "agent.log_level", "value": "ERROR"},
            "INFO",
            "via the Crew API",
        )
    ]


def test_a_restart_setting_is_saved_and_said_to_wait(monkeypatch) -> None:
    from kiro_crew import executors

    monkeypatch.setattr(executors, "_MAX_CRON_WORKERS", 4)

    async def go(client):
        changed = await _change(client, {"cron.max_workers": 9})
        back = await _change(client, {"cron.max_workers": 4})
        return changed, back

    (status, changed), (back_status, back) = _serve(go)
    assert (status, back_status) == (200, 200), (changed, back)
    row = changed["settings"]["cron.max_workers"]
    assert (row["value"], row["takes_effect"], row["restart_pending"]) == (9, "restart", True)
    # Set back to what the process started with: nothing waits any more.
    assert back["settings"]["cron.max_workers"]["restart_pending"] is False
    assert executors.cron_pool_size() == 4


def test_a_harness_change_moves_no_approval_sandbox_or_deny_rule() -> None:
    from kiro_crew.config.loader_locations import denied_commands_path

    rules = denied_commands_path()
    rules.parent.mkdir(parents=True, exist_ok=True)
    rules.write_text('{"user_added": []}', encoding="utf-8")
    before = KiroCrewConfig.load().agent
    status, body = _patch({"agent.acp_backend": "claude"})
    assert status == 200, body
    disk = _seeded(_on_disk())
    assert disk == {**SEED, "agent": {**SEED["agent"], "acp_backend": "claude"}}
    _invalidate_config_cache()
    after = KiroCrewConfig.load().agent
    assert after.acp_backend == "claude"
    moved = {
        name
        for name in vars(before)
        if not name.startswith("_") and getattr(before, name) != getattr(after, name)
    }
    # The Bots' default harness follows the gateway's while the owner has chosen none.
    assert moved == {"acp_backend", "member_acp_backend"}
    assert rules.read_text(encoding="utf-8") == '{"user_added": []}'


def test_a_model_sent_with_a_harness_is_judged_on_that_harness() -> None:
    alone = _patch({"agent.fallback_model": CLAUDE_ONLY_MODEL})
    _refused(alone, 400, "invalid_request", "agent.fallback_model")
    status, body = _patch(
        {"agent.fallback_model": CLAUDE_ONLY_MODEL, "agent.acp_backend": "claude"}
    )
    assert status == 200, body
    # And the other way: a model the present harness takes and the new one does not.
    config_path().write_text(
        json.dumps({**SEED, "agent": {**SEED["agent"], "acp_backend": "claude"}}), "utf-8"
    )
    _invalidate_config_cache()
    status, body = _patch({"agent.fallback_model": CLAUDE_ONLY_MODEL, "agent.acp_backend": "kas"})
    assert (status, body["error"]["param"]) == (400, "agent.fallback_model")
    assert _on_disk()["agent"]["acp_backend"] == "claude"


# ── a change that is refused, and writes nothing ─────────────────────────────


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("agent.model", "claude opus"),
        ("agent.model", 42),
        ("agent.fallback_model", None),
        ("agent.acp_backend", "no-such-harness"),
        ("agent.acp_backend", ["claude"]),
        ("agent.max_subagents", 100000),
        ("agent.max_subagents", True),
        ("cron.max_workers", 0),
        ("cron.max_workers", 33),
        ("cron.max_workers", "8"),
        ("agent.log_level", "LOUD"),
        ("agent.log_level", 10),
        ("timezone", "Mars/Olympus"),
        ("timezone", None),
    ],
)
def test_one_bad_value_refuses_the_whole_change(audit, key, value) -> None:
    good = {"agent.model": "auto"} if key != "agent.model" else {"timezone": "UTC"}
    _refused(_patch({**good, key: value}), 400, "invalid_request", key)
    assert audit.ours() == [("denied", {"field": key}, "invalid_request")]


@pytest.mark.parametrize(
    ("base", "overlay", "cap"),
    [
        (32, {"subagent_auto_max": 4}, 4),
        (4, {"subagent_auto_max": 10}, 10),
        (6, {}, 6),
        (6, {"sandbox": "auto"}, 6),
        # Not a cap the loader takes as written: clamped, or the default.
        (20, {"subagent_auto_max": 1}, 3),
        (20, {"subagent_auto_max": "4"}, 4),
        (20, {"subagent_auto_max": None}, 32),
        (1, {}, 3),
        ("4", {}, 4),
        (None, {}, 32),
    ],
)
def test_the_sub_agent_cap_is_the_one_the_gateway_loads(base, overlay, cap) -> None:
    seed = {**SEED, "agent": {**SEED["agent"], "subagent_auto_max": base}}
    config_path().write_text(json.dumps(seed), encoding="utf-8")
    config_local_path().write_text(json.dumps({"agent": overlay}), encoding="utf-8")
    _invalidate_config_cache()
    assert KiroCrewConfig.load().agent.subagent_auto_max == cap

    status, body = _patch({"agent.max_subagents": cap + 1})
    assert (status, body.get("error", {}).get("param")) == (400, "agent.max_subagents"), body
    assert f"and {cap}" in body["error"]["message"]
    assert _seeded(_on_disk()) == seed
    status, body = _patch({"agent.max_subagents": cap})
    assert status == 200, body
    assert body["settings"]["agent.max_subagents"]["value"] == cap


@pytest.mark.parametrize(
    "key", ["agent.approval_mode", "dashboard.port", "agent", "auto_update", "no.such.key", ""]
)
def test_a_key_off_the_list_is_refused_the_same_whether_it_exists_or_not(audit, key) -> None:
    error = _refused(
        _patch({"timezone": "UTC", key: "sent-value"}), 400, "setting_not_available", key
    )
    assert error["message"] == f"{key!r} is not a setting this API serves"
    assert audit.ours() == [("denied", {"field": key}, "setting_not_available")]


@pytest.mark.parametrize(
    ("body", "param"),
    [
        ([1], None),
        ({"settings": {"timezone": "UTC"}}, "version"),
        ({"version": 3, "settings": {"timezone": "UTC"}}, "version"),
        ({"version": "x"}, "settings"),
        ({"version": "x", "settings": {}}, "settings"),
        ({"version": "x", "settings": ["timezone"]}, "settings"),
        ({"version": "x", "settings": {"timezone": "UTC"}, "force": True}, "force"),
        ({"version": "x", "settings": {"timezone": "U" * 20000}}, None),
    ],
)
def test_a_body_of_another_shape_is_400(body, param) -> None:
    answer = _serve(lambda client: _call(client, "PATCH", body))
    _refused(answer, 400, "invalid_request", param)


@pytest.mark.parametrize("content_type", ["application/json", "application/json; charset=no-such"])
def test_a_body_that_is_not_json_is_400(content_type) -> None:
    async def go(client):
        headers = {"X-Test-Auth": "owner", "Content-Type": content_type}
        r = await client.patch(PATH, data=b'{"version": ', headers=headers)
        return r.status, await r.json()

    _refused(_serve(go), 400, "invalid_request", None)


async def _dashboard_save(client, path: str, value: Any) -> None:
    r = await client.patch(
        "/api/config/kirocrew",
        json={"path": path, "value": value},
        headers={"X-Test-Auth": "owner"},
    )
    assert r.status == 200, await r.text()


@pytest.mark.parametrize(
    ("path", "value", "status"),
    [("timezone", "Asia/Tokyo", 409), ("dashboard.user_role_other", "architect", 200)],
)
def test_only_a_save_of_a_listed_setting_makes_the_version_stale(path, value, status) -> None:
    async def go(client):
        version = (await _call(client, "GET"))[1]["version"]
        await _dashboard_save(client, path, value)
        return await _change(client, {"agent.log_level": "ERROR"}, version)

    got, body = _serve(go)
    assert got == status, body
    if status == 409:
        assert (body["error"]["code"], body["error"]["param"]) == ("settings_changed", "version")
    assert _on_disk()["agent"]["log_level"] == ("INFO" if status == 409 else "ERROR")


def test_of_two_changes_with_one_version_one_is_saved() -> None:
    async def go(client):
        version = (await _call(client, "GET"))[1]["version"]
        return await asyncio.gather(
            _change(client, {"timezone": "Asia/Tokyo"}, version),
            _change(client, {"timezone": "Europe/Paris"}, version),
        )

    answers = _serve(go)
    assert sorted(status for status, _ in answers) == [200, 409]
    won = next(body for status, body in answers if status == 200)
    assert _on_disk()["timezone"] == won["settings"]["timezone"]["saved"]


def test_a_setting_the_local_file_sets_is_said_and_not_written() -> None:
    config_local_path().write_text(json.dumps({"timezone": "Asia/Tokyo"}), encoding="utf-8")
    _invalidate_config_cache()
    row = _read()["settings"]["timezone"]
    assert (row["value"], row["saved"]) == ("Asia/Tokyo", None)
    assert (row["source"], row["writable"]) == ("local_override", False)
    error = _refused(
        _patch({"agent.model": "auto", "timezone": "UTC"}), 409, "config_overlay_owned", "timezone"
    )
    assert "config.local.json" in error["message"]


def test_a_local_file_that_starts_to_set_it_after_the_check_is_seen_under_the_lock(
    monkeypatch,
) -> None:
    checked = settings_api._checked

    async def then_the_file_appears(request, settings):
        out = await checked(request, settings)
        config_local_path().write_text(json.dumps({"timezone": "Asia/Tokyo"}), encoding="utf-8")
        return out

    monkeypatch.setattr(settings_api, "_checked", then_the_file_appears)
    _refused(_patch({"timezone": "UTC"}), 409, "settings_changed", "version")


def test_a_harness_the_policy_does_not_allow_is_refused_as_policy(monkeypatch) -> None:
    apply_selectable_denials({"claude"})
    try:
        assert "claude" not in _read()["settings"]["agent.acp_backend"]["choices"]
        error = _refused(
            _patch({"agent.acp_backend": "claude"}), 403, "locked_by_policy", "agent.acp_backend"
        )
    finally:
        apply_selectable_denials(set())
    assert "policy" in error["message"]


def test_a_setting_this_build_fixes_is_refused_and_said_not_writable(monkeypatch) -> None:
    # No listed setting is one an LTS build fixes today, so the lock is a stand-in.
    from kiro_crew import edition_locks

    monkeypatch.setattr(edition_locks, "config_path_locked", lambda path: path == "timezone")
    assert _read()["settings"]["timezone"]["writable"] is False
    _refused(_patch({"timezone": "UTC"}), 403, "locked_by_policy", "timezone")


def test_a_harness_this_machines_sandbox_cannot_start_is_refused(monkeypatch) -> None:
    from kiro_crew import sandbox

    monkeypatch.setattr(sandbox, "credential_mask_applies", lambda _mode: False)
    _refused(
        _patch({"agent.acp_backend": ACP_BACKEND_CODEX}),
        409,
        "acp_backend_sandbox_refused",
        "agent.acp_backend",
    )


def test_a_save_over_an_outside_edit_the_owner_has_not_seen_is_refused(monkeypatch) -> None:
    from kiro_crew.config import loosening_provenance

    def pending(_leaf):
        raise PendingEditBlocksSave("config.json")

    monkeypatch.setattr(loosening_provenance, "refuse_save_if_pending", pending)
    _refused(_patch({"timezone": "UTC"}), 409, "file_pending_review", None)


def test_a_config_that_does_not_parse_is_500_and_left_as_it_is(audit) -> None:
    async def go(client):
        version = (await _call(client, "GET"))[1]["version"]
        config_path().write_text('{"agent": ', encoding="utf-8")
        return await _change(client, {"timezone": "UTC"}, version), await _call(client, "GET")

    for status, body in _serve(go):
        assert (status, body["error"]["code"]) == (500, "config_unreadable")
    assert config_path().read_text(encoding="utf-8") == '{"agent": '
    assert audit.ours() == [("denied", {"field": ""}, "config_unreadable")]


def test_a_file_that_breaks_after_the_save_is_not_said_to_be_unsaved(monkeypatch, audit) -> None:
    from kiro_crew.dashboard.handlers import core

    async def then_the_file_breaks():
        assert _on_disk()["timezone"] == "UTC"
        config_path().write_text('{"agent": ', encoding="utf-8")

    monkeypatch.setattr(core, "_hot_apply_after_write", then_the_file_breaks)
    status, body = _patch({"timezone": "UTC"})
    assert (status, body["error"]["code"]) == (500, "config_unreadable")
    assert "were saved" in body["error"]["message"]
    assert [outcome for outcome, _r, _e in audit.ours()] == ["requested", "ok"]


def test_a_write_that_fails_is_500_and_the_running_value_stays(monkeypatch) -> None:
    from kiro_crew.config import loader
    from kiro_crew.dashboard.handlers import core

    def full(*_a, **_kw):
        raise OSError("disk full")

    async def not_applied():
        raise AssertionError("a change that is not on disk must not be applied")

    monkeypatch.setattr(loader, "write_config_atomically", full)
    monkeypatch.setattr(core, "_hot_apply_after_write", not_applied)
    level = logging.getLogger("kiro_crew").level
    _refused(_patch({"agent.log_level": "ERROR"}), 500, "config_write_failed", None)
    assert logging.getLogger("kiro_crew").level == level


def test_a_section_that_is_not_an_object_is_500() -> None:
    config_path().write_text(json.dumps({**SEED, "cron": "often"}), encoding="utf-8")
    _invalidate_config_cache()
    _refused(_patch({"cron.max_workers": 8}), 500, "config_write_failed", None)


@pytest.mark.parametrize("method", ["GET", "PATCH"])
def test_nothing_is_served_while_the_audit_log_cannot_start(monkeypatch, method) -> None:
    import kiro_crew.sel as sel_mod

    def broken():
        raise OSError("no key")

    monkeypatch.setattr(sel_mod, "sel_is_warm", lambda: False)
    monkeypatch.setattr(sel_mod, "sel", broken)
    body = {"version": "x", "settings": {"timezone": "UTC"}} if method == "PATCH" else None
    answer = _serve(lambda client: _call(client, method, body))
    _refused(answer, 503, "audit_unavailable", None)


@pytest.mark.parametrize("failure", [OSError("read-only"), RuntimeError("short key")])
def test_a_change_the_running_audit_log_cannot_record_is_not_saved(
    monkeypatch, audit, failure
) -> None:
    from kiro_crew.dashboard.handlers import core

    write = audit.log_api_access

    def second_critical_row_fails(**kw: Any) -> None:
        if kw.get("critical") and any(r.get("critical") for r in audit.rows):
            raise failure
        write(**kw)

    async def not_applied():
        raise AssertionError("a change that is not saved must not be applied")

    monkeypatch.setattr(audit, "log_api_access", second_critical_row_fails)
    monkeypatch.setattr(core, "_hot_apply_after_write", not_applied)
    writes = _count_writes(monkeypatch)
    answer = _patch({"agent.log_level": "ERROR", "timezone": "UTC"})
    _refused(answer, 503, "audit_unavailable", None)
    assert writes == []
    assert "ok" not in [outcome for outcome, _r, _e in audit.ours()]


def test_a_setup_marker_that_fails_says_the_settings_were_saved(monkeypatch, audit) -> None:
    from kiro_crew.kiro_prerequisite import KiroPrerequisiteService

    class Service(KiroPrerequisiteService):
        def __init__(self) -> None:
            pass

        initial_setup_complete = False  # type: ignore[assignment]

        async def record_independent_backend_setup(self, backend: str) -> Any:
            assert backend == "claude"
            raise OSError("disk full")

    def prepare(app: web.Application) -> None:
        app["kiro_prerequisite_service"] = Service()

    status, body = _patch({"agent.acp_backend": "claude"}, prepare)
    assert (status, body["error"]["code"]) == (503, "setup_marker_write_failed")
    assert "were saved" in body["error"]["message"]
    assert _on_disk()["agent"]["acp_backend"] == "claude"
    assert [outcome for outcome, _r, _e in audit.ours()] == ["requested", "ok"]


# ── who is refused, before the body is read ──────────────────────────────────


def test_both_routes_are_owner_rows_with_a_label() -> None:
    assert set(_routes()) == {"GET", "PATCH"}
    for key in KEYS:
        assert ROUTES[key].api_tier == OWNER, key
        assert key in route_access.ROUTES, key


@pytest.mark.parametrize("who", ["app", "internal", "internal-app"])
def test_an_app_or_an_internal_caller_is_refused_on_both(who) -> None:
    for method, _path in KEYS:
        body = {"version": "x", "settings": {"timezone": "UTC"}} if method == "PATCH" else None
        answer = _serve(lambda client, m=method, b=body: _call(client, m, b, who=who))
        _refused(answer, 403, "owner_only", None)


def _refuse_direct(publish) -> None:
    for method, _path in KEYS:
        app = web.Application()
        state = FakeState()
        state.owner_id = "U_HOST_OWNER"  # type: ignore[attr-defined]
        app["state"] = state
        request = make_mocked_request(method, PATH, app=app)
        publish(request)
        response = asyncio.run(_routes()[method](request))
        _refused((response.status, json.loads(response.body)), 403, "owner_only", None)


@pytest.mark.parametrize("who", TEAMMATES)
def test_a_shared_crew_teammate_is_refused_on_both(monkeypatch, who) -> None:
    monkeypatch.setenv("KIROCREW_SHARED_CREW_PREVIEW", "1")
    _refuse_direct(lambda request: _publish(request, who))


@pytest.mark.parametrize(
    "caller",
    [
        # The owner's own credential for a program on another machine: it reaches only
        # the routes written out for it, and these two are not.
        "owner-remote:grant_1",
        # A token another issuer signed.
        "issuer:https://idp.example.com:client_1",
    ],
)
def test_a_credential_that_is_not_the_machine_owners_session_is_refused_on_both(caller) -> None:
    def publish(request: web.Request) -> None:
        request["user"] = request["app"] = caller
        request[CREDENTIAL_KEY] = SimpleNamespace(scopes=frozenset({"instance:manage"}))

    _refuse_direct(publish)


def test_no_scope_an_app_credential_can_hold_opens_either_route() -> None:
    every_scope = {s for row in ROUTES.values() for s in row.scopes if isinstance(s, str)}
    for key in KEYS:
        refusal = refusal_for(key, every_scope, ())
        assert refusal is not None and refusal.code == "owner_only", key


def test_the_remote_owner_credentials_own_list_leaves_both_routes_out() -> None:
    name = "kiro_crew.dashboard.crew_api_owner_remote"
    if importlib.util.find_spec(name) is None:
        pytest.skip("this build has no remote owner credential")
    remote = importlib.import_module(name)
    assert not remote.LISTED & set(KEYS)


def test_the_owner_is_told_of_the_routes_and_an_app_is_not() -> None:
    name = "gateway_settings"
    assert name in instance.FEATURES and name in instance.SERVED_FEATURES
    # ``OWNER_FEATURES`` are answered ``false`` to an app (test_crew_api_instance.py).
    assert name in instance.OWNER_FEATURES
