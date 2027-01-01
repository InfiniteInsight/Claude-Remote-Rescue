"""`crr doctor` checks that compare what crr believes with what the host does.

#169: nothing noticed when the installed watchdog unit's PATH ran a
different `claude` from the one the owner's shell runs. #165 fixed how that
PATH is built, but a host installed before the fix, or one where Claude Code
moved, kept running the old binary in every revival, silently.

#179: doctor printed `[ok] bridge drops observed — 63 reachable->unreachable`
for a month while 5 of 7 live sessions read Remote Control `unknown`, the
one state autokick never acts on. A count from the past read as health.
"""

import os
import shutil
import stat
from pathlib import Path

import pytest

from crr import cli
from crr.adapters import interactive_path, session_state, state_dir
from crr.core import config as cfg
from crr.core import reachability as reach
from crr.core import revive_path as rp
from crr.core.journal import JournalStore, new_entry


# --- #169: the verdict, as a pure function ----------------------------------

_UNIT = "crr-revive.service"
_FIX = dict(unit=_UNIT, install="crr systemd --install",
            then="systemctl --user restart crr-web")


def test_the_same_claude_is_ok():
    ok, detail = rp.claude_check(
        path_known=True, revival="/home/u/.local/bin/claude",
        shell="/home/u/.local/bin/claude", same=True, **_FIX)
    assert ok is True
    assert "/home/u/.local/bin/claude" in detail
    assert "crr systemd --install" not in detail     # nothing to fix


def test_two_names_for_one_binary_are_ok_and_both_are_shown():
    # ~/.local/bin/claude is commonly a symlink; the caller resolved both.
    ok, detail = rp.claude_check(
        path_known=True, revival="/usr/local/bin/claude -> /opt/claude/2.1/claude",
        shell="/home/u/.local/bin/claude -> /opt/claude/2.1/claude", same=True, **_FIX)
    assert ok is True
    assert "/usr/local/bin/claude" in detail and "/home/u/.local/bin/claude" in detail


def test_a_different_claude_warns_names_both_and_says_how_to_fix_it():
    ok, detail = rp.claude_check(
        path_known=True, revival="/usr/bin/claude",
        shell="/home/u/.local/bin/claude", same=False, **_FIX)
    assert ok is False
    assert "revivals run /usr/bin/claude" in detail
    assert "this shell runs /home/u/.local/bin/claude" in detail
    # In this order: the install rewrites the unit, the restart makes the
    # running dashboard read it.
    assert detail.index("crr systemd --install") < detail.index(
        "systemctl --user restart crr-web")


def test_a_fix_with_no_second_step_names_only_the_install():
    ok, detail = rp.claude_check(
        path_known=True, revival="/usr/bin/claude", shell="/opt/homebrew/bin/claude",
        same=False, unit="com.crr.revive.plist", install="crr launchd --install", then="")
    assert ok is False
    assert "`crr launchd --install`" in detail
    assert ", then" not in detail


def test_an_unreadable_unit_is_unknown_not_a_pass():
    ok, detail = rp.claude_check(
        path_known=False, revival=None, shell="/home/u/.local/bin/claude",
        same=False, **_FIX)
    assert ok is None
    assert _UNIT in detail


def test_no_claude_for_revivals_is_a_warning_whatever_the_shell_finds():
    # Not unknown: a revival that finds no claude exits at once, and that
    # much is known.
    ok, detail = rp.claude_check(
        path_known=True, revival=None, shell="/home/u/.local/bin/claude",
        same=False, **_FIX)
    assert ok is False
    assert "no claude" in detail
    assert "this shell runs /home/u/.local/bin/claude" in detail
    assert "crr systemd --install" in detail


def test_no_claude_on_either_path_is_its_own_outcome():
    ok, detail = rp.claude_check(
        path_known=True, revival=None, shell=None, same=False, **_FIX)
    assert ok is False
    assert "no claude" in detail and "this shell finds none either" in detail


