"""The self-protection kill floor reads the pager a ``git grep`` opens.

``git grep`` runs a pager over its matches: ``-O`` / ``--open-files-in-pager``, a
``-c core.pager=`` / ``-c pager.grep=`` global option, or ``GIT_PAGER`` / ``PAGER`` in
its environment. The kill floor reads those pagers with the git/tar floor's own
extractor, ``argv_floor_git_grammar._git_grep_pagers``, and refuses a ``git grep``
whose pager kills the product. What the read leaves out is a stated limit
(``docs/system-specs/modules/security.md``) and is allowed as it is on main.
"""

from __future__ import annotations

import importlib
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from denied_commands_security_helpers import _interpreter_work, _linear_work

from kiro_crew import security
from kiro_crew.security import (
    argv_floor_self,
    argv_floor_self_python,
    call_views,
    shell_commands,
    shell_normalizer_redirects,
)
from kiro_crew.security.argv_floor_git_grammar import _git_grep_pagers, _git_verb_at

# Assembled from parts so no literal kill command appears in this file.
_K = "pk" + "ill"
_TARGET = "kiro" + "crew"
_FILE = "src/kiro_crew/x.py"
_CMD = f"{_K} -f {_TARGET}"


def _pager() -> Any:
    # Imported when a test runs, so the tables above still run where the module is absent.
    return importlib.import_module("kiro_crew.security.self_kill_git_pager")


def _reason(cmd: str) -> str:
    return security.is_denied(cmd) or ""


def _is_kill(cmd: str) -> bool:
    return "self-protection-" + "kill" in _reason(cmd)


@pytest.mark.parametrize(
    "cmd",
    [
        # The issue's forms 2 to 5.
        f"git grep -nO'{_CMD} #' -e '*;' -- {_FILE}",
        f"git -c core.pager='{_CMD}' grep -e '*;' -- {_FILE}",
        f"GIT_PAGER='{_CMD}' git grep -e '*;' -- {_FILE}",
        f"a=('-O{_CMD} #'); git grep \"${{a[@]}}\" -e '*;' -- {_FILE}",
        # The other pager sources and spellings.
        f"PAGER='{_CMD}' git grep -e x -- {_FILE}",
        f"git -c pager.grep='{_CMD}' grep -e x -- {_FILE}",
        f"git -c Core.Pager='{_CMD}' grep -e x -- {_FILE}",
        f"git grep -e x --open-files-in-pager='{_CMD}' -- {_FILE}",
        f"a=(-n '-O{_CMD} #'); git grep \"${{a[@]}}\" -e x -- {_FILE}",
        # Wrappers and nested shells.
        f"sudo -H git grep -nO'{_CMD}' -e x -- {_FILE}",
        f"sudo -u git git grep -nO'{_CMD}' -e x -- {_FILE}",
        f"env -C . git grep -nO'{_CMD}' -e x -- {_FILE}",
        f"env GIT_PAGER='{_CMD}' git grep -e x -- {_FILE}",
        f"xargs -P 4 git grep -nO'{_CMD}' -e x -- {_FILE}",
        f"bash -c \"git grep -nO'{_CMD}' -e x -- {_FILE}\"",
        f"( git grep -nO'{_CMD}' -e x -- {_FILE} )",
        f"f(){{ git grep -nO'{_CMD}' -e x -- {_FILE}; }}",
        # A quoted separator in a pattern before the pager is one word, not a boundary.
        f"git grep -e 'a;b' -nO'{_CMD} #' -- {_FILE}",
        f"git grep -e 'a|b' -nO'{_CMD} #' -- {_FILE}",
        f"git grep -e 'a;' -nO'sh -c \"{_CMD}\"' x",
        f"a=('-O{_CMD} #'); git grep -e 'a;b' \"${{a[@]}}\" -- {_FILE}",
        # Program names in another case or with the Windows suffix.
        f"GIT grep -nO'{_CMD}' -e x -- {_FILE}",
        f"git.exe grep -nO'{_CMD}' -e x -- src",
        # A separator glued to a word ends its command, a ``&&`` too, so a later
        # ``git grep`` is read, and one glued after an array use is its own word.
        f"git grep -e x -- {_FILE}; git grep -nO'{_CMD} #' -e y -- {_FILE}",
        f"git grep -e x -- {_FILE};git grep -nO'{_CMD} #' x",
        f"git grep -e x -- {_FILE}; GIT_PAGER='{_CMD}' git grep -e y -- {_FILE}",
        f"git grep -e x -- {_FILE};GIT_PAGER='{_CMD}' git grep -e y -- {_FILE}",
        f"cat >f;git grep -nO'{_CMD} #' x",
        f"cat 2>/dev/null;git grep -nO'{_CMD} #' x",
        f"a=('-O{_CMD} #'); git grep \"${{a[@]}}\"; echo",
        f"a=('-O{_CMD} #'); git grep -e x \"${{a[@]}}\"|cat",
        f"a=('-O{_CMD} #'); git grep -e x \"${{a[@]}}\"&&echo",
        f"a=('-O{_CMD} #'); cat >f;git grep \"${{a[@]}}\" x",
        f"cd src&&git grep -nO'{_CMD}' -e x -- {_FILE}",
        f"cd src&& sudo git grep -nO'{_CMD}' -e x -- {_FILE}",
        f'a=(-n); b=(\'-O{_CMD} #\'); git grep "${{a[@]}}"&& git grep "${{b[@]}}" x',
        f'a=(-n); b=(\'-O{_CMD} #\'); git grep "${{a[@]}}"&&true&& git grep "${{b[@]}}" x',
        # A here-document body is blanked, not the commands around it; a body the
        # shell expands, or one the reader may close elsewhere than bash, is read.
        f"cat <<'EOF' > f\nx\nEOF\ngit grep -nO'{_CMD} #' x",
        f"git grep -nO'{_CMD} #' -f - x <<'EOF'\npattern\nEOF",
        f"git commit -F - <<'EOF'\nfix\nEOF\ngit grep -nO'{_CMD} #' x",
        f"cat <<EOF\n$(git grep -nO'{_CMD} #' x)\nEOF",
        f"x=$(:<<E\nE)\ngit grep -nO'{_CMD} #' x",
        f"x=`:<<E\nE`\ngit grep -nO'{_CMD} #' x",
    ],
)
def test_a_git_grep_whose_pager_kills_the_product_is_refused(cmd: str) -> None:
    assert _is_kill(cmd), _reason(cmd)


