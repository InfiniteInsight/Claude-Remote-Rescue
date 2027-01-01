"""Process-probe adapter (implements crr.core.ports.ProcessProbe).

``is_alive`` uses ``os.kill(pid, 0)`` — portable across Linux/macOS, no
subprocess. ``has_controlling_tty`` shells out to ``ps -o tty= -p <pid>``
per DESIGN.md (portable, avoids /proc so it also works on macOS), guarded
by an interop timeout that the composition root sources from config
(never a magic number here).

If the tty check cannot be determined (timeout, ps missing, error), it
returns False: we degrade toward ``ghost``/``crashed`` rather than
claiming a session is ``live`` on unknown evidence.
"""

from __future__ import annotations

import os
import signal
import subprocess
import time
from typing import Sequence

from crr.adapters import session_state
from crr.core import agents, contracts, process_identity
from crr.core.ports import ResumeProcess, RunningSessions

# tty strings that mean "no controlling terminal".
_NO_TTY = {"?", "??"}

# How often ``terminate_group`` looks whether the group it signalled is gone.
# It decides only how soon a kill that has already landed is noticed: the
# wait itself is ``close_grace_seconds``, which is the setting a user has a
# view on. A module constant, not a config key, like
# ``power_hold_linux._SPAWN_POLL_SECONDS`` and ``_proc.RELEASE_WAIT_SECONDS``:
# mechanical timing inside one adapter, with no policy to express (#42).
# Revisit if a second poll site appears, or if the grace gets short enough
# that a tenth of a second is a real part of it (tests/test_proc.py pins
# that it is not).
GROUP_EXIT_POLL_SECONDS = 0.1


def _tty_is_real(raw: str) -> bool:
    """True if a `ps -o tty=` value denotes a real controlling terminal."""
    value = raw.strip()
    return bool(value) and value not in _NO_TTY


def _parse_tty_pids(stdout: str) -> set[int]:
    """Parse ``ps -o tty=,pid=`` output into the set of pids with a real tty.

    Each line is ``<tty> <pid>`` (tty first, pid last); a pid is included
    only when its tty column denotes a real controlling terminal.
    """
    out: set[int] = set()
    for line in stdout.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        if _tty_is_real(parts[0]):
            try:
                out.add(int(parts[-1]))
            except ValueError:
                continue
    return out


# Windows liveness. `os.kill(pid, 0)` is NOT an existence check there:
# CPython routes anything that is not CTRL_C_EVENT/CTRL_BREAK_EVENT through
# TerminateProcess, so the probe kills what it was asked about. Measured on
# CI, not inferred — the child came back with exit 0xC0000142 after nothing
# but an is_alive() call ([#74]). For a tool whose whole job is rescuing
# sessions, a status read that ends them is the worst available bug, so
# Windows asks the kernel instead of signalling.
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259


def _windows_is_alive(pid: int) -> bool:
    """True while ``pid`` is running, without touching it.

    ``STILL_ACTIVE`` is ambiguous by Windows' own design: a process that
    exits with code 259 is indistinguishable from a running one. That is a
    documented wart of GetExitCodeProcess, not something introduced here,
    and the alternative (a wait-with-zero-timeout on the handle) needs
    SYNCHRONIZE rights this deliberately does not ask for. Erring toward
    "alive" also errs toward not reviving a session twice.
    """
    import ctypes  # Windows-only, and lazily — see locking.py / #70
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    # Without explicit restypes a 64-bit HANDLE truncates to int, which
    # leaks the handle and can still look truthy — a plausible wrong answer
    # is worse than an error.
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    k32.GetExitCodeProcess.restype = wintypes.BOOL
    k32.GetExitCodeProcess.argtypes = (wintypes.HANDLE,
                                       ctypes.POINTER(wintypes.DWORD))
    k32.CloseHandle.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = (wintypes.HANDLE,)

    handle = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return False  # gone, or never existed
    try:
        code = wintypes.DWORD()
        if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == _STILL_ACTIVE
    finally:
        k32.CloseHandle(handle)


