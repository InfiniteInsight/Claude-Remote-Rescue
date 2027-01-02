"""Saved starts (core/saved_starts): a folder plus an optional first prompt,
kept under a name, started with one tap or once at a set time.

Everything here runs on fakes (a fake directory tree, no tmux): the module is
pure core. The two properties the rest of the feature leans on come first:

- a scheduled start is attempted AT MOST ONCE: the store says "attempt made"
  and has lost its ``run_at`` BEFORE anything is started, so nothing that
  goes wrong after that point can produce a second start;
- a prompt and a schedule need a logged-in caller; an entry with no prompt
  does not.

Paths are POSIX strings on every platform, as in tests/test_new_session.py.
"""

import json

import pytest

from crr.core import contracts, saved_starts
from crr.core.journal import JournalStore, new_entry
from crr.core.ports import DirListing

_ID1 = "11111111-2222-4333-8444-555555555555"
_ID2 = "22222222-3333-4444-8555-666666666666"
_ID3 = "33333333-4444-4555-8666-777777777777"
_T0 = "2027-01-02T10:00:00+00:00"          # "now" for most tests
_DUE = "2027-01-02T09:59:30+00:00"         # 30 seconds before _T0
_LATER = "2027-01-03T05:30:00+00:00"
_LIMITS = {"cap": 20, "name_max_chars": 80, "prompt_max_bytes": 8000}
_FOLDER = "/home/fixture/projects/made-up"


class FakeBrowser:
    def __init__(self, dirs=(_FOLDER, "/home/fixture"), unknown=()):
        self.dirs = set(dirs)
        self.unknown = set(unknown)

    def is_dir(self, path):
        if path in self.unknown:
            return None
        return path in self.dirs

    def subdirs(self, path):
        return DirListing("ok", ()) if path in self.dirs else DirListing("missing", ())


def _store(tmp_path):
    return saved_starts.SavedStartStore(tmp_path)


def _save(store, *, new_id=_ID1, name="Made-up triage", cwd=_FOLDER, prompt="",
          login=True, browser=None, now=_T0, **limits):
    return saved_starts.save(
        store, browser or FakeBrowser(), new_id=new_id, name=name, cwd=cwd,
        prompt=prompt, now=now, login=login, **{**_LIMITS, **limits})


def _scheduled(tmp_path, run_at=_DUE, *, prompt="fixture prompt", new_id=_ID1,
               name="Made-up triage"):
    """A store holding one entry scheduled for ``run_at``."""
    store = _store(tmp_path)
    assert _save(store, prompt=prompt, new_id=new_id, name=name,
                 now="2027-01-01T00:00:00+00:00").ok
    res = saved_starts.schedule(
        store, FakeBrowser(), new_id, run_at=run_at, now="2027-01-01T00:00:00+00:00",
        login=True, prompt_max_bytes=8000)
    assert res.ok, res.message
    return store


def _claim(store, *, now=_T0, grace=60, not_now=lambda entry: None):
    return saved_starts.claim_due(store, now=now, grace_minutes=grace, not_now=not_now)


def _on_disk(tmp_path):
    return json.loads((tmp_path / saved_starts.FILENAME).read_text(encoding="utf-8"))


# --- at most once -----------------------------------------------------------

def test_a_due_start_is_marked_attempted_and_unscheduled_before_it_is_handed_out(tmp_path):
    store = _scheduled(tmp_path)
    claim = _claim(store)
    assert claim is not None and claim["id"] == _ID1
    assert claim["cwd"] == _FOLDER and claim["prompt"] == "fixture prompt"
    # What is ON DISK by the time the caller has anything to start:
    (entry,) = _on_disk(tmp_path)["starts"]
    assert entry["run_at"] is None
    assert entry["last_run"] == {
        "at": _T0, "ok": None, "message": saved_starts.INTERRUPTED,
        "scheduled": True, "missed": False}


def test_a_claimed_start_is_never_handed_out_again(tmp_path):
    # The caller "crashes" after the claim: it starts nothing and records
    # nothing. Every later sweep, however many, finds nothing to run.
    store = _scheduled(tmp_path)
    assert _claim(store) is not None
    for later in (_T0, "2027-01-02T10:00:30+00:00", "2027-01-02T10:30:00+00:00",
                  "2027-01-09T10:00:00+00:00"):
        assert _claim(_store(tmp_path), now=later) is None
    (entry,) = _store(tmp_path).read()
    # The honest record of that: an attempt whose outcome nobody wrote down.
    assert entry["run_at"] is None and entry["last_run"]["ok"] is None


