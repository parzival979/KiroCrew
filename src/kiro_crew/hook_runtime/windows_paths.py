"""The Windows path screens: UNC shape, the extended-length fold, the trusted-root
probe gate, the read tier's unfamiliar-share test and the drive letters mapped to a
share, OS-layer representability and one link target's normalization.

Composed onto ``kiro_crew.hooks``; see :mod:`kiro_crew.hook_runtime`.
"""

from __future__ import annotations

import ntpath
import os
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from kiro_crew.hooks import (
        _APPROVER_PRESENT,
        _DRIVE_ABS_RE,
        _DRIVE_PREFIX_RE,
        _MAX_SCREENED_PATH_DEPTH,
        _SHARE_TEXT_BUDGET,
        ToolCall,
        _unc_agents_root,
        _unc_data_home_root,
        logger,
        target_paths,
    )


def is_unc_shape(raw: str) -> bool:
    """True for a UNC-shaped path: two leading separators, either style.

    One exception, because Windows ``os.readlink`` returns an ordinary local target in
    EXTENDED-LENGTH form -- ``\\\\?\\C:\\Users\\...`` -- which starts with two separators and
    would otherwise be judged a network share, refusing every local symlink as if it reached a
    host over SMB. A real UNC in that form is ``\\\\?\\UNC\\server\\share``; ``\\\\?\\C:`` is a
    LOCAL drive path. So a ``\\\\?\\`` prefix whose remainder is drive-absolute (``C:\\...``) is
    NOT a share. The distinction is exactly the one the readlink-chain walker already draws
    (``\\\\?\\UNC\\`` -> share, ``\\\\?\\<drive>:`` -> local): ``\\\\?\\UNC\\...`` stays a share,
    and other extended namespaces (``\\\\?\\GLOBALROOT\\...``, ``\\\\?\\Volume{guid}\\...``,
    device paths) stay shaped-as-UNC so they are refused fail-closed rather than admitted as
    local. The fold is case-insensitive because the OS honours the ``UNC`` component that way.

    The NT-namespace prefix ``\\??\\`` gets the same answer: ``\\??\\UNC\\server\\share`` names
    a share and ``\\??\\C:\\...`` a local drive, so only a drive-absolute remainder is local.
    """
    if len(raw) >= 4 and raw[:4] in ("\\\\?\\", "\\??\\"):
        # Extended-length or NT-namespace prefix. A drive-absolute remainder is a plain local
        # path, not a share; ``UNC\...`` and every other namespace remain UNC-shaped (refused).
        return not _DRIVE_ABS_RE.match(raw[4:])
    return len(raw) >= 2 and raw[0] in "\\/" and raw[1] in "\\/"


def unc_root_refused(raw: str) -> bool:
    """Whether a project root names a network share this host must not resolve.

    Windows only: there any two leading separators (``\\\\h\\s``, ``//h/s``,
    ``/\\h\\s``) name a host, and resolving the text opens a connection to it.
    On POSIX a doubled leading slash is an ordinary local path. Three roots stay
    allowed: a WSL distro (``\\\\wsl.localhost\\<distro>``, ``\\\\wsl$\\<distro>``),
    which Windows serves from the local machine; a share under a root this
    gateway writes to (:func:`unc_probe_allowed`); and a share a drive letter of
    this logon session is mapped to, as a folder's project directory admits it
    (``chat_folders_paths._validate_project_dir``): a mapped drive's folder
    resolves to that spelling. The text itself is never resolved; it is judged as
    ``realpath`` normalizes it before opening it, so ``/??/UNC/h/s`` and
    ``/./??/UNC/h/s`` count as the ``\\??\\UNC\\h\\s`` they become. The first call
    resolves and caches the gateway's own trusted roots, so an async caller runs
    it off the loop.
    """
    if os.name != "nt":
        return False
    try:
        raw = ntpath.normpath(raw)
    except ValueError:  # a NUL byte: realpath cannot open the text either
        return False
    if not is_unc_shape(raw):
        return False
    # "\\host\distro\..." splits to ["", "", host, distro, ...].
    parts = raw.split("\\")
    if (
        len(parts) >= 4
        and parts[2].casefold() in ("wsl.localhost", "wsl$")
        and parts[3] not in ("", ".", "..")
    ):
        return False
    if unc_probe_allowed(raw):
        return False
    # A spelling with no "\\server\share" of its own ("\??\UNC\...") matches no mapping.
    share = _share_of(raw)
    return not share or share not in _mapped_shares()


def _fold_extended_length_local(raw: str) -> str:
    r"""Fold a ``\\?\<drive>:\...`` extended-length LOCAL path to plain ``<drive>:\...``.

    Only a DRIVE-absolute remainder is folded. ``\\?\UNC\...`` and every other
    extended namespace (``\\?\GLOBALROOT\...``, ``\\?\Volume{guid}\...``, device
    paths) are returned unchanged, so ``is_unc_shape`` still reports them
    UNC-shaped and the UNC trusted-root gate refuses them fail-closed --
    stripping the prefix there would launder a share (or a kernel object) into a
    local-looking string. The lexical twin of the readlink-target ``\\?\`` fold
    in :func:`validate_file_path`; a cheap string test with no filesystem or
    network I/O.
    """
    if len(raw) >= 4 and raw[:4] == "\\\\?\\" and _DRIVE_ABS_RE.match(raw[4:]):
        return raw[4:]
    return raw


