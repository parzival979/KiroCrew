"""On Windows the interactive read-only tier asks before a read of an unfamiliar share.

Opening ``\\\\host\\share\\...`` makes Windows sign in to that host, so a read naming a
network share stops being auto-approved by the read-only tier on the interactive
path and gets the approval card instead, never a refusal: kiro-cli's file reader
and search proofs, the kind allow-list and its kind-absent title twin, and the
shell read verbs. A share under the gateway's own folders, a WSL distro, a home
folder that is itself a share, the session's own folder and a share a drive letter
is mapped to keep the auto-approval. Unattended paths with nobody to ask keep their
verdict, and every other platform is unchanged. Only in a turn a person typed does the
test also read the text a shell's expansions produce and a read tool's host alone; any
other turn judges a read as before.

The gate reads paths the Windows way on any host: ``hooks.os`` is a Windows stand-in
(``ntpath``), the mapped-drive table is a fake, and the sensitive-path keystone's
resolver is lexical, so no test opens, resolves or names a reachable host.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import inspect
import json
import ntpath
import os
import posixpath
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from test_messaging_driver import _RecordingRenderer
from test_messaging_driver import _run as _run_channel_turn
from test_messaging_driver import _ScriptedProvider
from test_tool_call_classification_kas import _kas_builtin_flow
from test_tool_permission import RecordingWire, Scripted
from test_tool_permission import _event as _permission_event
from test_tool_permission import _policy

from kiro_crew import hooks, platform_compat, security
from kiro_crew.acp.client import AcpClient
from kiro_crew.acp.kas_permissions import allowed_command_pattern
from kiro_crew.acp.session_handle import AcpSessionHandle
from kiro_crew.acp.types import (
    EVENT_COMPLETE,
    EVENT_PERMISSION_REQUEST,
    AcpEvent,
    JsonRpcMessage,
)
from kiro_crew.hooks import (
    TOOL_ALLOW,
    TOOL_AUTO_APPROVE,
    TOOL_DENY,
    HookManager,
    HooksConfig,
    hook_gate_kwargs,
)
from kiro_crew.messaging import APPROVAL_AUTO, APPROVAL_INTERACTIVE
from kiro_crew.platform import context as ctx_mod
from kiro_crew.platform import governance_profiles as gp
from kiro_crew.security import paths_resolver
from kiro_crew.tool_permission import Ask, settle

_HOST = "host.invalid"
#: One share file in each spelling Windows opens as that share.
_SPELLINGS = {
    "unc": "\\\\host.invalid\\share\\probe.txt",
    "forward": "//host.invalid/share/probe.txt",
    "extended": "\\\\?\\UNC\\host.invalid\\share\\probe.txt",
    "nt": "\\??\\UNC\\host.invalid\\share\\probe.txt",
}
_ROOTS = {name: path.rsplit(path[-10], 1)[0] for name, path in _SPELLINGS.items()}
_LOCAL = "C:\\data\\probe.txt"


# The share test, the marker and the drive table are read through ``hooks`` when a test
# runs, and patched with ``raising=False``: prove.py runs these tests against the base's
# module too, where a read of a share is judged without them. A keyword the base's
# function does not take is dropped there, so its verdict meets the test's assertion.
def _known(function, kwargs: dict) -> dict:
    taken = inspect.signature(function).parameters
    return {key: value for key, value in kwargs.items() if key in taken}


def share_read_needs_card(path: str, **kwargs) -> bool:
    return hooks.share_read_needs_card(path, **_known(hooks.share_read_needs_card, kwargs))


def reads_unfamiliar_share(command, raw_params=None, **kwargs) -> bool:
    judge = hooks.reads_unfamiliar_share
    return judge(command, raw_params, **_known(judge, kwargs))


class _NtOs:
    name, sep, altsep, path = "nt", "\\", "/", ntpath

    def __getattr__(self, attr):
        return getattr(os, attr)


class _NtPath:
    """``ntpath`` whose ``~`` is :attr:`home`: no test reads or changes the host's profile."""

    home = "C:\\Users\\tester"

    def expanduser(self, path: str) -> str:
        return self.home if path == "~" else ntpath.expanduser(path)

    def __getattr__(self, attr):
        return getattr(ntpath, attr)


class _PosixOs:
    name, sep, altsep, path = "posix", "/", None, posixpath

    def __getattr__(self, attr):
        return getattr(os, attr)


@pytest.fixture
def windows(monkeypatch) -> SimpleNamespace:
    """The gate reads paths as a Windows gateway does; nothing is resolved for real."""
    resolved: list[str] = []

    def _lexical(expanded: str) -> set[str]:
        resolved.append(expanded)
        return {expanded}

    drives: dict[str, str] = {}
    profile = _NtPath()
    nt_os = _NtOs()
    nt_os.path = profile
    monkeypatch.setattr(hooks, "os", nt_os)
    monkeypatch.setattr(paths_resolver, "_ON_WINDOWS", True)
    monkeypatch.setattr(platform_compat, "IS_WINDOWS", True)
    monkeypatch.setattr(security, "_resolved_spellings", _lexical)
    monkeypatch.setattr(hooks, "_mapped_drives", lambda: dict(drives), raising=False)
    # kiro-cli's proofs read a root with ``os.path`` bound when they were defined.
    monkeypatch.setattr(
        hooks,
        "_search_root_anchored",
        functools.partial(hooks._search_root_anchored, pathmod=ntpath),
    )
    return SimpleNamespace(drives=drives, resolved=resolved, profile=profile)


def _gate(
    title: str,
    *,
    config: HooksConfig | None = None,
    attended: bool = True,
    typed: bool = True,
    **kwargs,
):
    """The gate's verdict, asked by a surface with a person to answer (``attended``), in a
    turn that person typed unless *typed* is false."""
    marker = getattr(hooks, "approver_present", None)
    present = marker(attended, **_known(marker, {"typed": typed})) if marker else None
    with present or contextlib.nullcontext():
        return HookManager(config or HooksConfig()).on_tool_call(title, **kwargs)


def _fs_read(path: str, **extra):
    return _gate(
        "Reading probe.txt:1-3",
        tool_kind="",
        raw_params={"operations": [{"mode": "Line", "path": path, "start_line": 1, "end_line": 3}]},
        mcp_tool_name="read",
        mcp_identity_trusted=True,
        **extra,
    )


def _grep(path: str, **extra):
    return _gate(
        "Searching for probe",
        tool_kind="search",
        raw_params={"pattern": "probe", "path": path},
        mcp_tool_name="grep",
        mcp_identity_trusted=True,
        **extra,
    )


def _kind_read(path: str, **extra):
    return _gate("Read probe.txt", tool_kind="read", raw_params={"file_path": path}, **extra)


def _title_read(path: str, **extra):
    return _gate("read_file", tool_kind="", raw_params={"path": path}, **extra)


def _shell(path: str, *, verb: str = "type", **extra):
    command = f"{verb} {path}"
    return _gate(command, tool_kind="execute", command=command, is_shell=True, **extra)


_FILE_READS = {"fs_read": _fs_read, "kind_read": _kind_read, "title_read": _title_read}
_READS = {**_FILE_READS, "shell_type": _shell}


def _read(name: str, spelling: str, **extra):
    """The read *name* of the share file in *spelling* (grep is rooted at the share)."""
    if name == "grep":
        return _grep(_ROOTS[spelling], **extra)
    return _READS[name](_SPELLINGS[spelling], **extra)


def _approved_read_only(result) -> bool:
    return result.action == TOOL_AUTO_APPROVE and result.read_only is True


def _as_on_main(monkeypatch, judge):
    """*judge()* with the share test off: the verdict this gate gave before it."""
    with monkeypatch.context() as patch:
        patch.setattr(hooks, "reads_unfamiliar_share", lambda *a, **k: False, raising=False)
        return judge()


_ALL_READS = (*_READS, "grep")


