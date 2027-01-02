"""Sessions waiting on the person ("needs you"), from Claude Code's
``Notification`` hook.

Without this the owner learns that a session is stuck at a permission prompt
only by opening the dashboard and reading each card. Claude Code has a
documented ``Notification`` hook event that fires when it wants the person's
attention, so when the owner installs crr's hook (``crr hooks --install``,
never done for them), ``crr hook notification`` records the waits among
those events, the dashboard shows them on the session's card, and
``crr notify`` can pass them on to a phone.

What the hook receives, from https://code.claude.com/docs/en/hooks.md (read
2027-01-02 through a condensing fetch, so the wording below is approximate
and every field is checked, not trusted), is one JSON object on stdin::

    {"session_id": "...", "transcript_path": "...", "cwd": "...",
     "hook_event_name": "Notification", "message": "...",
     "title": "...", "notification_type": "permission_prompt"}

``KIND_OF_TYPE`` maps the documented types that mean "waiting on you" to one
of three kinds. Every other type, documented or not yet invented, records
nothing: crr does not guess that an unknown notification is a wait.

Three things this cannot see, by Claude Code's design:

- a session stopped at the folder TRUST dialog. Hooks are held back until
  that dialog is accepted, so no hook runs and no record is written;
- that a prompt was answered. No hook reports it, so a record stops counting
  by rule (``verdict``): the session's transcript was written to after it,
  it grew too old, or the session is no longer running;
- anything at all where the hook is not installed. The sessions payload
  says whether it is (``attention_hook_installed``), so an empty card is
  never shown as "nothing is waiting" on a machine that could not tell.

crr only ever READS this event. It installs no ``PermissionRequest`` hook and
never answers a prompt on its own.

A record is ``<state_dir>/attention/<session id>.json`` (contract:
``contracts.ATTENTION_STORE_VERSION``), mode 0600 because the message can
quote a command. One small file per conversation, as ``session_end`` does
and for the same reason: hooks of several sessions run at once and none may
wait for a lock.

Pure core file I/O, like ``journal.py`` and ``session_end.py`` (core owns
the state-dir filesystem). Sending a notification is not done here: that is
``crr.core.notify`` (what to send) behind the ``Notifier`` port.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, NamedTuple

from crr.core import contracts
from crr.core.journal import read_json_file, write_json_atomic
from crr.core.session_end import append_capped

HOOK_EVENT = "Notification"

PERMISSION = "permission"
IDLE = "idle"
QUESTION = "question"
KINDS = (PERMISSION, IDLE, QUESTION)           # contracts.ATTENTION_KINDS

# Claude Code's `notification_type` -> crr's kind, for the types that mean
# the session is waiting on the person. CLOSED: a type not listed here is
# not a wait, whatever it is called.
KIND_OF_TYPE = {
    "permission_prompt": PERMISSION,       # a permission prompt has gone unanswered
    "idle_prompt": IDLE,                   # Claude finished; nothing typed since
    "elicitation_dialog": QUESTION,
    "elicitation_url_dialog": QUESTION,
    "agent_needs_input": QUESTION,
}

# Claude Code's input is a few hundred bytes. Anything near this is not it.
MAX_INPUT_BYTES = 1 << 20
# The longest message kept, in characters: enough for "Claude needs your
# permission to use <tool>" with room to spare, short enough for a card.
MESSAGE_MAX_CHARS = contracts.ATTENTION_MESSAGE_MAX
# The longest folder name passed on to a notification (`--include-details`).
FOLDER_MAX_CHARS = 80

DIRNAME = "attention"
LOG_FILENAME = "notification_hook.log"
_FILE_MODE = 0o600

RECORDED = "recorded"   # a wait, now on disk
IGNORED = "ignored"     # a valid event that is not a wait
REFUSED = "refused"     # input crr will not act on, or a record it could not write

# Verdicts on a record (``verdict``).
WAITING = "waiting"                         # counts
WAITING_UNVERIFIED = "waiting-unverified"   # counts; the transcript time could not be read
ANSWERED = "answered"                       # the transcript moved on after it
EXPIRED = "expired"                         # older than attention_max_age_hours
NOT_LIVE = "not-live"                       # the session is not running
LIVE_UNKNOWN = "live-unknown"               # could not tell whether it is running

# An unknown type is worth naming in the log (it is how a type Claude Code
# adds later gets noticed), but only when it looks like one.
_TYPE_SHAPE = re.compile(r"[a-z][a-z0-9_]{0,39}")
_SPACES = re.compile(r" {2,}")
_LOG_DETAIL_MAX = 200


class HookRefusal(ValueError):
    """Hook input crr will not act on. The message names the problem and
    never repeats the input."""


class HookEvent(NamedTuple):
    session_id: str
    kind: str | None            # None: a notification that is not a wait
    notification_type: str      # Claude Code's word, "" unless it looks like one
    message: str                # cleaned and capped; "" when there was none
    folder: str                 # base name of the session's cwd; "" when unknown


class Record(NamedTuple):
    session_id: str
    kind: str
    message: str
    at: float                   # epoch seconds, this host's clock


class Outcome(NamedTuple):
    kind: str                   # RECORDED, IGNORED or REFUSED
    event: HookEvent | None     # None when the input was refused or not written
    detail: str


def clean_line(text: Any, max_chars: int) -> str:
    """``text`` as one printable line of at most ``max_chars`` characters.

    Whatever wrote it is not trusted: every kind of whitespace becomes one
    space, and everything else that is not printable (C0/C1 controls, ESC,
    bidi overrides, lone surrogates) is dropped, so nothing in it can move a
    cursor, start a new line in a log, or reorder the text around it.
    Anything that is not a string is "".
    """
    if not isinstance(text, str):
        return ""
    out = []
    for ch in text[: max_chars * 8 + 64]:        # bound the work on a huge input
        if ch.isprintable():
            out.append(ch)
        elif ch.isspace():
            out.append(" ")
    return _SPACES.sub(" ", "".join(out)).strip()[:max_chars].rstrip()


def _folder(cwd: Any) -> str:
    if not isinstance(cwd, str):
        return ""
    name = cwd.replace("\\", "/").rstrip("/").rpartition("/")[2]
    return clean_line(name, FOLDER_MAX_CHARS)


def parse_hook_input(raw: bytes | str) -> HookEvent:
    """The event in Claude Code's Notification input, or ``HookRefusal``.

    Strict on the event name and the session id (which becomes a file name),
    lenient on the rest: a message that is not text is no message, and a
    type crr does not know is an event that is not a wait.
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
        raise HookRefusal("not a Notification event")
    session_id = payload.get("session_id")
    if not contracts.valid_session_id(session_id):
        raise HookRefusal("session id is missing or not a session id")
    given = payload.get("notification_type")
    named = given if isinstance(given, str) and _TYPE_SHAPE.fullmatch(given) else ""
    return HookEvent(
        session_id=session_id,
        kind=KIND_OF_TYPE.get(named),
        notification_type=named,
        message=clean_line(payload.get("message"), MESSAGE_MAX_CHARS),
        folder=_folder(payload.get("cwd")),
    )


