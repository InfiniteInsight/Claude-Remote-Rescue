"""Config priors (audit P5 — Injectable priors, P3 — visible origin).

Every constant that encodes a judgment call lives here as a named key
with a versioned default — never a magic number in logic. New timing or
threshold decisions join ``DEFAULTS`` at introduction time, not at audit
time (that rule is why this module exists before most of its consumers
do).

``effective()`` reports each key's value AND its origin (``override`` for
the crr-owned overlay, ``configured`` for config.toml, ``default``) so a consumer can always distinguish an explicit choice
from an assumed one — defaults drive kill decisions, and an invisible
default is an invisible prior. It backs ``crr config --effective``.

TOML loading lives here too (``load_toml_overrides``); ``Config`` still
takes a plain overrides mapping so tests need no files.
"""

from __future__ import annotations

import copy
import json
import math
import tomllib
from pathlib import Path
from typing import Any, Mapping, NamedTuple

from crr.core import contracts

# Bump when a default value changes meaning, so a consumer pinning
# behavior can detect the shift.
# v2: dropped watcher_backoff_count / watcher_cooldown_seconds / reopen_grace_seconds
# (no crr mechanism consumes them; see DESIGN)
# v3: added context_tight_fraction / context_compact_fraction (Slice A, F2 —
# compaction badge thresholds; see crr.core.context_pressure)
# v4: added recall_match_cap / recall_snippet_cap (Slice B, F1 — `crr recall`
# print caps; see crr.core.transcript.search)
# v5: added takeover_idle_seconds / takeover_max_wait_seconds /
# takeover_poll_seconds (`crr adopt --takeover`; see crr.core.takeover)
# v6: added recall_scan_byte_budget (dashboard global recall — bounds the
# newest-first whole-transcript sweep; see transcript_source.search_all)
# v7: added discover_exclude_dirs (keep tool-internal transcript dirs out of
# discovery; see crr.core.discovery.is_excluded)
# v8: added reply_tail_lines (bounds the card's "claude said" lookback)
# v9: SKIPPED — never shipped. Reconstructed 2026-08-08 (#38): commit
# 553134e bumped the constant 8 -> 10 in a single step while labelling its
# entry "v9", so from that point every comment sat one number behind the
# version it described. The number is burned rather than reused: a v9 that
# means two different things is worse than a v9 that never existed.
# v10: recall_scan_byte_budget defaults to 0 (unlimited) — the raw-bytes
# prefilter makes a full sweep cheap, so the budget no longer caps coverage;
# recall_match_cap 5 -> 10 and new recall_per_session_cap so one chatty
# session can't fill every result slot. (This is the entry 553134e wrote as
# "v9"; it has always described v10.)
# v11: added remote_control (every claude launch/revival enables Claude
# Code's Remote Control by default, so a session stays reachable from the
# phone; see crr.core.reviver.revival_argv and the shims)
# v12: added remote_control_watch / remote_control_autokick /
# bridge_stale_records / bridge_scan_lines (spec 2026-08-07 — dropped-
# Remote-Control watchdog, Slice 1: detection + the global kill switch; see
# crr.core.bridge and crr.adapters.transcript_source's bridge_seen/
# bridge_since)
# v13: added bridge_kick_cooldown_seconds / bridge_kick_max_attempts (review
# fix-wave 2026-08-07, FIX 1 — a failed reconnect must not become an
# indefinite restart loop; see crr.core.bridge_kicks)
# v14: added flash_ms / filter_debounce_ms / cwd_scan_lines /
# discoverable_page_size / context_bytes_per_token (#37 — six priors the
# run-3 audit caught, three of them a regression of a class run 2 had
# already remediated; tests/test_priors.py is the guard that keeps them
# from coming back a third time)
# v15: REMOVED bridge_stale_records / bridge_scan_lines (spec 2026-08-09,
# Phases 1-3 — the record-counting dropped-Remote-Control detector is gone,
# replaced by Claude Code's own per-process bridgeSessionId; see
# crr.adapters.session_state and crr.core.reachability). Both keys were
# priors of a measurement that is no longer taken, so leaving them would
# have been a config surface that decides nothing. `remote_control_watch`
# and the two bridge_kick_* guards survive — only the thresholds of the
# deleted detector went. The v12 entry above still names them: it is
# history, and history is not edited.
# v16: added power_block / power_block_requires_ac / power_block_max_hours /
# power_poll_seconds (spec 2026-08-12 — keep the machine up while a session
# is live; see crr.core.power). Off by default: a tool that silently stops a
# laptop sleeping is a trust hazard, so it is opted into, not out of.
# v17: added power_state_max_age_multiplier (fix round 1, 2026-08-13 —
# `crr power`/`crr doctor` read the awake loop's cross-process state file
# instead of asking a freshly-constructed holder to `held()`, which could
# only ever answer about its own unrelated child; see
# crr.core.power.interpret / crr.adapters.power_state). The multiplier
# turns `power_poll_seconds` into a staleness threshold for that file: a
# report older than this many polls is read as UNKNOWN, not as "nothing
# held" — a wedged or crashed loop's last snapshot must not be trusted
# forever.
# v18: added harden_active_hours_start / harden_active_hours_end /
# harden_restart_lookback_days (spec 2026-08-12 — Windows Update hardening:
# the active-hours window widens to cover overnight work; see crr.core.harden).
# v19: added boot_headless_window_seconds / boot_preferred_tailnet (spec
# 2026-08-14 — reachable-at-boot, making the dashboard come up at boot
# without a login so a reboot is survivable; see crr.core.reachable_at_boot).
# v20: added launcher_tag (spec 2026-08-18 — Phase 3 Launcher: the Tailscale
# tag used to discover peer machines for the Machines panel; default tag:crr)
# v21: added rescue_auto_open (spec 2026-08-20 — reopen tab reliability:
# auto-open tabs for restored sessions on boot, skipping the [Y/n] prompt)
# v22: added reauth_success_display_ms (dashboard reauth Task 5 — how long
# the reauth modal shows "Login refreshed!" before auto-closing once
# auth_state flips back to valid; same family as flash_ms/notice_seconds,
# a page timing prior injected via @PLACEHOLDER@, never a bare literal in
# page.html; see tests/test_priors.py::test_no_bare_numeric_delay_in_page_timers)
# v23: added dashboard_session_hours (dashboard login — optional passphrase
# auth gate; see crr.core.dashboard_auth)
# v24: zombie_strikes default 3 -> 5 (reviver hardening, spec 2026-08-29 —
# strikes now accumulate against alive-but-frozen sessions, so a healthy
# idle session gets more reboots of runway before give-up)
# v25: tunnel_provider + cloudflare_tunnel_name + cloudflare_hostname
# (pluggable tunnel support, spec 2026-09-02 — provider default
# "tailscale" preserves pre-tunnel behavior byte-for-byte)
# v26: added claude_auth_probe_timeout_seconds (keychain-blind reauth, spec
# 2026-09-17 — the `claude auth status --json` fallback probe's own budget,
# used only when the credentials file cannot answer)
# v27: added longpress_ms + longpress_move_px (badge long-press explanation
# duration and movement-cancel radius — same family as flash_ms, page
# timing/geometry priors injected via @PLACEHOLDER@, never bare literals in
# page.html; see tests/test_priors.py::test_no_bare_millisecond_constant_in_page)
# v28: added boot_holder_rearm_minutes (#138 — the WSL holder task's startup
# trigger now repeats so a distro restart without a Windows reboot re-arms it)
# and host_death_max_revivals + host_death_stable_seconds (a revival that
# died with its host costs no strike, but those deaths are capped)
# v29: added diagnose_scan_cap (#148 — journald host-event query reads up to
# this many lines BEFORE classification; the event cap is applied after, so
# benign matches and WSL kernel-log replays can't crowd out a real OOM)
# v30: added logs_default_lines (#161 — `crr logs` without --lines shows this
# many journal lines of the chosen service)
# v31: added wsl_repair_interval_seconds / wsl_repair_run_timeout_seconds (#196 —
# the crr-wsl-repair timer's period and its service's TimeoutStartSec, baked
# into the root units by `crr wsl-repair --install`) and
# wsl_repair_stat_timeout_seconds / wsl_repair_command_timeout_seconds (the
# root program's own waits; it reads no config, so tests pin its constants)
# v32: added new_session / new_session_dir_cap / new_session_suggest_cap /
# new_session_settle_seconds (the dashboard's "New session" folder picker and
# `crr new` — start a fresh claude in a chosen directory; see
# crr.core.new_session)
# v33: added reauth_timeout_seconds (#94 — a dashboard reauth with no
# activity for this long is given up: its tmux pane is closed and a new one
# can start. Before it, one abandoned flow refused every later attempt for
# the life of the web process. 0 turns the timeout off)
# v34: added diagnose_window_minutes (#176 — the journald host-event and
# restart scans read only this long before the previous boot's last entry;
# they read the whole boot before, which a large journal could not finish
# inside interop_timeout_seconds. 0 scans the whole boot again)
# v35: not used (a number set aside for parallel work that needed none)
# v36: not used (likewise)
# v37: added session_view / session_input / session_input_max_chars /
# session_input_key_delay_seconds / session_pane_scrollback_lines /
# session_pane_max_chars / session_view_poll_seconds /
# session_chat_page_messages / session_chat_message_max_chars /
# session_chat_tool_summary_chars (the dashboard's Terminal and Chat views:
# read a tmux-held session's pane and transcript, and type into the pane;
# see crr.core.pane and crr.core.chat)
# v38: added new_session_prompt_max_bytes (the New session picker's first
# prompt: the most UTF-8 bytes `POST /api/new-session` and `crr new --prompt`
# pass to claude as its first message) and new_session_max_live (how many
# sessions started by New session or `crr new` may be running at once before
# another start is refused; 0 = no limit), new_session_pin_cap (how many
# folders the picker lets you pin), and for cloning a repository from the
# picker: new_session_clone (on/off), new_session_clone_timeout_seconds and
# new_session_clone_error_chars
# v39: added tray_poll_interval_seconds / tray_heartbeat_fresh_polls /
# tray_claim_timeout_seconds / tray_result_timeout_seconds /
# tray_wait_step_seconds (#161 — the `tray` tab-spawn tier: while the Windows
# tray app's heartbeat is fresh, crr hands it the tab instead of launching
# wt.exe itself; see crr.core.tray_handoff)
# v40: added remote_control_unknown_warn_fraction (#179 — the share of live
# sessions reading Remote Control `unknown` above which `crr doctor`'s
# `autokick coverage` line warns. It was the constant
# reachability.BLIND_WARN_FRACTION, left out of DEFAULTS only because the
# change that added it did not own them; the value, 0.5, is unchanged)
# v41: added session_end_keep_days / session_end_log_max_bytes (#170 — the
# opt-in SessionEnd hook: how long crr keeps its record of a deliberate end,
# and how large `crr hook session-end`'s own log may grow; see
# crr.core.session_end)
# v42: reserved (held by parallel work; its ledger line replaces this one at merge)
# v43: added attention_clear_margin_seconds / attention_max_age_hours /
# attention_hook_check_seconds / attention_log_max_bytes ("needs you": when a
# record written by the opt-in Notification hook stops counting, how long the
# dashboard trusts one read of Claude Code's settings for "is the hook
# installed", and the hook's log cap; see crr.core.attention) and
# notify_timeout_seconds / notify_min_interval_seconds / notify_permission /
# notify_question / notify_idle (the phone notification `crr notify set`
# turns on: the request's time limit, the least time between two for one
# session and kind, and which kinds send one; see crr.core.notify). Where
# notifications go is NOT a setting: it is a private store only `crr notify`
# writes.
# v44: added session_view_requires_login (reading a session's terminal,
# conversation or changes needs the dashboard login; it was needed only for
# typing before), the "what changed" view: session_changes (on/off),
# session_changes_timeout_seconds, session_changes_max_files and
# session_changes_max_diff_bytes (see crr.core.changes), sending a file into
# a session's folder: session_upload (on/off), upload_max_bytes and
# upload_idle_timeout_seconds (see crr.core.upload), and
# request_body_max_bytes (the most the dashboard reads as the body of any
# other request; it read whatever Content-Length said before)
# v45: added saved_starts_max / saved_start_name_max_chars /
# saved_start_late_grace_minutes (saved starts: a folder and an optional first
# prompt kept under a name, started with one tap or once at a set time by the
# watchdog; how many may be saved, how long a name may be, and how late a
# scheduled start may still run; see crr.core.saved_starts)
CONFIG_DEFAULTS_VERSION = 45