class PsProcessProbe:
    def __init__(self, timeout_seconds: float) -> None:
        # Sourced from config (interop_timeout_seconds) by the caller.
        self._timeout = timeout_seconds

    def is_alive(self, pid: int) -> bool:
        if os.name == "nt":
            return _windows_is_alive(pid)
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True  # exists but we may not signal it — still alive
        return True

    def has_controlling_tty(self, pid: int) -> bool:
        try:
            result = subprocess.run(
                ["ps", "-o", "tty=", "-p", str(pid)],
                capture_output=True,
                text=True,
                timeout=self._timeout,
            )
        except (subprocess.TimeoutExpired, OSError):
            return False
        if result.returncode != 0:
            return False
        return _tty_is_real(result.stdout)

    def controlling_ttys(self, pids: Sequence[int]) -> set[int]:
        ids = [int(p) for p in pids]
        if not ids:
            return set()  # never `ps` with no -p (it would list every process)
        try:
            result = subprocess.run(
                ["ps", "-o", "tty=,pid=", "-p", ",".join(str(p) for p in ids)],
                capture_output=True,
                text=True,
                timeout=self._timeout,
            )
        except (subprocess.TimeoutExpired, OSError):
            return set()
        if result.returncode != 0:
            return set()
        return _parse_tty_pids(result.stdout)

    def claude_pids(self, shell_pids: Sequence[int]) -> dict[int, list[int]]:
        """Claude process pids per journaled pid, from ONE ``ps`` snapshot.

        The DETECTION question — "is a claude running under this journaled
        pid, and which one" — kept apart from ``ProcessController.
        claude_groups``, which answers the narrower SIGNALLING question
        "which groups may I kill". A claude that shares its launcher's group
        is running but must not be group-signalled; when detection borrowed
        the signalling answer it went blind to every such claude (#184).

        Batched because the reachability detector needs it for every card on
        every 5s poll; one ``ps -A`` per card would cost the dashboard ~204
        forks a minute, forever.

        It lives on the read-only probe deliberately: the status path must
        not be handed ``terminate_group`` just to answer a question about
        pids (see ``ports.ProcessController``'s docstring on the split).
        Same degrade-to-empty policy as every other probe here — an
        inconclusive ``ps`` yields ``{}``, which the caller reads as
        "unknown", never as a confirmed mismatch.
        """
        ids = [int(p) for p in shell_pids]
        if not ids:
            return {}
        try:
            result = subprocess.run(
                _ps_snapshot_argv(),
                capture_output=True, text=True, timeout=self._timeout,
            )
        except (subprocess.SubprocessError, OSError):
            return {}
        if result.returncode != 0:
            return {}
        rows = _parse_ps_rows(result.stdout)
        return {pid: _child_claude_pids(rows, pid) for pid in ids}

    def agent_pids(self, shell_pids: Sequence[int], kind: str) -> dict[int, list[int]]:
        """``claude_pids`` for any agent (#146): the pids of the ``kind``
        processes under each journaled pid, from ONE ``ps`` snapshot.

        The match is ``agents.is_command`` over the whole command line, so a
        qwen that runs as ``node /path/qwen`` is found and a claude never
        is. Same degrade policy: an inconclusive ``ps`` yields ``{}``.
        """
        ids = [int(p) for p in shell_pids]
        if not ids:
            return {}
        rows = _full_rows(self._timeout)
        if rows is None:
            return {}
        return {pid: _agent_child_pids(rows, pid, kind) for pid in ids}


def _ps_snapshot_argv() -> list[str]:
    # -A all processes; bare `=` headers -> no header line. args last so the
    # first three columns parse as ints and the remainder is the command line.
    #
    # -ww (#179): no width limit. ps otherwise cuts each line at the screen
    # width it assumes, and the end of the line is what is read here: the
    # basename of a claude started by a long absolute path, and the sid after
    # --resume. procps-ng leaves a pipe unlimited on its own but obeys COLUMNS
    # from the environment even then (measured on 4.0.4: COLUMNS=80 gave 80
    # characters, and -ww gave the whole line either way). The macOS ps
    # documents the same doubled flag; that side is not measured here.
    return ["ps", "-A", "-ww", "-o", "pid=,ppid=,pgid=,args="]