def unc_probe_allowed(raw: str) -> bool:
    """Whether a UNC-shaped path may touch the filesystem on Windows.

    A UNC path names a HOST, so resolving or stat-ing untrusted text
    (``\\\\evil\\share\\x.png`` or ``//evil/share/x.png`` echoed in any message
    or query) makes Windows open an SMB connection to that host -- an outbound
    credential probe the attacker controls. Filesystem access is therefore
    restricted to UNC paths under directories this gateway itself writes to:
    the data home (on a roaming profile the home directory is itself a UNC
    share, the one legitimate source of UNC attachment paths), the temp
    directory (channel-side image staging), and the kiro agents directory
    (``apps.bridges._register_agents`` and ``agent.rebuild_agent_config``
    write the managed specs there -- see ``kiro_agents_dir()``'s docstring;
    on a roaming profile it sits on the same UNC share as the data home, and
    without it every user-level agent spec read is silently refused).
    The comparison is purely lexical (``normpath``/``normcase``) and BOTH
    resolving roots are memoized per configuration (``_unc_data_home_root``,
    ``_unc_agents_root``), so this check never touches the network itself.
    """
    try:
        cand = os.path.normcase(os.path.normpath(raw))
    except (ValueError, OSError):
        return False
    roots: tuple[Path, ...] = (Path(tempfile.gettempdir()),)
    for extra in (_unc_data_home_root(), _unc_agents_root()):
        if extra is not None:
            roots += (extra,)
    for root in roots:
        rootn = os.path.normcase(os.path.normpath(str(root)))
        if not is_unc_shape(rootn):
            continue
        if cand == rootn or cand.startswith(rootn.rstrip("\\/") + os.sep):
            return True
    return False


def _share_text(raw: str) -> str | None:
    r"""*raw* with every ``/`` as ``\`` and a share's namespace spelling as ``\\host\...``.

    After ``\\?\``, ``\??\`` or ``\\.\`` the object namespace's links are followed by
    name alone, case-insensitively: ``Global\`` stays in that namespace and
    ``GLOBALROOT\`` goes to its root, where ``GLOBAL??\``, ``??\`` and ``DosDevices\``
    lead back. ``UNC\`` in the namespace, or a redirector under the root's ``Device\``
    (``Mup``, ``LanmanRedirector``, ``WebDavRedirector``, past any ``;`` parts), opens
    ``\\host\share``. Any other name in the namespace (a drive letter, ``Volume{...}``,
    ``pipe``), ``SystemRoot`` and a disk, pipe, mailslot or null device under ``Device\`` name
    this machine: *raw* comes back unchanged. ``None`` for anything else under the
    root, which no string can place, and for a namespace path with an empty, ``.``,
    ``..`` or dot- or space-ended part: Windows rewrites those parts before opening a
    ``\\.\`` path (``\\.\pipe\..\UNC\h\s`` opens ``\\h\s``). A UNC path's run of
    separators is one, as Windows reads it.
    """
    text = raw.replace("/", "\\")
    if text[:4] not in ("\\\\?\\", "\\??\\", "\\\\.\\"):
        if text[:2] == "\\\\":
            text = "\\\\" + "\\".join(part for part in text[2:].split("\\") if part)
        return text
    if any(
        part in ("", ".", "..") or part[-1] in ". " for part in text[4:].rstrip("\\").split("\\")
    ):
        return None
    rest, at_root = text[4:], False
    while rest:
        name, _, tail = rest.partition("\\")
        name = name.upper()
        if not at_root and name == "UNC":
            return "\\\\" + tail
        if not at_root and name in ("GLOBAL", "GLOBALROOT"):
            rest, at_root = tail, name == "GLOBALROOT"
        elif not at_root:
            break
        elif name in ("GLOBAL??", "??", "DOSDEVICES"):
            rest, at_root = tail, False
        elif name == "SYSTEMROOT":
            break
        elif name != "DEVICE":
            return None
        else:
            device, _, path = tail.partition("\\")
            device = device.upper()
            if device in ("MUP", "LANMANREDIRECTOR", "WEBDAVREDIRECTOR"):
                while path.startswith(";"):
                    path = path.partition("\\")[2]
                return "\\\\" + path
            stem = device.rstrip("0123456789")
            disks = ("HARDDISKVOLUME", "HARDDISKVOLUMESHADOWCOPY", "HARDDISK", "CDROM", "FLOPPY")
            if (stem != device and stem in disks) or device in ("NAMEDPIPE", "MAILSLOT", "NULL"):
                break
            return None
    return text


def _unc_folder_holds(folder: str, cand: str) -> bool:
    """Whether the UNC-shaped *folder* is the normalized *cand* or a folder above it."""
    if not is_unc_shape(folder):
        return False
    text = _share_text(folder)
    if text is None:
        return False
    try:
        root = os.path.normcase(os.path.normpath(text))
    except (ValueError, OSError):
        return False
    return cand == root or cand.startswith(root.rstrip("\\/") + os.sep)


