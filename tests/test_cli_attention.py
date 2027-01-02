"""`crr hook notification`, `crr hooks` with its second entry, `crr notify`,
and what the watchdog, `crr status` and `crr doctor` do with the result.

Every test has its own HOME and state dir; none touches the real
`~/.claude`, starts a Claude Code, or opens a connection: the sender is a
fake that records what it was asked to post. The hook's stdin is written by
the test in the shape Claude Code's hooks reference documents. Folders,
messages, hosts and tokens are made up.
"""

import io
import json
import os
import stat
import sys
import time

import pytest

from test_cli import _claude_field, _write_discover_transcript, _discover_user_rec
from test_cli_hooks import (BIN, BUSY, COMMAND, OURS, THEIRS, _POSIX, _read, _settings,
                            _snapshot, _stdin, _sweep, _write, env)  # noqa: F401
from crr import cli
from crr.core import attention, claude_hooks, notify
from crr.core.journal import JournalStore, new_entry
from crr.core.ports import NotifyResult

SID = "f1c7ed00-0000-4000-8000-00000000d001"
NOTE_COMMAND = f"{BIN} hook notification --installed-by=crr-hooks/1"
NOTE = {"hooks": [{"type": "command", "command": NOTE_COMMAND, "async": True, "timeout": 30}]}
URL = "https://ntfy.example.invalid/made-up-secret-topic"
TOKEN = "tk_made_up_token_0123456789"
FOLDER = "made-up-project"
MESSAGE = "made-up: Claude needs your permission to use Bash"


def _input(kind="permission_prompt", sid=SID, message=MESSAGE, **over):
    payload = {
        "session_id": sid,
        "transcript_path": f"/fixture/.claude/projects/-fixture-{FOLDER}/{sid}.jsonl",
        "cwd": f"/fixture/{FOLDER}",
        "hook_event_name": "Notification",
        "message": message,
        "notification_type": kind,
    }
    payload.update(over)
    return json.dumps(payload)


def _sd(tmp_path):
    return tmp_path / "state"


def _records(tmp_path):
    return attention.AttentionStore(_sd(tmp_path)).read_all()


def _log(tmp_path):
    path = _sd(tmp_path) / attention.LOG_FILENAME
    return path.read_text().splitlines() if path.exists() else []


class FakeNotifier:
    def __init__(self, result=NotifyResult(True, "sent")):
        self.posts = []
        self.result = result

    def post(self, url, body, headers, *, timeout):
        self.posts.append((url, body, dict(headers), timeout))
        return self.result


@pytest.fixture
def sender(monkeypatch):
    fake = FakeNotifier()
    monkeypatch.setattr(cli.notify_http, "UrllibNotifier", lambda: fake)
    return fake


def _notify_on(tmp_path, **over):
    settings = dict(url=URL, token=None, include_details=False, click_url=None)
    settings.update(over)
    _sd(tmp_path).mkdir(exist_ok=True)
    notify.NotifyStore(_sd(tmp_path)).write(notify.Settings(**settings))


def _hook(monkeypatch, data):
    _stdin(monkeypatch, data)
    return cli.main(["hook", "notification"])


# --- crr hooks: two entries -------------------------------------------------------------

def test_install_adds_both_entries_and_prints_each_before_writing(env, capsys, monkeypatch):
    _write(env, {"model": "opus"})
    before_the_write = []
    real_write = cli.claude_settings.write

    def spy(settings, data):
        before_the_write.append(capsys.readouterr().out)
        return real_write(settings, data)

    monkeypatch.setattr(cli.claude_settings, "write", spy)
    assert cli.main(["hooks", "--install"]) == 0
    assert _read(env) == {"model": "opus",
                          "hooks": {"SessionEnd": [OURS], "Notification": [NOTE]}}
    (before,) = before_the_write                    # one write for both entries
    assert json.dumps(OURS, indent=2) in before and json.dumps(NOTE, indent=2) in before
    assert '"SessionEnd"' in before and '"Notification"' in before


def test_the_notification_entry_is_async_with_a_timeout_and_no_matcher(env):
    assert cli.main(["hooks", "--install"]) == 0
    (group,) = _read(env)["hooks"]["Notification"]
    assert "matcher" not in group
    (handler,) = group["hooks"]
    assert handler == {"type": "command", "command": NOTE_COMMAND, "async": True,
                       "timeout": claude_hooks.NOTIFICATION_TIMEOUT_SECONDS}


def test_a_machine_with_only_the_session_end_entry_gets_the_missing_one(env, capsys):
    theirs = {"matcher": "permission_prompt",
              "hooks": [{"type": "command", "command": "made-up-notifier"}]}
    _write(env, {"hooks": {"SessionEnd": [THEIRS, OURS], "Notification": [theirs]}})
    assert cli.main(["hooks", "--install"]) == 0
    assert _read(env) == {"hooks": {"SessionEnd": [THEIRS, OURS],
                                    "Notification": [theirs, NOTE]}}
    out = capsys.readouterr().out
    assert NOTE_COMMAND in out
    assert COMMAND not in out                       # that one was already right: not re-announced


