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
from crr.core import contracts, dashboard_auth, pane, web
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
    def journal(self, *, pid=_PID, tmux_session=_NAME, sid=_SID, cwd="/home/u/proj"):
        claude = {"session_id": sid, "sid_source": "injected", "started": _NOW,
                  "skip_permissions": False}
        self.store.write(new_entry(pid=pid, cwd=cwd, host="tmux", shell="zsh",
                                   boot_id="boot", now=_NOW, tmux_session=tmux_session,
                                   claude=claude))

    def enable_login(self):
        self.auth.enable(_PASS, _PASS)
        ok, _err, headers = self.captured["login_provider"](_PASS)
        assert ok
        self.cookie = headers["Set-Cookie"].split(";", 1)[0]

    # -- requests ---------------------------------------------------------
    def request(self, method, path, *, query="", body=None, cookie=True, headers=None,
                raw=None):
        """``body`` is sent as JSON; ``raw`` is sent as bytes, as it is,
        with whatever content type ``headers`` gives."""
        h = {"Host": "localhost"}
        if body is not None:
            h.update(_JSON)
        if raw is not None:
            h["Content-Length"] = str(len(raw))
        if cookie and self.cookie:
            h["Cookie"] = self.cookie
        if headers:
            h.update(headers)
        c = self.captured
        auth_enabled = bool(c["auth_enabled_fn"]())
        payload = raw if raw is not None else (
            json.dumps(body).encode() if body is not None else b"")
        return web.handle_request(
            method, path, h, payload,
            sessions_provider=c["provider"],
            pane_provider=c.get("pane_provider"),
            pane_input_provider=c.get("pane_input_provider"),
            pane_choice_provider=c.get("pane_choice_provider"),
            chat_provider=c.get("chat_provider"),
            changes_provider=c.get("changes_provider"),
            upload_provider=c.get("upload_provider"),
            session_view_requires_login=c.get("session_view_requires_login"),
            upload_max_bytes=c.get("upload_max_bytes"),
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
    w.enable_login()                        # reading needs the login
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
    # Only reachable with `session_view_requires_login = false`: by default
    # a dashboard without a login does not get to read the pane at all
    # (next test).
    w = make_web(overrides={"session_view_requires_login": False})
    assert w.captured["session_view_requires_login"] is False
    w.auth.dismiss_bootstrap()
    w.journal()
    out = w.get_json("/api/pane", f"pid={_PID}")
    assert out["input"] == "login-required" and "Settings" in out["input_detail"]


def _assert_read_needs_login(resp):
    assert resp.status == 403, (resp.status, resp.body)
    assert json.loads(resp.body) == {"error": "login-required",
                                     "message": pane.VIEW_LOGIN_REQUIRED}


def test_reading_is_refused_on_a_dashboard_without_the_login(make_web):
    # The default (`session_view_requires_login = true`), with the setup
    # prompt answered "continue without login": the dashboard is open, the
    # session list shows, and a session's terminal, conversation and
    # changes do not. Nothing is read to find that out.
    w = make_web()
    assert w.captured["session_view_requires_login"] is True
    w.auth.dismiss_bootstrap()
    w.journal()
    _transcript(w, [_u("private")])
    assert w.request("GET", "/api/sessions").status == 200
    for path in ("/api/pane", "/api/chat", "/api/changes"):
        resp = w.request("GET", path, query=f"pid={_PID}")
        _assert_read_needs_login(resp)
        assert b"private" not in resp.body
    assert w.fake.read_calls == []


def test_reading_is_refused_again_once_the_login_is_disabled(make_web):
    # Re-read on every request: disabling the login closes the reads at
    # once, and the cookie from the login that no longer exists opens
    # nothing.
    w = make_web()
    w.enable_login()
    w.journal()
    assert w.get_json("/api/pane", f"pid={_PID}")["state"] == "ok"
    w.auth.disable(_PASS)
    for path in ("/api/pane", "/api/chat", "/api/changes"):
        _assert_read_needs_login(w.request("GET", path, query=f"pid={_PID}"))
    assert len(w.fake.read_calls) == 1


def test_with_the_key_off_a_dashboard_without_the_login_reads_as_it_did(make_web):
    w = make_web(overrides={"session_view_requires_login": False})
    w.auth.dismiss_bootstrap()
    w.journal()
    _transcript(w, [_u("hello")])
    assert w.get_json("/api/pane", f"pid={_PID}")["state"] == "ok"
    assert [m["text"] for m in w.get_json("/api/chat", f"pid={_PID}")["messages"]] == ["hello"]
    assert w.get_json("/api/changes", f"pid={_PID}")["state"] in ("gone", "unknown")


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
    w.enable_login()                        # reading needs the login
    w.journal(tmux_session=None)
    out = w.get_json("/api/pane", f"pid={_PID}&tmux_session=main&name=crr-reauth")
    assert out["state"] == "not-in-tmux" and out["text"] == ""
    assert w.fake.read_calls == []
    assert w.get_json("/api/pane", "pid=999")["state"] == "gone"
    assert w.fake.read_calls == []


def test_pane_reports_unknown_when_tmux_cannot_say(make_web):
    w = make_web(fake=FakePaneTmux(live=None))
    w.enable_login()                        # reading needs the login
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
    assert w.captured["chat_provider"] is None
    assert w.request("GET", "/api/chat", query=f"pid={_PID}").status == 404


def test_the_page_gets_the_view_poll_interval_from_config(make_web):
    w = make_web(overrides={"session_view_poll_seconds": 9})
    assert w.captured["session_view_poll_seconds"] == 9
    assert w.captured["session_view"] is True


# --------------------------------------------------------------------------
# POST /api/pane-input through the real closures: every gate, with the
# dashboard login in each of its real states.
# --------------------------------------------------------------------------

def _post_input(w, body, **kw):
    return w.request("POST", "/api/pane-input", body=body, **kw)


def _refused(w, resp, status):
    assert resp.status == status, (resp.status, resp.body)
    assert w.fake.nothing_typed(), "a refused input reached tmux"
    return resp


def _message(resp):
    out = json.loads(resp.body)
    contracts.validate_action_result(out)
    assert out["ok"] is False
    return out["message"]


def test_input_types_into_the_session_once_the_login_is_enabled(make_web, capsys):
    w = make_web()
    w.enable_login()
    w.journal()
    resp = _post_input(w, {"pid": _PID, "text": "run the tests", "key": "Enter", "sid": _SID})
    assert resp.status == 200, resp.body
    out = json.loads(resp.body)
    contracts.validate_action_result(out)
    assert out["ok"] is True and out["degraded"] is False
    assert w.fake.typed == [(_NAME, "run the tests", False)]
    assert w.fake.pressed == [(_NAME, "Enter")]
    # The pause between text and key is the configured prior.
    assert w.sleeps == [cfg.DEFAULTS["session_input_key_delay_seconds"]]
    # One line in the service log; the text itself is not in it.
    err = capsys.readouterr().err
    (line,) = [ln for ln in err.splitlines() if "session-input" in ln]
    assert line.startswith("crr web: session-input ")
    assert f"pid={_PID} sid=8a1b2c3d text len=13 key=Enter" in line
    assert "run the tests" not in err


def test_input_sends_a_multi_line_message_as_one_bracketed_paste(make_web):
    w = make_web()
    w.enable_login()
    w.journal()
    assert _post_input(w, {"pid": _PID, "text": "a\nb"}).status == 200
    assert w.fake.typed == [(_NAME, "a\nb", True)]


def test_input_refused_on_a_fresh_install_before_any_choice(make_web):
    # UNDECIDED: the setup gate is up; nothing but the setup page answers.
    w = make_web()
    w.journal()
    _refused(w, _post_input(w, {"pid": _PID, "text": "hi"}), 401)


def test_input_refused_after_the_setup_prompt_was_dismissed(make_web, capsys):
    # OPTED OUT: the dashboard is open, and that is exactly why it may not type.
    w = make_web()
    w.auth.dismiss_bootstrap()
    w.journal()
    resp = _refused(w, _post_input(w, {"pid": _PID, "text": "hi", "key": "Enter"}), 403)
    assert "login" in _message(resp).lower()
    _refused(w, _post_input(w, {"pid": _PID, "key": "Enter"}), 403)
    assert "session-input" not in capsys.readouterr().err
    # Since `session_view_requires_login` (default true) the pane read is
    # refused there as well, with the reason; it used to work and say why
    # typing did not (that case is
    # test_pane_payload_says_login_required_on_a_dashboard_without_the_login).
    _assert_read_needs_login(w.request("GET", "/api/pane", query=f"pid={_PID}"))
    assert w.fake.read_calls == []


def test_input_refused_after_the_login_was_disabled(make_web):
    w = make_web()
    w.enable_login()
    w.journal()
    assert _post_input(w, {"pid": _PID, "key": "Enter"}).status == 200
    w.auth.disable(_PASS)
    w.fake.pressed.clear()
    # The old cookie is still in the browser; it no longer means anything.
    _refused(w, _post_input(w, {"pid": _PID, "key": "Enter"}), 403)


def test_input_refused_without_the_session_cookie(make_web):
    w = make_web()
    w.enable_login()
    w.journal()
    _refused(w, _post_input(w, {"pid": _PID, "text": "hi"}, cookie=False), 401)
    _refused(w, _post_input(w, {"pid": _PID, "text": "hi"}, cookie=False,
                            headers={"Cookie": "crr_session=forged.token"}), 401)


def test_input_refused_once_the_passphrase_changes_under_an_old_cookie(make_web):
    w = make_web()
    w.enable_login()
    w.journal()
    w.auth.change(_PASS, "a different passphrase", "a different passphrase")
    _refused(w, _post_input(w, {"pid": _PID, "text": "hi"}), 401)


def test_input_refused_while_the_auth_store_is_corrupt(make_web):
    w = make_web()
    w.enable_login()
    w.journal()
    (w.sd / dashboard_auth.FILENAME).write_text("{not json")
    _refused(w, _post_input(w, {"pid": _PID, "text": "hi"}), 401)


def test_input_provider_itself_refuses_when_the_login_is_not_enabled(make_web, capsys):
    # The provider's own gate, called directly: even with the handler's
    # check out of the picture, the login store decides.
    w = make_web()
    w.journal()
    provider = w.captured["pane_input_provider"]
    for prepare in (lambda: None,                                   # undecided
                    w.auth.dismiss_bootstrap,                       # opted out
                    lambda: (w.sd / dashboard_auth.FILENAME).write_text("{")):   # corrupt
        prepare()
        ok, message = provider(_PID, "hi", "Enter", None)
        assert ok is False and "login" in message.lower()
        assert w.fake.nothing_typed()
    assert "session-input" not in capsys.readouterr().err


def test_input_provider_refuses_a_login_flag_with_no_passphrase_behind_it(make_web):
    w = make_web()
    w.journal()
    (w.sd / dashboard_auth.FILENAME).write_text(json.dumps(
        {"v": contracts.DASHBOARD_AUTH_STORE_VERSION, "login_enabled": True}))
    ok, message = w.captured["pane_input_provider"](_PID, "hi", None, None)
    assert ok is False and w.fake.nothing_typed()
    # ...and over HTTP that store lets nobody in at all.
    _refused(w, _post_input(w, {"pid": _PID, "text": "hi"}), 401)


def test_input_refused_when_session_input_is_off(make_web):
    w = make_web(overrides={"session_input": False})
    w.enable_login()
    w.journal()
    resp = _refused(w, _post_input(w, {"pid": _PID, "text": "hi"}), 409)
    assert "session_input" in _message(resp)
    ok, message = w.captured["pane_input_provider"](_PID, None, "Enter", None)
    assert ok is False and "session_input" in message and w.fake.nothing_typed()


def test_input_is_503_when_session_view_is_off(make_web):
    w = make_web(overrides={"session_view": False})
    w.enable_login()
    w.journal()
    assert w.captured["pane_input_provider"] is None
    _refused(w, _post_input(w, {"pid": _PID, "text": "hi"}), 503)


def test_input_refused_for_a_pid_with_no_journal_entry(make_web):
    w = make_web()
    w.enable_login()
    resp = _refused(w, _post_input(w, {"pid": 999, "text": "hi"}), 409)
    assert "999" in _message(resp)


def test_input_refused_for_an_entry_with_no_tmux_session(make_web):
    w = make_web(fake=FakePaneTmux(live={"main", _NAME}))
    w.enable_login()
    w.journal(tmux_session=None)
    _refused(w, _post_input(w, {"pid": _PID, "text": "hi"}), 409)


def test_input_refused_for_a_tmux_session_that_is_not_live(make_web):
    w = make_web(fake=FakePaneTmux(live={"crr-8a1b2c3d"}))       # a prefix is not it
    w.enable_login()
    w.journal()
    assert "ended" in _message(_refused(w, _post_input(w, {"pid": _PID, "text": "hi"}), 409))


def test_input_refused_when_tmux_state_is_unknown(make_web):
    w = make_web(fake=FakePaneTmux(live=None))
    w.enable_login()
    w.journal()
    _refused(w, _post_input(w, {"pid": _PID, "text": "hi", "key": "Enter"}), 409)


def test_input_refused_for_the_reauth_pane_even_if_the_journal_named_it(make_web):
    w = make_web(fake=FakePaneTmux(live={"crr-reauth", _NAME}))
    w.enable_login()
    w.journal(tmux_session="crr-reauth")
    _refused(w, _post_input(w, {"pid": _PID, "text": "hi"}), 409)


def test_input_refuses_a_key_outside_the_allowlist(make_web):
    w = make_web()
    w.enable_login()
    w.journal()
    for key in ("C-c", "Ctrl-D", "kill-server", "-X", "enter"):
        _refused(w, _post_input(w, {"pid": _PID, "key": key}), 400)
        ok, _message_text = w.captured["pane_input_provider"](_PID, None, key, None)
        assert ok is False and w.fake.nothing_typed()


def test_input_refuses_over_long_text_and_control_characters(make_web):
    w = make_web(overrides={"session_input_max_chars": 5})
    w.enable_login()
    w.journal()
    resp = _refused(w, _post_input(w, {"pid": _PID, "text": "123456"}), 409)
    assert "session_input_max_chars" in _message(resp)
    _refused(w, _post_input(w, {"pid": _PID, "text": "a\x1bb"}), 400)
    ok, _m = w.captured["pane_input_provider"](_PID, "a\x03", None, None)
    assert ok is False and w.fake.nothing_typed()
    assert _post_input(w, {"pid": _PID, "text": "12345"}).status == 200


def test_input_ignores_nothing_a_client_could_use_to_name_a_target(make_web):
    w = make_web(fake=FakePaneTmux(live={"main", "crr-reauth", _NAME}))
    w.enable_login()
    w.journal()
    for extra in ({"target": "main"}, {"tmux_session": "crr-reauth"}, {"name": "main"}):
        _refused(w, _post_input(w, {"pid": _PID, "text": "hi", **extra}), 400)
    assert _post_input(w, {"pid": _PID, "text": "hi", "sid": _SID}).status == 200
    assert {name for name, _t, _b in w.fake.typed} == {_NAME}


def test_input_refused_when_the_page_expected_another_conversation(make_web):
    w = make_web()
    w.enable_login()
    w.journal()
    other = "11111111-2222-4333-8444-555555555555"
    resp = _refused(w, _post_input(w, {"pid": _PID, "text": "y", "key": "Enter",
                                       "sid": other}), 409)
    assert "different conversation" in _message(resp)


def test_input_reports_a_send_tmux_rejected(make_web, capsys):
    w = make_web(fake=FakePaneTmux(type_ok=False))
    w.enable_login()
    w.journal()
    resp = _post_input(w, {"pid": _PID, "text": "hi", "key": "Enter"})
    assert resp.status == 409 and "did not accept" in _message(resp)
    assert w.fake.pressed == []                       # no Enter after a failed text
    assert "FAILED at text" in capsys.readouterr().err


# --------------------------------------------------------------------------
# GET /api/chat through the real closures, over a real transcript file
# --------------------------------------------------------------------------

def _transcript(w, records, sid=_SID, mode="wb"):
    d = w.home / ".claude" / "projects" / "-home-u-proj"
    d.mkdir(parents=True, exist_ok=True)
    with open(d / f"{sid}.jsonl", mode) as fh:
        for r in records:
            fh.write(json.dumps(r).encode() + b"\n")


def _u(text):
    return {"type": "user", "timestamp": "2027-01-01T10:00:00Z",
            "message": {"role": "user", "content": text}}


def _a(*blocks):
    content = [{"type": "text", "text": b} if isinstance(b, str) else b for b in blocks]
    return {"type": "assistant", "timestamp": "2027-01-01T10:00:05Z",
            "message": {"role": "assistant", "model": "claude-opus-4-8", "content": content}}


def _chat(w, query=f"pid={_PID}", **kw):
    out = w.get_json("/api/chat", query, **kw)
    contracts.validate_chat_payload(out)
    return out


def test_chat_reads_the_journaled_sessions_conversation(make_web):
    # A dashboard without a login, allowed to read by
    # `session_view_requires_login = false`: the last assertions are about
    # exactly that reader (it may look, and is told it may not type).
    w = make_web(overrides={"session_view_requires_login": False})
    w.auth.dismiss_bootstrap()
    w.journal()
    _transcript(w, [
        _u("fix the flaky test"),
        _a("Looking.", {"type": "tool_use", "name": "Bash",
                        "input": {"command": "pytest -q", "description": "Run the tests"}}),
        {"type": "user", "toolUseResult": {}, "message": {"role": "user", "content": [
            {"type": "tool_result", "content": "SECRET-TOOL-OUTPUT"}]}},
        _u("<system-reminder>injected</system-reminder>"),
        _a("Fixed."),
    ])
    out = _chat(w)
    assert out["state"] == "ok" and out["session_id"] == _SID and out["reset"] is False
    assert [(m["role"], m["tool"], m["text"]) for m in out["messages"]] == [
        ("user", "", "fix the flaky test"), ("assistant", "", "Looking."),
        ("tool", "Bash", "Run the tests"), ("assistant", "", "Fixed.")]
    assert "SECRET-TOOL-OUTPUT" not in json.dumps(out)
    assert out["messages"][0]["timestamp"] == "2027-01-01T10:00:00Z"
    assert out["earlier"] is None and out["cursor"]
    # The composer's state rides along: open dashboard, so no typing.
    assert out["pane"] == "ok" and out["input"] == "login-required"
    assert w.fake.read_calls == [] and w.fake.nothing_typed()


def test_chat_cursor_returns_only_new_messages_and_survives_appends(make_web):
    w = make_web()
    w.enable_login()
    w.journal()
    _transcript(w, [_u("one"), _a("two")])
    first = _chat(w)
    assert first["input"] == "allowed"
    idle = _chat(w, f"pid={_PID}&after={first['cursor']}")
    assert idle["messages"] == [] and idle["cursor"] == first["cursor"]
    _transcript(w, [_u("three"), _a("four")], mode="ab")
    fresh = _chat(w, f"pid={_PID}&after={first['cursor']}")
    assert [m["text"] for m in fresh["messages"]] == ["three", "four"]
    assert fresh["reset"] is False and fresh["cursor"] != first["cursor"]


def test_chat_pages_by_the_configured_cap_forward_and_back(make_web):
    w = make_web(overrides={"session_chat_page_messages": 2,
                            "session_chat_message_max_chars": 5})
    w.enable_login()                        # reading needs the login
    w.journal()
    _transcript(w, [_u(f"msg-{i}-tail") for i in range(5)])
    tail = _chat(w)
    assert [(m["text"], m["truncated"]) for m in tail["messages"]] == [
        ("msg-3", True), ("msg-4", True)]
    back = _chat(w, f"pid={_PID}&before={tail['earlier']}")
    assert [m["text"] for m in back["messages"]] == ["msg-1", "msg-2"]
    assert back["cursor"] is None                     # a backward page moves no forward cursor
    start = _chat(w, f"pid={_PID}&before={back['earlier']}")
    assert [m["text"] for m in start["messages"]] == ["msg-0"] and start["earlier"] is None


def test_chat_restarts_from_the_tail_when_the_transcript_was_replaced(make_web):
    w = make_web()
    w.enable_login()                        # reading needs the login
    w.journal()
    _transcript(w, [_u("old one"), _a("old two"), _u("old three")])
    cursor = _chat(w)["cursor"]
    _transcript(w, [_u("new")])                       # rewritten, shorter
    out = _chat(w, f"pid={_PID}&after={cursor}")
    assert out["reset"] is True and [m["text"] for m in out["messages"]] == ["new"]


@pytest.mark.parametrize("cursor", ["garbage", "12.zzzzzzzzzzzzzzzz", "../../etc/passwd",
                                    "5.0000000000000000", "%00", "1" * 400])
def test_chat_with_a_cursor_crr_did_not_write_restarts_from_the_tail(make_web, cursor):
    w = make_web()
    w.enable_login()                        # reading needs the login
    w.journal()
    _transcript(w, [_u("one"), _a("two")])
    out = _chat(w, f"pid={_PID}&after={cursor}")
    assert out["reset"] is True and [m["text"] for m in out["messages"]] == ["one", "two"]


def test_chat_before_the_first_message_is_no_transcript_not_an_error(make_web):
    w = make_web()
    w.enable_login()                        # reading needs the login
    w.journal()
    _transcript(w, [_u("someone else")], sid="11111111-2222-4333-8444-555555555555")
    out = _chat(w)
    assert out["state"] == "no-transcript" and out["messages"] == [] and out["pane"] == "ok"


def test_chat_is_unknown_when_the_projects_directory_cannot_be_seen(make_web):
    w = make_web()
    w.enable_login()                        # reading needs the login
    w.journal()
    out = _chat(w)
    assert out["state"] == "unknown" and out["reset"] is False


def test_chat_of_an_untracked_pid_is_gone(make_web):
    w = make_web()
    w.enable_login()                        # reading needs the login
    out = _chat(w, "pid=999")
    assert out["state"] == "gone" and out["pane"] == "gone"


def test_chat_reads_a_session_that_is_not_held_in_tmux(make_web):
    w = make_web()
    w.enable_login()                        # reading needs the login
    w.journal(tmux_session=None)
    _transcript(w, [_u("hello")])
    out = _chat(w)
    assert out["state"] == "ok" and out["pane"] == "not-in-tmux"
    assert [m["text"] for m in out["messages"]] == ["hello"]


def test_chat_needs_the_session_cookie_once_the_login_is_enabled(make_web):
    w = make_web()
    w.enable_login()
    w.journal()
    _transcript(w, [_u("private")])
    resp = w.request("GET", "/api/chat", query=f"pid={_PID}", cookie=False)
    assert resp.status == 401 and b"private" not in resp.body
    resp = w.request("GET", "/api/pane", query=f"pid={_PID}", cookie=False)
    assert resp.status == 401


def test_chat_and_pane_are_closed_on_a_fresh_install_until_the_setup_choice(make_web):
    w = make_web()
    w.journal()
    _transcript(w, [_u("private")])
    assert w.request("GET", "/api/chat", query=f"pid={_PID}").status == 401
    assert w.request("GET", "/api/pane", query=f"pid={_PID}").status == 401
