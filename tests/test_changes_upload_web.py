"""Routes added with the "what changed" view and file upload, at the pure
``web.handle_request`` level, and the rule that reading a session needs the
dashboard login (``session_view_requires_login``).

The providers are fakes that record what reached them; the tests are about
what the handler lets through, in what shape, and what it refuses before a
provider (or the request body) is ever touched.
"""

import json

import pytest

from crr.core import config as cfg
from crr.core import contracts, pane, upload, web

ALLOWED = {"localhost", "127.0.0.1"}
_SID = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
_COOKIE = {"Cookie": "crr_session=good"}
_OCTET = {"Content-Type": "application/octet-stream"}


def _handle(method="GET", path="/", *, host="localhost", body=b"", headers=None, query="",
            **kw):
    h = {"Host": host}
    if headers:
        h.update(headers)
    kw.setdefault("sessions_provider", lambda: {"contract": 1, "sessions": []})
    return web.handle_request(method, path, h, body, query=query,
                              allowed_hosts=ALLOWED, allowed_suffixes=(".ts.net",), **kw)


def _logged_in(**kw):
    """A dashboard whose login is ENABLED; the request still needs the cookie."""
    return dict(auth_enabled=True, auth_check=lambda cookie: cookie == "good", **kw)


def _pane_payload(pid=4242):
    return {"contract": contracts.PANE_CONTRACT_VERSION, "pid": pid, "session_id": _SID,
            "tmux_session": f"crr-{_SID}", "state": "ok", "detail": "", "text": "> hi",
            "truncated": False, "cols": 80, "rows": 24, "input": "login-required",
            "input_detail": "needs the login", "input_max_chars": 10000, "keys": ["Enter"]}


def _chat_payload(pid=4242):
    return {"contract": contracts.CHAT_CONTRACT_VERSION, "pid": pid, "session_id": _SID,
            "state": "ok", "detail": "", "messages": [], "cursor": None, "earlier": None,
            "more": False, "reset": False, "pane": "ok", "pane_detail": "",
            "input": "login-required", "input_detail": "needs the login",
            "input_max_chars": 10000}


def _changes_payload(pid=4242):
    return {"contract": contracts.CHANGES_CONTRACT_VERSION, "pid": pid, "state": "ok",
            "detail": "", "folder": "/made-up/proj", "root": "/made-up/proj",
            "branch": "fixture-branch", "head": "a" * 40,
            "files": [{"path": "a.txt", "orig_path": None, "staged": None,
                       "unstaged": "modified"}],
            "files_truncated": False, "unstaged_diff": "+two\n", "unstaged_truncated": False,
            "staged_diff": "", "staged_truncated": False}


# One row per read route: its path, the provider keyword, a provider that
# records its arguments, and a query that is valid for it.
def _reads():
    seen = []
    return seen, [
        ("/api/pane", "pane_provider", lambda pid: seen.append(("pane", pid)) or _pane_payload(pid)),
        ("/api/chat", "chat_provider",
         lambda pid, after, before: seen.append(("chat", pid)) or _chat_payload(pid)),
        ("/api/changes", "changes_provider",
         lambda pid: seen.append(("changes", pid)) or _changes_payload(pid)),
    ]


_READ_PATHS = ["/api/pane", "/api/chat", "/api/changes"]


def _read_kw(path):
    seen, rows = _reads()
    for row_path, keyword, provider in rows:
        if row_path == path:
            return seen, {keyword: provider}
    raise AssertionError(path)


# --------------------------------------------------------------------------
# Part 1: reading needs the login.
# --------------------------------------------------------------------------

def test_the_default_is_the_configured_default_and_that_is_true():
    assert cfg.DEFAULTS["session_view_requires_login"] is True


@pytest.mark.parametrize("path", _READ_PATHS)
def test_a_read_on_a_dashboard_without_a_login_is_403_and_the_provider_never_runs(path):
    # "Continue without login" (or the login disabled again): every other
    # route answers, and reading a session does not.
    seen, kw = _read_kw(path)
    resp = _handle(path=path, query="pid=4242", **kw)
    assert resp.status == 403
    assert resp.headers["Content-Type"] == "application/json"
    assert resp.headers["Cache-Control"] == "no-store"
    assert json.loads(resp.body) == {"error": "login-required",
                                     "message": pane.VIEW_LOGIN_REQUIRED}
    assert seen == []