# The audit "config floor": each of these was a hardcoded prior the audit
# caught (or a peer of one). Value is the versioned default.
DEFAULTS: dict[str, Any] = {
    # watchdog / revival
    "zombie_strikes": 5,             # strikes before a re-dying session is archived
    # #138: a revival that died WITH its host (reboot, distro restart) costs
    # no strike, but repeated host deaths are capped so a revival that itself
    # takes the VM down (OOM) isn't revived forever. Judgment calls: 10
    # deaths is ~10-20 min of a 1-2 min crash loop; the counter clears once
    # a revival is seen alive 10 min after it started, so ordinary reboots
    # never add up. #190: the same window clears the revive-strike counter
    # (host_death_stable_seconds covers both) so an idle but healthy revival
    # doesn't carry strikes from unrelated incidents toward the give-up cap.
    "host_death_max_revivals": 10,
    "host_death_stable_seconds": 600,
    "watchdog_interval_seconds": 30, # how often the systemd timer sweeps for revivals
    # session operations
    "close_grace_seconds": 5,     # wait after a polite close before force
    # diagnostics
    "diagnose_lookback_boots": 1,  # how many prior boots to inspect
    "diagnose_event_cap": 50,      # max events returned per source
    "diagnose_line_cap": 200,      # max log lines scanned per source
    # #148: how many journal lines the host-event query may READ before
    # classifying. Distinct from diagnose_event_cap (what is shown): WSL2 replays
    # the kernel log into the journal on every distro restart, so one OOM kill
    # repeats ~5 lines x restarts. 5000 covers hundreds of restarts of a tight
    # pre-filter; it bounds memory, it is not a severity judgment.
    "diagnose_scan_cap": 5000,
    # #176: how far before the previous boot's LAST entry the two journald
    # `-g` scans (host events, system-manager starts) read. `-n` caps matches,
    # not lines read, so without a window a scan with few matches read the
    # whole boot: 27s on a 1 GB journal against a 5s guard, and the verdict
    # lost both sources. What the verdict reads is the lead-up to the host
    # going down — the OOM kills, the shutdown lines, a run of restarts — and
    # an hour holds that with room to spare while staying a small part of a
    # long boot. Widen it for a slow death; 0 scans the whole boot as before.
    "diagnose_window_minutes": 60,
    # #161: `crr logs` without --lines. A display size, not a severity judgment.
    "logs_default_lines": 200,
    "diagnose_macos_lookback": "1d",  # macOS `log show --last` window (no boot index on macOS)
    "diagnose_macos_timeout_seconds": 30,  # macOS `log show` is slow to start; own timeout
    "interop_timeout_seconds": 5,  # per external-command guard in diagnostics/probes
    # Tab spawning gets its OWN budget: launching a cold Windows Terminal is
    # nothing like a ps/tmux probe, and borrowing the 5s above produced false
    # "no tab" reports while the tab opened anyway (#53). Costs nothing warm —
    # the call returns in milliseconds and only a genuine cold start nears it.
    "tab_spawn_timeout_seconds": 30,
    # dashboard
    "dashboard_poll_seconds": 5,   # session-list poll cadence
    "version_check_seconds": 30,   # page self-heal version poll cadence
    "last_prompt_display_cap": 280,  # chars of last prompt shown on a card
    "host_allowlist_extras": [],   # extra Host values the dashboard accepts
    # tunnels (spec 2026-09-02): which provider fronts the dashboard.
    # "tailscale" | "cloudflare" | "none" — validated where consumed
    # (crr.core.tunnel), since Config only type-checks against defaults.
    "tunnel_provider": "tailscale",
    "cloudflare_tunnel_name": "",    # `cloudflared tunnel create <name>`
    "cloudflare_hostname": "",       # e.g. "crr.example.com" (DNS-routed)
    # retention
    "archive_retention_days": 14,  # gc drops archive records older than this
    # The opt-in SessionEnd hook (#170; crr.core.session_end). A recorded
    # deliberate end has to outlast any time the machine spends switched off
    # before the watchdog next looks, and is useless once the session it
    # closed has been archived; each new record and `crr gc` drop older ones.
    "session_end_keep_days": 30,
    # `crr hook session-end` logs one line per session end (which reason
    # Claude Code gave, and what crr did with it) to session_end_hook.log in
    # the state dir, cut back to its newest half past this size. 0 = no log.
    "session_end_log_max_bytes": 65536,
    # "Needs you" (crr.core.attention): the opt-in Notification hook records
    # that a session is waiting on the person. A record stops counting once
    # the session's transcript is written to later than the record plus this
    # margin: the answer produced a new line. The margin absorbs a transcript
    # write that lands in the same moment as the hook call (the two clocks
    # are the same host's, so there is no skew to cover). 0 = any later
    # write clears it.
    "attention_clear_margin_seconds": 2,
    # ...and once it is this old whatever the transcript says, so a record
    # whose session crr lost track of cannot say "waiting" for ever. A day
    # covers a prompt left overnight.
    "attention_max_age_hours": 24,
    # How long `crr web` trusts one read of Claude Code's settings file for
    # "is the Notification hook installed" before reading it again. The
    # answer changes only when someone runs `crr hooks`, and the sessions
    # poll runs every few seconds. 0 = read it on every poll.
    "attention_hook_check_seconds": 30,
    # `crr hook notification` logs one line per call (the notification type,
    # what crr did with it, whether a notification was sent) to
    # notification_hook.log in the state dir, cut back to its newest half
    # past this size. 0 = no log.
    "attention_log_max_bytes": 65536,
    # Phone notifications (crr.core.notify; off until `crr notify set`).
    # The longest the one HTTP request may take before it is given up. The
    # hook that makes it is stopped by Claude Code after
    # claude_hooks.NOTIFICATION_TIMEOUT_SECONDS, so this must end sooner.
    "notify_timeout_seconds": 5,
    # The least time between two notifications for the SAME session and the
    # SAME kind, counted from the last attempt whether or not it got through
    # (a server that is down is not retried in a loop). Claude Code may
    # report one wait more than once. 0 = never hold one back.
    "notify_min_interval_seconds": 60,
    # Which kinds of waiting send a notification. The card on the dashboard
    # shows all three regardless. `idle` is "Claude finished and nothing was
    # typed for about a minute", the most frequent of the three.
    "notify_permission": True,
    "notify_question": True,
    "notify_idle": True,
    # tab spawn (macOS/desktop): which terminal a visible reopen uses.
    # "auto" = $TERM_PROGRAM then a sensible default; or force one — macOS:
    # "terminal"/"iterm"; Linux: "gnome-terminal"/"konsole"/"kitty"/"wezterm"
    # (a named prior, not a magic default).
    "terminal": "auto",
    "wt_profile": "",  # Windows Terminal profile for a WSL reopen ("" = default)
    # tab handoff to the Windows tray app (#161; crr.core.tray_handoff). The
    # app runs in the interactive Windows session, where a tab it opens
    # reliably appears; crr's services do not.
    # How long the app waits after one `crr tray poll` before the next. crr
    # serves this to the app with every poll, so the app's pace and crr's
    # idea of a fresh heartbeat (below) cannot drift apart. 2s keeps a
    # reopened tab feeling immediate; each poll starts wsl.exe and crr.
    "tray_poll_interval_seconds": 2.0,
    # The app is alive while its last poll is at most this many intervals
    # old (5 x 2s = 10s). One poll takes a second or two on top of the
    # interval, so this rides out a couple of slow ones. Too generous only
    # costs a wait (the claim timeout) before the other tiers run. 0 = never
    # hand a tab to the app: the off switch for the tier.
    "tray_heartbeat_fresh_polls": 5,
    # How long a request may sit unclaimed before crr withdraws it and runs
    # the next tier. A live app claims within one poll cycle (about 3.5s);
    # 8s covers two.
    "tray_claim_timeout_seconds": 8.0,
    # Once the app has claimed a request: how long crr waits for its answer
    # before reporting "could not confirm" (it never opens a second tab).
    # The app gives wt.exe 15s and needs one more wsl.exe call to report.
    "tray_result_timeout_seconds": 30.0,
    # How often the waiting spawner re-reads the queue file.
    "tray_wait_step_seconds": 0.1,
    # restore prompt
    "rescue_prompt_timeout_seconds": 15,  # [Y/n] wait before defaulting to "not now"
    "rescue_auto_open": True,        # skip [Y/n] and auto-open tabs for restored sessions
    # dashboard port + service restart cadence (audit 2026-07-31, P5)
    "dashboard_port": 8377,        # `crr web`'s bind port; baked into systemd/launchd/schtasks units
    "web_restart_seconds": 2,      # systemd RestartSec for crr-web.service after a crash
    # page timing/caps injected into page.html at serve time (audit 2026-07-31, P5)
    "confirm_arm_seconds": 4,      # danger-button confirm-arm window before it disarms
    "notice_seconds": 3,           # transient notice banner display duration
    "reload_delay_ms": 800,        # delay before a stale-page self-heal reload
    "diag_error_display_cap": 20,  # max previous-boot error lines rendered client-side
    # (#37) Two more page priors, added after run 2 lifted the four above and
    # missed by nothing until the run-3 audit. `flash_ms` is how long a card
    # highlights after a search result jumps to it — long enough for the eye
    # to land on it, short enough not to linger as if it were a state.
    # `filter_debounce_ms` is the pause after the last keystroke before the
    # discoverable modal re-queries the server; that request enriches
    # transcripts, so firing it per keystroke is real work.
    "flash_ms": 1400,
    "filter_debounce_ms": 250,
    "longpress_ms": 500,             # duration of badge long-press before showing its explanation toast
    "longpress_move_px": 10,         # pixels of movement that cancels a pending badge long-press
    # Rows per page in the dashboard's discoverable modal. Enriching every
    # untracked transcript to render one page cost ~10s on a machine with a
    # few thousand of them, which is why the panel pages server-side at all.
    "discoverable_page_size": 20,
    # transcript scan bound (audit 2026-07-31, P5): a real model id always sits
    # within a few lines of the tail (measured on 3243 live transcripts:
    # p50=3, p99=37 lines back), but ~1 in 3 transcripts carry NO model at all
    # — so the model search stops here rather than reading a model-less
    # transcript in full on every poll. See transcript_source.read_tail_facts.
    "model_tail_lines": 200,
    # How far back past the last prompt to look for claude's preceding reply
    # (card "claude" line). Measured on real transcripts here: the reply sat
    # 4-65 records before the prompt, and the prompt itself up to ~124 from
    # the tail — 400 covers both with headroom, and an honest "" beyond it.
    "reply_tail_lines": 400,
    # How far into a transcript to look for the AUTHORITATIVE cwd its own
    # records carry (transcript_source.read_cwd). Observed: the cwd appears
    # within the first handful of records in every transcript seen — the
    # session-start/snapshot header lines don't carry it, the first real
    # turn does. Bounded so a cwd-less transcript is never read end to end.
    # Same shape as model_tail_lines / reply_tail_lines.
    "cwd_scan_lines": 200,
    # Every claude launch/resume/revival crr is involved in passes
    # `--remote-control <name>` (an explicit name — never a bare flag; see
    # the reviver/shim comments on why) so the session is always reachable
    # from Claude Code's mobile Remote Control. False disables it
    # everywhere at once (reviver.py + all three shims ask this key).
    "remote_control": True,
    # context-pressure badge (Slice A, F2; audit P5): fraction of a model's
    # context window at which a session is "tight" vs. expected to compact
    # on revive. Every window in MODEL_CONTEXT_WINDOWS is confirmed against
    # published model docs (each entry carries its source); a model NOT in
    # that map yields context_pressure "unknown" rather than borrowing a
    # number (#39). Corrected 2026-08-08 (#38): this comment used to say
    # "unverified for most models", which stopped being true when the map
    # was confirmed and contradicted context_pressure.py's own docstring.
    # See crr.core.context_pressure.pressure.
    "context_tight_fraction": 0.7,
    "context_compact_fraction": 1.0,
    # Bytes per token — the divisor behind the context estimate (#37). A
    # rough rule of thumb, NOT a tokenizer: it varies with content (code and
    # JSON pack denser than prose), so it is the single most load-bearing
    # assumption behind every compaction badge, and belongs here where it
    # can be seen and changed rather than buried in a `// 4`.
    "context_bytes_per_token": 4,
    # `crr recall` (Slice B, F1): query-scoped, capped transcript search — a
    # grep for your own history, not a transcript dump (never uncapped).
    "recall_match_cap": 10,     # max matches printed, most-recent-first (-n)
    # Max matches ONE session may contribute to a multi-session search. Found
    # live: a "dokploy" search returned 5 matches all from the newest (very
    # chatty) session, so the session actually being looked for never
    # appeared. Recency still orders results; this only stops one transcript
    # taking every slot. 0 = no per-session cap.
    "recall_per_session_cap": 2,
    "recall_snippet_cap": 500,  # chars of matched text shown per match
    # Backstop only: cap the cumulative transcript bytes one global recall
    # sweep may read. 0 = unlimited (the default). A raw-bytes prefilter
    # skips files that cannot match before any parsing, so a FULL sweep of
    # this author's 411 MB / 48-transcript corpus takes ~0.75s — a budget
    # small enough to matter would cost coverage (50 MB reached only 5 of
    # 48 transcripts here, hiding older sessions from search) for a saving
    # measured in fractions of a second. Raise above 0 only for a corpus
    # large enough that a full read is genuinely too slow.
    "recall_scan_byte_budget": 0,
    # Directory names whose transcripts are NOT the user's own conversations
    # and so never appear as "discoverable". Default: claude-mem's observer
    # sessions, which on a busy machine can be >98% of all transcripts.
    "discover_exclude_dirs": [".claude-mem"],
    # `crr adopt --takeover` (destructive: SIGTERMs a live process) — the
    # idle window + refusal timeout + poll cadence for the cli-owned wait
    # loop. See crr.core.takeover.ready_to_take_over. idle_window doubles
    # as a decision threshold, not just a "feels idle" gate: a transcript
    # quiet for less than this refuses fast as "still mid-turn", so the
    # window must exceed the longest expected no-write gap during ACTIVE
    # generation (extended thinking / a slow non-streaming API turn) or
    # it produces false "parked mid-turn" refusals — 20s is the safer
    # floor (12s measured too short against that gap).
    "takeover_idle_seconds": 20.0,       # transcript quiet + clean tail this long
    "takeover_max_wait_seconds": 180.0,  # give up (refuse, never kill) after this
    "takeover_poll_seconds": 2.0,        # wait-loop poll cadence
    # "New session" (crr.core.new_session): pick a folder from the dashboard
    # and start a fresh claude in it, in detached tmux. `new_session` is the
    # switch for the WEB surface only (the folder listing and the start
    # endpoint); `crr new` on the host itself is not gated by it. False
    # removes both endpoints, so the dashboard can neither list directories
    # nor start anything new.
    "new_session": True,
    # Subdirectories returned per listing. A node_modules-sized directory is
    # thousands of names nobody picks from on a phone; the payload says
    # `truncated` when this cut it short, and a typed path still reaches the
    # rest.
    "new_session_dir_cap": 500,
    # How many "recent folders" the picker offers: the working directories of
    # journaled and archived conversations, newest first.
    "new_session_suggest_cap": 8,
    # How long to wait after spawning before checking the tmux session is
    # still there. A `claude` missing from the service's PATH exits at once;
    # one second catches that without making every start feel slow. 0 skips
    # the check.
    "new_session_settle_seconds": 1.0,
    # Terminal and Chat views (crr.core.pane, crr.core.chat): see a session
    # crr holds in tmux, and type into it, from the dashboard.
    # `session_view` is the switch for the whole surface. False removes the
    # pane read, the chat read AND the input endpoint: nothing is typed into
    # a session the dashboard is not allowed to show.
    "session_view": True,
    # `session_input` is the switch for typing alone. Typing ALSO needs the
    # dashboard login to be enabled, whatever this says: that requirement is
    # not a setting. False leaves the two views read-only.
    "session_input": True,
    # Longest text one input request may carry, in characters. A long prompt
    # pasted on a phone fits; a megabyte posted by mistake does not.
    "session_input_max_chars": 10000,
    # When one request carries text AND a key (the chat composer's "send" is
    # text then Enter), crr pauses this long between the two, so the program
    # in the pane has taken the text in before the key arrives. 0 = no pause.
    "session_input_key_delay_seconds": 0.3,
    # Lines of tmux history returned above the pane's visible screen, so a
    # prompt's lead-up can be scrolled to. 0 = the visible screen only.
    "session_pane_scrollback_lines": 200,
    # Cap on the pane text one read returns, in characters; the newest text
    # is kept and the payload says `truncated` when this cut it.
    "session_pane_max_chars": 20000,
    # How often the page refreshes an open Terminal or Chat view. Each
    # refresh is one or two tmux calls (and, for Chat, a read of what the
    # transcript gained), only while a view is open.
    "session_view_poll_seconds": 2,
    # Chat: messages per response. A longer stretch is fetched in further
    # requests (the payload says `more`, and carries an `earlier` cursor).
    "session_chat_page_messages": 50,
    # Chat: cap on one message's text, in characters; the message is marked
    # `truncated` when cut. A pasted log can be megabytes.
    "session_chat_message_max_chars": 8000,
    # Chat: a tool call is shown as its name and one line of what it was
    # asked to do, never its full input or its result. This caps that line.
    "session_chat_tool_summary_chars": 160,
    # Reading a session (its terminal, its conversation, what changed in its
    # folder) needs the dashboard login: a passphrase set, and a request
    # that carries that login's session. true is the default because a
    # conversation and a diff are the contents of your work, not a status
    # line; before this key, only typing needed the login. false goes back
    # to that: on a dashboard opened without a login, anyone who can reach
    # it can read. Typing, a first prompt, cloning and uploading need the
    # login whatever this says.
    "session_view_requires_login": True,
    # The "what changed" view (`GET /api/changes`, `crr changes PID`; see
    # SECURITY.md): git's own answer about the folder a session runs in,
    # read-only. false removes the endpoint (404); `session_view = false`
    # removes it too.
    "session_changes": True,
    # The longest ONE read of the view may take, all its git commands
    # together, before git is stopped and the view says it could not tell.
    # A status of a very large repository on a cold disk takes seconds; a
    # request that holds a phone's spinner longer than this is not worth
    # waiting for.
    "session_changes_timeout_seconds": 10,
    # The most changed files one read lists; the payload says
    # `files_truncated` when there were more. 200 is already more than a
    # phone shows without a long scroll.
    "session_changes_max_files": 200,
    # The most bytes of diff one read returns, staged and unstaged
    # together; each says `truncated` when it was cut. 256 KiB is several
    # thousand changed lines, and a response a phone on a slow link still
    # loads in a few seconds.
    "session_changes_max_diff_bytes": 262144,
    # Sending a file from the dashboard into a session's folder (`POST
    # /api/upload`; see SECURITY.md): the file is written to
    # `.crr-uploads/` inside the folder the session runs in, and nothing is
    # typed. It needs the dashboard login whatever this says. false removes
    # the endpoint (404); `session_view = false` removes it too.
    "session_upload": True,
    # The largest file one upload may be. Refused from the request's
    # Content-Length, before any of it is read. 10 MiB holds a phone
    # screenshot or photo and most PDFs; the file is held in memory while
    # it is written, which is why this cannot be set without limit.
    "upload_max_bytes": 10 * 1024 * 1024,
    # How long an upload may send nothing before crr gives up on it and
    # writes no file. A phone that loses its signal mid-upload never closes
    # the connection; without this the request would wait for good.
    "upload_idle_timeout_seconds": 30,
    # The most bytes the dashboard reads as the body of any request other
    # than an upload; a longer one is refused (413) from its Content-Length
    # without being read. Every other request is a small JSON object: the
    # largest the page sends is a message typed into a session
    # (`session_input_max_chars`, 10000 characters, at most 12 bytes each
    # once JSON-escaped, so about 120 KiB). 1 MiB leaves that an eightfold
    # margin; raise it together with `session_input_max_chars` if you raise
    # that a long way.
    "request_body_max_bytes": 1024 * 1024,
    # The most UTF-8 bytes a first prompt may be (`POST /api/new-session`'s
    # `prompt`, `crr new --prompt`). Bytes, not characters: the prompt is one
    # word of a tmux command, and tmux refuses a command over 16 KiB
    # (measured on 3.4: a 16,000-byte word started, 16,300 did not). 8000
    # is several screens of typed text and leaves half of that limit for the
    # folder path and the rest of the line.
    "new_session_prompt_max_bytes": 8000,
    # How many sessions STARTED by New session or `crr new` may be running
    # at once; one more is refused until one ends. Each is a `claude` process
    # (several hundred MB) that anyone who can use the dashboard can start
    # with one request, so this is the bound on that. Counted from the
    # journal's `origin` mark and tmux's live list; sessions you started in a
    # terminal, adopted or revived are never counted. 8 is more than a person
    # drives from a phone at once and small enough to be safe on a laptop.
    # 0 = no limit.
    "new_session_max_live": 8,
    # How many folders the picker lets you pin (`POST /api/pins`; stored in
    # pinned_folders.json in the state dir). Pins are a short row of the
    # places you start in most, shown above the listing on a phone: 20 is
    # already more than fits without scrolling. Pins made before the cap was
    # lowered stay listed; only a new pin is refused.
    "new_session_pin_cap": 20,
    # Cloning a repository into a new folder from the picker (`POST
    # /api/clone`; see SECURITY.md). It makes the host run `git clone`
    # against an address the request names, so it also needs the dashboard
    # login to be on, whatever this says. false removes the endpoint (503)
    # and leaves the rest of New session as it is.
    "new_session_clone": True,
    # The longest one clone may run before crr stops git and removes the
    # partial folder. The request stays open while it runs, so the default
    # sits under the 100 s at which a reverse proxy such as Cloudflare gives
    # up on a response; raise it for large repositories on a direct or
    # tailnet connection. There is no "no limit": a clone that never ends
    # would hold the one clone slot for good.
    "new_session_clone_timeout_seconds": 90,
    # When git fails, how many characters from the END of what it wrote are
    # shown with the refusal (as one line, control characters removed).
    # Enough for git's own last line ("fatal: repository '...' not found");
    # a remote server chooses part of that text, so it is kept short.
    # 0 = show nothing from git.
    "new_session_clone_error_chars": 300,
    # Saved starts (crr.core.saved_starts; `GET`/`POST /api/saved-starts`,
    # `crr starts`): a folder and an optional first prompt kept under a name
    # in saved_starts.json in the state dir. Off with `new_session = false`.
    # How many may be saved. They are a short list of things you start
    # often, shown as buttons on a phone, and each may hold a prompt of
    # new_session_prompt_max_bytes, so this also bounds the file. Ones saved
    # before the cap was lowered stay listed; only a new one is refused.
    "saved_starts_max": 20,
    # The longest name, in characters. It is a button label: 80 is more than
    # fits on one line of a phone and short enough to read in a list.
    "saved_start_name_max_chars": 80,
    # A saved start can be given ONE time at which the watchdog starts it
    # unattended. If the watchdog first sees it more than this many minutes
    # after that time (the machine was off or asleep, or something stopped
    # it: no tmux, an expired Claude login, the session limit), it is marked
    # missed and NOT run: a prompt written for 05:30 is not wanted at noon,
    # when you may be at the keyboard. An hour rides out a slow resume from
    # sleep or a reauth; raise it if "late" is still useful to you. There is
    # no 0: every pass is a few seconds late, so 0 would miss every start.
    "saved_start_late_grace_minutes": 60,
    # Dropped-Remote-Control watchdog (spec 2026-08-09, Phases 1-3). Detects
    # a session whose mobile Remote Control link has gone down, by reading
    # Claude Code's OWN per-process `bridgeSessionId` state file — see
    # crr.adapters.session_state and crr.core.reachability. (It used to count
    # transcript records since the newest `bridge-session` marker; that
    # needed a median of 8 minutes of ACTIVE work to fire and never fired at
    # all on an idle session, which is the case the feature exists for.)
    # False turns off detection, the card badge, AND the per-poll cost, not
    # just the watchdog's kick step: cli._reachability_by_sid skips both the
    # `~/.claude/sessions` scan and the process-table snapshot, which reads
    # as an honest "unknown" card state (#33 — never a positive claim about
    # a session nothing looked at). The kick step (cli._kick_dropped_bridges)
    # also gates on this directly.
    "remote_control_watch": True,
    "remote_control_autokick": True,   # GLOBAL hard switch for auto-kicking a dropped session (consumed from Slice 2's watchdog step)
    # Watchdog restart-loop guards (review fix-wave 2026-08-07, FIX 1 —
    # CRITICAL). Without these, a failed reconnect (host briefly offline,
    # auth expired, Remote Control unavailable) re-qualifies for a kick on
    # every 30s `crr revive` pass forever: a kick does not itself advance
    # the bridge marker, and the session stays LIVE at a clean turn
    # boundary, so every guard clears again next pass. See
    # crr.core.bridge_kicks for the per-sid history this reads/writes.
    "bridge_kick_cooldown_seconds": 600,  # never re-kick the same sid within this many seconds
    "bridge_kick_max_attempts": 3,        # consecutive attempts before giving up; resets only on a confirmed "ok"
    # `crr doctor`'s `autokick coverage` line (#179): the share of LIVE
    # sessions reading Remote Control `unknown` ABOVE which doctor warns that
    # autokick is blind to most of them (`unknown` is the one reading it
    # never acts on). A judgment call: 0.5 is a plain majority, so 5 of 7
    # warns and 2 of 4 does not. It changes the warning only; what autokick
    # restarts is untouched.
    "remote_control_unknown_warn_fraction": 0.5,
    # Power blocking (spec 2026-08-12). "off" | "sleep" | "sleep+shutdown".
    # "sleep" means AUTOMATIC/idle sleep only — lid close is never blocked
    # on any platform, which is a hard requirement, not a default.
    "power_block": "off",
    # A forgotten session must not flatten an unplugged laptop.
    "power_block_requires_ac": True,
    # Belt-and-braces against a holder that outlives crr and blocks
    # restarts with nothing left to explain why.
    "power_block_max_hours": 12,
    "power_poll_seconds": 30,        # how often crr-awake re-decides
    # How many missed polls before the awake loop's cross-process state
    # file (fix round 1, 2026-08-13) is read as UNKNOWN rather than
    # trusted. A judgment call, not a measurement: 3 misses tolerates one
    # slow poll without flapping to "unknown" on every run of `crr power`,
    # while still catching a genuinely wedged loop within a few intervals.
    "power_state_max_age_multiplier": 3,
    # Windows Update hardening (spec 2026-08-12). Active hours are the window
    # in which Windows will NOT auto-restart; it may wrap midnight and
    # Windows caps the span at 18 hours (crr.core.harden.MAX_ACTIVE_HOURS_SPAN).
    # 08:00-02:00 is the maximum span anchored on a late working day, chosen
    # because sessions that run past midnight are exactly the ones a forced
    # restart destroys.
    "harden_active_hours_start": 8,
    "harden_active_hours_end": 2,
    # How far back to look for restarts when reporting whether hardening held.
    "harden_restart_lookback_days": 14,
    # reachable-at-boot (spec 2026-08-14). The window, in seconds, within which
    # the control surface coming up after MACHINE boot counts as "headless"
    # rather than "only at login". Generous slack for a slow cold boot; the
    # measured real gap on the reference host was 39s.
    "boot_headless_window_seconds": 300,
    # Which Tailscale account the boot task re-selects. Empty means "whatever
    # is active at install time" — crr never silently picks a tailnet.
    "boot_preferred_tailnet": "",
    # How soon the WSL holder task (crr-wsl-boot) restarts after the distro
    # dies without Windows rebooting (#138). A judgment call: 1 minute is
    # the Task Scheduler minimum and each repeat is a no-op while the
    # holder runs; longer only widens the window in which WSL's ~15s idle
    # shutdown can kill the distro under revived sessions.
    "boot_holder_rearm_minutes": 1,
    # WSL self-repair (#196): a root timer that re-registers WSLInterop and
    # remounts a dead DrvFs drive in systemd's mount namespace. How often it
    # checks: a dead C: hides every Windows launcher from crr-web, so 5
    # minutes bounds that outage, and a healthy run is a few stats.
    "wsl_repair_interval_seconds": 300,
    # The service's TimeoutStartSec: a backstop for a wedged run (the next
    # timer run retries). Each step inside a run is bounded on its own, and
    # this outlasts two drives each needing a full remount.
    "wsl_repair_run_timeout_seconds": 180,
    # The program's own waits. Fixed: it imports nothing from crr, so these
    # pin its STAT_TIMEOUT_SECONDS / COMMAND_TIMEOUT_SECONDS (tests check).
    # A healthy stat answers in milliseconds; one silent for 5s is logged and
    # left for the next run. umount/mount get 30s: a cold DrvFs mount asks
    # the Windows host for the drive.
    "wsl_repair_stat_timeout_seconds": 5,
    "wsl_repair_command_timeout_seconds": 30,
    # launcher (Phase 3)
    "launcher_tag": "tag:crr",
    # dashboard reauth (Task 5): how long the reauth modal shows "Login
    # refreshed!" before auto-closing, once a poll reports auth_state back
    # to "valid". Same family as flash_ms — long enough to read, short
    # enough not to linger as if it were a state.
    "reauth_success_display_ms": 2000,
    # dashboard reauth (#94): how long a reauth started from the dashboard
    # may sit with no activity (its start, or a submitted code) before
    # `crr web` gives it up — closes the crr-reauth tmux pane and lets a
    # new one start. Ten minutes covers a sign-in with a password manager
    # and a second factor on a phone; a flow older than that has been left.
    # Checked on dashboard polls and when a new reauth is asked for, so it
    # is a floor, not an alarm. 0 = never give up (the pre-v33 behaviour).
    "reauth_timeout_seconds": 600,
    # keychain-blind reauth (spec 2026-09-17): budget for the
    # `claude auth status --json` fallback probe. It gets its OWN key
    # rather than borrowing interop_timeout_seconds for the same reason
    # tab_spawn_timeout_seconds does — this spawns node, which is nothing
    # like a ps/tmux read, and a 5s borrow produced a probe that timed out
    # on a cold start and reported "could not tell" on a host that knew
    # the answer. It sits on the poll path, so it is still bounded.
    "claude_auth_probe_timeout_seconds": 15,
    # dashboard login (spec 2026-08-26): how long a login session cookie
    # stays valid. 720 hours = 30 days. Changing this does not invalidate
    # existing sessions — it only affects the Max-Age on NEW cookies and
    # the server-side expiry check.
    "dashboard_session_hours": 720,
}


