# Claude-Remote-Rescue — Design

Status: Phase 1 implemented for headless Linux (see README.md and
ROADMAP.md). This document remains the design of record; the maturity of
each piece — built/tested vs. hardware-verified vs. deferred — is
calibrated in the README's Status section, not here.

## Mission

Keep Claude Code sessions alive and remotely rescuable when terminals,
shells, or whole hosts die — on macOS, Linux (desktop and headless), and
Windows/WSL — controllable from any device on your tailnet.

A session that dies with your terminal should come back with its
conversation intact, either automatically (watchdog revival into tmux) or
with one tap on a phone dashboard.

## Provenance

This is a ground-up OSS rewrite of `ccresume`, a private Windows/WSL
implementation that ran production for its author through two real
outages (a Windows-Update reboot and a WSL VM OOM death) and recovered
every session both times. The design below encodes its battle-tested
lessons; the incidents that taught them are noted inline as **[lesson]**
markers because they are requirements, not trivia.

## Non-goals

- Not a terminal multiplexer (tmux is used, not replaced).
- Not a Claude Code fork: integration is via a shell wrapper function and
  reading transcript files; no private APIs.
- No cloud service, no accounts: the tailnet (or user-provided reverse
  proxy) is the entire access boundary.

## Architecture

One Python core (`crr` CLI + web server), thin per-shell hook shims, and
five narrow platform adapter interfaces. Python is chosen because the web
server already requires it, it removes ccresume's fish+jq dependency wall
(strangers won't have those), and it makes the core unit-testable with
pytest. Shims stay dependency-free by shelling out to `crr`.

**Requirement (audit P2 — One-way layering):** the layer direction below is
machine-enforced from day one, not prose: a committed ruleset file
(`CLAUDE.md`/`AGENTS.md`) declares it for agent sessions, and a CI check
(import-linter or equivalent) fails the build on an upward import. The one
named exception (composition root) is the CLI entry module, which wires
adapters to the core. ccresume's boundary held by review discipline alone —
the audit could only verify it by reading.

```
┌─ shell shims (zsh / bash / fish) ──────┐
│ register · last-cmd · deregister · claude() wrapper
└──────────────┬─────────────────────────┘
               ▼
┌─ crr core (Python) ────────────────────┐
│ journal store · classifier · reviver   │
│ kick/close/reopen/dismiss/remove/detmux│
│ diagnose · web server (stdlib http)    │
└──┬────────┬─────────┬────────┬─────────┘
   ▼        ▼         ▼        ▼
 boot     tab       service  diagnostics
 identity spawn     manager  source          ← platform adapters
```

### Journal store

One JSON file per session, `state_dir/tabs/<pid>.json`, schema v1:

```json
{
  "v": 1,
  "pid": 12345,
  "boot_id": "…",
  "cwd": "/home/u/project",
  "host": "tab | tmux | ssh",
  "shell": "zsh | bash | fish",
  "claude": {"session_id": "…", "sid_source": "injected | guessed | verified", "started": "…"} ,
  "last_cmd": "…",
  "tmux_session": null,
  "updated": "ISO-8601"
}
```

State dir: `$XDG_STATE_HOME/crr` (Linux), `~/Library/Application
Support/crr` (macOS). Writes are tmp-file+rename. Entries are created by
the shim at shell start, updated on cwd change / preexec, deleted by the
shim's exit hook.

**[lesson: ask, don't store]** (#103) The `claude` field holds no pid for the
claude process, on purpose. The request was for one, so the reviver could tell
"claude is still alive" from "claude already exited" before reviving an
archived entry. Three things ruled a stored pid out. The shims don't have it:
all three run claude as a foreground `command claude`, and a shell only
reports the pid of a background job (`$!`, fish's `$last_pid`). Getting it
means backgrounding claude or wrapping it in an exec, and the repair loop,
kick and close all rest on how claude is launched today. A stored pid also
goes stale the moment it is written, so it needs the same pid-reuse guard as
any live reading, with less to go on. And a dead pid does not answer the
question that was asked: a claude that exited cleanly and one that died with
its terminal are both gone by the time the reviver looks, so "dead" can never
skip a revival. The half a pid can answer is "still alive, so don't start a
second copy", and that is answered live, for every entry and archive record
with no schema change, by `running_sessions` (#160): which live claude holds
which conversation. Alive holds the revival back. Dead and "cannot tell"
revive, as they always did.

**[lesson: PATH poisoning]** ccresume's registration silently died in
exactly the shells it existed to track because the hook ran before PATH
gained its dependencies. Shims must therefore invoke `crr` by absolute
path (resolved at install time), never by PATH lookup, and must be no-ops
(never error text into the user's prompt) when `crr` is missing.

**[lesson: env leakage]** Anything spawned from a revived tmux session
inherits the revival environment. Shims and the test-runner must scrub
`CRR_*` control variables rather than trusting a clean environment.

### Classifier

Three states, computed at read time:

- `live` — same boot identity AND pid alive AND shell owns a controlling
  terminal.
- `ghost` — same boot, pid alive, **no controlling terminal**. **[lesson:
  window-close orphans]** Closing a terminal window can kill the child
  process group but orphan the shell; without this state the dashboard
  shows healthy sessions that don't exist.
- `crashed` — pid dead OR boot identity mismatch.

Boot identity adapter: `/proc/sys/kernel/random/boot_id` (Linux),
`sysctl -n kern.boottime` (macOS). Terminal check is portable:
`ps -o tty= -p <pid>` (avoids /proc, works on macOS).

**[lesson: recycled pids]** Every destructive operation (close, dismiss,
reopen) gates on the classifier — never on bare pid-existence — or a
reboot-recycled pid gets an unrelated process killed.

### Claude wrapper (in each shim)

- Injects `--session-id <uuid>` on fresh launches so the session is
  identifiable; records it in the journal.
- Repair loop: on unexpected exit, offer (or on watchdog kick, silently
  perform) `claude --resume <sid>`.
- **[lesson: kill-by-ancestry]** Resumed sessions carry no `--session-id`
  on their argv. Any "kick" feature must kill by process ancestry (the
  claude child of the journaled shell, whole process group), never by
  cmdline pattern — pattern kills also risk unrelated processes.
- **[lesson: flag files]** Relaunch flags are written only when a kill
  actually lands, cleared at wrapper start; a stale flag silently resumes
  a session the user closed on purpose.
- **Requirement (audit P3 — Confidence + provenance):** the session id's
  origin travels with it. `sid_source` is `injected` (wrapper generated
  it — certain), `guessed` (derived from newest-transcript heuristics for
  picker/`--continue` resumes — uncertain), or `verified` (a guess later
  confirmed against the live transcript). Guessed sids are re-verified
  against their transcript on every status assembly and every revive
  sweep, and upgraded to `verified` once the transcript confirms them;
  `status --json` carries `sid_source` so the dashboard's duplicate
  detection can weight `guessed` claims accordingly instead of presenting
  them as truth.
  ccresume shipped without this and two tabs journaled the same sid in
  production (2026-07-21) — the laundering is observed, not theoretical.

### Reviver

`tmux` is the revival substrate on all platforms (a required dependency
for revival features; everything else degrades gracefully without it).
Crashed sessions with a Claude sid revive as detached tmux sessions
running `claude --resume`; tab adapters then attach visibly where tabs
exist. On headless hosts, tmux is not the fallback but the native home:
sessions may simply *start* under tmux and "revive" is just "reattach".

**[lesson: word-form exec]** Commands handed to tmux must be argv
word-form, or tmux wraps them in the login shell and journaling
double-registers.

**[lesson: give-up guard]** A revived session that dies again is archived,
not re-revived forever.

**[lesson: two caps, two verdicts]** (#147) A revival that died *with its
host* counts against a separate host-death cap, not the strikes. Exhausting
it once archived the session as `gave-up`, the strike cap's verdict: on
2026-10-09 a WSL crash loop sent nine healthy sessions there, and a clean
reboot brought none back. The host-death cap now parks a session as
`host-crash-loop`. That reason is just as terminal for the automatic
reviver, because reviving into the loop is what the cap stops. Unlike
`gave-up`, it is restorable by a human (`crr reopen --sid` /
`--host-crash-loop`, or the dashboard's "Host crash loop" view), with both
counters reset.

**[lesson: ask what's running, not just what's journaled]** (#153) A
journaled entry can be CRASHED while its conversation runs in a tab crr isn't
tracking. On 2026-10-30 the watchdog revived two adopted sessions into tmux
while each was open in a tab: the tmux copies took Remote Control, and both
copies wrote to one transcript. A sweep now snapshots `claude --resume`
processes and leaves alone any session it would otherwise revive, give up on
or park. It writes nothing, so no strike accrues, and revival resumes once the
other copy stops. A session's own tmux pane doesn't count, because that path
never reaches the check. The match is on the session id claude's command line
names, so a plain `claude` isn't seen. Post-reauth recovery skips the same
sessions, because it reopens with nobody watching. A human's `crr reopen` isn't
gated: it's an explicit ask, and the adopt note discloses the hazard. The card
says so (`running_elsewhere`, from the sweep's own test) and asks for a confirm
on Reopen. Take over refuses only what crr itself runs (`owns_a_process`, on the
classifier), so it can reach any session the watchdog is leaving alone.

**[lesson: a process's own word, checked]** (#160) The #153 snapshot read
command lines, so a plain `claude`, a `--continue` and a conversation switched
with an in-session `/resume` were invisible and could still be revived into a
second copy. Claude Code writes the conversation it is on into
`~/.claude/sessions/<pid>.json`, however it was started, so the sweep reads
those files as a second source. A file outlives its process, though, and most
of them are stale, so one counts only while its pid is still the process that
wrote it. That is three-valued (`process_identity.still_the_writer`). The pid
is gone: dead. The start time the file records (`procStart`) and the live one
(`/proc/<pid>/stat`, Linux only) are both known: they decide alone, so a
recycled pid is caught even when the new owner is a claude. Otherwise a pid
that is a claude counts, and anything else is unknown. Only a confirmed file
holds a revival back. Dead, recycled and unknown all revive, which is what
happened before the files were read. The two sources stay apart in
`RunningSessions`: `named` (command line) is also what Take over can find, and
`stated` (state file) is detection only. Take over kills what it finds, and a
file's word for which conversation a process is on hasn't been checked
against a real Claude Code closely enough to kill on. So the card's
`can_take_over` is true only for a `named` conversation. A command line's
claim is also left standing after an in-session `/resume` away from it:
nothing crr reads proves it has lapsed, so that conversation stays held until
the process exits.

**[lesson: /exit means closed]** (#167) The shim and the exit hook see a clean
exit only where crr runs the shell or the pane. An `/exit` typed in a tab crr
doesn't track was invisible, so the watchdog revived a conversation the user
had ended. Claude Code logs every typed command, with its session id, in
`~/.claude/history.jsonl`. A conversation is archived `exited` instead of
revived when its newest `/exit` comes at or after both its newest real turn
and the entry's `updated`, which every deliberate open (Adopt, Reopen, Retrack,
a resume) writes, so reopening takes an old `/exit` back. Unreadable files, or
no turn to compare with, count as not exited, so the fallback is a revival.
Ctrl+D or closing the window leaves no history row, so those still revive.

**[lesson: an end at the prompt, by invitation only]** (#170) Claude Code's
documented `SessionEnd` hook says why a session ended, which can cover what
the history file cannot: an end at the prompt with no typed command (Ctrl+D,
a double Ctrl+C). Using it means an entry in
`~/.claude/settings.json`, a file that is the user's, so it is opt-in:
`crr hooks --install` is the only thing that writes that file, and nothing
installs the hook on the way past. The merge is pure core
(`crr.core.claude_hooks`: change crr's own entry, recognised by how its
command ends, and carry everything else over); the file is an adapter
(`crr.adapters.claude_settings`: refuse anything it cannot read back whole,
keep links, modes and a one-time backup); the two meet in `crr.cli`.

The hook runs `crr hook session-end`, which records an end in
`<state_dir>/session_ends/<sid>.json` and nothing else. The watchdog reads
that store through the same `ExitLog` port as the history file
(`session_end.CombinedExitLog`), so the rule is still `ended_by_exit` and a
reopen still takes an old end back.

Which reasons count was decided against the documentation, not against a
running Claude Code. The reference lists `clear`, `resume`, `logout`,
`prompt_input_exit` and `other`. It does not map keys to reasons, and does
not say which one a closed window, a SIGHUP or a SIGTERM reports, or whether
the hook runs then at all. So only
`prompt_input_exit` ("User exited while prompt input was visible") closes a
conversation. `clear` and `resume` leave the process running on another
conversation; `logout` is about the account, and everything else that dies
of a logout comes back after re-login; `other` cannot be told from a kill.
For the same reason the hook records nothing while crr's own Kick is armed
on that session: whatever reason Claude Code gives for that stop, it was
crr's. The group has no `matcher`, so every reason reaches crr and is
logged (`session_end_hook.log`), which is how the owner can find out what
their Claude Code reports for a closed window; and no `timeout`, because a
per-hook timeout raises the 1.5 second budget Claude Code waits at exit.

**[lesson: "needs you" is observed, never decided]** The same installer adds
a second entry, on Claude Code's `Notification` hook
(`claude_hooks.EVENTS`; both are decided, then written once). It runs
`crr hook notification`, which maps the notification type to a kind of wait
(`crr.core.attention`: permission, question, idle; a closed table, every
other type is ignored) and writes `<state_dir>/attention/<sid>.json`, one
small file per conversation, atomically and without a lock, because several
sessions' hooks run at once. crr installs no `PermissionRequest` hook: that
event can answer a permission, and what Claude may do is not crr's to
decide. The Notification hook can only be told.

No event says a prompt was answered, so whether a record still counts is a
pure rule, `attention.verdict`, used by the cards and by the sweep alike:
it stops counting when it is older than `attention_max_age_hours`, when the
transcript was written more than `attention_clear_margin_seconds` after it,
when the session is not live or parked, or when crr revived the session
after it. Unknowns stay apart: a transcript time that cannot be read is not
an answer (the record still shows), and a session crr cannot place is
neither shown nor deleted. The hook only writes; the watchdog pass deletes
what a certain verdict says is stale (`crr gc` does the same without asking
which sessions run). The card carries `attention` (`kind`, `message`,
`since`) and the payload `attention_hook_installed`, tri-state, read from
the settings file at most every `attention_hook_check_seconds`.

The phone notification is the only request crr sends off the machine on its
own. `crr.core.notify` decides what and whether (a fixed line per kind, so
nothing about the project leaves unless the owner passed
`--include-details`; one attempt per session and kind per
`notify_min_interval_seconds`, recorded before it is made); the `Notifier`
port (`crr.adapters.notify_http`, urllib) makes it: https or loopback only,
no redirects, one bounded attempt. Where it goes lives in `notify.json`,
written only by `crr notify` on the host. It is deliberately not a config
key and has no dashboard endpoint: a route that sets an outbound URL is a
request-forgery hole.

### Session operations (all classifier-gated, pid-keyed)

`kick` (restart claude in place, same conversation), `close` (remote
equivalent of typing exit), `reopen`/`restore` (single-session revival —
CRASHED spawns/notes-already-running as before; GHOST is the mobile
rescue path: close-flag the orphaned wrapper + kill claude's group(s) +
archive the entry with reason `ghost-restored` + delist + spawn into
detached tmux, kill-and-preserve strictly before spawn so a spawn failure
can never lose the conversation; LIVE refuses — kick/close are the ops for
a running claude), `dismiss` (clean up without restoring; archives crashed
entries), `remove` (pure delist, touches nothing), `detmux` (re-home a
revived tmux session into a visible tab; archives + delists on success —
the reviver owns `tmux_session`, so re-homing must leave its domain
entirely).
Semantics as proven in ccresume; failure statuses must propagate to the
web layer (**[lesson]** a
swallowed exit code turned hard failures into green checkmarks).

### New session (the one operation that is not a rescue)

Everything above acts on a conversation that already exists. `new_session`
(`crr/core/new_session.py`) starts one: the dashboard's folder picker or
`crr new [DIR]` names a folder, and crr runs
`claude --session-id <uuid> --remote-control <folder name>` in a detached
tmux session named `crr-<uuid>`, wrapped in the same exit hook a revival
uses. crr chooses the session id, so the entry is journaled with
`sid_source = "injected"` under the pane's live pid and every operation
above applies to it unchanged; when that pid slot is taken, the entry goes
under the adopted placeholder and the watchdog re-keys it.

- **The picker is a directory lister, nothing more.** `GET /api/dirs`
  returns directory names for one absolute path (`DirectoryBrowser` port,
  `os.scandir` adapter): no files, no sizes, no symlink targets, capped,
  with the "was cut" fact carried as `truncated`.
- **Refusals come before the spawn.** A relative or over-long path, a
  folder that is not an enterable directory, a folder whose state could
  not be read, an unreadable tmux, or a session id already journaled each
  refuse without starting anything (F16: "could not tell" is never read as
  "fine").
- **Folder trust is read, never written.** The `FolderTrust` port answers
  True / False / None from Claude Code's own record, keyed the way its
  documentation describes: on the git repository root inside a repository,
  on the folder itself outside one, and never inherited by a repository
  from a trusted folder above it. False is shown as a
  warning in the picker and as a degraded success after the start; crr
  does not pre-accept the folder and does not type into the pane.
- **A start is confirmed.** After `new_session_settle_seconds` crr asks
  tmux again; a session that is confirmed gone is unjournaled and reported
  as a failure. An unreadable tmux leaves the entry alone.
- **A first prompt is one argv element, or it is refused.**
  `new_session.clean_prompt` returns the text unchanged or raises; it never
  trims or escapes. The text goes last in `launch_argv`, through the exit
  hook's `"$@"`, and through the tmux adapter, which escapes the two things
  tmux itself would read in a word (see SECURITY.md). A prompt that begins
  with `-` is refused because `claude [options] [prompt]` would parse it as
  an option. crr keeps no copy. On the web the route accepts a prompt only
  when `web.handle_request` set `logged_in` for that request: the fact is
  set where the session cookie is checked, so it cannot disagree with the
  check that let the request in.
- **Starts are capped by what crr can count for certain.** `start` writes
  `origin: "new-session"` on the journal entry (journal schema v5; older
  entries upgrade to `origin: null`, "no record of how it began"). The
  limit, `new_session_max_live`, counts entries with that mark whose
  `tmux_session` is in tmux's live list, which `start` has already required
  to be known. The mark is copied with the entry through a re-key, a
  revival and an archive round trip, so a restarted session still counts.
- **Pins are a store, and the listing carries the picker's other facts.**
  `crr.core.pins` keeps `pinned_folders.json` (`PINS_STORE_VERSION`) the
  way `exclusions.json` is kept: atomic write, read whole or not at all,
  and a file it cannot understand is "degraded" and never written over.
  The store only remembers paths; `pins.listing` asks the
  `DirectoryBrowser` port about each one every time, so `exists` is
  True / False / None and a vanished folder stays listed. `/api/dirs` v2
  returns `pinned` and `pinned_degraded`, and with them `limits`
  (`prompt_max_bytes`, `max_live`, `live`, where `live` is null when tmux
  could not say) and `prompt` (`available` or `login-required`), so the
  page can offer each extra, or say why not, from the one request it
  already makes.
- **New folder is one `mkdir`.** `new_session.make_folder` checks the
  parent through the `DirectoryBrowser` port (True only: "could not tell"
  refuses), checks the name with `clean_name` (one component, returned
  unchanged or refused), and calls the `DirectoryMaker` port, whose adapter
  is a single `os.mkdir`: no parents, and a failure if anything is already
  there. The write side is its own port and adapter so `dir_browser` stays
  a read. The reply is the folder result (`validate_folder_result`): it
  carries the new folder's `path`, which is null exactly when `ok` is
  false.

- **Clone is decided in the core and run by a port.** `crr.core.clone`
  is pure: `clean_url` (an allowlist of three address shapes, returned
  unchanged or refused), `clone_argv` (fixed apart from the address and
  the destination), `clone_env`, and `error_tail` for what git printed.
  The `GitCloner` port's adapter owns the process and the folder: it
  claims the destination with `os.mkdir` (so "exists" is atomic and "this
  call created it" is a recorded device and inode), runs the argv with no
  stdin in its own session, kills the process group at the time limit,
  and on failure removes that directory only. The allowlist, `--`, and
  git's protocol policy (`-c protocol.*` and `GIT_ALLOW_PROTOCOL`) are
  three independent refusals of the same addresses; the adapter tests run
  the real git against `ext::`, `file://` and a local path with the
  allowlist bypassed to show the last one holds on its own. The route
  needs `logged_in`, and the provider re-checks
  `_login_enabled_with_passphrase` (cli.py), the single answer to "is the
  dashboard login enabled" that `/api/dirs` also reports from (`prompt`,
  `clone`; contract v3).
- **The page offers only what the listing says it can.** The picker's
  controls for these extras are drawn from the `/api/dirs` answer it
  already has, and nothing is offered before one arrives: the prompt box
  when `prompt` is `available` (the login reason and a button to Settings
  in its place when it is `login-required`), Clone when `clone` is
  `available` (a one-line reason for `login-required` and `no-git`,
  nothing for `off`), and Start off when `limits.live` has reached
  `limits.max_live`. A null `live` is shown as "could not count" and does
  not block Start; a pin with `exists` null is "not checked", never
  "missing"; `pinned_degraded` is a line of its own. The page counts the
  prompt in UTF-8 bytes (`TextEncoder`) against `limits.prompt_max_bytes`,
  because that is what the server counts, and sends no `prompt` key for a
  blank box. These are conveniences: every rule is still the server's,
  and each refusal is shown with the server's own message.
- **New folder, Clone and Pin act on the listed folder,** the one the
  server last confirmed, never on a path typed and not opened. A clone's
  request outlives the picker: its progress and result are kept apart
  from the listing, so closing and reopening loses neither, and a clone
  that finishes after the user has moved elsewhere leaves the path box
  alone and offers a button to go there (Start must never land in a
  folder the user did not choose). All text from the server, including
  git's error tail, reaches the page through `textContent`.

Deliberately absent: starting `claude` with permission-skipping flags,
git options on a clone (branch, depth, submodules), and opening a terminal
tab (the session is for the phone; `crr untrack` re-homes it into a tab
later).

### Session view and input (Terminal and Chat)

The dashboard can show a tmux-held session and type into it. Two reads and
one write, all lazy (never on the sessions poll) and all keyed by the
journal entry's pid:

- **Terminal** (`crr/core/pane.py`, `PaneIO` port, tmux adapter).
  `GET /api/pane?pid=N` is `tmux capture-pane` for the entry's pane: the
  visible screen joined with `session_pane_scrollback_lines` of history,
  tail-capped at `session_pane_max_chars`, with the pane's size.
- **Chat** (`crr/core/chat.py`, `ChatSource` port, transcript adapter).
  `GET /api/chat?pid=N` pages the session's transcript as messages:
  prompts (the last-prompt skip-list decides what a prompt is), assistant
  text, and one-line tool markers. There is no second message store and no
  second parser.
- **Input** (`pane.send`). `POST /api/pane-input` types text and/or presses
  one allowlisted key. The Chat composer is this same call (text, then
  Enter); the reply arrives through the transcript.
- **Choices** (`pane.find_choices`, `pane.send_choice`). When the bottom of
  the pane is a numbered prompt (2 to 9 consecutive options, exactly one
  marked by the cursor, at most a few lines below), `/api/pane` lists the
  options and a digest of the prompt: the options plus the lines above
  them, so the same options under another command are another prompt.
  `POST /api/pane-input` with a `choice` re-captures the pane, recomputes
  both, and types the one digit (no Enter) only if the digest still matches
  and the digit is an option now on screen; otherwise nothing is typed and
  the page is told to look again. Same gates as any input. That a digit
  alone selects an option is how Claude Code's prompts are documented to
  behave and was verified against a stand-in, not a running Claude Code.

Rules this part holds to:

- **The target is derived, never supplied.** `pane.resolve` reads the
  journal entry, takes the `tmux_session` crr wrote, requires it to be one
  crr names for a conversation, and requires tmux to list it. Each answer
  is tri-state: `ok`, `not-in-tmux`, `gone`, or `unknown` (the journal or
  tmux could not be read). Only `ok` is read or typed into (F16). The
  adapter addresses the session as `=NAME:`, tmux's exact match, because a
  bare name is a prefix match.
- **Text never travels in argv.** It goes to `tmux load-buffer -` on stdin
  into a one-use named buffer and is pasted with `paste-buffer -d`, raw for
  one line and as one bracketed paste for several, so a newline inside a
  message is not a submit. Keys go through `send-keys` with a name crr
  mapped from a closed list.
- **Typing needs the login, checked twice.** `handle_request` refuses
  `/api/pane-input` unless this request passed the cookie check of an
  enabled login; `pane.send` then reads the login store itself
  (`passphrase_login_active`: the flag and a usable passphrase record) and
  the `session_input` switch before anything else. Undecided, opted out
  and corrupt are all "not enabled".
- **The chat cursor is an offset with a guard.** A cursor is
  `<byte offset>.<guard>`; the offset is always a line boundary and the
  guard hashes the session id, the offset and the bytes just before it.
  Transcripts are append-only, so a cursor stays valid across appends and
  each message is returned once; only whole lines are consumed, so a line
  Claude Code is still writing waits for the next read. A cursor that no
  longer fits (the file was cut or rewritten, or the pid now holds another
  conversation) is never read from: the answer is the newest page with
  `reset`. A transcript that could not be read is `unknown`, which returns
  nothing and resets nothing.
- **Versioned payloads.** `/api/pane` is `PANE_CONTRACT_VERSION`,
  `/api/chat` is `CHAT_CONTRACT_VERSION`, and the input answers with the
  action envelope. Both reads carry `input` (`allowed`, `login-required`,
  `disabled`) and its reason so the page can explain a disabled composer
  without a failed request.

- **The page is a reader of those three calls and nothing more**
  (`page.html`, the `Session view` section). A card's Chat button opens one
  dialog with two tabs. It reads only the tab that is showing, one request
  at a time, `session_view_poll_seconds` after the last answer, and stops
  when the dialog closes or the browser tab is hidden; the sessions poll
  neither waits on it nor carries it. Chat keeps the forward `cursor` and
  the backward `earlier` apart (each is null on the other kind of page),
  replaces what it shows on `reset`, asks again at once on `more` only if
  the cursor moved, and follows new messages only for a reader who is at
  the end. The composer sends text and `Enter` in one request. The key row
  is built from the pane payload's `keys`; the page holds no key list.
  Controls are offered only while the last answer says the pane is `ok`
  and `input` is `allowed`; otherwise the server's own reason is shown in
  their place. On `gone` the page looks for the conversation's session id
  under another pid in the sessions it already holds (a revive starts a
  new process) and follows it; a pid that answered `gone` is never tried
  again, and with nowhere to go the view says the session ended and stops
  reading. An ended session's conversation can still be paged back. All
  of it is drawn with `textContent`: transcript text, pane text, tool
  names and the server's reasons never become markup, a link or a style.
  A ``` fence becomes a `<pre>` by splitting lines, not by parsing
  markdown.

Known limits. tmux does not report whether the program in a pane asked for
bracketed paste; when it did not, tmux pastes a multi-line message with
bare carriage returns and each line is submitted on its own. A pane the
user has put in tmux copy mode on the host takes keys itself. The pause
between a message and its Enter (`session_input_key_delay_seconds`) is a
prior, not a measurement against Claude Code.

### What changed and file upload

Two more calls keyed by the journal entry's pid, both lazy, neither on the
sessions poll, and neither able to name a folder: the folder is the `cwd`
the journal records.

- **Reading a session needs the login** (`session_view_requires_login`,
  default true). `handle_request` computes one fact after the cookie check,
  "this request may read a session" (`authenticated`, or the key is off),
  and `/api/pane`, `/api/chat` and `/api/changes` answer 403 with
  `{"error": "login-required", "message": ...}` without it. An omitted
  argument means the configured default, so a caller that forgets it gets
  the gate. The page is told through a render parameter, as for
  `session_view`.
- **Changes** (`crr/core/changes.py`, `GitReader` port,
  `adapters/git_changes.py`). `GET /api/changes?pid=N` and `crr changes N`
  are one function (`changes.read`). The core owns every word of the git
  command lines and the environment; the adapter only runs an argv with a
  deadline and an output cap and kills the process group on either. The
  sequence is: is it a work tree, where is its top level, do the top level
  and the folder share one `.git` (a `core.worktree` pointing elsewhere is
  refused), which filters does the configuration name, then `status
  --porcelain=v2 -z` and two `diff`s, all under one shared deadline. The
  states are `ok`, `not-a-repo`, `no-git`, `gone`, `unknown`; anything git
  refused or crr could not parse is `unknown` with git's first error line,
  and only `ok` carries files or a diff. The diff budget
  (`session_changes_max_diff_bytes`) is shared between unstaged and staged
  so a small one is never starved by a large one. SECURITY.md lists what
  each fixed option is there to stop; `tests/test_changes_git.py` holds a
  plant and a control for each.
- **Upload** (`crr/core/upload.py`, `UploadSaver` port,
  `adapters/upload_saver.py`). `POST /api/upload?pid=N&name=...` with the
  raw file as the body. The core decides the name (`clean_name`, then
  numbered candidates) and the refusal; the adapter creates the file
  exclusively relative to a directory handle on `.crr-uploads`, opened
  without following a link, and accepts only a single plain component, so
  the two layers each hold the "stays inside" rule on their own. Login is
  checked twice, as for typing. The answer is the upload-result contract
  (`ok`, `message`, `path`, `name`, `bytes`).
- **Bodies are bounded before they are read.** The socket layer asks
  `web.body_refusal` before reading any body (`request_body_max_bytes`),
  and does not read an upload's body at all: `handle_request` calls
  `body_reader(length)` only after the host, login, content type, pid,
  name and `upload_max_bytes` checks have passed. An upload is held in
  memory while it arrives and is written in one piece.

Deliberately absent: staging, committing, discarding or any other write to
the repository; the content of untracked files; a diff against anything
but the index and `HEAD`; deleting or listing uploads; typing the uploaded
path into the session.

### Restore-prompt UX (Phase 3)

`crr.core.rescue` names the prompt's candidate set precisely: prior-boot
journal entries the reviver already parked in currently-live tmux
(`rescued_sessions`), distinct from crashed/ghost entries that still need
`reopen`/`detmux` to even reach tmux. `crr rescue-check` is the
shim-facing (`[shim]`) hook that runs once per new interactive shell —
`crr.bash`/`crr.zsh`/`crr.fish` all call it on startup. It offers that
set once per boot, gated by an atomic marker claim
(`rescue.claim_prompt`, O_CREAT|O_EXCL) taken before either visible
outcome (the prompt or the headless notice) is printed, so at most one
shell ever prompts — even when several interactive shells start at once
(a terminal app restoring several tabs). `rescue.already_prompted`
remains a cheap pre-check (a plain `exists()`) so a hot shell-start skips
the journal/tmux scan once the boot is already handled; the marker is
deliberately withheld when stdin/stdout aren't a tty, so a later
interactive shell still gets asked. The `[Y/n]` prompt waits up to
`rescue_prompt_timeout_seconds` (default 15) on `select.select`; a typed
empty line (Enter) defaults to yes, but a **timeout defaults to "not
now"** — an unattended prompt must never auto-spawn N terminal tabs. A
host with no tab spawner (headless SSH, displayless Linux) degrades the
prompt to a one-line notice pointing at `crr rescued`/`tmux attach`,
matching how `reopen`/`detmux` themselves degrade to detached tmux
without a spawner. The whole command is wrapped in a blanket exception
guard, matching every other shim hook: it must never break the shell
it's sourced into.

### Web dashboard

Port of ccresume's single-file stdlib server and page, including:

- Session cards: state badges (ghost/crashed/duplicate), identity
  tag `#pid · sid8`, duplicate group tinting, last-message line,
  contextual action buttons, indicator key, lazy diagnostics panel.
- **[lesson: page self-heal]** `PAGE_VERSION` + `/api/version` polling +
  `Cache-Control: no-store`: a cached page once shipped a JS syntax error
  and the self-heal is what un-bricks clients. Also: every `<script>`
  block is syntax-checked by tests (`node --check`) because a served
  page is not verifiable by curl.
- Last-prompt extractor skip-list (tool results, command wrappers,
  task-notifications, system-reminders, compaction continuations) — all
  discovered by real garbage on real cards.
- **Requirement (audit P7 — Contracted outputs):** the `/api/sessions` and
  `/api/diagnostics` payloads are versioned contracts, not incidental
  shapes: a version constant served alongside the data, a canonical key
  list, and a validator the tests import (the same validator the server
  can run in a debug mode). The journal file's `"v": 1` is the same rule
  applied to stored state. ccresume pinned these shapes only behaviorally
  in tests; a stored entry from an old version was indistinguishable from
  a current one.
- Security model (inherited wholesale): bind loopback only; tailnet (or
  user's own proxy) is the auth boundary; Host allowlist = {loopback,
  own hostname, *.ts.net, config extras} with exact-match semantics;
  JSON-Content-Type requirement on POSTs forces CORS preflight (kills
  simple-request CSRF); strict input validation (uuid/pid regex); argv
  lists only, never shell strings; DOM via textContent only.

### Diagnostics ("why did my session die")

Adapter interface: `boots()`, `prev_boot_errors()`, `host_events()`.

- Linux: journald (`--list-boots`, `-b -1 -p err`).
- macOS: `log show --last` filtered to shutdown/panic/watchdog events,
  `pmset -g log` for sleep/wake/thermal.
- Windows/WSL: Event Log Ids 1074/6008/41 via PowerShell (existing
  implementation), plus WSL-VM OOM forensics from the persisted journal.
  **[lesson: the 90GB that nobody owned]** OOM analysis must look at
  `inactive_anon`/shmem, not just process RSS — the killer's victims are
  usually bystanders.

Timeout-guarded, degrade per-source, fetched lazily by the UI (never on
the poll path).

### Service manager adapter

- Linux: systemd user units (service + watchdog timer), `loginctl
  enable-linger`.
- macOS: launchd user agents (`~/Library/LaunchAgents`).
- Windows: Scheduled Task + VBS-less hidden launch (existing).

**[lesson: interop PATH]** Service units get explicit, self-sufficient
PATH declarations; every external binary the service calls must resolve
in that PATH (a missing dir silently broke diagnostics until reviewed).

**[lesson: PATH order]** (#165) A service PATH must resolve each binary to
the file the installing shell does. Built per binary, tmux and ps put
`/usr/bin` ahead of `~/.local/bin`, and an old npm `claude` in `/usr/bin` ran
in every revival while the shell ran the auto-updated one. The binary dirs now
keep the shell PATH's order. A tmux session takes the PATH of the process
creating it, so the watchdog unit's PATH is the one that counts.

**[lesson: the creator's PATH]** (#189) That holds for every crr process
that starts a tmux session, not only the watchdog. `crr rescue-check` runs
during fish conf.d startup, before `~/.local/bin` is on PATH; its revivals
found a Windows npm `claude` that exits at once, and every restored tab
closed. So every tmux session crr starts runs under the installed watchdog
unit's PATH, read back from the unit and never recomputed (the resolver
reads the caller's PATH, the very PATH in question). It reaches tmux as
the client's own PATH, because `new-session -e PATH=...` loses to the
client's PATH for the first pane (measured, tmux 3.4).

**[lesson: the rest of the PATH]** (#205) The unit's PATH holds only the
dirs crr itself needs, so revived sessions lost the owner's other tools
(`gh` in `/snap/bin`, `~/.bun/bin`, ...). The shim's `claude` wrapper calls
`crr claude-launch`/`claude-resume` from the fully started shell, so those
record its PATH (`interactive_path.json`, best effort). A revival's PATH is
the unit's PATH, unchanged and first, then each recorded dir it lacks
(`crr.core.revive_path.compose_revive_path`). A lookup takes the first
match, so nothing appended can shadow the `claude` the unit resolved. Never
put a captured dir ahead of the unit's.

**[lesson: a watchdog with no unit file]** (#191) On WSL without systemd the
watchdog is a Scheduled Task running `wsl.exe -e crr revive`, from a fresh
`wsl.exe` PATH that finds the same Windows `claude`. There is no unit to
bake a PATH into, and the task's command line can't hold one: schtasks caps
`/TR` at 261 characters, and a PATH dir with a space would have to survive
schtasks' quoting and then `wsl.exe`'s. So `crr schtasks --install`
resolves the PATH as the systemd install does and records it in the state
dir (`revive_task_path.json`); every revival reads it when no systemd unit
has one. The task's command is unchanged, so a task from an older crr still
runs, with the caller's PATH as before. Not run on real Windows: see
`tray/OPERATOR-VERIFY.md`, section K.

### Tab spawn adapter

Auto-detected, config-overridable:

- macOS: `osascript` for Terminal.app and iTerm2 (per-app scripts).
- Linux desktop: `gnome-terminal --`, `konsole -e`, `kitty`, `wezterm
  cli spawn` (each a ~5-line adapter; detection by `$TERM_PROGRAM`/which).
- Headless: none (attach instructions + tmux only).
- Windows: `wt.exe new-tab -p <profile>` (existing). On WSL, while the
  Windows tray app is polling (`crr tray poll`), the tab is handed to it
  first: crr queues the request in its state dir, the app opens it from the
  interactive Windows session and answers with `crr tray done`. A request
  nobody takes in time is withdrawn before crr's own launchers run, so one
  tab never opens twice (`crr/core/tray_handoff.py`).

Spawn preflight: refuse to consume journal entries when the spawn binary
is absent (**[lesson]** delete-before-spawn without preflight destroys
the recovery state it exists to preserve).

## Config

One TOML file (`config.toml` in the state-dir parent): terminal choice,
wt/tab profile, archive retention, zombie action, host allowlist extras,
resume flags. Same shape as ccresume's, extended per-platform.

**Requirement (audit P5 — Injectable priors):** every constant that encodes
a judgment call is named config with a versioned default — never a magic
number in logic. The audit's caught set becomes the floor: zombie strike
count, close grace window, diagnose lookback window / event cap /
line cap / interop timeout, dashboard poll and version-check intervals,
last-prompt display cap. New timing or threshold decisions join this list
at introduction time, not at audit time. ccresume's watcher backoff/cooldown
and reopen tab-registration grace have no crr counterpart — the reviver's
strike-based give-up guard and the tmux-first reopen replaced those
mechanisms — so those knobs deliberately do not exist here (a knob wired to
nothing is worse than a magic number).

**Requirement (audit P3 — Confidence + provenance, applied to config):**
`crr config --effective` prints every key with its value AND its origin
(`configured` vs `default`), so a consumer can always distinguish an
explicit choice from an assumed one — defaults drive kill decisions, and
an invisible default is an invisible prior.

## Performance requirements

- Status assembly: ≤2 subprocess spawns per entry (**[lesson: snap jq]**
  a 90ms-per-launch binary times 7 calls times 24 cards = an unusable
  15-second dashboard). In Python this collapses to zero — the journal
  is read natively.
- Transcript scans stream backwards with early exit; poll endpoint must
  stay comfortably under the page's 5s poll cadence at 25+ sessions.

## Testing

- Core: pytest, no network, journal fixtures on tmpdirs.
- Shim contract tests per shell (zsh/bash/fish) using real shell
  subprocesses, the fake-tab pattern (`exec -a claude-fake sleep`), and
  `setsid`/pty tricks for ghost/tty states — all proven in ccresume.
- Web: stdlib-only HTTP tests + `node --check` page-JS gate.
- Platform adapter tests are gated by platform detection and skip
  cleanly elsewhere; CI matrix: ubuntu + macos + windows runners.
  Windows measures *portability of the suite*, not a supported target:
  crr has no boot-identity adapter there (#75) and no process probe
  beyond `is_alive` (#74), so the tests that need either skip with that
  reason named. Green on Windows means the code loads and the
  platform-neutral logic holds — not that crr runs.

## Licensing / naming

MIT. CLI binary: `crr`. Repo: `Claude-Remote-Rescue`. Not affiliated
with Anthropic; README must say so.
