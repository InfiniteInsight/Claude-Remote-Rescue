"""`attention` on a session card, and `attention_hook_installed` on the
payload (sessions contract v24).

Pure core with fake ports, as tests/test_status.py. Session ids, messages
and times are made up.
"""

import copy

import pytest

from crr.core import attention, contracts
from crr.core.status import assemble_sessions
from test_contracts import _session_card, _sessions_payload
from test_status import _BOOT, FakeBoot, FakeProbe, _entry

SID = "f1c7ed00-0000-4000-8000-00000000b001"
OTHER = "f1c7ed00-0000-4000-8000-00000000b002"
NOW = 1_800_000_000.0


def _record(sid=SID, kind="permission", at=NOW - 30, message="made-up: needs permission"):
    return attention.Record(sid, kind, message, at)


def _cards(entries=None, probe=None, **kw):
    kw.setdefault("attention_now", NOW)
    kw.setdefault("attention_transcript_mtimes", {SID: NOW - 60, OTHER: NOW - 60})
    payload = assemble_sessions(entries or [_entry(10, SID), _entry(11, OTHER)],
                                FakeBoot(), probe or FakeProbe(), **kw)
    contracts.validate_sessions_payload(payload)
    return {card["session_id"]: card for card in payload["sessions"]}, payload


def test_with_nothing_injected_no_card_waits_and_the_hook_is_unknown():
    cards, payload = _cards(attention_now=None)
    assert [card["attention"] for card in cards.values()] == [None, None]
    assert payload["attention_hook_installed"] is None       # did not look: not "no"


def test_a_live_session_with_a_fresh_record_shows_it():
    cards, _ = _cards(attention_records={SID: _record()})
    assert cards[SID]["attention"] == {
        "kind": "permission", "message": "made-up: needs permission",
        "since": "2027-01-15T07:59:30+00:00"}
    assert cards[OTHER]["attention"] is None


@pytest.mark.parametrize("kind", contracts.ATTENTION_KINDS)
def test_every_kind_reaches_the_card(kind):
    cards, _ = _cards(attention_records={SID: _record(kind=kind)})
    assert cards[SID]["attention"]["kind"] == kind


def test_a_transcript_written_after_the_record_clears_the_card():
    records = {SID: _record(at=NOW - 30)}
    at_the_margin = {SID: NOW - 30 + 2}
    cards, _ = _cards(attention_records=records, attention_transcript_mtimes=at_the_margin)
    assert cards[SID]["attention"] is not None
    cards, _ = _cards(attention_records=records,
                      attention_transcript_mtimes={SID: NOW - 30 + 2.5})
    assert cards[SID]["attention"] is None
    cards, _ = _cards(attention_records=records,
                      attention_transcript_mtimes={SID: NOW - 30 + 2.5},
                      attention_clear_margin_seconds=5)
    assert cards[SID]["attention"] is not None


@pytest.mark.parametrize("mtimes", [{}, {SID: None}])
def test_a_transcript_time_that_could_not_be_read_keeps_the_wait(mtimes):
    cards, _ = _cards(attention_records={SID: _record()}, attention_transcript_mtimes=mtimes)
    assert cards[SID]["attention"]["kind"] == "permission"


def test_a_record_past_the_age_limit_is_not_shown():
    old = {SID: _record(at=NOW - 24 * 3600 - 1)}
    cards, _ = _cards(attention_records=old, attention_transcript_mtimes={})
    assert cards[SID]["attention"] is None
    cards, _ = _cards(attention_records=old, attention_transcript_mtimes={},
                      attention_max_age_hours=48)
    assert cards[SID]["attention"] is not None


def test_a_session_that_is_not_running_has_no_wait():
    dead = FakeProbe(alive=False)
    cards, _ = _cards(probe=dead, attention_records={SID: _record()})
    assert cards[SID]["state"] == "crashed" and cards[SID]["attention"] is None
    ghost = FakeProbe(alive=True, tty=False)
    cards, _ = _cards(probe=ghost, attention_records={SID: _record()})
    assert cards[SID]["state"] == "ghost" and cards[SID]["attention"] is None


def test_a_session_parked_in_tmux_can_be_waiting():
    entry = dict(_entry(10, SID), tmux_session="crr-made-up")
    cards, _ = _cards(entries=[entry], probe=FakeProbe(alive=False),
                      live_tmux_sessions={"crr-made-up"},
                      attention_records={SID: _record(kind="idle")})
    assert cards[SID]["state"] == "parked" and cards[SID]["attention"]["kind"] == "idle"


def test_a_record_for_a_session_with_no_card_changes_nothing():
    stray = "f1c7ed00-0000-4000-8000-00000000b099"
    cards, payload = _cards(attention_records={stray: _record(sid=stray)})
    assert all(card["attention"] is None for card in cards.values())
    assert len(payload["sessions"]) == 2


def test_two_cards_on_one_conversation_both_show_the_wait():
    cards_list = assemble_sessions(
        [_entry(10, SID), _entry(11, SID)], FakeBoot(), FakeProbe(),
        attention_records={SID: _record()}, attention_now=NOW)["sessions"]
    assert [card["attention"]["kind"] for card in cards_list] == ["permission", "permission"]


@pytest.mark.parametrize("installed", [True, False, None])
def test_the_payload_says_whether_the_hook_is_installed(installed):
    _, payload = _cards(attention_hook_installed=installed)
    assert payload["attention_hook_installed"] is installed


# --- the contract ---------------------------------------------------------------------

def _waiting(**over):
    view = {"kind": "permission", "message": "made-up", "since": "2027-01-15T07:59:30+00:00"}
    view.update(over)
    return view


