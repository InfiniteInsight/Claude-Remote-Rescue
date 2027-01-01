"""journald diagnostics source tests (#148) — journalctl faked at ``_run``."""

import re
import subprocess
import threading

import pytest

from crr.adapters import diagnostics as jd
from crr.core import config as cfg

from test_explain import NOISE, OOM_KILL_JOURNAL  # tests/ is on sys.path (no __init__.py)


def test_journalctl_grep_pattern_ignores_reboot_substring_noise():
    pattern = re.compile(jd._HOST_EVENT_PATTERN, re.I)
    assert [bool(pattern.search(line)) for line in NOISE] == [False, False, False]


def test_journalctl_grep_pattern_still_matches_real_signatures():
    pattern = re.compile(jd._HOST_EVENT_PATTERN, re.I)
    for line in (*OOM_KILL_JOURNAL, "systemd-shutdown[1]: Rebooting.",
                 "systemd[1]: Shutting down.", "watchdog did not stop!",
                 "systemd[1]: Reached target Reboot."):
        assert pattern.search(line), line


def test_host_events_returns_only_classified_lines_and_does_not_cap_them(monkeypatch):
    # The journalctl -n is a SCAN bound (diagnose_scan_cap), not the event cap:
    # capping before classifying is what let noise crowd out the OOM (#148).
    seen = {}
    out = "\n".join([*NOISE, *OOM_KILL_JOURNAL, *NOISE]) + "\n"

    def fake_run(args, timeout):
        seen["args"] = args
        return out

    monkeypatch.setattr(jd, "_run", fake_run)
    events = jd.host_events(1, 4321, 5)
    assert events == OOM_KILL_JOURNAL
    assert seen["args"][seen["args"].index("-n") + 1] == "4321"


_START = "2026-10-09T10:00:00+0000 host systemd[1]: Startup finished in 1.2s."


def test_system_starts_returns_only_the_pid1_manager_starts(monkeypatch):
    # WSL2: a distro restart re-runs systemd (PID 1) inside the SAME kernel
    # boot, so the starts are the only trace of a restart loop. User managers
    # (systemd[<pid>]) print the same message and must not be counted.
    user = "2026-10-09T10:01:00+0000 host systemd[4821]: Startup finished in 90ms."
    monkeypatch.setattr(jd, "_run", lambda args, timeout: f"{_START}\n{user}\n")
    assert jd.system_starts(1, 5000, 5) == [_START]


def test_collect_appends_system_starts_to_host_events(monkeypatch):
    monkeypatch.setattr(jd, "available", lambda: True)
    monkeypatch.setattr(jd, "_run", lambda args, timeout: f"{_START}\n" if "-t" in args else "")
    _boots, _prev, events, degraded = jd.collect(cfg.Config())
    assert events == [_START] and degraded == []


def test_a_failing_start_query_is_degraded_not_silently_omitted(monkeypatch):
    def fake_run(args, timeout):
        if "-t" in args:
            raise RuntimeError("journalctl exited 1")
        return ""

    monkeypatch.setattr(jd, "available", lambda: True)
    monkeypatch.setattr(jd, "_run", fake_run)
    _boots, _prev, _events, degraded = jd.collect(cfg.Config())
    assert "system_starts" in degraded
    assert "host_events" not in degraded


def test_collect_scans_with_the_configured_scan_cap(monkeypatch):
    calls = []
    monkeypatch.setattr(jd, "available", lambda: True)
    monkeypatch.setattr(jd, "_run", lambda args, timeout: calls.append(args) or "")
    jd.collect(cfg.Config())
    host = [a for a in calls if "-g" in a][0]
    assert host[host.index("-n") + 1] == str(cfg.DEFAULTS["diagnose_scan_cap"])


# --- #176: the queries run side by side ------------------------------------

_BOOTS = (
    '[{"index": -1, "boot_id": "b1", "first_entry": 1700000000000000,'
    ' "last_entry": 1700090000500000},'
    ' {"index": 0, "boot_id": "b0", "first_entry": 1700090100000000,'
    ' "last_entry": 1700099999000000}]'
)


