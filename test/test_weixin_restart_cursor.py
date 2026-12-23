"""A gateway restart resumes the WeChat sync instead of replaying it.

The ``getupdates`` cursor lived only in process memory, so the first poll of
every run sent an empty cursor, which restarts the sync and redelivers messages
the previous run already answered. The last non-empty cursor is now saved per
account under the data home, owner-only, and the next run's first poll sends it.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import threading
from types import SimpleNamespace
from typing import Any

import pytest

from kiro_crew.weixin import client as client_mod
from kiro_crew.weixin import gateway as gw
from kiro_crew.weixin.client import ITEM_TEXT
from kiro_crew.weixin.transport import WeixinTransport
from kiro_crew.weixin.transport_dispatch import WeixinDispatcher


class _ILink:
    """A stand-in iLink client: an empty cursor redelivers message 9001, a known one has nothing new."""

    def __init__(self, **_: Any) -> None:
        self.sent: list[str] = []
        self.polled = asyncio.Event()
        self._handler_tasks: set[asyncio.Task[None]] = set()
        self._poll_task: asyncio.Task[None] | None = None

    async def connect(self) -> None:
        return None

    async def get_updates(self, buf: str) -> dict:
        self.sent.append(buf)
        if len(self.sent) >= 3:
            self.polled.set()
        await asyncio.sleep(0.01)
        if buf:
            return {"ret": 0, "msgs": [], "get_updates_buf": buf}
        msg = {
            "from_user_id": "userA",
            "message_id": 9001,
            "item_list": [{"type": ITEM_TEXT, "text_item": {"text": "rename report.txt"}}],
        }
        return {"ret": 0, "msgs": [msg], "get_updates_buf": "c1"}

    async def close(self) -> None:
        task, self._poll_task = self._poll_task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def _life(home: str, monkeypatch: pytest.MonkeyPatch) -> tuple[list[str], list[str]]:
    """One gateway life through ``maybe_start_weixin``: (cursors sent, turns run)."""
    turns: list[str] = []

    async def handle_message(self: Any, msg: Any) -> None:
        turns.append(msg.text)

    monkeypatch.setattr(WeixinDispatcher, "handle_message", handle_message)
    monkeypatch.setattr(gw, "WeixinClient", _ILink)
    monkeypatch.setattr(gw, "_resolve_proxy", lambda: None)
    orch = SimpleNamespace(
        _weixin_enabled=True,
        _weixin_token="tok",
        _weixin_account_id="acct1",
        _weixin_home=home,
        _weixin_allowed_user_ids=["userA"],
        _approval_mode="auto",
        _cfg=SimpleNamespace(agent=SimpleNamespace(approval_mode="auto")),
        sessions=object(),
        ctx_builder=object(),
        dashboard_state=None,
    )

    async def run() -> list[str]:
        client = await gw.maybe_start_weixin(orch)
        assert client is not None, "the channel must have started"
        await asyncio.wait_for(client.polled.wait(), 10)
        await client.close()
        return client.sent

    sent = asyncio.run(run())
    return sent, turns


def test_a_restart_resumes_from_the_saved_cursor_and_does_not_replay(tmp_path, monkeypatch) -> None:
    sent1, turns1 = _life(str(tmp_path), monkeypatch)
    assert sent1[:2] == ["", "c1"]
    assert turns1 == ["rename report.txt"]

    sent2, turns2 = _life(str(tmp_path), monkeypatch)
    assert sent2[0] == "c1"
    assert turns2 == []


def test_the_cursor_file_is_owner_only_and_inside_the_data_home(tmp_path) -> None:
    store = client_mod.SyncCursorStore(str(tmp_path))
    # Building the store touches no disk; the first save creates the folder.
    assert not (tmp_path / "weixin").exists()
    assert store.load("acct1") == ""
    assert store.save("acct1", "c9") is True
    (path,) = tmp_path.rglob("acct1.sync.json")
    assert path.parent == tmp_path / "weixin" / "accounts"
    assert json.loads(path.read_text(encoding="utf-8")) == {"get_updates_buf": "c9"}
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


@pytest.mark.parametrize("content", ["not json", "[1]", '{"get_updates_buf": 5}'])
def test_an_unreadable_cursor_file_starts_from_an_empty_cursor(tmp_path, content) -> None:
    store = client_mod.SyncCursorStore(str(tmp_path))
    (tmp_path / "weixin" / "accounts").mkdir(parents=True)
    (tmp_path / "weixin" / "accounts" / "acct1.sync.json").write_text(content, encoding="utf-8")
    assert store.load("acct1") == ""


def test_a_failed_save_is_retried_on_the_next_poll_with_the_same_cursor(
    tmp_path, monkeypatch
) -> None:
    real_write = client_mod.atomic_write
    calls: list[str] = []

    def full_once(*a: Any, **k: Any) -> None:
        calls.append("write")
        if len(calls) == 1:
            raise OSError("disk full")
        real_write(*a, **k)

    monkeypatch.setattr(client_mod, "atomic_write", full_once)
    sent, turns = _life(str(tmp_path), monkeypatch)
    assert sent[:3] == ["", "c1", "c1"]
    assert turns == ["rename report.txt"]
    # The second poll returned the same cursor; the write is retried anyway.
    assert len(calls) == 2
    assert client_mod.SyncCursorStore(str(tmp_path)).load("acct1") == "c1"


def test_the_cursor_is_saved_only_after_the_batch_reached_dispatch(tmp_path, monkeypatch) -> None:
    events: list[str] = []
    real_receive = WeixinTransport.receive
    real_save = client_mod.SyncCursorStore.save

    async def receive(self: Any, raw: Any, **kw: Any) -> None:
        events.append("receive")
        await real_receive(self, raw, **kw)

    def save(self: Any, account_id: str, cursor: str) -> bool:
        events.append(f"save {cursor}")
        return real_save(self, account_id, cursor)

    monkeypatch.setattr(WeixinTransport, "receive", receive)
    monkeypatch.setattr(client_mod.SyncCursorStore, "save", save)
    _life(str(tmp_path), monkeypatch)
    assert events[:2] == ["receive", "save c1"]


def test_the_saved_cursor_is_read_off_the_event_loop(tmp_path, monkeypatch) -> None:
    client_mod.SyncCursorStore(str(tmp_path)).save("acct1", "c1")
    threads: list[threading.Thread] = []
    real_load = client_mod.SyncCursorStore.load

    def load(self: Any, account_id: str) -> str:
        threads.append(threading.current_thread())
        return real_load(self, account_id)

    monkeypatch.setattr(client_mod.SyncCursorStore, "load", load)
    sent, _ = _life(str(tmp_path), monkeypatch)
    assert sent[0] == "c1"
    assert threads and threading.main_thread() not in threads