def handle(raw: bytes | str, store: "AttentionStore", *, now: float) -> Outcome:
    """Act on one Notification hook input. Never raises.

    ``now`` is epoch seconds on this host's clock, the clock the transcript's
    modification time comes from, which is what ``verdict`` compares it with.
    """
    try:
        event = parse_hook_input(raw)
    except HookRefusal as exc:
        return Outcome(REFUSED, None, str(exc))
    except Exception as exc:       # a hook must not break the session it runs in
        return Outcome(REFUSED, None, f"input could not be read: {type(exc).__name__}")
    if event.kind is None:
        return Outcome(IGNORED, event, "not a wait")
    try:
        store.record(event.session_id, event.kind, event.message, now)
    except Exception as exc:
        return Outcome(REFUSED, None, f"the record could not be written: {type(exc).__name__}")
    return Outcome(RECORDED, event, "")


class AttentionStore:
    """crr's record of which sessions last said they were waiting."""

    def __init__(self, state_dir: Path) -> None:
        self._dir = Path(state_dir) / DIRNAME

    def record(self, session_id: str, kind: str, message: str, at: float) -> None:
        """Store one wait, replacing any earlier one for the same
        conversation. ``ValueError`` for anything ``read_all`` would not read
        back; ``OSError`` if it cannot be written."""
        record = {
            "v": contracts.ATTENTION_STORE_VERSION,
            "session_id": session_id,
            "kind": kind,
            "message": message,
            "at": at,
        }
        contracts.validate_attention_record(record)
        write_json_atomic(self._dir / f"{session_id}.json", record, mode=_FILE_MODE)

    def _read(self, path: Path) -> Record | None:
        """The record in ``path`` if this build would act on it, else None.
        Never raises."""
        try:
            raw = read_json_file(path)
            contracts.validate_attention_record(raw)
            if raw["session_id"] != path.name[:-len(".json")]:
                return None
            return Record(raw["session_id"], raw["kind"], raw["message"], float(raw["at"]))
        except Exception:
            return None

    def _files(self) -> list[tuple[Path, str]]:
        """Regular files in the store named like a record or like the temp
        file of one, each with the session id its name carries ("" for a
        temp file). Never follows a link, and never raises."""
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

    def has_files(self) -> bool:
        """Whether there is anything here a sweep could act on. One directory
        read, so the watchdog can skip its sweep, and the tmux and journal
        questions the sweep asks, on the common pass where nothing waits."""
        return bool(self._files())

    def read_all(self) -> dict[str, Record]:
        """Session id -> its record. A missing store, or a file this build
        cannot read, claims nothing."""
        records: dict[str, Record] = {}
        for path, sid in self._files():
            got = self._read(path) if sid else None
            if got is not None:
                records[got.session_id] = got
        return records

    def sweep(self, stale: Callable[[Record], bool], *, now: float,
              junk_age_seconds: float) -> int:
        """Delete every record ``stale`` says has stopped counting; returns
        how many files went.

        A file that cannot be read (and a temp file a killed hook left) has
        no record to judge, so it goes once its own modification time is
        ``junk_age_seconds`` old. Only files named like a record are ever
        touched, and if ``stale`` raises, that record stays.
        """
        removed = 0
        for path, sid in self._files():
            got = self._read(path) if sid else None
            try:
                if got is not None:
                    if not stale(got):
                        continue
                elif now - path.stat().st_mtime < junk_age_seconds:
                    continue
                path.unlink()
                removed += 1
            except Exception:
                continue
        return removed


