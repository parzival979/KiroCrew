"""The owner approves an App's unattended tools for its own Bots' work apart.

An approval stored before that range existed names the App's own chats alone. It keeps
covering them, and a turn the App runs on its own Bot (``ctx.members.run``) asks as
before until the owner approves the new entries through the App page's one approval
(``enable_app(grants_consent=)``). The real approved set, grant record and enable are used.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from kiro_crew import member_records
from kiro_crew.apps import app_member_unattended as mu
from kiro_crew.apps import crew_api_grant, host_exec_grants, manager, protected_app_state
from kiro_crew.apps.app_agent_tools import tool_approval
from kiro_crew.apps.manifest import AppManifest
from kiro_crew.apps.point_grants import grant_source
from kiro_crew.apps.update_consent import refusing_permission_widening
from kiro_crew.config.resolution import reset_degraded_observations
from kiro_crew.dashboard import crew_api_unattended as cu
from kiro_crew.dashboard import local_authorization as la
from kiro_crew.dashboard import local_authorization_installed as installed

APP = "own-bots-app"
CHATS = "turns.unattended:fs_read"
BOTS = "turns.unattended.bots:fs_read"


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, _floor_monkeypatch, sel_private_root):
    _floor_monkeypatch.setenv("KIROCREW_HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    (tmp_path / "home" / "config.json").write_text("{}", encoding="utf-8")
    # The approved set is the gateway's; an agent's shell marks itself as sandboxed.
    _floor_monkeypatch.delenv(member_records._IN_SANDBOX_MARKER, raising=False)
    reset_degraded_observations()
    from kiro_crew.apps import execution

    _floor_monkeypatch.setattr(execution, "third_party_execution_allowed", lambda: True)
    _floor_monkeypatch.setattr(host_exec_grants, "host_exec_granted", lambda _name: True)
    _floor_monkeypatch.setattr(cu, "_preview_on", lambda: True)
    yield
    reset_degraded_observations()


def _source(
    tmp_path: Path,
    version: str = "1.0.0",
    *,
    members: bool = True,
    scopes: tuple[str, ...] = ("responses:write",),
    chats: tuple[str, ...] = (CHATS,),
) -> Path:
    src = tmp_path / version / APP
    src.mkdir(parents=True)
    permissions = {"crewApi": [*scopes, *chats], "members": members}
    manifest = {
        "name": APP,
        "version": version,
        "displayName": "Own Bots",
        "description": "Runs its own Bots",
        "author": "tester",
        "permissions": permissions,
    }
    (src / "app.json").write_text(json.dumps(manifest), encoding="utf-8")
    return src


def _install(tmp_path: Path, **source: Any) -> None:
    _install_from(_source(tmp_path, **source))


def _install_from(source: Path) -> None:
    done = manager.install_app(source)
    assert done.ok, done.error
    assert manager.enable_app(APP).ok


def _approved_before_the_range_existed() -> None:
    """Store the approval as a host that knew only the chats' entries stored it."""
    text = protected_app_state.read_grants_text(APP)
    assert text is not None
    grants = json.loads(text)
    assert BOTS in grants["crewApi"]
    grants["crewApi"].remove(BOTS)
    protected_app_state.write_grants_text(APP, json.dumps(grants))


def _row() -> dict[str, Any]:
    row = manager.get_app(APP)
    assert row is not None
    return row["crewApiGrant"]


def _unasked() -> tuple[bool, bool, bool]:
    """Whether fs_read runs unasked in the App's own chats, in its Bot's turn, and
    whether that Bot's turn has a rung (and so a gate that refuses what it cannot check)."""
    event = SimpleNamespace(mcp_identity_trusted=True, tool_name="fs_read", mcp_server_name="")
    grant_id = crew_api_grant.installed_grant_id(APP)
    assert grant_id is not None
    rung: Any = asyncio.run(mu.for_turn(APP, session_key="k", agent="scout", hooks=object()))
    return (
        cu.listed_call(grant_id, event) is not None,
        cu.listed_call(grant_id, event, own_bots=True) is not None,
        rung is not None,
    )


def test_an_install_approves_both_ranges_its_prompt_showed(tmp_path) -> None:
    _install(tmp_path)
    assert _row() == {"approved": ["responses:write", CHATS, BOTS], "staged": [], "revoked": []}
    assert _unasked() == (True, True, True)