def share_read_needs_card(raw: str, *, project_dir: str = "", tool_path: bool = False) -> bool:
    r"""Whether a read of *raw* asks first on Windows: a network share no place below covers.

    Opening ``\\host\share\...`` (also ``//host/share``, ``\\?\UNC\host\share``,
    ``\??\UNC\host\share`` and the other namespace spellings :func:`_share_text`
    reads) makes Windows sign in to that host, so the read-only tier
    leaves such a read to the approval card instead of approving it. Listing a host
    alone (``\\host``) signs in too, so a read tool's path (*tool_path*) naming one
    asks, unless it is a WSL host or the host of the home folder, of *project_dir* or
    of a share a drive letter is mapped to, when that is a share; a shell word with no
    share does not (``\\s`` is a regex escape in a search pattern). These places keep
    the auto-approval, checked in this order:

    * a folder under :func:`unc_probe_allowed` (the data home, temp, the agents folder);
    * a WSL distro's own files, ``\\wsl.localhost\<distro>`` and ``\\wsl$\<distro>``,
      which this machine serves rather than a host on the network;
    * the user's home folder when it is itself a share (a roaming profile);
    * at or under *project_dir*, the session's own folder as the host holds it;
    * a share a drive letter of this logon session is mapped to (:func:`_mapped_shares`).

    Lexical only: ``normpath``/``normcase`` and the mapped-drive table, never a stat,
    a resolve or an open of *raw*. Off Windows ``//x/y`` is a local path: ``False``.
    """
    if os.name != "nt" or not is_unc_shape(raw):
        return False
    text = _share_text(raw)
    if text is None:
        # An object-namespace path no string can place may reach a share: it asks too.
        return True
    parts = text.split("\\")
    if parts[1] == "??" or parts[2] in ("?", "."):
        # A device or volume namespace (``\\?\Volume{...}``, ``\\.\pipe``) names
        # this machine, not a share: its verdict is the classifier's.
        return False
    if len(parts) < 4 or not parts[2] or not parts[3]:
        # No share (a bare ``//``, one ``\\s`` regex escape, a host alone).
        host = ntpath.normcase(parts[2])
        if not tool_path or host in ("", "wsl.localhost", "wsl$"):
            return False
        known = [share for share in _mapped_shares() if share[:2] == "\\\\"]
        for folder in (os.path.expanduser("~"), project_dir):
            share = _share_text(folder) if is_unc_shape(folder) else None
            known += [ntpath.normcase(share)] if share and share[:2] == "\\\\" else []
        return host not in {share.split("\\")[2] for share in known}
    if (
        len(parts) >= 4
        and parts[2].casefold() in ("wsl.localhost", "wsl$")
        and parts[3] not in ("", ".", "..")
    ):
        return False
    if unc_probe_allowed(text):
        return False
    try:
        cand = os.path.normcase(os.path.normpath(text))
    except (ValueError, OSError):
        return True
    if _unc_folder_holds(os.path.expanduser("~"), cand) or _unc_folder_holds(project_dir, cand):
        return False
    return _share_of(text) not in _mapped_shares()


