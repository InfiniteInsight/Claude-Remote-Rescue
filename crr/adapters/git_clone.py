"""Git-clone adapter (implements crr.core.ports.GitCloner).

Runs the one ``git clone`` behind the folder picker's "Clone". What is run
is not decided here: ``crr.core.clone`` validates the address, the name and
the parent, and builds the argv and the environment. This module owns the
process and the destination folder:

- **The destination is claimed first, with ``os.mkdir``.** That fails if
  anything at all is at the path (a folder, a file, a symlink), so a clone
  never lands in or over something that exists, and "this call created it"
  is a fact, recorded as the new directory's device and inode.
- **No shell, no terminal, no input.** The argv is executed directly, stdin
  is ``/dev/null``, and the process leads its own session, so it has no
  controlling terminal to ask a question on.
- **A time limit that is enforced.** At the limit the whole process group
  (git and the helpers it started: ``git-remote-https``, ``ssh``) is killed.
- **Nothing is left behind by a failure.** If the clone does not finish, the
  destination is removed, and only if it is still the very directory this
  call created (same device and inode). Anything else found at the path is
  left alone and reported.
- **Bounded output.** stdout is discarded and only the last few kilobytes of
  stderr are kept, however much a server sends.

Never raises.
"""

from __future__ import annotations

import os
import shutil
import signal
import stat
import subprocess
import threading
from typing import Sequence

from crr.core.clone import clone_env
from crr.core.ports import CloneRun

# How much of git's stderr is kept (the end of it). The core shows a far
# shorter, cleaned piece; this only has to be enough to hold that.
_TAIL_KEEP = 16 * 1024
# After git has exited, how long to wait for its stderr to drain. It ends at
# once unless a process git left running still holds the pipe.
_DRAIN_SECONDS = 2.0


def _remove_created(dest: str, made: os.stat_result) -> bool:
    """Remove ``dest`` if it is still the directory this call created.
    True when nothing of ours is left at the path."""
    try:
        now = os.lstat(dest)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    if not stat.S_ISDIR(now.st_mode) or (now.st_dev, now.st_ino) != (made.st_dev, made.st_ino):
        return False                      # not the folder we made: leave it alone
    shutil.rmtree(dest, ignore_errors=True)
    return not os.path.lexists(dest)


class SubprocessGitCloner:
    def available(self) -> bool:
        return shutil.which("git") is not None

    def clone(self, argv: Sequence[str], dest: str, *, timeout: float) -> CloneRun:
        git = shutil.which(argv[0])
        if git is None:
            return CloneRun("no-git")
        try:
            os.mkdir(dest)
        except FileExistsError:
            return CloneRun("exists")
        except (FileNotFoundError, NotADirectoryError):
            return CloneRun("missing")
        except PermissionError:
            return CloneRun("denied")
        except (OSError, ValueError):
            return CloneRun("failed")
        try:
            made = os.lstat(dest)
        except OSError:
            return CloneRun("failed", removed=False)

        status, tail = self._run([git, *argv[1:]], timeout)
        if status == "cloned":
            return CloneRun("cloned", tail)
        return CloneRun(status, tail, _remove_created(dest, made))

    @staticmethod
    def _run(cmd: list[str], timeout: float) -> tuple[str, bytes]:
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                env=clone_env(os.environ),
                # Not inside any repository, whatever the service's own
                # working directory is. The destination is absolute.
                cwd="/",
                # Its own session: no controlling terminal, and one process
                # group to stop at the time limit.
                start_new_session=True,
                close_fds=True,
            )
        except (OSError, ValueError):
            return "failed", b""

        tail = bytearray()

        def drain() -> None:
            try:
                while True:
                    chunk = proc.stderr.read1(65536)
                    if not chunk:
                        return
                    tail.extend(chunk)
                    del tail[:-_TAIL_KEEP]
            except (OSError, ValueError):
                return

        reader = threading.Thread(target=drain, name="crr-clone-stderr", daemon=True)
        reader.start()
        try:
            status = "cloned" if proc.wait(timeout=timeout) == 0 else "failed"
        except subprocess.TimeoutExpired:
            status = "timeout"
            # git has not been reaped, so its pid (= the group id) is still
            # its own: this cannot reach any other process. SIGKILL, not
            # SIGTERM: nothing in the group can ignore it, and the
            # destination is removed by the caller, not by git.
            try:
                if hasattr(os, "killpg"):
                    os.killpg(proc.pid, signal.SIGKILL)
                else:                     # no process groups: git alone
                    proc.kill()
            except (ProcessLookupError, PermissionError, OSError):
                pass
            proc.wait()
        reader.join(_DRAIN_SECONDS)
        return status, bytes(tail)
