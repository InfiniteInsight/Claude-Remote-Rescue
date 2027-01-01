"""The shims' `qwen` wrapper (#146): real shells, a stand-in `qwen`.

No Qwen Code runs here. `qwen` is a script on an isolated PATH that records
its arguments, dumps the shell's journal entry as it stood mid-run, and
exits with the code the test scripted. A `claude` beside it fails the test
if the wrapper ever starts one.

The wrapper only tracks an interactive launch (stdin on a terminal), so the
tracked paths run under a pty. Each shell's tests skip where that shell is
not installed; the three shim texts are also checked statically, which runs
everywhere.
"""

import json
import os
import re
import subprocess
from pathlib import Path

import pytest

from test_shims import (  # shared harness; tests/ is on sys.path (no __init__.py)
    _SHELLS,
    _crr_state,
    _installed,
    _make_shim,
    _run_pty,
    _shell_env,
    _shim_text,
    pytestmark,  # noqa: F401  (the same POSIX + installed-crr gate)
)
from crr.core import contracts
from crr.core.journal import JournalStore, new_entry

SID = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
STALE_PID = 4_000_003
_OFFER = "qwen exited unexpectedly"

_ALL = pytest.mark.parametrize("shell", list(_SHELLS))


def _bindir(tmp_path) -> Path:
    """Stand-ins for `qwen` and `claude` on an isolated PATH.

    `qwen`: append argv (one line, space-joined) to CRR_TEST_RECORD; copy the
    parent shell's journal entry to CRR_TEST_JOURNAL.<n>; on the first call
    arm CRR_TEST_FLAG for the shell, as a kick or close landing mid-run
    would; exit with the n-th code of CRR_TEST_EXITS (the last repeats).
    """
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    qwen = bindir / "qwen"
    qwen.write_text(
        "#!/usr/bin/env bash\n"
        'echo "$*" >> "$CRR_TEST_RECORD"\n'
        "n=0\n"
        '[ -f "$CRR_TEST_COUNT" ] && n=$(cat "$CRR_TEST_COUNT")\n'
        'n=$((n+1)); echo "$n" > "$CRR_TEST_COUNT"\n'
        'cat "$CRR_STATE/tabs/$PPID.json" > "$CRR_TEST_JOURNAL.$n" 2>/dev/null\n'
        'if [ "$n" -eq 1 ] && [ -n "$CRR_TEST_FLAG" ]; then\n'
        '  mkdir -p "$CRR_STATE/relaunch"\n'
        '  printf %s "$CRR_TEST_FLAG" > "$CRR_STATE/relaunch/$PPID"\n'
        "fi\n"
        "codes=($CRR_TEST_EXITS)\n"
        "idx=$((n-1))\n"
        '[ "$idx" -ge "${#codes[@]}" ] && idx=$((${#codes[@]} - 1))\n'
        'exit "${codes[$idx]}"\n',
        encoding="utf-8")
    qwen.chmod(0o755)
    claude = bindir / "claude"
    claude.write_text('#!/usr/bin/env bash\necho "$*" >> "$CRR_TEST_CLAUDE"\nexit 0\n',
                      encoding="utf-8")
    claude.chmod(0o755)
    return bindir