def _command_words(command: str, bash: bool | None = None) -> list[str]:
    r"""The words of a shell line, each also without an option name or a provider prefix:
    bash's reading of it alone when *bash*, every other reading when *bash* is false.

    The words of each of these readings of the line count, every one reading the line
    itself, where a typographic quote (U+201C to U+201E, U+2018 to U+201B) is a plain
    character, and the two that say so also its ASCII copy, those quotes read as ASCII
    ones:

    * as PowerShell passes them, on the line and on its ASCII copy: ``; | & < > ,`` and
      any space splitting words, a ``"..."`` or ``'...'`` span keeping its spaces in one
      word and an unclosed quote running to the end;
    * on the line alone, the same ``"`` and ``'`` quoting with only ``; | & < > ,``, a
      space, tab, CR or LF splitting words, and once more with only ``"`` quoting and a
      ``^`` outside a ``"`` span dropped (``^^`` keeps one);
    * as cmd.exe passes the line to a program: every CR deleted, ``"`` toggling its quote
      state and ``^x`` outside that state giving ``x`` (a ``^"`` gives a ``"`` that toggles
      nothing); that line then read as the program's argv, ``"`` quoting (an unclosed
      quote running to the end) and only a space or tab splitting words;
    * as bash passes them: ``'...'`` literal, a ``\`` inside ``"..."`` escaping only
      ``$``, a backtick, ``"``, ``\`` and a line break, ``\x`` outside quotes giving ``x``,
      a ``$`` outside quotes right before a quote dropped (``$'...'`` escapes, an
      expansion, are not decoded), and only a space, tab or LF and ``| & ; ( ) < >``
      splitting words, so a CR or a no-break space stays in one; with *bash*, a ``$``
      inside ``"..."`` comes back as ``\x03``, as bash splits nothing it expands there
      (:func:`_resolved_word`), unless the line holds one;
    * with quotes and backticks dropped and ``; | & < > ,`` and any space splitting, on
      the line and on its ASCII copy, so the pieces a shell joins are judged joined and
      cmd.exe's plain ``'`` is read too.

    Each word also counts in the forms :func:`_word_forms` reads.
    """
    plain = command.translate(
        str.maketrans("\u201c\u201d\u201e\u2018\u2019\u201a\u201b", "\"\"\"''''")
    )
    passed: list[str] = []
    for line, quotes, blanks, caret in (
        (command, "\"'", "", False),
        (plain, "\"'", "", False),
        (command, "\"'", " \t\r\n", False),
        (command, '"', " \t\r\n", True),
    ):
        pieces, word, quote, escaped = [], "", "", False
        for char in line:
            if caret and char == "^" and not quote and not escaped:
                escaped = True
                continue
            escaped = False
            if char == quote:
                quote = ""
            elif quote:
                word += char
            elif char in quotes:
                quote = char
            elif (char in blanks if blanks else char.isspace()) or char in ";|&<>,":
                pieces.append(word)
                word = ""
            else:
                word += char
        passed += filter(None, (*pieces, word))
    line, quoted, escaped = "", False, False
    for char in command.replace("\r", ""):
        if escaped:
            line += char
            escaped = False
        elif char == "^" and not quoted:
            escaped = True
        else:
            line += char
            quoted ^= char == '"'
    pieces, word = [], ""
    for index, span in enumerate(line.split('"')):
        if index % 2:
            word += span
        else:
            first, *rest = span.replace("\t", " ").split(" ")
            word += first
            for piece in rest:
                pieces.append(word)
                word = piece
    passed += filter(None, (*pieces, word))
    pieces, word, quote, escaped = [], "", "", False
    marks = bash and "\x03" not in command
    for index, char in enumerate(command):
        if escaped:
            escaped = False
            if quote and char not in '$`"\\\n':
                word += "\\" + char
            elif char != "\n":
                word += char
        elif char == "\\" and quote != "'":
            escaped = True
        elif char == quote:
            quote = ""
        elif quote:
            word += "\x03" if marks and quote == '"' and char == "$" else char
        elif char in "'\"":
            quote = char
        elif char in " \t\n|&;()<>":
            pieces.append(word)
            word = ""
        elif char != "$" or command[index + 1 : index + 2] not in ("'", '"'):
            word += char
    bashed = list(filter(None, (*pieces, word)))
    flat: list[str] = []
    for line in (command, plain):
        for char in "\"'`":
            line = line.replace(char, "")
        for char in ";|&<>,":
            line = line.replace(char, " ")
        flat += line.split()
    chosen = (*flat, *passed, *bashed) if bash is None else bashed if bash else (*flat, *passed)
    return [form for word in dict.fromkeys(chosen) for form in _word_forms(word)]


def _word_forms(word: str) -> list[str]:
    """*word*, and the path its provider prefix or option names.

    A word also counts as the text after its last ``::`` (PowerShell's ``FileSystem::``),
    after the first ``:`` of an option (``-Path:x``, ``/g:x``, PowerShell's en, em and bar
    dashes too), after its first ``=`` (``--file=x``) and, when one of those dashes and a
    character that is not one start it, after those two (``-f//host/share/x``), so an
    option's value is judged as the path it names.
    """
    forms = [word]
    provided = word.rsplit("::", 1)[-1]
    if provided != word:
        forms.append(provided)
    if word[:1] in "-/\u2013\u2014\u2015" and ":" in word:
        forms.append(word.split(":", 1)[1])
    if "=" in word:
        forms.append(word.split("=", 1)[1])
    if word[:1] in "-\u2013\u2014\u2015" and word[1:2] not in "-\u2013\u2014\u2015":
        forms.append(word[2:])
    return forms


def _name_run(text: str, start: int = 0, bash: bool = False) -> str:
    """The characters of a variable name *text* holds from *start*: PowerShell's letters,
    digits, ``_`` and ``?``, or for bash (*bash*) only ASCII letters, digits and ``_``."""
    end = start
    while end < len(text) and (
        (text[end].isascii() and (text[end].isalnum() or text[end] == "_"))
        if bash
        else (text[end].isalnum() or text[end] in "_?")
    ):
        end += 1
    return text[start:end]


def _agent_env() -> dict[str, str]:
    """The environment the agent's shell gets, by upper-cased name: the gateway's own,
    less every name the agent environment scrub removes from an agent child."""
    # Imported here, so this owner's module-scope imports stay downward (the sandbox
    # module, where the scrub's list lives, imports the hooks facade).
    from kiro_crew.sandbox import agent_env_scrub_prefixes

    scrubbed = agent_env_scrub_prefixes()
    return {
        key.upper(): value
        for key, value in os.environ.items()
        if not key.upper().startswith(scrubbed)
    }


