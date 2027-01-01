"""Chat — a tmux-held session's conversation as messages.

The conversation is already on disk: Claude Code appends every turn to the
session's transcript, and crr already reads that file for the last prompt
and for recall. The Chat view is the same file read a page at a time
(``ChatSource`` port), with the tool calls reduced to one-line markers.
Sending a message is not here: the composer types into the pane
(``crr.core.pane.send``), and the reply shows up in the transcript.

Paging is by cursor. A cursor is a ``ChatMark`` (a byte offset on a line
boundary plus a guard over the bytes before it) written as
``<offset>.<guard>``. The transcript only grows, so an offset stays valid
across appends; the guard catches the cases where it does not (the file was
replaced or cut, the session id under this pid changed). A cursor that no
longer fits is never read from: the page restarts from the tail and says
``reset``.

Pure core: the journal, the transcript source and tmux are passed in.
"""

from __future__ import annotations

import re
from typing import Any

from crr.core import agents, contracts, pane
from crr.core.journal import JournalStore
from crr.core.ports import ChatMark, ChatSource, PaneIO

# Conversation states (contracts.CHAT_STATES).
OK = "ok"                        # the transcript was read
NO_TRANSCRIPT = "no-transcript"  # no conversation yet, or no transcript file
GONE = "gone"                    # the pid has no journal entry
UNKNOWN = "unknown"              # the journal or the transcript could not be read

_CURSOR_RE = re.compile(r"([0-9]{1,15})\.([0-9a-f]{16})")


def format_cursor(mark: ChatMark) -> str:
    return f"{mark.offset}.{mark.guard}"


def parse_cursor(raw: Any) -> ChatMark | None:
    """The mark a cursor string names, or None for anything crr did not
    write. ASCII digits and lowercase hex only, and nothing around them."""
    if not isinstance(raw, str):
        return None
    m = _CURSOR_RE.fullmatch(raw)
    return ChatMark(int(m.group(1)), m.group(2)) if m else None


def page(
    store: JournalStore,
    source: ChatSource,
    tmux: PaneIO,
    pid: int,
    *,
    after: str | None,
    before: str | None,
    limit: int,
    message_cap: int,
    tool_cap: int,
    input_enabled: bool,
    login_enabled: bool,
    input_max_chars: int,
) -> dict[str, Any]:
    """The ``/api/chat`` body for journal entry ``pid``.

    ``after`` / ``before`` are cursor strings from an earlier page (at most
    one of them; neither gives the newest messages). A cursor that does not
    parse is treated like one that no longer fits: the tail, with ``reset``.

    The conversation is read for any tracked session that has one, in tmux
    or not. ``pane`` / ``pane_detail`` and ``input`` say separately whether
    the composer can work: it can when ``pane`` is ``ok`` and ``input`` is
    ``allowed``.

    ``cursor`` is where the next forward read continues and is set on a tail
    or a forward page. ``earlier`` is where a backward read continues and is
    set on a tail or a backward page; null there means the start of the
    conversation was reached. "Could not tell" (``unknown``) carries no
    messages, no ``reset``, and hands the client's own cursor back.
    """
    if after and before:
        raise ValueError("after and before are exclusive")
    target = pane.resolve(store, tmux, pid)
    given = after if after else before if before else None
    after_mark = parse_cursor(after) if after else None
    before_mark = parse_cursor(before) if before else None
    unparseable = given is not None and after_mark is None and before_mark is None

    state, detail = OK, ""
    messages: list[dict[str, Any]] = []
    cursor = earlier = None
    more = reset = False

    def keep_cursor() -> str | None:
        return format_cursor(after_mark) if after_mark is not None else None

    if target.tracked is False:
        state, detail = GONE, target.detail
        reset = given is not None
    elif target.tracked is None:
        state, detail, cursor = UNKNOWN, target.detail, keep_cursor()
    elif target.session_id is None:
        state, detail = NO_TRANSCRIPT, f"session {pid} has no Claude conversation yet"
        reset = given is not None
    elif not agents.get(target.agent).transcript_reader:
        # (#146) The reader below parses Claude Code's transcripts. Asking it
        # about another agent's id would answer "no transcript yet", which
        # reads as a conversation that has not started.
        state = NO_TRANSCRIPT
        detail = (f"session {pid} is a {target.agent} session: the Chat view reads Claude "
                  "Code transcripts only — use the Terminal view")
        reset = given is not None
    else:
        read = source.read(
            target.session_id, after=after_mark, before=before_mark,
            limit=limit, message_cap=message_cap, tool_cap=tool_cap,
        )
        if read.state == "ok":
            messages = [dict(m) for m in read.messages]
            cursor = format_cursor(read.newest) if read.newest is not None else None
            earlier = format_cursor(read.oldest) if read.oldest is not None else None
            more = read.more
            reset = read.reset or unparseable
        elif read.state == "missing":
            state = NO_TRANSCRIPT
            detail = ("no transcript yet: Claude Code writes it with the "
                      "conversation's first message")
            reset = given is not None
        else:
            state, cursor = UNKNOWN, keep_cursor()
            detail = "the transcript could not be read"

    input_state, input_detail = pane.input_policy(
        input_enabled=input_enabled, login_enabled=login_enabled)
    payload = {
        "contract": contracts.CHAT_CONTRACT_VERSION,
        "pid": pid,
        "session_id": target.session_id,
        "state": state,
        "detail": detail,
        "messages": messages,
        "cursor": cursor,
        "earlier": earlier,
        "more": more,
        "reset": reset,
        "pane": target.state,
        "pane_detail": target.detail,
        "input": input_state,
        "input_detail": input_detail,
        "input_max_chars": input_max_chars,
    }
    contracts.validate_chat_payload(payload)
    return payload
