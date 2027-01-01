"""reachable-at-boot adapters — generation asserted as text; NO registration.

Nothing here registers a Scheduled Task, writes the registry, or reboots. The
elevated register path is exercised with an injected runner in the CLI tests.
"""

import crr.adapters.boot_windows as boot_windows
from crr.adapters.boot_windows import (HOLD_FILE_NAME, TAILNET_TASK, WSL_BOOT_TASK,
                                       BootFacts, install_script,
                                       parse_epoch, read_facts,
                                       tailnet_script, wsl_boot_argument,
                                       facts_command)


def test_wsl_boot_argument_holds_the_vm_open():
    arg = wsl_boot_argument("Ubuntu-24.04", "evan")
    # -d <distro> -u <user>, and the keepalive that defeats WSL's ~60s idle
    # shutdown (otherwise the VM boots and dies before you'd notice).
    assert "-d Ubuntu-24.04" in arg
    assert "-u evan" in arg
    assert "exec sleep infinity" in arg


def test_tailnet_script_retries_until_tailscaled_is_ready():
    s = tailnet_script("infiniteinsight@gmail.com")
    assert "switch infiniteinsight@gmail.com" in s
    # A plain switch at boot races tailscaled; the script must retry.
    assert "for" in s.lower() and "start-sleep" in s.lower()


def test_install_script_registers_both_tasks_with_the_right_shape():
    s = install_script("Ubuntu-24.04", "evan", "infiniteinsight@gmail.com",
                       r"C:\ProgramData\crr\tailnet-default.ps1",
                       holder_rearm_minutes=1,
                       holder_script_path=r"C:\ProgramData\crr\wsl-holder.ps1")
    assert f"Register-ScheduledTask" in s
    assert WSL_BOOT_TASK in s and TAILNET_TASK in s
    # S4U: no stored password (PIN login), and it kept the desktop locked.
    assert "S4U" in s
    assert "AtStartup" in s
    assert "Highest" in s
    # unbounded so the sleep-infinity keepalive is not killed after 3 days
    assert "New-TimeSpan" in s or "[TimeSpan]::Zero" in s


def test_install_script_omits_the_tailnet_task_when_no_preference():
    # Single-account host: no tailnet task, no switch script.
    s = install_script("Ubuntu-24.04", "evan", None, r"C:\ProgramData\crr\x.ps1",
                       holder_rearm_minutes=1,
                       holder_script_path=r"C:\ProgramData\crr\wsl-holder.ps1")
    assert WSL_BOOT_TASK in s
    assert TAILNET_TASK not in s


def test_holder_task_rearms_after_a_distro_restart():
    # #138: `sudo reboot` inside WSL restarts the distro, not Windows, so an
    # AtStartup-only trigger never fires again and WSL idle-kills the
    # distro ~15s after every client leaves. Repeat the trigger forever;
    # IgnoreNew makes each repeat a no-op while the holder is still running.
    s = install_script("Ubuntu-24.04", "evan", "infiniteinsight@gmail.com",
                       r"C:\ProgramData\crr\t.ps1", holder_rearm_minutes=3,
                       holder_script_path=r"C:\ProgramData\crr\wsl-holder.ps1")
    wsl_part, tailnet_part = s.split(f"'{WSL_BOOT_TASK}'", 1)
    assert "-RepetitionInterval (New-TimeSpan -Minutes 3)" in wsl_part
    assert "$t.Repetition =" in wsl_part
    assert "-MultipleInstances IgnoreNew" in wsl_part
    # The tailnet switch is a one-shot at boot; repeating it would undo a
    # manual `tailscale switch` every few minutes.
    assert "Repetition" not in tailnet_part


