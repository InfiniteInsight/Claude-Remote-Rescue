"""crr's one entry in Claude Code's user settings: the merge (#170).

``crr hooks --install`` adds a ``SessionEnd`` command hook to the USER's
``~/.claude/settings.json``. These tests are the pure half: given the
settings as parsed JSON, what comes out. The file itself (links, modes,
backups) is ``test_claude_settings.py``.

The shape is the one Claude Code's hooks reference documents
(https://code.claude.com/docs/en/hooks.md#configuration)::

    {"hooks": {"SessionEnd": [{"matcher": "...", "hooks": [
        {"type": "command", "command": "..."}]}]}}
"""

import copy
import json
import shlex

import pytest

from crr.core import claude_hooks

BIN = "/home/u/.local/bin/crr"


def _theirs(command="notify-send bye", matcher=None, **extra):
    group = {"hooks": [dict({"type": "command", "command": command}, **extra)]}
    if matcher is not None:
        group["matcher"] = matcher
    return group


def _ours(crr_bin=BIN):
    return claude_hooks.hook_group(crr_bin)


# A settings file with plenty that is not crr's, in a deliberate key order.
BUSY = {
    "$schema": "https://json.schemastore.org/claude-code-settings.json",
    "permissions": {"allow": ["Bash(npm run lint)"], "deny": ["Read(./.env)"]},
    "env": {"FOO": "bar", "N": "1"},
    "hooks": {
        "PreToolUse": [{"matcher": "Bash", "hooks": [
            {"type": "command", "command": "/home/u/bin/guard.sh", "timeout": 5}]}],
        "SessionEnd": [
            _theirs("rm -f /tmp/claude-scratch-*.txt", matcher="clear"),
            _theirs("/home/u/bin/log-end.sh", timeout=3, statusMessage="logging"),
        ],
        "Stop": [],
    },
    "model": "opus",
    "statusLine": {"type": "command", "command": "~/.claude/statusline.sh"},
    "unknownFutureKey": [1, 2.5, None, True, {"deep": {"er": "ü"}}],
}


# --- what crr adds ------------------------------------------------------------

def test_the_entry_is_one_command_hook_that_runs_on_every_reason():
    group = _ours()
    assert group == {"hooks": [{
        "type": "command",
        "command": f"{BIN} hook session-end --installed-by=crr-hooks/1",
    }]}
    # No matcher (every reason reaches crr, which decides), and no timeout:
    # a per-hook timeout would raise the budget Claude Code waits at exit.
    assert "matcher" not in group and "timeout" not in group["hooks"][0]


def test_a_path_with_spaces_or_shell_characters_is_quoted_for_sh():
    odd = "/opt/my crr/$(whoami)/crr's"
    command = claude_hooks.hook_command(odd)
    assert shlex.split(command) == [odd, "hook", "session-end", "--installed-by=crr-hooks/1"]


@pytest.mark.parametrize("bad", ["", "crr", "bin/crr", "/path/with\nnewline/crr", None])
def test_a_crr_path_that_is_not_absolute_and_plain_is_refused(bad):
    # A relative path would be looked up on whatever PATH the hook runs with.
    with pytest.raises(ValueError):
        claude_hooks.hook_command(bad)


# --- install ------------------------------------------------------------------

def test_install_into_empty_settings():
    new, changed = claude_hooks.install({}, BIN)
    assert changed
    assert new == {"hooks": {"SessionEnd": [_ours()]}}


def test_install_keeps_every_other_key_and_every_other_hook():
    before = copy.deepcopy(BUSY)
    new, changed = claude_hooks.install(BUSY, BIN)
    assert changed
    assert BUSY == before                                    # the input is not modified
    assert list(new) == list(BUSY)                           # key order kept
    assert list(new["hooks"]) == list(BUSY["hooks"])
    assert new["hooks"]["SessionEnd"] == BUSY["hooks"]["SessionEnd"] + [_ours()]
    stripped = copy.deepcopy(new)
    stripped["hooks"]["SessionEnd"].pop()
    assert json.dumps(stripped) == json.dumps(BUSY)          # all else identical, in order