def test_install_twice_writes_once(env, capsys):
    assert cli.main(["hooks", "--install"]) == 0
    first = _snapshot(env)
    capsys.readouterr()
    assert cli.main(["hooks", "--install"]) == 0
    assert _snapshot(env) == first and "already installed" in capsys.readouterr().out


def test_uninstall_removes_both_and_names_each(env, capsys):
    _write(env, BUSY)
    assert cli.main(["hooks", "--install"]) == 0
    capsys.readouterr()
    assert cli.main(["hooks", "--uninstall"]) == 0
    assert _read(env) == BUSY and json.dumps(_read(env)) == json.dumps(BUSY)
    out = capsys.readouterr().out
    assert COMMAND in out and NOTE_COMMAND in out and "removed 2 crr hook entries" in out


def test_uninstall_removes_the_one_that_is_there(env, capsys):
    _write(env, {"hooks": {"Notification": [NOTE]}, "model": "opus"})
    assert cli.main(["hooks", "--uninstall"]) == 0
    assert _read(env) == {"model": "opus"}
    assert "removed 1 crr hook entry" in capsys.readouterr().out


@pytest.mark.parametrize("action", ["--install", "--uninstall"])
def test_a_notification_list_crr_does_not_understand_refuses_the_whole_file(
        env, capsys, action):
    # Not even the SessionEnd half is written: one file, one decision.
    _settings(env).write_text('{"hooks": {"Notification": {}}}')
    before = _snapshot(env)
    assert cli.main(["hooks", action]) == 1
    err = capsys.readouterr().err
    assert '"hooks.Notification" is not a list' in err and "nothing was written" in err
    assert _snapshot(env) == before


def test_status_reports_each_entry_separately(env, capsys):
    _write(env, {"hooks": {"SessionEnd": [OURS]}})
    before = _snapshot(env)
    assert cli.main(["hooks"]) == 0
    out = capsys.readouterr().out
    assert _snapshot(env) == before
    (end_line,) = [line for line in out.splitlines() if "] SessionEnd hook" in line]
    (note_line,) = [line for line in out.splitlines() if "] Notification hook" in line]
    assert "[ok  ]" in end_line and "not installed" not in end_line
    assert "not installed" in note_line
    assert NOTE_COMMAND in out                      # what --install would add


def test_status_when_both_are_installed(env, capsys):
    assert cli.main(["hooks", "--install"]) == 0
    capsys.readouterr()
    assert cli.main(["hooks"]) == 0
    assert "not installed" not in capsys.readouterr().out


def test_crr_never_writes_a_permission_request_hook(env):
    import inspect

    assert cli.main(["hooks", "--install"]) == 0
    assert "PermissionRequest" not in _settings(env).read_text()
    assert set(_read(env)["hooks"]) == {"SessionEnd", "Notification"}
    assert "PermissionRequest" not in claude_hooks.EVENTS
    with pytest.raises(ValueError):
        claude_hooks.hook_group(BIN, "PermissionRequest")
    # ...and the command line has no such event to run.
    with pytest.raises(SystemExit):
        cli.main(["hook", "permission-request"])
    assert "permission-request" not in inspect.getsource(cli._build_parser)


def test_the_notification_doctor_line_is_tri_state(env):
    label, ok, detail = cli._notification_hook_line()
    assert label == "Notification hook"
    assert ok is True and "not installed" in detail and "crr hooks --install" in detail
    _write(env, {"hooks": {"Notification": [NOTE]}})
    _label, ok, detail = cli._notification_hook_line()
    assert ok is True and detail.startswith("installed")
    _write(env, {"disableAllHooks": True, "hooks": {"Notification": [NOTE]}})
    _label, ok, detail = cli._notification_hook_line()
    assert ok is False and "disableAllHooks" in detail
    stripped = {"hooks": [{"type": "command", "command": NOTE_COMMAND}]}   # not async
    _write(env, {"hooks": {"Notification": [stripped]}})
    _label, ok, detail = cli._notification_hook_line()
    assert ok is False and "crr hooks --install" in detail
    _settings(env).write_text("{broken")
    _label, ok, detail = cli._notification_hook_line()
    assert ok is None


def test_whether_the_hook_is_installed_is_tri_state(env):
    assert cli._attention_hook_installed() is False           # no settings file
    _write(env, {"hooks": {"SessionEnd": [OURS]}})
    assert cli._attention_hook_installed() is False
    _write(env, {"hooks": {"SessionEnd": [OURS], "Notification": [NOTE]}})
    assert cli._attention_hook_installed() is True
    _write(env, {"disableAllHooks": True, "hooks": {"Notification": [NOTE]}})
    assert cli._attention_hook_installed() is False           # there, and switched off
    _settings(env).write_text("{broken")
    assert cli._attention_hook_installed() is None
    _settings(env).write_text('{"hooks": {"Notification": 7}}')
    assert cli._attention_hook_installed() is None


