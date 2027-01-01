"""Directory-browser adapter (implements crr.core.ports.DirectoryBrowser).

The filesystem read behind the dashboard's "New session" folder picker.
Directories only — the picker chooses a working directory, it never opens a
file — and never raises: a path that is not there is ``"missing"``, one
that cannot be read is ``"denied"``, and a stat that fails for any other
reason is "unknown" (None), never a guessed yes or no.

No sorting, filtering or capping here: those are decisions, and decisions
live in ``crr.core.new_session``. This module only reports what the OS says.
"""

from __future__ import annotations

import os
import stat

from crr.core.ports import DirListing


class OsDirectoryBrowser:
    def is_dir(self, path: str) -> bool | None:
        """True only for a directory this process can enter.

        A directory without search permission is None, not True: tmux
        starts a pane somewhere else when ``-c`` names a directory it cannot
        enter, so "it exists" is not enough to start a session there.
        """
        try:
            mode = os.stat(path).st_mode
        except (FileNotFoundError, NotADirectoryError):
            return False
        except (OSError, ValueError):
            return None
        if not stat.S_ISDIR(mode):
            return False
        return True if os.access(path, os.X_OK) else None

    def subdirs(self, path: str) -> DirListing:
        """The names of ``path``'s subdirectories (symlinks to directories
        included, dangling symlinks and unreadable entries skipped)."""
        try:
            scan = os.scandir(path)
        except (FileNotFoundError, NotADirectoryError):
            return DirListing("missing", ())
        except (OSError, ValueError):
            return DirListing("denied", ())
        names: list[str] = []
        try:
            with scan:
                for entry in scan:
                    try:
                        if entry.is_dir():
                            names.append(entry.name)
                    except OSError:
                        continue  # one unreadable entry must not cost the listing
        except OSError:
            return DirListing("denied", ())
        return DirListing("ok", tuple(names))