def test_install_twice_changes_nothing_the_second_time():
    once, _ = claude_hooks.install(BUSY, BIN)
    twice, changed = claude_hooks.install(once, BIN)
    assert not changed
    assert twice == once
    assert sum(g == _ours() for g in twice["hooks"]["SessionEnd"]) == 1


def test_install_replaces_an_entry_from_an_older_crr():
    older = {"matcher": "prompt_input_exit", "hooks": [{
        "type": "command", "timeout": 10,
        "command": "/old/place/crr hook session-end --installed-by=crr-hooks/0"}]}
    settings = {"hooks": {"SessionEnd": [_theirs("a"), older, _theirs("b")]}}
    new, changed = claude_hooks.install(settings, BIN)
    assert changed
    assert new["hooks"]["SessionEnd"] == [_theirs("a"), _theirs("b"), _ours()]


def test_install_replaces_an_entry_whose_crr_path_moved():
    settings = {"hooks": {"SessionEnd": [_ours("/somewhere/else/crr")]}}
    new, changed = claude_hooks.install(settings, BIN)
    assert changed and new == {"hooks": {"SessionEnd": [_ours()]}}


def test_replacing_crrs_own_entry_keeps_every_key_where_it_was():
    settings = {"hooks": {"SessionEnd": [_ours("/moved/crr")], "Stop": []}, "model": "opus"}
    new, _ = claude_hooks.install(settings, BIN)
    assert json.dumps(new) == json.dumps(
        {"hooks": {"SessionEnd": [_ours()], "Stop": []}, "model": "opus"})


def test_install_collapses_duplicates_to_one():
    settings = {"hooks": {"SessionEnd": [_ours(), _theirs(), _ours()]}}
    new, changed = claude_hooks.install(settings, BIN)
    assert changed
    assert new["hooks"]["SessionEnd"] == [_theirs(), _ours()]


def test_install_moves_crrs_handler_out_of_a_group_it_shares():
    # Someone merged crr's handler into their own group, under their matcher.
    mine = _ours()["hooks"][0]
    shared = {"matcher": "clear", "hooks": [{"type": "command", "command": "x"}, mine]}
    new, changed = claude_hooks.install({"hooks": {"SessionEnd": [shared]}}, BIN)
    assert changed
    assert new["hooks"]["SessionEnd"] == [
        {"matcher": "clear", "hooks": [{"type": "command", "command": "x"}]}, _ours()]


@pytest.mark.parametrize("matcher", ["", "*"])
def test_a_match_all_matcher_on_crrs_own_group_is_left_alone(matcher):
    group = dict(_ours(), matcher=matcher)
    settings = {"hooks": {"SessionEnd": [group]}}
    new, changed = claude_hooks.install(settings, BIN)
    assert not changed and new == settings


def test_a_hook_of_another_tool_that_merely_mentions_crr_is_not_crrs():
    lookalikes = [
        _theirs("/usr/bin/crr status"),
        _theirs("echo --installed-by=crr-hooks/1"),
        _theirs("crr hook session-end --installed-by=crr-hooks/1x"),
        _theirs("crr hook session-end --installed-by=crr-hooks/1 | tee -a ~/ends.log"),
        _theirs("crr hook session-start --installed-by=crr-hooks/1"),
        _theirs("hook session-end --installed-by=crr-hooks/1"),       # no program in front
        _theirs("crr hook session-end --installed-by=crr-hooks/"),
        _theirs("mycrr --installed-by=crr-hooks"),
        {"hooks": [{"type": "http", "url": "http://x/--installed-by=crr-hooks/1"}]},
        {"hooks": [{"type": "prompt", "prompt": "x --installed-by=crr-hooks/1 y"}]},
    ]
    settings = {"hooks": {"SessionEnd": copy.deepcopy(lookalikes)}}
    assert not claude_hooks.status(settings, BIN).installed
    new, changed = claude_hooks.install(settings, BIN)
    assert new["hooks"]["SessionEnd"] == lookalikes + [_ours()]
    back, removed = claude_hooks.uninstall(new)
    assert removed == 1 and back == settings


