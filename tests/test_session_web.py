"""Routes for the dashboard's Terminal and Chat views, at the pure
``web.handle_request`` level: ``GET /api/pane``, ``POST /api/pane-input``
and ``GET /api/chat``.

The providers are fakes that record what reached them; the tests are about
what the handler lets through, in what shape, and what it refuses before a
provider ever runs.
"""

import json

import pytest

from crr.core import config as cfg
from crr.core import contracts, web

ALLOWED = {"localhost", "127.0.0.1"}
_JSON = {"Content-Type": "application/json"}
_SID = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
_COOKIE = {"Cookie": "crr_session=good"}


def _handle(method="GET", path="/", *, host="localhost", body=b"", headers=None, query="",
            **kw):
    h = {"Host": host}
    if headers:
        h.update(headers)
    kw.setdefault("sessions_provider", lambda: {"contract": 1, "sessions": []})
    return web.handle_request(method, path, h, body, query=query,
                              allowed_hosts=ALLOWED, allowed_suffixes=(".ts.net",), **kw)


def _logged_in(**kw):
    """Keyword arguments for a request on a dashboard whose login is
    ENABLED, made by a browser holding a valid session cookie."""
    return dict(auth_enabled=True, auth_check=lambda cookie: cookie == "good", **kw)


def _read(path, query="", **kw):
    """A GET of a session read (/api/pane, /api/chat) by a browser signed
    in to a dashboard whose login is enabled.

    That is the only reader the default configuration serves: since
    `session_view_requires_login` (default true), a dashboard without a
    login answers these two routes 403. The tests that use this helper are
    about what a PERMITTED read is handed and what is refused about its
    parameters; who is permitted is tests/test_changes_upload_web.py.
    """
    return _handle(path=path, query=query, headers=_COOKIE, **_logged_in(**kw))


# --------------------------------------------------------------------------
# GET /api/pane
# --------------------------------------------------------------------------

def _pane_payload(pid=4242):
    return {"contract": contracts.PANE_CONTRACT_VERSION, "pid": pid, "session_id": _SID,
            "tmux_session": f"crr-{_SID}", "state": "ok", "detail": "", "text": "> hi",
            "truncated": False, "cols": 80, "rows": 24, "input": "login-required",
            "input_detail": "needs the login", "input_max_chars": 10000, "keys": ["Enter"],
            "choices": [], "choices_digest": ""}


def test_pane_get_passes_the_pid_to_the_provider_and_returns_its_payload():
    seen = []
    resp = _read(path="/api/pane", query="pid=4242",
                 pane_provider=lambda pid: seen.append(pid) or _pane_payload(pid))
    assert resp.status == 200
    assert resp.headers["Content-Type"] == "application/json"
    assert resp.headers["Cache-Control"] == "no-store"
    assert seen == [4242] and isinstance(seen[0], int)
    contracts.validate_pane_payload(json.loads(resp.body))


def test_pane_get_is_404_when_the_surface_is_off():
    # No provider = `session_view = false`: the endpoint does not exist.
    assert _handle(path="/api/pane", query="pid=4242").status == 404


@pytest.mark.parametrize("query", [
    "", "pid=", "pid=abc", "pid=-5", "pid=0", "pid=4242x", "pid=%204242", "pid=1.5",
    "pid=+7", "pid=0x10", "pid=9999999999999", "pid=crr-reauth", "pid=١٢٣",
    "name=crr-8a1b2c3d", "target=crr-reauth&session=main",
])
def test_pane_get_refuses_anything_but_a_positive_integer_pid(query):
    called = []
    resp = _read(path="/api/pane", query=query,
                 pane_provider=lambda pid: called.append(pid) or _pane_payload())
    assert resp.status == 400
    assert called == []


def test_pane_get_ignores_every_parameter_but_the_pid():
    # Nothing a client sends can name a tmux session: the provider is only
    # ever handed an int.
    seen = []
    resp = _read(path="/api/pane",
                 query="pid=7&tmux_session=main&name=crr-reauth&target=%3Dmain%3A",
                 pane_provider=lambda *args: seen.append(args) or _pane_payload(7))
    assert resp.status == 200 and seen == [(7,)]


