"""Web dashboard request-handler tests (pure core, no http.server).

The security gate is the point of these tests: the Host allowlist (DNS-
rebinding defense), loopback-only intent, no-store self-heal headers, and
the versioned /api/sessions contract. The handler is a pure function of
(method, path, headers) so every branch is testable with fake requests.
"""

import html
import json
import re

import pytest

from crr.core import contracts
from crr.core import web


# --------------------------------------------------------------------------
# Host allowlist — the DNS-rebinding defense (exact + *.ts.net suffix)
# --------------------------------------------------------------------------

ALLOWED = {"localhost", "127.0.0.1", "hedylamarr"}
SUFFIXES = (".ts.net",)


@pytest.mark.parametrize("host", [
    "localhost",
    "127.0.0.1",
    "hedylamarr",
    "LOCALHOST",                       # case-insensitive
    "localhost:8377",                  # port stripped
    "host.tail3af2d9.ts.net",          # valid tailnet suffix
    "host.tail3af2d9.ts.net:443",      # suffix + port
])
def test_host_allowed_accepts_valid(host):
    assert web.host_allowed(host, ALLOWED, SUFFIXES) is True


@pytest.mark.parametrize("host", [
    "",                                # missing Host => reject
    "evil.com",
    "evil.ts.net.attacker.com",        # suffix must be at the END
    "ts.net",                          # bare apex is not *.ts.net
    "notlocalhost",
    "127.0.0.1.evil.com",
])
def test_host_allowed_rejects_invalid(host):
    assert web.host_allowed(host, ALLOWED, SUFFIXES) is False


# --------------------------------------------------------------------------
# Request routing + headers
# --------------------------------------------------------------------------

def _payload():
    # Minimal shape — auth fields omitted (routing tests, not contract conformance).
    return {"contract": 1, "sessions": []}


def _handle(method="GET", path="/", host="localhost", provider=None,
            body=b"", headers=None, action_provider=None,
            untracked_provider=None, discoverable_provider=None, sid_action_provider=None,
            recall_provider=None, exclusions_provider=None, exclusions_writer=None,
            settings_provider=None, settings_writer=None, qr_svg_provider=None,
            machines_provider=None, reauth_provider=None, reauth_code_provider=None,
            tunnel_provider=None, tunnel_writer=None, tunnel_action_provider=None,
            dirs_provider=None, new_session_provider=None, mkdir_provider=None,
            pins_provider=None, clone_provider=None,
            query="", auth_enabled=False, auth_check=None, setup_mode=False,
            login_provider=None,
            logout_provider=None, dashboard_auth_provider=None, bootstrap_state=None):
    h = {"Host": host}
    if headers:
        h.update(headers)
    return web.handle_request(
        method, path, h, body,
        sessions_provider=provider or _payload,
        action_provider=action_provider,
        untracked_provider=untracked_provider,
        discoverable_provider=discoverable_provider,
        sid_action_provider=sid_action_provider,
        recall_provider=recall_provider,
        exclusions_provider=exclusions_provider,
        exclusions_writer=exclusions_writer,
        settings_provider=settings_provider,
        settings_writer=settings_writer,
        qr_svg_provider=qr_svg_provider,
        machines_provider=machines_provider,
        reauth_provider=reauth_provider,
        reauth_code_provider=reauth_code_provider,
        tunnel_provider_fn=tunnel_provider,
        tunnel_writer=tunnel_writer,
        tunnel_action_provider=tunnel_action_provider,
        dirs_provider=dirs_provider,
        new_session_provider=new_session_provider,
        mkdir_provider=mkdir_provider,
        pins_provider=pins_provider,
        clone_provider=clone_provider,
        query=query,
        allowed_hosts=ALLOWED,
        allowed_suffixes=SUFFIXES,
        auth_enabled=auth_enabled,
        auth_check=auth_check,
        setup_mode=setup_mode,
        login_provider=login_provider,
        logout_provider=logout_provider,
        dashboard_auth_provider=dashboard_auth_provider,
        bootstrap_state=bootstrap_state,
    )


_RECALL_SID = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"


def test_discoverable_endpoint_passes_paging_and_filter_to_provider():
    seen = []

    def disc(query, offset, limit):
        seen.append((query, offset, limit))
        return {"rows": [], "total": 2856, "filtered": 3, "offset": offset, "limit": limit}

    resp = _handle(path="/api/discoverable", query="q=payments&offset=40&limit=20",
                   discoverable_provider=disc)
    assert resp.status == 200
    assert seen == [("payments", 40, 20)]
    body = json.loads(resp.body)
    assert body["total"] == 2856 and body["filtered"] == 3  # both reported, no silent cap


def test_discoverable_endpoint_defaults_and_rejects_junk_paging():
    seen = []
    disc = lambda q, o, l: seen.append((q, o, l)) or {"rows": [], "total": 0, "filtered": 0,
                                                      "offset": o, "limit": l}
    _handle(path="/api/discoverable", discoverable_provider=disc)          # no params
    assert seen[-1][1] == 0 and seen[-1][2] > 0                            # sane defaults
    _handle(path="/api/discoverable", query="offset=-5&limit=abc", discoverable_provider=disc)
    assert seen[-1][1] >= 0 and seen[-1][2] > 0                            # junk -> defaults


def test_recall_endpoint_passes_query_and_sid_to_provider():
    seen = []

    def recall(q, sid):
        seen.append((q, sid))
        return {"matches": [{"role": "user", "text": "a fox", "session_id": _RECALL_SID}],
                "scanned": 1, "skipped": 0}

    resp = _handle(path="/api/recall", query=f"q=fox&sid={_RECALL_SID}", recall_provider=recall)
    assert resp.status == 200
    assert resp.headers["Content-Type"] == "application/json"
    assert seen == [("fox", _RECALL_SID)]
    assert json.loads(resp.body)["scanned"] == 1


def test_recall_without_sid_searches_globally():
    seen = []
    resp = _handle(path="/api/recall", query="q=fox",
                   recall_provider=lambda q, sid: seen.append((q, sid)) or {"matches": [], "scanned": 0, "skipped": 0})
    assert resp.status == 200
    assert seen == [("fox", None)]  # no sid -> global


def test_recall_empty_or_missing_query_is_400():
    calls = []
    prov = lambda q, sid: calls.append(1) or {"matches": [], "scanned": 0, "skipped": 0}
    assert _handle(path="/api/recall", query="q=", recall_provider=prov).status == 400
    assert _handle(path="/api/recall", query="q=%20%20", recall_provider=prov).status == 400  # whitespace
    assert _handle(path="/api/recall", query="", recall_provider=prov).status == 400  # missing key
    assert calls == []  # never reached the provider


def test_recall_bad_sid_is_400():
    prov = lambda q, sid: {"matches": [], "scanned": 0, "skipped": 0}
    assert _handle(path="/api/recall", query="q=fox&sid=not-a-uuid", recall_provider=prov).status == 400


def test_recall_404_without_provider():
    assert _handle(path="/api/recall", query="q=fox").status == 404


# --------------------------------------------------------------------------
# /api/exclusions — the admin section's read/write (C: dashboard-managed
# discovery exclusions; config.toml stays the user-owned baseline)
# --------------------------------------------------------------------------

def test_exclusions_get_returns_both_owners():
    resp = _handle(path="/api/exclusions",
                   exclusions_provider=lambda: {"configured": [".claude-mem"], "managed": ["scratch"]})
    assert resp.status == 200
    body = json.loads(resp.body)
    # both listed separately: the user must be able to tell which ones the
    # dashboard may edit and which come from their config.toml.
    assert body == {"configured": [".claude-mem"], "managed": ["scratch"]}


def test_exclusions_get_404_without_provider():
    assert _handle(path="/api/exclusions").status == 404


def test_exclusions_post_writes_and_returns_the_stored_list():
    seen = []
    resp = _handle(method="POST", path="/api/exclusions", headers=_JSON,
                   body=b'{"dirs": ["scratch", " tmp "]}',
                   exclusions_writer=lambda dirs: seen.append(dirs) or {
                       "configured": [".claude-mem"], "managed": ["scratch", "tmp"]})
    assert resp.status == 200
    assert seen == [["scratch", " tmp "]]
    assert json.loads(resp.body)["managed"] == ["scratch", "tmp"]


def test_exclusions_post_requires_json_content_type():
    # Same CSRF posture as /api/action — this one WRITES TO DISK, so the
    # gate matters at least as much.
    resp = _handle(method="POST", path="/api/exclusions",
                   headers={"Content-Type": "text/plain"}, body=b'{"dirs": []}',
                   exclusions_writer=lambda dirs: {})
    assert resp.status == 415


def test_exclusions_post_rejects_a_bad_payload():
    w = lambda dirs: {}
    assert _handle(method="POST", path="/api/exclusions", headers=_JSON,
                   body=b'not json', exclusions_writer=w).status == 400
    assert _handle(method="POST", path="/api/exclusions", headers=_JSON,
                   body=b'{"dirs": "nope"}', exclusions_writer=w).status == 400


def test_exclusions_post_surfaces_a_writer_rejection_as_400():
    def writer(dirs):
        raise ValueError("too many exclusions (max 100)")

    resp = _handle(method="POST", path="/api/exclusions", headers=_JSON,
                   body=b'{"dirs": ["x"]}', exclusions_writer=writer)
    assert resp.status == 400
    assert b"too many" in resp.body


def test_settings_get_404_without_provider():
    assert _handle(path="/api/settings").status == 404


def test_settings_get_returns_global_value_and_degraded_flag():
    resp = _handle(path="/api/settings", settings_provider=lambda: {
        "autokick": False, "resolved": False, "config_default": True, "degraded": False,
    })
    assert resp.status == 200
    body = json.loads(resp.body)
    assert body == {"autokick": False, "resolved": False, "config_default": True, "degraded": False}


def test_settings_get_surfaces_degraded_so_the_phone_knows_why():
    # A degraded settings store means the watchdog auto-kicks NOTHING
    # (fail-closed, Slice 2) regardless of what `resolved` says here — the
    # modal must be able to tell the user that, not just show a number.
    resp = _handle(path="/api/settings", settings_provider=lambda: {
        "autokick": None, "resolved": True, "config_default": True, "degraded": True,
    })
    assert json.loads(resp.body)["degraded"] is True


def test_settings_post_writes_and_returns_the_stored_value():
    seen = []
    resp = _handle(method="POST", path="/api/settings", headers=_JSON,
                   body=b'{"autokick": false}',
                   settings_writer=lambda v: seen.append(v) or {
                       "autokick": False, "resolved": False, "config_default": True, "degraded": False})
    assert resp.status == 200
    assert seen == [False]
    assert json.loads(resp.body)["resolved"] is False


def test_settings_post_null_clears_the_override():
    seen = []
    resp = _handle(method="POST", path="/api/settings", headers=_JSON,
                   body=b'{"autokick": null}',
                   settings_writer=lambda v: seen.append(v) or {
                       "autokick": None, "resolved": True, "config_default": True, "degraded": False})
    assert resp.status == 200
    assert seen == [None]


def test_settings_post_requires_json_content_type():
    resp = _handle(method="POST", path="/api/settings",
                   headers={"Content-Type": "text/plain"}, body=b'{"autokick": true}',
                   settings_writer=lambda v: {})
    assert resp.status == 415


def test_settings_post_rejects_a_bad_payload():
    w = lambda v: {}
    assert _handle(method="POST", path="/api/settings", headers=_JSON,
                   body=b'not json', settings_writer=w).status == 400
    assert _handle(method="POST", path="/api/settings", headers=_JSON,
                   body=b'{}', settings_writer=w).status == 400
    assert _handle(method="POST", path="/api/settings", headers=_JSON,
                   body=b'{"nope": true}', settings_writer=w).status == 400


def test_settings_post_surfaces_a_writer_rejection_as_400():
    def writer(value):
        raise ValueError("autokick must be a bool or None")

    resp = _handle(method="POST", path="/api/settings", headers=_JSON,
                   body=b'{"autokick": "yes"}', settings_writer=writer)
    assert resp.status == 400
    assert b"bool" in resp.body


def test_settings_post_missing_writer_is_503():
    resp = _handle(method="POST", path="/api/settings", headers=_JSON,
                   body=b'{"autokick": true}')
    assert resp.status == 503


def test_tunnel_get_404_without_provider():
    assert _handle(path="/api/tunnel").status == 404


def test_tunnel_get_returns_provider_payload():
    payload = {
        "contract": contracts.TUNNEL_PAYLOAD_CONTRACT_VERSION,
        "provider": "tailscale", "origin": "configured", "override": None,
        "config_default": "tailscale", "cloudflare_tunnel_name": "",
        "cloudflare_hostname": "", "override_tunnel_name": None,
        "override_hostname": None, "health": "up",
        "health_detail": "tailscale serve is live",
        "url": "https://x.ts.net/", "degraded": False,
    }
    contracts.validate_tunnel_payload(payload)  # the shape is contracted
    resp = _handle(path="/api/tunnel", tunnel_provider=lambda: payload)
    assert resp.status == 200
    assert json.loads(resp.body)["provider"] == "tailscale"


def test_tunnel_post_writes_and_returns_payload():
    seen = {}

    def writer(data):
        seen.update(data)
        return {"contract": contracts.TUNNEL_PAYLOAD_CONTRACT_VERSION,
                "provider": "cloudflare", "origin": "override", "override": "cloudflare",
                "config_default": "tailscale", "cloudflare_tunnel_name": "crr",
                "cloudflare_hostname": "crr.example.com", "override_tunnel_name": "crr",
                "override_hostname": "crr.example.com", "health": "down",
                "health_detail": "unit inactive", "url": "https://crr.example.com/",
                "degraded": False}

    resp = _handle(method="POST", path="/api/tunnel", headers=_JSON,
                   body=json.dumps({
                       "provider": "cloudflare", "cloudflare_tunnel_name": "crr",
                       "cloudflare_hostname": "crr.example.com",
                   }).encode("utf-8"),
                   tunnel_writer=writer)
    assert resp.status == 200
    assert seen["provider"] == "cloudflare"


def test_tunnel_post_rejects_bad_shape_and_bad_value():
    def bad_writer(_data):
        raise ValueError("bad provider")

    resp = _handle(method="POST", path="/api/tunnel", headers=_JSON,
                   body=b'{"nope": 1}', tunnel_writer=bad_writer)
    assert resp.status == 400  # missing keys rejected before the writer runs

    resp = _handle(method="POST", path="/api/tunnel", headers=_JSON,
                   body=json.dumps({
                       "provider": "ngrok", "cloudflare_tunnel_name": None,
                       "cloudflare_hostname": None,
                   }).encode("utf-8"),
                   tunnel_writer=bad_writer)
    assert resp.status == 400 and b"bad provider" in resp.body


def test_tunnel_post_missing_writer_is_503():
    resp = _handle(method="POST", path="/api/tunnel", headers=_JSON,
                   body=json.dumps({
                       "provider": "cloudflare", "cloudflare_tunnel_name": "crr",
                       "cloudflare_hostname": "crr.example.com",
                   }).encode("utf-8"))
    assert resp.status == 503


def test_tunnel_action_up_dispatches_and_returns_result():
    calls = []

    def actor(action):
        calls.append(action)
        return {"ok": True, "message": "started", "tunnel": {"provider": "cloudflare"}}

    resp = _handle(method="POST", path="/api/tunnel-action", headers=_JSON,
                   body=json.dumps({"action": "up"}).encode("utf-8"),
                   tunnel_action_provider=actor)
    assert resp.status == 200 and calls == ["up"]


def test_tunnel_action_rejects_unknown_action_before_provider():
    resp = _handle(method="POST", path="/api/tunnel-action", headers=_JSON,
                   body=json.dumps({"action": "restart"}).encode("utf-8"),
                   tunnel_action_provider=lambda a: (_ for _ in ()).throw(
                       AssertionError("must not run")))
    assert resp.status == 400


def test_tunnel_action_failure_is_200_with_ok_false():
    # A refused start (missing prereqs) is a RESULT, not a transport error:
    # the modal shows the message; only transport/shape problems are 4xx.
    resp = _handle(method="POST", path="/api/tunnel-action", headers=_JSON,
                   body=json.dumps({"action": "up"}).encode("utf-8"),
                   tunnel_action_provider=lambda a: {"ok": False, "message": "missing prereqs",
                                                      "tunnel": {}})
    assert resp.status == 200 and json.loads(resp.body)["ok"] is False


def test_tunnel_action_missing_provider_is_503():
    resp = _handle(method="POST", path="/api/tunnel-action", headers=_JSON,
                   body=json.dumps({"action": "up"}).encode("utf-8"))
    assert resp.status == 503


def test_disallowed_host_is_403_before_anything_else():
    resp = _handle(host="evil.com", path="/api/sessions")
    assert resp.status == 403


def test_all_responses_are_no_store():
    # The self-heal depends on the browser never caching the page or APIs.
    for path in ("/", "/api/sessions", "/api/version"):
        resp = _handle(path=path)
        assert resp.headers.get("Cache-Control") == "no-store"


def test_get_root_serves_html_page_with_version_substituted():
    resp = _handle(path="/")
    assert resp.status == 200
    assert resp.headers["Content-Type"].startswith("text/html")
    body = resp.body.decode()
    assert "@PAGE_VERSION@" not in body            # placeholder substituted
    assert str(web.PAGE_VERSION) in body


def test_get_sessions_returns_the_contract_payload():
    resp = _handle(path="/api/sessions", provider=lambda: {"contract": 1, "sessions": [{"pid": 7}]})
    assert resp.status == 200
    assert resp.headers["Content-Type"] == "application/json"
    assert json.loads(resp.body)["sessions"] == [{"pid": 7}]


def test_get_version_matches_page_version():
    resp = _handle(path="/api/version")
    assert json.loads(resp.body) == {"version": web.PAGE_VERSION}


def test_diagnostics_endpoint_uses_provider_lazily():
    calls = []
    def diag():
        calls.append(1)
        return {"contract": 1, "source": "journald", "degraded": []}
    resp = web.handle_request(
        "GET", "/api/diagnostics", {"Host": "localhost"},
        sessions_provider=_payload, diagnostics_provider=diag,
        allowed_hosts=ALLOWED, allowed_suffixes=SUFFIXES,
    )
    assert resp.status == 200
    assert json.loads(resp.body)["source"] == "journald"
    assert calls == [1]  # only called when the endpoint is hit


def test_diagnostics_endpoint_404_without_provider():
    assert _handle(path="/api/diagnostics").status == 404


# --------------------------------------------------------------------------
# GET /api/untracked — the last N untracked/detmuxed archive records (C2)
# --------------------------------------------------------------------------

_UNTRACKED_ITEM = {
    "session_id": "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d",
    "sid8": "8a1b2c3d",
    "cwd": "/home/u/proj",
    "archived_at": "2026-08-01T00:00:00+00:00",
    "last_prompt": "the last thing I typed",
}


def test_untracked_endpoint_uses_provider_lazily():
    calls = []

    def untracked(query, offset, limit):
        calls.append(1)
        return {"rows": [_UNTRACKED_ITEM], "total": 1, "filtered": 1,
                "offset": offset, "limit": limit}

    resp = _handle(path="/api/untracked", untracked_provider=untracked)
    assert resp.status == 200
    assert resp.headers["Content-Type"] == "application/json"
    body = json.loads(resp.body)
    assert body["rows"] == [_UNTRACKED_ITEM]
    # last_prompt IS present now: cli._untracked_view reads it from the
    # untracked session's on-disk transcript (parity with the discoverable
    # panel), so the retrack panel can show what each candidate was about.
    assert set(body["rows"][0]) == {"session_id", "sid8", "cwd", "archived_at", "last_prompt"}
    assert calls == [1]  # only called when the endpoint is hit


def test_untracked_endpoint_pages_and_filters_like_discoverable():
    seen = []
    prov = lambda q, o, l: seen.append((q, o, l)) or {"rows": [], "total": 30, "filtered": 2,
                                                     "offset": o, "limit": l}
    resp = _handle(path="/api/untracked", query="q=proj&offset=20&limit=20",
                   untracked_provider=prov)
    assert seen == [("proj", 20, 20)]
    body = json.loads(resp.body)
    assert body["total"] == 30 and body["filtered"] == 2   # no silent cap