def test_crrs_marker_under_another_event_is_not_touched():
    settings = {"hooks": {"Stop": [_ours()]}}
    new, _ = claude_hooks.install(settings, BIN)
    assert new["hooks"]["Stop"] == [_ours()]
    back, removed = claude_hooks.uninstall(new)
    assert removed == 1 and back == settings


@pytest.mark.parametrize("settings, what", [
    ({"hooks": []}, "hooks"),
    ({"hooks": None}, "hooks"),
    ({"hooks": "SessionEnd"}, "hooks"),
    ({"hooks": {"SessionEnd": {}}}, "hooks.SessionEnd"),
    ({"hooks": {"SessionEnd": None}}, "hooks.SessionEnd"),
    ({"hooks": {"SessionEnd": "crr"}}, "hooks.SessionEnd"),
])
def test_a_container_of_the_wrong_type_is_refused_by_all_three(settings, what):
    before = copy.deepcopy(settings)
    for act in (lambda: claude_hooks.install(settings, BIN),
                lambda: claude_hooks.uninstall(settings),
                lambda: claude_hooks.status(settings, BIN)):
        with pytest.raises(claude_hooks.ShapeError) as exc:
            act()
        assert what in str(exc.value)
    assert settings == before


def test_settings_that_are_not_an_object_are_refused():
    for bad in ([], "x", None, 3):
        with pytest.raises(claude_hooks.ShapeError):
            claude_hooks.install(bad, BIN)


def test_odd_members_of_the_event_list_are_carried_through_untouched():
    odd = ["a string", 7, None, {"hooks": "not a list"}, {"matcher": "x"},
           {"hooks": [None, "str", {"type": "command"}, {"type": "command", "command": 5}]}]
    settings = {"hooks": {"SessionEnd": copy.deepcopy(odd)}}
    new, changed = claude_hooks.install(settings, BIN)
    assert changed and new["hooks"]["SessionEnd"] == odd + [_ours()]
    back, removed = claude_hooks.uninstall(new)
    assert removed == 1 and back == settings


# --- uninstall ----------------------------------------------------------------

@pytest.mark.parametrize("settings", [
    {},
    BUSY,
    {"hooks": {"SessionEnd": [_theirs()]}},
    {"hooks": {"PreToolUse": [_theirs()]}},
    {"permissions": {"allow": []}},
], ids=["empty", "busy", "their-session-end", "another-event", "no-hooks"])
def test_install_then_uninstall_gives_back_the_same_settings(settings):
    installed, changed = claude_hooks.install(settings, BIN)
    assert changed
    back, removed = claude_hooks.uninstall(installed)
    assert removed == 1
    assert back == settings
    assert json.dumps(back) == json.dumps(settings)          # and in the same order


@pytest.mark.parametrize("settings, after", [
    # The containers crr would have created were already there, empty. An
    # empty list or object means the same to Claude Code as an absent one,
    # and crr cannot know it did not create them.
    ({"hooks": {}}, {}),
    ({"hooks": {"SessionEnd": []}}, {}),
    ({"hooks": {"SessionEnd": [], "Stop": []}}, {"hooks": {"Stop": []}}),
])
def test_the_round_trip_drops_only_containers_it_emptied(settings, after):
    installed, _ = claude_hooks.install(settings, BIN)
    back, removed = claude_hooks.uninstall(installed)
    assert removed == 1 and back == after


