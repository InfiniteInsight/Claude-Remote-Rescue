"""New session — pick a folder, start a fresh claude in it.

Everything else in crr is about conversations that already exist: revive
them, reopen them, adopt them. This is the one place a conversation is
*started*, so that a phone on the tailnet can open a new session in any
project folder and then drive it through Claude Code's own Remote Control.

Two halves:

- ``browse`` — the directory listing behind the dashboard's folder picker.
  Directories only (it chooses a working directory, it never opens a file),
  capped with an honest ``truncated`` flag, and with its three failures kept
  apart: not an absolute path (400), not a directory (404), unreadable
  (403, without the OS error text).
- ``start`` — ``claude --session-id <uuid> --remote-control <name>`` in a
  detached tmux session, wrapped in the same exit hook a revival gets and
  journaled under its live pane pid. From there it is an ordinary
  tmux-parked session: the card, Kick, Close, Reopen, the watchdog and the
  login restore all treat it exactly like a revived one. An optional first
  prompt rides as the command line's last argument (``clean_prompt``).

Pure core: the filesystem and Claude Code's trust record arrive through the
``DirectoryBrowser`` and ``FolderTrust`` ports, the session id and the clock
are passed in, and paths are handled with ``posixpath`` — crr's session
hosts are POSIX (Linux, WSL, macOS), and a path must mean the same thing in
a test on any platform.

A session crr starts has nobody sitting at its pane. Two things follow, and
both are reported rather than hidden:

- a folder Claude Code has not been trusted in gets its trust prompt first.
  crr never answers that prompt and never edits Claude Code's trust record:
  whether a folder is trusted is the user's decision. ``start`` still
  succeeds (the session is up and attachable) but is marked ``degraded``
  with the attach command, and ``browse`` carries the trust state so the
  picker can warn before the tap.
- a ``claude`` that exits at once (missing from the service's PATH) would
  otherwise leave a card for a conversation that never existed.
  ``confirm_started`` withdraws it and says why.
"""

from __future__ import annotations

import posixpath
import unicodedata
from datetime import datetime
from typing import Any, Callable, Iterable, Mapping, NamedTuple, Sequence

from crr.core import agents, contracts
from crr.core.classifier import is_stale_shell
from crr.core.discovery import ADOPTED_BOOT_ID, adopted_pid
from crr.core.journal import JournalStore, new_entry
from crr.core.ports import (
    BootIdentity,
    DirectoryBrowser,
    DirectoryMaker,
    FolderTrust,
    TmuxSpawner,
)
from crr.core.reviver import exit_hook_argv, remote_control_flag_argv, remote_control_name

# Linux's PATH_MAX. Not a judgment call: nothing longer can name a directory,
# so a longer string is rejected before it reaches the filesystem at all.
_PATH_MAX = 4096
# NAME_MAX, in bytes, on every filesystem crr's hosts use (ext4, btrfs, xfs,
# APFS, and DrvFs under WSL). The same kind of limit as _PATH_MAX.
_NAME_MAX = 255