# --- crr hook notification ---------------------------------------------------------------

def test_the_installed_command_line_parses(env, monkeypatch, tmp_path):
    import shlex
    argv = shlex.split(claude_hooks.hook_command(BIN, claude_hooks.NOTIFICATION))[1:]
    _stdin(monkeypatch, _input())
    assert cli.main(argv) == 0
    assert SID in _records(tmp_path)


@pytest.mark.parametrize("given, kind", [
    ("permission_prompt", "permission"), ("idle_prompt", "idle"),
    ("elicitation_dialog", "question"), ("elicitation_url_dialog", "question"),
    ("agent_needs_input", "question"),
])
def test_a_wait_is_recorded_silently(env, monkeypatch, tmp_path, capsys, given, kind):
    before = time.time()
    assert _hook(monkeypatch, _input(given)) == 0
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""    # stdout is Claude Code's to read
    (record,) = _records(tmp_path).values()
    assert (record.session_id, record.kind, record.message) == (SID, kind, MESSAGE)
    assert before <= record.at <= time.time()
    path = _sd(tmp_path) / "attention" / f"{SID}.json"
    if sys.platform != "win32":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    (line,) = _log(tmp_path)
    assert f"recorded type={given} kind={kind} sid={SID} notify=off" in line
    assert "made-up" not in line                        # no message, no folder


@pytest.mark.parametrize("given", ["elicitation_complete", "elicitation_response",
                                   "auth_success", "made_up_type", None, 7])
def test_any_other_notification_writes_nothing_and_clears_nothing(
        env, monkeypatch, tmp_path, sender, given):
    _notify_on(tmp_path)
    assert _hook(monkeypatch, _input("permission_prompt")) == 0
    sender.posts.clear()
    assert _hook(monkeypatch, _input(given)) == 0
    (record,) = _records(tmp_path).values()
    assert record.kind == "permission"                  # still the earlier wait
    assert sender.posts == []
    assert " ignored " in _log(tmp_path)[-1]


@pytest.mark.parametrize("data", [
    b"", b"garbage", b"[]", b"null", b"\xff\xfe", b"{" * 50_000,
    b'{"hook_event_name": "Notification"}',
    _input(hook_event_name="SessionEnd").encode(),
    _input(hook_event_name="PermissionRequest").encode(),
    _input(sid="../../made-up").encode(),
    _input(sid="/fixture/made-up").encode(),
    _input(sid="f1c7ed00-0000-4000-8000-00000000d001/../../x").encode(),
    _input(sid=None).encode(),
    _input(sid=["made-up"]).encode(),
    b"x" * (attention.MAX_INPUT_BYTES + 10),
])
def test_hostile_input_exits_zero_and_writes_nothing_but_the_log(
        env, monkeypatch, tmp_path, capsys, sender, data):
    _notify_on(tmp_path)
    before = set(p.name for p in _sd(tmp_path).iterdir())
    home_before = _snapshot(env)
    assert _hook(monkeypatch, data) == 0
    assert set(p.name for p in _sd(tmp_path).iterdir()) - before == {attention.LOG_FILENAME}
    assert not (_sd(tmp_path) / "attention").exists()
    assert _snapshot(env) == home_before
    assert sender.posts == []
    (line,) = _log(tmp_path)
    assert " refused (" in line
    captured = capsys.readouterr()
    assert captured.out == "" and "refused" in captured.err


def test_a_hostile_message_is_kept_as_one_plain_capped_line(env, monkeypatch, tmp_path):
    nasty = "made-up\x1b[2J\r\nsecond line\u202e " + "x" * 5000
    assert _hook(monkeypatch, _input(message=nasty)) == 0
    (record,) = _records(tmp_path).values()
    assert record.message.startswith("made-up[2J second line xxx")
    assert len(record.message) == attention.MESSAGE_MAX_CHARS and record.message.isprintable()
    assert len(_log(tmp_path)) == 1


def test_a_second_wait_replaces_the_first_for_the_same_conversation(env, monkeypatch, tmp_path):
    assert _hook(monkeypatch, _input("permission_prompt")) == 0
    assert _hook(monkeypatch, _input("idle_prompt", message="made-up: waiting")) == 0
    (record,) = _records(tmp_path).values()
    assert (record.kind, record.message) == ("idle", "made-up: waiting")
    assert [p.name for p in (_sd(tmp_path) / "attention").iterdir()] == [f"{SID}.json"]


def test_a_terminal_on_stdin_is_refused_without_waiting_for_it(env, monkeypatch, tmp_path):
    class _Tty:
        def isatty(self):
            return True

        @property
        def buffer(self):
            pytest.fail("read a terminal")

    monkeypatch.setattr(sys, "stdin", _Tty())
    assert cli.main(["hook", "notification"]) == 0
    (line,) = _log(tmp_path)
    assert "refused" in line and "terminal" in line


