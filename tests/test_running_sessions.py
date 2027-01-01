"""Which conversations are running right now, end to end (#160, #103).

`ps` argv shows a conversation only when claude was started with its id. A
plain `claude`, a `--continue` and an in-session `/resume` are invisible
there, so the watchdog could start a second copy of them. Claude Code's own
state files (`~/.claude/sessions/<pid>.json`) carry the id however claude was
started, and crr now reads them too, counting a file only while its pid is
still the process that wrote it.

The unit halves live beside their modules (`test_process_identity.py`,
`test_session_state.py`, `test_adapters.py`). This file drives the commands.

No real Claude Code is started anywhere here. Where a live process is needed
it is a `sleep` whose argv0 says `claude`, and the state file is written by
the test in the shape Claude Code 2.1.358 was seen to write.
"""

import json
import os
import platform
import shutil
import subprocess
import time

import pytest

from conftest import set_home  # tests/ is on sys.path (no __init__.py)
from test_cli import (  # shared fakes, same reason
    _FakeResumeController,
    _FakeTakeoverFlags,
    _FakeTmuxRevive,
    _UnknownTranscripts,
    _claude_field,
    _discover_user_rec,
    _failing_sleep,
    _headless_tabs,
    _scripted,
    _web_captured,
    _write_discover_transcript,
)
from crr import cli
from crr.adapters import process_probe, state_dir
from crr.core import config as cfg
from crr.core.archive import ArchiveStore
from crr.core.journal import JournalStore, new_entry
from crr.core.ports import RunningSessions

SID = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"

_POSIX = pytest.mark.skipif(
    platform.system() not in ("Linux", "Darwin") or shutil.which("sleep") is None,
    reason="needs ps, a boot-identity adapter and a sleep binary")


def _only_the_state_file_names_it(monkeypatch, sid=SID):
    monkeypatch.setattr(
        cli.process_probe.PsProcessController, "running_sessions",
        lambda self: RunningSessions(named=frozenset(), stated=frozenset({sid})))


def _adopted(tmp_path, sid=SID):
    JournalStore(tmp_path).write(cli.discovery.build_adopted_entry(
        sid, "/home/u/proj", "2026-08-03T00:00:00+00:00", shell="fish"))


# --- the card ---------------------------------------------------------------

@pytest.mark.skipif(platform.system() not in ("Linux", "Darwin"),
                    reason="needs the boot-identity adapter (Linux or macOS)")
def test_status_says_running_elsewhere_and_does_not_offer_a_take_over_it_cannot_do(
        tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli, "_live_tmux_sessions", lambda config: set())
    _adopted(tmp_path)
    _only_the_state_file_names_it(monkeypatch)
    assert cli.main(["status", "--json"]) == 0
    (card,) = json.loads(capsys.readouterr().out)["sessions"]
    assert card["running_elsewhere"] is True
    assert card["can_take_over"] is False


def test_the_dashboard_poll_says_the_same(tmp_path, monkeypatch):
    captured = _web_captured(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "_live_tmux_sessions", lambda config: set())
    _adopted(tmp_path)
    _only_the_state_file_names_it(monkeypatch)
    (card,) = captured["provider"]()["sessions"]
    assert card["running_elsewhere"] is True
    assert card["can_take_over"] is False


def test_the_dashboard_poll_still_offers_take_over_for_a_named_conversation(
        tmp_path, monkeypatch):
    captured = _web_captured(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "_live_tmux_sessions", lambda config: set())
    _adopted(tmp_path)
    monkeypatch.setattr(
        cli.process_probe.PsProcessController, "running_sessions",
        lambda self: RunningSessions(named=frozenset({SID}), stated=frozenset({SID})))
    (card,) = captured["provider"]()["sessions"]
    assert card["running_elsewhere"] is True
    assert card["can_take_over"] is True


# --- the discoverable list ---------------------------------------------------

def test_an_untracked_conversation_running_as_a_plain_claude_is_tagged_running(
        tmp_path, monkeypatch):
    set_home(monkeypatch, str(tmp_path / "home"))
    _write_discover_transcript(tmp_path / "home", "/home/u/proj", SID, [
        _discover_user_rec("a prompt", cwd="/home/u/proj"),
    ])
    captured = _web_captured(monkeypatch, tmp_path / "state")
    _only_the_state_file_names_it(monkeypatch)
    rows = captured["discoverable_provider"]()["rows"]
    assert [(r["session_id"], r["running"]) for r in rows] == [(SID, True)]


# --- Take over says why it cannot ---------------------------------------------

class _StatedOnlyController(_FakeResumeController):
    def running_sessions(self):
        return RunningSessions(named=frozenset(), stated=frozenset({SID}))


