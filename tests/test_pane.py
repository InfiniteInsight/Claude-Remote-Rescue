"""Pane tests (core/pane): see a tmux-held session's terminal, type into it.

Everything here runs on fakes: a real JournalStore on tmp_path, a fake tmux
that records what it was asked to do. The fake's ``read_pane`` /
``type_text`` / ``press_key`` fail the test if they are reached with a name
that was not confirmed live first, which is the property the whole module
exists to keep.
"""

import pytest

from crr.core import contracts, pane
from crr.core.journal import JournalStore, new_entry
from crr.core.ports import PaneSnapshot

_NOW = "2027-01-01T00:00:00+00:00"
_SID = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
_NAME = f"crr-{_SID}"
_PID = 4242


class FakeTmux:
    """``live=None`` is "tmux could not say"."""

    def __init__(self, live=(_NAME,), snapshot=PaneSnapshot("$ claude\n> hi\n", 80, 24),
                 type_ok=True, key_ok=True):
        self._live = None if live is None else set(live)
        self._snapshot = snapshot
        self._type_ok = type_ok
        self._key_ok = key_ok
        self.calls = []

    def _must_be_live(self, name):
        assert self._live is not None and name in self._live, \
            f"tmux was asked about {name!r} without it being confirmed live"

    def list_sessions(self):
        self.calls.append(("list_sessions",))
        return None if self._live is None else set(self._live)

    def read_pane(self, name, scrollback_lines):
        self._must_be_live(name)
        self.calls.append(("read_pane", name, scrollback_lines))
        return self._snapshot

    def type_text(self, name, text, *, bracketed):
        self._must_be_live(name)
        self.calls.append(("type_text", name, text, bracketed))
        return self._type_ok

    def press_key(self, name, key):
        self._must_be_live(name)
        self.calls.append(("press_key", name, key))
        return self._key_ok

    def touched_a_pane(self):
        return [c for c in self.calls if c[0] != "list_sessions"]


def _claude(sid=_SID):
    return {"session_id": sid, "sid_source": "injected", "started": _NOW,
            "skip_permissions": False}


def _store(tmp_path, *, tmux_session=_NAME, claude=True, pid=_PID):
    store = JournalStore(tmp_path)
    store.write(new_entry(
        pid=pid, cwd="/home/u/proj", host="tmux", shell="zsh", boot_id="boot", now=_NOW,
        tmux_session=tmux_session, claude=_claude() if claude else None,
    ))
    return store


def _read(store, tmux, pid=_PID, **kw):
    kw.setdefault("scrollback_lines", 200)
    kw.setdefault("max_chars", 20000)
    kw.setdefault("input_enabled", True)
    kw.setdefault("login_enabled", True)
    kw.setdefault("input_max_chars", 10000)
    return pane.read(store, tmux, pid, **kw)


# --- the key allowlist ------------------------------------------------------

def test_keys_are_exactly_the_ten_the_spec_allows():
    assert dict(pane.KEYS) == {
        "Enter": "Enter", "Escape": "Escape", "Tab": "Tab", "Shift-Tab": "BTab",
        "Up": "Up", "Down": "Down", "Left": "Left", "Right": "Right",
        "Backspace": "BSpace", "Ctrl-C": "C-c",
    }


def test_keys_cannot_be_extended_at_runtime():
    with pytest.raises(TypeError):
        pane.KEYS["Ctrl-D"] = "C-d"


# --- crr's own tmux names ---------------------------------------------------

@pytest.mark.parametrize("name", [_NAME, "crr-8a1b2c3d", "crr-8A1B2C3D"])
def test_own_session_name_accepts_the_names_crr_gives(name):
    assert pane.own_session_name(name) is True


@pytest.mark.parametrize("name", [
    "crr-reauth", "crr-restored", "main", "", "crr-", "crr-8a1b2c3", "crr-8a1b2c3d-",
    "crr-8a1b2c3d:0", "crr-8a1b2c3d.1", "=crr-8a1b2c3d", "crr-8a1b2c3d\n", "crr-8a1b2c3dzz",
    f"crr-{_SID}-x", f" crr-{_SID}", None, 7, ["crr-8a1b2c3d"],
])
def test_own_session_name_refuses_everything_else(name):
    # crr-reauth is the login pane and crr-restored the tab aggregate: both
    # are crr's, neither is a conversation, and neither may be typed into.
    assert pane.own_session_name(name) is False


