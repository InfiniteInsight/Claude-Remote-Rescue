"""Claude Code's own per-process state files (spec 2026-08-09, Phase 1).

`~/.claude/sessions/<pid>.json` is written by Claude Code itself and carries
`bridgeSessionId` (null when the phone link is down), `status`, and
`waitingFor`. Undocumented internal state: every read degrades to a missing
entry or an honest `field_present=False`, never to a fabricated value.
"""

import json

import pytest

from crr.adapters import session_state

SID_A = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
SID_B = "1234abcd-4e5f-4a6b-8c7d-9e0f1a2b3c4d"


def _write(home, pid, sid, **fields):
    d = home / ".claude" / "sessions"
    d.mkdir(parents=True, exist_ok=True)
    payload = {"pid": pid, "sessionId": sid}
    payload.update(fields)
    (d / f"{pid}.json").write_text(json.dumps(payload), encoding="utf-8")


def test_reads_a_connected_session(tmp_path):
    _write(tmp_path, 100, SID_A, bridgeSessionId="session_013C", status="idle")
    got = session_state.read_all(tmp_path)
    assert got[SID_A].bridge_session_id == "session_013C"
    assert got[SID_A].field_present is True
    assert got[SID_A].status == "idle"
    assert got[SID_A].pid == 100


def test_a_null_bridge_is_read_as_none_with_the_field_present(tmp_path):
    _write(tmp_path, 100, SID_A, bridgeSessionId=None, status="idle")
    got = session_state.read_all(tmp_path)
    assert got[SID_A].bridge_session_id is None
    assert got[SID_A].field_present is True   # null is an ANSWER, not an absence


def test_a_file_without_the_field_reports_field_present_false(tmp_path):
    _write(tmp_path, 100, SID_A, status="idle")
    assert session_state.read_all(tmp_path)[SID_A].field_present is False


def test_a_garbage_typed_bridge_field_is_not_a_readable_answer(tmp_path):
    # Neither a string nor null: a future Claude Code reshaping the field
    # (say to `{"id": ...}`) must not read as "the link is down". Folding it
    # into a bare None with field_present=True would make core classify it
    # `unreachable`, and the watchdog would kick a live process on the
    # strength of a value it could not parse. Unreadable degrades to unknown.
    _write(tmp_path, 100, SID_A, bridgeSessionId={"id": "session_013C"}, status="idle")
    got = session_state.read_all(tmp_path)
    assert got[SID_A].field_present is False
    assert got[SID_A].bridge_session_id is None


def test_waiting_for_is_carried(tmp_path):
    _write(tmp_path, 100, SID_A, bridgeSessionId=None,
           status="waiting", waitingFor="permission prompt")
    got = session_state.read_all(tmp_path)
    assert got[SID_A].status == "waiting"
    assert got[SID_A].waiting_for == "permission prompt"


def test_absent_waiting_for_is_an_empty_string_not_none(tmp_path):
    _write(tmp_path, 100, SID_A, bridgeSessionId=None, status="idle")
    assert session_state.read_all(tmp_path)[SID_A].waiting_for == ""


@pytest.mark.parametrize("stale_pid,live_pid", [(100, 200), (200, 100)])
def test_the_newest_file_wins_when_a_session_has_several(tmp_path, stale_pid, live_pid):
    # Observed live: one session id had NINETEEN state files from successive
    # claude processes. Only the newest describes the running one.
    #
    # Parametrised in BOTH directions on purpose. `Path.glob` yields files in
    # the filesystem's own order, which is neither sorted nor creation-
    # ordered, so a single direction lets an implementation that keeps the
    # first- or last-globbed file pass by luck. One of these two cases puts
    # the stale file last and the other puts it first, so mtime is the only
    # rule that satisfies both.
    import os, time
    _write(tmp_path, stale_pid, SID_A, bridgeSessionId=None, status="idle")
    _write(tmp_path, live_pid, SID_A, bridgeSessionId="session_new", status="busy")
    stale = tmp_path / ".claude" / "sessions" / f"{stale_pid}.json"
    os.utime(stale, (time.time() - 3600, time.time() - 3600))
    got = session_state.read_all(tmp_path)
    assert got[SID_A].pid == live_pid
    assert got[SID_A].bridge_session_id == "session_new"


