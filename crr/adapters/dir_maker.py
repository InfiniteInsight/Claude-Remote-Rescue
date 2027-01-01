"""Directory-maker adapter (implements crr.core.ports.DirectoryMaker).

The one filesystem WRITE behind the dashboard's "New session" picker: make a
single new directory. Kept apart from ``dir_browser`` so that module stays
what it says it is, a read.

``os.mkdir`` and nothing else: it creates exactly one directory, never a
missing parent, and it fails if ANYTHING is already at the path (a file, a
directory, a symlink, even a dangling one), so it cannot overwrite and
cannot be steered through a link. The mode is the process's umask applied to
0o777, which is what ``mkdir`` in the user's shell gives. Never raises: each
failure is one of four words, and the OS error text stays here.

Which path may be created is not decided here: ``crr.core.new_session``
validates the parent and the name before it calls this.
"""

from __future__ import annotations

import os


class OsDirectoryMaker:
    def make_dir(self, path: str) -> str:
        try:
            os.mkdir(path)
        except FileExistsError:
            return "exists"
        except (FileNotFoundError, NotADirectoryError):
            return "missing"
        except PermissionError:
            return "denied"
        except (OSError, ValueError):
            return "failed"
        return "created"
