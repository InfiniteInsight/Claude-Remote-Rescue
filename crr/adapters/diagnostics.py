"""Diagnostics source adapter (Linux journald).

Thin, timeout-guarded journalctl queries feeding the pure payload
assembly in ``crr.core.diagnostics``. Each source can fail independently;
the composition root catches per-source and records the failure in the
payload's ``degraded`` list rather than aborting the whole diagnosis.
(macOS ``log show``/``pmset`` and Windows Event Log adapters arrive with
those platforms.)
"""

from __future__ import annotations

import math
import shutil
import subprocess
import time
from concurrent.futures import Future, ThreadPoolExecutor

from crr.core import config as cfg
from crr.core import diagnostics as core
from crr.core import explain

SOURCE_NAME = "journald"

# Kernel/host death signatures — OOM (the WSL-VM scenario) and clean/forced
# shutdown + watchdog events. journalctl's coarse pre-filter only: every kept
# line is re-classified by ``explain.host_event_rank``. Deliberately NO bare
# "reboot" — it matched `ua-reboot-cmds.service` and `(CRON) ... @reboot`
# lines and filled the event cap with noise (#148).
_HOST_EVENT_PATTERN = (
    "oom-kill|oom killer|Out of memory|Killed process|"
    "[Ss]hutting down|systemd-shutdown|[Rr]ebooting|Reached target "
    "(?:Shutdown|Reboot|Power-?Off)|power-off|watchdog did not stop"
)


def available() -> bool:
    return shutil.which("journalctl") is not None


# The clock the scans' remaining budget is measured on (a seam for tests).
_clock = time.monotonic


def collect(config: cfg.Config) -> tuple[list, list, list, list]:
    """Query every journald source, degrading (never raising) per source.

    Returns ``(boots, prev_boot_errors, host_events, degraded)``. A source
    that raises is recorded in ``degraded`` rather than aborting the others
    or silently emitting empties.

    The queries run side by side, so the whole collection takes about one
    ``interop_timeout_seconds`` at worst, not four (#176: on a 1 GB journal
    two of them ran into the 5s guard and ``/api/diagnostics`` took 10s+).

    ``host_events`` and ``system_starts`` are ``-g`` scans: ``-n`` caps the
    matches, not the lines read, so with fewer matches than the cap
    journalctl reads everything it is pointed at. They are pointed at a
    window: ``diagnose_window_minutes`` up to the inspected boot's last
    entry, which is where a host's death leaves its signatures. The boot
    list says when that was, so the two scans wait for it (it is the cheap
    query) and then run on what is left of the same timeout. A window of 0,
    or a boot whose end the list does not give, scans the whole boot.

    A scan that is still too slow inside its window is cut off and listed in
    ``degraded``; that is the documented reason a host shows no host events,
    and the fast sources (``boots``, ``prev_boot_errors``) still answer.
    """
    timeout = config.get("interop_timeout_seconds")
    lookback = config.get("diagnose_lookback_boots")
    event_cap = config.get("diagnose_event_cap")
    line_cap = config.get("diagnose_line_cap")
    scan_cap = config.get("diagnose_scan_cap")
    window_minutes = config.get("diagnose_window_minutes")

    if not available():
        return [], [], [], ["boots", "prev_boot_errors", "host_events"]

    started = _clock()
    with ThreadPoolExecutor(max_workers=4,
                            thread_name_prefix="crr-diagnostics") as pool:
        boot_list = pool.submit(_boot_list, event_cap, lookback, timeout)

        def scan(query):
            window = _scan_window(boot_list, window_minutes)
            remaining = timeout - (_clock() - started)
            if remaining <= 0:
                raise subprocess.TimeoutExpired(["journalctl"], timeout)
            return query(lookback, scan_cap, remaining, window=window)

        # In payload order, which is also the order `degraded` lists failures in.
        running = (
            ("boots", boot_list),
            ("prev_boot_errors", pool.submit(prev_boot_errors, lookback, line_cap, timeout)),
            ("host_events", pool.submit(scan, host_events)),
            ("system_starts", pool.submit(scan, system_starts)),
        )
        found: dict[str, list] = {}
        degraded: list = []
        for name, future in running:
            try:
                found[name] = future.result()
            except core.DEGRADE_ERRORS:
                degraded.append(name)
    events = found.get("host_events", []) + found.get("system_starts", [])
    boots = found["boots"][0] if "boots" in found else []
    return boots, found.get("prev_boot_errors", []), events, degraded