@pytest.mark.parametrize("path", _READ_PATHS)
def test_saying_it_out_loud_is_the_same_as_the_default(path):
    seen, kw = _read_kw(path)
    assert _handle(path=path, query="pid=4242", session_view_requires_login=True,
                   **kw).status == 403
    assert _handle(path=path, query="pid=4242", session_view_requires_login=None,
                   **kw).status == 403
    assert seen == []


@pytest.mark.parametrize("path", _READ_PATHS)
def test_a_read_with_the_login_enabled_and_the_cookie_is_served(path):
    seen, kw = _read_kw(path)
    resp = _handle(path=path, query="pid=4242", headers=_COOKIE, **_logged_in(**kw))
    assert resp.status == 200 and seen == [(path.rsplit("/", 1)[1], 4242)]


@pytest.mark.parametrize("path", _READ_PATHS)
@pytest.mark.parametrize("headers", [None, {"Cookie": "crr_session=forged"},
                                     {"Cookie": "other=good"}])
def test_a_read_with_the_login_enabled_and_no_valid_cookie_is_401_as_before(path, headers):
    # 401, not 403: the page reloads into the login page on a 401.
    seen, kw = _read_kw(path)
    resp = _handle(path=path, query="pid=4242", headers=headers, **_logged_in(**kw))
    assert resp.status == 401 and json.loads(resp.body) == {"error": "unauthorized"}
    assert seen == []


@pytest.mark.parametrize("path", _READ_PATHS)
def test_a_read_while_the_setup_choice_is_pending_is_401_as_before(path):
    seen, kw = _read_kw(path)
    assert _handle(path=path, query="pid=4242", setup_mode=True, **kw).status == 401
    assert seen == []


@pytest.mark.parametrize("path", _READ_PATHS)
def test_with_the_setting_off_a_read_needs_no_login(path):
    # session_view_requires_login = false: the behaviour before this key.
    seen, kw = _read_kw(path)
    resp = _handle(path=path, query="pid=4242", session_view_requires_login=False, **kw)
    assert resp.status == 200 and len(seen) == 1


@pytest.mark.parametrize("path", _READ_PATHS)
def test_with_the_setting_off_an_enabled_login_still_needs_its_cookie(path):
    # The key removes the extra rule, never the dashboard's own login.
    seen, kw = _read_kw(path)
    resp = _handle(path=path, query="pid=4242", session_view_requires_login=False,
                   **_logged_in(**kw))
    assert resp.status == 401 and seen == []


@pytest.mark.parametrize("path", _READ_PATHS)
def test_a_surface_that_is_off_is_404_whoever_asks(path):
    # No provider = `session_view = false` (or `session_changes = false`):
    # the endpoint does not exist, login or no login.
    assert _handle(path=path, query="pid=4242").status == 404
    assert _handle(path=path, query="pid=4242", headers=_COOKIE, **_logged_in()).status == 404
    assert _handle(path=path, query="pid=4242", session_view_requires_login=False).status == 404


@pytest.mark.parametrize("path", _READ_PATHS)
def test_the_login_refusal_comes_before_the_request_is_looked_at(path):
    # Nothing about the pid (not even "that is not a pid") is said to a
    # request that may not read.
    seen, kw = _read_kw(path)
    assert _handle(path=path, query="pid=abc", **kw).status == 403
    assert _handle(path=path, query="", **kw).status == 403


@pytest.mark.parametrize("path", _READ_PATHS)
def test_a_disallowed_host_is_still_the_first_refusal(path):
    seen, kw = _read_kw(path)
    assert _handle(path=path, query="pid=1", host="evil.example", **kw).status == 403
    resp = _handle(path=path, query="pid=1", host="evil.example", **kw)
    assert resp.body == b"forbidden" and seen == []


def test_the_other_routes_do_not_gain_the_rule():
    # Only reading a session is gated; the session list a dashboard without
    # a login already shows is unchanged.
    assert _handle(path="/api/sessions").status == 200
    assert _handle(path="/api/version").status == 200
    assert _handle(path="/").status == 200


