"""Terminal and Chat views through the REAL provider closures ``_cmd_web``
builds, replayed through ``web.handle_request`` exactly as
``make_web_handler`` dispatches a request (minus the socket).

A real ``DashboardAuthStore`` and a real ``JournalStore`` on ``tmp_path``
drive the closures; only tmux is a fake. That makes the login-gate tests
here end to end: the same store state that decides whether a request is
authenticated also decides whether typing is allowed.
"""

import json

import pytest

from crr import cli
from crr.adapters import state_dir
from crr.core import config as cfg
from crr.core import contracts, dashboard_auth, web
from crr.core.journal import JournalStore, new_entry
from crr.core.ports import PaneSnapshot

from conftest import set_home

_NOW = "2027-01-01T00:00:00+00:00"
_SID = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
_NAME = f"crr-{_SID}"
_PID = 4242
_PASS = "correct horse battery"
_JSON = {"Content-Type": "application/json"}


class FakePaneTmux:
    """Every tmux call ``crr web`` can make, recorded. ``live=None`` is
    "tmux could not say"."""

    def __init__(self, live=(_NAME,), snapshot=PaneSnapshot("> hello\n", 80, 24),
                 type_ok=True, key_ok=True):
        self._live = None if live is None else set(live)
        self._snapshot = snapshot
        self._type_ok = type_ok
        self._key_ok = key_ok
        self.read_calls = []
        self.typed = []
        self.pressed = []

    def available(self):
        return True

    def list_sessions(self):
        return None if self._live is None else set(self._live)

    def attached_sessions(self):
        return set()

    def new_detached_session(self, name, cwd, argv):
        raise AssertionError("no session may be started here")

    def kill_session(self, name):
        pass

    def capture_pane(self, name):
        return ""

    def send_keys(self, name, text):
        raise AssertionError("the reauth send path must not be used for session input")

    def session_pid(self, name):
        return None

    def read_pane(self, name, scrollback_lines):
        self.read_calls.append((name, scrollback_lines))
        return self._snapshot

    def type_text(self, name, text, *, bracketed):
        self.typed.append((name, text, bracketed))
        return self._type_ok

    def press_key(self, name, key):
        self.pressed.append((name, key))
        return self._key_ok

    def nothing_typed(self):
        return self.typed == [] and self.pressed == []


class Web:
    """`crr web`'s providers, captured, plus a dispatcher that computes the
    auth flags per request the way ``make_web_handler._dispatch`` does."""

    def __init__(self, monkeypatch, tmp_path, *, fake=None, overrides=None):
        from crr.adapters import tmux

        self.home = tmp_path / "home"
        self.home.mkdir()
        set_home(monkeypatch, str(self.home))
        monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
        self.sd = tmp_path / "state"
        self.sd.mkdir()
        self.fake = fake or FakePaneTmux()
        self.sleeps = []
        monkeypatch.setattr(state_dir, "state_dir", lambda: self.sd)
        monkeypatch.setattr(tmux, "RealTmux", lambda *a, **k: self.fake)
        monkeypatch.setattr(cli.time, "sleep", self.sleeps.append)
        if overrides:
            monkeypatch.setattr(cli, "_load_config", lambda: cfg.Config(overrides))
        self.captured = {}

        def fake_make_web_handler(sessions_provider, allowed, suffixes, **kw):
            self.captured["provider"] = sessions_provider
            self.captured.update(kw)
            return object()

        class _FakeServer:
            def __init__(self, addr, handler):
                pass

            def serve_forever(self):
                raise KeyboardInterrupt

            def server_close(self):
                pass

        monkeypatch.setattr(cli, "make_web_handler", fake_make_web_handler)
        monkeypatch.setattr(cli, "ThreadingHTTPServer", _FakeServer)
        assert cli.main(["web", "--port", "1"]) == 0
        self.store = JournalStore(self.sd)
        self.auth = dashboard_auth.DashboardAuthStore(self.sd)
        self.cookie = None

    # -- state ------------------------------------------------------------
    def journal(self, *, pid=_PID, tmux_session=_NAME, sid=_SID):
        claude = {"session_id": sid, "sid_source": "injected", "started": _NOW,
                  "skip_permissions": False}
        self.store.write(new_entry(pid=pid, cwd="/home/u/proj", host="tmux", shell="zsh",
                                   boot_id="boot", now=_NOW, tmux_session=tmux_session,
                                   claude=claude))

    def enable_login(self):
        self.auth.enable(_PASS, _PASS)
        ok, _err, headers = self.captured["login_provider"](_PASS)
        assert ok
        self.cookie = headers["Set-Cookie"].split(";", 1)[0]

    # -- requests ---------------------------------------------------------
    def request(self, method, path, *, query="", body=None, cookie=True, headers=None):
        h = {"Host": "localhost"}
        if body is not None:
            h.update(_JSON)
        if cookie and self.cookie:
            h["Cookie"] = self.cookie
        if headers:
            h.update(headers)
        c = self.captured
        auth_enabled = bool(c["auth_enabled_fn"]())
        return web.handle_request(
            method, path, h, json.dumps(body).encode() if body is not None else b"",
            sessions_provider=c["provider"],
            pane_provider=c.get("pane_provider"),
            dashboard_auth_provider=c.get("dashboard_auth_provider"),
            login_provider=c.get("login_provider"),
            auth_enabled=auth_enabled and c.get("auth_check") is not None,
            auth_check=c.get("auth_check"),
            setup_mode=bool(c["setup_mode_fn"]()),
            allowed_hosts={"localhost"}, allowed_suffixes=(".ts.net",), query=query,
        )

    def get_json(self, path, query, **kw):
        resp = self.request("GET", path, query=query, **kw)
        assert resp.status == 200, (resp.status, resp.body)
        return json.loads(resp.body)


