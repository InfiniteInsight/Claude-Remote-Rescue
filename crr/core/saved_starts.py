"""Saved starts — a folder and an optional first prompt, kept under a name.

The New session picker starts claude in a folder, optionally with a first
prompt. A saved start is that same choice stored on the host, so it can be
started again with one tap (or ``crr starts run``), and so it can be given
ONE time at which the watchdog starts it with nobody there.

``<state_dir>/saved_starts.json`` is ``{"v": 1, "starts": [entry, ...]}`` in
the order they were saved. A crr-owned store built like ``pins.py``: written
atomically, stamped with ``contracts.SAVED_STARTS_STORE_VERSION``, and read
whole or not at all. A file that exists but cannot be understood is
"degraded": it reads as no saved starts, the listing says so, nothing runs
from it and nothing here will write over it. The file holds prompts, so it
is created readable by its owner only.

Nothing here starts anything. A start is always ``new_session.start``, with
the stored folder and prompt handed to it as if they had just been typed: so
every rule the picker enforces (the path checks, the prompt checks, the
session limit) is applied again at run time by the same code, and the
session is journaled with the same ``origin``. This module decides WHETHER
and WHEN, and keeps the record.

The scheduled start is the part that acts unattended, and two rules carry it:

- **At most once.** ``claim_due`` writes "an attempt is being made" into the
  entry and removes its ``run_at`` BEFORE it returns the entry to be
  started. Whatever happens after that (the start is refused, crr is
  killed, the machine loses power) there is no ``run_at`` left to act on, so
  no later pass can start it a second time. If the outcome is never
  recorded the entry says exactly that (``last_run.ok`` is None), which is
  neither a success nor a failure.
- **Never late, never on a guess.** A start found more than the grace
  period after its time is marked missed and not run: a prompt meant for
  05:30 is not wanted at noon. A start that is due while something says
  "not now" (``hold_reason``) stays pending, with the reason, until that
  clears or the grace runs out.

One time only. There is no recurrence: nothing here re-arms a ``run_at``.

Login rules (``login`` is the caller's answer to "is this a logged-in
dashboard request, or the owner at the host's command line?"): saving or
running an entry WITH a prompt needs it, scheduling always needs it, and an
entry with no prompt can be saved and run without it, like the picker's
plain start. Prompt text is listed only for such a caller.

Pure core file I/O, consistent with pins.py and exclusions.py (core owns
the state-dir filesystem). Instants are ISO-8601 strings in UTC; the clock
and the new entry's id are passed in.
"""

from __future__ import annotations

import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, NamedTuple

from crr.core import contracts
from crr.core.journal import read_json_file, write_json_atomic
from crr.core.new_session import (
    PathError,
    PromptError,
    clean_prompt,
    live_new_sessions,
    normalize_dir,
)
from crr.core.ports import DirectoryBrowser

FILENAME = "saved_starts.json"
# Owner only: the file holds first prompts.
_FILE_MODE = 0o600
# The shortest id prefix `find` accepts: short enough to type, long enough
# that it was meant as an id.
_MIN_ID_PREFIX = 4

# What `last_run.message` says while an attempt's outcome is not recorded.
# Written BEFORE the start, so it is also what remains if crr never gets to
# record one.
INTERRUPTED = ("scheduled start: crr began this start and stopped before it recorded "
               "the result. It is not tried again. Check the session list to see "
               "whether the session started")


def login_needed(what: str, hint: str = "") -> str:
    return (f"{what} needs the dashboard login: turn it on in Settings "
            f"(set a passphrase) and log in.{hint}")


LOGIN_SAVE = login_needed("saving a start with a prompt",
                          " You can still save it without a prompt.")
LOGIN_RUN = login_needed("running a saved start that has a prompt")
LOGIN_SCHEDULE = login_needed("scheduling a start")

_UNREADABLE = (f"saved starts: {FILENAME} in crr's state directory cannot be read, so "
               "it was left as it is and nothing in it will run. Repair or delete it "
               "on the host")
_NO_MATCH = "saved start: no saved start with that id or name"


class SavedStartError(ValueError):
    """Something a saved start cannot be made from, or a stored list this
    build will not use. ``str()`` is safe to show."""


# --- the name ---------------------------------------------------------------

