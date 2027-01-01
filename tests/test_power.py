"""Power-block decision (spec 2026-08-12) — pure, no I/O.

The decision is separated from the holding so every reason to NOT hold is
testable without a platform. `withheld` exists because "crr is not holding
anything" is useless to a user without the reason.
"""

import pytest

from crr.core.power import (Decision, POWER_SNAPSHOT_VERSION, Report,
                            UNREADABLE, decide, interpret, snapshot, unmet)


def test_off_holds_nothing():
    d = decide(live_sessions=3, on_ac=True, mode="off", requires_ac=True)
    assert d.want == frozenset()
    assert d.withheld and "off" in d.withheld


def test_no_live_session_holds_nothing():
    d = decide(live_sessions=0, on_ac=True, mode="sleep", requires_ac=True)
    assert d.want == frozenset()
    assert d.withheld and "no live" in d.withheld


def test_sleep_mode_holds_only_sleep():
    d = decide(live_sessions=1, on_ac=True, mode="sleep", requires_ac=True)
    assert d.want == frozenset({"sleep"})
    assert d.withheld is None


def test_sleep_plus_shutdown_holds_both():
    d = decide(live_sessions=1, on_ac=True, mode="sleep+shutdown",
               requires_ac=True)
    assert d.want == frozenset({"sleep", "shutdown"})


def test_on_battery_withholds_when_ac_is_required():
    d = decide(live_sessions=2, on_ac=False, mode="sleep", requires_ac=True)
    assert d.want == frozenset()
    assert d.withheld and "battery" in d.withheld


def test_on_battery_holds_when_ac_is_not_required():
    d = decide(live_sessions=2, on_ac=False, mode="sleep", requires_ac=False)
    assert d.want == frozenset({"sleep"})


def test_unknown_power_source_withholds_rather_than_guessing():
    # Spine principle: an unknown must never become a positive claim in
    # EITHER direction. "I could not read the power source" is not "on AC".
    d = decide(live_sessions=2, on_ac=None, mode="sleep", requires_ac=True)
    assert d.want == frozenset()
    assert d.withheld and "cannot tell" in d.withheld


def test_unknown_power_source_is_irrelevant_when_ac_is_not_required():
    d = decide(live_sessions=2, on_ac=None, mode="sleep", requires_ac=False)
    assert d.want == frozenset({"sleep"})


def test_an_unrecognised_mode_holds_nothing_and_says_so():
    # A typo in config.toml must not silently disable protection the user
    # thinks they enabled, nor crash the poll loop.
    d = decide(live_sessions=1, on_ac=True, mode="slep", requires_ac=True)
    assert d.want == frozenset()
    assert d.withheld and "slep" in d.withheld


def test_reason_names_the_session_count_for_the_os_blocking_ui():
    d = decide(live_sessions=3, on_ac=True, mode="sleep", requires_ac=True)
    assert "3" in d.reason and "Claude" in d.reason


def test_decision_is_frozen():
    import dataclasses
    import pytest
    d = decide(live_sessions=1, on_ac=True, mode="sleep", requires_ac=True)
    with pytest.raises(dataclasses.FrozenInstanceError):
        d.want = frozenset()


def test_unmet_is_empty_when_the_platform_can_do_it_all():
    assert unmet(frozenset({"sleep", "shutdown"}),
                 frozenset({"sleep", "shutdown"})) == ()


def test_unmet_names_what_this_platform_cannot_deliver():
    # macOS: caffeinate holds sleep, nothing holds shutdown. Doctor must
    # say so rather than silently holding half of what was asked.
    assert unmet(frozenset({"sleep"}),
                 frozenset({"sleep", "shutdown"})) == ("shutdown",)


def test_unmet_is_sorted_so_output_is_stable():
    assert unmet(frozenset(), frozenset({"shutdown", "sleep"})) == (
        "shutdown", "sleep")