def test_separate_sessions_are_kept_separate(tmp_path):
    _write(tmp_path, 100, SID_A, bridgeSessionId="session_a", status="idle")
    _write(tmp_path, 200, SID_B, bridgeSessionId=None, status="idle")
    got = session_state.read_all(tmp_path)
    assert got[SID_A].bridge_session_id == "session_a"
    assert got[SID_B].bridge_session_id is None


def test_a_corrupt_file_is_skipped_without_raising(tmp_path):
    d = tmp_path / ".claude" / "sessions"
    d.mkdir(parents=True)
    (d / "bad.json").write_text("{not json", encoding="utf-8")
    _write(tmp_path, 100, SID_A, bridgeSessionId="session_013C", status="idle")
    got = session_state.read_all(tmp_path)
    assert SID_A in got            # the good file still read
    assert len(got) == 1


def test_a_file_without_a_session_id_is_skipped(tmp_path):
    d = tmp_path / ".claude" / "sessions"
    d.mkdir(parents=True)
    (d / "9.json").write_text(json.dumps({"pid": 9}), encoding="utf-8")
    assert session_state.read_all(tmp_path) == {}


def test_a_missing_directory_is_empty_not_an_error(tmp_path):
    assert session_state.read_all(tmp_path) == {}


# --- archive_stale --------------------------------------------------------

def test_archive_stale_moves_dead_pid_files(tmp_path):
    _write(tmp_path, 100, SID_A, bridgeSessionId="session_a", status="idle")
    sessions_dir = tmp_path / ".claude" / "sessions"
    archived = session_state.archive_stale(
        home=tmp_path, is_alive=lambda pid: False,
    )
    assert archived == 1
    assert not (sessions_dir / "100.json").exists()
    assert (sessions_dir / "archive" / "100.json").exists()


def test_archive_stale_keeps_live_pid_files(tmp_path):
    _write(tmp_path, 100, SID_A, bridgeSessionId="session_a", status="idle")
    sessions_dir = tmp_path / ".claude" / "sessions"
    archived = session_state.archive_stale(
        home=tmp_path, is_alive=lambda pid: True,
    )
    assert archived == 0
    assert (sessions_dir / "100.json").exists()


def test_archive_stale_skips_non_numeric_filenames(tmp_path):
    d = tmp_path / ".claude" / "sessions"
    d.mkdir(parents=True)
    (d / "not-a-pid.json").write_text("{}", encoding="utf-8")
    archived = session_state.archive_stale(
        home=tmp_path, is_alive=lambda pid: False,
    )
    assert archived == 0
    assert (d / "not-a-pid.json").exists()


def test_archive_stale_on_missing_directory_is_zero(tmp_path):
    assert session_state.archive_stale(
        home=tmp_path, is_alive=lambda pid: False,
    ) == 0


def test_archive_stale_does_not_rearchive_already_archived(tmp_path):
    _write(tmp_path, 100, SID_A, bridgeSessionId="session_a", status="idle")
    session_state.archive_stale(home=tmp_path, is_alive=lambda pid: False)
    session_state.archive_stale(home=tmp_path, is_alive=lambda pid: False)
    archive_dir = tmp_path / ".claude" / "sessions" / "archive"
    assert len(list(archive_dir.glob("100.json"))) == 1


# --- read_pid_files: every file, for "is this conversation running?" (#160) --

def test_read_pid_files_returns_every_file_not_the_newest_per_session(tmp_path):
    # `read_all` keeps one file per session id. Liveness is asked per process:
    # the older file may be the one whose claude is still up.
    _write(tmp_path, 100, SID_A, procStart="84")
    _write(tmp_path, 200, SID_A, procStart="9001")
    _write(tmp_path, 300, SID_B)
    got = sorted(session_state.read_pid_files(tmp_path))
    assert got == [
        session_state.PidFile(pid=100, session_id=SID_A, proc_start="84"),
        session_state.PidFile(pid=200, session_id=SID_A, proc_start="9001"),
        session_state.PidFile(pid=300, session_id=SID_B, proc_start=None),
    ]