class _Run:
    """One shell run of `qwen <cmdline>` under the shim."""

    def __init__(self, shell, tmp_path, capsys, cmdline="", *, tracking=True, exits="0",
                 flag=None, tty=True, typed=b"", crr_bin=None, pre=""):
        if not _installed(shell):
            pytest.skip(f"{shell} not installed")
        self.tmp = tmp_path
        self.state = tmp_path / "state"
        shim = _make_shim(shell, tmp_path, capsys)
        crr_state = _crr_state(self.state)
        crr_state.mkdir(parents=True, exist_ok=True)
        if tracking:
            (crr_state / "config.toml").write_text("qwen_tracking = true\n", encoding="utf-8")
        bindir = _bindir(tmp_path)
        env = _shell_env(
            self.state, PATH=f"{bindir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            CRR_TEST_RECORD=str(tmp_path / "record"), CRR_TEST_COUNT=str(tmp_path / "count"),
            CRR_TEST_JOURNAL=str(tmp_path / "journal"), CRR_TEST_EXITS=exits,
            CRR_TEST_CLAUDE=str(tmp_path / "claude-was-run"),
            CRR_TEST_CONFLICT=str(tmp_path / "conflict"))
        if flag is not None:
            env["CRR_TEST_FLAG"] = flag
        lines = [f'source "{shim}"']
        if crr_bin is not None:
            lines.append(f'set -g _CRR_BIN "{crr_bin}"' if shell == "fish"
                         else f'_CRR_BIN="{crr_bin}"')
        if pre:
            lines.append(pre)
        status = "$status" if shell == "fish" else "$?"
        lines += [f"qwen {cmdline}".rstrip(), f"echo CODE={status}", "echo AFTER-MARKER"]
        argv = _SHELLS[shell]["argv"] + ["\n".join(lines) + "\n"]
        if tty:
            self.result = _run_pty(argv, env, typed, line_editor=bool(typed) and shell == "fish")
        else:
            self.result = subprocess.run(argv, env=env, stdin=subprocess.DEVNULL,
                                         capture_output=True, text=True, timeout=30)

    @property
    def calls(self) -> list[str]:
        rec = self.tmp / "record"
        return rec.read_text(encoding="utf-8").splitlines() if rec.exists() else []

    def journaled(self, n=1):
        """The conversation the shell's entry carried during the n-th qwen."""
        path = Path(f"{self.tmp / 'journal'}.{n}")
        if not path.exists() or not path.read_text().strip():
            return None
        return json.loads(path.read_text())["claude"]

    @property
    def code(self) -> str:
        # Searched, not matched at a line start: fish's `read` leaves terminal
        # escapes in front of whatever is printed next.
        return re.search(r"CODE=\d+", self.result.stdout).group(0)

    @property
    def claude_ran(self) -> bool:
        return (self.tmp / "claude-was-run").exists()

    def final_entries(self):
        return JournalStore(_crr_state(self.state)).scan().entries


def _plant_stale_copy(tmp_path):
    """A crashed copy of SID's qwen conversation, from an earlier boot."""
    store = JournalStore(_crr_state(tmp_path / "state"))
    store.write(new_entry(
        pid=STALE_PID, cwd="/p", host="tmux", shell="bash",
        boot_id="0000dead-0000-4000-8000-000000000000", now="2026-07-24T00:00:00Z",
        claude={"session_id": SID, "sid_source": "verified",
                "started": "2026-07-24T00:00:00Z", "skip_permissions": False,
                "agent": "qwen"}))


def _stale_copy_is_journaled(run) -> bool:
    return (_crr_state(run.state) / "tabs" / f"{STALE_PID}.json").exists()


# --- off by default --------------------------------------------------------------

@_ALL
@pytest.mark.parametrize("cmdline", ["", "--yolo -m some-model", f"--resume {SID}"])
def test_with_tracking_off_qwen_runs_exactly_as_typed(shell, cmdline, tmp_path, capsys):
    run = _Run(shell, tmp_path, capsys, cmdline, tracking=False, exits="3")
    assert run.calls == [cmdline]
    assert run.journaled() is None
    assert run.code == "CODE=3"
    assert _OFFER not in run.result.stderr and "AFTER-MARKER" in run.result.stdout


# --- a fresh launch ----------------------------------------------------------------

@_ALL
def test_a_fresh_qwen_gets_a_session_id_and_is_journaled_as_qwen(shell, tmp_path, capsys):
    run = _Run(shell, tmp_path, capsys)
    (call,) = run.calls
    flag, sid = call.split()
    assert flag == "--session-id" and contracts.valid_session_id(sid)
    conv = run.journaled()
    assert conv["session_id"] == sid and conv["agent"] == "qwen"
    assert conv["sid_source"] == "injected"
    assert not run.claude_ran


@_ALL
def test_the_users_own_arguments_follow_the_injected_id_untouched(shell, tmp_path, capsys):
    run = _Run(shell, tmp_path, capsys, "--yolo -m some-model")
    (call,) = run.calls
    words = call.split()
    assert words[0] == "--session-id" and words[2:] == ["--yolo", "-m", "some-model"]
    # Nothing of Claude Code's is ever added to a qwen command line.
    assert "--remote-control" not in call


@_ALL
def test_a_session_id_the_user_chose_is_used_and_not_doubled(shell, tmp_path, capsys):
    run = _Run(shell, tmp_path, capsys, f"--session-id {SID}")
    assert run.calls == [f"--session-id {SID}"]
    assert run.journaled()["session_id"] == SID


# --- launches that are not a conversation crr can resume ----------------------------

