"""The notification adapter (``crr.adapters.notify_http``), against stand-in
HTTP servers on 127.0.0.1. Nothing here leaves the machine: every address is
a loopback port a test opened, or one that is refused before a socket exists.
"""

import http.server
import socket
import threading
import time

import pytest

from crr.adapters import notify_http
from crr.core import notify
from crr.core.ports import NotifyResult

TOKEN = "tk_made_up_token_0123456789"


class _Recorder(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, respond):
        self.seen = []
        self.respond = respond
        super().__init__(("127.0.0.1", 0), _Handler)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_address[1]}/made-up-topic"


class _Handler(http.server.BaseHTTPRequestHandler):
    def _any(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        self.server.seen.append((self.command, self.path, dict(self.headers.items()), body))
        self.server.respond(self)

    do_GET = do_POST = do_PUT = _any

    def log_message(self, *args):
        pass


def _ok(handler):
    handler.send_response(200)
    handler.send_header("Content-Length", "2")
    handler.end_headers()
    handler.wfile.write(b"{}")


def _status(code, **headers):
    def respond(handler):
        handler.send_response(code)
        for name, value in headers.items():
            handler.send_header(name, value)
        handler.send_header("Content-Length", "0")
        handler.end_headers()
    return respond


@pytest.fixture
def server():
    started = []

    def start(respond=_ok):
        srv = _Recorder(respond)
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02},
                         daemon=True).start()
        started.append(srv)
        return srv

    yield start
    for srv in started:
        srv.shutdown()
        srv.server_close()


def _post(url, message=None, timeout=5):
    message = message or notify.message_for(
        "permission", notify.Settings(url, TOKEN, False, "https://host.example.invalid/"))
    return notify_http.UrllibNotifier().post(url, message.body, message.headers, timeout=timeout)


def test_one_post_with_the_message_as_the_body_and_the_ntfy_headers(server):
    srv = server()
    assert _post(srv.url) == NotifyResult(True, "sent")
    ((method, path, headers, body),) = srv.seen
    assert method == "POST" and path == "/made-up-topic"
    assert body == b"A Claude session is waiting for a permission answer"
    assert headers["Title"] == notify.TITLE
    assert headers["Priority"] == "high" and headers["Tags"] == "warning"
    assert headers["Authorization"] == f"Bearer {TOKEN}"
    assert headers["Click"] == "https://host.example.invalid/"
    assert headers["Content-Type"] == "text/plain; charset=utf-8"
    assert headers["User-Agent"] == "crr"


def test_a_redirect_is_not_followed_and_the_token_goes_nowhere_else(server):
    elsewhere = server()
    for code in (301, 302, 303, 307, 308):
        first = server(_status(code, Location=elsewhere.url))
        assert _post(first.url) == NotifyResult(False, "redirect")
        assert len(first.seen) == 1
    assert elsewhere.seen == []                       # never contacted


@pytest.mark.parametrize("code", [400, 401, 403, 404, 429, 500, 503])
def test_a_refusal_by_the_server_is_reported_by_its_status_only(server, code):
    srv = server(_status(code))
    assert _post(srv.url) == NotifyResult(False, f"http-{code}")
    assert len(srv.seen) == 1                         # and not tried again


def test_nothing_listening_is_unreachable(server):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    result = _post(f"http://127.0.0.1:{port}/made-up-topic")
    assert result == NotifyResult(False, "unreachable")


def test_a_server_that_does_not_answer_is_given_up_on_at_the_time_limit(server):
    release = threading.Event()

    def hang(handler):
        release.wait(10)

    srv = server(hang)
    began = time.monotonic()
    try:
        assert _post(srv.url, timeout=0.5) == NotifyResult(False, "timeout")
        assert time.monotonic() - began < 4
    finally:
        release.set()


def test_a_server_that_answers_in_drips_cannot_outlast_the_limit(server):
    # The limit is on the whole request, not on each read.
    def drip(handler):
        handler.send_response(200)
        handler.send_header("Content-Length", "50")
        handler.end_headers()
        for _ in range(50):
            try:
                handler.wfile.write(b".")
                handler.wfile.flush()
            except OSError:
                return
            time.sleep(0.2)

    srv = server(drip)
    began = time.monotonic()
    result = _post(srv.url, timeout=0.6)
    assert time.monotonic() - began < 4
    # The status line already said 200: that is "sent" as soon as it is read.
    assert result in (NotifyResult(True, "sent"), NotifyResult(False, "timeout"))


@pytest.mark.parametrize("url", [
    "http://ntfy.example.invalid/made-up-topic",            # http to another host
    "http://192.0.2.7/made-up-topic",
    "ftp://127.0.0.1/made-up-topic",
    "file:///etc/passwd",
    "https://user:pw@ntfy.example.invalid/made-up-topic",
    "https://ntfy.example.invalid/made-up-topic?x=1",
    "",
    None,
])
def test_an_address_crr_does_not_post_to_is_refused_before_any_connection(url, monkeypatch):
    def no_network(*args, **kwargs):
        raise AssertionError("a connection was attempted")

    monkeypatch.setattr(socket, "create_connection", no_network)
    monkeypatch.setattr(socket.socket, "connect", no_network)
    message = notify.Message(b"made-up", {"Title": "made-up"})
    assert notify_http.UrllibNotifier().post(url, message.body, message.headers,
                                             timeout=2) == NotifyResult(False, "refused")


def test_a_loopback_address_never_goes_through_a_proxy(server, monkeypatch):
    dead_proxy = "http://127.0.0.1:1"
    for name in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY", "all_proxy",
                 "ALL_PROXY"):
        monkeypatch.setenv(name, dead_proxy)
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    srv = server()
    assert _post(srv.url) == NotifyResult(True, "sent")
    assert len(srv.seen) == 1


def test_a_header_that_could_not_go_on_the_wire_fails_without_raising(server):
    srv = server()
    bad = notify.Message(b"made-up", {"Title": "two\r\nlines"})
    result = notify_http.UrllibNotifier().post(srv.url, bad.body, bad.headers, timeout=2)
    assert result == NotifyResult(False, "failed") and srv.seen == []


def test_the_result_never_carries_the_address_or_the_token(server):
    srv = server(_status(403))
    result = _post(srv.url)
    assert "made-up-topic" not in result.kind and TOKEN not in result.kind
