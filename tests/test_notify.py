"""Phone notifications, the pure half (``crr.core.notify``): which address is
acceptable, exactly what is sent, when one is held back, and the private
store that `crr notify` writes.

Hosts, topics and tokens are made up (``example.invalid``, ``made-up-...``).
Nothing here opens a socket.
"""

import json
import os
import stat
import sys

import pytest

from crr.core import attention, contracts, notify

URL = "https://ntfy.example.invalid/made-up-topic"
TOKEN = "tk_made_up_token_0123456789"
SID = "f1c7ed00-0000-4000-8000-00000000c001"
NOW = 1_800_000_000.0


def _settings(**over):
    base = dict(url=URL, token=None, include_details=False, click_url=None)
    base.update(over)
    return notify.Settings(**base)


# --- which address ------------------------------------------------------------------

@pytest.mark.parametrize("url", [
    URL,
    "https://ntfy.example.invalid:8443/made-up-topic",
    "https://ntfy.example.invalid/prefix/made-up_topic-1",
    "http://127.0.0.1:8080/made-up-topic",
    "http://127.9.9.9/made-up-topic",
    "http://localhost:8080/made-up-topic",
    "http://[::1]:8080/made-up-topic",
])
def test_an_https_topic_url_or_a_loopback_one_is_accepted(url):
    assert notify.check_url(url) == url


@pytest.mark.parametrize("url, why", [
    ("http://ntfy.example.invalid/made-up-topic", "https"),
    ("http://192.0.2.7/made-up-topic", "https"),
    ("http://localhost.example.invalid/made-up-topic", "https"),
    ("ftp://ntfy.example.invalid/made-up-topic", "https"),
    ("file:///etc/passwd", "https"),
    ("ntfy.example.invalid/made-up-topic", "https"),
    ("https://ntfy.example.invalid", "topic"),
    ("https://ntfy.example.invalid/", "topic"),
    ("https:///made-up-topic", "host"),
    ("https://user:pw@ntfy.example.invalid/made-up-topic", "token"),
    ("https://tk_made_up@ntfy.example.invalid/made-up-topic", "token"),
    ("https://ntfy.example.invalid/made-up-topic?auth=made-up", "query"),
    ("https://ntfy.example.invalid/made-up-topic#frag", "query"),
    ("https://ntfy.example.invalid/made up topic", "characters"),
    ("https://ntfy.example.invalid/made-up-topic\r\nX-Injected: 1", "characters"),
    ("https://ntfy.example.invalid\\@evil.example.invalid/made-up-topic", "token"),
    ("https://ntfy.example.invalid\\evil.example.invalid/made-up-topic", "characters"),
    ("https://ntfy.example.invalid:notaport/made-up-topic", "port"),
    ("https://ntfy.exämple.invalid/made-up-topic", "characters"),
    ("", "https"),
    ("https://ntfy.example.invalid/" + "x" * 3000, "long"),
])
def test_every_other_address_is_refused_with_the_reason(url, why):
    with pytest.raises(notify.NotifyError) as err:
        notify.check_url(url)
    assert why in str(err.value)


@pytest.mark.parametrize("url", [None, 7, b"https://ntfy.example.invalid/t", ["x"]])
def test_an_address_that_is_not_text_is_refused(url):
    with pytest.raises(notify.NotifyError):
        notify.check_url(url)


def test_a_refusal_never_repeats_the_address():
    secret = "https://user:made-up-secret-pw@ntfy.example.invalid/made-up-secret-topic"
    with pytest.raises(notify.NotifyError) as err:
        notify.check_url(secret)
    assert "made-up-secret" not in str(err.value)


def test_only_the_host_is_ever_shown():
    assert notify.host_of(URL) == "ntfy.example.invalid"
    assert notify.host_of("https://ntfy.example.invalid:8443/made-up-topic") == "ntfy.example.invalid"
    assert notify.host_of("http://[::1]:8080/made-up-topic") == "::1"
    assert "made-up-topic" not in notify.host_of(URL)


