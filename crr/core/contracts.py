"""Versioned output contracts (audit P7 — Contracted outputs).

Every shape crr stores or serves is pinned here by a version constant, a
canonical key list, and a validator. The tests import these validators;
the web server can run the same validators in a debug mode. This is the
mechanism that makes an old stored/served shape distinguishable from a
current one — ccresume pinned these shapes only behaviorally, so a v0
entry was indistinguishable from a current one.

Pure stdlib, no imports from adapters or cli (this is core).
"""

from __future__ import annotations

import math
import re
from datetime import datetime, timedelta
from typing import Any, Iterable, Mapping

# --------------------------------------------------------------------------
# Version constants. Bump the relevant one whenever a shape changes; the
# bump is the honest signal that consumers must re-check.
# --------------------------------------------------------------------------

# v2 adds skip_permissions to claude sub-object (persist --dangerously-skip-permissions).
# v3 adds revived_tx_mtime — transcript mtime stamped at each revival, so the
#    reviver can tell "alive and progressing" from "alive but frozen" (an
#    observed-alive session only clears its strikes when the conversation
#    actually advanced; spec 2026-08-29 reviver hardening).
# v4 adds revived_boot — the boot identity each revival happened in, so a
#    revival that died WITH its host (a WSL distro-restart loop) is not
#    counted as a session failure. Same bump: on Linux `boot_id` becomes
#    `<kernel boot_id>@<PID 1 start ticks>` (a distro restart keeps the
#    kernel id); compare boot ids only via classifier.same_boot, which
#    treats a legacy bare kernel id as matching its compound form (#138).
#    Also adds revived_at + host_deaths: uncounted host deaths get their own
#    cap, cleared once a revival stays up (a revival that itself kills the
#    VM must not be revived forever).
# v5 adds origin — how this entry came to exist, where crr itself knows:
#    "new-session" for a session crr STARTED (the dashboard's New session,
#    `crr new`), null for every other entry (registered by a shim, adopted,
#    or written before v5 and upgraded). It is what `new_session_max_live`
#    counts, so that limit never has to guess which sessions were started
#    this way from a name or a flag. Entries stamped v1-v4 stay valid as
#    they are; `journal.upgrade_entry` gives them origin null, which is the
#    honest value: nothing recorded how they began. See JOURNAL_ORIGINS.
JOURNAL_SCHEMA_VERSION = 5
# v3 adds `tmux_session` (nullable per-session field; `detmux` op — 57195a5).
#    Restored 2026-08-08 (#38): this line was DELETED by a later edit rather
#    than superseded, which is how a ledger silently loses its own history.
# v4 adds `last_active` (T-A — true recency) + `context_pressure` (F2 — compaction badge)
# v5 adds `last_reply` — claude's answer preceding the last prompt (ec64798)
# v6 adds `title` + `slug` — session identity for mobile<->dashboard matching (df434fc)
# v7 adds `remote_control` (spec 2026-08-07 — dropped-Remote-Control watchdog, Slice 1)
# v8 adds `autokick` (spec 2026-08-07 — dropped-Remote-Control watchdog, Slice 3)
# v10 adds `adopted` (#40 — a card built from an adopted transcript, whose
# host/shell were never observed) and a `degraded` member to `autokick`
# (#40 — an unreadable settings file is not the same as a user-off switch)
# v9 adds an `unknown` member to BOTH `remote_control` (#33) and
# `context_pressure` (#39). No new key — two enums widen, so a v8 consumer
# reading a v9 payload would reject a value it has no case for. Both encode
# the same correction: a field that could only ever say "no"/"a level" was
# asserting one when the underlying read had not established anything.
# v11 adds the `parked` display state (spec 2026-08-09, Phase 0) — a card
# whose session the reviver restored into a live tmux session. Like v9, no
# new key: `STATES` widens, and a v10 consumer has no case for the member.
# v12 replaces `remote_control`'s enum — the record-counting off/ok/dropped
# gives way to reachable/unreachable sourced from Claude Code's own
# bridgeSessionId — and adds `waiting_for` (spec 2026-08-09, Phases 1-3)
# v13 adds `conflict` (#48) — two live claudes on one conversation
# v14 adds `attached` (#32) — a restored (parked) card the user has already
# reopened, i.e. a tmux client is attached. False (not nullable) when
# detached or when the attached query could not be read, so an unreadable
# tmux state never claims "you are already in this session".
# v15 adds `auth_state`, `auth_expires_in_seconds`, `auth_reauth_url` to the
# sessions PAYLOAD (not the card) — global OAuth auth state for the dashboard.
# v16 adds `skip_permissions` (bool) to the card — whether the session was
# launched with --dangerously-skip-permissions, toggleable from the dashboard.
# v17 adds `revive_strikes` (int) to the card — reviver hardening (spec
# 2026-08-29): strike escalation is user-visible, so a session climbing
# toward give-up says so instead of silently vanishing at the limit.
# v18 adds `auth_source` to the PAYLOAD (keychain-blind reauth, spec
# 2026-09-17) — WHICH source produced `auth_state`. `auth_state` gained a
# second source (`claude auth status --json`) so hosts keeping no
# credentials file are no longer invisible, and the two are not
# interchangeable: only `credentials_file` carries timestamps, so only it
# can populate `auth_expires_in_seconds` or justify an "expiring" warning.
# A v17 consumer would read a `cli_probe` "expired" as if it came with a
# countdown. See AUTH_SOURCES.
# v19 adds `running_elsewhere` to the CARD (#159). The sweep leaves a session
# alone while its conversation runs outside crr (#153), and the card read
# "crashed" with Reopen as its first button, so the one action that starts a
# second copy looked like the fix. True only on a crashed card; a v18 consumer
# has no way to tell this card from one the watchdog is about to revive.
# `can_take_over` (#158) says Take over would act on it: true only with
# `running_elsewhere`, and false when a sibling card is a copy crr itself runs.
# v20 adds `auth_reauth_state` to the PAYLOAD (#94): where the dashboard
# reauth stands. `reauth_timeout_seconds` closes an abandoned sign-in, and a
# v19 payload only withdrew the URL, which a reauth modal left open could not
# tell from "no URL yet": it kept its link and code box, and Submit answered
# "No reauth in progress". See REAUTH_STATES.
# v21 adds `keep_awake` to the PAYLOAD: whether crr is holding the machine
# awake, what it holds, and why or why not — the dashboard badge the
# power-block plan deferred. `crr power` and `crr doctor` were the only
# places a hold could be seen, and neither is on a phone. See
# KEEP_AWAKE_STATES.
# v22 adds `claude_version` to the CARD: the Claude Code version the
# session's running claude reports in its own per-process state file, or
# null when there is no matched running process or no readable version
# (tray design 2026-11-05, "Dashboard additions"). See
# readable_claude_version.
# v23: reserved (held by parallel work; its ledger line replaces this one at merge)
# v24 adds `attention` to the CARD and `attention_hook_installed` to the
# PAYLOAD ("needs you"). `attention` is null, or `{"kind", "message",
# "since"}`: the session is waiting on the person, as Claude Code's
# Notification hook last reported it to `crr hook notification` and as far as
# crr can tell still is (crr.core.attention.verdict). `kind` is one of
# ATTENTION_KINDS, `message` the hook's own text cleaned to one bounded line
# (may be ""), `since` the ISO time of the report. It is null on every card
# where the hook is not installed, so the payload says which:
# `attention_hook_installed` is true, false, or null when Claude Code's
# settings could not be read. A v22 consumer reading null as "nothing is
# waiting" would be wrong on a machine without the hook, which is why this
# is a bump and not an optional key. `waiting_for` is untouched: it is
# Claude Code's undocumented state file, read only for sessions with a
# matched process.
SESSIONS_CONTRACT_VERSION = 24
# v2 adds the plain-English `summary` list (restored 2026-08-08, #38 — this
#    entry was deleted rather than superseded when v3 landed)
# v3 adds `params` — the generating caps/lookback/timeout
DIAGNOSTICS_CONTRACT_VERSION = 3
# v2 adds the `host-crash-loop` reason (#147) — the host-death cap's own
#    give-up, so the lineage no longer files a bystander of a crash-looping
#    host under the strike cap's "gave-up". No new key: the reason enum
#    widens, and a v1 build has no case for the member. Unlike every earlier
#    reason widening this one bumps, so the validator now accepts any
#    1 <= v <= current (v1 records on disk stay valid, unmigrated) and a
#    reason may not appear in a record stamped before its version.
# v3 adds the `exited` reason (#167): a close crr inferred from an /exit in
#    Claude Code's own command history, kept apart from the "closed" its
#    shim and exit hook observe, so the lineage says how crr knew. Same
#    widening as v2: no new key, and older records stay valid unmigrated.
ARCHIVE_CONTRACT_VERSION = 3

