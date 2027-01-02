"""Config keys for the dashboard's Terminal and Chat views (defaults v37)."""

import pytest

from crr.core import config as cfg

_KEYS = {
    # The two switches: reading (pane + chat) and typing.
    "session_view": True,
    "session_input": True,
    "session_input_max_chars": 10000,
    "session_input_key_delay_seconds": 0.3,
    "session_pane_scrollback_lines": 200,
    "session_pane_max_chars": 20000,
    "session_view_poll_seconds": 2,
    "session_chat_page_messages": 50,
    "session_chat_message_max_chars": 8000,
    "session_chat_tool_summary_chars": 160,
}


def test_session_view_defaults():
    for key, default in _KEYS.items():
        assert cfg.DEFAULTS[key] == default, key
        assert type(cfg.DEFAULTS[key]) is type(default), key


def test_session_view_keys_apply_on_a_dashboard_restart():
    # `crr web` reads them from the config it loads once.
    for key in _KEYS:
        assert cfg.APPLY_RULES[key] == "restart-web", key


def test_config_defaults_version_covers_the_session_view_keys():
    assert cfg.CONFIG_DEFAULTS_VERSION >= 37


@pytest.mark.parametrize("key", ["session_input_key_delay_seconds",
                                 "session_pane_scrollback_lines"])
def test_zero_is_meaningful_for_the_delay_and_the_scrollback(key):
    # 0 = no pause before the key / the visible screen only.
    cfg.check_value(key, type(cfg.DEFAULTS[key])(0))


@pytest.mark.parametrize("key", ["session_input_max_chars", "session_pane_max_chars",
                                 "session_view_poll_seconds", "session_chat_page_messages",
                                 "session_chat_message_max_chars",
                                 "session_chat_tool_summary_chars"])
def test_zero_cannot_work_for_the_caps_and_the_poll(key):
    # A cap of 0 shows nothing; a 0 s poll is a busy loop in the page.
    with pytest.raises(cfg.ConfigError):
        cfg.check_value(key, 0)


def test_the_switches_refuse_a_non_bool():
    for key in ("session_view", "session_input"):
        with pytest.raises(cfg.ConfigError):
            cfg.Config({key: 1})


# --------------------------------------------------------------------------
# Defaults v44: reading needs the login, the "what changed" view, uploads,
# and a ceiling on every other request body.
# --------------------------------------------------------------------------

_V44_KEYS = {
    "session_view_requires_login": True,
    "session_changes": True,
    "session_changes_timeout_seconds": 10,
    "session_changes_max_files": 200,
    "session_changes_max_diff_bytes": 262144,
    "session_upload": True,
    "upload_max_bytes": 10 * 1024 * 1024,
    "upload_idle_timeout_seconds": 30,
    "request_body_max_bytes": 1024 * 1024,
}


def test_v44_defaults():
    assert cfg.CONFIG_DEFAULTS_VERSION >= 44
    for key, default in _V44_KEYS.items():
        assert cfg.DEFAULTS[key] == default, key
        assert type(cfg.DEFAULTS[key]) is type(default), key
        assert cfg.APPLY_RULES[key] == "restart-web", key


def test_reading_needs_the_login_unless_it_is_switched_off():
    # The product owner's rule: "to chat you should definitely have password
    # login enabled". Secure by default; the key is the way back.
    assert cfg.DEFAULTS["session_view_requires_login"] is True
    assert cfg.Config({"session_view_requires_login": False}).get(
        "session_view_requires_login") is False


@pytest.mark.parametrize("key", ["session_view_requires_login", "session_changes",
                                 "session_upload"])
def test_the_v44_switches_refuse_a_non_bool(key):
    with pytest.raises(cfg.ConfigError):
        cfg.Config({key: 1})


@pytest.mark.parametrize("key", [k for k, v in _V44_KEYS.items() if type(v) is int])
def test_zero_cannot_work_for_any_v44_number(key):
    # A 0 s timeout stops git before it answers, a 0 cap shows nothing, and a
    # 0-byte limit refuses every upload (session_upload is the off switch).
    with pytest.raises(cfg.ConfigError):
        cfg.check_value(key, 0)


@pytest.mark.parametrize("key,low,high", [
    ("session_changes_timeout_seconds", 1, 120),
    ("session_changes_max_files", 1, 5000),
    ("session_changes_max_diff_bytes", 1024, 8 * 1024 * 1024),
    ("upload_max_bytes", 1, 100 * 1024 * 1024),
    ("upload_idle_timeout_seconds", 1, 3600),
    ("request_body_max_bytes", 64 * 1024, 64 * 1024 * 1024),
])
def test_the_v44_numbers_have_the_ranges_their_comments_give(key, low, high):
    cfg.check_value(key, low)
    cfg.check_value(key, high)
    for outside in (low - 1, high + 1):
        with pytest.raises(cfg.ConfigError):
            cfg.check_value(key, outside)


def test_the_request_ceiling_default_is_above_anything_the_page_sends():
    # The largest body the page sends is a typed message: every character
    # JSON-escaped as a surrogate pair (12 bytes), plus the envelope.
    worst_input = cfg.DEFAULTS["session_input_max_chars"] * 12 + 4096
    assert cfg.DEFAULTS["request_body_max_bytes"] >= 8 * worst_input
    assert cfg.DEFAULTS["request_body_max_bytes"] > cfg.DEFAULTS["new_session_prompt_max_bytes"] * 12
    # An upload is the one body that may be larger, and has its own limit.
    assert cfg.DEFAULTS["upload_max_bytes"] > cfg.DEFAULTS["request_body_max_bytes"]
