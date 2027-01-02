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
            "input_detail": "", "input_max_chars": 10000, "keys": ["Enter", "Ctrl-C"],
            "choices": [], "choices_digest": ""}
    base.update(over)
    return base


def _not_ok(state, **over):
    return _pane(state=state, detail="why", text="", cols=None, rows=None, **over)


def test_pane_payload_roundtrips():
    # v2 adds `choices` and `choices_digest` (tests/test_pane_choices.py).
    assert contracts.PANE_CONTRACT_VERSION == 2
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


# --------------------------------------------------------------------------
# /api/chat
# --------------------------------------------------------------------------

def _chat(**over):
    payload = {
        "contract": contracts.CHAT_CONTRACT_VERSION, "pid": 4242,
        "session_id": "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d", "state": "ok", "detail": "",
        "messages": [
            {"role": "user", "text": "hi", "timestamp": "2027-01-01T10:00:00Z", "tool": "",
             "truncated": False},
            {"role": "tool", "text": "Run tests", "timestamp": "", "tool": "Bash",
             "truncated": False},
        ],
        "cursor": "120.0123456789abcdef", "earlier": "0.fedcba9876543210",
        "more": False, "reset": False, "pane": "ok", "pane_detail": "",
        "input": "allowed", "input_detail": "", "input_max_chars": 10000,
    }
    payload.update(over)
    return payload


def _msg(**over):
    m = {"role": "assistant", "text": "x", "timestamp": "", "tool": "", "truncated": False}
    m.update(over)
    return m


def test_chat_contract_version_is_one():
    assert contracts.CHAT_CONTRACT_VERSION == 1


def test_valid_chat_payloads_pass():
    contracts.validate_chat_payload(_chat())
    contracts.validate_chat_payload(_chat(messages=[], cursor=None, earlier=None))
    contracts.validate_chat_payload(_chat(
        state="no-transcript", detail="no transcript yet", messages=[], cursor=None,
        earlier=None, reset=True))
    contracts.validate_chat_payload(_chat(
        state="unknown", detail="could not read", messages=[], earlier=None))
    contracts.validate_chat_payload(_chat(
        state="gone", detail="not tracked", session_id=None, messages=[], cursor=None,
        earlier=None, pane="gone", pane_detail="not tracked"))
    contracts.validate_chat_payload(_chat(
        pane="not-in-tmux", pane_detail="not held in tmux", input="login-required",
        input_detail="needs the login"))


@pytest.mark.parametrize("over", [
    {"contract": 2}, {"pid": 0}, {"pid": True}, {"pid": "4242"}, {"session_id": 5},
    {"state": "fine"}, {"state": None}, {"detail": None}, {"messages": None},
    {"messages": ({"role": "user"},)}, {"messages": ["hi"]},
    {"messages": [_msg(role="system")]}, {"messages": [_msg(text=None)]},
    {"messages": [_msg(timestamp=None)]}, {"messages": [_msg(truncated="no")]},
    {"messages": [_msg(extra=1)]}, {"messages": [{"role": "user", "text": "x"}]},
    {"messages": [_msg(role="tool", tool="")]},           # a marker names its tool
    {"messages": [_msg(role="user", tool="Bash")]},       # ...and nothing else does
    {"cursor": 120}, {"cursor": "120"}, {"cursor": "abc.0123456789abcdef"},
    {"cursor": "120.0123456789ABCDEF"}, {"earlier": ""}, {"earlier": "1.2"},
    {"more": "yes"}, {"reset": None},
    {"state": "unknown", "detail": "x", "messages": [_msg()], "earlier": None},
    {"state": "no-transcript", "detail": "x", "messages": [], "earlier": "0.fedcba9876543210"},
    {"state": "unknown", "detail": "", "messages": [], "earlier": None},
    {"state": "unknown", "detail": "x", "messages": [], "earlier": None, "more": True},
    {"state": "unknown", "detail": "x", "messages": [], "earlier": None, "reset": True},
    {"pane": "fine"}, {"pane": "gone", "pane_detail": ""}, {"pane_detail": "but ok"},
    {"input": "maybe"}, {"input": "disabled", "input_detail": ""},
    {"input_detail": "allowed but explained"}, {"input_max_chars": 0},
    {"input_max_chars": True},
])
def test_invalid_chat_payloads_are_rejected(over):
    with pytest.raises(contracts.ContractError):
        contracts.validate_chat_payload(_chat(**over))


@pytest.mark.parametrize("missing", contracts.CHAT_PAYLOAD_KEYS)
def test_chat_payload_needs_every_key(missing):
    payload = _chat()
    del payload[missing]
    with pytest.raises(contracts.ContractError):
        contracts.validate_chat_payload(payload)


def test_chat_payload_rejects_extra_keys_and_non_mappings():
    with pytest.raises(contracts.ContractError):
        contracts.validate_chat_payload(_chat(tmux_session="crr-x"))
    for bad in (None, [], "x", 5):
        with pytest.raises(contracts.ContractError):
            contracts.validate_chat_payload(bad)