def test_untracked_endpoint_404_without_provider():
    assert _handle(path="/api/untracked").status == 404


# --------------------------------------------------------------------------
# GET /api/host-crash-loop — sessions the host-death cap parked (#147)
# --------------------------------------------------------------------------

def test_host_crash_loop_endpoint_uses_provider_lazily_and_pages():
    seen = []

    def prov(q, o, limit):
        seen.append((q, o, limit))
        return {"rows": [_UNTRACKED_ITEM], "total": 9, "filtered": 1,
                "offset": o, "limit": limit}

    resp = web.handle_request(
        "GET", "/api/host-crash-loop", {"Host": "localhost"}, b"",
        sessions_provider=_payload, host_crash_loop_provider=prov,
        query="q=proj&offset=0&limit=20", allowed_hosts=ALLOWED, allowed_suffixes=SUFFIXES)
    assert resp.status == 200
    body = json.loads(resp.body)
    assert body["rows"] == [_UNTRACKED_ITEM]
    assert body["total"] == 9 and body["filtered"] == 1   # no silent cap
    assert seen == [("proj", 0, 20)]                    # only when the panel asks


def test_host_crash_loop_endpoint_404_without_provider():
    resp = web.handle_request(
        "GET", "/api/host-crash-loop", {"Host": "localhost"}, b"",
        sessions_provider=_payload, allowed_hosts=ALLOWED, allowed_suffixes=SUFFIXES)
    assert resp.status == 404


# --------------------------------------------------------------------------
# GET /api/discoverable — untracked transcripts (T-C, C3)
# --------------------------------------------------------------------------

_DISCOVERABLE_ITEM = {
    "session_id": "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d",
    "sid8": "8a1b2c3d",
    "cwd": "/home/u/proj",
    "last_active": "2026-08-01T00:00:00+00:00",
    "transcript_bytes": 123,
    "last_prompt": "hi",
}


def test_discoverable_endpoint_uses_provider_lazily():
    calls = []

    def discoverable(query, offset, limit):
        calls.append(1)
        return {"rows": [_DISCOVERABLE_ITEM], "total": 1, "filtered": 1,
                "offset": offset, "limit": limit}

    resp = _handle(path="/api/discoverable", discoverable_provider=discoverable)
    assert resp.status == 200
    assert resp.headers["Content-Type"] == "application/json"
    body = json.loads(resp.body)
    assert body["rows"] == [_DISCOVERABLE_ITEM]
    assert set(body["rows"][0]) == {
        "session_id", "sid8", "cwd", "last_active", "transcript_bytes", "last_prompt",
    }
    assert calls == [1]  # only called when the endpoint is hit


def test_discoverable_endpoint_404_without_provider():
    assert _handle(path="/api/discoverable").status == 404


def test_unknown_path_is_404():
    assert _handle(path="/nope").status == 404


def test_unsupported_method_is_405():
    assert _handle(method="DELETE", path="/").status == 405


# --------------------------------------------------------------------------
# POST /api/action — session ops with the CSRF/validation gate
# --------------------------------------------------------------------------

_JSON = {"Content-Type": "application/json"}


def _post(payload=None, host="localhost", headers=None, action_provider=None, raw=None):
    body = raw if raw is not None else json.dumps(payload or {}).encode()
    return _handle(method="POST", path="/api/action", host=host,
                   body=body, headers=headers if headers is not None else _JSON,
                   action_provider=action_provider)


def test_post_action_dispatches_and_returns_result():
    seen = {}
    def act(op, pid):
        seen["call"] = (op, pid)
        return True, f"reopened {pid}", False
    resp = _post({"op": "reopen", "pid": 42}, action_provider=act)
    assert resp.status == 200
    assert seen["call"] == ("reopen", 42)
    assert json.loads(resp.body) == {"contract": web.contracts.ACTION_CONTRACT_VERSION, "ok": True,
        "message": "reopened 42", "degraded": False}


def test_post_action_gate_refusal_is_409():
    resp = _post({"op": "close", "pid": 42}, action_provider=lambda o, p: (False, "is live", False))
    assert resp.status == 409
    assert json.loads(resp.body)["ok"] is False


def test_post_without_json_content_type_is_415():
    resp = _post({"op": "remove", "pid": 42}, headers={}, action_provider=lambda o, p: (True, "ok", False))
    assert resp.status == 415


def test_post_bad_json_is_400():
    resp = _post(raw=b"{not json", action_provider=lambda o, p: (True, "ok", False))
    assert resp.status == 400


@pytest.mark.parametrize("payload", [
    {"op": "nuke", "pid": 42},       # unknown op
    {"op": "reopen", "pid": "42"},   # pid not an int
    {"op": "reopen", "pid": -1},     # non-positive
    {"op": "reopen", "pid": True},   # bool is not a real pid
    {"op": "reopen"},                # missing pid
    {"pid": 42},                     # missing op
])
def test_post_invalid_op_or_pid_is_400(payload):
    resp = _post(payload, action_provider=lambda o, p: (True, "should-not-run", False))
    assert resp.status == 400


def test_post_disallowed_host_is_403_before_dispatch():
    called = []
    resp = _post({"op": "remove", "pid": 42}, host="evil.com",
                 action_provider=lambda o, p: called.append(1) or (True, "ok", False))
    assert resp.status == 403
    assert called == []  # never dispatched


def test_actions_include_kick_and_close():
    from crr.core import web
    assert "kick" in web.ACTIONS
    assert "close" in web.ACTIONS


def test_actions_include_untrack():
    from crr.core import web
    assert "untrack" in web.ACTIONS


def test_actions_include_detmux():
    # Deprecated alias — the dashboard button now posts "untrack", but the
    # server must keep accepting "detmux" for back-compat.
    from crr.core import web
    assert "detmux" in web.ACTIONS


def test_actions_include_untmux():
    from crr.core import web
    assert "untmux" in web.ACTIONS


def test_post_kick_is_accepted_and_dispatched():
    from crr.core import web
    seen = {}
    def action_provider(op, pid):
        seen["op"], seen["pid"] = op, pid
        return True, "kicked 5 (resuming the same conversation)", False
    resp = web.handle_request(
        "POST", "/api/action",
        {"Host": "localhost", "Content-Type": "application/json"},
        b'{"op":"kick","pid":5}',
        sessions_provider=lambda: {"contract": 2, "sessions": []},
        action_provider=action_provider,
        allowed_hosts={"localhost"}, allowed_suffixes=(),
    )
    assert resp.status == 200
    assert seen == {"op": "kick", "pid": 5}


def test_post_untrack_is_accepted_and_dispatched():
    seen = {}
    def act(op, pid):
        seen["call"] = (op, pid)
        return True, "de-tmuxed 42: attached crr-8a1b2c3d in a tab; crr no longer manages it", False
    resp = _post({"op": "untrack", "pid": 42}, action_provider=act)
    assert resp.status == 200
    assert seen["call"] == ("untrack", 42)


def test_post_detmux_is_accepted_and_dispatched():
    # Deprecated alias must still round-trip through /api/action.
    seen = {}
    def act(op, pid):
        seen["call"] = (op, pid)
        return True, "de-tmuxed 42: attached crr-8a1b2c3d in a tab; crr no longer manages it", False
    resp = _post({"op": "detmux", "pid": 42}, action_provider=act)
    assert resp.status == 200
    assert seen["call"] == ("detmux", 42)
    assert json.loads(resp.body) == {
        "contract": web.contracts.ACTION_CONTRACT_VERSION,
        "ok": True,
        "message": "de-tmuxed 42: attached crr-8a1b2c3d in a tab; crr no longer manages it",
        "degraded": False,
    }


def test_post_untmux_is_accepted_and_dispatched():
    seen = {}
    def act(op, pid):
        seen["call"] = (op, pid)
        return True, "un-tmuxed 42: claude --resume in a new tab; crr no longer manages it", False
    resp = _post({"op": "untmux", "pid": 42}, action_provider=act)
    assert resp.status == 200
    assert seen["call"] == ("untmux", 42)
    assert json.loads(resp.body) == {
        "contract": web.contracts.ACTION_CONTRACT_VERSION,
        "ok": True,
        "message": "un-tmuxed 42: claude --resume in a new tab; crr no longer manages it",
        "degraded": False,
    }


def test_post_to_non_action_path_is_404():
    resp = _handle(method="POST", path="/api/other", body=b"{}", headers=_JSON)
    assert resp.status == 404


def test_post_action_still_rejects_a_bad_pid_unchanged():
    # /api/sid-action is a SEPARATE route (C2) — must not weaken the
    # existing pid-keyed /api/action's strict validation.
    resp = _post({"op": "reopen", "pid": "not-an-int"},
                 action_provider=lambda o, p: (True, "should-not-run", False))
    assert resp.status == 400


# --------------------------------------------------------------------------
# POST /api/sid-action — sid-keyed ops (C2), separate from /api/action
# --------------------------------------------------------------------------

_VALID_SID = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"


def _post_sid(payload=None, host="localhost", headers=None, sid_action_provider=None, raw=None):
    body = raw if raw is not None else json.dumps(payload or {}).encode()
    return _handle(method="POST", path="/api/sid-action", host=host,
                   body=body, headers=headers if headers is not None else _JSON,
                   sid_action_provider=sid_action_provider)


def test_sid_actions_include_retrack():
    assert "retrack" in web.SID_ACTIONS


def test_post_sid_action_restore_host_crash_loop_dispatches():
    # #147: the dashboard's Restore button on a crash-loop-parked row.
    assert "restore-host-crash-loop" in web.SID_ACTIONS
    seen = {}

    def act(op, sid):
        seen["call"] = (op, sid)
        return True, "restored", False

    resp = _post_sid({"op": "restore-host-crash-loop", "sid": _VALID_SID},
                     sid_action_provider=act)
    assert resp.status == 200
    assert seen["call"] == ("restore-host-crash-loop", _VALID_SID)


def test_sid_actions_include_adopt():
    assert "adopt" in web.SID_ACTIONS


def test_sid_actions_include_autokick_on_and_off():
    assert "autokick-on" in web.SID_ACTIONS
    assert "autokick-off" in web.SID_ACTIONS


def test_post_sid_action_autokick_on_dispatches_and_returns_result():
    seen = {}

    def act(op, sid):
        seen["call"] = (op, sid)
        return True, "auto-kick enabled for this session", False

    resp = _post_sid({"op": "autokick-on", "sid": _VALID_SID}, sid_action_provider=act)
    assert resp.status == 200
    assert seen["call"] == ("autokick-on", _VALID_SID)
    assert json.loads(resp.body)["ok"] is True


def test_post_sid_action_autokick_off_dispatches_and_returns_result():
    seen = {}

    def act(op, sid):
        seen["call"] = (op, sid)
        return True, "auto-kick disabled for this session", False

    resp = _post_sid({"op": "autokick-off", "sid": _VALID_SID}, sid_action_provider=act)
    assert resp.status == 200
    assert seen["call"] == ("autokick-off", _VALID_SID)
    assert json.loads(resp.body)["ok"] is True


def test_post_sid_action_autokick_rejects_non_uuid_sid():
    resp = _post_sid({"op": "autokick-on", "sid": "not-a-uuid"},
                     sid_action_provider=lambda o, s: (True, "should-not-run"))
    assert resp.status == 400


def test_sid_actions_include_skip_permissions_on_and_off():
    assert "skip-permissions-on" in web.SID_ACTIONS
    assert "skip-permissions-off" in web.SID_ACTIONS


def test_post_sid_action_skip_permissions_on_dispatches():
    seen = {}

    def act(op, sid):
        seen["call"] = (op, sid)
        return True, "--dangerously-skip-permissions enabled", False

    resp = _post_sid({"op": "skip-permissions-on", "sid": _VALID_SID},
                     sid_action_provider=act)
    assert resp.status == 200
    assert seen["call"] == ("skip-permissions-on", _VALID_SID)
    assert json.loads(resp.body)["ok"] is True


def test_post_sid_action_skip_permissions_off_dispatches():
    seen = {}

    def act(op, sid):
        seen["call"] = (op, sid)
        return True, "--dangerously-skip-permissions disabled", False

    resp = _post_sid({"op": "skip-permissions-off", "sid": _VALID_SID},
                     sid_action_provider=act)
    assert resp.status == 200
    assert seen["call"] == ("skip-permissions-off", _VALID_SID)
    assert json.loads(resp.body)["ok"] is True


def test_post_sid_action_adopt_dispatches_and_returns_result():
    seen = {}

    def act(op, sid):
        seen["call"] = (op, sid)
        return True, f"adopted {sid[:8]} — now tracked as recoverable", False

    resp = _post_sid({"op": "adopt", "sid": _VALID_SID}, sid_action_provider=act)
    assert resp.status == 200
    assert seen["call"] == ("adopt", _VALID_SID)
    assert json.loads(resp.body) == {"contract": web.contracts.ACTION_CONTRACT_VERSION, "ok": True,
        "message": f"adopted {_VALID_SID[:8]} — now tracked as recoverable", "degraded": False}


def test_post_sid_action_adopt_gate_refusal_is_409():
    resp = _post_sid({"op": "adopt", "sid": _VALID_SID},
                     sid_action_provider=lambda o, s: (False, "not discoverable", False))
    assert resp.status == 409
    assert json.loads(resp.body)["ok"] is False


def test_post_sid_action_dispatches_and_returns_result():
    seen = {}

    def act(op, sid):
        seen["call"] = (op, sid)
        return True, f"retracked {sid[:8]}", False

    resp = _post_sid({"op": "retrack", "sid": _VALID_SID}, sid_action_provider=act)
    assert resp.status == 200
    assert seen["call"] == ("retrack", _VALID_SID)
    assert json.loads(resp.body) == {"contract": web.contracts.ACTION_CONTRACT_VERSION, "ok": True,
        "message": f"retracked {_VALID_SID[:8]}", "degraded": False}


def test_post_sid_action_gate_refusal_is_409():
    resp = _post_sid({"op": "retrack", "sid": _VALID_SID},
                     sid_action_provider=lambda o, s: (False, "no archived session", False))
    assert resp.status == 409
    assert json.loads(resp.body)["ok"] is False


def test_post_sid_action_rejects_unknown_op():
    resp = _post_sid({"op": "nuke", "sid": _VALID_SID},
                     sid_action_provider=lambda o, s: (True, "should-not-run"))
    assert resp.status == 400


@pytest.mark.parametrize("sid", [
    "not-a-uuid",
    "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d\n",  # trailing newline must not slip through
    123,
    None,
])
def test_post_sid_action_rejects_a_non_uuid_sid(sid):
    resp = _post_sid({"op": "retrack", "sid": sid},
                     sid_action_provider=lambda o, s: (True, "should-not-run"))
    assert resp.status == 400


def test_post_sid_action_rejects_missing_sid():
    resp = _post_sid({"op": "retrack"}, sid_action_provider=lambda o, s: (True, "should-not-run"))
    assert resp.status == 400


def test_post_sid_action_without_json_content_type_is_415():
    resp = _post_sid({"op": "retrack", "sid": _VALID_SID}, headers={},
                     sid_action_provider=lambda o, s: (True, "ok"))
    assert resp.status == 415


def test_post_sid_action_bad_json_is_400():
    resp = _post_sid(raw=b"{not json", sid_action_provider=lambda o, s: (True, "ok"))
    assert resp.status == 400


def test_post_sid_action_missing_provider_is_503():
    resp = _post_sid({"op": "retrack", "sid": _VALID_SID})
    assert resp.status == 503


def test_post_sid_action_disallowed_host_is_403_before_dispatch():
    called = []
    resp = _post_sid({"op": "retrack", "sid": _VALID_SID}, host="evil.com",
                     sid_action_provider=lambda o, s: called.append(1) or (True, "ok"))
    assert resp.status == 403
    assert called == []


def test_options_preflight_is_rejected():
    # The CSRF defense relies on the forced preflight failing. There is no
    # do_OPTIONS handler; guard that a future one can't silently reopen it.
    assert _handle(method="OPTIONS", path="/api/action").status == 405


# --------------------------------------------------------------------------
# Poll/version intervals: config, not magic numbers (audit P5).
# --------------------------------------------------------------------------

def test_render_page_substitutes_poll_intervals_from_defaults():
    """[audit P5] page intervals must be config, not magic numbers."""
    page = web.render_page()
    assert "@POLL_MS@" not in page and "@VERSION_MS@" not in page
    assert "var POLL_MS = 5000;" in page          # 5 s default * 1000
    assert "var VERSION_MS = 30000;" in page      # 30 s default * 1000


def test_render_page_honors_configured_intervals():
    page = web.render_page(poll_seconds=7, version_check_seconds=60)
    assert "var POLL_MS = 7000;" in page
    assert "var VERSION_MS = 60000;" in page


def test_handle_request_serves_configured_intervals():
    resp = web.handle_request(
        "GET", "/", {"Host": "127.0.0.1"},
        sessions_provider=lambda: {}, allowed_hosts={"127.0.0.1"},
        allowed_suffixes=(), poll_seconds=7, version_check_seconds=60,
    )
    assert b"var POLL_MS = 7000;" in resp.body


# --------------------------------------------------------------------------
# Confirm-arm / notice / stale-reload / diag-error-cap: config, not magic
# numbers (audit P5, findings F2/F3/F4). Mirrors the poll_seconds pattern.
# --------------------------------------------------------------------------

def test_render_page_substitutes_timing_and_cap_from_defaults():
    page = web.render_page()
    assert "@CONFIRM_ARM_MS@" not in page
    assert "@NOTICE_MS@" not in page
    assert "@RELOAD_DELAY_MS@" not in page
    assert "@DIAG_ERR_CAP@" not in page
    assert "var CONFIRM_ARM_MS = 4000;" in page   # 4 s default * 1000
    assert "var NOTICE_MS = 3000;" in page        # 3 s default * 1000
    assert "var RELOAD_DELAY_MS = 800;" in page   # already ms
    assert "var DIAG_ERR_CAP = 20;" in page        # a count, not a time


def test_render_page_honors_configured_timing_and_cap():
    page = web.render_page(
        confirm_arm_seconds=9, notice_seconds=2,
        reload_delay_ms=500, diag_error_display_cap=5,
    )
    assert "var CONFIRM_ARM_MS = 9000;" in page
    assert "var NOTICE_MS = 2000;" in page
    assert "var RELOAD_DELAY_MS = 500;" in page
    assert "var DIAG_ERR_CAP = 5;" in page


def test_handle_request_serves_configured_timing_and_cap():
    resp = web.handle_request(
        "GET", "/", {"Host": "127.0.0.1"},
        sessions_provider=lambda: {}, allowed_hosts={"127.0.0.1"},
        allowed_suffixes=(),
        confirm_arm_seconds=9, notice_seconds=2,
        reload_delay_ms=500, diag_error_display_cap=5,
    )
    assert b"var CONFIRM_ARM_MS = 9000;" in resp.body
    assert b"var DIAG_ERR_CAP = 5;" in resp.body


# --------------------------------------------------------------------------
# node --check gate: every <script> in the served page must parse.
# --------------------------------------------------------------------------

def test_page_discoverable_is_a_modal_with_paging_and_filter():
    page = web.render_page()
    assert 'id="disc-modal"' in page          # modal shell
    assert 'id="disc-filter"' in page         # filter input
    assert 'id="disc-prev"' in page and 'id="disc-next"' in page   # pagination
    assert "discState" in page                # {query, offset} paging state
    assert "offset=" in page and "limit=" in page                  # server-side paging
    # filter placeholder must say WHAT it filters (it is not full-text search)
    assert "directory or id" in page


