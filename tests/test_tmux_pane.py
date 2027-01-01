"""tmux adapter — reading a pane and typing into it (the dashboard's
Terminal and Chat views).

Three layers, like the rest of the tmux adapter's tests:

- the command *shapes* are pure builders, checked with no tmux at all. The
  property that matters most is checked here: the text a user typed never
  appears in any tmux argv (it travels on stdin into a tmux buffer), so
  tmux can never read it as a key name, a flag or a command.
- ``RealTmux``'s methods against a faked ``subprocess.run``: every failure
  is an honest None / False, never an exception and never a guess.
- the real thing, gated on tmux being installed: a stand-in program in the
  pane records the exact bytes it receives.
"""

import os
import shutil
import subprocess
import sys
import textwrap
import time

import pytest

from crr.adapters import tmux
from crr.core import pane
from crr.core.ports import PaneSnapshot

_NAME = "crr-8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"


class _Result:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


# --- exact targets ---------------------------------------------------------

def test_exact_target_is_the_equals_form_with_a_trailing_colon():
    # "=" asks tmux for an exact session-name match (no prefix, no fnmatch);
    # the trailing ":" says the name is a session, so its active pane is used.
    assert tmux._exact_target(_NAME) == f"={_NAME}:"


@pytest.mark.parametrize("bad", [
    "", "crr-a:1", "crr-a.1", "crr a", "crr-a;kill-server", "=crr-a", "crr-a\n",
    "crr-a\x00", "-t", "crr-a*", "crr-a$", "crr-a%1", "crr-a@1", "{last}", "~",
    None, 42,
])
def test_exact_target_refuses_a_name_that_could_address_anything_else(bad):
    # Core only ever passes a journaled crr-<sid> name. The adapter still
    # refuses anything that tmux would parse as more than a session name.
    with pytest.raises(ValueError):
        tmux._exact_target(bad)


# --- command builders ------------------------------------------------------

def test_read_pane_cmd_is_one_invocation_with_exact_targets():
    cmd = tmux._read_pane_cmd(_NAME, 200)
    target = f"={_NAME}:"
    assert cmd == [
        "tmux", "display-message", "-p", "-t", target, "#{pane_width} #{pane_height}",
        ";", "capture-pane", "-p", "-J", "-t", target, "-S", "-200",
    ]


def test_read_pane_cmd_without_scrollback_captures_the_visible_screen_only():
    cmd = tmux._read_pane_cmd(_NAME, 0)
    assert "-S" not in cmd
    assert cmd[-2:] == ["-t", f"={_NAME}:"]


def test_load_buffer_cmd_reads_stdin_and_carries_no_text():
    assert tmux._load_buffer_cmd("crr-in-abc") == [
        "tmux", "load-buffer", "-b", "crr-in-abc", "-"]


def test_paste_buffer_cmd_single_line_is_raw_and_multi_line_is_bracketed():
    target = f"={_NAME}:"
    # -d: the buffer is deleted once pasted. -r: bytes as they are.
    assert tmux._paste_buffer_cmd(_NAME, "crr-in-abc", bracketed=False) == [
        "tmux", "paste-buffer", "-d", "-r", "-b", "crr-in-abc", "-t", target]
    # -p: bracketed paste when the program asked for it, so a newline inside
    # the text is text, not a submit.
    assert tmux._paste_buffer_cmd(_NAME, "crr-in-abc", bracketed=True) == [
        "tmux", "paste-buffer", "-d", "-p", "-b", "crr-in-abc", "-t", target]


def test_press_key_cmd_targets_exactly():
    assert tmux._press_key_cmd(_NAME, "C-c") == [
        "tmux", "send-keys", "-t", f"={_NAME}:", "C-c"]


# --- RealTmux.read_pane (faked subprocess) ---------------------------------

def test_read_pane_parses_the_size_line_and_returns_the_rest(monkeypatch):
    seen = []

    def fake_run(cmd, **kw):
        seen.append(cmd)
        return _Result(0, stdout="120 40\n> hello\n\n")

    monkeypatch.setattr(tmux.subprocess, "run", fake_run)
    snap = tmux.RealTmux(timeout_seconds=5).read_pane(_NAME, 50)
    assert snap == PaneSnapshot(text="> hello\n\n", cols=120, rows=40)
    assert seen == [tmux._read_pane_cmd(_NAME, 50)]


def test_read_pane_keeps_the_text_when_the_size_line_is_unreadable(monkeypatch):
    monkeypatch.setattr(tmux.subprocess, "run",
                        lambda *a, **k: _Result(0, stdout="\nsome text\n"))
    snap = tmux.RealTmux(timeout_seconds=5).read_pane(_NAME, 0)
    assert snap == PaneSnapshot(text="some text\n", cols=None, rows=None)


