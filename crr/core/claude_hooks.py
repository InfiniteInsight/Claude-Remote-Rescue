"""crr's entries in Claude Code's user settings (#170): the merge.

``crr hooks --install`` registers ``crr hook session-end`` as a ``SessionEnd``
command hook in the USER's ``~/.claude/settings.json``, and ``crr hook
notification`` as a ``Notification`` one (``EVENTS``). That file is theirs
and holds other things, including other tools' hooks on the same events, so
this module's whole job is to change crr's own entries and nothing else. It
works on the settings as parsed JSON and never touches a file: reading and
writing are ``crr.adapters.claude_settings``, and the two meet in
``crr.cli``. Every function here takes the event it is asked about and works
on that event's list alone.

``EVENTS`` is closed, and ``PermissionRequest`` is not in it and never will
be: a hook on that event can allow or deny a tool on the person's behalf,
and crr never decides a permission.

The shape is the documented one
(https://code.claude.com/docs/en/hooks.md#configuration, read 2027-01-01):
``hooks`` maps an event name to a list of matcher groups, and each group
holds a list of hook handlers::

    {"hooks": {"SessionEnd": [{"hooks": [
        {"type": "command", "command": "/path/crr hook session-end ..."}]}]}}

crr's group has no ``matcher``, so the hook runs for every reason and the
decision stays in crr (``crr.core.session_end``) instead of being frozen
into the owner's file. It has no ``timeout`` either: SessionEnd hooks share a
1.5 second budget, and a per-hook ``timeout`` raises that budget for the
whole event, which would let crr hold up Claude Code's exit.

The ``Notification`` group has no ``matcher`` either, so crr hears every
notification type and ``crr.core.attention`` decides which mean "waiting on
you". Its handler carries ``"async": true`` (documented as "run it in the
background without blocking Claude"), because the command may make one
outbound request (``crr notify``), and a ``timeout`` so a request that
hangs is stopped.

crr's handler is recognised by how its command ENDS: the event's subcommand
followed by a marker argument that only this installer writes. Uninstall
removes every handler that ends that way and nothing that does not.
"""

from __future__ import annotations

import copy
import os
import re
import shlex
from typing import Any, NamedTuple

SESSION_END = "SessionEnd"
NOTIFICATION = "Notification"
# Every event crr installs a hook on, in the order `crr hooks` reports them.
EVENTS = (SESSION_END, NOTIFICATION)
# The event every function here means when it is not told one (#170's API).
EVENT = SESSION_END

# Seconds Claude Code lets the Notification handler run. The command writes
# one small file and may make one HTTP request whose own limit
# (`notify_timeout_seconds`) is capped below this in config.BOUNDS.
NOTIFICATION_TIMEOUT_SECONDS = 30

# Bumped when the entry crr writes changes shape. The number is not compared:
# an entry is current when it equals the one this build would write.
MARKER_VERSION = 1


class _Entry(NamedTuple):
    tail: str                          # how crr's command for the event ends
    extra: tuple[tuple[str, Any], ...]  # handler properties beside type/command
    owned: "re.Pattern[str]"


def _entry(subcommand: str, *extra: tuple[str, Any]) -> _Entry:
    tail = f"hook {subcommand} --installed-by=crr-hooks/"
    # Something in front (the program), then the subcommand and the marker,
    # then the end of the command. A pipe, a redirect or another argument
    # after the marker makes it somebody's own command, not crr's.
    return _Entry(tail, extra, re.compile(r"\S\s+" + re.escape(tail) + r"\d+\s*\Z"))


_ENTRIES = {
    SESSION_END: _entry("session-end"),
    NOTIFICATION: _entry("notification", ("async", True),
                         ("timeout", NOTIFICATION_TIMEOUT_SECONDS)),
}
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_MATCH_ALL = ("", "*")


class ShapeError(ValueError):
    """The settings are valid JSON but not laid out as Claude Code documents,
    at a place crr would have to write through. Nothing is changed."""


class Status(NamedTuple):
    installed: bool               # at least one handler of crr's is there
    current: bool                 # exactly the entry this build would write
    commands: tuple[str, ...]     # the command of each handler of crr's found
    disabled: bool                # this same file sets disableAllHooks: true


def _absolute(path: str) -> bool:
    # ``sh`` runs the command, so a POSIX absolute path counts on any host
    # (ntpath stopped calling "/opt/crr" absolute in Python 3.13).
    return path.startswith("/") or os.path.isabs(path)


def _spec(event: str) -> _Entry:
    try:
        return _ENTRIES[event]
    except (KeyError, TypeError):
        raise ValueError(f"crr installs no hook on {event!r}") from None


def hook_command(crr_bin: str, event: str = EVENT) -> str:
    """The shell command Claude Code runs. ``crr_bin`` is quoted for ``sh``,
    which is what runs a command hook that has no ``args``. It must be
    absolute: a bare name would be looked up on whatever PATH the hook gets."""
    spec = _spec(event)
    if not isinstance(crr_bin, str) or not _absolute(crr_bin) or _CONTROL.search(crr_bin):
        raise ValueError("the crr path for a hook must be absolute, with no control characters")
    return f"{shlex.quote(crr_bin)} {spec.tail}{MARKER_VERSION}"