class TestAShareReadAsks:
    @pytest.mark.parametrize("spelling", _SPELLINGS)
    @pytest.mark.parametrize("read", _ALL_READS)
    def test_each_read_path_asks_for_a_share_in_each_spelling(self, windows, read, spelling):
        result = _read(read, spelling)

        assert result.action == TOOL_ALLOW, result
        assert not result.read_only

    @pytest.mark.parametrize("verb", ["type", "Get-Content", "gc -LiteralPath", "findstr probe"])
    def test_each_windows_read_verb_asks(self, windows, verb):
        assert _shell(_SPELLINGS["unc"], verb=verb).action == TOOL_ALLOW

    @pytest.mark.parametrize("verb", ["type", "Get-Content"])
    def test_a_quoted_path_with_a_space_is_judged_whole(self, windows, verb):
        assert _shell('"\\\\host.invalid\\ share\\a.txt"', verb=verb).action == TOOL_ALLOW
        assert _approved_read_only(_shell('"C:\\data files\\notes.txt"', verb=verb))

    @pytest.mark.parametrize(
        ("verb", "path"),
        [
            ("Get-Content", "\u201c\\\\host.invalid\\share\\a.txt\u201d"),
            ("Get-Content", "\u2013LiteralPath:\\\\host.invalid\\share\\a.txt"),
            ("type", "^\\\\host.invalid\\share\\a.txt"),
            ("findstr x", "\\\\host.invalid\\\u00a0share\\a.txt"),
            ("findstr y", '^"^\\\\host.invalid\\share\\a.txt^"'),
            ("cat", "//host.invalid/\\ share/a.txt"),
            ("grep", "-f//host.invalid/share/p.txt notes.txt"),
        ],
    )
    def test_a_share_in_another_shell_spelling_asks(self, windows, verb, path):
        assert _shell(path, verb=verb).action == TOOL_ALLOW
        assert _approved_read_only(_shell("\u201cC:\\data files\\notes.txt\u201d", verb=verb))

    @pytest.mark.parametrize("read", _ALL_READS)
    def test_the_same_read_of_a_local_file_is_still_approved(self, windows, monkeypatch, read):
        def _no_table():
            raise AssertionError("the drive table was read for a path naming no share")

        # The drive table is read only for a candidate shaped like a share.
        monkeypatch.setattr(hooks, "_mapped_drives", _no_table, raising=False)
        result = _grep("C:\\data") if read == "grep" else _READS[read](_LOCAL)

        assert _approved_read_only(result), result
        assert _approved_read_only(_READS[read]("\\\\?\\" + _LOCAL) if read != "grep" else result)

    @pytest.mark.parametrize(
        ("read", "spelling"),
        # A real Windows host's keystone refuses the ``\\??\\`` spelling of a target path.
        [(r, s) for r in _ALL_READS for s in _SPELLINGS if s != "nt" or r == "shell_type"],
    )
    def test_main_approved_each_of_these_reads(self, windows, monkeypatch, read, spelling):
        assert _approved_read_only(_as_on_main(monkeypatch, lambda: _read(read, spelling)))


class TestThePlacesThatKeepTheApproval:
    @pytest.mark.parametrize("read", _ALL_READS)
    def test_the_sessions_own_folder_on_a_share(self, windows, read):
        result = _read(read, "unc", session_cwd="\\\\host.invalid\\share")

        assert _approved_read_only(result), result

    @pytest.mark.parametrize("read", _ALL_READS)
    def test_a_share_a_drive_letter_is_mapped_to(self, windows, read):
        windows.drives["Z:"] = "\\\\HOST.invalid\\Share\\team"

        assert _approved_read_only(_read(read, "forward")), read

    @pytest.mark.parametrize("read", _ALL_READS)
    def test_a_home_folder_that_is_itself_a_share(self, windows, read):
        windows.profile.home = "\\\\host.invalid\\share"

        assert _approved_read_only(_read(read, "extended")), read

    def test_a_folder_under_the_gateways_own_places(self, windows, monkeypatch):
        allowed = []
        monkeypatch.setattr(hooks, "unc_probe_allowed", lambda raw: allowed.append(raw) or True)

        assert _approved_read_only(_fs_read(_SPELLINGS["unc"]))
        assert allowed == [_SPELLINGS["unc"]]

    @pytest.mark.parametrize("host", ["wsl.localhost", "WSL$"])
    def test_a_wsl_distros_files(self, windows, host):
        path = f"\\\\{host}\\Ubuntu\\home\\u\\notes.txt"

        assert _approved_read_only(_kind_read(path))
        assert _approved_read_only(_shell(path))


@pytest.mark.parametrize(
    ("path", "kwargs", "asks"),
    [
        (
            "\\\\host.invalid\\share\\proj\\a.txt",
            {"project_dir": "\\\\host.invalid\\share\\proj"},
            False,
        ),
        ("\\\\host.invalid\\share\\proj", {"project_dir": "//host.invalid/share/proj/"}, False),
        (
            "\\??\\UNC\\host.invalid\\share\\proj\\a",
            {"project_dir": "\\\\host.invalid\\share\\proj"},
            False,
        ),
        (
            "\\\\host.invalid\\share\\projx\\a",
            {"project_dir": "\\\\host.invalid\\share\\proj"},
            True,
        ),
        (
            "\\\\host.invalid\\share\\proj\\..\\b",
            {"project_dir": "\\\\host.invalid\\share\\proj"},
            True,
        ),
        ("\\\\host.invalid\\share\\a", {"project_dir": "C:\\work"}, True),
        ("\\\\wsl$\\..\\host.invalid\\share", {}, True),
        ("\\\\.\\UNC\\host.invalid\\share\\a", {}, True),
        ("\\\\?\\GLOBALROOT\\Device\\Mup\\host.invalid\\share\\a", {}, True),
        # The object namespace's links to a share, followed by name.
        ("\\\\?\\Global\\UNC\\host.invalid\\share\\a", {}, True),
        ("\\\\.\\Global\\Global\\UNC\\host.invalid\\share\\a", {}, True),
        ("\\??\\GLOBAL\\UNC\\host.invalid\\share\\a", {}, True),
        ("\\\\?\\GLOBALROOT\\GLOBAL??\\UNC\\host.invalid\\share\\a", {}, True),
        ("\\\\.\\GLOBALROOT\\??\\UNC\\host.invalid\\share\\a", {}, True),
        ("\\\\?\\GLOBALROOT\\DosDevices\\UNC\\host.invalid\\share\\a", {}, True),
        (
            "\\\\?\\GLOBALROOT\\Device\\LanmanRedirector\\;Z:000003e7\\host.invalid\\share\\a",
            {},
            True,
        ),
        ("\\\\?\\GLOBALROOT\\Device\\Mup\\;LanmanRedirector\\host.invalid\\share\\a", {}, True),
        ("\\\\?\\GLOBALROOT\\Device\\WebDavRedirector\\host.invalid\\share\\a", {}, True),
        # Windows rewrites a namespace path's empty, dot and dot-ended parts before it
        # opens a ``\\.\`` path, and reads a UNC path's run of separators as one.
        ("\\\\.\\pipe\\..\\UNC\\host.invalid\\share\\a", {}, True),
        ("//./pipe/../UNC/host.invalid/share/a", {}, True),
        ("\\\\.\\.\\UNC\\host.invalid\\share\\a", {}, True),
        ("\\\\.\\\\UNC\\host.invalid\\share\\a", {}, True),
        ("\\\\.\\UNC.\\host.invalid\\share\\a", {}, True),
        ("\\\\.\\UNC\\\\host.invalid\\share\\a", {}, True),
        ("\\\\.\\GLOBALROOT\\Device\\HarddiskVolume1\\..\\Mup\\host.invalid\\share", {}, True),
        ("\\\\host.invalid\\\\share\\a", {}, True),
        ("\\\\\\host.invalid\\share\\a", {}, True),
        # Anything else under the namespace's root no string can place: it asks too.
        ("\\\\?\\GLOBALROOT\\Sessions\\0\\DosDevices\\00000000-000003e7\\Z:\\a", {}, True),
        ("\\\\?\\GLOBALROOT\\Device\\RdpDr\\;:1\\tsclient\\C\\a", {}, True),
        # A device or volume namespace names this machine, not a share.
        ("\\\\?\\GLOBALROOT\\Device\\HarddiskVolume1\\data\\a.txt", {}, False),
        ("\\\\?\\GLOBALROOT\\Device\\HarddiskVolumeShadowCopy2\\a.txt", {}, False),
        ("\\\\?\\GLOBALROOT\\GLOBAL??\\C:\\data\\a.txt", {}, False),
        ("\\\\?\\GLOBALROOT\\SystemRoot\\win.ini", {}, False),
        ("\\\\?\\Global\\C:\\data\\a.txt", {}, False),
        ("\\\\.\\Global\\C:\\data\\a.txt", {}, False),
        # No share: a shell word names no host it signs in to.
        ("//", {}, False),
        ("\\\\", {}, False),
        ("\\\\host.invalid", {}, False),
        ("\\\\host.invalid\\", {}, False),
        ("\\\\?\\UNC\\host.invalid", {}, False),
        ("\\\\?\\Volume{0e5c1a4b-0000-0000-0000-100000000000}\\a.txt", {}, False),
        ("\\\\.\\pipe\\probe", {}, False),
        ("\\\\.\\C:\\data\\a.txt", {}, False),
        ("\\??\\C:\\data\\a.txt", {}, False),
        ("C:\\data\\a.txt", {}, False),
        ("\\\\?\\C:\\data\\a.txt", {}, False),
        ("data\\a.txt", {}, False),
        # A read tool's path naming a host alone: listing it signs in to the host.
        ("\\\\host.invalid", {"tool_path": True}, True),
        ("//host.invalid/", {"tool_path": True}, True),
        ("\\\\?\\UNC\\host.invalid", {"tool_path": True}, True),
        ("//", {"tool_path": True}, False),
        ("\\\\wsl$", {"tool_path": True}, False),
        ("\\\\.\\pipe\\probe", {"tool_path": True}, False),
    ],
)
def test_which_paths_ask(windows, path, kwargs, asks):
    assert share_read_needs_card(path, **kwargs) is asks


