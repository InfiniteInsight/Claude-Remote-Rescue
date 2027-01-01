"""The SessionEnd hook's decision and crr's own record of deliberate ends (#170).

Claude Code's documented ``SessionEnd`` hook gives a ``session_id`` and a
``reason``. ``crr hook session-end`` reads that on stdin; this module is what
it decides with and where it writes. The settings-file half is in
``test_claude_hooks.py`` and ``test_claude_settings.py``; the commands are in
``test_cli_hooks.py``.

Nothing here runs Claude Code. The input shapes are the ones its hooks
reference documents.
"""

import json
import os

import pytest

from crr.core import contracts, session_end
from crr.core.flags import FlagStore
from crr.core.journal import new_entry

SID = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
OTHER_SID = "aaaaaaaa-1111-4111-8111-111111111111"


def _input(reason="prompt_input_exit", sid=SID, **extra):
    payload = {
        "session_id": sid,
        "transcript_path": f"/home/u/.claude/projects/-home-u-proj/{sid}.jsonl",
        "cwd": "/home/u/proj",
        "hook_event_name": "SessionEnd",
        "reason": reason,
    }
    payload.update(extra)
    return json.dumps(payload)


# --- the documented reasons ---------------------------------------------------

def test_the_reasons_are_the_ones_the_hooks_reference_documents():
    assert set(session_end.REASONS) == {
        "clear", "resume", "logout", "prompt_input_exit", "other",
        "bypass_permissions_disabled",
    }


def test_only_an_exit_from_the_prompt_is_deliberate():
    # `clear` and `resume` leave the process running, `logout` is about the
    # account, and `other` cannot be told from a kill or a crash.
    assert session_end.DELIBERATE_REASONS == {"prompt_input_exit"}
    assert session_end.DELIBERATE_REASONS <= set(session_end.REASONS)


# --- parsing ----------------------------------------------------------------

@pytest.mark.parametrize("reason", session_end.REASONS)
def test_every_documented_reason_parses(reason):
    event = session_end.parse_hook_input(_input(reason))
    assert event == session_end.HookEvent(SID, reason)


def test_bytes_parse_as_well_as_text():
    assert session_end.parse_hook_input(_input().encode()).session_id == SID


def test_fields_claude_code_adds_later_are_ignored():
    event = session_end.parse_hook_input(_input(permission_mode="default", prompt_id="x"))
    assert event.reason == "prompt_input_exit"


@pytest.mark.parametrize("raw, why", [
    ("", "empty"),
    ("   \n", "empty"),
    ("not json", "not JSON"),
    ("[]", "not an object"),
    ('"prompt_input_exit"', "not an object"),
    ("null", "not an object"),
    (b"\xff\xfe{}", "not UTF-8"),
    ("{" * 100_000, "not JSON"),                      # nesting bomb
    ("[" * 100_000 + "]" * 100_000, "not JSON"),
])
def test_input_that_is_not_one_json_object_is_refused(raw, why):
    with pytest.raises(session_end.HookRefusal) as exc:
        session_end.parse_hook_input(raw)
    assert why in str(exc.value)


def test_oversized_input_is_refused_without_being_parsed():
    big = _input(padding="x" * (session_end.MAX_INPUT_BYTES + 1))
    with pytest.raises(session_end.HookRefusal, match="too large"):
        session_end.parse_hook_input(big)


@pytest.mark.parametrize("payload, why", [
    (dict(hook_event_name="SessionStart"), "not a SessionEnd event"),
    (dict(hook_event_name=None), "not a SessionEnd event"),
    (dict(session_id="abc123"), "session id"),             # the docs' own placeholder
    (dict(session_id=SID + "\n"), "session id"),
    (dict(session_id="../../etc/passwd"), "session id"),
    (dict(session_id=None), "session id"),
    (dict(session_id=12), "session id"),
    (dict(reason="window_close"), "unknown reason"),
    (dict(reason="PROMPT_INPUT_EXIT"), "unknown reason"),
    (dict(reason=" prompt_input_exit"), "unknown reason"),
    (dict(reason=None), "unknown reason"),
    (dict(reason=["prompt_input_exit"]), "unknown reason"),
    (dict(reason=True), "unknown reason"),
])
def test_a_wrong_field_is_refused(payload, why):
    fields = json.loads(_input())
    fields.update(payload)
    with pytest.raises(session_end.HookRefusal) as exc:
        session_end.parse_hook_input(json.dumps(fields))
    assert why in str(exc.value)


