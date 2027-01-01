"""Reviver — bring crashed claude sessions back as detached tmux sessions.

Two sources of revival candidates:

- **Active journal entries** that classify ``crashed`` and still carry a
  claude session id (the shell died mid-session — claude-exit never ran).
- **Archived records** (reasons ``superseded-on-register``, ``superseded-on-launch``, ``ghost-restored``): sessions
  preserved when a reboot/pid-reuse would otherwise have clobbered their
  revival data. Reviving from the archive is what makes reboot recovery
  survive pid reuse — the data lives under the session id, not the pid.

For every candidate the same rule applies, gated on a LIVE session check
(``tmux.list_sessions()``), not the persisted ``tmux_session`` field: a
reboot leaves a fresh tmux server with no sessions, so a field-based gate
would refuse to revive the very sessions the reviver exists for.

The give-up guard is the safety valve for that gate. Each revival
increments a strike; past ``max_strikes`` the session is abandoned to the
archive with reason ``gave-up`` (its terminal home — it stops being a
candidate and stops re-reporting). Observing the session alive resets
strikes to zero, so only *persistent* failures accumulate. Revivals that
died WITH their host count against a separate host-death cap instead;
exhausting it parks the session as ``host-crash-loop`` (#147) — just as
terminal for this module, but restorable by a human.

A journal entry can be CRASHED while its conversation runs in a tab crr isn't
tracking. Reviving it would start a second claude on the same transcript, so
a session already running outside crr is left alone until it stops (#153).
A conversation the user ended with ``/exit`` is archived ``exited`` instead
of revived (#167), even when it was typed somewhere crr doesn't track, as
long as Claude Code's history shows it.

Pure core: takes the ports + the journal and archive stores, so it is
fully testable with fakes and touches no OS directly.
"""

from __future__ import annotations

import re
import shlex
from datetime import datetime
from typing import Any, Mapping, NamedTuple, Sequence

from crr.core import agents
from crr.core import contracts
from crr.core import tab_health as tab_health_module
from crr.core.archive import ArchiveStore
from crr.core.classifier import CRASHED, LIVE, classify, is_stale_shell, same_boot
from crr.core.journal import JournalStore, upgrade_entry
from crr.core.ports import (
    BootIdentity,
    ExitLog,
    ProcessProbe,
    TabSpawnTimeout,
    TmuxSpawner,
    TranscriptProbe,
    TranscriptSource,
)

# Remote Control session names: letters, digits, dash, underscore only.
# Runs of anything else collapse to a single dash so an odd basename (a
# path with spaces, parens, unicode punctuation, ...) still yields one
# clean token rather than a run of separators.
_UNSAFE_NAME_CHARS = re.compile(r"[^A-Za-z0-9_-]+")
# ~40 chars: plenty to identify a project directory in the mobile list,
# short enough that it can't be mistaken for the rest of the command line.
_MAX_NAME_LEN = 40


# The host-death cap's archive reason (#147). Terminal for THIS module —
# reviving into a crash loop is what the cap exists to stop — but, unlike
# "gave-up", restorable by a human (ops.restore_host_crash_loop) once the
# host is stable: the session may be an innocent bystander of the loop.
HOST_CRASH_LOOP = "host-crash-loop"

# The archive reason for a conversation crr saw the user end with /exit in
# Claude Code's history (#167). Its own reason, not "closed": crr inferred it.
EXITED = "exited"

# Archive reasons that are a conversation's terminal home: never revival
# candidates (see the archive pass in revive_crashed for why each is here).
TERMINAL_ARCHIVE_REASONS = ("gave-up", "detmuxed", "untracked", "untmuxed",
                            "dismissed", "closed", "unresumable", HOST_CRASH_LOOP,
                            EXITED)


# The decisions that assume nothing is running the conversation. Everything
# else `_decide` returns means crr's own tmux session is up, whose pane is
# itself a `claude --resume <sid>`: that one is not a second copy.
_ASSUMES_NOT_RUNNING = ("revive", "give_up", "host_crash_loop")


class RevivalOutcome(NamedTuple):
    revived: list[int]   # pids (re)spawned into tmux this pass
    gave_up: list[int]   # pids abandoned to the archive past the strike limit
    reset: list[int]     # pids whose live session cleared their strikes
    skipped: bool = False  # True when the whole pass was skipped (tmux liveness unknown)
    unresumable: list[int] = []   # pids archived by the pre-flight (no transcript)
    strike_counts: dict[int, int] = {}  # revived pid -> its NEW strike count
    host_crash_loop: list[int] = []  # pids parked past the host-death cap (#147)
    running_elsewhere: list[int] = []  # pids left alone: already running outside crr (#153)
    closed: list[int] = []  # pids archived as exited: the user ended them with /exit (#167)


def session_name(entry: Mapping[str, Any]) -> str:
    """Deterministic tmux session name for an entry's claude session.

    The WHOLE session id, not the ``sid8`` short form. ``sid8`` is a display
    abbreviation (payload contract, dashboard cards); this name is an
    identity — crr decides a conversation is already parked by matching it
    against live tmux sessions. Two session ids sharing their first 8
    characters produced the same name, and Reopen then attached the user to
    the *other* conversation while reporting success (#51). A wider prefix
    would only lower the odds; the full id removes them.

    Still metacharacter-free (hex and dashes), and tmux resolves ``-t`` by
    prefix, so ``tmux attach -t crr-79e5`` keeps working.
    """
    return f"crr-{entry['claude']['session_id']}"


