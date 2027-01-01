"""Chat transcript source (adapters/transcript_source.RealChatSource):
paging one session's transcript by byte-offset cursors.

Synthetic transcripts under a fake HOME, written the way the other
transcript-source tests write them. The properties under test are the
cursor's: stable across appends, never a read from the middle of a line,
and a restart from the tail (``reset``) when it no longer fits the file.
"""

import json
import os
from pathlib import Path

import pytest

from crr.adapters import transcript_source
from crr.core.ports import ChatMark, ChatRead

_SID = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
_OTHER = "11111111-2222-4333-8444-555555555555"


def _user(text, **extra):
    r = {"type": "user", "timestamp": "2027-01-01T10:00:00Z",
         "message": {"role": "user", "content": text}}
    r.update(extra)
    return r


def _assistant(text):
    return {"type": "assistant", "timestamp": "2027-01-01T10:00:01Z",
            "message": {"role": "assistant", "model": "claude-opus-4-8",
                        "content": [{"type": "text", "text": text}]}}


def _tool_use(name="Bash", **tool_input):
    return {"type": "assistant", "timestamp": "2027-01-01T10:00:02Z",
            "message": {"role": "assistant", "model": "claude-opus-4-8",
                        "content": [{"type": "tool_use", "name": name, "input": tool_input}]}}


def _tool_result(size=10):
    return {"type": "user", "toolUseResult": {"ok": True},
            "message": {"role": "user",
                        "content": [{"type": "tool_result", "content": "x" * size}]}}


def _meta():
    return {"type": "file-history-snapshot", "snapshot": {}}


def _path(home: Path, sid=_SID, project="-home-u-proj") -> Path:
    d = home / ".claude" / "projects" / project
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{sid}.jsonl"


def _write(home, records, sid=_SID):
    path = _path(home, sid)
    path.write_bytes(b"".join(json.dumps(r).encode() + b"\n" for r in records))
    return path


def _append(path, records):
    with open(path, "ab") as fh:
        for r in records:
            fh.write(json.dumps(r).encode() + b"\n")


def _read(home, sid=_SID, **kw) -> ChatRead:
    kw.setdefault("after", None)
    kw.setdefault("before", None)
    kw.setdefault("limit", 50)
    kw.setdefault("message_cap", 8000)
    kw.setdefault("tool_cap", 160)
    return transcript_source.RealChatSource(home=home).read(sid, **kw)


def _texts(read):
    return [m["text"] for m in read.messages]


def _conversation(n):
    """n exchanges: prompt i, a tool call, its result, reply i."""
    out = [_meta()]
    for i in range(n):
        out += [_user(f"prompt {i}"), _tool_use(command=f"cmd {i}"), _tool_result(),
                _assistant(f"reply {i}")]
    return out


# --- the tail ------------------------------------------------------------------

def test_tail_returns_the_whole_of_a_short_conversation_oldest_first(tmp_path):
    _write(tmp_path, _conversation(2))
    read = _read(tmp_path)
    assert read.state == "ok" and read.reset is False and read.more is False
    assert [(m["role"], m["text"]) for m in read.messages] == [
        ("user", "prompt 0"), ("tool", "cmd 0"), ("assistant", "reply 0"),
        ("user", "prompt 1"), ("tool", "cmd 1"), ("assistant", "reply 1"),
    ]
    assert read.messages[1]["tool"] == "Bash"
    assert read.oldest is None                    # the start of the file was reached
    assert read.newest.offset == _path(tmp_path).stat().st_size


def test_tail_is_the_newest_messages_up_to_the_cap(tmp_path):
    _write(tmp_path, _conversation(10))
    read = _read(tmp_path, limit=4)
    assert _texts(read) == ["reply 8", "prompt 9", "cmd 9", "reply 9"]
    assert read.oldest is not None and read.oldest.offset > 0


def test_tail_of_an_empty_or_messageless_transcript_is_ok_and_empty(tmp_path):
    _path(tmp_path).write_bytes(b"")
    read = _read(tmp_path)
    assert read.state == "ok" and read.messages == () and read.newest.offset == 0
    _write(tmp_path, [_meta(), _tool_result()])
    read = _read(tmp_path)
    assert read.state == "ok" and read.messages == () and read.oldest is None