@pytest.mark.parametrize(
    ("command", "asks"),
    [
        ("Get-Content -Path \\\\host.invalid\\share\\a", True),
        ("Get-Content -LiteralPath:'\\\\host.invalid\\share\\a'", True),
        ('type "//host.invalid/share/a"', True),
        ("gc FileSystem::\\\\host.invalid\\share\\a", True),
        ("gc Microsoft.PowerShell.Core\\FileSystem::\\\\host.invalid\\share\\a", True),
        ("findstr /g:\\\\host.invalid\\share\\list.txt notes.txt", True),
        ("type notes.txt,\\\\host.invalid\\share\\a", True),
        ("dir | findstr x < \\\\host.invalid\\share\\a", True),
        ("grep --file=//host.invalid/share/a notes.txt", True),
        # Quotes are dropped, so the pieces a shell joins are judged joined.
        ('cat /"/host.invalid/share/a"', True),
        ("type \\\\.\\pipe\\..\\UNC\\host.invalid\\share\\a", True),
        ("Get-Content '\\'\\host.invalid\\share\\a", True),
        # A quoted span is also one word, its spaces kept, as the shell passes it.
        ('Get-Content "\\\\host.invalid\\ share\\a"', True),
        ("Get-Content -LiteralPath:'\\\\host.invalid\\ share\\a'", True),
        ('type "\\\\host.invalid\\my share\\a"', True),
        ('findstr x "\\\\host.invalid\\ share\\a', True),
        # PowerShell's typographic quotes and dashes, cmd.exe's ``^`` and a no-break space
        # that bash and a native program's argv keep inside the word.
        ("Get-Content \u201c\\\\host.invalid\\share\\a\u201d", True),
        ("Get-Content \u2018\\\\host.invalid\\ share\\a\u2019", True),
        ("Get-Content \u201e\\\\host.invalid\\ share\\a\u201c", True),
        ("Get-Content \u2013LiteralPath:\\\\host.invalid\\share\\a", True),
        ("Get-Content \u2014Path:\\\\host.invalid\\share\\a", True),
        ("type ^\\\\host.invalid\\share\\a", True),
        ("findstr x \\\\host.invalid\\\u00a0share\\a", True),
        ("cat //host.invalid/\u00a0share/a", True),
        # cmd.exe's ``^"`` is a quote it passes on, not one it reads; bash's ``\``
        # escape, ``$'...'`` and ``$"..."``; a CR bash keeps in a word and cmd.exe deletes.
        ('findstr y ^"^\\\\host.invalid\\share\\a^"', True),
        ("cat //host.invalid/\\ share/a", True),
        ("cat $'//host.invalid/share/a'", True),
        ('cat $"//host.invalid/share/a"', True),
        ("cat //host.invalid/\rshare/a", True),
        ("type \\\\host.invalid\\\rshare\\a", True),
        # A short option's value glued to it.
        ("grep -f//host.invalid/share/p notes.txt", True),
        ("grep -f\\\\host.invalid\\share\\p x", True),
        ("grep -n -e foo notes.txt", False),
        ("cat -A //host.invalid", False),
        ('type "C:\\data files\\notes.txt"', False),
        ("Get-Content 'C:\\my docs\\a b.txt'", False),
        ("Get-Content \u201cC:\\my docs\\a b.txt\u201d", False),
        ("type ^C:\\data\\a.txt", False),
        # cmd.exe keeps a ``^`` inside a ``"`` span: a relative path.
        ('type "^\\\\host.invalid\\share\\a"', False),
        # A search for comment markers or a regex escape names no host.
        ('grep -rn "// TODO" src', False),
        ('findstr /n "//" app.js', False),
        ("cmd /c://", False),
        ('grep -E "\\\\s+$" notes.txt', False),
        ("type C:\\data\\notes.txt", False),
        ("findstr TODO src\\app.py", False),
        # A variable that names a share is not followed outside a turn a person typed.
        ("Get-Content $env:SHARE\\a", False),
    ],
)
def test_which_command_words_name_a_share(windows, command, asks):
    assert reads_unfamiliar_share(command) is asks


#: A share root that only the text a shell's expansions produce names: an unset variable,
#: or an operator on one, gives empty text, a default its own text, a set one its value.
_PRODUCED_SHARES = [
    "Get-Content \\$env:NOPE\\host.invalid\\share\\note.txt",
    "Get-Content \\$null\\host.invalid\\share\\note.txt",
    "Get-ChildItem \\$env:NOPE\\host.invalid\\share",
    "Get-Content \\${env:NOPE}\\host.invalid\\share\\note.txt",
    "Get-Content \\$nope.Name\\host.invalid\\share\\note.txt",
    "Get-Content \\$nope[0]\\host.invalid\\share\\note.txt",
    "type \\%CD:~0,0%\\host.invalid\\share\\note.txt",
    "type %NOPE%\\\\host.invalid\\share\\note.txt",
    "type !NOPE!\\\\host.invalid\\share\\note.txt",
    "type %NOPE:a=b%\\\\host.invalid\\share\\note.txt",
    # PowerShell's variable name takes the ``?``: ``USERPROFILE?`` is unset.
    "Get-Content \\$env:USERPROFILE?\\host.invalid\\share\\note.txt",
    # Quotes one shell reads and another does not: bash escapes the ``'``.
    "cat \\' \\\\$NOPE\\\\host.invalid\\\\share\\\\note.txt",
    "Get-Content '\\'$env:NOPE'\\host.invalid\\share\\note.txt'",
    # A default or an alternate gives its own text, quoted or not.
    "cat ${NOPE:-//host.invalid/share/note.txt}",
    'cat "${NOPE:-//host.invalid/share/note.txt}"',
    'cat ${NOPE:-"//host.invalid/share/note.txt"}',
    "cat ${NOPE-${NADA:-//host.invalid/share/note.txt}}",
    "cat ${HOME:+//host.invalid/share/note.txt}",
    # A trim, a slice or a replace of an unset variable gives empty text.
    "cat /${nope%.txt}/host.invalid/share/note.txt",
    "cat /${nope:0:1}/host.invalid/share/note.txt",
    "cat /${nope/a/b}/host.invalid/share/note.txt",
    # bash's names are case-sensitive: ``$home`` is unset there, inside ``"..."`` too.
    "cat /$home/host.invalid/share/note.txt",
    'cat "/$home/host.invalid/share/x"',
    'grep -rn "$nope//host.invalid/share" src',
    # bash's special parameters: ``$@`` is empty with no arguments.
    "cat /$@/host.invalid/share/note.txt",
    # Git Bash holds ``$HOME`` and the temporary folders as POSIX paths (``/c/...``).
    "cat /$HOME/note.txt",
    "cat /$TMP/note.txt",
    # bash reads what follows a name as text: no PowerShell member, index or scope.
    "cat /$HOME.txt",
    "cat /${HOME}.txt",
    "cat /$HOME:x",
    "cat /$TMP:x",
    # bash's names are ASCII and take no ``?``: ``${HOME?}`` is HOME or an error.
    "cat /$HOME\u00e9",
    "cat /${HOME?}.txt",
    # PowerShell and bash keep cmd.exe's ``%x%`` as text: it is the share.
    "Get-Content /$TEMP/host.invalid/%x%",
    "Get-Content /$TEMP/host.invalid/%x%/note.txt",
    "Get-Content /$env:NOPE/host.invalid/%x%",
    "cat /$home/host.invalid/%x%",
    # bash splits what it expands outside ``"..."`` at its own ``$IFS``.
    "cat a$IFS//host.invalid/share/note.txt",
    # A ``\x03`` the line holds itself is a character, not bash's ``$`` inside ``"..."``,
    # also where bash drops the ``$`` of ``$"..."`` and PowerShell and cmd.exe keep it.
    "cat //wsl\x03/Ubuntu/a",
    'cat $"/"/wsl\x03/Ubuntu/a',
]