def test_page_discoverable_warns_when_a_row_is_still_running():
    """The duplicate hazard: adopting a conversation that is still live starts
    a SECOND claude on it. The row must say so and steer to Take over."""
    page = web.render_page()
    assert "r.running" in page
    assert "running (untracked)" in page
    # the label must say crr is NOT managing it — "running now" alone reads
    # like "already tracked", which is the opposite of the truth.
    assert "crr is not tracking" in page


def test_page_discoverable_reports_total_and_filtered_counts():
    # no silent caps: a paged/filtered view must never read as "that's all"
    page = web.render_page()
    assert ".total" in page
    assert ".filtered" in page


def test_page_buttons_have_explanatory_tooltips():
    """Every action button explains itself on hover — the labels alone
    ('Un-tmux', 'Adopt') don't tell a new user what will happen."""
    page = web.render_page()
    assert "BUTTON_HELP" in page
    for label in ("Reopen", "Remove", "Close",
                  "Untrack", "Un-tmux", "Search", "Retrack", "Adopt", "Take over"):
        assert '"' + label + '":' in page, label
    # the helper actually applies them
    assert "BUTTON_HELP[" in page


def test_page_panel_toggles_have_tooltips():
    page = web.render_page()
    for el_id in ("diag-btn", "untracked-btn", "discoverable-btn", "recall-all-btn"):
        # each toggle carries a title= in the markup
        assert el_id in page
    assert page.count("title=") >= 4


def test_page_cards_label_every_field():
    """UX: bare values ('verified', a naked uuid8, a relative time) don't tell
    a new user what they are. Every card field carries a dim inline label."""
    page = web.render_page()
    for label in ('"pid "', '"sid "', '"sid:"', '"dir"', '"last"', '"model"', '"you said"'):
        assert label in page, label
    assert "fieldLabel" in page  # the shared label-element helper


def test_page_legend_explains_sid_provenance():
    # injected/guessed/verified is load-bearing (it downgrades duplicate
    # warnings) — the legend must say what the three values mean.
    page = web.render_page()
    assert "injected" in page
    assert "guessed" in page
    assert "verified" in page


def test_page_shows_claudes_preceding_reply():
    page = web.render_page()
    assert "s.last_reply" in page
    assert 'fieldLabel("claude")' in page


def test_page_duplicate_edge_colour_is_per_group():
    """Every duplicate used to share one hardcoded hue, so unrelated pairs
    looked related. The edge colour now derives from duplicate_group."""
    page = web.render_page()
    assert "colorFor(s.duplicate_group)" in page
    # uncertain still overrides to amber — the weaker claim wins
    assert ".card.dup-uncertain { border-left-color: #e0a53b !important; }" in page


def test_page_stacks_duplicate_cards_with_a_fan_out_toggle():
    page = web.render_page()
    assert "function renderStacked(" in page
    assert "dup-stack" in page and "dup-toggle" in page
    assert "expandedDups" in page          # open/closed survives the 5s poll
    assert "function stackTop(" in page    # the actionable card sits on top


def test_worktree_sessions_group_under_their_parent_repo():
    # #31: a worktree checkout is a side branch — tagged with its name and
    # demoted into a per-repo group below the main threads in the flat view.
    page = web.load_page()
    assert "function worktreeInfo(cwd)" in page
    assert "worktrees/" in page  # the marker the split keys on
    assert "worktree-badge" in page
    assert "worktree-head" in page


def test_notice_can_be_dismissed_and_copies_the_attach_command():
    # A degraded "no tab" reopen returns a sticky notice carrying
    # `tmux attach -t <name>`; it must be dismissable (×) and offer a Copy
    # button beside the command, not sit forever as unselectable text.
    page = web.load_page()
    assert "notice-close" in page
    assert "notice-copy" in page
    assert 'x.textContent = "×"' in page
    assert "/tmux attach -t [\\w-]+/" in page  # the command it lifts out to copy
    assert "navigator.clipboard" in page


def test_page_shows_a_session_the_watchdog_is_leaving_alone():
    # (#159) The card reads "crashed" with no sign the watchdog is holding off.
    page = web.render_page()
    assert "s.running_elsewhere" in page
    assert '"running elsewhere"' in page
    # Reopen starts a second copy here, so it has to be confirmed.
    assert 'addBtn("Reopen", "reopen", true, true)' in page


def test_page_offers_take_over_on_an_adopted_running_session():
    # (#158) It leaves Discoverable once adopted, so the card is the only home.
    page = web.render_page()
    assert "if (s.can_take_over)" in page
    # Confirm-gated, and routed to the sid endpoint: /api/action has no such op.
    assert 'addBtn("Take over", "takeover", true, true, function (b)' in page
    assert 'sidAction("takeover", s.session_id' in page
    assert "if (run) { run(b); }" in page


def test_page_take_over_shows_progress_and_stays_disabled_across_polls():
    # (#164) Take over can wait out close_grace_seconds. sidAction says so, and
    # remembers the op is in flight so a button a poll rebuilt comes back
    # disabled instead of inviting a second request.
    page = web.render_page()
    assert "var sidBusy = {};" in page
    assert "function sidBusyMark(btn, op, sid)" in page
    assert 'sidBusyMark(addBtn("Take over", "takeover", true, true, function (b)' in page
    assert "sidBusyMark(btn, a.op, r.session_id);" in page
    # A second request for the same op on the same sid is not sent.
    assert "if (sidBusy[key]) return;" in page
    # The in-flight notice is sticky, like action()'s (#53).
    assert "SID_WORKING[op].notice" in page
    assert "Taking over" in page


def test_page_version_is_91():
    """v91: the New session picker gains its extras: an optional first prompt
    (or the login reason in its place), the running count against the
    session limit, New folder, Clone and pinned folders, all driven by the
    one /api/dirs answer. tests/test_picker_page.py covers their behaviour.
    The Terminal view's input hint is shortened to fit a phone.
    (v90: a Chat button on each card opens the session view: a Chat tab
    (the conversation, from /api/chat) and a Terminal tab (the pane, from
    /api/pane), typing through /api/pane-input only while the server's last
    answer allows it. tests/test_session_view_page.py covers its behaviour.)
    (v89: the Show dropdown filters by each card state, every option carrying
    its count, and a card shows the Claude Code version its running
    process reports (`claude_version`, sessions v22).)
    (v88: a keep-awake badge in the header says whether crr is holding the
    machine awake (on / partial / off / ?), and explains why on long-press
    or hover, from the `keep_awake` field of sessions v21.)
    (v87: the reauth modal is told when its sign-in times out (or is otherwise
    gone): the link and code box give way to a notice and a Start again
    button, instead of a Submit that answers "No reauth in progress" (#94).)
    (v86: Take over shows progress while it waits: a sticky notice, and a
    "Taking over…" button that stays disabled when a poll rebuilds the card
    (#164).)
    (v85: the "Reauth in progress" badge reopens the reauth modal at its
    sign-in step, so a reload or a Cancel in the middle of a reauth is no
    longer a dead end (#95).)
    (v84: Disable login asks for the passphrase in an in-page dialog, not
    window.prompt, which Electron does not implement: inside the tray app
    the action silently did nothing (#186).)
    (v83: the folder picker's trust warning explains that a git repository
    needs its own trust, even inside a folder that is already trusted.)
    (v82: a "+ New session" header button and its folder picker, which
    browses /api/dirs and posts the chosen folder to /api/new-session.)
    (v80: a "running elsewhere" badge, Take over on an adopted card, and a
    confirm on Reopen for those cards (#158, #159).)
    (v79: Discoverable and Adopt copy stop promising a second copy from
    adopting a running session (#153). The watchdog leaves those alone now,
    and only Reopen would start one.)
    (v78: a "Host crash loop" view in the "Other views" toolbar (#147) —
    sessions the host-death cap parked as `host-crash-loop`, listed lazily
    from /api/host-crash-loop in the shared Discoverable/untracked modal,
    each with a Restore button (sid-op `restore-host-crash-loop`). Until now
    the dashboard showed them nowhere.)
    (v77: final-review fixes for the header-declutter feature — a page-wide
    [hidden] { display: none !important; } CSS reset (the v76 compact/expand
    key-legend toggle set el.hidden but #key-compact/#key-full's own
    display: flex silently overrode the browser's built-in [hidden] rule, so
    it had no visual effect at all — measured in a real browser: #key
    rendered 141.78px tall, permanently, both rows stacked, instead of the
    intended 32.8px collapsed / 106.98px expanded); the Settings modal's
    Devices section now scrolls when the QR box is open (previously it could
    push the excluded-directories section and its Add button below the
    visible area with no way to reach them); aria-expanded added to the
    key-legend toggle buttons; #adddev-box's stray left indent inside the
    Devices section removed.
    (v76: The #key legend starts as one compact row — 5 colored state dots
    (live/ghost/crashed/restored/attached, reusing the existing .k-live etc.
    colour classes) plus 3 bare group-name pills (context/remote control/sid)
    — and expands to the exact same, unchanged full legend on click (user
    feedback 2026-09-19: the always-visible 4-row legend took ~90px before a
    single session card renders). Always starts collapsed on load; no
    persistence, by explicit choice over remembering the expanded state.
    (v75: Add a device + Tailnet Members moved from the "Other views" toolbar
    into a new "Devices" section inside Settings, grouped with Dashboard
    Login — both are about reaching this dashboard, not about the sessions on
    screen (user feedback 2026-09-19). No JS/behavior change: same ids, same
    click handlers, which already looked their targets up by getElementById,
    never by DOM position.
    (v74: Settings moved from the "Other views" toolbar to a bare gear
    icon in the header (top right) — user feedback 2026-09-18 that its old
    spot wasn't intuitive. Excluded-directories rows now wrap instead of
    overflowing on narrow screens (missing flex-wrap/min-width: 0 let a
    long config.toml path force the row wider than a phone screen).
    (v73: explanation toasts (badge long-press, #key legend tap) are
    sticky, not auto-dismissed after notice_seconds (3s) — user feedback
    2026-09-18: not enough time to read a full help sentence. Both surfaces
    share the same showNotice() call and the same text, so both got the
    same fix rather than a per-surface timer to tune.
    (v72: session-card status badges (state, worktree, duplicate,
    context-pressure, strike, remote-control, waiting, adopted, latest)
    long-press to reveal an explanation, via the same showNotice() toast
    the #key legend already uses on tap. Long-press, not tap, because a
    tap in a scrollable card list is at least as likely a mis-tap/scroll-
    release as deliberate (spec 2026-09-17). One delegated detector on
    #sessions, not per-badge, so it survives every poll's card rebuild.
    State/context-pressure badges reuse the #key legend's own wording
    (guarded against drift); remote-control/waiting/adopted reuse their
    existing title=; worktree/duplicate/strike/latest get new copy.
    (v71: the auth badge stops treating "unknown" as healthy. `unknown`
    shared the `valid` branch — blank badge, early return — so on every
    host that keeps no credentials file (macOS Keychain, relocated
    $CLAUDE_CONFIG_DIR, enterprise gateway) an expired login rendered as
    a clean header with no Reauth button, which is the one control a user
    away from the machine still needs. It now gets a muted badge of its
    own plus the button, and the `expired` badge names which source
    (credentials file vs `claude auth status`) reached the verdict.
    (v70: Tunnel picker hides the config plumbing — options are the three\n    real providers with the effective one selected; "using default" tag +\n    Reset-to-default link replace the "default (config.toml)" option\n    (user feedback 2026-09-09: GUI users are not thinking about files).\n    (v69: Tunnel section UX — CF fields shown only when cloudflare is the
    relevant provider, per-provider hint line, fields edit the override only
    (config.toml values render as placeholders), Save grouped with settings
    and Up/Down with the health line (user feedback 2026-09-09: the flat
    form read as if the CF fields belonged to every provider).
    (v68: Settings-modal Tunnel section (provider picker, CF fields,
    health, explicit Up/Down) — spec 2026-09-08 slice 2, Task 3.
    (v67: strike badge — a card climbing toward reviver give-up says so
    ("⚠ strike N/max — process died upon revival"; the max is the
    zombie_strikes config prior injected via @ZOMBIE_STRIKES@ — during the
    2026-09-08 crash-loop incident the escalation was visible only in the
    CLI, invisible on the surface the user was actually watching).
    (v66: consolidate buttons — drop Kick/Dismiss/Restore; Remove archives first.
    (v65: reopen on LIVE+tmux restarts with current flags.
    (v64: build version footer (page version + git short hash).
    (v63: skip-permissions toggle + always-show Reopen for live sessions.
    (v62: remove the advisory bootstrap modal (#bootstrapModal,
    checkBootstrap/showBootstrapSetup/submitBootstrapPassphrase/
    dismissBootstrap) — superseded by the blocking setup page served
    server-side (crr.core.dashboard_auth.setup_page) for the UNDECIDED
    state (default-secure bootstrap, user decision 2026-08-26). The
    Settings-modal login section (renderLoginSection) is unchanged.
    (v61: Dashboard login — bootstrap prompt + settings section.
    (v60: Auth expiry badge + reauth modal (header badge for
    expiring/expired/reauth-in-progress auth_state, plus the reauth modal
    wired to /api/reauth and /api/reauth-code).
    (v59: Reopen button on LIVE cards with tmux_session.
    (v58: Machines panel — tagged-only, OS field, "Tailnet Members" label.
    (v57: Machines panel — tag:crr peer list with on-tailnet badge.
    (v56: PWA installability — manifest link, apple-touch-icon, iOS meta
    tags, and service worker registration in page.html's head/script.
    (v55: style #adddev-box (padding/border/background, centered QR) and
    retry the /qr.svg fetch on every open instead of only the first click,
    so a 404 before serve comes up isn't sticky (final review findings).
    (v54: "Add a device" QR affordance (/qr.svg)
    (v53: notices are dismissable (×) and copy their attach command
    (v52: worktree sessions grouped under their parent repo (#31)
    (v51: discoverable worktree rows collapse into one expandable row (#34)
    (v50: an "attached" badge distinguishes a reopened parked card from one
    still merely restored (#32)
    (v49: conflict warning forces a choice (#48)
    (v48: header reachability summary + a "not connected" filter
    (v47: the card reports whether the phone can reach this session, from
    Claude Code's own connection state (spec 2026-08-09, Phases 1-3)
    (v46 gave parked cards Kick/Close, #58)."""
    assert web.PAGE_VERSION == 91


def test_tunnel_payload_v2_carries_override_fields_separately():
    # UX rework (2026-09-09): the page seeds the CF fields from the OVERRIDE
    # only (config values become placeholders), so the payload must carry
    # override_tunnel_name/override_hostname distinct from the effective pair.
    assert contracts.TUNNEL_PAYLOAD_CONTRACT_VERSION == 2
    assert "override_tunnel_name" in contracts.TUNNEL_PAYLOAD_KEYS
    assert "override_hostname" in contracts.TUNNEL_PAYLOAD_KEYS


def test_page_tunnel_picker_hides_the_plumbing():
    # UX 2026-09-09 round 2: GUI users aren't thinking about files — the
    # picker offers only real providers with the EFFECTIVE one selected; the
    # config layer surfaces as a "using default" tag and a Reset-to-default
    # affordance shown only once an override exists.
    page = web.load_page()
    assert "default (config.toml)" not in page   # the plumbing option is gone
    assert 'id="tunnel-default-tag"' in page
    assert 'id="tunnel-reset"' in page
    assert "using default" in page


def test_page_tunnel_section_is_provider_conditional():
    # UX rework (2026-09-09): CF fields hidden unless cloudflare is the
    # relevant provider; a per-provider hint explains what each needs.
    page = web.load_page()
    assert 'id="tunnel-cf-fields"' in page
    assert 'id="tunnel-hint"' in page
    assert "No settings needed" in page  # the tailscale hint text lives in JS


def test_page_has_a_tunnel_settings_section():
    page = web.load_page()
    assert 'id="tunnel-provider"' in page       # the picker
    assert 'id="tunnel-cf-name"' in page
    assert 'id="tunnel-cf-hostname"' in page
    assert 'id="tunnel-health"' in page
    assert 'id="tunnel-up"' in page and 'id="tunnel-down"' in page
    assert "/api/tunnel-action" in page
    # Saving settings never starts/stops a tunnel (spec) — the save handler
    # must not touch the action endpoint; pin by distinct function names.
    assert "function saveTunnel(" in page and "function tunnelAction(" in page


def test_page_has_a_strike_badge_wired_to_revive_strikes():
    # Reviver hardening follow-up (2026-09-08): strike escalation must be
    # visible on the dashboard/phone, not only in the CLI. The badge text
    # carries the same reason wording the CLI uses.
    page = web.load_page()
    assert "strike-badge" in page
    assert "revive_strikes" in page
    assert "process died upon revival" in page
    assert "@ZOMBIE_STRIKES@" in page  # the max is a config prior, never a bare literal


def test_render_page_substitutes_zombie_strikes():
    body = web.render_page(zombie_strikes=7)
    assert "@ZOMBIE_STRIKES@" not in body
    assert "var STRIKE_MAX = 7;" in body


def test_render_page_defaults_zombie_strikes_from_config():
    body = web.render_page()
    from crr.core import config as cfg
    assert f"var STRIKE_MAX = {cfg.DEFAULTS['zombie_strikes']};" in body


def test_render_page_substitutes_longpress_ms():
    body = web.render_page(longpress_ms=750)
    assert "@LONGPRESS_MS@" not in body
    assert "var LONGPRESS_MS = 750;" in body


def test_render_page_defaults_longpress_ms_from_config():
    body = web.render_page()
    from crr.core import config as cfg
    assert f"var LONGPRESS_MS = {cfg.DEFAULTS['longpress_ms']};" in body


def test_render_page_substitutes_longpress_move_px():
    body = web.render_page(longpress_move_px=25)
    assert "@LONGPRESS_MOVE_PX@" not in body
    assert "var LONGPRESS_MOVE_PX = 25;" in body


def test_render_page_defaults_longpress_move_px_from_config():
    body = web.render_page()
    from crr.core import config as cfg
    assert f"var LONGPRESS_MOVE_PX = {cfg.DEFAULTS['longpress_move_px']};" in body


def test_page_renders_the_parked_state():
    page = web.load_page()
    assert "k-parked" in page
    assert "restored" in page
    # The colour rule alone is not a dot: `content`/`display`/width/height
    # come from the scoped `#key ...::before` selector list, so a term left
    # out of it renders with no dot at all.
    assert "#key .k-parked::before" in page


def test_key_explains_the_parked_state():
    page = web.load_page()
    key = page[page.index('id="key"'):page.index('id="key"') + 4000]
    assert "restored" in key


def test_all_non_crashed_states_share_one_button_set():
    """After button consolidation, parked/live/ghost all get the same
    Reopen+Close+Un-tmux set — no per-state branching needed."""
    page = web.load_page()
    assert 'else if (s.state === "parked")' not in page


def test_all_cards_get_a_reopen_button():
    """Every card gets Reopen — the universal restart action."""
    page = web.load_page()
    assert 'addBtn("Reopen", "reopen", false, false)' in page


def test_parked_renders_as_restored_not_as_the_raw_enum():
    page = web.load_page()
    # A detached parked card still reads "restored"; the raw "parked" enum is
    # never shown. (An attached one reads "attached" — see the #32 test below.)
    assert '(s.attached ? "attached" : "restored")' in page
    assert '"parked"' in page  # still keyed on the contract value


def test_a_collapsed_worktree_row_shows_a_count_and_an_expander():
    # #34: a discoverable worktree row folds its subagent fan-out. The row
    # must show the count (dup_count) and an expander over dup_members, each
    # sibling adoptable by sid — the discoverable echo of the main page stacks.
    page = web.load_page()
    assert "if (r.dup_count > 1)" in page
    assert "r.dup_members" in page
    assert "more in this worktree" in page
    assert 'sidAction("adopt", m.session_id' in page
    assert ".dup-members" in page


def test_an_attached_parked_card_reads_attached_with_its_own_badge():
    # #32: a restored session the user has already reopened (a tmux client is
    # attached) must render "attached", get the .badge.attached colour, and
    # be explained in the legend — so a long restore list shows which are back.
    page = web.load_page()
    assert 'var parkedAttached = s.state === "parked" && s.attached;' in page
    assert ".badge.attached" in page
    assert "k-attached" in page
    assert "#key .k-attached::before" in page