def test_a_shell_with_no_claude_cannot_be_compared():
    # doctor run over ssh, or at login before ~/.local/bin is on PATH: the
    # unit may be fine, and nothing here can say.
    ok, detail = rp.claude_check(
        path_known=True, revival="/usr/bin/claude", shell=None, same=False, **_FIX)
    assert ok is None
    assert "revivals run /usr/bin/claude" in detail
    assert "crr systemd --install" not in detail     # reinstalling from here would bake in no claude


# --- #169: the doctor line ---------------------------------------------------

def _fake_claude(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    exe = directory / "claude"
    exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    return exe


def _doctor_claude_line(tmp_path, monkeypatch, capsys, *, unit_path,
                        shell_claude, system="Linux"):
    """Run `crr doctor` with the installed unit's PATH and the shell's
    `claude` both faked; return the `revival claude` lines."""
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(cli.platform, "system", lambda: system)
    adapter = {"Linux": "systemd", "Darwin": "launchd"}.get(system)
    if adapter:
        monkeypatch.setattr(getattr(cli, adapter), "installed_revive_path",
                            lambda home: unit_path)
    real_which = shutil.which
    monkeypatch.setattr(
        cli.shutil, "which",
        lambda name, *a, **k: (shell_claude if name == "claude"
                               else real_which(name, *a, **k)))
    assert cli.main(["doctor"]) == 0
    return [l for l in capsys.readouterr().out.splitlines() if "] revival claude" in l]


@pytest.mark.skipif(os.name != "posix", reason="POSIX PATH and exec bits")
def test_doctor_is_ok_when_the_unit_and_the_shell_run_the_same_claude(
        tmp_path, monkeypatch, capsys):
    exe = _fake_claude(tmp_path / "bin")
    (line,) = _doctor_claude_line(
        tmp_path, monkeypatch, capsys,
        unit_path=f"{tmp_path / 'bin'}:/usr/bin", shell_claude=str(exe))
    assert "[ok  ]" in line and str(exe) in line


@pytest.mark.skipif(os.name != "posix", reason="symlinks and exec bits")
def test_doctor_is_ok_when_the_two_are_one_binary_under_two_names(
        tmp_path, monkeypatch, capsys):
    # The unit finds the real file; the shell finds ~/.local/bin/claude,
    # a symlink to it. Not a mismatch.
    exe = _fake_claude(tmp_path / "opt")
    (tmp_path / "local").mkdir()
    link = tmp_path / "local" / "claude"
    link.symlink_to(exe)
    (line,) = _doctor_claude_line(
        tmp_path, monkeypatch, capsys,
        unit_path=str(tmp_path / "opt"), shell_claude=str(link))
    assert "[ok  ]" in line


@pytest.mark.skipif(os.name != "posix", reason="POSIX PATH and exec bits")
def test_doctor_warns_when_the_unit_runs_a_different_claude(tmp_path, monkeypatch, capsys):
    old = _fake_claude(tmp_path / "usr-bin")
    new = _fake_claude(tmp_path / "local-bin")
    (line,) = _doctor_claude_line(
        tmp_path, monkeypatch, capsys,
        unit_path=f"{tmp_path / 'usr-bin'}:{tmp_path / 'local-bin'}", shell_claude=str(new))
    assert "[WARN]" in line
    assert f"revivals run {old}" in line
    assert f"this shell runs {new}" in line
    assert "crr systemd --install" in line
    assert "crr service restart --service web" in line


@pytest.mark.skipif(os.name != "posix", reason="POSIX PATH and exec bits")
def test_doctor_resolves_claude_on_the_whole_path_a_revival_gets(tmp_path, monkeypatch, capsys):
    # #205: a revival runs on the unit's PATH plus the captured interactive
    # dirs after it. A claude only the captured dirs hold is the one it runs.
    exe = _fake_claude(tmp_path / "captured")
    state = tmp_path / "state"
    interactive_path.record(state, str(tmp_path / "captured"), "2026-12-04T10:00:00+00:00")
    (line,) = _doctor_claude_line(
        tmp_path, monkeypatch, capsys,
        unit_path=str(tmp_path / "empty-unit-dir"), shell_claude=str(exe))
    assert "[ok  ]" in line and str(exe) in line


def test_doctor_is_unknown_when_no_unit_path_can_be_read(tmp_path, monkeypatch, capsys):
    (line,) = _doctor_claude_line(
        tmp_path, monkeypatch, capsys, unit_path=None, shell_claude="/somewhere/claude")
    assert "[unkn]" in line and "crr-revive.service" in line


def test_doctor_warns_when_the_units_path_holds_no_claude(tmp_path, monkeypatch, capsys):
    (line,) = _doctor_claude_line(
        tmp_path, monkeypatch, capsys,
        unit_path=str(tmp_path / "nothing-here"), shell_claude=None)
    assert "[WARN]" in line and "no claude" in line


@pytest.mark.skipif(os.name != "posix", reason="POSIX PATH and exec bits")
def test_doctor_is_unknown_when_this_shell_has_no_claude_to_compare(
        tmp_path, monkeypatch, capsys):
    exe = _fake_claude(tmp_path / "bin")
    (line,) = _doctor_claude_line(
        tmp_path, monkeypatch, capsys, unit_path=str(tmp_path / "bin"), shell_claude=None)
    assert "[unkn]" in line and str(exe) in line


@pytest.mark.skipif(os.name != "posix", reason="POSIX PATH and exec bits")
def test_doctor_reads_the_launchd_agent_on_macos(tmp_path, monkeypatch, capsys):
    old = _fake_claude(tmp_path / "usr-bin")
    new = _fake_claude(tmp_path / "brew-bin")
    (line,) = _doctor_claude_line(
        tmp_path, monkeypatch, capsys, system="Darwin",
        unit_path=str(tmp_path / "usr-bin"), shell_claude=str(new))
    assert "[WARN]" in line
    assert f"revivals run {old}" in line
    assert "crr launchd --install" in line
    assert "systemctl" not in line


def test_doctor_has_no_revival_claude_line_where_there_is_no_unit_to_read(
        tmp_path, monkeypatch, capsys):
    # Windows installs Scheduled Tasks that carry no PATH of their own.
    assert _doctor_claude_line(
        tmp_path, monkeypatch, capsys, system="Windows",
        unit_path="/never/read", shell_claude="/somewhere/claude") == []


def test_doctor_and_revivals_read_the_path_from_the_same_place(tmp_path, monkeypatch):
    # The check is only worth printing if it judges the PATH a revival
    # really gets: one helper feeds both.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli.systemd, "installed_revive_path", lambda home: "/svc/bin:/usr/bin")
    interactive_path.record(tmp_path, "/snap/bin", "2026-12-04T10:00:00+00:00")
    built = []
    monkeypatch.setattr(cli.tmux, "RealTmux", lambda timeout, **k: built.append(k))
    cli._real_tmux(cli._load_config())
    assert built == [{"spawn_path": cli._revival_spawn_path()}]
    assert cli._revival_spawn_path() == "/svc/bin:/usr/bin:/snap/bin"


# --- #179: why a session reads `unknown` --------------------------------------

@pytest.mark.parametrize("bridge", [None, "", "session_abc"])
@pytest.mark.parametrize("pid_matched", [True, False])
@pytest.mark.parametrize("field_present", [True, False])
def test_a_reason_is_given_exactly_when_the_reading_is_unknown(
        bridge, pid_matched, field_present):
    # The count doctor prints must be the count of cards that read unknown:
    # the reason and the reading come from the same facts and never disagree.
    reading = reach.reachability(
        bridge, pid_matched=pid_matched, field_present=field_present)
    reason = reach.unknown_reason(
        True, bridge, pid_matched=pid_matched, field_present=field_present)
    assert (reason is None) == (reading != reach.UNKNOWN)


def test_the_reasons_are_told_apart():
    assert reach.unknown_reason(
        False, None, pid_matched=False, field_present=False) == reach.NO_STATE_FILE
    # A state file whose pid is not this session's claude says nothing, even
    # when its fields are readable: it may be a dead or recycled pid's.
    assert reach.unknown_reason(
        True, "session_abc", pid_matched=False, field_present=True) == reach.PID_NOT_MATCHED
    assert reach.unknown_reason(
        True, None, pid_matched=True, field_present=False) == reach.FIELD_UNREADABLE
    assert reach.unknown_reason(
        True, "", pid_matched=True, field_present=True) == reach.FIELD_UNREADABLE


# --- #179: the verdict ---------------------------------------------------------

def test_no_live_sessions_is_ok_and_says_so():
    assert reach.coverage_check(0, {}) == (True, "no live sessions")


def test_every_live_session_readable_is_ok():
    ok, detail = reach.coverage_check(7, {})
    assert ok is True and "7" in detail and "unknown" not in detail


def test_a_few_unknown_sessions_are_reported_without_a_warning():
    ok, detail = reach.coverage_check(7, {reach.NO_STATE_FILE: 2})
    assert ok is True
    assert "2 of 7 live session(s) read Remote Control unknown" in detail
    assert "2 no state file" in detail


def test_most_live_sessions_unknown_is_a_warning_with_the_reasons():
    # The issue's own numbers: 5 of 7.
    ok, detail = reach.coverage_check(
        7, {reach.NO_STATE_FILE: 3, reach.PID_NOT_MATCHED: 2})
    assert ok is False
    assert "5 of 7 live session(s) read Remote Control unknown" in detail
    assert "3 no state file" in detail and "2 state file pid not matched" in detail
    assert "autokick never acts on unknown" in detail
    assert "blind to most live sessions" in detail


def test_the_warning_starts_above_half_not_at_it():
    # The default is the named config key, not a constant of this module.
    assert cfg.DEFAULTS["remote_control_unknown_warn_fraction"] == 0.5
    assert not hasattr(reach, "BLIND_WARN_FRACTION")
    assert reach.coverage_check(4, {reach.NO_STATE_FILE: 2})[0] is True
    assert reach.coverage_check(4, {reach.NO_STATE_FILE: 3})[0] is False
    ok, detail = reach.coverage_check(1, {reach.PID_NOT_MATCHED: 1})
    assert ok is False and "every live session" in detail


def test_the_warning_share_is_injected():
    two_of_four = (4, {reach.NO_STATE_FILE: 2})
    assert reach.coverage_check(*two_of_four, warn_fraction=0.5)[0] is True
    assert reach.coverage_check(*two_of_four, warn_fraction=0.25)[0] is False
    # 0 warns at the first session that reads unknown; 1 never warns.
    ok, detail = reach.coverage_check(100, {reach.NO_STATE_FILE: 1}, warn_fraction=0.0)
    assert ok is False
    # One of a hundred is not "most", and the line must not say it is.
    assert "most" not in detail and "every" not in detail
    assert "remote_control_unknown_warn_fraction (0)" in detail
    ok, detail = reach.coverage_check(4, {reach.NO_STATE_FILE: 4}, warn_fraction=1.0)
    assert ok is True and "4 of 4 live session(s) read Remote Control unknown" in detail
    # Nothing unknown is never a warning, whatever the share.
    assert reach.coverage_check(4, {}, warn_fraction=0.0)[0] is True


def test_reasons_with_no_sessions_are_left_out():
    _ok, detail = reach.coverage_check(3, {reach.NO_STATE_FILE: 0, reach.PID_NOT_MATCHED: 1})
    assert "no state file" not in detail


# --- #179: counted from the same facts the watchdog reads -----------------------

_BOOT = "boot-now"


def _sid(n: int) -> str:
    return f"{n:08d}-1111-4111-8111-111111111111"


def _entry(pid: int, sid: str, boot_id: str = _BOOT) -> dict:
    return new_entry(
        pid=pid, cwd="/home/u/p", host="tmux", shell="bash", boot_id=boot_id,
        now="2026-11-06T00:00:00+00:00", tmux_session=f"crr-{pid}",
        claude={"session_id": sid, "sid_source": "injected",
                "started": "2026-11-06T00:00:00+00:00", "skip_permissions": False})


def _state(pid, bridge="session_abc", field_present=True):
    return session_state.SessionState(
        pid=pid, bridge_session_id=bridge, field_present=field_present,
        status="idle", waiting_for="")


class _Boot:
    def current(self):
        return _BOOT


class _Probe:
    """Every journaled pid is alive with a terminal unless named otherwise;
    ``claude`` maps a journaled pid to the claude pids under it."""

    def __init__(self, claude, *, no_tty=(), dead=(), ps_fails=False):
        self._claude, self._no_tty, self._dead = claude, set(no_tty), set(dead)
        self._ps_fails = ps_fails

    def is_alive(self, pid):
        return pid not in self._dead

    def has_controlling_tty(self, pid):
        return pid not in self._no_tty

    def claude_pids(self, pids):
        if self._ps_fails:
            return {}
        return {p: list(self._claude.get(p, [])) for p in pids}


def _seven_sessions_five_unknown():
    """The issue's host: 7 live sessions, 2 readable, 3 with no state file,
    2 whose state file names a pid that is not their claude. Plus a ghost
    and a crashed session, which autokick never looks at and so do not
    count."""
    entries = [_entry(100 + n, _sid(n)) for n in range(1, 8)]
    entries.append(_entry(200, _sid(20)))                       # ghost: no terminal
    entries.append(_entry(300, _sid(30), boot_id="boot-before"))  # crashed: old boot
    claude = {100 + n: [1000 + n] for n in range(1, 8)}
    states = {
        _sid(1): _state(1001),                      # reachable
        _sid(2): _state(1002, bridge=None),         # unreachable: readable, and kickable
        _sid(6): _state(4242),                      # a dead process's leftover file
        _sid(7): _state(None),                      # no pid in the file at all
        _sid(20): _state(2000),
        _sid(30): _state(3000),
    }
    return entries, _Probe(claude, no_tty={200}), states


def test_coverage_counts_the_live_sessions_that_read_unknown_and_why():
    entries, probe, states = _seven_sessions_five_unknown()
    ok, detail = cli._autokick_coverage(
        entries, _Boot(), probe, cfg.Config(), read_session_state=lambda: states)
    assert ok is False
    assert "5 of 7 live session(s) read Remote Control unknown" in detail
    assert "3 no state file" in detail
    assert "2 state file pid not matched" in detail


def test_coverage_warns_at_the_configured_share():
    # 5 of 7 is a warning at the default; an owner who set the share to 0.9
    # has said it is not one, and doctor reads that setting.
    entries, probe, states = _seven_sessions_five_unknown()
    ok, detail = cli._autokick_coverage(
        entries, _Boot(), probe, cfg.Config({"remote_control_unknown_warn_fraction": 0.9}),
        read_session_state=lambda: states)
    assert ok is True
    assert "5 of 7 live session(s) read Remote Control unknown" in detail
    ok, _detail = cli._autokick_coverage(
        entries, _Boot(), probe, cfg.Config({"remote_control_unknown_warn_fraction": 0.25}),
        read_session_state=lambda: states)
    assert ok is False


def test_coverage_agrees_with_what_the_cards_show():
    # Same entries, same snapshot, same state files as the card path: the
    # number of unknowns is the same number.
    entries, probe, states = _seven_sessions_five_unknown()
    live = [e for e in entries if 100 < e["pid"] < 200]
    cards = cli._reachability_by_sid(
        live, probe, cfg.Config(), read_session_state=lambda: states)
    unknown = [e for e in live
               if cards.get(e["claude"]["session_id"], ("unknown", ""))[0] == "unknown"]
    _ok, detail = cli._autokick_coverage(
        entries, _Boot(), probe, cfg.Config(), read_session_state=lambda: states)
    assert f"{len(unknown)} of {len(live)} live session(s)" in detail


def test_coverage_names_an_unreadable_bridge_field():
    entries = [_entry(101, _sid(1))]
    ok, detail = cli._autokick_coverage(
        entries, _Boot(), _Probe({101: [1001]}), cfg.Config(),
        read_session_state=lambda: {_sid(1): _state(1001, bridge=None, field_present=False)})
    assert ok is False
    assert "1 bridgeSessionId unreadable" in detail


def test_coverage_counts_a_conversation_journaled_twice_once():
    # Two shells journal one sid; the one whose claude the state file names
    # is the running one. One readable session, not one readable and one not.
    entries = [_entry(101, _sid(1)), _entry(102, _sid(1))]
    ok, detail = cli._autokick_coverage(
        entries, _Boot(), _Probe({101: [1001], 102: []}), cfg.Config(),
        read_session_state=lambda: {_sid(1): _state(1001)})
    assert ok is True
    assert "unknown" not in detail and "1" in detail


def test_coverage_reads_nothing_while_the_watch_is_off():
    def boom(*a, **k):
        raise AssertionError("remote_control_watch is off: nothing may be read")

    probe = _Probe({})
    probe.claude_pids = boom
    probe.has_controlling_tty = boom
    ok, detail = cli._autokick_coverage(
        [_entry(101, _sid(1))], _Boot(), probe,
        cfg.Config({"remote_control_watch": False}), read_session_state=boom)
    # Not a warning: it is the owner's setting. Not silent either.
    assert ok is True
    assert "remote_control_watch is off" in detail


def test_coverage_with_no_live_session_reads_no_state_files():
    def boom():
        raise AssertionError("no live session: no state file is worth reading")

    ok, detail = cli._autokick_coverage(
        [_entry(300, _sid(30), boot_id="boot-before")], _Boot(), _Probe({}),
        cfg.Config(), read_session_state=boom)
    assert (ok, detail) == (True, "no live sessions")


def test_coverage_is_unknown_when_the_process_table_cannot_be_read():
    # An empty snapshot is "ps could not say", not "no session has a claude":
    # calling these pid-not-matched would blame the state files for it.
    entries = [_entry(101, _sid(1)), _entry(102, _sid(2))]
    ok, detail = cli._autokick_coverage(
        entries, _Boot(), _Probe({}, ps_fails=True), cfg.Config(),
        read_session_state=lambda: {_sid(1): _state(1001)})
    assert ok is None
    assert "2 live session(s)" in detail and "process table" in detail


def test_coverage_is_unknown_without_a_boot_identity():
    # No boot identity, no way to tell a live session from a crashed one.
    ok, detail = cli._autokick_coverage(
        [_entry(101, _sid(1))], None, _Probe({101: [1001]}), cfg.Config(),
        read_session_state=lambda: {})
    assert ok is None and "live" in detail


# --- #179: the doctor line -----------------------------------------------------

def _doctor_coverage_line(tmp_path, monkeypatch, capsys, entries=(), probe=None, states=None):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.boot_identity, "detect", lambda: _Boot())
    store = JournalStore(tmp_path)
    for entry in entries:
        store.write(entry)
    if probe is not None:
        for name in ("is_alive", "has_controlling_tty", "claude_pids"):
            monkeypatch.setattr(cli.process_probe.PsProcessProbe, name,
                                lambda self, *a, _f=getattr(probe, name): _f(*a))
    monkeypatch.setattr(cli.session_state, "read_all", lambda: states or {})
    assert cli.main(["doctor"]) == 0
    out = capsys.readouterr().out
    (line,) = [l for l in out.splitlines() if "] autokick coverage" in l]
    return line, out