# --- resolve: which tmux session, if any ------------------------------------

def test_resolve_ok_for_a_journaled_session_tmux_confirms_live(tmp_path):
    target = pane.resolve(_store(tmp_path), FakeTmux(), _PID)
    assert target.state == pane.OK and target.detail == ""
    assert target.tmux_session == _NAME and target.session_id == _SID


def test_resolve_gone_when_the_pid_has_no_journal_entry(tmp_path):
    tmux = FakeTmux()
    target = pane.resolve(JournalStore(tmp_path), tmux, 999)
    assert target.state == pane.GONE
    assert target.tmux_session is None and target.session_id is None
    assert "999" in target.detail
    assert tmux.calls == []          # nothing to ask tmux about


def test_resolve_unknown_when_the_journal_entry_is_unreadable(tmp_path):
    store = JournalStore(tmp_path)
    store.tabs_dir.mkdir(parents=True)
    store.path_for(_PID).write_text("{not json")
    tmux = FakeTmux()
    target = pane.resolve(store, tmux, _PID)
    assert target.state == pane.UNKNOWN and target.tmux_session is None
    assert tmux.calls == []


def test_resolve_not_in_tmux_for_an_entry_without_a_tmux_session(tmp_path):
    tmux = FakeTmux()
    target = pane.resolve(_store(tmp_path, tmux_session=None), tmux, _PID)
    assert target.state == pane.NOT_IN_TMUX
    assert target.tmux_session is None and target.session_id == _SID
    assert tmux.calls == []


@pytest.mark.parametrize("foreign", ["main", "crr-reauth", "crr-restored", "crr-8a1b2c3d:1",
                                     "crr-8a1b2c3d;kill-server", "0"])
def test_resolve_refuses_a_recorded_name_that_is_not_crrs_own(tmp_path, foreign):
    # The journal is crr's own file, but a name in it is still checked: a
    # hand-edited or damaged entry must not aim the dashboard at the user's
    # own tmux sessions (or at the login pane).
    tmux = FakeTmux(live={foreign})
    target = pane.resolve(_store(tmp_path, tmux_session=foreign), tmux, _PID)
    assert target.state == pane.NOT_IN_TMUX
    assert target.tmux_session is None
    assert tmux.calls == []


def test_resolve_unknown_not_gone_when_tmux_cannot_say(tmp_path):
    target = pane.resolve(_store(tmp_path), FakeTmux(live=None), _PID)
    assert target.state == pane.UNKNOWN
    assert target.tmux_session == _NAME


def test_resolve_gone_only_when_tmux_confirms_the_session_is_not_live(tmp_path):
    target = pane.resolve(_store(tmp_path), FakeTmux(live=()), _PID)
    assert target.state == pane.GONE and target.tmux_session == _NAME
    assert _NAME in target.detail


def test_resolve_does_not_accept_a_live_session_that_only_shares_a_prefix(tmp_path):
    store = _store(tmp_path, tmux_session="crr-8a1b2c3d")
    target = pane.resolve(store, FakeTmux(live={_NAME}), _PID)
    assert target.state == pane.GONE


# --- input policy -----------------------------------------------------------

def test_input_policy_allowed_only_with_the_switch_on_and_the_login_enabled():
    assert pane.input_policy(input_enabled=True, login_enabled=True) == (pane.INPUT_ALLOWED, "")


def test_input_policy_login_required_names_where_to_turn_it_on():
    state, detail = pane.input_policy(input_enabled=True, login_enabled=False)
    assert state == pane.INPUT_LOGIN_REQUIRED
    assert "Settings" in detail and "login" in detail.lower()


def test_input_policy_disabled_wins_and_names_the_config_key():
    for login in (True, False):
        state, detail = pane.input_policy(input_enabled=False, login_enabled=login)
        assert state == pane.INPUT_DISABLED
        assert "session_input" in detail


def test_states_match_the_contract_enums():
    assert (pane.OK, pane.NOT_IN_TMUX, pane.GONE, pane.UNKNOWN) == contracts.PANE_STATES
    assert (pane.INPUT_ALLOWED, pane.INPUT_LOGIN_REQUIRED,
            pane.INPUT_DISABLED) == contracts.PANE_INPUT_STATES


# --- read --------------------------------------------------------------------