# Characters a one-line label cannot hold: the C0/C1 controls (a new line, a
# tab, an escape sequence) and Unicode's own line and paragraph separators.
_LABEL_BREAKS = frozenset({"Cc", "Zl", "Zp"})


def clean_label(name: Any, *, max_chars: int | None) -> str:
    """``name`` as a saved start's name, returned unchanged, or
    ``SavedStartError``.

    It is shown on a button and typed at a command line, so: text, valid
    UTF-8, not empty, one line with no control characters, no leading or
    trailing whitespace (hard to see, and then the name cannot be typed),
    and at most ``max_chars`` characters (None = no limit, for a name that
    is already stored and may predate a lowered limit).
    """
    if not isinstance(name, str):
        raise SavedStartError("the name must be text")
    if not name.strip():
        raise SavedStartError("the name cannot be empty")
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        raise SavedStartError("the name is not valid text") from None
    if any(unicodedata.category(ch) in _LABEL_BREAKS for ch in name):
        raise SavedStartError("the name has a control character or a line break in it")
    if name != name.strip():
        raise SavedStartError("the name cannot begin or end with a space")
    if max_chars is not None and len(name) > max_chars:
        raise SavedStartError(
            f"the name is too long ({len(name)} characters; the limit is {max_chars})")
    return name


# --- instants ---------------------------------------------------------------

def _instant(stamp: str) -> datetime:
    when = contracts.utc_instant(stamp)
    if when is None:
        raise ValueError(f"not an ISO-8601 instant in UTC: {stamp!r}")
    return when


def utc_stamp(value: Any) -> str | None:
    """Any ISO-8601 date-and-time WITH an offset (``...+00:00``, ``...-05:00``,
    ``...Z``) as the stored form: the same instant in UTC, to the second.
    None for anything else. A time with no offset is refused, not guessed
    at: the host, the browser and the person may each be in a different
    time zone."""
    if not isinstance(value, str):
        return None
    try:
        when = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if when.tzinfo is None or when.utcoffset() is None:
        return None
    try:
        return when.astimezone(timezone.utc).replace(microsecond=0).isoformat()
    except (OverflowError, ValueError):
        return None


def _stamp(now: str) -> str:
    """The caller's clock reading in stored form (UTC, to the second)."""
    stamp = utc_stamp(now)
    if stamp is None:
        raise ValueError(f"not an ISO-8601 instant with an offset: {now!r}")
    return stamp


# --- the store --------------------------------------------------------------

def _stored(starts: Any) -> list[dict[str, Any]]:
    """The list as it must look ON DISK, or ``SavedStartError``: every entry
    the contracted shape, its folder in the clean absolute form ``save``
    writes, its name one a person could have saved, and no id twice.
    Anything else means the file was not written by this code, and is not
    guessed at: what it holds would be started unattended."""
    if not isinstance(starts, list):
        raise SavedStartError("saved starts must be a list")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in starts:
        try:
            contracts.validate_saved_start(entry)
            clean_label(entry["name"], max_chars=None)
            if normalize_dir(entry["cwd"]) != entry["cwd"]:
                raise SavedStartError("a folder is not in stored form")
        except (contracts.ContractError, PathError) as exc:
            raise SavedStartError(str(exc)) from None
        if entry["id"] in seen:
            raise SavedStartError("an id is stored twice")
        seen.add(entry["id"])
        out.append({**entry, "last_run": None if entry["last_run"] is None
                    else dict(entry["last_run"])})
    return out


class SavedStartStore:
    """Read/write the saved-starts file. Every read-modify-write is
    serialized by the caller (the watchdog and the dashboard are separate
    processes, so that is ``mutation_lock``, not a thread lock)."""

    def __init__(self, state_dir: Path) -> None:
        self._path = Path(state_dir) / FILENAME

    def _read_checked(self) -> tuple[list[dict[str, Any]], bool]:
        """``(starts, degraded)``. ``degraded`` is True only when the file
        EXISTS but could not be understood, never for a missing file."""
        if not self._path.exists():
            return [], False
        try:
            data = read_json_file(self._path)
        except (OSError, ValueError):
            return [], True
        if not isinstance(data, dict) or set(data) != {"v", "starts"}:
            return [], True
        version = data["v"]
        # No unstamped legacy shape exists, and a later version is not
        # half-read.
        if isinstance(version, bool) or not isinstance(version, int) \
                or not 1 <= version <= contracts.SAVED_STARTS_STORE_VERSION:
            return [], True
        try:
            return _stored(data["starts"]), False
        except SavedStartError:
            return [], True

    def read(self) -> list[dict[str, Any]]:
        """The saved starts in order, or ``[]`` (missing or degraded)."""
        return self._read_checked()[0]

    def is_degraded(self) -> bool:
        return self._read_checked()[1]

    def write(self, starts: Iterable[Mapping[str, Any]]) -> None:
        """Store ``starts`` atomically. Callers check for a degraded store
        first; this never reads."""
        write_json_atomic(
            self._path,
            {"v": contracts.SAVED_STARTS_STORE_VERSION, "starts": _stored(list(starts))},
            mode=_FILE_MODE)