# What makes a changed setting take effect. The tray app reads this to tell
# the user what to do after a change:
#   live              nothing: every reader loads config afresh (each crr
#                     command, each watchdog pass, each keep-awake poll)
#   restart-web       restart the dashboard: `crr web` loads config once at
#                     startup and its request closures keep that object
#   restart-awake     restart keep-awake: `crr awake` builds its power holder
#                     once at startup
#   reinstall         reinstall the units: the value is baked into the
#                     systemd/launchd/Scheduled Task definitions
#   windows-installer rerun a Windows installer: some installer bakes the key
#                     in (it needs elevation or asks questions). A boot_ or
#                     harden_ prefix alone does not qualify a key
#   fixed             crr reads no Config for this key (it is an import-time
#                     injectable prior), so setting it has no effect
# A key read in several places gets the strongest kind any reader needs, in
# this order: windows-installer > reinstall > restart-web > restart-awake >
# live. fixed is outside that order: a key is fixed only when NO reader takes
# it from a Config. Every DEFAULTS key must be listed here: a new key fails
# tests/test_config.py::test_every_config_key_has_an_apply_rule until it gets
# a rule, so a setting can never reach the tray with no answer.
APPLY_KINDS = contracts.CONFIG_APPLY_KINDS

APPLY_RULES: dict[str, str] = {
    # --- windows-installer: keys an installer bakes in ----------------------
    "boot_preferred_tailnet": "windows-installer",
    "boot_holder_rearm_minutes": "windows-installer",
    "harden_active_hours_start": "windows-installer",
    "harden_active_hours_end": "windows-installer",
    # --- reinstall: baked into the service definitions ---------------------
    "dashboard_port": "reinstall",
    "watchdog_interval_seconds": "reinstall",
    "web_restart_seconds": "reinstall",
    # Baked into the root units by `crr wsl-repair --install` (#196).
    "wsl_repair_interval_seconds": "reinstall",
    "wsl_repair_run_timeout_seconds": "reinstall",
    # --- restart-awake: `crr awake` builds its holder once ------------------
    "power_block_max_hours": "restart-awake",
    # --- restart-web: read by `crr web` from the config it loads once -------
    "zombie_strikes": "restart-web",
    "close_grace_seconds": "restart-web",
    "interop_timeout_seconds": "restart-web",
    "tab_spawn_timeout_seconds": "restart-web",
    "diagnose_lookback_boots": "restart-web",
    "diagnose_event_cap": "restart-web",
    "diagnose_line_cap": "restart-web",
    "diagnose_scan_cap": "restart-web",
    "diagnose_window_minutes": "restart-web",
    "diagnose_macos_lookback": "restart-web",
    "diagnose_macos_timeout_seconds": "restart-web",
    "dashboard_poll_seconds": "restart-web",
    "version_check_seconds": "restart-web",
    "last_prompt_display_cap": "restart-web",
    "host_allowlist_extras": "restart-web",
    "terminal": "restart-web",
    "wt_profile": "restart-web",
    # The dashboard builds its tab spawner from the config it loaded at
    # startup; `crr tray poll` and the watchdog read these afresh.
    "tray_poll_interval_seconds": "restart-web",
    "tray_heartbeat_fresh_polls": "restart-web",
    "tray_claim_timeout_seconds": "restart-web",
    "tray_result_timeout_seconds": "restart-web",
    "tray_wait_step_seconds": "restart-web",
    "confirm_arm_seconds": "restart-web",
    "notice_seconds": "restart-web",
    "reload_delay_ms": "restart-web",
    "diag_error_display_cap": "restart-web",
    "flash_ms": "restart-web",
    "filter_debounce_ms": "restart-web",
    "longpress_ms": "restart-web",
    "longpress_move_px": "restart-web",
    "model_tail_lines": "restart-web",
    "remote_control": "restart-web",
    "context_tight_fraction": "restart-web",
    "context_compact_fraction": "restart-web",
    "recall_match_cap": "restart-web",
    "recall_per_session_cap": "restart-web",
    "recall_snippet_cap": "restart-web",
    "recall_scan_byte_budget": "restart-web",
    "takeover_idle_seconds": "restart-web",
    "takeover_poll_seconds": "restart-web",
    "new_session": "restart-web",
    "new_session_dir_cap": "restart-web",
    "new_session_suggest_cap": "restart-web",
    "new_session_settle_seconds": "restart-web",
    "session_view": "restart-web",
    "session_input": "restart-web",
    "session_input_max_chars": "restart-web",
    "session_input_key_delay_seconds": "restart-web",
    "session_pane_scrollback_lines": "restart-web",
    "session_pane_max_chars": "restart-web",
    "session_view_poll_seconds": "restart-web",
    "session_chat_page_messages": "restart-web",
    "session_chat_message_max_chars": "restart-web",
    "session_chat_tool_summary_chars": "restart-web",
    "session_view_requires_login": "restart-web",
    "session_changes": "restart-web",
    # Also read afresh by `crr changes`; the dashboard is the reader that
    # needs the restart.
    "session_changes_timeout_seconds": "restart-web",
    "session_changes_max_files": "restart-web",
    "session_changes_max_diff_bytes": "restart-web",
    "session_upload": "restart-web",
    "upload_max_bytes": "restart-web",
    "upload_idle_timeout_seconds": "restart-web",
    "request_body_max_bytes": "restart-web",
    "new_session_prompt_max_bytes": "restart-web",
    "new_session_max_live": "restart-web",
    "new_session_pin_cap": "restart-web",
    "new_session_clone": "restart-web",
    "new_session_clone_timeout_seconds": "restart-web",
    "new_session_clone_error_chars": "restart-web",
    # The watchdog reads the grace afresh on every pass, but the dashboard
    # shows all three from the config it loaded at startup.
    "saved_starts_max": "restart-web",
    "saved_start_name_max_chars": "restart-web",
    "saved_start_late_grace_minutes": "restart-web",
    "remote_control_watch": "restart-web",
    "launcher_tag": "restart-web",
    "reauth_success_display_ms": "restart-web",
    "reauth_timeout_seconds": "restart-web",
    "claude_auth_probe_timeout_seconds": "restart-web",
    "dashboard_session_hours": "restart-web",
    # "Needs you": the sessions poll applies the clearing rule and reads the
    # hook's status. (`crr status` and the watchdog read them afresh.)
    "attention_clear_margin_seconds": "restart-web",
    "attention_max_age_hours": "restart-web",
    "attention_hook_check_seconds": "restart-web",
    # --- live: every reader loads config afresh ------------------------------
    # The five dashboard-owned keys. These rules describe a change made through
    # `crr config set`, which routes them to the dashboard's own stores
    # (settings.json, exclusions.json) and not to config.toml. Every reader
    # re-reads those stores on each call (watchdog pass, dashboard poll or
    # request, discovery, recall, tunnel command), so no restart is needed. The
    # config.toml baseline of the same keys is read once by `crr web`, but
    # `crr config set` never writes it.
    "remote_control_autokick": "live",
    "tunnel_provider": "live",
    "cloudflare_tunnel_name": "live",
    "cloudflare_hostname": "live",
    "discover_exclude_dirs": "live",
    "host_death_max_revivals": "live",
    "host_death_stable_seconds": "live",
    "archive_retention_days": "live",
    "session_end_keep_days": "live",
    "session_end_log_max_bytes": "live",
    # Read by `crr hook notification`, a new process for every call.
    "attention_log_max_bytes": "live",
    "notify_timeout_seconds": "live",
    "notify_min_interval_seconds": "live",
    "notify_permission": "live",
    "notify_question": "live",
    "notify_idle": "live",
    "rescue_prompt_timeout_seconds": "live",
    "logs_default_lines": "live",
    "rescue_auto_open": "live",
    "takeover_max_wait_seconds": "live",
    # Diagnostic thresholds read fresh by doctor / reachable-at-boot / harden;
    # no installer bakes them in.
    "boot_headless_window_seconds": "live",
    "harden_restart_lookback_days": "live",
    "bridge_kick_cooldown_seconds": "live",
    "bridge_kick_max_attempts": "live",
    "remote_control_unknown_warn_fraction": "live",   # read by `crr doctor` only
    # `crr awake` re-reads config after every poll, so these need no restart.
    "power_block": "live",
    "power_block_requires_ac": "live",
    "power_poll_seconds": "live",
    "power_state_max_age_multiplier": "live",
    # --- fixed: import-time injectable priors (#37), read from DEFAULTS and
    # never from a Config (web.DISCOVERABLE_PAGE,
    # transcript_source.REPLY_TAIL_LINES / CWD_SCAN_LINES, the
    # context_pressure default), so setting them has no effect.
    "discoverable_page_size": "fixed",
    "reply_tail_lines": "fixed",
    "cwd_scan_lines": "fixed",
    "context_bytes_per_token": "fixed",
    # Constants in the root program's own source (#196), which reads no
    # config; tests pin them to these defaults.
    "wsl_repair_stat_timeout_seconds": "fixed",
    "wsl_repair_command_timeout_seconds": "fixed",
}