def test_the_state_sort_ranks_parked():
    # STATE_ORDER has no fallback: an unranked state yields `undefined`, and
    # `undefined - 0` is NaN, which `||` treats as falsy and drops through to
    # the pid tiebreak. That makes the comparator intransitive — parked vs.
    # anything compares by pid while crashed vs. live compares by rank — and
    # Array.prototype.sort's output is then implementation-defined.
    page = web.load_page()
    assert "var STATE_ORDER = { crashed: 0, parked: 1, ghost: 2, live: 3 };" in page


def test_a_duplicate_stack_shows_the_parked_card_over_the_crashed_one():
    # stackTop shows "the one you would act on". Its `undefined ? 9` guard
    # sorts an unranked state LAST, so a stack holding a parked entry and a
    # crashed one would surface the crashed card — but the parked entry's
    # conversation is alive in tmux and is the more actionable of the two.
    page = web.load_page()
    assert "var rank = { live: 0, ghost: 1, parked: 2, crashed: 3 };" in page


def test_page_distinguishes_a_degraded_store_from_a_user_off_switch():
    page = web.load_page()
    assert "settings file unreadable" in page
    assert "global switch is off" in page


def test_page_renders_both_unknown_chips():
    # #33/#39: an unknown must be VISIBLE. Rendering nothing for it would be
    # indistinguishable from "ok" — which is exactly the fabricated
    # reassurance both issues exist to remove.
    page = web.load_page()
    assert "phone: unknown" in page
    assert "context unknown" in page
    assert "unknown-badge" in page


def test_key_explains_both_unknown_terms():
    # Every badge the card can render needs a key entry, or the user is left
    # guessing what an "unknown" chip is telling them.
    page = web.load_page()
    # Bounded by the element that FOLLOWS #key, not a magic character count:
    # the legend grew in v46 and the old 4000-char window already reached
    # past #key into the settings modal — which carries its own "Remote
    # Control" copy, so the assertion could have passed on text that is not
    # in the legend at all.
    key = page[page.index('id="key"'):page.index('id="controls"')]
    assert "phone: unknown" in key
    assert "context unknown" in key


def test_page_cards_still_headline_the_title():
    """v34 behaviour, still required: the card headline is the same string
    Claude Code shows in its mobile list."""
    assert "s.title || s.slug" in web.render_page()


def test_page_cards_headline_the_session_title():
    # The mobile list shows a title but no session id and no cwd, so the
    # title is the only string both views can share.
    page = web.render_page()
    assert "s.title || s.slug" in page   # title first, slug only as fallback
    assert "stitle" in page


def test_page_search_shows_animated_progress():
    page = web.render_page()
    assert "searching" in page
    assert "@keyframes pulse" in page
    assert "prefers-reduced-motion" in page


def test_page_has_a_settings_modal_for_exclusions():
    page = web.render_page()
    assert 'id="admin-btn"' in page and 'id="admin-modal"' in page
    assert '"/api/exclusions"' in page
    # provenance is precise and shows the full path, since with no
    # config.toml on disk these entries are BUILT-IN defaults
    assert "data.config_path" in page
    assert "built-in default" in page


def test_settings_button_lives_in_the_header_as_a_gear_icon():
    # User feedback 2026-09-18: Settings buried in the "Other views" row
    # wasn't an intuitive place for it — moved to the header (top right,
    # next to the auth badge) as a bare gear glyph, not a text button, so
    # it reads as a persistent, always-visible control rather than one more
    # item in the secondary-views toolbar.
    page = web.render_page()
    header = page[page.index("<header>"):page.index("</header>")]
    tools = page[page.index('id="tools"'):page.index("</div>", page.index('id="tools"'))]
    assert 'id="admin-btn"' in header, "Settings button must live in <header>"
    assert 'id="admin-btn"' not in tools, "Settings button must no longer be in the #tools row"
    # Icon-only: the visible label is the gear glyph, not the word "Settings".
    btn = header[header.index('id="admin-btn"'):]
    btn_tag = btn[:btn.index("</button>")]
    assert "⚙" in btn_tag
    assert ">Settings<" not in btn_tag


def test_devices_section_lives_in_settings_not_tools():
    # User feedback 2026-09-19: Add a device + Tailnet Members moved out of
    # the "Other views" toolbar into a new "Devices" section inside Settings,
    # grouped with Dashboard Login (both are about reaching this dashboard),
    # ahead of the more advanced Auto-kick/Tunnel/Excluded-directories config.
    page = web.render_page()
    login_i = page.index('id="login-section"')
    devices_i = page.index('id="devices-section"')
    autokick_i = page.index('id="autokick-section"')
    assert login_i < devices_i < autokick_i, (
        "Devices section must sit between Dashboard Login and Auto-kick"
    )
    devices = page[devices_i:autokick_i]
    for needle in ('id="adddev-btn"', 'id="adddev-box"', 'id="adddev-qr"',
                   'id="machines-btn"', 'id="machines-panel"'):
        assert needle in devices, f"{needle} must live in the Devices section"
    tools = page[page.index('id="tools"'):page.index("</div>", page.index('id="tools"'))]
    assert 'id="adddev-btn"' not in tools, "Add a device must no longer be in #tools"
    assert 'id="machines-btn"' not in tools, "Tailnet Members must no longer be in #tools"


def test_excluded_dirs_row_does_not_overflow_on_narrow_screens():
    # User feedback 2026-09-18: the excluded-directories list "renders
    # weirdly" on mobile. Root cause: .adm-row is a flex row with no wrap
    # and .adm-src (a provenance string that can be a whole config.toml
    # path, e.g. "built-in default · override in /home/x/.config/crr/
    # config.toml") had no min-width/word-break — flex items default to
    # min-width:auto (their content's natural width), so a long, unbroken
    # path forces the row wider than a phone screen instead of shrinking
    # or wrapping, squeezing .adm-name to near nothing or overflowing.
    page = web.render_page()
    css = page[page.index(".adm-row {"):page.index(".adm-src {") + len(".adm-src {")]
    assert "flex-wrap: wrap" in css
    assert "min-width: 0" in css
    src_css = page[page.index(".adm-src {"):page.index("}", page.index(".adm-src {"))]
    assert "word-break: break-all" in src_css or "overflow-wrap" in src_css


def test_page_secondary_views_share_one_toolbar_row():
    page = web.render_page()
    assert 'id="tools"' in page
    # the three stacked one-button sections are gone
    assert 'id="diag">' not in page
    assert 'id="untracked">' not in page
    assert 'id="discoverable">' not in page


def test_page_empty_search_explains_itself():
    page = web.render_page()
    assert "Type a search term" in page


def test_page_untracked_uses_the_same_modal_as_discoverable():
    page = web.render_page()
    assert "MODAL_KINDS" in page
    assert 'openDisc("untracked")' in page and 'openDisc("discoverable")' in page
    assert '"/api/untracked"' in page
    # both lists paged through the same shell
    assert page.count('id="disc-modal"') == 1


def test_page_lists_host_crash_loop_sessions_as_restorable():
    # #147: sessions the host-death cap parked were invisible on the
    # dashboard. They get their own lazy list in the shared modal, with a
    # Restore action wired to the sid-keyed op.
    page = web.render_page()
    assert 'id="host-crash-loop-btn"' in page
    assert 'openDisc("hostCrashLoop")' in page
    assert '"/api/host-crash-loop"' in page
    assert '{ label: "Restore", op: "restore-host-crash-loop" }' in page
    assert '"Restore":' in page   # BUTTON_HELP tooltip


def test_page_host_crash_loop_label_is_honest():
    # Not "gave up" / "abandoned": the cap cannot tell an unstable host from
    # a revival that brings the host down, and the copy must not pretend to.
    page = web.render_page()
    start = page.index("hostCrashLoop: {")
    block = page[start:page.index("actions:", start)]
    assert "gave up" not in block.lower() and "abandon" not in block.lower()
    assert "kept going down" in block
    assert "crr reopen --host-crash-loop" in block   # the bulk path is named


def test_page_has_global_recall_search_bar():
    page = web.render_page()
    assert 'id="recall-q"' in page          # the query input
    assert "Search recent" in page          # the global button (honest label, not "all")
    assert "Search all" not in page         # must not overclaim byte-budgeted coverage
    assert "function runRecall(" in page
    assert "/api/recall?q=" in page          # GET, not sidAction
    assert "encodeURIComponent" in page      # query is URL-encoded


def test_page_cards_have_a_per_session_search_button():
    page = web.render_page()
    # a per-card Search scoped to that session's sid (GET path, not an action).
    assert "runRecall(s.session_id)" in page


def test_page_recall_reports_skipped_transcripts():
    # "no silent caps": the global sweep surfaces what the byte budget skipped.
    page = web.render_page()
    assert "skipped" in page


def test_takeover_is_a_sid_action():
    assert "takeover" in web.SID_ACTIONS


def test_page_discoverable_has_confirm_gated_takeover_button():
    page = web.render_page()
    # the button + op are present, and it's a destructive/confirm action.
    assert "Take over" in page
    assert 'op: "takeover"' in page
    assert "confirm: true" in page
    # the sid-row confirm state exists (analogue of card confirmArmed).
    assert "sidConfirmArmed" in page


def test_page_status_toast_is_color_coded_and_animated():
    page = web.render_page()
    # showNotice takes an outcome kind and drives color-coded classes.
    assert "function showNotice(text, kind, opts)" in page  # + sticky/retry (#53)
    assert "#notice.ok" in page
    assert "#notice.error" in page
    # a real entrance animation, not just display:block.
    assert "@keyframes notice-in" in page


def test_page_actions_report_both_success_and_failure():
    page = web.render_page()
    # Both the card (/api/action) and sid (/api/sid-action) handlers map the
    # outcome to a toast kind — success is no longer silent. The mapping is a
    # shared helper now that there are three outcomes, not two.
    assert page.count("noticeKind(j)") >= 2
    assert 'j.degraded ? "warn" : "ok"' in page


def test_page_retrack_rows_render_last_prompt():
    # v19: the retrack prompt div is no longer gated out — both sid-row panels
    # render last_prompt.
    page = web.render_page()
    assert 'if (op !== "retrack")' not in page


def test_page_recency_sort_keys_on_last_active_with_updated_fallback():
    # T-A: the "Recent" sort must key on last_active, falling back to
    # updated only when last_active is empty — never the reverse.
    page = web.render_page()
    assert "recencyKey" in page
    assert "s.last_active || s.updated" in page


def test_page_has_relative_time_helper():
    page = web.render_page()
    assert "function relTime(iso)" in page
    assert "just now" in page


def test_page_has_compaction_badge_and_legend_note():
    # F2: badge per card from context_pressure, plus a legend line noting
    # it's an estimate.
    page = web.render_page()
    assert "context_pressure" in page
    assert "will compact on revive" in page
    assert "estimate" in page


def test_page_renders_the_not_connected_badge():
    # spec 2026-08-09: the badge renders for "unreachable" — Claude Code's
    # own report that the phone has no live link to this session — and the
    # key legend explains the term with per-term help text (both hover title
    # AND tap->toast, the same `.kterm` mechanism every other group uses).
    page = web.load_page()
    assert "phone: not connected" in page
    assert 's.remote_control === "unreachable"' in page
    assert "remote-control-badge" in page
    assert 'kterm" data-help="' in page
    # The legend term's own text doubles as the badge label, matching the
    # existing groups (e.g. "will compact on revive") so the tap->toast
    # ("<term>: <help>") reads as a complete sentence.
    assert page.count("phone: not connected") >= 2


def test_page_has_longpress_badge_detector():
    # Long-press (not tap) on a session-card badge reveals its explanation,
    # via the same showNotice toast the #key legend already uses for tap.
    # Delegated on #sessions (not per-badge) because cards are rebuilt on
    # every poll — see
    # docs/superpowers/specs/2026-09-17-badge-longpress-help-design.md.
    page = web.load_page()
    assert "var LONGPRESS_MS" in page
    assert 'closest(".badge[data-help]")' in page
    assert 'showNotice(lpBadge.textContent + ": " + help, "warn", { sticky: true })' in page
    assert 'getElementById("sessions")' in page
    assert 'addEventListener("touchstart"' in page
    assert 'addEventListener("mousedown"' in page


def test_badges_suppress_native_touch_callout():
    # A long-press on text is exactly the gesture mobile browsers use for
    # their own selection/copy bubble — it must not fight with our toast.
    page = web.load_page()
    assert "-webkit-touch-callout: none" in page


def test_page_shows_what_a_waiting_session_is_blocked_on():
    # `waiting_for` is Claude Code's own "blocked on the user" report (a
    # permission prompt, a question). It gets its OWN branch rather than
    # living inside the unreachable/unknown arms: a REACHABLE session
    # renders no badge at all, and a reachable session stuck on a prompt is
    # exactly the one whose owner needs telling.
    page = web.load_page()
    assert "waiting on you" in page
    assert "if (s.waiting_for) {" in page
    assert page.count("waiting on you") >= 2   # badge label + legend term


def test_page_has_no_dropped_or_off_remote_control_branches():
    # The record-counting detector's enum is gone from the contract; a card
    # branch still testing for it would silently render nothing forever.
    page = web.load_page()
    assert 's.remote_control === "dropped"' not in page
    assert 's.remote_control === "off"' not in page


def test_reachable_renders_no_badge():
    # The common case must stay silent, or every card carries a chip.
    assert 's.remote_control === "reachable"' not in web.load_page()


def test_page_settings_modal_states_autokick_keeps_the_badge():
    # Deliverable #2's required copy: turning the global switch off must
    # not read as "the badge goes away too" — the diagnosis stays.
    page = web.render_page()
    assert "keeps the badge" in page


def test_page_settings_modal_surfaces_degraded_settings_file():
    page = web.render_page()
    assert "degraded" in page.lower()


def test_page_per_session_toggle_renders_disabled_when_global_is_off():
    # Deliverable #3: never an ON it cannot honour — the button must be
    # disabled, with the reason in visible text (not just title=, which
    # never fires on a touch screen).
    page = web.render_page()
    assert '"global-off"' in page
    assert ".disabled = true" in page


def test_page_has_latest_per_cwd_marker():
    # T-B: the newest session per cwd gets a "latest" chip.
    page = web.render_page()
    assert "function latestPerCwd(sessions)" in page
    assert "latest-badge" in page


def test_page_untrack_label_present_de_tmux_label_gone():
    page = web.render_page()
    assert "Untrack" in page
    assert "De-tmux" not in page


def test_page_has_recently_untracked_section_lazy_like_diagnostics():
    # C4: a collapsible section, lazy-fetched from /api/untracked only on
    # open — never on the 5s sessions poll path (mirrors the diagnostics
    # panel pattern).
    page = web.render_page()
    assert "Recently untracked" in page
    assert '"/api/untracked"' in page
    assert "Retrack" in page
    assert '"retrack"' in page


def test_page_has_discoverable_section_lazy_with_adopt_note():
    # C4 (now a modal, v26): lazy-fetched from /api/discoverable — never on
    # the poll path — with an Adopt action and a static clarifying note
    # (adoption != a live process attachment).
    page = web.render_page()
    assert "Discoverable (untracked)" in page
    assert '"/api/discoverable"' in page   # the kind's endpoint
    assert '"?q=" + encodeURIComponent' in page  # paged/filtered fetch
    assert "Adopt" in page
    assert '"adopt"' in page
    # Discloses the competing-resume hazard: the watchdog holds off (#153),
    # but Reopen on the adopted card still starts a second copy.
    assert "does NOT attach to a running process" in page
    assert "second" in page and "claude --resume" in page
    assert "Adopting would start" not in page  # no longer what adopting does


def test_page_sid_action_helper_posts_json_to_sid_action_endpoint():
    # Both new sections must use the sid-keyed endpoint (not /api/action)
    # with the same JSON Content-Type CSRF gate as the existing action POST.
    page = web.render_page()
    assert '"/api/sid-action"' in page
    assert page.count('"Content-Type": "application/json"') >= 2


def test_page_renders_diagnostics_source_and_boot_provenance():
    # F12: renderDiag must show the payload's source/boot lineage (via
    # textContent — untrusted server-derived fields), not just the events.
    page = web.render_page()
    assert "d.source" in page  # source is read from the payload
    assert "d.boots" in page  # boot identity is read from the payload


def test_page_confirm_gate_state_is_module_level():
    # Review fix regression guard: the confirm-arm state must be hoisted to
    # module level (survives render()'s full card rebuild on a poll tick)
    # rather than living only in a per-button closure that a poll landing
    # mid-arm-window would silently discard.
    page = web.render_page()
    assert "var confirmArmed" in page


def test_page_scripts_pass_node_check(tmp_path):
    import shutil
    import subprocess

    if shutil.which("node") is None:
        pytest.skip("node not available")
    page = web.render_page()
    scripts = web.extract_scripts(page)
    assert scripts, "expected at least one <script> block in the page"
    for i, js in enumerate(scripts):
        f = tmp_path / f"block{i}.js"
        f.write_text(js, encoding="utf-8")
        result = subprocess.run(["node", "--check", str(f)], capture_output=True, text=True)
        assert result.returncode == 0, f"block {i} failed node --check:\n{result.stderr}"


def test_load_page_snapshots_the_template_once(monkeypatch):
    """[2026-08-01 incident] the service re-read page.html from disk per
    request, so a branch checkout under a running service served a template
    its loaded code could not substitute (raw @PLACEHOLDER@ -> JS syntax
    error -> blank dashboard). The template is a startup snapshot now."""
    web._PAGE_CACHE = None  # reset any prior snapshot
    reads = {"n": 0}
    real = web._read_page_from_disk

    def counting_read():
        reads["n"] += 1
        return real()

    monkeypatch.setattr(web, "_read_page_from_disk", counting_read)
    first = web.load_page()
    second = web.load_page()
    assert first == second
    assert reads["n"] == 1  # second call served the snapshot, not the disk
    web._PAGE_CACHE = None  # leave no snapshot for other tests


def test_cmd_web_warms_the_page_snapshot_before_serving(monkeypatch):
    """The snapshot must be taken at service startup, not lazily at first
    request — otherwise the skew window merely shrinks instead of closing."""
    import crr.cli as cli

    warmed = {"called": False}
    monkeypatch.setattr(cli.web, "load_page", lambda: warmed.__setitem__("called", True) or "x")

    class _FakeServer:
        def __init__(self, addr, handler):
            assert warmed["called"], "load_page must be called BEFORE the server exists"

        def serve_forever(self):
            raise KeyboardInterrupt  # unwind immediately

        def server_close(self):
            pass

    monkeypatch.setattr(cli, "ThreadingHTTPServer", _FakeServer)
    assert cli.main(["web", "--port", "1"]) == 0


def test_cmd_web_resolves_the_tab_spawner_per_action_not_once_at_startup(monkeypatch):
    """[live bug, 2026-08-09] The dashboard bound its tab spawner once, at
    service startup. On WSL that decision depends on whether the WSLInterop
    binfmt handler is registered — which can be absent at boot and repaired
    minutes later. A long-lived crr-web that started while interop was down
    held `None` for its whole life, so every Reopen click silently produced no
    tab even after the host became tab-capable. Resolve it per action.
    """
    import crr.cli as cli

    captured = {}

    def fake_make_web_handler(provider, allowed, suffixes, **kw):
        captured.update(kw)
        return object()

    class _FakeServer:
        def __init__(self, addr, handler):
            pass

        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            pass

    calls = {"n": 0}

    def counting_tab_spawner(config, *, probe=False):
        calls["n"] += 1
        return None, True, ""

    monkeypatch.setattr(cli, "make_web_handler", fake_make_web_handler)
    monkeypatch.setattr(cli, "ThreadingHTTPServer", _FakeServer)
    monkeypatch.setattr(cli, "_tab_spawner_with_reason", counting_tab_spawner)
    assert cli.main(["web", "--port", "1"]) == 0

    # Startup must not have decided anything about tabs.
    assert calls["n"] == 0, "tab spawner resolved at startup — the stale-decision bug"

    # Each tab-capable action re-asks the host. 'remove' never spawns a tab,
    # so it must not pay for the probe either.
    action = captured["action_provider"]
    action("remove", 999999)
    assert calls["n"] == 0
    action("reopen", 999999)
    assert calls["n"] == 1
    action("reopen", 999999)
    assert calls["n"] == 2