def test_take_over_of_a_conversation_it_cannot_find_says_it_is_running(tmp_path):
    # The row is tagged running, so "no live claude found" would contradict
    # the page. Nothing is killed: only a command line earns that.
    calls: list = []
    controller = _StatedOnlyController(None, calls)
    flags = _FakeTakeoverFlags(calls)
    ok, msg = cli._takeover(
        JournalStore(tmp_path), tmp_path, cfg.Config(), controller, flags, SID,
        max_wait=180.0, read_signal=lambda sid: {"mtime": 0.0, "tail_kind": ""},
        boot_id="test-boot", clock=_scripted([0.0]), sleep=_failing_sleep,
    )
    assert not ok
    assert "is running" in msg and "exit it in its own terminal" in msg
    assert "no live" not in msg
    assert not any(c[0] == "terminate_group" for c in calls)
    assert flags.armed == set()


# --- the sweep, against real processes ----------------------------------------

def _state_file(home, pid, sid, **fields):
    d = home / ".claude" / "sessions"
    d.mkdir(parents=True, exist_ok=True)
    payload = {"pid": pid, "sessionId": sid, "kind": "interactive", "status": "idle"}
    payload.update(fields)
    (d / f"{pid}.json").write_text(json.dumps(payload), encoding="utf-8")


@pytest.fixture
def spawn():
    """Start a `sleep` under a chosen argv0. Never a real claude."""
    started = []

    def _spawn(argv0):
        proc = subprocess.Popen([argv0, "300"], executable=shutil.which("sleep"))
        started.append(proc)
        # `ps` reads the new argv only once the exec has happened.
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            out = subprocess.run(["ps", "-o", "args=", "-p", str(proc.pid)],
                                 capture_output=True, text=True).stdout
            if out.split()[:1] == [argv0]:
                break
            time.sleep(0.02)
        return proc

    yield _spawn
    for proc in started:
        proc.kill()
        proc.wait()


def _sweep_env(tmp_path, monkeypatch):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    set_home(monkeypatch, str(tmp_path / "home"))
    _headless_tabs(monkeypatch)
    monkeypatch.setattr(cli.transcript_source, "RealTranscriptSource", _UnknownTranscripts)
    fake_tmux = _FakeTmuxRevive()
    monkeypatch.setattr(cli.tmux, "RealTmux", lambda *a, **k: fake_tmux)
    return fake_tmux


def _crashed_entry(tmp_path, sid=SID):
    JournalStore(tmp_path / "state").write(new_entry(
        pid=7, cwd="/home/u/proj", host="tab", shell="zsh",
        boot_id="an-old-boot-that-cannot-match",  # boot mismatch => crashed
        now="2026-07-25T12:00:00+00:00", claude=_claude_field(sid)))


@_POSIX
def test_the_sweep_leaves_alone_a_conversation_running_as_a_plain_claude(
        tmp_path, monkeypatch, capsys, spawn):
    # (#160) Nothing on the command line names it. Before this the sweep
    # started a second claude on the same transcript.
    fake_tmux = _sweep_env(tmp_path, monkeypatch)
    _crashed_entry(tmp_path)
    proc = spawn("claude")
    _state_file(tmp_path / "home", proc.pid, SID)

    assert cli.main(["revive"]) == 0
    assert fake_tmux.created == []
    assert "left alone, conversation already running" in capsys.readouterr().out

    # And it is held only while that process lives: the file is still there,
    # the pid is not, so the next pass revives.
    proc.kill()
    proc.wait()
    assert cli.main(["revive"]) == 0
    assert [name for name, _cwd, _argv in fake_tmux.created] == [f"crr-{SID}"]


@_POSIX
def test_a_state_file_whose_pid_went_to_another_program_holds_nothing(
        tmp_path, monkeypatch, spawn):
    # A crash left the file; the pid is alive again as something else. Not
    # claude and nothing to compare: unknown, and unknown revives.
    fake_tmux = _sweep_env(tmp_path, monkeypatch)
    _crashed_entry(tmp_path)
    _state_file(tmp_path / "home", spawn("sleep").pid, SID)
    assert cli.main(["revive"]) == 0
    assert len(fake_tmux.created) == 1


@_POSIX
@pytest.mark.skipif(not os.path.exists("/proc/self/stat"), reason="needs Linux /proc")
def test_a_recycled_pid_is_caught_by_its_start_time_even_when_it_is_claude(
        tmp_path, monkeypatch, spawn):
    fake_tmux = _sweep_env(tmp_path, monkeypatch)
    _crashed_entry(tmp_path)
    proc = spawn("claude")
    real_start = process_probe._proc_start_ticks(proc.pid)
    _state_file(tmp_path / "home", proc.pid, SID, procStart=str(int(real_start) + 1))
    assert cli.main(["revive"]) == 0
    assert len(fake_tmux.created) == 1