class Bounds(NamedTuple):
    """The values a numeric setting accepts: ``min <= value <= max``, plus 0
    when ``zero_ok``. ``min`` is the smallest accepted value OTHER than 0 and
    is always above 0 (no setting means a negative number), so whether 0 is
    legal is a separate, explicit answer for every key."""

    min: int | float
    max: int | float
    zero_ok: bool


# Ceilings. A range here refuses a value that CANNOT work (#183), never one
# that is merely unwise, so each ceiling is a limit something really has.
#
# Seconds: the largest whole number of seconds that still fits a signed
# 32-bit count of milliseconds (24.8 days). The page multiplies its seconds
# settings by 1000 for setTimeout/setInterval, which fire at once past that
# limit; .NET waits take the same Int32; and it is under the largest timeout
# Python's own waits accept on every platform (threading.TIMEOUT_MAX).
_MAX_SECONDS = 2_147_483
_MAX_MS = 2_147_483_647      # the same limit, for settings already in ms
# Counts and caps: a signed 32-bit int, which is what `journalctl -n` and a
# PowerShell [int] parse.
_MAX_COUNT = 2_147_483_647
# Bytes outgrow 32 bits (2 GiB); this is the largest whole number JSON
# carries exactly (2**53 - 1), so the tray reads back what was set.
_MAX_BYTES = 9_007_199_254_740_991
# Days: a century. `now - timedelta(days=N)` overflows datetime around
# N = 740,000, and this is far inside that.
_MAX_DAYS = 36_500
# Float settings: a smallest step above 0. Below a hundredth of a second a
# wait is a busy loop; below a hundredth, a fraction of the context window
# marks every session.
_MIN_FLOAT = 0.01


