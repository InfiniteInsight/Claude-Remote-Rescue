"""End-to-end smoke of the Phase-1 Linux happy path — fully isolated.

Exercises register → claude-launch → crash → revive → status → web against
the REAL cli/reviver/tmux, with zero risk to anything real:

- a scratch ``XDG_STATE_HOME`` (never the user's state dir),
- a scratch ``HOME`` (never the user's ~/.claude transcripts),
- a scratch tmux server via ``TMUX_TMPDIR`` (killed in teardown),
- a throwaway ``sleep`` process as the "shell" pid (not a real session),
- a fake ``claude`` on PATH (so the revived tmux pane has something to run),
- an OS-assigned loopback port (never 8377 / the user's dashboard),
- a canned journal (never the host's: #176 — its size decided how long
  ``/api/diagnostics`` took, so the test failed on a machine with a 1 GB
  journal), with a tripwire ``journalctl`` on PATH that fails the test if
  anything runs the real command.

Gated to Linux + tmux; this is the local stand-in for the author-run
hardware acceptance test (minus the actual reboot).
"""

import json
import os
import platform
import shutil
import signal
import subprocess
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from crr import cli
from crr.adapters import diagnostics as journald
from crr.adapters import state_dir
from crr.core import contracts
from crr.core.journal import JournalStore

pytestmark = pytest.mark.skipif(
    platform.system() != "Linux" or shutil.which("tmux") is None,
    reason="e2e smoke needs Linux + tmux",
)


def _fake_claude(bindir):
    bindir.mkdir(parents=True, exist_ok=True)
    fake = bindir / "claude"
    # Word-form `claude --resume <sid>` must exec something that stays alive so
    # the revived tmux session persists long enough to observe.
    fake.write_text("#!/usr/bin/env bash\nexec sleep 300\n", encoding="utf-8")
    fake.chmod(0o755)
    return bindir


def _tripwire_journalctl(bindir, marker):
    """A ``journalctl`` that records that it ran and fails. It shadows the real
    one on PATH, so nothing in this test can read the host's journal, and the
    test can prove that nothing tried."""
    fake = bindir / "journalctl"
    fake.write_text(f'#!/usr/bin/env bash\necho "$@" >> {marker}\nexit 1\n',
                    encoding="utf-8")
    fake.chmod(0o755)


_OOM_LINE = ("Out of memory: Killed process 21373 (node) total-vm:95301400kB, "
             "anon-rss:81837596kB, file-rss:0kB, shmem-rss:0kB, UID:1000 "
             "pgtables:189128kB oom_score_adj:0")
_START_LINE = "2026-10-09T10:00:00+0000 host systemd[1]: Startup finished in 1.2s."
_BOOTS = [
    {"index": -1, "boot_id": "a" * 32,
     "first_entry": 1_790_000_000_000_000, "last_entry": 1_790_000_600_000_000},
    {"index": 0, "boot_id": "b" * 32,
     "first_entry": 1_790_000_700_000_000, "last_entry": 1_790_000_900_000_000},
]


def _canned_journal(monkeypatch):
    """Fake journalctl at the journald adapter's ``_run``, as
    tests/test_diagnostics_journald.py does: a fixed two-boot journal whose
    previous boot ended in an OOM kill. Everything above that boundary (the
    adapter's queries and parsing, gather_diagnostics, the endpoint) is real.
    Returns the list of queries made."""
    queries = []

    def fake_run(args, timeout):
        queries.append(list(args))
        if "--list-boots" in args:
            return json.dumps(_BOOTS)
        if "-p" in args:                        # previous-boot errors
            return f"{_OOM_LINE}\n"
        if "-t" in args:                        # system-manager starts
            return f"{_START_LINE}\n"
        if "-g" in args:                        # host events, with some noise
            return f"(CRON) info (Running @reboot jobs)\n{_OOM_LINE}\n"
        raise AssertionError(f"unexpected journalctl query: {args}")

    monkeypatch.setattr(journald, "available", lambda: True)
    monkeypatch.setattr(journald, "_run", fake_run)
    return queries


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    scratch = tmp_path / "state"
    home = tmp_path / "home"
    home.mkdir()
    bindir = _fake_claude(tmp_path / "bin")
    _tripwire_journalctl(bindir, tmp_path / "journalctl-was-run")
    monkeypatch.setattr(state_dir, "state_dir", lambda: scratch)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_STATE_HOME", str(scratch.parent))
    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path / "tmux"))
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ.get('PATH', '/usr/bin:/bin')}")
    (tmp_path / "tmux").mkdir()
    yield scratch
    subprocess.run(["tmux", "kill-server"], capture_output=True,
                   env={**os.environ, "TMUX_TMPDIR": str(tmp_path / "tmux")})