def test_an_old_approval_keeps_the_chats_and_asks_for_the_bots(tmp_path) -> None:
    _install(tmp_path)
    _approved_before_the_range_existed()
    # A gateway start after the upgrade writes the record again; nothing is lost.
    crew_api_grant.after_record_write(APP, True)
    assert _row() == {"approved": ["responses:write", CHATS], "staged": [BOTS], "revoked": []}
    assert _unasked() == (True, False, False)
    # Turning the App on again is not an approval of what waits.
    assert manager.enable_app(APP).ok
    assert _unasked() == (True, False, False)

    done = manager.enable_app(APP, grants_consent={"crewApi": [BOTS]})
    assert done.ok, done.error
    assert _row()["staged"] == []
    assert _unasked() == (True, True, True)

    grant_id = crew_api_grant.installed_grant_id(APP)
    assert grant_id is not None
    la.gateway_local_authorization().revoke_grant(grant_id, caller="owner")
    event = SimpleNamespace(mcp_identity_trusted=True, tool_name="fs_read", mcp_server_name="")
    assert cu.listed_call(grant_id, event) is None
    assert cu.listed_call(grant_id, event, own_bots=True) is None


def test_what_waits_for_the_bots_does_not_stop_an_automatic_update(tmp_path) -> None:
    _install(tmp_path)
    _approved_before_the_range_existed()
    with refusing_permission_widening():
        done = manager.update_app(_source(tmp_path, "2.0.0"))
    assert done.ok, done.error
    assert "it needs your OK for a new permission" in done.message
    assert "this version requests" not in done.message
    # The update keeps the old approval and approves nothing new.
    assert _row() == {"approved": ["responses:write", CHATS], "staged": [BOTS], "revoked": []}
    assert _unasked() == (True, False, False)


def test_an_app_that_lists_only_tools_runs_them_in_its_bots_turns(tmp_path) -> None:
    _install(tmp_path, scopes=())
    assert _row() == {"approved": [CHATS, BOTS], "staged": [], "revoked": []}
    assert _unasked()[1:] == (True, True)
    (grant,) = la.gateway_local_authorization().grants()
    assert (grant["scopes"], grant["entitlements"]) == ([], ["turns.unattended"])

    # Its token opens nothing a scope guards.
    issued = installed.access_token(la.gateway_local_authorization(), APP, "http://127.0.0.1")
    credential = la.gateway_local_authorization().verify(issued["access_token"])
    assert credential is not None and credential.scopes == frozenset()

    # A later write of the App's record keeps the grant; losing the Bots' part ends it.
    crew_api_grant.after_record_write(APP, True)
    assert _unasked()[1:] == (True, True)
    _approved_before_the_range_existed()
    crew_api_grant.after_record_write(APP, True)
    assert crew_api_grant.installed_grant_id(APP) is None


def test_a_waiting_bots_part_gets_its_grant_with_the_owners_approval(tmp_path) -> None:
    done = manager.install_app(_source(tmp_path, scopes=()))
    assert done.ok, done.error
    _approved_before_the_range_existed()
    assert manager.enable_app(APP).ok
    # The chats' part alone needs no grant: with no scope the App starts no chat.
    assert crew_api_grant.installed_grant_id(APP) is None

    done = manager.enable_app(APP, grants_consent={"crewApi": [BOTS]})
    assert done.ok, done.error
    assert _unasked()[1:] == (True, True)


def test_a_scope_taken_away_leaves_the_bots_part_its_grant(tmp_path) -> None:
    _install(tmp_path)
    grant_id = crew_api_grant.installed_grant_id(APP)
    installed.narrow(la.gateway_local_authorization(), APP, [CHATS, BOTS], caller="app_lifecycle")
    (grant,) = la.gateway_local_authorization().grants()
    assert (grant["grant_id"], grant["scopes"]) == (grant_id, [])
    installed.narrow(la.gateway_local_authorization(), APP, [CHATS], caller="app_lifecycle")
    assert la.gateway_local_authorization().grants() == []