@_POSIX
@pytest.mark.skipif(not os.path.exists("/proc/self/stat"), reason="needs Linux /proc")
def test_a_matching_start_time_holds_a_claude_the_command_check_would_miss(
        tmp_path, monkeypatch, spawn):
    fake_tmux = _sweep_env(tmp_path, monkeypatch)
    _crashed_entry(tmp_path)
    proc = spawn("node")
    _state_file(tmp_path / "home", proc.pid, SID,
                procStart=process_probe._proc_start_ticks(proc.pid))
    assert cli.main(["revive"]) == 0
    assert fake_tmux.created == []


# --- #103: an archived session, and whether its claude is still alive ---------
#
# #103 asked for claude's pid in the journal entry, so the reviver could tell
# "claude is still alive" from "claude already exited" for an archived entry.
# No pid is stored. The shims run claude in the foreground and never learn its
# pid, and the question is answered live, from the same source as #160: which
# live claude process holds which conversation. Three answers, as there:
# alive holds the revival back; dead and "cannot tell" revive, as before.

_ARCHIVED_REVIVABLE = ["shell-exited", "superseded-on-launch", "superseded-on-register"]


def _archived(tmp_path, reason, sid=SID):
    # The journal entry as every crr has written it: no claude pid in it.
    entry = new_entry(
        pid=4242, cwd="/home/u/proj", host="tab", shell="zsh",
        boot_id="an-old-boot-that-cannot-match",
        now="2026-07-25T12:00:00+00:00", claude=_claude_field(sid))
    assert "pid" not in entry["claude"]
    archive = ArchiveStore(tmp_path / "state")
    archive.archive(entry, reason, "2026-07-25T12:05:00+00:00")
    return archive


def _reasons(archive):
    return [r["reason"] for r in archive.scan().records]


@_POSIX
@pytest.mark.parametrize("reason", _ARCHIVED_REVIVABLE)
def test_an_archived_session_whose_claude_is_still_alive_is_not_revived(
        tmp_path, monkeypatch, capsys, spawn, reason):
    # The shell went away and its claude did not (disowned, or started by
    # something that outlived the tab). Reviving would be a second copy.
    fake_tmux = _sweep_env(tmp_path, monkeypatch)
    archive = _archived(tmp_path, reason)
    _state_file(tmp_path / "home", spawn("claude").pid, SID)

    assert cli.main(["revive"]) == 0
    assert fake_tmux.created == []
    assert "left alone, conversation already running" in capsys.readouterr().out
    # Nothing is written for it: same record, same reason, no strike.
    assert _reasons(archive) == [reason]
    assert archive.scan().records[0]["entry"]["revive_strikes"] == 0


@_POSIX
@pytest.mark.parametrize("reason", _ARCHIVED_REVIVABLE)
def test_an_archived_session_whose_claude_is_confirmed_dead_is_revived(
        tmp_path, monkeypatch, spawn, reason):
    # Dead is what a revival is FOR: a claude that died with its terminal and
    # one that exited cleanly are both gone by now, and a pid cannot tell
    # them apart. So dead never skips a revival.
    fake_tmux = _sweep_env(tmp_path, monkeypatch)
    _archived(tmp_path, reason)
    proc = spawn("claude")
    _state_file(tmp_path / "home", proc.pid, SID)
    proc.kill()
    proc.wait()

    assert cli.main(["revive"]) == 0
    assert [name for name, _cwd, _argv in fake_tmux.created] == [f"crr-{SID}"]


@_POSIX
@pytest.mark.parametrize("reason", _ARCHIVED_REVIVABLE)
def test_an_archived_session_whose_claude_cannot_be_identified_is_revived(
        tmp_path, monkeypatch, spawn, reason):
    # The recorded pid is alive as something that is not claude, with no
    # start time to compare. Unknown keeps the fail-safe: revive.
    fake_tmux = _sweep_env(tmp_path, monkeypatch)
    _archived(tmp_path, reason)
    _state_file(tmp_path / "home", spawn("sleep").pid, SID)

    assert cli.main(["revive"]) == 0
    assert len(fake_tmux.created) == 1


@_POSIX
def test_an_archived_session_nothing_is_known_about_is_revived(tmp_path, monkeypatch):
    # No state file at all: an older Claude Code, or one cleaned up since.
    fake_tmux = _sweep_env(tmp_path, monkeypatch)
    _archived(tmp_path, "shell-exited")
    assert cli.main(["revive"]) == 0
    assert len(fake_tmux.created) == 1