def test_register_launch_crash_revive_status_web(isolated, tmp_path, capsys, monkeypatch):
    scratch = isolated
    journal_queries = _canned_journal(monkeypatch)
    # 1. A throwaway process stands in for a shell that will "crash".
    sleeper = subprocess.Popen(["sleep", "300"])
    pid = sleeper.pid
    try:
        # 2. Register the shell + launch a claude session (injected sid).
        assert cli.main(["register", "--pid", str(pid), "--cwd", str(tmp_path),
                         "--shell", "bash", "--host", "tmux"]) == 0
        capsys.readouterr()
        assert cli.main(["claude-launch", "--pid", str(pid)]) == 0
        sid = capsys.readouterr().out.strip()
        assert len(sid) == 36  # a real uuid was journaled

        # 3. Crash: kill the shell pid so it classifies `crashed`.
        sleeper.send_signal(signal.SIGKILL)
        sleeper.wait()
        time.sleep(0.1)

        # 4. Revive: the reviver spawns `claude --resume <sid>` into tmux.
        assert cli.main(["revive"]) == 0
        capsys.readouterr()

        name = f"crr-{sid}"
        listed = subprocess.run(
            ["tmux", "list-sessions", "-F", "#{session_name}"],
            capture_output=True, text=True,
            env={**os.environ, "TMUX_TMPDIR": str(tmp_path / "tmux")},
        )
        assert name in listed.stdout, f"revived tmux session missing: {listed.stdout!r}"
        # Journal now records the tmux session — re-keyed onto the pid
        # actually running in the pane, since the revived claude never runs
        # the shim and would otherwise have no card at all (#58).
        store = JournalStore(scratch)
        entry = next(e for e in store.scan().entries
                     if (e.get("claude") or {}).get("session_id") == sid)
        assert entry["tmux_session"] == name
        assert entry["pid"] != pid

        # 5. status --json emits a contract-valid payload with the card.
        assert cli.main(["status", "--json"]) == 0
        payload = json.loads(capsys.readouterr().out)
        contracts.validate_sessions_payload(payload)
        # [#58] The card is keyed to the pid running in the pane now, not the
        # dead shell pid, so look it up by conversation.
        card = next(c for c in payload["sessions"] if c["session_id"] == sid)
        assert card["pid"] == entry["pid"] != pid
        # The entry is re-keyed onto the live claude in the pane (#58), so
        # `classify()` now returns LIVE — and the CARD still reads `parked`,
        # because the projection covers a tmux-hosted live entry too (spec
        # 2026-08-09, Phase 0). This is the only test in the suite with a
        # real tmux server, so it is the end-to-end proof that both
        # `cli._live_tmux_sessions` and the re-key reach the display.
        assert card["state"] == "parked"

        # 6. Serve the dashboard on an OS-assigned port and hit both APIs.
        config = cli._load_config()
        handler = cli.make_web_handler(
            lambda: cli.status.assemble_sessions(
                JournalStore(scratch).scan().entries,
                cli.boot_identity.detect(),
                cli.process_probe.PsProcessProbe(config.get("interop_timeout_seconds")),
            ),
            {"localhost", "127.0.0.1"}, (".ts.net",),
            # The journald source by name: on WSL the platform pick can be
            # the Windows one, which asks the real host's event log.
            diagnostics_provider=lambda: cli.gather_diagnostics(config, journald),
        )
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        port = server.server_address[1]
        assert port != 8377  # never the user's real dashboard port
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{port}/api/sessions",
                                         headers={"Host": "localhost"})
            with urllib.request.urlopen(req, timeout=5) as r:
                assert r.status == 200
                body = json.loads(r.read())
                contracts.validate_sessions_payload(body)
                # keyed to the pane's claude after the re-key (#58)
                assert any(c["session_id"] == sid for c in body["sessions"])

            req = urllib.request.Request(f"http://127.0.0.1:{port}/api/diagnostics",
                                         headers={"Host": "localhost"})
            with urllib.request.urlopen(req, timeout=10) as r:
                assert r.status == 200
                diag = json.loads(r.read())
                contracts.validate_diagnostics_payload(diag)
                # The canned journal, end to end: both boots, the OOM kill
                # (and not the @reboot noise), the restart marker, a verdict
                # that names the OOM, and nothing degraded.
                assert diag["source"] == "journald"
                assert diag["degraded"] == []
                assert [b["boot_id"] for b in diag["boots"]] == ["a" * 32, "b" * 32]
                assert diag["prev_boot_errors"] == [_OOM_LINE]
                assert diag["host_events"] == [_OOM_LINE, _START_LINE]
                assert "Out-of-memory" in diag["summary"][0]
            assert len(journal_queries) == 4   # the four journald sources
            # The host's journal was never read (#176).
            assert not (tmp_path / "journalctl-was-run").exists(), (
                "the e2e test ran journalctl: "
                + (tmp_path / "journalctl-was-run").read_text())
        finally:
            server.shutdown()
            server.server_close()
    finally:
        if sleeper.poll() is None:
            sleeper.send_signal(signal.SIGKILL)
            sleeper.wait()
