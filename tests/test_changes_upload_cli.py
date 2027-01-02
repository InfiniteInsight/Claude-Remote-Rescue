"""The "what changed" view, file upload and the request-body limits, through
what ``crr web`` really builds.

Three layers, each against the real thing below it:

* the provider closures ``_cmd_web`` makes (real journal, real login store,
  real git on a made-up repository, real files under ``tmp_path``),
  replayed through ``web.handle_request``;
* ``make_web_handler`` on a real socket, for what only a socket can show:
  that an oversize upload is refused before its body is sent, and what
  happens to a body that stops short;
* ``crr changes PID``.
"""

import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
from http.server import ThreadingHTTPServer

import pytest

from crr import cli
from crr.adapters import state_dir
from crr.core import config as cfg
from crr.core import contracts, upload, web
from crr.core.journal import JournalStore, new_entry

from test_session_cli import _PASS, _PID, FakePaneTmux, Web  # tests/ is on sys.path

_OCTET = {"Content-Type": "application/octet-stream"}
# The "what changed" view is POSIX-only by design: crr.core.changes takes only
# a folder that starts with "/", and the git reader stops git by its process
# group. On native Windows (not a supported host; WSL is) a journaled folder
# is "C:\\...", which the view reports as unknown, so these have nothing to
# read there. tests/test_changes_git.py carries the same platform mark.
_needs_git = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("git") is None,
    reason="needs git on a POSIX host")
_posix = pytest.mark.skipif(sys.platform == "win32", reason="POSIX directory handles")


@pytest.fixture
def make_web(monkeypatch, tmp_path):
    return lambda **kw: Web(monkeypatch, tmp_path, **kw)


@pytest.fixture
def own_git_world(tmp_path, monkeypatch):
    """No developer or system git configuration reaches these tests."""
    home = tmp_path / "git-home"
    home.mkdir()
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in list(os.environ):
        if name.startswith("GIT_") and name not in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM"):
            monkeypatch.delenv(name)


def _git(repo, *args):
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=fixture",
         "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false", *args],
        check=True, capture_output=True)


