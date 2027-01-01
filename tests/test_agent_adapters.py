"""Adapters behind "a session carries which agent it is" (#146).

Two of them: where a non-Claude agent's transcript is (``agent_transcripts``)
and which processes are that agent (``process_probe``'s ``agent_*`` probes).

No real qwen or claude runs here. Processes are this Python, sleeping, under
an argv that says what the test needs, in a throwaway shell; transcript files are empty
files under a tmp directory laid out as Qwen Code's documentation describes
(``<data dir>/projects/<sanitized-cwd>/chats/<sessionId>.jsonl``).
"""

import os
import platform
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

from crr.adapters import agent_transcripts, process_probe
from crr.core import agents
from crr.core.ports import TranscriptProbe

SID = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
OTHER = "11111111-2222-4333-8444-555555555555"

_POSIX = pytest.mark.skipif(
    platform.system() not in ("Linux", "Darwin") or shutil.which("bash") is None,
    reason="needs ps and bash (exec -a)")


# --- transcripts ---------------------------------------------------------------

def _qwen_transcript(root, sid=SID, project="-home-u-proj"):
    path = root / "projects" / project / "chats" / f"{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")
    return path


def _source(tmp_path, env=None):
    return agent_transcripts.FileTranscriptSource(
        agents.get("qwen"), env=env or {}, home=tmp_path)


def test_a_qwen_transcript_is_found_under_the_home_default(tmp_path):
    path = _qwen_transcript(tmp_path / ".qwen")
    os.utime(path, (1_700_000_000, 1_700_000_000))
    assert _source(tmp_path).probe(SID) == TranscriptProbe(True, 1_700_000_000.0)


def test_it_is_found_whatever_the_project_directory_is_called(tmp_path):
    # crr does not redo qwen's directory naming: the id is the file name.
    _qwen_transcript(tmp_path / ".qwen", project="c--users-me-some project")
    assert _source(tmp_path).probe(SID).exists is True


@pytest.mark.parametrize("var", ["QWEN_RUNTIME_DIR", "QWEN_HOME"])
def test_it_is_found_under_a_directory_the_environment_names(var, tmp_path):
    _qwen_transcript(tmp_path / "elsewhere")
    assert _source(tmp_path, {var: str(tmp_path / "elsewhere")}).probe(SID).exists is True


def test_the_home_default_is_still_searched_when_the_environment_names_another(tmp_path):
    # The watchdog is a service: it may not have the variables the user's
    # shell had, and the shell may not have the ones the service has.
    _qwen_transcript(tmp_path / ".qwen")
    source = _source(tmp_path, {"QWEN_HOME": str(tmp_path / "empty")})
    assert source.probe(SID).exists is True


def test_a_transcript_that_is_not_found_is_unknown_never_confirmed_absent(tmp_path):
    # qwen's `advanced.runtimeOutputDir` setting moves these files where crr
    # does not look, and "confirmed absent" archives a session as
    # unresumable. Not finding one therefore proves nothing.
    assert _source(tmp_path).probe(SID) == TranscriptProbe(None, None)
    _qwen_transcript(tmp_path / ".qwen", sid=OTHER)
    assert _source(tmp_path).probe(SID) == TranscriptProbe(None, None)


def test_an_archived_chat_is_not_mistaken_for_a_resumable_one(tmp_path):
    archived = tmp_path / ".qwen" / "projects" / "-p" / "chats" / "archive" / f"{SID}.jsonl"
    archived.parent.mkdir(parents=True)
    archived.write_text("", encoding="utf-8")
    assert _source(tmp_path).probe(SID).exists is None


@pytest.mark.parametrize("junk", ["", "*", "../../etc/passwd", f"{SID}/../x", "abc"])
def test_a_value_that_is_not_a_session_id_never_reaches_the_filesystem(junk, tmp_path):
    _qwen_transcript(tmp_path / ".qwen")
    assert _source(tmp_path).probe(junk) == TranscriptProbe(None, None)
    assert _source(tmp_path).known(junk) is False


def test_known_is_true_only_for_a_transcript_that_was_found(tmp_path):
    _qwen_transcript(tmp_path / ".qwen")
    assert _source(tmp_path).known(SID) is True
    assert _source(tmp_path).known(OTHER) is False


def test_last_turn_is_not_read(tmp_path):
    # crr does not parse qwen's transcript format.
    _qwen_transcript(tmp_path / ".qwen")
    assert _source(tmp_path).last_turn(SID) is None


def test_the_claude_layout_is_described_the_same_way(tmp_path):
    path = tmp_path / ".claude" / "projects" / "-home-u-p" / f"{SID}.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("", encoding="utf-8")
    source = agent_transcripts.FileTranscriptSource(agents.get("claude"), env={}, home=tmp_path)
    assert source.probe(SID).exists is True


# --- processes -----------------------------------------------------------------

