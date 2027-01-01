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