def test_pane_get_disallowed_host_is_403_before_the_provider():
    called = []
    resp = _handle(path="/api/pane", query="pid=1", host="evil.example",
                   pane_provider=lambda pid: called.append(pid) or _pane_payload())
    assert resp.status == 403 and called == []


def test_pane_get_with_the_login_enabled_needs_the_session_cookie():
    called = []
    provider = lambda pid: called.append(pid) or _pane_payload(pid)  # noqa: E731
    resp = _handle(path="/api/pane", query="pid=1", **_logged_in(pane_provider=provider))
    assert resp.status == 401 and called == []
    resp = _handle(path="/api/pane", query="pid=1", headers={"Cookie": "crr_session=forged"},
                   **_logged_in(pane_provider=provider))
    assert resp.status == 401 and called == []
    resp = _handle(path="/api/pane", query="pid=1", headers=_COOKIE,
                   **_logged_in(pane_provider=provider))
    assert resp.status == 200 and called == [1]


def test_pane_get_is_blocked_while_the_setup_gate_is_up():
    # A fresh install that has neither set a passphrase nor opted out.
    called = []
    resp = _handle(path="/api/pane", query="pid=1", setup_mode=True,
                   pane_provider=lambda pid: called.append(pid) or _pane_payload())
    assert resp.status == 401 and called == []


# --------------------------------------------------------------------------
# The page learns the view's poll interval and whether the surface is on.
# --------------------------------------------------------------------------

def test_render_page_substitutes_the_session_view_placeholders(monkeypatch):
    monkeypatch.setattr(web, "load_page", lambda: (
        "var SESSION_VIEW_POLL_MS = @SESSION_VIEW_POLL_MS@; var SESSION_VIEW = @SESSION_VIEW@;"))
    default = cfg.DEFAULTS["session_view_poll_seconds"] * 1000
    assert web.render_page() == (
        f"var SESSION_VIEW_POLL_MS = {default}; var SESSION_VIEW = true;")
    assert web.render_page(session_view_poll_seconds=7, session_view=False) == (
        "var SESSION_VIEW_POLL_MS = 7000; var SESSION_VIEW = false;")


def test_handle_request_serves_the_session_view_placeholders(monkeypatch):
    monkeypatch.setattr(web, "load_page", lambda: "@SESSION_VIEW_POLL_MS@ @SESSION_VIEW@")
    resp = _handle(path="/", session_view_poll_seconds=3, session_view=False)
    assert resp.body == b"3000 false"
    assert _handle(path="/").body == (
        f"{cfg.DEFAULTS['session_view_poll_seconds'] * 1000} true".encode())


# --------------------------------------------------------------------------
# POST /api/pane-input
# --------------------------------------------------------------------------

class Recorder:
    """A pane_input_provider that records what reached it."""

    def __init__(self, result=(True, "typed 2 characters")):
        self.calls = []
        self._result = result

    def __call__(self, pid, text, key, sid):
        self.calls.append((pid, text, key, sid))
        return self._result


def _input(payload=None, *, provider=None, raw=None, headers=None, logged_in=True, **kw):
    """POST /api/pane-input. ``logged_in`` = the login is ENABLED and this
    request carries a valid session cookie (the only state typing works in)."""
    body = raw if raw is not None else json.dumps(payload).encode()
    h = dict(_JSON if headers is None else headers)
    if logged_in:
        h.update(_COOKIE)
        kw = _logged_in(**kw)
    return _handle("POST", "/api/pane-input", body=body, headers=h,
                   pane_input_provider=provider, **kw)


def test_input_text_reaches_the_provider_and_returns_the_action_envelope():
    rec = Recorder()
    resp = _input({"pid": 4242, "text": "hi"}, provider=rec)
    assert resp.status == 200
    out = json.loads(resp.body)
    contracts.validate_action_result(out)
    assert out == {"contract": contracts.ACTION_CONTRACT_VERSION, "ok": True,
                   "message": "typed 2 characters", "degraded": False}
    assert rec.calls == [(4242, "hi", None, None)]


def test_input_key_and_text_with_key_and_the_expected_sid_reach_the_provider():
    rec = Recorder()
    assert _input({"pid": 1, "key": "Enter"}, provider=rec).status == 200
    assert _input({"pid": 1, "text": "y", "key": "Enter"}, provider=rec).status == 200
    assert _input({"pid": 1, "text": "y", "sid": _SID}, provider=rec).status == 200
    assert rec.calls == [(1, None, "Enter", None), (1, "y", "Enter", None),
                         (1, "y", None, _SID)]