def test_tail_skips_an_unfinished_last_line(tmp_path):
    # Claude Code is mid-write: the last line has no newline yet. It is not
    # read, and the cursor stops before it so the next read gets it whole.
    path = _write(tmp_path, [_user("done")])
    whole = path.stat().st_size
    with open(path, "ab") as fh:
        fh.write(json.dumps(_assistant("half written"))[:40].encode())
    read = _read(tmp_path)
    assert _texts(read) == ["done"] and read.newest.offset == whole


def test_tail_survives_junk_lines_and_invalid_utf8(tmp_path):
    path = _write(tmp_path, [_user("before")])
    with open(path, "ab") as fh:
        fh.write(b"{not json\n\n   \n\xff\xfe broken \xc3\n[1, 2]\n\"str\"\n")
    _append(path, [_assistant("after")])
    assert _texts(_read(tmp_path)) == ["before", "after"]


def test_messages_are_capped_and_marked(tmp_path):
    _write(tmp_path, [_user("p" * 100), _tool_use(command="c" * 100)])
    read = _read(tmp_path, message_cap=10, tool_cap=5)
    assert [(m["text"], m["truncated"]) for m in read.messages] == [
        ("p" * 10, True), ("c" * 5, True)]


# --- forward: after a cursor ------------------------------------------------------

def test_after_returns_only_what_was_appended_since(tmp_path):
    path = _write(tmp_path, _conversation(2))
    first = _read(tmp_path)
    nothing = _read(tmp_path, after=first.newest)
    assert nothing.state == "ok" and nothing.messages == () and nothing.reset is False
    assert nothing.newest == first.newest         # an idle poll leaves the cursor alone
    _append(path, [_user("prompt 2"), _tool_use(command="cmd 2"), _tool_result(),
                   _assistant("reply 2")])
    fresh = _read(tmp_path, after=first.newest)
    assert fresh.reset is False
    assert _texts(fresh) == ["prompt 2", "cmd 2", "reply 2"]
    assert fresh.newest.offset == path.stat().st_size
    assert fresh.oldest is None                   # a forward page says nothing of "earlier"


def test_after_is_stable_across_many_appends(tmp_path):
    path = _write(tmp_path, [_user("prompt 0")])
    mark = _read(tmp_path).newest
    seen = []
    for i in range(1, 30):
        _append(path, [_tool_result(size=i * 37), _assistant(f"reply {i}"), _meta()])
        read = _read(tmp_path, after=mark)
        assert read.reset is False
        seen += _texts(read)
        mark = read.newest
    assert seen == [f"reply {i}" for i in range(1, 30)]       # each once, in order


def test_after_stops_at_the_cap_and_says_more(tmp_path):
    path = _write(tmp_path, [_user("start")])
    mark = _read(tmp_path).newest
    _append(path, [_assistant(f"reply {i}") for i in range(7)])
    collected = []
    read = _read(tmp_path, after=mark, limit=3)
    assert read.more is True and len(read.messages) == 3
    while True:
        collected += _texts(read)
        if not read.more:
            break
        read = _read(tmp_path, after=read.newest, limit=3)
    assert collected == [f"reply {i}" for i in range(7)]


def test_after_does_not_consume_a_line_that_is_still_being_written(tmp_path):
    path = _write(tmp_path, [_user("start")])
    mark = _read(tmp_path).newest
    line = json.dumps(_assistant("the whole reply")).encode() + b"\n"
    with open(path, "ab") as fh:
        fh.write(line[:30])
    read = _read(tmp_path, after=mark)
    assert read.messages == () and read.newest == mark and read.reset is False
    with open(path, "ab") as fh:
        fh.write(line[30:])
    assert _texts(_read(tmp_path, after=mark)) == ["the whole reply"]