@_ALL
@pytest.mark.parametrize("cmdline", [
    "-p hello",                 # one-shot
    "--prompt=hello",
    "mcp list",                 # a subcommand
    "'fix the bug'",            # a one-shot prompt
    "--continue",               # names no conversation
    "-c",
    "--resume",                 # the picker
    "-r",
    "--resume --yolo",          # the picker, then a flag
    "--resume 'my chat title'",  # a title search, not an id
    f"--resume {SID} --fork-session",  # the id changes under a fork
    "--help",
    "--version",
    "--acp",
])
def test_these_launches_run_as_typed_and_are_not_tracked(shell, cmdline, tmp_path, capsys):
    run = _Run(shell, tmp_path, capsys, cmdline, exits="1")
    assert run.calls == [cmdline.replace("'", "")]
    assert run.journaled() is None
    # Untracked means no repair loop either: a non-zero exit is just that.
    assert _OFFER not in run.result.stderr and run.code == "CODE=1"


@_ALL
def test_qwen_with_no_terminal_on_stdin_is_not_tracked(shell, tmp_path, capsys):
    # qwen reads a piped stdin as its prompt and exits: not a session to keep.
    run = _Run(shell, tmp_path, capsys, tty=False)
    assert run.calls == [""]
    assert run.journaled() is None


# --- resume by id --------------------------------------------------------------------

@_ALL
@pytest.mark.parametrize("cmdline", [f"--resume {SID}", f"-r {SID}", f"--resume={SID}",
                                     f"--yolo --resume {SID}"])
def test_a_resume_by_id_is_journaled_and_its_arguments_left_alone(
        shell, cmdline, tmp_path, capsys):
    run = _Run(shell, tmp_path, capsys, cmdline)
    assert run.calls == [cmdline]
    conv = run.journaled()
    assert conv["session_id"] == SID and conv["agent"] == "qwen"


def _stub_crr(tmp_path, conflict_exit) -> Path:
    """A crr that answers `conflict_exit` to conflict-check and nothing else
    to anything: what an older crr, or a refusal, looks like to the shim."""
    stub = tmp_path / "stub-crr"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        'if [ "$1" = conflict-check ]; then\n'
        '  echo "$*" >> "$CRR_TEST_CONFLICT"\n'
        f"  exit {conflict_exit}\n"
        "fi\n"
        "exit 0\n", encoding="utf-8")
    stub.chmod(0o755)
    return stub


@_ALL
def test_a_refused_resume_never_starts_qwen(shell, tmp_path, capsys):
    run = _Run(shell, tmp_path, capsys, f"--resume {SID}", crr_bin=_stub_crr(tmp_path, 3))
    asked = (tmp_path / "conflict").read_text()
    assert f"--sid {SID}" in asked and "--agent qwen" in asked
    assert run.calls == [], "qwen STARTED despite a refusal"
    assert run.code == "CODE=1"


@_ALL
def test_a_crr_that_cannot_answer_never_blocks_or_changes_a_qwen_launch(
        shell, tmp_path, capsys):
    # An older crr knows no --agent: argparse exits 2 and prints nothing.
    run = _Run(shell, tmp_path, capsys, f"--resume {SID}", crr_bin=_stub_crr(tmp_path, 2))
    assert run.calls == [f"--resume {SID}"]
    (tmp_path / "record").unlink()
    (tmp_path / "count").unlink()
    fresh = _Run(shell, tmp_path, capsys, "--yolo", crr_bin=_stub_crr(tmp_path, 2))
    assert fresh.calls == ["--yolo"]


@_ALL
def test_without_a_crr_binary_qwen_runs_as_typed(shell, tmp_path, capsys):
    run = _Run(shell, tmp_path, capsys, "--yolo", crr_bin="/nonexistent/crr", exits="5")
    assert run.calls == ["--yolo"] and run.code == "CODE=5"
    assert "/nonexistent/crr" not in run.result.stderr


# --- how it ends (the #144 contract) ---------------------------------------------------

@_ALL
def test_a_clean_exit_clears_the_entry_and_retires_a_crashed_copy(shell, tmp_path, capsys):
    _plant_stale_copy(tmp_path)
    run = _Run(shell, tmp_path, capsys, f"--resume {SID}", exits="0")
    assert run.journaled()["session_id"] == SID
    assert not _stale_copy_is_journaled(run)
    record = json.loads(
        (_crr_state(run.state) / "archive" / f"{SID}.json").read_text())
    assert record["reason"] == "closed" and record["entry"]["claude"]["agent"] == "qwen"
    assert run.code == "CODE=0" and _OFFER not in run.result.stderr