def _seconds(zero_ok: bool = False) -> Bounds:
    return Bounds(1, _MAX_SECONDS, zero_ok)


def _float_seconds(zero_ok: bool = False) -> Bounds:
    return Bounds(_MIN_FLOAT, float(_MAX_SECONDS), zero_ok)


def _ms(zero_ok: bool = False) -> Bounds:
    return Bounds(1, _MAX_MS, zero_ok)


def _count(zero_ok: bool = False) -> Bounds:
    return Bounds(1, _MAX_COUNT, zero_ok)


# The range of every numeric DEFAULTS key, enforced by ``check_value`` (so
# config.toml, the overlay and `crr config set` refuse the same values) and
# reported by `crr config --effective --json`. Every int and float key must
# be listed: a new one fails
# tests/test_config.py::test_every_numeric_key_has_bounds_and_nothing_else_does
# until it gets a range, and every default must sit inside its own.
#
# 0 is legal only where the code that reads the key gives 0 a meaning; the
# comment on each such key says what. Everywhere else 0 breaks the mechanism
# (a timeout that expires at once, a cap that shows nothing, a division).
BOUNDS: dict[str, Bounds] = {
    # --- watchdog / revival --------------------------------------------------
    # 0 strikes (or 0 host deaths) archives every session at its first death
    # and revives nothing.
    "zombie_strikes": _count(),
    "host_death_max_revivals": _count(),
    # A 0s window counts every revival as stable on sight, which clears both
    # counters and so disables both caps.
    "host_death_stable_seconds": _seconds(),
    "watchdog_interval_seconds": _seconds(),     # a systemd timer period
    "bridge_kick_max_attempts": _count(),        # remote_control_autokick is the off switch
    # 0 = no cooldown; bridge_kick_max_attempts still bounds the kicks.
    "bridge_kick_cooldown_seconds": _seconds(zero_ok=True),
    # A share of the live sessions, so nothing can exceed 1, and at 1 doctor
    # never warns. 0 = warn as soon as one live session reads unknown.
    "remote_control_unknown_warn_fraction": Bounds(_MIN_FLOAT, 1.0, True),
    # --- session operations ---------------------------------------------------
    "close_grace_seconds": _seconds(zero_ok=True),   # 0 = force at once
    # 0 gives "quiet for 0s" on the first poll, so the wait loop never waits
    # and a session that is mid-turn is refused at once.
    "takeover_idle_seconds": _float_seconds(),
    # 0 = do not wait: take over only a session that is idle right now.
    "takeover_max_wait_seconds": _float_seconds(zero_ok=True),
    "takeover_poll_seconds": _float_seconds(),       # 0 is a busy loop
    "new_session_dir_cap": _count(),
    "new_session_suggest_cap": _count(zero_ok=True),            # 0 = offer no recent folders
    "new_session_settle_seconds": _float_seconds(zero_ok=True), # 0 = skip the check
    # Terminal and Chat views. A cap of 0 shows (or accepts) nothing.
    "session_input_max_chars": _count(),
    "session_input_key_delay_seconds": _float_seconds(zero_ok=True),  # 0 = no pause
    "session_pane_scrollback_lines": _count(zero_ok=True),            # 0 = screen only
    "session_pane_max_chars": _count(),
    "session_view_poll_seconds": _seconds(),         # the page polls; 0 is a busy loop
    "session_chat_page_messages": _count(),
    "session_chat_message_max_chars": _count(),
    "session_chat_tool_summary_chars": _count(),
    # The "what changed" view. Seven short git commands share the timeout:
    # under a second nothing finishes on a cold disk, and past two minutes
    # every proxy in front of the dashboard has given up on the response.
    "session_changes_timeout_seconds": Bounds(1, 120, False),
    # 0 files would list nothing and call every repository truncated.
    "session_changes_max_files": Bounds(1, 5000, False),
    # Under 1 KiB not even one file's header and hunk fit; 8 MiB of text is
    # past what a phone's browser renders in one element.
    "session_changes_max_diff_bytes": Bounds(1024, 8 * 1024 * 1024, False),
    # An upload is held in memory while it is written, so the ceiling is a
    # memory bound: 100 MiB. 0 would refuse every file; `session_upload`
    # is the off switch.
    "upload_max_bytes": Bounds(1, 100 * 1024 * 1024, False),
    # 0 would give up on every upload before its first byte.
    "upload_idle_timeout_seconds": Bounds(1, 3600, False),
    # Below 64 KiB the page's own requests (a typed message, the settings)
    # can be refused; 64 MiB is already far more than any of them.
    "request_body_max_bytes": Bounds(64 * 1024, 64 * 1024 * 1024, False),
    # tmux refuses a command over 16 KiB. The longest folder path takes 4096
    # of that and the rest of the line (tmux's own words, the exit hook, the
    # session id, the Remote Control name) stays under 1024.
    "new_session_prompt_max_bytes": Bounds(1, 16384 - 4096 - 1024, False),
    "new_session_max_live": _count(zero_ok=True),               # 0 = no limit
    "new_session_pin_cap": _count(),
    # 5 s is the least that could finish a small clone; an hour is far past
    # any clone worth starting from a phone.
    "new_session_clone_timeout_seconds": Bounds(5, 3600, False),
    "new_session_clone_error_chars": Bounds(1, 2000, True),     # 0 = nothing from git
    # Saved starts. 0 would refuse every save (`new_session = false` is the
    # off switch), allow no name, and mark every scheduled start missed (a
    # watchdog pass is always a few seconds after the time). A century of
    # minutes at most, as for diagnose_window_minutes.
    "saved_starts_max": _count(),
    "saved_start_name_max_chars": _count(),
    "saved_start_late_grace_minutes": Bounds(1, _MAX_DAYS * 1440, False),
    "rescue_prompt_timeout_seconds": _seconds(),     # rescue_auto_open skips the prompt
    # 0 = never give up on an abandoned reauth (#94).
    "reauth_timeout_seconds": _seconds(zero_ok=True),
    # --- timeouts: 0 expires before the command can answer -------------------
    "interop_timeout_seconds": _seconds(),
    "tab_spawn_timeout_seconds": _seconds(),
    "diagnose_macos_timeout_seconds": _seconds(),
    "claude_auth_probe_timeout_seconds": _seconds(),
    "wsl_repair_stat_timeout_seconds": _seconds(),
    "wsl_repair_command_timeout_seconds": _seconds(),
    # Not zero_ok: systemd reads TimeoutStartSec=0 as "no timeout at all",
    # the opposite of what a 0 here would look like it asks for.
    "wsl_repair_run_timeout_seconds": _seconds(),
    "wsl_repair_interval_seconds": _seconds(),
    # --- tab handoff to the tray app (#161) ----------------------------------
    # The app will not poll more often than twice a second (each poll starts
    # wsl.exe and crr), so a smaller interval would only shrink what counts
    # as a fresh heartbeat until none ever is.
    "tray_poll_interval_seconds": Bounds(0.5, float(_MAX_SECONDS), False),
    "tray_heartbeat_fresh_polls": _count(zero_ok=True),   # 0 = the tier is off
    # 0 withdraws the request before the app can poll; 0 gives up on a
    # claimed request before the app can answer.
    "tray_claim_timeout_seconds": _float_seconds(),
    "tray_result_timeout_seconds": _float_seconds(),
    "tray_wait_step_seconds": _float_seconds(),           # 0 is a busy loop
    # --- diagnostics / logs ---------------------------------------------------
    # `journalctl -b -0` is the CURRENT boot, which the payload would then
    # report as the previous one.
    "diagnose_lookback_boots": _count(),
    "diagnose_event_cap": _count(),
    "diagnose_line_cap": _count(),
    "diagnose_scan_cap": _count(),
    # 0 = no window: scan the whole boot. A century of minutes at most.
    "diagnose_window_minutes": Bounds(1, _MAX_DAYS * 1440, True),
    "logs_default_lines": _count(),
    # --- dashboard ------------------------------------------------------------
    "dashboard_port": Bounds(1, 65535, False),       # a TCP port; 0 is "any port"
    "web_restart_seconds": _seconds(zero_ok=True),   # RestartSec=0: restart at once
    "dashboard_poll_seconds": _seconds(),            # 0 polls without pause
    "version_check_seconds": _seconds(),
    # A cookie that lives 0 hours is expired when it is issued. A century.
    "dashboard_session_hours": Bounds(1, 876_000, False),
    "confirm_arm_seconds": _seconds(),   # 0 disarms before the confirming click
    "notice_seconds": _seconds(),        # 0 hides every notice as it appears
    # Page delays a 0 simply removes.
    "reload_delay_ms": _ms(zero_ok=True),
    "flash_ms": _ms(zero_ok=True),
    "filter_debounce_ms": _ms(zero_ok=True),
    "reauth_success_display_ms": _ms(zero_ok=True),
    "longpress_ms": _ms(zero_ok=True),
    "longpress_move_px": _count(zero_ok=True),   # 0 = any movement cancels
    # Display caps. 0 shows nothing, and a tail cap of 0 shows everything
    # (`text[-0:]`).
    "last_prompt_display_cap": _count(),
    "diag_error_display_cap": _count(),
    "discoverable_page_size": _count(),
    # --- transcript reading ---------------------------------------------------
    "model_tail_lines": _count(),
    "reply_tail_lines": _count(),
    "cwd_scan_lines": _count(),
    # The estimate is rough, so a fraction above 1 is legal; 0 marks every
    # session.
    "context_tight_fraction": Bounds(_MIN_FLOAT, 100.0, False),
    "context_compact_fraction": Bounds(_MIN_FLOAT, 100.0, False),
    "context_bytes_per_token": _count(),         # a divisor
    "recall_match_cap": _count(),
    "recall_snippet_cap": _count(),
    "recall_per_session_cap": _count(zero_ok=True),              # 0 = no per-session cap
    "recall_scan_byte_budget": Bounds(1, _MAX_BYTES, True),      # 0 = unlimited
    # --- retention ------------------------------------------------------------
    "archive_retention_days": Bounds(1, _MAX_DAYS, True),   # 0 = keep no archive
    # 0 days would drop each record as it is written: the hook would do nothing.
    "session_end_keep_days": Bounds(1, _MAX_DAYS, False),
    # Under 1 KiB the newest half holds only a handful of lines. 0 = no log.
    "session_end_log_max_bytes": Bounds(1024, _MAX_BYTES, True),
    # --- "needs you" and notifications ------------------------------------------
    "attention_clear_margin_seconds": _seconds(zero_ok=True),   # 0 = any later write clears
    # 0 hours expires each record as it is written. A century of hours.
    "attention_max_age_hours": Bounds(1, _MAX_DAYS * 24, False),
    "attention_hook_check_seconds": _seconds(zero_ok=True),     # 0 = read on every poll
    "attention_log_max_bytes": Bounds(1024, _MAX_BYTES, True),  # 0 = no log
    # Claude Code stops the hook after 30 s
    # (claude_hooks.NOTIFICATION_TIMEOUT_SECONDS; a test ties the two), and
    # the request has to end, and be logged, before that.
    "notify_timeout_seconds": Bounds(1, 20, False),
    "notify_min_interval_seconds": _seconds(zero_ok=True),      # 0 = never hold one back
    # --- power ----------------------------------------------------------------
    # power_block "off" is the off switch; 0 hours releases the hold as it is
    # taken. 596 hours is the longest wait the Windows holder's Int32
    # millisecond timer can carry.
    "power_block_max_hours": Bounds(1, 596, False),
    "power_poll_seconds": _seconds(),            # 0 is a busy loop
    "power_state_max_age_multiplier": _count(),  # 0 reads every report as stale
    # --- Windows --------------------------------------------------------------
    "harden_active_hours_start": Bounds(1, 23, True),   # an hour of the day; 0 = midnight
    "harden_active_hours_end": Bounds(1, 23, True),
    "harden_restart_lookback_days": Bounds(1, _MAX_DAYS, False),
    "boot_headless_window_seconds": _seconds(),
    # Task Scheduler repeats a trigger no faster than every minute and no
    # slower than every 31 days.
    "boot_holder_rearm_minutes": Bounds(1, 44_640, False),
}