def test_holder_task_runs_the_hold_aware_launcher_not_wsl_directly():
    # The re-arming task must be able to stay down on purpose, and only a
    # Windows-side check can decide that without booting WSL.
    s = install_script("Ubuntu-24.04", "evan", None, r"C:\ProgramData\crr\x.ps1",
                       holder_rearm_minutes=1,
                       holder_script_path=r"C:\ProgramData\crr\wsl-holder.ps1")
    assert r"Set-Content -Path 'C:\ProgramData\crr\wsl-holder.ps1'" in s
    action = [l for l in s.splitlines() if "New-ScheduledTaskAction" in l][0]
    assert "powershell.exe" in action and "wsl-holder.ps1" in action


def test_holder_script_checks_the_hold_flag_before_starting_wsl():
    ps = boot_windows.holder_script("Ubuntu-24.04", "evan")
    check = ps.index(HOLD_FILE_NAME)
    launch = ps.index("sleep infinity")
    assert check < launch
    assert "$PSScriptRoot" in ps           # flag sits next to the launcher
    for mode in ("'stop'", "'pause'", "'until-reboot'"):
        assert mode in ps
    assert "-d Ubuntu-24.04" in ps and "-u evan" in ps
    # Fail open: a broken flag must never strand the machine.
    assert "catch" in ps


def test_holder_script_holds_only_on_an_integer_version():
    # PowerShell's `$true -eq 1` and `'1' -eq 1` are both True, so a bare
    # `-eq 1` held on a flag crr's own validator and the tray app refuse.
    # ConvertFrom-Json gives an Int32 (Windows PowerShell 5.1) or an Int64
    # (PowerShell 7) for a JSON integer, and neither for true, "1" or 1.0.
    ps = boot_windows.holder_script("Ubuntu-24.04", "evan")
    assert "if (($h.v -is [int] -or $h.v -is [long]) -and $h.v -eq 1) {" in ps
    assert "if ($h.v -eq 1)" not in ps


def test_holder_control_commands_target_the_holder_task():
    assert boot_windows.end_holder_command() == ["schtasks.exe", "/end", "/tn", WSL_BOOT_TASK]
    assert boot_windows.run_holder_command() == ["schtasks.exe", "/run", "/tn", WSL_BOOT_TASK]


def test_holder_rearm_interval_has_no_default_of_its_own():
    # The interval is a named config prior (boot_holder_rearm_minutes); a
    # parameter default here would silently shadow it.
    import inspect
    param = inspect.signature(install_script).parameters["holder_rearm_minutes"]
    assert param.default is inspect.Parameter.empty


def test_parse_epoch_reads_a_numeric_line_and_rejects_junk():
    assert parse_epoch("1723668188\n") == 1723668188.0
    assert parse_epoch("") is None
    assert parse_epoch("not-a-number") is None


def test_read_facts_is_all_unknown_when_the_probe_fails():
    def boom(argv, timeout):
        raise OSError("powershell.exe not found")
    f = read_facts(run=boom)
    assert f == BootFacts(None, None, None, None, None)


def test_read_facts_composes_the_four_probe_lines_in_order(monkeypatch):
    # A known-good four-line probe result: machine boot, first login,
    # locked=1, autologin=0. Pins the field ordering `_parse_facts_text`
    # depends on -- the live host is the only other thing that exercises
    # this composition, and it isn't part of CI.
    def fake_run(argv, timeout):
        return "1723668188\n1723668209\n1\n0\n"

    monkeypatch.setattr(boot_windows, "_wsl_boot_epoch", lambda: 1723668227.5)
    f = read_facts(run=fake_run)
    assert f == BootFacts(
        machine_boot=1723668188.0,
        surface_boot=1723668227.5,
        first_login=1723668209.0,
        locked=True,
        autologin=False,
    )


def test_read_facts_reports_absent_lines_as_none(monkeypatch):
    # `-` marks an unreadable timestamp; a short/garbled probe result must
    # not be padded with a guess -- missing/short lines stay None.
    def fake_run(argv, timeout):
        return "-\n-\n0\n0\n"

    monkeypatch.setattr(boot_windows, "_wsl_boot_epoch", lambda: None)
    f = read_facts(run=fake_run)
    assert f == BootFacts(None, None, None, False, False)