def test_only_an_app_with_bots_of_its_own_is_asked_about_them() -> None:
    def declared(**permissions: Any) -> list[str]:
        manifest = AppManifest.from_dict(
            {"name": APP, "version": "1.0.0", "permissions": permissions}
        )
        return crew_api_grant.crew_api_grant_entries(manifest.permissions)["crewApi"]

    assert declared(crewApi=[CHATS]) == [CHATS]
    assert declared(crewApi=[CHATS], members=True) == [CHATS, BOTS]
    # A manifest cannot write the host's own entry.
    assert declared(crewApi=[BOTS], members=True) == []
    # The Bots' entry alone approves nothing: it only adds to the chats' approval.
    assert crew_api_grant.own_bot_tools([BOTS]) == ()


# -- The owner takes the Bots' part back ----------------------------------------

_BACK = {"approved": ["responses:write", CHATS], "staged": [], "revoked": [BOTS]}


def _bot_turn() -> tuple[Any, Any]:
    """A running turn of the App's own Bot: its approver, and one listed call of it."""

    class _Owner:
        async def __call__(self, _event: Any) -> bool:
            return False

    rung: Any = asyncio.run(mu.for_turn(APP, session_key="k", agent="scout", hooks=_Hooks()))
    assert rung is not None
    event = SimpleNamespace(
        request_id="1",
        tool_name="fs_read",
        tool_kind="read",
        title="fs_read",
        mcp_server_name="",
        mcp_identity_trusted=True,
        child_low_fidelity=False,
    )
    return rung.approver(_Owner()), event


class _Hooks:
    """No operator confirm pattern and no hook rule."""

    confirm_tools: tuple[str, ...] = ()


def _asks_nothing(monkeypatch: Any, confirm: Any = lambda *_a: False) -> None:
    from kiro_crew.dashboard import chat_runner

    monkeypatch.setattr(chat_runner, "_operator_confirms_call", confirm)
    monkeypatch.setattr(cu, "_policy_permits", lambda: True)


def test_a_running_bot_turn_asks_again_right_after_the_take_back(tmp_path, monkeypatch) -> None:
    _install(tmp_path)
    _asks_nothing(monkeypatch)
    approve, event = _bot_turn()
    assert asyncio.run(approve(event)) is True
    before = json.loads(protected_app_state.read_grants_text(APP) or "{}")

    assert manager.revoke_own_bots_unattended(APP).ok
    assert asyncio.run(approve(event)) is False
    # Only the Bots' part went: the App's chats keep theirs, and so does everything else.
    after = json.loads(protected_app_state.read_grants_text(APP) or "{}")
    assert after == {**before, "crewApi": ["responses:write", CHATS]}
    assert _unasked() == (True, False, False)
    assert _row() == _BACK


def test_a_take_back_during_the_config_check_leaves_that_call_to_the_owner(
    tmp_path, monkeypatch
) -> None:
    """The check runs in a thread, so the approval is read after it."""
    _install(tmp_path)

    def _confirm(*_a: Any) -> bool:
        assert manager.revoke_own_bots_unattended(APP).ok
        return False

    _asks_nothing(monkeypatch, _confirm)
    approve, event = _bot_turn()
    assert asyncio.run(approve(event)) is False


@pytest.mark.parametrize("way", ["install", "register"])
def test_a_first_record_after_a_lost_one_does_not_bring_it_back(tmp_path, way) -> None:
    """What was taken back outlives a record the folder lost, so the next install is not a yes to it."""
    source = _source(tmp_path)
    _install_from(source)
    assert manager.revoke_own_bots_unattended(APP).ok
    shutil.rmtree(manager.app_dir(APP))
    if way == "install":
        done = manager.install_app(source)
    else:
        manifest = json.loads((source / "app.json").read_text())
        done = manager.register_external_app(
            name=APP, version="1.0.0", display_name=APP, source="s", manifest_data=manifest
        )
    assert done.ok, done.error
    assert _row() == _BACK


