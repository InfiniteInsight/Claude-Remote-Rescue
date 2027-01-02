"""Config-priors tests (audit P5 — Injectable priors, P3 — visible origin).

Every judgment-call constant is a named config key with a versioned
default; nothing is a magic number buried in logic. And every key reports
whether its value was `configured` or is a `default`, so a consumer can
tell an explicit choice from an assumed one (defaults drive kill
decisions — an invisible default is an invisible prior).

TOML file loading is a later increment; this covers the defaults registry
and the origin tracking, which is what the priors need right now.
"""

import pytest

from crr.core import config as cfg


def test_defaults_version_is_int():
    assert isinstance(cfg.CONFIG_DEFAULTS_VERSION, int)


def test_close_grace_seconds_default():
    from crr.core.config import Config
    assert Config().get("close_grace_seconds") == 5


def test_rescue_prompt_timeout_seconds_default():
    from crr.core.config import Config
    assert Config().get("rescue_prompt_timeout_seconds") == 15


def test_rescue_auto_open_default():
    assert cfg.DEFAULTS["rescue_auto_open"] is True
    assert cfg.Config().get("rescue_auto_open") is True


def test_audit_floor_priors_are_present():
    # The DESIGN "config floor" — these MUST exist as named keys.
    floor = {
        "zombie_strikes",
        "close_grace_seconds",
        "diagnose_lookback_boots",
        "diagnose_event_cap",
        "diagnose_line_cap",
        "interop_timeout_seconds",
        "dashboard_poll_seconds",
        "version_check_seconds",
        "last_prompt_display_cap",
        "watchdog_interval_seconds",
        "archive_retention_days",
        "host_allowlist_extras",
        "rescue_prompt_timeout_seconds",
        # audit 2026-07-31 (P5): priors lifted from hardcoded literals.
        "dashboard_port",
        "web_restart_seconds",
        "confirm_arm_seconds",
        "notice_seconds",
        "reload_delay_ms",
        "diag_error_display_cap",
        "model_tail_lines",
    }
    assert floor <= set(cfg.DEFAULTS)


def test_dashboard_port_default():
    assert cfg.Config().get("dashboard_port") == 8377


def test_web_restart_seconds_default():
    assert cfg.Config().get("web_restart_seconds") == 2


def test_page_timing_and_cap_defaults():
    c = cfg.Config()
    assert c.get("confirm_arm_seconds") == 4
    assert c.get("notice_seconds") == 3
    assert c.get("reload_delay_ms") == 800
    assert c.get("diag_error_display_cap") == 20
    assert c.get("longpress_ms") == 500
    assert c.get("longpress_move_px") == 10


def test_model_tail_lines_default():
    assert cfg.Config().get("model_tail_lines") == 200


