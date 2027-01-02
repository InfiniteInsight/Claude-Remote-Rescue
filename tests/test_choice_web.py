"""`POST /api/pane-input` with a `choice`, at the ``web.handle_request``
level: what the handler lets through to the choice provider, and that every
gate the route already had still stands in front of it.
"""

import json

import pytest

from crr.core import contracts, pane, web
from crr.core.ports import PaneSnapshot
from test_pane import FakeTmux
from test_pane_choices import BOXED
from test_session_web import _COOKIE, _JSON, _SID, Recorder, _handle, _logged_in

_DIGEST = "0123456789abcdef"


class Choices:
    """A pane_choice_provider that records what reached it."""

    def __init__(self, result=(True, "chose option 2")):
        self.calls = []
        self._result = result

    def __call__(self, pid, send, digest, sid):
        self.calls.append((pid, send, digest, sid))
        return self._result


def _post(payload, *, choices=None, typed=None, logged_in=True, headers=None, **kw):
    h = dict(_JSON if headers is None else headers)
    if logged_in:
        h.update(_COOKIE)
        kw = _logged_in(**kw)
    return _handle("POST", "/api/pane-input", body=json.dumps(payload).encode(), headers=h,
                   pane_input_provider=typed if typed is not None else Recorder(),
                   pane_choice_provider=choices, **kw)


def _choice(send="2", digest=_DIGEST):
    return {"send": send, "digest": digest}


def test_a_choice_reaches_the_choice_provider_and_not_the_typing_one():
    choices, typed = Choices(), Recorder()
    resp = _post({"pid": 4242, "choice": _choice()}, choices=choices, typed=typed)
    assert resp.status == 200
    out = json.loads(resp.body)
    contracts.validate_action_result(out)
    assert out["ok"] is True and out["message"] == "chose option 2"
    assert choices.calls == [(4242, "2", _DIGEST, None)]
    assert typed.calls == []


def test_the_expected_sid_travels_with_a_choice():
    choices = Choices()
    assert _post({"pid": 1, "choice": _choice(), "sid": _SID}, choices=choices).status == 200
    assert choices.calls == [(1, "2", _DIGEST, _SID)]


def test_a_refused_choice_is_409_with_the_providers_reason():
    choices = Choices(result=(False, "not sent: the prompt changed; look again"))
    resp = _post({"pid": 1, "choice": _choice()}, choices=choices)
    assert resp.status == 409
    out = json.loads(resp.body)
    contracts.validate_action_result(out)
    assert out["ok"] is False and "the prompt changed; look again" in out["message"]


@pytest.mark.parametrize("extra", [{"text": "y"}, {"key": "Enter"}, {"text": "y", "key": "Enter"}])
def test_a_choice_cannot_be_combined_with_text_or_a_key(extra):
    choices, typed = Choices(), Recorder()
    resp = _post({"pid": 1, "choice": _choice(), **extra}, choices=choices, typed=typed)
    assert resp.status == 400
    assert choices.calls == [] and typed.calls == []


@pytest.mark.parametrize("choice", [
    None, "2", 2, [], {}, {"send": "2"}, {"digest": _DIGEST},
    {"send": "2", "digest": _DIGEST, "key": "Enter"},
    _choice(send=2), _choice(send="0"), _choice(send="10"), _choice(send=""),
    _choice(send="Enter"), _choice(send="2\n"), _choice(send=None),
    _choice(digest=""), _choice(digest="xyz"), _choice(digest=None),
    _choice(digest=_DIGEST.upper()), _choice(digest=_DIGEST + "0"),
])
def test_a_malformed_choice_is_400_before_any_provider_runs(choice):
    choices, typed = Choices(), Recorder()
    resp = _post({"pid": 1, "choice": choice}, choices=choices, typed=typed)
    assert resp.status == 400
    assert choices.calls == [] and typed.calls == []


@pytest.mark.parametrize("pid", [0, -1, "1", True, None, 1.5])
def test_a_choice_needs_a_real_pid(pid):
    choices = Choices()
    assert _post({"pid": pid, "choice": _choice()}, choices=choices).status == 400
    assert choices.calls == []


def test_a_choice_with_a_bad_sid_is_400():
    choices = Choices()
    assert _post({"pid": 1, "choice": _choice(), "sid": "nope"}, choices=choices).status == 400
    assert choices.calls == []


def test_an_unknown_key_beside_a_choice_is_400():
    choices = Choices()
    resp = _post({"pid": 1, "choice": _choice(), "target": "crr-x"}, choices=choices)
    assert resp.status == 400 and choices.calls == []


# --- the gates the route already had ----------------------------------------------

def test_a_choice_is_refused_when_the_login_is_not_enabled():
    choices = Choices()
    resp = _post({"pid": 1, "choice": _choice()}, choices=choices, logged_in=False)
    assert resp.status == 403
    assert "login" in json.loads(resp.body)["message"].lower()
    assert choices.calls == []