def test_only_the_owner_brings_it_back(tmp_path) -> None:
    from kiro_crew.apps import permissions_waiting_note

    _install(tmp_path)
    assert manager.revoke_own_bots_unattended(APP).ok
    # A restart writes the record again; an off and on, and an update, approve nothing.
    crew_api_grant.after_record_write(APP, True)
    assert manager.disable_app(APP).ok
    assert manager.enable_app(APP).ok
    assert _row() == _BACK
    with refusing_permission_widening():
        done = manager.update_app(_source(tmp_path, "2.0.0"))
    assert done.ok, done.error
    # What the owner took back is an off switch, never a new permission.
    assert "permission" not in done.message
    assert permissions_waiting_note.waiting_permissions(APP) == {}
    assert _row() == _BACK
    assert _unasked() == (True, False, False)

    assert manager.enable_app(APP, grants_consent={"crewApi": [BOTS]}).ok
    assert _row() == {"approved": ["responses:write", CHATS, BOTS], "staged": [], "revoked": []}
    assert protected_app_state.read_revoked_agent_tools(APP) == frozenset()


def test_an_app_that_only_had_the_bots_part_loses_its_grant(tmp_path) -> None:
    _install(tmp_path, scopes=())
    assert manager.revoke_own_bots_unattended(APP).ok
    assert crew_api_grant.installed_grant_id(APP) is None
    assert manager.enable_app(APP, grants_consent={"crewApi": [BOTS]}).ok
    assert _unasked()[1:] == (True, True)


def _audited() -> list[str]:
    from kiro_crew.sel import sel

    sel().flush()
    return [
        str(row.get("operation"))
        for row in sel().recent(200)
        if row.get("operation") == "own_bots_unattended_revoked"
    ]


_CALLERS = {
    "owner": ({"user": "U_OWNER", "app": ""}, 200),
    "app_token": ({"user": "U_OWNER", "app": APP}, 403),
    "internal_secret": ({"internal_auth": True}, 403),
    "no_session": ({"app": ""}, 403),
}


