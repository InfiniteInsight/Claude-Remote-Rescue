"""Pane — see a tmux-held session's terminal, and type into it.

crr does not proxy Claude Code's API. A session crr holds in tmux has a
pane: crr can read its text and type into it, which is what answers a
folder-trust prompt or a permission prompt from a phone. This module is the
policy for both; the tmux calls arrive through the ``PaneIO`` port.

Which pane is decided here and nowhere else (``resolve``):

- the pid's journal entry must exist and be readable;
- it must carry a ``tmux_session`` that crr itself made (``crr-<session id>``
  or the legacy ``crr-<sid8>``) — never the user's own tmux sessions, never
  the ``crr-reauth`` login pane;
- tmux must CONFIRM that name live. "tmux could not say" is ``unknown``,
  never ``gone`` (F16), and nothing is read or typed on an unknown.

The tmux target is always that journaled name. Nothing a client sends is
ever a target: a client names a pid, and may state the session id it expects
as a check.

Pure core: the journal, tmux, the clock and the log are passed in.
"""

from __future__ import annotations

import re
import unicodedata
from types import MappingProxyType
from typing import Any, Callable, Mapping, NamedTuple

from crr.core import agents, contracts
from crr.core.journal import JournalStore
from crr.core.ports import PaneIO

# The keys a client may press, by the name the client sends, mapped to the
# name tmux knows. CLOSED: a client's key name is looked up here and the
# VALUE is what reaches tmux, so nothing a client sends is ever passed
# through as a key. Text is a different path altogether (it is pasted
# literally, so the word "Enter" in a message is five letters).
KEYS: Mapping[str, str] = MappingProxyType({
    "Enter": "Enter",
    "Escape": "Escape",
    "Tab": "Tab",
    "Shift-Tab": "BTab",
    "Up": "Up",
    "Down": "Down",
    "Left": "Left",
    "Right": "Right",
    "Backspace": "BSpace",
    "Ctrl-C": "C-c",
})

# Pane states (contracts.PANE_STATES).
OK = "ok"                    # journaled, crr's own tmux session, confirmed live
NOT_IN_TMUX = "not-in-tmux"  # tracked, but not in a tmux session crr holds
GONE = "gone"                # no journal entry, or tmux confirms the session ended
UNKNOWN = "unknown"          # the journal or tmux could not say; never acted on

# Input policy (contracts.PANE_INPUT_STATES).
INPUT_ALLOWED = "allowed"
INPUT_LOGIN_REQUIRED = "login-required"
INPUT_DISABLED = "disabled"

# The names crr gives a conversation's tmux session: `crr-` plus the whole
# session id (reviver.session_name), or the legacy first eight characters.
_OWN_NAME_RE = re.compile(
    r"crr-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})?"
)


def own_session_name(name: Any) -> bool:
    """True iff ``name`` is a tmux session name crr gives a conversation.

    ``fullmatch``, so nothing can ride behind a good prefix (a ``:window``,
    a ``.pane``, a newline). ``crr-reauth`` and ``crr-restored`` are crr's
    too, but neither is a conversation and neither matches.
    """
    return isinstance(name, str) and bool(_OWN_NAME_RE.fullmatch(name))


def input_policy(*, input_enabled: bool, login_enabled: bool) -> tuple[str, str]:
    """May this dashboard type into sessions at all? ``(state, why not)``.

    Two switches, both required: the ``session_input`` config key, and the
    dashboard login being ENABLED (a passphrase set and the login on). A
    dashboard that was opened without a login can read, never type.
    """
    if not input_enabled:
        return INPUT_DISABLED, (
            "Typing into sessions is turned off on this machine "
            "(session_input = false in crr's config)."
        )
    if not login_enabled:
        return INPUT_LOGIN_REQUIRED, (
            "Typing into a session needs the dashboard login. Open Settings, "
            "set a passphrase under Dashboard Login, and sign in."
        )
    return INPUT_ALLOWED, ""


class Target(NamedTuple):
    """Where a pid's pane is, or why there is none to use.

    ``tmux_session`` is set only to a name that passed ``own_session_name``;
    it may be read or typed into only when ``state`` is ``OK``.

    ``tracked`` is the journal's own answer, apart from tmux's: True (the
    entry was read), False (CONFIRMED absent) or None (unreadable). The chat
    read needs it: a conversation whose tmux session ended is still on disk.
    """

    state: str
    detail: str
    session_id: str | None
    tmux_session: str | None
    tracked: bool | None = True
    #: Which coding agent holds the conversation (``contracts.AGENT_KINDS``);
    #: "claude" where the entry does not say or could not be read. A pane is
    #: read and typed into the same way for any of them; only the transcript
    #: reader is Claude Code's.
    agent: str = "claude"


