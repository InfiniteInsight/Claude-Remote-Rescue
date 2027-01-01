"""Diagnostics payload/parse tests (pure core, synthetic journald output)."""

import json

import pytest

from crr.core import contracts, diagnostics


def test_parse_boots_maps_fields_and_converts_time():
    raw = json.dumps([
        {"index": -1, "boot_id": "aaa", "first_entry": 1_000_000_000, "last_entry": 2_000_000_000},
        {"index": 0, "boot_id": "bbb", "first_entry": 3_000_000_000, "last_entry": 4_000_000_000},
    ])
    boots = diagnostics.parse_boots(raw, cap=10)
    assert [b["index"] for b in boots] == [-1, 0]
    assert boots[0]["boot_id"] == "aaa"
    assert boots[0]["start"].startswith("1970-01-01T00:16:40")  # 1e9 us = 1000 s


def test_parse_boots_caps_to_most_recent():
    raw = json.dumps([{"index": i, "boot_id": str(i), "first_entry": 0, "last_entry": 0}
                      for i in range(-5, 1)])
    boots = diagnostics.parse_boots(raw, cap=2)
    assert [b["index"] for b in boots] == [-1, 0]  # the two most recent


def test_parse_boots_tolerates_bad_json():
    assert diagnostics.parse_boots("not json", cap=10) == []


def test_parse_mac_boottime_yields_one_current_boot_record():
    boots = diagnostics.parse_mac_boottime("{ sec = 1000, usec = 0 } Wed Jul 23")
    assert len(boots) == 1
    assert boots[0]["boot_id"] == "1000"
    assert boots[0]["index"] == 0
    assert boots[0]["start"].startswith("1970-01-01T00:16:40")  # 1000 s past epoch
    assert boots[0]["stop"] == ""


def test_parse_mac_boottime_degrades_on_unparseable():
    assert diagnostics.parse_mac_boottime("no seconds here") == []


def test_filter_lines_keeps_matching_nonblank_lines_capped():
    text = "boot ok\nkernel panic: foo\n\nnormal wake event\nshutdown by user\n"
    hits = diagnostics.filter_lines(text, ("panic", "shutdown"), cap=10)
    assert hits == ["kernel panic: foo", "shutdown by user"]


def test_filter_lines_is_case_insensitive_and_caps():
    text = "Sleep now\nWAKE up\nDarkWake later\n"
    assert diagnostics.filter_lines(text, ("wake",), cap=1) == ["WAKE up"]


_PARAMS = {"lookback_boots": 1, "event_cap": 50, "line_cap": 200, "timeout_seconds": 5}


def test_build_payload_is_contract_valid():
    payload = diagnostics.build_payload(
        source="journald",
        boots=[{"index": 0, "boot_id": "x", "start": "", "stop": ""}],
        prev_boot_errors=["oom-killer: killed process 4242"],
        host_events=["reboot"],
        degraded=[],
        params=_PARAMS,
    )
    contracts.validate_diagnostics_payload(payload)
    assert payload["source"] == "journald"


def test_build_payload_records_params_verbatim():
    # F11: the generating caps/lookback/timeout travel with the payload
    # (audit P3/P5) instead of being lost the moment collect() returns.
    payload = diagnostics.build_payload(
        source="journald", boots=[], prev_boot_errors=[], host_events=[], degraded=[],
        params=_PARAMS,
    )
    assert payload["params"] == _PARAMS


def test_build_payload_auto_derives_a_plain_english_summary():
    # Callers that don't pass summary get one derived from the events, so the
    # dashboard + CLI always have the "why" without duplicating the call.
    payload = diagnostics.build_payload(
        source="journald", boots=[], prev_boot_errors=[],
        host_events=["Out of memory: Killed process 4242"], degraded=[],
        params=_PARAMS,
    )
    contracts.validate_diagnostics_payload(payload)
    assert payload["summary"]
    assert any("memory" in s.lower() for s in payload["summary"])


def test_build_payload_summary_is_clean_verdict_when_no_events():
    payload = diagnostics.build_payload(
        source="journald", boots=[], prev_boot_errors=[], host_events=[], degraded=[],
        params=_PARAMS,
    )
    assert len(payload["summary"]) == 1  # explicit "looks clean", never empty


def test_build_payload_records_degraded_sources():
    payload = diagnostics.build_payload(
        source="journald", boots=[], prev_boot_errors=[], host_events=[],
        degraded=["host_events"], params=_PARAMS,
    )
    contracts.validate_diagnostics_payload(payload)
    assert payload["degraded"] == ["host_events"]