def test_ports_declare_the_power_protocols():
    # The adapters in later tasks are checked against these signatures;
    # a rename here without a rename there is a silent breakage, because
    # Protocols are structural and nothing fails at import time.
    import inspect
    from crr.core import ports
    assert hasattr(ports, "PowerSource")
    assert hasattr(ports, "PowerHolder")
    assert list(inspect.signature(ports.PowerHolder.hold).parameters) == [
        "self", "want", "reason"]
    assert list(inspect.signature(ports.PowerSource.on_ac).parameters) == [
        "self"]


# --- cross-process visibility: snapshot() / interpret() (fix round 1, ------
# --- 2026-08-13) -------------------------------------------------------
#
# `crr power`/`crr doctor` run in a process separate from `crr awake` and
# have no handle to what its holder holds -- constructing a fresh holder
# and asking `.held()` measured as the actual bug (a real `crr awake`
# holding, sampled from a separate `crr power`, reported "holding:
# nothing"). These tests cover the PURE interpretation half of the fix:
# turning a raw (possibly absent/orphaned/stale) snapshot dict into an
# honest Report, with no I/O and no clock of its own.

def test_snapshot_is_json_shaped_and_versioned():
    data = snapshot(frozenset({"sleep"}), "crr: 1 Claude session live", 4242, 1000.0, want=frozenset({"sleep"}))
    assert data["v"] == POWER_SNAPSHOT_VERSION
    assert data["held"] == ["sleep"]  # a sorted list, not a frozenset -- JSON has no set type
    assert data["reason"] == "crr: 1 Claude session live"
    assert data["pid"] == 4242
    assert data["updated"] == 1000.0


def test_interpret_missing_file_is_a_known_nothing_not_an_unknown():
    # No loop has EVER reported -- a fact, not a guess.
    r = interpret(None, now=1000.0, pid_alive=False, max_age_seconds=90)
    assert r == Report(frozenset(), "no keep-awake loop has reported", None,
                       never_reported=True)
    assert r.never_reported is True


def test_interpret_never_reported_is_false_once_something_has():
    # `never_reported` is a narrow, ONE-branch fact, not a general
    # "nothing is held right now" flag -- a live report saying "nothing"
    # is a different claim (the loop DID run and legitimately holds
    # nothing), and doctor must be able to tell them apart.
    data = snapshot(frozenset(), "power_block is off", 4242, 1000.0, want=frozenset())
    r = interpret(data, now=1005.0, pid_alive=True, max_age_seconds=90)
    assert r.never_reported is False


def test_interpret_dead_writer_is_unknown_never_nothing():
    # The exact conflation this fix exists to end: a dead writer's last
    # claim must not be read as "released".
    data = snapshot(frozenset({"sleep"}), "crr: 1 Claude session live", 4242, 1000.0, want=frozenset({"sleep"}))
    r = interpret(data, now=1001.0, pid_alive=False, max_age_seconds=90)
    assert r.unknown is not None
    assert r.held == frozenset()  # never assert what a dead writer claimed
    assert r.reason is None


def test_interpret_stale_timestamp_is_unknown_never_nothing():
    # A wedged loop (hung, blocked) stops polling without dying -- a live
    # pid alone is not proof the last claim still holds.
    data = snapshot(frozenset({"sleep"}), "crr: 1 Claude session live", 4242, 1000.0, want=frozenset({"sleep"}))
    r = interpret(data, now=1000.0 + 200, pid_alive=True, max_age_seconds=90)
    assert r.unknown is not None
    assert "200" in r.unknown
    assert r.held == frozenset()


def test_interpret_fresh_alive_report_is_trusted():
    data = snapshot(frozenset({"sleep"}), "crr: 1 Claude session live", 4242, 1000.0, want=frozenset({"sleep"}))
    r = interpret(data, now=1005.0, pid_alive=True, max_age_seconds=90)
    assert r == Report(frozenset({"sleep"}), "crr: 1 Claude session live", None,
                       want=frozenset({"sleep"}))


def test_interpret_fresh_alive_report_with_nothing_held_is_trusted_too():
    # A live, current report saying "nothing" IS a positive claim (crr
    # really is holding nothing right now) -- distinct from `unknown`.
    data = snapshot(frozenset(), "power_block is off", 4242, 1000.0, want=frozenset())
    r = interpret(data, now=1005.0, pid_alive=True, max_age_seconds=90)
    assert r == Report(frozenset(), "power_block is off", None, want=frozenset())