def test_read_pid_files_falls_back_to_the_filename_for_the_pid(tmp_path):
    d = tmp_path / ".claude" / "sessions"
    d.mkdir(parents=True)
    (d / "4242.json").write_text(json.dumps({"sessionId": SID_A}), encoding="utf-8")
    assert session_state.read_pid_files(tmp_path) == [
        session_state.PidFile(pid=4242, session_id=SID_A, proc_start=None)]


@pytest.mark.parametrize("payload", [
    "{not json",
    json.dumps(["a", "list"]),
    json.dumps({"pid": 100}),                          # no sessionId
    json.dumps({"pid": 100, "sessionId": ""}),
    json.dumps({"pid": 100, "sessionId": 7}),
    json.dumps({"pid": True, "sessionId": SID_A}),     # a bool is not a pid
    json.dumps({"pid": -5, "sessionId": SID_A}),
    json.dumps({"pid": "100", "sessionId": SID_A}),    # and the name is no help
])
def test_read_pid_files_skips_what_it_cannot_read(tmp_path, payload):
    d = tmp_path / ".claude" / "sessions"
    d.mkdir(parents=True)
    (d / "notapid.json").write_text(payload, encoding="utf-8")
    assert session_state.read_pid_files(tmp_path) == []


@pytest.mark.parametrize("value, want", [
    ("84", "84"), (84, "84"), ("", None), (None, None), (True, None),
    ({"ticks": 84}, None), (8.5, None),
])
def test_proc_start_is_carried_only_in_a_shape_it_can_be_compared_in(tmp_path, value, want):
    _write(tmp_path, 100, SID_A, procStart=value)
    (got,) = session_state.read_pid_files(tmp_path)
    assert got.proc_start == want


def test_read_pid_files_with_no_sessions_directory_is_empty(tmp_path):
    assert session_state.read_pid_files(tmp_path) == []


def test_read_pid_files_ignores_the_archive_of_stale_files(tmp_path):
    # `archive_stale` moves dead files into sessions/archive/. They are not
    # candidates: the glob is not recursive.
    _write(tmp_path, 100, SID_A)
    session_state.archive_stale(home=tmp_path, is_alive=lambda pid: False)
    assert session_state.read_pid_files(tmp_path) == []


# --- the Claude Code version (sessions contract v22) ------------------------

def _write_state(home, pid, **fields):
    sessions = home / ".claude" / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    data = {"pid": pid, "sessionId": "sid-v", "bridgeSessionId": None}
    data.update(fields)
    (sessions / f"{pid}.json").write_text(json.dumps(data), encoding="utf-8")


def test_read_all_carries_the_claude_code_version(tmp_path):
    _write_state(tmp_path, 41, version="2.1.358")
    assert session_state.read_all(tmp_path)["sid-v"].version == "2.1.358"


@pytest.mark.parametrize("fields", [
    {},                                   # an older Claude Code: no such key
    {"version": None},
    {"version": 2},
    {"version": {"major": 2}},            # a reshaped field is not a version
    {"version": "<script>alert(1)</script>"},
    {"version": "2." + "1" * 64},
])
def test_an_unreadable_version_is_absent_never_invented(tmp_path, fields):
    _write_state(tmp_path, 41, **fields)
    state = session_state.read_all(tmp_path)["sid-v"]
    assert state.version is None
    # ...and it does not spoil the rest of the file.
    assert state.pid == 41 and state.field_present is True


def test_session_state_version_defaults_to_unknown():
    # Every existing construction (tests, fakes) predates the field.
    state = session_state.SessionState(
        pid=1, bridge_session_id=None, field_present=True, status=None, waiting_for="")
    assert state.version is None