def _variable(name: str, env: Mapping[str, str], bash: bool = True, cwd: str = "") -> str | None:
    """The value the shell, bash when *bash* and PowerShell otherwise, reads for the variable
    *name*, or ``None`` for one the gate does not read (it produces empty text).

    PowerShell's ``$env:NAME`` reads *env*, the agent's environment by upper-cased name, and
    so does bash's bare ``$NAME`` spelled in upper case, as Git Bash holds the names it takes
    from Windows; PowerShell's other names are its own variables. ``$HOME`` is the home
    folder and ``$PWD`` the shell's folder: for PowerShell ``.``, as a path under it is a
    relative one; for bash on Windows (Git Bash), which holds both, and ``$TMP``, ``$TEMP``
    and ``$TMPDIR``, as POSIX paths (``/c/Users/u``) and reads them only in upper case, in
    that form, ``$PWD`` the folder *cwd* (with none, not read), so a separator written
    before one makes a share's ``//``. bash's ``$IFS`` is its own default, a space, a tab
    and a line break."""

    def posix(path: str) -> str:
        path = path.replace("\\", "/")
        return "/" + path[0].lower() + path[2:] if path[1:2] == ":" else path

    scope, _, var = name.rpartition(":")
    if scope.lower() == "env" and var:
        return env.get(var.upper())
    if name.lower() == "home":
        home = os.path.expanduser("~")
        return (posix(home) if name == "HOME" else None) if bash else home
    if name.lower() == "pwd":
        return (posix(cwd) if name == "PWD" and cwd else None) if bash else "."
    if not bash or name != name.upper() or name == "_":
        return None
    if name == "IFS":
        return " \t\n"
    value = env.get(name)
    return posix(value) if value and name in ("TMP", "TEMP", "TMPDIR") else value


def _expansion(
    word: str,
    at: int,
    env: Mapping[str, str],
    shell: str = "bash",
    cwd: str = "",
    depth: int = 0,
    room: list[int] | None = None,
) -> tuple[int, str | None] | None:
    """Where the expansion of *shell* (``"bash"``, ``"powershell"`` or ``"cmd"``) that starts at
    index *at* of *word* ends, and the text the gate reads it as producing; ``None`` when none
    starts there. Each shell expands only its own syntax: only cmd.exe ``%`` and ``!``, and
    cmd.exe no ``$``.

    A variable :func:`_variable` reads gives its value, and one it does not read gives empty
    text. An operator on a variable gives the same, the whole value of one it reads and empty
    text for one it does not: cmd.exe's substring or replace (``%NAME:~0,4%``, ``%NAME:a=b%``;
    ``!NAME!`` reads as ``%NAME%``), a ``${...}`` trim, slice or replace, and a PowerShell
    index or call (``$x[0]``, ``$x(1)``). A PowerShell member (``.Name``) of a variable it does
    not read gives empty text, and one of a variable it reads stays as written after the
    value, as inside ``"..."``. bash's default (``${NAME:-text}``, ``-``, ``:=``, ``=``) gives
    its own text where the variable is unset (with ``:``, also empty), and its alternate
    (``:+``, ``+``) gives its text where it is set. A command's or a computation's output
    (``$(...)``), ``$_`` and the other special parameters (``$@``, ``$$``) give empty text: the
    gate does not read them, and never asks because of that. For bash a name is ASCII, and
    ``$env:NAME`` is ``$env`` and the text ``:NAME``. Past eight defaults inside one another, a
    default gives empty text. A default's text past what *room* holds (:func:`_produced`)
    gives ``None`` for the text.
    """
    char = word[at]
    if char in "%!":
        end = word.find(char, at + 1)
        if shell != "cmd" or end <= at + 1:
            return None
        return end + 1, env.get(word[at + 1 : end].partition(":")[0].upper(), "")
    if char != "$" or shell == "cmd" or at + 1 == len(word):
        return None
    bash = shell == "bash"
    opener = word[at + 1]
    if opener == "(":
        close = word.find(")", at + 2)
        return (len(word) if close < 0 else close + 1), ""
    if opener == "{" and not bash:
        close = word.find("}", at + 2)
        end = len(word) if close < 0 else close + 1
        return end, _variable(word[at + 2 : close if close >= 0 else end], env, False, cwd) or ""
    if opener == "{":
        end, level = at + 2, 1
        while end < len(word) and level:
            level += {"{": 1, "}": -1}.get(word[end], 0)
            end += 1
        inner = word[at + 2 : end - 1 if level == 0 else end]
        name = _name_run(inner, 0, True)
        value = _variable(name, env, True, cwd) if name else None
        rest = inner[len(name) :] if name else ""
        colon = rest[:1] == ":"
        operator, text = (rest[1:2], rest[2:]) if colon else (rest[:1], rest[1:])
        held = bool(value) if colon else value is not None
        if (operator in ("-", "=") and not held) or (operator == "+" and held):
            if depth >= 8:
                return end, ""
            produced = _produced(text, env, "bash", cwd, depth=depth + 1, room=room)
            if produced is None:
                return end, None
            return end, produced[0].replace('"', "").replace("'", "")
        return end, "" if operator == "+" else value or ""
    name = _name_run(word, at + 1, bash)
    if not name:
        # the special parameters (``$@``, ``$*``, ``$#``, ``$?``, ``$$``, PowerShell's ``$^``)
        return (at + 2, "") if opener in "@*#?$!-^" else None
    end = at + 1 + len(name)
    if not bash and word[end : end + 1] == ":" and _name_run(word, end + 1):
        name += ":" + _name_run(word, end + 1)
        end = at + 1 + len(name)
    value = _variable(name, env, bash, cwd)
    while not bash:
        if word[end : end + 1] == "." and _name_run(word, end + 1) and value is None:
            end += 1 + len(_name_run(word, end + 1))
        elif word[end : end + 1] in ("[", "("):
            close = word.find("]" if word[end] == "[" else ")", end + 1)
            end = len(word) if close < 0 else close + 1
        else:
            break
    return end, value or ""