# --------------------------------------------------------------------------
# The five lazy API payloads (#36). Every one of these shipped unversioned:
# a consumer of `/api/discoverable` depended on whatever shape it happened
# to have that day, and a dropped field would surface as a wrong answer
# downstream rather than an error at the boundary. All start at v1 — the
# shapes are unchanged, only now they are declared.
# --------------------------------------------------------------------------
# v2 adds `cwd_source` (#34) — whether the row's cwd was read from the
# transcript's own records or reconstructed by the lossy project-dir decode
# v3 adds `dup_count` + `dup_members` (#34) — a worktree checkout's untracked
# transcripts collapse into one row (dup_count>1); dup_members carries the
# folded siblings' {session_id, sid8} so the modal can expand and adopt one.
DISCOVERABLE_CONTRACT_VERSION = 3
UNTRACKED_CONTRACT_VERSION = 1
# The dashboard's "Host crash loop" panel (#147): sessions the host-death
# cap parked, restorable from the page. Brand new: no prior unversioned
# shape to backfill. Rows share the untracked panel's shape (both list
# archive records); the version is its own so either can move alone.
HOST_CRASH_LOOP_CONTRACT_VERSION = 1
RECALL_CONTRACT_VERSION = 1
EXCLUSIONS_CONTRACT_VERSION = 1
SETTINGS_CONTRACT_VERSION = 1
# The envelope BOTH action endpoints return (#55). One constant, not two:
# `/api/action` and `/api/sid-action` return the same shape and are handled
# adjacently in web.py, so a second copy would only give them room to drift.
# #36 enumerated the five GET panels and missed these two POST results —
# which is how #49 widened them from {ok, message} to {ok, message, degraded}
# with no version to bump and no validator to update.
ACTION_CONTRACT_VERSION = 1
# v1: what a picker endpoint that MAKES a folder returns (`POST /api/mkdir`,
# `POST /api/clone`): `{contract, ok, message, path}`. `path` is the folder
# this request created, so the picker can go straight into it without
# working the path out itself (a clone's default name comes from its URL);
# it is null exactly when `ok` is false. Not the action envelope: that has
# no `path`, and its `degraded` has no meaning here.
FOLDER_RESULT_CONTRACT_VERSION = 1
# The launcher's machines panel (#N — Launcher/Machines Panel). Lists the
# tailnet peers running crr, each row's reachability, and which one is this
# machine. Brand new: no prior unversioned shape to backfill.
MACHINES_CONTRACT_VERSION = 1
# The "New session" folder picker's directory listing (`GET /api/dirs`).
# v1: brand new, no prior shape. `truncated` and the nullable `trusted` are
# part of the contract because both are "the server could not give you the
# whole truth" answers a consumer must be able to see: a capped listing is
# not the whole directory, and an unknown trust state is not "trusted".
# v2 adds what the picker's extras need, so the page asks nothing else:
#    `pinned` (the user's pinned folders, each `{path, exists}` with a
#    tri-state `exists`: a folder that has gone stays listed so it can be
#    unpinned, and "could not tell" is not "gone"), `pinned_degraded` (the
#    pin store exists but could not be read, so an empty `pinned` is not "no
#    pins"), `limits` (`prompt_max_bytes`, `max_live`, and `live`: how many
#    sessions started here are running, null when tmux could not say) and
#    `prompt` (whether a first prompt would be accepted now; see
#    DIRS_PROMPT_STATES). A v1 consumer would show a picker with no pins and
#    no idea that a prompt needs the login.
# v3 adds `clone`: whether `POST /api/clone` is on offer right now and, if
#    not, why (DIRS_CLONE_STATES), so the picker shows a clone control only
#    when it would work and otherwise says what is missing. A v2 consumer
#    would offer nothing, which is safe; the bump is because the key set is
#    exact.
DIRS_CONTRACT_VERSION = 3
# The Terminal view's pane read (`GET /api/pane`).
# v1: brand new, no prior shape. `state` keeps "tmux could not say"
# (`unknown`) apart from "confirmed ended" (`gone`), `truncated` says the
# text was capped, and `input` says whether this dashboard may type at all,
# so a page can explain a refusal before the user meets it.
# v2 adds `choices` and `choices_digest`: the numbered options of a prompt
# showing at the bottom of the pane (crr.core.pane.find_choices), each
# `{"send": "<digit>", "label": "<the option's own text>"}`, and a digest of
# the prompt they belong to. `POST /api/pane-input` takes a `choice` that
# names one and repeats the digest, and types the digit only if the pane
# still shows that same prompt. `choices` is [] and the digest "" when no
# such block is on screen, when one is ambiguous, and in every state but ok.
PANE_CONTRACT_VERSION = 2
# The Chat view's conversation page (`GET /api/chat`).
# v1: brand new, no prior shape. `state` keeps "no transcript" (confirmed)
# apart from "could not read it" (`unknown`); `reset` says the cursor the
# client sent no longer fits the transcript and the page is a fresh tail;
# `more` says the page stopped at its cap; each message says `truncated`
# when its text was cut. `pane` and `input` are the Terminal view's own
# answers, carried here so the composer needs no second request.
CHAT_CONTRACT_VERSION = 1
# The saved starts list (`GET /api/saved-starts`; see crr.core.saved_starts).
# v1: brand new, no prior shape. `{contract, starts, degraded, prompt, limits,
# now}`. Each row of `starts` is `{id, name, cwd, exists, has_prompt, prompt,
# run_at, waiting, last_run, created}`. Contracted because each of these is
# an answer a consumer must not have to guess:
#    `degraded`: the store exists but could not be read, so an empty `starts`
#    is not "nothing saved";
#    `exists`: tri-state, so a folder that has gone is shown as gone (and the
#    row stays), and "could not tell" is not "gone";
#    `prompt` (payload): whether THIS request may save or run a prompt and
#    set a schedule (DIRS_PROMPT_STATES). When it is "login-required" every
#    row's `prompt` is null and `has_prompt` is all that says one exists;
#    `run_at`, `waiting`: the one-time scheduled instant in UTC, and why a
#    due start has not run yet;
#    `last_run`: `{at, ok, message, scheduled, missed}` with `ok` TRI-STATE:
#    null is "crr began the start and never recorded how it ended", which is
#    neither a success nor a failure;
#    `now`: the host's clock, so a page on a phone with another clock or
#    time zone compares `run_at` against the clock that will act on it.
SAVED_STARTS_CONTRACT_VERSION = 1
# The "what changed" view (`GET /api/changes`, `crr changes PID --json`).
# v1: brand new, no prior shape. `state` keeps "git confirms this is not a
# repository" (`not-a-repo`) and "the folder is gone" (`gone`) apart from
# "could not tell" (`unknown`, which carries git's own reason in `detail`).
# Each file says what the index holds against the last commit (`staged`) and
# what the folder holds against the index (`unstaged`) as separate answers,
# and the two diffs are separate strings for the same reason. Every cap has
# its own flag (`files_truncated`, `unstaged_truncated`, `staged_truncated`):
# a capped list is not the whole list.
CHANGES_CONTRACT_VERSION = 1
# What `POST /api/upload` returns.
# v1: brand new, no prior shape: `{contract, ok, message, path, name,
# bytes}`. `path` is the absolute path of the file this request created and
# `name` its final name, which can differ from the name asked for (it is
# cleaned, and numbered when that name was taken); both, and `bytes`, are
# null exactly when `ok` is false, so a client can never hand a session the
# path of a file that was not written.
UPLOAD_RESULT_CONTRACT_VERSION = 1
# The Settings modal's tunnel-provider row (spec 2026-09-08, tunnel slice 2).
# Brand new: no prior unversioned shape to backfill.
# v2 adds override_tunnel_name/override_hostname (UX rework 2026-09-09): the
# page seeds the CF fields from the OVERRIDE only, so effective values and
# override values must travel as distinct answers.
TUNNEL_PAYLOAD_CONTRACT_VERSION = 2
# `crr config --effective --json` (#161) — what the Windows tray's Settings tab
# lists: every setting with its effective value, its default, where the value
# came from, its type, and how a change takes effect.
# v1: brand new, no prior shape. `degraded` is part of the contract because a
# store crr could not read means some `origin` may be wrong, and a consumer
# that cannot see that would present a guess as the truth.
# v2 (#183): each key gains `range`. A numeric key's is {min, max, zero_ok}:
# a value is legal when min <= value <= max, or when it is 0 and zero_ok.
# Every other key's is null. crr enforces the same ranges in config.toml, the
# overlay and `crr config set`, so the tray can refuse a bad value before it
# sends one. `value` and `default` must sit inside the range they travel with.
CONFIG_CONTRACT_VERSION = 2
# `crr service status --json` (#161) — what the Windows tray's Control tab and
# its icon read: which of crr's three systemd user units are installed,
# enabled and running, and where the dashboard answers.
# v1: brand new, no prior shape. `backend` and `reason` are part of the
# contract so a host with no systemd user manager reads as "unsupported, and
# why" rather than as three units that happen to be missing.
SERVICE_CONTRACT_VERSION = 1
# `crr qr --json` (#161) — what the Windows tray's Control tab draws a QR from:
# the URL a phone can reach (through a tailnet or tunnel), the setup hint when
# there is none, the loopback URL, and whether the dashboard answers there.
# v1: brand new, no prior shape. `url`, `provider` and `hint` are null rather
# than empty strings when absent, so "no phone-reachable URL" cannot be
# mistaken for a URL; `hint` is null whenever `url` is set; and
# `dashboard_reachable` is measured, never assumed. `degraded` (added before
# v1 shipped, R25) is true when settings.json could not be read, so the tunnel
# selection may have fallen back to config.toml, or when a provider call
# failed, so a null `url` or `hint` may not mean "none".
# (#199, no shape change, no bump: `dashboard_reachable` has always meant the
# LOOPBACK dashboard answers. What changed is `url`: the tailscale provider
# now sets it only when a :443 serve handler proxies to this dashboard's
# port, so a URL beside `dashboard_reachable: true` no longer rides on another
# app's serve handler; with none, `url` is null and `hint` says how to set up.)
QR_CONTRACT_VERSION = 1
# `crr tray poll --json` (#161) — what the Windows tray app reads every couple
# of seconds: the tab requests it has just claimed, and how long to wait
# before it asks again.
# v1: brand new, no prior shape. Each request carries its own `distro` and
# Windows Terminal `profile`, so the app opens the tab where crr asked rather
# than where its own picker points; `cwd` is null, never "", when crr named
# no directory; `poll_interval_seconds` is crr's tray_poll_interval_seconds,
# served so the app's polling and crr's idea of a fresh heartbeat (a multiple
# of it) cannot drift apart.
TRAY_POLL_CONTRACT_VERSION = 1

# --------------------------------------------------------------------------
# The three dashboard-managed STORES (#36). These matter more than the
# payloads above: a served payload breaks visibly against a page of a known
# version, but a file in the state dir is read back by whatever crr is
# installed later — including an older one after a rollback. Each store
# stamps `v` on write; each accepts an unstamped file as legacy v1 (every
# file already on disk predates this) and REFUSES a version from the
# future, degrading rather than half-reading a shape it does not know.
# --------------------------------------------------------------------------
EXCLUSIONS_STORE_VERSION = 1
SETTINGS_STORE_VERSION = 1
# tab_health.json: which launcher tier last opened a tab.
# v1: `{"v", "tier", "detail", "ts", "boot_id"}`, tier one of wt / aumid /
# console / none.
# v2 (#161): `tier` may also be "tray" (the Windows tray app opened the tab),
# and the record gains `tray`: why the tray app, asked first, did not open it
# ("" when it did, or when it was not running). A v1 record is still read,
# its `tray` taken as "".
TAB_HEALTH_STORE_VERSION = 2
KICKS_STORE_VERSION = 1
# v1: dashboard login — optional passphrase auth gate (spec 2026-08-26; see
# crr.core.dashboard_auth). Brand new store: no prior unversioned shape.
DASHBOARD_AUTH_STORE_VERSION = 1
# v1: pinned_folders.json — the New session picker's pinned folders,
# `{"v", "dirs": [absolute paths, in the order they were pinned]}` (see
# crr.core.pins). Read back by whichever crr is installed later, so a file
# this build does not understand is refused whole (the picker shows no pins
# and says the store is unreadable) and is never overwritten. Brand new: no
# prior unversioned shape.
PINS_STORE_VERSION = 1
# v1: saved_starts.json — the saved starts, `{"v", "starts": [entry]}` in
# the order they were saved (see crr.core.saved_starts). An entry is
# `{"id", "name", "cwd", "prompt", "run_at", "waiting", "last_run",
# "created"}`: `prompt` is "" when there is none; `run_at` is the one-time
# scheduled instant (an ISO-8601 UTC string) or null; `waiting` is why a due
# start has not run yet, or null; `last_run` is null or `{"at", "ok",
# "message", "scheduled", "missed"}` with `ok` tri-state (null: the attempt
# was written down before the start and its outcome never was). It is read
# back by the watchdog of whichever crr is installed then, and what it holds
# decides whether a claude is started unattended, so unlike the older stores
# an unstamped file is refused too (there is no legacy shape), and a file
# this build does not understand is refused whole: nothing runs from it and
# it is never overwritten. Brand new.
SAVED_STARTS_STORE_VERSION = 1
# v1: config_overrides.json (#161) — the crr-owned overlay of settings
# changes, layered over the user's hand-owned config.toml (which crr never
# writes). Brand new: no prior unversioned shape.
CONFIG_OVERRIDES_STORE_VERSION = 1
# v1: WSL holder hold flag (#138) — pause/stop the crr-wsl-boot holder.
# Lives on the WINDOWS side (the task must decide before it starts WSL) and
# is read by the generated PowerShell launcher as well as crr, which both
# fail OPEN on a version they don't know. Brand new: no prior shape.
HOLDER_HOLD_STORE_VERSION = 1
HOLDER_HOLD_MODES = ("pause", "stop", "until-reboot")
# v1: interactive_path.json (#205) — the PATH of the shell that last
# launched claude through the shim, `{"v", "path": [absolute dirs],
# "captured_at": iso}`. Revivals append its dirs after the installed unit's
# PATH (crr.core.revive_path). Read back by every revival, by whichever crr
# is installed then, so a shape this build does not know is refused whole
# and the revival runs on the unit's PATH alone. Brand new: no prior shape.
INTERACTIVE_PATH_STORE_VERSION = 1
# v1: revive_task_path.json (#191) — the PATH revived sessions run with on
# a host whose watchdog is a Windows Scheduled Task (WSL without systemd),
# `{"v", "path": [absolute dirs], "installed_at": iso}`. Written by
# `crr schtasks --install`: the task has no unit file to carry a PATH and
# its command line cannot (schtasks caps /TR at 261 characters). Read back
# by every revival there, so a shape this build does not know is refused
# whole and the revival runs on its caller's PATH, as a task installed
# before #191 does. Brand new: no prior shape.
REVIVE_TASK_PATH_STORE_VERSION = 1
# v1: tray_queue.json (#161) — the tab requests crr hands to the Windows tray
# app, `{"v", "requests": [request]}`. A request is `{"id", "argv", "cwd",
# "title", "distro", "profile", "created_at", "state", "claimed_at",
# "result"}`; `state` walks pending -> claimed -> done, or pending ->
# withdrawn, and never any other way (that is what keeps one tab from
# opening twice). `result` is `{"ok", "detail", "at"}` with `ok` TRI-STATE:
# true (the tab opened), false (it certainly did not), null (the app could
# not tell). Times are epoch seconds. Unlike the older stores an unstamped
# file is refused too: there is no legacy shape. Brand new.
TRAY_QUEUE_STORE_VERSION = 1
# v1: tray_heartbeat.json (#161) — the tray app's last `crr tray poll`,
# `{"v", "app_version", "pid", "at"}` (`pid` is the app's Windows pid, `at`
# epoch seconds). crr hands tabs to the app only while this is fresh. Brand
# new: no prior shape; anything else reads as "no tray app".
TRAY_HEARTBEAT_STORE_VERSION = 1
# v1: session_ends/<session id>.json (#170) — a conversation's end that the
# person chose, as Claude Code's SessionEnd hook reported it to `crr hook
# session-end`: `{"v", "session_id", "reason", "ended_at"}` (`reason` is
# Claude Code's own word for it, `ended_at` epoch seconds on this host's
# clock). One file per conversation, newest end wins. Read back by the
# watchdog of whichever crr is installed then (crr.core.session_end), so a
# file this build does not understand is no claim of an end, and the
# conversation revives. Brand new: no prior shape.
SESSION_END_STORE_VERSION = 1
# v1: attention/<session id>.json ("needs you") — a session waiting on the
# person, as Claude Code's Notification hook reported it to `crr hook
# notification`: `{"v", "session_id", "kind", "message", "at"}` (`kind` one
# of ATTENTION_KINDS, `message` one cleaned line of at most
# ATTENTION_MESSAGE_MAX characters, `at` epoch seconds on this host's
# clock). One file per conversation, newest report wins, mode 0600 (the
# message can quote a command). Read back by the dashboard and the watchdog
# of whichever crr is installed then (crr.core.attention), so a file this
# build does not understand claims no wait. Brand new: no prior shape.
ATTENTION_STORE_VERSION = 1
# v1: notify.json — where `crr notify set` said phone notifications go:
# `{"v", "url", "token", "include_details", "click_url"}` (`token` and
# `click_url` null when not given). Mode 0600: the topic in the URL and the
# token are both secrets. Written by `crr notify` and by nothing else, never
# served and never logged (crr.core.notify). A file this build does not
# understand means no notification is sent, and says so. Brand new.
NOTIFY_STORE_VERSION = 1
# v1: notify_sent/<session id>.json — when a notification was last
# attempted for a session, by kind: `{"v", "sent": {"<kind>": epoch
# seconds}}`. Only what `notify_min_interval_seconds` needs; a file this
# build does not understand holds nothing back. Brand new.
NOTIFY_SENT_STORE_VERSION = 1


def store_version_ok(raw: Any, current: int) -> bool:
    """Is this stored mapping's ``v`` one this build can read?

    True for an absent ``v`` (legacy: written before stores were versioned,
    and otherwise the current shape) and for any int ``v <= current``.
    False for a non-int, a bool (an int subclass — same exclusion every
    other numeric field here makes), or a version from the future.

    Shared by all three stores so "what does a version mean" is answered in
    one place rather than three subtly different ones.
    """
    if not isinstance(raw, Mapping):
        return False
    if "v" not in raw:
        return True
    version = raw["v"]
    if isinstance(version, bool) or not isinstance(version, int):
        return False
    return version <= current


