"""Contract-validator tests (audit P7 — Contracted outputs).

These are the scaffold's first test fixtures per ROADMAP Phase 0. They
prove the versioned contracts *bite*: the same validators the server can
run in debug mode reject malformed journal entries and API payloads, so a
stored/served shape from an old version is distinguishable from a current
one.
"""

import copy

import pytest

from crr.core import contracts


# --------------------------------------------------------------------------
# Canonical valid fixtures (the v1 shapes, exactly)
# --------------------------------------------------------------------------


def _keep_awake(**over):
    view = {"state": "unknown", "held": [], "missing": [], "reason": "not checked"}
    view.update(over)
    return view

def _journal_entry():
    return {
        "v": 1,
        "pid": 12345,
        "boot_id": "b8f3c0de-0000-4000-8000-000000000000",
        "cwd": "/home/u/project",
        "host": "tmux",
        "shell": "zsh",
        "claude": {
            "session_id": "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d",
            "sid_source": "injected",
            "started": "2026-07-23T00:00:00Z",
        },
        "last_cmd": "claude",
        "tmux_session": None,
        "revive_strikes": 0,
        "updated": "2026-07-23T00:00:00Z",
    }


def _session_card():
    return {
        "pid": 12345,
        "state": "ghost",
        "cwd": "/home/u/project",
        "shell": "zsh",
        "host": "tmux",
        "session_id": "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d",
        "sid_source": "guessed",
        "sid8": "8a1b2c3d",
        "last_prompt": "fix the reviver give-up guard",
        "last_reply": "…so the guard now caps at two attempts.",
        "title": "Fix the reviver give-up guard",
        "slug": "majestic-zooming-wren",
        "model": "claude-opus-4-8",
        "duplicate_group": None,
        "tmux_session": None,
        "updated": "2026-07-23T00:00:00Z",
        "last_active": "2026-07-23T00:00:00Z",
        "context_pressure": "ok",
        "remote_control": "reachable",
        "waiting_for": "",
        "autokick": "on",
        "adopted": False,
        "running_elsewhere": False,
        "can_take_over": False,
        "conflict": False,
        "attached": False,
        "skip_permissions": False,
        "revive_strikes": 0,
        "claude_version": None,
        "attention": None,
    }


def _archive_record():
    return {
        "v": 1,
        "reason": "superseded-on-register",
        "archived_at": "2026-07-24T00:00:00Z",
        "entry": _journal_entry(),
    }


def _sessions_payload():
    return {
        "contract": contracts.SESSIONS_CONTRACT_VERSION,
        "sessions": [_session_card()],
        "auth_state": "unknown",
        "auth_expires_in_seconds": None,
        "auth_reauth_url": None,
        "auth_source": "none",
        "auth_reauth_state": "none",
        "keep_awake": _keep_awake(),
        "attention_hook_installed": None,
    }


def _diagnostics_payload():
    return {
        "contract": contracts.DIAGNOSTICS_CONTRACT_VERSION,
        "source": "journald",
        "summary": ["Out-of-memory: the host ran low on memory."],
        "boots": [{"index": -1, "boot_id": "…", "start": "…", "stop": "…"}],
        "prev_boot_errors": ["oom-killer: killed process 4242"],
        "host_events": ["reboot at 03:14"],
        "degraded": [],
        "params": {"lookback_boots": 1, "event_cap": 50, "line_cap": 200, "timeout_seconds": 5},
    }


# --------------------------------------------------------------------------
# Version constants exist and are integers
# --------------------------------------------------------------------------

def test_version_constants_are_ints():
    assert isinstance(contracts.JOURNAL_SCHEMA_VERSION, int)
    assert isinstance(contracts.SESSIONS_CONTRACT_VERSION, int)
    assert isinstance(contracts.DIAGNOSTICS_CONTRACT_VERSION, int)


# --------------------------------------------------------------------------
# Journal schema v1
# --------------------------------------------------------------------------

def test_valid_journal_entry_passes():
    contracts.validate_journal_entry(_journal_entry())  # must not raise


def test_journal_wrong_version_rejected():
    e = _journal_entry()
    e["v"] = 999
    with pytest.raises(contracts.ContractError):
        contracts.validate_journal_entry(e)


def test_journal_missing_required_key_rejected():
    e = _journal_entry()
    del e["boot_id"]
    with pytest.raises(contracts.ContractError):
        contracts.validate_journal_entry(e)


def test_journal_unknown_key_rejected():
    e = _journal_entry()
    e["surprise"] = "extra"
    with pytest.raises(contracts.ContractError):
        contracts.validate_journal_entry(e)


def test_journal_bad_host_enum_rejected():
    e = _journal_entry()
    e["host"] = "carrier-pigeon"
    with pytest.raises(contracts.ContractError):
        contracts.validate_journal_entry(e)


def test_journal_bad_sid_source_rejected():
    e = _journal_entry()
    e["claude"]["sid_source"] = "vibes"
    with pytest.raises(contracts.ContractError):
        contracts.validate_journal_entry(e)


def test_journal_claude_missing_key_rejected():
    e = _journal_entry()
    del e["claude"]["session_id"]
    with pytest.raises(contracts.ContractError):
        contracts.validate_journal_entry(e)


def test_journal_rejects_path_traversal_sid():
    """[bug 2026-07-29] sid '../tabs/99' escaped the archive dir on write."""
    entry = _journal_entry()
    entry["claude"] = {"session_id": "../tabs/99", "sid_source": "guessed",
                       "started": "2026-07-30T00:00:00+00:00"}
    with pytest.raises(contracts.ContractError):
        contracts.validate_journal_entry(entry)


def test_journal_rejects_glob_sid():
    entry = _journal_entry()
    entry["claude"] = {"session_id": "*", "sid_source": "guessed",
                       "started": "2026-07-30T00:00:00+00:00"}
    with pytest.raises(contracts.ContractError):
        contracts.validate_journal_entry(entry)


def test_valid_session_id_accepts_uuid_rejects_junk():
    assert contracts.valid_session_id("2f5c9a10-3e4b-4d6c-9f2a-1b7e8c0d4a55")
    for bad in ("", "abc", "../x", "2f5c9a10", None, 42,
                "2f5c9a10-3e4b-4d6c-9f2a-1b7e8c0d4a55/../x",
                # `match` alone would let a trailing newline sneak through
                # `$`; the shape pin must reject it (fullmatch, not match).
                "2f5c9a10-3e4b-4d6c-9f2a-1b7e8c0d4a55\n"):
        assert not contracts.valid_session_id(bad)


def test_journal_claude_may_be_null():
    # A shell registers at start, before any claude launches: claude=null
    # is the honest "no rescuable session yet" state.
    e = _journal_entry()
    e["claude"] = None
    contracts.validate_journal_entry(e)  # must not raise


def test_journal_claude_missing_key_still_rejected_when_present():
    # Nullable does not mean "anything goes" — a partial claude object is
    # still invalid.
    e = _journal_entry()
    del e["claude"]["sid_source"]
    with pytest.raises(contracts.ContractError):
        contracts.validate_journal_entry(e)


def test_journal_pid_must_be_int():
    e = _journal_entry()
    e["pid"] = "12345"
    with pytest.raises(contracts.ContractError):
        contracts.validate_journal_entry(e)


