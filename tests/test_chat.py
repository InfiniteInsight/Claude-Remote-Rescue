"""Chat view tests: transcript records -> messages (core/transcript), and
the ``/api/chat`` page (core/chat) over a fake transcript source.

Synthetic records only, in the shapes Claude Code writes; no real
conversation content.
"""

import pytest

from crr.core import chat, contracts, pane, transcript
from crr.core.journal import JournalStore, new_entry
from crr.core.ports import ChatMark, ChatRead

_NOW = "2027-01-01T00:00:00+00:00"
_TS = "2027-01-01T10:00:00.000Z"
_SID = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
_NAME = f"crr-{_SID}"
_PID = 4242


def _user(content, **extra):
    rec = {"type": "user", "timestamp": _TS, "message": {"role": "user", "content": content}}
    rec.update(extra)
    return rec


def _assistant(content, model="claude-opus-4-8", **extra):
    rec = {"type": "assistant", "timestamp": _TS,
           "message": {"role": "assistant", "content": content, "model": model}}
    rec.update(extra)
    return rec


def _msgs(record, message_cap=8000, tool_cap=160):
    return transcript.chat_messages(record, message_cap=message_cap, tool_cap=tool_cap)


# --- transcript.chat_messages ---------------------------------------------------

def test_a_real_prompt_is_a_user_message_with_its_timestamp():
    assert _msgs(_user("fix the flaky test")) == [
        {"role": "user", "text": "fix the flaky test", "timestamp": _TS, "tool": "",
         "truncated": False}]


def test_a_prompt_keeps_its_line_breaks():
    assert _msgs(_user("line one\n\nline three"))[0]["text"] == "line one\n\nline three"


def test_a_record_without_a_timestamp_has_an_empty_one():
    rec = _user("hi")
    del rec["timestamp"]
    assert _msgs(rec)[0]["timestamp"] == ""


@pytest.mark.parametrize("noise", [
    "<command-name>/export</command-name><command-message>export</command-message>",
    "<local-command-stdout>done</local-command-stdout>",
    "<task-notification>a background task finished</task-notification>",
    "<system-reminder>injected</system-reminder>",
    "<user-prompt-submit-hook>hook output</user-prompt-submit-hook>",
    "Caveat: The messages below were generated while running local commands.",
    "This session is being continued from a previous conversation that ran out of context.",
    "[Request interrupted by user]",
])
def test_the_last_prompt_skip_list_applies_to_the_chat_too(noise):
    # One skip-list (transcript.extract_prompt), not a second parser.
    assert _msgs(_user(noise)) == []


def test_tool_results_and_meta_lines_are_not_messages():
    assert _msgs(_user([{"type": "tool_result", "content": "4000 lines of output"}],
                       toolUseResult={"ok": True})) == []
    assert _msgs(_user("<command-name>/foo", isMeta=True)) == []


def test_an_injected_reminder_is_stripped_from_a_real_prompt():
    rec = _user("do the thing\n<system-reminder>injected note</system-reminder>")
    assert _msgs(rec)[0]["text"] == "do the thing"


def test_assistant_text_is_an_assistant_message():
    assert _msgs(_assistant([{"type": "text", "text": "Done. The fix is in ops.py."}])) == [
        {"role": "assistant", "text": "Done. The fix is in ops.py.", "timestamp": _TS,
         "tool": "", "truncated": False}]
    assert _msgs(_assistant("plain string content"))[0]["text"] == "plain string content"


def test_thinking_and_empty_text_blocks_are_not_messages():
    assert _msgs(_assistant([{"type": "thinking", "thinking": "hmm"}])) == []
    assert _msgs(_assistant([{"type": "text", "text": "  \n "}])) == []


def test_synthetic_assistant_records_are_skipped():
    # The API-error and interrupt turns Claude Code writes, as for recall.
    assert _msgs(_assistant("interrupted", model="<synthetic>")) == []


def test_a_tool_call_is_a_compact_marker_not_its_input():
    rec = _assistant([{"type": "tool_use", "name": "Bash", "id": "t1",
                       "input": {"command": "pytest -q\n  tests/", "description": "Run tests"}}])
    assert _msgs(rec) == [
        {"role": "tool", "text": "Run tests", "timestamp": _TS, "tool": "Bash",
         "truncated": False}]


