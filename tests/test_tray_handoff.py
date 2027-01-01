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

from crr.core import contracts, tab_health, tray_handoff
from crr.core.ports import TabSpawnTimeout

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
    {"v": 1.0, "requests": []},                     # not an integer (1.0 == 1 in Python)
    {"v": True, "requests": []},                    # nor is a bool (True == 1)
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
    {"v": 1.0, "app_version": "1", "pid": 1, "at": 1.0},     # not an integer
    {"v": True, "app_version": "1", "pid": 1, "at": 1.0},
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


# --- the spawner ----------------------------------------------------------

class _MemoryQueue:
    """The TrayQueue port over a list, using the same transitions the file
    adapter does. ``fail`` names methods that raise, to stand in for a state
    dir that cannot be read or written."""

    def __init__(self):
        self.requests = []
        self.beat = None
        self.fail = set()
        self.enqueued = []
        self.after_enqueue = None

    def _check(self, name):
        if name in self.fail:
            raise OSError(f"{name}: state dir unavailable")

    def heartbeat(self):
        self._check("heartbeat")
        return self.beat

    def enqueue(self, request, *, now, retention):
        self._check("enqueue")
        self.requests = tray_handoff.enqueue(self.requests, request, now=now,
                                             retention=retention)
        self.enqueued.append(request["id"])
        # A write that reached the file and still raised (a failure after
        # the rename): the caller is told "failed" about a queued request.
        self._check("enqueue-after-write")
        if self.after_enqueue is not None:
            self.after_enqueue()

    def get(self, request_id):
        self._check("get")
        return tray_handoff.find(self.requests, request_id)

    def withdraw(self, request_id):
        self._check("withdraw")
        self.requests, state = tray_handoff.withdraw(self.requests, request_id)
        return state

    def forget(self, request_id):
        self._check("forget")
        self.requests = tray_handoff.forget(self.requests, request_id)

    def poll(self, heartbeat, *, now, claim_timeout, retention):
        self.beat = heartbeat
        self.requests, claimed = tray_handoff.claim(
            self.requests, now=now, claim_timeout=claim_timeout, retention=retention)
        return claimed

    def complete(self, request_id, *, ok, detail, now):
        self.requests, outcome = tray_handoff.complete(
            self.requests, request_id, ok=ok, detail=detail, now=now)
        return outcome


class _Fallback:
    """Stands in for the wt/aumid/console spawner."""

    def __init__(self, *, tier=tab_health.TIER_WT, confirmed=True, error=None):
        self.calls = []
        self.last_tier = None
        self.last_confirmed = False
        self._tier, self._confirmed, self._error = tier, confirmed, error

    def available(self):
        return True

    def open_tab(self, argv, cwd=None):
        self.calls.append((list(argv), cwd))
        self.last_tier = self._tier
        self.last_confirmed = self._confirmed
        if self._error is not None:
            raise self._error


class _World:
    """A fake clock whose ``sleep`` also plays the tray app: ``at(t, fn)``
    runs ``fn`` the first time the clock reaches ``t``."""

    def __init__(self, queue):
        self.queue = queue
        self.now = 1000.0
        self.script = []
        self.ids = iter([ID_A, ID_B, "c" * 32, "d" * 32])

    def clock(self):
        return self.now

    def sleep(self, seconds):
        assert seconds > 0
        self.now += seconds
        due = [entry for entry in self.script if entry[0] <= self.now]
        self.script = [entry for entry in self.script if entry[0] > self.now]
        for _, fn in sorted(due, key=lambda entry: entry[0]):
            fn()

    def at(self, t, fn):
        self.script.append((1000.0 + t, fn))

    def app_polls(self, now=None):
        now = self.now if now is None else now
        return self.queue.poll(tray_handoff.heartbeat_document("0.1.0", 1, now),
                               now=now, claim_timeout=CLAIM_TIMEOUT,
                               retention=RETENTION)

    def app_reports(self, ok, detail=""):
        return self.queue.complete(self.queue.enqueued[-1], ok=ok, detail=detail, now=self.now)


def _spawner(queue, world, fallback, **over):
    options = dict(
        fallback=fallback, distro="Ubuntu", profile="",
        fresh_seconds=10.0, claim_timeout=CLAIM_TIMEOUT, result_timeout=RESULT_TIMEOUT,
        wait_step=0.1, now=world.clock, clock=world.clock, sleep=world.sleep,
        new_id=lambda: next(world.ids),
    )
    options.update(over)
    return tray_handoff.TraySpawner(queue, **options)


def _alive(queue, world):
    queue.beat = tray_handoff.heartbeat_document("0.1.0", 1, world.now)