@pytest.mark.parametrize("missing", ["session_id", "hook_event_name", "reason"])
def test_a_missing_field_is_refused(missing):
    fields = json.loads(_input())
    del fields[missing]
    with pytest.raises(session_end.HookRefusal):
        session_end.parse_hook_input(json.dumps(fields))


def test_a_refusal_never_echoes_the_input():
    # The message goes in a log file. It names the problem, not the bytes.
    hostile = "\x1b[2J\nrecorded reason=prompt_input_exit sid=" + SID
    with pytest.raises(session_end.HookRefusal) as exc:
        session_end.parse_hook_input(json.dumps(dict(json.loads(_input()), reason=hostile)))
    assert "\x1b" not in str(exc.value) and "\n" not in str(exc.value)
    assert SID not in str(exc.value)


# --- handling one event -----------------------------------------------------

def test_a_deliberate_end_is_recorded(tmp_path):
    store = session_end.SessionEndStore(tmp_path)
    outcome = session_end.handle(_input(), store, now=1000.5)
    assert outcome.kind == session_end.RECORDED
    assert (outcome.session_id, outcome.reason) == (SID, "prompt_input_exit")
    assert store.last_exits() == {SID: 1000.5}


@pytest.mark.parametrize("reason", sorted(set(session_end.REASONS) - session_end.DELIBERATE_REASONS))
def test_an_end_that_is_not_the_persons_choice_records_nothing(tmp_path, reason):
    store = session_end.SessionEndStore(tmp_path)
    outcome = session_end.handle(_input(reason), store, now=1000.0)
    assert outcome.kind == session_end.IGNORED
    assert (outcome.session_id, outcome.reason) == (SID, reason)
    assert store.last_exits() == {}
    assert not (tmp_path / session_end.DIRNAME).exists()


def test_malformed_input_is_a_refusal_and_records_nothing(tmp_path):
    store = session_end.SessionEndStore(tmp_path)
    outcome = session_end.handle("{", store, now=1000.0)
    assert outcome.kind == session_end.REFUSED
    assert outcome.session_id is None and outcome.reason is None
    assert "not JSON" in outcome.detail
    assert store.last_exits() == {}


def test_an_end_crr_caused_by_kicking_the_session_is_not_the_persons(tmp_path):
    # Kick stops claude and resumes the same conversation. Whatever reason
    # Claude Code gives for that stop, it was crr's doing.
    store = session_end.SessionEndStore(tmp_path)
    outcome = session_end.handle(_input(), store, now=1000.0, restarting=lambda: {SID})
    assert outcome.kind == session_end.IGNORED
    assert "kick" in outcome.detail
    assert store.last_exits() == {}


def test_a_kick_of_another_session_changes_nothing(tmp_path):
    store = session_end.SessionEndStore(tmp_path)
    outcome = session_end.handle(_input(), store, now=1000.0, restarting=lambda: {OTHER_SID})
    assert outcome.kind == session_end.RECORDED


def test_not_knowing_whether_crr_is_kicking_it_records_nothing(tmp_path):
    def unreadable():
        raise OSError("the journal is gone")

    store = session_end.SessionEndStore(tmp_path)
    outcome = session_end.handle(_input(), store, now=1000.0, restarting=unreadable)
    assert outcome.kind == session_end.REFUSED and "journal" in outcome.detail
    assert (outcome.session_id, outcome.reason) == (SID, "prompt_input_exit")
    assert store.last_exits() == {}


def test_the_kick_question_is_not_asked_for_an_end_that_records_nothing(tmp_path):
    def must_not_be_asked():
        raise AssertionError("asked")

    store = session_end.SessionEndStore(tmp_path)
    outcome = session_end.handle(_input("other"), store, now=1.0, restarting=must_not_be_asked)
    assert outcome.kind == session_end.IGNORED
    assert session_end.handle("{", store, now=1.0, restarting=must_not_be_asked).kind \
        == session_end.REFUSED