@pytest.mark.parametrize("outcome", ["nonzero", "timeout", "oserror"])
def test_read_pane_is_none_on_any_failure(monkeypatch, outcome):
    def fake_run(cmd, **kw):
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(cmd="tmux", timeout=5)
        if outcome == "oserror":
            raise OSError("tmux vanished")
        return _Result(1, stderr="can't find session: x\n")

    monkeypatch.setattr(tmux.subprocess, "run", fake_run)
    assert tmux.RealTmux(timeout_seconds=5).read_pane(_NAME, 0) is None


def test_read_pane_never_runs_tmux_for_a_bad_name(monkeypatch):
    monkeypatch.setattr(tmux.subprocess, "run",
                        lambda *a, **k: pytest.fail("tmux must not run"))
    assert tmux.RealTmux(timeout_seconds=5).read_pane("crr-a:0.1", 0) is None


# --- RealTmux.type_text (faked subprocess) ---------------------------------

def _recording_run(calls, fail_at=None):
    def fake_run(cmd, **kw):
        calls.append((cmd, kw))
        if fail_at is not None and cmd[1] == fail_at:
            return _Result(1, stderr="boom\n")
        return _Result(0)
    return fake_run


def test_type_text_sends_the_text_on_stdin_never_in_an_argv(monkeypatch):
    calls = []
    monkeypatch.setattr(tmux.subprocess, "run", _recording_run(calls))
    secret = "Enter C-c $(id); -rf 'q' \"d\""
    assert tmux.RealTmux(timeout_seconds=5).type_text(_NAME, secret, bracketed=False) is True
    (load, load_kw), (paste, _paste_kw) = calls
    assert load[:3] == ["tmux", "load-buffer", "-b"] and load[-1] == "-"
    assert load_kw["input"] == secret.encode("utf-8")
    buf = load[3]
    assert buf.startswith("crr-in-") and len(buf) > len("crr-in-") + 16
    assert paste == tmux._paste_buffer_cmd(_NAME, buf, bracketed=False)
    for cmd, _kw in calls:
        assert not any(secret in arg or "Enter" in arg or "$(id)" in arg for arg in cmd)


def test_type_text_uses_a_fresh_buffer_name_every_time(monkeypatch):
    calls = []
    monkeypatch.setattr(tmux.subprocess, "run", _recording_run(calls))
    t = tmux.RealTmux(timeout_seconds=5)
    t.type_text(_NAME, "a", bracketed=False)
    t.type_text(_NAME, "b", bracketed=False)
    names = [cmd[3] for cmd, _kw in calls if cmd[1] == "load-buffer"]
    assert len(set(names)) == 2


def test_type_text_multi_line_pastes_bracketed(monkeypatch):
    calls = []
    monkeypatch.setattr(tmux.subprocess, "run", _recording_run(calls))
    assert tmux.RealTmux(timeout_seconds=5).type_text(_NAME, "a\nb", bracketed=True) is True
    assert "-p" in calls[1][0] and "-r" not in calls[1][0]


def test_type_text_false_when_the_buffer_cannot_be_loaded(monkeypatch):
    calls = []
    monkeypatch.setattr(tmux.subprocess, "run", _recording_run(calls, fail_at="load-buffer"))
    assert tmux.RealTmux(timeout_seconds=5).type_text(_NAME, "x", bracketed=False) is False
    assert [cmd[1] for cmd, _kw in calls] == ["load-buffer"]     # nothing pasted


def test_type_text_deletes_the_buffer_when_the_paste_fails(monkeypatch):
    # The typed text must not be left behind in tmux's buffer list.
    calls = []
    monkeypatch.setattr(tmux.subprocess, "run", _recording_run(calls, fail_at="paste-buffer"))
    assert tmux.RealTmux(timeout_seconds=5).type_text(_NAME, "x", bracketed=False) is False
    assert [cmd[1] for cmd, _kw in calls] == ["load-buffer", "paste-buffer", "delete-buffer"]
    assert calls[2][0] == ["tmux", "delete-buffer", "-b", calls[0][0][3]]


@pytest.mark.parametrize("exc", [subprocess.TimeoutExpired(cmd="tmux", timeout=5),
                                 OSError("gone")])
def test_type_text_false_not_an_exception_when_tmux_cannot_run(monkeypatch, exc):
    def boom(*a, **k):
        raise exc
    monkeypatch.setattr(tmux.subprocess, "run", boom)
    assert tmux.RealTmux(timeout_seconds=5).type_text(_NAME, "x", bracketed=False) is False


