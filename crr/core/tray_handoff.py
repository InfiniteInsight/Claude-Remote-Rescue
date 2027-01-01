"""Tab handoff to the Windows tray app (#161): the ``tray`` spawn tier.

crr's services run outside the user's interactive Windows session, where a
process is not always allowed to create a window; a tab they launch can end
as "launched, unconfirmed". The tray app runs inside that session. So crr
records a request in its state dir, the app claims it (``crr tray poll``),
opens the tab with ``wt.exe`` and reports back (``crr tray done``).

Pure core: the shapes, every state change of a request, and the spawner
that waits on them. No file, no lock, no clock and no sleep of its own; the
store is the ``TrayQueue`` port and the time sources are handed in.

**One tab never opens twice.** A request walks ``pending -> claimed ->
done`` or ``pending -> withdrawn`` and no other way:

* the app is only ever handed a request that was pending, and that request
  becomes claimed in the same atomic step, so no second poll gets it;
* crr gives up on a request only by withdrawing it, which succeeds only
  while it is still pending, so a request the app holds is never also run
  by the next launcher tier;
* a request crr can no longer account for (claimed with no answer, gone, or
  in a queue it cannot read) is an unknown. crr reports "could not confirm"
  (``TabSpawnTimeout``) and opens nothing itself.

Times are epoch seconds.
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from crr.core import contracts

QUEUE_FILENAME = "tray_queue.json"
HEARTBEAT_FILENAME = "tray_heartbeat.json"

STATE_PENDING = "pending"
STATE_CLAIMED = "claimed"
STATE_WITHDRAWN = "withdrawn"
STATE_DONE = "done"
# Not a state a record can hold: what ``withdraw`` and ``complete`` answer
# when the queue has no such request.
MISSING = "missing"
RECORDED = "recorded"

# Housekeeping, not a setting. A record is dropped once it is this many
# times older than the longest a requester ever waits (the claim timeout
# plus the result timeout): by then nobody can still be reading it. It only
# has to be above 1; 4 leaves room for a requester held up by a loaded host.
RETENTION_WAITS = 4

# The longest answer text kept from `crr tray done`. The text comes from
# another program and lands in a file crr rewrites on every request.
RESULT_DETAIL_CAP = 500


def fresh_seconds(poll_interval: float, fresh_polls: int) -> float:
    """How old the app's heartbeat may be while crr still calls it alive:
    ``tray_heartbeat_fresh_polls`` polls' worth of ``tray_poll_interval_seconds``."""
    return poll_interval * fresh_polls


def retention_seconds(claim_timeout: float, result_timeout: float) -> float:
    """How long a record may sit in the queue before it is dropped."""
    return RETENTION_WAITS * (claim_timeout + result_timeout)


# --- shapes ---------------------------------------------------------------

def new_request(
    request_id: str,
    *,
    argv: Sequence[str],
    cwd: str | None,
    title: str,
    distro: str,
    profile: str,
    now: float,
) -> dict[str, Any]:
    """A pending request. ``cwd`` is None, never "", when there is none."""
    return {
        "id": request_id,
        "argv": list(argv),
        "cwd": cwd or None,
        "title": title,
        "distro": distro,
        "profile": profile,
        "created_at": now,
        "state": STATE_PENDING,
        "claimed_at": None,
        "result": None,
    }


