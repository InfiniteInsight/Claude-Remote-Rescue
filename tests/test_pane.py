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
