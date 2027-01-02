"""Phone notifications for "needs you": what is sent, where, and when.

When ``crr hook notification`` records that a session is waiting on the
person (``crr.core.attention``), it can also tell their phone. The transport
is one HTTP ``POST`` in the form https://ntfy.sh documents and several
self-hosted servers accept: the message is the request body, and ``Title``,
``Priority``, ``Tags``, ``Click`` and ``Authorization`` are request headers.

This is the only thing in crr that sends anything off the machine on its
own schedule, so every part of it is narrow:

- **Off until asked.** Nothing is sent until the owner runs ``crr notify
  set URL`` on the host. There is no default server.
- **Where it goes is not a setting.** The address and token live in
  ``<state_dir>/notify.json`` (mode 0600), which only ``crr notify`` writes.
  They are deliberately NOT config keys and no dashboard endpoint can set
  them: an HTTP route that sets an outbound URL is a request-forgery hole
  (anyone who can reach the dashboard could point the host at an address of
  their choosing, with the token attached).
- **https, or this machine.** ``check_url`` accepts ``https://`` and,
  for a server on the same host, ``http://`` to a loopback address. Nothing
  else: the topic in the URL is a secret (anyone who knows it can read and
  post), and so is the token.
- **What it carries, by default:** one fixed line per kind, written here
  (``LINES``). No folder, no session id, no message, no machine name:
  nothing that says what the person is working on, because the notification
  passes through a server crr does not run and lands on a lock screen.
  ``--include-details`` adds the folder's base name and the hook's message
  to the body, for someone who runs their own server and wants them.
- **Never in a log.** Nothing here returns or raises text that contains the
  URL's path or the token; ``host_of`` is the only part of the address that
  is ever displayed.

Pure core: this module validates, builds the message and keeps two small
stores. The request itself is the ``Notifier`` port
(``crr.adapters.notify_http``), chosen in ``crr.cli``.
"""

from __future__ import annotations

import ipaddress
import os
import re
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urlsplit

from crr.core import attention, contracts
from crr.core.journal import read_json_file, write_json_atomic

FILENAME = "notify.json"
SENT_DIRNAME = "notify_sent"
_FILE_MODE = 0o600

URL_MAX_CHARS = 2000
TOKEN_MAX_CHARS = 1024

# The line sent for each kind. crr's own words, and all that is sent unless
# the owner asked for details.
LINES = {
    attention.PERMISSION: "A Claude session is waiting for a permission answer",
    attention.QUESTION: "A Claude session is waiting for an answer to a question",
    attention.IDLE: "A Claude session has finished and is waiting for you",
}
TITLE = "crr: a Claude session needs you"
# ntfy's priority words and emoji-tag short codes. ASCII, like every header.
_PRIORITY = {attention.PERMISSION: "high", attention.QUESTION: "high",
             attention.IDLE: "default"}
_TAGS = {attention.PERMISSION: "warning", attention.QUESTION: "question",
         attention.IDLE: "hourglass"}
_TEST_LINE = ("crr test notification. If you can read this, a waiting Claude "
              "session will reach this phone.")
_USER_AGENT = "crr"

# What a topic URL may be made of. Narrow on purpose: no space, no control
# character, no backslash, no `@` (userinfo), no `?` or `#`.
_URL_CHARS = re.compile(r"[A-Za-z0-9._~%:/\[\]-]+")
# A click URL may also carry a query and a fragment.
_CLICK_CHARS = re.compile(r"[A-Za-z0-9._~%:/\[\]?#&=+,;!$'()*-]+")
# RFC 6750's token68: what may follow "Bearer " in a header.
_TOKEN = re.compile(r"[A-Za-z0-9._~+/=-]+")

# decide()'s answers. Each is also the word the hook's log carries.
SEND = "send"
OFF = "off"                 # `crr notify set` was never run (or `off` was)
UNREADABLE = "unreadable"   # notify.json is there and cannot be understood
KIND_OFF = "kind-off"       # this kind's notify_* setting is false
THROTTLED = "throttled"     # one went out for this session and kind too recently


class NotifyError(ValueError):
    """An address, token or setting crr will not use. The message says what
    is wrong and never repeats the value."""


class Settings(NamedTuple):
    url: str
    token: str | None
    include_details: bool
    click_url: str | None


class Message(NamedTuple):
    body: bytes
    headers: dict[str, str]