def _produced(
    word: str,
    env: Mapping[str, str],
    shell: str,
    cwd: str,
    quoted: frozenset[int] = frozenset(),
    depth: int = 0,
    room: list[int] | None = None,
) -> tuple[str, str] | None:
    """The text *shell* makes of *word* (:func:`_expansion`), and the same text with a ``\\x02``
    for each blank bash splits it at: one in what an expansion outside ``"..."`` (an index
    *quoted* does not hold) produces. *room*, a one-item list of the characters of expanded
    text the caller has left, is spent by each expansion's text; ``None`` once it runs out."""
    whole: list[str] = []
    parted: list[str] = []
    at = 0
    while at < len(word):
        found = _expansion(word, at, env, shell, cwd, depth, room) if word[at] in "$%!" else None
        if found is None:
            whole.append(word[at])
            parted.append(word[at])
            at += 1
            continue
        end, text = found
        if room is not None and text is not None:
            room[0] -= len(text)
        if text is None or (room is not None and room[0] < 0):
            return None
        whole.append(text)
        split = shell == "bash" and at not in quoted
        parted.append("".join("\x02" if c.isspace() else c for c in text) if split else text)
        at = end
    return "".join(whole), "".join(parted)


def _resolved_word(
    word: str,
    shell: str,
    cwd: str,
    marked: bool = False,
    env: Mapping[str, str] | None = None,
    room: list[int] | None = None,
) -> tuple[str, ...] | None:
    r"""The text *shell* (``"bash"``, ``"powershell"`` or ``"cmd"``) produces for *word*, each
    expansion of its syntax read as :func:`_expansion` reads it with the agent's environment
    (:func:`_agent_env`, or *env* when given) and *cwd* the shell's folder, and for bash also each word the blanks
    of what an expansion outside ``"..."`` produces split it into, as bash splits that text.
    A variable the agent sets on an earlier line is not followed: it reads as empty.

    A NUL stands for a ``$`` no shell expands (:func:`_quoted_dollars_literal`) and comes
    back as ``$``, as does, in the bash reading of a *marked* word, a ``\x03``, its ``$``
    inside ``"..."`` (:func:`_command_words`), where bash splits nothing it expands. ``None``
    when its expansions make more text than *room* holds (:func:`_produced`).
    """
    quoted: frozenset[int] = frozenset()
    if marked and shell == "bash" and "\x03" in word:
        quoted = frozenset(index for index, char in enumerate(word) if char == "\x03")
        word = word.replace("\x03", "$")
    if not any(char in word for char in "$%!"):
        return (word.replace("\x00", "$"),)
    produced = _produced(word, _agent_env() if env is None else env, shell, cwd, quoted, room=room)
    if produced is None:
        return None
    whole, parted = produced
    fields = [field.replace("\x00", "$") for field in parted.split("\x02") if field]
    return tuple(dict.fromkeys((whole.replace("\x00", "$"), *fields)))


def _single_quoted(line: str, escape: str, ansi: bool) -> set[int]:
    r"""The indexes of *line* a shell reads inside a ``'...'`` span, where it expands nothing.

    *escape* escapes the next character outside such a span (PowerShell's backtick,
    bash's ``\``), ``"`` opens and closes a span that does expand, and with *ansi*
    bash's ``$'...'`` span takes ``\`` escapes too. The reading stops at a line break
    inside a span and at a ``#`` outside one that does not follow a letter or digit, which
    may start a comment (``C#`` does not): only the spans that closed before count.
    """
    inside: set[int] = set()
    span: list[int] = []
    quote, escaping, ansi_span, escaped = "", False, False, -1
    for index, char in enumerate(line):
        if escaping:
            escaping, escaped = False, index
        elif quote and char in "\r\n":
            break
        elif quote == "'":
            if ansi_span and char == "\\":
                escaping = True
            elif char == "'":
                inside.update(span)
                quote, span = "", []
            else:
                span.append(index)
        elif char == escape:
            escaping = True
        elif quote:
            quote = "" if char == '"' else quote
        elif char == "#" and not line[index - 1 : index].isalnum():
            break
        elif char in "'\"":
            quote = char
            ansi_span = ansi and line[index - 1 : index] == "$" and escaped != index - 1
    return inside


def _quoted_dollars_literal(command: str) -> str:
    r"""*command* with each ``$`` that PowerShell (its typographic quotes too) and bash
    both read inside a ``'...'`` span, where neither expands it, as a NUL; cmd.exe
    expands no ``$``. Unchanged when *command* holds a NUL of its own."""
    if "$" not in command or "\x00" in command:
        return command
    plain = command.translate(
        str.maketrans("\u201c\u201d\u201e\u2018\u2019\u201a\u201b", "\"\"\"''''")
    )
    literal = _single_quoted(plain, "`", False) & _single_quoted(command, "\\", True)
    return "".join(
        "\x00" if char == "$" and index in literal else char for index, char in enumerate(command)
    )