def _boot_list(cap: int, lookback: int, timeout: float) -> tuple[list[dict], float | None]:
    """The boot list, and when the inspected boot logged its last entry."""
    out = _run(["--list-boots", "-o", "json"], timeout)
    return core.parse_boots(out, cap), core.boot_last_entry(out, lookback)


def _scan_window(boot_list: "Future[tuple[list[dict], float | None]]",
                 window_minutes: int) -> tuple[int, int] | None:
    """``(since, until)`` in whole epoch seconds for the two scans, or None
    to scan the whole boot: the window is off, the boot list failed (reported
    under ``boots``), or it does not say when the inspected boot ended.
    """
    if not window_minutes:
        return None
    try:
        _boots, last_entry = boot_list.result()
    except core.DEGRADE_ERRORS:
        return None
    if last_entry is None:
        return None
    # One second past the last entry, so the entry itself is never cut off by
    # rounding; `-b` keeps the extra second from reaching the next boot.
    until = math.floor(last_entry) + 1
    return max(0, math.floor(last_entry) - window_minutes * 60), until


def _window_args(window: tuple[int, int] | None) -> list[str]:
    # `@<epoch>`: no timezone to get wrong (systemd.time(7)).
    return [] if window is None else ["--since", f"@{window[0]}", "--until", f"@{window[1]}"]


_NO_ENTRIES = "-- No entries --"


def _run(args: list[str], timeout: float) -> str:
    """Run one journalctl query, returning stdout; raise on a failed one.

    With ``-g``, journalctl mimics grep: no matching entry is exit 1 with a
    silent stderr and no entry on stdout (nothing at all with ``-o cat``, a
    ``-- No entries --`` placeholder otherwise). That is an answer (no such
    lines), so it is returned as empty output. Read as a failure it made a
    boot with no host-death line a degraded source instead of an empty one,
    and a windowed scan finds nothing far more often than a whole-boot one
    did. A failure says why on stderr, and still raises.
    """
    result = subprocess.run(["journalctl", "--no-pager", *args],
                            capture_output=True, text=True, timeout=timeout)
    if result.returncode == 0:
        return result.stdout
    stderr = result.stderr.strip()
    if ("-g" in args and result.returncode == 1 and not stderr
            and result.stdout.strip() in ("", _NO_ENTRIES)):
        return ""
    raise RuntimeError(stderr or f"journalctl exited {result.returncode}")


def prev_boot_errors(lookback: int, line_cap: int, timeout: float) -> list[str]:
    out = _run(["-b", f"-{lookback}", "-p", "err", "-o", "cat", "-n", str(line_cap)], timeout)
    return [line for line in out.splitlines() if line.strip()]


def host_events(lookback: int, scan_cap: int, timeout: float, *,
                window: tuple[int, int] | None = None) -> list[str]:
    """Classified host-death lines from the previous boot, NOT yet event-capped.

    ``scan_cap`` bounds how many matches are kept; the event cap is applied
    after classification and dedupe (``core.select_host_events`` in
    ``build_payload``), so noise or replays cannot crowd out a real signature.
    ``window`` (``(since, until)`` epoch seconds) bounds how much journal is
    read to find them; None reads the whole boot.
    """
    out = _run(
        ["-b", f"-{lookback}", *_window_args(window), "-o", "cat",
         "-g", _HOST_EVENT_PATTERN, "-n", str(scan_cap)],
        timeout,
    )
    return [line for line in out.splitlines()
            if line.strip() and explain.host_event_rank(line) is not None]


def system_starts(lookback: int, scan_cap: int, timeout: float, *,
                  window: tuple[int, int] | None = None) -> list[str]:
    """The previous boot's system-manager (PID 1) "Startup finished" lines.

    One per distro start; several inside one kernel boot means restarts the
    boot list cannot show (WSL2). ``short-iso`` keeps the ``systemd[1]``
    identifier, which separates the system manager from user managers.
    ``window`` as in ``host_events``.
    """
    out = _run(
        ["-b", f"-{lookback}", *_window_args(window), "-o", "short-iso", "-t", "systemd",
         "-g", "Startup finished in", "-n", str(scan_cap)],
        timeout,
    )
    return [line for line in out.splitlines() if "systemd[1]: Startup finished" in line]
