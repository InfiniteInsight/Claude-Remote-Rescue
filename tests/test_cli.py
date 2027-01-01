"""CLI integration tests (the composition root wired end-to-end).

`config --effective` is pure and runs anywhere. `status --json` exercises
the real adapters (boot identity, process probe) and so is gated to Linux
— the Phase 1 headless target; DESIGN.md gates platform adapter tests
this way.
"""

import json
import os
import platform
import shutil
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import set_home, simulate_wsl_uid  # tests/ is on sys.path (no __init__.py)
from crr import cli
from crr.adapters import boot_identity, interactive_path, process_probe, session_state, state_dir, systemd
from crr.core import config as cfg
from crr.core import contracts
from crr.core import dashboard_auth
from crr.core import discovery
from crr.core.archive import ArchiveStore
from crr.core.journal import JournalStore, new_entry
from crr.core.ports import ResumeProcess, RunningSessions


@pytest.mark.skipif(platform.system() != "Linux", reason="journald source is Linux-selected")
def test_diagnose_degrades_cleanly_when_journald_absent(monkeypatch, capsys):
    # No journald on native (non-WSL) Linux => a valid payload with every
    # source marked degraded, never a crash or a silently-empty result. (On
    # macOS the log+pmset source is selected; under WSL, the WinEvent+OOM one.)
    from crr.adapters import diagnostics as diag_source
    monkeypatch.setattr(diag_source, "available", lambda: False)
    monkeypatch.setattr(cli.host, "is_wsl", lambda: False)  # pin native Linux
    rc = cli.main(["diagnose", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    contracts.validate_diagnostics_payload(payload)
    assert payload["source"] == "journald"
    assert set(payload["degraded"]) == {"boots", "prev_boot_errors", "host_events"}
    # F11: params carries the generating caps/lookback/timeout even when the
    # source degraded — the lineage is about what was ASKED, not just answered.
    assert set(payload["params"]) == {
        "lookback_boots", "event_cap", "line_cap", "scan_cap", "window_minutes",
        "timeout_seconds"}


def test_select_diag_source_uses_windows_wsl_source_when_journald_absent(monkeypatch):
    # WSL without journald -> the WinEvent+OOM source; with journald present
    # (or native Linux) -> journald.
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    monkeypatch.setattr(cli.diag_source, "available", lambda: False)
    assert cli._select_diag_source() is cli.diagnostics_windows
    monkeypatch.setattr(cli.diag_source, "available", lambda: True)
    assert cli._select_diag_source() is cli.diag_source
    monkeypatch.setattr(cli.host, "is_wsl", lambda: False)
    monkeypatch.setattr(cli.diag_source, "available", lambda: False)
    assert cli._select_diag_source() is cli.diag_source  # native Linux stays journald


def test_diagnose_selects_macos_source_and_degrades_when_tools_absent(monkeypatch, capsys):
    # Force the macOS branch on any host: the composition root picks the
    # log+pmset source, which degrades every field when its tools are absent.
    monkeypatch.setattr(cli.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(cli.diagnostics_macos, "available", lambda: False)
    rc = cli.main(["diagnose", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    contracts.validate_diagnostics_payload(payload)
    assert payload["source"] == "log+pmset"
    assert set(payload["degraded"]) == {"boots", "prev_boot_errors", "host_events"}
    assert set(payload["params"]) == {"lookback", "event_cap", "timeout_seconds"}


def test_diagnostics_params_named_per_source_semantics():
    # F11: params must record only the config keys the selected source
    # actually reads — recording e.g. macOS's timeout key for journald
    # would be a lineage lie, not a lineage.
    config = cfg.Config()
    assert cli._diagnostics_params(cli.diag_source, config) == {
        "lookback_boots": config.get("diagnose_lookback_boots"),
        "event_cap": config.get("diagnose_event_cap"),
        "line_cap": config.get("diagnose_line_cap"),
        "scan_cap": config.get("diagnose_scan_cap"),
        "window_minutes": config.get("diagnose_window_minutes"),
        "timeout_seconds": config.get("interop_timeout_seconds"),
    }
    assert cli._diagnostics_params(cli.diagnostics_macos, config) == {
        "lookback": config.get("diagnose_macos_lookback"),
        "event_cap": config.get("diagnose_event_cap"),
        "timeout_seconds": config.get("diagnose_macos_timeout_seconds"),
    }
    assert cli._diagnostics_params(cli.diagnostics_windows, config) == {
        "event_cap": config.get("diagnose_event_cap"),
        "timeout_seconds": config.get("interop_timeout_seconds"),
    }


def test_diagnostics_params_rejects_an_unrecognized_source():
    # Finding 4 (re-audit): the old code fell through to journald's params
    # for ANY source that wasn't macOS/Windows — so a future adapter would
    # silently inherit journald's lineage claim instead of failing loudly.
    config = cfg.Config()

    class _FutureSource:
        SOURCE_NAME = "future-source"

    with pytest.raises(ValueError, match="future-source"):
        cli._diagnostics_params(_FutureSource(), config)


@pytest.mark.skipif(
    platform.system() not in ("Linux", "Darwin") or shutil.which("journalctl") is None,
    reason="needs Linux journald",
)
def test_diagnose_emits_contract_valid_payload_from_journald(capsys):
    rc = cli.main(["diagnose", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    contracts.validate_diagnostics_payload(payload)
    assert payload["source"] == "journald"
    assert isinstance(payload["boots"], list)


def _diag_payload(boots):
    return {
        "contract": contracts.DIAGNOSTICS_CONTRACT_VERSION,
        "source": "journald",
        "summary": ["looks clean — no shutdown/OOM/watchdog signature found."],
        "boots": boots,
        "prev_boot_errors": [],
        "host_events": [],
        "degraded": [],
        "params": {"lookback_boots": 1, "event_cap": 50, "line_cap": 200, "timeout_seconds": 5},
    }


def test_diagnose_human_prints_source_and_boot_line(monkeypatch, capsys):
    # F12: neither consumer rendered the payload's source/boots lineage.
    boots = [{"index": -1, "boot_id": "b1", "start": "2026-07-23T00:00:00+00:00", "stop": ""}]
    monkeypatch.setattr(cli, "gather_diagnostics", lambda config: _diag_payload(boots))
    rc = cli.main(["diagnose"])
    out = capsys.readouterr().out
    assert rc == 0
    lines = out.splitlines()
    assert lines[0] == "source: journald"
    assert lines[1].startswith("boot: b1")


def test_diagnose_human_omits_boot_line_when_no_boots(monkeypatch, capsys):
    monkeypatch.setattr(cli, "gather_diagnostics", lambda config: _diag_payload([]))
    rc = cli.main(["diagnose"])
    out = capsys.readouterr().out
    assert rc == 0
    assert out.splitlines()[0] == "source: journald"
    assert "boot:" not in out


def test_web_server_serves_sessions_and_enforces_host(tmp_path):
    # Real socket + real HTTP, fake provider (no platform coupling). Proves
    # the http.server adapter wires to the pure handler end to end.
    import threading
    import urllib.error
    import urllib.request
    from http.server import ThreadingHTTPServer

    payload = {"contract": 1, "sessions": [{"pid": 7, "state": "ghost"}]}
    handler = cli.make_web_handler(lambda: payload, {"localhost", "127.0.0.1"}, (".ts.net",))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        # Allowed host -> 200 + payload + no-store.
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/sessions",
                                     headers={"Host": "localhost"})
        with urllib.request.urlopen(req, timeout=5) as r:
            assert r.status == 200
            assert r.headers["Cache-Control"] == "no-store"
            assert json.loads(r.read())["sessions"][0]["pid"] == 7

        # Disallowed Host header -> 403 (DNS-rebinding defense).
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/sessions",
                                     headers={"Host": "evil.com"})
        try:
            urllib.request.urlopen(req, timeout=5)
            assert False, "expected 403"
        except urllib.error.HTTPError as e:
            assert e.code == 403
    finally:
        server.shutdown()
        server.server_close()


def test_web_server_allowed_hosts_callable_is_resolved_per_request(tmp_path):
    """`make_web_handler`'s `allowed_hosts` may be a zero-arg callable — the
    same live-re-read pattern as `auth_enabled_fn`/`setup_mode_fn` — so a
    GUI hostname change (Settings-modal Tunnel section) takes effect on the
    very next poll, with no service restart (slice-1 ledger item). Real
    socket + real HTTP, exactly like the set-passing test above, to prove
    the resolution happens against real code, not a stub."""
    import threading
    import urllib.error
    import urllib.request
    from http.server import ThreadingHTTPServer

    hosts = {"127.0.0.1", "localhost"}
    payload = {"contract": 1, "sessions": []}
    handler = cli.make_web_handler(lambda: payload, lambda: hosts, (".ts.net",))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        # Not yet in the set -> 403.
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/sessions",
                                     headers={"Host": "crr.example.com"})
        try:
            urllib.request.urlopen(req, timeout=5)
            assert False, "expected 403 before the host was added"
        except urllib.error.HTTPError as e:
            assert e.code == 403

        # Mutate the underlying set the callable closes over — a stand-in
        # for a settings-store write made after the handler was built.
        hosts.add("crr.example.com")

        # Same handler, no restart -> the very next request sees it.
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/sessions",
                                     headers={"Host": "crr.example.com"})
        with urllib.request.urlopen(req, timeout=5) as r:
            assert r.status == 200
    finally:
        server.shutdown()
        server.server_close()


def test_systemd_says_which_claude_revivals_will_run(tmp_path, monkeypatch, capsys):
    # (#165) The owner couldn't tell revivals ran an old claude. Say it.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state" / "crr")
    monkeypatch.setattr(cli, "_resolve_crr_bin", lambda x: "/opt/crr/bin/crr")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "claude").write_text("#!/bin/sh\n")
    (bindir / "claude").chmod(0o755)
    monkeypatch.setattr(cli.systemd, "resolve_service_path", lambda *a, **k: (str(bindir), []))
    assert cli.main(["systemd"]) == 0
    assert f"revivals will run {bindir / 'claude'}" in capsys.readouterr().err


def test_systemd_print_emits_all_units_and_writes_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state" / "crr")
    monkeypatch.setattr(cli, "_resolve_crr_bin", lambda x: "/opt/crr/bin/crr")
    rc = cli.main(["systemd"])  # default: print, no --install
    out = capsys.readouterr().out
    assert rc == 0
    assert "crr-revive.service" in out and "crr-revive.timer" in out
    assert "ExecStart=/opt/crr/bin/crr revive" in out
    # crr-web.service and crr-awake.service (own unit, own lifetime — see
    # systemd.awake_service_unit's docstring) round out the four units.
    assert cli.systemd.WEB_SERVICE_NAME in out
    assert cli.systemd.AWAKE_SERVICE_NAME in out
    assert "ExecStart=/opt/crr/bin/crr awake" in out
    # XDG_STATE_HOME baked as the parent of the resolved state dir.
    assert f"Environment=XDG_STATE_HOME={tmp_path / 'state'}" in out
    # [Task 7] print mode must still list linger (enable_commands(), not the
    # critical-only split) — pinned at the CLI boundary, not just algebraically
    # in test_systemd.py, so a future cli.py swap to critical_enable_commands()
    # here would be caught.
    assert "loginctl enable-linger" in out
    # Print mode must not touch the user's systemd dir.
    assert not (tmp_path / ".config" / "systemd").exists()


@pytest.mark.skipif(
    os.name == "nt",
    reason="asserts on POSIX path literals baked into a unit's PATH=; under "
           "ntpath they acquire drive letters, so what the assertion "
           "measures is path semantics rather than crr. The rest of the "
           "systemd/launchd tests are path-agnostic and do run here",
)
def test_systemd_print_bakes_wt_exe_dir_into_path_on_wsl(tmp_path, monkeypatch, capsys):
    # [live bug, 2026-07-31] wt.exe/wsl.exe live under Windows dirs that the
    # baked SERVICE_BINARIES loop never sees, so the deployed service PATH
    # could not resolve them and the dashboard's tab spawner reported
    # unavailable. On WSL, the unit's PATH must include their dirs.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state" / "crr")
    monkeypatch.setattr(cli, "_resolve_crr_bin", lambda x: "/opt/crr/bin/crr")
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)

    def fake_which(name):
        if name == "wt.exe":
            return "/mnt/c/Users/Infin/AppData/Local/Microsoft/WindowsApps/wt.exe"
        if name == "wsl.exe":
            return "/mnt/c/windows/system32/wsl.exe"
        return f"/usr/bin/{name}"

    monkeypatch.setattr(cli.systemd.shutil, "which", fake_which)
    rc = cli.main(["systemd"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "/mnt/c/Users/Infin/AppData/Local/Microsoft/WindowsApps" in out
    assert "/mnt/c/windows/system32" in out


def test_systemd_print_does_not_consult_wt_exe_when_not_wsl(tmp_path, monkeypatch, capsys):
    # Non-WSL Linux must not warn about (or even look for) wt.exe/wsl.exe —
    # the extras are caller-supplied, SERVICE_BINARIES itself is untouched.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state" / "crr")
    monkeypatch.setattr(cli, "_resolve_crr_bin", lambda x: "/opt/crr/bin/crr")
    monkeypatch.setattr(cli.host, "is_wsl", lambda: False)
    consulted = []

    def fake_which(name):
        consulted.append(name)
        return f"/usr/bin/{name}" if name in cli.systemd.SERVICE_BINARIES else None

    monkeypatch.setattr(cli.systemd.shutil, "which", fake_which)
    rc = cli.main(["systemd"])
    assert rc == 0
    assert "wt.exe" not in consulted and "wsl.exe" not in consulted


def test_systemd_print_bakes_wsl_distro_name_when_wsl(tmp_path, monkeypatch, capsys):
    # A systemd user service does not inherit the interactive shell's
    # WSL_DISTRO_NAME any more than XDG_STATE_HOME — without baking it,
    # WindowsTerminalSpawner (read at request time via os.environ) would
    # open tabs in the host's default distro instead of this one.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state" / "crr")
    monkeypatch.setattr(cli, "_resolve_crr_bin", lambda x: "/opt/crr/bin/crr")
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    monkeypatch.setenv("WSL_DISTRO_NAME", "Ubuntu")
    monkeypatch.setattr(cli.systemd.shutil, "which", lambda name: f"/usr/bin/{name}")
    rc = cli.main(["systemd"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "Environment=WSL_DISTRO_NAME=Ubuntu" in out


def test_systemd_print_warns_accurately_when_only_tab_spawn_binaries_missing(
    tmp_path, monkeypatch, capsys
):
    # wt.exe/wsl.exe missing only degrades tab spawning (Untrack/Un-tmux/Reopen),
    # never revival — the pre-existing "revived sessions will fail on exec"
    # wording would overclaim if reused verbatim for these extras.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state" / "crr")
    monkeypatch.setattr(cli, "_resolve_crr_bin", lambda x: "/opt/crr/bin/crr")
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)

    def fake_which(name):
        return None if name in ("wt.exe", "wsl.exe") else f"/usr/bin/{name}"

    monkeypatch.setattr(cli.systemd.shutil, "which", fake_which)
    rc = cli.main(["systemd"])
    err = capsys.readouterr().err
    assert rc == 0
    assert "wt.exe" in err and "wsl.exe" in err
    assert "revived sessions will fail on exec" not in err
    assert "tab" in err.lower()


def test_systemd_print_warns_when_interop_is_unregistered_despite_wt_on_path(
    tmp_path, monkeypatch, capsys
):
    # [live bug, 2026-08-09] On DrvFs every file looks executable, so a PATH
    # check alone reports wt.exe/wsl.exe healthy while the kernel cannot exec
    # them (missing WSLInterop binfmt handler → ENOEXEC). Warning only on
    # "not found" would tell the operator tab spawning is fine when it isn't.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state" / "crr")
    monkeypatch.setattr(cli, "_resolve_crr_bin", lambda x: "/opt/crr/bin/crr")
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    monkeypatch.setattr(cli.systemd.shutil, "which", lambda name: f"/mnt/c/{name}")
    monkeypatch.setattr(cli.tab_spawn_windows, "interop_registered", lambda: False)
    rc = cli.main(["systemd"])
    err = capsys.readouterr().err
    assert rc == 0
    assert "not found on PATH" not in err  # they ARE on PATH — say the true thing
    assert "WSLInterop" in err
    assert "tab" in err.lower()
    assert "revived sessions will fail on exec" not in err


def test_systemd_print_is_silent_about_interop_when_it_is_registered(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state" / "crr")
    monkeypatch.setattr(cli, "_resolve_crr_bin", lambda x: "/opt/crr/bin/crr")
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    monkeypatch.setattr(cli.systemd.shutil, "which", lambda name: f"/mnt/c/{name}")
    monkeypatch.setattr(cli.tab_spawn_windows, "interop_registered", lambda: True)
    assert cli.main(["systemd"]) == 0
    assert "WSLInterop" not in capsys.readouterr().err


def test_systemd_print_does_not_check_interop_off_wsl(tmp_path, monkeypatch, capsys):
    # Native Linux has no interop to be missing; never consult it, never warn.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state" / "crr")
    monkeypatch.setattr(cli, "_resolve_crr_bin", lambda x: "/opt/crr/bin/crr")
    monkeypatch.setattr(cli.host, "is_wsl", lambda: False)
    monkeypatch.setattr(cli.systemd.shutil, "which", lambda name: f"/usr/bin/{name}")

    def boom():
        raise AssertionError("interop must not be consulted off WSL")

    monkeypatch.setattr(cli.tab_spawn_windows, "interop_registered", boom)
    assert cli.main(["systemd"]) == 0
    assert "WSLInterop" not in capsys.readouterr().err


def test_systemd_print_omits_wsl_distro_name_when_not_wsl(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state" / "crr")
    monkeypatch.setattr(cli, "_resolve_crr_bin", lambda x: "/opt/crr/bin/crr")
    monkeypatch.setattr(cli.host, "is_wsl", lambda: False)
    monkeypatch.setenv("WSL_DISTRO_NAME", "Ubuntu")  # e.g. stale env from another host
    monkeypatch.setattr(cli.systemd.shutil, "which", lambda name: f"/usr/bin/{name}")
    rc = cli.main(["systemd"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "WSL_DISTRO_NAME" not in out


def test_launchd_print_emits_all_agents_and_writes_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state" / "crr")
    monkeypatch.setattr(cli, "_resolve_crr_bin", lambda x: "/opt/crr/bin/crr")
    rc = cli.main(["launchd"])  # default: print, no --install
    out = capsys.readouterr().out
    assert rc == 0
    assert "com.claude-remote-rescue.revive.plist" in out
    assert "com.claude-remote-rescue.web.plist" in out
    # crr-awake (own agent, own lifetime — see launchd.awake_agent_plist's
    # docstring) rounds out the three agents.
    assert "com.claude-remote-rescue.awake.plist" in out
    assert "/opt/crr/bin/crr" in out  # baked ProgramArguments
    assert "launchctl" in out and "load" in out  # printed enable guidance
    # Print mode must not touch the user's LaunchAgents dir.
    assert not (tmp_path / "Library" / "LaunchAgents").exists()


def test_schtasks_print_emits_both_tasks_and_runs_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state" / "crr")
    monkeypatch.setattr(cli, "_resolve_crr_bin", lambda x: "/usr/bin/crr")
    monkeypatch.setattr(cli.subprocess, "run",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("print must not run schtasks")))
    rc = cli.main(["schtasks", "--port", "8378"])  # default: print
    out = capsys.readouterr().out
    assert rc == 0
    assert cli.scheduled_task.REVIVE_TASK in out and cli.scheduled_task.WEB_TASK in out
    assert "wsl.exe" in out and "/usr/bin/crr" in out
    assert "web --port 8378" in out
    assert "schtasks --install" in out  # printed install guidance


# --- F6: --port default=None, resolved from config's dashboard_port -------

def test_systemd_print_default_port_comes_from_config(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state" / "crr")
    monkeypatch.setattr(cli, "_resolve_crr_bin", lambda x: "/opt/crr/bin/crr")
    rc = cli.main(["systemd"])  # no --port -> config dashboard_port default (8377)
    out = capsys.readouterr().out
    assert rc == 0
    assert "web --port 8377" in out


def test_systemd_print_default_port_honors_config_toml_override(tmp_path, monkeypatch, capsys):
    sd = tmp_path / "state" / "crr"
    sd.mkdir(parents=True)
    (sd / "config.toml").write_text("dashboard_port = 9001\n", encoding="utf-8")
    monkeypatch.setattr(state_dir, "state_dir", lambda: sd)
    monkeypatch.setattr(cli, "_resolve_crr_bin", lambda x: "/opt/crr/bin/crr")
    rc = cli.main(["systemd"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "web --port 9001" in out


def test_systemd_print_explicit_port_still_overrides_config(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state" / "crr")
    monkeypatch.setattr(cli, "_resolve_crr_bin", lambda x: "/opt/crr/bin/crr")
    rc = cli.main(["systemd", "--port", "9999"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "web --port 9999" in out


def test_launchd_print_default_port_comes_from_config(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state" / "crr")
    monkeypatch.setattr(cli, "_resolve_crr_bin", lambda x: "/opt/crr/bin/crr")
    rc = cli.main(["launchd"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "8377" in out


def test_schtasks_print_default_port_comes_from_config(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state" / "crr")
    monkeypatch.setattr(cli, "_resolve_crr_bin", lambda x: "/usr/bin/crr")
    monkeypatch.setattr(cli.subprocess, "run",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("print must not run schtasks")))
    rc = cli.main(["schtasks"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "web --port 8377" in out


@pytest.mark.skipif(platform.system() not in ("Linux", "Darwin"),
                     reason="needs the boot-identity adapter (Linux or macOS)")
def test_web_default_port_comes_from_config(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)

    class _FakeServer:
        def __init__(self, addr, handler):
            _FakeServer.addr = addr

        def serve_forever(self):
            raise KeyboardInterrupt()

        def server_close(self):
            pass

    monkeypatch.setattr(cli, "ThreadingHTTPServer", _FakeServer)
    rc = cli.main(["web"])
    out = capsys.readouterr().out
    assert rc == 0
    assert _FakeServer.addr == ("127.0.0.1", 8377)
    assert "http://127.0.0.1:8377/" in out


@pytest.mark.skipif(platform.system() not in ("Linux", "Darwin"),
                     reason="needs the boot-identity adapter (Linux or macOS)")
def test_web_explicit_port_still_overrides_config(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)

    class _FakeServer:
        def __init__(self, addr, handler):
            _FakeServer.addr = addr

        def serve_forever(self):
            raise KeyboardInterrupt()

        def server_close(self):
            pass

    monkeypatch.setattr(cli, "ThreadingHTTPServer", _FakeServer)
    rc = cli.main(["web", "--port", "9123"])
    assert rc == 0
    assert _FakeServer.addr == ("127.0.0.1", 9123)


def test_doctor_uses_configured_interop_timeout_for_systemctl_check(tmp_path, monkeypatch, capsys):
    # F5: doctor's systemctl call literal `timeout=5` duplicated
    # interop_timeout_seconds instead of reading it.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    (tmp_path / "config.toml").write_text("interop_timeout_seconds = 42\n", encoding="utf-8")
    monkeypatch.setattr(cli.systemd, "unit_dir", lambda home: tmp_path)
    (tmp_path / cli.systemd.TIMER_NAME).write_text("", encoding="utf-8")
    (tmp_path / cli.systemd.WEB_SERVICE_NAME).write_text("", encoding="utf-8")
    monkeypatch.setattr(cli.shutil, "which",
                        lambda name: "/usr/bin/systemctl" if name == "systemctl" else None)
    captured = {}

    def fake_run(cmd, **kwargs):
        # Only the systemctl probe is under test; record its timeout. Other
        # callers (doctor's #61 deploy-drift probe) just need a well-formed
        # CompletedProcess stand-in — returncode included.
        if cmd and cmd[0].endswith("systemctl"):
            captured["timeout"] = kwargs.get("timeout")
        return SimpleNamespace(returncode=0, stdout="enabled\n", stderr="")

    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    rc = cli.main(["doctor"])
    assert rc == 0
    assert captured["timeout"] == 42


def test_doctor_sees_the_settings_overlay(tmp_path, monkeypatch, capsys):
    # The crr-owned overlay must reach doctor's config: a power/systemctl
    # check run on config.toml alone would disagree with the running loop.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    (tmp_path / "config.toml").write_text("interop_timeout_seconds = 42\n", encoding="utf-8")
    (tmp_path / "config_overrides.json").write_text(
        json.dumps({"v": 1, "values": {"interop_timeout_seconds": 77}}), encoding="utf-8")
    monkeypatch.setattr(cli.systemd, "unit_dir", lambda home: tmp_path)
    (tmp_path / cli.systemd.TIMER_NAME).write_text("", encoding="utf-8")
    (tmp_path / cli.systemd.WEB_SERVICE_NAME).write_text("", encoding="utf-8")
    monkeypatch.setattr(cli.shutil, "which",
                        lambda name: "/usr/bin/systemctl" if name == "systemctl" else None)
    captured = {}

    def fake_run(cmd, **kwargs):
        if cmd and cmd[0].endswith("systemctl"):
            captured["timeout"] = kwargs.get("timeout")
        return SimpleNamespace(returncode=0, stdout="enabled\n", stderr="")

    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    assert cli.main(["doctor"]) == 0
    assert captured["timeout"] == 77


def test_doctor_without_config_toml_still_sees_the_overlay(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    (tmp_path / "config_overrides.json").write_text(
        json.dumps({"v": 1, "values": {"interop_timeout_seconds": 77}}), encoding="utf-8")
    monkeypatch.setattr(cli.systemd, "unit_dir", lambda home: tmp_path)
    (tmp_path / cli.systemd.TIMER_NAME).write_text("", encoding="utf-8")
    (tmp_path / cli.systemd.WEB_SERVICE_NAME).write_text("", encoding="utf-8")
    monkeypatch.setattr(cli.shutil, "which",
                        lambda name: "/usr/bin/systemctl" if name == "systemctl" else None)
    captured = {}

    def fake_run(cmd, **kwargs):
        if cmd and cmd[0].endswith("systemctl"):
            captured["timeout"] = kwargs.get("timeout")
        return SimpleNamespace(returncode=0, stdout="enabled\n", stderr="")

    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    assert cli.main(["doctor"]) == 0
    assert captured["timeout"] == 77


def test_doctor_warns_about_a_corrupt_settings_overlay_once(tmp_path, monkeypatch, capsys):
    # Same convention as the malformed config.toml: one structured [WARN]
    # on stdout naming the file, and no second stderr line from _load_config.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli, "_OVERLAY_WARNED", set())
    (tmp_path / "config_overrides.json").write_text("{not json", encoding="utf-8")
    rc = cli.main(["doctor"])
    out, err = capsys.readouterr()
    assert rc == 0
    assert err == ""
    warn_lines = [l for l in out.splitlines() if "[WARN] config_overrides.json" in l]
    assert len(warn_lines) == 1
    assert str(tmp_path / "config_overrides.json") in warn_lines[0]


def test_doctor_reports_a_healthy_overlay_ok_and_an_absent_one_not_at_all(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    cli.main(["doctor"])
    assert "config_overrides.json" not in capsys.readouterr().out
    (tmp_path / "config_overrides.json").write_text(
        json.dumps({"v": 1, "values": {"zombie_strikes": 7}}), encoding="utf-8")
    cli.main(["doctor"])
    out = capsys.readouterr().out
    assert "[ok  ] config_overrides.json" in out
    assert "1 setting" in out


def test_doctor_reports_a_malformed_config_toml_exactly_once(tmp_path, monkeypatch, capsys):
    # A malformed config.toml must be reported once, not twice: doctor's
    # own [WARN] config.toml line is the single source of truth here, not
    # duplicated by a second, independent _load_config() stderr message.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    (tmp_path / "config.toml").write_text('zombie_strikes = "not-an-int"\n', encoding="utf-8")
    rc = cli.main(["doctor"])
    out, err = capsys.readouterr()
    assert rc == 0
    assert err == ""  # no duplicate "crr: ignoring bad config" on stderr
    assert out.count("zombie_strikes") == 1
    assert "[WARN] config.toml" in out


def test_systemd_install_failure_propagates(tmp_path, monkeypatch, capsys):
    """[bug 2026-07-29 / DESIGN lesson] a failed systemctl must not print the
    success line nor exit 0 — a swallowed exit code is a green checkmark."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, returncode=1)

    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    rc = cli.main(["systemd", "--install", "--crr-bin", "/usr/bin/crr"])
    out, err = capsys.readouterr()
    assert rc != 0
    assert "installed watchdog" not in out          # no success claim
    assert "exited 1" in err or "failed" in err     # failure surfaced
    assert calls                                     # commands were attempted


def test_systemd_install_success_still_reports(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(cli.subprocess, "run",
                        lambda cmd, **k: subprocess.CompletedProcess(cmd, returncode=0))
    rc = cli.main(["systemd", "--install", "--crr-bin", "/usr/bin/crr"])
    assert rc == 0
    assert "installed watchdog" in capsys.readouterr().out


def test_systemd_install_linger_failure_is_a_warning_not_a_failure(tmp_path, monkeypatch, capsys):
    """[Task 7, live evidence 2026-07-31] on WSL2 `loginctl enable-linger`
    reliably exits 1 (benign dbus quirk) while daemon-reload/enable succeed
    and the services really do run. Only linger failing must NOT fail the
    install — it must warn on stderr and still report success."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        rc = 1 if cmd == cli.systemd.linger_command() else 0
        return subprocess.CompletedProcess(cmd, returncode=rc)

    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    rc = cli.main(["systemd", "--install", "--crr-bin", "/usr/bin/crr"])
    out, err = capsys.readouterr()
    assert rc == 0
    assert "installed watchdog" in out
    assert (
        "crr systemd: warning — could not enable linger (common on WSL2); "
        "services will stop at logout unless linger is enabled another way"
    ) in err
    # Exactly one line, and NOT the generic _run_commands-style "exited 1" —
    # the whole point of bypassing _run_commands for linger.
    assert "exited 1" not in err
    assert err.count("could not enable linger") == 1
    assert cli.systemd.linger_command() in calls


def test_systemd_install_enable_failure_still_fails_even_if_linger_would_succeed(
    tmp_path, monkeypatch, capsys
):
    """A real enable failure (not linger) must still hard-fail the install —
    the linger carve-out must not swallow other failures."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    def fake_run(cmd, **kwargs):
        rc = 1 if cmd[:2] == ["systemctl", "--user"] and "enable" in cmd else 0
        return subprocess.CompletedProcess(cmd, returncode=rc)

    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    rc = cli.main(["systemd", "--install", "--crr-bin", "/usr/bin/crr"])
    out, err = capsys.readouterr()
    assert rc != 0
    assert "installed watchdog" not in out
    assert "NOT running" in err
    # The linger carve-out must not mask/mention this failure.
    assert "could not enable linger" not in err


def test_launchd_install_failure_propagates(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(cli.subprocess, "run",
                        lambda cmd, **k: subprocess.CompletedProcess(cmd, returncode=1))
    rc = cli.main(["launchd", "--install", "--crr-bin", "/usr/bin/crr"])
    assert rc != 0
    assert "installed watchdog" not in capsys.readouterr().out


def test_schtasks_install_refuses_without_schtasks_exe(monkeypatch, capsys):
    """Off Windows/WSL the old code 'created' tasks it never created."""
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    monkeypatch.setattr(cli.subprocess, "run",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("refusal must not run schtasks")))
    rc = cli.main(["schtasks", "--install", "--crr-bin", "/usr/bin/crr"])
    assert rc != 0
    assert "created watchdog" not in capsys.readouterr().out


def test_restore_is_an_alias_for_reopen(monkeypatch):
    """DESIGN names the op 'reopen/restore'; both must parse."""
    seen = {}

    def fake_reopen(args):
        seen["pid"] = args.pid
        return 0

    monkeypatch.setattr(cli, "_cmd_reopen", fake_reopen)
    assert cli.main(["restore", "--pid", "424242"]) == 0
    assert seen["pid"] == 424242
    # The primary name must still route the same way (aliases=[...] must not
    # have displaced "reopen" itself).
    assert cli.main(["reopen", "--pid", "111111"]) == 0
    assert seen["pid"] == 111111


def test_detmux_is_an_alias_for_untrack(monkeypatch):
    """Terminology change: detmux -> untrack; 'detmux' stays a deprecated
    alias (mirrors restore->reopen)."""
    seen = {}

    def fake_untrack(args):
        seen["pid"] = args.pid
        return 0

    monkeypatch.setattr(cli, "_cmd_untrack", fake_untrack)
    assert cli.main(["detmux", "424242"]) == 0
    assert seen["pid"] == 424242
    # The primary name must still route the same way (aliases=[...] must not
    # have displaced "untrack" itself).
    assert cli.main(["untrack", "111111"]) == 0
    assert seen["pid"] == 111111


def test_systemd_install_and_uninstall_together_errors(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(cli.subprocess, "run",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not run anything")))
    rc = cli.main(["systemd", "--install", "--uninstall", "--crr-bin", "/usr/bin/crr"])
    assert rc == 2


def test_systemd_uninstall_disables_and_removes_units(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    ud = tmp_path / ".config" / "systemd" / "user"
    ud.mkdir(parents=True)
    unit_names = (
        cli.systemd.SERVICE_NAME, cli.systemd.TIMER_NAME,
        cli.systemd.WEB_SERVICE_NAME, cli.systemd.AWAKE_SERVICE_NAME,
    )
    for name in unit_names:
        (ud / name).write_text("x")
    ran = []
    monkeypatch.setattr(cli.subprocess, "run",
                        lambda cmd, **k: ran.append(cmd) or subprocess.CompletedProcess(cmd, 0))
    rc = cli.main(["systemd", "--uninstall", "--crr-bin", "/usr/bin/crr"])
    assert rc == 0
    assert ["systemctl", "--user", "disable", "--now", cli.systemd.TIMER_NAME] in ran
    assert ["systemctl", "--user", "disable", "--now", cli.systemd.AWAKE_SERVICE_NAME] in ran
    assert not any((ud / n).exists() for n in unit_names)


def test_systemd_uninstall_failure_propagates(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(cli.subprocess, "run",
                        lambda cmd, **k: subprocess.CompletedProcess(cmd, 1))
    assert cli.main(["systemd", "--uninstall", "--crr-bin", "/usr/bin/crr"]) != 0


def test_launchd_install_and_uninstall_together_errors(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(cli.subprocess, "run",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not run anything")))
    rc = cli.main(["launchd", "--install", "--uninstall", "--crr-bin", "/usr/bin/crr"])
    assert rc == 2


def test_launchd_uninstall_unloads_before_removing_plists(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    ad = tmp_path / "Library" / "LaunchAgents"
    ad.mkdir(parents=True)
    (ad / cli.launchd.REVIVE_PLIST).write_text("x")
    (ad / cli.launchd.WEB_PLIST).write_text("x")
    (ad / cli.launchd.AWAKE_PLIST).write_text("x")
    seen_at_unload = {}

    def fake_run(cmd, **k):
        if cmd[:2] == ["launchctl", "unload"]:
            # The plist named in the unload command must still exist —
            # launchctl needs it present to unload.
            plist_path = Path(cmd[-1])
            seen_at_unload[str(plist_path)] = plist_path.exists()
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    rc = cli.main(["launchd", "--uninstall", "--crr-bin", "/usr/bin/crr"])
    assert rc == 0
    assert seen_at_unload[str(ad / cli.launchd.REVIVE_PLIST)] is True
    assert seen_at_unload[str(ad / cli.launchd.WEB_PLIST)] is True
    assert seen_at_unload[str(ad / cli.launchd.AWAKE_PLIST)] is True
    assert not (ad / cli.launchd.REVIVE_PLIST).exists()
    assert not (ad / cli.launchd.WEB_PLIST).exists()
    assert not (ad / cli.launchd.AWAKE_PLIST).exists()


def test_launchd_uninstall_failure_propagates(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(cli.subprocess, "run",
                        lambda cmd, **k: subprocess.CompletedProcess(cmd, 1))
    assert cli.main(["launchd", "--uninstall", "--crr-bin", "/usr/bin/crr"]) != 0


def test_schtasks_install_and_uninstall_together_errors(monkeypatch, capsys):
    monkeypatch.setattr(cli.subprocess, "run",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not run anything")))
    rc = cli.main(["schtasks", "--install", "--uninstall", "--crr-bin", "/usr/bin/crr"])
    assert rc == 2


def test_schtasks_uninstall_refuses_without_schtasks_exe(monkeypatch, capsys):
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    monkeypatch.setattr(cli.subprocess, "run",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("refusal must not run schtasks")))
    rc = cli.main(["schtasks", "--uninstall", "--crr-bin", "/usr/bin/crr"])
    assert rc != 0
    assert "removed watchdog" not in capsys.readouterr().out


def test_schtasks_uninstall_deletes_tasks(monkeypatch, capsys):
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/mnt/c/Windows/System32/schtasks.exe")
    ran = []
    monkeypatch.setattr(cli.subprocess, "run",
                        lambda cmd, **k: ran.append(cmd) or subprocess.CompletedProcess(cmd, 0))
    rc = cli.main(["schtasks", "--uninstall", "--crr-bin", "/usr/bin/crr"])
    assert rc == 0
    assert ran == cli.scheduled_task.delete_task_commands()
    assert "removed watchdog" in capsys.readouterr().out


def test_schtasks_uninstall_failure_propagates(monkeypatch, capsys):
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/mnt/c/Windows/System32/schtasks.exe")
    monkeypatch.setattr(cli.subprocess, "run",
                        lambda cmd, **k: subprocess.CompletedProcess(cmd, 1))
    rc = cli.main(["schtasks", "--uninstall", "--crr-bin", "/usr/bin/crr"])
    assert rc != 0


def test_tab_spawner_is_none_on_headless_non_wsl_linux(monkeypatch):
    # Non-WSL Linux with no display has no tabs (Phase 3 desktop needs one),
    # so reopen degrades to detached-tmux rather than erroring.
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli.host, "is_wsl", lambda: False)
    monkeypatch.setattr(cli.os, "environ", {})  # no display
    assert cli._tab_spawner(cfg.Config())[0] is None


def test_tab_spawner_selects_a_linux_terminal_on_a_desktop(monkeypatch):
    # Non-WSL Linux desktop with a display + an installed terminal.
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli.host, "is_wsl", lambda: False)
    monkeypatch.setattr(cli.os, "environ", {"DISPLAY": ":0"})
    monkeypatch.setattr(cli.tab_spawn_linux.shutil, "which",
                        lambda b: "/usr/bin/kitty" if b == "kitty" else None)
    spawner, _expected = cli._tab_spawner(cfg.Config(overrides={"terminal": "kitty"}))
    assert isinstance(spawner, cli.tab_spawn_linux.LinuxTerminalSpawner)
    assert spawner.kind == "kitty"


def test_tab_spawner_selects_windows_terminal_under_wsl(monkeypatch):
    # WSL is checked before the Linux desktop path: wt.exe wins when present
    # AND the interop handler can exec it ([live bug, 2026-08-09]).
    # The wt_probe is never called — the default is probe=False now that the
    # tier fallthrough makes it redundant (and it pops a GUI help window).
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    monkeypatch.setattr(cli.tab_spawn_windows.shutil, "which",
                        lambda b: "/mnt/c/wt.exe" if b == "wt.exe" else None)
    monkeypatch.setattr(cli.tab_spawn_windows, "interop_registered", lambda: True)

    def _boom(path, timeout):
        raise AssertionError("wt_probe must never run — it pops a GUI help window")

    monkeypatch.setattr(cli.tab_spawn_windows, "wt_probe", _boom)
    spawner, _expected = cli._tab_spawner(cfg.Config())
    assert isinstance(spawner, cli.tab_spawn_windows.WindowsTerminalSpawner)


def test_tab_spawner_default_never_runs_the_wt_window_probe(monkeypatch):
    # The wt liveness probe (wt.exe --version) pops a GUI help window —
    # never acceptable. The tier fallthrough in open_tab makes it redundant.
    # Verify that the DEFAULT call (no explicit probe= kwarg) never touches
    # wt_probe, so no call site can accidentally trigger a help popup.
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    monkeypatch.setattr(cli.tab_spawn_windows.shutil, "which",
                        lambda b: "/mnt/c/wt.exe" if b == "wt.exe" else None)
    monkeypatch.setattr(cli.tab_spawn_windows, "interop_registered", lambda: True)

    def _boom(path, timeout):
        raise AssertionError("wt_probe must never run — it pops a GUI help window")

    monkeypatch.setattr(cli.tab_spawn_windows, "wt_probe", _boom)
    spawner, expected = cli._tab_spawner(cfg.Config())
    assert isinstance(spawner, cli.tab_spawn_windows.WindowsTerminalSpawner)
    assert expected is True


def test_tab_spawner_falls_through_when_wsl_interop_is_unregistered(monkeypatch):
    # wt.exe resolves on DrvFs but cannot exec — don't hand back a spawner
    # that will only ENOEXEC; fall through to the Linux desktop detector
    # (None when headless), so reopen prints the tmux attach fallback.
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    monkeypatch.setattr(cli.tab_spawn_windows.shutil, "which",
                        lambda b: "/mnt/c/wt.exe" if b == "wt.exe" else None)
    monkeypatch.setattr(cli.tab_spawn_windows, "interop_registered", lambda: False)
    monkeypatch.setattr(cli.tab_spawn_linux, "detect", lambda *a, **k: None)
    assert cli._tab_spawner(cfg.Config())[0] is None


def test_tab_spawner_is_none_on_other_platforms(monkeypatch):
    monkeypatch.setattr(cli.platform, "system", lambda: "Windows")
    spawner, tabs_expected = cli._tab_spawner(cfg.Config())
    assert spawner is None
    assert tabs_expected is False


# --- tabs_expected ([user request, 2026-08-09]) ---------------------------
#
# "the tab is not convenience — if I am clicking reopen I want the tab."
# A revival with no tab is only degraded on a host that HAS tabs; a headless
# box, an SSH session or a systemd timer can never open one, and flagging
# those every time would make the signal worthless. _tab_spawner is the only
# place that knows which is which, so it answers both questions at once.

def test_tabs_are_expected_on_wsl_even_when_the_spawner_is_unusable(monkeypatch):
    # The case the user hit: wt.exe resolves, interop is dead, no spawner.
    # Tabs are still EXPECTED here — that is exactly what makes it degraded
    # rather than "this host doesn't do tabs".
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    monkeypatch.setattr(cli.tab_spawn_windows.shutil, "which", lambda b: "/mnt/c/wt.exe")
    monkeypatch.setattr(cli.tab_spawn_windows, "interop_registered", lambda: False)
    monkeypatch.setattr(cli.tab_spawn_linux, "detect", lambda *a, **k: None)
    spawner, tabs_expected = cli._tab_spawner(cfg.Config())
    assert spawner is None
    assert tabs_expected is True


def test_tabs_are_not_expected_on_headless_linux(monkeypatch):
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli.host, "is_wsl", lambda: False)
    monkeypatch.setattr(cli.tab_spawn_linux, "detect", lambda *a, **k: None)
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    spawner, tabs_expected = cli._tab_spawner(cfg.Config())
    assert spawner is None
    assert tabs_expected is False


def test_tabs_are_expected_on_a_linux_desktop_with_no_terminal_installed(monkeypatch):
    # A graphical session where none of the known terminals is installed is a
    # real gap the user should see, not a headless box.
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli.host, "is_wsl", lambda: False)
    monkeypatch.setattr(cli.tab_spawn_linux, "detect", lambda *a, **k: None)
    monkeypatch.setenv("DISPLAY", ":0")
    spawner, tabs_expected = cli._tab_spawner(cfg.Config())
    assert spawner is None
    assert tabs_expected is True


def test_cmd_reopen_warns_on_stderr_but_still_exits_zero_when_no_tab_opened(
    tmp_path, monkeypatch, capsys
):
    # [user request, 2026-08-09] The human needs to know the tab never came;
    # a script must not start reading a live session as a failure. So: loud
    # on stderr, exit 0.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli, "_tab_spawner_with_reason", lambda config, **k: (None, True, ""))
    monkeypatch.setattr(cli.ops, "reopen",
                        lambda *a, **k: cli.ops.OpResult(True, "reopened 42 as crr-abc12345",
                                                          degraded=True))
    monkeypatch.setattr(cli.tmux, "RealTmux", lambda *a, **k: type("T", (), {"available": lambda s: True, "attached_sessions": lambda s: set()})())
    rc = cli.main(["reopen", "--pid", "42"])
    out, err = capsys.readouterr()
    assert rc == 0
    assert "reopened 42" in out
    assert "WARNING" in err and "no tab" in err.lower()


def test_cmd_reopen_stays_quiet_when_the_tab_opened(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli, "_tab_spawner_with_reason", lambda config, **k: (None, True, ""))
    monkeypatch.setattr(cli.ops, "reopen",
                        lambda *a, **k: cli.ops.OpResult(True, "reopened 42 (opened in a new tab)"))
    monkeypatch.setattr(cli.tmux, "RealTmux", lambda *a, **k: type("T", (), {"available": lambda s: True, "attached_sessions": lambda s: set()})())
    assert cli.main(["reopen", "--pid", "42"]) == 0
    assert "WARNING" not in capsys.readouterr().err


def test_tabs_are_expected_on_macos(monkeypatch):
    monkeypatch.setattr(cli.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(cli.tab_spawn, "spawner_for",
                        lambda kind, timeout: type("S", (), {"available": lambda self: False})())
    spawner, tabs_expected = cli._tab_spawner(cfg.Config())
    assert spawner is None
    assert tabs_expected is True


def test_tab_spawner_selects_a_macos_spawner_when_app_present(monkeypatch):
    # On macOS, _tab_spawner returns the chosen spawner when its app is
    # installed (available() true), or None when it isn't.
    monkeypatch.setattr(cli.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(cli.tab_spawn.subprocess, "run",
                        lambda cmd, **kw: type("R", (), {"returncode": 0})())
    spawner, _expected = cli._tab_spawner(cfg.Config(overrides={"terminal": "iterm"}))
    assert isinstance(spawner, cli.tab_spawn.ITerm2Spawner)
    monkeypatch.setattr(cli.tab_spawn.subprocess, "run",
                        lambda cmd, **kw: type("R", (), {"returncode": 1})())
    assert cli._tab_spawner(cfg.Config())[0] is None


def test_doctor_reports_install_health(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    rc = cli.main(["doctor"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "boot-identity adapter" in out
    assert "tmux" in out
    assert "state dir" in out
    assert "crr-revive.timer" in out  # names the watchdog unit to install


def test_doctor_prints_all_six_declared_contract_versions(tmp_path, monkeypatch, capsys):
    # F8: doctor used to print 3 of 6 declared contract versions (omitting
    # archive, config-defaults, page) — an honesty gap the audit flagged.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    rc = cli.main(["doctor"])
    out = capsys.readouterr().out
    assert rc == 0
    assert f"journal v{contracts.JOURNAL_SCHEMA_VERSION}" in out
    assert f"sessions v{contracts.SESSIONS_CONTRACT_VERSION}" in out
    assert f"diagnostics v{contracts.DIAGNOSTICS_CONTRACT_VERSION}" in out
    assert f"archive v{contracts.ARCHIVE_CONTRACT_VERSION}" in out
    assert f"config-defaults v{cfg.CONFIG_DEFAULTS_VERSION}" in out
    assert f"page v{cli.web.PAGE_VERSION}" in out


def test_doctor_reports_no_tab_spawn_record(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)  # only WSL selects a tiered spawner
    cli.main(["doctor"])
    out = capsys.readouterr().out
    assert "tab spawn" in out
    assert "not yet exercised" in out


def test_doctor_omits_the_tab_spawn_line_on_a_non_wsl_host(tmp_path, monkeypatch, capsys):
    # Finding 9: macOS/native-Linux spawners never record a tier, so the
    # line would read "not yet exercised" forever — the spec says non-WSL
    # hosts omit the section entirely rather than show a permanently
    # meaningless line.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.host, "is_wsl", lambda: False)
    cli.main(["doctor"])
    out = capsys.readouterr().out
    assert "tab spawn" not in out


class _FakeBootCurrent:
    """A BootIdentity whose current() returns a fixed, injected boot id —
    so tab-spawn-health staleness tests are deterministic regardless of
    the real host's/container's actual boot id (never rely on incidentally
    matching or mismatching real environment state)."""

    def __init__(self, boot_id: str) -> None:
        self._boot_id = boot_id

    def current(self) -> str:
        return self._boot_id


class _RaisingBootCurrent:
    """A BootIdentity whose detect() succeeds but current() raises — the
    real failure mode of LinuxBootIdentity (missing
    /proc/sys/kernel/random/boot_id, e.g. some containers) and
    MacBootIdentity (subprocess.CalledProcessError from a failed sysctl
    call). `crr doctor` must survive this and keep printing every later
    check, never propagate a bare traceback."""

    def current(self) -> str:
        raise OSError("no boot_id available in this container")


def test_doctor_reports_the_aumid_tier_with_the_alias_note(tmp_path, monkeypatch, capsys):
    import json
    from crr.core import contracts, tab_health
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    monkeypatch.setattr(cli.boot_identity, "detect", lambda: _FakeBootCurrent("boot-a"))
    (tmp_path / tab_health.FILENAME).write_text(json.dumps({
        "v": contracts.TAB_HEALTH_STORE_VERSION,
        "tier": tab_health.TIER_AUMID, "detail": "",
        "ts": "2026-08-29T12:00:00Z", "boot_id": "boot-a",
    }), encoding="utf-8")
    cli.main(["doctor"])
    out = capsys.readouterr().out
    assert "app package" in out
    assert "App execution aliases" in out
    assert "2026-08-29T12:00:00Z" in out
    assert "recorded before the last reboot" not in out  # same boot — not stale


def test_doctor_warns_when_no_launcher_worked(tmp_path, monkeypatch, capsys):
    import json
    from crr.core import contracts, tab_health
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    monkeypatch.setattr(cli.boot_identity, "detect", lambda: _FakeBootCurrent("boot-a"))
    (tmp_path / tab_health.FILENAME).write_text(json.dumps({
        "v": contracts.TAB_HEALTH_STORE_VERSION,
        "tier": tab_health.TIER_NONE, "detail": "everything failed",
        "ts": "2026-08-29T12:00:00Z", "boot_id": "boot-a",
    }), encoding="utf-8")
    cli.main(["doctor"])
    out = capsys.readouterr().out
    assert "everything failed" in out


def test_doctor_does_not_flag_a_same_boot_tab_spawn_record_as_stale(tmp_path, monkeypatch, capsys):
    """Pinning the current_boot_id threading directly: a record stamped
    with the CURRENT boot must render with no staleness marker. Without
    this (and the mismatch test below), deleting `current_boot_id=...`
    from the doctor_line call entirely would pass every other doctor test
    unchanged."""
    import json
    from crr.core import contracts, tab_health
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    monkeypatch.setattr(cli.boot_identity, "detect", lambda: _FakeBootCurrent("boot-a"))
    (tmp_path / tab_health.FILENAME).write_text(json.dumps({
        "v": contracts.TAB_HEALTH_STORE_VERSION,
        "tier": tab_health.TIER_WT, "detail": "",
        "ts": "2026-08-29T12:00:00Z", "boot_id": "boot-a",
    }), encoding="utf-8")
    cli.main(["doctor"])
    out = capsys.readouterr().out
    assert "wt.exe" in out
    assert "recorded before the last reboot" not in out


def test_doctor_flags_a_pre_reboot_tab_spawn_record_as_stale(tmp_path, monkeypatch, capsys):
    """The mismatch half of the current_boot_id pin: a record stamped with
    a DIFFERENT boot id than the current one must carry the staleness
    marker."""
    import json
    from crr.core import contracts, tab_health
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    monkeypatch.setattr(cli.boot_identity, "detect", lambda: _FakeBootCurrent("boot-b"))
    (tmp_path / tab_health.FILENAME).write_text(json.dumps({
        "v": contracts.TAB_HEALTH_STORE_VERSION,
        "tier": tab_health.TIER_WT, "detail": "",
        "ts": "2026-08-29T12:00:00Z", "boot_id": "boot-a",
    }), encoding="utf-8")
    cli.main(["doctor"])
    out = capsys.readouterr().out
    assert "wt.exe" in out
    assert "recorded before the last reboot" in out


def test_doctor_survives_a_boot_identity_current_that_raises(tmp_path, monkeypatch, capsys):
    """detect() can succeed while current() fails (a container missing
    /proc/sys/kernel/random/boot_id, or a macOS sysctl call that errors).
    `crr doctor`'s whole job is to report problems, not crash — every
    later check (tab-spawn health, config, systemctl units, ...) must
    still print rather than a bare traceback losing all of them."""
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    monkeypatch.setattr(cli.boot_identity, "detect", lambda: _RaisingBootCurrent())
    rc = cli.main(["doctor"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "tab spawn" in out
    assert "not yet exercised" in out
    assert "config.toml" in out
    assert "crr-revive.timer" in out  # doctor reached its final check


def test_config_effective_lists_every_key_with_origin(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    set_home(monkeypatch, tmp_path)
    rc = cli.main(["config", "--effective"])
    out = capsys.readouterr().out
    assert rc == 0
    for key in cfg.DEFAULTS:
        assert key in out
    assert "(default)" in out


def test_config_effective_prints_defaults_version_header(tmp_path, monkeypatch, capsys):
    # F9: --effective never printed CONFIG_DEFAULTS_VERSION (zero consumers
    # could tell which default generation they were reading).
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    set_home(monkeypatch, tmp_path)
    rc = cli.main(["config", "--effective"])
    out = capsys.readouterr().out
    assert rc == 0
    lines = out.splitlines()
    assert lines[0] == f"# defaults version: {cfg.CONFIG_DEFAULTS_VERSION}"


_COMMENTED_TOML = (
    "# my hand-written config -- crr must never rewrite this\n"
    "zombie_strikes = 4   # tuned after the 2026 outage\n"
    "\n"
    "dashboard_port = 8123\n"
    "# trailing comment\n"
)


def _config_sd(tmp_path, monkeypatch, toml=_COMMENTED_TOML):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    if toml is not None:
        (tmp_path / "config.toml").write_text(toml, encoding="utf-8")
    return tmp_path


def test_set_writes_the_overlay(tmp_path, monkeypatch, capsys):
    sd = _config_sd(tmp_path, monkeypatch)
    rc = cli.main(["config", "set", "zombie_strikes", "7"])
    cap = capsys.readouterr()
    assert rc == 0
    assert "set zombie_strikes = 7 (takes effect: restart-web)" in cap.out
    assert json.loads((sd / "config_overrides.json").read_text())["values"] == {
        "zombie_strikes": 7}
    assert cli._load_config().get("zombie_strikes") == 7


def test_set_never_touches_config_toml(tmp_path, monkeypatch, capsys):
    sd = _config_sd(tmp_path, monkeypatch)
    before = (sd / "config.toml").read_bytes()
    assert cli.main(["config", "set", "zombie_strikes", "7"]) == 0
    assert cli.main(["config", "set", "discover_exclude_dirs", '["x"]']) == 0
    assert cli.main(["config", "set", "remote_control_autokick", "off"]) == 0
    assert (sd / "config.toml").read_bytes() == before
    assert cli.main(["config", "unset", "zombie_strikes"]) == 0
    assert cli.main(["config", "unset", "discover_exclude_dirs"]) == 0
    assert cli.main(["config", "unset", "remote_control_autokick"]) == 0
    assert (sd / "config.toml").read_bytes() == before


def test_set_routes_autokick_to_the_dashboard_store(tmp_path, monkeypatch, capsys):
    from crr.core import settings
    sd = _config_sd(tmp_path, monkeypatch)
    store = settings.SettingsStore(sd)
    sid = "cccccccc-3333-4333-8333-333333333333"
    store.write_session_autokick(sid, False)
    assert cli.main(["config", "set", "remote_control_autokick", "False"]) == 0
    assert "(takes effect: live)" in capsys.readouterr().out
    assert store.read_global_autokick() is False
    assert store.read_session_overrides() == {sid: False}   # carried forward
    assert not (sd / "config_overrides.json").exists()
    assert cli.main(["config", "unset", "remote_control_autokick"]) == 0
    assert store.read_global_autokick() is None
    assert store.read_session_overrides() == {sid: False}


def test_set_routes_one_tunnel_field_and_keeps_the_others(tmp_path, monkeypatch, capsys):
    from crr.core import settings
    sd = _config_sd(tmp_path, monkeypatch)
    store = settings.SettingsStore(sd)
    store.write_tunnel(provider="cloudflare", cloudflare_tunnel_name="mine")
    assert cli.main(["config", "set", "cloudflare_hostname", "crr.example.com"]) == 0
    assert store.read_tunnel() == {
        "provider": "cloudflare",
        "cloudflare_tunnel_name": "mine",
        "cloudflare_hostname": "crr.example.com",
    }
    assert cli.main(["config", "set", "tunnel_provider", "none"]) == 0
    assert store.read_tunnel()["provider"] == "none"
    assert store.read_tunnel()["cloudflare_hostname"] == "crr.example.com"
    assert cli.main(["config", "unset", "cloudflare_tunnel_name"]) == 0
    assert store.read_tunnel() == {
        "provider": "none",
        "cloudflare_tunnel_name": None,
        "cloudflare_hostname": "crr.example.com",
    }
    assert not (sd / "config_overrides.json").exists()


def test_set_refuses_an_unknown_tunnel_provider(tmp_path, monkeypatch, capsys):
    _config_sd(tmp_path, monkeypatch)
    rc = cli.main(["config", "set", "tunnel_provider", "carrier-pigeon"])
    err = capsys.readouterr().err
    assert rc == 2
    assert "carrier-pigeon" in err
    assert "Traceback" not in err


def test_set_routes_exclusions_to_their_store(tmp_path, monkeypatch, capsys):
    from crr.core import exclusions
    sd = _config_sd(tmp_path, monkeypatch)
    assert cli.main(["config", "set", "discover_exclude_dirs", '["a", "b"]']) == 0
    assert exclusions.ExclusionStore(sd).read() == ["a", "b"]
    assert not (sd / "config_overrides.json").exists()
    assert cli.main(["config", "unset", "discover_exclude_dirs"]) == 0
    assert exclusions.ExclusionStore(sd).read() == []


def test_unset_removes_the_override(tmp_path, monkeypatch, capsys):
    sd = _config_sd(tmp_path, monkeypatch)
    assert cli.main(["config", "set", "zombie_strikes", "7"]) == 0
    capsys.readouterr()
    assert cli.main(["config", "unset", "zombie_strikes"]) == 0
    assert "unset zombie_strikes" in capsys.readouterr().out
    assert cli._load_config().get("zombie_strikes") == 4     # config.toml again
    assert cli._load_config().effective()["zombie_strikes"] == (4, "configured")


def test_unset_of_a_key_never_set_is_a_noop(tmp_path, monkeypatch, capsys):
    sd = _config_sd(tmp_path, monkeypatch)
    assert cli.main(["config", "unset", "zombie_strikes"]) == 0
    assert "not overridden" in capsys.readouterr().out
    assert not (sd / "config_overrides.json").exists()


def test_set_takes_a_value_that_starts_with_a_dash_after_double_dash(
        tmp_path, monkeypatch, capsys):
    # Without `--`, argparse reads `-x` as an option; the tray always passes it.
    sd = _config_sd(tmp_path, monkeypatch)
    assert cli.main(["config", "set", "--", "wt_profile", "-x"]) == 0
    assert "set wt_profile = -x" in capsys.readouterr().out
    assert json.loads((sd / "config_overrides.json").read_text())["values"] == {
        "wt_profile": "-x"}


def test_set_unknown_key_exits_2(tmp_path, monkeypatch, capsys):
    _config_sd(tmp_path, monkeypatch)
    assert cli.main(["config", "set", "no_such_key", "1"]) == 2
    assert "no_such_key" in capsys.readouterr().err
    assert cli.main(["config", "unset", "no_such_key"]) == 2


def test_set_bad_value_exits_2_with_a_message(tmp_path, monkeypatch, capsys):
    sd = _config_sd(tmp_path, monkeypatch)
    for key, value in (("zombie_strikes", "5.0"), ("zombie_strikes", "many"),
                       ("host_allowlist_extras", '["a", 1]'),
                       ("rescue_auto_open", "maybe")):
        assert cli.main(["config", "set", key, value]) == 2
        err = capsys.readouterr().err
        assert key in err
        assert "Traceback" not in err
    assert not (sd / "config_overrides.json").exists()


@pytest.mark.parametrize("key,value", [
    ("dashboard_port", "0"), ("dashboard_port", "99999"),
    ("zombie_strikes", "-1"), ("watchdog_interval_seconds", "0"),
    ("logs_default_lines", "-5"), ("takeover_poll_seconds", "0"),
])
def test_set_refuses_an_out_of_range_value_like_a_bad_type(
        tmp_path, monkeypatch, capsys, key, value):
    # #183: exit 2 with a message and nothing written, as for a wrong type.
    sd = _config_sd(tmp_path, monkeypatch)
    assert cli.main(["config", "set", "--", key, value]) == 2
    cap = capsys.readouterr()
    assert key in cap.err
    assert "must be" in cap.err
    assert "Traceback" not in cap.err
    assert cap.out == ""
    assert not (sd / "config_overrides.json").exists()


def test_set_accepts_a_zero_that_means_off(tmp_path, monkeypatch, capsys):
    sd = _config_sd(tmp_path, monkeypatch)
    assert cli.main(["config", "set", "recall_per_session_cap", "0"]) == 0
    assert json.loads((sd / "config_overrides.json").read_text())["values"] == {
        "recall_per_session_cap": 0}


def test_set_refuses_a_fixed_key(tmp_path, monkeypatch, capsys):
    sd = _config_sd(tmp_path, monkeypatch)
    for action in (["set", "reply_tail_lines", "10"], ["unset", "reply_tail_lines"]):
        assert cli.main(["config", *action]) == 2
        err = capsys.readouterr().err
        assert "reply_tail_lines" in err
        assert "built-in prior" in err
        assert "Traceback" not in err
    assert not (sd / "config_overrides.json").exists()


def test_set_refuses_when_the_overlay_is_unreadable(tmp_path, monkeypatch, capsys):
    sd = _config_sd(tmp_path, monkeypatch)
    overlay = sd / "config_overrides.json"
    overlay.write_bytes(b"{not json")
    for action in (["set", "zombie_strikes", "7"], ["unset", "zombie_strikes"]):
        assert cli.main(["config", *action]) == 1
        err = capsys.readouterr().err
        assert "config_overrides.json" in err
        assert "Traceback" not in err
    assert overlay.read_bytes() == b"{not json"


def test_set_refuses_when_the_settings_store_is_unreadable(tmp_path, monkeypatch, capsys):
    sd = _config_sd(tmp_path, monkeypatch)
    settings_file = sd / "settings.json"
    settings_file.write_bytes(b"{not json")
    for action in (["set", "remote_control_autokick", "off"],
                   ["set", "tunnel_provider", "none"],
                   ["unset", "cloudflare_hostname"]):
        assert cli.main(["config", *action]) == 1
        err = capsys.readouterr().err
        assert "settings.json" in err
        assert "Traceback" not in err
    assert settings_file.read_bytes() == b"{not json"


def test_set_refuses_when_exclusions_are_unreadable(tmp_path, monkeypatch, capsys):
    sd = _config_sd(tmp_path, monkeypatch)
    path = sd / "exclusions.json"
    path.write_bytes(b"{not json")
    for action in (["set", "discover_exclude_dirs", '["a"]'],
                   ["unset", "discover_exclude_dirs"]):
        assert cli.main(["config", *action]) == 1
        err = capsys.readouterr().err
        assert "exclusions.json" in err
        assert "Traceback" not in err
    assert path.read_bytes() == b"{not json"


def test_set_names_the_restart_for_a_web_key(tmp_path, monkeypatch, capsys):
    _config_sd(tmp_path, monkeypatch)
    assert cli.main(["config", "set", "zombie_strikes", "7"]) == 0
    cap = capsys.readouterr()
    assert "(takes effect: restart-web)" in cap.out
    assert "crr service restart --service web" in cap.err


@pytest.mark.parametrize("web_props", [
    {"LoadState": "loaded", "KillMode": "control-group"},   # an old unit (#140)
    None,                                                   # unknown
])
def test_restart_web_hint_reinstalls_first_unless_the_restart_spares_sessions(
        tmp_path, monkeypatch, capsys, web_props):
    # The hint must never tell the user to run a command that would end
    # conversations: restarting a pre-#140 crr-web kills its cgroup's tmux.
    _config_sd(tmp_path, monkeypatch)
    monkeypatch.setattr(systemd, "web_unit_props", lambda timeout: web_props)
    assert cli.main(["config", "set", "zombie_strikes", "7"]) == 0
    assert capsys.readouterr().err == (
        "crr config: run `crr systemd --install`, then "
        "`crr service restart --service web` for this to take effect\n")


def test_restart_web_hint_is_the_bare_restart_when_it_spares_sessions(
        tmp_path, monkeypatch, capsys):
    _config_sd(tmp_path, monkeypatch)
    monkeypatch.setattr(systemd, "web_unit_props",
                        lambda timeout: {"LoadState": "loaded", "KillMode": "process"})
    assert cli.main(["config", "set", "zombie_strikes", "7"]) == 0
    assert capsys.readouterr().err == (
        "crr config: run `crr service restart --service web` for this to take effect\n")


def test_set_names_the_command_for_each_apply_kind(tmp_path, monkeypatch, capsys):
    _config_sd(tmp_path, monkeypatch)
    assert cli.main(["config", "set", "power_block_max_hours", "5"]) == 0
    assert "crr service restart --service awake" in capsys.readouterr().err
    assert cli.main(["config", "set", "dashboard_port", "9000"]) == 0
    assert "crr systemd --install" in capsys.readouterr().err
    assert cli.main(["config", "set", "power_block", "off"]) == 0
    cap = capsys.readouterr()
    assert "(takes effect: live)" in cap.out
    assert cap.err == ""


def test_set_names_the_installer_for_a_windows_installer_key(tmp_path, monkeypatch, capsys):
    _config_sd(tmp_path, monkeypatch)
    assert cli.main(["config", "set", "harden_active_hours_start", "9"]) == 0
    cap = capsys.readouterr()
    assert "(takes effect: windows-installer)" in cap.out
    assert "crr harden --apply" in cap.err
    assert cli.main(["config", "set", "boot_holder_rearm_minutes", "2"]) == 0
    assert "crr reachable-at-boot --install" in capsys.readouterr().err


def test_config_effective_still_works_without_a_subcommand(tmp_path, monkeypatch, capsys):
    _config_sd(tmp_path, monkeypatch)
    assert cli.main(["config", "set", "zombie_strikes", "7"]) == 0
    capsys.readouterr()
    assert cli.main(["config", "--effective"]) == 0
    assert "zombie_strikes = 7  (override)" in capsys.readouterr().out
    assert cli.main(["config"]) == 2


def _effective_json(capsys):
    cap = capsys.readouterr()
    return json.loads(cap.out), cap.err


def test_effective_json_validates_and_reports_every_key(tmp_path, monkeypatch, capsys):
    _config_sd(tmp_path, monkeypatch)
    assert cli.main(["config", "--effective", "--json"]) == 0
    payload, err = _effective_json(capsys)
    contracts.validate_config_payload(payload)
    assert payload["degraded"] is False
    assert set(payload["keys"]) == set(cfg.DEFAULTS)
    assert payload["keys"]["zombie_strikes"]["origin"] == "configured"   # config.toml
    assert payload["keys"]["zombie_strikes"]["value"] == 4
    assert payload["keys"]["close_grace_seconds"]["origin"] == "default"
    assert err == ""


def test_effective_json_sees_the_overlay(tmp_path, monkeypatch, capsys):
    _config_sd(tmp_path, monkeypatch)
    assert cli.main(["config", "set", "zombie_strikes", "7"]) == 0
    capsys.readouterr()
    assert cli.main(["config", "--effective", "--json"]) == 0
    payload, _ = _effective_json(capsys)
    assert payload["keys"]["zombie_strikes"]["value"] == 7
    assert payload["keys"]["zombie_strikes"]["origin"] == "override"
    assert payload["keys"]["zombie_strikes"]["default"] == 5


def test_dashboard_overrides_show_as_override_in_json(tmp_path, monkeypatch, capsys):
    _config_sd(tmp_path, monkeypatch)
    assert cli.main(["config", "set", "tunnel_provider", "cloudflare"]) == 0
    assert cli.main(["config", "set", "remote_control_autokick", "off"]) == 0
    assert cli.main(["config", "set", "cloudflare_hostname", "crr.example.com"]) == 0
    capsys.readouterr()
    assert cli.main(["config", "--effective", "--json"]) == 0
    payload, _ = _effective_json(capsys)
    keys = payload["keys"]
    assert (keys["tunnel_provider"]["value"], keys["tunnel_provider"]["origin"]) == (
        "cloudflare", "override")
    assert (keys["remote_control_autokick"]["value"],
            keys["remote_control_autokick"]["origin"]) == (False, "override")
    assert (keys["cloudflare_hostname"]["value"],
            keys["cloudflare_hostname"]["origin"]) == ("crr.example.com", "override")
    assert keys["cloudflare_tunnel_name"]["origin"] == "default"   # nothing stored
    assert payload["degraded"] is False


def test_an_unset_dashboard_override_falls_back_to_the_lower_layer(tmp_path, monkeypatch, capsys):
    _config_sd(tmp_path, monkeypatch, toml="remote_control_autokick = false\n")
    assert cli.main(["config", "set", "remote_control_autokick", "on"]) == 0
    assert cli.main(["config", "unset", "remote_control_autokick"]) == 0
    assert cli.main(["config", "set", "cloudflare_hostname", "a.example.com"]) == 0
    assert cli.main(["config", "unset", "cloudflare_hostname"]) == 0   # stores "" -> unset
    capsys.readouterr()
    assert cli.main(["config", "--effective", "--json"]) == 0
    keys = _effective_json(capsys)[0]["keys"]
    assert (keys["remote_control_autokick"]["value"],
            keys["remote_control_autokick"]["origin"]) == (False, "configured")
    assert keys["cloudflare_hostname"]["origin"] == "default"


def test_excluded_dirs_show_the_merged_list_and_override_origin(tmp_path, monkeypatch, capsys):
    _config_sd(tmp_path, monkeypatch, toml='discover_exclude_dirs = ["from-toml"]\n')
    assert cli.main(["config", "--effective", "--json"]) == 0
    key = _effective_json(capsys)[0]["keys"]["discover_exclude_dirs"]
    assert (key["value"], key["origin"]) == (["from-toml"], "configured")
    assert cli.main(["config", "set", "discover_exclude_dirs", '["x", "from-toml"]']) == 0
    capsys.readouterr()
    assert cli.main(["config", "--effective", "--json"]) == 0
    key = _effective_json(capsys)[0]["keys"]["discover_exclude_dirs"]
    assert key["value"] == ["from-toml", "x"]          # exclusions.effective(), de-duplicated
    assert key["origin"] == "override"
    assert key["default"] == [".claude-mem"]


def test_effective_json_reports_a_degraded_overlay(tmp_path, monkeypatch, capsys):
    sd = _config_sd(tmp_path, monkeypatch)
    (sd / "config_overrides.json").write_bytes(b"{not json")
    assert cli.main(["config", "--effective", "--json"]) == 0
    payload, err = _effective_json(capsys)
    contracts.validate_config_payload(payload)
    assert payload["degraded"] is True
    assert payload["keys"]["zombie_strikes"]["origin"] == "configured"   # toml + defaults
    assert "Traceback" not in err


def test_effective_json_reports_a_degraded_settings_store(tmp_path, monkeypatch, capsys):
    sd = _config_sd(tmp_path, monkeypatch)
    (sd / "settings.json").write_bytes(b"{not json")
    assert cli.main(["config", "--effective", "--json"]) == 0
    payload, err = _effective_json(capsys)
    contracts.validate_config_payload(payload)
    assert payload["degraded"] is True
    assert "settings.json" in err
    assert "Traceback" not in err


def test_effective_json_reports_degraded_exclusions(tmp_path, monkeypatch, capsys):
    sd = _config_sd(tmp_path, monkeypatch)
    (sd / "exclusions.json").write_bytes(b"{not json")
    assert cli.main(["config", "--effective", "--json"]) == 0
    payload, err = _effective_json(capsys)
    contracts.validate_config_payload(payload)
    assert payload["degraded"] is True
    assert "exclusions.json" in err
    assert "Traceback" not in err


def test_effective_text_shows_override_origins(tmp_path, monkeypatch, capsys):
    _config_sd(tmp_path, monkeypatch)
    assert cli.main(["config", "set", "zombie_strikes", "7"]) == 0
    assert cli.main(["config", "set", "power_block", "sleep"]) == 0
    capsys.readouterr()
    assert cli.main(["config", "--effective"]) == 0
    out = capsys.readouterr().out
    assert "zombie_strikes = 7  (override)" in out
    assert "power_block = 'sleep'  (override)" in out
    assert "dashboard_port = 8123  (configured)" in out
    assert "close_grace_seconds = 5  (default)" in out


def test_effective_text_shows_dashboard_owned_overrides(tmp_path, monkeypatch, capsys):
    _config_sd(tmp_path, monkeypatch, toml='discover_exclude_dirs = ["from-toml"]\n')
    assert cli.main(["config", "set", "discover_exclude_dirs", '["x"]']) == 0
    assert cli.main(["config", "set", "tunnel_provider", "none"]) == 0
    capsys.readouterr()
    assert cli.main(["config", "--effective"]) == 0
    out = capsys.readouterr().out
    assert "discover_exclude_dirs = ['from-toml', 'x']  (override)" in out
    assert "tunnel_provider = 'none'  (override)" in out


def test_a_bad_list_in_config_toml_does_not_crash_effective(tmp_path, monkeypatch, capsys):
    _config_sd(tmp_path, monkeypatch, toml="host_allowlist_extras = [1]\n")
    assert cli.main(["config", "--effective"]) == 0
    cap = capsys.readouterr()
    assert "ignoring bad config" in cap.err
    assert "host_allowlist_extras" in cap.err
    assert "Traceback" not in cap.err
    assert "host_allowlist_extras = []  (default)" in cap.out
    assert cli.main(["config", "--effective", "--json"]) == 0
    cap = capsys.readouterr()
    assert "ignoring bad config" in cap.err
    assert "Traceback" not in cap.err
    payload = json.loads(cap.out)
    contracts.validate_config_payload(payload)
    assert payload["keys"]["host_allowlist_extras"]["origin"] == "default"


@pytest.mark.parametrize("toml", [
    "dashboard_port = 0\n",
    "dashboard_port = 99999\n",
    "logs_default_lines = -5\n",
    "watchdog_interval_seconds = 0\n",
])
def test_an_out_of_range_value_in_config_toml_falls_back_like_a_bad_type(
        tmp_path, monkeypatch, capsys, toml):
    # #183: the same handling as a wrong-typed entry. The file is set aside
    # with a warning, every command keeps running on the defaults, and the
    # payload says it is degraded.
    _config_sd(tmp_path, monkeypatch, toml=toml + "zombie_strikes = 4\n")
    key = toml.split(" =")[0]
    config = cli._load_config()                      # never raises
    assert config.get(key) == cfg.DEFAULTS[key]
    assert config.get("zombie_strikes") == cfg.DEFAULTS["zombie_strikes"]
    cap = capsys.readouterr()
    assert "ignoring bad config" in cap.err
    assert key in cap.err and "must be" in cap.err
    assert cli.main(["config", "--effective", "--json"]) == 0
    cap = capsys.readouterr()
    assert "Traceback" not in cap.err
    payload = json.loads(cap.out)
    contracts.validate_config_payload(payload)
    assert payload["degraded"] is True
    assert payload["keys"][key]["origin"] == "default"
    assert payload["keys"][key]["value"] == cfg.DEFAULTS[key]


def test_an_out_of_range_value_in_the_overlay_is_dropped_alone(
        tmp_path, monkeypatch, capsys):
    # The overlay drops bad values one at a time (as for a wrong type).
    sd = _config_sd(tmp_path, monkeypatch, toml=None)
    (sd / "config_overrides.json").write_text(
        '{"v": 1, "values": {"dashboard_port": 0, "zombie_strikes": 7}}',
        encoding="utf-8")
    assert cli._load_config().get("dashboard_port") == cfg.DEFAULTS["dashboard_port"]
    assert cli.main(["config", "--effective", "--json"]) == 0
    cap = capsys.readouterr()
    payload = json.loads(cap.out)
    contracts.validate_config_payload(payload)
    assert payload["keys"]["dashboard_port"]["origin"] == "default"
    assert payload["keys"]["zombie_strikes"]["origin"] == "override"
    assert "Traceback" not in cap.err


def test_doctor_reports_an_out_of_range_config_toml_and_carries_on(
        tmp_path, monkeypatch, capsys):
    _config_sd(tmp_path, monkeypatch, toml="dashboard_port = 0\n")
    cli.main(["doctor"])
    cap = capsys.readouterr()
    assert "dashboard_port" in cap.out and "between 1 and 65535" in cap.out
    assert "Traceback" not in cap.err


def _strict_json(text):
    """json.loads that refuses NaN and Infinity, as the tray's JSON.parse does."""
    def refuse(constant):
        raise AssertionError(f"non-standard JSON constant {constant} on stdout")
    return json.loads(text, parse_constant=refuse)


@pytest.mark.parametrize("toml", [
    "context_tight_fraction = nan\n",
    "takeover_idle_seconds = inf\n",
    "takeover_idle_seconds = -inf\n",
])
def test_a_non_finite_float_in_config_toml_falls_back_like_any_bad_value(
        tmp_path, monkeypatch, capsys, toml):
    _config_sd(tmp_path, monkeypatch, toml=toml)
    assert cli.main(["config", "--effective", "--json"]) == 0
    cap = capsys.readouterr()
    assert "ignoring bad config" in cap.err
    assert "Traceback" not in cap.err
    payload = _strict_json(cap.out)
    contracts.validate_config_payload(payload)
    key = toml.split(" =")[0]
    assert payload["keys"][key]["origin"] == "default"
    assert payload["keys"][key]["value"] == cfg.DEFAULTS[key]


def test_a_non_finite_float_in_the_overlay_is_dropped(tmp_path, monkeypatch, capsys):
    sd = _config_sd(tmp_path, monkeypatch, toml=None)
    (sd / "config_overrides.json").write_text(
        '{"v": 1, "values": {"context_tight_fraction": NaN, "zombie_strikes": 7}}',
        encoding="utf-8")
    assert cli.main(["config", "--effective", "--json"]) == 0
    cap = capsys.readouterr()
    payload = _strict_json(cap.out)
    contracts.validate_config_payload(payload)
    assert payload["keys"]["context_tight_fraction"]["origin"] == "default"
    assert payload["keys"]["zombie_strikes"]["origin"] == "override"   # the rest survives
    assert "Traceback" not in cap.err


def test_effective_json_is_degraded_when_config_toml_is_set_aside(
        tmp_path, monkeypatch, capsys):
    # One bad entry makes crr ignore the whole config.toml, so every key reads
    # `default`; without `degraded` the tray would show that as the truth.
    _config_sd(tmp_path, monkeypatch, toml='zombie_strikes = "x"\ndashboard_port = 9000\n')
    assert cli.main(["config", "--effective", "--json"]) == 0
    cap = capsys.readouterr()
    payload = json.loads(cap.out)
    contracts.validate_config_payload(payload)
    assert payload["degraded"] is True
    assert payload["keys"]["dashboard_port"]["origin"] == "default"
    assert "ignoring bad config" in cap.err
    assert "config.toml" in cap.err.splitlines()[-1]       # named as a degraded source
    assert "Traceback" not in cap.err


def test_effective_json_is_not_degraded_by_a_good_config_toml(tmp_path, monkeypatch, capsys):
    _config_sd(tmp_path, monkeypatch)
    assert cli.main(["config", "--effective", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["degraded"] is False


def test_effective_autokick_is_what_the_watchdog_does_on_a_degraded_store(
        tmp_path, monkeypatch, capsys):
    # The watchdog auto-kicks nothing while settings.json is unreadable (fail
    # closed), so --effective must say off, as the dashboard card does.
    sd = _config_sd(tmp_path, monkeypatch, toml="remote_control_autokick = true\n")
    (sd / "settings.json").write_bytes(b"{not json")
    assert cli.main(["config", "--effective", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    contracts.validate_config_payload(payload)
    key = payload["keys"]["remote_control_autokick"]
    assert (key["value"], key["origin"]) == (False, "override")
    assert payload["degraded"] is True


def test_set_excluded_dirs_round_trips_the_list_effective_shows(tmp_path, monkeypatch, capsys):
    # R23: --effective shows config.toml's list plus the managed one, and the
    # tray sends back the list it shows. Entries config.toml already has are
    # not copied into exclusions.json.
    from crr.core import exclusions
    sd = _config_sd(tmp_path, monkeypatch, toml='discover_exclude_dirs = ["a"]\n')
    assert cli.main(["config", "set", "discover_exclude_dirs", '["a", "b"]']) == 0
    cap = capsys.readouterr()
    assert exclusions.ExclusionStore(sd).read() == ["b"]
    assert 'set discover_exclude_dirs = ["a", "b"] (takes effect: live)' in cap.out
    assert cli.main(["config", "--effective", "--json"]) == 0
    key = json.loads(capsys.readouterr().out)["keys"]["discover_exclude_dirs"]
    assert (key["value"], key["origin"]) == (["a", "b"], "override")


def test_set_excluded_dirs_shows_the_effective_list_including_defaults(
        tmp_path, monkeypatch, capsys):
    from crr.core import exclusions
    sd = _config_sd(tmp_path, monkeypatch, toml=None)       # baseline = the default
    assert cli.main(["config", "set", "discover_exclude_dirs",
                     '[".claude-mem", "scratch"]']) == 0
    assert exclusions.ExclusionStore(sd).read() == ["scratch"]
    assert ('set discover_exclude_dirs = [".claude-mem", "scratch"]'
            in capsys.readouterr().out)


def test_set_excluded_dirs_to_only_config_entries_clears_the_managed_list(
        tmp_path, monkeypatch, capsys):
    from crr.core import exclusions
    sd = _config_sd(tmp_path, monkeypatch, toml='discover_exclude_dirs = ["a"]\n')
    exclusions.ExclusionStore(sd).write(["old"])
    assert cli.main(["config", "set", "discover_exclude_dirs", '["a"]']) == 0
    assert exclusions.ExclusionStore(sd).read() == []
    capsys.readouterr()
    assert cli.main(["config", "--effective", "--json"]) == 0
    key = json.loads(capsys.readouterr().out)["keys"]["discover_exclude_dirs"]
    assert (key["value"], key["origin"]) == (["a"], "configured")


def test_config_set_keeps_keys_a_newer_crr_wrote(tmp_path, monkeypatch, capsys):
    # I2: a rollback's `crr config set` must not delete settings it can't read.
    sd = _config_sd(tmp_path, monkeypatch)
    path = sd / "config_overrides.json"
    path.write_text(json.dumps(
        {"v": 1, "values": {"key_from_a_newer_crr": 3, "zombie_strikes": 4}}),
        encoding="utf-8")
    assert cli.main(["config", "set", "dashboard_port", "9000"]) == 0
    assert json.loads(path.read_text())["values"] == {
        "key_from_a_newer_crr": 3, "zombie_strikes": 4, "dashboard_port": 9000}
    assert cli.main(["config", "unset", "zombie_strikes"]) == 0
    assert json.loads(path.read_text())["values"] == {
        "key_from_a_newer_crr": 3, "dashboard_port": 9000}


def test_effective_json_without_effective_is_a_usage_error(tmp_path, monkeypatch, capsys):
    _config_sd(tmp_path, monkeypatch)
    assert cli.main(["config", "--json"]) == 2


def _live_entry(pid, boot_id):
    return {
        "v": contracts.JOURNAL_SCHEMA_VERSION,
        "pid": pid,
        "boot_id": boot_id,
        "cwd": "/home/u/project",
        "host": "tmux",
        "shell": "zsh",
        "claude": {
            "session_id": "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d",
            "sid_source": "injected",
            "started": "2026-07-23T00:00:00Z",
            "skip_permissions": False,
            "agent": "claude",
        },
        "last_cmd": "claude",
        "tmux_session": None,
        "revive_strikes": 0,
        "updated": "2026-07-23T00:00:00Z",
        "revived_tx_mtime": None,
        "revived_boot": None,
        "revived_at": None,
        "host_deaths": 0,
        "origin": None,
    }


@pytest.mark.skipif(platform.system() not in ("Linux", "Darwin"), reason="needs the boot-identity adapter (Linux or macOS)")
def test_status_json_reports_live_process(tmp_path, monkeypatch, capsys):
    boot_id = boot_identity.detect().current()
    store = JournalStore(tmp_path)
    store.write(_live_entry(pid=os.getpid(), boot_id=boot_id))
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)

    rc = cli.main(["status", "--json"])
    out = capsys.readouterr().out
    assert rc == 0

    payload = json.loads(out)
    contracts.validate_sessions_payload(payload)  # emitted output honors the contract
    (card,) = payload["sessions"]
    assert card["pid"] == os.getpid()
    # This process is alive; with or without a tty it must be live or ghost.
    assert card["state"] in ("live", "ghost")


@pytest.mark.skipif(platform.system() not in ("Linux", "Darwin"), reason="needs the boot-identity adapter (Linux or macOS)")
def test_status_json_says_when_a_crashed_session_is_running_elsewhere(tmp_path, monkeypatch, capsys):
    # (#159) Without this wiring the field is permanently False.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    sid = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
    JournalStore(tmp_path).write(cli.discovery.build_adopted_entry(
        sid, "/home/u/proj", "2026-08-03T00:00:00+00:00", shell="fish"))
    monkeypatch.setattr(cli, "_live_tmux_sessions", lambda config: set())
    monkeypatch.setattr(cli.process_probe.PsProcessController, "running_sessions",
                        lambda self: RunningSessions(frozenset({sid}), frozenset()))
    assert cli.main(["status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["sessions"][0]["running_elsewhere"] is True


def test_status_line_names_a_session_running_elsewhere():
    card = {"duplicate_group": None, "sid_source": "verified", "model": "", "state": "crashed",
            "pid": 7, "sid8": "8a1b2c3d", "cwd": "/p", "revive_strikes": 0,
            "running_elsewhere": True}
    assert "running elsewhere" in cli._status_line(card)


@pytest.mark.skipif(platform.system() not in ("Linux", "Darwin"), reason="needs the boot-identity adapter (Linux or macOS)")
def test_status_json_marks_rebooted_session_crashed(tmp_path, monkeypatch, capsys):
    # An entry from a different boot must classify crashed even though its
    # pid (ours) is alive — the recycled-pid guard, end to end.
    store = JournalStore(tmp_path)
    store.write(_live_entry(pid=os.getpid(), boot_id="00000000-0000-4000-8000-000000000000"))
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)

    cli.main(["status", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert payload["sessions"][0]["state"] == "crashed"


# --------------------------------------------------------------------------
# The reachability detector on the CARD path (spec 2026-08-09, Phase 3).
# `_kick_dropped_bridges` already reads Claude Code's own state file; these
# pin the same source behind `crr status --json` / the web provider /
# `crr whoami`, and pin the cost of doing so.
# --------------------------------------------------------------------------

_SID = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"


def _no_tail_facts(monkeypatch):
    """Silence the transcript read — these tests are about the state file."""
    monkeypatch.setattr(
        cli.transcript_source, "read_tail_facts",
        lambda sid, cap, **kw: {
            "last_prompt": "", "model": "", "last_active": "", "last_reply": "",
            "title": "", "slug": "", "transcript_bytes": 0,
        },
    )


def _state(bridge_session_id, *, pid, field_present=True,
           status="waiting", waiting_for="permission prompt"):
    return session_state.SessionState(
        pid=pid, bridge_session_id=bridge_session_id,
        field_present=field_present, status=status, waiting_for=waiting_for,
    )


@pytest.mark.skipif(platform.system() not in ("Linux", "Darwin"), reason="needs the boot-identity adapter (Linux or macOS)")
def test_status_json_reports_reachability_from_the_state_file(tmp_path, monkeypatch, capsys):
    # End to end through the composition root: the card's remote_control
    # comes from Claude Code's own `bridgeSessionId`, not from counting
    # transcript records.
    boot_id = boot_identity.detect().current()
    shell_pid = os.getpid()
    JournalStore(tmp_path).write(_live_entry(pid=shell_pid, boot_id=boot_id))
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    _no_tail_facts(monkeypatch)
    monkeypatch.setattr(cli.session_state, "read_all",
                        lambda: {_SID: _state(None, pid=4242)})
    monkeypatch.setattr(process_probe.PsProcessProbe, "claude_pids",
                        lambda self, pids: {shell_pid: [4242]})

    assert cli.main(["status", "--json"]) == 0
    card = json.loads(capsys.readouterr().out)["sessions"][0]
    assert card["remote_control"] == "unreachable"
    assert card["waiting_for"] == "permission prompt"


@pytest.mark.skipif(platform.system() not in ("Linux", "Darwin"), reason="needs the boot-identity adapter (Linux or macOS)")
def test_status_json_declines_to_believe_a_state_file_whose_pid_is_not_ours(tmp_path, monkeypatch, capsys):
    # 117 of 133 state files on the author's machine belonged to dead pids
    # and 2 to RECYCLED ones. An unmatched pid is `unknown` — and its
    # `waitingFor` is exactly as untrustworthy as its bridge id, so the
    # card must not carry it either.
    boot_id = boot_identity.detect().current()
    JournalStore(tmp_path).write(_live_entry(pid=os.getpid(), boot_id=boot_id))
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    _no_tail_facts(monkeypatch)
    monkeypatch.setattr(cli.session_state, "read_all",
                        lambda: {_SID: _state(None, pid=4242)})
    monkeypatch.setattr(process_probe.PsProcessProbe, "claude_pids",
                        lambda self, pids: {})

    assert cli.main(["status", "--json"]) == 0
    card = json.loads(capsys.readouterr().out)["sessions"][0]
    assert card["remote_control"] == "unknown"
    assert card["waiting_for"] == ""


@pytest.mark.skipif(platform.system() not in ("Linux", "Darwin"), reason="needs the boot-identity adapter (Linux or macOS)")
def test_status_json_probes_the_process_table_once_for_all_cards(tmp_path, monkeypatch, capsys):
    # The dashboard polls every 5s. A per-card `ps` snapshot would cost
    # ~204 forks/minute at the 17 cards measured on the author's machine,
    # forever. One batched query per poll, exactly like `controlling_ttys`.
    boot_id = boot_identity.detect().current()
    store = JournalStore(tmp_path)
    store.write(_live_entry(pid=os.getpid(), boot_id=boot_id))
    for pid, sid in ((424242, "11111111-1111-4111-8111-111111111111"),
                     (424243, "22222222-2222-4222-8222-222222222222")):
        entry = _live_entry(pid=pid, boot_id=boot_id)
        entry["claude"]["session_id"] = sid
        store.write(entry)
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    _no_tail_facts(monkeypatch)
    monkeypatch.setattr(cli.session_state, "read_all",
                        lambda: {_SID: _state("bridge-abc", pid=4242)})
    calls = []
    monkeypatch.setattr(
        process_probe.PsProcessProbe, "claude_pids",
        lambda self, pids: (calls.append(list(pids)), {})[1],
    )

    assert cli.main(["status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert len(payload["sessions"]) == 3
    assert len(calls) == 1, f"one snapshot per poll, not one per card: {calls}"
    assert sorted(calls[0]) == sorted([os.getpid(), 424242, 424243])


@pytest.mark.skipif(platform.system() not in ("Linux", "Darwin"), reason="needs the boot-identity adapter (Linux or macOS)")
def test_status_json_remote_control_is_unknown_when_watch_is_disabled(tmp_path, monkeypatch, capsys):
    # End-to-end through `crr status --json`: with `remote_control_watch`
    # off the card reads "unknown", never a positive claim — even though a
    # readable state file says the bridge is up. Turning the watch off asks
    # crr to stop looking; the honest report of not looking is "unknown".
    boot_id = boot_identity.detect().current()
    JournalStore(tmp_path).write(_live_entry(pid=os.getpid(), boot_id=boot_id))
    (tmp_path / "config.toml").write_text("remote_control_watch = false\n", encoding="utf-8")
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    _no_tail_facts(monkeypatch)
    monkeypatch.setattr(cli.session_state, "read_all",
                        lambda: {_SID: _state("bridge-abc", pid=os.getpid())})

    assert cli.main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["sessions"][0]["remote_control"] == "unknown"


# --- the Claude Code version per card (sessions contract v22) ---------------

def _vstate(version, *, pid):
    return session_state.SessionState(
        pid=pid, bridge_session_id="bridge-abc", field_present=True,
        status="idle", waiting_for="", version=version)


def test_claude_versions_needs_the_same_pid_match_as_reachability():
    entries = [
        {"pid": 1, "claude": {"session_id": "a"}},     # state pid is its claude
        {"pid": 2, "claude": {"session_id": "b"}},     # state pid is a stranger's
        {"pid": 3, "claude": {"session_id": "c"}},     # no state file
        {"pid": 4, "claude": {"session_id": "d"}},     # matched, version unreadable
        {"pid": 5, "claude": None},                    # a plain shell
    ]
    states = {"a": _vstate("2.1.358", pid=77), "b": _vstate("2.0.1", pid=88),
              "d": _vstate(None, pid=99)}
    owners = {1: [77], 2: [55], 4: [99]}
    assert cli._claude_versions(entries, owners, states) == {1: "2.1.358"}


def test_claude_versions_of_two_entries_sharing_a_sid_goes_to_the_one_that_runs_it():
    entries = [{"pid": 1, "claude": {"session_id": "a"}},
               {"pid": 2, "claude": {"session_id": "a"}}]
    assert cli._claude_versions(
        entries, {2: [77]}, {"a": _vstate("2.1.358", pid=77)}) == {2: "2.1.358"}


@pytest.mark.skipif(platform.system() not in ("Linux", "Darwin"), reason="needs the boot-identity adapter (Linux or macOS)")
def test_status_json_reports_the_claude_code_version_of_a_matched_process(tmp_path, monkeypatch, capsys):
    boot_id = boot_identity.detect().current()
    shell_pid = os.getpid()
    JournalStore(tmp_path).write(_live_entry(pid=shell_pid, boot_id=boot_id))
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    _no_tail_facts(monkeypatch)
    reads = []
    monkeypatch.setattr(cli.session_state, "read_all",
                        lambda: (reads.append(1), {_SID: _vstate("2.1.358", pid=4242)})[1])
    monkeypatch.setattr(process_probe.PsProcessProbe, "claude_pids",
                        lambda self, pids: {shell_pid: [4242]})

    assert cli.main(["status", "--json"]) == 0
    card = json.loads(capsys.readouterr().out)["sessions"][0]
    assert card["claude_version"] == "2.1.358"
    assert card["remote_control"] == "reachable"
    # ONE directory scan feeds both the version and the reachability badge.
    assert len(reads) == 1


@pytest.mark.skipif(platform.system() not in ("Linux", "Darwin"), reason="needs the boot-identity adapter (Linux or macOS)")
def test_status_json_claude_version_is_null_for_a_state_file_that_is_not_ours(tmp_path, monkeypatch, capsys):
    boot_id = boot_identity.detect().current()
    JournalStore(tmp_path).write(_live_entry(pid=os.getpid(), boot_id=boot_id))
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    _no_tail_facts(monkeypatch)
    monkeypatch.setattr(cli.session_state, "read_all",
                        lambda: {_SID: _vstate("2.1.358", pid=4242)})
    monkeypatch.setattr(process_probe.PsProcessProbe, "claude_pids",
                        lambda self, pids: {})

    assert cli.main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["sessions"][0]["claude_version"] is None


@pytest.mark.skipif(platform.system() not in ("Linux", "Darwin"), reason="needs the boot-identity adapter (Linux or macOS)")
def test_status_json_reports_the_version_with_the_remote_control_watch_off(tmp_path, monkeypatch, capsys):
    # The watch switch turns off the phone-link diagnosis. Which Claude Code
    # a session runs is not part of it.
    boot_id = boot_identity.detect().current()
    shell_pid = os.getpid()
    JournalStore(tmp_path).write(_live_entry(pid=shell_pid, boot_id=boot_id))
    (tmp_path / "config.toml").write_text("remote_control_watch = false\n", encoding="utf-8")
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    _no_tail_facts(monkeypatch)
    monkeypatch.setattr(cli.session_state, "read_all",
                        lambda: {_SID: _vstate("2.1.358", pid=4242)})
    monkeypatch.setattr(process_probe.PsProcessProbe, "claude_pids",
                        lambda self, pids: {shell_pid: [4242]})

    assert cli.main(["status", "--json"]) == 0
    card = json.loads(capsys.readouterr().out)["sessions"][0]
    assert card["claude_version"] == "2.1.358"
    assert card["remote_control"] == "unknown"


def test_web_provider_reports_the_claude_code_version_from_one_read(tmp_path, monkeypatch):
    captured = _web_captured(monkeypatch, tmp_path)
    boot_id = boot_identity.detect().current()
    shell_pid = os.getpid()
    JournalStore(tmp_path).write(_live_entry(pid=shell_pid, boot_id=boot_id))
    _no_tail_facts(monkeypatch)
    reads = []
    monkeypatch.setattr(cli.session_state, "read_all",
                        lambda: (reads.append(1), {_SID: _vstate("2.1.358", pid=4242)})[1])
    monkeypatch.setattr(process_probe.PsProcessProbe, "claude_pids",
                        lambda self, pids: {shell_pid: [4242]})

    card = captured["provider"]()["sessions"][0]
    assert card["claude_version"] == "2.1.358"
    assert len(reads) == 1


def test_reachability_lookup_is_skipped_entirely_when_watch_is_off():
    # Review fix-wave 2026-08-07, FIX 2 (IMPORTANT), restated for the new
    # detector: `remote_control_watch` gates the READ, not just the badge.
    # With it off, neither `~/.claude/sessions` nor the process table is
    # touched — no cost is paid on every 5s poll for a feature that is off.
    entries = [{"pid": 1, "claude": {"session_id": _SID}}]

    def boom(*a, **kw):
        raise AssertionError("watch is off — nothing should have been read")

    probe = SimpleNamespace(claude_pids=boom)
    assert cli._reachability_by_sid(
        entries, probe, cfg.Config({"remote_control_watch": False}),
        read_session_state=boom,
    ) == {}


def test_reachability_lookup_reads_when_watch_is_on():
    entries = [{"pid": 1, "claude": {"session_id": _SID}}]
    probe = SimpleNamespace(claude_pids=lambda pids: {1: [77]})
    got = cli._reachability_by_sid(
        entries, probe, cfg.Config({"remote_control_watch": True}),
        read_session_state=lambda: {_SID: _state(None, pid=77)},
    )
    assert got == {_SID: ("unreachable", "permission prompt")}


def _human_card(model, duplicate_group=None, sid_source="injected"):
    return {
        "pid": 42, "sid8": "8a1b2c3d", "state": "live", "cwd": "/home/u/proj",
        "model": model, "duplicate_group": duplicate_group, "sid_source": sid_source,
    }


def test_status_human_groups_worktrees_under_their_repo(capsys):
    # #31: a worktree session is demoted below the main threads into a
    # per-repo section and tagged with its worktree name.
    main = _human_card("", )
    main["cwd"] = "/home/u/proj"
    wt = _human_card("")
    wt["pid"] = 99
    wt["cwd"] = "/home/u/proj/.claude/worktrees/feature-x"
    cli._print_status_human({"sessions": [wt, main]})  # worktree first on input
    out = capsys.readouterr().out
    # Main thread prints before the worktree section.
    assert out.index("#42") < out.index("/home/u/proj · worktrees (1)")
    assert out.index("/home/u/proj · worktrees (1)") < out.index("#99")
    assert "[worktree:feature-x]" in out


def test_status_human_shows_model_when_known(capsys):
    cli._print_status_human({"sessions": [_human_card("claude-opus-5")]})
    assert "claude-opus-5" in capsys.readouterr().out


def test_status_human_omits_model_when_unknown(capsys):
    # No model read yet -> the line is the plain terse form, no trailing gap.
    # This also pins F13's compactness requirement: an `injected` sid_ource
    # (the certain norm) adds nothing to the line.
    cli._print_status_human({"sessions": [_human_card("")]})
    assert capsys.readouterr().out == "#42 · 8a1b2c3d [live] /home/u/proj\n"


def test_status_human_dup_tag_for_certain_sid(capsys):
    # F13: verified/injected duplicates print the plain certain tag.
    card = _human_card("", duplicate_group="8a1b2c3d-...", sid_source="verified")
    cli._print_status_human({"sessions": [card]})
    out = capsys.readouterr().out
    assert "[dup]" in out
    assert "[dup?" not in out
    assert "sid:verified" in out  # non-injected sid_source is always surfaced


def test_status_human_dup_tag_qualifies_guessed_sid(capsys):
    # F13: a guessed duplicate must not collapse into the same [dup] tag as
    # a certain one — sid_source travels with the human line too.
    card = _human_card("", duplicate_group="8a1b2c3d-...", sid_source="guessed")
    cli._print_status_human({"sessions": [card]})
    out = capsys.readouterr().out
    assert "[dup? guessed]" in out
    assert "sid:guessed" in out


def test_status_human_shows_sid_source_when_not_injected_even_without_dup(capsys):
    # F13: sid_source is dropped even for non-duplicate guessed/verified
    # cards today — the dashboard renders the distinction, the CLI doesn't.
    card = _human_card("", duplicate_group=None, sid_source="guessed")
    cli._print_status_human({"sessions": [card]})
    out = capsys.readouterr().out
    assert "[dup" not in out
    assert "sid:guessed" in out


# --- shim-facing commands: register / last-cmd / deregister --------------

def _seed(store, pid, cwd="/home/u/p", last_cmd=""):
    store.write(new_entry(
        pid=pid, cwd=cwd, host="tmux", shell="zsh",
        boot_id="b8f3c0de-0000-4000-8000-000000000000",
        now="2026-07-23T00:00:00Z", last_cmd=last_cmd,
    ))


@pytest.mark.skipif(platform.system() not in ("Linux", "Darwin"), reason="register needs the boot adapter (Linux or macOS)")
def test_register_creates_claude_less_entry(tmp_path, monkeypatch):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    rc = cli.main(["register", "--pid", "4242", "--cwd", "/home/u/proj",
                   "--shell", "zsh", "--host", "tmux"])
    assert rc == 0
    entry = JournalStore(tmp_path).read(4242)
    assert entry["claude"] is None
    assert entry["cwd"] == "/home/u/proj"
    assert entry["boot_id"] == boot_identity.detect().current()


def _claude_field(sid="8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d", skip_permissions=False):
    # The current (v6) conversation sub-object: tests assign it straight onto
    # an entry, so it must be whole.
    return {"session_id": sid, "sid_source": "injected", "started": "2026-07-24T00:00:00Z",
            "skip_permissions": skip_permissions, "agent": "claude"}


@pytest.mark.skipif(platform.system() not in ("Linux", "Darwin"), reason="register needs the boot adapter (Linux or macOS)")
def test_register_after_reboot_archives_old_claude_session(tmp_path, monkeypatch):
    # A stale entry from before a reboot (different boot_id) carries revival
    # data. Register must preserve it in the archive, not clobber it.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    sid = "aaaaaaaa-1111-4111-8111-111111111111"
    store.write(new_entry(
        pid=1000, cwd="/old", host="tmux", shell="zsh",
        boot_id="pre-reboot-boot", now="2026-07-24T00:00:00Z", claude=_claude_field(sid),
    ))
    rc = cli.main(["register", "--pid", "1000", "--cwd", "/new", "--shell", "bash", "--host", "tab"])
    assert rc == 0
    # New active entry is fresh + claude-less; the old session is archived.
    assert store.read(1000)["claude"] is None
    assert store.read(1000)["cwd"] == "/new"
    rec = archive.read(sid)
    assert rec["reason"] == "superseded-on-register"
    assert rec["entry"]["claude"]["session_id"] == sid


@pytest.mark.skipif(platform.system() not in ("Linux", "Darwin"), reason="register needs the boot adapter (Linux or macOS)")
def test_register_same_boot_preserves_claude_in_place(tmp_path, monkeypatch):
    # Same boot => can't tell an rc re-source from pid reuse. Preserve the
    # claude field (never wipe a possibly-live session, never risk a
    # duplicate revival); do NOT archive.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    boot = boot_identity.detect().current()
    sid = "bbbbbbbb-2222-4222-8222-222222222222"
    store.write(new_entry(
        pid=2000, cwd="/p", host="tmux", shell="zsh",
        boot_id=boot, now="2026-07-24T00:00:00Z", claude=_claude_field(sid),
        tmux_session="crr-bbbbbbbb", revive_strikes=1,
    ))
    rc = cli.main(["register", "--pid", "2000", "--cwd", "/p", "--shell", "zsh", "--host", "tmux"])
    assert rc == 0
    entry = store.read(2000)
    assert entry["claude"]["session_id"] == sid  # preserved, not wiped
    assert entry["tmux_session"] == "crr-bbbbbbbb"
    assert entry["revive_strikes"] == 1
    assert archive.scan().records == []  # nothing archived on same boot


@pytest.mark.skipif(platform.system() != "Linux", reason="compound boot ids are Linux-only")
def test_register_legacy_bare_boot_id_is_still_the_same_boot(tmp_path, monkeypatch):
    # #138: an entry journaled before the identity gained its PID-1 half
    # carries the bare kernel id. It is still this boot — archiving it as
    # superseded would hand a possibly-live session to the reviver.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    current = boot_identity.detect().current()
    assert "@" in current
    legacy = current.split("@", 1)[0]
    sid = "cccccccc-3333-4333-8333-333333333333"
    store.write(new_entry(
        pid=2001, cwd="/p", host="tmux", shell="zsh",
        boot_id=legacy, now="2026-07-24T00:00:00Z", claude=_claude_field(sid),
    ))
    assert cli.main(["register", "--pid", "2001", "--cwd", "/p", "--shell", "zsh", "--host", "tmux"]) == 0
    assert store.read(2001)["claude"]["session_id"] == sid
    assert archive.scan().records == []


@pytest.mark.skipif(platform.system() not in ("Linux", "Darwin"), reason="register needs the boot adapter (Linux or macOS)")
def test_register_over_claude_less_entry_does_not_archive(tmp_path, monkeypatch):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    store.write(new_entry(
        pid=3000, cwd="/p", host="tmux", shell="zsh",
        boot_id="whatever", now="2026-07-24T00:00:00Z", claude=None,
    ))
    assert cli.main(["register", "--pid", "3000", "--cwd", "/p2", "--shell", "zsh", "--host", "tmux"]) == 0
    assert archive.scan().records == []  # no revival data => nothing to preserve


def test_last_cmd_updates_existing_entry(tmp_path, monkeypatch):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    store = JournalStore(tmp_path)
    _seed(store, 4242, cwd="/old", last_cmd="")
    rc = cli.main(["last-cmd", "--pid", "4242", "--cmd", "claude --resume", "--cwd", "/new"])
    assert rc == 0
    entry = store.read(4242)
    assert entry["last_cmd"] == "claude --resume"
    assert entry["cwd"] == "/new"


def test_last_cmd_on_missing_pid_is_quiet_noop(tmp_path, monkeypatch):
    # Hot-path hook: never disrupt the prompt if the entry is gone.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    rc = cli.main(["last-cmd", "--pid", "999", "--cmd", "x"])
    assert rc == 0
    assert not JournalStore(tmp_path).tabs_dir.joinpath("999.json").exists()


def test_deregister_removes_and_is_idempotent(tmp_path, monkeypatch):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    store = JournalStore(tmp_path)
    _seed(store, 4242)
    assert cli.main(["deregister", "--pid", "4242"]) == 0
    assert not store.tabs_dir.joinpath("4242.json").exists()
    assert cli.main(["deregister", "--pid", "4242"]) == 0  # second call: no error


def test_deregister_archives_claude_bearing_entry(tmp_path, monkeypatch):
    """A shell exit must not silently destroy a claude session's revival data (#99)."""
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    store = JournalStore(tmp_path)
    sid = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
    _seed(store, 4242)
    entry = store.read(4242)
    entry["claude"] = _claude_field(sid)
    store.write(entry)
    assert cli.main(["deregister", "--pid", "4242"]) == 0
    assert not store.tabs_dir.joinpath("4242.json").exists()
    archive = ArchiveStore(tmp_path)
    record = archive.read(sid)
    assert record["reason"] == "shell-exited"


def test_deregister_reason_closed_archives_terminally(tmp_path, monkeypatch):
    """The reviver's exit-hook wrapper passes --reason closed on a clean /exit
    so the conversation is archived under a TERMINAL reason (not the revivable
    'shell-exited'), and the next revive pass leaves it alone [/exit revival 2026-08-24]."""
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    store = JournalStore(tmp_path)
    sid = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
    _seed(store, 4242)
    entry = store.read(4242)
    entry["claude"] = _claude_field(sid)
    store.write(entry)
    assert cli.main(["deregister", "--pid", "4242", "--reason", "closed"]) == 0
    assert not store.tabs_dir.joinpath("4242.json").exists()
    assert ArchiveStore(tmp_path).read(sid)["reason"] == "closed"


def test_deregister_invalidates_rescue_markers_on_archive(tmp_path, monkeypatch):
    """When deregister archives a claude-bearing entry, it must clear rescue
    markers so the next shell startup re-scans and offers the just-closed
    session instead of staying silent behind an already-prompted gate."""
    from crr.core import rescue
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    store = JournalStore(tmp_path)
    sid = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
    _seed(store, 4242)
    entry = store.read(4242)
    entry["claude"] = _claude_field(sid)
    store.write(entry)
    rescue.claim_prompt(tmp_path, "current-boot")
    rescue.mark_revived(tmp_path, "current-boot")
    assert rescue.already_prompted(tmp_path, "current-boot")

    assert cli.main(["deregister", "--pid", "4242"]) == 0

    assert not rescue.already_prompted(tmp_path, "current-boot")
    assert not rescue.already_revived(tmp_path, "current-boot")


def test_deregister_invalidates_markers_for_claude_less_too(tmp_path, monkeypatch):
    """A plain shell exit also clears rescue markers — the user's claude
    sessions live in tmux, not in Terminal shells, so a claude-less shell
    closing is the normal trigger for 'Terminal was closed, re-scan.'"""
    from crr.core import rescue
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    store = JournalStore(tmp_path)
    _seed(store, 4242)
    rescue.claim_prompt(tmp_path, "current-boot")
    assert rescue.already_prompted(tmp_path, "current-boot")

    assert cli.main(["deregister", "--pid", "4242"]) == 0

    assert not rescue.already_prompted(tmp_path, "current-boot")


def test_deregister_no_archive_for_claude_less_entry(tmp_path, monkeypatch):
    """A plain shell exit (no claude) needs no archive record."""
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    store = JournalStore(tmp_path)
    _seed(store, 4242)
    assert cli.main(["deregister", "--pid", "4242"]) == 0
    archive = ArchiveStore(tmp_path)
    assert archive.scan().records == []


# --- claude() wrapper support: claude-launch / claude-exit ---------------

def test_claude_launch_injects_sid_and_journals_it(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    store = JournalStore(tmp_path)
    _seed(store, 4242)
    rc = cli.main(["claude-launch", "--pid", "4242"])
    sid = capsys.readouterr().out.strip()
    assert rc == 0
    assert len(sid) == 36 and sid.count("-") == 4  # a uuid was printed
    claude = store.read(4242)["claude"]
    assert claude["session_id"] == sid
    assert claude["sid_source"] == "injected"  # wrapper-generated => certain
    assert claude["started"]


def test_claude_launch_archives_a_superseded_session(tmp_path, monkeypatch, capsys):
    # Same-boot pid reuse: entry already carries a (now-dead) claude session
    # X; launching Y must preserve X in the archive, not silently drop it.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    x = "aaaaaaaa-1111-4111-8111-111111111111"
    store.write(new_entry(
        pid=4242, cwd="/p", host="tmux", shell="zsh",
        boot_id="b", now="2026-07-24T00:00:00Z", claude=_claude_field(x),
    ))
    cli.main(["claude-launch", "--pid", "4242"])
    y = capsys.readouterr().out.strip()

    assert y != x
    assert store.read(4242)["claude"]["session_id"] == y  # new session active
    rec = archive.read(x)  # old session preserved
    assert rec["reason"] == "superseded-on-launch"


def test_claude_launch_honors_explicit_session_id(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    store = JournalStore(tmp_path)
    _seed(store, 4242)
    given = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
    cli.main(["claude-launch", "--pid", "4242", "--session-id", given])
    assert capsys.readouterr().out.strip() == given
    assert store.read(4242)["claude"]["session_id"] == given


def test_claude_launch_rejects_non_uuid_explicit_session_id(tmp_path, monkeypatch, capsys):
    # A user-typed `claude -r '../tabs/99'` (or similar junk) forwarded here
    # as --session-id must never be journaled (audit 2026-07-29: path
    # traversal via ArchiveStore.path_for). The wrapper's contract of always
    # printing a sid for claude to use is kept; just nothing is journaled.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    store = JournalStore(tmp_path)
    _seed(store, 4242)
    rc = cli.main(["claude-launch", "--pid", "4242", "--session-id", "../tabs/99"])
    assert rc == 0
    assert capsys.readouterr().out.strip() == "../tabs/99"
    assert store.read(4242)["claude"] is None  # never journaled


def test_claude_launch_missing_entry_still_prints_a_sid(tmp_path, monkeypatch, capsys):
    # Shell wasn't registered: best-effort, claude must still get a sid.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    rc = cli.main(["claude-launch", "--pid", "999"])
    sid = capsys.readouterr().out.strip()
    assert rc == 0 and len(sid) == 36


def test_claude_launch_records_skip_permissions(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    store = JournalStore(tmp_path)
    _seed(store, 4242)
    cli.main(["claude-launch", "--pid", "4242", "--skip-permissions"])
    claude = store.read(4242)["claude"]
    assert claude["skip_permissions"] is True


def test_claude_launch_defaults_skip_permissions_false(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    store = JournalStore(tmp_path)
    _seed(store, 4242)
    cli.main(["claude-launch", "--pid", "4242"])
    claude = store.read(4242)["claude"]
    assert claude["skip_permissions"] is False


def test_claude_resume_records_skip_permissions(tmp_path, monkeypatch):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    set_home(monkeypatch, str(tmp_path / "home"))
    store = JournalStore(tmp_path / "state")
    _seed(store, 4242, cwd="/home/u/proj")
    sid = "eeeeeeee-5555-4555-8555-555555555555"
    _write_transcript_file(tmp_path / "home", "/home/u/proj", sid)
    cli.main(["claude-resume", "--pid", "4242", "--cwd", "/home/u/proj",
              "--session-id", sid, "--skip-permissions"])
    claude = store.read(4242)["claude"]
    assert claude["skip_permissions"] is True


def test_claude_resume_defaults_skip_permissions_false(tmp_path, monkeypatch):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    set_home(monkeypatch, str(tmp_path / "home"))
    store = JournalStore(tmp_path / "state")
    _seed(store, 4242, cwd="/home/u/proj")
    sid = "eeeeeeee-5555-4555-8555-555555555555"
    _write_transcript_file(tmp_path / "home", "/home/u/proj", sid)
    cli.main(["claude-resume", "--pid", "4242", "--cwd", "/home/u/proj",
              "--session-id", sid])
    claude = store.read(4242)["claude"]
    assert claude["skip_permissions"] is False


def test_claude_resume_without_flag_clears_prior_skip_permissions(tmp_path, monkeypatch):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    set_home(monkeypatch, str(tmp_path / "home"))
    store = JournalStore(tmp_path / "state")
    _seed(store, 4242, cwd="/home/u/proj")
    sid = "eeeeeeee-5555-4555-8555-555555555555"
    _write_transcript_file(tmp_path / "home", "/home/u/proj", sid)
    cli.main(["claude-resume", "--pid", "4242", "--cwd", "/home/u/proj",
              "--session-id", sid, "--skip-permissions"])
    assert store.read(4242)["claude"]["skip_permissions"] is True
    cli.main(["claude-resume", "--pid", "4242", "--cwd", "/home/u/proj",
              "--session-id", sid])
    assert store.read(4242)["claude"]["skip_permissions"] is False


# --- claude() wrapper support: remote-control-args (shim-facing) ---------

def test_remote_control_args_prints_the_flag_and_derived_name(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    store = JournalStore(tmp_path)
    _seed(store, 4242, cwd="/home/u/my project")
    rc = cli.main(["remote-control-args", "--pid", "4242"])
    out = capsys.readouterr().out.splitlines()
    assert rc == 0
    assert out == ["--remote-control", "my-project"]


def test_remote_control_args_is_empty_when_disabled(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    (tmp_path / "config.toml").write_text("remote_control = false\n", encoding="utf-8")
    store = JournalStore(tmp_path)
    _seed(store, 4242, cwd="/home/u/my-project")
    rc = cli.main(["remote-control-args", "--pid", "4242"])
    out = capsys.readouterr().out
    assert rc == 0
    assert out == ""


def test_remote_control_args_is_empty_when_untracked(tmp_path, monkeypatch, capsys):
    # No entry journaled for this pid: a shim-facing command must degrade
    # to silence, never an error into the prompt.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    rc = cli.main(["remote-control-args", "--pid", "999"])
    out = capsys.readouterr().out
    assert rc == 0
    assert out == ""


def test_claude_exit_clears_claude_field(tmp_path, monkeypatch, capsys):
    # Clean exit clears claude -> a live shell with no active session. A
    # crash would skip this, leaving claude set for the reviver.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    store = JournalStore(tmp_path)
    _seed(store, 4242)
    cli.main(["claude-launch", "--pid", "4242"])
    capsys.readouterr()
    assert store.read(4242)["claude"] is not None
    assert cli.main(["claude-exit", "--pid", "4242"]) == 0
    assert store.read(4242)["claude"] is None


def test_claude_exit_missing_entry_is_noop(tmp_path, monkeypatch):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    assert cli.main(["claude-exit", "--pid", "999"]) == 0


# --- claude() wrapper support: claude-resume (guessed / verified sids) ----

def _write_transcript_file(home, cwd, sid, mtime=None):
    d = home / ".claude" / "projects" / cwd.replace("/", "-")
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{sid}.jsonl"
    p.write_text("{}\n", encoding="utf-8")
    if mtime is not None:
        os.utime(p, (mtime, mtime))
    return p


def test_claude_resume_verifies_an_explicit_sid_with_a_transcript(tmp_path, monkeypatch):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    set_home(monkeypatch, str(tmp_path / "home"))
    store = JournalStore(tmp_path / "state")
    _seed(store, 4242, cwd="/home/u/proj")
    sid = "eeeeeeee-5555-4555-8555-555555555555"
    _write_transcript_file(tmp_path / "home", "/home/u/proj", sid)
    rc = cli.main(["claude-resume", "--pid", "4242", "--cwd", "/home/u/proj",
                   "--session-id", sid])
    assert rc == 0
    claude = store.read(4242)["claude"]
    assert claude["session_id"] == sid
    assert claude["sid_source"] == "verified"  # its transcript exists


def test_claude_resume_guesses_newest_transcript_without_explicit_sid(tmp_path, monkeypatch):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    set_home(monkeypatch, str(tmp_path / "home"))
    store = JournalStore(tmp_path / "state")
    _seed(store, 4242, cwd="/home/u/proj")
    older = "11111111-aaaa-4aaa-8aaa-111111111111"
    newest = "22222222-bbbb-4bbb-8bbb-222222222222"
    _write_transcript_file(tmp_path / "home", "/home/u/proj", older, mtime=1000)
    _write_transcript_file(tmp_path / "home", "/home/u/proj", newest, mtime=5000)
    rc = cli.main(["claude-resume", "--pid", "4242", "--cwd", "/home/u/proj"])
    assert rc == 0
    claude = store.read(4242)["claude"]
    assert claude["session_id"] == newest
    assert claude["sid_source"] == "guessed"


def test_claude_resume_leaves_untracked_when_no_sid_and_no_transcript(tmp_path, monkeypatch):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    set_home(monkeypatch, str(tmp_path / "home"))
    store = JournalStore(tmp_path / "state")
    _seed(store, 4242, cwd="/home/u/proj")
    rc = cli.main(["claude-resume", "--pid", "4242", "--cwd", "/home/u/proj"])
    assert rc == 0
    assert store.read(4242)["claude"] is None  # nothing to guess -> untracked


_G1_SID = "11112222-3333-4444-5555-666677778888"


def test_verify_guessed_sids_upgrades_when_transcript_is_active(tmp_path, monkeypatch):
    # The revive-sweep helper upgrades a guessed sid to verified once its
    # transcript shows activity after the session started.
    set_home(monkeypatch, str(tmp_path / "home"))
    store = JournalStore(tmp_path / "state")
    entry = new_entry(
        pid=7, cwd="/home/u/proj", host="tmux", shell="zsh",
        boot_id="b", now="2026-07-25T12:00:00+00:00",
        claude={"session_id": _G1_SID, "sid_source": "guessed",
                "started": "2026-07-25T12:00:00+00:00",
                "skip_permissions": False},
    )
    store.write(entry)
    started = datetime.fromisoformat("2026-07-25T12:00:00+00:00").timestamp()
    _write_transcript_file(tmp_path / "home", "/home/u/proj", _G1_SID, mtime=started + 60)

    cli._verify_guessed_sids(store, "2026-07-25T12:05:00+00:00")
    assert store.read(7)["claude"]["sid_source"] == "verified"


def test_verify_guessed_sids_leaves_idle_guess_alone(tmp_path, monkeypatch):
    set_home(monkeypatch, str(tmp_path / "home"))
    store = JournalStore(tmp_path / "state")
    entry = new_entry(
        pid=7, cwd="/home/u/proj", host="tmux", shell="zsh",
        boot_id="b", now="2026-07-25T12:00:00+00:00",
        claude={"session_id": _G1_SID, "sid_source": "guessed",
                "started": "2026-07-25T12:00:00+00:00",
                "skip_permissions": False},
    )
    store.write(entry)
    started = datetime.fromisoformat("2026-07-25T12:00:00+00:00").timestamp()
    _write_transcript_file(tmp_path / "home", "/home/u/proj", _G1_SID, mtime=started - 30)  # pre-launch
    cli._verify_guessed_sids(store, "2026-07-25T12:05:00+00:00")
    assert store.read(7)["claude"]["sid_source"] == "guessed"  # unconfirmed stays guessed


@pytest.mark.skipif(platform.system() not in ("Linux", "Darwin"), reason="needs the boot-identity adapter")
def test_status_upgrades_guessed_sid_when_transcript_confirms(tmp_path, monkeypatch, capsys):
    # [audit P3] "stays guessed until a watchdog pass" — status itself must
    # upgrade, so a dashboard without the watchdog still converges.
    sid = "2f5c9a10-3e4b-4d6c-9f2a-1b7e8c0d4a55"
    store = JournalStore(tmp_path)
    store.write(new_entry(
        pid=7, cwd="/home/u/proj", host="tmux", shell="zsh",
        boot_id="b", now="2026-07-30T00:00:00+00:00",
        claude={"session_id": sid, "sid_source": "guessed",
                "started": "2026-07-30T00:00:00+00:00",
                "skip_permissions": False},
    ))
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.transcript_source, "list_transcripts",
                         lambda cwd, home=None: [{"session_id": sid, "mtime": 1e12}])

    rc = cli.main(["status", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["sessions"][0]["sid_source"] == "verified"
    assert store.read(7)["claude"]["sid_source"] == "verified"  # upgrade is durable, not just in-payload


@pytest.mark.skipif(platform.system() not in ("Linux", "Darwin"), reason="needs the boot-identity adapter")
def test_status_stays_lock_free_when_no_guess_is_upgradable(tmp_path, monkeypatch, capsys):
    # The whole point of the pre-scan: when nothing is upgradeable (no
    # guessed entries, or a guess the transcript doesn't yet confirm), the
    # poll path never takes the mutation lock.
    sid = "2f5c9a10-3e4b-4d6c-9f2a-1b7e8c0d4a55"
    store = JournalStore(tmp_path)
    store.write(new_entry(
        pid=7, cwd="/home/u/proj", host="tmux", shell="zsh",
        boot_id="b", now="2026-07-30T00:00:00+00:00",
        claude={"session_id": sid, "sid_source": "guessed",
                "started": "2026-07-30T00:00:00+00:00",
                "skip_permissions": False},
    ))
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.transcript_source, "list_transcripts",
                         lambda cwd, home=None: [{"session_id": sid, "mtime": 0}])  # pre-launch, unconfirmed

    def _boom(*a, **k):
        raise AssertionError("poll path must stay lock-free when nothing is upgradable")
    monkeypatch.setattr(cli, "mutation_lock", _boom)

    rc = cli.main(["status", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["sessions"][0]["sid_source"] == "guessed"


def _headless_tabs(monkeypatch) -> None:
    """Make `crr revive`'s ``_tab_spawner(config)`` a headless host's answer.

    Every revive pass that gets past the auth gate evaluates
    ``_tab_spawner(config)`` for the sweep's ``tab_spawner=`` kwarg — even
    when the test stubs ``reviver.revive_crashed``. On a headless Linux
    runner that resolves to ``(None, False)`` with no subprocess, so tests
    that never stubbed it passed there by luck. On macOS it builds the
    Terminal.app spawner and probes it with ``open -Ra Terminal``, which
    conftest's ``_forbid_unstubbed_tab_spawn`` turns into a loud failure
    (#133). These tests are not about tabs; pin the headless answer so
    they mean the same thing on every platform.
    """
    monkeypatch.setattr(cli, "_tab_spawner", lambda config, **k: (None, False))


@pytest.mark.skipif(platform.system() not in ("Linux", "Darwin"), reason="needs the boot-identity adapter")
def test_revive_verifies_guessed_sids_and_the_upgrade_survives_the_sweep(tmp_path, monkeypatch):
    # End-to-end through `crr revive`: the guessed->verified upgrade must
    # survive revive's own store.write of the same entry — pins the re-scan
    # ordering (without it, revive would write back the stale guessed dict).
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    set_home(monkeypatch, str(tmp_path / "home"))
    _headless_tabs(monkeypatch)

    class _FakeTmux:
        def __init__(self, *a, **k):
            pass

        def available(self):
            return True

        def list_sessions(self):
            return set()  # nothing live -> the crashed entry is revived

        def attached_sessions(self):
            return set()  # nothing attached (#32)

        def new_detached_session(self, name, cwd, argv):
            pass

        def session_pid(self, name):
            return None  # unknown: no re-key (#58)

    monkeypatch.setattr(cli.tmux, "RealTmux", _FakeTmux)

    store = JournalStore(tmp_path / "state")
    store.write(new_entry(
        pid=7, cwd="/home/u/proj", host="tmux", shell="zsh",
        boot_id="an-old-boot-that-cannot-match",  # boot mismatch => crashed
        now="2026-07-25T12:00:00+00:00",
        claude={"session_id": _G1_SID, "sid_source": "guessed",
                "started": "2026-07-25T12:00:00+00:00",
                "skip_permissions": False},
    ))
    started = datetime.fromisoformat("2026-07-25T12:00:00+00:00").timestamp()
    _write_transcript_file(tmp_path / "home", "/home/u/proj", _G1_SID, mtime=started + 60)

    assert cli.main(["revive"]) == 0
    entry = store.read(7)
    assert entry["claude"]["sid_source"] == "verified"  # upgrade survived revive's write
    assert entry["tmux_session"] == f"crr-{_G1_SID}"  # and it was actually revived

    def session_pid(self, name):
        return None  # unknown: no re-key (#58)


@pytest.mark.skipif(platform.system() not in ("Linux", "Darwin"),
                     reason="needs the boot-identity adapter (Linux or macOS)")
def test_revive_names_gave_up_pids(tmp_path, monkeypatch, capsys):
    # F14: a terminal outcome (gave up) used to report a bare count while
    # sibling problem-loops name the file/session responsible.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    _headless_tabs(monkeypatch)

    class _FakeTmux:
        def __init__(self, *a, **k):
            pass

        def available(self):
            return True

        def list_sessions(self):
            return set()


        def attached_sessions(self):
            return set()
        def new_detached_session(self, name, cwd, argv):
            pass

        def session_pid(self, name):
            return None  # unknown: no re-key (#58)

    monkeypatch.setattr(cli.tmux, "RealTmux", _FakeTmux)
    monkeypatch.setattr(
        cli.reviver, "revive_crashed",
        lambda *a, **k: cli.reviver.RevivalOutcome([], [4242], []),
    )
    rc = cli.main(["revive"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "gave up: [4242]" in out


def test_revive_omits_gave_up_line_when_none(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    _headless_tabs(monkeypatch)

    class _FakeTmux:
        def __init__(self, *a, **k):
            pass

        def available(self):
            return True

        def list_sessions(self):
            return set()


        def attached_sessions(self):
            return set()
        def new_detached_session(self, name, cwd, argv):
            pass

        def session_pid(self, name):
            return None  # unknown: no re-key (#58)

    monkeypatch.setattr(cli.tmux, "RealTmux", _FakeTmux)
    monkeypatch.setattr(
        cli.reviver, "revive_crashed",
        lambda *a, **k: cli.reviver.RevivalOutcome([], [], []),
    )
    rc = cli.main(["revive"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "revived 0" in out  # normal-path summary line is still printed
    assert "gave up:" not in out
    assert "host crash loop" not in out


@pytest.mark.skipif(platform.system() not in ("Linux", "Darwin"),
                     reason="needs the boot-identity adapter (Linux or macOS)")
def test_revive_names_host_crash_loop_pids_and_how_to_restore_them(
        tmp_path, monkeypatch, capsys):
    # #147: a host-death-cap park is reported apart from "gave up" — it is
    # restorable, and the line says how.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    _headless_tabs(monkeypatch)  # a Mac with tmux would probe Terminal.app (#133)

    class _FakeTmux:
        def __init__(self, *a, **k):
            pass

        def available(self):
            return True

        def list_sessions(self):
            return set()

        def attached_sessions(self):
            return set()

    monkeypatch.setattr(cli.tmux, "RealTmux", _FakeTmux)
    monkeypatch.setattr(
        cli.reviver, "revive_crashed",
        lambda *a, **k: cli.reviver.RevivalOutcome([], [], [], host_crash_loop=[4242, 4343]),
    )
    rc = cli.main(["revive"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "gave up:" not in out
    line = next(l for l in out.splitlines() if "host crash loop" in l)
    assert "[4242, 4343]" in line
    assert "crr reopen --host-crash-loop" in line


def _revive_with_stub_tmux(monkeypatch, tmp_path):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    _headless_tabs(monkeypatch)
    monkeypatch.setattr(cli.tmux, "RealTmux",
                        lambda *a, **k: type("T", (), {"available": lambda s: True, "attached_sessions": lambda s: set()})())


def test_revive_names_sessions_left_alone_because_they_already_run(tmp_path, monkeypatch, capsys):
    # (#153) A crashed card the watchdog won't touch needs a reason somewhere.
    _revive_with_stub_tmux(monkeypatch, tmp_path)
    monkeypatch.setattr(
        cli.reviver, "revive_crashed",
        lambda *a, **k: cli.reviver.RevivalOutcome([], [], [], running_elsewhere=[4242]),
    )
    assert cli.main(["revive"]) == 0
    out = capsys.readouterr().out
    assert "left alone" in out
    assert "[4242]" in out


def test_revive_names_sessions_closed_by_exit(tmp_path, monkeypatch, capsys):
    _revive_with_stub_tmux(monkeypatch, tmp_path)
    monkeypatch.setattr(
        cli.reviver, "revive_crashed",
        lambda *a, **k: cli.reviver.RevivalOutcome([], [], [], closed=[4242]),
    )
    assert cli.main(["revive"]) == 0
    out = capsys.readouterr().out
    assert "closed after /exit" in out
    assert "[4242]" in out


def test_revive_reads_the_exit_log(tmp_path, monkeypatch):
    # (#167) Without this wiring the check never runs.
    seen = {}

    def spy(*a, **kw):
        seen["exits"] = kw.get("exits")
        return cli.reviver.RevivalOutcome([], [], [])

    _revive_with_stub_tmux(monkeypatch, tmp_path)
    monkeypatch.setattr(cli.reviver, "revive_crashed", spy)
    assert cli.main(["revive"]) == 0
    # (#170) The history file, and crr's own record of SessionEnd hook ends.
    assert [type(s) for s in seen["exits"].sources] == [
        cli.transcript_source.RealExitLog, cli.session_end.SessionEndStore]


def test_revive_omits_the_left_alone_line_when_none(tmp_path, monkeypatch, capsys):
    _revive_with_stub_tmux(monkeypatch, tmp_path)
    monkeypatch.setattr(cli.reviver, "revive_crashed",
                        lambda *a, **k: cli.reviver.RevivalOutcome([], [], []))
    assert cli.main(["revive"]) == 0
    assert "left alone" not in capsys.readouterr().out


def test_revive_tells_the_sweep_what_is_already_running(tmp_path, monkeypatch):
    # (#153) Without this wiring the hold is inert in the only place it runs.
    seen = {}

    def spy(*a, **kw):
        seen["running_sids"] = kw.get("running_sids")
        return cli.reviver.RevivalOutcome([], [], [])

    _revive_with_stub_tmux(monkeypatch, tmp_path)
    monkeypatch.setattr(cli.reviver, "revive_crashed", spy)
    monkeypatch.setattr(cli.process_probe.PsProcessController, "resume_session_ids",
                        lambda self: {"a-running-sid"})
    assert cli.main(["revive"]) == 0
    assert seen["running_sids"] == {"a-running-sid"}


def test_revive_reports_skipped_tmux_state_and_omits_summary(tmp_path, monkeypatch, capsys):
    # Finding 1 (re-audit): a None-liveness pass used to print the exact
    # same "revived 0, gave up 0, already running 0" summary as a genuine
    # no-op pass — a success-shaped line lying about an unknown state. Now
    # RevivalOutcome.skipped surfaces the distinction and the CLI must
    # honor it: a stderr note instead of the summary, but still exit 0 (a
    # flapping nonzero oneshot would spam systemd failure state under a
    # transient fault).
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    _headless_tabs(monkeypatch)

    class _FakeTmux:
        def __init__(self, *a, **k):
            pass

        def available(self):
            return True

        def list_sessions(self):
            return set()


        def attached_sessions(self):
            return set()
        def new_detached_session(self, name, cwd, argv):
            pass

        def session_pid(self, name):
            return None  # unknown: no re-key (#58)

    monkeypatch.setattr(cli.tmux, "RealTmux", _FakeTmux)
    monkeypatch.setattr(
        cli.reviver, "revive_crashed",
        lambda *a, **k: cli.reviver.RevivalOutcome([], [], [], skipped=True),
    )
    rc = cli.main(["revive"])
    out, err = capsys.readouterr()
    assert rc == 0
    assert out == ""  # no success-shaped summary line for a skipped pass
    assert "crr revive: tmux state unknown — pass skipped (no strikes accrued)" in err


def test_revive_skips_revival_when_auth_expired(tmp_path, monkeypatch, capsys):
    """When OAuth credentials are expired, the entire revival pass must be
    skipped — a revived session would launch under the stale token, die
    immediately, and burn a give-up strike it can never recover from.
    """
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)

    creds_path = tmp_path / ".credentials.json"
    now = 1_700_000_000.0
    creds_path.write_text(json.dumps({
        "expiresAt": int((now - 3600) * 1000),
        "refreshTokenExpiresAt": int((now - 7200) * 1000),
    }))
    monkeypatch.setattr(cli, "_credentials_path", lambda _cfg: creds_path)
    monkeypatch.setattr(cli.time, "time", lambda: now)

    class _FakeTmux:
        def __init__(self, *a, **k):
            pass

        def available(self):
            return True

        def list_sessions(self):
            return set()


        def attached_sessions(self):
            return set()
        def new_detached_session(self, name, cwd, argv):
            pass

        def session_pid(self, name):
            return None

    monkeypatch.setattr(cli.tmux, "RealTmux", _FakeTmux)
    revive_called = []
    monkeypatch.setattr(
        cli.reviver, "revive_crashed",
        lambda *a, **k: revive_called.append(True) or cli.reviver.RevivalOutcome([], [], []),
    )

    rc = cli.main(["revive"])
    assert rc == 0
    assert revive_called == [], "revive_crashed must NOT be called when auth is expired"
    err = capsys.readouterr().err
    assert "auth expired" in err
    assert "skipping revival" in err.lower()


def test_revive_proceeds_when_auth_valid(tmp_path, monkeypatch, capsys):
    """Revival must proceed normally when auth is valid."""
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    _headless_tabs(monkeypatch)

    creds_path = tmp_path / ".credentials.json"
    now = 1_700_000_000.0
    creds_path.write_text(json.dumps({
        "expiresAt": int((now + 4 * 86400) * 1000),
        "refreshTokenExpiresAt": int((now + 30 * 86400) * 1000),
    }))
    monkeypatch.setattr(cli, "_credentials_path", lambda _cfg: creds_path)
    monkeypatch.setattr(cli.time, "time", lambda: now)

    class _FakeTmux:
        def __init__(self, *a, **k):
            pass

        def available(self):
            return True

        def list_sessions(self):
            return set()


        def attached_sessions(self):
            return set()
        def new_detached_session(self, name, cwd, argv):
            pass

        def session_pid(self, name):
            return None

    monkeypatch.setattr(cli.tmux, "RealTmux", _FakeTmux)
    revive_called = []
    monkeypatch.setattr(
        cli.reviver, "revive_crashed",
        lambda *a, **k: revive_called.append(True) or cli.reviver.RevivalOutcome([], [], []),
    )

    rc = cli.main(["revive"])
    assert rc == 0
    assert revive_called == [True], "revive_crashed must be called when auth is valid"


def test_revive_invokes_the_bridge_watchdog_pass_after_the_summary(tmp_path, monkeypatch, capsys):
    # Slice 2 (dropped-Remote-Control watchdog): the deliverable is the
    # WIRING in `_cmd_revive`, not just the standalone `_kick_dropped_bridges`
    # helper (that is covered exhaustively, with fakes, in
    # test_revive_bridge.py). Pin here that `crr revive` actually calls it
    # exactly once, with a JournalStore and `sd` rooted at the real state
    # dir, and only AFTER the crashed-session summary line — so deleting the
    # call site, or wiring the wrong sd/store, fails a test.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    _headless_tabs(monkeypatch)

    class _FakeTmux:
        def __init__(self, *a, **k):
            pass

        def available(self):
            return True

        def list_sessions(self):
            return set()


        def attached_sessions(self):
            return set()
        def new_detached_session(self, name, cwd, argv):
            pass

        def session_pid(self, name):
            return None  # unknown: no re-key (#58)

    monkeypatch.setattr(cli.tmux, "RealTmux", _FakeTmux)

    calls = []

    def fake_watchdog(entries, boot, probe, config, settings_store, store, sd, controller, flags,
                       *, credentials_path=None, auth_status_source=None):
        calls.append((sd, store, credentials_path, auth_status_source))
        print("watchdog pass ran")

    monkeypatch.setattr(cli, "_kick_dropped_bridges", fake_watchdog)

    rc = cli.main(["revive"])
    out = capsys.readouterr().out
    assert rc == 0
    assert len(calls) == 1
    sd, store, credentials_path, auth_status_source = calls[0]
    assert sd == tmp_path
    assert isinstance(store, JournalStore)
    # [dashboard reauth] the watchdog must see the same credentials path the
    # dashboard poll reads, so a systemd-timer sweep and a browser poll agree
    # on whether auth is expired.
    assert credentials_path == cli._credentials_path(cfg.Config())
    # [keychain-blind reauth] and it must get the SECOND source too, or the
    # suppression guard stays dead on every host that keeps no credentials
    # file — where the dashboard poll would see "expired" and the sweep
    # would see "unknown" and keep kicking under a dead token.
    from crr.core.ports import AuthStatusSource
    assert isinstance(auth_status_source, AuthStatusSource)
    lines = out.splitlines()
    assert lines.index("revived 0, gave up 0, already running 0") < lines.index("watchdog pass ran")


# --- revive: crashed claude session -> detached tmux (end to end) ---------

# --- session ops: remove / dismiss / reopen -----------------------------

def test_gc_removes_expired_archive_records_only(tmp_path, monkeypatch):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    archive = ArchiveStore(tmp_path)
    old = _live_entry(pid=1, boot_id="b")
    old["claude"] = _claude_field("11111111-1111-4111-8111-111111111111")
    fresh = _live_entry(pid=2, boot_id="b")
    fresh["claude"] = _claude_field("22222222-2222-4222-8222-222222222222")
    archive.archive(old, "gave-up", "2026-01-01T00:00:00+00:00")     # long ago
    archive.archive(fresh, "dismissed", "2099-01-01T00:00:00+00:00")  # future => kept
    assert cli.main(["gc"]) == 0
    sids = {r["entry"]["claude"]["session_id"] for r in archive.scan().records}
    assert sids == {"22222222-2222-4222-8222-222222222222"}  # only the fresh one remains


def test_gc_names_removed_sid8s(tmp_path, monkeypatch, capsys):
    # F14: gc reported a bare count while sibling problem-loops name files.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    archive = ArchiveStore(tmp_path)
    old = _live_entry(pid=1, boot_id="b")
    old["claude"] = _claude_field("11111111-1111-4111-8111-111111111111")
    archive.archive(old, "gave-up", "2026-01-01T00:00:00+00:00")
    assert cli.main(["gc"]) == 0
    out = capsys.readouterr().out
    assert "removed: ['11111111']" in out


def test_gc_prunes_dead_shells_from_earlier_boots(tmp_path, monkeypatch, capsys):
    # (#171) Nothing else ever removes them, and they block re-keying.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.boot_identity, "detect", lambda: _FakeBoot())
    store = JournalStore(tmp_path)
    for pid, boot in ((11, "an-earlier-boot"), (12, _FakeBoot().current())):
        shell = _live_entry(pid=pid, boot_id=boot)
        shell["claude"] = None
        store.write(shell)                                # 11 is stale: pruned; 12 is this boot: kept
    with_claude = _live_entry(pid=13, boot_id="an-earlier-boot")
    with_claude["claude"] = _claude_field("33333333-3333-4333-8333-333333333333")
    store.write(with_claude)                                              # a conversation: kept

    assert cli.main(["gc"]) == 0

    assert sorted(e["pid"] for e in store.scan().entries) == [12, 13]
    assert "1 stale shell" in capsys.readouterr().out


def test_gc_omits_removed_line_when_nothing_removed(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    ArchiveStore(tmp_path)  # empty archive dir
    assert cli.main(["gc"]) == 0
    out = capsys.readouterr().out
    assert "removed:" not in out


# --- F15: `crr archive --list` — the human read path archive lineage lacked

def test_archive_list_reports_none_when_empty(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    rc = cli.main(["archive", "--list"])
    out = capsys.readouterr().out
    assert rc == 0
    assert out.strip() == "no archived sessions"


def test_archive_list_prints_one_line_per_record_sorted_by_archived_at_desc(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    archive = ArchiveStore(tmp_path)
    old = _live_entry(pid=1, boot_id="b")
    old["claude"] = _claude_field("11111111-1111-4111-8111-111111111111")
    old["cwd"] = "/home/u/old"
    fresh = _live_entry(pid=2, boot_id="b")
    fresh["claude"] = _claude_field("22222222-2222-4222-8222-222222222222")
    fresh["cwd"] = "/home/u/fresh"
    archive.archive(old, "gave-up", "2026-01-01T00:00:00+00:00")
    archive.archive(fresh, "dismissed", "2026-06-01T00:00:00+00:00")

    rc = cli.main(["archive", "--list"])
    out = capsys.readouterr().out
    assert rc == 0
    lines = out.strip().splitlines()
    assert len(lines) == 2
    # most-recently-archived first
    assert lines[0].startswith("dismissed")
    assert "22222222" in lines[0] and "/home/u/fresh" in lines[0] and "2026-06-01" in lines[0]
    assert lines[1].startswith("gave-up")
    assert "11111111" in lines[1] and "/home/u/old" in lines[1] and "2026-01-01" in lines[1]


def test_archive_requires_the_list_flag(capsys):
    rc = cli.main(["archive"])
    assert rc == 2
    assert "usage: crr archive --list" in capsys.readouterr().err


def test_archive_list_surfaces_scan_problems_on_stderr(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    archive_dir = tmp_path / "archive"
    archive_dir.mkdir()
    (archive_dir / "corrupt.json").write_text("not json", encoding="utf-8")
    rc = cli.main(["archive", "--list"])
    out, err = capsys.readouterr()
    assert rc == 0
    assert "corrupt.json" in err
    assert "no archived sessions" in out


def test_remove_archives_then_delists(tmp_path, monkeypatch):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    store.write(new_entry(
        pid=42, cwd="/p", host="tmux", shell="zsh", boot_id="b",
        now="2026-07-24T00:00:00Z", claude=_claude_field(),
    ))
    assert cli.main(["remove", "--pid", "42"]) == 0
    assert not store.tabs_dir.joinpath("42.json").exists()
    assert len(archive.scan().records) == 1  # archives before delisting
    assert cli.main(["remove", "--pid", "42"]) == 0  # idempotent


@pytest.mark.skipif(platform.system() not in ("Linux", "Darwin"), reason="dismiss classifies (needs Linux or macOS boot adapter)")
def test_dismiss_archives_crashed_claude_session(tmp_path, monkeypatch):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    sid = "cccccccc-3333-4333-8333-333333333333"
    store.write(new_entry(  # different boot => crashed
        pid=42, cwd="/p", host="tmux", shell="zsh", boot_id="old-boot",
        now="2026-07-24T00:00:00Z", claude=_claude_field(sid),
    ))
    assert cli.main(["dismiss", "--pid", "42"]) == 0
    assert not store.tabs_dir.joinpath("42.json").exists()
    assert archive.read(sid)["reason"] == "dismissed"


@pytest.mark.skipif(platform.system() not in ("Linux", "Darwin"), reason="dismiss classifies (needs Linux or macOS boot adapter)")
def test_dismiss_refuses_a_live_session(tmp_path, monkeypatch):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    store = JournalStore(tmp_path)
    boot = boot_identity.detect().current()
    store.write(new_entry(  # same boot + our live pid => not crashed
        pid=os.getpid(), cwd="/p", host="tmux", shell="zsh", boot_id=boot,
        now="2026-07-24T00:00:00Z", claude=_claude_field(),
    ))
    rc = cli.main(["dismiss", "--pid", str(os.getpid())])
    assert rc != 0  # refuse to dismiss a live session
    assert store.tabs_dir.joinpath(f"{os.getpid()}.json").exists()  # untouched


@pytest.mark.skipif(
    platform.system() not in ("Linux", "Darwin") or shutil.which("tmux") is None,
    reason="reopen needs Linux boot adapter + tmux",
)
def test_reopen_revives_one_crashed_session(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "claude").write_text("#!/usr/bin/env bash\nexec sleep 300\n", encoding="utf-8")
    (bindir / "claude").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ.get('PATH', '')}")
    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path))
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    # No visible tab: unstubbed, reopen's real spawner opened an actual
    # Windows Terminal tab per suite run whose dead `tmux attach` outlived
    # the test (bug 2026-09-03; see conftest._forbid_unstubbed_tab_spawn).
    # The tmux revival below is the behavior under test, not the tab.
    monkeypatch.setattr(cli, "_tab_spawner_with_reason", lambda config, **k: (None, False, ""))

    store = JournalStore(tmp_path)
    sid = "dddddddd-4444-4444-8444-444444444444"
    store.write(new_entry(  # crashed (old boot) + claude
        pid=42, cwd=str(tmp_path), host="tmux", shell="zsh", boot_id="old-boot",
        now="2026-07-24T00:00:00Z", claude=_claude_field(sid),
    ))
    try:
        assert cli.main(["reopen", "--pid", "42"]) == 0
        assert store.read(42)["tmux_session"] == f"crr-{sid}"
        sessions = subprocess.run(
            ["tmux", "list-sessions", "-F", "#{session_name}"],
            capture_output=True, text=True,
        ).stdout
        assert f"crr-{sid}" in sessions
    finally:
        subprocess.run(["tmux", "kill-server"], capture_output=True)


@pytest.mark.skipif(platform.system() not in ("Linux", "Darwin"), reason="reopen classifies (needs Linux or macOS boot adapter)")
def test_reopen_refuses_claude_less_session(tmp_path, monkeypatch):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    _headless_tabs(monkeypatch)  # a Mac with tmux would probe Terminal.app (#133)
    store = JournalStore(tmp_path)
    store.write(new_entry(
        pid=42, cwd="/p", host="tmux", shell="zsh", boot_id="old-boot",
        now="2026-07-24T00:00:00Z", claude=None,
    ))
    assert cli.main(["reopen", "--pid", "42"]) != 0  # nothing to resume


def test_reopen_headless_drops_you_into_tmux(tmp_path, monkeypatch, capsys):
    # On a headless host, `crr reopen <pid>` reopens the parked session AND
    # runs the terminal primitive on it (attach if not in tmux) rather than
    # just printing a message.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.boot_identity, "detect", lambda: _FakeBoot())
    monkeypatch.setattr(cli.tmux, "RealTmux", _FakeTmuxRescued)  # available(), list_sessions()
    monkeypatch.setattr(cli, "_tab_spawner_with_reason", lambda config, **k: (None, False, ""))  # headless
    monkeypatch.delenv("TMUX", raising=False)  # not in tmux
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    sid = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
    store = JournalStore(tmp_path)
    store.write(new_entry(
        pid=42, cwd="/home/u/alpha", host="tmux", shell="zsh", boot_id="old-boot",
        now="2026-07-24T00:00:00Z", claude=_claude_field(sid), tmux_session="crr-8a1b2c3d"))

    # ops.reopen succeeds (parked entry stays tracked); stub it to avoid real tmux.
    monkeypatch.setattr(cli.ops, "reopen",
                        lambda *a, **k: SimpleNamespace(ok=True, degraded=False,
                                                        message="reopened 42 as crr-8a1b2c3d"))
    execed = []
    monkeypatch.setattr(cli, "_exec", lambda file, argv: execed.append((file, argv)))

    rc = cli.main(["reopen", "--pid", "42"])
    assert rc == 0
    assert execed == [("tmux", ["tmux", "attach", "-t", "crr-8a1b2c3d"])]


def test_reopen_headless_ghost_still_drops_you_in(tmp_path, monkeypatch, capsys):
    # A GHOST reopen delists the entry (store.remove) before returning ok.
    # The drop-in must still fire — the name is captured BEFORE reopen.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.boot_identity, "detect", lambda: _FakeBoot())
    monkeypatch.setattr(cli.tmux, "RealTmux", _FakeTmuxRescued)
    monkeypatch.setattr(cli, "_tab_spawner_with_reason", lambda config, **k: (None, False, ""))
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    sid = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
    store = JournalStore(tmp_path)
    store.write(new_entry(
        pid=42, cwd="/home/u/alpha", host="tmux", shell="zsh", boot_id="old-boot",
        now="2026-07-24T00:00:00Z", claude=_claude_field(sid), tmux_session="crr-8a1b2c3d"))

    def fake_reopen(*a, **k):
        JournalStore(tmp_path).remove(42)  # ghost delist
        return SimpleNamespace(ok=True, degraded=False,
                               message="ghost-restored 42 as crr-8a1b2c3d")
    monkeypatch.setattr(cli.ops, "reopen", fake_reopen)
    execed = []
    monkeypatch.setattr(cli, "_exec", lambda file, argv: execed.append((file, argv)))

    rc = cli.main(["reopen", "--pid", "42"])
    assert rc == 0
    assert execed == [("tmux", ["tmux", "attach", "-t", "crr-8a1b2c3d"])]


# --- reopen --sid / --host-crash-loop (#147) ---------------------------------

_HCL_SIDS = ("8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c01", "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c02")


def _archive_hcl(archive, pid, sid, reason="host-crash-loop", at="2026-10-09T12:18:00+00:00"):
    archive.archive(new_entry(
        pid=pid, cwd=f"/home/u/p{pid}", host="tmux", shell="zsh", boot_id="old-boot",
        now="2026-10-09T08:00:00+00:00", claude=_claude_field(sid),
        revive_strikes=1, revived_boot="kernel@9", host_deaths=10,
    ), reason, at)


def test_reopen_needs_exactly_one_target():
    with pytest.raises(SystemExit):
        cli.main(["reopen"])
    with pytest.raises(SystemExit):
        cli.main(["reopen", "--pid", "42", "--host-crash-loop"])


def test_reopen_host_crash_loop_restores_every_parked_session_and_reports_each(
        tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _archive_hcl(archive, 41, _HCL_SIDS[0])
    _archive_hcl(archive, 42, _HCL_SIDS[1])
    gave_up_sid = "aaaaaaaa-1111-4111-8111-111111111111"
    _archive_hcl(archive, 43, gave_up_sid, reason="gave-up")
    rc = cli.main(["reopen", "--host-crash-loop"])
    assert rc == 0
    out = capsys.readouterr().out
    for pid, sid in ((41, _HCL_SIDS[0]), (42, _HCL_SIDS[1])):
        e = store.read(pid)
        assert e["claude"]["session_id"] == sid
        assert (e["host_deaths"], e["revive_strikes"]) == (0, 0)
        assert sid[:8] in out and f"/home/u/p{pid}" in out
    assert out.count("restored ") == 2
    # Strike give-ups are not crash-loop bystanders: untouched.
    assert archive.read(gave_up_sid)["reason"] == "gave-up"
    with pytest.raises(KeyError):
        store.read(43)


def test_reopen_host_crash_loop_with_nothing_parked_says_so(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    assert cli.main(["reopen", "--host-crash-loop"]) == 0
    assert "no sessions parked by a host crash loop" in capsys.readouterr().out


def test_reopen_host_crash_loop_reports_a_refusal_and_exits_nonzero(
        tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _archive_hcl(archive, 41, _HCL_SIDS[0])
    _archive_hcl(archive, 42, _HCL_SIDS[1])
    store.write(new_entry(  # the second conversation was adopted again meanwhile
        pid=900, cwd="/home/u/p42", host="tmux", shell="zsh", boot_id="old-boot",
        now="2026-10-09T13:00:00+00:00", claude=_claude_field(_HCL_SIDS[1])))
    rc = cli.main(["reopen", "--host-crash-loop"])
    out, err = capsys.readouterr()
    assert rc == 1
    assert store.read(41)["claude"]["session_id"] == _HCL_SIDS[0]   # the other one still restored
    assert "already tracked" in err and _HCL_SIDS[1][:8] in err
    assert archive.read(_HCL_SIDS[1])["reason"] == "host-crash-loop"


def _stub_reopen_env(monkeypatch, tmp_path):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.boot_identity, "detect", lambda: _FakeBoot())
    monkeypatch.setattr(cli.tmux, "RealTmux", _FakeTmuxRescued)
    monkeypatch.setattr(cli, "_tab_spawner_with_reason", lambda config, **k: (None, True, ""))
    calls = []

    def fake_reopen(*a, **k):
        calls.append(a[7])  # the pid
        return SimpleNamespace(ok=True, degraded=False, message=f"reopened {a[7]} as crr-x")
    monkeypatch.setattr(cli.ops, "reopen", fake_reopen)
    return calls


def test_reopen_sid_restores_a_crash_looped_session_and_reopens_it_now(
        tmp_path, monkeypatch, capsys):
    calls = _stub_reopen_env(monkeypatch, tmp_path)
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _archive_hcl(archive, 42, _HCL_SIDS[0])
    rc = cli.main(["reopen", "--sid", _HCL_SIDS[0]])
    out = capsys.readouterr().out
    assert rc == 0
    assert calls == [42]            # reopened through the same op as --pid
    e = store.read(42)
    assert (e["host_deaths"], e["revive_strikes"]) == (0, 0)
    assert "restored" in out and "reopened 42" in out
    with pytest.raises(KeyError):
        archive.read(_HCL_SIDS[0])


def test_reopen_sid_says_the_watchdog_takes_over_when_the_reopen_itself_fails(
        tmp_path, monkeypatch, capsys):
    _stub_reopen_env(monkeypatch, tmp_path)
    monkeypatch.setattr(cli.ops, "reopen", lambda *a, **k: SimpleNamespace(
        ok=False, degraded=False, message="reopen 42: cannot determine tmux state"))
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _archive_hcl(archive, 42, _HCL_SIDS[0])
    rc = cli.main(["reopen", "--sid", _HCL_SIDS[0]])
    err = capsys.readouterr().err
    assert rc == 2
    assert store.read(42)["host_deaths"] == 0   # the restore itself stands
    assert "watchdog" in err


def test_reopen_sid_refuses_a_gave_up_session(tmp_path, monkeypatch, capsys):
    calls = _stub_reopen_env(monkeypatch, tmp_path)
    archive = ArchiveStore(tmp_path)
    _archive_hcl(archive, 42, _HCL_SIDS[0], reason="gave-up")
    rc = cli.main(["reopen", "--sid", _HCL_SIDS[0]])
    assert rc == 2
    assert calls == []
    assert "gave-up" in capsys.readouterr().err
    assert archive.read(_HCL_SIDS[0])["reason"] == "gave-up"


def test_reopen_sid_rejects_a_malformed_sid(tmp_path, monkeypatch, capsys):
    calls = _stub_reopen_env(monkeypatch, tmp_path)
    assert cli.main(["reopen", "--sid", "../etc/passwd"]) == 2
    assert calls == []
    assert "not a valid session id" in capsys.readouterr().err


@pytest.mark.skipif(platform.system() not in ("Linux", "Darwin"), reason="boot adapter")
def test_kick_refuses_a_crashed_session(tmp_path, monkeypatch, capsys):
    # A crashed entry is refused BEFORE any signalling (classifier gate),
    # so this exercises the CLI wiring without touching real processes.
    store = JournalStore(tmp_path)
    store.write(_live_entry(pid=os.getpid(),
                            boot_id="00000000-0000-4000-8000-000000000000"))  # foreign boot -> crashed
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    rc = cli.main(["kick", str(os.getpid())])
    out = capsys.readouterr().out
    assert rc == 1
    assert "crashed" in out


@pytest.mark.skipif(platform.system() not in ("Linux", "Darwin"), reason="boot adapter")
def test_close_reports_no_session(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    rc = cli.main(["close", "424242"])
    assert rc == 1
    assert "no session" in capsys.readouterr().out


@pytest.mark.skipif(
    shutil.which("tmux") is None or platform.system() not in ("Linux", "Darwin"),
    reason="detmux needs tmux + Linux/macOS boot adapter",
)
def test_detmux_reports_no_session(tmp_path, monkeypatch, capsys):
    # tmux is present (RealTmux.available() gate passes), so the store
    # lookup is what fails — exercising the CLI wiring (parser ->
    # mutation_lock -> ops.detmux) without touching real tmux state.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    _headless_tabs(monkeypatch)  # a Mac with tmux would probe Terminal.app (#133)
    rc = cli.main(["detmux", "424242"])
    assert rc == 1
    assert "no session" in capsys.readouterr().err


@pytest.mark.skipif(platform.system() not in ("Linux", "Darwin"), reason="detmux classifies (needs Linux or macOS boot adapter)")
def test_detmux_attaches_a_session_via_cli(tmp_path, monkeypatch, capsys):
    # End-to-end through `crr detmux` with a fake tmux + fake (always-
    # available) tab spawner standing in for the real adapters — pins the
    # CLI wiring (parser -> mutation_lock -> ops.detmux with the journaled
    # store) reaching a "live" tmux session and clearing its bookkeeping,
    # without spawning any real tmux server (real-tmux semantics are
    # already covered by Task 1's ops-level tests).
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)

    name = "crr-detmuxtest"

    class _FakeTmux:
        def __init__(self, *a, **k):
            pass

        def available(self):
            return True

        def list_sessions(self):
            return {name}


        def attached_sessions(self):
            return set()
    class _FakeTab:
        def available(self):
            return True

        def open_tab(self, argv):
            pass

    monkeypatch.setattr(cli.tmux, "RealTmux", _FakeTmux)
    monkeypatch.setattr(cli, "_tab_spawner_with_reason", lambda config, **k: (_FakeTab(), True, ""))

    store = JournalStore(tmp_path)
    store.write(new_entry(
        pid=42, cwd=str(tmp_path), host="tmux", shell="zsh", boot_id="old-boot",
        now="2026-07-24T00:00:00Z", claude=_claude_field(),
    ))
    entry = store.read(42)
    entry["tmux_session"] = name
    store.write(entry)

    rc = cli.main(["detmux", "42"])
    assert rc == 0
    with pytest.raises(KeyError):
        store.read(42)
    out = capsys.readouterr().out
    assert "de-tmuxed" in out
    assert "crr no longer manages it" in out


@pytest.mark.skipif(
    shutil.which("tmux") is None or platform.system() not in ("Linux", "Darwin"),
    reason="untmux needs tmux + Linux/macOS boot adapter",
)
def test_untmux_reports_no_session(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    _headless_tabs(monkeypatch)  # a Mac with tmux would probe Terminal.app (#133)
    rc = cli.main(["untmux", "424242"])
    assert rc == 1
    assert "no session" in capsys.readouterr().err


@pytest.mark.skipif(platform.system() not in ("Linux", "Darwin"), reason="untmux classifies (needs Linux or macOS boot adapter)")
def test_untmux_kills_and_relaunches_via_cli(tmp_path, monkeypatch, capsys):
    # Mirrors test_detmux_attaches_a_session_via_cli: fake tmux + fake
    # (always-available) tab spawner stand in for the real adapters, so this
    # pins the CLI wiring (parser -> mutation_lock -> ops.untmux with the
    # journaled store) without touching real tmux state.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)

    name = "crr-untmuxtest"

    class _FakeTmux:
        def __init__(self, *a, **k):
            pass

        def available(self):
            return True

        def list_sessions(self):
            return {name}


        def attached_sessions(self):
            return set()
        def kill_session(self, session_name):
            pass

    opened = []

    class _FakeTab:
        def available(self):
            return True

        def open_tab(self, argv, cwd=None):
            opened.append((list(argv), cwd))

    monkeypatch.setattr(cli.tmux, "RealTmux", _FakeTmux)
    monkeypatch.setattr(cli, "_tab_spawner_with_reason", lambda config, **k: (_FakeTab(), True, ""))

    store = JournalStore(tmp_path)
    store.write(new_entry(
        pid=42, cwd=str(tmp_path), host="tmux", shell="zsh", boot_id="old-boot",
        now="2026-07-24T00:00:00Z", claude=_claude_field(),
    ))
    entry = store.read(42)
    entry["tmux_session"] = name
    store.write(entry)

    rc = cli.main(["untmux", "42"])
    assert rc == 0
    with pytest.raises(KeyError):
        store.read(42)
    # Relaunched through a shimmed interactive shell (#33), not bare claude —
    # so the new window self-registers and crr keeps tracking it.
    assert opened == [(["zsh", "-i", "-c", f"claude --resume {_SID}"], str(tmp_path))]
    out = capsys.readouterr().out
    assert "un-tmuxed" in out
    assert "crr still manages it" in out
    assert "crr no longer manages it" not in out


def test_untracked_view_reads_last_prompt_from_the_transcript(tmp_path, monkeypatch):
    # A journal entry (what an archive record wraps) never carries last_prompt,
    # but the untracked session's transcript is still on disk — so the retrack
    # panel reads the real last prompt from it (parity with the discoverable
    # panel), rather than omitting the field. Lazy panel only, never the poll.
    sid = "eeeeeeee-5555-4555-8555-555555555555"
    set_home(monkeypatch, str(tmp_path / "home"))
    _write_discover_transcript(tmp_path / "home", "/p42", sid, [
        _discover_user_rec("the last thing I typed", cwd="/p42"),
    ])
    entry = new_entry(
        pid=42, cwd="/p42", host="tmux", shell="zsh", boot_id="old-boot",
        now="2026-07-24T00:00:00Z", claude=_claude_field(sid),
    )
    record = {"entry": entry, "reason": "untracked", "archived_at": "2026-08-01T00:00:00+00:00"}
    view = cli._untracked_view(record, cap=80, model_tail_lines=40)
    assert view["last_prompt"] == "the last thing I typed"
    assert set(view) == {"session_id", "sid8", "cwd", "archived_at", "last_prompt"}


def test_untracked_view_last_prompt_empty_when_transcript_absent(tmp_path, monkeypatch):
    # A gone/unreadable transcript degrades to "" — honest empty, never an error.
    sid = "eeeeeeee-5555-4555-8555-555555555555"
    set_home(monkeypatch, str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    entry = new_entry(
        pid=42, cwd="/p42", host="tmux", shell="zsh", boot_id="old-boot",
        now="2026-07-24T00:00:00Z", claude=_claude_field(sid),
    )
    record = {"entry": entry, "reason": "untracked", "archived_at": "2026-08-01T00:00:00+00:00"}
    view = cli._untracked_view(record, cap=80, model_tail_lines=40)
    assert view["last_prompt"] == ""


# --- retrack (C2) — undo untrack/detmux, no platform gating needed --------

def _archived_untracked(archive, pid, sid, reason="untracked", archived_at="2026-08-01T00:00:00+00:00"):
    entry = new_entry(
        pid=pid, cwd=f"/p{pid}", host="tmux", shell="zsh", boot_id="old-boot",
        now="2026-07-24T00:00:00Z", claude=_claude_field(sid),
    )
    archive.archive(entry, reason, archived_at)
    return entry


def test_retrack_by_sid_restores_the_session(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    sid = "eeeeeeee-5555-4555-8555-555555555555"
    _archived_untracked(archive, 42, sid)

    rc = cli.main(["retrack", "--sid", sid])
    assert rc == 0
    out = capsys.readouterr().out
    assert f"retracked {sid[:8]}" in out
    assert store.read(42)["claude"]["session_id"] == sid
    with pytest.raises(KeyError):
        archive.read(sid)


def test_retrack_by_sid_rejects_a_malformed_sid(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    rc = cli.main(["retrack", "--sid", "not-a-uuid"])
    assert rc == 2
    assert "not a valid session id" in capsys.readouterr().err


def test_retrack_by_sid_reports_a_missing_record(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    sid = "eeeeeeee-5555-4555-8555-555555555555"
    rc = cli.main(["retrack", "--sid", sid])
    assert rc == 1
    assert "no archived session" in capsys.readouterr().err


def test_retrack_last_defaults_to_ten_most_recent(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    sids = [f"{i:08d}-0000-4000-8000-000000000000" for i in range(12)]
    for i, sid in enumerate(sids):
        _archived_untracked(archive, i, sid, archived_at=f"2026-08-01T00:00:{i:02d}+00:00")

    rc = cli.main(["retrack"])
    assert rc == 0
    out = capsys.readouterr().out
    # The 10 most recently archived (highest index) were retracked; the two
    # oldest (index 0, 1) are left behind.
    for sid in sids[2:]:
        assert store.read(sids.index(sid))["claude"]["session_id"] == sid
    for sid in sids[:2]:
        assert archive.read(sid)["reason"] == "untracked"
    assert out.count("retracked ") == 10


def test_retrack_last_n_retracks_only_the_most_recent_n(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    old_sid = "10000000-0000-4000-8000-000000000000"
    new_sid = "20000000-0000-4000-8000-000000000000"
    _archived_untracked(archive, 1, old_sid, archived_at="2026-08-01T00:00:00+00:00")
    _archived_untracked(archive, 2, new_sid, archived_at="2026-08-01T00:00:01+00:00")

    rc = cli.main(["retrack", "--last", "1"])
    assert rc == 0
    assert store.read(2)["claude"]["session_id"] == new_sid  # the more recent one
    with pytest.raises(KeyError):
        store.read(1)
    assert archive.read(old_sid)["reason"] == "untracked"  # left behind


def test_retrack_reports_nothing_to_do_when_archive_is_empty(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    rc = cli.main(["retrack"])
    assert rc == 0
    assert "no untracked sessions to retrack" in capsys.readouterr().out


def test_retrack_ignores_non_untracked_archive_records(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    archive = ArchiveStore(tmp_path)
    sid = "33333333-3333-4333-8333-333333333333"
    _archived_untracked(archive, 1, sid, reason="dismissed")

    rc = cli.main(["retrack"])
    assert rc == 0
    assert "no untracked sessions to retrack" in capsys.readouterr().out
    assert archive.read(sid)["reason"] == "dismissed"  # untouched


def test_retrack_rejects_sid_combined_with_last(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    sid = "44444444-4444-4444-8444-444444444444"
    rc = cli.main(["retrack", "--sid", sid, "--last", "5"])
    assert rc == 2
    assert "--sid cannot be combined with --last" in capsys.readouterr().err


def test_retrack_rejects_a_negative_last(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    rc = cli.main(["retrack", "--last", "-1"])
    assert rc == 2
    assert "--last must not be negative" in capsys.readouterr().err


def test_retrack_surfaces_scan_problems_on_stderr(tmp_path, monkeypatch, capsys):
    # Mirrors test_archive_list_surfaces_scan_problems_on_stderr: a corrupt
    # archive file must be reported, never silently dropped from the count.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    archive_dir = tmp_path / "archive"
    archive_dir.mkdir()
    (archive_dir / "corrupt.json").write_text("not json", encoding="utf-8")

    rc = cli.main(["retrack"])
    out, err = capsys.readouterr()
    assert rc == 0
    assert "corrupt.json" in err
    assert "no untracked sessions to retrack" in out


# --- discover (T-C, C3) — surface + adopt untracked transcripts -----------


def _write_discover_transcript(home, cwd, sid, records):
    d = home / ".claude" / "projects" / cwd.replace("/", "-")
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{sid}.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return p


def _discover_user_rec(text, cwd=None, **extra):
    rec = {"type": "user", "message": {"role": "user", "content": text}}
    if cwd is not None:
        rec["cwd"] = cwd
    rec.update(extra)
    return rec


_DISCOVER_SID = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"


def test_discover_lists_untracked_transcripts(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    set_home(monkeypatch, str(tmp_path / "home"))
    _write_discover_transcript(tmp_path / "home", "/home/u/proj", _DISCOVER_SID, [
        _discover_user_rec("a prompt", cwd="/home/u/proj", timestamp="2026-08-01T00:00:00Z"),
    ])
    rc = cli.main(["discover"])
    out = capsys.readouterr().out
    assert rc == 0
    assert _DISCOVER_SID[:8] in out
    assert "/home/u/proj" in out
    assert "a prompt" in out


def test_discover_collapses_a_worktrees_fan_out_into_one_row(tmp_path, monkeypatch, capsys):
    # #34: two untracked transcripts in one .claude/worktrees checkout fold
    # into a single row (with a "+N more" note); a normal-cwd transcript
    # beside them stays its own row.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    set_home(monkeypatch, str(tmp_path / "home"))
    wt = "/home/u/proj/.claude/worktrees/feat"
    wt_sids = ["aaaaaaaa-1111-4111-8111-111111111111",
               "bbbbbbbb-2222-4222-8222-222222222222"]
    for sid in wt_sids:
        _write_discover_transcript(tmp_path / "home", wt, sid,
                                   [_discover_user_rec("subagent run", cwd=wt)])
    normal_sid = "cccccccc-3333-4333-8333-333333333333"
    _write_discover_transcript(tmp_path / "home", "/home/u/proj/scripts", normal_sid,
                               [_discover_user_rec("a real conversation", cwd="/home/u/proj/scripts")])
    rc = cli.main(["discover"])
    out = capsys.readouterr().out
    assert rc == 0
    # The two worktree transcripts collapsed: exactly ONE representative sid
    # shows, and it announces the folded sibling.
    assert sum(sid[:8] in out for sid in wt_sids) == 1
    assert "(+1 more in this worktree)" in out
    # The non-worktree conversation is untouched.
    assert normal_sid[:8] in out


def test_discover_excludes_journaled_sessions(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    set_home(monkeypatch, str(tmp_path / "home"))
    store = JournalStore(tmp_path / "state")
    _seed(store, 4242, cwd="/home/u/proj")
    entry = store.read(4242)
    entry["claude"] = _claude_field(_DISCOVER_SID)
    store.write(entry)
    _write_discover_transcript(tmp_path / "home", "/home/u/proj", _DISCOVER_SID, [
        _discover_user_rec("a prompt", cwd="/home/u/proj"),
    ])
    rc = cli.main(["discover"])
    out = capsys.readouterr().out
    assert rc == 0
    assert _DISCOVER_SID[:8] not in out
    assert "no discoverable" in out


def test_discover_empty_prints_a_clean_message(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    set_home(monkeypatch, str(tmp_path / "home"))
    rc = cli.main(["discover"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "no discoverable (untracked) transcripts" in out


def test_discover_adopt_writes_a_valid_journal_entry(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    set_home(monkeypatch, str(tmp_path / "home"))
    _write_discover_transcript(tmp_path / "home", "/home/u/proj", _DISCOVER_SID, [
        _discover_user_rec("a prompt", cwd="/home/u/proj"),
    ])
    rc = cli.main(["discover", "--adopt", _DISCOVER_SID])
    out = capsys.readouterr().out
    assert rc == 0
    assert "adopted" in out
    assert _DISCOVER_SID[:8] in out
    # Discloses the competing-resume hazard, not just "no attach": the
    # watchdog holds off (#153), but Reopen on the adopted card does not.
    assert "does NOT attach to a running process" in out
    assert "watchdog leaves it alone" in out
    assert "second" in out and "claude --resume" in out

    store = JournalStore(tmp_path / "state")
    scan = store.scan()
    assert not scan.problems
    matches = [e for e in scan.entries if e["claude"]["session_id"] == _DISCOVER_SID]
    assert len(matches) == 1
    entry = matches[0]
    contracts.validate_journal_entry(entry)
    assert entry["cwd"] == "/home/u/proj"
    assert entry["claude"]["sid_source"] == "guessed"
    assert entry["tmux_session"] is None


def test_discover_adopt_journals_the_shell_untmux_will_reopen_in(tmp_path, monkeypatch, capsys):
    # (#152) Un-tmux reopens in the journaled shell, and only a shell with the
    # shim re-registers the session. A placeholder "bash" on a fish host drops
    # the conversation out of tracking.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    set_home(monkeypatch, str(tmp_path / "home"))
    monkeypatch.setattr(cli.host, "login_shell", lambda: "fish")
    _write_discover_transcript(tmp_path / "home", "/home/u/proj", _DISCOVER_SID, [
        _discover_user_rec("a prompt", cwd="/home/u/proj"),
    ])
    assert cli.main(["discover", "--adopt", _DISCOVER_SID]) == 0
    entry = JournalStore(tmp_path / "state").scan().entries[0]
    assert cli.ops.tracked_resume_argv(entry)[0] == "fish"


def test_discover_adopt_uses_the_transcripts_authoritative_cwd(tmp_path, monkeypatch, capsys):
    # The project dir name is "-home-u-Real-Dashed-Proj", which a naive
    # decode would mangle into "/home/u/Real/Dashed/Proj". The transcript's
    # own stamped cwd is what must land in the adopted entry.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    set_home(monkeypatch, str(tmp_path / "home"))
    _write_discover_transcript(tmp_path / "home", "/home/u/Real-Dashed-Proj", _DISCOVER_SID, [
        _discover_user_rec("a prompt", cwd="/home/u/Real-Dashed-Proj"),
    ])
    rc = cli.main(["discover", "--adopt", _DISCOVER_SID])
    assert rc == 0
    entry = JournalStore(tmp_path / "state").scan().entries[0]
    assert entry["cwd"] == "/home/u/Real-Dashed-Proj"


def test_discover_adopt_rejects_a_malformed_sid(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    rc = cli.main(["discover", "--adopt", "not-a-uuid"])
    assert rc == 2
    assert "not a valid session id" in capsys.readouterr().err


def test_discover_adopt_reports_a_non_discoverable_sid(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    set_home(monkeypatch, str(tmp_path / "home"))
    rc = cli.main(["discover", "--adopt", _DISCOVER_SID])
    assert rc == 1
    assert "not a discoverable" in capsys.readouterr().err


def test_discover_adopt_is_idempotent_on_repeat(tmp_path, monkeypatch, capsys):
    # Re-adopting the same sid lands in the same pid slot rather than
    # leaking a second journal file.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    set_home(monkeypatch, str(tmp_path / "home"))
    _write_discover_transcript(tmp_path / "home", "/home/u/proj", _DISCOVER_SID, [
        _discover_user_rec("a prompt", cwd="/home/u/proj"),
    ])
    rc1 = cli.main(["discover", "--adopt", _DISCOVER_SID])
    assert rc1 == 0
    # After the first adopt the sid is tracked, so it's no longer
    # "discoverable" -> the second attempt refuses honestly rather than
    # duplicating the entry.
    capsys.readouterr()
    rc2 = cli.main(["discover", "--adopt", _DISCOVER_SID])
    assert rc2 == 1
    store = JournalStore(tmp_path / "state")
    matches = [e for e in store.scan().entries if e["claude"]["session_id"] == _DISCOVER_SID]
    assert len(matches) == 1


def test_discover_adopt_refuses_a_pid_slot_collision(tmp_path, monkeypatch, capsys):
    # A different session's journal entry already occupies the deterministic
    # synthetic pid slot discovery.adopted_pid(_DISCOVER_SID) would land in.
    # Adopt must refuse rather than silently overwrite it.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    set_home(monkeypatch, str(tmp_path / "home"))
    store = JournalStore(tmp_path / "state")
    other_sid = "99999999-9999-4999-8999-999999999999"
    colliding_pid = discovery.adopted_pid(_DISCOVER_SID)
    store.write(new_entry(
        pid=colliding_pid, cwd="/home/u/other", host="tmux", shell="zsh",
        boot_id="some-real-boot", now="2026-08-01T00:00:00Z",
        claude=_claude_field(other_sid),
    ))
    _write_discover_transcript(tmp_path / "home", "/home/u/proj", _DISCOVER_SID, [
        _discover_user_rec("a prompt", cwd="/home/u/proj"),
    ])

    rc = cli.main(["discover", "--adopt", _DISCOVER_SID])
    err = capsys.readouterr().err
    assert rc == 1
    assert "collision" in err

    # The pre-existing entry must survive untouched.
    entry = store.read(colliding_pid)
    assert entry["claude"]["session_id"] == other_sid
    assert entry["cwd"] == "/home/u/other"


def test_discover_survives_a_naive_last_active_timestamp(tmp_path, monkeypatch, capsys):
    # fromisoformat happily parses a timestamp with no UTC offset; naively
    # subtracting it from the (always-aware) `_now()` raises TypeError, not
    # ValueError — that must not crash the whole listing.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    set_home(monkeypatch, str(tmp_path / "home"))
    _write_discover_transcript(tmp_path / "home", "/home/u/proj", _DISCOVER_SID, [
        _discover_user_rec("a prompt", cwd="/home/u/proj", timestamp="2026-08-01T00:00:00"),
    ])
    rc = cli.main(["discover"])
    out = capsys.readouterr().out
    assert rc == 0
    assert _DISCOVER_SID[:8] in out


def test_discover_surfaces_corrupt_journal_files_on_stderr(tmp_path, monkeypatch, capsys):
    # Mirrors test_retrack_surfaces_scan_problems_on_stderr: a corrupt
    # tabs/<pid>.json must be reported, never silently dropped — dropping
    # it would leave that pid's sid out of the "journaled" exclusion set
    # and surface an already-tracked session as falsely "discoverable".
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    set_home(monkeypatch, str(tmp_path / "home"))
    tabs_dir = tmp_path / "state" / "tabs"
    tabs_dir.mkdir(parents=True)
    (tabs_dir / "99.json").write_text("not json", encoding="utf-8")

    rc = cli.main(["discover"])
    out, err = capsys.readouterr()
    assert rc == 0
    assert "99.json" in err
    assert "no discoverable" in out


class _FakeBoot:
    """Stands in for boot_identity.detect() so `rescued` tests aren't
    gated to a real Linux/macOS boot adapter (mirrors the fake-tmux
    technique used by test_detmux_attaches_a_session_via_cli)."""

    def current(self):
        return "current-boot"


class _FakeTmuxRescued:
    def __init__(self, *a, **k):
        pass

    def available(self):
        return True

    def list_sessions(self):
        return {"crr-8a1b2c3d"}

    def attached_sessions(self):
        return set()  # nothing opened yet -> the parked session is offered


def test_rescued_lists_prior_boot_parked_sessions(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.boot_identity, "detect", lambda: _FakeBoot())
    monkeypatch.setattr(cli.tmux, "RealTmux", _FakeTmuxRescued)

    sid = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
    store = JournalStore(tmp_path)
    store.write(new_entry(  # prior-boot entry parked in a live tmux session
        pid=42, cwd=str(tmp_path), host="tmux", shell="zsh", boot_id="old-boot",
        now="2026-07-24T00:00:00Z", claude=_claude_field(sid), tmux_session="crr-8a1b2c3d",
    ))

    rc = cli.main(["rescued"])
    out = capsys.readouterr().out
    assert rc == 0
    assert f"#42 · 8a1b2c3d {tmp_path} → crr-8a1b2c3d" in out
    assert "attach: tmux attach -t <name> · dashboard: Reopen/Untrack" in out


def test_rescued_reports_none(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.boot_identity, "detect", lambda: _FakeBoot())
    monkeypatch.setattr(cli.tmux, "RealTmux", _FakeTmuxRescued)

    rc = cli.main(["rescued"])
    assert rc == 0
    assert "no rescued sessions" in capsys.readouterr().out


def test_rescued_refuses_loudly_on_a_platform_without_boot_identity(
        tmp_path, monkeypatch, capsys):
    # `crr rescued` never reads the boot id, but it still asks for the
    # adapter: on a platform crr cannot identify a boot on, every "restored
    # after the last reboot" claim is unfounded, so it exits 2 with the
    # adapter's own message instead of printing "no rescued sessions".
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)

    def _unsupported():
        raise NotImplementedError("no boot-identity adapter for 'Plan9' yet")

    monkeypatch.setattr(cli.boot_identity, "detect", _unsupported)
    monkeypatch.setattr(cli.tmux, "RealTmux", _FakeTmuxRescued)

    rc = cli.main(["rescued"])
    out, err = capsys.readouterr()
    assert rc == 2
    assert "crr rescued: no boot-identity adapter for 'Plan9' yet" in err
    assert "no rescued sessions" not in out


class _FakeTmuxUnknown:
    """F16: available() but list_sessions() can't determine liveness."""

    def __init__(self, *a, **k):
        pass

    def available(self):
        return True

    def list_sessions(self):
        return None

    def attached_sessions(self):
        return None


def test_rescued_reports_none_when_tmux_liveness_is_unknown(tmp_path, monkeypatch, capsys):
    # F16: unknown liveness must never be silently treated as "definitely
    # rescued" — but per spec it degrades to the same "no rescued sessions"
    # a genuinely-empty tmux server produces (never a prompt on unknown).
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.boot_identity, "detect", lambda: _FakeBoot())
    monkeypatch.setattr(cli.tmux, "RealTmux", _FakeTmuxUnknown)

    sid = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
    store = JournalStore(tmp_path)
    store.write(new_entry(  # would be rescued if liveness were confirmed
        pid=42, cwd=str(tmp_path), host="tmux", shell="zsh", boot_id="old-boot",
        now="2026-07-24T00:00:00Z", claude=_claude_field(sid), tmux_session="crr-8a1b2c3d",
    ))

    rc = cli.main(["rescued"])
    out, err = capsys.readouterr()
    assert rc == 0
    assert "no rescued sessions" in out
    # Finding 2 (re-audit): the None-liveness degrade used to be silent —
    # mirror the sibling journal-problems stderr pattern instead of
    # quietly undercounting.
    assert "crr rescued: tmux state unknown — rescued sessions may be undercounted" in err


def _rescue_check_setup(monkeypatch, tmp_path, found):
    """Common wiring for `crr rescue-check` tests: fake boot + fake tmux
    (SAFETY: never the real adapters — this machine runs production crr
    with live sessions) and a monkeypatched rescue.rescued_sessions that
    ignores its (journal/boot/live-tmux) inputs and returns `found`
    directly, so tests don't need real journal fixtures."""
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.boot_identity, "detect", lambda: _FakeBoot())
    monkeypatch.setattr(cli.tmux, "RealTmux", _FakeTmuxRescued)
    monkeypatch.setattr(cli.rescue, "rescued_sessions", lambda *a, **k: found)


def test_rescue_check_silent_when_marker_exists(tmp_path, monkeypatch, capsys):
    _rescue_check_setup(monkeypatch, tmp_path, [{"pid": 42}])
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    cli.rescue.claim_prompt(tmp_path, "current-boot")  # already prompted this boot
    calls = []
    monkeypatch.setattr(cli.ops, "reopen", lambda *a, **k: calls.append(a))

    rc = cli.main(["rescue-check"])
    out, err = capsys.readouterr()
    assert rc == 0
    assert out == "" and err == ""
    assert calls == []


def test_rescue_check_silent_when_not_a_tty(tmp_path, monkeypatch, capsys):
    _rescue_check_setup(monkeypatch, tmp_path, [{"pid": 42}])
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    rc = cli.main(["rescue-check"])
    out, err = capsys.readouterr()
    assert rc == 0
    assert out == "" and err == ""
    # a later interactive shell must still be offered -> marker NOT written
    assert cli.rescue.already_prompted(tmp_path, "current-boot") is False


def test_rescue_check_silent_when_tmux_liveness_is_unknown(tmp_path, monkeypatch, capsys):
    # F16: unknown liveness must never surface a prompt (a false "rescued
    # session" the user can't actually attach to would be worse than
    # staying silent) — real rescue.rescued_sessions is exercised here
    # (not mocked) to prove the None->set() conversion happens before it,
    # since `sid in None` would otherwise raise.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.boot_identity, "detect", lambda: _FakeBoot())
    monkeypatch.setattr(cli.tmux, "RealTmux", _FakeTmuxUnknown)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    sid = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
    store = JournalStore(tmp_path)
    store.write(new_entry(  # would be rescued if liveness were confirmed
        pid=42, cwd=str(tmp_path), host="tmux", shell="zsh", boot_id="old-boot",
        now="2026-07-24T00:00:00Z", claude=_claude_field(sid), tmux_session="crr-8a1b2c3d",
    ))

    rc = cli.main(["rescue-check"])
    out, err = capsys.readouterr()
    assert rc == 0
    assert out == ""  # never a prompt on unconfirmed liveness
    # Finding 3 (re-audit): same stderr note as `crr rescued` (item 2), under
    # this command's own name. The interactive shims redirect stderr to
    # /dev/null on startup, so this stays quiet there; a manual
    # `crr rescue-check` sees it.
    assert "crr rescue-check: tmux state unknown — rescued sessions may be undercounted" in err
    assert cli.rescue.already_prompted(tmp_path, "current-boot") is False  # nothing claimed


def test_rescue_check_headless_prompts_and_declines_once(tmp_path, monkeypatch, capsys):
    # Superseded by #headless: a genuinely headless host (tabs_expected
    # False) now PROMPTS like the GUI path instead of degrading straight to
    # a notice (that notice remains, but only for the "tab concept exists
    # but unavailable" branch — see test_rescue_check_prints_notice_when_
    # tab_unavailable below). This still proves the once-per-boot claim
    # applies on the headless path too.
    _rescue_check_setup(monkeypatch, tmp_path, [{"pid": 42}, {"pid": 43}])
    (tmp_path / "config.toml").write_text("rescue_auto_open = false\n", encoding="utf-8")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(cli, "_tab_spawner", lambda config, **k: (None, False))
    monkeypatch.setattr(cli.select, "select", lambda r, w, x, timeout: ([], [], []))  # timeout -> decline

    rc = cli.main(["rescue-check"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "2 conversation(s) restored after the last reboot" in out
    assert "not now — 'crr rescued' lists them" in out
    assert cli.rescue.already_prompted(tmp_path, "current-boot") is True

    rc2 = cli.main(["rescue-check"])
    out2 = capsys.readouterr().out
    assert rc2 == 0
    assert out2 == ""  # once-per-boot: second call is silent


def test_rescue_check_headless_notice_claims_before_printing(tmp_path, monkeypatch, capsys):
    """The headless-notice outcome must ALSO claim before it becomes
    visible (brief: "decide deliberately where the claim happens for the
    notice outcome too... claim before printing it") — not just the
    interactive [Y/n] prompt. Force the claim to lose and assert the
    notice text never reaches stdout, discriminating this from an
    implementation that prints the notice first and claims/marks after."""
    _rescue_check_setup(monkeypatch, tmp_path, [{"pid": 42}, {"pid": 43}])
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(cli, "_tab_spawner", lambda config, **k: (None, False))
    monkeypatch.setattr(cli.rescue, "claim_prompt", lambda *a, **k: False)

    rc = cli.main(["rescue-check"])
    out, err = capsys.readouterr()
    assert rc == 0
    assert out == "" and err == ""


def test_rescue_check_prints_notice_when_tab_unavailable(tmp_path, monkeypatch, capsys):
    # tabs_expected True (host HAS a concept of tabs, e.g. WSL) but the
    # spawner itself is unavailable right now (e.g. a dead interop handler)
    # -> the honest notice, never a prompt. This is the one remaining
    # notice-only outcome after #headless moved the tabs_expected-False
    # branch onto the prompt+tmux path.
    _rescue_check_setup(monkeypatch, tmp_path, [{"pid": 42}, {"pid": 43}])
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    monkeypatch.setattr(cli, "_tab_spawner", lambda config, **k: (None, True))

    rc = cli.main(["rescue-check"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "2 conversation(s) restored after the last reboot" in out
    assert "'crr rescued' lists them" in out
    assert "tmux attach -t <name>" in out
    assert cli.rescue.already_prompted(tmp_path, "current-boot") is True


def test_rescue_check_yes_reopens_tabs_keeping_them_tracked_and_marks(tmp_path, monkeypatch, capsys):
    # [Y] must REOPEN each restored conversation (attach a tab, keep it
    # tracked) — NOT detmux, which untracks. So the conversations stay on
    # the dashboard and survive the next reboot too (#30 / #33 principle).
    _rescue_check_setup(monkeypatch, tmp_path, [{"pid": 42}, {"pid": 43}])
    (tmp_path / "config.toml").write_text("rescue_auto_open = false\n", encoding="utf-8")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    class _FakeTab:
        def available(self):
            return True

    monkeypatch.setattr(cli, "_tab_spawner", lambda config, **k: (_FakeTab(), True))
    monkeypatch.setattr(cli.select, "select", lambda r, w, x, timeout: (r, [], []))
    monkeypatch.setattr(sys.stdin, "readline", lambda: "y\n")

    calls = []

    def fake_reopen(store, archive, tmux_spawner, controller, flags, boot, probe,
                    pid, now, *, grace, remote_control, tab_spawner, tabs_expected,
                    crr_bin=None, tab_health=None, restart=True):
        calls.append(pid)
        return SimpleNamespace(ok=True, degraded=False, message=f"reopened {pid} as crr-x")

    # If the old detmux path is still wired, this stays untouched and the
    # assertion on `calls` fails — the discriminator between the two ops.
    monkeypatch.setattr(cli.ops, "reopen", fake_reopen)
    monkeypatch.setattr(cli.ops, "detmux",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must reopen, not detmux")))

    rc = cli.main(["rescue-check"])
    out = capsys.readouterr().out
    assert rc == 0
    assert calls == [42, 43]
    assert "reopened 42" in out and "reopened 43" in out
    assert cli.rescue.already_prompted(tmp_path, "current-boot") is True


def test_rescue_check_auto_open_skips_prompt_and_reopens(tmp_path, monkeypatch, capsys):
    """rescue_auto_open=true (the default) must open tabs for restored
    sessions WITHOUT prompting — select.select must never be called, and
    ops.reopen must be called for each found session."""
    _rescue_check_setup(monkeypatch, tmp_path, [{"pid": 42}, {"pid": 43}])
    # No config.toml written — rescue_auto_open defaults to True
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    class _FakeTab:
        def available(self):
            return True

    monkeypatch.setattr(cli, "_tab_spawner", lambda config, **k: (_FakeTab(), True))
    monkeypatch.setattr(cli.select, "select",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("select.select must not be called when auto_open is true")))

    calls = []

    def fake_reopen(store, archive, tmux_spawner, controller, flags, boot, probe,
                    pid, now, *, grace, remote_control, tab_spawner, tabs_expected,
                    crr_bin=None, tab_health=None, restart=True):
        calls.append(pid)
        return SimpleNamespace(ok=True, degraded=False, message=f"reopened {pid} as crr-x")

    monkeypatch.setattr(cli.ops, "reopen", fake_reopen)

    rc = cli.main(["rescue-check"])
    out = capsys.readouterr().out
    assert rc == 0
    assert calls == [42, 43]
    assert "reopened 42" in out and "reopened 43" in out
    assert cli.rescue.already_prompted(tmp_path, "current-boot") is True


def test_rescue_check_opens_tabs_without_restarting(tmp_path, monkeypatch, capsys):
    """#189: the sessions rescue-check finds are already running in tmux (the
    watchdog revived them). Reopening them with the dashboard's restart
    killed 8 healthy claudes at one login, so the login restore must ask
    reopen for a tab only."""
    _rescue_check_setup(monkeypatch, tmp_path, [{"pid": 42}, {"pid": 43}])
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    class _FakeTab:
        def available(self):
            return True

    monkeypatch.setattr(cli, "_tab_spawner", lambda config, **k: (_FakeTab(), True))
    restarts = []

    def fake_reopen(*a, **k):
        restarts.append(k.get("restart", "not passed"))
        return SimpleNamespace(ok=True, degraded=False, message=f"already running as crr-{a[7]}")

    monkeypatch.setattr(cli.ops, "reopen", fake_reopen)

    assert cli.main(["rescue-check"]) == 0
    assert restarts == [False, False]
    assert "restarted" not in capsys.readouterr().out


def test_rescue_check_disables_tab_after_first_degraded(tmp_path, monkeypatch, capsys):
    """When the first open_tab fails (degraded), rescue-check must stop
    passing the spawner to remaining sessions — they get the 'attach with:
    tmux ...' fallback instead of N identical spawn failures."""
    _rescue_check_setup(monkeypatch, tmp_path, [{"pid": 42}, {"pid": 43}, {"pid": 44}])
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    class _FakeTab:
        def available(self):
            return True

    monkeypatch.setattr(cli, "_tab_spawner", lambda config, **k: (_FakeTab(), True))

    spawners_seen = []

    def fake_reopen(store, archive, tmux_spawner, controller, flags, boot, probe,
                    pid, now, *, grace, remote_control, tab_spawner, tabs_expected,
                    crr_bin=None, tab_health=None, restart=True):
        spawners_seen.append(tab_spawner)
        return SimpleNamespace(ok=True, degraded=True,
                               message=f"reopened {pid} (no tab)")

    monkeypatch.setattr(cli.ops, "reopen", fake_reopen)

    rc = cli.main(["rescue-check"])
    assert rc == 0
    # First call gets the real spawner; remaining get None after degraded.
    assert spawners_seen[0] is not None
    assert all(s is None for s in spawners_seen[1:])


def test_rescue_check_yes_routes_failure_message_to_stdout(tmp_path, monkeypatch, capsys):
    """All three shims invoke `crr rescue-check 2>/dev/null`, so anything
    written to stderr from this consent path is thrown away — a user who
    just typed 'y' would never see a reopen failure. Both success and
    failure messages from the post-consent loop must land on stdout."""
    _rescue_check_setup(monkeypatch, tmp_path, [{"pid": 42}, {"pid": 43}])
    (tmp_path / "config.toml").write_text("rescue_auto_open = false\n", encoding="utf-8")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    class _FakeTab:
        def available(self):
            return True

    monkeypatch.setattr(cli, "_tab_spawner", lambda config, **k: (_FakeTab(), True))
    monkeypatch.setattr(cli.select, "select", lambda r, w, x, timeout: (r, [], []))
    monkeypatch.setattr(sys.stdin, "readline", lambda: "y\n")

    def fake_reopen(store, archive, tmux_spawner, controller, flags, boot, probe,
                    pid, now, *, grace, remote_control, tab_spawner, tabs_expected,
                    crr_bin=None, tab_health=None, restart=True):
        if pid == 42:
            return SimpleNamespace(ok=True, degraded=False, message=f"crr: #{pid} de-tmuxed")
        return SimpleNamespace(ok=False, degraded=False, message=f"crr: #{pid} de-tmux failed")

    monkeypatch.setattr(cli.ops, "reopen", fake_reopen)

    rc = cli.main(["rescue-check"])
    out, err = capsys.readouterr()
    assert rc == 0
    assert "#42 de-tmuxed" in out
    assert "#43 de-tmux failed" in out
    assert err == ""


def test_rescue_check_enter_defaults_to_yes(tmp_path, monkeypatch, capsys):
    # The decided-and-recorded half of the yes/no split: a typed EMPTY
    # line (just pressing Enter) is yes -- distinct from a TIMEOUT, which
    # is always "not now" (see test_rescue_check_timeout_declines). An
    # implementation that only accepts a literal "y" would pass every
    # other test here but fail this one.
    _rescue_check_setup(monkeypatch, tmp_path, [{"pid": 42}])
    (tmp_path / "config.toml").write_text("rescue_auto_open = false\n", encoding="utf-8")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    class _FakeTab:
        def available(self):
            return True

    monkeypatch.setattr(cli, "_tab_spawner", lambda config, **k: (_FakeTab(), True))
    monkeypatch.setattr(cli.select, "select", lambda r, w, x, timeout: (r, [], []))
    monkeypatch.setattr(sys.stdin, "readline", lambda: "\n")  # Enter, no text

    calls = []

    def fake_reopen(store, archive, tmux_spawner, controller, flags, boot, probe,
                    pid, now, *, grace, remote_control, tab_spawner, tabs_expected,
                    crr_bin=None, tab_health=None, restart=True):
        calls.append(pid)
        return SimpleNamespace(ok=True, degraded=False, message=f"crr: #{pid} de-tmuxed")

    monkeypatch.setattr(cli.ops, "reopen", fake_reopen)

    rc = cli.main(["rescue-check"])
    assert rc == 0
    assert calls == [42]
    assert cli.rescue.already_prompted(tmp_path, "current-boot") is True


def test_rescue_check_eof_declines(tmp_path, monkeypatch, capsys):
    # stdin closed mid-read (readline returns "") is a decline, same as a
    # timeout -- not an accident of "" also meaning Enter, since a real
    # EOF never reaches the strip()/lower() step that "\n" does.
    _rescue_check_setup(monkeypatch, tmp_path, [{"pid": 42}])
    (tmp_path / "config.toml").write_text("rescue_auto_open = false\n", encoding="utf-8")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    class _FakeTab:
        def available(self):
            return True

    monkeypatch.setattr(cli, "_tab_spawner", lambda config, **k: (_FakeTab(), True))
    monkeypatch.setattr(cli.select, "select", lambda r, w, x, timeout: (r, [], []))
    monkeypatch.setattr(sys.stdin, "readline", lambda: "")  # EOF

    calls = []
    monkeypatch.setattr(cli.ops, "reopen", lambda *a, **k: calls.append(1))

    rc = cli.main(["rescue-check"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "not now" in out
    assert calls == []
    assert cli.rescue.already_prompted(tmp_path, "current-boot") is True


def test_rescue_check_timeout_declines(tmp_path, monkeypatch, capsys):
    _rescue_check_setup(monkeypatch, tmp_path, [{"pid": 42}])
    (tmp_path / "config.toml").write_text("rescue_auto_open = false\n", encoding="utf-8")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    class _FakeTab:
        def available(self):
            return True

    monkeypatch.setattr(cli, "_tab_spawner", lambda config, **k: (_FakeTab(), True))
    monkeypatch.setattr(cli.select, "select", lambda r, w, x, timeout: ([], [], []))

    calls = []
    monkeypatch.setattr(cli.ops, "reopen", lambda *a, **k: calls.append(1))

    rc = cli.main(["rescue-check"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "not now" in out
    assert "'crr rescued' lists them" in out
    assert calls == []
    assert cli.rescue.already_prompted(tmp_path, "current-boot") is True


def test_rescue_check_keyboard_interrupt_declines(tmp_path, monkeypatch, capsys):
    # Ctrl-C while waiting at the [Y/n] prompt must behave like a timeout
    # (decline), not propagate — a shim hook that lets a KeyboardInterrupt
    # escape breaks the "never break the shell" guarantee. The marker was
    # already written by claim_prompt BEFORE this prompt was printed (the
    # winner claims before prompting), so the once-per-boot invariant holds
    # even though the interrupt unwinds past the detmux/decline branch.
    _rescue_check_setup(monkeypatch, tmp_path, [{"pid": 42}])
    (tmp_path / "config.toml").write_text("rescue_auto_open = false\n", encoding="utf-8")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    class _FakeTab:
        def available(self):
            return True

    monkeypatch.setattr(cli, "_tab_spawner", lambda config, **k: (_FakeTab(), True))

    def _raise_keyboard_interrupt(*a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli.select, "select", _raise_keyboard_interrupt)

    calls = []
    monkeypatch.setattr(cli.ops, "reopen", lambda *a, **k: calls.append(1))

    rc = cli.main(["rescue-check"])  # must not raise
    out = capsys.readouterr().out
    assert rc == 0
    assert "not now" in out
    assert "'crr rescued' lists them" in out
    assert calls == []
    assert cli.rescue.already_prompted(tmp_path, "current-boot") is True


def test_rescue_check_loser_of_race_is_silent(tmp_path, monkeypatch, capsys):
    """Task-3 review's two-shell race: this shell loses the atomic claim
    (a concurrent shell already claimed this boot's prompt) — it must
    print nothing and never call detmux, matching the marker-exists case
    but reached via claim_prompt returning False rather than a pre-check."""
    _rescue_check_setup(monkeypatch, tmp_path, [{"pid": 42}])
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(cli.rescue, "claim_prompt", lambda *a, **k: False)

    calls = []
    monkeypatch.setattr(cli.ops, "reopen", lambda *a, **k: calls.append(1))

    rc = cli.main(["rescue-check"])
    out, err = capsys.readouterr()
    assert rc == 0
    assert out == "" and err == ""
    assert calls == []


def test_rescue_check_claims_before_prompt_survives_prompt_crash(tmp_path, monkeypatch, capsys):
    """Winner claims BEFORE printing/waiting on the [Y/n] prompt: pin this
    ordering by blowing up the prompt machinery (select.select) AFTER a
    successful claim — the marker must still be durable (no re-arming the
    prompt for the next shell) and the blanket exception guard in
    _cmd_rescue_check must still return rc 0."""
    _rescue_check_setup(monkeypatch, tmp_path, [{"pid": 42}])
    (tmp_path / "config.toml").write_text("rescue_auto_open = false\n", encoding="utf-8")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    class _FakeTab:
        def available(self):
            return True

    monkeypatch.setattr(cli, "_tab_spawner", lambda config, **k: (_FakeTab(), True))

    def _boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(cli.select, "select", _boom)

    rc = cli.main(["rescue-check"])
    assert rc == 0
    assert cli.rescue.already_prompted(tmp_path, "current-boot") is True


def test_rescue_check_auto_open_headless_skips_prompt(tmp_path, monkeypatch, capsys):
    """rescue_auto_open=true on the headless path: tmux-link fires without
    prompting.  select.select must never be called."""
    _rescue_check_setup(monkeypatch, tmp_path, [
        {"pid": 42, "tmux_session": "crr-a", "cwd": "/home/u/alpha"},
    ])
    # No config.toml — rescue_auto_open defaults to True
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(cli, "_tab_spawner", lambda config, **k: (None, False))  # headless
    monkeypatch.setenv("TMUX", "sock,1,0")  # inside tmux
    monkeypatch.setattr(cli.select, "select",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("select.select must not be called when auto_open is true")))

    ran = []
    monkeypatch.setattr(cli, "_run_commands", lambda cmds, label: ran.extend(cmds) or True)
    monkeypatch.setattr(cli, "_exec", lambda *a: (_ for _ in ()).throw(
        AssertionError("must not exec when inside tmux")))

    class _T(_FakeTmuxRescued):
        def current_session_name(self): return "work"
    monkeypatch.setattr(cli.tmux, "RealTmux", lambda *a, **k: _T())

    rc = cli.main(["rescue-check"])
    out = capsys.readouterr().out
    assert rc == 0
    assert ["tmux", "link-window", "-s", "crr-a", "-t", "work"] in ran


def test_rescue_check_headless_in_tmux_links_windows_no_exec(tmp_path, monkeypatch, capsys):
    # Headless (tabs_expected False) + inside tmux + [Y] -> link each restored
    # session into the current tmux session; never exec.
    _rescue_check_setup(monkeypatch, tmp_path, [
        {"pid": 42, "tmux_session": "crr-a", "cwd": "/home/u/alpha"},
        {"pid": 43, "tmux_session": "crr-b", "cwd": "/home/u/beta"},
    ])
    (tmp_path / "config.toml").write_text("rescue_auto_open = false\n", encoding="utf-8")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(cli, "_tab_spawner", lambda config, **k: (None, False))  # headless
    monkeypatch.setenv("TMUX", "sock,1,0")  # inside tmux
    monkeypatch.setattr(cli.select, "select", lambda r, w, x, timeout: (r, [], []))
    monkeypatch.setattr(sys.stdin, "readline", lambda: "y\n")

    ran = []
    monkeypatch.setattr(cli, "_run_commands", lambda cmds, label: ran.extend(cmds) or True)
    monkeypatch.setattr(cli, "_exec", lambda *a: (_ for _ in ()).throw(
        AssertionError("must not exec when inside tmux")))

    class _T(_FakeTmuxRescued):
        def current_session_name(self): return "work"
    monkeypatch.setattr(cli.tmux, "RealTmux", lambda *a, **k: _T())

    rc = cli.main(["rescue-check"])
    out = capsys.readouterr().out
    assert rc == 0
    assert ["tmux", "link-window", "-s", "crr-a", "-t", "work"] in ran
    assert ["tmux", "link-window", "-s", "crr-b", "-t", "work"] in ran
    assert "Ctrl-b w" in out


def test_rescue_check_headless_not_in_tmux_execs_attach(tmp_path, monkeypatch, capsys):
    # Headless + NOT in tmux + [Y], single restored -> exec `tmux attach`.
    _rescue_check_setup(monkeypatch, tmp_path, [
        {"pid": 42, "tmux_session": "crr-a", "cwd": "/home/u/alpha"},
    ])
    (tmp_path / "config.toml").write_text("rescue_auto_open = false\n", encoding="utf-8")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(cli, "_tab_spawner", lambda config, **k: (None, False))
    monkeypatch.delenv("TMUX", raising=False)  # not in tmux
    monkeypatch.setattr(cli.select, "select", lambda r, w, x, timeout: (r, [], []))
    monkeypatch.setattr(sys.stdin, "readline", lambda: "y\n")
    monkeypatch.setattr(cli.tmux, "RealTmux", _FakeTmuxRescued)

    execed = []
    monkeypatch.setattr(cli, "_exec", lambda file, argv: execed.append((file, argv)))

    rc = cli.main(["rescue-check"])
    assert rc == 0
    assert execed == [("tmux", ["tmux", "attach", "-t", "crr-a"])]


def test_rescue_check_headless_decline_does_nothing(tmp_path, monkeypatch, capsys):
    _rescue_check_setup(monkeypatch, tmp_path, [
        {"pid": 42, "tmux_session": "crr-a", "cwd": "/home/u/alpha"},
    ])
    (tmp_path / "config.toml").write_text("rescue_auto_open = false\n", encoding="utf-8")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(cli, "_tab_spawner", lambda config, **k: (None, False))
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setattr(cli.select, "select", lambda r, w, x, timeout: (r, [], []))
    monkeypatch.setattr(sys.stdin, "readline", lambda: "n\n")
    monkeypatch.setattr(cli, "_exec", lambda *a: (_ for _ in ()).throw(
        AssertionError("decline must not exec")))
    monkeypatch.setattr(cli.tmux, "RealTmux", _FakeTmuxRescued)

    rc = cli.main(["rescue-check"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "not now" in out


class _FakeTmuxRevive:
    """Tracks new_detached_session calls; live set grows as sessions are created."""
    def __init__(self, *a, **k):
        self._live = set()
        self.created = []

    def available(self):
        return True

    def list_sessions(self):
        return set(self._live)

    def attached_sessions(self):
        return set()

    def new_detached_session(self, name, cwd, argv):
        self._live.add(name)
        self.created.append((name, cwd, argv))

    def session_pid(self, name):
        return None



class _UnknownTranscripts:
    """Probe stub for tests that exercise revival MECHANICS: 'unknown'
    never gates the pre-flight, so these tests keep their pre-hardening
    behavior. (The pre-flight has its own tests in test_reviver.py; without
    this stub they would read the REAL ~/.claude/projects — a machine-state
    leak that archives the fixture sid as unresumable.)"""

    def probe(self, session_id):
        from crr.core.ports import TranscriptProbe
        return TranscriptProbe(None, None)


def test_rescue_check_revives_archived_sessions_before_scanning(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli.transcript_source, "RealTranscriptSource", _UnknownTranscripts)
    """#100: shell startup must trigger a revive pass so archived sessions
    (superseded-on-register after reboot) get tmux sessions even without
    the watchdog running. The revived entry must then be re-journaled so
    rescued_sessions() finds it and the rescue prompt/reopen fires."""
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.boot_identity, "detect", lambda: _FakeBoot())
    fake_tmux = _FakeTmuxRevive()
    monkeypatch.setattr(cli.tmux, "RealTmux", lambda *a, **k: fake_tmux)
    monkeypatch.setattr(cli.process_probe, "PsProcessProbe",
                        lambda t: type("P", (), {
                            "is_alive": lambda s, pid: False,
                            "has_controlling_tty": lambda s, pid: False,
                            "controlling_ttys": lambda s, pids: set(),
                        })())
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    sid = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
    archive = ArchiveStore(tmp_path)
    entry = new_entry(
        pid=99, cwd="/home/u/proj", host="tmux", shell="zsh",
        boot_id="old-boot-pre-reboot", now="2026-07-23T00:00:00Z",
        claude=_claude_field(sid),
    )
    archive.archive(entry, "superseded-on-register", "2026-07-24T00:00:00Z")

    class _FakeTab:
        def available(self):
            return True

    monkeypatch.setattr(cli, "_tab_spawner", lambda config, **k: (_FakeTab(), True))

    reopen_calls = []

    def fake_reopen(store, archive, tmux_spawner, controller, flags, boot, probe,
                    pid, now, *, grace, remote_control, tab_spawner, tabs_expected,
                    crr_bin=None, tab_health=None, restart=True):
        reopen_calls.append(pid)
        return SimpleNamespace(ok=True, degraded=False, message=f"reopened {pid}")

    monkeypatch.setattr(cli.ops, "reopen", fake_reopen)
    monkeypatch.setattr(cli.process_probe, "PsProcessController",
                        lambda t: type("C", (), {"resume_session_ids": lambda s: set()})())

    rc = cli.main(["rescue-check"])
    out = capsys.readouterr().out
    assert rc == 0
    assert fake_tmux.created, "archived session was not revived at shell startup"
    assert sid in fake_tmux.created[0][0]
    assert reopen_calls == [99], "revived archive entry must be offered via reopen"
    assert "reopened 99" in out


class _FakeTmuxReviveWithPane(_FakeTmuxRevive):
    """Like the real adapter once a session is up: the pane pid is known."""

    def session_pid(self, name):
        return 7000 if name in self._live else None


def test_reboot_pid_reuse_without_the_watchdog_ends_visible_everywhere(
        tmp_path, monkeypatch, capsys):
    """#100 and #101 as one chain, driven through the real commands and with
    NO `crr revive` (the watchdog) anywhere in it:

    1. before the reboot a conversation is journaled on pid 4242;
    2. after it, a new shell comes up on the SAME pid and registers, which
       archives the old entry as superseded-on-register;
    3. that shell's startup `crr rescue-check` is the only thing that runs.

    The conversation must come back in tmux, get a journal entry of its own
    (beside the new shell's, not over it), leave the archive, and be offered —
    which is what puts it on the dashboard and in `crr rescued`."""
    monkeypatch.setattr(cli.transcript_source, "RealTranscriptSource", _UnknownTranscripts)
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.boot_identity, "detect", lambda: _FakeBoot())
    fake_tmux = _FakeTmuxReviveWithPane()
    monkeypatch.setattr(cli.tmux, "RealTmux", lambda *a, **k: fake_tmux)
    monkeypatch.setattr(cli.process_probe, "PsProcessProbe",
                        lambda t: type("P", (), {
                            "is_alive": lambda s, pid: pid == 4242,
                            "has_controlling_tty": lambda s, pid: pid == 4242,
                            "controlling_ttys": lambda s, pids: {4242} & set(pids),
                            "claude_pids": lambda s, pids: {},
                        })())
    monkeypatch.setattr(cli.process_probe, "PsProcessController",
                        lambda t: type("C", (), {
                            "resume_session_ids": lambda s: set(),
                            "running_sessions": lambda s: RunningSessions(frozenset(), frozenset()),
                        })())
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    sid = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    store.write(new_entry(
        pid=4242, cwd="/home/u/proj", host="tab", shell="zsh",
        boot_id="pre-reboot-boot", now="2026-07-23T00:00:00Z",
        claude=_claude_field(sid),
    ))

    # 2. The new shell registers on the reused pid.
    assert cli.main(["register", "--pid", "4242", "--cwd", "/home/u/other",
                     "--shell", "zsh", "--host", "tab"]) == 0
    assert archive.read(sid)["reason"] == "superseded-on-register"
    assert store.read(4242)["claude"] is None

    # 3. Its startup check — no watchdog has run, and none will.
    class _FakeTab:
        def available(self):
            return True

    monkeypatch.setattr(cli, "_tab_spawner", lambda config, **k: (_FakeTab(), True))
    reopen_calls = []

    def fake_reopen(store, archive, tmux_spawner, controller, flags, boot, probe,
                    pid, now, *, grace, remote_control, tab_spawner, tabs_expected,
                    crr_bin=None, tab_health=None, restart=True):
        reopen_calls.append(pid)
        return SimpleNamespace(ok=True, degraded=False, message=f"reopened {pid}")

    monkeypatch.setattr(cli.ops, "reopen", fake_reopen)
    assert cli.main(["rescue-check"]) == 0
    capsys.readouterr()

    name = f"crr-{sid}"
    assert [c[0] for c in fake_tmux.created] == [name]  # revived, once
    revived = store.read(7000)  # journaled on its own live pane pid
    assert revived["claude"]["session_id"] == sid
    assert revived["tmux_session"] == name
    assert revived["boot_id"] == "current-boot"
    assert revived["cwd"] == "/home/u/proj"
    fresh = store.read(4242)  # the shell that reused the pid is untouched
    assert fresh["claude"] is None and fresh["cwd"] == "/home/u/other"
    with pytest.raises(KeyError):
        archive.read(sid)  # one home, not two
    assert reopen_calls == [7000]  # the rescue prompt offered it

    # `crr rescued` lists it (same journal scan the dashboard reads) ...
    assert cli.main(["rescued"]) == 0
    assert f"#7000 · {sid[:8]} /home/u/proj → {name}" in capsys.readouterr().out
    # ... and so does the status payload the dashboard is built from.
    monkeypatch.setattr(cli, "_live_tmux_sessions", lambda config: {name})
    monkeypatch.setattr(cli, "_attached_tmux_sessions", lambda config: set())
    _no_tail_facts(monkeypatch)
    assert cli.main(["status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    contracts.validate_sessions_payload(payload)
    cards = {c["pid"]: c for c in payload["sessions"]}
    assert cards[7000]["sid8"] == sid[:8]


def test_rescue_check_fires_after_deregister_clears_markers(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli.transcript_source, "RealTranscriptSource", _UnknownTranscripts)
    """End-to-end: a claude-bearing shell exits (deregister), clearing rescue
    markers. The next shell startup (rescue-check) re-scans, revives the
    archived session, and offers it to the user. This is the chain that was
    broken before the fix: deregister archived the entry but left markers
    intact, so the next rescue-check short-circuited at already_prompted."""
    from crr.core import rescue

    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.boot_identity, "detect", lambda: _FakeBoot())

    # 1. Seed a claude-bearing journal entry and mark "already prompted".
    store = JournalStore(tmp_path)
    sid = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
    _seed(store, 4242)
    entry = store.read(4242)
    entry["claude"] = _claude_field(sid)
    store.write(entry)
    rescue.claim_prompt(tmp_path, "current-boot")
    rescue.mark_revived(tmp_path, "current-boot")

    # 2. Shell exits — deregister archives + clears markers.
    assert cli.main(["deregister", "--pid", "4242"]) == 0
    assert not rescue.already_prompted(tmp_path, "current-boot")

    # 3. Next shell starts — rescue-check should revive + offer the session.
    fake_tmux = _FakeTmuxRevive()
    monkeypatch.setattr(cli.tmux, "RealTmux", lambda *a, **k: fake_tmux)
    monkeypatch.setattr(cli.process_probe, "PsProcessProbe",
                        lambda t: type("P", (), {
                            "is_alive": lambda s, pid: False,
                            "has_controlling_tty": lambda s, pid: False,
                            "controlling_ttys": lambda s, pids: set(),
                        })())
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    class _FakeTab:
        def available(self):
            return True

    monkeypatch.setattr(cli, "_tab_spawner", lambda config, **k: (_FakeTab(), True))
    monkeypatch.setattr(cli.process_probe, "PsProcessController",
                        lambda t: type("C", (), {"resume_session_ids": lambda s: set()})())

    reopen_calls = []

    def fake_reopen(store, archive, tmux_spawner, controller, flags, boot, probe,
                    pid, now, *, grace, remote_control, tab_spawner, tabs_expected,
                    crr_bin=None, tab_health=None, restart=True):
        reopen_calls.append(pid)
        return SimpleNamespace(ok=True, degraded=False, message=f"reopened {pid}")

    monkeypatch.setattr(cli.ops, "reopen", fake_reopen)

    rc = cli.main(["rescue-check"])
    out = capsys.readouterr().out
    assert rc == 0
    assert fake_tmux.created, "archived session was not revived"
    assert reopen_calls, "rescue prompt must fire after deregister clears markers"
    assert "reopened" in out


def test_rescue_check_revive_pass_runs_at_most_once_per_boot(tmp_path, monkeypatch, capsys):
    """The revive pass must run once per boot, not every shell start.
    Without a dedicated marker, archive-only entries (no journal rescued
    sessions) never trigger claim_prompt, so subsequent shells re-sweep."""
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.boot_identity, "detect", lambda: _FakeBoot())
    fake_tmux = _FakeTmuxRevive()
    monkeypatch.setattr(cli.tmux, "RealTmux", lambda *a, **k: fake_tmux)
    monkeypatch.setattr(cli.process_probe, "PsProcessProbe",
                        lambda t: type("P", (), {
                            "is_alive": lambda s, pid: False,
                            "has_controlling_tty": lambda s, pid: False,
                            "controlling_ttys": lambda s, pids: set(),
                        })())
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    sid = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
    archive = ArchiveStore(tmp_path)
    entry = new_entry(
        pid=99, cwd="/home/u/proj", host="tmux", shell="zsh",
        boot_id="old-boot-pre-reboot", now="2026-07-23T00:00:00Z",
        claude=_claude_field(sid),
    )
    archive.archive(entry, "superseded-on-register", "2026-07-24T00:00:00Z")

    # Stub the os.execvp seam. This test drives the real rescue-check reopen
    # path twice; on a runner where that path reaches _exec, an unstubbed
    # seam replaces the pytest process itself (silent hard-kill, no traceback)
    # rather than failing. Every sibling rescue-check test stubs it likewise.
    monkeypatch.setattr(cli, "_exec", lambda *a, **k: None)

    revive_calls = []
    orig = cli.reviver.revive_crashed

    def spy(*a, **kw):
        revive_calls.append(1)
        return orig(*a, **kw)

    monkeypatch.setattr(cli.reviver, "revive_crashed", spy)

    cli.main(["rescue-check"])
    assert len(revive_calls) == 1, "first rescue-check must run the revive pass"

    cli.main(["rescue-check"])
    assert len(revive_calls) == 1, "second rescue-check must NOT re-run the revive pass"


def test_rescue_check_revive_pass_knows_what_is_already_running(tmp_path, monkeypatch, capsys):
    # (#153) rescue-check runs the same sweep as the watchdog, on the first
    # shell after a boot, so it needs the same protection.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.boot_identity, "detect", lambda: _FakeBoot())
    monkeypatch.setattr(cli.tmux, "RealTmux", lambda *a, **k: _FakeTmuxRevive())
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(cli, "_exec", lambda *a, **k: None)
    monkeypatch.setattr(cli.process_probe.PsProcessController, "resume_session_ids",
                        lambda self: {"a-running-sid"})
    seen = {}

    def spy(*a, **kw):
        seen["running_sids"] = kw.get("running_sids")
        seen["exits"] = kw.get("exits")
        return cli.reviver.RevivalOutcome([], [], [])

    monkeypatch.setattr(cli.reviver, "revive_crashed", spy)
    cli.main(["rescue-check"])
    assert seen["running_sids"] == {"a-running-sid"}
    assert isinstance(seen["exits"].sources[0], cli.transcript_source.RealExitLog)  # (#167)
    assert isinstance(seen["exits"].sources[1], cli.session_end.SessionEndStore)    # (#170)


def test_exec_seam_is_forbidden_unless_a_test_stubs_it():
    """The conftest autouse guard defaults cli._exec to a raise, so a test that
    reaches the exec seam without stubbing fails loudly instead of replacing
    the pytest process. Regression guard for the Ubuntu-CI hard-kill; this test
    deliberately does NOT stub _exec, to assert the default is protective."""
    with pytest.raises(RuntimeError, match="os.execvp"):
        cli._exec("echo", ["echo", "hi"])


def test_repair_check_prints_relaunch_kind_and_sid(tmp_path, monkeypatch, capsys):
    from crr.core.flags import FlagStore
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    FlagStore(tmp_path).arm_relaunch(4242, "sid-xyz", boot_id="b")
    rc = cli.main(["repair-check", "--pid", "4242"])
    assert rc == 0
    assert capsys.readouterr().out.strip() == "relaunch sid-xyz"


def test_repair_check_prints_close_kind(tmp_path, monkeypatch, capsys):
    from crr.core.flags import FlagStore
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    FlagStore(tmp_path).arm_close(4242, boot_id="b")
    rc = cli.main(["repair-check", "--pid", "4242"])
    assert rc == 0
    assert capsys.readouterr().out.strip() == "close"


def test_repair_check_absent_prints_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    rc = cli.main(["repair-check", "--pid", "4242"])
    assert rc == 0
    assert capsys.readouterr().out.strip() == ""


def test_repair_check_clear_unlinks_the_flag(tmp_path, monkeypatch, capsys):
    from crr.core.flags import FlagStore
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    flags = FlagStore(tmp_path)
    flags.arm_close(4242, boot_id="b")
    rc = cli.main(["repair-check", "--pid", "4242", "--clear"])
    assert rc == 0
    assert flags.read(4242) is None


@pytest.mark.skipif(
    platform.system() not in ("Linux", "Darwin") or shutil.which("tmux") is None,
    reason="needs Linux boot adapter + tmux",
)
def test_revive_spawns_tmux_for_crashed_claude_session(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.transcript_source, "RealTranscriptSource", _UnknownTranscripts)
    # Fake claude that stays alive, so the revived session persists.
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "claude"
    fake.write_text("#!/usr/bin/env bash\nexec sleep 300\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ.get('PATH', '')}")
    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path))
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    # macOS CI skips this only for want of tmux; any Mac with tmux would
    # otherwise reach the real Terminal.app probe (#133).
    _headless_tabs(monkeypatch)

    store = JournalStore(tmp_path)
    sid = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
    # A different boot_id => classifier crashed; claude set => resumable.
    store.write(new_entry(
        pid=4242, cwd=str(tmp_path), host="tmux", shell="zsh",
        boot_id="00000000-0000-4000-8000-000000000000", now="2026-07-24T00:00:00Z",
        claude={"session_id": sid, "sid_source": "injected", "started": "2026-07-24T00:00:00Z",
                "skip_permissions": False},
    ))
    try:
        rc = cli.main(["revive"])
        assert rc == 0
        # [#58] The entry is re-keyed onto the pid actually running in the
        # pane — the revived claude never runs the shim, so this is the only
        # way the live conversation gets a card at all. The seeded shell pid
        # is gone precisely because the conversation moved off it.
        with pytest.raises(KeyError):
            store.read(4242)
        entry = next(e for e in store.scan().entries
                     if (e.get("claude") or {}).get("session_id") == sid)
        assert entry["pid"] != 4242
        assert entry["tmux_session"] == f"crr-{sid}"
        assert entry["revive_strikes"] == 1
        sessions = subprocess.run(
            ["tmux", "list-sessions", "-F", "#{session_name}"],
            capture_output=True, text=True,
        ).stdout
        assert f"crr-{sid}" in sessions
    finally:
        subprocess.run(["tmux", "kill-server"], capture_output=True)


def test_shim_output_carries_a_version_stamp(capsys):
    """[audit P7] generated shims stamp the crr + config-defaults versions."""
    assert cli.main(["shim", "bash", "--crr-bin", "/x/crr"]) == 0
    out = capsys.readouterr().out
    assert "generated by crr " in out and "config-defaults v" in out
    assert "@CRR_VERSION@" not in out and "@CRR_DEFAULTS_V@" not in out


# --- recall (F1 — print-only transcript search) ---------------------------


def _write_recall_transcript(home, cwd, sid, records):
    d = home / ".claude" / "projects" / cwd.replace("/", "-")
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{sid}.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return p


def _user_rec(text, **extra):
    r = {"type": "user", "message": {"role": "user", "content": text}}
    r.update(extra)
    return r


def _assistant_rec(text, model=None):
    msg = {"role": "assistant", "content": text}
    if model is not None:
        msg["model"] = model
    return {"type": "assistant", "message": msg}


_RECALL_SID = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"


def test_recall_pid_resolves_sid_and_prints_matches(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    set_home(monkeypatch, str(tmp_path / "home"))
    store = JournalStore(tmp_path / "state")
    _seed(store, 4242, cwd="/home/u/proj")
    entry = store.read(4242)
    entry["claude"] = _claude_field(_RECALL_SID)
    store.write(entry)
    _write_recall_transcript(tmp_path / "home", "/home/u/proj", _RECALL_SID, [
        _user_rec("what did we decide about the fox migration?", timestamp="2026-01-01T00:00:00Z"),
        _assistant_rec("we agreed to ship the fox migration Friday"),
    ])
    rc = cli.main(["recall", "--pid", "4242", "fox"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "fox migration" in out
    assert "fox migration Friday" in out


def test_recall_sid_used_directly(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    set_home(monkeypatch, str(tmp_path / "home"))
    _write_recall_transcript(tmp_path / "home", "/home/u/proj", _RECALL_SID, [
        _user_rec("a fox prompt"),
    ])
    rc = cli.main(["recall", "--sid", _RECALL_SID, "fox"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "a fox prompt" in out


def test_recall_no_matches_prints_clean_message(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    set_home(monkeypatch, str(tmp_path / "home"))
    _write_recall_transcript(tmp_path / "home", "/home/u/proj", _RECALL_SID, [
        _user_rec("hello there"),
    ])
    rc = cli.main(["recall", "--sid", _RECALL_SID, "nonexistent"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "no matches for 'nonexistent'" in out


def test_recall_dash_n_caps_the_printed_matches(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    set_home(monkeypatch, str(tmp_path / "home"))
    records = [
        _user_rec(f"fox message {i}", timestamp=f"2026-01-0{i}T00:00:00Z")
        for i in range(1, 6)  # 5 matches
    ]
    _write_recall_transcript(tmp_path / "home", "/home/u/proj", _RECALL_SID, records)
    rc = cli.main(["recall", "--sid", _RECALL_SID, "-n", "2", "fox"])
    out = capsys.readouterr().out
    assert rc == 0
    lines = [ln for ln in out.splitlines() if ln.strip()]
    assert len(lines) == 2
    # most-recent-first: message 5 then message 4
    assert "fox message 5" in lines[0]
    assert "fox message 4" in lines[1]


def test_recall_all_searches_every_transcript_in_the_cwd(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    set_home(monkeypatch, str(tmp_path / "home"))
    sid_a = "aaaaaaaa-1111-4111-8111-111111111111"
    sid_b = "bbbbbbbb-2222-4222-8222-222222222222"
    _write_recall_transcript(tmp_path / "home", "/home/u/proj", sid_a, [
        _user_rec("fox in session A", timestamp="2026-01-01T00:00:00Z"),
    ])
    _write_recall_transcript(tmp_path / "home", "/home/u/proj", sid_b, [
        _user_rec("fox in session B", timestamp="2026-01-02T00:00:00Z"),
    ])
    rc = cli.main(["recall", "--all", "--cwd", "/home/u/proj", "fox"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "fox in session A" in out
    assert "fox in session B" in out


def test_recall_all_derives_cwd_from_pid_entry(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    set_home(monkeypatch, str(tmp_path / "home"))
    store = JournalStore(tmp_path / "state")
    _seed(store, 4242, cwd="/home/u/proj")  # no claude session on this pid
    _write_recall_transcript(tmp_path / "home", "/home/u/proj", _RECALL_SID, [
        _user_rec("fox from derived cwd"),
    ])
    rc = cli.main(["recall", "--pid", "4242", "--all", "fox"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "fox from derived cwd" in out


def test_recall_requires_pid_sid_or_all(capsys):
    rc = cli.main(["recall", "fox"])
    assert rc == 2
    assert "specify --pid, --sid, or --all" in capsys.readouterr().err


def test_recall_rejects_both_pid_and_sid(capsys):
    rc = cli.main(["recall", "--pid", "1", "--sid", _RECALL_SID, "fox"])
    assert rc == 2
    assert "only one of --pid / --sid" in capsys.readouterr().err


def test_recall_rejects_sid_combined_with_all(capsys):
    # --sid names one transcript; --all means "every transcript in the cwd".
    # Combined, --sid was previously silently ignored and the scope quietly
    # widened to --all — reject instead of widening scope behind the user's
    # back.
    rc = cli.main(["recall", "--sid", _RECALL_SID, "--all", "--cwd", "/home/u/proj", "fox"])
    assert rc == 2
    assert "--sid" in capsys.readouterr().err


def test_recall_unknown_pid_errors(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    rc = cli.main(["recall", "--pid", "9999", "fox"])
    assert rc == 2
    assert "no journal entry for pid 9999" in capsys.readouterr().err


def test_recall_pid_without_claude_session_errors(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    store = JournalStore(tmp_path / "state")
    _seed(store, 4242, cwd="/home/u/proj")  # claude is None
    rc = cli.main(["recall", "--pid", "4242", "fox"])
    assert rc == 2
    assert "no claude session" in capsys.readouterr().err


def test_recall_all_without_cwd_or_pid_errors(capsys):
    rc = cli.main(["recall", "--all", "fox"])
    assert rc == 2
    assert "--all needs --cwd or --pid" in capsys.readouterr().err


def test_recall_rejects_an_empty_query(capsys):
    # An empty (or whitespace-only) query would match every real turn in
    # the transcript ("" is a substring of everything) — reject it with a
    # clear error instead of silently widening the search to "everything".
    rc = cli.main(["recall", "--sid", _RECALL_SID, ""])
    assert rc == 2
    assert "query" in capsys.readouterr().err


def test_recall_rejects_a_whitespace_only_query(capsys):
    rc = cli.main(["recall", "--sid", _RECALL_SID, "   "])
    assert rc == 2
    assert "query" in capsys.readouterr().err


def test_recall_rejects_a_junk_sid(tmp_path, monkeypatch, capsys):
    # Mirrors claude-launch's guard on a user-typed --session-id: an
    # arbitrary string must not reach find_transcript's glob unvalidated.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    rc = cli.main(["recall", "--sid", "../../etc/passwd", "fox"])
    assert rc == 2
    assert "not a valid session id" in capsys.readouterr().err


def test_recall_never_re_injects_only_prints(tmp_path, monkeypatch, capsys):
    # Retrieval-only: crr recall must never touch the journal or spawn
    # anything — it's a read of the transcript on disk, nothing else.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    set_home(monkeypatch, str(tmp_path / "home"))
    store = JournalStore(tmp_path / "state")
    _seed(store, 4242, cwd="/home/u/proj")
    entry = store.read(4242)
    entry["claude"] = _claude_field(_RECALL_SID)
    store.write(entry)
    before = store.read(4242)
    _write_recall_transcript(tmp_path / "home", "/home/u/proj", _RECALL_SID, [
        _user_rec("a fox prompt"),
    ])
    cli.main(["recall", "--pid", "4242", "fox"])
    assert store.read(4242) == before


# --- adopt --takeover (safe adoption of a still-live session) --------------

_TAKEOVER_SID = "7b2c3d4e-5f6a-4b7c-8d9e-0f1a2b3c4d5e"


class _FakeResumeController:
    """Records find_resume_process/terminate_group calls into a SHARED
    ``calls`` list (with _FakeTakeoverFlags below) so cross-object call
    ORDER can be asserted, not just each object's own call count.

    ``proc`` is either a single ResumeProcess/None (returned on every call —
    the common case) or a LIST, which is call-scripted: each call pops the
    next value until one remains, then that last value repeats forever
    (same repeat-last-value convention as the module-level ``_scripted``
    helper) — lets a test give ``find_resume_process`` a different answer
    on the top-of-function resolve vs. the under-lock re-resolve.
    """

    def __init__(self, proc, calls, raise_on_terminate=None):
        self._proc = proc
        self._calls = calls
        self._raise = raise_on_terminate

    def find_resume_process(self, session_id):
        self._calls.append(("find_resume_process", session_id))
        if isinstance(self._proc, list):
            return self._proc.pop(0) if len(self._proc) > 1 else self._proc[0]
        return self._proc

    def running_sessions(self):
        # Asked only when nothing was found, to word the refusal (#160).
        return RunningSessions(frozenset(), frozenset())

    def terminate_group(self, pgid, grace_seconds):
        self._calls.append(("terminate_group", pgid, grace_seconds))
        if self._raise is not None:
            raise self._raise


class _FakeTakeoverFlags:
    def __init__(self, calls):
        self._calls = calls
        self.armed: set[int] = set()

    def arm_close(self, pid, *, boot_id):
        self._calls.append(("arm_close", pid))
        self.armed.add(pid)

    def clear(self, pid):
        self._calls.append(("clear", pid))
        self.armed.discard(pid)


class _RecordingStore(JournalStore):
    """A JournalStore that appends a marker to the shared ``calls`` list on
    every write — lets a test see exactly where, relative to arm_close /
    terminate_group, the adoption's journal write lands."""

    def __init__(self, sd, calls):
        super().__init__(sd)
        self._calls = calls

    def write(self, entry):
        claude = entry.get("claude")
        self._calls.append(("store.write", claude["session_id"] if claude else None))
        super().write(entry)


def _scripted(values):
    """A zero/positional-arg callable yielding ``values`` in order, then
    repeating the last value forever (a test scripts exactly the values
    that matter and needn't predict every remaining call)."""
    values = list(values)

    def fn(*_a, **_kw):
        return values.pop(0) if len(values) > 1 else values[0]

    return fn


def _failing_sleep(seconds):
    raise AssertionError(f"unexpected sleep({seconds}) — refuse-fast must not wait")


def test_takeover_happy_path_orders_arm_before_kill_before_adopt(tmp_path, monkeypatch):
    # Two DIFFERENT ResumeProcess tuples: the first is the top-of-function
    # resolve (only confirms a target exists / gates the wait), the second
    # is the under-the-lock re-resolve that the kill must actually use. If
    # the kill ever reused the stale first tuple, this test would see
    # arm_close(50) and terminate_group(100, ...) instead of the fresh
    # ppid/pgid — and "stopped live pid 100" instead of 101.
    set_home(monkeypatch, str(tmp_path / "home"))
    _write_discover_transcript(tmp_path / "home", "/home/u/proj", _TAKEOVER_SID, [
        _discover_user_rec("a prompt", cwd="/home/u/proj"),
    ])
    calls: list = []
    store = _RecordingStore(tmp_path / "state", calls)
    proc1 = ResumeProcess(pid=100, ppid=50, pgid=100)
    proc2 = ResumeProcess(pid=101, ppid=51, pgid=777)
    controller = _FakeResumeController([proc1, proc2], calls)
    flags = _FakeTakeoverFlags(calls)
    config = cfg.Config()
    read_signal = lambda sid: {"mtime": 100.0, "tail_kind": "assistant-end"}
    clock = _scripted([500.0, 1000.0])  # deadline calc, then seconds_idle calc

    ok, msg = cli._takeover(
        store, tmp_path / "state", config, controller, flags, _TAKEOVER_SID,
        max_wait=180.0, read_signal=read_signal, clock=clock, sleep=_failing_sleep, boot_id="test-boot",
    )
    assert ok
    assert msg.startswith("took over ")
    assert _TAKEOVER_SID[:8] in msg
    assert "stopped live pid 101" in msg

    # Both resolves happened (top-of-function, then the under-lock re-resolve).
    assert [c for c in calls if c[0] == "find_resume_process"] == [
        ("find_resume_process", _TAKEOVER_SID),
        ("find_resume_process", _TAKEOVER_SID),
    ]
    # arm_close(ppid) strictly before terminate_group(pgid, grace); the
    # journal write (adoption) strictly after the kill — and both use the
    # SECOND (fresh) tuple, never the first (stale) one.
    kinds = [c[0] for c in calls]
    assert kinds.index("arm_close") < kinds.index("terminate_group")
    assert kinds.index("terminate_group") < kinds.index("store.write")
    assert ("arm_close", 51) in calls
    assert ("arm_close", 50) not in calls
    assert ("terminate_group", 777, config.get("close_grace_seconds")) in calls
    assert not any(c[0] == "terminate_group" and c[1] == 100 for c in calls)

    scan = store.scan()
    matches = [e for e in scan.entries if e.get("claude", {}).get("session_id") == _TAKEOVER_SID]
    assert len(matches) == 1


def test_takeover_success_message_omits_the_competing_session_warning(tmp_path, monkeypatch):
    # Plain adopt warns "if the session is still alive elsewhere, the watchdog
    # will start a SECOND claude --resume" — takeover just STOPPED the live
    # process, so that warning is false here and must be dropped.
    set_home(monkeypatch, str(tmp_path / "home"))
    _write_discover_transcript(tmp_path / "home", "/home/u/proj", _TAKEOVER_SID, [
        _discover_user_rec("a prompt", cwd="/home/u/proj"),
    ])
    calls: list = []
    store = _RecordingStore(tmp_path / "state", calls)
    proc = ResumeProcess(pid=101, ppid=51, pgid=777)
    controller = _FakeResumeController([proc, proc], calls)
    flags = _FakeTakeoverFlags(calls)
    ok, msg = cli._takeover(
        store, tmp_path / "state", cfg.Config(), controller, flags, _TAKEOVER_SID,
        max_wait=180.0, boot_id="test-boot",
        read_signal=lambda sid: {"mtime": 100.0, "tail_kind": "assistant-end"},
        clock=_scripted([500.0, 1000.0]), sleep=_failing_sleep,
    )
    assert ok
    assert "still alive elsewhere" not in msg
    assert "second `claude --resume`" not in msg
    # still an honest adoption message
    assert "adopted" in msg and "recoverable" in msg


def test_plain_adopt_keeps_the_competing_session_warning(tmp_path, monkeypatch):
    # The default path (crr discover --adopt / crr adopt, no takeover) has NOT
    # stopped any live process, so it must keep disclosing the hazard.
    set_home(monkeypatch, str(tmp_path / "home"))
    _write_discover_transcript(tmp_path / "home", "/home/u/proj", _TAKEOVER_SID, [
        _discover_user_rec("a prompt", cwd="/home/u/proj"),
    ])
    store = JournalStore(tmp_path / "state")
    ok, msg = cli._adopt(store, tmp_path / "state", _TAKEOVER_SID)
    assert ok
    assert "still alive elsewhere" in msg


def test_web_takeover_refuses_when_no_live_process(tmp_path, monkeypatch):
    # The dashboard takeover path (max_wait=0.0) still refuses honestly when
    # nothing is running for the sid — no kill, no flag.
    set_home(monkeypatch, str(tmp_path / "home"))
    calls: list = []
    store = JournalStore(tmp_path / "state")
    controller = _FakeResumeController([None], calls)
    flags = _FakeTakeoverFlags(calls)
    ok, msg = cli._web_takeover(
        store, tmp_path / "state", cfg.Config(), controller, flags, _TAKEOVER_SID, boot_id="test-boot",
        read_signal=lambda sid: {"mtime": 0.0, "tail_kind": ""},
        clock=_scripted([0.0]), sleep=_failing_sleep,
    )
    assert not ok
    assert "no live" in msg
    assert not any(c[0] == "terminate_group" for c in calls)


def test_web_takeover_translates_the_mid_turn_refusal_for_the_phone(tmp_path, monkeypatch):
    # max_wait=0.0 makes a busy session refuse with the internal "still
    # actively writing after 0s" — a phone user must see something sane.
    set_home(monkeypatch, str(tmp_path / "home"))
    calls: list = []
    store = JournalStore(tmp_path / "state")
    proc = ResumeProcess(pid=101, ppid=51, pgid=777)
    controller = _FakeResumeController([proc, proc], calls)
    flags = _FakeTakeoverFlags(calls)
    ok, msg = cli._web_takeover(
        store, tmp_path / "state", cfg.Config(), controller, flags, _TAKEOVER_SID, boot_id="test-boot",
        read_signal=lambda sid: {"mtime": 1000.0, "tail_kind": "mid-turn"},
        clock=_scripted([1000.0]), sleep=_failing_sleep,
    )
    assert not ok
    assert "mid-turn" in msg
    assert "0s" not in msg  # the raw "after 0s" wording is gone
    assert not any(c[0] == "terminate_group" for c in calls)


def test_takeover_re_resolves_process_under_lock_before_kill(tmp_path, monkeypatch):
    # find_resume_process returns a valid process on the FIRST call
    # (top-of-function resolve) but None on the SECOND call — the
    # under-lock re-resolve immediately before the kill. This models the
    # live process exiting (and its pid/ppid/pgid being recycled) during
    # the lock-free wait loop. Must refuse honestly using the FRESH (None)
    # result: no kill, no flag armed on the stale first-call tuple.
    set_home(monkeypatch, str(tmp_path / "home"))
    calls: list = []
    store = JournalStore(tmp_path / "state")
    proc1 = ResumeProcess(pid=100, ppid=50, pgid=100)
    controller = _FakeResumeController([proc1, None], calls)
    flags = _FakeTakeoverFlags(calls)
    config = cfg.Config()

    ok, msg = cli._takeover(
        store, tmp_path / "state", config, controller, flags, _TAKEOVER_SID,
        max_wait=180.0, boot_id="test-boot",
        read_signal=lambda sid: {"mtime": 100.0, "tail_kind": "assistant-end"},
        clock=_scripted([500.0, 1000.0]), sleep=_failing_sleep,
    )
    assert not ok
    assert _TAKEOVER_SID[:8] in msg
    assert "exited" in msg
    assert "adopt without --takeover" in msg
    assert not any(c[0] == "terminate_group" for c in calls)
    assert flags.armed == set()
    assert [c for c in calls if c[0] == "find_resume_process"] == [
        ("find_resume_process", _TAKEOVER_SID),
        ("find_resume_process", _TAKEOVER_SID),
    ]


def test_takeover_polls_through_activity_then_takes_over(tmp_path, monkeypatch):
    # Spec bullet "cli wait loop timing": a session that STREAMS (busy) for
    # several polls, then stops at assistant-end, must become ready without
    # ever hitting max_wait — the only path exercising the loop's
    # cross-iteration seconds_idle recompute and sleep(poll) cadence. mtime
    # advances with the clock while busy (seconds_idle stays a small
    # constant, not a huge negative one — a real streaming transcript), then
    # freezes while the clock jumps forward past the idle window.
    set_home(monkeypatch, str(tmp_path / "home"))
    _write_discover_transcript(tmp_path / "home", "/home/u/proj", _TAKEOVER_SID, [
        _discover_user_rec("a prompt", cwd="/home/u/proj"),
    ])
    calls: list = []
    store = _RecordingStore(tmp_path / "state", calls)
    proc = ResumeProcess(pid=100, ppid=50, pgid=100)
    controller = _FakeResumeController(proc, calls)
    flags = _FakeTakeoverFlags(calls)
    config = cfg.Config()
    assert config.get("takeover_idle_seconds") == 20.0  # this test's math assumes it
    sleeps: list = []

    read_signal = _scripted([
        {"mtime": 1001.0, "tail_kind": "mid-turn"},   # busy poll 1
        {"mtime": 1003.0, "tail_kind": "mid-turn"},   # busy poll 2
        {"mtime": 1005.0, "tail_kind": "mid-turn"},   # busy poll 3
        {"mtime": 1005.0, "tail_kind": "assistant-end"},  # writing stopped
    ])
    clock = _scripted([
        1000.0,  # deadline calc
        1002.0, 1002.0,  # poll 1: seconds_idle, then deadline check
        1004.0, 1004.0,  # poll 2: seconds_idle, then deadline check
        1006.0, 1006.0,  # poll 3: seconds_idle, then deadline check
        1030.0,          # poll 4: seconds_idle = 25 >= idle_window(20) -> ready
    ])

    ok, msg = cli._takeover(
        store, tmp_path / "state", config, controller, flags, _TAKEOVER_SID,
        max_wait=100.0, read_signal=read_signal, clock=clock, boot_id="test-boot",
        sleep=lambda s: sleeps.append(s),
    )
    assert ok
    assert msg.startswith("took over ")
    assert "still actively writing" not in msg
    assert len(sleeps) == 3
    assert sleeps == [config.get("takeover_poll_seconds")] * 3
    assert ("terminate_group", 100, config.get("close_grace_seconds")) in calls


def test_takeover_no_live_process_refuses_without_kill_or_flag(tmp_path):
    calls: list = []
    store = JournalStore(tmp_path)
    controller = _FakeResumeController(None, calls)
    flags = _FakeTakeoverFlags(calls)
    config = cfg.Config()

    ok, msg = cli._takeover(
        store, tmp_path, config, controller, flags, _TAKEOVER_SID,
        max_wait=180.0, read_signal=lambda sid: {"mtime": 0.0, "tail_kind": ""}, boot_id="test-boot",
        clock=_scripted([0.0]), sleep=_failing_sleep,
    )
    assert not ok
    assert f"claude --resume {_TAKEOVER_SID}" in msg
    assert "no live" in msg
    assert not any(c[0] == "terminate_group" for c in calls)
    assert flags.armed == set()


def test_takeover_refuses_fast_when_idle_but_parked_mid_turn(tmp_path):
    # First poll is already quiet (seconds_idle >= idle_window) but the
    # tail is NOT a clean boundary -> must refuse IMMEDIATELY, never
    # sleeping out the (very long) max_wait deadline.
    calls: list = []
    store = JournalStore(tmp_path)
    proc = ResumeProcess(pid=100, ppid=50, pgid=100)
    controller = _FakeResumeController(proc, calls)
    flags = _FakeTakeoverFlags(calls)
    config = cfg.Config()

    ok, msg = cli._takeover(
        store, tmp_path, config, controller, flags, _TAKEOVER_SID,
        max_wait=100_000.0, boot_id="test-boot",
        read_signal=lambda sid: {"mtime": 0.0, "tail_kind": "mid-turn"},
        clock=_scripted([1000.0, 1000.0]), sleep=_failing_sleep,
    )
    assert not ok
    assert "idle but parked at mid-turn" in msg
    assert not any(c[0] == "terminate_group" for c in calls)
    assert flags.armed == set()


def test_takeover_times_out_while_still_actively_writing(tmp_path):
    calls: list = []
    store = JournalStore(tmp_path)
    proc = ResumeProcess(pid=100, ppid=50, pgid=100)
    controller = _FakeResumeController(proc, calls)
    flags = _FakeTakeoverFlags(calls)
    config = cfg.Config()
    sleeps: list = []

    # mtime pinned far in the "future" relative to the scripted clock, so
    # seconds_idle is always deeply negative (< idle_window) -> "busy"
    # every iteration, until clock() crosses the max_wait deadline.
    ok, msg = cli._takeover(
        store, tmp_path, config, controller, flags, _TAKEOVER_SID,
        max_wait=5.0, boot_id="test-boot",
        read_signal=lambda sid: {"mtime": 1_000_000.0, "tail_kind": "mid-turn"},
        clock=_scripted([0.0, 1.0, 1.0, 3.0, 3.0, 6.0, 6.0]),
        sleep=lambda s: sleeps.append(s),
    )
    assert not ok
    assert "still actively writing after 5s" in msg
    assert not any(c[0] == "terminate_group" for c in calls)
    assert flags.armed == set()
    assert len(sleeps) == 2  # polled twice before the deadline tripped


def _adopted_placeholder(store, sid=_TAKEOVER_SID):
    entry = cli.discovery.build_adopted_entry(sid, "/home/u/proj", "2026-08-03T00:00:00+00:00",
                                              shell="fish")
    store.write(entry)
    return entry


class _TakeoverBoot:
    def current(self):
        return "current-boot"


class _TakeoverProbe:
    def is_alive(self, pid):
        return True

    def has_controlling_tty(self, pid):
        return True


def _take_over(store, tmp_path, controller, flags, monkeypatch, live_tmux=frozenset()):
    # The real ownership rule, over fake processes and a fake tmux answer.
    monkeypatch.setattr(cli, "_live_tmux_sessions",
                        lambda config: None if live_tmux is None else set(live_tmux))
    config = cfg.Config()
    return cli._takeover(
        store, tmp_path, config, controller, flags, _TAKEOVER_SID,
        max_wait=180.0, boot_id="current-boot",
        owns_process=cli._process_owner_check(config, _TakeoverBoot(), _TakeoverProbe()),
        read_signal=lambda sid: {"mtime": 100.0, "tail_kind": "assistant-end"},
        clock=_scripted([500.0, 1000.0]), sleep=_failing_sleep,
    )


def _tracked_shell(store, boot_id):
    _seed(store, 4242, cwd="/home/u/proj")
    entry = store.read(4242)
    entry["claude"] = _claude_field(_TAKEOVER_SID)
    entry["boot_id"] = boot_id
    store.write(entry)
    return entry


def _running_controller(calls):
    return _FakeResumeController(ResumeProcess(pid=100, ppid=50, pgid=100), calls)


def _killed(calls):
    return any(c[0] == "terminate_group" for c in calls)


def test_takeover_stops_the_live_copy_of_an_adopted_session(tmp_path, monkeypatch):
    # (#158) A crashed entry owns no process, so nothing crr runs is at risk.
    # The session is already journaled, so there's nothing to adopt, and the
    # next sweep revives it.
    calls: list = []
    store = JournalStore(tmp_path)
    entry = _adopted_placeholder(store)

    ok, msg = _take_over(store, tmp_path, _running_controller(calls),
                         _FakeTakeoverFlags(calls), monkeypatch)

    assert ok, msg
    assert _killed(calls)
    assert "adoption failed" not in msg
    assert store.read(entry["pid"])["claude"]["session_id"] == _TAKEOVER_SID


def test_takeover_reaches_a_crashed_session_crr_really_tracked(tmp_path, monkeypatch):
    # A shell that died and left its claude behind hits the same dead end.
    calls: list = []
    store = JournalStore(tmp_path)
    _tracked_shell(store, "an-earlier-boot")

    ok, msg = _take_over(store, tmp_path, _running_controller(calls),
                         _FakeTakeoverFlags(calls), monkeypatch)

    assert ok, msg
    assert _killed(calls)
    assert store.read(4242)["claude"]["session_id"] == _TAKEOVER_SID


def test_takeover_of_a_session_at_the_strike_cap_says_it_will_be_archived(tmp_path, monkeypatch):
    # (#164) "Revives once nothing else is running it" is wrong for an entry
    # sitting at the cap: the next sweep archives it gave-up instead.
    calls: list = []
    store = JournalStore(tmp_path)
    entry = _adopted_placeholder(store)
    entry["revive_strikes"] = cfg.Config().get("zombie_strikes")
    store.write(entry)

    ok, msg = _take_over(store, tmp_path, _running_controller(calls),
                         _FakeTakeoverFlags(calls), monkeypatch)

    assert ok, msg
    assert _killed(calls)
    assert "revives it" not in msg
    assert "gave-up" in msg
    assert "Reopen" in msg


def test_takeover_below_the_strike_cap_still_promises_a_revival(tmp_path, monkeypatch):
    calls: list = []
    store = JournalStore(tmp_path)
    entry = _adopted_placeholder(store)
    entry["revive_strikes"] = cfg.Config().get("zombie_strikes") - 1
    store.write(entry)

    ok, msg = _take_over(store, tmp_path, _running_controller(calls),
                         _FakeTakeoverFlags(calls), monkeypatch)

    assert ok, msg
    assert "revives it" in msg
    assert "gave-up" not in msg


def test_takeover_at_the_cap_after_a_host_death_still_promises_a_revival(tmp_path, monkeypatch):
    # (#138) A revival that died with its host is revived again whatever its
    # strikes say, so the message must not threaten an archive.
    calls: list = []
    store = JournalStore(tmp_path)
    entry = _adopted_placeholder(store)
    entry["revive_strikes"] = cfg.Config().get("zombie_strikes")
    entry["revived_boot"] = "an-earlier-boot"
    store.write(entry)

    ok, msg = _take_over(store, tmp_path, _running_controller(calls),
                         _FakeTakeoverFlags(calls), monkeypatch)

    assert ok, msg
    assert "revives it" in msg
    assert "gave-up" not in msg


def test_takeover_refusal_for_a_journaled_session_does_not_say_adopt(tmp_path, monkeypatch):
    # (#164) Nothing is running it any more. "Adopt without --takeover" can't
    # work for a session that is already journaled.
    calls: list = []
    store = JournalStore(tmp_path)
    _adopted_placeholder(store)

    ok, msg = _take_over(store, tmp_path, _FakeResumeController(None, calls),
                         _FakeTakeoverFlags(calls), monkeypatch)

    assert not ok
    assert "adopt" not in msg
    assert "revives it" in msg
    assert not _killed(calls)


def test_takeover_refusal_after_the_live_process_exits_first(tmp_path, monkeypatch):
    # (#164) The race itself: running at the first look, gone under the lock.
    calls: list = []
    store = JournalStore(tmp_path)
    _adopted_placeholder(store)
    proc = ResumeProcess(pid=100, ppid=50, pgid=100)

    ok, msg = _take_over(store, tmp_path, _FakeResumeController([proc, None], calls),
                         _FakeTakeoverFlags(calls), monkeypatch)

    assert not ok
    assert "exited" in msg
    assert "adopt" not in msg
    assert "revives it" in msg
    assert not _killed(calls)
    assert not any(c[0] == "arm_close" for c in calls)


def test_takeover_refusal_at_the_strike_cap_does_not_promise_a_revival(tmp_path, monkeypatch):
    calls: list = []
    store = JournalStore(tmp_path)
    entry = _adopted_placeholder(store)
    entry["revive_strikes"] = cfg.Config().get("zombie_strikes")
    store.write(entry)
    proc = ResumeProcess(pid=100, ppid=50, pgid=100)

    ok, msg = _take_over(store, tmp_path, _FakeResumeController([proc, None], calls),
                         _FakeTakeoverFlags(calls), monkeypatch)

    assert not ok
    assert "adopt" not in msg
    assert "revives it" not in msg
    assert "gave-up" in msg and "Reopen" in msg


def test_takeover_refusal_for_an_unjournaled_session_still_says_adopt(tmp_path, monkeypatch):
    # Not journaled, so a plain adopt is exactly what is left to do.
    calls: list = []
    proc = ResumeProcess(pid=100, ppid=50, pgid=100)

    ok, msg = _take_over(JournalStore(tmp_path), tmp_path,
                         _FakeResumeController([proc, None], calls),
                         _FakeTakeoverFlags(calls), monkeypatch)

    assert not ok
    assert "exited" in msg
    assert "adopt without --takeover" in msg


def test_takeover_refuses_when_a_live_shell_sits_beside_the_placeholder(tmp_path, monkeypatch):
    calls: list = []
    store = JournalStore(tmp_path)
    _adopted_placeholder(store)
    _tracked_shell(store, "current-boot")

    ok, msg = _take_over(store, tmp_path, _running_controller(calls),
                         _FakeTakeoverFlags(calls), monkeypatch)

    assert not ok
    assert f"{_TAKEOVER_SID[:8]} is now tracked" in msg
    assert not _killed(calls)


def test_takeover_refuses_crrs_own_tmux_copy(tmp_path, monkeypatch):
    # Reopen keeps the adopted boot until the next sweep re-keys, so the boot
    # alone can't say this pane isn't crr's.
    calls: list = []
    store = JournalStore(tmp_path)
    _adopted_placeholder(store)

    ok, _msg = _take_over(store, tmp_path, _running_controller(calls), _FakeTakeoverFlags(calls),
                          monkeypatch, live_tmux={f"crr-{_TAKEOVER_SID}"})

    assert not ok
    assert not _killed(calls)


def test_takeover_refuses_when_tmux_state_is_unknown(tmp_path, monkeypatch):
    calls: list = []
    store = JournalStore(tmp_path)
    _adopted_placeholder(store)

    ok, _msg = _take_over(store, tmp_path, _running_controller(calls), _FakeTakeoverFlags(calls),
                          monkeypatch, live_tmux=None)

    assert not ok
    assert not _killed(calls)


def test_takeover_treats_a_journaled_sid_as_owned_unless_told_otherwise(tmp_path):
    # The kill's safe default: a caller that doesn't pass the check gets a refusal.
    calls: list = []
    store = JournalStore(tmp_path)
    _adopted_placeholder(store)

    ok, _msg = cli._takeover(
        store, tmp_path, cfg.Config(), _running_controller(calls), _FakeTakeoverFlags(calls),
        _TAKEOVER_SID, max_wait=180.0, boot_id="current-boot",
        read_signal=lambda sid: {"mtime": 100.0, "tail_kind": "assistant-end"},
        clock=_scripted([500.0, 1000.0]), sleep=_failing_sleep,
    )

    assert not ok
    assert not _killed(calls)


def test_adopt_takeover_applies_the_ownership_check(tmp_path, monkeypatch, capsys):
    # (#158) Without this wiring the CLI still refuses every adopted session.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    seen = {}

    def fake_takeover(*a, **kw):
        seen.update(kw)
        return True, "took over stub"

    monkeypatch.setattr(cli, "_takeover", fake_takeover)
    assert cli.main(["adopt", _TAKEOVER_SID, "--takeover"]) == 0
    assert callable(seen.get("owns_process"))


def test_dashboard_takeover_applies_the_ownership_check(tmp_path, monkeypatch):
    # (#158) Likewise for the card's button.
    captured = _web_captured(monkeypatch, tmp_path, FakeReauthTmux())
    seen = {}

    def fake_takeover(*a, **kw):
        seen.update(kw)
        return True, "took over stub"

    monkeypatch.setattr(cli, "_web_takeover", fake_takeover)
    captured["sid_action_provider"]("takeover", _TAKEOVER_SID)
    assert callable(seen.get("owns_process"))


def test_takeover_refuses_when_sid_becomes_tracked_before_the_kill(tmp_path):
    # Ready to take over, but the exclusion re-check finds the sid already
    # journaled (a resolve->kill race) -> refuse, no kill, no flag.
    calls: list = []
    store = JournalStore(tmp_path)
    _seed(store, 4242, cwd="/home/u/proj")
    entry = store.read(4242)
    entry["claude"] = _claude_field(_TAKEOVER_SID)
    store.write(entry)

    proc = ResumeProcess(pid=100, ppid=50, pgid=100)
    controller = _FakeResumeController(proc, calls)
    flags = _FakeTakeoverFlags(calls)
    config = cfg.Config()

    ok, msg = cli._takeover(
        store, tmp_path, config, controller, flags, _TAKEOVER_SID,
        max_wait=180.0, boot_id="test-boot",
        read_signal=lambda sid: {"mtime": 100.0, "tail_kind": "assistant-end"},
        clock=_scripted([500.0, 1000.0]), sleep=_failing_sleep,
    )
    assert not ok
    assert f"{_TAKEOVER_SID[:8]} is now tracked" in msg
    # The exclusion re-check must happen BEFORE arm_close (not merely
    # "armed-then-rolled-back") — assert the flag call never happens at all.
    assert not any(c[0] == "arm_close" for c in calls)
    assert not any(c[0] == "terminate_group" for c in calls)
    assert flags.armed == set()


def test_takeover_rolls_back_the_flag_when_the_kill_fails(tmp_path):
    calls: list = []
    store = JournalStore(tmp_path)
    proc = ResumeProcess(pid=100, ppid=50, pgid=100)
    controller = _FakeResumeController(proc, calls, raise_on_terminate=OSError("no such process"))
    flags = _FakeTakeoverFlags(calls)
    config = cfg.Config()

    ok, msg = cli._takeover(
        store, tmp_path, config, controller, flags, _TAKEOVER_SID,
        max_wait=180.0, boot_id="test-boot",
        read_signal=lambda sid: {"mtime": 100.0, "tail_kind": "assistant-end"},
        clock=_scripted([500.0, 1000.0]), sleep=_failing_sleep,
    )
    assert not ok
    assert "failed to stop live pid 100" in msg
    assert ("arm_close", 50) in calls
    assert flags.armed == set()  # rolled back — no kill landed
    # adoption must never happen on a failed kill
    assert not any(
        e.get("claude", {}).get("session_id") == _TAKEOVER_SID for e in store.scan().entries
    )


def test_adopt_plain_delegates_to_the_existing_adopt_path(tmp_path, monkeypatch, capsys):
    # No --takeover: `crr adopt SID` must behave exactly like
    # `crr discover --adopt SID` (same message, same journal write).
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    set_home(monkeypatch, str(tmp_path / "home"))
    _write_discover_transcript(tmp_path / "home", "/home/u/proj", _DISCOVER_SID, [
        _discover_user_rec("a prompt", cwd="/home/u/proj"),
    ])
    rc = cli.main(["adopt", _DISCOVER_SID])
    out = capsys.readouterr().out
    assert rc == 0
    assert "adopted" in out
    assert _DISCOVER_SID[:8] in out

    store = JournalStore(tmp_path / "state")
    matches = [e for e in store.scan().entries if e["claude"]["session_id"] == _DISCOVER_SID]
    assert len(matches) == 1


def test_adopt_rejects_a_malformed_sid(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    rc = cli.main(["adopt", "not-a-uuid"])
    assert rc == 2
    assert "not a valid session id" in capsys.readouterr().err


def test_adopt_takeover_wires_wait_flag_to_max_wait(tmp_path, monkeypatch, capsys):
    # `_cmd_adopt` must pass --wait through as _takeover's max_wait, and
    # fall back to config.takeover_max_wait_seconds when --wait is absent.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    recorded: list = []

    def fake_takeover(store, sd, config, controller, flags, sid, *, max_wait, **kw):
        recorded.append(max_wait)
        return True, "took over stub"

    monkeypatch.setattr(cli, "_takeover", fake_takeover)

    rc = cli.main(["adopt", _TAKEOVER_SID, "--takeover", "--wait", "7"])
    assert rc == 0
    assert "took over stub" in capsys.readouterr().out
    assert recorded[-1] == 7.0

    rc = cli.main(["adopt", _TAKEOVER_SID, "--takeover"])
    assert rc == 0
    assert recorded[-1] == cfg.Config().get("takeover_max_wait_seconds")


def test_adopt_takeover_notes_when_wait_is_below_idle_window(tmp_path, monkeypatch, capsys):
    # --wait 5 is below the default takeover_idle_seconds (20) — a quiet,
    # parked transcript can never reach the idle branch within 5s, so an
    # eventual "still actively writing after 5s" refusal would be
    # misleading (it wasn't writing). An honest up-front note must appear
    # on stderr, without blocking the attempt.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")

    def fake_takeover(store, sd, config, controller, flags, sid, *, max_wait, **kw):
        return True, "took over stub"

    monkeypatch.setattr(cli, "_takeover", fake_takeover)
    rc = cli.main(["adopt", _TAKEOVER_SID, "--takeover", "--wait", "5"])
    assert rc == 0
    err = capsys.readouterr().err
    assert "--wait 5" in err
    assert "20" in err


def test_adopt_takeover_no_note_when_wait_meets_idle_window(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")

    def fake_takeover(store, sd, config, controller, flags, sid, *, max_wait, **kw):
        return True, "took over stub"

    monkeypatch.setattr(cli, "_takeover", fake_takeover)
    rc = cli.main(["adopt", _TAKEOVER_SID, "--takeover", "--wait", "30"])
    assert rc == 0
    assert capsys.readouterr().err == ""


def test_adopt_takeover_refusal_prints_to_stderr_and_returns_1(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")

    def fake_takeover(store, sd, config, controller, flags, sid, *, max_wait, **kw):
        return False, "refused stub"

    monkeypatch.setattr(cli, "_takeover", fake_takeover)
    rc = cli.main(["adopt", _TAKEOVER_SID, "--takeover"])
    assert rc == 1
    assert "refused stub" in capsys.readouterr().err


# --------------------------------------------------------------------------
# Review fix-wave 2026-08-07, FIX 3 (IMPORTANT) — settings.json's global and
# per-session writers must share one lock around the WHOLE read-modify-write,
# not just each call's own atomic tmp-file-rename. `ThreadingHTTPServer`
# serves POSTs concurrently, so without this a per-session write can read a
# stale global value, then land AFTER a concurrent global-off write,
# silently reverting the panic switch back on.
#
# Sequential calls can never exhibit the lost update itself (there is no
# concurrency in a single thread to interleave), so instead these tests
# prove the load-bearing PRECONDITION for the fix: that the lock is held
# for the entire operation. A non-blocking probe acquisition of the SAME
# lock file, taken from inside a monkeypatched read hook that fires
# mid-operation (after the store's read, before its write), must fail with
# BlockingIOError — proving no other writer could land in that window.
# Deleting `with mutation_lock(sd):` from either wrapper turns this red.
# --------------------------------------------------------------------------

def _probe_lock_held(tmp_path) -> bool:
    """True if the shared mutation lock is currently held by someone else
    (probed via a fresh, independent file descriptor — both backends contend
    across descriptions/handles even within one process).

    Deliberately NOT skipped off POSIX. The invariant under test — the lock
    is held for the whole read-modify-write — is one crr claims on every
    platform, and locking.py's Windows backend (#70) has no other test that
    puts it under contention. Skipping here would hide exactly what that
    port introduced, so the probe dispatches instead: ``LK_NBLCK`` is the
    msvcrt spelling of ``LOCK_EX | LOCK_NB``, failing rather than waiting
    when the range is already taken.
    """
    from crr.adapters.locking import _LOCK_NAME
    fd = os.open(str(tmp_path / _LOCK_NAME), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if os.name == "nt":
            import msvcrt
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            except OSError:
                return True
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            return False
        import fcntl
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def test_session_autokick_write_holds_the_lock_for_the_whole_operation(tmp_path, monkeypatch):
    from crr.core import settings

    held = []
    orig_read_raw = settings.SettingsStore._read_raw

    def probing_read_raw(self):
        # Fires from INSIDE write_session_autokick, after the lock (if any)
        # is acquired but before the write lands — exactly the window a
        # concurrent global write would need to land in for the bug.
        held.append(_probe_lock_held(tmp_path))
        return orig_read_raw(self)

    monkeypatch.setattr(settings.SettingsStore, "_read_raw", probing_read_raw)
    cli._write_session_autokick_locked(tmp_path, _TAKEOVER_SID, True)

    assert held == [True]  # the lock WAS held throughout — no window for the race


def test_global_autokick_write_holds_the_lock_for_the_whole_operation(tmp_path, monkeypatch):
    from crr.core import settings

    held = []
    orig_read_raw = settings.SettingsStore._read_raw

    def probing_read_raw(self):
        held.append(_probe_lock_held(tmp_path))
        return orig_read_raw(self)

    monkeypatch.setattr(settings.SettingsStore, "_read_raw", probing_read_raw)
    cli._write_global_autokick_locked(tmp_path, False)

    assert held == [True]


def test_unlocked_store_writes_do_not_hold_the_lock_control_case(tmp_path, monkeypatch):
    # Control: calling the STORE directly (bypassing the FIX 3 wrappers)
    # must NOT show the lock held — proves the probe technique above is
    # actually discriminating locked from unlocked, not a false positive.
    from crr.core import settings

    held = []
    orig_read_raw = settings.SettingsStore._read_raw

    def probing_read_raw(self):
        held.append(_probe_lock_held(tmp_path))
        return orig_read_raw(self)

    monkeypatch.setattr(settings.SettingsStore, "_read_raw", probing_read_raw)
    settings.SettingsStore(tmp_path).write_session_autokick(_TAKEOVER_SID, True)

    assert held == [False]


# --------------------------------------------------------------------------
# Review fix-wave 2026-08-07, FIX 4 (MINOR, same principle as b4fe3b6) —
# the Settings modal's checkbox must not render CHECKED while the store is
# degraded and every card renders `global-off` (b4fe3b6's fix covered the
# cards but not this provider).
# --------------------------------------------------------------------------

def test_settings_payload_resolved_is_false_when_degraded_even_if_config_default_true(tmp_path):
    from crr.core import settings as settings_mod
    (tmp_path / settings_mod.FILENAME).write_text("{not json", encoding="utf-8")
    config = cfg.Config({"remote_control_autokick": True})

    payload = cli._settings_payload(tmp_path, config)

    assert payload["degraded"] is True
    assert payload["resolved"] is False  # matches effective_global_autokick(), not a lying True


def test_settings_payload_resolved_falls_back_to_config_default_when_unset_and_healthy(tmp_path):
    config = cfg.Config({"remote_control_autokick": True})
    payload = cli._settings_payload(tmp_path, config)
    assert payload["degraded"] is False
    assert payload["resolved"] is True

    config_off = cfg.Config({"remote_control_autokick": False})
    payload_off = cli._settings_payload(tmp_path, config_off)
    assert payload_off["resolved"] is False


def test_settings_payload_resolved_reflects_a_healthy_stored_override(tmp_path):
    from crr.core import settings as settings_mod
    settings_mod.SettingsStore(tmp_path).write_global_autokick(False)
    config = cfg.Config({"remote_control_autokick": True})  # default True, override wins

    payload = cli._settings_payload(tmp_path, config)

    assert payload["degraded"] is False
    assert payload["resolved"] is False


def test_tab_spawner_uses_its_own_timeout_not_the_interop_one(monkeypatch):
    # [#53] interop_timeout_seconds (5s) is shared with ps/tmux probes, where
    # short is correct. A cold Windows Terminal start needs far longer, and
    # borrowing that budget is what produced false "NO TAB" reports.
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    monkeypatch.setattr(cli.tab_spawn_windows.shutil, "which", lambda b: "/mnt/c/wt.exe")
    monkeypatch.setattr(cli.tab_spawn_windows, "interop_registered", lambda: True)
    monkeypatch.setattr(cli.tab_spawn_windows, "wt_probe", lambda path, timeout: True)
    config = cfg.Config()
    spawner, _expected = cli._tab_spawner(config)
    assert spawner._timeout == config.get("tab_spawn_timeout_seconds")
    assert spawner._timeout != config.get("interop_timeout_seconds")


def test_tab_spawn_timeout_default_covers_a_cold_terminal_launch():
    assert cfg.Config().get("tab_spawn_timeout_seconds") >= 20


def test_tab_spawner_resolves_the_distro_at_call_time_over_a_stale_env(monkeypatch):
    # [#54] crr systemd bakes WSL_DISTRO_NAME into the unit. After a distro
    # rename that baked value targets a distro that no longer exists; wslpath
    # reports the current name, so it must win.
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    monkeypatch.setattr(cli.tab_spawn_windows, "wt_path", lambda: "/mnt/c/wt.exe")
    monkeypatch.setattr(cli.tab_spawn_windows, "interop_registered", lambda: True)
    monkeypatch.setattr(cli.tab_spawn_windows, "wt_probe", lambda path, timeout: True)
    monkeypatch.setattr(cli.host, "_wslpath_root", lambda timeout=None: "\\\\wsl.localhost\\Renamed\\")
    monkeypatch.setenv("WSL_DISTRO_NAME", "Stale-Name")
    spawner, _ = cli._tab_spawner(cfg.Config())
    assert spawner._distro == "Renamed"


def test_tab_spawner_falls_back_to_the_baked_env_when_wslpath_is_unavailable(monkeypatch):
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    monkeypatch.setattr(cli.tab_spawn_windows, "wt_path", lambda: "/mnt/c/wt.exe")
    monkeypatch.setattr(cli.tab_spawn_windows, "interop_registered", lambda: True)
    monkeypatch.setattr(cli.tab_spawn_windows, "wt_probe", lambda path, timeout: True)
    monkeypatch.setattr(cli.host, "_wslpath_root", lambda timeout=None: None)
    monkeypatch.setenv("WSL_DISTRO_NAME", "Baked-Name")
    spawner, _ = cli._tab_spawner(cfg.Config())
    assert spawner._distro == "Baked-Name"


def _parked_journal_entry(tmp_path, sid):
    """A pre-reboot entry (stale boot_id, dead pid) parked in a tmux session."""
    JournalStore(tmp_path).write(new_entry(
        pid=999999, cwd="/home/u/p", host="tmux", shell="bash",
        boot_id="a-previous-boot", now="2026-01-01T00:00:00+00:00",
        tmux_session="crr-8a1b2c3d",
        claude={"session_id": sid, "sid_source": "injected",
                "started": "2026-01-01T00:00:00+00:00",
                "skip_permissions": False}))


def test_status_json_reports_parked_for_a_tmux_restored_session(tmp_path, monkeypatch, capsys):
    # End to end through the composition root: a pre-reboot entry whose
    # tmux session is alive must not print as crashed.
    from crr.adapters import tmux

    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    sid = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
    _parked_journal_entry(tmp_path, sid)

    class FakeTmux:
        def available(self): return True
        def list_sessions(self): return {"crr-8a1b2c3d"}
        def attached_sessions(self): return set()  # parked, not yet reopened

    monkeypatch.setattr(tmux, "RealTmux", lambda *a, **k: FakeTmux())
    assert cli.main(["status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["sessions"][0]["state"] == "parked"
    assert payload["sessions"][0]["attached"] is False


def test_status_json_declines_to_park_when_tmux_cannot_say(tmp_path, monkeypatch, capsys):
    # F16 tri-state at the composition root: list_sessions() -> None is
    # "could not determine" and must reach core as None, not as set(). A
    # helper that wrote `or set()` would pass the test above and still be
    # wrong here only in that it would... also say crashed. The value of
    # this pin is the inverse: it fails loudly if someone ever "fixes"
    # unknown into a promotion.
    from crr.adapters import tmux

    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    sid = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
    _parked_journal_entry(tmp_path, sid)

    class UnknownTmux:
        def available(self): return True
        def list_sessions(self): return None
        def attached_sessions(self): return None

    monkeypatch.setattr(tmux, "RealTmux", lambda *a, **k: UnknownTmux())
    assert cli.main(["status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["sessions"][0]["state"] == "crashed"


def test_live_tmux_sessions_passes_the_unknown_tri_state_through(monkeypatch):
    # The helper itself: None must survive, and an absent tmux is a
    # confirmed-empty set(), not an unknown.
    from crr.adapters import tmux

    class UnknownTmux:
        def available(self): return True
        def list_sessions(self): return None


        def attached_sessions(self):
            return set()
    class NoTmux:
        def available(self): return False
        def list_sessions(self): raise AssertionError("must not be queried")


        def attached_sessions(self):
            return set()
    config = cfg.Config()
    monkeypatch.setattr(tmux, "RealTmux", lambda *a, **k: UnknownTmux())
    assert cli._live_tmux_sessions(config) is None
    monkeypatch.setattr(tmux, "RealTmux", lambda *a, **k: NoTmux())
    assert cli._live_tmux_sessions(config) == set()


def test_the_web_provider_reports_parked_for_a_tmux_restored_session(tmp_path, monkeypatch):
    # The dashboard surface, resolved per poll — not cached at server
    # start. A set hoisted out of provider() would freeze at boot and the
    # card would keep answering with a stale liveness forever.
    from crr.adapters import tmux

    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    sid = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
    _parked_journal_entry(tmp_path, sid)

    live = {"names": set()}

    class FakeTmux:
        def available(self): return True
        def list_sessions(self): return set(live["names"])
        def attached_sessions(self): return set()

    monkeypatch.setattr(tmux, "RealTmux", lambda *a, **k: FakeTmux())
    captured = {}

    def fake_make_web_handler(provider, allowed, suffixes, **kw):
        captured["provider"] = provider
        return object()

    class _FakeServer:
        def __init__(self, addr, handler):
            pass

        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            pass

    monkeypatch.setattr(cli, "make_web_handler", fake_make_web_handler)
    monkeypatch.setattr(cli, "ThreadingHTTPServer", _FakeServer)
    assert cli.main(["web", "--port", "1"]) == 0

    provider = captured["provider"]
    assert provider()["sessions"][0]["state"] == "crashed"
    live["names"] = {"crr-8a1b2c3d"}
    # Re-asked per poll: a set resolved once at startup would still say crashed.
    assert provider()["sessions"][0]["state"] == "parked"


def test_web_provider_includes_auth_state(tmp_path, monkeypatch):
    """The sessions payload from provider() must include the auth fields
    (spec 2026-08-21, dashboard reauth) — read fresh from the credentials
    file each poll, mirroring how reachability is re-asked each poll rather
    than resolved once at server start."""
    from crr.adapters import tmux

    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    sid = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
    _parked_journal_entry(tmp_path, sid)

    now = 1_700_000_000.0
    creds_path = tmp_path / ".credentials.json"
    # 4-day access expiry clears the 3-day "expiring" warning window (see
    # tests/test_auth.py::test_valid_both_tokens_fresh) — this test asserts
    # on the "valid" state specifically, not "expiring".
    creds_path.write_text(json.dumps({
        "expiresAt": int((now + 4 * 86400) * 1000),
        "refreshTokenExpiresAt": int((now + 30 * 86400) * 1000),
    }))
    monkeypatch.setattr("crr.cli._credentials_path", lambda _cfg: creds_path)
    monkeypatch.setattr("time.time", lambda: now)

    class FakeTmux:
        def available(self): return True
        def list_sessions(self): return set()
        def attached_sessions(self): return set()

    monkeypatch.setattr(tmux, "RealTmux", lambda *a, **k: FakeTmux())
    captured = {}

    def fake_make_web_handler(provider, allowed, suffixes, **kw):
        captured["provider"] = provider
        return object()

    class _FakeServer:
        def __init__(self, addr, handler):
            pass

        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            pass

    monkeypatch.setattr(cli, "make_web_handler", fake_make_web_handler)
    monkeypatch.setattr(cli, "ThreadingHTTPServer", _FakeServer)
    assert cli.main(["web", "--port", "1"]) == 0

    payload = captured["provider"]()
    assert payload["auth_state"] == "valid"
    assert isinstance(payload["auth_expires_in_seconds"], int)
    assert payload["auth_reauth_url"] is None


def test_web_provider_passes_claude_owners_from_single_snapshot(tmp_path, monkeypatch):
    """#163: `_cmd_web`'s `provider()` must pass `claude_owners` to
    `status.assemble_sessions` using one per-poll `probe.claude_pids` snapshot
    shared with `_reachability_by_sid`, matching `_cmd_status`."""
    sid = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
    store = JournalStore(tmp_path)
    for pid in (1687, 1957):
        store.write(new_entry(
            pid=pid, cwd="/home/u/p", host="tab", shell="bash",
            boot_id="boot-cur", now="2026-01-01T00:00:00+00:00",
            claude={"session_id": sid, "sid_source": "injected",
                    "started": "2026-01-01T00:00:00+00:00",
                    "skip_permissions": False}))

    class _Boot:
        def current(self): return "boot-cur"

    monkeypatch.setattr(cli.boot_identity, "detect", lambda: _Boot())
    claude_pids_calls = []

    class FakeProbe:
        def is_alive(self, pid): return pid in (1687, 1957)
        def controlling_tty(self, pid): return "pts/1"
        def controlling_ttys(self, pids): return {p: "pts/1" for p in pids}
        def claude_pids(self, pids):
            claude_pids_calls.append(list(pids))
            return {1687: [5001], 1957: [5002]}

    class FakeController:
        def running_sessions(self): return RunningSessions(frozenset({sid}), frozenset())

    monkeypatch.setattr(cli.process_probe, "PsProcessProbe", lambda *_a, **_k: FakeProbe())
    monkeypatch.setattr(cli.process_probe, "PsProcessController", lambda *_a, **_k: FakeController())
    monkeypatch.setattr(cli.session_state, "read_all", lambda: {})

    captured = _web_captured(monkeypatch, tmp_path)
    claude_pids_calls.clear()
    payload = captured["provider"]()
    assert [c["conflict"] for c in payload["sessions"]] == [True, True]
    assert len(claude_pids_calls) == 1


# --------------------------------------------------------------------------
# Dashboard reauth (spec 2026-08-21) — POST /api/reauth + /api/reauth-code
# provider closures inside `_cmd_web`, and the non-blocking flow through
# `provider()`: capture-pane polling for the OAuth URL, and firing
# `_post_reauth_recovery` on the expired -> valid transition.
#
# Driven through `cli.main(["web", ...])` with `make_web_handler` faked to
# capture every provider closure it's handed (mirrors
# `test_web_provider_includes_auth_state`, above) and `tmux.RealTmux`
# replaced by one shared `FakeTmux` instance, so calls made by the
# `tmux_spawner` `_cmd_web` builds once and by `_live_tmux_sessions`/
# `_attached_tmux_sessions` (which build a fresh `RealTmux` per poll) all
# land on the same fake — no real tmux is ever attached to, and no real
# subprocess is ever exec'd.
# --------------------------------------------------------------------------

class FakeReauthTmux:
    """Records every tmux call `_cmd_web`'s reauth flow can make."""

    def __init__(self, *, capture_output="", raise_on_new_session=False):
        self.available_ = True
        self.new_session_calls = []
        self.kill_session_calls = []
        self.capture_pane_calls = []
        self.send_keys_calls = []
        self._capture_output = capture_output
        self._raise_on_new_session = raise_on_new_session

    def available(self):
        return self.available_

    def list_sessions(self):
        return set()

    def attached_sessions(self):
        return set()

    def new_detached_session(self, name, cwd, argv):
        self.new_session_calls.append((name, cwd, list(argv)))
        if self._raise_on_new_session:
            raise subprocess.CalledProcessError(1, argv)

    def kill_session(self, name):
        self.kill_session_calls.append(name)

    def capture_pane(self, name):
        self.capture_pane_calls.append(name)
        return self._capture_output

    def send_keys(self, name, text):
        self.send_keys_calls.append((name, text))


def _web_captured(monkeypatch, tmp_path, fake_tmux=None):
    """Run `cli.main(["web", ...])` with `make_web_handler` faked so the
    test can call the real provider closures directly, exactly like
    `test_web_provider_includes_auth_state` above — `_FakeServer.
    serve_forever` raises `KeyboardInterrupt` immediately so `_cmd_web`
    completes (having already built every provider) instead of blocking.
    """
    from crr.adapters import tmux

    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(tmux, "RealTmux", lambda *a, **k: fake_tmux or FakeReauthTmux())

    captured = {}

    def fake_make_web_handler(sessions_provider, allowed, suffixes, **kw):
        captured["provider"] = sessions_provider
        captured["allowed_hosts"] = allowed
        captured.update(kw)
        return object()

    class _FakeServer:
        def __init__(self, addr, handler):
            pass

        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            pass

    monkeypatch.setattr(cli, "make_web_handler", fake_make_web_handler)
    monkeypatch.setattr(cli, "ThreadingHTTPServer", _FakeServer)
    assert cli.main(["web", "--port", "1"]) == 0
    return captured


def _dispatch_web(captured, method, path, headers=None, body=b"", query=""):
    """Replay a request through `web.handle_request` using the REAL
    provider closures `_cmd_web` built (captured via `_web_captured`) —
    same auth_enabled/setup_mode computation `make_web_handler`'s
    `_dispatch` does on every request, minus the actual socket. This is
    what makes the dashboard-login state-machine tests below end-to-end:
    a real `DashboardAuthStore` on `tmp_path` drives real closures, not
    hand-fed booleans."""
    from crr.core import web

    h = {"Host": "localhost"}
    if headers:
        h.update(headers)
    auth_enabled_fn = captured.get("auth_enabled_fn")
    setup_mode_fn = captured.get("setup_mode_fn")
    auth_enabled = bool(auth_enabled_fn()) if auth_enabled_fn else False
    setup_mode = bool(setup_mode_fn()) if setup_mode_fn else False
    bootstrap_state_fn = captured.get("bootstrap_state_fn")
    return web.handle_request(
        method, path, h, body,
        sessions_provider=captured["provider"],
        dashboard_auth_provider=captured.get("dashboard_auth_provider"),
        login_provider=captured.get("login_provider"),
        logout_provider=captured.get("logout_provider"),
        bootstrap_state=bootstrap_state_fn() if bootstrap_state_fn else None,
        auth_enabled=auth_enabled and captured.get("auth_check") is not None,
        auth_check=captured.get("auth_check"),
        setup_mode=setup_mode,
        allowed_hosts={"localhost", "127.0.0.1"},
        allowed_suffixes=(".ts.net",),
        query=query,
    )


def _write_creds(path, now, *, expired):
    """A credentials file that reads `auth.auth_state` as "expired" (both
    tokens past) or "valid" (both fresh, well outside the 3-day window)."""
    delta = -10.0 if expired else 4 * 86400
    path.write_text(json.dumps({
        "expiresAt": int((now + delta) * 1000),
        "refreshTokenExpiresAt": int((now + delta) * 1000),
    }))


def test_cmd_web_passes_a_live_allowlist_callable(tmp_path, monkeypatch):
    """A GUI hostname change (Settings-modal Tunnel section, slice-1 ledger
    item) must take effect without a service restart: `_cmd_web` must hand
    `make_web_handler` a CALLABLE wrapping `_web_allowed_hosts`, never a
    snapshot set frozen at startup."""
    captured = _web_captured(monkeypatch, tmp_path)

    allowed = captured["allowed_hosts"]
    assert callable(allowed), "make_web_handler must receive a callable, not a frozen set"
    assert "127.0.0.1" in allowed()

    # The live part of the contract: a settings-store write made AFTER the
    # handler was already constructed must be honored on the callable's
    # very next call — proven against the real writer/selector, not a stub.
    from crr.core import settings as settings_mod

    settings_mod.SettingsStore(tmp_path).write_tunnel(cloudflare_hostname="crr.example.com")
    assert "crr.example.com" in allowed()


def test_reauth_provider_spawns_tmux_session_nonblocking(tmp_path, monkeypatch):
    fake_tmux = FakeReauthTmux()
    captured = _web_captured(monkeypatch, tmp_path, fake_tmux)

    ok, message, degraded = captured["reauth_provider"]()

    assert ok is True
    assert "started" in message.lower()
    assert degraded is False
    assert len(fake_tmux.new_session_calls) == 1
    name, _cwd, argv = fake_tmux.new_session_calls[0]
    assert name == "crr-reauth"
    assert argv == ["claude", "auth", "login"]


def test_reauth_provider_rejects_concurrent(tmp_path, monkeypatch):
    fake_tmux = FakeReauthTmux()
    captured = _web_captured(monkeypatch, tmp_path, fake_tmux)

    ok1, _msg1, _deg1 = captured["reauth_provider"]()
    assert ok1 is True

    ok2, msg2, _deg2 = captured["reauth_provider"]()
    assert ok2 is False
    assert "already in progress" in msg2.lower()
    # Only the first call actually spawned a pane.
    assert len(fake_tmux.new_session_calls) == 1


def test_reauth_provider_resets_active_flag_when_tmux_fails(tmp_path, monkeypatch):
    """A tmux failure must not leave `_reauth_active` stuck True forever —
    the next reauth attempt must be allowed to proceed."""
    fake_tmux = FakeReauthTmux(raise_on_new_session=True)
    captured = _web_captured(monkeypatch, tmp_path, fake_tmux)

    ok1, msg1, _deg1 = captured["reauth_provider"]()
    assert ok1 is False
    assert "failed" in msg1.lower()

    fake_tmux._raise_on_new_session = False
    ok2, _msg2, _deg2 = captured["reauth_provider"]()
    assert ok2 is True


def test_reauth_url_captured_on_poll(tmp_path, monkeypatch):
    """After `reauth_provider()` starts the pane, `provider()`'s next call
    captures the URL out of the pane text via `_poll_reauth_url_once` and
    surfaces it as `auth_reauth_url` — using `-J` join semantics so a
    wrapped OAuth URL is not truncated (spike data, task-4 brief)."""
    spike_output = (
        "Opening browser to sign in…\n"
        "If the browser didn't open, visit: "
        "https://claude.com/cai/oauth/authorize?code=true&client_id=FAKE\n"
        "Paste code here if prompted > \n"
    )
    fake_tmux = FakeReauthTmux(capture_output=spike_output)
    captured = _web_captured(monkeypatch, tmp_path, fake_tmux)

    ok, _msg, _deg = captured["reauth_provider"]()
    assert ok is True

    payload = captured["provider"]()
    assert payload["auth_reauth_url"] == (
        "https://claude.com/cai/oauth/authorize?code=true&client_id=FAKE"
    )
    assert fake_tmux.capture_pane_calls == ["crr-reauth"]

    # Once captured, later polls do not re-capture (nothing left to poll for).
    payload2 = captured["provider"]()
    assert payload2["auth_reauth_url"] == payload["auth_reauth_url"]
    assert fake_tmux.capture_pane_calls == ["crr-reauth"]


def test_reauth_url_is_none_without_an_active_reauth(tmp_path, monkeypatch):
    captured = _web_captured(monkeypatch, tmp_path)
    payload = captured["provider"]()
    assert payload["auth_reauth_url"] is None


def test_reauth_code_provider_sends_keys_nonblocking(tmp_path, monkeypatch):
    fake_tmux = FakeReauthTmux()
    captured = _web_captured(monkeypatch, tmp_path, fake_tmux)

    captured["reauth_provider"]()
    ok, message, degraded = captured["reauth_code_provider"]("abc123")

    assert ok is True
    assert "submitted" in message.lower()
    assert degraded is False
    assert fake_tmux.send_keys_calls == [("crr-reauth", "abc123")]


def test_reauth_code_provider_without_active_reauth_fails(tmp_path, monkeypatch):
    fake_tmux = FakeReauthTmux()
    captured = _web_captured(monkeypatch, tmp_path, fake_tmux)

    ok, message, _degraded = captured["reauth_code_provider"]("abc123")
    assert ok is False
    assert "no reauth in progress" in message.lower()
    assert fake_tmux.send_keys_calls == []


def test_the_dashboard_poll_says_when_a_session_is_running_elsewhere(tmp_path, monkeypatch):
    # (#159) The phone reads this provider, not `crr status`.
    fake_tmux = FakeReauthTmux()
    captured = _web_captured(monkeypatch, tmp_path, fake_tmux)
    sid = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
    JournalStore(tmp_path).write(cli.discovery.build_adopted_entry(
        sid, "/home/u/proj", "2026-08-03T00:00:00+00:00", shell="fish"))
    monkeypatch.setattr(cli, "_live_tmux_sessions", lambda config: set())
    monkeypatch.setattr(cli.process_probe.PsProcessController, "running_sessions",
                        lambda self: RunningSessions(frozenset({sid}), frozenset()))
    assert captured["provider"]()["sessions"][0]["running_elsewhere"] is True


def test_post_reauth_recovery_fires_once_on_expired_to_valid_transition(tmp_path, monkeypatch):
    """`provider()` must call `_post_reauth_recovery` exactly once, on the
    FIRST poll where auth flips expired -> valid while a reauth is active
    — never on a poll where no reauth was active (a token that simply
    expired and was refreshed outside the dashboard is not this flow), and
    never a second time on a later poll (idempotent)."""
    fake_tmux = FakeReauthTmux()
    captured = _web_captured(monkeypatch, tmp_path, fake_tmux)

    now = 1_700_000_000.0
    creds_path = tmp_path / ".credentials.json"
    monkeypatch.setattr(cli, "_credentials_path", lambda _cfg: creds_path)
    monkeypatch.setattr("time.time", lambda: now)

    calls = []
    monkeypatch.setattr(cli, "_post_reauth_recovery", lambda *a, **kw: calls.append(1))

    # 1. Auth expired, no reauth active yet: recovery must not fire.
    _write_creds(creds_path, now, expired=True)
    payload = captured["provider"]()
    assert payload["auth_state"] == "expired"
    assert calls == []

    # 2. User starts the reauth flow from the dashboard.
    ok, _msg, _deg = captured["reauth_provider"]()
    assert ok is True

    # 3. Still expired (login not finished): no recovery yet.
    captured["provider"]()
    assert calls == []

    # 4. Credentials refresh -> auth flips to valid: recovery fires exactly once.
    _write_creds(creds_path, now, expired=False)
    captured["provider"]()
    assert calls == [1]

    # 5. A further poll, still valid: must not fire again.
    captured["provider"]()
    assert calls == [1]
    # The pane is torn down as part of cleanup.
    assert "crr-reauth" in fake_tmux.kill_session_calls


# --------------------------------------------------------------------------
# An abandoned reauth times out (#94). Before this, a reauth nobody finished
# left `_reauth_active` True for the life of the web process: every later
# attempt answered "already in progress" and its tmux session stayed.
# --------------------------------------------------------------------------

_REAUTH_PANE = (
    "If the browser didn't open, visit: "
    "https://claude.com/cai/oauth/authorize?code=true&client_id=FAKE\n"
)


def _expired_reauth_web(tmp_path, monkeypatch, fake_tmux):
    """A `crr web` whose host login reads expired, on a clock the test
    moves. Returns (captured, clock): set ``clock[0]`` to move time."""
    captured = _web_captured(monkeypatch, tmp_path, fake_tmux)
    start = 1_700_000_000.0
    clock = [start]
    creds_path = tmp_path / ".credentials.json"
    # Expired for the whole test, however far the clock is moved.
    _write_creds(creds_path, start, expired=True)
    monkeypatch.setattr(cli, "_credentials_path", lambda _cfg: creds_path)
    monkeypatch.setattr("time.time", lambda: clock[0])
    return captured, clock


def test_reauth_timeout_default_is_ten_minutes():
    assert cfg.Config().get("reauth_timeout_seconds") == 600


def test_an_abandoned_reauth_times_out_on_a_later_poll(tmp_path, monkeypatch, capsys):
    fake_tmux = FakeReauthTmux(capture_output=_REAUTH_PANE)
    captured, clock = _expired_reauth_web(tmp_path, monkeypatch, fake_tmux)
    t0 = clock[0]

    assert captured["reauth_provider"]()[0] is True
    kills_at_start = len(fake_tmux.kill_session_calls)

    # Inside the window nothing changes: the URL is served and a second
    # attempt is still refused.
    clock[0] = t0 + 599
    assert captured["provider"]()["auth_reauth_url"] is not None
    ok, msg, _deg = captured["reauth_provider"]()
    assert ok is False and "already in progress" in msg.lower()
    assert len(fake_tmux.kill_session_calls) == kills_at_start
    capsys.readouterr()

    # Past it, the next poll gives the flow up: the pane is closed, the URL
    # is withdrawn, and the skip is said out loud.
    clock[0] = t0 + 601
    payload = captured["provider"]()
    assert payload["auth_reauth_url"] is None
    assert payload["auth_state"] == "expired"
    assert fake_tmux.kill_session_calls[kills_at_start:] == ["crr-reauth"]
    err = capsys.readouterr().err
    assert "reauth abandoned" in err and "600" in err

    # Said once, not on every poll after.
    captured["provider"]()
    assert "reauth abandoned" not in capsys.readouterr().err

    # And a new attempt is accepted.
    ok, _msg, _deg = captured["reauth_provider"]()
    assert ok is True
    assert len(fake_tmux.new_session_calls) == 2


def test_the_payload_says_when_a_reauth_timed_out(tmp_path, monkeypatch):
    """(#94) A modal left open has to be told its sign-in is gone. The state
    stays "timed_out" on later polls, so every device showing that modal
    sees it, until a new reauth starts."""
    fake_tmux = FakeReauthTmux(capture_output=_REAUTH_PANE)
    captured, clock = _expired_reauth_web(tmp_path, monkeypatch, fake_tmux)

    assert captured["provider"]()["auth_reauth_state"] == "none"
    assert captured["reauth_provider"]()[0] is True
    assert captured["provider"]()["auth_reauth_state"] == "active"

    clock[0] += 601
    assert captured["provider"]()["auth_reauth_state"] == "timed_out"
    assert captured["provider"]()["auth_reauth_state"] == "timed_out"

    assert captured["reauth_provider"]()[0] is True
    assert captured["provider"]()["auth_reauth_state"] == "active"


def test_a_code_sent_to_a_timed_out_reauth_is_told_why(tmp_path, monkeypatch):
    """(#94) "No reauth in progress" says nothing to someone looking at a
    link and a code box."""
    fake_tmux = FakeReauthTmux(capture_output=_REAUTH_PANE)
    captured, clock = _expired_reauth_web(tmp_path, monkeypatch, fake_tmux)
    assert captured["reauth_provider"]()[0] is True
    clock[0] += 601
    captured["provider"]()

    ok, msg, _deg = captured["reauth_code_provider"]("abc123")
    assert ok is False
    assert "timed out" in msg and "Reauth" in msg
    assert fake_tmux.send_keys_calls == []


def test_a_code_with_no_reauth_ever_started_keeps_the_plain_refusal(tmp_path, monkeypatch):
    captured, _clock = _expired_reauth_web(tmp_path, monkeypatch, FakeReauthTmux())
    ok, msg, _deg = captured["reauth_code_provider"]("abc123")
    assert ok is False and msg == "No reauth in progress"


def test_a_finished_login_reports_no_reauth_state(tmp_path, monkeypatch):
    fake_tmux = FakeReauthTmux(capture_output=_REAUTH_PANE)
    captured, clock = _expired_reauth_web(tmp_path, monkeypatch, fake_tmux)
    monkeypatch.setattr(cli, "_post_reauth_recovery", lambda *a, **kw: None)
    assert captured["provider"]()["auth_state"] == "expired"
    assert captured["reauth_provider"]()[0] is True
    assert captured["provider"]()["auth_reauth_state"] == "active"

    _write_creds(tmp_path / ".credentials.json", clock[0], expired=False)
    payload = captured["provider"]()
    assert payload["auth_state"] == "valid"
    assert payload["auth_reauth_state"] == "none"


def test_a_stale_reauth_does_not_refuse_a_new_one_before_any_poll(tmp_path, monkeypatch):
    """The poll is what normally notices, but an attempt that arrives first
    must not be told "already in progress" about a flow that has timed out."""
    fake_tmux = FakeReauthTmux()
    captured, clock = _expired_reauth_web(tmp_path, monkeypatch, fake_tmux)
    assert captured["reauth_provider"]()[0] is True

    clock[0] += 601
    ok, _msg, _deg = captured["reauth_provider"]()
    assert ok is True
    assert len(fake_tmux.new_session_calls) == 2


def test_a_submitted_code_restarts_the_reauth_clock(tmp_path, monkeypatch):
    """The timeout is for a flow nobody is working on. A code pasted late
    must not have its pane closed while claude is still exchanging it."""
    fake_tmux = FakeReauthTmux(capture_output=_REAUTH_PANE)
    captured, clock = _expired_reauth_web(tmp_path, monkeypatch, fake_tmux)
    t0 = clock[0]
    assert captured["reauth_provider"]()[0] is True
    kills_at_start = len(fake_tmux.kill_session_calls)

    clock[0] = t0 + 500
    assert captured["reauth_code_provider"]("abc123")[0] is True

    clock[0] = t0 + 700          # 700s after the start, 200s after the code
    assert captured["provider"]()["auth_reauth_url"] is not None
    assert len(fake_tmux.kill_session_calls) == kills_at_start

    clock[0] = t0 + 500 + 601    # now the code is the stale one
    assert captured["provider"]()["auth_reauth_url"] is None
    assert fake_tmux.kill_session_calls[kills_at_start:] == ["crr-reauth"]


def test_a_login_that_finished_is_never_counted_as_abandoned(tmp_path, monkeypatch, capsys):
    """Nobody polled for longer than the timeout, and the login succeeded
    meanwhile. The poll that sees both must run the recovery, not drop it."""
    fake_tmux = FakeReauthTmux()
    captured, clock = _expired_reauth_web(tmp_path, monkeypatch, fake_tmux)
    calls = []
    monkeypatch.setattr(cli, "_post_reauth_recovery", lambda *a, **kw: calls.append(1))

    assert captured["provider"]()["auth_state"] == "expired"
    assert captured["reauth_provider"]()[0] is True
    capsys.readouterr()

    clock[0] += 3600
    _write_creds(tmp_path / ".credentials.json", clock[0], expired=False)
    assert captured["provider"]()["auth_state"] == "valid"
    assert calls == [1]
    assert "reauth abandoned" not in capsys.readouterr().err


def test_reauth_timeout_zero_never_gives_up(tmp_path, monkeypatch):
    (tmp_path / "config.toml").write_text("reauth_timeout_seconds = 0\n")
    fake_tmux = FakeReauthTmux(capture_output=_REAUTH_PANE)
    captured, clock = _expired_reauth_web(tmp_path, monkeypatch, fake_tmux)
    assert captured["reauth_provider"]()[0] is True
    kills_at_start = len(fake_tmux.kill_session_calls)

    clock[0] += 30 * 86400
    assert captured["provider"]()["auth_reauth_url"] is not None
    assert len(fake_tmux.kill_session_calls) == kills_at_start
    ok, msg, _deg = captured["reauth_provider"]()
    assert ok is False and "already in progress" in msg.lower()


def test_reauth_timeout_is_read_from_config(tmp_path, monkeypatch):
    (tmp_path / "config.toml").write_text("reauth_timeout_seconds = 30\n")
    fake_tmux = FakeReauthTmux(capture_output=_REAUTH_PANE)
    captured, clock = _expired_reauth_web(tmp_path, monkeypatch, fake_tmux)
    assert captured["reauth_provider"]()[0] is True

    clock[0] += 29
    assert captured["provider"]()["auth_reauth_url"] is not None
    clock[0] += 2
    assert captured["provider"]()["auth_reauth_url"] is None


def test_a_new_reauth_first_clears_a_pane_left_by_an_earlier_web(tmp_path, monkeypatch):
    """`crr web` restarted in the middle of a reauth forgets the flow, but
    its tmux session lives on, and `tmux new-session` refuses a duplicate
    name. Without clearing it, every later Reauth failed with "is tmux
    installed?" until someone killed the session by hand on the host."""
    order = []

    class _Recording(FakeReauthTmux):
        def kill_session(self, name):
            order.append(("kill", name))
            # No such session is the normal case, and real tmux fails on it.
            raise subprocess.CalledProcessError(1, ["tmux", "kill-session"])

        def new_detached_session(self, name, cwd, argv):
            order.append(("new", name))
            super().new_detached_session(name, cwd, argv)

    captured = _web_captured(monkeypatch, tmp_path, _Recording())
    ok, _msg, _deg = captured["reauth_provider"]()
    assert ok is True
    assert order == [("kill", "crr-reauth"), ("new", "crr-reauth")]


# --------------------------------------------------------------------------
# `_post_reauth_recovery` / `_do_kick` — the post-reauth sweep fired from
# `provider()` on the expired -> valid transition (tested above through
# `_post_reauth_recovery` being called). Exercised directly here, mirroring
# `tests/test_revive_bridge.py`'s fakes for `_kick_dropped_bridges`: a fake
# boot/probe/controller decide classifier + reachability, `ops.reopen` and
# `_do_kick` are monkeypatched so no real process is ever touched.
# --------------------------------------------------------------------------

def test_post_reauth_recovery_resets_counters_reopens_crashed_kicks_unreachable(tmp_path, monkeypatch):
    """Resets EVERY claude-bearing session's kick counters (an attempt cap
    exhausted while auth was expired must not block recovery), reopens the
    CRASHED session, and kicks the LIVE-and-unreachable-and-idle one — but
    leaves a LIVE-and-unreachable-but-BUSY session alone
    (`reachability.may_kick`), same guard `_kick_dropped_bridges` uses to
    avoid destroying work in flight."""
    from crr.adapters import session_state, transcript_source
    from crr.core import bridge_kicks, ops
    from crr.core.flags import FlagStore

    sd = tmp_path
    store = JournalStore(sd)
    archive = ArchiveStore(sd)
    flags = FlagStore(sd)
    _BOOT = "current-boot"

    sid_crashed = "8a1b2c3d-0000-4a6b-8c7d-9e0f1a2b3c4d"
    sid_kicked = "8a1b2c3d-0001-4a6b-8c7d-9e0f1a2b3c4d"
    sid_reachable = "8a1b2c3d-0002-4a6b-8c7d-9e0f1a2b3c4d"
    sid_busy = "8a1b2c3d-0003-4a6b-8c7d-9e0f1a2b3c4d"

    def _write(pid, sid, boot_id):
        store.write(new_entry(
            pid=pid, cwd="/home/u/project", host="tmux", shell="zsh",
            boot_id=boot_id, now="2026-08-21T00:00:00Z",
            claude={"session_id": sid, "sid_source": "injected",
                    "started": "2026-08-21T00:00:00Z",
                    "skip_permissions": False}))

    _write(1001, sid_crashed, "a-previous-boot")  # boot mismatch -> CRASHED
    _write(1002, sid_kicked, _BOOT)               # LIVE, unreachable, idle
    _write(1003, sid_reachable, _BOOT)            # LIVE, reachable
    _write(1004, sid_busy, _BOOT)                 # LIVE, unreachable, busy

    class _Boot:
        def current(self):
            return _BOOT

    class _Probe:
        def is_alive(self, pid):
            return True

        def has_controlling_tty(self, pid):
            return True

        def claude_pids(self, pids):
            return {p: [p + 5000] for p in pids}  # the state files' claude pids

    class _Controller:
        def resume_session_ids(self):
            return set()

        def claude_groups(self, pid):
            return [pid + 5000]  # arbitrary claude pgid, distinct from the shell pid

    states = {
        sid_kicked: session_state.SessionState(
            pid=1002 + 5000, bridge_session_id=None, field_present=True,
            status="idle", waiting_for=""),
        sid_reachable: session_state.SessionState(
            pid=1003 + 5000, bridge_session_id="some-bridge-id", field_present=True,
            status="idle", waiting_for=""),
        sid_busy: session_state.SessionState(
            pid=1004 + 5000, bridge_session_id=None, field_present=True,
            status="busy", waiting_for=""),
    }
    monkeypatch.setattr(session_state, "read_all", lambda: states)
    monkeypatch.setattr(cli, "_tab_spawner", lambda config, **k: (None, False))

    # Idle session at a clean boundary (assistant-end, long idle) → eligible.
    monkeypatch.setattr(transcript_source, "read_takeover_signal",
                         lambda sid, home=None: {"mtime": 0.0, "tail_kind": "assistant-end"})
    # time.time() - 0.0 >> default idle_window (20s), so ready_to_take_over → True.

    reset_sids = []
    monkeypatch.setattr(bridge_kicks.KickHistoryStore, "reset",
                         lambda self, sid, now=None: reset_sids.append(sid))

    reopened_pids = []

    def fake_reopen(*a, **kw):
        reopened_pids.append(a[7])  # (store, archive, tmux, controller, flags, boot, probe, pid, now)
        return ops.OpResult(True, "reopened")
    monkeypatch.setattr(ops, "reopen", fake_reopen)

    kicked_pids = []
    monkeypatch.setattr(cli, "_do_kick", lambda entry, *a, **kw: kicked_pids.append(entry["pid"]))

    # Never read the real ~/.claude/history.jsonl (#167).
    monkeypatch.setattr(cli.transcript_source.RealExitLog, "last_exits", lambda self: {})
    cli._post_reauth_recovery(
        store, archive, _Boot(), _Probe(), _Controller(), flags,
        cfg.Config(), sd, tmux_spawner=None,
    )

    assert set(reset_sids) == {sid_crashed, sid_kicked, sid_reachable, sid_busy}
    assert reopened_pids == [1001]
    assert kicked_pids == [1002]


def test_post_reauth_recovery_leaves_a_running_conversation_alone(tmp_path, monkeypatch):
    # (#153) This path reopens with nobody watching, so nobody chose a second
    # copy. The sweep skips while auth is expired, so sessions pile up here.
    from crr.adapters import session_state
    from crr.core import ops
    from crr.core.flags import FlagStore

    store = JournalStore(tmp_path)
    sid = "8a1b2c3d-0000-4a6b-8c7d-9e0f1a2b3c4d"
    store.write(new_entry(
        pid=1001, cwd="/home/u/project", host="tmux", shell="zsh",
        boot_id="a-previous-boot", now="2026-08-21T00:00:00Z",
        claude={"session_id": sid, "sid_source": "injected",
                "started": "2026-08-21T00:00:00Z", "skip_permissions": False}))

    class _Boot:
        def current(self):
            return "current-boot"

    class _Probe:
        def is_alive(self, pid):
            return True

        def has_controlling_tty(self, pid):
            return True

    class _Controller:
        def resume_session_ids(self):
            return {sid}

    monkeypatch.setattr(session_state, "read_all", lambda: {})
    monkeypatch.setattr(cli, "_tab_spawner", lambda config, **k: (None, False))
    reopened = []
    monkeypatch.setattr(ops, "reopen", lambda *a, **kw: reopened.append(a[7]))

    # Never read the real ~/.claude/history.jsonl (#167).
    monkeypatch.setattr(cli.transcript_source.RealExitLog, "last_exits", lambda self: {})
    cli._post_reauth_recovery(
        store, ArchiveStore(tmp_path), _Boot(), _Probe(), _Controller(),
        FlagStore(tmp_path), cfg.Config(), tmp_path, tmux_spawner=None,
    )

    assert reopened == []


def test_post_reauth_recovery_leaves_an_exited_conversation_closed(tmp_path, monkeypatch):
    # (#167) The user ended it with /exit; a reauth is no reason to bring it back.
    from crr.adapters import session_state, transcript_source
    from crr.core import ops
    from crr.core.flags import FlagStore

    store = JournalStore(tmp_path)
    sid = "8a1b2c3d-0000-4a6b-8c7d-9e0f1a2b3c4d"
    store.write(new_entry(
        pid=1001, cwd="/home/u/project", host="tmux", shell="zsh",
        boot_id="a-previous-boot", now="2026-08-21T00:00:00Z",
        claude={"session_id": sid, "sid_source": "injected",
                "started": "2026-08-21T00:00:00Z", "skip_permissions": False}))

    class _Boot:
        def current(self):
            return "current-boot"

    class _Probe:
        def is_alive(self, pid):
            return True

        def has_controlling_tty(self, pid):
            return True

    class _Controller:
        def resume_session_ids(self):
            return set()

    monkeypatch.setattr(session_state, "read_all", lambda: {})
    monkeypatch.setattr(cli, "_tab_spawner", lambda config, **k: (None, False))
    opened = datetime(2026, 8, 21, tzinfo=timezone.utc).timestamp()  # the entry's `updated`
    exits = {sid: opened + 200}
    monkeypatch.setattr(transcript_source.RealExitLog, "last_exits", lambda self: exits)
    monkeypatch.setattr(transcript_source.RealTranscriptSource, "last_turn",
                        lambda self, s: opened + 100)
    reopened = []
    monkeypatch.setattr(ops, "reopen", lambda *a, **kw: reopened.append(a[7]))

    def recover():
        cli._post_reauth_recovery(
            store, ArchiveStore(tmp_path), _Boot(), _Probe(), _Controller(),
            FlagStore(tmp_path), cfg.Config(), tmp_path, tmux_spawner=None,
        )

    recover()
    assert reopened == []

    # Used again after that /exit: it comes back.
    exits[sid] = opened + 50
    recover()
    assert reopened == [1001]

    # Exited after its last turn, but opened again since: it comes back too.
    monkeypatch.setattr(transcript_source.RealTranscriptSource, "last_turn",
                        lambda self, s: opened - 100)
    exits[sid] = opened - 50
    recover()
    assert reopened == [1001, 1001]


def test_post_reauth_recovery_skips_idle_session_mid_turn(tmp_path, monkeypatch):
    """An idle session whose transcript tail is mid-turn (not at an
    ``assistant-end`` boundary) must NOT be kicked by recovery — mirroring
    the same two-signal corroboration that ``_kick_dropped_bridges`` uses
    (``takeover.ready_to_take_over``). Without this guard, a long
    non-streaming completion could be SIGTERM'd mid-output."""
    from crr.adapters import session_state, transcript_source
    from crr.core import bridge_kicks, ops
    from crr.core.flags import FlagStore

    sd = tmp_path
    store = JournalStore(sd)
    archive = ArchiveStore(sd)
    flags = FlagStore(sd)
    _BOOT = "current-boot"

    sid_idle_midturn = "8a1b2c3d-0010-4a6b-8c7d-9e0f1a2b3c4d"

    store.write(new_entry(
        pid=2001, cwd="/home/u/project", host="tmux", shell="zsh",
        boot_id=_BOOT, now="2026-08-21T00:00:00Z",
        claude={"session_id": sid_idle_midturn, "sid_source": "injected",
                "started": "2026-08-21T00:00:00Z",
                "skip_permissions": False}))

    class _Boot:
        def current(self):
            return _BOOT

    class _Probe:
        def is_alive(self, pid):
            return True

        def has_controlling_tty(self, pid):
            return True

        def claude_pids(self, pids):
            return {p: [p + 5000] for p in pids}  # the state files' claude pids

    class _Controller:
        def resume_session_ids(self):
            return set()

        def claude_groups(self, pid):
            return [pid + 5000]

    states = {
        sid_idle_midturn: session_state.SessionState(
            pid=2001 + 5000, bridge_session_id=None, field_present=True,
            status="idle", waiting_for=""),
    }
    monkeypatch.setattr(session_state, "read_all", lambda: states)
    monkeypatch.setattr(cli, "_tab_spawner", lambda config, **k: (None, False))

    # Transcript tail is mid-turn — ready_to_take_over will return False.
    monkeypatch.setattr(transcript_source, "read_takeover_signal",
                         lambda sid, home=None: {"mtime": 0.0, "tail_kind": "mid-turn"})

    monkeypatch.setattr(bridge_kicks.KickHistoryStore, "reset",
                         lambda self, sid, now=None: None)

    kicked_pids = []
    monkeypatch.setattr(cli, "_do_kick", lambda entry, *a, **kw: kicked_pids.append(entry["pid"]))

    # Never read the real ~/.claude/history.jsonl (#167).
    monkeypatch.setattr(cli.transcript_source.RealExitLog, "last_exits", lambda self: {})
    cli._post_reauth_recovery(
        store, archive, _Boot(), _Probe(), _Controller(), flags,
        cfg.Config(), sd, tmux_spawner=None,
    )

    # The idle mid-turn session must NOT be kicked.
    assert kicked_pids == []


def test_post_reauth_recovery_deduplicates_kicks_across_duplicate_sid_entries(
        tmp_path, monkeypatch):
    """#96: Two LIVE journal entries sharing a `session_id` (`duplicate_group`)
    share one state file and transcript, so without `kicked_sids` dedup
    `_post_reauth_recovery` kicks both entries in one sweep."""
    from crr.adapters import session_state, transcript_source
    from crr.core import bridge_kicks
    from crr.core.flags import FlagStore

    sd = tmp_path
    store = JournalStore(sd)
    archive = ArchiveStore(sd)
    flags = FlagStore(sd)
    _BOOT = "current-boot"
    sid = "8a1b2c3d-0096-4a6b-8c7d-9e0f1a2b3c4d"

    for pid in (2001, 2002):
        store.write(new_entry(
            pid=pid, cwd="/home/u/project", host="tmux", shell="zsh",
            boot_id=_BOOT, now="2026-08-21T00:00:00Z",
            claude={"session_id": sid, "sid_source": "injected",
                    "started": "2026-08-21T00:00:00Z",
                    "skip_permissions": False}))

    class _Boot:
        def current(self):
            return _BOOT

    class _Probe:
        def is_alive(self, pid):
            return True

        def has_controlling_tty(self, pid):
            return True

        def claude_pids(self, pids):
            return {p: [7001] for p in pids}

    class _Controller:
        def resume_session_ids(self):
            return {sid}

    states = {
        sid: session_state.SessionState(
            pid=7001, bridge_session_id=None, field_present=True,
            status="waiting", waiting_for="input needed"),
    }
    monkeypatch.setattr(session_state, "read_all", lambda: states)
    monkeypatch.setattr(cli, "_tab_spawner", lambda config, **k: (None, False))
    monkeypatch.setattr(bridge_kicks.KickHistoryStore, "reset",
                        lambda self, s, now=None: None)
    monkeypatch.setattr(transcript_source.RealExitLog, "last_exits", lambda self: {})

    kicked_pids = []
    monkeypatch.setattr(cli, "_do_kick", lambda entry, *a, **kw: kicked_pids.append(entry["pid"]))

    cli._post_reauth_recovery(
        store, archive, _Boot(), _Probe(), _Controller(), flags,
        cfg.Config(), sd, tmux_spawner=None,
    )

    assert kicked_pids == [2001]


# --------------------------------------------------------------------------
# Dashboard login wiring (spec 2026-08-26, Task 5) — the closures `_cmd_web`
# builds around `dashboard_auth.DashboardAuthStore` and hands to
# `make_web_handler`, captured through `_web_captured` exactly like the
# reauth providers above.
# --------------------------------------------------------------------------

def test_web_host_crash_loop_panel_lists_only_parked_sessions_newest_first(
        tmp_path, monkeypatch):
    captured = _web_captured(monkeypatch, tmp_path)
    archive = ArchiveStore(tmp_path)
    _archive_hcl(archive, 41, _HCL_SIDS[0], at="2026-10-09T12:10:00+00:00")
    _archive_hcl(archive, 42, _HCL_SIDS[1], at="2026-10-09T12:18:00+00:00")
    _archive_hcl(archive, 43, "aaaaaaaa-1111-4111-8111-111111111111", reason="gave-up")
    page = captured["host_crash_loop_provider"]("", 0, 20)
    contracts.validate_host_crash_loop_payload(page)
    assert [r["session_id"] for r in page["rows"]] == [_HCL_SIDS[1], _HCL_SIDS[0]]
    assert page["total"] == 2


def test_web_restore_host_crash_loop_action_restores_the_session(tmp_path, monkeypatch):
    captured = _web_captured(monkeypatch, tmp_path)
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _archive_hcl(archive, 42, _HCL_SIDS[0])
    ok, message, degraded = captured["sid_action_provider"](
        "restore-host-crash-loop", _HCL_SIDS[0])
    assert ok, message
    assert degraded is False
    assert "next pass" in message
    assert (store.read(42)["host_deaths"], store.read(42)["revive_strikes"]) == (0, 0)


def test_auth_enabled_fn_flips_live_after_enable_no_restart_needed(tmp_path, monkeypatch):
    """Enabling login through `dashboard_auth_provider` must be visible to
    `auth_enabled_fn` on the very next call — this is the "live per-request"
    choice (docstring on `make_web_handler`): no service restart to pick up
    a passphrase set from the Settings/bootstrap modal."""
    captured = _web_captured(monkeypatch, tmp_path)

    assert captured["auth_enabled_fn"]() is False

    ok, message = captured["dashboard_auth_provider"](
        {"op": "enable", "passphrase": "x" * 8, "confirm": "x" * 8}
    )
    assert ok is True
    assert message == "Login enabled"
    assert captured["auth_enabled_fn"]() is True


def test_login_provider_sets_cookie_with_expected_attributes(tmp_path, monkeypatch):
    captured = _web_captured(monkeypatch, tmp_path)
    captured["dashboard_auth_provider"](
        {"op": "enable", "passphrase": "x" * 8, "confirm": "x" * 8}
    )

    ok, error, headers = captured["login_provider"]("x" * 8)

    assert ok is True
    assert error == ""
    cookie = headers["Set-Cookie"]
    assert cookie.startswith(f"{dashboard_auth.COOKIE_NAME}=")
    assert "HttpOnly" in cookie
    assert "SameSite=Strict" in cookie
    assert "Path=/" in cookie
    assert "Secure" not in cookie  # loopback/tailnet-only; no TLS termination here
    session_hours = cfg.Config().get("dashboard_session_hours")
    assert f"Max-Age={session_hours * 3600}" in cookie


def test_login_provider_wrong_passphrase_is_rejected_and_rate_limited(tmp_path, monkeypatch):
    captured = _web_captured(monkeypatch, tmp_path)
    captured["dashboard_auth_provider"](
        {"op": "enable", "passphrase": "x" * 8, "confirm": "x" * 8}
    )

    for _ in range(5):
        ok, error, headers = captured["login_provider"]("wrong-pass")
        assert ok is False
        assert error == "Incorrect passphrase"
        assert headers == {}

    # Past the threshold, a wrong passphrase still fails — but now via
    # delay-then-verify, not an early "too many attempts" return (that
    # message promised a wait no timestamp ever enforced). The delay is the
    # only defense, so verification must still happen after sleeping.
    sleeps = []
    monkeypatch.setattr("crr.cli.time.sleep", lambda s: sleeps.append(s))
    ok, error, _headers = captured["login_provider"]("wrong-pass")
    assert ok is False
    assert error == "Incorrect passphrase"
    assert sleeps and sleeps[0] > 0

    # Backoff keeps growing on the rate-limited path too — record_failure()
    # must still run, not be skipped because we're already over threshold.
    ok2, _error2, _headers2 = captured["login_provider"]("wrong-pass")
    assert ok2 is False
    assert sleeps[1] > sleeps[0]


def test_login_provider_correct_passphrase_succeeds_past_rate_limit_threshold(tmp_path, monkeypatch):
    """Regression for the critical finding: once `_failures` reaches 5, the
    ONLY way it ever decreases is `reset()` on a successful verify. An
    early-return "too many attempts" path that skips verification entirely
    would reject the correct passphrase forever (until a service restart) —
    this must not happen; the delay is server-side punishment, not a lockout."""
    captured = _web_captured(monkeypatch, tmp_path)
    captured["dashboard_auth_provider"](
        {"op": "enable", "passphrase": "correct-horse-battery", "confirm": "correct-horse-battery"}
    )

    monkeypatch.setattr("crr.cli.time.sleep", lambda s: None)
    for _ in range(6):
        ok, _error, _headers = captured["login_provider"]("wrong-pass")
        assert ok is False

    ok, error, headers = captured["login_provider"]("correct-horse-battery")
    assert ok is True
    assert error == ""
    assert "Set-Cookie" in headers

    # And the rate limiter is now reset — a subsequent wrong guess is not
    # immediately rate-limited.
    sleeps = []
    monkeypatch.setattr("crr.cli.time.sleep", lambda s: sleeps.append(s))
    ok2, error2, _headers2 = captured["login_provider"]("wrong-again")
    assert ok2 is False
    assert error2 == "Incorrect passphrase"
    assert sleeps == []


def test_login_provider_reset_on_success_clears_rate_limit(tmp_path, monkeypatch):
    captured = _web_captured(monkeypatch, tmp_path)
    captured["dashboard_auth_provider"](
        {"op": "enable", "passphrase": "x" * 8, "confirm": "x" * 8}
    )
    for _ in range(4):
        captured["login_provider"]("wrong-pass")

    ok, _error, _headers = captured["login_provider"]("x" * 8)
    assert ok is True

    # A correct login resets the failure counter — the next wrong guess is
    # NOT immediately rate-limited.
    ok2, error2, _headers2 = captured["login_provider"]("still-wrong")
    assert ok2 is False
    assert error2 == "Incorrect passphrase"


def test_auth_check_round_trips_a_token_issued_by_login_provider(tmp_path, monkeypatch):
    captured = _web_captured(monkeypatch, tmp_path)
    captured["dashboard_auth_provider"](
        {"op": "enable", "passphrase": "x" * 8, "confirm": "x" * 8}
    )
    _ok, _error, headers = captured["login_provider"]("x" * 8)
    cookie = headers["Set-Cookie"]
    token = cookie.split(";")[0].split("=", 1)[1]

    assert captured["auth_check"](token) is True
    assert captured["auth_check"]("garbage") is False


def test_auth_check_fails_closed_when_login_never_enabled(tmp_path, monkeypatch):
    """No signing secret has ever been minted -> every token is invalid,
    never a crash (`signing_secret()` returning None short-circuits)."""
    captured = _web_captured(monkeypatch, tmp_path)
    assert captured["auth_check"]("anything") is False


def test_dashboard_auth_provider_passphrase_error_becomes_ok_false_not_raise(tmp_path, monkeypatch):
    """PassphraseError (bad current passphrase, mismatch, too short) must
    come back as (False, message) — NOT propagate — so `web.handle_request`
    emits the {"ok": false, "message": ...} JSON contract the Settings/
    bootstrap modal JS parses with `r.json()`, rather than a plain-text 400
    that would throw in the browser."""
    captured = _web_captured(monkeypatch, tmp_path)
    captured["dashboard_auth_provider"](
        {"op": "enable", "passphrase": "x" * 8, "confirm": "x" * 8}
    )

    ok, message = captured["dashboard_auth_provider"](
        {"op": "change", "current": "wrong", "new": "y" * 8, "confirm": "y" * 8}
    )
    assert ok is False
    assert "incorrect" in message.lower()

    # "enable" is now guarded against overwriting an already-enabled login
    # (Finding 2) — disable first so this exercises the short-passphrase
    # validation on a fresh "enable", not the "already enabled" guard.
    captured["dashboard_auth_provider"]({"op": "disable", "current": "x" * 8})
    ok2, message2 = captured["dashboard_auth_provider"](
        {"op": "enable", "passphrase": "short", "confirm": "short"}
    )
    assert ok2 is False
    assert "8" in message2


def test_dashboard_auth_provider_enable_rejected_when_already_enabled(tmp_path, monkeypatch):
    """An already-authenticated client (e.g. a stolen but still-valid
    session cookie) POSTing {"op": "enable", ...} must not be able to
    silently overwrite the passphrase and signing secret without proving
    knowledge of the current passphrase — that would lock the real owner
    out of every open session. "change" is the only way to rotate once
    login is on."""
    captured = _web_captured(monkeypatch, tmp_path)
    ok, _msg = captured["dashboard_auth_provider"](
        {"op": "enable", "passphrase": "original-pass", "confirm": "original-pass"}
    )
    assert ok is True

    ok2, message2 = captured["dashboard_auth_provider"](
        {"op": "enable", "passphrase": "attacker-pass", "confirm": "attacker-pass"}
    )
    assert ok2 is False
    assert "already enabled" in message2.lower()

    # The original passphrase must still work — it was never overwritten.
    ok3, _error3, _headers3 = captured["login_provider"]("original-pass")
    assert ok3 is True


def test_dashboard_auth_provider_disable_transitions_straight_to_opted_out(tmp_path, monkeypatch):
    """Disabling IS opting out (state-machine fix, spec 2026-08-26
    revision): `disable()` must also set bootstrap_dismissed=True, or the
    user who just authenticated to turn login off would land back in
    UNDECIDED and be immediately re-blocked by the setup gate on their very
    next request — turning "disable" into a self-lockout."""
    captured = _web_captured(monkeypatch, tmp_path)
    captured["dashboard_auth_provider"](
        {"op": "enable", "passphrase": "x" * 8, "confirm": "x" * 8}
    )
    assert captured["bootstrap_state_fn"]()["login_enabled"] is True

    ok, _msg = captured["dashboard_auth_provider"]({"op": "disable", "current": "x" * 8})
    assert ok is True
    state = captured["bootstrap_state_fn"]()
    assert state["login_enabled"] is False
    assert state["bootstrap_dismissed"] is True


def test_dashboard_auth_provider_dismiss_bootstrap_from_undecided(tmp_path, monkeypatch):
    captured = _web_captured(monkeypatch, tmp_path)
    assert captured["bootstrap_state_fn"]()["bootstrap_dismissed"] is False

    ok, _msg = captured["dashboard_auth_provider"]({"op": "dismiss-bootstrap"})
    assert ok is True
    assert captured["bootstrap_state_fn"]()["bootstrap_dismissed"] is True


def test_logout_provider_clears_the_cookie(tmp_path, monkeypatch):
    captured = _web_captured(monkeypatch, tmp_path)
    headers = captured["logout_provider"]()
    cookie = headers["Set-Cookie"]
    assert cookie.startswith(f"{dashboard_auth.COOKIE_NAME}=;")
    assert "Max-Age=0" in cookie


def test_auth_enabled_fn_is_true_when_store_is_corrupt(tmp_path, monkeypatch):
    """Fail-closed revision (user decision 2026-08-26, replacing the
    original fail-open spec): a corrupt `dashboard_auth.json` must activate
    the gate, not disable it — `auth_enabled_fn` is `login_enabled() OR
    is_corrupt()`."""
    (tmp_path / dashboard_auth.FILENAME).write_text("not json")
    captured = _web_captured(monkeypatch, tmp_path)
    assert captured["auth_enabled_fn"]() is True


def test_auth_enabled_fn_is_false_when_store_is_absent(tmp_path, monkeypatch):
    """Regression for state 1 (fresh install / upgrade): no file at all
    must NOT trip the corrupt-store gate."""
    captured = _web_captured(monkeypatch, tmp_path)
    assert captured["auth_enabled_fn"]() is False


def test_auth_check_returns_false_when_store_is_corrupt(tmp_path, monkeypatch):
    (tmp_path / dashboard_auth.FILENAME).write_text("not json")
    captured = _web_captured(monkeypatch, tmp_path)
    assert captured["auth_check"]("anything") is False


def test_login_provider_reports_corrupt_store_before_verifying(tmp_path, monkeypatch):
    """A login attempt against a corrupt store must surface the real
    reason — not "Incorrect passphrase" — and must not touch the rate
    limiter (it's not a guess, so no `record_failure`, no sleep)."""
    (tmp_path / dashboard_auth.FILENAME).write_text("not json")
    captured = _web_captured(monkeypatch, tmp_path)

    sleeps = []
    monkeypatch.setattr("crr.cli.time.sleep", lambda s: sleeps.append(s))
    ok, error, headers = captured["login_provider"]("anything")

    assert ok is False
    assert error == (
        "Auth store is corrupted — repair or delete dashboard_auth.json on the server."
    )
    assert headers == {}
    assert sleeps == []


def test_login_provider_reports_not_configured_on_a_fresh_store(tmp_path, monkeypatch):
    """UNDECIDED/OPTED_OUT (spec 2026-08-26 revision): no passphrase has
    ever been set, so `POST /api/login` must say so — not fall through to
    `verify()` (which would fail against a nonexistent hash and misreport
    as "Incorrect passphrase") — and, like the corrupt-store case above,
    this isn't a guessed passphrase: it must not touch the rate limiter
    (no `record_failure`, no `sleep`) or a fresh install's first mistyped
    login attempt would already be burning rate-limit budget."""
    captured = _web_captured(monkeypatch, tmp_path)  # no enable(), no corrupt

    sleeps = []
    monkeypatch.setattr("crr.cli.time.sleep", lambda s: sleeps.append(s))
    ok, error, headers = captured["login_provider"]("anything")

    assert ok is False
    assert error == "Login not configured"
    assert headers == {}
    assert sleeps == []


def test_bootstrap_state_fn_reports_login_enabled_true_when_corrupt(tmp_path, monkeypatch):
    """Corrupt must not show the bootstrap prompt: the front end shows it
    only when `login_enabled === false && bootstrap_dismissed === false`
    (page.html). The gate already blocks /api/sessions regardless, but the
    reported state must not accidentally invite bootstrap."""
    (tmp_path / dashboard_auth.FILENAME).write_text("not json")
    captured = _web_captured(monkeypatch, tmp_path)
    state = captured["bootstrap_state_fn"]()
    assert state["login_enabled"] is True


def test_auth_enabled_cannot_reach_handle_request_without_a_live_auth_check(tmp_path, monkeypatch):
    """Obligation from the Task 4 review: `auth_enabled=True` must never
    reach `web.handle_request` alongside `auth_check=None` (that combination
    silently fails open there). `make_web_handler` closes this at the one
    choke point every request passes through — prove it end to end over a
    real socket rather than trusting the wiring by inspection."""
    import threading
    import urllib.request
    from http.server import ThreadingHTTPServer

    payload = {"contract": 1, "sessions": []}
    handler = cli.make_web_handler(
        lambda: payload, {"localhost", "127.0.0.1"}, (".ts.net",),
        auth_enabled_fn=lambda: True,  # login IS enabled...
        auth_check=None,               # ...but no way to validate a cookie
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/sessions",
                                     headers={"Host": "localhost"})
        with urllib.request.urlopen(req, timeout=5) as r:
            # Must NOT fail open to a login page / 401 — falls back to
            # ungated (same as auth_enabled_fn absent entirely), which is a
            # deliberately narrow, documented degradation, not a crash.
            assert r.status == 200
    finally:
        server.shutdown()
        server.server_close()


# --------------------------------------------------------------------------
# Dashboard login state machine (spec 2026-08-26 revision: default-secure
# bootstrap — auth is opt-out, not opt-in). Four states — UNDECIDED,
# OPTED_OUT, ENABLED, CORRUPT — driven end to end through the real
# `_cmd_web` closures (`_web_captured`) and `web.handle_request`
# (`_dispatch_web`), with a real `DashboardAuthStore` on `tmp_path`.
# --------------------------------------------------------------------------

_JSON_HDR = {"Content-Type": "application/json"}


class TestDashboardLoginStateMachine:
    def test_fresh_install_serves_the_setup_page_not_the_dashboard(self, tmp_path, monkeypatch):
        captured = _web_captured(monkeypatch, tmp_path)
        resp = _dispatch_web(captured, "GET", "/")
        assert resp.status == 200
        assert b"Secure this dashboard" in resp.body
        assert b'id="sessions"' not in resp.body

    def test_fresh_install_blocks_the_api(self, tmp_path, monkeypatch):
        captured = _web_captured(monkeypatch, tmp_path)
        resp = _dispatch_web(captured, "GET", "/api/sessions")
        assert resp.status == 401
        assert json.loads(resp.body) == {"error": "unauthorized"}

    def test_fresh_install_exempts_version_and_pwa_assets(self, tmp_path, monkeypatch):
        captured = _web_captured(monkeypatch, tmp_path)
        for path in ("/api/version", "/manifest.webmanifest", "/sw.js"):
            resp = _dispatch_web(captured, "GET", path)
            assert resp.status == 200, path

    def test_enable_unauthenticated_transitions_to_enabled(self, tmp_path, monkeypatch):
        captured = _web_captured(monkeypatch, tmp_path)
        resp = _dispatch_web(
            captured, "POST", "/api/dashboard-auth", headers=_JSON_HDR,
            body=json.dumps({"op": "enable", "passphrase": "x" * 8, "confirm": "x" * 8}).encode(),
        )
        assert resp.status == 200
        assert json.loads(resp.body)["ok"] is True

        # Subsequent unauthenticated request now sees the LOGIN page, not
        # the setup page — the state transitioned all the way to ENABLED,
        # live, with no service restart.
        resp2 = _dispatch_web(captured, "GET", "/")
        assert resp2.status == 200
        assert b"Secure this dashboard" not in resp2.body
        assert b"passphrase" in resp2.body.lower()
        assert b"Log in" in resp2.body

        resp3 = _dispatch_web(captured, "GET", "/api/sessions")
        assert resp3.status == 401

    def test_dismiss_bootstrap_transitions_to_opted_out(self, tmp_path, monkeypatch):
        captured = _web_captured(monkeypatch, tmp_path)
        resp = _dispatch_web(
            captured, "POST", "/api/dashboard-auth", headers=_JSON_HDR,
            body=json.dumps({"op": "dismiss-bootstrap"}).encode(),
        )
        assert resp.status == 200
        assert json.loads(resp.body)["ok"] is True

        # OPTED_OUT: the gate is off entirely — exactly today's disabled
        # behavior, dashboard open.
        resp2 = _dispatch_web(captured, "GET", "/")
        assert resp2.status == 200
        assert b'id="sessions"' in resp2.body
        assert b"Secure this dashboard" not in resp2.body

        resp3 = _dispatch_web(captured, "GET", "/api/sessions")
        assert resp3.status == 200

    def test_undecided_rejects_change_and_disable_explicitly(self, tmp_path, monkeypatch):
        captured = _web_captured(monkeypatch, tmp_path)
        for op, extra in [
            ("change", {"current": "x", "new": "y" * 8, "confirm": "y" * 8}),
            ("disable", {"current": "x"}),
        ]:
            resp = _dispatch_web(
                captured, "POST", "/api/dashboard-auth", headers=_JSON_HDR,
                body=json.dumps({"op": op, **extra}).encode(),
            )
            assert resp.status == 400, op
            body = json.loads(resp.body)
            assert body["ok"] is False, op

        # Neither rejected op touched the store: it's still UNDECIDED, and
        # "enable" still works afterward.
        resp = _dispatch_web(captured, "GET", "/")
        assert b"Secure this dashboard" in resp.body

    def test_corrupt_store_blocks_setup_ops_and_fails_closed(self, tmp_path, monkeypatch):
        (tmp_path / dashboard_auth.FILENAME).write_text("not json")
        captured = _web_captured(monkeypatch, tmp_path)

        # Setup ops must NOT be reachable — a corrupt store must not be
        # overwritable remotely, even via the op an UNDECIDED first-visitor
        # could otherwise use unauthenticated.
        resp = _dispatch_web(
            captured, "POST", "/api/dashboard-auth", headers=_JSON_HDR,
            body=json.dumps({"op": "enable", "passphrase": "x" * 8, "confirm": "x" * 8}).encode(),
        )
        assert resp.status == 401

        resp2 = _dispatch_web(
            captured, "POST", "/api/dashboard-auth", headers=_JSON_HDR,
            body=json.dumps({"op": "dismiss-bootstrap"}).encode(),
        )
        assert resp2.status == 401

        # GET / fails closed exactly as today: the login page, never the
        # setup page (which would invite "fixing" the corrupt store).
        resp3 = _dispatch_web(captured, "GET", "/")
        assert resp3.status == 200
        assert b"Secure this dashboard" not in resp3.body
        assert b"passphrase" in resp3.body.lower()

        resp4 = _dispatch_web(captured, "GET", "/api/sessions")
        assert resp4.status == 401

    def test_authenticated_disable_serves_dashboard_not_setup_page_next(self, tmp_path, monkeypatch):
        """disable() -> bootstrap_dismissed=True (OPTED_OUT), end to end: an
        authenticated disable must not dump the user back into UNDECIDED and
        re-block the dashboard on their very next request."""
        captured = _web_captured(monkeypatch, tmp_path)
        _dispatch_web(
            captured, "POST", "/api/dashboard-auth", headers=_JSON_HDR,
            body=json.dumps({"op": "enable", "passphrase": "x" * 8, "confirm": "x" * 8}).encode(),
        )
        login_resp = _dispatch_web(
            captured, "POST", "/api/login", headers=_JSON_HDR,
            body=json.dumps({"passphrase": "x" * 8}).encode(),
        )
        assert login_resp.status == 200
        cookie_value = login_resp.headers["Set-Cookie"].split(";")[0]

        resp = _dispatch_web(
            captured, "POST", "/api/dashboard-auth",
            headers={**_JSON_HDR, "Cookie": cookie_value},
            body=json.dumps({"op": "disable", "current": "x" * 8}).encode(),
        )
        assert resp.status == 200
        assert json.loads(resp.body)["ok"] is True

        # Next request (no cookie needed — the gate is off now): dashboard,
        # not the setup page.
        resp2 = _dispatch_web(captured, "GET", "/")
        assert resp2.status == 200
        assert b'id="sessions"' in resp2.body
        assert b"Secure this dashboard" not in resp2.body

    def test_disable_clears_credential_material_old_passphrase_no_longer_logs_in(
        self, tmp_path, monkeypatch,
    ):
        """Security-hygiene fix: once disabled, the old passphrase must not
        still work against `/api/login` — that would be a live, rate-limited
        oracle for a passphrase the user believes they turned off, and it
        would mint a real (if useless) session cookie. After disable, a
        login attempt with the old passphrase must get the same "Login not
        configured" answer as a fresh install, and no Set-Cookie."""
        captured = _web_captured(monkeypatch, tmp_path)
        _dispatch_web(
            captured, "POST", "/api/dashboard-auth", headers=_JSON_HDR,
            body=json.dumps({"op": "enable", "passphrase": "x" * 8, "confirm": "x" * 8}).encode(),
        )
        login_resp = _dispatch_web(
            captured, "POST", "/api/login", headers=_JSON_HDR,
            body=json.dumps({"passphrase": "x" * 8}).encode(),
        )
        cookie_value = login_resp.headers["Set-Cookie"].split(";")[0]

        disable_resp = _dispatch_web(
            captured, "POST", "/api/dashboard-auth",
            headers={**_JSON_HDR, "Cookie": cookie_value},
            body=json.dumps({"op": "disable", "current": "x" * 8}).encode(),
        )
        assert json.loads(disable_resp.body)["ok"] is True

        resp = _dispatch_web(
            captured, "POST", "/api/login", headers=_JSON_HDR,
            body=json.dumps({"passphrase": "x" * 8}).encode(),
        )
        assert resp.status == 401
        assert json.loads(resp.body) == {"error": "Login not configured"}
        assert "Set-Cookie" not in resp.headers


def test_do_kick_records_the_attempt_even_when_ops_kick_raises(tmp_path, monkeypatch):
    """`_do_kick` must count the attempt even on an exception — same
    reasoning as `_kick_dropped_bridges`'s own `finally`: a silently
    uncounted attempt would let a later sweep retry with no memory of this
    one, reopening the restart-loop hole the attempt cap exists to close."""
    from crr.core import bridge_kicks, ops
    from crr.core.flags import FlagStore

    sd = tmp_path
    store = JournalStore(sd)
    flags = FlagStore(sd)
    kick_store = bridge_kicks.KickHistoryStore(sd)
    sid = "8a1b2c3d-0000-4a6b-8c7d-9e0f1a2b3c4d"
    entry = {"pid": 42, "claude": {"session_id": sid}}

    def boom(*a, **kw):
        raise RuntimeError("boom")

    monkeypatch.setattr(ops, "kick", boom)
    with pytest.raises(RuntimeError):
        cli._do_kick(entry, kick_store, cfg.Config(), boot=None, probe=None,
                     controller=None, flags=flags, store=store)

    assert kick_store.attempts(sid) == 1


def test_status_human_says_restored_not_the_raw_parked_enum(tmp_path, monkeypatch, capsys):
    """One state, one word, on every surface.

    `parked` is the contract value; `restored` is what a human is told. The
    dashboard already renames it, so without this the text CLI and the
    dashboard describe the same session with two different words — the exact
    kind of surface-dependent inconsistency Phase 0 exists to remove.
    """
    from crr.adapters import state_dir, tmux
    from crr.core.journal import JournalStore, new_entry

    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    sid = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
    JournalStore(tmp_path).write(new_entry(
        pid=999999, cwd="/home/u/p", host="tmux", shell="bash",
        boot_id="a-previous-boot", now="2026-01-01T00:00:00+00:00",
        tmux_session="crr-8a1b2c3d",
        claude={"session_id": sid, "sid_source": "injected",
                "started": "2026-01-01T00:00:00+00:00",
                "skip_permissions": False}))

    class FakeTmux:
        def available(self): return True
        def list_sessions(self): return {"crr-8a1b2c3d"}
        def attached_sessions(self): return set()  # parked, not reopened

    monkeypatch.setattr(tmux, "RealTmux", lambda *a, **k: FakeTmux())
    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "[restored]" in out
    assert "[parked]" not in out


def test_revive_passes_the_flag_store_so_close_actually_sticks(tmp_path, monkeypatch):
    # [#58] The reviver can only honour a close flag if the CLI hands it one.
    # Without this wiring the fix is inert in the only place it runs.
    seen = {}

    def spy(*a, **kw):
        seen["flags"] = kw.get("flags")
        from crr.core.reviver import RevivalOutcome
        return RevivalOutcome([], [], [])

    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.reviver, "revive_crashed", spy)
    _headless_tabs(monkeypatch)
    monkeypatch.setattr(cli.tmux, "RealTmux",
                        lambda *a, **k: type("T", (), {"available": lambda s: True, "attached_sessions": lambda s: set()})())
    assert cli.main(["revive"]) == 0
    assert seen["flags"] is not None, "revive ran without a flag store"


def test_revive_passes_a_tab_spawner_so_a_kicked_session_comes_back_visible(
    tmp_path, monkeypatch
):
    # [#62] The reviver can only open the tab if the CLI hands it a spawner.
    # Without this wiring the fix is inert in the only place it runs.
    seen = {}

    def spy(*a, **kw):
        seen["tab_spawner"] = kw.get("tab_spawner")
        from crr.core.reviver import RevivalOutcome
        return RevivalOutcome([], [], [])

    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.reviver, "revive_crashed", spy)
    monkeypatch.setattr(cli, "_tab_spawner", lambda config, **k: ("SPAWNER", True))
    monkeypatch.setattr(cli.tmux, "RealTmux",
                        lambda *a, **k: type("T", (), {"available": lambda s: True, "attached_sessions": lambda s: set()})())
    assert cli.main(["revive"]) == 0
    assert seen["tab_spawner"] == "SPAWNER"


def test_reachability_matches_a_tmux_revived_session_via_the_live_snapshot(tmp_path, monkeypatch):
    """A tmux-revived session journals the CLAUDE process, not a parent shell.

    `_child_groups` returns `[shell_pgid]` for that shape (#58), so the LIVE
    snapshot matches it. The probe must model that — an earlier version of
    this test faked `{pid: []}`, which cannot tell "claude with no children"
    from "this pid does not exist", and so licensed a match on dead pids.
    """
    from crr.adapters import session_state, state_dir
    from crr.core.journal import JournalStore, new_entry

    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    sid = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
    JournalStore(tmp_path).write(new_entry(
        pid=1960, cwd="/home/u/p", host="tmux", shell="bash",
        boot_id="b", now="2026-01-01T00:00:00+00:00", tmux_session="crr-x",
        claude={"session_id": sid, "sid_source": "injected",
                "started": "2026-01-01T00:00:00+00:00",
                "skip_permissions": False}))

    class LiveClaudeLeadsItsGroup:
        def claude_pids(self, pids): return {p: [p] for p in pids}

    state = session_state.SessionState(
        pid=1960, bridge_session_id=None, field_present=True,
        status="idle", waiting_for="")
    got = cli._reachability_by_sid(
        JournalStore(tmp_path).scan().entries, LiveClaudeLeadsItsGroup(),
        cfg.Config(), read_session_state=lambda: {sid: state})
    assert got[sid] == ("unreachable", "")


def test_a_dead_pid_state_file_never_licenses_a_claim(tmp_path, monkeypatch):
    """The defect this replaced: after a reboot a revived session's journaled
    pid is dead, but its state file survives with the SAME pid and sid.

    Matching on pid equality alone checked nothing about liveness, so the
    card asserted `reachable` — and "waiting on you" — about a process that
    no longer existed. On this machine that was 13 of 17 cards for the 76
    minutes between boot and the reviver running (adversarial review
    2026-08-10).
    """
    from crr.adapters import session_state, state_dir
    from crr.core.journal import JournalStore, new_entry

    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    sid = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
    JournalStore(tmp_path).write(new_entry(
        pid=999999, cwd="/home/u/p", host="tmux", shell="bash",
        boot_id="an-old-boot", now="2026-01-01T00:00:00+00:00", tmux_session="crr-x",
        claude={"session_id": sid, "sid_source": "injected",
                "started": "2026-01-01T00:00:00+00:00",
                "skip_permissions": False}))

    class PidIsGone:
        def claude_pids(self, pids): return {p: [] for p in pids}

    stale = session_state.SessionState(
        pid=999999, bridge_session_id="session_from_before_the_reboot",
        field_present=True, status="waiting", waiting_for="permission prompt")
    got = cli._reachability_by_sid(
        JournalStore(tmp_path).scan().entries, PidIsGone(), cfg.Config(),
        read_session_state=lambda: {sid: stale})
    # The invariant is "no positive claim and no leaked state", not a
    # particular container shape: an explicit `unknown` is as honest as an
    # absent key, and `assemble_sessions` reads both the same way.
    assert got[sid] == ("unknown", ""), \
        "a dead pid's stale file must license neither a verdict nor waiting_for"


# --- shim-side conflict block (#48) ---------------------------------------
#
# The card warning reports a second agent after it exists. This refuses to
# create one. Only the explicit-sid resume path can be checked — a fresh
# launch gets a brand-new sid (no conflict possible) and `--continue`
# resolves its sid inside claude, after the point crr could intervene.

def _seed_conflict(tmp_path, sid):
    store = JournalStore(tmp_path)
    for pid in (1687, 1957):
        store.write(new_entry(pid=pid, cwd="/p", host="tmux", shell="fish",
                              boot_id="B", now=_NOW_STR,
                              claude={"session_id": sid, "sid_source": "injected",
                                      "started": _NOW_STR,
                                      "skip_permissions": False}))
    return store


_NOW_STR = "2026-08-10T00:00:00Z"
_CSID = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"


def test_conflict_check_is_silent_and_clear_when_nothing_else_owns_the_sid(
    tmp_path, monkeypatch, capsys
):
    # ONE existing owner is already a conflict — the shim is about to add a
    # second. "Clear to launch" means nothing is running on this sid at all,
    # which is the normal case: a crashed conversation being resumed.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    _seed_conflict(tmp_path, _CSID)
    monkeypatch.setattr(cli.process_probe, "PsProcessProbe",
                        lambda t: type("P", (), {"claude_pids":
                                                 lambda s, pids: {1687: [], 1957: []}})())
    assert cli.main(["conflict-check", "--sid", _CSID]) == 0
    out = capsys.readouterr()
    assert out.out == "" and out.err == ""


def test_one_existing_owner_already_blocks(tmp_path, monkeypatch, capsys):
    # The case that matters most: you resume from a second terminal a
    # conversation the reviver already has parked.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    _seed_conflict(tmp_path, _CSID)
    monkeypatch.setattr(cli.process_probe, "PsProcessProbe",
                        lambda t: type("P", (), {"claude_pids":
                                                 lambda s, pids: {1957: [1957]}})())
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
    assert cli.main(["conflict-check", "--sid", _CSID]) != 0


def test_conflict_check_aborts_without_a_tty_rather_than_creating_a_second_agent(
    tmp_path, monkeypatch, capsys
):
    # Unattended must never be the path that starts the duplicate.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    _seed_conflict(tmp_path, _CSID)
    monkeypatch.setattr(cli.process_probe, "PsProcessProbe",
                        lambda t: type("P", (), {"claude_pids":
                                                 lambda s, pids: {1687: [11], 1957: [1957]}})())
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
    rc = cli.main(["conflict-check", "--sid", _CSID])
    assert rc != 0
    assert "already live" in capsys.readouterr().err.lower()


def test_conflict_check_kills_the_others_when_the_user_chooses_to(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    _seed_conflict(tmp_path, _CSID)
    monkeypatch.setattr(cli.process_probe, "PsProcessProbe",
                        lambda t: type("P", (), {"claude_pids":
                                                 lambda s, pids: {1687: [11], 1957: [1957]}})())
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda *a: "k")
    closed = []
    monkeypatch.setattr(cli.ops, "close",
                        lambda *a, **k: closed.append(a[5]) or cli.ops.OpResult(True, "closed"))
    assert cli.main(["conflict-check", "--sid", _CSID]) == 0
    assert sorted(closed) == [1687, 1957]


def test_conflict_check_aborts_when_the_user_declines(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    _seed_conflict(tmp_path, _CSID)
    monkeypatch.setattr(cli.process_probe, "PsProcessProbe",
                        lambda t: type("P", (), {"claude_pids":
                                                 lambda s, pids: {1687: [11], 1957: [1957]}})())
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda *a: "a")
    closed = []
    monkeypatch.setattr(cli.ops, "close", lambda *a, **k: closed.append(1))
    assert cli.main(["conflict-check", "--sid", _CSID]) != 0
    assert closed == [], "aborting must not kill anything"


# --- conflict-check --cwd: the `--continue` half of the guard (#68) -------
#
# `--continue` resolves its conversation inside claude, after the shim has
# handed off, so there is no sid to check. crr predicts it the same way
# `claude-resume` already does on this exact path — newest transcript in
# the cwd — and checks that. A prediction can be wrong, which is why the
# refusal names the sid and says where it came from, and why empty input
# still aborts: a bad guess costs a keystroke, never a session.

def _probe_owning(pids_by_owner):
    return lambda t: type("P", (), {"claude_pids":
                                    lambda s, pids: pids_by_owner})()


def test_conflict_check_by_cwd_predicts_the_sid_continue_would_resume(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    set_home(monkeypatch, str(tmp_path / "home"))
    _seed_conflict(tmp_path / "state", _CSID)
    # Two transcripts; the newest is the live one, and it is the one
    # `--continue` picks. The older must not be what gets checked.
    _write_transcript_file(tmp_path / "home", "/p",
                           "11111111-aaaa-4aaa-8aaa-111111111111", mtime=1000)
    _write_transcript_file(tmp_path / "home", "/p", _CSID, mtime=5000)
    monkeypatch.setattr(cli.process_probe, "PsProcessProbe",
                        _probe_owning({1687: [11], 1957: [1957]}))
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
    rc = cli.main(["conflict-check", "--cwd", "/p"])
    assert rc != 0, "a live conversation in this cwd must block --continue"
    err = capsys.readouterr().err
    assert _CSID[:8] in err
    # The user has to be able to spot a wrong prediction before answering,
    # so the message says the sid was derived, not observed.
    assert "newest" in err.lower()


def test_conflict_check_by_cwd_is_clear_when_the_newest_is_not_live(
    tmp_path, monkeypatch, capsys
):
    # An older conversation being live is not this launch's problem:
    # `--continue` is not going to resume it.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    set_home(monkeypatch, str(tmp_path / "home"))
    _seed_conflict(tmp_path / "state", _CSID)
    newest = "22222222-bbbb-4bbb-8bbb-222222222222"
    _write_transcript_file(tmp_path / "home", "/p", _CSID, mtime=1000)
    _write_transcript_file(tmp_path / "home", "/p", newest, mtime=5000)
    monkeypatch.setattr(cli.process_probe, "PsProcessProbe",
                        _probe_owning({1687: [11], 1957: [1957]}))
    assert cli.main(["conflict-check", "--cwd", "/p"]) == 0
    out = capsys.readouterr()
    assert out.out == "" and out.err == ""


def test_conflict_check_by_cwd_is_clear_when_there_is_nothing_to_predict(
    tmp_path, monkeypatch, capsys
):
    # No transcripts here: `--continue` has nothing to resume, so there is
    # nothing to conflict with. Never block on an absence.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    set_home(monkeypatch, str(tmp_path / "home"))
    _seed_conflict(tmp_path / "state", _CSID)
    monkeypatch.setattr(cli.process_probe, "PsProcessProbe",
                        _probe_owning({1687: [11], 1957: [1957]}))
    assert cli.main(["conflict-check", "--cwd", "/nowhere"]) == 0
    out = capsys.readouterr()
    assert out.out == "" and out.err == ""


def test_conflict_check_by_cwd_forces_the_same_choice_as_an_explicit_sid(
    tmp_path, monkeypatch, capsys
):
    # The whole point of #68: --continue is not a softer warning path. Same
    # prompt, same kill, no "carry on anyway".
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    set_home(monkeypatch, str(tmp_path / "home"))
    _seed_conflict(tmp_path / "state", _CSID)
    _write_transcript_file(tmp_path / "home", "/p", _CSID, mtime=5000)
    monkeypatch.setattr(cli.process_probe, "PsProcessProbe",
                        _probe_owning({1687: [11], 1957: [1957]}))
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda *a: "k")
    closed = []
    monkeypatch.setattr(cli.ops, "close",
                        lambda *a, **k: closed.append(a[-1]) or cli.ops.OpResult(True, "closed"))
    assert cli.main(["conflict-check", "--cwd", "/p"]) == 0
    assert closed == [1687, 1957]


def test_conflict_check_by_cwd_aborts_on_empty_input_so_a_bad_guess_is_cheap(
    tmp_path, monkeypatch, capsys
):
    # The load-bearing safety property for a PREDICTED sid: if crr guessed
    # the wrong conversation, hitting Enter must leave everything alone.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    set_home(monkeypatch, str(tmp_path / "home"))
    _seed_conflict(tmp_path / "state", _CSID)
    _write_transcript_file(tmp_path / "home", "/p", _CSID, mtime=5000)
    monkeypatch.setattr(cli.process_probe, "PsProcessProbe",
                        _probe_owning({1687: [11], 1957: [1957]}))
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda *a: "")
    closed = []
    monkeypatch.setattr(cli.ops, "close", lambda *a, **k: closed.append(1))
    assert cli.main(["conflict-check", "--cwd", "/p"]) != 0
    assert closed == [], "a wrong prediction must never cost a session"


def test_conflict_check_needs_something_to_check(capsys):
    # Neither --sid nor --cwd: refuse explicitly rather than silently
    # returning "clear to launch", which would disable the guard.
    rc = cli.main(["conflict-check"])
    assert rc != 0
    assert "--sid" in capsys.readouterr().err


def test_qr_prints_code_and_url(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)

    # Subclass RealTailscale (not a from-scratch fake): this class
    # statement runs before the monkeypatch below rebinds the name, so
    # the base here is still the real class — no recursion. Overriding
    # only the two subprocess seams means __init__(timeout,
    # dashboard_port=...) and advertise_url()/setup_hint() stay
    # production code, exercised as before (Task 6/7, spec 2026-09-02).
    class _FakeTS(cli.tailscale.RealTailscale):
        def status(self):
            return {"Self": {"DNSName": "lovelace.tail3af2d9.ts.net."}}

        def serve_status(self):
            return {"TCP": {"443": {"HTTPS": True}},
                    "Web": {"lovelace.tail3af2d9.ts.net:443": {
                        "Handlers": {"/": {"Proxy": "http://127.0.0.1:8377"}}}}}

    monkeypatch.setattr(cli.tailscale, "RealTailscale", _FakeTS)
    rc = cli.main(["qr"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "https://lovelace.tail3af2d9.ts.net/" in out
    # A QR was rendered above the URL, not just the URL line on its own.
    assert out.count("\n") > 1


def test_qr_degrades_with_hint_when_serve_not_live(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)

    # Subclass RealTailscale — see test_qr_prints_code_and_url for why:
    # keeps __init__/advertise_url()/setup_hint() as production code,
    # overriding only the two subprocess seams (Task 6/7, spec 2026-09-02).
    class _FakeTS(cli.tailscale.RealTailscale):
        def status(self):
            return {"Self": {"DNSName": "lovelace.tail3af2d9.ts.net."}}

        def serve_status(self):
            return None  # serve not configured

    monkeypatch.setattr(cli.tailscale, "RealTailscale", _FakeTS)
    rc = cli.main(["qr"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "tailscale serve" in out           # the hint
    assert "127.0.0.1" in out or "loopback" in out


def test_qr_json_does_not_advertise_a_url_when_serve_holds_another_app(
        tmp_path, monkeypatch, capsys):
    # #199, live 2026-12-01: serve held only an unrelated :3080 handler, yet
    # `crr qr --json` handed out the tailnet URL beside a reachable verdict.
    # No handler on :443 means no URL (the setup hint instead).
    host = "hedylamarr-1.tail3af2d9.ts.net"

    class _FakeTS(cli.tailscale.RealTailscale):
        def status(self):
            return {"Self": {"DNSName": f"{host}."}}

        def serve_status(self):
            return {"TCP": {"3080": {"HTTPS": True}},
                    "Web": {f"{host}:3080": {
                        "Handlers": {"/": {"Proxy": "http://127.0.0.1:3080"}}}}}

    monkeypatch.setattr(cli.tailscale, "RealTailscale", _FakeTS)
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    set_home(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "_dashboard_answers", lambda url, timeout: True)
    rc = cli.main(["qr", "--json"])
    payload = json.loads(capsys.readouterr().out)
    contracts.validate_qr_payload(payload)
    assert rc == 0
    assert payload["provider"] == "tailscale"
    assert payload["url"] is None
    assert payload["hint"]


# --- reviver hardening (spec 2026-08-29): strike visibility in the CLI ----

def test_revive_prints_strike_counts_and_unresumable(tmp_path, monkeypatch, capsys):
    # A user watching `crr revive` must SEE escalation: which pids climbed
    # to which strike, and which were archived as unresumable — silence
    # here is how the old strike oscillation went unnoticed for weeks.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    _headless_tabs(monkeypatch)

    class _FakeTmux:
        def __init__(self, *a, **k):
            pass

        def available(self):
            return True

        def list_sessions(self):
            return set()

        def attached_sessions(self):
            return set()

        def new_detached_session(self, name, cwd, argv):
            pass

        def session_pid(self, name):
            return None

    monkeypatch.setattr(cli.tmux, "RealTmux", _FakeTmux)
    monkeypatch.setattr(
        cli.reviver, "revive_crashed",
        lambda *a, **k: cli.reviver.RevivalOutcome(
            [42], [], [], unresumable=[7], strike_counts={42: 2}),
    )
    rc = cli.main(["revive"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "strike 2/5" in out          # count over the configured limit
    assert "process died upon revival" in out  # ...why it was struck
    assert "stops reviving at 5" in out  # ...and what will happen at it
    assert "unresumable" in out and "[7]" in out


def test_rescue_check_shows_strikes_on_restored_sessions(tmp_path, monkeypatch, capsys):
    # The boot-time restore is where the user actually sees zombie tabs
    # open; a session carrying strikes must say so on its restore line.
    _rescue_check_setup(monkeypatch, tmp_path,
                        [{"pid": 42, "revive_strikes": 2},
                         {"pid": 43, "revive_strikes": 0}])
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    class _FakeTab:
        def available(self):
            return True

    monkeypatch.setattr(cli, "_tab_spawner", lambda config, **k: (_FakeTab(), True))

    def fake_reopen(store, archive, tmux_spawner, controller, flags, boot, probe,
                    pid, now, *, grace, remote_control, tab_spawner, tabs_expected,
                    crr_bin=None, tab_health=None, restart=True):
        return SimpleNamespace(ok=True, degraded=False, message=f"restarted crr-{pid}")

    monkeypatch.setattr(cli.ops, "reopen", fake_reopen)

    rc = cli.main(["rescue-check"])
    assert rc == 0
    out = capsys.readouterr().out
    lines = {l.split(" ")[1].removeprefix("crr-"): l for l in out.splitlines()
             if l.startswith("restarted")}
    assert "strike 2/5" in lines["42"]
    assert "process died upon revival" in lines["42"]
    assert "stops reviving at 5" in lines["42"]
    assert "strike" not in lines["43"]  # zero strikes stays clean


def test_status_line_shows_strikes_when_present():
    card = {
        "pid": 42, "sid8": "8a1b2c3d", "state": "parked", "attached": False,
        "cwd": "/home/u/p", "model": "", "duplicate_group": None,
        "sid_source": "injected", "revive_strikes": 2,
    }
    line = cli._status_line(card)
    assert "strike 2/5 — process died upon revival" in line


def test_status_line_omits_strikes_at_zero():
    card = {
        "pid": 42, "sid8": "8a1b2c3d", "state": "live", "attached": False,
        "cwd": "/home/u/p", "model": "", "duplicate_group": None,
        "sid_source": "injected", "revive_strikes": 0,
    }
    assert "strike" not in cli._status_line(card)


def test_revive_wires_transcripts_and_attached_into_the_sweep(tmp_path, monkeypatch):
    # The hardening is dormant unless the composition root passes the real
    # TranscriptSource and the attached-session set — a forgotten wire-up
    # silently reverts to eternal revival, so this pin is load-bearing.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    _headless_tabs(monkeypatch)

    class _FakeTmux:
        def __init__(self, *a, **k):
            pass

        def available(self):
            return True

        def list_sessions(self):
            return set()

        def attached_sessions(self):
            return {"crr-attached"}

        def new_detached_session(self, name, cwd, argv):
            pass

        def session_pid(self, name):
            return None

    monkeypatch.setattr(cli.tmux, "RealTmux", _FakeTmux)
    seen = {}

    def fake_revive(*a, **k):
        seen.update(k)
        return cli.reviver.RevivalOutcome([], [], [])

    monkeypatch.setattr(cli.reviver, "revive_crashed", fake_revive)
    rc = cli.main(["revive"])
    assert rc == 0
    assert isinstance(seen.get("transcripts"), cli.transcript_source.RealTranscriptSource)
    assert seen.get("attached") == {"crr-attached"}


# --- crr tunnel (spec 2026-09-02) -----------------------------------------

class _FakeTunnelProvider:
    def __init__(self, name="cloudflare", health_state="up",
                 url="https://crr.example.com/", start_ok=True):
        self._name, self._state, self._url = name, health_state, url
        self._start_ok = start_ok
        self.started_with = None
        self.stopped = False

    def name(self):
        return self._name

    def available(self):
        return True

    def start(self, port):
        self.started_with = port
        return (self._start_ok, "started" if self._start_ok else "missing prereqs")

    def stop(self):
        self.stopped = True
        return True, "stopped"

    def health(self):
        from crr.core.ports import TunnelHealth
        return TunnelHealth(self._state, f"fake {self._state}")

    def advertise_url(self):
        return self._url

    def setup_hint(self):
        return "run the setup"


def test_tunnel_action_provider_up_down(tmp_path, monkeypatch):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    fake = _FakeTunnelProvider()
    monkeypatch.setattr(cli, "_tunnel_provider", lambda config, sel, dashboard_port=None: fake)
    result = cli._tunnel_action(cli.cfg.Config(), tmp_path, "up")
    assert result["ok"] is True
    assert fake.started_with == cli.cfg.DEFAULTS["dashboard_port"]
    assert "tunnel" in result
    cli.contracts.validate_tunnel_payload(result["tunnel"])   # nested payload is contracted
    result = cli._tunnel_action(cli.cfg.Config(), tmp_path, "down")
    assert result["ok"] is True and fake.stopped


def test_tunnel_action_provider_none_refuses(tmp_path, monkeypatch):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli, "_tunnel_provider", lambda config, sel, dashboard_port=None: None)
    result = cli._tunnel_action(cli.cfg.Config(), tmp_path, "up")
    assert result["ok"] is False and "none" in result["message"]


def test_tunnel_up_starts_active_provider_and_prints_url(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    set_home(monkeypatch, tmp_path)   # no installed crr-web unit to read a port from
    fake = _FakeTunnelProvider()
    monkeypatch.setattr(cli, "_tunnel_provider", lambda config, sel, dashboard_port=None: fake)
    rc = cli.main(["tunnel", "up"])
    out = capsys.readouterr().out
    assert rc == 0
    assert fake.started_with == cli.cfg.DEFAULTS["dashboard_port"]
    assert "https://crr.example.com/" in out


def test_tunnel_up_refusal_prints_message_and_exits_2(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    fake = _FakeTunnelProvider(start_ok=False)
    monkeypatch.setattr(cli, "_tunnel_provider", lambda config, sel, dashboard_port=None: fake)
    rc = cli.main(["tunnel", "up"])
    err = capsys.readouterr().err
    assert rc == 2
    assert "missing prereqs" in err


def test_tunnel_status_reports_provider_health_and_url(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    fake = _FakeTunnelProvider(health_state="down", url=None)
    monkeypatch.setattr(cli, "_tunnel_provider", lambda config, sel, dashboard_port=None: fake)
    rc = cli.main(["tunnel", "status"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "cloudflare" in out and "down" in out


def test_tunnel_down_stops_provider(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    fake = _FakeTunnelProvider()
    monkeypatch.setattr(cli, "_tunnel_provider", lambda config, sel, dashboard_port=None: fake)
    rc = cli.main(["tunnel", "down"])
    assert rc == 0
    assert fake.stopped


def test_tunnel_none_provider_says_so(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    (tmp_path / "x").mkdir()  # ensure tmp_path usable as sd
    monkeypatch.setattr(cli, "_tunnel_provider", lambda config, sel, dashboard_port=None: None)
    rc = cli.main(["tunnel", "status"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "none" in out


def test_tunnel_settings_override_reaches_selection(tmp_path, monkeypatch):
    # The GUI-written override must actually flow into selection: write
    # provider=cloudflare into the settings store, then check the resolver.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    from crr.core import settings as settings_mod
    settings_mod.SettingsStore(tmp_path).write_tunnel(
        provider="cloudflare", cloudflare_tunnel_name="crr",
        cloudflare_hostname="crr.example.com")
    sel = cli._tunnel_selection(cli.cfg.Config(), tmp_path)
    assert sel.provider == "cloudflare"
    assert sel.hostname == "crr.example.com"
    assert sel.origin == "override"


def _write_bad_tunnel_provider(tmp_path):
    # SettingsStore.write_tunnel() validates against TUNNEL_PROVIDERS and
    # would refuse "ngrok" outright — writing the store file directly is
    # the honest way to simulate a hand-edited/corrupted override that
    # reaches tunnel.select() unvalidated. read_tunnel()'s _normalize_tunnel
    # only filters non-string/empty values, so a non-empty bogus string
    # like "ngrok" passes through untouched and select() raises ValueError.
    (tmp_path / "settings.json").write_text(json.dumps(
        {"v": 1, "sessions": {}, "tunnel": {"provider": "ngrok"}}), encoding="utf-8")


def test_tunnel_unknown_provider_exits_2(tmp_path, monkeypatch, capsys):
    # Drives the REAL selection path end-to-end (no _tunnel_selection /
    # _tunnel_provider patching) so the ValueError -> stderr + rc 2 branch
    # in _cmd_tunnel is actually exercised, not just compile-checked.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    _write_bad_tunnel_provider(tmp_path)
    rc = cli.main(["tunnel", "status"])
    err = capsys.readouterr().err
    assert rc == 2
    assert "ngrok" in err


def test_tunnel_settings_provider_payload_end_to_end(tmp_path, monkeypatch):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    fake = _FakeTunnelProvider(name="tailscale", health_state="up",
                               url="https://x.ts.net/")
    monkeypatch.setattr(cli, "_tunnel_provider", lambda config, sel, dashboard_port=None: fake)
    payload = cli._tunnel_payload(cli.cfg.Config(), tmp_path)
    cli.contracts.validate_tunnel_payload(payload)
    assert payload["provider"] == "tailscale"
    assert payload["health"] == "up"
    assert payload["url"] == "https://x.ts.net/"


def test_machines_provider_cloudflare_shows_self_url(tmp_path, monkeypatch):
    # Spec: "with provider cloudflare it shows only this machine's URL" —
    # Cloudflare has no peer concept, so the launcher lists just this host.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    from crr.core import settings as settings_mod
    settings_mod.SettingsStore(tmp_path).write_tunnel(
        provider="cloudflare", cloudflare_tunnel_name="crr",
        cloudflare_hostname="crr.example.com")
    fake = _FakeTunnelProvider(name="cloudflare", url="https://crr.example.com/")
    monkeypatch.setattr(cli, "_tunnel_provider", lambda config, sel, dashboard_port=None: fake)
    payload = cli._machines_payload(cli.cfg.Config(), tmp_path)
    cli.contracts.validate_machines_payload(payload)
    (row,) = payload["machines"]
    assert row["url"] == "https://crr.example.com/"
    assert row["is_self"] is True


def test_machines_provider_tailscale_path_unchanged(tmp_path, monkeypatch):
    # The tailnet path predates this task's extraction into a module-level
    # _machines_payload — this locks that plan_launcher() still gets the
    # real status/tag/self-dnsname wiring the old inline closure body had.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)

    class _FakeTailscale:
        def __init__(self, timeout, dashboard_port=8377):
            pass

        def status(self):
            return {
                "Self": {"HostName": "self-host", "DNSName": "self.tailnet.ts.net.",
                         "Online": True, "Tags": ["tag:crr"], "OS": "linux"},
                "Peer": {},
            }

    monkeypatch.setattr(cli.tailscale, "RealTailscale", _FakeTailscale)
    payload = cli._machines_payload(cli.cfg.Config(), tmp_path)
    cli.contracts.validate_machines_payload(payload)
    (row,) = payload["machines"]
    assert row["name"] == "self-host"
    assert row["url"] == "https://self.tailnet.ts.net/"
    assert row["is_self"] is True


def test_tunnel_payload_never_raises_on_corrupt_override(tmp_path, monkeypatch):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    _write_bad_tunnel_provider(tmp_path)  # helper exists since slice 1
    payload = cli._tunnel_payload(cli.cfg.Config(), tmp_path)
    cli.contracts.validate_tunnel_payload(payload)
    assert payload["provider"] == "invalid"
    assert payload["origin"] == "override"
    assert payload["health"] == "unknown"
    assert "ngrok" in payload["health_detail"]


def test_tunnel_payload_corrupt_config_default_reports_origin_configured(tmp_path, monkeypatch):
    # The bad value can also come from config.toml itself, with no settings-
    # store override at all — origin must name THAT source, not "override"
    # (review fix: _tunnel_payload previously hardcoded "override" here even
    # though the override field reads back None).
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    config = cli.cfg.Config(overrides={"tunnel_provider": "ngrok"})
    payload = cli._tunnel_payload(config, tmp_path)
    cli.contracts.validate_tunnel_payload(payload)
    assert payload["provider"] == "invalid"
    assert payload["origin"] == "configured"
    assert payload["override"] is None


def test_tunnel_payload_reports_override_fields_separately(tmp_path, monkeypatch):
    # Effective values and override values are different answers: the page
    # needs both (override seeds the field, effective/config feeds the
    # placeholder). Unset override -> None, never "".
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    fake = _FakeTunnelProvider(name="cloudflare", url="https://cfg.example.com/")
    monkeypatch.setattr(cli, "_tunnel_provider", lambda config, sel, dashboard_port=None: fake)
    config = cli.cfg.Config(overrides={"tunnel_provider": "cloudflare",
                                       "cloudflare_tunnel_name": "cfg-name",
                                       "cloudflare_hostname": "cfg.example.com"})
    payload = cli._tunnel_payload(config, tmp_path)
    assert payload["override_tunnel_name"] is None
    assert payload["override_hostname"] is None
    assert payload["cloudflare_tunnel_name"] == "cfg-name"  # effective, unchanged
    from crr.core import settings as settings_mod
    settings_mod.SettingsStore(tmp_path).write_tunnel(
        provider="cloudflare", cloudflare_tunnel_name="ovr-name")
    payload = cli._tunnel_payload(config, tmp_path)
    assert payload["override_tunnel_name"] == "ovr-name"
    assert payload["override_hostname"] is None
    assert payload["cloudflare_tunnel_name"] == "ovr-name"


def test_tunnel_payload_provider_none_health_none(tmp_path, monkeypatch):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    from crr.core import settings as settings_mod
    settings_mod.SettingsStore(tmp_path).write_tunnel(provider="none")
    payload = cli._tunnel_payload(cli.cfg.Config(), tmp_path)
    assert payload["provider"] == "none" and payload["health"] == "none"


def test_tunnel_status_names_the_other_provider_when_it_is_also_up(
        tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    active = _FakeTunnelProvider(name="cloudflare")
    other = _FakeTunnelProvider(name="tailscale", health_state="up")

    def pick(config, sel, dashboard_port=None):
        return active if sel.provider == "cloudflare" else other

    monkeypatch.setattr(cli, "_tunnel_provider", pick)
    from crr.core import settings as settings_mod
    settings_mod.SettingsStore(tmp_path).write_tunnel(
        provider="cloudflare", cloudflare_tunnel_name="crr",
        cloudflare_hostname="crr.example.com")
    rc = cli.main(["tunnel", "status"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "tailscale is also up" in out


def test_tunnel_status_with_none_still_names_a_live_provider(tmp_path, monkeypatch, capsys):
    # Switching to "none" is exactly when a still-serving tunnel is most
    # deceptive — status must name it rather than say nothing is running.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    live = _FakeTunnelProvider(name="cloudflare", health_state="up")

    def pick(config, sel, dashboard_port=None):
        return None if sel.provider == "none" else live

    monkeypatch.setattr(cli, "_tunnel_provider", pick)
    from crr.core import settings as settings_mod
    settings_mod.SettingsStore(tmp_path).write_tunnel(provider="none")
    rc = cli.main(["tunnel", "status"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "cloudflare is also up" in out


# --- crr qr follows the active tunnel provider (spec 2026-09-02) -----------

def test_qr_uses_active_tunnel_provider_url(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    fake = _FakeTunnelProvider(url="https://crr.example.com/")
    monkeypatch.setattr(cli, "_tunnel_provider", lambda config, sel, dashboard_port=None: fake)
    rc = cli.main(["qr"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "https://crr.example.com/" in out


def test_qr_falls_back_to_provider_setup_hint(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    fake = _FakeTunnelProvider(url=None)
    monkeypatch.setattr(cli, "_tunnel_provider", lambda config, sel, dashboard_port=None: fake)
    rc = cli.main(["qr"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "run the setup" in out          # provider.setup_hint()
    assert "127.0.0.1" in out              # loopback line survives


def test_qr_provider_none_prints_loopback_only(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli, "_tunnel_provider", lambda config, sel, dashboard_port=None: None)
    rc = cli.main(["qr"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "127.0.0.1" in out


def test_qr_unknown_provider_exits_2(tmp_path, monkeypatch, capsys):
    # Same real-path drive as test_tunnel_unknown_provider_exits_2, for the
    # twin ValueError -> stderr + rc 2 branch in _cmd_qr.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    _write_bad_tunnel_provider(tmp_path)
    rc = cli.main(["qr"])
    err = capsys.readouterr().err
    assert rc == 2
    assert "ngrok" in err


# --- crr qr --json (#161) ---------------------------------------------------

def _qr_json(monkeypatch, tmp_path, capsys, *, provider, reachable=True,
             probe_seen=None):
    """Run `crr qr --json` with a fake provider and a stubbed dashboard probe."""
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    set_home(monkeypatch, tmp_path)       # no installed crr-web unit unless a test writes one

    def fake_probe(url, timeout):
        if probe_seen is not None:
            probe_seen.append((url, timeout))
        return reachable

    monkeypatch.setattr(cli, "_dashboard_answers", fake_probe)
    monkeypatch.setattr(cli, "_tunnel_provider",
                        lambda config, sel, dashboard_port=None: provider)
    rc = cli.main(["qr", "--json"])
    return rc, capsys.readouterr()


def test_qr_json_with_an_advertised_url(monkeypatch, tmp_path, capsys):
    fake = _FakeTunnelProvider(url="https://crr.example.com/")
    seen = []
    rc, cap = _qr_json(monkeypatch, tmp_path, capsys, provider=fake, probe_seen=seen)
    payload = json.loads(cap.out)
    contracts.validate_qr_payload(payload)
    assert rc == 0
    assert payload["provider"] == "cloudflare"
    assert payload["url"] == "https://crr.example.com/"
    assert payload["hint"] is None          # a hint only when there is no url
    assert payload["degraded"] is False
    port = cfg.DEFAULTS["dashboard_port"]
    assert payload["loopback_url"] == f"http://127.0.0.1:{port}/"
    assert payload["dashboard_reachable"] is True
    # The probe asks the loopback dashboard's version endpoint, within the
    # configured interop timeout.
    assert seen == [(f"http://127.0.0.1:{port}/api/version",
                     cfg.DEFAULTS["interop_timeout_seconds"])]
    assert cap.err == ""
    assert "\u2588" not in cap.out          # no terminal QR mixed into the JSON


def test_qr_json_without_a_tunnel(monkeypatch, tmp_path, capsys):
    fake = _FakeTunnelProvider(url=None)
    rc, cap = _qr_json(monkeypatch, tmp_path, capsys, provider=fake)
    payload = json.loads(cap.out)
    contracts.validate_qr_payload(payload)
    assert rc == 0
    assert payload["url"] is None
    assert payload["hint"]                  # the setup hint is what the tray shows instead
    assert payload["loopback_url"].startswith("http://127.0.0.1:")


def test_qr_json_with_the_provider_none(monkeypatch, tmp_path, capsys):
    rc, cap = _qr_json(monkeypatch, tmp_path, capsys, provider=None)
    payload = json.loads(cap.out)
    contracts.validate_qr_payload(payload)
    assert rc == 0
    assert (payload["provider"], payload["url"], payload["hint"]) == (None, None, None)


def test_qr_json_reports_an_unreachable_dashboard(monkeypatch, tmp_path, capsys):
    fake = _FakeTunnelProvider(url="https://crr.example.com/")
    rc, cap = _qr_json(monkeypatch, tmp_path, capsys, provider=fake, reachable=False)
    payload = json.loads(cap.out)
    contracts.validate_qr_payload(payload)
    assert rc == 0
    assert payload["dashboard_reachable"] is False


def test_qr_json_loopback_url_uses_the_installed_port(monkeypatch, tmp_path, capsys):
    _install_web_unit(tmp_path, 8377)
    (tmp_path / "config.toml").write_text("dashboard_port = 9000\n", encoding="utf-8")
    seen = []
    rc, cap = _qr_json(monkeypatch, tmp_path, capsys,
                       provider=_FakeTunnelProvider(url=None), probe_seen=seen)
    payload = json.loads(cap.out)
    assert rc == 0
    assert payload["loopback_url"] == "http://127.0.0.1:8377/"
    assert seen[0][0] == "http://127.0.0.1:8377/api/version"
    assert "dashboard_port is 9000 in settings but the installed dashboard uses 8377" in cap.err


def test_qr_text_loopback_line_uses_the_installed_port(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    set_home(monkeypatch, tmp_path)
    _install_web_unit(tmp_path, 8377)
    (tmp_path / "config.toml").write_text("dashboard_port = 9000\n", encoding="utf-8")
    monkeypatch.setattr(cli, "_tunnel_provider",
                        lambda config, sel, dashboard_port=None: _FakeTunnelProvider(url=None))
    rc = cli.main(["qr"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "http://127.0.0.1:8377/  (loopback only)" in out


class _RaisingProvider(_FakeTunnelProvider):
    def advertise_url(self):
        raise RuntimeError("tailscale exploded")

    def setup_hint(self):
        raise RuntimeError("no hint either")


def test_qr_json_survives_a_provider_error(monkeypatch, tmp_path, capsys):
    rc, cap = _qr_json(monkeypatch, tmp_path, capsys,
                       provider=_RaisingProvider(name="tailscale"))
    payload = json.loads(cap.out)
    contracts.validate_qr_payload(payload)
    assert rc == 0
    assert payload["provider"] == "tailscale"
    assert payload["url"] is None and payload["hint"] is None
    assert payload["degraded"] is True      # a null url here may not mean "no tunnel"
    assert "tailscale exploded" in cap.err and "no hint either" in cap.err
    assert "Traceback" not in cap.err


def test_qr_json_reports_a_degraded_settings_store(monkeypatch, tmp_path, capsys):
    # The tunnel selection falls back to config.toml while settings.json can't
    # be read, so the provider shown may not be the one the user picked.
    (tmp_path / "settings.json").write_bytes(b"{not json")
    rc, cap = _qr_json(monkeypatch, tmp_path, capsys,
                       provider=_FakeTunnelProvider(url="https://crr.example.com/"))
    payload = json.loads(cap.out)
    contracts.validate_qr_payload(payload)
    assert rc == 0
    assert payload["degraded"] is True
    assert "Traceback" not in cap.err


def test_qr_text_output_is_unchanged_by_the_json_hint_rule(tmp_path, monkeypatch, capsys):
    # M2 nulls the JSON hint when there is a url; the text output never showed
    # a hint next to a url, and still doesn't.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    set_home(monkeypatch, tmp_path)
    fake = _FakeTunnelProvider(url="https://crr.example.com/")
    monkeypatch.setattr(cli, "_tunnel_provider", lambda config, sel, dashboard_port=None: fake)
    assert cli.main(["qr"]) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[-1] == "https://crr.example.com/"
    assert "run the setup" not in out


def test_qr_json_unknown_provider_exits_2(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    _write_bad_tunnel_provider(tmp_path)
    rc = cli.main(["qr", "--json"])
    cap = capsys.readouterr()
    assert rc == 2
    assert cap.out == ""
    assert "ngrok" in cap.err


class _FakeResponse:
    def __init__(self, status):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _stub_opener(monkeypatch, behavior):
    """Replace the probe's HTTP opener; ``behavior(request, timeout)``."""
    class _Opener:
        def open(self, request, timeout=None):
            return behavior(request, timeout)
    monkeypatch.setattr(cli.urllib.request, "build_opener", lambda *handlers: _Opener())


def test_dashboard_answers_is_true_only_on_http_200(monkeypatch):
    seen = []

    def ok(request, timeout):
        seen.append((request.full_url, timeout))
        return _FakeResponse(200)

    _stub_opener(monkeypatch, ok)
    assert cli._dashboard_answers("http://127.0.0.1:8377/api/version", 3.0) is True
    assert seen == [("http://127.0.0.1:8377/api/version", 3.0)]
    _stub_opener(monkeypatch, lambda r, t: _FakeResponse(204))
    assert cli._dashboard_answers("http://127.0.0.1:8377/api/version", 3.0) is False


@pytest.mark.parametrize("exc", [
    urllib.error.URLError("refused"),
    urllib.error.HTTPError("http://x/", 503, "down", None, None),
    TimeoutError("slow"),
    ConnectionResetError("reset"),
    ValueError("bad url"),
])
def test_dashboard_answers_is_false_on_any_failure(monkeypatch, exc):
    def boom(request, timeout):
        raise exc

    _stub_opener(monkeypatch, boom)
    assert cli._dashboard_answers("http://127.0.0.1:8377/api/version", 3.0) is False


# --- host allowlist admits the Cloudflare hostname (spec 2026-09-02) -------

def test_effective_cloudflare_hostname_joins_allowlist(tmp_path, monkeypatch):
    # The dashboard must accept Host: <cloudflare_hostname> without a
    # manual host_allowlist_extras edit (spec 2026-09-02).
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    from crr.core import settings as settings_mod
    settings_mod.SettingsStore(tmp_path).write_tunnel(
        provider="cloudflare", cloudflare_tunnel_name="crr",
        cloudflare_hostname="CRR.Example.Com")
    allowed = cli._web_allowed_hosts(cli.cfg.Config(), tmp_path)
    assert "crr.example.com" in allowed          # lowercased
    assert "127.0.0.1" in allowed                # baseline intact


def test_web_allowed_hosts_ignores_bad_tunnel_config(tmp_path, monkeypatch):
    # A bad/corrupt tunnel override must never break web startup: selection
    # errors are swallowed here (the tunnel commands report them loudly).
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    _write_bad_tunnel_provider(tmp_path)
    allowed = cli._web_allowed_hosts(cli.cfg.Config(), tmp_path)
    assert "127.0.0.1" in allowed
    assert "localhost" in allowed


# --- reachable-at-boot names the active tunnel's health (spec 2026-09-02) --

def test_reachable_at_boot_reports_tunnel_health_tri_state(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    fake = _FakeTunnelProvider(health_state="unknown")
    monkeypatch.setattr(cli, "_tunnel_provider", lambda config, sel, dashboard_port=None: fake)
    # Boot-facts monkeypatching mirrored (verbatim, minus _load_config —
    # deliberately NOT stubbed: state_dir above already points _load_config
    # at an empty tmp_path, so it returns real cfg.Config() defaults, which
    # is what lets the real (unpatched) _tunnel_selection resolve cleanly)
    # from the nearest existing reachable-at-boot report test,
    # tests/test_boot_adapters.py::test_report_says_headless_when_the_facts_show_it.
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    monkeypatch.setattr(cli.boot_windows, "read_facts",
                        lambda **k: cli.boot_windows.BootFacts(0.0, 39.0, None, True, False))
    rc = cli.main(["reachable-at-boot"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "tunnel: cloudflare — unknown" in out   # unknown stays unknown (F16)


def test_reachable_at_boot_reports_no_tunnel(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli, "_tunnel_provider", lambda config, sel, dashboard_port=None: None)
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    monkeypatch.setattr(cli.boot_windows, "read_facts",
                        lambda **k: cli.boot_windows.BootFacts(0.0, 39.0, None, True, False))
    rc = cli.main(["reachable-at-boot"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "tunnel: none" in out


def test_reachable_at_boot_reports_misconfigured_tunnel_and_still_exits_0(
        tmp_path, monkeypatch, capsys):
    # A bad tunnel override must not turn a report command into a failure —
    # unlike `crr tunnel`/`crr qr` (which exit 2), the boot report keeps
    # reporting everything else and just names the tunnel as misconfigured.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    _write_bad_tunnel_provider(tmp_path)
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    monkeypatch.setattr(cli.boot_windows, "read_facts",
                        lambda **k: cli.boot_windows.BootFacts(0.0, 39.0, None, True, False))
    rc = cli.main(["reachable-at-boot"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "tunnel: misconfigured" in out and "ngrok" in out


# --- user-manager fallback surfacing (2026-09-08 logind/linger outage) ----

def test_doctor_reports_user_manager_fallback_on_linux(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli.systemd, "user_manager_fallback_state", lambda t: "missing")
    rc = cli.main(["doctor"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "user-manager fallback" in out
    assert "crr reachable-at-boot --install" in out  # names the remedy


def test_doctor_user_manager_fallback_unknown_stays_unknown(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli.systemd, "user_manager_fallback_state", lambda t: "unknown")
    rc = cli.main(["doctor"])
    out = capsys.readouterr().out
    assert rc == 0
    # F16: an unreadable probe is neither pass nor failure.
    (line,) = [l for l in out.splitlines() if "user-manager fallback" in l]
    assert "unkn" in line and "state unreadable" in line


# --- linger state in doctor -------------------------------------------------
# `boot_linux.linger_enabled` was written to "confirm linger is actually set"
# and then never called: doctor reported the boot verdict (only knowable after
# a reboot) and the fallback unit, but not the setting both depend on.

def _doctor_linger_line(tmp_path, monkeypatch, capsys, *, system="Linux",
                        linger=None, user="evan"):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.platform, "system", lambda: system)
    monkeypatch.setattr(cli.systemd, "user_manager_fallback_state", lambda t: "installed")
    if user is None:
        monkeypatch.delenv("USER", raising=False)
        monkeypatch.delenv("LOGNAME", raising=False)
    else:
        monkeypatch.setenv("USER", user)
    asked = []

    def fake_linger(name):
        asked.append(name)
        return linger

    monkeypatch.setattr(cli.boot_linux, "linger_enabled", fake_linger)
    assert cli.main(["doctor"]) == 0
    lines = [l for l in capsys.readouterr().out.splitlines() if "] linger" in l]
    return lines, asked


def test_doctor_reports_linger_enabled_on_linux(tmp_path, monkeypatch, capsys):
    lines, asked = _doctor_linger_line(tmp_path, monkeypatch, capsys, linger=True)
    (line,) = lines
    assert "[ok  ]" in line and "enabled" in line
    assert asked == ["evan"]  # asked about THIS user, once


def test_doctor_warns_when_linger_is_off_and_names_the_remedy(tmp_path, monkeypatch, capsys):
    lines, _asked = _doctor_linger_line(tmp_path, monkeypatch, capsys, linger=False)
    (line,) = lines
    assert "[WARN]" in line
    assert "loginctl enable-linger" in line


def test_doctor_linger_unknown_stays_unknown(tmp_path, monkeypatch, capsys):
    # F16: loginctl failing (routine on WSL2 without a logind session) is
    # neither "on" nor "off".
    lines, _asked = _doctor_linger_line(tmp_path, monkeypatch, capsys, linger=None)
    (line,) = lines
    assert "[unkn]" in line and "state unreadable" in line


def test_doctor_linger_is_unknown_without_a_user_name_and_runs_nothing(
        tmp_path, monkeypatch, capsys):
    # No $USER/$LOGNAME: there is no account to ask about, and an empty
    # argument must never reach loginctl.
    lines, asked = _doctor_linger_line(tmp_path, monkeypatch, capsys, linger=True, user=None)
    (line,) = lines
    assert "[unkn]" in line
    assert asked == []


def test_doctor_has_no_linger_line_off_linux(tmp_path, monkeypatch, capsys):
    lines, asked = _doctor_linger_line(tmp_path, monkeypatch, capsys,
                                       system="Darwin", linger=True)
    assert lines == [] and asked == []


def test_reachable_at_boot_install_wsl_also_installs_fallback_unit(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    simulate_wsl_uid(monkeypatch)  # the WSL path reads os.getuid; Windows has none (#133)
    monkeypatch.setattr(cli, "_wsl_distro_and_user", lambda: ("Ubuntu", "evan"))
    monkeypatch.setattr(cli, "_current_tailnet_account", lambda t: None)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda *a: "y")
    ran = []
    monkeypatch.setattr(cli, "_run_commands", lambda cmds, label: ran.extend(cmds) or True)
    rc = cli._reachable_at_boot_install_wsl(cli.cfg.Config())
    out = capsys.readouterr().out
    assert rc == 0
    flat = ["\0".join(map(str, c)) for c in ran]
    assert any("crr-user-manager.service" in f for f in flat), ran
    assert "user-manager fallback" in out  # the prompt/summary names it


def test_reachable_at_boot_uninstall_wsl_also_removes_fallback_unit(tmp_path, monkeypatch):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    ran = []
    monkeypatch.setattr(cli, "_run_commands", lambda cmds, label: ran.extend(cmds) or True)
    rc = cli._reachable_at_boot_uninstall_wsl(cli.cfg.Config())
    assert rc == 0
    flat = ["\0".join(map(str, c)) for c in ran]
    assert any("crr-user-manager.service" in f for f in flat), ran


# --------------------------------------------------------------------------
# Keychain-blind reauth (spec 2026-09-17). The credentials FILE was the only
# auth source, so on every host that keeps its tokens somewhere else — macOS
# login Keychain, a relocated $CLAUDE_CONFIG_DIR, an enterprise gateway —
# `auth_state` could only ever answer "unknown", the dashboard drew no badge,
# and an expired login offered no Reauth button on the one screen a mobile
# user had left. These cover the second source and the path that picks it.
# --------------------------------------------------------------------------

class _StubAuthStatus:
    """An AuthStatusSource returning a fixed answer, counting its calls."""

    def __init__(self, logged_in, detail="stub"):
        from crr.core.ports import AuthStatus
        self._status = AuthStatus(logged_in, detail)
        self.calls = 0

    def available(self):
        return True

    def status(self):
        self.calls += 1
        return self._status


def _creds_file(path, now, *, access_offset_s, refresh_offset_s):
    path.write_text(json.dumps({
        "expiresAt": int((now + access_offset_s) * 1000),
        "refreshTokenExpiresAt": int((now + refresh_offset_s) * 1000),
    }))
    return path


class TestCredentialsPath:
    def test_defaults_to_dot_claude_under_home(self, monkeypatch, tmp_path):
        monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
        monkeypatch.setattr(cli.Path, "home", staticmethod(lambda: tmp_path))
        assert cli._credentials_path(cli.cfg.Config()) == (
            tmp_path / ".claude" / ".credentials.json"
        )

    def test_honours_claude_config_dir(self, monkeypatch, tmp_path):
        """Claude Code relocates its whole config dir via this env var. Reading
        ~/.claude regardless is how CRR went blind on a relocated install."""
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "elsewhere"))
        assert cli._credentials_path(cli.cfg.Config()) == (
            tmp_path / "elsewhere" / ".credentials.json"
        )

    def test_ignores_a_blank_claude_config_dir(self, monkeypatch, tmp_path):
        # An exported-but-empty var must not resolve the file to "/.credentials.json".
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", "   ")
        monkeypatch.setattr(cli.Path, "home", staticmethod(lambda: tmp_path))
        assert cli._credentials_path(cli.cfg.Config()) == (
            tmp_path / ".claude" / ".credentials.json"
        )


class TestResolveAuth:
    def test_healthy_file_does_not_spend_a_subprocess(self, tmp_path, monkeypatch):
        """The probe spawns node. On the overwhelmingly common path — a
        readable, healthy credentials file — it must not run at all."""
        now = 1_700_000_000.0
        creds = _creds_file(tmp_path / "c.json", now,
                            access_offset_s=10 * 86400, refresh_offset_s=30 * 86400)
        monkeypatch.setattr(cli, "_credentials_path", lambda _cfg: creds)
        stub = _StubAuthStatus(False)
        res = cli._resolve_auth(cli.cfg.Config(), now=now, status_source=stub)
        assert res.state == "valid"
        assert res.source == "credentials_file"
        assert stub.calls == 0

    def test_missing_file_consults_the_probe(self, tmp_path, monkeypatch):
        # THE KEYCHAIN CASE: no file at all, and the user is signed out.
        now = 1_700_000_000.0
        monkeypatch.setattr(cli, "_credentials_path",
                            lambda _cfg: tmp_path / "nope.json")
        stub = _StubAuthStatus(False)
        res = cli._resolve_auth(cli.cfg.Config(), now=now, status_source=stub)
        assert res.state == "expired"
        assert res.source == "cli_probe"
        assert stub.calls == 1

    def test_missing_file_and_signed_in_is_valid(self, tmp_path, monkeypatch):
        now = 1_700_000_000.0
        monkeypatch.setattr(cli, "_credentials_path",
                            lambda _cfg: tmp_path / "nope.json")
        res = cli._resolve_auth(cli.cfg.Config(), now=now,
                                status_source=_StubAuthStatus(True))
        assert res.state == "valid"
        assert res.source == "cli_probe"

    def test_missing_file_and_unusable_probe_stays_unknown(self, tmp_path, monkeypatch):
        now = 1_700_000_000.0
        monkeypatch.setattr(cli, "_credentials_path",
                            lambda _cfg: tmp_path / "nope.json")
        res = cli._resolve_auth(cli.cfg.Config(), now=now,
                                status_source=_StubAuthStatus(None))
        assert res.state == "unknown"
        assert res.source == "none"

    def test_expired_file_is_double_checked(self, tmp_path, monkeypatch):
        """A stale .credentials.json on a host that has since moved to the
        Keychain reads as long-expired forever. Left unchecked it pins a
        false badge and suppresses the kick watchdog permanently."""
        now = 1_700_000_000.0
        creds = _creds_file(tmp_path / "c.json", now,
                            access_offset_s=-86400, refresh_offset_s=-86400)
        monkeypatch.setattr(cli, "_credentials_path", lambda _cfg: creds)
        stub = _StubAuthStatus(True)
        res = cli._resolve_auth(cli.cfg.Config(), now=now, status_source=stub)
        assert res.state == "valid"
        assert res.source == "cli_probe"
        assert stub.calls == 1

    def test_expired_file_confirmed_by_the_probe_stays_expired(self, tmp_path, monkeypatch):
        now = 1_700_000_000.0
        creds = _creds_file(tmp_path / "c.json", now,
                            access_offset_s=-86400, refresh_offset_s=-86400)
        monkeypatch.setattr(cli, "_credentials_path", lambda _cfg: creds)
        res = cli._resolve_auth(cli.cfg.Config(), now=now,
                                status_source=_StubAuthStatus(False))
        assert res.state == "expired"
        assert res.source == "credentials_file"

    def test_never_raises_when_the_probe_blows_up(self, tmp_path, monkeypatch):
        """The port promises not to raise, but this sits on the poll path and
        a broken adapter must not take the whole dashboard down with it."""
        now = 1_700_000_000.0
        monkeypatch.setattr(cli, "_credentials_path",
                            lambda _cfg: tmp_path / "nope.json")

        class _Exploding:
            def available(self): return True
            def status(self): raise RuntimeError("boom")

        res = cli._resolve_auth(cli.cfg.Config(), now=now, status_source=_Exploding())
        assert res.state == "unknown"
        assert res.source == "none"


class TestReviveUsesBothAuthSources:
    """`crr revive`'s guard-0 suppression on a host with no credentials file.

    Before the second source this was dead code there: the file read said
    "unknown", "unknown" is not "expired", so every sweep revived sessions
    under a token that could not authenticate and burned a give-up strike
    per pass — on exactly the hosts (macOS Keychain, relocated config,
    gateway) where nothing else would tell the user why.
    """

    def _fake_tmux(self, monkeypatch):
        class _FakeTmux:
            def __init__(self, *a, **k): pass
            def available(self): return True
            def list_sessions(self): return set()
            def attached_sessions(self): return set()
            def new_detached_session(self, name, cwd, argv): pass
            def session_pid(self, name): return None

        monkeypatch.setattr(cli.tmux, "RealTmux", _FakeTmux)

    def _no_watchdog(self, monkeypatch):
        monkeypatch.setattr(cli, "_kick_dropped_bridges", lambda *a, **k: None)

    def test_skips_when_no_file_and_the_probe_says_signed_out(
            self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
        monkeypatch.setattr(cli, "_credentials_path",
                            lambda _cfg: tmp_path / "absent.json")
        monkeypatch.setattr(cli, "_auth_status_source",
                            lambda _cfg: _StubAuthStatus(False))
        self._fake_tmux(monkeypatch)
        self._no_watchdog(monkeypatch)
        revived = []
        monkeypatch.setattr(
            cli.reviver, "revive_crashed",
            lambda *a, **k: revived.append(True) or cli.reviver.RevivalOutcome([], [], []),
        )

        assert cli.main(["revive"]) == 0
        assert revived == [], "no file + signed out must still suppress the pass"
        assert "auth expired" in capsys.readouterr().err

    def test_proceeds_when_a_stale_expired_file_is_contradicted(
            self, tmp_path, monkeypatch, capsys):
        """The mirror risk: a leftover file must not freeze revival forever
        on a host whose real tokens are elsewhere and perfectly healthy."""
        monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
        now = 1_700_000_000.0
        creds = _creds_file(tmp_path / "stale.json", now,
                            access_offset_s=-30 * 86400, refresh_offset_s=-30 * 86400)
        monkeypatch.setattr(cli, "_credentials_path", lambda _cfg: creds)
        monkeypatch.setattr(cli, "_auth_status_source",
                            lambda _cfg: _StubAuthStatus(True))
        monkeypatch.setattr(cli.time, "time", lambda: now)
        self._fake_tmux(monkeypatch)
        self._no_watchdog(monkeypatch)
        _headless_tabs(monkeypatch)  # this pass proceeds, so it reaches the tab probe
        revived = []
        monkeypatch.setattr(
            cli.reviver, "revive_crashed",
            lambda *a, **k: revived.append(True) or cli.reviver.RevivalOutcome([], [], []),
        )

        assert cli.main(["revive"]) == 0
        assert revived == [True], "a live probe must override a stale expired file"
        assert "auth expired" not in capsys.readouterr().err


class TestKickSuppressionUsesBothAuthSources:
    def test_suppressed_when_no_file_and_the_probe_says_signed_out(
            self, tmp_path, capsys):
        """Guard 0 on a keychain host. Without the second source this pass
        ran, kicked live sessions under a dead token, and ate the capped
        attempts that exist to stop exactly that loop."""
        kicked = []
        cli._kick_dropped_bridges(
            [], _FakeBoot(), None, cfg.Config(), cli.settings.SettingsStore(tmp_path),
            JournalStore(tmp_path), tmp_path, None, cli.FlagStore(tmp_path),
            kick=lambda *a, **k: kicked.append(True),
            clock=lambda: 1_700_000_000.0,
            credentials_path=tmp_path / "absent.json",
            auth_status_source=_StubAuthStatus(False),
        )
        assert kicked == []
        err = capsys.readouterr().err
        assert "auth expired" in err
        assert "suppressing auto-kicks" in err

    def test_the_probe_is_not_spent_when_the_watchdog_is_off(self, tmp_path, capsys):
        # (#93) Guard 0 exists to stop kicks. With `remote_control_watch`
        # off there are none to stop, so the step must neither print the
        # suppression line nor spawn `claude auth status` to decide whether
        # to print it — on a keychain host that was one node start per
        # watchdog tick, for nothing.
        status = _StubAuthStatus(False)
        cli._kick_dropped_bridges(
            [], _FakeBoot(), None, cfg.Config({"remote_control_watch": False}),
            cli.settings.SettingsStore(tmp_path),
            JournalStore(tmp_path), tmp_path, None, cli.FlagStore(tmp_path),
            clock=lambda: 1_700_000_000.0,
            credentials_path=tmp_path / "absent.json",
            auth_status_source=status,
        )
        assert status.calls == 0
        assert capsys.readouterr().err == ""

    def test_not_suppressed_when_the_probe_says_signed_in(self, tmp_path, capsys):
        # No file and a healthy login: the guard must not fire. (The pass
        # then finds no entries to look at — what matters here is that
        # guard 0 let it through.)
        cli._kick_dropped_bridges(
            [], _FakeBoot(), None, cfg.Config(), cli.settings.SettingsStore(tmp_path),
            JournalStore(tmp_path), tmp_path, None, cli.FlagStore(tmp_path),
            clock=lambda: 1_700_000_000.0,
            credentials_path=tmp_path / "absent.json",
            auth_status_source=_StubAuthStatus(True),
        )
        assert "auth expired" not in capsys.readouterr().err


def test_web_provider_reports_expired_from_the_probe_when_there_is_no_file(
        tmp_path, monkeypatch):
    """The served payload on a keychain/gateway host with the login gone.

    This is the whole bug in one assertion: the credentials file cannot
    answer, so `auth_state` used to be "unknown" — which `renderAuthBadge`
    drew identically to "valid". No badge, no Reauth button, nothing to tap
    from a phone. It must now read "expired", and must say that the answer
    came from the probe rather than from timestamps it never saw.
    """
    from crr.adapters import tmux

    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    sid = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
    _parked_journal_entry(tmp_path, sid)

    monkeypatch.setattr("crr.cli._credentials_path",
                        lambda _cfg: tmp_path / "absent.json")
    monkeypatch.setattr("crr.cli._auth_status_source",
                        lambda _cfg: _StubAuthStatus(False))

    class FakeTmux:
        def available(self): return True
        def list_sessions(self): return set()
        def attached_sessions(self): return set()

    monkeypatch.setattr(tmux, "RealTmux", lambda *a, **k: FakeTmux())
    captured = {}

    def fake_make_web_handler(provider, allowed, suffixes, **kw):
        captured["provider"] = provider
        return object()

    class _FakeServer:
        def __init__(self, addr, handler): pass
        def serve_forever(self): raise KeyboardInterrupt
        def server_close(self): pass

    monkeypatch.setattr(cli, "make_web_handler", fake_make_web_handler)
    monkeypatch.setattr(cli, "ThreadingHTTPServer", _FakeServer)
    assert cli.main(["web", "--port", "1"]) == 0

    payload = captured["provider"]()
    assert payload["auth_state"] == "expired"
    assert payload["auth_source"] == "cli_probe"
    # No timestamps behind a probe answer, so no countdown may be claimed.
    assert payload["auth_expires_in_seconds"] is None


def test_web_provider_labels_a_file_sourced_answer(tmp_path, monkeypatch):
    """The common path still says `credentials_file`, and still carries the
    countdown that only that source can justify."""
    from crr.adapters import tmux

    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    sid = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
    _parked_journal_entry(tmp_path, sid)

    now = 1_700_000_000.0
    creds = _creds_file(tmp_path / "c.json", now,
                        access_offset_s=4 * 86400, refresh_offset_s=30 * 86400)
    monkeypatch.setattr("crr.cli._credentials_path", lambda _cfg: creds)
    monkeypatch.setattr("time.time", lambda: now)

    class FakeTmux:
        def available(self): return True
        def list_sessions(self): return set()
        def attached_sessions(self): return set()

    monkeypatch.setattr(tmux, "RealTmux", lambda *a, **k: FakeTmux())
    captured = {}

    def fake_make_web_handler(provider, allowed, suffixes, **kw):
        captured["provider"] = provider
        return object()

    class _FakeServer:
        def __init__(self, addr, handler): pass
        def serve_forever(self): raise KeyboardInterrupt
        def server_close(self): pass

    monkeypatch.setattr(cli, "make_web_handler", fake_make_web_handler)
    monkeypatch.setattr(cli, "ThreadingHTTPServer", _FakeServer)
    assert cli.main(["web", "--port", "1"]) == 0

    payload = captured["provider"]()
    assert payload["auth_state"] == "valid"
    assert payload["auth_source"] == "credentials_file"
    assert isinstance(payload["auth_expires_in_seconds"], int)


# --- #144: a clean exit retires every crashed copy of the conversation ----

_STALE_BOOT = "0000dead-0000-4000-8000-000000000000"  # never the current boot


def _seed_claude(store, pid, sid, boot):
    store.write(new_entry(
        pid=pid, cwd="/p", host="tab", shell="fish", boot_id=boot,
        now="2026-07-24T00:00:00Z", claude=_claude_field(sid)))


@pytest.mark.skipif(platform.system() != "Linux", reason="uses the real boot adapter")
def test_clean_claude_exit_retires_a_stale_copy(tmp_path, monkeypatch):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    sid = "cccccccc-3333-4333-8333-333333333333"
    boot = boot_identity.detect().current()
    _seed_claude(store, os.getpid(), sid, boot)       # the exiting shell (alive)
    _seed_claude(store, 4_000_001, sid, _STALE_BOOT)  # crashed copy elsewhere
    assert cli.main(["claude-exit", "--pid", str(os.getpid()), "--clean"]) == 0
    assert store.read(os.getpid())["claude"] is None
    with pytest.raises(KeyError):
        store.read(4_000_001)
    assert archive.read(sid)["reason"] == "closed"


@pytest.mark.skipif(platform.system() != "Linux", reason="uses the real boot adapter")
def test_plain_claude_exit_does_not_retire_other_copies(tmp_path, monkeypatch):
    # The after-crash path calls claude-exit without --clean: a crash is not
    # the user ending the conversation.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    store = JournalStore(tmp_path)
    sid = "cccccccc-3333-4333-8333-333333333333"
    _seed_claude(store, os.getpid(), sid, boot_identity.detect().current())
    _seed_claude(store, 4_000_001, sid, _STALE_BOOT)
    assert cli.main(["claude-exit", "--pid", str(os.getpid())]) == 0
    assert store.read(4_000_001)["claude"]["session_id"] == sid


@pytest.mark.skipif(platform.system() != "Linux", reason="uses the real boot adapter")
def test_closed_deregister_retires_a_stale_copy(tmp_path, monkeypatch):
    # The tmux exit hook: `crr deregister --pid $$ --reason closed`.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    sid = "cccccccc-3333-4333-8333-333333333333"
    _seed_claude(store, 4_000_002, sid, boot_identity.detect().current())
    _seed_claude(store, 4_000_001, sid, _STALE_BOOT)
    assert cli.main(["deregister", "--pid", "4000002", "--reason", "closed"]) == 0
    assert store.scan().entries == []
    assert archive.read(sid)["reason"] == "closed"


@pytest.mark.skipif(platform.system() != "Linux", reason="uses the real boot adapter")
def test_shell_exit_deregister_does_not_retire_other_copies(tmp_path, monkeypatch):
    # A tab close (fish_exit -> deregister, no reason) is NOT a clean exit.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    store = JournalStore(tmp_path)
    sid = "cccccccc-3333-4333-8333-333333333333"
    _seed_claude(store, 4_000_002, sid, boot_identity.detect().current())
    _seed_claude(store, 4_000_001, sid, _STALE_BOOT)
    assert cli.main(["deregister", "--pid", "4000002"]) == 0
    assert store.read(4_000_001)["claude"]["session_id"] == sid


def test_load_config_layers_the_overlay(tmp_path, monkeypatch):
    # config_overrides.json (crr-owned) beats the user's config.toml.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    (tmp_path / "config.toml").write_text("zombie_strikes = 4\ndashboard_port = 8123\n", encoding="utf-8")
    (tmp_path / "config_overrides.json").write_text(
        json.dumps({"v": 1, "values": {"zombie_strikes": 7}}), encoding="utf-8")
    config = cli._load_config()
    assert config.get("zombie_strikes") == 7
    assert config.get("dashboard_port") == 8123
    assert config.effective()["zombie_strikes"] == (7, "override")


def test_load_config_warns_once_on_a_corrupt_overlay(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli, "_OVERLAY_WARNED", set())
    (tmp_path / "config.toml").write_text("zombie_strikes = 4\n", encoding="utf-8")
    (tmp_path / "config_overrides.json").write_text("{not json", encoding="utf-8")
    first = cli._load_config()
    second = cli._load_config()
    err = capsys.readouterr().err
    # Falls back to config.toml plus defaults, and says so exactly once.
    assert first.get("zombie_strikes") == second.get("zombie_strikes") == 4
    assert err.count("config_overrides.json") == 1
    assert err.count("\n") == 1


def test_load_config_overlay_survives_a_bad_config_toml(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    (tmp_path / "config.toml").write_text('zombie_strikes = "x"\n', encoding="utf-8")
    (tmp_path / "config_overrides.json").write_text(
        json.dumps({"v": 1, "values": {"dashboard_port": 9000}}), encoding="utf-8")
    config = cli._load_config()
    assert config.get("dashboard_port") == 9000
    assert "ignoring bad config" in capsys.readouterr().err


# --- crr service status (#161) ----------------------------------------------

def _svc_units(*, installed=True, enabled=True, active=True):
    from crr.core.service import UnitState
    return [UnitState(name, unit, installed, enabled, active)
            for name, unit in systemd.CRR_UNITS]


def _service_status(monkeypatch, tmp_path, capsys, *, units, system="Linux", args=()):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    set_home(monkeypatch, tmp_path)      # no installed crr-web unit unless a test writes one
    monkeypatch.setattr(platform, "system", lambda: system)
    monkeypatch.setattr(systemd, "unit_states", lambda timeout: units)
    rc = cli.main(["service", "status", *args])
    cap = capsys.readouterr()
    return rc, cap


def test_service_status_json_validates(monkeypatch, tmp_path, capsys):
    rc, cap = _service_status(monkeypatch, tmp_path, capsys,
                              units=_svc_units(), args=["--json"])
    payload = json.loads(cap.out)
    contracts.validate_service_payload(payload)
    assert rc == 0
    assert payload["backend"] == "systemd"
    assert payload["state"] == "running"
    assert payload["dashboard_url"] == f"http://127.0.0.1:{cfg.DEFAULTS['dashboard_port']}/"
    assert [s["name"] for s in payload["services"]] == ["watchdog", "dashboard", "keep-awake"]
    assert payload["dashboard_login"] is False
    assert cap.err == ""


def test_service_status_passes_the_interop_timeout(monkeypatch, tmp_path, capsys):
    seen = []
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr(systemd, "unit_states", lambda timeout: seen.append(timeout) or _svc_units())
    assert cli.main(["service", "status", "--json"]) == 0
    assert seen == [cfg.DEFAULTS["interop_timeout_seconds"]]


def test_service_status_reports_unsupported_without_a_user_manager(monkeypatch, tmp_path, capsys):
    rc, cap = _service_status(monkeypatch, tmp_path, capsys,
                              units=None, args=["--json"])
    payload = json.loads(cap.out)
    contracts.validate_service_payload(payload)
    assert rc == 0                       # a report, not an action
    assert payload["backend"] == "unsupported"
    assert "no systemd user manager" in payload["reason"]
    assert payload["state"] == "not-installed"
    assert len(payload["services"]) == 3
    assert not any(s["installed"] or s["active"] for s in payload["services"])
    assert "Traceback" not in cap.err


def test_service_status_reports_unsupported_off_linux(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(systemd, "unit_states",
                        lambda timeout: pytest.fail("must not probe systemd off Linux"))
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(platform, "system", lambda: "Darwin")
    assert cli.main(["service", "status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    contracts.validate_service_payload(payload)
    assert payload["backend"] == "unsupported"
    assert "not Linux" in payload["reason"]


def test_service_status_not_installed_points_at_systemd_install(monkeypatch, tmp_path, capsys):
    rc, cap = _service_status(
        monkeypatch, tmp_path, capsys,
        units=_svc_units(installed=False, enabled=False, active=False), args=["--json"])
    payload = json.loads(cap.out)
    contracts.validate_service_payload(payload)
    assert rc == 0
    assert payload["backend"] == "systemd"
    assert payload["state"] == "not-installed"
    assert "crr systemd --install" in payload["reason"]


def test_service_status_text_has_one_line_per_unit_and_the_state(monkeypatch, tmp_path, capsys):
    units = _svc_units()
    units[1] = units[1]._replace(active=False)
    rc, cap = _service_status(monkeypatch, tmp_path, capsys, units=units)
    assert rc == 0
    lines = cap.out.splitlines()
    for name, unit in systemd.CRR_UNITS:
        assert any(line.startswith(name) and unit in line for line in lines)
    assert any("partial" in line for line in lines)


def test_service_status_text_says_why_unsupported(monkeypatch, tmp_path, capsys):
    rc, cap = _service_status(monkeypatch, tmp_path, capsys, units=None)
    assert rc == 0
    assert "unsupported" in cap.out and "no systemd user manager" in cap.out


def test_service_status_reports_dashboard_login(monkeypatch, tmp_path, capsys):
    dashboard_auth.DashboardAuthStore(tmp_path).enable("correct horse", "correct horse")
    rc, cap = _service_status(monkeypatch, tmp_path, capsys,
                              units=_svc_units(), args=["--json"])
    payload = json.loads(cap.out)
    contracts.validate_service_payload(payload)
    assert payload["dashboard_login"] is True
    assert cap.err == ""


def test_service_status_survives_a_corrupt_auth_file(monkeypatch, tmp_path, capsys):
    # The dashboard fails closed on a corrupt auth store (login required), so
    # the report says login is on, and names the file on stderr.
    (tmp_path / dashboard_auth.FILENAME).write_text("{not json", encoding="utf-8")
    rc, cap = _service_status(monkeypatch, tmp_path, capsys,
                              units=_svc_units(), args=["--json"])
    payload = json.loads(cap.out)
    contracts.validate_service_payload(payload)
    assert rc == 0
    assert payload["dashboard_login"] is True
    assert dashboard_auth.FILENAME in cap.err
    assert "Traceback" not in cap.err


def test_service_status_survives_an_auth_store_that_raises(monkeypatch, tmp_path, capsys):
    def boom(self):
        raise RuntimeError("disk on fire")
    monkeypatch.setattr(dashboard_auth.DashboardAuthStore, "login_enabled", boom)
    rc, cap = _service_status(monkeypatch, tmp_path, capsys,
                              units=_svc_units(), args=["--json"])
    payload = json.loads(cap.out)
    contracts.validate_service_payload(payload)
    assert rc == 0
    # Fails closed like a corrupt file (R16): "off" would promise an open
    # dashboard that crr cannot vouch for.
    assert payload["dashboard_login"] is True
    assert dashboard_auth.FILENAME in cap.err


_SCHTASKS_REASON = (
    "crr is installed as Windows Scheduled Tasks; the tray supports the systemd "
    "install only (see crr schtasks --uninstall / crr systemd --install)")


def test_service_status_reports_a_scheduled_tasks_install_as_unsupported(
        monkeypatch, tmp_path, capsys):
    # The tray's Repair runs `crr systemd --install`, which would add a second
    # watchdog and dashboard next to the Scheduled Tasks ones.
    from crr.adapters import scheduled_task
    seen = []
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    monkeypatch.setattr(scheduled_task, "crr_tasks_installed",
                        lambda timeout: seen.append(timeout) or True)
    rc, cap = _service_status(
        monkeypatch, tmp_path, capsys,
        units=_svc_units(installed=False, enabled=False, active=False), args=["--json"])
    payload = json.loads(cap.out)
    contracts.validate_service_payload(payload)
    assert rc == 0
    assert payload["backend"] == "unsupported"
    assert payload["reason"] == _SCHTASKS_REASON
    assert seen == [cfg.DEFAULTS["interop_timeout_seconds"]]


def test_service_status_without_scheduled_tasks_is_not_installed(monkeypatch, tmp_path, capsys):
    from crr.adapters import scheduled_task
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    monkeypatch.setattr(scheduled_task, "crr_tasks_installed", lambda timeout: False)
    rc, cap = _service_status(
        monkeypatch, tmp_path, capsys,
        units=_svc_units(installed=False, enabled=False, active=False), args=["--json"])
    payload = json.loads(cap.out)
    assert (payload["backend"], payload["state"]) == ("systemd", "not-installed")
    assert "crr systemd --install" in payload["reason"]


def test_scheduled_tasks_are_only_probed_on_wsl_with_nothing_installed(
        monkeypatch, tmp_path, capsys):
    from crr.adapters import scheduled_task
    monkeypatch.setattr(scheduled_task, "crr_tasks_installed",
                        lambda timeout: pytest.fail("must not probe schtasks.exe"))
    monkeypatch.setattr(cli.host, "is_wsl", lambda: False)
    rc, cap = _service_status(
        monkeypatch, tmp_path, capsys,
        units=_svc_units(installed=False, enabled=False, active=False), args=["--json"])
    assert json.loads(cap.out)["backend"] == "systemd"
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    rc, cap = _service_status(monkeypatch, tmp_path, capsys,
                              units=_svc_units(), args=["--json"])
    assert json.loads(cap.out)["backend"] == "systemd"


@pytest.mark.parametrize("argv", [["service", "start"], ["service", "stop"], ["logs"]])
def test_a_scheduled_tasks_install_makes_start_stop_and_logs_exit_2(
        monkeypatch, tmp_path, capsys, argv):
    from crr.adapters import scheduled_task
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    set_home(monkeypatch, tmp_path)
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    monkeypatch.setattr(systemd, "unit_states", lambda timeout: _svc_units(
        installed=False, enabled=False, active=False))
    monkeypatch.setattr(scheduled_task, "crr_tasks_installed", lambda timeout: True)
    monkeypatch.setattr(cli.subprocess, "run",
                        lambda *a, **k: pytest.fail("must not run systemctl or journalctl"))
    assert cli.main(argv) == 2
    err = capsys.readouterr().err
    assert "Windows Scheduled Tasks" in err
    assert "Traceback" not in err


def test_service_without_an_action_is_a_usage_error(capsys):
    assert cli.main(["service"]) == 2
    assert "usage" in capsys.readouterr().err


def _install_web_unit(home, port):
    systemd.write_units(systemd.unit_dir(home), {
        systemd.WEB_SERVICE_NAME: systemd.web_service_unit("/x/crr", "/bin", "/s", port)})


def test_dashboard_url_uses_the_installed_port(monkeypatch, tmp_path, capsys):
    # `crr config set dashboard_port 9000` only takes effect on reinstall; until
    # then the running dashboard is still on the installed unit's port.
    _install_web_unit(tmp_path, 8377)
    (tmp_path / "config.toml").write_text("dashboard_port = 9000\n", encoding="utf-8")
    rc, cap = _service_status(monkeypatch, tmp_path, capsys,
                              units=_svc_units(), args=["--json"])
    payload = json.loads(cap.out)
    contracts.validate_service_payload(payload)
    assert rc == 0
    assert payload["dashboard_url"] == "http://127.0.0.1:8377/"
    assert ("dashboard_port is 9000 in settings but the installed dashboard uses 8377; "
            "run crr systemd --install to apply") in cap.err


def test_dashboard_url_uses_the_configured_port_without_an_installed_unit(
        monkeypatch, tmp_path, capsys):
    (tmp_path / "config.toml").write_text("dashboard_port = 9000\n", encoding="utf-8")
    rc, cap = _service_status(monkeypatch, tmp_path, capsys,
                              units=_svc_units(), args=["--json"])
    assert json.loads(cap.out)["dashboard_url"] == "http://127.0.0.1:9000/"
    assert cap.err == ""


def test_matching_installed_and_configured_ports_say_nothing(monkeypatch, tmp_path, capsys):
    _install_web_unit(tmp_path, cfg.DEFAULTS["dashboard_port"])
    rc, cap = _service_status(monkeypatch, tmp_path, capsys,
                              units=_svc_units(), args=["--json"])
    assert json.loads(cap.out)["dashboard_url"] == (
        f"http://127.0.0.1:{cfg.DEFAULTS['dashboard_port']}/")
    assert cap.err == ""


def _running_web(monkeypatch, tmp_path, port, pid=4242):
    """A crr-web the user manager reports active, whose /proc cmdline says ``port``."""
    proc = tmp_path / "proc"
    (proc / str(pid)).mkdir(parents=True)
    (proc / str(pid) / "cmdline").write_bytes(
        f"/app/bin/python3\0/app/bin/crr\0web\0--port\0{port}\0".encode())
    monkeypatch.setattr(systemd, "PROC_ROOT", proc)
    monkeypatch.setattr(systemd, "web_unit_props", lambda timeout: {
        "LoadState": "loaded", "ActiveState": "active",
        "KillMode": "process", "MainPID": str(pid)})


def test_dashboard_url_prefers_the_running_dashboards_port(monkeypatch, tmp_path, capsys):
    # R26: `crr systemd --install` rewrites the unit but does not restart a
    # running crr-web, so until the restart the old process is still on its
    # old port, whatever the unit file says.
    _install_web_unit(tmp_path, 9000)
    (tmp_path / "config.toml").write_text("dashboard_port = 9000\n", encoding="utf-8")
    _running_web(monkeypatch, tmp_path, 8377)
    rc, cap = _service_status(monkeypatch, tmp_path, capsys,
                              units=_svc_units(), args=["--json"])
    assert json.loads(cap.out)["dashboard_url"] == "http://127.0.0.1:8377/"
    assert ("dashboard_port is 9000 in settings but the running dashboard uses 8377; "
            "run crr systemd --install, then crr service restart --service web "
            "to apply") in cap.err


def test_dashboard_url_falls_back_to_the_unit_without_a_main_pid(monkeypatch, tmp_path, capsys):
    _install_web_unit(tmp_path, 8377)
    (tmp_path / "config.toml").write_text("dashboard_port = 9000\n", encoding="utf-8")
    monkeypatch.setattr(systemd, "web_unit_props", lambda timeout: {
        "LoadState": "loaded", "ActiveState": "inactive",
        "KillMode": "process", "MainPID": "0"})
    rc, cap = _service_status(monkeypatch, tmp_path, capsys,
                              units=_svc_units(), args=["--json"])
    assert json.loads(cap.out)["dashboard_url"] == "http://127.0.0.1:8377/"
    assert "the installed dashboard uses 8377" in cap.err


def test_a_running_dashboard_on_the_configured_port_says_nothing(monkeypatch, tmp_path, capsys):
    _install_web_unit(tmp_path, 8377)          # stale unit file, already restarted
    (tmp_path / "config.toml").write_text("dashboard_port = 9000\n", encoding="utf-8")
    _running_web(monkeypatch, tmp_path, 9000)
    rc, cap = _service_status(monkeypatch, tmp_path, capsys,
                              units=_svc_units(), args=["--json"])
    assert json.loads(cap.out)["dashboard_url"] == "http://127.0.0.1:9000/"
    assert cap.err == ""


def test_dashboard_port_hint_restarts_after_the_reinstall(tmp_path, monkeypatch, capsys):
    # The install rewrites crr-web with KillMode=process, so the restart after
    # it is safe; without the restart the running dashboard keeps the old port.
    _config_sd(tmp_path, monkeypatch)
    assert cli.main(["config", "set", "dashboard_port", "9001"]) == 0
    assert capsys.readouterr().err == (
        "crr config: run `crr systemd --install`, then "
        "`crr service restart --service web` for this to take effect\n")
    assert cli.main(["config", "set", "watchdog_interval_seconds", "90"]) == 0
    assert capsys.readouterr().err == (
        "crr config: run `crr systemd --install` for this to take effect\n")


@pytest.mark.parametrize("running", [None, 8377])
def test_qr_json_hint_and_loopback_url_agree_on_the_port(
        monkeypatch, tmp_path, capsys, running):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    set_home(monkeypatch, tmp_path)
    if running is None:
        _install_web_unit(tmp_path, 8377)
    else:
        _install_web_unit(tmp_path, 9000)
        _running_web(monkeypatch, tmp_path, running)
    (tmp_path / "config.toml").write_text("dashboard_port = 9000\n", encoding="utf-8")

    class _ServeOff(cli.tailscale.RealTailscale):   # real __init__ and setup_hint
        def status(self):
            return {"Self": {"DNSName": "lovelace.tail3af2d9.ts.net."}}

        def serve_status(self):
            return None

    monkeypatch.setattr(cli.tailscale, "RealTailscale", _ServeOff)
    monkeypatch.setattr(cli, "_dashboard_answers", lambda url, timeout: True)
    assert cli.main(["qr", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["loopback_url"] == "http://127.0.0.1:8377/"
    assert payload["hint"] == "tailscale serve --bg 8377"


# --- crr service start / stop (#161) ----------------------------------------

_WEB_SPARES_SESSIONS = {"LoadState": "loaded", "ActiveState": "active",
                        "KillMode": "process", "MainPID": "4242"}


def _service_action(monkeypatch, tmp_path, capsys, action, *, units,
                    system="Linux", result=None, raises=None,
                    web_props=_WEB_SPARES_SESSIONS, args=()):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    set_home(monkeypatch, tmp_path)
    monkeypatch.setattr(platform, "system", lambda: system)
    monkeypatch.setattr(systemd, "unit_states", lambda timeout: units)
    monkeypatch.setattr(systemd, "web_unit_props", lambda timeout: web_props)
    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        if raises is not None:
            raise raises
        return result or subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    rc = cli.main(["service", action, *args])
    return rc, capsys.readouterr(), calls


def test_stop_only_stops_the_three_units(monkeypatch, tmp_path, capsys):
    rc, cap, calls = _service_action(monkeypatch, tmp_path, capsys, "stop",
                                     units=_svc_units())
    assert rc == 0
    assert [argv for argv, _ in calls] == [[
        "systemctl", "--user", "stop",
        "crr-revive.timer", "crr-web.service", "crr-awake.service"]]
    assert calls[0][1]["timeout"] == cfg.DEFAULTS["interop_timeout_seconds"]
    # Nothing crr runs for stop may disable a unit or touch tmux.
    assert all("disable" not in arg and "tmux" not in arg
               for argv, _ in calls for arg in argv)


@pytest.mark.parametrize("web_props, why", [
    # An old crr-web unit (before #140): stopping it ends its whole cgroup,
    # which holds the tmux servers the dashboard's Reopen/Restore started.
    ({"LoadState": "loaded", "ActiveState": "active",
      "KillMode": "control-group", "MainPID": "4242"},
     "its installed unit predates KillMode=process"),
    # Unknown is refused too: crr cannot promise the stop spares sessions.
    (None, "could not read its loaded KillMode"),
])
def test_stop_refuses_while_the_web_unit_would_end_sessions(
        monkeypatch, tmp_path, capsys, web_props, why):
    rc, cap, calls = _service_action(monkeypatch, tmp_path, capsys, "stop",
                                     units=_svc_units(), web_props=web_props)
    assert rc == 1
    assert calls == []
    assert cap.err.startswith("crr service stop: NOT stopping crr-web.service")
    assert why in cap.err
    assert ("Run `crr systemd --install` (rewrites the units; restarts nothing), "
            "then `crr service stop`.") in cap.err
    assert cap.out == ""


def test_start_does_not_care_about_the_web_kill_mode(monkeypatch, tmp_path, capsys):
    rc, cap, calls = _service_action(
        monkeypatch, tmp_path, capsys, "start", units=_svc_units(active=False),
        web_props={"LoadState": "loaded", "KillMode": "control-group"})
    assert rc == 0
    assert [argv[2] for argv, _ in calls] == ["start"]


@pytest.mark.parametrize("action", ["start", "stop"])
def test_start_refuses_on_an_unsupported_backend(monkeypatch, tmp_path, capsys, action):
    rc, cap, calls = _service_action(monkeypatch, tmp_path, capsys, action,
                                     units=None)
    assert rc == 2
    assert "no systemd user manager" in cap.err
    assert calls == []
    rc, cap, calls = _service_action(monkeypatch, tmp_path, capsys, action,
                                     units=None, system="Darwin")
    assert rc == 2 and "not Linux" in cap.err and calls == []


def test_start_argv(monkeypatch, tmp_path, capsys):
    rc, cap, calls = _service_action(monkeypatch, tmp_path, capsys, "start",
                                     units=_svc_units(active=False))
    assert rc == 0
    assert [argv for argv, _ in calls] == [[
        "systemctl", "--user", "start",
        "crr-revive.timer", "crr-web.service", "crr-awake.service"]]
    assert cap.out == "" and cap.err == ""


@pytest.mark.parametrize("action", ["start", "stop"])
def test_stop_refuses_when_not_installed(monkeypatch, tmp_path, capsys, action):
    rc, cap, calls = _service_action(
        monkeypatch, tmp_path, capsys, action,
        units=_svc_units(installed=False, enabled=False, active=False))
    assert rc == 1
    assert "crr systemd --install" in cap.err
    assert calls == []


def test_stop_says_when_crr_comes_back(monkeypatch, tmp_path, capsys):
    rc, cap, calls = _service_action(monkeypatch, tmp_path, capsys, "stop",
                                     units=_svc_units())
    assert rc == 0
    assert cap.out == ("stopped; crr comes back at the next WSL restart or "
                       "reboot, or with crr service start\n")
    assert cap.err == ""


def test_stop_passes_systemctl_errors_through(monkeypatch, tmp_path, capsys):
    failed = subprocess.CompletedProcess(
        ["systemctl"], 1, "", "Unit crr-awake.service not found.\n")
    rc, cap, calls = _service_action(monkeypatch, tmp_path, capsys, "stop",
                                     units=_svc_units(), result=failed)
    assert rc == 1
    assert "Unit crr-awake.service not found." in cap.err
    assert "run crr systemd --install to repair a partial install" in cap.err
    assert cap.out == ""


@pytest.mark.parametrize("action", ["start", "stop"])
def test_service_action_timeout_is_still_in_progress_not_a_bad_install(
        monkeypatch, tmp_path, capsys, action):
    timeout = cfg.DEFAULTS["interop_timeout_seconds"]
    rc, cap, calls = _service_action(
        monkeypatch, tmp_path, capsys, action, units=_svc_units(),
        raises=subprocess.TimeoutExpired(["systemctl"], timeout))
    assert rc == 1
    assert (f"crr service {action}: systemctl did not answer within {timeout} "
            "seconds; the " + action + " may still be in progress — check with "
            "crr service status") in cap.err
    assert "repair" not in cap.err
    assert "Traceback" not in cap.err
    assert cap.out == ""


# --- crr service restart (#161, part 3) ---------------------------------------

def _restart(monkeypatch, tmp_path, capsys, service, **kwargs):
    kwargs.setdefault("units", _svc_units())
    return _service_action(monkeypatch, tmp_path, capsys, "restart",
                           args=["--service", service], **kwargs)


@pytest.mark.parametrize("web_props, why", [
    ({"LoadState": "loaded", "ActiveState": "active",
      "KillMode": "control-group", "MainPID": "4242"},
     "its installed unit predates KillMode=process"),
    (None, "could not read its loaded KillMode"),
])
def test_restart_web_refuses_without_killmode_process(
        monkeypatch, tmp_path, capsys, web_props, why):
    # Restarting a crr-web from before #140 ends its cgroup, and with it the
    # tmux servers (the conversations) the dashboard started. Unknown is
    # refused too. No systemctl call may happen before the check.
    rc, cap, calls = _restart(monkeypatch, tmp_path, capsys, "web",
                              web_props=web_props)
    assert rc == 1
    assert calls == []
    assert cap.err.startswith("crr service restart: NOT restarting crr-web.service")
    assert why in cap.err
    assert ("Run `crr systemd --install` (rewrites the units; restarts nothing), "
            "then `crr service restart --service web`.") in cap.err
    assert cap.out == ""


def test_restart_web_with_killmode_process_runs_exact_argv(monkeypatch, tmp_path, capsys):
    rc, cap, calls = _restart(monkeypatch, tmp_path, capsys, "web")
    assert rc == 0
    assert [argv for argv, _ in calls] == [
        ["systemctl", "--user", "restart", "crr-web.service"]]
    assert calls[0][1]["timeout"] == cfg.DEFAULTS["interop_timeout_seconds"]
    assert cap.out == "restarted crr-web.service\n"
    assert cap.err == ""


def test_restart_awake_needs_no_killmode(monkeypatch, tmp_path, capsys):
    # Keep-awake holds no sessions, so the dashboard's KillMode is not asked.
    monkeypatch.setattr(cli, "_web_kill_mode",
                        lambda timeout: pytest.fail("must not read crr-web's KillMode"))
    rc, cap, calls = _restart(monkeypatch, tmp_path, capsys, "awake", web_props=None)
    assert rc == 0
    assert [argv for argv, _ in calls] == [
        ["systemctl", "--user", "restart", "crr-awake.service"]]
    assert cap.out == "restarted crr-awake.service\n"


@pytest.mark.parametrize("service", ["web", "awake"])
def test_restart_unsupported_exits_2(monkeypatch, tmp_path, capsys, service):
    rc, cap, calls = _restart(monkeypatch, tmp_path, capsys, service, units=None)
    assert rc == 2
    assert "crr service restart: unsupported here (no systemd user manager)" in cap.err
    assert calls == []


@pytest.mark.parametrize("args", [[], ["--service", "revive"], ["--service", "nope"]])
def test_restart_needs_a_known_service(monkeypatch, capsys, args):
    # Only the two long-running services can be restarted; the watchdog is a
    # timer, which has nothing to restart.
    monkeypatch.setattr(cli.subprocess, "run",
                        lambda *a, **k: pytest.fail("must not run systemctl"))
    with pytest.raises(SystemExit) as exc:
        cli.main(["service", "restart", *args])
    assert exc.value.code == 2
    assert "--service" in capsys.readouterr().err


def test_restart_refuses_when_not_installed(monkeypatch, tmp_path, capsys):
    rc, cap, calls = _restart(
        monkeypatch, tmp_path, capsys, "web",
        units=_svc_units(installed=False, enabled=False, active=False))
    assert rc == 1
    assert "crr systemd --install" in cap.err
    assert calls == []


def test_restart_timeout_says_in_progress(monkeypatch, tmp_path, capsys):
    timeout = cfg.DEFAULTS["interop_timeout_seconds"]
    rc, cap, calls = _restart(
        monkeypatch, tmp_path, capsys, "web",
        raises=subprocess.TimeoutExpired(["systemctl"], timeout))
    assert rc == 1
    assert (f"crr service restart: systemctl did not answer within {timeout} "
            "seconds; the restart may still be in progress — check with "
            "crr service status") in cap.err
    assert "Traceback" not in cap.err
    assert cap.out == ""


def test_restart_passes_systemctl_errors_through(monkeypatch, tmp_path, capsys):
    failed = subprocess.CompletedProcess(
        ["systemctl"], 5, "", "Failed to restart crr-awake.service: Unit not found.\n")
    rc, cap, calls = _restart(monkeypatch, tmp_path, capsys, "awake", result=failed)
    assert rc == 1
    assert "Failed to restart crr-awake.service: Unit not found." in cap.err
    assert cap.out == ""


# --- crr logs (#161) ---------------------------------------------------------

def _logs(monkeypatch, tmp_path, capsys, args, *, backend=None,
          run_rc=0, run_raises=None):
    """Run ``crr logs``; journalctl is faked, so the test never reads a real journal."""
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    set_home(monkeypatch, tmp_path)
    backend = backend or ("systemd", "", _svc_units())
    monkeypatch.setattr(cli, "_service_backend", lambda config: backend)
    runs = []

    def fake_run(argv, **kwargs):
        runs.append((argv, kwargs))
        if run_raises is not None:
            raise run_raises
        return subprocess.CompletedProcess(argv, run_rc)

    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    rc = cli.main(["logs", *args])
    return rc, capsys.readouterr(), runs


def test_logs_snapshot_runs_journalctl_for_revive_by_default(monkeypatch, tmp_path, capsys):
    rc, cap, runs = _logs(monkeypatch, tmp_path, capsys, [])
    assert rc == 0
    assert [argv for argv, _ in runs] == [[
        "journalctl", "--user", "-u", "crr-revive.service",
        "-n", str(cfg.DEFAULTS["logs_default_lines"]),
        "--no-pager", "-o", "short-iso"]]
    # No capture and no timeout: the output goes straight to stdout.
    assert runs[0][1] == {}


def test_logs_follow_execs_journalctl(monkeypatch, tmp_path, capsys):
    execs = []
    monkeypatch.setattr(cli, "_exec", lambda file, argv: execs.append((file, argv)))
    rc, cap, runs = _logs(monkeypatch, tmp_path, capsys,
                          ["--service", "web", "--lines", "50", "--follow"])
    assert execs == [("journalctl", [
        "journalctl", "--user", "-u", "crr-web.service", "-n", "50",
        "--no-pager", "-o", "short-iso", "-f"])]
    assert runs == []


def test_logs_default_lines_come_from_config(monkeypatch, tmp_path, capsys):
    (tmp_path / "config.toml").write_text("logs_default_lines = 37\n", encoding="utf-8")
    rc, cap, runs = _logs(monkeypatch, tmp_path, capsys, ["--service", "awake"])
    assert rc == 0
    assert runs[0][0][runs[0][0].index("-n") + 1] == "37"
    assert runs[0][0][3] == "crr-awake.service"


def test_logs_unsupported_exits_2(monkeypatch, tmp_path, capsys):
    rc, cap, runs = _logs(monkeypatch, tmp_path, capsys, [],
                          backend=("unsupported", "no systemd user manager", None))
    assert rc == 2
    assert "no systemd user manager" in cap.err
    assert "Traceback" not in cap.err
    assert runs == []


def test_logs_unit_not_installed_still_runs_journalctl(monkeypatch, tmp_path, capsys):
    rc, cap, runs = _logs(monkeypatch, tmp_path, capsys, [],
                          backend=("systemd", "crr is not installed as systemd user units; "
                                   "run `crr systemd --install`", []))
    assert rc == 0
    assert len(runs) == 1


@pytest.mark.parametrize("value", ["0", "-3"])
def test_logs_rejects_a_non_positive_line_count(monkeypatch, tmp_path, capsys, value):
    rc, cap, runs = _logs(monkeypatch, tmp_path, capsys, [f"--lines={value}"])
    assert rc == 2
    assert "--lines" in cap.err
    assert "Traceback" not in cap.err
    assert runs == []


def test_logs_passes_the_exit_code_through(monkeypatch, tmp_path, capsys):
    rc, cap, runs = _logs(monkeypatch, tmp_path, capsys, [], run_rc=1)
    assert rc == 1
    assert len(runs) == 1


def test_logs_journalctl_missing_exits_1_without_traceback(monkeypatch, tmp_path, capsys):
    rc, cap, runs = _logs(monkeypatch, tmp_path, capsys, [],
                          run_raises=FileNotFoundError(2, "No such file", "journalctl"))
    assert rc == 1
    assert "journalctl" in cap.err
    assert "Traceback" not in cap.err


def test_logs_follow_without_journalctl_exits_1(monkeypatch, tmp_path, capsys):
    def missing(file, argv):
        raise FileNotFoundError(2, "No such file or directory", "journalctl")

    monkeypatch.setattr(cli, "_exec", missing)
    rc, cap, runs = _logs(monkeypatch, tmp_path, capsys, ["--follow"])
    assert rc == 1
    assert cap.err == ("crr logs: could not run journalctl: "
                       "[Errno 2] No such file or directory: 'journalctl'\n")
    assert "Traceback" not in cap.err
    assert runs == []


# --- every tmux adapter crr.cli builds carries the watchdog's PATH (#189) ----
# A tmux session runs with its creator's PATH. At login `crr rescue-check`
# runs during fish conf.d startup, before ~/.local/bin is on PATH, and its
# revivals ran a Windows npm `claude` that exits at once.

@pytest.mark.parametrize("system, adapter", [("Linux", "systemd"), ("Darwin", "launchd")])
def test_real_tmux_spawns_with_the_installed_watchdog_path(tmp_path, monkeypatch, system, adapter):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.platform, "system", lambda: system)
    homes = []
    monkeypatch.setattr(getattr(cli, adapter), "installed_revive_path",
                        lambda home: homes.append(home) or "/svc/bin:/usr/bin")
    built = []
    monkeypatch.setattr(cli.tmux, "RealTmux",
                        lambda timeout, **k: built.append((timeout, k)) or "the adapter")
    config = cli._load_config()

    assert cli._real_tmux(config) == "the adapter"
    assert built == [(config.get("interop_timeout_seconds"), {"spawn_path": "/svc/bin:/usr/bin"})]
    assert homes == [Path.home()]


@pytest.mark.parametrize("system", ["Linux", "Darwin", "Windows"])
def test_real_tmux_keeps_the_callers_path_without_an_installed_watchdog(tmp_path, monkeypatch, system):
    # conftest answers "no unit installed" on Linux and macOS; Windows has
    # no unit to read at all. Either way: today's behaviour.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.platform, "system", lambda: system)
    built = []
    monkeypatch.setattr(cli.tmux, "RealTmux", lambda timeout, **k: built.append(k))
    cli._real_tmux(cli._load_config())
    assert built == [{"spawn_path": None}]


def test_every_tmux_adapter_in_cli_is_built_by_the_helper():
    # A site that builds RealTmux directly would spawn under its caller's PATH.
    source = Path(cli.__file__).read_text(encoding="utf-8")
    assert source.count("tmux.RealTmux(") == 1


# --- revivals get the owner's interactive PATH too (#205) --------------------
# The unit's PATH (#189) holds only crr's dir, the dirs of tmux/ps/claude and
# the system dirs, so a revived session could not find gh (/snap/bin), bun,
# deno, npm-global tools... The shim's claude wrapper calls claude-launch /
# claude-resume from the fully started shell; that is where the PATH is
# recorded. A revival appends what the unit lacks, after the unit's own dirs.

_PATH_205_SID = "eeeeeeee-5555-4555-8555-555555555555"


def test_claude_launch_records_the_callers_path(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setenv("PATH", "/home/u/.local/bin:/snap/bin:.:/usr/bin")
    _seed(JournalStore(tmp_path), 4242)
    rc = cli.main(["claude-launch", "--pid", "4242", "--session-id", _PATH_205_SID])
    assert rc == 0
    assert capsys.readouterr().out == f"{_PATH_205_SID}\n"   # still only the sid
    assert interactive_path.read(tmp_path) == ["/home/u/.local/bin", "/snap/bin", "/usr/bin"]


def test_claude_resume_records_the_callers_path(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    set_home(monkeypatch, str(tmp_path / "home"))
    monkeypatch.setenv("PATH", "/home/u/.local/bin:/snap/bin")
    _seed(JournalStore(tmp_path / "state"), 4242, cwd="/home/u/proj")
    rc = cli.main(["claude-resume", "--pid", "4242", "--cwd", "/home/u/proj",
                   "--session-id", _PATH_205_SID])
    assert rc == 0
    assert capsys.readouterr().out == ""
    assert interactive_path.read(tmp_path / "state") == ["/home/u/.local/bin", "/snap/bin"]


def test_claude_resume_records_the_path_even_when_it_journals_nothing(tmp_path, monkeypatch):
    # The PATH belongs to the host, not to a conversation: an untracked
    # launch (no sid, no transcript) still ran from a started shell.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    set_home(monkeypatch, str(tmp_path / "home"))
    monkeypatch.setenv("PATH", "/snap/bin")
    assert cli.main(["claude-resume", "--pid", "4242", "--cwd", "/home/u/proj"]) == 0
    assert interactive_path.read(tmp_path / "state") == ["/snap/bin"]


@pytest.mark.parametrize("error", [OSError(28, "No space left on device"),
                                   ValueError("bad"), RuntimeError("anything")])
@pytest.mark.parametrize("argv, out", [
    (["claude-launch", "--pid", "4242", "--session-id", _PATH_205_SID], f"{_PATH_205_SID}\n"),
    (["claude-resume", "--pid", "4242", "--cwd", "/home/u/proj",
      "--session-id", _PATH_205_SID], ""),
])
def test_a_failed_path_capture_changes_nothing_about_the_launch(
        tmp_path, monkeypatch, capsys, argv, out, error):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    set_home(monkeypatch, str(tmp_path / "home"))
    store = JournalStore(tmp_path)
    _seed(store, 4242, cwd="/home/u/proj")

    def boom(*args, **kwargs):
        raise error

    monkeypatch.setattr(cli.interactive_path, "record", boom)
    rc = cli.main(argv)
    cap = capsys.readouterr()
    assert rc == 0
    assert cap.out == out
    assert cap.err == ""
    assert store.read(4242)["claude"]["session_id"] == _PATH_205_SID   # journaled anyway


@pytest.mark.parametrize("system, adapter", [("Linux", "systemd"), ("Darwin", "launchd")])
def test_real_tmux_appends_the_captured_path_after_the_units(tmp_path, monkeypatch, system, adapter):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.platform, "system", lambda: system)
    monkeypatch.setattr(getattr(cli, adapter), "installed_revive_path",
                        lambda home: "/svc/bin:/usr/bin")
    interactive_path.record(tmp_path, "/snap/bin:/usr/bin:/home/u/.bun/bin", "2026-12-04T10:00:00+00:00")
    built = []
    monkeypatch.setattr(cli.tmux, "RealTmux", lambda timeout, **k: built.append(k))
    cli._real_tmux(cli._load_config())
    assert built == [{"spawn_path": "/svc/bin:/usr/bin:/snap/bin:/home/u/.bun/bin"}]


@pytest.mark.parametrize("system", ["Linux", "Darwin", "Windows"])
def test_real_tmux_ignores_a_capture_without_an_installed_watchdog(tmp_path, monkeypatch, system):
    # No unit, no resolved claude to keep first: today's behaviour, the
    # caller's PATH, untouched by whatever was captured.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.platform, "system", lambda: system)
    interactive_path.record(tmp_path, "/snap/bin", "2026-12-04T10:00:00+00:00")
    built = []
    monkeypatch.setattr(cli.tmux, "RealTmux", lambda timeout, **k: built.append(k))
    cli._real_tmux(cli._load_config())
    assert built == [{"spawn_path": None}]


@pytest.mark.parametrize("content", ["{not json", '{"v": 99, "path": ["/snap/bin"], "captured_at": "t"}'])
def test_real_tmux_runs_the_unit_path_alone_when_the_capture_is_unusable(tmp_path, monkeypatch, content):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli.systemd, "installed_revive_path", lambda home: "/svc/bin:/usr/bin")
    (tmp_path / "interactive_path.json").write_text(content, encoding="utf-8")
    built = []
    monkeypatch.setattr(cli.tmux, "RealTmux", lambda timeout, **k: built.append(k))
    cli._real_tmux(cli._load_config())
    assert built == [{"spawn_path": "/svc/bin:/usr/bin"}]


def _stub_exe(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return str(path)


_CAPTURED_ONLY_TOOL = "crr-test-205-captured-only"


@pytest.mark.skipif(os.name != "posix", reason="POSIX PATH lookup (':' separator, exec bits)")
def test_after_a_capture_a_revival_still_resolves_the_units_claude(tmp_path, monkeypatch, capsys):
    # The #189 guarantee across the whole #205 path: capture in the shim's
    # call, compose in _real_tmux. The captured PATH has the Windows npm
    # shim (and another Linux claude) BEFORE the unit's claude.
    unit_claude_dir = tmp_path / "home" / ".local" / "bin"
    windows_npm = tmp_path / "mnt" / "c" / "Users" / "u" / "AppData" / "Roaming" / "npm"
    npm_global = tmp_path / "home" / ".npm-global" / "bin"
    snap = tmp_path / "snap" / "bin"
    unit_claude = _stub_exe(unit_claude_dir / "claude", "exit 0")
    _stub_exe(windows_npm / "claude", "exit 1")
    _stub_exe(npm_global / "claude", "exit 1")
    # A name no runner has (GitHub's Ubuntu images ship /usr/bin/gh, which
    # the unit's /usr/bin rightly finds first).
    gh = _stub_exe(snap / _CAPTURED_ONLY_TOOL, "exit 0")
    unit = f"{unit_claude_dir}:/usr/bin:/bin"

    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli.systemd, "installed_revive_path", lambda home: unit)
    monkeypatch.setenv("PATH", f"{windows_npm}:{npm_global}:{unit_claude_dir}:{snap}:/usr/bin:/bin")
    assert cli.main(["claude-launch", "--pid", "4242"]) == 0   # unregistered: still captures
    capsys.readouterr()

    built = []
    monkeypatch.setattr(cli.tmux, "RealTmux", lambda timeout, **k: built.append(k))
    cli._real_tmux(cli._load_config())
    spawn_path = built[0]["spawn_path"]

    assert spawn_path.startswith(unit + ":")
    assert shutil.which("claude", path=spawn_path) == unit_claude
    assert shutil.which(_CAPTURED_ONLY_TOOL, path=spawn_path) == gh


@pytest.mark.skipif(platform.system() != "Linux" or shutil.which("tmux") is None,
                    reason="needs a real tmux on Linux")
def test_a_revived_pane_runs_the_units_claude_and_finds_captured_tools(tmp_path, monkeypatch, capsys):
    # The same guarantee through a real, scratch tmux server (never the
    # user's: TMUX_TMPDIR is a temp dir and TMUX is unset). The caller is the
    # 2026-11-12 one: a PATH that finds the Windows shim first.
    import time

    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path / "tmux"))
    monkeypatch.delenv("TMUX", raising=False)
    (tmp_path / "tmux").mkdir()
    ran = tmp_path / "ran.txt"
    unit_claude_dir = tmp_path / "home" / ".local" / "bin"
    windows_npm = tmp_path / "mnt" / "c" / "Users" / "u" / "AppData" / "Roaming" / "npm"
    snap = tmp_path / "snap" / "bin"
    _stub_exe(unit_claude_dir / "claude", f'echo "unit $(command -v {_CAPTURED_ONLY_TOOL})" >> "{ran}"\nexec sleep 30')
    _stub_exe(windows_npm / "claude", f'echo windows >> "{ran}"\nexit 1')
    # A name no runner has (GitHub's Ubuntu images ship /usr/bin/gh, which
    # the unit's /usr/bin rightly finds first).
    gh = _stub_exe(snap / _CAPTURED_ONLY_TOOL, "exit 0")
    base = os.environ["PATH"]

    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli.systemd, "installed_revive_path",
                        lambda home: f"{unit_claude_dir}:/usr/bin:/bin")
    monkeypatch.setenv("PATH", f"{windows_npm}:{snap}:{unit_claude_dir}:{base}")
    assert cli.main(["claude-launch", "--pid", "4242"]) == 0
    capsys.readouterr()

    monkeypatch.setenv("PATH", f"{windows_npm}:{base}")   # the login-time caller
    try:
        cli._real_tmux(cli._load_config()).new_detached_session(
            "crr-path-205", str(tmp_path), ["claude", "--resume", _PATH_205_SID])
        deadline = time.monotonic() + 5
        while not (ran.exists() and ran.read_text()) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert ran.read_text().split() == ["unit", gh]
    finally:
        subprocess.run(["tmux", "kill-server"], capture_output=True)


# --- _tab_spawner_with_reason (#195) ----------------------------------------

def test_tab_spawner_with_reason_has_no_reason_when_a_spawner_exists(monkeypatch):
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    monkeypatch.setattr(cli.tab_spawn_windows.WindowsTerminalSpawner, "available",
                        lambda self, probe=False: True)
    spawner, expected, reason = cli._tab_spawner_with_reason(cfg.Config())
    assert isinstance(spawner, cli.tab_spawn_windows.WindowsTerminalSpawner)
    assert expected is True and reason == ""


def test_tab_spawner_with_reason_returns_the_adapters_reason_under_wsl(monkeypatch):
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    monkeypatch.setattr(cli.tab_spawn_windows, "wt_path", lambda: None)
    monkeypatch.setattr(cli.tab_spawn_windows, "powershell_path", lambda: None)
    monkeypatch.setattr(cli.tab_spawn_windows, "interop_registered", lambda: True)
    monkeypatch.setattr(cli.tab_spawn_windows, "_stat_mount",
                        lambda p: (_ for _ in ()).throw(OSError(5, "Input/output error")))
    spawner, expected, reason = cli._tab_spawner_with_reason(cfg.Config())
    assert spawner is None and expected is True
    assert "/mnt/c" in reason and "Input/output error" in reason


def test_tab_spawner_with_reason_wsl_without_interop(monkeypatch):
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    monkeypatch.setattr(cli.tab_spawn_windows, "interop_registered", lambda: False)
    spawner, _expected, reason = cli._tab_spawner_with_reason(cfg.Config())
    assert spawner is None
    assert "WSLInterop" in reason


def test_tab_spawner_with_reason_headless_linux(monkeypatch):
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli.host, "is_wsl", lambda: False)
    monkeypatch.setattr(cli.os, "environ", {})
    spawner, expected, reason = cli._tab_spawner_with_reason(cfg.Config())
    assert spawner is None and expected is False
    assert "DISPLAY" in reason and "WAYLAND_DISPLAY" in reason


def test_tab_spawner_with_reason_linux_desktop_without_a_terminal(monkeypatch):
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli.host, "is_wsl", lambda: False)
    monkeypatch.setattr(cli.os, "environ", {"DISPLAY": ":0"})
    monkeypatch.setattr(cli.tab_spawn_linux, "detect", lambda *a, **k: None)
    spawner, expected, reason = cli._tab_spawner_with_reason(cfg.Config())
    assert spawner is None and expected is True
    assert "gnome-terminal" in reason and "konsole" in reason


def test_tab_spawner_with_reason_macos_without_a_terminal_app(monkeypatch):
    monkeypatch.setattr(cli.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(cli.tab_spawn.TerminalAppSpawner, "available", lambda self: False)
    spawner, expected, reason = cli._tab_spawner_with_reason(cfg.Config())
    assert spawner is None and expected is True
    assert "Terminal.app" in reason


def test_tab_spawner_with_reason_macos_names_only_the_chosen_app(monkeypatch):
    # crr checks one app (the chosen kind), so the reason must not claim it
    # looked for both.
    monkeypatch.setattr(cli.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(cli.tab_spawn.ITerm2Spawner, "available", lambda self: False)
    spawner, _expected, reason = cli._tab_spawner_with_reason(cfg.Config({"terminal": "iterm"}))
    assert spawner is None
    assert "iTerm.app" in reason and "Terminal.app" not in reason


def test_tab_spawner_with_reason_other_platform(monkeypatch):
    monkeypatch.setattr(cli.platform, "system", lambda: "Windows")
    spawner, expected, reason = cli._tab_spawner_with_reason(cfg.Config())
    assert spawner is None and expected is False
    assert reason


def test_tab_spawner_two_tuple_is_unchanged(monkeypatch):
    monkeypatch.setattr(cli.platform, "system", lambda: "Windows")
    assert cli._tab_spawner(cfg.Config()) == (None, False)


@pytest.mark.skipif(platform.system() not in ("Linux", "Darwin"), reason="needs the Linux or macOS boot adapter")
@pytest.mark.parametrize("command", ["untrack", "untmux"])
def test_untrack_and_untmux_refusal_names_the_reason(tmp_path, monkeypatch, capsys, command):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    name = "crr-reasontest"

    class _FakeTmux:
        def __init__(self, *a, **k):
            pass

        def available(self):
            return True

        def list_sessions(self):
            return {name}

        def attached_sessions(self):
            return set()

    monkeypatch.setattr(cli.tmux, "RealTmux", _FakeTmux)
    monkeypatch.setattr(cli, "_tab_spawner_with_reason",
                        lambda config, **k: (None, True, "R-EASON"))
    store = JournalStore(tmp_path)
    store.write(new_entry(
        pid=42, cwd=str(tmp_path), host="tmux", shell="zsh", boot_id="old-boot",
        now="2026-07-24T00:00:00Z", claude=_claude_field(),
    ))
    entry = store.read(42)
    entry["tmux_session"] = name
    store.write(entry)

    rc = cli.main([command, "42"])
    assert rc == 1
    assert "no terminal tab spawner available on this host: R-EASON" in capsys.readouterr().err


# --------------------------------------------------------------------------
# New session — the dashboard's folder picker (`/api/dirs`,
# `/api/new-session`) and `crr new`, through the REAL provider closures
# `_cmd_web` builds. tmux is faked; the filesystem is a real tmp_path, which
# is why these are POSIX-only (the web surface takes absolute POSIX paths).
# --------------------------------------------------------------------------

_posix_paths = pytest.mark.skipif(os.name == "nt", reason="absolute POSIX paths")


class FakeNewSessionTmux(FakeReauthTmux):
    """A tmux whose sessions exist once spawned — or die at once."""

    def __init__(self, *, dies_at_once=False, pane_pid=4242, **kw):
        super().__init__(**kw)
        self._live = set()
        self._dies_at_once = dies_at_once
        self._pane_pid = pane_pid

    def list_sessions(self):
        return set(self._live)

    def new_detached_session(self, name, cwd, argv):
        super().new_detached_session(name, cwd, argv)
        if not self._dies_at_once:
            self._live.add(name)

    def session_pid(self, name):
        return self._pane_pid if name in self._live or self._dies_at_once else None


def _new_session_web(monkeypatch, tmp_path, fake_tmux=None, overrides=None):
    home = tmp_path / "home"
    (home / "projects" / "crr").mkdir(parents=True)
    (home / ".cache").mkdir()
    set_home(monkeypatch, str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    sd = tmp_path / "state"
    sd.mkdir()
    if overrides:
        monkeypatch.setattr(cli, "_load_config", lambda: cfg.Config(overrides))
    sleeps = []
    monkeypatch.setattr(cli.time, "sleep", sleeps.append)
    monkeypatch.setattr(cli, "_resolve_service_bin", lambda _explicit: "/opt/crr/bin/crr")
    fake = fake_tmux or FakeNewSessionTmux()
    captured = _web_captured(monkeypatch, sd, fake_tmux=fake)
    return captured, fake, home, sd, sleeps


@_posix_paths
def test_web_dirs_provider_lists_home_and_validates_against_the_contract(tmp_path, monkeypatch):
    captured, _fake, home, _sd, _sleeps = _new_session_web(monkeypatch, tmp_path)
    out = captured["dirs_provider"]("", False)
    contracts.validate_dirs_payload(out)
    assert out["path"] == str(home) and out["home"] == str(home)
    assert [e["name"] for e in out["entries"]] == ["projects"]      # .cache hidden
    shown = captured["dirs_provider"](str(home), True)
    assert [e["name"] for e in shown["entries"]] == [".cache", "projects"]
    # No .claude.json on this fake home: trust is unknown, not "untrusted".
    assert out["trusted"] is None


@_posix_paths
def test_web_dirs_provider_reads_claude_codes_trust_record(tmp_path, monkeypatch):
    captured, _fake, home, _sd, _sleeps = _new_session_web(monkeypatch, tmp_path)
    proj = str(home / "projects" / "crr")
    (home / ".claude.json").write_text(json.dumps(
        {"projects": {proj: {"hasTrustDialogAccepted": True}}}))
    assert captured["dirs_provider"](proj, False)["trusted"] is True
    assert captured["dirs_provider"](str(home / "projects"), False)["trusted"] is False


@_posix_paths
def test_web_dirs_provider_suggests_folders_conversations_ran_in(tmp_path, monkeypatch):
    captured, _fake, home, sd, _sleeps = _new_session_web(monkeypatch, tmp_path)
    proj = str(home / "projects" / "crr")
    sid = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
    claude = {"session_id": sid, "sid_source": "injected",
              "started": "2026-12-30T00:00:00+00:00", "skip_permissions": False}
    store = JournalStore(sd)
    store.write(new_entry(pid=11, cwd=proj, host="tab", shell="zsh", boot_id="b",
                          now="2026-12-30T00:00:00+00:00", claude=claude))
    # A folder that no longer exists is not offered.
    store.write(new_entry(pid=12, cwd=str(home / "deleted"), host="tab", shell="zsh",
                          boot_id="b", now="2026-12-31T00:00:00+00:00",
                          claude={**claude, "session_id": "11111111-2222-4333-8444-555555555555"}))
    assert captured["dirs_provider"]("", False)["suggested"] == [proj]


@_posix_paths
def test_web_dirs_provider_raises_path_errors_the_route_can_map(tmp_path, monkeypatch):
    from crr.core import new_session
    captured, _fake, home, _sd, _sleeps = _new_session_web(monkeypatch, tmp_path)
    with pytest.raises(new_session.PathError) as exc:
        captured["dirs_provider"](str(home / "nope"), False)
    assert exc.value.status == 404
    with pytest.raises(new_session.PathError) as exc:
        captured["dirs_provider"]("relative", False)
    assert exc.value.status == 400


@_posix_paths
def test_web_new_session_starts_claude_in_the_folder_and_journals_it(tmp_path, monkeypatch):
    captured, fake, home, sd, sleeps = _new_session_web(monkeypatch, tmp_path)
    proj = str(home / "projects" / "crr")
    ok, message, degraded = captured["new_session_provider"](proj)
    assert ok, message
    (name, cwd, argv), = fake.new_session_calls
    assert cwd == proj and name.startswith("crr-")
    sid = name[len("crr-"):]
    assert contracts.valid_session_id(sid)
    assert argv[:2] == ["sh", "-c"] and "/opt/crr/bin/crr deregister" in argv[2]
    assert argv[4:] == ["--session-id", sid, "--remote-control", "crr"]
    entry = JournalStore(sd).read(4242)
    assert entry["cwd"] == proj and entry["tmux_session"] == name
    assert entry["claude"]["session_id"] == sid
    assert entry["claude"]["sid_source"] == "injected"
    assert f"tmux attach -t {name}" in message
    # The settle wait is the configured prior, not a bare literal.
    assert sleeps == [cfg.DEFAULTS["new_session_settle_seconds"]]
    # .claude.json is absent here, so no trust claim is made either way.
    assert degraded is False


def _enable_login(captured, passphrase="correct horse"):
    ok, message = captured["dashboard_auth_provider"](
        {"op": "enable", "passphrase": passphrase, "confirm": passphrase})
    assert ok, message


@_posix_paths
def test_web_new_session_provider_itself_refuses_a_prompt_while_the_login_is_off(
        tmp_path, monkeypatch):
    # The route already refuses (it sees the request's cookie). The provider
    # checks the store again, so a prompt cannot start a session by any path
    # into it while there is no passphrase.
    captured, fake, home, sd, sleeps = _new_session_web(monkeypatch, tmp_path)
    proj = str(home / "projects" / "crr")
    ok, message, _degraded = captured["new_session_provider"](proj, "hello")
    assert not ok and "login" in message
    assert captured["dashboard_auth_provider"]({"op": "dismiss-bootstrap"})[0]
    assert not captured["new_session_provider"](proj, "hello")[0]
    assert fake.new_session_calls == [] and sleeps == []
    assert JournalStore(sd).scan().entries == []
    # Without a prompt nothing changes.
    assert captured["new_session_provider"](proj)[0]
    assert captured["new_session_provider"](proj, None)[0]


@_posix_paths
def test_web_new_session_hands_the_first_prompt_to_claude_and_keeps_no_copy(tmp_path, monkeypatch):
    captured, fake, home, sd, _sleeps = _new_session_web(monkeypatch, tmp_path)
    _enable_login(captured)
    proj = str(home / "projects" / "crr")
    prompt = 'fix "the" bug; $(touch pwned) marker-5599\nthen stop'
    ok, message, _degraded = captured["new_session_provider"](proj, prompt)
    assert ok, message
    (name, _cwd, argv), = fake.new_session_calls
    sid = name[len("crr-"):]
    # One element, last, unchanged; not spliced into the sh script.
    assert argv[4:] == ["--session-id", sid, "--remote-control", "crr", prompt]
    assert "marker-5599" not in argv[2]
    assert "first prompt" in message and "marker-5599" not in message
    for path in sd.rglob("*"):
        if path.is_file():
            assert "marker-5599" not in path.read_text(encoding="utf-8")


@_posix_paths
def test_web_new_session_refuses_a_prompt_claude_would_read_as_a_flag(tmp_path, monkeypatch):
    captured, fake, home, sd, sleeps = _new_session_web(monkeypatch, tmp_path)
    _enable_login(captured)
    for prompt in ("--dangerously-skip-permissions", "-p hello", "x" * 8001):
        ok, message, _degraded = captured["new_session_provider"](
            str(home / "projects" / "crr"), prompt)
        assert not ok and "prompt" in message
    assert fake.new_session_calls == [] and sleeps == []
    assert JournalStore(sd).scan().entries == []


@_posix_paths
def test_web_new_session_prompt_limit_is_the_configured_prior(tmp_path, monkeypatch):
    captured, fake, home, _sd, _sleeps = _new_session_web(
        monkeypatch, tmp_path, overrides={"new_session_prompt_max_bytes": 12})
    _enable_login(captured)
    proj = str(home / "projects" / "crr")
    ok, message, _degraded = captured["new_session_provider"](proj, "thirteen chrs")
    assert not ok and "12" in message
    ok, _message, _degraded = captured["new_session_provider"](proj, "twelve chars")
    assert ok and fake.new_session_calls[0][2][-1] == "twelve chars"


@_posix_paths
def test_web_new_session_route_needs_the_login_for_a_prompt_end_to_end(tmp_path, monkeypatch):
    # The real closures and a real auth store: dismissed login -> a prompt
    # is refused and nothing starts; enabled login + its cookie -> it starts.
    from crr.core import web as web_mod
    captured, fake, home, sd, _sleeps = _new_session_web(monkeypatch, tmp_path)
    proj = str(home / "projects" / "crr")

    def post(body, cookie=None):
        headers = {"Host": "localhost", "Content-Type": "application/json"}
        if cookie:
            headers["Cookie"] = cookie
        auth_on = bool(captured["auth_enabled_fn"]())
        return web_mod.handle_request(
            "POST", "/api/new-session", headers, json.dumps(body).encode(),
            sessions_provider=captured["provider"],
            new_session_provider=captured["new_session_provider"],
            login_provider=captured["login_provider"],
            auth_enabled=auth_on, auth_check=captured["auth_check"],
            setup_mode=bool(captured["setup_mode_fn"]()),
            allowed_hosts={"localhost"}, allowed_suffixes=(".ts.net",))

    assert captured["dashboard_auth_provider"]({"op": "dismiss-bootstrap"})[0]
    r = post({"cwd": proj, "prompt": "hello"})
    assert r.status == 403 and fake.new_session_calls == []
    assert post({"cwd": proj}).status == 200             # no prompt: as before
    assert len(fake.new_session_calls) == 1

    ok, _msg = captured["dashboard_auth_provider"](
        {"op": "enable", "passphrase": "correct horse", "confirm": "correct horse"})
    assert ok
    assert post({"cwd": proj, "prompt": "hello"}).status == 401    # not logged in
    ok, _err, extra = captured["login_provider"]("correct horse")
    cookie = extra["Set-Cookie"].split(";", 1)[0]
    r = post({"cwd": proj, "prompt": "hello"}, cookie=cookie)
    assert r.status == 200, r.body
    assert fake.new_session_calls[-1][2][-1] == "hello"


@_posix_paths
def test_web_new_session_appears_on_the_dashboard_as_a_tracked_session(tmp_path, monkeypatch):
    captured, _fake, home, _sd, _sleeps = _new_session_web(monkeypatch, tmp_path)
    ok, _message, _degraded = captured["new_session_provider"](str(home / "projects" / "crr"))
    assert ok
    payload = captured["provider"]()
    contracts.validate_sessions_payload(payload)
    (card,) = payload["sessions"]
    assert card["cwd"] == str(home / "projects" / "crr")
    assert card["sid_source"] == "injected"


@_posix_paths
def test_web_new_session_in_an_untrusted_folder_is_degraded_not_failed(tmp_path, monkeypatch):
    captured, fake, home, _sd, _sleeps = _new_session_web(monkeypatch, tmp_path)
    (home / ".claude.json").write_text(json.dumps({"projects": {}}))
    ok, message, degraded = captured["new_session_provider"](str(home / "projects" / "crr"))
    assert ok and degraded
    assert "trust" in message.lower()
    assert len(fake.new_session_calls) == 1     # it still started
    # crr reports the trust state; it never writes Claude Code's record.
    assert json.loads((home / ".claude.json").read_text()) == {"projects": {}}


@_posix_paths
def test_web_new_session_withdraws_a_session_that_exited_at_once(tmp_path, monkeypatch):
    fake = FakeNewSessionTmux(dies_at_once=True)
    captured, _fake, home, sd, _sleeps = _new_session_web(monkeypatch, tmp_path, fake_tmux=fake)
    ok, message, _degraded = captured["new_session_provider"](str(home / "projects" / "crr"))
    assert not ok
    assert "exited" in message and "PATH" in message
    assert JournalStore(sd).scan().entries == []


@_posix_paths
def test_web_new_session_refuses_a_folder_that_is_not_there(tmp_path, monkeypatch):
    captured, fake, home, sd, sleeps = _new_session_web(monkeypatch, tmp_path)
    ok, message, _degraded = captured["new_session_provider"](str(home / "nope"))
    assert not ok and "not a directory" in message
    assert fake.new_session_calls == [] and sleeps == []
    assert JournalStore(sd).scan().entries == []


@_posix_paths
def test_web_new_session_can_be_switched_off_in_config(tmp_path, monkeypatch):
    captured, _fake, _home, _sd, _sleeps = _new_session_web(
        monkeypatch, tmp_path, overrides={"new_session": False})
    assert captured["dirs_provider"] is None
    assert captured["new_session_provider"] is None


@_posix_paths
def test_web_new_session_settle_zero_skips_the_wait_and_the_check(tmp_path, monkeypatch):
    fake = FakeNewSessionTmux(dies_at_once=True)
    captured, _fake, home, sd, sleeps = _new_session_web(
        monkeypatch, tmp_path, fake_tmux=fake,
        overrides={"new_session_settle_seconds": 0.0})
    ok, _message, _degraded = captured["new_session_provider"](str(home / "projects" / "crr"))
    assert ok and sleeps == []
    assert len(JournalStore(sd).scan().entries) == 1


@_posix_paths
def test_web_new_session_stops_at_the_configured_limit(tmp_path, monkeypatch):
    captured, fake, home, sd, _sleeps = _new_session_web(
        monkeypatch, tmp_path, overrides={"new_session_max_live": 2})
    proj = str(home / "projects" / "crr")
    fake._pane_pid = 4242
    assert captured["new_session_provider"](proj)[0]
    fake._pane_pid = 4243
    assert captured["new_session_provider"](proj)[0]
    fake._pane_pid = 4244
    ok, message, _degraded = captured["new_session_provider"](proj)
    assert not ok and "new_session_max_live" in message and "2" in message
    assert len(fake.new_session_calls) == 2
    entries = JournalStore(sd).scan().entries
    assert [e["origin"] for e in entries] == ["new-session", "new-session"]
    # One of them ends: its place is free again.
    fake._live.discard(entries[0]["tmux_session"])
    assert captured["new_session_provider"](proj)[0]


@_posix_paths
def test_web_new_session_limit_zero_is_no_limit(tmp_path, monkeypatch):
    captured, fake, home, _sd, _sleeps = _new_session_web(
        monkeypatch, tmp_path, overrides={"new_session_max_live": 0})
    proj = str(home / "projects" / "crr")
    for pane in range(5000, 5012):
        fake._pane_pid = pane
        assert captured["new_session_provider"](proj)[0]
    assert len(fake.new_session_calls) == 12


@_posix_paths
def test_cmd_new_counts_against_the_same_limit(tmp_path, monkeypatch, capsys):
    from crr.adapters import tmux
    home = tmp_path / "home"
    (home / "projects").mkdir(parents=True)
    set_home(monkeypatch, str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    sd = tmp_path / "state"
    sd.mkdir()
    monkeypatch.setattr(state_dir, "state_dir", lambda: sd)
    monkeypatch.setattr(cli, "_load_config", lambda: cfg.Config({"new_session_max_live": 1}))
    fake = FakeNewSessionTmux()
    monkeypatch.setattr(tmux, "RealTmux", lambda *a, **k: fake)
    monkeypatch.setattr(cli.time, "sleep", lambda _s: None)
    monkeypatch.setattr(cli, "_resolve_service_bin", lambda _explicit: "/opt/crr/bin/crr")
    assert cli.main(["new", str(home / "projects")]) == 0
    capsys.readouterr()
    fake._pane_pid = 4243
    assert cli.main(["new", str(home / "projects")]) == 2
    assert "new_session_max_live" in capsys.readouterr().err
    assert len(fake.new_session_calls) == 1


@_posix_paths
def test_web_pins_are_stored_and_come_back_in_the_listing(tmp_path, monkeypatch):
    from crr.core import pins
    captured, _fake, home, sd, _sleeps = _new_session_web(monkeypatch, tmp_path)
    proj, cache = str(home / "projects" / "crr"), str(home / ".cache")
    assert captured["dirs_provider"]("", False)["pinned"] == []
    assert captured["pins_provider"]("pin", proj) == (True, f"pinned {proj}", False)
    assert captured["pins_provider"]("pin", cache + "/")[0]
    out = captured["dirs_provider"]("", False)
    contracts.validate_dirs_payload(out)
    assert out["pinned"] == [{"path": proj, "exists": True}, {"path": cache, "exists": True}]
    assert out["pinned_degraded"] is False
    assert json.loads((sd / pins.FILENAME).read_text()) == {
        "v": contracts.PINS_STORE_VERSION, "dirs": [proj, cache]}
    # Pins are the same whichever folder is being listed.
    assert captured["dirs_provider"](proj, False)["pinned"] == out["pinned"]


@_posix_paths
def test_web_a_pinned_folder_that_is_deleted_stays_listed_until_unpinned(tmp_path, monkeypatch):
    captured, _fake, home, _sd, _sleeps = _new_session_web(monkeypatch, tmp_path)
    doomed = home / "projects" / "doomed"
    doomed.mkdir()
    assert captured["pins_provider"]("pin", str(doomed))[0]
    doomed.rmdir()
    assert captured["dirs_provider"]("", False)["pinned"] == [
        {"path": str(doomed), "exists": False}]
    ok, message, _degraded = captured["pins_provider"]("unpin", str(doomed))
    assert ok and "unpinned" in message
    assert captured["dirs_provider"]("", False)["pinned"] == []


@_posix_paths
def test_web_pin_refuses_what_is_not_a_folder_and_stops_at_the_cap(tmp_path, monkeypatch):
    captured, _fake, home, sd, _sleeps = _new_session_web(
        monkeypatch, tmp_path, overrides={"new_session_pin_cap": 1})
    (home / "file.txt").write_text("x")
    for bad in (str(home / "nope"), str(home / "file.txt"), "relative", "~"):
        assert not captured["pins_provider"]("pin", bad)[0]
    assert not (sd / "pinned_folders.json").exists()
    assert captured["pins_provider"]("pin", str(home / "projects"))[0]
    ok, message, _degraded = captured["pins_provider"]("pin", str(home / ".cache"))
    assert not ok and "new_session_pin_cap" in message


@_posix_paths
def test_web_an_unreadable_pin_file_is_reported_and_left_alone(tmp_path, monkeypatch):
    captured, _fake, home, sd, _sleeps = _new_session_web(monkeypatch, tmp_path)
    (sd / "pinned_folders.json").write_text("{not json")
    out = captured["dirs_provider"]("", False)
    contracts.validate_dirs_payload(out)
    assert out["pinned"] == [] and out["pinned_degraded"] is True
    ok, message, _degraded = captured["pins_provider"]("pin", str(home / "projects"))
    assert not ok and "pinned_folders.json" in message
    assert (sd / "pinned_folders.json").read_text() == "{not json"


@_posix_paths
def test_web_dirs_payload_reports_the_limits_and_the_live_count(tmp_path, monkeypatch):
    captured, fake, home, _sd, _sleeps = _new_session_web(
        monkeypatch, tmp_path,
        overrides={"new_session_max_live": 3, "new_session_prompt_max_bytes": 1234})
    out = captured["dirs_provider"]("", False)
    assert out["limits"] == {"prompt_max_bytes": 1234, "max_live": 3, "live": 0}
    assert captured["new_session_provider"](str(home / "projects" / "crr"))[0]
    assert captured["dirs_provider"]("", False)["limits"]["live"] == 1
    # tmux cannot say what is live: the count is unknown, never zero.
    fake.list_sessions = lambda: None
    out = captured["dirs_provider"]("", False)
    contracts.validate_dirs_payload(out)
    assert out["limits"]["live"] is None


@_posix_paths
def test_web_dirs_payload_says_whether_a_prompt_would_be_accepted(tmp_path, monkeypatch):
    # Pending, dismissed and "no passphrase" all mean a prompt is refused;
    # only a set passphrase with the login on means it is accepted.
    captured, _fake, _home, sd, _sleeps = _new_session_web(monkeypatch, tmp_path)
    assert captured["dirs_provider"]("", False)["prompt"] == "login-required"   # pending
    assert captured["dashboard_auth_provider"]({"op": "dismiss-bootstrap"})[0]
    assert captured["dirs_provider"]("", False)["prompt"] == "login-required"   # dismissed
    assert captured["dashboard_auth_provider"](
        {"op": "enable", "passphrase": "correct horse", "confirm": "correct horse"})[0]
    assert captured["dirs_provider"]("", False)["prompt"] == "available"
    assert captured["dashboard_auth_provider"]({"op": "disable", "current": "correct horse"})[0]
    assert captured["dirs_provider"]("", False)["prompt"] == "login-required"   # switched off


@_posix_paths
def test_web_pins_are_off_with_new_session(tmp_path, monkeypatch):
    captured, _fake, _home, _sd, _sleeps = _new_session_web(
        monkeypatch, tmp_path, overrides={"new_session": False})
    assert captured["pins_provider"] is None


# --- cloning a repository from the picker ----------------------------------

class FakeGitCloner:
    """Stands in for adapters.git_clone.SubprocessGitCloner: records the
    argv it was asked to run and creates the destination, nothing else."""

    calls: list = []
    has_git = True
    gate = None                 # a threading.Event to hold a clone open
    started = threading.Event()

    def available(self):
        return type(self).has_git

    def clone(self, argv, dest, *, timeout):
        from crr.core.ports import CloneRun
        type(self).calls.append((list(argv), dest, timeout))
        type(self).started.set()
        if type(self).gate is not None:
            type(self).gate.wait(10)
        if os.path.lexists(dest):
            return CloneRun("exists")
        os.mkdir(dest)
        return CloneRun("cloned")


def _clone_web(monkeypatch, tmp_path, overrides=None, login=True):
    from crr.adapters import git_clone
    FakeGitCloner.calls = []
    FakeGitCloner.has_git = True
    FakeGitCloner.gate = None
    FakeGitCloner.started = threading.Event()
    monkeypatch.setattr(git_clone, "SubprocessGitCloner", FakeGitCloner)
    captured, fake, home, sd, sleeps = _new_session_web(monkeypatch, tmp_path,
                                                        overrides=overrides)
    if login:
        _enable_login(captured)
    return captured, home, sd


_REPO = "https://github.com/acme/widget.git"


@_posix_paths
def test_web_clone_runs_the_fixed_git_command_into_a_new_folder(tmp_path, monkeypatch):
    from crr.core import clone
    captured, home, _sd = _clone_web(monkeypatch, tmp_path)
    parent = str(home / "projects")
    ok, message, path = captured["clone_provider"](parent, _REPO, None)
    assert ok, message
    assert path == f"{parent}/widget" and message == f"cloned into {parent}/widget"
    assert FakeGitCloner.calls == [
        (clone.clone_argv(_REPO, f"{parent}/widget"), f"{parent}/widget",
         cfg.DEFAULTS["new_session_clone_timeout_seconds"])]
    # The picker can list it straight away.
    names = [e["name"] for e in captured["dirs_provider"](parent, False)["entries"]]
    assert names == ["crr", "widget"]


@_posix_paths
def test_web_clone_uses_a_given_name_and_the_configured_time_limit(tmp_path, monkeypatch):
    captured, home, _sd = _clone_web(
        monkeypatch, tmp_path, overrides={"new_session_clone_timeout_seconds": 7})
    ok, _message, path = captured["clone_provider"](str(home / "projects"), _REPO, "mine")
    assert ok and path == str(home / "projects" / "mine")
    assert FakeGitCloner.calls[0][2] == 7


@_posix_paths
@pytest.mark.parametrize("url", [
    "ext::sh -c touch% /tmp/pwned",
    "--upload-pack=touch /tmp/pwned",
    "-oProxyCommand=x@host.example:repo.git",
    "git@-oProxyCommand=x:repo.git",
    "file:///etc",
    "/etc",
    "https://github.com/acme/widget.git\nx",
    "https://github.com/acme/widget.git\x00",
    "http://github.com/acme/widget.git",
    "https://user:secret@github.com/acme/widget.git",
])
def test_web_clone_refuses_a_hostile_address_and_runs_nothing(tmp_path, monkeypatch, url):
    captured, home, _sd = _clone_web(monkeypatch, tmp_path)
    before = sorted(p.name for p in tmp_path.rglob("*"))
    ok, message, path = captured["clone_provider"](str(home / "projects"), url, None)
    assert not ok and path is None and message.startswith("clone: ")
    assert FakeGitCloner.calls == []
    assert sorted(p.name for p in tmp_path.rglob("*")) == before


@_posix_paths
@pytest.mark.parametrize("name", ["..", "a/b", "../../escape", "-rf", "x\x00"])
def test_web_clone_refuses_a_name_that_is_not_one_plain_component(tmp_path, monkeypatch, name):
    captured, home, _sd = _clone_web(monkeypatch, tmp_path)
    ok, _message, path = captured["clone_provider"](str(home / "projects"), _REPO, name)
    assert not ok and path is None and FakeGitCloner.calls == []


@_posix_paths
def test_web_clone_refuses_a_parent_that_is_not_an_existing_directory(tmp_path, monkeypatch):
    captured, home, _sd = _clone_web(monkeypatch, tmp_path)
    (home / "file.txt").write_text("x")
    for parent in (str(home / "nope"), str(home / "file.txt"), "relative", "~"):
        ok, _message, path = captured["clone_provider"](parent, _REPO, None)
        assert not ok and path is None
    assert FakeGitCloner.calls == [] and not (home / "nope").exists()


@_posix_paths
def test_web_clone_never_lands_on_something_that_exists(tmp_path, monkeypatch):
    captured, home, _sd = _clone_web(monkeypatch, tmp_path)
    (home / "projects" / "crr" / "keep.txt").write_text("keep")
    ok, message, path = captured["clone_provider"](str(home / "projects"), _REPO, "crr")
    assert not ok and path is None and "already exists" in message
    assert (home / "projects" / "crr" / "keep.txt").read_text() == "keep"


@_posix_paths
def test_web_clone_provider_refuses_while_the_login_is_off(tmp_path, monkeypatch):
    # Pending first, then dismissed: neither is a login.
    captured, home, _sd = _clone_web(monkeypatch, tmp_path, login=False)
    parent = str(home / "projects")
    ok, message, path = captured["clone_provider"](parent, _REPO, None)
    assert not ok and path is None and "login" in message
    assert captured["dashboard_auth_provider"]({"op": "dismiss-bootstrap"})[0]
    assert not captured["clone_provider"](parent, _REPO, None)[0]
    assert FakeGitCloner.calls == [] and not (home / "projects" / "widget").exists()
    # Enabled, then disabled again.
    _enable_login(captured)
    assert captured["clone_provider"](parent, _REPO, None)[0]
    assert captured["dashboard_auth_provider"]({"op": "disable", "current": "correct horse"})[0]
    assert not captured["clone_provider"](parent, _REPO, "again")[0]
    assert len(FakeGitCloner.calls) == 1


@_posix_paths
def test_web_clone_is_one_at_a_time(tmp_path, monkeypatch):
    captured, home, _sd = _clone_web(monkeypatch, tmp_path)
    parent = str(home / "projects")
    FakeGitCloner.gate = threading.Event()
    results = []
    first = threading.Thread(
        target=lambda: results.append(captured["clone_provider"](parent, _REPO, "one")))
    first.start()
    try:
        # (time.sleep is stubbed in these tests; wait on the event.)
        assert FakeGitCloner.started.wait(10), "the first clone never started"
        ok, message, path = captured["clone_provider"](parent, _REPO, "two")
        assert not ok and path is None and "another clone" in message
        assert len(FakeGitCloner.calls) == 1
    finally:
        FakeGitCloner.gate.set()
        first.join(10)
    assert results and results[0][0] is True
    # The slot is free again afterwards.
    assert captured["clone_provider"](parent, _REPO, "two")[0]


@_posix_paths
def test_web_clone_slot_is_released_when_the_clone_raises(tmp_path, monkeypatch):
    captured, home, _sd = _clone_web(monkeypatch, tmp_path)
    parent = str(home / "projects")

    state = {"broken": True}
    real = FakeGitCloner.clone

    def sometimes(self, argv, dest, *, timeout):
        if state["broken"]:
            raise RuntimeError("adapter bug")
        return real(self, argv, dest, timeout=timeout)

    monkeypatch.setattr(FakeGitCloner, "clone", sometimes)
    with pytest.raises(RuntimeError):
        captured["clone_provider"](parent, _REPO, None)
    state["broken"] = False
    ok, message, _path = captured["clone_provider"](parent, _REPO, None)
    assert ok, message


@_posix_paths
def test_web_clone_can_be_switched_off_on_its_own(tmp_path, monkeypatch):
    captured, home, _sd = _clone_web(monkeypatch, tmp_path,
                                     overrides={"new_session_clone": False})
    assert captured["clone_provider"] is None
    # The rest of New session is untouched.
    assert captured["new_session_provider"] is not None
    assert captured["mkdir_provider"] is not None
    assert captured["dirs_provider"]("", False)["clone"] == "off"


@_posix_paths
def test_web_clone_is_off_with_new_session(tmp_path, monkeypatch):
    captured, _home, _sd = _clone_web(monkeypatch, tmp_path, overrides={"new_session": False})
    assert captured["clone_provider"] is None


@_posix_paths
def test_web_dirs_payload_says_whether_cloning_is_on_offer(tmp_path, monkeypatch):
    captured, _home, _sd = _clone_web(monkeypatch, tmp_path, login=False)
    assert captured["dirs_provider"]("", False)["clone"] == "login-required"     # pending
    assert captured["dashboard_auth_provider"]({"op": "dismiss-bootstrap"})[0]
    assert captured["dirs_provider"]("", False)["clone"] == "login-required"     # dismissed
    _enable_login(captured)
    out = captured["dirs_provider"]("", False)
    contracts.validate_dirs_payload(out)
    assert out["clone"] == "available"
    # No git on the host: said before the login, since logging in would not help.
    FakeGitCloner.has_git = False
    assert captured["dirs_provider"]("", False)["clone"] == "no-git"
    assert captured["dashboard_auth_provider"]({"op": "disable", "current": "correct horse"})[0]
    assert captured["dirs_provider"]("", False)["clone"] == "no-git"


@_posix_paths
def test_web_clone_route_end_to_end_needs_the_login(tmp_path, monkeypatch):
    # The real closures and a real auth store, through the router.
    from crr.core import web as web_mod
    captured, home, _sd = _clone_web(monkeypatch, tmp_path, login=False)
    body = {"parent": str(home / "projects"), "url": _REPO}

    def post(cookie=None):
        headers = {"Host": "localhost", "Content-Type": "application/json"}
        if cookie:
            headers["Cookie"] = cookie
        return web_mod.handle_request(
            "POST", "/api/clone", headers, json.dumps(body).encode(),
            sessions_provider=captured["provider"],
            clone_provider=captured["clone_provider"],
            login_provider=captured["login_provider"],
            auth_enabled=bool(captured["auth_enabled_fn"]()),
            auth_check=captured["auth_check"],
            setup_mode=bool(captured["setup_mode_fn"]()),
            allowed_hosts={"localhost"}, allowed_suffixes=(".ts.net",))

    assert post().status == 401                          # setup pending: nothing is served
    assert captured["dashboard_auth_provider"]({"op": "dismiss-bootstrap"})[0]
    r = post()
    assert r.status == 403 and FakeGitCloner.calls == []
    contracts.validate_folder_result(json.loads(r.body))

    _enable_login(captured)
    assert post().status == 401                          # login on, not logged in
    assert post(cookie="crr_session=forged").status == 401
    _ok, _err, extra = captured["login_provider"]("correct horse")
    cookie = extra["Set-Cookie"].split(";", 1)[0]
    r = post(cookie=cookie)
    assert r.status == 200, r.body
    reply = json.loads(r.body)
    contracts.validate_folder_result(reply)
    assert reply["path"] == str(home / "projects" / "widget")
    assert (home / "projects" / "widget").is_dir()
    assert post(cookie=cookie).status == 409             # it exists now


# --- _login_enabled_with_passphrase: "is the dashboard login ENABLED?" ------

def _auth_store(tmp_path):
    from crr.core import dashboard_auth
    return dashboard_auth.DashboardAuthStore(tmp_path)


def test_login_is_not_on_for_a_fresh_install(tmp_path):
    assert cli._login_enabled_with_passphrase(_auth_store(tmp_path)) is False        # pending


def test_login_is_not_on_when_the_setup_prompt_was_dismissed(tmp_path):
    store = _auth_store(tmp_path)
    store.dismiss_bootstrap()
    assert cli._login_enabled_with_passphrase(store) is False


def test_login_is_on_with_a_set_passphrase_and_the_login_enabled(tmp_path):
    store = _auth_store(tmp_path)
    store.enable("correct horse", "correct horse")
    assert cli._login_enabled_with_passphrase(store) is True
    store.change("correct horse", "battery staple", "battery staple")
    assert cli._login_enabled_with_passphrase(store) is True


def test_login_is_not_on_after_it_is_disabled(tmp_path):
    store = _auth_store(tmp_path)
    store.enable("correct horse", "correct horse")
    store.disable("correct horse")
    assert cli._login_enabled_with_passphrase(store) is False


@pytest.mark.parametrize("content", [
    "{not json",
    json.dumps({"v": 99, "login_enabled": True, "passphrase_hash": "aa",
                "passphrase_salt": "bb", "signing_secret": "cc"}),
    "[]",
])
def test_login_is_not_on_when_the_store_is_corrupt(tmp_path, content):
    # The gate is shut while the store is corrupt and nobody can log in, so
    # nothing that needs a logged-in user may be offered.
    from crr.core import dashboard_auth
    (tmp_path / dashboard_auth.FILENAME).write_text(content)
    assert cli._login_enabled_with_passphrase(_auth_store(tmp_path)) is False


@pytest.mark.parametrize("missing", ["passphrase_hash", "passphrase_salt", "signing_secret"])
def test_login_is_not_on_when_the_flag_is_set_but_there_is_nothing_to_log_in_with(
        tmp_path, missing):
    # A hand-edited file that says "enabled" with no passphrase behind it:
    # the flag alone must not count.
    from crr.core import dashboard_auth
    store = _auth_store(tmp_path)
    store.enable("correct horse", "correct horse")
    path = tmp_path / dashboard_auth.FILENAME
    data = json.loads(path.read_text())
    del data[missing]
    path.write_text(json.dumps(data))
    assert cli._login_enabled_with_passphrase(store) is False


def test_login_is_not_on_when_the_signing_secret_is_not_hex(tmp_path):
    from crr.core import dashboard_auth
    store = _auth_store(tmp_path)
    store.enable("correct horse", "correct horse")
    path = tmp_path / dashboard_auth.FILENAME
    data = json.loads(path.read_text())
    data["signing_secret"] = "not hex"
    path.write_text(json.dumps(data))
    assert cli._login_enabled_with_passphrase(store) is False


@_posix_paths
def test_web_mkdir_creates_one_real_folder_and_the_listing_then_shows_it(tmp_path, monkeypatch):
    captured, _fake, home, _sd, _sleeps = _new_session_web(monkeypatch, tmp_path)
    parent = str(home / "projects")
    ok, message, path = captured["mkdir_provider"](parent + "/", "fresh idea")
    assert ok, message
    assert (home / "projects" / "fresh idea").is_dir()
    # The reply names the folder, so the picker can go straight into it.
    assert path == f"{parent}/fresh idea"
    assert message == f"created {parent}/fresh idea"
    names = [e["name"] for e in captured["dirs_provider"](parent, False)["entries"]]
    assert names == ["crr", "fresh idea"]


@_posix_paths
@pytest.mark.parametrize("name", ["..", ".", "a/b", "../../escape", "", "-rf",
                                  "nul\x00", "new\nline", " pad"])
def test_web_mkdir_refuses_a_name_that_is_not_one_plain_component(tmp_path, monkeypatch, name):
    captured, _fake, home, _sd, _sleeps = _new_session_web(monkeypatch, tmp_path)
    before = sorted(p.name for p in tmp_path.rglob("*"))
    ok, message, path = captured["mkdir_provider"](str(home / "projects"), name)
    assert not ok and path is None and "folder name" in message
    assert sorted(p.name for p in tmp_path.rglob("*")) == before


@_posix_paths
def test_web_mkdir_refuses_a_parent_that_is_not_an_existing_directory(tmp_path, monkeypatch):
    captured, _fake, home, _sd, _sleeps = _new_session_web(monkeypatch, tmp_path)
    (home / "file.txt").write_text("x")
    for parent in (str(home / "nope"), str(home / "file.txt"), "relative", "~"):
        ok, _message, path = captured["mkdir_provider"](parent, "x")
        assert not ok and path is None
    assert not (home / "nope").exists()          # no parents were made


@_posix_paths
def test_web_mkdir_never_overwrites(tmp_path, monkeypatch):
    captured, _fake, home, _sd, _sleeps = _new_session_web(monkeypatch, tmp_path)
    (home / "projects" / "crr" / "keep.txt").write_text("keep")
    ok, message, path = captured["mkdir_provider"](str(home / "projects"), "crr")
    assert not ok and path is None and "already exists" in message
    assert (home / "projects" / "crr" / "keep.txt").read_text() == "keep"


@_posix_paths
def test_web_mkdir_is_off_with_new_session(tmp_path, monkeypatch):
    captured, _fake, _home, _sd, _sleeps = _new_session_web(
        monkeypatch, tmp_path, overrides={"new_session": False})
    assert captured["mkdir_provider"] is None


@_posix_paths
def test_cmd_new_starts_in_the_given_folder(tmp_path, monkeypatch, capsys):
    from crr.adapters import tmux
    home = tmp_path / "home"
    (home / "projects" / "crr").mkdir(parents=True)
    set_home(monkeypatch, str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    sd = tmp_path / "state"
    sd.mkdir()
    monkeypatch.setattr(state_dir, "state_dir", lambda: sd)
    fake = FakeNewSessionTmux()
    monkeypatch.setattr(tmux, "RealTmux", lambda *a, **k: fake)
    monkeypatch.setattr(cli.time, "sleep", lambda _s: None)
    monkeypatch.setattr(cli, "_resolve_service_bin", lambda _explicit: "/opt/crr/bin/crr")
    proj = str(home / "projects" / "crr")
    assert cli.main(["new", proj]) == 0
    assert fake.new_session_calls[0][1] == proj
    assert "started a new session" in capsys.readouterr().out
    # No DIR means the current directory.
    monkeypatch.chdir(home / "projects")
    assert cli.main(["new"]) == 0
    assert fake.new_session_calls[1][1] == str(home / "projects")


@_posix_paths
def test_cmd_new_prompt_flag_is_claudes_first_message(tmp_path, monkeypatch, capsys):
    from crr.adapters import tmux
    home = tmp_path / "home"
    (home / "projects" / "crr").mkdir(parents=True)
    set_home(monkeypatch, str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    sd = tmp_path / "state"
    sd.mkdir()
    monkeypatch.setattr(state_dir, "state_dir", lambda: sd)
    fake = FakeNewSessionTmux()
    monkeypatch.setattr(tmux, "RealTmux", lambda *a, **k: fake)
    monkeypatch.setattr(cli.time, "sleep", lambda _s: None)
    monkeypatch.setattr(cli, "_resolve_service_bin", lambda _explicit: "/opt/crr/bin/crr")
    proj = str(home / "projects" / "crr")
    assert cli.main(["new", proj, "--prompt", "summarise the README; then stop"]) == 0
    assert fake.new_session_calls[0][2][-1] == "summarise the README; then stop"
    out = capsys.readouterr().out
    assert "first prompt" in out and "summarise" not in out
    # A prompt claude would take for an option is refused, and nothing starts.
    assert cli.main(["new", proj, "--prompt=--dangerously-skip-permissions"]) == 2
    assert "prompt" in capsys.readouterr().err
    assert len(fake.new_session_calls) == 1


@_posix_paths
def test_cmd_new_reports_a_refusal_on_stderr_with_exit_2(tmp_path, monkeypatch, capsys):
    from crr.adapters import tmux
    set_home(monkeypatch, str(tmp_path))
    sd = tmp_path / "state"
    sd.mkdir()
    monkeypatch.setattr(state_dir, "state_dir", lambda: sd)
    fake = FakeNewSessionTmux()
    monkeypatch.setattr(tmux, "RealTmux", lambda *a, **k: fake)
    assert cli.main(["new", str(tmp_path / "nope")]) == 2
    assert "not a directory" in capsys.readouterr().err
    fake.available_ = False
    assert cli.main(["new", str(tmp_path)]) == 2
    assert "tmux is required" in capsys.readouterr().err


# --- the Scheduled Task watchdog's revivals get a baked PATH too (#191) ------
# On WSL without systemd the watchdog is `wsl.exe -e crr revive`, started
# from a fresh wsl.exe PATH where `claude` can be the Windows npm shim.
# `crr schtasks --install` records the resolved PATH in the state dir
# (revive_task_path.json) and `_real_tmux` reads it when no unit carries one.

from crr.adapters import scheduled_task as _scheduled_task
from crr.core import revive_path as _revive_path

# Bound at import: conftest answers "nothing recorded" and writes nothing
# for every test that does not ask for the real store.
_REAL_TASK_PATH_STORE = (
    _scheduled_task.record_revive_path,
    _scheduled_task.installed_revive_path,
    _scheduled_task.forget_revive_path,
)


def _task_path_store(monkeypatch, sd):
    """The real revive_task_path.json store, in the state dir ``sd``."""
    monkeypatch.setattr(state_dir, "state_dir", lambda: sd)
    for real in _REAL_TASK_PATH_STORE:
        monkeypatch.setattr(cli.scheduled_task, real.__name__, real)
    return sd / _revive_path.TASK_FILENAME


def test_real_tmux_spawns_with_the_scheduled_task_path(tmp_path, monkeypatch):
    _task_path_store(monkeypatch, tmp_path)
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    _scheduled_task.record_revive_path(tmp_path, "/home/u/.local/bin:/usr/bin", "t")
    built = []
    monkeypatch.setattr(cli.tmux, "RealTmux", lambda timeout, **k: built.append(k))
    cli._real_tmux(cli._load_config())
    assert built == [{"spawn_path": "/home/u/.local/bin:/usr/bin"}]


def test_real_tmux_prefers_the_systemd_unit_to_the_scheduled_task_record(tmp_path, monkeypatch):
    # systemd turned on later and `crr systemd --install` run: the unit is
    # the watchdog now, whatever an old task install left behind.
    _task_path_store(monkeypatch, tmp_path)
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli.systemd, "installed_revive_path", lambda home: "/svc/bin:/usr/bin")
    _scheduled_task.record_revive_path(tmp_path, "/task/bin:/usr/bin", "t")
    built = []
    monkeypatch.setattr(cli.tmux, "RealTmux", lambda timeout, **k: built.append(k))
    cli._real_tmux(cli._load_config())
    assert built == [{"spawn_path": "/svc/bin:/usr/bin"}]


def test_real_tmux_appends_the_captured_path_after_the_scheduled_tasks(tmp_path, monkeypatch):
    # #205 holds for this watchdog as for the others: the owner's other
    # tools come after the baked dirs, never before.
    _task_path_store(monkeypatch, tmp_path)
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    _scheduled_task.record_revive_path(tmp_path, "/home/u/.local/bin:/usr/bin", "t")
    interactive_path.record(tmp_path, "/mnt/c/npm:/usr/bin:/snap/bin", "2027-01-01T10:00:00+00:00")
    built = []
    monkeypatch.setattr(cli.tmux, "RealTmux", lambda timeout, **k: built.append(k))
    cli._real_tmux(cli._load_config())
    assert built == [{"spawn_path": "/home/u/.local/bin:/usr/bin:/mnt/c/npm:/snap/bin"}]


@pytest.mark.parametrize("system", ["Darwin", "Windows"])
def test_real_tmux_reads_the_scheduled_task_record_on_linux_only(tmp_path, monkeypatch, system):
    _task_path_store(monkeypatch, tmp_path)
    monkeypatch.setattr(cli.platform, "system", lambda: system)
    _scheduled_task.record_revive_path(tmp_path, "/task/bin", "t")
    built = []
    monkeypatch.setattr(cli.tmux, "RealTmux", lambda timeout, **k: built.append(k))
    cli._real_tmux(cli._load_config())
    assert built == [{"spawn_path": None}]


def _schtasks_host(monkeypatch, tmp_path, *, run_ok=True):
    """A WSL-like host for `crr schtasks`: schtasks.exe "found", its runs
    recorded, and tmux/ps/claude resolving under ``tmp_path``."""
    linux_bin = tmp_path / "home" / ".local" / "bin"
    windows_npm = tmp_path / "mnt" / "c" / "Users" / "u" / "AppData" / "Roaming" / "npm"
    for name in ("tmux", "ps", "claude"):
        _stub_exe(linux_bin / name, "exit 0")
    _stub_exe(windows_npm / "claude", "exit 1")
    _stub_exe(tmp_path / "win" / "schtasks.exe", "exit 0")
    monkeypatch.setenv("PATH", os.pathsep.join(
        [str(linux_bin), str(windows_npm), str(tmp_path / "win")]))
    ran = []
    monkeypatch.setattr(cli, "_run_commands", lambda cmds, label: ran.extend(cmds) or run_ok)
    return linux_bin, ran


@pytest.mark.skipif(os.name != "posix", reason="POSIX PATH lookup (':' separator, exec bits)")
def test_schtasks_install_records_the_path_revivals_will_run_with(tmp_path, monkeypatch, capsys):
    record = _task_path_store(monkeypatch, tmp_path / "state")
    linux_bin, ran = _schtasks_host(monkeypatch, tmp_path)

    assert cli.main(["schtasks", "--install", "--crr-bin", "/opt/crr/bin/crr"]) == 0
    cap = capsys.readouterr()

    created = [c for c in ran if c[0] == "schtasks.exe"]
    assert [c[c.index("/TN") + 1] for c in created] == ["CRR Revive", "CRR Web"]
    stored = json.loads(record.read_text(encoding="utf-8"))
    assert stored["v"] == contracts.REVIVE_TASK_PATH_STORE_VERSION
    assert stored["path"][:2] == ["/opt/crr/bin", str(linux_bin)]
    baked = _scheduled_task.installed_revive_path(tmp_path / "state")
    assert shutil.which("claude", path=baked) == str(linux_bin / "claude")
    # Said on the stream of the line it qualifies (#80), with the claude it finds.
    assert cap.err == ""
    assert cap.out.index("created watchdog") < cap.out.index(baked)
    assert str(linux_bin / "claude") in cap.out
    assert str(record) in cap.out


@pytest.mark.skipif(os.name != "posix", reason="POSIX PATH lookup (':' separator, exec bits)")
def test_a_revival_from_a_fresh_wsl_path_runs_the_claude_the_install_resolved(tmp_path, monkeypatch, capsys):
    # The whole #191 path: install in the owner's shell, then build the tmux
    # adapter as the task does, from a PATH that finds the Windows shim.
    _task_path_store(monkeypatch, tmp_path / "state")
    linux_bin, _ran = _schtasks_host(monkeypatch, tmp_path)
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    assert cli.main(["schtasks", "--install", "--crr-bin", "/opt/crr/bin/crr"]) == 0
    capsys.readouterr()

    windows_npm = tmp_path / "mnt" / "c" / "Users" / "u" / "AppData" / "Roaming" / "npm"
    monkeypatch.setenv("PATH", f"/usr/bin:/bin:{windows_npm}")     # what wsl.exe -e hands the task
    assert shutil.which("claude") == str(windows_npm / "claude")
    built = []
    monkeypatch.setattr(cli.tmux, "RealTmux", lambda timeout, **k: built.append(k))
    cli._real_tmux(cli._load_config())
    assert shutil.which("claude", path=built[0]["spawn_path"]) == str(linux_bin / "claude")


@pytest.mark.skipif(os.name != "posix", reason="POSIX PATH lookup (':' separator, exec bits)")
def test_schtasks_install_that_fails_records_no_path(tmp_path, monkeypatch, capsys):
    record = _task_path_store(monkeypatch, tmp_path / "state")
    _schtasks_host(monkeypatch, tmp_path, run_ok=False)
    assert cli.main(["schtasks", "--install", "--crr-bin", "/opt/crr/bin/crr"]) == 1
    assert not record.exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX PATH lookup (':' separator, exec bits)")
def test_schtasks_install_says_so_when_the_path_cannot_be_recorded(tmp_path, monkeypatch, capsys):
    record = _task_path_store(monkeypatch, tmp_path / "state")
    _schtasks_host(monkeypatch, tmp_path)

    def full_disk(sd, path_env, now):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(cli.scheduled_task, "record_revive_path", full_disk)
    assert cli.main(["schtasks", "--install", "--crr-bin", "/opt/crr/bin/crr"]) == 1
    cap = capsys.readouterr()
    # The tasks exist and work as a pre-#191 install does; say which half failed.
    assert "created watchdog + dashboard Scheduled Tasks" in cap.err
    assert "could not record" in cap.err and "No space left on device" in cap.err
    assert str(record) in cap.err
    assert "keep-awake" in cap.err
    assert "Traceback" not in cap.err


@pytest.mark.skipif(os.name != "posix", reason="POSIX PATH lookup (':' separator, exec bits)")
def test_schtasks_install_warns_when_the_baked_path_finds_no_claude(tmp_path, monkeypatch, capsys):
    _task_path_store(monkeypatch, tmp_path / "state")
    linux_bin, _ran = _schtasks_host(monkeypatch, tmp_path)
    (linux_bin / "claude").unlink()
    (tmp_path / "mnt" / "c" / "Users" / "u" / "AppData" / "Roaming" / "npm" / "claude").unlink()
    assert cli.main(["schtasks", "--install", "--crr-bin", "/opt/crr/bin/crr"]) == 0
    out = capsys.readouterr().out
    assert "WARNING" in out and "claude" in out
    assert "revived sessions will fail" in out


@pytest.mark.skipif(os.name != "posix", reason="POSIX PATH lookup (':' separator, exec bits)")
def test_schtasks_print_shows_the_path_and_writes_nothing(tmp_path, monkeypatch, capsys):
    record = _task_path_store(monkeypatch, tmp_path / "state")
    linux_bin, ran = _schtasks_host(monkeypatch, tmp_path)
    assert cli.main(["schtasks", "--crr-bin", "/opt/crr/bin/crr"]) == 0
    cap = capsys.readouterr()
    assert ran == [] and not record.exists()
    assert cap.err == ""
    would_bake = f"/opt/crr/bin:{linux_bin}"
    assert would_bake in cap.out
    assert str(linux_bin / "claude") in cap.out
    assert "recorded now: nothing" in cap.out
    # Every added line is a comment: the listing stays pasteable.
    added = cap.out[cap.out.index("# Remove with:"):]
    assert all(line.startswith("#") for line in added.splitlines())
    assert cap.out.rstrip().endswith("`crr power` will report the hold either way.")


@pytest.mark.skipif(os.name != "posix", reason="POSIX PATH lookup (':' separator, exec bits)")
def test_schtasks_print_shows_the_path_recorded_by_the_current_install(tmp_path, monkeypatch, capsys):
    _task_path_store(monkeypatch, tmp_path / "state")
    _schtasks_host(monkeypatch, tmp_path)
    _scheduled_task.record_revive_path(tmp_path / "state", "/old/bin:/usr/bin", "t")
    assert cli.main(["schtasks", "--crr-bin", "/opt/crr/bin/crr"]) == 0
    assert "recorded now: /old/bin:/usr/bin" in capsys.readouterr().out


@pytest.mark.parametrize("run_ok, rc", [(True, 0), (False, 1)])
def test_schtasks_uninstall_forgets_the_recorded_path(tmp_path, monkeypatch, capsys, run_ok, rc):
    # Like `crr systemd --uninstall` removing its unit files whether or not
    # disabling worked: a leftover record would keep steering revivals that
    # no task of this install starts any more.
    record = _task_path_store(monkeypatch, tmp_path)
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/fake/schtasks.exe")
    monkeypatch.setattr(cli, "_run_commands", lambda cmds, label: run_ok)
    _scheduled_task.record_revive_path(tmp_path, "/usr/bin", "t")
    assert cli.main(["schtasks", "--uninstall"]) == rc
    assert not record.exists()


def test_schtasks_uninstall_refused_without_schtasks_exe_keeps_the_record(tmp_path, monkeypatch, capsys):
    record = _task_path_store(monkeypatch, tmp_path)
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    _scheduled_task.record_revive_path(tmp_path, "/usr/bin", "t")
    assert cli.main(["schtasks", "--uninstall"]) == 2
    assert record.exists()


def _doctor_revival_line(capsys):
    lines = [line for line in capsys.readouterr().out.splitlines() if "revival PATH" in line]
    return lines[0] if lines else None


@pytest.mark.skipif(os.name != "posix", reason="POSIX PATH lookup (':' separator, exec bits)")
def test_doctor_shows_the_scheduled_tasks_revival_path(tmp_path, monkeypatch, capsys):
    _task_path_store(monkeypatch, tmp_path / "state")
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    claude = _stub_exe(tmp_path / "bin" / "claude", "exit 0")
    _scheduled_task.record_revive_path(tmp_path / "state", f"{tmp_path / 'bin'}:/usr/bin", "t")
    assert cli.main(["doctor"]) == 0
    line = _doctor_revival_line(capsys)
    assert line.startswith("  [ok  ] revival PATH")
    assert f"{tmp_path / 'bin'}:/usr/bin" in line
    assert "Scheduled Task" in line
    assert claude in line


@pytest.mark.skipif(os.name != "posix", reason="POSIX PATH lookup (':' separator, exec bits)")
def test_doctor_warns_when_the_revival_path_finds_no_claude(tmp_path, monkeypatch, capsys):
    _task_path_store(monkeypatch, tmp_path / "state")
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    _scheduled_task.record_revive_path(tmp_path / "state", str(tmp_path / "empty"), "t")
    assert cli.main(["doctor"]) == 0
    line = _doctor_revival_line(capsys)
    assert line.startswith("  [WARN] revival PATH")
    assert "no claude" in line


def test_doctor_shows_the_units_revival_path(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli.systemd, "installed_revive_path", lambda home: "/svc/bin:/usr/bin")
    assert cli.main(["doctor"]) == 0
    line = _doctor_revival_line(capsys)
    assert "/svc/bin:/usr/bin" in line and "crr-revive.service" in line


def test_doctor_warns_about_a_scheduled_task_installed_without_a_path(tmp_path, monkeypatch, capsys):
    # Installed before #191: it works as it always did, and doctor says what
    # that means and how to get the fix.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    monkeypatch.setattr(cli.scheduled_task, "crr_tasks_installed", lambda timeout: True)
    assert cli.main(["doctor"]) == 0
    line = _doctor_revival_line(capsys)
    assert line.startswith("  [WARN] revival PATH")
    assert "crr schtasks --install" in line


@pytest.mark.parametrize("wsl", [True, False])
def test_doctor_says_nothing_about_a_revival_path_without_a_watchdog(tmp_path, monkeypatch, capsys, wsl):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli.host, "is_wsl", lambda: wsl)
    if not wsl:
        monkeypatch.setattr(cli.scheduled_task, "crr_tasks_installed",
                            lambda timeout: pytest.fail("must not probe schtasks.exe off WSL"))
    assert cli.main(["doctor"]) == 0
    assert _doctor_revival_line(capsys) is None


# --- launchd plists and Scheduled Tasks carry the version stamp (#46) --------

from crr.core import artifact_stamp as _artifact_stamp


def test_schtasks_install_stamps_the_tasks_after_creating_them(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/fake/schtasks.exe")
    batches = []
    monkeypatch.setattr(cli, "_run_commands", lambda cmds, label: batches.append(cmds) or True)
    assert cli.main(["schtasks", "--install", "--crr-bin", "/usr/bin/crr"]) == 0
    stamp = _artifact_stamp.current().text()
    assert [[c[0] for c in batch] for batch in batches] == [
        ["schtasks.exe", "schtasks.exe"], ["powershell.exe", "powershell.exe"]]
    assert batches[1] == _scheduled_task.stamp_task_commands(stamp)
    cap = capsys.readouterr()
    assert cap.err == ""
    assert stamp in cap.out


def test_schtasks_install_does_not_stamp_tasks_it_could_not_create(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/fake/schtasks.exe")
    batches = []
    monkeypatch.setattr(cli, "_run_commands", lambda cmds, label: batches.append(cmds) or False)
    assert cli.main(["schtasks", "--install", "--crr-bin", "/usr/bin/crr"]) == 1
    assert len(batches) == 1


def test_schtasks_install_succeeds_when_only_the_stamp_fails(tmp_path, monkeypatch, capsys):
    # The watchdog and dashboard are installed and running; only their
    # label is missing. Said, and not made into a failed install.
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/fake/schtasks.exe")
    monkeypatch.setattr(cli, "_run_commands",
                        lambda cmds, label: cmds[0][0] != "powershell.exe")
    assert cli.main(["schtasks", "--install", "--crr-bin", "/usr/bin/crr"]) == 0
    cap = capsys.readouterr()
    assert "created watchdog + dashboard Scheduled Tasks" in cap.out
    assert "version stamp" in cap.err and "crr doctor" in cap.err
    assert _artifact_stamp.current().text() not in cap.out


def test_schtasks_print_names_the_stamp_and_runs_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli, "_run_commands", lambda cmds, label: pytest.fail("print must run nothing"))
    assert cli.main(["schtasks", "--crr-bin", "/usr/bin/crr"]) == 0
    out = capsys.readouterr().out
    line = next(l for l in out.splitlines() if _artifact_stamp.current().text() in l)
    assert line.startswith("#") and "Description" in line


def _doctor_stamp_lines(capsys):
    return [line for line in capsys.readouterr().out.splitlines() if "install stamp" in line]


def test_doctor_reports_systemd_units_generated_by_this_crr(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    systemd.write_units(systemd.unit_dir(tmp_path), {
        systemd.SERVICE_NAME: systemd.revive_service_unit("/x/crr", "/bin", "/state"),
        systemd.TIMER_NAME: systemd.revive_timer_unit(30),
    })
    assert cli.main(["doctor"]) == 0
    [line] = _doctor_stamp_lines(capsys)
    assert line.startswith("  [ok  ] install stamp (systemd units)")
    assert _artifact_stamp.current().text().removeprefix("generated by ") in line


def test_doctor_cannot_vouch_for_a_unit_another_crr_generated(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    systemd.write_units(systemd.unit_dir(tmp_path), {
        systemd.SERVICE_NAME: systemd.revive_service_unit("/x/crr", "/bin", "/state"),
        systemd.WEB_SERVICE_NAME: "# generated by crr 0.0.9 (config-defaults v4)\n[Unit]\n",
    })
    assert cli.main(["doctor"]) == 0
    [line] = _doctor_stamp_lines(capsys)
    assert line.startswith("  [unkn] install stamp (systemd units)")
    assert "crr-web.service" in line and "crr 0.0.9 (config-defaults v4)" in line
    assert "crr systemd --install" in line


def test_doctor_reports_launchd_agents_stamps_on_macos(tmp_path, monkeypatch, capsys):
    from crr.adapters import launchd
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(cli.platform, "system", lambda: "Darwin")
    launchd.write_agents(launchd.agent_dir(tmp_path), {
        launchd.REVIVE_PLIST: launchd.revive_agent_plist("/x/crr", "/usr/bin", 30),
        launchd.WEB_PLIST: '<?xml version="1.0"?><plist version="1.0"><dict/></plist>',   # pre-#46
    })
    assert cli.main(["doctor"]) == 0
    [line] = _doctor_stamp_lines(capsys)
    assert line.startswith("  [unkn] install stamp (launchd agents)")
    assert launchd.WEB_PLIST in line and "no version stamp" in line
    assert "crr launchd --install" in line


def test_doctor_reports_scheduled_task_stamps_on_wsl(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    monkeypatch.setattr(cli.scheduled_task, "task_stamps",
                        lambda timeout: [("CRR Revive", _artifact_stamp.current()), ("CRR Web", None)])
    assert cli.main(["doctor"]) == 0
    [line] = _doctor_stamp_lines(capsys)
    assert line.startswith("  [unkn] install stamp (Scheduled Tasks)")
    assert "CRR Web" in line and "crr schtasks --install" in line


def test_doctor_says_when_the_scheduled_tasks_could_not_be_asked(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    monkeypatch.setattr(cli.scheduled_task, "task_stamps", lambda timeout: None)
    assert cli.main(["doctor"]) == 0
    [line] = _doctor_stamp_lines(capsys)
    assert line.startswith("  [unkn] install stamp (Scheduled Tasks)")
    assert "schtasks.exe" in line


def test_doctor_has_no_stamp_line_with_nothing_installed(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli.host, "is_wsl", lambda: False)
    monkeypatch.setattr(cli.scheduled_task, "task_stamps",
                        lambda timeout: pytest.fail("must not query schtasks.exe off WSL"))
    assert cli.main(["doctor"]) == 0
    assert _doctor_stamp_lines(capsys) == []