def _repo(tmp_path):
    """A made-up repository with one committed file, one edit and one new
    file. No remote."""
    repo = tmp_path / "made-up-repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "fixture-branch")
    (repo / "a.txt").write_text("one\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "made-up first commit")
    (repo / "a.txt").write_text("one\ntwo\n")
    (repo / "new.txt").write_text("made-up\n")
    return repo


def _folder(tmp_path):
    folder = tmp_path / "made-up-proj"
    folder.mkdir()
    return folder


def _post_upload(w, data=b"made-up bytes", *, pid=_PID, name="photo.jpg", headers=None,
                 **kw):
    return w.request("POST", "/api/upload", query=f"pid={pid}&name={name}", raw=data,
                     headers={**_OCTET, **(headers or {})}, **kw)


def _result(resp):
    out = json.loads(resp.body)
    contracts.validate_upload_result(out)
    return out


def _nothing_written(folder):
    return not (folder / upload.UPLOADS_DIR).exists()


# --------------------------------------------------------------------------
# What `crr web` hands the handler
# --------------------------------------------------------------------------

def test_crr_web_wires_the_new_providers_and_tells_the_page(make_web):
    w = make_web()
    c = w.captured
    assert callable(c["changes_provider"]) and callable(c["upload_provider"])
    assert c["session_view_requires_login"] is True
    assert c["session_changes"] is True and c["session_upload"] is True
    assert c["upload_max_bytes"] == cfg.DEFAULTS["upload_max_bytes"]
    assert c["upload_idle_timeout_seconds"] == cfg.DEFAULTS["upload_idle_timeout_seconds"]
    assert c["request_body_max_bytes"] == cfg.DEFAULTS["request_body_max_bytes"]


def test_the_configured_values_reach_the_handler(make_web):
    w = make_web(overrides={"upload_max_bytes": 4096, "upload_idle_timeout_seconds": 7,
                            "request_body_max_bytes": 70000,
                            "session_view_requires_login": False})
    c = w.captured
    assert (c["upload_max_bytes"], c["upload_idle_timeout_seconds"],
            c["request_body_max_bytes"]) == (4096, 7, 70000)
    assert c["session_view_requires_login"] is False


@pytest.mark.parametrize("overrides,changes_on,upload_on", [
    ({"session_changes": False}, False, True),
    ({"session_upload": False}, True, False),
    ({"session_view": False}, False, False),
])
def test_a_switched_off_surface_has_no_provider_and_is_a_404(make_web, tmp_path, overrides,
                                                             changes_on, upload_on):
    w = make_web(overrides=overrides)
    c = w.captured
    assert (c["changes_provider"] is not None) is changes_on
    assert (c["upload_provider"] is not None) is upload_on
    # The page is told what is really on offer.
    assert c["session_changes"] is changes_on and c["session_upload"] is upload_on
    folder = _folder(tmp_path)
    w.enable_login()
    w.journal(cwd=str(folder))
    if not changes_on:
        assert w.request("GET", "/api/changes", query=f"pid={_PID}").status == 404
    if not upload_on:
        assert _post_upload(w).status == 404
        assert _nothing_written(folder)


# --------------------------------------------------------------------------
# GET /api/changes through the real closure
# --------------------------------------------------------------------------

@_needs_git
def test_changes_reads_the_journaled_sessions_folder(make_web, tmp_path, own_git_world):
    repo = _repo(tmp_path)
    w = make_web()
    w.enable_login()
    w.journal(cwd=str(repo))
    out = w.get_json("/api/changes", f"pid={_PID}")
    contracts.validate_changes_payload(out)
    assert out["state"] == "ok" and out["branch"] == "fixture-branch"
    assert out["folder"] == str(repo) and out["root"] == str(repo)
    assert {(f["path"], f["staged"], f["unstaged"]) for f in out["files"]} == {
        ("a.txt", None, "modified"), ("new.txt", None, "untracked")}
    assert "+two" in out["unstaged_diff"] and "made-up" not in out["unstaged_diff"]
    # The view looked; it did not touch the session or the repository.
    assert w.fake.read_calls == [] and w.fake.nothing_typed()
    assert not (repo / ".git" / "index.lock").exists()


@_needs_git
def test_changes_takes_the_folder_from_the_journal_not_from_the_request(make_web, tmp_path,
                                                                        own_git_world):
    repo = _repo(tmp_path)
    elsewhere = _folder(tmp_path)
    w = make_web()
    w.enable_login()
    w.journal(cwd=str(elsewhere))
    out = w.get_json("/api/changes",
                     f"pid={_PID}&path={repo}&folder={repo}&cwd={repo}&root={repo}")
    assert out["state"] == "not-a-repo" and out["files"] == []
    assert w.get_json("/api/changes", "pid=999")["state"] == "gone"


@_needs_git
def test_changes_needs_the_cookie_once_the_login_is_enabled(make_web, tmp_path, own_git_world):
    repo = _repo(tmp_path)
    w = make_web()
    w.enable_login()
    w.journal(cwd=str(repo))
    resp = w.request("GET", "/api/changes", query=f"pid={_PID}", cookie=False)
    assert resp.status == 401 and b"two" not in resp.body


def test_changes_uses_the_configured_caps(make_web, monkeypatch, tmp_path):
    seen = {}

    def fake_read(store, browser, git, pid, **kw):
        seen.update(kw, pid=pid)
        return {"state": "gone"}

    monkeypatch.setattr(cli.changes_mod, "read", fake_read)
    w = make_web(overrides={"session_changes_timeout_seconds": 3,
                            "session_changes_max_files": 17,
                            "session_changes_max_diff_bytes": 2048})
    assert w.captured["changes_provider"](7) == {"state": "gone"}
    assert (seen["pid"], seen["timeout_seconds"], seen["max_files"],
            seen["max_diff_bytes"]) == (7, 3, 17, 2048)


# --------------------------------------------------------------------------
# POST /api/upload through the real closure
# --------------------------------------------------------------------------

@_posix
def test_upload_writes_the_file_into_the_sessions_folder(make_web, tmp_path, capsys):
    folder = _folder(tmp_path)
    w = make_web()
    w.enable_login()
    w.journal(cwd=str(folder))
    resp = _post_upload(w, b"\x89PNG made-up \x00\xff")
    assert resp.status == 200, resp.body
    out = _result(resp)
    saved = folder / ".crr-uploads" / "photo.jpg"
    assert out == {"contract": contracts.UPLOAD_RESULT_CONTRACT_VERSION, "ok": True,
                   "message": f"saved 15 bytes as {saved}", "path": str(saved),
                   "name": "photo.jpg", "bytes": 15}
    assert saved.read_bytes() == b"\x89PNG made-up \x00\xff"
    assert stat.S_IMODE(saved.stat().st_mode) == 0o600
    assert stat.S_IMODE((folder / ".crr-uploads").stat().st_mode) == 0o700
    assert (folder / ".crr-uploads" / ".gitignore").read_text() == "*\n"
    # One line in the service log: who, what name, how big. Never the bytes.
    err = capsys.readouterr().err
    assert "session-upload" in err and f"pid={_PID}" in err
    assert "name=photo.jpg" in err and "bytes=15" in err and "made-up" not in err
    # Nothing is typed into the session, and its pane is not read.
    assert w.fake.nothing_typed() and w.fake.read_calls == []


@_posix
def test_upload_works_for_a_session_that_is_not_in_tmux(make_web, tmp_path):
    folder = _folder(tmp_path)
    w = make_web(fake=FakePaneTmux(live=None))
    w.enable_login()
    w.journal(cwd=str(folder), tmux_session=None)
    assert _post_upload(w).status == 200
    assert (folder / ".crr-uploads" / "photo.jpg").read_bytes() == b"made-up bytes"


@_posix
def test_a_second_upload_of_the_same_name_gets_a_numbered_name(make_web, tmp_path):
    folder = _folder(tmp_path)
    w = make_web()
    w.enable_login()
    w.journal(cwd=str(folder))
    assert _result(_post_upload(w, b"first"))["name"] == "photo.jpg"
    assert _result(_post_upload(w, b"second"))["name"] == "photo-1.jpg"
    assert (folder / ".crr-uploads" / "photo.jpg").read_bytes() == b"first"
    assert (folder / ".crr-uploads" / "photo-1.jpg").read_bytes() == b"second"


@_posix
@pytest.mark.parametrize("name", [
    "..%2F..%2Fmade-up-escape.txt", "%2Ftmp%2Fmade-up-escape.txt", "..", "....%2F%2F",
    "..%5C..%5Cmade-up-escape.txt", "made-up%00.txt", ".crr-uploads%2F..%2F..%2Fx",
    "%E2%80%A5%2Fmade-up.txt",          # a two-dot leader that NFKC turns into ".."
])
def test_no_upload_name_lands_outside_the_uploads_folder(make_web, tmp_path, name):
    folder = _folder(tmp_path)
    w = make_web()
    w.enable_login()
    w.journal(cwd=str(folder))
    before = {p for p in tmp_path.rglob("*")}
    resp = _post_upload(w, name=name)
    assert resp.status == 200, resp.body
    out = _result(resp)
    assert os.path.dirname(out["path"]) == str(folder / ".crr-uploads")
    assert "/" not in out["name"] and not out["name"].startswith(".")
    # Everything under tmp_path that this request created is the uploads
    # folder, its .gitignore and the one file.
    new = {p for p in tmp_path.rglob("*")} - before
    uploads = folder / ".crr-uploads"
    assert new == {uploads, uploads / ".gitignore", uploads / out["name"]}


def test_upload_is_refused_on_a_dashboard_without_the_login(make_web, tmp_path, capsys):
    # OPTED OUT ("continue without login"): open dashboard, no upload.
    folder = _folder(tmp_path)
    w = make_web()
    w.auth.dismiss_bootstrap()
    w.journal(cwd=str(folder))
    resp = _post_upload(w)
    assert resp.status == 403
    assert _result(resp)["message"] == upload.LOGIN_REQUIRED
    assert _nothing_written(folder)
    assert "session-upload" not in capsys.readouterr().err


def test_upload_is_refused_whatever_the_reading_key_says(make_web, tmp_path):
    folder = _folder(tmp_path)
    w = make_web(overrides={"session_view_requires_login": False})
    w.auth.dismiss_bootstrap()
    w.journal(cwd=str(folder))
    assert _post_upload(w).status == 403 and _nothing_written(folder)


def test_upload_is_refused_without_the_session_cookie(make_web, tmp_path):
    folder = _folder(tmp_path)
    w = make_web()
    w.enable_login()
    w.journal(cwd=str(folder))
    assert _post_upload(w, cookie=False).status == 401
    assert _post_upload(w, cookie=False,
                        headers={"Cookie": "crr_session=forged"}).status == 401
    assert _nothing_written(folder)


def test_upload_is_refused_on_a_fresh_install_before_any_choice(make_web, tmp_path):
    folder = _folder(tmp_path)
    w = make_web()
    w.journal(cwd=str(folder))
    assert _post_upload(w).status == 401 and _nothing_written(folder)


def test_upload_is_refused_after_the_login_was_disabled(make_web, tmp_path):
    # The cookie of a login that no longer exists opens nothing.
    folder = _folder(tmp_path)
    w = make_web()
    w.enable_login()
    w.journal(cwd=str(folder))
    w.auth.disable(_PASS)
    resp = _post_upload(w)
    assert resp.status == 403 and _result(resp)["message"] == upload.LOGIN_REQUIRED
    assert _nothing_written(folder)


def test_the_upload_provider_itself_refuses_when_the_login_is_not_enabled(make_web, tmp_path,
                                                                          capsys):
    # The second check: even called directly (a future caller that forgot
    # the handler's gate), the provider re-reads the login store.
    folder = _folder(tmp_path)
    w = make_web()
    w.journal(cwd=str(folder))
    provider = w.captured["upload_provider"]
    for prepare in (lambda: None, w.auth.dismiss_bootstrap):
        prepare()
        assert provider(_PID, "photo.jpg", b"made-up") == (
            False, upload.LOGIN_REQUIRED, None, None, None)
    w.auth.enable(_PASS, _PASS)
    w.auth.disable(_PASS)
    assert provider(_PID, "photo.jpg", b"made-up")[0] is False
    assert _nothing_written(folder)
    assert "session-upload" not in capsys.readouterr().err


def test_upload_needs_the_octet_stream_content_type(make_web, tmp_path):
    folder = _folder(tmp_path)
    w = make_web()
    w.enable_login()
    w.journal(cwd=str(folder))
    for ctype in ("application/json", "multipart/form-data; boundary=x", "text/plain",
                  "application/x-www-form-urlencoded"):
        resp = w.request("POST", "/api/upload", query=f"pid={_PID}&name=a.txt",
                         raw=b"made-up", headers={"Content-Type": ctype})
        assert resp.status == 415
    assert _nothing_written(folder)


def test_upload_over_the_configured_limit_is_413(make_web, tmp_path):
    folder = _folder(tmp_path)
    w = make_web(overrides={"upload_max_bytes": 8})
    w.enable_login()
    w.journal(cwd=str(folder))
    resp = _post_upload(w, b"123456789")
    assert resp.status == 413 and b"upload_max_bytes" in resp.body
    assert _nothing_written(folder)


@_posix
def test_upload_at_exactly_the_configured_limit_is_saved(make_web, tmp_path):
    folder = _folder(tmp_path)
    w = make_web(overrides={"upload_max_bytes": 8})
    w.enable_login()
    w.journal(cwd=str(folder))
    assert _post_upload(w, b"12345678").status == 200


def test_upload_for_a_pid_with_no_journal_entry_is_refused(make_web, tmp_path):
    w = make_web()
    w.enable_login()
    resp = _post_upload(w, pid=999)
    assert resp.status == 409
    assert _result(resp)["message"] == "upload: session 999 is no longer tracked"


@_posix
def test_upload_refuses_a_symlinked_uploads_folder(make_web, tmp_path):
    folder = _folder(tmp_path)
    target = tmp_path / "made-up-elsewhere"
    target.mkdir()
    (folder / ".crr-uploads").symlink_to(target)
    w = make_web()
    w.enable_login()
    w.journal(cwd=str(folder))
    resp = _post_upload(w)
    assert resp.status == 409 and "will not write through it" in _result(resp)["message"]
    assert list(target.iterdir()) == []


# --------------------------------------------------------------------------
# The socket: make_web_handler on 127.0.0.1
# --------------------------------------------------------------------------

class _Server:
    """``make_web_handler`` on a real socket with a login that one cookie
    passes, and an upload provider that records what reached it."""

    def __init__(self, **kw):
        self.uploads = []
        self.actions = []

        def upload_provider(pid, name, data):
            self.uploads.append((pid, name, data))
            return True, "saved", f"/made-up/.crr-uploads/{name}", name, len(data)

        def action_provider(op, pid):
            self.actions.append((op, pid))
            return True, "done", False

        kw.setdefault("upload_provider", upload_provider)
        handler = cli.make_web_handler(
            lambda: {"contract": 1, "sessions": []}, {"localhost", "127.0.0.1"}, (".ts.net",),
            action_provider=action_provider,
            auth_enabled_fn=lambda: True, auth_check=lambda cookie: cookie == "good",
            **kw)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def exchange(self, head, body=b"", *, finish=False, wait=10.0):
        """Send ``head`` (request line + headers) and ``body`` as they are;
        return (status, response body). With ``finish`` the sending side is
        closed after the body, as a client that gave up would."""
        with socket.create_connection(("127.0.0.1", self.port), timeout=wait) as sock:
            sock.sendall(head.encode("ascii") + b"\r\n" + body)
            if finish:
                sock.shutdown(socket.SHUT_WR)
            chunks = []
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
                raw = b"".join(chunks)
                if b"\r\n\r\n" in raw:
                    headers, _, rest = raw.partition(b"\r\n\r\n")
                    for line in headers.split(b"\r\n"):
                        if line.lower().startswith(b"content-length:"):
                            if len(rest) >= int(line.split(b":")[1]):
                                return int(headers.split()[1]), rest
        raw = b"".join(chunks)
        headers, _, rest = raw.partition(b"\r\n\r\n")
        return int(headers.split()[1]), rest


@pytest.fixture
def serve():
    started = []

    def start(**kw):
        server = _Server(**kw)
        started.append(server)
        return server

    yield start
    for server in started:
        server.close()


def _upload_head(length, *, cookie="good", ctype="application/octet-stream",
                 name="photo.jpg"):
    lines = [f"POST /api/upload?pid=4242&name={name} HTTP/1.1", "Host: localhost",
             f"Content-Type: {ctype}"]
    if length is not None:
        lines.append(f"Content-Length: {length}")
    if cookie:
        lines.append(f"Cookie: crr_session={cookie}")
    return "\r\n".join(lines) + "\r\n"


def _post_head(path, length, *, cookie="good"):
    return (f"POST {path} HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\n"
            f"Content-Length: {length}\r\nCookie: crr_session={cookie}\r\n")


def test_an_upload_arrives_whole_over_the_socket(serve):
    s = serve()
    data = bytes(range(256)) * 300                       # 76,800 made-up bytes
    status, body = s.exchange(_upload_head(len(data)), data)
    assert status == 200 and json.loads(body)["bytes"] == len(data)
    assert s.uploads == [(4242, "photo.jpg", data)]


def test_an_upload_may_be_larger_than_the_ceiling_for_other_routes(serve):
    # The two limits are separate: an upload is bounded by upload_max_bytes.
    s = serve(request_body_max_bytes=64 * 1024, upload_max_bytes=1024 * 1024)
    data = b"m" * (200 * 1024)
    status, _body = s.exchange(_upload_head(len(data)), data)
    assert status == 200 and len(s.uploads[0][2]) == len(data)


def test_an_oversize_upload_is_refused_before_any_of_its_body_is_sent(serve):
    # Only the headers are sent. The answer comes back anyway, which it
    # could not if the server were waiting to read 5000 bytes first.
    s = serve(upload_max_bytes=1000, upload_idle_timeout_seconds=30)
    started = time.monotonic()
    status, body = s.exchange(_upload_head(5000), wait=10)
    assert status == 413 and b"upload_max_bytes" in body
    assert time.monotonic() - started < 5
    assert s.uploads == []


@pytest.mark.parametrize("head,expected", [
    (_upload_head(5000, cookie=None), 401),
    (_upload_head(5000, cookie="forged"), 401),
    (_upload_head(5000, ctype="text/plain"), 415),
    (_upload_head(5000, ctype="multipart/form-data; boundary=x"), 415),
    (_upload_head(None), 411),
    (_upload_head("nonsense"), 400),
    (_upload_head("-1"), 400),
    (_upload_head(0), 400),
    (_upload_head(5000, name=""), 400),
])
def test_an_upload_that_will_be_refused_is_answered_without_its_body(serve, head, expected):
    s = serve(upload_idle_timeout_seconds=30)
    started = time.monotonic()
    status, _body = s.exchange(head, wait=10)
    assert status == expected
    assert time.monotonic() - started < 5
    assert s.uploads == []


def test_a_body_shorter_than_its_length_is_refused_and_nothing_is_saved(serve):
    # The client says 100 bytes, sends 10 and hangs up its side.
    s = serve(upload_idle_timeout_seconds=30)
    status, body = s.exchange(_upload_head(100), b"0123456789", finish=True)
    assert status == 400
    assert body == b"upload: the file ended before its Content-Length; nothing was saved"
    assert s.uploads == []


def test_a_body_that_stalls_is_given_up_on_after_the_idle_timeout(serve):
    # The client says 100 bytes, sends 10 and goes quiet with the
    # connection open. The thread is not held for good.
    s = serve(upload_idle_timeout_seconds=0.3)
    started = time.monotonic()
    status, _body = s.exchange(_upload_head(100), b"0123456789", wait=10)
    assert status == 400 and s.uploads == []
    assert time.monotonic() - started < 5


@_posix
def test_a_short_upload_leaves_no_file_behind_with_the_real_saver(serve, tmp_path):
    folder = _folder(tmp_path)
    store = JournalStore(tmp_path / "state")
    store.write(new_entry(pid=4242, cwd=str(folder), host="tmux", shell="bash",
                          boot_id="boot", now="2027-01-01T00:00:00+00:00"))
    from crr.adapters.upload_saver import OsUploadSaver

    def provider(pid, name, data):
        res = upload.save(store, OsUploadSaver(), pid, name=name, data=data,
                          max_bytes=1000, upload_enabled=True, login_enabled=True,
                          log=lambda line: None, now="2027-01-01T00:00:00+00:00")
        return res.ok, res.message, res.path, res.name, res.bytes

    s = serve(upload_provider=provider)
    status, _ = s.exchange(_upload_head(100), b"0123456789", finish=True)
    assert status == 400 and _nothing_written(folder)
    status, _ = s.exchange(_upload_head(10), b"0123456789")
    assert status == 200
    assert (folder / ".crr-uploads" / "photo.jpg").read_bytes() == b"0123456789"


def test_any_other_body_over_the_ceiling_is_refused_unread(serve):
    s = serve(request_body_max_bytes=64 * 1024)
    started = time.monotonic()
    status, body = s.exchange(_post_head("/api/action", 64 * 1024 + 1), wait=10)
    assert status == 413 and b"request_body_max_bytes" in body
    assert time.monotonic() - started < 5
    assert s.actions == []
    # ...even for a request the login would have turned away, and for a GET.
    status, _ = s.exchange(_post_head("/api/action", 10**12, cookie="forged"), wait=10)
    assert status == 413
    status, _ = s.exchange("GET /api/sessions HTTP/1.1\r\nHost: localhost\r\n"
                           "Cookie: crr_session=good\r\nContent-Length: 99999999\r\n", wait=10)
    assert status == 413


@pytest.mark.parametrize("length", ["nonsense", "-5", "1.5", "+3"])
def test_a_content_length_that_is_not_a_number_is_a_400_not_a_crash(serve, length):
    s = serve()
    status, body = s.exchange(_post_head("/api/action", length), wait=10)
    assert status == 400 and body == b"invalid Content-Length"
    assert s.actions == []


def test_the_existing_routes_still_work_under_the_ceiling(serve):
    s = serve()
    op = sorted(web.ACTIONS)[0]
    body = json.dumps({"op": op, "pid": 7}).encode()
    status, out = s.exchange(_post_head("/api/action", len(body)), body)
    assert status == 200 and json.loads(out)["ok"] is True
    assert s.actions == [(op, 7)]
    # A large body under the ceiling is read whole (and then judged).
    big = json.dumps({"op": op, "pid": 7, "pad": "x" * 70000}).encode()
    status, _ = s.exchange(_post_head("/api/action", len(big)), big)
    assert status == 200 and len(s.actions) == 2
    status, out = s.exchange("GET /api/sessions HTTP/1.1\r\nHost: localhost\r\n"
                             "Cookie: crr_session=good\r\n")
    assert status == 200 and json.loads(out) == {"contract": 1, "sessions": []}
    status, out = s.exchange("GET / HTTP/1.1\r\nHost: localhost\r\nCookie: crr_session=good\r\n")
    assert status == 200 and b"<html" in out.lower()


def test_the_default_ceiling_is_the_configured_default(serve):
    s = serve()
    limit = cfg.DEFAULTS["request_body_max_bytes"]
    status, _ = s.exchange(_post_head("/api/action", limit + 1), wait=10)
    assert status == 413
    status, _ = s.exchange(_upload_head(cfg.DEFAULTS["upload_max_bytes"] + 1), wait=10)
    assert status == 413


# --------------------------------------------------------------------------
# crr changes PID
# --------------------------------------------------------------------------

@pytest.fixture
def state(tmp_path, monkeypatch):
    sd = tmp_path / "state"
    sd.mkdir()
    monkeypatch.setattr(state_dir, "state_dir", lambda: sd)
    return JournalStore(sd)


def _journal(store, folder, pid=4242):
    store.write(new_entry(pid=pid, cwd=str(folder), host="tmux", shell="bash",
                          boot_id="boot", now="2027-01-01T00:00:00+00:00"))


@_needs_git
def test_crr_changes_prints_what_changed(state, tmp_path, capsys, own_git_world):
    repo = _repo(tmp_path)
    _journal(state, repo)
    assert cli.main(["changes", "4242"]) == 0
    out = capsys.readouterr().out
    assert str(repo) in out and "fixture-branch" in out
    assert "a.txt" in out and "modified" in out
    assert "new.txt" in out and "untracked" in out
    assert "+two" in out


@_needs_git
def test_crr_changes_json_is_the_payload_the_dashboard_serves(tmp_path, capsys,
                                                              own_git_world, make_web):
    repo = _repo(tmp_path)
    w = make_web()                       # also points crr at a state dir of its own
    w.journal(cwd=str(repo))
    capsys.readouterr()
    assert cli.main(["changes", str(_PID), "--json"]) == 0
    printed = json.loads(capsys.readouterr().out)
    contracts.validate_changes_payload(printed)
    assert printed["state"] == "ok" and printed["files"]
    # Same function, same answer: the dashboard's provider on the same
    # journal entry.
    assert w.captured["changes_provider"](_PID) == printed


def test_crr_changes_and_the_dashboard_share_one_implementation(monkeypatch, capsys,
                                                                make_web):
    calls = []

    def fake(config, store, pid):
        calls.append(pid)
        return {"contract": 1, "pid": pid, "state": "gone", "detail": "made-up reason",
                "folder": None, "root": None, "branch": None, "head": None, "files": [],
                "files_truncated": False, "unstaged_diff": "", "unstaged_truncated": False,
                "staged_diff": "", "staged_truncated": False}

    monkeypatch.setattr(cli, "_session_changes", fake)
    w = make_web()
    capsys.readouterr()
    assert cli.main(["changes", "11"]) == 2
    assert "made-up reason" in capsys.readouterr().err
    assert w.captured["changes_provider"](12)["detail"] == "made-up reason"
    assert calls == [11, 12]


def test_crr_changes_of_a_folder_that_is_not_a_repository_says_so(state, tmp_path, capsys,
                                                                  own_git_world):
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    _journal(state, _folder(tmp_path))
    assert cli.main(["changes", "4242"]) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and "crr changes: not-a-repo:" in captured.err


def test_crr_changes_still_answers_when_the_dashboards_view_is_off(state, monkeypatch,
                                                                    capsys):
    # `session_changes` is the dashboard's switch. In a terminal you are
    # already the user whose folder it is.
    monkeypatch.setattr(cli, "_load_config", lambda: cfg.Config({"session_changes": False,
                                                                 "session_view": False}))
    assert cli.main(["changes", "999", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["state"] == "gone"


def test_crr_changes_of_an_untracked_pid_says_so(state, capsys):
    assert cli.main(["changes", "999"]) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and "crr changes: gone:" in captured.err
    assert cli.main(["changes", "999", "--json"]) == 2
    out = json.loads(capsys.readouterr().out)
    contracts.validate_changes_payload(out)
    assert out["state"] == "gone"


@pytest.mark.parametrize("pid", ["0", "-3"])
def test_crr_changes_refuses_a_pid_that_is_not_positive(state, capsys, pid):
    assert cli.main(["changes", "--", pid]) == 2
    assert "pid must be a positive integer" in capsys.readouterr().err


def test_crr_changes_takes_a_pid_and_nothing_that_names_a_folder(state, capsys):
    with pytest.raises(SystemExit):
        cli.main(["changes", "4242", "/etc"])
    with pytest.raises(SystemExit):
        cli.main(["changes", "--path", "/etc", "4242"])
    with pytest.raises(SystemExit):
        cli.main(["changes", "not-a-pid"])
