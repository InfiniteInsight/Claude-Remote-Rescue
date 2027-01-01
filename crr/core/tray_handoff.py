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

from typing import Any, Callable, Mapping, Sequence

from crr.core import contracts, tab_health
from crr.core.ports import TabSpawner, TabSpawnTimeout, TrayQueue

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


# --- crr doctor -----------------------------------------------------------

DOCTOR_LABEL = "tray app"
_OWN_LAUNCHERS = "tabs open through crr's own launchers"


def _ago(seconds: float) -> str:
    if seconds < 120:
        return f"{seconds:.0f}s"
    if seconds < 2 * 3600:
        return f"{seconds / 60:.0f} minutes"
    if seconds < 2 * 86400:
        return f"{seconds / 3600:.0f} hours"
    return f"{seconds / 86400:.0f} days"


def doctor_line(raw: Any, now: float, max_age: float, *,
                queue_error: str = "") -> tuple[str, bool | None, str]:
    """The tray app's line in `crr doctor`, as ``cli._check`` arguments.

    The app is optional, so its absence is not a warning. What is one: a
    queue file crr cannot read, because then no tab can be handed over
    however alive the app is. A heartbeat crr cannot interpret is unknown,
    never "not running".
    """
    if max_age <= 0:
        return (DOCTOR_LABEL, True,
                f"switched off (tray_heartbeat_fresh_polls is 0) — {_OWN_LAUNCHERS}")
    if queue_error:
        return (DOCTOR_LABEL, False,
                f"{QUEUE_FILENAME} cannot be read ({queue_error}), so no tab can be "
                f"handed to the tray app — {_OWN_LAUNCHERS}; the file only holds "
                "requests in flight, so removing it is safe")
    if raw is None:
        return DOCTOR_LABEL, True, f"not running (it has never polled) — {_OWN_LAUNCHERS}"
    age = heartbeat_age(raw, now)
    if age is None:
        return (DOCTOR_LABEL, None,
                f"{HEARTBEAT_FILENAME} is not a heartbeat this crr knows — "
                f"{_OWN_LAUNCHERS} until the app polls again")
    if age < 0:
        return (DOCTOR_LABEL, None,
                "its last poll is dated in the future (the clock moved) — "
                f"{_OWN_LAUNCHERS} until it polls again")
    if age <= max_age:
        return (DOCTOR_LABEL, True,
                f"running (version {raw['app_version']}, Windows pid {raw['pid']}), "
                f"polled {_ago(age)} ago — tabs are handed to it first")
    return (DOCTOR_LABEL, True,
            f"not running (last polled {_ago(age)} ago) — {_OWN_LAUNCHERS}")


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


# --- the spawner ----------------------------------------------------------

class TrayHandoffError(Exception):
    """Neither the tray app nor any other launcher opened the tab."""


class _Unreadable:
    """The queue could not be read this time round: the request's state is
    unknown, which is different from every state it can hold."""


_UNREADABLE = _Unreadable()