def _range_text(bounds: Bounds) -> str:
    if bounds.zero_ok and bounds.min == 1 and isinstance(bounds.min, int):
        return f"between 0 and {bounds.max}"
    span = f"between {bounds.min} and {bounds.max}"
    return f"0, or {span}" if bounds.zero_ok else span


class ConfigError(ValueError):
    """A config override is invalid (unknown key, wrong value type, or a
    number outside the key's range)."""


def load_toml_overrides(path: Path | str) -> dict[str, Any]:
    """Read a config.toml into an overrides dict ({} if the file is absent)."""
    path = Path(path)
    if not path.is_file():
        return {}
    with open(path, "rb") as fh:
        return tomllib.load(fh)


def check_value(key: str, value: Any) -> None:
    """Raise ``ConfigError`` unless ``key`` is a known key and ``value`` has
    the type of its default and, for a number, sits inside ``BOUNDS[key]``.

    The one rule for every layer that carries config values (the
    ``config.toml`` overrides, and the crr-owned overlay in
    ``crr.core.config_overrides``), so a mistyped value fails loudly rather
    than injecting e.g. a str where logic wants an int, and a port of 0 or a
    negative timeout is refused where it is typed, not where it breaks.
    """
    if key not in DEFAULTS:
        raise ConfigError(f"unknown config key(s): {[key]}")
    default = DEFAULTS[key]
    # bool is an int subclass; keep them from cross-matching.
    if isinstance(value, bool) != isinstance(default, bool) or not isinstance(value, type(default)):
        raise ConfigError(
            f"config '{key}' must be {type(default).__name__}, got {type(value).__name__}"
        )
    # NaN and infinity are floats, but no setting means them, and either one
    # would put non-standard JSON (NaN, Infinity) in `--effective --json`.
    if isinstance(value, float) and not math.isfinite(value):
        raise ConfigError(f"config '{key}' must be a finite number, got {value!r}")
    bounds = BOUNDS.get(key)
    if bounds is not None and not (
            bounds.min <= value <= bounds.max or (bounds.zero_ok and value == 0)):
        raise ConfigError(f"config '{key}' must be {_range_text(bounds)}, got {value!r}")
    # Every list setting is a list of strings (all DEFAULTS lists are, and the
    # contracted `--effective --json` payload says so).
    if isinstance(value, list):
        for item in value:
            if not isinstance(item, str):
                raise ConfigError(
                    f"config '{key}' must be a list of str, got a {type(item).__name__} element")