def test_journal_revive_strikes_required_and_int():
    e = _journal_entry()
    del e["revive_strikes"]
    with pytest.raises(contracts.ContractError):
        contracts.validate_journal_entry(e)


def test_journal_revive_strikes_rejects_non_int():
    e = _journal_entry()
    e["revive_strikes"] = "3"
    with pytest.raises(contracts.ContractError):
        contracts.validate_journal_entry(e)


def test_journal_pid_true_bool_rejected():
    # bool is a subclass of int, so isinstance(True, int) is True. A pid of
    # True/False is nonsense and must be rejected, not silently accepted.
    e = _journal_entry()
    e["pid"] = True
    with pytest.raises(contracts.ContractError):
        contracts.validate_journal_entry(e)


# --------------------------------------------------------------------------
# Journal schema v2 — skip_permissions in claude sub-object
# --------------------------------------------------------------------------

def _journal_entry_v2():
    e = _journal_entry()
    e["v"] = 2
    e["claude"]["skip_permissions"] = False
    return e


def test_journal_v2_entry_accepted():
    contracts.validate_journal_entry(_journal_entry_v2())


def test_journal_v1_entry_still_accepted():
    contracts.validate_journal_entry(_journal_entry())


def test_journal_v2_skip_permissions_must_be_bool():
    e = _journal_entry_v2()
    e["claude"]["skip_permissions"] = "yes"
    with pytest.raises(contracts.ContractError):
        contracts.validate_journal_entry(e)


def test_journal_v2_rejects_claude_without_skip_permissions():
    e = _journal_entry_v2()
    del e["claude"]["skip_permissions"]
    with pytest.raises(contracts.ContractError):
        contracts.validate_journal_entry(e)


def test_journal_v1_claude_rejects_extra_key():
    e = _journal_entry()
    e["claude"]["skip_permissions"] = False
    with pytest.raises(contracts.ContractError):
        contracts.validate_journal_entry(e)


def _journal_entry_v3():
    e = _journal_entry_v2()
    e["v"] = 3
    e["revived_tx_mtime"] = None
    return e


def test_journal_v3_entry_accepted():
    contracts.validate_journal_entry(_journal_entry_v3())


def test_journal_v3_accepts_float_revived_tx_mtime():
    e = _journal_entry_v3()
    e["revived_tx_mtime"] = 1724900000.5
    contracts.validate_journal_entry(e)


def test_journal_v3_rejects_missing_revived_tx_mtime():
    e = _journal_entry_v3()
    del e["revived_tx_mtime"]
    with pytest.raises(contracts.ContractError):
        contracts.validate_journal_entry(e)


def test_journal_v3_rejects_non_numeric_revived_tx_mtime():
    e = _journal_entry_v3()
    e["revived_tx_mtime"] = "yesterday"
    with pytest.raises(contracts.ContractError):
        contracts.validate_journal_entry(e)


def test_journal_v3_rejects_bool_revived_tx_mtime():
    # bool is an int subclass; a True here is a bug, not a timestamp.
    e = _journal_entry_v3()
    e["revived_tx_mtime"] = True
    with pytest.raises(contracts.ContractError):
        contracts.validate_journal_entry(e)


def test_journal_v2_rejects_revived_tx_mtime():
    # The stamp is a v3 concept; a v2 entry carrying it has drifted.
    e = _journal_entry_v2()
    e["revived_tx_mtime"] = None
    with pytest.raises(contracts.ContractError):
        contracts.validate_journal_entry(e)


def test_new_entry_is_v5_with_null_stamps_and_no_claimed_origin(tmp_path):
    from crr.core.journal import new_entry
    e = new_entry(pid=7, cwd="/home/u/p", host="tmux", shell="zsh",
                  boot_id="b", now="2026-08-29T00:00:00Z")
    assert e["v"] == contracts.JOURNAL_SCHEMA_VERSION == 5
    assert e["revived_tx_mtime"] is None
    assert e["revived_boot"] is None
    # Nothing said how this entry began, so nothing is claimed.
    assert e["origin"] is None


def test_v3_entry_without_revived_boot_is_still_valid():
    # Entries journaled before #138 stay readable as-is.
    contracts.validate_journal_entry(_journal_entry_v3())


def test_v4_entry_requires_revived_boot():
    e = _journal_entry_v3()
    e["v"] = 4
    with pytest.raises(contracts.ContractError):
        contracts.validate_journal_entry(e)


def _journal_entry_v4():
    e = _journal_entry_v3()
    e.update(v=4, revived_boot=None, revived_at=None, host_deaths=0)
    return e


def test_v4_host_deaths_must_be_an_int():
    e = _journal_entry_v4()
    e["host_deaths"] = None
    with pytest.raises(contracts.ContractError):
        contracts.validate_journal_entry(e)


def test_v4_revived_at_must_be_a_string_or_null():
    e = _journal_entry_v4()
    e["revived_at"] = 5
    with pytest.raises(contracts.ContractError):
        contracts.validate_journal_entry(e)


def test_v4_revived_boot_must_be_a_string_or_null():
    e = _journal_entry_v4()
    e["revived_boot"] = 12
    with pytest.raises(contracts.ContractError):
        contracts.validate_journal_entry(e)
    e["revived_boot"] = "k@1"
    contracts.validate_journal_entry(e)


def test_upgrade_entry_brings_v3_to_current_with_unknown_revived_boot():
    from crr.core.journal import upgrade_entry
    up = upgrade_entry(_journal_entry_v3())
    contracts.validate_journal_entry(up)
    assert up["v"] == contracts.JOURNAL_SCHEMA_VERSION
    assert up["revived_boot"] is None
    assert up["revived_at"] is None
    assert up["host_deaths"] == 0
    assert up["origin"] is None


# --- v5: origin (how crr knows an entry began) -----------------------------

def _journal_entry_v5(origin=None):
    e = _journal_entry_v4()
    e.update(v=5, origin=origin)
    return e


def test_v4_entry_without_origin_is_still_valid():
    # Entries journaled before the new-session limit stay readable as-is.
    contracts.validate_journal_entry(_journal_entry_v4())


def test_v4_entry_may_not_carry_an_origin():
    # A key a version does not define is an unknown key, not a bonus.
    e = _journal_entry_v4()
    e["origin"] = "new-session"
    with pytest.raises(contracts.ContractError):
        contracts.validate_journal_entry(e)


def test_v5_entry_requires_origin():
    e = _journal_entry_v4()
    e["v"] = 5
    with pytest.raises(contracts.ContractError):
        contracts.validate_journal_entry(e)


def test_v5_origin_is_null_or_a_known_origin():
    contracts.validate_journal_entry(_journal_entry_v5(None))
    contracts.validate_journal_entry(_journal_entry_v5("new-session"))
    assert contracts.JOURNAL_ORIGINS == ("new-session",)
    for bad in ("dashboard", "", True, 1, ["new-session"]):
        with pytest.raises(contracts.ContractError):
            contracts.validate_journal_entry(_journal_entry_v5(bad))


def test_a_journal_version_from_the_future_is_refused():
    e = _journal_entry_v5()
    e["v"] = 6
    with pytest.raises(contracts.ContractError):
        contracts.validate_journal_entry(e)


