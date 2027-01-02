"""Web dashboard request handler — pure core, no http.server coupling.

``handle_request`` is a pure function of (method, path, headers) plus a
``sessions_provider`` callback, so every branch — especially the security
gate — is unit-testable with fake requests. The cli layer owns the actual
socket (bound to loopback) and wires the real journal/adapters into the
provider.

Security model (inherited from ccresume):
- Host allowlist as a DNS-rebinding defense: exact match against loopback
  / own hostname / config extras, plus a ``.ts.net`` suffix for tailnet
  names. Port and case are normalized first.
- ``Cache-Control: no-store`` on everything, so the page self-heal
  (PAGE_VERSION vs /api/version) is never defeated by a cached page.
- No CORS headers are ever emitted (that, plus the JSON-Content-Type gate
  on POSTs, is what kills simple-request CSRF — POST handling lands with
  the action endpoints).
- The page renders untrusted fields (last_prompt, cwd) via textContent
  only; see page.html.
"""

from __future__ import annotations

import json
import re
from importlib import resources
from typing import Any, Callable, Mapping, NamedTuple
from urllib.parse import parse_qs

from crr.core import config as cfg
from crr.core import contracts
from crr.core import dashboard_auth
from crr.core import new_session
from crr.core import pane
from crr.core import pwa
from crr.core import saved_starts
from crr.core import upload

# Bump this whenever crr/core/page.html changes: the served page compares it
# to /api/version every `version_check_seconds` and reloads itself when they
# differ, so reusing a number strands every open dashboard on stale
# JavaScript (see CONTRIBUTING.md).
#
# This is ENFORCED, not just documented (#59): tests/test_page_version_guard.py
# pins a content hash of page.html against this number and fails if the page
# moves without it. Two branches also collided on this number twice in two
# days; git caught both because it is one line, but a page change that simply
# forgets to bump merges clean, which is what the guard is for.
PAGE_VERSION = 91  # v91: the New session picker's extras, all from the one GET /api/dirs it already makes (dirs v3): an optional first prompt sent as `prompt` with Start (offered only when the listing says `prompt` is available, the login reason and an Open Settings button in its place otherwise; its size checked in UTF-8 bytes against limits.prompt_max_bytes), "N of M running" against the session limit with Start off at the limit (a null count is said, never shown as 0), New folder (POST /api/mkdir) and Clone (POST /api/clone, one at a time, progress kept across closing the picker) in the listed folder, and pinned folders above the listing (POST /api/pins; a missing pin is marked and can be unpinned; an unreadable store is said); every picker request reloads on a 401; the Terminal view's input hint is shortened to fit a phone; v90: a Chat button on each card opens the session view (#sv-modal): a Chat tab (the conversation from GET /api/chat, paged by cursor: polled with after=, Load earlier with before=, reset/more honoured, pinned to the bottom only for a reader who is there) and a Terminal tab (the pane text from GET /api/pane, an input line, and a key row built from the payload's keys), both typing through POST /api/pane-input and only while the last answer says the pane is ok and input is allowed (otherwise the server's reason is shown in their place); polls on the session_view_poll_seconds interval while open and visible; no button when session_view is false; v89: the Show dropdown gains the five card states (Live, Attached, Restored, Ghost, Crashed) beside its old options, each option with its count; each card shows the Claude Code version its running process reports (claude_version, sessions v22); v88: a keep-awake badge in the header (keep_awake, sessions v21): awake: on / partial / off / ?, with the explanation on long-press and hover; the long-press detector is wired to it as well as to the session list; v87: the reauth modal is told when its sign-in ends without a login (auth_reauth_state, sessions v20): a timed-out sign-in replaces the link and code box with a notice and a Start again button (#94); v86: Take over says it is working (a sticky notice and a "Taking over…" button) and stays disabled when a poll rebuilds the card while it waits (#164); v85: the "Reauth in progress" badge reopens the reauth modal at its sign-in step (link + code box) — it carries a Continue button and the whole badge is pressable; the handler and tooltip are cleared before every other auth state is drawn (#95); v84: Disable login asks for the passphrase in an in-page dialog (#login-disable-modal: a masked field, errors shown in the dialog, Escape/backdrop/Cancel close it and leave Settings open) instead of window.prompt, which Electron does not implement, so the action did nothing in the tray app (#186); v83: the folder picker's trust warning says a git repository needs its own trust even inside a trusted folder (the warning now shows for a clone under a trusted parent); v82: "+ New session" in the header opens a folder picker (GET /api/dirs: subfolders only, Up/Home, a typed path, recent folders, Show hidden, a warning for a folder Claude Code has not been trusted in) and Start session here (POST /api/new-session) starts a fresh claude there in tmux; the header now wraps, so its buttons stay on screen at phone width when the login badge is showing; v81: renderCard attaches actions and returns the card on s.conflict (#163); v80: a "running elsewhere" badge, Take over on an adopted card, and a confirm on Reopen for those cards (#158, #159); v79: Discoverable and Adopt copy no longer promise a second copy from adopting a running session (#153) — the watchdog leaves those alone now, and only Reopen would start one; v78: "Host crash loop" view (#147) — sessions the host-death cap parked, each with a Restore button (sid-op restore-host-crash-loop), in the shared Discoverable/untracked modal; v77: final-review fixes — [hidden] elements actually hide now (a page-wide CSS reset; #key-compact/#key-full's own display:flex was silently overriding the browser's [hidden] rule, so the v76 toggle never worked), Settings modal scrolls when the QR box is open, aria-expanded on the key-legend toggle, adddev-box alignment inside Devices; v76: #key legend starts as a compact row (5 state dots + 3 group pills), expands to the full legend on click (user feedback 2026-09-19); v75: Add a device + Tailnet Members moved into a new Settings "Devices" section (were buried in the "Other views" toolbar); v74: Settings moved to a header gear icon (was buried in the "Other views" toolbar); excluded-directories rows wrap instead of overflowing on narrow screens (user feedback 2026-09-18); v73: explanation toasts (badge long-press, #key legend tap) are sticky, not auto-dismissed — 3s wasn't enough to read a full sentence; v72: session-card status badges long-press to reveal an explanation, via the same showNotice toast the #key legend already uses on tap; v71: auth badge no longer treats "unknown" as healthy — visible muted badge + Reauth button, and the expired badge names its source
_VERSION_PLACEHOLDER = "@PAGE_VERSION@"
_POLL_PLACEHOLDER = "@POLL_MS@"
_VERSION_MS_PLACEHOLDER = "@VERSION_MS@"
_CONFIRM_ARM_MS_PLACEHOLDER = "@CONFIRM_ARM_MS@"
_NOTICE_MS_PLACEHOLDER = "@NOTICE_MS@"
_RELOAD_DELAY_MS_PLACEHOLDER = "@RELOAD_DELAY_MS@"
_DIAG_ERR_CAP_PLACEHOLDER = "@DIAG_ERR_CAP@"
_FLASH_MS_PLACEHOLDER = "@FLASH_MS@"
_ZOMBIE_STRIKES_PLACEHOLDER = "@ZOMBIE_STRIKES@"
_FILTER_DEBOUNCE_MS_PLACEHOLDER = "@FILTER_DEBOUNCE_MS@"
_REAUTH_SUCCESS_MS_PLACEHOLDER = "@REAUTH_SUCCESS_MS@"
_LONGPRESS_MS_PLACEHOLDER = "@LONGPRESS_MS@"
_LONGPRESS_MOVE_PX_PLACEHOLDER = "@LONGPRESS_MOVE_PX@"
_GIT_SHORT_PLACEHOLDER = "@GIT_SHORT@"
# The Terminal and Chat views (crr.core.pane / crr.core.chat): how often an
# open view refreshes, and whether the surface is on at all (so the page can
# leave the buttons out instead of offering a 404).
_SESSION_VIEW_POLL_MS_PLACEHOLDER = "@SESSION_VIEW_POLL_MS@"
_SESSION_VIEW_PLACEHOLDER = "@SESSION_VIEW@"
# Whether reading a session needs the dashboard login, whether the "what
# changed" view and file upload are on, and the largest upload (so the page
# can say "too large" before sending it). page.html does not use these yet:
# substituting a placeholder that is not there changes nothing.
_SESSION_VIEW_REQUIRES_LOGIN_PLACEHOLDER = "@SESSION_VIEW_REQUIRES_LOGIN@"
_SESSION_CHANGES_PLACEHOLDER = "@SESSION_CHANGES@"
_SESSION_UPLOAD_PLACEHOLDER = "@SESSION_UPLOAD@"
_UPLOAD_MAX_BYTES_PLACEHOLDER = "@UPLOAD_MAX_BYTES@"
_SCRIPT_RE = re.compile(r"<script\b[^>]*>(.*?)</script>", re.DOTALL | re.IGNORECASE)