def test_a_card_with_attention_validates():
    for state in ("live", "parked"):
        live = dict(_session_card(), state=state)
        contracts.validate_session_card(dict(live, attention=_waiting()))
        contracts.validate_session_card(dict(live, attention=_waiting(message="")))
        contracts.validate_session_card(dict(live, attention=None))


def test_attention_is_a_required_card_key():
    card = _session_card()
    del card["attention"]
    with pytest.raises(contracts.ContractError, match="attention"):
        contracts.validate_session_card(card)


@pytest.mark.parametrize("bad", [
    {}, "permission", [], True,
    {"kind": "permission"},
    _waiting(kind="made-up"), _waiting(kind=None),
    _waiting(message=None), _waiting(message="two\nlines"), _waiting(message="esc\x1b[0m"),
    _waiting(message="x" * (contracts.ATTENTION_MESSAGE_MAX + 1)),
    _waiting(since=""), _waiting(since=None), _waiting(since=1800000000),
    dict(_waiting(), folder="/fixture/made-up"),
])
def test_a_malformed_attention_is_refused(bad):
    with pytest.raises(contracts.ContractError):
        contracts.validate_session_card(dict(_session_card(), state="live", attention=bad))


@pytest.mark.parametrize("state", ["ghost", "crashed"])
def test_only_a_running_session_can_be_waiting(state):
    with pytest.raises(contracts.ContractError, match="attention"):
        contracts.validate_session_card(
            dict(_session_card(), state=state, attention=_waiting()))


def test_the_hook_fact_is_required_and_tri_state():
    for value in (True, False, None):
        contracts.validate_sessions_payload(
            dict(_sessions_payload(), attention_hook_installed=value))
    for bad in ("yes", 1, 0, "unknown", []):
        with pytest.raises(contracts.ContractError, match="attention_hook_installed"):
            contracts.validate_sessions_payload(
                dict(_sessions_payload(), attention_hook_installed=bad))
    payload = copy.deepcopy(_sessions_payload())
    del payload["attention_hook_installed"]
    with pytest.raises(contracts.ContractError, match="attention_hook_installed"):
        contracts.validate_sessions_payload(payload)


def test_the_boot_id_helper_is_the_status_tests_own():
    assert _entry(1, SID)["boot_id"] == _BOOT


# --- which sessions run, for the sweep -----------------------------------------------

from crr.core.status import attention_liveness


def _in_tmux(pid, sid, boot="an-earlier-boot"):
    entry = _entry(pid, sid)
    entry["boot_id"] = boot
    entry["tmux_session"] = f"crr-{sid}"
    return entry


def test_liveness_is_what_the_card_would_say():
    live, dead = _entry(10, SID), _entry(11, OTHER)
    dead["boot_id"] = "an-earlier-boot"                      # crashed: its boot is gone
    assert attention_liveness([live, dead], FakeBoot(), FakeProbe(), set()) == {
        SID: True, OTHER: False}


def test_a_session_parked_in_tmux_is_running():
    parked = _in_tmux(10, SID)
    assert attention_liveness([parked], FakeBoot(), FakeProbe(),
                              {f"crr-{SID}"}) == {SID: True}
    assert attention_liveness([parked], FakeBoot(), FakeProbe(), set()) == {SID: False}


def test_when_tmux_cannot_say_a_tmux_session_is_unknown_not_stopped():
    parked, plain = _in_tmux(10, SID), _entry(11, OTHER)
    plain["boot_id"] = "an-earlier-boot"
    assert attention_liveness([parked, plain], FakeBoot(), FakeProbe(), None) == {
        SID: None, OTHER: False}


def test_a_session_crr_does_not_track_is_not_in_the_answer():
    assert attention_liveness([], FakeBoot(), FakeProbe(), set()) == {}
    shell_only = _entry(10, SID)
    shell_only["claude"] = None
    assert attention_liveness([shell_only], FakeBoot(), FakeProbe(), set()) == {}


def test_two_entries_for_one_conversation_the_running_one_wins():
    dead = _entry(10, SID)
    dead["boot_id"] = "an-earlier-boot"
    assert attention_liveness([dead, _entry(11, SID)], FakeBoot(), FakeProbe(),
                              set()) == {SID: True}
    assert attention_liveness([dead, _in_tmux(12, SID)], FakeBoot(), FakeProbe(),
                              None) == {SID: None}


# --- a revival since the record -------------------------------------------------------

from crr.core.status import attention_restarts
from datetime import datetime, timezone


def _iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def test_a_session_revived_after_it_asked_no_longer_waits():
    revived = _entry(10, SID)
    revived["revived_at"] = _iso(NOW - 10)
    cards, _ = _cards(entries=[revived], attention_records={SID: _record(at=NOW - 30)})
    assert cards[SID]["attention"] is None
    cards, _ = _cards(entries=[revived], attention_records={SID: _record(at=NOW - 5)})
    assert cards[SID]["attention"] is not None          # asked after the revival


@pytest.mark.parametrize("stamp", [None, "", "not a time", 7])
def test_a_revival_stamp_that_cannot_be_read_clears_nothing(stamp):
    entry = _entry(10, SID)
    entry["revived_at"] = stamp
    cards, _ = _cards(entries=[entry], attention_records={SID: _record()})
    assert cards[SID]["attention"] is not None
    assert attention_restarts([entry]) == {}


def test_restarts_are_the_latest_revival_per_conversation():
    first, second, never = _entry(10, SID), _entry(11, SID), _entry(12, OTHER)
    first["revived_at"], second["revived_at"] = _iso(NOW - 100), _iso(NOW - 10)
    assert attention_restarts([first, second, never]) == {SID: NOW - 10}