def test_upgrade_entry_keeps_an_origin_already_recorded():
    from crr.core.journal import upgrade_entry
    up = upgrade_entry(_journal_entry_v5("new-session"))
    contracts.validate_journal_entry(up)
    assert up["origin"] == "new-session"
    # ...and gives a v4 entry the honest null.
    assert upgrade_entry(_journal_entry_v4())["origin"] is None


def test_new_entry_records_the_origin_it_is_given():
    from crr.core.journal import new_entry
    e = new_entry(pid=7, cwd="/home/u/p", host="tmux", shell="zsh", boot_id="b",
                  now="2026-08-29T00:00:00Z", origin="new-session")
    assert e["origin"] == "new-session"
    with pytest.raises(contracts.ContractError):
        new_entry(pid=7, cwd="/home/u/p", host="tmux", shell="zsh", boot_id="b",
                  now="2026-08-29T00:00:00Z", origin="somewhere")


def test_upgrade_entry_brings_v1_to_current_schema():
    from crr.core.journal import upgrade_entry
    up = upgrade_entry(_journal_entry())
    contracts.validate_journal_entry(up)
    assert up["v"] == contracts.JOURNAL_SCHEMA_VERSION
    assert up["revived_tx_mtime"] is None
    assert up["claude"]["skip_permissions"] is False


def test_upgrade_entry_preserves_existing_values():
    from crr.core.journal import upgrade_entry
    e = _journal_entry_v3()
    e["revived_tx_mtime"] = 123.0
    e["claude"]["skip_permissions"] = True
    up = upgrade_entry(e)
    assert up["revived_tx_mtime"] == 123.0
    assert up["claude"]["skip_permissions"] is True


def test_archive_with_v1_embedded_entry_still_validates():
    record = _archive_record()
    assert record["entry"]["v"] == 1
    contracts.validate_archive_record(record)


# --------------------------------------------------------------------------
# /api/sessions
# --------------------------------------------------------------------------

def test_valid_sessions_payload_passes():
    contracts.validate_sessions_payload(_sessions_payload())


def test_sessions_contract_version_is_24():
    # v4 adds last_active (T-A) + context_pressure (F2) to the session card.
    # v7 adds remote_control (spec 2026-08-07 — dropped-Remote-Control watchdog).
    # v8 adds autokick (same spec, Slice 3).
    # v9 widens both enums with `unknown` (#33 remote_control, #39
    # context_pressure) — no new key, but a v8 consumer has no case for the
    # new member, so the version must move.
    # v10 adds `adopted` and the `degraded` autokick state (#40).
    # v11 adds the `parked` display state (spec 2026-08-09, Phase 0) — same
    # shape of change as v9: no new key, one enum widens, and a v10 consumer
    # has no case for the new member.
    # v12 REPLACES remote_control's enum wholesale (off/ok/dropped ->
    # reachable/unreachable) and adds waiting_for (spec 2026-08-09,
    # Phases 1-3). The only bump so far that RETIRES members: a v11
    # consumer has no case for "unreachable" AND its `dropped` branch is
    # now dead code, so this one is not a widening.
    # v14 adds `attached` (#32) — a new bool key on the card (a parked
    # session the user has already reopened), so a v13 consumer is missing it.
    # v15 adds `auth_state`, `auth_expires_in_seconds`, `auth_reauth_url` to
    # the PAYLOAD (spec 2026-08-21) — global OAuth state, not per-card.
    # v16 adds `skip_permissions` (bool) to the card — toggleable from the
    # dashboard.
    # v17 adds `revive_strikes` (int) to the card — reviver hardening (spec
    # 2026-08-29): strike escalation is user-visible.
    # v18 adds `auth_source` to the PAYLOAD (keychain-blind reauth, spec
    # 2026-09-17). `auth_state` gained a SECOND source — `claude auth
    # status --json`, for hosts that keep no credentials file (macOS
    # Keychain, relocated $CLAUDE_CONFIG_DIR, enterprise gateway), where
    # detection used to be permanently blind — and the two sources are not
    # interchangeable: only `credentials_file` carries timestamps. A v17
    # consumer would read a `cli_probe` "expired" as if a countdown came
    # with it.
    # v20 adds `auth_reauth_state` to the PAYLOAD: the dashboard reauth's
    # own state, so a modal left open learns its sign-in timed out (#94).
    # v21 adds `keep_awake` to the PAYLOAD: whether crr is holding the machine
    # awake and why (or why not), for the dashboard's header badge.
    # v22 adds `claude_version` to the CARD: the Claude Code version the
    # session's running process reports, or null.
    # v23: reserved (held by parallel work).
    # v24 adds `attention` to the CARD (waiting on the person, from the
    # opt-in Notification hook) and `attention_hook_installed` to the PAYLOAD.
    assert contracts.SESSIONS_CONTRACT_VERSION == 24


def test_states_enum_includes_parked():
    assert contracts.STATES == ("live", "ghost", "crashed", "parked")


def test_a_parked_card_validates():
    # The gap Task 1 opened: `status.assemble_sessions` can emit
    # state="parked" for an entry the reviver put in a live tmux session,
    # and until STATES widened its own validator rejected that card.
    p = _sessions_payload()
    p["sessions"][0]["state"] = "parked"
    contracts.validate_sessions_payload(p)


def test_sessions_wrong_contract_version_rejected():
    p = _sessions_payload()
    p["contract"] = 999
    with pytest.raises(contracts.ContractError):
        contracts.validate_sessions_payload(p)


def test_sessions_bad_state_enum_rejected():
    p = _sessions_payload()
    p["sessions"][0]["state"] = "healthy"
    with pytest.raises(contracts.ContractError):
        contracts.validate_sessions_payload(p)


def test_sessions_card_missing_sid_source_rejected():
    # sid_source is the audit P3 provenance field; it must be contracted.
    p = _sessions_payload()
    del p["sessions"][0]["sid_source"]
    with pytest.raises(contracts.ContractError):
        contracts.validate_sessions_payload(p)


def test_sessions_card_unknown_key_rejected():
    p = _sessions_payload()
    p["sessions"][0]["extra"] = 1
    with pytest.raises(contracts.ContractError):
        contracts.validate_sessions_payload(p)


def test_sessions_card_missing_model_rejected():
    # model (task #13) is a contracted card field, like last_prompt.
    p = _sessions_payload()
    del p["sessions"][0]["model"]
    with pytest.raises(contracts.ContractError):
        contracts.validate_sessions_payload(p)


def test_sessions_card_model_must_be_str():
    p = _sessions_payload()
    p["sessions"][0]["model"] = 5
    with pytest.raises(contracts.ContractError):
        contracts.validate_sessions_payload(p)


def test_session_card_rejects_non_string_tmux_session():
    card = _session_card()
    card["tmux_session"] = 7
    with pytest.raises(contracts.ContractError):
        contracts.validate_session_card(card)


def test_sessions_card_missing_last_active_rejected():
    # last_active (Slice A, T-A) is a contracted card field.
    p = _sessions_payload()
    del p["sessions"][0]["last_active"]
    with pytest.raises(contracts.ContractError):
        contracts.validate_sessions_payload(p)


def test_sessions_card_last_active_must_be_str():
    p = _sessions_payload()
    p["sessions"][0]["last_active"] = 5
    with pytest.raises(contracts.ContractError):
        contracts.validate_sessions_payload(p)