class Response(NamedTuple):
    status: int
    headers: dict[str, str]
    body: bytes


def _canonical_host(host_header: str) -> str:
    """Lowercase the host and strip any port (handling bracketed IPv6)."""
    host = host_header.strip()
    if not host:
        return ""
    if host.startswith("["):  # [::1] or [::1]:8377
        return host[: host.index("]") + 1].lower() if "]" in host else host.lower()
    if host.count(":") == 1:  # host:port (bare IPv6 has >1 colon, left as-is)
        host = host.rsplit(":", 1)[0]
    return host.lower()


def host_allowed(host_header: str, allowed_hosts: set[str], allowed_suffixes: tuple[str, ...]) -> bool:
    host = _canonical_host(host_header)
    if not host:
        return False
    if host in {h.lower() for h in allowed_hosts}:
        return True
    return any(host.endswith(sfx) for sfx in allowed_suffixes)


# Template snapshot ([lesson 2026-08-01: template/code skew]): a long-running
# service used to re-read page.html from disk on every request, so a branch
# checkout under the running service served a template whose placeholders the
# loaded code could not substitute — one raw @PLACEHOLDER@ is a JS syntax
# error and the dashboard renders nothing. The template is now read once and
# pinned for the process lifetime; the composition root warms it at service
# startup, so a running service always serves the code+template pair it
# started with and a restart is the deliberate deploy step.
_PAGE_CACHE: str | None = None


def _read_page_from_disk() -> str:
    return resources.files("crr.core").joinpath("page.html").read_text(encoding="utf-8")


def load_page() -> str:
    global _PAGE_CACHE
    if _PAGE_CACHE is None:
        _PAGE_CACHE = _read_page_from_disk()
    return _PAGE_CACHE


def render_page(
    version: int = PAGE_VERSION,
    *,
    poll_seconds: int | None = None,
    version_check_seconds: int | None = None,
    confirm_arm_seconds: int | None = None,
    notice_seconds: int | None = None,
    reload_delay_ms: int | None = None,
    diag_error_display_cap: int | None = None,
    flash_ms: int | None = None,
    filter_debounce_ms: int | None = None,
    reauth_success_display_ms: int | None = None,
    longpress_ms: int | None = None,
    longpress_move_px: int | None = None,
    zombie_strikes: int | None = None,
    git_short: str = "",
    session_view_poll_seconds: int | None = None,
    session_view: bool | None = None,
    session_view_requires_login: bool | None = None,
    session_changes: bool | None = None,
    session_upload: bool | None = None,
    upload_max_bytes: int | None = None,
) -> str:
    """Serve-time substitution of version + configured intervals into the page."""
    poll = cfg.DEFAULTS["dashboard_poll_seconds"] if poll_seconds is None else poll_seconds
    vchk = cfg.DEFAULTS["version_check_seconds"] if version_check_seconds is None else version_check_seconds
    confirm_arm = (
        cfg.DEFAULTS["confirm_arm_seconds"] if confirm_arm_seconds is None else confirm_arm_seconds
    )
    notice = cfg.DEFAULTS["notice_seconds"] if notice_seconds is None else notice_seconds
    reload_delay = (
        cfg.DEFAULTS["reload_delay_ms"] if reload_delay_ms is None else reload_delay_ms
    )
    diag_err_cap = (
        cfg.DEFAULTS["diag_error_display_cap"]
        if diag_error_display_cap is None
        else diag_error_display_cap
    )
    flash = cfg.DEFAULTS["flash_ms"] if flash_ms is None else flash_ms
    debounce = (
        cfg.DEFAULTS["filter_debounce_ms"] if filter_debounce_ms is None else filter_debounce_ms
    )
    reauth_success = (
        cfg.DEFAULTS["reauth_success_display_ms"]
        if reauth_success_display_ms is None
        else reauth_success_display_ms
    )
    longpress = (
        cfg.DEFAULTS["longpress_ms"] if longpress_ms is None else longpress_ms
    )
    longpress_px = (
        cfg.DEFAULTS["longpress_move_px"] if longpress_move_px is None else longpress_move_px
    )
    strikes_max = cfg.DEFAULTS["zombie_strikes"] if zombie_strikes is None else zombie_strikes
    view_poll = (
        cfg.DEFAULTS["session_view_poll_seconds"]
        if session_view_poll_seconds is None
        else session_view_poll_seconds
    )
    view_on = cfg.DEFAULTS["session_view"] if session_view is None else session_view
    view_login = (
        cfg.DEFAULTS["session_view_requires_login"]
        if session_view_requires_login is None
        else session_view_requires_login
    )
    changes_on = cfg.DEFAULTS["session_changes"] if session_changes is None else session_changes
    upload_on = cfg.DEFAULTS["session_upload"] if session_upload is None else session_upload
    upload_max = cfg.DEFAULTS["upload_max_bytes"] if upload_max_bytes is None else upload_max_bytes
    return (
        load_page()
        .replace(_VERSION_PLACEHOLDER, str(version))
        .replace(_POLL_PLACEHOLDER, str(int(poll) * 1000))
        .replace(_VERSION_MS_PLACEHOLDER, str(int(vchk) * 1000))
        .replace(_CONFIRM_ARM_MS_PLACEHOLDER, str(int(confirm_arm) * 1000))
        .replace(_NOTICE_MS_PLACEHOLDER, str(int(notice) * 1000))
        .replace(_RELOAD_DELAY_MS_PLACEHOLDER, str(int(reload_delay)))
        .replace(_DIAG_ERR_CAP_PLACEHOLDER, str(int(diag_err_cap)))
        .replace(_FLASH_MS_PLACEHOLDER, str(int(flash)))
        .replace(_ZOMBIE_STRIKES_PLACEHOLDER, str(int(strikes_max)))
        .replace(_FILTER_DEBOUNCE_MS_PLACEHOLDER, str(int(debounce)))
        .replace(_REAUTH_SUCCESS_MS_PLACEHOLDER, str(int(reauth_success)))
        .replace(_LONGPRESS_MS_PLACEHOLDER, str(int(longpress)))
        .replace(_LONGPRESS_MOVE_PX_PLACEHOLDER, str(int(longpress_px)))
        .replace(_GIT_SHORT_PLACEHOLDER, git_short)
        .replace(_SESSION_VIEW_POLL_MS_PLACEHOLDER, str(int(view_poll) * 1000))
        .replace(_SESSION_VIEW_PLACEHOLDER, "true" if view_on else "false")
        .replace(_SESSION_VIEW_REQUIRES_LOGIN_PLACEHOLDER, "true" if view_login else "false")
        .replace(_SESSION_CHANGES_PLACEHOLDER, "true" if changes_on else "false")
        .replace(_SESSION_UPLOAD_PLACEHOLDER, "true" if upload_on else "false")
        .replace(_UPLOAD_MAX_BYTES_PLACEHOLDER, str(int(upload_max)))
    )


def extract_scripts(html: str) -> list[str]:
    """Return the body of every <script> block (for the node --check gate)."""
    return [m.group(1) for m in _SCRIPT_RE.finditer(html)]


def _resp(status: int, content_type: str, body: bytes) -> Response:
    return Response(
        status,
        {"Content-Type": content_type, "Cache-Control": "no-store"},
        body,
    )


def _header(headers: Mapping[str, str], name: str) -> str:
    lname = name.lower()
    for key, value in headers.items():
        if key.lower() == lname:
            return value
    return ""


def _parse_cookie(cookie_header: str, name: str) -> str:
    """Extract a named cookie value from a Cookie header. '' if absent."""
    for part in cookie_header.split(";"):
        part = part.strip()
        if part.startswith(f"{name}="):
            return part[len(name) + 1:]
    return ""


# Auth gate (spec 2026-08-26): the paths a browser must reach *before* it can
# possibly have a session cookie — the login page's own static assets, plus
# the version probe the page's self-heal poll needs even while logged out.
_AUTH_EXEMPT_GET = frozenset({
    "/api/version", "/manifest.webmanifest", "/sw.js",
    "/icon-192.png", "/icon-512.png", "/apple-touch-icon.png",
})
_AUTH_EXEMPT_POST = frozenset({"/api/login"})

# Setup gate (spec 2026-08-26 revision, default-secure bootstrap): the
# UNDECIDED state's exempt POST set is the login exemption above PLUS
# /api/dashboard-auth itself — that's the one endpoint an unauthenticated
# first visitor must be able to reach to either set a passphrase or opt
# out. The op-level restriction (only "enable"/"dismiss-bootstrap", never
# "change"/"disable") is enforced by the provider, not here — this gate
# only knows paths, not payloads.
_SETUP_EXEMPT_POST = _AUTH_EXEMPT_POST | {"/api/dashboard-auth"}