def test_nothing_is_handed_out_when_the_write_ahead_cannot_be_written(tmp_path, monkeypatch):
    store = _scheduled(tmp_path)

    def refuse(*_a, **_k):
        raise OSError("made-up: disk full")

    monkeypatch.setattr(saved_starts, "write_json_atomic", refuse)
    with pytest.raises(OSError):
        _claim(store)
    monkeypatch.undo()
    # Still scheduled, still unattempted: the next sweep may run it.
    (entry,) = _store(tmp_path).read()
    assert entry["run_at"] == _DUE and entry["last_run"] is None


def test_the_outcome_replaces_the_write_ahead_mark(tmp_path):
    store = _scheduled(tmp_path)
    claim = _claim(store)
    assert saved_starts.record_run(store, claim["id"], at=_T0, ok=True,
                                   message="started a new session in made-up",
                                   scheduled=True)
    (entry,) = store.read()
    assert entry["last_run"] == {"at": _T0, "ok": True, "scheduled": True, "missed": False,
                                 "message": "started a new session in made-up"}
    assert entry["run_at"] is None
    assert _claim(store, now="2027-01-02T10:05:00+00:00") is None


def test_a_start_that_is_not_due_yet_is_left_alone(tmp_path):
    store = _scheduled(tmp_path, run_at=_LATER)
    before = (tmp_path / saved_starts.FILENAME).read_bytes()
    assert _claim(store) is None
    assert (tmp_path / saved_starts.FILENAME).read_bytes() == before


def test_due_lists_what_has_come_and_nothing_else(tmp_path):
    store = _scheduled(tmp_path)
    assert _save(store, new_id=_ID2, name="Made-up later").ok
    assert saved_starts.schedule(store, FakeBrowser(), _ID2, run_at=_LATER,
                                 now="2027-01-01T00:00:00+00:00", login=True,
                                 prompt_max_bytes=8000).ok
    assert _save(store, new_id=_ID3, name="Made-up unscheduled").ok
    assert [e["id"] for e in saved_starts.due(store.read(), now=_T0)] == [_ID1]
    assert saved_starts.due(store.read(), now="2027-01-02T09:00:00+00:00") == []
    # Late ones are still "due": marking them missed is the claim's job.
    assert len(saved_starts.due(store.read(), now="2027-02-01T00:00:00+00:00")) == 2


def test_a_start_due_exactly_now_runs(tmp_path):
    assert _claim(_scheduled(tmp_path, run_at=_T0)) is not None


def test_two_due_starts_are_claimed_one_at_a_time(tmp_path):
    store = _scheduled(tmp_path)
    assert _save(store, new_id=_ID2, name="Made-up second").ok
    assert saved_starts.schedule(store, FakeBrowser(), _ID2, run_at=_DUE,
                                 now="2027-01-01T00:00:00+00:00", login=True,
                                 prompt_max_bytes=8000).ok
    first = _claim(store)
    # The second is still scheduled while the first is being started, so a
    # crash during the first loses nothing of the second.
    assert [e["run_at"] for e in store.read()] == [None, _DUE]
    second = _claim(store)
    assert (first["id"], second["id"]) == (_ID1, _ID2)
    assert _claim(store) is None


# --- late: inside the grace, and past it ------------------------------------

def test_a_start_late_inside_the_grace_still_runs(tmp_path):
    store = _scheduled(tmp_path, run_at="2027-01-02T09:00:00+00:00")   # exactly 60 min late
    assert _claim(store, grace=60) is not None


def test_a_start_later_than_the_grace_is_marked_missed_and_not_run(tmp_path):
    store = _scheduled(tmp_path, run_at="2027-01-02T08:59:59+00:00")   # 60 min 1 s late
    assert _claim(store, grace=60) is None
    (entry,) = store.read()
    assert entry["run_at"] is None
    run = entry["last_run"]
    assert run["ok"] is False and run["missed"] is True and run["scheduled"] is True
    assert run["at"] == _T0
    assert "missed" in run["message"] and "2027-01-02T08:59:59+00:00" in run["message"]
    assert "saved_start_late_grace_minutes" in run["message"] and "60" in run["message"]
    # With no gate on record, the likeliest cause is named.
    assert "off or asleep" in run["message"]
    # And it stays missed: nothing runs it later.
    assert _claim(store, now="2027-01-02T10:00:30+00:00") is None


def test_the_grace_is_the_callers_setting(tmp_path):
    store = _scheduled(tmp_path, run_at="2027-01-02T09:57:00+00:00")   # 3 min late
    assert _claim(store, grace=2) is None
    assert store.read()[0]["last_run"]["missed"] is True


# --- "not now": a gate leaves it pending ------------------------------------

def test_a_gate_leaves_the_start_pending_and_says_why(tmp_path):
    store = _scheduled(tmp_path)
    assert _claim(store, not_now=lambda entry: "made-up gate") is None
    (entry,) = store.read()
    assert entry["run_at"] == _DUE and entry["last_run"] is None
    assert entry["waiting"] == "made-up gate"