@_ALL
def test_a_crash_offers_to_resume_and_a_no_leaves_other_copies_revivable(
        shell, tmp_path, capsys):
    _plant_stale_copy(tmp_path)
    run = _Run(shell, tmp_path, capsys, f"--resume {SID}", exits="7", typed=b"n\r")
    assert len(run.calls) == 1
    assert f"{_OFFER} (7)" in run.result.stderr
    assert _stale_copy_is_journaled(run)
    # The wrapper hands back the code qwen gave.
    assert run.code == "CODE=7" and "AFTER-MARKER" in run.result.stdout


@_ALL
def test_a_yes_at_the_offer_resumes_the_same_conversation_with_qwen(shell, tmp_path, capsys):
    run = _Run(shell, tmp_path, capsys, exits="7 0", typed=b"y\r")
    first, second = run.calls
    sid = first.split()[1]
    assert second == f"--resume {sid}"
    assert not run.claude_ran and run.code == "CODE=0"


@_ALL
def test_crash_resumes_stop_after_two_attempts(shell, tmp_path, capsys):
    run = _Run(shell, tmp_path, capsys, exits="7", typed=b"y\ry\ry\r")
    assert len(run.calls) == 3  # the launch and two resumes


@_ALL
def test_an_interrupt_is_neither_a_crash_to_resume_nor_a_clean_end(shell, tmp_path, capsys):
    # 130 is what a program ended by Ctrl+C reports. The user stopped it:
    # no resume is offered, and nothing is retired on an exit crr has not
    # seen a real qwen make.
    _plant_stale_copy(tmp_path)
    run = _Run(shell, tmp_path, capsys, f"--resume {SID}", exits="130")
    assert len(run.calls) == 1 and _OFFER not in run.result.stderr
    assert _stale_copy_is_journaled(run)
    mine = [e for e in run.final_entries() if e["pid"] != STALE_PID]
    assert all(e["claude"] is None for e in mine)
    assert run.code == "CODE=130"


@_ALL
def test_a_kick_relaunches_qwen_on_the_flagged_conversation(shell, tmp_path, capsys):
    run = _Run(shell, tmp_path, capsys, exits="143 0", flag=f"relaunch {SID}")
    assert len(run.calls) == 2 and run.calls[1] == f"--resume {SID}"
    assert not run.claude_ran and _OFFER not in run.result.stderr


@_ALL
def test_a_close_ends_the_shell(shell, tmp_path, capsys):
    run = _Run(shell, tmp_path, capsys, exits="143", flag="close")
    assert len(run.calls) == 1
    assert "AFTER-MARKER" not in run.result.stdout


@_ALL
def test_a_stale_flag_from_before_the_launch_does_nothing(shell, tmp_path, capsys):
    pid = _SHELLS[shell]["pid"]
    pre = f'mkdir -p "$CRR_STATE/relaunch"; printf close > "$CRR_STATE/relaunch/{pid}"'
    run = _Run(shell, tmp_path, capsys, exits="0", pre=pre)
    assert len(run.calls) == 1 and "AFTER-MARKER" in run.result.stdout


# --- the three texts, checked wherever the shell itself is not installed ---------------

@pytest.mark.parametrize("name", ["crr.bash", "crr.zsh", "crr.fish"])
def test_every_shim_carries_the_same_qwen_wrapper_rules(name):
    text = _shim_text(name)
    start = text.index("function qwen" if name == "crr.fish" else "qwen() {")
    body = text[start:]
    # It asks crr, as qwen, before changing anything...
    assert "claude-launch --pid" in body and "--agent qwen" in body
    assert "claude-resume --pid" in body
    assert "conflict-check --sid" in body
    # ...resumes by id with qwen, and never adds Claude Code's arguments.
    assert "command qwen --resume" in body and "command qwen --session-id" in body
    assert "command claude" not in body
    assert "_crr_rc_args" not in body and "--remote-control" not in body
    assert "--dangerously-skip-permissions" not in body
    # The #144 contract: only exit 0 is a clean end.
    assert "claude-exit --pid" in body and "--clean" in body
    # Launches it must leave alone are named in every shell.
    for word in ("--continue", "--fork-session", "--prompt", "--acp", "--help", "--version"):
        assert word in body, f"{name}: {word} is not passed through"