ACTIONS = ("reopen", "dismiss", "remove", "kick", "close", "untrack", "detmux", "untmux")

# Sid-keyed actions — a SEPARATE namespace/endpoint from the pid-keyed
# ACTIONS above (see POST /api/sid-action). "retrack" is C2; "adopt" (C3)
# journals a transcript crr never tracked (T-C discovery); "takeover" stops
# a still-live claude for that sid, then adopts (non-blocking on the web —
# see cli._web_takeover), giving `crr adopt --takeover` a dashboard button.
# "autokick-on"/"autokick-off" (spec 2026-08-07, Slice 3) pin ONE session's
# auto-kick opt-in/opt-out, keyed by sid (never pid — see settings.py's
# module docstring for why). Two explicit ops rather than one op carrying a
# bool value, matching every other op here: the shape stays "op + sid",
# nothing more to validate.
# "restore-host-crash-loop" (#147) puts a session the host-death cap parked
# back under the watchdog (ops.restore_host_crash_loop) — sid-keyed because
# a parked session lives only in the archive, with no journal pid.
SID_ACTIONS = ("retrack", "adopt", "takeover", "autokick-on", "autokick-off",
               "skip-permissions-on", "skip-permissions-off", "restore-host-crash-loop")


# The two things POST /api/pins does (crr.core.pins). An allowlist, like
# ACTIONS: the op is never reflected into a call.
PIN_OPS = ("pin", "unpin")

# What POST /api/saved-starts does (crr.core.saved_starts), and the exact
# keys each op's body carries besides "op" (`prompt` is optional on save).
# An allowlist, like ACTIONS. There is no "edit": an entry's folder and
# prompt never change after it is saved.
SAVED_START_OPS = ("save", "delete", "run", "schedule", "unschedule")
_SAVED_START_EXPECTED = (
    'expected {"op": "save", "name": "<name>", "cwd": "<absolute path>"} '
    '(optionally with "prompt": "<text>"), {"op": "delete"|"run"|"unschedule", '
    '"id": "<id>"}, or {"op": "schedule", "id": "<id>", "run_at": "<ISO-8601 '
    'date and time with a UTC offset>"}')


def _saved_start_fields(data: Any) -> dict[str, str] | None:
    """The fields of a well-formed POST /api/saved-starts body (everything
    but "op"), or None when the body is not exactly one op's shape. A save
    always comes back with a "prompt": "" when the body had none or a blank
    one."""
    if not isinstance(data, dict):
        return None
    op = data.get("op")
    if not isinstance(op, str) or op not in SAVED_START_OPS:
        return None
    keys = set(data) - {"op"}
    if op == "save":
        if not {"name", "cwd"} <= keys <= {"name", "cwd", "prompt"}:
            return None
        name, cwd, prompt = data["name"], data["cwd"], data.get("prompt", "")
        if not isinstance(name, str) or not name or not isinstance(cwd, str) or not cwd \
                or not isinstance(prompt, str):
            return None
        return {"name": name, "cwd": cwd, "prompt": prompt if prompt.strip() else ""}
    if keys != ({"id", "run_at"} if op == "schedule" else {"id"}):
        return None
    if not contracts.valid_session_id(data["id"]):
        return None
    if op == "schedule":
        if not isinstance(data["run_at"], str) or not data["run_at"]:
            return None
        return {"id": data["id"], "run_at": data["run_at"]}
    return {"id": data["id"]}


# Rows per page in the dashboard's discoverable modal (see crr.core.config's
# `discoverable_page_size` — that DEFAULTS entry is the injectable prior;
# this constant only supplies the fallback for the query-param parse below).
DISCOVERABLE_PAGE = cfg.DEFAULTS["discoverable_page_size"]


def _positive_int(raw: str, default: int) -> int:
    """Parse a non-negative int from a query param, falling back on junk.

    A browse surface must not 400 because a hand-edited URL had
    ``offset=-5`` or ``limit=abc``; it degrades to the default instead.
    """
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return value if value >= 0 else default


# A journal pid in a query string: ASCII digits only (``str.isdigit`` and
# ``int()`` both accept other scripts' digits), no sign, no leading zero, and
# short enough to be a pid.
_PID_RE = re.compile(r"[1-9][0-9]{0,11}")


def _query_pid(params: Mapping[str, list[str]]) -> int | None:
    """The ``pid`` query parameter as a positive int, or None if it is not
    one. Unlike the paging parameters there is no default to fall back to:
    a view of "some session" is not a thing."""
    raw = params.get("pid", [""])[0]
    return int(raw) if _PID_RE.fullmatch(raw) else None


def _plain(status: int, text: str) -> Response:
    return _resp(status, "text/plain; charset=utf-8", text.encode("utf-8"))


def _json(status: int, obj: Any) -> Response:
    return _resp(status, "application/json", json.dumps(obj, ensure_ascii=False).encode("utf-8"))


def _upload_result(ok: bool, message: str, path: str | None = None,
                   name: str | None = None, nbytes: int | None = None) -> dict:
    """The stamped reply of /api/upload. A refusal never names a file,
    whatever the provider handed back."""
    return {
        "contract": contracts.UPLOAD_RESULT_CONTRACT_VERSION,
        "ok": bool(ok),
        "message": str(message),
        "path": path if ok else None,
        "name": name if ok else None,
        "bytes": nbytes if ok else None,
    }


def _view_login_required() -> Response:
    """The answer to a read of a session (pane, chat, changes) from a
    request the dashboard login did not accept, while
    `session_view_requires_login` is on. 403, not 401: a 401 tells the page
    "log in again" and it reloads; here there is no login to go to until
    one is set up, and the message says so."""
    return _json(403, {"error": "login-required", "message": pane.VIEW_LOGIN_REQUIRED})


# --- request bodies ---------------------------------------------------------
# The socket layer (crr.cli) reads a request's body; these three functions
# are what it asks first, so the rules live here with the routes.

_CONTENT_LENGTH_RE = re.compile(r"[0-9]{1,40}")
_UPLOAD_PATH = "/api/upload"


def content_length(headers: Mapping[str, str]) -> int | None:
    """The request's Content-Length: an int, None when the header is
    absent, ValueError when it is there and is not a plain run of ASCII
    digits (``int()`` alone would accept "+5", " 5" and other scripts'
    digits)."""
    found: int | None = None
    for key, value in headers.items():
        if key.lower() != "content-length":
            continue
        if not isinstance(value, str) or not _CONTENT_LENGTH_RE.fullmatch(value):
            raise ValueError("invalid Content-Length")
        if found is not None and int(value) != found:
            # Two lengths that disagree: there is no right one to believe.
            raise ValueError("conflicting Content-Length headers")
        found = int(value)
    return found


def reads_own_body(method: str, path: str) -> bool:
    """True for the one route whose body the socket layer must NOT read
    before calling ``handle_request``: an upload is large, so its route
    asks for it (``body_reader``) only after every other check has passed."""
    return method == "POST" and path == _UPLOAD_PATH


def body_refusal(headers: Mapping[str, str], max_bytes: int) -> Response | None:
    """Why the body of any OTHER request must not be read, or None.

    Every other body is a small JSON object. One that declares more than
    ``max_bytes`` (`request_body_max_bytes`) is refused from its
    Content-Length, unread; so is a Content-Length that is not a number.
    """
    try:
        length = content_length(headers)
    except ValueError:
        return _plain(400, "invalid Content-Length")
    if length is not None and length > max_bytes:
        return _plain(413, f"request body is {length} bytes; the limit is {max_bytes} "
                           "(request_body_max_bytes)")
    return None


def _folder_result(ok: bool, message: str, path: str | None) -> dict:
    """The stamped reply of the endpoints that make a folder (/api/mkdir,
    /api/clone). A refusal never names a folder, whatever the provider
    handed back."""
    return {
        "contract": contracts.FOLDER_RESULT_CONTRACT_VERSION,
        "ok": bool(ok),
        "message": str(message),
        "path": path if ok else None,
    }


def _action_result(ok: bool, message: str, degraded: bool) -> dict:
    """The stamped envelope both action endpoints return (#55).

    Built in ONE place so the two handlers cannot drift, and stamped with
    its contract version so a future widening has something to bump — the
    gap that let #49 change this shape silently.
    """
    return {
        "contract": contracts.ACTION_CONTRACT_VERSION,
        "ok": bool(ok),
        "message": str(message),
        "degraded": bool(degraded),
    }