def test_read_returns_the_pane_text_and_validates_against_the_contract(tmp_path):
    tmux = FakeTmux()
    out = _read(_store(tmp_path), tmux)
    contracts.validate_pane_payload(out)
    assert out == {
        "contract": contracts.PANE_CONTRACT_VERSION,
        "pid": _PID, "session_id": _SID, "tmux_session": _NAME,
        "state": "ok", "detail": "",
        "text": "$ claude\n> hi", "truncated": False, "cols": 80, "rows": 24,
        "input": "allowed", "input_detail": "", "input_max_chars": 10000,
        "keys": list(pane.KEYS),
        "choices": [], "choices_digest": "",      # (v2) no prompt on this screen
    }
    assert ("read_pane", _NAME, 200) in tmux.calls


def test_read_trims_trailing_spaces_and_blank_lines(tmp_path):
    snap = PaneSnapshot("line one   \n\n  indented  \n" + "      \n" * 20, 80, 24)
    out = _read(_store(tmp_path), FakeTmux(snapshot=snap))
    assert out["text"] == "line one\n\n  indented"
    assert out["truncated"] is False


def test_read_caps_the_text_keeping_the_newest_lines(tmp_path):
    lines = [f"line {i:03d}" for i in range(100)]
    snap = PaneSnapshot("\n".join(lines) + "\n", 80, 24)
    out = _read(_store(tmp_path), FakeTmux(snapshot=snap), max_chars=50)
    assert out["truncated"] is True
    assert len(out["text"]) <= 50
    kept = out["text"].split("\n")
    assert kept[-1] == "line 099"
    assert all(line in lines for line in kept)       # cut on a line boundary


def test_read_caps_one_enormous_line_without_losing_all_of_it(tmp_path):
    snap = PaneSnapshot("x" * 500, 80, 24)
    out = _read(_store(tmp_path), FakeTmux(snapshot=snap), max_chars=40)
    assert out["truncated"] is True and out["text"] == "x" * 40


@pytest.mark.parametrize("kw, state", [
    (dict(tmux_session=None), "not-in-tmux"),
    (dict(tmux_session="main"), "not-in-tmux"),
])
def test_read_of_a_session_that_is_not_in_crrs_tmux_reads_nothing(tmp_path, kw, state):
    tmux = FakeTmux(live={"main", _NAME})
    out = _read(_store(tmp_path, **kw), tmux)
    contracts.validate_pane_payload(out)
    assert out["state"] == state and out["text"] == "" and out["detail"]
    assert out["tmux_session"] is None
    assert tmux.touched_a_pane() == []


def test_read_with_tmux_unknown_is_unknown_and_reads_nothing(tmp_path):
    tmux = FakeTmux(live=None)
    out = _read(_store(tmp_path), tmux)
    contracts.validate_pane_payload(out)
    assert out["state"] == "unknown" and out["text"] == ""
    assert tmux.touched_a_pane() == []


def test_read_of_an_ended_tmux_session_is_gone_and_reads_nothing(tmp_path):
    tmux = FakeTmux(live=())
    out = _read(_store(tmp_path), tmux)
    assert out["state"] == "gone" and out["tmux_session"] == _NAME
    assert tmux.touched_a_pane() == []


def test_read_of_an_untracked_pid_is_gone_with_nulls(tmp_path):
    out = _read(JournalStore(tmp_path), FakeTmux(), pid=31337)
    contracts.validate_pane_payload(out)
    assert out["state"] == "gone" and out["pid"] == 31337
    assert out["session_id"] is None and out["tmux_session"] is None


def test_read_is_unknown_when_the_live_pane_could_not_be_captured(tmp_path):
    out = _read(_store(tmp_path), FakeTmux(snapshot=None))
    contracts.validate_pane_payload(out)
    assert out["state"] == "unknown" and out["text"] == "" and out["detail"]
    assert out["tmux_session"] == _NAME


@pytest.mark.parametrize("input_enabled, login_enabled, want", [
    (True, True, "allowed"),
    (True, False, "login-required"),
    (False, True, "disabled"),
    (False, False, "disabled"),
])
def test_read_reports_whether_typing_is_allowed(tmp_path, input_enabled, login_enabled, want):
    out = _read(_store(tmp_path), FakeTmux(), input_enabled=input_enabled,
                login_enabled=login_enabled)
    assert out["input"] == want
    assert bool(out["input_detail"]) == (want != "allowed")
    # Reading is not gated on the login: the pane text is there either way.
    assert out["state"] == "ok" and out["text"]


