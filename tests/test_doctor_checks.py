"""`crr doctor` checks that compare what crr believes with what the host does.

#169: nothing noticed when the installed watchdog unit's PATH ran a
different `claude` from the one the owner's shell runs. #165 fixed how that
PATH is built, but a host installed before the fix, or one where Claude Code
moved, kept running the old binary in every revival, silently.
"""

import os
import shutil
import stat
from pathlib import Path

import pytest

from crr import cli
from crr.adapters import interactive_path, state_dir
from crr.core import revive_path as rp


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
    assert "systemctl --user restart crr-web" in line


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