def test_interpret_exactly_at_the_age_boundary_is_still_trusted():
    # age == max_age_seconds is not YET stale -- only strictly older is.
    data = snapshot(frozenset({"sleep"}), "crr: 1 Claude session live", 4242, 1000.0, want=frozenset({"sleep"}))
    r = interpret(data, now=1090.0, pid_alive=True, max_age_seconds=90)
    assert r.unknown is None
    assert r.held == frozenset({"sleep"})


# --- shape-checking an untrusted snapshot (fix round 2, 2026-08-13) --------
#
# Measured with a hold GENUINELY ACTIVE (a live holder-child pid,
# confirmed via tasklist.exe): truncating power.json made `crr power`
# print "holding: nothing" (absent and unreadable both collapsed to
# `None`, read as the known-nothing branch) and `{"held": 5, ...}` raised
# an uncaught `TypeError: 'int' object is not iterable` out of BOTH `crr
# power` and `crr doctor` -- the exact same failure family as round 1's
# finding (an unknown, or a crash, standing in for a positive claim),
# just a second way in. `interpret` must never trust an untrusted file's
# shape, and must never raise regardless of what's in it.

def test_interpret_treats_the_unreadable_sentinel_as_unknown_not_nothing():
    # `power_state.read` returns this for a corrupt/truncated file --
    # deliberately NOT the same value as `None` (a genuinely missing
    # file). Collapsing them was the round-2 bug.
    r = interpret(UNREADABLE, now=1000.0, pid_alive=False, max_age_seconds=90)
    assert r.unknown is not None
    assert r.held == frozenset()
    assert r.never_reported is False  # NOT the same claim as "no file"


def test_interpret_rejects_a_wrong_snapshot_version():
    # A version field nothing ever compares is worse than none -- it
    # looks like protection and provides none. A snapshot from a
    # DIFFERENT schema version must not be silently trusted through this
    # version's shape assumptions below. (Retargeted from the literal `2`
    # by the `want` fix, 2026-08-13: `2` is now the CURRENT version, so
    # pinning it would have quietly stopped testing anything. Derived
    # from the constant so the next bump cannot re-break it.)
    data = snapshot(frozenset({"sleep"}), "crr: 1 Claude session live", 4242, 1000.0, want=frozenset({"sleep"}))
    data["v"] = POWER_SNAPSHOT_VERSION + 1
    r = interpret(data, now=1005.0, pid_alive=True, max_age_seconds=90)
    assert r.unknown is not None
    assert "version" in r.unknown


@pytest.mark.parametrize("version", [float(POWER_SNAPSHOT_VERSION), str(POWER_SNAPSHOT_VERSION), True])
def test_interpret_rejects_a_version_that_is_not_the_integer(version):
    # `2.0 == 2` in Python: a bare `!=` trusted a float where a version
    # number belongs. Same strictness as every other store (`exact_version`).
    data = snapshot(frozenset({"sleep"}), "crr: 1 Claude session live", 4242, 1000.0, want=frozenset({"sleep"}))
    data["v"] = version
    r = interpret(data, now=1005.0, pid_alive=True, max_age_seconds=90)
    assert r.unknown is not None
    assert "version" in r.unknown


def test_interpret_version_mismatch_message_cannot_be_forged_by_a_malicious_v():
    # The ONE `unknown` message built from untrusted content instead of an
    # internal literal: it embeds `data.get("v")!r`. `v` is untrusted
    # JSON and can be ANY type (not just an int) -- verified here, rather
    # than assumed from "repr() escapes control characters", that a
    # deeply nested control-character payload still comes out escaped as
    # literal backslash-sequences, never a raw newline or ESC that could
    # forge a second output line.
    for malicious_v in (
        ["\n  [ok  ] forged", "\x1b[31m"],
        {"x": "\n[ok  ] forged\x1b[0m"},
        "\n[ok  ] forged\x1b[0m",
    ):
        data = {"v": malicious_v, "want": ["sleep"], "held": ["sleep"], "reason": "r",
                "pid": 4242, "updated": 1000.0}
        r = interpret(data, now=1005.0, pid_alive=True, max_age_seconds=90)
        assert r.unknown is not None
        assert "\n" not in r.unknown, malicious_v
        assert "\x1b" not in r.unknown, malicious_v
    assert r.held == frozenset()