def resolve(store: JournalStore, tmux: PaneIO, pid: int) -> Target:
    """Find the tmux session behind journal entry ``pid``.

    Asks tmux once (``list_sessions``), and only for an entry whose recorded
    name is crr's own. Matching is exact set membership: a live session that
    merely shares a prefix with the recorded name is not it.
    """
    try:
        entry = store.read(pid)
    except KeyError:
        return Target(GONE, f"session {pid} is no longer tracked", None, None, tracked=False)
    except (contracts.ContractError, OSError):
        return Target(UNKNOWN, f"the journal entry for session {pid} could not be read",
                      None, None, tracked=None)
    sid = (entry.get("claude") or {}).get("session_id")
    kind = agents.kind_of(entry)
    name = entry.get("tmux_session")
    if not name:
        return Target(
            NOT_IN_TMUX,
            f"session {pid} runs in a terminal tab, not in a tmux session crr holds, "
            "so the dashboard cannot show or drive its terminal",
            sid, None, agent=kind,
        )
    if not own_session_name(name):
        return Target(
            NOT_IN_TMUX,
            f"session {pid} records a tmux session crr did not name; "
            "the dashboard will not read or type into it",
            sid, None, agent=kind,
        )
    live = tmux.list_sessions()
    if live is None:
        return Target(UNKNOWN, "cannot determine tmux state — is tmux responding?", sid, name,
                      agent=kind)
    if name not in live:
        return Target(GONE, f"tmux session {name} has ended", sid, name, agent=kind)
    return Target(OK, "", sid, name, agent=kind)


def _clip(text: str, max_chars: int) -> tuple[str, bool]:
    """Tidy a captured pane and cap it, keeping the NEWEST text.

    Trailing spaces on each line and the blank lines under the last one are
    screen padding, not content. Over the cap, the oldest lines go first and
    the cut lands on a line boundary where there is one.
    """
    lines = [line.rstrip() for line in text.split("\n")]
    while lines and not lines[-1]:
        lines.pop()
    tidy = "\n".join(lines)
    if len(tidy) <= max_chars:
        return tidy, False
    tail = tidy[-max_chars:]
    if tidy[-max_chars - 1] != "\n" and "\n" in tail:
        tail = tail.split("\n", 1)[1]    # drop the line the cut went through
    return tail, True


def read(
    store: JournalStore,
    tmux: PaneIO,
    pid: int,
    *,
    scrollback_lines: int,
    max_chars: int,
    input_enabled: bool,
    login_enabled: bool,
    input_max_chars: int,
) -> dict[str, Any]:
    """The ``/api/pane`` body for journal entry ``pid``.

    Always a payload, whatever the state: ``state`` and ``detail`` say why
    ``text`` is empty when it is. ``input`` is the dashboard-wide typing
    policy; a client may type only when ``state`` is ``ok`` AND ``input`` is
    ``allowed`` (the input endpoint checks both again itself).
    """
    target = resolve(store, tmux, pid)
    state, detail = target.state, target.detail
    text, truncated, cols, rows = "", False, None, None
    if state == OK:
        snap = tmux.read_pane(target.tmux_session, scrollback_lines)
        if snap is None:
            # tmux listed the session a moment ago; a failed read is "could
            # not tell", not proof it ended.
            state, detail = UNKNOWN, "the pane could not be read — is tmux responding?"
        else:
            text, truncated = _clip(snap.text, max_chars)
            cols, rows = snap.cols, snap.rows
    input_state, input_detail = input_policy(
        input_enabled=input_enabled, login_enabled=login_enabled)
    payload = {
        "contract": contracts.PANE_CONTRACT_VERSION,
        "pid": pid,
        "session_id": target.session_id,
        "tmux_session": target.tmux_session,
        "state": state,
        "detail": detail,
        "text": text,
        "truncated": truncated,
        "cols": cols,
        "rows": rows,
        "input": input_state,
        "input_detail": input_detail,
        "input_max_chars": input_max_chars,
        "keys": list(KEYS),
    }
    contracts.validate_pane_payload(payload)
    return payload


