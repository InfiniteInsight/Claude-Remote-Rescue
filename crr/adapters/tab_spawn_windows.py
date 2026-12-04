"""Windows Terminal tab-spawn adapter (implements crr.core.ports.TabSpawner).

crr runs inside WSL; a "visible tab" on this host is a Windows Terminal tab
that re-enters the WSL distro (``wsl.exe -e``) and runs the word-form argv
(for reopen, ``tmux attach -t crr-<sid8>``). Like every spawner it takes
argv directly — no shell string, so ``[lesson: word-form exec]`` holds.

Ported from ccresume's ``wt.exe new-tab -p <profile>`` launcher. Selected in
crr.cli only when running under WSL with a Windows launcher reachable:
``wt.exe`` (tier 1) or ``powershell.exe`` (tiers 2 and 3, which do not need
wt.exe on PATH at all). When neither is usable, ``unavailable_reason`` says
why in plain English (#195).

UNVERIFIED from Linux CI: the builder logic is unit-tested, but the real
wt.exe/wsl.exe round-trip is author-verified on Windows (task #8).
"""

from __future__ import annotations

import errno
import os
import shutil
import subprocess
from pathlib import Path
from typing import Sequence

from crr.core import tab_health
from crr.core.ports import TabSpawnTimeout

BINFMT_MISC = Path("/proc/sys/fs/binfmt_misc")

# Where WSL mounts the Windows drives. Overridable so the fallback search is
# testable without a real /mnt/c.
MNT_ROOT = Path("/mnt")
# Windows Terminal's per-user install location (the App Execution Alias).
_WINDOWSAPPS_GLOB = "*/Users/*/AppData/Local/Microsoft/WindowsApps/wt.exe"


def wt_path() -> str | None:
    """Absolute path to wt.exe, resolved at CALL time — or None.

    PATH first, which is the normal answer. The fallback exists because
    ``crr systemd`` bakes the WindowsApps directory into the service's PATH
    at install time (a service inherits no Windows dirs), and that snapshot
    goes stale silently when the Windows user profile is renamed or moved —
    leaving tab spawning broken with no signal beyond a degraded reopen
    (#54). Looking under /mnt/*/Users finds it again without a reinstall.
    """
    found = shutil.which("wt.exe")
    if found:
        return found
    try:
        for candidate in sorted(MNT_ROOT.glob(_WINDOWSAPPS_GLOB)):
            return str(candidate)
    except OSError:
        pass
    return None

def powershell_path() -> str | None:
    """Absolute path to powershell.exe on PATH — or None.

    Tiers 2 (AUMID) and 3 (console) launch through it, so it alone is enough
    to open a tab even when wt.exe cannot be found (#195).
    """
    return shutil.which("powershell.exe")


# WSL registers one of these; newer images use the "-late" variant.
_INTEROP_HANDLERS = ("WSLInterop", "WSLInterop-late")


def interop_registered(binfmt_misc: Path | None = None) -> bool:
    """True when the kernel can exec a Windows PE binary in this namespace.

    ``shutil.which`` cannot answer this: DrvFs marks every file under /mnt/c
    executable, so wt.exe resolves whether or not it can actually run. The
    handler that makes the exec succeed is binfmt_misc's WSLInterop entry —
    and it can go missing while wt.exe stays on PATH, because a systemd
    remount of /proc/sys/fs/binfmt_misc replaces the (empty) filesystem
    instance WSL registered into at boot. Without it, execve returns ENOEXEC
    ([live bug, 2026-08-09]).
    """
    root = BINFMT_MISC if binfmt_misc is None else binfmt_misc
    for name in _INTEROP_HANDLERS:
        try:
            first = (root / name).read_text().split("\n", 1)[0].strip()
        except OSError:
            continue  # absent, or an unreadable /proc — treat as not usable
        if first == "enabled":
            return True
    return False