def test_a_pending_start_is_not_rewritten_while_its_reason_is_unchanged(tmp_path):
    store = _scheduled(tmp_path)
    _claim(store, not_now=lambda entry: "made-up gate")
    path = tmp_path / saved_starts.FILENAME
    before = path.stat().st_mtime_ns, path.read_bytes()
    _claim(store, now="2027-01-02T10:00:30+00:00", not_now=lambda entry: "made-up gate")
    assert (path.stat().st_mtime_ns, path.read_bytes()) == before


def test_a_pending_start_runs_once_the_gate_opens_and_the_reason_is_cleared(tmp_path):
    store = _scheduled(tmp_path)
    _claim(store, not_now=lambda entry: "made-up gate")
    claim = _claim(store, now="2027-01-02T10:10:00+00:00")
    assert claim is not None
    (entry,) = store.read()
    assert entry["waiting"] is None and entry["run_at"] is None


def test_a_start_held_past_the_grace_is_missed_and_names_the_gate(tmp_path):
    store = _scheduled(tmp_path)
    _claim(store, not_now=lambda entry: "made-up gate")
    # Still gated an hour and a bit later: the gate is not even asked.
    asked = []
    assert _claim(store, now="2027-01-02T11:00:00+00:00",
                  not_now=lambda entry: asked.append(1) or "made-up gate") is None
    (entry,) = store.read()
    assert asked == []
    assert entry["run_at"] is None and entry["waiting"] is None
    assert entry["last_run"]["missed"] is True and "made-up gate" in entry["last_run"]["message"]


def test_an_unreadable_store_runs_nothing_and_is_left_as_it_is(tmp_path):
    (tmp_path / saved_starts.FILENAME).write_text("{not json", encoding="utf-8")
    store = _store(tmp_path)
    assert _claim(store) is None
    assert saved_starts.record_run(store, _ID1, at=_T0, ok=True, message="x",
                                   scheduled=True) is False
    assert (tmp_path / saved_starts.FILENAME).read_text(encoding="utf-8") == "{not json"


# --- the gates themselves ---------------------------------------------------

def _hold(entry=None, **facts):
    facts = {"enabled": True, "blocked": None, "live": set(), "journal_entries": [],
             "max_live": 8, "browser": FakeBrowser(), **facts}
    return saved_starts.hold_reason(entry or {"cwd": _FOLDER}, **facts)


def _journaled(n, tmux_session, origin="new-session"):
    sid = f"{n:08d}-0000-4000-8000-000000000000"
    return new_entry(pid=1000 + n, cwd=_FOLDER, host="tmux", shell="zsh", boot_id="b",
                     now=_T0, tmux_session=tmux_session, origin=origin,
                     claude={"session_id": sid, "sid_source": "injected", "started": _T0,
                             "skip_permissions": False})


def test_no_gate_means_go():
    assert _hold() is None


def test_new_session_off_is_a_gate():
    assert "new_session = false" in _hold(enabled=False)


def test_whatever_stops_a_revival_pass_stops_a_scheduled_start():
    assert _hold(blocked="made-up: the Claude login has expired") == \
        "made-up: the Claude login has expired"


def test_an_unknown_tmux_state_is_a_gate_never_a_go():
    assert "tmux" in _hold(live=None)


def test_the_session_limit_is_a_gate():
    entries = [_journaled(1, "crr-a"), _journaled(2, "crr-b"),
               _journaled(3, "crr-c", origin=None)]
    live = {"crr-a", "crr-b", "crr-c"}
    reason = _hold(journal_entries=entries, live=live, max_live=2)
    assert "new_session_max_live" in reason and "2" in reason
    assert _hold(journal_entries=entries, live=live, max_live=3) is None
    assert _hold(journal_entries=entries, live=live, max_live=0) is None     # 0 = no limit
    assert _hold(journal_entries=entries, live={"crr-a"}, max_live=2) is None


def test_a_folder_that_cannot_be_checked_is_a_gate_but_a_missing_one_is_not():
    assert _FOLDER in _hold(browser=FakeBrowser(unknown={_FOLDER}))
    # Confirmed gone is not "not now": the start is attempted and refused,
    # which is recorded as its outcome.
    assert _hold(browser=FakeBrowser(dirs=())) is None


# --- the login rules --------------------------------------------------------

def test_an_entry_with_no_prompt_is_saved_without_a_login(tmp_path):
    store = _store(tmp_path)
    res = _save(store, login=False)
    assert res.ok and res.id == _ID1 and not res.needs_login
    assert _save(store, new_id=_ID2, name="Made-up blank", prompt="  \n ", login=False).ok
    assert [e["prompt"] for e in store.read()] == ["", ""]


