"""A qwen session end to end, against a real tmux and a stand-in `qwen` (#146).

register → claude-launch --agent qwen → the shell dies → revive → status →
Close, through the real cli, reviver, process probe and tmux. And the #144
contract through the real exit hook: a revived qwen that exits 0 ends its
conversation.

Isolated the way tests/test_e2e_linux.py is, and for the same reasons:

- a scratch state directory, HOME and tmux server (``TMUX_TMPDIR``, killed
  in teardown): never the user's,
- a throwaway ``sleep`` as the "shell" pid,
- a stand-in ``qwen`` on an isolated PATH. It is a shell script that records
  its arguments and then becomes a sleeping Python whose argv0 says ``qwen``,
  so the process table reads as it would for a real one. No Qwen Code runs,
- a ``claude`` beside it that only records that it was run, so the test can
  prove nothing started one.
"""

import json
import os
import platform
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from crr import cli
from crr.adapters import process_probe, state_dir
from crr.core import agents, contracts
from crr.core.archive import ArchiveStore
from crr.core.journal import JournalStore

pytestmark = pytest.mark.skipif(
    platform.system() != "Linux" or shutil.which("tmux") is None,
    reason="e2e smoke needs Linux + tmux",
)


def _stand_ins(bindir: Path) -> None:
    bindir.mkdir(parents=True, exist_ok=True)
    qwen = bindir / "qwen"
    # Paths are written into the script: a tmux pane does not reliably
    # inherit the test's environment. `quit-after` makes it end cleanly, as
    # a /quit would, after a moment (so the reviver sees the pane first).
    qwen.write_text(
        "#!/usr/bin/env bash\n"
        f'echo "$*" >> "{bindir}/qwen-record"\n'
        f'if [ -f "{bindir}/quit-after" ]; then sleep "$(cat "{bindir}/quit-after")"; exit 0; fi\n'
        # A sleeping Python under argv0 `qwen`, keeping the arguments it was
        # given: what `ps` then shows is `qwen ... --resume <sid>`.
        f"exec -a qwen {sys.executable} -c 'import time; time.sleep(300)' \"$@\"\n",
        encoding="utf-8")
    qwen.chmod(0o755)
    claude = bindir / "claude"
    claude.write_text(f'#!/usr/bin/env bash\necho "$*" >> "{bindir}/claude-record"\n'
                      "exec sleep 300\n", encoding="utf-8")
    claude.chmod(0o755)


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    scratch = tmp_path / "crr"          # where a crr run from the pane resolves too
    scratch.mkdir()
    (scratch / "config.toml").write_text("qwen_tracking = true\n", encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()
    bindir = tmp_path / "bin"
    _stand_ins(bindir)
    monkeypatch.setattr(state_dir, "state_dir", lambda: scratch)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path / "tmux"))
    monkeypatch.delenv("TMUX", raising=False)
    for var in ("QWEN_HOME", "QWEN_RUNTIME_DIR"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ.get('PATH', '/usr/bin:/bin')}")
    (tmp_path / "tmux").mkdir()
    # A headless answer for tabs, and Claude's login left out of it entirely.
    monkeypatch.setattr(cli, "_tab_spawner", lambda config, **k: (None, False))
    monkeypatch.setattr(cli, "_resolve_auth",
                        lambda config: type("A", (), {"state": "unknown"})())
    yield scratch, bindir
    subprocess.run(["tmux", "kill-server"], capture_output=True,
                   env={**os.environ, "TMUX_TMPDIR": str(tmp_path / "tmux")})


def _tmux_sessions(tmp_path) -> str:
    return subprocess.run(
        ["tmux", "list-sessions", "-F", "#{session_name}"], capture_output=True, text=True,
        env={**os.environ, "TMUX_TMPDIR": str(tmp_path / "tmux")}).stdout


def _wait(predicate, timeout=15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.1)
    return predicate()


def _launch_and_crash(tmp_path, capsys) -> str:
    """A shell that started a tracked qwen, then died. Returns the session id."""
    sleeper = subprocess.Popen(["sleep", "300"])
    try:
        assert cli.main(["register", "--pid", str(sleeper.pid), "--cwd", str(tmp_path),
                         "--shell", "bash", "--host", "tab"]) == 0
        capsys.readouterr()
        assert cli.main(["claude-launch", "--pid", str(sleeper.pid), "--agent", "qwen"]) == 0
        sid = capsys.readouterr().out.strip()
        assert contracts.valid_session_id(sid)
    finally:
        sleeper.send_signal(signal.SIGKILL)
        sleeper.wait()
    time.sleep(0.1)
    return sid