def test_without_a_fresh_heartbeat_the_existing_tiers_run_as_today():
    queue = _MemoryQueue()
    world = _World(queue)
    fallback = _Fallback()
    spawner = _spawner(queue, world, fallback)
    spawner.open_tab(ARGV, cwd="/home/u")
    assert fallback.calls == [(ARGV, "/home/u")]
    assert queue.enqueued == []                    # nothing was ever queued
    assert world.now == 1000.0                     # and nothing was waited for
    assert (spawner.last_tier, spawner.last_confirmed) == (tab_health.TIER_WT, True)
    assert spawner.last_tray_note == ""


def test_a_stale_heartbeat_is_not_alive():
    queue = _MemoryQueue()
    world = _World(queue)
    queue.beat = tray_handoff.heartbeat_document("0.1.0", 1, world.now - 10.5)
    fallback = _Fallback()
    spawner = _spawner(queue, world, fallback)
    assert spawner.tray_alive() is False
    spawner.open_tab(ARGV)
    assert queue.enqueued == []
    assert len(fallback.calls) == 1


def test_the_tray_opens_the_tab_and_no_other_tier_runs():
    queue = _MemoryQueue()
    world = _World(queue)
    _alive(queue, world)
    world.at(1.5, world.app_polls)
    world.at(2.5, lambda: world.app_reports(True))
    fallback = _Fallback()
    spawner = _spawner(queue, world, fallback, profile="Ubuntu (crr)")
    spawner.open_tab(ARGV, cwd="/home/u/proj")
    assert fallback.calls == []
    assert (spawner.last_tier, spawner.last_confirmed) == (tab_health.TIER_TRAY, True)
    assert spawner.last_tray_note == ""
    assert queue.requests == []                    # read, then forgotten


def test_the_request_carries_argv_cwd_distro_and_profile():
    queue = _MemoryQueue()
    world = _World(queue)
    _alive(queue, world)
    seen = []
    world.at(1.0, lambda: seen.extend(world.app_polls()))
    world.at(2.0, lambda: world.app_reports(True))
    spawner = _spawner(queue, world, _Fallback(), profile="Ubuntu (crr)")
    spawner.open_tab(ARGV, cwd="/home/u/proj")
    assert len(seen) == 1
    request = seen[0]
    assert (request["argv"], request["cwd"]) == (ARGV, "/home/u/proj")
    assert (request["distro"], request["profile"]) == ("Ubuntu", "Ubuntu (crr)")
    assert request["created_at"] == 1000.0


def test_an_unclaimed_request_is_withdrawn_and_the_next_tier_runs_once():
    queue = _MemoryQueue()
    world = _World(queue)
    _alive(queue, world)
    fallback = _Fallback()
    spawner = _spawner(queue, world, fallback)
    spawner.open_tab(ARGV)
    assert len(fallback.calls) == 1
    assert CLAIM_TIMEOUT - 0.2 < world.now - 1000.0 < CLAIM_TIMEOUT + 0.5
    assert spawner.last_tier == tab_health.TIER_WT
    assert "did not take the request within 8s" in spawner.last_tray_note
    # The withdrawn request is gone: a poll that arrives now gets nothing.
    assert world.app_polls() == []
    assert queue.complete(ID_A, ok=True, detail="", now=world.now) == "missing"


def test_race_a_claim_just_before_the_deadline_is_never_also_run_by_the_next_tier():
    # The app's poll lands in the last moment before crr's claim deadline.
    # crr's withdrawal then fails, so it must wait for the app's answer.
    queue = _MemoryQueue()
    world = _World(queue)
    _alive(queue, world)
    world.at(CLAIM_TIMEOUT - 0.25, world.app_polls)
    world.at(CLAIM_TIMEOUT + 5.0, lambda: world.app_reports(True))
    fallback = _Fallback()
    spawner = _spawner(queue, world, fallback)
    spawner.open_tab(ARGV)
    assert fallback.calls == []
    assert spawner.last_tier == tab_health.TIER_TRAY


def test_race_a_at_the_lock_the_claim_wins_between_the_read_and_the_withdrawal():
    # Tighter still: crr reads "pending" at its deadline, and the claim lands
    # before crr's withdrawal takes the lock. Only the atomic withdrawal's
    # own answer may decide.
    queue = _MemoryQueue()
    world = _World(queue)
    _alive(queue, world)
    real_withdraw = queue.withdraw

    def withdraw_after_a_late_claim(request_id):
        # `crr tray poll` reads its clock before it takes the lock, so its
        # "now" can be a little behind: by its own reckoning the request has
        # not expired yet, and it claims.
        assert len(world.app_polls(now=world.now - 0.5)) == 1
        return real_withdraw(request_id)

    queue.withdraw = withdraw_after_a_late_claim
    world.at(CLAIM_TIMEOUT + 3.0, lambda: world.app_reports(True))
    fallback = _Fallback()
    spawner = _spawner(queue, world, fallback)
    spawner.open_tab(ARGV)
    assert fallback.calls == []
    assert spawner.last_tier == tab_health.TIER_TRAY