def find(starts: Iterable[Mapping[str, Any]], ident: Any) -> dict[str, Any] | None:
    """The one entry ``ident`` names, or None: its full id, else its exact
    name (if exactly one entry has it), else the start of its id (at least
    four characters, and only if exactly one id begins that way). Never a
    best guess between two."""
    if not isinstance(ident, str) or not ident:
        return None
    starts = list(starts)
    for entry in starts:
        if entry["id"] == ident:
            return dict(entry)
    named = [entry for entry in starts if entry["name"] == ident]
    if named:
        return dict(named[0]) if len(named) == 1 else None
    if len(ident) >= _MIN_ID_PREFIX:
        begins = [entry for entry in starts
                  if entry["id"].lower().startswith(ident.lower())]
        if len(begins) == 1:
            return dict(begins[0])
    return None


class Result(NamedTuple):
    ok: bool
    message: str
    # Kept so the web reply is the action envelope; nothing here sets it.
    degraded: bool = False
    # The refusal is the login rule: the web layer answers 403, not 409.
    needs_login: bool = False
    # The entry this call made or touched.
    id: str | None = None


def _refused(message: str) -> Result:
    return Result(False, message)


def _folder_problem(browser: DirectoryBrowser, folder: str) -> str | None:
    is_dir = browser.is_dir(folder)
    if is_dir is False:
        return f"saved start: {folder} is not a directory"
    if is_dir is None:
        return f"saved start: cannot confirm {folder} is a directory"
    return None


# --- save / delete / schedule / unschedule ----------------------------------

def save(
    store: SavedStartStore,
    browser: DirectoryBrowser,
    *,
    new_id: Any,
    name: Any,
    cwd: Any,
    prompt: Any,
    now: str,
    cap: int,
    name_max_chars: int,
    prompt_max_bytes: int,
    login: bool,
) -> Result:
    """Save a new start (added last). Refused: a name ``clean_label``
    rejects or one already in use, a folder that is not (or cannot be
    confirmed to be) a directory, a prompt ``new_session.clean_prompt``
    rejects, a prompt without ``login``, ``cap`` starts saved already, or a
    store that cannot be read. A blank prompt is no prompt. An existing
    entry is never changed by this: there is no edit, so nobody can point a
    stored prompt at another folder.

    The caller holds ``mutation_lock``.
    """
    try:
        label = clean_label(name, max_chars=name_max_chars)
        folder = normalize_dir(cwd)
        first_prompt = clean_prompt(prompt, max_bytes=prompt_max_bytes)
    except (SavedStartError, PathError, PromptError) as exc:
        return _refused(f"saved start: {exc}")
    if first_prompt is not None and not login:
        return Result(False, LOGIN_SAVE, needs_login=True)
    if not contracts.valid_session_id(new_id):
        return _refused("saved start: invalid id")
    starts, degraded = store._read_checked()
    if degraded:
        return _refused(_UNREADABLE)
    if any(entry["id"] == new_id for entry in starts):
        return _refused("saved start: that id is already in use")
    if any(entry["name"] == label for entry in starts):
        return _refused(f'saved start: a saved start named "{label}" already exists')
    if len(starts) >= cap:
        return _refused(
            f"saved start: {len(starts)} starts are saved already and the limit is "
            f"{cap} (saved_starts_max). Delete one first")
    problem = _folder_problem(browser, folder)
    if problem is not None:
        return _refused(problem)
    store.write(starts + [{
        "id": new_id, "name": label, "cwd": folder, "prompt": first_prompt or "",
        "run_at": None, "waiting": None, "last_run": None, "created": _stamp(now),
    }])
    with_prompt = " with its prompt" if first_prompt is not None else ""
    return Result(True, f'saved "{label}": {folder}{with_prompt}', id=new_id)