def is_loopback_host(host: str) -> bool:
    """Is ``host`` this machine: ``localhost`` or a loopback IP address?
    The one rule for both "http is acceptable" and "never through a proxy"."""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _split(url: Any, chars: "re.Pattern[str]", what: str):
    if not isinstance(url, str):
        raise NotifyError(f"{what} must be text")
    if len(url) > URL_MAX_CHARS:
        raise NotifyError(f"{what} is too long (over {URL_MAX_CHARS} characters)")
    scheme = url.partition(":")[0].lower()
    if scheme not in ("https", "http") or not url[len(scheme):].startswith("://"):
        raise NotifyError(f"{what} must start with https://")
    if "@" in url:
        raise NotifyError(
            f"{what} must not carry a user name or password; give a token with "
            "--token-stdin instead")
    if not chars.fullmatch(url):
        raise NotifyError(f"{what} contains characters crr does not accept in an address")
    try:
        parts = urlsplit(url)
        parts.port                    # raises on a port that is not a number
    except ValueError:
        raise NotifyError(f"{what} has a port that is not a number") from None
    if not parts.hostname:
        raise NotifyError(f"{what} names no host")
    return parts


def check_url(url: Any) -> str:
    """``url`` if crr will POST notifications to it, else ``NotifyError``.

    A full topic URL: ``https://host[:port]/topic``. ``http://`` is accepted
    only for a loopback host (a server on this machine). No user name or
    password, no query, no fragment, and a path that names a topic.
    """
    what = "the notification URL"
    if isinstance(url, str) and len(url) <= URL_MAX_CHARS and ("?" in url or "#" in url):
        raise NotifyError(f"{what} must not carry a query or a fragment")
    parts = _split(url, _URL_CHARS, what)
    if parts.scheme == "http" and not is_loopback_host(parts.hostname):
        raise NotifyError(
            f"{what} must be https:// (http:// is accepted only for this machine: "
            "localhost or a loopback address)")
    if not parts.path.strip("/"):
        raise NotifyError(f"{what} must end with the topic to post to, as in "
                          "https://host/topic")
    return url


def check_click_url(url: Any) -> str:
    """``url`` if it may go out as a notification's ``Click`` target, else
    ``NotifyError``: a plain http(s) address (typically this dashboard's)."""
    _split(url, _CLICK_CHARS, "the click URL")
    return url


def check_token(token: Any) -> str:
    """``token`` if it can follow ``Bearer`` in a header, else ``NotifyError``."""
    if not isinstance(token, str) or not token:
        raise NotifyError("the token is empty")
    if len(token) > TOKEN_MAX_CHARS:
        raise NotifyError(f"the token is too long (over {TOKEN_MAX_CHARS} characters)")
    if not _TOKEN.fullmatch(token):
        raise NotifyError("the token contains characters a Bearer token cannot "
                          "(spaces, quotes, control characters)")
    return token


def host_of(url: str) -> str:
    """The host in ``url``, the only part of an address crr ever shows. ""
    when it has none that can be read."""
    try:
        return urlsplit(url).hostname or ""
    except (ValueError, AttributeError, TypeError):
        return ""


def check_settings(settings: Settings) -> Settings:
    """``settings`` with every field checked, or ``NotifyError``."""
    check_url(settings.url)
    if settings.token is not None:
        check_token(settings.token)
    if settings.click_url is not None:
        check_click_url(settings.click_url)
    if not isinstance(settings.include_details, bool):
        raise NotifyError("include_details must be true or false")
    return settings


def _headers(settings: Settings, priority: str, tags: str) -> dict[str, str]:
    headers = {
        "Title": TITLE,
        "Priority": priority,
        "Tags": tags,
        "Content-Type": "text/plain; charset=utf-8",
        "User-Agent": _USER_AGENT,
    }
    if settings.token is not None:
        headers["Authorization"] = f"Bearer {settings.token}"
    if settings.click_url is not None:
        headers["Click"] = settings.click_url
    return headers


def message_for(kind: str, settings: Settings, *, folder: str = "",
                message: str = "") -> Message:
    """The request for one wait of ``kind``.

    The body is ``LINES[kind]`` and nothing else, unless
    ``settings.include_details``: then a second line carries ``folder`` (the
    base name of the session's directory) and ``message`` (the hook's own
    text), whichever of them there is. Details go in the body only; every
    header is fixed ASCII, so nothing a session wrote can reach one.
    """
    if kind not in LINES:
        raise NotifyError("not a kind of wait crr notifies about")
    body = LINES[kind]
    if settings.include_details:
        detail = ": ".join(part for part in (folder, message) if part)
        if detail:
            body += "\n" + detail
    return Message(body.encode("utf-8"), _headers(settings, _PRIORITY[kind], _TAGS[kind]))


def test_message(settings: Settings) -> Message:
    """What ``crr notify test`` sends: a line that says it is a test."""
    return Message(_TEST_LINE.encode("utf-8"), _headers(settings, "default", "test_tube"))


test_message.__test__ = False       # a builder, not a pytest test


def decide(settings: Settings | None, degraded: bool, *, kind_enabled: bool,
           last_sent: float | None, now: float, min_interval_seconds: float) -> str:
    """Should a notification go out now? ``SEND``, or why not. Pure.

    ``last_sent`` is when one was last ATTEMPTED for this session and kind
    (``SentStore``), None if never. An attempt in the future (the clock was
    set back) holds nothing back.
    """
    if settings is None:
        return UNREADABLE if degraded else OFF
    if not kind_enabled:
        return KIND_OFF
    if last_sent is not None and 0 <= now - last_sent < min_interval_seconds:
        return THROTTLED
    return SEND


