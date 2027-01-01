"""Tab handoff to the Windows tray app (#161, step 4): the pure core.

crr records a tab request in its state dir; the tray app, which runs in the
user's interactive Windows session, claims it with ``crr tray poll``, opens
the tab and reports back with ``crr tray done``. These tests cover the
shapes, the queue's transitions, and the spawner that waits on them.

The rule everything here protects: ONE TAB NEVER OPENS TWICE. A request the
app has claimed must never also fall through to the next launcher tier, and
a request crr has withdrawn must never be claimable. Both orders of that
race are tested, at the transition level and through the spawner.
"""

import pytest

from crr.core import contracts, tray_handoff

ID_A = "a" * 32
ID_B = "b" * 32
ARGV = ["tmux", "attach", "-t", "crr-12345678"]

CLAIM_TIMEOUT = 8.0
RESULT_TIMEOUT = 30.0
RETENTION = tray_handoff.retention_seconds(CLAIM_TIMEOUT, RESULT_TIMEOUT)


def _request(request_id=ID_A, now=1000.0, **over):
    fields = dict(argv=ARGV, cwd=None, title="", distro="Ubuntu", profile="")
    fields.update(over)
    return tray_handoff.new_request(request_id, now=now, **fields)


# --- shapes ---------------------------------------------------------------

def test_a_new_request_is_pending_and_valid():
    request = _request(cwd="/home/u/proj", title="proj", profile="Ubuntu (crr)")
    contracts.validate_tray_request(request)
    assert request == {
        "id": ID_A, "argv": ARGV, "cwd": "/home/u/proj", "title": "proj",
        "distro": "Ubuntu", "profile": "Ubuntu (crr)", "created_at": 1000.0,
        "state": "pending", "claimed_at": None, "result": None,
    }


def test_the_queue_document_is_versioned_and_round_trips():
    doc = tray_handoff.queue_document([_request()])
    assert doc["v"] == contracts.TRAY_QUEUE_STORE_VERSION
    assert tray_handoff.requests_from_document(doc) == [_request()]


@pytest.mark.parametrize("raw", [
    None, [], "x", {},
    {"v": 99, "requests": []},                      # a version from the future
    {"requests": []},                               # unstamped: no legacy shape exists
    {"v": 1, "requests": {}},
    {"v": 1, "requests": [], "extra": 1},
    {"v": 1, "requests": [{"id": ID_A}]},
])
def test_a_queue_document_this_build_does_not_know_is_refused_whole(raw):
    with pytest.raises(contracts.ContractError):
        tray_handoff.requests_from_document(raw)


def test_two_requests_with_one_id_are_refused():
    doc = tray_handoff.queue_document([_request(), _request()])
    with pytest.raises(contracts.ContractError):
        tray_handoff.requests_from_document(doc)


@pytest.mark.parametrize("change", [
    dict(id="short"), dict(id="A" * 32), dict(argv=[]), dict(argv="tmux attach"),
    dict(argv=["tmux", 1]), dict(argv=["", "x"]), dict(argv=["tmux", "a\x00b"]),
    dict(cwd=""), dict(cwd=1), dict(title=None), dict(distro=""), dict(distro=None),
    dict(profile=None), dict(created_at="now"), dict(created_at=True),
    dict(created_at=float("nan")), dict(state="open"),
    dict(claimed_at=5.0),                           # pending, yet claimed
    dict(result={"ok": True, "detail": "", "at": 1.0}),   # pending, yet done
    dict(state="claimed"),                          # claimed, with no claimed_at
    dict(state="done", claimed_at=1001.0),          # done, with no result
    dict(state="done", claimed_at=1001.0, result={"ok": "yes", "detail": "", "at": 1.0}),
    dict(state="done", claimed_at=1001.0, result={"ok": True, "detail": "", "at": 1.0, "x": 1}),
    dict(state="withdrawn", claimed_at=1001.0),     # a claimed request is never withdrawn
])
def test_a_malformed_request_is_refused(change):
    request = {**_request(), **change}
    with pytest.raises(contracts.ContractError):
        contracts.validate_tray_request(request)


def test_a_request_with_an_unknown_key_is_refused():
    with pytest.raises(contracts.ContractError):
        contracts.validate_tray_request({**_request(), "shell": "bash"})


def test_the_heartbeat_document():
    doc = tray_handoff.heartbeat_document("0.1.0", 4242, 1000.0)
    contracts.validate_tray_heartbeat(doc)
    assert doc == {"v": contracts.TRAY_HEARTBEAT_STORE_VERSION,
                   "app_version": "0.1.0", "pid": 4242, "at": 1000.0}