def test_read_of_a_shell_with_no_conversation_has_a_null_session_id(tmp_path):
    out = _read(_store(tmp_path, claude=False), FakeTmux())
    contracts.validate_pane_payload(out)
    assert out["session_id"] is None and out["state"] == "ok"


# --- check_text ---------------------------------------------------------------

@pytest.mark.parametrize("text", [
    "hello", "Enter", "C-c", "two\nlines", "tab\there", "ünï 日本語 🙂", "e\u0301",
    "zero\u200dwidth joiner", "$(id); rm -rf ~ `x` 'q' \"d\" -flag", "x" * 100,
    "\n", " ",
])
def test_check_text_accepts_ordinary_text_newlines_and_tabs(text):
    assert pane.check_text(text, 100) is None


@pytest.mark.parametrize("text", [
    "esc\x1b[201~", "\x1b", "bell\x07", "nul\x00", "cr\r", "crlf\r\n", "backspace\x08",
    "ctrl-c\x03", "ctrl-d\x04", "ctrl-z\x1a", "del\x7f", "vt\x0b", "ff\x0c",
    "c1 csi \x9b", "c1 \x80", "c1 \x9f", "lone \ud800 surrogate", "\udfff",
])
def test_check_text_refuses_control_characters(text):
    # ESC would let text close a bracketed paste early; the C0 controls are
    # keys (Ctrl-C, Ctrl-D...), and keys come from the allowlist, not text.
    problem = pane.check_text(text, 100)
    assert problem is not None and "control character" in problem
    assert text not in problem               # the refusal never echoes the text


def test_check_text_refuses_text_over_the_cap_and_names_the_limit():
    assert pane.check_text("x" * 100, 100) is None
    problem = pane.check_text("x" * 101, 100)
    assert "101" in problem and "100" in problem and "session_input_max_chars" in problem


def test_check_text_counts_characters_not_bytes():
    assert pane.check_text("🙂" * 100, 100) is None


def test_check_text_without_a_cap_checks_everything_but_the_length():
    assert pane.check_text("x" * 10**6, None) is None
    assert pane.check_text("\x1b", None) is not None


@pytest.mark.parametrize("text", ["", None, 5, ["x"], b"bytes", {"t": 1}, True])
def test_check_text_refuses_anything_but_a_non_empty_string(text):
    assert pane.check_text(text, 100) is not None


# --- send: the gates -----------------------------------------------------------

class Log(list):
    def __call__(self, line):
        self.append(line)


def _send(store, tmux, pid=_PID, log=None, sleeps=None, **kw):
    kw.setdefault("input_enabled", True)
    kw.setdefault("login_enabled", True)
    kw.setdefault("input_max_chars", 10000)
    kw.setdefault("key_delay_seconds", 0.3)
    kw.setdefault("now", _NOW)
    return pane.send(store, tmux, pid, log=log if log is not None else Log(),
                     sleep=(sleeps if sleeps is not None else []).append, **kw)


def _refused(res, tmux, log):
    assert res.ok is False and res.message
    assert tmux.touched_a_pane() == [], "a refused input reached tmux"
    assert log == [], "a refused input was logged as accepted"
    return res.message


def test_send_text_types_it_literally_into_the_journaled_session(tmp_path):
    tmux, log = FakeTmux(), Log()
    res = _send(_store(tmp_path), tmux, text="press Enter then C-c", log=log)
    assert res.ok is True
    assert tmux.touched_a_pane() == [("type_text", _NAME, "press Enter then C-c", False)]


def test_send_multi_line_text_is_pasted_bracketed(tmp_path):
    tmux = FakeTmux()
    assert _send(_store(tmp_path), tmux, text="one\ntwo").ok
    assert tmux.touched_a_pane() == [("type_text", _NAME, "one\ntwo", True)]


@pytest.mark.parametrize("name, tmux_name", list(pane.KEYS.items()))
def test_send_key_presses_the_tmux_key_the_allowlist_maps_to(tmp_path, name, tmux_name):
    tmux = FakeTmux()
    assert _send(_store(tmp_path), tmux, key=name).ok
    assert tmux.touched_a_pane() == [("press_key", _NAME, tmux_name)]


def test_send_text_and_key_types_then_pauses_then_presses(tmp_path):
    tmux, sleeps = FakeTmux(), []
    res = _send(_store(tmp_path), tmux, text="hello", key="Enter", sleeps=sleeps)
    assert res.ok
    assert tmux.touched_a_pane() == [("type_text", _NAME, "hello", False),
                                     ("press_key", _NAME, "Enter")]
    assert sleeps == [0.3]                  # the configured pause, between the two


