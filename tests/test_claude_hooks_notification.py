"""crr's second entry in Claude Code's user settings: the Notification hook.

``crr hooks --install`` adds one ``Notification`` command hook beside the
``SessionEnd`` one. These tests are the pure half, for that event: the same
merge (``crr.core.claude_hooks``), asked about another event. Everything the
SessionEnd entry is tested for in ``test_claude_hooks.py`` holds here too;
what is checked below is the entry's own shape and that the two events never
touch each other's entries.
"""

import copy

import pytest

from crr.core import claude_hooks

BIN = "/home/u/.local/bin/crr"
NOTE = claude_hooks.NOTIFICATION
END = claude_hooks.SESSION_END


def _theirs(command="notify-send waiting", **extra):
    return {"hooks": [dict({"type": "command", "command": command}, **extra)]}


def test_the_two_events_crr_installs():
    assert claude_hooks.EVENTS == ("SessionEnd", "Notification")
    assert claude_hooks.EVENT == END == "SessionEnd"          # the default, as before


def test_the_notification_entry_runs_in_the_background_with_a_time_limit():
    group = claude_hooks.hook_group(BIN, NOTE)
    assert group == {"hooks": [{
        "type": "command",
        "command": f"{BIN} hook notification --installed-by=crr-hooks/1",
        "async": True,
        "timeout": claude_hooks.NOTIFICATION_TIMEOUT_SECONDS,
    }]}
    assert "matcher" not in group                    # every notification type
    assert 0 < claude_hooks.NOTIFICATION_TIMEOUT_SECONDS <= 60


def test_the_session_end_entry_is_unchanged():
    assert claude_hooks.hook_group(BIN) == claude_hooks.hook_group(BIN, END) == {"hooks": [{
        "type": "command", "command": f"{BIN} hook session-end --installed-by=crr-hooks/1"}]}


def test_an_event_crr_does_not_install_is_refused():
    for act in (lambda: claude_hooks.hook_group(BIN, "PermissionRequest"),
                lambda: claude_hooks.install({}, BIN, "PermissionRequest"),
                lambda: claude_hooks.uninstall({}, "PermissionRequest"),
                lambda: claude_hooks.status({}, BIN, "PermissionRequest")):
        with pytest.raises(ValueError):
            act()


def test_crr_never_installs_a_permission_request_hook():
    assert "PermissionRequest" not in claude_hooks.EVENTS
    settings = {}
    for event in claude_hooks.EVENTS:
        settings, _ = claude_hooks.install(settings, BIN, event)
    assert set(settings["hooks"]) == {"SessionEnd", "Notification"}


def test_install_adds_the_notification_entry_after_whatever_is_there():
    settings = {"model": "opus", "hooks": {"Notification": [_theirs()]}}
    before = copy.deepcopy(settings)
    new, changed = claude_hooks.install(settings, BIN, NOTE)
    assert changed and settings == before
    assert new == {"model": "opus", "hooks": {"Notification": [
        _theirs(), claude_hooks.hook_group(BIN, NOTE)]}}
    again, changed = claude_hooks.install(new, BIN, NOTE)
    assert not changed and again == new


def test_each_event_keeps_to_its_own_entry():
    both, _ = claude_hooks.install({}, BIN, END)
    both, _ = claude_hooks.install(both, BIN, NOTE)
    assert claude_hooks.status(both, BIN, END).current
    assert claude_hooks.status(both, BIN, NOTE).current
    # Taking one out leaves the other exactly as it was.
    only_end, removed = claude_hooks.uninstall(both, NOTE)
    assert removed == 1 and only_end == {"hooks": {"SessionEnd": [claude_hooks.hook_group(BIN)]}}
    only_note, removed = claude_hooks.uninstall(both, END)
    assert removed == 1
    assert only_note == {"hooks": {"Notification": [claude_hooks.hook_group(BIN, NOTE)]}}
    nothing, removed = claude_hooks.uninstall(only_note, NOTE)
    assert removed == 1 and nothing == {}


def test_an_entry_filed_under_the_wrong_event_is_not_crrs_there():
    # The session-end command under Notification (and the other way round)
    # was not written by this installer, so it is somebody's own.
    settings = {"hooks": {"Notification": [claude_hooks.hook_group(BIN, END)],
                          "SessionEnd": [claude_hooks.hook_group(BIN, NOTE)]}}
    assert not claude_hooks.status(settings, BIN, NOTE).installed
    assert not claude_hooks.status(settings, BIN, END).installed
    for event in claude_hooks.EVENTS:
        back, removed = claude_hooks.uninstall(settings, event)
        assert removed == 0 and back == settings


def test_an_older_notification_entry_is_replaced_by_the_current_one():
    old = {"matcher": "permission_prompt", "hooks": [{
        "type": "command", "command": "/old/crr hook notification --installed-by=crr-hooks/0"}]}
    settings = {"hooks": {"Notification": [old, _theirs()]}}
    state = claude_hooks.status(settings, BIN, NOTE)
    assert state.installed and not state.current
    new, changed = claude_hooks.install(settings, BIN, NOTE)
    assert changed
    assert new["hooks"]["Notification"] == [_theirs(), claude_hooks.hook_group(BIN, NOTE)]


def test_an_entry_without_the_background_flag_is_not_current():
    # Written by hand without "async": Claude Code would wait for it.
    bare = {"hooks": [{"type": "command",
                       "command": claude_hooks.hook_command(BIN, NOTE)}]}
    state = claude_hooks.status({"hooks": {"Notification": [bare]}}, BIN, NOTE)
    assert state.installed and not state.current


@pytest.mark.parametrize("settings, what", [
    ({"hooks": {"Notification": {}}}, "hooks.Notification"),
    ({"hooks": {"Notification": None}}, "hooks.Notification"),
])
def test_a_notification_list_of_the_wrong_type_is_refused(settings, what):
    before = copy.deepcopy(settings)
    for act in (lambda: claude_hooks.install(settings, BIN, NOTE),
                lambda: claude_hooks.uninstall(settings, NOTE),
                lambda: claude_hooks.status(settings, BIN, NOTE)):
        with pytest.raises(claude_hooks.ShapeError) as err:
            act()
        assert what in str(err.value)
    assert settings == before


def test_owned_commands_are_listed_per_event():
    both, _ = claude_hooks.install({}, BIN, END)
    both, _ = claude_hooks.install(both, BIN, NOTE)
    assert claude_hooks.owned_commands(both) == (claude_hooks.hook_command(BIN),)
    assert claude_hooks.owned_commands(both, NOTE) == (claude_hooks.hook_command(BIN, NOTE),)