def test_collect_runs_its_slow_queries_concurrently(monkeypatch):
    # One after another, a slow journal cost up to 4 x interop_timeout_seconds
    # (two sources timing out made /api/diagnostics take 10s+, #176). The boot
    # list answers first, since the two scans are windowed from it, and it is
    # the cheap one; the other three then run side by side. The barrier only
    # releases when all three are in flight at once; run serially, the first
    # would wait alone until the barrier broke.
    barrier = threading.Barrier(3, timeout=10)

    def fake_run(args, timeout):
        if "--list-boots" in args:
            return _BOOTS
        barrier.wait()
        if "-p" in args:
            return "an error line\n"
        if "-t" in args:
            return f"{_START}\n"
        return OOM_KILL_JOURNAL[2] + "\n"

    monkeypatch.setattr(jd, "available", lambda: True)
    monkeypatch.setattr(jd, "_run", fake_run)
    boots, prev, events, degraded = jd.collect(cfg.Config())
    assert degraded == []
    assert [b["boot_id"] for b in boots] == ["b1", "b0"]
    assert prev == ["an error line"]
    # Host events first, then the start markers, whichever query answered first.
    assert events == [OOM_KILL_JOURNAL[2], _START]


def test_a_query_that_times_out_degrades_alone_and_in_payload_order(monkeypatch):
    # A scan that is still too slow inside its window is cut off by
    # interop_timeout_seconds and reported, and the fast sources still answer.
    def fake_run(args, timeout):
        if "-g" in args:
            raise subprocess.TimeoutExpired(["journalctl"], timeout)
        if "--list-boots" in args:
            return '[{"index": 0, "boot_id": "b0", "first_entry": 1, "last_entry": 2}]'
        return "an error line\n"

    monkeypatch.setattr(jd, "available", lambda: True)
    monkeypatch.setattr(jd, "_run", fake_run)
    boots, prev, events, degraded = jd.collect(cfg.Config())
    assert [b["boot_id"] for b in boots] == ["b0"]
    assert prev == ["an error line"]
    assert events == []
    assert degraded == ["host_events", "system_starts"]


def test_no_query_gets_more_than_the_configured_timeout(monkeypatch):
    seen = {}

    def fake_run(args, timeout):
        key = ("boots" if "--list-boots" in args else "errors" if "-p" in args
               else "starts" if "-t" in args else "events")
        seen[key] = timeout
        return _BOOTS if key == "boots" else ""

    monkeypatch.setattr(jd, "available", lambda: True)
    monkeypatch.setattr(jd, "_run", fake_run)
    jd.collect(cfg.Config({"interop_timeout_seconds": 7}))
    assert seen["boots"] == 7 and seen["errors"] == 7
    # The scans start once the boot list has answered, on what is left of the
    # same budget, so the whole collection still fits one timeout.
    assert 6 < seen["events"] <= 7 and 6 < seen["starts"] <= 7


# --- #176: the two -g scans read a window, not the whole boot ---------------

def _scan_args(monkeypatch, config, boots_output=_BOOTS):
    """collect() with journalctl faked; returns the two scans' argv lists."""
    calls = []

    def fake_run(args, timeout):
        calls.append(args)
        if "--list-boots" in args:
            if isinstance(boots_output, Exception):
                raise boots_output
            return boots_output
        return ""

    monkeypatch.setattr(jd, "available", lambda: True)
    monkeypatch.setattr(jd, "_run", fake_run)
    result = jd.collect(config)
    return [a for a in calls if "-g" in a], result


def _window_of(args):
    if "--since" not in args:
        return None
    return args[args.index("--since") + 1], args[args.index("--until") + 1]


