"""Read-only git adapter (implements crr.core.ports.GitReader).

Runs the ``git`` commands behind the dashboard's "what changed" view. What
is run is not decided here: ``crr.core.changes`` builds every argv (the
folder, the options that keep a repository's own configuration from
starting a program) and the environment. This module owns the process:

- **No shell, no terminal, no input.** The argv is executed directly, stdin
  is ``/dev/null``, and the process leads its own session, so it has no
  controlling terminal (git starts a pager only on a terminal).
- **A time limit that is enforced.** At the limit the whole process group
  (git and anything it started) is killed.
- **Bounded output.** stdout is kept up to ``max_bytes``; once git has
  written more than that it is stopped, not waited for. Only the last few
  kilobytes of stderr are kept.

Never raises.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import threading
import time
from typing import Sequence

from crr.core.changes import git_env
from crr.core.ports import GitRun

# How much of git's stderr is kept (the end of it). The core shows a far
# shorter, cleaned piece.
_TAIL_KEEP = 16 * 1024
# After git has exited or been killed, how long to wait for its pipes to
# drain. They end at once unless a process git left running holds them.
_DRAIN_SECONDS = 2.0
# How often a running git is checked for "wrote too much" and "out of time".
_POLL_SECONDS = 0.02


class SubprocessGitReader:
    def run(self, argv: Sequence[str], *, timeout: float, max_bytes: int) -> GitRun:
        git = shutil.which(argv[0])
        if git is None:
            return GitRun("no-git")
        try:
            proc = subprocess.Popen(
                [git, *argv[1:]],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=git_env(os.environ),
                # The folder is named in the argv (`-C`), never taken from
                # the service's own working directory.
                cwd="/",
                # Its own session: no controlling terminal, and one process
                # group to stop.
                start_new_session=True,
                close_fds=True,
            )
        except (OSError, ValueError):
            return GitRun("failed")

        out = bytearray()
        tail = bytearray()
        overflow = threading.Event()

        def read_stdout() -> None:
            try:
                while True:
                    chunk = proc.stdout.read1(65536)
                    if not chunk:
                        return
                    out.extend(chunk)
                    if len(out) > max_bytes:
                        overflow.set()
                        return
            except (OSError, ValueError):
                return

        def read_stderr() -> None:
            try:
                while True:
                    chunk = proc.stderr.read1(65536)
                    if not chunk:
                        return
                    tail.extend(chunk)
                    del tail[:-_TAIL_KEEP]
            except (OSError, ValueError):
                return

        readers = [threading.Thread(target=read_stdout, name="crr-git-stdout", daemon=True),
                   threading.Thread(target=read_stderr, name="crr-git-stderr", daemon=True)]
        for reader in readers:
            reader.start()

        deadline = time.monotonic() + max(0.0, timeout)
        status = None
        while status is None:
            try:
                status = "ok" if proc.wait(timeout=_POLL_SECONDS) == 0 else "failed"
            except subprocess.TimeoutExpired:
                if overflow.is_set():
                    status = "ok"            # it answered; there was only more of it
                elif time.monotonic() >= deadline:
                    status = "timeout"
                else:
                    continue
                self._kill_group(proc)
        for reader, pipe in zip(readers, (proc.stdout, proc.stderr)):
            reader.join(_DRAIN_SECONDS)
            if reader.is_alive():
                continue                  # still blocked in a read: leave its pipe to it
            try:
                pipe.close()
            except (OSError, ValueError):
                pass
        truncated = len(out) > max_bytes
        return GitRun(status, bytes(out[:max_bytes]), bytes(tail), truncated)

    @staticmethod
    def _kill_group(proc: subprocess.Popen) -> None:
        # git has not been reaped, so its pid (= the group id) is still its
        # own: this cannot reach any other process. SIGKILL: nothing in the
        # group can ignore it, and a read leaves nothing to clean up.
        try:
            if hasattr(os, "killpg"):
                os.killpg(proc.pid, signal.SIGKILL)
            else:                         # no process groups: git alone
                proc.kill()
        except (ProcessLookupError, PermissionError, OSError):
            pass
        proc.wait()