def test_race_b_a_poll_just_after_the_withdrawal_claims_nothing():
    queue = _MemoryQueue()
    world = _World(queue)
    _alive(queue, world)
    claimed_late = []
    real_forget = queue.forget

    def poll_between_withdraw_and_forget(request_id):
        # The narrowest window: withdrawn, but not yet removed.
        claimed_late.extend(world.app_polls())
        real_forget(request_id)

    queue.forget = poll_between_withdraw_and_forget
    fallback = _Fallback()
    spawner = _spawner(queue, world, fallback)
    spawner.open_tab(ARGV)
    assert claimed_late == []
    assert len(fallback.calls) == 1


def test_a_poll_at_the_deadline_either_claims_or_expires_never_both():
    # The same moment seen the other way: the poll's clock is NOT behind, so
    # it finds the request past its claim timeout and expires it. crr's
    # withdrawal then reads "withdrawn" and the next tier runs, once.
    queue = _MemoryQueue()
    world = _World(queue)
    _alive(queue, world)
    real_withdraw = queue.withdraw
    late = []

    def withdraw_after_a_late_poll(request_id):
        late.extend(world.app_polls(now=world.now + 0.5))
        return real_withdraw(request_id)

    queue.withdraw = withdraw_after_a_late_poll
    fallback = _Fallback()
    spawner = _spawner(queue, world, fallback)
    spawner.open_tab(ARGV)
    assert late == []
    assert len(fallback.calls) == 1


def test_a_request_the_poll_itself_expired_falls_through():
    # The poll's own expiry (for requesters that died) fires a moment before
    # crr's deadline: the request is withdrawn, so the next tier runs.
    queue = _MemoryQueue()
    world = _World(queue)
    _alive(queue, world)

    def expire():
        queue.requests, _ = tray_handoff.withdraw(queue.requests, ID_A)

    world.at(3.0, expire)
    fallback = _Fallback()
    spawner = _spawner(queue, world, fallback)
    spawner.open_tab(ARGV)
    assert len(fallback.calls) == 1
    assert world.now - 1000.0 < CLAIM_TIMEOUT
    assert queue.requests == []


def test_a_claimed_request_with_no_answer_is_unconfirmed_never_a_second_tab():
    queue = _MemoryQueue()
    world = _World(queue)
    _alive(queue, world)
    world.at(1.0, world.app_polls)                 # claimed; the app then goes quiet
    fallback = _Fallback()
    spawner = _spawner(queue, world, fallback)
    with pytest.raises(TabSpawnTimeout) as exc:
        spawner.open_tab(ARGV)
    assert exc.value.seconds == RESULT_TIMEOUT
    assert fallback.calls == []
    assert (spawner.last_tier, spawner.last_confirmed) == (tab_health.TIER_TRAY, False)
    assert RESULT_TIMEOUT - 0.2 < world.now - 1001.0 < RESULT_TIMEOUT + 0.5


def test_an_answer_the_app_could_not_confirm_is_unconfirmed_never_a_second_tab():
    queue = _MemoryQueue()
    world = _World(queue)
    _alive(queue, world)
    world.at(1.0, world.app_polls)
    world.at(16.0, lambda: world.app_reports(None, "wt.exe did not exit within 15s"))
    fallback = _Fallback()
    spawner = _spawner(queue, world, fallback)
    with pytest.raises(TabSpawnTimeout):
        spawner.open_tab(ARGV)
    assert fallback.calls == []
    assert (spawner.last_tier, spawner.last_confirmed) == (tab_health.TIER_TRAY, False)
    assert queue.requests == []


def test_a_refusal_from_the_app_runs_the_next_tier_and_keeps_the_reason():
    queue = _MemoryQueue()
    world = _World(queue)
    _alive(queue, world)
    world.at(1.0, world.app_polls)
    world.at(1.5, lambda: world.app_reports(False, "refused: argv[0] 'sh' is not allowed"))
    fallback = _Fallback(tier=tab_health.TIER_AUMID, confirmed=False)
    spawner = _spawner(queue, world, fallback)
    spawner.open_tab(ARGV)
    assert len(fallback.calls) == 1
    assert (spawner.last_tier, spawner.last_confirmed) == (tab_health.TIER_AUMID, False)
    assert spawner.last_tray_note == "refused: argv[0] 'sh' is not allowed"