def _parse_ps_rows(stdout: str) -> list[tuple[int, int, int, str]]:
    rows: list[tuple[int, int, int, str]] = []
    for line in stdout.splitlines():
        parts = line.split(None, 3)
        if len(parts) < 4:
            continue
        try:
            pid, ppid, pgid = int(parts[0]), int(parts[1]), int(parts[2])
        except ValueError:
            continue
        argv0 = parts[3].split(None, 1)[0] if parts[3].strip() else ""
        rows.append((pid, ppid, pgid, argv0))
    return rows


def _is_claude_argv0(argv0: str) -> bool:
    """argv0 basename starts with 'claude' (claude, claude-fake, /path/claude).

    Scoped by ancestry (direct child of the journaled shell) — this is the
    claude-selection the port name promises, NOT a global cmdline pattern
    kill ([lesson: kill-by-ancestry] still holds).
    """
    base = argv0.rsplit("/", 1)[-1].lstrip("-")  # login shells prefix '-'
    return base.startswith("claude")


# How a claude command line names its conversation. `--session-id` is the
# shims' fresh launch; the others resume one.
_SID_FLAGS = ("--resume", "-r", "--session-id")


def _named_session_id(tokens: Sequence[str]) -> str | None:
    """The conversation a claude argv names, in either ``--flag value`` or
    ``--flag=value`` form. None for a plain launch, a ``--continue``, or the
    bare ``--resume`` picker, whose next token is just another flag.
    """
    for i, token in enumerate(tokens):
        flag, equals, value = token.partition("=")
        if flag not in _SID_FLAGS:
            continue
        if not equals:
            value = tokens[i + 1] if i + 1 < len(tokens) else ""
        if value and not value.startswith("-"):
            return value
    return None


def _parse_ps_rows_full_args(stdout: str) -> list[tuple[int, int, int, str]]:
    """Same row shape as ``_parse_ps_rows`` (pid, ppid, pgid) but keeps the
    FULL args string as the fourth field instead of truncating it to argv0.

    ``_parse_ps_rows`` deliberately keeps only argv0 (all ``claude_groups``
    needs) — do not change that; ``find_resume_process`` instead needs the
    whole cmdline so it can find ``--resume <sid>`` as argv tokens further
    along the line, so this is a second, separate parser over the same
    ``ps -o pid=,ppid=,pgid=,args=`` snapshot shape.
    """
    rows: list[tuple[int, int, int, str]] = []
    for line in stdout.splitlines():
        parts = line.split(None, 3)
        if len(parts) < 4:
            continue
        try:
            pid, ppid, pgid = int(parts[0]), int(parts[1]), int(parts[2])
        except ValueError:
            continue
        rows.append((pid, ppid, pgid, parts[3]))
    return rows


def _proc_start_ticks(pid: int) -> str | None:
    """When ``pid`` started, as the kernel counts it, or None if unreadable.

    Field 22 of ``/proc/<pid>/stat``: clock ticks since boot. It is the value
    Claude Code writes into its state file as ``procStart`` (compared on a
    live 2.1.358 on Linux: file ``"84"``, this field ``84``), which is what
    makes it usable as a pid-reuse guard: the same pid with another start is
    another process.

    ``/proc`` here and ``ps`` everywhere else in this module, deliberately.
    This is an extra check where it is available, not a portable probe: on
    macOS there is no ``/proc``, this returns None, and the caller falls back
    to the command check. A zombie is None too. It has exited, and its start
    time would otherwise confirm it as running.
    """
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii", errors="replace") as fh:
            raw = fh.read()
    except OSError:
        return None
    # The command name sits in parentheses and may itself contain spaces and
    # parentheses, so count fields from the LAST ")": state is the first.
    fields = raw.rsplit(")", 1)[-1].split()
    if len(fields) < 20 or fields[0] == "Z":
        return None
    return fields[19]