def test_saving_a_prompt_needs_a_login_and_stores_nothing_without_one(tmp_path):
    store = _store(tmp_path)
    res = _save(store, prompt="fixture prompt", login=False)
    assert not res.ok and res.needs_login and "login" in res.message
    assert "fixture prompt" not in res.message
    assert not (tmp_path / saved_starts.FILENAME).exists()
    assert _save(store, prompt="fixture prompt", login=True).ok


def test_running_an_entry_with_a_prompt_needs_a_login(tmp_path):
    store = _store(tmp_path)
    assert _save(store, prompt="fixture prompt").ok
    assert _save(store, new_id=_ID2, name="Made-up plain").ok
    entry, refusal = saved_starts.runnable(store, _ID1, login=False)
    assert entry is None and refusal.needs_login and not refusal.ok
    assert "fixture prompt" not in refusal.message
    entry, refusal = saved_starts.runnable(store, _ID1, login=True)
    assert refusal is None and entry["prompt"] == "fixture prompt"
    # No prompt: no login needed.
    entry, refusal = saved_starts.runnable(store, _ID2, login=False)
    assert refusal is None and entry["id"] == _ID2


@pytest.mark.parametrize("prompt", ["", "fixture prompt"])
def test_scheduling_always_needs_a_login(tmp_path, prompt):
    store = _store(tmp_path)
    assert _save(store, prompt=prompt).ok
    res = saved_starts.schedule(store, FakeBrowser(), _ID1, run_at=_LATER, now=_T0,
                                login=False, prompt_max_bytes=8000)
    assert not res.ok and res.needs_login
    assert store.read()[0]["run_at"] is None


def test_deleting_and_unscheduling_need_no_login(tmp_path):
    store = _scheduled(tmp_path, run_at=_LATER)
    assert saved_starts.unschedule(store, _ID1).ok
    assert store.read()[0]["run_at"] is None
    assert saved_starts.delete(store, _ID1).ok
    assert store.read() == []


def test_the_listing_shows_prompt_text_only_to_a_logged_in_caller(tmp_path):
    store = _store(tmp_path)
    assert _save(store, prompt="fixture prompt marker-7781").ok
    assert _save(store, new_id=_ID2, name="Made-up plain").ok

    def listing(login):
        out = saved_starts.listing(
            store, FakeBrowser(), login=login, now=_T0, cap=20, name_max_chars=80,
            prompt_max_bytes=8000, late_grace_minutes=60)
        contracts.validate_saved_starts_payload(out)
        return out

    seen = listing(True)
    assert seen["prompt"] == "available"
    assert [(r["has_prompt"], r["prompt"]) for r in seen["starts"]] == [
        (True, "fixture prompt marker-7781"), (False, "")]
    hidden = listing(False)
    assert hidden["prompt"] == "login-required"
    assert [(r["has_prompt"], r["prompt"]) for r in hidden["starts"]] == [
        (True, None), (False, None)]
    assert "marker-7781" not in json.dumps(hidden)


# --- save: the picker's rules -----------------------------------------------

def test_save_stores_a_clean_entry(tmp_path):
    store = _store(tmp_path)
    res = _save(store, cwd=_FOLDER + "/../made-up/", prompt='say "hi"; $(id)\nline two')
    assert res.ok, res.message
    assert _on_disk(tmp_path) == {"v": contracts.SAVED_STARTS_STORE_VERSION, "starts": [{
        "id": _ID1, "name": "Made-up triage", "cwd": _FOLDER,
        "prompt": 'say "hi"; $(id)\nline two', "run_at": None, "waiting": None,
        "last_run": None, "created": _T0}]}
    assert "Made-up triage" in res.message and _FOLDER in res.message


@pytest.mark.parametrize("cwd", ["relative", "", "~", "/no/such/made-up", None, 5])
def test_save_refuses_a_folder_the_picker_would_refuse(tmp_path, cwd):
    res = _save(_store(tmp_path), cwd=cwd)
    assert not res.ok and not res.needs_login
    assert not (tmp_path / saved_starts.FILENAME).exists()


def test_save_refuses_a_folder_it_cannot_confirm(tmp_path):
    res = _save(_store(tmp_path), browser=FakeBrowser(unknown={_FOLDER}))
    assert not res.ok and "cannot confirm" in res.message


@pytest.mark.parametrize("prompt", [
    "-p", "--dangerously-skip-permissions", "  --resume x", "has\x00nul",
    "escape \x1b[2J", "x" * 8001, 5, ["hello"]])
