"""A prompt's own numbered choices, and answering one safely (core/pane).

``pane.find_choices`` reads the captured pane text and finds the numbered
options of a prompt at the bottom of it; ``pane.send_choice`` types one
option's digit, and only into the very prompt the person was shown.

EVERY SCREEN BELOW IS MADE UP for these tests. None was captured from a real
Claude Code, and the layout of its prompts is not documented: what is pinned
here is crr's rule for a block of numbered lines, not Claude Code's output.
"""

import pytest

from crr.core import contracts, pane
from crr.core.ports import PaneSnapshot
from test_pane import _NAME, _NOW, _PID, _SID, FakeTmux, Log, _read, _refused, _store

# A made-up permission prompt, in a made-up box.
BOXED = """\
made-up earlier output
╭──────────────────────────────────────────────────╮
│ Made-up tool                                     │
│                                                  │
│   made-up-command --fixture                      │
│                                                  │
│ Do you want to proceed? (made-up screen)         │
│ ❯ 1. Yes                                         │
│   2. Yes, and don't ask again for made-up        │
│      commands in /fixture/made-up-project        │
│   3. No, and tell Claude what to do differently  │
╰──────────────────────────────────────────────────╯
 Esc to cancel (made-up hint)
"""

# The same kind of prompt with no box, cursor on the second option.
PLAIN = """\
made-up earlier output

 Do you trust the files in this folder? (made-up screen)

   1. Yes, proceed
 > 2. No, exit

 Enter to confirm (made-up hint)
"""


def _options(text):
    return pane.find_choices(text).options


# --- finding the block ------------------------------------------------------------

def test_a_boxed_prompt_gives_its_options_with_their_own_text():
    found = pane.find_choices(BOXED)
    assert found.options == [
        {"send": "1", "label": "Yes"},
        {"send": "2", "label": "Yes, and don't ask again for made-up commands in "
                               "/fixture/made-up-project"},
        {"send": "3", "label": "No, and tell Claude what to do differently"},
    ]
    assert contracts.valid_choices_digest(found.digest)


def test_a_plain_prompt_with_the_cursor_on_another_option():
    assert _options(PLAIN) == [{"send": "1", "label": "Yes, proceed"},
                               {"send": "2", "label": "No, exit"}]


def test_a_screen_with_no_numbered_block_has_no_choices():
    for text in ("", "$ claude\n> hi\n", "made-up output\n\n> \n", "\n\n\n"):
        found = pane.find_choices(text)
        assert found.options == [] and found.digest == ""


@pytest.mark.parametrize("cursor", ["❯", ">", "›", "▶", "→"])
def test_the_cursor_marks_crr_knows(cursor):
    text = f"made-up question\n {cursor} 1. Yes\n   2. No\n"
    assert [o["send"] for o in _options(text)] == ["1", "2"]


def test_nine_options_are_the_most_and_two_the_fewest():
    nine = "made-up\n❯ 1. one\n" + "".join(f"  {n}. option {n}\n" for n in range(2, 10))
    assert [o["send"] for o in _options(nine)] == list("123456789")
    assert _options("made-up\n❯ 1. only one\n") == []
    ten = nine + "  10. ten\n"
    assert _options(ten) == []          # a tenth line makes the block something else


# --- anything ambiguous is no choices ---------------------------------------------

def test_a_numbered_list_in_prose_is_not_a_prompt():
    # No cursor mark on any line: this is a list somebody wrote.
    prose = "made-up answer:\n1. First do this\n2. Then do that\n3. Then stop\n"
    assert _options(prose) == []


def test_a_list_far_above_the_bottom_is_not_the_prompt_on_screen():
    text = "made-up\n❯ 1. Yes\n  2. No\n" + "made-up later output\n" * 6
    assert _options(text) == []
    # ...but a hint line or two under the block is what a prompt looks like.
    assert _options("made-up\n❯ 1. Yes\n  2. No\n\n hint one\n hint two\n") != []