@pytest.mark.parametrize("raw", [
    None, "x", {}, {"v": 2, "app_version": "1", "pid": 1, "at": 1.0},
    {"v": 1, "app_version": "", "pid": 1, "at": 1.0},
    {"v": 1, "app_version": "1", "pid": 0, "at": 1.0},
    {"v": 1, "app_version": "1", "pid": True, "at": 1.0},
    {"v": 1, "app_version": "1", "pid": 1, "at": "soon"},
    {"v": 1, "app_version": "1", "pid": 1},
])
def test_a_heartbeat_this_build_does_not_know_is_never_fresh(raw):
    assert tray_handoff.heartbeat_fresh(raw, now=1.0, max_age=10.0) is False


def test_heartbeat_freshness_is_a_multiple_of_the_poll_interval():
    assert tray_handoff.fresh_seconds(2.0, 5) == 10.0
    beat = tray_handoff.heartbeat_document("0.1.0", 4242, 1000.0)
    assert tray_handoff.heartbeat_fresh(beat, now=1000.0, max_age=10.0) is True
    assert tray_handoff.heartbeat_fresh(beat, now=1010.0, max_age=10.0) is True
    assert tray_handoff.heartbeat_fresh(beat, now=1010.1, max_age=10.0) is False


def test_a_heartbeat_from_the_future_is_not_fresh():
    # The clock stepped back since the app last polled: how long ago that was
    # is unknown, and crr does not act on an unknown.
    beat = tray_handoff.heartbeat_document("0.1.0", 4242, 1000.0)
    assert tray_handoff.heartbeat_fresh(beat, now=990.0, max_age=10.0) is False


# --- transitions ----------------------------------------------------------

def test_enqueue_appends_and_never_mutates_its_input():
    before = []
    after = tray_handoff.enqueue(before, _request(), now=1000.0, retention=RETENTION)
    assert before == []
    assert after == [_request()]


def test_enqueue_refuses_a_duplicate_id():
    queue = [_request()]
    with pytest.raises(contracts.ContractError):
        tray_handoff.enqueue(queue, _request(), now=1000.0, retention=RETENTION)


def test_claim_takes_every_pending_request_once():
    queue = [_request(ID_A), _request(ID_B, now=1001.0)]
    queue, claimed = tray_handoff.claim(queue, now=1002.0, claim_timeout=CLAIM_TIMEOUT,
                                        retention=RETENTION)
    assert [r["id"] for r in claimed] == [ID_A, ID_B]
    assert all(r["state"] == "claimed" and r["claimed_at"] == 1002.0 for r in queue)
    for request in queue:
        contracts.validate_tray_request(request)
    # A second poll finds nothing: a claim is handed out exactly once.
    queue, again = tray_handoff.claim(queue, now=1003.0, claim_timeout=CLAIM_TIMEOUT,
                                      retention=RETENTION)
    assert again == []


def test_claim_never_mutates_its_input():
    before = [_request()]
    tray_handoff.claim(before, now=1001.0, claim_timeout=CLAIM_TIMEOUT, retention=RETENTION)
    assert before == [_request()]


def test_withdraw_then_claim_hands_out_nothing():
    # Order 1 of the race: crr gives up first. The late poll must get nothing,
    # or the next launcher tier and the app would both open the tab.
    queue, state = tray_handoff.withdraw([_request()], ID_A)
    assert state == "withdrawn"
    contracts.validate_tray_request(queue[0])
    queue, claimed = tray_handoff.claim(queue, now=1001.0, claim_timeout=CLAIM_TIMEOUT,
                                        retention=RETENTION)
    assert claimed == []
    assert queue[0]["state"] == "withdrawn"


def test_claim_then_withdraw_leaves_the_claim_standing():
    # Order 2: the app's poll lands first. The withdrawal must fail and say
    # so, so crr waits for the app's answer instead of opening its own tab.
    queue, claimed = tray_handoff.claim([_request()], now=1001.0,
                                        claim_timeout=CLAIM_TIMEOUT, retention=RETENTION)
    assert len(claimed) == 1
    after, state = tray_handoff.withdraw(queue, ID_A)
    assert state == "claimed"
    assert after == queue


def test_withdrawing_an_unknown_id_says_missing():
    assert tray_handoff.withdraw([], ID_A) == ([], "missing")


def test_a_poll_expires_a_request_nobody_is_waiting_for():
    # crr died while waiting (or the app was down for an hour): a tab that
    # opened long after it was asked for would come from nowhere.
    queue = [_request(now=1000.0)]
    queue, claimed = tray_handoff.claim(queue, now=1000.0 + CLAIM_TIMEOUT + 0.1,
                                        claim_timeout=CLAIM_TIMEOUT, retention=RETENTION)
    assert claimed == []
    assert queue[0]["state"] == "withdrawn"
    # And it stays unclaimable.
    queue, claimed = tray_handoff.claim(queue, now=1000.0, claim_timeout=CLAIM_TIMEOUT,
                                        retention=RETENTION)
    assert claimed == []