def test_save_refuses_a_prompt_the_picker_would_refuse(tmp_path, prompt):
    res = _save(_store(tmp_path), prompt=prompt)
    assert not res.ok and "prompt" in res.message
    assert not (tmp_path / saved_starts.FILENAME).exists()


def test_save_counts_the_prompt_limit_in_bytes_from_its_caller(tmp_path):
    store = _store(tmp_path)
    assert not _save(store, prompt="é" * 5, prompt_max_bytes=9).ok
    assert _save(store, prompt="é" * 5, prompt_max_bytes=10).ok


@pytest.mark.parametrize("name", [
    "", "   ", " leading", "trailing ", "two\nlines", "tab\there", "esc\x1b[2J", "nul\x00",
    "c1 \x9b", "line\u2028separator", 5, None, ["x"], "\ud800"])
def test_save_refuses_a_bad_name(tmp_path, name):
    res = _save(_store(tmp_path), name=name)
    assert not res.ok and "name" in res.message
    assert not (tmp_path / saved_starts.FILENAME).exists()


def test_the_name_is_bounded_in_characters_by_the_callers_setting(tmp_path):
    store = _store(tmp_path)
    assert not _save(store, name="é" * 9, name_max_chars=8).ok
    res = _save(store, name="é" * 8 + "x", name_max_chars=8)
    assert not res.ok and "8" in res.message
    assert _save(store, name="é" * 8, name_max_chars=8).ok


def test_names_are_unique_so_a_name_picks_one_entry(tmp_path):
    store = _store(tmp_path)
    assert _save(store).ok
    res = _save(store, new_id=_ID2)
    assert not res.ok and "already" in res.message
    assert len(store.read()) == 1


def test_save_stops_at_the_cap(tmp_path):
    store = _store(tmp_path)
    assert _save(store, cap=1).ok
    res = _save(store, new_id=_ID2, name="Made-up second", cap=1)
    assert not res.ok and "saved_starts_max" in res.message and "1" in res.message


@pytest.mark.parametrize("new_id", ["", "not-a-uuid", None, _ID1])
def test_save_refuses_an_id_that_is_not_a_fresh_uuid(tmp_path, new_id):
    store = _store(tmp_path)
    assert _save(store).ok
    assert not _save(store, new_id=new_id, name="Made-up other").ok


# --- delete / schedule / unschedule -----------------------------------------

def test_delete_removes_exactly_one_entry(tmp_path):
    store = _store(tmp_path)
    assert _save(store).ok and _save(store, new_id=_ID2, name="Made-up second").ok
    res = saved_starts.delete(store, _ID1)
    assert res.ok and "Made-up triage" in res.message
    assert [e["id"] for e in store.read()] == [_ID2]


def test_an_unknown_start_is_a_refusal_not_a_silent_success(tmp_path):
    store = _store(tmp_path)
    assert _save(store).ok
    for act in (lambda: saved_starts.delete(store, _ID3),
                lambda: saved_starts.unschedule(store, _ID3),
                lambda: saved_starts.schedule(store, FakeBrowser(), _ID3, run_at=_LATER,
                                              now=_T0, login=True, prompt_max_bytes=8000),
                lambda: saved_starts.runnable(store, _ID3, login=True)[1]):
        res = act()
        assert not res.ok and "no saved start" in res.message


def test_a_start_is_found_by_id_by_name_or_by_an_id_prefix(tmp_path):
    store = _store(tmp_path)
    assert _save(store).ok and _save(store, new_id=_ID2, name="Made-up second").ok
    starts = store.read()
    assert saved_starts.find(starts, _ID2)["id"] == _ID2
    assert saved_starts.find(starts, "Made-up second")["id"] == _ID2
    assert saved_starts.find(starts, "2222")["id"] == _ID2
    assert saved_starts.find(starts, "222") is None          # too short to be meant
    assert saved_starts.find(starts, "made-up second") is None
    assert saved_starts.find(starts, "") is None
    assert saved_starts.find(starts, None) is None


def test_an_id_prefix_that_fits_two_entries_picks_neither(tmp_path):
    store = _store(tmp_path)
    assert _save(store, new_id="abcd1111-2222-4333-8444-555555555555").ok
    assert _save(store, new_id="abcd2222-2222-4333-8444-555555555555", name="Made-up b").ok
    assert saved_starts.find(store.read(), "abcd") is None


def test_schedule_stores_the_instant_in_utc(tmp_path):
    store = _store(tmp_path)
    assert _save(store).ok
    res = saved_starts.schedule(store, FakeBrowser(), _ID1, run_at="2027-01-03T00:30:00-05:00",
                                now=_T0, login=True, prompt_max_bytes=8000)
    assert res.ok and "2027-01-03T05:30:00+00:00" in res.message
    assert store.read()[0]["run_at"] == _LATER
    # The form a browser sends (toISOString).
    assert saved_starts.schedule(store, FakeBrowser(), _ID1, run_at="2027-01-03T05:30:00.000Z",
                                 now=_T0, login=True, prompt_max_bytes=8000).ok
    assert store.read()[0]["run_at"] == _LATER