class TraySpawner:
    """TabSpawner for a WSL host with the tray app alive: the ``tray`` tier,
    tried first, in front of the tiers crr runs itself (``fallback``).

    ``open_tab`` hands the request to the app while the app's heartbeat is
    fresh, and otherwise goes straight to ``fallback``, exactly as before.
    After a handoff that the app certainly did NOT carry out (it never took
    the request, or it answered with an error) ``fallback`` runs, and
    ``last_tray_note`` says why the app was passed over. After one whose
    fate is unknown nothing else runs: see the module docstring.

    ``fallback`` is None when crr has no launcher of its own right now (WSL
    interop gone from this process's namespace); the app can still open the
    tab, since it starts ``wt.exe`` from Windows.

    ``last_tier`` / ``last_confirmed`` are read by crr.cli after a spawn,
    like ``WindowsTerminalSpawner``'s.
    """

    def __init__(
        self,
        queue: TrayQueue,
        *,
        fallback: TabSpawner | None,
        distro: str | None,
        profile: str,
        fresh_seconds: float,
        claim_timeout: float,
        result_timeout: float,
        wait_step: float,
        now: Callable[[], float],
        clock: Callable[[], float],
        sleep: Callable[[float], None],
        new_id: Callable[[], str],
        fallback_reason: str = "",
        title: str = "",
    ) -> None:
        self._queue = queue
        self._fallback = fallback
        self._fallback_reason = fallback_reason
        self._distro = distro
        self._profile = profile
        self._title = title
        self._fresh_seconds = fresh_seconds
        self._claim_timeout = claim_timeout
        self._result_timeout = result_timeout
        self._wait_step = wait_step
        self._now = now        # wall clock: what a request and a heartbeat are stamped with
        self._clock = clock    # monotonic: what the waits are measured on
        self._sleep = sleep
        self._new_id = new_id
        self.last_tier: str | None = None
        self.last_confirmed: bool = False
        self.last_tray_note: str = ""

    def tray_alive(self) -> bool:
        """Is the app's heartbeat fresh right now? A heartbeat that cannot be
        read is not a yes."""
        try:
            beat = self._queue.heartbeat()
        except Exception:
            return False
        return heartbeat_fresh(beat, self._now(), self._fresh_seconds)

    def available(self) -> bool:
        if self.tray_alive():
            return True
        return self._fallback is not None and self._fallback.available()

    def open_tab(self, argv: Sequence[str], cwd: str | None = None) -> None:
        # Reset up front, for the reason WindowsTerminalSpawner does: one
        # instance serves many spawns, and a stale tier must never be
        # recorded as this spawn's.
        self.last_tier = None
        self.last_confirmed = False
        self.last_tray_note = ""
        try:
            note = self._hand_to_tray(argv, cwd)
        except TabSpawnTimeout:
            # The app may have opened it. Never fall through.
            self.last_tier = tab_health.TIER_TRAY
            raise
        if note is None:
            self.last_tier = tab_health.TIER_TRAY
            # The app's wt.exe exited 0 in the interactive session: the same
            # evidence tier 1 has, from the one place it is reliable.
            self.last_confirmed = True
            return
        self.last_tray_note = note
        fallback = self._fallback
        if fallback is None:
            self.last_tier = tab_health.TIER_NONE
            none = self._fallback_reason or "no other launcher is available"
            if note:
                raise TrayHandoffError(
                    f"the tray app did not open the tab ({note}), and crr has no "
                    f"launcher of its own: {none}")
            raise TrayHandoffError(none)
        try:
            fallback.open_tab(argv, cwd)
        except BaseException:
            self.last_tier = getattr(fallback, "last_tier", None)
            raise
        self.last_tier = getattr(fallback, "last_tier", None)
        self.last_confirmed = getattr(fallback, "last_confirmed", True)

    def _hand_to_tray(self, argv: Sequence[str], cwd: str | None) -> str | None:
        """Ask the app to open the tab. None: it did. A string: it certainly
        did not, and this is why ("" when it was never asked because it is
        not alive). Raises ``TabSpawnTimeout`` when that cannot be told."""
        if not self.tray_alive():
            return ""
        if not self._distro:
            return ("crr could not tell its own WSL distro name, "
                    "so it did not ask the tray app")
        request_id = self._new_id()
        try:
            request = new_request(
                request_id, argv=argv, cwd=cwd, title=self._title,
                distro=self._distro, profile=self._profile, now=self._now())
            self._queue.enqueue(request, now=request["created_at"],
                                retention=retention_seconds(self._claim_timeout,
                                                            self._result_timeout))
        except contracts.ContractError as exc:
            # Raised on the read or the validation, before any write (an
            # unreadable queue, a request this build would not store):
            # nothing was queued, so nothing can have been claimed.
            return f"could not queue the request for the tray app: {exc}"
        except Exception as exc:  # an unwritable state dir, a failed lock
            # A failed write does not prove the request never reached the
            # file. Before the next tier may run it must be out of the app's
            # reach, and only the queue's own atomic answer says that it is.
            try:
                state = self._queue.withdraw(request_id)
            except Exception:
                raise TabSpawnTimeout(0.0) from exc
            if state in (MISSING, STATE_WITHDRAWN):
                if state == STATE_WITHDRAWN:
                    self._forget(request_id)
                return f"could not queue the request for the tray app: {exc}"
            # It was queued after all, and the app already has it.
        return self._await(request_id)

    def _await(self, request_id: str) -> str | None:
        started = self._clock()
        claim_deadline = started + self._claim_timeout
        give_up = claim_deadline + self._result_timeout
        claimed_since: float | None = None
        while True:
            t = self._clock()
            try:
                record: Any = self._queue.get(request_id)
            except Exception:
                record = _UNREADABLE
            if record is None:
                # Queued a moment ago, gone now, and not by this spawner.
                raise TabSpawnTimeout(round(t - started, 1))
            if record is not _UNREADABLE:
                state = record["state"]
                if state == STATE_DONE:
                    return self._read_result(request_id, record, t - started)
                if state == STATE_WITHDRAWN:
                    self._forget(request_id)
                    return "the request expired before the tray app took it"
                if state == STATE_PENDING and t >= claim_deadline:
                    # The read above is not the decision: the app may claim
                    # between it and this call. Only the atomic withdrawal's
                    # own answer says whether the next tier may run.
                    try:
                        state = self._queue.withdraw(request_id)
                    except Exception:
                        state = None
                    if state == STATE_WITHDRAWN:
                        self._forget(request_id)
                        return (f"the tray app did not take the request within "
                                f"{self._claim_timeout:g}s")
                    if state == MISSING:
                        raise TabSpawnTimeout(round(t - started, 1))
                if state == STATE_CLAIMED:
                    if claimed_since is None:
                        claimed_since = t
                    if t - claimed_since >= self._result_timeout:
                        raise TabSpawnTimeout(self._result_timeout)
            if t >= give_up:
                raise TabSpawnTimeout(self._claim_timeout + self._result_timeout)
            self._sleep(self._wait_step)

    def _read_result(self, request_id: str, record: Mapping[str, Any],
                     elapsed: float) -> str | None:
        result = record["result"]
        self._forget(request_id)
        if result["ok"] is True:
            return None
        if result["ok"] is None:
            # The app launched it and could not tell whether it landed.
            raise TabSpawnTimeout(round(elapsed, 1))
        return result["detail"] or "the tray app reported a failure"

    def _forget(self, request_id: str) -> None:
        """Best effort: a record left behind is pruned later, and a failed
        cleanup must not change what is reported about the tab."""
        try:
            self._queue.forget(request_id)
        except Exception:
            pass
