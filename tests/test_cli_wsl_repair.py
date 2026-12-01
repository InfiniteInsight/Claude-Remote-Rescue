"""`crr wsl-repair` — status, and the consented root install (#196).

Every host touchpoint is injected: WSL and systemd detection, the systemctl
probes, the installed program, the mounts, and the command runner. Nothing
here runs anything as root or reads the real /proc mounts.
"""

import errno
import os
import sys

import pytest

from crr import cli
from crr.adapters import state_dir, systemd
from crr.adapters import wsl_repair_program as prog
from crr.core import config as cfg

C_LINE = ("163 82 0:200 / /mnt/c rw,relatime - 9p C: rw,aname=drvfs;path=C:;uid=1000;"
          "gid=1000;symlinkroot=/mnt/,cache=0x5,access=client")
D_LINE = ("164 82 0:201 / /mnt/d rw,relatime - 9p D: rw,aname=drvfs;path=D:;uid=1000;"
          "gid=1000;symlinkroot=/mnt/,cache=0x5,access=client")


@pytest.fixture
def wsl(tmp_path, monkeypatch):
    """A WSL host with systemd as PID 1, nothing installed, healthy mounts."""
    ran = []
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    monkeypatch.setattr(cli.host, "systemd_booted", lambda: True)
    monkeypatch.setattr(cli.systemd, "wsl_repair_state", lambda timeout: "missing")
    monkeypatch.setattr(cli.systemd, "wsl_repair_program_state", lambda: "missing")
    monkeypatch.setattr(cli.tab_spawn_windows, "interop_registered", lambda: True)
    monkeypatch.setattr(cli.wsl_repair_program, "read_mountinfo", lambda: C_LINE + "\n" + D_LINE)
    monkeypatch.setattr(cli.wsl_repair_program, "bounded_stat", lambda p, t: ("ok", None))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(cli, "_run_commands",
                        lambda cmds, label, **kw: ran.extend(cmds) or True)
    return ran


def _answer(monkeypatch, text):
    monkeypatch.setattr("builtins.input", lambda *a: text)


# --- refusals --------------------------------------------------------------------

@pytest.mark.parametrize("args", [[], ["--install"], ["--uninstall"], ["--print-script"]])
def test_refuses_off_wsl(wsl, monkeypatch, capsys, args):
    monkeypatch.setattr(cli.host, "is_wsl", lambda: False)
    assert cli.main(["wsl-repair", *args]) == 2
    assert "not WSL" in capsys.readouterr().err
    assert wsl == []


@pytest.mark.parametrize("args", [[], ["--install"], ["--uninstall"]])
def test_refuses_without_systemd_as_pid_1(wsl, monkeypatch, capsys, args):
    monkeypatch.setattr(cli.host, "systemd_booted", lambda: False)
    assert cli.main(["wsl-repair", *args]) == 2
    err = capsys.readouterr().err
    assert "systemd is not PID 1" in err and "systemd=true" in err
    assert wsl == []


def test_install_and_uninstall_are_mutually_exclusive(wsl):
    with pytest.raises(SystemExit) as exc:
        cli.main(["wsl-repair", "--install", "--uninstall"])
    assert exc.value.code == 2
    assert wsl == []


def test_yes_only_goes_with_install(wsl, capsys):
    assert cli.main(["wsl-repair", "--yes"]) == 2
    assert "--yes" in capsys.readouterr().err


# --- status -------------------------------------------------------------------------

def test_status_when_not_installed(wsl, capsys):
    assert cli.main(["wsl-repair"]) == 0
    out = capsys.readouterr().out
    assert "wsl-repair: not installed — run `crr wsl-repair --install`" in out
    assert "WSLInterop: registered" in out
    assert "/mnt/c: readable" in out and "/mnt/d: readable" in out
    assert "program:" not in out  # nothing installed, nothing to compare
    assert wsl == []


def test_status_when_installed_and_current(wsl, monkeypatch, capsys):
    monkeypatch.setattr(cli.systemd, "wsl_repair_state", lambda timeout: "installed")
    monkeypatch.setattr(cli.systemd, "wsl_repair_program_state", lambda: "current")
    assert cli.main(["wsl-repair"]) == 0
    out = capsys.readouterr().out
    assert "wsl-repair: installed (crr-wsl-repair.timer and crr-wsl-repair.service enabled)" in out
    assert "program: /usr/local/libexec/crr-wsl-repair matches this crr" in out


def test_status_names_an_outdated_program(wsl, monkeypatch, capsys):
    monkeypatch.setattr(cli.systemd, "wsl_repair_state", lambda timeout: "installed")
    monkeypatch.setattr(cli.systemd, "wsl_repair_program_state", lambda: "differs")
    cli.main(["wsl-repair"])
    assert "differs from this crr — rerun `crr wsl-repair --install`" in capsys.readouterr().out