class NotifyStore:
    """``notify.json``: where notifications go. Written by ``crr notify``."""

    def __init__(self, state_dir: Path) -> None:
        self._path = Path(state_dir) / FILENAME

    def read(self) -> tuple[Settings | None, bool]:
        """``(settings, degraded)``. No file is ``(None, False)``: off. A
        file this build cannot use is ``(None, True)``: nothing is sent, and
        the caller can say the store is unreadable rather than "off"."""
        if not os.path.lexists(self._path):
            return None, False
        try:
            raw = read_json_file(self._path)
            if not isinstance(raw, dict) or set(raw) != {
                    "v", "url", "token", "include_details", "click_url"}:
                return None, True
            if not contracts.exact_version(raw["v"], contracts.NOTIFY_STORE_VERSION):
                return None, True
            return check_settings(Settings(
                raw["url"], raw["token"], raw["include_details"], raw["click_url"])), False
        except Exception:
            return None, True

    def write(self, settings: Settings) -> None:
        """Store ``settings`` (checked first), replacing what was there, in a
        file only the owner can read. ``NotifyError`` for settings crr would
        not send to; ``OSError`` if the file cannot be written."""
        check_settings(settings)
        write_json_atomic(self._path, {
            "v": contracts.NOTIFY_STORE_VERSION,
            "url": settings.url,
            "token": settings.token,
            "include_details": settings.include_details,
            "click_url": settings.click_url,
        }, mode=_FILE_MODE)

    def clear(self) -> bool:
        """Remove the file. True if there was one."""
        try:
            self._path.unlink()
            return True
        except FileNotFoundError:
            return False


class SentStore:
    """``notify_sent/<session id>.json``: when a notification was last
    attempted for a session, by kind. One small file per conversation, as
    ``attention`` keeps, since hooks of several sessions run at once."""

    def __init__(self, state_dir: Path) -> None:
        self._dir = Path(state_dir) / SENT_DIRNAME

    def _path(self, session_id: Any) -> Path | None:
        if not contracts.valid_session_id(session_id):
            return None
        return self._dir / f"{session_id}.json"

    def _read(self, path: Path) -> dict[str, float]:
        """kind -> epoch seconds, from a file this build understands; {} for
        anything else. Never raises."""
        try:
            raw = read_json_file(path)
            if not isinstance(raw, dict) or set(raw) != {"v", "sent"}:
                return {}
            if not contracts.exact_version(raw["v"], contracts.NOTIFY_SENT_STORE_VERSION):
                return {}
            sent = raw["sent"]
            if not isinstance(sent, dict):
                return {}
            out = {}
            for kind, at in sent.items():
                if kind not in attention.KINDS or isinstance(at, bool) \
                        or not isinstance(at, (int, float)) or at != at:
                    return {}
                out[kind] = float(at)
            return out
        except Exception:
            return {}

    def last(self, session_id: Any, kind: str) -> float | None:
        """When one was last attempted for ``session_id`` and ``kind``, or
        None. A file this build cannot read holds nothing back."""
        path = self._path(session_id)
        return None if path is None else self._read(path).get(kind)

    def mark(self, session_id: Any, kind: str, at: float) -> None:
        """Record an attempt. ``ValueError`` for anything that is not a
        session id and a kind; ``OSError`` if it cannot be written."""
        path = self._path(session_id)
        if path is None or kind not in attention.KINDS:
            raise ValueError("not a session id and a kind")
        sent = self._read(path)
        sent[kind] = float(at)
        write_json_atomic(path, {"v": contracts.NOTIFY_SENT_STORE_VERSION, "sent": sent})

    def prune(self, now: float, *, older_than_seconds: float) -> int:
        """Delete every file whose newest attempt is more than
        ``older_than_seconds`` old (it can no longer hold anything back);
        returns how many. A file that cannot be read is judged by its own
        modification time. Only files named like a record are touched."""
        removed = 0
        try:
            items = list(os.scandir(self._dir))
        except OSError:
            return 0
        for item in items:
            try:
                name = item.name
                temp = name.startswith(".") and name.endswith(".json.tmp")
                stem = name[1:-len(".json.tmp")] if temp else name[:-len(".json")]
                if not (temp or name.endswith(".json")) or not contracts.valid_session_id(stem):
                    continue
                if not item.is_file(follow_symlinks=False):
                    continue
                sent = {} if temp else self._read(Path(item.path))
                newest = max(sent.values()) if sent else item.stat(follow_symlinks=False).st_mtime
                if now - newest <= older_than_seconds:
                    continue
                os.unlink(item.path)
                removed += 1
            except OSError:
                continue
        return removed