async def _post(monkeypatch: Any, body: Any, caller: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    from aiohttp import web
    from aiohttp.test_utils import make_mocked_request

    from kiro_crew.apps import routes

    monkeypatch.setattr(type(make_mocked_request("POST", "/")), "can_read_body", True)
    app = web.Application()
    app["state"] = SimpleNamespace(owner_id="U_OWNER")
    request = make_mocked_request(
        "POST", f"/api/apps/{APP}/enable", app=app, match_info={"name": APP}
    )
    for key, value in caller.items():
        request[key] = value

    async def _json() -> Any:
        return body

    request.json = _json  # type: ignore[method-assign]
    answer = await routes.handle_enable_app(request)
    return answer.status, json.loads(answer.body)  # type: ignore[arg-type]


def test_a_tool_new_since_the_take_back_is_not_offered_back(tmp_path) -> None:
    """The owner never approved it, so it waits for the banner's ordinary approval."""
    new_chats, new_bots = CHATS.replace("fs_read", "fs_write"), BOTS.replace("fs_read", "fs_write")
    _install(tmp_path)
    assert manager.revoke_own_bots_unattended(APP).ok
    assert manager.update_app(_source(tmp_path, "2.0.0", chats=(CHATS, new_chats))).ok
    kept = ["responses:write", CHATS]
    waits = [new_chats, new_bots]
    assert _row() == {"approved": kept, "staged": waits, "revoked": [BOTS]}

    assert manager.enable_app(APP, grants_consent={"crewApi": _row()["revoked"]}).ok
    assert _row() == {"approved": [*kept, BOTS], "staged": waits, "revoked": []}

    # A request that names the Bots' entry alone stores it; it still waits.
    assert manager.enable_app(APP, grants_consent={"crewApi": [new_bots]}).ok
    assert _row() == {"approved": [*kept, BOTS], "staged": waits, "revoked": []}
    assert manager.enable_app(APP, grants_consent={"crewApi": waits}).ok
    assert _row()["staged"] == []


def test_nothing_is_offered_back_while_the_approval_cannot_be_read(tmp_path, monkeypatch) -> None:
    """Which tools the owner once approved is then unknown, and an update may have added one."""
    new_chats = CHATS.replace("fs_read", "fs_write")
    _install(tmp_path)
    assert manager.revoke_own_bots_unattended(APP).ok
    assert manager.update_app(_source(tmp_path, "2.0.0", chats=(CHATS, new_chats))).ok
    with monkeypatch.context() as broken:
        broken.setattr(protected_app_state, "read_grants_text", lambda *_a, **_kw: "{ corrupt")
        row = _row()
    assert (row["approved"], row["revoked"], row["unknown"]) == ([], [], True)
    assert row["staged"] == []
    assert _row()["revoked"] == [BOTS]


def test_a_new_tool_approved_for_the_chats_alone_is_not_offered_back(tmp_path) -> None:
    new_chats, new_bots = CHATS.replace("fs_read", "fs_write"), BOTS.replace("fs_read", "fs_write")
    _install(tmp_path)
    assert manager.revoke_own_bots_unattended(APP).ok
    assert manager.update_app(_source(tmp_path, "2.0.0", chats=(CHATS, new_chats))).ok
    assert manager.enable_app(APP, grants_consent={"crewApi": [new_chats]}).ok
    assert _row() == {
        "approved": ["responses:write", CHATS, new_chats],
        "staged": [new_bots],
        "revoked": [BOTS],
    }


@pytest.mark.parametrize("who", sorted(_CALLERS))
def test_only_a_dashboard_user_takes_it_back_and_it_is_audited(tmp_path, monkeypatch, who) -> None:
    _install(tmp_path)
    caller, expected = _CALLERS[who]
    status, body = asyncio.run(_post(monkeypatch, {"ownBotsUnattendedRevoke": True}, caller))
    if expected == 200:
        assert status == 200, body
        assert _row() == _BACK
        assert _audited() == ["own_bots_unattended_revoked"]
        return
    assert status in (401, 403), body
    assert _row()["revoked"] == []
    assert _audited() == []


@pytest.mark.parametrize("raw", [False, None, "true", 1, [BOTS]])
def test_a_malformed_take_back_changes_nothing(tmp_path, monkeypatch, raw) -> None:
    _install(tmp_path)
    caller = _CALLERS["owner"][0]
    status, body = asyncio.run(_post(monkeypatch, {"ownBotsUnattendedRevoke": raw}, caller))
    assert (status, body["code"]) == (400, "invalid_own_bots_revoke")
    assert _row()["revoked"] == []


def test_a_take_back_that_cannot_be_saved_says_so(tmp_path, monkeypatch) -> None:
    _install(tmp_path)

    def _full(*_a: Any, **_kw: Any) -> None:
        raise OSError("disk full")

    with monkeypatch.context() as broken:
        broken.setattr(protected_app_state, "write_grants_text", _full)
        status, body = asyncio.run(
            _post(monkeypatch, {"ownBotsUnattendedRevoke": True}, _CALLERS["owner"][0])
        )
    assert (status, body["code"]) == (500, "own_bots_not_saved")
    assert _row() == {"approved": ["responses:write", CHATS, BOTS], "staged": [], "revoked": []}
    assert protected_app_state.read_revoked_agent_tools(APP) == frozenset()
    assert _audited() == []


def test_a_take_back_that_cannot_read_the_set_says_so(tmp_path, monkeypatch) -> None:
    """The set may read again later, with the Bots' part still approved."""
    _install(tmp_path)

    def _busy(*_a: Any, **_kw: Any) -> None:
        raise OSError("busy")

    with monkeypatch.context() as broken:
        broken.setattr(protected_app_state, "read_grants_text", _busy)
        status, body = asyncio.run(
            _post(monkeypatch, {"ownBotsUnattendedRevoke": True}, _CALLERS["owner"][0])
        )
    assert (status, body["code"]) == (500, "own_bots_not_saved")
    assert _row()["approved"] == ["responses:write", CHATS, BOTS]
    assert _audited() == []
    # The same press works as soon as the set reads again.
    status, body = asyncio.run(
        _post(monkeypatch, {"ownBotsUnattendedRevoke": True}, _CALLERS["owner"][0])
    )
    assert status == 200, body
    assert _row() == _BACK
    assert _audited() == ["own_bots_unattended_revoked"]


@pytest.mark.parametrize("taken_back", [False, True])
def test_a_registration_on_the_loop_reads_no_take_back_itself(
    tmp_path, monkeypatch, taken_back
) -> None:
    """The store's self-managed path registers on the event loop with the list read before."""
    source = _source(tmp_path)
    _install_from(source)
    _approved_before_the_range_existed()
    if taken_back:
        protected_app_state.update_revoked_agent_tools(APP, add=frozenset({BOTS}))
    record = manager._read_installed(APP)
    assert record is not None
    manifest = AppManifest.from_dict(json.loads((source / "app.json").read_text()))
    permissions = grant_source(manifest)
    tools = tool_approval(APP, manifest, repository="").resolve()

    def _read(_name: str) -> None:
        pytest.fail("the revoked list was read again")

    monkeypatch.setattr(protected_app_state, "revoked_agent_tools_or_none", _read)
    held = manager._widening_entries(
        APP, manager._effective_approved_grants(APP, record), permissions, tools=tools
    )
    assert held["crewApi"] == ([] if taken_back else [BOTS])
    # A list its caller could not read offers nothing as new.
    unread = tool_approval(APP, manifest, repository="")
    monkeypatch.setattr(protected_app_state, "revoked_agent_tools_or_none", lambda _name: None)
    held = manager._widening_entries(
        APP, manager._effective_approved_grants(APP, record), permissions, tools=unread
    )
    assert held["crewApi"] == []


def test_a_trust_check_reads_no_grant_row(tmp_path, monkeypatch) -> None:
    """It can run on the event loop, where the rows' reads would hold up every request."""
    _install(tmp_path)

    def _row_built(*_a: Any) -> None:
        pytest.fail("a trust check built a grant row")

    monkeypatch.setattr(crew_api_grant, "crew_api_grant_row", _row_built)
    from kiro_crew.apps import execution

    assert execution._is_installed_source(APP, "https://example.test/o/r") is False
    record = manager.get_app(APP, grant_rows=False)
    assert record is not None
    assert record["name"] == APP and "crewApiGrant" not in record
    assert record["manifest"]["permissions"]["members"] is True


def _roster(**bots: tuple[str, str]) -> None:
    """The roster on disk: name -> (source, label)."""
    agents = {
        name: {
            "kiro_agent": name,
            "source": source,
            "display_name": label,
            "member_id": f"m-{name}",
        }
        for name, (source, label) in bots.items()
    }
    path = Path(os.environ["KIROCREW_HOME"]) / "config.json"
    path.write_text(json.dumps({"agents": agents}), encoding="utf-8")


def _detail(monkeypatch: Any, caller: dict[str, Any]) -> dict[str, Any]:
    """The App detail response *caller* gets; the names are never read on the loop."""
    from aiohttp import web
    from aiohttp.test_utils import make_mocked_request

    from kiro_crew.apps import app_members_sdk, routes

    app = web.Application()
    app["state"] = SimpleNamespace(owner_id="U_OWNER")
    load = app_members_sdk._load_roster

    async def _get() -> Any:
        loop_thread = threading.get_ident()

        def _off_loop() -> Any:
            assert threading.get_ident() != loop_thread, "the roster was read on the event loop"
            return load()

        with monkeypatch.context() as watched:
            watched.setattr(app_members_sdk, "_load_roster", _off_loop)
            request = make_mocked_request(
                "GET", f"/api/apps/{APP}", app=app, match_info={"name": APP}
            )
            for key, value in caller.items():
                request[key] = value
            return await routes.handle_get_app(request)

    answer = asyncio.run(_get())
    assert answer.status == 200
    return json.loads(answer.body)["crewApiGrant"]


_OWNER = _CALLERS["owner"][0]


def test_the_owner_reads_which_bots_the_app_made(tmp_path, monkeypatch) -> None:
    _install(tmp_path)
    assert _detail(monkeypatch, _OWNER)["ownBots"] == []
    _roster(
        scout=(APP, ""),
        mine=("kirocrew", "Mine"),
        other=("other-app", "Theirs"),
        writer=(APP, "Night Writer"),
    )
    assert _detail(monkeypatch, _OWNER)["ownBots"] == ["scout", "Night Writer"]
    # A Bot it makes later is covered with no new approval, and named.
    _roster(scout=(APP, ""), later=(APP, "Later"))
    assert _detail(monkeypatch, _OWNER)["ownBots"] == ["scout", "Later"]
    # Waiting for the owner, and taken back: named there too.
    _approved_before_the_range_existed()
    row = _detail(monkeypatch, _OWNER)
    assert (row["staged"], row["ownBots"]) == ([BOTS], ["scout", "Later"])


def test_a_roster_that_cannot_be_read_is_not_shown_as_no_bots(tmp_path, monkeypatch) -> None:
    _install(tmp_path)
    (Path(os.environ["KIROCREW_HOME"]) / "config.json").write_text("{", encoding="utf-8")
    assert _detail(monkeypatch, _OWNER)["ownBots"] is None
    # The page says to fix the file and restart: the fix alone is not enough.
    _roster(scout=(APP, ""))
    assert _detail(monkeypatch, _OWNER)["ownBots"] is None
    reset_degraded_observations()  # what a restart does
    assert _detail(monkeypatch, _OWNER)["ownBots"] == ["scout"]


#: What each approval button on the App's page sends to the enable route.
_APPROVALS = {
    "notice": {"api": ["/api/version"], "events": [], "crewApi": [BOTS]},
    "own_bots_card": {"api": [], "events": [], "crewApi": [BOTS]},
    "agent_tool_switch": {"api": [], "events": [], "agentTools": ["note@1"]},
    "recipe_watch_switch": {"api": [], "events": [], "browserRecipeWatch": ["watch@1"]},
}


@pytest.mark.parametrize("how", ["unreadable", "unparsable"])
@pytest.mark.parametrize("button", sorted(_APPROVALS))
def test_no_approval_replaces_a_set_that_cannot_be_read(tmp_path, monkeypatch, button, how) -> None:
    """The approval is added to the stored set, so one read as empty would drop the rest."""
    _install(tmp_path)
    assert manager.revoke_own_bots_unattended(APP).ok
    stored = protected_app_state.read_grants_text(APP)
    revoked = protected_app_state.read_revoked_agent_tools(APP)

    def _broken(*_a: Any, **_kw: Any) -> str:
        if how == "unreadable":
            raise OSError("busy")
        return "{ corrupt"

    with monkeypatch.context() as broken:
        broken.setattr(protected_app_state, "read_grants_text", _broken)
        status, body = asyncio.run(
            _post(monkeypatch, {"grantsConsent": _APPROVALS[button]}, _OWNER)
        )
    assert (status, body["code"]) == (400, "agent_tools_not_saved")
    assert protected_app_state.read_grants_text(APP) == stored
    assert protected_app_state.read_revoked_agent_tools(APP) == revoked


@pytest.mark.parametrize("damage", ["note@1", ["note@1", 7], None, {}])
@pytest.mark.parametrize("change", ["approve", "take_back"])
def test_a_damaged_sibling_is_not_dropped_by_another_change(
    tmp_path, monkeypatch, change, damage
) -> None:
    """Parsing drops the damaged value, so storing the parsed set would erase it."""
    _install(tmp_path)
    text = protected_app_state.read_grants_text(APP)
    assert text is not None
    damaged = json.dumps({**json.loads(text), "events": damage})
    protected_app_state.write_grants_text(APP, damaged)
    body = (
        {"grantsConsent": _APPROVALS["own_bots_card"]}
        if change == "approve"
        else {"ownBotsUnattendedRevoke": True}
    )
    status, _ = asyncio.run(_post(monkeypatch, body, _OWNER))
    assert status in (400, 500)
    assert protected_app_state.read_grants_text(APP) == damaged
    assert protected_app_state.read_revoked_agent_tools(APP) == frozenset()


def test_a_row_says_when_the_approval_could_not_be_read(tmp_path, monkeypatch) -> None:
    """After a failed take-back the page must not read "unknown" as "not approved"."""
    _install(tmp_path)
    assert "unknown" not in _row()

    def _busy(*_a: Any, **_kw: Any) -> None:
        raise OSError("busy")

    with monkeypatch.context() as broken:
        broken.setattr(protected_app_state, "read_grants_text", _busy)
        row = _row()
        assert (row["approved"], row["unknown"]) == ([], True)
        assert _detail(monkeypatch, _OWNER)["unknown"] is True
    assert "unknown" not in _row()


@pytest.mark.parametrize("who", sorted(_CALLERS))
def test_only_the_owner_reads_the_names(tmp_path, monkeypatch, who) -> None:
    _install(tmp_path)
    _roster(scout=(APP, ""))
    assert ("ownBots" in _detail(monkeypatch, _CALLERS[who][0])) is (who == "owner")


def test_an_app_with_no_bots_part_names_none(tmp_path) -> None:
    _install(tmp_path, members=False)
    row = manager.get_app(APP)
    assert row is not None
    assert not crew_api_grant.holds_own_bots(row)
