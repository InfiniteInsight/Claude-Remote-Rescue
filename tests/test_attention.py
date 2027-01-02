"""Sessions waiting on the person, as Claude Code's Notification hook reports
them (``crr.core.attention``): the input, the record, and when it stops
counting.

Every input here is written by the test in the shape Claude Code's hooks
reference documents. Names, folders and messages are made up.
"""

import json
import os
import stat
import sys

import pytest

from crr.core import attention, contracts

SID = "f1c7ed00-0000-4000-8000-00000000a001"
OTHER = "f1c7ed00-0000-4000-8000-00000000a002"
NOW = 1_800_000_000.0


def _input(notification_type="permission_prompt", sid=SID, **extra):
    payload = {
        "session_id": sid,
        "transcript_path": f"/fixture/home/.claude/projects/-fixture-proj/{sid}.jsonl",
        "cwd": "/fixture/made-up-project",
        "hook_event_name": "Notification",
        "message": "made-up: Claude needs your permission to use Bash",
        "notification_type": notification_type,
    }
    payload.update(extra)
    return json.dumps(payload)


# --- the input ------------------------------------------------------------------

@pytest.mark.parametrize("notification_type, kind", [
    ("permission_prompt", "permission"),
    ("idle_prompt", "idle"),
    ("elicitation_dialog", "question"),
    ("elicitation_url_dialog", "question"),
    ("agent_needs_input", "question"),
])
def test_the_types_that_mean_waiting_on_you(notification_type, kind):
    event = attention.parse_hook_input(_input(notification_type))
    assert event.session_id == SID and event.kind == kind
    assert event.notification_type == notification_type


@pytest.mark.parametrize("notification_type", [
    "auth_success", "auth_storage_failure", "elicitation_complete", "elicitation_response",
    "agent_completed", "quota_auto_resume_started", "plugin_notification",
    "made_up_future_type", "", "PERMISSION_PROMPT", None, 7, ["permission_prompt"],
])
def test_every_other_type_is_not_a_wait(notification_type):
    event = attention.parse_hook_input(_input(notification_type))
    assert event.kind is None


def test_a_missing_type_is_not_a_wait():
    payload = json.loads(_input())
    del payload["notification_type"]
    assert attention.parse_hook_input(json.dumps(payload)).kind is None


def test_the_kinds_are_the_contracts():
    assert set(attention.KIND_OF_TYPE.values()) == set(attention.KINDS)
    assert attention.KINDS == contracts.ATTENTION_KINDS


@pytest.mark.parametrize("raw, why", [
    (b"", "empty"),
    (b"   \n", "empty"),
    (b"not json", "not JSON"),
    (b"[1, 2]", "not an object"),
    (b'"permission_prompt"', "not an object"),
    (b"\xff\xfe", "not UTF-8"),
    (b"[" * 100_000, "not JSON"),
    (json.dumps({"hook_event_name": "SessionEnd", "session_id": SID}).encode(),
     "not a Notification event"),
    (json.dumps({"session_id": SID, "notification_type": "permission_prompt"}).encode(),
     "not a Notification event"),
])
def test_input_that_is_not_the_hooks_is_refused(raw, why):
    with pytest.raises(attention.HookRefusal) as err:
        attention.parse_hook_input(raw)
    assert why in str(err.value)


@pytest.mark.parametrize("sid", [
    None, "", 7, "not-a-uuid", "../../etc/passwd", "..", "/etc/passwd",
    SID + "/../x", SID + "\n", " " + SID, SID.replace("-", ""), "a" * 4096,
    "f1c7ed00-0000-4000-8000-00000000a001.json", "C:\\made-up\\path",
])
def test_a_session_id_that_is_not_one_is_refused(sid):
    with pytest.raises(attention.HookRefusal) as err:
        attention.parse_hook_input(_input(sid=sid))
    assert "session id" in str(err.value)
    assert str(sid) not in str(err.value) or not sid      # never echoed