def test_a_record_with_several_messages_is_never_split_across_pages(tmp_path):
    path = _write(tmp_path, [_user("start")])
    mark = _read(tmp_path).newest
    multi = {"type": "assistant", "message": {"role": "assistant", "model": "m", "content": [
        {"type": "text", "text": "one"}, {"type": "tool_use", "name": "Read",
                                           "input": {"file_path": "/a"}},
        {"type": "text", "text": "three"}]}}
    _append(path, [_assistant("zero"), multi, _assistant("four")])
    read = _read(tmp_path, after=mark, limit=2)
    assert _texts(read) == ["zero"] and read.more is True       # the record did not fit
    read = _read(tmp_path, after=read.newest, limit=2)
    assert _texts(read) == ["one", "/a", "three"]              # ...so it comes whole
    assert _texts(_read(tmp_path, after=read.newest, limit=2)) == ["four"]


# --- the guard: a cursor that no longer fits ---------------------------------------

def _assert_reset_to_tail(read, texts):
    assert read.state == "ok" and read.reset is True
    assert _texts(read) == texts


def test_a_cursor_past_the_end_of_a_shorter_file_restarts_from_the_tail(tmp_path):
    _write(tmp_path, _conversation(3))
    mark = _read(tmp_path).newest
    _write(tmp_path, [_user("a new, shorter transcript"), _assistant("hello")])
    _assert_reset_to_tail(_read(tmp_path, after=mark),
                          ["a new, shorter transcript", "hello"])


def test_a_cursor_into_a_rewritten_file_of_the_same_size_restarts_from_the_tail(tmp_path):
    # Compaction-style rewrite: same length or longer, different bytes. The
    # offset still "fits" by size; only the guard can tell.
    path = _write(tmp_path, [_user("original prompt one"), _assistant("original reply")])
    mark = _read(tmp_path).newest
    size = path.stat().st_size
    _write(tmp_path, [_user("rewritten prompt 1!"), _assistant("rewritten rep.")])
    assert path.stat().st_size == size
    _append(path, [_assistant("and more")])
    _assert_reset_to_tail(_read(tmp_path, after=mark),
                          ["rewritten prompt 1!", "rewritten rep.", "and more"])


def test_a_cursor_that_lands_mid_line_is_never_read_from(tmp_path):
    _write(tmp_path, _conversation(2))
    good = _read(tmp_path).newest
    for offset in (1, 7, good.offset - 3):
        read = _read(tmp_path, after=ChatMark(offset, good.guard))
        assert read.reset is True and len(read.messages) == 6


def test_a_forged_guard_restarts_from_the_tail(tmp_path):
    _write(tmp_path, _conversation(1))
    good = _read(tmp_path).newest
    read = _read(tmp_path, after=ChatMark(good.offset, "0" * 16))
    assert read.reset is True and len(read.messages) == 3


def test_a_cursor_from_another_session_does_not_fit_even_over_identical_bytes(tmp_path):
    # The journal entry's session id changed under the same pid: the page's
    # cursor belongs to the old conversation.
    records = _conversation(1)
    _write(tmp_path, records, sid=_SID)
    _write(tmp_path, records, sid=_OTHER)
    mark = _read(tmp_path, sid=_SID).newest
    assert _read(tmp_path, sid=_SID, after=mark).reset is False
    assert _read(tmp_path, sid=_OTHER, after=mark).reset is True


def test_a_reset_page_carries_fresh_cursors_that_work(tmp_path):
    path = _write(tmp_path, _conversation(3))
    read = _read(tmp_path, after=ChatMark(5, "0" * 16), limit=2)
    assert read.reset is True and _texts(read) == ["cmd 2", "reply 2"]
    _append(path, [_user("next")])
    assert _texts(_read(tmp_path, after=read.newest)) == ["next"]
    assert _texts(_read(tmp_path, before=read.oldest, limit=2)) == ["reply 1", "prompt 2"]


# --- backward: before a cursor ------------------------------------------------------

def test_before_pages_back_to_the_start_without_gaps_or_repeats(tmp_path):
    _write(tmp_path, _conversation(5))
    everything = _texts(_read(tmp_path, limit=1000))
    read = _read(tmp_path, limit=4)
    collected = _texts(read)
    pages = 0
    while read.oldest is not None:
        read = _read(tmp_path, before=read.oldest, limit=4)
        assert read.reset is False and read.more is False
        assert read.newest is None                 # a backward page moves no forward cursor
        collected = _texts(read) + collected
        pages += 1
        assert pages < 20
    assert collected == everything and len(everything) == 15