def test_with_no_other_launcher_a_refusal_is_the_error():
    queue = _MemoryQueue()
    world = _World(queue)
    _alive(queue, world)
    world.at(1.0, world.app_polls)
    world.at(1.5, lambda: world.app_reports(False, "wt.exe not found"))
    spawner = _spawner(queue, world, None,
                       fallback_reason="Linux cannot run Windows programs right now")
    with pytest.raises(tray_handoff.TrayHandoffError) as exc:
        spawner.open_tab(ARGV)
    assert "wt.exe not found" in str(exc.value)
    assert "Linux cannot run Windows programs right now" in str(exc.value)
    assert spawner.last_tier == tab_health.TIER_NONE


def test_with_no_other_launcher_the_tray_alone_still_opens_tabs():
    # The case the tray tier exists for: WSL interop is dead in the service's
    # namespace, so wt.exe cannot be run from here at all.
    queue = _MemoryQueue()
    world = _World(queue)
    _alive(queue, world)
    world.at(1.0, world.app_polls)
    world.at(1.5, lambda: world.app_reports(True))
    spawner = _spawner(queue, world, None)
    assert spawner.available() is True
    spawner.open_tab(ARGV)
    assert spawner.last_tier == tab_health.TIER_TRAY


def test_available_needs_the_tray_or_another_launcher():
    queue = _MemoryQueue()
    world = _World(queue)
    assert _spawner(queue, world, None).available() is False
    assert _spawner(queue, world, _Fallback()).available() is True
    queue.fail.add("heartbeat")
    assert _spawner(queue, world, None).available() is False


def test_a_fallback_timeout_propagates_with_the_fallback_tier():
    queue = _MemoryQueue()
    world = _World(queue)
    fallback = _Fallback(confirmed=False, error=TabSpawnTimeout(30))
    spawner = _spawner(queue, world, fallback)
    with pytest.raises(TabSpawnTimeout):
        spawner.open_tab(ARGV)
    assert (spawner.last_tier, spawner.last_confirmed) == (tab_health.TIER_WT, False)


def test_a_fallback_failure_propagates_as_no_launcher_worked():
    queue = _MemoryQueue()
    world = _World(queue)
    fallback = _Fallback(tier=tab_health.TIER_NONE, confirmed=False, error=OSError("ENOEXEC"))
    spawner = _spawner(queue, world, fallback)
    with pytest.raises(OSError):
        spawner.open_tab(ARGV)
    assert spawner.last_tier == tab_health.TIER_NONE


def test_each_spawn_starts_from_a_clean_slate():
    queue = _MemoryQueue()
    world = _World(queue)
    _alive(queue, world)
    world.at(1.0, world.app_polls)
    world.at(1.5, lambda: world.app_reports(False, "refused"))
    fallback = _Fallback()
    spawner = _spawner(queue, world, fallback)
    spawner.open_tab(ARGV)
    assert spawner.last_tray_note == "refused"
    queue.beat = None                               # the app went away
    spawner.open_tab(ARGV)
    assert spawner.last_tray_note == ""


def test_a_queue_that_cannot_be_written_falls_through_before_anything_is_queued():
    queue = _MemoryQueue()
    world = _World(queue)
    _alive(queue, world)
    queue.fail.add("enqueue")
    fallback = _Fallback()
    spawner = _spawner(queue, world, fallback)
    spawner.open_tab(ARGV)
    assert len(fallback.calls) == 1
    assert "could not queue" in spawner.last_tray_note
    assert world.now == 1000.0


def test_an_unreadable_queue_falls_through_without_touching_it():
    # A ContractError is raised on the read or the validation, before any
    # write: nothing was queued, and crr says so without a second attempt.
    queue = _MemoryQueue()
    world = _World(queue)
    _alive(queue, world)

    def unreadable(request, *, now, retention):
        raise contracts.ContractError("tray_queue.json: not JSON")

    queue.enqueue = unreadable
    queue.fail.add("withdraw")
    fallback = _Fallback()
    spawner = _spawner(queue, world, fallback)
    spawner.open_tab(ARGV)
    assert len(fallback.calls) == 1
    assert "could not queue" in spawner.last_tray_note


