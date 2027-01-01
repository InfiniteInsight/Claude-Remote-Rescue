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


# --------------------------------------------------------------------------
# GET /api/pane
# --------------------------------------------------------------------------

def _pane_payload(pid=4242):
    return {"contract": contracts.PANE_CONTRACT_VERSION, "pid": pid, "session_id": _SID,
            "tmux_session": f"crr-{_SID}", "state": "ok", "detail": "", "text": "> hi",
            "truncated": False, "cols": 80, "rows": 24, "input": "login-required",
            "input_detail": "needs the login", "input_max_chars": 10000, "keys": ["Enter"]}


def test_pane_get_passes_the_pid_to_the_provider_and_returns_its_payload():
    seen = []
    resp = _handle(path="/api/pane", query="pid=4242",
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
    resp = _handle(path="/api/pane", query=query,
                   pane_provider=lambda pid: called.append(pid) or _pane_payload())
    assert resp.status == 400
    assert called == []


def test_pane_get_ignores_every_parameter_but_the_pid():
    # Nothing a client sends can name a tmux session: the provider is only
    # ever handed an int.
    seen = []
    resp = _handle(path="/api/pane",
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