def test_type_text_refuses_a_bad_name_or_unencodable_text_without_running_tmux(monkeypatch):
    monkeypatch.setattr(tmux.subprocess, "run",
                        lambda *a, **k: pytest.fail("tmux must not run"))
    t = tmux.RealTmux(timeout_seconds=5)
    assert t.type_text("crr-a;kill-server", "x", bracketed=False) is False
    assert t.type_text(_NAME, "lone \ud800 surrogate", bracketed=False) is False
    assert t.type_text(_NAME, "", bracketed=False) is False


# --- RealTmux.press_key (faked subprocess) ---------------------------------

def test_press_key_sends_each_tmux_key_name_crr_knows(monkeypatch):
    calls = []
    monkeypatch.setattr(tmux.subprocess, "run", _recording_run(calls))
    t = tmux.RealTmux(timeout_seconds=5)
    for key in pane.KEYS.values():
        assert t.press_key(_NAME, key) is True
    assert [cmd for cmd, _kw in calls] == [
        tmux._press_key_cmd(_NAME, key) for key in pane.KEYS.values()]


@pytest.mark.parametrize("key", ["C-d", "Enter Enter", "-l", "kill-server", "", "enter",
                                 "C-z", "F1", "-X", None, ["Enter"]])
def test_press_key_refuses_any_key_outside_crrs_set_without_running_tmux(monkeypatch, key):
    monkeypatch.setattr(tmux.subprocess, "run",
                        lambda *a, **k: pytest.fail("tmux must not run"))
    assert tmux.RealTmux(timeout_seconds=5).press_key(_NAME, key) is False


def test_press_key_false_on_failure(monkeypatch):
    monkeypatch.setattr(tmux.subprocess, "run",
                        lambda *a, **k: _Result(1, stderr="can't find session\n"))
    assert tmux.RealTmux(timeout_seconds=5).press_key(_NAME, "Enter") is False


# --- the real thing --------------------------------------------------------

_RECORDER = textwrap.dedent('''
    """Stand-in pane program: raw stdin, one hex line per read."""
    import os, sys, termios, tty
    out, bracket = sys.argv[1], sys.argv[2] == "bracket"
    fd = sys.stdin.fileno()
    tty.setraw(fd)
    if bracket:
        os.write(1, b"\\x1b[?2004h")     # ask for bracketed paste, as a TUI does
    os.write(1, b"READY\\r\\n")
    while True:
        data = os.read(fd, 65536)
        if not data:
            break
        with open(out, "a") as fh:
            fh.write(data.hex() + "\\n")
''')

_real_tmux = pytest.mark.skipif(
    shutil.which("tmux") is None or os.name == "nt", reason="needs tmux on a POSIX host")


class _Pane:
    """One recorder pane in an isolated tmux server."""

    def __init__(self, tmp_path, name, bracket):
        self.name = name
        self.log = tmp_path / f"{name}.hex"
        self.log.write_text("")
        script = tmp_path / "recorder.py"
        script.write_text(_RECORDER)
        mode = "bracket" if bracket else "plain"
        subprocess.run(["tmux", "new-session", "-d", "-s", name, "-x", "80", "-y", "24", "--",
                        sys.executable, str(script), str(self.log), mode],
                       check=True, capture_output=True)

    def received(self) -> bytes:
        return b"".join(bytes.fromhex(line) for line in self.log.read_text().split())

    def wait_for(self, want: bytes, seconds=5.0) -> bytes:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if self.received() == want:
                break
            time.sleep(0.02)
        return self.received()

    def reset(self):
        self.log.write_text("")


@pytest.fixture
def tmux_server(tmp_path, monkeypatch):
    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path))
    monkeypatch.delenv("TMUX", raising=False)
    panes = []

    def make(name, bracket=True):
        p = _Pane(tmp_path, name, bracket)
        panes.append(p)
        t = tmux.RealTmux(timeout_seconds=10)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            snap = t.read_pane(name, 0)
            if snap is not None and "READY" in snap.text:
                break
            time.sleep(0.02)
        return p

    try:
        yield make
    finally:
        subprocess.run(["tmux", "kill-server"], capture_output=True)


@_real_tmux
@pytest.mark.parametrize("text", [
    "Enter",
    "C-c",
    "press Enter then C-c then Up",
    "-leading dash --and -t =other:",
    "semi;colon; kill-server",
    "$(id) `id` ${HOME} ~ * ? #{pane_pid}",
    "double \" and single ' and back\\slash",
    "ünïcödé 日本語 🙂 ñ",
    "tab\there",
    "x",
])
def test_real_tmux_single_line_text_arrives_byte_for_byte(tmux_server, text):
    p = tmux_server(_NAME)
    assert tmux.RealTmux(timeout_seconds=10).type_text(_NAME, text, bracketed=False) is True
    want = text.encode("utf-8")
    assert p.wait_for(want) == want


