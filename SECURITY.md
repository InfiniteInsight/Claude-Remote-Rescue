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
  response headers are ever emitted.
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
it adds two capabilities, both limited to what the user running the
dashboard service can already do in a shell:

- **Listing directory names.** `GET /api/dirs?path=<absolute path>` returns
  the names of the sub-directories of one folder. It returns no files, no
  file contents, no sizes and no symlink targets, and a folder the service
  user cannot read answers a plain `403` with no operating-system detail.
  It is not confined to your home directory, because projects live in other
  places (`/srv`, `/mnt/c/...`).
- **Starting `claude` in a chosen folder.** `POST /api/new-session` takes
  exactly one field, `cwd`. The command line is fixed by crr
  (`claude --session-id <uuid> --remote-control <name>`, as an argv list);
  the request cannot add flags, set a prompt, or choose a program. The
  Remote Control name is derived from the folder's last path component.
  crr never passes a permission-skipping flag here.

Both requests go through the Host allowlist and the dashboard login like
every other route, and the POST needs the JSON content type. Folder and
directory names reach the page through `textContent` only.

**Folder trust stays with Claude Code.** A project folder can carry its own
Claude Code settings and hooks, which is why Claude Code asks before it
trusts a new one. crr reads the trust record read-only to warn you, and
never writes it and never answers the prompt, so starting a session from
your phone cannot by itself make an untrusted folder trusted.

If you do not want this surface, set `new_session = false` in
`config.toml` and restart the dashboard: `/api/dirs` then answers `404` and
`/api/new-session` `503`.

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

The two reads go through the Host allowlist and the dashboard login like
every other route. That means on a dashboard you opened **without** a
login, anyone who can reach it can read your sessions' terminals and
conversations, which is more than the last-prompt line the cards already
show. Set `session_view = false` if that is not what you want.

**Typing requires the dashboard login.** `POST /api/pane-input` is refused
unless a passphrase is set and the request carries that login's session
cookie. "Continue without login" does not count, and neither does a
dashboard whose setup choice has not been made: an open dashboard can
look, and cannot type. The check is made twice, in the request handler
(the request must have passed the cookie check) and again against the
login store just before typing, and it is re-read on every request, so
disabling the login turns typing off immediately. The passphrase, not the
tailnet, is what stands between a device on your tailnet and a shell.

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

To turn it off: `session_input = false` removes typing and keeps the two
reads; `session_view = false` removes all three endpoints (the reads then
answer `404` and the input `503`). Both apply on a dashboard restart.

## What crr does *not* do

- It does not open any inbound port beyond the loopback dashboard.
- It does not phone home, and has **zero runtime dependencies** (stdlib-only
  server, dependency-free shell shims) — the supply-chain surface is the
  Python standard library.
- It does not send your conversation content to any third party. It does
  serve it to whoever can use your own dashboard: the last-prompt line on
  each card, and (unless `session_view = false`) a session's conversation
  and terminal text, as described above.

## Reporting a vulnerability

Please open a private security advisory on the GitHub repository
(**Security → Report a vulnerability**) rather than a public issue. Include
the version/commit, a reproduction, and the impact you observed.

Not affiliated with Anthropic.