def test_sessions_card_missing_context_pressure_rejected():
    # context_pressure (Slice A, F2) is a contracted card field.
    p = _sessions_payload()
    del p["sessions"][0]["context_pressure"]
    with pytest.raises(contracts.ContractError):
        contracts.validate_sessions_payload(p)


def test_sessions_card_bad_context_pressure_enum_rejected():
    p = _sessions_payload()
    p["sessions"][0]["context_pressure"] = "overflowing"
    with pytest.raises(contracts.ContractError):
        contracts.validate_sessions_payload(p)


def test_sessions_card_missing_remote_control_rejected():
    # remote_control (spec 2026-08-07) is a contracted card field.
    p = _sessions_payload()
    del p["sessions"][0]["remote_control"]
    with pytest.raises(contracts.ContractError):
        contracts.validate_sessions_payload(p)


def test_sessions_card_bad_remote_control_enum_rejected():
    p = _sessions_payload()
    p["sessions"][0]["remote_control"] = "connected"
    with pytest.raises(contracts.ContractError):
        contracts.validate_sessions_payload(p)


def test_remote_control_states_are_the_reachability_triple():
    assert contracts.REMOTE_CONTROL_STATES == ("unknown", "reachable", "unreachable")


def test_remote_control_unknown_and_unreachable_are_both_present_and_distinct():
    # #33's point, restated for v12's source. It was "unknown" vs "off"
    # when the signal came from a transcript walk; it is now "unknown" vs
    # "unreachable" — a state file that could not be read, or belonged to a
    # dead/recycled pid, says NOTHING about the bridge, and must never
    # collapse into the value that licenses a kick.
    assert "unknown" in contracts.REMOTE_CONTROL_STATES
    assert "unreachable" in contracts.REMOTE_CONTROL_STATES


def test_the_contract_enum_matches_the_core_one():
    # The enum now exists in two places — `reachability`'s constants and
    # this tuple — with nothing making them agree, so a rename in either
    # would diverge silently. Both are core, so this import is layering-legal.
    from crr.core import reachability as r
    assert set(contracts.REMOTE_CONTROL_STATES) == {r.REACHABLE, r.UNREACHABLE, r.UNKNOWN}


def test_waiting_for_is_a_contracted_card_field():
    assert "waiting_for" in contracts.SESSION_CARD_KEYS
    p = _sessions_payload()
    del p["sessions"][0]["waiting_for"]
    with pytest.raises(contracts.ContractError):
        contracts.validate_sessions_payload(p)


def test_sessions_card_non_string_waiting_for_rejected():
    # The value originates in an UNDOCUMENTED state file, so the type is a
    # claim about someone else's format, not ours. `read_all` coerces a
    # non-string to "" — this asserts the boundary that makes that coercion
    # load-bearing, so a wiring that skips it fails here rather than
    # crashing `crr status` on the validator at serve time.
    p = _sessions_payload()
    p["sessions"][0]["waiting_for"] = None
    with pytest.raises(contracts.ContractError):
        contracts.validate_sessions_payload(p)


def test_context_pressure_levels_include_unknown():
    # #39: a model with no confirmed context window yields no level at all.
    assert contracts.CONTEXT_PRESSURE_LEVELS == ("unknown", "ok", "tight", "will-compact")


def test_sessions_card_missing_autokick_rejected():
    # autokick (spec 2026-08-07, Slice 3) is a contracted card field.
    p = _sessions_payload()
    del p["sessions"][0]["autokick"]
    with pytest.raises(contracts.ContractError):
        contracts.validate_sessions_payload(p)


def test_sessions_card_bad_autokick_enum_rejected():
    p = _sessions_payload()
    p["sessions"][0]["autokick"] = "yes"
    with pytest.raises(contracts.ContractError):
        contracts.validate_sessions_payload(p)


def test_autokick_states_enum():
    assert contracts.AUTOKICK_STATES == ("on", "off", "global-off", "degraded")


def test_degraded_is_distinct_from_global_off():
    # #40: same behaviour (nothing is kicked), different reason — and the
    # reason is what the user acts on.
    assert "degraded" in contracts.AUTOKICK_STATES
    assert "global-off" in contracts.AUTOKICK_STATES


def test_sessions_payload_rejects_previous_contract_version():
    payload = _sessions_payload()
    payload["contract"] = 2
    with pytest.raises(contracts.ContractError):
        contracts.validate_sessions_payload(payload)


# --------------------------------------------------------------------------
# /api/sessions — auth state fields (v15, spec 2026-08-21)
# --------------------------------------------------------------------------

def test_sessions_payload_requires_auth_fields():
    """v15 payload must include auth_state, auth_expires_in_seconds, auth_reauth_url."""
    payload = {"contract": 15, "sessions": []}
    with pytest.raises(contracts.ContractError, match="missing key"):
        contracts.validate_sessions_payload(payload)


def test_sessions_payload_validates_auth_state_enum():
    payload = {
        "contract": contracts.SESSIONS_CONTRACT_VERSION,
        "sessions": [],
        "auth_state": "bogus",
        "auth_expires_in_seconds": None,
        "auth_reauth_url": None,
        "auth_source": "none",
        "auth_reauth_state": "none",
        "keep_awake": _keep_awake(),
        "attention_hook_installed": None,
    }
    with pytest.raises(contracts.ContractError, match="auth_state"):
        contracts.validate_sessions_payload(payload)


def test_sessions_payload_accepts_valid_auth_fields():
    for state in ("valid", "expiring", "expired", "unknown"):
        payload = {
            "contract": contracts.SESSIONS_CONTRACT_VERSION,
            "sessions": [],
            "auth_state": state,
            "auth_expires_in_seconds": 86400 if state != "unknown" else None,
            "auth_reauth_url": None,
            "auth_source": "none",
            "auth_reauth_state": "none",
            "keep_awake": _keep_awake(),
            "attention_hook_installed": None,
        }
        contracts.validate_sessions_payload(payload)  # should not raise


def test_sessions_payload_rejects_non_int_auth_expires_in_seconds():
    payload = {
        "contract": contracts.SESSIONS_CONTRACT_VERSION,
        "sessions": [],
        "auth_state": "expiring",
        "auth_expires_in_seconds": "soon",
        "auth_reauth_url": None,
        "auth_source": "none",
        "auth_reauth_state": "none",
        "keep_awake": _keep_awake(),
        "attention_hook_installed": None,
    }
    with pytest.raises(contracts.ContractError, match="auth_expires_in_seconds"):
        contracts.validate_sessions_payload(payload)


def test_sessions_payload_rejects_non_str_auth_reauth_url():
    payload = {
        "contract": contracts.SESSIONS_CONTRACT_VERSION,
        "sessions": [],
        "auth_state": "expired",
        "auth_expires_in_seconds": None,
        "auth_reauth_url": 7,
        "auth_source": "none",
        "auth_reauth_state": "none",
        "keep_awake": _keep_awake(),
        "attention_hook_installed": None,
    }
    with pytest.raises(contracts.ContractError, match="auth_reauth_url"):
        contracts.validate_sessions_payload(payload)


# --------------------------------------------------------------------------
# /api/diagnostics
# --------------------------------------------------------------------------