def command_bin(command: Any) -> str | None:
    """The absolute program a hook command runs, or None if it has none that
    can be read: what ``hook_command`` quoted, read back."""
    if not isinstance(command, str):
        return None
    try:
        words = shlex.split(command)
    except ValueError:
        return None
    return words[0] if words and _absolute(words[0]) else None


def hook_group(crr_bin: str, event: str = EVENT) -> dict[str, Any]:
    """The matcher group crr adds under ``hooks.<event>``."""
    handler = {"type": "command", "command": hook_command(crr_bin, event)}
    handler.update(_spec(event).extra)
    return {"hooks": [handler]}


def _is_ours(handler: Any, event: str) -> bool:
    return (isinstance(handler, dict)
            and handler.get("type") == "command"
            and isinstance(handler.get("command"), str)
            and _ENTRIES[event].owned.search(handler["command"]) is not None)


def _event_groups(settings: Any, event: str) -> list[Any] | None:
    """The ``hooks.<event>`` list (None when there is none), after checking
    the two containers on the way to it."""
    _spec(event)
    if not isinstance(settings, dict):
        raise ShapeError("the settings are not a JSON object")
    if "hooks" not in settings:
        return None
    hooks = settings["hooks"]
    if not isinstance(hooks, dict):
        raise ShapeError(f"\"hooks\" is not an object (it is {_kind(hooks)})")
    if event not in hooks:
        return None
    groups = hooks[event]
    if not isinstance(groups, list):
        raise ShapeError(f"\"hooks.{event}\" is not a list (it is {_kind(groups)})")
    return groups


def _kind(value: Any) -> str:
    return {type(None): "null", bool: "a boolean", str: "a string", list: "a list",
            dict: "an object"}.get(type(value), "a number")


def _ours_in(groups: list[Any] | None, event: str) -> list[tuple[dict, dict]]:
    """Each ``(group, handler)`` of crr's. Anything not shaped like a group
    or a handler is skipped, and so never altered."""
    found = []
    for group in groups or ():
        if isinstance(group, dict) and isinstance(group.get("hooks"), list):
            found.extend((group, h) for h in group["hooks"] if _is_ours(h, event))
    return found


def owned_commands(settings: Any, event: str = EVENT) -> tuple[str, ...]:
    """The command of each handler of crr's on ``event`` in ``settings``, in
    file order. ``ShapeError`` when that cannot be told."""
    return tuple(h["command"] for _g, h in _ours_in(_event_groups(settings, event), event))


def status(settings: Any, crr_bin: str, event: str = EVENT) -> Status:
    """Is crr's hook on ``event`` in these settings, and is it the one this
    build writes? ``ShapeError`` when that cannot be told."""
    ours = _ours_in(_event_groups(settings, event), event)
    wanted = hook_group(crr_bin, event)
    current = False
    if len(ours) == 1:
        group = ours[0][0]
        rest = {k: v for k, v in group.items() if k != "matcher"}
        current = rest == wanted and group.get("matcher", "") in _MATCH_ALL
    return Status(bool(ours), current, tuple(h["command"] for _g, h in ours),
                  settings.get("disableAllHooks") is True)


def _strip(settings: dict[str, Any], event: str) -> int:
    """Remove crr's handlers on ``event`` from ``settings`` in place; returns
    how many. A group is dropped only if that emptied it. The event list and
    the ``hooks`` object are left standing, even empty."""
    groups = _event_groups(settings, event)
    removed = 0
    kept = []
    for group in groups or ():
        if isinstance(group, dict) and isinstance(group.get("hooks"), list):
            others = [h for h in group["hooks"] if not _is_ours(h, event)]
            gone = len(group["hooks"]) - len(others)
            if gone:
                removed += gone
                if not others:
                    continue
                group["hooks"] = others
        kept.append(group)
    if removed:
        settings["hooks"][event] = kept
    return removed


def uninstall(settings: Any, event: str = EVENT) -> tuple[dict[str, Any], int]:
    """``(settings without crr's handlers on ``event``, how many were
    removed)``. The input is not modified.

    A group is dropped only if removing crr's handler emptied it, then the
    event list and the ``hooks`` object likewise: crr may have created them,
    and an empty one means what an absent one does.
    """
    _event_groups(settings, event)                # shape check, before copying
    new = copy.deepcopy(settings)
    removed = _strip(new, event)
    if removed:
        if not new["hooks"][event]:
            del new["hooks"][event]
        if not new["hooks"]:
            del new["hooks"]
    return new, removed


def install(settings: Any, crr_bin: str, event: str = EVENT) -> tuple[dict[str, Any], bool]:
    """``(settings with exactly one, current crr entry on ``event``, whether
    that is a change)``. The input is not modified.

    Already current: returned as it is. Otherwise every handler of crr's is
    taken out (an older crr's, a moved path's, a duplicate) and one fresh
    group is appended after whatever else is on the event. Keys keep their
    places; a ``hooks`` object or event list that was not there is added
    last.
    """
    current = status(settings, crr_bin, event).current
    new = copy.deepcopy(settings)
    if current:
        return new, False
    _strip(new, event)
    new.setdefault("hooks", {}).setdefault(event, []).append(hook_group(crr_bin, event))
    return new, True