def _child_groups(
    rows: list[tuple[int, int, int, str]], shell_pid: int,
    include_shell_group: bool = False,
) -> list[int]:
    shell_pgid = next((pgid for pid, _ppid, pgid, _a in rows if pid == shell_pid), None)
    if shell_pgid is None:
        return []
    # A revived session is journaled under the claude process itself, which
    # has no claude children — claude_groups() would find nothing and Kick
    # would signal nothing (#58). Measured live: claude_groups(2016) == [].
    # A journaled shell is never claude, so the usual path is untouched.
    self_argv0 = next((a for pid, _ppid, _pgid, a in rows if pid == shell_pid), "")
    if _is_claude_argv0(self_argv0):
        return [shell_pgid] if shell_pgid > 0 else []
    groups: list[int] = []
    own_group_has_claude = False
    for _pid, ppid, pgid, argv0 in rows:
        if not (ppid == shell_pid and pgid > 0 and _is_claude_argv0(argv0)):
            continue
        if pgid == shell_pgid:
            # A claude child sharing the journaled process's OWN group means
            # that process runs no job control — it is the reviver's `sh -c`
            # exit-hook wrapper [/exit revival 2026-08-24], never an interactive shell (which
            # always gives claude its own group). Signalling shell_pgid here
            # ends the whole throwaway pane, which is the kill target. It is
            # gated on include_shell_group so this can NEVER fire for a live
            # user shell: only kick on a tmux-parked entry opts in.
            own_group_has_claude = True
        elif pgid not in groups:
            groups.append(pgid)
    if include_shell_group and own_group_has_claude and shell_pgid not in groups:
        groups.append(shell_pgid)
    return groups


def _child_claude_pids(rows: list[tuple[int, int, int, str]], shell_pid: int) -> list[int]:
    """The claude processes running under ``shell_pid``, whatever their group.

    Same selection as ``_child_groups`` (ancestry plus the claude argv0
    basename, never a global pattern), but it returns pids and keeps a
    claude that shares the shell's own group. That claude is running; it is
    only unsafe to SIGNAL by group, which is ``_child_groups``' concern, not
    this one's (#184). A journaled pid that is itself claude (a revived
    session, #58) is its own answer.
    """
    shell = next((r for r in rows if r[0] == shell_pid), None)
    if shell is None:
        return []
    if _is_claude_argv0(shell[3]):
        return [shell_pid]
    return [pid for pid, ppid, _pgid, argv0 in rows
            if ppid == shell_pid and _is_claude_argv0(argv0)]


def _full_rows(timeout: float) -> list[tuple[int, int, int, str]] | None:
    """One ``ps`` snapshot with whole command lines, or None if inconclusive."""
    try:
        result = subprocess.run(
            _ps_snapshot_argv(),
            capture_output=True, text=True, timeout=timeout,
        )
    except (subprocess.SubprocessError, OSError):
        return None
    if result.returncode != 0:
        return None
    return _parse_ps_rows_full_args(result.stdout)


def _is_agent(kind: str, args: str) -> bool:
    return agents.is_command(kind, args.split())


def _agent_child_pids(rows: list[tuple[int, int, int, str]], shell_pid: int,
                      kind: str) -> list[int]:
    """``_child_claude_pids`` for any agent, over full-args rows (#146).

    Same selection by ancestry: the journaled pid itself when it IS the
    agent (a revived session), else its direct children that are. Which
    process "is the agent" is ``agents.is_command``'s rule, never a pattern
    looked for anywhere on a command line.
    """
    shell = next((r for r in rows if r[0] == shell_pid), None)
    if shell is None:
        return []
    if _is_agent(kind, shell[3]):
        return [shell_pid]
    return [pid for pid, ppid, _pgid, args in rows
            if ppid == shell_pid and _is_agent(kind, args)]


