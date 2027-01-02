# Claude-Remote-Rescue

If you are like me, you are often checking your Claude Code sessions from the Claude Mobile app. 
If, like me, you are tired of discovering that your Remote Control sessions have disconnected
for some reason. There goes being productive while out and about. 

I created Claude Remote Rescue to fix that little annoyance, and then some.  

Keep your Claude Code Remote Control sessions alive — and rescue them from your phone —
when terminals or shells die, and even when machines reboot.

When a terminal window closes, a laptop reboots, or a VM runs out of
memory mid-conversation, Claude-Remote-Rescue notices, revives each
session (`claude --resume`) into tmux, and gives you a tailnet-only web
dashboard to reopen, dismiss, or remove any session from any device. It
also tells you *why* things died (journald — translated to plain English).

Not affiliated with Anthropic. MIT licensed.

Docs: [docs/site/](docs/site/) — servable via GitHub Pages.

## Status

**Phases 1–4 code is on `main` (v0.1.0).** Headless Linux (Phase 1) plus the
platform adapters — macOS (Phase 2: boot identity, launchd, Terminal.app /
iTerm2 tab-spawn, `log show`/`pmset` diagnostics), Linux desktop (Phase 3:
gnome-terminal / konsole / kitty / wezterm), and Windows/WSL (Phase 4:
`wt.exe` spawn, Scheduled Task, WinEvent + WSL-OOM diagnostics) — are built,
along with guessed/verified resume-sid tracking and the batched status probe.
See [DESIGN.md](DESIGN.md) and [ROADMAP.md](ROADMAP.md).

Honest calibration — what is and isn't verified:

- **Verified on Linux/WSL, in production.** crr is my daily-driver
  on a WSL2 machine: it owns the watchdog, the shell shim, and the tailnet
  dashboard, and tracks live sessions day to day. The **end-to-end hardware
  acceptance has been run** — a real reboot, after which the watchdog revived
  every conversation into tmux and the dashboard returned over the tailnet —
  and `kick`/`close`/`reopen`, the shim repair loop, and the recovery/recall/
  discovery/adopt(+`--takeover`) features are all live-exercised. The Linux CI
  matrix (Python 3.11/3.12), the `node --check` page-JS gate, and the
  import-linter layering contract pass; business logic is unit-tested with
  fakes.
- **NOT yet verified on real macOS.** Those platform adapters
  (launchd/`plutil`, `osacompile`/Terminal-tab spawn, `log show`/`pmset`, mac
  boot-identity; `wt.exe`, Scheduled Tasks, WinEvent/WSL-OOM) are unit-tested
  but have never run on the hardware. **macOS first-run testing is in
  progress** — see [docs/TESTING-macos.md](docs/TESTING-macos.md). Windows is
  next.


## Dashboard

A tailnet-only, loopback-bound web dashboard for reopening, dismissing, or
removing any session from any device.

![The session dashboard](docs/screenshots/dashboard.png)

Each card carries a state badge (live / ghost / crashed), the `#pid · sid8`
identity, the sid's provenance (`injected` / `guessed` / `verified`), and the
last human prompt. Duplicate detection is **confidence-weighted** (audit P3):
two sessions that share an `injected`/`verified` id are a real **duplicate**
(blue); a collision that involves a `guessed` id is only a **possible
duplicate · guessed sid** (amber), because two `--continue` tabs can guess the
same newest transcript.

Cards sort by **true conversation recency** (the transcript's last turn, not
just the last shell action), mark the newest session per directory with a
**latest** chip, and carry a **compaction-pressure badge** that warns when a
transcript is close to the model's context window (so you know a revive will
compact). Every action button — `Kick`, `Close`, `Reopen`, `Untrack`, and the
rest — reports success or failure in a color-coded status toast. Two lazy
panels surface sessions crr *isn't* actively tracking: **Recently untracked**
(one-tap **Retrack**) and **Discoverable** — transcripts on disk crr never
journaled, each with **Adopt** and a confirm-gated **Take over** (stop a
still-live `claude` at a safe turn boundary, then adopt it — the phone-side of
`crr adopt --takeover`). A **search bar** (plus a per-card **Search**) recalls
earlier conversation from transcripts without re-injecting it into a live
session.

**+ New session** (header button) starts a conversation that does not exist
yet: browse the host's folders from your phone (or type a path, or tap a
folder you used recently), pick one, and crr starts `claude` there in a
detached tmux session with Remote Control on (unless you set
`remote_control = false`), named after the folder. The
session gets a card like any other, and you pick it up in the Claude app
under that name. Two things to know:

- **Folder trust.** Claude Code asks "do you trust this folder?" the first
  time it runs somewhere, and crr never answers that for you. The picker
  warns when the chosen folder has no trust record, and a session started
  there waits at that prompt until you answer it on the host
  (`tmux attach -t crr-<session id>`; the notice gives the exact command).
  Folders you have already used with Claude Code are not affected. A git
  repository needs its own trust even inside a folder you trusted, so a
  fresh clone under a trusted `~/projects` warns too.
- **What it exposes.** Anyone who can use the dashboard can list the
  directory names the service user can read and start `claude` in any of
  them. Set `new_session = false` in `config.toml` to turn both endpoints
  off (the picker then says new sessions are off on this machine). See
  [SECURITY.md](SECURITY.md).

The picker has five more controls. Each is described in
[SECURITY.md](SECURITY.md):

