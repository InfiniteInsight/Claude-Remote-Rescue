"""The settings behind "needs you" and the phone notification (config v43)."""

import pytest

from crr.core import claude_hooks
from crr.core import config as cfg

_KEYS = {
    "attention_clear_margin_seconds": 2,
    "attention_max_age_hours": 24,
    "attention_hook_check_seconds": 30,
    "attention_log_max_bytes": 65536,
    "notify_timeout_seconds": 5,
    "notify_min_interval_seconds": 60,
    "notify_permission": True,
    "notify_question": True,
    "notify_idle": True,
}


def test_the_defaults():
    for key, default in _KEYS.items():
        assert cfg.DEFAULTS[key] == default, key
        assert type(cfg.DEFAULTS[key]) is type(default), key
    assert cfg.CONFIG_DEFAULTS_VERSION >= 43


def test_what_the_dashboard_reads_needs_a_dashboard_restart_and_the_rest_is_live():
    # `crr web` loads config once; the hook command loads it on every run.
    for key in ("attention_clear_margin_seconds", "attention_max_age_hours",
                "attention_hook_check_seconds"):
        assert cfg.APPLY_RULES[key] == "restart-web", key
    for key in ("attention_log_max_bytes", "notify_timeout_seconds",
                "notify_min_interval_seconds", "notify_permission", "notify_question",
                "notify_idle"):
        assert cfg.APPLY_RULES[key] == "live", key


@pytest.mark.parametrize("key", ["attention_clear_margin_seconds",
                                 "attention_hook_check_seconds",
                                 "attention_log_max_bytes",
                                 "notify_min_interval_seconds"])
def test_zero_means_something_for_these(key):
    # 0 = any later write clears / read the settings on every poll / keep no
    # log / never hold a notification back.
    cfg.check_value(key, 0)


@pytest.mark.parametrize("key", ["attention_max_age_hours", "notify_timeout_seconds"])
def test_zero_is_refused_where_it_would_break_the_mechanism(key):
    # Every record expired as it is written; a request that times out at once.
    with pytest.raises(cfg.ConfigError):
        cfg.check_value(key, 0)


def test_the_request_cannot_outlast_the_hook_that_makes_it():
    # Claude Code stops the hook at its own timeout; the request's limit has
    # to end first so the outcome is always logged.
    assert cfg.BOUNDS["notify_timeout_seconds"].max < claude_hooks.NOTIFICATION_TIMEOUT_SECONDS
    with pytest.raises(cfg.ConfigError):
        cfg.check_value("notify_timeout_seconds", claude_hooks.NOTIFICATION_TIMEOUT_SECONDS)


def test_there_is_no_setting_for_where_notifications_go():
    # The address and token live in a private store written by `crr notify`
    # only. A config key would let the dashboard's settings write set an
    # outbound URL.
    for key in cfg.DEFAULTS:
        assert not (key.startswith("notify") and ("url" in key or "token" in key)), key
