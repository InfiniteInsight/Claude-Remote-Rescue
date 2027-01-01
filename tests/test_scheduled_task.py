"""Windows Scheduled Task builder tests (Phase 4). Pure; runs anywhere."""

import json
import os
import subprocess
import sys

import pytest

from crr.adapters import scheduled_task as st
from crr.core import contracts, revive_path


def test_interval_minutes_rounds_up_min_one():
    assert st.interval_minutes(30) == 1    # sub-minute -> 1
    assert st.interval_minutes(60) == 1
    assert st.interval_minutes(61) == 2
    assert st.interval_minutes(180) == 3


def test_revive_task_reenters_wsl_and_runs_crr_revive():
    cmd = st.create_revive_task_command("/usr/bin/crr", interval_seconds=120, distro="Ubuntu")
    assert cmd[:4] == ["schtasks.exe", "/Create", "/TN", st.REVIVE_TASK]
    tr = cmd[cmd.index("/TR") + 1]
    assert tr == "wsl.exe --distribution Ubuntu -e /usr/bin/crr revive"
    assert cmd[cmd.index("/MO") + 1] == "2"  # 120s -> 2 minutes
    assert "/SC" in cmd and cmd[cmd.index("/SC") + 1] == "MINUTE"


def test_revive_task_without_distro_omits_the_flag():
    cmd = st.create_revive_task_command("/usr/bin/crr", interval_seconds=30)
    tr = cmd[cmd.index("/TR") + 1]
    assert tr == "wsl.exe -e /usr/bin/crr revive"


def test_web_task_runs_at_logon_on_the_given_port():
    cmd = st.create_web_task_command("/usr/bin/crr", port=8377, distro="Ubuntu")
    tr = cmd[cmd.index("/TR") + 1]
    assert tr == "wsl.exe --distribution Ubuntu -e /usr/bin/crr web --port 8377"
    assert cmd[cmd.index("/SC") + 1] == "ONLOGON"


def test_delete_commands_target_both_tasks():
    cmds = st.delete_task_commands()
    names = {c[c.index("/TN") + 1] for c in cmds}
    assert names == {st.REVIVE_TASK, st.WEB_TASK}
    assert all(c[:2] == ["schtasks.exe", "/Delete"] for c in cmds)


# --- is crr installed as Scheduled Tasks? (#161, I4) -------------------------

def test_query_task_command():
    assert st.query_task_command(st.REVIVE_TASK) == [
        "schtasks.exe", "/Query", "/TN", "CRR Revive"]


def _fake_schtasks(monkeypatch, answers, calls):
    """``answers`` maps a task name to a return code or an exception."""
    monkeypatch.setattr(st.shutil, "which",
                        lambda name: "/mnt/c/Windows/system32/schtasks.exe")

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        answer = answers[argv[argv.index("/TN") + 1]]
        if isinstance(answer, BaseException):
            raise answer
        return subprocess.CompletedProcess(argv, answer, "", "")

    monkeypatch.setattr(st.subprocess, "run", fake_run)


@pytest.mark.real_service_probes
@pytest.mark.parametrize("answers, found", [
    ({"CRR Revive": 0, "CRR Web": 0}, True),
    ({"CRR Revive": 1, "CRR Web": 0}, True),      # a half install still counts
    ({"CRR Revive": 1, "CRR Web": 1}, False),
    # Failures and timeouts are "not found", never a traceback.
    ({"CRR Revive": subprocess.TimeoutExpired("schtasks.exe", 3), "CRR Web": 0}, False),
    ({"CRR Revive": OSError("interop off"), "CRR Web": 0}, False),
])
def test_crr_tasks_installed(monkeypatch, answers, found):
    calls = []
    _fake_schtasks(monkeypatch, answers, calls)
    assert st.crr_tasks_installed(3.0) is found
    assert calls[0][0] == st.query_task_command(st.REVIVE_TASK)
    assert all(0 < kwargs["timeout"] <= 3.0 for _, kwargs in calls)
    assert all(kwargs.get("stdout") is subprocess.DEVNULL for _, kwargs in calls)


# schtasks.exe answers in the OEM code page (cp850 here), which is not UTF-8.
# These run a real subprocess: a faked subprocess.run never decodes anything.
_CP850_NOT_FOUND = (
    "printf 'Erreur : le syst\\202me ne trouve pas la t\\203che sp\\202cifi\\202e.\\n'"
)