- **A first prompt.** A box under the folder list: what you type there is
  the session's first message. It needs the dashboard login to be on;
  without it the box is replaced by the reason and an **Open Settings**
  button, and Start still works without a prompt. The limit is
  `new_session_prompt_max_bytes` (8000) bytes, counted as you type, and a
  prompt cannot begin with `-`. `crr new DIR --prompt TEXT` does the same
  from a shell.
- **A limit.** At most `new_session_max_live` (8) sessions started this way
  run at once. The picker shows "N of M running" and turns Start off at
  the limit until one ends. Sessions you started in a terminal do not
  count. `0` means no limit.
- **New folder.** Creates one folder inside the folder you are looking at
  and opens it: no missing parents, nothing overwritten, and a name that
  is a single plain component.
- **Clone a repository.** Runs `git clone` into a new folder inside the
  folder you are looking at and opens it. It needs the dashboard login to
  be on, accepts only `https://`, `ssh://` and `user@host:path` addresses,
  and is stopped after `new_session_clone_timeout_seconds` (90). The
  picker shows that a clone is running, you can close it meanwhile, and
  the result (or git's error) is there when you come back.
  `new_session_clone = false` removes the button.
- **Pinned folders.** **Pin** keeps the folder you are looking at in a row
  at the top of the picker (up to `new_session_pin_cap`, 20). The list is
  stored on the host, so it is the same on every device. A pinned folder
  that has been deleted stays in the row, marked missing, until you unpin
  it.

The endpoints behind them are `POST /api/new-session` (`"prompt"` beside
`"cwd"`), `POST /api/mkdir`, `POST /api/clone` and `POST /api/pins`;
`GET /api/dirs` tells the page which of them are on offer.

**Saved starts.** A saved start is a folder and an optional first prompt
kept under a name, so a start you make often is one step. The host side is
in this build: `crr starts` and the `/api/saved-starts` endpoints. The
dashboard's own screen for it is separate work.

```sh
crr starts save "Morning triage" ~/projects/app --prompt "Summarise the open issues"
crr starts run "Morning triage"                      # start it now
crr starts schedule "Morning triage" --at "2027-01-03 05:30"
crr starts list
```

- **Running one is a New session start.** The same folder and prompt rules
  are checked when it is saved and again when it is run, it counts toward
  `new_session_max_live`, and it is journaled the same way. A saved start
  whose folder has since been deleted stays in the list, marked missing,
  and refuses to run.
- **A scheduled start runs once.** `schedule` gives a saved start one date
  and time (your host's local time on the command line; stored in UTC and
  shown both ways). crr's watchdog starts it on its first pass after that
  time and clears the time. There is **no repeat**: a daily or weekly
  schedule is not built.
- **Late means missed, not late.** If the machine was off or asleep and the
  watchdog finds the start more than `saved_start_late_grace_minutes` (60)
  after its time, it is marked missed with the reason and is not run.
  Inside that time it also waits on whatever would stop a revival (no
  tmux, an expired Claude login), on the session limit and on
  `new_session = false`. Only the watchdog runs a scheduled start, so its
  service has to be installed and running (`crr service status`).
- **At most once.** crr writes down that it is making the attempt, and
  clears the time, before it starts anything. If it is killed in between,
  the start is not made later; `crr starts list` then shows the outcome as
  unknown.
- **From the dashboard, a prompt needs the login.** Saving or running a
  start that has a prompt, and scheduling any start, need the dashboard
  login to be on. A start with no prompt can be saved and run without it.
  At most `saved_starts_max` (20) are kept. `new_session = false` turns
  all of it off. See [SECURITY.md](SECURITY.md).

**Terminal and Chat.** Every card has a **Chat** button. It opens that
session full-screen on a phone (a panel on a desktop) with two tabs:

- **Chat** is the conversation, read from the session's transcript: your
  prompts, Claude's replies, and a one-line marker for each tool call. It
  refreshes by itself, **Load earlier** pages back to the start, and a box
  at the bottom sends a message (the text, then Enter).
- **Terminal** is what is on the session's tmux pane right now, as plain
  text you can scroll both ways, with a line to type into it and a row of
  keys (Enter, Escape, Tab, the arrows, Backspace, Ctrl-C). This is the
  tab that answers a folder-trust or permission prompt. A session that has
  no conversation yet opens here.

The page reads through `GET /api/chat` and `GET /api/pane` every
`session_view_poll_seconds` (2) while the view is open and the browser tab
is showing, and types through `POST /api/pane-input`. When typing is not
possible the box and the keys are replaced by the reason. Two things to
know:

- **Reading and typing need the dashboard login.** A dashboard you opened
  with "Continue without login" shows the session list and cannot open a
  session: `GET /api/pane`, `GET /api/chat` and `GET /api/changes` answer
  `403` with the reason, and typing is refused. Set a passphrase in
  Settings and sign in first. To let a dashboard without a login read
  sessions again (it still cannot type or send files), set
  `session_view_requires_login = false`.
- **What it exposes, and the switches.** Anyone signed in to the dashboard
  can read the terminal text and the conversation of your tmux-held
  sessions. `session_input = false` turns typing off; `session_view =
  false` turns the whole surface off (these endpoints, the what-changed
  view and file upload below) and removes the Chat button. A
  session that is not held in tmux (one running in a terminal tab) has a
  conversation to read and no pane to show or type into. See
  [SECURITY.md](SECURITY.md).

The terminal is plain text, not a terminal emulator: no colors, and a
full-screen program is shown as the characters on its screen. The view has
been driven in a browser against tmux with a stand-in program in place of
`claude`; it has not been tried against a real Claude Code session yet.

**What changed.** `GET /api/changes?pid=N` (and `crr changes N` in a
terminal) reports what git says about the folder a session runs in: the
branch, the changed files with their staged and unstaged status, and the
diff of tracked files, staged and unstaged apart. It is read-only. Untracked
files are listed by name only, a binary file is named and not shown, and a
long answer is cut and says so (`session_changes_max_files`, 200;
`session_changes_max_diff_bytes`, 256 KiB; `session_changes_timeout_seconds`,
10). The folder is the one crr recorded for the session; the request
cannot name another. git is run so that nothing the repository's own
configuration names can execute (see [SECURITY.md](SECURITY.md)); one
effect is that files handled by a filter such as Git LFS can read as
modified, and changes inside submodules are not listed. A folder that is
not a repository, a host without git, and anything git refused each read
as their own state with the reason. `session_changes = false` turns it
off.

**Send a file to a session.** `POST /api/upload?pid=N&name=photo.jpg`
with the file as the request body (`Content-Type:
application/octet-stream`) writes it to `.crr-uploads/` inside the
session's folder and answers with the full path, so you can tell Claude
where it is. Nothing is typed into the session. It needs the dashboard
login, like typing. The name is reduced to a plain file name (letters,
digits, `.`, `_`, `-`), an existing file is never overwritten (`photo.jpg`
becomes `photo-1.jpg`), and a file over `upload_max_bytes` (10 MiB) is
refused without being read. crr creates `.crr-uploads/` with a `.gitignore`
that ignores everything in it. `session_upload = false` turns it off.

These two are endpoints and a command so far; the dashboard page does not
have buttons for them yet.

![Discoverable sessions, each with Adopt and Take over](docs/screenshots/discovery.png)

**Discovery** surfaces `claude` transcripts on disk that crr never tracked.
**Adopt** journals one as a recoverable session; **Take over** — the phone-side
of `crr adopt --takeover` — stops a still-live `claude` at a safe turn boundary
first, then adopts it, so no second copy races the first. A separate lazy
**"Why did sessions die?"** panel (not shown) leads with a plain-English
verdict — out-of-memory, kernel panic, unexpected shutdown, clean reboot, or
"looks clean" — above the raw journald/WinEvent evidence.

## Install

Requires Python ≥ 3.11 and `tmux`. Zero runtime dependencies otherwise.

### One-shot bootstrap (Linux, macOS, WSL)

The fastest path on a supported OS. It detects the platform, checks the
prerequisites (offering to install any that are missing — it never
force-installs a system package), installs crr with pipx, drops the shell shim
into the right rc file, installs the platform services, then sets up
Tailscale — the way you reach the dashboard from your phone: it offers to
install tailscale if it's missing, walks you through the one-time tailnet
sign-up (waiting for you to finish it in the browser), and offers to expose the
dashboard on your tailnet, explained in full and only after an explicit yes.
Idempotent: safe to re-run to refresh an install.

```sh
curl -fsSL https://raw.githubusercontent.com/InfiniteInsight/Claude-Remote-Rescue/main/bootstrap.sh | bash
# or, from a checkout (installs that checkout):
./bootstrap.sh
```

Flags: `-y` (unattended), `--dry-run` (show, don't change),
`--shell bash|zsh|fish`, `--tailscale` / `--no-tailscale`,
`--from-local` / `--from-git`.

### Manual install

> **Not on PyPI yet** (still pre-release). Install from source until the first
> published release:
> ```sh
> pipx install "git+https://github.com/InfiniteInsight/Claude-Remote-Rescue"
> # or, from a checkout:  pipx install .
> ```

1. **Shell shim** — source it from your rc file so shells journal
   themselves and `claude` launches become identifiable:
   ```sh
   crr shim fish >> ~/.config/fish/config.fish     # or: bash -> ~/.bashrc, zsh -> ~/.zshrc
   ```
2. **Watchdog + dashboard + keep-awake** — install the user services
   (autonomous revival, a dashboard that survives logout/reboot, and the
   keep-awake loop):
   ```sh
   crr systemd --install       # Linux; prints first with no args, so you can inspect
   crr launchd --install       # macOS (launchd user agents) — see docs/TESTING-macos.md
   ```
   Both install **three** units: revive, web, and `crr-awake`. The
   keep-awake loop does nothing until you turn it on — `power_block` is
   `off` by default (see [Keeping the machine awake](#keeping-the-machine-awake)).

   `crr schtasks` (Windows/WSL) installs the watchdog and dashboard
   **only** — no keep-awake task. Run `crr awake` yourself there, or
   install the systemd units inside WSL.
   Run `crr schtasks --install` from the shell you use `claude` in: it
   records that shell's `claude` and tools as the PATH revived sessions
   run with, and `crr doctor` shows it as `revival PATH`.

   On WSL with systemd, also consider `crr wsl-repair --install`. It installs
   a small root timer that re-registers WSL interop and remounts a dead `C:`
   (or other DrvFs drive) in systemd's mount namespace, the one the
   dashboard runs in. That namespace can lose its `C:` while your terminals
   still see a healthy `/mnt/c`, and then the dashboard cannot open Windows
   Terminal tabs. `crr wsl-repair` with no flag shows the state.
3. **Expose the dashboard on your tailnet** (loopback-only by default):
   ```sh
   tailscale serve --bg 8377
   ```
4. **Check the install:**
   ```sh
   crr doctor
   ```
5. **Optional: tell crr when you end a session at the prompt.** An `/exit` is
   already a deliberate close wherever you type it. Ctrl+D or a double
   Ctrl+C in a tab crr doesn't track leaves nothing crr can read, so that
   conversation is revived once. See
   [Ending a session without `/exit`](#ending-a-session-without-exit-optional).

macOS is unit-tested but not yet hardware-verified — if you're trying it there,
[docs/TESTING-macos.md](docs/TESTING-macos.md) is the first-run guide.
Additionally if your mac is using FileVault it will not be able to automatically 
rescue your sessions from a reboot.

### Windows tray app (optional)

On Windows with WSL, [`tray/`](tray/) holds an Electron tray app that shows crr's
state in the system tray, embeds the dashboard, shows crr's service logs, edits
crr's settings, and starts and stops crr in WSL without ever waking it. While
it runs, crr hands it the terminal tabs it wants opened (a reopen, an
untrack, the watchdog's revival): the app sits in your interactive Windows
session, where a tab it opens reliably appears. It is built separately from
the Python package; see [tray/README.md](tray/README.md).

### Reaching the dashboard on your tailnet

crr binds the dashboard to **loopback only** (`127.0.0.1:8377`); it is never
exposed to the network directly. You reach it from your phone or another
machine through Tailscale, which is the **auth boundary** — anyone on your
tailnet who can reach the node can reach its dashboard (crr has no accounts or
passwords of its own).

`tailscale serve --bg 8377` (manual-install step 3, or set up by the
bootstrap) proxies HTTPS 443 → the local `8377`, so each machine's dashboard
lives at its own MagicDNS name, **with no port in the URL**:

```
https://<node-name>.<tailnet-name>.ts.net/
```

crr is **per-host** — no central server, no cross-machine view. Each computer
runs its own crr and gets its own tailnet URL; you bookmark one per machine.

#### Making the URL friendlier (optional, one-time)

The default name (e.g. `desktop-8f3kq2.tail3af2d9.ts.net`) is hard to
remember. Two Tailscale-side tweaks fix most of it — **neither is exposed in
the Tailscale API**, so both are done by hand:

1. **Rename the node** (the `<node-name>` part). On the device itself:
   ```sh
   tailscale set --hostname=lovelace
   ```
   or rename it in the [admin console](https://login.tailscale.com/admin/machines)
   (Machines → the device → **Edit machine name**). MagicDNS regenerates the
   name. (There is no API for this — see Tailscale
   [issue #4121](https://github.com/tailscale/tailscale/issues/4121).)

2. **Rename the tailnet** (the `<tailnet-name>.ts.net` suffix). Admin console
   only: **[DNS page](https://login.tailscale.com/admin/dns) → Rename tailnet
   → confirm → pick one of the offered names** (Re-roll for more). Requires
   Owner/Admin/Network-admin. Tailscale only offers *randomized* names
   (e.g. `yak-bebop.ts.net`), not a free-text vanity name; a fully custom
   domain requires [contacting Tailscale support](https://tailscale.com/contact/support).

   ⚠️ **Renaming the tailnet breaks the old URL and its HTTPS cert** (MagicDNS
   names, certs, and shares all depend on the tailnet name). After renaming,
   re-run `tailscale serve --bg 8377` on **each** node to re-issue the cert for
   the new name, and update your bookmarks. crr itself needs no change — its
   host allowlist matches any `*.ts.net` name automatically.

## Ending a session without `/exit` (optional)

crr treats a typed `/exit` as a deliberate close, in any tab. Ctrl+D and a
double Ctrl+C end a session just as deliberately, but in a tab crr doesn't
track they leave no trace crr reads, so the watchdog revives that
conversation once.

Claude Code has a documented
[`SessionEnd` hook](https://code.claude.com/docs/en/hooks.md#sessionend) that
says why a session ended. crr can use it, **only if you ask**:

```sh
crr hooks              # shows whether it is installed and the exact entries; changes nothing
crr hooks --install    # adds crr's entries to ~/.claude/settings.json
crr hooks --uninstall  # removes those entries and nothing else
```

`--install` adds two entries: this one, and the `Notification` hook described
in [Know when a session needs you](#know-when-a-session-needs-you-optional).
Both are printed before anything is written. There is no flag to install
only one; `--uninstall` removes both.

- **It is opt-in.** Nothing else in crr installs it: not the bootstrap, not
  `crr systemd --install`, not the dashboard. `crr doctor` says whether it is
  there.
- **It edits a file that is yours.** `~/.claude/settings.json` (or
  `$CLAUDE_CONFIG_DIR/settings.json`) is Claude Code's user settings file.
  `--install` prints the entry before it writes, adds one `SessionEnd` command
  hook, and leaves every other key and every other hook as they were. The
  first time crr changes the file it keeps the original beside it as
  `settings.json.crr-backup`. It refuses, and writes nothing, if the file is
  not valid JSON, is not a JSON object, has `hooks` laid out in a way it does
  not recognise, is read-only, or changed while crr was reading it. A
  symlinked file stays a symlink.
- **What it does.** When a session ends, Claude Code runs
  `crr hook session-end` with the reason. crr records the end only for the
  reason `prompt_input_exit`, which Claude Code documents as "User exited
  while prompt input was visible". The watchdog then leaves that
  conversation closed, by the same rule as an `/exit`: adopting, reopening
  or resuming it afterwards brings it back. Every other reason (`clear`,
  `resume`, `logout`, `other`) records nothing, so the session still
  revives. The command exits 0 whatever it is given and runs for a fraction
  of a second.
- **What is not known.** The documentation lists the reasons but not which
  keys produce which: that Ctrl+D and a double Ctrl+C report
  `prompt_input_exit` is what its wording implies, and has not been checked
  against a running Claude Code. It also does not say whether the hook runs
  when a terminal window is closed or the process is killed, or which reason
  it reports then. Any end that reports `other`, or runs no hook, is revived
  as before. `session_end_hook.log` in crr's state directory has one line
  per session end with the reason Claude Code gave, so you can see what your
  version does. Claude Code also documents cases where it runs no user hook
  at all: `disableAllHooks` in force, an administrator's
  `allowManagedHooksOnly`, and a folder whose trust dialog has not been
  accepted. Those sessions revive as before too.
- **To remove it:** `crr hooks --uninstall`, before uninstalling crr. If crr
  is already gone, delete the entry whose command ends in
  `hook session-end --installed-by=crr-hooks/1` from
  `~/.claude/settings.json` by hand. Until you do, the hook fails to start at
  the end of each session, which Claude Code documents as a non-blocking
  error: the session ends as usual.

## Know when a session needs you (optional)

A session that stops to ask permission, asks a question, or finishes and
sits at the prompt looks the same from outside as one that is working. With
the second entry `crr hooks --install` adds, it says so.

Claude Code runs its documented
[`Notification` hook](https://code.claude.com/docs/en/hooks.md#notification)
when it wants your attention. crr's entry on that hook runs
`crr hook notification`, which records the wait in crr's state directory.
From then on:

- the session's entry in `GET /api/sessions` carries `attention` (the kind of
  wait, Claude Code's one-line message, and since when), and `crr status`
  marks the line `[needs you: permission]`, `[needs you: question]` or
  `[needs you: idle]`;
- if you ran `crr notify set`, your phone gets a notification (below).

Three kinds of wait are recorded: a permission prompt nobody has answered
(`permission_prompt`), a question (`elicitation_dialog`,
`elicitation_url_dialog`, `agent_needs_input`) and a finished turn with
nothing typed since (`idle_prompt`). Every other notification is ignored.

**crr observes; it never decides.** The hook command prints nothing and
always exits 0, and Claude Code runs it `async`, so it cannot allow, deny,
answer or delay anything. crr does not install a `PermissionRequest` hook
and never will: what Claude may do stays between you and Claude Code.

**When the mark goes away.** Claude Code does not tell a hook that a prompt
was answered, so crr works it out: the mark clears when the session's
transcript is written to more than `attention_clear_margin_seconds` (2) after
the wait was recorded, when the session stops running or crr revives it, or
after `attention_max_age_hours` (24). The watchdog removes the stale record
on its next pass. A session that is answered and immediately asks again gets
a new record from the next notification.

**What is not known.** The hook's behaviour is taken from Claude Code's
documentation and has not been checked against a running Claude Code: how
long after a prompt appears the notification fires, whether answering always
writes the transcript promptly, and whether your version honours `async`
(the entry also sets a 30-second `timeout`). Claude Code runs no user hook
while `disableAllHooks` is set, under an administrator's
`allowManagedHooksOnly`, or in a folder whose trust dialog has not been
accepted, so a session waiting at that dialog is not marked.
`notification_hook.log` in crr's state directory has one line per
notification with the type Claude Code gave, so you can see what your
version sends.

### A notification on your phone

```sh
crr notify set https://ntfy.sh/<a-long-random-topic>   # on; replaces any earlier setting
crr notify set URL --token-stdin < token-file           # with an access token
crr notify status                                       # on or off, and the host only
crr notify test                                         # send one now
crr notify off                                          # off; forgets the URL and token
```

crr sends one HTTP `POST` per wait to the URL you give, in the form
[ntfy](https://docs.ntfy.sh/publish/) documents and several self-hosted
servers accept. It is off until you run `crr notify set`; there is no
default server.

- **What is sent, by default:** a fixed line such as "A Claude session is
  waiting for a permission answer", a fixed title, a priority and a tag. No
  folder, no session id, no machine name and nothing Claude said: the
  message passes through a server crr does not run and lands on a lock
  screen. `--include-details` adds the session's folder name (its last path
  component) and Claude Code's message to the body, for a server you trust.
- **Where it goes is set only here.** The URL and the token are stored in
  `notify.json` in crr's state directory, readable only by you. They are not
  in `config.toml`, the dashboard cannot read or change them, and no crr
  command prints the topic or the token again (`crr notify status` and
  `crr doctor` name the host). The topic is a secret on a public server:
  anyone who knows it can read what is posted there.
- **https only**, except `http://` to a server on this machine. Redirects are
  not followed (one would carry your token to another host).
  `--click-url URL` sets what a tap on the notification opens, for example
  this dashboard.
- **At most one per session and kind every `notify_min_interval_seconds`
  (60).** `notify_permission`, `notify_question` and `notify_idle` choose
  which kinds notify (all on). A failed send is logged by kind and not
  retried; it gives up after `notify_timeout_seconds` (5).

### Answering a numbered prompt from the dashboard

When the last lines of a session's terminal show a numbered prompt (two to
nine options, one of them marked by the cursor), `GET /api/pane` lists them
as `choices`, with a `choices_digest` of the prompt they belong to. A
`POST /api/pane-input` with `{"pid": N, "choice": {"send": "2", "digest":
"<that digest>"}}` types that one digit and nothing else. crr reads the
terminal again first and refuses ("the prompt changed; look again") unless
it still shows the same prompt, so a tap never lands on a different question
than the one you read. It is typing into a session, so everything that
applies to typing applies: the dashboard login, `session_input`, and a log
line per choice.

## Commands

| Command | What it does |
| --- | --- |
| `crr status [--json]` | List journaled sessions and their state (live / ghost / crashed); a session waiting on you is marked `[needs you: ...]` when the Notification hook is installed |
| `crr revive` | Revive crashed claude sessions into detached tmux (the watchdog runs this) |
| `crr reopen --pid N` (alias `crr restore --pid N`) | Revive one specific crashed or ghost session now (ghost: closes the orphaned shell and archives the conversation for revival) |
| `crr reopen --sid ID` / `crr reopen --host-crash-loop` | Restore a session the reviver parked as `host-crash-loop` (its host kept going down shortly after each revival, so it stopped reviving it) — host-death and strike counters reset. `--sid` restores one and reopens it now; `--host-crash-loop` restores all of them and the watchdog revives them on its next pass. Strike give-ups (`gave-up`) are not eligible |
| `crr dismiss --pid N` | Clean up a crashed session without reviving (archives it) |
| `crr remove --pid N` | Delist a session, touch nothing else |
| `crr starts [list \| save NAME [DIR] [--prompt TEXT] \| delete START \| run START \| schedule START --at WHEN \| unschedule START]` | Saved starts: a folder and an optional first prompt under a name. `run` starts one now, exactly as `crr new` would. `schedule --at "2027-01-03 05:30"` (host local time) has the watchdog start it **once**, unattended, at that time; more than `saved_start_late_grace_minutes` (60) late and it is marked missed instead of run. There is no repeating schedule. `START` is a name, an id, or the start of an id; `list --json` prints the `/api/saved-starts` payload |
| `crr new [DIR] [--prompt TEXT]` | Start a **new** Claude session in `DIR` (default: the current directory) in detached tmux with Remote Control on, and journal it so the dashboard and watchdog treat it like any other session. The command-line form of the dashboard's **+ New session**. Refuses a folder that is not an enterable directory; says so when Claude Code has no trust record for the folder, because the session then waits at its folder-trust prompt (`tmux attach` to answer it). `--prompt TEXT` gives claude its first message as one argument: at most `new_session_prompt_max_bytes` (8000) bytes, and not starting with `-`, which claude would read as an option (write `--prompt="..."` for text your shell would split) |
| `crr changes PID [--json]` | Show what git says changed in the folder of session `PID`: branch, changed files (staged / unstaged), and the diff of tracked files. Read-only, and the same answer as the dashboard's `GET /api/changes` (`--json` prints that payload). Exit 0 when git answered, 2 with the reason when the pid is not tracked, the folder is not a repository, git is not installed, or git refused |
| `crr kick <pid>` | Restart claude in place on the same conversation |
| `crr close <pid>` | End a live session (remote exit); no revival |
| `crr untrack <pid>` (alias `crr detmux <pid>`) | Stop tracking a session — re-home a revived tmux session into a visible tab, archive it, and delist it (dashboard button: `Untrack` — the tab still runs tmux underneath) |
| `crr untmux <pid>` | Kill a parked tmux session and relaunch `claude --resume` directly in a visible tab, no tmux wrapper left behind (dashboard button: `Un-tmux`, confirm-gated) |
| `crr retrack [--last N \| --sid ID]` | Undo untrack/detmux: restore the N most-recently untracked sessions (default 10), or one by `--sid`, back into crr's management |
| `crr discover [--adopt SID]` | List untracked transcripts crr never journaled, or adopt one with `--adopt` into crr's management (revive via `crr reopen`; if the session is still alive elsewhere the watchdog leaves it alone while it can see that process, but `crr reopen` would start a second `claude --resume`) |
| `crr adopt SID [--takeover] [--wait N]` | Adopt a discoverable session id. Plain, this is identical to `crr discover --adopt SID` — a session recorded as recoverable, not attached to any process. With `--takeover` (**destructive, default off**): first locate the live `claude --resume SID` process, wait for it to reach a clean turn boundary (an idle transcript ending in a finished assistant turn — never mid-tool-call or mid-reply), stop it in a way the shim's repair loop won't silently respawn, then adopt — so the watchdog's later revive is a genuine takeover: the sole `claude --resume SID` on that conversation, not a second one racing the first. Refuses (never kills) if: no live `--resume SID` process can be found (a freshly-started, non-`--resume` claude generates its sid internally and can't be located this way — start it with `--resume` first, or adopt without `--takeover`); it's still actively writing past `--wait` seconds (default: config `takeover_max_wait_seconds`, 180s); it goes quiet but is parked mid-turn or mid-reply, not a safe boundary; or the sid becomes tracked by something else in the small window before the kill Also works on a crashed session the watchdog is leaving alone: it stops the other copy, and the watchdog revives the session. |
| `crr rescued` | List conversations the reviver already parked in tmux from a previous boot, awaiting re-home |
| `crr diagnose [--json]` | Explain why the previous boot / sessions may have died |
| `crr gc` | Drop archive records past the retention window, deliberate ends the SessionEnd hook recorded more than `session_end_keep_days` (30) ago, and "needs you" records that no longer count |
| `crr hooks [--install\|--uninstall] [--crr-bin PATH]` | Report on (or install/uninstall) crr's two opt-in Claude Code hooks, `SessionEnd` and `Notification`: one entry each in your `~/.claude/settings.json`, written only by this command. Bare, it prints the entries and changes nothing. See [Ending a session without `/exit`](#ending-a-session-without-exit-optional) and [Know when a session needs you](#know-when-a-session-needs-you-optional) |
| `crr hook notification` | [hooks] What the `Notification` entry runs; not for running by hand. Reads Claude Code's Notification JSON on stdin, records that the session is waiting on you, sends the phone notification if `crr notify set` was run, prints nothing and always exits 0 |
| `crr notify set URL [--token-stdin] [--include-details] [--click-url URL]` / `status` / `test` / `off` | Phone notifications for a waiting session: one POST to an ntfy-compatible topic URL. Off until `set`. The URL and token live in a private file in crr's state directory, never in `config.toml` and never behind a dashboard endpoint; `status` names only the host. See [A notification on your phone](#a-notification-on-your-phone) |
| `crr hook session-end` | [hooks] What that entry runs; not for running by hand. Reads Claude Code's SessionEnd JSON on stdin, records an end Claude Code reports as `prompt_input_exit` so the watchdog won't revive it, always exits 0 |
| `crr archive --list` | List archived (revival-preserved) sessions: reason, archived-at, sid8, cwd |
| `crr recall <query> [--pid N \| --sid ID \| --all] [--cwd DIR] [-n N]` | Search a session's transcript for earlier conversation (print-only, never re-injects) |
| `crr web [--port N]` | Serve the dashboard (loopback only) |
| `crr qr [--json]` | Print a scannable QR code of this machine's tailnet dashboard URL (scan it to open the dashboard on your phone). `--json` prints a versioned payload instead (`url` a phone can reach or null, the setup `hint` when there is none (null whenever `url` is set), the `loopback_url`, whether the dashboard answers there, and `degraded` when `settings.json` could not be read or the tunnel provider failed, so a null `url` may not mean "no tunnel") and exits 0 even when `url` is null |
| `crr awake [--once]` | [service] Hold the machine awake while a Claude session is live. The loop, not a durable OS reservation: the hold is a child process of this command, so stopping it releases the hold. Off unless `power_block` is set. Lid close is never blocked |
| `crr power [--release]` | Report what crr is holding awake and why — or why not. `--release` stops the keep-awake loop (that *is* the release; there is no other handle) |
| `crr systemd [--install\|--uninstall]` | Print (or install/uninstall) the Linux user units: watchdog timer + dashboard + keep-awake (`crr-awake.service`) |
| `crr service status [--json]` / `crr service start` / `crr service stop` | Report on, start, or stop crr's three units (watchdog timer, dashboard, keep-awake). `stop` is a runtime stop only: it never disables the units and never touches tmux sessions, so they come back at the next WSL restart, reboot, or `crr service start`. `stop` refuses (exit 1) while the dashboard unit systemd has loaded predates `KillMode=process`, or its KillMode can't be read, because stopping that unit ends the conversations the dashboard reopened; run `crr systemd --install` first. `status` gives the dashboard URL the dashboard really answers on (the running process's port, else the installed unit's, else `dashboard_port`), and reports a WSL host where crr runs as Windows Scheduled Tasks as `unsupported`, so `start`, `stop` and `crr logs` exit 2 there |
| `crr service restart --service web\|awake` | Restart the dashboard (`web`) or keep-awake (`awake`) now, so it picks up a changed setting; this is the command `crr config set` names when a change needs a restart. Running sessions are left alone. Restarting the dashboard refuses (exit 1) under the same rule as `crr service stop`: while the loaded dashboard unit predates `KillMode=process`, or its KillMode can't be read, run `crr systemd --install` first. The watchdog is a timer, so it has nothing to restart. Exits 2 where `crr service start` does |
| `crr logs [--service revive\|web\|awake] [--lines N] [--follow]` | Show the journal of one of crr's own services: `revive` (the watchdog, default), `web` (the dashboard) or `awake` (keep-awake). Shows the last `--lines` lines (default `logs_default_lines`, 200); `--follow` keeps following until you Ctrl-C. Linux with systemd only |
| `crr launchd [--install\|--uninstall]` | Print (or install/uninstall) the macOS launchd user agents (watchdog + dashboard + keep-awake) |
| `crr schtasks [--install\|--uninstall]` | Print (or install/uninstall) the Windows/WSL Scheduled Tasks (watchdog + dashboard). **No keep-awake task** — the command says so; run `crr awake` yourself or use `crr systemd --install` inside WSL |
| `crr holder [status\|pause MIN\|stop [--until-reboot]\|resume] [--shutdown]` | WSL only: control the `crr-wsl-boot` holder task (registered by `crr reachable-at-boot --install`) that keeps the distro running. It re-arms every minute, so to shut WSL down on purpose, `pause`/`stop` first (`--shutdown` does both). `resume` starts it again at once. A pause expires on its own; `--until-reboot` lasts until Windows next restarts |
| `crr wsl-repair [--install\|--uninstall\|--print-script] [--yes]` | WSL with systemd only: show (or install/uninstall, as root through `wsl.exe -u root`) the `crr-wsl-repair` timer. At boot, every `wsl_repair_interval_seconds` and whenever systemd remounts binfmt_misc, it re-registers the WSLInterop handler if none is registered and remounts any DrvFs drive whose mount answers Input/output error. `--install` shows the files and unit texts and asks `[y/N]` (`--yes` skips the question, and is required without a terminal). `--print-script` prints the root script, so `crr wsl-repair --print-script \| sudo bash` installs it by hand. Runs log to `journalctl -u crr-wsl-repair.service` |
| `crr config --effective [--json]` | Every config key with its value and origin (`override` / `configured` / `default`), including values set from the dashboard. `--json` adds each key's default, type, how a change takes effect and, for a number, its `range` (`min`, `max`, and `zero_ok` when 0 is also legal), plus `degraded` when `config.toml` was set aside as bad or a settings file could not be read |
| `crr config set KEY VALUE` / `crr config unset KEY` | Change a setting without touching `config.toml` (crr never writes it): the value is validated and stored in a crr-owned `config_overrides.json` (the dashboard-owned keys go to the dashboard's own stores). Prints how the change takes effect (`live`, `restart-web`, `restart-awake`, `reinstall`, `windows-installer`) and the command to run. List keys take JSON, e.g. `crr config set host_allowlist_extras '["a.example"]'`. `discover_exclude_dirs` takes the whole list `--effective` shows: entries that come from `config.toml` (or the built-in default) stay there and can only be removed in `config.toml`, and the rest go to the dashboard's exclusions. A value that starts with `-` needs `--` before the key, e.g. `crr config set -- wt_profile -x`; the tray always passes `--`. A number must be inside its key's range (`crr config --effective --json` lists them): a port of 0 or a negative timeout is refused. Exit 2 for an unknown key, a bad or out-of-range value, or a built-in prior crr doesn't read from settings; exit 1 when a store it would write is unreadable |
| `crr doctor` | Install-health checklist |
| `crr tray poll --json --app-version V --pid N` / `crr tray done --id ID (--ok \| --error TEXT \| --unconfirmed TEXT)` | [tray app] The Windows tray app's side of the tab handoff; not for running by hand. `poll` records the app's heartbeat and claims the pending tab requests, each handed out exactly once, and prints them as a versioned payload with the interval to poll at (`tray_poll_interval_seconds`). `done` reports what became of a claimed request: the tab opened, it certainly did not (crr then uses its own launchers), or the app could not tell (crr reports "could not confirm" and opens nothing itself). On WSL crr asks the app first while its last poll is at most `tray_heartbeat_fresh_polls` intervals old (0 switches that off); a request nobody claims within `tray_claim_timeout_seconds` is withdrawn, so one tab never opens twice. `crr doctor` says whether the app is polling |
| `crr shim <shell>` | Print the shell shim to source from your rc file (fish/bash/zsh) |
| `crr repair-check --pid N` | [shim] Read/clear a session's relaunch/close flag |
| `crr rescue-check` | [shim] Once per boot, offer to re-home rescued conversations into visible tabs |

Targets: headless Linux (now), macOS / Linux-desktop / Windows-WSL (later).
Shells: zsh, bash, fish.

## Keeping the machine awake

A remote Claude session dies when the machine it runs on sleeps. `crr awake`
is a loop that holds the machine up **only while a Claude session is
actually live**, and drops the hold the moment the last one ends.
It will not stop Windows Update from installing updates and restarting.
Instead it will rescue your sessions and restart them as soon as the computer
boots again, even without you unlocking it and logging in.

**It is off by default.** A tool that silently stops your laptop from
sleeping is not a tool you asked for, so nothing happens until you set
`power_block` in `config.toml`:

| Key | Default | What it does |
| --- | --- | --- |
| `power_block` | `"off"` | `"off"`, `"sleep"`, or `"sleep+shutdown"`. What to hold while a session is live |
| `power_block_requires_ac` | `true` | Only hold while on AC. On battery — or when the power source **cannot be read** — crr holds nothing and says so |
| `power_block_max_hours` | `12` | Windows/WSL only: the holder child expires after this, so a crashed crr cannot pin the host awake forever |
| `power_poll_seconds` | `30` | How often the loop re-decides |
| `power_state_max_age_multiplier` | `3` | A report older than `power_poll_seconds ×` this is treated as UNKNOWN, not as still-true |

```sh
crr awake            # run the loop in the foreground (Ctrl-C releases)
crr awake --once     # one decide-and-apply pass, then release and exit
crr power            # what is held right now, and why — or why not
crr power --release  # stop the loop, which IS the release
```

**Closing the lid is never blocked**, on any platform. On Linux the hold is
`systemd-inhibit --what=sleep --mode=block`, and logind exempts the lid
from inhibitors by default; on a host that has turned that exemption off
(`LidSwitchIgnoreInhibited=no`) — or whose logind config crr cannot read —
crr **refuses the sleep hold and prints why** rather than touching the lid.

**The hold is a child process of `crr awake`, not a durable OS
reservation.** That is deliberate: it cannot outlive crr. It also means
there is no separate "unhold" button — stopping the loop is the release,
which is exactly what `crr power --release` does (`systemctl --user stop
crr-awake.service`, or the launchd equivalent on macOS). If you started
the loop by hand rather than through a unit — the headless escape hatch —
stop that process directly; `crr power --release` will say so if the unit
stop finds nothing.

**A hold is never invisible.** `crr awake` stamps a small `power.json` in
the state dir after every poll, and `crr power` / `crr doctor` read it
from their own separate processes. They distinguish four things that used
to look alike:

- `holding: sleep — <reason>` — a live, current, trusted claim.
- `holding: nothing — <reason>` — a **known** nothing (`power_block is
  off`, `no live claude session`, `on battery`).
- `holding: unknown — <reason>` — the report cannot be trusted right now:
  the loop that wrote it is gone, its last report is too old, the file is
  corrupt — or a hold was **asked for and not obtained**. `crr doctor`
  shows these as `[WARN]`, never `[ok  ]`.
- `NOT holding: sleep — asked for and not obtained` alongside a real
  hold — a **partial** hold; crr got some of what you asked for and names
  the rest.
