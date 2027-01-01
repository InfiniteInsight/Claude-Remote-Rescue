"""Folder-trust adapter (implements crr.core.ports.FolderTrust).

Claude Code shows a "do you trust this folder?" dialog in an interactive
session started somewhere it has not been trusted in, and records an
acceptance as ``projects["<path>"].hasTrustDialogAccepted`` in its
``.claude.json`` (the field its permissions documentation names for
pre-accepting a folder). A session crr starts from the dashboard has nobody
at the pane to answer that dialog, so the picker reads this record to warn
before the tap.

READ-ONLY, deliberately. Whether a folder is trusted is the user's call;
crr reports the state and never writes this file.

Which record counts follows Claude Code's permissions documentation:

- Inside a git repository the trust is keyed on the repository ROOT and
  covers the whole repository, "apart from any git repository nested inside
  it, such as a submodule".
- Outside a repository it is keyed on the folder itself, and covers its
  subfolders "apart from a git repository nested inside it, such as a
  clone".

So a repository never inherits trust from a folder above it: a fresh clone
under an accepted ``~/projects`` gets its own dialog. How Claude Code finds
a repository root is not documented; this module uses the nearest folder,
going up, that holds a ``.git`` entry (a directory, or the file a submodule
or linked worktree has).

Tri-state and never raises:

- True  — the record accepts the folder's repository root, or, outside a
  repository, exactly this folder.
- False — the record is readable and covers the folder in neither way: its
  repository root is not accepted (whatever is accepted above it), or,
  outside a repository, neither it nor any parent is.
- None  — crr cannot tell: the record cannot be read (absent, corrupt, an
  unexpected shape); a ``.git`` marker could not be checked; outside a
  repository only a PARENT is accepted (the documentation says that covers
  a plain subfolder, and also that the dialog "appears again" when the
  subfolder carries its own allow rules, which crr does not read); or the
  record names a folder inside a repository whose root is not accepted.

The file sits next to the home directory by default and inside
``$CLAUDE_CONFIG_DIR`` when that is set (observed on Claude Code 2.1: a run
with the variable set wrote ``$CLAUDE_CONFIG_DIR/.claude.json``).
"""

from __future__ import annotations

import json
import os
import posixpath
from pathlib import Path

_FLAG = "hasTrustDialogAccepted"


def default_path(home: Path) -> Path:
    configured = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    if configured:
        return Path(configured) / ".claude.json"
    return home / ".claude.json"


class ClaudeFolderTrust:
    def __init__(self, path: Path) -> None:
        self._path = path

    def _projects(self) -> dict | None:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        projects = data.get("projects", {})
        return projects if isinstance(projects, dict) else None

    def trusted(self, path: str) -> bool | None:
        projects = self._projects()
        if projects is None:
            return None
        record = projects.get(path)
        if record is not None and not isinstance(record, dict):
            return None  # a shape this module does not understand
        found, root = _repository_root(path)
        if not found:
            return None
        if root is not None:
            if _accepted(projects, root):
                return True
            # The record names this folder, but not the root the trust is
            # keyed on: two readings, so claim neither.
            return None if _accepted(projects, path) else False
        if _accepted(projects, path):
            return True
        for parent in _parents(path):
            if _accepted(projects, parent):
                return None
        return False


def _accepted(projects: dict, path: str) -> bool:
    record = projects.get(path)
    return isinstance(record, dict) and record.get(_FLAG) is True


def _parents(path: str):
    parent = posixpath.dirname(path)
    while parent and parent != path:
        yield parent
        path, parent = parent, posixpath.dirname(parent)


def _repository_root(path: str) -> tuple[bool, str | None]:
    """``(True, root)`` for the nearest folder at or above ``path`` holding
    a ``.git`` entry, ``(True, None)`` when there is none, and
    ``(False, None)`` when a folder on the way could not be checked.

    ``lstat``, not ``exists``: a ``.git`` that is there but unreadable is
    still a marker, and an error other than "not there" is an unknown, never
    a "no"."""
    for folder in (path, *_parents(path)):
        try:
            os.lstat(posixpath.join(folder, ".git"))
        except (FileNotFoundError, NotADirectoryError):
            continue
        except (OSError, ValueError):
            return False, None
        return True, folder
    return True, None