def test_a_closed_stdin_or_an_unusable_state_dir_still_exits_zero(env, monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "stdin", None)
    assert cli.main(["hook", "notification"]) == 0
    _sd(tmp_path).parent.mkdir(exist_ok=True)
    import shutil
    shutil.rmtree(_sd(tmp_path), ignore_errors=True)
    _sd(tmp_path).write_text("a file where the state directory goes")
    assert _hook(monkeypatch, _input()) == 0


def test_an_internal_error_still_exits_zero(env, monkeypatch, capsys):
    def boom(*a, **k):
        raise RuntimeError("a made-up bug")

    monkeypatch.setattr(cli.attention, "handle", boom)
    assert _hook(monkeypatch, _input()) == 0
    captured = capsys.readouterr()
    assert captured.out == "" and "a made-up bug" in captured.err


def test_the_log_cap_is_the_configured_one(env, monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "_load_config", lambda: cli.cfg.Config(
        overrides={"attention_log_max_bytes": 0}))
    assert _hook(monkeypatch, _input()) == 0
    assert _log(tmp_path) == [] and SID in _records(tmp_path)


def test_the_hook_never_touches_the_claude_settings(env, monkeypatch, tmp_path):
    _write(env, BUSY)
    before = _snapshot(env)
    monkeypatch.setattr(cli.claude_settings, "write",
                        lambda *a, **k: pytest.fail("wrote the user's settings"))
    assert _hook(monkeypatch, _input()) == 0
    cli._check(*cli._notification_hook_line())
    assert cli._attention_hook_installed() is False
    assert _snapshot(env) == before


# --- the hook and the phone ---------------------------------------------------------------

def test_with_notifications_off_nothing_is_sent(env, monkeypatch, tmp_path, sender):
    assert _hook(monkeypatch, _input()) == 0
    assert sender.posts == [] and "notify=off" in _log(tmp_path)[-1]


def test_a_wait_is_sent_as_the_fixed_line_with_nothing_about_the_project(
        env, monkeypatch, tmp_path, sender):
    _notify_on(tmp_path, token=TOKEN, click_url="https://host.example.invalid/")
    assert _hook(monkeypatch, _input()) == 0
    ((url, body, headers, timeout),) = sender.posts
    assert url == URL
    assert body == b"A Claude session is waiting for a permission answer"
    assert headers["Authorization"] == f"Bearer {TOKEN}"
    assert headers["Click"] == "https://host.example.invalid/"
    assert timeout == cli.cfg.DEFAULTS["notify_timeout_seconds"]
    everything = body.decode() + json.dumps({k: v for k, v in headers.items()
                                             if k != "Authorization"})
    assert FOLDER not in everything and "Bash" not in everything and SID not in everything
    assert "notify=sent" in _log(tmp_path)[-1]


def test_details_are_sent_only_when_the_owner_asked_for_them(env, monkeypatch, tmp_path, sender):
    _notify_on(tmp_path, include_details=True)
    assert _hook(monkeypatch, _input()) == 0
    ((_url, body, headers, _timeout),) = sender.posts
    assert body.decode() == (
        f"A Claude session is waiting for a permission answer\n{FOLDER}: {MESSAGE}")
    assert FOLDER not in json.dumps(headers)            # the folder is only its base name
    assert "/fixture" not in body.decode()


def test_the_same_wait_is_not_sent_again_inside_the_interval(env, monkeypatch, tmp_path, sender):
    _notify_on(tmp_path)
    other = "f1c7ed00-0000-4000-8000-00000000d002"
    assert _hook(monkeypatch, _input()) == 0
    assert _hook(monkeypatch, _input()) == 0                       # same session, same kind
    assert len(sender.posts) == 1 and "notify=throttled" in _log(tmp_path)[-1]
    assert _hook(monkeypatch, _input("idle_prompt")) == 0          # another kind
    assert _hook(monkeypatch, _input(sid=other)) == 0              # another session
    assert len(sender.posts) == 3
    assert len(_records(tmp_path)) == 2                            # throttled or not, recorded


def test_the_interval_is_the_configured_one(env, monkeypatch, tmp_path, sender):
    monkeypatch.setattr(cli, "_load_config", lambda: cli.cfg.Config(
        overrides={"notify_min_interval_seconds": 0}))
    _notify_on(tmp_path)
    assert _hook(monkeypatch, _input()) == 0
    assert _hook(monkeypatch, _input()) == 0
    assert len(sender.posts) == 2


@pytest.mark.parametrize("key, given", [("notify_permission", "permission_prompt"),
                                        ("notify_question", "elicitation_dialog"),
                                        ("notify_idle", "idle_prompt")])