def test_send_key_alone_or_a_zero_delay_does_not_pause(tmp_path):
    sleeps = []
    assert _send(_store(tmp_path), FakeTmux(), key="Enter", sleeps=sleeps).ok
    assert _send(_store(tmp_path), FakeTmux(), text="x", key="Enter", sleeps=sleeps,
                 key_delay_seconds=0.0).ok
    assert sleeps == []


def test_send_refused_when_the_login_is_not_enabled(tmp_path):
    tmux, log = FakeTmux(), Log()
    for kw in (dict(text="hi"), dict(key="Enter"), dict(text="hi", key="Enter")):
        message = _refused(_send(_store(tmp_path), tmux, log=log, login_enabled=False, **kw),
                           tmux, log)
        assert "login" in message.lower() and "Settings" in message
    assert tmux.calls == []                 # not even asked whether it is live


def test_send_refused_when_session_input_is_off(tmp_path):
    tmux, log = FakeTmux(), Log()
    message = _refused(_send(_store(tmp_path), tmux, log=log, input_enabled=False, text="hi"),
                       tmux, log)
    assert "session_input" in message
    assert tmux.calls == []


def test_send_refused_for_a_pid_with_no_journal_entry(tmp_path):
    tmux, log = FakeTmux(), Log()
    message = _refused(_send(JournalStore(tmp_path), tmux, pid=999, log=log, text="hi"),
                       tmux, log)
    assert "999" in message


def test_send_refused_for_an_entry_with_no_tmux_session(tmp_path):
    tmux, log = FakeTmux(), Log()
    _refused(_send(_store(tmp_path, tmux_session=None), tmux, log=log, text="hi"), tmux, log)
    _refused(_send(_store(tmp_path, tmux_session=None), tmux, log=log, key="Enter"), tmux, log)


@pytest.mark.parametrize("foreign", ["main", "crr-reauth", "crr-restored"])
def test_send_refused_for_a_recorded_name_that_is_not_crrs_own(tmp_path, foreign):
    tmux, log = FakeTmux(live={foreign, _NAME}), Log()
    _refused(_send(_store(tmp_path, tmux_session=foreign), tmux, log=log, text="hi"), tmux, log)


def test_send_refused_when_tmux_does_not_confirm_the_session_live(tmp_path):
    tmux, log = FakeTmux(live={"crr-00000000"}), Log()
    message = _refused(_send(_store(tmp_path), tmux, log=log, text="hi"), tmux, log)
    assert "ended" in message


def test_send_refused_when_tmux_state_is_unknown(tmp_path):
    tmux, log = FakeTmux(live=None), Log()
    message = _refused(_send(_store(tmp_path), tmux, log=log, text="hi", key="Enter"),
                       tmux, log)
    assert "tmux" in message


def test_send_refused_when_the_journal_entry_is_unreadable(tmp_path):
    store = JournalStore(tmp_path)
    store.tabs_dir.mkdir(parents=True)
    store.path_for(_PID).write_text("{not json")
    tmux, log = FakeTmux(), Log()
    _refused(_send(store, tmux, log=log, text="hi"), tmux, log)


@pytest.mark.parametrize("key", [
    "C-c", "BSpace", "BTab", "enter", "ENTER", "Enter ", "Ctrl-D", "C-d", "Ctrl-Z", "F1",
    "PageUp", "-l", "-X", "kill-server", "Enter Enter", "Enter;kill-server", "", 5,
    ["Enter"], {"Enter": 1}, True,
])
def test_send_refuses_a_key_outside_the_allowlist(tmp_path, key):
    # Even tmux's own names for allowlisted keys (C-c, BSpace) are refused:
    # a client's word is looked up, never passed through.
    tmux, log = FakeTmux(), Log()
    _refused(_send(_store(tmp_path), tmux, log=log, text="ok text", key=key), tmux, log)


def test_send_refuses_over_long_text_and_control_characters(tmp_path):
    tmux, log = FakeTmux(), Log()
    store = _store(tmp_path)
    _refused(_send(store, tmux, log=log, text="x" * 11, input_max_chars=10), tmux, log)
    _refused(_send(store, tmux, log=log, text="a\x1bb"), tmux, log)
    _refused(_send(store, tmux, log=log, text="a\x03"), tmux, log)
    # A good key does not rescue bad text: nothing at all is sent.
    _refused(_send(store, tmux, log=log, text="a\x03", key="Enter"), tmux, log)
    assert tmux.calls == []


