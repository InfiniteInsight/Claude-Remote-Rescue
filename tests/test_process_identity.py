"""Does a pid still name the claude that wrote a state file? (#160, #103)

`~/.claude/sessions/<pid>.json` outlives its process: a crash leaves the file
behind, and the pid can be handed to something else. "Is that conversation
running right now?" is answered from those files, so the answer needs a
pid-reuse guard, and a third value for "could not tell".
"""

import pytest

from crr.core import process_identity as pi


def test_a_pid_that_is_gone_is_confirmed_dead():
    assert pi.still_the_writer(
        in_process_table=False, recorded_start="84", live_start=None,
        looks_like_claude=False) is False


def test_an_unreadable_process_table_is_unknown_never_dead():
    # The caller revives on False. "Could not look" must not read as "gone".
    assert pi.still_the_writer(
        in_process_table=None, recorded_start="84", live_start="84",
        looks_like_claude=True) is None


def test_the_recorded_start_matching_the_live_one_is_the_same_process():
    # Whatever it is called on the command line: a claude run as `node cli.js`
    # fails the command check and is still the process that wrote the file.
    assert pi.still_the_writer(
        in_process_table=True, recorded_start="84", live_start="84",
        looks_like_claude=False) is True


def test_a_different_start_is_a_recycled_pid_even_when_it_looks_like_claude():
    # A `claude mcp serve` that inherited the pid writes no state file of its
    # own, so the stale one would otherwise speak for it.
    assert pi.still_the_writer(
        in_process_table=True, recorded_start="84", live_start="90211",
        looks_like_claude=True) is False


@pytest.mark.parametrize("recorded, live", [(None, "84"), ("84", None), (None, None)])
def test_without_both_start_times_the_command_check_decides(recorded, live):
    # An older Claude Code records no start; macOS has no /proc to read one from.
    assert pi.still_the_writer(
        in_process_table=True, recorded_start=recorded, live_start=live,
        looks_like_claude=True) is True


@pytest.mark.parametrize("recorded, live", [(None, "84"), ("84", None), (None, None)])
def test_an_unidentifiable_live_pid_is_unknown(recorded, live):
    # Alive, not provably claude, nothing to compare: neither "running" nor
    # "recycled" has been earned.
    assert pi.still_the_writer(
        in_process_table=True, recorded_start=recorded, live_start=live,
        looks_like_claude=False) is None


def test_start_times_compare_as_written_not_as_numbers():
    # Claude Code's value is opaque to crr. Equality is the only claim made.
    assert pi.still_the_writer(
        in_process_table=True, recorded_start=" 84 ", live_start="84",
        looks_like_claude=False) is True
    assert pi.still_the_writer(
        in_process_table=True, recorded_start="", live_start="84",
        looks_like_claude=True) is True  # empty is "not recorded", not a mismatch