def _locate(store: SavedStartStore, ident: Any
            ) -> tuple[list[dict[str, Any]], dict[str, Any] | None, Result | None]:
    """``(starts, entry, refusal)``: the stored list and the entry IN it that
    ``ident`` names, or the refusal."""
    starts, degraded = store._read_checked()
    if degraded:
        return [], None, _refused(_UNREADABLE)
    found = find(starts, ident)
    if found is None:
        return starts, None, _refused(_NO_MATCH)
    entry = next(e for e in starts if e["id"] == found["id"])
    return starts, entry, None


def delete(store: SavedStartStore, ident: Any) -> Result:
    """Remove one saved start, and with it any schedule it had. Whether its
    folder still exists is not asked. Needs no login: it takes away, it
    never starts anything."""
    starts, entry, refusal = _locate(store, ident)
    if entry is None:
        return refusal
    store.write([e for e in starts if e["id"] != entry["id"]])
    return Result(True, f'deleted "{entry["name"]}"', id=entry["id"])


def schedule(
    store: SavedStartStore,
    browser: DirectoryBrowser,
    ident: Any,
    *,
    run_at: Any,
    now: str,
    login: bool,
    prompt_max_bytes: int,
) -> Result:
    """Give one saved start the ONE time the watchdog will start it at.

    ``run_at`` is an ISO-8601 date and time with an offset (``utc_stamp``);
    it is stored in UTC and must be later than ``now``. Always needs
    ``login``: it arranges a start with nobody there. The folder and the
    prompt are checked again here, so a start that could not run is refused
    now and not at 05:30. A time already set is replaced.
    """
    if not login:
        return Result(False, LOGIN_SCHEDULE, needs_login=True)
    starts, entry, refusal = _locate(store, ident)
    if entry is None:
        return refusal
    when = utc_stamp(run_at)
    if when is None:
        return _refused(
            "saved start: the time must be a date and time with a UTC offset, "
            "like 2027-01-03T05:30:00+00:00")
    if _instant(when) <= _instant(now):
        return _refused(
            f"saved start: {when} has already passed (this host's clock reads "
            f"{_stamp(now)})")
    try:
        clean_prompt(entry["prompt"], max_bytes=prompt_max_bytes)
    except PromptError as exc:
        return _refused(f"saved start: {exc}")
    problem = _folder_problem(browser, entry["cwd"])
    if problem is not None:
        return _refused(problem)
    entry.update(run_at=when, waiting=None)
    store.write(starts)
    return Result(True, f'scheduled "{entry["name"]}" to start once at {when} (UTC)',
                  id=entry["id"])


def unschedule(store: SavedStartStore, ident: Any) -> Result:
    """Take the scheduled time off one saved start. One that had none is a
    success. Needs no login."""
    starts, entry, refusal = _locate(store, ident)
    if entry is None:
        return refusal
    if entry["run_at"] is None:
        return Result(True, f'"{entry["name"]}" was not scheduled', id=entry["id"])
    entry.update(run_at=None, waiting=None)
    store.write(starts)
    return Result(True, f'"{entry["name"]}" is no longer scheduled', id=entry["id"])


# --- running ----------------------------------------------------------------

def runnable(store: SavedStartStore, ident: Any, *, login: bool
             ) -> tuple[dict[str, Any] | None, Result | None]:
    """``(entry, None)`` for the saved start a tap may run now, else
    ``(None, refusal)``. An entry with a prompt needs ``login``. The caller
    starts it with ``new_session.start`` (which applies the folder, prompt
    and limit rules again) and then calls ``record_run``."""
    _starts, entry, refusal = _locate(store, ident)
    if entry is None:
        return None, refusal
    if entry["prompt"] and not login:
        return None, Result(False, LOGIN_RUN, needs_login=True, id=entry["id"])
    return dict(entry), None


def _run(at: str, ok: bool | None, message: str, *, scheduled: bool,
         missed: bool = False) -> dict[str, Any]:
    return {"at": at, "ok": ok, "message": message, "scheduled": scheduled,
            "missed": missed}