def _stat_mount(path: Path) -> object:
    """``os.stat`` of a mount point; a seam so tests need no real /mnt/c."""
    return os.stat(path)


# Named so crr.cli can recognise them and point at the fix, `crr wsl-repair
# --install` (#196), without matching on wording. The repair timer heals both.
INTEROP_MISSING_REASON = (
    "Linux cannot run Windows programs right now: the WSLInterop "
    "binfmt handler is not registered in this process's namespace"
)
DEAD_C_DRIVE_REASON = (
    "the C: drive (/mnt/c) is unreadable from this process "
    "(Input/output error): its DrvFs mount is dead in this "
    "process's mount namespace, and a service such as crr-web can "
    "see a different /mnt/c than your terminal shells do"
)


def unavailable_reason(
    binfmt_misc: Path | None = None, mnt_root: Path | None = None,
) -> str | None:
    """Why no Windows tab can be opened from this process, or None if one can.

    Checked in the order a user can act on them: no interop handler means
    nothing Windows can run at all; then, when no launcher was found, a dead
    C: mount (the live case, #195: ``crr-web`` is a systemd service whose
    mount namespace held a DrvFs mount of C: that answers EIO, while the
    user's own shells see a healthy /mnt/c) versus a plain absence.
    """
    if not (interop_registered() if binfmt_misc is None else interop_registered(binfmt_misc)):
        return INTEROP_MISSING_REASON
    if wt_path() is not None or powershell_path() is not None:
        return None
    root = MNT_ROOT if mnt_root is None else mnt_root
    try:
        _stat_mount(root / "c")
    except OSError as exc:
        if exc.errno == errno.EIO:
            return DEAD_C_DRIVE_REASON
    return "neither wt.exe nor powershell.exe was found on PATH or under /mnt/*/Users"


def wt_probe(path: str, timeout: float) -> bool:
    """True when ``wt.exe --version`` succeeds — the alias actually works."""
    try:
        r = subprocess.run([path, "--version"], capture_output=True, timeout=timeout)
        return r.returncode == 0
    except Exception:
        return False


def wt_command(
    argv: Sequence[str],
    cwd: str | None = None,
    profile: str = "",
    distro: str | None = None,
) -> list[str]:
    """Build the ``wt.exe new-tab`` command that runs ``argv`` inside WSL."""
    return [wt_path() or "wt.exe", *_wt_new_tab_args(argv, cwd, profile, distro)]


def _wt_escape(value: str) -> str:
    """Escape Windows Terminal's subcommand separator (#203).

    WT splits its command line at every ``;``, even inside a quoted
    argument, unless it is written ``\\;``. Un-tmux of a fish session passes
    ``status job-control full; claude --resume <sid>`` (FISH_OWN_JOB_GROUP),
    and WT tried to launch ``" claude --resume <sid>"`` as a program
    (0x80070002, file not found).
    """
    return value.replace(";", "\\;")


def _wt_new_tab_args(
    argv: Sequence[str], cwd: str | None, profile: str, distro: str | None,
) -> list[str]:
    """``new-tab`` and everything after it, for the two tiers that go through
    Windows Terminal; each argument is escaped, so none can start a second WT
    command. The console tier does not use this: it never reaches WT, and
    wsl.exe would hand fish a literal backslash."""
    args = ["new-tab"]
    if profile:
        args += ["-p", profile]
    if cwd:
        args += ["-d", cwd]  # wt's starting directory
    args += ["wsl.exe"]
    if distro:
        args += ["--distribution", distro]
    args += ["-e", *argv]
    return [args[0], *(_wt_escape(a) for a in args[1:])]


