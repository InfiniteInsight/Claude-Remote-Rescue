"""Upload-saver adapter (implements crr.core.ports.UploadSaver).

The filesystem write behind the dashboard's "send a file": one new file in
the uploads directory of a session's folder. Which folder, and what the
file may be called, is not decided here: ``crr.core.upload`` takes the
folder from the journal and cleans the name. This module owns how the bytes
reach the disk, and is written so that nothing already on the disk can
steer them somewhere else:

- **Directory handles, not paths.** The session's folder is opened once;
  the uploads directory is created and opened relative to that handle, and
  the file is created relative to the uploads directory's handle. A path
  swapped for a symlink after a check cannot redirect the write, because
  after the first open no path is looked up from the root again.
- **The uploads directory must be a real directory.** It is opened with
  ``O_NOFOLLOW``; a symlink there, even a dangling one, or a file, is a
  refusal. When this call creates it, it is ``0700`` and gets a
  ``.gitignore`` containing ``*`` so a session's ``git add -A`` does not
  pick uploads up. A directory that already exists is used as it is.
- **The file is created exclusively** (``O_CREAT | O_EXCL | O_NOFOLLOW``),
  mode ``0600``. ``O_EXCL`` fails on anything at that name, a symlink
  included, so nothing is overwritten and no link is followed; the next
  name offered is tried instead.
- **No partial file.** If the write fails or stops short, the file this
  call created is removed (by name, relative to the same handle).

Never raises: each failure is one word, and the OS error text stays here.
"""

from __future__ import annotations

import errno
import os
import stat
from typing import Iterable

from crr.core.ports import UploadRun

_GITIGNORE = b"*\n"
_FULL = (errno.ENOSPC, errno.EDQUOT)
# What opening a symlink with O_NOFOLLOW | O_DIRECTORY gives, by platform.
_NOT_A_REAL_DIR = (errno.ELOOP, errno.ENOTDIR, errno.EMLINK)


def _status(exc: OSError) -> str:
    if isinstance(exc, PermissionError):
        return "denied"
    return "full" if exc.errno in _FULL else "failed"


def _plain_component(name: object) -> bool:
    """One file name, and nothing that is a path. The core only offers
    cleaned names; this is the adapter refusing to depend on that."""
    return (isinstance(name, str) and 0 < len(name) <= 255 and name not in (".", "..")
            and "/" not in name and "\0" not in name)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError(errno.EIO, "write made no progress")
        view = view[written:]


class OsUploadSaver:
    def save(self, folder: str, uploads_dir: str, names: Iterable[str],
             data: bytes) -> UploadRun:
        needed = (os.open, os.mkdir, os.unlink, os.rmdir)
        if not all(fn in os.supports_dir_fd for fn in needed) \
                or not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
            return UploadRun("unsupported")
        if not _plain_component(uploads_dir):
            return UploadRun("failed")
        cloexec = getattr(os, "O_CLOEXEC", 0)
        try:
            folder_fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | cloexec)
        except FileNotFoundError:
            return UploadRun("no-folder")
        except NotADirectoryError:
            return UploadRun("not-a-folder")
        except (OSError, ValueError) as exc:
            return UploadRun(_status(exc) if isinstance(exc, OSError) else "failed")
        try:
            uploads_fd, problem = self._open_uploads(folder_fd, uploads_dir, cloexec)
            if uploads_fd is None:
                return UploadRun(problem)
            try:
                return self._create(uploads_fd, names, data, cloexec)
            finally:
                os.close(uploads_fd)
        finally:
            os.close(folder_fd)

    @staticmethod
    def _open_uploads(folder_fd: int, uploads_dir: str, cloexec: int) -> tuple[int | None, str]:
        """``(handle, "")`` for the uploads directory, created if absent, or
        ``(None, why not)``."""
        created = False
        try:
            os.mkdir(uploads_dir, 0o700, dir_fd=folder_fd)
            created = True
        except FileExistsError:
            pass                          # whatever it is, the open below decides
        except OSError as exc:
            return None, _status(exc)
        try:
            fd = os.open(uploads_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | cloexec,
                         dir_fd=folder_fd)
        except OSError as exc:
            if exc.errno in _NOT_A_REAL_DIR:
                return None, "blocked"
            return None, _status(exc)
        try:
            if not stat.S_ISDIR(os.fstat(fd).st_mode):
                os.close(fd)
                return None, "blocked"
            if created:
                # Exactly 0700 whatever the umask, then the ignore file. A
                # directory without its ignore file is not left behind: a
                # session's `git add -A` would sweep the uploads up.
                os.fchmod(fd, 0o700)
                ignore = os.open(".gitignore",
                                 os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | cloexec,
                                 0o600, dir_fd=fd)
                try:
                    _write_all(ignore, _GITIGNORE)
                finally:
                    os.close(ignore)
        except OSError as exc:
            if created:
                for remove, name, where in ((os.unlink, ".gitignore", fd),
                                            (os.rmdir, uploads_dir, folder_fd)):
                    try:
                        remove(name, dir_fd=where)
                    except OSError:
                        pass
            try:
                os.close(fd)
            except OSError:
                pass
            return None, _status(exc)
        return fd, ""

    @staticmethod
    def _create(uploads_fd: int, names: Iterable[str], data: bytes, cloexec: int) -> UploadRun:
        tried = False
        for name in names:
            if not _plain_component(name):
                continue
            tried = True
            try:
                fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | cloexec,
                             0o600, dir_fd=uploads_fd)
            except FileExistsError:
                continue                  # taken (a symlink counts): try the next name
            except (OSError, ValueError) as exc:
                return UploadRun(_status(exc) if isinstance(exc, OSError) else "failed")
            try:
                try:
                    os.fchmod(fd, 0o600)  # exactly, whatever the umask
                    _write_all(fd, data)
                finally:
                    os.close(fd)
            except OSError as exc:
                # This call created `name` (O_EXCL), so it is ours to remove.
                try:
                    os.unlink(name, dir_fd=uploads_fd)
                except OSError:
                    pass
                return UploadRun(_status(exc))
            return UploadRun("saved", name)
        return UploadRun("taken" if tried else "failed")
