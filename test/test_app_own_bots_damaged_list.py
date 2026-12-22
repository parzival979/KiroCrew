"""A damaged list of what an App's owner took back never hides a take-back or undoes one.

A row that names no tool may stand for any of them. While one is there the App's own Bots
ask for every tool, nothing can be approved again, and the owner can still take the Bots'
part back: the names are stored and the row is written back as it was. A record that is no
list at all is never overwritten, and the press says that nothing was saved.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import pytest
from test_app_own_bots_unattended_consent import (  # noqa: F401 - the fixture is autouse
    _BACK,
    _OWNER,
    APP,
    BOTS,
    CHATS,
    _asks_nothing,
    _bot_turn,
    _install,
    _isolated_home,
    _post,
    _row,
    _unasked,
)

from kiro_crew.apps import manager, protected_app_state

APPROVED = {"approved": ["responses:write", CHATS, BOTS], "staged": [], "revoked": []}
#: Rows no version of the host writes, by how many are damaged.
BAD_ROWS: dict[str, list[Any]] = {
    "one": [{"secret-shaped": "do-not-log"}],
    "several": [7, None, "", ["fs_read"], {"secret-shaped": "do-not-log"}],
}
#: A record that cannot be read as a list of rows at all.
WHOLE = ["{ corrupt do-not-log", "[]", '{"revoked": "do-not-log"}', "{}", ""]


def _write(text: str) -> None:
    protected_app_state._write_revoked_text(APP, text)


def _text() -> str:
    text = protected_app_state._read_revoked_text(APP)
    assert text is not None
    return text


def _rows() -> list[Any]:
    return json.loads(_text())["revoked"]


def _take_back(monkeypatch: Any) -> tuple[int, dict[str, Any]]:
    return asyncio.run(_post(monkeypatch, {"ownBotsUnattendedRevoke": True}, _OWNER))


def _allow_again(monkeypatch: Any) -> tuple[int, dict[str, Any]]:
    body = {"grantsConsent": {"api": [], "events": [], "crewApi": [BOTS]}}
    return asyncio.run(_post(monkeypatch, body, _OWNER))


@pytest.mark.parametrize("bad", sorted(BAD_ROWS))
def test_a_damaged_row_never_stops_the_take_back(tmp_path, monkeypatch, bad) -> None:
    _install(tmp_path)
    _write(json.dumps({"revoked": ["old_tool", *BAD_ROWS[bad]]}))
    status, body = _take_back(monkeypatch)
    assert status == 200, body
    # Kept as they were, beside the names the press added.
    assert _rows() == sorted(["old_tool", BOTS]) + BAD_ROWS[bad]
    assert BOTS not in json.loads(protected_app_state.read_grants_text(APP) or "{}")["crewApi"]
    assert _unasked() == (True, False, False)


@pytest.mark.parametrize("bad", sorted(BAD_ROWS))
def test_the_bots_ask_while_a_row_is_damaged(tmp_path, monkeypatch, caplog, bad) -> None:
    """The row may name a tool the owner took back, approved though the set reads now."""
    _install(tmp_path)
    _asks_nothing(monkeypatch)
    approve, event = _bot_turn()
    assert asyncio.run(approve(event)) is True
    _write(json.dumps({"revoked": BAD_ROWS[bad]}))
    with caplog.at_level(logging.WARNING):
        # The running turn's next call, and a turn that starts now. The chats keep theirs.
        assert asyncio.run(approve(event)) is False
        assert _unasked() == (True, False, False)
    said = [r.getMessage() for r in caplog.records if "revoked agent tools" in r.getMessage()]
    assert said
    assert "do-not-log" not in caplog.text
    assert _row() == {**APPROVED, "unknown": True}
    assert _rows() == BAD_ROWS[bad]


@pytest.mark.parametrize("text", WHOLE)
def test_a_record_that_is_no_list_is_not_overwritten(tmp_path, monkeypatch, caplog, text) -> None:
    _install(tmp_path)
    _write(text)
    approved = protected_app_state.read_grants_text(APP)
    status, body = _take_back(monkeypatch)
    assert (status, body["code"]) == (500, "own_bots_not_saved")
    assert _text() == text
    assert protected_app_state.read_grants_text(APP) == approved
    # Not taken back, and still nothing of the Bots' runs unasked.
    assert _unasked() == (True, False, False)
    assert _row() == {**APPROVED, "unknown": True}
    assert "do-not-log" not in caplog.text


@pytest.mark.parametrize("bad", sorted(BAD_ROWS))
def test_a_take_back_beside_a_damaged_row_reads_back(tmp_path, monkeypatch, bad) -> None:
    """A second press, an off and on, and the mended record all agree on what was stored."""
    _install(tmp_path)
    _write(json.dumps({"revoked": BAD_ROWS[bad]}))
    assert _take_back(monkeypatch)[0] == 200
    stored = _text()
    assert _take_back(monkeypatch)[0] == 200
    assert manager.disable_app(APP).ok
    assert manager.enable_app(APP).ok
    assert _text() == stored
    assert _row() == {**_BACK, "revoked": [], "unknown": True}
    assert _unasked() == (True, False, False)
    # Mended by hand: exactly what the owner took back is listed.
    _write(json.dumps({"revoked": [row for row in _rows() if row not in BAD_ROWS[bad]]}))
    assert _row() == _BACK


@pytest.mark.parametrize("bad", [*sorted(BAD_ROWS), *WHOLE])
def test_nothing_is_approved_again_until_the_list_reads(tmp_path, monkeypatch, bad) -> None:
    _install(tmp_path)
    assert _take_back(monkeypatch)[0] == 200
    rows = BAD_ROWS.get(bad)
    _write(bad if rows is None else json.dumps({"revoked": [*_rows(), *rows]}))
    stored = _text()
    status, _ = _allow_again(monkeypatch)
    assert status == 400
    assert _text() == stored
    assert _unasked() == (True, False, False)

    _write(json.dumps({"revoked": [BOTS]}))
    assert _allow_again(monkeypatch)[0] == 200
    assert _row() == APPROVED
    assert _unasked() == (True, True, True)
    assert protected_app_state.read_revoked_agent_tools(APP) == frozenset()


@pytest.mark.parametrize("bad", sorted(BAD_ROWS))
def test_a_tool_is_not_turned_on_beside_a_damaged_row(tmp_path, bad) -> None:
    _install(tmp_path)
    _write(json.dumps({"revoked": ["old_tool", *BAD_ROWS[bad]]}))
    stored = _text()
    with pytest.raises(ValueError):
        protected_app_state.update_revoked_agent_tools(APP, remove=frozenset({"old_tool"}))
    assert _text() == stored
