# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [0.1.0] — unreleased

No tag or release has been cut yet. This section describes everything on
`main` as of the packaging work, pending the first public `v0.1.0` tag. Licensed MIT.

### Added

- **Start a new session in a folder you pick, from the dashboard or the
  command line.** A **+ New session** button in the dashboard header opens a
  folder picker: it lists the host's directories (`GET /api/dirs`, a new
  versioned payload, `DIRS_CONTRACT_VERSION = 1`), takes a typed path, and
  offers the folders of recent sessions. **Start session here** posts the
  folder to `POST /api/new-session`, which starts
  `claude --session-id <new uuid> --remote-control <folder name>` in a
  detached tmux session (`crr-<session id>`) and journals it, so the card,
  Kick/Close/Untrack and the watchdog all work on it as they do on a revived
  session. `crr new [DIR]` does the same from a shell. Until now crr could
  only bring back conversations that already existed. Details:
  - The listing has directories only, never files, hides dot-directories
    unless asked, and is capped at `new_session_dir_cap` (500) with a
    "showing the first N" note when it cuts.
  - Claude Code's folder-trust prompt is never answered or pre-accepted by
    crr. crr reads Claude Code's own record (`~/.claude.json`, or
    `$CLAUDE_CONFIG_DIR/.claude.json`) read-only: the picker warns when the
    folder has no trust record, and a session started there is reported as
    started-with-a-warning, with the `tmux attach` command to answer the
    prompt on the host. The reader follows Claude Code's documented keying:
    inside a git repository the record that counts is the repository
    root's, so a clone or `git init` under a trusted parent folder warns
    (a trusted parent does not cover a nested repository), and a subfolder
    of a trusted repository does not.
  - A session whose tmux pane is gone `new_session_settle_seconds` (1.0)
    after the start is reported as a failure and its journal entry is
    removed, so a missing `claude` on the service's PATH does not show up
    as a success.
  - `new_session = false` turns the button's endpoints off (`/api/dirs`
    answers 404, `/api/new-session` 503). Config defaults v32 adds
    `new_session`, `new_session_dir_cap`, `new_session_suggest_cap` (8) and
    `new_session_settle_seconds`; all four apply on a dashboard restart.
    Page v82, then v83 for the nested-repository wording of the warning.
  - Not verified against a real Claude Code session in this change: the
    end-to-end run used a stand-in `claude` script. What Claude Code does
    at the trust prompt under `--remote-control` is not documented, so the
    warning is worded for the case where it waits.