def record_run(store: SavedStartStore, start_id: str, *, at: str, ok: bool | None,
               message: str, scheduled: bool) -> bool:
    """Write how a run ended into its entry. False, and nothing written,
    when the entry has been deleted meanwhile or the store cannot be read.
    The schedule is not touched. The caller holds ``mutation_lock``."""
    starts, degraded = store._read_checked()
    if degraded:
        return False
    for entry in starts:
        if entry["id"] == start_id:
            entry["last_run"] = _run(_stamp(at), ok, str(message), scheduled=scheduled)
            store.write(starts)
            return True
    return False


def hold_reason(
    entry: Mapping[str, Any],
    *,
    enabled: bool,
    blocked: str | None,
    live: set[str] | None,
    journal_entries: Iterable[Mapping[str, Any]],
    max_live: int,
    browser: DirectoryBrowser,
) -> str | None:
    """Why a due scheduled start must wait ("not now"), or None to go.

    These are the answers that can change by themselves, so the start stays
    pending on them: New session switched off (``enabled``), whatever is
    stopping the watchdog's own revival pass (``blocked``: no tmux, an
    expired Claude login...), tmux not saying what is running (``live`` is
    None: never act on "can't tell"), the session limit reached, and a
    folder that cannot be checked. A folder that is confirmed gone, or a
    prompt the rules no longer allow, is NOT one of them: the start is
    attempted, ``new_session.start`` refuses it, and that is its outcome.
    """
    if not enabled:
        return "new sessions are switched off (new_session = false)"
    if blocked:
        return blocked
    if live is None:
        return "tmux is not saying which sessions are running"
    if max_live > 0:
        running = live_new_sessions(journal_entries, live)
        if running >= max_live:
            return (f"{running} sessions started from here are already running and "
                    f"the limit is {max_live} (new_session_max_live)")
    if browser.is_dir(entry["cwd"]) is None:
        return f"cannot confirm {entry['cwd']} is a directory"
    return None


def due(starts: Iterable[Mapping[str, Any]], *, now: str) -> list[dict[str, Any]]:
    """The entries whose scheduled time has come (on time or late). A read
    for the watchdog to decide whether there is anything to do at all; what
    happens to each is ``claim_due``'s."""
    moment = _instant(_stamp(now))
    return [dict(entry) for entry in starts
            if entry["run_at"] is not None and _instant(entry["run_at"]) <= moment]


def _missed(entry: Mapping[str, Any], grace_minutes: int) -> str:
    why = entry["waiting"] or ("crr's watchdog did not run in that time: was the "
                               "machine off or asleep?")
    return (f"scheduled start missed: it was due at {entry['run_at']} (UTC) and was "
            f"not started within the {grace_minutes} minutes allowed after that "
            f"(saved_start_late_grace_minutes): {why}. It is not run late; schedule "
            "it again if you still want it")


def claim_due(
    store: SavedStartStore,
    *,
    now: str,
    grace_minutes: int,
    not_now: Callable[[Mapping[str, Any]], str | None],
) -> dict[str, Any] | None:
    """The watchdog's step: return ONE scheduled start to run now, already
    marked as attempted, or None when there is none.

    Entries are taken in stored order. For each whose ``run_at`` has come:

    - later than ``grace_minutes`` after it: marked missed (with what it
      was waiting for, if anything) and not run;
    - ``not_now(entry)`` gives a reason: left scheduled, the reason kept in
      ``waiting`` (written only when it changes);
    - otherwise: its ``run_at`` is cleared and ``last_run`` set to "attempt
      made, outcome not recorded" (``ok`` None), THE FILE IS WRITTEN, and
      only then is a copy of the entry as it was returned.

    So the caller never holds an entry to start that the store still shows
    as scheduled. If that write fails, its exception propagates and nothing
    is returned. The caller starts the entry, then calls ``record_run``;
    then asks again, for the next one.

    An unreadable store yields None: nothing runs from a file this build
    does not understand. The caller holds ``mutation_lock``.
    """
    starts, degraded = store._read_checked()
    if degraded:
        return None
    now = _stamp(now)
    moment = _instant(now)
    grace = timedelta(minutes=grace_minutes)
    claim: dict[str, Any] | None = None
    changed = False
    for entry in starts:
        if entry["run_at"] is None or _instant(entry["run_at"]) > moment:
            continue
        if moment - _instant(entry["run_at"]) > grace:
            entry.update(
                last_run=_run(now, False, _missed(entry, grace_minutes),
                              scheduled=True, missed=True),
                run_at=None, waiting=None)
            changed = True
            continue
        reason = not_now(dict(entry))
        if reason is not None:
            if entry["waiting"] != reason:
                entry["waiting"] = reason
                changed = True
            continue
        claim = dict(entry)
        entry.update(run_at=None, waiting=None,
                     last_run=_run(now, None, INTERRUPTED, scheduled=True))
        changed = True
        break
    if changed:
        store.write(starts)     # before anything is started; raises on failure
    return claim