@pytest.mark.parametrize("tool_input, want", [
    ({"command": "git   status\n--short"}, "git status --short"),     # one line
    ({"file_path": "/home/u/p/a.py", "old_string": "x" * 5000}, "/home/u/p/a.py"),
    ({"pattern": "TODO", "path": "/src"}, "TODO"),
    ({"path": "/src"}, "/src"),
    ({"url": "https://example.com/x"}, "https://example.com/x"),
    ({"old_string": "secret body", "content": "a whole file"}, ""),    # nothing nameable
    ({}, ""),
    ("not a mapping", ""),
    (None, ""),
    ({"command": 5}, ""),
])
def test_tool_marker_summary_is_one_short_line_or_nothing(tool_input, want):
    rec = _assistant([{"type": "tool_use", "name": "Edit", "input": tool_input}])
    (msg,) = _msgs(rec)
    assert msg["role"] == "tool" and msg["tool"] == "Edit" and msg["text"] == want


def test_tool_marker_summary_is_capped_and_says_so():
    rec = _assistant([{"type": "tool_use", "name": "Bash", "input": {"command": "x" * 500}}])
    (msg,) = _msgs(rec, tool_cap=40)
    assert msg["text"] == "x" * 40 and msg["truncated"] is True


def test_a_tool_call_with_no_usable_name_still_shows_as_a_tool():
    (msg,) = _msgs(_assistant([{"type": "tool_use", "name": None, "input": {}}]))
    assert msg["role"] == "tool" and msg["tool"] == "tool"


def test_text_and_tool_blocks_in_one_record_keep_their_order():
    rec = _assistant([
        {"type": "text", "text": "Let me look."},
        {"type": "tool_use", "name": "Read", "input": {"file_path": "/a"}},
        {"type": "thinking", "thinking": "..."},
        {"type": "text", "text": "Found it."},
    ])
    assert [(m["role"], m["text"]) for m in _msgs(rec)] == [
        ("assistant", "Let me look."), ("tool", "/a"), ("assistant", "Found it.")]


def test_a_long_message_is_capped_at_its_head_and_marked():
    (msg,) = _msgs(_user("a" * 50 + "b" * 50), message_cap=50)
    assert msg["text"] == "a" * 50 and msg["truncated"] is True
    (msg,) = _msgs(_assistant("c" * 50), message_cap=50)
    assert msg["truncated"] is False


@pytest.mark.parametrize("record", [
    None, "a string", 5, [], {}, {"type": "summary", "summary": "x"},
    {"type": "ai-title", "aiTitle": "T"}, {"type": "assistant"},
    {"type": "assistant", "message": "not a mapping"},
    {"type": "assistant", "message": {"role": "user", "content": "x"}},
    {"type": "assistant", "message": {"role": "assistant", "content": 5}},
    {"type": "assistant", "message": {"role": "assistant", "content": ["junk", 5, None]}},
    {"type": "system", "content": "compact boundary"},
    {"type": "user", "message": {"role": "user", "content": [{"type": "image"}]}},
])
def test_anything_else_is_no_message_and_never_raises(record):
    assert _msgs(record) == []


# --- cursors -----------------------------------------------------------------------

def test_cursor_round_trips():
    mark = ChatMark(123456, "0123456789abcdef")
    assert chat.format_cursor(mark) == "123456.0123456789abcdef"
    assert chat.parse_cursor("123456.0123456789abcdef") == mark
    assert chat.parse_cursor("0.0123456789abcdef") == ChatMark(0, "0123456789abcdef")


@pytest.mark.parametrize("raw", [
    "", "123", "123.", ".0123456789abcdef", "abc.0123456789abcdef", "-1.0123456789abcdef",
    "1.0123456789ABCDEF", "1.0123456789abcde", "1.0123456789abcdef0", "1.0123456789abcdeg",
    " 1.0123456789abcdef", "1.0123456789abcdef\n", "1e3.0123456789abcdef",
    "9999999999999999.0123456789abcdef", "١.0123456789abcdef", "../../etc/passwd",
    None, 5, ["1.0123456789abcdef"],
])
def test_a_cursor_crr_did_not_write_parses_to_nothing(raw):
    assert chat.parse_cursor(raw) is None


# --- chat.page ----------------------------------------------------------------------

class FakeSource:
    def __init__(self, result=None):
        self.calls = []
        self._result = result if result is not None else ChatRead("ok")

    def read(self, session_id, *, after, before, limit, message_cap, tool_cap):
        self.calls.append({"sid": session_id, "after": after, "before": before,
                           "limit": limit, "message_cap": message_cap, "tool_cap": tool_cap})
        return self._result