def test_a_kind_that_is_switched_off_is_recorded_and_not_sent(
        env, monkeypatch, tmp_path, sender, key, given):
    monkeypatch.setattr(cli, "_load_config", lambda: cli.cfg.Config(overrides={key: False}))
    _notify_on(tmp_path)
    assert _hook(monkeypatch, _input(given)) == 0
    assert sender.posts == [] and len(_records(tmp_path)) == 1
    assert "notify=kind-off" in _log(tmp_path)[-1]
    for other in {"permission_prompt", "elicitation_dialog", "idle_prompt"} - {given}:
        assert _hook(monkeypatch, _input(other)) == 0
    assert len(sender.posts) == 2


def test_a_failed_send_is_logged_by_kind_and_not_tried_again(env, monkeypatch, tmp_path, sender):
    _notify_on(tmp_path, token=TOKEN)
    sender.result = NotifyResult(False, "http-403")
    assert _hook(monkeypatch, _input()) == 0
    assert _hook(monkeypatch, _input()) == 0            # inside the interval: held back
    assert len(sender.posts) == 1
    lines = _log(tmp_path)
    assert "notify=http-403" in lines[0] and "notify=throttled" in lines[1]
    assert len(_records(tmp_path)) == 1                 # the card still shows the wait


def test_a_sender_that_raises_still_exits_zero_with_the_record_kept(
        env, monkeypatch, tmp_path, capsys):
    class Broken:
        def post(self, *a, **k):
            raise RuntimeError("made-up failure naming " + URL)

    monkeypatch.setattr(cli.notify_http, "UrllibNotifier", Broken)
    _notify_on(tmp_path, token=TOKEN)
    assert _hook(monkeypatch, _input()) == 0
    assert len(_records(tmp_path)) == 1
    assert "notify=error" in _log(tmp_path)[-1]
    captured = capsys.readouterr()
    assert "made-up-secret-topic" not in captured.err + captured.out


def test_an_unreadable_notify_file_sends_nothing_and_says_so(env, monkeypatch, tmp_path, sender):
    _sd(tmp_path).mkdir()
    (_sd(tmp_path) / "notify.json").write_text("{broken")
    assert _hook(monkeypatch, _input()) == 0
    assert sender.posts == [] and "notify=unreadable" in _log(tmp_path)[-1]


def test_neither_the_address_nor_the_token_reaches_a_log_or_the_terminal(
        env, monkeypatch, tmp_path, sender, capsys):
    _notify_on(tmp_path, token=TOKEN, include_details=True)
    for result in (NotifyResult(True, "sent"), NotifyResult(False, "timeout")):
        sender.result = result
        for kind in ("permission_prompt", "idle_prompt", "made_up_type"):
            assert _hook(monkeypatch, _input(kind)) == 0
        assert _hook(monkeypatch, b"garbage") == 0
    captured = capsys.readouterr()
    written = captured.out + captured.err
    for path in _sd(tmp_path).rglob("*"):
        if path.is_file() and path.name != "notify.json":
            written += path.read_text()
    assert "made-up-secret-topic" not in written and TOKEN not in written
    assert "ntfy.example.invalid" not in written


# --- crr notify -----------------------------------------------------------------------------

def _token_stdin(monkeypatch, text):
    monkeypatch.setattr(sys, "stdin", type("S", (io.StringIO,), {"isatty": lambda s: False})(text))


def test_notify_set_stores_the_address_privately_and_shows_only_the_host(
        env, tmp_path, capsys, monkeypatch):
    _token_stdin(monkeypatch, TOKEN + "\n")
    assert cli.main(["notify", "set", URL, "--token-stdin", "--include-details",
                     "--click-url", "https://host.example.invalid:8443/"]) == 0
    settings, degraded = notify.NotifyStore(_sd(tmp_path)).read()
    assert degraded is False
    assert settings == notify.Settings(URL, TOKEN, True, "https://host.example.invalid:8443/")
    if sys.platform != "win32":
        assert stat.S_IMODE((_sd(tmp_path) / "notify.json").stat().st_mode) == 0o600
    captured = capsys.readouterr()
    shown = captured.out + captured.err
    assert "ntfy.example.invalid" in shown
    assert "made-up-secret-topic" not in shown and TOKEN not in shown
    assert "crr hooks --install" in shown               # the hook is what sends


def test_notify_set_without_a_token_clears_an_earlier_one(env, tmp_path, monkeypatch):
    _notify_on(tmp_path, token=TOKEN, include_details=True)
    assert cli.main(["notify", "set", URL]) == 0
    assert notify.NotifyStore(_sd(tmp_path)).read() == (
        notify.Settings(URL, None, False, None), False)