def test_vestigial_keys_are_gone_and_version_bumped():
    """[audit 2026-07-29] these keys had zero consumers — a knob wired to
    nothing is an invisible lie, not a prior."""
    for gone in ("reopen_grace_seconds", "watcher_backoff_count", "watcher_cooldown_seconds"):
        assert gone not in cfg.DEFAULTS
        with pytest.raises(cfg.ConfigError):
            cfg.Config({gone: 1})   # now an unknown key: loud, not silent
    # v21 (2026-08-20): rescue_auto_open (spec — reopen tab reliability: auto-open on boot).
    # v22 (2026-08-21): reauth_success_display_ms (dashboard reauth Task 5 —
    # reauth modal auto-close delay, sourced from config like every other
    # page timing prior).
    # v23 (2026-08-26): dashboard_session_hours (dashboard login — session
    # cookie Max-Age; see crr.core.dashboard_auth).
    # v24 (2026-08-29): zombie_strikes default 3 -> 5 (reviver hardening —
    # activity-keyed strikes now accumulate against alive-but-frozen
    # sessions, so healthy-but-idle ones deserve more runway before
    # give-up; user decision on the 2026-08-29 spec).
    # v25 (2026-09-02): tunnel_provider + cloudflare_tunnel_name + cloudflare_hostname (pluggable tunnel spec).
    # v26 (2026-09-17): claude_auth_probe_timeout_seconds (keychain-blind
    # reauth — the `claude auth status --json` fallback probe's own budget,
    # named rather than borrowing interop_timeout_seconds, because it
    # spawns node and a 5s borrow times out on a cold start).
    # v27 (2026-09-17): longpress_ms + longpress_move_px (badge long-press
    # explanation toast delay and movement-cancel radius, page timing/
    # geometry priors).
    # v28 (2026-09-28): boot_holder_rearm_minutes (#138 — the WSL holder
    # task repeats so a distro-only restart re-arms it).
    # v29 (2026-10-09): diagnose_scan_cap (#148 — journald host events are
    # classified from up to this many scanned lines, then capped).
    # v30 (2026-11-06): logs_default_lines (#161 — `crr logs` without --lines).
    # v31 (2026-12-01): wsl_repair_interval_seconds / wsl_repair_run_timeout_seconds
    # (baked into the crr-wsl-repair units) and wsl_repair_stat_timeout_seconds /
    # wsl_repair_command_timeout_seconds (baked into the root program's source) (#196).
    # v32 (2026-12-31): new_session / new_session_dir_cap / new_session_suggest_cap /
    # new_session_settle_seconds (the dashboard's "New session" folder picker).
    # v33 (2027-01-01): reauth_timeout_seconds (#94 — a dashboard reauth
    # nobody finishes is given up after this long).
    # v34 (2027-01-01): diagnose_window_minutes (#176 — the journald host-event
    # and restart scans read this long before the previous boot's last entry).
    # v35, v36: not used.
    # v37 (2027-01-01): the session_* keys (the dashboard's Terminal and
    # Chat views; see tests/test_session_config.py).
    # v38 (2027-01-01): new_session_prompt_max_bytes (the New session picker's
    # first prompt), new_session_max_live (how many sessions started that
    # way may run at once), new_session_pin_cap (how many pinned folders) and
    # the three clone keys.
    # v39 (2027-01-01): tray_poll_interval_seconds / tray_heartbeat_fresh_polls /
    # tray_claim_timeout_seconds / tray_result_timeout_seconds /
    # tray_wait_step_seconds (#161 — tab handoff to the Windows tray app).
    # v40 (2027-01-01): remote_control_unknown_warn_fraction (#179 — the share of
    # live sessions reading Remote Control `unknown` above which doctor's
    # `autokick coverage` line warns; was reachability.BLIND_WARN_FRACTION).
    # v41 (2027-01-01): session_end_keep_days / session_end_log_max_bytes
    # (#170 — the opt-in SessionEnd hook's record retention and log cap).
    # v42: reserved (held by parallel work).
    # v43 (2027-01-02): the "needs you" keys (attention_*) and the phone
    # notification's (notify_*); see tests/test_attention_config.py.
    # v44 (2027-01-02): session_view_requires_login, the "what changed" view
    # (session_changes and its timeout and two caps), sending a file into a
    # session's folder (session_upload, upload_max_bytes,
    # upload_idle_timeout_seconds) and request_body_max_bytes.
    # v45 (2027-01-02): saved_starts_max / saved_start_name_max_chars /
    # saved_start_late_grace_minutes (saved starts and the one-time scheduled
    # start; see tests/test_saved_starts.py).
    assert cfg.CONFIG_DEFAULTS_VERSION == 45
    assert cfg.DEFAULTS["session_end_keep_days"] == 30
    assert cfg.DEFAULTS["session_end_log_max_bytes"] == 65536
    assert cfg.APPLY_RULES["session_end_keep_days"] == "live"
    assert cfg.APPLY_RULES["session_end_log_max_bytes"] == "live"
    with pytest.raises(cfg.ConfigError):
        cfg.check_value("session_end_keep_days", 0)      # would drop every record at once
    cfg.check_value("session_end_log_max_bytes", 0)      # 0 = keep no log
    assert cfg.DEFAULTS["tray_poll_interval_seconds"] == 2.0
    assert cfg.DEFAULTS["tray_heartbeat_fresh_polls"] == 5
    assert cfg.DEFAULTS["tray_claim_timeout_seconds"] == 8.0
    assert cfg.DEFAULTS["tray_result_timeout_seconds"] == 30.0
    assert cfg.DEFAULTS["tray_wait_step_seconds"] == 0.1
    # 0 polls is the tier's off switch; a 0s timeout is not a timeout.
    assert cfg.BOUNDS["tray_heartbeat_fresh_polls"].zero_ok is True
    assert cfg.BOUNDS["tray_claim_timeout_seconds"].zero_ok is False
    assert cfg.DEFAULTS["diagnose_scan_cap"] == 5000
    assert cfg.DEFAULTS["logs_default_lines"] == 200
    assert cfg.APPLY_RULES["logs_default_lines"] == "live"


def test_blind_warn_fraction_default_bounds_and_how_it_applies():
    key = "remote_control_unknown_warn_fraction"
    # A plain majority: doctor warns when MORE than half read unknown.
    assert cfg.DEFAULTS[key] == 0.5
    assert cfg.Config().get(key) == 0.5
    # `crr doctor` loads config afresh on every run.
    assert cfg.APPLY_RULES[key] == "live"
    # A share of the live sessions: nothing can exceed all of them, so 1 is
    # the ceiling (and means "never warn"). 0 warns at the first session
    # that reads unknown.
    for good in (0.0, 0.01, 0.5, 1.0):
        cfg.check_value(key, good)
    for bad in (-0.1, 1.01, 50.0):
        with pytest.raises(cfg.ConfigError):
            cfg.check_value(key, bad)
    with pytest.raises(cfg.ConfigError):
        cfg.check_value(key, 1)        # an int is not this key's type
    assert cfg.parse_config_value(key, "0.75") == 0.75


def test_diagnose_window_default_bounds_and_how_it_applies():
    # #176: the last hour of the previous boot. 0 scans the whole boot, which
    # is what every build before this did.
    assert cfg.DEFAULTS["diagnose_window_minutes"] == 60
    assert cfg.APPLY_RULES["diagnose_window_minutes"] == "restart-web"
    assert cfg.BOUNDS["diagnose_window_minutes"].zero_ok is True
    cfg.Config({"diagnose_window_minutes": 0})
    with pytest.raises(cfg.ConfigError):
        cfg.Config({"diagnose_window_minutes": -5})