def test_a_store_that_cannot_be_written_is_a_refusal_not_an_exception(tmp_path):
    (tmp_path / session_end.DIRNAME).write_text("a file where the directory goes")
    outcome = session_end.handle(_input(), session_end.SessionEndStore(tmp_path), now=1.0)
    assert outcome.kind == session_end.REFUSED
    assert "could not be written" in outcome.detail


# --- which sessions crr is restarting -----------------------------------------

def _entry(pid, sid):
    return new_entry(pid=pid, cwd="/home/u/proj", host="tab", shell="zsh", boot_id="boot",
                     now="2026-07-25T12:00:00+00:00",
                     claude={"session_id": sid, "sid_source": "injected",
                             "started": "2026-07-24T00:00:00Z", "skip_permissions": False})


def test_restarting_names_sessions_with_an_armed_kick(tmp_path):
    flags = FlagStore(tmp_path)
    flags.arm_relaunch(41, SID, boot_id="boot")
    flags.arm_close(42, boot_id="boot")
    entries = [_entry(41, SID), _entry(42, OTHER_SID),
               new_entry(pid=43, cwd="/", host="tab", shell="zsh", boot_id="boot",
                         now="2026-07-25T12:00:00+00:00")]
    assert session_end.restarting_sids(entries, flags) == {SID}


def test_restarting_is_empty_with_no_flags(tmp_path):
    assert session_end.restarting_sids([_entry(41, SID)], FlagStore(tmp_path)) == set()


# --- the store ----------------------------------------------------------------

def test_a_record_is_one_versioned_file_per_session(tmp_path):
    session_end.SessionEndStore(tmp_path).record(SID, "prompt_input_exit", 1234.25)
    path = tmp_path / session_end.DIRNAME / f"{SID}.json"
    assert json.loads(path.read_text()) == {
        "v": contracts.SESSION_END_STORE_VERSION,
        "session_id": SID,
        "reason": "prompt_input_exit",
        "ended_at": 1234.25,
    }
    assert [p.name for p in path.parent.iterdir()] == [f"{SID}.json"]   # no temp file left


def test_a_later_end_replaces_an_earlier_one(tmp_path):
    store = session_end.SessionEndStore(tmp_path)
    store.record(SID, "prompt_input_exit", 100.0)
    store.record(SID, "prompt_input_exit", 300.0)
    store.record(OTHER_SID, "prompt_input_exit", 200.0)
    assert store.last_exits() == {SID: 300.0, OTHER_SID: 200.0}


@pytest.mark.parametrize("sid, reason, at", [
    ("../evil", "prompt_input_exit", 1.0),
    (SID, "other", 1.0),                   # only a deliberate reason is ever stored
    (SID, "made_up", 1.0),
    (SID, "prompt_input_exit", float("nan")),
    (SID, "prompt_input_exit", float("inf")),
    (SID, "prompt_input_exit", -5.0),
    (SID, "prompt_input_exit", True),
    (SID, "prompt_input_exit", "1000"),
])
def test_the_store_refuses_to_write_a_record_it_would_not_read(tmp_path, sid, reason, at):
    store = session_end.SessionEndStore(tmp_path)
    with pytest.raises(ValueError):
        store.record(sid, reason, at)
    assert store.last_exits() == {}


def test_a_missing_store_reads_as_no_ends(tmp_path):
    assert session_end.SessionEndStore(tmp_path / "nowhere").last_exits() == {}


def _plant(tmp_path, name, content):
    d = tmp_path / session_end.DIRNAME
    d.mkdir(parents=True, exist_ok=True)
    path = d / name
    path.write_text(content if isinstance(content, str) else json.dumps(content))
    return path


_GOOD = {"v": 1, "session_id": SID, "reason": "prompt_input_exit", "ended_at": 50.0}