def exact_version(value: Any, expected: int) -> bool:
    """Is ``value`` the integer ``expected`` itself?

    The one strict comparison for a store that reads exactly one version (no
    legacy shape, nothing older accepted). A bare ``value != expected`` is
    not it: in Python ``True == 1`` and ``1.0 == 1``, so a JSON ``true`` or
    ``1.0`` passed for version 1 where the tray app's reader of the same
    file refuses ``true``. Two readers of one file must agree.
    """
    return (isinstance(value, int) and not isinstance(value, bool)
            and value == expected)

# --------------------------------------------------------------------------
# Enumerations shared across contracts (single source of truth).
# --------------------------------------------------------------------------

HOSTS = ("tab", "tmux", "ssh")
# Journal `origin` (v5): the ways crr can KNOW an entry began. Null, not a
# member, is "no record": a shim registration, an adoption, a pre-v5 entry.
JOURNAL_ORIGINS = ("new-session",)
SHELLS = ("zsh", "bash", "fish")
SID_SOURCES = ("injected", "guessed", "verified")
# "parked" (spec 2026-08-09, Phase 0) is a DISPLAY state only — a session
# the reviver restored into a live tmux session. `classify()` still calls
# it CRASHED, which is what `ops.detmux`/`ops.untmux` require; the card
# says what a reader needs instead of what the op guard needs.
STATES = ("live", "ghost", "crashed", "parked")
# Context-pressure level. "unknown" (#39) is emitted when the session's
# model is not in `context_pressure.MODEL_CONTEXT_WINDOWS` — no confirmed
# context window means no denominator, and a level computed against the
# conservative fallback is a claim about a window nobody established.
# Measured rate: "~1 in 3 transcripts carry NO model at all".
CONTEXT_PRESSURE_LEVELS = ("unknown", "ok", "tight", "will-compact")
# Whether this session's phone link is up (spec 2026-08-09, Phases 1-3).
# Sourced from Claude Code's own `bridgeSessionId`, not inferred from
# transcript records. "unknown" is every failure route — a stale or
# recycled pid, a missing field, no state file at all — because an
# unreadable signal must not become a positive claim.
REMOTE_CONTROL_STATES = ("unknown", "reachable", "unreachable")
# The per-session auto-kick toggle's resolved state (spec 2026-08-07,
# Slice 3), from crr.core.settings.autokick_card_state. THREE values, not
# a bool, because the dashboard toggle must distinguish two different
# reasons a session would not be auto-kicked:
#   "on"         - this session would be auto-kicked (global is on, and
#                  this session either opted in or left it unset).
#   "off"        - this session opted out, but the global switch is ON —
#                  the per-session toggle stays live; flipping it back on
#                  works immediately.
#   "global-off" - the GLOBAL hard switch is off, so nothing is
#                  auto-kicked regardless of this session's own value. The
#                  per-session toggle must render DISABLED with this
#                  reason, never a lying "on" it cannot honour.
#   "degraded"   - the dashboard's settings file cannot be read, so the
#                  watchdog fails closed and kicks nothing (#40). The
#                  BEHAVIOUR matches "global-off", but the REASON does not:
#                  the user never turned the switch off, and telling them
#                  they did sends them to a control that will not fix it.
AUTOKICK_STATES = ("on", "off", "global-off", "degraded")
# How a discovered session's cwd was obtained (#34). The same idea as
# `sid_source`, for the other field adoption has to get right:
#   "verified" - read from the transcript's OWN records (authoritative).
#   "decoded"  - reconstructed from the project directory name, which is
#                lossy: `_decode_project_dir_name` cannot tell an encoded
#                `/` from a literal `-`, so `Claude-Remote-Rescue` comes
#                back as `/home/u/Claude/Remote/Rescue`. Fine to display,
#                NOT fine to hand to a spawn — which is why `_adopt`
#                refuses a decoded cwd that is not a real directory.
CWD_SOURCES = ("verified", "decoded")
# The dashboard's OAuth auth state (spec 2026-08-21), from
# `crr.core.auth.auth_state`. "expiring" sits between "valid" and
# "expired" so a reader can act before the refresh token is gone:
#   "valid"    - access token (or refresh token) has more than
#                EXPIRING_WINDOW_SECONDS left.
#   "expiring" - the earliest of the two tokens expires within the
#                window, OR the access token is already expired but
#                the refresh token is still alive (a kick/restart
#                triggers doRefresh in that case).
#   "expired"  - the refresh token itself is gone; nothing left to
#                silently recover with.
#   "unknown"  - credentials are missing or unparseable. Same "unreadable
#                signal must not become a positive claim" rule as
#                REMOTE_CONTROL_STATES above.
AUTH_STATES = ("valid", "expiring", "expired", "unknown")

# WHICH source produced the `auth_state` above (spec 2026-09-17,
# keychain-blind reauth) — P3, confidence travels with data. The two
# sources are not interchangeable and the dashboard must not present them
# as one:
#   "credentials_file" - `~/.claude/.credentials.json` (or
#                        $CLAUDE_CONFIG_DIR's copy) parsed. The only
#                        source carrying real timestamps, so the only one
#                        that can ever say "expiring" or report a
#                        countdown.
#   "cli_probe"        - `claude auth status --json` answered `loggedIn`.
#                        Authoritative about logged-in-or-not on hosts
#                        that keep no credentials file at all (macOS
#                        Keychain, enterprise gateway), but timestamp-free:
#                        `auth_expires_in_seconds` is always null here, and
#                        inventing one would be laundering.
#   "none"             - neither source spoke. The honest null that pairs
#                        with `auth_state == "unknown"`.
AUTH_SOURCES = ("credentials_file", "cli_probe", "none")

# Where the dashboard reauth (`claude auth login` in a tmux pane) stands
# (v20, #94):
#   "none"      - no sign-in is running, and the last one did not time out:
#                 none was started, it finished, or `crr web` was restarted.
#   "active"    - a sign-in is waiting for its code. The only state
#                 `auth_reauth_url` may accompany.
#   "timed_out" - the last sign-in saw no activity for
#                 `reauth_timeout_seconds` and crr closed it. Stays until a
#                 new one starts or a login succeeds, so every device with
#                 that sign-in on screen gets to see it, not only the one
#                 whose poll ran the timeout.
REAUTH_STATES = ("none", "active", "timed_out")

# Whether crr is holding this machine awake (v21), as `crr power` reports it
# from the keep-awake loop's own state file:
#   "holding"     - something is held; `held` names it, and `missing` names
#                   what was asked for and not obtained (a partial hold must
#                   not read as a complete one).
#   "not_holding" - a POSITIVE claim: nothing is held, and `reason` says why.
#   "unknown"     - the report cannot be trusted (unreadable, stale, its
#                   writer gone), or this payload's producer never looked.
#                   Never folded into "not_holding": a hold may be active.
# What crr accepts as a Claude Code version (v22): it comes from a file
# another program writes, and goes onto a card. A leading digit, then only
# characters a version string uses, and short enough for a card row — a
# semver with a prerelease and build tag fits with room to spare. Anything
# else is "no readable version" (null), never a cleaned-up guess.
CLAUDE_VERSION_RE = re.compile(r"[0-9][0-9A-Za-z.+-]{0,31}")


def readable_claude_version(value: Any) -> str | None:
    """``value`` if it is a version string crr will show, else None.

    The one rule for both ends: the adapter that reads the state file and
    the validator that checks the card.
    """
    if isinstance(value, str) and CLAUDE_VERSION_RE.fullmatch(value):
        return value
    return None


# Why a session is waiting on the person (v24 `attention.kind`; the store's
# `kind`). `permission`: a permission prompt is up. `question`: Claude Code
# is asking something else (an elicitation, an agent that needs input).
# `idle`: Claude finished and is waiting for the next prompt.
ATTENTION_KINDS = ("permission", "idle", "question")
ATTENTION_VIEW_KEYS = ("kind", "message", "since")
ATTENTION_RECORD_KEYS = ("v", "session_id", "kind", "message", "at")
# The longest `message` a record or a card carries, in characters.
ATTENTION_MESSAGE_MAX = 300

KEEP_AWAKE_STATES = ("holding", "not_holding", "unknown")
KEEP_AWAKE_KEYS = ("state", "held", "missing", "reason")

# --------------------------------------------------------------------------
# Canonical key lists.
# --------------------------------------------------------------------------

# v1/v2 entries predate the revival stamp; their on-disk shape stays valid.
_JOURNAL_KEYS_V12 = (
    "v",
    "pid",
    "boot_id",
    "cwd",
    "host",
    "shell",
    "claude",
    "last_cmd",
    "tmux_session",
    "revive_strikes",
    "updated",
)
_JOURNAL_KEYS_V3 = _JOURNAL_KEYS_V12 + ("revived_tx_mtime",)
_JOURNAL_KEYS_V4 = _JOURNAL_KEYS_V3 + ("revived_boot", "revived_at", "host_deaths")
JOURNAL_KEYS = _JOURNAL_KEYS_V4 + ("origin",)
_JOURNAL_CLAUDE_KEYS_V1 = ("session_id", "sid_source", "started")
JOURNAL_CLAUDE_KEYS = ("session_id", "sid_source", "started", "skip_permissions")

SESSION_CARD_KEYS = (
    "pid",
    "state",
    "cwd",
    "shell",
    "host",
    "session_id",
    "sid_source",
    "sid8",
    "last_prompt",
    "last_reply",
    "title",
    "slug",
    "model",
    "duplicate_group",
    "tmux_session",
    # A restored (parked) session the user has already reopened — a tmux
    # client is attached (#32). False rather than nullable on purpose: an
    # unreadable tmux query (None attached set) must not become a positive
    # "you are already in this" claim. Only ever True on a parked card.
    "attached",
    "updated",
    "last_active",
    "context_pressure",
    "remote_control",
    # What Claude Code reports this session is blocked on ("permission
    # prompt", "input needed"), "" when it is not waiting or nothing was
    # read. Free text from an undocumented state file, never an enum: crr
    # decides nothing on it, it only tells the reader why a session that
    # cannot be reached is also not moving.
    "waiting_for",
    "autokick",
    "adopted",
    "running_elsewhere",
    "can_take_over",
    # Reviver strike count (v17): how close this session is to give-up.
    # Verbatim from the journal — display-only, nothing decides on it.
    "revive_strikes",
    # Two entries for this conversation each own a LIVE claude, so two
    # agents are writing to one transcript (#48). NOT `duplicate_group`,
    # which also fires for the benign shell-beside-its-revived-claude pair.
    # False rather than nullable on purpose: an unreadable process probe
    # must not become a positive claim that two agents are fighting, which
    # would tell the reader to kill something on no evidence.
    "conflict",
    "skip_permissions",
    # (v22) The Claude Code version this session's running process
    # reports, or None: nothing matched is running, or the file carried no
    # version crr can read. Never "" and never a guess.
    "claude_version",
    # (v24) Waiting on the person: None, or {"kind", "message", "since"}
    # (ATTENTION_VIEW_KEYS). Only ever set on a live or parked card. None
    # means "nothing is waiting" only where the payload's
    # `attention_hook_installed` is true.
    "attention",
)
SESSIONS_PAYLOAD_KEYS = (
    "contract", "sessions",
    "auth_state", "auth_expires_in_seconds", "auth_reauth_url",
    "auth_source", "auth_reauth_state",
    "keep_awake",
    # (v24) Is crr's Notification hook in Claude Code's settings (and hooks
    # not switched off there)? True, False, or None when the settings could
    # not be read. Tri-state on purpose: without the hook every card's
    # `attention` is None, and that must not read as "nothing is waiting".
    "attention_hook_installed",
)

DIAGNOSTICS_PAYLOAD_KEYS = (
    "contract",
    "source",
    "summary",
    "boots",
    "prev_boot_errors",
    "host_events",
    "degraded",
    "params",
)

# Archive record (audit P8 — State-first lineage): why/when a revival-bearing
# entry left the active set, with the entry preserved verbatim.
ARCHIVE_RECORD_KEYS = ("v", "reason", "archived_at", "entry")
ARCHIVE_REASONS = (
    "superseded-on-register",
    "superseded-on-launch",
    "gave-up",
    "dismissed",
    "detmuxed",  # deprecated: pre-rename spelling; kept so old records still validate
    "untracked",  # ops.detmux/untrack's current archive reason (terminology: detmux -> untrack)
    "ghost-restored",
    "untmuxed",
    # Terminal (#58). `close` arms a flag the shim's repair loop consumes,
    # and the shim's deregister is what actually stops the reviver. A
    # tmux-revived claude has no shim, so the reviver honours the flag
    # itself and archives under this reason — without it, the watchdog
    # revived the conversation the user had just closed.
    "closed",
    # #99: shell SIGHUP fires deregister before claude may have exited.
    # Revivable — the reviver picks these up like superseded-* records.
    "shell-exited",
    # Terminal (spec 2026-08-29 reviver hardening): the pre-flight found the
    # conversation's transcript CONFIRMED absent — it can never resume, so
    # reviving it would spawn a claude that dies/wedges every boot forever.
    "unresumable",
    # Terminal for the AUTOMATIC reviver, restorable by a human (#147,
    # archive v2): the host-death cap (`host_death_max_revivals`) ran out —
    # the host kept going down shortly after each revival. Distinct from
    # "gave-up" (the strike cap: the session's own revival kept dying) so
    # the lineage says which one happened; `crr reopen --sid` /
    # `--host-crash-loop` and the dashboard restore it.
    "host-crash-loop",
    # Terminal (#167, archive v3): the user ended the conversation with /exit,
    # seen in Claude Code's command history rather than by crr's shim or exit
    # hook. Not retrackable; Adopt from Discoverable brings it back.
    "exited",
)
# The archive version each reason first appeared in. A record stamped
# earlier than its reason's version is a shape no build ever wrote — a
# rewrite that changed the reason but forgot to restamp `v`.
_ARCHIVE_REASON_SINCE = {"host-crash-loop": 2, "exited": 3}


class ContractError(ValueError):
    """A value does not conform to its versioned contract."""