@pytest.mark.parametrize("text", [
    "made-up\n❯ 1. Yes\n❯ 2. No\n",                 # two cursors
    "made-up\n❯ 1. Yes\n  3. No\n",                 # a number is missing
    "made-up\n❯ 2. Yes\n  3. No\n",                 # does not start at 1
    "made-up\n❯ 1. Yes\n  1. No\n",                 # a number twice
    "made-up\n  2. No\n❯ 1. Yes\n",                 # out of order
    "made-up\n❯ 1. Yes\n\n  2. No\n",               # a gap inside the block
    "made-up\n❯ 1. Yes\nnot indented\n  2. No\n",   # something else inside it
    "made-up\n❯ 0. Zero\n  1. One\n",               # no option 0
    "made-up\n❯ 1) Yes\n  2) No\n",                 # not the `N.` form
    "made-up\n❯ 1.Yes\n  2.No\n",                   # no space after the dot
])
def test_a_block_that_is_not_exactly_one_numbered_menu_gives_nothing(text):
    found = pane.find_choices(text)
    assert found.options == [] and found.digest == ""


def test_two_menus_on_screen_only_the_bottom_one_counts():
    text = ("made-up older prompt\n❯ 1. Old yes\n  2. Old no\n\n"
            "made-up newer prompt\n  1. New yes\n❯ 2. New no\n")
    assert _options(text) == [{"send": "1", "label": "New yes"},
                              {"send": "2", "label": "New no"}]


def test_what_the_person_typed_in_an_input_box_is_not_a_menu():
    text = "made-up output\n╭──────────╮\n│ > 1. buy milk │\n╰──────────╯\n"
    assert _options(text) == []


# --- labels --------------------------------------------------------------------------

def test_a_long_label_is_capped_and_still_one_line():
    text = "made-up\n❯ 1. " + "long-" * 80 + "\n  2. No\n"
    first = _options(text)[0]["label"]
    assert len(first) == pane.CHOICE_LABEL_MAX_CHARS == contracts.PANE_CHOICE_LABEL_MAX
    assert "\n" not in first and first.startswith("long-long-")


def test_a_wrapped_label_is_joined_with_one_space():
    text = "made-up\n❯ 1. Yes, and do not ask\n     again today\n  2. No\n"
    assert _options(text)[0]["label"] == "Yes, and do not ask again today"


# --- the digest ------------------------------------------------------------------------

def test_the_digest_is_the_same_for_the_same_screen():
    assert pane.find_choices(BOXED).digest == pane.find_choices(BOXED).digest
    # Trailing spaces and blank lines under it are screen padding.
    padded = "\n".join(line + "   " for line in BOXED.split("\n")) + "\n\n\n"
    assert pane.find_choices(padded).digest == pane.find_choices(BOXED).digest


def test_the_digest_changes_when_the_question_changes_and_the_options_do_not():
    # The case the digest exists for: two permission prompts whose options
    # read the same, for two different commands.
    other = BOXED.replace("made-up-command --fixture", "another-made-up-command")
    assert pane.find_choices(other).options == pane.find_choices(BOXED).options
    assert pane.find_choices(other).digest != pane.find_choices(BOXED).digest


def test_the_digest_changes_with_an_option_the_cursor_or_what_is_underneath():
    base = pane.find_choices(PLAIN).digest
    assert pane.find_choices(PLAIN.replace("No, exit", "No, leave")).digest != base
    moved = PLAIN.replace("   1. Yes", " > 1. Yes").replace(" > 2. No", "   2. No")
    assert pane.find_choices(moved).options == pane.find_choices(PLAIN).options
    assert pane.find_choices(moved).digest != base
    assert pane.find_choices(PLAIN.replace("Enter to confirm", "Enter to go")).digest != base


def test_the_digest_covers_a_bounded_stretch_above_the_block():
    assert pane.CHOICE_CONTEXT_LINES >= 20
    far = "made-up line far above\n" + "filler\n" * (pane.CHOICE_CONTEXT_LINES + 5) + PLAIN
    changed = far.replace("made-up line far above", "another far line")
    assert pane.find_choices(far).digest == pane.find_choices(changed).digest
    near = "filler\n" * 5 + "made-up line just above\n" + PLAIN
    assert (pane.find_choices(near).digest
            != pane.find_choices(near.replace("just above", "JUST above")).digest)