class FakeTmux:
    def __init__(self, live=(_NAME,)):
        self._live = None if live is None else set(live)

    def list_sessions(self):
        return None if self._live is None else set(self._live)

    def read_pane(self, *a, **k):
        raise AssertionError("the chat read never reads the pane")

    def type_text(self, *a, **k):
        raise AssertionError("the chat read never types")

    def press_key(self, *a, **k):
        raise AssertionError("the chat read never types")


_M1 = {"role": "user", "text": "hi", "timestamp": _TS, "tool": "", "truncated": False}
_M2 = {"role": "assistant", "text": "hello", "timestamp": _TS, "tool": "", "truncated": False}
_NEWEST = ChatMark(900, "aaaaaaaaaaaaaaaa")
_OLDEST = ChatMark(100, "bbbbbbbbbbbbbbbb")


def _store(tmp_path, *, tmux_session=_NAME, claude=True):
    store = JournalStore(tmp_path)
    store.write(new_entry(
        pid=_PID, cwd="/p", host="tmux", shell="zsh", boot_id="b", now=_NOW,
        tmux_session=tmux_session,
        claude={"session_id": _SID, "sid_source": "injected", "started": _NOW,
                "skip_permissions": False} if claude else None))
    return store


def _page(store, source, tmux=None, pid=_PID, **kw):
    kw.setdefault("after", None)
    kw.setdefault("before", None)
    kw.setdefault("limit", 50)
    kw.setdefault("message_cap", 8000)
    kw.setdefault("tool_cap", 160)
    kw.setdefault("input_enabled", True)
    kw.setdefault("login_enabled", True)
    kw.setdefault("input_max_chars", 10000)
    out = chat.page(store, source, tmux or FakeTmux(), pid, **kw)
    contracts.validate_chat_payload(out)
    return out


def test_page_returns_the_tail_with_both_cursors(tmp_path):
    source = FakeSource(ChatRead("ok", (_M1, _M2), newest=_NEWEST, oldest=_OLDEST))
    out = _page(_store(tmp_path), source)
    assert out == {
        "contract": contracts.CHAT_CONTRACT_VERSION, "pid": _PID, "session_id": _SID,
        "state": "ok", "detail": "", "messages": [_M1, _M2],
        "cursor": "900.aaaaaaaaaaaaaaaa", "earlier": "100.bbbbbbbbbbbbbbbb",
        "more": False, "reset": False,
        "pane": "ok", "pane_detail": "",
        "input": "allowed", "input_detail": "", "input_max_chars": 10000,
    }
    assert source.calls == [{"sid": _SID, "after": None, "before": None, "limit": 50,
                             "message_cap": 8000, "tool_cap": 160}]


def test_page_passes_a_parsed_after_cursor_and_reports_more(tmp_path):
    source = FakeSource(ChatRead("ok", (_M2,), newest=_NEWEST, more=True))
    out = _page(_store(tmp_path), source, after="500.cccccccccccccccc")
    assert source.calls[0]["after"] == ChatMark(500, "cccccccccccccccc")
    assert source.calls[0]["before"] is None
    assert out["more"] is True and out["reset"] is False
    assert out["cursor"] == "900.aaaaaaaaaaaaaaaa" and out["earlier"] is None


def test_page_passes_a_parsed_before_cursor(tmp_path):
    source = FakeSource(ChatRead("ok", (_M1,), oldest=None))
    out = _page(_store(tmp_path), source, before="500.cccccccccccccccc")
    assert source.calls[0]["before"] == ChatMark(500, "cccccccccccccccc")
    assert out["cursor"] is None and out["earlier"] is None      # start of the file reached


def test_page_reports_a_reset_when_the_source_says_the_cursor_no_longer_fits(tmp_path):
    source = FakeSource(ChatRead("ok", (_M1, _M2), newest=_NEWEST, oldest=_OLDEST, reset=True))
    out = _page(_store(tmp_path), source, after="500.cccccccccccccccc")
    assert out["reset"] is True and out["messages"] == [_M1, _M2]