class PathError(ValueError):
    """A folder the picker or ``start`` cannot use. ``status`` is the HTTP
    status the web layer answers with; ``str()`` is safe to show (it never
    carries an OS error string)."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def normalize_dir(path: Any) -> str:
    """Return ``path`` as a clean absolute POSIX path, or raise ``PathError``.

    Absolute only: no ``~`` expansion and nothing relative to wherever the
    service happens to run. ``..`` and doubled or trailing slashes are
    collapsed textually (``posixpath.normpath``), so the path that is listed,
    journaled and handed to tmux is one canonical string. Symlinks are NOT
    resolved — the folder the user picked is the folder claude starts in,
    which is also what names its transcript directory.
    """
    if not isinstance(path, str) or not path.startswith("/"):
        raise PathError(400, "folder must be an absolute path")
    if "\x00" in path or len(path) > _PATH_MAX:
        raise PathError(400, "folder is not a usable path")
    clean = posixpath.normpath(path)
    # normpath keeps a leading "//" (POSIX leaves it implementation-defined).
    return "/" + clean.lstrip("/")


def _is_component(name: Any) -> bool:
    return (isinstance(name, str) and name not in ("", ".", "..")
            and "/" not in name and "\x00" not in name)


def browse(
    browser: DirectoryBrowser,
    path: str | None,
    *,
    home: str,
    show_hidden: bool,
    cap: int,
    limits: Mapping[str, Any],
    prompt: str,
    clone: str,
    trust: FolderTrust | None = None,
    suggested: Sequence[str] = (),
    pinned: Sequence[Mapping[str, Any]] = (),
    pinned_degraded: bool = False,
) -> dict[str, Any]:
    """The ``/api/dirs`` body for ``path`` (``home`` when none is given).

    ``entries`` holds subdirectories only, sorted case-insensitively, each
    with the full path the picker navigates to. Dot-directories are left out
    unless ``show_hidden``. More than ``cap`` of them is cut to the first
    ``cap`` in sort order with ``truncated`` set — a typed path still reaches
    the rest. ``trusted`` is the tri-state folder-trust answer for ``path``
    itself (None when there is no source, or the source cannot say).

    The rest is what the picker needs to offer its extras without a second
    request, passed in by the composition root and carried as given:
    ``pinned``/``pinned_degraded`` (``pins.listing``), ``limits``
    (``prompt_max_bytes``, ``max_live``, and ``live`` — None when tmux could
    not say), ``prompt`` (a ``contracts.DIRS_PROMPT_STATES`` member) and
    ``clone`` (a ``contracts.DIRS_CLONE_STATES`` member).
    """
    target = normalize_dir(path if path else home)
    listing = browser.subdirs(target)
    if listing.state == "missing":
        raise PathError(404, "not a directory")
    if listing.state != "ok":
        raise PathError(403, "cannot read that directory")
    names = [n for n in listing.names
             if _is_component(n) and (show_hidden or not n.startswith("."))]
    names.sort(key=lambda n: (n.lower(), n))
    truncated = len(names) > cap
    payload = {
        "contract": contracts.DIRS_CONTRACT_VERSION,
        "path": target,
        "parent": None if target == "/" else posixpath.dirname(target),
        "home": home,
        "entries": [{"name": n, "path": posixpath.join(target, n)} for n in names[:cap]],
        "hidden": bool(show_hidden),
        "truncated": truncated,
        "trusted": trust.trusted(target) if trust is not None else None,
        "suggested": list(suggested),
        "pinned": [dict(row) for row in pinned],
        "pinned_degraded": bool(pinned_degraded),
        "limits": dict(limits),
        "prompt": prompt,
        "clone": clone,
    }
    contracts.validate_dirs_payload(payload)
    return payload


class FolderNameError(ValueError):
    """A name ``make_folder`` will not create. ``str()`` is safe to show."""


def clean_name(name: Any) -> str:
    """``name`` as the single path component of a folder crr will create,
    returned unchanged, or ``FolderNameError``.

    Stricter than what a filesystem accepts, because the name comes from a
    web request and the folder is then used by people and by other tools:

    - text, valid UTF-8, at most ``_NAME_MAX`` bytes, not empty;
    - one component: no ``/``, no NUL, and not ``.`` or ``..``, so it can
      only ever name something directly inside the chosen parent;
    - no control characters (a new line or an escape sequence in a folder
      name is a trap for every later ``ls``);
    - no leading or trailing whitespace (a typo that is hard to see and
      hard to remove);
    - not starting with ``-`` (crr passes paths as absolute argv words, but
      the user's own later ``rm``/``cd`` of that name would read an option).
    """
    if not isinstance(name, str):
        raise FolderNameError("folder name must be text")
    if name in ("", ".", ".."):
        raise FolderNameError("folder name cannot be empty, '.' or '..'")
    if "/" in name or "\x00" in name:
        raise FolderNameError("folder name must be a single name, with no '/' in it")
    try:
        size = len(name.encode("utf-8"))
    except UnicodeEncodeError:
        raise FolderNameError("folder name is not valid text") from None
    if size > _NAME_MAX:
        raise FolderNameError(f"folder name is too long (the limit is {_NAME_MAX} bytes)")
    if any(unicodedata.category(ch) == "Cc" for ch in name):
        raise FolderNameError("folder name has a control character in it")
    if name != name.strip():
        raise FolderNameError("folder name cannot begin or end with a space")
    if name.startswith("-"):
        raise FolderNameError("folder name cannot begin with '-'")
    return name


class FolderResult(NamedTuple):
    ok: bool
    message: str
    # The created folder, so a caller can go straight to it. None on refusal.
    path: str | None = None


def checked_parent(browser: DirectoryBrowser, parent: Any, what: str) -> str:
    """``parent`` as a clean absolute path that IS an enterable directory,
    or ``PathError`` (whose message is safe to show). "Could not tell" is a
    refusal: something is about to be created inside it."""
    folder = normalize_dir(parent)
    is_dir = browser.is_dir(folder)
    if is_dir is False:
        raise PathError(404, f"{what}: {folder} is not a directory")
    if is_dir is None:
        raise PathError(403, f"{what}: cannot confirm {folder} is a directory")
    return folder


def make_folder(browser: DirectoryBrowser, maker: DirectoryMaker, *,
                parent: Any, name: Any) -> FolderResult:
    """Create the folder ``name`` directly inside ``parent``.

    Exactly one directory. ``parent`` must already be an enterable
    directory (nothing above the new folder is ever created), ``name`` must
    pass ``clean_name`` (so the result cannot land anywhere but inside
    ``parent``), and anything already at that path is a refusal, never an
    overwrite. Every refusal is decided before the filesystem is written to,
    or is the filesystem's own answer with the OS detail left out.
    """
    try:
        folder = checked_parent(browser, parent, "new folder")
        component = clean_name(name)
    except PathError as exc:
        return FolderResult(False, str(exc))
    except FolderNameError as exc:
        return FolderResult(False, f"new folder: {exc}")
    path = posixpath.join(folder, component)
    if len(path) > _PATH_MAX:
        return FolderResult(False, "new folder: that path is too long")
    state = maker.make_dir(path)
    if state == "created":
        return FolderResult(True, f"created {path}", path)
    reason = {
        "exists": f"{path} already exists",
        "missing": f"{folder} is no longer a directory",
        "denied": f"no permission to create a folder in {folder}",
    }.get(state, f"could not create {path}")
    return FolderResult(False, f"new folder: {reason}")


def _epoch(stamp: Any) -> float:
    """Epoch seconds of an ISO timestamp; unparseable sorts last, never as
    "now"."""
    try:
        return datetime.fromisoformat(stamp).timestamp()
    except (TypeError, ValueError):
        return float("-inf")


def suggested_dirs(
    entries: Iterable[Mapping[str, Any]],
    archive_records: Iterable[Mapping[str, Any]],
    *,
    cap: int,
    keep: Callable[[str], bool] | None = None,
) -> list[str]:
    """The picker's "recent folders": where conversations ran, newest first.

    Drawn from what crr already holds — the working directories of journaled
    conversations (by ``updated``) and archived ones (by ``archived_at``) —
    so the list follows the user across devices instead of living in one
    browser. A shell with no conversation contributes nothing. ``keep``
    filters each candidate (the composition root passes "is still a
    directory"); it is asked only until ``cap`` survivors are found.
    """
    stamped: list[tuple[float, str]] = []
    for entry in entries:
        if entry.get("claude") is not None and isinstance(entry.get("cwd"), str):
            stamped.append((_epoch(entry.get("updated")), entry["cwd"]))
    for record in archive_records:
        entry = record.get("entry") or {}
        if entry.get("claude") is not None and isinstance(entry.get("cwd"), str):
            stamped.append((_epoch(record.get("archived_at")), entry["cwd"]))
    stamped.sort(key=lambda pair: pair[0], reverse=True)
    out: list[str] = []
    seen: set[str] = set()
    for _when, cwd in stamped:
        if len(out) >= cap:
            break
        if cwd in seen:
            continue
        seen.add(cwd)
        if keep is None or keep(cwd):
            out.append(cwd)
    return out


class PromptError(ValueError):
    """A first prompt ``start`` will not pass on. ``str()`` is safe to show
    and to log: it says what was wrong and never repeats the prompt."""


# The control characters a prompt may carry: the three a person types into a
# multi-line text box. Every other one (NUL, ESC, BEL, the C1 range with its
# one-byte CSI) has no use in a typed message and is what a terminal escape
# sequence is made of.
_PROMPT_CONTROLS_OK = frozenset("\t\n\r")


def clean_prompt(prompt: Any, *, max_bytes: int) -> str | None:
    """The first prompt to hand claude, or None when there is none.

    The text is returned EXACTLY as given or refused; it is never trimmed,
    escaped or rewritten, because it becomes one argv element and claude
    must read what the user wrote. None, an empty string and whitespace
    alone all mean "no prompt". Refused (``PromptError``):

    - anything that is not text, or text that is not encodable as UTF-8 (a
      lone surrogate from a JSON escape cannot be an argv element);
    - control characters other than tab and newline;
    - more than ``max_bytes`` of UTF-8: bytes, because that is what tmux's
      16 KiB command limit and the kernel's argument limit count;
    - text whose first non-blank character is ``-``. claude's command line
      is ``claude [options] [prompt]``, so such a prompt would be parsed as
      an option (``--dangerously-skip-permissions``, ``--resume <id>``)
      and not as a message. Refused outright rather than passed after a
      ``--``: whether claude's parser honours ``--`` is not something crr
      can establish without running it, and a wrong guess here is a flag
      injection.
    """
    if prompt is None:
        return None
    if not isinstance(prompt, str):
        raise PromptError("first prompt must be text")
    if not prompt.strip():
        return None
    try:
        size = len(prompt.encode("utf-8"))
    except UnicodeEncodeError:
        raise PromptError("first prompt is not valid text") from None
    if size > max_bytes:
        raise PromptError(
            f"first prompt is too long ({size} bytes; the limit is {max_bytes})")
    if any(unicodedata.category(ch) == "Cc" and ch not in _PROMPT_CONTROLS_OK
           for ch in prompt):
        raise PromptError(
            "first prompt has a control character in it (only tabs and new "
            "lines are allowed)")
    if prompt.lstrip().startswith("-"):
        raise PromptError(
            "first prompt cannot begin with '-': claude would read it as a "
            "command-line option, not as a message")
    return prompt


def launch_argv(sid: str, cwd: str, *, remote_control: bool,
                prompt: str | None = None) -> list[str]:
    """Word-form argv for a FRESH claude: the same line the shims build.

    ``--session-id`` makes the conversation identifiable from its first
    moment (``sid_source="injected"`` — crr generated it, so it is certain),
    and ``--remote-control`` always carries an explicit name
    (``reviver.remote_control_flag_argv`` explains why a bare flag is
    unsafe). No ``--dangerously-skip-permissions``: a new session starts
    with the permission prompts on, and they surface over Remote Control.

    ``prompt`` (already through ``clean_prompt``) goes LAST, as one element:
    ``claude [options] "prompt"`` starts an interactive session with that
    first message. After the explicit Remote Control name, so the name's
    optional-value parsing cannot swallow it.
    """
    # New session starts Claude Code; its fresh-start argv is the agent
    # description's, the same one every other launch asks (#146).
    argv = agents.get(agents.CLAUDE).fresh_argv(sid)
    if remote_control:
        argv += remote_control_flag_argv(cwd)
    if prompt is not None:
        argv.append(prompt)
    return argv


# The journal `origin` of a session ``start`` began (contracts.JOURNAL_ORIGINS).
ORIGIN = "new-session"


def live_new_sessions(entries: Iterable[Mapping[str, Any]], live: set[str]) -> int:
    """How many sessions crr STARTED are running now.

    Counted from two facts and no inference: the journal entry carries the
    ``origin`` that ``start`` wrote, and tmux lists the entry's own session
    as live. A conversation the user started in a terminal, an adopted one
    and one that only looks similar (a ``crr-`` name, an injected session
    id) are not counted. ``live`` is tmux's confirmed session list; the
    caller never reaches here with an unknown one.
    """
    return sum(1 for entry in entries
               if entry.get("origin") == ORIGIN and entry.get("tmux_session") in live)


class StartResult(NamedTuple):
    ok: bool
    message: str
    # Started, but not everything the tap was for: claude is up and
    # attachable, yet waiting where nobody can answer it (the trust prompt).
    degraded: bool = False
    session_id: str | None = None
    tmux_session: str | None = None
    cwd: str | None = None


def _refused(message: str) -> StartResult:
    return StartResult(False, message)


def start(
    store: JournalStore,
    tmux: TmuxSpawner,
    boot: BootIdentity,
    browser: DirectoryBrowser,
    *,
    cwd: Any,
    sid: str,
    now: str,
    shell: str,
    remote_control: bool,
    prompt_max_bytes: int,
    max_live: int,
    prompt: Any = None,
    crr_bin: str | None = None,
    trust: FolderTrust | None = None,
) -> StartResult:
    """Start a fresh claude in ``cwd`` in detached tmux, and journal it.

    Every refusal happens BEFORE the spawn, so a failed start leaves nothing
    behind: a folder that is not (or cannot be confirmed to be) a directory,
    a first prompt ``clean_prompt`` rejects, an unknown tmux state (F16 —
    never act on "can't tell"), ``max_live`` sessions started here already
    running (0 = no limit; see ``live_new_sessions``), a session id already
    journaled or already live in tmux.

    ``prompt`` is claude's first message. It reaches claude as one argv
    element and is recorded NOWHERE by crr: not in the journal entry, not in
    the result message, not in a log line.

    After the spawn the conversation is journaled under the pane's live pid
    with the current boot id — the shape ``reviver._rekey_onto_live_pid``
    gives a revival, so the card reads live and the pid-keyed ops reach it.
    If tmux cannot name that pid, or its journal slot belongs to something
    else, the entry takes a placeholder slot instead (never a guessed pid):
    it carries the session name, so the watchdog's next pass re-keys it.

    The caller holds ``mutation_lock`` and should follow a success with
    ``confirm_started`` once the pane has had a moment to fail.
    """
    if not contracts.valid_session_id(sid):
        return _refused("new session: invalid session id")
    try:
        folder = normalize_dir(cwd)
    except PathError as exc:
        return _refused(f"new session: {exc}")
    try:
        first_prompt = clean_prompt(prompt, max_bytes=prompt_max_bytes)
    except PromptError as exc:
        return _refused(f"new session: {exc}")
    is_dir = browser.is_dir(folder)
    if is_dir is False:
        return _refused(f"new session: {folder} is not a directory")
    if is_dir is None:
        # tmux starts the pane somewhere ELSE when -c names a directory it
        # cannot enter, and that wrong cwd would be the one journaled.
        return _refused(f"new session: cannot confirm {folder} is a directory")
    live = tmux.list_sessions()
    if live is None:
        return _refused("new session: cannot determine tmux state — is tmux responding?")
    name = f"crr-{sid}"
    if name in live:
        return _refused(f"new session: tmux session {name} already exists")
    entries = store.scan().entries
    if any((e.get("claude") or {}).get("session_id") == sid for e in entries):
        return _refused(f"new session: {sid[:8]} is already tracked")
    if max_live > 0:
        running = live_new_sessions(entries, live)
        if running >= max_live:
            return _refused(
                f"new session: {running} sessions started from here are already "
                f"running and the limit is {max_live} (new_session_max_live). "
                "Close one, or raise the limit")

    placeholder = adopted_pid(sid)
    try:
        store.read(placeholder)
    except KeyError:
        pass  # free, as expected for a session id minted a moment ago
    except (contracts.ContractError, OSError):
        return _refused(f"new session: journal slot {placeholder} is unreadable, refusing to guess")
    else:
        return _refused(f"new session: journal slot {placeholder} is taken, refusing to overwrite")

    argv = launch_argv(sid, folder, remote_control=remote_control, prompt=first_prompt)
    if crr_bin:
        # A clean /exit deregisters itself, exactly as for a revival.
        argv = exit_hook_argv(argv, crr_bin)
    try:
        tmux.new_detached_session(name, folder, argv)
    except Exception as exc:  # the adapter raises on a failed tmux call
        return _refused(f"new session: could not start tmux session: {exc}")

    claude = {"session_id": sid, "sid_source": "injected", "started": now,
              "skip_permissions": False}
    current_boot = boot.current()
    pid, boot_id = placeholder, ADOPTED_BOOT_ID
    live_pid = tmux.session_pid(name)
    if live_pid is not None:
        try:
            existing = store.read(live_pid)
        except KeyError:
            existing = None
            takeable = True
        except (contracts.ContractError, OSError):
            takeable = False  # unreadable slot: don't guess whose it is
        else:
            takeable = is_stale_shell(existing, current_boot)
        if takeable:
            pid, boot_id = live_pid, current_boot
    store.write(new_entry(
        pid=pid, cwd=folder, host="tmux", shell=shell, boot_id=boot_id, now=now,
        tmux_session=name, claude=claude, origin=ORIGIN,
    ))

    attach = f"tmux attach -t {name}"
    # Says a prompt was sent, never what it said.
    sent = " with your first prompt" if first_prompt is not None else ""
    if trust is not None and trust.trusted(folder) is False:
        return StartResult(
            True,
            f"started a new session in {folder}{sent}, but Claude Code has not been "
            "trusted in this folder: it shows its folder-trust prompt first and nobody "
            f"is at the pane to answer it. Answer it on the host with {attach}",
            degraded=True, session_id=sid, tmux_session=name, cwd=folder,
        )
    rc = f' (Remote Control name "{remote_control_name(folder)}")' if remote_control else ""
    return StartResult(
        True,
        f"started a new session in {folder}{sent}{rc} — attach on the host with {attach}",
        session_id=sid, tmux_session=name, cwd=folder,
    )


def confirm_started(store: JournalStore, tmux: TmuxSpawner, result: StartResult) -> StartResult:
    """Withdraw a session that exited the moment it started.

    Called a beat after a successful ``start``. If tmux CONFIRMS the session
    is gone, its journal entry is removed and the result becomes a failure
    that names the usual cause. Nothing is archived: no conversation was
    ever written, so there is nothing to preserve, and leaving the entry
    would only have the watchdog archive it ``unresumable`` later with no
    explanation. An unknown tmux state changes nothing (F16), and only the
    entry carrying this session id is ever removed.
    """
    if not result.ok or result.tmux_session is None:
        return result
    live = tmux.list_sessions()
    if live is None or result.tmux_session in live:
        return result
    for entry in store.scan().entries:
        if (entry.get("claude") or {}).get("session_id") == result.session_id:
            store.remove(entry["pid"])
    return StartResult(
        False,
        f"new session: claude exited as soon as it started in {result.cwd} — "
        "`claude` may be missing from the PATH crr's service runs with "
        "(`crr doctor` checks it)",
    )