def test_input_provider_refusal_is_409_with_its_message():
    rec = Recorder(result=(False, "not sent: tmux session crr-x has ended"))
    resp = _input({"pid": 1, "text": "hi"}, provider=rec)
    assert resp.status == 409
    out = json.loads(resp.body)
    contracts.validate_action_result(out)
    assert out["ok"] is False and "has ended" in out["message"]


# --- the login gate, in the handler itself -----------------------------------

def test_input_is_refused_when_the_login_is_not_enabled():
    # An open dashboard (the setup prompt was dismissed, or the login was
    # disabled): every other route works, typing does not.
    rec = Recorder()
    resp = _input({"pid": 1, "text": "hi"}, provider=rec, logged_in=False)
    assert resp.status == 403
    out = json.loads(resp.body)
    contracts.validate_action_result(out)
    assert out["ok"] is False
    assert "login" in out["message"].lower() and "Settings" in out["message"]
    assert rec.calls == []


def test_input_is_refused_in_the_pending_setup_state():
    # A fresh install: neither a passphrase nor an opt-out yet.
    rec = Recorder()
    resp = _input({"pid": 1, "text": "hi"}, provider=rec, logged_in=False, setup_mode=True)
    assert resp.status == 401
    assert rec.calls == []


def test_input_is_refused_when_auth_is_flagged_on_but_nothing_can_check_a_cookie():
    # auth_enabled without an auth_check is not an authenticated request;
    # the handler must not read the flag alone as "logged in".
    rec = Recorder()
    resp = _handle("POST", "/api/pane-input", body=json.dumps({"pid": 1, "text": "hi"}).encode(),
                   headers={**_JSON, **_COOKIE}, pane_input_provider=rec,
                   auth_enabled=True, auth_check=None)
    assert resp.status == 403 and rec.calls == []


@pytest.mark.parametrize("cookie", [None, "crr_session=forged", "crr_session=", "other=good"])
def test_input_with_the_login_enabled_never_reaches_the_provider_unauthenticated(cookie):
    rec = Recorder()
    headers = dict(_JSON)
    if cookie is not None:
        headers["Cookie"] = cookie
    resp = _handle("POST", "/api/pane-input", body=json.dumps({"pid": 1, "text": "hi"}).encode(),
                   headers=headers, **_logged_in(pane_input_provider=rec))
    assert resp.status == 401
    assert rec.calls == []


def test_input_is_not_an_auth_exempt_path():
    assert "/api/pane-input" not in web._AUTH_EXEMPT_POST
    assert "/api/pane-input" not in web._SETUP_EXEMPT_POST
    assert not {"/api/pane", "/api/chat"} & web._AUTH_EXEMPT_GET


# --- host allowlist and content type, as for every POST ----------------------

def test_input_disallowed_host_is_403_before_anything_else():
    rec = Recorder()
    resp = _input({"pid": 1, "text": "hi"}, provider=rec, host="evil.example")
    assert resp.status == 403 and resp.body == b"forbidden" and rec.calls == []


@pytest.mark.parametrize("ctype", ["text/plain", "application/x-www-form-urlencoded",
                                   "multipart/form-data", ""])
def test_input_requires_the_json_content_type(ctype):
    # The forced CORS preflight is what stops a cross-site form post.
    rec = Recorder()
    resp = _input({"pid": 1, "text": "hi"}, provider=rec,
                  headers={"Content-Type": ctype} if ctype else {})
    assert resp.status == 415 and rec.calls == []


def test_input_bad_json_is_400():
    rec = Recorder()
    assert _input(raw=b"{not json", provider=rec).status == 400
    assert _input(raw=b"", provider=rec).status == 400
    assert rec.calls == []


def test_input_is_503_when_the_surface_is_off():
    assert _input({"pid": 1, "text": "hi"}, provider=None).status == 503


# --- the closed request shape ------------------------------------------------

