"""Deliberate ends reported by Claude Code's ``SessionEnd`` hook (#170).

#167 made an ``/exit`` a deliberate close by reading Claude Code's command
history. Ctrl+D, a double Ctrl+C and anything else that ends a session
without a typed command leave no row there. Claude Code's documented
``SessionEnd`` hook says why a session ended, so when the owner installs
crr's hook (``crr hooks --install``, never done for them), ``crr hook
session-end`` records the ends the person chose, and the watchdog reads them
through the same ``ExitLog`` port and the same ``reviver.ended_by_exit`` rule
as an ``/exit``.

What the hook receives, from https://code.claude.com/docs/en/hooks.md
(read 2027-01-01), is one JSON object on stdin::

    {"session_id": "...", "transcript_path": "...", "cwd": "...",
     "hook_event_name": "SessionEnd", "reason": "other"}

``reason`` is one of ``REASONS``. The documentation does not say which of
them a closed window, a SIGHUP or a SIGTERM produces, or whether the hook
runs at all then, so nothing here assumes it: only ``prompt_input_exit``
("User exited while prompt input was visible") counts as the person's own
choice. ``clear`` and ``resume`` leave the claude process running on another
conversation, ``logout`` is a decision about the account, and ``other``
cannot be told from a kill or a crash. Those record nothing, and a session
that ends that way still revives.

A record is ``<state_dir>/session_ends/<session id>.json`` (contract:
``contracts.SESSION_END_STORE_VERSION``). One small file per conversation
rather than one shared file, because several sessions can end in the same
instant and a hook has no time to wait for a lock.

Pure core file I/O, like ``journal.py`` and ``flags.py`` (core owns the
state-dir filesystem). Claude Code's own settings file is never touched
from here: that is ``crr.adapters.claude_settings``.
"""

from __future__ import annotations

import json
import math
import os
import re
from pathlib import Path
from typing import Any, Callable, Collection, Iterable, Mapping, NamedTuple

from crr.core import contracts
from crr.core.flags import RELAUNCH, FlagStore
from crr.core.journal import read_json_file, write_json_atomic
from crr.core.ports import ExitLog

HOOK_EVENT = "SessionEnd"

# Every reason the hooks reference lists for SessionEnd. The last one was
# removed in Claude Code v2.1.234 and is kept so an older Claude Code's
# input is recognised (and ignored) rather than refused.
REASONS = (
    "clear",                        # /clear: the process carries on
    "resume",                       # interactive /resume: the process carries on
    "logout",                       # the user logged out
    "prompt_input_exit",            # the user exited while prompt input was visible
    "other",                        # anything else
    "bypass_permissions_disabled",
)

# The reasons that mean the person chose to end the conversation. A product
# decision, made conservatively: an end crr cannot tell from a crash revives.
DELIBERATE_REASONS = frozenset({"prompt_input_exit"})

# Claude Code's input is a few hundred bytes. Anything near this is not it.
MAX_INPUT_BYTES = 1 << 20

DIRNAME = "session_ends"
LOG_FILENAME = "session_end_hook.log"

RECORDED = "recorded"   # a deliberate end, now on disk
IGNORED = "ignored"     # a valid event that is not a deliberate end
REFUSED = "refused"     # input crr will not act on, or a record it could not write

# An unknown reason is worth naming in the log (it is how a reason Claude
# Code adds later gets noticed), but only when it looks like one.
_REASON_SHAPE = re.compile(r"[a-z][a-z0-9_]{0,39}")
_UNPRINTABLE = re.compile(r"[\x00-\x1f\x7f]")
_LOG_DETAIL_MAX = 200


class HookRefusal(ValueError):
    """Hook input crr will not act on. The message names the problem and
    never repeats the input."""


class HookEvent(NamedTuple):
    session_id: str
    reason: str


class Outcome(NamedTuple):
    kind: str                 # RECORDED, IGNORED or REFUSED
    session_id: str | None    # None when the input was refused
    reason: str | None
    detail: str


