"""`crr hooks` and `crr hook session-end`, driven as commands (#170).

`crr hooks --install` is the only thing in crr that writes the user's
`~/.claude/settings.json`, and only when asked. `crr hook session-end` is
what Claude Code then runs when a session ends. The last tests here go all
the way through `crr revive`: a session ended with a deliberate reason stays
closed, and one ended any other way still comes back.

Every test has its own HOME and state dir. None touches the real `~/.claude`,
and no Claude Code is started: the hook's stdin is written by the test in the
shape Claude Code's hooks reference documents.
"""

import io
import json
import os
import platform
import re
import stat
import sys
import time
from datetime import datetime, timezone

import pytest

from conftest import set_home  # tests/ is on sys.path (no __init__.py)
from test_cli import (  # shared fakes
    _FakeTmuxRevive,
    _claude_field,
    _discover_user_rec,
    _headless_tabs,
    _write_discover_transcript,
)
from crr import cli
from crr.adapters import state_dir
from crr.core import claude_hooks, session_end
from crr.core.archive import ArchiveStore
from crr.core.flags import FlagStore
from crr.core.journal import JournalStore, new_entry

SID = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
BIN = "/opt/crr/bin/crr"
COMMAND = f"{BIN} hook session-end --installed-by=crr-hooks/1"
OURS = {"hooks": [{"type": "command", "command": COMMAND}]}
# `--install` adds a second entry, on Notification ("needs you"); what it
# does is tested in tests/test_cli_attention.py.
NOTE = {"hooks": [{"type": "command", "async": True, "timeout": 30,
                   "command": f"{BIN} hook notification --installed-by=crr-hooks/1"}]}
THEIRS = {"matcher": "clear", "hooks": [{"type": "command", "command": "rm -f /tmp/scratch"}]}

_POSIX = pytest.mark.skipif(platform.system() not in ("Linux", "Darwin"),
                            reason="needs the boot-identity adapter (Linux or macOS)")