def test_valid_diagnostics_payload_passes():
    contracts.validate_diagnostics_payload(_diagnostics_payload())


def test_diagnostics_wrong_contract_version_rejected():
    p = _diagnostics_payload()
    p["contract"] = 999
    with pytest.raises(contracts.ContractError):
        contracts.validate_diagnostics_payload(p)


def test_diagnostics_missing_key_rejected():
    p = _diagnostics_payload()
    del p["degraded"]
    with pytest.raises(contracts.ContractError):
        contracts.validate_diagnostics_payload(p)


def test_diagnostics_degraded_must_be_list():
    p = _diagnostics_payload()
    p["degraded"] = "journald"
    with pytest.raises(contracts.ContractError):
        contracts.validate_diagnostics_payload(p)


def test_diagnostics_summary_is_required_and_must_be_list():
    # v2 contract: the plain-English summary is a required list field.
    p = _diagnostics_payload()
    del p["summary"]
    with pytest.raises(contracts.ContractError):
        contracts.validate_diagnostics_payload(p)
    p = _diagnostics_payload()
    p["summary"] = "out of memory"  # a bare string, not a list
    with pytest.raises(contracts.ContractError):
        contracts.validate_diagnostics_payload(p)


def test_diagnostics_contract_version_is_3():
    # F11: v3 adds `params` — the generating caps/lookback/timeout, so a
    # payload is regenerable/judgeable later instead of losing its lineage.
    assert contracts.DIAGNOSTICS_CONTRACT_VERSION == 3


def test_diagnostics_params_is_required():
    p = _diagnostics_payload()
    del p["params"]
    with pytest.raises(contracts.ContractError):
        contracts.validate_diagnostics_payload(p)


def test_diagnostics_params_must_be_a_mapping():
    p = _diagnostics_payload()
    p["params"] = ["lookback_boots", 1]
    with pytest.raises(contracts.ContractError):
        contracts.validate_diagnostics_payload(p)


def test_diagnostics_params_keys_must_be_str():
    p = _diagnostics_payload()
    p["params"] = {1: "boots"}
    with pytest.raises(contracts.ContractError):
        contracts.validate_diagnostics_payload(p)


def test_diagnostics_params_values_must_be_str_int_or_float():
    p = _diagnostics_payload()
    p["params"] = {"lookback_boots": [1]}
    with pytest.raises(contracts.ContractError):
        contracts.validate_diagnostics_payload(p)
    p = _diagnostics_payload()
    p["params"] = {"lookback": "1d"}  # macOS-style string value: allowed
    contracts.validate_diagnostics_payload(p)  # must not raise
    p = _diagnostics_payload()
    p["params"] = {"enabled": True}  # bool is an int subclass — reject it
    with pytest.raises(contracts.ContractError):
        contracts.validate_diagnostics_payload(p)


# --------------------------------------------------------------------------
# Archive record (audit P8 — State-first lineage)
# --------------------------------------------------------------------------

def test_valid_archive_record_passes():
    contracts.validate_archive_record(_archive_record())


def test_archive_version_from_the_future_rejected():
    r = _archive_record()
    r["v"] = contracts.ARCHIVE_CONTRACT_VERSION + 1
    with pytest.raises(contracts.ContractError):
        contracts.validate_archive_record(r)


def test_archive_bad_reason_rejected():
    r = _archive_record()
    r["reason"] = "because"
    with pytest.raises(contracts.ContractError):
        contracts.validate_archive_record(r)


def test_archive_superseded_on_launch_reason_accepted():
    r = _archive_record()
    r["reason"] = "superseded-on-launch"
    contracts.validate_archive_record(r)  # must not raise


def test_archive_dismissed_reason_accepted():
    r = _archive_record()
    r["reason"] = "dismissed"
    contracts.validate_archive_record(r)  # must not raise


def test_archive_detmuxed_reason_accepted():
    # Deprecated spelling — pre-rename archive records must still validate.
    r = _archive_record()
    r["reason"] = "detmuxed"
    contracts.validate_archive_record(r)  # must not raise


def test_archive_untracked_reason_accepted():
    # Terminology change: detmux -> untrack; ops.detmux now archives with
    # this reason.
    r = _archive_record()
    r["reason"] = "untracked"
    contracts.validate_archive_record(r)  # must not raise


def test_ghost_restored_is_a_valid_archive_reason():
    # [user request 2026-07-30] ops.reopen's GHOST branch archives with this
    # new reason before ever spawning, so a ghost's revival data survives
    # every later failure.
    r = _archive_record()
    r["reason"] = "ghost-restored"
    contracts.validate_archive_record(r)  # must not raise


def test_untmuxed_is_a_valid_archive_reason():
    # [user request 2026-07-31] ops.untmux kills the parked tmux session and
    # relaunches `claude --resume <sid>` directly in a visible tab; success
    # archives with this new reason (same vocabulary-extension rationale as
    # "ghost-restored" — see test_v1_archive_records_still_validate_under_v2).
    r = _archive_record()
    r["reason"] = "untmuxed"
    contracts.validate_archive_record(r)  # must not raise


def test_v1_archive_records_still_validate_under_v2():
    # The earlier reasons (ghost-restored, untmuxed, closed, ...) widened the
    # vocabulary WITHOUT a bump, because the validator then demanded
    # v == current and a bump would have invalidated every record on disk.
    # #147 bumps (a v1 build has no case for `host-crash-loop`) and keeps
    # that guarantee the other way: any version up to the current one is
    # readable, so every v1 record already on disk stays valid unmigrated.
    assert contracts.ARCHIVE_CONTRACT_VERSION >= 2
    contracts.validate_archive_record(_archive_record())  # stored v1 stays valid
    old = _archive_record()
    old["reason"] = "gave-up"
    contracts.validate_archive_record(old)  # pre-#147 give-ups stay valid too


def test_host_crash_loop_is_a_valid_archive_reason():
    # #147: the host-death cap's own give-up, distinct from the strike
    # cap's "gave-up" — the session was a bystander of an unstable host.
    r = _archive_record()
    r["v"] = 2
    r["reason"] = "host-crash-loop"
    contracts.validate_archive_record(r)  # must not raise


def test_a_v1_record_cannot_carry_the_v2_host_crash_loop_reason():
    # A v1 record with a reason v1 never had is a shape that never existed;
    # a writer that rewrites an old record's reason must restamp it.
    r = _archive_record()
    r["reason"] = "host-crash-loop"
    with pytest.raises(contracts.ContractError):
        contracts.validate_archive_record(r)


@pytest.mark.parametrize("v", [0, -1])
def test_archive_version_below_1_rejected(v):
    r = _archive_record()
    r["v"] = v
    with pytest.raises(contracts.ContractError):
        contracts.validate_archive_record(r)


def test_archive_missing_key_rejected():
    r = _archive_record()
    del r["archived_at"]
    with pytest.raises(contracts.ContractError):
        contracts.validate_archive_record(r)


def test_archive_nested_entry_is_validated():
    # The preserved entry must itself be a valid journal entry.
    r = _archive_record()
    r["entry"]["host"] = "carrier-pigeon"
    with pytest.raises(contracts.ContractError):
        contracts.validate_archive_record(r)