def resolved_session_name(entry: Mapping[str, Any]) -> str:
    """The tmux session name to use for ``entry`` — recorded name wins.

    A conversation already parked under the legacy ``crr-<sid8>`` must keep
    answering to that name. Recomputing it would leave the live session
    unmatched, and both ``reviver._decide`` and ``ops.reopen`` read "no live
    session" as "revive it" — spawning a SECOND ``claude --resume`` on a
    conversation that already has one (the hazard in #48). Preferring the
    recorded name is what makes the rename safe with no migration step.
    """
    return entry.get("tmux_session") or session_name(entry)


def ended_by_exit(last_exit: float | None, last_turn: float | None,
                  opened: float | None) -> bool:
    """Did the user ``/exit`` after both the conversation's last real turn and
    the last time this copy was opened? (#167)

    ``opened`` is the entry's ``updated``: every deliberate open writes it,
    whether Adopt, Reopen, Retrack, Restore, a revival or a resume in a
    tracked shell. An ``/exit`` before that open is one the user has since
    taken back. A conversation used after an old ``/exit`` has a later turn.
    Unknown on any side is False, which means a revival: the behaviour from
    before this check existed.
    """
    if last_exit is None or last_turn is None or opened is None:
        return False
    return last_exit >= last_turn and last_exit >= opened


