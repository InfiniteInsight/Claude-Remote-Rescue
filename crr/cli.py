"""crr command-line entry point — the composition root.

This is the ONE module allowed to import both ``crr.core`` and
``crr.adapters`` (the sole exception declared in .importlinter). Its job
is wiring: pick platform adapters, hand them to core, dispatch
subcommands. Business logic belongs in core, not here.

Phase 1 (headless Linux) is implemented: status, revive, session ops
(reopen/dismiss/remove/kick/close/untrack/untmux/retrack), discover
(surface + adopt untracked transcripts, T-C), adopt (`--takeover` safely
stops and adopts a still-live `claude --resume`), recall (print-only
transcript search), diagnose, gc, the web dashboard, the systemd watchdog,
and the shim-facing hooks.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import textwrap
import time
import urllib.request
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from crr import __version__
from crr.adapters import boot_identity  # composition root may import adapters
from crr.adapters import claude_auth
from crr.adapters import claude_settings
from crr.adapters import cloudflared
from crr.adapters import deploy as deploy_io
from crr.adapters import diagnostics as diag_source
from crr.adapters import diagnostics_macos
from crr.adapters import boot_linux, boot_macos, boot_windows
from crr.adapters import launchd, process_probe, session_state, state_dir, systemd, tab_spawn, tailscale, tmux, transcript_source
from crr.adapters import diagnostics_windows, host, scheduled_task, tab_spawn_linux, tab_spawn_windows
from crr.adapters import interactive_path
from crr.adapters import tray_queue
from crr.adapters import claude_trust, dir_browser, dir_maker, git_clone
from crr.adapters import notify_http
from crr.adapters import git_changes, upload_saver
from crr.adapters import (power_hold_linux, power_hold_macos,
                          power_hold_windows, power_source, power_state)
from crr.adapters import harden_windows
from crr.adapters import wsl_repair_program
from crr.adapters._proc import run_capture
from crr.adapters.locking import mutation_lock
from crr.core import config as cfg  # ...and core
from crr.core import deploy
from crr.core import harden
from crr.core import power
from crr.core import auth, boot_survival, bridge_kicks, classifier, contracts, dashboard_auth, discovery, exclusions, holder_hold, ops, ports, qr, reachability, rescue, resume, reviver, settings, status, tab_health, takeover, tailnet, transcript, tunnel, web, whoami
from crr.core import artifact_stamp, revive_path, terminal_reopen
from crr.core import tray_handoff
from crr.core import attention, claude_hooks, notify, session_end
from crr.core import clone as clone_mod
from crr.core import new_session, pins, saved_starts
from crr.core import changes as changes_mod
from crr.core import chat
from crr.core import pane
from crr.core import upload as upload_mod
from crr.core import service as service_core
from crr.core.service import UnitState
from crr.core import diagnostics as diag_core
from crr.core.archive import ArchiveStore, is_expired
from crr.core import config_overrides
from crr.core.config_overrides import ConfigOverridesStore
from crr.core.flags import FlagStore
from crr.core import journal
from crr.core.journal import JournalStore, new_entry, write_json_atomic


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _git_short() -> str:
    """Best-effort short git hash of the running crr install."""
    try:
        src = Path(__file__).resolve().parent.parent
        return subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(src), stderr=subprocess.DEVNULL, text=True,
        ).strip()
    except Exception:
        return ""


# Corrupt-overlay warnings already printed by this process, by path:
# _load_config() runs many times per process and the warning is once.
_OVERLAY_WARNED: set[Path] = set()


def _load_config() -> cfg.Config:
    """Load config.toml (co-located in the crr state dir) over the defaults,
    with the crr-owned ``config_overrides.json`` overlay on top of both.

    A malformed config.toml or overlay warns on stderr and falls back
    (to the defaults, or to config.toml plus the defaults) rather than
    breaking every command (including the shim hot path). The overlay
    warning is printed once per process.
    """
    return _load_config_noting_toml()[0]


def _load_config_noting_toml() -> tuple[cfg.Config, bool]:
    """``_load_config()``, plus whether config.toml was set aside as bad.

    One bad entry makes the whole file fall back to the defaults, so a caller
    that reports origins (``crr config --effective``) must be able to say so.
    """
    sd = state_dir.state_dir()
    toml_path = sd / "config.toml"
    store = ConfigOverridesStore(sd)
    overlay = store.read()
    overlay_path = sd / config_overrides.FILENAME
    if store.is_degraded() and overlay_path not in _OVERLAY_WARNED:
        _OVERLAY_WARNED.add(overlay_path)
        print(f"crr: ignoring unreadable {overlay_path}; using config.toml and defaults",
              file=sys.stderr)
    try:
        return cfg.Config(cfg.load_toml_overrides(toml_path), overlay=overlay), False
    except (cfg.ConfigError, ValueError, OSError) as exc:
        print(f"crr: ignoring bad config {toml_path}: {exc}", file=sys.stderr)
        return cfg.Config(overlay=overlay), True


def _credentials_path(config: cfg.Config) -> Path:
    """Where Claude Code keeps its OAuth credentials, when it keeps them
    in a file at all.

    ``$CLAUDE_CONFIG_DIR`` relocates Claude Code's whole config directory,
    and honouring it is not optional: reading ``~/.claude`` regardless is
    one of the three ways CRR went permanently blind to an expired login
    (spec 2026-09-17). The other two cannot be fixed by any path — macOS
    keeps the tokens in the login Keychain and an enterprise gateway keeps
    them nowhere local — which is why ``_resolve_auth`` has a second
    source rather than a longer list of paths to try.

    Takes ``config`` in case a future config knob relocates the file; the
    location itself is not currently configurable.
    """
    configured = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    if configured:
        return Path(configured) / ".credentials.json"
    return Path.home() / ".claude" / ".credentials.json"


def _read_credentials(path: Path) -> dict | None:
    """Read and parse the Claude credentials file, or None on any error.

    The I/O half of the auth check; the pure classification happens in
    ``crr.core.auth.auth_state``.
    """
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None


def _auth_status_source(config: cfg.Config) -> claude_auth.ClaudeAuthStatus:
    """The `claude auth status --json` probe — auth's second source."""
    return claude_auth.ClaudeAuthStatus(
        config.get("claude_auth_probe_timeout_seconds"),
    )


def _resolve_auth_at(
    path: Path,
    *,
    now: float,
    status_source: Any = None,
) -> auth.AuthResolution:
    """``_resolve_auth`` against an explicit credentials path.

    Split out so ``_kick_dropped_bridges`` — which takes its path as an
    injected parameter rather than deriving it from config — shares one
    implementation of the precedence instead of growing a second copy.
    ``status_source=None`` means "no probe available", which degrades to
    exactly the pre-2026-09-17 file-only behaviour.
    """
    creds = _read_credentials(path)
    file_state, _ = auth.auth_state(creds, now=now)

    logged_in = None
    if file_state in ("unknown", "expired") and status_source is not None:
        try:
            logged_in = status_source.status().logged_in
        except Exception:
            # The port promises never to raise, but this is on the poll
            # path: a third-party or future adapter that breaks that
            # promise must degrade to "could not tell", not take the
            # dashboard down.
            logged_in = None

    return auth.resolve_auth_state(creds, now=now, logged_in=logged_in)


def _resolve_auth(
    config: cfg.Config,
    *,
    now: float | None = None,
    status_source: Any = None,
) -> auth.AuthResolution:
    """The one place that answers "what is this host's auth state?".

    Both halves of the I/O live here (a file read and, conditionally, a
    subprocess); the precedence between them is pure and lives in
    ``crr.core.auth.resolve_auth_state``.

    The probe runs ONLY when the credentials file cannot settle the
    question — it spawns node, and this is called on the dashboard poll
    path, so the common case (a readable, healthy file) must not pay for
    it. That leaves exactly two cases:

    - ``unknown``: the file is missing or unparseable. On a Keychain Mac
      or a gateway host that is the *permanent* state, and it is where
      the old single-source detector gave up and reported nothing.
    - ``expired``: worth a second opinion, because a stale file left
      behind by a host that has since moved its tokens elsewhere reads
      as expired forever — a false badge plus a watchdog suppressed for
      good.

    ``auth_state`` is therefore evaluated twice on those two paths (once
    to decide whether to probe, once inside the resolver). It is pure
    arithmetic over two integers; the subprocess is the cost worth
    gating.
    """
    return _resolve_auth_at(
        _credentials_path(config),
        now=time.time() if now is None else now,
        status_source=(
            status_source if status_source is not None
            else _auth_status_source(config)
        ),
    )


def _tail_facts_extractor(config: cfg.Config):
    """A tail_facts(entry)->{last_prompt, model, last_active, transcript_bytes,
    ...} closure for assemble_sessions.

    One backward transcript read per card yields all these facts. Only
    called for claude-bearing entries (assemble_sessions filters the
    rest), so entry["claude"] is always present here.

    It no longer carries any bridge facts: the reachability detector (spec
    2026-08-09, Phases 1-3) reads Claude Code's own per-process state file
    instead of counting transcript records, so ``_reachability_by_sid``
    below is where the card's ``remote_control`` now comes from.
    """
    cap = config.get("last_prompt_display_cap")
    model_tail_lines = config.get("model_tail_lines")
    return lambda entry: transcript_source.read_tail_facts(
        entry["claude"]["session_id"], cap, model_tail_lines=model_tail_lines,
    )


def _reachability_by_sid(
    entries: Sequence[Mapping[str, Any]],
    probe: ports.ProcessProbe,
    config: cfg.Config,
    *,
    read_session_state: Callable[[], Mapping[str, Any]] | None = None,
    # (#48) Reuse the caller's single per-poll process snapshot when it has
    # one. Taking a second `ps -A` here is exactly what batching exists to
    # avoid, and there is a test enforcing one snapshot per poll.
    owners: Mapping[int, Sequence[int]] | None = None,
) -> dict[str, tuple[str, str]]:
    """``{session_id: (remote_control, waiting_for)}`` for ``assemble_sessions``.

    The card-path twin of ``_kick_dropped_bridges``'s per-sweep read, and
    the same source: Claude Code's own ``~/.claude/sessions/<pid>.json``,
    not a count of transcript records. A sid with no entry here is left out
    entirely, which ``assemble_sessions`` reads as ``("unknown", "")`` — an
    unread signal is never evidence the bridge is down (#33).

    TWO probes for the whole poll, not two per card:

    - ONE ``read_session_state()`` directory scan, which also resolves
      newest-file-wins per sid (23 of 70 sids on the author's machine had
      more than one state file, one of them nineteen).
    - ONE batched ``claude_pids`` snapshot rather than a ``ps -A`` per card,
      which would be ruinous on a 5s dashboard poll (17 cards ≈ 204
      forks/minute, forever). Same shape as ``status``'s
      ``controlling_ttys`` batch.

    ``remote_control_watch`` (review fix-wave 2026-08-07, FIX 2 —
    IMPORTANT) gates both reads, not just the badge, so a user who turns
    the feature off pays none of its cost. The card then reads
    ``"unknown"``, never a positive claim computed from a feature nobody
    looked at.
    """
    # Resolved at CALL time, not bound as a default: a default argument
    # freezes the adapter at import, which silently defeats patching
    # `cli.session_state.read_all` — the shape every other adapter seam here
    # is exercised through.
    read_session_state = read_session_state or session_state.read_all
    if not config.get("remote_control_watch"):
        return {}
    states = read_session_state()
    if not states:
        return {}
    sessions = [e for e in entries if e.get("claude") is not None]
    # Claude processes, not process groups (#184): the state file records
    # claude's own pid, and a claude that does not lead its group is still
    # the running claude. Matching group ids instead left every such
    # session `unknown` (5 of 7 on 2026-11-06).
    claude_pids = (owners if owners is not None
                   else probe.claude_pids([e["pid"] for e in sessions]))
    out: dict[str, tuple[str, str]] = {}
    for entry in sessions:
        sid = entry["claude"]["session_id"]
        state = states.get(sid)
        if state is None:
            continue  # no state file for this sid: nothing readable to report
        # Two ways a state file can belong to this entry, and BOTH are
        # needed. The journaled pid is usually a parent shell, so claude
        # shows up in its group list — but a tmux-revived session journals
        # the CLAUDE PROCESS ITSELF (`crr revive` spawns
        # `tmux new-session -d ... claude ...`), which has no claude
        # children and therefore an EMPTY group list. Matching only on the
        # group list left 13 of 17 real cards reading `unknown` while the
        # state file's pid was identical to the journaled one — and after a
        # reboot that is most of the machine, exactly when reachability
        # matters most.
        # ONLY the live-process snapshot may license a claim. An earlier
        # version also matched `state.pid == entry["pid"]`, which looks
        # right for a tmux-revived session (those journal the claude process
        # itself) but checks NOTHING about the pid — not liveness, not boot.
        # After a reboot the journaled pid is dead while its state file
        # survives, so the card asserted `reachable` and "waiting on you"
        # about a process that no longer exists (adversarial review
        # 2026-08-10). The branch is also redundant: `claude_pids` returns
        # the journaled pid itself when it IS claude (#58), so every LIVE
        # revived session matches here anyway.
        matched = state.pid is not None and state.pid in claude_pids.get(entry["pid"], ())
        reach = reachability.reachability(
            state.bridge_session_id,
            pid_matched=matched,
            field_present=state.field_present,
        )
        # Duplicate entries journal the same sid under different shells. The
        # one whose process table actually contains the state file's pid is
        # the one describing the running claude, so a match must not be
        # overwritten by a later unmatched sibling.
        if reach == reachability.UNKNOWN and sid in out:
            continue
        # `waiting_for` comes from the SAME file as the bridge id. When
        # `pid_matched` is False that file may belong to a recycled pid, so
        # its activity fields are exactly as untrustworthy — carrying
        # `waiting_for` off a file we just declined to believe would leak a
        # stranger's state onto the card.
        out[sid] = (reach, state.waiting_for if reach != reachability.UNKNOWN else "")
    return out


class _KnownBoot:
    """A boot identity already read once, for a caller that must not read it
    again (`crr doctor`, which has reported whether the read worked)."""

    def __init__(self, boot_id: str) -> None:
        self._boot_id = boot_id

    def current(self) -> str:
        return self._boot_id


def _autokick_coverage(
    entries: Sequence[Mapping[str, Any]],
    boot: ports.BootIdentity | None,
    probe: ports.ProcessProbe,
    config: cfg.Config,
    *,
    read_session_state: Callable[[], Mapping[str, Any]] | None = None,
) -> tuple[bool | None, str]:
    """doctor's `autokick coverage` line (#179): how many LIVE sessions read
    Remote Control `unknown` right now, and why.

    `unknown` is the one reading `_kick_dropped_bridges` never acts on. For a
    month doctor printed `[ok] bridge drops observed — 63 ...` while 5 of 7
    live sessions read it: a count from the past said nothing about whether
    the watchdog could see anything today.

    Counted from the watchdog's own facts, so the number is the number of
    cards that read unknown: the sessions it would look at (journaled with a
    conversation, classified LIVE), one `session_state.read_all`, one
    `claude_pids` snapshot, and the `pid_matched` test of
    `_reachability_by_sid`. A conversation journaled under two shells counts
    once, by its best reading, as the card does.

    Tri-state. None when the question cannot be asked: no boot identity to
    tell live from crashed, or a `ps` that answered nothing (an empty
    snapshot is "could not say", and counting it as pid-not-matched would
    blame the state files). With `remote_control_watch` off nothing is read,
    as everywhere else that flag gates, and the line says so under `[ok]`:
    the setting is the owner's, and autokick is off with it.
    """
    # Call-time lookup, so patching `cli.session_state.read_all` works.
    read_session_state = read_session_state or session_state.read_all
    if not config.get("remote_control_watch"):
        return True, ("remote_control_watch is off, so nothing is read and "
                      "autokick acts on nothing")
    if boot is None:
        return None, ("cannot tell which sessions are live "
                      "(the boot identity could not be read)")
    live = [e for e in entries if e.get("claude") is not None
            and classifier.classify(e, boot, probe) == classifier.LIVE]
    warn_fraction = config.get("remote_control_unknown_warn_fraction")
    if not live:
        return reachability.coverage_check(0, {}, warn_fraction=warn_fraction)
    claude_pids = probe.claude_pids([e["pid"] for e in live])
    sids = {e["claude"]["session_id"] for e in live}
    if not claude_pids:
        return None, (f"{len(sids)} live session(s), but the process table could "
                      "not be read (ps), so none could be matched to a state file")
    states = read_session_state()
    rank = {reason: i for i, reason in enumerate(reachability.UNKNOWN_REASONS)}
    # Per sid, the reading furthest along: readable (None) beats any reason,
    # and a later reason beats an earlier one.
    best: dict[str, str | None] = {}
    for entry in live:
        sid = entry["claude"]["session_id"]
        state = states.get(sid)
        matched = (state is not None and state.pid is not None
                   and state.pid in claude_pids.get(entry["pid"], ()))
        reason = reachability.unknown_reason(
            state is not None,
            state.bridge_session_id if state is not None else None,
            pid_matched=matched,
            field_present=state.field_present if state is not None else False,
        )
        if sid not in best:
            best[sid] = reason
        elif best[sid] is not None and (reason is None or rank[reason] > rank[best[sid]]):
            best[sid] = reason
    unknown: dict[str, int] = {}
    for reason in best.values():
        if reason is not None:
            unknown[reason] = unknown.get(reason, 0) + 1
    return reachability.coverage_check(len(best), unknown, warn_fraction=warn_fraction)


def _installed_revive_path() -> tuple[str | None, str]:
    """The PATH the installed watchdog bakes for revivals, and where it was
    read from (for `crr doctor`). `(None, "")` when no watchdog bakes one.

    A systemd unit comes before a Scheduled Task record: both can exist on a
    WSL host that turned systemd on later, and the unit is then the watchdog
    that runs.
    """
    system = platform.system()
    if system == "Linux":
        path = systemd.installed_revive_path(Path.home())
        if path is not None:
            return path, systemd.SERVICE_NAME
        path = scheduled_task.installed_revive_path(state_dir.state_dir())
        if path is not None:
            return path, f"the Scheduled Task install, {revive_path.TASK_FILENAME}"
    elif system == "Darwin":
        path = launchd.installed_revive_path(Path.home())
        if path is not None:
            return path, launchd.REVIVE_PLIST
    return None, ""


def _read_once(read: Callable[[], Any]) -> Callable[[], Any]:
    """``read``, called at most once however many callers ask.

    One poll's scan of ``~/.claude/sessions`` feeds two consumers (the
    reachability badge and the version row); each asks through this so the
    directory is read once.
    """
    cache: list[Any] = []

    def once() -> Any:
        if not cache:
            cache.append(read())
        return cache[0]

    return once


def _claude_versions(
    entries: Sequence[Mapping[str, Any]],
    owners: Mapping[int, Sequence[int]],
    states: Mapping[str, Any],
) -> dict[int, str]:
    """``{journaled pid: Claude Code version}`` for ``assemble_sessions``.

    The version is the one Claude Code writes into its own per-process state
    file. It is believed under the rule ``_reachability_by_sid`` uses for the
    bridge id, for the same reason: the file's pid must be one of this
    entry's live claude processes, or the file is a leftover from a dead (or
    recycled) pid and describes a version that is not running. Keyed by the
    journaled pid so that of two entries sharing a session id, only the one
    running it gets the version.

    Not gated by ``remote_control_watch``: that switch turns off the
    phone-link diagnosis, and this is not part of it.
    """
    out: dict[int, str] = {}
    for entry in entries:
        if entry.get("claude") is None:
            continue
        state = states.get(entry["claude"]["session_id"])
        if state is None or not state.version:
            continue
        if state.pid is not None and state.pid in owners.get(entry["pid"], ()):
            out[entry["pid"]] = state.version
    return out


def _real_tmux(config: cfg.Config) -> tmux.RealTmux:
    """The tmux adapter, set to start sessions under the installed
    watchdog's PATH (#189). Every RealTmux in crr.cli is built here.

    A tmux session runs with the PATH of the process that creates it
    (#165), so a revival started outside the service ran whatever `claude`
    its caller's PATH found. At login that caller is `crr rescue-check`
    during fish conf.d startup, before ~/.local/bin is on PATH, and `claude`
    was a Windows npm shim that exits at once. The unit's PATH is the one
    `crr systemd --install` (or `crr launchd --install`) resolved. With no
    unit installed, or on another platform, the caller's PATH is used as
    before.

    On WSL without systemd the watchdog is a Scheduled Task running
    `wsl.exe -e crr revive` (#191). It has no unit to read a PATH from, and
    the task itself starts from a fresh wsl.exe PATH that finds that same
    Windows shim. `crr schtasks --install` records the PATH it resolved in
    the state dir, and it is used here when no systemd unit has one. A task
    installed before #191 recorded nothing and revives as it always did.

    The unit's PATH holds only crr's dir, the dirs of tmux/ps/claude and the
    system dirs, so the owner's other tools (gh in /snap/bin, ~/.bun/bin,
    ~/.npm-global/bin...) were missing in revived sessions (#205). The extra
    dirs come from `interactive_path.json` in the state dir: the PATH of the
    shell that last ran `claude` through the shim, recorded by
    `crr claude-launch` / `crr claude-resume` (`_record_interactive_path`).
    `revive_path.compose_revive_path` appends the dirs the unit's PATH lacks
    AFTER it, so the unit's `claude` still comes first and no captured dir,
    a Windows one included, can shadow it. No unit, no capture, or one this
    build cannot read: the unit's PATH alone, or the caller's, as before.
    """
    return tmux.RealTmux(config.get("interop_timeout_seconds"),
                         spawn_path=_revival_spawn_path())


def _revival_spawn_path() -> str | None:
    """The PATH `_real_tmux` gives a new session, or None for the caller's.

    Read from the installed unit FILE each time it is asked, never from the
    unit systemd has loaded: the file is what a revival acts on. `crr doctor`
    judges this same string (`_revival_claude_check`, #169).
    """
    spawn_path, _source = _installed_revive_path()
    if spawn_path is not None:
        spawn_path = revive_path.compose_revive_path(
            spawn_path, interactive_path.read(state_dir.state_dir()))
    return spawn_path


def _claude_shown(found: str) -> str:
    """``found`` for a doctor line, with the file it resolves to when it is
    a symlink (`~/.local/bin/claude` usually is)."""
    real = os.path.realpath(found)
    return found if real == found else f"{found} -> {real}"


def _revival_claude_check() -> tuple[bool | None, str] | None:
    """doctor's `revival claude` line (#169): does a revival run the same
    `claude` as this shell? None where crr installs no unit with a PATH.

    Nothing else notices a difference. `crr deploy` rewrites no unit, so a
    host installed before #165 fixed the PATH order, or one where Claude Code
    moved, keeps reviving into the old binary.

    Judged on the unit FILE, unlike `_web_kill_mode` (#181), which reads the
    unit systemd has loaded. Each reads what the action it guards acts on: a
    stop or restart acts on the loaded unit, and a revival reads
    `Environment=PATH` back from the file (`_revival_spawn_path`, #189),
    whatever process starts it. The PATH is the whole one a revival gets,
    captured dirs included (#205).

    Compared as resolved files, so two names for one binary are the same
    claude. Neither binary is run.
    """
    system = platform.system()
    if system == "Linux":
        adapter, unit = systemd, systemd.SERVICE_NAME
        install, then = "crr systemd --install", _RESTART_WEB
    elif system == "Darwin":
        adapter, unit = launchd, launchd.REVIVE_PLIST
        install, then = "crr launchd --install", ""
    else:
        return None
    spawn_path = _revival_spawn_path()
    revival = adapter.first_on_path("claude", spawn_path) if spawn_path else None
    shell = shutil.which("claude")
    same = False
    if revival is not None and shell is not None:
        same = os.path.realpath(revival) == os.path.realpath(shell)
        if not same:
            try:
                same = os.path.samefile(revival, shell)  # hard links
            except OSError:
                same = False
    return revive_path.claude_check(
        path_known=spawn_path is not None,
        revival=None if revival is None else _claude_shown(revival),
        shell=None if shell is None else _claude_shown(shell),
        same=same, unit=unit, install=install, then=then,
    )


def _live_tmux_sessions(config: cfg.Config) -> set[str] | None:
    """Tmux session names confirmed alive, or None when tmux cannot say.

    Resolved ONCE per status build and injected into `assemble_sessions`
    (core does no I/O). Returns None on F16's tri-state unknown so the
    display projection declines to promote anything — an unconfirmed query
    must not assert that a session is running. A host with no tmux at all
    is a different, confident answer: `set()`.

    Called per build, never cached: tmux liveness is a live property, like
    the tab spawner resolved per action in `_cmd_web` — a set resolved at
    service startup would freeze the dashboard's answer for the life of the
    process.
    """
    t = _real_tmux(config)
    if not t.available():
        return set()
    return t.list_sessions()


def _attached_tmux_sessions(config: cfg.Config) -> set[str] | None:
    """Tmux session names with a client attached, or None when tmux cannot
    say (#32). Same per-build, never-cached, F16-tri-state contract as
    `_live_tmux_sessions`: a host without tmux is a confident `set()`, an
    unreadable query is None so `assemble_sessions` declines to mark any card
    attached rather than fabricating "nothing is attached".
    """
    t = _real_tmux(config)
    if not t.available():
        return set()
    return t.attached_sessions()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="crr",
        description="Keep Claude Code sessions alive and remotely rescuable.",
    )
    parser.add_argument("--version", action="version", version=f"crr {__version__}")
    sub = parser.add_subparsers(dest="command")

    doctor = sub.add_parser("doctor", help="report scaffold/environment status")
    doctor.set_defaults(func=_cmd_doctor)

    qrp = sub.add_parser("qr", help="print a scannable QR of this machine's dashboard URL")
    qrp.add_argument("--json", action="store_true",
                     help="emit the versioned JSON payload instead of a terminal QR")
    qrp.set_defaults(func=_cmd_qr)

    st = sub.add_parser("status", help="list journaled sessions and their state")
    st.add_argument("--json", action="store_true", help="emit the /api/sessions payload")
    st.set_defaults(func=_cmd_status)

    rev = sub.add_parser(
        "revive",
        help="revive crashed claude sessions into detached tmux (watchdog action)",
    )
    rev.set_defaults(func=_cmd_revive)

    # Session operations (classifier-gated, pid-keyed).
    rm = sub.add_parser("remove", help="delist a session (touches nothing else)")
    rm.add_argument("--pid", type=int, required=True)
    rm.set_defaults(func=_cmd_remove)

    dis = sub.add_parser("dismiss", help="clean up a crashed session without reviving")
    dis.add_argument("--pid", type=int, required=True)
    dis.set_defaults(func=_cmd_dismiss)

    reo = sub.add_parser(
        "reopen", aliases=["restore"],
        help="revive one crashed or ghost session now, or restore sessions "
             "parked by a host crash loop (alias: restore)",
    )
    reo_target = reo.add_mutually_exclusive_group(required=True)
    reo_target.add_argument("--pid", type=int)
    reo_target.add_argument(
        "--sid", default=None,
        help="restore this session parked by a host crash loop (counters reset) "
             "and reopen it now")
    reo_target.add_argument(
        "--host-crash-loop", action="store_true",
        help="restore EVERY session parked by a host crash loop (counters reset); "
             "the watchdog revives them on its next pass")
    reo.set_defaults(func=_cmd_reopen)

    new = sub.add_parser(
        "new",
        help="start a NEW claude session in a folder, in detached tmux "
             "(the dashboard's New session)",
    )
    new.add_argument(
        "dir", nargs="?", default=None,
        help="folder to start in (default: the current directory)")
    new.add_argument(
        "--prompt", default=None, metavar="TEXT",
        help="claude's first message, passed as one argument (never through a "
             "shell). Refused if it begins with '-' (claude would read it as an "
             "option) or is longer than new_session_prompt_max_bytes. Other "
             "users on this host can see it in the process list")
    new.set_defaults(func=_cmd_new)

    starts = sub.add_parser(
        "starts",
        help="saved starts: a folder and an optional first prompt under a name; "
             "run one now, or once at a set time",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "A saved start is a folder and an optional first prompt, kept under a "
            "name (the dashboard's saved starts). `run` starts it now, like "
            "`crr new`. `schedule` gives it ONE time at which the watchdog starts "
            "it unattended; there is no repeat.\n\n"
            "START is a saved start's name, its id, or the first characters of "
            "its id (as `crr starts list` shows)."),
    )
    starts.set_defaults(func=_cmd_starts, action="list")
    starts_sub = starts.add_subparsers(dest="action", metavar="ACTION")
    s_list = starts_sub.add_parser("list", help="show the saved starts (the default)")
    s_list.add_argument("--json", action="store_true",
                        help="emit the /api/saved-starts payload, prompts included")
    s_save = starts_sub.add_parser("save", help="save a folder (and a prompt) under NAME")
    s_save.add_argument("name", metavar="NAME")
    s_save.add_argument("dir", nargs="?", default=None,
                        help="folder to start in (default: the current directory)")
    s_save.add_argument(
        "--prompt", default=None, metavar="TEXT",
        help="claude's first message, under the same rules as `crr new --prompt`. "
             "It is stored in saved_starts.json in crr's state directory")
    s_delete = starts_sub.add_parser("delete", help="delete a saved start")
    s_run = starts_sub.add_parser("run", help="start a saved start now")
    s_schedule = starts_sub.add_parser(
        "schedule", help="start a saved start ONCE, unattended, at a set time",
        description="Give a saved start the one time the watchdog starts it at. It "
                    "is run once and the time is then cleared. Found more than "
                    "saved_start_late_grace_minutes after that time, it is marked "
                    "missed and not run.")
    s_schedule.add_argument(
        "--at", required=True, metavar="WHEN",
        help='a date and a time in this host\'s local time, like "2027-01-03 05:30" '
             "(stored in UTC; an explicit offset such as +00:00 is taken as given)")
    s_unschedule = starts_sub.add_parser(
        "unschedule", help="take the scheduled time off a saved start")
    for p_ in (s_delete, s_run, s_schedule, s_unschedule):
        p_.add_argument("start", metavar="START",
                        help="its name, its id, or the start of its id")
    chg = sub.add_parser(
        "changes",
        help="show what git says changed in a session's folder (read-only; "
             "the dashboard's what-changed view)",
    )
    chg.add_argument("pid", type=int, help="the session's pid, as `crr status` lists it")
    chg.add_argument("--json", action="store_true",
                     help="print the same payload GET /api/changes returns")
    chg.set_defaults(func=_cmd_changes)

    kick = sub.add_parser("kick", help="restart claude in place on the same conversation")
    kick.add_argument("pid", type=int)
    kick.set_defaults(func=_cmd_kick)

    close = sub.add_parser("close", help="end a live session (remote exit); no revival")
    close.add_argument("pid", type=int)
    close.set_defaults(func=_cmd_close)

    utk = sub.add_parser(
        "untrack", aliases=["detmux"],
        help="stop tracking a session — archive it and re-home into a visible tab",
    )
    utk.add_argument("pid", type=int)
    utk.set_defaults(func=_cmd_untrack)

    utm = sub.add_parser(
        "untmux", help="kill a parked tmux session and relaunch claude --resume in a visible tab"
    )
    utm.add_argument("pid", type=int)
    utm.set_defaults(func=_cmd_untmux)

    rtk = sub.add_parser(
        "retrack",
        help="restore untracked/detmuxed sessions back into crr's management",
    )
    rtk.add_argument("--last", type=int, default=None,
                      help="retrack the N most recently untracked sessions (default 10)")
    rtk.add_argument("--sid", default=None, help="retrack this specific archived session id")
    rtk.set_defaults(func=_cmd_retrack)

    dsc = sub.add_parser(
        "discover",
        help="list transcripts on disk crr hasn't journaled yet (T-C)",
    )
    dsc.add_argument(
        "--adopt", default=None, metavar="SID",
        help="adopt this discoverable session id into crr's journal (recoverable, not live)",
    )
    dsc.add_argument(
        "-n", dest="limit", type=int, default=20, metavar="N",
        help="show the N most recent (default 20; reading every transcript is slow)",
    )
    dsc.add_argument(
        "--all", action="store_true",
        help="list every discoverable transcript (slow on a machine with thousands)",
    )
    dsc.set_defaults(func=_cmd_discover)

    who = sub.add_parser(
        "whoami",
        help="which crr session is this shell/claude running inside?",
    )
    who.add_argument("--json", action="store_true", help="machine-readable output")
    who.set_defaults(func=_cmd_whoami)

    hk = sub.add_parser(
        "hook",
        help="[hooks] emit crr context for a Claude Code hook event",
    )
    hk.add_argument("event", choices=["session-start", "session-end", "notification"])
    # Written into the settings entry by `crr hooks --install`, which is how
    # `crr hooks --uninstall` knows the entry is crr's. Read by nothing here.
    hk.add_argument("--installed-by", default=None, help=argparse.SUPPRESS)
    hk.set_defaults(func=_cmd_hook)

    hks = sub.add_parser(
        "hooks",
        help="report on (or --install/--uninstall) crr's opt-in Claude Code "
             "hooks (SessionEnd, Notification) in the user's ~/.claude/settings.json",
    )
    hks.add_argument("--install", action="store_true",
                     help="add crr's two entries to ~/.claude/settings.json "
                          "(printed first; a backup is kept beside the file)")
    hks.add_argument("--uninstall", action="store_true",
                     help="remove crr's entries and nothing else")
    hks.add_argument("--crr-bin", default=None,
                     help="absolute crr path to bake into the entries (default: this crr binary)")
    hks.set_defaults(func=_cmd_hooks)

    nt = sub.add_parser(
        "notify",
        help="phone notifications when a session needs you: one POST to an "
             "ntfy-compatible URL you choose (off until `crr notify set`)",
    )
    nt_sub = nt.add_subparsers(dest="notify_action", metavar="{set,status,test,off}")
    nt_set = nt_sub.add_parser(
        "set", help="turn notifications on and say where they go (replaces any "
                    "earlier setting; stored in a private file, never config.toml)")
    nt_set.add_argument("url", metavar="URL",
                        help="the full topic URL, e.g. https://ntfy.sh/<a-long-random-topic>; "
                             "https only, except a server on this machine")
    # There is deliberately no --token VALUE: a command line is visible to
    # every process on the machine and kept in shell history.
    nt_set.add_argument("--token-stdin", action="store_true",
                        help="read an access token from stdin (sent as "
                             "Authorization: Bearer)")
    nt_set.add_argument("--include-details", action="store_true",
                        help="also send the session's folder name and Claude Code's "
                             "message (default: a fixed line that says nothing about "
                             "the project)")
    nt_set.add_argument("--click-url", default=None, metavar="URL",
                        help="what tapping the notification opens, e.g. this dashboard")
    nt_sub.add_parser("status", help="on or off, and the host it posts to (never the "
                                     "topic or the token)")
    nt_sub.add_parser("test", help="send one test notification now")
    nt_sub.add_parser("off", help="turn notifications off and forget the URL and token")
    nt.set_defaults(func=_cmd_notify)

    adp = sub.add_parser(
        "adopt",
        help="adopt a discoverable session id (--takeover stops a still-live one first)",
    )
    adp.add_argument("sid", help="the session id to adopt")
    adp.add_argument(
        "--takeover", action="store_true",
        help="stop the live 'claude --resume SID' first (waits for a safe turn "
             "boundary), then adopt — destructive, default off",
    )
    adp.add_argument(
        "--wait", type=float, default=None,
        help="max seconds to wait for a safe boundary before refusing "
             "(default: config takeover_max_wait_seconds)",
    )
    adp.set_defaults(func=_cmd_adopt)

    rescued = sub.add_parser(
        "rescued",
        help="list conversations rescued from a previous boot (awaiting re-home)",
    )
    rescued.set_defaults(func=_cmd_rescued)

    resc_chk = sub.add_parser(
        "rescue-check",
        help="[shim] once per boot, offer to re-home rescued conversations",
    )
    resc_chk.set_defaults(func=_cmd_rescue_check)

    diag = sub.add_parser("diagnose", help="explain why the previous boot / sessions may have died")
    diag.add_argument("--json", action="store_true", help="emit the /api/diagnostics payload")
    diag.set_defaults(func=_cmd_diagnose)

    dep = sub.add_parser(
        "deploy",
        help="install the current commit as the copy the services run",
    )
    dep.add_argument(
        "--force", action="store_true",
        help="deploy even with uncommitted changes (or an unknown tree state)",
    )
    dep.add_argument(
        "--no-restart", action="store_true",
        help="skip restarting crr-web.service after the build",
    )
    dep.add_argument(
        "--repo", metavar="PATH",
        help="build from this checkout instead of the one crr was imported "
             "from or the one recorded by the last successful deploy "
             "(needed when running the already-deployed copy, which has no "
             "checkout of its own)",
    )
    dep.set_defaults(func=_cmd_deploy)

    gc = sub.add_parser("gc", help="drop archive records past the retention window")
    gc.set_defaults(func=_cmd_gc)

    arch = sub.add_parser("archive", help="inspect archived (revival-preserved) sessions")
    arch.add_argument(
        "--list",
        action="store_true",
        help="print every archived record (reason, archived_at, sid8, cwd)",
    )
    arch.set_defaults(func=_cmd_archive)

    kicks = sub.add_parser(
        "kicks", help="inspect the watchdog's auto-kick history (why a session was restarted)")
    kicks.add_argument(
        "--list", action="store_true",
        help="print every recorded auto-kick attempt (when, why, thresholds, outcome)",
    )
    kicks.set_defaults(func=_cmd_kicks)

    w = sub.add_parser("web", help="serve the tailnet dashboard (loopback only)")
    w.add_argument("--port", type=int, default=None,
                   help="dashboard bind port (default: config dashboard_port = 8377)")
    w.set_defaults(func=_cmd_web)

    tun = sub.add_parser("tunnel", help="manage the dashboard tunnel (tailscale/cloudflare)")
    tun.add_argument("action", choices=("up", "down", "status"))
    tun.set_defaults(func=_cmd_tunnel)

    awake = sub.add_parser(
        "awake",
        help="[service] hold the machine awake while a Claude session is live",
    )
    awake.add_argument("--once", action="store_true",
                       help="run a single poll and exit (for testing and cron-style use)")
    awake.set_defaults(func=_cmd_awake)

    pwr = sub.add_parser(
        "power",
        help="report what crr is holding awake, and why (or why not)",
    )
    pwr.add_argument(
        "--release", action="store_true",
        help="stop the crr-awake unit — the hold is its child process, so "
             "stopping the unit IS the release",
    )
    pwr.set_defaults(func=_cmd_power)

    hrd = sub.add_parser(
        "harden",
        help="report Windows Update hardening gaps and restart evidence; "
             "--apply writes the policy after confirmation",
    )
    hrd.add_argument(
        "--apply", action="store_true",
        help="write the hardening policy to HKLM (elevated, UAC prompt); "
             "refuses without a tty, then asks to confirm",
    )
    hrd.set_defaults(func=_cmd_harden)

    sysd = sub.add_parser(
        "systemd",
        help="print (or --install) the systemd user watchdog timer + service",
    )
    sysd.add_argument("--install", action="store_true",
                      help="write units to ~/.config/systemd/user and enable the timer + web + linger")
    sysd.add_argument("--uninstall", action="store_true",
                      help="disable/remove the watchdog + dashboard integration")
    sysd.add_argument("--crr-bin", default=None,
                      help="absolute crr path to bake into the units (default: this crr binary)")
    sysd.add_argument("--port", type=int, default=None,
                      help="dashboard port to bake into crr-web.service "
                           "(default: config dashboard_port = 8377)")
    sysd.set_defaults(func=_cmd_systemd)

    lncd = sub.add_parser(
        "launchd",
        help="print (or --install) the macOS launchd user agents (watchdog + dashboard)",
    )
    lncd.add_argument("--install", action="store_true",
                      help="write agents to ~/Library/LaunchAgents and launchctl-load them")
    lncd.add_argument("--uninstall", action="store_true",
                      help="disable/remove the watchdog + dashboard integration")
    lncd.add_argument("--crr-bin", default=None,
                      help="absolute crr path to bake into the agents (default: this crr binary)")
    lncd.add_argument("--port", type=int, default=None,
                      help="dashboard port to bake into the web agent "
                           "(default: config dashboard_port = 8377)")
    lncd.set_defaults(func=_cmd_launchd)

    sch = sub.add_parser(
        "schtasks",
        help="print (or --install) the Windows/WSL Scheduled Tasks "
             "(watchdog + dashboard; NO keep-awake — see the command's note)",
    )
    sch.add_argument("--install", action="store_true",
                     help="run schtasks.exe to create the tasks (WSL host only)")
    sch.add_argument("--uninstall", action="store_true",
                     help="disable/remove the watchdog + dashboard integration")
    sch.add_argument("--crr-bin", default=None,
                     help="crr path inside WSL to bake into the tasks (default: this crr binary)")
    sch.add_argument("--port", type=int, default=None,
                     help="dashboard port to bake into the web task "
                          "(default: config dashboard_port = 8377)")
    sch.set_defaults(func=_cmd_schtasks)

    rab = sub.add_parser(
        "reachable-at-boot",
        help="report (or --install/--uninstall) whether crr's control "
             "surface survives a reboot headless, before any login",
    )
    rab.add_argument(
        "--install", action="store_true",
        help="register the boot task/daemon/linger for this platform "
             "(elevated on Windows/WSL and macOS; refuses without a tty, "
             "then asks to confirm)",
    )
    rab.add_argument(
        "--uninstall", action="store_true",
        help="remove what --install registered",
    )
    rab.set_defaults(func=_cmd_reachable_at_boot)

    wr = sub.add_parser(
        "wsl-repair",
        help="WSL with systemd only: show (or --install/--uninstall) the root "
             "timer that re-registers WSL interop and remounts a dead C: drive",
        description=textwrap.fill(
            "A root systemd timer that re-registers the WSLInterop handler if "
            "systemd shadowed it, and remounts any DrvFs drive (C:, D:, ...) "
            "whose mount answers Input/output error in systemd's mount "
            "namespace, the one crr-web runs in (#196). With no flag, shows "
            "whether it is installed and how interop and the drives look from "
            "this process.", width=78),
    )
    wr_mode = wr.add_mutually_exclusive_group()
    wr_mode.add_argument(
        "--install", action="store_true",
        help="install it as root through wsl.exe -u root (shows what and "
             "why, then asks to confirm)")
    wr_mode.add_argument("--uninstall", action="store_true",
                         help="remove what --install installed")
    wr_mode.add_argument(
        "--print-script", action="store_true",
        help="print the root install script and exit (to read it, or to "
             "install by hand: crr wsl-repair --print-script | sudo bash)")
    wr.add_argument("--yes", action="store_true",
                    help="with --install: skip the confirmation, which also "
                         "lets it run without a terminal")
    wr.set_defaults(func=_cmd_wsl_repair)

    hold = sub.add_parser(
        "holder",
        help="WSL only: pause/stop/resume the holder that keeps the distro "
             "running (needed before an intentional `wsl --shutdown`)",
        # Pre-wrapped: RawDescriptionHelpFormatter keeps the epilog's
        # example columns, which also means it won't wrap this for us.
        description=textwrap.fill(
            "Control the crr-wsl-boot holder: the Windows task (installed by "
            "`crr reachable-at-boot --install`) that keeps this WSL distro "
            "running. It re-arms every minute, so a deliberate `wsl "
            "--shutdown` comes straight back unless the holder is paused or "
            "stopped first. With no action, shows status.", width=78),
        epilog=(
            "Examples:\n"
            "  crr holder                        show the hold and the task\n"
            "  crr holder pause 30 --shutdown    shut WSL down for 30 minutes\n"
            "  crr holder stop --until-reboot    stay down until Windows restarts\n"
            "  crr holder resume                 clear the hold, start it now"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    hold.set_defaults(func=_cmd_holder, action="status")
    hold_sub = hold.add_subparsers(dest="action", metavar="ACTION")
    hold_sub.add_parser(
        "status", help="show the hold, the task, and the holder process",
        description="Show the current hold (if any), whether the "
                    "crr-wsl-boot task is running, and the holder process.")
    h_pause = hold_sub.add_parser(
        "pause", help="keep the holder down for MINUTES, then re-arm",
        description="Keep the holder down for MINUTES. When the pause "
                    "expires, the next re-arm (within a minute) starts it "
                    "again — and with it WSL, if WSL was shut down.")
    h_pause.add_argument("minutes", type=int, metavar="MINUTES",
                         help="how long the holder stays down")
    h_stop = hold_sub.add_parser(
        "stop", help="keep the holder down until `resume` (survives reboots)",
        description="Keep the holder down until `crr holder resume`. A plain "
                    "stop SURVIVES Windows reboots: the machine stays "
                    "unreachable at boot until you resume. Use "
                    "--until-reboot to lift it at the next Windows restart.")
    h_stop.add_argument("--until-reboot", action="store_true",
                        help="lift the stop when Windows next restarts")
    for p_ in (h_pause, h_stop):
        p_.add_argument("--shutdown", action="store_true",
                        help="also run `wsl --shutdown` now (ends every WSL "
                             "session, this one included; sessions are "
                             "revived when WSL next starts)")
    hold_sub.add_parser(
        "resume", help="clear the hold and start the holder now",
        description="Clear any pause/stop and start the holder immediately "
                    "(which also starts WSL if it was down).")

    rec = sub.add_parser(
        "recall",
        help="search a session's transcript for earlier conversation (print-only)",
    )
    rec.add_argument("--pid", type=int, default=None, help="resolve the sid from this pid's journal entry")
    rec.add_argument("--sid", default=None, help="search this session id's transcript directly")
    rec.add_argument("--all", action="store_true",
                      help="search every transcript in the cwd's project dir")
    rec.add_argument("--cwd", default=None,
                      help="cwd for --all when --pid isn't given (or to override --pid's cwd)")
    rec.add_argument("-n", type=int, default=None, dest="limit",
                      help="max matches to print, most-recent-first (default: config recall_match_cap)")
    rec.add_argument("query", help="case-insensitive substring to search for")
    rec.set_defaults(func=_cmd_recall)

    conf = sub.add_parser("config", help="inspect or change configuration")
    conf.add_argument(
        "--effective",
        action="store_true",
        help="print every key with its value and origin (override|configured|default)",
    )
    conf.add_argument(
        "--json",
        action="store_true",
        help="with --effective: print the contracted JSON payload (value, default, "
             "origin, type, apply per key)",
    )
    conf_sub = conf.add_subparsers(dest="config_action", metavar="{set,unset}")
    conf_set = conf_sub.add_parser(
        "set",
        help="change a setting (stored in a crr-owned file, never config.toml)",
    )
    conf_set.add_argument("key", help="a config key (see `crr config --effective`)")
    conf_set.add_argument(
        "value", help="the new value; a list key takes JSON, e.g. '[\"a\", \"b\"]'. "
                      "A value starting with - needs -- first: crr config set -- KEY VALUE")
    conf_unset = conf_sub.add_parser(
        "unset", help="drop a change made with `crr config set`")
    conf_unset.add_argument("key", help="a config key")
    conf.set_defaults(func=_cmd_config)

    svc = sub.add_parser("service", help="report on or control crr's own background units")
    svc_sub = svc.add_subparsers(dest="service_action",
                                 metavar="{status,start,stop,restart}")
    svc_status = svc_sub.add_parser(
        "status",
        help="which of the watchdog, dashboard and keep-awake units are "
             "installed, enabled and running",
    )
    svc_status.add_argument(
        "--json", action="store_true",
        help="print the contracted JSON payload (backend, state, per-unit flags, "
             "dashboard URL, whether dashboard login is on)",
    )
    svc_sub.add_parser(
        "start",
        help="start the watchdog, dashboard and keep-awake units now (they stay enabled)",
    )
    svc_sub.add_parser(
        "stop",
        help="stop the three units now, runtime only: the units stay enabled and "
             "running sessions are left alone; they come back at the next WSL restart, "
             "reboot or `crr service start`. Refused while the dashboard's loaded unit "
             "predates KillMode=process (run `crr systemd --install` first)",
    )
    svc_restart = svc_sub.add_parser(
        "restart",
        help="restart the dashboard or keep-awake now, so it picks up changed "
             "settings; running sessions are left alone. Restarting the dashboard "
             "is refused while its loaded unit predates KillMode=process (run "
             "`crr systemd --install` first)",
    )
    svc_restart.add_argument(
        "--service", choices=list(systemd.RESTART_UNITS), required=True,
        help="which service to restart: web (the dashboard) or awake (keep-awake)",
    )
    svc.set_defaults(func=_cmd_service)

    logs = sub.add_parser(
        "logs",
        help="show the journal of one of crr's own services (revive, web or awake)",
    )
    logs.add_argument(
        "--service", choices=list(systemd.LOG_UNITS), default="revive",
        help="which service's journal to read (default: revive, the watchdog)",
    )
    logs.add_argument(
        "--lines", type=int, default=None, metavar="N",
        help="how many recent lines to show (default: logs_default_lines, 200)",
    )
    logs.add_argument(
        "--follow", action="store_true",
        help="keep following the journal as new lines arrive (Ctrl-C to stop)",
    )
    logs.set_defaults(func=_cmd_logs)

    # Tray-app-facing commands (#161): run by the Windows tray app through
    # wsl.exe, never by a person.
    tray = sub.add_parser(
        "tray",
        help="[tray app] hand terminal tabs to the Windows tray app, which opens "
             "them from the interactive Windows session",
    )
    tray_sub = tray.add_subparsers(dest="tray_action", metavar="{poll,done}")
    tray_poll = tray_sub.add_parser(
        "poll",
        help="record the app's heartbeat and claim the pending tab requests; "
             "each request is handed out exactly once",
    )
    tray_poll.add_argument(
        "--json", action="store_true", required=True,
        help="print the contracted JSON payload (the claimed requests and how "
             "long to wait before the next poll); there is no other form",
    )
    tray_poll.add_argument("--app-version", required=True, metavar="VERSION",
                           help="the tray app's own version, for the heartbeat")
    tray_poll.add_argument("--pid", type=int, required=True,
                           help="the tray app's Windows process id, for the heartbeat")
    tray_done = tray_sub.add_parser(
        "done",
        help="report what became of a claimed request: the tab opened, it "
             "certainly did not, or the app could not tell",
    )
    tray_done.add_argument("--id", required=True, help="the request's id, from `crr tray poll`")
    tray_answer = tray_done.add_mutually_exclusive_group(required=True)
    tray_answer.add_argument("--ok", action="store_true", help="the tab opened")
    tray_answer.add_argument(
        "--error", metavar="TEXT",
        help="no tab opened, and why (a refused request, a launcher that failed); "
             "crr then tries its own launchers",
    )
    tray_answer.add_argument(
        "--unconfirmed", metavar="TEXT",
        help="the launcher was started but the app cannot tell whether a tab "
             "appeared; crr reports that and opens nothing itself",
    )
    tray.set_defaults(func=_cmd_tray)

    # Shim-facing commands (called by the shell hooks, by absolute path).
    reg = sub.add_parser("register", help="[shim] journal a shell at start")
    reg.add_argument("--pid", type=int, required=True)
    reg.add_argument("--cwd", required=True)
    reg.add_argument("--shell", required=True, choices=contracts.SHELLS)
    reg.add_argument("--host", required=True, choices=contracts.HOSTS)
    reg.set_defaults(func=_cmd_register)

    lc = sub.add_parser("last-cmd", help="[shim] update a shell's last command / cwd")
    lc.add_argument("--pid", type=int, required=True)
    lc.add_argument("--cmd", required=True)
    lc.add_argument("--cwd", default=None)
    lc.set_defaults(func=_cmd_last_cmd)

    dereg = sub.add_parser("deregister", help="[shim] remove a shell's journal entry")
    dereg.add_argument("--pid", type=int, required=True)
    dereg.add_argument(
        "--reason", default="shell-exited", choices=contracts.ARCHIVE_REASONS,
        help="archive reason for a still-claude-bearing entry (default: shell-exited). "
             "The reviver's exit-hook wrapper passes 'closed' for a clean /exit so the "
             "conversation is archived terminally, not revived.",
    )
    dereg.set_defaults(func=_cmd_deregister)

    cl = sub.add_parser(
        "claude-launch",
        help="[shim] journal a fresh claude session and print its session-id",
    )
    cl.add_argument("--pid", type=int, required=True)
    cl.add_argument("--session-id", default=None, help="use this sid instead of generating one")
    cl.add_argument("--skip-permissions", action="store_true", default=False,
                    help="record that claude was launched with --dangerously-skip-permissions")
    cl.set_defaults(func=_cmd_claude_launch)

    cr = sub.add_parser(
        "claude-resume",
        help="[shim] journal a resumed/continued claude session (guessed/verified sid)",
    )
    cr.add_argument("--pid", type=int, required=True)
    cr.add_argument("--cwd", required=True, help="cwd, to locate the transcript(s) to guess from")
    cr.add_argument("--session-id", default=None, help="explicit sid from --resume <sid>, if any")
    cr.add_argument("--skip-permissions", action="store_true", default=False,
                    help="record that claude was launched with --dangerously-skip-permissions")
    cr.set_defaults(func=_cmd_claude_resume)

    ce = sub.add_parser(
        "claude-exit",
        help="[shim] mark a shell's claude session ended (clean exit)",
    )
    ce.add_argument("--pid", type=int, required=True)
    ce.add_argument("--clean", action="store_true",
                    help="the user ended the conversation with /exit: "
                         "also retire every crashed copy of it (#144)")
    ce.set_defaults(func=_cmd_claude_exit)

    rca = sub.add_parser(
        "remote-control-args",
        help="[shim] print the args (one per line) that enable Remote Control on this "
             "launch, or nothing when disabled/untracked",
    )
    rca.add_argument("--pid", type=int, required=True, help="the shell's pid")
    rca.set_defaults(func=_cmd_remote_control_args)

    conf = sub.add_parser(
        "conflict-check",
        help="[shim] refuse to start a second claude on a live conversation",
    )
    # Neither is required at the argparse level, and deliberately not a
    # required mutually-exclusive group: three shims call this, and a
    # group would change the error surface for all of them. The command
    # errors explicitly when given neither.
    conf.add_argument("--sid", help="the conversation being resumed explicitly")
    conf.add_argument(
        "--cwd",
        help="[#68] no explicit sid (`--continue`): predict the conversation "
             "from the newest transcript in this directory and check that",
    )
    conf.set_defaults(func=_cmd_conflict_check)

    repair = sub.add_parser(
        "repair-check",
        help="[shim] read/clear a session's relaunch/close flag",
    )
    repair.add_argument("--pid", type=int, required=True)
    repair.add_argument("--clear", action="store_true")
    repair.set_defaults(func=_cmd_repair_check)

    shim = sub.add_parser(
        "shim",
        help="print the shell shim to source from your rc file",
    )
    shim.add_argument("shell", choices=SHIM_SHELLS)
    shim.add_argument(
        "--crr-bin",
        default=None,
        help="absolute path to bake into the shim (default: this crr binary)",
    )
    shim.set_defaults(func=_cmd_shim)

    return parser


# Shells that have a shim template. Keep in sync with the
# crr/shims/crr.<shell> files.
SHIM_SHELLS = ("bash", "zsh", "fish")


def _resolve_service_bin(explicit: str | None) -> str:
    """The crr a SERVICE unit should run: the deployed copy when one exists.

    Services mutate real session state unattended, so they must not follow
    the development working tree (#61). Falls back to the ordinary
    resolution when nothing is deployed, which keeps a fresh checkout
    working exactly as before.
    """
    if explicit:
        return explicit
    deployed = deploy.deployed_bin(state_dir.state_dir())
    if deployed.exists():
        return str(deployed)
    return _resolve_crr_bin(None)


def _live_claude_count(entries, owners) -> int:
    """How many journaled sessions have a LIVE claude process right now.

    Counting entries instead of owners would keep the machine awake for
    conversations that already ended — a journal row is a record, not a
    heartbeat. A pid missing from ``owners`` is not live: absent is not
    alive.
    """
    return sum(1 for e in entries if owners.get(e["pid"]))


def _power_holder(system: str, wsl: bool, max_hours: float | None = None):
    """The PowerHolder for this host.

    WSL is checked FIRST and deliberately. `platform.system()` returns
    "Linux" there, so the obvious detect()-shaped selection would pick
    systemd-inhibit — which runs inside the VM and cannot touch the
    Windows host's power state. It would hold successfully, report
    success, and protect nothing.
    """
    cap = cfg.DEFAULTS["power_block_max_hours"] if max_hours is None else max_hours
    if wsl:
        return power_hold_windows.WindowsPowerHolder(max_hours=cap)
    if system == "Linux":
        return power_hold_linux.LinuxPowerHolder()
    if system == "Darwin":
        return power_hold_macos.MacPowerHolder()
    if system == "Windows":
        return power_hold_windows.WindowsPowerHolder(max_hours=cap)
    raise NotImplementedError(f"no power-hold adapter for {system!r} yet")


def _power_source(system: str, timeout: float):
    """The PowerSource for this host.

    Unlike the HOLD, WSL needs no interop here: WSL2 passes the Windows
    host's battery through sysfs, measured 2026-08-12.
    """
    if system == "Darwin":
        return power_source.MacPowerSource(timeout)
    return power_source.SysfsPowerSource()


def _power_poll_once(holder, source, entries, owners, config) -> power.Decision:
    """One decide-and-apply step. Returns the Decision so callers can report it.

    The AC probe is consulted ONLY when the answer can change the outcome
    — a probe that is never called cannot fail, and on a desktop the
    question is meaningless.

    Nothing here remembers what is held: the holder owns that, and a second
    copy of the state would be a second thing to get wrong.
    """
    live = _live_claude_count(entries, owners)
    requires_ac = bool(config.get("power_block_requires_ac"))
    on_ac = source.on_ac() if requires_ac else True
    decision = power.decide(
        live_sessions=live,
        on_ac=on_ac,
        mode=str(config.get("power_block")),
        requires_ac=requires_ac,
    )
    if decision.want:
        holder.hold(decision.want, decision.reason)
    else:
        holder.release()
    return decision


def _power_entries_and_owners(store, probe):
    """Journaled claude sessions and their live owner pids (one snapshot)."""
    entries = [e for e in store.scan().entries if e.get("claude") is not None]
    owners = probe.claude_pids([e["pid"] for e in entries])
    return entries, owners


# The last-resort text for "crr has nothing to say about why". It is a
# LAST resort: every path that can name a real reason must do so before
# falling back here, and `want` in the snapshot means an unexplained
# nothing now renders as UNKNOWN rather than as a green all-clear.
_NO_REASON = "no reason recorded"


def _holder_withheld(holder) -> str | None:
    """The holder's own explanation for dropping part of a request, if it
    has one.

    `LinuxPowerHolder.withheld()` existed, said "for doctor", and was read
    by nothing but its own tests — so on `LidSwitchIgnoreInhibited=no`, or
    when logind's config is unreadable, the sleep half was silently
    dropped and nothing printed why (final fix wave, 2026-08-13). This is
    the one call site that surfaces it.

    `getattr`, not a default method on `ports.PowerHolder`: that Protocol
    is STRUCTURAL — the Mac and Windows holders satisfy it without
    subclassing, so a default body there would never run for them and the
    AttributeError would survive. `unmet()` cannot cover this case either:
    `capabilities()` is a static advertisement of what the PLATFORM can
    do, and this is a fact about THIS HOST's configuration.
    """
    method = getattr(holder, "withheld", None)
    if method is None:
        return None
    try:
        value = method()
    except Exception:                   # noqa: BLE001 - a diagnostic string
        # A holder that cannot even explain itself must not take down the
        # poll loop that is trying to record the explanation.
        return None
    return value if isinstance(value, str) and value else None


def _stamp_power_state(sd: Path, holder, decision: power.Decision) -> None:
    """Record what THIS process's holder ASKED FOR and actually holds, for
    a reader in a SEPARATE `crr power`/`crr doctor` process (fix round 1,
    2026-08-13; `want` added in the final fix wave).

    `holder.held()` is only ever trustworthy from inside the process that
    owns the hold — a fresh holder built by `crr power` has no handle to
    THIS one and would answer about a child it never spawned. That gap
    measured as the actual bug: a real `crr awake` holding, sampled from a
    separate `crr power`, reported "holding: nothing" while the hold was
    genuinely active. This is the one place with the truth, so this is
    the one place that writes it down.

    `held` ALONE was not enough truth. An empty `held` meant both "nothing
    was asked for" and "sleep was asked for and denied" — and the second
    rendered green. `want` is now stamped alongside it, and the reason
    stamped for an unfulfilled request is the HOLDER's `withheld()`, not
    the literal placeholder that used to go to disk.
    """
    held = holder.held()
    missing = decision.want - held
    if not decision.want:
        # Nothing was asked for: `decide()` owns the explanation, and the
        # holder's `withheld()` must NOT be consulted. `LinuxPowerHolder`
        # clears `_withheld` in `hold()` but not in `release()`, and the
        # poll loop calls `release()` on every idle poll — reading it here
        # would stamp the LAST hold's reason ("not blocking sleep: ...")
        # onto a snapshot whose real reason is "no live claude session".
        reason = decision.withheld or _NO_REASON
    elif not missing:
        # Everything asked for was obtained: the OS-facing reason is the
        # one that matters, and it is what the blocking UI already shows.
        reason = decision.reason
    else:
        # Some or all of the request was dropped. The holder is the only
        # thing that knows why.
        withheld = _holder_withheld(holder)
        if not held:
            # NOTHING was obtained. `decision.reason` is the OS-facing
            # "why crr wants this" text and would read as an explanation
            # of the failure it is not; the holder's reason or an honest
            # blank are the only two truthful options.
            reason = withheld or _NO_REASON
        elif withheld:
            # A PARTIAL hold has two facts and must lose neither: why crr
            # is holding at all, and why the rest was dropped.
            reason = f"{decision.reason}; {withheld}"
        else:
            reason = decision.reason
    power_state.write(sd, power.snapshot(held, reason, os.getpid(), time.time(),
                                         want=decision.want))


def _cmd_awake(args: argparse.Namespace) -> int:
    """[service] Hold the machine awake while a Claude session is live.

    Runs until stopped. The hold is a child of THIS process, so stopping
    this loop is what releases it — there is no other handle. The
    `finally` is therefore load-bearing, not tidiness.

    The config is loaded once here and reused for the FIRST poll, then
    re-read at the bottom of every subsequent iteration — turning the
    feature off must not require restarting the unit.
    """
    system = platform.system()
    wsl = host.is_wsl()
    config = _load_config()
    try:
        holder = _power_holder(system, wsl, config.get("power_block_max_hours"))
    except NotImplementedError as exc:
        print(f"crr awake: {exc}", file=sys.stderr)
        return 2
    source = _power_source(system, config.get("interop_timeout_seconds"))
    sd = state_dir.state_dir()
    store = JournalStore(sd)
    rc = 0

    # SIGTERM -> KeyboardInterrupt. `systemctl --user stop crr-awake` sends
    # SIGTERM, and Python installs a converting handler for SIGINT but NOT
    # for SIGTERM -- an unhandled SIGTERM terminates the process at once,
    # skipping `except`/`finally` entirely (verified empirically: a bare
    # `kill -TERM` on an unmodified loop exits 143 with neither branch
    # run). Routing SIGTERM through the same KeyboardInterrupt path the
    # tests exercise is what makes "the unit was stopped" and "the
    # simulated stop in the test" the same code path here, not two.
    def _stop(signum, frame):  # noqa: ARG001 - required signal handler shape
        raise KeyboardInterrupt

    # SIGINT needs no handler installed here -- Python's own default SIGINT
    # disposition already raises KeyboardInterrupt, which is exactly the
    # stop signal the loop below already catches. It IS captured here
    # (unchanged) so the release-guard below has something correct to
    # restore afterward, mirroring SIGTERM exactly.
    previous_sigterm = signal.signal(signal.SIGTERM, _stop)
    previous_sigint = signal.getsignal(signal.SIGINT)
    try:
        try:
            while True:
                probe = process_probe.PsProcessProbe(config.get("interop_timeout_seconds"))
                entries, owners = _power_entries_and_owners(store, probe)
                decision = _power_poll_once(holder, source, entries, owners, config)
                _stamp_power_state(sd, holder, decision)
                if args.once:
                    break
                time.sleep(config.get("power_poll_seconds"))
                config = _load_config()   # re-read: turning it off must not need a restart
        except KeyboardInterrupt:
            pass
        except Exception as exc:            # noqa: BLE001 - see finally
            print(f"crr awake: {exc}", file=sys.stderr)
            rc = 1
        finally:
            # LOAD-BEARING, unconditionally, INCLUDING a clean --once exit.
            # The hold is a CHILD PROCESS bounded by this process's
            # lifetime, not a durable OS-level reservation this process can
            # walk away from: on Linux/macOS the child
            # (`systemd-inhibit ... sleep infinity` / `caffeinate -i`) is
            # spawned with stdin=DEVNULL, so it has NO liveness channel back
            # to a dead parent and would sit there forever, reparented, with
            # no handle and no visible cause. Skipping this for --once was
            # tried and measured to leak exactly that: the child is alive
            # immediately after --once returns; on Windows/WSL only the
            # stdin-EOF fallback eventually reaps it (~6s later) -- and
            # relying on that fallback for the ORDINARY exit path is the
            # thing this whole function exists to avoid depending on.
            #
            # A second stop signal landing WHILE this release is running
            # (double Ctrl-C = two SIGINTs, or a second SIGTERM from
            # `systemctl restart`) must not abort it with the handle
            # already gone -- release ladders run up to 15s (systemd-inhibit
            # teardown, the Windows child's stop sequence). Ignore BOTH
            # signals for the duration of release specifically, not by
            # leaving whatever handler preceded ours in place: for SIGTERM
            # that is usually SIG_DFL (instant kill); for SIGINT it is
            # ordinarily Python's default handler, which raises
            # KeyboardInterrupt right back into the middle of `release()`
            # -- verified: two SIGINTs during a release abort it the same
            # way two SIGTERMs did. The outer `finally` below still
            # restores the real previous handlers once release has
            # actually finished.
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            holder.release()
            # Same finally as the release, on purpose: a clean stop (or a
            # crash caught above) must not leave a state file describing a
            # hold that no longer exists — that would be the exact
            # "unknown becomes a positive claim" failure this file exists
            # to prevent, just moved to the OFF side instead of the ON
            # side.
            power_state.clear(sd)
    finally:
        # Restore whatever SIGTERM/SIGINT handling this process had before
        # -- `_cmd_awake` runs inside the same interpreter as every other
        # crr subcommand and, in tests, the same interpreter as the rest
        # of the suite. Leaving a raise-on-SIGTERM handler or an ignored
        # SIGINT installed process-wide after this command returns would
        # be a surprise to whatever runs next.
        signal.signal(signal.SIGTERM, previous_sigterm)
        signal.signal(signal.SIGINT, previous_sigint)
    return rc


def _power_report(sd: Path, config: cfg.Config) -> power.Report:
    """What crr is ACTUALLY holding, read from the awake loop's own
    cross-process state file — never by constructing a fresh holder and
    asking it `held()` (fix round 1, 2026-08-13: that measured as the
    bug — a fresh holder in `crr power`'s own process has no handle to a
    hold a SEPARATE `crr awake` process owns, and reported "holding:
    nothing" while a real hold was active).

    Staleness is judged against `power_poll_seconds *
    power_state_max_age_multiplier`: the loop is expected to restamp on
    every poll, so a report older than a few missed polls is exactly the
    "wedged loop" case `interpret()` turns into UNKNOWN rather than a
    trusted "nothing held".
    """
    probe = process_probe.PsProcessProbe(config.get("interop_timeout_seconds"))
    data = power_state.read(sd)
    pid_alive = False
    # `isinstance(data, dict)`, not `data is not None`: `data` may also be
    # `power.UNREADABLE` (fix round 2 — a corrupt/truncated file, distinct
    # from a genuinely missing one) or, in principle, a malformed shape
    # `interpret` hasn't validated yet. Only a real dict has a `pid` worth
    # reading; `interpret` below owns deciding what a bad shape MEANS.
    if isinstance(data, dict):
        writer_pid = data.get("pid")
        # >0 and not a bool, not just int: os.kill(0, 0) targets THIS
        # process's own group and os.kill(-N, 0) a process GROUP, both of
        # which read as "alive" — a corrupt/truncated file carrying pid 0
        # (or negative, or JSON `true`/`false`, which Python parses as a
        # bool that `isinstance(x, int)` alone would accept) alongside a
        # fresh-looking timestamp must not let a positive hold claim
        # through on garbage.
        if (isinstance(writer_pid, int) and not isinstance(writer_pid, bool)
                and writer_pid > 0):
            pid_alive = probe.is_alive(writer_pid)
    max_age = config.get("power_poll_seconds") * config.get("power_state_max_age_multiplier")
    return power.interpret(data, time.time(), pid_alive, max_age)


def _fresh_config(fallback: cfg.Config) -> cfg.Config:
    """The config as it is on disk now, for a "live" key read on the
    dashboard's poll path (`crr web` otherwise keeps the one it started with).

    ``_load_config`` with its stderr line left out: a bad config.toml falls
    back to ``fallback`` silently here, because this runs every few seconds
    and `crr doctor` and every CLI command already name the problem.
    """
    sd = state_dir.state_dir()
    try:
        return cfg.Config(cfg.load_toml_overrides(sd / "config.toml"),
                          overlay=ConfigOverridesStore(sd).read())
    except (cfg.ConfigError, ValueError, OSError):
        return fallback


def _keep_awake_view(sd: Path, fallback: cfg.Config,
                     entries: Sequence[Mapping[str, Any]],
                     owners: Mapping[int, Sequence[int]]) -> dict:
    """The dashboard's ``keep_awake`` (sessions v21): what `crr power`
    reports, from the same state file and the same decision.

    The power_* keys are "live", so they are read fresh. The live decision is
    only worked out when nothing is held, where it is the why-not; and its AC
    probe (a subprocess on macOS) only when the answer could change it.
    """
    config = _fresh_config(fallback)
    report = _power_report(sd, config)
    withheld = None
    if not report.unknown and not report.held:
        live = _live_claude_count(entries, owners)
        mode = str(config.get("power_block"))
        requires_ac = bool(config.get("power_block_requires_ac"))
        ac_matters = requires_ac and bool(power.MODES.get(mode)) and live > 0
        on_ac = (_power_source(platform.system(),
                               config.get("interop_timeout_seconds")).on_ac()
                 if ac_matters else True)
        withheld = power.decide(live_sessions=live, on_ac=on_ac, mode=mode,
                                requires_ac=requires_ac).withheld
    return power.keep_awake_view(report, _nothing_held_reason(report, withheld), _NO_REASON)


def _nothing_held_reason(report: power.Report, withheld: str | None) -> str:
    """Why nothing is held, for the "holding: nothing" line.

    ``withheld`` is the LIVE `decide()` answer to "why isn't crr holding
    anything for me right now" (e.g. "power_block is off") — computed
    fresh in THIS process, unlike `held()`, so it costs nothing to trust.
    It is usually the more useful of the two facts and goes first. The
    state file's own ``report.reason`` (e.g. "no keep-awake loop has
    reported") is appended when it says something different, so neither
    fact gets lost — dropping the live reason here was a regression fix
    round 1 caught: the original STOP condition on a `power_block=off`
    host expected to see "power_block is off" and briefly stopped naming
    it once the state file became the only source consulted.
    """
    reasons = [r for r in (withheld, report.reason) if r]
    deduped = list(dict.fromkeys(reasons))
    return " / ".join(deduped) if deduped else _NO_REASON


def _print_power_report(report: power.Report, withheld: str | None) -> None:
    """Render a Report for `crr power`.

    ``unknown`` and "holding nothing" must never look alike on screen —
    that conflation IS the bug this whole mechanism exists to end. Nor may
    a PARTIAL hold look like a complete one: `report.missing` is printed
    on its own line, because "crr is holding the machine awake" and "crr
    is holding half of what you asked for" are different promises.
    """
    if report.unknown:
        print(f"holding: unknown — {report.unknown}")
    elif report.held:
        # `report.reason` is None whenever the trusted snapshot carried an
        # empty or absent `reason`; f-stringing it printed the literal
        # "None" as if it were an explanation.
        print(f"holding: {', '.join(sorted(report.held))} — "
              f"{report.reason or _NO_REASON}")
        if report.missing:
            print(f"NOT holding: {', '.join(sorted(report.missing))} — "
                  f"asked for and not obtained")
        print("release with: crr power --release")
    else:
        print(f"holding: nothing — {_nothing_held_reason(report, withheld)}")


def _cmd_power(args: argparse.Namespace) -> int:
    """Report what crr is holding, or stop the loop that holds it."""
    system = platform.system()
    wsl = host.is_wsl()
    config = _load_config()
    if args.release:
        # There is no handle to another process's child: stopping the loop
        # IS the release. Anything else would be a button that looks like
        # it did something and did not.
        if system == "Darwin" and not wsl:
            cmds = [["launchctl", "bootout", f"gui/{os.getuid()}/{launchd.AWAKE_LABEL}"]]
        else:
            cmds = [systemd.stop_awake_command()]
        # NAME the thing being stopped before stopping it. `crr schtasks`
        # (the documented Windows/WSL install path) installs no keep-awake
        # task at all, so on such a host this shells to `systemctl` for a
        # unit that was never written — and a bare systemctl error with no
        # context is exactly the "button that looks like it did something
        # and did not" this command exists to avoid.
        print("stopping the keep-awake loop: " + " ".join(cmds[0]))
        ok = _run_commands(cmds, "power")
        if not ok and not (system == "Darwin" and not wsl):
            print(
                "crr power: the stop command failed. If this host was set "
                "up with `crr schtasks`, that path installs the watchdog "
                "and dashboard only — there is no crr-awake unit to stop. "
                "Stop the `crr awake` process directly (it holds the "
                "machine awake as its own child, so ending it IS the "
                "release), or install the unit with `crr systemd "
                "--install`.",
                file=sys.stderr,
            )
        sd = state_dir.state_dir()
        # Read/interpret the CURRENT state BEFORE deciding whether to
        # clear (fix round 3, 2026-08-13). Round 2's "clear
        # unconditionally" was itself a bug: fix round 2 measured a
        # crashed loop's stale file surviving a failed `--release` and
        # leaving `crr doctor` stuck at [WARN] forever -- but clearing
        # UNCONDITIONALLY, including when the stop failed and the loop is
        # actually still alive and current, measured worse. A wedged
        # loop (SIGSTOPped, the hold's child still alive) fails to stop,
        # and its state file's STALE TIMESTAMP was the only evidence of
        # the wedge (`unknown — last report is 43s old`); clearing it
        # anyway fabricated a fresh "holding: nothing — no keep-awake
        # loop has reported" while the hold was still genuinely active --
        # a false KNOWN-nothing standing in for a live claim, the exact
        # class this whole feature exists to end.
        #
        # FINAL FIX WAVE (2026-08-13): the "clear when the stop SUCCEEDED"
        # disjunct is gone. On the healthy path the post-stop
        # `_power_report` below ALREADY reports the writer pid as dead, so
        # `already_untrustworthy` covers it and the `ok` disjunct was pure
        # redundancy there -- it could only ever fire when the writer was
        # still alive and its report still fresh, which is precisely when
        # clearing is wrong. Measured: live writer pid, fresh
        # `held:["sleep"]`, `systemctl stop` exits 0 having stopped
        # nothing (the unit is loaded-but-inactive while a loop runs
        # OUTSIDE it -- a manual `crr awake`, the spec's own headless
        # escape hatch), the file is deleted, and the next read is
        # `never_reported=True`: "no keep-awake loop has reported", the
        # strongest false claim this type can make, over a hold that is
        # still active. So the rule is now one condition: clear only when
        # the claim was ALREADY untrustworthy (unreadable / dead writer /
        # stale / never written) -- never a fresh, currently-trustworthy
        # one, whatever the stop command returned.
        report = _power_report(sd, config)
        # `report.never_reported` (no file ever existed) is grouped with
        # the "already untrustworthy" cases: there is no live claim there
        # to protect, and clearing is a harmless no-op either way -- but
        # keeping it out of the "declined" branch matters for the stderr
        # message below, which would otherwise misdescribe a file that
        # never existed as "a currently live report".
        already_untrustworthy = report.unknown is not None or report.never_reported
        if already_untrustworthy:
            power_state.clear(sd)
        else:
            # Worded for BOTH outcomes of the stop command, which is the
            # point of dropping the `ok` disjunct: a fresh live report can
            # now survive a stop that EXITED ZERO (the unit stopped
            # nothing because the loop runs outside it). Saying "the stop
            # command failed" here would be a claim this branch no longer
            # knows to be true.
            print(
                "crr power: did NOT clear power.json -- it still describes "
                "a currently live report (a keep-awake loop that is alive "
                "and reporting fresh), so clearing it now would hide a "
                "hold that may still be active. This happens when a loop "
                "runs OUTSIDE the unit this command stops -- a manual "
                "`crr awake` -- in which case the stop can exit 0 having "
                "stopped nothing. Stop that loop, then re-run `crr power "
                "--release`.",
                file=sys.stderr,
            )
        return 0 if ok else 1

    try:
        holder = _power_holder(system, wsl, config.get("power_block_max_hours"))
    except NotImplementedError as exc:
        print(f"crr power: {exc}", file=sys.stderr)
        return 2
    sd = state_dir.state_dir()

    # `unmet`/`withheld` are platform-capability and live-config questions,
    # independent of whether a hold is active right now — safe to compute
    # here (unlike `held()`, `decide()`/`capabilities()` do no I/O and
    # answer about THIS process's own inputs, not another process's
    # child), and computed BEFORE the report print so its `withheld` can
    # be folded into the "holding: nothing" line.
    source = _power_source(system, config.get("interop_timeout_seconds"))
    probe = process_probe.PsProcessProbe(config.get("interop_timeout_seconds"))
    store = JournalStore(sd)
    entries, owners = _power_entries_and_owners(store, probe)
    live = _live_claude_count(entries, owners)
    requires_ac = bool(config.get("power_block_requires_ac"))
    on_ac = source.on_ac() if requires_ac else True
    decision = power.decide(live_sessions=live, on_ac=on_ac,
                            mode=str(config.get("power_block")),
                            requires_ac=requires_ac)

    _print_power_report(_power_report(sd, config), decision.withheld)

    missing = power.unmet(holder.capabilities(), decision.want)
    if missing:
        print(f"unavailable on this platform: {', '.join(missing)}")
    return 0


def _resolve_crr_bin(explicit: str | None) -> str:
    if explicit:
        return explicit
    # Prefer the absolute path of the crr that is generating the shim, so
    # the baked path points at exactly this install ([lesson: PATH
    # poisoning] — never a bare PATH lookup at shim runtime).
    argv0 = os.path.realpath(sys.argv[0]) if sys.argv and sys.argv[0] else ""
    if argv0 and os.path.basename(argv0).startswith("crr") and os.path.exists(argv0):
        return argv0
    found = shutil.which("crr")
    return found or argv0 or "crr"


def _repo_root() -> Path:
    """The checkout this crr was imported from."""
    return Path(__file__).resolve().parent.parent


def _web_unit_refusal(who: str, doing: str, act: str, then: str, *,
                      unknown: bool = False) -> str:
    """Why crr will not stop or restart crr-web, and what to run instead.

    #140: a crr-web unit from before KillMode=process ends its whole cgroup on
    a stop or restart, and that cgroup holds the tmux servers the dashboard's
    Reopen and Restore started, so the conversations in them end too.
    ``crr systemd --install`` rewrites the unit with KillMode=process and
    restarts nothing, after which ``then`` is safe. Shared by ``crr deploy``
    and ``crr service stop`` so the two say the same thing. ``unknown`` is
    for when the loaded KillMode could not be read at all.
    """
    why = ("crr could not read its loaded KillMode, so a " + act + " might"
           if unknown else
           "its installed unit predates KillMode=process, so a " + act + " would")
    return (f"{who}: NOT {doing} crr-web.service — {why} kill "
            "sessions restored from the dashboard. Run `crr systemd "
            f"--install` (rewrites the units; restarts nothing), then `{then}`.")


def _cmd_deploy(args: argparse.Namespace) -> int:
    """Install the current commit as the copy the SERVICES run (#61).

    The watchdog and dashboard used to run the development working tree via
    an editable install, so an unsaved edit reached a process that mutates
    real session state within one timer interval. They now run from here,
    and this command is the only thing that moves it.
    """
    sd = state_dir.state_dir()
    marker = deploy.marker_path(sd)
    root = _repo_root()
    marker_repo = deploy_io.read_marker_repo(marker)
    # Resolved ONCE, here, before it is either probed or persisted. A
    # relative `--repo .` (an entirely ordinary invocation, not an
    # adversarial one) would otherwise be written into the marker
    # verbatim; the NEXT deploy re-invoked through the PATH-linked copy
    # resolves the marker against ITS OWN cwd, not the cwd this deploy
    # ran from, and can silently build from an unrelated repo that
    # happens to be a checkout there. Matches `_repo_root()`, which
    # already calls `.resolve()` on `__file__`.
    explicit_repo = (str(Path(args.repo).expanduser().resolve())
                      if args.repo else None)
    # `crr deploy` re-invoked through the symlink it just created has
    # `__file__` inside a venv's site-packages, not a checkout — `root`
    # alone would leave it nothing to build from. Fall back through
    # --repo, then the checkout crr was imported from, then the checkout a
    # previous successful deploy recorded (#deploy-repo-resolution).
    repo = deploy.resolve_repo(
        explicit=explicit_repo,
        explicit_is_checkout=bool(explicit_repo) and deploy_io.is_checkout(Path(explicit_repo)),
        repo_root=root,
        repo_root_is_checkout=deploy_io.is_checkout(root),
        marker_repo=marker_repo,
        marker_repo_is_checkout=bool(marker_repo) and deploy_io.is_checkout(Path(marker_repo)),
    )
    if repo is None:
        print(f"crr deploy: {deploy.no_checkout_refusal(explicit_repo)}", file=sys.stderr)
        return 2
    dirty = deploy_io.is_dirty(repo)
    stop = deploy.refusal(dirty=dirty, force=args.force)
    if stop:
        print(f"crr deploy: {stop}", file=sys.stderr)
        return 2
    sha = deploy_io.head_sha(repo)
    app = deploy.app_dir(sd)
    print(f"crr deploy: installing {sha[:7] if sha else 'working tree'} "
          f"from {repo} into {app}")
    err = deploy_io.build(app, repo, sha)
    if err:
        print(f"crr deploy: {err}", file=sys.stderr)
        return 1
    deploy_io.write_marker(marker, sha, _now(), repo=str(repo))
    print(f"deployed {sha[:7] if sha else '(unknown commit)'} from {repo} to {app}")

    # Put `crr` on PATH pointing at the copy that was just deployed, so the
    # command works from anywhere and runs the same reviewed code as the
    # services — not whatever venv happens to be active. Done here rather
    # than by hand so it is re-created if the app dir is ever wiped.
    link = deploy.link_path(Path.home())
    refused = deploy.link_refusal(link)
    if refused:
        print(f"crr deploy: {refused}", file=sys.stderr)
    else:
        err = deploy_io.ensure_link(link, deploy.deployed_bin(sd))
        if err:
            print(f"crr deploy: {err}", file=sys.stderr)
        else:
            print(f"linked {link} -> the deployed copy")
            warn = deploy.path_warning(os.environ.get("PATH", ""), link)
            if warn:
                print(f"crr deploy: {warn}", file=sys.stderr)

    if args.no_restart:
        print("skipping service restart (--no-restart)")
        return 0
    # #140: restarting a crr-web without KillMode=process kills every session
    # a dashboard Reopen/Restore started. #181: decided from the unit systemd
    # has LOADED, like `crr service stop`, because that is what a restart acts
    # on; the unit file can be newer (no daemon-reload yet). Unknown is
    # refused too: a restart crr cannot vouch for must not run. Deployed
    # either way, but the running dashboard keeps the old code until it's safe.
    kill_mode = _web_kill_mode(_load_config().get("interop_timeout_seconds"))
    if kill_mode != "process":
        print(_web_unit_refusal("crr deploy", "restarting", "restart",
                                "systemctl --user restart crr-web.service",
                                unknown=kill_mode is None),
              file=sys.stderr)
    else:
        err = deploy_io.restart_service()
        if err:
            print(f"crr deploy: {err}", file=sys.stderr)
            # Only reached with the loaded KillMode just read as `process`,
            # so this restart is as safe as the one that was attempted.
            print("restart it manually: "
                  "systemctl --user restart crr-web.service")
        else:
            print("restarted crr-web.service")
    return 0


def _cmd_shim(args: argparse.Namespace) -> int:
    template = resources.files("crr.shims").joinpath(f"crr.{args.shell}").read_text(
        encoding="utf-8"
    )
    rendered = (template
                .replace("@CRR_BIN@", _resolve_crr_bin(args.crr_bin))
                .replace("@CRR_VERSION@", __version__)
                .replace("@CRR_DEFAULTS_V@", str(cfg.CONFIG_DEFAULTS_VERSION)))
    print(rendered, end="")
    return 0


def _check(label: str, ok: bool | None, detail: str = "") -> None:
    """Print one doctor-style line. ``ok`` is tri-state: ``None`` renders as
    its own mark (``unkn``), never coerced into ``ok`` or ``WARN`` — a read
    crr could not perform is neither a pass nor a failure (spec
    2026-08-14, Task 5: harden's ``Finding.ok`` is ``bool | None`` and
    ``crr harden``/``crr doctor`` share this one renderer so they always
    agree)."""
    if ok is None:
        mark = "unkn"
    else:
        mark = "ok  " if ok else "WARN"
    print(f"  [{mark}] {label}" + (f" — {detail}" if detail else ""))


# Human labels for harden.assess()'s Finding.key values, shared by `crr
# harden` and the doctor section below so the two commands read identically.
_HARDEN_LABELS = {
    "no_auto_reboot": "Windows Update: NoAutoRebootWithLoggedOnUsers",
    "active_hours": "Windows Update: active hours",
}


def _harden_supported(system: str, wsl: bool) -> None:
    """Raise, naming the platform, when there is no Windows Update to
    harden here — the same refuse-loudly shape as ``boot_identity.detect()``
    (an unsupported platform is a loud error, never a silently-wrong
    answer). WSL is checked first and deliberately, same reasoning as
    ``_power_holder``: ``platform.system()`` reports "Linux" inside WSL,
    but the Windows Update policy this command reads lives on the Windows
    host, not the Linux userland.
    """
    if wsl or system == "Windows":
        return
    raise NotImplementedError(
        f"no Windows Update to harden on {system!r} (not WSL, not Windows)")


def _print_harden_findings(
        findings: tuple[harden.Finding, ...], *, suggest_apply: bool = True) -> None:
    """Render harden.assess()'s Findings through `_check`, doctor's exact
    shape, so `crr harden` and `crr doctor` never disagree about what they
    found.

    Prints the remediation command when anything is a known gap
    (``Finding.ok is False``) — never when it's merely unknown, and never
    a claim about the *other* findings. crr may say it will apply a
    setting, never that the machine is protected — see
    crr/core/harden.py's module docstring.

    ``suggest_apply=False`` (fix round 2): when this renders a POST-apply
    readback, "fix with: crr harden --apply" is telling the user to rerun
    the exact command that just ran and did not stick — not a fix, just
    noise. Only the plain report path suggests it.
    """
    any_gap = False
    for finding in findings:
        label = _HARDEN_LABELS.get(finding.key, finding.key)
        _check(label, finding.ok, finding.detail)
        if finding.ok is False:
            any_gap = True
    if any_gap and suggest_apply:
        print("  fix with: crr harden --apply")


def _print_restart_measurement(config, state) -> None:
    """The half that keeps `--apply` honest: read Windows shutdown/restart
    events (crr.adapters.diagnostics_windows, the same reader `crr
    diagnose` uses) bounded to the last ``harden_restart_lookback_days``
    days, and report any that landed OUTSIDE the active-hours window —
    evidence the policy did not hold, even after it was applied.

    Measured against ``state.active_start``/``state.active_end`` -- the
    hours actually IN FORCE on the machine, read from the registry -- not
    the configured want-window. Efficacy is about what really governs
    Windows' behavior; a restart that lands inside the configured window
    but outside what is really in force is exactly the failure this
    measurement exists to catch, and measuring against the want-window
    would print a green checkmark over it (fix round 3, Critical 1). When
    the in-force hours are not knowable -- unreadable, or smart active
    hours means Windows chose the window itself -- this degrades to
    unknown rather than guessing which window to measure against.

    Never prints "protected" or "guarantee": Microsoft filed these
    policies under "Legacy Policies" on Windows 11 and there are credible
    reports of them being ignored, so a clean measurement here means only
    "no counterevidence yet", not "safe".
    """
    label = "Windows Update: restarts outside active hours"
    if state.active_start is None or state.active_end is None:
        _check(label, None,
               "cannot check restarts against active hours — they are "
               "unreadable")
        return
    if state.smart_hours is None:
        # Same unknown harden.assess() already renders for this state's
        # active_hours finding (harden.py): if crr cannot tell whether
        # smart hours overrides the configured window, it cannot vouch
        # that active_start/active_end are what is really in force.
        _check(label, None,
               "cannot check restarts against active hours — whether "
               "smart active hours is enabled could not be read, so which "
               "window is actually in force is unknown")
        return
    if state.smart_hours:
        _check(label, None,
               "cannot check restarts against active hours — smart active "
               "hours is on, so the window is Windows' choice")
        return
    start, end = state.active_start, state.active_end
    cmd = diagnostics_windows.winevent_command(
        diagnostics_windows.SHUTDOWN_EVENT_IDS, config.get("diagnose_event_cap"))
    try:
        text = run_capture(cmd, config.get("interop_timeout_seconds"))
    except Exception:
        _check(label, None, "could not read Windows restart history")
        return
    events = diagnostics_windows.parse_winevents(text)
    days = config.get("harden_restart_lookback_days")
    now = datetime.now()
    # Gate on lines that could plausibly be within the lookback window --
    # not the full, pre-lookback list (fix round 3, Minor 2: one ancient
    # but parseable line there was enough to disable the gate while the
    # actually-recent lines were entirely unparseable). within_lookback()
    # itself can't be reused for this check: it unconditionally drops
    # unparseable lines (correctly, for deciding what counts as evidence),
    # which would make its own parsed_count() trivially non-zero-or-empty
    # and blind to exactly the failure this gate exists to catch.
    gate_candidates = harden.within_lookback_or_unparseable(events, days, now)
    if gate_candidates and harden.parsed_count(gate_candidates) == 0:
        _check(label, None,
               f"read {len(gate_candidates)} restart-history line(s) in "
               f"the last {days} day(s) but could not parse any of their "
               "timestamps")
        return
    recent = harden.within_lookback(events, days, now)
    hits = harden.restarts_outside(recent, start, end)
    if hits:
        _check(label, False,
               f"{len(hits)} restart(s) in the last {days} day(s) landed "
               f"outside {start}:00-{end}:00 (the active hours in force) "
               "— the policy did not hold then")
        for line in hits:
            print(f"    {line}")
    else:
        _check(label, True,
               f"no restarts in the last {days} day(s) landed outside "
               f"{start}:00-{end}:00 (the active hours in force)")


# Exact wording, pinned by tests (fix round 2, Important 4: a whole-stdout
# substring check let a mutated, "protected"-claiming success line pass —
# assert against these exact sentences, not the surrounding output).
_APPLY_CONFIRMED_LINE = (
    "crr harden --apply: wrote the settings; a readback of the registry "
    "confirms both levers now match what was requested.")
_APPLY_DISAGREE_HEADLINE = (
    "crr harden --apply: wrote the settings, but a readback of the "
    "registry shows they did NOT take:")
_APPLY_UNKNOWN_HEADLINE = (
    "crr harden --apply: wrote the settings, but the registry could not "
    "be read back afterward to confirm they took:")
_APPLY_TRAILER = (
    "This is not a guarantee the machine is protected — Windows has "
    "been known to ignore these policies. Run `crr harden` again later; "
    "it reports any restart that lands outside the active-hours window "
    "as evidence the policy did not hold.")


def _cmd_harden_apply(config, want_start: int, want_end: int) -> int:
    """Write the hardening policy to HKLM — the only path in this command
    that changes the machine. Confirmation semantics (spec 2026-08-14,
    Task 6): no tty -> refuse and write nothing (unattended must never be
    the path that changes machine policy); tty + declined -> refuse and
    write nothing; tty + confirmed -> run the commands.

    Fix round 1, Important 2: ``_run_commands`` reporting every argv exited
    0 is not proof the registry now holds what was requested (that is
    exactly the shape the Critical fix closed one layer down — a write
    that silently no-ops but still exits 0). So a successful run is
    followed by a real readback through the same ``read_state``/
    ``harden.assess`` the plain report uses, and the readback's verdict —
    not the mere fact that the commands ran — is what gets printed.

    Fix round 2: the readback verdict is now three-way, not two, and the
    return code follows it. ``ok is False`` on any lever is a KNOWN
    disagreement (the registry demonstrably does not hold what was
    requested) and returns nonzero, same failure class as
    ``_run_commands`` returning False. ``ok is None`` with no ``False``
    (the readback itself could not be performed) is a separate, weaker
    claim -- unknown, not "confirmed broken" -- and gets its own headline
    and its own nonzero code, never the disagreement branch's language.
    Collapsing "the readback says it did not take" and "the readback
    could not be read" into one branch would print a known-negative
    headline over data crr never actually saw -- the null-results rule,
    applied to crr's own write path.
    """
    msg = harden.valid_span(want_start, want_end)
    if msg:
        print(f"crr harden --apply: {msg}", file=sys.stderr)
        return 2
    if not sys.stdin.isatty():
        print("crr harden --apply: refusing to write the registry without a "
              "terminal to confirm — rerun this interactively.",
              file=sys.stderr)
        return 3
    print("crr harden --apply will write to HKLM: "
          "NoAutoRebootWithLoggedOnUsers=1 and active hours "
          f"{want_start}:00-{want_end}:00. Windows will show a UAC prompt "
          "for each write.")
    try:
        answer = input("Apply? [y/N]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print("\ncrr harden --apply: aborted — nothing was written.",
              file=sys.stderr)
        return 3
    if answer not in ("y", "yes"):
        print("crr harden --apply: aborted — nothing was written.",
              file=sys.stderr)
        return 3
    cmds = harden_windows.apply_commands(want_start, want_end)
    if not _run_commands(cmds, "harden"):
        print("crr harden --apply: one or more writes FAILED (see above)",
              file=sys.stderr)
        return 1

    readback = harden_windows.read_state(timeout=config.get("interop_timeout_seconds"))
    findings = harden.assess(readback, want_start, want_end)
    any_disagrees = any(finding.ok is False for finding in findings)
    any_unknown = any(finding.ok is None for finding in findings)

    if not any_disagrees and not any_unknown:
        # "applied" (confirmed) is the only positive claim this may make.
        # Whether it holds under real Windows Update pressure is what the
        # next plain `crr harden` measures from restart events — never
        # assert that here, there's been no time for a restart yet.
        print(_APPLY_CONFIRMED_LINE)
        print(_APPLY_TRAILER)
        return 0

    if any_disagrees:
        # The exact case the Critical fix was closing one layer down: the
        # write commands exiting 0 is not proof the registry holds what
        # was asked for. Say so plainly, with the same per-lever detail
        # the plain report uses -- and don't suggest re-running the exact
        # command that just ran and did not stick.
        print(_APPLY_DISAGREE_HEADLINE)
        _print_harden_findings(findings, suggest_apply=False)
        return 1

    # Every finding came back unknown -- the readback itself could not be
    # performed. This must not share the disagreement branch's headline:
    # "could not read it" is not "confirmed it didn't take".
    print(_APPLY_UNKNOWN_HEADLINE)
    _print_harden_findings(findings, suggest_apply=False)
    return 4


def _cmd_harden(args: argparse.Namespace) -> int:
    """Report Windows Update hardening gaps and restart evidence, or (with
    ``--apply``) write the policy after explicit confirmation. The report
    path never writes the registry.
    """
    system = platform.system()
    wsl = host.is_wsl()
    try:
        _harden_supported(system, wsl)
    except NotImplementedError as exc:
        print(f"crr harden: {exc}", file=sys.stderr)
        return 2
    config = _load_config()
    want_start = config.get("harden_active_hours_start")
    want_end = config.get("harden_active_hours_end")

    if getattr(args, "apply", False):
        return _cmd_harden_apply(config, want_start, want_end)

    state = harden_windows.read_state(timeout=config.get("interop_timeout_seconds"))
    findings = harden.assess(state, want_start, want_end)
    _print_harden_findings(findings)
    _print_restart_measurement(config, state)
    return 0


def _cmd_qr(args: argparse.Namespace) -> int:
    """Print a scannable QR of this machine's dashboard URL via the ACTIVE
    tunnel provider (spec 2026-09-02) — tailscale by default, so the
    pre-tunnel behavior is unchanged. Degrades informationally (rc 0).
    ``--json`` prints the versioned payload the tray app draws its QR from."""
    config = _load_config()
    sd = state_dir.state_dir()
    try:
        sel = _tunnel_selection(config, sd)
    except ValueError as exc:
        print(f"crr qr: {exc}", file=sys.stderr)
        return 2
    # One port for the provider's setup hint and the loopback URL, so the two
    # can't disagree around a reinstall (R26).
    port = _resolved_dashboard_port(config, "crr qr")
    provider = _tunnel_provider(config, sel, dashboard_port=port)
    if getattr(args, "json", False):
        return _qr_json(config, provider, port,
                        settings.SettingsStore(sd).is_degraded())
    url = provider.advertise_url() if provider is not None else None
    if url is None:
        print(f"http://127.0.0.1:{port}/  (loopback only)")
        hint = provider.setup_hint() if provider is not None else None
        if hint:
            print(f"To reach it from your phone:  {hint}")
        return 0
    print(qr.to_terminal(url))
    print(url)
    return 0


def _qr_json(config: cfg.Config, provider, port: int, degraded: bool) -> int:
    """`crr qr --json`: a report, exit 0 whenever a valid payload is printed,
    including when there is no phone-reachable URL. A provider that raises
    degrades its field to null with a note on stderr, never a traceback, and
    sets ``degraded``. ``degraded`` comes in true when settings.json can't be
    read (the tunnel selection may have fallen back to config.toml). The
    setup hint is only asked for, and only reported, when there is no URL."""
    url = hint = None
    if provider is not None:
        try:
            url = provider.advertise_url()
        except Exception as exc:  # a report must not die on a provider bug
            degraded = True
            print(f"crr qr: could not get the {provider.name()} URL: {exc}",
                  file=sys.stderr)
        if not url:
            try:
                hint = provider.setup_hint()
            except Exception as exc:
                degraded = True
                print(f"crr qr: could not get the {provider.name()} setup hint: {exc}",
                      file=sys.stderr)
    loopback = f"http://127.0.0.1:{port}/"
    payload = {
        "contract": contracts.QR_CONTRACT_VERSION,
        "provider": provider.name() if provider is not None else None,
        "url": url or None,
        "loopback_url": loopback,
        "hint": hint or None,
        "dashboard_reachable": _dashboard_answers(
            loopback + "api/version", config.get("interop_timeout_seconds")),
        "degraded": degraded,
    }
    # Validate our own output before emitting it, as `crr status --json` does.
    contracts.validate_qr_payload(payload)
    print(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False))
    return 0


def _resolved_dashboard_port(config: cfg.Config, who: str, *,
                             say_unconfirmed: bool = False) -> int:
    """The port the dashboard actually answers on (R26).

    In order: the RUNNING crr-web's ``--port`` (its MainPID's argv), then the
    installed unit's, then the config's ``dashboard_port``. A changed setting
    only reaches the unit on reinstall, and the install's ``enable --now``
    does not restart a running crr-web, so the process can be on an older
    port than either. A disagreement with the config is noted on stderr
    (prefixed with the calling command ``who``).

    With neither a running crr-web nor an installed unit to read (macOS, or
    ``crr web`` started by hand), the config's port is all there is. A caller
    that ACTS on the port passes ``say_unconfirmed`` so that is said on
    stderr, not passed off as the dashboard's port (#182).
    """
    port = config.get("dashboard_port")
    actual = systemd.running_web_port(
        systemd.web_unit_props(config.get("interop_timeout_seconds")))
    where, fix = "running", _DASHBOARD_PORT_APPLY
    if actual is None:
        actual = systemd.installed_web_port(Path.home())
        where, fix = "installed", ["crr systemd --install"]
    if actual is None:
        if say_unconfirmed:
            print(f"{who}: could not tell which port the dashboard is running "
                  "on (no running or installed crr-web unit to read it from); "
                  f"using dashboard_port {port} from settings", file=sys.stderr)
        return port
    if actual != port:
        print(f"{who}: dashboard_port is {port} in settings but the "
              f"{where} dashboard uses {actual}; "
              f"run {', then '.join(fix)} to apply", file=sys.stderr)
    return actual


def _dashboard_answers(url: str, timeout: float) -> bool:
    """True only if a GET of ``url`` returns HTTP 200 within ``timeout``.

    ``/api/version`` is exempt from the dashboard's login gate (it is the
    probe the logged-out page polls), so a passphrase-protected dashboard
    still answers 200 and anything else means it is not up. Never raises;
    ignores proxy environment variables, since this is always loopback.
    """
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(urllib.request.Request(url), timeout=timeout) as response:
            return response.status == 200
    except Exception:
        return False


def _tunnel_selection(config: cfg.Config, sd) -> tunnel.TunnelSelection:
    """Effective tunnel selection: SettingsStore override ?? config default
    (the autokick layering pattern; spec 2026-09-02)."""
    override = settings.SettingsStore(sd).read_tunnel()
    return tunnel.select(
        config.get("tunnel_provider"),
        config.get("cloudflare_tunnel_name"),
        config.get("cloudflare_hostname"),
        override,
    )


def _web_allowed_hosts(config: cfg.Config, sd) -> set[str]:
    """Host allowlist: loopback + hostname + config extras + the effective
    cloudflare hostname (spec 2026-09-02 — no manual extras edit needed).
    A bad tunnel config never breaks web startup: selection errors are
    ignored here (the tunnel commands report them loudly)."""
    allowed = {"127.0.0.1", "localhost", "[::1]", socket.gethostname().lower()}
    allowed.update(h.lower() for h in config.get("host_allowlist_extras"))
    try:
        sel = _tunnel_selection(config, sd)
    except ValueError:
        return allowed
    if sel.hostname:
        allowed.add(sel.hostname.lower())
    return allowed


def _tunnel_provider(config: cfg.Config, sel: tunnel.TunnelSelection,
                     dashboard_port: int | None = None):
    """The adapter for ``sel.provider`` — None for "none". ``dashboard_port``
    is where the dashboard really answers (``_resolved_dashboard_port``), when
    the caller has it; the config's ``dashboard_port`` otherwise."""
    timeout = config.get("interop_timeout_seconds")
    if sel.provider == "tailscale":
        port = dashboard_port if dashboard_port is not None else config.get("dashboard_port")
        return tailscale.RealTailscale(timeout, dashboard_port=port)
    if sel.provider == "cloudflare":
        return cloudflared.RealCloudflared(timeout, sel.tunnel_name, sel.hostname)
    return None


def _tunnel_payload(config: cfg.Config, sd, dashboard_port: int | None = None) -> dict:
    """The /api/tunnel GET payload. Never raises: a corrupt override renders
    provider="invalid" with the ValueError text as health_detail (the modal
    must show the problem; a 500 would show nothing). ``dashboard_port`` is
    the port the calling dashboard serves on (#182), as for
    ``_tunnel_provider``."""
    store = settings.SettingsStore(sd)
    override = store.read_tunnel()
    try:
        sel = _tunnel_selection(config, sd)
    except ValueError as exc:
        return {
            "contract": contracts.TUNNEL_PAYLOAD_CONTRACT_VERSION,
            "provider": "invalid",
            "origin": "override" if override.get("provider") else "configured",
            "override": override.get("provider"),
            "override_tunnel_name": override.get("cloudflare_tunnel_name"),
            "override_hostname": override.get("cloudflare_hostname"),
            "config_default": config.get("tunnel_provider"),
            "cloudflare_tunnel_name": override.get("cloudflare_tunnel_name")
                or config.get("cloudflare_tunnel_name"),
            "cloudflare_hostname": override.get("cloudflare_hostname")
                or config.get("cloudflare_hostname"),
            "health": "unknown", "health_detail": str(exc),
            "url": None, "degraded": store.is_degraded(),
        }
    provider = _tunnel_provider(config, sel, dashboard_port=dashboard_port)
    if provider is None:
        health, detail, url = "none", "no tunnel provider selected", None
    else:
        h = provider.health()
        health, detail, url = h.state, h.detail, provider.advertise_url()
    return {
        "contract": contracts.TUNNEL_PAYLOAD_CONTRACT_VERSION,
        "provider": sel.provider, "origin": sel.origin,
        "override": override.get("provider"),
            "override_tunnel_name": override.get("cloudflare_tunnel_name"),
            "override_hostname": override.get("cloudflare_hostname"),
        "config_default": config.get("tunnel_provider"),
        "cloudflare_tunnel_name": sel.tunnel_name,
        "cloudflare_hostname": sel.hostname,
        "health": health, "health_detail": detail,
        "url": url, "degraded": store.is_degraded(),
    }


def _tunnel_action(config: cfg.Config, sd, action: str,
                   dashboard_port: int | None = None) -> dict:
    """Dashboard tunnel lifecycle. A refused start/stop is ok=False with the
    provider's message — a result the modal renders, never a 4xx/500.
    ``dashboard_port`` is the port the calling dashboard serves on, which is
    where ``up`` must point the tunnel (#182); the config's otherwise."""
    port = dashboard_port if dashboard_port is not None else config.get("dashboard_port")
    try:
        sel = _tunnel_selection(config, sd)
    except ValueError as exc:
        return {"ok": False, "message": str(exc),
                "tunnel": _tunnel_payload(config, sd, port)}
    provider = _tunnel_provider(config, sel, dashboard_port=port)
    if provider is None:
        return {"ok": False, "message": "tunnel provider is none — pick one first",
                "tunnel": _tunnel_payload(config, sd, port)}
    if action == "up":
        ok, msg = provider.start(port)
    else:
        ok, msg = provider.stop()
    return {"ok": ok, "message": msg, "tunnel": _tunnel_payload(config, sd, port)}


def _machines_payload(config: cfg.Config, sd) -> dict:
    """The launcher panel's /api/machines payload, following the ACTIVE
    tunnel provider (spec 2026-09-08, tunnel slice 2): tailscale keeps the
    existing tagged-peer list; cloudflare has no peer concept, so the
    launcher shows only this machine, at the tunnel's advertised URL. A
    corrupt/unknown override (ValueError) falls through to the tailnet
    path rather than raising — same "never break the launcher" posture as
    the rest of this module."""
    try:
        sel = _tunnel_selection(config, sd)
    except ValueError:
        sel = None
    if sel is not None and sel.provider == "cloudflare":
        provider = _tunnel_provider(config, sel)
        url = provider.advertise_url() if provider is not None else None
        rows = [tailnet.MachineRow(
            name=socket.gethostname().lower(),
            url=url or "",
            online=True,
            is_self=True,
            os="",
        )]
    else:
        # Lazy, like qr_svg_provider: a real tailscale status round-trip,
        # so this only runs when the launcher panel is opened, never on
        # the poll path.
        ts_adapter = tailscale.RealTailscale(config.get("interop_timeout_seconds"))
        status = ts_adapter.status()
        self_dns = ((status or {}).get("Self") or {}).get("DNSName")
        rows = tailnet.plan_launcher(status, tag=config.get("launcher_tag"), self_dnsname=self_dns)
    payload = {
        "contract": contracts.MACHINES_CONTRACT_VERSION,
        "machines": [row._asdict() for row in rows],
    }
    contracts.validate_machines_payload(payload)
    return payload


def _cmd_tunnel(args: argparse.Namespace) -> int:
    config = _load_config()
    sd = state_dir.state_dir()
    try:
        sel = _tunnel_selection(config, sd)
    except ValueError as exc:
        print(f"crr tunnel: {exc}", file=sys.stderr)
        return 2
    # #182: the port the dashboard really answers on, not the one in settings
    # (a changed dashboard_port only reaches the dashboard after a reinstall
    # and a restart). One value for `up`, for health and for the URL, so they
    # cannot disagree. `down` needs no port; `up` acts on it, so it says when
    # the settings value is all it had.
    port = None
    if args.action == "status" or (args.action == "up" and sel.provider != "none"):
        port = _resolved_dashboard_port(config, f"crr tunnel {args.action}",
                                        say_unconfirmed=args.action == "up")
    provider = _tunnel_provider(config, sel, dashboard_port=port)
    if provider is None:
        print(f"tunnel provider: none ({sel.origin}) — nothing to manage")
        if args.action == "status":
            _warn_other_providers_still_up(config, sel, port)
        return 0
    if args.action == "up":
        ok, msg = provider.start(port)
        if not ok:
            print(f"crr tunnel up: {msg}", file=sys.stderr)
            return 2
        url = provider.advertise_url()
        print(msg)
        if url:
            print(url)
        return 0
    if args.action == "down":
        ok, msg = provider.stop()
        print(msg, file=sys.stdout if ok else sys.stderr)
        return 0 if ok else 1
    # status — and name any OTHER provider still up, so switching never
    # tears something down behind the user's back (spec 2026-09-02).
    h = provider.health()
    print(f"provider: {provider.name()} ({sel.origin})")
    print(f"health: {h.state} — {h.detail}")
    url = provider.advertise_url()
    print(f"url: {url}" if url else "url: (not derivable)")
    _warn_other_providers_still_up(config, sel, port)
    return 0


def _warn_other_providers_still_up(config: cfg.Config,
                                   sel: tunnel.TunnelSelection,
                                   dashboard_port: int | None = None) -> None:
    """Print a note for any tunnel provider OTHER than the active/selected
    one (including when the selection is "none") that is still healthy, so
    `crr tunnel status` never claims nothing is running while something
    still is (spec 2026-09-02). ``dashboard_port`` as for ``_tunnel_provider``."""
    for other_name in ("tailscale", "cloudflare"):
        if other_name == sel.provider:
            continue
        other = _tunnel_provider(
            config, tunnel.TunnelSelection(other_name, sel.tunnel_name,
                                           sel.hostname, sel.origin),
            dashboard_port=dashboard_port)
        if other is not None and other.available() and other.health().state == "up":
            print(f"note: {other_name} is also up — `crr tunnel down` does not "
                  f"touch it; switch tunnel_provider and run down to stop it")


def _cmd_doctor(_args: argparse.Namespace) -> int:
    """Install-health checklist. Read-only; never changes anything."""
    print(f"crr {__version__}")
    print(
        "contracts: journal v"
        f"{contracts.JOURNAL_SCHEMA_VERSION}, sessions v{contracts.SESSIONS_CONTRACT_VERSION}, "
        f"diagnostics v{contracts.DIAGNOSTICS_CONTRACT_VERSION}, "
        f"archive v{contracts.ARCHIVE_CONTRACT_VERSION}, "
        f"config-defaults v{cfg.CONFIG_DEFAULTS_VERSION}, page v{web.PAGE_VERSION}"
    )
    # Which code the SERVICES are running (#61 / deploy-drift). Always
    # printed, never silent-on-match: "my fix is committed" and "my fix is
    # live" are otherwise indistinguishable, and an un-measurable
    # comparison (repo unknown, sha rebased away) must say so rather than
    # rendering nothing or guessing. A short 2s timeout per git probe, up
    # to three probes here, so a slow/missing git cannot make doctor hang.
    _sd = state_dir.state_dir()
    _deploy_timeout = 2
    _deployed_sha = deploy_io.read_marker(deploy.marker_path(_sd))
    if _deployed_sha is None:
        _ok, _detail = deploy.deploy_status(
            deployed_sha=None, repo_known=False, head_sha=None,
            is_ancestor=None, commits_behind=None)
    else:
        _marker_repo = deploy_io.read_marker_repo(deploy.marker_path(_sd))
        _root = _repo_root()
        _deploy_repo = deploy.resolve_repo(
            explicit=None,
            explicit_is_checkout=False,
            repo_root=_root,
            repo_root_is_checkout=deploy_io.is_checkout(_root),
            marker_repo=_marker_repo,
            marker_repo_is_checkout=bool(_marker_repo) and deploy_io.is_checkout(Path(_marker_repo)),
        )
        _head_sha = None
        _is_ancestor = None
        _commits_behind = None
        if _deploy_repo is not None:
            _head_sha = deploy_io.head_sha(_deploy_repo, timeout=_deploy_timeout)
            if _head_sha is not None and _head_sha != _deployed_sha:
                _is_ancestor = deploy_io.is_ancestor(
                    _deploy_repo, _deployed_sha, _head_sha, timeout=_deploy_timeout)
                if _is_ancestor:
                    _commits_behind = deploy_io.commits_behind(
                        _deploy_repo, _deployed_sha, _head_sha, timeout=_deploy_timeout)
        _ok, _detail = deploy.deploy_status(
            deployed_sha=_deployed_sha, repo_known=_deploy_repo is not None,
            head_sha=_head_sha, is_ancestor=_is_ancestor,
            commits_behind=_commits_behind)
    _check("deploy", _ok, _detail)

    # Platform integration.
    adapter = None
    current_boot_id = None
    try:
        adapter = boot_identity.detect()
        _check("boot-identity adapter", True, type(adapter).__name__)
        current_boot_id = adapter.current()
    except NotImplementedError as exc:
        _check("boot-identity adapter", False, str(exc))
    except (OSError, subprocess.CalledProcessError, ValueError):
        # detect() succeeded (the [ok] line above already printed) but
        # current() failed — e.g. a container with no
        # /proc/sys/kernel/random/boot_id, or a macOS host whose `sysctl`
        # call errored or returned unparseable output. `crr doctor`'s whole
        # job is to report problems, never crash before printing every
        # check that follows (config, systemctl, contract versions, ...);
        # current_boot_id simply stays None, which the tab-spawn-health
        # line below renders exactly as it does when boot identity isn't
        # available on this platform at all.
        pass
    tmux_path = shutil.which("tmux")
    _check("tmux (revival substrate)", tmux_path is not None,
           tmux_path or "MISSING — revival unavailable")
    _check("journalctl (diagnose)", shutil.which("journalctl") is not None,
           "" if shutil.which("journalctl") else "absent — diagnose degrades")

    # State.
    sd = state_dir.state_dir()
    store = JournalStore(sd)
    archive = ArchiveStore(sd)
    scan = store.scan()
    cards = [e for e in scan.entries if e.get("claude") is not None]
    _check("state dir", sd.exists(), str(sd))
    archive_scan = archive.scan()
    print(f"         {len(scan.entries)} shell(s) journaled, {len(cards)} with a claude "
          f"session, {len(archive_scan.records)} archived")
    for name, reason in scan.problems:
        _check(f"journal file {name}", False, reason)
    # #100: pre-reboot sessions that sit in the archive waiting for a
    # revival. With no tmux none can happen, and they are on no card; the
    # tmux line above says tmux is missing, this one says what that costs
    # right now. Tri-state: unknown without a boot identity, or when an
    # archive file that could be one of them cannot be read.
    _check(rescue.STRANDED_LABEL, *rescue.stranded_check(
        archive_scan.records, current_boot=current_boot_id,
        tmux_available=tmux_path is not None,
        unreadable=len(archive_scan.problems)))

    # Tab-spawn health: which launcher tier last opened a tab. Read from the
    # store, never probed — probing wt.exe opens a GUI window (spec
    # 2026-08-29). current_boot_id (resolved above, alongside the
    # boot-identity adapter check) flags a record left over from before the
    # last reboot (interop registration, PATH, and the alias state can all
    # change across a reboot); None when boot identity isn't available on
    # this platform, or its current() call failed, which doctor_line
    # renders exactly as it does today.
    #
    # Gated on is_wsl (finding 9, 2026-08-29 review): _tab_spawner only ever
    # selects a tiered (last_tier-reporting) spawner on the WSL branch —
    # macOS/native-Linux spawners never record, so an unconditional line
    # would read "not yet exercised" forever on hosts where a record is
    # never possible. Resolved once here and reused below for the power/
    # harden sections (`is_wsl_host`), same convention that section already
    # documents for itself.
    is_wsl_host = host.is_wsl()
    if is_wsl_host:
        _check(*tab_health.doctor_line(
            tab_health.TabHealthStore(sd).read(),
            current_boot_id=current_boot_id,
        ))

    # Config. Doctor's own parse attempt doubles as the source of `config`
    # for the systemctl check below — a second, independent _load_config()
    # call here would print its own "ignoring bad config" line on top of
    # this section's structured [WARN], the same fact said twice.
    #
    # The crr-owned overlay (config_overrides.json) is layered over it
    # exactly as _load_config does, so doctor judges the same config the
    # running loops use; an unreadable overlay gets its own structured line
    # here for the same reason as a malformed config.toml.
    overlay_store = ConfigOverridesStore(sd)
    overlay = overlay_store.read()
    overlay_path = sd / config_overrides.FILENAME
    toml_path = sd / "config.toml"
    if toml_path.is_file():
        try:
            config = cfg.Config(cfg.load_toml_overrides(toml_path), overlay=overlay)
            _check("config.toml", True, str(toml_path))
        except (cfg.ConfigError, ValueError, OSError) as exc:
            config = cfg.Config(overlay=overlay)  # same fallback _load_config() would use
            _check("config.toml", False, f"{toml_path}: {exc}")
    else:
        config = cfg.Config(overlay=overlay)
        print("  [ok  ] config.toml — none (using defaults); crr config --effective to view")
    if overlay_store.is_degraded():
        _check("config_overrides.json", False,
               f"{overlay_path}: cannot be read; using config.toml and defaults "
               "(fix or remove it)")
    elif overlay_path.is_file():
        _check("config_overrides.json", True,
               f"{overlay_path}: {len(overlay)} setting(s) override config.toml")

    # The opt-in SessionEnd hook (#170): whether crr's entry is in the user's
    # Claude Code settings. Read-only, like everything doctor does.
    _check(*_session_end_hook_line())
    # "Needs you": the opt-in Notification hook, and where (if anywhere) a
    # phone notification goes. The host only; never the topic or the token.
    _check(*_notification_hook_line())
    _check(*_notify_line())

    # The Windows tray app (#161): whether crr would hand it a tab right now.
    # Needs `config`, so it sits here rather than beside the tab-spawn line.
    # WSL only, like that line: nowhere else is there an app to hand to.
    if is_wsl_host:
        _check(*_tray_doctor_line(config))

    # Power hold (spec 2026-08-12, Task 6; state-file read fixed round 1,
    # 2026-08-13). Needs `config` (just resolved above), so this can't sit
    # right next to the boot-identity check — what matters is that `crr
    # doctor` never omits an active hold, not the exact position. Same
    # facts `crr power` prints: held/unknown, withheld, and — the point
    # macOS exists to prove — unavailable. `held`/`reason` come from the
    # awake loop's cross-process state file (`_power_report`), never from
    # asking a freshly-built holder to `held()` — a holder doctor
    # constructs here has no handle to a hold a SEPARATE `crr awake`
    # process owns, and asking it anyway is the exact bug this file exists
    # to prevent.
    power_system = platform.system()
    power_wsl = is_wsl_host  # same is_wsl() fact resolved above; avoid a second call
    try:
        power_holder = _power_holder(power_system, power_wsl,
                                     config.get("power_block_max_hours"))
    except NotImplementedError as exc:
        _check("power hold", False, str(exc))
    else:
        # Computed BEFORE the report check (unlike Task 6's original
        # order) so its `withheld` can be folded into "holding nothing" —
        # same fix, same reason, as `_cmd_power`.
        power_probe = process_probe.PsProcessProbe(config.get("interop_timeout_seconds"))
        power_entries, power_owners = _power_entries_and_owners(store, power_probe)
        power_live = _live_claude_count(power_entries, power_owners)
        power_requires_ac = bool(config.get("power_block_requires_ac"))
        power_source_adapter = _power_source(power_system, config.get("interop_timeout_seconds"))
        power_on_ac = power_source_adapter.on_ac() if power_requires_ac else True
        power_decision = power.decide(
            live_sessions=power_live, on_ac=power_on_ac,
            mode=str(config.get("power_block")), requires_ac=power_requires_ac,
        )

        power_report = _power_report(sd, config)
        if power_report.unknown:
            _check("power hold", False, f"unknown — {power_report.unknown}")
        elif power_report.held:
            # A PARTIAL hold is a WARN, not an [ok]: `unmet()` below
            # cannot catch it (the platform CAN do both — this host's
            # configuration is why crr didn't), so without this the user
            # who asked for sleep+shutdown and got only shutdown reads a
            # green check. `reason or _NO_REASON` for the same reason
            # `crr power` needs it: a trusted snapshot with an empty
            # reason rendered the literal "None".
            _detail = (f"holding {', '.join(sorted(power_report.held))}"
                       + (f" but NOT {', '.join(sorted(power_report.missing))}"
                          if power_report.missing else "")
                       + f" — {power_report.reason or _NO_REASON}; "
                       "release with: crr power --release")
            _check("power hold", not power_report.missing, _detail)
        else:
            # `never_reported` alone is not a WARN: `power_block=off` and
            # no loop ever having run is the correct, harmless default.
            # It IS a WARN when `power_block` names a real mode — a user
            # who asked for sleep-blocking and whose loop has never once
            # reported is not "configured off", they are "configured on
            # and getting nothing", and a green check here would be
            # exactly the "succeeds loudly, protects nothing" failure
            # this whole feature exists to end, just moved one level up
            # from the hold itself to the health check ABOUT the hold
            # (fix round 2, 2026-08-13).
            asked_for_real_blocking = str(config.get("power_block")) != "off"
            never_protected = power_report.never_reported and asked_for_real_blocking
            _check("power hold", not never_protected,
                   f"holding nothing — "
                   f"{_nothing_held_reason(power_report, power_decision.withheld)}")

        power_missing = power.unmet(power_holder.capabilities(), power_decision.want)
        if power_missing:
            _check("power hold capabilities", False,
                   f"unavailable on this platform: {', '.join(power_missing)}")

    # Windows Update hardening gaps (spec 2026-08-14, Task 5). Same
    # `harden.assess`/`Finding` shape and `_check` rendering `crr harden`
    # uses on its own — doctor must never omit a gap `crr harden` would
    # report. `power_wsl` was already resolved above (same is_wsl() fact);
    # reusing it avoids a second interop call. Silent (no section) on a
    # host with no Windows Update to harden at all, same as the
    # boot-identity/power sections degrade per-platform elsewhere here.
    if power_wsl or power_system == "Windows":
        harden_state = harden_windows.read_state(
            timeout=config.get("interop_timeout_seconds"))
        harden_findings = harden.assess(
            harden_state,
            config.get("harden_active_hours_start"),
            config.get("harden_active_hours_end"),
        )
        _print_harden_findings(harden_findings)

    # Reachable at boot (spec 2026-08-14, Task 8): the same
    # headless/login_only/unknown verdict `crr reachable-at-boot` reports,
    # folded into doctor so a boot task that stopped firing surfaces in the
    # standard health check instead of only showing up after a reboot that
    # didn't come back. Guarded the same way boot-identity above is: a
    # platform with no boot adapter (`_boot_facts` raises
    # ``NotImplementedError``) is silently skipped, not a crash — the
    # platform gate lives in `_boot_facts`/`_harden_supported`, not here.
    try:
        boot_facts = _boot_facts(power_system, power_wsl, config)
    except NotImplementedError:
        pass
    else:
        boot_verdict = boot_survival.interpret_boot(
            boot_facts.machine_boot, boot_facts.surface_boot,
            boot_facts.first_login, config.get("boot_headless_window_seconds"),
        )
        if boot_verdict.status == "headless":
            boot_ok: bool | None = True
        elif boot_verdict.status == "login_only":
            boot_ok = False
        else:
            boot_ok = None
        _check("reachable at boot", boot_ok,
               f"{boot_verdict.status} — {boot_verdict.detail}")

    # The reachability detector's own falsifiability (plan 2026-08-10, Task
    # 7). Claude Code never persists `replBridgeError`, so a bridge that
    # errors without running teardown leaves a stale session id and the
    # detector reads it as reachable. This count is how that gap gets tested
    # rather than argued about: if it is still 0 after a week of watching
    # `/rc` vanish on your own terminal, the detector is not seeing drops.
    #
    # Placed AFTER the config section on purpose — the inference only holds
    # if the sweep ran, and `remote_control_watch` is what decides that.
    kick_history = bridge_kicks.KickHistoryStore(sd)
    if kick_history.is_degraded():
        # Never print an unreadable file's 0 as a fact — here 0 is the
        # evidence that would disprove the detector, not an absence.
        _check("bridge drops observed", False,
               f"{sd / bridge_kicks.FILENAME} unreadable — the count is unknown, "
               "not zero (and the watchdog is auto-kicking nothing until it is "
               "fixed or removed)")
    else:
        seen = kick_history.observed_transitions()
        at = kick_history.last_transition_at()
        sid = kick_history.last_transition_sid()
        last = "none observed yet" if at is None else _iso_or_raw(at)
        if sid:
            last += f", {sid[:8]}"
        detail = f"{seen} reachable->unreachable (last: {last})"
        if not config.get("remote_control_watch"):
            # An UNQUALIFIED zero here would be read as "the detector swept
            # all week and saw nothing" when it means "no sweep ever ran" —
            # `_kick_dropped_bridges` returns on this flag before looking at
            # anything. Same principle as the degraded branch above: a
            # number is only evidence if the thing that produces it ran.
            detail += (
                " — remote_control_watch is off, so nothing is watching: "
                "this 0 is not evidence" if not seen else
                " — remote_control_watch is off; nothing is adding to this count")
        _check("bridge drops observed", True, detail)
    # The count above is history. This is now: how many live sessions the
    # watchdog cannot read at all (#179). Printed whatever the line above
    # said; a readable kick history says nothing about the state files.
    _check(reachability.COVERAGE_LABEL, *_autokick_coverage(
        cards, _KnownBoot(current_boot_id) if current_boot_id is not None else None,
        process_probe.PsProcessProbe(config.get("interop_timeout_seconds")), config))

    # The PATH revived sessions run with (#189, #191): which watchdog baked
    # it, and the claude it finds. The dirs captured from the owner's shell
    # (#205) come after it, so they only decide `claude` when the baked PATH
    # holds none.
    revival_path, revival_path_source = _installed_revive_path()
    if revival_path is not None:
        revival_full = revive_path.compose_revive_path(
            revival_path, interactive_path.read(sd))
        revival_extra = (len(revival_full.split(revive_path.PATH_SEP))
                         - len(revival_path.split(revive_path.PATH_SEP)))
        revival_claude = systemd.first_on_path("claude", revival_full)
        _check("revival PATH", revival_claude is not None,
               f"{revival_path} (from {revival_path_source})"
               + (f", then {revival_extra} dir(s) from the last shell that ran claude"
                  if revival_extra else "")
               + ("; claude: " + revival_claude if revival_claude else
                  "; no claude on it — revived sessions will exit at once"))
    elif is_wsl_host and scheduled_task.crr_tasks_installed(
            config.get("interop_timeout_seconds")):
        # Installed before #191. It revives as it always did; say what that
        # is, since the failure it risks is silent (#189).
        _check("revival PATH", False,
               "the Scheduled Task watchdog was installed without one, so it "
               "revives with wsl.exe's own PATH, where `claude` can be the "
               "Windows npm shim that exits at once; run crr schtasks --install "
               "to record one")

    # Which crr generated the installed artifacts (audit F10, #46). Each
    # carries `generated by crr <ver> (config-defaults vN)`; a stamp from
    # another crr, or none, is "cannot vouch for it" and not a failure.
    stamp_sets: list[tuple[str, list | None, str]] = []
    if power_system == "Linux":
        stamp_sets.append(("systemd units", systemd.installed_stamps(Path.home()),
                           "crr systemd --install"))
    elif power_system == "Darwin":
        stamp_sets.append(("launchd agents", launchd.installed_stamps(Path.home()),
                           "crr launchd --install"))
    if is_wsl_host:
        stamp_sets.append(("Scheduled Tasks",
                           scheduled_task.task_stamps(config.get("interop_timeout_seconds")),
                           "crr schtasks --install"))
    for stamp_kind, stamps, stamp_fix in stamp_sets:
        if stamps is None:
            _check(f"install stamp ({stamp_kind})", None,
                   "schtasks.exe did not answer, so crr cannot tell whether its "
                   "tasks exist or which crr generated them")
            continue
        stamp_verdict = artifact_stamp.verdict(stamps, artifact_stamp.current(), stamp_fix)
        if stamp_verdict is not None:
            _check(f"install stamp ({stamp_kind})", *stamp_verdict)

    # systemd units (installed? enabled?).
    ud = systemd.unit_dir(Path.home())
    for unit in (systemd.TIMER_NAME, systemd.WEB_SERVICE_NAME):
        installed = (ud / unit).is_file()
        enabled = ""
        if installed and shutil.which("systemctl"):
            try:
                r = subprocess.run(
                    ["systemctl", "--user", "is-enabled", unit],
                    capture_output=True, text=True,
                    timeout=config.get("interop_timeout_seconds"),
                )
                enabled = r.stdout.strip() or r.stderr.strip()
            except (subprocess.SubprocessError, OSError):
                enabled = "unknown"
        _check(f"unit {unit}", installed,
               f"{'enabled: ' + enabled if installed else 'not installed — run crr systemd --install'}")
    # Which claude a revival runs, against this shell's (#169). Here because
    # it reads the unit the lines above only count as installed.
    claude_verdict = _revival_claude_check()
    if claude_verdict is not None:
        _check(revive_path.CLAUDE_CHECK_LABEL, *claude_verdict)
    # 2026-09-08: logind silently skipped linger at boot and every user
    # service above was down for three days. The system-level fallback unit
    # is what makes the next such boot survivable — doctor names its absence
    # (detect-only; the consented install lives in reachable-at-boot).
    if platform.system() == "Linux":
        # Linger is the setting both lines around this one depend on: the
        # units above only start at boot, and only outlive a logout, while
        # it is on. The boot verdict further up can only report its absence
        # after a reboot that did not come back; this reads the setting
        # itself. Detect-only, and tri-state: loginctl failing (routine on
        # WSL2 with no logind session) is "unknown", never "off".
        linger_user = os.environ.get("USER") or os.environ.get("LOGNAME") or ""
        linger = boot_linux.linger_enabled(linger_user) if linger_user else None
        _check(
            "linger",
            linger,
            ("enabled" if linger else
             "off — user services (dashboard, watchdog) stop at logout and "
             "won't start at boot until someone logs in; run "
             "loginctl enable-linger" if linger is False else
             "state unreadable"),
        )
        fb_state = systemd.user_manager_fallback_state(
            config.get("interop_timeout_seconds"))
        _check(
            "user-manager fallback",
            {"installed": True, "missing": False}.get(fb_state),
            ("enabled" if fb_state == "installed" else
             "not installed — user services (dashboard, watchdog) won't "
             "start at boot if logind drops linger; run "
             "crr reachable-at-boot --install" if fb_state == "missing" else
             "state unreadable"),
        )
    # Scheduled saved starts: one line, and only when one is pending, was
    # missed, or was begun with no outcome on record.
    starts_verdict = _saved_starts_doctor(config, state_dir.state_dir())
    if starts_verdict is not None:
        _check(saved_starts.DOCTOR_LABEL, *starts_verdict)
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    config = _load_config()
    sd = state_dir.state_dir()
    store = JournalStore(sd)
    try:
        boot = boot_identity.detect()
    except NotImplementedError as exc:
        print(f"crr status: {exc}", file=sys.stderr)
        return 2
    probe = process_probe.PsProcessProbe(config.get("interop_timeout_seconds"))

    now = _now()
    if _guessed_upgradable(store, now):
        with mutation_lock(sd):
            _verify_guessed_sids(store, now)

    scan = store.scan()
    settings_store = settings.SettingsStore(sd)
    _owners = probe.claude_pids(
        [e["pid"] for e in scan.entries if e.get("claude") is not None])
    _running = process_probe.PsProcessController(
        config.get("interop_timeout_seconds")).running_sessions()
    # Resolved here, at call time (see `_reachability_by_sid`).
    read_states = _read_once(lambda: session_state.read_all())
    payload = status.assemble_sessions(
        scan.entries,
        boot,
        probe,
        tail_facts=_tail_facts_extractor(config),
        live_tmux_sessions=_live_tmux_sessions(config),
        attached_tmux_sessions=_attached_tmux_sessions(config),
        reachability_by_sid=_reachability_by_sid(
            scan.entries, probe, config, owners=_owners,
            read_session_state=read_states),
        claude_versions=_claude_versions(scan.entries, _owners, read_states()),
        # (#160) Running is either source. Stoppable is the command line only:
        # that is all Take over can find.
        running_sids=set(_running.sids),
        stoppable_sids=set(_running.named),
        claude_owners=_owners,
        context_tight_fraction=config.get("context_tight_fraction"),
        context_compact_fraction=config.get("context_compact_fraction"),
        autokick_config_default=config.get("remote_control_autokick"),
        autokick_global_override=settings_store.effective_global_autokick(),
        autokick_degraded=settings_store.is_degraded(),
        autokick_session_overrides=settings_store.read_session_overrides(),
        **_attention_inputs(sd, config, hook_installed=_attention_hook_installed()),
    )
    # Validate our own output before emitting it (the P7 validator doubles
    # as a debug guard — both surfaces validate their own output; the web
    # provider below runs the same check independently on its payload).
    contracts.validate_sessions_payload(payload)

    # Corrupt files are surfaced on stderr, never silently dropped.
    for name, reason in scan.problems:
        print(f"crr status: skipped unreadable journal file {name}: {reason}", file=sys.stderr)

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        _print_status_human(payload, max_strikes=config.get("zombie_strikes"))
    return 0


def _status_line(card: dict, max_strikes: int = cfg.DEFAULTS["zombie_strikes"]) -> str:
    if card["duplicate_group"]:
        # A guessed duplicate is a weaker claim than a verified/injected
        # one — collapsing both into the same [dup] tag would hide that
        # difference (audit P3: confidence travels with the data).
        dup = " [dup? guessed]" if card["sid_source"] == "guessed" else " [dup]"
    else:
        dup = ""
    # injected is the certain norm; only a non-injected sid_source is
    # worth the extra characters on an otherwise compact line.
    sid_tag = f" sid:{card['sid_source']}" if card["sid_source"] != "injected" else ""
    model = f" {card['model']}" if card["model"] else ""  # omitted when unknown
    # `parked` is the contract value; "restored" is what it means to a
    # reader, and it is the word the dashboard already shows. Printing the
    # raw enum here would describe one session with two different words
    # depending on which surface you looked at.
    # A parked session the user has already reopened reads "attached"
    # (#32) — the same distinction the dashboard badge draws — so the
    # restore list doesn't show "restored" against a session you are
    # already sitting in.
    if card["state"] == "parked":
        shown = "attached" if card.get("attached") else "restored"
    else:
        shown = card["state"]
    # Reviver hardening (spec 2026-08-29): escalation is user-visible. A
    # session climbing toward give-up says so; zero strikes stays clean.
    strikes = card.get("revive_strikes", 0)
    strike_tag = (f" ⚠ strike {strikes}/{max_strikes} — process died upon revival"
                  if strikes > 0 else "")
    held = " [running elsewhere]" if card.get("running_elsewhere") else ""
    # A session the opt-in Notification hook reported as waiting on the
    # person, and that still is (`attention.verdict`).
    waiting = card.get("attention")
    needs = f" [needs you: {waiting['kind']}]" if waiting else ""
    return (f"#{card['pid']} · {card['sid8']} [{shown}]{held}{needs}{model} "
            f"{card['cwd']}{dup}{sid_tag}{strike_tag}")


def _print_status_human(payload: dict,
                        max_strikes: int = cfg.DEFAULTS["zombie_strikes"]) -> None:
    sessions = payload["sessions"]
    if not sessions:
        print("no journaled sessions")
        return
    # (#31) Keep the main threads on top; demote worktree checkouts into a
    # section grouped under the repo they branch from, so a side-branch or
    # subagent session doesn't drown the top-level conversation.
    mains, worktrees = [], []
    for card in sessions:
        (worktrees if discovery.worktree_repo_and_name(card["cwd"]) else mains).append(card)
    for card in mains:
        print(_status_line(card, max_strikes))
    by_repo: dict[str, list[dict]] = {}
    for card in worktrees:
        repo, _name = discovery.worktree_repo_and_name(card["cwd"])
        by_repo.setdefault(repo, []).append(card)
    for repo, cards in by_repo.items():
        print(f"\n{repo} · worktrees ({len(cards)})")
        for card in cards:
            _repo, name = discovery.worktree_repo_and_name(card["cwd"])
            print(f"  {_status_line(card, max_strikes)} [worktree:{name}]")


def _cmd_recall(args: argparse.Namespace) -> int:
    """F1: query-scoped, capped transcript search — print-only, never
    re-injects into a live session (feeding recalled text back in would
    add tokens and could trigger the very compaction being worked around).
    """
    if args.pid is not None and args.sid is not None:
        print("crr recall: pass only one of --pid / --sid", file=sys.stderr)
        return 2
    if args.sid is not None and args.all:
        # --sid names one transcript; --all means "every transcript in the
        # cwd". Combined, --sid would be silently ignored and the scope
        # quietly widened to --all — reject rather than widen scope behind
        # the user's back.
        print("crr recall: --sid cannot be combined with --all", file=sys.stderr)
        return 2
    if args.pid is None and args.sid is None and not args.all:
        print("crr recall: specify --pid, --sid, or --all", file=sys.stderr)
        return 2
    if not args.query.strip():
        # An empty/whitespace-only query is a substring of every real turn
        # — reject it rather than silently matching the whole transcript.
        print("crr recall: query must not be empty", file=sys.stderr)
        return 2
    if args.sid is not None and not contracts.valid_session_id(args.sid):
        # A user-typed --sid may be junk (mirrors claude-launch's guard on a
        # user-typed --session-id): reject before it reaches find_transcript's
        # glob rather than treating an arbitrary string as a glob pattern.
        print(f"crr recall: {args.sid!r} is not a valid session id", file=sys.stderr)
        return 2

    config = _load_config()
    cap = config.get("recall_snippet_cap")
    limit = args.limit if args.limit is not None else config.get("recall_match_cap")

    sd = state_dir.state_dir()
    store = JournalStore(sd)

    entry = None
    if args.pid is not None:
        try:
            entry = store.read(args.pid)
        except (KeyError, contracts.ContractError):
            print(f"crr recall: no journal entry for pid {args.pid}", file=sys.stderr)
            return 2
        if not args.all and entry.get("claude") is None:
            print(f"crr recall: pid {args.pid} has no claude session", file=sys.stderr)
            return 2

    if args.all:
        cwd = args.cwd if args.cwd is not None else (entry["cwd"] if entry is not None else None)
        if cwd is None:
            print("crr recall: --all needs --cwd or --pid to derive one", file=sys.stderr)
            return 2
        matches = transcript_source.search_cwd(cwd, args.query, cap=cap)
    else:
        sid = args.sid if args.sid is not None else entry["claude"]["session_id"]
        matches = transcript_source.search_transcript(sid, args.query, cap=cap)

    if not matches:
        print(f"no matches for '{args.query}'")
        return 0

    # Most-recent-first, capped — shared with the dashboard recall provider
    # (transcript.rank_matches), so the CLI and web can't drift on ordering.
    ordered = transcript.rank_matches(matches, limit=limit)
    for m in ordered:
        ts = f" {m['timestamp']}" if m["timestamp"] else ""
        sid_tag = f" {m['session_id'][:8]}" if "session_id" in m else ""
        print(f"[{m['role']}]{ts}{sid_tag} {m['text']}")
    return 0


def _cmd_register(args: argparse.Namespace) -> int:
    try:
        boot = boot_identity.detect()
    except NotImplementedError as exc:
        print(f"crr register: {exc}", file=sys.stderr)
        return 2
    current_boot = boot.current()
    sd = state_dir.state_dir()
    store = JournalStore(sd)

    # Register-safety (recycled-pid guard for revival data): if an entry
    # already exists for this pid and carries a claude session, do not blindly
    # clobber it.
    claude = None
    tmux_session = None
    revive_strikes = 0
    with mutation_lock(sd):
        try:
            existing = store.read(args.pid)
        except (KeyError, contracts.ContractError):
            existing = None
        if existing is not None and existing.get("claude") is not None:
            if not classifier.same_boot(existing["boot_id"], current_boot):
                # Different boot => the old process is unambiguously gone
                # (reboot or stale). Preserve its session in the archive so
                # the reviver can bring it back, then register fresh.
                ArchiveStore(sd).archive(existing, "superseded-on-register", _now())
            else:
                # Same boot => can't distinguish an rc re-source (this same
                # live shell) from pid reuse. Keep the claude field in place:
                # never wipe a possibly-live session, never risk a duplicate.
                claude = existing["claude"]
                tmux_session = existing["tmux_session"]
                revive_strikes = existing["revive_strikes"]

        store.write(new_entry(
            pid=args.pid,
            cwd=args.cwd,
            host=args.host,
            shell=args.shell,
            boot_id=current_boot,
            now=_now(),
            claude=claude,
            tmux_session=tmux_session,
            revive_strikes=revive_strikes,
        ))
    return 0


def _cmd_last_cmd(args: argparse.Namespace) -> int:
    # Hot-path prompt hook: if the entry is gone (never registered, already
    # deregistered), do nothing rather than error into the user's prompt.
    sd = state_dir.state_dir()
    store = JournalStore(sd)
    with mutation_lock(sd):
        try:
            entry = store.read(args.pid)
        except (KeyError, contracts.ContractError):
            return 0
        entry["last_cmd"] = args.cmd
        if args.cwd is not None:
            entry["cwd"] = args.cwd
        entry["updated"] = _now()
        store.write(entry)
    return 0


def _cmd_deregister(args: argparse.Namespace) -> int:
    sd = state_dir.state_dir()
    store = JournalStore(sd)
    with mutation_lock(sd):
        try:
            entry = store.read(args.pid)
        except (KeyError, contracts.ContractError):
            entry = None
        reason = getattr(args, "reason", None) or "shell-exited"
        if entry is not None and entry.get("claude") is not None:
            ArchiveStore(sd).archive(entry, reason, _now())
        rescue.invalidate_markers(sd)
        store.remove(args.pid)
        if reason == "closed" and entry is not None and entry.get("claude"):
            # The tmux exit hook's clean /exit ends the conversation (#144).
            _retire_conversation(sd, store, entry["claude"]["session_id"],
                                 keep_pid=args.pid)
    return 0


def _attach_claude_session(
    sd: Path, pid: int, sid: str, sid_source: str, *, skip_permissions: bool = False,
) -> None:
    """Attach a claude session to a journaled shell, archiving a superseded one.

    Shared by claude-launch (injected) and claude-resume (guessed/verified).
    Under the mutation lock: the read-modify-write plus the superseded-archive
    must be atomic against the revive timer. A shell that was never registered
    has no entry to attach to — a no-op (claude-launch still prints its sid).
    """
    store = JournalStore(sd)
    with mutation_lock(sd):
        try:
            entry = store.read(pid)
        except (KeyError, contracts.ContractError):
            return
        # An existing claude field here is a dead one (the wrapper blocks while
        # claude runs; claude-exit clears it on any exit) — usually a reused
        # pid. Preserve it before overwriting or its revival data is lost.
        if entry.get("claude") is not None and entry["claude"]["session_id"] != sid:
            ArchiveStore(sd).archive(entry, "superseded-on-launch", _now())
        entry["claude"] = {
            "session_id": sid, "sid_source": sid_source, "started": _now(),
            "skip_permissions": skip_permissions,
        }
        entry = journal.upgrade_entry(entry)
        entry["updated"] = _now()
        store.write(entry)


def _record_interactive_path() -> None:
    """Record this process's PATH as the interactive shell's (#205).

    claude-launch and claude-resume run from the shim's `claude` wrapper in a
    fully started interactive shell, with that shell's PATH; `_real_tmux`
    appends its dirs to a revival's PATH. Login-time startup, where
    `register` and `rescue-check` run, is too early: ~/.local/bin and the
    rest are not on PATH yet.

    Strictly best-effort: nothing raised here may change the launch's exit
    status or output, so every Exception is swallowed. The cost is one small
    file write in front of claude.
    """
    try:
        interactive_path.record(state_dir.state_dir(), os.environ.get("PATH"), _now())
    except Exception:
        pass


def _cmd_claude_launch(args: argparse.Namespace) -> int:
    _record_interactive_path()
    # A wrapper-supplied or freshly generated sid is `injected` — certain,
    # never `guessed`. Print it (for the shim to pass to claude) even if the
    # shell was never registered, so claude still launches identifiably.
    sid = args.session_id or str(uuid.uuid4())
    if not contracts.valid_session_id(sid):
        # A user-typed --session-id may be junk (audit 2026-07-29): keep the
        # wrapper's contract of always printing a sid for claude to use, but
        # never journal it — claude itself will reject a non-UUID sid.
        print(sid)
        return 0
    _attach_claude_session(
        state_dir.state_dir(), args.pid, sid, "injected",
        skip_permissions=args.skip_permissions,
    )
    print(sid)
    return 0


def _cmd_claude_resume(args: argparse.Namespace) -> int:
    _record_interactive_path()
    # Resume / continue / picker launches carry no injected sid, so derive one
    # (audit P3): an explicit --resume <sid> is certain (verified if its
    # transcript exists), a --continue/picker launch is the newest transcript
    # (guessed). Journal it so a resumed session is revivable too — without
    # this it would be untracked. Prints nothing: claude already knows its
    # session from --resume/--continue.
    derived = resume.derive_resume_sid(
        args.session_id, transcript_source.list_transcripts(args.cwd)
    )
    if derived is None:
        return 0  # no explicit sid and no transcript to guess — leave untracked
    sid, sid_source = derived
    _attach_claude_session(
        state_dir.state_dir(), args.pid, sid, sid_source,
        skip_permissions=args.skip_permissions,
    )
    return 0


def _cmd_claude_exit(args: argparse.Namespace) -> int:
    # Clean exit: clear the claude field. A crash skips this call, leaving
    # claude set so the reviver knows the shell died mid-session.
    sd = state_dir.state_dir()
    store = JournalStore(sd)
    with mutation_lock(sd):
        try:
            entry = store.read(args.pid)
        except (KeyError, contracts.ContractError):
            return 0
        sid = (entry.get("claude") or {}).get("session_id")
        entry["claude"] = None
        entry["updated"] = _now()
        store.write(entry)
        if getattr(args, "clean", False) and sid:
            _retire_conversation(sd, store, sid, keep_pid=args.pid)
    return 0


def _retire_conversation(sd: Path, store: JournalStore, sid: str, *, keep_pid: int) -> None:
    """Wiring for ops.retire_conversation (#144); caller holds the lock.
    Best-effort: a clean exit must never fail because a probe did."""
    try:
        config = _load_config()
        ops.retire_conversation(
            store, ArchiveStore(sd), boot_identity.detect(),
            process_probe.PsProcessProbe(config.get("interop_timeout_seconds")),
            sid, keep_pid=keep_pid, now=_now())
    except Exception:
        pass


def _cmd_remote_control_args(args: argparse.Namespace) -> int:
    """[shim] The argv (one token per line, so an unquoted shell/fish
    command substitution splits it into the right words — see the shims)
    that enables Claude Code's Remote Control on this launch, or nothing.

    Called by the shim immediately before every launch/resume of claude
    (`--remote-control` is per-invocation, not sticky, so every launch has
    to ask fresh). Prints nothing when disabled or the shell is untracked
    (no cwd to derive a name from) — and on ANY error: a Remote Control
    label must never be able to break a claude launch.
    """
    try:
        config = _load_config()
        if not config.get("remote_control"):
            return 0
        entry = JournalStore(state_dir.state_dir()).read(args.pid)
        for token in reviver.remote_control_flag_argv(entry.get("cwd", "")):
            print(token)
    except Exception:
        return 0
    return 0


def _conflict_target(args: argparse.Namespace) -> tuple[str | None, bool]:
    """Return ``(sid_to_check, was_predicted)`` for a conflict check.

    An explicit ``--sid`` is taken as given. Otherwise the sid is derived
    from ``--cwd`` through the SAME function the shim's no-sid resume path
    already uses to journal one (``resume.derive_resume_sid``), so the
    conversation crr refuses to duplicate and the conversation crr records
    can never disagree — two predictors would eventually drift.
    """
    if args.sid:
        return args.sid, False
    if not args.cwd:
        return None, False
    derived = resume.derive_resume_sid(
        None, transcript_source.list_transcripts(args.cwd)
    )
    if derived is None:
        return None, True
    return derived[0], True


def _cmd_conflict_check(args: argparse.Namespace) -> int:
    """[shim] Refuse to start a second claude on a conversation that already
    has one (#48).

    The dashboard card reports a conflict after both agents exist. This
    stops the second from being created, which is the only point at which
    the situation is still free to avoid.

    Exit 0 means clear to launch. Non-zero means the shim must not launch.
    A conflict with no tty aborts: unattended must never be the path that
    starts the duplicate. With a tty the user chooses, and there is no third
    "carry on anyway" — leaving both running is the failure.

    Two ways in. ``--sid`` is an explicit resume: the conversation is
    stated, so the check is exact. ``--cwd`` is `--continue` (#68), which
    resolves its conversation inside claude — after the last point crr
    could intervene — so there is no sid to be given one. crr predicts it
    the same way ``claude-resume`` already does on that exact path: the
    newest transcript in the cwd.

    A prediction can be wrong, and the wrong direction is destructive —
    offering to kill a session the user was not about to resume. Three
    things keep that cheap rather than dangerous: the refusal names the
    sid, it says the sid was derived from the newest transcript so a wrong
    guess is visible before answering, and anything other than an explicit
    "k" aborts. What the prediction misses is still caught after the fact
    by the dashboard's conflict card (``status._conflicting_sids``), which
    needs no prediction at all — this only moves the catch earlier, to
    while it is still free.

    NOT covered, deliberately: a bare ``--resume`` with no sid opens
    claude's interactive picker, where the user may choose any
    conversation. Predicting "the newest" there would force a kill choice
    about a session they were not going to open. That case is left to the
    post-hoc card.
    """
    sd = state_dir.state_dir()
    store = JournalStore(sd)
    config = _load_config()
    sid, predicted = _conflict_target(args)
    if sid is None:
        if not (args.sid or args.cwd):
            print("crr conflict-check: need --sid or --cwd", file=sys.stderr)
            return 2
        return 0  # nothing to resume from this cwd — nothing to conflict with
    probe = process_probe.PsProcessProbe(config.get("interop_timeout_seconds"))
    sessions = [e for e in store.scan().entries if e.get("claude") is not None]
    owners = probe.claude_pids([e["pid"] for e in sessions])
    pids = status.owners_of_sid(sessions, owners, sid)
    if len(pids) < 1:
        return 0  # nothing else is on this conversation
    listed = ", ".join(str(p) for p in pids)
    # Predicted sids say so. "is already live" states a fact; for a guess
    # that would be a claim crr has not earned, and the user needs to be
    # able to notice it is wrong before choosing to kill something.
    subject = (f"the newest transcript here ({sid[:8]}) — what `--continue` "
               "would resume — is already live"
               if predicted else f"{sid[:8]} is already live")
    warning = (f"crr: {subject} as pid(s) {listed}. Starting "
               "another claude on it would give one conversation two agents, both "
               "writing to the same transcript.")
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print(f"{warning} Refusing to start a second one.", file=sys.stderr)
        return 3
    print(warning, file=sys.stderr)
    try:
        answer = input("End the existing one and continue? [k]ill / [a]bort: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print("\ncrr: aborted — nothing started, nothing killed.", file=sys.stderr)
        return 3
    if answer not in ("k", "kill"):
        print("crr: aborted — the existing session is untouched.", file=sys.stderr)
        return 3
    boot = boot_identity.detect()
    flags = FlagStore(sd)
    controller = process_probe.PsProcessController(config.get("interop_timeout_seconds"))
    grace = config.get("close_grace_seconds")
    with mutation_lock(sd):
        for pid in pids:
            res = ops.close(store, controller, flags, boot, probe, pid, grace=grace)
            print(res.message, file=sys.stdout if res.ok else sys.stderr)
    return 0


def _cmd_repair_check(args: argparse.Namespace) -> int:
    """[shim] Print the pid's relaunch/close flag for the repair loop, or
    clear it. Output: 'relaunch <sid>' | 'close' | '' (absent)."""
    flags = FlagStore(state_dir.state_dir())
    if args.clear:
        flags.clear(args.pid)
        return 0
    flag = flags.read(args.pid)
    if flag is None:
        return 0
    kind, sid, _boot_id, skip_perms = flag
    parts = [kind]
    if sid is not None:
        parts.append(sid)
    if skip_perms:
        parts.append("skip_permissions")
    print(" ".join(parts))
    return 0


def _verify_guessed_sids(store: JournalStore, now: str) -> None:
    """Upgrade guessed→verified where a transcript now confirms the sid.

    Called from the periodic, mutation-locked revive sweep and — guarded by
    `_guessed_upgradable`'s lock-free pre-scan — from status assembly (CLI
    and web), so the mutation lock is only ever taken here when an upgrade
    is actually about to be written. Each guessed entry is checked against
    its cwd's live transcript activity; unconfirmed guesses are left
    guessed (silence never confirms).
    """
    by_cwd: dict[str, list] = {}  # one transcript glob+stat per unique cwd
    for entry in store.scan().entries:
        claude = entry.get("claude")
        if not claude or claude.get("sid_source") != "guessed":
            continue  # only a guessed sid can be upgraded — skip the FS walk
        cwd = entry["cwd"]
        if cwd not in by_cwd:
            by_cwd[cwd] = transcript_source.list_transcripts(cwd)
        updated = resume.verify_guessed(entry, by_cwd[cwd], now)
        if updated is not None:
            store.write(updated)


def _guessed_upgradable(store: JournalStore, now: str) -> bool:
    """Lock-free pre-scan: would _verify_guessed_sids write anything?

    Keeps the poll path lock-free in the common case; the mutation lock is
    taken only when an upgrade is actually available to write.
    """
    by_cwd: dict[str, list] = {}
    for entry in store.scan().entries:
        claude = entry.get("claude")
        if not claude or claude.get("sid_source") != "guessed":
            continue
        cwd = entry["cwd"]
        if cwd not in by_cwd:
            by_cwd[cwd] = transcript_source.list_transcripts(cwd)
        if resume.verify_guessed(entry, by_cwd[cwd], now) is not None:
            return True
    return False


def _exit_log(sd: Path) -> session_end.CombinedExitLog:
    """Every source of "the person ended this conversation" the sweeps read.

    Claude Code's command history sees a typed ``/exit`` (#167). crr's own
    record holds the ends its SessionEnd hook reported, which exists only
    where the owner ran ``crr hooks --install`` (#170). Both feed the same
    ``reviver.ended_by_exit`` rule.
    """
    return session_end.CombinedExitLog(
        transcript_source.RealExitLog(), session_end.SessionEndStore(sd))


def _cmd_revive(_args: argparse.Namespace) -> int:
    config = _load_config()
    # Every way out of this pass goes through `_saved_starts_pass`: what
    # stops a revival holds a scheduled start too, and a held start still
    # has to be marked missed once its grace has run out.
    try:
        boot = boot_identity.detect()
    except NotImplementedError as exc:
        print(f"crr revive: {exc}", file=sys.stderr)
        _saved_starts_pass(config, boot=None, tmux_spawner=None, blocked=str(exc))
        return 2
    tmux_spawner = _real_tmux(config)
    if not tmux_spawner.available():
        print("crr revive: tmux is required for revival but was not found", file=sys.stderr)
        _saved_starts_pass(config, boot=boot, tmux_spawner=None,
                           blocked="tmux was not found on this host")
        return 2
    probe = process_probe.PsProcessProbe(config.get("interop_timeout_seconds"))
    controller = process_probe.PsProcessController(config.get("interop_timeout_seconds"))
    sd = state_dir.state_dir()
    store = JournalStore(sd)
    archive = ArchiveStore(sd)

    # Resolved through BOTH auth sources (spec 2026-09-17): a host with no
    # credentials file used to read "unknown" here, so an expired login
    # never suppressed the pass and every revival burned a strike against
    # a token that could not authenticate.
    auth_expired = _resolve_auth(config).state == "expired"

    if auth_expired:
        print("crr revive: auth expired — skipping revival pass "
              "(strikes frozen until auth is restored)", file=sys.stderr)

    with mutation_lock(sd):
        _verify_guessed_sids(store, _now())  # upgrade guessed sids before reviving
        if auth_expired:
            scan = store.scan()
            outcome = reviver.RevivalOutcome([], [], [])
        else:
            scan = store.scan()              # re-scan so revive sees the upgrades
            outcome = reviver.revive_crashed(
                scan.entries, boot, probe, tmux_spawner, store, archive,
                max_strikes=config.get("zombie_strikes"),
                max_host_deaths=config.get("host_death_max_revivals"),
                host_death_stable_seconds=config.get("host_death_stable_seconds"),
                now=_now(),
                remote_control_enabled=config.get("remote_control"),
                # Without this the sweep revives a conversation the user closed:
                # `close` arms a flag the shim consumes, and a tmux-revived
                # claude has no shim (#58).
                flags=FlagStore(sd),
                # And without this a KICKED conversation comes back with nothing
                # pointing at it (#62) — the sweep, not kick, creates the
                tab_spawner=_tab_spawner(config)[0],
                # The crr the exit-hook wrapper calls on a clean /exit [/exit revival 2026-08-24]:
                # the deployed copy, matching the service-mutation principle.
                crr_bin=_resolve_service_bin(None),
                tab_health=tab_health.TabHealthStore(sd),
                # Reviver hardening (spec 2026-08-29): the pre-flight and the
                # activity-keyed strike reset are dormant without these.
                transcripts=transcript_source.RealTranscriptSource(),
                attached=tmux_spawner.attached_sessions(),
                # (#153) Without this the sweep starts a second claude on a
                # conversation already running outside crr. (#160) Whether its
                # id is on a command line or only in claude's own state file.
                running_sids=controller.resume_session_ids(),
                # (#167) And without this it revives a conversation the user
                # ended with /exit in a tab crr doesn't track. (#170) Or one
                # the opt-in SessionEnd hook recorded as ended at the prompt.
                exits=_exit_log(sd),
            )
    # "Needs you" records that stopped counting (answered, too old, session
    # not running). The hook only ever writes one; this pass, every
    # `watchdog` interval, is what takes them away again. After the lock:
    # it touches no journal file, and it must not hold up a revival.
    # Only when there is a record to judge: the common pass, where nothing
    # waits, reads one directory and asks tmux and the journal nothing.
    try:
        if attention.AttentionStore(sd).has_files():
            _sweep_attention(sd, config, JournalStore(sd).scan().entries, boot, probe,
                             tmux_spawner.list_sessions())
        else:
            notify.SentStore(sd).prune(
                time.time(), older_than_seconds=config.get("notify_min_interval_seconds"))
    except Exception as exc:
        print(f"crr revive: the needs-you sweep failed ({type(exc).__name__}: {exc}); "
              "revival is not affected", file=sys.stderr)
    for name, reason in scan.problems:
        print(f"crr revive: skipped unreadable journal file {name}: {reason}", file=sys.stderr)
    # Scheduled saved starts, after the revivals and held by the same things.
    # It asks tmux itself, so a pass skipped for an unknown tmux state holds
    # them as well.
    saved_starts_blocked = (
        "the Claude login on this host has expired (log in again: Reauth on the "
        "dashboard, or `claude auth login` on the host)" if auth_expired else None)
    if outcome.skipped:
        print(
            "crr revive: tmux state unknown — pass skipped (no strikes accrued)",
            file=sys.stderr,
        )
        _saved_starts_pass(config, boot=boot, tmux_spawner=tmux_spawner,
                           blocked=saved_starts_blocked)
        # Exit 0, not nonzero: this runs unattended as a systemd oneshot, and
        # a transient tmux query failure flapping the unit into failed state
        # would spam systemd failure alerts for something that resolves
        # itself next pass. The stderr note above is the honest signal here,
        # not the exit code.
        return 0
    print(
        f"revived {len(outcome.revived)}, "
        f"gave up {len(outcome.gave_up)}, "
        f"already running {len(outcome.reset)}"
    )
    if outcome.gave_up:
        print(f"gave up: {outcome.gave_up}")
    if outcome.closed:
        print(f"closed after /exit or an end at the prompt (won't revive): {outcome.closed}")
    if outcome.running_elsewhere:
        # #153: nothing is wrong with these, so name them apart from the
        # failures, and say when they'll be picked up.
        print(f"left alone, conversation already running (revives once that stops): "
              f"{outcome.running_elsewhere}")
    if outcome.host_crash_loop:
        # #147: not a verdict on the session — the host kept dying under
        # its revivals. Restorable, so say how rather than just "gave up".
        print(f"parked after a host crash loop (restore once the machine is stable: "
              f"crr reopen --host-crash-loop): {outcome.host_crash_loop}")
    # Reviver hardening (spec 2026-08-29): escalation is user-visible — a
    # session climbing toward give-up names its count and the consequence.
    max_strikes = config.get("zombie_strikes")
    for pid, count in sorted(outcome.strike_counts.items()):
        print(f"pid {pid}: strike {count}/{max_strikes} — process died upon "
              f"revival; stops reviving at {max_strikes}")
    if outcome.unresumable:
        print(f"unresumable (no transcript — archived, will not revive): "
              f"{outcome.unresumable}")

    # --- archive stale session state files so the newest file for each
    # session id belongs to a live process, fixing "phone: unknown" badges.
    if config.get("remote_control_watch"):
        session_state.archive_stale(is_alive=probe.is_alive)

    # --- separate pass: reconnect LIVE sessions whose Remote Control
    # bridge has dropped (spec 2026-08-07, Slice 2). Deliberately AFTER and
    # APART from the crashed-session revival above — that pass raises the
    # dead; this one restarts something still running, a materially more
    # dangerous action that deserves its own gate, its own re-scan (the
    # revival above may have changed journal state), and its own reasoning
    # trail. See `_kick_dropped_bridges` for the full guard chain.
    flags = FlagStore(sd)
    settings_store = settings.SettingsStore(sd)
    _kick_dropped_bridges(
        store.scan().entries, boot, probe, config, settings_store, store, sd,
        controller, flags,
        credentials_path=_credentials_path(config),
        auth_status_source=_auth_status_source(config),
    )
    _saved_starts_pass(config, boot=boot, tmux_spawner=tmux_spawner,
                       blocked=saved_starts_blocked)
    return 0


def _kick_dropped_bridges(
    entries: Sequence[Mapping[str, Any]],
    boot,
    probe,
    config: cfg.Config,
    settings_store: "settings.SettingsStore",
    store: JournalStore,
    sd: Path,
    controller,
    flags: FlagStore,
    *,
    read_session_state=session_state.read_all,
    read_takeover_signal=transcript_source.read_takeover_signal,
    kick=ops.kick,
    clock=time.time,
    kick_store: "bridge_kicks.KickHistoryStore | None" = None,
    credentials_path: Path | None = None,
    auth_status_source: Any = None,
) -> None:
    """Watchdog step (spec 2026-08-07 Slice 2; detector replaced by spec
    2026-08-09 Phase 3): restart a LIVE session the phone can no longer
    reach, so the relaunch (which always carries ``--remote-control``)
    reconnects it.

    THIS KILLS LIVE PROCESSES. Every guard below is load-bearing and
    checked in this exact order; every skip is printed with its reason —
    a watchdog that silently restarts things is unauditable:

      0. (spec 2026-08-21, dashboard reauth) if ``credentials_path`` is
         given and the resolved auth state reads ``"expired"``, the whole
         pass is suppressed before any other guard runs. A kick relaunches
         under the SAME expired OAuth token, so it would just fail to
         reconnect again — and burn one of ``kick_eligible``'s capped
         attempts (guard 6, below) doing it.

         The state is resolved through ``_resolve_auth_at``, i.e. BOTH
         auth sources (spec 2026-09-17), not the file alone: on a host
         that keeps no credentials file the file read can only say
         ``"unknown"``, which is not ``"expired"``, so this guard used to
         be dead code on exactly the hosts where an expired login is
         hardest to notice — every sweep kicked live sessions under a
         dead token until the attempt cap ate them. Pass
         ``auth_status_source`` to arm the second source; ``None`` keeps
         the pre-2026-09-17 file-only behaviour. ``credentials_path=None``
         (the default) skips this check entirely, matching every caller
         that predates this guard.

         Asked only while ``remote_control_watch`` is on (#93). With the
         watchdog off, guard 1 returns before anything could be kicked, so
         there is nothing to suppress: the "suppressing auto-kicks" line
         was noise on every timer tick, and resolving auth to decide
         whether to print it cost a ``claude auth status`` start each time
         on a host with no credentials file.
      1. ``remote_control_watch`` must be on — the whole step's gate.
      2. the session must classify LIVE — never CRASHED (that is the
         reviver's job, above), never GHOST (no controlling terminal to
         reconnect on).
      3. ``reachability.reachability`` over Claude Code's OWN per-process
         state file (spec 2026-08-09, Phase 3 — one
         ``session_state.read_all`` before the loop, not one read per card)
         must say ``"unreachable"``: the file is readable, its pid is one
         of this session's live claude jobs, and its ``bridgeSessionId`` is
         null. ``"unknown"`` — no state file, a stale or recycled pid, an
         unparseable field — is never actionable, because acting would
         restart a live process on the strength of something crr could not
         read. A transition TO ``"reachable"`` resets this sid's kick
         history (see ``kick_store`` below) — that is the only thing that
         resets it; nothing here does it on a timer, and an ``"unknown"``
         explicitly does NOT, being the absence of a confirmation rather
         than one.
      4. ``settings.autokick_for`` must resolve True for this sid, given
         the config default, the dashboard's global override, and this
         session's own override.
      5. ``reachability.may_kick`` must permit this session's reported
         activity: ``busy`` (generating) and ``shell`` (a command running
         under it) have work in flight that a kick would destroy, and an
         unrecognised status is refused outright. For ``idle`` — and ONLY
         idle — ``takeover.ready_to_take_over`` must additionally agree
         that the transcript is quiet at a completed assistant turn, so
         two independent signals back the restart. ``waiting`` is exempt
         by design: a session blocked on a permission prompt never reaches
         a clean boundary, so requiring one would refuse forever exactly
         the session this watchdog exists to unstick.
      6. ``bridge_kicks.kick_eligible`` (review fix-wave 2026-08-07, FIX 1
         — CRITICAL): this sid must be past its cooldown AND under its
         attempt cap. Without this the pass is stateless across sweeps —
         a FAILED reconnect (host briefly offline, auth expired, Remote
         Control unavailable) leaves ``bridgeSessionId`` null, so every
         guard above clears again next pass, re-kicking the same sid every
         ``watchdog_interval_seconds`` forever. ``kick_store`` persists the
         per-sid attempt count + last-kick time in the state dir
         (``crr.core.bridge_kicks.KickHistoryStore``) so this guard has
         memory across sweeps, not just within one.

    Only once every guard clears does ``kick`` run, and only then under
    ``mutation_lock`` — mirroring ``crr kick``'s own locking. Everything
    before that is lock-free, so a slow state-file scan or ``ps`` probe on
    one session never stalls the others or the dashboard.
    ``kick_store.record_kick``
    happens inside the same lock, right after ``kick`` returns — it is
    part of the same mutating step, not a separate one.

    Fails CLOSED (mirrors the settings-store guard) when ``kick_store`` is
    degraded: a corrupt kick-history file must not silently read as "no
    history", which would erase the very protection FIX 1 exists to add.

    Two journal entries CAN carry the same session id (duplicate_group on
    the card; the crashed-session revival above has its own analogous
    guard — see ``test_duplicate_sids_spawn_one_session_not_two``). Such
    entries share a session id, hence the same state-file entry and the
    same transcript, so they'd share every verdict above: if one
    qualifies, both would, deterministically double-kicking one live
    conversation. ``kicked_sids`` makes this pass kick each sid at most
    once per sweep.
    """
    watching = bool(config.get("remote_control_watch"))

    if watching and credentials_path is not None:
        resolved = _resolve_auth_at(
            credentials_path, now=clock(), status_source=auth_status_source,
        )
        if resolved.state == "expired":
            print("crr revive: auth expired — suppressing auto-kicks "
                  "(reauth required before sessions can reconnect)",
                  file=sys.stderr)
            return

    if not watching:
        return

    # Fail CLOSED on an unreadable settings file. A corrupt store reads as
    # "no overrides", which would silently drop every per-session opt-out
    # and make a session the user explicitly excluded eligible again — and
    # the action here restarts a LIVE process. An absent file is not
    # degraded (never configured is the normal case).
    if settings_store.is_degraded():
        print("crr revive: settings file unreadable — not auto-kicking anything "
              "(per-session opt-outs cannot be honoured); fix or delete "
              f"{state_dir.state_dir() / settings.FILENAME}", file=sys.stderr)
        return

    kick_store = kick_store or bridge_kicks.KickHistoryStore(sd)
    if kick_store.is_degraded():
        print("crr revive: kick history file unreadable — not auto-kicking anything "
              "(the restart-loop cooldown/cap cannot be honoured); fix or delete "
              f"{state_dir.state_dir() / bridge_kicks.FILENAME}", file=sys.stderr)
        return

    global_override = settings_store.read_global_autokick()
    config_default = config.get("remote_control_autokick")
    idle_window = config.get("takeover_idle_seconds")
    grace = config.get("close_grace_seconds")
    cooldown_seconds = config.get("bridge_kick_cooldown_seconds")
    max_attempts = config.get("bridge_kick_max_attempts")
    kicked_sids: set[str] = set()

    # ONE directory scan for the whole sweep, not one read per card —
    # `read_all` already resolves newest-file-wins per session id, which
    # matters more than it looks: 23 of 70 session ids on the author's
    # machine had more than one state file, one of them nineteen.
    states = read_session_state()

    for entry in entries:
        if entry.get("claude") is None:
            continue
        pid = entry["pid"]
        sid = entry["claude"]["session_id"]
        sid8 = sid[:8]
        if sid in kicked_sids:
            continue  # already kicked once this sweep via a duplicate entry

        if classifier.classify(entry, boot, probe) != classifier.LIVE:
            continue  # CRASHED is the reviver's job above; GHOST has no terminal to reconnect

        state = states.get(sid)
        if state is None:
            # No state file for this sid at all: `unknown` by construction
            # (no pid to match, no field to read), so nothing to act on and
            # nothing to reset. Short-circuited here rather than routed
            # through `reachability()` only to skip the `ps` probe below.
            continue

        # `pid_matched` is what stops a leftover file from speaking for a
        # live session: 117 of 133 state files on the author's machine
        # belonged to dead pids and 2 to RECYCLED pids owned by unrelated
        # processes, so a liveness check alone returns a confident wrong
        # answer. The question asked is "is this pid one of the claude
        # processes under THIS journaled shell", which the read-only
        # `claude_pids` answers. Not `controller.claude_groups`: that answers
        # "which groups may be signalled" and leaves out a claude sharing its
        # launcher's group, which made autokick blind to every such session
        # (#184). Whether such a claude can then be KICKED is `kick`'s call.
        pid_matched = (
            state.pid is not None and state.pid in probe.claude_pids([pid]).get(pid, ())
        )
        reach = reachability.reachability(
            state.bridge_session_id,
            pid_matched=pid_matched,
            field_present=state.field_present,
        )
        # COUNT THE EDGE, before any guard below (plan 2026-08-10, Task 7).
        # The spec has one known gap: Claude Code never persists
        # `replBridgeError`, so a bridge that comes up and then errors
        # WITHOUT teardown leaves a stale session id and this reads
        # `reachable`. Safe (no kick, never a wrong kick) but silent — and a
        # silent gap is a story, not a measurement. If this counter is still
        # zero after a week of the user watching `/rc` vanish, the detector's
        # premise is disproven and `crr doctor` says so.
        #
        # Deliberately ahead of autokick, `may_kick` and the cooldown: the
        # question is "does the DETECTOR fire", not "did crr kick". Counting
        # only kicks would report zero on a machine where every drop happened
        # mid-turn or with autokick off.
        #
        # `unknown` is skipped rather than remembered — it is the ABSENCE of
        # a reading, and overwriting the memory with it would hide the very
        # next drop. A first sighting is never a transition: crr has no
        # evidence the bridge was ever up, and inventing one would inflate
        # the number that exists to test this.
        previously = kick_store.last_reachability(sid)
        if reach != reachability.UNKNOWN:
            if reach == reachability.UNREACHABLE and previously == reachability.REACHABLE:
                kick_store.record_transition(sid, now=clock())
            # A no-op when unchanged, so a steady state writes nothing.
            kick_store.remember_reachability(sid, reach)

        # Only "unreachable" is actionable. "unknown" must never be: it
        # means crr could not read a trustworthy answer, and acting would
        # SIGTERM a live process on the strength of an absence. It also
        # must not reset the attempt counter — only a confirmed "reachable"
        # is evidence a reconnect worked, and an unknown is by definition
        # not a confirmation.
        if reach != reachability.UNREACHABLE:
            if reach == reachability.REACHABLE:
                # The confirmed signal that a prior kick actually worked (or
                # the bridge never needed one) — the ONLY thing that resets
                # the attempt counter, per bridge_kicks's docstring.
                kick_store.reset(sid, now=clock())
            continue  # reachable (nothing to reconnect) or unknown (no evidence)

        session_override = settings_store.read_session_autokick(sid)
        if not settings.autokick_for(
            config_default=config_default,
            global_override=global_override,
            session_override=session_override,
        ):
            global_resolved = config_default if global_override is None else global_override
            reason = "autokick globally off" if not global_resolved else "autokick opted out for this session"
            print(f"crr revive: skipping {sid8} (unreachable, {reason})")
            continue

        allowed, refusal = reachability.may_kick(state.status)
        if not allowed:
            print(f"crr revive: skipping {sid8} (unreachable, {refusal})")
            continue

        # KNOWN DUPLICATION, accepted deliberately (plan 2026-08-10, Task 4).
        # `may_kick` answers True for BOTH members of `reachability._KICKABLE`
        # — "idle" and "waiting" — with an identical `(True, "")`, carrying no
        # signal about which of them needs corroborating. So the corroboration
        # rule lives here instead, and cli re-tests one member of a vocabulary
        # core owns: "idle" is the ONLY status that must ALSO clear a clean
        # assistant-end boundary.
        #
        # Why the asymmetry is not an oversight: for "idle" a second
        # independent signal exists and two agreeing signals should back
        # anything that signals a live process. For "waiting" none exists —
        # a session blocked on a permission prompt never reaches a boundary,
        # so a blanket check would refuse forever exactly the session this
        # watchdog exists to unstick.
        #
        # The price of keeping the rule here: ADDING A MEMBER TO `_KICKABLE`
        # REQUIRES DECIDING ITS CORROBORATION RULE ON THE NEXT LINE. A new
        # kickable status silently inherits "no boundary needed" otherwise.
        # The alternative — a third element on `may_kick`'s return — was
        # weighed and declined: it breaks the two-tuple unpacking in
        # `tests/test_reachability.py` for a rule with exactly one exception.
        if state.status == "idle":
            sig = read_takeover_signal(sid)
            seconds_idle = clock() - sig["mtime"]
            if not takeover.ready_to_take_over(seconds_idle, sig["tail_kind"], idle_window=idle_window):
                print(f"crr revive: skipping {sid8} (unreachable, mid-turn — waiting for a clean boundary)")
                continue

        now = clock()
        eligible, ineligible_reason = bridge_kicks.kick_eligible(
            attempts=kick_store.attempts(sid), last_kick_ts=kick_store.last_kick_ts(sid),
            now=now, cooldown_seconds=cooldown_seconds, max_attempts=max_attempts,
        )
        if not eligible:
            print(f"crr revive: skipping {sid8} (unreachable, {ineligible_reason})")
            continue

        with mutation_lock(sd):
            res = None
            try:
                res = kick(store, controller, flags, boot, probe, pid, grace=grace)
            finally:
                # Record the ATTEMPT, not the outcome — even if `kick` raises
                # (a subprocess/signal error, not just an OpResult(False,...)),
                # the attempt must count. Recording only on a normal return
                # would let an exception silently skip the counter, reopening
                # the exact restart-loop hole this guard exists to close: the
                # next pass, with no recorded attempt and no cooldown, would
                # retry immediately.
                #
                # `observation` is the lineage (#35): the state that justified
                # THIS kick, plus the thresholds in force. Recorded here
                # rather than after `kick` returns for the same reason the
                # counter is: it must survive an exception.
                #
                # The RAW inputs are recorded alongside the verdict, not
                # instead of it — a stored conclusion you cannot regenerate
                # from its inputs is a claim you cannot audit. Note that the
                # detector's own threshold is gone: the old record carried
                # `stale_after`/`scan_lines` because a later change to
                # `bridge_stale_records` would silently rewrite the history
                # of every decision taken under the old value. Reachability
                # has no such tunable — it reads Claude Code's own answer —
                # so only the cooldown/cap thresholds still need pinning.
                kick_store.record_kick(sid, now, observation={
                    "pid": pid,                          # signalled (the journaled shell)
                    "state_pid": state.pid,              # the claude the state file described
                    "pid_matched": pid_matched,
                    "bridge_session_id": state.bridge_session_id,
                    "field_present": state.field_present,
                    "reachability": reach,
                    "status": state.status,
                    "waiting_for": state.waiting_for,
                    "cooldown_seconds": cooldown_seconds,
                    "max_attempts": max_attempts,
                    "config_defaults_version": cfg.CONFIG_DEFAULTS_VERSION,
                })
                if res is not None:
                    kick_store.record_outcome(sid, ok=res.ok, message=res.message)
        kicked_sids.add(sid)  # at most one kick attempt per sid per sweep, success or not
        outcome_word = "kicked" if res.ok else "kick failed for"
        print(f"crr revive: {outcome_word} {sid8} (unreachable): {res.message}")


def _do_kick(
    entry: Mapping[str, Any],
    kick_store: "bridge_kicks.KickHistoryStore",
    config: cfg.Config,
    boot,
    probe,
    controller,
    flags: FlagStore,
    store: JournalStore,
) -> None:
    """Kick one LIVE-but-unreachable session, called from
    ``_post_reauth_recovery`` (below) under ``mutation_lock``.

    Thin wrapper pairing ``ops.kick`` with ``kick_store.record_kick``.
    Unlike ``_kick_dropped_bridges``, this records a bare attempt (no
    observation dict with pid/bridge/reachability lineage) because the
    recovery path is a rare one-shot sweep whose observation schema may
    differ from the watchdog's continuous monitoring.  The attempt is
    still counted for ``bridge_kick_max_attempts``'s cap.
    """
    pid = entry["pid"]
    sid = entry["claude"]["session_id"]
    grace = config.get("close_grace_seconds")
    try:
        ops.kick(store, controller, flags, boot, probe, pid, grace=grace)
    finally:
        # Record the ATTEMPT even on an exception, same reasoning as
        # `_kick_dropped_bridges`'s own `finally`: an uncounted attempt
        # would let a later sweep retry with no memory of this one.
        kick_store.record_kick(sid, now=time.time())


def _post_reauth_recovery(
    store: JournalStore,
    archive: ArchiveStore,
    boot,
    probe,
    controller,
    flags: FlagStore,
    config: cfg.Config,
    sd: Path,
    tmux_spawner,
) -> None:
    """After a successful remote reauth (spec 2026-08-21, dashboard reauth):
    reset every session's kick-attempt counters, reopen CRASHED sessions,
    and kick LIVE-but-unreachable ones so they relaunch under the fresh
    credentials picked up via ``loadCredentials`` at claude startup.

    Called ONCE by ``provider()`` (in ``_cmd_web``) on the poll where the
    auth state is observed to transition expired -> valid — never on a
    timer, and never re-entered concurrently (the caller gates this behind
    its own reauth-active flag under a lock).

    Counters are reset UNCONDITIONALLY, before any reopen/kick decision:
    every kick attempted while auth was expired would have failed to
    reconnect (same stale token) and burned into
    ``bridge_kick_max_attempts``'s cap — leaving that cap in place after a
    successful reauth would refuse the very recovery this function exists
    to perform.

    Deliberately bypasses the dashboard's autokick on/off setting (unlike
    ``_kick_dropped_bridges``): the user just took the explicit "reauth"
    action that authorizes this one sweep, and a session unreachable
    specifically BECAUSE the token expired is not the failure autokick's
    opt-out exists to silence. It does NOT bypass
    ``reachability.may_kick`` — a session mid-turn (``busy``/``shell``)
    still must not be SIGTERM'd here; that one is left for the next
    ordinary sweep once it reaches a boundary.

    A CRASHED session whose conversation is already running is skipped, like
    the sweep skips it (#153): nobody is watching this path to choose a
    second copy. So is one the user ended with ``/exit`` (#167).
    """
    kick_store = bridge_kicks.KickHistoryStore(sd)
    entries = [e for e in store.scan().entries if e.get("claude") is not None]
    for entry in entries:
        kick_store.reset(entry["claude"]["session_id"])

    states = session_state.read_all()
    running = controller.resume_session_ids()
    exit_times = _exit_log(sd).last_exits()
    transcripts = transcript_source.RealTranscriptSource()
    kicked_sids: set[str] = set()
    for entry in entries:
        pid = entry["pid"]
        sid = entry["claude"]["session_id"]
        kind = classifier.classify(entry, boot, probe)
        if kind == classifier.CRASHED:
            if sid in running:
                continue
            if sid in exit_times and reviver.ended_by_exit(
                    exit_times[sid], transcripts.last_turn(sid), reviver.opened_at(entry)):
                continue
            with mutation_lock(sd):
                spawner, tabs_expected = _tab_spawner(config)
                ops.reopen(
                    store, archive, tmux_spawner, controller, flags, boot, probe,
                    pid, _now(), grace=config.get("close_grace_seconds"),
                    remote_control=config.get("remote_control"),
                    tab_spawner=spawner, tabs_expected=tabs_expected,
                    # The clean-exit hook (#144): without it a later /exit
                    # reads as a crash and the reviver resurrects it.
                    crr_bin=_resolve_service_bin(None),
                    tab_health=tab_health.TabHealthStore(sd),
                )
        elif kind == classifier.LIVE:
            if sid in kicked_sids:
                continue  # already kicked once this sweep via a duplicate entry (#96)
            state = states.get(sid)
            if state is None:
                continue  # nothing readable to act on (mirrors `_reachability_by_sid`)
            # Detection asks the probe, never `claude_groups` (#184).
            pid_matched = (state.pid is not None
                           and state.pid in probe.claude_pids([pid]).get(pid, ()))
            reach = reachability.reachability(
                state.bridge_session_id, pid_matched=pid_matched, field_present=state.field_present,
            )
            if reach != reachability.UNREACHABLE:
                continue
            allowed, _refusal = reachability.may_kick(state.status)
            if not allowed:
                continue  # mid-turn (busy/shell) — do not destroy work in flight
            if state.status == "idle":
                sig = transcript_source.read_takeover_signal(sid)
                seconds_idle = time.time() - sig["mtime"]
                idle_window = config.get("takeover_idle_seconds")
                if not takeover.ready_to_take_over(seconds_idle, sig["tail_kind"], idle_window=idle_window):
                    continue  # idle but mid-turn — wait for a clean boundary
            try:
                with mutation_lock(sd):
                    _do_kick(entry, kick_store, config, boot, probe, controller, flags, store)
            finally:
                kicked_sids.add(sid)


def _cmd_remove(args: argparse.Namespace) -> int:
    sd = state_dir.state_dir()
    with mutation_lock(sd):
        res = ops.remove(JournalStore(sd), ArchiveStore(sd), args.pid, _now())
    print(res.message)
    return 0 if res.ok else 1


def _cmd_dismiss(args: argparse.Namespace) -> int:
    try:
        boot = boot_identity.detect()
    except NotImplementedError as exc:
        print(f"crr dismiss: {exc}", file=sys.stderr)
        return 2
    config = _load_config()
    probe = process_probe.PsProcessProbe(config.get("interop_timeout_seconds"))
    sd = state_dir.state_dir()
    with mutation_lock(sd):
        res = ops.dismiss(JournalStore(sd), ArchiveStore(sd), boot, probe, args.pid, _now())
    print(res.message, file=sys.stdout if res.ok else sys.stderr)
    return 0 if res.ok else 2


def _tray_fresh_seconds(config: cfg.Config) -> float:
    """How old the tray app's heartbeat may be while crr calls it alive; 0
    when the tier is switched off (tray_heartbeat_fresh_polls = 0)."""
    return tray_handoff.fresh_seconds(config.get("tray_poll_interval_seconds"),
                                      config.get("tray_heartbeat_fresh_polls"))


def _tray_tier(
    config: cfg.Config, fallback: object | None, fallback_reason: str, distro: str | None,
) -> tray_handoff.TraySpawner | None:
    """The ``tray`` tab-spawn tier in front of ``fallback`` (#161), or None
    while the Windows tray app is not alive: no fresh heartbeat, or the tier
    switched off.

    ``fallback`` is the WSL spawner crr runs itself (wt, aumid, console), or
    None when there is none right now, with ``fallback_reason`` saying why.
    The returned spawner asks the app first and checks its heartbeat again
    at every spawn, so an app that quits mid-pass costs nothing.

    The suite stubs this to None (tests/conftest.py): a test that reached a
    developer's running tray app would have it open a real tab.
    """
    fresh = _tray_fresh_seconds(config)
    if fresh <= 0:
        return None
    spawner = tray_handoff.TraySpawner(
        _tray_queue(),
        fallback=fallback,
        fallback_reason=fallback_reason,
        distro=distro,
        profile=config.get("wt_profile"),
        fresh_seconds=fresh,
        claim_timeout=config.get("tray_claim_timeout_seconds"),
        result_timeout=config.get("tray_result_timeout_seconds"),
        wait_step=config.get("tray_wait_step_seconds"),
        now=time.time,
        clock=time.monotonic,
        sleep=time.sleep,
        new_id=lambda: uuid.uuid4().hex,
    )
    return spawner if spawner.tray_alive() else None


def _tray_doctor_line(config: cfg.Config) -> tuple[str, bool | None, str]:
    """`crr doctor`'s line about the tray app. Reads only; never probes the
    Windows side."""
    queue = _tray_queue()
    queue_error = ""
    try:
        queue.get("0" * 32)   # any id: this only asks whether the file reads
    except (OSError, contracts.ContractError) as exc:
        queue_error = str(exc)
    return tray_handoff.doctor_line(queue.heartbeat(), time.time(),
                                    _tray_fresh_seconds(config), queue_error=queue_error)


def _tab_spawner(config: cfg.Config, *, probe: bool = False) -> tuple[object | None, bool]:
    """Return ``(spawner, tabs_expected)`` for this host.

    The 2-tuple form of ``_tab_spawner_with_reason`` for callers that do not
    surface why no spawner is available. See that function for the rules."""
    spawner, tabs_expected, _reason = _tab_spawner_with_reason(config, probe=probe)
    return spawner, tabs_expected


def _tab_spawner_with_reason(
    config: cfg.Config, *, probe: bool = False,
) -> tuple[object | None, bool, str]:
    """Return ``(spawner, tabs_expected, reason)`` for this host.

    ``reason`` is "" when a spawner exists; otherwise a short plain-English
    account of why none does, for the refusal a user reads (#195).

    The wt liveness probe (``wt.exe --version``) is never run: it opens a
    GUI help window (wt is a GUI app with no console), and the tiered
    launcher fallthrough in ``open_tab`` makes it redundant — a broken alias
    falls through to AUMID then console without popping any window. The
    windowless checks (wt_path + interop_registered) still catch truly
    headless contexts.

    macOS → Terminal.app / iTerm2. WSL → Windows Terminal (wt.exe), with the
    Windows tray app asked first while it is alive (#161, ``_tray_tier``).
    Other Linux (desktop) → gnome-terminal / konsole / kitty / wezterm.

    ``tabs_expected`` says whether this host has a concept of visible tabs at
    all — independently of whether one can be opened right now. The two
    answers differ exactly where it matters: a headless box or a systemd
    timer can never open a tab, while a WSL host with a dead interop handler
    *should* have opened one and didn't. Core turns the second case into a
    degraded result; without this bool it could not tell them apart, and
    "reopen" quietly meaning "revived, no tab" is the bug the user hit
    ([user request, 2026-08-09]).
    """
    timeout = config.get("tab_spawn_timeout_seconds")
    system = platform.system()
    if system == "Darwin":
        kind = tab_spawn.choose(config.get("terminal"), os.environ)
        spawner = tab_spawn.spawner_for(kind, timeout)
        if spawner.available():
            return spawner, True, ""
        # Only the chosen app is checked, so name only that one; APP_NAME is
        # the bundle name ("Terminal", "iTerm" for iTerm2).
        app = getattr(spawner, "APP_NAME", "") or kind
        return None, True, (f"{app}.app could not be found "
                            "(Launch Services does not know it)")
    if system == "Linux":
        # WSL first: reach the Windows side via wt.exe (crr runs in the distro).
        if host.is_wsl():
            # Resolved now, not read from a value baked at install time: a
            # renamed distro leaves the baked env pointing at one that no
            # longer exists (#54). The env stays the fallback.
            distro = host.distro_name(os.environ,
                                      timeout=config.get("interop_timeout_seconds"))
            spawner = tab_spawn_windows.WindowsTerminalSpawner(
                timeout, config.get("wt_profile"), distro)
            if spawner.available(probe=probe):
                # The tray app first while it is alive (#161); crr's own
                # tiers stay behind it.
                return _tray_tier(config, spawner, "", distro) or spawner, True, ""
            # No usable spawner, but this host still owes a tab.
            reason = (spawner.unavailable_reason()
                      or "the Windows launcher did not answer its probe")
            # A dead C: is what the crr-wsl-repair timer heals (#196). Only a
            # confident "missing" earns the hint: an unknown probe is no claim.
            repairable = (tab_spawn_windows.DEAD_C_DRIVE_REASON,
                          tab_spawn_windows.INTEROP_MISSING_REASON)
            if (reason in repairable
                    and systemd.wsl_repair_state(
                        config.get("interop_timeout_seconds")) == "missing"):
                reason += ("; run `crr wsl-repair --install` to have a root "
                           "timer repair this automatically")
            # crr cannot start a Windows program from here, but the tray app
            # runs on the Windows side and can: with it alive there is a
            # spawner after all.
            tray = _tray_tier(config, None, reason, distro)
            if tray is not None:
                return tray, True, ""
            return None, True, reason
        # A graphical session is the "should have tabs" signal on native
        # Linux; without one there is no display to draw a tab on.
        graphical = bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
        linux_spawner = tab_spawn_linux.detect(config.get("terminal"), os.environ, timeout)
        if linux_spawner is not None:
            return linux_spawner, graphical, ""
        if not graphical:
            return None, graphical, ("no graphical session (DISPLAY and "
                                     "WAYLAND_DISPLAY are unset), so there is no "
                                     "display to open a tab on")
        return None, graphical, ("no supported terminal app found (looked for "
                                 "gnome-terminal, konsole, kitty and wezterm)")
    return None, False, "this platform has no supported terminal tab spawner"


def _host_crash_loop_records(records: list[dict]) -> list[dict]:
    """The records parked by the host-death cap (#147), newest first.

    Shared by ``crr reopen --host-crash-loop`` and the dashboard's
    /api/host-crash-loop panel so the two surfaces can't drift on what
    "parked by a host crash loop" means (the ``_recent_untracked_records``
    pattern). Takes records, not an ArchiveStore: the caller decides what
    to do with the scan's problems.
    """
    parked = [r for r in records if r["reason"] == reviver.HOST_CRASH_LOOP]
    return sorted(parked, key=lambda r: r["archived_at"], reverse=True)


def _reopen_host_crash_loop() -> int:
    """``crr reopen --host-crash-loop``: restore every parked session.

    Nine sessions parked by one crash loop should not be nine manual steps
    (#147). Each is restored with its counters reset and reported on its
    own line; the watchdog revives them on its next pass, in detached tmux
    like any boot-time revival (no tab per session). A refusal (already
    tracked, pid slot taken) is reported and leaves that record parked.
    """
    sd = state_dir.state_dir()
    store, archive = JournalStore(sd), ArchiveStore(sd)
    with mutation_lock(sd):
        scan = archive.scan()
        results = [
            ops.restore_host_crash_loop(store, archive, r["entry"]["claude"]["session_id"], _now())
            for r in _host_crash_loop_records(scan.records)
        ]
    # Corrupt files are surfaced, never silently dropped (mirrors retrack).
    for name, reason in scan.problems:
        print(f"crr reopen: skipped unreadable archive file {name}: {reason}", file=sys.stderr)
    if not results:
        print("no sessions parked by a host crash loop")
        return 0
    for res in results:
        print(res.message, file=sys.stdout if res.ok else sys.stderr)
    return 0 if all(res.ok for res in results) else 1


def _cmd_reopen(args: argparse.Namespace) -> int:
    if args.host_crash_loop:
        return _reopen_host_crash_loop()
    if args.sid is not None and not contracts.valid_session_id(args.sid):
        print(f"crr reopen: {args.sid!r} is not a valid session id", file=sys.stderr)
        return 2
    try:
        boot = boot_identity.detect()
    except NotImplementedError as exc:
        print(f"crr reopen: {exc}", file=sys.stderr)
        return 2
    config = _load_config()
    tmux_spawner = _real_tmux(config)
    if not tmux_spawner.available():
        print("crr reopen: tmux is required for revival but was not found", file=sys.stderr)
        return 2
    probe = process_probe.PsProcessProbe(config.get("interop_timeout_seconds"))
    controller = process_probe.PsProcessController(config.get("interop_timeout_seconds"))
    sd = state_dir.state_dir()
    flags = FlagStore(sd)
    spawner, tabs_expected, tab_reason = _tab_spawner_with_reason(config)
    # One lock across restore + reopen for --sid: released in between, the
    # watchdog could revive (and re-key) the restored entry first, and the
    # reopen below would then miss it by pid.
    with mutation_lock(sd):
        pid = args.pid
        if args.sid is not None:
            # #147: a session parked by a host crash loop is not in the
            # journal; restore it (counters reset) and reopen it like --pid.
            try:
                pid = ArchiveStore(sd).read(args.sid)["entry"]["pid"]
            except (KeyError, contracts.ContractError):
                pid = None
            restored = ops.restore_host_crash_loop(JournalStore(sd), ArchiveStore(sd),
                                                   args.sid, _now())
            if not restored.ok:
                print(f"crr reopen: {restored.message}", file=sys.stderr)
                return 2
            print(f"restored {args.sid[:8]} from the host crash loop (counters reset)")
        # Capture the target session name + cwd BEFORE reopen: a GHOST reopen
        # archives + delists the entry (ops._reopen_ghost -> store.remove), so
        # reading it back by pid afterward would miss it and skip the drop-in.
        try:
            _pre = JournalStore(sd).read(pid)
            reopen_name = reviver.resolved_session_name(_pre)
            reopen_cwd = _pre["cwd"]
        except (KeyError, contracts.ContractError, TypeError):
            # TypeError: a valid-but-claude-less, tmux_session-less entry (a
            # freshly registered shell) has no session name to resolve yet —
            # ops.reopen will refuse it below anyway, so no drop-in is expected.
            reopen_name = reopen_cwd = None
        res = ops.reopen(JournalStore(sd), ArchiveStore(sd), tmux_spawner, controller, flags,
                         boot, probe, pid, _now(),
                         grace=config.get("close_grace_seconds"),
                         remote_control=config.get("remote_control"),
                         tab_spawner=spawner, tabs_expected=tabs_expected,
                         tab_unavailable_reason=tab_reason,
                         crr_bin=_resolve_service_bin(None),
                         tab_health=tab_health.TabHealthStore(sd))
    print(res.message, file=sys.stdout if res.ok else sys.stderr)
    if args.sid is not None and not res.ok:
        # The restore stands even though the immediate reopen didn't happen.
        print(f"crr reopen: {args.sid[:8]} is restored but not reopened — "
              f"the watchdog revives it on its next pass", file=sys.stderr)
    if res.ok and not tabs_expected and reopen_name:
        # Headless host: no GUI tab was possible. Drop the user into the now-
        # parked conversation via tmux (attach, or link into the current
        # session) instead of leaving it merely alive-but-not-in-front-of-them.
        _terminal_reopen([(reopen_name, _win_label(reopen_cwd))], config, sd)
    elif res.degraded:
        # A tabs-capable host where the tab never appeared — the warning is
        # what a human needs (unchanged).
        print("crr reopen: WARNING — no tab opened; the session is running but not in front of you",
              file=sys.stderr)
    return 0 if res.ok else 2


def _cmd_kick(args: argparse.Namespace) -> int:
    config = _load_config()
    sd = state_dir.state_dir()
    try:
        boot = boot_identity.detect()
    except NotImplementedError as exc:
        print(f"crr kick: {exc}", file=sys.stderr)
        return 2
    probe = process_probe.PsProcessProbe(config.get("interop_timeout_seconds"))
    controller = process_probe.PsProcessController(config.get("interop_timeout_seconds"))
    flags = FlagStore(sd)
    with mutation_lock(sd):
        res = ops.kick(JournalStore(sd), controller, flags, boot, probe,
                       args.pid, grace=config.get("close_grace_seconds"))
    print(res.message)
    return 0 if res.ok else 1


def _cmd_close(args: argparse.Namespace) -> int:
    config = _load_config()
    sd = state_dir.state_dir()
    try:
        boot = boot_identity.detect()
    except NotImplementedError as exc:
        print(f"crr close: {exc}", file=sys.stderr)
        return 2
    probe = process_probe.PsProcessProbe(config.get("interop_timeout_seconds"))
    controller = process_probe.PsProcessController(config.get("interop_timeout_seconds"))
    flags = FlagStore(sd)
    with mutation_lock(sd):
        res = ops.close(JournalStore(sd), controller, flags, boot, probe,
                        args.pid, grace=config.get("close_grace_seconds"))
    print(res.message)
    return 0 if res.ok else 1


def _cmd_untrack(args: argparse.Namespace) -> int:
    """Handler for both the primary ``untrack`` command and its deprecated
    ``detmux`` alias (terminology change: detmux -> untrack)."""
    try:
        boot = boot_identity.detect()
    except NotImplementedError as exc:
        print(f"crr untrack: {exc}", file=sys.stderr)
        return 2
    config = _load_config()
    tmux_spawner = _real_tmux(config)
    if not tmux_spawner.available():
        print("crr untrack: tmux was not found", file=sys.stderr)
        return 2
    probe = process_probe.PsProcessProbe(config.get("interop_timeout_seconds"))
    sd = state_dir.state_dir()
    spawner, _expected, tab_reason = _tab_spawner_with_reason(config)
    with mutation_lock(sd):
        res = ops.detmux(JournalStore(sd), ArchiveStore(sd), tmux_spawner, boot, probe, args.pid, _now(),
                         tab_spawner=spawner, tab_unavailable_reason=tab_reason,
                         tab_health=tab_health.TabHealthStore(sd))
    print(res.message, file=sys.stdout if res.ok else sys.stderr)
    return 0 if res.ok else 1


def _cmd_untmux(args: argparse.Namespace) -> int:
    try:
        boot = boot_identity.detect()
    except NotImplementedError as exc:
        print(f"crr untmux: {exc}", file=sys.stderr)
        return 2
    config = _load_config()
    tmux_spawner = _real_tmux(config)
    if not tmux_spawner.available():
        print("crr untmux: tmux was not found", file=sys.stderr)
        return 2
    probe = process_probe.PsProcessProbe(config.get("interop_timeout_seconds"))
    sd = state_dir.state_dir()
    spawner, _expected, tab_reason = _tab_spawner_with_reason(config)
    with mutation_lock(sd):
        res = ops.untmux(JournalStore(sd), ArchiveStore(sd), tmux_spawner, boot, probe, args.pid, _now(),
                         tab_spawner=spawner, tab_unavailable_reason=tab_reason,
                         tab_health=tab_health.TabHealthStore(sd))
    print(res.message, file=sys.stdout if res.ok else sys.stderr)
    return 0 if res.ok else 1


def _recent_untracked_records(records: list[dict], n: int | None) -> list[dict]:
    """The N most-recent untracked/detmuxed records out of ``records``
    (an ``ArchiveScan.records`` list), newest first. ``n=None`` returns all
    of them (the dashboard pages the full list itself).

    Shared by `crr retrack --last` and the web dashboard's /api/untracked
    provider — one implementation, so the two surfaces can't drift on what
    "recently untracked" means. Takes records rather than an ArchiveStore so
    the caller decides what to do with ``ArchiveScan.problems`` (a corrupt
    archive file must be surfaced, not silently dropped here).
    """
    candidates = [r for r in records if r["reason"] in ("untracked", "detmuxed")]
    ordered = sorted(candidates, key=lambda r: r["archived_at"], reverse=True)
    return ordered if n is None else ordered[:n]


def _untracked_view(record: dict, cap: int, model_tail_lines: int) -> dict:
    """The /api/untracked (and dashboard retrack panel) shape for one archive
    record, including a transcript-read ``last_prompt``.

    The wrapped journal entry never carries ``last_prompt`` itself (that's a
    status-CARD field, contracts.py), but the untracked session's transcript
    is still on disk, so we read the real last prompt from it — parity with
    the discoverable panel (``_enrich_discoverable``), so the user can tell one
    retrack candidate from another. One ``read_tail_facts`` per record; safe
    here because ``/api/untracked`` is a lazy panel (opened on demand, capped
    at 10 records), never the poll path. A gone/unreadable transcript degrades
    to an honest ``""``, never an error.
    """
    entry = record["entry"]
    sid = entry["claude"]["session_id"]
    facts = transcript_source.read_tail_facts(
        sid, cap, model_tail_lines=model_tail_lines
    )
    return {
        "session_id": sid,
        "sid8": sid[:8],
        "cwd": entry["cwd"],
        "archived_at": record["archived_at"],
        "last_prompt": facts["last_prompt"],
    }


def _cmd_retrack(args: argparse.Namespace) -> int:
    sd = state_dir.state_dir()
    store = JournalStore(sd)
    archive = ArchiveStore(sd)

    if args.sid is not None:
        if args.last is not None:
            # --sid names one record; --last means "the N most recent".
            # Combined, --last would be silently ignored — reject rather
            # than quietly narrow the scope behind the user's back (mirrors
            # recall's --sid/--all mutual-exclusion guard).
            print("crr retrack: --sid cannot be combined with --last", file=sys.stderr)
            return 2
        if not contracts.valid_session_id(args.sid):
            print(f"crr retrack: {args.sid!r} is not a valid session id", file=sys.stderr)
            return 2
        with mutation_lock(sd):
            res = ops.retrack(store, archive, args.sid, _now())
        print(res.message, file=sys.stdout if res.ok else sys.stderr)
        return 0 if res.ok else 1

    last = 10 if args.last is None else args.last
    if last < 0:
        print("crr retrack: --last must not be negative", file=sys.stderr)
        return 2

    with mutation_lock(sd):
        scan = archive.scan()
        records = _recent_untracked_records(scan.records, last)
        results = [
            ops.retrack(store, archive, record["entry"]["claude"]["session_id"], _now())
            for record in records
        ]
    # Corrupt files are surfaced on stderr, never silently dropped (mirrors
    # _cmd_status/_cmd_revive/_cmd_gc/_cmd_archive).
    for name, reason in scan.problems:
        print(f"crr retrack: skipped unreadable archive file {name}: {reason}", file=sys.stderr)
    if not results:
        print("no untracked sessions to retrack")
        return 0
    ok_all = True
    for res in results:
        print(res.message, file=sys.stdout if res.ok else sys.stderr)
        ok_all = ok_all and res.ok
    return 0 if ok_all else 1


def _discoverable_candidates(store: JournalStore, config=None):
    """The CHEAP half of discovery: which transcripts are untracked, newest first.

    Glob + stat only (``list_all_transcripts``) plus the journal scan — NO
    transcript content is read here. That split is the whole point: on a
    machine with thousands of transcripts, reading every one to render a
    20-row page cost ~10s and 600KB (measured, 2856 rows). Callers that need
    only one row (``_adopt``) or one page (the dashboard modal) filter these
    candidates FIRST and enrich only what they will actually use.

    Returns ``(candidates, journaled_sids, scan_problems)``; candidates carry
    ``{session_id, cwd, mtime}`` where ``cwd`` is the LOSSY project-dir decode
    (see ``transcript_source._decode_project_dir_name``) — good enough to
    filter on, replaced with the authoritative stamped cwd during enrichment.
    """
    if config is None:
        config = _load_config()
    # config.toml's list is the user's hand-owned baseline; the dashboard's
    # admin section can add more without ever rewriting their TOML.
    excluded_dirs = exclusions.effective(
        config.get("discover_exclude_dirs"),
        exclusions.ExclusionStore(state_dir.state_dir()).read(),
    )
    scan = store.scan()
    journaled = {
        e["claude"]["session_id"] for e in scan.entries if e.get("claude") is not None
    }
    candidates = [
        t for t in transcript_source.list_all_transcripts()
        if t["session_id"] not in journaled
        # Tool-internal transcripts (claude-mem's observer sessions and the
        # like) are not the user's conversations — see discovery.is_excluded.
        and not discovery.is_excluded(t["cwd"], excluded_dirs)
    ]
    # Newest-first by file mtime: a cheap stand-in for conversation recency
    # (the accurate `last_active` needs the very read we're avoiding), so the
    # first page is the one a user most likely wants.
    candidates.sort(key=lambda t: t["mtime"], reverse=True)
    return candidates, journaled, scan.problems


def _enrich_discoverable(candidates, config) -> list[dict]:
    """The EXPENSIVE half: one tail read + one cwd read per candidate.

    Call this only on the subset actually being shown (see
    ``_discoverable_candidates``). Adds the fields that need transcript
    content: the authoritative stamped ``cwd`` (a revive spawn uses it; the
    project-dir decode is lossy), ``last_active``, ``transcript_bytes``, and
    ``last_prompt``.
    """
    cap = config.get("last_prompt_display_cap")
    model_tail_lines = config.get("model_tail_lines")
    enriched = []
    for t in candidates:
        facts = transcript_source.read_tail_facts(
            t["session_id"], cap, model_tail_lines=model_tail_lines
        )
        # (#34) Keep WHICH of the two cwds this is. `read_cwd` reads the
        # value Claude Code stamped on the session's own records —
        # authoritative. `t["cwd"]` is the project-dir decode, which cannot
        # tell an encoded `/` from a literal `-` (so `Claude-Remote-Rescue`
        # comes back as `/home/u/Claude/Remote/Rescue`). Collapsing them
        # with `or` lost exactly the distinction that decides whether the
        # value is safe to hand to a spawn.
        verified = transcript_source.read_cwd(t["session_id"])
        cwd = verified if verified is not None else t["cwd"]
        enriched.append({
            "session_id": t["session_id"],
            "cwd": cwd,
            "cwd_source": "verified" if verified is not None else "decoded",
            "last_active": facts["last_active"],
            "transcript_bytes": facts["transcript_bytes"],
            "last_prompt": facts["last_prompt"],
            "mtime": t["mtime"],
            # (#34) Carried through the rebuild, not re-derived: worktree
            # collapse already ran on the cheap candidates. Absent -> a plain,
            # uncollapsed row (the shape before this feature).
            "dup_count": t.get("dup_count", 1),
            "dup_members": t.get("dup_members", []),
        })
    return enriched


def _discoverable_row(store: JournalStore, sid: str, config=None) -> dict | None:
    """One discoverable row by sid, enriching ONLY that transcript.

    ``_adopt``/takeover need a single row's authoritative cwd. Enriching
    every untracked transcript on the machine for that (~10s here) just to
    use one of them is what the candidates/enrich split exists to avoid:
    filter the cheap candidate list first, then enrich exactly one.
    """
    if config is None:
        config = _load_config()
    candidates, _journaled, _problems = _discoverable_candidates(store)
    match = next((t for t in candidates if t["session_id"] == sid), None)
    if match is None:
        return None
    rows = _enrich_discoverable([match], config)
    return rows[0] if rows else None


def _adopt(store: JournalStore, sd: Path, sid: str, *, competing_note: bool = True) -> tuple[bool, str]:
    """Adopt one discoverable (untracked) transcript into the journal.

    Shared by ``crr discover --adopt`` and the web ``/api/sid-action
    {op:"adopt"}`` provider (which leave ``competing_note`` on — they have
    NOT stopped any live process, so the "a second ``claude --resume`` may
    start" hazard is real and must be disclosed) and by ``_takeover`` (which
    passes ``competing_note=False`` — it just stopped the live process, so
    that warning would be false there). The cwd resolution (``_discoverable_row``)
    reads transcript content and runs OUTSIDE any lock; only the final
    re-check + write happens under ``mutation_lock`` — holding the lock
    across N transcript reads would stall every other op (the revive timer
    included) for the duration of a full enumeration.
    """
    # Targeted single-sid lookup: enriches ONLY this transcript rather than
    # every untracked one on the machine (see _discoverable_row). The caller
    # isn't listing, so a scan problem elsewhere in the journal isn't printed
    # here (mirrors `_cmd_retrack --sid`).
    row = _discoverable_row(store, sid)
    if row is None:
        return False, f"{sid[:8]} is not a discoverable (untracked) session"
    with mutation_lock(sd):
        # Re-check under the lock: another writer may have journaled this
        # sid since the read above (register(), retrack, or a concurrent
        # adopt of the same sid).
        journaled = {
            e["claude"]["session_id"] for e in store.scan().entries if e.get("claude") is not None
        }
        if sid in journaled:
            return False, f"{sid[:8]} is already tracked"
        # (#34) A DECODED cwd is a guess, and this is the last point before
        # it enters the journal — from there it reaches
        # `tmux.new_detached_session(name, entry["cwd"], ...)`, where a
        # wrong directory does not display wrong, it fails to revive.
        # Existing-directory is a weak check but a real one: the classic
        # lossy decode (`Claude-Remote-Rescue` -> `/home/u/Claude/Remote/
        # Rescue`) does not resolve, so this catches it. A VERIFIED cwd is
        # exempt deliberately — it was observed on the session's own
        # records, and a since-deleted project directory is not this
        # guard's business.
        if row.get("cwd_source") == "decoded" and not Path(row["cwd"]).is_dir():
            return False, (
                f"cannot adopt {sid[:8]}: its cwd was reconstructed from the "
                f"project directory name (lossy) and {row['cwd']!r} is not a "
                "directory — adopting it would journal a path nothing can "
                "revive into"
            )
        entry = discovery.build_adopted_entry(
            row["session_id"], row["cwd"], _now(), shell=host.login_shell(),
        )
        pid = entry["pid"]
        try:
            existing = store.read(pid)
        except KeyError:
            existing = None  # slot is genuinely empty — safe to write
        except (contracts.ContractError, OSError):
            # Can't tell whose slot this is (a corrupt file or a read
            # error — JournalStore.scan hits the same two reading its
            # sibling files). Refuse rather than guess: silently treating
            # "unreadable" as "empty" risks clobbering a real entry, which
            # is exactly the kind of laundering this repo's archive/journal
            # discipline forbids elsewhere.
            return False, f"cannot adopt {sid[:8]}: pid slot {pid} is unreadable, refusing to guess"
        if existing is not None and (existing.get("claude") or {}).get("session_id") != sid:
            # The deterministic synthetic-pid slot (see discovery.adopted_pid)
            # already belongs to a DIFFERENT entry — refuse rather than
            # silently clobber it (a birthday-bound long shot, but a silent
            # overwrite is exactly the kind of laundering this repo's
            # archive/journal discipline forbids elsewhere).
            return False, f"cannot adopt {sid[:8]}: synthetic pid slot collision, refusing to overwrite"
        store.write(entry)
    msg = f"adopted {sid[:8]} — now tracked as recoverable (revive via `crr reopen`)"
    if competing_note:
        msg += (
            "; NOTE: this does NOT attach to a running process — if the session is "
            "still alive elsewhere, the watchdog leaves it alone while it can see that "
            "process, but it can't see a plain `claude` launch, and `crr reopen` would "
            "start a second `claude --resume` on the same conversation."
        )
    return True, msg


def _process_owner_check(config: cfg.Config, boot, probe) -> Callable[[Mapping[str, Any]], bool]:
    """``_takeover``'s "does crr itself run this entry?" (#158). tmux is read
    at each ask, because the answer has to hold under ``_takeover``'s lock.
    """
    return lambda entry: reviver.owns_a_process(entry, boot, probe, _live_tmux_sessions(config))


def _nothing_to_take_over(
    lead: str,
    entries: Sequence[Mapping[str, Any]],
    owns_process: Callable[[Mapping[str, Any]], bool],
    config: cfg.Config,
    boot_id: str,
    sid: str,
    unjournaled: str,
) -> str:
    """``_takeover``'s refusal when no live process is left to stop (#164).

    ``unjournaled`` is the advice for a sid crr doesn't track: a plain adopt.
    That can't work for one already journaled, so those get what actually
    happens next instead.
    """
    if not entries:
        return f"{lead}; {unjournaled}"
    if any(owns_process(e) for e in entries):
        return f"{lead}; crr already runs {sid[:8]} itself — nothing to take over"
    return f"{lead}; nothing to take over — {_after_takeover(entries, config, boot_id)}"


def _after_takeover(entries: Sequence[Mapping[str, Any]], config: cfg.Config, boot_id: str) -> str:
    """What the next sweep does with a journaled sid nothing runs any more
    (#164): revive it, unless it sits at the strike cap."""
    cap = config.get("zombie_strikes")
    if all(reviver.gives_up_next(e, cap, boot_id) for e in entries):
        return (
            f"it is at the revive strike limit ({cap}), so the next sweep archives "
            "it as gave-up instead of reviving it; Reopen it now to keep it"
        )
    return "the watchdog revives it on its next sweep, or Reopen it now"


def _takeover(
    store: JournalStore,
    sd: Path,
    config: cfg.Config,
    controller,
    flags: FlagStore,
    sid: str,
    *,
    max_wait: float,
    boot_id: str,
    owns_process: Callable[[Mapping[str, Any]], bool] = lambda entry: True,
    read_signal=transcript_source.read_takeover_signal,
    clock=time.time,
    sleep=time.sleep,
) -> tuple[bool, str]:
    """Safe adoption of a still-live ``claude --resume sid`` (`crr adopt
    --takeover`). See docs/superpowers/specs/2026-08-03-adopt-takeover.md.

    Ordering, each step load-bearing:
      1. Resolve the live process ONCE, up front. None -> refuse (the
         fresh-session / not-running home): no kill, no flag, no wait paid
         for. A conversation seen running only through claude's state file
         (#160) lands here too, with its own wording: its command line
         names nothing, so there is no process to pick out.
         This early resolve only confirms a target exists before the
         wait loop — it is NOT the tuple that gets killed (see step 3):
         the wait loop below can run up to ``max_wait`` seconds lock-free,
         long enough for this process to exit and its pid/ppid/pgid to be
         recycled by the OS.
      2. Wait loop, refuse-fast, LOCK-FREE (mirrors ``_adopt``'s lock-free
         read phase — the wait can run up to ``max_wait`` seconds; holding
         ``mutation_lock`` here would stall every other op, the revive
         timer included, for that whole span). A quiet-but-not-clean tail
         refuses IMMEDIATELY, never waiting out the timeout; a busy
         transcript only refuses once ``max_wait`` elapses. Every
         non-ready outcome here is a refusal, never a kill.
      3. Kill under ``mutation_lock`` (bounded by ``grace``): re-check that
         crr doesn't run the sid itself (closes the resolve->kill race), then
         RE-RESOLVE the live process (``find_resume_process`` again) —
         this is the tuple the kill actually uses, so it can never be the
         stale one from step 1. None on re-resolve -> refuse honestly (the
         process exited during the wait): no kill, no flag. Otherwise
         ``arm_close(ppid)`` STRICTLY BEFORE ``terminate_group(pgid)`` on
         the FRESH tuple — a flag survives only when a kill actually lands
         (mirrors ``_reopen_ghost``'s rollback rule); an undeliverable kill
         clears the flag and fails with nothing else touched.
      4. A journal entry counts in step 3 only if ``owns_process`` says crr
         runs it (#158). A CRASHED entry doesn't, and this is the only way to
         stop the copy the watchdog is leaving alone. That sid needs no
         adopting, so step 5 is skipped, and the sweep revives it once nothing
         else runs it. The default refuses every journaled sid, so a caller
         that doesn't pass the check can't stop anything crr knows about.
      5. Adopt via ``_adopt`` (its own lock + re-check) AFTER the kill
         lock is released — the journal write only ever happens once a
         kill has actually landed. ``_adopt`` can still refuse past its own
         journal re-check (row no longer discoverable, a synthetic-pid
         slot collision, an unreadable slot) — a killed-but-not-adopted
         state is reachable and reported honestly; the close flag armed in
         step 3 still lets a later plain ``crr adopt`` recover it.
    """
    proc = controller.find_resume_process(sid)
    if proc is None:
        if sid in controller.running_sessions().stated:
            # (#160) Seen running, from claude's own state file, so "no live
            # claude found" would contradict the row that offered this. But
            # only a command line picks out a process to kill.
            return False, (
                f"{sid[:8]} is running, but its command line does not name the "
                "conversation (a plain 'claude', a --continue, or an in-session "
                "/resume), and crr only stops a process it can identify that way; "
                "exit it in its own terminal first"
            )
        # A lock-free read, like ``_adopt``'s: it only picks the wording.
        journaled = [
            e for e in store.scan().entries
            if (e.get("claude") or {}).get("session_id") == sid
        ]
        return False, _nothing_to_take_over(
            f"no live 'claude --resume {sid}' found", journaled, owns_process,
            config, boot_id, sid,
            "adopt without --takeover, or exit it in its own terminal first",
        )

    idle_window = config.get("takeover_idle_seconds")
    poll = config.get("takeover_poll_seconds")
    grace = config.get("close_grace_seconds")

    deadline = clock() + max_wait
    while True:
        sig = read_signal(sid)
        seconds_idle = clock() - sig["mtime"]
        if seconds_idle >= idle_window:
            # Quiet — decide now, an idle process won't advance its own tail.
            if takeover.ready_to_take_over(seconds_idle, sig["tail_kind"], idle_window=idle_window):
                break
            tail_kind = sig["tail_kind"] or "unknown"
            return False, (
                f"idle but parked at {tail_kind} — not a safe boundary to take over; "
                "finish or exit it manually"
            )
        # Still writing — keep polling unless the wait-for-quiet phase's
        # own deadline has elapsed.
        if clock() >= deadline:
            return False, f"still actively writing after {max_wait:g}s; not taking over"
        sleep(poll)

    with mutation_lock(sd):
        entries = [
            e for e in store.scan().entries
            if (e.get("claude") or {}).get("session_id") == sid
        ]
        if any(owns_process(e) for e in entries):
            return False, f"{sid[:8]} is now tracked — not taking over"
        already_journaled = bool(entries)
        # Re-resolve under the lock: the wait loop above ran lock-free for
        # up to max_wait seconds, long enough for the step-1 process to
        # exit and its pid/ppid/pgid to be recycled by the OS. The kill
        # below must use THIS tuple, never the stale one from the top of
        # the function.
        proc = controller.find_resume_process(sid)
        if proc is None:
            return False, _nothing_to_take_over(
                f"the live process for {sid[:8]} exited", entries, owns_process,
                config, boot_id, sid, "adopt without --takeover",
            )
        flags.arm_close(proc.ppid, boot_id=boot_id)
        try:
            controller.terminate_group(proc.pgid, grace)
        except OSError as exc:
            flags.clear(proc.ppid)  # no kill landed -> the flag must not linger
            return False, f"takeover: failed to stop live pid {proc.pid}: {exc}"

    sid8 = sid[:8]
    prefix = f"took over {sid8} (stopped live pid {proc.pid})"
    if already_journaled:
        return True, f"{prefix}; {_after_takeover(entries, config, boot_id)}"
    ok, msg = _adopt(store, sd, sid, competing_note=False)
    if ok:
        return True, f"{prefix}; {msg}"
    return False, f"{prefix} but adoption failed: {msg}"


def _web_takeover(store, sd, config, controller, flags, sid, *, boot_id, **kwargs) -> tuple[bool, str]:
    """Dashboard takeover (the phone-reachable ``/api/sid-action {op:"takeover"}``).

    ``max_wait=0.0`` so the request never blocks on the wait loop — the loop
    makes exactly ONE decision and returns (idle+boundary -> take over;
    parked/busy -> refuse), never sleeping. A mid-turn session therefore
    refuses immediately with ``_takeover``'s internal "still actively writing
    after 0s" wording, which reads like a bug on a phone; translate it to a
    retry-friendly message. (The dashboard runs on ThreadingHTTPServer, so the
    only real block is ``terminate_group``'s grace on a landed kill — the same
    bound the Kick/Close buttons already accept.) ``**kwargs`` forwards the
    injectable clock/sleep/read_signal seams for tests.
    """
    ok, msg = _takeover(store, sd, config, controller, flags, sid, max_wait=0.0,
                        boot_id=boot_id, **kwargs)
    if not ok and "actively writing" in msg:
        return False, "session is mid-turn — try again in a moment"
    return ok, msg


def _cmd_adopt(args: argparse.Namespace) -> int:
    if not contracts.valid_session_id(args.sid):
        print(f"crr adopt: {args.sid!r} is not a valid session id", file=sys.stderr)
        return 2
    config = _load_config()
    sd = state_dir.state_dir()
    store = JournalStore(sd)
    if not args.takeover:
        ok, msg = _adopt(store, sd, args.sid)
        print(msg, file=sys.stdout if ok else sys.stderr)
        return 0 if ok else 1
    controller = process_probe.PsProcessController(config.get("interop_timeout_seconds"))
    flags = FlagStore(sd)
    max_wait = args.wait if args.wait is not None else config.get("takeover_max_wait_seconds")
    idle_window = config.get("takeover_idle_seconds")
    if max_wait < idle_window:
        # Honest heads-up, not a block: a quiet/parked transcript can never
        # reach the idle-decision branch within a --wait shorter than the
        # idle window, so a later "still actively writing after Ns" refusal
        # would be misleading — it may not have been writing at all.
        print(
            f"note: --wait {max_wait:g}s is below the takeover idle window "
            f"({idle_window:g}s); a takeover can only proceed if the transcript "
            f"is already quiet — it cannot wait out an active turn in under "
            f"{idle_window:g}s",
            file=sys.stderr,
        )
    boot = boot_identity.detect()
    probe = process_probe.PsProcessProbe(config.get("interop_timeout_seconds"))
    ok, msg = _takeover(store, sd, config, controller, flags, args.sid,
                        max_wait=max_wait, boot_id=boot.current(),
                        owns_process=_process_owner_check(config, boot, probe))
    print(msg, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


def _relative_age(iso: str, now_iso: str) -> str:
    """"Xm/h/d ago" (or "just now"/"" for unknown) — the CLI's server-side
    mirror of page.html's ``relTime()`` (T-A), for `crr discover`'s listing.
    """
    if not iso:
        return ""
    try:
        t = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        now = datetime.fromisoformat(now_iso.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return ""
    # A transcript's stamped timestamp isn't guaranteed to carry a UTC
    # offset (fromisoformat happily parses "2026-01-01 00:00:00" as naive);
    # `_now()` always is. Subtracting an aware datetime from a naive one
    # raises TypeError, not ValueError — normalize instead of crashing the
    # whole `crr discover` listing over one honestly-timestamped-but-naive
    # transcript (mirrors archive.is_expired's ValueError/TypeError guard).
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    diff = (now - t).total_seconds()
    if diff < 60:
        return "just now"
    minutes = int(diff // 60)
    if minutes < 60:
        return f"{minutes}m ago"
    hours = int(diff // 3600)
    if hours < 24:
        return f"{hours}h ago"
    days = int(diff // 86400)
    return f"{days}d ago"


def _cmd_discover(args: argparse.Namespace) -> int:
    sd = state_dir.state_dir()
    store = JournalStore(sd)

    if args.adopt is not None:
        if not contracts.valid_session_id(args.adopt):
            print(f"crr discover: {args.adopt!r} is not a valid session id", file=sys.stderr)
            return 2
        ok, message = _adopt(store, sd, args.adopt)
        print(message, file=sys.stdout if ok else sys.stderr)
        return 0 if ok else 1

    # Newest-first, and enrich only what we print: reading every untracked
    # transcript to list a screenful cost ~10s on a machine with a few
    # thousand of them. `--all` opts back into the full (slow) listing.
    config = _load_config()
    candidates, _journaled, problems = _discoverable_candidates(store)
    # Corrupt journal files are surfaced on stderr, never silently dropped
    # (mirrors _cmd_status/_cmd_retrack/_cmd_gc/_cmd_archive) — a session
    # this listing can't exclude because its journal file failed to parse
    # is a session that would otherwise look falsely "discoverable".
    for name, reason in problems:
        print(f"crr discover: skipped unreadable journal file {name}: {reason}", file=sys.stderr)
    if not candidates:
        print("no discoverable (untracked) transcripts")
        return 0
    # (#34) Fold each worktree's subagent fan-out into one row BEFORE the cap,
    # so a single worktree can't crowd out every other conversation on page 1.
    candidates = discovery.collapse_worktree_candidates(candidates)
    total = len(candidates)
    shown = candidates if args.all else candidates[: args.limit]
    rows = _enrich_discoverable(shown, config)
    now_iso = _now()
    for r in rows:
        age = _relative_age(r["last_active"], now_iso)
        age_tag = f" {age}" if age else ""
        prompt = f" — {r['last_prompt']}" if r["last_prompt"] else ""
        # A collapsed worktree row says how many siblings it folded in.
        dup = f" (+{r['dup_count'] - 1} more in this worktree)" if r["dup_count"] > 1 else ""
        print(f"{r['session_id'][:8]} {r['cwd']}{age_tag}{dup}{prompt}")
    # No silent caps: say what was withheld and how to see it.
    if len(rows) < total:
        print(f"\n… showing the {len(rows)} most recent of {total} "
              f"(use -n N for more, or --all for every one)")
    return 0


def _whoami_card(config=None) -> dict | None:
    """The session card this process is running inside, or None.

    Walks up the process tree to the nearest journaled shell (see
    crr.core.whoami), then assembles that one session so the answer carries
    the same title/slug/state the dashboard shows.
    """
    if config is None:
        config = _load_config()
    sd = state_dir.state_dir()
    store = JournalStore(sd)
    scan = store.scan()
    journaled = {e["pid"] for e in scan.entries}
    shell_pid = whoami.journaled_ancestor(
        os.getpid(), journaled,
        lambda pid: process_probe.parent_of(pid, config.get("interop_timeout_seconds")),
    )
    if shell_pid is None:
        return None
    try:
        boot = boot_identity.detect()
    except NotImplementedError:
        return None
    probe = process_probe.PsProcessProbe(config.get("interop_timeout_seconds"))
    settings_store = settings.SettingsStore(sd)
    mine = [e for e in scan.entries if e["pid"] == shell_pid]
    payload = status.assemble_sessions(
        mine, boot, probe,
        tail_facts=_tail_facts_extractor(config),
        live_tmux_sessions=_live_tmux_sessions(config),
        attached_tmux_sessions=_attached_tmux_sessions(config),
        # Exercised by NO test (`crr whoami` reads the card it builds here),
        # so a missing injection would show up only on the real machine, as
        # a card that permanently reads "unknown".
        reachability_by_sid=_reachability_by_sid(mine, probe, config),
        context_tight_fraction=config.get("context_tight_fraction"),
        context_compact_fraction=config.get("context_compact_fraction"),
        autokick_config_default=config.get("remote_control_autokick"),
        autokick_global_override=settings_store.effective_global_autokick(),
        autokick_degraded=settings_store.is_degraded(),
        autokick_session_overrides=settings_store.read_session_overrides(),
    )
    sessions = payload.get("sessions") or []
    return sessions[0] if sessions else None


def _cmd_whoami(args: argparse.Namespace) -> int:
    """Identify this session — the bridge from a Claude mobile conversation
    to a crr dashboard card (the mobile list shows a title but no session
    id and no cwd, so the answer has to come from inside)."""
    card = _whoami_card()
    if card is None:
        print("crr whoami: this process has no crr-journaled shell in its "
              "ancestry — not a tracked session", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(card, ensure_ascii=False, indent=2))
        return 0
    label = card["title"] or card["slug"] or "(no title yet)"
    print(f"crr session: {label}")
    print(f"  state  {card['state']}")
    print(f"  sid    {card['session_id']}")
    print(f"  pid    {card['pid']}")
    print(f"  dir    {card['cwd']}")
    if card["slug"] and card["title"]:
        print(f"  slug   {card['slug']}")
    print(f"  find it on the dashboard by searching: {label}")
    return 0


def _cmd_hook(args: argparse.Namespace) -> int:
    """[hooks] Emit crr identity for a Claude Code hook event.

    ``session-start`` prints one line that Claude Code injects into the
    session context, so claude always knows which crr session it is and can
    answer without running a command. Silent no-op when this shell isn't
    tracked — a hook must never break session startup.

    ``session-end`` is the command `crr hooks --install` registers (#170):
    see ``_hook_session_end``. ``notification`` is the other one it
    registers: see ``_hook_notification``.
    """
    if args.event == "session-end":
        return _hook_session_end()
    if args.event == "notification":
        return _hook_notification()
    if args.event != "session-start":
        return 0
    try:
        card = _whoami_card()
    except Exception:
        return 0  # a hook must never break startup
    if card is None:
        return 0
    label = card["title"] or card["slug"] or card["sid8"]
    print(f"crr: this session is tracked as \"{label}\" "
          f"(sid {card['sid8']}, pid {card['pid']}, {card['cwd']}). "
          "Find it on the crr dashboard by that name.")
    return 0


def _hook_session_end() -> int:
    """[hooks] Claude Code's SessionEnd hook (#170): record a deliberate end.

    Reads the hook's JSON on stdin and, when the reason is one the person
    chose (``session_end.DELIBERATE_REASONS``), records that end in crr's
    state dir, where the watchdog reads it like an ``/exit`` (#167). Every
    other reason, and anything malformed, records nothing, so the session
    still revives.

    Always exits 0 and prints nothing on stdout: Claude Code reads a hook's
    stdout and exit code, and crr's hook must never be the reason a session
    ends badly. What happened goes to ``session_end_hook.log`` in the state
    dir; a refusal also goes to stderr, which Claude Code shows only with
    its debug logging on. It never waits: it takes no lock and starts no
    process.
    """
    try:
        sd = state_dir.state_dir()
        config = _load_config()
        now = time.time()
        store = session_end.SessionEndStore(sd)
        stdin = sys.stdin
        if stdin is None:
            outcome = session_end.Outcome(session_end.REFUSED, None, None, "no stdin")
        elif stdin.isatty():
            # Run by hand. Claude Code gives a hook a pipe.
            outcome = session_end.Outcome(
                session_end.REFUSED, None, None, "stdin is a terminal, not Claude Code's input")
        else:
            raw = stdin.buffer.read(session_end.MAX_INPUT_BYTES + 1)
            outcome = session_end.handle(
                raw, store, now=now,
                # Asked only for an end that would be recorded: crr's own
                # Kick stops claude too, and that is not the person's end.
                restarting=lambda: session_end.restarting_sids(
                    JournalStore(sd).scan().entries, FlagStore(sd)))
        if outcome.kind == session_end.RECORDED:
            store.prune(now, config.get("session_end_keep_days"))
        session_end.log(sd, outcome, _now(),
                        max_bytes=config.get("session_end_log_max_bytes"))
        if outcome.kind == session_end.REFUSED:
            print(f"crr hook session-end: refused ({outcome.detail}); nothing recorded",
                  file=sys.stderr)
    except Exception as exc:
        try:
            print(f"crr hook session-end: {type(exc).__name__}: {exc}; nothing recorded",
                  file=sys.stderr)
        except Exception:
            pass
    return 0


def _hook_notification() -> int:
    """[hooks] Claude Code's Notification hook: record that a session is
    waiting on the person, and tell their phone if they asked for that.

    Reads the hook's JSON on stdin. For a notification that means the
    session is waiting (``attention.KIND_OF_TYPE``: a permission prompt left
    unanswered, a question, a finished turn with nothing typed since) it
    writes ``attention/<session id>.json`` in crr's state dir, which the
    session's card then shows, and, only where the owner ran ``crr notify
    set``, sends one notification (``_send_notification``). Any other
    notification, and anything malformed, writes nothing.

    It observes and never decides: crr installs no PermissionRequest hook,
    and this command prints nothing on stdout and always exits 0, so it
    cannot answer, allow, deny or block anything. Claude Code runs it
    ``async`` with a timeout (``claude_hooks``), so it does not hold the
    session up either. What happened goes to ``notification_hook.log`` in
    the state dir (never the message, the folder, or where notifications
    go); a refusal also goes to stderr. It takes no lock and starts no
    process.
    """
    try:
        sd = state_dir.state_dir()
        config = _load_config()
        now = time.time()
        stdin = sys.stdin
        if stdin is None:
            outcome = attention.Outcome(attention.REFUSED, None, "no stdin")
        elif stdin.isatty():
            # Run by hand. Claude Code gives a hook a pipe.
            outcome = attention.Outcome(
                attention.REFUSED, None, "stdin is a terminal, not Claude Code's input")
        else:
            raw = stdin.buffer.read(attention.MAX_INPUT_BYTES + 1)
            outcome = attention.handle(raw, attention.AttentionStore(sd), now=now)
        # The record is on disk before anything is sent, so a slow or dead
        # notification server cannot cost the card its "needs you".
        sent = (_send_notification(sd, config, outcome.event, now)
                if outcome.kind == attention.RECORDED else "")
        attention.log(sd, outcome, _now(), notify=sent,
                      max_bytes=config.get("attention_log_max_bytes"))
        if outcome.kind == attention.REFUSED:
            print(f"crr hook notification: refused ({outcome.detail}); nothing recorded",
                  file=sys.stderr)
    except Exception as exc:
        try:
            print(f"crr hook notification: {type(exc).__name__}: {exc}; nothing recorded",
                  file=sys.stderr)
        except Exception:
            pass
    return 0


def _send_notification(sd: Path, config: cfg.Config, event: attention.HookEvent,
                       now: float) -> str:
    """Send the phone notification for one recorded wait, if one is due.
    Returns one word for the hook's log: ``sent``, why nothing was sent
    (``notify.decide``'s answers), or how the attempt failed
    (``ports.NotifyResult.kind``). Never raises, and never returns text that
    holds the address or the token.

    One attempt. The attempt is recorded BEFORE it is made, so a server that
    is down is not tried again for the same session and kind until
    ``notify_min_interval_seconds`` has passed.
    """
    try:
        target, degraded = notify.NotifyStore(sd).read()
        attempts = notify.SentStore(sd)
        decision = notify.decide(
            target, degraded,
            kind_enabled=bool(config.get(f"notify_{event.kind}")),
            last_sent=attempts.last(event.session_id, event.kind) if target else None,
            now=now, min_interval_seconds=config.get("notify_min_interval_seconds"))
        if decision != notify.SEND:
            return decision
        try:
            attempts.mark(event.session_id, event.kind, now)
        except (OSError, ValueError):
            # Without the mark nothing would hold the next one back.
            return "not-marked"
        message = notify.message_for(event.kind, target, folder=event.folder,
                                     message=event.message)
        return notify_http.UrllibNotifier().post(
            target.url, message.body, message.headers,
            timeout=config.get("notify_timeout_seconds")).kind
    except Exception:
        # Deliberately not the exception's text: it could quote the address.
        return "error"


def _claude_settings_path() -> Path:
    return claude_settings.settings_path(os.environ, Path.home())


_HOOKS_REMOVE = "remove it with: crr hooks --uninstall"
_HOOK_LABELS = {
    claude_hooks.SESSION_END: "SessionEnd hook",
    claude_hooks.NOTIFICATION: "Notification hook",
}
# What each entry is for, printed by `crr hooks` before anything is written.
_HOOK_DOES = {
    claude_hooks.SESSION_END: (
        "It runs when a Claude Code session ends. crr then records an end that "
        "Claude Code reports as prompt_input_exit (\"User exited while prompt "
        "input was visible\") so the watchdog does not revive it; every other "
        "end still revives."),
    claude_hooks.NOTIFICATION: (
        "It runs when Claude Code raises a notification: a permission prompt "
        "nobody has answered, a question, or a finished turn with nothing typed "
        "since. crr records that the session is waiting for you, so its card says "
        "so, and sends a phone notification if you set one up (crr notify). It "
        "only observes: crr installs no PermissionRequest hook and never answers "
        "a prompt for you."),
}


def _session_end_hook_line() -> tuple[str, bool | None, str]:
    """`crr doctor`'s line on the opt-in SessionEnd hook (#170)."""
    return _hook_line(claude_hooks.SESSION_END)


def _notification_hook_line() -> tuple[str, bool | None, str]:
    """`crr doctor`'s line on the opt-in Notification hook ("needs you")."""
    return _hook_line(claude_hooks.NOTIFICATION)


def _attention_hook_installed() -> bool | None:
    """Is crr's Notification hook in the user's Claude Code settings, so
    that a session CAN report it is waiting? Tri-state, for the sessions
    payload's ``attention_hook_installed``: False is a confident "no" (no
    entry of crr's, or that file sets ``disableAllHooks``), None is a
    settings file crr could not read well enough to say. Read-only, never
    raises. It does not prove the hook fires: a ``disableAllHooks`` in
    another settings file, or a folder whose trust dialog is still open,
    stops it and is not seen here.
    """
    try:
        found = claude_settings.read(_claude_settings_path())
        if found.state in (claude_settings.NO_DIR, claude_settings.MISSING):
            return False
        if found.state == claude_settings.UNUSABLE:
            return None
        if not claude_hooks.owned_commands(found.data, claude_hooks.NOTIFICATION):
            return False
        return found.data.get("disableAllHooks") is not True
    except Exception:
        return None


def _attention_inputs(sd: Path, config: cfg.Config, *,
                      hook_installed: bool | None) -> dict[str, Any]:
    """The keyword arguments ``status.assemble_sessions`` takes for "needs
    you": the records the hook wrote, each one's transcript time (None:
    could not be read), this host's clock, and the two priors.

    Read fresh on every build: a wait is a live property. Only sessions
    with a record cost a transcript lookup.
    """
    records = attention.AttentionStore(sd).read_all()
    mtimes: dict[str, float | None] = {}
    if records:
        source = transcript_source.RealTranscriptSource()
        for sid in records:
            try:
                mtimes[sid] = source.probe(sid).mtime
            except Exception:
                mtimes[sid] = None
    return {
        "attention_records": records,
        "attention_transcript_mtimes": mtimes,
        "attention_now": time.time(),
        "attention_clear_margin_seconds": config.get("attention_clear_margin_seconds"),
        "attention_max_age_hours": config.get("attention_max_age_hours"),
        "attention_hook_installed": hook_installed,
    }


def _sweep_attention(sd: Path, config: cfg.Config, entries: Sequence[Mapping[str, Any]],
                     boot: ports.BootIdentity | None, probe: ports.ProcessProbe | None,
                     live_tmux: set[str] | None) -> int:
    """Delete the "needs you" records that have stopped counting, and the
    throttle files that can no longer hold a notification back. Returns how
    many records went.

    The rule is ``attention.verdict``, the one the cards use, and only a
    certain verdict deletes (``attention.stale``): answered, too old, or a
    session crr knows is not running. ``boot``/``probe`` None means the
    caller did not ask which sessions run, so that is unknown for all of
    them; a conversation crr does not track is unknown too.
    """
    now = time.time()
    liveness = ({} if boot is None or probe is None
                else status.attention_liveness(entries, boot, probe, live_tmux))
    restarts = status.attention_restarts(entries)
    source = transcript_source.RealTranscriptSource()

    def stopped_counting(record: attention.Record) -> bool:
        return attention.stale(attention.verdict(
            record, now=now, live=liveness.get(record.session_id),
            transcript_mtime=source.probe(record.session_id).mtime,
            clear_margin_seconds=config.get("attention_clear_margin_seconds"),
            max_age_hours=config.get("attention_max_age_hours"),
            restarted_at=restarts.get(record.session_id)))

    removed = attention.AttentionStore(sd).sweep(
        stopped_counting, now=now,
        junk_age_seconds=config.get("attention_max_age_hours") * 3600)
    notify.SentStore(sd).prune(
        now, older_than_seconds=config.get("notify_min_interval_seconds"))
    return removed


def _notify_line() -> tuple[str, bool | None, str]:
    """`crr doctor`'s line on phone notifications: the ``(label, ok,
    detail)`` ``_check`` takes. Read-only. Names the host and nothing else
    of the address; never the token.

    Off is ``ok``: notifications are optional. ``False`` is "on, and nothing
    would be sent" (the hook that sends them is not installed).
    """
    label = "phone notifications"
    target, degraded = notify.NotifyStore(state_dir.state_dir()).read()
    if target is None:
        if degraded:
            return label, None, (f"unknown — {notify.FILENAME} cannot be read, so nothing "
                                 "is sent; run crr notify set URL again")
        return label, True, "off (optional: crr notify set URL)"
    what = (f"on, posts to {notify.host_of(target.url)} "
            f"({'with a' if target.token else 'no'} token; "
            f"{'folder name and message included' if target.include_details else 'a fixed line only'})")
    hook = _attention_hook_installed()
    if hook is False:
        return label, False, (f"{what}, but the Notification hook is not installed (or "
                              "hooks are disabled), so nothing will be sent; run crr hooks --install")
    if hook is None:
        return label, None, f"{what}; could not tell whether the Notification hook is installed"
    return label, True, what


_NOTIFY_FAILURES = {
    "refused": "crr does not post to that address; set it again with crr notify set URL",
    "timeout": "the server did not answer in time (notify_timeout_seconds)",
    "unreachable": "no connection to the server",
    "tls": "the server's certificate was not accepted",
    "redirect": "the server answered with a redirect, which crr does not follow; "
                "set the address it redirects to",
    "http-401": "the server wants a token, or did not accept this one",
    "http-403": "the server refused this token for that topic",
    "http-404": "the server has nothing at that address",
    "http-429": "the server is rate-limiting",
}


def _read_token() -> str:
    """The token for ``crr notify set --token-stdin``: one line from stdin,
    or a prompt that does not echo when stdin is a terminal."""
    stdin = sys.stdin
    if stdin is None:
        raise notify.NotifyError("there is no stdin to read the token from")
    if stdin.isatty():
        import getpass
        return getpass.getpass("token (not shown): ")
    text = stdin.read(notify.TOKEN_MAX_CHARS * 4 + 2)
    for ending in ("\r\n", "\n"):
        if text.endswith(ending):
            return text[:-len(ending)]
    return text


def _cmd_notify(args: argparse.Namespace) -> int:
    """`crr notify`: where a "needs you" phone notification goes.

    ``set URL`` turns notifications on: one HTTP POST per wait to that
    ntfy-compatible topic URL, sent by the Notification hook (``crr hooks
    --install``). ``status`` says on or off and names the host; ``test``
    sends one now; ``off`` forgets the address and the token.

    This command is the only way to set the address. It is stored in
    ``notify.json`` in crr's state dir (mode 0600), not in config.toml, and
    no dashboard endpoint can read or change it: a web route that sets an
    outbound URL would let anyone who reaches the dashboard point this host
    at an address of their choosing. The topic and the token are secrets
    and are never printed.
    """
    action = getattr(args, "notify_action", None)
    sd = state_dir.state_dir()
    store = notify.NotifyStore(sd)

    if action == "set":
        try:
            notify.check_url(args.url)
            if args.click_url is not None:
                notify.check_click_url(args.click_url)
            token = notify.check_token(_read_token()) if args.token_stdin else None
            target = notify.Settings(args.url, token, bool(args.include_details),
                                     args.click_url)
            store.write(target)
        except notify.NotifyError as exc:
            print(f"crr notify: {exc}; nothing was changed", file=sys.stderr)
            return 2
        except OSError as exc:
            print(f"crr notify: could not store the setting ({type(exc).__name__}); "
                  "nothing was changed", file=sys.stderr)
            return 1
        host = notify.host_of(target.url)
        print(f"notifications on: posting to {host} "
              f"(token: {'set' if token else 'none'}; "
              f"click URL: {'set' if target.click_url else 'none'})")
        if target.include_details:
            print("each one also carries the session's folder name and Claude Code's "
                  f"message, and {host} will see them")
        else:
            print("each one is a fixed line that says a session is waiting, and nothing "
                  "about the project (--include-details adds the folder name and the message)")
        print(f"stored in {sd / notify.FILENAME}, readable only by you; crr does not "
              "show the topic or the token again")
        if _attention_hook_installed() is True:
            print("try it: crr notify test")
        else:
            print("the Notification hook is what sends them, and it is not installed "
                  "(or could not be checked): run crr hooks --install")
        return 0

    if action == "status":
        target, degraded = store.read()
        if target is None:
            print(f"phone notifications: {notify.FILENAME} cannot be read, so nothing is "
                  "sent; run crr notify set URL again" if degraded else
                  "phone notifications: off (turn on with: crr notify set URL)")
        else:
            config = _load_config()
            on = [kind for kind in attention.KINDS if config.get(f"notify_{kind}")]
            off = [f"notify_{kind}" for kind in attention.KINDS if kind not in on]
            print("phone notifications: on")
            print(f"  posts to: {notify.host_of(target.url)}")
            print(f"  token: {'set' if target.token else 'none'}")
            print("  details: " + ("folder name and Claude Code's message included"
                                   if target.include_details else "a fixed line only"))
            print("  click URL: " + (notify.host_of(target.click_url) or "set"
                                     if target.click_url else "none"))
            print(f"  kinds: {', '.join(on) if on else 'none'}"
                  + (f" (switched off in config: {', '.join(off)})" if off else ""))
            print(f"  at most one per session and kind every "
                  f"{config.get('notify_min_interval_seconds')}s (notify_min_interval_seconds)")
        _check(*_notification_hook_line())
        return 0

    if action == "test":
        target, degraded = store.read()
        if target is None:
            print(f"crr notify: {notify.FILENAME} cannot be read; run crr notify set URL again"
                  if degraded else
                  "crr notify: notifications are off; turn them on with: crr notify set URL",
                  file=sys.stderr)
            return 1
        message = notify.test_message(target)
        result = notify_http.UrllibNotifier().post(
            target.url, message.body, message.headers,
            timeout=_load_config().get("notify_timeout_seconds"))
        host = notify.host_of(target.url)
        if result.ok:
            print(f"sent a test notification to {host}")
            return 0
        hint = _NOTIFY_FAILURES.get(result.kind, "")
        print(f"crr notify: the test notification to {host} was not delivered "
              f"({result.kind}{': ' + hint if hint else ''})", file=sys.stderr)
        return 1

    if action == "off":
        try:
            was_on = store.clear()
        except OSError as exc:
            print(f"crr notify: could not remove {sd / notify.FILENAME} "
                  f"({type(exc).__name__})", file=sys.stderr)
            return 1
        print("notifications off; the address and the token were removed" if was_on
              else "notifications were already off")
        return 0

    print("usage: crr notify {set URL [--token-stdin] [--include-details] "
          "[--click-url URL] | status | test | off}", file=sys.stderr)
    return 2


def _hook_line(event: str) -> tuple[str, bool | None, str]:
    """`crr doctor`'s line on one of crr's opt-in hooks: the ``(label, ok,
    detail)`` ``_check`` takes. Read-only.

    Tri-state. Not installed is ``ok``: the hook is optional. ``False`` is an
    entry that is there but will not do its job as written. ``None`` is a
    settings file crr could not read well enough to say.
    """
    label = _HOOK_LABELS[event]
    found = claude_settings.read(_claude_settings_path())
    optional = "not installed (optional: crr hooks --install)"
    if found.state == claude_settings.NO_DIR:
        return label, True, f"{optional}; {found.detail}"
    if found.state == claude_settings.UNUSABLE:
        return label, None, f"unknown — {found.path}: {found.detail}"
    try:
        own = _resolve_service_bin(None)
        wanted = claude_hooks.hook_command(own, event)
        state = claude_hooks.status(found.data, own, event)
    except ValueError as exc:            # ShapeError, or no absolute crr path
        return label, None, f"unknown — {found.path}: {exc}"
    if not state.installed:
        return label, True, optional
    runs = own if state.current else None
    if runs is None and len(state.commands) == 1:
        # Installed with --crr-bin, or before a deploy moved the default: a
        # well-formed entry that names another crr is still a working one.
        other = claude_hooks.command_bin(state.commands[0])
        if other is not None and claude_hooks.status(found.data, other, event).current:
            runs = other
    if runs is None:
        return label, False, (
            f"installed in {found.path}, but not as this crr would write it "
            f"(found: {'; '.join(state.commands)} — expected: {wanted}); "
            "run crr hooks --install to replace it")
    if not os.access(runs, os.X_OK):
        return label, False, (
            f"installed in {found.path}, but the crr it runs, {runs}, is not "
            "there to run; run crr hooks --install to replace it")
    if state.disabled:
        return label, False, (
            f"installed in {found.path}, but that file sets disableAllHooks, "
            "so Claude Code will not run it")
    return label, True, f"installed in {found.path} (runs {runs}); {_HOOKS_REMOVE}"


def _cmd_hooks(args: argparse.Namespace) -> int:
    """`crr hooks`: crr's entries in the USER's Claude Code settings (#170).

    There are two, one per event in ``claude_hooks.EVENTS``: SessionEnd (a
    deliberate end is not revived) and Notification (a session that is
    waiting on you says so). Bare, it reports on each and prints the entries
    ``--install`` would add; it changes nothing. ``--install`` adds whichever
    is missing or out of date, ``--uninstall`` removes both; those are the
    only two places crr writes ``~/.claude/settings.json``, and nothing else
    in crr installs a hook. crr never installs a PermissionRequest hook.

    The file is the user's. It is rewritten only when it is strict JSON
    holding one object with ``hooks`` laid out as Claude Code documents;
    every other key and every other hook is carried over; a backup of the
    file as it was is kept beside it the first time; and the entries are
    printed before anything is written (``crr.core.claude_hooks`` decides
    the change, ``crr.adapters.claude_settings`` does the I/O). Both events
    are decided first and written once: a file crr cannot follow at either
    place is refused whole.
    """
    if args.install and args.uninstall:
        print("crr hooks: --install and --uninstall are mutually exclusive", file=sys.stderr)
        return 2
    found = claude_settings.read(_claude_settings_path())
    path = found.path

    def refuse(why: str) -> int:
        print(f"crr hooks: not changing {path}: {why}; nothing was written", file=sys.stderr)
        return 1

    if args.uninstall:
        if found.state in (claude_settings.NO_DIR, claude_settings.MISSING):
            print(f"crr hooks: {path} does not exist; nothing to remove")
            return 0
        if found.state == claude_settings.UNUSABLE:
            return refuse(found.detail)
        new, removed, going = found.data, 0, []
        try:
            for event in claude_hooks.EVENTS:
                theirs = claude_hooks.owned_commands(new, event)
                new, count = claude_hooks.uninstall(new, event)
                removed += count
                if count:
                    going.append((event, theirs))
        except claude_hooks.ShapeError as exc:
            return refuse(str(exc))
        if not removed:
            print(f"crr hooks: no crr hook in {path}; nothing to remove, nothing changed")
            return 0
        for event, theirs in going:
            print(f"crr hooks: removing from {path}, under \"hooks\" -> \"{event}\":")
            for command in theirs:
                print(f"  {command}")
        try:
            backup = claude_settings.write(found, new)
        except claude_settings.SettingsError as exc:
            print(f"crr hooks: {exc}; nothing was written", file=sys.stderr)
            return 1
        print(f"removed {removed} crr hook entr{'y' if removed == 1 else 'ies'}; "
              "everything else in the file is as it was")
        _say_backup(path, backup)
        return 0

    try:
        crr_bin = _resolve_service_bin(args.crr_bin)
        entries = {event: json.dumps(claude_hooks.hook_group(crr_bin, event), indent=2)
                   for event in claude_hooks.EVENTS}
    except ValueError:
        crr_bin, entries = None, None

    if not args.install:
        for event in claude_hooks.EVENTS:
            _check(*_hook_line(event))
        print(f"  settings file: {path}")
        if entries is None:
            print("  crr could not work out its own absolute path; "
                  "pass --crr-bin /absolute/path/to/crr to --install")
            return 0
        print("`crr hooks --install` adds these (or replaces crr's own entries with "
              "them), and changes nothing else:")
        for event in claude_hooks.EVENTS:
            print(f"under \"hooks\" -> \"{event}\":")
            print(entries[event])
            print(_HOOK_DOES[event])
        return 0

    if entries is None:
        print("crr hooks: could not work out crr's own absolute path; "
              "pass --crr-bin /absolute/path/to/crr", file=sys.stderr)
        return 2
    if found.state == claude_settings.NO_DIR:
        print(f"crr hooks: {found.detail} — Claude Code has not been set up for this "
              "user (or CLAUDE_CONFIG_DIR points somewhere else); nothing was written",
              file=sys.stderr)
        return 1
    if found.state == claude_settings.UNUSABLE:
        return refuse(found.detail)
    new, adding, disabled = found.data, [], False
    try:
        for event in claude_hooks.EVENTS:
            before = claude_hooks.status(new, crr_bin, event)
            disabled = disabled or before.disabled
            new, changed = claude_hooks.install(new, crr_bin, event)
            if changed:
                adding.append((event, before))
    except claude_hooks.ShapeError as exc:
        return refuse(str(exc))
    if not adding:
        print(f"crr hooks: already installed in {path}; nothing changed")
        if disabled:
            print("  note: that file sets disableAllHooks, so Claude Code will not run them")
        return 0
    creating = found.state == claude_settings.MISSING
    for event, before in adding:
        print(f"crr hooks: {'creating' if creating else 'adding to'} {path}, "
              f"under \"hooks\" -> \"{event}\":")
        print(entries[event])
        for command in before.commands:
            print(f"replacing crr's own earlier entry: {command}")
    try:
        backup = claude_settings.write(found, new)
    except claude_settings.SettingsError as exc:
        print(f"crr hooks: {exc}; nothing was written", file=sys.stderr)
        return 1
    print(f"created {path}" if creating else
          "installed; everything else in the file is as it was")
    _say_backup(path, backup)
    if disabled:
        print("note: that file sets disableAllHooks, so Claude Code will not run them")
    print("Claude Code normally picks the change up in sessions that are already "
          f"running. To take it out again, {_HOOKS_REMOVE}")
    return 0


def _say_backup(path: Path, made: Path | None) -> None:
    """Where the owner's copy of the settings file is, after a write."""
    kept = path.with_name(path.name + claude_settings.BACKUP_SUFFIX)
    if made is not None:
        print(f"the file as it was before crr first changed it is kept at {made}")
    elif os.path.lexists(kept):
        print(f"the file as it was before crr first changed it is still at {kept}")


def _cmd_rescued(_args: argparse.Namespace) -> int:
    """List conversations the reviver restored into a live tmux session that
    you have not opened in a tab yet — parked-and-unattached (Phase-3
    restore-prompt UX; see crr.core.rescue)."""
    config = _load_config()
    try:
        # Called for its refusal only: the listing below never reads the boot
        # id, but a platform with no boot-identity adapter is one crr cannot
        # rescue on, and that must be said rather than "no rescued sessions".
        boot_identity.detect()
    except NotImplementedError as exc:
        print(f"crr rescued: {exc}", file=sys.stderr)
        return 2
    tmux_spawner = _real_tmux(config)
    live = tmux_spawner.list_sessions() if tmux_spawner.available() else set()
    attached = tmux_spawner.attached_sessions() if tmux_spawner.available() else set()
    if live is None or attached is None:
        # F16 tri-state: an unconfirmed live OR attached state must never be
        # read as "definitely rescued" — degrade to the same "no rescued
        # sessions" an unavailable tmux produces, never a guess. Say so on
        # stderr (mirrors the sibling journal-problems pattern below).
        print(
            "crr rescued: tmux state unknown — rescued sessions may be undercounted",
            file=sys.stderr,
        )
        live, attached = set(), set()
    store = JournalStore(state_dir.state_dir())
    scan = store.scan()
    found = rescue.rescued_sessions(scan.entries, live, attached)
    # Corrupt files are surfaced on stderr, never silently dropped (mirrors
    # _cmd_status/_cmd_revive/_cmd_gc).
    for name, reason in scan.problems:
        print(f"crr rescued: skipped unreadable journal file {name}: {reason}", file=sys.stderr)
    if not found:
        print("no rescued sessions")
        return 0
    for e in found:
        sid8 = e["claude"]["session_id"][:8]
        print(f"#{e['pid']} · {sid8} {e['cwd']} → {e['tmux_session']}")
    print("attach: tmux attach -t <name> · dashboard: Reopen/Untrack")
    return 0


def _cmd_rescue_check(args: argparse.Namespace) -> int:
    """[shim] Once per boot, on an interactive shell's first start, offer
    to open into visible terminal tabs the conversations the reviver
    restored into live tmux sessions that you have not opened yet —
    parked-and-unattached (`crr.core.rescue`; Phase-3 restore-prompt UX).
    On [Y] each is reopened (a tab, and it STAYS tracked — not untracked).
    Silent when there's nothing to offer, when this
    boot's marker already exists, or when stdin/stdout aren't a tty (the
    marker is deliberately NOT written in that case, so a later
    interactive shell in the same boot still gets offered). A timeout —
    an unattended prompt — is always treated as "not now"; only a typed
    empty line (Enter) defaults to yes. Headless (no tab spawner) degrades
    to a one-line notice instead of a prompt.

    With tmux not installed there is nothing to restore and nothing to
    offer. Then, at every interactive shell start, one line says how many
    pre-reboot conversations wait in the archive and cannot be revived, and
    names the command that lists them (#100; `rescue.stranded_notice`).

    Once-per-boot is enforced by `rescue.claim_prompt` — an atomic
    O_CREAT|O_EXCL marker claim taken AFTER candidates are found but
    BEFORE either visible outcome (the [Y/n] prompt or the headless
    notice) is printed. This closes a Task-3 review finding: two
    interactive shells starting together (e.g. a terminal app restoring
    several tabs) both used to pass the old check-then-act
    already_prompted() exists() check before either wrote the marker, so
    both could prompt and both detmux the same sessions. Now the winner
    claims first; a losing shell (claim_prompt returns False) exits
    silently without printing anything, and a mid-prompt Ctrl-C/crash no
    longer re-arms the prompt for the next shell (the marker is already
    down) — `crr rescued` remains the recovery path regardless.

    Called by the shims (crr.bash/zsh/fish) on every new interactive
    shell's startup, so the entire body is guarded: any unexpected
    exception must never break the shell it's sourced into — it exits 0
    silently rather than propagating.
    """
    try:
        return _rescue_check(args)
    except Exception:
        return 0


def _rescue_check(_args: argparse.Namespace) -> int:
    # Cheapest check first: a non-interactive caller (script sourcing the
    # shim, non-tty redirect) never gets a marker written, so it costs
    # nothing to bail before touching tmux/the journal/boot identity.
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return 0
    config = _load_config()
    sd = state_dir.state_dir()
    try:
        boot = boot_identity.detect()
    except NotImplementedError:
        return 0
    boot_id = boot.current()
    if rescue.already_prompted(sd, boot_id):
        return 0

    tmux_spawner = _real_tmux(config)
    if not tmux_spawner.available():
        # #100's remaining gap: with no tmux nothing below can act (no
        # revive pass, no live session to offer), and a pre-reboot session
        # archived as superseded-on-register is on no card and in no
        # `crr status`. Say so, on stdout (the shims drop stderr), at every
        # shell start while it stays true: the restore prompt's per-boot
        # marker is not claimed, because nothing was restored. One archive
        # scan is the whole cost; the journal and `ps` are not read.
        waiting = rescue.awaiting_revival(ArchiveStore(sd).scan().records, boot_id)
        if waiting:
            print(rescue.stranded_notice(len(waiting)))
        return 0
    # #100: run a revive pass before scanning for rescued sessions so that
    # archived entries (superseded-on-register after reboot PID reuse) get
    # tmux sessions even when the watchdog has not run yet. Gated by a
    # dedicated per-boot marker so the sweep runs once, not every shell.
    if not rescue.already_revived(sd, boot_id):
        probe = process_probe.PsProcessProbe(config.get("interop_timeout_seconds"))
        store = JournalStore(sd)
        archive = ArchiveStore(sd)
        with mutation_lock(sd):
            _verify_guessed_sids(store, _now())
            scan = store.scan()
            reviver.revive_crashed(
                scan.entries, boot, probe, tmux_spawner, store, archive,
                max_strikes=config.get("zombie_strikes"),
                max_host_deaths=config.get("host_death_max_revivals"),
                host_death_stable_seconds=config.get("host_death_stable_seconds"),
                now=_now(),
                remote_control_enabled=config.get("remote_control"),
                flags=FlagStore(sd),
                crr_bin=_resolve_service_bin(None),
                tab_health=tab_health.TabHealthStore(sd),
                # Reviver hardening (spec 2026-08-29): same wiring as
                # _cmd_revive — dormant without it.
                transcripts=transcript_source.RealTranscriptSource(),
                attached=tmux_spawner.attached_sessions(),
                running_sids=process_probe.PsProcessController(
                    config.get("interop_timeout_seconds")).resume_session_ids(),
                exits=_exit_log(sd),
            )
        rescue.mark_revived(sd, boot_id)
    live = tmux_spawner.list_sessions()
    attached = tmux_spawner.attached_sessions()
    if live is None or attached is None:
        # F16 tri-state: never prompt on an unconfirmed tmux state. Same
        # stderr note as `crr rescued`; the interactive shims redirect this
        # command's stderr to /dev/null on shell startup, so it stays quiet
        # there — a manual `crr rescue-check` still sees it.
        print(
            "crr rescue-check: tmux state unknown — rescued sessions may be undercounted",
            file=sys.stderr,
        )
        live, attached = set(), set()
    store = JournalStore(sd)
    found = rescue.rescued_sessions(store.scan().entries, live, attached)
    if not found:
        return 0

    # Atomic once-per-boot claim, taken BEFORE either visible outcome
    # below (prompt or headless notice) — the winner proceeds; a losing
    # shell (a concurrent shell already claimed this boot) exits silently
    # without printing anything (see claim_prompt's docstring).
    if not rescue.claim_prompt(sd, boot_id):
        return 0

    n = len(found)
    tab, tabs_expected = _tab_spawner(config)

    if not tabs_expected:
        # Genuinely headless (no GUI tabs on this host); we have a tty (this
        # function is tty-gated up top). Offer the tmux-window path (#headless).
        if not config.get("rescue_auto_open"):
            if not _rescue_prompt_yes(config, n):
                print("not now — 'crr rescued' lists them")
                return 0
        sessions = [(e["tmux_session"], _win_label(e["cwd"])) for e in found]
        _terminal_reopen(sessions, config, sd)  # may exec (replaces this process)
        return 0

    if tab is None:
        # Host HAS a concept of tabs but none is available right now (e.g. a
        # WSL host with a dead interop handler) — keep the honest notice.
        print(f"crr: {n} conversation(s) restored after the last reboot — "
              "'crr rescued' lists them; attach with: tmux attach -t <name>")
        return 0

    if not config.get("rescue_auto_open"):
        if not _rescue_prompt_yes(config, n):
            print("not now — 'crr rescued' lists them")
            return 0
    probe = process_probe.PsProcessProbe(config.get("interop_timeout_seconds"))
    controller = process_probe.PsProcessController(config.get("interop_timeout_seconds"))
    flags = FlagStore(sd)
    with mutation_lock(sd):
        for e in found:
            # reopen (NOT detmux): attach a tab AND keep the conversation
            # tracked, so it stays on the dashboard and is rescued again after
            # the next reboot (#30). Same op as the dashboard Reopen, minus its
            # restart: these sessions are already running in tmux, and
            # restarting them killed every healthy claude at one login (#189).
            res = ops.reopen(
                JournalStore(sd), ArchiveStore(sd), tmux_spawner, controller, flags,
                boot, probe, e["pid"], _now(),
                grace=config.get("close_grace_seconds"),
                remote_control=config.get("remote_control"),
                tab_spawner=tab, tabs_expected=tabs_expected,
                crr_bin=_resolve_service_bin(None),
                tab_health=tab_health.TabHealthStore(sd),
                restart=False,
            )
            # The shims invoke `crr rescue-check 2>/dev/null`; the user typed Y
            # and must see failures too, so both outcomes go to stdout.
            # Strike escalation rides the restore line (spec 2026-08-29): the
            # boot-time restore is where the user actually sees zombie tabs
            # open, so a session climbing toward give-up says so right here.
            strikes = e.get("revive_strikes", 0)
            max_strikes = config.get("zombie_strikes")
            suffix = (f" · strike {strikes}/{max_strikes} — process died upon "
                      f"revival; stops reviving at {max_strikes}"
                      if strikes > 0 else "")
            print(res.message + suffix)
            if tab is not None and res.degraded:
                # First tab didn't land — spawner is broken (e.g. a dead
                # wt.exe alias). Don't keep trying for the remaining
                # sessions; they'll each get the "attach with: tmux ..."
                # fallback instead of N identical failures.
                tab = None
    return 0


def _folder_trust() -> claude_trust.ClaudeFolderTrust:
    """Claude Code's folder-trust record for this user (read-only)."""
    return claude_trust.ClaudeFolderTrust(claude_trust.default_path(Path.home()))


def _new_session_dirs(config: cfg.Config, store: JournalStore, archive: ArchiveStore,
                      path: str, show_hidden: bool, *, sd: Path, tmux_spawner,
                      login_on: bool, clone_state: str) -> dict:
    """The ``/api/dirs`` body: one directory's subfolders, plus what the
    picker offers around them (the recent folders conversations ran in, the
    pinned folders, the limits, and whether a first prompt would be
    accepted). Raises ``new_session.PathError`` for a path the picker
    cannot show (the web layer turns it into its status).
    """
    browser = dir_browser.OsDirectoryBrowser()
    entries = store.scan().entries
    suggested = new_session.suggested_dirs(
        entries, archive.scan().records,
        cap=config.get("new_session_suggest_cap"),
        # A folder that has since gone would only 404 on tap.
        keep=lambda folder: folder.startswith("/") and browser.is_dir(folder) is True,
    )
    pinned, pinned_degraded = pins.listing(pins.PinStore(sd), browser)
    # None when tmux could not say: the picker shows "unknown", never 0.
    live = tmux_spawner.list_sessions()
    limits = {
        "prompt_max_bytes": config.get("new_session_prompt_max_bytes"),
        "max_live": config.get("new_session_max_live"),
        "live": None if live is None else new_session.live_new_sessions(entries, live),
    }
    return new_session.browse(
        browser, path, home=str(Path.home()), show_hidden=show_hidden,
        cap=config.get("new_session_dir_cap"), trust=_folder_trust(),
        suggested=suggested, pinned=pinned, pinned_degraded=pinned_degraded,
        limits=limits, prompt="available" if login_on else "login-required",
        clone=clone_state,
    )


def _clone_state(config: cfg.Config, login_on: bool) -> str:
    """Whether the picker may offer Clone, and if not, the first thing in
    the way (a ``contracts.DIRS_CLONE_STATES`` member). "no-git" comes
    before "login-required": logging in would not make it work."""
    if not config.get("new_session_clone"):
        return "off"
    if not git_clone.SubprocessGitCloner().available():
        return "no-git"
    return "available" if login_on else "login-required"


def _start_new_session(config: cfg.Config, sd: Path, cwd: str, *, boot,
                       tmux_spawner, prompt: str | None = None) -> new_session.StartResult:
    """Start a fresh claude in ``cwd`` — the one implementation behind the
    dashboard's New session and ``crr new``. ``prompt`` is claude's first
    message; it is validated in ``new_session.start`` and kept nowhere.

    Two short critical sections with the settle wait between them, never
    one lock held across the sleep: the spawn and its journal write are
    atomic against the revive timer, and so is the later withdrawal of a
    session that exited at once, but the wait itself blocks nothing.
    """
    store = JournalStore(sd)
    with mutation_lock(sd):
        res = _new_session_start_locked(config, store, cwd, boot=boot,
                                        tmux_spawner=tmux_spawner, prompt=prompt)
    if _new_session_settle(config, res):
        with mutation_lock(sd):
            res = new_session.confirm_started(store, tmux_spawner, res)
    return res


def _new_session_start_locked(config: cfg.Config, store: JournalStore, cwd: str, *,
                              boot, tmux_spawner,
                              prompt: str | None = None) -> new_session.StartResult:
    """``new_session.start`` with this host's adapters and limits. The
    caller holds ``mutation_lock``."""
    return new_session.start(
        store, tmux_spawner, boot, dir_browser.OsDirectoryBrowser(),
        cwd=cwd, sid=str(uuid.uuid4()), now=_now(), shell=host.login_shell(),
        remote_control=config.get("remote_control"),
        prompt=prompt,
        prompt_max_bytes=config.get("new_session_prompt_max_bytes"),
        max_live=config.get("new_session_max_live"),
        crr_bin=_resolve_service_bin(None), trust=_folder_trust(),
    )


def _new_session_settle(config: cfg.Config, res: new_session.StartResult) -> bool:
    """Wait out the settle time after a successful start. True when the
    caller should now run ``new_session.confirm_started`` (under the lock).
    Called with NO lock held."""
    settle = config.get("new_session_settle_seconds")
    if not res.ok or settle <= 0:
        return False
    time.sleep(settle)
    return True


def _saved_starts_listing(config: cfg.Config, sd: Path, *, login: bool) -> dict:
    """The ``GET /api/saved-starts`` body (and ``crr starts list --json``).
    ``login``: may this caller see prompt text?"""
    return saved_starts.listing(
        saved_starts.SavedStartStore(sd), dir_browser.OsDirectoryBrowser(),
        login=login, now=_now(),
        cap=config.get("saved_starts_max"),
        name_max_chars=config.get("saved_start_name_max_chars"),
        prompt_max_bytes=config.get("new_session_prompt_max_bytes"),
        late_grace_minutes=config.get("saved_start_late_grace_minutes"))


def _saved_start_action(config: cfg.Config, sd: Path, op: str, fields: Mapping[str, Any],
                        *, login: bool, boot, tmux_spawner) -> saved_starts.Result:
    """One saved-start op: the one implementation behind ``POST
    /api/saved-starts`` and ``crr starts``.

    ``login`` is "a logged-in dashboard request, or the owner at the host's
    command line"; the core functions refuse a prompt or a schedule without
    it. Every write is under ``mutation_lock``: the watchdog, a separate
    process, writes this store too. ``boot`` and ``tmux_spawner`` are used
    by ``run`` alone.
    """
    store = saved_starts.SavedStartStore(sd)
    browser = dir_browser.OsDirectoryBrowser()
    if op == "run":
        # Not under the lock: `_start_new_session` takes it itself, twice,
        # with the settle wait between.
        entry, refusal = saved_starts.runnable(store, fields["id"], login=login)
        if entry is None:
            return refusal
        res = _start_new_session(config, sd, entry["cwd"], boot=boot,
                                 tmux_spawner=tmux_spawner,
                                 prompt=entry["prompt"] or None)
        with mutation_lock(sd):
            saved_starts.record_run(store, entry["id"], at=_now(), ok=res.ok,
                                    message=res.message, scheduled=False)
        return saved_starts.Result(res.ok, res.message, degraded=res.degraded,
                                   id=entry["id"])
    with mutation_lock(sd):
        if op == "save":
            return saved_starts.save(
                store, browser, new_id=str(uuid.uuid4()), name=fields["name"],
                cwd=fields["cwd"], prompt=fields.get("prompt") or None, now=_now(),
                cap=config.get("saved_starts_max"),
                name_max_chars=config.get("saved_start_name_max_chars"),
                prompt_max_bytes=config.get("new_session_prompt_max_bytes"),
                login=login)
        if op == "delete":
            return saved_starts.delete(store, fields["id"])
        if op == "schedule":
            return saved_starts.schedule(
                store, browser, fields["id"], run_at=fields["run_at"], now=_now(),
                login=login,
                prompt_max_bytes=config.get("new_session_prompt_max_bytes"))
        if op == "unschedule":
            return saved_starts.unschedule(store, fields["id"])
    raise ValueError(f"unknown saved-start op: {op!r}")


def _saved_starts_pass(config: cfg.Config, *, boot, tmux_spawner,
                       blocked: str | None) -> None:
    """The watchdog's scheduled-start step: run each saved start whose one
    scheduled time has come, at most once each.

    ``blocked`` is whatever is stopping this pass from reviving (no boot
    identity, no tmux, an expired Claude login), in words, or None. A due
    start waits on it, as it waits on `new_session = false`, an unknown
    tmux state, the session limit and an uncheckable folder
    (``saved_starts.hold_reason``), until ``saved_start_late_grace_minutes``
    after its time; past that it is marked missed and never run.

    The order that makes it at-most-once is ``saved_starts.claim_due``'s:
    the entry loses its ``run_at`` and is marked "attempt made" on disk
    before ``new_session.start`` is called, in the same lock hold, so
    nothing that happens from there on (a refusal, a kill, a power cut)
    leaves anything a later pass would start again.

    A fault here must not fail the watchdog's unit, which exists to revive
    sessions: it is reported on stderr and the pass goes on. (A fault after
    the attempt was written down still cannot cause a second start.)
    """
    try:
        _run_due_saved_starts(config, boot=boot, tmux_spawner=tmux_spawner,
                              blocked=blocked)
    except Exception as exc:
        print(f"crr revive: scheduled starts: {type(exc).__name__}: {exc}",
              file=sys.stderr)


def _run_due_saved_starts(config: cfg.Config, *, boot, tmux_spawner,
                          blocked: str | None) -> None:
    sd = state_dir.state_dir()
    store = saved_starts.SavedStartStore(sd)
    if store.is_degraded():
        print(f"crr revive: scheduled starts: {saved_starts.FILENAME} cannot be read, "
              "so nothing in it will run (repair or delete it)", file=sys.stderr)
        return
    # The common pass: nothing is due. No lock, no tmux call, no write.
    scheduled = {e["id"] for e in saved_starts.due(store.read(), now=_now())}
    if not scheduled:
        return
    journal_store = JournalStore(sd)
    browser = dir_browser.OsDirectoryBrowser()
    claimed: set[str] = set()
    while True:
        res = None
        with mutation_lock(sd):
            facts: dict[str, Any] = {}

            def not_now(entry: Mapping[str, Any]) -> str | None:
                if not facts:
                    # Asked only for a start that is due, and once per claim.
                    usable = blocked is None and tmux_spawner is not None
                    facts["live"] = tmux_spawner.list_sessions() if usable else None
                    facts["entries"] = journal_store.scan().entries
                return saved_starts.hold_reason(
                    entry, enabled=config.get("new_session"), blocked=blocked,
                    live=facts["live"], journal_entries=facts["entries"],
                    max_live=config.get("new_session_max_live"), browser=browser)

            claim = saved_starts.claim_due(
                store, now=_now(),
                grace_minutes=config.get("saved_start_late_grace_minutes"),
                not_now=not_now)
            if claim is not None and claim["id"] not in claimed:
                claimed.add(claim["id"])
                # From here the store no longer shows this start as scheduled.
                res = _new_session_start_locked(
                    config, journal_store, claim["cwd"], boot=boot,
                    tmux_spawner=tmux_spawner, prompt=claim["prompt"] or None)
                saved_starts.record_run(store, claim["id"], at=_now(), ok=res.ok,
                                        message=res.message, scheduled=True)
        if res is None:
            break
        if _new_session_settle(config, res):
            with mutation_lock(sd):
                confirmed = new_session.confirm_started(journal_store, tmux_spawner, res)
                if confirmed.ok != res.ok:
                    saved_starts.record_run(store, claim["id"], at=_now(),
                                            ok=confirmed.ok, message=confirmed.message,
                                            scheduled=True)
                res = confirmed
        # Says which start and how it went; never the prompt (the result
        # message does not carry it).
        print(f'crr revive: scheduled start "{claim["name"]}": {res.message}',
              file=sys.stdout if res.ok else sys.stderr)
    for entry in store.read():
        run = entry["last_run"]
        if entry["id"] in scheduled and entry["id"] not in claimed \
                and entry["run_at"] is None and run is not None and run["missed"]:
            print(f'crr revive: scheduled start "{entry["name"]}": {run["message"]}',
                  file=sys.stderr)


def _saved_starts_doctor(config: cfg.Config, sd: Path) -> tuple[bool | None, str] | None:
    """doctor's `scheduled starts` line, or None when nothing is pending or
    missed."""
    return saved_starts.doctor_line(
        saved_starts.SavedStartStore(sd), now=_now(),
        grace_minutes=config.get("saved_start_late_grace_minutes"))


def _local_and_utc(stamp: str) -> str:
    """A stored UTC instant as this host's local time, with the UTC form
    beside it: ``2027-01-03 05:30 FXT (2027-01-03T02:30:00+00:00)``."""
    local = datetime.fromisoformat(stamp).astimezone()
    return f"{local:%Y-%m-%d %H:%M} {local.tzname() or 'local'} ({stamp})"


def _parse_at(text: str) -> str | None:
    """``crr starts schedule --at``: a date AND a time, read as this host's
    local time unless it carries its own UTC offset, as an ISO-8601 instant
    with an offset. None when it is not one."""
    text = text.strip()
    if ":" not in text:      # a date alone would silently mean midnight
        return None
    try:
        when = datetime.fromisoformat(text)
        if when.tzinfo is None:
            when = when.astimezone()     # naive = the system's local time zone
        return when.isoformat()
    except (ValueError, OverflowError, OSError):
        return None


def _print_saved_starts(payload: Mapping[str, Any]) -> None:
    if payload["degraded"]:
        print(f"crr starts: {saved_starts.FILENAME} in crr's state directory cannot be "
              "read; repair or delete it", file=sys.stderr)
        return
    if not payload["starts"]:
        print("no saved starts (crr starts save NAME [DIR] [--prompt TEXT])")
        return
    for row in payload["starts"]:
        print(f'{row["id"][:8]}  {row["name"]}')
        gone = {False: "  (folder is missing)", None: "  (could not check the folder)",
                True: ""}[row["exists"]]
        print(f'    folder:    {row["cwd"]}{gone}')
        size = len((row["prompt"] or "").encode("utf-8"))
        print("    prompt:    " + (f"yes, {size} bytes" if row["has_prompt"] else "none"))
        if row["run_at"] is not None:
            print(f'    scheduled: {_local_and_utc(row["run_at"])}, once')
            if row["waiting"]:
                print(f'    waiting:   {row["waiting"]}')
        run = row["last_run"]
        if run is not None:
            word = ("missed" if run["missed"] else
                    {True: "started", False: "failed", None: "unknown"}[run["ok"]])
            how = "scheduled" if run["scheduled"] else "run by hand"
            print(f'    last run:  {word}, {how}, {_local_and_utc(run["at"])}')
            print(f'               {run["message"]}')


def _cmd_starts(args: argparse.Namespace) -> int:
    """``crr starts``: saved starts from the host's own command line. The
    person at it owns the host, so prompts and schedules need no dashboard
    login here (as ``crr new --prompt`` needs none)."""
    config = _load_config()
    sd = state_dir.state_dir()
    action = getattr(args, "action", None) or "list"
    if action == "list":
        payload = _saved_starts_listing(config, sd, login=True)
        if getattr(args, "json", False):
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0
        _print_saved_starts(payload)
        return 2 if payload["degraded"] else 0

    boot = tmux_spawner = None
    if action == "save":
        # A relative DIR means "relative to where I am", as for `crr new`.
        fields = {"name": args.name,
                  "cwd": os.path.abspath(args.dir) if args.dir else os.getcwd(),
                  "prompt": args.prompt or ""}
    elif action == "schedule":
        if not config.get("new_session"):
            print("crr starts schedule: scheduled starts are off while new_session = "
                  "false (the watchdog would not run it)", file=sys.stderr)
            return 2
        when = _parse_at(args.at)
        if when is None:
            print("crr starts schedule: --at takes a date and a time in this host's "
                  'local time, like --at "2027-01-03 05:30"', file=sys.stderr)
            return 2
        fields = {"id": args.start, "run_at": when}
    else:
        fields = {"id": args.start}
    if action == "run":
        try:
            boot = boot_identity.detect()
        except NotImplementedError as exc:
            print(f"crr starts run: {exc}", file=sys.stderr)
            return 2
        tmux_spawner = _real_tmux(config)
        if not tmux_spawner.available():
            print("crr starts run: tmux is required to start a session but was not found",
                  file=sys.stderr)
            return 2
    res = _saved_start_action(config, sd, action, fields, login=True, boot=boot,
                              tmux_spawner=tmux_spawner)
    if not res.ok:
        print(f"crr starts {action}: {res.message}", file=sys.stderr)
        return 2
    print(res.message)
    if action == "schedule":
        entry = saved_starts.find(saved_starts.SavedStartStore(sd).read(), res.id)
        if entry is not None and entry["run_at"] is not None:
            print(f'  that is {_local_and_utc(entry["run_at"])}. It runs once, when the '
                  "watchdog next passes after that time; more than "
                  f'{config.get("saved_start_late_grace_minutes")} minutes late and it '
                  "is marked missed instead")
    return 0


def _cmd_new(args: argparse.Namespace) -> int:
    """``crr new [DIR]``: the CLI twin of the dashboard's New session."""
    try:
        boot = boot_identity.detect()
    except NotImplementedError as exc:
        print(f"crr new: {exc}", file=sys.stderr)
        return 2
    config = _load_config()
    tmux_spawner = _real_tmux(config)
    if not tmux_spawner.available():
        print("crr new: tmux is required to start a session but was not found",
              file=sys.stderr)
        return 2
    # A relative DIR means "relative to where I am", which only the CLI can
    # know; the web surface accepts absolute paths only.
    cwd = os.path.abspath(args.dir) if args.dir else os.getcwd()
    res = _start_new_session(config, state_dir.state_dir(), cwd, boot=boot,
                             tmux_spawner=tmux_spawner, prompt=args.prompt)
    print(res.message, file=sys.stdout if res.ok else sys.stderr)
    return 0 if res.ok else 2


def _session_changes(config: cfg.Config, store: JournalStore, pid: int) -> dict:
    """What git says changed in journal entry ``pid``'s folder: the one
    implementation behind ``GET /api/changes`` and ``crr changes``."""
    return changes_mod.read(
        store, dir_browser.OsDirectoryBrowser(), git_changes.SubprocessGitReader(), pid,
        timeout_seconds=config.get("session_changes_timeout_seconds"),
        max_files=config.get("session_changes_max_files"),
        max_diff_bytes=config.get("session_changes_max_diff_bytes"),
        clock=time.monotonic,
    )


def _cmd_changes(args: argparse.Namespace) -> int:
    """``crr changes PID``: the CLI twin of the dashboard's what-changed
    view. Read-only. Exit 0 when git answered (changes or none), 2 when
    there was nothing to read or crr could not tell, with the reason."""
    if args.pid <= 0:
        print("crr changes: pid must be a positive integer", file=sys.stderr)
        return 2
    payload = _session_changes(_load_config(), JournalStore(state_dir.state_dir()), args.pid)
    ok = payload["state"] == changes_mod.OK
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    elif ok:
        print(changes_mod.render_text(payload))
    else:
        print(f"crr changes: {changes_mod.render_text(payload)}", file=sys.stderr)
    return 0 if ok else 2


def make_web_handler(
    sessions_provider: Callable[[], dict],
    allowed_hosts: set[str] | Callable[[], set[str]],
    allowed_suffixes: tuple[str, ...],
    action_provider: Callable[[str, int], tuple[bool, str]] | None = None,
    diagnostics_provider: Callable[[], dict] | None = None,
    untracked_provider: Callable[[str, int, int], dict] | None = None,
    host_crash_loop_provider: Callable[[str, int, int], dict] | None = None,
    discoverable_provider: Callable[[str, int, int], dict] | None = None,
    sid_action_provider: Callable[[str, str], tuple[bool, str]] | None = None,
    recall_provider: Callable[[str, str | None], dict] | None = None,
    exclusions_provider: Callable[[], dict] | None = None,
    exclusions_writer: Callable[[object], dict] | None = None,
    settings_provider: Callable[[], dict] | None = None,
    settings_writer: Callable[[object], dict] | None = None,
    qr_svg_provider: Callable[[], str | None] | None = None,
    machines_provider: Callable[[], dict] | None = None,
    reauth_provider: Callable[[], tuple[bool, str, bool]] | None = None,
    reauth_code_provider: Callable[[str], tuple[bool, str, bool]] | None = None,
    tunnel_provider_fn: Callable[[], dict] | None = None,
    tunnel_writer: Callable[[object], dict] | None = None,
    tunnel_action_provider: Callable[[str], dict] | None = None,
    dirs_provider: Callable[[str, bool], dict] | None = None,
    new_session_provider: Callable[[str, str | None], tuple[bool, str, bool]] | None = None,
    mkdir_provider: Callable[[str, str], tuple[bool, str, str | None]] | None = None,
    pins_provider: Callable[[str, str], tuple[bool, str, bool]] | None = None,
    clone_provider: Callable[[str, str, str | None], tuple[bool, str, str | None]] | None = None,
    saved_starts_provider: Callable[[bool], dict] | None = None,
    saved_start_action_provider: (
        Callable[[str, Mapping[str, str], bool], tuple[bool, str, bool, bool]] | None
    ) = None,
    pane_provider: Callable[[int], dict] | None = None,
    pane_input_provider: (
        Callable[[int, str | None, str | None, str | None], tuple[bool, str]] | None
    ) = None,
    pane_choice_provider: (
        Callable[[int, str, str, str | None], tuple[bool, str]] | None
    ) = None,
    chat_provider: Callable[[int, str | None, str | None], dict] | None = None,
    changes_provider: Callable[[int], dict] | None = None,
    upload_provider: (
        Callable[[int, str, bytes], tuple[bool, str, str | None, str | None, int | None]] | None
    ) = None,
    auth_enabled_fn: Callable[[], bool] | None = None,
    auth_check: Callable[[str], bool] | None = None,
    setup_mode_fn: Callable[[], bool] | None = None,
    login_provider: Callable[[str], tuple[bool, str, dict[str, str]]] | None = None,
    logout_provider: Callable[[], dict[str, str]] | None = None,
    dashboard_auth_provider: Callable[[dict], tuple[bool, str]] | None = None,
    bootstrap_state_fn: Callable[[], dict] | None = None,
    poll_seconds: int | None = None,
    version_check_seconds: int | None = None,
    confirm_arm_seconds: int | None = None,
    notice_seconds: int | None = None,
    reload_delay_ms: int | None = None,
    flash_ms: int | None = None,
    zombie_strikes: int | None = None,
    filter_debounce_ms: int | None = None,
    diag_error_display_cap: int | None = None,
    reauth_success_display_ms: int | None = None,
    longpress_ms: int | None = None,
    longpress_move_px: int | None = None,
    git_short: str = "",
    session_view_poll_seconds: int | None = None,
    session_view: bool | None = None,
    session_view_requires_login: bool | None = None,
    session_changes: bool | None = None,
    session_upload: bool | None = None,
    upload_max_bytes: int | None = None,
    upload_idle_timeout_seconds: float | None = None,
    request_body_max_bytes: int | None = None,
) -> type[BaseHTTPRequestHandler]:
    """Build an http.server handler bound to the given dependencies.

    Thin adapter: it only marshals bytes to/from ``web.handle_request``
    (the pure core handler that owns routing + the security gate).

    ``auth_enabled_fn`` is re-evaluated on EVERY request (not cached at
    handler construction) — enabling/disabling login from the Settings
    modal or the bootstrap prompt takes effect on the very next poll, with
    no service restart. ``auth_enabled`` is only ever forwarded to
    ``web.handle_request`` alongside a live ``auth_check`` (see the `and`
    below) — this is the one choke point all requests pass through, so it
    is structurally impossible for the gate to fire with no way to
    validate a cookie (spec 2026-08-26, Task 4 review: "silently fails
    open if auth_enabled=True but auth_check=None").

    ``allowed_hosts`` may be a plain set or a zero-arg callable: a callable
    is re-resolved per request, the auth_enabled_fn pattern — a Settings-
    modal cloudflare-hostname change (SettingsStore-backed, see
    ``_web_allowed_hosts``) takes effect on the very next poll, no service
    restart. ``config.toml``'s ``host_allowlist_extras`` is NOT live this
    way: ``_cmd_web``'s callable closes over one ``Config`` loaded at
    startup, so an edit there still needs a restart to take effect — only
    the disk-backed tunnel override is re-read every call.

    Request bodies. Nothing is read from the socket on a Content-Length's
    say-so alone. For every route but the upload, a body longer than
    ``request_body_max_bytes`` (or a Content-Length that is not a number)
    is refused unread (``web.body_refusal``). The upload's body is not read
    here at all: ``web.handle_request`` asks for it through ``body_reader``
    once the host, the login, the content type, the pid, the name and the
    size have all passed, so a request that is going to be refused never
    gets to send it.
    """
    body_max = (cfg.DEFAULTS["request_body_max_bytes"] if request_body_max_bytes is None
                else request_body_max_bytes)
    upload_idle = (cfg.DEFAULTS["upload_idle_timeout_seconds"]
                   if upload_idle_timeout_seconds is None else upload_idle_timeout_seconds)

    class _Handler(BaseHTTPRequestHandler):
        def _send(self, resp: web.Response) -> None:
            self.send_response(resp.status)
            for key, value in resp.headers.items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(resp.body)))
            self.end_headers()
            self.wfile.write(resp.body)

        def _read_upload(self, length: int) -> bytes | None:
            """The upload's body: ``length`` bytes, fewer if the connection
            ended first, None if it stalled or broke. The time limit is an
            IDLE limit (it applies to each wait for more bytes), so a slow
            phone link is fine and a dead one does not hold a thread and a
            buffer for good. After this the connection is not reused."""
            self.close_connection = True
            try:
                self.connection.settimeout(upload_idle)
                return self.rfile.read(length)
            except (OSError, ValueError):     # socket.timeout is an OSError
                return None

        def _dispatch(self, method: str) -> None:
            path, _, query = self.path.partition("?")
            body, body_reader = b"", None
            if web.reads_own_body(method, path):
                body_reader = self._read_upload
            else:
                refusal = web.body_refusal(self.headers, body_max)
                if refusal is not None:
                    # The body was not read, so this connection cannot carry
                    # another request.
                    self.close_connection = True
                    self._send(refusal)
                    return
                length = web.content_length(self.headers) or 0
                body = self.rfile.read(length) if length else b""
            auth_enabled = bool(auth_enabled_fn()) if auth_enabled_fn else False
            setup_mode = bool(setup_mode_fn()) if setup_mode_fn else False
            hosts = allowed_hosts() if callable(allowed_hosts) else allowed_hosts
            resp = web.handle_request(
                method, path, self.headers, body,
                sessions_provider=sessions_provider,
                action_provider=action_provider,
                diagnostics_provider=diagnostics_provider,
                untracked_provider=untracked_provider,
                host_crash_loop_provider=host_crash_loop_provider,
                discoverable_provider=discoverable_provider,
                sid_action_provider=sid_action_provider,
                recall_provider=recall_provider,
                exclusions_provider=exclusions_provider,
                exclusions_writer=exclusions_writer,
                settings_provider=settings_provider,
                settings_writer=settings_writer,
                qr_svg_provider=qr_svg_provider,
                machines_provider=machines_provider,
                reauth_provider=reauth_provider,
                reauth_code_provider=reauth_code_provider,
                tunnel_provider_fn=tunnel_provider_fn,
                tunnel_writer=tunnel_writer,
                tunnel_action_provider=tunnel_action_provider,
                dirs_provider=dirs_provider,
                new_session_provider=new_session_provider,
                pane_provider=pane_provider,
                pane_input_provider=pane_input_provider,
                pane_choice_provider=pane_choice_provider,
                chat_provider=chat_provider,
                changes_provider=changes_provider,
                upload_provider=upload_provider,
                body_reader=body_reader,
                mkdir_provider=mkdir_provider,
                pins_provider=pins_provider,
                clone_provider=clone_provider,
                saved_starts_provider=saved_starts_provider,
                saved_start_action_provider=saved_start_action_provider,
                auth_enabled=auth_enabled and auth_check is not None,
                auth_check=auth_check,
                # web.handle_request's gate checks auth_enabled first (elif
                # setup_mode second), so CORRUPT/ENABLED always wins even if
                # setup_mode is also true here — no extra guard needed.
                setup_mode=setup_mode,
                login_provider=login_provider,
                logout_provider=logout_provider,
                dashboard_auth_provider=dashboard_auth_provider,
                bootstrap_state=bootstrap_state_fn() if bootstrap_state_fn else None,
                query=query,
                allowed_hosts=hosts,
                allowed_suffixes=allowed_suffixes,
                poll_seconds=poll_seconds,
                version_check_seconds=version_check_seconds,
                confirm_arm_seconds=confirm_arm_seconds,
                notice_seconds=notice_seconds,
                reload_delay_ms=reload_delay_ms,
                diag_error_display_cap=diag_error_display_cap,
                flash_ms=flash_ms,
                zombie_strikes=zombie_strikes,
                filter_debounce_ms=filter_debounce_ms,
                reauth_success_display_ms=reauth_success_display_ms,
                longpress_ms=longpress_ms,
                longpress_move_px=longpress_move_px,
                git_short=git_short,
                session_view_poll_seconds=session_view_poll_seconds,
                session_view=session_view,
                session_view_requires_login=session_view_requires_login,
                session_changes=session_changes,
                session_upload=session_upload,
                upload_max_bytes=upload_max_bytes,
            )
            if body_reader is not None:
                # Whether or not the upload's body was read: never reuse
                # a connection that may still have it in flight.
                self.close_connection = True
            self._send(resp)

        def do_GET(self) -> None:
            self._dispatch("GET")

        def do_POST(self) -> None:
            self._dispatch("POST")

        def log_message(self, *_args) -> None:  # keep the poll path quiet
            pass

    return _Handler


def _select_diag_source():
    """The diagnostics source adapter for this platform (composition root)."""
    if platform.system() == "Darwin":
        return diagnostics_macos
    # WSL without journald: use the Windows/WSL source (WinEvent + OOM
    # forensics). When journald IS present (systemd-in-WSL, or native Linux)
    # it stays the source — it already answers boots/prev_boot_errors that the
    # WSL source degrades.
    if (
        platform.system() == "Linux"
        and host.is_wsl()
        and not diag_source.available()
    ):
        return diagnostics_windows
    return diag_source  # journald (native Linux, or WSL with systemd)


def _diagnostics_params(source, config: cfg.Config) -> dict:
    """The generating caps/lookback/timeout for ``source`` (audit P3/P5).

    Records only the config keys the selected source's ``collect`` actually
    reads — recording a sibling source's keys would be a lineage lie, not a
    lineage. Mirrors ``_select_diag_source``'s branching so the mapping
    can't silently drift from which source is actually wired.
    """
    if source is diagnostics_windows:
        return {
            "event_cap": config.get("diagnose_event_cap"),
            "timeout_seconds": config.get("interop_timeout_seconds"),
        }
    if source is diagnostics_macos:
        return {
            "lookback": config.get("diagnose_macos_lookback"),
            "event_cap": config.get("diagnose_event_cap"),
            "timeout_seconds": config.get("diagnose_macos_timeout_seconds"),
        }
    if source is diag_source:
        # journald (native Linux, or WSL with systemd) — diag_source's collect().
        return {
            "lookback_boots": config.get("diagnose_lookback_boots"),
            "event_cap": config.get("diagnose_event_cap"),
            "line_cap": config.get("diagnose_line_cap"),
            "scan_cap": config.get("diagnose_scan_cap"),
            "window_minutes": config.get("diagnose_window_minutes"),
            "timeout_seconds": config.get("interop_timeout_seconds"),
        }
    # No implicit fallthrough: a future source falling through to
    # journald's params would silently inherit journald's lineage claim.
    raise ValueError(f"unknown diagnostics source {getattr(source, 'SOURCE_NAME', source)!r}")


def gather_diagnostics(config: cfg.Config, source: "ports.DiagnosticsSource | None" = None) -> dict:
    """Query the platform diagnostics source, degrading (never aborting).

    Timeout-guarded and lazy (never on the poll path). The per-source
    query/degrade lives in the adapter's ``collect``; this only selects the
    source and wraps its result in the contract-valid /api/diagnostics
    payload (failed sources listed in ``degraded``, never silently empty).
    """
    source = source or _select_diag_source()
    boots, prev, events, degraded = source.collect(config)
    return diag_core.build_payload(
        source=source.SOURCE_NAME, boots=boots, prev_boot_errors=prev,
        host_events=events, degraded=degraded,
        params=_diagnostics_params(source, config),
    )


def _cmd_diagnose(args: argparse.Namespace) -> int:
    payload = gather_diagnostics(_load_config())
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    # Source + boot identity first (F12: lineage before the verdict).
    print(f"source: {payload['source']}")
    boots = payload["boots"]
    if boots:
        b = boots[0]
        print(f"boot: {b.get('boot_id')} (start {b.get('start')}, stop {b.get('stop') or 'ongoing'})")
    if payload["degraded"]:
        print(f"(degraded sources: {', '.join(payload['degraded'])})", file=sys.stderr)
    # Plain-English verdict first (the "why", before the raw evidence).
    for sentence in payload["summary"]:
        print(f"• {sentence}")
    print()
    print(f"boots on record: {len(payload['boots'])}")
    events = payload["host_events"]
    if events:
        print("host death / shutdown / OOM events in the previous boot:")
        for line in events:
            print(f"  {line}")
    else:
        print("no OOM / shutdown / watchdog events found in the previous boot")
    print(f"previous-boot errors: {len(payload['prev_boot_errors'])} (use --json to see them)")
    return 0


def _cmd_gc(_args: argparse.Namespace) -> int:
    config = _load_config()
    retention = config.get("archive_retention_days")
    sd = state_dir.state_dir()
    archive = ArchiveStore(sd)
    now = _now()
    removed_sid8s: list[str] = []
    # (#171) Shells with no conversation from earlier boots: nothing else ever
    # removes them, and they block re-keying revived sessions onto their pids.
    try:
        current_boot = boot_identity.detect().current()
    except NotImplementedError:
        current_boot = None  # no boot identity: nothing can be proved stale
    store = JournalStore(sd)
    stale_pids: list[int] = []
    with mutation_lock(sd):
        scan = archive.scan()
        for record in scan.records:
            if is_expired(record, now, retention):
                sid = record["entry"]["claude"]["session_id"]
                archive.remove(sid)
                removed_sid8s.append(sid[:8])
        for entry in store.scan().entries:
            if classifier.is_stale_shell(entry, current_boot):
                store.remove(entry["pid"])
                stale_pids.append(entry["pid"])
    # (#170) Deliberate ends the SessionEnd hook recorded. The hook drops old
    # ones itself each time it records; this is for a host where it has since
    # been uninstalled.
    keep_days = config.get("session_end_keep_days")
    ends_removed = session_end.SessionEndStore(sd).prune(time.time(), keep_days)
    # "Needs you" records. The watchdog sweeps these every pass; this is for
    # a host where it is not running. Whether a session runs is not asked
    # here (None: unknown), so only an answered or too-old record goes.
    try:
        waits_removed = _sweep_attention(sd, config, [], None, None, None)
    except Exception as exc:
        waits_removed = 0
        print(f"crr gc: the needs-you sweep failed ({type(exc).__name__}: {exc})",
              file=sys.stderr)
    for name, reason in scan.problems:
        print(f"crr gc: skipped unreadable archive file {name}: {reason}", file=sys.stderr)
    if ends_removed:
        print(f"gc: removed {ends_removed} recorded session end(s) older than {keep_days} days")
    if waits_removed:
        print(f"gc: removed {waits_removed} \"needs you\" record(s) that no longer count")
    print(f"gc: removed {len(stale_pids)} stale shell entr{'y' if len(stale_pids) == 1 else 'ies'} "
          "(no conversation, from an earlier boot)")
    print(f"gc: removed {len(removed_sid8s)} archive record(s) older than {retention} days, "
          f"kept {len(scan.records) - len(removed_sid8s)}")
    if removed_sid8s:
        print(f"removed: {removed_sid8s}")
    return 0


def _cmd_kicks(args: argparse.Namespace) -> int:
    """#35: the watchdog's auto-kick lineage had no human read path.

    Same shape and reasoning as `crr archive --list` (run-2 F15): recording
    the conditions that produced an action is only half of P8 — an operator
    has to be able to ASK. This is the command that answers "why did crr
    restart that session, and under what thresholds?".

    Read-only, no mutation_lock (mirrors `archive --list`).
    """
    if not args.list:
        print("usage: crr kicks --list", file=sys.stderr)
        return 2
    sd = state_dir.state_dir()
    store = bridge_kicks.KickHistoryStore(sd)
    if store.is_degraded():
        print(f"crr kicks: {sd / bridge_kicks.FILENAME} is unreadable — "
              "the watchdog is auto-kicking nothing until it is fixed or removed",
              file=sys.stderr)
        return 2
    sids = store.session_ids()
    if not sids:
        print("no auto-kick attempts recorded")
        return 0
    for sid in sids:
        log = store.attempt_log(sid)
        print(f"{sid[:8]}  {store.attempts(sid)} attempt(s) since the last confirmed reconnect")
        if not log:
            # A counter-only file written before #35. Say so rather than
            # printing nothing, which would read as "no attempts".
            print("    (no lineage recorded — counters predate `crr kicks`)")
            continue
        for a in log:
            when = _iso_or_raw(a.get("at"))
            if a.get("event"):
                # A lifecycle record, not a kick attempt — rendering it
                # through the attempt format printed a row of "?" for every
                # field it does not have.
                print(f"    {when}  bridge {a['event']}")
                continue
            outcome = a.get("outcome", "outcome not recorded")
            mark = "ok" if a.get("outcome_ok") else "FAILED" if "outcome_ok" in a else "?"
            print(f"    {when}  pid {a.get('pid', '?')}  "
                  f"{_kick_justification(a)}  -> {mark}: {outcome}")
    return 0


def _kick_justification(a: Mapping[str, Any]) -> str:
    """The one-line "why" of a recorded kick attempt (#35).

    TWO vocabularies, deliberately, because two detectors have written this
    log. The reachability detector (spec 2026-08-09, Phase 3) replaced the
    record-counting one, but the attempt log is BOUNDED, not migrated — so
    every installed copy still holds old records, and rendering them
    through the new format (or the new ones through the old) prints a row
    of "?" for a field the record never had. That is worse than useless
    here: this is the command a human runs to find out why their live
    session was restarted, so a blank answer reads as "crr does not know".

    Dispatch is on the key that identifies the writer, not on a version
    number the old records do not carry.
    """
    if "reachability" in a:
        bits = [str(a["reachability"])]
        if a.get("status"):
            bits.append(f"status {a['status']}")
        if a.get("waiting_for"):
            bits.append(f"blocked on {a['waiting_for']}")
        if a.get("bridge_session_id"):
            # A kick on a non-null id should not happen; show it if it did.
            bits.append(f"bridge {a['bridge_session_id']}")
        elif a.get("field_present"):
            bits.append("bridgeSessionId null")
        return f"{', '.join(bits)} (Claude Code's own state file)"
    if "bridge_since" in a:
        return (f"{a['bridge_since']} records since the bridge marker "
                f"(threshold {a.get('stale_after', '?')})")
    return "no observation recorded"


def _iso_or_raw(ts) -> str:
    """A stored epoch float as a readable UTC stamp, or the raw value."""
    if not isinstance(ts, (int, float)) or isinstance(ts, bool):
        return str(ts)
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


def _cmd_archive(args: argparse.Namespace) -> int:
    """F15: archive lineage had no human read path — `crr archive --list`.

    Read-only (no mutation_lock — mirrors config --effective's no-lock
    reads, not gc's read-modify-write).
    """
    if not args.list:
        print("usage: crr archive --list", file=sys.stderr)
        return 2
    sd = state_dir.state_dir()
    scan = ArchiveStore(sd).scan()
    for name, reason in scan.problems:
        print(f"crr archive: skipped unreadable archive file {name}: {reason}", file=sys.stderr)
    if not scan.records:
        print("no archived sessions")
        return 0
    for record in sorted(scan.records, key=lambda r: r["archived_at"], reverse=True):
        sid8 = record["entry"]["claude"]["session_id"][:8]
        cwd = record["entry"]["cwd"]
        print(f"{record['reason']:<22} {record['archived_at']} {sid8} {cwd}")
    return 0


def _settings_payload(sd: Path, config: cfg.Config) -> dict:
    """The Settings modal's global auto-kick row (spec 2026-08-07, Slice 3),
    mirroring exclusions_provider's shape: the dashboard's own stored value
    plus enough of config.toml's baseline that the UI can show the resolved
    outcome without duplicating the global/session truth table client-side.

    ``resolved`` (review fix-wave 2026-08-07, FIX 4 — MINOR, same principle
    as commit b4fe3b6) uses ``effective_global_autokick()``, NOT the raw
    stored override: while the settings store is degraded, the watchdog
    auto-kicks NOTHING at all (fail-closed, FIX 1/Slice 2's
    ``_kick_dropped_bridges`` guard), so the checkbox this field drives
    (``page.html``'s ``cb.checked = !!data.resolved``) must not render
    CHECKED — a state the system is not honouring — while every session
    card (built from the same ``effective_global_autokick()``, per b4fe3b6)
    renders ``global-off``. ``degraded`` is still surfaced separately so the
    Settings modal states the reason, not just the honest-off outcome.
    """
    settings_store = settings.SettingsStore(sd)
    config_default = config.get("remote_control_autokick")
    resolved = settings_store.effective_global_autokick()
    if resolved is None:
        resolved = config_default
    return {
        "contract": contracts.SETTINGS_CONTRACT_VERSION,
        "autokick": settings_store.read_global_autokick(),
        "resolved": resolved,
        "config_default": config_default,
        "degraded": settings_store.is_degraded(),
    }


def _write_global_autokick_locked(sd: Path, value: bool | None) -> None:
    """Set (or clear) the dashboard's global auto-kick override, under
    ``mutation_lock`` (review fix-wave 2026-08-07, FIX 3 — IMPORTANT).

    ``SettingsStore.write_global_autokick``/``write_session_autokick`` are
    each individually atomic (tmp file + rename), but that only makes ONE
    call safe — it does not make two CONCURRENT calls safe together.
    ``ThreadingHTTPServer`` serves POSTs on separate threads, so without a
    shared lock around the whole read-modify-write, this interleaving is
    possible: a per-session write reads ``{"autokick": true}``, THEN the
    global switch flips to False, THEN the per-session write lands —
    carrying its stale ``autokick: true`` read forward and silently
    reverting the panic switch back on. See
    ``_write_session_autokick_locked`` (the other half of this pair) and
    ``test_cli.py``'s FIX 3 tests, which prove the lock is actually held
    for the FULL operation via a non-blocking probe.
    """
    with mutation_lock(sd):
        settings.SettingsStore(sd).write_global_autokick(value)


def _write_session_autokick_locked(sd: Path, sid: str, value: bool) -> None:
    """Set one session's auto-kick override, under ``mutation_lock`` — the
    other half of the FIX 3 pair; see ``_write_global_autokick_locked``'s
    docstring for the race this closes. Raises ``settings.SettingsError``
    on a non-UUID ``sid`` or a non-bool ``value``, same as the underlying
    store."""
    with mutation_lock(sd):
        settings.SettingsStore(sd).write_session_autokick(sid, value)


_LOGIN_NEEDED = ("new session: {what} needs the dashboard login. Turn it on in "
                 "Settings (set a passphrase) and log in")


def _login_enabled_with_passphrase(auth_store: dashboard_auth.DashboardAuthStore) -> bool:
    """Is the dashboard login ENABLED: a passphrase is set AND login is on?

    The one answer to that question for features that need a logged-in
    user (a first prompt, cloning). True in exactly one of the store's
    states:

        fresh install / setup pending   -> False  (nothing decided yet)
        setup dismissed ("continue without login") -> False
        enabled, passphrase set         -> True
        disabled again                  -> False  (disable clears the passphrase)
        corrupt or unreadable store     -> False  (the gate is shut and
                                           nobody can log in at all)
        "enabled" flag with no passphrase, salt or signing secret behind it
                                        -> False  (a hand-edited file; the
                                           flag alone is not a login)

    This is about the STORE. Whether a particular request is logged in is
    ``web.handle_request``'s ``authenticated``, decided where that request's
    cookie is checked; the routes use that, and use this for what to offer
    and as a second check.

    Not ``_dashboard_login_on`` (`crr service status`), which answers "does
    a browser meet a login page?" and so counts a corrupt store as on.
    """
    # One reading for every login-only feature (typing into a session uses
    # it too): the store's own strict answer.
    return auth_store.passphrase_login_active()


def _cmd_web(args: argparse.Namespace) -> int:
    config = _load_config()
    try:
        boot = boot_identity.detect()
    except NotImplementedError as exc:
        print(f"crr web: {exc}", file=sys.stderr)
        return 2
    probe = process_probe.PsProcessProbe(config.get("interop_timeout_seconds"))
    controller = process_probe.PsProcessController(config.get("interop_timeout_seconds"))
    sd = state_dir.state_dir()
    store = JournalStore(sd)
    archive = ArchiveStore(sd)
    flags = FlagStore(sd)
    tmux_spawner = _real_tmux(config)
    # NOT resolved here: whether this host can open a tab is a live property,
    # not a startup fact. On WSL it hinges on the WSLInterop binfmt handler,
    # which can be missing at boot and repaired minutes later — a spawner
    # cached at startup would keep answering "no tab" for the life of the
    # service ([live bug, 2026-08-09]). Each tab-capable action re-asks.

    # --- dashboard login (spec 2026-08-26, corrupt-store handling revised
    # to fail closed) --------------------------------------------------------
    # `rate_limiter` is per-process, in-memory state — a service restart
    # resets it, same as `_reauth_active` above. `auth_enabled_fn` below
    # (`login_enabled() OR is_corrupt()`) is re-read from disk on every
    # request (see `make_web_handler` docstring): flipping login on/off from
    # the Settings or bootstrap modal, or a store going corrupt mid-run,
    # takes effect on the very next poll, with no service restart required.
    auth_store = dashboard_auth.DashboardAuthStore(sd)
    rate_limiter = dashboard_auth.LoginRateLimiter()

    def auth_check(cookie_value: str) -> bool:
        # Explicit corrupt check (fail-closed, spec 2026-08-26 revision):
        # `signing_secret()` already returns None on a corrupt store (its
        # `_read()` returns {} for corrupt same as absent), which alone
        # would make this return False — but that's an accident of a
        # method built for a different purpose. Checking `is_corrupt()`
        # directly documents the fail-closed intent and doesn't depend on
        # `signing_secret()` keeping that shape.
        if auth_store.is_corrupt():
            return False
        secret = auth_store.signing_secret()
        if secret is None:
            return False
        max_age_seconds = config.get("dashboard_session_hours") * 3600
        return dashboard_auth.validate_token(cookie_value, secret, max_age_seconds)

    def login_provider(passphrase: str) -> tuple[bool, str, dict[str, str]]:
        # Corrupt store (fail-closed, spec 2026-08-26 revision): checked
        # before the rate limiter and before verification. This is not a
        # guessed passphrase, so it must not consume a rate-limit slot
        # (`record_failure`) or pay the backoff delay — and the message
        # must name the real cause instead of the misleading "Incorrect
        # passphrase" (recovery is deliberately shell-only: repair/delete
        # the file on the host).
        if auth_store.is_corrupt():
            return False, (
                "Auth store is corrupted — repair or delete "
                "dashboard_auth.json on the server."
            ), {}
        # UNDECIDED or OPTED_OUT (spec 2026-08-26 revision): either no
        # passphrase has ever been set, or `disable()` cleared the old
        # hash/salt/secret along with it (security-hygiene fix) — either
        # way there is nothing to verify against. Checked before the rate
        # limiter for the same reason as the corrupt check above — this
        # isn't a guessed passphrase, so it must not consume a rate-limit
        # slot or pay the backoff delay, and "Incorrect passphrase" (what a
        # bare `verify()` failure would say — no hash ever compares equal)
        # would misname the real cause.
        if auth_store.signing_secret() is None:
            return False, "Login not configured", {}
        # Delay-then-verify, not delay-then-reject: the correct passphrase
        # must still succeed once the rate limit engages, or 5 wrong guesses
        # permanently lock the real owner out (only a service restart used
        # to clear `_failures`). The `time.sleep(delay)` IS the defense — a
        # brute-force client pays the growing delay on every attempt, right
        # or wrong. We don't promise a "try again in N seconds" wait that
        # doesn't actually gate anything (the previous message was false:
        # there's no timestamp, so nothing enforces N seconds later).
        delay = rate_limiter.check()
        if delay > 0:
            time.sleep(delay)
        if not auth_store.verify(passphrase):
            rate_limiter.record_failure()
            return False, "Incorrect passphrase", {}
        rate_limiter.reset()
        secret = auth_store.signing_secret()
        if secret is None:
            return False, "Login not configured", {}
        token = dashboard_auth.create_token(secret)
        max_age_seconds = config.get("dashboard_session_hours") * 3600
        cookie = (f"{dashboard_auth.COOKIE_NAME}={token}; "
                  f"HttpOnly; SameSite=Strict; Path=/; Max-Age={max_age_seconds}")
        return True, "", {"Set-Cookie": cookie}

    def logout_provider() -> dict[str, str]:
        cookie = (f"{dashboard_auth.COOKIE_NAME}=; "
                  f"HttpOnly; SameSite=Strict; Path=/; Max-Age=0")
        return {"Set-Cookie": cookie}

    def dashboard_auth_provider(data: dict) -> tuple[bool, str]:
        # PassphraseError (too short / mismatch / wrong current) is a
        # rejected but well-formed request — it comes back as (False,
        # message) so the JSON contract holds and the modal can show the
        # reason inline. A genuinely malformed op is the only case left to
        # raise: web.handle_request turns that into a plain-text 400,
        # which the fixed set of ops this UI sends should never trigger.
        op = data.get("op")
        # Corrupt store: defense in depth. The gate already makes this
        # endpoint unreachable while corrupt (auth_enabled_fn is True and
        # /api/dashboard-auth is not in the ENABLED branch's exempt set, so
        # an unauthenticated request never gets here — and auth_check can
        # never succeed against a corrupt store, so neither does an
        # authenticated one). This check documents that a corrupt store
        # must never be overwritable through this provider even if the gate
        # above it changes shape later.
        if auth_store.is_corrupt():
            return False, (
                "Auth store is corrupted — repair or delete "
                "dashboard_auth.json on the server."
            )
        # UNDECIDED (spec 2026-08-26 revision): the setup gate lets this
        # endpoint through unauthenticated ONLY for "enable"/"dismiss-
        # bootstrap" — web.py's gate is path-only, so the op restriction is
        # enforced here. Without this, "change"/"disable" would already
        # fail via verify() finding no hash (raises PassphraseError,
        # "current passphrase is incorrect") — this makes the rejection
        # explicit and independent of that incidental side effect.
        if op in ("change", "disable") and not auth_store.login_enabled():
            return False, "login is not enabled; nothing to " + op
        try:
            if op == "enable":
                auth_store.enable(data.get("passphrase", ""), data.get("confirm", ""))
                return True, "Login enabled"
            if op == "change":
                auth_store.change(data.get("current", ""), data.get("new", ""), data.get("confirm", ""))
                return True, "Passphrase changed"
            if op == "disable":
                auth_store.disable(data.get("current", ""))
                return True, "Login disabled"
        except dashboard_auth.PassphraseError as exc:
            return False, str(exc)
        if op == "dismiss-bootstrap":
            auth_store.dismiss_bootstrap()
            return True, "Bootstrap dismissed"
        raise ValueError(f"unknown op: {op}")

    def bootstrap_state_provider() -> dict:
        # Merged into /api/sessions for the Settings modal's login section
        # (renderLoginSection in page.html), which reads `login_enabled` to
        # decide between "Login is enabled" and "Set passphrase". The
        # blocking setup gate itself (setup_mode_fn) is what actually keeps
        # an unauthenticated visitor off the dashboard in UNDECIDED — this
        # payload only feeds the settings UI once inside.
        #
        # Corrupt store (fail-closed, spec 2026-08-26 revision): report
        # login_enabled=True, never False, so a corrupt store never
        # misreports as "not enabled" here. Moot in practice — the gate
        # (auth_enabled_fn) already blocks /api/sessions entirely while
        # corrupt — but keeps this payload's own contract honest.
        if auth_store.is_corrupt():
            return {
                "login_enabled": True,
                "bootstrap_dismissed": auth_store.bootstrap_dismissed(),
            }
        return {
            "login_enabled": auth_store.login_enabled(),
            "bootstrap_dismissed": auth_store.bootstrap_dismissed(),
        }

    # The port THIS process serves on (bound at the end of this function).
    # The tunnel controls below start, judge and advertise the tunnel against
    # it, not against `dashboard_port` in settings, which a unit that still
    # passes the old `--port` does not follow (#182).
    serving_port = args.port if args.port is not None else config.get("dashboard_port")

    def qr_svg_provider() -> str | None:
        # Lazy (real subprocess probes) — only runs when "Add a device"
        # is opened. Follows the ACTIVE tunnel provider (spec 2026-09-02).
        try:
            sel = _tunnel_selection(config, sd)
        except ValueError:
            return None
        provider = _tunnel_provider(config, sel, dashboard_port=serving_port)
        url = provider.advertise_url() if provider is not None else None
        return qr.to_svg(url) if url else None

    def machines_provider() -> dict:
        return _machines_payload(config, sd)

    extract = _tail_facts_extractor(config)

    # --- dashboard reauth (spec 2026-08-21) --------------------------------
    # State shared across the poll thread (`provider()`, called on every
    # /api/sessions GET) and the two reauth POST handlers below — all run on
    # separate `ThreadingHTTPServer` request threads. Every read/write here
    # that is not a single atomic Python statement is guarded by
    # `_reauth_lock`, so two concurrent pollers can't both observe the
    # expired -> valid transition and double-fire recovery (double-kick,
    # double-reopen).
    # Auth's second source, built once at server start (a `shutil.which`
    # + argv holder — nothing to re-resolve per poll). `_resolve_auth`
    # decides whether to actually spend the subprocess; see its docstring.
    auth_status_source = _auth_status_source(config)

    _REAUTH_SESSION = "crr-reauth"
    _reauth_lock = threading.Lock()
    _reauth_active = False
    _reauth_url: str | None = None
    # (#94) When the flow last saw activity: its start, or a submitted
    # code. None while no reauth is active. See `_reauth_abandoned`.
    _reauth_last_activity: float | None = None
    # (#94) The last flow was closed by the timeout. Served as
    # `auth_reauth_state` so a modal still showing that flow's link learns
    # it is gone; cleared by a new flow or a login that succeeds.
    _reauth_timed_out = False
    _prev_auth_state = "unknown"

    def reauth_provider() -> tuple[bool, str, bool]:
        """Non-blocking: spawn ``claude auth login`` in a detached tmux
        pane and return immediately.

        The OAuth URL is NOT returned here — it surfaces via
        ``auth_reauth_url`` on the next dashboard poll cycle (see
        ``_poll_reauth_url_once``, wired into ``provider()`` below), which
        matches the existing polling model instead of holding the HTTP
        socket open for however long ``claude auth login`` takes to print
        its URL.
        """
        nonlocal _reauth_active, _reauth_url, _reauth_last_activity, _reauth_timed_out
        with _reauth_lock:
            if _reauth_active and not _reauth_abandoned():
                return (False, "Reauth already in progress", False)
            # Start from nothing. This closes an abandoned flow that no poll
            # got to first (#94), and a crr-reauth pane left by an earlier
            # `crr web` that was restarted mid-reauth: that process's flag
            # died with it, its tmux session did not, and `tmux new-session`
            # refuses a duplicate name — so every later Reauth failed with
            # "is tmux installed?" until the session was killed by hand.
            _cleanup_reauth()
            _reauth_active = True
            _reauth_timed_out = False
            _reauth_last_activity = time.time()
        try:
            tmux_spawner.new_detached_session(
                _REAUTH_SESSION, str(Path.home()), ["claude", "auth", "login"],
            )
        except Exception:
            with _reauth_lock:
                _reauth_active = False
                _reauth_last_activity = None
            return (False, "Failed to start reauth — is tmux installed?", False)
        return (True, "Reauth started — URL will appear on next poll", False)

    def _reauth_abandoned() -> bool:
        """True when the active reauth has seen no activity for longer than
        ``reauth_timeout_seconds`` (#94). Call with ``_reauth_lock`` held.

        False when the timeout is off (0), and when the clock reads earlier
        than the last activity (it was stepped back): an age crr cannot
        measure is not an expiry.
        """
        timeout = config.get("reauth_timeout_seconds")
        if timeout <= 0 or _reauth_last_activity is None:
            return False
        return time.time() - _reauth_last_activity > timeout

    def _poll_reauth_url_once() -> str | None:
        """One non-blocking capture-pane attempt against the reauth pane.

        Called from ``provider()`` each poll while a URL has not yet been
        captured. ``RealTmux.capture_pane`` uses ``-J`` (join wrapped
        lines) — without it the ~200-char OAuth URL wraps at the pane's
        column width and this regex would capture a truncated, invalid
        URL.
        """
        output = tmux_spawner.capture_pane(_REAUTH_SESSION)
        if not output:
            return None
        m = re.search(r"visit:\s+(https://\S+)", output)
        return m.group(1) if m else None

    def reauth_code_provider(code: str) -> tuple[bool, str, bool]:
        """Non-blocking: send the login code into the reauth pane and
        return immediately.

        Success detection — the credentials file refreshing, which flips
        ``auth_state`` to ``"valid"`` and fires ``_post_reauth_recovery``
        — happens on a LATER ``provider()`` poll, never here.
        """
        nonlocal _reauth_last_activity
        with _reauth_lock:
            if not _reauth_active:
                if _reauth_timed_out:
                    return (False, "That sign-in timed out and was closed — "
                                   "press Reauth for a new link", False)
                return (False, "No reauth in progress", False)
            # Someone is working on it: the abandonment clock starts over,
            # so a code pasted late is not cut off mid-exchange (#94).
            _reauth_last_activity = time.time()
        tmux_spawner.send_keys(_REAUTH_SESSION, code)
        return (True, "Code submitted — watching for credential refresh", False)

    def _cleanup_reauth() -> None:
        """Idempotent: tear down the reauth pane and clear in-process
        state.

        Called with ``_reauth_lock`` held: by ``provider()``'s transition
        and timeout checks (below), and by ``reauth_provider`` before it
        starts a new flow. The kill fails when there is no such session,
        which is the usual case for that last caller.
        """
        nonlocal _reauth_active, _reauth_url, _reauth_last_activity
        try:
            tmux_spawner.kill_session(_REAUTH_SESSION)
        except Exception:
            pass
        _reauth_active = False
        _reauth_url = None
        _reauth_last_activity = None

    # Whether the Notification hook is installed: one small read of the
    # user's Claude Code settings, kept for `attention_hook_check_seconds`
    # so the page's poll does not re-read and re-parse that file every
    # couple of seconds. The waits themselves are read fresh on every poll.
    _hook_fact: list = [None, None]          # [monotonic time read, value]
    _hook_fact_lock = threading.Lock()

    def _hook_installed_cached() -> bool | None:
        ttl = config.get("attention_hook_check_seconds")
        with _hook_fact_lock:
            read_at, value = _hook_fact
            now_m = time.monotonic()
            if read_at is None or now_m - read_at >= ttl:
                value = _attention_hook_installed()
                _hook_fact[:] = [now_m, value]
            return value

    def provider() -> dict:
        nonlocal _prev_auth_state, _reauth_url, _reauth_timed_out
        now = _now()
        if _guessed_upgradable(store, now):
            with mutation_lock(sd):
                _verify_guessed_sids(store, now)
        settings_store = settings.SettingsStore(sd)
        entries = store.scan().entries
        # Re-read and re-classify every poll, like reachability above: a
        # value cached at server start would freeze the moment credentials
        # were last valid and never reflect a later expiry or reauth.
        resolved_auth = _resolve_auth(config, status_source=auth_status_source)
        auth_state_value = resolved_auth.state
        auth_expires_in_seconds = resolved_auth.expires_in_seconds
        auth_source_value = resolved_auth.source

        # At most one capture-pane attempt per poll while a reauth is
        # active and no URL has been captured yet.
        if _reauth_active and _reauth_url is None:
            url = _poll_reauth_url_once()
            if url:
                _reauth_url = url

        # The expired -> valid transition is what fires post-reauth
        # recovery — locked so two concurrent poll threads can't both see
        # it and double-fire (`_cleanup_reauth` clears `_reauth_active`
        # before the lock releases, so only the first thread through wins).
        recovery_needed = False
        with _reauth_lock:
            if (_reauth_active and _prev_auth_state == "expired"
                    and auth_state_value in ("valid", "expiring")):
                recovery_needed = True
                _cleanup_reauth()
                _reauth_timed_out = False
            elif _reauth_active and _reauth_abandoned():
                # (#94) Checked after the success transition on purpose: a
                # login that finished while nobody was polling is a login,
                # not an abandoned flow.
                print("crr web: reauth abandoned — no activity for more than "
                      f"{config.get('reauth_timeout_seconds')}s "
                      "(reauth_timeout_seconds); closed its tmux session, "
                      "a new reauth can be started from the dashboard",
                      file=sys.stderr)
                _cleanup_reauth()
                _reauth_timed_out = True
            _prev_auth_state = auth_state_value
            # Read together under the lock: a URL is only ever served beside
            # "active" (the contract refuses any other pairing).
            reauth_state_value = ("active" if _reauth_active
                                  else "timed_out" if _reauth_timed_out else "none")
            reauth_url_value = _reauth_url if _reauth_active else None
        if recovery_needed:
            _post_reauth_recovery(store, archive, boot, probe, controller, flags,
                                   config, sd, tmux_spawner)

        _owners = probe.claude_pids(
            [e["pid"] for e in entries if e.get("claude") is not None])
        _running = controller.running_sessions()
        # One scan of Claude Code's state files per poll, for both the
        # reachability badge and the version row.
        read_states = _read_once(lambda: session_state.read_all())
        payload = status.assemble_sessions(
            entries,
            boot,
            probe,
            tail_facts=extract,
            # Inside provider(), NOT hoisted beside `extract`: tmux liveness
            # is a live property re-asked each poll, not a startup fact.
            live_tmux_sessions=_live_tmux_sessions(config),
            attached_tmux_sessions=_attached_tmux_sessions(config),
            # Likewise re-asked each poll, and likewise ONE probe pair for
            # the whole page rather than one per card (see its docstring).
            reachability_by_sid=_reachability_by_sid(
                entries, probe, config, owners=_owners,
                read_session_state=read_states),
            claude_versions=_claude_versions(entries, _owners, read_states()),
            # (#160) As in `_cmd_status`: running is either source, stoppable
            # is what Take over can find.
            running_sids=set(_running.sids),
            stoppable_sids=set(_running.named),
            claude_owners=_owners,
            context_tight_fraction=config.get("context_tight_fraction"),
            context_compact_fraction=config.get("context_compact_fraction"),
            autokick_config_default=config.get("remote_control_autokick"),
            autokick_global_override=settings_store.effective_global_autokick(),
            autokick_degraded=settings_store.is_degraded(),
            autokick_session_overrides=settings_store.read_session_overrides(),
            auth_state=auth_state_value,
            auth_expires_in_seconds=auth_expires_in_seconds,
            auth_reauth_url=reauth_url_value,
            auth_source=auth_source_value,
            auth_reauth_state=reauth_state_value,
            keep_awake=_keep_awake_view(sd, config, entries, _owners),
            **_attention_inputs(sd, config, hook_installed=_hook_installed_cached()),
        )
        contracts.validate_sessions_payload(payload)
        return payload

    def action_provider(op: str, pid: int) -> tuple[bool, str, bool]:
        # Same classifier-gated ops the CLI uses — one implementation — and
        # under the same mutation lock, so a double-tapped button (two
        # handler threads) or a race with the revive timer can't interleave.
        with mutation_lock(sd):
            if op == "remove":
                res = ops.remove(store, archive, pid, _now())
            elif op == "reopen":
                spawner, tabs_expected, tab_reason = _tab_spawner_with_reason(config)
                res = ops.reopen(store, archive, tmux_spawner, controller, flags, boot, probe,
                                  pid, _now(), grace=config.get("close_grace_seconds"),
                                  remote_control=config.get("remote_control"),
                                  tab_spawner=spawner, tabs_expected=tabs_expected,
                                  tab_unavailable_reason=tab_reason,
                                  crr_bin=_resolve_service_bin(None),
                                  tab_health=tab_health.TabHealthStore(sd))
            elif op == "close":
                res = ops.close(store, controller, flags, boot, probe, pid,
                                 grace=config.get("close_grace_seconds"))
            elif op == "kick":
                res = ops.kick(store, controller, flags, boot, probe, pid,
                                grace=config.get("close_grace_seconds"))
            elif op in ("untrack", "detmux"):  # detmux: deprecated alias, same op
                spawner, _expected, tab_reason = _tab_spawner_with_reason(config)
                res = ops.detmux(store, archive, tmux_spawner, boot, probe, pid, _now(),
                                  tab_spawner=spawner, tab_unavailable_reason=tab_reason,
                                  tab_health=tab_health.TabHealthStore(sd))
            elif op == "untmux":
                spawner, _expected, tab_reason = _tab_spawner_with_reason(config)
                res = ops.untmux(store, archive, tmux_spawner, boot, probe, pid, _now(),
                                  tab_spawner=spawner, tab_unavailable_reason=tab_reason,
                                  tab_health=tab_health.TabHealthStore(sd))
            else:
                return False, f"unknown op {op}", False
        return res.ok, res.message, res.degraded

    def diagnostics_provider() -> dict:
        return gather_diagnostics(config)  # lazy: only on panel open, never on poll

    def untracked_provider(query: str = "", offset: int = 0, limit: int = 20) -> dict:
        # Lazy AND paged, mirroring discoverable_provider (they share one
        # modal, so they share the contract): filter/slice on the cheap
        # archive records, then read a transcript per row ONLY for the page.
        cap = config.get("last_prompt_display_cap")
        model_tail_lines = config.get("model_tail_lines")
        records = _recent_untracked_records(archive.scan().records, None)
        # Filter on the fields available without a transcript read.
        cheap = [
            {"session_id": r["entry"]["claude"]["session_id"],
             "cwd": r["entry"]["cwd"], "_record": r}
            for r in records
        ]
        page = discovery.filter_and_page(
            cheap, query=query, offset=offset, limit=limit,
            contract=contracts.UNTRACKED_CONTRACT_VERSION)
        page["rows"] = [
            _untracked_view(row["_record"], cap, model_tail_lines) for row in page["rows"]
        ]
        return page

    def host_crash_loop_provider(query: str = "", offset: int = 0, limit: int = 20) -> dict:
        # #147: the untracked panel's twin over a different reason — same
        # cheap-filter-then-read-one-page shape, same row view.
        cap = config.get("last_prompt_display_cap")
        model_tail_lines = config.get("model_tail_lines")
        cheap = [
            {"session_id": r["entry"]["claude"]["session_id"],
             "cwd": r["entry"]["cwd"], "_record": r}
            for r in _host_crash_loop_records(archive.scan().records)
        ]
        page = discovery.filter_and_page(
            cheap, query=query, offset=offset, limit=limit,
            contract=contracts.HOST_CRASH_LOOP_CONTRACT_VERSION)
        page["rows"] = [
            _untracked_view(row["_record"], cap, model_tail_lines) for row in page["rows"]
        ]
        return page

    def discoverable_provider(query: str = "", offset: int = 0, limit: int = 20) -> dict:
        # Lazy (T-C) AND paged: filter/slice the CHEAP candidate list first,
        # then read transcript content for ONLY the page being shown. Reading
        # every untracked transcript cost ~10s / 600KB on a machine with a few
        # thousand of them. Scan problems are dropped here (a web handler
        # can't print to stderr); `crr discover` is where they're surfaced.
        candidates, _journaled, _problems = _discoverable_candidates(store)
        # (#34) Collapse each worktree's fan-out to one row BEFORE paging, so a
        # worktree costs one slot on the page instead of dozens.
        candidates = discovery.collapse_worktree_candidates(candidates)
        page = discovery.filter_and_page(
            candidates, query=query, offset=offset, limit=limit,
            contract=contracts.DISCOVERABLE_CONTRACT_VERSION)
        page["rows"] = _enrich_discoverable(page["rows"], config)
        # One ps snapshot for the whole page: which of these conversations is
        # ALREADY running? Plain Adopt on a live one tracks a conversation crr
        # can't manage until it stops, and Reopen would start a second claude
        # on the same transcript — the row is tagged so the user takes over
        # instead. Degrades to no tags if the probe is inconclusive. (#160) A
        # plain `claude` is tagged too; Take over refuses that one and says
        # to exit it in its own terminal.
        live = controller.resume_session_ids()
        for row in page["rows"]:
            row["sid8"] = row["session_id"][:8]
            row["running"] = row["session_id"] in live
        return page

    def sid_action_provider(op: str, sid: str) -> tuple[bool, str, bool]:
        # Third element is `degraded`, matching action_provider so
        # web.handle_request builds ONE response shape for both. No sid-keyed
        # op opens a tab today, so it is always False here — but a second
        # shape would be a silent trap for the next op added.
        if op == "adopt":
            # _adopt takes its own mutation_lock scoped to just the
            # re-check + write (see its docstring) — the transcript reads
            # that resolve the cwd must NOT hold the lock the pid-keyed
            # action_provider and the revive timer also contend for.
            return (*_adopt(store, sd, sid), False)
        if op == "takeover":
            # _web_takeover uses max_wait=0.0 (non-blocking) and manages its
            # own mutation_lock for the kill, like _adopt — do NOT wrap it.
            return (*_web_takeover(store, sd, config, controller, flags, sid,
                                  boot_id=boot.current(),
                                  owns_process=_process_owner_check(config, boot, probe)), False)
        if op in ("autokick-on", "autokick-off"):
            # Pins ONE session's auto-kick opt-in/opt-out (spec 2026-08-07,
            # Slice 3). `_write_session_autokick_locked` holds `mutation_lock`
            # for the WHOLE read-modify-write (review fix-wave 2026-08-07,
            # FIX 3 — per-call atomicity is not enough against a concurrent
            # global-switch write; see that function's docstring). The value
            # is written even when the global switch currently resolves off:
            # per-session overrides must SURVIVE a global off/on cycle
            # (spec's truth table), so this is not gated on the current
            # global state — only the dashboard's disabled-toggle rendering
            # is.
            value = op == "autokick-on"
            try:
                _write_session_autokick_locked(sd, sid, value)
            except settings.SettingsError as exc:
                return False, str(exc), False
            return True, f"auto-kick {'enabled' if value else 'disabled'} for this session", False
        # Same mutation lock as action_provider — a sid-keyed op racing the
        # pid-keyed ops or the revive timer must not interleave.
        with mutation_lock(sd):
            if op == "retrack":
                res = ops.retrack(store, archive, sid, _now())
            elif op == "restore-host-crash-loop":
                res = ops.restore_host_crash_loop(store, archive, sid, _now())
            elif op in ("skip-permissions-on", "skip-permissions-off"):
                res = ops.set_skip_permissions(
                    store, sid, op == "skip-permissions-on", _now())
            else:
                return False, f"unknown op {op}", False
        return res.ok, res.message, res.degraded

    def exclusions_provider() -> dict:
        # Say WHERE the baseline came from, with the full path: on a machine
        # with no config.toml the "configured" entries are built-in defaults,
        # and labelling those "from config.toml" would be a lie.
        toml_path = sd / "config.toml"
        try:
            from_file = "discover_exclude_dirs" in cfg.load_toml_overrides(toml_path)
        except (cfg.ConfigError, ValueError, OSError):
            from_file = False
        return {
            "contract": contracts.EXCLUSIONS_CONTRACT_VERSION,
            "configured": list(config.get("discover_exclude_dirs")),
            "managed": exclusions.ExclusionStore(sd).read(),
            "config_path": str(toml_path),
            "config_from_file": from_file,
        }

    def exclusions_writer(dirs) -> dict:
        # ExclusionError is a ValueError, which handle_request turns into a
        # 400 carrying the message — bounds/type errors reach the user.
        managed = exclusions.ExclusionStore(sd).write(dirs)
        out = exclusions_provider()
        out["managed"] = managed
        return out

    def settings_provider() -> dict:
        return _settings_payload(sd, config)

    def settings_writer(value) -> dict:
        # write_global_autokick raises SettingsError (a ValueError) on
        # anything but a bool or None — handle_request turns that into a
        # 400 carrying the message, same contract as exclusions_writer.
        # `_write_global_autokick_locked` holds `mutation_lock` for the
        # WHOLE read-modify-write (review fix-wave 2026-08-07, FIX 3 — see
        # that function's docstring for the race this closes).
        _write_global_autokick_locked(sd, value)
        return settings_provider()

    def tunnel_settings_provider() -> dict:
        payload = _tunnel_payload(config, sd, serving_port)
        contracts.validate_tunnel_payload(payload)  # validate our own output
        return payload

    def tunnel_settings_writer(data: dict) -> dict:
        # SettingsStore.write_tunnel raises SettingsError (a ValueError) on a
        # bad provider string -> 400 with message, same as settings_writer.
        # Full-replace by design (slice-1 ledger): the page sends all three.
        with mutation_lock(sd):
            settings.SettingsStore(sd).write_tunnel(
                provider=data["provider"] or None,
                cloudflare_tunnel_name=data["cloudflare_tunnel_name"] or None,
                cloudflare_hostname=data["cloudflare_hostname"] or None,
            )
        return tunnel_settings_provider()

    def tunnel_action_provider(action: str) -> dict:
        # Explicit up/down from the dashboard's Settings modal — see
        # _tunnel_action's docstring for why a refusal is ok=False, never
        # an exception/4xx.
        return _tunnel_action(config, sd, action, serving_port)

    def dirs_provider(path: str, show_hidden: bool) -> dict:
        # Lazy (only while the folder picker is open): one directory read,
        # plus the journal and archive for the "recent folders" row.
        login_on = _login_enabled_with_passphrase(auth_store)
        return _new_session_dirs(
            config, store, archive, path, show_hidden, sd=sd,
            tmux_spawner=tmux_spawner, login_on=login_on,
            clone_state=_clone_state(config, login_on))

    def new_session_provider(cwd: str, prompt: str | None = None) -> tuple[bool, str, bool]:
        # `_start_new_session` takes its own mutation_lock, twice, and sleeps
        # between them — do NOT wrap it (the settle wait must not stall the
        # revive timer or another handler thread).
        # `prompt` arrives here only from a request the dashboard login
        # accepted (web.handle_request's `authenticated`); it is not logged.
        # Checked again against the store, so no path into this closure
        # can hand claude a prompt while there is no passphrase.
        if prompt is not None and not _login_enabled_with_passphrase(auth_store):
            return False, _LOGIN_NEEDED.format(what="a first prompt"), False
        res = _start_new_session(config, sd, cwd, boot=boot, tmux_spawner=tmux_spawner,
                                 prompt=prompt)
        return res.ok, res.message, res.degraded

    def mkdir_provider(parent: str, name: str) -> tuple[bool, str, str | None]:
        # The picker's "New folder": exactly one directory, inside a folder
        # that exists, never over anything (new_session.make_folder).
        res = new_session.make_folder(
            dir_browser.OsDirectoryBrowser(), dir_maker.OsDirectoryMaker(),
            parent=parent, name=name)
        return res.ok, res.message, res.path

    # One clone at a time. A clone holds a request open for up to
    # new_session_clone_timeout_seconds and fills the disk while it runs, so
    # a second one is refused at once, not queued behind the first.
    clone_slot = threading.Lock()

    def clone_provider(parent: str, url: str, name: str | None) -> tuple[bool, str, str | None]:
        # The picker's "Clone": `git clone` of an allowlisted remote address
        # into one new folder (crr.core.clone owns every rule; nothing here
        # touches the address). The route has already required a logged-in
        # request; the store is checked again so nothing can clone while
        # there is no passphrase.
        if not _login_enabled_with_passphrase(auth_store):
            return False, _LOGIN_NEEDED.format(what="cloning a repository"), None
        if not clone_slot.acquire(blocking=False):
            return False, "clone: another clone is still running; wait for it to finish", None
        try:
            res = clone_mod.clone(
                dir_browser.OsDirectoryBrowser(), git_clone.SubprocessGitCloner(),
                parent=parent, url=url, name=name,
                timeout_seconds=config.get("new_session_clone_timeout_seconds"),
                error_chars=config.get("new_session_clone_error_chars"))
        finally:
            clone_slot.release()
        return res.ok, res.message, res.path

    # One writer at a time: pin and unpin each read the list and write it
    # back. Only this process writes the file, so a thread lock is enough.
    pins_lock = threading.Lock()

    def pins_provider(op: str, path: str) -> tuple[bool, str, bool]:
        pin_store = pins.PinStore(sd)
        with pins_lock:
            if op == "pin":
                res = pins.pin(pin_store, dir_browser.OsDirectoryBrowser(), path,
                               cap=config.get("new_session_pin_cap"))
            else:
                res = pins.unpin(pin_store, path)
        return res.ok, res.message, False

    # Saved starts (crr.core.saved_starts). `authenticated` is
    # web.handle_request's fact about THIS request; it is believed only
    # while the store also says the login is enabled with a passphrase, so
    # no path into these closures can store a prompt, arm a schedule or read
    # a prompt back while there is none.
    def saved_starts_provider(authenticated: bool) -> dict:
        login = bool(authenticated) and _login_enabled_with_passphrase(auth_store)
        return _saved_starts_listing(config, sd, login=login)

    def saved_start_action_provider(op: str, fields: Mapping[str, str],
                                    authenticated: bool) -> tuple[bool, str, bool, bool]:
        # Takes mutation_lock itself (`run` twice, around the settle wait):
        # do NOT wrap it. Nothing here logs the fields.
        login = bool(authenticated) and _login_enabled_with_passphrase(auth_store)
        res = _saved_start_action(config, sd, op, fields, login=login, boot=boot,
                                  tmux_spawner=tmux_spawner)
        return res.ok, res.message, res.degraded, res.needs_login

    # `new_session = false` removes EVERY picker endpoint: with no provider
    # the listing is a 404 and each POST a 503, so the dashboard can neither
    # read directory names, nor start anything new, nor create a folder, nor
    # change the pins, nor clone, nor list, save or run a saved start.
    # `new_session_clone = false` removes the clone endpoint alone.
    new_session_on = config.get("new_session")

    # --- Terminal and Chat views (crr.core.pane, crr.core.chat) -------------
    # Lazy endpoints, never on the sessions poll. No mutation_lock: they read
    # the journal and tmux, and typing changes nothing crr stores.
    def _session_input_flags() -> dict:
        # Re-read per request, like auth_enabled_fn: enabling or disabling
        # the login takes effect on the very next call. `login_enabled` is
        # the strict reading (passphrase_login_active): undecided, opted
        # out and corrupt are all False.
        return {
            "input_enabled": config.get("session_input"),
            "login_enabled": _login_enabled_with_passphrase(auth_store),
            "input_max_chars": config.get("session_input_max_chars"),
        }

    def pane_provider(pid: int) -> dict:
        return pane.read(
            store, tmux_spawner, pid,
            scrollback_lines=config.get("session_pane_scrollback_lines"),
            max_chars=config.get("session_pane_max_chars"),
            **_session_input_flags(),
        )

    chat_source = transcript_source.RealChatSource()

    def chat_provider(pid: int, after: str | None, before: str | None) -> dict:
        # The transcript read is the journaled session id's file under
        # ~/.claude/projects (the same lookup as the last-prompt read);
        # `after` / `before` only ever pick an offset inside that file.
        return chat.page(
            store, chat_source, tmux_spawner, pid, after=after, before=before,
            limit=config.get("session_chat_page_messages"),
            message_cap=config.get("session_chat_message_max_chars"),
            tool_cap=config.get("session_chat_tool_summary_chars"),
            **_session_input_flags(),
        )

    # One input at a time, so a "text then Enter" from one request is never
    # interleaved with another request's keys. In-process only, and held
    # across the pause between the text and the key; it guards no file, so
    # it is not mutation_lock and never stalls the revive timer.
    _pane_input_lock = threading.Lock()

    def _session_input_log(line: str) -> None:
        # The service log (stderr -> journald / the launchd log). pane.send
        # builds the line: time, pid, sid8, the text's LENGTH or the key's
        # name. Never the text.
        print(f"crr web: {line}", file=sys.stderr, flush=True)

    def pane_input_provider(pid: int, text: str | None, key: str | None,
                            sid: str | None) -> tuple[bool, str]:
        # web.handle_request has already required an authenticated request
        # on a dashboard whose login is enabled. pane.send checks the login
        # store again (`login_enabled` below is re-read now), then the
        # config switch, the text, the key and the target, before it types.
        with _pane_input_lock:
            res = pane.send(
                store, tmux_spawner, pid, text=text, key=key, expect_sid=sid,
                key_delay_seconds=config.get("session_input_key_delay_seconds"),
                sleep=time.sleep, log=_session_input_log, now=_now(),
                **_session_input_flags(),
            )
        return res.ok, res.message

    def pane_choice_provider(pid: int, send: str, digest: str,
                             sid: str | None) -> tuple[bool, str]:
        # A prompt's numbered option, answered by its digit. Same gates as
        # pane_input_provider and the same lock (one input at a time).
        # pane.send_choice captures the pane again with the settings
        # pane_provider reads it with, and types only if the prompt on
        # screen is still the one the page showed.
        with _pane_input_lock:
            flags = _session_input_flags()
            res = pane.send_choice(
                store, tmux_spawner, pid, send=send, digest=digest, expect_sid=sid,
                input_enabled=flags["input_enabled"], login_enabled=flags["login_enabled"],
                scrollback_lines=config.get("session_pane_scrollback_lines"),
                max_chars=config.get("session_pane_max_chars"),
                log=_session_input_log, now=_now(),
            )
        return res.ok, res.message

    def changes_provider(pid: int) -> dict:
        # Read-only: a handful of `git` commands in the folder the journal
        # records for `pid` (crr.core.changes owns every word of them). No
        # lock: nothing crr stores is read-modified-written, and git is told
        # not to take the repository's own index lock.
        return _session_changes(config, store, pid)

    def _session_upload_log(line: str) -> None:
        # The service log, like session input: time, pid, sid8, the final
        # file name and the size. Never the content.
        print(f"crr web: {line}", file=sys.stderr, flush=True)

    def upload_provider(pid: int, name: str, data: bytes):
        # web.handle_request has already required an authenticated request
        # on a dashboard whose login is enabled, the octet-stream content
        # type and a body of the declared size within upload_max_bytes.
        # upload.save checks the login store again (re-read now), the switch
        # and the size, then takes the folder from the journal and cleans
        # the name. No lock: the file is created exclusively, so two uploads
        # of one name get two names.
        res = upload_mod.save(
            store, upload_saver.OsUploadSaver(), pid, name=name, data=data,
            max_bytes=config.get("upload_max_bytes"),
            upload_enabled=config.get("session_upload"),
            login_enabled=_login_enabled_with_passphrase(auth_store),
            log=_session_upload_log, now=_now(),
        )
        return res.ok, res.message, res.path, res.name, res.bytes

    # `session_view = false` removes the whole surface: with no provider the
    # reads are a 404 and the input a 503. Typing is not offered into a
    # session the dashboard may not show, and neither is its folder: the
    # what-changed view and uploads go with it. `session_changes = false`
    # and `session_upload = false` remove those two alone (404).
    session_view_on = config.get("session_view")
    session_changes_on = session_view_on and config.get("session_changes")
    session_upload_on = session_view_on and config.get("session_upload")

    def recall_provider(query: str, sid: str | None) -> dict:
        # Lazy GET (never the poll path): print-only transcript search, the
        # dashboard surface of `crr recall`. sid -> that one session; no sid ->
        # global (search_all bounds the newest-first whole-transcript sweep by
        # bytes and reports what it skipped). No lock: reads only.
        snippet_cap = config.get("recall_snippet_cap")
        match_cap = config.get("recall_match_cap")
        if sid is not None:
            matches = transcript_source.search_transcript(sid, query, cap=snippet_cap)
            for m in matches:
                m["session_id"] = sid
            return {"contract": contracts.RECALL_CONTRACT_VERSION,
                    "matches": transcript.rank_matches(matches, limit=match_cap),
                    "scanned": 1, "skipped": 0}
        out = transcript_source.search_all(
            query, snippet_cap=snippet_cap, match_cap=match_cap,
            byte_budget=config.get("recall_scan_byte_budget"),
            per_session_cap=config.get("recall_per_session_cap"),
            # Same exclusion list discovery uses: recall sweeps the same pool.
            exclude_dirs=exclusions.effective(
                config.get("discover_exclude_dirs"),
                exclusions.ExclusionStore(sd).read(),
            ),
        )
        # search_all returns the {matches, scanned, skipped} shape; stamp the
        # contract here so both arms of this provider emit the same payload.
        out["contract"] = contracts.RECALL_CONTRACT_VERSION
        return out

    # Host allowlist: loopback + this host's name + tailnet suffix + any
    # config.toml extras + the effective cloudflare hostname. Passed as a
    # callable, not a snapshot set (make_web_handler docstring): a Settings-
    # modal hostname change, or a tunnel override write, must take effect on
    # the very next poll with no service restart.
    handler = make_web_handler(
        provider, lambda: _web_allowed_hosts(config, sd), (".ts.net",),
        action_provider=action_provider,
        diagnostics_provider=diagnostics_provider,
        untracked_provider=untracked_provider,
        host_crash_loop_provider=host_crash_loop_provider,
        discoverable_provider=discoverable_provider,
        sid_action_provider=sid_action_provider,
        recall_provider=recall_provider,
        exclusions_provider=exclusions_provider,
        exclusions_writer=exclusions_writer,
        settings_provider=settings_provider,
        settings_writer=settings_writer,
        qr_svg_provider=qr_svg_provider,
        machines_provider=machines_provider,
        reauth_provider=reauth_provider,
        reauth_code_provider=reauth_code_provider,
        tunnel_provider_fn=tunnel_settings_provider,
        tunnel_writer=tunnel_settings_writer,
        tunnel_action_provider=tunnel_action_provider,
        dirs_provider=dirs_provider if new_session_on else None,
        new_session_provider=new_session_provider if new_session_on else None,
        pane_provider=pane_provider if session_view_on else None,
        pane_input_provider=pane_input_provider if session_view_on else None,
        pane_choice_provider=pane_choice_provider if session_view_on else None,
        chat_provider=chat_provider if session_view_on else None,
        changes_provider=changes_provider if session_changes_on else None,
        upload_provider=upload_provider if session_upload_on else None,
        mkdir_provider=mkdir_provider if new_session_on else None,
        pins_provider=pins_provider if new_session_on else None,
        clone_provider=(clone_provider
                        if new_session_on and config.get("new_session_clone") else None),
        saved_starts_provider=saved_starts_provider if new_session_on else None,
        saved_start_action_provider=(saved_start_action_provider
                                     if new_session_on else None),
        # Fail-closed on a corrupt store (spec 2026-08-26 revision): the
        # gate must activate even though `login_enabled()` itself stays
        # False on corrupt (see dashboard_auth.DashboardAuthStore._read).
        auth_enabled_fn=lambda: auth_store.login_enabled() or auth_store.is_corrupt(),
        auth_check=auth_check,
        # UNDECIDED (default-secure bootstrap, spec 2026-08-26 revision):
        # true only when the store is neither corrupt, nor enabled, nor
        # opted out — i.e. a fresh install, or one where the setup prompt
        # was never resolved. Re-read live on every request, same as
        # auth_enabled_fn above, so enabling or dismissing takes effect on
        # the very next poll with no service restart.
        setup_mode_fn=lambda: not (
            auth_store.is_corrupt()
            or auth_store.login_enabled()
            or auth_store.bootstrap_dismissed()
        ),
        login_provider=login_provider,
        logout_provider=logout_provider,
        dashboard_auth_provider=dashboard_auth_provider,
        bootstrap_state_fn=bootstrap_state_provider,
        poll_seconds=config.get("dashboard_poll_seconds"),
        version_check_seconds=config.get("version_check_seconds"),
        confirm_arm_seconds=config.get("confirm_arm_seconds"),
        notice_seconds=config.get("notice_seconds"),
        reload_delay_ms=config.get("reload_delay_ms"),
        flash_ms=config.get("flash_ms"),
        zombie_strikes=config.get("zombie_strikes"),
        filter_debounce_ms=config.get("filter_debounce_ms"),
        diag_error_display_cap=config.get("diag_error_display_cap"),
        reauth_success_display_ms=config.get("reauth_success_display_ms"),
        longpress_ms=config.get("longpress_ms"),
        longpress_move_px=config.get("longpress_move_px"),
        git_short=_git_short(),
        session_view_poll_seconds=config.get("session_view_poll_seconds"),
        session_view=session_view_on,
        session_view_requires_login=config.get("session_view_requires_login"),
        # What the page is told is what is actually on offer: off when the
        # whole surface is off.
        session_changes=session_changes_on,
        session_upload=session_upload_on,
        upload_max_bytes=config.get("upload_max_bytes"),
        upload_idle_timeout_seconds=config.get("upload_idle_timeout_seconds"),
        request_body_max_bytes=config.get("request_body_max_bytes"),
    )

    # Snapshot the page template NOW ([lesson: template/code skew]) — a lazy
    # first-request read would leave a window where a later checkout still
    # skews the served page against this process's loaded code.
    web.load_page()

    port = serving_port
    # Bind loopback ONLY; the tailnet (or a user proxy) is the auth boundary.
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    print(f"crr web: serving on http://127.0.0.1:{port}/ (loopback only)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def _cmd_systemd(args: argparse.Namespace) -> int:
    if args.install and args.uninstall:
        print("crr systemd: --install and --uninstall are mutually exclusive", file=sys.stderr)
        return 2
    config = _load_config()
    crr_bin = _resolve_service_bin(args.crr_bin)
    # WSL tab-spawning (Untrack/Un-tmux/Reopen) shells out to wt.exe/wsl.exe, which
    # live under Windows dirs a service's PATH never inherits ([lesson:
    # interop PATH]) — baked as extras here, not in systemd.py, so native
    # Linux never warns about a "missing" wt.exe.
    is_wsl = host.is_wsl()
    extras = ("wt.exe", "wsl.exe", "powershell.exe") if is_wsl else ()
    path, missing = systemd.resolve_service_path(crr_bin, extra_binaries=extras)
    # XDG_STATE_HOME baked so the service watches the SAME state dir the shims
    # write to (state_dir() is <XDG_STATE_HOME>/crr; bake its parent).
    state_home = str(state_dir.state_dir().parent)
    # Same reason as XDG_STATE_HOME: the service won't see this install-time
    # shell's WSL_DISTRO_NAME either, and the tab spawner needs it to target
    # the right distro instead of silently falling back to the default one.
    wsl_distro = os.environ.get("WSL_DISTRO_NAME", "") if is_wsl else ""
    interval = config.get("watchdog_interval_seconds")
    port = args.port if args.port is not None else config.get("dashboard_port")
    units = {
        systemd.SERVICE_NAME: systemd.revive_service_unit(crr_bin, path, state_home),
        systemd.TIMER_NAME: systemd.revive_timer_unit(interval),
        systemd.WEB_SERVICE_NAME: systemd.web_service_unit(
            crr_bin, path, state_home, port, wsl_distro,
            restart_seconds=config.get("web_restart_seconds"),
        ),
        systemd.AWAKE_SERVICE_NAME: systemd.awake_service_unit(
            crr_bin, path, state_home,
            restart_seconds=config.get("web_restart_seconds"),
        ),
    }

    # (#165) Which claude revivals run decides their version, and the shell's
    # own can be shadowed. Say it, so a stale one is visible.
    print(f"crr systemd: revivals will run {systemd.first_on_path('claude', path) or 'no claude'}",
          file=sys.stderr)
    # extras (wt.exe/wsl.exe) only degrade tab spawning, never revival —
    # reused verbatim, the revival wording below would overclaim for them.
    critical_missing = [m for m in missing if m not in extras]
    tab_missing = [m for m in missing if m in extras]
    if critical_missing:
        print(
            "crr systemd: WARNING — not found on PATH: "
            f"{', '.join(critical_missing)}; revived sessions will fail on exec until these resolve",
            file=sys.stderr,
        )
    if tab_missing:
        print(
            "crr systemd: WARNING — not found on PATH: "
            f"{', '.join(tab_missing)}; Untrack/Un-tmux/Reopen tab spawning will be unavailable "
            "until these resolve",
            file=sys.stderr,
        )
    # Resolving on PATH is not the same as being executable: DrvFs marks every
    # file under /mnt/c executable, so the check above passes while the kernel
    # refuses the exec ([live bug, 2026-08-09]). Warn on the real signal —
    # otherwise this command reports tab spawning healthy when it is not.
    elif is_wsl and not tab_spawn_windows.interop_registered():
        print(
            "crr systemd: WARNING — wt.exe/wsl.exe resolve but WSL interop is not registered "
            "(no enabled WSLInterop handler in /proc/sys/fs/binfmt_misc); Untrack/Un-tmux/Reopen "
            "tab spawning will be unavailable until it is. Re-register with: "
            "sudo sh -c 'echo \":WSLInterop:M::MZ::/init:FP\" > /proc/sys/fs/binfmt_misc/register'",
            file=sys.stderr,
        )

    if args.uninstall:
        ud = systemd.unit_dir(Path.home())
        ok = _run_commands(systemd.disable_commands(), "systemd")
        for name in (
            systemd.SERVICE_NAME, systemd.TIMER_NAME,
            systemd.WEB_SERVICE_NAME, systemd.AWAKE_SERVICE_NAME,
        ):
            (ud / name).unlink(missing_ok=True)
        if not ok:
            print("crr systemd: unit files removed, but disabling FAILED (see above)",
                  file=sys.stderr)
            return 1
        print(f"uninstalled watchdog + dashboard + keep-awake units from {ud}")
        return 0

    if args.install:
        ud = systemd.unit_dir(Path.home())
        systemd.write_units(ud, units)
        if not _run_commands(systemd.critical_enable_commands(), "systemd"):
            print(f"crr systemd: units written to {ud} but enabling FAILED (see above); "
                  "the watchdog/dashboard/keep-awake are NOT running", file=sys.stderr)
            return 1
        # linger is judged separately: on WSL2 `loginctl enable-linger`
        # reliably exits 1 (a benign dbus quirk) even though the services
        # run fine, since the user manager starts with the session anyway —
        # failing it here would over-claim total install failure the same
        # way the exit-code-honesty fix over-claimed success before it.
        linger_cmd = systemd.linger_command()
        try:
            linger_ok = subprocess.run(linger_cmd, check=False).returncode == 0
        except OSError:
            linger_ok = False
        if not linger_ok:
            print(
                "crr systemd: warning — could not enable linger (common on WSL2); "
                "services will stop at logout unless linger is enabled another way",
                file=sys.stderr,
            )
        print(f"installed watchdog + dashboard + keep-awake units to {ud} and enabled them")
        return 0

    # Default: print for inspection (no changes to the user manager).
    for name, text in units.items():
        print(f"# ---- {name} ----")
        print(text)
    print("# Install with:  crr systemd --install")
    print("# (writes the units above to ~/.config/systemd/user/ and runs:)")
    for cmd in systemd.enable_commands():
        print("#   " + " ".join(cmd))
    return 0


def _cmd_launchd(args: argparse.Namespace) -> int:
    if args.install and args.uninstall:
        print("crr launchd: --install and --uninstall are mutually exclusive", file=sys.stderr)
        return 2
    config = _load_config()
    crr_bin = _resolve_service_bin(args.crr_bin)
    path, missing = launchd.resolve_service_path(crr_bin)
    print(f"crr launchd: revivals will run {launchd.first_on_path('claude', path) or 'no claude'}",
          file=sys.stderr)
    # State dir is NOT baked: state_dir.resolve("Darwin", …) is env-independent,
    # so the agent resolves the same dir the shims write to via HOME alone.
    interval = config.get("watchdog_interval_seconds")
    port = args.port if args.port is not None else config.get("dashboard_port")
    agents = {
        launchd.REVIVE_PLIST: launchd.revive_agent_plist(crr_bin, path, interval),
        launchd.WEB_PLIST: launchd.web_agent_plist(crr_bin, path, port),
        launchd.AWAKE_PLIST: launchd.awake_agent_plist(crr_bin, path),
    }

    if missing:
        print(
            "crr launchd: WARNING — not found on PATH: "
            f"{', '.join(missing)}; revived sessions will fail on exec until these resolve",
            file=sys.stderr,
        )

    if args.uninstall:
        ad = launchd.agent_dir(Path.home())
        # Unload FIRST, then remove the plists — launchctl needs the plist
        # present on disk to unload it.
        ok = _run_commands(launchd.disable_commands(ad), "launchd")
        for name in (launchd.REVIVE_PLIST, launchd.WEB_PLIST, launchd.AWAKE_PLIST):
            (ad / name).unlink(missing_ok=True)
        if not ok:
            print("crr launchd: agent files removed, but unloading FAILED (see above)",
                  file=sys.stderr)
            return 1
        print(f"uninstalled watchdog + dashboard + keep-awake agents from {ad}")
        return 0

    if args.install:
        ad = launchd.agent_dir(Path.home())
        launchd.write_agents(ad, agents)
        if not _run_commands(launchd.enable_commands(ad), "launchd"):
            print(f"crr launchd: agents written to {ad} but loading FAILED (see above); "
                  "the watchdog/dashboard/keep-awake are NOT running", file=sys.stderr)
            return 1
        print(f"installed watchdog + dashboard + keep-awake agents to {ad} and loaded them")
        return 0

    # Default: print for inspection (no changes to the launchd user domain).
    ad = launchd.agent_dir(Path.home())
    for name, text in agents.items():
        print(f"# ---- {name} ----")
        print(text)
    print("# Install with:  crr launchd --install")
    print(f"# (writes the plists above to {ad}/ and runs:)")
    for cmd in launchd.enable_commands(ad):
        print("#   " + " ".join(cmd))
    return 0


# A STATED gap, not a silent one (final fix wave, 2026-08-13). `crr
# systemd` and `crr launchd` both install a keep-awake unit; this path
# installs the watchdog and dashboard only, so a user who follows the
# README's Windows/WSL row gets no hold at all — and `crr power --release`
# then shells to `systemctl` for a unit nobody wrote.
#
# The judgment call, made deliberately: an awake task WOULD mirror
# `create_web_task_command` structurally (`/SC ONLOGON` already runs a
# long-lived `crr web` the same way). What does not mirror is the
# RELEASE. Whether `schtasks /End` on a `wsl.exe -e crr awake` task
# actually reaps the loop INSIDE the distro is unverifiable from a Linux
# checkout, and this module's own docstring already concedes "UNVERIFIED
# from Linux CI". Shipping an installer whose stop button might leave the
# hold running is the "succeeds loudly, protects nothing" defect wearing
# an installer's clothes. An honest stated gap beats a half-working
# installer, so the gap is stated everywhere this command speaks.
#
# It is printed on the SAME STREAM as the line it qualifies (#80): stdout
# after a listing or a success, stderr after a failure or a refusal. On
# stdout it was lost to anyone reading stderr alone (a redirect, a CI log
# that splits the streams), who saw a failed install and nothing saying
# keep-awake was never part of it.
_SCHTASKS_NO_AWAKE = (
    "# NOTE: no keep-awake task is installed by this path — `crr awake` "
    "(the loop\n"
    "#       that holds the machine awake while a session is live, and "
    "the loop\n"
    "#       `crr power --release` stops) is NOT among the tasks above.\n"
    "#       Run `crr awake` yourself on this host, or install the systemd\n"
    "#       unit inside WSL with `crr systemd --install` (which does "
    "include it).\n"
    "#       `crr power` will report the hold either way."
)


def _cmd_schtasks(args: argparse.Namespace) -> int:
    if args.install and args.uninstall:
        print("crr schtasks: --install and --uninstall are mutually exclusive", file=sys.stderr)
        return 2
    config = _load_config()
    crr_bin = _resolve_service_bin(args.crr_bin)
    distro = os.environ.get("WSL_DISTRO_NAME")
    interval = config.get("watchdog_interval_seconds")
    port = args.port if args.port is not None else config.get("dashboard_port")
    cmds = [
        scheduled_task.create_revive_task_command(crr_bin, interval, distro),
        scheduled_task.create_web_task_command(crr_bin, port, distro),
    ]
    sd = state_dir.state_dir()
    path_record = sd / revive_path.TASK_FILENAME

    if args.uninstall:
        if shutil.which("schtasks.exe") is None:
            print("crr schtasks: schtasks.exe not found — not a Windows/WSL host; "
                  "nothing was removed", file=sys.stderr)
            print(_SCHTASKS_NO_AWAKE, file=sys.stderr)
            return 2
        removed = _run_commands(scheduled_task.delete_task_commands(), "schtasks")
        # The recorded revival PATH (#191) goes whether or not the deletes
        # worked, as `crr systemd --uninstall` removes its unit files either
        # way: left behind it would keep steering revivals for an install
        # the owner asked to be rid of. Tasks that survived a failed delete
        # then revive as a pre-#191 install does.
        forgot = True
        try:
            scheduled_task.forget_revive_path(sd)
        except OSError as exc:
            forgot = False
            print(f"crr schtasks: could not remove {path_record}: {exc}", file=sys.stderr)
        if not removed or not forgot:
            if not removed:
                print("crr schtasks: task removal FAILED (see above)", file=sys.stderr)
            # The note prints on the FAILURE path too. A half-removed
            # install is exactly when a user needs to know which pieces
            # this command was ever responsible for -- and the keep-awake
            # loop was never one of them, so they must not go hunting for
            # a task to remove that does not exist.
            print(_SCHTASKS_NO_AWAKE, file=sys.stderr)
            return 1
        print("removed watchdog + dashboard Scheduled Tasks")
        print(_SCHTASKS_NO_AWAKE)
        return 0

    # (#191) The task starts from wsl.exe's own PATH, so the PATH revived
    # sessions should run with is resolved here, in the owner's shell, as
    # `crr systemd --install` resolves the unit's. Only the usable dirs are
    # recorded, so those are what is shown.
    resolved_path, missing = systemd.resolve_service_path(crr_bin)
    baked = revive_path.PATH_SEP.join(revive_path.dirs_from_path_env(resolved_path))
    path_lines = [
        f"  PATH:   {baked}",
        f"  claude: {systemd.first_on_path('claude', baked) or 'none on it'}",
    ]
    if missing:
        path_lines.append(
            f"  WARNING — not found on PATH: {', '.join(missing)}; "
            "revived sessions will fail on exec until these resolve")

    if args.install:
        if shutil.which("schtasks.exe") is None:
            print("crr schtasks: schtasks.exe not found — not a Windows/WSL host; "
                  "nothing was created", file=sys.stderr)
            print(_SCHTASKS_NO_AWAKE, file=sys.stderr)
            return 2
        if not _run_commands(cmds, "schtasks"):
            print("crr schtasks: task creation FAILED (see above)", file=sys.stderr)
            # Same on the install side, and this is the path that matters
            # most: a PARTIAL install is the state in which a user is most
            # likely to assume the missing piece is the keep-awake one and
            # retry, rather than learning it was never offered here.
            print(_SCHTASKS_NO_AWAKE, file=sys.stderr)
            return 1
        # (#46) The version stamp, in each task's Description. A separate
        # step after the create: `schtasks /Create` cannot set one. A task
        # it could not stamp is still the working task just created, so
        # this is said and does not fail the install (as with linger in
        # `crr systemd --install`).
        stamp_text = artifact_stamp.current().text()
        stamped = _run_commands(scheduled_task.stamp_task_commands(stamp_text), "schtasks")
        if not stamped:
            print("crr schtasks: the tasks were created and work, but their version "
                  "stamp could not be written (see above); crr doctor will show "
                  "them as unstamped", file=sys.stderr)
        try:
            recorded = scheduled_task.record_revive_path(sd, baked, _now())
            problem = "" if recorded else "no usable directory to record"
        except OSError as exc:
            recorded, problem = False, str(exc)
        if not recorded:
            # Stated as the half that failed: the tasks exist and revive as
            # a pre-#191 install does, which is not what was asked for.
            print("crr schtasks: created watchdog + dashboard Scheduled Tasks, but "
                  "could not record the PATH for revived sessions in "
                  f"{path_record}: {problem}", file=sys.stderr)
            print("crr schtasks: until it is recorded the watchdog revives with "
                  "wsl.exe's own PATH; fix the cause and run crr schtasks --install "
                  "again", file=sys.stderr)
            print(_SCHTASKS_NO_AWAKE, file=sys.stderr)
            return 1
        print("created watchdog + dashboard Scheduled Tasks")
        if stamped:
            print(f"each task's Description says: {stamp_text}")
        print(f"revived sessions will run with this PATH (recorded in {path_record}):")
        for line in path_lines:
            print(line)
        print(_SCHTASKS_NO_AWAKE)
        return 0

    # Default: print the schtasks commands for inspection (no changes made).
    for cmd in cmds:
        print(" ".join(_quote(part) for part in cmd))
    print("# Install with:  crr schtasks --install   (WSL host; runs the above)")
    print("# Remove with:")
    for cmd in scheduled_task.delete_task_commands():
        print("#   " + " ".join(_quote(part) for part in cmd))
    print("# --install also sets each task's Description to: "
          + artifact_stamp.current().text())
    print("# --install also records the PATH revived sessions run with (the task")
    print(f"# itself starts from wsl.exe's own PATH), in {path_record}:")
    for line in path_lines:
        print("# " + line)
    print("#   recorded now: "
          + (scheduled_task.installed_revive_path(sd)
             or "nothing (revivals run with the PATH of whatever starts them)"))
    print(_SCHTASKS_NO_AWAKE)
    return 0


def _quote(part: str) -> str:
    """Quote a schtasks argv part for display when it contains spaces."""
    return f'"{part}"' if " " in part else part


def _run_commands(cmds: list[list[str]], label: str,
                  shown: Sequence[str] | None = None) -> bool:
    """Run each argv; surface every failure on stderr. True iff all exited 0.

    [lesson] a swallowed exit code turned hard failures into green
    checkmarks — install/uninstall must report what actually happened.

    ``shown``, when given, is how each command is named in those messages:
    `crr wsl-repair --install`'s argv carries a 19 KB script.
    """
    ok = True
    for i, cmd in enumerate(cmds):
        shown_cmd = shown[i] if shown is not None else " ".join(cmd)
        try:
            result = subprocess.run(cmd, check=False)
        except OSError as exc:
            print(f"crr {label}: {shown_cmd} failed to run: {exc}", file=sys.stderr)
            ok = False
            continue
        if result.returncode != 0:
            print(f"crr {label}: {shown_cmd} exited {result.returncode}", file=sys.stderr)
            ok = False
    return ok


# Injected seam (like _run_commands): the ONLY place crr replaces its own
# process. Tests monkeypatch cli._exec to a recorder — an un-patched exec here
# would replace the pytest process.
_exec = os.execvp


def _win_label(cwd: str) -> str:
    """A legible tmux window name for a conversation: its cwd basename."""
    return os.path.basename(cwd.rstrip("/")) or cwd


def _terminal_reopen(sessions: list[tuple[str, str]], config: cfg.Config, sd) -> None:
    """Reopen the given (tmux_session, label) conversations into THIS terminal
    on a headless host: link them into the current tmux session, or build and
    attach the aggregate. May replace this process via `exec tmux attach`.

    Runs the plan's tmux commands under the mutation lock, then RELEASES the
    lock before exec — an exec inherits open fds, so execing while holding the
    lock fd would keep the journal mutation lock held for the whole attach.
    """
    has_tty = sys.stdin.isatty() and sys.stdout.isatty()
    in_tmux = bool(os.environ.get("TMUX"))
    tmux_spawner = _real_tmux(config)
    current = tmux_spawner.current_session_name() if in_tmux else None
    live = tmux_spawner.list_sessions() or set()  # None -> set(): aggregate-exists check
    plan = terminal_reopen.plan_terminal_reopen(
        sessions, in_tmux=in_tmux, has_tty=has_tty, current_session=current,
        aggregate_exists=(terminal_reopen.AGGREGATE_NAME in live),
    )
    if plan.commands:
        with mutation_lock(sd):
            _run_commands([list(c) for c in plan.commands], "reopen")
    if plan.message:
        print(plan.message)
    if plan.exec_argv:
        _exec(plan.exec_argv[0], list(plan.exec_argv))  # replaces this process


def _rescue_prompt_yes(config: cfg.Config, n: int) -> bool:
    """Print the restore [Y/n] prompt and read the answer. True = open them.
    Empty line (Enter) -> True; 'n', any other input, timeout, EOF, Ctrl-C ->
    False. Shared by the GUI and headless branches of _rescue_check."""
    print(f"crr: {n} conversation(s) restored after the last reboot. "
          "Open them in terminal tabs? [Y/n] ", end="", flush=True)
    timeout = config.get("rescue_prompt_timeout_seconds")
    try:
        ready, _, _ = select.select([sys.stdin], [], [], timeout)
        line = sys.stdin.readline() if ready else ""
    except KeyboardInterrupt:
        print()
        return False
    if not line:
        print()
    answer = line.strip().lower() if line else None
    return answer in ("", "y")


# ---------------------------------------------------------------------------
# `crr reachable-at-boot` (spec 2026-08-14, Task 7): report by default,
# --install/--uninstall the per-platform boot mechanism. The pure verdict
# lives in crr.core.boot_survival; the facts it judges come from
# boot_windows/boot_linux/boot_macos. This section is wiring only.
# ---------------------------------------------------------------------------


def _boot_facts(system: str, wsl: bool, config: cfg.Config) -> boot_windows.BootFacts:
    """The BootFacts for this host. WSL is checked FIRST and deliberately —
    same reasoning as ``_power_holder``/``_harden_supported``:
    ``platform.system()`` reports "Linux" inside WSL, but the facts this
    feature needs (Windows boot time, lock-screen/autologin state) live on
    the Windows host, not the Linux userland.
    """
    if wsl:
        return boot_windows.read_facts()
    if system == "Linux":
        user = os.environ.get("USER") or os.environ.get("LOGNAME") or ""
        return boot_linux.read_facts(user)
    if system == "Darwin":
        # boot_macos.py states plainly it is UNVERIFIED (#43 — no macOS
        # hardware). Reporting an honest all-None here, rather than
        # inventing a read, is the floor the null-results rule requires:
        # `interpret_boot` renders this as "unknown", never a guessed
        # headless/login_only.
        return boot_windows.BootFacts(None, None, None, None, None)
    raise NotImplementedError(f"no reachable-at-boot facts for {system!r} yet")


def _print_bool_fact(label: str, value: bool | None) -> None:
    """Print one WSL-only boot fact, tri-state. Exists so the report names
    the locked/autologin facts honestly — "reachable" must never be
    confused with "an unlocked desktop" (spec 2026-08-14, Task 7)."""
    shown = "unknown" if value is None else ("yes" if value else "no")
    print(f"  {label}: {shown}")


def _reachable_at_boot_report(system: str, wsl: bool, config: cfg.Config) -> int:
    try:
        facts = _boot_facts(system, wsl, config)
    except NotImplementedError as exc:
        print(f"crr reachable-at-boot: {exc}", file=sys.stderr)
        return 2
    verdict = boot_survival.interpret_boot(
        facts.machine_boot, facts.surface_boot, facts.first_login,
        config.get("boot_headless_window_seconds"),
    )
    print(f"reachable-at-boot: {verdict.status} — {verdict.detail}")
    if wsl:
        # An honest "reachable != unlocked desktop": these say nothing
        # about whether the verdict above is good news for a REMOTE
        # operator specifically, only what was actually read.
        _print_bool_fact("desktop locked", facts.locked)
        _print_bool_fact("autologin enabled", facts.autologin)
    try:
        sel = _tunnel_selection(config, state_dir.state_dir())
        # Health is judged against the port the dashboard really answers on (#182).
        provider = _tunnel_provider(
            config, sel,
            dashboard_port=_resolved_dashboard_port(config, "crr reachable-at-boot"))
    except ValueError as exc:
        print(f"tunnel: misconfigured — {exc}")
    else:
        if provider is None:
            print("tunnel: none")
        else:
            h = provider.health()
            print(f"tunnel: {provider.name()} — {h.state} ({h.detail})")
    return 0


def _windows_unc_path(distro: str, posix_path: Path) -> str:
    """A Windows-visible path for a file inside THIS WSL distro's
    filesystem, via the ``\\\\wsl.localhost\\<distro>\\...`` UNC form
    (``host.py``'s ``_UNC_ROOTS``, inverted) — so the elevated
    ``powershell.exe`` that runs the generated install script (spawned on
    the WINDOWS side) can ``-File`` a script this Linux-side code just
    wrote, with no interop round trip (no ``wslpath`` call) needed to find
    out where.

    NEEDS REAL-HOST VERIFICATION: an ELEVATED (admin) Windows process is a
    different logon session than the one the ``\\wsl.localhost`` network
    provider is normally mounted under, and there are reports of elevated
    processes failing to resolve that UNC root even though the same path
    works fine unelevated. This whole ``--install`` path is exercised only
    with ``_run_commands`` mocked (deliberately — the harness forbids a
    real elevated run here), so whether ``-File`` on this UNC path actually
    works under ``-Verb RunAs`` is UNVERIFIED. If a later task can test on
    real Windows/WSL hardware, confirm this before relying on it.
    """
    rel = str(posix_path).lstrip("/").replace("/", "\\")
    return f"\\\\wsl.localhost\\{distro}\\{rel}"


def _elevated_powershell(argument: str) -> list[str]:
    """One argv: an unelevated ``powershell.exe`` that re-launches a CHILD
    ``powershell.exe <argument>`` elevated via ``Start-Process -Verb
    RunAs``, so Windows shows a UAC prompt. Mirrors
    ``harden_windows._elevated_reg_add``'s Start-Process/-PassThru/
    exit-code-forwarding wrapper VERBATIM — see that function's docstring
    for the two fix rounds this shape survived (a declined UAC prompt or a
    ``Start-Process`` failure must not silently exit 0).
    """
    escaped = argument.replace("'", "''")
    script = (
        "$ErrorActionPreference = 'Stop'; "
        f"$p = Start-Process powershell -ArgumentList '{escaped}' -Verb RunAs "
        "-Wait -PassThru; "
        "if (-not $p) { exit 1 }; "
        "exit $p.ExitCode"
    )
    return ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script]


def _wsl_distro_and_user() -> tuple[str, str]:
    """The distro/user pair ``boot_windows.install_script`` needs: this
    distro's currently REGISTERED name (``host.distro_name`` — survives a
    rename better than the baked ``WSL_DISTRO_NAME`` env var, #54) and the
    Linux user crr should boot the task as (``whoami``, not ``$USER`` — a
    service/cron context can lack the shell env ``$USER`` depends on).
    """
    distro = host.distro_name(os.environ) or os.environ.get("WSL_DISTRO_NAME", "")
    try:
        user = run_capture(["whoami"], 5).strip()
    except Exception:
        user = os.environ.get("USER", "") or os.environ.get("LOGNAME", "")
    return distro, user


def _current_tailnet_account(timeout: float) -> str | None:
    """Which Tailscale account is active on the Windows host right now, via
    ``tailscale.exe status --json``'s ``CurrentTailnet.Name`` — consulted
    ONLY when ``boot_preferred_tailnet`` is unset in config.
    ``status`` never mutates anything; this exists to satisfy
    ``boot_preferred_tailnet``'s own doc comment ("empty means whatever is
    active at install time — crr never silently picks a tailnet"), by
    reading what is already selected rather than guessing.
    """
    if shutil.which("tailscale.exe") is None:
        return None
    try:
        text = run_capture(["tailscale.exe", "status", "--json"], timeout)
        data = json.loads(text)
    except Exception:
        return None
    tailnet = data.get("CurrentTailnet")
    if not isinstance(tailnet, dict):
        return None
    name = tailnet.get("Name")
    return name if isinstance(name, str) and name else None



# Where the elevated install script writes the tailnet-reselect helper it
# generates (Windows side); a fixed, well-known path, not a temp one — the
# Scheduled Task it registers re-invokes this same file on every boot.
_TAILNET_SCRIPT_WINDOWS_PATH = r"C:\ProgramData\crr\tailnet-select.ps1"
# The holder task's hold-aware launcher (#138); its hold flag
# (boot_windows.HOLD_FILE_NAME) is written next to it by `crr holder`.
_HOLDER_SCRIPT_WINDOWS_PATH = r"C:\ProgramData\crr\wsl-holder.ps1"


_INSTALL_SCRIPT_NAME = "crr-reachable-at-boot-install.ps1"
_INSTALL_LOG_NAME = "crr-reachable-at-boot-install.log"


def _windows_temp_dir() -> tuple[Path, str] | None:
    """The Windows user's %TEMP% as (WSL path, Windows path), resolved at
    call time; None if interop can't answer (caller falls back to UNC)."""
    try:
        win = subprocess.run(["cmd.exe", "/c", "echo %TEMP%"], capture_output=True,
                             text=True, timeout=10, check=True).stdout.strip()
        posix = subprocess.run(["wslpath", "-u", win], capture_output=True,
                               text=True, timeout=10, check=True).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    if not win or "%" in win or not posix or not Path(posix).is_dir():
        return None
    return Path(posix), win


def _reachable_at_boot_install_wsl(config: cfg.Config) -> int:
    distro, user = _wsl_distro_and_user()
    if not distro or not user:
        print(
            "crr reachable-at-boot --install: could not determine the WSL "
            "distro/user to register the boot task for", file=sys.stderr)
        return 2
    tailnet = config.get("boot_preferred_tailnet") or _current_tailnet_account(
        config.get("interop_timeout_seconds"))
    script_text = boot_windows.install_script(
        distro, user, tailnet, _TAILNET_SCRIPT_WINDOWS_PATH,
        holder_rearm_minutes=config.get("boot_holder_rearm_minutes"),
        holder_script_path=_HOLDER_SCRIPT_WINDOWS_PATH)
    # Staged on the Windows side when possible (#142): the elevated
    # process's access to the \\wsl.localhost share is unverified, and a
    # network-path script is exactly what RemoteSigned refuses.
    staged = _windows_temp_dir()
    if staged is not None:
        posix_dir, win_dir = staged
        tmp = posix_dir / _INSTALL_SCRIPT_NAME
        win_script = f"{win_dir}\\{_INSTALL_SCRIPT_NAME}"
        log_posix = posix_dir / _INSTALL_LOG_NAME
        win_log = f"{win_dir}\\{_INSTALL_LOG_NAME}"
    else:
        tmp = Path(tempfile.gettempdir()) / _INSTALL_SCRIPT_NAME
        win_script = _windows_unc_path(distro, tmp)
        log_posix = Path(tempfile.gettempdir()) / _INSTALL_LOG_NAME
        win_log = _windows_unc_path(distro, log_posix)
    log_posix.unlink(missing_ok=True)  # never report an earlier run's error
    tmp.write_text(boot_windows.logged_script(script_text, win_log), encoding="utf-8")
    tasks = boot_windows.WSL_BOOT_TASK + (
        f", {boot_windows.TAILNET_TASK}" if tailnet else "")
    print(
        f"crr reachable-at-boot --install will register {tasks} — a "
        "Windows Scheduled Task that starts this WSL distro at boot, "
        "before any login. Windows will show a UAC prompt.\n"
        "It will also install the user-manager fallback unit "
        f"({systemd.USER_MANAGER_FALLBACK_UNIT}, via wsl.exe -u root): "
        "logind silently skipped linger at the 2026-09-05 boot and the "
        "dashboard/watchdog stayed down for three days."
    )
    try:
        answer = input("Install? [y/N]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print("\ncrr reachable-at-boot --install: aborted — nothing was "
              "registered.", file=sys.stderr)
        return 3
    if answer not in ("y", "yes"):
        print("crr reachable-at-boot --install: aborted — nothing was "
              "registered.", file=sys.stderr)
        return 3
    # Bypass is process-scoped: it lets this one unsigned, crr-generated
    # script run under RemoteSigned and changes no machine policy (#142).
    cmds = [_elevated_powershell(
        f'-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "{win_script}"')]
    if not _run_commands(cmds, "reachable-at-boot"):
        try:
            detail = log_posix.read_text(encoding="utf-8-sig").strip()
        except OSError:
            detail = ""
        print("crr reachable-at-boot --install: the elevated registration "
              "FAILED" + (f":\n{detail}" if detail else " (see above; if the "
              "UAC prompt was declined, nothing was registered)"),
              file=sys.stderr)
        return 1
    # Fallback unit rides the same consent. A root-interop failure degrades
    # to the exact manual command rather than failing the whole install —
    # the scheduled task above already landed.
    fb_argv = systemd.user_manager_fallback_install_argv(os.getuid())
    if _run_commands([fb_argv], "reachable-at-boot"):
        print(f"installed user-manager fallback ({systemd.USER_MANAGER_FALLBACK_UNIT})")
    else:
        print(
            "crr reachable-at-boot --install: user-manager fallback install "
            "FAILED — run it manually:\n  " + " ".join(fb_argv),
            file=sys.stderr,
        )
    print(f"registered {tasks} — run `crr reachable-at-boot` after the next "
          "reboot to confirm it actually fired")
    return 0


def _reachable_at_boot_uninstall_wsl(config: cfg.Config) -> int:
    inner = (
        f"Unregister-ScheduledTask -TaskName {boot_windows.WSL_BOOT_TASK},"
        f"{boot_windows.TAILNET_TASK} -Confirm:$false -ErrorAction "
        "SilentlyContinue"
    )
    cmds = [
        _elevated_powershell(f'-NoProfile -NonInteractive -Command "{inner}"'),
        systemd.user_manager_fallback_uninstall_argv(),
    ]
    if not _run_commands(cmds, "reachable-at-boot"):
        print("crr reachable-at-boot --uninstall: the elevated removal "
              "FAILED (see above)", file=sys.stderr)
        return 1
    print(f"removed {boot_windows.WSL_BOOT_TASK}, {boot_windows.TAILNET_TASK}, "
          f"and {systemd.USER_MANAGER_FALLBACK_UNIT} (if they existed)")
    return 0


def _reachable_at_boot_install_linux(config: cfg.Config) -> int:
    if not _run_commands([systemd.linger_command()], "reachable-at-boot"):
        print("crr reachable-at-boot --install: enabling linger FAILED "
              "(see above)", file=sys.stderr)
        return 1
    print("linger enabled — the systemd user units (crr-web.service and "
          "the rest) will run at boot without a login")
    return 0


def _reachable_at_boot_uninstall_linux(config: cfg.Config) -> int:
    print(
        "crr reachable-at-boot --uninstall: leaving linger enabled on this "
        "account — other systemd user services may depend on it; disable "
        "manually with `loginctl disable-linger` if you want it gone")
    return 0


def _macos_daemon_plist_path() -> str:
    return f"/Library/LaunchDaemons/{boot_macos.DAEMON_LABEL}.plist"


def _refuse_macos_filevault() -> int:
    print(
        "crr reachable-at-boot --install: refusing — FileVault is "
        "enabled, which blocks ALL execution until the disk is "
        "unlocked at the pre-boot screen; a boot daemon cannot survive "
        "a reboot headless on this machine while FileVault stays on",
        file=sys.stderr,
    )
    return 2


def _reachable_at_boot_install_macos(config: cfg.Config) -> int:
    if boot_macos.filevault_enabled() is True:
        return _refuse_macos_filevault()
    crr_bin = _resolve_service_bin(None)
    port = config.get("dashboard_port")
    plist_text = boot_macos.web_daemon_plist(crr_bin, os.environ.get("PATH", ""), port)
    print(
        f"crr reachable-at-boot --install will install a root LaunchDaemon "
        f"({boot_macos.DAEMON_LABEL}) that runs `crr web` at boot, before "
        "login. macOS will prompt for your password. UNVERIFIED — no macOS "
        "hardware to test this path on (#43)."
    )
    try:
        answer = input("Install? [y/N]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print("\ncrr reachable-at-boot --install: aborted — nothing was "
              "installed.", file=sys.stderr)
        return 3
    if answer not in ("y", "yes"):
        print("crr reachable-at-boot --install: aborted — nothing was "
              "installed.", file=sys.stderr)
        return 3
    dest = _macos_daemon_plist_path()
    tmp = Path(tempfile.gettempdir()) / f"{boot_macos.DAEMON_LABEL}.plist"
    tmp.write_text(plist_text, encoding="utf-8")
    cmds = [
        ["sudo", "cp", str(tmp), dest],
        ["sudo", "chown", "root:wheel", dest],
        ["sudo", "launchctl", "bootstrap", "system", dest],
    ]
    if not _run_commands(cmds, "reachable-at-boot"):
        print("crr reachable-at-boot --install: installing the LaunchDaemon "
              "FAILED (see above)", file=sys.stderr)
        return 1
    print(f"installed the boot LaunchDaemon ({boot_macos.DAEMON_LABEL})")
    return 0


def _reachable_at_boot_uninstall_macos(config: cfg.Config) -> int:
    dest = _macos_daemon_plist_path()
    cmds = [
        ["sudo", "launchctl", "bootout", "system", dest],
        ["sudo", "rm", "-f", dest],
    ]
    if not _run_commands(cmds, "reachable-at-boot"):
        print("crr reachable-at-boot --uninstall: removing the "
              "LaunchDaemon FAILED (see above)", file=sys.stderr)
        return 1
    print(f"removed the boot LaunchDaemon ({boot_macos.DAEMON_LABEL})")
    return 0


def _reachable_at_boot_install(system: str, wsl: bool, config: cfg.Config) -> int:
    """Refuse without a tty (spec 2026-08-14, Task 7) — unattended must
    never be the path that registers a boot task, writes a LaunchDaemon,
    or enables linger, mirroring ``_cmd_harden_apply``'s gate exactly.

    FileVault is checked BEFORE the tty gate, macOS-only: it is a
    permanent "this can never work on this machine" fact, not a missing
    confirmation, and a non-interactive ``--install`` on a FileVault Mac
    should read that (exit 2) rather than "rerun interactively" (exit 3),
    which would wrongly suggest a tty is all that stands in the way.
    """
    if system == "Darwin" and not wsl and boot_macos.filevault_enabled() is True:
        return _refuse_macos_filevault()
    if not sys.stdin.isatty():
        print(
            "crr reachable-at-boot --install: refusing to install without "
            "a terminal to confirm — rerun this interactively.",
            file=sys.stderr,
        )
        return 3
    if wsl:
        return _reachable_at_boot_install_wsl(config)
    if system == "Linux":
        return _reachable_at_boot_install_linux(config)
    if system == "Darwin":
        return _reachable_at_boot_install_macos(config)
    print(f"crr reachable-at-boot --install: no install path for {system!r} "
          "yet", file=sys.stderr)
    return 2


def _reachable_at_boot_uninstall(system: str, wsl: bool, config: cfg.Config) -> int:
    if wsl:
        return _reachable_at_boot_uninstall_wsl(config)
    if system == "Linux":
        return _reachable_at_boot_uninstall_linux(config)
    if system == "Darwin":
        return _reachable_at_boot_uninstall_macos(config)
    print(f"crr reachable-at-boot --uninstall: no uninstall path for "
          f"{system!r} yet", file=sys.stderr)
    return 2


def _cmd_reachable_at_boot(args: argparse.Namespace) -> int:
    """Report (default), or --install/--uninstall, whether crr's control
    surface comes back up headless after a reboot. The pure verdict lives
    in ``crr.core.boot_survival``; this only wires facts to it and, on
    --install/--uninstall, the per-platform mechanism that makes the
    verdict trend "headless" — never both flags at once, and never a
    write on the plain report path.
    """
    if getattr(args, "install", False) and getattr(args, "uninstall", False):
        print("crr reachable-at-boot: --install and --uninstall are "
              "mutually exclusive", file=sys.stderr)
        return 2
    system = platform.system()
    wsl = host.is_wsl()
    config = _load_config()

    if getattr(args, "uninstall", False):
        return _reachable_at_boot_uninstall(system, wsl, config)
    if getattr(args, "install", False):
        return _reachable_at_boot_install(system, wsl, config)
    return _reachable_at_boot_report(system, wsl, config)


# ---------------------------------------------------------------------------
# `crr wsl-repair` (#196): status by default; --install/--uninstall a root
# timer that heals WSL interop and dead DrvFs mounts in systemd's namespace.
# The program is crr.adapters.wsl_repair_program, installed verbatim; units
# and the root argv come from crr.adapters.systemd. This section is wiring.
# ---------------------------------------------------------------------------

_WSL_REPAIR_SHOWN = "wsl.exe -u root -- bash -c <crr wsl-repair install script>"


def _wsl_repair_refusal() -> str | None:
    """Why this host cannot take the repair timer, or None if it can."""
    if platform.system() != "Linux" or not host.is_wsl():
        return ("this is not WSL — the repair is for a WSL distro's interop "
                "handler and its DrvFs (Windows drive) mounts")
    if not host.systemd_booted():
        return ("systemd is not PID 1 in this distro, so no systemd timer can "
                "run: set systemd=true under [boot] in /etc/wsl.conf, then "
                "restart WSL (wsl.exe --shutdown)")
    return None


def _wsl_repair_mount_health(mount: str, answer: tuple) -> str:
    kind, exc = answer
    if kind == "ok":
        return f"{mount}: readable"
    if kind == "timeout":
        return (f"{mount}: did not answer within "
                f"{wsl_repair_program.STAT_TIMEOUT_SECONDS}s")
    said = getattr(exc, "strerror", None) or str(exc)
    if getattr(exc, "errno", None) in wsl_repair_program.DEAD_ERRNOS:
        return f"{mount}: DEAD ({said}) — the repair timer remounts this"
    return f"{mount}: error ({said})"


def _wsl_repair_status(config: cfg.Config) -> int:
    state = systemd.wsl_repair_state(config.get("interop_timeout_seconds"))
    print("wsl-repair: " + {
        "installed": (f"installed ({systemd.WSL_REPAIR_TIMER} and "
                      f"{systemd.WSL_REPAIR_SERVICE} enabled)"),
        "missing": "not installed — run `crr wsl-repair --install`",
        "unknown": "unknown (systemctl did not answer)",
    }[state])
    program = systemd.wsl_repair_program_state()
    if state == "installed" or program != "missing":
        print(f"  program: {systemd.WSL_REPAIR_PROGRAM} " + {
            "current": "matches this crr",
            "differs": "differs from this crr — rerun `crr wsl-repair --install`",
            "missing": "is missing — rerun `crr wsl-repair --install`",
            "unreadable": "cannot be read",
        }[program])
    # crr's own namespace is the terminal's here; crr-web's is systemd's,
    # which a non-root process cannot look into. Say which one this is.
    print("  from this process (crr-web runs in systemd's mount namespace, "
          "which can differ):")
    interop = tab_spawn_windows.interop_registered()
    print("    WSLInterop: " + ("registered" if interop else "NOT registered"))
    try:
        mounts = wsl_repair_program.parse_mountinfo(wsl_repair_program.read_mountinfo())
    except OSError as exc:
        print(f"    could not read {wsl_repair_program.MOUNTINFO}: {exc.strerror or exc}")
        return 0
    if not mounts:
        print("    no DrvFs mounts found")
    for mount in mounts:
        answer = wsl_repair_program.bounded_stat(
            mount.mountpoint, wsl_repair_program.STAT_TIMEOUT_SECONDS)
        print("    " + _wsl_repair_mount_health(mount.mountpoint, answer))
    return 0


def _wsl_repair_install(config: cfg.Config, assume_yes: bool) -> int:
    """Show exactly what goes in as root and why, confirm, install.

    Without --yes it refuses without a terminal (unattended must never be
    the path that installs a root unit, as with reachable-at-boot) and
    installs only on an explicit y/yes.
    """
    if not assume_yes and not sys.stdin.isatty():
        print("crr wsl-repair --install: refusing to install without a terminal "
              "to confirm — rerun it interactively, or pass --yes",
              file=sys.stderr)
        return 3
    interval = config.get("wsl_repair_interval_seconds")
    run_timeout = config.get("wsl_repair_run_timeout_seconds")
    files = systemd.wsl_repair_files(interval, run_timeout)
    print(
        "crr wsl-repair --install will install, as root (through wsl.exe -u "
        "root), a systemd timer that at boot, every "
        f"{interval}s, and whenever systemd remounts binfmt_misc:\n"
        "  - re-registers the WSLInterop handler if none is registered\n"
        "  - remounts each DrvFs drive (C:, D:, ...) whose mount answers "
        "Input/output error, with its own drive letter and options\n"
        "Why: on 2026-12-01 systemd's mount namespace, which crr-web shares, "
        "lost its C: mount while your terminals' /mnt/c stayed fine, so the "
        "dashboard could open no Windows tabs until a root remount. The "
        "dashboard itself gets no root access.\n"
        "\nFiles (root:root):")
    for path, content, mode in files:
        print(f"  {path}  mode {mode}, {len(content)} bytes, "
              f"sha256 {hashlib.sha256(content).hexdigest()}")
    for path, content, _mode in files[1:]:
        print(f"\n{path}:")
        print(textwrap.indent(content.decode("utf-8"), "  "), end="")
    print(
        "\nThen: systemctl daemon-reload, systemctl enable "
        f"{systemd.WSL_REPAIR_SERVICE}, systemctl enable --now "
        f"{systemd.WSL_REPAIR_TIMER} (the first repair runs at once).\n"
        "The program is crr's crr/adapters/wsl_repair_program.py, copied as "
        "is; `crr wsl-repair --print-script` shows the whole root script.")
    if not assume_yes:
        try:
            answer = input("Install? [y/N]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\ncrr wsl-repair --install: aborted — nothing was installed.",
                  file=sys.stderr)
            return 3
        if answer not in ("y", "yes"):
            print("crr wsl-repair --install: aborted — nothing was installed.",
                  file=sys.stderr)
            return 3
    argv = systemd.wsl_repair_install_argv(interval, run_timeout)
    if not _run_commands([argv], "wsl-repair", shown=[_WSL_REPAIR_SHOWN]):
        print("crr wsl-repair --install: installing as root FAILED (see above). "
              "To install by hand, read the script, then run it with sudo:\n"
              "  crr wsl-repair --print-script | sudo bash", file=sys.stderr)
        return 1
    print(f"installed {systemd.WSL_REPAIR_TIMER} — its runs log to "
          f"`journalctl -u {systemd.WSL_REPAIR_SERVICE}`; `crr wsl-repair` "
          "shows the status")
    return 0


def _wsl_repair_uninstall() -> int:
    argv = systemd.wsl_repair_uninstall_argv()
    if not _run_commands([argv], "wsl-repair"):
        manual = shlex.join(["sudo", "bash", "-c", systemd.wsl_repair_uninstall_script()])
        print("crr wsl-repair --uninstall: the removal as root FAILED (see "
              f"above) — run it by hand:\n  {manual}", file=sys.stderr)
        return 1
    print(f"removed {systemd.WSL_REPAIR_TIMER}, {systemd.WSL_REPAIR_SERVICE} "
          f"and {systemd.WSL_REPAIR_PROGRAM} (if they existed)")
    return 0


def _cmd_wsl_repair(args: argparse.Namespace) -> int:
    """Status (default), --install, --uninstall or --print-script for the
    crr-wsl-repair timer (#196). WSL with systemd as PID 1 only."""
    if args.yes and not args.install:
        print("crr wsl-repair: --yes only applies to --install", file=sys.stderr)
        return 2
    refusal = _wsl_repair_refusal()
    if refusal is not None:
        print(f"crr wsl-repair: {refusal}", file=sys.stderr)
        return 2
    config = _load_config()
    if args.print_script:
        print(systemd.wsl_repair_install_script(
            config.get("wsl_repair_interval_seconds"),
            config.get("wsl_repair_run_timeout_seconds")))
        return 0
    if args.uninstall:
        return _wsl_repair_uninstall()
    if args.install:
        return _wsl_repair_install(config, args.yes)
    return _wsl_repair_status(config)


def _holder_hold_path() -> Path:
    """The hold flag, next to the holder launcher on the Windows side —
    resolved through ``wslpath`` at call time (never a hardcoded /mnt/c,
    #54)."""
    win_dir = _HOLDER_SCRIPT_WINDOWS_PATH.rsplit("\\", 1)[0]
    out = subprocess.run(["wslpath", "-u", win_dir], capture_output=True,
                         text=True, check=True).stdout.strip()
    return Path(out) / boot_windows.HOLD_FILE_NAME


def _holder_exec(argv: list[str]) -> bool:
    """Run one unelevated Windows command; True iff it exited 0."""
    try:
        return subprocess.run(argv, capture_output=True, check=False).returncode == 0
    except OSError:
        return False


def _holder_running() -> bool | None:
    """Is the holder task running right now? None when unreadable."""
    try:
        out = subprocess.run(
            ["schtasks.exe", "/query", "/tn", boot_windows.WSL_BOOT_TASK,
             "/fo", "csv", "/nh"],
            capture_output=True, text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    fields = [f.strip().strip('"') for f in out.strip().split(",")]
    return (fields[-1] == "Running") if len(fields) >= 3 else None


def _holder_end_marked() -> int:
    """End the marked holder process(es) inside WSL; how many were signalled.

    `schtasks /end` on the launcher task only kills powershell.exe — the
    wsl.exe client and this `sleep` survive and keep WSL pinned (measured,
    #138). Ending the sleep lets wsl.exe exit, releasing the distro.
    """
    ended = 0
    for pid in boot_windows.holder_pids():
        try:
            os.kill(pid, signal.SIGTERM)
            ended += 1
        except OSError:
            pass
    return ended


def _read_hold(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {"v": None}  # present but unreadable: describe() says so


def _cmd_holder(args: argparse.Namespace) -> int:
    """Pause / stop / resume the WSL holder task (#138 follow-up).

    The task re-arms every minute, so a hold is what makes an intentional
    shutdown stick. A hold is written first, then the running holder is
    ended — so even if ending it fails, the next re-arm honours the hold.
    """
    if not host.is_wsl():
        print("crr holder: only meaningful inside WSL (it controls the "
              f"Windows task {boot_windows.WSL_BOOT_TASK})", file=sys.stderr)
        return 2
    action = args.action or "status"   # bare `crr holder`
    now = int(time.time())
    try:
        path = _holder_hold_path()
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"crr holder: could not locate the hold flag: {exc}", file=sys.stderr)
        return 1

    if action == "status":
        rec = _read_hold(path)
        boot = boot_windows.read_facts().machine_boot
        running = _holder_running()
        task = {True: "running", False: "not running", None: "unknown"}[running]
        pids = boot_windows.holder_pids()
        print(f"holder: {holder_hold.describe(rec, now=now, machine_boot=boot)}")
        print(f"task {boot_windows.WSL_BOOT_TASK}: {task}")
        print("holder process: " + (f"running (pid {', '.join(map(str, pids))})"
                                    if pids else "none marked"))
        return 0

    if action == "resume":
        path.unlink(missing_ok=True)
        if not _holder_exec(boot_windows.run_holder_command()):
            print("crr holder: hold cleared, but could not start the holder now; "
                  "it re-arms within a minute", file=sys.stderr)
            return 1
        print("holder: resumed")
        return 0

    if action == "pause":
        if args.minutes <= 0:
            print("crr holder pause: give a positive number of minutes", file=sys.stderr)
            return 2
        rec = holder_hold.pause(now=now, minutes=args.minutes)
    elif getattr(args, "until_reboot", False):
        boot = boot_windows.read_facts().machine_boot
        if boot is None:
            print("crr holder stop --until-reboot: could not read the Windows "
                  "boot time, so a reboot couldn't be recognized; use plain "
                  "`stop` and `resume` instead", file=sys.stderr)
            return 2
        rec = holder_hold.stop_until_reboot(now=now, machine_boot=int(boot))
    else:
        rec = holder_hold.stop(now=now)

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(path, rec)
    except OSError as exc:
        # Never end the holder without a hold in place: it would just
        # re-arm within a minute and the "stop" would silently not stick.
        print(f"crr holder: could not write the hold flag {path}: {exc} "
              "(run `crr reachable-at-boot --install` to create its directory)",
              file=sys.stderr)
        return 1
    rc = 0
    # Marked holders (launcher task) die from inside WSL; /end covers a
    # holder from a pre-launcher install, whose task process IS wsl.exe.
    ended = _holder_end_marked()
    task_ended = _holder_exec(boot_windows.end_holder_command())
    if not ended and not task_ended:
        print("crr holder: hold written, but could not end the running holder; "
              f"end it with `schtasks /end /tn {boot_windows.WSL_BOOT_TASK}`",
              file=sys.stderr)
        rc = 1
    print(f"holder: {holder_hold.describe(rec, now=now, machine_boot=None)}")
    if rec["mode"] == "stop":
        print("warning: a plain stop survives Windows reboots — the machine "
              "stays unreachable at boot until `crr holder resume` (use "
              "`stop --until-reboot` to lift it at the next restart)",
              file=sys.stderr)
    if getattr(args, "shutdown", False) and rc == 0:
        print("holder: shutting WSL down now", flush=True)
        _holder_exec(["wsl.exe", "--shutdown"])
    return rc


# What to tell the user to run so a changed setting takes effect, by apply
# kind (cfg.APPLY_RULES). "live" needs nothing. The stderr hint is a note, not
# an action: `crr config set` never restarts anything itself.
_RESTART_WEB = "crr service restart --service web"
# dashboard_port: the install writes the new port into the unit, but its
# `enable --now` leaves a running crr-web on the old one until a restart. The
# restart is safe after the install, which writes KillMode=process (#140).
_DASHBOARD_PORT_APPLY = ["crr systemd --install", _RESTART_WEB]
_APPLY_COMMANDS = {
    "restart-web": [_RESTART_WEB],
    "restart-awake": ["crr service restart --service awake"],
    "reinstall": ["crr systemd --install"],
}


def _web_kill_mode(timeout: float) -> str | None:
    """crr-web's loaded KillMode, or None when it can't be read."""
    return systemd.loaded_kill_mode(systemd.web_unit_props(timeout))


def _apply_commands(key: str, kind: str, timeout: float) -> list[str]:
    """The commands, in order, that make ``key``'s new value take effect."""
    if kind == "windows-installer":
        # harden_* are written to the Windows policy by `crr harden --apply`;
        # boot_* are baked into the tasks by the reachable-at-boot install.
        return ["crr harden --apply" if key.startswith("harden_") else
                "crr reachable-at-boot --install"]
    if key == "dashboard_port":
        return list(_DASHBOARD_PORT_APPLY)
    if kind == "reinstall" and key.startswith("wsl_repair_"):
        return ["crr wsl-repair --install"]  # baked into the root units (#196)
    if kind == "restart-web" and _web_kill_mode(timeout) != "process":
        # Restarting a crr-web from before KillMode=process (#140), or one
        # whose KillMode can't be read, may end conversations. The install
        # rewrites the unit with KillMode=process, which makes the restart safe.
        return ["crr systemd --install", _RESTART_WEB]
    return list(_APPLY_COMMANDS.get(kind, []))


def _display_value(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value)


def _config_store_unreadable(store_path: Path) -> int:
    print(f"crr config: {store_path} cannot be read; fix or remove it before "
          "changing settings", file=sys.stderr)
    return 1


def _config_change(key: str, text: str | None) -> int:
    """``crr config set KEY TEXT`` (``text`` given) or ``unset KEY`` (None).

    Writes only crr-owned stores, each under ``mutation_lock``: the overlay
    (``config_overrides.json``) for most keys, and for the five keys the
    dashboard already owns, the dashboard's own store. ``config.toml`` is the
    user's hand-owned file and is never touched. Exit 2 for an unknown key, an
    invalid value or a key crr never reads from settings; exit 1 when a store
    crr would write is unreadable (refusing beats overwriting it).
    """
    verb = "set" if text is not None else "unset"
    try:
        if key not in cfg.DEFAULTS:
            raise cfg.ConfigError(f"unknown config key(s): {[key]}")
        kind = cfg.APPLY_RULES[key]
        if kind == "fixed":
            raise cfg.ConfigError(
                f"config '{key}' is a built-in prior that crr does not read from "
                "settings; it cannot be changed")
        value = cfg.parse_config_value(key, text) if text is not None else None
        sd = state_dir.state_dir()
        changed = True
        with mutation_lock(sd):
            if key in config_overrides.OWNED_ELSEWHERE:
                if key == "discover_exclude_dirs":
                    xstore = exclusions.ExclusionStore(sd)
                    if xstore.is_degraded():
                        return _config_store_unreadable(sd / exclusions.FILENAME)
                    if verb == "set":
                        # R23: `--effective` shows config.toml's list plus the
                        # managed one, and the tray sends that list back. Keep
                        # config.toml's entries out of the managed list (only
                        # config.toml can remove them) and report the result.
                        baseline = _load_config().get("discover_exclude_dirs")
                        managed = xstore.write([d for d in exclusions.normalize(value)
                                                if d not in baseline])
                        value = exclusions.effective(baseline, managed)
                    else:
                        xstore.write([])
                else:
                    sstore = settings.SettingsStore(sd)
                    if sstore.is_degraded():
                        return _config_store_unreadable(sd / settings.FILENAME)
                    if key == "remote_control_autokick":
                        sstore.write_global_autokick(value)
                    else:
                        field = "provider" if key == "tunnel_provider" else key
                        fields = sstore.read_tunnel()
                        if verb == "unset":
                            fields[field] = None
                        elif field == "provider":
                            fields[field] = value
                        else:
                            # "" is how the dashboard says "no override"
                            fields[field] = value or None
                        sstore.write_tunnel(**fields)
            else:
                ostore = ConfigOverridesStore(sd)
                if ostore.is_degraded():
                    return _config_store_unreadable(sd / config_overrides.FILENAME)
                if verb == "set":
                    ostore.set(key, value)
                else:
                    changed = ostore.unset(key)
    except (cfg.ConfigError, settings.SettingsError, exclusions.ExclusionError) as exc:
        print(f"crr config: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"crr config: could not write the setting: {exc}", file=sys.stderr)
        return 1
    if not changed:
        print(f"{key} was not overridden; nothing to unset")
        return 0
    if verb == "set":
        print(f"set {key} = {_display_value(value)} (takes effect: {kind})")
    else:
        print(f"unset {key} (takes effect: {kind})")
    commands = _apply_commands(key, kind, _load_config().get("interop_timeout_seconds"))
    if commands:
        steps = ", then ".join(f"`{c}`" for c in commands)
        print(f"crr config: run {steps} for this to take effect", file=sys.stderr)
    return 0


def _cmd_config(args: argparse.Namespace) -> int:
    action = getattr(args, "config_action", None)
    if action == "set":
        return _config_change(args.key, args.value)
    if action == "unset":
        return _config_change(args.key, None)
    if not args.effective:
        print("usage: crr config --effective [--json] | set KEY VALUE | unset KEY",
              file=sys.stderr)
        return 2
    sd = state_dir.state_dir()
    config, toml_bad = _load_config_noting_toml()
    owned, degraded_stores = _config_owned_overrides(config, sd)
    if toml_bad:
        # Set aside whole, so every key it set reads `default` here.
        degraded_stores.insert(0, "config.toml")
    payload = cfg.effective_payload(
        config, owned=owned, degraded=bool(degraded_stores))
    # Validate our own output before emitting it, as `crr status --json` does.
    contracts.validate_config_payload(payload)
    if degraded_stores:
        # A bad config.toml or overlay is already warned about by _load_config;
        # this line says what that means for the origins.
        print("crr config: could not read " + ", ".join(degraded_stores)
              + "; some origins below may be wrong", file=sys.stderr)
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False))
        return 0
    print(f"# defaults version: {payload['defaults_version']}")
    for key, fields in payload["keys"].items():
        print(f"{key} = {fields['value']!r}  ({fields['origin']})")
    return 0


def _cmd_service(args: argparse.Namespace) -> int:
    action = getattr(args, "service_action", None)
    if action == "status":
        return _service_status(args.json)
    if action in ("start", "stop"):
        return _service_action(action)
    if action == "restart":
        return _service_action(action, args.service)
    print("usage: crr service {status|start|stop|restart} ...", file=sys.stderr)
    return 2


def _tray_queue() -> tray_queue.FileTrayQueue:
    """The tab-request queue shared with the Windows tray app (#161)."""
    return tray_queue.FileTrayQueue(state_dir.state_dir())


# Why `crr tray done` turned an answer away, by the state that refused it.
_TRAY_DONE_REFUSALS = {
    tray_handoff.MISSING: "there is no request with that id (it may have been cleared)",
    tray_handoff.STATE_PENDING: "that request was never claimed by a poll",
    tray_handoff.STATE_WITHDRAWN: "that request was withdrawn before it was claimed",
    tray_handoff.STATE_DONE: "that request already has an answer; the first one stands",
}


def _cmd_tray(args: argparse.Namespace) -> int:
    """`crr tray poll` / `crr tray done` (#161): the Windows tray app's side
    of the tab handoff. See crr.core.tray_handoff for the protocol.

    Neither takes crr's mutation lock: the op that asked for the tab is
    holding it while it waits for exactly these two commands.
    """
    action = getattr(args, "tray_action", None)
    if action not in ("poll", "done"):
        print("usage: crr tray {poll|done} ...", file=sys.stderr)
        return 2
    config = _load_config()
    queue = _tray_queue()
    now = time.time()
    if action == "poll":
        beat = tray_handoff.heartbeat_document(args.app_version, args.pid, now)
        try:
            contracts.validate_tray_heartbeat(beat)
        except contracts.ContractError as exc:
            print(f"crr tray poll: {exc}", file=sys.stderr)
            return 2
        claim_timeout = config.get("tray_claim_timeout_seconds")
        try:
            claimed = queue.poll(
                beat, now=now, claim_timeout=claim_timeout,
                retention=tray_handoff.retention_seconds(
                    claim_timeout, config.get("tray_result_timeout_seconds")))
        except (OSError, contracts.ContractError) as exc:
            # No heartbeat was recorded: crr goes on using its own launchers.
            print(f"crr tray poll: cannot use {tray_handoff.QUEUE_FILENAME} in "
                  f"{state_dir.state_dir()}: {exc}", file=sys.stderr)
            return 1
        payload = tray_handoff.poll_payload(claimed, config.get("tray_poll_interval_seconds"))
        contracts.validate_tray_poll_payload(payload)
        print(json.dumps(payload))
        return 0
    if not contracts.valid_tray_request_id(args.id):
        print(f"crr tray done: {args.id!r} is not a request id", file=sys.stderr)
        return 2
    if args.ok:
        ok, detail = True, ""
    elif args.error is not None:
        ok, detail = False, args.error
    else:
        ok, detail = None, args.unconfirmed
    try:
        outcome = queue.complete(args.id, ok=ok, detail=detail, now=now)
    except (OSError, contracts.ContractError) as exc:
        print(f"crr tray done: cannot use {tray_handoff.QUEUE_FILENAME} in "
              f"{state_dir.state_dir()}: {exc}", file=sys.stderr)
        return 1
    if outcome != tray_handoff.RECORDED:
        print(f"crr tray done: {_TRAY_DONE_REFUSALS.get(outcome, outcome)}", file=sys.stderr)
        return 1
    print("recorded")
    return 0


_SCHTASKS_INSTALL_REASON = (
    "crr is installed as Windows Scheduled Tasks; the tray supports the systemd "
    "install only (see crr schtasks --uninstall / crr systemd --install)")


def _service_backend(config: cfg.Config) -> tuple[str, str, list[UnitState] | None]:
    """``(backend, reason, units)``. ``units`` is None when the backend is
    unsupported (not Linux, no systemd user manager to ask, or crr installed
    as Windows Scheduled Tasks instead)."""
    if platform.system() != "Linux":
        return "unsupported", "not Linux", None
    timeout = config.get("interop_timeout_seconds")
    units = systemd.unit_states(timeout)
    if units is None:
        return "unsupported", "no systemd user manager", None
    if not any(u.installed for u in units):
        # R24: a `crr schtasks` install has no systemd units either, and the
        # tray's Repair (`crr systemd --install`) would add a second watchdog
        # and dashboard beside it. So it is unsupported, which also makes
        # start, stop and logs exit 2 there.
        if host.is_wsl() and scheduled_task.crr_tasks_installed(timeout):
            return "unsupported", _SCHTASKS_INSTALL_REASON, None
        return "systemd", (
            "crr is not installed as systemd user units; "
            "run `crr systemd --install`"), units
    return "systemd", "", units


def _cmd_logs(args: argparse.Namespace) -> int:
    """``crr logs``: the journal of one of crr's own units, read with journalctl.

    Units that are not installed are not an error here: old lines are still
    worth showing, so journalctl runs anyway. An unsupported backend is.
    """
    if args.lines is not None and args.lines < 1:
        print("crr logs: --lines must be a positive integer", file=sys.stderr)
        return 2
    config = _load_config()
    _, reason, units = _service_backend(config)
    if units is None:
        print(f"crr logs: unsupported here ({reason}); crr's background units "
              "need systemd", file=sys.stderr)
        return 2
    lines = args.lines if args.lines is not None else config.get("logs_default_lines")
    argv = systemd.journal_argv(systemd.LOG_UNITS[args.service], lines, args.follow)
    if args.follow:
        try:
            _exec(argv[0], argv)  # replaces this process, so killing crr stops journalctl
        except OSError as exc:  # journalctl missing: no traceback
            print(f"crr logs: could not run journalctl: {exc}", file=sys.stderr)
            return 1
        return 0
    try:
        r = subprocess.run(argv)  # no capture: the journal goes straight to stdout
    except OSError as exc:
        print(f"crr logs: could not run journalctl: {exc}", file=sys.stderr)
        return 1
    return 0 if r.returncode == 0 else 1


_REPAIR_LINE = "run crr systemd --install to repair a partial install"


def _service_action(action: str, service: str | None = None) -> int:
    """``crr service start|stop``: a runtime action on crr's three units, or
    ``crr service restart --service web|awake``: a restart of one of them.

    Stop only stops the units; running sessions keep running. The units come back at the next WSL restart, reboot
    or ``crr service start``, because they stay enabled. Restart takes the
    one ``service`` it is given, so the unit picks up changed settings.
    """
    config = _load_config()
    _, reason, units = _service_backend(config)
    if units is None:
        print(f"crr service {action}: unsupported here ({reason}); "
              "crr's background units need systemd", file=sys.stderr)
        return 2
    if service_core.overall_state(units) == "not-installed":
        print(f"crr service {action}: crr is not installed as systemd user "
              "units; run `crr systemd --install`", file=sys.stderr)
        return 1
    timeout = config.get("interop_timeout_seconds")
    if action == "stop" or (action == "restart" and service == "web"):
        # Stopping or restarting an old crr-web (#140) ends the conversations
        # in the tmux servers its cgroup holds. Unknown is refused too: a stop
        # crr cannot vouch for must not run. Start, and a restart of
        # keep-awake (which holds no sessions), are unaffected.
        kill_mode = _web_kill_mode(timeout)
        if kill_mode != "process":
            doing, then = (("stopping", "crr service stop") if action == "stop" else
                           ("restarting", "crr service restart --service web"))
            print(_web_unit_refusal(f"crr service {action}", doing, action,
                                    then, unknown=kill_mode is None),
                  file=sys.stderr)
            return 1
    if action == "restart":
        unit = systemd.RESTART_UNITS[service]
        argv = systemd.restart_argv(unit)
    else:
        argv = systemd.start_argv() if action == "start" else systemd.stop_argv()
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        # subprocess.run kills only the systemctl client; the job it queued
        # keeps running, so this is not a failed or broken install.
        print(f"crr service {action}: systemctl did not answer within {timeout} "
              f"seconds; the {action} may still be in progress — check with "
              "crr service status", file=sys.stderr)
        return 1
    except (subprocess.SubprocessError, OSError) as exc:
        print(f"crr service {action}: {exc}", file=sys.stderr)
        print(_REPAIR_LINE, file=sys.stderr)
        return 1
    if r.returncode != 0:
        if (r.stderr or "").strip():
            print(r.stderr.rstrip("\n"), file=sys.stderr)
        print(_REPAIR_LINE, file=sys.stderr)
        return 1
    if action == "stop":
        print("stopped; crr comes back at the next WSL restart or reboot, "
              "or with crr service start")
    elif action == "restart":
        print(f"restarted {unit}")
    return 0


def _service_status(as_json: bool) -> int:
    """Report on crr's three units. A report, not an action: exit 0 whenever a
    valid payload is printed, including on a host with no systemd user manager."""
    config = _load_config()
    backend, reason, units = _service_backend(config)
    if units is None:
        units = [UnitState(name, unit, False, False, False)
                 for name, unit in systemd.CRR_UNITS]
    port = _resolved_dashboard_port(config, "crr service")
    payload = service_core.status_payload(
        backend, reason, units,
        f"http://127.0.0.1:{port}/",
        _dashboard_login_on(state_dir.state_dir()))
    # Validate our own output before emitting it, as `crr status --json` does.
    contracts.validate_service_payload(payload)
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False))
        return 0
    print(f"backend: {backend}" + (f" ({reason})" if reason else ""))
    for row in payload["services"]:
        flags = ", ".join(
            label for label, on in (("installed", row["installed"]),
                                    ("enabled", row["enabled"]),
                                    ("active", row["active"])) if on)
        print(f"{row['name']:<11} {row['unit']:<18} {flags or 'not installed'}")
    print(f"state: {payload['state']}")
    print(f"dashboard: {payload['dashboard_url']} "
          f"(login {'on' if payload['dashboard_login'] else 'off'})")
    return 0


def _dashboard_login_on(sd: Path) -> bool:
    """Is a dashboard passphrase required? Never raises.

    A corrupt auth file counts as on: the dashboard fails closed on it
    (login required until the file is repaired), so reporting "off" would
    tell the Control tab the opposite of what a browser sees. Any other
    failure to read it counts as on too, for the same reason (R16). Either
    way the file is named on stderr.
    """
    store = dashboard_auth.DashboardAuthStore(sd)
    try:
        if store.is_corrupt():
            print(f"crr service: {dashboard_auth.FILENAME} is unreadable; the "
                  "dashboard refuses logins until it is repaired or deleted",
                  file=sys.stderr)
            return True
        return store.login_enabled()
    except Exception as exc:  # a status report must not die on a bad store
        print(f"crr service: could not read {dashboard_auth.FILENAME}: {exc}",
              file=sys.stderr)
        return True


def _config_owned_overrides(config: cfg.Config, sd: Path) -> tuple[dict[str, Any], list[str]]:
    """``(owned, unreadable)`` for ``cfg.effective_payload``.

    ``owned`` maps each dashboard-owned key a dashboard store currently
    overrides to its effective value (the stores' own notion of "not set"
    applies: no global autokick, an empty tunnel field, an empty managed
    exclusions list). ``unreadable`` names the store files that exist but
    could not be read, including the crr-owned overlay.
    """
    owned: dict[str, Any] = {}
    unreadable: list[str] = []
    sstore = settings.SettingsStore(sd)
    # What the watchdog acts on (off while the store is unreadable), as the
    # dashboard card shows it — not the raw stored value.
    autokick = sstore.effective_global_autokick()
    if autokick is not None:
        owned["remote_control_autokick"] = autokick
    tunnel_fields = sstore.read_tunnel()
    for field, key in (("provider", "tunnel_provider"),
                       ("cloudflare_tunnel_name", "cloudflare_tunnel_name"),
                       ("cloudflare_hostname", "cloudflare_hostname")):
        value = tunnel_fields.get(field)
        if value:
            owned[key] = value
    xstore = exclusions.ExclusionStore(sd)
    managed = xstore.read()
    if managed:
        owned["discover_exclude_dirs"] = exclusions.effective(
            config.get("discover_exclude_dirs"), managed)
    for store, filename in ((ConfigOverridesStore(sd), config_overrides.FILENAME),
                            (sstore, settings.FILENAME),
                            (xstore, exclusions.FILENAME)):
        if store.is_degraded():
            unreadable.append(filename)
    return owned, unreadable


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return 0
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