@pytest.fixture
def produced_env(monkeypatch) -> None:
    """The agent environment the produced-share lines are read with."""
    for name in ("NOPE", "NADA", "X", "ENV", "IFS", "CD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("USERPROFILE", "C:\\Users\\tester")
    monkeypatch.setenv("TMP", "C:\\Users\\tester\\AppData\\Local\\Temp")
    monkeypatch.setenv("TEMP", "C:\\Users\\tester\\AppData\\Local\\Temp")


@pytest.mark.parametrize("command", _PRODUCED_SHARES)
def test_a_share_an_expansion_produces_asks_in_a_typed_turn(windows, produced_env, command):
    result = _gate(command, tool_kind="execute", command=command, is_shell=True)

    assert result.action == TOOL_ALLOW and not result.read_only, result
    assert reads_unfamiliar_share(command, typed=True)


@pytest.mark.parametrize(("words", "asks"), [(4, False), (40, True)])
def test_a_line_whose_expansions_make_too_much_text_asks_in_a_typed_turn(
    windows, monkeypatch, words, asks
):
    """The text a line's expansions make is read up to one budget: a line that makes more
    asks in a typed turn, so one gate call stays short however often it repeats a long
    value; a turn nobody typed judges the line as written, as on main."""
    monkeypatch.setenv("KC_LONG", "C:\\" + "x" * 4000)
    command = "type " + " ".join(f"%KC_LONG%\\{i}" for i in range(words))

    assert reads_unfamiliar_share(command, typed=True) is asks
    assert reads_unfamiliar_share(command) is False


@pytest.mark.parametrize("command", _PRODUCED_SHARES)
def test_a_turn_nobody_typed_judges_a_produced_share_as_on_main(
    windows, monkeypatch, produced_env, command
):
    """A sub-agent's turn, a held wake, a delivered result, a workflow's follow-up and
    another agent's message have an approver but no person who typed them: the gate reads
    their words as written, as main does (``reads_unfamiliar_share`` with no ``typed``)."""

    def judge():
        return _gate(command, tool_kind="execute", command=command, is_shell=True, typed=False)

    result = judge()
    if reads_unfamiliar_share(command):  # a share its words name as written asks on main too
        assert result.action == TOOL_ALLOW and not result.read_only, result
    else:
        before = _as_on_main(monkeypatch, judge)
        assert (result.action, result.read_only) == (before.action, before.read_only)


@pytest.mark.parametrize(
    "command",
    [
        "Get-Content \\$env:SLACK_BOT_TOKEN\\host.invalid\\share\\note.txt",
        "type \\%slack_bot_token%\\host.invalid\\share\\note.txt",
    ],
)
def test_a_variable_the_agents_shell_does_not_get_reads_as_empty(windows, monkeypatch, command):
    """The agent environment scrub removes the name from an agent child, so its shell
    reads the variable as empty, whatever the gateway's own value."""
    monkeypatch.setenv("SLACK_BOT_TOKEN", "token-value")
    result = _gate(command, tool_kind="execute", command=command, is_shell=True)

    assert result.action == TOOL_ALLOW and not result.read_only, result


@pytest.mark.parametrize(
    "command",
    [
        "Get-Content x #$'\\'\u2018\nGet-Content /$env:NOPE/host.invalid/share/x",
        "cat x #$'\\'\u2018\ncat /$NOPE/host.invalid/share/x",
        "Get-Content x '\nGet-Content /$env:NOPE/host.invalid/share/x '",
        # Both shells keep this span open across the line break, so the next ``'`` closes it.
        "Get-Content 'a\nb' \\$env:NOPE\\host.invalid\\share\\x 'c'",
    ],
)
def test_a_quote_past_a_comment_or_a_line_break_does_not_hide_a_dollar(
    windows, monkeypatch, command
):
    """A ``'...'`` span keeps a ``$`` as written only when it closes before any line break
    and any ``#``: past either, the gate reads what each shell produces."""
    monkeypatch.delenv("NOPE", raising=False)

    assert reads_unfamiliar_share(command, typed=True)


@pytest.mark.parametrize(
    ("command", "folder", "asks"),
    [
        ("cat /$PWD/note.txt", "C:\\proj", True),
        ("cat /$PWD/note.txt", "", False),
        ("cat $PWD/a.py", "C:\\proj", False),
        ("cat $PWD/a.py", "", False),
        ("ls $PWD", "", False),
        ("cat $PWD/../other/x", "", False),
        ("cat $PWD.bak", "C:\\proj", False),
    ],
)
def test_bashs_pwd_is_the_sessions_folder(windows, command, folder, asks):
    """Git Bash holds ``$PWD`` as the session's folder in POSIX form; with no folder known
    it reads as empty, so only the text written around it can name a share."""
    assert reads_unfamiliar_share(command, project_dir=folder, typed=True) is asks


@pytest.mark.parametrize(
    ("command", "asks"),
    [
        ("Get-Content $env:SHARE\\a", True),
        ("type %share%\\a", True),
        ("Get-Content ${Env:Share}\\a", True),
        ("type %LOGON%\\NETLOGON\\a", True),
        ("Get-ChildItem %LOGON%", False),
        ("Get-Content $env:LOCAL\\a", False),
        # A cmd.exe substring or replace of a set variable gives its value.
        ("type %SHARE:~0,40%\\a", True),
        ("Get-Content $env:SHARE[0]\\a", True),
        # bash reads ``$local`` and ``$home`` as empty, and ``$LOGON`` as its value.
        ("cat $local$LOGON/NETLOGON/a", True),
        ("cat $home$LOGON/NETLOGON/a", True),
        # bash reads ``${env:NAME}`` as a piece of its unset ``$env``: empty.
        ("cat /${env:NUMBER_OF_PROCESSORS}/host.invalid/share/x", True),
        ("cat /${env:OS}/host.invalid/share/x", True),
        ("Get-Content ${env:USERPROFILE}\\x", False),
        # cmd.exe's reading of each word as split is kept beside the paired line.
        ("type 50% %SHARE%\\x", True),
        # bash and cmd.exe split a value with a blank into words; PowerShell passes it whole.
        ("cat $FILES", True),
        ("type %FILES%", True),
        ("Get-Content $env:FILES", False),
        # bash passes a value it expands inside ``"..."`` whole: a pattern is one argument.
        ('grep -F "$NEEDLE" notes.txt', False),
        ('cat "$FILES"', False),
        # A blank of a split value starts a word that an unread expansion can still begin.
        ('cat a$GAP"$NOPE//host.invalid/share/x"', True),
        # Each spelling also as its shell reads the text: cmd.exe's quotes, a provider prefix.
        ("Get-Content $env:PROV", True),
        ("type %QFILES%", True),
        # A program's parser may drop any quote and end an argument at a blank of the value
        # a shell hands it, so a value with a quote is also read field by field.
        ("cat $QFILES", True),
        ("Get-Content $env:QFILES", True),
        ("findstr /n x $env:QPATH", True),
        ("findstr x $env:QSPLIT", True),
        ("findstr x $env:QESCAPED", True),
        ("findstr x $env:QCONTROL", True),
        # Inside ``"..."`` PowerShell reads no member: the value, then the text after it.
        ('Get-Content "$env:LOGON.corp.invalid\\NETLOGON\\logon.bat"', True),
        ('Get-Content "$env:SHARE.old\\x"', True),
        ('Get-Content "$env:LOCAL.old\\x"', False),
        # A default that names a share, a set one's value or not.
        ("cat ${NOPE:-$SHARE}/x", True),
        ("cat ${LOCAL:-//host.invalid/share}/x", False),
    ],
)
def test_a_variable_is_read_from_the_gateways_environment(windows, monkeypatch, command, asks):
    monkeypatch.setenv("SHARE", "\\\\host.invalid\\share")
    monkeypatch.setenv("LOGON", "\\\\dc.invalid")
    monkeypatch.setenv("LOCAL", "C:\\data")
    monkeypatch.setenv("USERPROFILE", "C:\\Users\\tester")
    monkeypatch.setenv("NUMBER_OF_PROCESSORS", "8")
    monkeypatch.setenv("OS", "Windows_NT")
    monkeypatch.setenv("FILES", "C:\\Windows\\win.ini \\\\host.invalid\\share\\x")
    monkeypatch.setenv("NEEDLE", "see //host.invalid/share")
    monkeypatch.setenv("PROV", "FileSystem::\\\\host.invalid\\share\\x")
    monkeypatch.setenv("QFILES", 'C:\\Windows\\win.ini "\\\\host.invalid\\share\\x"')
    monkeypatch.setenv("QPATH", '"\\\\host.invalid\\share\\x"')
    monkeypatch.setenv("QSPLIT", 'a "b \\\\host.invalid\\share\\x"')
    monkeypatch.setenv("QESCAPED", 'a\\" b" \\\\host.invalid\\share\\x')
    monkeypatch.setenv("QCONTROL", '\x1c"a\\\\" \\\\host.invalid\\share\\x')
    monkeypatch.setenv("GAP", "x ")
    monkeypatch.delenv("ENV", raising=False)
    monkeypatch.delenv("NOPE", raising=False)
    assert reads_unfamiliar_share(command, typed=True) is asks
    assert reads_unfamiliar_share(command) is False  # a turn nobody typed: as on main


@pytest.mark.parametrize(
    "command",
    [
        "type C:\\Windows\\win.ini",
        "Get-Content $env:USERPROFILE\\x",
        'Get-Content "$env:USERPROFILE\\x"',
        "type %APPDATA%\\x",
        "type %SystemDrive%\\Windows\\win.ini",
        "Get-Content $HOME\\x",
        "Get-Content $PWD\\x",
        "Get-Content \\\\host.invalid\\share\\$x",
        # Searches whose pattern holds a variable: nothing follows it to make a share.
        "grep -rn '$config' src",
        "grep -rn '${API_URL}' src",
        "Select-String -Pattern '$_.FullName' -Path a.ps1",
        'grep -rn "%s:%d" src',
        'findstr /n "!x!" a.bat',
        # A ``$`` inside ``'...'``: neither PowerShell nor bash expands it.
        "grep -rn '$KIROCREW_HOME/' docs",
        "grep -rn '${API_URL}/v1' website/src",
        "Select-String -Pattern '\\$global:\\w+' -Path a.ps1",
        "grep -rn '$Config\\b' scripts",
        "Get-Content '\\$env:NOPE\\host.invalid\\share\\x'",
        'Get-Content "$env:USERPROFILE\\\\.kiro\\\\settings.json"',
        "type %APPDATA%\\\\Code\\\\User\\\\settings.json",
        # bash's bare name of the environment: its value is local.
        'cat "$USERPROFILE/.kiro/settings/cli.json"',
        'ls "$APPDATA/Programs"',
        "Get-Content $profile",
        # bash's POSIX ``$HOME``, ``$PWD`` and ``$TMP`` name local folders.
        "cat $HOME/notes.txt",
        'cat "$PWD/README.md"',
        'cat "$TMP/build.log"',
        # PowerShell reads ``$home`` and ``$pwd``; bash drops their doubled separators.
        'Get-Content "$home\\\\.kiro\\\\settings.json"',
        'Get-Content "$pwd\\\\src\\\\app.py"',
        # cmd.exe's ``%`` spans paired across the line name nothing to sign in to.
        'dir "%ProgramFiles%\\Git\\cmd"',
        'findstr /n "%a b%" notes.txt',
        # A plain ``!...!`` across the line keeps its characters: it reads no share.
        'grep -n "!important" a/b.css; grep -n "!default" c.scss',
        "grep -e C# -e '$config/' notes.txt",
        # A variable nobody set reads as empty, and what it leaves names no share.
        'cat "C:/logs/$NOPE/x.txt"',
        "cat C:/logs/$NOPE/x.txt",
        "cat src/$x/a.py",
        "cat src/$x//b/c",
        "cat C:/a/$x//b/c",
        "Get-Content $dir\\notes.txt",
        "Get-Content $PSScriptRoot\\lib\\a.ps1",
        'grep -F "see $section/path" notes.txt',
        'grep -rn "$base/api" src',
        # A default gives its own text; a trim, a slice, a member or an index of a
        # variable nobody set gives empty text.
        "head -n ${N:-5} a.txt",
        'tail -n "${N:-20}" log.txt',
        "cat ${f%.txt}.md",
        "cat ${f##*/}",
        'ls "${TMPDIR:-/tmp}"',
        "cat ${XDG_CONFIG_HOME:-$HOME/.config}/git/config",
        'grep -n "$_" a.pl',
        'grep -n "${name:-x}" a.py',
        'grep -F "status ${state:-ready}" notes.txt',
        'grep -rn "\\${" src',
        "echo %DATE:~0,4%",
        "type %x:~0,1%\\a",
        "Get-Content $_.FullName",
        'Select-String -Pattern "$_" -Path a.js',
        "cat $x.py",
        "Get-Content $file.FullName",
        "Get-Content $files[0]",
        "Select-String -Path $item.FullName -Pattern foo",
        "Get-Content $PWD.Path\\notes.txt",
        "cat $HOME.bak/x",
        "Get-Content $temp.FullName\\log.txt",
    ],
)
def test_an_ordinary_read_with_a_variable_keeps_its_approval(windows, monkeypatch, command):
    monkeypatch.setenv("USERPROFILE", "C:\\Users\\tester")
    monkeypatch.setenv("APPDATA", "C:\\Users\\tester\\AppData\\Roaming")
    monkeypatch.setenv("SystemDrive", "C:")
    monkeypatch.setenv("TMP", "C:\\Users\\tester\\AppData\\Local\\Temp")
    monkeypatch.setenv("ProgramFiles", "C:\\Program Files")
    for name in ("CONFIG", "NOPE", "N", "F", "X", "XDG_CONFIG_HOME", "TMPDIR", "DATE"):
        monkeypatch.delenv(name, raising=False)
    session = (
        "\\\\host.invalid\\share" if "\\$x" in command else "C:\\proj" if "$PWD" in command else ""
    )

    result = _gate(
        command, tool_kind="execute", command=command, is_shell=True, session_cwd=session
    )

    assert _approved_read_only(result), result


@pytest.mark.parametrize(
    "command",
    [
        "$env:NOPE='\\\\host.invalid'; Get-Content $env:NOPE\\share\\a",
        "set NOPE=\\\\host.invalid&& type %NOPE%\\share\\a",
        "Set-Item env:NOPE \\\\host.invalid; Get-Content $env:NOPE\\share\\a",
    ],
)
def test_a_line_that_sets_a_variable_it_reads_is_not_approved(windows, command):
    """The gateway's value would be the wrong one; the read-only classifier refuses such a line."""
    result = _gate(command, tool_kind="execute", command=command, is_shell=True)

    assert result.action == TOOL_ALLOW and not result.read_only, result


def _glob(path: str, **extra):
    return _gate(
        "Finding *.txt",
        tool_kind="search",
        raw_params={"pattern": "*.txt", "path": path},
        mcp_tool_name="glob",
        mcp_identity_trusted=True,
        **extra,
    )


_HOST_ALONE = ["\\\\host.invalid", "\\\\host.invalid\\", "//host.invalid/"]


def _directory(path: str, **extra):
    return _gate(
        "Reading directory",
        tool_kind="",
        raw_params={"operations": [{"mode": "Directory", "path": path}]},
        mcp_tool_name="read",
        mcp_identity_trusted=True,
        **extra,
    )


_HOST_READS = {**_FILE_READS, "directory": _directory, "grep": _grep, "glob": _glob}


class TestAReadToolNamingAHostAlone:
    @pytest.mark.parametrize("path", _HOST_ALONE)
    @pytest.mark.parametrize("read", _HOST_READS)
    def test_asks(self, windows, read, path):
        result = _HOST_READS[read](path)

        assert result.action == TOOL_ALLOW and not result.read_only, result

    @pytest.mark.parametrize("read", _HOST_READS)
    def test_a_wsl_host_or_a_mapped_drives_host_keeps_the_approval(self, windows, read):
        windows.drives["Z:"] = "\\\\HOST.invalid\\Share\\team"

        for path in ("\\\\wsl$", "\\\\wsl.localhost\\", "//host.invalid/"):
            assert _approved_read_only(_HOST_READS[read](path)), (read, path)

    @pytest.mark.parametrize("read", _HOST_READS)
    def test_the_host_of_the_sessions_or_the_home_folder_keeps_the_approval(self, windows, read):
        session = {"session_cwd": "\\\\host.invalid\\share\\proj"}
        windows.profile.home = "\\\\home.invalid\\users\\tester"

        for path in ("\\\\host.invalid", "//home.invalid/"):
            assert _approved_read_only(_HOST_READS[read](path, **session)), (read, path)
        other = _HOST_READS[read]("\\\\other.invalid", **session)
        assert other.action == TOOL_ALLOW and not other.read_only, other

    @pytest.mark.parametrize("verb", ["Get-ChildItem", "type", "dir"])
    def test_a_shell_word_keeps_the_share_rule(self, windows, verb):
        assert _approved_read_only(_shell("\\\\host.invalid", verb=verb))

    @pytest.mark.parametrize("read", _HOST_READS)
    def test_nobody_to_ask_keeps_the_verdict(self, windows, monkeypatch, read):
        result = _HOST_READS[read](_HOST_ALONE[0], attended=False)
        before = _as_on_main(monkeypatch, lambda: _HOST_READS[read](_HOST_ALONE[0], attended=False))

        assert (result.action, result.read_only) == (before.action, before.read_only)
        assert _approved_read_only(result), result


@pytest.mark.parametrize(
    ("read", "path", "asks"),
    [
        ("shell", "\\$null\\host.invalid\\share\\note.txt", False),
        ("directory", _HOST_ALONE[0], False),
        ("shell", _SPELLINGS["unc"], True),
    ],
)
def test_a_turn_nobody_typed_asks_only_for_a_share_named_as_written(
    windows, monkeypatch, read, path, asks
):
    """With an approver but no person who typed the turn, a read asks as on main: for a
    share its words name as written, not for one an expansion produces or a host alone."""
    monkeypatch.delenv("NULL", raising=False)
    judge = _directory if read == "directory" else functools.partial(_shell, verb="Get-Content")
    result = judge(path, typed=False)

    assert _approved_read_only(result) is not asks, result


def test_an_expanded_share_with_nobody_to_ask_keeps_the_verdict(windows, monkeypatch):
    command = _PRODUCED_SHARES[0]

    def judge():
        return _gate(command, tool_kind="execute", command=command, is_shell=True, attended=False)

    result, before = judge(), _as_on_main(monkeypatch, judge)
    assert (result.action, result.read_only) == (before.action, before.read_only)
    assert _approved_read_only(result), result


def test_a_quoted_share_with_a_space_is_one_word(windows):
    """Only the whole quoted word names ``my share``; its first piece is the project's."""
    command = 'type "\\\\host.invalid\\my share\\a"'
    assert reads_unfamiliar_share(command, project_dir="\\\\host.invalid\\my") is True


def test_a_truncated_target_scan_is_judged_by_what_it_found(windows, monkeypatch):
    from kiro_crew.platform import tool_paths

    monkeypatch.setattr(tool_paths, "_TARGET_PATH_MAX_PATHS", 1)
    share = {"operations": [{"path": _SPELLINGS["unc"]}, {"path": _LOCAL}]}
    local = {"operations": [{"path": _LOCAL}, {"path": _SPELLINGS["unc"]}]}

    assert reads_unfamiliar_share(None, share)
    assert not reads_unfamiliar_share(None, local)


def test_the_test_never_touches_the_candidate(windows, monkeypatch):
    """Lexical only: no stat, resolve, open or listing of the path being judged."""

    def _refuse(*_a, **_k):
        raise AssertionError("the share test touched the filesystem")

    probes = SimpleNamespace(
        realpath=_refuse,
        exists=_refuse,
        lexists=_refuse,
        isdir=_refuse,
        isfile=_refuse,
        islink=_refuse,
        getsize=_refuse,
        samefile=_refuse,
    )

    class _SealedPath:
        def __getattr__(self, attr):
            return getattr(probes, attr, None) or getattr(windows.profile, attr)

    class _SealedOs(_NtOs):
        path = _SealedPath()
        stat = lstat = open = scandir = listdir = readlink = staticmethod(_refuse)

    monkeypatch.setattr(hooks, "os", _SealedOs())
    monkeypatch.setattr("builtins.open", _refuse)
    windows.profile.home = "\\\\host.invalid\\home\\u"
    windows.drives["Y:"] = "\\\\fs.invalid\\team"
    for path in (*_SPELLINGS.values(), "\\\\wsl$\\Ubuntu\\x", "\\\\fs.invalid\\team\\x", _LOCAL):
        share_read_needs_card(path, project_dir="\\\\host.invalid\\proj")
    assert reads_unfamiliar_share("type " + _SPELLINGS["unc"])
    assert reads_unfamiliar_share(None, {"path": _SPELLINGS["nt"]})


class TestUnattendedPathsKeepTheirVerdict:
    @pytest.mark.parametrize(
        ("read", "spelling"),
        [(r, s) for r in _ALL_READS for s in _SPELLINGS if s != "nt" or r == "shell_type"],
    )
    def test_a_surface_with_nobody_to_ask(self, windows, monkeypatch, read, spelling):
        """Without ``approver_present`` a withheld approval is a refusal: as before."""
        result = _read(read, spelling, attended=False)
        before = _as_on_main(monkeypatch, lambda: _read(read, spelling, attended=False))

        assert (result.action, result.read_only) == (before.action, before.read_only)
        assert _approved_read_only(result), result

    @pytest.mark.parametrize("read", _ALL_READS)
    def test_a_classifier_only_session(self, windows, monkeypatch, read):
        result = _read(read, "unc", classifier_only=True)
        before = _as_on_main(monkeypatch, lambda: _read(read, "unc", classifier_only=True))

        assert (result.action, result.read_only) == (before.action, before.read_only)

    def test_a_session_whose_approver_judges_every_read(self, windows, monkeypatch):
        config = HooksConfig(defer_reads_to_approver=True)

        def judge():
            return _shell(_SPELLINGS["unc"], config=config)

        result, before = judge(), _as_on_main(monkeypatch, judge)
        assert (result.action, result.read_only) == (before.action, before.read_only)

    @pytest.mark.parametrize(
        "spec",
        [
            {"spec_shell_allowlist": (), "spec_shell_readonly": True},
            {"spec_unjudged_denies": ("type \\S+",)},
        ],
    )
    def test_the_spec_rows_that_pass_a_read_only_command(self, windows, monkeypatch, spec):
        result = _shell(_SPELLINGS["unc"], **spec)
        before = _as_on_main(monkeypatch, lambda: _shell(_SPELLINGS["unc"], **spec))

        assert TOOL_DENY not in (result.action, before.action)
        assert _approved_read_only(before) and result.action == TOOL_ALLOW


@pytest.fixture
def no_profiles(tmp_path, _floor_monkeypatch):
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    _floor_monkeypatch.setattr(gp, "_PROFILES_DIR", profiles)
    gp.reset_store()
    yield
    gp.reset_store()
    ctx_mod.reset_context()


@pytest.mark.parametrize(
    ("command", "attended", "mapped", "home", "granted"),
    [
        ("make build > //host.invalid/share/o.txt", True, False, False, False),
        ("make build < //host.invalid/share/o.txt", True, False, False, False),
        ("make build > //host.invalid/share/o.txt", False, False, False, True),
        ("make build > //host.invalid/share/o.txt", True, True, False, True),
        # The target is one path: its comma does not split it out of the home folder.
        ("make build > //host.invalid/roaming/Smith,John/o.txt", True, False, True, True),
        # Judged after its ``::`` too: PowerShell opens the share a ``FileSystem::`` path names.
        ("make build > FileSystem:://host.invalid/share/o.txt", True, False, False, False),
        # And with its variables read: an unset one is empty.
        ("make build > %NOPE%//host.invalid/share/o.txt", True, False, False, False),
    ],
)
def test_a_granted_commands_redirect_to_a_share_asks(
    windows, monkeypatch, no_profiles, command, attended, mapped, home, granted
):
    """An ``allowedCommands`` grant does not skip the card for a share its redirect opens."""
    monkeypatch.delenv("NOPE", raising=False)
    if mapped:
        windows.drives["Z:"] = "\\\\host.invalid\\share"
    if home:
        windows.profile.home = "\\\\host.invalid\\roaming\\Smith,John"
    event = _kas_builtin_flow(
        "run_command", title="Run Command", kind="execute", raw_input={"command": command}
    )
    event.spec_granted_commands = (allowed_command_pattern("make build"),)
    event.spec_write_cwd = os.path.abspath(os.sep + "proj")  # absolute on any host

    result = _gate(event.title, attended=attended, **hook_gate_kwargs(event))

    if granted:
        assert (result.action, result.tier) == (TOOL_AUTO_APPROVE, "spec-builtin-grant")
    else:
        assert result.action == TOOL_ALLOW, result


@pytest.mark.parametrize(("typed", "granted"), [(True, False), (False, True)])
def test_a_granted_commands_redirect_reads_its_variables_only_in_a_typed_turn(
    windows, monkeypatch, no_profiles, typed, granted
):
    """In a turn a person typed, a redirect whose expansions produce a share keeps the
    prompt; in any other turn it keeps the grant, as on main."""
    monkeypatch.delenv("NOPE", raising=False)
    command = "make build > %NOPE%//host.invalid/share/o.txt"
    event = _kas_builtin_flow(
        "run_command", title="Run Command", kind="execute", raw_input={"command": command}
    )
    event.spec_granted_commands = (allowed_command_pattern("make build"),)
    event.spec_write_cwd = os.path.abspath(os.sep + "proj")

    result = _gate(event.title, typed=typed, **hook_gate_kwargs(event))

    if granted:
        assert (result.action, result.tier) == (TOOL_AUTO_APPROVE, "spec-builtin-grant")
    else:
        assert result.action == TOOL_ALLOW, result


@pytest.mark.parametrize(
    ("targets", "typed", "granted"), [(4, True, True), (40, True, False), (40, False, True)]
)
def test_a_granted_commands_redirects_share_one_text_budget_in_a_typed_turn(
    windows, monkeypatch, no_profiles, targets, typed, granted
):
    """Every redirect target of a granted line shares the line's one text budget: a line
    whose targets make more keeps the prompt in a typed turn, so one gate call stays short;
    in any other turn it keeps the grant, as on main."""
    monkeypatch.setenv("KC_LONG", "C:\\" + "x" * 4000)
    command = "make build" + " <%KC_LONG%" * targets
    event = _kas_builtin_flow(
        "run_command", title="Run Command", kind="execute", raw_input={"command": command}
    )
    event.spec_granted_commands = (allowed_command_pattern("make build"),)
    event.spec_write_cwd = os.path.abspath(os.sep + "proj")

    result = _gate(event.title, typed=typed, **hook_gate_kwargs(event))

    if granted:
        assert (result.action, result.tier) == (TOOL_AUTO_APPROVE, "spec-builtin-grant")
    else:
        assert result.action == TOOL_ALLOW, result


class _Provider:
    """A provider that records how each request was answered."""

    _agent = ""

    def __init__(self) -> None:
        self.approved: list[str] = []
        self.rejected: list[str] = []

    async def approve_tool(self, request_id, **_kw) -> bool:
        self.approved.append(request_id)
        return True

    async def reject_tool(self, request_id, **_kw) -> None:
        self.rejected.append(request_id)

    async def steer(self, *_args, **_kwargs) -> None:
        return None

    def context_usage_pct(self) -> float:
        return 0.0


@pytest.mark.parametrize("approver", [True, False])
def test_a_background_turn_asks_only_when_it_has_an_approver(windows, monkeypatch, approver):
    """A cron turn with its approver waits on it; a turn with none is approved as before."""
    from kiro_crew import llm_helpers, name_grant
    from kiro_crew.llm_helpers import ToolApprovalPolicy
    from kiro_crew.providers.base import EVENT_PERMISSION_REQUEST, LLMEvent

    monkeypatch.setattr("kiro_crew.sel.sel", lambda: MagicMock())
    monkeypatch.setattr(name_grant, "refusal_for_event", AsyncMock(return_value=None))
    asked: list[str] = []

    async def _approve(event) -> bool:
        asked.append(event.request_id)
        return True

    provider = _Provider()
    event = LLMEvent(
        kind=EVENT_PERMISSION_REQUEST,
        title="Read probe.txt",
        request_id="r1",
        tool_kind="read",
        raw_tool_params={"file_path": _SPELLINGS["unc"]},
    )
    approved = asyncio.run(
        llm_helpers._resolve_permission(
            provider,
            event,
            ToolApprovalPolicy.HOOK_BASED,
            HookManager(HooksConfig()),
            on_tool_approval=_approve if approver else None,
            session_key="cron:job-1",
        )
    )

    assert approved is True and provider.approved == ["r1"]
    assert asked == (["r1"] if approver else [])


def test_a_background_turn_judges_a_share_only_as_written(windows, monkeypatch):
    """A cron turn is no turn a person typed: a share that only an expansion produces is
    approved there, as on main."""
    from kiro_crew import llm_helpers, name_grant
    from kiro_crew.llm_helpers import ToolApprovalPolicy
    from kiro_crew.providers.base import EVENT_PERMISSION_REQUEST, LLMEvent

    monkeypatch.setattr("kiro_crew.sel.sel", lambda: MagicMock())
    monkeypatch.setattr(name_grant, "refusal_for_event", AsyncMock(return_value=None))
    monkeypatch.delenv("NOPE", raising=False)
    asked: list[str] = []

    async def _approve(event) -> bool:
        asked.append(event.request_id)
        return True

    line = r"Get-Content \$env:NOPE\host.invalid\share\note.txt"
    assert reads_unfamiliar_share(line, typed=True)  # a turn a person typed asks for it
    provider = _Provider()
    event = LLMEvent(
        kind=EVENT_PERMISSION_REQUEST,
        title=line,
        request_id="r1",
        tool_kind="execute",
        is_shell=True,
        tool_input=json.dumps({"command": line}),
    )
    approved = asyncio.run(
        llm_helpers._resolve_permission(
            provider,
            event,
            ToolApprovalPolicy.HOOK_BASED,
            HookManager(HooksConfig()),
            on_tool_approval=_approve,
            session_key="cron:job-1",
        )
    )

    assert approved is True and provider.approved == ["r1"]
    assert asked == []


def _approver_present() -> bool:
    marker = getattr(hooks, "_APPROVER_PRESENT", None)  # absent on the base
    return bool(marker and marker.get())


@pytest.mark.parametrize(
    ("mode", "with_decider", "asks"),
    [
        (APPROVAL_INTERACTIVE, True, True),
        (APPROVAL_INTERACTIVE, False, False),
        (APPROVAL_AUTO, True, False),
    ],
)
def test_a_channel_turn_asks_only_when_its_user_gets_buttons(mode, with_decider, asks):
    """Only the approval buttons let a person answer a channel turn's request."""
    seen: list[bool] = []

    def _gate(_event):
        seen.append(_approver_present())
        return ""

    async def _decider(_event):
        return True

    script = [
        AcpEvent(
            kind=EVENT_PERMISSION_REQUEST,
            request_id="rq1",
            title="fs_write",
            options=[{"id": "approve"}],
        ),
        AcpEvent(kind=EVENT_COMPLETE, stop_reason="end_turn"),
    ]
    _run_channel_turn(
        _ScriptedProvider(script),
        _RecordingRenderer(),
        approval_mode=mode,
        tool_gate=_gate,
        decider=_decider if with_decider else None,
    )
    assert seen == [asks]


@pytest.mark.parametrize("attended", [True, False])
@pytest.mark.asyncio
async def test_a_sub_agent_or_task_asks_only_with_an_attended_responder(attended):
    """Only an attended responder lets a person answer a sub-agent's or a task's request."""
    seen: list[bool] = []

    class _Gate:
        def judge(self, ask: Ask) -> None:
            seen.append(_approver_present())

    log: list = []
    responder = Scripted(log, "callback", True, attended=attended)
    policy = _policy(log, gate=_Gate(), responders=(responder,))
    await settle(Ask(_permission_event(), RecordingWire(log), "k"), policy)
    assert seen == [attended]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("bot", "timeout", "marked"), [(False, 600.0, 2), (True, 600.0, 1), (False, 0.0, 1)]
)
async def test_a_channel_thread_turn_is_typed_only_from_a_person_whose_prompt_waits(
    monkeypatch, bot, timeout, marked
):
    """A person's thread message starts a typed turn (2); another agent's message, or a
    prompt with no approval time left, which declines at once, has an approver as on main."""
    from test_slack_ladder_held_bot_limit import _rung

    from kiro_crew import mate_held_rules
    from kiro_crew.providers.base import EVENT_PERMISSION_REQUEST, LLMEvent
    from kiro_crew.slack import handler

    monkeypatch.setattr(mate_held_rules, "held_for", lambda *a, **k: [])
    monkeypatch.setattr(handler, "sel", MagicMock())
    monkeypatch.setattr(handler, "_APPROVAL_TIMEOUT", timeout)
    turn = _rung(monkeypatch, "hook")
    turn.from_trusted_bot = bot
    seen: list[object] = []
    verdict = SimpleNamespace(action=TOOL_AUTO_APPROVE, reason="")

    async def _recording_gate(*_args, **_kwargs):
        seen.append(hooks._APPROVER_PRESENT.get())
        return verdict

    monkeypatch.setattr(handler, "run_in_tool_gate_pool", _recording_gate)
    client = MagicMock()
    client.approve_tool = AsyncMock(return_value=True)
    client.reject_tool = AsyncMock()
    event = LLMEvent(kind=EVENT_PERMISSION_REQUEST, title="Run: ls", request_id="r1")

    await handler._answer_permission_request(turn, client, event)

    assert seen == [marked] and type(seen[0]) is int