@pytest.mark.parametrize("payload", [
    [],                                              # not an object
    "text",
    {},                                              # no pid
    {"text": "hi"},
    {"pid": 1},                                      # nothing to send
    {"pid": "1", "text": "hi"},                      # pid must be a real int
    {"pid": True, "text": "hi"},
    {"pid": 0, "text": "hi"},
    {"pid": -4, "text": "hi"},
    {"pid": 1.5, "text": "hi"},
    {"pid": 1, "text": ""},
    {"pid": 1, "text": 5},
    {"pid": 1, "text": ["hi"]},
    {"pid": 1, "text": None},
    {"pid": 1, "key": None},
    {"pid": 1, "key": 5},
    {"pid": 1, "key": ["Enter"]},
    {"pid": 1, "text": "hi", "sid": "not-a-uuid"},
    {"pid": 1, "text": "hi", "sid": None},
    {"pid": 1, "text": "hi", "sid": 5},
    # Nothing but pid / text / key / sid: no field can name a target, pass a
    # tmux flag, or ask for an "enter" the server did not look up.
    {"pid": 1, "text": "hi", "target": "main"},
    {"pid": 1, "text": "hi", "tmux_session": "crr-reauth"},
    {"pid": 1, "text": "hi", "name": "main"},
    {"pid": 1, "text": "hi", "session": "=main:"},
    {"pid": 1, "text": "hi", "enter": True},
    {"pid": 1, "text": "hi", "literal": False},
    {"pid": 1, "keys": ["Enter", "Enter"]},
    {"pid": 1, "text": "hi", "op": "kill"},
])
def test_input_rejects_any_other_shape_before_the_provider(payload):
    rec = Recorder()
    resp = _input(payload, provider=rec)
    assert resp.status == 400
    assert rec.calls == []


@pytest.mark.parametrize("key", [
    "C-c", "BSpace", "BTab", "enter", "Ctrl-D", "C-d", "F1", "-l", "-X", "kill-server",
    "Enter Enter", "Enter;kill-server", "", "Up\n",
])
def test_input_rejects_a_key_outside_the_allowlist_before_the_provider(key):
    rec = Recorder()
    resp = _input({"pid": 1, "key": key}, provider=rec)
    assert resp.status == 400 and rec.calls == []
    # ...and a good text beside it is not typed either.
    resp = _input({"pid": 1, "text": "ok", "key": key}, provider=rec)
    assert resp.status == 400 and rec.calls == []


@pytest.mark.parametrize("name", ["Enter", "Escape", "Tab", "Shift-Tab", "Up", "Down", "Left",
                                  "Right", "Backspace", "Ctrl-C"])
def test_input_accepts_each_allowlisted_key(name):
    rec = Recorder()
    assert _input({"pid": 1, "key": name}, provider=rec).status == 200
    assert rec.calls == [(1, None, name, None)]


@pytest.mark.parametrize("text", ["a\x1bb", "\x03", "a\rb", "bell\x07", "nul\x00", "del\x7f",
                                  "c1\x9b", "lone \ud800"])
def test_input_rejects_control_characters_before_the_provider(text):
    rec = Recorder()
    resp = _input({"pid": 1, "text": text}, provider=rec)
    assert resp.status == 400 and rec.calls == []
    assert text.encode("utf-8", "replace") not in resp.body      # never echoed


def test_input_accepts_newlines_tabs_and_unicode():
    rec = Recorder()
    text = "line one\n\tindented $(id); 'q' -dash Enter C-c 日本語 🙂"
    assert _input({"pid": 1, "text": text}, provider=rec).status == 200
    assert rec.calls == [(1, text, None, None)]


# --- handler + the real core function: the gates that need the journal -------

def _core_provider(tmp_path, tmux, log, *, entry=True, tmux_session="crr-" + _SID, **flags):
    """A pane_input_provider bound to the real ``pane.send``, as `crr web`
    binds it, over a real journal and a fake tmux."""
    from crr.core import pane
    from crr.core.journal import JournalStore, new_entry

    now = "2027-01-01T00:00:00+00:00"
    store = JournalStore(tmp_path)
    if entry:
        store.write(new_entry(
            pid=4242, cwd="/p", host="tmux", shell="zsh", boot_id="b", now=now,
            tmux_session=tmux_session,
            claude={"session_id": _SID, "sid_source": "injected", "started": now,
                    "skip_permissions": False}))
    flags.setdefault("input_enabled", True)
    flags.setdefault("login_enabled", True)
    flags.setdefault("input_max_chars", 20)

    def provider(pid, text, key, sid):
        res = pane.send(store, tmux, pid, text=text, key=key, expect_sid=sid,
                        key_delay_seconds=0.0, sleep=lambda s: None, log=log.append,
                        now=now, **flags)
        return res.ok, res.message
    return provider