@pytest.mark.parametrize("name, content", [
    (f"{SID}.json", "not json"),
    (f"{SID}.json", []),
    (f"{SID}.json", dict(_GOOD, v=2)),                       # from a later crr
    (f"{SID}.json", dict(_GOOD, v=True)),
    (f"{SID}.json", {k: v for k, v in _GOOD.items() if k != "v"}),
    (f"{SID}.json", dict(_GOOD, session_id=OTHER_SID)),      # not the file it claims to be
    (f"{SID}.json", dict(_GOOD, reason="other")),            # not deliberate to this build
    (f"{SID}.json", dict(_GOOD, ended_at="50")),
    (f"{SID}.json", dict(_GOOD, ended_at=True)),
    (f"{SID}.json", dict(_GOOD, ended_at=-1)),
    (f"{SID}.json", dict(_GOOD, extra="field")),
    ("not-a-session.json", dict(_GOOD)),
    (f"{SID}.txt", dict(_GOOD)),
    (f".{SID}.json.tmp", dict(_GOOD)),
])
def test_a_file_the_store_did_not_write_is_no_claim_of_an_end(tmp_path, name, content):
    _plant(tmp_path, name, content)
    _plant(tmp_path, f"{OTHER_SID}.json", dict(_GOOD, session_id=OTHER_SID, ended_at=70.0))
    # The odd file is skipped; the good one beside it still counts.
    assert session_end.SessionEndStore(tmp_path).last_exits() == {OTHER_SID: 70.0}


def test_a_record_under_another_sessions_name_closes_neither(tmp_path):
    _plant(tmp_path, f"{SID}.json", dict(_GOOD, session_id=OTHER_SID))
    assert session_end.SessionEndStore(tmp_path).last_exits() == {}


def test_an_int_timestamp_reads_as_a_float(tmp_path):
    _plant(tmp_path, f"{SID}.json", dict(_GOOD, ended_at=50))
    exits = session_end.SessionEndStore(tmp_path).last_exits()
    assert exits == {SID: 50.0} and isinstance(exits[SID], float)


def test_a_directory_named_like_a_record_is_skipped(tmp_path):
    (tmp_path / session_end.DIRNAME / f"{SID}.json").mkdir(parents=True)
    assert session_end.SessionEndStore(tmp_path).last_exits() == {}


# --- pruning ------------------------------------------------------------------

_DAY = 86400.0


def test_prune_drops_records_older_than_the_window(tmp_path):
    store = session_end.SessionEndStore(tmp_path)
    now = 100 * _DAY
    store.record(SID, "prompt_input_exit", now - 31 * _DAY)
    store.record(OTHER_SID, "prompt_input_exit", now - 29 * _DAY)
    assert store.prune(now, keep_days=30) == 1
    assert store.last_exits() == {OTHER_SID: now - 29 * _DAY}


def test_prune_judges_an_unreadable_file_by_its_mtime(tmp_path):
    store = session_end.SessionEndStore(tmp_path)
    now = 100 * _DAY
    old = _plant(tmp_path, f"{SID}.json", "garbage")
    fresh = _plant(tmp_path, f"{OTHER_SID}.json", "garbage")
    stale_tmp = _plant(tmp_path, f".{SID}.json.tmp", "half a write")
    for path in (old, stale_tmp):
        os.utime(path, (now - 40 * _DAY, now - 40 * _DAY))
    os.utime(fresh, (now - _DAY, now - _DAY))
    assert store.prune(now, keep_days=30) == 2
    assert sorted(p.name for p in old.parent.iterdir()) == [fresh.name]


def test_prune_leaves_alone_what_is_not_a_record_file(tmp_path):
    store = session_end.SessionEndStore(tmp_path)
    now = 100 * _DAY
    keep = _plant(tmp_path, "notes.txt", "the owner's own file")
    sub = tmp_path / session_end.DIRNAME / f"{SID}.json"
    sub.mkdir()
    for path in (keep, sub):
        os.utime(path, (0, 0))
    assert store.prune(now, keep_days=30) == 0
    assert keep.exists() and sub.is_dir()


def test_prune_of_a_missing_store_is_nothing(tmp_path):
    assert session_end.SessionEndStore(tmp_path / "nowhere").prune(1e9, keep_days=30) == 0