@pytest.fixture
def make_web(monkeypatch, tmp_path):
    return lambda **kw: Web(monkeypatch, tmp_path, **kw)


# --------------------------------------------------------------------------
# DashboardAuthStore.passphrase_login_active — "the login is ENABLED"
# --------------------------------------------------------------------------

def test_login_is_not_active_on_a_fresh_install(tmp_path):
    assert dashboard_auth.DashboardAuthStore(tmp_path).passphrase_login_active() is False


def test_login_is_not_active_after_the_setup_prompt_was_dismissed(tmp_path):
    store = dashboard_auth.DashboardAuthStore(tmp_path)
    store.dismiss_bootstrap()
    assert store.passphrase_login_active() is False


def test_login_is_active_once_a_passphrase_is_set(tmp_path):
    store = dashboard_auth.DashboardAuthStore(tmp_path)
    store.enable(_PASS, _PASS)
    assert store.passphrase_login_active() is True


def test_login_is_not_active_after_it_was_disabled(tmp_path):
    store = dashboard_auth.DashboardAuthStore(tmp_path)
    store.enable(_PASS, _PASS)
    store.disable(_PASS)
    assert store.passphrase_login_active() is False


@pytest.mark.parametrize("content", ["{not json", "[]", '{"v": 99, "login_enabled": true}'])
def test_login_is_not_active_on_a_corrupt_store(tmp_path, content):
    (tmp_path / dashboard_auth.FILENAME).write_text(content)
    store = dashboard_auth.DashboardAuthStore(tmp_path)
    assert store.is_corrupt() is True
    assert store.passphrase_login_active() is False


@pytest.mark.parametrize("data", [
    {"login_enabled": True},                                            # no passphrase at all
    {"login_enabled": True, "passphrase_hash": "ab", "passphrase_salt": "cd"},   # no secret
    {"login_enabled": True, "passphrase_hash": "", "passphrase_salt": "",
     "signing_secret": "00" * 32},
    {"login_enabled": True, "passphrase_hash": "ab", "passphrase_salt": "cd",
     "signing_secret": "not hex"},
    {"login_enabled": "yes", "passphrase_hash": "ab", "passphrase_salt": "cd",
     "signing_secret": "00" * 32},                                      # truthy is not True
    {"login_enabled": False, "bootstrap_dismissed": True, "passphrase_hash": "ab",
     "passphrase_salt": "cd", "signing_secret": "00" * 32},
])
def test_login_is_not_active_when_the_flag_is_on_but_the_passphrase_is_not_there(tmp_path, data):
    data = {"v": contracts.DASHBOARD_AUTH_STORE_VERSION, **data}
    (tmp_path / dashboard_auth.FILENAME).write_text(json.dumps(data))
    assert dashboard_auth.DashboardAuthStore(tmp_path).passphrase_login_active() is False