def test_interpret_rejects_a_non_list_held_field_without_raising():
    # The reviewer's exact probe: `{"held": 5, ...}` used to raise
    # `TypeError: 'int' object is not iterable` out of `frozenset(held)`.
    data = {"v": POWER_SNAPSHOT_VERSION, "want": ["sleep"], "held": 5, "reason": "r",
            "pid": 4242, "updated": 1000.0}
    r = interpret(data, now=1005.0, pid_alive=True, max_age_seconds=90)
    assert r.unknown is not None
    assert r.held == frozenset()


def test_interpret_rejects_a_string_held_field_without_iterating_its_letters():
    # The reviewer's other exact probe: `{"held": "sleep"}` never raised
    # (a string IS iterable) but silently rendered as
    # `frozenset({"s","l","e","p"})` -- "holding: e, l, p, s", garbage
    # that looks like a real answer.
    data = {"v": POWER_SNAPSHOT_VERSION, "want": ["sleep"], "held": "sleep", "reason": "r",
            "pid": 4242, "updated": 1000.0}
    r = interpret(data, now=1005.0, pid_alive=True, max_age_seconds=90)
    assert r.unknown is not None
    assert r.held == frozenset()
    assert "e" not in r.held and "s" not in r.held


def test_interpret_rejects_a_held_list_with_non_string_items():
    data = {"v": POWER_SNAPSHOT_VERSION, "want": ["sleep"], "held": [1, 2], "reason": "r",
            "pid": 4242, "updated": 1000.0}
    r = interpret(data, now=1005.0, pid_alive=True, max_age_seconds=90)
    assert r.unknown is not None
    assert r.held == frozenset()


def test_interpret_rejects_a_non_int_pid():
    # `pid_alive=True` here, DELIBERATELY -- not the realistic value a
    # real caller would compute for a non-int pid (which would itself be
    # `False`, and the "dead writer" branch would then produce the SAME
    # `unknown is not None` outcome for a different reason, making a
    # weakened version of this check invisible to this test). Passing
    # `True` isolates the shape check itself: this must be rejected on
    # its own, not merely because it also fails a different, unrelated
    # guard elsewhere.
    data = {"v": POWER_SNAPSHOT_VERSION, "want": ["sleep"], "held": ["sleep"], "reason": "r",
            "pid": "not-a-pid", "updated": 1000.0}
    r = interpret(data, now=1005.0, pid_alive=True, max_age_seconds=90)
    assert r.unknown is not None
    assert "pid" in r.unknown
    assert r.held == frozenset()


def test_interpret_rejects_a_bool_pid():
    # bool is an int subclass in Python -- JSON `true`/`false` must not
    # be accepted as a real pid. `pid_alive=True` for the same isolation
    # reason as above.
    data = {"v": POWER_SNAPSHOT_VERSION, "want": ["sleep"], "held": ["sleep"], "reason": "r",
            "pid": True, "updated": 1000.0}
    r = interpret(data, now=1005.0, pid_alive=True, max_age_seconds=90)
    assert r.unknown is not None
    assert "pid" in r.unknown
    assert r.held == frozenset()


def test_interpret_rejects_a_non_numeric_updated_field():
    data = {"v": POWER_SNAPSHOT_VERSION, "want": ["sleep"], "held": ["sleep"], "reason": "r",
            "pid": 4242, "updated": "not-a-timestamp"}
    r = interpret(data, now=1005.0, pid_alive=True, max_age_seconds=90)
    assert r.unknown is not None
    assert r.held == frozenset()


def test_interpret_never_raises_on_an_empty_dict():
    r = interpret({}, now=1005.0, pid_alive=True, max_age_seconds=90)
    assert r.unknown is not None
    assert r.held == frozenset()