def test_typing_is_gated_as_before_whatever_the_reading_key_says():
    called = []
    resp = _handle("POST", "/api/pane-input", body=json.dumps({"pid": 1, "key": "Enter"}).encode(),
                   headers={"Content-Type": "application/json"},
                   session_view_requires_login=False,
                   pane_input_provider=lambda *a: called.append(a) or (True, "ok"))
    assert resp.status == 403 and called == []


# --------------------------------------------------------------------------
# The page is told.
# --------------------------------------------------------------------------

_PLACEHOLDERS = ("@SESSION_VIEW_REQUIRES_LOGIN@ @SESSION_CHANGES@ @SESSION_UPLOAD@ "
                 "@UPLOAD_MAX_BYTES@")


def test_render_page_substitutes_the_new_placeholders(monkeypatch):
    monkeypatch.setattr(web, "load_page", lambda: _PLACEHOLDERS)
    assert web.render_page() == f"true true true {cfg.DEFAULTS['upload_max_bytes']}"
    assert web.render_page(session_view_requires_login=False, session_changes=False,
                           session_upload=False, upload_max_bytes=4096) == \
        "false false false 4096"


def test_handle_request_threads_the_new_render_parameters(monkeypatch):
    monkeypatch.setattr(web, "load_page", lambda: _PLACEHOLDERS)
    resp = _handle(path="/", session_view_requires_login=False, session_changes=False,
                   session_upload=True, upload_max_bytes=123)
    assert resp.body == b"false false true 123"
    assert _handle(path="/").body == \
        f"true true true {cfg.DEFAULTS['upload_max_bytes']}".encode()


def test_the_shipped_page_renders_with_the_new_parameters_and_no_placeholder_left():
    # page.html does not use them yet (its worker adds them); passing them
    # must not disturb the page that ships today.
    import re
    page = web.render_page(session_view_requires_login=False, session_changes=True,
                           session_upload=True, upload_max_bytes=1)
    assert re.findall(r"@[A-Z_]+@", page) == []
    assert page == web.render_page()


# --------------------------------------------------------------------------
# GET /api/changes
# --------------------------------------------------------------------------

def _authed(**kw):
    return dict(headers=_COOKIE, **_logged_in(**kw))


def test_changes_get_passes_the_pid_and_returns_the_payload():
    seen = []
    resp = _handle(path="/api/changes", query="pid=4242",
                   **_authed(changes_provider=lambda pid: seen.append(pid) or _changes_payload(pid)))
    assert resp.status == 200
    assert resp.headers["Content-Type"] == "application/json"
    assert resp.headers["Cache-Control"] == "no-store"
    assert seen == [4242] and isinstance(seen[0], int)
    contracts.validate_changes_payload(json.loads(resp.body))


@pytest.mark.parametrize("query", [
    "", "pid=", "pid=abc", "pid=-5", "pid=0", "pid=4242x", "pid=%204242", "pid=1.5",
    "pid=+7", "pid=0x10", "pid=9999999999999", "pid=١٢٣",
    "path=/etc", "folder=/etc&cwd=/etc", "dir=%2Fetc%2Fpasswd",
])
def test_changes_get_refuses_anything_but_a_positive_integer_pid(query):
    called = []
    resp = _handle(path="/api/changes", query=query,
                   **_authed(changes_provider=lambda pid: called.append(pid) or _changes_payload()))
    assert resp.status == 400 and called == []
    assert resp.body == b"changes: pid must be a positive integer"


def test_changes_get_ignores_every_parameter_but_the_pid():
    # Nothing a client sends can name a folder: the provider is handed an
    # int and nothing else.
    seen = []
    resp = _handle(path="/api/changes",
                   query="pid=7&path=/etc&folder=/root&cwd=%2F&root=/&git-dir=/x&filter=y",
                   **_authed(changes_provider=lambda *args: seen.append(args) or _changes_payload(7)))
    assert resp.status == 200 and seen == [(7,)]


def test_changes_is_not_a_post():
    called = []
    resp = _handle("POST", "/api/changes", query="pid=1", body=b"{}",
                   headers={**_COOKIE, "Content-Type": "application/json"},
                   **_logged_in(changes_provider=lambda pid: called.append(pid)))
    assert resp.status == 404 and called == []