@pytest.fixture
def shell_with_agents(tmp_path):
    """A shell with three children: a `qwen`, a `node .../qwen`, a `claude`.

    Each is a sleeping bash under another argv0, in its own process group
    (the shell runs with job control, as an interactive one does). Yields
    ``(shell pid, {name: pid})``.

    The stand-in is bash and not this Python: the macOS framework build's
    `python3` is a launcher that execs the real interpreter again and so
    drops the argv0 it was given (seen on the macOS CI runners). bash keeps
    it; `tests/test_proc.py` stands in for claude the same way.
    """
    bindir = tmp_path / "bin"
    bindir.mkdir()
    # `sleep; :` and not a bare `sleep`: with one command bash would exec it
    # and the argv0 would become sleep's. The script a "node" runs is a file
    # called qwen, as an npm-installed qwen is.
    body = "sleep 300; :\n"
    sleeper = bindir / "sleeper.sh"
    sleeper.write_text(body, encoding="utf-8")
    qwen_js = bindir / "qwen"
    qwen_js.write_text(body, encoding="utf-8")
    script = (
        "set -m\n"
        f"(exec -a qwen bash {sleeper} --session-id {SID}) &\n"
        'echo "qwen $!"\n'
        f"(exec -a node bash {qwen_js} --resume {OTHER}) &\n"
        'echo "node $!"\n'
        f"(exec -a claude bash {sleeper} --resume {SID}) &\n"
        'echo "claude $!"\n'
        "echo ready\n"
        "wait\n"
    )
    proc = subprocess.Popen(["bash", "-c", script], stdout=subprocess.PIPE, text=True)
    pids = {}
    try:
        for line in proc.stdout:
            if line.strip() == "ready":
                break
            name, pid = line.split()
            pids[name] = int(pid)
        _wait_for_argv(pids)
        yield proc.pid, pids
    finally:
        for pid in pids.values():
            # The whole job (each is its own group under `set -m`), so the
            # stand-in's `sleep` goes with it.
            try:
                os.killpg(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        proc.kill()
        proc.wait(timeout=10)


def _wait_for_argv(pids, timeout=5.0):
    """Until each child has exec'd (its argv0 is no longer the subshell's)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        out = subprocess.run(["ps", "-o", "pid=,args=", "-p", ",".join(map(str, pids.values()))],
                             capture_output=True, text=True).stdout
        seen = {int(line.split()[0]): line.split()[1] for line in out.splitlines() if line.split()}
        if all(seen.get(pid) == name for name, pid in pids.items()):
            return
        time.sleep(0.05)
    raise AssertionError(f"children never took their argv: {seen!r}")


@_POSIX
def test_agent_pids_finds_each_agents_own_processes_and_no_others(shell_with_agents):
    shell, pids = shell_with_agents
    probe = process_probe.PsProcessProbe(5.0)
    assert sorted(probe.agent_pids([shell], "qwen")[shell]) == sorted(
        [pids["qwen"], pids["node"]])
    assert probe.agent_pids([shell], "claude")[shell] == [pids["claude"]]
    # The Claude probe is the one every existing caller uses: unchanged.
    assert probe.claude_pids([shell])[shell] == [pids["claude"]]


@_POSIX
def test_agent_groups_never_returns_the_other_agents_group(shell_with_agents):
    shell, pids = shell_with_agents
    controller = process_probe.PsProcessController(5.0)
    qwen_groups = controller.agent_groups(shell, "qwen")
    assert sorted(qwen_groups) == sorted([os.getpgid(pids["qwen"]), os.getpgid(pids["node"])])
    assert os.getpgid(pids["claude"]) not in qwen_groups
    assert controller.claude_groups(shell) == [os.getpgid(pids["claude"])]
    assert controller.agent_groups(shell, "claude") == controller.claude_groups(shell)


@_POSIX
def test_terminating_the_qwen_groups_leaves_the_claude_running(shell_with_agents):
    shell, pids = shell_with_agents
    controller = process_probe.PsProcessController(5.0)
    for pgid in controller.agent_groups(shell, "qwen"):
        controller.terminate_group(pgid, 2.0)
    probe = process_probe.PsProcessProbe(5.0)
    assert probe.agent_pids([shell], "qwen")[shell] == []
    assert probe.claude_pids([shell])[shell] == [pids["claude"]]


@_POSIX
def test_running_sids_are_kept_apart_by_agent(shell_with_agents):
    _shell, _pids = shell_with_agents
    controller = process_probe.PsProcessController(5.0)
    assert {SID, OTHER} <= controller.agent_running_sids("qwen")
    # The claude is running SID too, and that is Claude's set, not qwen's...
    assert SID in controller.resume_session_ids()
    # ...while the id only a qwen names is in no Claude answer at all.
    assert OTHER not in controller.resume_session_ids()
    assert controller.find_resume_process(OTHER) is None


def test_an_unreadable_process_table_finds_nothing_rather_than_guessing(monkeypatch):
    def boom(*a, **kw):
        raise OSError("no ps")

    monkeypatch.setattr(process_probe.subprocess, "run", boom)
    assert process_probe.PsProcessProbe(1.0).agent_pids([1], "qwen") == {}
    controller = process_probe.PsProcessController(1.0)
    assert controller.agent_groups(1, "qwen") == []
    assert controller.agent_running_sids("qwen") == set()


def test_an_agent_crr_does_not_know_matches_no_process():
    rows = [(10, 1, 10, "bash"), (11, 10, 11, "gemini --resume x")]
    assert process_probe._agent_child_pids(rows, 10, "gemini") == []


def test_the_stand_ins_are_bash_never_an_agent_binary():
    # Guard: every process the fixture above starts under an agent's name is
    # bash. Nothing here runs a real claude or qwen.
    source = Path(__file__).read_text(encoding="utf-8")
    fixture = source[source.index("def shell_with_agents"):source.index("def _wait_for_argv")]
    started = re.findall(r"exec -a (\w+) (\w+) ", fixture)
    assert [name for name, _ in started] == ["qwen", "node", "claude"]
    assert {program for _, program in started} == {"bash"}
