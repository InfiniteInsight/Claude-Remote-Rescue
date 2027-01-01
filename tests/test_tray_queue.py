"""tray_queue.json and tray_heartbeat.json in the state dir (#161) — the
adapter behind the ``TrayQueue`` port.

The state changes themselves are pure and tested in test_tray_handoff.py.
What only a real file and a real lock can show is tested here: that each
change is atomic against the others across threads, that the queue has its
OWN lock (a tab is requested from inside crr's mutation lock, so the app's
poll must never need that one), and that a file this build cannot read is
refused rather than overwritten.
"""

import json
import threading

import pytest

from crr.adapters import tray_queue
from crr.adapters.locking import mutation_lock, tray_lock
from crr.core import contracts, tray_handoff
from crr.core.ports import TrayQueue

ARGV = ["tmux", "attach", "-t", "crr-12345678"]
CLAIM_TIMEOUT = 8.0
RETENTION = tray_handoff.retention_seconds(CLAIM_TIMEOUT, 30.0)


def _id(n):
    return f"{n:032x}"


def _request(n=1, now=1000.0):
    return tray_handoff.new_request(_id(n), argv=ARGV, cwd="/home/u", title="",
                                    distro="Ubuntu", profile="", now=now)


def _beat(now=1000.0):
    return tray_handoff.heartbeat_document("0.1.0", 4242, now)


def _poll(queue, now=1001.0):
    return queue.poll(_beat(now), now=now, claim_timeout=CLAIM_TIMEOUT, retention=RETENTION)


def _stored(sd):
    return json.loads((sd / tray_handoff.QUEUE_FILENAME).read_text(encoding="utf-8"))


def test_it_implements_the_port(tmp_path):
    assert isinstance(tray_queue.FileTrayQueue(tmp_path), TrayQueue)


def test_an_empty_state_dir_has_no_heartbeat_and_no_requests(tmp_path):
    queue = tray_queue.FileTrayQueue(tmp_path)
    assert queue.heartbeat() is None
    assert queue.get(_id(1)) is None
    assert queue.withdraw(_id(1)) == "missing"
    assert list(tmp_path.iterdir()) in ([], [tmp_path / ".crr-tray.lock"])


def test_enqueue_writes_the_versioned_document(tmp_path):
    queue = tray_queue.FileTrayQueue(tmp_path)
    queue.enqueue(_request(), now=1000.0, retention=RETENTION)
    stored = _stored(tmp_path)
    contracts.validate_tray_queue(stored)
    assert stored == {"v": contracts.TRAY_QUEUE_STORE_VERSION, "requests": [_request()]}
    assert queue.get(_id(1)) == _request()


def test_enqueue_creates_a_missing_state_dir(tmp_path):
    queue = tray_queue.FileTrayQueue(tmp_path / "state" / "crr")
    queue.enqueue(_request(), now=1000.0, retention=RETENTION)
    assert queue.get(_id(1))["state"] == "pending"


def test_poll_records_the_heartbeat_and_claims(tmp_path):
    queue = tray_queue.FileTrayQueue(tmp_path)
    queue.enqueue(_request(), now=1000.0, retention=RETENTION)
    claimed = _poll(queue)
    assert [r["id"] for r in claimed] == [_id(1)]
    assert queue.heartbeat() == _beat(1001.0)
    assert queue.get(_id(1))["state"] == "claimed"
    assert _poll(queue, now=1002.0) == []
    assert queue.heartbeat() == _beat(1002.0)


def test_an_idle_poll_writes_only_the_heartbeat(tmp_path):
    queue = tray_queue.FileTrayQueue(tmp_path)
    assert _poll(queue) == []
    assert not (tmp_path / tray_handoff.QUEUE_FILENAME).exists()
    assert (tmp_path / tray_handoff.HEARTBEAT_FILENAME).exists()


def test_withdraw_then_poll_and_poll_then_withdraw(tmp_path):
    # Both orders of the race, on real files.
    queue = tray_queue.FileTrayQueue(tmp_path)
    queue.enqueue(_request(1), now=1000.0, retention=RETENTION)
    assert queue.withdraw(_id(1)) == "withdrawn"
    assert _poll(queue) == []

    queue.enqueue(_request(2), now=1000.0, retention=RETENTION)
    assert [r["id"] for r in _poll(queue)] == [_id(2)]
    assert queue.withdraw(_id(2)) == "claimed"
    assert queue.get(_id(2))["state"] == "claimed"


def test_complete_and_forget(tmp_path):
    queue = tray_queue.FileTrayQueue(tmp_path)
    queue.enqueue(_request(), now=1000.0, retention=RETENTION)
    assert queue.complete(_id(1), ok=True, detail="", now=1002.0) == "pending"
    _poll(queue)
    assert queue.complete(_id(1), ok=None, detail="could not tell", now=1002.0) == "recorded"
    assert queue.get(_id(1))["result"] == {"ok": None, "detail": "could not tell", "at": 1002.0}
    assert queue.complete(_id(1), ok=True, detail="", now=1003.0) == "done"
    queue.forget(_id(1))
    assert queue.get(_id(1)) is None
    assert queue.complete(_id(1), ok=True, detail="", now=1003.0) == "missing"


