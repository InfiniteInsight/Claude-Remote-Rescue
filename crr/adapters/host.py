"""Host/platform predicates that need I/O (so they can't live in pure core).

``is_wsl`` is a host fact, not a terminal or diagnostics concern — both the
tab-spawn selection and the diagnostics-source dispatch consult it, so it
lives here rather than inside one feature adapter.
"""

from __future__ import annotations

import os
from pathlib import PurePosixPath

from crr.core import contracts

try:
    import pwd
except ImportError:  # native Windows
    pwd = None


def is_wsl(proc_version_path: str = "/proc/version") -> bool:
    """True if this Linux userland is WSL (``/proc/version`` names microsoft)."""
    try:
        with open(proc_version_path, "r", encoding="utf-8", errors="replace") as fh:
            return "microsoft" in fh.read().lower()
    except OSError:
        return False


def systemd_booted(run_dir: str = "/run/systemd/system") -> bool:
    """True if systemd is PID 1 here: sd_booted(3)'s test, the directory
    systemd creates at boot. A WSL distro without ``systemd=true`` in
    /etc/wsl.conf has none, and no system unit there ever runs."""
    return os.path.isdir(run_dir)


def login_shell() -> str:
    """The user's login shell, as a journal ``shell`` value.

    Read from the passwd entry rather than ``$SHELL``, which describes
    whatever started crr: a service, or a tool running its own shell. Adopted
    sessions need this because they have no registration to read a shell from
    (#152). Falls back to ``"bash"``, as ``ops.tracked_resume_argv`` does, for
    a shell the journal has no value for, or a host without passwd entries.
    """
    if pwd is None:
        return "bash"
    try:
        name = PurePosixPath(pwd.getpwuid(os.getuid()).pw_shell).name
    except KeyError:
        return "bash"
    return name if name in contracts.SHELLS else "bash"


# `wslpath -w /` renders this distro's root as a Windows UNC path, and the
# first component after the host is the distro's CURRENTLY REGISTERED name:
#   \\wsl.localhost\Ubuntu-24.04\      (current WSL)
#   \\wsl$\Ubuntu-22.04\               (older builds)
_UNC_ROOTS = ("\\\\wsl.localhost\\", "\\\\wsl$\\")


def distro_name_from_wslpath(unc: str) -> str | None:
    """Parse the distro name out of ``wslpath -w /`` output, or None.

    Pure string work, split out from the subprocess call so the parsing is
    testable without a WSL host.
    """
    for root in _UNC_ROOTS:
        if unc.startswith(root):
            name = unc[len(root):].strip("\\").split("\\", 1)[0].strip()
            return name or None
    return None


def _wslpath_root(timeout: float | None = None) -> str | None:
    """``wslpath -w /`` output, or None if it cannot be run.

    ``wslpath`` is a Linux-side binary (/usr/bin/wslpath) — no interop, no
    Windows process — so this stays cheap and works inside a systemd service.
    """
    import subprocess

    try:
        out = subprocess.run(
            ["wslpath", "-w", "/"], capture_output=True, text=True,
            timeout=timeout if timeout is not None else 5, check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() or None


def distro_name(env, timeout: float | None = None) -> str | None:
    """This distro's registered name: ask the system, fall back to the env.

    ``crr systemd`` bakes ``WSL_DISTRO_NAME`` into the unit because a service
    inherits no such variable — but a baked value goes stale silently, and a
    renamed distro leaves the tab spawner targeting one that no longer exists
    (#54). ``wslpath`` reports the current name, so it wins; the baked env is
    kept as the fallback so a host where ``wslpath`` is missing behaves
    exactly as it did before. None means "say nothing", and the caller omits
    ``--distribution`` rather than guessing.
    """
    return distro_name_from_wslpath(_wslpath_root(timeout) or "") or (
        env.get("WSL_DISTRO_NAME") or None
    )