def test_status_unknown_is_not_a_guess(wsl, monkeypatch, capsys):
    monkeypatch.setattr(cli.systemd, "wsl_repair_state", lambda timeout: "unknown")
    cli.main(["wsl-repair"])
    assert "wsl-repair: unknown (systemctl did not answer)" in capsys.readouterr().out


def test_status_reports_unhealthy_interop_and_mounts(wsl, monkeypatch, capsys):
    monkeypatch.setattr(cli.tab_spawn_windows, "interop_registered", lambda: False)
    answers = {"/mnt/c": ("error", OSError(errno.EIO, "Input/output error")),
               "/mnt/d": ("timeout", None)}
    monkeypatch.setattr(cli.wsl_repair_program, "bounded_stat", lambda p, t: answers[p])
    assert cli.main(["wsl-repair"]) == 0
    out = capsys.readouterr().out
    assert "WSLInterop: NOT registered" in out
    assert "/mnt/c: DEAD (Input/output error)" in out
    assert f"/mnt/d: did not answer within {prog.STAT_TIMEOUT_SECONDS}s" in out
    # Said honestly: this is crr's own namespace, not necessarily crr-web's.
    assert "this process" in out


def test_status_without_any_drvfs_mount(wsl, monkeypatch, capsys):
    monkeypatch.setattr(cli.wsl_repair_program, "read_mountinfo", lambda: "")
    cli.main(["wsl-repair"])
    assert "no DrvFs mounts" in capsys.readouterr().out


def test_status_survives_an_unreadable_mountinfo(wsl, monkeypatch, capsys):
    def boom():
        raise OSError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(cli.wsl_repair_program, "read_mountinfo", boom)
    assert cli.main(["wsl-repair"]) == 0
    assert "could not read /proc/self/mountinfo" in capsys.readouterr().out


# --- install --------------------------------------------------------------------------

def test_install_prints_what_and_why_then_installs_on_yes(wsl, monkeypatch, capsys):
    _answer(monkeypatch, "y")
    assert cli.main(["wsl-repair", "--install"]) == 0
    out = capsys.readouterr().out
    assert "as root" in out and "wsl.exe -u root" in out
    assert "2026-12-01" in out  # why
    for path in ("/usr/local/libexec/crr-wsl-repair",
                 "/etc/systemd/system/crr-wsl-repair.service",
                 "/etc/systemd/system/crr-wsl-repair.timer"):
        assert path in out
    # Both unit files are shown in full.
    assert systemd.wsl_repair_service_unit(180).strip().splitlines()[-1] in out
    assert "OnUnitInactiveSec=300s" in out and "TimeoutStartSec=180s" in out
    assert "crr wsl-repair --print-script" in out
    assert wsl == [systemd.wsl_repair_install_argv(300, 180)]
    assert "installed crr-wsl-repair" in out


def test_install_bakes_the_configured_interval_and_run_timeout(wsl, monkeypatch, tmp_path):
    (tmp_path / "config.toml").write_text(
        "wsl_repair_interval_seconds = 120\nwsl_repair_run_timeout_seconds = 90\n",
        encoding="utf-8")
    _answer(monkeypatch, "yes")
    assert cli.main(["wsl-repair", "--install"]) == 0
    assert wsl == [systemd.wsl_repair_install_argv(120, 90)]


@pytest.mark.parametrize("text", ["", "n", "no", "Y please", "sure"])
def test_install_aborts_on_anything_but_yes(wsl, monkeypatch, capsys, text):
    _answer(monkeypatch, text)
    assert cli.main(["wsl-repair", "--install"]) == 3
    assert "aborted — nothing was installed" in capsys.readouterr().err
    assert wsl == []


@pytest.mark.parametrize("exc", [EOFError, KeyboardInterrupt])
def test_install_aborts_on_eof_or_interrupt(wsl, monkeypatch, capsys, exc):
    def raise_(*a):
        raise exc

    monkeypatch.setattr("builtins.input", raise_)
    assert cli.main(["wsl-repair", "--install"]) == 3
    assert "aborted — nothing was installed" in capsys.readouterr().err
    assert wsl == []


def test_install_refuses_without_a_terminal(wsl, monkeypatch, capsys):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr("builtins.input", lambda *a: pytest.fail("prompted without a tty"))
    assert cli.main(["wsl-repair", "--install"]) == 3
    assert "--yes" in capsys.readouterr().err
    assert wsl == []


def test_install_with_yes_needs_neither_terminal_nor_prompt(wsl, monkeypatch, capsys):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr("builtins.input", lambda *a: pytest.fail("prompted despite --yes"))
    assert cli.main(["wsl-repair", "--install", "--yes"]) == 0
    assert wsl == [systemd.wsl_repair_install_argv(300, 180)]
    assert "/usr/local/libexec/crr-wsl-repair" in capsys.readouterr().out