def test_input_over_the_size_limit_is_refused_before_it_is_parsed():
    with pytest.raises(attention.HookRefusal) as err:
        attention.parse_hook_input(b" " * (attention.MAX_INPUT_BYTES + 1))
    assert "too large" in str(err.value)


def test_fields_claude_code_adds_later_change_nothing():
    event = attention.parse_hook_input(_input(title="made-up title", made_up_new_field={"a": 1}))
    assert event.kind == "permission"


# --- the message ------------------------------------------------------------------

def test_the_message_is_kept_as_one_clean_line():
    dirty = "made-up\x1b[31m red\x00\x07\r\n  second\tline \u202e reversed \ud800 end  "
    event = attention.parse_hook_input(_input(message=dirty))
    assert event.message == "made-up[31m red second line reversed end"
    for ch in event.message:
        assert ch.isprintable(), hex(ord(ch))


def test_a_huge_message_is_cut_to_the_named_cap():
    event = attention.parse_hook_input(_input(message="made-up " * 50_000))
    assert len(event.message) == attention.MESSAGE_MAX_CHARS
    assert 0 < attention.MESSAGE_MAX_CHARS <= 1000


@pytest.mark.parametrize("message", [None, 7, ["made-up"], {"text": "made-up"}])
def test_a_message_that_is_not_text_is_no_message(message):
    event = attention.parse_hook_input(_input(message=message))
    assert event.kind == "permission" and event.message == ""


@pytest.mark.parametrize("cwd, folder", [
    ("/fixture/made-up-project", "made-up-project"),
    ("/fixture/made-up-project/", "made-up-project"),
    ("C:\\fixture\\made-up-project", "made-up-project"),
    ("/", ""),
    ("", ""),
    (None, ""),
    (7, ""),
    ("/fixture/evil\x1b]0;title\x07name", "evil]0;titlename"),
    ("/fixture/" + "x" * 500, "x" * attention.FOLDER_MAX_CHARS),
])
def test_the_folder_is_the_base_name_only(cwd, folder):
    assert attention.parse_hook_input(_input(cwd=cwd)).folder == folder


# --- the record ---------------------------------------------------------------------

def test_a_wait_is_recorded_in_its_own_private_file(tmp_path):
    store = attention.AttentionStore(tmp_path)
    outcome = attention.handle(_input(), store, now=NOW)
    assert outcome.kind == attention.RECORDED and outcome.event.kind == "permission"
    path = tmp_path / "attention" / f"{SID}.json"
    assert json.loads(path.read_text()) == {
        "v": contracts.ATTENTION_STORE_VERSION,
        "session_id": SID,
        "kind": "permission",
        "message": "made-up: Claude needs your permission to use Bash",
        "at": NOW,
    }
    assert sorted(p.name for p in (tmp_path / "attention").iterdir()) == [f"{SID}.json"]
    if sys.platform != "win32":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")
def test_the_file_is_private_whatever_the_umask(tmp_path):
    old = os.umask(0)
    try:
        attention.AttentionStore(tmp_path).record(SID, "idle", "made-up", NOW)
    finally:
        os.umask(old)
    assert stat.S_IMODE((tmp_path / "attention" / f"{SID}.json").stat().st_mode) == 0o600


def test_a_newer_wait_replaces_the_older_one_for_the_same_session(tmp_path):
    store = attention.AttentionStore(tmp_path)
    attention.handle(_input("permission_prompt"), store, now=NOW)
    attention.handle(_input("idle_prompt", message="made-up: waiting for input"), store,
                     now=NOW + 90)
    attention.handle(_input("permission_prompt", sid=OTHER), store, now=NOW + 5)
    records = store.read_all()
    assert set(records) == {SID, OTHER}
    assert records[SID] == attention.Record(SID, "idle", "made-up: waiting for input", NOW + 90)
    assert records[OTHER].kind == "permission"


