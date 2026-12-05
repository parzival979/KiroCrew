"""The self-protection kill floor's read of the pager a ``git grep`` opens.

``git grep`` runs a pager over its matches (``-O``, a ``-c core.pager`` /
``pager.grep``, ``GIT_PAGER`` / ``PAGER``), a command no argv position shows. The
kill floor (``argv_floor_self._self_kill_span``) asks this module whether one of
those pagers kills the product. The pagers are read by the git/tar floor's own
extractor, ``argv_floor_git_grammar._git_grep_pagers``, so both floors read git
grep's options with one function (the git/tar floor reads ``-c`` and the environment
itself); this module only walks a frame's commands to it and judges each pager with
the kill floor itself, read through ``argv_floor`` as the deny gate reads it. A ``git``
word counts only where its command runs it, as the Windows by-name kill reader reads
command position (``argv_rules._program_index``). Not an owner of the argv floor: it
imports ``argv_floor_self``, which reaches it through a call-time import, as it reaches
``self_kill_scratch_var``.
"""

from __future__ import annotations

from collections.abc import Iterator

from . import argv_floor as _argv_floor
from . import argv_floor_self as _self_floor
from .argv_floor_git_grammar import _git_grep_pagers, _git_verb_at
from .argv_floor_git_tar_parallel import _unmasked
from .argv_floor_git_tar_programs import _git_tar_verbs
from .argv_floor_ssh_words import _env_assignment
from .argv_rules import _program_index
from .call_views import substitution_budget
from .shell_normalizer import _CONTROL_OPERATOR_RE, _ends_argv
from .shell_normalizer_redirects import _ARRAY_ASSIGN_RE, _ARRAY_EXPAND_RE, _array_elements

_SEPARATORS = (";", "&", "|", "\n", "&&", "||")


def git_grep_pager_kills(view: str) -> bool:
    """Whether a ``git grep`` in the kill floor's *view* opens a pager that kills the product.

    *view* is the floor's here-document view with every body it can place blanked
    (``_heredoc_data_view`` with ``every_program``), so no body is read. Each distinct
    pager is charged to the gate call's substitution budget before it is read; past the
    budget the read stops and the gate refuses on the spent budget.
    """
    asked: "set[str]" = set()
    for _source, frame in _self_floor._self_frames(view):
        for pager in _frame_grep_pagers(frame):
            if not pager or pager in asked:
                continue
            asked.add(pager)
            if not substitution_budget(("git grep pager", pager))(len(pager)):
                return False
            if _self_floor._self_floor_can_fire(pager) and _argv_floor._is_self_kill(pager):
                return True
    return False