def _records(bindir, name) -> list[str]:
    path = bindir / name
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def test_a_crashed_qwen_is_revived_shown_and_closed_as_qwen(
        isolated, tmp_path, capsys, monkeypatch):
    scratch, bindir = isolated
    # No exit hook here, so the pane process IS the stand-in qwen.
    monkeypatch.setattr(cli, "_resolve_service_bin", lambda _explicit: None)
    sid = _launch_and_crash(tmp_path, capsys)
    name = f"crr-{sid}"

    # Revive: the pane runs `qwen --resume <sid>`, and no claude.
    assert cli.main(["revive"]) == 0
    assert "revived 1" in capsys.readouterr().out
    assert name in _tmux_sessions(tmp_path)
    assert _wait(lambda: _records(bindir, "qwen-record") == [f"--resume {sid}"])
    assert _records(bindir, "claude-record") == []

    store = JournalStore(scratch)
    (entry,) = [e for e in store.scan().entries
                if (e.get("claude") or {}).get("session_id") == sid]
    assert entry["tmux_session"] == name and agents.kind_of(entry) == "qwen"

    # The card says which agent it is, and claims nothing of Claude Code's.
    assert cli.main(["status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    contracts.validate_sessions_payload(payload)
    (card,) = [c for c in payload["sessions"] if c["session_id"] == sid]
    assert card["agent"] == "qwen" and card["state"] == "parked"
    assert card["remote_control"] == "unknown" and card["claude_version"] is None
    assert card["context_pressure"] == "unknown" and card["model"] == ""

    # The real process table: the pane's process is a qwen and not a claude.
    assert _wait(lambda: process_probe.PsProcessProbe(5.0).agent_pids(
        [entry["pid"]], "qwen").get(entry["pid"]))
    controller = process_probe.PsProcessController(5.0)
    assert controller.claude_groups(entry["pid"], include_shell_group=True) == []
    assert controller.agent_groups(entry["pid"], "qwen", include_shell_group=True)
    assert sid in controller.agent_running_sids("qwen")
    assert sid not in controller.resume_session_ids()

    # A second pass leaves the running session alone.
    assert cli.main(["revive"]) == 0
    capsys.readouterr()
    assert _records(bindir, "qwen-record") == [f"--resume {sid}"]

    # Close ends that qwen, and the next pass does not bring it back.
    assert cli.main(["close", str(entry["pid"])]) == 0, capsys.readouterr().out
    assert _wait(lambda: name not in _tmux_sessions(tmp_path))
    assert cli.main(["revive"]) == 0
    capsys.readouterr()
    assert name not in _tmux_sessions(tmp_path)
    assert _records(bindir, "qwen-record") == [f"--resume {sid}"]
    assert _records(bindir, "claude-record") == []


_CRR_BIN = Path(sys.executable).parent / "crr"


@pytest.mark.skipif(not _CRR_BIN.exists(), reason="needs an installed crr console script")
def test_a_revived_qwen_that_exits_cleanly_ends_its_conversation(
        isolated, tmp_path, capsys, monkeypatch):
    # The exit hook's rule is the one #144 set for claude: only exit 0
    # deregisters. Here the hook is real, and so is the crr it calls.
    scratch, bindir = isolated
    monkeypatch.setattr(cli, "_resolve_service_bin", lambda _explicit: str(_CRR_BIN))
    (bindir / "quit-after").write_text("2\n", encoding="utf-8")
    sid = _launch_and_crash(tmp_path, capsys)

    assert cli.main(["revive"]) == 0
    assert "revived 1" in capsys.readouterr().out
    assert _wait(lambda: _records(bindir, "qwen-record") == [f"--resume {sid}"])

    def ended():
        return not any((e.get("claude") or {}).get("session_id") == sid
                       for e in JournalStore(scratch).scan().entries)

    assert _wait(ended), "a clean exit left the session journaled"
    record = ArchiveStore(scratch).read(sid)
    assert record["reason"] == "closed" and agents.kind_of(record["entry"]) == "qwen"

    # Closed is terminal: the watchdog does not resurrect it.
    assert cli.main(["revive"]) == 0
    capsys.readouterr()
    assert _records(bindir, "qwen-record") == [f"--resume {sid}"]
    assert _records(bindir, "claude-record") == []