def test_a_type_that_is_not_a_wait_writes_nothing_and_clears_nothing(tmp_path):
    store = attention.AttentionStore(tmp_path)
    attention.handle(_input("permission_prompt"), store, now=NOW)
    outcome = attention.handle(_input("elicitation_complete"), store, now=NOW + 1)
    assert outcome.kind == attention.IGNORED and outcome.event.kind is None
    assert store.read_all()[SID].at == NOW
    outcome = attention.handle(_input("auth_success", sid=OTHER), store, now=NOW)
    assert outcome.kind == attention.IGNORED
    assert set(store.read_all()) == {SID}


@pytest.mark.parametrize("raw", [
    b"", b"not json", b"{}", b"[]", b"\xff", _input(sid="../../made-up").encode(),
    _input(sid="/fixture/abs").encode(), b"{" * 200_000,
    json.dumps({"hook_event_name": "Notification", "session_id": {"a": 1}}).encode(),
])
def test_hostile_input_writes_nothing_and_never_raises(tmp_path, raw):
    state = tmp_path / "state"
    outcome = attention.handle(raw, attention.AttentionStore(state), now=NOW)
    assert outcome.kind == attention.REFUSED and outcome.event is None
    assert not state.exists()
    assert list(tmp_path.iterdir()) == []


def test_a_record_that_cannot_be_written_is_a_refusal_not_an_error(tmp_path):
    blocker = tmp_path / "attention"
    blocker.write_text("a file where the directory should be")
    outcome = attention.handle(_input(), attention.AttentionStore(tmp_path), now=NOW)
    assert outcome.kind == attention.REFUSED and "could not be written" in outcome.detail
    assert outcome.event is None


def test_the_store_will_not_write_what_it_could_not_read_back(tmp_path):
    store = attention.AttentionStore(tmp_path)
    for bad in (("not-a-sid", "idle", "m", NOW), (SID, "made-up-kind", "m", NOW),
                (SID, "idle", "m", float("nan")), (SID, "idle", "m", -1),
                (SID, "idle", "x" * (attention.MESSAGE_MAX_CHARS + 1), NOW),
                (SID, "idle", "two\nlines", NOW)):
        with pytest.raises(ValueError):
            store.record(*bad)
    assert not (tmp_path / "attention").exists()


def test_files_this_build_does_not_understand_claim_nothing(tmp_path):
    store = attention.AttentionStore(tmp_path)
    store.record(SID, "idle", "made-up", NOW)
    folder = tmp_path / "attention"
    good = json.loads((folder / f"{SID}.json").read_text())
    (folder / f"{OTHER}.json").write_text(json.dumps(dict(good, v=99)))       # a later crr's
    third = "f1c7ed00-0000-4000-8000-00000000a003"
    (folder / f"{third}.json").write_text(json.dumps(good))                   # names another id
    (folder / "f1c7ed00-0000-4000-8000-00000000a004.json").write_text("{broken")
    (folder / "notes.txt").write_text("made-up")
    (folder / "not-a-sid.json").write_text(json.dumps(good))
    assert set(store.read_all()) == {SID}


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX links")
def test_a_link_in_the_store_is_never_followed(tmp_path):
    store = attention.AttentionStore(tmp_path)
    store.record(SID, "idle", "made-up", NOW)
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_text((tmp_path / "attention" / f"{SID}.json").read_text().replace(SID, OTHER))
    (tmp_path / "attention" / f"{OTHER}.json").symlink_to(elsewhere)
    assert set(store.read_all()) == {SID}
    assert store.sweep(lambda record: True, now=NOW, junk_age_seconds=0) == 1
    assert elsewhere.exists()


def test_a_missing_store_reads_as_no_waits(tmp_path):
    assert attention.AttentionStore(tmp_path / "nowhere").read_all() == {}


# --- when a record stops counting -----------------------------------------------------

def _record(at=NOW, kind="permission"):
    return attention.Record(SID, kind, "made-up", at)


def _verdict(record=None, **over):
    args = dict(now=NOW + 30, live=True, transcript_mtime=NOW - 10,
                clear_margin_seconds=2, max_age_hours=24)
    args.update(over)
    return attention.verdict(record or _record(), **args)