def test_owned_commands_lists_crrs_and_needs_no_crr_path():
    old = "/old/crr hook session-end --installed-by=crr-hooks/0"
    settings = {"hooks": {"SessionEnd": [
        _theirs("x"), {"hooks": [{"type": "command", "command": old}]}, _ours()]}}
    assert claude_hooks.owned_commands(settings) == (old, claude_hooks.hook_command(BIN))
    assert claude_hooks.owned_commands({}) == ()
    with pytest.raises(claude_hooks.ShapeError):
        claude_hooks.owned_commands({"hooks": []})


def test_uninstall_with_nothing_of_crrs_changes_nothing():
    for settings in ({}, BUSY, {"hooks": {}}, {"hooks": {"SessionEnd": []}}):
        back, removed = claude_hooks.uninstall(settings)
        assert removed == 0 and back == settings


def test_uninstall_removes_every_copy_and_only_crrs():
    mine = _ours()["hooks"][0]
    old = {"type": "command", "command": "/old/crr hook session-end --installed-by=crr-hooks/0"}
    theirs = {"type": "command", "command": "x"}
    settings = {"hooks": {"SessionEnd": [
        {"matcher": "clear", "hooks": [theirs, mine]},
        {"hooks": [old]},
        {"matcher": "keep-me", "hooks": []},       # was already empty: not crr's to remove
        _theirs("y"),
    ]}}
    before = copy.deepcopy(settings)
    back, removed = claude_hooks.uninstall(settings)
    assert removed == 2
    assert settings == before
    assert back == {"hooks": {"SessionEnd": [
        {"matcher": "clear", "hooks": [theirs]},
        {"matcher": "keep-me", "hooks": []},
        _theirs("y"),
    ]}}


# --- status -------------------------------------------------------------------

def test_status_of_settings_without_the_hook():
    for settings in ({}, BUSY):
        status = claude_hooks.status(settings, BIN)
        assert (status.installed, status.current, status.commands) == (False, False, ())


def test_status_of_a_current_install():
    new, _ = claude_hooks.install(BUSY, BIN)
    status = claude_hooks.status(new, BIN)
    assert status.installed and status.current and not status.disabled
    assert status.commands == (claude_hooks.hook_command(BIN),)


@pytest.mark.parametrize("groups", [
    [_ours("/moved/crr")],
    [_ours(), _ours()],
    [dict(_ours(), matcher="clear")],
    [{"hooks": [dict(_ours()["hooks"][0], timeout=30)]}],
    [{"hooks": [dict(_ours()["hooks"][0], **{"async": True})]}],
], ids=["moved", "duplicate", "narrowed-by-a-matcher", "timeout-added", "async-added"])
def test_status_says_installed_but_not_current(groups):
    status = claude_hooks.status({"hooks": {"SessionEnd": groups}}, BIN)
    assert status.installed and not status.current
    # And install puts it right.
    new, changed = claude_hooks.install({"hooks": {"SessionEnd": groups}}, BIN)
    assert changed and claude_hooks.status(new, BIN).current


def test_status_reports_hooks_switched_off_in_the_same_file():
    new, _ = claude_hooks.install({"disableAllHooks": True}, BIN)
    assert claude_hooks.status(new, BIN).disabled
    assert not claude_hooks.status(dict(new, disableAllHooks=False), BIN).disabled
    assert not claude_hooks.status(dict(new, disableAllHooks="true"), BIN).disabled


# --- the program an entry runs ------------------------------------------------

@pytest.mark.parametrize("path", [BIN, "/opt/my crr/$(whoami)/crr's"])
def test_the_program_of_crrs_own_command_can_be_read_back(path):
    assert claude_hooks.command_bin(claude_hooks.hook_command(path)) == path


@pytest.mark.parametrize("command", [
    "", "   ", "'unterminated", "crr hook session-end", "bin/crr x", 5, None,
])
def test_a_command_with_no_absolute_program_has_none(command):
    assert claude_hooks.command_bin(command) is None