def test_doctor_warns_when_autokick_is_blind_to_most_live_sessions(
        tmp_path, monkeypatch, capsys):
    entries, probe, states = _seven_sessions_five_unknown()
    line, out = _doctor_coverage_line(tmp_path, monkeypatch, capsys, entries, probe, states)
    assert "[WARN]" in line
    assert "5 of 7 live session(s) read Remote Control unknown" in line
    # The count of past drops still prints, and right above: the two lines
    # are read together.
    lines = out.splitlines()
    assert "bridge drops observed" in lines[lines.index(line) - 1]


def test_doctor_is_ok_with_no_live_sessions(tmp_path, monkeypatch, capsys):
    line, _out = _doctor_coverage_line(tmp_path, monkeypatch, capsys)
    assert "[ok  ]" in line and "no live sessions" in line


def test_doctor_coverage_is_unknown_when_boot_identity_cannot_be_read(
        tmp_path, monkeypatch, capsys):
    class Broken:
        def current(self):
            raise OSError("no /proc/sys/kernel/random/boot_id")

    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.boot_identity, "detect", lambda: Broken())
    JournalStore(tmp_path).write(_entry(101, _sid(1)))
    assert cli.main(["doctor"]) == 0
    (line,) = [l for l in capsys.readouterr().out.splitlines() if "] autokick coverage" in l]
    assert "[unkn]" in line