def verdict(record: Record, *, now: float, live: bool | None,
            transcript_mtime: float | None, clear_margin_seconds: float,
            max_age_hours: float, restarted_at: float | None = None) -> str:
    """Does ``record`` still mean its session is waiting? One of the verdict
    constants above. Pure.

    Nothing tells crr that a prompt was answered, so a record stops counting
    when ANY of these holds, checked in this order:

    - it is older than ``max_age_hours`` (``EXPIRED``);
    - the session's transcript was modified later than the record plus
      ``clear_margin_seconds`` (``ANSWERED``): answering produces a new line
      in the transcript, and so does the next prompt after an idle wait;
    - the session is not running, or crr started its process again after
      the record was written (``restarted_at``, epoch seconds): the prompt
      went with the process that showed it (``NOT_LIVE``).

    Unknowns are kept apart. ``transcript_mtime`` None is "could not read
    the transcript's time": that is not an answer, so the record still
    counts (``WAITING_UNVERIFIED``). ``live`` None is "could not tell
    whether it runs": the record is neither shown nor removed
    (``LIVE_UNKNOWN``).
    """
    if now - record.at > max_age_hours * 3600.0:
        return EXPIRED
    if transcript_mtime is not None and transcript_mtime > record.at + clear_margin_seconds:
        return ANSWERED
    if live is False or (restarted_at is not None and restarted_at > record.at):
        return NOT_LIVE
    if live is None:
        return LIVE_UNKNOWN
    return WAITING if transcript_mtime is not None else WAITING_UNVERIFIED


def counts(verdict_: str) -> bool:
    """Should a card show this record?"""
    return verdict_ in (WAITING, WAITING_UNVERIFIED)


def stale(verdict_: str) -> bool:
    """May the periodic sweep delete this record's file? Only on a verdict
    that is certain: an unknown keeps the file."""
    return verdict_ in (ANSWERED, EXPIRED, NOT_LIVE)


def card_view(record: Record) -> dict[str, Any]:
    """A card's ``attention`` (sessions contract v24)."""
    return {
        "kind": record.kind,
        "message": record.message,
        "since": datetime.fromtimestamp(record.at, timezone.utc).isoformat(timespec="seconds"),
    }


def log(state_dir: Path, outcome: Outcome, now_iso: str, *, notify: str,
        max_bytes: int) -> None:
    """Append one line about ``outcome`` to the hook's log. Never raises.

    The line names the notification type (only when it looks like one), the
    kind, the session id, and ``notify``: what became of the phone
    notification, as one word the caller chose. It never carries the
    message, the folder, or anything about where notifications go. Once the
    file passes ``max_bytes`` it is cut back to the newest half; 0 keeps no
    log.
    """
    line = f"{now_iso} {outcome.kind}"
    event = outcome.event
    if event is not None:
        if event.notification_type:
            line += f" type={event.notification_type}"
        if event.kind:
            line += f" kind={event.kind}"
        line += f" sid={event.session_id}"
    if notify:
        line += f" notify={clean_line(notify, 60)}"
    if outcome.detail:
        line += f" ({clean_line(outcome.detail, _LOG_DETAIL_MAX)})"
    append_capped(Path(state_dir) / LOG_FILENAME, line, max_bytes=max_bytes)