@pytest.mark.real_service_probes
@pytest.mark.skipif(sys.platform == "win32", reason="runs a #!/bin/sh stand-in")
def test_crr_tasks_installed_survives_non_utf8_output(monkeypatch, tmp_path):
    fake = tmp_path / "schtasks.exe"
    fake.write_bytes(
        b"#!/bin/sh\n"
        + _CP850_NOT_FOUND.encode() + b" >&2\n"
        + b"exit 1\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    assert st.crr_tasks_installed(5.0) is False


@pytest.mark.real_service_probes
@pytest.mark.skipif(sys.platform == "win32", reason="runs a #!/bin/sh stand-in")
def test_crr_tasks_installed_true_with_non_utf8_stdout(monkeypatch, tmp_path):
    fake = tmp_path / "schtasks.exe"
    fake.write_bytes(
        b"#!/bin/sh\n"
        + _CP850_NOT_FOUND.encode() + b"\n"
        + b"exit 0\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    assert st.crr_tasks_installed(5.0) is True


@pytest.mark.real_service_probes
def test_crr_tasks_installed_without_schtasks(monkeypatch):
    monkeypatch.setattr(st.shutil, "which", lambda name: None)
    monkeypatch.setattr(st.subprocess, "run",
                        lambda *a, **k: pytest.fail("must not run schtasks.exe"))
    assert st.crr_tasks_installed(3.0) is False


# --- the PATH revivals run with: revive_task_path.json (#191) ----------------
# The task runs `wsl.exe -e crr revive` from a fresh wsl.exe PATH, where
# `claude` can be the Windows npm shim. There is no unit file to bake a PATH
# into, and the task's own command line is the wrong place: schtasks caps
# /TR at 261 characters and a PATH dir can hold a space. So the install
# records the PATH in the state dir, and every revival reads it back.

NOW = "2027-01-01T10:00:00+00:00"


def _stored(sd):
    return json.loads((sd / revive_path.TASK_FILENAME).read_text(encoding="utf-8"))


def test_the_revive_task_command_carries_no_path():
    # Unchanged by #191, so a task installed before it is the same task.
    cmd = st.create_revive_task_command("/home/u/.local/bin/crr", interval_seconds=60, distro="Ubuntu")
    tr = cmd[cmd.index("/TR") + 1]
    assert "PATH" not in tr
    assert len(tr) < 261


@pytest.mark.real_service_probes
def test_record_revive_path_writes_the_v1_document(tmp_path):
    sd = tmp_path / "state" / "crr"       # not created yet
    assert st.record_revive_path(sd, "/home/u/.local/bin:/usr/bin:/mnt/c/Program Files/x", NOW)
    assert _stored(sd) == {
        "v": contracts.REVIVE_TASK_PATH_STORE_VERSION,
        "path": ["/home/u/.local/bin", "/usr/bin", "/mnt/c/Program Files/x"],
        "installed_at": NOW,
    }
    assert st.installed_revive_path(sd) == "/home/u/.local/bin:/usr/bin:/mnt/c/Program Files/x"
    assert [p.name for p in sd.iterdir()] == [revive_path.TASK_FILENAME]   # no temp file left


@pytest.mark.real_service_probes
def test_record_revive_path_drops_entries_a_pane_must_not_get(tmp_path):
    assert st.record_revive_path(tmp_path, "/usr/bin:.::bin:/usr/bin", NOW)
    assert st.installed_revive_path(tmp_path) == "/usr/bin"


@pytest.mark.real_service_probes
@pytest.mark.parametrize("path_env", [None, "", ".:bin"])
def test_record_revive_path_keeps_the_old_record_when_nothing_is_usable(tmp_path, path_env):
    assert st.record_revive_path(tmp_path, "/usr/bin", NOW)
    assert st.record_revive_path(tmp_path, path_env, NOW) is False
    assert st.installed_revive_path(tmp_path) == "/usr/bin"


@pytest.mark.real_service_probes
def test_installed_revive_path_is_none_without_a_record(tmp_path):
    # A task installed before #191: nothing recorded, today's behaviour.
    assert st.installed_revive_path(tmp_path) is None
    assert st.installed_revive_path(tmp_path / "missing") is None


@pytest.mark.real_service_probes
@pytest.mark.parametrize("content", [
    b"",
    b"{not json",
    b"\xff\xfe\x00",                                                    # not UTF-8
    b'{"v": 99, "path": ["/usr/bin"], "installed_at": "t"}',            # from the future
    b'{"v": 1, "path": ["bin"], "installed_at": "t"}',
    b"[" * 100000,                                                      # RecursionError
])
def test_installed_revive_path_never_raises_on_an_odd_file(tmp_path, content):
    (tmp_path / revive_path.TASK_FILENAME).write_bytes(content)
    assert st.installed_revive_path(tmp_path) is None


@pytest.mark.real_service_probes
def test_forget_revive_path_removes_the_record_and_is_quiet_without_one(tmp_path):
    st.record_revive_path(tmp_path, "/usr/bin", NOW)
    st.forget_revive_path(tmp_path)
    assert st.installed_revive_path(tmp_path) is None
    assert list(tmp_path.iterdir()) == []
    st.forget_revive_path(tmp_path)               # already gone
    st.forget_revive_path(tmp_path / "missing")   # no state dir at all