def queue_document(requests: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """tray_queue.json, as written."""
    return {"v": contracts.TRAY_QUEUE_STORE_VERSION,
            "requests": [dict(request) for request in requests]}


def requests_from_document(raw: Any) -> list[dict[str, Any]]:
    """The requests in a stored queue document. Raises ``ContractError`` for
    any document this build does not know: it is refused whole, never read
    in part, because acting on half a queue is how a tab opens twice."""
    contracts.validate_tray_queue(raw)
    return [dict(request) for request in raw["requests"]]


def heartbeat_document(app_version: str, pid: int, now: float) -> dict[str, Any]:
    """tray_heartbeat.json, as written by each `crr tray poll`."""
    return {"v": contracts.TRAY_HEARTBEAT_STORE_VERSION,
            "app_version": app_version, "pid": pid, "at": now}


def heartbeat_age(raw: Any, now: float) -> float | None:
    """Seconds since the app last polled, or None when ``raw`` is not a
    heartbeat this build knows. Negative when the clock stepped back."""
    try:
        contracts.validate_tray_heartbeat(raw)
    except contracts.ContractError:
        return None
    return now - raw["at"]


def heartbeat_fresh(raw: Any, now: float, max_age: float) -> bool:
    """Is the tray app alive? Only a valid heartbeat between 0 and
    ``max_age`` seconds old says yes. One from the future (the clock stepped
    back) says nothing about now, so it is not fresh either."""
    age = heartbeat_age(raw, now)
    return age is not None and 0 <= age <= max_age


def served(request: Mapping[str, Any]) -> dict[str, Any]:
    """The part of a request the app is handed."""
    return {key: request[key] for key in contracts.TRAY_POLL_REQUEST_KEYS}


def poll_payload(claimed: Sequence[Mapping[str, Any]], poll_interval: float) -> dict[str, Any]:
    """The `crr tray poll --json` body."""
    return {
        "contract": contracts.TRAY_POLL_CONTRACT_VERSION,
        "poll_interval_seconds": poll_interval,
        "requests": [served(request) for request in claimed],
    }


# --- transitions ----------------------------------------------------------
# Each takes the queue's requests and returns a NEW list; none mutates what
# it was given. An implementation of ``TrayQueue`` runs one under its lock.

def _prune(requests: Sequence[Mapping[str, Any]], now: float,
           retention: float) -> list[dict[str, Any]]:
    return [dict(r) for r in requests if now - r["created_at"] <= retention]


def find(requests: Sequence[Mapping[str, Any]], request_id: str) -> dict[str, Any] | None:
    for request in requests:
        if request["id"] == request_id:
            return dict(request)
    return None


def enqueue(requests: Sequence[Mapping[str, Any]], request: Mapping[str, Any], *,
            now: float, retention: float) -> list[dict[str, Any]]:
    """Add ``request``; drop records nobody can still be reading."""
    contracts.validate_tray_request(request)
    kept = _prune(requests, now, retention)
    if find(kept, request["id"]) is not None:
        raise contracts.ContractError(f"tray queue already holds id {request['id']}")
    return kept + [dict(request)]


def claim(requests: Sequence[Mapping[str, Any]], *, now: float, claim_timeout: float,
          retention: float) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Claim every pending request for the app. Returns ``(requests,
    claimed)``.

    A pending request older than ``claim_timeout`` is withdrawn instead: its
    requester stopped waiting (or died waiting), and a tab that appears long
    after it was asked for comes from nowhere. A requester that is in fact
    still there reads the withdrawal and moves on to the next tier, so the
    two can never both act.
    """
    out: list[dict[str, Any]] = []
    claimed: list[dict[str, Any]] = []
    for request in _prune(requests, now, retention):
        if request["state"] == STATE_PENDING:
            if now - request["created_at"] > claim_timeout:
                request = {**request, "state": STATE_WITHDRAWN}
            else:
                request = {**request, "state": STATE_CLAIMED, "claimed_at": now}
                claimed.append(dict(request))
        out.append(request)
    return out, claimed


def withdraw(requests: Sequence[Mapping[str, Any]],
             request_id: str) -> tuple[list[dict[str, Any]], str]:
    """Withdraw a request that is still pending. Returns ``(requests,
    state)`` with the state the request is in afterwards, or ``MISSING``.
    Anything but a pending request is left exactly as it is."""
    out = [dict(request) for request in requests]
    for request in out:
        if request["id"] == request_id:
            if request["state"] == STATE_PENDING:
                request["state"] = STATE_WITHDRAWN
            return out, request["state"]
    return out, MISSING


def complete(requests: Sequence[Mapping[str, Any]], request_id: str, *, ok: bool | None,
             detail: str, now: float) -> tuple[list[dict[str, Any]], str]:
    """Record the app's answer for a request it claimed. Returns
    ``(requests, outcome)``: ``RECORDED``, or the state that refused it
    (``MISSING`` when there is no such request). Only a claimed request
    takes an answer, and only once."""
    out = [dict(request) for request in requests]
    for request in out:
        if request["id"] == request_id:
            if request["state"] != STATE_CLAIMED:
                return out, request["state"]
            request["state"] = STATE_DONE
            request["result"] = {"ok": ok, "detail": detail[:RESULT_DETAIL_CAP], "at": now}
            return out, RECORDED
    return out, MISSING


def forget(requests: Sequence[Mapping[str, Any]], request_id: str) -> list[dict[str, Any]]:
    return [dict(request) for request in requests if request["id"] != request_id]