@pytest.fixture
def env(tmp_path, monkeypatch):
    """An isolated HOME (with a ~/.claude) and state dir."""
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    set_home(monkeypatch, str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    # No deployed copy and no argv0 to go by: the path is always given.
    monkeypatch.setattr(cli, "_resolve_service_bin", lambda explicit: explicit or BIN)
    # ...and BIN counts as present; any other path is judged for real.
    real_access = os.access
    monkeypatch.setattr(cli.os, "access",
                        lambda p, mode, **k: True if str(p) == BIN else real_access(p, mode, **k))
    return home


def _settings(home):
    return home / ".claude" / "settings.json"


def _write(home, obj):
    _settings(home).write_text(json.dumps(obj, indent=2), encoding="utf-8")


def _read(home):
    return json.loads(_settings(home).read_text(encoding="utf-8"))


def _snapshot(home):
    return {str(p.relative_to(home)): p.read_bytes() for p in sorted(home.rglob("*")) if p.is_file()}


# --- crr hooks --install -------------------------------------------------------

def test_install_adds_the_entry_and_says_what_before_writing(env, capsys, monkeypatch):
    _write(env, {"model": "opus", "hooks": {"SessionEnd": [THEIRS]}})
    printed_before_the_write = []
    real_write = cli.claude_settings.write

    def spy(settings, data):
        printed_before_the_write.append(capsys.readouterr().out)
        return real_write(settings, data)

    monkeypatch.setattr(cli.claude_settings, "write", spy)
    assert cli.main(["hooks", "--install"]) == 0
    assert _read(env) == {"model": "opus",
                          "hooks": {"SessionEnd": [THEIRS, OURS], "Notification": [NOTE]}}
    (before,) = printed_before_the_write
    assert str(_settings(env)) in before
    assert COMMAND in before                       # the exact text, before anything changed
    assert json.dumps(OURS, indent=2) in before
    after = capsys.readouterr().out
    assert "settings.json.crr-backup" in after
    assert "crr hooks --uninstall" in after


def test_install_keeps_a_backup_of_the_file_as_it_was(env):
    original = '{"model": "opus"}\n'
    _settings(env).write_text(original)
    assert cli.main(["hooks", "--install"]) == 0
    assert (env / ".claude" / "settings.json.crr-backup").read_text() == original


def test_install_twice_writes_once(env, capsys):
    _write(env, {"model": "opus"})
    assert cli.main(["hooks", "--install"]) == 0
    first = _snapshot(env)
    capsys.readouterr()
    assert cli.main(["hooks", "--install"]) == 0
    assert _snapshot(env) == first
    assert "already installed" in capsys.readouterr().out
    assert _read(env)["hooks"]["SessionEnd"] == [OURS]


def test_install_creates_the_file_when_claude_code_has_none(env, capsys):
    assert cli.main(["hooks", "--install"]) == 0
    assert _read(env) == {"hooks": {"SessionEnd": [OURS], "Notification": [NOTE]}}
    assert not (env / ".claude" / "settings.json.crr-backup").exists()
    assert "created" in capsys.readouterr().out


def test_install_replaces_an_older_entry_and_says_so(env, capsys):
    old = {"matcher": "prompt_input_exit", "hooks": [{
        "type": "command", "command": "/old/crr hook session-end --installed-by=crr-hooks/0"}]}
    _write(env, {"hooks": {"SessionEnd": [old, THEIRS]}})
    assert cli.main(["hooks", "--install"]) == 0
    assert _read(env) == {"hooks": {"SessionEnd": [THEIRS, OURS], "Notification": [NOTE]}}
    out = capsys.readouterr().out
    assert "/old/crr hook session-end" in out and "replac" in out


def test_install_bakes_the_crr_path_it_is_given(env):
    assert cli.main(["hooks", "--install", "--crr-bin", "/srv/my crr/crr"]) == 0
    (group,) = _read(env)["hooks"]["SessionEnd"]
    assert group["hooks"][0]["command"] == (
        "'/srv/my crr/crr' hook session-end --installed-by=crr-hooks/1")


def test_install_refuses_a_crr_path_that_is_not_absolute(env, capsys):
    before = _snapshot(env)
    assert cli.main(["hooks", "--install", "--crr-bin", "crr"]) == 2
    assert "--crr-bin" in capsys.readouterr().err
    assert _snapshot(env) == before


@pytest.mark.parametrize("content, why", [
    ("{not json", "not valid JSON"),
    ("[]", "not a JSON object"),
    ('{"hooks": []}', '"hooks" is not an object'),
    ('{"hooks": {"SessionEnd": {}}}', '"hooks.SessionEnd" is not a list'),
    ('{"a": 1, "a": 2}', "twice"),
])
@pytest.mark.parametrize("action", ["--install", "--uninstall"])
def test_a_file_crr_does_not_understand_is_refused_and_left_alone(env, capsys, content, why, action):
    _settings(env).write_text(content)
    before = _snapshot(env)
    assert cli.main(["hooks", action]) == 1
    err = capsys.readouterr().err
    assert why in err and "nothing was written" in err
    assert _snapshot(env) == before


def test_install_without_a_claude_directory_creates_nothing(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    home.mkdir()
    set_home(monkeypatch, str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(cli, "_resolve_service_bin", lambda explicit: explicit or BIN)
    assert cli.main(["hooks", "--install"]) == 1
    assert "does not exist" in capsys.readouterr().err
    assert list(home.iterdir()) == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")
def test_install_refuses_a_read_only_file(env, capsys):
    _write(env, {"model": "opus"})
    os.chmod(_settings(env), 0o444)
    before = _snapshot(env)
    assert cli.main(["hooks", "--install"]) == 1
    assert "read-only" in capsys.readouterr().err
    assert _snapshot(env) == before
    assert stat.S_IMODE(_settings(env).stat().st_mode) == 0o444


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX links")
def test_install_through_a_link_keeps_the_link(env):
    real = env / "dotfiles" / "settings.json"
    real.parent.mkdir()
    real.write_text('{"model": "opus"}')
    _settings(env).symlink_to(real)
    assert cli.main(["hooks", "--install"]) == 0
    assert _settings(env).is_symlink()
    assert json.loads(real.read_text()) == {
        "model": "opus", "hooks": {"SessionEnd": [OURS], "Notification": [NOTE]}}


def test_claude_config_dir_is_where_the_file_is_looked_for(env, tmp_path, monkeypatch):
    other = tmp_path / "elsewhere"
    other.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(other))
    assert cli.main(["hooks", "--install"]) == 0
    assert json.loads((other / "settings.json").read_text()) == {
        "hooks": {"SessionEnd": [OURS], "Notification": [NOTE]}}
    assert not _settings(env).exists()


def test_install_and_uninstall_together_is_a_usage_error(env, capsys):
    assert cli.main(["hooks", "--install", "--uninstall"]) == 2
    assert "mutually exclusive" in capsys.readouterr().err


# --- crr hooks --uninstall -----------------------------------------------------

BUSY = {
    "permissions": {"allow": ["Bash(npm run lint)"]},
    "hooks": {
        "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "guard"}]}],
        "SessionEnd": [THEIRS],
    },
    "env": {"A": "ü"},
}


@pytest.mark.parametrize("original", [{}, {"model": "opus"}, BUSY], ids=["empty", "plain", "busy"])
def test_install_then_uninstall_leaves_the_same_settings(env, original):
    _write(env, original)
    assert cli.main(["hooks", "--install"]) == 0
    assert _read(env) != original
    assert cli.main(["hooks", "--uninstall"]) == 0
    assert _read(env) == original
    assert json.dumps(_read(env)) == json.dumps(original)       # same order too


def test_uninstall_removes_only_crrs_entry_and_names_it(env, capsys):
    _write(env, {"hooks": {"SessionEnd": [THEIRS, OURS]}, "model": "opus"})
    assert cli.main(["hooks", "--uninstall"]) == 0
    assert _read(env) == {"hooks": {"SessionEnd": [THEIRS]}, "model": "opus"}
    assert COMMAND in capsys.readouterr().out


def test_uninstall_with_nothing_installed_writes_nothing(env, capsys):
    _write(env, BUSY)
    before = _snapshot(env)
    assert cli.main(["hooks", "--uninstall"]) == 0
    assert _snapshot(env) == before
    assert "nothing" in capsys.readouterr().out


def test_uninstall_with_no_settings_file_is_fine(env, capsys):
    assert cli.main(["hooks", "--uninstall"]) == 0
    assert not _settings(env).exists()


def test_uninstall_needs_no_crr_path(env, monkeypatch):
    _write(env, {"hooks": {"SessionEnd": [OURS]}})
    monkeypatch.setattr(cli, "_resolve_service_bin", lambda explicit: "crr")   # unresolvable
    assert cli.main(["hooks", "--uninstall"]) == 0
    assert _read(env) == {}


# --- crr hooks (status) --------------------------------------------------------

def test_status_changes_nothing_and_shows_what_install_would_add(env, capsys):
    _write(env, BUSY)
    before = _snapshot(env)
    assert cli.main(["hooks"]) == 0
    out = capsys.readouterr().out
    assert _snapshot(env) == before
    assert "not installed" in out
    assert COMMAND in out and str(_settings(env)) in out


def test_status_when_installed(env, capsys):
    _write(env, {"hooks": {"SessionEnd": [OURS], "Notification": [NOTE]}})
    assert cli.main(["hooks"]) == 0
    out = capsys.readouterr().out
    assert "installed" in out and "not installed" not in out


def test_status_names_an_entry_that_is_not_the_one_this_crr_writes(env, capsys):
    _write(env, {"hooks": {"SessionEnd": [_entry_running("/old/crr")]}})
    assert cli.main(["hooks"]) == 0
    out = capsys.readouterr().out
    assert "/old/crr" in out and "crr hooks --install" in out


def test_status_of_an_unreadable_file_is_unknown_not_not_installed(env, capsys):
    _settings(env).write_text("{broken")
    assert cli.main(["hooks"]) == 0
    out = capsys.readouterr().out
    assert "unknown" in out and "not installed" not in out


def test_status_says_when_hooks_are_switched_off(env, capsys):
    _write(env, {"disableAllHooks": True, "hooks": {"SessionEnd": [OURS]}})
    assert cli.main(["hooks"]) == 0
    assert "disableAllHooks" in capsys.readouterr().out


# --- nothing else installs it ---------------------------------------------------

def test_no_other_command_writes_the_settings_file(env, monkeypatch, capsys):
    # The hook itself, status and doctor's line all read; only --install and
    # --uninstall may call the adapter's write.
    _write(env, BUSY)
    before = _snapshot(env)
    monkeypatch.setattr(cli.claude_settings, "write",
                        lambda *a, **k: pytest.fail("wrote the user's settings"))
    _stdin(monkeypatch, _hook_input())
    assert cli.main(["hook", "session-end"]) == 0
    assert cli.main(["hooks"]) == 0
    cli._check(*cli._session_end_hook_line())
    assert _snapshot(env) == before


def test_only_crr_hooks_can_reach_the_adapters_write():
    import inspect
    from pathlib import Path

    # Both calls (install, uninstall) are inside `crr hooks` itself...
    in_cli = inspect.getsource(cli).count("claude_settings.write(")
    assert in_cli == inspect.getsource(cli._cmd_hooks).count("claude_settings.write(") == 2
    # ...and no other module in the package imports the adapter.
    package = Path(cli.__file__).parent
    importing = re.compile(
        r"^\s*(from\s+[\w.]+\s+import\s|import\s)[^\n]*\bclaude_settings\b", re.M)
    users = sorted(str(p.relative_to(package)) for p in package.rglob("*.py")
                   if importing.search(p.read_text(encoding="utf-8")))
    assert users == ["cli.py"]


# --- crr doctor's line ----------------------------------------------------------

def test_doctor_line_is_tri_state(env):
    label, ok, detail = cli._session_end_hook_line()
    assert label == "SessionEnd hook"
    assert ok is True and "not installed" in detail and "crr hooks --install" in detail

    _write(env, {"hooks": {"SessionEnd": [OURS]}})
    _label, ok, detail = cli._session_end_hook_line()
    assert ok is True and detail.startswith("installed")

    _settings(env).write_text("{broken")
    _label, ok, detail = cli._session_end_hook_line()
    assert ok is None and "not valid JSON" in detail


def _entry_running(path):
    return {"hooks": [{"type": "command",
                       "command": f"{path} hook session-end --installed-by=crr-hooks/1"}]}


def test_doctor_line_warns_about_an_entry_that_will_not_work_as_written(env):
    # The crr it names is gone: Claude Code would fail to start it, silently,
    # at the end of every session.
    _write(env, {"hooks": {"SessionEnd": [_entry_running("/old/crr")]}})
    _label, ok, detail = cli._session_end_hook_line()
    assert ok is False and "/old/crr" in detail and "crr hooks --install" in detail

    _write(env, {"disableAllHooks": True, "hooks": {"SessionEnd": [OURS]}})
    _label, ok, detail = cli._session_end_hook_line()
    assert ok is False and "disableAllHooks" in detail

    _write(env, {"hooks": {"SessionEnd": [dict(OURS, matcher="clear")]}})
    _label, ok, detail = cli._session_end_hook_line()
    assert ok is False and "crr hooks --install" in detail

    _write(env, {"hooks": {"SessionEnd": [OURS, OURS]}})
    _label, ok, detail = cli._session_end_hook_line()
    assert ok is False and "crr hooks --install" in detail


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX executable bit")
def test_doctor_line_accepts_another_crr_that_is_really_there(env, tmp_path):
    # Installed with --crr-bin, or before a deploy moved the default: the
    # entry is well formed and what it runs exists, so it works.
    other = tmp_path / "other bin" / "crr"
    other.parent.mkdir()
    other.write_text("#!/bin/sh\n")
    os.chmod(other, 0o755)
    assert cli.main(["hooks", "--install", "--crr-bin", str(other)]) == 0
    _label, ok, detail = cli._session_end_hook_line()
    assert ok is True and str(other) in detail

    os.chmod(other, 0o644)                     # no longer something that can run
    _label, ok, _detail = cli._session_end_hook_line()
    assert ok is False


def test_doctor_line_without_a_claude_directory(tmp_path, monkeypatch):
    set_home(monkeypatch, str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(cli, "_resolve_service_bin", lambda explicit: BIN)
    _label, ok, detail = cli._session_end_hook_line()
    assert ok is True and "not installed" in detail


def test_doctor_prints_the_line(env, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_session_end_hook_line",
                        lambda: ("SessionEnd hook", None, "a sentinel detail"))
    cli.main(["doctor"])
    assert "[unkn] SessionEnd hook — a sentinel detail" in capsys.readouterr().out


# --- crr hook session-end -------------------------------------------------------

def _hook_input(reason="prompt_input_exit", sid=SID):
    return json.dumps({
        "session_id": sid,
        "transcript_path": f"/home/u/.claude/projects/-home-u-proj/{sid}.jsonl",
        "cwd": "/home/u/proj",
        "hook_event_name": "SessionEnd",
        "reason": reason,
    })


class _Stdin(io.TextIOWrapper):
    def isatty(self):
        return False


def _stdin(monkeypatch, data):
    raw = data if isinstance(data, bytes) else data.encode()
    monkeypatch.setattr(sys, "stdin", _Stdin(io.BytesIO(raw), encoding="utf-8"))


def _log(tmp_path):
    path = tmp_path / "state" / session_end.LOG_FILENAME
    return path.read_text().splitlines() if path.exists() else []


def test_the_installed_command_line_parses(env, monkeypatch, tmp_path):
    # Exactly the arguments `crr hooks --install` writes into the settings.
    import shlex
    argv = shlex.split(claude_hooks.hook_command(BIN))[1:]
    _stdin(monkeypatch, _hook_input())
    assert cli.main(argv) == 0
    assert SID in session_end.SessionEndStore(tmp_path / "state").last_exits()


def test_a_deliberate_end_is_recorded_silently(env, monkeypatch, tmp_path, capsys):
    _stdin(monkeypatch, _hook_input())
    before = time.time()
    assert cli.main(["hook", "session-end"]) == 0
    captured = capsys.readouterr()
    assert captured.out == ""                       # stdout is Claude Code's to read
    exits = session_end.SessionEndStore(tmp_path / "state").last_exits()
    assert before <= exits[SID] <= time.time()
    (line,) = _log(tmp_path)
    assert f"recorded reason=prompt_input_exit sid={SID}" in line


@pytest.mark.parametrize("reason", sorted(set(session_end.REASONS) - session_end.DELIBERATE_REASONS))
def test_any_other_documented_reason_records_nothing_but_is_logged(env, monkeypatch, tmp_path, reason):
    _stdin(monkeypatch, _hook_input(reason))
    assert cli.main(["hook", "session-end"]) == 0
    assert session_end.SessionEndStore(tmp_path / "state").last_exits() == {}
    (line,) = _log(tmp_path)
    assert f"ignored reason={reason} sid={SID}" in line


@pytest.mark.parametrize("data", [
    b"", b"garbage", b"[]", b"\xff\xfe", b'{"hook_event_name": "SessionEnd"}',
    _hook_input("window_close").encode(),
    _hook_input(sid="../../x").encode(),
    b"{" * 50_000,
    b"x" * (session_end.MAX_INPUT_BYTES + 10),
])
def test_malformed_input_exits_zero_records_nothing_and_logs_the_refusal(
        env, monkeypatch, tmp_path, capsys, data):
    _stdin(monkeypatch, data)
    assert cli.main(["hook", "session-end"]) == 0
    assert not (tmp_path / "state" / session_end.DIRNAME).exists()
    (line,) = _log(tmp_path)
    assert " refused (" in line
    captured = capsys.readouterr()
    assert captured.out == "" and "refused" in captured.err


def test_a_terminal_on_stdin_is_refused_without_waiting_for_it(env, monkeypatch, tmp_path):
    class _Tty:
        def isatty(self):
            return True

        @property
        def buffer(self):
            pytest.fail("read a terminal")

    monkeypatch.setattr(sys, "stdin", _Tty())
    assert cli.main(["hook", "session-end"]) == 0
    (line,) = _log(tmp_path)
    assert "refused" in line and "terminal" in line


def test_a_closed_stdin_still_exits_zero(env, monkeypatch):
    monkeypatch.setattr(sys, "stdin", None)
    assert cli.main(["hook", "session-end"]) == 0


def test_a_state_dir_that_cannot_be_used_still_exits_zero(env, monkeypatch, tmp_path):
    (tmp_path / "state").write_text("a file where the state directory goes")
    _stdin(monkeypatch, _hook_input())
    assert cli.main(["hook", "session-end"]) == 0


def test_an_internal_error_still_exits_zero(env, monkeypatch, capsys):
    def boom(*a, **k):
        raise RuntimeError("a bug")

    monkeypatch.setattr(cli.session_end, "handle", boom)
    _stdin(monkeypatch, _hook_input())
    assert cli.main(["hook", "session-end"]) == 0
    assert "a bug" in capsys.readouterr().err


def _journal(tmp_path, pid=4242, sid=SID, boot_id="an-old-boot-that-cannot-match",
             updated="2026-07-25T12:00:00+00:00"):
    JournalStore(tmp_path / "state").write(new_entry(
        pid=pid, cwd="/home/u/proj", host="tab", shell="zsh", boot_id=boot_id,
        now=updated, claude=_claude_field(sid)))


def test_an_end_during_crrs_own_kick_is_not_recorded(env, monkeypatch, tmp_path):
    _journal(tmp_path)
    FlagStore(tmp_path / "state").arm_relaunch(4242, SID, boot_id="b")
    _stdin(monkeypatch, _hook_input())
    assert cli.main(["hook", "session-end"]) == 0
    assert session_end.SessionEndStore(tmp_path / "state").last_exits() == {}
    (line,) = _log(tmp_path)
    assert "ignored" in line and "kick" in line


def test_a_journal_that_cannot_be_read_means_no_record(env, monkeypatch, tmp_path):
    # Whether crr is kicking this session is then unknown, and crr does not
    # close a conversation on an unknown.
    def unreadable(self):
        raise OSError("no")

    monkeypatch.setattr(JournalStore, "scan", unreadable)
    _stdin(monkeypatch, _hook_input())
    assert cli.main(["hook", "session-end"]) == 0
    assert session_end.SessionEndStore(tmp_path / "state").last_exits() == {}
    (line,) = _log(tmp_path)
    assert "refused" in line and "journal" in line


def test_recording_an_end_drops_records_past_the_window(env, monkeypatch, tmp_path):
    store = session_end.SessionEndStore(tmp_path / "state")
    old = "aaaaaaaa-1111-4111-8111-111111111111"
    store.record(old, "prompt_input_exit", time.time() - 31 * 86400)
    _stdin(monkeypatch, _hook_input())
    assert cli.main(["hook", "session-end"]) == 0
    assert set(store.last_exits()) == {SID}


def test_the_log_cap_is_the_configured_one(env, monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "_load_config", lambda: cli.cfg.Config(
        overrides={"session_end_log_max_bytes": 0}))
    _stdin(monkeypatch, _hook_input())
    assert cli.main(["hook", "session-end"]) == 0
    assert _log(tmp_path) == []
    assert SID in session_end.SessionEndStore(tmp_path / "state").last_exits()


def test_gc_drops_old_records_too(env, tmp_path, capsys):
    store = session_end.SessionEndStore(tmp_path / "state")
    store.record(SID, "prompt_input_exit", time.time() - 31 * 86400)
    assert cli.main(["gc"]) == 0
    assert store.last_exits() == {}
    assert "1 recorded session end" in capsys.readouterr().out


# --- end to end through `crr revive` --------------------------------------------

def _iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def _sweep(tmp_path, monkeypatch):
    """`crr revive` with a fake tmux and no real processes; the transcript
    and both exit sources are the real adapters, reading the isolated HOME."""
    _headless_tabs(monkeypatch)
    fake_tmux = _FakeTmuxRevive()
    monkeypatch.setattr(cli.tmux, "RealTmux", lambda *a, **k: fake_tmux)
    monkeypatch.setattr(cli.process_probe.PsProcessController, "resume_session_ids",
                        lambda self: set())
    monkeypatch.setattr(cli, "_resolve_auth", lambda config: type("A", (), {"state": "ok"})())
    return fake_tmux


def _conversation(env, tmp_path, last_turn):
    """A journaled session whose process is gone (an earlier boot), opened
    an hour before its last turn, with a real transcript under the HOME."""
    _journal(tmp_path, updated=_iso(last_turn - 3600))
    _write_discover_transcript(env, "/home/u/proj", SID, [
        _discover_user_rec("a prompt", cwd="/home/u/proj", timestamp=_iso(last_turn - 60)),
        {"type": "assistant", "timestamp": _iso(last_turn),
         "message": {"role": "assistant", "content": [{"type": "text", "text": "done"}]}},
    ])


@_POSIX
def test_a_session_ended_at_the_prompt_is_not_revived(env, tmp_path, monkeypatch, capsys):
    fake_tmux = _sweep(tmp_path, monkeypatch)
    _conversation(env, tmp_path, last_turn=time.time() - 600)
    # Ctrl+D in a tab crr does not track: Claude Code runs the hook.
    _stdin(monkeypatch, _hook_input("prompt_input_exit"))
    assert cli.main(["hook", "session-end"]) == 0

    assert cli.main(["revive"]) == 0
    assert fake_tmux.created == []
    assert "[4242]" in capsys.readouterr().out
    assert ArchiveStore(tmp_path / "state").read(SID)["reason"] == "exited"
    with pytest.raises(KeyError):
        JournalStore(tmp_path / "state").read(4242)


@_POSIX
@pytest.mark.parametrize("reason", sorted(set(session_end.REASONS) - session_end.DELIBERATE_REASONS))
def test_a_session_ended_any_other_way_is_still_revived(env, tmp_path, monkeypatch, reason):
    fake_tmux = _sweep(tmp_path, monkeypatch)
    _conversation(env, tmp_path, last_turn=time.time() - 600)
    _stdin(monkeypatch, _hook_input(reason))
    assert cli.main(["hook", "session-end"]) == 0

    assert cli.main(["revive"]) == 0
    assert [name for name, _cwd, _argv in fake_tmux.created] == [f"crr-{SID}"]


@_POSIX
def test_with_no_hook_run_at_all_the_session_is_revived(env, tmp_path, monkeypatch):
    # The control: nothing else in the setup above closes it.
    fake_tmux = _sweep(tmp_path, monkeypatch)
    _conversation(env, tmp_path, last_turn=time.time() - 600)
    assert cli.main(["revive"]) == 0
    assert len(fake_tmux.created) == 1


@_POSIX
def test_a_conversation_used_again_after_a_recorded_end_is_revived(env, tmp_path, monkeypatch):
    fake_tmux = _sweep(tmp_path, monkeypatch)
    now = time.time()
    session_end.SessionEndStore(tmp_path / "state").record(SID, "prompt_input_exit", now - 900)
    _conversation(env, tmp_path, last_turn=now - 600)      # a turn after the end
    assert cli.main(["revive"]) == 0
    assert len(fake_tmux.created) == 1


@_POSIX
def test_a_conversation_opened_again_after_a_recorded_end_is_revived(env, tmp_path, monkeypatch):
    fake_tmux = _sweep(tmp_path, monkeypatch)
    now = time.time()
    _conversation(env, tmp_path, last_turn=now - 600)
    session_end.SessionEndStore(tmp_path / "state").record(SID, "prompt_input_exit", now - 300)
    _journal(tmp_path, updated=_iso(now - 100))           # Adopt, Reopen, a resume
    assert cli.main(["revive"]) == 0
    assert len(fake_tmux.created) == 1


@_POSIX
def test_a_typed_exit_still_closes_with_no_hook_record(env, tmp_path, monkeypatch):
    # (#167) The history file goes on working beside the new source.
    fake_tmux = _sweep(tmp_path, monkeypatch)
    now = time.time()
    _conversation(env, tmp_path, last_turn=now - 600)
    (env / ".claude" / "history.jsonl").write_text(json.dumps({
        "display": "/exit", "timestamp": int((now - 300) * 1000),
        "project": "/home/u/proj", "sessionId": SID}) + "\n")
    assert cli.main(["revive"]) == 0
    assert fake_tmux.created == []


def test_every_sweep_reads_both_exit_sources(env, tmp_path):
    log = cli._exit_log(tmp_path / "state")
    assert [type(s) for s in log.sources] == [
        cli.transcript_source.RealExitLog, session_end.SessionEndStore]