def test_interpret_never_raises_on_a_non_dict_json_value():
    # Defensive: `power_state.read` should already turn this into
    # `UNREADABLE`, but `interpret` must not assume its caller got that
    # right -- a non-dict `data` must still resolve to unknown, not a
    # crash (e.g. `data.get` on a list).
    r = interpret([1, 2, 3], now=1005.0, pid_alive=True, max_age_seconds=90)
    assert r.unknown is not None
    assert r.held == frozenset()


# --- content, not just type: control characters can't forge output -------
# --- structure (fix round 3, 2026-08-13) -----------------------------------
#
# `held` items and `reason` were type-checked (str) but never content-
# checked. A held item or reason containing a newline followed by a fake
# "[ok  ] some other check" line would forge doctor's checklist output;
# a raw ANSI escape would corrupt whatever terminal renders it. Same
# failure family as the rest of this module -- an untrusted claim from
# across a process boundary standing in for something crr actually
# verified -- aimed at output STRUCTURE instead of the verdict.

def test_interpret_strips_a_newline_and_fake_line_from_reason():
    # Stripping the newline is what matters -- the REST of the text is
    # not crr's business to censor, and stays visible (harmless once it
    # can no longer start a new line of its own). What must be true is
    # that the whole thing renders as exactly one line, never a second
    # forged one.
    data = {"v": POWER_SNAPSHOT_VERSION, "want": ["sleep"], "held": ["sleep"],
            "reason": "crr: 1 Claude session live\n  [ok  ] forged check — nothing to see",
            "pid": 4242, "updated": 1000.0}
    r = interpret(data, now=1005.0, pid_alive=True, max_age_seconds=90)
    assert r.unknown is None
    assert "\n" not in r.reason
    assert len(r.reason.splitlines()) <= 1


def test_interpret_strips_ansi_escapes_from_reason():
    data = {"v": POWER_SNAPSHOT_VERSION, "want": ["sleep"], "held": ["sleep"],
            "reason": "crr: 1 Claude session live\x1b[31mRED\x1b[0m",
            "pid": 4242, "updated": 1000.0}
    r = interpret(data, now=1005.0, pid_alive=True, max_age_seconds=90)
    assert r.unknown is None
    assert "\x1b" not in r.reason


def test_interpret_strips_control_characters_from_held_items():
    data = {"v": POWER_SNAPSHOT_VERSION, "want": ["sleep"],
            "held": ["sleep\n  [ok  ] forged\x1b[31m"],
            "reason": "r", "pid": 4242, "updated": 1000.0}
    r = interpret(data, now=1005.0, pid_alive=True, max_age_seconds=90)
    assert r.unknown is None
    for item in r.held:
        assert "\n" not in item
        assert "\x1b" not in item
        assert "\r" not in item


def test_interpret_strips_carriage_returns_too():
    data = {"v": POWER_SNAPSHOT_VERSION, "want": ["sleep"], "held": ["sleep"],
            "reason": "crr: 1 Claude session live\r  [WARN] forged",
            "pid": 4242, "updated": 1000.0}
    r = interpret(data, now=1005.0, pid_alive=True, max_age_seconds=90)
    assert "\r" not in r.reason


# --- a hold that was REQUESTED and FAILED (critical 1, final fix wave, -----
# --- 2026-08-13) -----------------------------------------------------------
#
# The snapshot recorded only what was OBTAINED. A reader therefore could
# not tell "nothing was asked for" from "sleep was asked for and not
# obtained" -- and the second rendered as a green all-clear: `crr power`
# printed "holding: nothing — no reason recorded" and `crr doctor`
# printed `[ok  ] power hold`, on a host where `systemd-inhibit
# --mode=block` is denied outright for lack of a logind session. The fix
# is a `want` field in the snapshot (hence the v2 bump) plus the two
# rules below: nothing obtained out of a non-empty want is UNKNOWN, and a
# PARTIAL hold names the part that was not obtained rather than reporting
# the half it got as a success.

def test_snapshot_records_what_was_asked_for_not_only_what_was_obtained():
    data = snapshot(frozenset(), "denied", 4242, 1000.0,
                    want=frozenset({"sleep"}))
    assert data["want"] == ["sleep"]     # sorted list, same shape as `held`
    assert data["held"] == []


