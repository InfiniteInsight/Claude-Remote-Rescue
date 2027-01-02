# Security Model

Claude-Remote-Rescue exposes a web dashboard that can **restart and revive
processes**, so its security posture is deliberately conservative. This
document is the distilled threat model; the rationale for each decision
lives inline in [DESIGN.md](DESIGN.md).

## Trust boundary

- **The dashboard binds to loopback only** (`127.0.0.1`). It is never bound
  to `0.0.0.0`.
- **The tailnet is the entire authentication boundary.** You reach the
  dashboard by putting it on your [Tailscale](https://tailscale.com) tailnet
  (`tailscale serve`) or behind your own authenticating reverse proxy.
- If you expose the loopback port to a wider network yourself, you have
  removed the boundary crr relies on. Don't.

## Dashboard login (default-pending, opt-out)

crr can additionally gate the dashboard behind a passphrase, on top of the
tailnet boundary above. Auth is **default-pending, not default-off**: a
fresh install serves a blocking setup page — no dashboard content, no API
access — until the first visitor either sets a passphrase or explicitly
declines ("Continue without login"). Declining can be reversed later from
Settings ("Set passphrase"), and enabling can be undone the same way
("Disable login").

This is the same trust model the tailnet boundary already has, made
explicit: **whoever reaches an undecided dashboard first decides** whether
it gets a passphrase. Nothing here defends against a second person already
on the tailnet racing the first visitor to that page — the tailnet
allowlist above is what keeps strangers off it in the first place.

- **Passphrase hashing**: scrypt (`hashlib.scrypt`), unique random salt per
  passphrase, timing-safe comparison (`hmac.compare_digest`).
- **Sessions are stateless**: `crr_session` is an HMAC-SHA256-signed token
  (`token_id | issued_at`, signed with a per-setup random secret), not a
  server-side session table. Cookie flags: `HttpOnly`, `SameSite=Strict`, no
  `Secure` — crr serves plain HTTP on loopback; TLS terminates at the
  Tailscale Serve / tunnel edge, and a `Secure` flag on a plain-HTTP
  `Set-Cookie` is silently dropped by the browser.
- **Logout is stateless too**: `/api/logout` clears the cookie client-side,
  but a captured token remains valid until it expires or the signing secret
  rotates. Changing the passphrase (or disabling then re-enabling login)
  mints a new secret and invalidates every outstanding session at once —
  the actual remedy for a suspected leaked cookie.
- **Three distinct states for `dashboard_auth.json`, each gated
  differently — a *missing* file is not treated as a failure at all**:
  - **Missing** (fresh install, or upgrade from a build predating this
    feature): the blocking setup gate is active. `GET /` serves a
    self-contained setup page (`dashboard_auth.setup_page()`) — no
    dashboard content — and every API returns 401, except a narrow,
    unauthenticated `POST /api/dashboard-auth` that accepts only
    `{"op": "enable", ...}` or `{"op": "dismiss-bootstrap"}`; `change` and
    `disable` are rejected explicitly even here, since there is no
    passphrase yet to prove knowledge of. This is remotely resolvable by
    design — that's the whole point of a first-visit gate.
  - **Corrupt** (invalid JSON, not an object, or a store version this build
    doesn't understand): the auth gate activates exactly like an enabled
    login would, but with no way to ever pass it: every request is treated
    as unauthenticated (`GET /` shows the *login* page, not the setup page;
    APIs return 401), no existing session cookie can validate, a login
    attempt returns an explicit "Auth store is corrupted" error rather than
    "Incorrect passphrase", and — critically — `POST /api/dashboard-auth`
    is unreachable too, for every op. A corrupt security-relevant file must
    not be remotely overwritable, or a corrupted store would be a path to
    silently dropping the boundary it's supposed to enforce. Recovery is
    deliberately shell-only: repair or delete `dashboard_auth.json` on the
    host, which returns the dashboard to the missing-file state above (the
    setup gate, not the dashboard) — since the passphrase record is gone.
  - **Valid**: either login is enabled (gate active, cookie required) or the
    dashboard was explicitly opted out of login (`bootstrap_dismissed`),
    which is the one state that behaves like the dashboard always did —
    gate off, fully functional, "Set passphrase" available from Settings.
- **A fixed set of routes stay unauthenticated even with login enabled or
  pending**: `GET /api/version`, `/manifest.webmanifest`, `/sw.js`, and the
  PWA icons (needed for install and the version self-heal to work before
  login), plus `POST /api/login` itself (which, with no passphrase currently
  configured — either never set, or cleared by `disable()` — answers "Login
  not configured" rather than checking one; `disable()` deliberately drops
  the old passphrase_hash/passphrase_salt/signing_secret from
  `dashboard_auth.json` so there is nothing left to check an old passphrase
  against).
  Every other route requires a valid session cookie once login is on, or is
  blocked outright while the setup gate is pending.
- **Rate limiting**: a global (not per-IP — crr doesn't see the real client
  IP behind Tailscale Serve) in-memory failure counter imposes an
  exponentially growing server-side delay (`time.sleep`, capped at 300s)
  after 5 consecutive failures, on every subsequent attempt until one
  succeeds. The delay itself is the defense — there's no separate
  "unlock at time T" state to bypass. It resets on a successful login or a
  service restart.

## Defenses in depth (even inside the boundary)

- **Host-header allowlist** (DNS-rebinding defense): requests are accepted
  only when the `Host` header exactly matches loopback, this machine's
  hostname, a `*.ts.net` tailnet name, or a configured extra — port- and
  case-normalized. A rebound DNS name pointing at `127.0.0.1` is rejected.
- **JSON content-type required on POST** (`application/json`): this forces a
  CORS preflight for cross-origin callers, which neutralizes
  simple-request CSRF. There is **zero CORS** — no `Access-Control-*`
  response headers are ever emitted. The one route that takes a file
  instead (`POST /api/upload`) requires `application/octet-stream`, which
  forces the same preflight.
- **Request bodies are bounded before they are read**: a body whose
  `Content-Length` is over `request_body_max_bytes` (an upload: over
  `upload_max_bytes`), or is not a number, is refused without reading it.
- **Strict input validation**: pids and session ids are validated against
  regexes before use. Actions are dispatched by an allowlist of operation
  names, never by reflecting client input into a command.
- **argv lists, never shell strings**: every external command crr runs is an
  argv list. No user- or journal-derived value is ever interpolated into a
  shell command line.
- **Nothing in a folder name is an instruction to tmux**: an argv list keeps
  a value away from the shell, but tmux has parsing rules of its own. It
  expands formats in a session's name and start directory (`#(command)` in
  a format runs a command), and it ends a command at any word that ends in
  `;`. crr escapes both (`#` as `##`, a final `;` as `\;`) wherever it
  builds a `tmux new-session` command, so a folder called `#(curl ...)`
  inside a repository you cloned is only ever a folder.
- **DOM via `textContent` only**: untrusted fields (cwd, last-prompt,
  session ids) are written to the page with `textContent`, never `innerHTML`,
  so a crafted transcript line cannot inject script.
- **`Cache-Control: no-store`** plus a `PAGE_VERSION` + `/api/version`
  self-heal: a client running a stale (possibly broken) page detects the
  version bump and reloads, so a bad cached page cannot brick the dashboard
  permanently.
- **Destructive operations are classifier-gated, never pid-only**: close /
  dismiss / reopen act on a session only after the classifier confirms its
  state, so a reboot-recycled pid can never cause an unrelated process to be
  signalled.

## New session: what the folder picker adds

The **+ New session** button (and `crr new`) is the one place the dashboard
does more than act on sessions it already tracks. Inside the boundary above
it adds the capabilities below, each limited to what the user running the
dashboard service can already do in a shell:

- **Listing directory names.** `GET /api/dirs?path=<absolute path>` returns
  the names of the sub-directories of one folder. It returns no files, no
  file contents, no sizes and no symlink targets, and a folder the service
  user cannot read answers a plain `403` with no operating-system detail.
  It is not confined to your home directory, because projects live in other
  places (`/srv`, `/mnt/c/...`).
- **Starting `claude` in a chosen folder.** `POST /api/new-session` takes
  `cwd` and, optionally, `prompt`, and no other field. The command line is
  fixed by crr (`claude --session-id <uuid> --remote-control <name>`, as an
  argv list); the request cannot add flags or choose a program. The
  Remote Control name is derived from the folder's last path component.
  crr never passes a permission-skipping flag here.
- **Giving that `claude` its first message.** `prompt` (and
  `crr new DIR --prompt TEXT`) becomes the last argument of that command
  line, so the session starts with it. What keeps it a message and nothing
  else:
  - **It needs the dashboard login.** A prompt is typing into a session.
    The route accepts one only on a request the enabled login accepted
    (a passphrase is set, login is on, and the request carries a valid
    session cookie). With the login pending or switched off it answers
    `403` and starts nothing; a start without a prompt is unaffected.
    `crr new --prompt` in a shell on the host is not gated: you are
    already that user.
  - **It is one argument, never shell text.** It goes to tmux as one word
    of an argv list and to `claude` through `"$@"`. Tests run a real tmux
    and a stand-in `claude` and check that quotes, `$(...)`, backticks,
    `;`, new lines, `#(...)` and 8000 bytes arrive as exactly one
    unchanged argument and that nothing else runs.
  - **It cannot be an option.** `claude [options] [prompt]` would read
    `--dangerously-skip-permissions` or `--resume <id>` as a flag, so a
    prompt whose first non-blank character is `-` is refused. crr does not
    rely on `--` here, because it has not been verified against the real
    `claude`.
  - **It is bounded and plain.** At most `new_session_prompt_max_bytes`
    (8000) bytes of UTF-8; control characters other than tab and new line
    are refused, and so is text that is not valid UTF-8.
  - **crr keeps no copy.** The prompt is not written to the journal, to a
    log line or into the reply. It is still a command-line argument: other
    local users can read it in the process list (`ps`) while that `claude`
    runs, and Claude Code stores it in the conversation's transcript like
    any message. Do not put a secret in it.

- **A limit on how many.** Each start is a `claude` process, so one request
  after another could exhaust the host. crr refuses a start while
  `new_session_max_live` (8) sessions it started are still running, from
  the dashboard and from `crr new` alike. It counts journal entries that
  carry the mark crr wrote when it started them (`origin: "new-session"`)
  and whose tmux session tmux itself lists as live; it never guesses from a
  name. If tmux cannot say what is running, the start is refused. Sessions
  you started in a terminal, adopted or revived are not counted and are
  never refused by this. `0` removes the limit.
- **Creating one folder.** `POST /api/mkdir` takes exactly `parent` and
  `name` and makes that one directory, as a plain `mkdir` by the service
  user (mode from its umask).
  - `parent` must be an absolute path that is already a directory the
    service user can enter. Nothing above the new folder is ever created,
    and a parent crr cannot confirm is a refusal.
  - `name` must be a single path component: no `/`, no NUL, not `.` or
    `..`, at most 255 bytes, no control characters, no leading or trailing
    space, and not starting with `-`. So the new folder can only be
    directly inside `parent`; `..` and `a/b` are refused before the
    filesystem is touched.
  - Anything already at that path (a folder, a file, a symlink, even a
    dangling one) is a refusal. Nothing is overwritten and no link is
    followed.
  - The reply says whether it worked, never the operating system's error
    text.

  Like the listing, it is not confined to your home directory, and it does
  not need the dashboard login: with the login switched off, anyone who can
  reach the dashboard can create empty folders wherever the service user
  can write.
- **Remembering pinned folders.** `POST /api/pins` takes exactly `op`
  (`pin` or `unpin`) and `path`, one folder per request, and keeps an
  ordered list of absolute paths in `pinned_folders.json` in crr's state
  directory. `GET /api/dirs` returns the list as `pinned`.
  - The only file it writes is that one, in crr's own state directory. A
    pin is a remembered path: pinning creates, opens and changes nothing
    at the path itself.
  - `pin` refuses anything that is not an absolute path to a directory the
    service user can enter, and stops at `new_session_pin_cap` (20) pins,
    so the file cannot be grown without limit.
  - A pinned folder that has since been deleted stays in the list, marked
    as missing, until you unpin it. What the list reveals is therefore
    whether each pinned path is a directory, which the listing above
    already answers for any path.
  - A file crr cannot read (damaged, or written by a later version) is
    reported as unreadable and is never overwritten.
- **Cloning a repository.** `POST /api/clone` takes `parent`, `url` and,
  optionally, `name`, and runs one `git clone` of `url` into a new folder
  inside `parent`. This is the only picker endpoint that makes the host
  fetch from an address the request chooses, so it is the most restricted:
  - **It needs the dashboard login to be on.** A request is accepted only
    if it arrived with a valid session for a set passphrase. With the
    login pending ("set a passphrase" not yet answered) or switched off,
    the answer is `403` and nothing runs; the check is made on the request
    and again on the stored login state. `new_session_clone = false`
    removes the endpoint on its own (`503`).
  - **Only three kinds of address are accepted:** `https://host/path`,
    `ssh://[user@]host/path` and `user@host:path`, matched character by
    character and passed on unchanged. Everything else is refused before
    any process starts. That includes `ext::...` and any other
    `transport::` form (which would run a program), `file://` and local
    paths (which would read this machine's disk), `http://` and `git://`
    (not encrypted), anything beginning with `-`, a host or user beginning
    with `-` (an `ssh` option), a username or password inside the address
    (git would store it in the clone), `%`, `?`, `#`, quotes, spaces, line
    breaks, NUL and any non-ASCII character.
  - **git is told the same thing twice more.** The command is an argv
    list, never a shell line, with `--` before the address so nothing in
    it can be an option. git's own protocol policy is pinned to https and
    ssh (`protocol.allow=never` with only those two switched on, `ext` and
    `file` named explicitly, and `GIT_ALLOW_PROTOCOL=https:ssh`, which
    outranks any setting the service inherited), so a server cannot
    redirect the clone to another transport either.
  - **Only the repository asked for.** Submodules are not fetched
    (`--no-recurse-submodules`). There is no field for a branch, a depth
    or any other git option.
  - **It cannot ask anyone anything.** stdin is closed, the process has no
    terminal, `GIT_TERMINAL_PROMPT=0`, and askpass programs are switched
    off, so a repository that needs a password, or an ssh host key that
    is not yet known, fails at once instead of waiting or opening a dialog
    on the host. Credentials the service user already has (an ssh agent,
    a git credential helper) are used as they would be in a shell.
  - **The destination is a new folder or nothing.** `name` follows the
    new-folder rules above (default: the repository's own name), `parent`
    must be an existing directory, and the folder is created first with a
    plain `mkdir`, so a clone never lands in or over anything that exists.
  - **Bounded.** One clone runs at a time. After
    `new_session_clone_timeout_seconds` (90) git and everything it started
    are killed. If a clone does not finish, the folder it created is
    removed, and only that folder, and only if it is still the one crr
    created.
  - **git's output is not trusted.** Nothing git prints is passed through
    except, on failure, the last `new_session_clone_error_chars` (300)
    characters of its error output as one line with control and invisible
    characters removed.

  What this does not limit: which host is contacted (a logged-in user can
  make the service fetch from any https or ssh host it can reach,
  including ones on your private network), how much disk one clone uses
  within the time limit, and what the repository contains. git runs with
  the service user's own git configuration, so a `url.*.insteadOf` rewrite
  or an ssh command you have configured applies here as it does in your
  shell; crr's protocol policy still applies to the rewritten address.
  A clone does not run code from the repository (no hooks are copied and
  submodules are not fetched); a defect in git itself is outside what crr
  can promise, so keep git up to date. The new folder is an untrusted
  folder to Claude Code like any other (see below).

All of these requests go through the Host allowlist and the dashboard login
like every other route, and each POST needs the JSON content type. Folder and
directory names, pinned paths, repository addresses and every message these
endpoints return (git's error line included) reach the page through
`textContent` only. What the page itself checks (the prompt's size, Start
switched off at the session limit, no Clone button without the login) is a
convenience for the person using it: each rule above is enforced by the
server whatever a page sends.

**Folder trust stays with Claude Code.** A project folder can carry its own
Claude Code settings and hooks, which is why Claude Code asks before it
trusts a new one. crr reads the trust record read-only to warn you, and
never writes it and never answers the prompt, so starting a session from
your phone cannot by itself make an untrusted folder trusted. That holds
for a repository you have just cloned from the picker: it does not inherit
trust from the folder it was cloned into.

If you do not want this surface, set `new_session = false` in
`config.toml` and restart the dashboard: `/api/dirs` then answers `404` and
`/api/new-session`, `/api/mkdir`, `/api/pins` and `/api/clone` answer
`503` (and saved starts go with them, see the next section). To keep New session and remove only cloning, set
`new_session_clone = false`.

## Saved starts: a stored prompt, and a start nobody is watching

A saved start is a folder and an optional first prompt kept under a name
(`crr starts`, `GET`/`POST /api/saved-starts`). Running one by hand adds
nothing to the New session section above: it is the same start, under the
same rules, checked again at the moment it runs. Two things are new.

**A prompt is stored on the host.** Until now crr recorded a first prompt
nowhere. A saved start's prompt is kept in `saved_starts.json` in crr's
state directory, readable by the service user only (mode `0600`), until
you delete the saved start. It is not written to the journal, to a log or
to any message crr returns. `GET /api/saved-starts` returns the text only
to a request that is logged in to the dashboard; any other request gets
`has_prompt` and no text.

**A scheduled start is an agent started with a prompt while nobody is
there.** This is what limits it:

- **Who can set one.** From the dashboard: only a logged-in request. Saving
  a start with a prompt, running one that has a prompt, and scheduling any
  start (prompt or not) are refused unless the dashboard login is enabled
  with a passphrase and this request carries its session. The check is made
  by the server at each request, not by the page. Switching the login off
  later does not cancel what was already scheduled: unschedule it (that
  needs no login) or set `new_session = false`. From the host:
  `crr starts` needs no dashboard login, because anyone who can run it can
  already run `claude` as that user.
- **What it can run.** Only `claude`, in a folder and with a prompt that
  both pass every New session rule when the start is saved, when it is
  scheduled and again when it runs: an existing directory the service user
  can enter; a prompt of at most `new_session_prompt_max_bytes` that does
  not begin with `-` and has no control characters; the prompt handed to
  `claude` as one argument, never through a shell. A saved start cannot
  carry options, a command or a different program, and it cannot be edited:
  to change it you delete it and save another. It does not answer Claude
  Code's folder-trust prompt, so a scheduled start in an untrusted folder
  waits at that prompt.
- **How many and how often.** One time per saved start, no repetition; at
  most `saved_starts_max` (20) saved starts; and each start counts toward
  `new_session_max_live`, so scheduled starts cannot exceed the number of
  sessions the picker itself may have running.
- **At most once.** The watchdog clears the time and records "attempt made"
  in the store before it starts anything, in one step under crr's lock. A
  refusal, a crash or a power cut after that leaves nothing a later pass
  would start again. The cost is the other direction: a crash in that
  window means the start may not have happened, and crr says the outcome
  is unknown instead of guessing.
- **Never late.** A start found more than `saved_start_late_grace_minutes`
  (60) after its time is marked missed and not run, so a machine that was
  asleep does not start an agent hours after you meant it to.
- **Not on "can't tell".** A due start waits while tmux is missing or does
  not answer, while the Claude login on the host has expired, while the
  session limit is reached, while its folder cannot be checked, and while
  `new_session = false`. If that lasts past the grace, it is missed.
  If `saved_starts.json` cannot be read, nothing in it runs and crr does
  not overwrite it.

What this does not limit: what the prompt tells Claude to do, and what
Claude is permitted to do in that folder. Those are Claude Code's own
permission settings for the folder, exactly as for a session you start
yourself. A scheduled start also runs whether or not anyone is logged in
to the dashboard at that moment; the login is checked when it is set.

The names, folders and messages of saved starts are data and must reach a
page through `textContent` only, like every other picker string.

`new_session = false` turns saved starts off with the rest of New session:
`GET /api/saved-starts` answers `404`, `POST /api/saved-starts` answers
`503`, `crr starts schedule` is refused, and the watchdog starts nothing
that was scheduled (`crr starts run` from the host's own shell still
works, as `crr new` does).

## Terminal and Chat: what seeing and typing into a session adds

Three endpoints let the dashboard show a tmux-held session and type into
it. Two of them read; one writes. The write is the largest capability the
dashboard has: it puts keystrokes into a running `claude`, which can run
commands as you. It is the one place where reaching the dashboard is **not**
enough.

- **Reading the terminal.** `GET /api/pane?pid=N` returns the text
  currently on the session's tmux pane plus the last
  `session_pane_scrollback_lines` (200) of scrollback, capped at
  `session_pane_max_chars`. Whatever is on that screen is in the answer,
  including anything a command printed.
- **Reading the conversation.** `GET /api/chat?pid=N` returns the prompts
  you typed, Claude's replies, and a one-line marker for each tool call
  (the tool's name and what it was asked to do, for example the command
  line or the file path). Tool output, file contents being written, and
  thinking are not returned. It reads the transcript Claude Code already
  keeps under `~/.claude/projects`.
- **Typing.** `POST /api/pane-input` types text into the session's pane
  and/or presses one key from a fixed list (Enter, Escape, Tab, Shift-Tab,
  the four arrows, Backspace, Ctrl-C).

**Reading requires the dashboard login (by default).** The two reads, and
`GET /api/changes` below, go through the Host allowlist and the dashboard
login like every other route, and then through one more check: unless
`session_view_requires_login = false`, the request must have passed the
cookie check of an **enabled** login. On a dashboard you opened with
"Continue without login", or whose login you disabled again, they answer
`403` with the reason and read nothing; the session list and the cards
still show. The check is re-read on every request, so disabling the login
closes the reads at once.

With `session_view_requires_login = false` a dashboard without a login can
read again: anyone who can reach it can then read your sessions'
terminals, conversations and uncommitted changes, which is more than the
last-prompt line the cards already show. That switch never opens typing or
file upload. Set `session_view = false` to remove the surface altogether.

**Typing requires the dashboard login.** `POST /api/pane-input` is refused
unless a passphrase is set and the request carries that login's session
cookie. "Continue without login" does not count, and neither does a
dashboard whose setup choice has not been made: an open dashboard cannot
type, whatever it is allowed to read. The check is made twice, in the
request handler (the request must have passed the cookie check) and again
against the login store just before typing, and it is re-read on every
request, so disabling the login turns typing off immediately. The
passphrase, not the tailnet, is what stands between a device on your
tailnet and a shell.

What else limits the typing endpoint:

- **The request cannot choose where the keys go.** It names a session by
  the pid of its card and nothing else. The tmux target is the session
  name crr itself wrote in its journal for that pid; it must be one crr
  created for a conversation (`crr-<session id>`), and tmux must confirm
  it is running, matched exactly (a name that merely starts the same is
  not a match). If tmux cannot be asked, nothing is typed. The sign-in
  pane (`crr-reauth`) and every tmux session crr did not create are out of
  reach. The body may also carry the session id the page believes it is
  typing into; a mismatch refuses the request, so a view left open cannot
  type into a different conversation that later took the same slot.
- **Text is typed, never interpreted.** It reaches tmux on standard input
  as a paste buffer, not as command-line arguments, so no text can be read
  as a tmux key name (`Enter`, `C-c`), a flag or a command. Control
  characters other than newline and tab are refused, which includes ESC
  and every terminal escape sequence. Text longer than
  `session_input_max_chars` (10000) is refused.
- **Keys are an allowlist.** The request gives a name from the fixed list;
  crr sends its own mapped tmux key. tmux's own key syntax is not
  accepted.
- **Same CSRF posture as every POST**: Host allowlist, JSON content type,
  no CORS headers.
- **A log line per input.** Each accepted input writes one line to the
  dashboard service's log (`crr logs --service web`): the time, the pid,
  the first eight characters of the session id, and the length of the text
  or the name of the key. The text itself is never logged.

What this does not protect against: someone who knows the passphrase, or
who holds a device that is already signed in, can type anything into a
session, including approving a permission prompt or asking Claude to run a
command. Treat the passphrase as you would a shell login. crr does not
inspect or filter what is typed.

**What the page does with what it reads.** A transcript and a terminal
can contain anything, including text written to look like markup. The
dashboard page shows both as plain text: every message, tool marker, pane
line and server reason is written with `textContent`, so none of it can
become an element, a link, a script or a style in your browser. The page
offers the message box and the keys only while the server's last answer
allowed typing, and shows the server's reason otherwise; that is for
clarity, not protection. The checks that protect a session are the
server's, above, and they run on every request whatever the page shows.

**Answering a numbered prompt.** `GET /api/pane` also reports the numbered
options of a prompt at the bottom of the terminal, when there is one
(`choices`), with a digest of the prompt they belong to. `POST
/api/pane-input` accepts `{"choice": {"send": "<digit>", "digest": "..."}}`
in place of text or a key, never beside them. It is the same endpoint with
the same gates: the login, the pid-only target, the session-id check, the
log line. It adds one check and removes none: crr captures the terminal
again at the moment of the request, recomputes the options and the digest
(which covers the lines above the options, so the same "Yes / No" under a
different command is a different prompt), and types only if the digest is
unchanged and the digit is one of the options now on screen. Otherwise
nothing is typed and the answer is "the prompt changed; look again". What
is typed is the single digit, with no Enter. crr does not know what an
option means and does not choose one: a choice is a keystroke you sent,
like any other. The options are found by reading screen text, so treat
them as a convenience; a prompt crr does not recognise simply has no
buttons, and the terminal view still works.

To turn it off: `session_input = false` removes typing and keeps the two
reads; `session_view = false` removes all three endpoints (the reads then
answer `404` and the input `503`), and with them the what-changed view and
file upload below. Both apply on a dashboard restart.

## What changed: running git in a folder you did not write

`GET /api/changes?pid=N` and `crr changes N` run `git` in the folder a
session works in and return the branch, the list of changed files and the
diff of tracked files. It is a read, gated like the two reads above (the
dashboard login, unless `session_view_requires_login = false`), and it
returns file content: whatever is in an uncommitted change is in the
answer. Untracked files are listed by name only and binary files are named,
not shown. The answer is cut at `session_changes_max_files` and
`session_changes_max_diff_bytes`, and says when it was.

**The request cannot choose the folder.** It carries a pid and nothing
else. The folder is the one crr's journal records for that pid; no
parameter names a path, a revision or a git option.

**The folder is not trusted.** A session's folder is often a repository
someone else wrote, or one Claude has been editing, and git can be
configured, per repository, to run programs. Opening this view must not
run them. Every git command is an argv list (never a shell), with a
scrubbed environment, a time limit (`session_changes_timeout_seconds`)
after which its whole process group is killed, and these measures, each of
which has a test that plants a command in a made-up repository, checks
that plain git runs it, and checks that crr's git does not:

| What a repository can set | What stops it |
| --- | --- |
| `core.fsmonitor` (a program run on every status) | `-c core.fsmonitor=false` |
| `diff.external`, a diff driver's `command` | `diff --no-ext-diff` |
| a diff driver's `textconv` | `diff --no-textconv` |
| `filter.<name>.clean` / `smudge` / `process` with a `.gitattributes` line | every filter named in any configuration git reads is overridden to nothing for the command (`-c filter.<name>.clean=` and so on, `required=false`) |
| `core.pager` | `--no-pager`, `core.pager=cat`, `GIT_PAGER=cat`, and no terminal |
| hooks (`post-index-change` runs on a plain `git status`), `core.hooksPath` | `--no-optional-locks` so the index is never rewritten, and `core.hooksPath=/dev/null` |
| a submodule's own configuration | `--ignore-submodules=all`; git never enters a submodule |
| a partial clone's remote (`ext::` transport, `uploadpack`) fetched on demand by `git diff` | `GIT_NO_LAZY_FETCH=1`, `GIT_ALLOW_PROTOCOL=` (none), `protocol.allow=never`; git never contacts a remote |
| `core.worktree` pointing outside the folder | refused: the top level git names must own the same `.git` the folder resolves to |
| `GIT_*` variables in the dashboard's environment | dropped; only the three that choose the global and system config files are kept |
| credential and passphrase prompts | `GIT_TERMINAL_PROMPT=0`, no askpass, standard input closed |

A filter name that cannot be overridden on the command line (one
containing `=`) makes the view answer `unknown` rather than run git
without the override. Anything git refuses (a repository owned by another
user, a damaged index, a timeout) is the state `unknown` with git's own
first error line, never a guess.

What this costs: with every filter off, a file that a filter normally
rewrites (Git LFS, line-ending or keyword filters) can be listed as
modified when `git status` in a terminal says it is clean; changes inside
submodules are not listed; and a file that `.gitattributes` forces to be
text is shown as text. The table is what was measured on git 2.43 on
Linux. A future git setting that runs a program in `status` or `diff`
would need its own line; the tests' control half (plain git must run the
plant) is there to show when git's behaviour moves.

The repository's own git configuration is still **read** (git has to, to
find the repository), so a setting that only changes what the diff looks
like is honoured.

To turn it off: `session_changes = false` (the endpoint answers `404`;
`crr changes` still works in a terminal, where you are already the user).

## Sending a file to a session: a write outside crr's own directory

`POST /api/upload?pid=N&name=<name>` writes the request body to a file
under `.crr-uploads/` in the session's folder. It is the second place
(after typing) where reaching the dashboard is not enough, and the only
place the dashboard writes a file of your choosing outside crr's state
directory.

- **It requires the dashboard login**, exactly as typing does: a
  passphrase is set, and the request carries that login's cookie.
  "Continue without login" is refused (`403`). The check is made in the
  request handler and again against the login store just before writing.
  `session_view_requires_login = false` does not change this.
- **The request cannot choose the folder.** The folder is the one crr's
  journal records for the pid. The file always goes into the directory
  named `.crr-uploads` directly inside it.
- **The name cannot leave that directory.** Only the last component of the
  name is used (both `/` and `\` separate), after Unicode compatibility
  normalisation, so look-alike dots and slashes are treated as what they
  would become; every character outside `A-Z a-z 0-9 . _ -` becomes `_`;
  leading dots are removed (no hidden files, no `.gitignore`); Windows
  device names are prefixed; the name is capped at 100 characters and is
  never empty. Independently of that, the file is created relative to an
  open handle on `.crr-uploads` with a name that must be a single plain
  component, so a mistake in the cleaning could not become a path.
- **Nothing is followed and nothing is overwritten.** `.crr-uploads` is
  opened without following a symlink and must be a real directory; if it
  is a link or a file, the upload is refused. The file is created
  exclusively with mode `0600` (a name that exists, even as a dangling
  symlink, is not written through); on a clash the name gets a number
  (`photo-1.jpg`). A file that cannot be written completely is removed.
- **crr creates `.crr-uploads` as `0700`** with a `.gitignore` containing
  `*`, so uploads do not show up in `git status` or get committed by
  accident. A `.crr-uploads` that already exists is used as it is: crr
  does not change its mode or add the `.gitignore`.
- **Size.** An upload over `upload_max_bytes` (10 MiB by default) is
  refused from its `Content-Length`, before any of the body is read; a
  missing or malformed length is refused; a body that ends early or stalls
  for `upload_idle_timeout_seconds` is dropped and nothing is written. The
  file is held in memory while it arrives, which is why the limit has an
  upper bound of 100 MiB.
- **CSRF.** The body must be `application/octet-stream`. Like
  `application/json` on the other POST routes, a page on another site
  cannot send that content type without a preflight request, and crr
  never answers one. Form and `text/plain` posts are refused (`415`).
- **A log line per upload** in the dashboard's log: the time, the pid, the
  first eight characters of the session id, the final file name and the
  size. Never the content.
- **Nothing is typed into the session.** The answer carries the path; you
  decide whether and how to tell Claude about the file.

What this does not protect against: someone who is signed in can put any
bytes, under a name of the allowed shape, into `.crr-uploads` of any
session's folder, up to the size limit per request. crr does not inspect
the content, does not limit how many files accumulate there, and does not
delete them. A file there does nothing until something opens it; whether
Claude reads it is up to what the session is told.

To turn it off: `session_upload = false` (the endpoint answers `404`).

**Every other request body** is now refused unread when its
`Content-Length` is over `request_body_max_bytes` (1 MiB; the dashboard's
own requests are a few kilobytes) or is not a number. Before this the
server read whatever length a request declared.

## The SessionEnd hook: one entry in a file that is yours (opt-in)

Everything else crr writes is in its own state directory. `crr hooks
--install` is the one exception (#170): it adds one entry to Claude Code's
user settings file, `~/.claude/settings.json` (or
`$CLAUDE_CONFIG_DIR/settings.json`), and it does so **only when you run that
command**. Nothing else in crr writes that file, and nothing installs the
hook implicitly: not the bootstrap, not the service installers, not the
dashboard, which has no endpoint for it.

What the entry is: a `SessionEnd` command hook, so Claude Code runs
`<absolute path to crr> hook session-end --installed-by=crr-hooks/1` each time
a session ends, as you, with the environment Claude Code has. The path is
resolved and quoted at install time (the deployed copy when there is one),
never looked up on `PATH` when the hook runs.

How the file is handled:

- It is rewritten only if it is strict JSON holding one object, with no key
  given twice and no `NaN`/`Infinity`, and with `hooks` and
  `hooks.SessionEnd` shaped as Claude Code documents. Anything else is
  refused and left byte for byte as it was.
- Only crr's own entry changes. It is recognised by the end of its command
  (`hook session-end --installed-by=crr-hooks/<n>`); `--uninstall` removes
  every handler ending that way and nothing that does not. Other tools'
  hooks on the same event, and every other key, are carried over.
- The entry is printed before anything is written. The write is atomic
  (temp file, fsync, rename), keeps the file's permission bits (a settings
  file can hold secrets in `env`), follows a symlink to the real file
  instead of replacing the link, and is refused for a read-only file or one
  that changed after crr read it. The first write keeps the original as
  `settings.json.crr-backup`, with the same permissions, and never
  overwrites it.

What the hook command does with its input: it reads one JSON object on
stdin, requires `hook_event_name` to be `SessionEnd`, a session id that is a
UUID, and a reason from the documented list, and for `prompt_input_exit`
writes one small file, `session_ends/<session id>.json`, in crr's state
directory. It runs nothing, opens no network connection, prints nothing on
stdout and exits 0 on any input. Anything it refuses is named (never
echoed) in `session_end_hook.log` there, capped at
`session_end_log_max_bytes`.

What that adds to the boundary: any process running as you can already
write crr's state directory, so it can already make crr close or reopen a
session. A forged hook input can do one thing, which is make the watchdog
leave one crashed conversation closed; it stays in Discoverable and can be
adopted back. The hook cannot start, resume or type into anything.

To turn it off: `crr hooks --uninstall`.

## The Notification hook and the phone notification (opt-in)

`crr hooks --install` adds a second entry to the same file, by the same
rules as the one above (printed first, only crr's own entry changed, atomic
write, backup, refusal of anything it does not understand; both entries are
decided before one write, and a file crr cannot follow at either place is
refused whole). `--uninstall` removes both.

What the entry is: a `Notification` command hook with no matcher,
`"async": true` and a 30-second `timeout`, so Claude Code runs
`<absolute path to crr> hook notification --installed-by=crr-hooks/1` when it
raises a notification, without waiting for it.

**crr never installs a `PermissionRequest` hook, and the Notification hook
cannot decide anything.** `crr.core.claude_hooks` can build an entry for
exactly two events and raises for any other. The command prints nothing on
stdout and exits 0 on any input, which for a Notification hook means "no
effect"; it has no way to allow, deny or answer a prompt.

What the hook command does with its input: it reads one JSON object on
stdin (at most 1 MiB), requires `hook_event_name` to be `Notification` and a
session id that is a UUID, and, for a notification type that means the
session is waiting, writes one small file, `attention/<session id>.json`
(mode 0600), in crr's state directory. The session id is the file name, so
nothing else in the input can choose a path. The message Claude Code sent is
kept as one printable line of at most 300 characters: control characters,
escape sequences and bidirectional overrides are dropped before it is
stored, and the dashboard contract refuses anything else. Every other
notification, and anything malformed, writes nothing but a line in
`notification_hook.log` (capped at `attention_log_max_bytes`), which names
the type, the kind and the session id and never the message or the folder.
The hook takes no lock and starts no process. The watchdog deletes records
that have stopped counting; the hook only ever writes one.

What that adds to the boundary: a process running as you can forge a hook
input, which can mark one of your sessions as waiting (with a short message
of its choosing, shown as plain text) and, if you turned notifications on,
send you one notification per session and kind per
`notify_min_interval_seconds`. It cannot start, resume, answer or type into
anything.

**The one request crr sends off the machine on its own.** Only after you run
`crr notify set URL` on the host, the hook command sends one HTTP `POST` to
that URL for each recorded wait. Exactly what it carries:

- the body: one fixed sentence for the kind of wait ("A Claude session is
  waiting for a permission answer", "... for an answer to a question",
  "... has finished and is waiting for you");
- the headers `Title` (fixed), `Priority` and `Tags` (fixed per kind),
  `Content-Type` and `User-Agent: crr`;
- `Authorization: Bearer <token>` if you gave a token, and `Click: <url>` if
  you gave a click URL.

Nothing else: no folder, no session id, no host name, no conversation text.
With `--include-details`, and only then, the body gains a second line with
the base name of the session's folder and Claude Code's own one-line
message (for example which tool it wants to use). That is a privacy
decision you make per server: the operator of the server, and anyone who
knows the topic on a public one, can read it.

How the request is constrained:

- **The destination is set only by `crr notify set`, on the host.** It is
  stored in `notify.json` in the state directory (mode 0600), not in
  `config.toml`, and no dashboard endpoint reads or writes it: a web route
  that sets an outbound URL would let anyone who reaches the dashboard point
  this machine at an address of their choosing (request forgery), with your
  token attached. The token is read from stdin, never from the command
  line.
- **https only**, except `http://` to a loopback address (a server on this
  machine). A URL with a user name or password, a query or a fragment is
  refused. The address is checked when it is set, when it is read back, and
  again by the code that opens the connection.
- **Redirects are not followed.** A 3xx answer is a failure; the token is
  never sent to a host you did not name.
- **One attempt, bounded.** It gives up after `notify_timeout_seconds` for
  the whole request, is never retried, and is held to one per session and
  kind per `notify_min_interval_seconds` (the attempt is recorded before it
  is made, so a dead server is not hammered). A failure is logged as one
  word (`timeout`, `unreachable`, `tls`, `redirect`, `http-403`...) and the
  session's card is unaffected.
- **The topic and the token are never printed or logged.** `crr notify
  status`, `crr doctor` and the hook's log name at most the host.
- A loopback URL is never sent through a proxy. For any other host the
  environment's proxy settings apply, as for any program; TLS certificates
  are verified by Python's defaults.

To turn it off: `crr notify off` (removes the address and the token), and
`crr hooks --uninstall` for the hook itself.

## What crr does *not* do

- It does not write any file outside its own state directory and the
  service definitions you install, with two exceptions you have to ask
  for: the two hook entries above, and a file you upload to a session,
  which goes into `.crr-uploads/` in that session's folder.
- It does not install a `PermissionRequest` hook, and does not allow, deny
  or answer a Claude Code prompt on its own. A prompt is answered only by a
  key someone typed, at the terminal or through the logged-in dashboard.

- It does not open any inbound port beyond the loopback dashboard.
- It does not phone home, and has **zero runtime dependencies** (stdlib-only
  server, dependency-free shell shims) — the supply-chain surface is the
  Python standard library. The only request it sends to another machine on
  its own is the phone notification above, to the one URL you set, and only
  after you set it.
- It does not send your conversation content to any third party, with one
  exception you have to ask for: `crr notify set --include-details` adds
  the folder name and Claude Code's one-line notification message to each
  notification. It does serve conversation content to whoever can use your
  own dashboard: the last-prompt line on each card and the "needs you"
  message, and (unless `session_view = false`) a session's conversation,
  terminal text and uncommitted changes to whoever is signed in to it, as
  described above.

## Reporting a vulnerability

Please open a private security advisory on the GitHub repository
(**Security → Report a vulnerability**) rather than a public issue. Include
the version/commit, a reproduction, and the impact you observed.

Not affiliated with Anthropic.