def test_page_stack_toggle_pluralises_correctly():
    # "+2 more copyies" was the first cut.
    page = web.render_page()
    assert "copyies" not in page
    assert '" more copy" : " more copies"' in page


def test_page_search_scopes_the_card_list_and_results_are_clickable():
    """A search that leaves every non-matching card on screen isn't a
    search. Results scope the list AND jump to the card when clicked."""
    page = web.render_page()
    assert "searchMatchSids" in page          # scoping state
    assert "function jumpToSession(" in page  # click a result -> its card
    assert 'data-sid' in page                 # cards are addressable
    assert "@keyframes flash" in page         # the jumped-to card is flagged


def test_page_clearing_the_search_unscopes_the_list():
    page = web.render_page()
    assert 'addEventListener("input"' in page
    assert "searchMatchSids = null" in page


def test_page_search_does_not_blank_the_list_for_untracked_matches():
    page = web.render_page()
    assert "none of these sessions are tracked" in page


def test_page_jump_highlight_survives_the_poll_rerender():
    # The 5s poll rebuilds every card; a highlight tracked only as a DOM
    # class would vanish mid-animation and look like the click did nothing.
    page = web.render_page()
    assert "flashSid" in page and "flashUntil" in page


def test_page_untracked_search_hit_opens_the_discoverable_modal():
    """Clicking a result for a session with no card used to dead-end in a
    toast. It now opens Discoverable pre-filtered to that session, where
    Adopt / Take over live."""
    page = web.render_page()
    assert 'openDisc("discoverable", sid)' in page
    assert "function openDisc(kind, query)" in page
    # and a prefiltered-but-empty view explains itself
    assert "it may be tracked already" in page


def test_page_key_is_grouped_with_tap_and_hover_help():
    """The key was a flat run of 5 dots plus two prose paragraphs, mixing
    three different kinds of information. It is now grouped by kind, with
    the prose moved into per-term help."""
    page = web.render_page()
    for group in (">state<", ">context<", ">sid<"):
        assert group in page, group
    assert "kgroup" in page and "klabel" in page and "kterm" in page
    assert "data-help" in page
    # the old always-on prose blocks are gone
    assert "k-note" not in page


def test_page_key_help_works_on_touch_not_just_hover():
    # title= never fires on a phone, and this dashboard is used from one.
    page = web.render_page()
    assert '#key .kterm' in page
    assert 'showNotice(t.textContent + ": " + help' in page


def test_key_legend_has_a_compact_row_that_expands():
    # User feedback 2026-09-19: the 4-row legend was always fully visible,
    # ~90px of permanent vertical space before a single session card
    # renders. Now it starts as one compact row (5 colored state dots +
    # 3 bare group-name pills for context/remote control/sid) and expands
    # to the exact same full legend on click. Always starts collapsed —
    # no persistence (explicit user choice over remembering the state).
    page = web.render_page()
    assert 'id="key-compact"' in page
    assert 'id="key-full" hidden' in page
    compact = page[page.index('id="key-compact"'):page.index('id="key-full"')]
    # State dots reuse the existing colour classes, WITHOUT kterm — the
    # compact row has exactly one behaviour (click anywhere to expand), not
    # a second per-dot tap-to-explain competing with it.
    for cls in ("k-live", "k-ghost", "k-crashed", "k-parked", "k-attached"):
        assert f'class="{cls}"' in compact, f"{cls} dot missing from the compact row"
        assert f'{cls} kterm' not in compact, f"{cls} must not carry kterm in the compact row"
    # The other three groups collapse to bare labels, not their term lists.
    for label in (">context<", ">remote control<", ">sid<"):
        assert label in compact
    assert "phone: not connected" not in compact  # a term, not a group label

    full = page[page.index('id="key-full"'):]
    assert 'id="key-less"' in full
    # The exact same full legend content still lives here, unchanged.
    assert "kgroup" in full and "klabel" in full and "kterm" in full
    assert "A restored session you have already reopened" in full
    assert "[hidden] { display: none !important; }" in page


def test_key_legend_toggle_wiring():
    page = web.render_page()
    assert 'getElementById("key-compact").addEventListener("click"' in page
    assert 'getElementById("key-less").addEventListener("click"' in page
    # Toggling flips both elements' hidden state in opposite directions.
    assert 'document.getElementById("key-full").hidden = false' in page
    assert 'document.getElementById("key-compact").hidden = false' in page


def test_hidden_attribute_actually_hides_elements():
    # Regression for a real bug: #key-compact/#key-full each declare their
    # own display: flex, which — without this reset — silently overrides
    # the browser's built-in [hidden] { display: none }, so el.hidden=true
    # had ZERO visual effect and the toggle did nothing (verified in a
    # real browser: #key rendered 141.78px tall instead of 106.98px, both
    # rows permanently stacked). A page-wide reset fixes every current and
    # future .hidden toggle, not just this one.
    page = web.render_page()
    assert "[hidden] { display: none !important; }" in page


def test_key_legend_toggle_has_aria_expanded():
    page = web.render_page()
    assert 'id="key-compact" type="button" aria-expanded="false"' in page
    assert 'id="key-less" type="button" aria-expanded="true"' in page
    assert 'setAttribute("aria-expanded", "true")' in page
    assert 'setAttribute("aria-expanded", "false")' in page


# --- cold start: in-flight feedback + manual retry (#53) ------------------

def test_page_shows_an_in_flight_state_while_an_action_runs():
    # A cold Windows Terminal start can take ~30s. The old page showed
    # nothing at all for that whole time, so the click looked ignored.
    page = web.render_page()
    assert "noticeWorking(" in page          # a distinct in-flight notice helper
    assert "opts.sticky" in page             # ...which must not self-dismiss
    assert "noticeWorking(op)" in page       # and the card action must call it


def test_page_offers_retry_only_when_an_action_came_back_degraded():
    # Manual, never automatic: a tab spawn is not idempotent, so an
    # auto-retry after a slow-but-successful spawn opens a SECOND tab. The
    # user can look at their screen and decide; the code cannot.
    page = web.render_page()
    assert "notice-retry" in page
    assert "j.degraded" in page


def test_consolidated_button_set():
    """Crashed: Reopen + Un-tmux. Non-crashed: Reopen + Close + Un-tmux.
    No Kick, Dismiss, or Restore buttons anywhere."""
    page = web.render_page()
    button_section = page.split('if (s.state === "crashed")')[1].split("// Read-only")[0]
    assert '"Reopen"' in button_section
    assert '"Close"' in button_section
    assert '"Un-tmux"' in button_section
    assert '"Kick"' not in button_section
    assert '"Dismiss"' not in button_section
    assert '"Restore"' not in button_section


def test_the_header_counts_reachable_and_not_connected():
    """Spec Phase 3 promised this and it was silently dropped.

    With 17 cards, per-card badges alone do not answer "am I good to leave
    the desk?" without reading every card. That question is the whole point
    of the feature, so the count belongs where you can see it at a glance.
    """
    page = web.load_page()
    assert "reachableSummary" in page
    assert "not connected" in page


def test_a_not_reachable_filter_exists():
    """Also promised by the spec and dropped. After a reboot this is how you
    see only the sessions that need attention instead of scanning 17 cards."""
    page = web.load_page()
    assert 'value="unreachable"' in page
    # (page v89) the filter rule moved into filterMatches(key, s), which the
    # option counts share.
    assert 'key === "unreachable"' in page


# --- the served action envelope satisfies its own validator (#55) ---------
#
# A contract nothing checks at the boundary is documentation. These are the
# tests that would have caught #49 widening the shape silently.

def test_the_served_action_result_validates_against_its_contract():
    from crr.core import contracts
    for ok, degraded in ((True, False), (True, True), (False, False)):
        resp = _post({"op": "reopen", "pid": 42},
                     action_provider=lambda o, p: (ok, "a message", degraded))
        contracts.validate_action_result(json.loads(resp.body))


def test_the_served_sid_action_result_validates_against_its_contract():
    from crr.core import contracts
    resp = _post_sid({"op": "adopt", "sid": _VALID_SID},
                     sid_action_provider=lambda o, s: (True, "adopted", False))
    contracts.validate_action_result(json.loads(resp.body))


def test_both_endpoints_serve_the_SAME_envelope():
    # One shape, not two copies free to drift — the reason #55 gives them a
    # shared constant rather than one each.
    a = json.loads(_post({"op": "reopen", "pid": 42},
                         action_provider=lambda o, p: (True, "m", False)).body)
    b = json.loads(_post_sid({"op": "adopt", "sid": _VALID_SID},
                             sid_action_provider=lambda o, s: (True, "m", False)).body)
    assert a == b


def test_a_refusal_is_stamped_too():
    # The 409 path is a served shape as much as the 200 path.
    from crr.core import contracts
    resp = _post({"op": "close", "pid": 42},
                 action_provider=lambda o, p: (False, "is live", False))
    assert resp.status == 409
    contracts.validate_action_result(json.loads(resp.body))


# --- a conflicted card forces a choice (#48) ------------------------------
#
# Two live claudes on one conversation is not something to warn about and
# move on from: whichever the user ignores keeps writing to the same
# transcript, and both are reachable from the phone. So the card's ordinary
# actions are withheld until one of the two is killed.

def test_a_conflicted_card_says_two_agents_are_on_it():
    page = web.render_page()
    assert "s.conflict" in page
    assert "TWO AGENTS" in page.upper()


def test_a_conflicted_card_offers_the_kill_and_withholds_the_rest():
    page = web.render_page()
    arm = page.split("if (s.conflict)")[1].split("} else")[0]
    # The one action it does offer, and the reason the others are gone.
    assert '"close"' in arm, "no way to resolve the conflict from the card"
    assert "return" in arm, "ordinary actions must not be reachable while conflicted"


def test_the_conflict_warning_is_not_a_dismissible_toast():
    # A toast scrolls away and the conflict does not. It belongs on the card.
    page = web.render_page()
    assert "conflict-warn" in page


def test_render_card_returns_the_card_with_actions_when_conflicted(tmp_path):
    """#163: `renderCard` on `s.conflict === true` used to end with a bare
    `return;` (returning `undefined` into `appendChild`, which throws) and
    without attaching `actions` to `card`."""
    import shutil
    import subprocess
    if shutil.which("node") is None:
        pytest.skip("node not available")
    page = web.render_page()
    script_body = page.split("<script>")[1].split("</script>")[0]
    harness = r"""
function makeEl(tag) {
  return {
    tag: tag,
    className: "",
    textContent: "",
    innerHTML: "",
    title: "",
    disabled: false,
    style: {},
    attrs: {},
    children: [],
    classList: { add: function () {} },
    setAttribute: function (k, v) { this.attrs[k] = v; },
    addEventListener: function () {},
    appendChild: function (child) {
      if (!child || typeof child !== "object") {
        throw new TypeError("appendChild expected a node, got " + typeof child);
      }
      this.children.push(child);
      return child;
    },
  };
}
globalThis.document = {
  createElement: makeEl,
  createTextNode: function (t) { return { tag: "#text", textContent: String(t), children: [] }; },
  getElementById: function () { return makeEl("div"); },
  querySelectorAll: function () { return []; },
  addEventListener: function () {},
  body: makeEl("body"),
};
globalThis.window = { addEventListener: function () {}, location: { search: "" } };
globalThis.localStorage = { getItem: function () { return null; }, setItem: function () {} };
globalThis.fetch = function () { return new Promise(function () {}); };
globalThis.setInterval = function () { return 1; };
globalThis.setTimeout = function () { return 1; };
""" + script_body + r"""
const container = makeEl("div");
const card = renderCard({
  pid: 1687,
  session_id: "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d",
  sid8: "8a1b2c3d",
  sid_source: "injected",
  state: "live",
  cwd: "/home/u/proj",
  conflict: true,
  duplicate_group: 1,
  remote_control: "reachable",
  context_pressure: "ok",
  autokick: "on",
  skip_permissions: false,
  revive_strikes: 0,
  running_elsewhere: false,
  can_take_over: false,
  attached: false,
  adopted: false,
}, {}, null, {});
container.appendChild(card);
const actions = card.children.find((c) => c.className === "actions");
if (!actions) throw new Error("card missing .actions container");
const warn = actions.children.find((c) => c.className === "conflict-warn");
if (!warn || !warn.innerHTML.includes("TWO AGENTS ON THIS CONVERSATION")) {
  throw new Error("missing conflict warning inside .actions");
}
const btnTexts = actions.children.filter((c) => c.tag === "button").map((c) => c.textContent);
console.log(JSON.stringify(btnTexts));
"""
    f = tmp_path / "render_conflict.js"
    f.write_text(harness, encoding="utf-8")  # the page has non-cp1252 text (⚠); Windows CI
    res = subprocess.run(["node", str(f)], capture_output=True, text=True, encoding="utf-8")
    assert res.returncode == 0, f"renderCard threw:\n{res.stderr}"
    assert json.loads(res.stdout.strip()) == ["End this one", "Search"]


# --------------------------------------------------------------------------
# /qr.svg — the "Add a device" affordance. Lazy like diagnostics/discoverable
# (never on the poll path): the provider round-trips through real tailscale
# subprocess calls, so a missing provider or a "serve not live yet" None both
# degrade to a plain 404 rather than an error the <img> tag has to parse.
# --------------------------------------------------------------------------

def test_qr_svg_route_returns_svg():
    resp = _handle(path="/qr.svg",
                   qr_svg_provider=lambda: "<svg xmlns='http://www.w3.org/2000/svg'></svg>")
    assert resp.status == 200
    assert resp.headers["Content-Type"] == "image/svg+xml"
    assert b"<svg" in resp.body


def test_qr_svg_route_404_without_provider():
    assert _handle(path="/qr.svg").status == 404


def test_qr_svg_route_404_when_provider_returns_none():
    # serve isn't live: the provider has nothing to offer, not an error.
    resp = _handle(path="/qr.svg", qr_svg_provider=lambda: None)
    assert resp.status == 404


def test_page_has_the_add_a_device_affordance():
    page = web.render_page()
    assert 'id="adddev-btn"' in page
    assert 'id="adddev-box"' in page
    assert 'id="adddev-qr"' in page
    assert '/qr.svg' in page


# --------------------------------------------------------------------------
# /api/machines — the launcher panel's machine list. Lazy like diagnostics/
# qr.svg (never on the poll path): the provider round-trips through real
# tailscale status calls, so a missing provider degrades to a plain 404.
# --------------------------------------------------------------------------

def test_machines_route_returns_json():
    payload = {"contract": 1, "machines": [
        {"name": "Lovelace", "url": "https://lovelace.ts.net/", "online": True, "is_self": False, "os": "linux"},
    ]}
    r = _handle("GET", "/api/machines", machines_provider=lambda: payload)
    assert r.status == 200
    assert r.headers["Content-Type"] == "application/json"
    body = json.loads(r.body)
    assert body["contract"] == 1
    assert len(body["machines"]) == 1


def test_machines_route_no_provider_returns_404():
    r = _handle("GET", "/api/machines")
    assert r.status == 404


def test_machines_route_no_cache():
    payload = {"contract": 1, "machines": []}
    r = _handle("GET", "/api/machines", machines_provider=lambda: payload)
    assert "no-store" in r.headers.get("Cache-Control", "")


# --------------------------------------------------------------------------
# PWA assets — manifest, service worker, icons (installability).
# Backed by crr.core.pwa; these routes only wire content-type + bytes.
# --------------------------------------------------------------------------

class TestPwaRoutes:
    """Manifest, service worker, and icon routes for PWA installability."""

    def test_manifest_route(self):
        resp = _handle(path="/manifest.webmanifest")
        assert resp.status == 200
        assert resp.headers["Content-Type"] == "application/manifest+json"
        obj = json.loads(resp.body)
        assert obj["name"] == "Claude-Remote-Rescue"
        assert obj["display"] == "standalone"

    def test_sw_route(self):
        resp = _handle(path="/sw.js")
        assert resp.status == 200
        assert resp.headers["Content-Type"] == "text/javascript"
        assert b"fetch" in resp.body

    def test_icon_192_route(self):
        resp = _handle(path="/icon-192.png")
        assert resp.status == 200
        assert resp.headers["Content-Type"] == "image/png"
        assert resp.body[:8] == b"\x89PNG\r\n\x1a\n"

    def test_icon_512_route(self):
        resp = _handle(path="/icon-512.png")
        assert resp.status == 200
        assert resp.headers["Content-Type"] == "image/png"
        assert resp.body[:8] == b"\x89PNG\r\n\x1a\n"

    def test_apple_touch_icon_route(self):
        resp = _handle(path="/apple-touch-icon.png")
        assert resp.status == 200
        assert resp.headers["Content-Type"] == "image/png"
        assert resp.body[:8] == b"\x89PNG\r\n\x1a\n"

    def test_pwa_routes_are_no_store(self):
        for path in ("/manifest.webmanifest", "/sw.js", "/icon-192.png",
                     "/icon-512.png", "/apple-touch-icon.png"):
            resp = _handle(path=path)
            assert resp.headers["Cache-Control"] == "no-store"


# --------------------------------------------------------------------------
# POST /api/reauth, POST /api/reauth-code — dashboard remote reauth (spec
# 2026-08-21). Both are non-blocking: the provider spawns/pokes the tmux
# pane and returns immediately, so these tests only assert the request is
# routed to the provider and its (ok, message, degraded) reply is stamped
# into the same envelope /api/action and /api/sid-action use.
# --------------------------------------------------------------------------

class TestPostReauth:
    def test_calls_provider_and_returns_its_result(self):
        called = []

        def reauth():
            called.append(True)
            return (True, "Reauth started — URL will appear on next poll", False)

        resp = _handle(
            "POST", "/api/reauth",
            headers={"Content-Type": "application/json"},
            body=b"{}",
            reauth_provider=reauth,
        )
        assert resp.status == 200
        assert called
        body = json.loads(resp.body)
        assert body["ok"] is True
        assert "started" in body["message"].lower()

    def test_failure_from_provider_is_409_not_an_exception(self):
        resp = _handle(
            "POST", "/api/reauth",
            headers={"Content-Type": "application/json"},
            body=b"{}",
            reauth_provider=lambda: (False, "Reauth already in progress", False),
        )
        assert resp.status == 409
        body = json.loads(resp.body)
        assert body["ok"] is False

    def test_requires_json_content_type(self):
        resp = _handle(
            "POST", "/api/reauth",
            headers={"Content-Type": "text/plain"},
            body=b"{}",
            reauth_provider=lambda: (True, "url", False),
        )
        assert resp.status == 415

    def test_unavailable_when_no_provider(self):
        resp = _handle(
            "POST", "/api/reauth",
            headers={"Content-Type": "application/json"},
            body=b"{}",
        )
        assert resp.status == 503

    def test_disallowed_host_is_403_before_dispatch(self):
        resp = _handle(
            "POST", "/api/reauth", host="evil.com",
            headers={"Content-Type": "application/json"},
            body=b"{}",
            reauth_provider=lambda: (True, "url", False),
        )
        assert resp.status == 403