def test_reauth_timeout_default_and_how_it_applies():
    # #94: ten minutes without a start or a submitted code, then the flow is
    # given up. Read by `crr web` from the config it loads once.
    assert cfg.DEFAULTS["reauth_timeout_seconds"] == 600
    assert cfg.APPLY_RULES["reauth_timeout_seconds"] == "restart-web"


def test_wsl_repair_defaults_and_how_they_apply():
    # #196: the interval and the unit's run bound are baked into the units at
    # `crr wsl-repair --install`; the two per-step waits live in the program's
    # own source, which reads no config at all.
    assert cfg.DEFAULTS["wsl_repair_interval_seconds"] == 300
    assert cfg.DEFAULTS["wsl_repair_run_timeout_seconds"] == 180
    assert cfg.DEFAULTS["wsl_repair_stat_timeout_seconds"] == 5
    assert cfg.DEFAULTS["wsl_repair_command_timeout_seconds"] == 30
    assert cfg.APPLY_RULES["wsl_repair_interval_seconds"] == "reinstall"
    assert cfg.APPLY_RULES["wsl_repair_run_timeout_seconds"] == "reinstall"
    assert cfg.APPLY_RULES["wsl_repair_stat_timeout_seconds"] == "fixed"
    assert cfg.APPLY_RULES["wsl_repair_command_timeout_seconds"] == "fixed"


def test_a_wsl_repair_run_outlasts_two_full_remounts():
    # TimeoutStartSec must not kill a legitimate run: C: and D: both dead,
    # each needing a stat that answers late plus a umount and a mount.
    d = cfg.DEFAULTS
    per_mount = d["wsl_repair_stat_timeout_seconds"] + 2 * d["wsl_repair_command_timeout_seconds"]
    assert d["wsl_repair_run_timeout_seconds"] > 2 * per_mount


def test_zombie_strikes_default_is_five():
    # Reviver hardening (spec 2026-08-29): strikes now accumulate against
    # alive-but-frozen sessions too, so the default gives an idle-but-
    # healthy session five reboots of runway instead of three.
    assert cfg.DEFAULTS["zombie_strikes"] == 5


def test_context_pressure_fraction_defaults():
    # Slice A / F2 (audit P5): context-pressure thresholds are named priors,
    # not magic numbers in crr.core.context_pressure.
    assert cfg.DEFAULTS["context_tight_fraction"] == 0.7
    assert cfg.DEFAULTS["context_compact_fraction"] == 1.0
    assert cfg.Config().get("context_tight_fraction") == 0.7
    assert cfg.Config().get("context_compact_fraction") == 1.0


def test_recall_caps_defaults():
    # Slice B / F1 (`crr recall`): print caps are named config, never a
    # magic number in cli.py or the search path.
    assert cfg.DEFAULTS["recall_match_cap"] == 10
    assert cfg.DEFAULTS["recall_snippet_cap"] == 500
    assert cfg.DEFAULTS["recall_scan_byte_budget"] == 0  # 0 = unlimited
    assert cfg.Config().get("recall_match_cap") == 10
    assert cfg.DEFAULTS["recall_per_session_cap"] == 2
    assert cfg.Config().get("recall_snippet_cap") == 500
    assert cfg.Config().get("recall_scan_byte_budget") == 0
    assert cfg.DEFAULTS["discover_exclude_dirs"] == [".claude-mem"]
    assert cfg.Config().get("discover_exclude_dirs") == [".claude-mem"]
    assert cfg.DEFAULTS["reply_tail_lines"] == 400


def test_remote_control_defaults_to_enabled():
    # A revived (or freshly launched) session should stay reachable from
    # the phone by default; set false to opt out everywhere crr starts or
    # resumes claude.
    assert cfg.DEFAULTS["remote_control"] is True
    assert cfg.Config().get("remote_control") is True


def test_terminal_prior_defaults_to_auto():
    # DESIGN: tab choice is auto-detected but config-overridable — so the
    # choice is a named prior (audit P5), not a magic default in logic.
    assert cfg.DEFAULTS["terminal"] == "auto"
    assert cfg.Config().get("terminal") == "auto"
    assert cfg.Config(overrides={"terminal": "iterm"}).get("terminal") == "iterm"


def test_takeover_defaults():
    # `crr adopt --takeover` (audit: destructive op, thresholds must be
    # named priors): idle window, refusal timeout, and poll cadence.
    assert cfg.DEFAULTS["takeover_idle_seconds"] == 20.0
    assert cfg.DEFAULTS["takeover_max_wait_seconds"] == 180.0
    assert cfg.DEFAULTS["takeover_poll_seconds"] == 2.0
    assert cfg.Config().get("takeover_idle_seconds") == 20.0
    assert cfg.Config().get("takeover_max_wait_seconds") == 180.0
    assert cfg.Config().get("takeover_poll_seconds") == 2.0


def test_remote_control_watchdog_defaults():
    # Dropped-Remote-Control watchdog: detection + kill-switch priors.
    assert cfg.DEFAULTS["remote_control_watch"] is True
    assert cfg.DEFAULTS["remote_control_autokick"] is True
    assert cfg.Config().get("remote_control_watch") is True
    assert cfg.Config().get("remote_control_autokick") is True