def parse_hook_input(raw: bytes | str) -> HookEvent:
    """The event in Claude Code's SessionEnd input, or ``HookRefusal``.

    Strict on the three fields crr uses and silent on the rest, so a field
    Claude Code adds later changes nothing.
    """
    if len(raw) > MAX_INPUT_BYTES:
        raise HookRefusal("input is too large")
    if isinstance(raw, bytes):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise HookRefusal("input is not UTF-8") from None
    if not raw.strip():
        raise HookRefusal("input is empty")
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError):
        raise HookRefusal("input is not JSON") from None
    if not isinstance(payload, dict):
        raise HookRefusal("input is not an object")
    if payload.get("hook_event_name") != HOOK_EVENT:
        raise HookRefusal("not a SessionEnd event")
    session_id = payload.get("session_id")
    if not contracts.valid_session_id(session_id):
        raise HookRefusal("session id is missing or not a session id")
    reason = payload.get("reason")
    if not isinstance(reason, str) or reason not in REASONS:
        named = f" {reason!r}" if isinstance(reason, str) and _REASON_SHAPE.fullmatch(reason) else ""
        raise HookRefusal(f"unknown reason{named}")
    return HookEvent(session_id, reason)


def restarting_sids(entries: Iterable[Mapping[str, Any]], flags: FlagStore) -> set[str]:
    """Conversations crr itself is restarting: a Kick is armed on their shell.

    Kick stops claude and resumes the same conversation. Claude Code's
    documentation does not say which reason that stop reports, so the hook
    is told which ends are crr's own and records none of them.
    """
    sids: set[str] = set()
    for entry in entries:
        claude = entry.get("claude")
        if not claude:
            continue
        armed = flags.read(entry["pid"])
        if armed is not None and armed[0] == RELAUNCH:
            sids.add(claude["session_id"])
    return sids


def handle(raw: bytes | str, store: "SessionEndStore", *, now: float,
           restarting: Callable[[], Collection[str]] | None = None) -> Outcome:
    """Act on one SessionEnd hook input. Never raises.

    ``now`` is epoch seconds on this host's clock, the same clock the
    transcript's timestamps and the journal's ``updated`` come from, which is
    what ``reviver.ended_by_exit`` compares it with.

    ``restarting`` answers "which conversations is crr itself restarting"
    (``restarting_sids``). It is asked only for an end that would otherwise
    be recorded, and if it cannot answer, nothing is recorded: crr does not
    close a conversation on an unknown.
    """
    try:
        event = parse_hook_input(raw)
    except HookRefusal as exc:
        return Outcome(REFUSED, None, None, str(exc))
    except Exception as exc:       # a hook must not break the session it ends
        return Outcome(REFUSED, None, None, f"input could not be read: {type(exc).__name__}")
    if event.reason not in DELIBERATE_REASONS:
        return Outcome(IGNORED, event.session_id, event.reason, "not a deliberate end")
    if restarting is not None:
        try:
            kicked = event.session_id in restarting()
        except Exception:
            return Outcome(REFUSED, event.session_id, event.reason,
                           "crr's journal could not be read")
        if kicked:
            return Outcome(IGNORED, event.session_id, event.reason, "crr kick in progress")
    try:
        store.record(event.session_id, event.reason, now)
    except Exception as exc:
        return Outcome(REFUSED, event.session_id, event.reason,
                       f"the record could not be written: {type(exc).__name__}")
    return Outcome(RECORDED, event.session_id, event.reason, "")


