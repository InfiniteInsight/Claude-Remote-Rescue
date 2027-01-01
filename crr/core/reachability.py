"""Is this session reachable from the phone, and may it be restarted?
(spec 2026-08-09, Phases 1-2 — replaces the record-counting detector.)

Pure core: two predicates over facts an adapter already sampled from
Claude Code's own per-process state file. No I/O, no clock — mirrors
``crr.core.takeover.ready_to_take_over``'s shape.

Why this replaced counting transcript records: the old detector needed a
median of 8 minutes of ACTIVE work to fire (measured across 93 transcripts
/ 3,659 continuously-active windows) and never fired at all on an idle
session, because an idle session writes no records. That is precisely the
session the feature exists for — the one sitting disconnected while its
owner is away from the keyboard. The old design treated it as a false
positive; it is the case.
"""

from __future__ import annotations

from typing import Mapping

from crr.core.config import DEFAULTS

REACHABLE = "reachable"
UNREACHABLE = "unreachable"
UNKNOWN = "unknown"

# Claude Code's own `status` values, observed on disk. `waiting` carries a
# `waitingFor` describing what it is blocked on ("permission prompt",
# "input needed").
_KICKABLE = ("idle", "waiting")
_BUSY = ("busy", "shell")


def reachability(
    bridge_session_id: str | None, *, pid_matched: bool, field_present: bool,
) -> str:
    """Classify the phone link as reachable / unreachable / unknown.

    Every failure route lands on ``unknown``; none may produce a positive
    claim. In order:

    - ``pid_matched`` False — the newest state file for this session id
      belongs to a pid that is NOT one of this session's live claude
      processes. It is a leftover from a dead process, or worse a RECYCLED
      pid now owned by something unrelated. Measured on the author's
      machine: 117 of 133 state files had dead pids and 2 had recycled
      ones, and one session had three files with two "alive" pids. A
      liveness check alone returns a confident wrong answer.
    - ``field_present`` False — the file carries no ``bridgeSessionId`` key
      at all (an older Claude Code, or a renamed field). Absence of the
      field is not evidence the bridge is down.
    - otherwise the id itself decides. Falsy (``None``, and ``""`` for
      safety) is ``unreachable``; anything else is ``reachable``.
    """
    if not pid_matched or not field_present:
        return UNKNOWN
    if bridge_session_id is None:
        return UNREACHABLE          # an explicit null: the setter ran teardown
    if not bridge_session_id:
        # Present, a string, and empty. The enumerated writer emits a session
        # object or an explicit null — never "". An unparseable value must
        # not read as "down" (adversarial review 2026-08-10): `unreachable`
        # is on the kick path, and with `status: "waiting"` the boundary
        # corroboration is deliberately skipped, so this would SIGTERM a
        # live process on evidence nobody has.
        return UNKNOWN
    return REACHABLE


# Why a session reads ``unknown``, in the order ``unknown_reason`` checks
# them. The values are the words `crr doctor` prints (#179).
NO_STATE_FILE = "no state file"
PID_NOT_MATCHED = "state file pid not matched"
FIELD_UNREADABLE = "bridgeSessionId unreadable"
UNKNOWN_REASONS = (NO_STATE_FILE, PID_NOT_MATCHED, FIELD_UNREADABLE)


def unknown_reason(
    state_found: bool, bridge_session_id: str | None, *,
    pid_matched: bool, field_present: bool,
) -> str | None:
    """Why ``reachability`` says ``unknown`` for these facts; None when it
    gives a real answer.

    ``state_found`` False is the case ``reachability`` is never asked about:
    Claude Code wrote no state file naming this session id, so there is no
    pid to match and no field to read. The other two follow its order. A
    state file whose pid is not this session's claude is not believed, so
    its fields are never reached; only a matched file can have an unreadable
    ``bridgeSessionId`` (absent, a shape this build cannot read, or ``""``).
    """
    if not state_found:
        return NO_STATE_FILE
    if not pid_matched:
        return PID_NOT_MATCHED
    if reachability(bridge_session_id, pid_matched=True,
                    field_present=field_present) == UNKNOWN:
        return FIELD_UNREADABLE
    return None