@pytest.mark.parametrize(
    "cmd",
    [
        # Form 1: git parses grep with KEEP_DASHDASH | STOP_AT_NON_OPTION, so a word
        # after ``--`` is a pathspec and no pager runs.
        f"git grep -e x -- {_FILE} -O'{_CMD} #'",
        f"git grep -n {_K} -- {_FILE}",
        f"git grep -e '{_CMD}' -- src",
        f"git grep -nO'less' -e x -- {_FILE}",
        f"git -c core.pager=less grep -e x -- {_FILE}",
        f"GIT_PAGER=cat git grep -e x -- {_FILE}",
        f"PAGER='less -R' git grep -e x -- {_FILE}",
        # A ``git`` behind another word is that word's argument, as on main: a data
        # consumer's, an unknown program's, the hook's ``Running:`` title's and a wrapper
        # option's value (``sudo -u git grep`` runs ``grep``), an array literal's
        # element, and a word after an empty word, a ``{``, a comment or a quoted ``&``.
        f"echo git grep -nO'{_CMD}'",
        f"foo git grep -nO'{_CMD}' -e x -- {_FILE}",
        f"Running: echo git grep -nO'{_CMD}'",
        f"sudo -u git grep -nO'{_CMD}' -e x -- {_FILE}",
        f"a=(x git grep '-O{_CMD}')",
        f"echo \"\" git grep -nO'{_CMD}'",
        f"echo {{ git grep -nO'{_CMD}'",
        f"echo x # git grep -nO'{_CMD}'",
        f"echo 'a&b' git grep -nO'{_CMD}'",
        f"git log --grep '{_CMD}'",
        f"cat <<'EOF' > notes.md\ngit grep -nO'{_CMD} #' -e x -- {_FILE}\nEOF",
        # Stated limits, allowed as on main: an assignment in an earlier command, an
        # explicit index, and a ``--config-env`` (its value names a variable).
        f"export GIT_PAGER='{_CMD}'; git grep -e x -- {_FILE}",
        f"a=('-O{_CMD} #'); git grep \"${{a[0]}}\" -e x -- {_FILE}",
        f"git --config-env=core.pager=P grep -e x -- {_FILE}",
        f"GIT_PAGER='{_CMD}'; git grep -e x -- {_FILE}",
        # A lone ``&`` glued to a word stays in it, as the kill check's Windows reader
        # leaves it (``2>&1`` is a redirection).
        f"make x&git grep -nO'{_CMD}' -e x -- {_FILE}",
        # A command boundary still separates a git grep from the next command's words.
        f"git grep -e x -- {_FILE}; echo -O'{_CMD}'",
        f"ls; git grep -n x -- {_FILE}",
        f"git; grep -nO'{_CMD}' x",
        # A here-document body is not read, whichever program it is handed to.
        f"git commit -F - <<'EOF'\nfix: x\n\n    git grep -nO'{_CMD} #' -e x -- {_FILE}\nEOF",
        f"gh issue comment 1 --body-file - <<'EOF'\nGIT_PAGER='{_CMD}' git grep -e x\nEOF",
        f"bash <<'EOF'\ngit -c core.pager='{_CMD}' grep -e x -- {_FILE}\nEOF",
        f"git commit -F - <<EOF\nmsg\neof\ngit grep -nO'{_CMD} #' x\nEOF",
    ],
)
def test_a_git_grep_with_no_killing_pager_is_allowed(cmd: str) -> None:
    assert _reason(cmd) == ""