# --------------------------------------------------------------------------
# POST /api/upload
# --------------------------------------------------------------------------

def _upload(body=b"made-up bytes", *, query="pid=4242&name=photo.jpg", headers=None,
            length="auto", login=True, cookie=True, provider="default", seen=None, **kw):
    h = dict(_OCTET)
    if length == "auto":
        h["Content-Length"] = str(len(body))
    elif length is not None:
        h["Content-Length"] = length
    if cookie:
        h.update(_COOKIE)
    if headers:
        h.update(headers)
    if provider == "default":
        def provider(pid, name, data):
            if seen is not None:
                seen.append((pid, name, data))
            return (True, "saved", f"/made-up/proj/.crr-uploads/{name}", name, len(data))
    if login:
        kw = _logged_in(**kw)
    return _handle("POST", "/api/upload", body=body, headers=h, query=query,
                   upload_provider=provider, **kw)


def test_upload_hands_the_provider_the_pid_the_name_and_the_bytes():
    seen = []
    resp = _upload(b"\x00\x01made-up\xff", seen=seen)
    assert resp.status == 200
    assert resp.headers["Content-Type"] == "application/json"
    assert seen == [(4242, "photo.jpg", b"\x00\x01made-up\xff")]
    result = json.loads(resp.body)
    contracts.validate_upload_result(result)
    assert result == {"contract": contracts.UPLOAD_RESULT_CONTRACT_VERSION, "ok": True,
                      "message": "saved", "path": "/made-up/proj/.crr-uploads/photo.jpg",
                      "name": "photo.jpg", "bytes": 10}


def test_upload_percent_decodes_the_name_and_passes_it_on_unjudged():
    # The handler decodes; upload.clean_name (in the provider) judges.
    seen = []
    _upload(query="pid=1&name=..%2F..%2Fmade%20up%C3%A9.txt", seen=seen)
    assert seen[0][1] == "../../made upé.txt"


def test_a_refusal_from_the_provider_is_409_and_names_no_file():
    resp = _upload(provider=lambda pid, name, data: (False, "upload: no space left", "/x/y",
                                                     "y", 5))
    assert resp.status == 409
    result = json.loads(resp.body)
    contracts.validate_upload_result(result)
    assert result["ok"] is False and result["message"] == "upload: no space left"
    assert (result["path"], result["name"], result["bytes"]) == (None, None, None)


def test_upload_is_404_when_the_surface_is_off():
    # No provider = `session_upload = false` or `session_view = false`.
    assert _upload(provider=None).status == 404
    assert _upload(provider=None, login=False).status == 404


def test_upload_is_not_a_get():
    resp = _handle(path="/api/upload", query="pid=1&name=x", headers=_COOKIE,
                   **_logged_in(upload_provider=lambda *a: (True, "", "/x/y", "y", 1)))
    assert resp.status == 404


@pytest.mark.parametrize("ctype", [
    None, "", "application/json", "multipart/form-data; boundary=x", "text/plain",
    "application/x-www-form-urlencoded", "application/octet-streamx", "image/png",
])
def test_upload_needs_the_octet_stream_content_type(ctype):
    # The three content types a cross-site page can send without a
    # preflight are form-urlencoded, multipart and text/plain. None of them
    # is accepted, and crr never answers a preflight.
    seen = []
    headers = {} if ctype is None else {"Content-Type": ctype}
    h = {**_COOKIE, "Content-Length": "5", **headers}
    resp = _handle("POST", "/api/upload", body=b"12345", headers=h,
                   query="pid=1&name=x.txt",
                   **_logged_in(upload_provider=lambda *a: seen.append(a)))
    assert resp.status == 415
    assert resp.body == b"content-type must be application/octet-stream"
    assert seen == []


def test_the_content_type_is_matched_tolerantly():
    assert _upload(headers={"Content-Type": "Application/Octet-Stream; x=y"}).status == 200