@pytest.mark.parametrize("token", ["tk_made_up", "a", "A.b-c_d~e+f/g=", "x" * 1024])
def test_a_token_is_one_word_of_header_safe_characters(token):
    assert notify.check_token(token) == token


@pytest.mark.parametrize("token", ["", " ", "two words", "line\nbreak", "tab\there", "ü",
                                   "x" * 1025, None, 7, "quote\"d", "semi;colon"])
def test_any_other_token_is_refused_without_being_repeated(token):
    with pytest.raises(notify.NotifyError) as err:
        notify.check_token(token)
    if isinstance(token, str) and token.strip():
        assert token not in str(err.value)


@pytest.mark.parametrize("url", [
    "https://host.example.invalid/", "http://made-up-machine:7433/",
    "https://host.example.invalid:8443/#session=abc", "https://host.example.invalid/?a=b&c=d",
])
def test_a_click_url_is_a_plain_web_address(url):
    assert notify.check_click_url(url) == url


@pytest.mark.parametrize("url", [
    "javascript:alert(1)", "file:///etc/passwd", "host.example.invalid", "",
    "https://user:pw@host.example.invalid/", "https://host.example.invalid/\r\nX: 1",
    "https://host.example.invalid/ü", None, "https://host.example.invalid/" + "x" * 3000,
])
def test_any_other_click_url_is_refused(url):
    with pytest.raises(notify.NotifyError):
        notify.check_click_url(url)


# --- what is sent ----------------------------------------------------------------------

@pytest.mark.parametrize("kind", attention.KINDS)
def test_by_default_a_fixed_line_and_nothing_about_the_project(kind):
    sent = notify.message_for(kind, _settings(), folder="made-up-project",
                              message="made-up: run made-up-secret-command")
    assert sent.body == notify.LINES[kind].encode()
    assert b"made-up" not in sent.body
    assert set(sent.headers) == {"Title", "Priority", "Tags", "Content-Type", "User-Agent"}
    everything = sent.body.decode() + json.dumps(sent.headers)
    assert "made-up" not in everything and SID not in everything


def test_the_three_lines_are_crrs_own_words():
    assert notify.LINES == {
        "permission": "A Claude session is waiting for a permission answer",
        "question": "A Claude session is waiting for an answer to a question",
        "idle": "A Claude session has finished and is waiting for you",
    }
    assert set(notify.LINES) == set(attention.KINDS)


def test_details_are_added_only_when_asked_for():
    sent = notify.message_for("permission", _settings(include_details=True),
                              folder="made-up-project", message="made-up: needs Bash")
    assert sent.body.decode() == (
        "A Claude session is waiting for a permission answer\n"
        "made-up-project: made-up: needs Bash")
    only_folder = notify.message_for("idle", _settings(include_details=True),
                                     folder="made-up-project", message="")
    assert only_folder.body.decode().endswith("\nmade-up-project")
    neither = notify.message_for("idle", _settings(include_details=True), folder="", message="")
    assert neither.body == notify.LINES["idle"].encode()


def test_details_go_in_the_body_never_in_a_header():
    sent = notify.message_for("question", _settings(include_details=True),
                              folder="proj-ü-made-up", message="made-up: ¿qué?")
    assert "proj-ü-made-up: made-up: ¿qué?" in sent.body.decode("utf-8")
    for name, value in sent.headers.items():
        assert value.isascii() and "\n" not in value and "\r" not in value, name
        assert "made-up" not in value, name


def test_the_token_and_the_click_url_ride_in_their_own_headers():
    click = "https://host.example.invalid:8443/"
    sent = notify.message_for("permission", _settings(token=TOKEN, click_url=click))
    assert sent.headers["Authorization"] == f"Bearer {TOKEN}"
    assert sent.headers["Click"] == click
    bare = notify.message_for("permission", _settings())
    assert "Authorization" not in bare.headers and "Click" not in bare.headers


