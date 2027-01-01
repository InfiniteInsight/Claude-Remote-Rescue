"""Pane — see a tmux-held session's terminal, and type into it.

crr does not proxy Claude Code's API. A session crr holds in tmux has a
pane: crr can read its text and type into it, which is what answers a
folder-trust prompt or a permission prompt from a phone. This module is the
policy for both; the tmux calls arrive through the ``PaneIO`` port.

Pure core: the journal, tmux, the clock and the log are passed in.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import Mapping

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