def test_the_extractor_reads_each_pager_source() -> None:
    tokens = ["-no" + _CMD, "--open=less", "-e", "x", "--", "-ovim"]
    overrides = [
        ("-c", "core.pager=" + _CMD),
        ("-c", "pager.grep=more"),
        ("-c", "core.editor=vi"),
        ("--config-env", "core.pager=p"),
    ]
    env = {"git_pager": ["cat"], "pager": ["less -r"], "editor": ["vi"]}
    assert list(_git_grep_pagers("grep", tokens, overrides, env)) == [
        _CMD,
        "less",
        _CMD,
        "more",
        "cat",
        "less -r",
    ]
    assert list(_git_grep_pagers("log", tokens, overrides, env)) == []


def test_the_git_tar_floor_call_reads_only_the_options() -> None:
    # The git/tar floor reads env and every -c value itself and calls with the defaults.
    tokens = ["-io" + _CMD, "--max-depth=2", "-e", "x", "--", "-ovim"]
    assert list(_git_grep_pagers("grep", tokens)) == [_CMD, "2"]


def test_the_verb_is_read_from_a_start() -> None:
    words = ["sudo", "git", "-c", "core.pager=x", "grep", "-e", "x"]
    assert _git_verb_at(words, start=2) == (4, "grep", [("-c", "core.pager=x")])
    assert _git_verb_at(words[2:]) == (2, "grep", [("-c", "core.pager=x")])


def test_array_assignments_join_the_elements_array_elements_keeps() -> None:
    tokens = ["a=(-n", "-o" + _K + ")", ";", "a=(other)", "b=(x", "y)"]
    assert shell_normalizer_redirects._array_elements(tokens) == {
        "a": ["-n", "-o" + _K],
        "b": ["x", "y"],
    }
    assert shell_normalizer_redirects._array_assignments(tokens) == {"a": "-n -o" + _K, "b": "x y"}


# ---- cost -----------------------------------------------------------------------


def _frame_work(words: "list[str]") -> int:
    return _interpreter_work(lambda: list(_pager()._frame_grep_pagers(words)))