def test_send_refuses_a_request_with_nothing_to_send(tmp_path):
    tmux, log = FakeTmux(), Log()
    _refused(_send(_store(tmp_path), tmux, log=log), tmux, log)


def test_send_checks_the_session_id_the_client_expects(tmp_path):
    # A pid's journal slot can come to hold a different conversation (a
    # revival re-keys entries onto live pids). The client says which
    # conversation it thinks it is typing into; a mismatch sends nothing.
    store = _store(tmp_path)
    tmux, log = FakeTmux(), Log()
    other = "11111111-2222-4333-8444-555555555555"
    message = _refused(_send(store, tmux, log=log, text="y", key="Enter", expect_sid=other),
                       tmux, log)
    assert "different conversation" in message
    _refused(_send(store, tmux, log=log, text="y", expect_sid="crr-reauth"), tmux, log)
    assert _send(store, tmux, text="y", expect_sid=_SID).ok
    assert _send(store, tmux, text="y", expect_sid=_SID.upper()).ok


def test_send_never_uses_the_expected_session_id_as_a_target(tmp_path):
    # The journal records the legacy short name; the client states the full
    # id. tmux is addressed by the journaled name, whatever the client said.
    store = _store(tmp_path, tmux_session="crr-8a1b2c3d")
    tmux = FakeTmux(live={"crr-8a1b2c3d", _NAME})
    assert _send(store, tmux, text="hi", expect_sid=_SID).ok
    assert tmux.touched_a_pane() == [("type_text", "crr-8a1b2c3d", "hi", False)]


# --- send: failures after the gates --------------------------------------------

def test_send_reports_a_text_tmux_did_not_accept_and_presses_no_key(tmp_path):
    tmux = FakeTmux(type_ok=False)
    res = _send(_store(tmp_path), tmux, text="hi", key="Enter")
    assert res.ok is False and "text" in res.message
    assert [c[0] for c in tmux.touched_a_pane()] == ["type_text"]


def test_send_reports_a_key_tmux_did_not_accept_after_the_text_went_in(tmp_path):
    tmux = FakeTmux(key_ok=False)
    res = _send(_store(tmp_path), tmux, text="hi", key="Enter")
    assert res.ok is False
    assert "typed" in res.message and "Enter" in res.message


# --- send: the log --------------------------------------------------------------

def test_send_logs_one_line_per_accepted_input_and_never_the_text(tmp_path):
    store, log = _store(tmp_path), Log()
    secret = "my-api-key-hunter2"
    _send(store, FakeTmux(), text=secret, log=log)
    _send(store, FakeTmux(), key="Ctrl-C", log=log)
    _send(store, FakeTmux(), text="a\nb", key="Enter", log=log)
    assert log == [
        f"session-input {_NOW} pid={_PID} sid=8a1b2c3d text len={len(secret)}",
        f"session-input {_NOW} pid={_PID} sid=8a1b2c3d key=Ctrl-C",
        f"session-input {_NOW} pid={_PID} sid=8a1b2c3d text len=3 key=Enter",
    ]
    assert not any(secret in line for line in log)


def test_send_logs_before_it_types_and_adds_a_line_when_tmux_fails(tmp_path):
    order = []

    class OrderedTmux(FakeTmux):
        def type_text(self, name, text, *, bracketed):
            order.append("type")
            return False

    log = Log()
    real_append = log.append
    log.append = lambda line: (order.append("log"), real_append(line))
    res = pane.send(_store(tmp_path), OrderedTmux(), _PID, text="hunter2",
                    input_enabled=True, login_enabled=True, input_max_chars=100,
                    key_delay_seconds=0.0, sleep=lambda s: None, log=log, now=_NOW)
    assert res.ok is False
    assert order == ["log", "type", "log"]
    assert log[1] == f"session-input {_NOW} pid={_PID} sid=8a1b2c3d FAILED at text"
    assert "hunter2" not in "".join(log)


def test_send_logs_a_shell_with_no_conversation_without_a_sid(tmp_path):
    log = Log()
    assert _send(_store(tmp_path, claude=False), FakeTmux(), key="Enter", log=log).ok
    assert log == [f"session-input {_NOW} pid={_PID} sid=- key=Enter"]