def _agent_child_groups(rows: list[tuple[int, int, int, str]], shell_pid: int, kind: str,
                        include_shell_group: bool = False) -> list[int]:
    """``_child_groups`` for any agent, over full-args rows (#146).

    The same three cases, and the same guard on the shell's own group: it is
    returned only when the caller opted in (a tmux-parked entry, whose pane
    process is the reviver's throwaway wrapper) AND an agent child shares it.
    """
    shell = next((r for r in rows if r[0] == shell_pid), None)
    if shell is None:
        return []
    shell_pgid = shell[2]
    if _is_agent(kind, shell[3]):
        return [shell_pgid] if shell_pgid > 0 else []
    groups: list[int] = []
    own_group_has_agent = False
    for _pid, ppid, pgid, args in rows:
        if not (ppid == shell_pid and pgid > 0 and _is_agent(kind, args)):
            continue
        if pgid == shell_pgid:
            own_group_has_agent = True
        elif pgid not in groups:
            groups.append(pgid)
    if include_shell_group and own_group_has_agent and shell_pgid not in groups:
        groups.append(shell_pgid)
    return groups


def parent_of(pid: int, timeout: float = 5.0) -> int | None:
    """The parent pid of ``pid`` via ``ps``, or None if unknown.

    Backs `crr whoami`'s walk up to the journaled shell. Portable (``ps``,
    not /proc, so it also works on macOS) and degrades to None on any probe
    failure — the walk then reports "not found" rather than guessing.
    """
    try:
        result = subprocess.run(
            ["ps", "-o", "ppid=", "-p", str(pid)],
            capture_output=True, text=True, timeout=timeout,
        )
    except (subprocess.SubprocessError, OSError):
        return None
    if result.returncode != 0:
        return None
    raw = result.stdout.strip()
    try:
        return int(raw)
    except ValueError:
        return None


def _group_states_cmd() -> list[str]:
    return ["ps", "-A", "-o", "pgid=,stat="]


def _group_has_a_runnable_member(pgid: int, timeout: float = 5.0) -> bool | None:
    """True if any process in ``pgid`` is not a zombie. None if ps can't say.

    ``ps`` rather than /proc so this holds on macOS too, matching the other
    probes in this module.
    """
    try:
        result = subprocess.run(
            _group_states_cmd(), capture_output=True, text=True, timeout=timeout,
        )
    except (subprocess.SubprocessError, OSError):
        return None
    if result.returncode != 0:
        return None
    for line in result.stdout.splitlines():
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        try:
            row_pgid = int(parts[0])
        except ValueError:
            continue
        if row_pgid == pgid and not parts[1].strip().startswith("Z"):
            return True
    return False


def _group_alive(pgid: int) -> bool:
    """Does this group still contain a process that can RUN?

    A zombie has exited and is only waiting to be reaped: it cannot run, and
    it cannot be killed. ``killpg(pgid, 0)`` succeeds for one anyway, so this
    used to report a fully-dead group as alive for the whole grace window —
    and ``terminate_group`` then escalated to SIGKILL every time. Linux
    tolerates that against a zombie-only group; macOS returns EPERM, which
    surfaced as `kick`/`close` reporting "failed to signal" for a kill that
    had landed (#65).

    The killpg probe stays as the cheap first answer: ProcessLookupError is
    a definitive "nothing there" with no subprocess. Only when something
    exists is ps consulted to ask whether any of it can still run — and an
    unreadable ps is treated as alive, since "could not tell" must not be
    read as "safe to stop waiting".
    """
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # NOT "exists but not ours" — measured on macOS CI, killpg(pgid, 0)
        # returns EPERM for a group whose only member is a zombie
        # (rows-for-pgid=[' 3391 Z<  '], ps rc=0). Returning True here
        # short-circuited the ps check entirely, which is why the zombie fix
        # worked on Linux and changed nothing on macOS (#65). Fall through
        # and let ps answer: a genuinely foreign LIVE group still reads
        # alive, because ps will show a non-zombie member.
        pass
    runnable = _group_has_a_runnable_member(pgid)
    return True if runnable is None else runnable