# --------------------------------------------------------------------------
# /api/pane `choices` (v2)
# --------------------------------------------------------------------------

_DIGEST = "0123456789abcdef"


def _choices(n=2):
    return [{"send": str(i), "label": f"made-up option {i}"} for i in range(1, n + 1)]


def test_pane_payload_with_choices_validates():
    for n in range(2, 10):
        contracts.validate_pane_payload(_pane(choices=_choices(n), choices_digest=_DIGEST))
    # Offered whatever the typing policy says: the page decides on buttons.
    contracts.validate_pane_payload(_pane(choices=_choices(), choices_digest=_DIGEST,
                                          input="disabled", input_detail="off"))


@pytest.mark.parametrize("over", [
    {"choices": None}, {"choices": "1"}, {"choices": {}},
    {"choices": _choices(1), "choices_digest": _DIGEST},           # one option is no menu
    {"choices": _choices(9) + [{"send": "10", "label": "ten"}], "choices_digest": _DIGEST},
    {"choices": [{"send": "1", "label": "a"}, {"send": "3", "label": "c"}],
     "choices_digest": _DIGEST},                                    # not its own number
    {"choices": [{"send": "2", "label": "b"}, {"send": "1", "label": "a"}],
     "choices_digest": _DIGEST},
    {"choices": [{"send": 1, "label": "a"}, {"send": 2, "label": "b"}],
     "choices_digest": _DIGEST},
    {"choices": [{"send": "1", "label": ""}, {"send": "2", "label": "b"}],
     "choices_digest": _DIGEST},
    {"choices": [{"send": "1", "label": "x" * 121}, {"send": "2", "label": "b"}],
     "choices_digest": _DIGEST},
    {"choices": [{"send": "1", "label": "a", "key": "Enter"}, {"send": "2", "label": "b"}],
     "choices_digest": _DIGEST},
    {"choices": [{"send": "1"}, {"send": "2", "label": "b"}], "choices_digest": _DIGEST},
    {"choices": _choices(), "choices_digest": ""},                  # choices need a digest
    {"choices": _choices(), "choices_digest": "XYZ"},
    {"choices": _choices(), "choices_digest": None},
    {"choices": [], "choices_digest": _DIGEST},                     # and a digest needs choices
    {"choices_digest": None},
])
def test_pane_payload_rejects_malformed_choices(over):
    with pytest.raises(contracts.ContractError):
        contracts.validate_pane_payload(_pane(**over))


@pytest.mark.parametrize("state", ["not-in-tmux", "gone", "unknown"])
def test_pane_payload_offers_choices_only_for_a_confirmed_live_pane(state):
    with pytest.raises(contracts.ContractError):
        contracts.validate_pane_payload(
            _not_ok(state, choices=_choices(), choices_digest=_DIGEST))


@pytest.mark.parametrize("value, ok", [
    (_DIGEST, True), ("0" * 16, True),
    ("0" * 15, False), ("0" * 17, False), ("ABCDEF0123456789", False), ("", False),
    (None, False), (0, False), (_DIGEST + "\n", False),
])
def test_valid_choices_digest(value, ok):
    assert contracts.valid_choices_digest(value) is ok


# --------------------------------------------------------------------------
# /api/changes
# --------------------------------------------------------------------------

def _file(**over):
    base = {"path": "a.txt", "orig_path": None, "staged": None, "unstaged": "modified"}
    base.update(over)
    return base


def _changes(**over):
    base = {"contract": contracts.CHANGES_CONTRACT_VERSION, "pid": 4242, "state": "ok",
            "detail": "", "folder": "/made-up/proj/sub", "root": "/made-up/proj",
            "branch": "fixture-branch", "head": "a" * 40, "files": [_file()],
            "files_truncated": False, "unstaged_diff": "+two\n", "unstaged_truncated": False,
            "staged_diff": "", "staged_truncated": False}
    base.update(over)
    return base


def _no_changes(state, **over):
    base = dict(state=state, detail="why", root=None, branch=None, head=None, files=[],
                unstaged_diff="")
    base.update(over)
    return _changes(**base)


def test_changes_payload_roundtrips():
    assert contracts.CHANGES_CONTRACT_VERSION == 1
    contracts.validate_changes_payload(_changes())
    # Detached HEAD, a repository with no commit yet, nothing changed.
    contracts.validate_changes_payload(_changes(branch=None))
    contracts.validate_changes_payload(_changes(head=None))
    contracts.validate_changes_payload(_changes(files=[], unstaged_diff=""))
    contracts.validate_changes_payload(_changes(
        files=[_file(path="b.txt", orig_path="a.txt", staged="renamed", unstaged=None),
               _file(path="new.txt", unstaged="untracked"),
               _file(staged="added", unstaged="deleted")],
        files_truncated=True, unstaged_truncated=True, staged_diff="+x\n",
        staged_truncated=True))
    for status in contracts.CHANGES_FILE_STATUSES:
        contracts.validate_changes_payload(_changes(files=[_file(unstaged=status)]))
    for state in ("not-a-repo", "no-git", "unknown"):
        contracts.validate_changes_payload(_no_changes(state))
    # A pid crr does not track has no folder to name.
    contracts.validate_changes_payload(_no_changes("gone", folder=None))