- `crr wsl-repair [--install | --uninstall | --print-script]` (#196): a root
  systemd timer for WSL distros running systemd. At boot, every
  `wsl_repair_interval_seconds` (300) and whenever systemd remounts
  binfmt_misc, it re-registers the WSLInterop handler if none is registered,
  and remounts any DrvFs drive whose mount answers EIO or ENOTCONN, keeping
  its drive letter and an allowlist of validated options. The incident behind
  it: systemd's mount namespace, which crr-web shares, lost its `C:` mount
  while terminals' `/mnt/c` stayed fine, so the dashboard could open no
  Windows tabs. The root program is `crr/adapters/wsl_repair_program.py`,
  stdlib-only and copied as is to `/usr/local/libexec/crr-wsl-repair`. It
  takes no input and logs every check and action to the journal. The install
  goes through `wsl.exe -u root`: it shows the files and unit texts, asks
  `[y/N]` (or takes `--yes`), and checks each file's sha256 before moving it
  into place. With no flag, the command shows whether the timer is installed
  and current, and how interop and each DrvFs drive look from crr's own
  process. When the #195 tab refusal is about a dead `C:` or a missing
  WSLInterop handler and the timer is not installed, the refusal says to
  run `crr wsl-repair --install`. A remount carries each option once
  (mount.drvfs adds its own `symlinkroot=`, which would otherwise pile up
  one copy per repair). New
  config (defaults v31): `wsl_repair_interval_seconds`,
  `wsl_repair_run_timeout_seconds`, `wsl_repair_stat_timeout_seconds`,
  `wsl_repair_command_timeout_seconds`.
- Session journal + classifier: `register`/`deregister`/`last-cmd` shell
  hooks feed a per-shell journal, and a classifier turns raw journal state
  into `live` / `ghost` / `crashed` session status.
- Shell shims for fish, bash, and zsh (`crr shim <shell>`), each providing a
  `claude()` wrapper that injects and journals a `--session-id` on fresh
  launches and tracks resumed/continued sessions by guessed or verified sid.
- tmux reviver (`crr revive`) that resumes crashed sessions into detached
  tmux, with a give-up guard against repeated-crash loops and a
  cross-platform boot-identity adapter so a session from a previous boot is recognized as crashed rather than mistaken for live under pid reuse.
- Remote session control: `crr kick` (restart claude in place on the same
  conversation) and `crr close` (cooperative remote exit, no revival),
  backed by a 3-state flag store (`relaunch` / `close` / absent) and a
  shim-side repair loop (`crr repair-check`) that each `claude()` wrapper
  consumes after every claude exit to branch on kick/close/crash.
- `crr detmux` — re-home a revived (tmux-parked) session into a visible
  terminal tab, with a matching dashboard button (labeled `Untrack` on the
  dashboard — the tab still runs tmux underneath, so the button no longer
  claims otherwise; the op/API name stays `detmux`).
- `crr untmux` — the genuinely tmux-free counterpart: kills the parked
  tmux session and relaunches `claude --resume <sid>` directly in a
  visible tab, no wrapper left behind. Same classifier/parked/live gates
  as `detmux`, plus a spawner-availability refusal that runs *before* the
  kill so a missing spawner never destroys a live tmux session. Archives
  successes with reason `untmuxed` (terminal — not revived by the
  watchdog). Dashboard button: `Un-tmux`, confirm-gated (a second click)
  since it kills and relaunches. (PAGE_VERSION 12; confirm-gate state
  hardened at 13)
- Web dashboard (`crr web`), a stdlib-only HTTP server bound to loopback by
  default (meant to be exposed via `tailscale serve`), with sortable/
  groupable/filterable session cards, confidence-weighted duplicate
  detection, and versioned JSON contracts (`/api/sessions`, `/api/diagnostics`) plus a versioned page bundle (`PAGE_VERSION`) so the
  server can detect a stale cached client.
- `crr diagnose` — a plain-English "why did sessions die?" verdict
  (out-of-memory, kernel panic, unexpected shutdown, clean reboot, or
  "looks clean") built from platform-native evidence: journald on Linux,
  `log show`/`pmset` on macOS, WinEvent + WSL-OOM detection on
  Windows/WSL.
- Cross-platform adapters: macOS (boot identity, launchd user agents,
  Terminal.app/iTerm2 tab-spawn), Linux desktop terminal spawn
  (gnome-terminal, konsole, kitty, wezterm), and Windows/WSL (`wt.exe`
  spawn, Scheduled Task, WinEvent + OOM diagnostics).
- Autonomous watchdog + service units: `crr systemd --install` (Linux
  timer + dashboard service), `crr launchd --install` (macOS user agents).
- `crr gc` (archive retention) and a TOML config loader
  (`crr config --effective`) reporting each key's value and whether it's
  configured or defaulted.
- `crr doctor` — an install-health checklist.
- `crr status [--json]` and last-prompt extraction so dashboard cards show
  the most recent human prompt per session.
- Dashboard poll/version-check cadence (`dashboard_poll_seconds`,
  `version_check_seconds`) is now sourced from `crr.core.config` instead of
  being hardcoded in `page.html` (`PAGE_VERSION` 9 → 10).
- `crr reopen` gained a `restore` alias (`crr restore --pid N`), matching
  DESIGN's "reopen/restore" naming for the op.
- `crr reopen`/`restore` now rescues GHOST sessions too, not just CRASHED
  ones — the mobile Restore path a phone-only dashboard user otherwise
  lacked (Close on a ghost destroyed revival data). It close-flags the
  orphaned wrapper, kills claude's process group(s), archives the entry
  with a new reason (`ghost-restored`) before ever attempting a spawn, and
  revives it into detached tmux; a dashboard ghost card now shows a
  "Restore" button alongside Kick/Close (`PAGE_VERSION` 10 → 11).
- `crr systemd`, `crr launchd`, and `crr schtasks` gained `--uninstall`
  (mutually exclusive with `--install`) to reverse the watchdog/dashboard
  service installation.
- `crr.core.ports.DiagnosticsSource` — the de-facto `SOURCE_NAME`/
  `available`/`collect` contract already shared by the three diagnostics
  adapters (journald/macOS/Windows) is now a declared core port.
- `crr status` and the web dashboard's session provider re-verify guessed
  session ids at status-assembly time, not only on the watchdog's revive
  sweep, taking the mutation lock only when an upgrade is actually
  available to write (poll path stays lock-free otherwise).
- `CONFIG_DEFAULTS_VERSION` bumped to 2: dropped the consumer-less
  `watcher_backoff_count`, `watcher_cooldown_seconds`, and
  `reopen_grace_seconds` keys (no crr mechanism reads them).
- Restore-prompt UX (Phase 3): `crr rescued` lists prior-boot
  conversations the reviver already parked in live tmux, awaiting
  re-homing; `crr rescue-check` — a shim-facing (`[shim]`) hook called
  once per interactive shell start (the bash/zsh/fish shims all call it)
  — offers to re-home that same set into visible terminal tabs, once per
  boot. A typed empty line (Enter) defaults to yes; an unattended
  timeout always defaults to "not now" — it never auto-spawns tabs.
  Headless hosts (no tab spawner) degrade to a one-line notice instead
  of a prompt. New config key
  `rescue_prompt_timeout_seconds` (default 15).
- Docs site (`docs/site/`): a static, dependency-free HTML5 + CSS site —
  no JavaScript, no CDN/webfonts/analytics, dark-scheme aware via
  `prefers-color-scheme`, works from `file://` and GitHub Pages —
  covering the mission, how-it-works pipeline, the restore-prompt UX, the
  install flow, the user-facing `crr` command table, dashboard screenshot and
  button set, the security model, and the project's honest calibration
  line. Linked from the README; not yet published to GitHub Pages.
- `crr archive --list` — the human read path archive lineage lacked: one
  line per archived record (`reason`, `archived_at`, `sid8`, `cwd`),
  newest first, read-only.
- `/api/diagnostics` (contract v3) now carries `params` — the generating
  caps/lookback/timeout the selected source actually queried with, per
  source (journald/log+pmset/winevent+wsl-oom) — so a payload's evidence
  is regenerable/judgeable later instead of losing that lineage the
  moment it was collected. Both `crr diagnose` (human) and the dashboard's
  diagnostics panel now show the payload's `source`/boot-identity
  provenance up front, before the verdict.
- New config keys: `dashboard_port` (8377, replacing four repeated
  `--port 8377` argparse defaults), `web_restart_seconds` (2, the
  systemd dashboard service's `RestartSec`), `confirm_arm_seconds` (4),
  `notice_seconds` (3), `reload_delay_ms` (800), and
  `diag_error_display_cap` (20) — the dashboard's confirm-button arm
  window, notice-banner duration, stale-page reload delay, and
  diagnostics error display cap, previously hardcoded in `page.html`
  (`PAGE_VERSION` 13 → 14) — plus `model_tail_lines` (200), the
  transcript model-search tail window.
- `crr config set KEY VALUE` and `crr config unset KEY` — change a setting
  without editing `config.toml`, which crr never writes. Most keys go to a
  crr-owned `config_overrides.json` layered over `config.toml`; the five the
  dashboard already owns (`remote_control_autokick`, the three tunnel keys
  and `discover_exclude_dirs`) go to the dashboard's own stores. The value
  is validated (`False`/`off`/`1` parse as bools, `5.0` is refused for an
  int, a list key takes JSON) and each change prints how it takes effect
  (`live`, `restart-web`, ...) with the command to run. A key crr never
  reads from settings, or an unreadable store, is refused.
- `crr config --effective --json`: every setting with its value, default,
  origin (`override`, `configured` or `default`), type and how a change takes
  effect (config contract v1), plus `degraded` when `config.toml` was set
  aside as bad or a settings file could not be read, so an origin may be wrong.
- `crr service status [--json]`: which of crr's three units are installed,
  enabled and running, the backend (`systemd`, or `unsupported` with a reason:
  not Linux, no systemd user manager, or crr installed as Windows Scheduled
  Tasks), the URL the dashboard really answers on and whether its login is on
  (service contract v1).
- `crr service start` and `crr service stop`: start or stop crr's three units
  (watchdog timer, dashboard, keep-awake) now. Stop is a runtime stop only:
  it never disables a unit and never touches tmux, so running sessions keep
  running, and crr comes back at the next WSL restart, reboot, or `crr service start`.
  Stop refuses while the dashboard unit systemd has loaded predates
  `KillMode=process` (#140), or its KillMode can't be read, since stopping it
  would end the conversations the dashboard reopened; run `crr systemd
  --install` first.
- `crr qr --json`: the URL a phone can reach (or null), the setup hint when
  there is none, the loopback URL, whether the dashboard answers there, and
  `degraded` (qr contract v1), for the Windows tray's QR code.
- `crr logs [--service revive|web|awake] [--lines N] [--follow]`: the journal of
  one of crr's own services (the watchdog, the dashboard or keep-awake), read
  with `journalctl --user`. `--follow` hands over to journalctl, so killing crr
  stops it. Without `--lines`, the new `logs_default_lines` key (200) applies
  (config defaults v30). Linux with systemd only; elsewhere it exits 2.
- `crr doctor` on Linux and WSL has a `linger` line: whether `loginctl
  enable-linger` is set for your account. With it off, the dashboard and the
  watchdog stop at logout and do not start at boot until someone logs in,
  which doctor could previously only report after a reboot that did not come
  back. When `loginctl` cannot answer, the line reads `unkn`, not off.
- `crr service restart --service web|awake`: restart the dashboard or
  keep-awake now, so it picks up a changed setting. Running sessions are left
  alone. Restarting the dashboard refuses under the same rule as
  `crr service stop`: while the loaded unit predates `KillMode=process` (#140),
  or its KillMode can't be read, run `crr systemd --install` first. The
  Windows tray's Settings tab uses it for its "Restart to apply" buttons (#161).
- **The Windows tray app (`tray/`) gains Logs and Settings tabs** (#161).
  Logs shows the journal of the watchdog, the dashboard or keep-awake
  (`crr logs`), read again every few seconds while the tab is on screen, with
  Pause. Settings lists every key from `crr config --effective --json`,
  grouped, with where each value comes from; Save runs `crr config set`, Reset
  runs `crr config unset`, and a value crr refuses shows crr's own message
  under the field. A number outside the range crr publishes for its setting
  is caught in the tab first, with the range in the message. A change that needs it gets a button: Restart dashboard,
  Restart keep-awake, or Reinstall and restart. Settings a Windows installer
  bakes in, and ones crr never reads from settings, are shown read-only with
  the command to run. Neither tab ever boots a stopped WSL on its own: each
  log refresh and each settings load first checks, afresh, that the distro is
  running and no `crr holder` hold is in place.
- `crr doctor` has a `revival claude` line (#169): whether a revived session
  runs the same `claude` as the shell you ran doctor from. It resolves
  `claude` on the PATH a revival gets (the installed `crr-revive.service`'s
  `Environment=PATH`, or the launchd agent's on macOS, plus the captured
  interactive dirs) and on your shell's PATH, and compares the files they
  resolve to, so `~/.local/bin/claude` as a symlink to the same binary is not
  a difference. When they differ it names both and the fix
  (`crr systemd --install`, then `systemctl --user restart crr-web`). No
  `claude` on the revival PATH is a `WARN`; no readable unit PATH, or no
  `claude` on your shell's PATH to compare with, reads `unkn`. Neither binary
  is run. Nothing noticed this before: a host installed before #165, or one
  where Claude Code moved, kept reviving into the old binary.
- `crr doctor` has an `autokick coverage` line (#179): how many live
  sessions read Remote Control `unknown` right now, and why (`no state
  file`, `state file pid not matched`, `bridgeSessionId unreadable`).
  `unknown` is the one reading autokick never acts on, and doctor's only
  related line was `bridge drops observed`, a count of past drops that went
  on printing `[ok]` for a month while 5 of 7 live sessions were unreadable.
  The new line is a `WARN` when more than half the live sessions read
  unknown; fewer are reported under `[ok]`. It reads `unkn` when doctor
  cannot tell which sessions are live or `ps` answers nothing, and says so
  under `[ok]` when `remote_control_watch` is off. Live means what the
  watchdog means: this boot, process alive, with a terminal.
- launchd plists and Windows Scheduled Tasks now say which crr generated
  them (#46), in the words systemd units and the shims already carry:
  `generated by crr <version> (config-defaults vN)`. In a plist it is an XML
  comment on the first line inside the root `<dict>` (`head` shows it; the
  plist's keys are unchanged). For a Scheduled Task it is the task's
  Description, set by a second step after `crr schtasks --install` creates
  the task; if that step fails the install still succeeds and says so.
  `crr doctor` has a new `install stamp` line per kind of artifact (systemd
  units, launchd agents, Scheduled Tasks): `ok` when every installed one is
  this crr's, `unkn` when one was generated by another crr or carries no
  stamp, with the command that regenerates it. Expect `unkn` after an
  upgrade that changed the config defaults, until you reinstall. The plist
  comment is checked by `plutil` on macOS CI; neither the plist in a real
  launchd nor the Scheduled Task step has been run on a real machine yet.
- **See a tmux-held session and type into it from the dashboard service
  (backend; the page's Terminal and Chat views are built on it).** Three
  endpoints, all keyed by the card's pid and never on the sessions poll:
  - `GET /api/pane?pid=N` (pane contract v1): the text on the session's
    tmux pane plus `session_pane_scrollback_lines` (200) of scrollback,
    capped at `session_pane_max_chars` (20000) with `truncated`, and the
    pane's size. `state` is `ok`, `not-in-tmux`, `gone` or `unknown`.
  - `GET /api/chat?pid=N[&after=<cursor>|&before=<cursor>]` (chat contract
    v1): the conversation from the session's transcript, as `user` and
    `assistant` messages and one-line `tool` markers, at most
    `session_chat_page_messages` (50) per answer and
    `session_chat_message_max_chars` (8000) per message. `after` returns
    only what was written since; a cursor that no longer fits the file
    (rewritten, cut, another conversation) gets the newest page with
    `reset` instead of a wrong read. It works for sessions outside tmux
    too.
  - `POST /api/pane-input` with `{"pid": N, "text": "...", "key": "Enter"}`
    (either or both; optional `"sid"`): types the text literally, then
    presses the key. Keys are a fixed list: Enter, Escape, Tab, Shift-Tab,
    Up, Down, Left, Right, Backspace, Ctrl-C.
  - **Typing requires the dashboard login to be enabled and the request to
    be signed in.** An open dashboard ("Continue without login", or login
    disabled) can read and cannot type; the answer says so (`403`, and
    `input: "login-required"` on both reads).
  - The request never names a tmux session. crr types only into the
    session its own journal holds for that pid, only when that name is one
    crr created for a conversation and tmux confirms it is running, and
    not at all when tmux cannot be asked. Text goes to tmux on standard
    input, so words like `Enter` or `C-c` are typed as words; control
    characters other than newline and tab, and text over
    `session_input_max_chars` (10000), are refused. A message with line
    breaks is sent as one bracketed paste.
  - Each accepted input writes one line to the dashboard's service log
    with the time, pid, short session id and the text's length or the
    key's name, never the text.
  - `session_input = false` turns typing off; `session_view = false` turns
    all three endpoints off. Config defaults v37 adds those two and
    `session_input_max_chars`, `session_input_key_delay_seconds` (0.3),
    `session_pane_scrollback_lines`, `session_pane_max_chars`,
    `session_view_poll_seconds` (2, handed to the page),
    `session_chat_page_messages`, `session_chat_message_max_chars` and
    `session_chat_tool_summary_chars` (160); all apply on a dashboard
    restart.
  - Verified against real tmux 3.4 with a stand-in program that records
    the bytes it receives. Not verified against a real Claude Code session:
    how Claude Code's input box treats a paste followed by Enter after
    `session_input_key_delay_seconds`, and a multi-line paste, is untested.
- A keep-awake badge in the dashboard header: **awake: on**, **awake: off**
  or **awake: ?**, saying whether crr is holding the machine awake. Long-press
  it (or hover) for the sentence behind it: what is held and for how many
  sessions, why nothing is held (`power_block is off`, `on battery`, no
  keep-awake loop running), or why crr cannot tell (a stale or unreadable
  report, which is never shown as "off"). A hold that got only part of what
  was asked reads **awake: partial** and names what is missing. It reports
  what `crr power` reports, from the same state file, and reads the
  `power_*` settings fresh on every poll. `/api/sessions` carries it as
  `keep_awake` (`state`, `held`, `missing`, `reason`), which makes it
  sessions contract v21; `crr status --json` does not look, and says
  `unknown`.
- The dashboard's **Show** dropdown filters by each card state: **Live**,
  **Attached**, **Restored**, **Ghost** and **Crashed**, beside the
  **Not crashed** and **Phone: not connected** options it already had. Every
  option carries its count (`Crashed (3)`), counted inside a transcript
  search when one is scoping the list, so the five states add up to **All**.
  On a phone the Show / Sort / Group row now wraps instead of running off the
  right edge.
- Each card shows the Claude Code **version** its session is running, read
  from the `version` Claude Code writes in its own per-process state file
  (`~/.claude/sessions/<pid>.json`). It is shown only for a process crr has
  matched to the session, so a crashed card, or a leftover file from an
  earlier process, shows none; a value that is not a version string is not
  shown either. `/api/sessions` and `crr status --json` carry it on the card
  as `claude_version` (a string or null), which makes it sessions contract
  v22. Unlike the phone-link badge, it does not depend on
  `remote_control_watch`.
- **On WSL, crr hands the terminal tabs it opens to the Windows tray app
  while the app is running** (#161). A tab crr opens from its systemd service
  can fail or never appear, because starting a Windows program from there is
  unreliable; the tray app runs in the interactive Windows session, where it
  is not. crr writes the request to a queue in its state dir, the app takes it
  with the new `crr tray poll --json` (about every 2 seconds, which is also
  how crr knows the app is alive), opens the tab with `wt.exe`, and answers
  with `crr tray done --id ID --ok | --error TEXT | --unconfirmed TEXT`. With
  no app running, nothing changes: crr uses its own launchers (`wt`, `aumid`,
  `console`) as before. One tab never opens twice: a request the app has not
  taken within `tray_claim_timeout_seconds` (8) is withdrawn before crr opens
  the tab itself, and a withdrawn request can no longer be taken; once the app
  has taken one, crr waits up to `tray_result_timeout_seconds` (30) for the
  answer and, without one, reports that it could not confirm the tab instead
  of opening another. The app runs only `tmux attach`, `crr`, and the shells
  crr launches (fish, bash, zsh), only for the distro it polled, with Windows
  Terminal's `;` separator escaped in every argument, and refuses anything
  else with a reason crr records. `crr doctor` gains a `tray app` line, and
  its `tab spawn` line says when the tray app opened the last tab or why it
  did not. New settings: `tray_poll_interval_seconds` (2),
  `tray_heartbeat_fresh_polls` (5; 0 turns the handoff off),
  `tray_claim_timeout_seconds`, `tray_result_timeout_seconds`,
  `tray_wait_step_seconds`. The app's side has been unit-tested but not yet
  run on Windows; `tray/OPERATOR-VERIFY.md` section L is the checklist.
- **A new session can start with a first prompt.** `POST /api/new-session`
  accepts an optional `"prompt"` beside `"cwd"`, and `crr new DIR --prompt
  TEXT` does the same from a shell: the text becomes the last argument of
  the `claude` command line, so the session opens with that message. The
  page has no control for it yet.
  - From the dashboard it needs the dashboard login: the route accepts a
    prompt only on a request the enabled login accepted, and answers `403`
    otherwise. A start without a prompt works as before.
  - The text is passed as one argv element and never through a shell. It is
    refused when its first non-blank character is `-` (claude would read an
    option), when it is over `new_session_prompt_max_bytes` (8000) bytes of
    UTF-8, or when it holds a control character other than tab or new line.
  - crr does not journal, log or echo the prompt. It is visible in the
    host's process list while that `claude` runs.
  - Config defaults v38 adds `new_session_prompt_max_bytes` (range 1 to
    11264: tmux refuses a command over 16 KiB). It applies on a dashboard
    restart.
  - Verified with a real tmux and a stand-in `claude` (quotes, `$(...)`,
    `;`, new lines and 8000 bytes arrive as one unchanged argument). Not
    verified against the real Claude Code: that it treats a trailing
    argument as the first message is taken from its documented
    `claude "query"` form.
- **Create a folder from the New session endpoints.** `POST /api/mkdir`
  with `{"parent": "<absolute path>", "name": "<folder name>"}` makes one
  new directory inside a folder that exists, and answers `{contract, ok,
  message, path}` (folder result v1), where `path` is the folder it made.
  The page has no control for it yet.
  - Exactly one directory: missing parents are never created, and anything
    already at that path (a folder, a file, a symlink) is a refusal.
  - The name must be a single component: no `/`, no NUL, not `.` or `..`,
    at most 255 bytes, no control characters, no leading or trailing space,
    not starting with `-`.
  - The parent must be an enterable directory; one crr cannot confirm is
    refused. The mode comes from the service's umask.
  - Off with `new_session = false` (503), like `/api/new-session`.
- **A limit on sessions started from the dashboard.** A start is refused
  while `new_session_max_live` (8; `0` = no limit) sessions started by
  **+ New session** or `crr new` are still running, with a message that
  names the setting. Until now nothing bounded how many `claude` processes
  one dashboard visitor could start.
  - The journal entry of such a session now carries `origin:
    "new-session"`, which makes the journal schema v5. crr counts entries
    with that mark whose tmux session is live; sessions started in a
    terminal, adopted or revived never count. An unreadable tmux refuses
    the start.
  - Entries written by earlier versions stay valid as they are and read as
    `origin: null`. **Rolling back:** a crr older than this one does not
    read a v5 entry. It skips each one as unreadable (`crr status` and
    `crr doctor` name the files) until you upgrade again, as with every
    earlier journal version.
  - Config defaults v38 also adds `new_session_max_live`; it applies on a
    dashboard restart (`crr new` reads it each time).
- **Pinned folders for the New session picker (endpoints).** `POST
  /api/pins` with `{"op": "pin" | "unpin", "path"}` keeps an ordered list
  of folders in `pinned_folders.json` in the state directory (store
  version 1, written atomically), up to `new_session_pin_cap` (20, config
  defaults v38). The page's controls come separately.
  - `GET /api/dirs` is now contract v2. It adds `pinned` (each `{path,
    exists}`; a folder that has been deleted stays listed with `exists:
    false` so it can be unpinned, and `null` means crr could not tell),
    `pinned_degraded` (the pin file exists but cannot be read), `limits`
    (`prompt_max_bytes`, `max_live`, and `live`, which is `null` when tmux
    cannot say) and `prompt` (`available`, or `login-required` when a
    first prompt would be refused because the dashboard login is not on).
  - `pin` refuses a path that is not an existing folder; `unpin` works
    whether or not the folder still exists.
  - A pin file crr cannot read is reported and left untouched.
- **Clone a repository from the New session endpoints.** `POST
  /api/clone` with `{"parent", "url"}` and an optional `"name"` runs one
  `git clone` into a new folder inside `parent` and answers with the folder
  result (`path` is the new folder). The page's control comes separately.
  - **Needs the dashboard login.** Accepted only from a logged-in request
    with a passphrase set; with the login pending or switched off the
    answer is `403`. `new_session_clone = false` removes the endpoint
    (`503`) without touching the rest of New session.
  - **Addresses are allowlisted:** `https://host/path`,
    `ssh://[user@]host/path` and `user@host:path` only. `ext::`, `file://`,
    local paths, `http://`, `git://`, anything starting with `-`,
    credentials in the address, and any space, line break, NUL, `%` or
    non-ASCII character are refused before anything runs.
  - git runs as an argv list with `--` before the address, its protocol
    policy pinned to https and ssh by `-c protocol.*` and
    `GIT_ALLOW_PROTOCOL`, no submodules, no stdin, no terminal and no
    askpass program.
  - The destination is created first and must not exist. One clone at a
    time; stopped after `new_session_clone_timeout_seconds` (90); a clone
    that does not finish has its folder removed. On failure the reply
    carries at most `new_session_clone_error_chars` (300) cleaned
    characters of git's error output.
  - `GET /api/dirs` is contract v3: `clone` is `available`,
    `login-required`, `no-git` or `off`.
  - Config defaults v38 also adds these three keys.
- **Chat and Terminal on the dashboard page.** Every card has a **Chat**
  button (not on a card that is warning about two agents on one
  conversation). It opens the session full-screen on a phone and as a
  panel on a desktop, with two tabs:
  - **Chat**: the conversation as your messages, Claude's replies and
    one-line tool markers, newest at the bottom. It refreshes every
    `session_view_poll_seconds` (2), follows new messages only while you
    are at the bottom (otherwise a **New messages** button appears),
    **Load earlier** pages back to the start, and a message box sends the
    text followed by Enter (Ctrl+Enter from a keyboard). Code between
    ``` fences keeps its columns.
  - **Terminal**: the text on the session's tmux pane, scrolling both
    ways, with a line that types exactly what you write (no Enter) and a
    row of keys taken from what the server allows. A session with no
    conversation yet opens on this tab.
  - The message box and the keys appear only when typing is possible.
    Otherwise their place is taken by the reason: the dashboard login is
    not enabled (with a button to Settings), `session_input = false`, the
    session is not held in tmux, tmux could not be asked, or the session
    has ended. Every refusal of a send is shown with the server's message.
  - If a session's pane goes away the view looks for the same conversation
    under a new pid (a Reopen starts a new process) and follows it; if
    there is none it says the session ended and stops refreshing. The
    conversation of an ended or crashed session can still be read back.
  - The view refreshes only while it is open and the browser tab is
    showing. `session_view = false` removes the button.
  - Transcript and terminal text is shown as plain text only.
  - Driven in Chromium at 1100px and 390px against real tmux 3.4 with a
    stand-in program in place of `claude` and a made-up transcript. Not
    tried against a real Claude Code session or on a real phone: how the
    on-screen keyboard and the message box share the screen is untested.
- **`remote_control_unknown_warn_fraction`** (default `0.5`, config defaults
  v40): the share of live sessions reading Remote Control `unknown` above which
  `crr doctor`'s `autokick coverage` line warns (#179). It was a constant in
  the code; the value and the default behaviour are unchanged. Between `0`
  (warn as soon as one live session reads unknown) and `1` (never warn).
  `crr doctor` reads it on every run, so a change needs no restart. It
  changes the warning only, not what autokick restarts.
- **A golden baseline for the session cards** (#41; for people changing crr,
  nothing changes for users). A frozen, made-up journal plus the answer of
  every live probe is turned into `/api/sessions` payloads by the real code
  and compared with a pinned copy (`tests/test_golden_sessions.py`,
  `tests/golden/`). The versioned contracts catch a changed shape; this
  catches a changed value: moving `context_tight_fraction`, a model's context
  window, the login's "expiring" window or the rule behind a badge now fails a
  test that names the cards that changed. A deliberate change is recorded
  with `python tests/test_golden_sessions.py --regenerate` and a line in
  `GOLDEN_PINS` saying which input moved.
- An opt-in Claude Code `SessionEnd` hook, so a session the person ended at
  the prompt without typing `/exit` (Ctrl+D, a double Ctrl+C) can stay
  closed even in a tab crr doesn't track (#170). Until now only a typed
  `/exit` did (#167).
  - `crr hooks --install` adds one command hook to your
    `~/.claude/settings.json` (or `$CLAUDE_CONFIG_DIR/settings.json`);
    `crr hooks --uninstall` removes it; bare `crr hooks` shows the state and
    the exact entry and changes nothing. Nothing else in crr writes that
    file or installs the hook. `crr doctor` has a `SessionEnd hook` line.
  - The install prints the entry before writing, leaves every other key and
    hook as it was, keeps the original once as `settings.json.crr-backup`,
    keeps a symlink and the file's permissions, and refuses (writing
    nothing) a file that is not a JSON object, repeats a key, has `hooks`
    in a shape it does not know, is read-only, or changed meanwhile.
  - Claude Code then runs `crr hook session-end` when a session ends. Only
    the reason `prompt_input_exit` is recorded as a deliberate end
    (`session_ends/<sid>.json` in the state dir, store contract v1); the
    watchdog treats it exactly like an `/exit`. `clear`, `resume`, `logout`
    and `other` record nothing and still revive, and so does an end during
    crr's own Kick. The command always exits 0, and logs each end and each
    refusal to `session_end_hook.log`.
  - Built from Claude Code's hooks documentation and not yet run against
    a real Claude Code. The documentation does not say which keys report
    `prompt_input_exit` (its description is "User exited while prompt input
    was visible"), nor whether the hook runs when a window is closed or the
    process is killed. An end that reports `other`, or runs no hook, revives
    as before; the log shows which reason each end gave.
  - Config defaults v41 adds `session_end_keep_days` (30) and
    `session_end_log_max_bytes` (65536; 0 = no log). `crr gc` also drops
    recorded ends older than the first.
- **The New session picker's extras on the dashboard page** (page v91).
  The endpoints above now have their controls, all inside the picker:
  - **First prompt**: a multi-line box under the folder list, sent with
    Start. Shown only when the dashboard login is on; otherwise the reason
    takes its place with an **Open Settings** button, and Start still
    works without a prompt. The size is checked as you type in bytes, not
    characters (an accented letter is two, an emoji four), with a count
    near the limit, and an over-long prompt cannot be sent. A blank box
    sends no prompt.
  - **Session limit**: "N of M running" beside Start. At the limit Start
    is off and the line says why, with **Check again**. When tmux could
    not be asked, the line says the count is unknown; it does not show 0.
  - **New folder** and **Clone a repository**: two buttons under the
    list, each opening a one-line form that acts in the folder being
    shown. On success the picker opens the new folder; on a refusal the
    message is shown and what you typed stays. Enter in these fields
    submits that form and never starts a session.
  - A clone shows that it is running and cannot be sent twice. The picker
    can be closed meanwhile: the result is in the picker when it is
    opened again, and in the notice bar if it arrived while closed. If
    you browsed elsewhere while it ran, the picker stays where you are
    and offers **Open folder**. Clone is not shown when
    `new_session_clone = false`; without the dashboard login, or without
    `git` on the host, one line says why.
  - **Pinned folders**: a **Pin** / **Unpin** button for the folder being
    shown, and a row of pins above the list. A pinned folder that is gone
    is struck through and marked missing, with a cross to unpin it; one
    the host could not check is marked "not checked". If the pin store
    cannot be read, a line says so.
  - Every picker request reloads the page to the login screen when the
    session has expired. The picker scrolls as a whole on a short screen,
    with its title and the Start row kept in view.
  - Folder names, addresses and git's error text are shown as plain text
    only.
  - Driven in Chromium at 1100px and 390px against real tmux with a
    stand-in program in place of `claude` and a stand-in in place of
    `git`. Not tried against a real Claude Code, a real git host or a
    real phone.
- **Saved starts, and a start at a set time (host side).** A saved start
  is a folder and an optional first prompt kept under a name. This entry
  is the store, the endpoints and the command line; the dashboard's screen
  for it is separate work.
  - `crr starts list | save NAME [DIR] [--prompt TEXT] | delete START |
    run START | schedule START --at WHEN | unschedule START`, and
    `GET /api/saved-starts` and `POST /api/saved-starts`
    (`{"op": "save" | "delete" | "run" | "schedule" | "unschedule", ...}`,
    answered in the action-result shape). Both go through the same
    functions.
  - Running one is a New session start: the folder and prompt rules are
    applied when it is saved and again when it is run, it counts toward
    `new_session_max_live`, and it is journaled with the same `origin`. A
    saved start whose folder is gone is listed as such and refuses to run.
  - `schedule` gives a saved start **one** time. The watchdog starts it on
    its first pass after that time. It is not repeated: recurring
    schedules are not built.
  - At most once: the attempt is recorded and the time cleared before
    anything is started, so a crash in between is never a second start.
    The outcome is then shown as unknown.
  - Found more than `saved_start_late_grace_minutes` (60) late, it is
    marked missed with the reason and not run. Inside that time it waits
    on a missing or unanswering tmux, an expired Claude login, the session
    limit, an uncheckable folder and `new_session = false`.
  - From the dashboard, saving or running a start that has a prompt and
    scheduling any start need the dashboard login; a start with no prompt
    does not. Prompt text is returned only to a logged-in request.
  - Prompts are stored in `saved_starts.json` in the state directory, mode
    `0600`. At most `saved_starts_max` (20) saved starts; names up to
    `saved_start_name_max_chars` (80).
  - `crr doctor` gains one line, `scheduled starts`, shown only when one is
    pending, was missed, or was begun with no outcome recorded.
  - `new_session = false` turns all of it off.
  - Run against real tmux with a stand-in program in place of `claude`,
    with the watchdog pass called under a controlled clock. Not tried
    against a real Claude Code, under a real systemd or launchd timer, or
    across a real sleep.
- **"Needs you": crr knows when a session is waiting on you** (opt-in,
  backend; the dashboard page's badge comes separately).
  - `crr hooks --install` now also adds an entry on Claude Code's
    `Notification` hook (async, 30-second timeout, no matcher), beside the
    SessionEnd one. On a machine that already has the SessionEnd entry it
    adds only the missing one; `crr hooks --uninstall` removes both;
    `crr hooks` and `crr doctor` report each separately. Both entries are
    printed before one write, and a settings file crr cannot follow at
    either place is refused whole. crr never installs a `PermissionRequest`
    hook and never decides a permission.
  - `crr hook notification` (what the entry runs) records a wait in
    `attention/<session id>.json` for a permission prompt left unanswered, a
    question, or a finished turn with nothing typed since; every other
    notification is ignored. It prints nothing, always exits 0, and logs one
    line per notification to `notification_hook.log` (never the message).
  - Sessions contract v24: each card has `attention` (`null`, or `kind` =
    `permission` / `question` / `idle`, `message`, `since`), and the payload
    has `attention_hook_installed` (`true`, `false`, or `null` when the
    settings file could not be read). `crr status` marks a waiting session
    `[needs you: <kind>]`.
  - The mark clears when the transcript is written to more than
    `attention_clear_margin_seconds` (2) after the record, when the session
    stops running or is revived, or after `attention_max_age_hours` (24).
    The watchdog pass deletes stale records; `crr gc` does too.
  - **Phone notifications**: `crr notify set URL [--token-stdin]
    [--include-details] [--click-url URL]`, `crr notify status`, `crr notify
    test`, `crr notify off`. One POST per wait to an ntfy-compatible topic
    URL. Off until set. By default it carries one fixed line and nothing
    about the project; `--include-details` adds the folder name and Claude
    Code's message. https only (or a server on this machine), redirects not
    followed, one attempt, at most one per session and kind per
    `notify_min_interval_seconds` (60). The URL and token live in a private
    file in the state directory: not in `config.toml`, not reachable from
    the dashboard, never printed. `crr doctor` has a line for it.
  - **Answering a numbered prompt**: pane contract v2 adds `choices` and
    `choices_digest` to `GET /api/pane`, and `POST /api/pane-input` accepts
    `{"choice": {"send", "digest"}}` in place of text or a key. crr reads
    the terminal again and types the one digit only if the same prompt is
    still showing; otherwise "the prompt changed; look again". Same login
    and gates as any typing.
  - Config defaults v43 adds `attention_clear_margin_seconds` (2),
    `attention_max_age_hours` (24), `attention_hook_check_seconds` (30),
    `attention_log_max_bytes` (65536; 0 = no log), `notify_timeout_seconds`
    (5), `notify_min_interval_seconds` (60) and `notify_permission`,
    `notify_question`, `notify_idle` (all on).
  - Built from Claude Code's hooks documentation and not yet run against a
    real Claude Code: when the notification fires, whether answering always
    writes the transcript promptly, whether `async` is honoured, and that a
    digit alone selects an option are unconfirmed. Verified against real
    tmux with a stand-in program in place of `claude` and stand-in HTTP
    servers on 127.0.0.1; never sent to a real notification service.
- **What changed in a session's folder: `GET /api/changes?pid=N` and
  `crr changes PID [--json]`.** A read-only git view of the folder crr
  recorded for the session: the branch and commit, each changed file with
  its staged and unstaged status, and the unified diff of tracked files,
  staged and unstaged apart. Untracked files are listed by name only,
  binary files are named and not shown, and the list and the diffs are cut
  at `session_changes_max_files` (200) and `session_changes_max_diff_bytes`
  (256 KiB) with a flag that says so; the whole read is stopped after
  `session_changes_timeout_seconds` (10). The only input is the pid. A
  folder that is not a repository (`not-a-repo`), a host without git
  (`no-git`), a pid crr does not track or a folder that is gone (`gone`)
  and anything git refused (`unknown`, with git's reason) are separate
  states. New changes contract v1. `session_changes = false` turns the
  endpoint off. Backend and command only: the dashboard page has no button
  for it yet. Driven against git 2.43 on Linux with made-up repositories.
- **Send a file to a session: `POST /api/upload?pid=N&name=NAME`.** The
  request body (`Content-Type: application/octet-stream`) is written to
  `.crr-uploads/NAME` in the session's folder and the answer gives the
  full path; nothing is typed into the session, and it works for a session
  that is not in tmux. It needs the dashboard login, like typing. The name
  is reduced to a plain file name, an existing file is never overwritten
  (`photo.jpg`, then `photo-1.jpg`), the file is `0600`, and crr creates
  `.crr-uploads` as `0700` with a `.gitignore` of `*`. A file over
  `upload_max_bytes` (10 MiB) is refused from its `Content-Length` before
  the body is read. New upload-result contract v1. `session_upload = false`
  turns it off. Backend only: the dashboard page has no button for it yet.


### Changed

- `crr config set` and `crr config unset` now name crr's own guarded command
  for a change that needs a restart: `crr service restart --service web` (or
  `--service awake`) instead of `systemctl --user restart crr-web` (or
  `crr-awake`). The dashboard-port note from `crr service status` and `crr qr`
  says the same.
- **Any nonzero `claude` exit — including a SIGINT quit — now triggers the
  shim's resume offer.** Without the crr shim, a nonzero `claude` exit returns silently to the shell prompt; with it, the `claude()` wrapper prompts to resume. Only an explicit `n`/`no`
  declines; anything else — including no answer at all — a non-tty stdin skips the prompt entirely in all three shells, and bash/zsh additionally time out an unanswered prompt after 30 seconds via `read -t` (fish has no timed read) —
  resumes automatically, capped at 2 consecutive crash-resumes.
- `crr config --effective` now shows the values set with `crr config set`
  and from the dashboard (origin `override`), not only `config.toml` and the
  defaults.
- `crr doctor` reads `config_overrides.json` too, so its checks use the same
  settings the running services do. It reports how many settings override
  `config.toml`, or a warning when the file can't be read.
- **Settings are range-checked, not only type-checked (#183).** Every
  numeric setting now has a range (`BOUNDS` in `crr/core/config.py`, next to
  the defaults), and a value outside it is refused wherever a wrong type
  already was: `crr config set dashboard_port 0` exits 2 with
  `config 'dashboard_port' must be between 1 and 65535, got 0` and writes
  nothing; an out-of-range value in `config_overrides.json` is dropped on its
  own; and one in `config.toml` sets the whole file aside with a warning
  (`crr: ignoring bad config ...`), so every command and service keeps
  running on the defaults, and `crr doctor` and
  `crr config --effective --json` (`degraded`) say so. The ranges refuse what
  cannot work (a port of 0 or 99999, a negative or zero timeout, a cap of 0),
  not what is merely unusual, and 0 stays legal where it means something
  (`recall_per_session_cap`, `recall_scan_byte_budget`,
  `new_session_settle_seconds`, a grace or cooldown of 0, midnight for the
  active hours). **If your `config.toml` holds a value that is now out of
  range, crr ignores the whole file until you fix it; `crr doctor` names the
  key.** `crr config --effective --json` reports each numeric key's `range`
  (`min`, `max`, `zero_ok`; `null` for other keys), which makes it config
  contract v2.
- `crr hooks --install` writes two entries where it wrote one (see "Needs
  you" above). If you installed the SessionEnd hook earlier, run
  `crr hooks --install` again to get the Notification entry; nothing adds it
  for you. `crr hooks --uninstall` removes both.
- **Reading a session now needs the dashboard login.** `GET /api/pane` and
  `GET /api/chat` (and the new `GET /api/changes`) answer `403` with a JSON
  reason unless a passphrase is set and the request carries that login's
  cookie. Before this, a dashboard opened with "Continue without login"
  could read every session's terminal and conversation. **If you use the
  dashboard without a login, the Chat button's views stop loading until
  you set a passphrase in Settings**, or set the new
  `session_view_requires_login = false` to get the old behaviour back. The
  session list and the cards are unchanged.
- The dashboard's server no longer reads a request body on the say-so of
  its `Content-Length` alone: a body over `request_body_max_bytes` (1 MiB)
  is refused with `413` without being read, and a `Content-Length` that is
  not a number is a `400` (it used to end the request with an unhandled
  error). The dashboard's own requests are a few kilobytes.


### Fixed

- `/api/diagnostics` and `crr diagnose` answer in about one
  `interop_timeout_seconds`, not up to four (#176). The journald source ran
  its four `journalctl` queries one after another, each with its own 5s
  guard; on a 1 GB journal two of them hit it and the endpoint took 10s+.
  They now run side by side. This bounds the wait, not the work: the two
  `-g` scans (`host_events`, `system_starts`) still read the whole previous
  boot, so on a journal too large to scan in `interop_timeout_seconds` they
  are still cut off and listed in `degraded`. The end-to-end test no longer
  reads the host's journal at all (it failed on that 1 GB journal and passed
  in CI): it fakes `journalctl` at the adapter boundary and fails if the real
  command is run.
- `crr schtasks` prints its "no keep-awake task is installed by this path"
  note on the same stream as the line it qualifies (#80). When `--install` or
  `--uninstall` failed, "task creation FAILED" went to stderr and the note to
  stdout, so anyone reading stderr alone saw the failure without it. On a
  failure the note now goes to stderr; after a success and in the default
  listing it stays on stdout. The refusal when `schtasks.exe` is not found,
  which printed no note at all, now prints it on stderr too.
- `crr reachable-at-boot` no longer reads "unknown — could not read the boot
  timestamps" just because `powershell.exe` is not on PATH (#85). The WSL
  boot read named it bare, so a PATH without the Windows directories
  (`env -i`, some non-interactive contexts) could not run it. It still uses
  the one on PATH when there is one; otherwise it looks for
  `Windows/System32/WindowsPowerShell/v1.0/powershell.exe` under each drive
  mounted in `/mnt`. `crr holder`, which reads the same boot time, gains the
  same lookup. Found nowhere, the read is "unknown" as before. Checked with
  unit tests only, not on a Windows host.
- `crr deploy` decides whether restarting crr-web is safe from the unit
  systemd has loaded, as `crr service stop` does (#181). It read the unit
  file, which can say `KillMode=process` while the loaded unit is still the
  old one (a hand edit with no `daemon-reload`); the restart then ended every
  session a dashboard Reopen or Restore had started. It now restarts only
  when the loaded KillMode reads `process`. When the loaded KillMode cannot
  be read (no answer from the user manager, or no crr-web unit loaded) it no
  longer restarts either: the deploy still completes and exits 0, and it
  prints the same "NOT restarting crr-web.service" message `crr service
  stop` uses, which says to run `crr systemd --install` first. Before, a host
  with no unit file got a restart attempt that failed with "unit not found".
- `crr tunnel up` points the tunnel at the port the dashboard really answers
  on (#182). It used `dashboard_port` from settings, which only reaches the
  dashboard after `crr systemd --install` and a crr-web restart; in between,
  the tunnel served a port where nothing answered. It now resolves the port
  the way `crr service status` and `crr qr` do: the running crr-web's
  `--port`, then the installed unit's, then settings, with the same note on
  stderr when they disagree. `crr tunnel status` and the tunnel line of
  `crr reachable-at-boot` judge health against that port too. With no
  running or installed crr-web unit to read (macOS, or `crr web` started by
  hand), `crr tunnel up` still uses the settings value and says on stderr
  that it could not tell which port the dashboard is running on. The
  dashboard's own tunnel controls (Start, the status in Settings, the
  "Add a device" QR) use the port that dashboard process is serving on.
- `crr revive` no longer prints "auth expired — suppressing auto-kicks" on
  every watchdog pass when `remote_control_watch` is off (#93). With the
  watchdog off nothing is auto-kicked, so there was nothing to suppress. The
  step also no longer checks the login state in that case, which on a host
  without a credentials file meant a second `claude auth status` start on
  every pass. `crr revive`'s own "auth expired — skipping revival pass" line
  is unchanged.
- **A reauth nobody finishes is given up, so the next one can start
  (#94).** Starting a reauth from the dashboard and walking away left it
  "in progress" for as long as `crr web` ran: every later attempt answered
  "Reauth already in progress", and its `crr-reauth` tmux session stayed. A
  reauth with no activity (its start, or a submitted code) for
  `reauth_timeout_seconds` (600, config defaults v33; 0 turns it off) is now
  closed on the next dashboard poll, or when a new reauth is asked for, and
  `crr web` says so on stderr. A login that finished while no dashboard was
  polling still counts as a login. A new reauth also closes a `crr-reauth`
  session left by an earlier `crr web` that was restarted mid-reauth; that
  leftover made every later attempt fail with "is tmux installed?".
- **A reauth you left can be picked up again (#95).** While a sign-in
  started from the dashboard is waiting for its code, the header badge reads
  "Reauth in progress…". It did nothing when pressed, so reloading the page,
  pressing Cancel, or opening the dashboard on another device left no way
  back to the link and the code box. The badge now carries a **Continue**
  button, and pressing it (or the badge) reopens that step. It starts
  nothing new: it only shows what the host is still waiting for (page v85).
- **Disable login works in the tray app (#186).** The dashboard asked for
  the passphrase with `window.prompt()`, which Electron does not implement:
  it returns nothing and shows no dialog, so in the tray app's Sessions tab
  the button silently did nothing. The passphrase is now asked for in a
  dialog that is part of the page, in a masked field, and a wrong
  passphrase is reported in that dialog. Escape, Cancel or a click outside
  closes it and leaves Settings open. The page no longer calls `prompt()`,
  `confirm()` or `alert()` anywhere (page v84).
- Tray app follow-ups parked from its first release (#188):
  - Every `wsl.exe` call now sets `WSL_UTF8=1`. A `wsl.exe` warning (UTF-16LE)
    ahead of crr's own error (UTF-8) on one stream used to garble crr's part,
    so an older crr or a moved launcher could go unrecognised.
  - The status line counted a crashed session twice (`1 crashed · 1 need
    attention`). It now reads `1 crashed`, and adds `· N running elsewhere or
    in conflict` only for sessions that are not crashed.
  - A hold that lands while the tray is looking up crr's path now stops that
    poll's `crr service status` call as well.
  - The crr path lookup was shared across a distro switch, so the new distro
    could briefly be given the old one's path.
  - Restoring the window from the taskbar, or clicking a tab, now clears a
    missed resume, as the other actions already did.
  - A distro choice the app refused no longer stays shown in the picker.
- Revived sessions find the tools on your shell's PATH again (#205). Since
  #189 a revival ran with only the PATH baked into the watchdog unit (crr's
  dir, the dirs of tmux, ps and claude, the system dirs). On 2026-12-04 a
  revived session could not find `gh` in `/snap/bin`, and the revived PATH
  also lacked `~/.bun/bin`, `/usr/local/cuda/bin`, `~/.deno/bin`,
  `~/.npm-global/bin`, the Android SDK and `~/tools/flutter/bin` dirs,
  `~/.opencode/bin` and `~/.lmstudio/bin`. The shim's `claude` wrapper
  calls `crr claude-launch` or `crr claude-resume` from your fully started
  shell, and crr now records that shell's PATH there, in
  `interactive_path.json` in the state dir (store v1: absolute dirs only,
  last writer wins). The write is best effort: a failure never changes the
  launch. A revival now runs with the unit's PATH first, unchanged, then each
  recorded dir it lacks. The Linux `claude` the unit resolved therefore still
  comes first, and nothing appended, a Windows npm `claude` included, can
  shadow it. With nothing recorded yet, a record crr cannot read, or no
  installed unit, revivals run as before. Recording starts with the next
  `claude` you launch from a shell.
- Un-tmux of a fish session opened Windows Terminal with `error 2147942402
  (0x80070002) when launching " claude --resume <sid>"` (#203). Since #178,
  fish sessions resume with `status job-control full; claude --resume <sid>`,
  and Windows Terminal splits its command line at every `;`, even inside a
  quoted argument, so it tried to run the second half as a program. Both
  tiers that go through Windows Terminal (wt.exe and the AUMID launch) now
  escape `;` as `\;` in every argument; the console tier, which never reaches
  Windows Terminal, is unchanged. Verified on a real host through the AUMID
  tier: a `touch a; touch b` tab created both files.
- `crr tunnel status` and `crr qr` no longer call the tailnet dashboard live
  when `tailscale serve` holds only another app's handler (#199). On
  2026-12-01 serve held just an unrelated `:3080` handler, crr's
  `443 → 127.0.0.1:8377` handler was gone and the tailnet URL refused
  connections, yet `crr tunnel status` said "up — tailscale serve is live" and
  `crr qr --json` handed out the URL beside `"dashboard_reachable": true`.
  Health is now "up" only when a `:443` handler at `/` proxies to this
  dashboard's port on loopback (`http://127.0.0.1:N`, `localhost`, `[::1]`,
  or a bare port). Otherwise it is "down" and names what serve holds instead,
  e.g. "tailscale serve holds :3080 only; nothing serves the dashboard on
  :443 — run crr tunnel up". `crr qr` advertises the tailnet URL under the
  same test, so with no matching handler it prints the setup hint and
  `"url": null`. `dashboard_reachable` still means the loopback dashboard
  answers; the qr contract shape is unchanged.
- Untrack, Un-tmux and Reopen now say why no terminal tab can be opened
  (#195). They used to refuse with only "no terminal tab spawner available
  on this host". On WSL the message now names the cause: the WSLInterop
  handler is not registered, the C: drive (/mnt/c) is unreadable
  (Input/output error), or neither wt.exe nor powershell.exe was found. The
  live case was `crr-web`, a systemd service whose mount namespace held a
  dead DrvFs mount of C: while your terminal shells saw a healthy one. Other
  hosts get a short reason too (no graphical session, no supported terminal
  app). `wt.exe` is also no longer required: when `powershell.exe` is
  reachable, crr opens the tab through it (Windows Terminal by AUMID, else a
  plain console window).
- Opening your first shell after a reboot no longer restarts the sessions
  the watchdog already revived (#189). `crr rescue-check` reopened each one
  the way the dashboard's Reopen does, and since #117 that kills a running
  session's tmux and starts a new one. It now only opens a tab on the
  session that is running. That holds even when a slow `ps` makes a healthy
  session look like a ghost, which the dashboard would kill and archive to
  rescue. The dashboard's Reopen still restarts, so a toggled flag still
  takes effect.
- Sessions crr starts outside the watchdog run the same Claude Code as the
  watchdog's revivals (#189). A tmux session takes the PATH of whatever
  starts it. `crr rescue-check` runs at login before fish has put
  `~/.local/bin` on PATH, so its revivals ran a Windows npm `claude` that
  exits at once, and every restored tab closed. crr now starts every tmux
  session under the PATH the installed watchdog unit (or launchd agent) runs
  with. With neither installed, nothing changes.
- A healthy revival that sits idle no longer keeps its strikes forever (#190).
  Strikes cleared only on conversation progress or a human attaching, so
  unrelated incidents across days added up to the give-up cap and archived
  sessions that had been fine for hours. A revival that has stayed up
  `host_death_stable_seconds` (default 600, now covering both counters) clears
  its strikes; one that dies inside the window keeps them, so a real crash
  loop still gives up.
- Revived sessions are tracked again after a reboot (#171). Journal entries
  for dead shells from earlier boots were never cleaned up, and a pane
  revived soon after a boot takes a low pid one of them still claimed. crr
  refused to overwrite the slot, so the session stayed keyed to a dead pid:
  its card read crashed, Reopen only attached, and Kick and Close refused.
  A shell with no conversation from an earlier boot no longer blocks the
  slot, and `crr gc` now prunes them.
- An `/exit` ends a conversation even in a tab crr doesn't track (#167). The
  watchdog used to revive such a conversation once that tab closed. It now
  reads Claude Code's own command history, and archives a conversation as
  `exited` (archive contract v3) when its last `/exit` comes after both its
  last turn and the last time it was opened. `crr revive` names those
  sessions, and post-reauth recovery skips them. Adopting, reopening or
  resuming it afterwards brings it back. Ctrl+D leaves no history row, so
  it isn't covered.
- Revived sessions run the same Claude Code as your shell (#165). The
  service PATH was built one binary at a time, so tmux's `/usr/bin` landed
  ahead of `~/.local/bin`, and an old npm install in `/usr/bin` won over the
  auto-updated one. The dirs now keep your PATH's order, and crr's own dir no
  longer shadows a binary either. To pick this up, re-run `crr systemd
  --install` (or `crr launchd --install`), which now says which `claude`
  revivals will run, then `systemctl --user restart crr-web` so the
  dashboard's Reopen uses the new PATH too. Sessions already running keep
  their version until they're relaunched.
- A session the watchdog is leaving alone no longer looks broken (#159). Its
  card now reads "running elsewhere" and asks for a confirm on Reopen, which
  would start a second copy (sessions contract v19, PAGE_VERSION 80). `crr
  status` shows the same. Take over now works on those sessions, from the card
  or `crr adopt --takeover` (#158). It used to refuse any journaled session,
  and a journaled session has no Discoverable row, so nothing could stop the
  other copy from crr. It now refuses only what crr itself runs, decided by
  the classifier and live tmux sessions, and the card only offers it then.
- The watchdog no longer starts a second copy of a conversation that is
  already running outside crr (#153). Adopting a transcript still open in an
  untracked tab left a crashed entry, and the next sweep revived it into
  tmux: the new copy took Remote Control from the tab, and both wrote to one
  transcript. A sweep now leaves such a session alone, with no strike and no
  verdict from either cap, and revives it once the other copy stops. `crr
  revive` names the sessions it left alone. Post-reauth recovery skips them
  too. "Running" now covers every way claude's command line names a
  conversation (`--resume`, `-r`, `--session-id`), which also widens the
  dashboard's `running` tag and Take over; a plain `claude` still can't be
  seen. A human's `crr reopen` is not gated, and the adopt note and dashboard
  copy now say so (PAGE_VERSION 79).
- An adopted session no longer drops out of tracking when you Un-tmux it.
  Adoption wrote a placeholder `bash` into the journal, and Un-tmux reopened
  the session in that shell, where a fish or zsh user has no shim to
  re-register it. Adoption now records your real login shell (#152). A
  session adopted before this fix keeps `bash` until it is adopted again.
- A host crash loop no longer archives healthy sessions as a terminal
  `gave-up` (#147). On 2026-10-09 a WSL distro restarted every ~2 minutes
  after an OOM. Every restart counted as a host death for every session,
  and at `host_death_max_revivals` all nine were archived under the strike
  cap's terminal verdict, so a clean reboot revived none of them. The
  host-death cap now archives under its own reason, `host-crash-loop`
  (archive contract v2; v1 records stay valid). The automatic reviver still
  never revives these into the loop, but they are restorable with
  host-death and strike counts reset: `crr reopen --sid ID` restores one and
  reopens it now, `crr reopen --host-crash-loop` restores all of them, and
  the dashboard's new "Host crash loop" view has a Restore button per
  session (PAGE_VERSION 78). Sessions archived as `gave-up` before this fix
  are not migrated.
- `crr diagnose` no longer reports "the previous boot looks clean" after an
  OOM kill (#148). The journald query matched the bare substring `reboot`
  (`ua-reboot-cmds.service`, `@reboot` cron) and capped its results before
  classifying, so benign lines crowded the real kernel OOM out. Events are
  now classified first, de-duplicated (WSL2 replays the kernel log into the
  journal on every distro restart), ordered most-severe-first and only then
  capped. The OOM verdict names the victim, pid and RSS and how often the
  kill was logged, and repeated systemd starts within one kernel boot (WSL2
  distro restarts) are reported instead of reading as one clean boot. New
  config `diagnose_scan_cap` (defaults v29).
- A conversation ended with `/exit` no longer comes back
  (#144). The clean exit only cleared the exiting shell's own journal entry,
  so any other crashed copy of the same conversation was still revived.
  A clean exit now retires every non-running copy and closes a revivable
  archive record; the post-reauth reopen also gets its missing clean-exit
  hook. Regenerate the shell shim (`crr shim fish` etc.) to pick up
  `claude-exit --clean`.
- `crr reachable-at-boot --install` works on WSL hosts with the common
  `RemoteSigned` execution policy (#142). The elevated script was staged on
  the `\\wsl.localhost` share and run without `-ExecutionPolicy`, so Windows
  refused it as an unsigned network script, and the error vanished with the
  UAC window. It's now staged in the Windows `%TEMP%`, run with a
  process-scoped `-ExecutionPolicy Bypass`, and any failure is logged and
  printed by crr.
- Restarting the dashboard no longer kills sessions restored from it (#140).
  A dashboard Reopen/Restore starts the tmux server inside `crr-web.service`,
  whose default `KillMode=control-group` took those sessions down on every
  restart — including every `crr deploy`. The unit now uses
  `KillMode=process` (like `crr-revive`), and `crr deploy` refuses to restart
  an installed web unit that predates it. Run `crr systemd --install` to
  rewrite the units.
- A `sudo reboot` inside WSL (a distro-only restart) no longer loses sessions
  for good (#138). The `crr-wsl-boot` holder task now repeats its trigger
  (`boot_holder_rearm_minutes`, default 1) so it re-arms without a Windows
  reboot; a revival whose host died under it no longer costs a strike
  (journal v4 `revived_boot`); and the Linux boot identity now includes
  PID 1's start time, so a distro restart reads as a new boot instead of
  recycling pids under the old one. Re-run `crr reachable-at-boot --install`
  to pick up the new task trigger.
  Follow-ups in the same fix: host-death revivals are capped
  (`host_death_max_revivals`, default 10; the count clears once a revival
  stays up `host_death_stable_seconds`, default 600), rescue markers carry
  over the identity change instead of re-firing, and `crr holder
  pause|stop|resume` makes an intentional WSL shutdown stick despite the
  re-arming holder.
- **Expired-login detection was blind on any host that keeps no credentials
  file.** The dashboard reauth feature read exactly one source,
  `~/.claude/.credentials.json`, and treated an unreadable one as
  `auth_state: "unknown"` — which `renderAuthBadge` drew *identically to
  `"valid"`*: no badge, no Reauth button. That file is not universal:
  Claude Code keeps its tokens in the login Keychain on macOS, under
  `$CLAUDE_CONFIG_DIR` when that is set, and nowhere local behind an
  enterprise gateway. On those hosts an expired login showed a clean
  header and offered no way to fix it — the exact situation the feature
  exists for, since a user at the machine can just run `claude auth
  login` and only a remote one needs the dashboard. The same blind spot
  silently disabled both watchdog guards: `crr revive` kept reviving
  sessions under a dead token (one give-up strike per sweep) and
  `_kick_dropped_bridges`' guard 0 never fired, burning its capped
  attempts restarting sessions that could not authenticate.

  Three changes: `_credentials_path` honors `$CLAUDE_CONFIG_DIR`; a second
  source (`AuthStatusSource` port over `claude auth status --json`, new
  adapter `crr.adapters.claude_auth`) answers when the file cannot; and
  `crr.core.auth.resolve_auth_state` owns the precedence — the file wins
  while it reads healthy (it alone carries timestamps, so it alone can
  warn ahead of an expiry), the probe gets a veto over an `expired` file
  (a stale leftover on a host that has since moved its tokens reads as
  expired forever, which would pin a false badge and suppress the
  watchdog for good), and a residual "neither source spoke" stays
  `"unknown"` rather than becoming a claim. The probe runs only on those
  two paths, so a healthy file costs no subprocess. `auth_source`
  (sessions payload v18) carries which source spoke, because a
  probe-derived verdict has no expiry timestamp behind it and must not be
  rendered as though it did.

  The dashboard no longer folds `unknown` into `valid`: it gets a muted
  badge of its own — honest about not knowing, never "Login expired" —
  carrying the same Reauth button, so the escape hatch exists even when
  detection cannot name the problem. (PAGE_VERSION 71; sessions contract
  v18; config defaults v26 adds `claude_auth_probe_timeout_seconds`.)

- The distro name and `wt.exe` path were frozen into `crr-web.service` at
  install time (a service inherits neither `WSL_DISTRO_NAME` nor the Windows
  directories on `PATH`), so renaming the distro or moving the Windows user
  profile broke tab spawning until someone re-ran `crr systemd --install`.
  Both are now resolved at call time: `host.distro_name()` parses
  `wslpath -w /` (a Linux-side binary — no interop needed, and it reports the
  *current* registered name), and `tab_spawn_windows.wt_path()` falls back to
  a `/mnt/*/Users/*/…/WindowsApps/wt.exe` search when `PATH` comes up empty.
  The baked values remain as fallbacks, so a host without `wslpath` behaves
  exactly as before.

- Tab spawning borrowed `interop_timeout_seconds` (5s) — a budget shared with
  `ps`/tmux probes, where short is correct. A cold Windows Terminal launch can
  exceed it and still open the tab, so crr reported a false `NO TAB` while a
  tab appeared anyway. Tab spawning now has its own
  `tab_spawn_timeout_seconds` (default 30), which costs nothing when the
  terminal is warm. A timeout is also no longer reported as a failure: it
  raises `ports.TabSpawnTimeout` and is worded *no tab confirmed within Ns —
  the terminal may still be starting*, because "the command did not finish in
  time" is not "no tab appeared". Automatic retry was considered and rejected
  — a tab spawn is not idempotent, so retrying a slow-but-successful spawn
  opens a second tab.

- The dashboard showed nothing at all while an action was in flight, so a
  slow reopen looked ignored. Actions now raise a sticky *working…* notice for
  the whole round trip, and a degraded result carries a manual **Retry**
  control — manual because only the user can see whether a tab actually
  appeared.

- tmux sessions were named `crr-<first 8 chars of the session id>`, and crr
  uses that name as the identity of a parked conversation — so two
  conversations sharing those 8 characters collided, and Reopen silently
  attached the user to the *wrong* conversation while reporting success.
  `sid8` is a display abbreviation (payload contract, dashboard cards); using
  it as a key was the defect, not its width. Sessions are now named by the
  **full** session id, which removes the collision by construction rather
  than lowering its odds. `resolved_session_name()` prefers the name already
  recorded in `entry["tmux_session"]`, so conversations already parked under
  a legacy `crr-<sid8>` keep answering to it — without that, `reviver._decide`
  and `ops.reopen` would both read the unmatched name as "not running" and
  spawn a second `claude --resume` on a conversation that already has one.
  tmux resolves `-t` by prefix, so `tmux attach -t crr-79e5` still works.

- Reopen delivered a session but not always the tab, and reported that as
  plain success. The tab is part of what Reopen means, so a revival with no
  tab on a tab-capable host is now a distinct **degraded** outcome: `OpResult`
  carries `degraded`, `/api/action` returns it (still HTTP 200 — the session
  is alive), the dashboard shows an amber `NO TAB — …` notice instead of a
  green one, and `crr reopen` prints a warning to stderr while keeping exit 0
  so scripted callers do not start treating a live session as a failure.
  Hosts that have no tabs at all (headless, SSH, a systemd timer) are not
  flagged — `_tab_spawner` now reports `(spawner, tabs_expected)` so core can
  tell "never possible here" from "should have happened and didn't".

- The dashboard resolved its tab spawner once, at service startup. On WSL
  that decision depends on the `WSLInterop` binfmt handler, which can be
  absent at boot and repaired minutes later — so a long-lived `crr web` that
  started while interop was down opened no tab for the rest of its life, with
  no way to tell from the UI. The spawner is now resolved per action.

- Reopen on WSL reported only `(tab spawn failed: [Errno 8] Exec format
  error: 'wt.exe')` when the `WSLInterop` binfmt handler was missing — a
  systemd remount of `/proc/sys/fs/binfmt_misc` replaces the filesystem
  instance WSL registered into at boot, leaving `wt.exe` on `PATH` but
  unexecutable (live incident, 2026-08-09). Two fixes: the Windows Terminal
  spawner now reports itself unavailable unless an interop handler is
  actually registered (`shutil.which` cannot detect this — DrvFs marks every
  file executable), so reopen degrades to the honest `attach with: tmux
  attach -t …`; and the tab-spawn failure path now carries that same manual
  fallback instead of a bare errno. The revival itself was durable and the
  session attachable throughout; only the convenience tab was lost.

- The dashboard service re-read `page.html` from disk on every request, so a
  branch checkout under a running service could serve a template whose
  placeholders the loaded code cannot substitute — one raw `@PLACEHOLDER@` is
  a JS syntax error and the page renders nothing (live incident, 2026-08-01).
  The template is now snapshotted once at service startup; a restart is the
  deliberate deploy step.

- The watchdog's revive sweep no longer resurrects a `dismiss`ed session:
  the terminal-reasons skip set now includes `dismissed` alongside
  `gave-up`/`detmuxed` (the two `superseded-*` reasons stay revivable).
- `crr systemd|launchd|schtasks --install` now propagates installer
  command failures instead of unconditionally printing success and
  exiting 0; `schtasks --install` also refuses to run when
  `schtasks.exe` isn't on PATH rather than silently no-op'ing.
- `crr kick`/`crr close` now target only the shell's claude-prefixed
  child process groups (ancestry + argv0-basename match), so an
  unrelated background job (e.g. `make &`) is no longer swept into a
  remote Kick/Close signal; the relaunch/close flag is now cleared only
  when zero group kills land, so a partial kill no longer masks a
  still-live claude behind a false "handled" flag.
- `crr detmux` (and its dashboard button) are now classifier-gated to
  CRASHED sessions like every other destructive op — a live/ghost card
  can carry a stale `tmux_session` field, and previously the op had no
  gate at all. (PAGE_VERSION 9)
- `crr systemd` now bakes `wt.exe`/`wsl.exe`'s resolved dirs into the
  service PATH on WSL: neither lives in `SERVICE_BINARIES` + system dirs,
  so the deployed `crr-web.service` couldn't resolve them and the
  dashboard's tab spawner reported "no terminal tab spawner is available
  on this host" for both De-tmux and Reopen even though an interactive
  shell (which inherits the Windows-appended PATH) resolved both fine.
  `resolve_service_path` takes an `extra_binaries` param for this so
  `SERVICE_BINARIES` — and non-WSL Linux's PATH/warnings — stay
  unchanged. The same service-doesn't-inherit-the-shell gap also applied
  to `WSL_DISTRO_NAME` (read at request time to target `wsl.exe
  --distribution <name>`), so it's now baked into the unit the same way
  `XDG_STATE_HOME` already was — a multi-distro host would otherwise
  silently open the tab in the default distro instead of this one. The
  "not found on PATH" warning also no longer claims wt.exe/wsl.exe going
  missing will make "revived sessions fail on exec" — that's true only
  for the original `SERVICE_BINARIES`; a missing tab-spawn extra gets its
  own, accurate warning. Reopen's tab-open fallback also no longer
  returns a silent `""` when no spawner is available: it now names the
  reason and gives the `tmux attach -t <name>` command, so a revival that
  landed but couldn't open a visible tab doesn't look like it did
  nothing.
- `crr systemd --install` no longer fails the whole install when only
  `loginctl enable-linger` exits nonzero (live evidence, WSL2: this
  reliably fails with a benign dbus quirk while the timer/web services
  come up fine, since the user manager starts with the session anyway) —
  the exit-code-honesty fix above was over-claiming failure in the other
  direction. `daemon-reload`/`enable --now` failures still hard-fail the
  install (exit 1, no success line); a linger-only failure now exits 0,
  prints the success line, and warns on stderr instead. The split lives
  in the adapter (`systemd.critical_enable_commands()` +
  `systemd.linger_command()`); `systemd.enable_commands()` is unchanged
  for `crr systemd` print mode.
- `crr rescue-check`'s once-per-boot prompt was check-then-act
  (`already_prompted`/`mark_prompted`): two interactive shells starting
  together (e.g. a terminal app restoring several tabs) could both pass
  the exists() check before either wrote the marker, so both could
  prompt and both detmux the same rescued sessions. Closed via an atomic
  marker claim (`rescue.claim_prompt`, an `os.open(O_CREAT|O_EXCL)`
  claim taken before either visible outcome) so at most one shell ever
  prompts even when several start at once.
- `RealTmux.list_sessions()` collapsed a query failure (timeout, OSError,
  an unrecognized nonzero exit) into the same empty set as "genuinely no
  sessions" — a transient tmux failure could accumulate a revive strike,
  or refuse an op with the wrong reason, against a session that might
  still be alive. It now returns `None` for an unknown state (distinct
  from a confident empty set when tmux itself reports no server); the
  reviver skips its entire pass on `None` rather than acting on a guess,
  `crr reopen`/`detmux`/`untmux` refuse with "cannot determine tmux state
  — is tmux responding?", and `crr rescued`/`rescue-check` degrade to
  silent/empty rather than ever prompting on an unconfirmed state.
- `crr doctor` printed only 3 of its 6 declared contract versions
  (omitting archive/config-defaults/page); `crr config --effective`
  never printed which `CONFIG_DEFAULTS_VERSION` generation it was
  reporting. Both now print the full, honest set.
- `crr status` (human) collapsed a `guessed` duplicate into the same
  `[dup]` tag as a certain (verified/injected) one, and never showed
  `sid_source` at all outside a duplicate group — the dashboard already
  renders this distinction; the CLI now does too (`[dup? guessed]` vs
  `[dup]`, and a ` sid:guessed`/` sid:verified` suffix whenever the sid
  isn't the certain `injected` norm).
- `crr revive`/`crr gc` reported gave-up/removed sessions as bare counts;
  they now name the pids/sid8s, matching the naming discipline every
  sibling problem-loop already uses.
- A session revived from the archive that could not be given a journal entry
  no longer revives forever (#101). That happens when tmux cannot report the
  new pane's pid and the session's old pid belongs to another shell, which
  after a reboot is the shell that reused it. The revival's strike was only
  ever written to the journal entry, so with no entry it was lost, and the
  watchdog started the session again on every pass without reaching the
  `zombie_strikes` cap. The strike, or a cleared one, is now written to the
  archive record instead. A session like this that is alive but not yet
  counted as healthy also gets its journal entry, so it shows on the
  dashboard and in `crr rescued` rather than waiting out the stability
  window unseen.
- crr reads whole command lines from `ps` (#179). Its process snapshot ran
  `ps -o args=` without the wide-output flag, so `ps` could cut each line at
  the screen width it assumed: 80 characters on Linux when `COLUMNS=80` is in
  the environment, even into a pipe. A `claude` started by a long absolute
  path then lost its basename and was not recognised, so its session read
  Remote Control `unknown` and could not be kicked; and a `--resume <sid>`
  past the cut was lost, so the watchdog no longer saw that the conversation
  was already running. The snapshot now passes `-ww`. Today's launches use
  the bare `claude`, so the first case was latent.
- The watchdog now sees a running conversation whose id is not on the command
  line (#160): a plain `claude`, a `--continue`, and one switched with an
  in-session `/resume`. It used to look only at `ps`, so it could start a
  second copy of any of those. It now also reads Claude Code's own state files
  (`~/.claude/sessions/<pid>.json`), and counts a file only while its pid is
  still the process that wrote it: a file left by a crash, or one whose pid
  has since gone to another program, holds nothing, and a pid crr cannot
  identify is treated as not running, so the session revives as before. On
  Linux the check compares the start time Claude Code records with the live
  one; elsewhere it checks that the pid is a claude. Post-reauth recovery,
  `crr status`, the card's "running elsewhere" badge and the Discoverable
  list's `running` tag all use the same answer. Take over still finds a
  process by its command line only, so a card for one of these conversations
  says "running elsewhere" without offering Take over, and Take over on a
  Discoverable row says to exit it in its own terminal.
- An archived session whose claude is still alive is no longer revived into a
  second copy, however that claude was started (#103). The watchdog asks the
  running processes (see #160 above) instead of storing claude's pid in the
  journal, so nothing in the journal changes and older entries behave the
  same. A claude that is gone, or one crr cannot identify, still revives.
- The Scheduled Task watchdog (WSL without systemd) revives sessions with a
  chosen PATH (#191). The task runs `wsl.exe -e crr revive` from a fresh
  `wsl.exe` PATH, where `claude` can be the Windows npm shim that exits at
  once, the failure #189 fixed for the systemd and launchd watchdogs.
  `crr schtasks --install` now resolves the PATH in your shell and records it
  in `revive_task_path.json` in the state dir, and every revival uses it.
  `crr schtasks` and `crr doctor` (a new `revival PATH` line, for all three
  watchdogs) show the PATH and the `claude` it finds. Run
  `crr schtasks --install` again to get this; until then an existing task
  works as before and `crr doctor` warns. Not yet checked on real Windows.
- Take over says what it is doing and what happens next (#164). The button
  reads "Taking over…" with a notice while crr waits for the other copy to
  stop (up to `close_grace_seconds`), and stays disabled when the dashboard
  refreshes the card meanwhile, so a second tap cannot send a second request.
  When the other copy has already exited, a session crr already tracks is no
  longer told to "adopt without --takeover", which could not work: it is told
  the watchdog revives it, or to Reopen it. And for a session sitting at the
  `zombie_strikes` limit, both the success and the refusal now say the next
  sweep archives it as `gave-up` instead of reviving it, and to Reopen it to
  keep it.
- The reauth dialog is told when its sign-in times out (#94). When
  `reauth_timeout_seconds` closed an abandoned sign-in, a dialog still open on
  it kept showing the link and the code box, and Submit answered "No reauth in
  progress". The dialog now says the sign-in timed out and offers **Start
  again**; a code sent to a closed sign-in is told the same. It does the same
  when the sign-in is gone because the dashboard was restarted. A new sign-in
  also starts with an empty code box and a working Submit button, which a code
  sent earlier used to leave disabled. `/api/sessions` carries the new
  `auth_reauth_state` (`none`, `active`, `timed_out`), which makes it sessions
  contract v20.
- `crr diagnose` and the dashboard's "Why did sessions die?" read the end of
  the previous boot instead of all of it (#176). The host-event and restart
  scans (`journalctl -g`) read the whole previous boot whenever they found
  fewer matches than their cap, which on a 1 GB journal took 27s against the
  5s `interop_timeout_seconds`, so both were cut off and the verdict had
  neither. They now read the last `diagnose_window_minutes` (new, default 60,
  defaults v34) before that boot's last entry; `0` scans the whole boot as
  before. The restart count is worded to match ("started 3 times in the last
  60 minutes of this one kernel boot"), and the window is recorded in the
  payload's `params` as `window_minutes`. A scan that is still too slow inside
  its window is cut off and listed in `degraded`, as before.
- A journal scan that finds nothing is reported as empty, not as a failed
  source. `journalctl -g` exits 1 when no entry matches, and crr read that as
  an error: a previous boot with no shutdown, out-of-memory or watchdog line
  at all (a power loss, for one) listed `host_events` under `degraded`
  instead of showing none.
- A stored file's version must be the integer itself. Four readers compared
  the version with a bare `!=`, and in Python `True == 1` and `1.0 == 1`: the
  WSL holder's hold flag (`holder-hold.json`) was accepted with `"v": true`
  or `"v": 1.0`, where the tray app reading the same file refuses `true`;
  `tray_queue.json` and `tray_heartbeat.json` were accepted with `"v": 1.0`;
  and the keep-awake state file with `"v": 2.0`. All four now go through one
  check, `contracts.exact_version`, and such a file reads as it does for any
  other version this build does not know (no hold, no tray app, keep-awake
  unknown). The generated holder launcher (`wsl-holder.ps1`) had the same gap
  (`$true -eq 1` is True in PowerShell) and now holds only on an integer `1`;
  that takes effect when the boot task is next installed. Nothing crr writes
  was ever affected: it has always written the integer.
- Sessions from before a reboot that nothing can revive are no longer silent
  (#100). After a reboot a new shell can register on a reused pid, which moves
  the conversation that pid held into the archive (`superseded-on-register`).
  The revive pass at shell start brings it back, but only with tmux. With tmux
  not installed it stayed in the archive: on no dashboard card, not in
  `crr status`, visible only in `crr archive --list` and the Discoverable
  panel. Now, while that is the case:
  - every interactive shell start prints one line, for example
    `crr: 2 conversation(s) from before the last reboot are waiting and cannot
    be revived: tmux is not installed — 'crr archive --list' lists them`. It is
    printed at each shell start, not once per boot, and costs one read of the
    archive (the journal, `ps` and tmux are not touched on that path);
  - `crr doctor` has a `sessions awaiting revival` line: `[WARN]` with the
    count when tmux is missing, `[ok]` when none wait or tmux is there to
    revive them, and `[unkn]` when the boot identity or an archive file could
    not be read.

  Counted: archive records the reviver would still revive (any reason that is
  not a final one such as `closed`, `dismissed` or `gave-up`) from an earlier
  boot. Installing tmux is the fix; the next shell start then revives them.
- The Terminal view's input hint was cut off on a phone ("Type into the
  terminal (no E"). It now reads "Type here (no Enter)", which fits at
  390px.

### Security

- The web dashboard binds to loopback only by default; remote access is
  opt-in via `tailscale serve`, not a bind-address change in `crr` itself.
- Host allowlist (exact match against loopback / own hostname / config
  extras, plus a `.ts.net` tailnet suffix) as a DNS-rebinding defense; no
  CORS headers are ever emitted and POST bodies are Content-Type-gated as
  CSRF defenses. The dashboard has no authentication of its own beyond
  this network-level model, inherited from the prior `ccresume` tool.
- Zero runtime dependencies: the web server is stdlib-only and the shell
  shims are dependency-free, by design (`pyproject.toml`
  `dependencies = []`) — a supply-chain guarantee, not an incidental state.
- Session ids are pinned to the UUID shape claude always issues them in
  (`contracts.valid_session_id`), enforced at the journal/session-card
  contract, `ArchiveStore.path_for`, `derive_resume_sid`, and
  `claude-launch`'s explicit `--session-id`. Closes a path-traversal
  (`ArchiveStore.path_for` building `f"{session_id}.json"` from an
  unvalidated sid) and a transcript-glob-injection hole reachable via a
  user-typed `claude -r '<sid>'`.
- **A folder name can no longer run a command through tmux.** crr starts
  every tmux session with `tmux new-session -s <name> -c <folder> -- <argv>`,
  as an argv list. Two of tmux's own parsing rules still gave a folder name
  meaning (both measured on tmux 3.4):
  - tmux expands *formats* in `-c` and `-s`, and `#(command)` in a format
    runs the command in a shell. Starting or reviving a session in a folder
    named `#(touch PWNED)` created `PWNED` and then started the session in
    the wrong directory. Such a folder can arrive inside a cloned
    repository. crr now doubles every `#` in both values (`##` is tmux's
    literal `#`).
  - tmux ends a command at any word that ends in `;`, even after `--`, and
    runs the following words as a new tmux command. A folder named `odd;`
    made the start fail with "unknown command", and a final `;` was dropped
    from any other word. crr now writes that `;` as `\;`, tmux's escape
    for a literal one, in every word it passes.

  Both fixes are in the one place crr builds that command
  (`crr/adapters/tmux.py`), so New session, the watchdog's revivals, Reopen
  and the dashboard reauth pane are all covered. Tests run a real tmux
  against hostile folder names and assert the session starts in that folder
  and nothing else happens.
- **Opening the what-changed view cannot run a repository's configured
  programs.** git lets a repository's own configuration name programs to
  run during `status` and `diff`. crr runs git for this view with each of
  those switched off, and a test per vector plants a command in a made-up
  repository, requires plain git to run it, and requires crr's git not to:
  `core.fsmonitor`, `diff.external`, a diff driver's `command` and
  `textconv`, clean / smudge / process filters (including a `required`
  one and one from an included config file), `core.pager`, the
  `post-index-change` hook and `core.hooksPath`, a submodule's own
  configuration, a partial clone's remote fetched on demand (`ext::`
  transport and `uploadpack`), `core.worktree` pointing outside the folder,
  and `GIT_*` variables inherited from the dashboard's environment. See
  SECURITY.md for what stops each and what it costs (filters are off, so
  Git LFS files can read as modified; submodule changes are not listed).
- **An upload's name cannot leave `.crr-uploads`.** The name is cleaned to
  one plain component (after Unicode normalisation, so look-alike dots and
  slashes count), and the file is then created exclusively, relative to an
  open handle on the directory, without following a symlink at the
  directory or at the name. `.crr-uploads` being a symlink or a file
  refuses the upload.