def test_a_request_is_still_claimable_at_its_deadline():
    queue, claimed = tray_handoff.claim([_request(now=1000.0)], now=1000.0 + CLAIM_TIMEOUT,
                                        claim_timeout=CLAIM_TIMEOUT, retention=RETENTION)
    assert len(claimed) == 1


def _claimed(request_id=ID_A):
    queue, _ = tray_handoff.claim([_request(request_id)], now=1001.0,
                                  claim_timeout=CLAIM_TIMEOUT, retention=RETENTION)
    return queue


@pytest.mark.parametrize("ok,detail", [(True, ""), (False, "wt.exe not found"),
                                       (None, "wt.exe did not exit within 15s")])
def test_complete_records_the_three_answers(ok, detail):
    queue, outcome = tray_handoff.complete(_claimed(), ID_A, ok=ok, detail=detail, now=1002.0)
    assert outcome == "recorded"
    assert queue[0]["state"] == "done"
    assert queue[0]["result"] == {"ok": ok, "detail": detail, "at": 1002.0}
    contracts.validate_tray_request(queue[0])


def test_complete_is_refused_for_anything_but_a_claimed_request():
    pending = [_request()]
    assert tray_handoff.complete(pending, ID_A, ok=True, detail="", now=1.0) == (pending, "pending")
    withdrawn, _ = tray_handoff.withdraw(pending, ID_A)
    assert tray_handoff.complete(withdrawn, ID_A, ok=True, detail="", now=1.0)[1] == "withdrawn"
    assert tray_handoff.complete([], ID_A, ok=True, detail="", now=1.0) == ([], "missing")
    done, _ = tray_handoff.complete(_claimed(), ID_A, ok=True, detail="", now=1002.0)
    # A second report must not rewrite the first.
    again, outcome = tray_handoff.complete(done, ID_A, ok=False, detail="late", now=1003.0)
    assert outcome == "done"
    assert again == done


def test_complete_caps_a_long_detail():
    queue, _ = tray_handoff.complete(_claimed(), ID_A, ok=False,
                                     detail="x" * 5000, now=1002.0)
    assert len(queue[0]["result"]["detail"]) == tray_handoff.RESULT_DETAIL_CAP


def test_forget_drops_one_request():
    queue = [_request(ID_A), _request(ID_B)]
    assert [r["id"] for r in tray_handoff.forget(queue, ID_A)] == [ID_B]
    assert tray_handoff.forget(queue, "c" * 32) == queue


def test_old_records_are_pruned_whatever_their_state():
    # Housekeeping for records whose requester died before reading them.
    old = _claimed()
    fresh = _request(ID_B, now=1000.0 + RETENTION)
    queue = tray_handoff.enqueue(old, fresh, now=1000.0 + RETENTION + 1, retention=RETENTION)
    assert [r["id"] for r in queue] == [ID_B]
    queue, _ = tray_handoff.claim(old, now=1000.0 + RETENTION + 1,
                                  claim_timeout=CLAIM_TIMEOUT, retention=RETENTION)
    assert queue == []


def test_retention_outlasts_the_longest_wait():
    assert RETENTION > CLAIM_TIMEOUT + RESULT_TIMEOUT


def test_the_poll_payload_serves_only_what_the_app_needs():
    request = _request(cwd="/home/u/proj")
    queue, claimed = tray_handoff.claim([request], now=1001.0, claim_timeout=CLAIM_TIMEOUT,
                                        retention=RETENTION)
    payload = tray_handoff.poll_payload(claimed, poll_interval=2.0)
    contracts.validate_tray_poll_payload(payload)
    assert payload == {
        "contract": contracts.TRAY_POLL_CONTRACT_VERSION,
        "poll_interval_seconds": 2.0,
        "requests": [{
            "id": ID_A, "argv": ARGV, "cwd": "/home/u/proj", "title": "",
            "created_at": 1000.0, "distro": "Ubuntu", "profile": "",
        }],
    }


@pytest.mark.parametrize("mutate", [
    lambda p: p.update(contract=2),
    lambda p: p.update(poll_interval_seconds=0),
    lambda p: p.update(poll_interval_seconds="2"),
    lambda p: p.update(requests={}),
    lambda p: p.update(extra=1),
    lambda p: p["requests"][0].update(state="claimed"),
    lambda p: p["requests"][0].pop("distro"),
    lambda p: p["requests"][0].update(argv=[]),
])
def test_a_malformed_poll_payload_is_refused(mutate):
    _, claimed = tray_handoff.claim([_request()], now=1001.0, claim_timeout=CLAIM_TIMEOUT,
                                    retention=RETENTION)
    payload = tray_handoff.poll_payload(claimed, poll_interval=2.0)
    mutate(payload)
    with pytest.raises(contracts.ContractError):
        contracts.validate_tray_poll_payload(payload)