class _Tmux:
    def __init__(self, live=("crr-" + _SID,)):
        self._live = None if live is None else set(live)
        self.sent = []

    def list_sessions(self):
        return None if self._live is None else set(self._live)

    def type_text(self, name, text, *, bracketed):
        self.sent.append(("text", name, text))
        return True

    def press_key(self, name, key):
        self.sent.append(("key", name, key))
        return True


def _assert_refused(resp, tmux, log):
    assert resp.status == 409, (resp.status, resp.body)
    out = json.loads(resp.body)
    contracts.validate_action_result(out)
    assert out["ok"] is False and out["message"]
    assert tmux.sent == [] and log == []
    return out["message"]


def test_input_end_to_end_types_into_the_journaled_session(tmp_path):
    tmux, log = _Tmux(), []
    resp = _input({"pid": 4242, "text": "yes", "key": "Enter", "sid": _SID},
                  provider=_core_provider(tmp_path, tmux, log))
    assert resp.status == 200
    assert tmux.sent == [("text", "crr-" + _SID, "yes"), ("key", "crr-" + _SID, "Enter")]
    assert len(log) == 1 and "yes" not in log[0]


def test_input_refused_when_session_input_is_off(tmp_path):
    tmux, log = _Tmux(), []
    message = _assert_refused(
        _input({"pid": 4242, "text": "hi"},
               provider=_core_provider(tmp_path, tmux, log, input_enabled=False)), tmux, log)
    assert "session_input" in message


def test_input_refused_by_the_provider_too_when_the_login_is_not_enabled(tmp_path):
    # Defence in depth: the handler's own gate passed (a valid cookie), but
    # the store no longer says the login is enabled. Still nothing is typed.
    tmux, log = _Tmux(), []
    _assert_refused(
        _input({"pid": 4242, "text": "hi"},
               provider=_core_provider(tmp_path, tmux, log, login_enabled=False)), tmux, log)


def test_input_refused_for_a_pid_with_no_journal_entry(tmp_path):
    tmux, log = _Tmux(), []
    _assert_refused(_input({"pid": 4242, "text": "hi"},
                           provider=_core_provider(tmp_path, tmux, log, entry=False)),
                    tmux, log)


def test_input_refused_for_an_entry_with_no_tmux_session(tmp_path):
    tmux, log = _Tmux(), []
    _assert_refused(_input({"pid": 4242, "key": "Enter"},
                           provider=_core_provider(tmp_path, tmux, log, tmux_session=None)),
                    tmux, log)


def test_input_refused_for_a_tmux_session_tmux_does_not_confirm_live(tmp_path):
    tmux, log = _Tmux(live={"crr-8a1b2c3d", "main"}), []
    _assert_refused(_input({"pid": 4242, "text": "hi"},
                           provider=_core_provider(tmp_path, tmux, log)), tmux, log)


def test_input_refused_when_tmux_state_is_unknown(tmp_path):
    tmux, log = _Tmux(live=None), []
    _assert_refused(_input({"pid": 4242, "text": "hi", "key": "Enter"},
                           provider=_core_provider(tmp_path, tmux, log)), tmux, log)


def test_input_refused_for_over_long_text(tmp_path):
    tmux, log = _Tmux(), []
    message = _assert_refused(
        _input({"pid": 4242, "text": "x" * 21},
               provider=_core_provider(tmp_path, tmux, log, input_max_chars=20)), tmux, log)
    assert "21" in message and "20" in message


def test_input_refused_when_the_client_expects_another_conversation(tmp_path):
    tmux, log = _Tmux(), []
    _assert_refused(
        _input({"pid": 4242, "text": "y", "sid": "11111111-2222-4333-8444-555555555555"},
               provider=_core_provider(tmp_path, tmux, log)), tmux, log)


def test_input_types_only_into_the_journaled_name_whatever_else_is_live(tmp_path):
    tmux, log = _Tmux(live={"main", "crr-reauth", "crr-8a1b2c3d", "crr-" + _SID}), []
    resp = _input({"pid": 4242, "text": "hi"}, provider=_core_provider(tmp_path, tmux, log))
    assert resp.status == 200
    assert {name for _kind, name, _val in tmux.sent} == {"crr-" + _SID}