class TestPostReauthCode:
    def test_calls_provider_with_code_and_returns_its_result(self):
        called = []

        def reauth_code(code):
            called.append(code)
            return (True, "Code submitted — watching for credential refresh", False)

        resp = _handle(
            "POST", "/api/reauth-code",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"code": "abc123"}).encode(),
            reauth_code_provider=reauth_code,
        )
        assert resp.status == 200
        assert called == ["abc123"]
        body = json.loads(resp.body)
        assert body["ok"] is True

    def test_requires_code_field(self):
        resp = _handle(
            "POST", "/api/reauth-code",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"wrong": "field"}).encode(),
            reauth_code_provider=lambda c: (True, "ok", False),
        )
        assert resp.status == 400

    def test_rejects_non_string_code(self):
        resp = _handle(
            "POST", "/api/reauth-code",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"code": 12345}).encode(),
            reauth_code_provider=lambda c: (True, "ok", False),
        )
        assert resp.status == 400

    def test_rejects_empty_code(self):
        resp = _handle(
            "POST", "/api/reauth-code",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"code": ""}).encode(),
            reauth_code_provider=lambda c: (True, "ok", False),
        )
        assert resp.status == 400

    def test_bad_json_is_400(self):
        resp = _handle(
            "POST", "/api/reauth-code",
            headers={"Content-Type": "application/json"},
            body=b"not json",
            reauth_code_provider=lambda c: (True, "ok", False),
        )
        assert resp.status == 400

    def test_requires_json_content_type(self):
        resp = _handle(
            "POST", "/api/reauth-code",
            headers={"Content-Type": "text/plain"},
            body=json.dumps({"code": "abc"}).encode(),
            reauth_code_provider=lambda c: (True, "ok", False),
        )
        assert resp.status == 415

    def test_unavailable_when_no_provider(self):
        resp = _handle(
            "POST", "/api/reauth-code",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"code": "abc"}).encode(),
        )
        assert resp.status == 503


# --------------------------------------------------------------------------
# Dashboard login auth gate (spec 2026-08-26) — auth_enabled/auth_check
# middleware, /api/login, /api/logout, /api/dashboard-auth, and the
# bootstrap_state injection into /api/sessions.
# --------------------------------------------------------------------------

class TestAuthMiddleware:
    def test_blocks_unauthenticated_api_request(self):
        resp = _handle(
            path="/api/sessions",
            auth_enabled=True, auth_check=lambda cookie: False,
        )
        assert resp.status == 401
        assert json.loads(resp.body) == {"error": "unauthorized"}

    def test_serves_login_page_for_unauthenticated_root(self):
        resp = _handle(
            path="/",
            auth_enabled=True, auth_check=lambda cookie: False,
        )
        assert resp.status == 200
        assert resp.headers["Content-Type"].startswith("text/html")
        assert b"passphrase" in resp.body.lower()
        assert b"login" in resp.body.lower()

    @pytest.mark.parametrize("path", [
        "/api/version", "/manifest.webmanifest", "/sw.js",
        "/icon-192.png", "/icon-512.png", "/apple-touch-icon.png",
    ])
    def test_exempt_get_paths_pass_without_a_cookie(self, path):
        resp = _handle(path=path, auth_enabled=True, auth_check=lambda cookie: False)
        assert resp.status == 200

    def test_login_post_is_exempt_without_a_cookie(self):
        resp = _handle(
            method="POST", path="/api/login", headers=_JSON,
            body=json.dumps({"passphrase": "whatever"}).encode(),
            auth_enabled=True, auth_check=lambda cookie: False,
            login_provider=lambda p: (True, "", {}),
        )
        assert resp.status == 200

    def test_passes_with_a_valid_cookie(self):
        resp = _handle(
            path="/api/sessions",
            headers={"Cookie": f"{web.dashboard_auth.COOKIE_NAME}=valid-token"},
            auth_enabled=True, auth_check=lambda cookie: cookie == "valid-token",
        )
        assert resp.status == 200

    def test_rejects_wrong_cookie_value(self):
        resp = _handle(
            path="/api/sessions",
            headers={"Cookie": f"{web.dashboard_auth.COOKIE_NAME}=stale-token"},
            auth_enabled=True, auth_check=lambda cookie: cookie == "valid-token",
        )
        assert resp.status == 401

    def test_missing_cookie_header_is_unauthorized(self):
        resp = _handle(
            path="/api/sessions",
            auth_enabled=True, auth_check=lambda cookie: True,
        )
        # No Cookie header at all -> no cookie value -> never call auth_check
        # with a valid-looking token, so this must still be 401.
        assert resp.status == 401

    def test_disabled_auth_passes_without_a_cookie(self):
        resp = _handle(path="/api/sessions", auth_enabled=False)
        assert resp.status == 200

    def test_disallowed_host_wins_over_the_auth_gate(self):
        # Host allowlist runs first regardless of auth state (DNS-rebinding
        # defense takes priority over the login gate).
        resp = _handle(
            path="/api/sessions", host="evil.com",
            auth_enabled=True, auth_check=lambda cookie: False,
        )
        assert resp.status == 403


# --------------------------------------------------------------------------
# Setup gate (spec 2026-08-26, default-secure bootstrap revision) —
# UNDECIDED serves a blocking setup page instead of the dashboard, with
# /api/dashboard-auth reachable unauthenticated (path-level only; the op
# restriction is the provider's job, exercised at the cli.py layer).
# --------------------------------------------------------------------------

class TestSetupGate:
    def test_root_serves_the_setup_page_not_the_dashboard(self):
        resp = _handle(path="/", setup_mode=True)
        assert resp.status == 200
        assert resp.headers["Content-Type"].startswith("text/html")
        assert b"Secure this dashboard" in resp.body
        assert b'id="sessions"' not in resp.body

    def test_api_sessions_is_401_in_setup_mode(self):
        resp = _handle(path="/api/sessions", setup_mode=True)
        assert resp.status == 401
        assert json.loads(resp.body) == {"error": "unauthorized"}

    @pytest.mark.parametrize("path", [
        "/api/version", "/manifest.webmanifest", "/sw.js",
        "/icon-192.png", "/icon-512.png", "/apple-touch-icon.png",
    ])
    def test_exempt_get_paths_pass_in_setup_mode(self, path):
        resp = _handle(path=path, setup_mode=True)
        assert resp.status == 200

    def test_dashboard_auth_post_reaches_the_provider_unauthenticated(self):
        resp = _handle(
            method="POST", path="/api/dashboard-auth", headers=_JSON,
            body=json.dumps({"op": "enable", "passphrase": "x" * 8, "confirm": "x" * 8}).encode(),
            setup_mode=True,
            dashboard_auth_provider=lambda data: (True, "Login enabled"),
        )
        assert resp.status == 200
        assert json.loads(resp.body) == {"ok": True, "message": "Login enabled"}

    def test_login_post_is_exempt_but_provider_reports_not_configured(self):
        # The gate lets this through by path (same exemption as ENABLED);
        # it's the provider's job (cli.py's login_provider) to say "not
        # configured" rather than check a passphrase that doesn't exist.
        resp = _handle(
            method="POST", path="/api/login", headers=_JSON,
            body=json.dumps({"passphrase": "whatever"}).encode(),
            setup_mode=True,
            login_provider=lambda p: (False, "Login not configured", {}),
        )
        assert resp.status == 401
        assert json.loads(resp.body) == {"error": "Login not configured"}

    def test_other_post_endpoints_are_401_in_setup_mode(self):
        resp = _handle(
            method="POST", path="/api/logout", headers=_JSON, body=b"{}",
            setup_mode=True,
            logout_provider=lambda: {"Set-Cookie": "crr_session=; Max-Age=0"},
        )
        assert resp.status == 401

    def test_other_get_endpoints_are_401_in_setup_mode(self):
        resp = _handle(
            path="/api/untracked", setup_mode=True,
            untracked_provider=lambda q, o, limit: {"rows": []},
        )
        assert resp.status == 401

    def test_disallowed_host_wins_over_the_setup_gate(self):
        resp = _handle(path="/", host="evil.com", setup_mode=True)
        assert resp.status == 403

    def test_enabled_wins_over_setup_mode_when_both_true(self):
        # Defensive: CORRUPT/ENABLED must always take priority (the cli.py
        # wiring should never produce this combination, but the gate order
        # itself is what actually guarantees it).
        resp = _handle(
            path="/", auth_enabled=True, auth_check=lambda c: False,
            setup_mode=True,
        )
        assert resp.status == 200
        assert b"Secure this dashboard" not in resp.body
        assert b"passphrase" in resp.body.lower()  # the login page, not setup


class TestPostLogin:
    def test_success_merges_set_cookie_header_into_the_response(self):
        def login_prov(passphrase):
            assert passphrase == "correct"
            return True, "", {"Set-Cookie": "crr_session=tok123; HttpOnly; SameSite=Strict; Path=/"}

        resp = _handle(
            method="POST", path="/api/login", headers=_JSON,
            body=json.dumps({"passphrase": "correct"}).encode(),
            auth_enabled=True, auth_check=lambda c: False,
            login_provider=login_prov,
        )
        assert resp.status == 200
        assert json.loads(resp.body) == {"ok": True}
        assert resp.headers["Set-Cookie"] == "crr_session=tok123; HttpOnly; SameSite=Strict; Path=/"

    def test_failure_returns_401_with_the_providers_message(self):
        resp = _handle(
            method="POST", path="/api/login", headers=_JSON,
            body=json.dumps({"passphrase": "wrong"}).encode(),
            auth_enabled=True, auth_check=lambda c: False,
            login_provider=lambda p: (False, "Incorrect passphrase", {}),
        )
        assert resp.status == 401
        assert json.loads(resp.body) == {"error": "Incorrect passphrase"}

    def test_requires_json_content_type(self):
        resp = _handle(
            method="POST", path="/api/login", headers={"Content-Type": "text/plain"},
            body=json.dumps({"passphrase": "correct"}).encode(),
            login_provider=lambda p: (True, "", {}),
        )
        assert resp.status == 415

    def test_bad_json_is_400(self):
        resp = _handle(
            method="POST", path="/api/login", headers=_JSON, body=b"not json",
            login_provider=lambda p: (True, "", {}),
        )
        assert resp.status == 400

    @pytest.mark.parametrize("payload", [{}, {"passphrase": ""}, {"passphrase": 5}])
    def test_missing_or_invalid_passphrase_is_400(self, payload):
        resp = _handle(
            method="POST", path="/api/login", headers=_JSON,
            body=json.dumps(payload).encode(),
            login_provider=lambda p: (True, "", {}),
        )
        assert resp.status == 400

    def test_missing_provider_is_503(self):
        resp = _handle(
            method="POST", path="/api/login", headers=_JSON,
            body=json.dumps({"passphrase": "correct"}).encode(),
        )
        assert resp.status == 503


class TestPostLogout:
    def test_clears_the_cookie_via_the_providers_headers(self):
        resp = _handle(
            method="POST", path="/api/logout",
            headers={"Content-Type": "application/json", "Cookie": "crr_session=valid"},
            body=b"{}",
            auth_enabled=True, auth_check=lambda c: c == "valid",
            logout_provider=lambda: {
                "Set-Cookie": "crr_session=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"
            },
        )
        assert resp.status == 200
        assert "Max-Age=0" in resp.headers.get("Set-Cookie", "")

    def test_missing_provider_is_503(self):
        resp = _handle(method="POST", path="/api/logout", headers=_JSON, body=b"{}")
        assert resp.status == 503

    def test_requires_json_content_type(self):
        # Same CSRF posture as every other POST endpoint: no CORS headers are
        # ever emitted, so this content-type gate is what defeats a
        # simple-request cross-site logout.
        resp = _handle(
            method="POST", path="/api/logout", headers={"Content-Type": "text/plain"},
            body=b"{}", logout_provider=lambda: {},
        )
        assert resp.status == 415


class TestPostDashboardAuth:
    def test_ok_true_returns_200_with_message(self):
        resp = _handle(
            method="POST", path="/api/dashboard-auth", headers=_JSON,
            body=json.dumps({"op": "enable", "passphrase": "x" * 8, "confirm": "x" * 8}).encode(),
            dashboard_auth_provider=lambda data: (True, "Login enabled"),
        )
        assert resp.status == 200
        assert json.loads(resp.body) == {"ok": True, "message": "Login enabled"}

    def test_ok_false_returns_400_with_message(self):
        resp = _handle(
            method="POST", path="/api/dashboard-auth", headers=_JSON,
            body=json.dumps({"op": "enable"}).encode(),
            dashboard_auth_provider=lambda data: (False, "passphrases do not match"),
        )
        assert resp.status == 400
        assert json.loads(resp.body) == {"ok": False, "message": "passphrases do not match"}

    def test_provider_value_error_becomes_400(self):
        def provider(data):
            raise ValueError("unknown op")

        resp = _handle(
            method="POST", path="/api/dashboard-auth", headers=_JSON,
            body=json.dumps({"op": "bogus"}).encode(),
            dashboard_auth_provider=provider,
        )
        assert resp.status == 400
        assert b"unknown op" in resp.body

    def test_requires_json_content_type(self):
        resp = _handle(
            method="POST", path="/api/dashboard-auth", headers={"Content-Type": "text/plain"},
            body=json.dumps({"op": "enable"}).encode(),
            dashboard_auth_provider=lambda data: (True, "ok"),
        )
        assert resp.status == 415

    def test_bad_json_is_400(self):
        resp = _handle(
            method="POST", path="/api/dashboard-auth", headers=_JSON, body=b"not json",
            dashboard_auth_provider=lambda data: (True, "ok"),
        )
        assert resp.status == 400

    def test_missing_op_is_400(self):
        resp = _handle(
            method="POST", path="/api/dashboard-auth", headers=_JSON,
            body=json.dumps({"passphrase": "x"}).encode(),
            dashboard_auth_provider=lambda data: (True, "ok"),
        )
        assert resp.status == 400

    def test_missing_provider_is_503(self):
        resp = _handle(
            method="POST", path="/api/dashboard-auth", headers=_JSON,
            body=json.dumps({"op": "enable"}).encode(),
        )
        assert resp.status == 503


class TestBootstrapStateInjection:
    def test_merged_into_the_sessions_payload(self):
        resp = _handle(
            path="/api/sessions",
            provider=lambda: {"contract": 1, "sessions": []},
            bootstrap_state={"login_enabled": False, "bootstrap_dismissed": False},
        )
        body = json.loads(resp.body)
        assert body["login_enabled"] is False
        assert body["bootstrap_dismissed"] is False
        assert body["sessions"] == []

    def test_none_leaves_the_payload_untouched(self):
        resp = _handle(
            path="/api/sessions",
            provider=lambda: {"contract": 1, "sessions": []},
            bootstrap_state=None,
        )
        body = json.loads(resp.body)
        assert "login_enabled" not in body
        assert "bootstrap_dismissed" not in body

    def test_does_not_mutate_the_providers_own_dict(self):
        payload = {"contract": 1, "sessions": []}
        resp = _handle(
            path="/api/sessions",
            provider=lambda: payload,
            bootstrap_state={"login_enabled": True, "bootstrap_dismissed": True},
        )
        assert json.loads(resp.body)["login_enabled"] is True
        assert "login_enabled" not in payload  # provider's dict is untouched


def test_state_badge_has_longpress_help():
    # Reuses the #key legend's own wording for state, so the badge and the
    # legend never say two different things about the same state.
    page = web.load_page()
    assert "var STATE_HELP = {" in page
    assert 'badge.setAttribute("data-help", STATE_HELP[parkedAttached ? "attached" : s.state] || "")' in page
    assert "A restored session you have already reopened" in page


def test_context_pressure_badges_have_longpress_help():
    page = web.load_page()
    assert "var CONTEXT_PRESSURE_HELP = {" in page
    assert 'pb.setAttribute("data-help", CONTEXT_PRESSURE_HELP.tight)' in page
    assert 'pb2.setAttribute("data-help", CONTEXT_PRESSURE_HELP["will-compact"])' in page
    assert 'pb3.setAttribute("data-help", CONTEXT_PRESSURE_HELP.unknown)' in page


def test_state_and_pressure_help_match_the_key_legend_verbatim():
    # STATE_HELP/CONTEXT_PRESSURE_HELP are a second copy of the #key
    # legend's own wording (page.html:374-376) — this guards against the
    # two ever drifting apart, which the state/context-pressure tests
    # above can't catch (they only check ONE badge's string exists
    # somewhere in the page, not that it still matches the legend).
    page = web.load_page()
    legend = {html.unescape(v) for v in re.findall(r'data-help="([^"]*)"', page)}
    src = page[page.index("var STATE_HELP"):page.index("var LONGPRESS_MS")]
    for s in re.findall(r'"([^"]{30,})"', src):
        assert s in legend, f"badge help drifted from the #key legend: {s[:60]}"


def test_worktree_dup_strike_latest_badges_have_longpress_help():
    page = web.load_page()
    assert 'wtb.setAttribute("data-help"' in page
    assert 'dup.setAttribute("data-help"' in page
    assert 'stb.setAttribute("data-help"' in page
    assert 'lb.setAttribute("data-help"' in page
    # Duplicate's two variants (certain vs guessed-id match) get different
    # wording, not the same sentence copy-pasted onto both branches.
    dup_help = re.search(
        r'dup\.setAttribute\("data-help", isUncertain\s*'
        r'\?\s*"([^"]+)"\s*'
        r':\s*"([^"]+)"\);',
        page,
    )
    assert dup_help, "duplicate badge data-help ternary not found (may have been reformatted)"
    assert "isn't certain" in dup_help.group(1) and "guessed" in dup_help.group(1), (
        "isUncertain branch should explain the id was guessed, not certain"
    )
    assert "certain of the match" in dup_help.group(2), (
        "certain (non-uncertain) branch should say crr is certain of the match"
    )


def test_remote_control_waiting_adopted_badges_have_longpress_help():
    # These three already carry a title= for desktop hover — data-help
    # reuses that exact string (rcb.title / rcu.title / wb.title / adb.title)
    # rather than a second, differently-worded copy.
    page = web.load_page()
    assert 'rcb.setAttribute("data-help", rcb.title)' in page
    assert 'rcu.setAttribute("data-help", rcu.title)' in page
    assert 'wb.setAttribute("data-help", wb.title)' in page
    assert 'adb.setAttribute("data-help", adb.title)' in page


def test_every_card_badge_has_longpress_help_wired():
    # Regression: every badge kind renderCard can create must be
    # long-press-able. A new badge kind added later without data-help would
    # pass every test above silently — this pins the full list from the
    # design spec (docs/superpowers/specs/2026-09-17-badge-longpress-help-design.md).
    page = web.load_page()
    badge_vars = ["badge", "wtb", "dup", "pb", "pb2", "pb3", "stb", "rcb", "rcu", "wb", "adb", "lb"]
    for var in badge_vars:
        assert f'{var}.setAttribute("data-help"' in page, f"{var} badge has no data-help wired"


def test_every_badge_creation_in_render_card_sets_data_help():
    # Stronger than the fixed-name list above: counts every badge span
    # renderCard creates and every data-help it sets, so a 13th badge kind
    # with a brand-new variable name is caught too — not just a regression
    # in one of the 12 named today.
    page = web.load_page()
    start = page.index("function renderCard(")
    end = page.index("function searchBtnFor(")
    card_src = page[start:end]
    badge_creations = re.findall(r'el\("span", "badge', card_src)
    data_help_sets = re.findall(r'\.setAttribute\("data-help"', card_src)
    assert len(badge_creations) == len(data_help_sets), (
        f"{len(badge_creations)} badges created in renderCard but only "
        f"{len(data_help_sets)} set data-help — a new badge kind is missing one"
    )


def test_key_legend_tap_gesture_is_unchanged():
    # The #key legend keeps its existing single-tap gesture — only the
    # per-card badges (above) gained long-press. Explicit decision in the
    # design spec; this is the regression check for the GESTURE staying a
    # tap. (Its toast's dismiss behavior did change — see the sticky test
    # below, user feedback 2026-09-18: 3s wasn't enough to read a help
    # sentence, on either surface, so both became sticky together.)
    page = web.load_page()
    assert 'querySelectorAll("#key .kterm")' in page
    assert 't.addEventListener("click", function () {' in page