# --- /api/pane carries them ----------------------------------------------------------------

def _tmux(text, **kw):
    return FakeTmux(snapshot=PaneSnapshot(text, 80, 24), **kw)


def test_read_offers_the_choices_of_the_prompt_on_screen(tmp_path):
    payload = _read(_store(tmp_path), _tmux(BOXED))
    found = pane.find_choices(payload["text"])
    assert payload["choices"] == found.options and len(payload["choices"]) == 3
    assert payload["choices_digest"] == found.digest != ""
    contracts.validate_pane_payload(payload)
    assert payload["contract"] == 2


def test_read_with_no_prompt_has_an_empty_list_and_an_empty_digest(tmp_path):
    payload = _read(_store(tmp_path), FakeTmux())
    assert payload["choices"] == [] and payload["choices_digest"] == ""


def test_read_offers_nothing_in_any_state_but_ok(tmp_path):
    for tmux in (_tmux(BOXED, live=None), _tmux(BOXED, live=())):
        payload = _read(_store(tmp_path), tmux)
        assert payload["state"] != "ok"
        assert payload["choices"] == [] and payload["choices_digest"] == ""


def test_the_choices_are_those_of_the_text_the_payload_shows(tmp_path):
    # A cap that cuts the prompt's top off changes what the person can read,
    # so the digest is of the capped text, not of the whole capture.
    text = "filler line\n" * 40 + PLAIN
    whole = _read(_store(tmp_path), _tmux(text))
    cut = _read(_store(tmp_path), _tmux(text), max_chars=len(PLAIN) + 30)
    assert cut["truncated"] and cut["choices"] == whole["choices"]
    assert cut["choices_digest"] == pane.find_choices(cut["text"]).digest
    assert cut["choices_digest"] != whole["choices_digest"]


# --- answering one -----------------------------------------------------------------------------

_SHOWN = object()       # "the digest of what the pane shows right now"


def _choose(store, tmux, send="1", digest=_SHOWN, log=None, **kw):
    if digest is _SHOWN:
        digest = pane.find_choices(_read(store, FakeTmux(snapshot=tmux._snapshot))["text"]).digest
    kw.setdefault("expect_sid", None)
    kw.setdefault("input_enabled", True)
    kw.setdefault("login_enabled", True)
    kw.setdefault("scrollback_lines", 200)
    kw.setdefault("max_chars", 20000)
    return pane.send_choice(store, tmux, _PID, send=send, digest=digest,
                            log=log if log is not None else Log(), now=_NOW, **kw)


def test_a_choice_types_its_digit_and_nothing_else(tmp_path):
    store, tmux, log = _store(tmp_path), _tmux(BOXED), Log()
    res = _choose(store, tmux, send="2", log=log)
    assert res.ok and "2" in res.message
    assert tmux.touched_a_pane() == [
        ("read_pane", _NAME, 200),
        ("type_text", _NAME, "2", False),        # one digit, not bracketed, no Enter
    ]
    assert not any(call[0] == "press_key" for call in tmux.calls)
    assert log == [f"session-input {_NOW} pid={_PID} sid={_SID[:8]} choice=2"]


def test_a_changed_screen_is_refused_and_nothing_is_typed(tmp_path):
    store, log = _store(tmp_path), Log()
    shown = pane.find_choices(_read(store, _tmux(BOXED))["text"]).digest
    now_showing = _tmux(BOXED.replace("made-up-command --fixture", "another-made-up-command"))
    res = _choose(store, now_showing, send="1", digest=shown, log=log)
    assert not res.ok and "the prompt changed; look again" in res.message
    assert [c[0] for c in now_showing.touched_a_pane()] == ["read_pane"]
    assert log == []


def test_a_prompt_that_has_gone_is_refused(tmp_path):
    store = _store(tmp_path)
    shown = pane.find_choices(BOXED).digest
    gone = FakeTmux()                                  # an ordinary screen, no menu
    res = _choose(store, gone, digest=shown)
    assert not res.ok and "the prompt changed; look again" in res.message
    assert [c[0] for c in gone.touched_a_pane()] == ["read_pane"]