# The App User Model ID keyed off the package FAMILY name. Hand-verified on
# a real Windows host 2026-08-29 (see the launcher matrix in the plan doc):
# launching through the shell bypasses the wt.exe App Execution Alias
# entirely, and arguments pass through. CI is Linux-only and cannot re-check
# this — see the module docstring's "UNVERIFIED from Linux CI" caveat; only
# the builder logic below is exercised by the test suite. The family name is
# stable across Windows Terminal versions, so unlike a package path it never
# goes stale on upgrade. Directly executing the real wt.exe under
# C:\Program Files\WindowsApps is NOT an option — measured exit 126,
# Permission denied, because of the WindowsApps ACLs.
AUMID = r"shell:appsFolder\Microsoft.WindowsTerminal_8wekyb3d8bbwe!App"


def _ps_quote(value: str) -> str:
    """Single-quote a value for PowerShell, doubling embedded single quotes.

    Correct for the PowerShell parse alone — but ``Start-Process``'s
    ``-ArgumentList`` joins the array items with plain spaces and does NOT
    re-quote them when building the *target* process's command line.
    CONFIRMED by measurement on a real host: ``-ArgumentList
    '-e','touch','/tmp/space test/marker'`` created a stray file at
    ``/tmp/space`` instead of the intended path, and exited 0 — silently
    wrong (finding 3, 2026-08-29 review). A value containing a space (or an
    empty value, which the join would otherwise drop entirely, shifting
    every later argument — finding 10) is additionally wrapped in literal
    double quotes: embedding them inside the PowerShell single-quoted
    string survives the join, and the target's CreateProcess-style argv
    splitter parses the quoted run back as ONE argument. VERIFIED fix:
    ``-ArgumentList '-e','touch','"/tmp/space test/marker"'`` measured to
    create the file at the right path, no stray. The two escapes compose:
    single-quote doubling happens first (for the PowerShell parse), then
    the whole thing is wrapped in double quotes (for the target's parse).
    """
    escaped = value.replace("'", "''")
    if not value or " " in value:
        return f"'\"{escaped}\"'"
    return f"'{escaped}'"


def _arg_list(items: Sequence[str]) -> str:
    """Render a PowerShell -ArgumentList array from word-form argv."""
    return ",".join(_ps_quote(item) for item in items)


# Cheap insurance (finding 2, 2026-08-29 review): measured on a real host,
# an unresolvable AUMID exits 1 by default, so the tier2->tier3 fallthrough
# already works without this — Start-Process's non-terminating-error
# default was NOT confirmed broken. This is added purely as a safety net
# for other failure modes that might otherwise return 0 on a non-
# terminating error, not a restructuring of either command.
_ERROR_ACTION_STOP = "$ErrorActionPreference='Stop'; "


def aumid_command(
    argv: Sequence[str],
    cwd: str | None = None,
    profile: str = "",
    distro: str | None = None,
) -> list[str]:
    """Tier 2: open a real Windows Terminal tab without the wt.exe alias."""
    inner = _wt_new_tab_args(argv, cwd, profile, distro)
    return [
        "powershell.exe", "-NoProfile", "-Command",
        f"{_ERROR_ACTION_STOP}Start-Process '{AUMID}' -ArgumentList {_arg_list(inner)}",
    ]


def console_command(argv: Sequence[str], distro: str | None = None) -> list[str]:
    """Tier 3: a plain console window running wsl.exe — no Windows Terminal."""
    inner: list[str] = []
    if distro:
        inner += ["--distribution", distro]
    inner += ["-e", *argv]
    return [
        "powershell.exe", "-NoProfile", "-Command",
        f"{_ERROR_ACTION_STOP}Start-Process wsl.exe -ArgumentList {_arg_list(inner)}",
    ]