def test_no_temp_files_are_left_behind(tmp_path):
    queue = tray_queue.FileTrayQueue(tmp_path)
    for n in range(1, 4):
        queue.enqueue(_request(n), now=1000.0, retention=RETENTION)
        _poll(queue)
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        ".crr-tray.lock", tray_handoff.HEARTBEAT_FILENAME, tray_handoff.QUEUE_FILENAME]


@pytest.mark.parametrize("content", [
    "{not json",
    json.dumps({"v": 99, "requests": []}),
    json.dumps({"requests": []}),
    json.dumps([]),
])
def test_a_queue_file_this_build_cannot_read_is_refused_and_left_alone(tmp_path, content):
    path = tmp_path / tray_handoff.QUEUE_FILENAME
    path.write_text(content, encoding="utf-8")
    queue = tray_queue.FileTrayQueue(tmp_path)
    with pytest.raises(contracts.ContractError):
        queue.get(_id(1))
    with pytest.raises(contracts.ContractError):
        queue.enqueue(_request(), now=1000.0, retention=RETENTION)
    with pytest.raises(contracts.ContractError):
        queue.withdraw(_id(1))
    with pytest.raises(contracts.ContractError):
        _poll(queue)
    # Not overwritten, and no heartbeat: crr must not be told the app is
    # alive while it cannot hand it anything.
    assert path.read_text(encoding="utf-8") == content
    assert queue.heartbeat() is None


@pytest.mark.parametrize("content", ["{not json", json.dumps({"v": 99}), json.dumps([1])])
def test_a_heartbeat_file_this_build_cannot_read_is_no_heartbeat(tmp_path, content):
    (tmp_path / tray_handoff.HEARTBEAT_FILENAME).write_text(content, encoding="utf-8")
    queue = tray_queue.FileTrayQueue(tmp_path)
    raw = queue.heartbeat()
    assert tray_handoff.heartbeat_fresh(raw, now=1.0, max_age=1e9) is False
    # The next poll replaces it.
    _poll(queue)
    assert queue.heartbeat() == _beat(1001.0)


def test_the_queue_does_not_need_the_mutation_lock(tmp_path):
    # crr asks for a tab from INSIDE its mutation lock (every op that opens
    # one holds it), then waits for the app. If `crr tray poll` needed that
    # lock it could not run until the wait had already timed out.
    queue = tray_queue.FileTrayQueue(tmp_path)
    done = []

    def app():
        done.append(_poll(queue))
        done.append(queue.complete(_id(1), ok=True, detail="", now=1002.0))

    with mutation_lock(tmp_path):
        queue.enqueue(_request(), now=1000.0, retention=RETENTION)
        thread = threading.Thread(target=app, daemon=True)
        thread.start()
        thread.join(timeout=10)
        assert not thread.is_alive(), "the tray poll blocked on crr's mutation lock"
        assert queue.get(_id(1))["state"] == "done"
    assert done[1] == "recorded"


def test_the_tray_lock_is_exclusive_across_threads(tmp_path):
    inside = []
    overlaps = []
    barrier = threading.Barrier(4)

    def worker():
        barrier.wait()
        for _ in range(50):
            with tray_lock(tmp_path):
                inside.append(1)
                if len(inside) != 1:
                    overlaps.append(len(inside))
                inside.pop()

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert overlaps == []


def test_a_request_is_claimed_or_withdrawn_never_both_under_contention(tmp_path):
    # Many rounds of the real race: one thread polls while another
    # withdraws. Whatever the interleaving, exactly one of them wins.
    queue = tray_queue.FileTrayQueue(tmp_path)
    both = []
    neither = []
    for n in range(1, 201):
        queue.enqueue(_request(n), now=1000.0, retention=RETENTION)
        barrier = threading.Barrier(2)
        result = {}

        def poller():
            barrier.wait()
            result["claimed"] = [r["id"] for r in _poll(queue)]

        def withdrawer(request_id=_id(n)):
            barrier.wait()
            result["state"] = queue.withdraw(request_id)

        threads = [threading.Thread(target=poller), threading.Thread(target=withdrawer)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        claimed = _id(n) in result["claimed"]
        withdrawn = result["state"] == "withdrawn"
        if claimed and withdrawn:
            both.append(n)
        if not claimed and not withdrawn:
            neither.append(n)
        # What the file says agrees with what each side was told.
        assert queue.get(_id(n))["state"] == ("claimed" if claimed else "withdrawn")
        queue.forget(_id(n))
    assert both == []
    assert neither == []
