# Decisions made while the product owner was away

Each entry is a question I would have asked, the options, and what I
picked. Newest entries are at the bottom. Nothing here is final: every one
can be reversed, and the entry says what reversing it would take.

Work described here is on branch `claude/crr-expired-login-mobile-r23of2`.

---

## D1. Where does the work land?

- **Question:** One branch, or one branch and pull request per issue?
- **Options:** (a) everything on `claude/crr-expired-login-mobile-r23of2`
  as separate commits, no pull request; (b) a branch and pull request per
  issue; (c) one pull request for the lot.
- **Picked:** (a). This session may only push to that branch, and was told
  not to open a pull request without being asked. Each issue gets its own
  commit with the issue number in the subject, so the work can still be
  reviewed, reverted or cherry-picked issue by issue.
- **To reverse:** ask for a pull request, or for the commits to be split
  onto branches.
- **Update, after the owner replied** ("You may interact with GitHub as you
  need ... make as many [branches] as you need"): still one integration
  branch with one commit per issue, but now with **one draft pull request**
  from it to `main`. Reason: the pull request runs CI on every push,
  including the macOS runner this session has no other way to reach. One
  pull request, not one per issue, because parallel per-issue pull requests
  would all conflict on the same two lines (`PAGE_VERSION` and
  `CONFIG_DEFAULTS_VERSION`). I will not merge it; that stays with the
  owner.

## D2. Closing and commenting on GitHub issues

- **Question:** May issues be closed or commented on as they are fixed?
- **Options:** (a) close and comment; (b) leave every issue untouched and
  list here which ones look done.
- **Picked:** (b). Closing an issue is visible to others and was not asked
  for. Commit subjects carry the issue number without a closing keyword,
  so merging does not close anything by itself. See "Issues that look done"
  at the end of this file.
- **To reverse:** say so and I will close the listed issues with a comment
  pointing at the commit.
- **Update, after the owner replied** (GitHub interaction allowed): the
  pull request body carries `Closes #N` for each issue it fixes, so merging
  it closes them. An issue that turns out to be fixed on `main` already is
  closed now, with one comment naming the test that proves it. New issues
  are filed only where the repo's own rules need one: a feature with no
  issue, and each debt the pull request leaves behind.

## D3. Typing into a session from the dashboard

- **Question:** Should sending input to a session from the dashboard need
  the dashboard login to be switched on?
- **Options:** (a) yes, input is refused unless the login is enabled;
  (b) no, the tailnet is enough, as for every other action; (c) a separate
  config switch, default off.
- **Picked:** (a), plus a config switch to turn the feature off entirely.
  Every existing action manages a session; this one drives Claude on the
  host, so a second factor beyond "is on the tailnet" is warranted. The
  login is currently optional.
- **To reverse:** one config default.
- **Confirmed by the owner:** "To chat you should definitely have password
  login enabled."

## D4. Order of work, and what is left out

- **Question:** In what order, and is anything out of scope?
- **Picked order:** (1) small code leftovers and bug-fix issues, in
  parallel; (2) the tray app's Logs and Settings tabs, in parallel with
  (1) because it lives in `tray/`; (3) issues that change the journal,
  the shims or the dashboard page, one page-owner at a time; (4) new
  features: interactive pane and chat, a first prompt, create folder or
  clone, a session limit, pinned folders.
- **Left out, with the reason:**
  - #44 publishing (tags, PyPI, Homebrew, AUR): gated on the owner by
    choice.
  - #43 real macOS and Windows hardware runs, and running the tray app on
    Windows: no such hardware here. Tray code is typechecked and
    unit-tested only.
  - #47 project-board auto-add: a GitHub web-UI setting.
  - #82 Windows-native support: the issue itself says WSL is the supported
    path.
- **To reverse:** reorder or add; nothing here blocks anything else.

## D5. How parallel work is kept from colliding

- **Question:** None for the owner; recorded because it shapes the history.
- **Picked:** each parallel agent works in its own git worktree and its
  branch is merged into the working branch afterwards. Only one agent at a
  time may change `crr/core/page.html` and the config defaults version,
  because each is a single line that two branches cannot both bump.

## D6. Settings are now range-checked (#183): what happens to a bad value

- **Question:** When `config.toml` holds a value outside its allowed
  range, drop that one key or ignore the whole file?
- **Options:** (a) drop the one key; (b) set the whole file aside, which
  is what a wrong-typed value already does.
- **Picked:** (b), for consistency with the existing wrong-type handling.
  `crr config set` refuses a bad value with exit 2 and writes nothing.
- **Watch out on upgrade:** if your `config.toml` holds a value that is
  now out of range, the whole file is ignored and crr runs on defaults
  until you fix it. `crr doctor` reports this. The zeros that are now
  refused and that you might have set: `zombie_strikes`,
  `host_death_max_revivals`, `bridge_kick_max_attempts`,
  `host_death_stable_seconds`, `diagnose_lookback_boots`,
  `wsl_repair_run_timeout_seconds`, `rescue_prompt_timeout_seconds`.
- **Also picked:** ceilings are real limits only (a 32-bit millisecond
  timer for seconds, a TCP port range, and so on), never "more than I'd
  advise". `crr config --effective --json` went to contract v2 and now
  carries each key's range, for the tray's Settings tab.
- **To reverse:** change (b) to (a) in `crr/core/config.py`; loosen any
  single bound in the `BOUNDS` table there.

## D7. Three functions only tests called

- **Question:** Wire in, delete, or keep?
- **Picked:**
  - `linger_enabled`: wired into `crr doctor` as a `linger` line on
    Linux and WSL. The plan that wrote it meant it to confirm linger, and
    doctor only showed the consequence after a failed reboot. Doctor now
    runs `loginctl`.
  - `KickHistoryStore.last_attempt`: deleted. Nothing in production read
    it.
  - `_discoverable_rows`, and `discovery.untracked` which only it called:
    deleted, as their own commit so it can be reverted alone. Both were
    superseded when the Discoverable panel was paginated.
- **To reverse:** revert the commit in question.

## D8. #101: a revived archive record that cannot take a journal slot

- **Question:** The main path of #101 was already fixed. A leftover was
  found: when the revived pane's pid is unknown and the old pid belongs to
  another shell, nothing was written, the strike was lost, and the
  watchdog revived the session on every pass without ever giving up
  (reproduced: 8 spawns with a strike cap of 3). Fix it now?
- **Picked:** yes. The strike is written to the archive record, and a
  record whose session is alive in tmux is journaled so it gets a card.
- **To reverse:** revert that commit.

## D9. `crr tunnel up` and `crr deploy` (#182, #181)

- **Question (tunnel):** When the real dashboard port cannot be
  determined, refuse or fall back to the configured port?
- **Picked:** fall back and say so on stderr. Refusing would break every
  host with no systemd unit (macOS, or `crr web` started by hand). The
  dashboard's own tunnel controls had the same bug and now use the port
  that dashboard process is serving on.
- **Question (deploy):** With no crr-web unit loaded, still attempt the
  restart or refuse like `crr service stop`?
- **Picked:** refuse. The issue asks for fail-closed. This reverses one
  previously pinned test. On macOS the message still points at
  `crr systemd --install`, which is no more helpful there than before.
- **To reverse:** each is one branch in `crr/cli.py`.

## D10. `powershell.exe` lookup (#85)

- **Question:** Try the well-known absolute path first, or PATH first?
- **Picked:** PATH first, then the absolute path under the Windows mount.
  No change for hosts that work today. Only the boot-facts read
  (`reachable-at-boot`, `crr holder`) uses the new lookup; other callers
  still name `powershell.exe` bare.
- **Not verified:** on a real WSL host with a stripped PATH.

## D11. Dashboard fixes (#186, #95, #94, #93)

- **Disable login (#186): modal or inline form?** The issue says inline;
  picked a modal stacked above Settings, matching the page's other
  dialogs. Errors show inside the dialog. The page now calls no
  `prompt()`, `confirm()` or `alert()` anywhere.
- **Reauth badge (#95):** picked a visible Continue button on the badge,
  because a phone has no hover, and the whole badge is pressable.
- **Reauth timeout (#94):** new setting `reauth_timeout_seconds`, default
  600, 0 turns it off. It counts from the last activity, so a submitted
  code restarts the clock.
- **Scope extension on #94:** a new reauth first kills any leftover
  `crr-reauth` tmux session. The issue assumed a dashboard restart clears
  it. It does not, and Reauth then failed with "is tmux installed?" until
  someone killed the session by hand.
- **Guard 0 (#93):** the check is skipped when `remote_control_watch` is
  off, which also saves one `claude auth status` per watchdog pass.
- **Not verified:** inside the real Electron tray app, or with a real
  `claude auth login`.

## D12. Chat and typing into a session: the design

- **Question:** How should "chat in the app like Qwen Code Remote" work,
  given crr does not carry Claude Code's traffic the way Qwen's gateway
  does?
- **Options:** (a) mirror the tmux pane and type into it; (b) render the
  conversation from the transcript file and send messages by typing into
  the pane; (c) run a second, headless `claude` per message; (d) both (a)
  and (b) as two views of one session.
- **Picked:** (d). The terminal view is what answers a folder-trust or
  permission prompt; the chat view is what reads well on a phone. (c) was
  rejected: it would be a second process on the same conversation, the
  very thing crr exists to prevent.
- **Gates on typing, all enforced on the server:** the dashboard login
  must be enabled (your instruction; a pending or dismissed first-visit
  gate does not count), the `session_input` setting must be on, the
  target must be a session crr itself holds in tmux, and keys come from a
  fixed list (Enter, Escape, Tab, Shift-Tab, arrows, Backspace, Ctrl-C).
  Text is sent literally, never interpreted as key names, and every input
  writes one log line without the text.
- **Viewing** a pane or chat follows the dashboard's normal access, with
  a `session_view` setting to turn it off. Reason: the dashboard already
  shows last prompts and transcript search without a login.
- **Limit:** only sessions held in tmux can be driven. A session running
  in a visible terminal tab cannot, and the dashboard says so.
- **To reverse:** `session_input = false` and `session_view = false`.

## D13. Picker extras: what needs the login

- **Question:** Which of the new picker actions should need the dashboard
  login, as typing does?
- **Picked:** cloning a repository needs it (it fetches from the network
  and writes files). Creating an empty folder, pinning a folder, and a
  first prompt do not need more than starting a session already does.
- **Clone restrictions:** only `https://`, `ssh://` and `user@host:path`
  URLs; git's `ext` and `file` transports are switched off; no
  submodules; a timeout; credential prompts fail fast. `new_session_clone
  = false` turns it off.
- **Session limit:** a `new_session_max_live` setting caps how many
  sessions started from the dashboard can be live at once (Qwen Code
  Remote caps at 3; the default here will be higher and is recorded when
  the work lands).

## D14. Tray app: Logs and Settings tabs (#161 step 3, #188)

- **`crr service restart` did not exist.** Options: add it to crr, or have
  the tray call `systemctl` itself. Picked: added to crr
  (`crr service restart --service web|awake`, with the same KillMode
  guard as `stop`). The tray must not re-implement crr.
- **Should a restart button start a service you stopped?** Picked: no. It
  skips and says so, because starting it would undo your Stop.
  "Reinstall and restart" does start crr, as Repair does.
- **Status line wording:** now `· N running elsewhere or in conflict`,
  replacing `· N need attention`. Easy to change if you prefer other
  words.
- **Logs tab:** re-reads the last 200 lines every 3 seconds, not a live
  follow.
- **Read-only rows:** settings baked in by the Windows installer, and the
  `wsl_repair_*` keys (which need `crr wsl-repair --install`, not a
  restart), show crr's own note and no button.
- **#188 boxes not done, on purpose:** the duplicated-logic refactor (not
  contained), dashboard-load backoff, browser-open rate limit, tooltip
  length, synchronous `persistBounds`, the app version `0.0.0` (a release
  decision), and one flaky test that did not reproduce.
- **#188 box that needs you:** the holder file's `v: true`. crr's Python
  accepts a boolean where a version number belongs; the tray rejects it.
  My recommendation is that the tray is right and the Python side should
  reject it too. Left as is for now.
- **Found at merge and fixed:** the tray was written against the range
  format its plan assumed (`[min, max]`); crr serves
  `{min, max, zero_ok}`. The tray now reads the real format, and is tested
  against a copy of crr's actual output. It still accepts the older
  contract, so an older crr keeps a working Settings tab.
- **Strict or lenient on a bad payload?** If crr reports a value outside
  its own range, the tray treats the whole payload as a mismatch and says
  to update crr, because crr's own validator does the same. Say if you
  would rather it still show the rows.
- **Not verified, and cannot be here:** anything in real Electron or on
  Windows. `tray/OPERATOR-VERIFY.md` has checks 37-57 for the new tabs.

## D15. Two new `crr doctor` lines (#169, #179)

- **`revival claude` (#169): judge the loaded unit or the unit file?**
  Picked the file, because a revival reads `Environment=PATH` back from
  the file on every spawn, so the file is what acts. Covers systemd and
  launchd. A symlink to the same binary is not a mismatch.
- **No `claude` on the revival PATH:** a warning, since the revived
  session is known to exit at once. **No `claude` in your own shell:**
  unknown, and the reinstall command is withheld, because reinstalling
  from that shell would bake in a PATH with no claude.
- **`autokick coverage` (#179): what is "most"?** Picked more than half of
  the live sessions reading Remote Control `unknown`. It is a named
  constant (`reachability.BLIND_WARN_FRACTION`), not yet a setting. One
  live session reading unknown also warns.
- **With `remote_control_watch` off** the line reads `[ok]` with words and
  reads nothing. You may prefer it to read unknown.
- **The `ps` truncation in #179 was only partly as described.** Here, `ps`
  under a pipe is cut at 80 columns only when `COLUMNS=80` is set. Fixed
  with `-ww` either way. The same cut could lose a `--resume <sid>` past
  column 80, which the issue did not mention.
- **Not verified:** a real systemd host, macOS `ps`, or a real Claude
  Code's state files.

## D16. Is claude really running? (#160, #103)

- **Question (#103):** Store claude's process id in the journal, as the
  issue proposes?
- **Options:** (a) the shim passes it; (b) Python back-fills it; (c) ask
  live instead of storing anything.
- **Picked:** (c). All three shims run claude in the foreground, where the
  shell does not expose its pid. More to the point, a dead pid cannot tell
  a clean exit from a crash, so "confirmed dead" could never skip a
  revival anyway. Only "alive" is useful, and #160 answers that live. The
  journal format is unchanged. I would close #103 as resolved by #160.
- **#160:** the watchdog now also reads Claude Code's own per-process
  state files, so a plain `claude`, a `--continue`, or an in-session
  `/resume` is seen and not started twice. A state file counts only when
  its process is confirmed to be the one that wrote it (process start
  time on Linux; command name elsewhere). Anything unconfirmed still
  revives, as before.
- **Question:** May Take over kill a process found only through a state
  file?
- **Picked:** no. Take over still finds its target by command line only,
  because it is a kill path that could not be checked against a real
  Claude Code. The card no longer offers Take over for such a session,
  and the refusal says to exit it in its own terminal. You may want this
  extended once it has been tried on a real host.
- **Not verified:** against a real Claude Code, or on macOS (where the
  start-time check is not available and the command check is used).

## D17. Watchdog PATH and version stamps (#191, #46)

- **Where the Scheduled Task's PATH lives (#191):** options were the
  task's command line or a file in the state dir. Picked the file
  (`revive_task_path.json`). The task command line has a short length
  limit and a PATH entry with a space would have to survive two layers of
  quoting. The task itself is unchanged, so an older install keeps
  working and `crr doctor` tells you to reinstall.
- **Plist stamp (#46):** an XML comment, not a key, so launchd never sees
  it. **Task stamp:** written to the task's Description in a separate
  step after the create commands, so the Windows-verified create commands
  stay untouched. If stamping fails the install still succeeds and says
  so.
- **`crr doctor` gains `revival PATH` and `install stamp` lines.** A stamp
  from another crr version reads unknown, not a warning. Expect
  `[unkn] install stamp` after any config-defaults bump until you
  reinstall; say if you would rather it stay quiet.
- **Test isolation:** the shared test setup now stubs the task PATH store,
  because several existing `crr schtasks` tests would otherwise have
  written to a developer's real state dir.
- **Not verified, and cannot be here:** on Windows or macOS. The manual
  checks are `tray/OPERATOR-VERIFY.md` section K (checks 58-62) and a new
  step in `docs/TESTING-macos.md`.
- **Left undone:** the dashboard run by a Scheduled Task still finds
  `claude` for its login check on wsl.exe's own PATH.

## D18. Chat and terminal backend: what was built (follows D12)

The server side is in: `GET /api/pane`, `POST /api/pane-input`,
`GET /api/chat`. The dashboard screens for them are built next.

- **The login gate, as built:** typing needs two things, checked
  separately. The request must have passed the login's cookie check, and
  the server re-reads the login store at the moment of typing. A dashboard
  with the login undecided, dismissed, disabled or corrupt can never type.
  I read this code myself before pushing.
- **Reading a pane or chat is not login-gated.** Picked to match the rest
  of the dashboard, which already shows prompts and transcript search
  without a login. The consequence: on a dashboard with no login, anyone
  who can reach it can read terminal text and conversations. SECURITY.md
  says so. `session_view = false` turns reading off, and typing with it.
  **If you want reading to need the login too, say so; it is a small
  change.**
- **How text is typed:** it goes to tmux through a one-use paste buffer on
  standard input, never on a command line, so words like `Enter` or `C-c`
  in a message are typed as text. A multi-line message is sent as one
  paste, so a newline inside it does not submit early.
- **Guard against a recycled process id:** the page sends the session id
  it believes it is typing into; the server refuses on a mismatch and
  never uses that id as a target.
- **Chat for sessions not in tmux:** the conversation is readable; only
  the composer is disabled, with the reason shown.
- **Verified:** against real tmux with a stand-in program recording the
  bytes it received. Hostile text (`$(id)`, `;`, quotes, a leading dash,
  the words `Enter` and `C-c`) arrived byte for byte, and other tmux
  sessions with similar names received nothing.
- **Not verified:** against a real Claude Code. Two things depend on it:
  the short pause between the text and Enter, and how Claude Code's input
  box takes a paste.

## D19. Remaining dashboard items (#164, #94 follow-up, #176, #42, badge, filters)

- **State filters: chips or the existing dropdown?** Picked the existing
  Show dropdown, with a count on every option. A new chip row would have
  been a second filter control beside the first. Say if you want chips.
- **Claude Code version on a card:** shown only when the version comes
  from a process confirmed to be that card's own. No version is shown
  when unknown, so a crashed card never claims one.
- **Keep-awake badge:** four readings: on, partial, off and unknown.
  Unknown is never shown as off.
- **Reauth timeout (#94 follow-up):** the sign-in dialog now says it
  timed out and offers Start again, on every device that has it open.
- **#176 (slow journal scans):** new setting `diagnose_window_minutes`,
  default 60. The crash diagnosis reads only the last hour before the
  previous boot ended, as the issue suggests. 0 reads the whole boot as
  before. Known limit: a single restart inside that hour on a long boot
  still reads "clean".
- **#42 (a bare polling interval):** made a named constant in the code,
  not a setting. A setting would have meant threading it through ten call
  sites for no benefit to you.
- **Unrequested fixes that came with this:** a journal search with no
  matches is now reported as empty rather than degraded, and the
  Show/Sort/Group row wraps at phone width (it overflowed slightly).
- **Config versions 35 and 36 are unused.** I had set numbers aside for
  parallel work that turned out to need none. Harmless.
- **Verified:** in a real browser at desktop and phone widths against a
  scratch dashboard, and #176 against a real `journalctl` on a private
  journal. **Not verified:** a large real journal, or a host that has a
  previous boot.

## D20. Tray app opens terminal tabs for crr (#161 step 4)

While the Windows tray app is running, crr hands it the request to open a
terminal tab instead of launching Windows Terminal itself.

- **Nothing here has run on Windows.** It was written and tested on Linux
  against fakes. `tray/OPERATOR-VERIFY.md` section L (checks 63-76) is the
  list to run; it says so at its top. Until then treat the handoff as
  unproven. `tray_heartbeat_fresh_polls = 0` turns it off.
- **Its own lock, not the shared one.** I had asked for the request queue
  to sit under crr's main lock. The worker found that every caller that
  opens a tab already holds that lock while it waits, so the two sides
  would deadlock. It used a separate lock. I agree with the change.
- **Opening one tab, never two.** A request the app does not take in time
  is withdrawn before crr opens the tab itself. Both orders of that race
  are tested, including 200 threaded rounds on the real file queue.
- **A third answer, "could not tell".** When the app cannot tell whether
  the tab opened, it says so, and crr does not open a second one.
- **What the app will run:** only a short list of program names, only for
  the distro it is polling, with Windows Terminal's `;` separator escaped
  in every argument. Anything else is refused with a recorded reason.
  Arguments containing a double quote are refused outright, because the
  worker was not sure how Windows Terminal re-quotes them.
- **Never wakes WSL:** the app checks before each poll, each launch and
  each report.
- **New settings (config v39):** `tray_poll_interval_seconds` (2),
  `tray_heartbeat_fresh_polls` (5), and three timeouts.

## D21. New session picker: first prompt, new folder, limit, pins, clone (follows D13)

The server side is in. The picker's controls for these are built next.

- **A bug found and fixed on the way, which predates this work.** tmux
  reads two things in a folder name as instructions even when crr passes
  it safely: `#(command)` runs a command, and a name ending in `;` splits
  the tmux command. Starting or reviving a session in a folder named
  `#(touch PWNED)` ran that command (measured on tmux 3.4). Such a folder
  could arrive inside a repository you cloned. Fixed in the one place crr
  builds that tmux command, so New session, watchdog revivals, Reopen and
  the reauth pane are all covered. **This affected the watchdog on `main`
  too, so it is worth merging even if you defer the rest.**
- **First prompt needs the login on the web** (your "chat needs login"
  rule applied here too). `crr new DIR --prompt TEXT` from a shell does
  not.
- **A prompt starting with `-` is refused.** The alternative was passing
  `--` before it, which I could not check against a real Claude Code.
- **Session limit:** default 8 sessions started from New session or
  `crr new` running at once; 0 means no limit. qwen-code-remote uses 3;
  8 seemed a better fit for a host you own. Sessions you start in a
  terminal are never counted.
- **How they are counted costs something:** new journal entries carry an
  `origin` mark, which makes the journal format v5. If you roll back to
  an older crr, it will skip entries written by this one.
- **Clone needs the login, and has no host restriction.** It accepts only
  `https://`, `ssh://` and `user@host:path` addresses, never runs a
  prompt or helper dialog, is stopped after 90 seconds, and removes a
  partial folder. A logged-in user can make the host connect to any
  address they name; SECURITY.md says so. `new_session_clone = false`
  turns it off. Say if you want an allowlist of hosts.
- **Pinned folders** are stored on the host (up to 20), so they are the
  same on every device.
- **Verified:** real tmux with a stand-in program (13 hostile prompts
  arrived unchanged as one argument), and a real `git clone` over https
  to a local test server. **Not verified:** ssh clones against a real
  server, or anything against a real Claude Code.
- **One login check for everything.** The chat backend and this work had
  each written their own "is the login really on" check. I folded them
  into one at merge.

## D22. Chat and Terminal screens (follows D12, D18)

Every card now has a **Chat** button. It opens the session full-screen on
a phone, a panel on a desktop, with a Chat tab and a Terminal tab.

- **Button label:** Chat (options were Chat, Open, View). It is your word
  for the feature.
- **Sending a message** is one request: the text, a short pause, then
  Enter. The Terminal tab's input line does not press Enter; Enter is one
  of the key buttons, so you can type part of an answer first.
- **When typing is not allowed** the box and keys are replaced by the
  reason, with an Open Settings button when the reason is the login.
- **A card where two agents conflict** has no Chat button, like every
  other action on that card.
- **When the session ends** the view says so and stops polling. If the
  session comes back under a new process it is picked up again.
- **A line break inside a message** reaches the session as one paste, so
  it does not submit early. Whether Claude Code's input box shows it as a
  new line is not verified.
- **Verified:** in a real browser at desktop and phone widths, with real
  tmux and a stand-in program, using made-up transcripts. Hostile text in
  a transcript or on the terminal was shown as text and ran nothing.
- **Not verified:** a real Claude Code session, and a real phone with its
  on-screen keyboard.
- **Known small things:** the Terminal input's hint text is cut off at
  phone width; the dialog does not trap keyboard focus (same as the
  page's other dialogs).

## D23. The #100 gap, a golden baseline (#41), and two small items

- **#100, the remaining gap:** with tmux not installed, crr can revive
  nothing. It now says so: one line at each interactive shell start
  ("N sessions from before the reboot are waiting", with the command that
  lists them), and a `sessions awaiting revival` line in `crr doctor`.
  - **What counts as waiting?** Every still-revivable archived session
    from an earlier boot, not only the `superseded-on-register` kind the
    issue names. They are equally stranded.
  - **With tmux present and sessions waiting,** doctor reads `[ok]` with
    the count, because the watchdog will revive them.
  - With this I would close #100. Not verified across a real reboot.
- **#41, golden baseline:** a fixed made-up journal (20 entries, 11
  scenarios) and the exact `/api/sessions` payload it must produce. A
  change to a threshold or a derived badge now fails a test until the
  author regenerates the pin on purpose
  (`python tests/test_golden_sessions.py --regenerate`). The worker
  planted 17 logic changes and all 17 were caught.
  - The baseline records one existing behaviour without judging it: a
    crashed duplicate card reads `reachable` through its live sibling.
    You may want that looked at.
- **The "most sessions unknown" threshold is now a setting:**
  `remote_control_unknown_warn_fraction`, default 0.5 (config v40). It
  was a bare number in the code (D15).
- **Version checks on stored files are strict now (your open question in
  D14).** crr's Python accepted a holder file whose version was `true` or
  `1.0`; the tray app rejected it. Python now refuses anything but the
  integer, in four readers, and so does the generated PowerShell holder
  launcher. The PowerShell change has not been run on Windows and takes
  effect at the next boot-task install.
- **Tray sample settings file refreshed** to the current 103 settings so
  the tray tests exercise every one.

## D24. Ctrl+D and similar ends stay closed: an opt-in Claude Code hook (#170)

Until now only a typed `/exit` told crr "I meant to close this". A
session ended with Ctrl+D or a double Ctrl+C in an untracked tab revived
once. Claude Code has a `SessionEnd` hook that reports why a session
ended; crr can now use it.

- **It is opt-in, and it edits a file you own.** `crr hooks --install`
  adds one entry to `~/.claude/settings.json`. Nothing else in crr writes
  that file or installs the hook. `crr hooks` shows the state and the
  exact entry; `crr hooks --uninstall` removes only crr's entry. The
  install prints the entry first, keeps a one-time backup beside the file
  (`settings.json.crr-backup`), and refuses to write if the file is not a
  JSON object, is read-only, or has hooks in a shape it does not know. I
  read this code before pushing.
- **Which endings count as deliberate?** Options were
  `prompt_input_exit` only; that plus `logout`; or those plus `other`.
  Picked `prompt_input_exit` only ("User exited while prompt input was
  visible", from Claude Code's hooks documentation). `other` cannot be
  told apart from a kill, so it still revives.
- **Window close is not solved, and may not be solvable this way.** The
  documentation does not say whether the hook runs when a window is
  closed or the process is killed, or which reason it would report. If
  it reports `other` or runs no hook, the session revives as before.
  crr's hook log (`session_end_hook.log` in the state dir) records the
  reason for every end, so after you close a window once you can see
  what your Claude Code reported. **This is the one thing I need from a
  real machine to finish #170.**
- **Also unknown:** whether Ctrl+D and a double Ctrl+C really report
  `prompt_input_exit`. That is inferred from the documentation's wording.
  Nothing here has run against a real Claude Code.
- **No matcher on the hook**, so the log captures every reason. The cost
  is a short crr run (about 130 ms measured here) on `/clear` and
  `/resume` too.
- **An end during crr's own Kick is not recorded,** because the
  documentation does not say what a terminated process reports.
- **New settings (config v41):** `session_end_keep_days` (30) and
  `session_end_log_max_bytes` (65536; 0 keeps no log).
- **Wording change:** `crr revive` now says "closed after /exit or an end
  at the prompt".

## D25. The picker's controls for the extras (follows D13, D21)

The New session picker now has: an optional first prompt, "N of M
running", New folder, Clone a repository, and pinned folders.

- **When a clone finishes after you browsed elsewhere:** options were to
  jump into the cloned folder or stay put. Picked: stay, and offer "Open
  folder". It opens by itself only if you have not moved. Start must not
  land in a folder you did not choose.
- **New folder and Clone are two buttons that open a form,** not
  always-visible rows, to leave room for the folder list on a phone.
- **Folder names are trimmed** before sending, because phone keyboards
  add spaces and the server refuses them. The prompt is sent exactly as
  typed.
- **At the session limit** Start is off with the reason, and a "Check
  again" button re-reads the count.
- **Unpinning:** from inside the folder with the Pin button. A pin whose
  folder is missing or could not be checked also gets its own remove
  button, since you cannot go into it.
- **Without the login** the prompt box is replaced by the reason and an
  Open Settings button; Clone shows a one-line reason.
- **The page's checks are conveniences.** The server enforces every
  rule again; SECURITY.md says so.
- **Verified:** in a real browser at desktop and phone widths with real
  tmux, a stand-in `claude` and a stand-in `git` (no network). A prompt
  with quotes, `$(id)`, `;`, two lines and non-ASCII text reached the
  stand-in as one unchanged argument. A folder named `#(touch PWNED)`
  was created literally and ran nothing. Git's error text containing
  markup was shown as text.
- **Not verified:** a real Claude Code, a real git host, a real phone.
  Five less common states were covered by unit tests only (an unknown
  running count, no git installed, a pin that could not be checked, a
  sign-out while the picker is open, a prompt refused for login).
- **Also fixed:** the Terminal tab's input hint, cut off at phone width,
  now reads "Type here (no Enter)".

## D26. Qwen session tracking is a separate draft pull request (#146)

- **Question:** the qwen work is built and passes its tests, but nothing
  in it has run against a real `qwen`. Put it in the main pull request
  (#209), or keep it apart?
- **Options:** (a) merge into #209; (b) a second draft pull request
  stacked on #209; (c) leave it unpushed.
- **Picked:** (b). It is draft PR #211, branch `claude/crr-qwen-sessions`,
  based on #209's branch so its diff is the qwen work alone.
- **Why:** it changes the journal format (v6), the sessions payload
  (v23), all three shell shims and the watchdog's revival path, for an
  agent I could not run. You can review, defer or drop it without it
  holding up #209. Its debts are filed as #210, and #146 stays open.
- **How the facts were established:** from Qwen Code's published npm
  package (`@qwen-code/qwen-code` 0.25.3 and 0.36.0) and the docs bundled
  in it, read and not run, plus your `qwen-code-remote` project. Qwen's
  documentation site is not reachable from this environment.
- **What is not known:** qwen's real exit codes (the values used come
  from reading its source); when its transcript file first appears; and
  whether an injected `--session-id` survives your `qwen` wrapper, which
  delegates to `qwen-rc attach`. If the wrapper's process is not matched,
  Close and Kick refuse for that session. #210 lists the four commands
  that settle these.
- **Choices inside it, each reversible:**
  - Off by default (`qwen_tracking = false`), because turning it on
    changes what typing `qwen` runs.
  - Only a fresh interactive launch is tracked. `--continue`, the session
    picker, a title search and a fork stay untracked, not guessed.
  - Only exit code 0 retires a session. 130 offers nothing. Any other
    exit offers a resume.
  - A transcript that cannot be found reads "unknown", never
    "unresumable".
  - Take over, Un-tmux, skip-permissions, per-session autokick and
    `recall --pid` refuse for a qwen session.
  - `~/.qwen/sessions/` is never read, because it holds per-process
    tokens.
- **Two changes that touch Claude sessions:** an expired Claude login now
  holds back Claude sessions only, and keep-awake counts a live qwen
  session.
- **A product question for you:** `qwen-code-remote` already tracks
  crashed qwen tabs. Whether crr should also do it, or leave qwen to that
  project, is yours to decide; closing #211 unmerged is a fine answer.
- **Not built:** a label on the dashboard card saying which agent it is
  (the payload carries `agent`), and a `crr doctor` line.

## D27. AGENTS.md no longer quotes contract version numbers

The contract list in `AGENTS.md` said "journal v1 · sessions v9 ·
archive v1"; the code is at journal v5, sessions v22, archive v3. Two
workers flagged it. Options were to correct the numbers or to stop
quoting them. Picked: name the contracts and point at the constants,
because quoted numbers go stale on the next bump. No rule changed. This
is the project's agent-rules file, so please check that edit yourself.

## D28. The "needs you" wave: scope, and the choices made before building

You said "Yes to all but the logs, defer that" to my list of six
features and two finishing items. I took that as: build everything on the
list except the log of dashboard actions (deferred, not built).

- **Where it lives:** branch `claude/crr-needs-you`, a third draft pull
  request stacked on #209. Not added to #209, which is already large and
  green. Version numbers step around the ones #211 (qwen) holds, so the
  two can merge in either order.
- **How crr learns a session is waiting:** Claude Code's `Notification`
  hook, installed by the existing opt-in `crr hooks --install`.
  - Options: (a) the `Notification` hook; (b) the `PermissionRequest`
    hook, which fires at once but can also allow or deny a tool on your
    behalf; (c) reading the terminal screen for prompt-shaped text.
  - Picked (a). A permission prompt is reported after about six seconds
    without typing, an idle wait after about a minute. crr never installs
    (b): crr must not be able to decide a permission.
  - Known limit: hooks do not run while Claude Code shows its "trust this
    folder" dialog, so that wait cannot be detected this way.
- **What a phone notification says:** by default a fixed line written by
  crr ("A Claude session is waiting for a permission answer") and nothing
  that names the project. The folder name and Claude's own message are
  added only with `crr notify set ... --include-details`. Your ntfy topic
  is a third party's server, so the default tells it nothing.
- **Where the notification address is set:** on the command line only
  (`crr notify set`), stored in a private file, never in `config.toml`
  and never from the dashboard. A dashboard control that sets an outbound
  address would let a logged-in browser point the host at any server.
- **One-tap answers:** the buttons are the prompt's own numbered options,
  read from the terminal screen. A tap is refused if the screen changed
  since you saw it, so a tap can never land on a different question.
  Whether a number key selects an option in Claude Code is an
  assumption; its documentation does not say.
- **Reading a pane, chat or diff now needs the login** (this reverses the
  default in D18, as you approved). `session_view_requires_login = false`
  restores the old behaviour.
- **Uploaded files** go to `.crr-uploads/` inside the session's folder,
  which ignores itself in git. Inside the folder because Claude Code can
  read there without asking.
- **Scheduled start:** one time only. Repeating schedules are not built.
- **Qwen card label:** the page shows a card's agent when the payload
  carries one, so it works whether or not #211 merges.

## D29. Needs you, the phone notification and one-tap answers: as built

Host side is merged on `claude/crr-needs-you` (draft PR #215). What still
needs your machine is listed in #213.

- **`crr hooks --install` now writes two entries** (SessionEnd and
  Notification). If you installed the hook earlier, run it again; nothing
  adds the second entry for you. `--uninstall` removes both.
- **Which notifications count as "needs you":** a permission prompt, an
  idle wait, and a question (an MCP form or a background agent asking).
  Everything else Claude Code reports (sign-in results, a background
  session finishing, usage-limit notices) is ignored.
- **When a badge goes away.** Nothing tells crr that you answered, so a
  record stops counting when the session's transcript is written after
  it, when the session is no longer running or was restarted, or after
  24 hours. The first rule is an assumption about Claude Code's timing
  that I could not test; `attention_clear_margin_seconds` is the knob.
- **Sessions crr does not track** keep their record until answered or
  24 hours, because crr cannot tell whether they still run.
- **Which kinds notify:** three on/off settings (`notify_permission`,
  `notify_question`, `notify_idle`), all on. At most one notification per
  session and kind per minute; the attempt is recorded before it is made,
  so a dead server is not retried in a loop.
- **`crr notify set` replaces the whole setting.** Running it without
  `--token-stdin` clears an earlier token.
- **One-tap answers need a cursor mark.** The worker made the screen
  reader stricter than I specified: a numbered list becomes buttons only
  if exactly one of its lines carries the menu's cursor mark. Otherwise
  any numbered list in Claude's prose would turn into buttons. I agree.
- **What "the screen changed" compares:** the options plus the 30 lines
  above them, so the same "Yes / No" under a different command is a
  different prompt and a stale tap is refused.
- **Not built:** a notification when the watchdog gives up on a session
  or when the Claude login expires. It needs its own message path; say if
  you want it.
- **A fix I made at merge:** the watchdog asked tmux and scanned the
  journal on every 30-second pass to clean up these records, even with
  none present. It now looks first and skips the work.

## D30. What changed, sending a file, and login-gated reading: as built

- **Reading needs the login by default.** If you use the dashboard
  without a login, Chat, Terminal and What changed stop loading until you
  set a passphrase, or set `session_view_requires_login = false`. The
  session list and cards are unchanged.
- **How git is kept from running things.** Reading a folder's git state
  can execute programs that folder's own configuration names. The worker
  closed the five routes I listed and found four more by experiment (a
  hook that fires on status, a submodule's configuration, a partial
  clone fetching on demand, and a setting that points git outside the
  folder). Each has a test that plants a command and shows it does not
  run. Cost: a file managed by a filter such as Git LFS can read as
  modified.
- **Untracked files are listed by name only;** their contents are never
  read. `crr changes PID` prints the same facts on the host.
- **Uploaded file names are cleaned,** not refused: anything outside
  letters, digits, dot, dash and underscore becomes `_`. An empty file is
  refused. The default limit is 10 MiB (`upload_max_bytes`, at most
  100 MiB); a file is held in memory while it is written.
- **Every request body is now capped** at 1 MiB except uploads
  (`request_body_max_bytes`). Before, the server read whatever length a
  request claimed.
- **`session_view = false` also turns off What changed and uploads.**
- **One thing you should know about:** during its own testing the worker
  disabled both name checks on purpose to prove the tests catch it, and
  that run wrote a 13-byte file to `/etc/made-up-x` in this cloud
  sandbox. It deleted the file and changed the tests so a hostile name
  can only resolve inside a temporary folder. I confirmed the file is
  gone. Nothing outside the sandbox was touched.

## D31. Saved starts and the one-time scheduled start: as built

- **No editing.** A saved start's folder and prompt never change; delete
  and save again. A smaller surface for a prompt that can run unattended.
- **A crash between "about to start" and "started"** is recorded as
  outcome unknown, not as a failure, and is never retried. That is the
  price of at-most-once.
- **What holds a due start back** (it waits, up to the 60-minute grace):
  tmux missing or unreadable, an expired Claude login, the session limit,
  a folder that cannot be checked, and `new_session = false`. A folder
  that is confirmed gone is a final refusal.
- **The login is checked when a schedule is set, not when it runs.**
  Otherwise turning the login off later would silently cancel it.
  Unschedule and delete need no login.
- **`crr starts run` on the host works with `new_session = false`,** as
  `crr new` does; scheduling is refused and the watchdog holds.

---

## Issues that look done (for the owner to close)

Closed by me, because the fix was already on `main`:

- **#99** shim deregister hard-delete. Closed with a comment naming the
  three tests on `main` that pin the fix.

Will close when pull request #209 merges (`Closes #N` in its body):

- **#207** new session from the dashboard.
- **#183** settings range checks.
- **#101** archive-revived sessions (the leftover described in D8).
- **#182**, **#181**, **#85**, **#80** CLI fixes.
- **#186**, **#95**, **#94**, **#93** dashboard fixes.
- **#169**, **#179** doctor checks.
- **#160** running conversations not named on the command line, and
  **#103** (resolved by #160; see D16).
- **#191**, **#46** watchdog PATH and version stamps.
- **#164** Take over progress, **#176** slow journal scans, **#42**
  polling constant.
- **#100** (the tmux-less gap is now reported; see D23) and **#41**
  golden baseline.

Earlier notes, now settled:

- **#100** was left open for its tmux-less gap. That gap is now reported
  to the user (D23), so it is in the list above.
- **#176** was left open for the time window on the two full-boot scans.
  That landed with `diagnose_window_minutes` (D19), so it is in the list
  above.