def test_upload_without_a_login_is_403_in_the_result_shape():
    # The login dismissed ("continue without login") or disabled again.
    seen = []
    resp = _upload(login=False, cookie=False, seen=seen)
    assert resp.status == 403
    result = json.loads(resp.body)
    contracts.validate_upload_result(result)
    assert result["ok"] is False and result["message"] == upload.LOGIN_REQUIRED
    assert seen == []
    # A cookie from some earlier login is not a login either.
    assert _upload(login=False, cookie=True, seen=seen).status == 403
    assert seen == []


def test_upload_without_a_login_is_refused_whatever_the_reading_key_says():
    seen = []
    assert _upload(login=False, seen=seen, session_view_requires_login=False).status == 403
    assert seen == []


def test_upload_with_the_login_enabled_and_no_cookie_is_401():
    seen = []
    assert _upload(cookie=False, seen=seen).status == 401
    assert _upload(cookie=False, headers={"Cookie": "crr_session=forged"}, seen=seen).status == 401
    assert seen == []


def test_upload_while_the_setup_choice_is_pending_is_401():
    seen = []
    assert _upload(login=False, cookie=False, seen=seen, setup_mode=True).status == 401
    assert seen == []


def test_upload_from_a_disallowed_host_is_403_before_anything():
    seen = []
    resp = _upload(seen=seen, host="evil.example")
    assert resp.status == 403 and resp.body == b"forbidden" and seen == []


@pytest.mark.parametrize("query,message", [
    ("name=x.txt", "upload: pid must be a positive integer"),
    ("pid=abc&name=x.txt", "upload: pid must be a positive integer"),
    ("pid=0&name=x.txt", "upload: pid must be a positive integer"),
    ("pid=-1&name=x.txt", "upload: pid must be a positive integer"),
    ("pid=1", "upload: name is required"),
    ("pid=1&name=", "upload: name is required"),
])
def test_upload_needs_a_pid_and_a_name(query, message):
    seen = []
    resp = _upload(query=query, seen=seen)
    assert resp.status == 400 and resp.body == message.encode() and seen == []


def test_upload_takes_nothing_else_from_the_query():
    seen = []
    resp = _upload(query="pid=7&name=a.txt&path=/etc&dir=/root&folder=%2F&overwrite=1", seen=seen)
    assert resp.status == 200 and seen == [(7, "a.txt", b"made-up bytes")]


def test_upload_without_a_content_length_is_411():
    seen = []
    resp = _upload(length=None, seen=seen)
    assert resp.status == 411 and seen == []
    assert resp.body == b"upload: a Content-Length is required"


@pytest.mark.parametrize("length", ["abc", "-5", "1.5", "1e3", "0x10", "", " ", "5 5", "+5",
                                    "١٢", "5,5"])
def test_upload_with_a_content_length_that_is_not_a_number_is_400(length):
    seen = []
    resp = _upload(length=length, seen=seen)
    assert resp.status == 400 and seen == []
    assert resp.body == b"invalid Content-Length"


def test_an_empty_upload_is_400():
    seen = []
    resp = _upload(b"", seen=seen)
    assert resp.status == 400 and resp.body == b"upload: the file is empty" and seen == []


def test_an_upload_over_the_limit_is_413_and_its_body_is_never_asked_for():
    seen, asked = [], []
    resp = _upload(b"", length="1001", seen=seen, upload_max_bytes=1000,
                   body_reader=lambda n: asked.append(n) or b"x" * n)
    assert resp.status == 413 and seen == [] and asked == []
    assert resp.body == (b"upload: the file is 1001 bytes; the limit is 1000 "
                         b"(upload_max_bytes)")
    # Exactly the limit is accepted.
    resp = _upload(b"", length="1000", seen=seen, upload_max_bytes=1000,
                   body_reader=lambda n: asked.append(n) or b"x" * n)
    assert resp.status == 200 and asked == [1000] and len(seen[0][2]) == 1000


def test_the_upload_limit_defaults_to_the_configured_default():
    limit = cfg.DEFAULTS["upload_max_bytes"]
    asked = []
    resp = _upload(b"", length=str(limit + 1), body_reader=lambda n: asked.append(n))
    assert resp.status == 413 and asked == []
    assert str(limit).encode() in resp.body


def test_an_absurd_content_length_is_413_not_a_crash():
    asked = []
    resp = _upload(b"", length="9" * 30, body_reader=lambda n: asked.append(n))
    assert resp.status == 413 and asked == []