def opened_at(entry: Mapping[str, Any]) -> float | None:
    """The entry's ``updated`` as epoch seconds, or None if unreadable."""
    try:
        return datetime.fromisoformat(str(entry.get("updated", "")).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def owns_a_process(entry: Mapping[str, Any], boot_identity: BootIdentity,
                   process_probe: ProcessProbe, live: set[str] | None) -> bool:
    """Is this journal entry a process crr itself runs?

    What Take over has to know before it stops a claude (#158). A LIVE or
    GHOST entry, or one sitting in its own tmux session, is crr's, and
    stopping it wouldn't be a take over. Only a CRASHED entry with no tmux
    session of its own is free, because nothing crr tracks is behind it.
    ``live`` is the live tmux sessions. None means they couldn't be read,
    which counts as owned: this gates a kill, so "can't tell" means "don't".
    """
    if live is None or classify(entry, boot_identity, process_probe) != CRASHED:
        return True
    return resolved_session_name(entry) in live


def remote_control_name(cwd: str) -> str:
    """A safe Claude Code Remote Control session name derived from a
    session's working directory (its basename), so the mobile session list
    shows a meaningful name instead of an auto-generated one.

    Sanitized to letters/digits/dash/underscore (the claude CLI's session
    name has no documented character restrictions, but a shell-word-safe,
    metacharacter-free token is what makes it safe to interpolate into a
    shim's argv without quoting gymnastics — same rationale as the
    ``crr-<8hex>`` tmux session names elsewhere in this module). An empty,
    root, or entirely-punctuation cwd falls back to ``"crr"`` rather than
    an empty name (Remote Control's own auto-naming would kick in for an
    empty value, defeating the point of naming it at all).
    """
    trimmed = cwd.rstrip("/")
    base = trimmed.rsplit("/", 1)[-1] if trimmed else ""
    token = _UNSAFE_NAME_CHARS.sub("-", base).strip("-")
    return token[:_MAX_NAME_LEN].rstrip("-") or "crr"


def remote_control_flag_argv(cwd: str) -> list[str]:
    """The ``--remote-control <name>`` pair for a session's cwd.

    Always an explicit name, never a bare ``--remote-control``: the flag's
    value is OPTIONAL on the claude CLI, so anything that followed an
    unnamed flag on the command line risks being swallowed as the session
    name (e.g. ``--remote-control --resume <sid>`` reading ``--resume`` as
    the name). An explicit name is unambiguous regardless of what follows
    it — callers are free to place this pair anywhere in their argv.
    """
    return ["--remote-control", remote_control_name(cwd)]


def revival_argv(entry: Mapping[str, Any], *, remote_control: bool) -> list[str]:
    """Word-form argv to resume the session (never a shell string).

    ``remote_control`` is injected rather than read from config here (core
    stays pure) — the caller (the CLI's ``revive`` command) resolves it
    from the ``remote_control`` config key. Required, not defaulted: a
    forgotten wire-up at the call site should fail loudly, not silently
    revive sessions unreachable from the phone.

    The program and its resume arguments are the entry's own agent's
    (#146, ``crr.core.agents``). Remote Control is Claude Code's, so the
    machine-wide switch adds nothing to another agent's command line.
    """
    agent = agents.of(entry)
    argv = agent.resume_argv(
        entry["claude"]["session_id"],
        skip_permissions=entry["claude"].get("skip_permissions", False))
    if remote_control and agent.remote_control:
        # Appended last so nothing on the line can follow (and be swallowed
        # by) the name — belt-and-suspenders on top of the explicit name
        # remote_control_flag_argv already guarantees.
        argv += remote_control_flag_argv(entry["cwd"])
    return argv


def exit_hook_argv(claude_argv: Sequence[str], crr_bin: str) -> list[str]:
    """Wrap a bare claude launch so a CLEAN (exit 0) exit deregisters it.

    A tmux-revived claude runs with no shell between it and tmux (#58), so
    when the user attaches and ``/exit``s, nothing clears the journal: the
    dead pane pid classifies CRASHED and the very next revive pass
    resurrects the conversation the user deliberately ended (the
    tmux-parked twin of the shim's ``claude-exit`` gap). Interpose a
    minimal ``sh`` that, on claude's clean exit, runs ``crr deregister
    --reason closed`` — archiving terminally and delisting, exactly the
    bookkeeping the shim's ``fish_exit`` does for a hosted session. A
    non-zero exit (a genuine crash) runs nothing, so real crashes still
    revive.

    claude's own arguments ride through ``"$@"`` — never interpolated into
    the script text — so a session id, cwd, or remote-control name cannot
    smuggle a shell metacharacter into the command; only ``crr_bin`` (a
    trusted, crr-resolved absolute path) and the fixed ``claude`` command
    word are embedded, both ``shlex.quote``-escaped. ``$$`` is the pane
    ``sh``'s pid — exactly the pid the reviver re-keys the journal onto
    (``_rekey_onto_live_pid`` reads ``#{pane_pid}``, which is this ``sh``,
    not its claude child) — so ``deregister --pid $$`` targets the right
    slot. Because the pane process is now a shell hosting a claude child
    (not claude itself), a revived session finally has the SAME shape as a
    shim-hosted one, which is what lets ``kick`` find and signal it (see
    ``_child_groups``' ``include_shell_group``).

    ``set -m`` turns on job control so claude runs as its own foreground
    process group, as it would under an interactive shell. Without it claude
    shares the ``sh`` group, and autokick — which matches Claude Code's
    state-file pid against claude's process GROUP — reads every revived
    session as "unknown" and never kicks a dropped Remote Control link
    (#177; measured live: all four parked sessions, no kick for a month).
    """
    prog = claude_argv[0]
    script = (
        f'set -m; {shlex.quote(prog)} "$@"; '
        f'test $? -eq 0 && {shlex.quote(crr_bin)} deregister --pid $$ --reason closed'
    )
    return ["sh", "-c", script, "sh", *claude_argv[1:]]


def attach_argv(name: str) -> list[str]:
    """Word-form argv for a visible tab to attach to the detached session.

    The session name is ``crr-<session id>`` (metacharacter-free), so this stays
    safe even where an adapter must render it into a shell string.
    """
    return ["tmux", "attach", "-t", name]


def forward_title(tmux, name: str) -> None:
    """Ask ``tmux`` to pass ``name``'s pane title to the tab that attaches.

    Claude Code names the pane after the conversation; without this the
    reopened tab reads "wsl.exe". Purely cosmetic, so it never raises and
    tolerates a ``tmux`` that is absent or predates the method.
    """
    method = getattr(tmux, "forward_title", None)
    if method is None:
        return
    try:
        method(name)
    except Exception:
        pass


def _try_open_tab(tab_spawner, name: str, tab_health=None, *,
                   now: str = "", boot_id: str = "", tmux=None) -> bool:
    """Best-effort visible tab attaching to ``name``. Never raises.

    Deliberately local rather than reusing ``ops._open_tab``: ``ops``
    imports this module, so importing it back would be a cycle. This one
    also has no message to build — the reviver runs unattended, so a tab
    that does not appear is not something a human is waiting to read about.

    ``tab_health`` records which launcher tier ``tab_spawner`` reports it
    used (spec 2026-08-29, Task 3), on the success path and on a genuine
    (non-timeout) failure — never on a ``TabSpawnTimeout``, whose fate is
    unknown (#53): recording one would be indistinguishable from a
    confirmed success. The caught exception is threaded through as
    ``error`` so a total failure (``TIER_NONE``) names the real cause
    instead of recording an empty detail (finding 7, 2026-08-29 review).
    """
    try:
        available = tab_spawner.available()
        if not available:
            return False
        forward_title(tmux, name)
        tab_spawner.open_tab(attach_argv(name))
        tab_health_module.record_from_spawner(tab_health, tab_spawner, now=now, boot_id=boot_id)
        return True
    except TabSpawnTimeout:
        return False  # unknown fate — never record, never treat as failure
    except Exception as exc:
        tab_health_module.record_from_spawner(tab_health, tab_spawner, now=now,
                                               boot_id=boot_id, error=exc)
        return False  # the revival is already durable; the tab is not


def _may_take_slot(existing: Mapping[str, Any] | None, entry: Mapping[str, Any],
                   current_boot: str | None) -> bool:
    """Can ``entry`` be written into a journal slot that holds ``existing``?

    Yes when the slot is empty, already holds this conversation, or holds a
    stale shell from an earlier boot (#171). Anything else is refused rather
    than clobbered, the same discipline adopt and retrack use.
    """
    if existing is None or is_stale_shell(existing, current_boot):
        return True
    return (existing.get("claude") or {}).get("session_id") == \
        (entry.get("claude") or {}).get("session_id")


def _rekey_onto_live_pid(store, tmux, boot_identity, entry, name, now) -> bool:
    """Re-key ``entry`` onto the pid actually running in tmux session ``name``.

    The reviver spawns claude under a minimal ``sh`` exit-hook wrapper ([/exit revival 2026-08-24];
    ``exit_hook_argv``), never the interactive shim, so the revived claude
    never runs the shim's ``claude()`` wrapper and never calls ``crr
    register``. Every revived conversation was therefore absent from the
    journal: the only entry stayed keyed to the long-dead shell pid, so its
    card read "crashed" and offered Reopen instead of Kick while the
    conversation was alive (#58). Re-keying targets the pane pid (the ``sh``
    wrapper), which hosts claude as its child — the shape kick expects.

    The current boot id is stamped along with the pid — ``classify`` returns
    CRASHED on a boot mismatch *without consulting the pid at all*, so a
    re-keyed entry carrying the old boot would stay crashed no matter how
    alive its process is. The revived process genuinely belongs to this boot.

    Returns True if the entry moved. Declines (leaving everything untouched)
    when the pane pid is unknown — never guess a pid to point every pid-keyed
    op at — or when that slot already belongs to a different conversation,
    the same refuse-rather-than-clobber discipline adopt/retrack use. A stale
    shell from an earlier boot doesn't count as belonging (#171).
    """
    live_pid = tmux.session_pid(name)
    if live_pid is None or live_pid == entry["pid"]:
        return False
    try:
        existing = store.read(live_pid)
    except KeyError:
        existing = None
    except Exception:
        return False  # unreadable slot: refuse rather than guess
    if not _may_take_slot(existing, entry, boot_identity.current()):
        return False
    moved = dict(entry)
    moved["pid"] = live_pid
    moved["boot_id"] = boot_identity.current()
    moved["tmux_session"] = name
    moved["host"] = "tmux"
    moved["updated"] = now
    store.write(moved)
    store.remove(entry["pid"])
    return True


def _journal_from_archive(store, tmux, boot_identity, entry, name, now) -> bool:
    """Re-journal an archive entry keyed on its live tmux pid.

    Unlike ``_rekey_onto_live_pid`` (which assumes ``entry["pid"]`` is the
    entry's own journal slot), an archive entry's pid may be occupied by a
    different live session — the exact superseded-on-register case, where
    the new shell reused the old pid.  Writing there would clobber it.

    Writes directly at the live pane pid when known, falling back to
    ``entry["pid"]`` only when that slot is genuinely free or same-session.
    Returns True if the entry was journaled.
    """
    live_pid = tmux.session_pid(name)
    if live_pid is not None and live_pid != entry["pid"]:
        try:
            existing = store.read(live_pid)
        except KeyError:
            existing = None
        except Exception:
            return False
        if not _may_take_slot(existing, entry, boot_identity.current()):
            return False
        moved = dict(entry)
        moved["pid"] = live_pid
        moved["boot_id"] = boot_identity.current()
        moved["tmux_session"] = name
        moved["host"] = "tmux"
        moved["updated"] = now
        store.write(moved)
        return True

    try:
        existing = store.read(entry["pid"])
    except KeyError:
        existing = None
    except Exception:
        return False
    if not _may_take_slot(existing, entry, boot_identity.current()):
        return False
    store.write(dict(entry))
    return True


def _alive_counts_as_healthy(entry: Mapping[str, Any], tx: "TranscriptProbe | None",
                             attached: set[str], name: str) -> bool:
    """Should an observed-alive session clear its strikes?

    Aliveness alone is NOT health (spec 2026-08-29 reviver hardening): a
    broken revival routinely lingers alive — claude wedged at a trust
    prompt in a detached session nobody sees — and the old eager reset let
    strikes oscillate 1 → 0 forever, so give-up never engaged. Health is
    conversation PROGRESS (transcript mtime past the revival stamp) or a
    human ATTACHED to the session. Everything unknowable degrades to the
    legacy eager reset — holding a reset is only justified by evidence:

    - no stamp on the entry (pre-v3, or revived without a transcript
      source): legacy behavior, reset;
    - no probe (caller passed no transcript source): legacy, reset;
    - probe unknown (``exists`` None): can't assess progress, reset;
    - probe CONFIRMED absent: progress is impossible — hold;
    - probe found but mtime not past the stamp: frozen — hold.
    """
    if name in attached:
        return True
    stamp = entry.get("revived_tx_mtime")
    if stamp is None or tx is None:
        return True
    if tx.exists is False:
        return False
    if tx.exists is None:
        return True
    return tx.mtime is not None and tx.mtime > stamp


def _stable(entry: Mapping[str, Any], now: str, stable_seconds: float | None) -> bool:
    """Has this revival stayed up ``stable_seconds``? Unknown -> False."""
    if stable_seconds is None or not entry.get("revived_at"):
        return False
    try:
        up = datetime.fromisoformat(now) - datetime.fromisoformat(entry["revived_at"])
    except (TypeError, ValueError):
        return False
    return up.total_seconds() >= stable_seconds


def _cleared_running_revival(entry: Mapping[str, Any], live: set[str], now: str,
                             tx_probe, attached: set[str],
                             stable_seconds: float | None) -> dict | None:
    """The entry with its counters cleared, or None to leave it untouched.

    For a LIVE entry: a revival seen running. Strikes clear on the same
    evidence ``_decide``'s alive branch uses: healthy (progress or attached)
    or up ``stable_seconds`` since ``revived_at``. Host deaths clear only on
    the stability window, as there. Only a crr tmux revival whose session is
    up qualifies; anything else is no evidence the revival is what runs.
    ``tx_probe`` is called only when there is something to clear.
    """
    if not entry.get("revive_strikes", 0) and not entry.get("host_deaths", 0):
        return None
    name = entry.get("tmux_session")
    if not name or name not in live:
        return None
    stable = _stable(entry, now, stable_seconds)
    updated = dict(entry)
    if stable or _alive_counts_as_healthy(entry, tx_probe(entry), attached, name):
        updated["revive_strikes"] = 0
    if stable:
        updated["host_deaths"] = 0
    if updated == dict(entry):
        return None
    updated["updated"] = now
    return updated


def _stayed_up(entry: Mapping[str, Any], tx: "TranscriptProbe | None",
               stable_seconds: float | None) -> bool:
    """Did the last revival keep writing its transcript ``stable_seconds``
    past ``revived_at``? Unknown transcript or stamp -> False (count it)."""
    if stable_seconds is None or tx is None or tx.mtime is None:
        return False
    try:
        started = datetime.fromisoformat(entry.get("revived_at") or "").timestamp()
    except ValueError:
        return False
    return tx.mtime - started >= stable_seconds


def _died_with_host(entry: Mapping[str, Any], current_boot: str | None) -> bool:
    """Did this entry's last revival go down with its host (#138)?"""
    revived_boot = entry.get("revived_boot")
    return (current_boot is not None and revived_boot is not None
            and not same_boot(revived_boot, current_boot))


def gives_up_next(entry: Mapping[str, Any], max_strikes: int,
                  current_boot: str | None) -> bool:
    """Would the next pass archive this DEAD entry as ``gave-up`` instead of
    reviving it? ``_decide``'s own condition, exported so a caller that tells
    the user what happens next (Take over, #164) can't drift from it.
    """
    return (not _died_with_host(entry, current_boot)
            and entry.get("revive_strikes", 0) >= max_strikes)


def _decide(entry: Mapping[str, Any], live: set[str], max_strikes: int, now: str,
            tx: "TranscriptProbe | None" = None, attached: set[str] | None = None,
            current_boot: str | None = None, max_host_deaths: int | None = None,
            host_death_stable_seconds: float | None = None):
    """Return (action, updated_entry, name) for one candidate.

    action is one of: 'reset-nochange', 'reset', 'hold', 'revive', 'give_up',
    'host_crash_loop'.

    An alive revival that has been up ``host_death_stable_seconds`` since
    ``revived_at`` counts as healthy even with no transcript progress and
    nobody attached (#190): an idle but healthy session otherwise kept its
    strikes forever, and unrelated incidents across days added up to the
    give-up cap. A revival that dies inside the window keeps them, so a
    real crash loop still gives up. No window or no ``revived_at`` -> hold.

    ``current_boot`` lets a revival that died WITH its host go uncounted:
    when the boot stamped at the last revival (``revived_boot``) is no
    longer the current one, that revival's outcome is unknown — revive
    again with the strikes unchanged, and don't give up on them (#138).
    Those host deaths count separately against ``max_host_deaths`` (None =
    uncapped), and clear once a revival is seen alive
    ``host_death_stable_seconds`` after it started — so ordinary reboots
    never exhaust a session, but a revival that keeps taking its host down
    with it stops being revived: 'host_crash_loop', NOT 'give_up' (#147).
    From here the two cases — "this revival takes the host down" and "the
    host is crash-looping on its own" — look identical, and the second
    must not earn the strike cap's verdict.
    """
    name = resolved_session_name(entry)  # legacy crr-<sid8> keeps its name (#51)
    if name in live:
        stable = _stable(entry, now, host_death_stable_seconds)
        if not (_alive_counts_as_healthy(entry, tx, attached or set(), name)
                or stable):
            # Alive but frozen, and not yet up long enough to count: keep the
            # strikes. Never destructive — the entry is untouched, and
            # give-up still only fires when dead.
            return "hold", entry, name
        clear_host = entry.get("host_deaths", 0) > 0 and stable
        if (entry["revive_strikes"] == 0 and entry["tmux_session"] == name
                and not clear_host):
            return "reset-nochange", entry, name
        updated = dict(entry)
        updated["tmux_session"] = name
        updated["revive_strikes"] = 0
        if clear_host:
            updated["host_deaths"] = 0
        updated["updated"] = now
        return "reset", updated, name
    host_died = _died_with_host(entry, current_boot)
    if gives_up_next(entry, max_strikes, current_boot):
        return "give_up", entry, name
    updated = upgrade_entry(entry)
    if host_died:
        if _stayed_up(entry, tx, host_death_stable_seconds):
            # The last revival outlived the stability window before its host
            # died — an ordinary reboot, not a crash loop. A re-keyed revival
            # classifies LIVE while it runs, so this (not the alive branch
            # above) is where a real session's counter gets cleared.
            updated["host_deaths"] = 0
        if max_host_deaths is not None and updated["host_deaths"] >= max_host_deaths:
            return "host_crash_loop", entry, name
        updated["host_deaths"] += 1
    else:
        updated["revive_strikes"] = entry["revive_strikes"] + 1
    updated["tmux_session"] = name
    updated["updated"] = now
    updated["revived_at"] = now
    if current_boot is not None:
        updated["revived_boot"] = current_boot
    if tx is not None:
        # Stamp the transcript's mtime at revival time so the NEXT pass can
        # tell progress from freeze. Only when a transcript source is in
        # play — a stampless write from a legacy caller stays pre-v3-shaped.
        updated["revived_tx_mtime"] = tx.mtime if tx.exists else None
    return "revive", updated, name


def revive_crashed(
    entries: Sequence[Mapping[str, Any]],
    boot_identity: BootIdentity,
    process_probe: ProcessProbe,
    tmux: TmuxSpawner,
    store: JournalStore,
    archive: ArchiveStore,
    *,
    max_strikes: int,
    now: str,
    remote_control_enabled: bool,
    flags=None,
    tab_spawner=None,
    crr_bin: str | None = None,
    tab_health=None,
    transcripts: TranscriptSource | None = None,
    attached: set[str] | None = None,
    max_host_deaths: int | None = None,
    host_death_stable_seconds: float | None = None,
    running_sids: set[str] | None = None,
    exits: ExitLog | None = None,
    agent_transcripts: Mapping[str, TranscriptSource] | None = None,
    agent_running_sids: Mapping[str, set[str]] | None = None,
    skip_agents: frozenset[str] = frozenset(),
) -> RevivalOutcome:
    """One revival pass over the journal and the archive.

    ``transcripts``, ``running_sids`` and ``exits`` are Claude Code's: its
    transcript files, the conversations a live claude is running, and its
    command history. They are consulted for Claude sessions only (#146). A
    session of another agent uses ``agent_transcripts[kind]`` and
    ``agent_running_sids[kind]``; where the caller passes none, its
    transcript reads "unknown" (never "absent", which would archive it as
    unresumable) and nothing is known to be running it.

    ``skip_agents`` names agents whose sessions this pass must not look at:
    no strike, no write, no archive change. The caller uses it when Claude
    Code's login has expired, which says nothing about another agent.
    """
    live = tmux.list_sessions()
    if live is None:
        # F16 tri-state: an unknown tmux liveness must never be treated as
        # "confirmed dead" — that would accumulate a strike (or trigger a
        # give-up archive) against a session that may in fact still be
        # alive. Skip the entire pass rather than guess. The `skipped` flag
        # is what actually makes "can't tell" distinguishable from "nothing
        # to do" for a caller — the three empty lists alone read identical
        # in both cases, so this pass has to say so explicitly.
        return RevivalOutcome([], [], [], skipped=True)
    current_boot = boot_identity.current()
    revived: list[int] = []
    gave_up: list[int] = []
    reset: list[int] = []
    unresumable: list[int] = []
    strike_counts: dict[int, int] = {}
    host_crash_loop: list[int] = []
    running_elsewhere: list[int] = []
    closed: list[int] = []
    exit_times: Mapping[str, float] | None = None

    def _was_exited(action: str, e: Mapping[str, Any]) -> bool:
        # (#167) Read lazily: most passes never get here. Asked only where
        # nothing is running the conversation, so a session left alone above
        # is never closed by an /exit from another copy.
        nonlocal exit_times
        if action not in _ASSUMES_NOT_RUNNING or exits is None or transcripts is None:
            return False
        if not agents.of(e).claude_state_files:
            return False  # the history read is Claude Code's, and so are its ids
        if exit_times is None:
            try:
                exit_times = exits.last_exits()
            except Exception:
                exit_times = {}  # the port promises not to raise; never break the pass
        sid = (e.get("claude") or {}).get("session_id")
        if sid not in exit_times:
            return False
        try:
            last_turn = transcripts.last_turn(sid)
        except Exception:
            return False
        return ended_by_exit(exit_times[sid], last_turn, opened_at(e))

    def _is_running_elsewhere(action: str, e: Mapping[str, Any]) -> bool:
        # An inconclusive process probe arrives as an empty set, so this
        # degrades to reviving, as it did before this check existed. Nothing
        # is written for these sessions: they take no strike, and neither cap
        # can pass a verdict on a conversation that is up.
        if action not in _ASSUMES_NOT_RUNNING:
            return False
        sid = (e.get("claude") or {}).get("session_id")
        kind = agents.kind_of(e)
        if kind == agents.CLAUDE:
            return sid in (running_sids or ())
        # Another agent (#146): its own process list, and the journal. A
        # process crr cannot recognise (a wrapper under another name) is
        # still known to be running when a LIVE entry holds its conversation.
        return (sid in (agent_running_sids or {}).get(kind, ())
                or (kind, sid) in _held_by_a_live_entry())

    live_holders: set[tuple[str, str]] | None = None

    def _held_by_a_live_entry() -> set[tuple[str, str]]:
        nonlocal live_holders
        if live_holders is None:
            live_holders = {
                (agents.kind_of(e), e["claude"]["session_id"])
                for e in entries
                if e.get("claude") is not None
                and classify(e, boot_identity, process_probe) == LIVE}
        return live_holders

    def _tx_probe(e: Mapping[str, Any]) -> "TranscriptProbe | None":
        kind = agents.kind_of(e)
        if kind != agents.CLAUDE:
            source = (agent_transcripts or {}).get(kind)
            if source is None:
                # Never Claude's source: it would CONFIRM this id absent, and
                # the pre-flight archives a confirmed-absent conversation.
                # Unknown where the caller tracks transcripts at all; None
                # (the stampless legacy behaviour) where it tracks none.
                return None if transcripts is None else TranscriptProbe(None, None)
        else:
            source = transcripts
        if source is None:
            return None
        sid = (e.get("claude") or {}).get("session_id")
        if not sid:
            return None
        try:
            return source.probe(sid)
        except Exception:
            # The port promises not to raise; if an adapter does anyway,
            # degrade to "unknown" — never let a probe break the pass.
            return TranscriptProbe(None, None)

    def _spawn_argv(e: Mapping[str, Any]) -> list[str]:
        # crr_bin is injected (composition root resolves it, like
        # remote_control) so core stays pure. When present, wrap the launch
        # so a clean /exit deregisters itself [/exit revival 2026-08-24]; when absent (older
        # callers, tests that don't exercise the hook) fall back to the bare
        # command — the pre-fix behaviour, which degrades safely to "revive
        # again" rather than emitting a broken script.
        argv = revival_argv(e, remote_control=remote_control_enabled)
        return exit_hook_argv(argv, crr_bin) if crr_bin else argv

    # 1. Active crashed-with-claude entries.
    for entry in entries:
        if entry.get("claude") is None:
            continue
        if agents.kind_of(entry) in skip_agents:
            continue
        state = classify(entry, boot_identity, process_probe)
        if state == LIVE:
            # A running revival is re-keyed onto its pane pid (#58), so it
            # classifies LIVE and never reaches _decide below: this is the only
            # place its counters can clear while it runs (#190).
            cleared = _cleared_running_revival(
                entry, live, now, _tx_probe, attached or set(), host_death_stable_seconds)
            if cleared is not None:
                store.write(cleared)
                reset.append(entry["pid"])
            continue
        if state != CRASHED:
            continue
        # `close` arms a flag the SHIM's repair loop consumes; the shim then
        # deregisters, and THAT is what stops this sweep. A tmux-revived
        # claude has no shim (#58), so nothing consumed the flag and the
        # next pass revived the very conversation the user just closed.
        # Honour it here: archive terminally, delist, and clear the flag so
        # it cannot linger onto a recycled pid.
        #
        # A stale flag from a previous boot (recycled pid) must NOT be
        # honored — it would archive the wrong session (#98). Clear it and
        # fall through to normal revival. Legacy flags (no boot_id) are
        # honored to avoid breaking pre-upgrade state.
        if flags is not None:
            armed = flags.read(entry["pid"])
            if armed is not None and armed[0] == "close":
                flag_boot = armed[2] if len(armed) > 2 else None
                if flag_boot is not None and not same_boot(flag_boot, current_boot):
                    flags.clear(entry["pid"])
                else:
                    archive.archive(entry, "closed", now)
                    store.remove(entry["pid"])
                    flags.clear(entry["pid"])
                    continue
        tx = _tx_probe(entry)
        action, updated, name = _decide(entry, live, max_strikes, now,
                                        tx=tx, attached=attached,
                                        current_boot=current_boot,
                                        max_host_deaths=max_host_deaths,
                                        host_death_stable_seconds=host_death_stable_seconds)
        pid = entry["pid"]
        if _is_running_elsewhere(action, entry):
            running_elsewhere.append(pid)
        elif _was_exited(action, entry):
            # The user ended it. Terminal, same shape as the close flag above,
            # including the flag: a Kick armed before the /exit mustn't linger.
            archive.archive(entry, EXITED, now)
            store.remove(pid)
            if flags is not None:
                flags.clear(pid)
            closed.append(pid)
        elif action == "hold":
            pass  # alive but frozen: strikes kept, nothing written
        elif action == "reset-nochange":
            # Already parked and healthy — but possibly never journaled under
            # its live pid (every session revived before #58 is in this
            # state). Adopt it now rather than waiting for a re-revival.
            _rekey_onto_live_pid(store, tmux, boot_identity, entry, name, now)
            reset.append(pid)
        elif action == "reset":
            store.write(updated)
            _rekey_onto_live_pid(store, tmux, boot_identity, updated, name, now)
            reset.append(pid)
        elif action == "give_up":
            # Terminal home: preserve in the archive, drop from active.
            archive.archive(entry, "gave-up", now)
            store.remove(pid)
            gave_up.append(pid)
        elif action == "host_crash_loop":
            # Same shape as give-up, its own lineage (#147): parked until a
            # human restores it, never revived into the loop by this pass.
            archive.archive(entry, HOST_CRASH_LOOP, now)
            store.remove(pid)
            host_crash_loop.append(pid)
        elif action == "revive" and tx is not None and tx.exists is False:
            # Pre-flight: a CONFIRMED-absent transcript can never resume —
            # reviving it spawns a claude that dies (or wedges) every boot,
            # forever (the `claude rc` zombie class, spec 2026-08-29).
            # Terminal home, same shape as give-up. Only a confirmed False
            # gates; unknown (None) falls through and revives.
            archive.archive(entry, "unresumable", now)
            store.remove(pid)
            unresumable.append(pid)
        else:  # revive
            tmux.new_detached_session(name, entry["cwd"], _spawn_argv(entry))
            live.add(name)  # dedupe within the pass: a shared sid is now "live"
            store.write(updated)
            # The spawn just created the process crr must be able to Kick;
            # put the journal on it before the pass ends (#58).
            _rekey_onto_live_pid(store, tmux, boot_identity, updated, name, now)
            # An armed `relaunch` flag means a human pressed Kick and the
            # shim never consumed it — i.e. a tmux-parked session with no
            # shim (#58). That is the one revival that was ASKED for, so it
            # is the one that gets a tab: Kick means "restart it and put it
            # in front of me" (#62). A crash-driven revival carries no flag
            # and stays tabless — 13 of those fire at boot on the reporting
            # host. Best-effort: the revival is already durable, so a
            # spawner failure costs the tab, never the conversation.
            if flags is not None and tab_spawner is not None:
                armed = flags.read(pid)
                if armed is not None and armed[0] == "relaunch":
                    flag_boot = armed[2] if len(armed) > 2 else None
                    if flag_boot is not None and not same_boot(flag_boot, current_boot):
                        flags.clear(pid)
                    else:
                        _try_open_tab(tab_spawner, name, tab_health,
                                      now=now, boot_id=boot_identity.current(),
                                      tmux=tmux)
                        flags.clear(pid)
            revived.append(pid)
            strike_counts[pid] = updated["revive_strikes"]

    # 2. Archived records awaiting revival (skip the terminal ones: 'gave-up'
    #    is abandoned for good, 'untracked' (formerly 'detmuxed' — terminology
    #    change: detmux -> untrack; both spellings are terminal here, the old
    #    one kept for pre-rename records) has been re-homed to a visible
    #    tab under the user's manual ownership — reviving it here would
    #    resurrect the conversation the moment the user exits claude in that
    #    tab, exactly what untrack's delist is meant to prevent — 'untmuxed'
    #    is the same terminality one step further (the tab runs a bare
    #    `claude --resume`, no tmux wrapper left at all — reviving it would
    #    both resurrect the conversation and contradict the tmux session
    #    ops.untmux deliberately killed) — and 'dismissed' is the user's
    #    explicit "clean up without restoring"; reviving it would un-dismiss
    #    their decision. 'host-crash-loop' (#147) waits for a human: the
    #    host kept dying under its revivals, and only a person can tell a
    #    stable host from the next round of the loop. The two 'superseded-*'
    #    reasons stay revivable on purpose: their archives exist to preserve
    #    revival data.)
    def _promote(record: dict, to_journal: Mapping[str, Any], name: str,
                 *, keep_in_archive: bool) -> None:
        # (#101) A revived archive record belongs in the journal: that is
        # where the dashboard and the rescue prompt look. The move is refused
        # when there is no slot to take — the pane pid is unknown AND the
        # archived pid belongs to another shell, which for
        # superseded-on-register is the shell that superseded it. Then
        # ``keep_in_archive`` writes the new state onto the record instead, so
        # a strike (or a cleared one) is never lost with the refusal: a
        # record left as it was is revived again at the same count on every
        # pass, and the give-up guard never engages.
        if _journal_from_archive(store, tmux, boot_identity, to_journal, name, now):
            sid = (to_journal.get("claude") or {}).get("session_id")
            if sid:
                archive.remove(sid)
        elif keep_in_archive:
            record["entry"] = dict(to_journal)
            archive.write(record)

    for record in archive.scan().records:
        if record["reason"] in TERMINAL_ARCHIVE_REASONS:
            continue
        entry = record["entry"]
        if agents.kind_of(entry) in skip_agents:
            continue
        tx = _tx_probe(entry)
        action, updated, name = _decide(entry, live, max_strikes, now,
                                        tx=tx, attached=attached,
                                        current_boot=current_boot,
                                        max_host_deaths=max_host_deaths,
                                        host_death_stable_seconds=host_death_stable_seconds)
        pid = entry["pid"]
        if _is_running_elsewhere(action, entry):
            running_elsewhere.append(pid)
        elif _was_exited(action, entry):
            # A v3 reason: restamp, or an older record is refused.
            record["reason"] = EXITED
            record["v"] = contracts.ARCHIVE_CONTRACT_VERSION
            archive.write(record)
            closed.append(pid)
        elif action == "hold":
            # Alive but frozen: the strikes are kept. It is still alive in
            # tmux, though, so it still gets its journal entry — unchanged.
            _promote(record, entry, name, keep_in_archive=False)
        elif action == "reset-nochange":
            _promote(record, entry, name, keep_in_archive=False)
            reset.append(pid)
        elif action == "reset":
            _promote(record, updated, name, keep_in_archive=True)
            reset.append(pid)
        elif action == "give_up":
            record["reason"] = "gave-up"
            archive.write(record)
            gave_up.append(pid)
        elif action == "host_crash_loop":
            # A v2-only reason: restamp, or an older record is refused.
            record["reason"] = HOST_CRASH_LOOP
            record["v"] = contracts.ARCHIVE_CONTRACT_VERSION
            archive.write(record)
            host_crash_loop.append(pid)
        elif action == "revive" and tx is not None and tx.exists is False:
            # Pre-flight, archive flavor: rewrite the record's reason in
            # place — it stays preserved but stops being a candidate.
            record["reason"] = "unresumable"
            archive.write(record)
            unresumable.append(pid)
        else:  # revive
            tmux.new_detached_session(name, entry["cwd"], _spawn_argv(entry))
            live.add(name)  # dedupe within the pass (shared sid)
            _promote(record, updated, name, keep_in_archive=True)
            revived.append(pid)
            strike_counts[pid] = updated["revive_strikes"]

    return RevivalOutcome(revived, gave_up, reset,
                          unresumable=unresumable, strike_counts=strike_counts,
                          host_crash_loop=host_crash_loop,
                          running_elsewhere=running_elsewhere, closed=closed)