class PsProcessController:
    def __init__(self, timeout_seconds: float, *, pid_files=None, proc_start=None) -> None:
        self._timeout = timeout_seconds
        # Claude Code's state files and the live start-time reading, for
        # ``running_sessions`` (#160). Injectable so tests need neither a
        # home directory nor a /proc.
        self._pid_files = pid_files or session_state.read_pid_files
        self._proc_start = proc_start or _proc_start_ticks

    def claude_groups(self, shell_pid: int, *, include_shell_group: bool = False) -> list[int]:
        try:
            result = subprocess.run(
                _ps_snapshot_argv(),
                capture_output=True, text=True, timeout=self._timeout,
            )
        except (subprocess.SubprocessError, OSError):
            return []
        if result.returncode != 0:
            return []
        return _child_groups(
            _parse_ps_rows(result.stdout), shell_pid,
            include_shell_group=include_shell_group,
        )

    def agent_groups(self, shell_pid: int, kind: str, *,
                     include_shell_group: bool = False) -> list[int]:
        """``claude_groups`` for any agent (#146): the process groups of the
        ``kind`` processes under ``shell_pid``.

        Claude is answered by ``claude_groups`` itself, so nothing about
        signalling a claude changes. Any other agent is matched by
        ``agents.is_command`` over the whole command line, and a claude
        under the same shell is never in the answer. An agent crr does not
        know, or an inconclusive ``ps``, is ``[]``: nothing to signal.
        """
        if kind == agents.CLAUDE:
            return self.claude_groups(shell_pid, include_shell_group=include_shell_group)
        rows = _full_rows(self._timeout)
        if rows is None:
            return []
        return _agent_child_groups(rows, shell_pid, kind,
                                   include_shell_group=include_shell_group)

    def agent_running_sids(self, kind: str) -> set[str]:
        """Every session id a live ``kind`` process names on its command
        line (#146), from one ``ps`` snapshot.

        Command lines only: the id after ``--resume``, ``-r`` or
        ``--session-id``, and only when it has the shape of a session id (a
        qwen ``--resume`` value that is not one is a title search). A
        session started without an id is not seen. Inconclusive is an empty
        set, as for ``running_sessions``.
        """
        rows = _full_rows(self._timeout)
        if rows is None:
            return set()
        sids: set[str] = set()
        for _pid, _ppid, _pgid, args in rows:
            tokens = args.split()
            if not agents.is_command(kind, tokens):
                continue
            sid = _named_session_id(tokens)
            if sid and contracts.valid_session_id(sid):
                sids.add(sid)
        return sids

    def find_resume_process(self, session_id: str) -> ResumeProcess | None:
        """Locate a live claude running ``session_id`` (`crr adopt
        --takeover`'s live-process resolver).

        One ``ps`` snapshot, matched on the FULL argv (via
        ``_parse_ps_rows_full_args`` — ``_parse_ps_rows`` truncates to
        argv0 for ``claude_groups``'s ancestry selector and must stay that
        way, so this is a separate parse of the same snapshot). A row
        matches when its argv0 basename starts with ``claude``
        (``_is_claude_argv0``, reused) AND its args, split on whitespace,
        name ``session_id`` (``_named_session_id``) as a WHOLE value — never
        a substring check, so a row carrying a sid that is merely a prefix
        (or superstring) of ``session_id`` cannot false-hit.

        This sid-scoped ``--resume <UUID>`` match is a DIFFERENT
        specificity class from the broad ``_is_claude_argv0``-only
        ancestry selector the kill-by-ancestry lesson warns against
        (``_child_groups``/``claude_groups``): matching a specific UUID
        identifies one conversation, not "any process that looks like
        claude". It is still not trusted alone — the caller (cli)
        additionally re-checks that crr doesn't run the sid immediately before
        killing (closing the resolve-to-kill race) and signals by the
        returned ``pgid``, never by re-running this argv pattern at kill
        time.

        Command lines only. A conversation that only a state file names
        (``running_sessions().stated``, #160) is NOT found, on purpose: this
        result is what gets killed.

        Returns the first match's ``(pid, ppid, pgid)``; ``None`` if no
        row matches, if ``ps`` exits non-zero, or if the subprocess call
        itself fails (mirrors ``claude_groups``'s degrade-to-empty policy —
        an inconclusive probe must never be read as "found").
        """
        try:
            result = subprocess.run(
                _ps_snapshot_argv(),
                capture_output=True, text=True, timeout=self._timeout,
            )
        except (subprocess.SubprocessError, OSError):
            return None
        if result.returncode != 0:
            return None
        for pid, ppid, pgid, args in _parse_ps_rows_full_args(result.stdout):
            tokens = args.split()
            if not tokens or not _is_claude_argv0(tokens[0]):
                continue
            if _named_session_id(tokens) == session_id:
                return ResumeProcess(pid, ppid, pgid)
        return None

    def running_sessions(self) -> RunningSessions:
        """Every conversation a live claude is running, from ONE ``ps``
        snapshot and one read of Claude Code's state files.

        The batch counterpart to ``find_resume_process`` (and the direct
        parallel to ``controlling_ttys``): one snapshot answers "is this
        conversation already running?" for a whole page of discoverable rows,
        instead of one snapshot per row. The dashboard uses it to warn that
        a conversation is still live. The revive sweep uses it to leave those
        conversations alone (#153).

        Two sources, kept apart in the result:

        - ``named``: the session id on a claude command line.
        - ``stated`` (#160): the ``sessionId`` in a state file whose pid is
          CONFIRMED to still be the process that wrote it. Confirmed means
          the pid is in this snapshot and either its start time equals the
          one the file recorded, or there is no start time to compare and
          the process is claude. Dead, recycled and "could not tell" all
          leave the conversation out (``process_identity.still_the_writer``).

        Same degrade-to-empty policy as the other probes here: an
        inconclusive ``ps`` yields two empty sets (no warnings shown, and a
        sweep revives as if nothing were running) rather than a fabricated
        answer. The files are not consulted without a process table to
        check them against. The adopt path's own competing-resume
        disclosure remains the backstop.
        """
        nothing = RunningSessions(frozenset(), frozenset())
        try:
            result = subprocess.run(
                _ps_snapshot_argv(),
                capture_output=True, text=True, timeout=self._timeout,
            )
        except (subprocess.SubprocessError, OSError):
            return nothing
        if result.returncode != 0:
            return nothing
        named: set[str] = set()
        claude_by_pid: dict[int, bool] = {}
        for pid, _ppid, _pgid, args in _parse_ps_rows_full_args(result.stdout):
            tokens = args.split()
            is_claude = bool(tokens) and _is_claude_argv0(tokens[0])
            claude_by_pid[pid] = is_claude
            if not is_claude:
                continue
            sid = _named_session_id(tokens)
            if sid:
                named.add(sid)
        stated: set[str] = set()
        for state in self._pid_files():
            if state.session_id in stated:
                continue
            alive = state.pid in claude_by_pid
            # Read the live start only where it can settle something.
            live_start = (self._proc_start(state.pid)
                          if alive and state.proc_start else None)
            if process_identity.still_the_writer(
                in_process_table=alive,
                recorded_start=state.proc_start,
                live_start=live_start,
                looks_like_claude=claude_by_pid.get(state.pid, False),
            ) is True:
                stated.add(state.session_id)
        return RunningSessions(frozenset(named), frozenset(stated))

    def resume_session_ids(self) -> set[str]:
        """Every session id a live claude is running, as a plain set
        (``running_sessions().sids``). See the port for the name."""
        return set(self.running_sessions().sids)

    def terminate_group(self, pgid: int, grace_seconds: float) -> None:
        os.killpg(pgid, signal.SIGTERM)  # raises OSError if undeliverable
        deadline = time.monotonic() + grace_seconds
        while time.monotonic() < deadline:
            if not _group_alive(pgid):
                return
            time.sleep(GROUP_EXIT_POLL_SECONDS)
        if _group_alive(pgid):
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass  # it died in the race between the check and the kill
            except PermissionError:
                # Not a permission problem: the SIGTERM above proved this
                # group is ours. macOS returns EPERM for a group whose only
                # remaining members are zombies — exited, unreaped, and
                # unkillable — where Linux quietly succeeds (#65). Treating
                # it as a failed kill made `crr kick`/`close` report "failed
                # to signal" on macOS for a kill that had already landed.
                pass