def test_archive_requires_claude_bearing_entry():
    # Archiving exists to preserve revival data; a claude-less entry has
    # none, so it must not be archivable.
    r = _archive_record()
    r["entry"]["claude"] = None
    with pytest.raises(contracts.ContractError):
        contracts.validate_archive_record(r)


# --------------------------------------------------------------------------
# Validators must not mutate their input
# --------------------------------------------------------------------------

def test_validators_do_not_mutate_input():
    e = _journal_entry()
    before = copy.deepcopy(e)
    contracts.validate_journal_entry(e)
    assert e == before


# --- the action envelope is a contracted served shape (#55) ---------------
#
# #36 enumerated the five GET panels and missed the two POST result shapes.
# #49 then widened them from {ok, message} to {ok, message, degraded} — the
# exact change AGENTS.md governs — with no version to bump and no validator
# to update, so a served shape moved silently.

def _action_result(**over):
    base = {"contract": contracts.ACTION_CONTRACT_VERSION, "ok": True,
            "message": "reopened 42", "degraded": False}
    base.update(over)
    return base


def test_a_well_formed_action_result_validates():
    contracts.validate_action_result(_action_result())


def test_a_missing_degraded_is_rejected():
    # The pre-#49 shape. It must not quietly pass: a client that drops
    # `degraded` renders a partial failure as a plain success.
    payload = _action_result()
    del payload["degraded"]
    with pytest.raises(contracts.ContractError):
        contracts.validate_action_result(payload)


def test_an_unstamped_result_is_rejected():
    payload = _action_result()
    del payload["contract"]
    with pytest.raises(contracts.ContractError):
        contracts.validate_action_result(payload)


def test_a_future_contract_version_is_refused():
    with pytest.raises(contracts.ContractError):
        contracts.validate_action_result(
            _action_result(contract=contracts.ACTION_CONTRACT_VERSION + 1))


def test_wrong_types_are_rejected():
    for bad in ({"ok": "yes"}, {"degraded": 1}, {"message": None}):
        with pytest.raises(contracts.ContractError):
            contracts.validate_action_result(_action_result(**bad))


def test_extra_keys_are_rejected():
    with pytest.raises(contracts.ContractError):
        contracts.validate_action_result(_action_result(surprise=1))


# --------------------------------------------------------------------------
# /api/machines
# --------------------------------------------------------------------------

def test_machines_contract_version_is_1():
    assert contracts.MACHINES_CONTRACT_VERSION == 1


def test_valid_machines_payload_passes():
    contracts.validate_machines_payload({
        "contract": 1,
        "machines": [
            {"name": "Lovelace", "url": "https://lovelace.ts.net/", "online": True, "is_self": False, "os": "linux"},
        ],
    })


def test_machines_payload_missing_key_rejected():
    with pytest.raises(contracts.ContractError, match="missing key"):
        contracts.validate_machines_payload({
            "contract": 1,
            "machines": [
                {"name": "Lovelace", "url": "https://lovelace.ts.net/", "online": True},
            ],
        })


def test_machines_payload_unknown_key_rejected():
    with pytest.raises(contracts.ContractError, match="unknown key"):
        contracts.validate_machines_payload({
            "contract": 1,
            "machines": [
                {"name": "Lovelace", "url": "https://lovelace.ts.net/",
                 "online": True, "is_self": False, "os": "linux", "extra": 1},
            ],
        })


def test_machines_payload_wrong_version_rejected():
    with pytest.raises(contracts.ContractError, match="contract"):
        contracts.validate_machines_payload({
            "contract": 99,
            "machines": [],
        })


def test_machines_payload_empty_list_passes():
    contracts.validate_machines_payload({"contract": 1, "machines": []})


def test_session_card_requires_revive_strikes():
    card = _session_card()
    del card["revive_strikes"]
    with pytest.raises(contracts.ContractError):
        contracts.validate_session_card(card)


def test_session_card_revive_strikes_must_be_int():
    card = _session_card()
    card["revive_strikes"] = "two"
    with pytest.raises(contracts.ContractError):
        contracts.validate_session_card(card)


def test_sessions_payload_validates_auth_source_enum():
    payload = {
        "contract": contracts.SESSIONS_CONTRACT_VERSION,
        "sessions": [],
        "auth_state": "expired",
        "auth_expires_in_seconds": None,
        "auth_reauth_url": None,
        "auth_source": "guesswork",
        "auth_reauth_state": "none",
        "keep_awake": _keep_awake(),
        "attention_hook_installed": None,
    }
    with pytest.raises(contracts.ContractError, match="auth_source"):
        contracts.validate_sessions_payload(payload)


def test_sessions_payload_accepts_every_auth_source():
    for source in contracts.AUTH_SOURCES:
        payload = {
            "contract": contracts.SESSIONS_CONTRACT_VERSION,
            "sessions": [],
            "auth_state": "expired",
            "auth_expires_in_seconds": None,
            "auth_reauth_url": None,
            "auth_source": source,
            "auth_reauth_state": "none",
            "keep_awake": _keep_awake(),
            "attention_hook_installed": None,
        }
        contracts.validate_sessions_payload(payload)  # should not raise


def test_auth_sources_enum_members():
    assert contracts.AUTH_SOURCES == ("credentials_file", "cli_probe", "none")


def test_sessions_payload_requires_auth_source():
    """A v17-shaped payload is now incomplete — the point of the bump."""
    payload = {
        "contract": contracts.SESSIONS_CONTRACT_VERSION,
        "sessions": [],
        "auth_state": "expired",
        "auth_expires_in_seconds": None,
        "auth_reauth_url": None,
        "auth_reauth_state": "none",
        "keep_awake": _keep_awake(),
        "attention_hook_installed": None,
    }
    with pytest.raises(contracts.ContractError, match="missing key"):
        contracts.validate_sessions_payload(payload)


# --- running_elsewhere (#159) ---------------------------------------------------


def test_running_elsewhere_must_be_a_bool():
    card = _session_card()
    card["state"] = "crashed"  # or the state rule fires instead
    card["running_elsewhere"] = "yes"
    with pytest.raises(contracts.ContractError):
        contracts.validate_session_card(card)


def test_only_a_crashed_card_can_be_running_elsewhere():
    # A live or parked card is the running copy, not a card waiting on one.
    card = _session_card()
    card["running_elsewhere"] = True
    with pytest.raises(contracts.ContractError):
        contracts.validate_session_card(card)


def test_a_crashed_card_can_be_running_elsewhere():
    card = _session_card()
    card["state"] = "crashed"
    card["running_elsewhere"] = True
    contracts.validate_session_card(card)


def test_can_take_over_must_be_a_bool():
    card = _session_card()
    card["state"] = "crashed"
    card["running_elsewhere"] = True
    card["can_take_over"] = "yes"
    with pytest.raises(contracts.ContractError):
        contracts.validate_session_card(card)


def test_take_over_needs_something_running_elsewhere():
    card = _session_card()
    card["state"] = "crashed"
    card["can_take_over"] = True
    with pytest.raises(contracts.ContractError):
        contracts.validate_session_card(card)