_BOOL_WORDS = {
    "true": True, "yes": True, "on": True, "1": True,
    "false": False, "no": False, "off": False, "0": False,
}


def parse_config_value(key: str, text: str) -> Any:
    """Turn the text a person typed into a value of ``key``'s type, or raise
    ``ConfigError``.

    bool: ``true|false|yes|no|on|off|1|0`` in any case. int: ``int(text)``
    (``5.0`` is refused, not truncated). float: ``float(text)`` (``nan`` and
    ``inf`` are refused). str: as given. list: JSON, a list of strings.
    The result has passed ``check_value``, so a number is inside its range.
    """
    if key not in DEFAULTS:
        raise ConfigError(f"unknown config key(s): {[key]}")
    default = DEFAULTS[key]
    value: Any
    if isinstance(default, bool):
        word = text.strip().lower()
        if word not in _BOOL_WORDS:
            raise ConfigError(
                f"config '{key}' must be true or false (yes/no, on/off, 1/0), got {text!r}")
        value = _BOOL_WORDS[word]
    elif isinstance(default, int):
        try:
            value = int(text)
        except ValueError:
            raise ConfigError(f"config '{key}' must be a whole number, got {text!r}") from None
    elif isinstance(default, float):
        try:
            value = float(text)
        except ValueError:
            raise ConfigError(f"config '{key}' must be a number, got {text!r}") from None
        if not math.isfinite(value):
            raise ConfigError(f"config '{key}' must be a finite number, got {text!r}")
    elif isinstance(default, list):
        try:
            value = json.loads(text)
        except ValueError:
            raise ConfigError(
                f"config '{key}' must be a JSON list of strings, e.g. [\"a\", \"b\"], "
                f"got {text!r}") from None
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ConfigError(f"config '{key}' must be a JSON list of strings, got {text!r}")
    else:
        value = text
    check_value(key, value)
    return value


