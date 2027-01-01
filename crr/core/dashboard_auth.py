"""Dashboard login — optional passphrase auth gate (spec 2026-08-26).

Pure core module. Handles passphrase hashing (scrypt), stateless HMAC-SHA256
session tokens, rate limiting, and the login page HTML. Wired by the CLI;
never imports adapters or cli.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html as html_mod
import os
import secrets
import struct
import threading
import time
from pathlib import Path
from typing import Any

from crr.core import contracts
from crr.core.journal import read_json_file, write_json_atomic

MIN_PASSPHRASE_LENGTH = 8
COOKIE_NAME = "crr_session"
FILENAME = "dashboard_auth.json"


class PassphraseError(ValueError):
    """A rejected passphrase (too short, mismatch, etc.)."""


def hash_passphrase(passphrase: str) -> tuple[str, str]:
    """Hash a passphrase with scrypt. Returns (hash_hex, salt_hex)."""
    if len(passphrase) < MIN_PASSPHRASE_LENGTH:
        raise PassphraseError(
            f"passphrase must be at least {MIN_PASSPHRASE_LENGTH} characters"
        )
    salt = os.urandom(16)
    h = hashlib.scrypt(
        passphrase.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32
    )
    return h.hex(), salt.hex()


def verify_passphrase(passphrase: str, hash_hex: str, salt_hex: str) -> bool:
    """Verify a passphrase against a stored hash. Timing-safe."""
    h = hashlib.scrypt(
        passphrase.encode("utf-8"),
        salt=bytes.fromhex(salt_hex),
        n=2**14, r=8, p=1, dklen=32,
    )
    return hmac.compare_digest(h, bytes.fromhex(hash_hex))


def create_token(signing_secret: bytes, now: float | None = None) -> str:
    """Create a stateless HMAC-SHA256 session token."""
    ts = now if now is not None else time.time()
    token_id = secrets.token_bytes(16)
    payload = token_id + struct.pack(">d", ts)
    sig = hmac.new(signing_secret, payload, "sha256").digest()
    payload_b64 = base64.urlsafe_b64encode(payload).rstrip(b"=").decode()
    sig_b64 = base64.urlsafe_b64encode(sig).rstrip(b"=").decode()
    return f"{payload_b64}.{sig_b64}"


def validate_token(
    token: str, signing_secret: bytes, max_age_seconds: float,
    now: float | None = None,
) -> bool:
    """Validate a stateless HMAC-SHA256 session token. Timing-safe."""
    try:
        parts = token.split(".")
        if len(parts) != 2:
            return False
        payload = base64.urlsafe_b64decode(parts[0] + "==")
        sig = base64.urlsafe_b64decode(parts[1] + "==")
        if len(payload) != 24:  # 16 (token_id) + 8 (double)
            return False
        expected_sig = hmac.new(signing_secret, payload, "sha256").digest()
        if not hmac.compare_digest(sig, expected_sig):
            return False
        (issued_at,) = struct.unpack(">d", payload[16:])
        ts = now if now is not None else time.time()
        return (ts - issued_at) < max_age_seconds
    except Exception:
        return False


class DashboardAuthStore:
    """Read/write the dashboard login auth file."""

    def __init__(self, state_dir: Path) -> None:
        self._path = Path(state_dir) / FILENAME

    def _read(self) -> dict[str, Any]:
        try:
            data = read_json_file(self._path)
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        if not contracts.store_version_ok(data, contracts.DASHBOARD_AUTH_STORE_VERSION):
            return {}
        return data

    def is_corrupt(self) -> bool:
        """True only for state 3: the file exists but is unreadable,
        invalid JSON, not a dict, or fails the store version check.

        False for state 1 (absent — `FileNotFoundError`, the fresh-install
        / upgrade path) and state 2 (valid). This is deliberately distinct
        from `_read()`, which still returns {} for both absent and corrupt
        so the existing accessors (`login_enabled()`, etc.) keep their
        simple "no data yet" semantics — only the CLI wiring layer treats
        corrupt differently by consulting this method (fail closed, spec
        2026-08-26 revision).
        """
        try:
            data = read_json_file(self._path)
        except FileNotFoundError:
            return False
        except (OSError, ValueError):
            return True
        if not isinstance(data, dict):
            return True
        if not contracts.store_version_ok(data, contracts.DASHBOARD_AUTH_STORE_VERSION):
            return True
        return False

    def _write(self, data: dict[str, Any]) -> None:
        data["v"] = contracts.DASHBOARD_AUTH_STORE_VERSION
        write_json_atomic(self._path, data)

    def login_enabled(self) -> bool:
        return bool(self._read().get("login_enabled", False))

    def passphrase_login_active(self) -> bool:
        """True only when the login is ENABLED in full: the flag is exactly
        ``True`` AND the passphrase hash, its salt and a usable signing
        secret are all stored.

        Stricter than ``login_enabled()`` on purpose. That accessor answers
        "should the gate be up?", where any truthy value must count. This
        one answers "is every request reaching the dashboard known to come
        from someone who typed the passphrase?", which is what typing into a
        session requires (crr.core.pane). Undecided, opted out, disabled and
        corrupt all read False: ``_read()`` returns ``{}`` for a corrupt
        store, so nothing here can come from a file that failed its checks.
        """
        data = self._read()
        if data.get("login_enabled") is not True:
            return False
        for key in ("passphrase_hash", "passphrase_salt"):
            if not isinstance(data.get(key), str) or not data[key]:
                return False
        return bool(self.signing_secret())

    def bootstrap_dismissed(self) -> bool:
        return bool(self._read().get("bootstrap_dismissed", False))

    def passphrase_set(self) -> bool:
        """True when a passphrase hash and its salt are both stored, i.e.
        there is something ``verify`` could succeed against. False for a
        fresh install, after ``disable`` (which clears them), for a corrupt
        store, and for a file whose ``login_enabled`` flag was set by hand
        with no passphrase behind it."""
        data = self._read()
        h, s = data.get("passphrase_hash"), data.get("passphrase_salt")
        return isinstance(h, str) and isinstance(s, str) and bool(h) and bool(s)

    def signing_secret(self) -> bytes | None:
        raw = self._read().get("signing_secret")
        if isinstance(raw, str):
            try:
                return bytes.fromhex(raw)
            except ValueError:
                return None
        return None

    def verify(self, passphrase: str) -> bool:
        data = self._read()
        h = data.get("passphrase_hash")
        s = data.get("passphrase_salt")
        if not isinstance(h, str) or not isinstance(s, str):
            return False
        return verify_passphrase(passphrase, h, s)

    def enable(self, passphrase: str, confirm: str) -> None:
        if self.login_enabled():
            # A stolen-cookie holder must not be able to overwrite the
            # passphrase (and rotate the signing secret, locking the real
            # owner out) via the same op the *first-time* setup uses. Once
            # login is on, changing it requires the current passphrase
            # (`change`), same as `disable` does.
            raise PassphraseError("login already enabled; use change")
        if passphrase != confirm:
            raise PassphraseError("passphrases do not match")
        h, s = hash_passphrase(passphrase)
        self._write({
            "login_enabled": True,
            "bootstrap_dismissed": False,
            "passphrase_hash": h,
            "passphrase_salt": s,
            "signing_secret": secrets.token_bytes(32).hex(),
        })

    def change(self, current: str, new_passphrase: str, confirm: str) -> None:
        if not self.verify(current):
            raise PassphraseError("current passphrase is incorrect")
        if new_passphrase != confirm:
            raise PassphraseError("new passphrases do not match")
        h, s = hash_passphrase(new_passphrase)
        data = self._read()
        data.update({
            "passphrase_hash": h,
            "passphrase_salt": s,
            "signing_secret": secrets.token_bytes(32).hex(),
        })
        self._write(data)

    def disable(self, current: str) -> None:
        if not self.verify(current):
            raise PassphraseError("current passphrase is incorrect")
        # Security-hygiene fix: write a fresh dict with NO passphrase_hash /
        # passphrase_salt / signing_secret, rather than `_read()`-then-mutate
        # (which retained them). Nothing downstream needs the old material —
        # `enable()` already writes a brand-new hash+secret on re-enable —
        # and retaining it left `/api/login` able to keep verifying the old
        # passphrase (a rate-limited oracle) and mint a real session cookie
        # even while "disabled".
        #
        # Disabling IS opting out (spec 2026-08-26 revision, default-secure
        # bootstrap): without bootstrap_dismissed=True, a user who just
        # authenticated to turn login off would land back in UNDECIDED
        # (login_enabled=False, bootstrap_dismissed=False) and be immediately
        # re-blocked by the setup gate on their very next request — turning
        # "disable" into a self-lockout. Setting it here routes them to
        # OPTED_OUT instead, which is what "disable" actually means.
        self._write({
            "login_enabled": False,
            "bootstrap_dismissed": True,
        })

    def dismiss_bootstrap(self) -> None:
        data = self._read()
        data["bootstrap_dismissed"] = True
        self._write(data)


class LoginRateLimiter:
    """Global in-memory login attempt rate limiter.

    `ThreadingHTTPServer` runs each request on its own thread, and
    `login_provider` calls `check()`, then (on a wrong passphrase)
    `record_failure()`, from that thread. A single lock around each method
    keeps `_failures` reads/increments/resets atomic across concurrent
    requests — it does not make check()-then-record() atomic as a pair
    (two threads can both observe the same `_failures` and both increment),
    which is an accepted, documented simplification.
    """

    def __init__(self) -> None:
        self._failures = 0
        self._lock = threading.Lock()

    def check(self) -> float:
        """Seconds to wait before the next attempt is allowed. 0.0 = ok."""
        with self._lock:
            if self._failures < 5:
                return 0.0
            return min(2 ** (self._failures - 5), 300)

    def record_failure(self) -> None:
        with self._lock:
            self._failures += 1

    def reset(self) -> None:
        with self._lock:
            self._failures = 0


def login_page(error: str = "") -> str:
    """Self-contained HTML login page. Never includes dashboard content."""
    error_html = (
        f'<p id="error" style="color:#fca5a5; margin:0 0 12px;">'
        f'{html_mod.escape(error)}</p>'
        if error else ""
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>crr — login</title>
<style>
  body {{ margin:0; background:#0d1117; color:#cdd3dd; font-family:system-ui, -apple-system, sans-serif; display:flex; align-items:center; justify-content:center; min-height:100vh; }}
  .box {{ background:#12161d; border:1px solid #2f3745; border-radius:8px; padding:28px; max-width:360px; width:90%; }}
  h1 {{ font-size:18px; margin:0 0 16px; color:#e6e6e6; }}
  label {{ display:block; font-size:13px; margin:0 0 6px; color:#8a93a2; }}
  input[type=password] {{ width:100%; padding:8px 10px; box-sizing:border-box; background:#1c222c; color:#cdd3dd; border:1px solid #2f3745; border-radius:6px; font:inherit; font-size:14px; }}
  button {{ margin-top:14px; width:100%; padding:8px; background:#2563eb; color:#fff; border:none; border-radius:6px; font:inherit; font-size:14px; cursor:pointer; }}
  button:hover {{ background:#1d4ed8; }}
</style>
</head>
<body>
<div class="box">
  <h1>crr dashboard</h1>
  {error_html}
  <form method="POST" action="/api/login" id="loginForm">
    <label for="pp">Passphrase</label>
    <input type="password" id="pp" name="passphrase" autofocus required>
    <button type="submit">Log in</button>
  </form>
  <script>
    document.getElementById('loginForm').addEventListener('submit', function(e) {{
      e.preventDefault();
      var pp = document.getElementById('pp').value;
      fetch('/api/login', {{
        method: 'POST',
        headers: {{'Content-Type': 'application/json'}},
        body: JSON.stringify({{passphrase: pp}})
      }}).then(function(r) {{
        if (r.ok) location.href = '/';
        else return r.json();
      }}).then(function(d) {{
        if (d && d.error) {{
          var el = document.getElementById('error');
          if (!el) {{
            el = document.createElement('p');
            el.id = 'error';
            el.style.cssText = 'color:#fca5a5; margin:0 0 12px;';
            document.querySelector('.box').insertBefore(el, document.getElementById('loginForm'));
          }}
          el.textContent = d.error;
        }}
      }});
    }});
  </script>
</div>
</body>
</html>"""