def test_exited_is_an_archive_v3_reason():
    # #167: a close crr inferred from Claude Code's history, kept apart from
    # the "closed" its own shim and exit hook record.
    assert contracts.ARCHIVE_CONTRACT_VERSION == 3
    r = _archive_record()
    r["v"] = 3
    r["reason"] = "exited"
    contracts.validate_archive_record(r)  # must not raise


def test_a_v2_record_cannot_carry_the_v3_exited_reason():
    r = _archive_record()
    r["v"] = 2
    r["reason"] = "exited"
    with pytest.raises(contracts.ContractError):
        contracts.validate_archive_record(r)


# --------------------------------------------------------------------------
# `crr config --effective --json` payload (#161)
# --------------------------------------------------------------------------

def _config_payload():
    return {
        "contract": 2,
        "defaults_version": 29,
        "degraded": False,
        "keys": {
            "zombie_strikes": {"value": 7, "default": 5, "origin": "override",
                               "type": "int", "apply": "restart-web",
                               "range": {"min": 1, "max": 100, "zero_ok": False}},
            "recall_per_session_cap": {"value": 0, "default": 2, "origin": "override",
                                       "type": "int", "apply": "restart-web",
                                       "range": {"min": 1, "max": 100, "zero_ok": True}},
            "host_allowlist_extras": {"value": [], "default": [], "origin": "default",
                                      "type": "list", "apply": "restart-web",
                                      "range": None},
        },
    }


def test_valid_config_payload_passes():
    # v2 (#183): each key carries its `range`.
    assert contracts.CONFIG_CONTRACT_VERSION == 2
    contracts.validate_config_payload(_config_payload())


@pytest.mark.parametrize("mutate", [
    lambda p: p["keys"]["zombie_strikes"].pop("range"),
    lambda p: p["keys"]["zombie_strikes"].update(range=None),     # a number needs one
    lambda p: p["keys"]["host_allowlist_extras"].update(         # nothing else has one
        range={"min": 1, "max": 2, "zero_ok": False}),
    lambda p: p["keys"]["zombie_strikes"].update(range=[1, 100]),
    lambda p: p["keys"]["zombie_strikes"]["range"].pop("zero_ok"),
    lambda p: p["keys"]["zombie_strikes"]["range"].update(extra=1),
    lambda p: p["keys"]["zombie_strikes"]["range"].update(zero_ok=0),
    lambda p: p["keys"]["zombie_strikes"]["range"].update(min=1.0),   # the key's type
    lambda p: p["keys"]["zombie_strikes"]["range"].update(max=True),
    lambda p: p["keys"]["zombie_strikes"]["range"].update(min=0),     # zero is its own flag
    lambda p: p["keys"]["zombie_strikes"]["range"].update(min=200),   # min > max
    lambda p: p["keys"]["zombie_strikes"].update(value=101),          # outside its range
    lambda p: p["keys"]["zombie_strikes"].update(value=0),            # zero, not allowed
    lambda p: p["keys"]["zombie_strikes"].update(default=-1),
])
def test_config_payload_range_violations_are_rejected(mutate):
    payload = copy.deepcopy(_config_payload())
    mutate(payload)
    with pytest.raises(contracts.ContractError):
        contracts.validate_config_payload(payload)


@pytest.mark.parametrize("mutate", [
    lambda p: p.update(contract=1),
    lambda p: p.update(contract=3),
    lambda p: p.update(degraded="no"),
    lambda p: p.update(defaults_version=True),
    lambda p: p.update(extra=1),
    lambda p: p.pop("keys"),
    lambda p: p.update(keys=[]),
    lambda p: p["keys"]["zombie_strikes"].update(origin="guessed"),
    lambda p: p["keys"]["zombie_strikes"].update(type="number"),
    lambda p: p["keys"]["zombie_strikes"].update(apply="eventually"),
    lambda p: p["keys"]["zombie_strikes"].update(value="seven"),
    lambda p: p["keys"]["zombie_strikes"].update(default=5.0),
    lambda p: p["keys"]["zombie_strikes"].pop("default"),
    lambda p: p["keys"]["zombie_strikes"].update(extra=1),
    lambda p: p["keys"]["host_allowlist_extras"].update(value=[1]),
])
def test_config_payload_violations_are_rejected(mutate):
    payload = copy.deepcopy(_config_payload())
    mutate(payload)
    with pytest.raises(contracts.ContractError):
        contracts.validate_config_payload(payload)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_config_payload_refuses_a_float_that_is_not_finite(bad):
    payload = copy.deepcopy(_config_payload())
    payload["keys"]["context_tight_fraction"] = {
        "value": 0.7, "default": 0.7, "origin": "default",
        "type": "float", "apply": "restart-web",
        "range": {"min": 0.01, "max": 100.0, "zero_ok": False}}
    contracts.validate_config_payload(payload)          # finite: fine
    for field in ("value", "default"):
        broken = copy.deepcopy(payload)
        broken["keys"]["context_tight_fraction"][field] = bad
        with pytest.raises(contracts.ContractError):
            contracts.validate_config_payload(broken)


def test_config_payload_error_names_the_offending_element_type():
    payload = copy.deepcopy(_config_payload())
    payload["keys"]["host_allowlist_extras"]["value"] = ["a", 1]
    with pytest.raises(contracts.ContractError, match="list of str.*int"):
        contracts.validate_config_payload(payload)


def _service_payload():
    return {
        "contract": contracts.SERVICE_CONTRACT_VERSION,
        "backend": "systemd",
        "reason": "",
        "state": "running",
        "services": [
            {"name": "watchdog", "unit": "crr-revive.timer",
             "installed": True, "enabled": True, "active": True},
        ],
        "dashboard_url": "http://127.0.0.1:8377/",
        "dashboard_login": False,
    }


def test_valid_service_payload_passes():
    assert contracts.SERVICE_CONTRACT_VERSION == 1
    contracts.validate_service_payload(_service_payload())


@pytest.mark.parametrize("mutate", [
    lambda p: p.update(contract=2),
    lambda p: p.update(backend="launchd"),
    lambda p: p.update(state="broken"),
    lambda p: p.update(reason=None),
    lambda p: p.update(dashboard_url=8377),
    lambda p: p.update(dashboard_login="no"),
    lambda p: p.update(extra=1),
    lambda p: p.pop("dashboard_login"),
    lambda p: p.update(services={}),
    lambda p: p["services"][0].update(active="yes"),
    lambda p: p["services"][0].update(name=3),
    lambda p: p["services"][0].pop("enabled"),
    lambda p: p["services"][0].update(extra=1),
    lambda p: p["services"].append("watchdog"),
])
def test_invalid_service_payload_is_refused(mutate):
    payload = copy.deepcopy(_service_payload())
    mutate(payload)
    with pytest.raises(contracts.ContractError):
        contracts.validate_service_payload(payload)


def _qr_payload():
    return {
        "contract": contracts.QR_CONTRACT_VERSION,
        "provider": "tailscale",
        "url": "https://lovelace.tail3af2d9.ts.net/",
        "loopback_url": "http://127.0.0.1:8377/",
        "hint": None,
        "dashboard_reachable": True,
        "degraded": False,
    }


def test_valid_qr_payload_passes():
    assert contracts.QR_CONTRACT_VERSION == 1
    # `degraded` is still v1 and last: it was added before v1 shipped (R25).
    assert contracts.QR_PAYLOAD_KEYS == (
        "contract", "provider", "url", "loopback_url", "hint", "dashboard_reachable",
        "degraded")
    contracts.validate_qr_payload(_qr_payload())