@pytest.mark.parametrize("run_at", [
    "2027-01-03T05:30:00",         # no offset: whose clock?
    "tomorrow", "", None, 5, 1798954200,
    "2027-01-02T10:00:00+00:00",   # now
    "2027-01-02T09:00:00+00:00",   # the past
])
def test_schedule_refuses_a_time_that_is_not_a_future_instant(tmp_path, run_at):
    store = _store(tmp_path)
    assert _save(store).ok
    res = saved_starts.schedule(store, FakeBrowser(), _ID1, run_at=run_at, now=_T0,
                                login=True, prompt_max_bytes=8000)
    assert not res.ok and not res.needs_login
    assert store.read()[0]["run_at"] is None


def test_schedule_applies_the_rules_again(tmp_path):
    store = _store(tmp_path)
    assert _save(store, prompt="fixture prompt").ok
    gone = FakeBrowser(dirs=())
    res = saved_starts.schedule(store, gone, _ID1, run_at=_LATER, now=_T0, login=True,
                                prompt_max_bytes=8000)
    assert not res.ok and "not a directory" in res.message
    # The limit was lowered since it was saved.
    res = saved_starts.schedule(store, FakeBrowser(), _ID1, run_at=_LATER, now=_T0,
                                login=True, prompt_max_bytes=4)
    assert not res.ok and "prompt" in res.message
    assert store.read()[0]["run_at"] is None


def test_rescheduling_replaces_the_time_and_clears_a_stale_reason(tmp_path):
    store = _scheduled(tmp_path)
    _claim(store, not_now=lambda entry: "made-up gate")
    assert saved_starts.schedule(store, FakeBrowser(), _ID1, run_at=_LATER, now=_T0,
                                 login=True, prompt_max_bytes=8000).ok
    (entry,) = store.read()
    assert entry["run_at"] == _LATER and entry["waiting"] is None


def test_unschedule_clears_the_time_and_is_a_success_when_there_was_none(tmp_path):
    store = _scheduled(tmp_path, run_at=_LATER)
    assert saved_starts.unschedule(store, _ID1).ok
    assert store.read()[0]["run_at"] is None
    res = saved_starts.unschedule(store, _ID1)
    assert res.ok and "not scheduled" in res.message


def test_a_manual_run_is_recorded_and_leaves_the_schedule_alone(tmp_path):
    store = _scheduled(tmp_path, run_at=_LATER)
    assert saved_starts.record_run(store, _ID1, at=_T0, ok=False,
                                   message="new session: made-up refusal", scheduled=False)
    (entry,) = store.read()
    assert entry["run_at"] == _LATER
    assert entry["last_run"] == {"at": _T0, "ok": False, "scheduled": False, "missed": False,
                                 "message": "new session: made-up refusal"}


def test_recording_a_run_for_a_start_deleted_meanwhile_changes_nothing(tmp_path):
    store = _store(tmp_path)
    assert _save(store).ok
    assert saved_starts.record_run(store, _ID3, at=_T0, ok=True, message="x",
                                   scheduled=False) is False
    assert store.read()[0]["last_run"] is None


# --- the listing ------------------------------------------------------------

def _listing(store, browser=None, **kw):
    kw = {"login": True, "now": _T0, "cap": 20, "name_max_chars": 80,
          "prompt_max_bytes": 8000, "late_grace_minutes": 60, **kw}
    out = saved_starts.listing(store, browser or FakeBrowser(), **kw)
    contracts.validate_saved_starts_payload(out)
    return out


def test_the_listing_carries_every_entry_the_limits_and_the_hosts_clock(tmp_path):
    store = _scheduled(tmp_path, run_at=_LATER)
    out = _listing(store)
    assert out == {
        "contract": contracts.SAVED_STARTS_CONTRACT_VERSION,
        "starts": [{
            "id": _ID1, "name": "Made-up triage", "cwd": _FOLDER, "exists": True,
            "has_prompt": True, "prompt": "fixture prompt", "run_at": _LATER,
            "waiting": None, "last_run": None, "created": "2027-01-01T00:00:00+00:00"}],
        "degraded": False,
        "prompt": "available",
        "limits": {"max": 20, "name_max_chars": 80, "prompt_max_bytes": 8000,
                   "late_grace_minutes": 60},
        "now": _T0,
    }