def setup_page() -> str:
    """Self-contained HTML setup page — the blocking gate a fresh install
    serves instead of the dashboard (spec 2026-08-26 revision: auth is now
    default-pending, not an advisory modal over a working dashboard). Same
    styling family as `login_page()`; never includes dashboard content.

    No dynamic server-side interpolation happens here (unlike `login_page`'s
    `error` param) — every error this page can show comes back from a fetch
    response and is rendered client-side via `textContent`, never
    `innerHTML`, so there is nothing here for `html.escape` to guard, and
    this is a plain string (not an f-string) so the JS braces below need no
    doubling.
    """
    return """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>crr — setup</title>
<style>
  body { margin:0; background:#0d1117; color:#cdd3dd; font-family:system-ui, -apple-system, sans-serif; display:flex; align-items:center; justify-content:center; min-height:100vh; }
  .box { background:#12161d; border:1px solid #2f3745; border-radius:8px; padding:28px; max-width:380px; width:90%; }
  h1 { font-size:18px; margin:0 0 8px; color:#e6e6e6; }
  .lede { font-size:13px; color:#8a93a2; margin:0 0 18px; }
  label { display:block; font-size:13px; margin:0 0 6px; color:#8a93a2; }
  input[type=password] { width:100%; padding:8px 10px; margin:0 0 12px; box-sizing:border-box; background:#1c222c; color:#cdd3dd; border:1px solid #2f3745; border-radius:6px; font:inherit; font-size:14px; }
  button { width:100%; padding:8px; border-radius:6px; font:inherit; font-size:14px; cursor:pointer; }
  #enable-btn { margin-top:2px; background:#2563eb; color:#fff; border:none; }
  #enable-btn:hover { background:#1d4ed8; }
  #dismiss-btn { margin-top:14px; background:transparent; color:#5b6472; border:1px solid #2f3745; font-size:12px; }
  #dismiss-btn:hover { color:#8a93a2; }
  #error { color:#fca5a5; font-size:13px; margin:0 0 12px; display:none; }
</style>
</head>
<body>
<div class="box">
  <h1>Secure this dashboard</h1>
  <p class="lede">This dashboard can restart and control your Claude Code sessions. Set a passphrase to require login before anything else loads.</p>
  <p id="error"></p>
  <form id="setupForm">
    <label for="pp">Passphrase (8+ characters)</label>
    <input type="password" id="pp" name="passphrase" autofocus required>
    <label for="confirm">Confirm</label>
    <input type="password" id="confirm" name="confirm" required>
    <button type="submit" id="enable-btn">Enable login</button>
  </form>
  <button type="button" id="dismiss-btn">Continue without login (not recommended)</button>
  <script>
    function showError(msg) {
      var el = document.getElementById('error');
      el.textContent = msg;
      el.style.display = 'block';
    }
    document.getElementById('setupForm').addEventListener('submit', function(e) {
      e.preventDefault();
      var pp = document.getElementById('pp').value;
      var confirm = document.getElementById('confirm').value;
      fetch('/api/dashboard-auth', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({op: 'enable', passphrase: pp, confirm: confirm})
      }).then(function(r) { return r.json(); }).then(function(d) {
        if (d.ok) { location.href = '/'; }
        else { showError(d.message || 'Failed'); }
      }).catch(function() { showError('Failed'); });
    });
    document.getElementById('dismiss-btn').addEventListener('click', function() {
      fetch('/api/dashboard-auth', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({op: 'dismiss-bootstrap'})
      }).then(function(r) { return r.json(); }).then(function(d) {
        if (d.ok) { location.reload(); }
        else { showError(d.message || 'Failed'); }
      }).catch(function() { showError('Failed'); });
    });
  </script>
</div>
</body>
</html>"""
