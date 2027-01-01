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

---

## Issues that look done (for the owner to close)

_None yet. Filled in as work lands._