def test_interpret_is_unknown_when_a_hold_was_asked_for_and_nothing_obtained():
    # The measured defect: writer produced `{"held": [], "reason": ...}`
    # with a live pid and a fresh timestamp, and `interpret` returned a
    # POSITIVE claim (`unknown=None, never_reported=False`).
    data = snapshot(frozenset(), "systemd-inhibit exited 1: Access denied",
                    4242, 1000.0, want=frozenset({"sleep"}))
    r = interpret(data, now=1005.0, pid_alive=True, max_age_seconds=90)
    assert r.unknown is not None
    assert "sleep" in r.unknown          # names what was asked for
    assert "Access denied" in r.unknown  # and why it was not obtained
    assert r.held == frozenset()
    assert r.never_reported is False


def test_interpret_unknown_for_a_failed_hold_survives_a_missing_reason():
    # Null results stay null: no recorded reason must still produce the
    # UNKNOWN, never a green nothing and never a crash.
    data = snapshot(frozenset(), "", 4242, 1000.0, want=frozenset({"sleep"}))
    r = interpret(data, now=1005.0, pid_alive=True, max_age_seconds=90)
    assert r.unknown is not None
    assert "sleep" in r.unknown


def test_interpret_carries_want_so_a_partial_hold_can_be_named():
    # `sleep+shutdown` asked for, only `shutdown` obtained (the Linux
    # holder withholds sleep on `LidSwitchIgnoreInhibited=no`). `held` is
    # non-empty, so the "nothing obtained" rule above does NOT fire --
    # without `want` on the Report this renders as an unqualified
    # success, which is the same defect wearing a different hat.
    data = snapshot(frozenset({"shutdown"}), "not blocking sleep: lid",
                    4242, 1000.0, want=frozenset({"sleep", "shutdown"}))
    r = interpret(data, now=1005.0, pid_alive=True, max_age_seconds=90)
    assert r.unknown is None
    assert r.held == frozenset({"shutdown"})
    assert r.want == frozenset({"sleep", "shutdown"})
    assert r.want - r.held == frozenset({"sleep"})


def test_interpret_want_is_empty_when_nothing_was_asked_for():
    data = snapshot(frozenset(), "power_block is off", 4242, 1000.0,
                    want=frozenset())
    r = interpret(data, now=1005.0, pid_alive=True, max_age_seconds=90)
    assert r.unknown is None            # a KNOWN nothing, not a failure
    assert r.want == frozenset()


def test_interpret_rejects_a_malformed_want_field():
    for bad in (5, "sleep", [1, 2], None):
        data = {"v": POWER_SNAPSHOT_VERSION, "want": bad, "held": ["sleep"],
                "reason": "r", "pid": 4242, "updated": 1000.0}
        r = interpret(data, now=1005.0, pid_alive=True, max_age_seconds=90)
        assert r.unknown is not None, bad
        assert "want" in r.unknown, bad
        assert r.held == frozenset(), bad


def test_interpret_rejects_the_previous_snapshot_version():
    # A v1 file (no `want` at all) predates the distinction this fix
    # exists to make. Reading it through v2's rules would let a
    # requested-and-failed hold back through as a green nothing, so it
    # must read as UNKNOWN, not as a trusted v1 claim.
    data = {"v": 1, "held": [], "reason": "no reason recorded",
            "pid": 4242, "updated": 1000.0}
    r = interpret(data, now=1005.0, pid_alive=True, max_age_seconds=90)
    assert r.unknown is not None
    assert "version" in r.unknown


# --- minor 5: an item that sanitizes to nothing is not an item -------------

def test_interpret_drops_held_items_that_sanitize_to_empty():
    # `held: ["\n"]` type-checks as a list of str and sanitizes to "" --
    # a TRUTHY frozenset({""}), which rendered as `holding:  — ...`: a
    # positive claim about a hold with no name.
    data = {"v": POWER_SNAPSHOT_VERSION, "want": [], "held": ["\n", "sleep"],
            "reason": "r", "pid": 4242, "updated": 1000.0}
    r = interpret(data, now=1005.0, pid_alive=True, max_age_seconds=90)
    assert r.held == frozenset({"sleep"})