def test_qr_payload_with_no_tunnel_passes():
    payload = _qr_payload()
    payload.update(provider=None, url=None, hint=None, dashboard_reachable=False)
    contracts.validate_qr_payload(payload)
    payload.update(provider="tailscale", hint="tailscale serve --bg 8377", degraded=True)
    contracts.validate_qr_payload(payload)


@pytest.mark.parametrize("mutate", [
    lambda p: p.update(contract=2),
    lambda p: p.update(provider=3),
    lambda p: p.update(url=3),
    lambda p: p.update(hint=3),
    lambda p: p.update(loopback_url=None),
    lambda p: p.update(loopback_url=8377),
    lambda p: p.update(dashboard_reachable="yes"),
    lambda p: p.update(dashboard_reachable=None),
    lambda p: p.update(extra=1),
    lambda p: p.pop("hint"),
    lambda p: p.update(degraded="no"),
    lambda p: p.update(degraded=None),
    lambda p: p.pop("degraded"),
])
def test_invalid_qr_payload_is_refused(mutate):
    payload = copy.deepcopy(_qr_payload())
    mutate(payload)
    with pytest.raises(contracts.ContractError):
        contracts.validate_qr_payload(payload)


# --- auth_reauth_state (v20) ---------------------------------------------------


def _reauth_payload(**over):
    payload = {
        "contract": contracts.SESSIONS_CONTRACT_VERSION,
        "sessions": [],
        "auth_state": "expired",
        "auth_expires_in_seconds": None,
        "auth_reauth_url": None,
        "auth_source": "none",
        "auth_reauth_state": "none",
        "keep_awake": _keep_awake(),
        "attention_hook_installed": None,
    }
    payload.update(over)
    return payload


def test_reauth_states_enum_members():
    assert contracts.REAUTH_STATES == ("none", "active", "timed_out")


def test_sessions_payload_accepts_every_reauth_state():
    for state in contracts.REAUTH_STATES:
        contracts.validate_sessions_payload(_reauth_payload(auth_reauth_state=state))


def test_sessions_payload_validates_the_reauth_state_enum():
    with pytest.raises(contracts.ContractError, match="auth_reauth_state"):
        contracts.validate_sessions_payload(_reauth_payload(auth_reauth_state="abandoned"))


def test_sessions_payload_requires_the_reauth_state():
    """A v19-shaped payload is now incomplete — the point of the bump."""
    payload = _reauth_payload()
    del payload["auth_reauth_state"]
    with pytest.raises(contracts.ContractError, match="missing key"):
        contracts.validate_sessions_payload(payload)


def test_a_reauth_url_only_comes_with_an_active_reauth():
    """The URL belongs to a running flow. One served beside "timed_out" would
    send the user to a link whose pane is gone."""
    url = "https://claude.com/cai/oauth/authorize?code=true"
    contracts.validate_sessions_payload(
        _reauth_payload(auth_reauth_url=url, auth_reauth_state="active"))
    for state in ("none", "timed_out"):
        with pytest.raises(contracts.ContractError, match="auth_reauth_url"):
            contracts.validate_sessions_payload(
                _reauth_payload(auth_reauth_url=url, auth_reauth_state=state))


# --- keep_awake (v21) ----------------------------------------------------------


def _awake_payload(**over):
    return _reauth_payload(keep_awake=_keep_awake(**over))


def test_keep_awake_states_enum_members():
    assert contracts.KEEP_AWAKE_STATES == ("holding", "not_holding", "unknown")


def test_sessions_payload_accepts_each_keep_awake_state():
    contracts.validate_sessions_payload(_awake_payload())
    contracts.validate_sessions_payload(_awake_payload(state="not_holding", reason="power_block is off"))
    contracts.validate_sessions_payload(_awake_payload(
        state="holding", held=["sleep"], missing=["shutdown"], reason="crr: 2 Claude sessions live"))


def test_sessions_payload_requires_keep_awake():
    """A v20-shaped payload is now incomplete — the point of the bump."""
    payload = _awake_payload()
    del payload["keep_awake"]
    with pytest.raises(contracts.ContractError, match="missing key"):
        contracts.validate_sessions_payload(payload)


@pytest.mark.parametrize("bad", [
    {"state": "asleep"},
    {"held": "sleep"},                       # a str is iterable: "e, l, p, s"
    {"held": [5]},
    {"missing": None},
    {"reason": None},
    {"reason": ""},                          # the reason is the whole message
])
def test_keep_awake_rejects_a_malformed_view(bad):
    with pytest.raises(contracts.ContractError, match="keep_awake"):
        contracts.validate_sessions_payload(_awake_payload(**bad))


def test_keep_awake_must_have_exactly_its_keys():
    view = _keep_awake()
    del view["missing"]
    with pytest.raises(contracts.ContractError, match="keep_awake"):
        contracts.validate_sessions_payload(_reauth_payload(keep_awake=view))
    with pytest.raises(contracts.ContractError, match="keep_awake"):
        contracts.validate_sessions_payload(_reauth_payload(keep_awake=None))


def test_keep_awake_holding_means_something_is_held_and_only_then():
    # "holding" with nothing held is a hold with no name; anything held (or
    # missing) beside another state contradicts the state.
    with pytest.raises(contracts.ContractError, match="keep_awake"):
        contracts.validate_sessions_payload(_awake_payload(state="holding", held=[]))
    for state in ("not_holding", "unknown"):
        with pytest.raises(contracts.ContractError, match="keep_awake"):
            contracts.validate_sessions_payload(_awake_payload(state=state, held=["sleep"]))
        with pytest.raises(contracts.ContractError, match="keep_awake"):
            contracts.validate_sessions_payload(_awake_payload(state=state, missing=["sleep"]))


# --- claude_version on the card (v22) ------------------------------------------


def _versioned_card(value):
    card = _session_card()
    card["claude_version"] = value
    return card


@pytest.mark.parametrize("value", [None, "2.1.358", "2.1.0-beta.3", "10.0.0+build.7"])
def test_session_card_accepts_a_claude_version_or_null(value):
    contracts.validate_session_card(_versioned_card(value))


def test_session_card_requires_claude_version():
    card = _session_card()
    del card["claude_version"]
    with pytest.raises(contracts.ContractError, match="missing key"):
        contracts.validate_session_card(card)


@pytest.mark.parametrize("bad", [
    "",                      # "no version" is null, never an empty string
    2,                       # a number is not a version
    "v" * 40,                # not a version, and it would break the card
    "latest",                # a version starts with a digit
    "2.1.358 <b>",           # nothing but version characters
    "2.1\n3",
])
def test_session_card_rejects_a_claude_version_that_is_not_one(bad):
    with pytest.raises(contracts.ContractError, match="claude_version"):
        contracts.validate_session_card(_versioned_card(bad))


def test_readable_claude_version_is_the_one_rule_for_reader_and_validator():
    assert contracts.readable_claude_version("2.1.358") == "2.1.358"
    for junk in (None, "", 3, ["2.1"], "latest", "2.1 ", "9" * 33, True):
        assert contracts.readable_claude_version(junk) is None, junk