def test_an_option_the_prompt_does_not_have_is_refused(tmp_path):
    store, tmux = _store(tmp_path), _tmux(PLAIN)      # two options
    res = _choose(store, tmux, send="3")
    assert not res.ok and "look again" in res.message
    assert [c[0] for c in tmux.touched_a_pane()] == ["read_pane"]


@pytest.mark.parametrize("send", ["0", "10", "", "a", "1\n", " 1", "Enter", 1, None, ["1"], "１"])
def test_only_a_single_digit_from_1_to_9_can_be_sent(tmp_path, send):
    store, tmux, log = _store(tmp_path), _tmux(BOXED), Log()
    res = _choose(store, tmux, send=send, digest=pane.find_choices(BOXED).digest, log=log)
    _refused(res, tmux, log)


@pytest.mark.parametrize("digest", ["", "xyz", "0" * 15, "0" * 17, "G" * 16, None, 7])
def test_a_digest_that_is_not_one_is_refused_before_tmux_is_asked(tmp_path, digest):
    store, tmux, log = _store(tmp_path), _tmux(BOXED), Log()
    _refused(_choose(store, tmux, digest=digest, log=log), tmux, log)


@pytest.mark.parametrize("flags, why", [
    ({"login_enabled": False}, "dashboard login"),
    ({"input_enabled": False}, "session_input"),
])
def test_the_typing_policy_comes_first_as_it_does_for_text(tmp_path, flags, why):
    store, tmux, log = _store(tmp_path), _tmux(BOXED), Log()
    res = _choose(store, tmux, digest=pane.find_choices(BOXED).digest, log=log, **flags)
    assert why in res.message
    assert tmux.calls == [] and log == []              # tmux was not even asked


def test_a_choice_checks_the_session_the_client_expects(tmp_path):
    store, tmux, log = _store(tmp_path), _tmux(BOXED), Log()
    other = "11111111-2222-4333-8444-555555555555"
    res = _choose(store, tmux, expect_sid=other, log=log)
    assert not res.ok and "different conversation" in res.message
    assert tmux.touched_a_pane() == [] and log == []
    assert _choose(store, tmux, expect_sid=_SID.upper()).ok
    fresh = _tmux(BOXED)
    _refused(_choose(store, fresh, digest=pane.find_choices(BOXED).digest,
                     expect_sid="not-a-sid", log=log), fresh, log)


@pytest.mark.parametrize("tmux_kw", [{"live": None}, {"live": ()}])
def test_a_choice_is_refused_unless_tmux_confirms_the_session_live(tmp_path, tmux_kw):
    store, log = _store(tmp_path), Log()
    tmux = _tmux(BOXED, **tmux_kw)
    res = _choose(store, tmux, digest=pane.find_choices(BOXED).digest, log=log)
    _refused(res, tmux, log)


def test_a_choice_for_a_session_not_in_crrs_tmux_is_refused(tmp_path):
    store, log = _store(tmp_path, tmux_session="main"), Log()
    tmux = _tmux(BOXED, live=("main",))
    _refused(_choose(store, tmux, digest=pane.find_choices(BOXED).digest, log=log), tmux, log)


def test_a_pane_that_cannot_be_read_again_is_refused(tmp_path):
    store, log = _store(tmp_path), Log()
    tmux = FakeTmux(snapshot=None)
    res = _choose(store, tmux, digest=pane.find_choices(BOXED).digest, log=log)
    assert not res.ok and "could not be read" in res.message
    assert [c[0] for c in tmux.touched_a_pane()] == ["read_pane"] and log == []


def test_a_digit_tmux_did_not_accept_is_reported_and_logged(tmp_path):
    store, log = _store(tmp_path), Log()
    res = _choose(store, _tmux(BOXED, type_ok=False), log=log)
    assert not res.ok and "may not have reached" in res.message
    assert log[-1].endswith("FAILED at choice")