def test_a_choice_is_refused_in_the_pending_setup_state():
    choices = Choices()
    resp = _post({"pid": 1, "choice": _choice()}, choices=choices, logged_in=False,
                 setup_mode=True)
    assert resp.status == 401 and choices.calls == []


@pytest.mark.parametrize("cookie", [None, "crr_session=forged"])
def test_a_choice_without_a_valid_cookie_never_reaches_the_provider(cookie):
    choices = Choices()
    headers = dict(_JSON)
    if cookie is not None:
        headers["Cookie"] = cookie
    resp = _handle("POST", "/api/pane-input",
                   body=json.dumps({"pid": 1, "choice": _choice()}).encode(), headers=headers,
                   **_logged_in(pane_input_provider=Recorder(), pane_choice_provider=choices))
    assert resp.status == 401 and choices.calls == []


def test_a_choice_needs_the_json_content_type():
    choices = Choices()
    resp = _post({"pid": 1, "choice": _choice()}, choices=choices,
                 headers={"Content-Type": "text/plain"})
    assert resp.status == 415 and choices.calls == []


def test_a_choice_from_a_host_that_is_not_allowed_is_403():
    choices = Choices()
    resp = _handle("POST", "/api/pane-input", host="evil.example.invalid",
                   body=json.dumps({"pid": 1, "choice": _choice()}).encode(),
                   headers={**_JSON, **_COOKIE},
                   **_logged_in(pane_input_provider=Recorder(), pane_choice_provider=choices))
    assert resp.status == 403 and choices.calls == []


def test_with_the_session_view_off_a_choice_is_503():
    # `session_view = false` wires no providers at all.
    resp = _handle("POST", "/api/pane-input",
                   body=json.dumps({"pid": 1, "choice": _choice()}).encode(),
                   headers={**_JSON, **_COOKIE}, **_logged_in())
    assert resp.status == 503


def test_typing_wired_without_choices_answers_a_choice_with_503():
    typed = Recorder()
    resp = _post({"pid": 1, "choice": _choice()}, choices=None, typed=typed)
    assert resp.status == 503 and typed.calls == []


def test_text_and_keys_still_go_where_they_did():
    choices, typed = Choices(), Recorder()
    assert _post({"pid": 1, "text": "hi", "key": "Enter"}, choices=choices,
                 typed=typed).status == 200
    assert typed.calls == [(1, "hi", "Enter", None)] and choices.calls == []


# --- handler + the real core function ------------------------------------------------

def _core(tmp_path, tmux, log, **flags):
    from crr.core.journal import JournalStore, new_entry

    now = "2027-01-01T00:00:00+00:00"
    store = JournalStore(tmp_path)
    store.write(new_entry(
        pid=4242, cwd="/fixture/p", host="tmux", shell="zsh", boot_id="b", now=now,
        tmux_session="crr-" + _SID,
        claude={"session_id": _SID, "sid_source": "injected", "started": now,
                "skip_permissions": False}))
    flags.setdefault("input_enabled", True)
    flags.setdefault("login_enabled", True)

    def provider(pid, send, digest, sid):
        res = pane.send_choice(store, tmux, pid, send=send, digest=digest, expect_sid=sid,
                               scrollback_lines=200, max_chars=20000, log=log.append,
                               now=now, **flags)
        return res.ok, res.message
    return provider


def test_end_to_end_the_digit_is_typed_only_into_the_prompt_that_was_shown(tmp_path):
    shown = pane.find_choices(BOXED).digest
    tmux, log = FakeTmux(live=("crr-" + _SID,), snapshot=PaneSnapshot(BOXED, 80, 24)), []
    resp = _post({"pid": 4242, "choice": _choice("3", shown), "sid": _SID},
                 choices=_core(tmp_path, tmux, log))
    assert resp.status == 200
    assert [c for c in tmux.calls if c[0] == "type_text"] == [
        ("type_text", "crr-" + _SID, "3", False)]

    moved_on = FakeTmux(live=("crr-" + _SID,),
                        snapshot=PaneSnapshot(BOXED.replace("--fixture", "--other"), 80, 24))
    resp = _post({"pid": 4242, "choice": _choice("3", shown)},
                 choices=_core(tmp_path, moved_on, log))
    assert resp.status == 409
    assert "the prompt changed; look again" in json.loads(resp.body)["message"]
    assert not [c for c in moved_on.calls if c[0] in ("type_text", "press_key")]


def test_end_to_end_the_provider_checks_the_login_again_itself(tmp_path):
    # Wiring a different provider cannot skip the handler's gate, and the
    # provider does not rely on the handler's either.
    shown = pane.find_choices(BOXED).digest
    tmux, log = FakeTmux(live=("crr-" + _SID,), snapshot=PaneSnapshot(BOXED, 80, 24)), []
    resp = _post({"pid": 4242, "choice": _choice("1", shown)},
                 choices=_core(tmp_path, tmux, log, login_enabled=False))
    assert resp.status == 409 and tmux.calls == [] and log == []