def test_a_permission_wait_is_marked_more_urgent_than_an_idle_one():
    assert notify.message_for("permission", _settings()).headers["Priority"] == "high"
    assert notify.message_for("question", _settings()).headers["Priority"] == "high"
    assert notify.message_for("idle", _settings()).headers["Priority"] == "default"
    for kind in attention.KINDS:
        assert notify.message_for(kind, _settings()).headers["Title"] == notify.TITLE


def test_a_kind_crr_does_not_know_sends_nothing():
    with pytest.raises(notify.NotifyError):
        notify.message_for("made-up-kind", _settings())


def test_the_test_message_says_it_is_one():
    sent = notify.test_message(_settings(token=TOKEN, include_details=True))
    assert b"test" in sent.body and sent.headers["Authorization"] == f"Bearer {TOKEN}"


# --- when one is held back -----------------------------------------------------------------

def _decide(**over):
    args = dict(settings=_settings(), degraded=False, kind_enabled=True, last_sent=None,
                now=NOW, min_interval_seconds=60)
    args.update(over)
    return notify.decide(**args)


def test_the_decision():
    assert _decide() == notify.SEND
    assert _decide(settings=None) == notify.OFF
    assert _decide(settings=None, degraded=True) == notify.UNREADABLE
    assert _decide(kind_enabled=False) == notify.KIND_OFF
    assert _decide(last_sent=NOW - 59) == notify.THROTTLED
    assert _decide(last_sent=NOW - 60) == notify.SEND                 # at the edge
    assert _decide(last_sent=NOW - 1, min_interval_seconds=0) == notify.SEND
    assert _decide(last_sent=NOW + 500) == notify.SEND                # the clock went back


def test_the_last_attempt_is_kept_per_session_and_kind(tmp_path):
    sent = notify.SentStore(tmp_path)
    other = "f1c7ed00-0000-4000-8000-00000000c002"
    assert sent.last(SID, "permission") is None
    sent.mark(SID, "permission", NOW)
    sent.mark(SID, "idle", NOW + 5)
    sent.mark(other, "permission", NOW + 9)
    assert sent.last(SID, "permission") == NOW
    assert sent.last(SID, "idle") == NOW + 5
    assert sent.last(SID, "question") is None
    assert sent.last(other, "permission") == NOW + 9
    assert json.loads((tmp_path / "notify_sent" / f"{SID}.json").read_text()) == {
        "v": contracts.NOTIFY_SENT_STORE_VERSION, "sent": {"permission": NOW, "idle": NOW + 5}}


@pytest.mark.parametrize("sid", ["../../made-up", "not-a-sid", "", None])
def test_the_sent_store_takes_only_a_session_id(tmp_path, sid):
    sent = notify.SentStore(tmp_path)
    with pytest.raises(ValueError):
        sent.mark(sid, "permission", NOW)
    assert sent.last(sid, "permission") is None
    assert list(tmp_path.iterdir()) == []


def test_a_sent_file_this_build_cannot_read_holds_nothing_back(tmp_path):
    sent = notify.SentStore(tmp_path)
    folder = tmp_path / "notify_sent"
    folder.mkdir()
    path = folder / f"{SID}.json"
    for content in ("{broken", "[]", json.dumps({"v": 99, "sent": {"permission": NOW}}),
                    json.dumps({"v": 1, "sent": {"permission": "yesterday"}}),
                    json.dumps({"v": 1, "sent": []})):
        path.write_text(content)
        assert sent.last(SID, "permission") is None
    sent.mark(SID, "permission", NOW)                  # and is simply replaced
    assert sent.last(SID, "permission") == NOW


def test_old_sent_files_are_pruned(tmp_path):
    sent = notify.SentStore(tmp_path)
    old, fresh = SID, "f1c7ed00-0000-4000-8000-00000000c002"
    sent.mark(old, "permission", NOW - 500)
    sent.mark(fresh, "permission", NOW - 10)
    sent.mark(fresh, "idle", NOW - 500)
    junk = tmp_path / "notify_sent" / "f1c7ed00-0000-4000-8000-00000000c003.json"
    junk.write_text("{broken")
    os.utime(junk, (NOW - 500, NOW - 500))
    keep = tmp_path / "notify_sent" / "notes.txt"
    keep.write_text("made-up")
    assert sent.prune(NOW, older_than_seconds=60) == 2
    assert sorted(p.name for p in (tmp_path / "notify_sent").iterdir()) == [
        f"{fresh}.json", "notes.txt"]