def test_a_start_whose_folder_has_gone_stays_listed_and_says_so(tmp_path):
    store = _store(tmp_path)
    assert _save(store).ok
    assert _listing(store, FakeBrowser(dirs=()))["starts"][0]["exists"] is False
    # "Could not tell" is not "gone".
    assert _listing(store, FakeBrowser(unknown={_FOLDER}))["starts"][0]["exists"] is None
    assert len(store.read()) == 1


def test_an_empty_listing_and_an_unreadable_store_are_told_apart(tmp_path):
    store = _store(tmp_path)
    out = _listing(store)
    assert out["starts"] == [] and out["degraded"] is False
    (tmp_path / saved_starts.FILENAME).write_text("{not json", encoding="utf-8")
    out = _listing(store)
    assert out["starts"] == [] and out["degraded"] is True


@pytest.mark.parametrize("change", [
    lambda p: p.update(contract=2),
    lambda p: p.pop("degraded"),
    lambda p: p.update(extra=1),
    lambda p: p.update(prompt="yes"),
    lambda p: p.update(now="2027-01-02 10:00"),
    lambda p: p["limits"].update(max=0),
    lambda p: p["limits"].pop("late_grace_minutes"),
    lambda p: p["starts"][0].pop("exists"),
    lambda p: p["starts"][0].update(exists="no"),
    lambda p: p["starts"][0].update(has_prompt=False),       # disagrees with the text
    lambda p: p["starts"][0].update(prompt=None),            # "available" carries text
    lambda p: p["starts"][0].update(run_at="2027-01-03T05:30:00"),
    lambda p: p["starts"][0].update(id="nope"),
    lambda p: p["starts"].append(dict(p["starts"][0])),      # one id twice
    lambda p: p["starts"][0].update(last_run={"at": _T0, "ok": True, "message": "",
                                              "scheduled": True, "missed": True}),
])
def test_the_payload_validator_refuses_a_wrong_shape(tmp_path, change):
    payload = _listing(_scheduled(tmp_path, run_at=_LATER))
    change(payload)
    with pytest.raises(contracts.ContractError):
        contracts.validate_saved_starts_payload(payload)


def test_a_payload_for_a_caller_without_a_login_must_carry_no_prompt_text(tmp_path):
    payload = _listing(_scheduled(tmp_path, run_at=_LATER), login=False)
    payload["starts"][0]["prompt"] = "fixture prompt"
    with pytest.raises(contracts.ContractError):
        contracts.validate_saved_starts_payload(payload)


# --- the store --------------------------------------------------------------

def _entry(**over):
    return {"id": _ID1, "name": "Made-up triage", "cwd": _FOLDER, "prompt": "",
            "run_at": None, "waiting": None, "last_run": None, "created": _T0, **over}


def _write_raw(tmp_path, doc):
    (tmp_path / saved_starts.FILENAME).write_text(json.dumps(doc), encoding="utf-8")


def test_a_missing_store_is_empty_not_degraded(tmp_path):
    store = _store(tmp_path)
    assert store.read() == [] and store.is_degraded() is False


@pytest.mark.parametrize("doc", [
    [],                                                            # not an object
    {"starts": [_entry()]},                                        # unstamped: no legacy shape
    {"v": 2, "starts": []},                                        # from a later crr
    {"v": True, "starts": []},
    {"v": 1},
    {"v": 1, "starts": {}},
    {"v": 1, "starts": [_entry(), _entry(name="Made-up other")]},  # one id twice
    {"v": 1, "starts": [_entry(id="nope")]},
    {"v": 1, "starts": [_entry(cwd="relative")]},
    {"v": 1, "starts": [_entry(cwd=_FOLDER + "/")]},               # not in stored form
    {"v": 1, "starts": [_entry(name="")]},
    {"v": 1, "starts": [_entry(name="two\nlines")]},
    {"v": 1, "starts": [_entry(prompt=None)]},
    {"v": 1, "starts": [_entry(run_at="2027-01-03T05:30:00")]},    # no offset
    {"v": 1, "starts": [_entry(run_at="2027-01-03T00:30:00-05:00")]},   # not UTC
    {"v": 1, "starts": [_entry(run_at="soon")]},
    {"v": 1, "starts": [_entry(created="then")]},
    {"v": 1, "starts": [_entry(waiting=5)]},
    {"v": 1, "starts": [_entry(last_run={"at": _T0, "ok": True})]},
    {"v": 1, "starts": [_entry(last_run={"at": _T0, "ok": "yes", "message": "",
                                         "scheduled": True, "missed": False})]},
    {"v": 1, "starts": [{**_entry(), "extra": 1}]},
    {"v": 1, "starts": [{k: v for k, v in _entry().items() if k != "waiting"}]},
])
def test_a_store_this_build_does_not_understand_is_degraded_and_never_overwritten(tmp_path, doc):
    _write_raw(tmp_path, doc)
    before = (tmp_path / saved_starts.FILENAME).read_bytes()
    store = _store(tmp_path)
    assert store.read() == [] and store.is_degraded() is True
    for res in (_save(store, new_id=_ID2, name="Made-up new"),
                saved_starts.delete(store, _ID1),
                saved_starts.unschedule(store, _ID1),
                saved_starts.schedule(store, FakeBrowser(), _ID1, run_at=_LATER, now=_T0,
                                      login=True, prompt_max_bytes=8000),
                saved_starts.runnable(store, _ID1, login=True)[1]):
        assert not res.ok and saved_starts.FILENAME in res.message
    assert (tmp_path / saved_starts.FILENAME).read_bytes() == before