def test_a_fresh_record_of_a_live_session_counts():
    assert _verdict() == attention.WAITING
    assert attention.counts(attention.WAITING)


def test_a_transcript_written_after_the_record_plus_the_margin_clears_it():
    assert _verdict(transcript_mtime=NOW + 2) == attention.WAITING        # at the edge
    assert _verdict(transcript_mtime=NOW + 2.001) == attention.ANSWERED
    assert _verdict(transcript_mtime=NOW + 0.5, clear_margin_seconds=0) == attention.ANSWERED
    assert _verdict(transcript_mtime=NOW, clear_margin_seconds=0) == attention.WAITING


def test_a_transcript_time_that_could_not_be_read_keeps_the_record():
    # Unknown is not "answered".
    assert _verdict(transcript_mtime=None) == attention.WAITING_UNVERIFIED
    assert attention.counts(attention.WAITING_UNVERIFIED)


def test_a_record_past_the_age_limit_stops_counting():
    day = 24 * 3600
    assert _verdict(now=NOW + day) == attention.WAITING                  # at the edge
    assert _verdict(now=NOW + day + 1) == attention.EXPIRED
    assert _verdict(now=NOW + 3601, max_age_hours=1) == attention.EXPIRED
    assert _verdict(now=NOW + day + 1, transcript_mtime=None) == attention.EXPIRED


def test_a_session_that_is_not_live_has_no_wait():
    assert _verdict(live=False) == attention.NOT_LIVE
    assert _verdict(live=False, transcript_mtime=None) == attention.NOT_LIVE


def test_a_session_whose_liveness_could_not_be_told_is_not_shown_and_not_removed():
    verdict = _verdict(live=None)
    assert verdict == attention.LIVE_UNKNOWN
    assert not attention.counts(verdict) and not attention.stale(verdict)


def test_which_verdicts_count_and_which_let_the_file_go():
    everything = {attention.WAITING, attention.WAITING_UNVERIFIED, attention.ANSWERED,
                  attention.EXPIRED, attention.NOT_LIVE, attention.LIVE_UNKNOWN}
    assert {v for v in everything if attention.counts(v)} == {
        attention.WAITING, attention.WAITING_UNVERIFIED}
    assert {v for v in everything if attention.stale(v)} == {
        attention.ANSWERED, attention.EXPIRED, attention.NOT_LIVE}


def test_a_record_stamped_in_the_future_still_counts():
    # The clock was set back. Nothing is known to have answered it.
    assert _verdict(now=NOW - 500) == attention.WAITING


def test_what_a_card_shows():
    view = attention.card_view(attention.Record(SID, "question", "made-up question", NOW))
    assert view == {"kind": "question", "message": "made-up question",
                    "since": "2027-01-15T08:00:00+00:00"}
    contracts.validate_attention_view(view)


# --- the sweep ---------------------------------------------------------------------------

def test_the_sweep_removes_what_the_rule_says_and_only_that(tmp_path):
    store = attention.AttentionStore(tmp_path)
    store.record(SID, "idle", "made-up", NOW)
    store.record(OTHER, "permission", "made-up", NOW)
    removed = store.sweep(lambda record: record.session_id == SID, now=NOW,
                          junk_age_seconds=3600)
    assert removed == 1 and set(store.read_all()) == {OTHER}


def test_the_sweep_ages_out_junk_by_its_file_time_and_touches_nothing_else(tmp_path):
    store = attention.AttentionStore(tmp_path)
    store.record(SID, "idle", "made-up", NOW)
    folder = tmp_path / "attention"
    broken = folder / f"{OTHER}.json"
    broken.write_text("{broken")
    left_by_a_killed_hook = folder / ".f1c7ed00-0000-4000-8000-00000000a003.json.tmp"
    left_by_a_killed_hook.write_text("{")
    theirs = folder / "notes.txt"
    theirs.write_text("made-up")
    for path in (broken, left_by_a_killed_hook, theirs):
        os.utime(path, (NOW - 7200, NOW - 7200))
    assert store.sweep(lambda record: False, now=NOW, junk_age_seconds=86400) == 0
    assert store.sweep(lambda record: False, now=NOW, junk_age_seconds=3600) == 2
    assert sorted(p.name for p in folder.iterdir()) == [f"{SID}.json", "notes.txt"]