def test_the_record_counting_detectors_thresholds_are_gone(tmp_path):
    # v15 (spec 2026-08-09, Phases 1-3): the detector that counted
    # transcript records since the newest `bridge-session` marker is gone —
    # reachability comes from Claude Code's own `bridgeSessionId`. Both
    # thresholds were priors of a measurement no longer taken, so they must
    # not linger as knobs wired to nothing (the same rule
    # `test_vestigial_keys_are_gone_and_version_bumped` pins).
    for gone in ("bridge_stale_records", "bridge_scan_lines"):
        assert gone not in cfg.DEFAULTS
        with pytest.raises(cfg.ConfigError):
            cfg.Config({gone: 1})   # an unknown key: loud, not silent


def test_bridge_kick_restart_loop_guard_defaults():
    # Review fix-wave 2026-08-07, FIX 1 (CRITICAL): a failed reconnect must
    # not become an indefinite restart loop. See crr.core.bridge_kicks.
    assert cfg.DEFAULTS["bridge_kick_cooldown_seconds"] == 600
    assert cfg.DEFAULTS["bridge_kick_max_attempts"] == 3
    assert cfg.Config().get("bridge_kick_cooldown_seconds") == 600
    assert cfg.Config().get("bridge_kick_max_attempts") == 3


def test_no_overrides_all_default():
    c = cfg.Config()
    eff = c.effective()
    assert set(eff) == set(cfg.DEFAULTS)
    for key, (value, origin) in eff.items():
        assert origin == "default"
        assert value == cfg.DEFAULTS[key]


def test_override_marks_key_configured():
    c = cfg.Config(overrides={"zombie_strikes": 7})
    eff = c.effective()
    assert eff["zombie_strikes"] == (7, "configured")
    # An untouched key stays default.
    assert eff["interop_timeout_seconds"][1] == "default"


def test_get_returns_effective_value():
    c = cfg.Config(overrides={"interop_timeout_seconds": 9})
    assert c.get("interop_timeout_seconds") == 9
    assert c.get("zombie_strikes") == cfg.DEFAULTS["zombie_strikes"]


def test_unknown_override_key_rejected():
    # A typo'd config key must fail loudly, not silently do nothing.
    with pytest.raises(cfg.ConfigError):
        cfg.Config(overrides={"zombie_strkes": 7})  # deliberate typo


def test_get_unknown_key_raises():
    c = cfg.Config()
    with pytest.raises(KeyError):
        c.get("no_such_key")


def test_override_type_mismatch_rejected():
    # A config.toml with the wrong type for a key must fail loudly, not
    # silently inject a string where logic expects an int.
    with pytest.raises(cfg.ConfigError):
        cfg.Config(overrides={"zombie_strikes": "three"})


def test_list_valued_prior_round_trips():
    c = cfg.Config(overrides={"host_allowlist_extras": ["box.example.com"]})
    assert c.get("host_allowlist_extras") == ["box.example.com"]