@pytest.mark.parametrize(
    ("typed", "mode", "marked"),
    [(True, APPROVAL_INTERACTIVE, 2), (False, APPROVAL_INTERACTIVE, 1), (True, APPROVAL_AUTO, 0)],
)
def test_a_channel_turn_driver_marks_a_typed_turn_only_where_its_buttons_wait(typed, mode, marked):
    """A channel's turn driver marks a turn its caller set as a person's own message (2)
    where its approval buttons wait; without that mark the turn has an approver as on
    main (1), and with no buttons none (0)."""
    from kiro_crew.messaging.driver import TurnDriver

    seen: list[object] = []

    def _gate(_event):
        seen.append(hooks._APPROVER_PRESENT.get())
        return "auto_approve"

    async def _decider(_event):
        return False

    script = [
        AcpEvent(kind=EVENT_PERMISSION_REQUEST, request_id="rq1", title="Run: ls"),
        AcpEvent(kind=EVENT_COMPLETE, stop_reason="end_turn"),
    ]
    driver = TurnDriver(
        _ScriptedProvider(script),
        _RecordingRenderer(),
        approval_mode=mode,
        tool_gate=_gate,
        decider=_decider,
    )
    driver.typed_turn = typed
    asyncio.run(driver.run("hello"))

    assert seen == [marked] and type(seen[0]) is int