def test_facts_command_is_read_only():
    # This module reads boot/login state; it must never be able to change
    # it. No Set-*, no reg add, no Register-* in the emitted script.
    argv = facts_command()
    script = " ".join(argv)
    assert "Set-" not in script
    assert "reg add" not in script
    assert "Register-" not in script
    assert "Get-" in script


# --- #85: powershell.exe is found whatever the caller's PATH ---------------
#
# `env -i crr reachable-at-boot` read "unknown": the boot-facts read named
# powershell.exe bare, and a PATH without /mnt/c/Windows/System32 (a stripped
# or non-interactive context) has no such program.

_SYSTEM32_POWERSHELL = "Windows/System32/WindowsPowerShell/v1.0/powershell.exe"


def _windows_drive(mnt, letter):
    """A fake /mnt/<letter> holding a Windows install; returns its powershell.exe."""
    exe = mnt / letter / _SYSTEM32_POWERSHELL
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"MZ")
    return exe


def _no_powershell_on_path(monkeypatch):
    monkeypatch.setattr(boot_windows.shutil, "which", lambda name: None)


def test_powershell_exe_is_the_one_on_path_when_there_is_one(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(
        boot_windows.shutil, "which",
        lambda name: seen.append(name) or "/mnt/c/WINDOWS/System32/powershell.exe")
    # A drive that also has one: PATH still wins, so nothing changes for a
    # caller whose PATH already worked.
    _windows_drive(tmp_path, "c")
    monkeypatch.setattr(boot_windows.tab_spawn_windows, "MNT_ROOT", tmp_path)
    assert boot_windows.powershell_exe() == "/mnt/c/WINDOWS/System32/powershell.exe"
    assert seen == ["powershell.exe"]


def test_powershell_exe_falls_back_to_system32_when_path_lacks_it(monkeypatch, tmp_path):
    _no_powershell_on_path(monkeypatch)
    exe = _windows_drive(tmp_path, "c")
    monkeypatch.setattr(boot_windows.tab_spawn_windows, "MNT_ROOT", tmp_path)
    assert boot_windows.powershell_exe() == str(exe)


def test_powershell_exe_finds_windows_on_a_drive_other_than_c(monkeypatch, tmp_path):
    _no_powershell_on_path(monkeypatch)
    (tmp_path / "c").mkdir()                    # a data drive, no Windows on it
    exe = _windows_drive(tmp_path, "d")
    monkeypatch.setattr(boot_windows.tab_spawn_windows, "MNT_ROOT", tmp_path)
    assert boot_windows.powershell_exe() == str(exe)


def test_powershell_exe_is_the_bare_name_when_it_is_nowhere(monkeypatch, tmp_path):
    # Not found is not an error here: the bare name fails to exec, and
    # read_facts turns that into the honest all-None it always has.
    _no_powershell_on_path(monkeypatch)
    monkeypatch.setattr(boot_windows.tab_spawn_windows, "MNT_ROOT", tmp_path / "no-mnt")
    assert boot_windows.powershell_exe() == "powershell.exe"


def test_powershell_exe_survives_an_unreadable_mount_root(monkeypatch):
    _no_powershell_on_path(monkeypatch)

    class _DeadMount:
        def glob(self, pattern):
            raise OSError(5, "Input/output error")

    monkeypatch.setattr(boot_windows.tab_spawn_windows, "MNT_ROOT", _DeadMount())
    assert boot_windows.powershell_exe() == "powershell.exe"


def test_facts_command_runs_the_powershell_it_located(monkeypatch, tmp_path):
    _no_powershell_on_path(monkeypatch)
    exe = _windows_drive(tmp_path, "c")
    monkeypatch.setattr(boot_windows.tab_spawn_windows, "MNT_ROOT", tmp_path)
    argv = facts_command()
    assert argv[0] == str(exe)
    assert argv[1:4] == ["-NoProfile", "-NonInteractive", "-Command"]


def test_read_facts_reads_the_timestamps_without_powershell_on_path(monkeypatch, tmp_path):
    # The issue's repro, end to end: PATH has no powershell.exe, Windows is
    # mounted. The read must succeed, not degrade to unknown.
    _no_powershell_on_path(monkeypatch)
    exe = _windows_drive(tmp_path, "c")
    monkeypatch.setattr(boot_windows.tab_spawn_windows, "MNT_ROOT", tmp_path)
    monkeypatch.setattr(boot_windows, "_wsl_boot_epoch", lambda: 1723668227.5)

    def run_like_exec(argv, timeout):
        if argv[0] != str(exe):                 # a bare name: nothing on PATH to exec
            raise FileNotFoundError(2, "No such file or directory", argv[0])
        return "1723668188\n1723668209\n1\n0\n"

    f = read_facts(run=run_like_exec)
    assert f.machine_boot == 1723668188.0
    assert f.surface_boot == 1723668227.5


def test_read_facts_is_still_unknown_when_powershell_is_nowhere(monkeypatch, tmp_path):
    _no_powershell_on_path(monkeypatch)
    monkeypatch.setattr(boot_windows.tab_spawn_windows, "MNT_ROOT", tmp_path / "no-mnt")

    def run_like_exec(argv, timeout):
        assert argv[0] == "powershell.exe"
        raise FileNotFoundError(2, "No such file or directory", argv[0])

    assert read_facts(run=run_like_exec) == BootFacts(None, None, None, None, None)


# ---------------------------------------------------------------------------
# Linux: linger + surface-boot facts (spec 2026-08-14, Task 5)
# ---------------------------------------------------------------------------

from crr.adapters import boot_linux


def test_linger_enabled_reads_loginctl():
    def fake(argv, timeout):
        assert "show-user" in argv
        return "Linger=yes\n"
    assert boot_linux.linger_enabled("evan", run=fake) is True

    assert boot_linux.linger_enabled(
        "evan", run=lambda a, timeout: "Linger=no\n") is False


def test_linger_unknown_when_loginctl_fails():
    def boom(argv, timeout):
        raise OSError("no loginctl")
    assert boot_linux.linger_enabled("evan", run=boom) is None


def test_linger_unknown_on_garbled_output():
    # Neither "yes" nor "no" -- must not be guessed either way.
    assert boot_linux.linger_enabled(
        "evan", run=lambda a, timeout: "garbage\n") is None


def test_linux_read_facts_all_none_on_failure():
    def boom(argv, timeout):
        raise OSError("x")
    f = boot_linux.read_facts("evan", run=boom)
    assert f.machine_boot is None and f.surface_boot is None
    assert f == BootFacts(None, None, None, None, None)


def test_linux_read_facts_composes_all_three_timestamps():
    # A known-good triple: /proc/stat btime, crr-web.service
    # ActiveEnterTimestamp (converted via `date -d`, never guessed), and
    # two `last -F --time-format iso` login lines (earliest wins). The
    # ActiveEnterTimestamp line is deliberately a bare LOCAL string with a
    # tz abbreviation `date -d` alone can resolve -- this module must not
    # attempt its own UTC-assuming conversion of it (regression coverage
    # for the boot_windows-style local/UTC mixup).
    def fake(argv, timeout):
        if argv[:2] == ["cat", "/proc/stat"]:
            return "cpu  0 0 0 0 0 0 0 0 0 0\nbtime 1723668188\nprocesses 1\n"
        if argv[:3] == ["systemctl", "--user", "show"]:
            assert "crr-web.service" in argv
            assert "ActiveEnterTimestamp" in " ".join(argv)
            return "ActiveEnterTimestamp=Thu 2026-08-14 09:16:27 EDT\n"
        if argv[:4] == ["last", "-F", "--time-format", "iso"]:
            # `last` is scoped to the requested user, not left to filter
            # client-side.
            assert argv[-1] == "evan"
            return (
                "evan  pts/1  10.0.0.6  2026-08-14T09:20:10-04:00   still logged in\n"
                "evan  pts/0  10.0.0.5  2026-08-14T09:16:49-04:00   still logged in\n"
                "\n"
                "wtmp begins 2026-08-14T09:16:49-04:00\n"
            )
        if argv[:2] == ["date", "-d"]:
            # The RAW value from systemctl must be passed through
            # unmodified -- this fake proves that, then returns a
            # distinguishable epoch to prove the caller actually consumed
            # `date`'s answer rather than computing its own.
            assert argv[2] == "Thu 2026-08-14 09:16:27 EDT"
            return "1723641387\n"
        raise AssertionError(f"unexpected argv {argv}")

    f = boot_linux.read_facts("evan", run=fake)
    assert f.machine_boot == 1723668188.0
    assert f.surface_boot == 1723641387.0
    # The earlier of the two ISO login lines wins, not the first line seen.
    from datetime import datetime
    expected_first_login = datetime.fromisoformat(
        "2026-08-14T09:16:49-04:00"
    ).timestamp()
    assert f.first_login == expected_first_login
    # Not meaningful on Linux; the verdict does not require them.
    assert f.locked is None and f.autologin is None


def test_linux_read_facts_falls_back_to_stat_and_who():
    # `cat /proc/stat` and `last -F` both fail; the fallbacks (`stat
    # /proc/1`, `who`) still produce an answer. `who`'s bare local
    # timestamp is converted via `date -d` too, and a different user's
    # login line is excluded.
    def fake(argv, timeout):
        if argv[:2] == ["cat", "/proc/stat"]:
            raise OSError("no /proc/stat")
        if argv[:2] == ["stat", "-c"]:
            return "1723668188\n"
        if argv[:3] == ["systemctl", "--user", "show"]:
            return "ActiveEnterTimestamp=\n"  # never activated
        if argv[:4] == ["last", "-F", "--time-format"]:
            raise OSError("no last binary")
        if argv == ["who"]:
            return (
                "evan     pts/0        2026-08-14 09:16 (10.0.0.5)\n"
                "root     pts/1        2026-08-14 09:10 (10.0.0.9)\n"
            )
        if argv[:2] == ["date", "-d"]:
            assert argv[2] == "2026-08-14 09:16"   # evan's line, not root's
            return "1723668960\n"
        raise AssertionError(f"unexpected argv {argv}")

    f = boot_linux.read_facts("evan", run=fake)
    assert f.machine_boot == 1723668188.0
    assert f.surface_boot is None    # "never activated" is an honest unknown
    assert f.first_login == 1723668960.0
    assert f.locked is None and f.autologin is None


def test_linux_read_facts_excludes_logins_before_machine_boot():
    # `last` walks wtmp across EVERY previous boot; a login from a prior
    # boot must not be reported as "first login this boot". machine_boot
    # is computed to fall strictly between the two login lines below, so
    # this pins the floor filter rather than an accidental ordering.
    from datetime import datetime
    machine_boot_epoch = datetime.fromisoformat("2026-08-14T09:16:00-04:00").timestamp()

    def fake(argv, timeout):
        if argv[:2] == ["cat", "/proc/stat"]:
            return f"btime {int(machine_boot_epoch)}\n"
        if argv[:3] == ["systemctl", "--user", "show"]:
            return "ActiveEnterTimestamp=\n"
        if argv[:4] == ["last", "-F", "--time-format", "iso"]:
            return (
                # Stale: before machine_boot -- a previous boot's login,
                # must be filtered out.
                "evan  pts/0  -  2026-08-14T05:00:00-04:00   still logged in\n"
                # Genuine: after machine_boot.
                "evan  pts/1  -  2026-08-14T09:20:10-04:00   still logged in\n"
            )
        raise AssertionError(f"unexpected argv {argv}")

    f = boot_linux.read_facts("evan", run=fake)
    expected = datetime.fromisoformat("2026-08-14T09:20:10-04:00").timestamp()
    assert f.first_login == expected


# ---------------------------------------------------------------------------
# macOS: LaunchDaemon boot daemon + FileVault detection (spec 2026-08-14, Task 6)
# ---------------------------------------------------------------------------

import plistlib

from crr.adapters import boot_macos


def test_web_daemon_is_a_boot_daemon_not_a_login_agent():
    parsed = plistlib.loads(
        boot_macos.web_daemon_plist("/opt/crr/bin/crr", "/usr/bin", 8765).encode())
    assert parsed["Label"] == boot_macos.DAEMON_LABEL
    # RunAtLoad + KeepAlive so it starts at boot, before login — the whole
    # point vs. crr's existing LaunchAgents which need a GUI session.
    assert parsed["RunAtLoad"] is True
    assert parsed["KeepAlive"] is True
    assert parsed["ProgramArguments"][:2] == ["/opt/crr/bin/crr", "web"]


def test_filevault_parsing():
    assert boot_macos.filevault_enabled(
        run=lambda a, timeout: "FileVault is On.\n") is True
    assert boot_macos.filevault_enabled(
        run=lambda a, timeout: "FileVault is Off.\n") is False
    assert boot_macos.filevault_enabled(
        run=lambda a, timeout: "???\n") is None


# ---------------------------------------------------------------------------
# CLI wiring: `crr reachable-at-boot` -- report, --install, --uninstall
# (spec 2026-08-14, Task 7)
# ---------------------------------------------------------------------------

from conftest import simulate_wsl_uid  # tests/ is on sys.path (no __init__.py)
from crr import cli
from crr.adapters.boot_windows import BootFacts


def _cfg():
    # tunnel_provider: "none" (spec 2026-09-02, Task 9) — these two report
    # tests drive _reachable_at_boot_report, which now also resolves a
    # tunnel selection; "none" keeps that resolution a no-op so the boot
    # verdict assertions below stay the only thing under test here.
    return {"boot_headless_window_seconds": 300, "boot_preferred_tailnet": "",
            "interop_timeout_seconds": 5, "dashboard_port": 8765,
            "tunnel_provider": "none", "boot_holder_rearm_minutes": 1}


def test_report_says_headless_when_the_facts_show_it(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    monkeypatch.setattr(cli, "_load_config", _cfg)
    # Task 9 added a real (unpatched) _tunnel_selection call to the report
    # path; without this, SettingsStore would read the developer's actual
    # state dir instead of a hermetic tmp one.
    monkeypatch.setattr(cli.state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.boot_windows, "read_facts",
                        lambda **k: BootFacts(0.0, 39.0, None, True, False))
    assert cli.main(["reachable-at-boot"]) == 0
    out = capsys.readouterr().out.lower()
    assert "headless" in out and "survivable" in out


def test_report_never_claims_headless_on_unknown(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    monkeypatch.setattr(cli, "_load_config", _cfg)
    monkeypatch.setattr(cli.state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.boot_windows, "read_facts",
                        lambda **k: BootFacts(None, None, None, None, None))
    cli.main(["reachable-at-boot"])
    out = capsys.readouterr().out.lower()
    assert "headless" not in out
    assert "unknown" in out or "could not" in out


def test_install_refuses_without_a_tty(monkeypatch, capsys):
    ran = []
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    monkeypatch.setattr(cli, "_load_config", _cfg)
    monkeypatch.setattr(cli, "_run_commands", lambda cmds, label: ran.extend(cmds) or True)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
    assert cli.main(["reachable-at-boot", "--install"]) != 0
    assert ran == []


def test_install_runs_the_generated_script_once_confirmed(monkeypatch, capsys):
    ran = []
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    simulate_wsl_uid(monkeypatch)
    monkeypatch.setattr(cli, "_load_config", _cfg)
    monkeypatch.setattr(cli, "_wsl_distro_and_user", lambda: ("Ubuntu-24.04", "evan"))
    monkeypatch.setattr(cli, "_windows_temp_dir", lambda: None)
    monkeypatch.setattr(cli, "_run_commands", lambda cmds, label: ran.extend(cmds) or True)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda *a: "y")
    assert cli.main(["reachable-at-boot", "--install"]) == 0
    assert ran, "confirmed but ran nothing"
    # the elevated register goes through powershell RunAs (mirrors harden)
    assert any("RunAs" in " ".join(c) for c in ran)


def test_install_passes_the_configured_holder_rearm_interval(monkeypatch):
    seen = {}
    real = cli.boot_windows.install_script

    def spy(*a, **k):
        seen.update(k)
        return real(*a, **k)

    monkeypatch.setattr(cli.boot_windows, "install_script", spy)
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    simulate_wsl_uid(monkeypatch)
    monkeypatch.setattr(cli, "_load_config",
                        lambda: {**_cfg(), "boot_holder_rearm_minutes": 7})
    monkeypatch.setattr(cli, "_wsl_distro_and_user", lambda: ("Ubuntu-24.04", "evan"))
    monkeypatch.setattr(cli, "_windows_temp_dir", lambda: None)
    monkeypatch.setattr(cli, "_run_commands", lambda cmds, label: True)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda *a: "y")
    assert cli.main(["reachable-at-boot", "--install"]) == 0
    assert seen["holder_rearm_minutes"] == 7


def test_macos_install_refuses_under_filevault(monkeypatch, capsys):
    monkeypatch.setattr(cli.host, "is_wsl", lambda: False)
    monkeypatch.setattr(cli.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(cli, "_load_config", _cfg)
    monkeypatch.setattr(cli.boot_macos, "filevault_enabled", lambda **k: True)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    rc = cli.main(["reachable-at-boot", "--install"])
    assert rc != 0
    assert "filevault" in capsys.readouterr().err.lower()


def test_doctor_reports_the_boot_verdict(monkeypatch, capsys):
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    monkeypatch.setattr(cli, "_load_config", _cfg)
    monkeypatch.setattr(cli.boot_windows, "read_facts",
                        lambda **k: BootFacts(0.0, 39.0, None, True, False))
    monkeypatch.setattr(cli.state_dir, "state_dir",
                        lambda: __import__("pathlib").Path("/tmp"))
    cli.main(["doctor"])
    out = capsys.readouterr().out.lower()
    assert "reachable at boot" in out and "headless" in out


def test_doctor_shows_login_only_as_a_warning_not_ok(monkeypatch, capsys):
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    monkeypatch.setattr(cli, "_load_config", _cfg)
    monkeypatch.setattr(cli.boot_windows, "read_facts",
                        lambda **k: BootFacts(0.0, 28800.0, 28795.0, True, False))
    monkeypatch.setattr(cli.state_dir, "state_dir",
                        lambda: __import__("pathlib").Path("/tmp"))
    cli.main(["doctor"])
    out = capsys.readouterr().out
    assert "WARN" in out and "reachable at boot" in out.lower()


# --- releasing the holder from inside WSL (#138 follow-up) ----------------
#
# Measured on the reference host: with the hold-aware launcher, the task's
# process is powershell.exe and `schtasks /end` kills only that — wsl.exe and
# the Linux-side `sleep infinity` survive, so WSL stays pinned. The holder's
# Linux process therefore carries an env marker crr can find and end.

def test_holder_process_carries_the_env_marker():
    arg = wsl_boot_argument("Ubuntu-24.04", "evan")
    assert f"{boot_windows.HOLDER_ENV_MARKER} exec sleep infinity" in arg


def _fake_proc(root, pid, comm, environ):
    d = root / str(pid)
    d.mkdir()
    (d / "comm").write_text(comm + "\n")
    (d / "environ").write_bytes(b"\0".join(e.encode() for e in environ) + b"\0")


def test_holder_pids_finds_only_marked_sleeps(tmp_path):
    _fake_proc(tmp_path, 10, "sleep", ["PATH=/bin", boot_windows.HOLDER_ENV_MARKER])
    _fake_proc(tmp_path, 11, "sleep", ["PATH=/bin"])            # crr awake's hold
    _fake_proc(tmp_path, 12, "bash", [boot_windows.HOLDER_ENV_MARKER])  # a child shell
    (tmp_path / "self").mkdir()                                 # non-pid entry
    assert boot_windows.holder_pids(proc_root=tmp_path) == [10]


def test_holder_pids_skips_unreadable_processes(tmp_path):
    d = tmp_path / "13"
    d.mkdir()  # no comm/environ: vanished or not ours
    assert boot_windows.holder_pids(proc_root=tmp_path) == []


# --- #142: the elevated install must actually run, and fail visibly -------

def _install_env(monkeypatch, tmp_path, run_ok=True):
    ran = []
    win_dir = tmp_path / "wintemp"
    win_dir.mkdir()
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    simulate_wsl_uid(monkeypatch)
    monkeypatch.setattr(cli, "_load_config", _cfg)
    monkeypatch.setattr(cli, "_wsl_distro_and_user", lambda: ("Ubuntu-24.04", "evan"))
    monkeypatch.setattr(cli, "_windows_temp_dir",
                        lambda: (win_dir, r"C:\Users\evan\AppData\Local\Temp"))
    monkeypatch.setattr(cli, "_run_commands",
                        lambda cmds, label: ran.extend(cmds) or run_ok)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda *a: "y")
    return ran, win_dir


def test_install_bypasses_execution_policy_for_the_staged_script(monkeypatch, tmp_path):
    # RemoteSigned (the common default) refuses an unsigned -File script
    # from a network path; Bypass is process-scoped and changes nothing else.
    ran, _ = _install_env(monkeypatch, tmp_path)
    assert cli.main(["reachable-at-boot", "--install"]) == 0
    elevated = " ".join(ran[0])
    assert "-ExecutionPolicy Bypass" in elevated


def test_install_stages_the_script_on_the_windows_side_not_unc(monkeypatch, tmp_path):
    ran, win_dir = _install_env(monkeypatch, tmp_path)
    cli.main(["reachable-at-boot", "--install"])
    elevated = " ".join(ran[0])
    assert r"C:\Users\evan\AppData\Local\Temp\crr-reachable-at-boot-install.ps1" in elevated
    assert "wsl.localhost" not in elevated
    assert (win_dir / "crr-reachable-at-boot-install.ps1").exists()


def test_install_script_logs_its_own_failure(monkeypatch, tmp_path):
    ran, win_dir = _install_env(monkeypatch, tmp_path)
    cli.main(["reachable-at-boot", "--install"])
    body = (win_dir / "crr-reachable-at-boot-install.ps1").read_text()
    assert "catch" in body and "crr-reachable-at-boot-install.log" in body


def test_a_failed_install_prints_the_elevated_error_log(monkeypatch, tmp_path, capsys):
    ran, win_dir = _install_env(monkeypatch, tmp_path, run_ok=False)

    def fail(cmds, label):
        (win_dir / "crr-reachable-at-boot-install.log").write_text(
            "Register-ScheduledTask : Access is denied.")
        return False

    monkeypatch.setattr(cli, "_run_commands", fail)
    assert cli.main(["reachable-at-boot", "--install"]) == 1
    assert "Access is denied" in capsys.readouterr().err


def test_a_stale_log_from_an_earlier_run_is_not_reported(monkeypatch, tmp_path, capsys):
    ran, win_dir = _install_env(monkeypatch, tmp_path, run_ok=False)
    (win_dir / "crr-reachable-at-boot-install.log").write_text("old failure")
    assert cli.main(["reachable-at-boot", "--install"]) == 1
    assert "old failure" not in capsys.readouterr().err