@pytest.mark.parametrize("argv, why", [
    (["http://ntfy.example.invalid/made-up-secret-topic"], "https"),
    (["https://user:pw@ntfy.example.invalid/made-up-secret-topic"], "user name"),
    (["https://ntfy.example.invalid/"], "topic"),
    ([URL, "--click-url", "javascript:alert(1)"], "click URL"),
])
def test_notify_set_refuses_an_address_it_would_not_send_to(env, tmp_path, capsys, argv, why):
    assert cli.main(["notify", "set", *argv]) == 2
    err = capsys.readouterr().err
    assert why in err and "made-up-secret-topic" not in err
    assert not (_sd(tmp_path) / "notify.json").exists()


@pytest.mark.parametrize("text", ["", "\n", "two words\n", "a\nb\n"])
def test_notify_set_refuses_a_token_that_is_not_one(env, tmp_path, capsys, monkeypatch, text):
    _token_stdin(monkeypatch, text)
    assert cli.main(["notify", "set", URL, "--token-stdin"]) == 2
    assert "token" in capsys.readouterr().err
    assert not (_sd(tmp_path) / "notify.json").exists()


def test_the_token_cannot_be_given_on_the_command_line():
    with pytest.raises(SystemExit):
        cli.main(["notify", "set", URL, "--token", TOKEN])


def test_notify_status_shows_the_host_and_never_the_topic_or_the_token(env, tmp_path, capsys):
    assert cli.main(["notify", "status"]) == 0
    assert "off" in capsys.readouterr().out
    _notify_on(tmp_path, token=TOKEN, click_url="https://host.example.invalid/made-up-page")
    assert cli.main(["notify", "status"]) == 0
    out = capsys.readouterr().out
    assert "ntfy.example.invalid" in out and "token: set" in out
    assert "made-up-secret-topic" not in out and TOKEN not in out
    assert "made-up-page" not in out
    assert "Notification hook" in out and "not installed" in out
    (_sd(tmp_path) / "notify.json").write_text("{broken")
    assert cli.main(["notify", "status"]) == 0
    assert "cannot be read" in capsys.readouterr().out