def test_the_store_roundtrips_what_it_wrote(tmp_path):
    store = _scheduled(tmp_path, run_at=_LATER)
    _claim(store, now="2027-01-03T05:30:10+00:00")
    assert _store(tmp_path).is_degraded() is False
    (entry,) = _store(tmp_path).read()
    contracts.validate_saved_start(entry)


@pytest.mark.skipif(not hasattr(__import__("os"), "fchmod"), reason="POSIX permissions")
def test_the_store_file_is_private_to_its_owner(tmp_path):
    # It holds prompts: nobody else on the host gets to read them from it.
    import os
    old = os.umask(0o022)
    try:
        assert _save(_store(tmp_path), prompt="fixture prompt").ok
    finally:
        os.umask(old)
    assert (tmp_path / saved_starts.FILENAME).stat().st_mode & 0o777 == 0o600


# --- doctor -----------------------------------------------------------------

def _doctor(store, now=_T0):
    return saved_starts.doctor_line(store, now=now, grace_minutes=60)


def test_doctor_has_nothing_to_say_without_a_pending_or_missed_start(tmp_path):
    store = _store(tmp_path)
    assert _doctor(store) is None
    assert _save(store).ok
    assert saved_starts.record_run(store, _ID1, at=_T0, ok=True, message="x", scheduled=True)
    assert _doctor(store) is None


def test_doctor_names_a_pending_start(tmp_path):
    ok, detail = _doctor(_scheduled(tmp_path, run_at=_LATER))
    assert ok is True and "Made-up triage" in detail and _LATER in detail


def test_doctor_says_what_a_due_start_is_waiting_for(tmp_path):
    store = _scheduled(tmp_path)
    _claim(store, not_now=lambda entry: "made-up gate")
    ok, detail = _doctor(store)
    assert ok is True and "made-up gate" in detail


def test_doctor_warns_about_a_missed_start(tmp_path):
    store = _scheduled(tmp_path, run_at="2027-01-02T08:00:00+00:00")
    _claim(store)
    ok, detail = _doctor(store)
    assert ok is False and "missed" in detail and "Made-up triage" in detail


def test_doctor_warns_when_nothing_has_handled_a_start_long_past_its_time(tmp_path):
    # Only the watchdog runs or misses a scheduled start. One still
    # scheduled after its grace means the watchdog is not running.
    store = _scheduled(tmp_path)
    ok, detail = _doctor(store, now="2027-01-02T11:00:00+00:00")
    assert ok is False and "watchdog" in detail and "Made-up triage" in detail


def test_timestamps_are_stored_to_the_second_in_utc(tmp_path):
    store = _store(tmp_path)
    assert _save(store, now="2027-01-02T10:00:00.123456+00:00").ok
    assert store.read()[0]["created"] == _T0
    assert saved_starts.record_run(store, _ID1, at="2027-01-02T12:00:00.5+02:00", ok=True,
                                   message="x", scheduled=False)
    assert store.read()[0]["last_run"]["at"] == _T0


def test_doctor_reports_an_interrupted_attempt_as_unknown(tmp_path):
    store = _scheduled(tmp_path)
    _claim(store)
    ok, detail = _doctor(store)
    assert ok is None and "Made-up triage" in detail


def test_doctor_reports_an_unreadable_store(tmp_path):
    (tmp_path / saved_starts.FILENAME).write_text("{not json", encoding="utf-8")
    ok, detail = _doctor(_store(tmp_path))
    assert ok is None and saved_starts.FILENAME in detail


# --- journal: nothing new ---------------------------------------------------

def test_the_feature_adds_nothing_to_the_journal(tmp_path):
    # A saved start is started by new_session.start, whose entry already
    # carries origin "new-session"; this module never touches the journal.
    store = _scheduled(tmp_path)
    _claim(store)
    assert JournalStore(tmp_path).scan().entries == []
    assert contracts.JOURNAL_SCHEMA_VERSION == 5