def _frame_grep_pagers(words: "list[str]") -> "Iterator[str]":
    """The pagers (``_git_grep_pagers``) of every ``git grep`` in one kill-floor frame.

    *words* is the frame's lower-cased word list. A command ends at a :func:`_boundary`,
    and the text after a separator glued inside a word starts the next command
    (``f;git``, ``>f;git``, ``src&&git``, ``f;GIT_PAGER=x``); a word ``_argv_programs``
    ends no more than that (``_ends_argv``: a comment, an empty word, ``(``, ``{``) ends
    the read of the environment only. The extractor stops only at a separator word, so
    it reads on past a quoted ``-e '*;'``. The ``NAME=value`` words before a ``git``
    word are its environment and git's global options give the overrides. A ``git``
    word is read only at its command's run position (:func:`_run_positions`), so one
    behind another word (``echo git grep``, ``foo git grep``, a ``Running:`` title,
    ``echo x # git grep``) is an argument, and a command is read up to its first
    ``git grep``. Each word is read once: a ``git`` word
    an earlier verb search passed (``git -c a;git grep``) would find the same verb, and a
    ``git grep`` whose verb an earlier read passed adds only its environment and overrides.
    """
    if not any("grep" in word for word in words):
        return
    found = _array_elements(words) if any(map(_ARRAY_EXPAND_RE.match, words)) else {}
    arrays = {name: kept for name, elements in found.items() if (kept := _read_elements(elements))}
    expanded = _expanded(words, arrays) if arrays else words
    env: "dict[str, list[str]]" = {}
    done = False
    # The current command's first index, its first word when that is the text after a
    # glued separator, and its run positions, read at its first ``git`` word.
    start, head, runs = 0, None, None
    # The words up to the last verb search's verb, and past the last extractor read.
    scanned = read = 0

    def _words_after(index: int) -> "Iterator[str]":
        nonlocal read
        for k in range(index + 1, len(expanded)):
            read = k + 1
            yield expanded[k]

    for at, word in enumerate(expanded):
        pieces = _boundary(word)
        if pieces is not None:
            env, done, runs = {}, False, None
            start, head = (at, pieces[-1]) if pieces[-1] else (at + 1, None)
            if head is None:
                continue
            word = head
        elif _env_assignment(_unmasked(word)) is None and _ends_argv(word):
            env, done = {}, False
            continue
        if done:
            continue
        assignment = _env_assignment(_unmasked(word))
        if assignment is not None:
            env.setdefault(assignment[0], []).append(assignment[1])
        elif at >= scanned and _git_tar_verbs(word)[0]:
            if runs is None:
                runs = _run_positions(expanded, start, expanded[start] if head is None else head)
            if at - start not in runs:
                continue
            index, verb, overrides = _git_verb_at(expanded, start=at + 1)
            scanned = index
            if _unmasked(verb).lower() == "grep":
                done = True
                rest = () if index < read else _words_after(index)
                yield from _git_grep_pagers("grep", rest, overrides, env)


def _run_positions(words: "list[str]", start: int, head: str) -> "set[int | None]":
    """Where the program of the command *head* opens at *start* in *words* may sit,
    counted from *start*, as ``argv_rules._program_index`` reads command position:
    assignments, keywords and the wrappers of ``argv_rules._WRAPPERS`` stepped over. The
    words are lower-cased, so a wrapper's one-letter options are read as written and
    upper-cased (``sudo -H`` takes no value and ``sudo -h`` one; ``xargs -P`` and
    ``env -C`` take one), and either reading's program counts. The words of an array
    literal (``a=(x git grep)``, read to its first ``)``) are its elements, and a
    subshell or function opener (``(``, ``f(){``) opens the command after it: both are
    read as the empty words the reader steps over. A comment (``#``) is read as a
    program, so nothing after it is one."""
    command = [head]
    for k in range(start + 1, len(words)):
        if _boundary(words[k]) is not None:
            break
        command.append(words[k])
    opened = False
    for at, word in enumerate(command):
        if opened:
            opened, command[at] = ")" not in word, ""
        elif literal := _ARRAY_ASSIGN_RE.match(word):
            opened = ")" not in literal.group(2)
        elif _env_assignment(_unmasked(word)) is None and _ends_argv(word) and word[:1] != "#":
            command[at] = ""
    upper = [word.upper() if len(word) == 2 and word[0] == "-" else word for word in command]
    return {_program_index(command, command), _program_index(command, upper)}


def _boundary(word: str) -> "list[str] | None":
    """How *word* ends a command, as :func:`_frame_grep_pagers` reads one: None when it
    does not, else its pieces split at the separators glued in it, the last of which
    opens the next command (empty when nothing follows). A separator word ends one, and
    so does a word that is no assignment and carries a ``;`` or ``|`` (``f;git``) or a
    ``&&`` (``src&&git``), the operators ``argv_rules._expand_glued_boundaries`` splits
    out of a word; a lone ``&`` stays in it, as there (``2>&1``)."""
    if word in _SEPARATORS:
        return [""]
    if _env_assignment(_unmasked(word)) is not None:
        return None
    if (_ends_argv(word) and _CONTROL_OPERATOR_RE.search(word)) or "&&" in word:
        return _CONTROL_OPERATOR_RE.split(word)
    return None