# --------------------------------------------------------------------------
# Session-id shape (audit 2026-07-29 — path-traversal + glob injection).
# --------------------------------------------------------------------------

_SESSION_ID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def valid_session_id(sid: Any) -> bool:
    """True iff ``sid`` is a claude session UUID. Everything crr journals is
    one (injected uuid4 / transcript filename stems), so anything else
    reaching a path or glob is an injection, not a session.

    ``fullmatch`` (not ``match``) is deliberate: ``$`` in a plain ``match``
    also matches just before a trailing newline, so ``match`` alone would
    accept ``"<uuid>\\n"`` — a shape-pin regex with that hole would defeat
    the point of this task.
    """
    return isinstance(sid, str) and bool(_SESSION_ID_RE.fullmatch(sid))


# --------------------------------------------------------------------------
# Small internal helpers (kept private; the public surface is the
# validators + constants only).
# --------------------------------------------------------------------------

def _require_mapping(value: Any, what: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ContractError(f"{what} must be a mapping, got {type(value).__name__}")
    return value


def _require_exact_keys(value: Mapping[str, Any], keys: Iterable[str], what: str) -> None:
    expected = set(keys)
    actual = set(value.keys())
    missing = expected - actual
    unknown = actual - expected
    if missing:
        raise ContractError(f"{what} missing key(s): {sorted(missing)}")
    if unknown:
        raise ContractError(f"{what} has unknown key(s): {sorted(unknown)}")


def _require_type(value: Any, typ: type | tuple[type, ...], what: str) -> None:
    # bool is a subclass of int; reject it where a real int is required.
    if typ is int and isinstance(value, bool):
        raise ContractError(f"{what} must be int, got bool")
    if not isinstance(value, typ):
        names = typ.__name__ if isinstance(typ, type) else "/".join(t.__name__ for t in typ)
        raise ContractError(f"{what} must be {names}, got {type(value).__name__}")


def _require_enum(value: Any, allowed: Iterable[str], what: str) -> None:
    if value not in allowed:
        raise ContractError(f"{what} must be one of {tuple(allowed)}, got {value!r}")


# --------------------------------------------------------------------------
# Journal schema v1 (stored state: state_dir/tabs/<pid>.json).
# --------------------------------------------------------------------------

def validate_journal_entry(entry: Any) -> None:
    """Raise ContractError unless ``entry`` is a valid journal entry (any
    version from 1 to the current one, each with its own key set)."""
    entry = _require_mapping(entry, "journal entry")
    # 'v' selects the key set, so it is checked before the exact-keys pass.
    _require_type(entry.get("v"), int, "journal 'v'")
    if entry["v"] not in (1, 2, 3, 4, JOURNAL_SCHEMA_VERSION):
        raise ContractError(
            f"journal 'v' is {entry['v']}, this build understands 1..{JOURNAL_SCHEMA_VERSION}"
        )
    if entry["v"] >= 5:
        keys = JOURNAL_KEYS
    elif entry["v"] == 4:
        keys = _JOURNAL_KEYS_V4
    elif entry["v"] == 3:
        keys = _JOURNAL_KEYS_V3
    else:
        keys = _JOURNAL_KEYS_V12
    _require_exact_keys(entry, keys, "journal entry")
    if entry["v"] >= 5 and entry["origin"] is not None:
        _require_enum(entry["origin"], JOURNAL_ORIGINS, "journal 'origin'")
    if entry["v"] >= 4:
        for key in ("revived_boot", "revived_at"):
            if entry[key] is not None:
                _require_type(entry[key], str, f"journal '{key}'")
        _require_type(entry["host_deaths"], int, "journal 'host_deaths'")

    _require_type(entry["pid"], int, "journal 'pid'")
    _require_type(entry["boot_id"], str, "journal 'boot_id'")
    _require_type(entry["cwd"], str, "journal 'cwd'")
    _require_enum(entry["host"], HOSTS, "journal 'host'")
    _require_enum(entry["shell"], SHELLS, "journal 'shell'")
    _require_type(entry["last_cmd"], str, "journal 'last_cmd'")
    _require_type(entry["updated"], str, "journal 'updated'")
    _require_type(entry["revive_strikes"], int, "journal 'revive_strikes'")
    # tmux_session is nullable string.
    if entry["tmux_session"] is not None:
        _require_type(entry["tmux_session"], str, "journal 'tmux_session'")

    # claude is nullable: a shell registers at start, before any claude
    # session exists (None). Once present it must be fully formed.
    if entry["claude"] is not None:
        claude = _require_mapping(entry["claude"], "journal 'claude'")
        claude_keys = JOURNAL_CLAUDE_KEYS if entry["v"] >= 2 else _JOURNAL_CLAUDE_KEYS_V1
        _require_exact_keys(claude, claude_keys, "journal 'claude'")
        _require_type(claude["session_id"], str, "journal 'claude.session_id'")
        if not valid_session_id(claude["session_id"]):
            raise ContractError("journal 'claude.session_id' must be a UUID")
        _require_enum(claude["sid_source"], SID_SOURCES, "journal 'claude.sid_source'")
        _require_type(claude["started"], str, "journal 'claude.started'")
        if entry["v"] >= 2:
            _require_type(claude["skip_permissions"], bool, "journal 'claude.skip_permissions'")

    # v3: nullable numeric revival stamp (transcript mtime at last revival).
    if entry["v"] >= 3 and entry["revived_tx_mtime"] is not None:
        if isinstance(entry["revived_tx_mtime"], bool):
            raise ContractError("journal 'revived_tx_mtime' must be int/float, got bool")
        _require_type(entry["revived_tx_mtime"], (int, float), "journal 'revived_tx_mtime'")


# --------------------------------------------------------------------------
# /api/sessions payload.
# --------------------------------------------------------------------------

def validate_session_card(card: Any) -> None:
    """Raise ContractError unless ``card`` is a valid session card."""
    card = _require_mapping(card, "session card")
    _require_exact_keys(card, SESSION_CARD_KEYS, "session card")

    _require_type(card["pid"], int, "session 'pid'")
    _require_enum(card["state"], STATES, "session 'state'")
    _require_type(card["cwd"], str, "session 'cwd'")
    # (#40) An ADOPTED card reports host/shell as "" — adoption never
    # observed a shell registration, so the journal's values must not be
    # repeated as fact. Conditional rather than adding "" to the
    # enums: a NORMAL card with an empty shell is still a contract error,
    # which is the case worth catching.
    if card["adopted"]:
        for field in ("host", "shell"):
            if card[field] != "":
                raise ContractError(
                    f"session '{field}' must be '' on an adopted card "
                    f"(nothing was observed), got {card[field]!r}"
                )
    else:
        _require_enum(card["host"], HOSTS, "session 'host'")
        _require_enum(card["shell"], SHELLS, "session 'shell'")
    _require_type(card["session_id"], str, "session 'session_id'")
    if not valid_session_id(card["session_id"]):
        raise ContractError("session 'session_id' must be a UUID")
    _require_enum(card["sid_source"], SID_SOURCES, "session 'sid_source'")
    _require_type(card["sid8"], str, "session 'sid8'")
    _require_type(card["last_prompt"], str, "session 'last_prompt'")
    _require_type(card["last_reply"], str, "session 'last_reply'")
    _require_type(card["title"], str, "session 'title'")
    _require_type(card["slug"], str, "session 'slug'")
    _require_type(card["model"], str, "session 'model'")
    _require_type(card["updated"], str, "session 'updated'")
    # duplicate_group is nullable: None (not in a group) or a group id string.
    if card["duplicate_group"] is not None:
        _require_type(card["duplicate_group"], str, "session 'duplicate_group'")
    _require_type(card["conflict"], bool, "session 'conflict'")
    _require_type(card["attached"], bool, "session 'attached'")
    if card["tmux_session"] is not None:
        _require_type(card["tmux_session"], str, "session 'tmux_session'")
    # last_active (T-A): a possibly-empty ISO timestamp string — "" is an
    # honest "no timestamped turn seen yet", not a missing value.
    _require_type(card["last_active"], str, "session 'last_active'")
    _require_enum(card["context_pressure"], CONTEXT_PRESSURE_LEVELS, "session 'context_pressure'")
    _require_enum(card["remote_control"], REMOTE_CONTROL_STATES, "session 'remote_control'")
    _require_type(card["waiting_for"], str, "session 'waiting_for'")
    _require_enum(card["autokick"], AUTOKICK_STATES, "session 'autokick'")
    _require_type(card["adopted"], bool, "session 'adopted'")
    _require_type(card["running_elsewhere"], bool, "session 'running_elsewhere'")
    if card["running_elsewhere"] and card["state"] != "crashed":
        raise ContractError(
            f"session 'running_elsewhere' on a {card['state']!r} card: only a "
            "crashed card can be waiting on another copy"
        )
    _require_type(card["can_take_over"], bool, "session 'can_take_over'")
    if card["can_take_over"] and not card["running_elsewhere"]:
        raise ContractError(
            "session 'can_take_over' without 'running_elsewhere': there is no "
            "other copy to stop"
        )
    _require_type(card["skip_permissions"], bool, "session 'skip_permissions'")
    _require_type(card["revive_strikes"], int, "session 'revive_strikes'")
    version = card["claude_version"]
    if version is not None and readable_claude_version(version) != version:
        raise ContractError(
            f"session 'claude_version' must be a version string or null, got {version!r}"
        )
    if card["attention"] is not None:
        validate_attention_view(card["attention"])
        if card["state"] not in ("live", "parked"):
            raise ContractError(
                f"session 'attention' on a {card['state']!r} card: only a running "
                "session can be waiting on anyone"
            )


def _require_attention_message(value: Any, what: str) -> None:
    _require_type(value, str, what)
    if len(value) > ATTENTION_MESSAGE_MAX:
        raise ContractError(f"{what} is longer than {ATTENTION_MESSAGE_MAX} characters")
    if not value.isprintable():       # "" is printable; a newline or ESC is not
        raise ContractError(f"{what} must be one line with no control characters")


def validate_attention_view(view: Any) -> None:
    """Raise ContractError unless ``view`` is a card's ``attention`` (v24)."""
    what = "session 'attention'"
    view = _require_mapping(view, what)
    _require_exact_keys(view, ATTENTION_VIEW_KEYS, what)
    _require_enum(view["kind"], ATTENTION_KINDS, f"{what} 'kind'")
    _require_attention_message(view["message"], f"{what} 'message'")
    _require_type(view["since"], str, f"{what} 'since'")
    if not view["since"]:
        raise ContractError(f"{what} 'since' is empty")


def validate_sessions_payload(payload: Any) -> None:
    """Raise ContractError unless ``payload`` is a valid /api/sessions body."""
    payload = _require_mapping(payload, "/api/sessions payload")
    _require_exact_keys(payload, SESSIONS_PAYLOAD_KEYS, "/api/sessions payload")

    _require_type(payload["contract"], int, "/api/sessions 'contract'")
    if payload["contract"] != SESSIONS_CONTRACT_VERSION:
        raise ContractError(
            f"/api/sessions 'contract' is {payload['contract']}, "
            f"this build serves {SESSIONS_CONTRACT_VERSION}"
        )

    _require_type(payload["sessions"], list, "/api/sessions 'sessions'")
    for card in payload["sessions"]:
        validate_session_card(card)

    # Auth state fields (v15) — global, not per-card.
    _require_enum(payload["auth_state"], AUTH_STATES, "/api/sessions 'auth_state'")
    # v18: which source spoke (P3 — confidence travels with data).
    _require_enum(payload["auth_source"], AUTH_SOURCES, "/api/sessions 'auth_source'")
    if payload["auth_expires_in_seconds"] is not None:
        _require_type(
            payload["auth_expires_in_seconds"], int,
            "/api/sessions 'auth_expires_in_seconds'",
        )
    # v20: where the dashboard reauth stands.
    _require_enum(payload["auth_reauth_state"], REAUTH_STATES,
                  "/api/sessions 'auth_reauth_state'")
    if payload["auth_reauth_url"] is not None:
        _require_type(
            payload["auth_reauth_url"], str,
            "/api/sessions 'auth_reauth_url'",
        )
        if payload["auth_reauth_state"] != "active":
            raise ContractError(
                "/api/sessions 'auth_reauth_url' without an active reauth: "
                "the link's sign-in is not running"
            )
    validate_keep_awake(payload["keep_awake"])
    installed = payload["attention_hook_installed"]
    if installed is not None:
        _require_type(installed, bool, "/api/sessions 'attention_hook_installed'")


def validate_keep_awake(view: Any) -> None:
    """Raise ContractError unless ``view`` is a valid ``keep_awake`` (v21)."""
    what = "/api/sessions 'keep_awake'"
    view = _require_mapping(view, what)
    _require_exact_keys(view, KEEP_AWAKE_KEYS, what)
    _require_enum(view["state"], KEEP_AWAKE_STATES, f"{what} 'state'")
    for key in ("held", "missing"):
        # A list, not any iterable: a bare "sleep" would render as s, l, e, e, p.
        _require_type(view[key], list, f"{what} '{key}'")
        for item in view[key]:
            _require_type(item, str, f"{what} '{key}' item")
    _require_type(view["reason"], str, f"{what} 'reason'")
    if not view["reason"]:
        raise ContractError(f"{what} 'reason' is empty: the reason is the message")
    holding = view["state"] == "holding"
    if holding and not view["held"]:
        raise ContractError(f"{what} is 'holding' with nothing held")
    if not holding and (view["held"] or view["missing"]):
        raise ContractError(
            f"{what} is {view['state']!r} but lists something held or missing"
        )


# --------------------------------------------------------------------------
# /api/diagnostics payload.
# --------------------------------------------------------------------------

def validate_diagnostics_payload(payload: Any) -> None:
    """Raise ContractError unless ``payload`` is a valid /api/diagnostics body."""
    payload = _require_mapping(payload, "/api/diagnostics payload")
    _require_exact_keys(payload, DIAGNOSTICS_PAYLOAD_KEYS, "/api/diagnostics payload")

    _require_type(payload["contract"], int, "/api/diagnostics 'contract'")
    if payload["contract"] != DIAGNOSTICS_CONTRACT_VERSION:
        raise ContractError(
            f"/api/diagnostics 'contract' is {payload['contract']}, "
            f"this build serves {DIAGNOSTICS_CONTRACT_VERSION}"
        )

    _require_type(payload["source"], str, "/api/diagnostics 'source'")
    _require_type(payload["summary"], list, "/api/diagnostics 'summary'")
    _require_type(payload["boots"], list, "/api/diagnostics 'boots'")
    _require_type(payload["prev_boot_errors"], list, "/api/diagnostics 'prev_boot_errors'")
    _require_type(payload["host_events"], list, "/api/diagnostics 'host_events'")
    _require_type(payload["degraded"], list, "/api/diagnostics 'degraded'")
    _require_diagnostics_params(payload["params"])


def _require_diagnostics_params(value: Any) -> None:
    """`params` records the generating caps/lookback/timeout (audit P3/P5):
    the values a source actually queried with, so the payload is
    regenerable/judgeable later instead of losing that lineage the moment
    ``collect()`` returns. A mapping of str keys to scalar (str/int/float)
    values — bool excluded (an int subclass) for the same reason every
    other int field here rejects it.
    """
    value = _require_mapping(value, "/api/diagnostics 'params'")
    for key, val in value.items():
        if not isinstance(key, str):
            raise ContractError(f"/api/diagnostics 'params' key must be str, got {type(key).__name__}")
        if isinstance(val, bool) or not isinstance(val, (str, int, float)):
            raise ContractError(
                f"/api/diagnostics 'params[{key!r}]' must be str/int/float, got {type(val).__name__}"
            )


# --------------------------------------------------------------------------
# Archive record (audit P8 — State-first lineage).
# --------------------------------------------------------------------------

def validate_archive_record(record: Any) -> None:
    """Raise ContractError unless ``record`` is a valid archive record.

    An archive record preserves a revival-bearing journal entry with the
    lineage of why and when it left the active set. The nested entry must
    itself be a valid journal entry and must carry a claude session —
    archiving a claude-less entry would preserve nothing worth reviving.
    """
    record = _require_mapping(record, "archive record")
    _require_exact_keys(record, ARCHIVE_RECORD_KEYS, "archive record")

    _require_type(record["v"], int, "archive 'v'")
    # Any version up to the current one: a record written by an earlier
    # build is still a record this one understands (no migration step).
    # A version from the future is refused — its vocabulary is unknown.
    if not 1 <= record["v"] <= ARCHIVE_CONTRACT_VERSION:
        raise ContractError(
            f"archive 'v' is {record['v']}, this build understands 1..{ARCHIVE_CONTRACT_VERSION}"
        )
    _require_enum(record["reason"], ARCHIVE_REASONS, "archive 'reason'")
    since = _ARCHIVE_REASON_SINCE.get(record["reason"], 1)
    if record["v"] < since:
        raise ContractError(
            f"archive reason {record['reason']!r} needs v>={since}, record says v{record['v']}"
        )
    _require_type(record["archived_at"], str, "archive 'archived_at'")

    validate_journal_entry(record["entry"])
    if record["entry"]["claude"] is None:
        raise ContractError("archive 'entry' must carry a claude session (nothing to revive otherwise)")


# --------------------------------------------------------------------------
# The five lazy API payloads (#36 — run-3 P7). Canonical key lists +
# validators, matching the shape /api/sessions and /api/diagnostics have
# had all along. Exact-key checks in both directions: a DROPPED field is
# the regression these exist to catch, and an unexpected extra one usually
# means a shape changed without its version moving.
# --------------------------------------------------------------------------

DISCOVERABLE_ROW_KEYS = (
    "session_id", "sid8", "cwd", "cwd_source", "last_active",
    "transcript_bytes", "last_prompt", "mtime", "running",
    # (#34) Worktree collapse: dup_count is the group size (1 when this row
    # stands alone); dup_members lists the folded siblings' {session_id, sid8}.
    "dup_count", "dup_members",
)
UNTRACKED_ROW_KEYS = ("session_id", "sid8", "cwd", "archived_at", "last_prompt")
PAGED_PAYLOAD_KEYS = ("contract", "rows", "total", "filtered", "offset", "limit")
RECALL_MATCH_KEYS = ("session_id", "role", "text", "index", "timestamp")
RECALL_PAYLOAD_KEYS = ("contract", "matches", "scanned", "skipped")
EXCLUSIONS_PAYLOAD_KEYS = (
    "contract", "configured", "managed", "config_path", "config_from_file",
)
SETTINGS_PAYLOAD_KEYS = ("contract", "autokick", "resolved", "config_default", "degraded")
ACTION_RESULT_KEYS = ("contract", "ok", "message", "degraded")
FOLDER_RESULT_KEYS = ("contract", "ok", "message", "path")
MACHINE_ROW_KEYS = ("name", "url", "online", "is_self", "os")
MACHINES_PAYLOAD_KEYS = ("contract", "machines")
DIRS_PAYLOAD_KEYS = (
    "contract", "path", "parent", "home", "entries", "hidden", "truncated",
    "trusted", "suggested", "pinned", "pinned_degraded", "limits", "prompt",
    "clone",
)
DIR_ENTRY_KEYS = ("name", "path")
PANE_PAYLOAD_KEYS = (
    "contract", "pid", "session_id", "tmux_session", "state", "detail",
    "text", "truncated", "cols", "rows",
    "input", "input_detail", "input_max_chars", "keys",
    "choices", "choices_digest",
)
PANE_CHOICE_KEYS = ("send", "label")
# What a choice sends: its own number, one digit.
PANE_CHOICE_SENDS = tuple("123456789")
PANE_CHOICE_LABEL_MAX = 120
_PANE_CHOICES_DIGEST_RE = re.compile(r"[0-9a-f]{16}")


def valid_choices_digest(value: Any) -> bool:
    """True iff ``value`` is a digest ``crr.core.pane.find_choices`` makes."""
    return isinstance(value, str) and bool(_PANE_CHOICES_DIGEST_RE.fullmatch(value))


CHAT_PAYLOAD_KEYS = (
    "contract", "pid", "session_id", "state", "detail", "messages",
    "cursor", "earlier", "more", "reset",
    "pane", "pane_detail", "input", "input_detail", "input_max_chars",
)
CHAT_MESSAGE_KEYS = ("role", "text", "timestamp", "tool", "truncated")
CHAT_STATES = ("ok", "no-transcript", "gone", "unknown")
CHAT_ROLES = ("user", "assistant", "tool")
PANE_STATES = ("ok", "not-in-tmux", "gone", "unknown")
PANE_INPUT_STATES = ("allowed", "login-required", "disabled")
CHANGES_PAYLOAD_KEYS = (
    "contract", "pid", "state", "detail", "folder", "root", "branch", "head",
    "files", "files_truncated",
    "unstaged_diff", "unstaged_truncated", "staged_diff", "staged_truncated",
)
CHANGES_FILE_KEYS = ("path", "orig_path", "staged", "unstaged")
CHANGES_STATES = ("ok", "not-a-repo", "no-git", "gone", "unknown")
# What happened to one file, on one side (index against the last commit, or
# folder against the index). `untracked` only ever appears as `unstaged`.
CHANGES_FILE_STATUSES = (
    "modified", "added", "deleted", "renamed", "copied", "type-changed",
    "conflicted", "untracked",
)
UPLOAD_RESULT_KEYS = ("contract", "ok", "message", "path", "name", "bytes")
DIR_PIN_KEYS = ("path", "exists")
DIRS_LIMIT_KEYS = ("prompt_max_bytes", "max_live", "live")
# Whether `POST /api/new-session` would accept a first prompt right now.
# "login-required": the dashboard login is not on (no passphrase set, or
# login pending or switched off), so a prompt would be refused; the picker
# shows why instead of a box that fails on submit.
DIRS_PROMPT_STATES = ("available", "login-required")
# Whether `POST /api/clone` would be attempted right now. "login-required"
# as above; "no-git": there is no `git` where the dashboard runs; "off":
# `new_session_clone = false` (the endpoint answers 503).
DIRS_CLONE_STATES = ("available", "login-required", "no-git", "off")

# A saved start as it is STORED (SAVED_STARTS_STORE_VERSION) and the record
# of its last run.
SAVED_START_KEYS = ("id", "name", "cwd", "prompt", "run_at", "waiting", "last_run",
                    "created")
SAVED_START_RUN_KEYS = ("at", "ok", "message", "scheduled", "missed")
# `GET /api/saved-starts` (SAVED_STARTS_CONTRACT_VERSION). A row is the stored
# entry plus `exists` and `has_prompt`; its `prompt` is nullable where the
# stored one is not.
SAVED_STARTS_PAYLOAD_KEYS = ("contract", "starts", "degraded", "prompt", "limits", "now")
SAVED_START_ROW_KEYS = ("id", "name", "cwd", "exists", "has_prompt", "prompt", "run_at",
                        "waiting", "last_run", "created")
SAVED_STARTS_LIMIT_KEYS = ("max", "name_max_chars", "prompt_max_bytes",
                           "late_grace_minutes")
TUNNEL_PAYLOAD_KEYS = (
    "contract", "provider", "origin", "override", "config_default",
    "cloudflare_tunnel_name", "cloudflare_hostname",
    "override_tunnel_name", "override_hostname", "health",
    "health_detail", "url", "degraded",
)
TUNNEL_HEALTH_STATES = ("up", "down", "unknown", "none")

SERVICE_PAYLOAD_KEYS = (
    "contract", "backend", "reason", "state", "services", "dashboard_url",
    "dashboard_login",
)
SERVICE_UNIT_FIELDS = ("name", "unit", "installed", "enabled", "active")
SERVICE_BACKENDS = ("systemd", "unsupported")
SERVICE_STATES = ("not-installed", "running", "stopped", "partial")

QR_PAYLOAD_KEYS = (
    "contract", "provider", "url", "loopback_url", "hint", "dashboard_reachable",
    "degraded",
)

TRAY_REQUEST_STATES = ("pending", "claimed", "withdrawn", "done")
# What the app is served (`crr tray poll --json`) ...
TRAY_POLL_REQUEST_KEYS = ("id", "argv", "cwd", "title", "created_at", "distro", "profile")
# ... and what crr keeps beside it in tray_queue.json.
TRAY_REQUEST_KEYS = TRAY_POLL_REQUEST_KEYS + ("state", "claimed_at", "result")
TRAY_RESULT_KEYS = ("ok", "detail", "at")
TRAY_QUEUE_KEYS = ("v", "requests")
TRAY_HEARTBEAT_KEYS = ("v", "app_version", "pid", "at")
TRAY_POLL_PAYLOAD_KEYS = ("contract", "poll_interval_seconds", "requests")

CONFIG_PAYLOAD_KEYS = ("contract", "defaults_version", "keys", "degraded")
CONFIG_KEY_FIELDS = ("value", "default", "origin", "type", "apply", "range")
CONFIG_RANGE_FIELDS = ("min", "max", "zero_ok")
# Where a value came from: the crr-owned overlay or a dashboard store
# (override), the user's config.toml (configured), or the built-in (default).
CONFIG_ORIGINS = ("default", "configured", "override")
CONFIG_VALUE_TYPES = ("bool", "int", "float", "str", "list")
# How a changed setting takes effect; crr.core.config.APPLY_RULES documents
# each kind. Lives here (not in config.py) so the validator can check it
# without contracts importing config.
CONFIG_APPLY_KINDS = ("live", "restart-web", "restart-awake", "reinstall",
                      "windows-installer", "fixed")


def _require_contract(payload: Mapping[str, Any], expected: int, what: str) -> None:
    got = payload["contract"]
    if isinstance(got, bool) or not isinstance(got, int):
        raise ContractError(f"{what} 'contract' must be an int, got {type(got).__name__}")
    if got != expected:
        raise ContractError(
            f"{what} 'contract' is {got}, this build serves {expected}"
        )


def _validate_paged(payload: Any, expected: int, row_keys: tuple[str, ...], what: str) -> None:
    """Shared validator for the two paged, row-bearing panels.

    `/api/discoverable` and `/api/untracked` back the SAME dashboard modal
    and were deliberately built to the same paging shape, so they share a
    validator rather than carrying two copies that could drift apart —
    which is the failure mode this whole file exists to prevent.
    """
    payload = _require_mapping(payload, f"{what} payload")
    _require_exact_keys(payload, PAGED_PAYLOAD_KEYS, f"{what} payload")
    _require_contract(payload, expected, what)
    _require_type(payload["rows"], list, f"{what} 'rows'")
    for field in ("total", "filtered", "offset", "limit"):
        value = payload[field]
        if isinstance(value, bool) or not isinstance(value, int):
            raise ContractError(f"{what} '{field}' must be an int, got {type(value).__name__}")
        if value < 0:
            raise ContractError(f"{what} '{field}' must be >= 0, got {value}")
    for row in payload["rows"]:
        row = _require_mapping(row, f"{what} row")
        _require_exact_keys(row, row_keys, f"{what} row")
        if not valid_session_id(row["session_id"]):
            raise ContractError(f"{what} row 'session_id' is not a session id")
        _require_type(row["sid8"], str, f"{what} row 'sid8'")
        _require_type(row["cwd"], str, f"{what} row 'cwd'")
        if "cwd_source" in row_keys:
            _require_enum(row["cwd_source"], CWD_SOURCES, f"{what} row 'cwd_source'")
        _require_type(row["last_prompt"], str, f"{what} row 'last_prompt'")
        if "dup_count" in row_keys:
            count = row["dup_count"]
            if isinstance(count, bool) or not isinstance(count, int) or count < 1:
                raise ContractError(f"{what} row 'dup_count' must be an int >= 1")
            _require_type(row["dup_members"], list, f"{what} row 'dup_members'")


def validate_discoverable_payload(payload: Any) -> None:
    _validate_paged(payload, DISCOVERABLE_CONTRACT_VERSION,
                    DISCOVERABLE_ROW_KEYS, "/api/discoverable")


def validate_untracked_payload(payload: Any) -> None:
    _validate_paged(payload, UNTRACKED_CONTRACT_VERSION,
                    UNTRACKED_ROW_KEYS, "/api/untracked")


def validate_host_crash_loop_payload(payload: Any) -> None:
    _validate_paged(payload, HOST_CRASH_LOOP_CONTRACT_VERSION,
                    UNTRACKED_ROW_KEYS, "/api/host-crash-loop")


def validate_recall_payload(payload: Any) -> None:
    """`scanned`/`skipped` are the lineage half of this payload: how many
    transcripts were actually searched, and how many the budget left
    unsearched. They are contracted for that reason — dropping them would
    turn a partial sweep into a silently complete-looking one."""
    payload = _require_mapping(payload, "/api/recall payload")
    _require_exact_keys(payload, RECALL_PAYLOAD_KEYS, "/api/recall payload")
    _require_contract(payload, RECALL_CONTRACT_VERSION, "/api/recall")
    _require_type(payload["matches"], list, "/api/recall 'matches'")
    for field in ("scanned", "skipped"):
        value = payload[field]
        if isinstance(value, bool) or not isinstance(value, int):
            raise ContractError(f"/api/recall '{field}' must be an int, got {type(value).__name__}")
        if value < 0:
            raise ContractError(f"/api/recall '{field}' must be >= 0, got {value}")
    for match in payload["matches"]:
        match = _require_mapping(match, "/api/recall match")
        _require_exact_keys(match, RECALL_MATCH_KEYS, "/api/recall match")
        _require_type(match["role"], str, "/api/recall match 'role'")
        _require_type(match["text"], str, "/api/recall match 'text'")


def validate_exclusions_payload(payload: Any) -> None:
    """`configured` vs `managed` is this payload's provenance split — which
    entries came from the user's own config.toml and which the dashboard
    wrote. Contracted so the two can never be merged into one anonymous
    list, which would lose which ones the web is allowed to edit."""
    payload = _require_mapping(payload, "/api/exclusions payload")
    _require_exact_keys(payload, EXCLUSIONS_PAYLOAD_KEYS, "/api/exclusions payload")
    _require_contract(payload, EXCLUSIONS_CONTRACT_VERSION, "/api/exclusions")
    for field in ("configured", "managed"):
        _require_type(payload[field], list, f"/api/exclusions '{field}'")
        for entry in payload[field]:
            _require_type(entry, str, f"/api/exclusions '{field}' entry")
    _require_type(payload["config_path"], str, "/api/exclusions 'config_path'")
    _require_type(payload["config_from_file"], bool, "/api/exclusions 'config_from_file'")


def validate_action_result(payload: Any) -> None:
    """The result envelope served by /api/action and /api/sid-action (#55).

    `degraded` is contracted rather than optional because it is the whole
    difference between "reopened, and here is your tab" and "reopened, and
    the tab never came" — a client that silently drops it renders a partial
    failure as a plain success, which is the bug #49 existed to fix.
    """
    payload = _require_mapping(payload, "action result")
    _require_exact_keys(payload, ACTION_RESULT_KEYS, "action result")
    _require_contract(payload, ACTION_CONTRACT_VERSION, "action result")
    for field in ("ok", "degraded"):
        _require_type(payload[field], bool, f"action result '{field}'")
    _require_type(payload["message"], str, "action result 'message'")


def validate_folder_result(payload: Any) -> None:
    """The result of /api/mkdir and /api/clone. `path` and `ok` cannot
    disagree: a success names the folder it made, and a refusal names
    none, so a client can never walk into a folder that was not created."""
    payload = _require_mapping(payload, "folder result")
    _require_exact_keys(payload, FOLDER_RESULT_KEYS, "folder result")
    _require_contract(payload, FOLDER_RESULT_CONTRACT_VERSION, "folder result")
    _require_type(payload["ok"], bool, "folder result 'ok'")
    _require_type(payload["message"], str, "folder result 'message'")
    if payload["ok"]:
        _require_type(payload["path"], str, "folder result 'path'")
        if not payload["path"].startswith("/"):
            raise ContractError("folder result 'path' must be an absolute path")
    elif payload["path"] is not None:
        raise ContractError("folder result 'path' must be null when 'ok' is false")


def validate_settings_payload(payload: Any) -> None:
    """`autokick` is NULLABLE on purpose: None means "never set, falls back
    to config", which is a different state from an explicit False. `degraded`
    is contracted because a Settings modal that cannot say the store is
    unreadable would show a switch that does nothing."""
    payload = _require_mapping(payload, "/api/settings payload")
    _require_exact_keys(payload, SETTINGS_PAYLOAD_KEYS, "/api/settings payload")
    _require_contract(payload, SETTINGS_CONTRACT_VERSION, "/api/settings")
    if payload["autokick"] is not None:
        _require_type(payload["autokick"], bool, "/api/settings 'autokick'")
    for field in ("resolved", "config_default", "degraded"):
        _require_type(payload[field], bool, f"/api/settings '{field}'")


def validate_tunnel_payload(payload: Any) -> None:
    """`override` and `url` are nullable; `provider` may be "invalid" when a
    hand-edited override names an unknown provider — the GET must render the
    problem, never 500 on it (same never-500 posture as /api/settings)."""
    payload = _require_mapping(payload, "/api/tunnel payload")
    _require_exact_keys(payload, TUNNEL_PAYLOAD_KEYS, "/api/tunnel payload")
    _require_contract(payload, TUNNEL_PAYLOAD_CONTRACT_VERSION, "/api/tunnel")
    for field in ("provider", "origin", "config_default",
                  "cloudflare_tunnel_name", "cloudflare_hostname",
                  "health", "health_detail"):
        _require_type(payload[field], str, f"/api/tunnel '{field}'")
    _require_enum(payload["health"], TUNNEL_HEALTH_STATES, "/api/tunnel 'health'")
    _require_type(payload["degraded"], bool, "/api/tunnel 'degraded'")
    for nullable in ("override", "override_tunnel_name", "override_hostname"):
        if payload[nullable] is not None:
            _require_type(payload[nullable], str, f"/api/tunnel '{nullable}'")
    if payload["url"] is not None:
        _require_type(payload["url"], str, "/api/tunnel 'url'")


# --------------------------------------------------------------------------
# `crr config --effective --json` payload.
# --------------------------------------------------------------------------

def _config_value_matches(value: Any, type_name: str) -> bool:
    if type_name == "bool":
        return isinstance(value, bool)
    if type_name == "int":
        return isinstance(value, int) and not isinstance(value, bool)
    if type_name == "float":
        # NaN and Infinity are not JSON; a strict parser rejects the payload.
        return isinstance(value, float) and math.isfinite(value)
    if type_name == "str":
        return isinstance(value, str)
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


def _config_value_type_name(value: Any, type_name: str) -> str:
    """What a mismatched value actually was; names a list's odd element."""
    if type_name == "float" and isinstance(value, float):
        return f"a non-finite float ({value!r})"
    if type_name == "list" and isinstance(value, list):
        bad = next(v for v in value if not isinstance(v, str))
        return f"a list with a {type(bad).__name__} element"
    return type(value).__name__


def _validate_config_range(fields: Mapping[str, Any], what: str) -> None:
    """A numeric key declares a well-formed ``range`` that holds its own
    ``value`` and ``default``; any other key declares none."""
    type_name, rng = fields["type"], fields["range"]
    if type_name not in ("int", "float"):
        if rng is not None:
            raise ContractError(f"{what} 'range' must be null for a {type_name} setting")
        return
    rng = _require_mapping(rng, f"{what} 'range'")
    _require_exact_keys(rng, CONFIG_RANGE_FIELDS, f"{what} 'range'")
    _require_type(rng["zero_ok"], bool, f"{what} 'range' 'zero_ok'")
    for bound in ("min", "max"):
        if not _config_value_matches(rng[bound], type_name):
            raise ContractError(
                f"{what} 'range' '{bound}' must be {type_name}, "
                f"got {_config_value_type_name(rng[bound], type_name)}")
    if not 0 < rng["min"] <= rng["max"]:
        raise ContractError(
            f"{what} 'range' must have 0 < min <= max, "
            f"got min {rng['min']!r} and max {rng['max']!r}")
    for field in ("value", "default"):
        number = fields[field]
        if not (rng["min"] <= number <= rng["max"] or (rng["zero_ok"] and number == 0)):
            raise ContractError(f"{what} '{field}' {number!r} is outside its range")


def validate_config_payload(payload: Any) -> None:
    """Raise ContractError unless ``payload`` is a valid `crr config
    --effective --json` body. Each key's ``value`` and ``default`` must have
    the key's declared ``type``, so a consumer can render the row from the
    payload alone; a numeric key's must also sit inside its ``range``."""
    payload = _require_mapping(payload, "config payload")
    _require_exact_keys(payload, CONFIG_PAYLOAD_KEYS, "config payload")
    _require_contract(payload, CONFIG_CONTRACT_VERSION, "config")
    _require_type(payload["defaults_version"], int, "config 'defaults_version'")
    _require_type(payload["degraded"], bool, "config 'degraded'")
    keys = _require_mapping(payload["keys"], "config 'keys'")
    for name, fields in keys.items():
        what = f"config key '{name}'"
        fields = _require_mapping(fields, what)
        _require_exact_keys(fields, CONFIG_KEY_FIELDS, what)
        _require_enum(fields["origin"], CONFIG_ORIGINS, f"{what} 'origin'")
        _require_enum(fields["type"], CONFIG_VALUE_TYPES, f"{what} 'type'")
        _require_enum(fields["apply"], CONFIG_APPLY_KINDS, f"{what} 'apply'")
        for field in ("value", "default"):
            if not _config_value_matches(fields[field], fields["type"]):
                expected = "list of str" if fields["type"] == "list" else fields["type"]
                raise ContractError(
                    f"{what} '{field}' must be {expected}, "
                    f"got {_config_value_type_name(fields[field], fields['type'])}")
        _validate_config_range(fields, what)


def validate_service_payload(payload: Any) -> None:
    """Raise ContractError unless ``payload`` is a valid `crr service status
    --json` body."""
    payload = _require_mapping(payload, "service payload")
    _require_exact_keys(payload, SERVICE_PAYLOAD_KEYS, "service payload")
    _require_contract(payload, SERVICE_CONTRACT_VERSION, "service")
    _require_enum(payload["backend"], SERVICE_BACKENDS, "service 'backend'")
    _require_type(payload["reason"], str, "service 'reason'")
    _require_enum(payload["state"], SERVICE_STATES, "service 'state'")
    _require_type(payload["dashboard_url"], str, "service 'dashboard_url'")
    _require_type(payload["dashboard_login"], bool, "service 'dashboard_login'")
    _require_type(payload["services"], list, "service 'services'")
    for i, row in enumerate(payload["services"]):
        what = f"service 'services'[{i}]"
        row = _require_mapping(row, what)
        _require_exact_keys(row, SERVICE_UNIT_FIELDS, what)
        for field in ("name", "unit"):
            _require_type(row[field], str, f"{what} '{field}'")
        for field in ("installed", "enabled", "active"):
            _require_type(row[field], bool, f"{what} '{field}'")


def validate_qr_payload(payload: Any) -> None:
    """Raise ContractError unless ``payload`` is a valid `crr qr --json` body."""
    payload = _require_mapping(payload, "qr payload")
    _require_exact_keys(payload, QR_PAYLOAD_KEYS, "qr payload")
    _require_contract(payload, QR_CONTRACT_VERSION, "qr")
    for field in ("provider", "url", "hint"):
        _require_type(payload[field], (str, type(None)), f"qr '{field}'")
    _require_type(payload["loopback_url"], str, "qr 'loopback_url'")
    _require_type(payload["dashboard_reachable"], bool, "qr 'dashboard_reachable'")
    _require_type(payload["degraded"], bool, "qr 'degraded'")


# --------------------------------------------------------------------------
# /api/machines payload (launcher machines panel).
# --------------------------------------------------------------------------

def validate_machines_payload(payload: Any) -> None:
    """Raise ContractError unless ``payload`` is a valid /api/machines body."""
    payload = _require_mapping(payload, "/api/machines payload")
    _require_exact_keys(payload, MACHINES_PAYLOAD_KEYS, "/api/machines payload")
    _require_type(payload["contract"], int, "/api/machines 'contract'")
    if payload["contract"] != MACHINES_CONTRACT_VERSION:
        raise ContractError(
            f"/api/machines 'contract' is {payload['contract']}, "
            f"this build serves {MACHINES_CONTRACT_VERSION}"
        )
    _require_type(payload["machines"], list, "/api/machines 'machines'")
    for row in payload["machines"]:
        row = _require_mapping(row, "/api/machines row")
        _require_exact_keys(row, MACHINE_ROW_KEYS, "/api/machines row")


def validate_dirs_payload(payload: Any) -> None:
    """Raise ContractError unless ``payload`` is a valid /api/dirs body."""
    payload = _require_mapping(payload, "/api/dirs payload")
    _require_exact_keys(payload, DIRS_PAYLOAD_KEYS, "/api/dirs payload")
    _require_contract(payload, DIRS_CONTRACT_VERSION, "/api/dirs")
    _require_type(payload["path"], str, "/api/dirs 'path'")
    if payload["parent"] is not None:
        _require_type(payload["parent"], str, "/api/dirs 'parent'")
    _require_type(payload["home"], str, "/api/dirs 'home'")
    _require_type(payload["hidden"], bool, "/api/dirs 'hidden'")
    _require_type(payload["truncated"], bool, "/api/dirs 'truncated'")
    if payload["trusted"] is not None:
        _require_type(payload["trusted"], bool, "/api/dirs 'trusted'")
    _require_type(payload["entries"], list, "/api/dirs 'entries'")
    for row in payload["entries"]:
        row = _require_mapping(row, "/api/dirs entry")
        _require_exact_keys(row, DIR_ENTRY_KEYS, "/api/dirs entry")
        _require_type(row["name"], str, "/api/dirs entry 'name'")
        _require_type(row["path"], str, "/api/dirs entry 'path'")
    _require_type(payload["suggested"], list, "/api/dirs 'suggested'")
    for item in payload["suggested"]:
        _require_type(item, str, "/api/dirs 'suggested' item")
    _require_type(payload["pinned"], list, "/api/dirs 'pinned'")
    for row in payload["pinned"]:
        row = _require_mapping(row, "/api/dirs pinned folder")
        _require_exact_keys(row, DIR_PIN_KEYS, "/api/dirs pinned folder")
        _require_type(row["path"], str, "/api/dirs pinned folder 'path'")
        if row["exists"] is not None:
            _require_type(row["exists"], bool, "/api/dirs pinned folder 'exists'")
    _require_type(payload["pinned_degraded"], bool, "/api/dirs 'pinned_degraded'")
    limits = _require_mapping(payload["limits"], "/api/dirs 'limits'")
    _require_exact_keys(limits, DIRS_LIMIT_KEYS, "/api/dirs 'limits'")
    _require_type(limits["prompt_max_bytes"], int, "/api/dirs 'limits.prompt_max_bytes'")
    if limits["prompt_max_bytes"] < 1:
        raise ContractError("/api/dirs 'limits.prompt_max_bytes' must be >= 1")
    _require_type(limits["max_live"], int, "/api/dirs 'limits.max_live'")
    if limits["max_live"] < 0:
        raise ContractError("/api/dirs 'limits.max_live' must be >= 0")
    if limits["live"] is not None:
        _require_type(limits["live"], int, "/api/dirs 'limits.live'")
        if limits["live"] < 0:
            raise ContractError("/api/dirs 'limits.live' must be >= 0")
    _require_enum(payload["prompt"], DIRS_PROMPT_STATES, "/api/dirs 'prompt'")
    _require_enum(payload["clone"], DIRS_CLONE_STATES, "/api/dirs 'clone'")


def _require_pid(value: Any, what: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ContractError(f"{what} must be a positive integer, got {value!r}")


def _require_input_fields(payload: Mapping[str, Any], what: str) -> None:
    """The typing-policy fields the pane and chat payloads share."""
    _require_enum(payload["input"], PANE_INPUT_STATES, f"{what} 'input'")
    _require_type(payload["input_detail"], str, f"{what} 'input_detail'")
    # A refusal always says why; an allowed input has nothing to explain.
    if (payload["input"] == "allowed") != (payload["input_detail"] == ""):
        raise ContractError(f"{what} 'input_detail' must be empty exactly when input is allowed")
    _require_pid(payload["input_max_chars"], f"{what} 'input_max_chars'")


def validate_pane_payload(payload: Any) -> None:
    """Raise ContractError unless ``payload`` is a valid /api/pane body."""
    what = "/api/pane"
    payload = _require_mapping(payload, f"{what} payload")
    _require_exact_keys(payload, PANE_PAYLOAD_KEYS, f"{what} payload")
    _require_contract(payload, PANE_CONTRACT_VERSION, what)
    _require_pid(payload["pid"], f"{what} 'pid'")
    for key in ("session_id", "tmux_session"):
        if payload[key] is not None:
            _require_type(payload[key], str, f"{what} '{key}'")
    _require_enum(payload["state"], PANE_STATES, f"{what} 'state'")
    _require_type(payload["detail"], str, f"{what} 'detail'")
    _require_type(payload["text"], str, f"{what} 'text'")
    _require_type(payload["truncated"], bool, f"{what} 'truncated'")
    for key in ("cols", "rows"):
        if payload[key] is not None:
            _require_pid(payload[key], f"{what} '{key}'")
    if payload["state"] != "ok":
        # Only a confirmed-live pane has text, and every other state says why.
        if payload["text"] or payload["truncated"]:
            raise ContractError(f"{what} carries pane text in state {payload['state']!r}")
        if not payload["detail"]:
            raise ContractError(f"{what} state {payload['state']!r} needs a 'detail'")
    _require_input_fields(payload, what)
    _require_type(payload["keys"], list, f"{what} 'keys'")
    for key in payload["keys"]:
        _require_type(key, str, f"{what} 'keys' item")
    # (v2) A prompt's own numbered options.
    choices = payload["choices"]
    _require_type(choices, list, f"{what} 'choices'")
    for n, choice in enumerate(choices, start=1):
        choice = _require_mapping(choice, f"{what} 'choices' item")
        _require_exact_keys(choice, PANE_CHOICE_KEYS, f"{what} 'choices' item")
        # Numbered 1..N in order: the digit sent is the number shown.
        if choice["send"] != str(n):
            raise ContractError(
                f"{what} 'choices' item {n} sends {choice['send']!r}, not its own number")
        _require_type(choice["label"], str, f"{what} 'choices' item 'label'")
        if not choice["label"] or len(choice["label"]) > PANE_CHOICE_LABEL_MAX:
            raise ContractError(
                f"{what} 'choices' item 'label' must be 1..{PANE_CHOICE_LABEL_MAX} characters")
    if choices:
        if payload["state"] != "ok":
            raise ContractError(f"{what} offers choices in state {payload['state']!r}")
        if not 2 <= len(choices) <= len(PANE_CHOICE_SENDS):
            raise ContractError(
                f"{what} 'choices' must be empty or 2..{len(PANE_CHOICE_SENDS)} options")
        if not valid_choices_digest(payload["choices_digest"]):
            raise ContractError(f"{what} 'choices_digest' must name the prompt the choices are from")
    elif payload["choices_digest"] != "":
        raise ContractError(f"{what} 'choices_digest' without choices")


_CHAT_CURSOR_RE = re.compile(r"[0-9]{1,15}\.[0-9a-f]{16}")


def validate_chat_payload(payload: Any) -> None:
    """Raise ContractError unless ``payload`` is a valid /api/chat body."""
    what = "/api/chat"
    payload = _require_mapping(payload, f"{what} payload")
    _require_exact_keys(payload, CHAT_PAYLOAD_KEYS, f"{what} payload")
    _require_contract(payload, CHAT_CONTRACT_VERSION, what)
    _require_pid(payload["pid"], f"{what} 'pid'")
    if payload["session_id"] is not None:
        _require_type(payload["session_id"], str, f"{what} 'session_id'")
    _require_enum(payload["state"], CHAT_STATES, f"{what} 'state'")
    _require_type(payload["detail"], str, f"{what} 'detail'")
    _require_type(payload["messages"], list, f"{what} 'messages'")
    for message in payload["messages"]:
        message = _require_mapping(message, f"{what} message")
        _require_exact_keys(message, CHAT_MESSAGE_KEYS, f"{what} message")
        _require_enum(message["role"], CHAT_ROLES, f"{what} message 'role'")
        for key in ("text", "timestamp", "tool"):
            _require_type(message[key], str, f"{what} message '{key}'")
        _require_type(message["truncated"], bool, f"{what} message 'truncated'")
        # A tool marker names its tool; nothing else carries one.
        if (message["role"] == "tool") != bool(message["tool"]):
            raise ContractError(f"{what} message 'tool' must be set exactly for role 'tool'")
    for key in ("cursor", "earlier"):
        value = payload[key]
        if value is not None and not (
                isinstance(value, str) and _CHAT_CURSOR_RE.fullmatch(value)):
            raise ContractError(f"{what} '{key}' must be a cursor or null, got {value!r}")
    _require_type(payload["more"], bool, f"{what} 'more'")
    _require_type(payload["reset"], bool, f"{what} 'reset'")
    if payload["state"] != "ok":
        # Only a transcript that was read has messages, and every other
        # state says why.
        if payload["messages"] or payload["more"] or payload["earlier"] is not None:
            raise ContractError(f"{what} carries messages in state {payload['state']!r}")
        if not payload["detail"]:
            raise ContractError(f"{what} state {payload['state']!r} needs a 'detail'")
    if payload["state"] == "unknown" and payload["reset"]:
        raise ContractError(f"{what} must not reset the client on an unknown state")
    _require_enum(payload["pane"], PANE_STATES, f"{what} 'pane'")
    _require_type(payload["pane_detail"], str, f"{what} 'pane_detail'")
    if (payload["pane"] == "ok") != (payload["pane_detail"] == ""):
        raise ContractError(f"{what} 'pane_detail' must be empty exactly when pane is ok")
    _require_input_fields(payload, what)


def validate_changes_payload(payload: Any) -> None:
    """Raise ContractError unless ``payload`` is a valid /api/changes body."""
    what = "/api/changes"
    payload = _require_mapping(payload, f"{what} payload")
    _require_exact_keys(payload, CHANGES_PAYLOAD_KEYS, f"{what} payload")
    _require_contract(payload, CHANGES_CONTRACT_VERSION, what)
    _require_pid(payload["pid"], f"{what} 'pid'")
    _require_enum(payload["state"], CHANGES_STATES, f"{what} 'state'")
    _require_type(payload["detail"], str, f"{what} 'detail'")
    for key in ("folder", "root", "branch", "head"):
        if payload[key] is not None:
            _require_type(payload[key], str, f"{what} '{key}'")
    _require_type(payload["files"], list, f"{what} 'files'")
    for entry in payload["files"]:
        entry = _require_mapping(entry, f"{what} file")
        _require_exact_keys(entry, CHANGES_FILE_KEYS, f"{what} file")
        _require_type(entry["path"], str, f"{what} file 'path'")
        if not entry["path"]:
            raise ContractError(f"{what} file 'path' must not be empty")
        if entry["orig_path"] is not None:
            _require_type(entry["orig_path"], str, f"{what} file 'orig_path'")
        for side in ("staged", "unstaged"):
            if entry[side] is not None:
                _require_enum(entry[side], CHANGES_FILE_STATUSES, f"{what} file '{side}'")
        if entry["staged"] is None and entry["unstaged"] is None:
            raise ContractError(f"{what} file {entry['path']!r} names no change")
        if entry["staged"] == "untracked":
            raise ContractError(f"{what} file 'staged' cannot be 'untracked'")
    for key in ("files_truncated", "unstaged_truncated", "staged_truncated"):
        _require_type(payload[key], bool, f"{what} '{key}'")
    for key in ("unstaged_diff", "staged_diff"):
        _require_type(payload[key], str, f"{what} '{key}'")
    if payload["state"] == "ok":
        if payload["detail"]:
            raise ContractError(f"{what} 'detail' must be empty when the state is ok")
        for key in ("folder", "root"):
            if payload[key] is None:
                raise ContractError(f"{what} '{key}' must be set when the state is ok")
    else:
        # Only a repository git answered for has anything to show, and every
        # other state says why.
        if not payload["detail"]:
            raise ContractError(f"{what} state {payload['state']!r} needs a 'detail'")
        if payload["files"] or payload["unstaged_diff"] or payload["staged_diff"] \
                or payload["files_truncated"] or payload["unstaged_truncated"] \
                or payload["staged_truncated"]:
            raise ContractError(f"{what} carries changes in state {payload['state']!r}")
        for key in ("root", "branch", "head"):
            if payload[key] is not None:
                raise ContractError(f"{what} '{key}' must be null in state "
                                    f"{payload['state']!r}")


def validate_upload_result(payload: Any) -> None:
    """The result of /api/upload. `ok` and the three facts about the file
    cannot disagree: a success names the file it wrote, a refusal names
    none."""
    what = "upload result"
    payload = _require_mapping(payload, what)
    _require_exact_keys(payload, UPLOAD_RESULT_KEYS, what)
    _require_contract(payload, UPLOAD_RESULT_CONTRACT_VERSION, what)
    _require_type(payload["ok"], bool, f"{what} 'ok'")
    _require_type(payload["message"], str, f"{what} 'message'")
    if payload["ok"]:
        _require_type(payload["path"], str, f"{what} 'path'")
        _require_type(payload["name"], str, f"{what} 'name'")
        if not payload["path"].startswith("/"):
            raise ContractError(f"{what} 'path' must be an absolute path")
        if not payload["name"] or "/" in payload["name"] \
                or not payload["path"].endswith("/" + payload["name"]):
            raise ContractError(f"{what} 'name' must be the last part of 'path'")
        _require_pid(payload["bytes"], f"{what} 'bytes'")
    else:
        for key in ("path", "name", "bytes"):
            if payload[key] is not None:
                raise ContractError(f"{what} '{key}' must be null when 'ok' is false")


# --------------------------------------------------------------------------
# Saved starts (see SAVED_STARTS_STORE_VERSION, SAVED_STARTS_CONTRACT_VERSION).
# --------------------------------------------------------------------------

def utc_instant(value: Any) -> datetime | None:
    """``value`` as an aware UTC datetime if it is an ISO-8601 string that
    names an instant IN UTC (offset zero), else None. A string with no
    offset names no instant, and one with another offset is not the stored
    form."""
    if not isinstance(value, str):
        return None
    try:
        when = datetime.fromisoformat(value)
    except ValueError:
        return None
    if when.tzinfo is None or when.utcoffset() != timedelta(0):
        return None
    return when


def _require_utc_instant(value: Any, what: str) -> None:
    if utc_instant(value) is None:
        raise ContractError(f"{what} must be an ISO-8601 instant in UTC, got {value!r}")


def _validate_saved_start_run(run: Any, what: str) -> None:
    run = _require_mapping(run, what)
    _require_exact_keys(run, SAVED_START_RUN_KEYS, what)
    _require_utc_instant(run["at"], f"{what} 'at'")
    if run["ok"] is not None:
        _require_type(run["ok"], bool, f"{what} 'ok'")
    _require_type(run["message"], str, f"{what} 'message'")
    _require_type(run["scheduled"], bool, f"{what} 'scheduled'")
    _require_type(run["missed"], bool, f"{what} 'missed'")
    # A missed start is a scheduled one that was not attempted: it cannot
    # also be a success, an unknown, or a tap.
    if run["missed"] and (run["ok"] is not False or not run["scheduled"]):
        raise ContractError(f"{what} 'missed' needs 'ok' false and 'scheduled' true")


def _validate_saved_start_fields(entry: Mapping[str, Any], what: str) -> None:
    """The fields a stored entry and a listed row share."""
    if not valid_session_id(entry["id"]):       # a crr-generated UUID
        raise ContractError(f"{what} 'id' is not a UUID")
    if not isinstance(entry["name"], str) or not entry["name"]:
        raise ContractError(f"{what} 'name' must be a non-empty string")
    if not isinstance(entry["cwd"], str) or not entry["cwd"].startswith("/"):
        raise ContractError(f"{what} 'cwd' must be an absolute path")
    if entry["run_at"] is not None:
        _require_utc_instant(entry["run_at"], f"{what} 'run_at'")
    if entry["waiting"] is not None:
        _require_type(entry["waiting"], str, f"{what} 'waiting'")
    if entry["last_run"] is not None:
        _validate_saved_start_run(entry["last_run"], f"{what} 'last_run'")
    _require_utc_instant(entry["created"], f"{what} 'created'")


def validate_saved_start(entry: Any) -> None:
    """Raise ContractError unless ``entry`` is a stored saved start this
    build can read. The name and folder rules a NEW entry must pass are
    ``crr.core.saved_starts``'s; this is the shape."""
    entry = _require_mapping(entry, "saved start")
    _require_exact_keys(entry, SAVED_START_KEYS, "saved start")
    _validate_saved_start_fields(entry, "saved start")
    _require_type(entry["prompt"], str, "saved start 'prompt'")


def validate_saved_starts_payload(payload: Any) -> None:
    """Raise ContractError unless ``payload`` is a valid /api/saved-starts
    body."""
    what = "/api/saved-starts"
    payload = _require_mapping(payload, f"{what} payload")
    _require_exact_keys(payload, SAVED_STARTS_PAYLOAD_KEYS, f"{what} payload")
    _require_contract(payload, SAVED_STARTS_CONTRACT_VERSION, what)
    _require_type(payload["degraded"], bool, f"{what} 'degraded'")
    _require_enum(payload["prompt"], DIRS_PROMPT_STATES, f"{what} 'prompt'")
    _require_utc_instant(payload["now"], f"{what} 'now'")
    limits = _require_mapping(payload["limits"], f"{what} 'limits'")
    _require_exact_keys(limits, SAVED_STARTS_LIMIT_KEYS, f"{what} 'limits'")
    for key in SAVED_STARTS_LIMIT_KEYS:
        value = limits[key]
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ContractError(f"{what} 'limits.{key}' must be an int >= 1")
    _require_type(payload["starts"], list, f"{what} 'starts'")
    seen: set[str] = set()
    for row in payload["starts"]:
        row = _require_mapping(row, f"{what} row")
        _require_exact_keys(row, SAVED_START_ROW_KEYS, f"{what} row")
        _validate_saved_start_fields(row, f"{what} row")
        if row["id"] in seen:
            raise ContractError(f"{what} row 'id' {row['id']} is listed twice")
        seen.add(row["id"])
        if row["exists"] is not None:
            _require_type(row["exists"], bool, f"{what} row 'exists'")
        _require_type(row["has_prompt"], bool, f"{what} row 'has_prompt'")
        # The text travels only with "available", and never disagrees with
        # the flag: a consumer can trust either one.
        if payload["prompt"] == "available":
            _require_type(row["prompt"], str, f"{what} row 'prompt'")
            if bool(row["prompt"]) != row["has_prompt"]:
                raise ContractError(f"{what} row 'has_prompt' disagrees with 'prompt'")
        elif row["prompt"] is not None:
            raise ContractError(
                f"{what} row 'prompt' must be null when the payload's 'prompt' is "
                "'login-required'")


# --------------------------------------------------------------------------
# Holder hold flag (Windows side, see HOLDER_HOLD_STORE_VERSION).
# --------------------------------------------------------------------------

def validate_holder_hold(record: Any) -> None:
    """Raise ContractError unless ``record`` is a valid v1 hold flag."""
    record = _require_mapping(record, "holder hold")
    if not exact_version(record.get("v"), HOLDER_HOLD_STORE_VERSION):
        raise ContractError(f"holder hold 'v' must be {HOLDER_HOLD_STORE_VERSION}")
    _require_enum(record.get("mode"), HOLDER_HOLD_MODES, "holder hold 'mode'")
    extra = {"pause": ("until",), "stop": (), "until-reboot": ("boot",)}[record["mode"]]
    _require_exact_keys(record, ("v", "mode", "set_at") + extra, "holder hold")
    for key in ("set_at",) + extra:
        _require_type(record[key], int, f"holder hold '{key}'")
        if isinstance(record[key], bool):
            raise ContractError(f"holder hold '{key}' must be int, got bool")


# --------------------------------------------------------------------------
# A recorded deliberate end (see SESSION_END_STORE_VERSION).
# --------------------------------------------------------------------------

def validate_session_end_record(record: Any) -> None:
    """Raise ContractError unless ``record`` is a session-end record this
    build can read. Which reasons count as deliberate is not decided here:
    ``crr.core.session_end`` does that, when it writes and again when it
    reads."""
    record = _require_mapping(record, "session end")
    _require_exact_keys(record, ("v", "session_id", "reason", "ended_at"), "session end")
    version = record["v"]
    if isinstance(version, bool) or not isinstance(version, int) \
            or not 1 <= version <= SESSION_END_STORE_VERSION:
        raise ContractError(
            f"session end 'v' must be 1..{SESSION_END_STORE_VERSION}, got {version!r}")
    if not valid_session_id(record["session_id"]):
        raise ContractError("session end 'session_id' is not a session id")
    if not isinstance(record["reason"], str) or not record["reason"]:
        raise ContractError("session end 'reason' must be a non-empty string")
    at = record["ended_at"]
    if isinstance(at, bool) or not isinstance(at, (int, float)) \
            or not math.isfinite(at) or at <= 0:
        raise ContractError("session end 'ended_at' must be a positive, finite number")


def validate_attention_record(record: Any) -> None:
    """Raise ContractError unless ``record`` is an attention record this
    build can read (see ATTENTION_STORE_VERSION)."""
    what = "attention record"
    record = _require_mapping(record, what)
    _require_exact_keys(record, ATTENTION_RECORD_KEYS, what)
    if not exact_version(record["v"], ATTENTION_STORE_VERSION):
        raise ContractError(
            f"{what} 'v' must be {ATTENTION_STORE_VERSION}, got {record['v']!r}")
    if not valid_session_id(record["session_id"]):
        raise ContractError(f"{what} 'session_id' is not a session id")
    _require_enum(record["kind"], ATTENTION_KINDS, f"{what} 'kind'")
    _require_attention_message(record["message"], f"{what} 'message'")
    _require_epoch(record["at"], f"{what} 'at'")
    if record["at"] <= 0:
        raise ContractError(f"{what} 'at' must be a positive time")


# --------------------------------------------------------------------------
# Tab handoff to the Windows tray app (#161): the request queue, the app's
# heartbeat, and the `crr tray poll --json` payload.
# --------------------------------------------------------------------------

_TRAY_REQUEST_ID_RE = re.compile(r"^[0-9a-f]{32}$")
# The app's own version string, as it reports it; bounded so a heartbeat
# cannot grow the state dir.
TRAY_APP_VERSION_MAX = 64


def valid_tray_request_id(request_id: Any) -> bool:
    """Is this a tray request id (32 lowercase hex digits)? `crr tray done
    --id` checks it before looking anything up."""
    return isinstance(request_id, str) and _TRAY_REQUEST_ID_RE.match(request_id) is not None


def _require_epoch(value: Any, what: str) -> None:
    """A time in epoch seconds: a finite int or float, never a bool."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ContractError(f"{what} must be a number, got {type(value).__name__}")
    if not math.isfinite(value):
        raise ContractError(f"{what} must be finite, got {value!r}")


def _validate_tray_request_fields(request: Mapping[str, Any], what: str) -> None:
    """The seven fields a stored request and a served one share."""
    if not valid_tray_request_id(request["id"]):
        raise ContractError(f"{what} 'id' must be 32 lowercase hex digits, got {request['id']!r}")
    argv = request["argv"]
    _require_type(argv, list, f"{what} 'argv'")
    if not argv:
        raise ContractError(f"{what} 'argv' must not be empty")
    for arg in argv:
        _require_type(arg, str, f"{what} 'argv' item")
        if "\x00" in arg:
            raise ContractError(f"{what} 'argv' item contains a NUL")
    if argv[0] == "":
        raise ContractError(f"{what} 'argv' must name a program")
    _require_type(request["cwd"], (str, type(None)), f"{what} 'cwd'")
    if request["cwd"] == "":
        raise ContractError(f"{what} 'cwd' must be null, not empty, when there is none")
    for field in ("title", "distro", "profile"):
        _require_type(request[field], str, f"{what} '{field}'")
    if request["distro"] == "":
        raise ContractError(f"{what} 'distro' must name a distro")
    _require_epoch(request["created_at"], f"{what} 'created_at'")


def validate_tray_request(request: Any) -> None:
    """Raise ContractError unless ``request`` is a valid stored tray request.

    The state and its two companions are checked together, so a record can
    never say two things at once: only a claimed or done request has a
    ``claimed_at``, and only a done one has a ``result``.
    """
    request = _require_mapping(request, "tray request")
    _require_exact_keys(request, TRAY_REQUEST_KEYS, "tray request")
    _validate_tray_request_fields(request, "tray request")
    state = request["state"]
    _require_enum(state, TRAY_REQUEST_STATES, "tray request 'state'")
    if state in ("claimed", "done"):
        _require_epoch(request["claimed_at"], "tray request 'claimed_at'")
    elif request["claimed_at"] is not None:
        raise ContractError(f"tray request 'claimed_at' must be null while {state}")
    if state != "done":
        if request["result"] is not None:
            raise ContractError(f"tray request 'result' must be null while {state}")
        return
    result = _require_mapping(request["result"], "tray request 'result'")
    _require_exact_keys(result, TRAY_RESULT_KEYS, "tray request 'result'")
    if result["ok"] is not None:
        _require_type(result["ok"], bool, "tray request 'result' 'ok'")
    _require_type(result["detail"], str, "tray request 'result' 'detail'")
    _require_epoch(result["at"], "tray request 'result' 'at'")


def validate_tray_queue(document: Any) -> None:
    """Raise ContractError unless ``document`` is a valid tray_queue.json."""
    document = _require_mapping(document, "tray queue")
    _require_exact_keys(document, TRAY_QUEUE_KEYS, "tray queue")
    if not exact_version(document["v"], TRAY_QUEUE_STORE_VERSION):
        raise ContractError(
            f"tray queue 'v' is {document['v']!r}, this build reads {TRAY_QUEUE_STORE_VERSION}")
    _require_type(document["requests"], list, "tray queue 'requests'")
    seen: set[str] = set()
    for request in document["requests"]:
        validate_tray_request(request)
        if request["id"] in seen:
            raise ContractError(f"tray queue holds id {request['id']} twice")
        seen.add(request["id"])


def validate_tray_heartbeat(document: Any) -> None:
    """Raise ContractError unless ``document`` is a valid tray_heartbeat.json."""
    document = _require_mapping(document, "tray heartbeat")
    _require_exact_keys(document, TRAY_HEARTBEAT_KEYS, "tray heartbeat")
    if not exact_version(document["v"], TRAY_HEARTBEAT_STORE_VERSION):
        raise ContractError(
            f"tray heartbeat 'v' is {document['v']!r}, "
            f"this build reads {TRAY_HEARTBEAT_STORE_VERSION}")
    _require_type(document["app_version"], str, "tray heartbeat 'app_version'")
    if not 0 < len(document["app_version"]) <= TRAY_APP_VERSION_MAX:
        raise ContractError(
            f"tray heartbeat 'app_version' must be 1 to {TRAY_APP_VERSION_MAX} characters")
    _require_type(document["pid"], int, "tray heartbeat 'pid'")
    if document["pid"] <= 0:
        raise ContractError("tray heartbeat 'pid' must be positive")
    _require_epoch(document["at"], "tray heartbeat 'at'")


def validate_tray_poll_payload(payload: Any) -> None:
    """Raise ContractError unless ``payload`` is a valid `crr tray poll --json` body."""
    payload = _require_mapping(payload, "tray poll payload")
    _require_exact_keys(payload, TRAY_POLL_PAYLOAD_KEYS, "tray poll payload")
    _require_contract(payload, TRAY_POLL_CONTRACT_VERSION, "tray poll")
    interval = payload["poll_interval_seconds"]
    _require_epoch(interval, "tray poll 'poll_interval_seconds'")
    if interval <= 0:
        raise ContractError("tray poll 'poll_interval_seconds' must be above 0")
    _require_type(payload["requests"], list, "tray poll 'requests'")
    for request in payload["requests"]:
        request = _require_mapping(request, "tray poll request")
        _require_exact_keys(request, TRAY_POLL_REQUEST_KEYS, "tray poll request")
        _validate_tray_request_fields(request, "tray poll request")