# --------------------------------------------------------------------------
# GET /api/pane through the real closures
# --------------------------------------------------------------------------

def test_pane_reads_the_journaled_sessions_pane(make_web):
    w = make_web()
    w.auth.dismiss_bootstrap()              # an open dashboard, no login
    w.journal()
    out = w.get_json("/api/pane", f"pid={_PID}")
    contracts.validate_pane_payload(out)
    assert out["state"] == "ok" and out["text"] == "> hello"
    assert out["session_id"] == _SID and out["tmux_session"] == _NAME
    assert (out["cols"], out["rows"]) == (80, 24)
    # The scrollback and the caps are the configured priors, not literals.
    assert w.fake.read_calls == [(_NAME, cfg.DEFAULTS["session_pane_scrollback_lines"])]
    assert out["input_max_chars"] == cfg.DEFAULTS["session_input_max_chars"]


def test_pane_payload_says_login_required_on_a_dashboard_without_the_login(make_web):
    w = make_web()
    w.auth.dismiss_bootstrap()
    w.journal()
    out = w.get_json("/api/pane", f"pid={_PID}")
    assert out["input"] == "login-required" and "Settings" in out["input_detail"]


def test_pane_payload_says_allowed_once_the_login_is_enabled(make_web):
    w = make_web()
    w.enable_login()
    w.journal()
    assert w.get_json("/api/pane", f"pid={_PID}")["input"] == "allowed"
    # ...and without the cookie the read itself is refused.
    assert w.request("GET", "/api/pane", query=f"pid={_PID}", cookie=False).status == 401
    assert len(w.fake.read_calls) == 1


def test_pane_payload_says_disabled_when_session_input_is_off(make_web):
    w = make_web(overrides={"session_input": False})
    w.enable_login()
    w.journal()
    out = w.get_json("/api/pane", f"pid={_PID}")
    assert out["input"] == "disabled" and out["state"] == "ok" and out["text"]


def test_pane_is_blocked_by_the_setup_gate_on_a_fresh_install(make_web):
    w = make_web()
    w.journal()
    assert w.request("GET", "/api/pane", query=f"pid={_PID}").status == 401
    assert w.fake.read_calls == []


def test_pane_is_blocked_while_the_auth_store_is_corrupt(make_web):
    w = make_web()
    w.journal()
    (w.sd / dashboard_auth.FILENAME).write_text("{not json")
    assert w.request("GET", "/api/pane", query=f"pid={_PID}").status == 401
    assert w.fake.read_calls == []


def test_pane_never_reads_a_tmux_session_the_journal_does_not_name(make_web):
    w = make_web(fake=FakePaneTmux(live={"main", "crr-reauth", _NAME}))
    w.auth.dismiss_bootstrap()
    w.journal(tmux_session=None)
    out = w.get_json("/api/pane", f"pid={_PID}&tmux_session=main&name=crr-reauth")
    assert out["state"] == "not-in-tmux" and out["text"] == ""
    assert w.fake.read_calls == []
    assert w.get_json("/api/pane", "pid=999")["state"] == "gone"
    assert w.fake.read_calls == []


def test_pane_reports_unknown_when_tmux_cannot_say(make_web):
    w = make_web(fake=FakePaneTmux(live=None))
    w.auth.dismiss_bootstrap()
    w.journal()
    out = w.get_json("/api/pane", f"pid={_PID}")
    assert out["state"] == "unknown" and w.fake.read_calls == []


def test_session_view_false_removes_every_endpoint(make_web):
    w = make_web(overrides={"session_view": False})
    assert w.captured["pane_provider"] is None
    assert w.captured["session_view"] is False
    w.auth.dismiss_bootstrap()
    w.journal()
    assert w.request("GET", "/api/pane", query=f"pid={_PID}").status == 404


def test_the_page_gets_the_view_poll_interval_from_config(make_web):
    w = make_web(overrides={"session_view_poll_seconds": 9})
    assert w.captured["session_view_poll_seconds"] == 9
    assert w.captured["session_view"] is True