# --- what is shown ----------------------------------------------------------

def listing(
    store: SavedStartStore,
    browser: DirectoryBrowser,
    *,
    login: bool,
    now: str,
    cap: int,
    name_max_chars: int,
    prompt_max_bytes: int,
    late_grace_minutes: int,
) -> dict[str, Any]:
    """The ``GET /api/saved-starts`` body. Every saved start is listed,
    including one whose folder has gone (``exists`` False) or cannot be
    checked (None). Prompt text is included only for a ``login`` caller;
    without one each row says only whether a prompt exists."""
    starts, degraded = store._read_checked()
    rows = []
    for entry in starts:
        rows.append({
            "id": entry["id"],
            "name": entry["name"],
            "cwd": entry["cwd"],
            "exists": browser.is_dir(entry["cwd"]),
            "has_prompt": bool(entry["prompt"]),
            "prompt": entry["prompt"] if login else None,
            "run_at": entry["run_at"],
            "waiting": entry["waiting"],
            "last_run": entry["last_run"],
            "created": entry["created"],
        })
    payload = {
        "contract": contracts.SAVED_STARTS_CONTRACT_VERSION,
        "starts": rows,
        "degraded": degraded,
        "prompt": "available" if login else "login-required",
        "limits": {"max": cap, "name_max_chars": name_max_chars,
                   "prompt_max_bytes": prompt_max_bytes,
                   "late_grace_minutes": late_grace_minutes},
        "now": _stamp(now),
    }
    contracts.validate_saved_starts_payload(payload)
    return payload


DOCTOR_LABEL = "scheduled starts"


def doctor_line(store: SavedStartStore, *, now: str, grace_minutes: int
                ) -> tuple[bool | None, str] | None:
    """``crr doctor``'s one line about scheduled starts, as ``(ok, detail)``,
    or None when there is nothing to say (none pending, none missed).

    A missed start is a warning, and so is one still scheduled more than the
    grace after its time: only the watchdog runs (or misses) a scheduled
    start, so that one means the watchdog is not running. An attempt whose
    outcome was never recorded is an unknown. A pending one is fine, and
    named so it is not a surprise at 05:30.
    """
    starts, degraded = store._read_checked()
    if degraded:
        return None, (f"{FILENAME} in crr's state directory cannot be read, so no "
                      "scheduled start will run; repair or delete it")
    moment = _instant(_stamp(now))
    grace = timedelta(minutes=grace_minutes)
    warn = unsure = False
    parts = []
    missed = [e for e in starts if e["last_run"] and e["last_run"]["missed"]]
    if missed:
        warn = True
        names = ", ".join(f'"{e["name"]}"' for e in missed)
        parts.append(f"missed: {names} (not run; `crr starts list` says why)")
    lost = [e for e in starts
            if e["last_run"] and e["last_run"]["ok"] is None and e["last_run"]["scheduled"]]
    if lost:
        unsure = True
        names = ", ".join(f'"{e["name"]}"' for e in lost)
        parts.append(f"{names}: crr began the start and did not record how it ended")
    for entry in starts:
        if entry["run_at"] is None:
            continue
        due = _instant(entry["run_at"])
        line = f'pending: "{entry["name"]}" at {entry["run_at"]} (UTC)'
        if moment - due > grace:
            warn = True
            line += (", which is past and the watchdog has not handled it: is the "
                     "watchdog running? (`crr service status`)")
        elif due <= moment and entry["waiting"]:
            line += f", due and waiting: {entry['waiting']}"
        parts.append(line)
    if not parts:
        return None
    return (False if warn else None if unsure else True), "; ".join(parts)