def test_a_sweep_whose_rule_fails_removes_nothing(tmp_path):
    store = attention.AttentionStore(tmp_path)
    store.record(SID, "idle", "made-up", NOW)

    def boom(_record):
        raise RuntimeError("made-up failure")

    assert store.sweep(boom, now=NOW, junk_age_seconds=0) == 0
    assert set(store.read_all()) == {SID}


# --- the log ---------------------------------------------------------------------------------

def _log(tmp_path):
    path = tmp_path / attention.LOG_FILENAME
    return path.read_text().splitlines() if path.exists() else []


def test_the_log_names_what_happened_and_never_the_message(tmp_path):
    store = attention.AttentionStore(tmp_path)
    secret = "made-up-secret-text"
    recorded = attention.handle(_input(message=secret, cwd=f"/fixture/{secret}"), store, now=NOW)
    attention.log(tmp_path, recorded, "2027-01-15T08:00:00+00:00", notify="sent", max_bytes=4096)
    ignored = attention.handle(_input("auth_success"), store, now=NOW)
    attention.log(tmp_path, ignored, "2027-01-15T08:00:01+00:00", notify="", max_bytes=4096)
    refused = attention.handle(b"not json " + secret.encode(), store, now=NOW)
    attention.log(tmp_path, refused, "2027-01-15T08:00:02+00:00", notify="", max_bytes=4096)
    lines = _log(tmp_path)
    assert lines == [
        f"2027-01-15T08:00:00+00:00 recorded type=permission_prompt kind=permission sid={SID} "
        "notify=sent",
        f"2027-01-15T08:00:01+00:00 ignored type=auth_success sid={SID} (not a wait)",
        "2027-01-15T08:00:02+00:00 refused (input is not JSON)",
    ]
    assert secret not in "\n".join(lines)


def test_an_unknown_type_is_named_only_when_it_looks_like_one(tmp_path):
    store = attention.AttentionStore(tmp_path)
    for odd in ("made_up_future_type", "Has Spaces And\nNewlines", "x" * 500):
        outcome = attention.handle(_input(odd), store, now=NOW)
        attention.log(tmp_path, outcome, "T", notify="", max_bytes=4096)
    lines = _log(tmp_path)
    assert "type=made_up_future_type" in lines[0]
    assert "type=" not in lines[1] and "type=" not in lines[2]
    assert len(lines) == 3


def test_the_log_is_cut_back_past_its_cap_and_zero_keeps_none(tmp_path):
    outcome = attention.handle(_input(), attention.AttentionStore(tmp_path), now=NOW)
    for n in range(200):
        attention.log(tmp_path, outcome, f"T{n:04d}", notify="off", max_bytes=2048)
    lines = _log(tmp_path)
    assert (tmp_path / attention.LOG_FILENAME).stat().st_size <= 2048
    assert lines[-1].startswith("T0199") and all(line.startswith("T0") for line in lines)
    other = tmp_path / "other"
    attention.log(other, outcome, "T", notify="off", max_bytes=0)
    assert not other.exists()


def test_a_record_from_before_crr_restarted_the_session_stops_counting():
    # The prompt went with the process that showed it.
    record = attention.Record("f1c7ed00-0000-4000-8000-00000000a0f1", "permission",
                              "made-up", 1_800_000_000.0)
    common = dict(now=record.at + 600, live=True, transcript_mtime=record.at - 60,
                  clear_margin_seconds=2, max_age_hours=24)
    assert attention.verdict(record, restarted_at=record.at + 1, **common) == attention.NOT_LIVE
    assert attention.stale(attention.NOT_LIVE)
    # Restarted BEFORE it asked (or never, or unknown): it is this process asking.
    for earlier in (record.at - 1, record.at, None):
        assert attention.verdict(record, restarted_at=earlier, **common) == attention.WAITING