def _checked(layer: Mapping[str, Any] | None) -> dict[str, Any]:
    layer = dict(layer or {})
    unknown = set(layer) - set(DEFAULTS)
    if unknown:
        raise ConfigError(f"unknown config key(s): {sorted(unknown)}")
    for key, value in layer.items():
        check_value(key, value)
    return layer


class Config:
    """``overlay`` (crr-owned ``config_overrides.json``) beats ``overrides``
    (the user's hand-owned ``config.toml``), which beats ``DEFAULTS``."""

    def __init__(
        self,
        overrides: Mapping[str, Any] | None = None,
        *,
        overlay: Mapping[str, Any] | None = None,
    ) -> None:
        self._overrides = _checked(overrides)
        self._overlay = _checked(overlay)

    def get(self, key: str) -> Any:
        if key not in DEFAULTS:
            raise KeyError(key)
        if key in self._overlay:
            return self._overlay[key]
        return self._overrides.get(key, DEFAULTS[key])

    def effective(self) -> dict[str, tuple[Any, str]]:
        """Return ``{key: (value, origin)}`` for every known key. The origin
        is ``override`` (crr-owned overlay), ``configured`` (config.toml) or
        ``default``."""
        out: dict[str, tuple[Any, str]] = {}
        for key, default in DEFAULTS.items():
            if key in self._overlay:
                out[key] = (self._overlay[key], "override")
            elif key in self._overrides:
                out[key] = (self._overrides[key], "configured")
            else:
                out[key] = (default, "default")
        return out


def _type_name(default: Any) -> str:
    # bool before int: bool is an int subclass.
    if isinstance(default, bool):
        return "bool"
    if isinstance(default, int):
        return "int"
    if isinstance(default, float):
        return "float"
    if isinstance(default, list):
        return "list"
    return "str"


def _range_payload(key: str) -> dict[str, Any] | None:
    bounds = BOUNDS.get(key)
    if bounds is None:
        return None
    return {"min": bounds.min, "max": bounds.max, "zero_ok": bounds.zero_ok}


def effective_payload(
    config: Config, *, owned: Mapping[str, Any], degraded: bool
) -> dict[str, Any]:
    """The `crr config --effective --json` body (``contracts`` v2).

    ``owned`` holds the values of the dashboard-owned keys that a dashboard
    store (settings.json, exclusions.json) overrides, already resolved by the
    caller: a key present in ``owned`` is reported with origin ``override``
    and that value; every other key is reported as ``config`` resolves it.
    ``degraded`` says some store could not be read, so some origin may be
    wrong. Each numeric key carries its ``range`` (``BOUNDS``), so a consumer
    can refuse a bad value before sending it; every other key has ``None``.
    Pure: it reads nothing.
    """
    unknown = set(owned) - set(DEFAULTS)
    if unknown:
        raise ConfigError(f"unknown config key(s): {sorted(unknown)}")
    keys: dict[str, dict[str, Any]] = {}
    for key, (value, origin) in sorted(config.effective().items()):
        if key in owned:
            value, origin = owned[key], "override"
        default = DEFAULTS[key]
        keys[key] = {
            "value": copy.deepcopy(value),
            "default": copy.deepcopy(default),
            "origin": origin,
            "type": _type_name(default),
            "apply": APPLY_RULES[key],
            "range": _range_payload(key),
        }
    return {
        "contract": contracts.CONFIG_CONTRACT_VERSION,
        "defaults_version": CONFIG_DEFAULTS_VERSION,
        "keys": keys,
        "degraded": degraded,
    }