def shell_word_needs_card(
    word: str,
    *,
    project_dir: str = "",
    shell: str | None = None,
    marked: bool = False,
    env: Mapping[str, str] | None = None,
    room: list[int] | None = None,
) -> bool:
    """Whether a shell *word* names a share :func:`share_read_needs_card` asks for: as written,
    or in the text it produces with the variables it names read as *shell* reads them, or with
    no *shell* as any of bash, PowerShell and cmd.exe does (:func:`_resolved_word`). Each such
    text counts also as its shell passes it on: cmd.exe's in the readings of
    :func:`_command_words`, as it parses a line after it expands it, and the others' in the
    forms :func:`_word_forms` reads, or, for a text holding a ``"`` (a value with one), in
    those readings too, as a program's own parser may split it at its quotes and blanks. An
    expansion the gate cannot read never asks by itself. The expanded text read has a
    budget, *room* (a one-item list the words of one line share, :data:`_SHARE_TEXT_BUDGET`
    characters when not given): a word whose expansions make more than is left asks, so
    one gate call stays short and small however often a line repeats a long value. *env* is
    the environment read (:func:`_agent_env` when not given). With *marked* a ``\\x03`` in
    *word* is bash's ``$`` inside ``"..."``, as :func:`_command_words` marks it on a line
    that holds none of its own. Windows only."""
    if os.name != "nt":
        return False
    written = word.replace("\x00", "$")
    env = _agent_env() if env is None else env
    room = [_SHARE_TEXT_BUDGET] if room is None else room
    for reading in (shell,) if shell else ("bash", "powershell", "cmd"):
        shown = written.replace("\x03", "$") if reading == "bash" and marked else written
        resolved = _resolved_word(word, reading, project_dir, marked, env, room)
        if resolved is None:
            return True
        texts = [shown]
        for text in resolved:
            if text != shown:
                split = reading == "cmd" or '"' in text
                texts += _command_words(text, False) if split else _word_forms(text)
        if any(
            share_read_needs_card(text, project_dir=project_dir) for text in dict.fromkeys(texts)
        ):
            return True
    return False


def reads_unfamiliar_share(
    command: str | None,
    raw_params: object = None,
    *,
    project_dir: str = "",
    typed: bool = False,
) -> bool:
    """Whether a read call names a share :func:`share_read_needs_card` asks for.

    A shell call is judged by the words of *command*; any other call by the paths
    ``target_paths`` reads from *raw_params* (a truncated scan is judged by the
    paths it found). With *typed*, for a turn a person typed whose card can reach them
    (:func:`approver_present`), a shell call is judged also by the text its expansions
    produce (:func:`shell_word_needs_card`): the words of bash's reading as bash produces
    them, the others' as PowerShell and as cmd.exe do, and the whole line as cmd.exe does
    before it splits it, with a ``$`` that both PowerShell and bash quote read as written
    (:func:`_quoted_dollars_literal`), the line's words sharing one environment read and one
    budget of expanded text; and a read tool's path naming a host alone counts. Windows only.
    """
    if os.name != "nt":
        return False
    if command:
        if any(
            share_read_needs_card(word, project_dir=project_dir) for word in _command_words(command)
        ):
            return True
        if not typed:
            return False
        literal = _quoted_dollars_literal(command)
        marked = "\x03" not in literal  # :func:`_command_words` marks bash's quoted ``$``
        env, room = _agent_env(), [_SHARE_TEXT_BUDGET]  # one of each for the whole line
        return shell_word_needs_card(
            literal, project_dir=project_dir, shell="cmd", env=env, room=room
        ) or any(
            shell_word_needs_card(
                word, project_dir=project_dir, shell=shell, marked=marked, env=env, room=room
            )
            for shell in ("powershell", "cmd", "bash")
            for word in _command_words(literal, shell == "bash")
        )
    paths = target_paths(raw_params if isinstance(raw_params, Mapping) else None)
    return any(
        share_read_needs_card(path, project_dir=project_dir, tool_path=typed) for path in paths
    )


def share_read_asks(call: ToolCall, command: str | None = None) -> bool:
    """Whether the read-only tier leaves a Windows share read to the card.

    Where a person can answer (:func:`approver_present`), a Windows read of a share no
    exemption covers (:func:`reads_unfamiliar_share`, with the session's own folder)
    gets what an unproven call of its shape gets: the card, never a refusal; in a turn a
    person typed, also one whose expansions produce such a share. A shell
    call is judged by its recovered *command*, any other call by its params. Outside
    ``approver_present``, where nobody can answer and a withheld approval is a
    refusal, the tier judges the read as before.
    """
    present = _APPROVER_PRESENT.get()
    return present > 0 and reads_unfamiliar_share(
        command, call.raw_params, project_dir=call.session_cwd, typed=present > 1
    )


