"""Contract validators for the Terminal and Chat views' payloads."""

import pytest

from crr.core import contracts

_SID = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"


# --------------------------------------------------------------------------
# /api/pane
# --------------------------------------------------------------------------

def _pane(**over):
    base = {"contract": contracts.PANE_CONTRACT_VERSION, "pid": 4242, "session_id": _SID,
            "tmux_session": f"crr-{_SID}", "state": "ok", "detail": "", "text": "> hi",
            "truncated": False, "cols": 80, "rows": 24, "input": "allowed",
            "input_detail": "", "input_max_chars": 10000, "keys": ["Enter", "Ctrl-C"]}
    base.update(over)
    return base


def _not_ok(state, **over):
    return _pane(state=state, detail="why", text="", cols=None, rows=None, **over)


def test_pane_payload_roundtrips():
    assert contracts.PANE_CONTRACT_VERSION == 1
    contracts.validate_pane_payload(_pane())
    contracts.validate_pane_payload(_pane(cols=None, rows=None, truncated=True))
    contracts.validate_pane_payload(_pane(session_id=None))
    for state in ("not-in-tmux", "gone", "unknown"):
        contracts.validate_pane_payload(_not_ok(state, tmux_session=None))
    contracts.validate_pane_payload(_pane(input="login-required", input_detail="needs it"))
    contracts.validate_pane_payload(_pane(input="disabled", input_detail="off"))


@pytest.mark.parametrize("over", [
    {"contract": 99},
    {"pid": "4242"}, {"pid": 0}, {"pid": True}, {"pid": -1},
    {"session_id": 5}, {"tmux_session": 5},
    {"state": "dead"}, {"state": None},
    {"detail": None},
    {"text": None}, {"text": b"> hi"},
    {"truncated": "no"}, {"truncated": 0},
    {"cols": "80"}, {"cols": 0}, {"rows": True},
    {"input": "yes"}, {"input": True},
    {"input": "allowed", "input_detail": "but why"},        # allowed has nothing to explain
    {"input": "login-required", "input_detail": ""},        # a refusal always says why
    {"input": "disabled", "input_detail": ""},
    {"input_max_chars": 0}, {"input_max_chars": "10000"},
    {"keys": "Enter"}, {"keys": [1]},
])
def test_pane_payload_rejects_a_wrong_shape(over):
    with pytest.raises(contracts.ContractError):
        contracts.validate_pane_payload(_pane(**over))


@pytest.mark.parametrize("state", ["not-in-tmux", "gone", "unknown"])
def test_pane_payload_carries_text_only_for_a_confirmed_live_pane(state):
    # "could not tell" must never arrive with something that looks like the
    # pane's content, and every non-ok state has to say why.
    with pytest.raises(contracts.ContractError):
        contracts.validate_pane_payload(_pane(state=state, detail="why"))       # has text
    with pytest.raises(contracts.ContractError):
        contracts.validate_pane_payload(_pane(state=state, detail="why", text="",
                                              truncated=True))
    with pytest.raises(contracts.ContractError):
        contracts.validate_pane_payload(_pane(state=state, detail="", text=""))  # no reason


def test_pane_payload_rejects_a_missing_or_extra_key():
    short = _pane()
    del short["truncated"]
    with pytest.raises(contracts.ContractError):
        contracts.validate_pane_payload(short)
    with pytest.raises(contracts.ContractError):
        contracts.validate_pane_payload({**_pane(), "target": "main"})