def _steers(element: str) -> bool:
    """Whether an array element can read to the extractor as more than an operand: an
    option, an assignment or a ``-c`` value (``=``), a ``git`` word, the verb ``grep``,
    or a separator."""
    word = _unmasked(element)
    return (
        word.startswith("-")
        or "=" in word
        or word == "grep"
        or bool(_git_tar_verbs(word)[0])
        or _ends_argv(word)
        or _CONTROL_OPERATOR_RE.search(word) is not None
    )


def _read_elements(elements: "list[str]") -> "list[str]":
    """The elements a use of an array is read as: each one that :func:`_steers`, and the
    first of each run of the others, since a run of operands reads to the extractor as
    one operand does. Empty when none steers: such a use reads as its literal word does,
    so it is neither expanded nor charged."""
    kept: "list[str]" = []
    run = steered = False
    for element in elements:
        steers = _steers(element)
        if steers or not run:
            kept.append(element)
        run, steered = not steers, steered or steers
    return kept if steered else []


def _expanded(words: "list[str]", arrays: "dict[str, list[str]]") -> "list[str]":
    """*words* with each array use after a ``git`` word at its command's run position
    (:func:`_run_positions`; ``"${a[@]}"``, alone or with a separator glued after it,
    which becomes its own word) replaced by the elements of
    the frame's literal ``a=(...)``, as :func:`_read_elements` reads them. A frame's
    uses are charged together, once per frame, to the gate call's substitution budget,
    for the elements they insert, as the variable resolver charges a frame's ``$p``
    uses; past it no use is expanded. Only a separator word ends the ``git`` command
    here, so a quoted ``-e 'a;b'`` before the use keeps it in.
    """
    costs = {
        name: sum(len(element) + 1 for element in elements) for name, elements in arrays.items()
    }
    # Each expanded use's position, its array and the words of the separator glued after it.
    uses: "dict[int, tuple[str, list[str]]]" = {}
    in_git = False
    # The current command's first index and word and its run positions, as the frame read has them.
    start, head, runs = 0, None, None
    for at, word in enumerate(words):
        if word in _SEPARATORS:
            in_git, start, head, runs = False, at + 1, None, None
            continue
        match = _ARRAY_EXPAND_RE.match(word) if in_git else None
        rest = word[match.end() :] if match else ""
        # The use alone, or a separator glued after it (``&>`` is a redirection).
        glued = rest[:1] in "|;" or (rest[:1] == "&" and rest[1:2] != ">")
        if match and glued and arrays.get(match.group(1)):
            tail: "list[str]" = []
            if rest:
                separator = rest[:2] if rest[:2] in ("&&", "||") else rest[:1]
                remainder = rest[len(separator) :]
                tail = [separator, remainder] if remainder else [separator]
                # The command the tail's last piece opens (``&&x&& git``: the next word's).
                after = (_boundary(remainder) or [remainder])[-1]
                in_git = bool(after) and _git_tar_verbs(after)[0]
                start, head, runs = (at, after, None) if after else (at + 1, None, None)
            uses[at] = (match.group(1), tail)
            continue
        pieces = _boundary(word) or [word]
        if len(pieces) > 1:
            start, head, runs = (at, pieces[-1], None) if pieces[-1] else (at + 1, None, None)
        if not in_git and _git_tar_verbs(pieces[-1])[0]:
            if runs is None:
                runs = _run_positions(words, start, words[start] if head is None else head)
            in_git = at - start in runs
    total = sum(costs[name] for name, _tail in uses.values())
    if not (uses and substitution_budget(("git grep array", tuple(words)))(total)):
        return words
    expanded: "list[str]" = []
    for at, word in enumerate(words):
        if at not in uses:
            expanded.append(word)
            continue
        name, tail = uses[at]
        expanded += arrays[name] + tail
    return expanded