def handle_request(
    method: str,
    path: str,
    headers: Mapping[str, str],
    body: bytes = b"",
    *,
    sessions_provider: Callable[[], dict[str, Any]],
    action_provider: Callable[[str, int], tuple[bool, str, bool]] | None = None,
    diagnostics_provider: Callable[[], dict[str, Any]] | None = None,
    untracked_provider: Callable[[str, int, int], dict[str, Any]] | None = None,
    host_crash_loop_provider: Callable[[str, int, int], dict[str, Any]] | None = None,
    discoverable_provider: Callable[[str, int, int], dict[str, Any]] | None = None,
    sid_action_provider: Callable[[str, str], tuple[bool, str, bool]] | None = None,
    recall_provider: Callable[[str, str | None], dict] | None = None,
    exclusions_provider: Callable[[], dict[str, Any]] | None = None,
    exclusions_writer: Callable[[Any], dict[str, Any]] | None = None,
    settings_provider: Callable[[], dict[str, Any]] | None = None,
    settings_writer: Callable[[Any], dict[str, Any]] | None = None,
    qr_svg_provider: Callable[[], str | None] | None = None,
    machines_provider: Callable[[], dict[str, Any]] | None = None,
    reauth_provider: Callable[[], tuple[bool, str, bool]] | None = None,
    reauth_code_provider: Callable[[str], tuple[bool, str, bool]] | None = None,
    tunnel_provider_fn: Callable[[], dict[str, Any]] | None = None,
    tunnel_writer: Callable[[Any], dict[str, Any]] | None = None,
    tunnel_action_provider: Callable[[str], dict[str, Any]] | None = None,
    dirs_provider: Callable[[str, bool], dict[str, Any]] | None = None,
    new_session_provider: Callable[[str, str | None], tuple[bool, str, bool]] | None = None,
    mkdir_provider: Callable[[str, str], tuple[bool, str, str | None]] | None = None,
    pins_provider: Callable[[str, str], tuple[bool, str, bool]] | None = None,
    clone_provider: Callable[[str, str, str | None], tuple[bool, str, str | None]] | None = None,
    saved_starts_provider: Callable[[bool], dict[str, Any]] | None = None,
    saved_start_action_provider: (
        Callable[[str, Mapping[str, str], bool], tuple[bool, str, bool, bool]] | None
    ) = None,
    pane_provider: Callable[[int], dict[str, Any]] | None = None,
    pane_input_provider: (
        Callable[[int, str | None, str | None, str | None], tuple[bool, str]] | None
    ) = None,
    pane_choice_provider: (
        Callable[[int, str, str, str | None], tuple[bool, str]] | None
    ) = None,
    chat_provider: Callable[[int, str | None, str | None], dict[str, Any]] | None = None,
    changes_provider: Callable[[int], dict[str, Any]] | None = None,
    upload_provider: (
        Callable[[int, str, bytes], tuple[bool, str, str | None, str | None, int | None]] | None
    ) = None,
    body_reader: Callable[[int], bytes | None] | None = None,
    auth_enabled: bool = False,
    auth_check: Callable[[str], bool] | None = None,
    setup_mode: bool = False,
    login_provider: Callable[[str], tuple[bool, str, dict[str, str]]] | None = None,
    logout_provider: Callable[[], dict[str, str]] | None = None,
    dashboard_auth_provider: Callable[[dict], tuple[bool, str]] | None = None,
    bootstrap_state: dict[str, Any] | None = None,
    allowed_hosts: set[str],
    allowed_suffixes: tuple[str, ...],
    query: str = "",
    page_version: int = PAGE_VERSION,
    poll_seconds: int | None = None,
    version_check_seconds: int | None = None,
    confirm_arm_seconds: int | None = None,
    notice_seconds: int | None = None,
    reload_delay_ms: int | None = None,
    diag_error_display_cap: int | None = None,
    flash_ms: int | None = None,
    filter_debounce_ms: int | None = None,
    reauth_success_display_ms: int | None = None,
    longpress_ms: int | None = None,
    longpress_move_px: int | None = None,
    zombie_strikes: int | None = None,
    git_short: str = "",
    session_view_poll_seconds: int | None = None,
    session_view: bool | None = None,
    session_view_requires_login: bool | None = None,
    session_changes: bool | None = None,
    session_upload: bool | None = None,
    upload_max_bytes: int | None = None,
) -> Response:
    # Host allowlist first — before any routing or work (DNS-rebinding defense).
    if not host_allowed(_header(headers, "Host"), allowed_hosts, allowed_suffixes):
        return _plain(403, "forbidden")

    # Auth gate (spec 2026-08-26, default-secure bootstrap revision): two
    # mutually-exclusive gated modes, checked in this order so CORRUPT
    # always wins (the CLI wiring folds is_corrupt() into auth_enabled, so
    # a corrupt store always takes the ENABLED branch below, never the
    # setup one — see cli.py's auth_enabled_fn/setup_mode_fn). Placed after
    # the host allowlist (that gate always wins) but before all routing, so
    # no branch below ever runs unauthenticated.
    #
    # `authenticated` is the fact the login-only routes below ask for (typing
    # into a session, a first prompt, cloning): THIS request carried a session
    # cookie that the ENABLED login accepted. It is set in exactly one place,
    # after that check, so it cannot be true while the login is off, pending,
    # dismissed or corrupt (a corrupt store's auth_check never succeeds), and
    # it is read from the same answer that let the request through, never
    # from a second look at the store that could disagree with the first.
    authenticated = False
    if auth_enabled and auth_check is not None:
        # ENABLED (or CORRUPT, which is ENABLED with an auth_check that can
        # never succeed): every request except the exemptions above must
        # carry a valid session cookie.
        exempt = (
            (method == "GET" and path in _AUTH_EXEMPT_GET)
            or (method == "POST" and path in _AUTH_EXEMPT_POST)
        )
        if not exempt:
            cookie_val = _parse_cookie(_header(headers, "Cookie"), dashboard_auth.COOKIE_NAME)
            if not cookie_val or not auth_check(cookie_val):
                if method == "GET" and path == "/":
                    page = dashboard_auth.login_page()
                    return _resp(200, "text/html; charset=utf-8", page.encode("utf-8"))
                return _json(401, {"error": "unauthorized"})
            authenticated = True
    elif setup_mode:
        # UNDECIDED: a fresh install (or one where the prompt was never
        # resolved) serves a blocking setup page instead of the dashboard —
        # no dashboard content, no API access — until the visitor either
        # enables login or explicitly opts out. /api/dashboard-auth is
        # reachable unauthenticated here ONLY (the provider enforces that
        # only "enable"/"dismiss-bootstrap" are accepted; "change"/"disable"
        # are rejected explicitly). /api/login stays exempt too, but with
        # nothing configured yet it resolves to a "login not configured"
        # failure rather than a passphrase check.
        exempt = (
            (method == "GET" and path in _AUTH_EXEMPT_GET)
            or (method == "POST" and path in _SETUP_EXEMPT_POST)
        )
        if not exempt:
            if method == "GET" and path == "/":
                page = dashboard_auth.setup_page()
                return _resp(200, "text/html; charset=utf-8", page.encode("utf-8"))
            return _json(401, {"error": "unauthorized"})

    # Reading a session (its pane, its conversation, what changed in its
    # folder) needs more than reaching the dashboard: unless
    # `session_view_requires_login` is switched off, THIS request must have
    # passed the enabled login's cookie check. None means "not said", which
    # is the configured default (true), so a caller that forgets to pass it
    # gets the gate, not the hole. Past this point `may_read` False can
    # only mean the login is off or was dismissed: a missing or bad cookie
    # on an enabled login was already answered 401 above.
    read_needs_login = (
        cfg.DEFAULTS["session_view_requires_login"]
        if session_view_requires_login is None
        else session_view_requires_login
    )
    may_read = authenticated or not read_needs_login

    if method == "GET":
        if path == "/":
            page = render_page(
                page_version, poll_seconds=poll_seconds, version_check_seconds=version_check_seconds,
                confirm_arm_seconds=confirm_arm_seconds, notice_seconds=notice_seconds,
                reload_delay_ms=reload_delay_ms, diag_error_display_cap=diag_error_display_cap,
                flash_ms=flash_ms, zombie_strikes=zombie_strikes,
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
            return _resp(200, "text/html; charset=utf-8", page.encode("utf-8"))
        if path == "/api/sessions":
            payload = sessions_provider()
            if bootstrap_state is not None:
                payload = {**payload, **bootstrap_state}
            return _json(200, payload)
        if path == "/api/version":
            return _json(200, {"version": page_version})
        if path == "/api/diagnostics":
            # Lazy: computed only when the panel is opened, never on the poll.
            if diagnostics_provider is None:
                return _plain(404, "not found")
            return _json(200, diagnostics_provider())
        if path == "/api/untracked":
            # Lazy, like diagnostics: computed only when the panel is
            # opened, never on the poll path.
            if untracked_provider is None:
                return _plain(404, "not found")
            # Paged + filtered exactly like /api/discoverable (same modal, so
            # the same contract) — see that branch for the param handling.
            params = parse_qs(query)
            unt_q = (params.get("q", [""])[0]).strip()
            offset = _positive_int(params.get("offset", [""])[0], 0)
            limit = _positive_int(params.get("limit", [""])[0], DISCOVERABLE_PAGE) or DISCOVERABLE_PAGE
            return _json(200, untracked_provider(unt_q, offset, limit))
        if path == "/api/host-crash-loop":
            # Lazy + paged exactly like /api/untracked (#147): the sessions
            # the host-death cap parked, shown only when the panel opens.
            if host_crash_loop_provider is None:
                return _plain(404, "not found")
            params = parse_qs(query)
            hcl_q = (params.get("q", [""])[0]).strip()
            offset = _positive_int(params.get("offset", [""])[0], 0)
            limit = _positive_int(params.get("limit", [""])[0], DISCOVERABLE_PAGE) or DISCOVERABLE_PAGE
            return _json(200, host_crash_loop_provider(hcl_q, offset, limit))
        if path == "/api/discoverable":
            # Lazy (T-C): the untracked-transcript scan reads transcript
            # content per candidate — never on the poll path, only when the
            # dashboard's "Discoverable" panel is opened. Shape: the paged
            # payload whose rows carry contracts.DISCOVERABLE_ROW_KEYS.
            if discoverable_provider is None:
                return _plain(404, "not found")
            # Paged + filtered server-side: enriching every untracked
            # transcript to render one page cost ~10s on a machine with a few
            # thousand of them. Junk/absent paging params fall back to the
            # defaults rather than erroring — this is a browse surface, and a
            # 400 here would just blank the panel.
            params = parse_qs(query)
            disc_q = (params.get("q", [""])[0]).strip()
            offset = _positive_int(params.get("offset", [""])[0], 0)
            limit = _positive_int(params.get("limit", [""])[0], DISCOVERABLE_PAGE) or DISCOVERABLE_PAGE
            return _json(200, discoverable_provider(disc_q, offset, limit))
        if path == "/api/recall":
            # Lazy GET (never the poll path): transcript search. The query
            # string is parsed here (the composition root passes it in as
            # `query`, keeping this handler a pure function). Guards mirror
            # `crr recall`: a missing/empty/whitespace `q` is rejected (an
            # empty substring matches every turn), and `sid` — when given —
            # must be a real UUID before it reaches find_transcript's glob.
            if recall_provider is None:
                return _plain(404, "not found")
            params = parse_qs(query)
            q = (params.get("q", [""])[0]).strip()
            if not q:
                return _plain(400, "recall: query (q) required")
            sid_vals = params.get("sid")
            sid = sid_vals[0] if sid_vals else None
            if sid is not None and not contracts.valid_session_id(sid):
                return _plain(400, "recall: invalid session id")
            return _json(200, recall_provider(q, sid))
        if path == "/api/exclusions":
            # Admin read: which directories discovery skips, split by owner
            # (config.toml baseline vs dashboard-managed) so the UI can show
            # the user which ones it is allowed to edit.
            if exclusions_provider is None:
                return _plain(404, "not found")
            return _json(200, exclusions_provider())
        if path == "/api/settings":
            # The Settings modal's global auto-kick row (spec 2026-08-07,
            # Slice 3): the dashboard's stored override (nullable — None
            # means "unset, fall back to config"), the resolved effective
            # value, config.toml's own default, and whether the settings
            # file itself is unreadable — that last one matters because a
            # degraded file means the watchdog auto-kicks NOTHING regardless
            # of what this toggle shows (fail-closed, Slice 2), and the user
            # needs to see why from the phone. Shape is the provider's call;
            # see cli._cmd_web's settings_provider for the concrete keys.
            if settings_provider is None:
                return _plain(404, "not found")
            return _json(200, settings_provider())
        if path == "/api/tunnel":
            # Lazy like /api/machines: real subprocess probes (unit state,
            # serve status) — fetched only when the Settings modal opens,
            # never on the poll path.
            if tunnel_provider_fn is None:
                return _plain(404, "not found")
            return _json(200, tunnel_provider_fn())
        if path == "/qr.svg":
            # Lazy, like diagnostics: the tailscale status/serve calls are
            # real subprocess round-trips, so this is never on the poll
            # path — only fetched when the dashboard's "Add a device"
            # affordance is opened. 404 (rather than an error) both when
            # there's no provider wired (e.g. tests) and when the provider
            # itself has nothing to offer (serve isn't live yet) — the
            # image tag degrades the same way either case.
            if qr_svg_provider is None:
                return _plain(404, "not found")
            svg = qr_svg_provider()
            if svg is None:
                return _plain(404, "not found")
            return _resp(200, "image/svg+xml", svg.encode("utf-8"))
        if path == "/api/machines":
            # Lazy, like diagnostics/qr.svg: the tailscale status call is a
            # real subprocess round-trip, so this only runs when the
            # launcher panel is opened, never on the poll path.
            if machines_provider is None:
                return _plain(404, "not found")
            return _json(200, machines_provider())
        if path == "/api/dirs":
            # The "New session" folder picker's listing (crr.core.new_session).
            # Lazy: a filesystem read, fetched only while the picker is open,
            # never on the poll path. No provider means the surface is off
            # (`new_session = false`) and the listing does not exist — 404,
            # like every other unwired panel. A missing `path` is the
            # provider's cue to start from the home directory; a bad one is
            # the provider's PathError, whose status and message are safe to
            # return as they are (never an OS error string).
            if dirs_provider is None:
                return _plain(404, "not found")
            params = parse_qs(query)
            raw_path = params.get("path", [""])[0]
            show_hidden = params.get("hidden", [""])[0] == "1"
            try:
                return _json(200, dirs_provider(raw_path, show_hidden))
            except new_session.PathError as exc:
                return _plain(exc.status, str(exc))
        if path == "/api/saved-starts":
            # The saved starts list (crr.core.saved_starts). Lazy: fetched
            # while its panel is open, never on the poll path. No provider
            # means New session is off (`new_session = false`) and so is
            # this: 404. The provider is told whether THIS request is
            # logged in, because the prompt text of saved entries is for a
            # logged-in request only; to any other it says just that a
            # prompt exists.
            if saved_starts_provider is None:
                return _plain(404, "not found")
            return _json(200, saved_starts_provider(authenticated))
        if path == "/api/pane":
            # The Terminal view's read (crr.core.pane): the text of the tmux
            # pane behind one journal entry. Lazy: a tmux round trip, fetched
            # only while a view is open, never on the poll path. No provider
            # means the surface is off (`session_view = false`): 404, like
            # every other unwired panel.
            # The ONLY thing taken from the request is the pid, as an int.
            # Which tmux session that is comes from crr's own journal; no
            # parameter can name one.
            if pane_provider is None:
                return _plain(404, "not found")
            if not may_read:
                return _view_login_required()
            pid = _query_pid(parse_qs(query))
            if pid is None:
                return _plain(400, "pane: pid must be a positive integer")
            return _json(200, pane_provider(pid))
        if path == "/api/chat":
            # The Chat view's read (crr.core.chat): one page of the
            # conversation in the session's transcript. Lazy like /api/pane,
            # and off with it (no provider: 404).
            # From the request: the pid, as an int, and at most one cursor.
            # `after=<cursor>` is "what was written since", `before=<cursor>`
            # is "the page before this one"; neither is the newest page. A
            # cursor is an opaque string the provider checks against the
            # file (it can only ever select an offset inside the transcript
            # the JOURNAL names for this pid); one that does not parse or no
            # longer fits gets the newest page with `reset`, not an error,
            # so a page left open across a restart heals itself.
            if chat_provider is None:
                return _plain(404, "not found")
            if not may_read:
                return _view_login_required()
            params = parse_qs(query)
            pid = _query_pid(params)
            if pid is None:
                return _plain(400, "chat: pid must be a positive integer")
            after = params.get("after", [None])[0]
            before = params.get("before", [None])[0]
            if after is not None and before is not None:
                return _plain(400, "chat: give after or before, not both")
            return _json(200, chat_provider(pid, after, before))
        if path == "/api/changes":
            # The "what changed" view (crr.core.changes): git's answer about
            # the folder one journaled session runs in. Read-only and lazy:
            # several git commands, fetched only when the view is opened.
            # No provider means the surface is off (`session_changes =
            # false` or `session_view = false`): 404.
            # The ONLY thing taken from the request is the pid, as an int.
            # The folder is the one crr's journal records for it; no
            # parameter can name a path, a revision or a git option.
            if changes_provider is None:
                return _plain(404, "not found")
            if not may_read:
                return _view_login_required()
            pid = _query_pid(parse_qs(query))
            if pid is None:
                return _plain(400, "changes: pid must be a positive integer")
            return _json(200, changes_provider(pid))
        if path == "/manifest.webmanifest":
            # Web app manifest: install prompt metadata (name, icons,
            # standalone display). Pure/static — no provider needed.
            return _resp(200, "application/manifest+json",
                         pwa.manifest_json().encode("utf-8"))
        if path == "/sw.js":
            # Service worker: must be served as text/javascript (not
            # application/javascript) for browsers that are strict about
            # the SW registration content-type check.
            return _resp(200, "text/javascript",
                         pwa.SERVICE_WORKER_JS.encode("utf-8"))
        if path == "/icon-192.png":
            return _resp(200, "image/png", pwa.make_icon_png(192))
        if path == "/icon-512.png":
            return _resp(200, "image/png", pwa.make_icon_png(512))
        if path == "/apple-touch-icon.png":
            return _resp(200, "image/png", pwa.make_icon_png(180))
        return _plain(404, "not found")

    if method == "POST":
        if path == "/api/action":
            # Require a JSON body: the forced CORS preflight (plus zero CORS
            # headers) is what kills simple-request CSRF. Match the media
            # type tolerantly (clients append "; charset=utf-8").
            ctype = _header(headers, "Content-Type").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                return _plain(415, "content-type must be application/json")
            try:
                data = json.loads(body or b"")
            except (ValueError, TypeError):
                return _plain(400, "invalid JSON")
            op = data.get("op") if isinstance(data, dict) else None
            pid = data.get("pid") if isinstance(data, dict) else None
            # Strict validation: known op, and a real positive int pid (bool
            # is an int subclass — reject it). Left exactly as-is (C2): the
            # sid-keyed endpoint below is deliberately separate rather than
            # loosening this gate.
            if op not in ACTIONS or not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
                return _plain(400, "invalid op or pid")
            if action_provider is None:
                return _plain(503, "actions unavailable")
            ok, message, degraded = action_provider(op, pid)
            # degraded is NOT an error status: the op succeeded, so the fetch
            # guards in page.html must stay on the success path. Only the
            # notice styling changes ([user request, 2026-08-09]).
            return _json(200 if ok else 409, _action_result(ok, message, degraded))

        if path == "/api/exclusions":
            # Same CSRF posture as /api/action (host allowlist already ran;
            # JSON content-type gate; no CORS headers are ever emitted).
            # This one WRITES TO DISK, so the gate matters at least as much;
            # the writer owns validation/bounds and signals a bad list by
            # raising ValueError, which becomes a 400 with its message.
            ctype = _header(headers, "Content-Type").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                return _plain(415, "content-type must be application/json")
            try:
                data = json.loads(body or b"")
            except (ValueError, TypeError):
                return _plain(400, "invalid JSON")
            if not isinstance(data, dict) or not isinstance(data.get("dirs"), list):
                return _plain(400, "expected {\"dirs\": [...]}")
            if exclusions_writer is None:
                return _plain(503, "exclusions unavailable")
            try:
                return _json(200, exclusions_writer(data["dirs"]))
            except ValueError as exc:
                return _plain(400, str(exc))

        if path == "/api/settings":
            # Same CSRF posture as /api/exclusions (host allowlist already
            # ran; JSON content-type gate; no CORS headers are ever
            # emitted) — this one writes to disk too. The writer
            # (SettingsStore.write_global_autokick) owns the bool-or-None
            # validation and signals a rejection by raising ValueError,
            # which becomes a 400 carrying its message — same contract as
            # exclusions_writer.
            ctype = _header(headers, "Content-Type").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                return _plain(415, "content-type must be application/json")
            try:
                data = json.loads(body or b"")
            except (ValueError, TypeError):
                return _plain(400, "invalid JSON")
            if not isinstance(data, dict) or "autokick" not in data:
                return _plain(400, 'expected {"autokick": true|false|null}')
            if settings_writer is None:
                return _plain(503, "settings unavailable")
            try:
                return _json(200, settings_writer(data["autokick"]))
            except ValueError as exc:
                return _plain(400, str(exc))

        if path == "/api/tunnel":
            # Same CSRF posture as /api/settings (host allowlist already
            # ran; JSON content-type gate; no CORS headers are ever
            # emitted) — this one writes to disk too. Full-replace by
            # design (slice-1 ledger): the page always sends all three
            # fields. The writer (SettingsStore.write_tunnel) owns the
            # provider/value validation and signals a rejection by raising
            # ValueError, which becomes a 400 carrying its message — same
            # contract as settings_writer/exclusions_writer.
            ctype = _header(headers, "Content-Type").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                return _plain(415, "content-type must be application/json")
            try:
                data = json.loads(body or b"")
            except (ValueError, TypeError):
                return _plain(400, "invalid JSON")
            required = ("provider", "cloudflare_tunnel_name", "cloudflare_hostname")
            if not isinstance(data, dict) or set(data) != set(required):
                return _plain(400, 'expected {"provider", "cloudflare_tunnel_name", '
                                   '"cloudflare_hostname"} (each string or null)')
            if tunnel_writer is None:
                return _plain(503, "tunnel settings unavailable")
            try:
                return _json(200, tunnel_writer(data))
            except ValueError as exc:
                return _plain(400, str(exc))

        if path == "/api/tunnel-action":
            # Same CSRF posture as /api/tunnel (host allowlist already ran;
            # JSON content-type gate; no CORS headers are ever emitted).
            # Explicit up/down from the dashboard — a refused start/stop is
            # ok=False with the provider's message (a RESULT the modal
            # renders), never a 4xx/500; only transport/shape problems here
            # (bad content-type, bad JSON, unknown action) are 4xx, and they
            # are all rejected BEFORE the provider ever runs.
            ctype = _header(headers, "Content-Type").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                return _plain(415, "content-type must be application/json")
            try:
                data = json.loads(body or b"")
            except (ValueError, TypeError):
                return _plain(400, "invalid JSON")
            if not isinstance(data, dict) or data.get("action") not in ("up", "down"):
                return _plain(400, 'expected {"action": "up"|"down"}')
            if tunnel_action_provider is None:
                return _plain(503, "tunnel actions unavailable")
            return _json(200, tunnel_action_provider(data["action"]))

        if path == "/api/sid-action":
            # Same CSRF posture as /api/action (JSON content-type gate; the
            # host allowlist already ran above; no CORS headers are ever
            # emitted) — a separate route + validator so a sid-keyed op can
            # never be reached through the strict pid-keyed gate above.
            ctype = _header(headers, "Content-Type").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                return _plain(415, "content-type must be application/json")
            try:
                data = json.loads(body or b"")
            except (ValueError, TypeError):
                return _plain(400, "invalid JSON")
            op = data.get("op") if isinstance(data, dict) else None
            sid = data.get("sid") if isinstance(data, dict) else None
            if op not in SID_ACTIONS or not contracts.valid_session_id(sid):
                return _plain(400, "invalid op or sid")
            if sid_action_provider is None:
                return _plain(503, "actions unavailable")
            ok, message, degraded = sid_action_provider(op, sid)
            return _json(200 if ok else 409, _action_result(ok, message, degraded))

        if path == "/api/new-session":
            # Start a fresh claude in a chosen folder. Same CSRF posture as
            # /api/action (host allowlist already ran; JSON content-type
            # gate; no CORS headers are ever emitted). The body is EXACTLY
            # {"cwd": "<path>"}, or that plus {"prompt": "<text>"}: the
            # folder and claude's first message are the only things a caller
            # chooses. The command line, the session id and every flag are
            # crr's, so nothing here can carry an argv or switch a permission
            # mode (the provider refuses a prompt claude would read as an
            # option). The provider owns path and prompt validation and
            # reports a refusal as ok=False (409), in the same stamped
            # envelope the two action endpoints return.
            ctype = _header(headers, "Content-Type").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                return _plain(415, "content-type must be application/json")
            try:
                data = json.loads(body or b"")
            except (ValueError, TypeError):
                return _plain(400, "invalid JSON")
            cwd = data.get("cwd") if isinstance(data, dict) else None
            if not isinstance(data, dict) or not {"cwd"} <= set(data) <= {"cwd", "prompt"} \
                    or not isinstance(cwd, str) or not cwd \
                    or not isinstance(data.get("prompt", ""), str):
                return _plain(400, 'expected {"cwd": "<absolute path>"}, '
                                   'optionally with "prompt": "<text>"')
            if new_session_provider is None:
                return _plain(503, "new sessions unavailable")
            # A blank prompt is no prompt: the picker posts its text box as
            # it is.
            prompt = data.get("prompt") or ""
            prompt = prompt if prompt.strip() else None
            if prompt is not None and not authenticated:
                # A first prompt is typing into a session, so it needs what
                # session input needs: a request the dashboard login
                # accepted. Without one, anyone who can reach the page could
                # start claude with an instruction of their choosing. A
                # start with no prompt is unchanged. The refusal never
                # repeats the prompt.
                return _json(403, _action_result(
                    False,
                    "a first prompt needs the dashboard login: turn it on in "
                    "Settings (set a passphrase) and log in. You can still "
                    "start the session without a prompt.",
                    False))
            ok, message, degraded = new_session_provider(cwd, prompt)
            return _json(200 if ok else 409, _action_result(ok, message, degraded))

        if path == "/api/mkdir":
            # The folder picker's "New folder": one new directory inside a
            # folder that exists. Same CSRF posture as /api/new-session, and
            # off with it (no provider, 503). The body is EXACTLY
            # {"parent": "<path>", "name": "<name>"}: there is no switch for
            # creating missing parents, choosing a mode or replacing what is
            # there. The provider owns the path and name rules
            # (new_session.make_folder) and returns (ok, message, path); a
            # refusal is ok=False (409). The reply is the folder result,
            # which names the folder that was made.
            ctype = _header(headers, "Content-Type").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                return _plain(415, "content-type must be application/json")
            try:
                data = json.loads(body or b"")
            except (ValueError, TypeError):
                return _plain(400, "invalid JSON")
            if not isinstance(data, dict) or set(data) != {"parent", "name"} \
                    or not all(isinstance(data[k], str) and data[k] for k in ("parent", "name")):
                return _plain(400, 'expected {"parent": "<absolute path>", "name": "<folder name>"}')
            if mkdir_provider is None:
                return _plain(503, "new sessions unavailable")
            ok, message, made = mkdir_provider(data["parent"], data["name"])
            return _json(200 if ok else 409, _folder_result(ok, message, made))

        if path == "/api/clone":
            # Clone a repository into a new folder inside `parent`
            # (crr.core.clone). The body is {"parent", "url"} and,
            # optionally, "name": there is no field for a branch, a depth,
            # submodules or any other git option. Off with New session or
            # with `new_session_clone = false` (no provider, 503).
            #
            # This is the one picker endpoint that makes the host fetch
            # from an address the request chose, so it needs a LOGGED-IN
            # request: with the dashboard login pending or switched off,
            # `authenticated` is False and the answer is 403. The provider owns
            # every rule about the address, the name and the parent.
            ctype = _header(headers, "Content-Type").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                return _plain(415, "content-type must be application/json")
            try:
                data = json.loads(body or b"")
            except (ValueError, TypeError):
                return _plain(400, "invalid JSON")
            if not isinstance(data, dict) \
                    or not {"parent", "url"} <= set(data) <= {"parent", "url", "name"} \
                    or not all(isinstance(data[k], str) and data[k] for k in ("parent", "url")) \
                    or not isinstance(data.get("name", ""), str):
                return _plain(400, 'expected {"parent": "<absolute path>", '
                                   '"url": "<repository address>", "name": "<optional folder name>"}')
            if clone_provider is None:
                return _plain(503, "cloning unavailable")
            if not authenticated:
                return _json(403, _folder_result(
                    False,
                    "cloning a repository needs the dashboard login: turn it on in "
                    "Settings (set a passphrase) and log in.",
                    None))
            ok, message, made = clone_provider(data["parent"], data["url"],
                                               data.get("name") or None)
            return _json(200 if ok else 409, _folder_result(ok, message, made))

        if path == "/api/pins":
            # Pin or unpin a folder for the picker (crr.core.pins). Same
            # CSRF posture as /api/mkdir, and off with it (no provider,
            # 503). The body is EXACTLY {"op": "pin"|"unpin", "path":
            # "<path>"}: one folder at a time, so a request can never
            # replace the whole list. The provider owns the path rules and
            # reports a refusal as ok=False (409). The pins themselves come
            # back in GET /api/dirs (`pinned`).
            ctype = _header(headers, "Content-Type").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                return _plain(415, "content-type must be application/json")
            try:
                data = json.loads(body or b"")
            except (ValueError, TypeError):
                return _plain(400, "invalid JSON")
            if not isinstance(data, dict) or set(data) != {"op", "path"} \
                    or data["op"] not in PIN_OPS \
                    or not isinstance(data["path"], str) or not data["path"]:
                return _plain(400, 'expected {"op": "pin"|"unpin", "path": "<absolute path>"}')
            if pins_provider is None:
                return _plain(503, "new sessions unavailable")
            ok, message, degraded = pins_provider(data["op"], data["path"])
            return _json(200 if ok else 409, _action_result(ok, message, degraded))

        if path == "/api/saved-starts":
            # Save, delete, run, schedule or unschedule a saved start
            # (crr.core.saved_starts). Same CSRF posture as /api/new-session
            # (host allowlist already ran; JSON content-type gate; no CORS
            # headers are ever emitted), and off with it (no provider, 503).
            # The body is EXACTLY one op's keys: a caller chooses a name, a
            # folder, a prompt and a time, and `run` takes an id and nothing
            # else, so it can only start what was saved, where it was saved.
            #
            # A prompt and a schedule are instructions to an agent that
            # nobody will be watching, so they need what a first prompt
            # needs, a LOGGED-IN request (`authenticated`, set by the auth
            # gate above and nowhere else):
            #   save with a prompt -> refused here;
            #   schedule, always   -> refused here;
            #   run                -> only the store knows whether the entry
            #                         has a prompt, so the provider is told
            #                         `authenticated` and refuses (its
            #                         fourth answer, "needs login", is the
            #                         403).
            # The two checks made here cannot be skipped by wiring a
            # different provider. Every other refusal is ok=False (409).
            ctype = _header(headers, "Content-Type").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                return _plain(415, "content-type must be application/json")
            try:
                data = json.loads(body or b"")
            except (ValueError, TypeError):
                return _plain(400, "invalid JSON")
            fields = _saved_start_fields(data)
            if fields is None:
                return _plain(400, _SAVED_START_EXPECTED)
            op = data["op"]
            if saved_start_action_provider is None:
                return _plain(503, "saved starts unavailable")
            if not authenticated:
                # Neither refusal repeats the prompt.
                if op == "save" and fields["prompt"]:
                    return _json(403, _action_result(False, saved_starts.LOGIN_SAVE, False))
                if op == "schedule":
                    return _json(403, _action_result(False, saved_starts.LOGIN_SCHEDULE, False))
            ok, message, degraded, needs_login = saved_start_action_provider(
                op, fields, authenticated)
            status = 200 if ok else 403 if needs_login else 409
            return _json(status, _action_result(ok, message, degraded))

        if path == "/api/pane-input":
            # Type into a tmux-held session's pane (crr.core.pane): the one
            # route that puts keystrokes into a running claude. Same CSRF
            # posture as /api/action (host allowlist already ran; JSON
            # content-type gate; no CORS headers are ever emitted), plus a
            # gate no other route has:
            #
            # THE DASHBOARD LOGIN MUST BE ENABLED, and this request must
            # have passed its cookie check (`authenticated`, set by the auth
            # gate above and nowhere else). A dashboard opened without a
            # login — the setup prompt dismissed, or the login disabled —
            # can read a pane but never type into one. The provider checks
            # the login store again itself; this is the check that cannot be
            # skipped by wiring a different provider.
            ctype = _header(headers, "Content-Type").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                return _plain(415, "content-type must be application/json")
            if pane_input_provider is None:
                return _plain(503, "session input unavailable")
            if not authenticated:
                _state, why = pane.input_policy(input_enabled=True, login_enabled=False)
                return _json(403, _action_result(False, why, False))
            try:
                data = json.loads(body or b"")
            except (ValueError, TypeError):
                return _plain(400, "invalid JSON")
            # The body is EXACTLY {"pid": N} plus "text" and/or "key", and
            # optionally "sid". pid picks a journal entry and is the only
            # thing that selects a session: the tmux target is the name crr
            # journaled for it, so no field here can be one. "key" is a NAME
            # looked up in pane.KEYS (the provider sends the mapped tmux
            # key, never this string). "sid" is a check, never a target: the
            # conversation the page believes it is typing into.
            #
            # Or, INSTEAD of "text"/"key", a "choice": {"send": "<digit>",
            # "digest": "<hex>"}: one of the numbered options /api/pane
            # offered, with that payload's `choices_digest`. Never both: a
            # choice is answered by its digit alone.
            if not isinstance(data, dict) \
                    or not set(data) <= {"pid", "text", "key", "sid", "choice"}:
                return _plain(400, 'expected {"pid": N, "text": "..."} and/or "key", '
                                   'or {"pid": N, "choice": {"send", "digest"}}, '
                                   'optionally "sid"')
            pid = data.get("pid")
            if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
                return _plain(400, "pid must be a positive integer")
            if "choice" in data:
                if "text" in data or "key" in data:
                    return _plain(400, '"choice" cannot be combined with "text" or "key"')
                choice = data["choice"]
                if not isinstance(choice, dict) or set(choice) != {"send", "digest"}:
                    return _plain(400, 'expected "choice": {"send": "<digit>", '
                                       '"digest": "<from /api/pane>"}')
                send, digest = choice["send"], choice["digest"]
                if not isinstance(send, str) or send not in contracts.PANE_CHOICE_SENDS:
                    return _plain(400, "a choice sends one digit from 1 to 9")
                if not contracts.valid_choices_digest(digest):
                    return _plain(400, "invalid choice digest")
                sid = data.get("sid")
                if "sid" in data and not contracts.valid_session_id(sid):
                    return _plain(400, "invalid sid")
                if pane_choice_provider is None:
                    return _plain(503, "session input unavailable")
                # The provider captures the pane again NOW and types the
                # digit only if it still shows the prompt this digest names
                # (pane.send_choice): a tap must never land on a different
                # question than the one the person read.
                ok, message = pane_choice_provider(pid, send, digest, sid)
                return _json(200 if ok else 409, _action_result(ok, message, False))
            if "text" not in data and "key" not in data:
                return _plain(400, 'expected "text", "key", or both')
            text = key = sid = None
            if "text" in data:
                text = data["text"]
                # Length is the provider's check (it holds the configured
                # cap); everything else about the text is refused here.
                problem = pane.check_text(text, None)
                if problem is not None:
                    return _plain(400, problem)
            if "key" in data:
                key = data["key"]
                if not isinstance(key, str) or key not in pane.KEYS:
                    return _plain(400, "unknown key; the keys are " + ", ".join(pane.KEYS))
            if "sid" in data:
                sid = data["sid"]
                if not contracts.valid_session_id(sid):
                    return _plain(400, "invalid sid")
            ok, message = pane_input_provider(pid, text, key, sid)
            return _json(200 if ok else 409, _action_result(ok, message, False))

        if path == _UPLOAD_PATH:
            # Send a file into a session's folder (crr.core.upload). The
            # body is the raw file; `pid` and `name` are in the query string
            # (`name` percent-encoded). Nothing is typed into the session.
            # No provider means the surface is off (`session_upload = false`
            # or `session_view = false`): 404.
            #
            # CSRF: the other POST routes require `application/json`, which
            # a cross-site page cannot send without a preflight that crr
            # never answers (no CORS headers are ever emitted). This route
            # cannot take JSON, so it requires `application/octet-stream`,
            # which has the same property: the only content types a
            # cross-site form or a "simple" fetch can send are
            # form-urlencoded, multipart/form-data and text/plain, and all
            # three are refused here. Same posture, different media type.
            #
            # Like typing, it needs THE DASHBOARD LOGIN ENABLED and a
            # request that passed its cookie check (`authenticated`); the
            # provider checks the login store again.
            #
            # The order below matters: everything that can be decided from
            # the request line and headers is decided BEFORE the body is
            # asked for, so a request that is going to be refused does not
            # get to send (up to) `upload_max_bytes` first.
            if upload_provider is None:
                return _plain(404, "not found")
            ctype = _header(headers, "Content-Type").split(";", 1)[0].strip().lower()
            if ctype != "application/octet-stream":
                return _plain(415, "content-type must be application/octet-stream")
            if not authenticated:
                return _json(403, _upload_result(False, upload.LOGIN_REQUIRED))
            params = parse_qs(query)
            pid = _query_pid(params)
            if pid is None:
                return _plain(400, "upload: pid must be a positive integer")
            # The name is passed on as it was sent. What the file is really
            # called is upload.clean_name's decision, in the provider; no
            # name is refused here, so no name is trusted here either.
            name = params.get("name", [""])[0]
            if not name:
                return _plain(400, "upload: name is required")
            try:
                length = content_length(headers)
            except ValueError:
                return _plain(400, "invalid Content-Length")
            if length is None:
                return _plain(411, "upload: a Content-Length is required")
            if length == 0:
                return _plain(400, "upload: the file is empty")
            limit = (cfg.DEFAULTS["upload_max_bytes"] if upload_max_bytes is None
                     else upload_max_bytes)
            if length > limit:
                return _plain(413, f"upload: the file is {length} bytes; the limit is "
                                   f"{limit} (upload_max_bytes)")
            data = body_reader(length) if body_reader is not None else body
            if not isinstance(data, (bytes, bytearray)) or len(data) != length:
                # The connection ended, stalled or lied. A file crr cannot
                # vouch for the whole of is not written.
                return _plain(400, "upload: the file ended before its Content-Length; "
                                   "nothing was saved")
            ok, message, saved_path, saved_name, saved_bytes = upload_provider(
                pid, name, bytes(data))
            return _json(200 if ok else 409,
                         _upload_result(ok, message, saved_path, saved_name, saved_bytes))

        if path == "/api/reauth":
            # Same CSRF posture as /api/action — host allowlist already ran;
            # JSON content-type gate; no CORS headers are ever emitted.
            # NON-BLOCKING (spec 2026-08-21): the provider only spawns the
            # tmux pane running `claude auth login` and returns immediately —
            # the OAuth URL surfaces via `auth_reauth_url` on the NEXT
            # /api/sessions poll, not on this response, so this handler never
            # holds the socket open waiting for tmux/claude to print anything.
            ctype = _header(headers, "Content-Type").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                return _plain(415, "content-type must be application/json")
            if reauth_provider is None:
                return _plain(503, "reauth unavailable")
            ok, message, degraded = reauth_provider()
            return _json(200 if ok else 409, _action_result(ok, message, degraded))

        if path == "/api/reauth-code":
            # Same CSRF posture and NON-BLOCKING contract as /api/reauth: the
            # provider sends the code into the pane and returns immediately.
            # Success (credentials refreshed -> auth_state flips to "valid")
            # is detected on a LATER poll, never by this response.
            ctype = _header(headers, "Content-Type").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                return _plain(415, "content-type must be application/json")
            try:
                data = json.loads(body or b"")
            except (ValueError, TypeError):
                return _plain(400, "invalid JSON")
            code = data.get("code") if isinstance(data, dict) else None
            if not isinstance(code, str) or not code:
                return _plain(400, 'expected {"code": "<string>"}')
            if reauth_code_provider is None:
                return _plain(503, "reauth unavailable")
            ok, message, degraded = reauth_code_provider(code)
            return _json(200 if ok else 409, _action_result(ok, message, degraded))

        if path == "/api/login":
            # Same CSRF posture as /api/action — host allowlist already ran;
            # JSON content-type gate; no CORS headers are ever emitted. This
            # is also in _AUTH_EXEMPT_POST above, since a logged-out client
            # has no cookie to pass the gate with.
            ctype = _header(headers, "Content-Type").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                return _plain(415, "content-type must be application/json")
            try:
                data = json.loads(body or b"")
            except (ValueError, TypeError):
                return _plain(400, "invalid JSON")
            passphrase = data.get("passphrase") if isinstance(data, dict) else None
            if not isinstance(passphrase, str) or not passphrase:
                return _plain(400, 'expected {"passphrase": "<string>"}')
            if login_provider is None:
                return _plain(503, "login unavailable")
            ok, error, extra_headers = login_provider(passphrase)
            if ok:
                resp = _json(200, {"ok": True})
                return Response(resp.status, {**resp.headers, **extra_headers}, resp.body)
            return _json(401, {"error": error or "unauthorized"})

        if path == "/api/logout":
            # Same CSRF posture as /api/reauth — JSON content-type gate, no
            # body fields to validate. Reached only with a valid session
            # cookie (not in _AUTH_EXEMPT_POST) when auth is enabled.
            ctype = _header(headers, "Content-Type").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                return _plain(415, "content-type must be application/json")
            if logout_provider is None:
                return _plain(503, "logout unavailable")
            extra_headers = logout_provider()
            resp = _json(200, {"ok": True})
            return Response(resp.status, {**resp.headers, **extra_headers}, resp.body)

        if path == "/api/dashboard-auth":
            # Settings-modal login ops (enable/change/disable/dismiss-
            # bootstrap): same CSRF posture as /api/exclusions — JSON
            # content-type gate, writes to disk. The provider owns op
            # validation and signals a rejected op/payload by raising
            # ValueError, same contract as exclusions_writer/settings_writer.
            ctype = _header(headers, "Content-Type").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                return _plain(415, "content-type must be application/json")
            try:
                data = json.loads(body or b"")
            except (ValueError, TypeError):
                return _plain(400, "invalid JSON")
            if not isinstance(data, dict) or "op" not in data:
                return _plain(400, 'expected {"op": "..."}')
            if dashboard_auth_provider is None:
                return _plain(503, "dashboard auth unavailable")
            try:
                ok, message = dashboard_auth_provider(data)
            except ValueError as exc:
                return _plain(400, str(exc))
            return _json(200 if ok else 400, {"ok": ok, "message": message})

        return _plain(404, "not found")

    return _plain(405, "method not allowed")