class WindowsTerminalSpawner:
    """TabSpawner for a WSL host: Windows Terminal via wt.exe, the shell AUMID
    or a plain console, the last two through powershell.exe."""

    def __init__(self, timeout_seconds: float, profile: str = "", distro: str | None = None) -> None:
        self._timeout = timeout_seconds
        self._profile = profile
        self._distro = distro
        # Which tier opened the most recent tab, and whether that tier can
        # actually prove it. Read by crr.cli after a spawn; see the class
        # docstring for why this is an attribute rather than a return value.
        self.last_tier: str | None = None
        self.last_confirmed: bool = False

    def unavailable_reason(self) -> str | None:
        """Plain-English reason this spawner cannot be used, else None."""
        return unavailable_reason()

    def available(self, probe: bool = False) -> bool:
        # Interop handler registered and at least one Windows launcher
        # reachable: wt.exe is NOT required — tiers 2 and 3 only need
        # powershell.exe, and tier 1's missing wt.exe raises OSError, which
        # open_tab falls through (#195). The probe (wt.exe --version) is
        # never used by default: it opens a GUI help window, and the tiered
        # fallthrough makes it redundant. With probe=True it runs only when
        # there is a wt.exe to probe.
        if self.unavailable_reason() is not None:
            return False
        path = wt_path()
        return wt_probe(path, self._timeout) if probe and path else True

    def open_tab(self, argv: Sequence[str], cwd: str | None = None) -> None:
        """Open a visible tab, falling through launcher tiers on failure.

        Tier 1 is wt.exe from PATH (the App Execution Alias). When the alias
        is disabled the stub fails to exec immediately — no hang, no window —
        so falling through costs milliseconds and no UI. Tier 2 reaches the
        same Windows Terminal through the shell AUMID, bypassing the alias.
        Tier 3 drops Windows Terminal entirely for a plain console window.

        A TimeoutExpired never falls through: a cold Windows Terminal can
        outrun the budget and still open the tab (#53), and a second window
        is worse than waiting.
        """
        # Reset up front: this instance is reused across many spawns
        # (rescue-check loops one spawner over N entries; so does the
        # reviver). Without this, an exception escaping below before the
        # loop assigns last_tier would leave the PREVIOUS spawn's tier in
        # place, and the caller's except-Exception handler would record it
        # as if it belonged to THIS spawn — including a timed-out one,
        # quietly defeating the never-record-on-timeout invariant (finding
        # 8, 2026-08-29 review).
        self.last_tier = None
        self.last_confirmed = False
        # Each builder is deferred to a thunk: constructing a command is
        # cheap, but there is no reason to build tiers 2 and 3 at all when
        # tier 1 succeeds, so only the tier actually attempted pays for it.
        attempts = (
            (tab_health.TIER_WT,
             lambda: wt_command(argv, cwd, self._profile, self._distro), True),
            (tab_health.TIER_AUMID,
             lambda: aumid_command(argv, cwd, self._profile, self._distro), False),
            (tab_health.TIER_CONSOLE,
             lambda: console_command(argv, self._distro), False),
        )
        last_error: Exception | None = None
        for tier, build_command, confirmable in attempts:
            command = build_command()
            try:
                subprocess.run(
                    command, capture_output=True, text=True,
                    timeout=self._timeout, check=True,
                )
            except subprocess.TimeoutExpired as exc:
                self.last_tier = tier
                self.last_confirmed = False
                # A cold Windows Terminal can outrun the budget and still open
                # the tab. Say we could not confirm; do not claim it failed
                # (#53). Never fall through: a second window would be worse.
                raise TabSpawnTimeout(exc.timeout or self._timeout) from exc
            except (subprocess.CalledProcessError, OSError) as exc:
                last_error = exc
                continue
            self.last_tier = tier
            # Tiers 2 and 3 use Start-Process, which returns as soon as the
            # process is launched: a zero exit proves the launch, not the tab.
            self.last_confirmed = confirmable
            return
        self.last_tier = tab_health.TIER_NONE
        self.last_confirmed = False
        if last_error is None:
            # Unreachable in practice: every path that falls out of the loop
            # above without returning has already assigned last_error. Made
            # explicit rather than an `assert` — `python -O` strips asserts,
            # which would turn this into a bare `raise None` and a confusing
            # TypeError instead of a clear signal that an invariant broke.
            raise RuntimeError(
                "tab-spawn: every launcher tier failed but no error was captured"
            )
        raise last_error
