"""Windows Scheduled Task watcher (WSL host) — the Windows analogue of the
systemd/launchd adapters.

crr runs in WSL, so the watchdog is a Windows Scheduled Task that re-enters
the distro (``wsl.exe -e``) to run ``crr revive`` on an interval and ``crr
web`` at logon. Ported from ccresume's VBS-less hidden Scheduled Task (the
task runs windowless in the background — no console pops up).

Pure ``schtasks.exe`` command builders (data, not run): the composition root
prints them by default and only executes on explicit ``--install``.
schtasks' minimum interval is 1 minute, so a sub-minute watchdog interval is
rounded up (and that rounding is surfaced, not hidden).

UNVERIFIED from Linux CI: builders are unit-tested; the real schtasks
round-trip is author-verified on Windows (task #8).

One read-only probe does run here: ``crr_tasks_installed`` asks
``schtasks.exe /Query`` whether crr's tasks exist, for ``crr service`` (#161).

The task bakes no PATH, unlike the systemd unit and the launchd agent, and
``wsl.exe -e`` starts it from a fresh PATH in which ``claude`` can be the
Windows npm shim (#191). The PATH revivals should run with is kept beside
the journal instead, in ``revive_task_path.json``: ``record_revive_path``
at install, ``installed_revive_path`` on every revival,
``forget_revive_path`` at uninstall. The shape lives in
``crr.core.revive_path``. The task's command line is the same as before,
so a task installed by an older crr keeps working as it did.

The version stamp (audit F10, #46) goes in the task's Description.
``schtasks /Create`` has no switch for one, and the create commands above
are the ones checked on real Windows, so they stay as they are:
``stamp_task_command`` is a second, separate step that opens the task just
created through the Task Scheduler COM API, sets its Description and
registers the same definition back as an update. If it fails, the task is
as ``/Create`` left it, working and unstamped. ``task_stamps`` reads the
Description back from ``schtasks /Query /XML``. UNVERIFIED on Windows, like
the rest of this module, but for one opt-in test that runs it for real
(``CRR_TEST_REAL_SCHTASKS=1``, see ``tests/test_scheduled_task.py``).
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from pathlib import Path

from crr.core import artifact_stamp, revive_path
from crr.core.journal import write_json_atomic

REVIVE_TASK = "CRR Revive"
WEB_TASK = "CRR Web"


def _wsl_invocation(crr_bin: str, args: list[str], distro: str | None) -> str:
    """The /TR command string: re-enter WSL and run ``crr <args>``."""
    parts = ["wsl.exe"]
    if distro:
        parts += ["--distribution", distro]
    parts += ["-e", crr_bin, *args]
    return " ".join(parts)


def interval_minutes(interval_seconds: int) -> int:
    """schtasks granularity is whole minutes; round up, min 1."""
    return max(1, (interval_seconds + 59) // 60)


def create_revive_task_command(
    crr_bin: str, interval_seconds: int, distro: str | None = None
) -> list[str]:
    # NOTE (verify on the Windows/WSL hardware test): systemd needed
    # KillMode=process so its cgroup cleanup didn't reap the tmux the revive
    # spawns. Here `wsl.exe -e crr revive` runs the revive inside the distro
    # and exits; the detached tmux server should keep the distro (and itself)
    # alive. Confirm a revived session survives the task completing; if not,
    # the revive may need to nohup/setsid-detach the tmux from the wsl.exe
    # invocation's lifetime.
    tr = _wsl_invocation(crr_bin, ["revive"], distro)
    return [
        "schtasks.exe", "/Create", "/TN", REVIVE_TASK, "/TR", tr,
        "/SC", "MINUTE", "/MO", str(interval_minutes(interval_seconds)), "/F",
    ]


def create_web_task_command(
    crr_bin: str, port: int, distro: str | None = None
) -> list[str]:
    tr = _wsl_invocation(crr_bin, ["web", "--port", str(port)], distro)
    return ["schtasks.exe", "/Create", "/TN", WEB_TASK, "/TR", tr, "/SC", "ONLOGON", "/F"]


def query_task_command(name: str) -> list[str]:
    """Read-only: exits 0 when the task ``name`` exists."""
    return ["schtasks.exe", "/Query", "/TN", name]


def crr_tasks_installed(timeout: float) -> bool:
    """Is crr installed as Windows Scheduled Tasks (either of its two tasks)?

    Both queries share one ``timeout`` budget. No schtasks.exe, a failure or
    a timeout all mean "not found": this only decides how ``crr service``
    describes a host with no systemd units, and must never raise.
    """
    if shutil.which("schtasks.exe") is None:
        return False
    deadline = time.monotonic() + timeout
    for name in (REVIVE_TASK, WEB_TASK):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        try:
            r = subprocess.run(query_task_command(name), stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=remaining)
        except (subprocess.SubprocessError, OSError):
            return False
        if r.returncode == 0:
            return True
    return False


def delete_task_commands() -> list[list[str]]:
    return [
        ["schtasks.exe", "/Delete", "/TN", REVIVE_TASK, "/F"],
        ["schtasks.exe", "/Delete", "/TN", WEB_TASK, "/F"],
    ]


def record_revive_path(sd: Path, path_env: str | None, now: str) -> bool:
    """Store the usable dirs of ``path_env`` as the PATH this install's
    revivals run with (#191). False, writing nothing, when no entry is
    usable: an empty PATH must not replace a good one.

    Raises OSError when the file cannot be written; the install reports it.
    One writer (an install the owner runs by hand), so the shared atomic
    write with its fixed temp name is enough.
    """
    dirs = revive_path.dirs_from_path_env(path_env)
    if not dirs:
        return False
    write_json_atomic(Path(sd) / revive_path.TASK_FILENAME,
                      revive_path.task_store_document(dirs, now))
    return True


def installed_revive_path(sd: Path) -> str | None:
    """The PATH ``crr schtasks --install`` recorded for revivals, or None:
    never installed that way, installed before #191, or a file this build
    cannot use.

    The Scheduled Task twin of ``systemd.installed_revive_path``. It sits on
    every revival's path and never raises: every Exception is caught, as in
    ``interactive_path.read``, and the revival then runs on its caller's
    PATH.
    """
    try:
        raw = json.loads((Path(sd) / revive_path.TASK_FILENAME).read_text(encoding="utf-8"))
        return revive_path.path_from_task_store(raw)
    except Exception:
        return None


def forget_revive_path(sd: Path) -> None:
    """Remove the recorded PATH (uninstall). Quiet when there is none."""
    try:
        (Path(sd) / revive_path.TASK_FILENAME).unlink()
    except FileNotFoundError:
        pass


def _ps_literal(text: str) -> str:
    """``text`` as a PowerShell single-quoted string (no expansion inside)."""
    return "'" + text.replace("'", "''") + "'"


def stamp_task_command(name: str, description: str) -> list[str]:
    """One argv that sets the Description of the existing task ``name``.

    ``4`` is TASK_UPDATE: it changes a registered task and fails when there
    is none, so this can never create one. The definition registered is the
    one just read, with only the Description changed, under the logon type
    it already has. The root folder's backslash is spelled ``[char]92`` and the
    script holds no double quote, so nothing in it depends on how the
    arguments are quoted on the way to powershell.exe. ``Stop`` makes any
    error exit nonzero.
    """
    task = _ps_literal(name)
    script = (
        "$ErrorActionPreference = 'Stop'; "
        "$s = New-Object -ComObject Schedule.Service; "
        "$s.Connect(); "
        "$f = $s.GetFolder([string][char]92); "
        f"$t = $f.GetTask({task}); "
        "$d = $t.Definition; "
        f"$d.RegistrationInfo.Description = {_ps_literal(description)}; "
        f"$null = $f.RegisterTaskDefinition({task}, $d, 4, $null, $null, $d.Principal.LogonType)"
    )
    return ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script]


def stamp_task_commands(description: str) -> list[list[str]]:
    return [stamp_task_command(REVIVE_TASK, description),
            stamp_task_command(WEB_TASK, description)]


def query_task_xml_command(name: str) -> list[str]:
    """Read-only: prints the task's definition as XML, Description included.
    Unlike the ``/V`` listing, its element names are not translated."""
    return ["schtasks.exe", "/Query", "/TN", name, "/XML"]


def decode_schtasks_output(raw: bytes) -> str:
    """``schtasks /Query /XML`` output as text, whatever it was written in.

    The XML declares UTF-16, and schtasks writes that to a file but the
    console's OEM code page to a pipe. NUL bytes tell the two apart. The
    stamp is ASCII, so decoding the rest loosely loses nothing crr reads.
    """
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    if b"\x00" in raw:
        return raw.decode("utf-16-le", errors="replace")
    return raw.decode("utf-8", errors="replace")


def task_stamps(timeout: float) -> list[tuple[str, artifact_stamp.Stamp | None]] | None:
    """``(task name, stamp)`` for each of crr's tasks that exists (#46).

    The stamp is None for a task with no stamp in its definition: created
    before #46, or the stamp step failed. A task schtasks does not find is
    left out. The whole answer is None when schtasks.exe could not be asked
    (a timeout, interop off): that is "unknown", not "no tasks". A host with
    no schtasks.exe has no Scheduled Tasks: ``[]``. Both queries share one
    ``timeout`` budget. Never raises.
    """
    if shutil.which("schtasks.exe") is None:
        return []
    deadline = time.monotonic() + timeout
    found = []
    for name in (REVIVE_TASK, WEB_TASK):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        try:
            r = subprocess.run(query_task_xml_command(name), stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, timeout=remaining)
        except (subprocess.SubprocessError, OSError):
            return None
        if r.returncode == 0:
            found.append((name, artifact_stamp.parse(decode_schtasks_output(r.stdout or b""))))
    return found