# --- one ExitLog out of several -----------------------------------------------

class _Log:
    def __init__(self, exits=None, error=None):
        self._exits, self._error = exits or {}, error

    def last_exits(self):
        if self._error:
            raise self._error
        return dict(self._exits)


def test_the_combined_log_takes_the_newest_end_from_any_source():
    combined = session_end.CombinedExitLog(
        _Log({SID: 100.0, OTHER_SID: 5.0}), _Log({SID: 300.0}), _Log({}))
    assert combined.last_exits() == {SID: 300.0, OTHER_SID: 5.0}
    reverse = session_end.CombinedExitLog(_Log({SID: 300.0}), _Log({SID: 100.0}))
    assert reverse.last_exits() == {SID: 300.0}            # newest, not last listed


def test_one_failing_source_does_not_hide_the_others():
    combined = session_end.CombinedExitLog(_Log(error=OSError("gone")), _Log({SID: 7.0}))
    assert combined.last_exits() == {SID: 7.0}
    assert combined.sources[0].__class__ is _Log


# --- the hook's log -----------------------------------------------------------

def _log_lines(tmp_path):
    return (tmp_path / session_end.LOG_FILENAME).read_text().splitlines()


def test_each_outcome_is_one_log_line(tmp_path):
    recorded = session_end.Outcome(session_end.RECORDED, SID, "prompt_input_exit", "")
    ignored = session_end.Outcome(session_end.IGNORED, SID, "other", "not a deliberate end")
    refused = session_end.Outcome(session_end.REFUSED, None, None, "input is not JSON")
    for outcome in (recorded, ignored, refused):
        session_end.log(tmp_path, outcome, "2027-01-01T00:00:00+00:00", max_bytes=4096)
    assert _log_lines(tmp_path) == [
        f"2027-01-01T00:00:00+00:00 recorded reason=prompt_input_exit sid={SID}",
        f"2027-01-01T00:00:00+00:00 ignored reason=other sid={SID} (not a deliberate end)",
        "2027-01-01T00:00:00+00:00 refused (input is not JSON)",
    ]


def test_the_log_is_kept_under_its_cap_and_keeps_the_newest_lines(tmp_path):
    for n in range(200):
        outcome = session_end.Outcome(session_end.REFUSED, None, None, f"refusal {n:03d}")
        session_end.log(tmp_path, outcome, "2027-01-01T00:00:00+00:00", max_bytes=1024)
    path = tmp_path / session_end.LOG_FILENAME
    assert path.stat().st_size <= 1024
    lines = _log_lines(tmp_path)
    assert lines[-1].endswith("(refusal 199)")
    assert all(line.startswith("2027-") for line in lines)      # cut on a line boundary


def test_a_zero_cap_keeps_no_log(tmp_path):
    outcome = session_end.Outcome(session_end.REFUSED, None, None, "x")
    session_end.log(tmp_path, outcome, "2027-01-01T00:00:00+00:00", max_bytes=0)
    assert not (tmp_path / session_end.LOG_FILENAME).exists()


def test_logging_into_a_state_dir_that_cannot_hold_it_raises_nothing(tmp_path):
    blocker = tmp_path / "state"
    blocker.write_text("a file, not a directory")
    outcome = session_end.Outcome(session_end.REFUSED, None, None, "x")
    session_end.log(blocker, outcome, "2027-01-01T00:00:00+00:00", max_bytes=4096)


# --- the contract -------------------------------------------------------------

def test_the_record_contract_is_version_1():
    assert contracts.SESSION_END_STORE_VERSION == 1
    contracts.validate_session_end_record(dict(_GOOD))


@pytest.mark.parametrize("bad", [
    None, [], dict(_GOOD, v=0), dict(_GOOD, v="1"), dict(_GOOD, session_id="nope"),
    dict(_GOOD, reason=""), dict(_GOOD, reason=5), dict(_GOOD, ended_at=None),
    dict(_GOOD, ended_at=0), dict(_GOOD, more=1),
])
def test_the_record_contract_refuses(bad):
    with pytest.raises(contracts.ContractError):
        contracts.validate_session_end_record(bad)