def test_a_failed_install_says_so_and_names_the_manual_route(wsl, monkeypatch, capsys):
    shown = []

    def fail(cmds, label, **kw):
        shown.append(kw.get("shown"))
        return False

    monkeypatch.setattr(cli, "_run_commands", fail)
    _answer(monkeypatch, "y")
    assert cli.main(["wsl-repair", "--install"]) == 1
    err = capsys.readouterr().err
    assert "FAILED" in err
    assert "crr wsl-repair --print-script | sudo bash" in err
    # The 19 KB base64 script is never echoed as the "command that failed".
    assert shown == [["wsl.exe -u root -- bash -c <crr wsl-repair install script>"]]


def test_print_script_prints_exactly_the_install_script(wsl, capsys):
    assert cli.main(["wsl-repair", "--print-script"]) == 0
    assert capsys.readouterr().out == systemd.wsl_repair_install_script(300, 180) + "\n"
    assert wsl == []


# --- uninstall ---------------------------------------------------------------------------

def test_uninstall_runs_the_removal_without_a_prompt(wsl, monkeypatch, capsys):
    monkeypatch.setattr("builtins.input", lambda *a: pytest.fail("uninstall prompted"))
    assert cli.main(["wsl-repair", "--uninstall"]) == 0
    assert wsl == [systemd.wsl_repair_uninstall_argv()]
    assert "removed crr-wsl-repair" in capsys.readouterr().out


def test_a_failed_uninstall_names_the_manual_command(wsl, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_run_commands", lambda cmds, label, **kw: False)
    assert cli.main(["wsl-repair", "--uninstall"]) == 1
    err = capsys.readouterr().err
    assert "FAILED" in err
    assert "sudo bash -c 'systemctl disable --now crr-wsl-repair.timer;" in err


# --- the #195 reason points at the fix -------------------------------------------------------

def _dead_c(monkeypatch, state):
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    monkeypatch.setattr(cli.tab_spawn_windows, "wt_path", lambda: None)
    monkeypatch.setattr(cli.tab_spawn_windows, "powershell_path", lambda: None)
    monkeypatch.setattr(cli.tab_spawn_windows, "interop_registered", lambda: True)
    monkeypatch.setattr(cli.tab_spawn_windows, "_stat_mount",
                        lambda p: (_ for _ in ()).throw(OSError(errno.EIO, "Input/output error")))
    monkeypatch.setattr(cli.systemd, "wsl_repair_state", lambda timeout: state)


def test_dead_c_reason_suggests_the_repair_timer_when_it_is_missing(monkeypatch):
    _dead_c(monkeypatch, "missing")
    _spawner, _expected, reason = cli._tab_spawner_with_reason(cfg.Config())
    assert reason.startswith(cli.tab_spawn_windows.DEAD_C_DRIVE_REASON)
    assert "crr wsl-repair --install" in reason


@pytest.mark.parametrize("state", ["installed", "unknown"])
def test_dead_c_reason_has_no_hint_when_installed_or_unknown(monkeypatch, state):
    _dead_c(monkeypatch, state)
    _spawner, _expected, reason = cli._tab_spawner_with_reason(cfg.Config())
    assert reason == cli.tab_spawn_windows.DEAD_C_DRIVE_REASON


def test_interop_reason_suggests_the_repair_timer_when_it_is_missing(monkeypatch):
    # The timer re-registers a missing WSLInterop handler too.
    _dead_c(monkeypatch, "missing")
    monkeypatch.setattr(cli.tab_spawn_windows, "interop_registered", lambda: False)
    _spawner, _expected, reason = cli._tab_spawner_with_reason(cfg.Config())
    assert reason.startswith(cli.tab_spawn_windows.INTEROP_MISSING_REASON)
    assert "crr wsl-repair --install" in reason


def test_other_wsl_reasons_get_no_hint(monkeypatch):
    _dead_c(monkeypatch, "missing")
    monkeypatch.setattr(cli.tab_spawn_windows, "_stat_mount", lambda p: None)
    _spawner, _expected, reason = cli._tab_spawner_with_reason(cfg.Config())
    assert "wsl-repair" not in reason


# --- config: the reinstall hint names the right installer ---------------------------------------

@pytest.mark.parametrize("key", ["wsl_repair_interval_seconds", "wsl_repair_run_timeout_seconds"])
def test_config_set_points_wsl_repair_keys_at_their_installer(wsl, capsys, key):
    assert cli.main(["config", "set", key, "600"]) == 0
    cap = capsys.readouterr()
    assert "(takes effect: reinstall)" in cap.out
    assert cap.err == "crr config: run `crr wsl-repair --install` for this to take effect\n"