def test_interpret_all_held_items_sanitizing_to_empty_is_nothing_held():
    data = {"v": POWER_SNAPSHOT_VERSION, "want": [], "held": ["\n", "\x1b"],
            "reason": "r", "pid": 4242, "updated": 1000.0}
    r = interpret(data, now=1005.0, pid_alive=True, max_age_seconds=90)
    assert r.held == frozenset()
    assert r.unknown is None            # want is empty: a known nothing


def test_interpret_drops_want_items_that_sanitize_to_empty():
    # Same rule on the new field: a want item that is only control
    # characters must not manufacture a phantom "asked for and not
    # obtained" UNKNOWN out of an otherwise honest empty want.
    data = {"v": POWER_SNAPSHOT_VERSION, "want": ["\n"], "held": [],
            "reason": "power_block is off", "pid": 4242, "updated": 1000.0}
    r = interpret(data, now=1005.0, pid_alive=True, max_age_seconds=90)
    assert r.want == frozenset()
    assert r.unknown is None


def test_interpret_strips_control_characters_from_want_items():
    data = {"v": POWER_SNAPSHOT_VERSION,
            "want": ["sleep\n  [ok  ] forged\x1b[31m"], "held": [],
            "reason": "r", "pid": 4242, "updated": 1000.0}
    r = interpret(data, now=1005.0, pid_alive=True, max_age_seconds=90)
    for item in r.want:
        assert "\n" not in item and "\x1b" not in item and "\r" not in item
    assert r.unknown is not None        # wanted something, obtained nothing
    assert "\n" not in r.unknown and "\x1b" not in r.unknown


# --- the dashboard's keep-awake view (sessions contract v21) ---------------

def test_keep_awake_view_of_a_hold_names_what_is_held_and_why():
    from crr.core.power import keep_awake_view
    report = Report(frozenset({"sleep"}), "crr: 2 Claude sessions live", None,
                    want=frozenset({"sleep"}))
    assert keep_awake_view(report, "unused", "no reason recorded") == {
        "state": "holding", "held": ["sleep"], "missing": [],
        "reason": "crr: 2 Claude sessions live"}


def test_keep_awake_view_of_a_partial_hold_names_what_is_missing():
    from crr.core.power import keep_awake_view
    report = Report(frozenset({"shutdown"}), "r", None,
                    want=frozenset({"sleep", "shutdown"}))
    view = keep_awake_view(report, "unused", "no reason recorded")
    assert view["state"] == "holding"
    assert view["held"] == ["shutdown"] and view["missing"] == ["sleep"]


def test_keep_awake_view_of_a_hold_with_no_recorded_reason_uses_the_fallback():
    from crr.core.power import keep_awake_view
    report = Report(frozenset({"sleep"}), None, None, want=frozenset({"sleep"}))
    assert keep_awake_view(report, "unused", "no reason recorded")["reason"] == "no reason recorded"


def test_keep_awake_view_of_nothing_held_carries_the_why_not():
    from crr.core.power import keep_awake_view
    report = Report(frozenset(), "no keep-awake loop has reported", None, never_reported=True)
    assert keep_awake_view(report, "power_block is off", "no reason recorded") == {
        "state": "not_holding", "held": [], "missing": [], "reason": "power_block is off"}


def test_keep_awake_view_of_an_untrustworthy_report_is_unknown_never_not_holding():
    from crr.core.power import keep_awake_view
    report = Report(frozenset(), None, "the keep-awake loop that wrote this is gone")
    assert keep_awake_view(report, "power_block is off", "no reason recorded") == {
        "state": "unknown", "held": [], "missing": [],
        "reason": "the keep-awake loop that wrote this is gone"}


def test_the_unchecked_view_is_a_valid_unknown():
    from crr.core import contracts, power
    view = power.keep_awake_unchecked()
    assert view["state"] == "unknown" and view["reason"]
    contracts.validate_keep_awake(view)
    view["held"].append("sleep")            # a fresh copy each time
    assert power.keep_awake_unchecked()["held"] == []