def _share_of(raw: str) -> str:
    """The case-folded ``\\\\server\\share`` a UNC-shaped *raw* starts with, lexically."""
    try:
        drive = ntpath.splitdrive(ntpath.normpath(raw))[0]
    except ValueError:  # a NUL byte in the path
        return ""
    if drive[:8].upper() == "\\\\?\\UNC\\":
        drive = "\\\\" + drive[8:]
    return ntpath.normcase(drive)


def _mapped_shares() -> frozenset[str]:
    """The case-folded ``\\\\server\\share`` of every drive letter mapped to a share.

    A drive linked below a share's top folder counts as that share.
    """
    return frozenset(_share_of(remote) for remote in _mapped_drives().values())


def _mapped_drives() -> dict[str, str]:
    """Each drive letter (``Z:``) linked to a network name, and that name.

    Windows only. ``WNetGetConnectionW`` reads the name each drive letter of this
    logon session is linked to (a remembered drive that is not connected answers an
    error, not a reconnect). Unreadable: none.
    """
    if os.name != "nt":
        return {}
    try:
        import ctypes
        from ctypes import wintypes

        mpr = ctypes.WinDLL("mpr", use_last_error=True)  # type: ignore[attr-defined]
        get = mpr.WNetGetConnectionW
        get.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
        get.restype = wintypes.DWORD
        drives = {}
        for root in getattr(os, "listdrives")():
            size = wintypes.DWORD(1024)
            remote = ctypes.create_unicode_buffer(size.value)
            if get(root[:2], remote, ctypes.byref(size)) == 0 and remote.value:
                drives[root[:2]] = remote.value
        return drives
    except Exception:  # noqa: BLE001 - an unreadable table maps nothing
        logger.debug("mapped drive letters unreadable", exc_info=True)
        return {}


def _is_representable_path(raw: str) -> bool:
    """Can the OS path layer represent this string at all?

    ``realpath``/``lstat`` raise on a string the filesystem cannot carry:
    ``ValueError`` for an embedded NUL, and ``UnicodeEncodeError`` (a
    ``ValueError`` subclass) for a lone surrogate the platform's own error
    handler cannot round-trip. Callers of :func:`validate_file_path` treat only
    ``None`` as a refusal, so such a path reached ``validate_file_path``'s resolution and
    surfaced from the dashboard file handlers as an uncaught HTTP 500 rather than
    the 400 it is.

    Scoped to strings that are genuinely unrepresentable, and nothing else. This
    is a SHARED chokepoint -- ``safe_read_file_bytes_nolink`` routes through it,
    and its callers include diagnostics that deliberately enumerate a file whose
    name holds a control character in order to report on it (an agent-writeable
    directory can contain one, and the reporting layer escapes the name for
    display). Refusing a broader class here would turn such a report into "could
    not be compared" and so suppress the finding it exists to make. A path whose
    control characters must be refused is refused by the boundary that receives
    it, not here: see ``_validate_dashboard_path`` in the dashboard file
    handlers. Only NUL is refused here, because no file can be named with one, so
    no consumer loses a real name.

    Nor is this "refuse anything a sanitizer would alter". A canonically
    decomposed name is the form macOS stores and a name may legally end in a
    space; both differ from their sanitized form and both resolve correctly.

    The encoding attempt is the discriminator rather than a character list,
    because it asks the question the syscall will ask: it accepts a surrogate the
    platform's own error handler round-trips -- ``surrogateescape`` for a POSIX
    name holding non-UTF-8 bytes, ``surrogatepass`` for an unpaired surrogate in
    a legal NTFS name -- and rejects one it cannot. Both the encoding and the
    error handler are read from ``sys``, which is what makes this the same
    operation as ``os.fsencode`` on every platform rather than only on POSIX.
    ``sys`` rather than ``os`` because ``hooks.os`` -- the ``os`` this function
    reads -- is substituted wholesale by tests exercising the Windows gates, and a
    check a stub can silently remove is not a check.
    """
    if "\x00" in raw:
        return False
    try:
        raw.encode(sys.getfilesystemencoding(), sys.getfilesystemencodeerrors())
    except (UnicodeError, ValueError):
        return False
    return True


def _normalize_windows_link_target(link_path: str, raw_target: str) -> str | None:
    r"""Normalize one Windows link target without traversing through the link.

    The return value is safe to screen as a new path. Untrusted UNC targets,
    ambiguous drive/root-relative targets, and extended device namespaces are
    refused before any filesystem probe can follow them.
    """
    target = raw_target
    if target[:8].upper() == "\\\\?\\UNC\\":
        target = "\\\\" + target[8:]
    elif target.startswith("\\\\?\\"):
        if not _DRIVE_ABS_RE.match(target[4:]):
            return None
        target = target[4:]

    if is_unc_shape(target):
        if not unc_probe_allowed(target):
            return None
    elif _DRIVE_ABS_RE.match(target):
        pass
    elif target[:1] in "\\/" or _DRIVE_PREFIX_RE.match(target):
        return None
    else:
        target = os.path.normpath(os.path.join(os.path.dirname(link_path), target))

    if target.count("\\") + target.count("/") > _MAX_SCREENED_PATH_DEPTH:
        return None
    return target