def test_load_toml_overrides_reads_a_file(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text('zombie_strikes = 7\nhost_allowlist_extras = ["a.example"]\n', encoding="utf-8")
    overrides = cfg.load_toml_overrides(p)
    assert overrides == {"zombie_strikes": 7, "host_allowlist_extras": ["a.example"]}
    c = cfg.Config(overrides=overrides)
    assert c.get("zombie_strikes") == 7
    assert c.effective()["zombie_strikes"] == (7, "configured")


def test_load_toml_overrides_missing_file_is_empty(tmp_path):
    assert cfg.load_toml_overrides(tmp_path / "nope.toml") == {}


def test_power_block_keys_exist_with_safe_defaults():
    # Off by default: a tool that silently stops your laptop sleeping is a
    # trust hazard, so it must be opted into.
    assert cfg.DEFAULTS["power_block"] == "off"
    assert cfg.DEFAULTS["power_block_requires_ac"] is True
    assert cfg.DEFAULTS["power_block_max_hours"] == 12
    assert cfg.DEFAULTS["power_poll_seconds"] == 30


def test_power_state_max_age_multiplier_default():
    # fix round 1 (2026-08-13): the staleness threshold for the awake
    # loop's cross-process state file — a named prior, not a bare `3` in
    # cli._power_report.
    assert cfg.DEFAULTS["power_state_max_age_multiplier"] == 3


def test_config_defaults_version_covers_the_power_keys():
    assert cfg.CONFIG_DEFAULTS_VERSION >= 17


def test_harden_keys_exist_with_a_legal_default_window():
    from crr.core.harden import valid_span
    start = cfg.DEFAULTS["harden_active_hours_start"]
    end = cfg.DEFAULTS["harden_active_hours_end"]
    assert (start, end) == (8, 2)
    # The default must itself be a window Windows would accept — a default
    # that fails validation would make `crr harden` unusable out of the box.
    assert valid_span(start, end) is None
    assert cfg.DEFAULTS["harden_restart_lookback_days"] == 14


def test_config_defaults_version_covers_the_harden_keys():
    assert cfg.CONFIG_DEFAULTS_VERSION >= 18


def test_reachable_at_boot_keys_exist():
    # A restart-came-up-headless window: WSL/systemd started within this many
    # seconds of MACHINE boot counts as headless (vs. only at login). 5 min is
    # generous slack for a slow cold boot; measured real gap was 39s.
    assert cfg.DEFAULTS["boot_headless_window_seconds"] == 300
    # Empty = "the tailnet active at install time"; crr never silently picks.
    assert cfg.DEFAULTS["boot_preferred_tailnet"] == ""


def test_config_defaults_version_covers_the_boot_keys():
    assert cfg.CONFIG_DEFAULTS_VERSION >= 19


def test_launcher_tag_default():
    assert cfg.DEFAULTS["launcher_tag"] == "tag:crr"
    assert cfg.Config().get("launcher_tag") == "tag:crr"


def test_tunnel_provider_defaults():
    # Tunnel spec 2026-09-02: default preserves current behavior exactly
    # (tailscale, nothing else configured).
    assert cfg.DEFAULTS["tunnel_provider"] == "tailscale"
    assert cfg.DEFAULTS["cloudflare_tunnel_name"] == ""
    assert cfg.DEFAULTS["cloudflare_hostname"] == ""


def test_every_config_key_has_an_apply_rule():
    # A new DEFAULTS key with no rule fails here: the tray app must be able
    # to say what makes any setting take effect.
    assert set(cfg.APPLY_RULES) == set(cfg.DEFAULTS)
    assert all(kind in cfg.APPLY_KINDS for kind in cfg.APPLY_RULES.values())


def test_known_apply_rules():
    assert cfg.APPLY_RULES["dashboard_port"] == "reinstall"
    assert cfg.APPLY_RULES["boot_preferred_tailnet"] == "windows-installer"
    assert cfg.APPLY_RULES["power_block"] == "live"
    assert cfg.APPLY_RULES["dashboard_poll_seconds"] == "restart-web"
    # Read once into the dashboard's page at startup (web.make_web_handler),
    # so an edit needs a dashboard restart; the watchdog re-reads it per pass.
    assert cfg.APPLY_RULES["zombie_strikes"] == "restart-web"
    # The keep-awake holder is built once; its other keys are re-read per poll.
    assert cfg.APPLY_RULES["power_block_max_hours"] == "restart-awake"
    # Diagnostic thresholds no installer bakes in: the boot_/harden_ prefix
    # alone does not make a key windows-installer.
    assert cfg.APPLY_RULES["boot_headless_window_seconds"] == "live"
    assert cfg.APPLY_RULES["harden_restart_lookback_days"] == "live"
    # An import-time injectable prior: crr reads no Config for it.
    assert cfg.APPLY_RULES["reply_tail_lines"] == "fixed"
    # The five dashboard-owned keys: `crr config set` routes them to the
    # dashboard's own stores (settings.json, exclusions.json), which the
    # watchdog, poll and discovery re-read on every pass, not to config.toml.
    assert cfg.APPLY_RULES["remote_control_autokick"] == "live"
    assert cfg.APPLY_RULES["tunnel_provider"] == "live"
    assert cfg.APPLY_RULES["discover_exclude_dirs"] == "live"


@pytest.mark.parametrize("text", ["False", "off", "NO", "0"])
def test_parse_config_value_bools_false(text):
    assert cfg.parse_config_value("rescue_auto_open", text) is False


@pytest.mark.parametrize("text", ["True", "on", "Yes", "1"])
def test_parse_config_value_bools_true(text):
    assert cfg.parse_config_value("rescue_auto_open", text) is True


def test_parse_config_value_bools():
    assert cfg.parse_config_value("remote_control_autokick", "False") is False
    assert cfg.parse_config_value("remote_control_autokick", "off") is False
    assert cfg.parse_config_value("remote_control_autokick", "1") is True


def test_parse_config_value_refuses_a_word_for_a_bool():
    with pytest.raises(cfg.ConfigError):
        cfg.parse_config_value("rescue_auto_open", "maybe")


def test_parse_config_value_int_float_str_list():
    assert cfg.parse_config_value("zombie_strikes", "7") == 7
    assert cfg.parse_config_value("context_tight_fraction", "0.5") == 0.5
    assert cfg.parse_config_value("terminal", " wt ") == " wt "
    assert cfg.parse_config_value("host_allowlist_extras", '["a.example", "b"]') == [
        "a.example", "b"]


def test_parse_config_value_refuses_a_float_for_an_int():
    with pytest.raises(cfg.ConfigError):
        cfg.parse_config_value("zombie_strikes", "5.0")


def test_parse_config_value_refuses_text_for_an_int_or_float():
    with pytest.raises(cfg.ConfigError):
        cfg.parse_config_value("zombie_strikes", "many")
    with pytest.raises(cfg.ConfigError):
        cfg.parse_config_value("context_tight_fraction", "high")
    with pytest.raises(cfg.ConfigError):
        cfg.parse_config_value("context_tight_fraction", "nan")


def test_parse_config_value_refuses_a_list_with_a_number():
    with pytest.raises(cfg.ConfigError):
        cfg.parse_config_value("host_allowlist_extras", '["a", 1]')


def test_parse_config_value_refuses_bad_json_and_non_lists():
    with pytest.raises(cfg.ConfigError):
        cfg.parse_config_value("host_allowlist_extras", "a, b")
    with pytest.raises(cfg.ConfigError):
        cfg.parse_config_value("host_allowlist_extras", '"a"')


def test_parse_config_value_refuses_an_unknown_key():
    with pytest.raises(cfg.ConfigError):
        cfg.parse_config_value("no_such_key", "1")


# --- effective_payload: the contracted shape `crr config --effective --json` prints

def _payload(config=None, owned=None, degraded=False):
    return cfg.effective_payload(config or cfg.Config(), owned=owned or {}, degraded=degraded)


def test_effective_payload_validates():
    from crr.core import contracts
    config = cfg.Config({"zombie_strikes": 7}, overlay={"power_block": "sleep"})
    payload = _payload(config, owned={"remote_control_autokick": False})
    contracts.validate_config_payload(payload)   # must not raise
    assert payload["contract"] == contracts.CONFIG_CONTRACT_VERSION
    assert payload["defaults_version"] == cfg.CONFIG_DEFAULTS_VERSION
    assert payload["degraded"] is False
    assert set(payload["keys"]) == set(cfg.DEFAULTS)
    assert tuple(payload["keys"]["zombie_strikes"]) == contracts.CONFIG_KEY_FIELDS
    assert list(payload["keys"]) == sorted(cfg.DEFAULTS)


def test_effective_payload_reports_value_default_origin_type_and_apply():
    config = cfg.Config({"zombie_strikes": 7, "terminal": "kitty"},
                        overlay={"power_block": "sleep", "context_tight_fraction": 0.5})
    keys = _payload(config)["keys"]
    assert keys["zombie_strikes"] == {
        "value": 7, "default": 5, "origin": "configured", "type": "int",
        "apply": cfg.APPLY_RULES["zombie_strikes"],
        "range": {"min": 1, "max": 2_147_483_647, "zero_ok": False}}
    assert keys["power_block"] == {
        "value": "sleep", "default": "off", "origin": "override", "type": "str",
        "apply": "live", "range": None}
    assert keys["close_grace_seconds"]["origin"] == "default"
    assert keys["close_grace_seconds"]["value"] == keys["close_grace_seconds"]["default"]
    assert keys["context_tight_fraction"]["type"] == "float"
    assert keys["rescue_auto_open"]["type"] == "bool"      # not "int"
    assert keys["host_allowlist_extras"]["type"] == "list"
    assert keys["reply_tail_lines"]["apply"] == "fixed"
    for key, fields in keys.items():
        assert fields["apply"] == cfg.APPLY_RULES[key]


def test_dashboard_overrides_show_as_override():
    config = cfg.Config({"remote_control_autokick": True})
    owned = {"remote_control_autokick": False, "tunnel_provider": "cloudflare"}
    keys = _payload(config, owned=owned)["keys"]
    assert keys["tunnel_provider"]["value"] == "cloudflare"
    assert keys["tunnel_provider"]["origin"] == "override"
    assert keys["tunnel_provider"]["default"] == "tailscale"
    assert keys["remote_control_autokick"]["value"] is False
    assert keys["remote_control_autokick"]["origin"] == "override"
    assert keys["remote_control_autokick"]["default"] is True
    # a dashboard key with nothing stored keeps the config.toml/default answer
    assert keys["cloudflare_hostname"]["origin"] == "default"


def test_effective_payload_does_not_alias_the_defaults():
    keys = _payload()["keys"]
    keys["host_allowlist_extras"]["default"].append("x")
    keys["host_allowlist_extras"]["value"].append("y")
    assert cfg.DEFAULTS["host_allowlist_extras"] == []


def test_effective_payload_refuses_an_owned_value_for_an_unknown_key():
    with pytest.raises(cfg.ConfigError):
        _payload(owned={"no_such_key": 1})


def test_every_list_default_holds_strings():
    # check_value relies on this: a list setting is a list of strings.
    for key, default in cfg.DEFAULTS.items():
        if isinstance(default, list):
            assert all(isinstance(v, str) for v in default), key


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_check_value_refuses_a_float_that_is_not_finite(bad):
    # A config.toml can say `nan` or `inf`; the tray's JSON.parse rejects the
    # whole --effective payload if one ever reaches stdout.
    with pytest.raises(cfg.ConfigError, match="context_tight_fraction"):
        cfg.check_value("context_tight_fraction", bad)
    with pytest.raises(cfg.ConfigError):
        cfg.Config({"takeover_idle_seconds": bad})
    with pytest.raises(cfg.ConfigError):
        cfg.Config(overlay={"takeover_idle_seconds": bad})
    cfg.check_value("context_tight_fraction", 0.5)   # must not raise


def test_check_value_refuses_a_list_with_a_non_string():
    for bad in ([1], ["a", 2], [None], [["a"]], [True]):
        with pytest.raises(cfg.ConfigError, match="host_allowlist_extras"):
            cfg.check_value("host_allowlist_extras", bad)
    with pytest.raises(cfg.ConfigError):
        cfg.Config({"host_allowlist_extras": [1]})
    with pytest.raises(cfg.ConfigError):
        cfg.Config(overlay={"discover_exclude_dirs": [1]})
    cfg.check_value("host_allowlist_extras", ["a", "b"])   # must not raise
    cfg.check_value("host_allowlist_extras", [])


def test_new_session_defaults_and_how_they_apply():
    # The web surface is on by default; one key turns both endpoints off.
    assert cfg.DEFAULTS["new_session"] is True
    assert cfg.DEFAULTS["new_session_dir_cap"] == 500
    assert cfg.DEFAULTS["new_session_suggest_cap"] == 8
    assert cfg.DEFAULTS["new_session_settle_seconds"] == 1.0
    for key in ("new_session", "new_session_dir_cap", "new_session_suggest_cap",
                "new_session_settle_seconds"):
        # `crr web` reads them from the config it loads once.
        assert cfg.APPLY_RULES[key] == "restart-web"


def test_new_session_max_live_default_and_zero_means_no_limit():
    assert cfg.DEFAULTS["new_session_max_live"] == 8
    assert cfg.APPLY_RULES["new_session_max_live"] == "restart-web"
    assert cfg.BOUNDS["new_session_max_live"].zero_ok is True
    cfg.check_value("new_session_max_live", 0)
    cfg.check_value("new_session_max_live", 1)
    with pytest.raises(cfg.ConfigError):
        cfg.check_value("new_session_max_live", -1)


def test_new_session_clone_keys_defaults_and_ranges():
    assert cfg.DEFAULTS["new_session_clone"] is True
    assert cfg.DEFAULTS["new_session_clone_timeout_seconds"] == 90
    assert cfg.DEFAULTS["new_session_clone_error_chars"] == 300
    for key in ("new_session_clone", "new_session_clone_timeout_seconds",
                "new_session_clone_error_chars"):
        assert cfg.APPLY_RULES[key] == "restart-web"
    # A time limit of 0 would be "no limit": not offered.
    for bad in (0, -1, 4, 3601):
        with pytest.raises(cfg.ConfigError):
            cfg.check_value("new_session_clone_timeout_seconds", bad)
    cfg.check_value("new_session_clone_timeout_seconds", 5)
    cfg.check_value("new_session_clone_timeout_seconds", 3600)
    # 0 = show nothing git wrote.
    cfg.check_value("new_session_clone_error_chars", 0)
    with pytest.raises(cfg.ConfigError):
        cfg.check_value("new_session_clone_error_chars", 2001)
    with pytest.raises(cfg.ConfigError):
        cfg.check_value("new_session_clone", "yes")


def test_saved_start_defaults_and_ranges():
    assert cfg.DEFAULTS["saved_starts_max"] == 20
    assert cfg.DEFAULTS["saved_start_name_max_chars"] == 80
    assert cfg.DEFAULTS["saved_start_late_grace_minutes"] == 60
    for key in ("saved_starts_max", "saved_start_name_max_chars",
                "saved_start_late_grace_minutes"):
        # Each is shown by the dashboard from the config `crr web` loaded.
        assert cfg.APPLY_RULES[key] == "restart-web"
        # 0 saves nothing, names nothing, and misses every start.
        with pytest.raises(cfg.ConfigError):
            cfg.check_value(key, 0)
        cfg.check_value(key, 1)


def test_new_session_pin_cap_default():
    assert cfg.DEFAULTS["new_session_pin_cap"] == 20
    assert cfg.APPLY_RULES["new_session_pin_cap"] == "restart-web"
    with pytest.raises(cfg.ConfigError):
        cfg.check_value("new_session_pin_cap", 0)


def test_new_session_prompt_limit_default_and_range():
    assert cfg.DEFAULTS["new_session_prompt_max_bytes"] == 8000
    assert cfg.APPLY_RULES["new_session_prompt_max_bytes"] == "restart-web"
    # The ceiling is what tmux can carry: its 16 KiB command limit, less the
    # longest folder path and the rest of the command line.
    assert cfg.BOUNDS["new_session_prompt_max_bytes"] == cfg.Bounds(1, 11264, False)
    cfg.check_value("new_session_prompt_max_bytes", 11264)
    for bad in (0, 11265, -1):
        with pytest.raises(cfg.ConfigError):
            cfg.check_value("new_session_prompt_max_bytes", bad)


# --------------------------------------------------------------------------
# Range checks (#183): a value of the right type can still be nonsense.
# --------------------------------------------------------------------------

def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


_NUMERIC_KEYS = sorted(k for k, v in cfg.DEFAULTS.items() if _is_number(v))


def test_every_numeric_key_has_bounds_and_nothing_else_does():
    # A new numeric DEFAULTS key with no BOUNDS entry fails here, so a setting
    # can never reach `crr config set` or the tray without a range.
    assert sorted(cfg.BOUNDS) == _NUMERIC_KEYS


@pytest.mark.parametrize("key", _NUMERIC_KEYS)
def test_bounds_are_well_formed_and_hold_the_default(key):
    bounds = cfg.BOUNDS[key]
    default = cfg.DEFAULTS[key]
    # min and max have the key's own type, so the payload can declare them.
    assert type(bounds.min) is type(default), key
    assert type(bounds.max) is type(default), key
    assert isinstance(bounds.zero_ok, bool), key
    # `min` is the smallest accepted value other than 0; zero is its own flag.
    assert 0 < bounds.min <= bounds.max, key
    cfg.check_value(key, default)                 # every default is in range
    cfg.check_value(key, bounds.min)
    cfg.check_value(key, bounds.max)


@pytest.mark.parametrize("key", _NUMERIC_KEYS)
def test_no_setting_accepts_a_negative_or_a_value_past_its_max(key):
    bounds = cfg.BOUNDS[key]
    one = type(cfg.DEFAULTS[key])(1)
    for bad in (-one, bounds.max + one):
        with pytest.raises(cfg.ConfigError, match=key):
            cfg.check_value(key, bad)
    if bounds.zero_ok:
        cfg.check_value(key, type(cfg.DEFAULTS[key])(0))
    else:
        with pytest.raises(cfg.ConfigError, match=key):
            cfg.check_value(key, type(cfg.DEFAULTS[key])(0))


@pytest.mark.parametrize("key,bad", [
    ("dashboard_port", 0), ("dashboard_port", 65536), ("dashboard_port", 70000),
    ("dashboard_port", 99999), ("dashboard_port", -1),
    ("zombie_strikes", -1), ("zombie_strikes", 0),
    ("archive_retention_days", -5),
    ("watchdog_interval_seconds", 0),
    ("logs_default_lines", 0), ("logs_default_lines", -5),
    ("interop_timeout_seconds", 0), ("interop_timeout_seconds", -3),
    ("diagnose_event_cap", 0), ("new_session_dir_cap", 0),
    ("takeover_poll_seconds", 0.0), ("takeover_idle_seconds", -1.0),
    ("context_tight_fraction", 0.0), ("context_bytes_per_token", 0),
    ("harden_active_hours_start", 24), ("boot_holder_rearm_minutes", 0),
    ("power_block_max_hours", 0), ("confirm_arm_seconds", 0),
    ("last_prompt_display_cap", 0),
])
def test_check_value_refuses_a_value_that_cannot_work(key, bad):
    with pytest.raises(cfg.ConfigError, match=key):
        cfg.check_value(key, bad)
    with pytest.raises(cfg.ConfigError):
        cfg.Config({key: bad})
    with pytest.raises(cfg.ConfigError):
        cfg.Config(overlay={key: bad})


@pytest.mark.parametrize("key,good", [
    ("dashboard_port", 1), ("dashboard_port", 80), ("dashboard_port", 65535),
    # 0 means something for these, so it stays legal:
    ("recall_per_session_cap", 0),        # no per-session cap
    ("recall_scan_byte_budget", 0),       # unlimited
    ("recall_scan_byte_budget", 50 * 1024 ** 3),   # a byte count outgrows 32 bits
    ("new_session_settle_seconds", 0.0),  # skip the settle check
    ("new_session_suggest_cap", 0),       # offer no recent folders
    ("takeover_max_wait_seconds", 0.0),   # take over only if idle right now
    ("close_grace_seconds", 0),           # force at once
    ("web_restart_seconds", 0),           # systemd restarts at once
    ("bridge_kick_cooldown_seconds", 0),  # the attempt cap still bounds kicks
    ("archive_retention_days", 0),        # keep no archive
    ("harden_active_hours_start", 0),     # midnight
    ("harden_active_hours_end", 23),
    ("flash_ms", 0), ("filter_debounce_ms", 0), ("reload_delay_ms", 0),
    ("context_compact_fraction", 1.5),    # the estimate is rough; past 1 is legal
    ("interop_timeout_seconds", 600),     # generous, not advisory
])
def test_check_value_accepts_the_edges_and_the_meaningful_zeros(key, good):
    cfg.check_value(key, good)
    assert cfg.Config({key: good}).get(key) == good


def test_a_range_error_says_what_is_allowed():
    with pytest.raises(cfg.ConfigError) as exc:
        cfg.check_value("dashboard_port", 0)
    assert str(exc.value) == "config 'dashboard_port' must be between 1 and 65535, got 0"
    # zero next to a whole-number range reads as one range
    with pytest.raises(cfg.ConfigError, match="between 0 and 23, got 24"):
        cfg.check_value("harden_active_hours_end", 24)
    # zero apart from the range is named apart
    with pytest.raises(cfg.ConfigError, match=r"must be 0, or between .* got -1\.0"):
        cfg.check_value("new_session_settle_seconds", -1.0)


def test_a_wrong_type_is_still_reported_as_a_type_error():
    # The type rule runs first: "1" for a port is a type mistake, not a range.
    with pytest.raises(cfg.ConfigError, match="must be int, got str"):
        cfg.check_value("dashboard_port", "1")
    with pytest.raises(cfg.ConfigError, match="must be int, got bool"):
        cfg.check_value("dashboard_port", True)


def test_parse_config_value_refuses_an_out_of_range_number():
    for key, text in (("dashboard_port", "0"), ("dashboard_port", "99999"),
                      ("logs_default_lines", "-5"), ("takeover_poll_seconds", "0")):
        with pytest.raises(cfg.ConfigError, match=key):
            cfg.parse_config_value(key, text)
    assert cfg.parse_config_value("dashboard_port", "9000") == 9000


def test_effective_payload_reports_each_numeric_keys_range():
    from crr.core import contracts
    payload = _payload()
    contracts.validate_config_payload(payload)
    keys = payload["keys"]
    assert keys["dashboard_port"]["range"] == {"min": 1, "max": 65535, "zero_ok": False}
    assert keys["recall_per_session_cap"]["range"]["zero_ok"] is True
    assert isinstance(keys["takeover_poll_seconds"]["range"]["min"], float)
    for key, fields in keys.items():
        if key in cfg.BOUNDS:
            b = cfg.BOUNDS[key]
            assert fields["range"] == {"min": b.min, "max": b.max, "zero_ok": b.zero_ok}
        else:
            assert fields["range"] is None, key    # bool, str and list settings