def test_before_a_stale_cursor_restarts_from_the_tail(tmp_path):
    _write(tmp_path, _conversation(4))
    mark = _read(tmp_path, limit=2).oldest
    _write(tmp_path, [_user("replaced")])
    _assert_reset_to_tail(_read(tmp_path, before=mark), ["replaced"])


def test_before_is_unaffected_by_appends(tmp_path):
    path = _write(tmp_path, _conversation(3))
    mark = _read(tmp_path, limit=3).oldest
    _append(path, _conversation(2)[1:])
    read = _read(tmp_path, before=mark, limit=3)
    assert read.reset is False and _texts(read) == ["prompt 1", "cmd 1", "reply 1"]


@pytest.mark.parametrize("block", [1, 2, 7, 64, 4096])
def test_backward_reading_is_the_same_at_any_block_size(tmp_path, monkeypatch, block):
    # Lines straddle every block boundary at the small sizes.
    path = _write(tmp_path, _conversation(6) + [_tool_result(size=900)])
    with open(path, "ab") as fh:
        fh.write(b"\n\n" + json.dumps(_assistant("unfinished"))[:25].encode())
    want = _texts(_read(tmp_path, limit=1000))
    assert len(want) == 18
    monkeypatch.setattr(transcript_source, "_SCAN_BLOCK", block)
    read = _read(tmp_path, limit=5)
    got = _texts(read)
    while read.oldest is not None:
        read = _read(tmp_path, before=read.oldest, limit=5)
        got = _texts(read) + got
    assert got == want


def test_lines_before_yields_every_line_with_its_offset(tmp_path, monkeypatch):
    data = b"a\n\nbcd\n\n\nlast line\n"
    path = tmp_path / "f"
    path.write_bytes(data)
    for block in (1, 3, 1000):
        monkeypatch.setattr(transcript_source, "_SCAN_BLOCK", block)
        with open(path, "rb") as fh:
            got = list(transcript_source._lines_before(fh, len(data)))
            assert list(transcript_source._lines_before(fh, 0)) == []
        assert [line for _start, line in got] == [b"last line", b"", b"", b"bcd", b"", b"a"]
        for start, line in got:
            assert data[start:start + len(line) + 1] == line + b"\n"


# --- tri-state: missing vs unknown ----------------------------------------------------

def test_missing_when_the_projects_dir_is_readable_and_holds_no_such_transcript(tmp_path):
    _write(tmp_path, _conversation(1), sid=_OTHER)
    read = _read(tmp_path)
    assert read == ChatRead("missing")


def test_unknown_when_there_is_no_projects_dir_at_all(tmp_path):
    # Claude Code may never have run under this HOME, or it is not mounted:
    # neither is proof there is no conversation (RealTranscriptSource.probe).
    assert _read(tmp_path) == ChatRead("unknown")


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                    reason="needs POSIX permissions and a non-root user")
def test_unknown_when_the_transcript_cannot_be_opened(tmp_path):
    path = _write(tmp_path, _conversation(1))
    path.chmod(0)
    try:
        assert _read(tmp_path).state == "unknown"
    finally:
        path.chmod(0o600)


def test_unknown_not_an_exception_when_reading_fails(tmp_path, monkeypatch):
    _write(tmp_path, _conversation(1))

    def boom(*a, **k):
        raise OSError("I/O error")

    monkeypatch.setattr(transcript_source, "_chat_read", boom)
    assert _read(tmp_path) == ChatRead("unknown")


@pytest.mark.parametrize("sid", ["../../etc/passwd", "*", "", "not-a-uuid", None])
def test_a_session_id_that_is_not_one_reads_nothing(tmp_path, sid):
    _write(tmp_path, _conversation(1))
    assert _read(tmp_path, sid=sid).state == "unknown"


def test_the_source_satisfies_the_port(tmp_path):
    from crr.core.ports import ChatSource
    source: ChatSource = transcript_source.RealChatSource(home=tmp_path)
    assert callable(source.read)