def test_an_enqueue_that_failed_after_its_write_is_withdrawn_before_the_next_tier():
    # "enqueue raised" does not prove the request is not in the file. Before
    # crr opens the tab itself, the request must be out of the app's reach.
    queue = _MemoryQueue()
    world = _World(queue)
    _alive(queue, world)
    queue.fail.add("enqueue-after-write")
    fallback = _Fallback()
    spawner = _spawner(queue, world, fallback)
    spawner.open_tab(ARGV)
    assert len(fallback.calls) == 1
    assert "could not queue" in spawner.last_tray_note
    # Nothing is left for the app to take.
    assert world.app_polls() == []
    assert [r["state"] for r in queue.requests] in ([], ["withdrawn"])


def test_an_enqueue_that_failed_after_its_write_and_was_claimed_is_waited_for():
    queue = _MemoryQueue()
    world = _World(queue)
    _alive(queue, world)
    queue.fail.add("enqueue-after-write")
    # The app polls in the instant between the write and crr's second look.
    original = queue.withdraw

    polled = []

    def claimed_first(request_id):
        if not polled:
            polled.append(world.app_polls())
        return original(request_id)

    queue.withdraw = claimed_first
    world.at(1.0, lambda: world.app_reports(True))
    fallback = _Fallback()
    spawner = _spawner(queue, world, fallback)
    spawner.open_tab(ARGV)
    assert fallback.calls == []
    assert spawner.last_tier == tab_health.TIER_TRAY


def test_an_enqueue_whose_fate_cannot_be_told_is_unknown_never_a_second_tab():
    queue = _MemoryQueue()
    world = _World(queue)
    _alive(queue, world)
    queue.fail.update({"enqueue-after-write", "withdraw"})
    fallback = _Fallback()
    spawner = _spawner(queue, world, fallback)
    with pytest.raises(TabSpawnTimeout):
        spawner.open_tab(ARGV)
    assert fallback.calls == []
    assert spawner.last_tier == tab_health.TIER_TRAY


def test_an_unreadable_heartbeat_is_not_alive():
    queue = _MemoryQueue()
    world = _World(queue)
    _alive(queue, world)
    queue.fail.add("heartbeat")
    fallback = _Fallback()
    spawner = _spawner(queue, world, fallback)
    spawner.open_tab(ARGV)
    assert queue.enqueued == []
    assert len(fallback.calls) == 1


def test_without_a_distro_name_the_tray_is_not_asked():
    # Every request names its distro; crr does not send a guess.
    queue = _MemoryQueue()
    world = _World(queue)
    _alive(queue, world)
    fallback = _Fallback()
    spawner = _spawner(queue, world, fallback, distro=None)
    spawner.open_tab(ARGV)
    assert queue.enqueued == []
    assert len(fallback.calls) == 1
    assert "distro" in spawner.last_tray_note


def test_a_queue_that_goes_unreadable_mid_wait_is_unknown_never_a_second_tab():
    # Once the request is queued, the app may have taken it. If crr can no
    # longer read the queue it cannot know, and it does not act on unknown.
    queue = _MemoryQueue()
    world = _World(queue)
    _alive(queue, world)
    world.at(0.5, lambda: queue.fail.update({"get", "withdraw"}))
    fallback = _Fallback()
    spawner = _spawner(queue, world, fallback)
    with pytest.raises(TabSpawnTimeout):
        spawner.open_tab(ARGV)
    assert fallback.calls == []
    assert spawner.last_tier == tab_health.TIER_TRAY
    assert world.now - 1000.0 < CLAIM_TIMEOUT + RESULT_TIMEOUT + 1


def test_a_request_that_vanishes_mid_wait_is_unknown_never_a_second_tab():
    queue = _MemoryQueue()
    world = _World(queue)
    _alive(queue, world)
    world.at(1.0, world.app_polls)

    def vanish():
        queue.requests = []

    world.at(2.0, vanish)
    fallback = _Fallback()
    spawner = _spawner(queue, world, fallback)
    with pytest.raises(TabSpawnTimeout):
        spawner.open_tab(ARGV)
    assert fallback.calls == []


def test_a_failed_forget_does_not_turn_a_success_into_a_failure():
    queue = _MemoryQueue()
    world = _World(queue)
    _alive(queue, world)
    world.at(1.0, world.app_polls)
    world.at(1.5, lambda: world.app_reports(True))
    queue.fail.add("forget")
    fallback = _Fallback()
    spawner = _spawner(queue, world, fallback)
    spawner.open_tab(ARGV)
    assert fallback.calls == []
    assert spawner.last_tier == tab_health.TIER_TRAY


def test_the_spawner_satisfies_the_tab_spawner_port():
    from crr.core.ports import TabSpawner

    queue = _MemoryQueue()
    assert isinstance(_spawner(queue, _World(queue), None), TabSpawner)