class SessionEndStore:
    """crr's own record of deliberate ends. Also an ``ExitLog``."""

    def __init__(self, state_dir: Path) -> None:
        self._dir = Path(state_dir) / DIRNAME

    def record(self, session_id: str, reason: str, ended_at: float) -> None:
        """Store one deliberate end, replacing any earlier one for the same
        conversation. ``ValueError`` for anything ``last_exits`` would not
        read back; ``OSError`` if it cannot be written."""
        if reason not in DELIBERATE_REASONS:
            raise ValueError(f"{reason!r} is not a deliberate end")
        record = {
            "v": contracts.SESSION_END_STORE_VERSION,
            "session_id": session_id,
            "reason": reason,
            "ended_at": ended_at,
        }
        contracts.validate_session_end_record(record)
        write_json_atomic(self._dir / f"{session_id}.json", record)

    def _read(self, path: Path) -> tuple[str, float] | None:
        """``(session id, ended_at)`` from a record this build would act on,
        else None. Never raises."""
        try:
            record = read_json_file(path)
            contracts.validate_session_end_record(record)
            if record["session_id"] != path.name[:-len(".json")]:
                return None
            if record["reason"] not in DELIBERATE_REASONS:
                return None
            return record["session_id"], float(record["ended_at"])
        except Exception:
            return None

    def _files(self) -> list[tuple[Path, str]]:
        """Regular files in the store, each with the session id its name
        carries. Never follows a link, and never raises."""
        found: list[tuple[Path, str]] = []
        try:
            with os.scandir(self._dir) as it:
                for item in it:
                    name = item.name
                    temp = name.startswith(".") and name.endswith(".json.tmp")
                    stem = name[1:-len(".json.tmp")] if temp else name[:-len(".json")]
                    if not (temp or name.endswith(".json")):
                        continue
                    if not contracts.valid_session_id(stem):
                        continue
                    if item.is_file(follow_symlinks=False):
                        found.append((Path(item.path), "" if temp else stem))
        except OSError:
            return []
        return found

    def last_exits(self) -> dict[str, float]:
        """Session id -> epoch seconds of its recorded deliberate end. A
        missing store, or a file this build cannot read, claims nothing."""
        exits: dict[str, float] = {}
        for path, sid in self._files():
            got = self._read(path) if sid else None
            if got is not None:
                exits[got[0]] = got[1]
        return exits

    def prune(self, now: float, keep_days: int) -> int:
        """Delete records older than ``keep_days``; returns how many.

        A file that cannot be read (and a temp file a killed hook left) is
        judged by its mtime, so junk ages out too. Only files named like a
        record are ever touched.
        """
        cutoff = now - keep_days * 86400.0
        removed = 0
        for path, sid in self._files():
            got = self._read(path) if sid else None
            try:
                stamp = got[1] if got is not None else path.stat().st_mtime
                if not math.isfinite(stamp) or stamp >= cutoff:
                    continue
                path.unlink()
                removed += 1
            except OSError:
                continue
        return removed


class CombinedExitLog:
    """Several ``ExitLog`` sources as one: the newest end of each
    conversation, whichever source saw it. A source that raises is skipped,
    since the port's promise is no claim rather than an error."""

    def __init__(self, *sources: ExitLog) -> None:
        self.sources = tuple(sources)

    def last_exits(self) -> dict[str, float]:
        exits: dict[str, float] = {}
        for source in self.sources:
            try:
                found = source.last_exits()
            except Exception:
                continue
            for sid, stamp in found.items():
                exits[sid] = max(exits.get(sid, stamp), stamp)
        return exits


def log(state_dir: Path, outcome: Outcome, now_iso: str, *, max_bytes: int) -> None:
    """Append one line about ``outcome`` to the hook's log. Never raises.

    Claude Code shows the stderr of a hook that exits 0 only with its debug
    logging on, so this file is where a refusal can be found afterwards, and
    where the owner can see which reason Claude Code gave for an end. Once
    the file passes ``max_bytes`` it is cut back to the newest half; 0 keeps
    no log.
    """
    if max_bytes <= 0:
        return
    line = f"{now_iso} {outcome.kind}"
    if outcome.reason:
        line += f" reason={outcome.reason}"
    if outcome.session_id:
        line += f" sid={outcome.session_id}"
    if outcome.detail:
        line += f" ({_UNPRINTABLE.sub('?', outcome.detail)[:_LOG_DETAIL_MAX]})"
    append_capped(Path(state_dir) / LOG_FILENAME, line, max_bytes=max_bytes)


def append_capped(path: Path, line: str, *, max_bytes: int) -> None:
    """Append ``line`` to the log at ``path``, and once the file passes
    ``max_bytes`` cut it back to its newest half. Never raises; ``max_bytes``
    of 0 or less writes nothing. Shared by crr's hook commands, which must
    not fail and have nowhere else to say what they did."""
    if max_bytes <= 0:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        if path.stat().st_size <= max_bytes:
            return
        data = path.read_bytes()[-(max_bytes // 2):]
        cut = data.find(b"\n")
        tmp = path.with_name(f".{path.name}.tmp")
        tmp.write_bytes(data[cut + 1:] if cut >= 0 else b"")
        os.replace(tmp, path)
    except OSError:
        pass