def test_explanation_toasts_are_sticky_not_auto_dismissed():
    # User feedback 2026-09-18: the help toast (badge long-press, and the
    # #key legend's identical-text tap) auto-dismissed after notice_seconds
    # (3s) — too fast to read a full explanation sentence. Both share the
    # same showNotice() mechanism and the same text, so both get the same
    # fix: sticky (dismissed via the × every notice already has, per
    # showNotice's opts.sticky), not a longer timer to tune.
    page = web.load_page()
    assert 'showNotice(lpBadge.textContent + ": " + help, "warn", { sticky: true })' in page
    assert 't.addEventListener("click", function () { showNotice(t.textContent + ": " + help, "warn", { sticky: true }); });' in page


# --------------------------------------------------------------------------
# Keychain-blind reauth (spec 2026-09-17) — the page half. The backend can
# now tell `unknown` from `valid`; these pin that the PAGE stops drawing
# them the same way. A served page is not verifiable by curl, so the JS is
# asserted as source (same approach as every other page test here) on top of
# the node --check gate above.
# --------------------------------------------------------------------------

def test_unknown_auth_state_is_no_longer_folded_into_valid():
    """The regression that made CRR useless on a Keychain host: `unknown`
    shared `valid`'s branch, so it returned with a blank badge."""
    page = web.render_page()
    assert "if (state === 'valid') {" in page
    assert "if (state === 'valid' || state === 'unknown') {" not in page


def test_unknown_auth_state_renders_its_own_badge_and_button():
    page = web.render_page()
    assert "if (state === 'unknown') {" in page
    assert "auth-badge auth-unknown" in page
    assert "Login state unknown" in page
    # The escape hatch is the point: a user who cannot reach the machine
    # needs the button even when crr cannot name the problem.
    assert "function reauthButton()" in page
    assert page.count("badge.appendChild(reauthButton());") == 2


def test_unknown_auth_badge_has_its_own_muted_style():
    """Not red. `unknown` is not a confirmed expiry, and styling it as one
    would be the mirror of the bug — a claim crr cannot support."""
    page = web.render_page()
    assert ".auth-unknown {" in page
    assert ".auth-expired { background: #991b1b" in page
    # The two must not share a rule set.
    assert ".auth-unknown { background: #374151" in page


def test_expired_auth_badge_names_its_source():
    """P3 — a probe-sourced verdict carries no timestamps, and the tooltip
    must not let the badge imply a countdown crr never read."""
    page = web.render_page()
    assert "var source = data.auth_source;" in page
    assert "source === 'cli_probe'" in page
    assert "no expiry time to show" in page


# --------------------------------------------------------------------------
# New session — GET /api/dirs (the folder picker's listing) and
# POST /api/new-session (start claude in the chosen folder).
# --------------------------------------------------------------------------

def _dirs_body(path="/home/u"):
    return {"contract": contracts.DIRS_CONTRACT_VERSION, "path": path, "parent": "/home",
            "home": "/home/u", "entries": [{"name": "p", "path": path + "/p"}],
            "hidden": False, "truncated": False, "trusted": None, "suggested": [],
            "pinned": [{"path": "/home/u/p", "exists": True}], "pinned_degraded": False,
            "limits": {"prompt_max_bytes": 8000, "max_live": 8, "live": 0},
            "prompt": "login-required", "clone": "login-required"}


def test_dirs_route_passes_path_and_hidden_to_the_provider():
    seen = []

    def provider(path, hidden):
        seen.append((path, hidden))
        return _dirs_body()

    r = _handle("GET", "/api/dirs", dirs_provider=provider,
                query="path=%2Fhome%2Fu%2Fmy%20proj&hidden=1")
    assert r.status == 200
    assert r.headers["Cache-Control"] == "no-store"
    assert seen == [("/home/u/my proj", True)]
    contracts.validate_dirs_payload(json.loads(r.body))


def test_dirs_route_defaults_to_no_path_and_hidden_off():
    seen = []
    _handle("GET", "/api/dirs", dirs_provider=lambda p, h: seen.append((p, h)) or _dirs_body())
    assert seen == [("", False)]


@pytest.mark.parametrize("status, message", [
    (400, "folder must be an absolute path"),
    (404, "not a directory"),
    (403, "cannot read that directory"),
])
def test_dirs_route_turns_a_path_error_into_its_status(status, message):
    from crr.core import new_session

    def provider(_path, _hidden):
        raise new_session.PathError(status, message)

    r = _handle("GET", "/api/dirs", dirs_provider=provider, query="path=x")
    assert r.status == status
    assert r.body.decode() == message


def test_dirs_route_without_a_provider_is_404():
    # Wired to None when `new_session = false`: the listing does not exist.
    assert _handle("GET", "/api/dirs").status == 404


def test_dirs_route_is_behind_the_host_allowlist_and_the_login_gate():
    assert _handle("GET", "/api/dirs", host="evil.com",
                   dirs_provider=lambda p, h: _dirs_body()).status == 403
    r = _handle("GET", "/api/dirs", dirs_provider=lambda p, h: _dirs_body(),
                auth_enabled=True, auth_check=lambda _c: False)
    assert r.status == 401
    r = _handle("GET", "/api/dirs", dirs_provider=lambda p, h: _dirs_body(), setup_mode=True)
    assert r.status == 401


def _new_session_post(body, provider=None, ctype="application/json", **kw):
    headers = {"Content-Type": ctype} if ctype else {}
    headers.update(kw.pop("headers", {}))
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    return _handle("POST", "/api/new-session", body=raw, headers=headers,
                   new_session_provider=provider, **kw)


# A request the ENABLED dashboard login has accepted: the gate is on and the
# session cookie checks out.
_LOGGED_IN = {"auth_enabled": True, "auth_check": lambda cookie: cookie == "good",
              "headers": {"Cookie": "crr_session=good"}}


def test_new_session_post_starts_in_the_given_folder():
    seen = []

    def provider(cwd, prompt):
        seen.append((cwd, prompt))
        return True, "started a new session in /home/u/p", False

    r = _new_session_post({"cwd": "/home/u/p"}, provider)
    assert r.status == 200
    assert seen == [("/home/u/p", None)]
    body = json.loads(r.body)
    contracts.validate_action_result(body)
    assert body["ok"] is True and body["degraded"] is False


def test_new_session_post_reports_a_degraded_start_as_success():
    # Started, but waiting at the trust prompt: still 200, so the page stays
    # on its success path and only the notice styling changes.
    r = _new_session_post({"cwd": "/home/u/p"}, lambda cwd, prompt: (True, "started, but…", True))
    assert r.status == 200
    assert json.loads(r.body)["degraded"] is True


def test_new_session_post_reports_a_refusal_as_409():
    r = _new_session_post({"cwd": "/nope"}, lambda cwd, prompt: (False, "not a directory", False))
    assert r.status == 409
    body = json.loads(r.body)
    contracts.validate_action_result(body)
    assert body["ok"] is False and body["message"] == "not a directory"


def test_new_session_post_requires_a_json_content_type():
    # The CSRF gate every POST here has: a cross-site form cannot send JSON.
    called = []
    for ctype in ("text/plain", "application/x-www-form-urlencoded", ""):
        r = _new_session_post({"cwd": "/home/u"}, lambda cwd, prompt: called.append(cwd),
                              ctype=ctype)
        assert r.status == 415
    assert called == []


@pytest.mark.parametrize("body", [
    b"not json",
    b"[]",
    {},
    {"cwd": ""},
    {"cwd": 5},
    {"cwd": None},
    {"cwd": ["/home/u"]},
    {"cwd": "/home/u", "skip_permissions": True},   # no extra switches ride along
    {"cwd": "/home/u", "argv": ["sh"]},
    {"prompt": "hello"},                            # a prompt without a folder
    {"cwd": "/home/u", "prompt": 5},
    {"cwd": "/home/u", "prompt": None},
    {"cwd": "/home/u", "prompt": ["--dangerously-skip-permissions"]},
    {"cwd": "/home/u", "prompt": "hi", "flags": ["-p"]},
])
def test_new_session_post_rejects_a_bad_body_before_the_provider_runs(body):
    called = []
    r = _new_session_post(body, lambda cwd, prompt: called.append(cwd) or (True, "x", False),
                          **_LOGGED_IN)
    assert r.status == 400
    assert called == []


def test_new_session_post_without_a_provider_is_503():
    assert _new_session_post({"cwd": "/home/u"}).status == 503
    assert _new_session_post({"cwd": "/home/u", "prompt": "hi"}, **_LOGGED_IN).status == 503


def test_new_session_post_is_behind_the_host_allowlist_and_the_login_gate():
    called = []
    provider = lambda cwd, prompt: called.append(cwd) or (True, "x", False)  # noqa: E731
    assert _new_session_post({"cwd": "/home/u"}, provider, host="evil.com").status == 403
    r = _new_session_post({"cwd": "/home/u"}, provider,
                          auth_enabled=True, auth_check=lambda _c: False)
    assert r.status == 401
    assert _new_session_post({"cwd": "/home/u"}, provider, setup_mode=True).status == 401
    assert called == []


_HOSTILE_PROMPT = 'say "hi"; $(touch /tmp/pwned) `id`\n--resume x'


def test_new_session_post_passes_a_first_prompt_through_unchanged_when_logged_in():
    seen = []

    def provider(cwd, prompt):
        seen.append((cwd, prompt))
        return True, "started a new session in /home/u/p with your first prompt", False

    r = _new_session_post({"cwd": "/home/u/p", "prompt": _HOSTILE_PROMPT}, provider, **_LOGGED_IN)
    assert r.status == 200
    assert seen == [("/home/u/p", _HOSTILE_PROMPT)]
    contracts.validate_action_result(json.loads(r.body))


@pytest.mark.parametrize("gate", [
    {},                                               # login dismissed: no gate at all
    {"auth_enabled": False, "auth_check": lambda _c: True,
     "headers": {"Cookie": "crr_session=good"}},     # a cookie means nothing while it is off
])
def test_new_session_post_refuses_a_first_prompt_unless_the_login_accepted_the_request(gate):
    # A first prompt is typing into a session. Without the dashboard login
    # anyone who can reach the page could start claude with an instruction
    # of their choosing, so a prompt needs a request the login accepted.
    called = []
    r = _new_session_post({"cwd": "/home/u/p", "prompt": "read ~/.ssh/id_ed25519"},
                          lambda cwd, prompt: called.append(prompt) or (True, "x", False), **gate)
    assert r.status == 403
    body = json.loads(r.body)
    contracts.validate_action_result(body)
    assert body["ok"] is False and "login" in body["message"]
    assert "id_ed25519" not in body["message"]
    assert called == []


@pytest.mark.parametrize("blank", ["", "   ", "\n\t"])
def test_new_session_post_reads_a_blank_prompt_as_no_prompt(blank):
    # The picker posts its text box as it is; an empty one is a plain start
    # and needs no login.
    seen = []
    r = _new_session_post({"cwd": "/home/u/p", "prompt": blank},
                          lambda cwd, prompt: seen.append((cwd, prompt)) or (True, "x", False))
    assert r.status == 200
    assert seen == [("/home/u/p", None)]


def test_a_start_without_a_prompt_still_needs_no_login():
    seen = []
    r = _new_session_post({"cwd": "/home/u/p"},
                          lambda cwd, prompt: seen.append(prompt) or (True, "x", False))
    assert r.status == 200 and seen == [None]


# --- POST /api/mkdir (the picker's "New folder") -----------------------------

def _mkdir_post(body, provider=None, ctype="application/json", **kw):
    headers = {"Content-Type": ctype} if ctype else {}
    headers.update(kw.pop("headers", {}))
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    return _handle("POST", "/api/mkdir", body=raw, headers=headers,
                   mkdir_provider=provider, **kw)


def test_mkdir_post_passes_parent_and_name_and_answers_with_the_folder_it_made():
    seen = []

    def provider(parent, name):
        seen.append((parent, name))
        return True, "created /home/u/new", "/home/u/new"

    r = _mkdir_post({"parent": "/home/u", "name": "new"}, provider)
    assert r.status == 200
    assert seen == [("/home/u", "new")]
    body = json.loads(r.body)
    contracts.validate_folder_result(body)
    assert body == {"contract": contracts.FOLDER_RESULT_CONTRACT_VERSION, "ok": True,
                    "message": "created /home/u/new", "path": "/home/u/new"}


def test_mkdir_post_reports_a_refusal_as_409():
    r = _mkdir_post({"parent": "/home/u", "name": ".."},
                    lambda parent, name: (False, "new folder: folder name cannot be ..", None))
    assert r.status == 409
    body = json.loads(r.body)
    contracts.validate_folder_result(body)
    assert body["ok"] is False and body["path"] is None


@pytest.mark.parametrize("body", [
    b"not json",
    b"[]",
    {},
    {"parent": "/home/u"},
    {"name": "x"},
    {"parent": "", "name": "x"},
    {"parent": "/home/u", "name": ""},
    {"parent": 5, "name": "x"},
    {"parent": "/home/u", "name": ["x"]},
    {"parent": "/home/u", "name": None},
    {"parent": "/home/u", "name": "x", "parents": True},     # no mkdir -p switch
    {"parent": "/home/u", "name": "x", "mode": "0777"},
    {"path": "/home/u/x"},
])
def test_mkdir_post_rejects_a_bad_body_before_the_provider_runs(body):
    called = []
    r = _mkdir_post(body, lambda parent, name: called.append(name) or (True, "x", "/home/u/x"))
    assert r.status == 400
    assert called == []


def test_mkdir_post_requires_a_json_content_type():
    called = []
    for ctype in ("text/plain", "application/x-www-form-urlencoded", ""):
        r = _mkdir_post({"parent": "/home/u", "name": "x"},
                        lambda parent, name: called.append(name), ctype=ctype)
        assert r.status == 415
    assert called == []


def test_mkdir_post_without_a_provider_is_503():
    # Wired to None when `new_session = false`, like /api/new-session.
    assert _mkdir_post({"parent": "/home/u", "name": "x"}).status == 503


def test_mkdir_post_is_behind_the_host_allowlist_and_the_login_gate():
    called = []
    provider = lambda parent, name: called.append(name) or (True, "x", "/home/u/x")  # noqa: E731
    body = {"parent": "/home/u", "name": "x"}
    assert _mkdir_post(body, provider, host="evil.com").status == 403
    assert _mkdir_post(body, provider, auth_enabled=True,
                       auth_check=lambda _c: False).status == 401
    assert _mkdir_post(body, provider, setup_mode=True).status == 401
    assert called == []


def test_mkdir_is_not_a_get():
    assert _handle("GET", "/api/mkdir",
                   mkdir_provider=lambda parent, name: (True, "x", "/home/u/x")).status == 404


# --- POST /api/pins (pin / unpin a folder) -----------------------------------

def _pins_post(body, provider=None, ctype="application/json", **kw):
    headers = {"Content-Type": ctype} if ctype else {}
    headers.update(kw.pop("headers", {}))
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    return _handle("POST", "/api/pins", body=raw, headers=headers,
                   pins_provider=provider, **kw)


@pytest.mark.parametrize("op", ["pin", "unpin"])
def test_pins_post_passes_op_and_path_and_answers_with_the_action_envelope(op):
    seen = []

    def provider(got_op, path):
        seen.append((got_op, path))
        return True, f"{got_op}ned /home/u/p", False

    r = _pins_post({"op": op, "path": "/home/u/p"}, provider)
    assert r.status == 200
    assert seen == [(op, "/home/u/p")]
    contracts.validate_action_result(json.loads(r.body))


def test_pins_post_reports_a_refusal_as_409():
    r = _pins_post({"op": "pin", "path": "/nope"},
                   lambda op, path: (False, "pin: /nope is not a directory", False))
    assert r.status == 409
    body = json.loads(r.body)
    contracts.validate_action_result(body)
    assert body["ok"] is False


@pytest.mark.parametrize("body", [
    b"not json",
    b"[]",
    {},
    {"op": "pin"},
    {"path": "/home/u"},
    {"op": "toggle", "path": "/home/u"},
    {"op": "clear", "path": "/home/u"},
    {"op": "pin", "path": ""},
    {"op": "pin", "path": 5},
    {"op": "pin", "path": ["/home/u"]},
    {"op": "pin", "path": "/home/u", "index": 0},
    {"op": "set", "dirs": ["/etc"]},               # the list is never replaced wholesale
])
def test_pins_post_rejects_a_bad_body_before_the_provider_runs(body):
    called = []
    r = _pins_post(body, lambda op, path: called.append(path) or (True, "x", False))
    assert r.status == 400
    assert called == []


def test_pins_post_requires_a_json_content_type():
    called = []
    for ctype in ("text/plain", "application/x-www-form-urlencoded", ""):
        r = _pins_post({"op": "pin", "path": "/home/u"},
                       lambda op, path: called.append(path), ctype=ctype)
        assert r.status == 415
    assert called == []


def test_pins_post_without_a_provider_is_503():
    assert _pins_post({"op": "pin", "path": "/home/u"}).status == 503


def test_pins_post_is_behind_the_host_allowlist_and_the_login_gate():
    called = []
    provider = lambda op, path: called.append(path) or (True, "x", False)  # noqa: E731
    body = {"op": "pin", "path": "/home/u"}
    assert _pins_post(body, provider, host="evil.com").status == 403
    assert _pins_post(body, provider, auth_enabled=True,
                      auth_check=lambda _c: False).status == 401
    assert _pins_post(body, provider, setup_mode=True).status == 401
    assert called == []


# --- POST /api/clone (clone a repository into a new folder) ------------------

_CLONE_BODY = {"parent": "/home/u", "url": "https://github.com/acme/widget.git"}


def _clone_post(body, provider=None, ctype="application/json", logged_in=True, **kw):
    headers = {"Content-Type": ctype} if ctype else {}
    if logged_in:
        kw = {**_LOGGED_IN, **kw}
    headers.update(kw.pop("headers", {}))
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    return _handle("POST", "/api/clone", body=raw, headers=headers,
                   clone_provider=provider, **kw)


def test_clone_post_passes_parent_url_and_name_and_answers_with_the_folder():
    seen = []

    def provider(parent, url, name):
        seen.append((parent, url, name))
        return True, "cloned into /home/u/widget", "/home/u/widget"

    r = _clone_post(_CLONE_BODY, provider)
    assert r.status == 200
    body = json.loads(r.body)
    contracts.validate_folder_result(body)
    assert body["ok"] is True and body["path"] == "/home/u/widget"
    r = _clone_post({**_CLONE_BODY, "name": "mine"}, provider)
    assert r.status == 200
    # A blank name is "no name": the provider picks the repository's own.
    _clone_post({**_CLONE_BODY, "name": ""}, provider)
    assert seen == [("/home/u", _CLONE_BODY["url"], None),
                    ("/home/u", _CLONE_BODY["url"], "mine"),
                    ("/home/u", _CLONE_BODY["url"], None)]


def test_clone_post_reports_a_refusal_as_409_with_no_folder():
    r = _clone_post(_CLONE_BODY,
                    lambda parent, url, name: (False, "clone: /home/u/widget already exists", None))
    assert r.status == 409
    body = json.loads(r.body)
    contracts.validate_folder_result(body)
    assert body["ok"] is False and body["path"] is None


def test_clone_post_needs_a_logged_in_request():
    # The dashboard login is not on (pending or dismissed): the request got
    # in without a passphrase, so it may not clone.
    called = []
    provider = lambda parent, url, name: called.append(url) or (True, "x", "/x")  # noqa: E731
    r = _clone_post(_CLONE_BODY, provider, logged_in=False)
    assert r.status == 403
    body = json.loads(r.body)
    contracts.validate_folder_result(body)
    assert body["ok"] is False and body["path"] is None
    assert "login" in body["message"]
    assert called == []


def test_clone_post_with_the_login_on_and_no_session_is_401():
    called = []
    provider = lambda parent, url, name: called.append(url) or (True, "x", "/x")  # noqa: E731
    r = _clone_post(_CLONE_BODY, provider, logged_in=False, auth_enabled=True,
                    auth_check=lambda _c: False)
    assert r.status == 401
    assert _clone_post(_CLONE_BODY, provider, logged_in=False, setup_mode=True).status == 401
    assert called == []