# --- the private store ------------------------------------------------------------------------

def test_the_store_round_trips_and_is_private(tmp_path):
    store = notify.NotifyStore(tmp_path)
    assert store.read() == (None, False)                 # nothing set: off, not broken
    settings = _settings(token=TOKEN, include_details=True,
                         click_url="https://host.example.invalid/")
    store.write(settings)
    assert store.read() == (settings, False)
    path = tmp_path / "notify.json"
    assert json.loads(path.read_text()) == {
        "v": contracts.NOTIFY_STORE_VERSION, "url": URL, "token": TOKEN,
        "include_details": True, "click_url": "https://host.example.invalid/"}
    if sys.platform != "win32":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")
def test_the_store_is_private_whatever_the_umask_and_whatever_it_replaced(tmp_path):
    path = tmp_path / "notify.json"
    path.write_text("{}")
    os.chmod(path, 0o644)
    old = os.umask(0)
    try:
        notify.NotifyStore(tmp_path).write(_settings(token=TOKEN))
    finally:
        os.umask(old)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_the_store_refuses_to_write_what_it_would_not_send_to(tmp_path):
    store = notify.NotifyStore(tmp_path)
    for bad in (_settings(url="http://ntfy.example.invalid/made-up-topic"),
                _settings(token="two words"),
                _settings(click_url="javascript:alert(1)"),
                _settings(include_details="yes")):
        with pytest.raises(notify.NotifyError):
            store.write(bad)
    assert not (tmp_path / "notify.json").exists()


@pytest.mark.parametrize("content", [
    "{broken", "[]", "null",
    json.dumps({"v": 99, "url": URL, "token": None, "include_details": False, "click_url": None}),
    json.dumps({"url": URL, "token": None, "include_details": False, "click_url": None}),
    json.dumps({"v": 1, "url": "http://ntfy.example.invalid/made-up-topic", "token": None,
                "include_details": False, "click_url": None}),
    json.dumps({"v": 1, "url": URL, "token": "two words", "include_details": False,
                "click_url": None}),
    json.dumps({"v": 1, "url": URL, "token": None, "include_details": 1, "click_url": None}),
    json.dumps({"v": 1, "url": URL, "token": None, "include_details": False,
                "click_url": None, "extra": True}),
    json.dumps({"v": True, "url": URL, "token": None, "include_details": False,
                "click_url": None}),
])
def test_a_store_this_build_cannot_read_sends_nothing_and_says_so(tmp_path, content):
    (tmp_path / "notify.json").write_text(content)
    assert notify.NotifyStore(tmp_path).read() == (None, True)


def test_clear_removes_the_file_and_says_whether_there_was_one(tmp_path):
    store = notify.NotifyStore(tmp_path)
    assert store.clear() is False
    store.write(_settings(token=TOKEN))
    assert store.clear() is True
    assert not (tmp_path / "notify.json").exists() and store.read() == (None, False)
    (tmp_path / "notify.json").write_text("{broken")       # an unreadable one goes too
    assert store.clear() is True


def test_there_is_nothing_in_core_that_opens_a_connection():
    import inspect
    source = inspect.getsource(notify)
    for word in ("urlopen", "http.client", "socket", "import urllib.request", "subprocess"):
        assert word not in source, word


@pytest.mark.parametrize("host, loopback", [
    ("localhost", True), ("127.0.0.1", True), ("127.9.9.9", True), ("::1", True),
    ("127.example.invalid", False), ("localhost.example.invalid", False),
    ("192.0.2.7", False), ("ntfy.example.invalid", False), ("", False), ("0.0.0.0", False),
])
def test_this_machine_means_localhost_or_a_loopback_address(host, loopback):
    # One rule, used for "http is acceptable" and for "never through a proxy".
    assert notify.is_loopback_host(host) is loopback