# --- #148: classify first, cap after --------------------------------------

def test_select_host_events_noise_cannot_crowd_out_a_real_event():
    noise = [f"(CRON) INFO (Running @reboot jobs) #{i}" for i in range(300)]
    oom = "Out of memory: Killed process 21373 (node) total-vm:1kB, anon-rss:2kB"
    out = diagnostics.select_host_events([*noise, oom], cap=50)
    assert len(out) == 50
    assert out[0] == oom  # severity first, even though it arrived last


def test_select_host_events_prefers_severity_when_truncating():
    lines = ["systemd-shutdown[1]: Rebooting.", "oom-kill:constraint=CONSTRAINT_NONE,task=node,pid=1"]
    assert diagnostics.select_host_events(lines, cap=1) == [lines[1]]


def test_select_host_events_drops_exact_replays_keeping_first_seen_order():
    a, b = "Out of memory: Killed process 1 (x)", "systemd-shutdown[1]: Rebooting."
    assert diagnostics.select_host_events([a, b, a, a, b], cap=50) == [a, b]


def test_select_host_events_cap_zero_means_uncapped():
    lines = [f"Out of memory: Killed process {i} (x)" for i in range(80)]
    assert len(diagnostics.select_host_events(lines, cap=0)) == 80


def test_build_payload_summary_counts_replays_that_the_event_list_dedupes():
    kill = "Out of memory: Killed process 21373 (node) total-vm:9kB, anon-rss:81837596kB, file-rss:0kB"
    payload = diagnostics.build_payload(
        source="journald", boots=[], prev_boot_errors=[], host_events=[kill] * 9,
        degraded=[], params=_PARAMS,
    )
    assert payload["host_events"] == [kill]
    assert "logged 9 times" in " ".join(payload["summary"])


def test_build_payload_caps_host_events_by_params_event_cap_after_classifying():
    noise = [f"(CRON) INFO (Running @reboot jobs) #{i}" for i in range(100)]
    oom = "Out of memory: Killed process 21373 (node) total-vm:1kB, anon-rss:2kB"
    payload = diagnostics.build_payload(
        source="journald", boots=[], prev_boot_errors=[], host_events=[*noise, oom],
        degraded=[], params={**_PARAMS, "event_cap": 10},
    )
    assert len(payload["host_events"]) == 10
    assert payload["host_events"][0] == oom
    assert any("node" in s for s in payload["summary"])


# --- #176: where the previous boot ended ------------------------------------

_TWO_BOOTS = (
    '[{"index": -1, "boot_id": "prev", "first_entry": 1700000000000000,'
    ' "last_entry": 1700090000500000},'
    ' {"index": 0, "boot_id": "cur", "first_entry": 1700090100000000,'
    ' "last_entry": 1700099999000000}]'
)


def test_boot_last_entry_is_the_chosen_boots_last_entry_in_seconds():
    assert diagnostics.boot_last_entry(_TWO_BOOTS, 1) == 1700090000.5
    assert diagnostics.boot_last_entry(_TWO_BOOTS, 0) == 1700099999.0


def test_boot_last_entry_is_unknown_rather_than_guessed():
    # No such boot, no usable timestamp, or no JSON: None, never the current
    # boot's end or "now" standing in for it.
    assert diagnostics.boot_last_entry(_TWO_BOOTS, 2) is None
    assert diagnostics.boot_last_entry("not json", 1) is None
    assert diagnostics.boot_last_entry('{"index": -1}', 1) is None
    assert diagnostics.boot_last_entry('[{"index": -1, "last_entry": 0}]', 1) is None
    assert diagnostics.boot_last_entry('[{"index": -1, "last_entry": "soon"}]', 1) is None
    assert diagnostics.boot_last_entry('[{"index": -1}, 7]', 1) is None


def test_build_payload_words_a_windowed_restart_count_as_windowed():
    # A count taken from the boot's last hour must not be worded as the
    # whole boot's: earlier starts were never read.
    starts = [f"2026-10-09T10:0{i}:00+0000 host systemd[1]: Startup finished in 1.2s."
              for i in range(3)]
    windowed = diagnostics.build_payload(
        source="journald", boots=[], prev_boot_errors=[], host_events=starts,
        degraded=[], params={"window_minutes": 60})
    assert "3 times in the last 60 minutes of this one kernel boot" in " ".join(windowed["summary"])
    whole = diagnostics.build_payload(
        source="journald", boots=[], prev_boot_errors=[], host_events=starts,
        degraded=[], params={"window_minutes": 0})
    assert "3 times within this one kernel boot" in " ".join(whole["summary"])