# `crr doctor`'s label for the check below.
COVERAGE_LABEL = "autokick coverage"


def coverage_check(
    live: int, unknown: Mapping[str, int], *,
    warn_fraction: float = DEFAULTS["remote_control_unknown_warn_fraction"],
) -> tuple[bool | None, str]:
    """How many live sessions autokick cannot see, as ``(ok, detail)`` for
    doctor's renderer (#179).

    ``live``: sessions the watchdog would look at. ``unknown``: how many of
    them read ``unknown``, by reason (the constants above). ``unknown`` is
    the one reading autokick never acts on, so a host where most sessions
    read it has a watchdog that restarts nothing, and nothing else says so:
    the count of past drops goes on printing as ``[ok]``.

    False when more than ``warn_fraction`` of the live sessions read
    unknown. Fewer than that are still reported, with the reasons, under an
    ``[ok]``: one session with no state file yet is ordinary.
    ``warn_fraction`` is the injected prior
    ``remote_control_unknown_warn_fraction`` (the caller reads it from
    config); its default is ``config.DEFAULTS``' own, so the two cannot
    drift.
    """
    if live <= 0:
        return True, "no live sessions"
    blind = sum(n for n in unknown.values() if n > 0)
    if not blind:
        return True, f"all {live} live session(s) have a readable Remote Control state"
    why = ", ".join(f"{unknown[r]} {r}" for r in UNKNOWN_REASONS if unknown.get(r, 0) > 0)
    detail = (f"{blind} of {live} live session(s) read Remote Control unknown "
              f"({why}); autokick never acts on unknown")
    if blind > live * warn_fraction:
        if blind >= live:
            return False, detail + ", so it is blind to every live session"
        if blind * 2 > live:   # "most" is the word's meaning, not the prior
            return False, detail + ", so it is blind to most live sessions"
        # Only a share set below one half gets here.
        return False, detail + (", which is over the share set in "
                                f"remote_control_unknown_warn_fraction ({warn_fraction:g})")
    return True, detail


def may_kick(status: str | None) -> tuple[bool, str]:
    """Does this session's reported activity permit restarting it?

    ``(True, "")`` when it does; ``(False, <human reason>)`` when it does
    not. Kicking destroys whatever turn is in flight, so the two working
    states are hard blocks:

    - ``busy``    — claude is generating. This is where work dies.
    - ``shell``   — a command is running under it.
    - ``idle``    — a completed turn, nothing in flight. Safe.
    - ``waiting`` — blocked on the USER (a permission prompt, or a question).
      Safe, and the important one: such a session never reaches a clean
      assistant-end turn boundary, so a boundary-only guard would refuse it
      forever — leaving it stuck on a question its owner cannot answer,
      because the phone is disconnected.

    What a kick actually costs, stated honestly (adversarial review
    2026-08-10 — an earlier version of this docstring claimed "at most one
    pending tool call", which understated it). ``ops.kick`` calls
    ``os.killpg(pgid, SIGTERM)`` on claude's whole PROCESS GROUP, so
    anything still running in that group dies with it: backgrounded bash
    jobs, a dev server started from the session, in-flight subagents whose
    parent surfaced the prompt. Neither guard can see any of that —
    ``status`` describes what claude itself is doing, and the transcript
    boundary describes the conversation, not the process tree. The
    conversation always resumes intact via ``--resume``; the group's
    background work does not.

    That is a real cost, accepted deliberately: the alternative is a
    session that stays unreachable forever. It is bounded by the cooldown
    and attempt cap, and switchable off per session or globally.

    Anything unrecognised — including ``None`` and a status a future Claude
    Code invents — is refused. An unreadable signal is not a licence to
    signal a live process.
    """
    if status in _KICKABLE:
        return True, ""
    if status in _BUSY:
        return False, f"session is {status} — work in flight"
    return False, f"unknown activity status {status!r} — refusing to kick"