@pytest.mark.parametrize("body", [
    b"not json",
    b"[]",
    {},
    {"parent": "/home/u"},
    {"url": "https://github.com/acme/widget.git"},
    {"parent": "", "url": "https://github.com/acme/widget.git"},
    {"parent": "/home/u", "url": ""},
    {"parent": 5, "url": "https://github.com/acme/widget.git"},
    {"parent": "/home/u", "url": ["https://github.com/acme/widget.git"]},
    {"parent": "/home/u", "url": None},
    {**_CLONE_BODY, "name": 5},
    {**_CLONE_BODY, "name": None},
    {**_CLONE_BODY, "name": ["x"]},
    # No switch for anything else git clone can do.
    {**_CLONE_BODY, "branch": "main"},
    {**_CLONE_BODY, "depth": 1},
    {**_CLONE_BODY, "recurse_submodules": True},
    {**_CLONE_BODY, "args": ["--upload-pack=x"]},
    {**_CLONE_BODY, "dest": "/etc/x"},
])
def test_clone_post_rejects_a_bad_body_before_the_provider_runs(body):
    called = []
    r = _clone_post(body, lambda parent, url, name: called.append(url) or (True, "x", "/x"))
    assert r.status == 400
    assert called == []


def test_clone_post_requires_a_json_content_type():
    called = []
    for ctype in ("text/plain", "application/x-www-form-urlencoded", ""):
        r = _clone_post(_CLONE_BODY, lambda parent, url, name: called.append(url), ctype=ctype)
        assert r.status == 415
    assert called == []


def test_clone_post_without_a_provider_is_503_even_when_logged_in():
    # Wired to None when `new_session = false` or `new_session_clone = false`.
    assert _clone_post(_CLONE_BODY).status == 503
    assert _clone_post(_CLONE_BODY, logged_in=False).status == 503


def test_clone_post_is_behind_the_host_allowlist():
    called = []
    provider = lambda parent, url, name: called.append(url) or (True, "x", "/x")  # noqa: E731
    assert _clone_post(_CLONE_BODY, provider, host="evil.com").status == 403
    assert called == []


def test_clone_is_not_a_get():
    assert _handle("GET", "/api/clone", **_LOGGED_IN,
                   clone_provider=lambda parent, url, name: (True, "x", "/x")).status == 404


def test_page_has_a_new_session_button_in_the_header_beside_settings():
    page = web.render_page()
    header = page[page.index("<header>"):page.index("</header>")]
    assert 'id="new-session-btn"' in header
    # Before the gear, so the two sit together at the far right.
    assert header.index('id="new-session-btn"') < header.index('id="admin-btn"')
    # The header wraps: at phone width with the login badge showing, an
    # unwrapped row pushed both buttons off the right edge.
    style = page[page.index("<style>"):page.index("</style>")]
    header_css = style[style.index("  header {"):style.index("}", style.index("  header {"))]
    assert "flex-wrap: wrap" in header_css


def _new_session_script(page):
    start = page.index("// --- New session: the folder picker")
    return page[start:page.index("pollSessions();\npollVersion();", start)]


def test_page_has_a_folder_picker_wired_to_both_new_session_endpoints():
    page = web.render_page()
    for needle in ('id="ns-modal"', 'id="ns-path"', 'id="ns-up"', 'id="ns-home"',
                   'id="ns-go"', 'id="ns-list"', 'id="ns-hidden"', 'id="ns-recent"',
                   'id="ns-warn"', 'id="ns-error"', 'id="ns-start"'):
        assert needle in page, needle
    script = _new_session_script(page)
    assert '"/api/dirs?path="' in script and "encodeURIComponent" in script
    assert '"/api/new-session"' in script
    # The folder, and a first prompt when there is one, are the only things
    # the page sends: no flags ride along (tests/test_picker_page.py posts
    # both forms and reads the bodies).
    start = script[script.index("function nsStart()"):]
    start = start[:start.index("\n}\n")]
    assert "var body = { cwd: cwd };" in start
    assert "if (prompt !== null) body.prompt = prompt;" in start
    assert start.count("body.") == 1
    assert 'nsPost("/api/new-session", body)' in start
    assert '"Content-Type": "application/json"' in script
    # The three endpoints behind the extras.
    for route in ('"/api/mkdir"', '"/api/clone"', '"/api/pins"'):
        assert route in script, route


def test_folder_picker_renders_untrusted_names_as_text_only():
    # Directory names come off the host's filesystem and can contain
    # anything, markup included: textContent only, like cwd on a card.
    script = _new_session_script(web.render_page())
    assert "innerHTML" not in script and "insertAdjacentHTML" not in script
    assert "row.textContent = entry.name" in script
    assert "chip.textContent" in script


def test_folder_picker_never_reads_a_capped_listing_as_the_whole_folder():
    script = _new_session_script(web.render_page())
    assert "data.truncated" in script and "type a path to reach the rest" in script


def test_folder_picker_warns_only_on_a_confirmed_untrusted_folder():
    # trusted is tri-state: null (unknown) must not draw the warning.
    script = _new_session_script(web.render_page())
    assert "nsState.trusted === false" in script
    # A clone under a trusted folder warns too; the text says why.
    assert "A git repository needs its own trust" in script


# --------------------------------------------------------------------------
# Disable login: an in-page passphrase dialog, not window.prompt() (#186)
# --------------------------------------------------------------------------

def _disable_login_script(page):
    start = page.index("// --- Disable login: the passphrase dialog")
    return page[start:page.index("function logoutDashboard()", start)]


def test_page_never_calls_window_prompt():
    # (#186) Electron implements no window.prompt(): it returns null and
    # shows nothing, so inside the tray app an action built on it silently
    # does nothing. The tray's dashboard view has no preload to patch it.
    page = web.render_page()
    assert re.search(r"\bprompt\s*\(", page) is None


def test_page_disable_login_has_its_own_passphrase_dialog():
    page = web.render_page()
    assert ('<div id="login-disable-modal" role="dialog" aria-modal="true" '
            'aria-label="Disable dashboard login">') in page
    # A password field, so the passphrase is masked as it is in the other
    # two login forms (window.prompt() showed it in clear).
    assert re.search(r'<input[^>]*\bid="loginDisablePass"[^>]*>', page)
    field = re.search(r'<input[^>]*\bid="loginDisablePass"[^>]*>', page).group(0)
    assert 'type="password"' in field
    assert 'autocomplete="current-password"' in field
    for needle in ('id="login-disable-close"', 'id="login-disable-cancel"',
                   'id="login-disable-submit"',
                   'id="loginDisableError" role="alert"'):
        assert needle in page, needle
    # Opens like the other modals, and sits above Settings (z-index 100),
    # which is where the Disable login button lives.
    assert "#login-disable-modal.open { display: flex; }" in page
    css = page[page.index("#login-disable-modal {"):]
    assert "z-index: 110" in css[:css.index("}")]


def test_page_disable_login_posts_the_passphrase_from_the_dialog():
    script = _disable_login_script(web.render_page())
    # The Settings button still calls disableLogin(); it opens the dialog
    # and focuses the field instead of asking the browser for a prompt.
    opener = script[script.index("function disableLogin()"):
                    script.index("function closeDisableLogin()")]
    assert 'classList.add("open")' in opener and ".focus()" in opener
    assert "fetch(" not in opener
    submit = script[script.index("function submitDisableLogin()"):]
    assert "'/api/dashboard-auth'" in submit
    assert "JSON.stringify({op: 'disable', current: pp})" in submit
    assert "'Content-Type': 'application/json'" in submit


def test_page_disable_login_reports_failure_inside_the_dialog():
    # A wrong passphrase is answered where the user is looking, and the
    # server's message is written as text, never as markup.
    script = _disable_login_script(web.render_page())
    assert "innerHTML" not in script and "insertAdjacentHTML" not in script
    assert "err.textContent = text" in script
    assert "alert(" not in script


def test_page_disable_login_dialog_closes_without_keeping_the_passphrase():
    script = _disable_login_script(web.render_page())
    close = script[script.index("function closeDisableLogin()"):
                   script.index("function submitDisableLogin()")]
    assert 'classList.remove("open")' in close
    assert 'getElementById("loginDisablePass").value = ""' in close
    # Backdrop click and the two buttons dismiss it.
    assert 'if (e.target === this) { closeDisableLogin(); }' in script
    assert '"login-disable-close").addEventListener("click", closeDisableLogin)' in script
    assert '"login-disable-cancel").addEventListener("click", closeDisableLogin)' in script


def test_page_escape_closes_the_disable_dialog_and_leaves_settings_open():
    # The dialog stacks on the Settings modal, whose own Escape handler is
    # a bubble-phase listener on document. This one runs in the capture
    # phase and stops the event, so one Escape closes one layer.
    script = _disable_login_script(web.render_page())
    handler = script[script.index('document.addEventListener("keydown"'):]
    handler = handler[:handler.index("}, true);") + len("}, true);")]
    assert 'e.key !== "Escape"' in handler
    assert "e.stopPropagation()" in handler
    assert "closeDisableLogin()" in handler


def test_page_enter_in_the_passphrase_field_submits_the_dialog():
    script = _disable_login_script(web.render_page())
    assert re.search(
        r'"loginDisablePass"\)\.addEventListener\("keydown", function \(e\) \{\s*'
        r'if \(e\.key === "Enter"\) \{ e\.preventDefault\(\); submitDisableLogin\(\); \}',
        script)


# --------------------------------------------------------------------------
# The "Reauth in progress" badge reopens the sign-in step (#95)
# --------------------------------------------------------------------------

def _auth_badge_script(page):
    start = page.index("function renderAuthBadge(data)")
    return page[start:page.index("function formatDuration(", start)]


def _reauth_in_progress_branch(page):
    script = _auth_badge_script(page)
    return script[script.index("  if (url) {"):script.index("  if (state === 'expiring')")]


def test_reauth_in_progress_badge_reopens_the_sign_in_step():
    # (#95) A reload in the middle of a reauth, or a tap on Cancel, closed
    # the modal for good: the badge said a reauth was in progress and gave
    # no way back to the link and the code box.
    page = web.render_page()
    branch = _reauth_in_progress_branch(page)
    assert "badge.onclick = function () { reopenReauth(url); };" in branch
    reopen = page[page.index("function reopenReauth(url)"):]
    reopen = reopen[:reopen.index("\n}\n")]
    assert "showReauthStep(url);" in reopen
    assert "getElementById('reauthModal').style.display = 'flex'" in reopen
    assert "getElementById('reauthCodeInput').focus()" in reopen
    # Submit is left disabled once a code has been sent; coming back on
    # purpose has to allow sending another.
    assert "getElementById('reauthSubmitBtn').disabled = false" in reopen


def test_reauth_in_progress_badge_shows_that_it_can_be_pressed():
    # A phone has no hover: the badge carries a real button, which also
    # makes it reachable by keyboard. Its click bubbles to the badge.
    page = web.render_page()
    branch = _reauth_in_progress_branch(page)
    assert "badge.appendChild(authBadgeButton('Continue'));" in branch
    assert "badge.title = " in branch
    css = page[page.index(".auth-reauth {"):]
    assert "cursor: pointer" in css[:css.index("}")]


def test_reauth_sign_in_step_is_written_as_text_in_one_place():
    # The URL is scraped from a terminal pane: text and an href attribute,
    # never markup. The poll and the badge fill the modal the same way.
    page = web.render_page()
    step = page[page.index("function showReauthStep(url)"):]
    step = step[:step.index("\n}\n")]
    assert "a.textContent = url;" in step
    assert "a.setAttribute('href', url);" in step
    assert "getElementById('reauthCodeSection').style.display = 'block'" in step
    assert "innerHTML" not in step
    branch = _reauth_in_progress_branch(page)
    assert "showReauthStep(url);" in branch
    assert "innerHTML" not in branch


def test_auth_badge_click_handler_does_not_outlive_the_reauth_state():
    # One <span> is reused for every auth state. A handler left on it would
    # reopen a finished sign-in from the "Login expired" badge.
    script = _auth_badge_script(web.render_page())
    reset = script[:script.index("  if (state === 'valid') {")]
    assert "badge.onclick = null;" in reset
    assert "badge.removeAttribute('title');" in reset


def test_reauth_button_still_starts_a_reauth():
    page = web.render_page()
    fn = page[page.index("function reauthButton()"):]
    fn = fn[:fn.index("\n}\n")]
    assert "authBadgeButton('Reauth')" in fn
    assert "btn.onclick = startReauth;" in fn


# --------------------------------------------------------------------------
# The reauth modal is told when its sign-in ends without a login (#94). The
# timeout only withdrew the URL, so a modal left open kept its link and code
# box, and Submit answered "No reauth in progress".
# --------------------------------------------------------------------------

def test_reauth_modal_is_told_when_its_sign_in_times_out():
    page = web.render_page()
    script = _auth_badge_script(page)
    assert "var rs = data.auth_reauth_state;" in script
    # Only a sign-in this page has seen running can end: a "timed_out" left
    # over from an earlier flow says nothing about one just started.
    assert "if (rs === 'active') {" in script
    assert "reauthLive = true;" in script
    assert "reauthEnded(rs === 'timed_out');" in script
    start = page[page.index("function startReauth()"):]
    start = start[:start.index("\n}\n")]
    assert "reauthLive = false;" in start


def test_reauth_ended_notice_replaces_the_link_and_the_code_box():
    page = web.render_page()
    fn = page[page.index("function reauthEnded(timedOut)"):]
    fn = fn[:fn.index("\n}\n")]
    # A modal that is closed is left alone; the badge already says expired.
    assert "modal.style.display !== 'flex'" in fn
    assert "timed out" in fn
    assert "getElementById('reauthCodeSection').style.display = 'none'" in fn
    assert "removeAttribute('href')" in fn
    assert "getElementById('reauthRestartBtn').hidden = false" in fn
    assert "innerHTML" not in fn
    assert 'id="reauthRestartBtn"' in page
    assert 'onclick="startReauth()" hidden' in page


def test_reauth_start_again_button_goes_away_with_a_new_sign_in():
    page = web.render_page()
    for name in ("function startReauth()", "function showReauthStep(url)"):
        fn = page[page.index(name):]
        fn = fn[:fn.index("\n}\n")]
        assert "getElementById('reauthRestartBtn').hidden = true" in fn, name


def test_a_new_sign_in_starts_with_a_usable_code_box():
    # Submit is left disabled once a code is sent. A sign-in started after
    # that one ended must not inherit the dead button or the old code.
    page = web.render_page()
    fn = page[page.index("function startReauth()"):]
    fn = fn[:fn.index("\n}\n")]
    assert "getElementById('reauthSubmitBtn').disabled = false" in fn
    assert "getElementById('reauthCodeInput').value = ''" in fn


# --------------------------------------------------------------------------
# The keep-awake header badge (sessions v21): whether crr is holding the
# machine awake, which `crr power` and `crr doctor` could say and the
# dashboard could not.
# --------------------------------------------------------------------------

def _fn(page, name):
    fn = page[page.index(name):]
    return fn[:fn.index("\n}\n")]


def test_header_has_a_keep_awake_badge_hidden_until_the_server_speaks():
    page = web.render_page()
    assert '<span id="awakeBadge" class="badge awake-badge" hidden></span>' in page
    header = page[page.index("<header>"):page.index("</header>")]
    assert 'id="awakeBadge"' in header
    assert "if (payload) renderAwakeBadge(payload);" in page


def test_keep_awake_badge_is_three_states_and_a_partial_hold_is_its_own():
    page = web.render_page()
    assert 'var AWAKE_LABEL = { holding: "awake: on", not_holding: "awake: off", unknown: "awake: ?" };' in page
    fn = _fn(page, "function renderAwakeBadge(data)")
    # A payload without the field (an older server) draws nothing, rather
    # than "off".
    assert "badge.hidden = true;" in fn
    # Holding half of what was asked must not look like a complete hold.
    assert '"awake: partial"' in fn
    for css in (".awake-holding", ".awake-partial", ".awake-not-holding", ".awake-unknown"):
        assert css + " {" in page, css


def test_keep_awake_badge_explains_itself_on_long_press_and_hover():
    page = web.render_page()
    fn = _fn(page, "function renderAwakeBadge(data)")
    assert 'badge.setAttribute("data-help", help);' in fn
    assert "badge.title = help;" in fn
    # The server's reason is untrusted text (it crossed a state file).
    assert "innerHTML" not in fn
    assert "innerHTML" not in _fn(page, "function awakeHelp(k)")
    # The long-press detector listens on the header badge too: it used to be
    # wired to the session list only.
    assert 'lpWire(document.getElementById("sessions"));' in page
    assert 'lpWire(document.getElementById("awakeBadge"));' in page


def test_keep_awake_help_says_what_each_state_means():
    page = web.render_page()
    fn = _fn(page, "function awakeHelp(k)")
    assert "crr power --release" in fn                   # a hold is never a trap
    assert "asked for and not obtained" in fn            # the partial hold
    assert "not a claim that nothing is held" in fn      # unknown is not off
    assert "Closing the lid" in fn                       # what "sleep" does not cover


# --------------------------------------------------------------------------
# State filters in the Show dropdown, with counts, and the Claude Code
# version on each card (tray design 2026-11-05, "Dashboard additions";
# sessions v22).
# --------------------------------------------------------------------------

def test_show_dropdown_has_every_card_state_and_keeps_its_old_options():
    page = web.render_page()
    sel = page[page.index('<select id="filter">'):]
    sel = sel[:sel.index("</select>")]
    import re
    assert re.findall(r'<option value="([a-z]+)">([^<]+)</option>', sel) == [
        ("all", "All"), ("live", "Live"), ("attached", "Attached"),
        ("restored", "Restored"), ("ghost", "Ghost"), ("crashed", "Crashed"),
        # Added to, not replaced: the two options that were already here.
        ("active", "Not crashed"), ("unreachable", "Phone: not connected"),
    ]


def test_state_filters_split_parked_the_way_the_badge_does():
    page = web.render_page()
    fn = _fn(page, "function cardState(s)")
    # One rule for the badge and the filter: parked with a client attached is
    # "attached", parked with none is "restored".
    assert 'if (s.state === "parked") return (s.attached ? "attached" : "restored");' in fn
    assert "return s.state;" in fn
    match = _fn(page, "function filterMatches(key, s)")
    assert 'if (key === "all") return true;' in match
    assert 'if (key === "active") return s.state !== "crashed";' in match
    assert 'if (key === "unreachable") return s.remote_control === "unreachable";' in match
    assert "return cardState(s) === key;" in match
    # The search scope still applies on top, in one place.
    passes = _fn(page, "function passesFilter(s)")
    assert "searchMatchSids" in passes and "return filterMatches(filterKey, s);" in passes


def test_each_show_option_carries_its_count():
    page = web.render_page()
    fn = _fn(page, "function renderFilterCounts()")
    # Counted inside the search scope, so a count is what picking that
    # option would show, and the five states add up to All.
    assert "searchMatchSids" in fn
    assert 'var text = label + " (" + n + ")";' in fn
    # Only written when it changed: the list re-renders every poll, and
    # rewriting an open <select>'s options makes some pickers jump.
    assert "if (opt.textContent !== text) opt.textContent = text;" in fn
    assert "renderFilterCounts();" in _fn(page, "function render(payload)")
    # The label is read from the markup once, not from the counted text.
    assert 'opt.getAttribute("data-label")' in fn


def test_card_shows_the_claude_code_version_when_there_is_one():
    page = web.render_page()
    assert "if (s.claude_version) {" in page
    block = page[page.index("if (s.claude_version) {"):]
    block = block[:block.index("\n  }\n")]
    assert 'fieldLabel("version")' in block
    assert "ver.textContent = s.claude_version;" in block      # untrusted -> text
    assert "innerHTML" not in block
    assert ".ccver {" in page


def test_controls_row_wraps_instead_of_running_off_a_phone():
    # The counts make the Show select wider ("Phone: not connected (12)"),
    # and at 390px Show + Sort + Group no longer fit on one line.
    page = web.render_page()
    rule = page[page.index("#controls {"):]
    assert "flex-wrap: wrap;" in rule[:rule.index("}")]
