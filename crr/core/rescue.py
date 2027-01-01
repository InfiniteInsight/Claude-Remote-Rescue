"""Rescued-session selection + the per-boot restore-prompt marker.

A "rescued" session is a conversation the reviver parked in a live tmux
session that the user has not opened in a tab yet — parked-and-unattached
(#32's attached signal). The restore prompt (Phase 3 UX) offers exactly
that set once per boot.

The marker is an opaque per-boot file (like the relaunch flags — no
versioned contract): its existence means "this boot's prompt was already
shown/answered"; markers from other boots are stale and swept on claim.

`claim_prompt` is the atomic once-per-boot claim (Task-8 fix for a
Task-3 review finding): two interactive shells starting together both
used to pass `already_prompted()`'s exists() check before either had
written the marker, so both could prompt and both detmux the same
sessions. `os.open` with O_CREAT|O_EXCL makes "does the marker exist,
and if not create it" atomic — the winner (marker created) claims BEFORE
prompting; the loser (FileExistsError) prompts nothing and exits
silently. The same claim covers the headless-notice outcome too: a
headless host prints its one-line notice only after winning the claim,
so the notice is once-per-boot exactly like the interactive prompt — not
a separate marker-write path that could race independently.

All of that needs tmux. Without it nothing is restored, and a pre-reboot
conversation that a reused pid pushed into the archive is on no card
(#100). ``awaiting_revival`` counts those, ``stranded_notice`` is the line
a shell start prints about them, and ``stranded_check`` is ``crr doctor``'s
verdict. That notice takes no marker: it is said at every shell start
while it stays true.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Iterable, Mapping

from crr.core.classifier import BOOT_ID_SEPARATOR, same_boot
from crr.core.reviver import TERMINAL_ARCHIVE_REASONS

_MARKER_PREFIX = "rescue-prompted-"
_REVIVE_MARKER_PREFIX = "rescue-revived-"


def rescued_sessions(
    entries: Iterable[Mapping[str, Any]],
    live_tmux: set[str],
    attached_tmux: set[str],
) -> list[dict]:
    """Conversations the reviver restored and the user has NOT opened yet:
    parked in a live tmux session (``tmux_session in live_tmux``) with no
    client attached (``tmux_session not in attached_tmux``).

    boot_id is intentionally not a factor. The reviver re-keys a restored
    entry onto its live tmux pane and stamps the current boot (#58), so an
    earlier ``boot_id != current_boot`` predicate excluded exactly the
    conversations this prompt exists to offer. "Not attached" — the same
    signal the dashboard's ``attached`` badge uses (#32) — is what actually
    distinguishes a restored-but-unopened conversation from one the user is
    already sitting in.
    """
    out = [
        dict(e) for e in entries
        if e.get("claude") is not None
        and e.get("tmux_session")
        and e["tmux_session"] in live_tmux
        and e["tmux_session"] not in attached_tmux
    ]
    return sorted(out, key=lambda e: e["pid"])


# `crr doctor`'s label for ``stranded_check``.
STRANDED_LABEL = "sessions awaiting revival"
# The command that lists what the notice and the doctor line count.
_LIST_COMMAND = "crr archive --list"


def awaiting_revival(
    records: Iterable[Mapping[str, Any]], current_boot: str | None,
) -> list[Mapping[str, Any]]:
    """Archive records from before the last reboot that still wait for the
    reviver (#100).

    The reviver's own candidates (any reason not in its
    ``TERMINAL_ARCHIVE_REASONS``), narrowed to those journaled under another
    boot. The case this exists for is ``superseded-on-register``: after a
    reboot a new shell registers on a reused pid, the pre-reboot
    conversation moves to the archive, and it leaves the journal, the
    dashboard's cards and ``crr status``. Only a revival brings it back,
    and a revival needs tmux.

    An unknown ``current_boot`` selects nothing: "from before the reboot"
    cannot be said of a record when this boot has no name.
    """
    if current_boot is None:
        return []
    return [
        r for r in records
        if r["reason"] not in TERMINAL_ARCHIVE_REASONS
        and not same_boot(r["entry"].get("boot_id"), current_boot)
    ]


def stranded_notice(n: int) -> str:
    """The one line a shell start prints when ``n`` sessions wait and tmux is
    not installed (#100)."""
    return (f"crr: {n} conversation(s) from before the last reboot are waiting and "
            f"cannot be revived: tmux is not installed — '{_LIST_COMMAND}' lists them")


def stranded_check(
    records: Iterable[Mapping[str, Any]], *, current_boot: str | None,
    tmux_available: bool, unreadable: int = 0,
) -> tuple[bool | None, str]:
    """Are pre-reboot sessions waiting for a revival that cannot happen?
    ``(ok, detail)`` for doctor's renderer (#100).

    False when some wait and tmux is not installed: nothing will revive
    them, and they are on no card. True when none wait, or when tmux is
    there to revive the ones that do. Tri-state, and never ok on a guess:
    None with no boot identity (no record can be called pre-reboot), and
    None when ``unreadable`` archive files could hide a waiting session
    behind a count of zero. A warning already established stands, and says
    the count is a floor.
    """
    if current_boot is None:
        return None, ("cannot tell which archived sessions are from before the last "
                      "reboot (the boot identity could not be read)")
    n = len(awaiting_revival(records, current_boot))
    unread = f"{unreadable} archive file(s) could not be read"
    if n and not tmux_available:
        detail = (f"{'at least ' if unreadable else ''}{n} session(s) from before the "
                  "last reboot are waiting and cannot be revived: tmux is not "
                  f"installed — `{_LIST_COMMAND}` lists them")
        return False, detail + (f" ({unread}, so more may be waiting)" if unreadable else "")
    if unreadable:
        return None, f"{unread}, so sessions may be waiting that crr cannot count"
    if n:
        return True, (f"{n} session(s) from before the last reboot are waiting for "
                      "the next revive pass (`crr revive`)")
    return True, "none waiting"


def marker_path(state_dir: Path | str, boot_id: str) -> Path:
    return Path(state_dir) / f"{_MARKER_PREFIX}{boot_id}"


def _adopt_legacy_marker(state_dir: Path | str, prefix: str, boot_id: str) -> None:
    """Rename a pre-#138 marker (bare kernel boot_id) to ``boot_id``'s name.

    Upgrade-aware, once: a bare marker for this kernel was written by an
    earlier crr build during this kernel's life, so it is taken as THIS
    boot's marker — the upgrade alone must not re-fire the prompt or the
    revive pass. Renaming (not merely matching) is what keeps it to once:
    the next distro restart has a new compound id and no bare marker left.
    A racing shell that loses the rename just finds the compound marker.
    """
    kernel, sep, _ = boot_id.partition(BOOT_ID_SEPARATOR)
    if not sep:
        return
    legacy = Path(state_dir) / f"{prefix}{kernel}"
    try:
        os.replace(legacy, Path(state_dir) / f"{prefix}{boot_id}")
    except FileNotFoundError:
        pass


def already_revived(state_dir: Path | str, boot_id: str) -> bool:
    """Has this boot's revive pass already run?

    Separate from ``already_prompted`` because the revive pass creates tmux
    sessions (durable, idempotent) while the prompt marker gates user
    interaction. Archive-only revivals produce no rescued journal entries,
    so the prompt marker is never written — without a dedicated revive
    marker the full sweep re-runs on every shell start.
    """
    _adopt_legacy_marker(state_dir, _REVIVE_MARKER_PREFIX, boot_id)
    return (Path(state_dir) / f"{_REVIVE_MARKER_PREFIX}{boot_id}").exists()


def mark_revived(state_dir: Path | str, boot_id: str) -> None:
    """Write this boot's revive marker and sweep stale ones."""
    target = Path(state_dir) / f"{_REVIVE_MARKER_PREFIX}{boot_id}"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.touch()
    for stale in target.parent.glob(f"{_REVIVE_MARKER_PREFIX}*"):
        if stale != target:
            stale.unlink(missing_ok=True)


def invalidate_markers(state_dir: Path | str) -> None:
    """Delete all rescue markers so the next shell start re-scans.

    Called by deregister when a claude-bearing shell exits: the session was
    just archived, so a previous "already prompted this boot" decision is
    stale — the next interactive shell must re-scan and offer it.
    """
    sd = Path(state_dir)
    for pattern in (f"{_MARKER_PREFIX}*", f"{_REVIVE_MARKER_PREFIX}*"):
        for marker in sd.glob(pattern):
            marker.unlink(missing_ok=True)


def already_prompted(state_dir: Path | str, boot_id: str) -> bool:
    """Cheap pre-check: does this boot's marker already exist?

    Not a claim by itself (check-then-act) — callers that are about to
    prompt/notice must use `claim_prompt` for the actual once-per-boot
    guarantee. This stays as a fast path so a hot shell-start doesn't pay
    for a journal/tmux scan once the boot has already been handled.
    """
    _adopt_legacy_marker(state_dir, _MARKER_PREFIX, boot_id)
    return marker_path(state_dir, boot_id).exists()


def claim_prompt(state_dir: Path | str, boot_id: str) -> bool:
    """Atomically claim this boot's once-only prompt/notice slot.

    True: this call created the marker — the caller won and must proceed
    to prompt (or print the headless notice) BEFORE any other visible
    side effect. False: the marker already existed (`FileExistsError`) —
    another shell already claimed it; the caller must stay silent and
    exit, never re-attempt.
    """
    _adopt_legacy_marker(state_dir, _MARKER_PREFIX, boot_id)
    target = marker_path(state_dir, boot_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return False
    os.close(fd)
    for stale in target.parent.glob(f"{_MARKER_PREFIX}*"):
        if stale != target:
            stale.unlink(missing_ok=True)
    return True