@pytest.mark.parametrize("which", ["after", "before"])
def test_page_treats_a_cursor_it_cannot_parse_as_one_that_does_not_fit(tmp_path, which):
    # Not a 400: a page holding a cursor from before an upgrade heals itself.
    source = FakeSource(ChatRead("ok", (_M1,), newest=_NEWEST, oldest=None))
    out = _page(_store(tmp_path), source, **{which: "garbage; rm -rf"})
    assert source.calls[0]["after"] is None and source.calls[0]["before"] is None
    assert out["reset"] is True and out["messages"] == [_M1]


def test_page_with_no_transcript_yet(tmp_path):
    out = _page(_store(tmp_path), FakeSource(ChatRead("missing")))
    assert out["state"] == "no-transcript" and out["messages"] == [] and out["detail"]
    assert out["cursor"] is None and out["earlier"] is None and out["reset"] is False
    # The composer still works: a new session has a pane before it has a transcript.
    assert out["pane"] == "ok" and out["input"] == "allowed"


def test_page_drops_what_the_client_holds_when_the_transcript_is_gone(tmp_path):
    out = _page(_store(tmp_path), FakeSource(ChatRead("missing")),
                after="500.cccccccccccccccc")
    assert out["state"] == "no-transcript" and out["reset"] is True and out["cursor"] is None


def test_page_unknown_keeps_the_clients_cursor_and_returns_nothing(tmp_path):
    # "Could not tell" changes nothing: no messages, no reset, same cursor.
    out = _page(_store(tmp_path), FakeSource(ChatRead("unknown")),
                after="500.cccccccccccccccc")
    assert out["state"] == "unknown" and out["messages"] == [] and out["detail"]
    assert out["reset"] is False and out["cursor"] == "500.cccccccccccccccc"


def test_page_of_an_untracked_pid_is_gone_and_reads_no_transcript(tmp_path):
    source = FakeSource()
    out = _page(JournalStore(tmp_path), source, pid=999)
    assert out["state"] == "gone" and out["session_id"] is None and out["pane"] == "gone"
    assert source.calls == []


def test_page_with_an_unreadable_journal_entry_is_unknown(tmp_path):
    store = JournalStore(tmp_path)
    store.tabs_dir.mkdir(parents=True)
    store.path_for(_PID).write_text("{not json")
    source = FakeSource()
    out = _page(store, source, after="500.cccccccccccccccc")
    assert out["state"] == "unknown" and out["pane"] == "unknown"
    assert out["cursor"] == "500.cccccccccccccccc" and source.calls == []


def test_page_of_a_shell_with_no_conversation(tmp_path):
    source = FakeSource()
    out = _page(_store(tmp_path, claude=False), source)
    assert out["state"] == "no-transcript" and out["session_id"] is None
    assert source.calls == []


def test_page_reads_the_conversation_of_a_session_that_is_not_in_tmux(tmp_path):
    # The transcript is on disk whether or not crr holds the session in
    # tmux; only the composer needs a pane.
    source = FakeSource(ChatRead("ok", (_M1,), newest=_NEWEST))
    out = _page(_store(tmp_path, tmux_session=None), source)
    assert out["state"] == "ok" and out["messages"] == [_M1]
    assert out["pane"] == "not-in-tmux" and out["pane_detail"]


@pytest.mark.parametrize("live, want", [((), "gone"), (None, "unknown")])
def test_page_reports_the_pane_state_beside_the_conversation(tmp_path, live, want):
    source = FakeSource(ChatRead("ok", (_M1,), newest=_NEWEST))
    out = _page(_store(tmp_path), source, tmux=FakeTmux(live=live))
    assert out["state"] == "ok" and out["pane"] == want and out["pane_detail"]


@pytest.mark.parametrize("input_enabled, login_enabled, want", [
    (True, True, "allowed"), (True, False, "login-required"), (False, True, "disabled")])
def test_page_reports_the_typing_policy(tmp_path, input_enabled, login_enabled, want):
    out = _page(_store(tmp_path), FakeSource(ChatRead("ok", (_M1,), newest=_NEWEST)),
                input_enabled=input_enabled, login_enabled=login_enabled)
    assert out["input"] == want
    assert out["state"] == "ok" and out["messages"] == [_M1]     # reading is not gated


def test_chat_states_match_the_contract_enum():
    assert (chat.OK, chat.NO_TRANSCRIPT, chat.GONE, chat.UNKNOWN) == contracts.CHAT_STATES
    assert contracts.CHAT_ROLES == ("user", "assistant", "tool")
    assert pane.OK in contracts.PANE_STATES