def test_notify_status_names_a_kind_that_is_switched_off(env, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(cli, "_load_config", lambda: cli.cfg.Config(
        overrides={"notify_idle": False}))
    _notify_on(tmp_path)
    assert cli.main(["notify", "status"]) == 0
    out = capsys.readouterr().out
    assert "permission, question" in out and "notify_idle" in out


def test_notify_test_sends_one_message_that_says_it_is_a_test(env, tmp_path, capsys, sender):
    _notify_on(tmp_path, token=TOKEN)
    assert cli.main(["notify", "test"]) == 0
    ((url, body, headers, _timeout),) = sender.posts
    assert url == URL and b"test" in body
    assert headers["Authorization"] == f"Bearer {TOKEN}"
    out = capsys.readouterr().out
    assert "sent" in out and "ntfy.example.invalid" in out
    assert "made-up-secret-topic" not in out and TOKEN not in out


def test_notify_test_reports_a_failure_by_kind(env, tmp_path, capsys, sender):
    _notify_on(tmp_path, token=TOKEN)
    sender.result = NotifyResult(False, "redirect")
    assert cli.main(["notify", "test"]) == 1
    captured = capsys.readouterr()
    assert "redirect" in captured.err and len(sender.posts) == 1
    assert "made-up-secret-topic" not in captured.err + captured.out
    assert TOKEN not in captured.err + captured.out


def test_notify_test_with_nothing_set_sends_nothing(env, tmp_path, capsys, sender):
    assert cli.main(["notify", "test"]) == 1
    assert sender.posts == [] and "crr notify set" in capsys.readouterr().err


def test_notify_off_removes_the_file(env, tmp_path, capsys, monkeypatch, sender):
    _notify_on(tmp_path, token=TOKEN)
    assert cli.main(["notify", "off"]) == 0
    assert not (_sd(tmp_path) / "notify.json").exists()
    assert cli.main(["notify", "off"]) == 0             # and is fine when already off
    assert _hook(monkeypatch, _input()) == 0
    assert sender.posts == []


def test_notify_with_no_action_is_a_usage_error(env, capsys):
    assert cli.main(["notify"]) == 2


def test_the_notify_doctor_line(env, tmp_path):
    label, ok, detail = cli._notify_line()
    assert label == "phone notifications" and ok is True and detail.startswith("off")
    _notify_on(tmp_path, token=TOKEN)
    _label, ok, detail = cli._notify_line()
    assert ok is False and "crr hooks --install" in detail      # on, and nothing would send
    assert "made-up-secret-topic" not in detail and TOKEN not in detail
    _write(env, {"hooks": {"Notification": [NOTE]}})
    _label, ok, detail = cli._notify_line()
    assert ok is True and "ntfy.example.invalid" in detail
    assert "made-up-secret-topic" not in detail and TOKEN not in detail
    (_sd(tmp_path) / "notify.json").write_text("{broken")
    _label, ok, detail = cli._notify_line()
    assert ok is None


def test_doctor_prints_both_lines(env, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_notification_hook_line",
                        lambda: ("Notification hook", None, "a sentinel detail"))
    monkeypatch.setattr(cli, "_notify_line",
                        lambda: ("phone notifications", True, "another sentinel"))
    cli.main(["doctor"])
    out = capsys.readouterr().out
    assert "[unkn] Notification hook — a sentinel detail" in out
    assert "[ok  ] phone notifications — another sentinel" in out


def test_there_is_no_config_key_or_endpoint_for_where_notifications_go():
    import inspect
    from crr.core import web

    # The notify_* config keys are timings and on/off switches, nothing else.
    assert sorted(key for key in cli.cfg.DEFAULTS if key.startswith("notify")) == [
        "notify_idle", "notify_min_interval_seconds", "notify_permission",
        "notify_question", "notify_timeout_seconds"]
    for key in cli.cfg.DEFAULTS:
        assert not (key.startswith("notify") and isinstance(cli.cfg.DEFAULTS[key], str)), key
    # ...and the web layer has never heard of the store.
    source = inspect.getsource(web)
    assert "notify" not in source.lower()


# --- crr status ------------------------------------------------------------------------------

def _parked(tmp_path, monkeypatch, sid=SID, pid=4242):
    """A session restored into tmux: its card reads `parked`."""
    JournalStore(_sd(tmp_path)).write(new_entry(
        pid=pid, cwd=f"/fixture/{FOLDER}", host="tmux", shell="zsh",
        boot_id="an-old-boot-that-cannot-match", now="2026-07-25T12:00:00+00:00",
        tmux_session=f"crr-{sid}", claude=_claude_field(sid)))
    monkeypatch.setattr(cli, "_live_tmux_sessions", lambda config: {f"crr-{sid}"})
    monkeypatch.setattr(cli, "_attached_tmux_sessions", lambda config: set())


@_POSIX
def test_status_json_carries_the_wait_and_whether_the_hook_is_installed(
        env, tmp_path, monkeypatch, capsys):
    _parked(tmp_path, monkeypatch)
    assert _hook(monkeypatch, _input()) == 0
    capsys.readouterr()
    assert cli.main(["status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    cli.contracts.validate_sessions_payload(payload)
    (card,) = payload["sessions"]
    assert card["state"] == "parked"
    assert card["attention"]["kind"] == "permission"
    assert card["attention"]["message"] == MESSAGE
    assert payload["attention_hook_installed"] is False

    assert cli.main(["hooks", "--install"]) == 0
    capsys.readouterr()
    assert cli.main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["attention_hook_installed"] is True


@_POSIX
def test_status_marks_a_waiting_session(env, tmp_path, monkeypatch, capsys):
    _parked(tmp_path, monkeypatch)
    assert cli.main(["status"]) == 0
    assert "needs you" not in capsys.readouterr().out
    assert _hook(monkeypatch, _input("idle_prompt")) == 0
    assert cli.main(["status"]) == 0
    assert "[needs you: idle]" in capsys.readouterr().out


@_POSIX
def test_a_transcript_written_since_clears_the_wait(env, tmp_path, monkeypatch, capsys):
    _parked(tmp_path, monkeypatch)
    assert _hook(monkeypatch, _input()) == 0
    transcript = _write_discover_transcript(env, f"/fixture/{FOLDER}", SID, [
        _discover_user_rec("made-up answer", cwd=f"/fixture/{FOLDER}")])
    os.utime(transcript, (time.time() - 60, time.time() - 60))     # written before it
    assert cli.main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["sessions"][0]["attention"] is not None
    os.utime(transcript, (time.time() + 60, time.time() + 60))     # written after it
    assert cli.main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["sessions"][0]["attention"] is None


def test_the_status_line_tag():
    card = {"duplicate_group": None, "sid_source": "injected", "model": "", "state": "live",
            "pid": 7, "sid8": "f1c7ed00", "cwd": "/fixture/p", "revive_strikes": 0,
            "attention": {"kind": "permission", "message": "made-up",
                          "since": "2027-01-01T00:00:00+00:00"}}
    assert "[needs you: permission]" in cli._status_line(card)
    assert "needs you" not in cli._status_line(dict(card, attention=None))
    del card["attention"]
    assert "needs you" not in cli._status_line(card)


# --- the sweep ---------------------------------------------------------------------------------

def _stored(tmp_path, sid, at, kind="permission"):
    attention.AttentionStore(_sd(tmp_path)).record(sid, kind, "made-up", at)


@_POSIX
def test_the_watchdog_removes_records_that_stopped_counting(env, tmp_path, monkeypatch):
    fake_tmux = _sweep(tmp_path, monkeypatch)
    now = time.time()
    waiting, answered, old, untracked, ended = (
        f"f1c7ed00-0000-4000-8000-00000000e00{n}" for n in range(1, 6))
    store = JournalStore(_sd(tmp_path))
    for pid, sid in ((5001, waiting), (5002, answered), (5003, old)):
        store.write(new_entry(
            pid=pid, cwd="/fixture/p", host="tmux", shell="zsh",
            boot_id="an-old-boot-that-cannot-match", now="2026-07-25T12:00:00+00:00",
            tmux_session=f"crr-{sid}", claude=_claude_field(sid)))
        fake_tmux._live.add(f"crr-{sid}")
    for sid, at in ((waiting, now - 30), (answered, now - 30), (old, now - 25 * 3600),
                    (untracked, now - 30)):
        _stored(tmp_path, sid, at)
        transcript = _write_discover_transcript(env, "/fixture/p", sid, [
            _discover_user_rec("made-up", cwd="/fixture/p")])
        when = now if sid == answered else now - 3600
        os.utime(transcript, (when, when))
    folder = _sd(tmp_path) / "attention"
    junk = folder / f"{ended}.json"
    junk.write_text("{broken")
    os.utime(junk, (now - 25 * 3600, now - 25 * 3600))
    (folder / "notes.txt").write_text("made-up: not crr's")
    sent = notify.SentStore(_sd(tmp_path))
    sent.mark(waiting, "permission", now - 5)
    sent.mark(old, "permission", now - 3600)

    assert cli.main(["revive"]) == 0
    assert sorted(p.name for p in folder.iterdir()) == sorted(
        [f"{waiting}.json", f"{untracked}.json", "notes.txt"])
    # An untracked conversation cannot be confirmed stopped: it is kept until
    # its transcript moves on or it ages out.
    assert [p.name for p in (_sd(tmp_path) / "notify_sent").iterdir()] == [f"{waiting}.json"]


@_POSIX
def test_the_watchdog_removes_the_record_of_a_session_that_is_not_running(
        env, tmp_path, monkeypatch):
    _sweep(tmp_path, monkeypatch)
    monkeypatch.setattr(cli, "_resolve_auth",
                        lambda config: type("A", (), {"state": "expired"})())   # no revival
    sid = "f1c7ed00-0000-4000-8000-00000000e009"
    JournalStore(_sd(tmp_path)).write(new_entry(
        pid=5009, cwd="/fixture/p", host="tab", shell="zsh",
        boot_id="an-old-boot-that-cannot-match", now="2026-07-25T12:00:00+00:00",
        claude=_claude_field(sid)))
    _stored(tmp_path, sid, time.time() - 30)
    assert cli.main(["revive"]) == 0
    assert _records(tmp_path) == {}


@_POSIX
def test_when_tmux_cannot_say_the_watchdog_keeps_the_record(env, tmp_path, monkeypatch):
    fake_tmux = _sweep(tmp_path, monkeypatch)
    fake_tmux.list_sessions = lambda: None
    sid = "f1c7ed00-0000-4000-8000-00000000e00a"
    JournalStore(_sd(tmp_path)).write(new_entry(
        pid=5010, cwd="/fixture/p", host="tmux", shell="zsh",
        boot_id="an-old-boot-that-cannot-match", now="2026-07-25T12:00:00+00:00",
        tmux_session=f"crr-{sid}", claude=_claude_field(sid)))
    _stored(tmp_path, sid, time.time() - 30)
    assert cli.main(["revive"]) == 0
    assert list(_records(tmp_path)) == [sid]


@_POSIX
def test_a_sweep_that_fails_does_not_fail_the_watchdog(env, tmp_path, monkeypatch, capsys):
    _sweep(tmp_path, monkeypatch)

    def boom(*a, **k):
        raise RuntimeError("a made-up sweep bug")

    monkeypatch.setattr(cli.attention.AttentionStore, "sweep", boom)
    _stored(tmp_path, SID, time.time() - 30)      # a record, so the sweep runs
    assert cli.main(["revive"]) == 0
    assert "a made-up sweep bug" in capsys.readouterr().err


@_POSIX
def test_a_watchdog_pass_with_no_records_does_not_sweep(env, tmp_path, monkeypatch):
    # The sweep asks tmux and scans the journal; with nothing to judge it is
    # skipped. (tests/test_saved_starts_cli.py pins that such a pass asks
    # tmux nothing at all.)
    _sweep(tmp_path, monkeypatch)
    swept = []
    monkeypatch.setattr(cli, "_sweep_attention", lambda *a, **k: swept.append(1) or 0)
    assert cli.main(["revive"]) == 0
    assert swept == []
    _stored(tmp_path, SID, time.time() - 30)
    assert cli.main(["revive"]) == 0
    assert swept == [1]


def test_gc_sweeps_too(env, tmp_path, capsys):
    now = time.time()
    _stored(tmp_path, SID, now - 25 * 3600)
    _stored(tmp_path, "f1c7ed00-0000-4000-8000-00000000e00b", now - 30)
    assert cli.main(["gc"]) == 0
    assert list(_records(tmp_path)) == ["f1c7ed00-0000-4000-8000-00000000e00b"]
    assert "1 \"needs you\" record" in capsys.readouterr().out