@pytest.mark.parametrize(
    ("bot", "wait", "typed"), [(False, 600.0, True), (True, 600.0, False), (False, 0.0, False)]
)
def test_a_channel_thread_message_on_the_transport_path_is_typed_only_from_a_person(
    monkeypatch, bot, wait, typed
):
    """The transport path marks a person's thread message whose prompt waits as a typed
    turn, as the native thread handler does; another agent's message, or one whose prompt
    has no approval time left, is not."""
    from slack_transport_dispatch_helpers import (
        _MSG_TS,
        RecordingSlackClient,
        ScriptedProvider,
        _CapturingSessions,
    )

    from kiro_crew.slack import transport_dispatch

    monkeypatch.setattr(transport_dispatch, "_get_default_agent", lambda: "kirocrew")
    monkeypatch.setattr(
        transport_dispatch, "_hydrate_thread_overrides", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(transport_dispatch, "_hydrate_conv_flags", lambda *a, **k: None)
    monkeypatch.setattr(transport_dispatch, "_thread_agents", {})
    monkeypatch.setattr(transport_dispatch, "_APPROVAL_TIMEOUT", None)
    monkeypatch.setattr(
        transport_dispatch,
        "tool_approval_timeout_secs",
        lambda: wait,  # flake-ok: the prompt's approval budget, read once; nothing waits on it
    )
    drivers: list = []

    class _Recorder:
        def __init__(self, *_a, **_kw) -> None:
            drivers.append(self)

        async def run(self, message: str) -> str:
            return "ok"

    monkeypatch.setattr(transport_dispatch, "TurnDriver", _Recorder)
    asyncio.run(
        transport_dispatch.handle_message_transport(
            slack=RecordingSlackClient(),
            sessions=_CapturingSessions(ScriptedProvider([])),
            channel="C1",
            text="hello",
            thread_ts=None,
            msg_ts=_MSG_TS,
            user_id="U_TURN",
            context_builder=None,
            conversation_log=None,
            from_trusted_bot=bot,
        )
    )

    assert drivers, "the transport path never built a driver"
    assert [driver.typed_turn for driver in drivers] == [typed]


@pytest.mark.parametrize("read", _ALL_READS)
def test_off_windows_a_doubled_slash_is_a_local_path(monkeypatch, read):
    monkeypatch.setattr(hooks, "os", _PosixOs())
    monkeypatch.setattr(paths_resolver, "_ON_WINDOWS", False)
    monkeypatch.setattr(platform_compat, "IS_WINDOWS", False)
    monkeypatch.setattr(security, "_resolved_spellings", lambda expanded: {expanded})
    path = "//host.invalid/share/probe.txt"
    judge = (
        (lambda: _grep("//host.invalid/share")) if read == "grep" else (lambda: _READS[read](path))
    )

    result, before = judge(), _as_on_main(monkeypatch, judge)

    assert (result.action, result.read_only) == (before.action, before.read_only)
    assert not share_read_needs_card(path)


def _permission_request(session_id: str) -> JsonRpcMessage:
    return JsonRpcMessage(
        id=7,
        method="session/request_permission",
        params={
            "sessionId": session_id,
            "toolCall": {"toolCallId": "call-1", "kind": "read", "status": "pending"},
            "options": [{"optionId": "allow", "name": "Allow", "kind": "allow_once"}],
        },
    )


def test_each_transport_stamps_the_folder_the_host_started_the_session_in(tmp_path):
    """The gate's project folder is the host's, carried on the event, never the agent's text."""
    client = AcpClient(work_dir=tmp_path / "project")
    client._session_id = "client-session"
    from_client = client._build_permission_event(_permission_request("client-session"))

    runtime = MagicMock(acp_backend="", pid=None, _remote_workspace=None)
    runtime.is_alive = MagicMock(return_value=True)
    runtime.send_notification = AsyncMock()
    handle = AcpSessionHandle("handle-session", asyncio.Queue(), runtime)
    handle._bound_cwd = str(tmp_path / "bound")
    from_handle = handle._build_permission_event(_permission_request("handle-session"))

    assert from_client is not None and from_client.session_cwd == str(tmp_path / "project")
    assert from_handle is not None and from_handle.session_cwd == str(tmp_path / "bound")
    assert hooks.ToolCall.from_event(from_handle).session_cwd == str(tmp_path / "bound")