@pytest.mark.parametrize("gate", ["host", "cookie", "no-login", "ctype", "pid", "name", "off"])
def test_the_body_is_not_read_until_every_other_check_has_passed(gate):
    # An upload is the one large body the dashboard accepts. A request that
    # is going to be refused anyway must not get to send it.
    asked, seen = [], []
    kw = dict(body_reader=lambda n: asked.append(n) or b"x" * n, seen=seen, length="5")
    if gate == "host":
        resp = _upload(b"", host="evil.example", **kw)
    elif gate == "cookie":
        resp = _upload(b"", cookie=False, **kw)
    elif gate == "no-login":
        resp = _upload(b"", login=False, **kw)
    elif gate == "ctype":
        resp = _upload(b"", headers={"Content-Type": "text/plain"}, **kw)
    elif gate == "pid":
        resp = _upload(b"", query="pid=x&name=a", **kw)
    elif gate == "name":
        resp = _upload(b"", query="pid=1", **kw)
    else:
        kw.pop("seen")
        resp = _upload(b"", provider=None, **kw)
    assert resp.status in (400, 401, 403, 404, 415)
    assert asked == [] and seen == []


def test_the_body_is_read_once_for_exactly_the_declared_length():
    asked, seen = [], []
    resp = _upload(b"", length="7", seen=seen,
                   body_reader=lambda n: asked.append(n) or b"1234567")
    assert resp.status == 200 and asked == [7] and seen == [(4242, "photo.jpg", b"1234567")]


@pytest.mark.parametrize("got", [b"123", b"", None, b"12345678"])
def test_a_body_that_is_not_the_declared_length_is_400_and_nothing_is_saved(got):
    # Shorter (the connection ended early), unreadable (None), or not what
    # was declared: a file crr cannot vouch for is not written.
    seen = []
    resp = _upload(b"", length="7", seen=seen, body_reader=lambda n: got)
    assert resp.status == 400 and seen == []
    assert resp.body == b"upload: the file ended before its Content-Length; nothing was saved"


def test_without_a_reader_the_body_given_is_checked_the_same_way():
    seen = []
    assert _upload(b"123", length="7", seen=seen).status == 400
    assert seen == []


# --------------------------------------------------------------------------
# What the socket layer asks before it reads any other body.
# --------------------------------------------------------------------------

def test_content_length_reads_the_header():
    assert web.content_length({"Content-Length": "12"}) == 12
    assert web.content_length({"content-length": "0"}) == 0
    assert web.content_length({}) is None
    for bad in ("abc", "-1", "1.5", "", "+3", "1 2", "١٢"):
        with pytest.raises(ValueError):
            web.content_length({"Content-Length": bad})


def test_two_content_lengths_that_disagree_are_invalid():
    # The real header object can hold a name twice.
    from email.message import Message
    headers = Message()
    headers["Content-Length"] = "5"
    headers["content-length"] = "5"
    assert web.content_length(headers) == 5
    headers["Content-Length"] = "500"
    with pytest.raises(ValueError):
        web.content_length(headers)
    assert web.body_refusal(headers, 1000).status == 400


def test_the_upload_route_reads_its_own_body():
    assert web.reads_own_body("POST", "/api/upload") is True
    for method, path in (("GET", "/api/upload"), ("POST", "/api/action"),
                         ("POST", "/api/pane-input"), ("POST", "/api/upload/"),
                         ("POST", "/api/uploads")):
        assert web.reads_own_body(method, path) is False


def test_body_refusal_for_every_other_route():
    assert web.body_refusal({"Content-Length": "100"}, 100) is None
    assert web.body_refusal({}, 100) is None                   # no body at all
    resp = web.body_refusal({"Content-Length": "101"}, 100)
    assert resp.status == 413
    assert resp.body == (b"request body is 101 bytes; the limit is 100 "
                         b"(request_body_max_bytes)")
    resp = web.body_refusal({"Content-Length": "nonsense"}, 100)
    assert resp.status == 400 and resp.body == b"invalid Content-Length"
    assert web.body_refusal({"Content-Length": "9" * 40}, 100).status == 413
