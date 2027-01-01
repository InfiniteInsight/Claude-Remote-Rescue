"""Session operations — the single classifier-gated home.

reopen / dismiss / remove orchestration lives here, not in the CLI, so the
CLI handlers and the web POST endpoint call the *same* implementation. A
gate that drifts between the two surfaces is exactly the recycled-pid
hazard the DESIGN warns about (every destructive op gates on the
classifier, never bare pid-existence).

Pure core: takes the journal/archive stores and the BootIdentity/
ProcessProbe/TmuxSpawner ports, so it is fully testable with fakes.
kick/close (which signal live processes) live here too, gated the same way.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Mapping, NamedTuple

from crr.core import agents
from crr.core import contracts
from crr.core import tab_health as tab_health_module
from crr.core.archive import ArchiveStore
from crr.core.classifier import CRASHED, GHOST, LIVE, classify
from crr.core import journal as journal_module
from crr.core.journal import JournalStore
from crr.core.ports import BootIdentity, ProcessProbe, TabSpawner, TabSpawnTimeout, TmuxSpawner
from crr.core.reviver import (
    HOST_CRASH_LOOP,
    TERMINAL_ARCHIVE_REASONS,
    attach_argv,
    forward_title as _forward_title,
    exit_hook_argv,
    resolved_session_name,
    revival_argv,
)

if TYPE_CHECKING:
    from crr.core.flags import FlagStore
    from crr.core.ports import ProcessController
    from crr.core.tab_health import TabHealthStore


class OpResult(NamedTuple):
    ok: bool
    message: str
    # The op did what it was asked, but not everything the user clicked for.
    # Today's only case: a revival that produced no visible tab on a host that
    # HAS tabs. The session is alive and attachable, so ok stays True — but
    # "reopen" means "put it in front of me", and a caller that renders this
    # as a plain success is lying by omission ([user request, 2026-08-09]).
    # Defaulted so every other op constructs OpResult(ok, message) unchanged.
    degraded: bool = False


def _launch_confirmed(tab_spawner: object) -> bool:
    """Whether the spawner's most recent launch is a VERIFIED success.

    Tier 1 (an exec that returned 0) has no such attribute at all — its
    exit code IS the confirmation — so ``True`` is the correct default for
    any spawner that doesn't track this (also every macOS/Linux spawner).
    Only a spawner that explicitly reports ``False`` fired a fire-and-forget
    ``Start-Process`` it could not verify landed (tiers 2/3). Message-only:
    per the spec's bolded constraint ("do not let a fire-and-forget launch
    masquerade as a verified success"), callers use this to word the
    success message honestly — never to flip ``ok``/``degraded``, which
    rescue-check reads to decide whether to disable the spawner for the
    rest of its pass (finding 5, 2026-08-29 review).
    """
    return getattr(tab_spawner, "last_confirmed", True)


def remove(store: JournalStore, archive: ArchiveStore, pid: int,
           now: str) -> OpResult:
    """Delist a session — archive it first if it carries a claude entry."""
    try:
        entry = store.read(pid)
    except (KeyError, contracts.ContractError):
        pass  # already gone or corrupt — still delist
    else:
        if entry.get("claude") is not None:
            archive.archive(entry, "dismissed", now)
    store.remove(pid)
    return OpResult(True, f"removed {pid}")


def dismiss(
    store: JournalStore,
    archive: ArchiveStore,
    boot: BootIdentity,
    probe: ProcessProbe,
    pid: int,
    now: str,
) -> OpResult:
    """Clean up a CRASHED session: archive a claude-bearing one, then delist."""
    try:
        entry = store.read(pid)
    except (KeyError, contracts.ContractError):
        return OpResult(False, f"no session {pid}")
    state = classify(entry, boot, probe)
    if state != CRASHED:
        return OpResult(False, f"session {pid} is {state}, not crashed — refusing")
    if entry.get("claude") is not None:
        archive.archive(entry, "dismissed", now)
    store.remove(pid)
    return OpResult(True, f"dismissed {pid}")


def _revival_spawn_argv(entry, *, remote_control: bool, crr_bin: str | None) -> list[str]:
    """The word-form argv for a detached-tmux revival, exit-hook-wrapped.

    A reopen-spawned session, exactly like a boot-revived one, runs in tmux
    with no shell — so a clean /exit would leave it looking crashed and the
    reviver would resurrect it [/exit revival 2026-08-24]. Wrap the launch so a clean exit
    deregisters itself. crr_bin is injected (the composition root resolves
    it); None falls back to the bare command (older callers/tests), which
    degrades safely to "revive again" rather than a broken script."""
    argv = revival_argv(entry, remote_control=remote_control)
    return exit_hook_argv(argv, crr_bin) if crr_bin else argv


def reopen(
    store: JournalStore,
    archive: ArchiveStore,
    tmux: TmuxSpawner,
    controller: "ProcessController",
    flags: "FlagStore",
    boot: BootIdentity,
    probe: ProcessProbe,
    pid: int,
    now: str,
    *,
    grace: float,
    remote_control: bool,
    tab_spawner: TabSpawner | None = None,
    # Whether THIS host has a concept of visible tabs at all. Selecting the
    # adapter is crr.cli's job, so the discrimination between "headless, tabs
    # were never possible" and "tab-capable host, the tab did not appear"
    # arrives as a plain bool rather than core learning what WSL is.
    tabs_expected: bool = False,
    crr_bin: str | None = None,
    tab_health: "TabHealthStore | None" = None,
    restart: bool = True,
    tab_unavailable_reason: str = "",
) -> OpResult:
    """Revive a session on demand, dispatching on the classifier state.

    ``restart`` matters for LIVE and GHOST sessions. True (the dashboard's
    and ``crr reopen``'s Reopen) restarts claude, so a flag toggled on the
    dashboard takes effect (#117), and rescues a ghost as below. False (the
    login restore, ``crr rescue-check``) never kills, signals or archives
    anything: it only opens a tab (#189).

    - CRASHED: the original no-strike-accounting revival — spawn (or note
      already-running), unchanged.
    - GHOST, ``restart=False``: open a tab on the entry's tmux_session if
      it is running, and do nothing else; otherwise refused, entry
      untouched. A GHOST can be a misreading: ``has_controlling_tty``
      answers "no tty" when ``ps`` times out, so a healthy session can
      classify GHOST at login, and the rescue below would kill it.
    - GHOST, ``restart=True``: [user request 2026-07-30] the mobile rescue
      path. Close on a ghost destroys revival data (the wrapper's close branch runs
      claude-exit -> claude=None -> deregister), and there is otherwise no
      way from a phone to get a ghost's conversation into tmux. Close-flag
      the orphan wrapper so it exits its shell instead of silently
      auto-resuming (the no-tty->resume rule would otherwise spawn a
      duplicate claude on the same sid), kill claude's group(s), archive
      the entry as ``"ghost-restored"`` *before* any spawn attempt (so
      revival data survives every later failure), delist it, then spawn
      the detached tmux revival. See ``_reopen_ghost`` for the full
      kill-first-then-preserve-then-spawn ordering and its safety
      rationale.
    - LIVE with a live tmux_session, ``restart=True``: kill the tmux
      session, spawn a fresh one resuming the same conversation with the
      current flags, then open a tab on it. No archive, no flag. Subsumes
      the PARKED path: any live session with a tmux home gets a tab.
    - LIVE with a live tmux_session, ``restart=False``: open a tab on the
      session as it is. No kill, no spawn, no archive, no journal write.
    - LIVE without a live tmux_session, ``restart=True``: signal claude to
      restart in place, as kick does (relaunch flag armed first).
    - LIVE without a live tmux_session, ``restart=False``: refused, and
      claude is left running. There is no tmux session to attach a tab to.
      (One branch serves both restart=False cases, LIVE and GHOST.)

    Revival always lands in a detached tmux session first (durable), then a
    visible tab attaches to it. The tab is part of what "reopen" means, not a
    garnish: when ``tabs_expected`` and no tab appears, the result is marked
    ``degraded`` so callers can say so ([user request, 2026-08-09]). ``ok``
    still stays True — the session is alive and attachable, and claiming
    otherwise would send the user hunting for a session that is right there.
    """
    try:
        entry = store.read(pid)
    except (KeyError, contracts.ContractError):
        return OpResult(False, f"no session {pid}")
    if entry.get("claude") is None:
        return OpResult(False, f"session {pid} has no claude session to resume")
    state = classify(entry, boot, probe)

    # F16 tri-state: resolve liveness ONCE, before any destructive step —
    # the GHOST branch kills + archives before it would otherwise learn
    # whether the target tmux session already exists, and a kill can't be
    # undone, so an unknown state must refuse here rather than mid-branch.
    live = tmux.list_sessions()
    if live is None:
        return OpResult(False, f"reopen {pid}: cannot determine tmux state — is tmux responding?")

    if not restart and state in (LIVE, GHOST):
        # Tab only, whatever the classifier says: a `ps` timeout reads as "no
        # tty", so a healthy session can classify GHOST at login (#189).
        name = entry.get("tmux_session")
        if not (name and name in live):
            return OpResult(False, f"session {pid} has no running tmux session to open "
                                   "a tab on — left it running")
        suffix, landed = _open_tab(tab_spawner, name, tab_health=tab_health,
                                    unavailable_reason=tab_unavailable_reason,
                                    now=now, boot_id=boot.current(), tmux=tmux)
        return OpResult(True, f"already running as {name}" + suffix,
                        degraded=tabs_expected and not landed)

    if state == LIVE:
        name = entry.get("tmux_session")
        if name and name in live:
            try:
                tmux.kill_session(name)
            except Exception as exc:
                return OpResult(False, f"reopen {pid}: failed to kill tmux session {name}: {exc}")
            tmux.new_detached_session(
                name, entry["cwd"],
                _revival_spawn_argv(entry, remote_control=remote_control, crr_bin=crr_bin),
            )
            entry["updated"] = now
            store.write(entry)
            suffix, landed = _open_tab(tab_spawner, name, tab_health=tab_health,
                                        unavailable_reason=tab_unavailable_reason,
                                        now=now, boot_id=boot.current(), tmux=tmux)
            return OpResult(True, f"restarted {name}" + suffix,
                            degraded=tabs_expected and not landed)
        # LIVE without tmux: signal claude to restart (same as kick),
        # threading skip_permissions through the flag so the shim picks it up.
        groups = _agent_groups(controller, entry, pid)
        if not groups:
            return OpResult(False, _no_agent_group(probe, entry, pid))
        skip_perms = entry["claude"].get("skip_permissions", False)
        flags.arm_relaunch(pid, entry["claude"]["session_id"],
                           boot_id=boot.current(), skip_permissions=skip_perms)
        landed, errors = _signal_groups(controller, groups, grace)
        if landed == 0:
            flags.clear(pid)
            return OpResult(False, f"reopen {pid} failed to signal: {'; '.join(errors)}")
        suffix = (f" ({len(errors)} group(s) failed: {'; '.join(errors)})"
                  if errors else "")
        return OpResult(True, f"restarted {pid} (resuming the same conversation){suffix}")

    if state == GHOST:
        return _reopen_ghost(
            store, archive, tmux, controller, flags, boot, entry, pid, now,
            live=live, grace=grace, remote_control=remote_control, tab_spawner=tab_spawner,
            tabs_expected=tabs_expected, crr_bin=crr_bin, tab_health=tab_health,
            tab_unavailable_reason=tab_unavailable_reason,
        )

    # CRASHED — original path, unchanged.
    name = resolved_session_name(entry)
    if name in live:
        base = f"already running as {name}"
    else:
        tmux.new_detached_session(
            name, entry["cwd"],
            _revival_spawn_argv(entry, remote_control=remote_control, crr_bin=crr_bin),
        )
        entry["tmux_session"] = name
        entry["updated"] = now
        store.write(entry)
        base = f"reopened {pid} as {name}"
    suffix, landed = _open_tab(tab_spawner, name, tab_health=tab_health,
                                unavailable_reason=tab_unavailable_reason,
                                now=now, boot_id=boot.current(), tmux=tmux)
    return OpResult(True, base + suffix, degraded=tabs_expected and not landed)


def _reopen_ghost(
    store: JournalStore,
    archive: ArchiveStore,
    tmux: TmuxSpawner,
    controller: "ProcessController",
    flags: "FlagStore",
    boot: BootIdentity,
    entry: dict,
    pid: int,
    now: str,
    *,
    live: set[str],
    grace: float,
    remote_control: bool,
    tab_spawner: TabSpawner | None,
    tabs_expected: bool,
    crr_bin: str | None = None,
    tab_health: "TabHealthStore | None" = None,
    tab_unavailable_reason: str = "",
) -> OpResult:
    """The GHOST branch of ``reopen`` (see its docstring for the "why").

    ``live`` is the tmux liveness snapshot ``reopen`` already resolved
    (and confirmed non-None) before dispatching here — this branch commits
    irreversible steps (kill, archive) before it would otherwise learn
    whether the target session already exists, so the None-liveness
    refusal has to happen in the caller, not here.

    Ordering, each choice load-bearing:

    1. Kill first. If claude groups exist, arm the close flag then signal
       them with the same landed/errors accounting as kick/close — if NO
       kill lands, the flag is rolled back and the op fails with the entry
       untouched (a flag must survive only when a kill actually landed).
       If no groups exist claude is already dead: no flag, nothing to kill
       (never arm a flag without a landing kill). Killing before archiving
       means a kill failure leaves nothing archived to roll back.
    2. Preserve second, before any spawn attempt: archive the entry with
       reason ``"ghost-restored"`` and ``tmux_session`` set to
       ``resolved_session_name(entry)``, then delist it. This makes the archive
       record durable before the spawn is ever attempted, so a spawn
       failure can never lose the conversation.
    3. Spawn last (kill-first ordering avoids two claudes sharing a sid). A
       spawn failure is reported honestly, but the op still succeeds at
       preservation: the ``"ghost-restored"`` archive record is a revival
       candidate for the watchdog (not in the reviver's terminal-reasons
       skip tuple), so it is revived within one pass regardless.
    """
    # A tmux-parked entry's claude sits in the reviver's `sh -c` wrapper's own
    # group (no job control, [/exit revival 2026-08-24]) — opt in so the kill-first ordering can
    # actually find and signal it, or a respawn would race a still-live claude.
    groups = _agent_groups(controller, entry, pid,
                           include_shell_group=bool(entry.get("tmux_session")))
    kill_suffix = ""
    if groups:
        flags.arm_close(pid, boot_id=boot.current())
        landed, errors = _signal_groups(controller, groups, grace)
        if landed == 0:
            flags.clear(pid)  # no kill landed -> the flag must not linger
            return OpResult(False, f"reopen {pid} failed to signal: {'; '.join(errors)}")
        if errors:
            kill_suffix = f" ({len(errors)} claude group(s) failed to signal: {'; '.join(errors)})"

    name = resolved_session_name(entry)
    entry["tmux_session"] = name
    archive.archive(entry, "ghost-restored", now)
    store.remove(pid)

    if name in live:
        suffix, landed = _open_tab(tab_spawner, name, tab_health=tab_health,
                                    unavailable_reason=tab_unavailable_reason,
                                    now=now, boot_id=boot.current(), tmux=tmux)
        return OpResult(
            True, f"restored {pid}'s conversation as {name} (already running){kill_suffix}"
            + suffix, degraded=tabs_expected and not landed
        )
    try:
        tmux.new_detached_session(
            name, entry["cwd"],
            _revival_spawn_argv(entry, remote_control=remote_control, crr_bin=crr_bin),
        )
    except Exception as exc:  # adapter subprocess failure
        return OpResult(
            True,
            f"restored {pid}'s conversation to the archive as ghost-restored, but the "
            f"tmux spawn failed ({exc}) — the watchdog will revive it on its next "
            f"pass{kill_suffix}",
            # Neither a tmux session nor a tab: the conversation is preserved,
            # but nothing the user clicked for actually happened. Not gated on
            # tabs_expected — a missing tmux session matters on every host,
            # headless included, and this must not be the one outcome that
            # still reads as plain success now that lesser ones don't.
            degraded=True,
        )
    suffix, landed = _open_tab(tab_spawner, name, tab_health=tab_health,
                                unavailable_reason=tab_unavailable_reason,
                                now=now, boot_id=boot.current(), tmux=tmux)
    return OpResult(
        True, f"restored {pid}'s conversation into detached tmux as {name}{kill_suffix}"
        + suffix, degraded=tabs_expected and not landed
    )


def _agent_groups(controller: "ProcessController", entry: Mapping[str, Any], pid: int,
                  **kwargs: bool) -> list[int]:
    """The process groups to signal for ``entry``'s OWN agent under ``pid``.

    A Claude session asks ``claude_groups`` exactly as before. Any other
    agent asks ``agent_groups`` with its kind, and a controller that has no
    such method finds nothing: a claude running under the same shell is not
    this session's process and must never be signalled for it (#146).
    """
    kind = agents.kind_of(entry)
    if kind == agents.CLAUDE:
        return controller.claude_groups(pid, **kwargs)
    finder = getattr(controller, "agent_groups", None)
    if finder is None:
        return []
    return finder(pid, kind, **kwargs)


def _no_agent_group(probe: ProcessProbe, entry: Mapping[str, Any], pid: int) -> str:
    """Why there is no process group to signal for ``entry`` (any agent)."""
    agent = agents.of(entry)
    if agent.kind == agents.CLAUDE:
        return _no_claude_group(probe, pid)
    return (f"session {pid}: no running {agent.binary} process found under its shell "
            f"(crr looks for a command named {agent.binary}; one started through a "
            "wrapper under another name is not recognised) — end it in its own terminal")


def _no_claude_group(probe: ProcessProbe, pid: int) -> str:
    """Why there is no claude group to signal under ``pid``.

    Usually there is no claude. But a claude that shares a LIVE shell's own
    process group (one started without job control, #184) is running, and
    the only group signal that reaches it would also kill the user's shell,
    which crr never does. Reporting "no running claude process found" for
    it would be false, and it is what autokick now records when it detects
    such a session but cannot restart it.
    """
    if probe.claude_pids([pid]).get(pid):
        return (f"session {pid}: claude is running in the shell's own process group, "
                "and crr won't signal that group because it would kill the shell — "
                "exit claude in that terminal and resume it")
    return f"session {pid}: no running claude process found"


def close(
    store: JournalStore,
    controller: "ProcessController",
    flags: "FlagStore",
    boot: BootIdentity,
    probe: ProcessProbe,
    pid: int,
    *,
    grace: float,
) -> OpResult:
    """End a LIVE/GHOST session (remote `exit`): arm the close flag, then
    SIGTERM each claude group (escalating to SIGKILL after the grace window).
    The wrapper (repair loop) sees the close flag and exits the shell, so the
    terminal closes and the card clears. The flag survives whenever at least
    one group kill lands — a partial failure across several claude groups
    must not roll back a flag whose claude is already gone; it is rolled
    back only when every kill fails."""
    try:
        entry = store.read(pid)
    except (KeyError, contracts.ContractError):
        return OpResult(False, f"no session {pid}")
    state = classify(entry, boot, probe)
    if state == CRASHED:
        return OpResult(False, f"session {pid} is crashed, not running — refusing")
    # Parked-wrapper opt-in, same as kick/reopen: a tmux-parked session's
    # claude shares the reviver's `sh -c` wrapper's group [/exit revival 2026-08-24], so remote
    # exit must be allowed to find it there.
    groups = _agent_groups(controller, entry, pid,
                           include_shell_group=bool(entry.get("tmux_session")))
    if not groups:
        return OpResult(False, _no_agent_group(probe, entry, pid))
    flags.arm_close(pid, boot_id=boot.current())
    landed, errors = _signal_groups(controller, groups, grace)
    if landed == 0:
        flags.clear(pid)  # no kill landed -> the flag must not linger
        return OpResult(False, f"close {pid} failed to signal: {'; '.join(errors)}")
    suffix = f" ({len(errors)} claude group(s) failed to signal: {'; '.join(errors)})" if errors else ""
    return OpResult(True, f"closed {pid}{suffix}")


def kick(
    store: JournalStore,
    controller: "ProcessController",
    flags: "FlagStore",
    boot: BootIdentity,
    probe: ProcessProbe,
    pid: int,
    *,
    grace: float,
) -> OpResult:
    """Restart claude in place on the same conversation: arm the relaunch
    flag, then SIGTERM/grace/SIGKILL each claude group. The flag survives
    whenever at least one group kill lands — a partial failure across
    several claude groups must not roll back a flag whose claude is already
    gone; it is rolled back only when every kill fails, so the shim never
    resumes a kick that did not happen."""
    try:
        entry = store.read(pid)
    except (KeyError, contracts.ContractError):
        return OpResult(False, f"no session {pid}")
    if entry.get("claude") is None:
        return OpResult(False, f"session {pid} has no claude session to relaunch")
    state = classify(entry, boot, probe)
    if state == CRASHED:
        return OpResult(False, f"session {pid} is crashed, not running — use reopen")
    # A tmux-parked entry's pane process is the reviver's `sh -c` exit-hook
    # wrapper [/exit revival 2026-08-24], which runs no job control — its claude child sits in the
    # wrapper's own group, so claude_groups must be allowed to return that
    # group. This is safe ONLY because the wrapper is disposable, never a
    # user's shell; a live shim shell (no tmux_session) never opts in.
    parked = bool(entry.get("tmux_session"))
    groups = _agent_groups(controller, entry, pid, include_shell_group=parked)
    if not groups:
        return OpResult(False, _no_agent_group(probe, entry, pid))
    flags.arm_relaunch(pid, entry["claude"]["session_id"], boot_id=boot.current(),
                       skip_permissions=entry["claude"].get("skip_permissions", False))
    landed, errors = _signal_groups(controller, groups, grace)
    if landed == 0:
        flags.clear(pid)  # no kill landed -> the flag must not linger
        return OpResult(False, f"kick {pid} failed to signal: {'; '.join(errors)}")
    suffix = f" ({len(errors)} claude group(s) failed to signal: {'; '.join(errors)})" if errors else ""
    return OpResult(True, f"kicked {pid} (resuming the same conversation){suffix}")


def detmux(
    store: JournalStore,
    archive: ArchiveStore,
    tmux: TmuxSpawner,
    boot: BootIdentity,
    probe: ProcessProbe,
    pid: int,
    now: str,
    *,
    tab_spawner: TabSpawner | None,
    tab_health: "TabHealthStore | None" = None,
    tab_unavailable_reason: str = "",
) -> OpResult:
    """Re-home a revived (detached-tmux) session into a visible tab.

    Classifier-gated like every other session op here (DESIGN: all session
    ops are classifier-gated) — a card can carry ``tmux_session`` while
    being LIVE (same-boot pid preservation across a same-boot restart), and
    detmux must refuse that rather than archive+delist a live shell out of
    crr's management.

    Opens a tab attached to the stored ``tmux_session`` name, then takes
    the entry out of crr's management entirely (archive + delist) rather
    than merely clearing the field. ``tmux_session`` is owned by the
    reviver: its reset branch would re-park a cleared field within one
    watchdog pass, and would later resurrect the conversation once the
    user exits claude in the attached tab. Delisting removes the entry
    from the reviver's domain for good; archiving (mirroring ``dismiss``)
    keeps provenance for any entry that still carries a claude session.

    Liveness of the tmux session itself comes from tmux, never the stored
    field (reviver lesson). Unlike reopen — where the tab is a best-effort
    convenience on an already-durable revival — the tab IS this operation:
    no spawner is a refusal, and a spawn failure leaves the bookkeeping
    untouched so the card keeps offering the button.
    """
    try:
        entry = store.read(pid)
    except (KeyError, contracts.ContractError):
        return OpResult(False, f"no session {pid}")
    state = classify(entry, boot, probe)
    name = entry.get("tmux_session")
    if not name:
        return OpResult(False, f"session {pid} is not tmux-parked")
    live = tmux.list_sessions()
    if live is None:
        return OpResult(False, f"detmux {pid}: cannot determine tmux state — is tmux responding?")
    if name not in live:
        return OpResult(False, f"tmux session {name} is gone")
    # PARKED, not CRASHED (#58). CRASHED was only ever standing in for
    # "parked in tmux" — before the journal was re-keyed onto the revived
    # claude, a parked entry's pid was always the dead shell. Now it is the
    # live pane process, so refusing on liveness would make this op unusable
    # on exactly the sessions it exists for.
    #
    # But liveness alone must not be dropped: [bug 2026-07-29] a live SHELL
    # that inherited this tmux_session via same-boot pid preservation must
    # still be refused, or it gets archived+delisted out of crr management.
    # The exact discriminator is whether the journaled pid IS the process
    # running in that session — true for a re-keyed parked entry, false for
    # a shell wearing an inherited name.
    if state != CRASHED and tmux.session_pid(name) != pid:
        return OpResult(False, f"session {pid} is {state}, not parked — refusing "
                               "(detmux re-homes revived sessions only)")
    if tab_spawner is None:
        return OpResult(False, _no_spawner_message(tab_unavailable_reason))
    _forward_title(tmux, name)
    try:
        tab_spawner.open_tab(attach_argv(name))
    except TabSpawnTimeout as exc:
        # A timeout's fate is unknown (#53) — never record it, or a spawn
        # whose outcome we cannot confirm would persist as bit-for-bit
        # identical to a genuine success. Same message as the generic
        # failure branch below (unchanged in substance from before this
        # dedicated clause existed); only the recording behavior differs.
        return OpResult(False, f"detmux {pid} failed to open a tab: {exc}")
    except Exception as exc:  # adapter subprocess/osascript failure
        tab_health_module.record_from_spawner(tab_health, tab_spawner, now=now,
                                               boot_id=boot.current(), error=exc)
        return OpResult(False, f"detmux {pid} failed to open a tab: {exc}")
    tab_health_module.record_from_spawner(tab_health, tab_spawner, now=now, boot_id=boot.current())
    if entry.get("claude") is not None:
        # Terminology: detmux -> untrack (dashboard/CLI); "detmuxed" stays a
        # valid archive reason for pre-rename records, but new archives use
        # the current name.
        archive.archive(entry, "untracked", now)
    store.remove(pid)
    if _launch_confirmed(tab_spawner):
        return OpResult(True, f"de-tmuxed {pid}: attached {name} in a tab; crr no longer manages it")
    # Finding 5: tiers 2/3's Start-Process exit proves the launch, not the
    # tab — say so rather than claiming a verified attach. ok stays True.
    return OpResult(
        True,
        f"de-tmuxed {pid}: launch requested — could not confirm {name} opened; "
        f"if none appears: tmux attach -t {name}; crr no longer manages it",
    )


# fish runs a ``-C`` command before it enables job control, so without this
# claude lands in fish's own process group: autokick (which matches the
# state-file pid against claude's GROUP) reads the session as "unknown", and
# kick finds "no running claude process" because it never signals the
# shell's group (#177). Turning job control on first gives claude its own
# foreground group, exactly as when the user types the command.
FISH_OWN_JOB_GROUP = "status job-control full; "


def tracked_resume_argv(entry: Mapping[str, Any]) -> list[str]:
    """Argv that resumes this conversation inside a crr-shimmed INTERACTIVE
    shell, so the new shell self-registers and crr tracks the session again
    as a plain (non-tmux) window (#33).

    It runs ``claude --resume <sid>`` as the shim's own ``claude`` *function*
    — defined when the interactive shell sources the shim from its rc — NOT
    ``command claude``. That is what makes the difference: the function fires
    ``claude-resume`` (which journals the sid onto the freshly-registered
    shell pid) and injects the remote-control args itself, so nothing needs
    to be baked in here. Contrast ``revival_argv``, which is a *bare* claude
    for a tmux pane that has no shim to register it.

    Per shell, only the window's afterlife differs (the tracking is
    identical): fish stays interactive after the command (``-i -C``);
    bash/zsh run it in an interactive shell (``-i -c``) that sources their rc
    — the shim — but exits when claude does. fish is the supported host; an
    unknown/filler shell falls back to bash rather than exec a shell named
    ``""``.
    """
    shell = entry.get("shell") or "bash"
    # The entry's own agent's resume command (#146); for Claude Code the
    # same words as ever: `claude --resume <sid>` and, when the journal says
    # so, ` --dangerously-skip-permissions`.
    command = agents.tracked_command(entry)
    if shell == "fish":
        return ["fish", "-i", "-C", FISH_OWN_JOB_GROUP + command]
    if shell not in ("bash", "zsh"):
        shell = "bash"
    return [shell, "-i", "-c", command]


def untmux(
    store: JournalStore,
    archive: ArchiveStore,
    tmux: TmuxSpawner,
    boot: BootIdentity,
    probe: ProcessProbe,
    pid: int,
    now: str,
    *,
    tab_spawner: TabSpawner | None,
    tab_health: "TabHealthStore | None" = None,
    tab_unavailable_reason: str = "",
) -> OpResult:
    """Un-tmux a parked session: kill the tmux wrapper and relaunch the
    conversation in a crr-shimmed interactive shell — a plain window that
    crr STILL tracks (#33), because the shell self-registers on start.

    The honest counterpart to ``detmux`` (which only re-homes into a tab
    that still runs tmux underneath — see its docstring). Same gates, same
    order: entry -> classify == CRASHED -> tmux_session set -> the named
    session is actually live -> a tab spawner is available. The spawner
    check runs BEFORE the kill deliberately: a missing spawner must refuse
    without touching the tmux session at all, exactly like ``detmux``.

    Ordering after the gates, each choice load-bearing:

    1. Kill the tmux session. A kill failure leaves the entry untouched
       and fails the op — nothing destructive has landed.
    2. Archive the (now-dead) parked entry as ``"untmuxed"`` and delist
       it — BEFORE the spawn. Leaving it journaled across the multi-
       second terminal cold-start would let a reviver pass re-park it
       into a fresh tmux session (a duplicate claude). Delisting first
       closes that race.
    3. Spawn the tracked window. If it fails, the conversation is already
       in Discoverable — ``crr discover --adopt`` brings it back.
    """
    try:
        entry = store.read(pid)
    except (KeyError, contracts.ContractError):
        return OpResult(False, f"no session {pid}")
    state = classify(entry, boot, probe)
    name = entry.get("tmux_session")
    if not name:
        return OpResult(False, f"session {pid} is not tmux-parked")
    if entry.get("claude") is not None and not agents.of(entry).untmux:
        # (#146) Refused before anything is touched. The way back from a
        # failed un-tmux is Discoverable, which lists Claude Code's
        # transcripts only, so this session could be left with no card at all.
        return OpResult(False, f"session {pid} is a {agents.kind_of(entry)} session: Un-tmux "
                               "is not available for it (its fallback, Discoverable, lists "
                               "Claude conversations only) — use Untrack to attach it in a tab")
    live = tmux.list_sessions()
    if live is None:
        return OpResult(False, f"untmux {pid}: cannot determine tmux state — is tmux responding?")
    if name not in live:
        return OpResult(False, f"tmux session {name} is gone")
    # PARKED, not CRASHED (#58). CRASHED was only ever standing in for
    # "parked in tmux" — before the journal was re-keyed onto the revived
    # claude, a parked entry's pid was always the dead shell. Now it is the
    # live pane process, so refusing on liveness would make this op unusable
    # on exactly the sessions it exists for.
    #
    # But liveness alone must not be dropped: [bug 2026-07-29] a live SHELL
    # that inherited this tmux_session via same-boot pid preservation must
    # still be refused, or it gets archived+delisted out of crr management.
    # The exact discriminator is whether the journaled pid IS the process
    # running in that session — true for a re-keyed parked entry, false for
    # a shell wearing an inherited name.
    if state != CRASHED and tmux.session_pid(name) != pid:
        return OpResult(False, f"session {pid} is {state}, not parked — refusing "
                               "(untmux re-homes revived sessions only)")
    if tab_spawner is None:
        return OpResult(False, _no_spawner_message(tab_unavailable_reason))
    try:
        tmux.kill_session(name)
    except Exception as exc:  # adapter subprocess failure
        return OpResult(False, f"untmux {pid} failed to kill tmux session {name}: {exc}")
    if entry.get("claude") is not None:
        archive.archive(entry, "untmuxed", now)
    store.remove(pid)
    try:
        tab_spawner.open_tab(tracked_resume_argv(entry), cwd=entry["cwd"])
    except TabSpawnTimeout:
        # Fate unknown (#53) — never record; the prior tab-health record (if
        # any) must survive untouched rather than be overwritten by a
        # same-shaped, unconfirmed one.
        return OpResult(
            True,
            f"un-tmuxed {pid}: opened a terminal but could not confirm it — if it "
            "did not appear, the conversation is in Discoverable; adopt it there",
            degraded=True,
        )
    except Exception as exc:  # adapter subprocess/osascript failure
        tab_health_module.record_from_spawner(tab_health, tab_spawner, now=now,
                                               boot_id=boot.current(), error=exc)
        return OpResult(
            False,
            f"untmux {pid}: tmux killed but the window failed to open: {exc}; "
            "the conversation is in Discoverable — adopt it there to bring it back",
        )
    tab_health_module.record_from_spawner(tab_health, tab_spawner, now=now, boot_id=boot.current())
    if _launch_confirmed(tab_spawner):
        return OpResult(
            True,
            f"un-tmuxed {pid}: resumed in a tracked terminal window; "
            "crr still manages it as a new (non-tmux) session",
        )
    # Finding 5: tiers 2/3's Start-Process exit proves the launch, not the
    # window — say so rather than claiming a verified resume. ok stays True.
    return OpResult(
        True,
        f"un-tmuxed {pid}: launch requested — could not confirm the terminal "
        "opened; if none appears, the conversation is in Discoverable — "
        "adopt it there",
    )


def retrack(store: JournalStore, archive: ArchiveStore, sid: str, now: str) -> OpResult:
    """Undo untrack/detmux: restore an archived untracked session to the
    active journal.

    Reads the archive record for ``sid`` (a missing record, or one whose id
    fails the UUID shape check, refuses honestly rather than guessing —
    ``archive.read`` raises ``KeyError``/``ContractError`` for either). Only
    records left the active set via untrack/detmux (reason ``"untracked"``,
    or the deprecated ``"detmuxed"`` spelling for pre-rename records) are
    eligible: any other reason (e.g. ``"dismissed"``, ``"ghost-restored"``)
    means the entry left crr's management for a different reason, and
    resurrecting it under the wrong pretext would misrepresent why it's
    back. On success the preserved entry is re-journaled verbatim and the
    archive record removed — the mirror image of what untrack/detmux did.

    Recycled-pid guard (mirrors ``_adopt``'s and ``_cmd_register``'s
    collision checks in ``crr.cli``): the archived entry's pid slot may no
    longer be free by the time retrack runs — the OS can recycle a pid to
    an unrelated, currently-tracked session in the time between untrack and
    retrack. Blindly writing there would clobber that live entry, and then
    ``archive.remove`` would destroy the only remaining record of the
    conversation being retracked — a double loss. So the pid slot is
    checked BEFORE either destructive step:
    - empty (``store.read`` raises ``KeyError``) -> proceed.
    - occupied by an entry whose claude session_id is this same sid ->
      already tracked -> refuse (the archive record is left intact; this
      is not the "restore" it looks like, so there's nothing to preserve).
    - occupied by a different session -> refuse; that entry is a bystander
      and must not be overwritten, and the archive record must survive so
      the conversation isn't lost.
    - unreadable (``ContractError``/``OSError``) -> refuse rather than
      guess whose slot it is.
    """
    try:
        record = archive.read(sid)
    except (KeyError, contracts.ContractError):
        return OpResult(False, f"no archived session {sid}")
    if record["reason"] not in ("untracked", "detmuxed"):
        return OpResult(
            False,
            f"session {sid} was archived as {record['reason']!r}, not untracked — refusing",
        )
    entry = dict(record["entry"])
    entry["updated"] = now  # re-journaling is itself a change; a stale timestamp would lie
    refused = _rejournal(store, archive, sid, entry, verb="retrack")
    return refused or OpResult(True, f"retracked {sid[:8]}")


def _rejournal(store: JournalStore, archive: ArchiveStore, sid: str, entry: dict,
               *, verb: str) -> OpResult | None:
    """Write an archived ``entry`` back to its pid slot, then drop the record.

    The recycled-pid guard ``retrack``'s docstring explains, shared with
    ``restore_host_crash_loop``: the slot is checked BEFORE either
    destructive step, and any refusal leaves the archive record intact.
    Returns None on success, else the refusal.
    """
    pid = entry["pid"]
    try:
        existing = store.read(pid)
    except KeyError:
        existing = None  # slot is genuinely empty — safe to write
    except (contracts.ContractError, OSError):
        return OpResult(
            False, f"cannot {verb} {sid[:8]}: pid slot {pid} is unreadable, refusing to guess"
        )
    if existing is not None:
        if (existing.get("claude") or {}).get("session_id") == sid:
            return OpResult(False, f"session {sid[:8]} is already tracked")
        return OpResult(
            False,
            f"cannot {verb} {sid[:8]}: pid slot {pid} now belongs to a different session",
        )
    store.write(entry)
    archive.remove(sid)
    return None


def restore_host_crash_loop(store: JournalStore, archive: ArchiveStore, sid: str,
                            now: str) -> OpResult:
    """Undo the host-death cap's park (#147): put a ``host-crash-loop``
    session back under the watchdog, both counters zeroed.

    The reviver parks a session there when its host kept dying shortly
    after each revival — terminal for the AUTOMATIC reviver, because
    reviving into a crash loop is what the cap exists to stop. Only a human
    can say the host is stable again, so this op is the way back: re-journal
    the preserved entry with ``host_deaths`` and ``revive_strikes`` at 0 (a
    fresh start, not the tail of the loop — left at the cap, the very next
    pass would park it again) and remove the record. The watchdog revives
    it on its next pass; ``crr reopen --sid`` also reopens it immediately.

    Only this reason is eligible. ``gave-up`` stays the strike cap's
    terminal verdict (the session's OWN revival kept dying), and every
    other reason has its own owner (``retrack`` for untracked, the reviver
    for the revivable ones). Refuses — leaving the record intact — when the
    conversation is already journaled under any pid (adopted again, or
    resumed by hand: a second entry would be a second revival candidate),
    or when the pid slot is taken or unreadable (see ``_rejournal``).
    """
    try:
        record = archive.read(sid)
    except (KeyError, contracts.ContractError):
        return OpResult(False, f"no archived session {sid}")
    if record["reason"] != HOST_CRASH_LOOP:
        return OpResult(
            False,
            f"session {sid[:8]} was archived as {record['reason']!r}, "
            f"not {HOST_CRASH_LOOP!r} — refusing",
        )
    if any((e.get("claude") or {}).get("session_id") == sid for e in store.scan().entries):
        return OpResult(False, f"session {sid[:8]} is already tracked — nothing to restore")
    entry = journal_module.upgrade_entry(record["entry"])
    entry["host_deaths"] = 0
    entry["revive_strikes"] = 0
    entry["updated"] = now
    refused = _rejournal(store, archive, sid, entry, verb="restore")
    return refused or OpResult(
        True,
        f"restored {sid[:8]} ({entry['cwd']}) from the host crash loop, counters reset — "
        f"the watchdog revives it on its next pass",
    )


def _signal_groups(
    controller: "ProcessController", groups: list[int], grace: float
) -> tuple[int, list[str]]:
    """SIGTERM/grace/SIGKILL each claude process group; tally landed vs.
    failed. Shared by kick/close/reopen's GHOST branch — three copies of
    this loop would be verbatim duplication (Task 3's landed/errors
    accounting, extracted)."""
    landed, errors = 0, []
    for pgid in groups:
        try:
            controller.terminate_group(pgid, grace)
            landed += 1
        except OSError as exc:
            errors.append(str(exc))
    return landed, errors


def set_skip_permissions(
    store: JournalStore,
    sid: str,
    value: bool,
    now: str,
) -> OpResult:
    """Toggle ``--dangerously-skip-permissions`` for every entry with this sid."""
    entries = [e for e in store.scan().entries
               if (e.get("claude") or {}).get("session_id") == sid]
    if not entries:
        return OpResult(False, f"no session {sid[:8]}")
    for entry in entries:
        agent = agents.of(entry)
        if agent.skip_permissions_flag is None:
            # (#146) The switch is one of Claude Code's own flags. Recording
            # it for another agent would show a setting nothing applies.
            return OpResult(False, f"session {sid[:8]} is a {agent.kind} session: "
                                   "--dangerously-skip-permissions is a Claude Code flag, "
                                   "and crr keeps no such setting for it")
    for entry in entries:
        updated = journal_module.upgrade_entry(entry)
        claude = dict(updated["claude"])
        claude["skip_permissions"] = value
        updated["claude"] = claude
        updated["updated"] = now
        store.write(updated)
    label = "enabled" if value else "disabled"
    return OpResult(True, f"--dangerously-skip-permissions {label} for {sid[:8]}")


def _no_spawner_message(reason: str) -> str:
    """The refusal text when no tab spawner is available (#195).

    The reason is computed by crr.cli from the adapter (core stays
    adapter-free); empty keeps the bare message.
    """
    base = "no terminal tab spawner available on this host"
    return f"{base}: {reason}" if reason else base


def _open_tab(
    tab_spawner: TabSpawner | None,
    name: str,
    *,
    unavailable_reason: str = "",
    tab_health: "TabHealthStore | None" = None,
    now: str = "",
    boot_id: str = "",
    tmux: "TmuxSpawner | None" = None,
) -> tuple[str, bool]:
    """Open a visible tab attaching to ``name``; return (suffix, landed).

    The tmux revival is already durable by the time this runs, so a failure
    here is never fatal to the session — but it is not nothing either: the
    caller asked for a tab. ``landed`` lets the caller mark the op degraded
    instead of silently reporting success ([user request, 2026-08-09]).

    ``tab_health`` records which launcher tier ``tab_spawner`` reports it
    used (spec 2026-08-29, Task 3) — on the success path and on a genuine
    (non-timeout) failure, never on a ``TabSpawnTimeout``: that outcome's
    fate is unknown, and a record written from it would be indistinguishable
    from a confirmed success (#53).
    """
    if tab_spawner is None:
        why = f": {unavailable_reason}" if unavailable_reason else ""
        return f" (no tab spawner on this host{why} — attach with: tmux attach -t {name})", False
    _forward_title(tmux, name)
    try:
        tab_spawner.open_tab(attach_argv(name))
        tab_health_module.record_from_spawner(tab_health, tab_spawner, now=now, boot_id=boot_id)
        if _launch_confirmed(tab_spawner):
            return " (opened in a new tab)", True
        # Finding 5: tiers 2/3 fire through Start-Process, which returns as
        # soon as the process launches — a zero exit proves the launch, not
        # the tab. landed stays True: the spec forbids flipping ok/degraded
        # here (rescue-check would disable the spawner for every remaining
        # session), so only the wording changes.
        return (
            f" (launch requested — could not confirm the tab; if none "
            f"appears: tmux attach -t {name})",
            True,
        )
    except TabSpawnTimeout as exc:
        # Degraded, but honestly: we do not know that no tab opened, and
        # sending the user to `tmux attach` for a tab that is already on its
        # way would be its own kind of wrong (#53). Never record here — see
        # docstring.
        return (
            f" (no tab confirmed within {exc.seconds:g}s — the terminal may still be "
            f"starting; if none appears, attach with: tmux attach -t {name})",
            False,
        )
    except Exception as exc:  # best-effort: an osascript/subprocess failure
        # Same honesty as the no-spawner branch: the revival is durable and
        # the session is attachable, so name the cause AND the way in. A bare
        # errno reads as "the whole op failed" ([live bug, 2026-08-09]: WSL
        # ENOEXEC on wt.exe when the WSLInterop binfmt handler is missing).
        tab_health_module.record_from_spawner(tab_health, tab_spawner, now=now, boot_id=boot_id,
                                               error=exc)
        return f" (tab spawn failed: {exc} — attach with: tmux attach -t {name})", False


def retire_conversation(
    store: JournalStore,
    archive: ArchiveStore,
    boot: BootIdentity,
    probe: ProcessProbe,
    session_id: str,
    *,
    keep_pid: int,
    now: str,
) -> list[int]:
    """A clean exit ends the CONVERSATION, not just the shell it ran in (#144).

    /exit (or a remote close) only ever cleared the exiting shell's own
    entry; any other crashed entry for the same session stayed a revival
    candidate, so the conversation came back. Retire every other copy that
    isn't running (archive ``closed``, delist), and close a still-revivable
    archive record. Never touches a LIVE/GHOST copy — that's another agent
    on the conversation, not ours to end — nor rewrites an archive record
    that already has a terminal reason. The one exception is
    ``host-crash-loop`` (#147): terminal for the reviver but still on offer
    for restore, so a conversation the user has since resumed by hand and
    ended must stop being offered. Returns the retired pids.
    """
    try:
        record = archive.read(session_id)
    except (KeyError, contracts.ContractError):
        record = None
    if record is not None and (record["reason"] not in TERMINAL_ARCHIVE_REASONS
                               or record["reason"] == HOST_CRASH_LOOP):
        record["reason"] = "closed"
        archive.write(record)
    retired = []
    for entry in store.scan().entries:
        if entry["pid"] == keep_pid:
            continue
        if (entry.get("claude") or {}).get("session_id") != session_id:
            continue
        if classify(entry, boot, probe) != CRASHED:
            continue
        archive.archive(entry, "closed", now)
        store.remove(entry["pid"])
        retired.append(entry["pid"])
    return retired