@pytest.mark.parametrize(
    "build",
    [
        # Many commands: each is read to its own end, never to the frame's.
        lambda n: ["git", "grep", "-e", "x", "--", "f", ";"] * n,
        # Many uses of one array, each expanded once.
        lambda n: ["a=(-n", "-i)", ";", "git", "grep"] + ["${a[@]}"] * n,
        # A long run of flag letters before the pager.
        lambda n: ["git", "grep", "-" + "n" * n + "o" + _K],
        # Many git words in one command (``sudo -u git git ...``), and many ``git grep``
        # words in one, read once from the first.
        lambda n: ["git"] * n + ["grep", "-e", "x"],
        lambda n: ["git", "grep"] * n,
        # Many ``git`` words a wrapper's options take: the run position is read once.
        lambda n: ["a=(-n", "-i)", ";", "sudo"] + ["-u", "git"] * n + ["grep", "${a[@]}"],
        # Commands a glued separator ends, each read once: a later ``git grep`` an
        # earlier read passed, and a ``git`` word an earlier verb search passed.
        lambda n: ["git", "grep", "x;"] * n,
        lambda n: ["x;git", "grep", "x"] * n,
        lambda n: ["git"] + ["-c", "a;git"] * n + ["grep"],
        lambda n: ["a=(-n", "-i)", ";", "git", "grep"] + ["${a[@]};"] * n,
    ],
)
def test_the_frame_read_is_linear(build: "Callable[[int], list[str]]") -> None:
    # A first read fills the caches the reader's helpers keep, which no later one pays.
    _frame_work(build(1))
    assert _linear_work([_frame_work(build(n)) for n in (400, 800, 1200)])


class _WalkedWords(list[str]):
    # Iterated in Python, so an iterator walked from index zero is counted per word.
    def __iter__(self) -> "Iterator[str]":
        for word in list.__iter__(self):
            yield word


@pytest.mark.parametrize(
    "build",
    [
        lambda n: ["git", "grep", "-e", "x", ";"] * n,
        lambda n: ["git", "grep", "x;"] * n,
        lambda n: ["a=(-n", "-i)", ";"] + ["git", "grep", "${a[@]}", ";"] * n,
    ],
)
def test_each_command_is_read_from_its_own_start(build: "Callable[[int], list[str]]") -> None:
    def work(n: int) -> int:
        return _frame_work(_WalkedWords(build(n)))

    work(1)
    assert _linear_work([work(n) for n in (400, 800, 1200)])


_HUGE = 50_000


@pytest.mark.parametrize(
    "cmd",
    [
        "git grep -" + "o" * _HUGE + f"'{_CMD}' -- {_FILE}",
        "git grep -" + "no" * _HUGE + f"'{_CMD}' -- {_FILE}",
        "a=("
        + " ".join(["-n"] * 500)
        + f" '-O{_CMD} #'); git grep -e x -- {_TARGET}"
        + ' "${a[@]}"' * 2_000,
    ],
    ids=["clustered-o", "clustered-no", "array-uses"],
)
def test_an_absurd_pager_read_ends_with_a_verdict(cmd: str) -> None:
    # Every pager and every expansion is charged to the gate call's substitution budget,
    # so a read past it stops and the gate refuses on the spent budget.
    assert _reason(cmd)


def test_a_read_past_the_budget_stops_and_the_gate_refuses_on_it() -> None:
    elements = " ".join(["-n"] * 500)
    cmd = f"a=({elements} '-O{_CMD} #'); git grep -e x -- {_TARGET}" + ' "${a[@]}"' * 2_000

    def read() -> "tuple[bool, bool]":
        return _pager().git_grep_pager_kills(cmd.lower()), call_views.substitution_budget_spent()

    assert call_views.sharing_views(read)() == (False, True)
    assert call_views._SUBSTITUTION_REFUSAL in _reason(cmd)


_PATHS = " ".join(f"src/kiro_crew/security/module_{i:02d}.py" for i in range(30))


_OPTIONS = " ".join(["--max-depth=1"] * 80)