def test_the_scans_read_a_window_ending_at_the_previous_boots_last_entry(monkeypatch):
    # `-n` caps matches, not lines read: with few matches journalctl read the
    # whole previous boot (27s on a 1 GB journal). The window bounds the read.
    scans, _result = _scan_args(monkeypatch, cfg.Config())
    assert len(scans) == 2
    minutes = cfg.DEFAULTS["diagnose_window_minutes"]
    # The boot's last entry is 1700090000.5s: the window ends just past it
    # and starts diagnose_window_minutes before it, in epoch seconds so no
    # timezone is involved.
    expected = (f"@{1700090000 - minutes * 60}", "@1700090001")
    assert [_window_of(a) for a in scans] == [expected, expected]
    # Still scoped to that boot: a window longer than the boot must not
    # reach back into the boot before it.
    for args in scans:
        assert args[args.index("-b") + 1] == "-1"


def test_the_window_is_the_configured_one(monkeypatch):
    scans, _result = _scan_args(monkeypatch, cfg.Config({"diagnose_window_minutes": 5}))
    assert {_window_of(a) for a in scans} == {("@1700089700", "@1700090001")}


def test_the_window_follows_the_lookback(monkeypatch):
    boots = ('[{"index": -2, "boot_id": "b2", "last_entry": 1600000000000000},'
             ' {"index": -1, "boot_id": "b1", "last_entry": 1700090000000000},'
             ' {"index": 0, "boot_id": "b0", "last_entry": 1700099999000000}]')
    scans, _result = _scan_args(
        monkeypatch,
        cfg.Config({"diagnose_lookback_boots": 2, "diagnose_window_minutes": 10}),
        boots_output=boots)
    assert {_window_of(a) for a in scans} == {("@1599999400", "@1600000001")}
    assert all(a[a.index("-b") + 1] == "-2" for a in scans)


def test_a_window_of_zero_scans_the_whole_boot(monkeypatch):
    scans, _result = _scan_args(monkeypatch, cfg.Config({"diagnose_window_minutes": 0}))
    assert len(scans) == 2 and [_window_of(a) for a in scans] == [None, None]


def test_an_unknown_boot_end_scans_the_whole_boot_rather_than_guess(monkeypatch):
    # No previous boot in the list: there is no end to anchor a window to.
    only_current = '[{"index": 0, "boot_id": "b0", "last_entry": 1700099999000000}]'
    scans, (_boots, _prev, _events, degraded) = _scan_args(
        monkeypatch, cfg.Config(), boots_output=only_current)
    assert [_window_of(a) for a in scans] == [None, None]
    assert degraded == []


def test_a_failed_boot_list_degrades_boots_and_the_scans_still_run(monkeypatch):
    scans, (boots, _prev, _events, degraded) = _scan_args(
        monkeypatch, cfg.Config(), boots_output=RuntimeError("journalctl exited 1"))
    assert boots == [] and degraded == ["boots"]
    assert len(scans) == 2 and [_window_of(a) for a in scans] == [None, None]


def test_a_boot_list_that_used_up_the_budget_degrades_the_scans_unrun(monkeypatch):
    # The scans wait for the boot list. If that took the whole timeout there
    # is nothing left to scan with, and starting them anyway would make the
    # collection take two timeouts.
    now = [100.0]
    calls = []

    def fake_run(args, timeout):
        calls.append(args)
        if "--list-boots" in args:
            now[0] += 5.0
            return _BOOTS
        return ""

    monkeypatch.setattr(jd, "available", lambda: True)
    monkeypatch.setattr(jd, "_run", fake_run)
    monkeypatch.setattr(jd, "_clock", lambda: now[0])
    boots, _prev, events, degraded = jd.collect(cfg.Config({"interop_timeout_seconds": 5}))
    assert [b["boot_id"] for b in boots] == ["b1", "b0"]
    assert events == []
    assert degraded == ["host_events", "system_starts"]
    assert not [a for a in calls if "-g" in a]