@_real_tmux
def test_real_tmux_multi_line_text_is_one_bracketed_paste(tmux_server):
    p = tmux_server(_NAME, bracket=True)
    text = "first line\nsecond; $(id) 'q'\n-third Enter\n日本語"
    assert tmux.RealTmux(timeout_seconds=10).type_text(_NAME, text, bracketed=True) is True
    # Bracketed: the newlines arrive inside the paste markers, so the program
    # reads them as text. (tmux sends a pasted newline as CR, as terminals do.)
    want = b"\x1b[200~" + text.replace("\n", "\r").encode("utf-8") + b"\x1b[201~"
    assert p.wait_for(want) == want


@_real_tmux
def test_real_tmux_multi_line_into_a_program_without_bracketed_paste(tmux_server):
    # Measured, and the reason the docs say so: a program that never asked
    # for bracketed paste gets no markers, and each newline is a bare CR.
    p = tmux_server(_NAME, bracket=False)
    assert tmux.RealTmux(timeout_seconds=10).type_text(_NAME, "a\nb", bracketed=True) is True
    assert p.wait_for(b"a\rb") == b"a\rb"


@_real_tmux
def test_real_tmux_each_key_arrives_as_its_control_sequence(tmux_server):
    p = tmux_server(_NAME)
    t = tmux.RealTmux(timeout_seconds=10)
    want = {
        "Enter": b"\r", "Escape": b"\x1b", "Tab": b"\t", "BTab": b"\x1b[Z",
        "Up": b"\x1b[A", "Down": b"\x1b[B", "Left": b"\x1b[D", "Right": b"\x1b[C",
        "BSpace": b"\x7f", "C-c": b"\x03",
    }
    assert set(want) == set(pane.KEYS.values())
    for key, seq in want.items():
        p.reset()
        assert t.press_key(_NAME, key) is True
        assert p.wait_for(seq) == seq, key


@_real_tmux
def test_real_tmux_a_large_text_is_not_limited_by_argv_size(tmux_server):
    p = tmux_server(_NAME)
    text = ("0123456789abcdef" * 16 + "\n") * 800       # ~205 KiB, over ARG_MAX's per-arg cap
    assert tmux.RealTmux(timeout_seconds=10).type_text(_NAME, text, bracketed=True) is True
    want = b"\x1b[200~" + text.replace("\n", "\r").encode() + b"\x1b[201~"
    assert p.wait_for(want, seconds=10) == want


@_real_tmux
def test_real_tmux_targets_exactly_when_another_name_shares_the_prefix(tmux_server):
    short, long_ = "crr-8a1b2c3d", _NAME                 # the legacy sid8 name is a prefix
    ps, pl = tmux_server(short), tmux_server(long_)
    t = tmux.RealTmux(timeout_seconds=10)
    assert t.type_text(short, "to-short", bracketed=False) is True
    assert t.press_key(short, "Enter") is True
    assert ps.wait_for(b"to-short\r") == b"to-short\r"
    assert t.type_text(long_, "to-long", bracketed=False) is True
    assert pl.wait_for(b"to-long") == b"to-long"
    assert ps.received() == b"to-short\r"
    # A name that is only a PREFIX of live sessions reaches neither...
    assert t.type_text("crr-8a1b", "stray", bracketed=False) is False
    assert t.press_key("crr-8a1b", "Enter") is False
    assert t.read_pane("crr-8a1b", 0) is None
    time.sleep(0.2)
    assert ps.received() == b"to-short\r" and pl.received() == b"to-long"
    # ...and a failed paste leaves nothing in tmux's buffer list.
    listed = subprocess.run(["tmux", "list-buffers"], capture_output=True, text=True).stdout
    assert "crr-in-" not in listed


@_real_tmux
def test_real_tmux_read_pane_returns_size_and_screen_text(tmux_server):
    tmux_server(_NAME)
    snap = tmux.RealTmux(timeout_seconds=10).read_pane(_NAME, 50)
    assert snap is not None
    assert (snap.cols, snap.rows) == (80, 24)
    assert snap.text.startswith("READY")


@_real_tmux
def test_real_tmux_read_pane_is_none_for_a_session_that_is_not_there(tmux_server):
    tmux_server(_NAME)
    assert tmux.RealTmux(timeout_seconds=10).read_pane("crr-00000000", 0) is None