@pytest.mark.parametrize("uses, refused", [(5, False), (10, False), (25, True)])
def test_a_frames_array_uses_are_charged_once_as_its_variable_uses_are(
    uses: int, refused: bool
) -> None:
    # The kill floor reads one command in more than one frame. A frame's array uses are
    # charged together, once per frame, so ``"${opts[@]}"`` costs what ``$p`` holding
    # the same words costs: allowed at the same count, refused on the budget at the same.
    array = f"opts=({_OPTIONS}); " + "; ".join(
        f'git grep -n pattern{i} "${{opts[@]}}"' for i in range(uses)
    )
    scalar = f"p='{_OPTIONS}'; " + "; ".join(f"git grep -n pattern{i} $p" for i in range(uses))
    verdict = security.is_denied(array)
    assert verdict == security.is_denied(scalar)
    assert bool(verdict) is refused
    assert not refused or call_views._SUBSTITUTION_REFUSAL in (verdict or "")


def test_an_array_use_behind_another_word_is_not_charged() -> None:
    # A ``git`` behind ``echo`` is its argument, so its array uses are not read and the
    # line stays allowed, as on main.
    array = f"opts=({_OPTIONS}); " + "; ".join(
        f'echo git grep -n pattern{i} "${{opts[@]}}"' for i in range(25)
    )
    assert _reason(array) == ""


@pytest.mark.parametrize("lead", ["", "-n ", "-- "])
def test_a_use_is_charged_only_for_the_elements_it_is_read_as(lead: str) -> None:
    # Each element that can steer git is read, and a run of operands reads as its first:
    # 25 uses of a file-name array, with or without one option, stay allowed, as on main.
    array = f"files=({lead}{_PATHS}); " + "; ".join(
        f'git grep -n pattern{i} "${{files[@]}}"' for i in range(25)
    )
    assert _reason(array) == ""
    assert list(_pager()._frame_grep_pagers(["a=(x", "y)", ";", "git", "grep", "${a[@]}"])) == []


def _bodies_work(n: int) -> int:
    text = "".join(f"git commit -F - <<'EOF'\nmsg {i}\nEOF\n" for i in range(n)) + "git grep x"
    return _interpreter_work(lambda: argv_floor_self._heredoc_data_view(text, every_program=True))


def test_the_every_program_body_view_is_linear() -> None:
    assert _linear_work([_bodies_work(n) for n in (100, 200, 300)])


def test_the_every_program_body_view_copies_the_text_once(monkeypatch: pytest.MonkeyPatch) -> None:
    # Counts the characters each slice, concatenation or lower-casing of the text builds;
    # the reader gets a plain copy, so only the view's own copies are counted.
    real = shell_commands.read_commands
    monkeypatch.setattr(shell_commands, "read_commands", lambda t, *a, **k: real(str(t), *a, **k))

    def copied(n: int) -> int:
        count = 0

        class Counted(str):
            def __getitem__(self, key: Any) -> str:
                return counted(str.__getitem__(self, key))

            def __add__(self, other: str) -> str:
                return counted(str.__add__(self, other))

            def __radd__(self, other: str) -> str:
                return counted(str.__add__(other, self))

            def lower(self) -> str:
                return counted(str.lower(self))

        def counted(piece: str) -> str:
            nonlocal count
            count += len(piece)
            return Counted(piece)

        typed = "".join(f"git commit -F - <<'EOF'\nMsg {i}\nEOF\n" for i in range(n)) + "git grep x"
        text = typed.lower()
        # The submitted text, so a per-body read of it is counted too.
        previous = argv_floor_self_python._SUBMITTED_TEXT.get()
        argv_floor_self_python._SUBMITTED_TEXT.set(Counted(typed))
        try:
            view = argv_floor_self._heredoc_data_view(Counted(text), every_program=True)
        finally:
            argv_floor_self_python._SUBMITTED_TEXT.set(previous)
        assert view == argv_floor_self._heredoc_data_view(text, every_program=True)
        return count

    assert _linear_work([copied(n) for n in (100, 200, 300)])


def test_the_kill_predicate_itself_reads_the_pager() -> None:
    assert argv_floor_self._is_self_kill(f"git grep -no'{_CMD}' -e x -- {_FILE}")
    assert not argv_floor_self._is_self_kill(f"git grep -e x -- {_FILE} -o'{_CMD}'")