# --------------------------------------------------------------------------
# GET /api/chat
# --------------------------------------------------------------------------

def _chat_payload(pid=4242):
    return {"contract": contracts.CHAT_CONTRACT_VERSION, "pid": pid, "session_id": _SID,
            "state": "ok", "detail": "",
            "messages": [{"role": "user", "text": "hi", "timestamp": "", "tool": "",
                          "truncated": False}],
            "cursor": "12.0123456789abcdef", "earlier": None, "more": False, "reset": False,
            "pane": "ok", "pane_detail": "", "input": "allowed", "input_detail": "",
            "input_max_chars": 10000}


class ChatRecorder:
    def __init__(self):
        self.calls = []

    def __call__(self, pid, after, before):
        self.calls.append((pid, after, before))
        return _chat_payload(pid)


def test_chat_get_passes_pid_and_cursor_to_the_provider():
    rec = ChatRecorder()
    resp = _read(path="/api/chat", query="pid=4242", chat_provider=rec)
    assert resp.status == 200 and resp.headers["Content-Type"] == "application/json"
    out = json.loads(resp.body)
    contracts.validate_chat_payload(out)
    assert out == _chat_payload()
    _read(path="/api/chat", query="pid=4242&after=12.0123456789abcdef", chat_provider=rec)
    _read(path="/api/chat", query="pid=4242&before=9.0123456789abcdef", chat_provider=rec)
    assert rec.calls == [(4242, None, None), (4242, "12.0123456789abcdef", None),
                         (4242, None, "9.0123456789abcdef")]


def test_chat_get_without_a_provider_is_404():
    assert _handle(path="/api/chat", query="pid=4242").status == 404


@pytest.mark.parametrize("query", [
    "", "pid=", "pid=0", "pid=-1", "pid=abc", "pid=1.5", "pid=%D9%A1%D9%A2", "pid=1e3",
    "pid=0x10", "pid=+5", "pid=%205", "pid=9999999999999", "sid=" + _SID,
    "tmux_session=main", "after=12.0123456789abcdef",
])
def test_chat_get_rejects_a_pid_that_is_not_a_positive_integer(query):
    rec = ChatRecorder()
    resp = _read(path="/api/chat", query=query, chat_provider=rec)
    assert resp.status == 400 and rec.calls == []


def test_chat_get_rejects_both_cursors_at_once():
    rec = ChatRecorder()
    resp = _read(path="/api/chat", query="pid=1&after=1.0123456789abcdef&before=2.0123456789abcdef",
                 chat_provider=rec)
    assert resp.status == 400 and rec.calls == []


def test_chat_get_hands_an_odd_cursor_to_the_provider_to_reset_not_a_400():
    rec = ChatRecorder()
    resp = _read(path="/api/chat", query="pid=1&after=garbage%3Brm", chat_provider=rec)
    assert resp.status == 200 and rec.calls == [(1, "garbage;rm", None)]


def test_chat_get_takes_no_session_or_path_from_the_request():
    rec = ChatRecorder()
    _read(path="/api/chat", chat_provider=rec,
          query="pid=7&sid=" + _SID + "&path=/etc/passwd&session_id=x&tmux_session=main")
    assert rec.calls == [(7, None, None)]


def test_chat_get_respects_the_host_allowlist_and_the_login():
    rec = ChatRecorder()
    assert _handle(path="/api/chat", query="pid=1", host="evil.example",
                   chat_provider=rec).status == 403
    assert _handle(path="/api/chat", query="pid=1", **_logged_in(chat_provider=rec)).status == 401
    assert _handle(path="/api/chat", query="pid=1", setup_mode=True,
                   chat_provider=rec).status == 401
    assert rec.calls == []
    assert _handle(path="/api/chat", query="pid=1", headers=_COOKIE,
                   **_logged_in(chat_provider=rec)).status == 200


def test_chat_post_is_not_a_route():
    rec = ChatRecorder()
    resp = _handle("POST", "/api/chat", body=b"{}", headers=_JSON, chat_provider=rec)
    assert resp.status == 404 and rec.calls == []