def test_changes_states_are_the_documented_five():
    assert contracts.CHANGES_STATES == ("ok", "not-a-repo", "no-git", "gone", "unknown")


@pytest.mark.parametrize("over", [
    {"contract": 99},
    {"pid": "4242"}, {"pid": 0}, {"pid": True},
    {"state": "dirty"}, {"state": None},
    {"detail": None}, {"detail": "but it is ok"},
    {"folder": None}, {"root": None}, {"folder": 5}, {"branch": 5}, {"head": 5},
    {"files": None}, {"files": [None]}, {"files": [{"path": "a.txt"}]},
    {"files": [_file(path="")]}, {"files": [_file(path=5)]},
    {"files": [_file(orig_path=5)]},
    {"files": [_file(unstaged="changed")]},
    {"files": [_file(unstaged=None)]},                      # an entry that names no change
    {"files": [_file(staged="untracked")]},                 # untracked is never staged
    {"files": [dict(_file(), content="bytes")]},            # no field for a file's content
    {"files_truncated": "no"}, {"unstaged_truncated": 0}, {"staged_truncated": None},
    {"unstaged_diff": None}, {"staged_diff": b"+x"},
])
def test_changes_payload_rejects_a_wrong_shape(over):
    with pytest.raises(contracts.ContractError):
        contracts.validate_changes_payload(_changes(**over))


def test_changes_payload_rejects_a_missing_or_extra_key():
    payload = _changes()
    del payload["files_truncated"]
    with pytest.raises(contracts.ContractError):
        contracts.validate_changes_payload(payload)
    with pytest.raises(contracts.ContractError):
        contracts.validate_changes_payload(_changes(untracked_content="x"))


@pytest.mark.parametrize("state", ["not-a-repo", "no-git", "gone", "unknown"])
@pytest.mark.parametrize("over", [
    {"detail": ""},                                         # every other state says why
    {"files": [_file()]}, {"unstaged_diff": "+x\n"}, {"staged_diff": "+x\n"},
    {"files_truncated": True}, {"unstaged_truncated": True}, {"staged_truncated": True},
    {"root": "/made-up/proj"}, {"branch": "fixture-branch"}, {"head": "a" * 40},
])
def test_changes_payload_carries_changes_only_when_git_answered(state, over):
    with pytest.raises(contracts.ContractError):
        contracts.validate_changes_payload(_no_changes(state, **over))


# --------------------------------------------------------------------------
# /api/upload
# --------------------------------------------------------------------------

def _uploaded(**over):
    base = {"contract": contracts.UPLOAD_RESULT_CONTRACT_VERSION, "ok": True,
            "message": "saved 5 bytes as /made-up/proj/.crr-uploads/photo.jpg",
            "path": "/made-up/proj/.crr-uploads/photo.jpg", "name": "photo.jpg", "bytes": 5}
    base.update(over)
    return base


def test_upload_result_roundtrips():
    assert contracts.UPLOAD_RESULT_CONTRACT_VERSION == 1
    contracts.validate_upload_result(_uploaded())
    contracts.validate_upload_result(_uploaded(ok=False, message="no", path=None, name=None,
                                               bytes=None))


@pytest.mark.parametrize("over", [
    {"contract": 99},
    {"ok": "yes"}, {"ok": 1},
    {"message": None},
    {"path": None}, {"name": None}, {"bytes": None},        # a success names its file
    {"path": "made-up/proj/.crr-uploads/photo.jpg"},        # not absolute
    {"name": "other.jpg"},                                  # not the file the path names
    {"name": ".crr-uploads/photo.jpg"}, {"name": ""},
    {"bytes": 0}, {"bytes": "5"}, {"bytes": True}, {"bytes": -1},
    # A refusal names no file.
    {"ok": False}, {"ok": False, "path": None, "name": None},
    {"ok": False, "path": None, "bytes": None}, {"ok": False, "name": None, "bytes": None},
])
def test_upload_result_rejects_a_wrong_shape(over):
    with pytest.raises(contracts.ContractError):
        contracts.validate_upload_result(_uploaded(**over))


def test_upload_result_rejects_a_missing_or_extra_key():
    payload = _uploaded()
    del payload["bytes"]
    with pytest.raises(contracts.ContractError):
        contracts.validate_upload_result(payload)
    with pytest.raises(contracts.ContractError):
        contracts.validate_upload_result(_uploaded(content="bytes"))