def check_text(text: Any, max_chars: int | None) -> str | None:
    """Why ``text`` may not be typed into a pane, or None when it may.

    Accepted: a non-empty string of at most ``max_chars`` characters (no
    length check when ``max_chars`` is None) whose only control characters
    are newline and tab. Refused: every other C0 or C1 control character,
    DEL, and lone surrogates. ESC could end a bracketed paste early; the
    rest are keys (Ctrl-C is U+0003), and keys come from ``KEYS``, not from
    text. A carriage return is refused too: a newline in text is U+000A.

    The answer never quotes the text.
    """
    if not isinstance(text, str) or not text:
        return "text must be a non-empty string"
    if max_chars is not None and len(text) > max_chars:
        return (f"text is {len(text)} characters; the limit is {max_chars} "
                "(session_input_max_chars)")
    for ch in text:
        if ch in "\n\t":
            continue
        if unicodedata.category(ch) in ("Cc", "Cs"):
            return (f"text contains a control character (U+{ord(ch):04X}); "
                    "only newline and tab are accepted")
    return None


class InputResult(NamedTuple):
    ok: bool
    message: str


def _refuse(message: str) -> InputResult:
    return InputResult(False, message)


def send(
    store: JournalStore,
    tmux: PaneIO,
    pid: int,
    *,
    text: str | None = None,
    key: Any = None,
    expect_sid: Any = None,
    input_enabled: bool,
    login_enabled: bool,
    input_max_chars: int,
    key_delay_seconds: float,
    sleep: Callable[[float], None],
    log: Callable[[str], None],
    now: str,
) -> InputResult:
    """Type ``text`` and/or press ``key`` in journal entry ``pid``'s pane.

    ``text`` and ``key`` are each optional (None is "not given"); with both,
    the text goes first, then ``key_delay_seconds`` pass, then the key — the
    chat composer's "send" is text then Enter. ``expect_sid``, when given, is
    the conversation the client believes it is typing into.

    Every check comes BEFORE anything is typed, in this order, and a refusal
    touches neither tmux's panes nor the log:

    1. the typing policy (``input_policy``): the config switch, and the
       dashboard login being enabled;
    2. the request: acceptable text (``check_text``), a key from ``KEYS``;
    3. the target (``resolve``): journaled, crr's own tmux name, confirmed
       live — an unknown tmux state is a refusal (F16);
    4. ``expect_sid``, if given, names the conversation the entry holds.

    One line per accepted input goes to ``log`` before anything is typed:
    the time, pid, sid8, and the text's LENGTH and/or the key's name. Never
    the text. A send tmux then rejects adds a second line saying so.
    """
    state, why = input_policy(input_enabled=input_enabled, login_enabled=login_enabled)
    if state != INPUT_ALLOWED:
        return _refuse(why)
    if text is None and key is None:
        return _refuse("nothing to send: give text, a key, or both")
    if text is not None:
        problem = check_text(text, input_max_chars)
        if problem is not None:
            return _refuse(f"not sent: {problem}")
    tmux_key = None
    if key is not None:
        tmux_key = KEYS.get(key) if isinstance(key, str) else None
        if tmux_key is None:
            return _refuse("not sent: unknown key; the keys are " + ", ".join(KEYS))
    if expect_sid is not None and not contracts.valid_session_id(expect_sid):
        return _refuse("not sent: sid must be a session id")

    target = resolve(store, tmux, pid)
    if target.state != OK:
        return _refuse(f"not sent: {target.detail}")
    if expect_sid is not None and (target.session_id or "").lower() != expect_sid.lower():
        return _refuse(
            f"not sent: session {pid} now holds a different conversation than the one "
            "this view was opened on; reload the dashboard"
        )
    name = target.tmux_session

    sid8 = target.session_id[:8] if target.session_id else "-"
    stamp = f"session-input {now} pid={pid} sid={sid8}"
    what = []
    if text is not None:
        what.append(f"text len={len(text)}")
    if key is not None:
        what.append(f"key={key}")
    log(f"{stamp} {' '.join(what)}")

    if text is not None and not tmux.type_text(name, text, bracketed="\n" in text):
        log(f"{stamp} FAILED at text")
        return _refuse("tmux did not accept the text; it may not have reached the session")
    if tmux_key is not None:
        if text is not None and key_delay_seconds > 0:
            sleep(key_delay_seconds)
        if not tmux.press_key(name, tmux_key):
            log(f"{stamp} FAILED at key")
            if text is not None:
                return _refuse(f"the text was typed, but tmux did not accept {key}; "
                               "it is in the session's input, not sent")
            return _refuse(f"tmux did not accept {key}")
    if text is not None and key is not None:
        return InputResult(True, f"typed {len(text)} characters and pressed {key}")
    if text is not None:
        return InputResult(True, f"typed {len(text)} characters")
    return InputResult(True, f"pressed {key}")