def test_host_events_and_system_starts_take_the_window_as_given(monkeypatch):
    seen = []
    monkeypatch.setattr(jd, "_run", lambda args, timeout: seen.append(args) or "")
    jd.host_events(1, 5000, 5, window=(10, 20))
    jd.system_starts(1, 5000, 5, window=(10, 20))
    jd.host_events(1, 5000, 5)
    assert [_window_of(a) for a in seen] == [("@10", "@20"), ("@10", "@20"), None]


def test_an_error_that_is_not_a_degrade_error_still_surfaces(monkeypatch):
    # Only DEGRADE_ERRORS are absorbed; a bug must not hide as "degraded".
    def fake_run(args, timeout):
        if "-p" in args:
            raise KeyError("a bug")
        return ""

    monkeypatch.setattr(jd, "available", lambda: True)
    monkeypatch.setattr(jd, "_run", fake_run)
    with pytest.raises(KeyError):
        jd.collect(cfg.Config())


# --- a -g scan that matches nothing is an answer, not a failure --------------
# journalctl mimics grep: with -g and no matching entry it exits 1 and prints
# nothing on either stream. Read as a failure, a boot with no host-death line
# (or, once the scans are windowed, a last hour with no restart in it) was
# reported as a degraded source instead of an empty one.

def _journalctl_exits(monkeypatch, returncode, stdout="", stderr=""):
    seen = []

    def fake_subprocess_run(argv, **kwargs):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr=stderr)

    monkeypatch.setattr(jd.subprocess, "run", fake_subprocess_run)
    return seen


def test_a_grep_scan_with_no_match_is_empty_not_an_error(monkeypatch):
    seen = _journalctl_exits(monkeypatch, 1)
    assert jd.host_events(1, 5000, 5, window=(10, 20)) == []
    assert jd.system_starts(1, 5000, 5) == []
    assert all(argv[:2] == ["journalctl", "--no-pager"] for argv in seen)


def test_a_matchless_scan_in_a_timestamped_format_is_empty_too(monkeypatch):
    # Outside `-o cat` journalctl also prints a placeholder line on stdout
    # (seen with systemd 255), still with exit 1 and a silent stderr.
    _journalctl_exits(monkeypatch, 1, stdout="-- No entries --\n")
    assert jd.system_starts(1, 5000, 5, window=(10, 20)) == []


def test_exit_1_with_real_output_is_not_mistaken_for_no_match(monkeypatch):
    _journalctl_exits(monkeypatch, 1, stdout="systemd-shutdown[1]: Rebooting.\n")
    with pytest.raises(RuntimeError):
        jd.host_events(1, 5000, 5)


def test_a_grep_scan_that_fails_with_a_message_still_raises(monkeypatch):
    _journalctl_exits(monkeypatch, 1, stderr='Bad pattern "x(": missing closing parenthesis')
    with pytest.raises(RuntimeError, match="Bad pattern"):
        jd.host_events(1, 5000, 5)


def test_a_silent_failure_of_a_query_without_grep_still_raises(monkeypatch):
    # Only -g has the grep convention; exit 1 from any other query is a failure.
    _journalctl_exits(monkeypatch, 1)
    with pytest.raises(RuntimeError):
        jd.prev_boot_errors(1, 200, 5)


def test_any_other_exit_code_from_a_grep_scan_still_raises(monkeypatch):
    _journalctl_exits(monkeypatch, 2)
    with pytest.raises(RuntimeError):
        jd.host_events(1, 5000, 5)


def test_collect_reports_a_matchless_scan_as_empty_not_degraded(monkeypatch):
    def fake_subprocess_run(argv, **kwargs):
        if "--list-boots" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout=_BOOTS, stderr="")
        if "-g" in argv:
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="an error line\n", stderr="")

    monkeypatch.setattr(jd, "available", lambda: True)
    monkeypatch.setattr(jd.subprocess, "run", fake_subprocess_run)
    boots, prev, events, degraded = jd.collect(cfg.Config())
    assert len(boots) == 2 and prev == ["an error line"]
    assert events == [] and degraded == []
