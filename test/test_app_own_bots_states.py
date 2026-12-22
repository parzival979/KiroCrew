"""Every state of the owner's approval for an App's own Bots, in one table.

``test/fixtures/app_own_bots_states.json`` lists the App row of each: whether the records
could be read, whether the Bots' part was never approved, approved or taken back, and
whether an update since added a tool. This file pins that the gateway sends those rows and
what each press stores; ``website/src/test/ownBotsStates.test.tsx`` reads the same table and
pins what the page lists, which buttons work and what they send.

Two rules hold in every cell. Only a tool the owner had approved for the Bots, and took
back, is offered back. While a record cannot be read nothing is offered, and nothing changes.
An approval's audit row says "partial" exactly while the page still shows something waiting.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from test_app_own_bots_unattended_consent import (  # noqa: F401 - the fixture is autouse
    _OWNER,
    APP,
    BOTS,
    CHATS,
    _approved_before_the_range_existed,
    _install,
    _isolated_home,
    _post,
    _row,
    _source,
)

from kiro_crew.apps import (
    crew_api_grant,
    manager,
    permissions_waiting_note,
    protected_app_state,
)
from kiro_crew.apps.permissions_waiting_note import waiting_permissions

TABLE = json.loads(
    (Path(__file__).parent / "fixtures" / "app_own_bots_states.json").read_text(encoding="utf-8")
)
CASES = TABLE["cases"]
NEW_CHATS = CHATS.replace("fs_read", "fs_write")


def _id(case: dict[str, Any]) -> str:
    return f"{case['read']}-{case['bots_part']}-{case['new_tool']}"


def _reach(tmp_path: Path, case: dict[str, Any]) -> None:
    """Bring the App to *case* the way an owner does, with every record readable."""
    _install(tmp_path)
    if case["bots_part"] == "never":
        _approved_before_the_range_existed()
    elif case["bots_part"] == "taken_back":
        assert manager.revoke_own_bots_unattended(APP).ok
    if case["new_tool"] != "none":
        assert manager.update_app(_source(tmp_path, "2.0.0", chats=(CHATS, NEW_CHATS))).ok
    if case["new_tool"] == "chats_only":
        assert manager.enable_app(APP, grants_consent={"crewApi": [NEW_CHATS]}).ok


def _break(broken: pytest.MonkeyPatch, case: dict[str, Any]) -> None:
    def _unreadable(*_a: Any, **_kw: Any) -> Any:
        raise OSError("busy")

    if case["read"] == "approvals_unreadable":
        broken.setattr(protected_app_state, "read_grants_text", _unreadable)
    elif case["read"] == "taken_back_unreadable":
        broken.setattr(protected_app_state, "_read_revoked_rows", _unreadable)
    elif case["read"] == "taken_back_bad_row":
        _write_taken_back([*_taken_back(), _BAD_ROW])


#: A row of the revoked list that names no tool.
_BAD_ROW = {"tool": 7}


def _taken_back() -> list[Any]:
    path = protected_app_state._revoked_tools_path(APP)
    return json.loads(path.read_text(encoding="utf-8"))["revoked"] if path.exists() else []


def _write_taken_back(rows: list[Any]) -> None:
    protected_app_state._write_revoked_text(APP, json.dumps({"revoked": rows}))


def _mend(case: dict[str, Any]) -> None:
    """What the owner does by hand: take the damaged row out, and nothing else."""
    if case["read"] == "taken_back_bad_row":
        rows = _taken_back()
        assert _BAD_ROW in rows, "a press dropped the row it could not read"
        _write_taken_back([row for row in rows if row != _BAD_ROW])


_ALL_ENTRIES = permissions_waiting_note.waiting_entries


def _crew_api_only(*args: Any) -> dict[str, list[str]]:
    return {f: e for f, e in _ALL_ENTRIES(*args).items() if f == "crewApi"}


def test_the_table_has_every_combination() -> None:
    seen = {(c["read"], c["bots_part"], c["new_tool"]) for c in CASES}
    assert len(seen) == len(CASES) == 4 * 3 * 3


@pytest.mark.parametrize("case", CASES, ids=_id)
def test_the_row_offers_only_what_the_owner_had_approved(tmp_path, monkeypatch, case) -> None:
    _reach(tmp_path, case)
    with monkeypatch.context() as broken:
        _break(broken, case)
        row = _row()
        members = (manager.get_app(APP) or {})["membersGrant"]
        waiting = waiting_permissions(APP)
    assert row == case["row"]
    # The app list, the bell note and the audit row agree with the page, unread records too.
    shown = {"crewApi": sorted(row["staged"]), "members": ["ownBots"] * members["staged"]}
    assert waiting == {family: entries for family, entries in shown.items() if entries}
    assert set(row["revoked"]) <= ({BOTS} if case["bots_part"] == "taken_back" else set())
    if "unknown" in row:
        assert (row["staged"], row["revoked"]) == ([], [])


@pytest.mark.parametrize("press", ["approve_waiting", "allow_again", "take_back"])
@pytest.mark.parametrize("case", CASES, ids=_id)
def test_a_press_stores_what_it_showed_and_nothing_else(tmp_path, monkeypatch, case, press) -> None:
    _reach(tmp_path, case)
    before = _row()
    audited: list[str] = []

    def _log(**row: Any) -> None:
        if row.get("operation") == "grants_approved":
            audited.append(row["outcome"])

    monkeypatch.setattr(manager, "sel", lambda: SimpleNamespace(log_api_access=_log))
    with monkeypatch.context() as broken:
        _break(broken, case)
        shown = _row()
        entries = shown["staged"] if press == "approve_waiting" else shown["revoked"]
        if press == "take_back":
            body: dict[str, Any] = {"ownBotsUnattendedRevoke": True}
        else:
            # Where nothing is offered, what a page loaded earlier could still send.
            sent = entries or before["staged"] or [BOTS]
            body = {"grantsConsent": {"crewApi": sent}}
        status, _ = asyncio.run(_post(broken, body, _OWNER))
    _mend(case)
    after = _row()
    expected = case["audit"].get(press)
    assert audited == ([] if expected is None else [expected])
    if audited:
        assert audited == ["partial" if after["staged"] else "success"]
        assert bool(waiting_permissions(APP)) is bool(after["staged"])

    if case["read"] == "taken_back_bad_row" and press == "take_back":
        # A row that cannot be read never stops the owner from taking the part back.
        own = {e for e in before["approved"] if crew_api_grant.names_own_bots([e])}
        assert status == 200
        assert after["approved"] == [e for e in before["approved"] if e not in own]
        assert set(after["revoked"]) == {*before["revoked"], *own}
        assert after["staged"] == before["staged"]
    elif "unknown" in shown:
        if press != "take_back":
            # Refused, unless it only repeats what is approved already.
            assert status == (400 if expected is None else 200)
        else:
            # Done only where the approvals could be read and held nothing for the Bots.
            nothing = case["read"] == "taken_back_unreadable" and case["bots_part"] != "approved"
            assert status == (200 if nothing else 500)
        assert after == before
    elif press == "take_back":
        own = {e for e in before["approved"] if crew_api_grant.names_own_bots([e])}
        assert status == 200
        assert after["approved"] == [e for e in before["approved"] if e not in own]
        assert set(after["revoked"]) == {*before["revoked"], *own}
        assert after["staged"] == before["staged"]
    else:
        assert status == 200
        assert set(after["approved"]) == {*before["approved"], *sent}
        assert after["staged"] == [e for e in before["staged"] if e not in sent]
        assert after["revoked"] == [e for e in before["revoked"] if e not in sent]


@pytest.mark.parametrize(
    "read", ["approvals_unreadable", "taken_back_unreadable", "taken_back_bad_row"]
)
def test_a_failed_read_neither_rings_nor_removes_the_bell_note(tmp_path, monkeypatch, read) -> None:
    case = {"read": read, "bots_part": "taken_back", "new_tool": "waiting"}
    _reach(tmp_path, case)
    pushed: list[Any] = []
    removed: list[str] = []

    async def _dismiss(*, source: str, key: str) -> tuple[bool, bool]:
        removed.append(key)
        return True, True

    note = {"source": "system", "key": permissions_waiting_note._key(APP)}
    state = SimpleNamespace(
        _notification_log=[note],
        notification_bus=SimpleNamespace(push=pushed.append),
        dismiss_notification=_dismiss,
    )
    # Alone, so nothing else waits while the record is unread.
    monkeypatch.setattr(permissions_waiting_note, "waiting_entries", _crew_api_only)
    with monkeypatch.context() as broken:
        _break(broken, case)
        before = asyncio.run(permissions_waiting_note.snapshot(APP))
        assert waiting_permissions(APP) == {}
        assert asyncio.run(permissions_waiting_note.publish(state, APP)) is False
    assert (before, removed) == (None, [])
    _mend(case)
    # Readable again: what waited all along is not a new request.
    assert waiting_permissions(APP) == {"crewApi": sorted(_row()["staged"])} != {"crewApi": []}
    assert asyncio.run(permissions_waiting_note.publish(state, APP, before)) is False
    assert (pushed, removed) == ([], [])
    # Off, the App has nothing to approve, so a failed read keeps no note.
    assert manager.disable_app(APP).ok
    with monkeypatch.context() as broken:
        _break(broken, case)
        assert asyncio.run(permissions_waiting_note.publish(state, APP)) is False
    assert removed == [note["key"]]
