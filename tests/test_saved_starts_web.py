"""Routes for saved starts, at the pure ``web.handle_request`` level:
``GET /api/saved-starts`` and ``POST /api/saved-starts``.

The providers are fakes that record what reached them; the tests are about
what the handler lets through, in what shape, and what it refuses before a
provider ever runs. The login rules come first: a prompt and a schedule are
unattended instructions to an agent, and a request the dashboard login did
not accept must not be able to store or arm one.
"""

import json

import pytest

from crr.core import contracts, saved_starts, web

ALLOWED = {"localhost", "127.0.0.1"}
_JSON = {"Content-Type": "application/json"}
_COOKIE = {"Cookie": "crr_session=good"}
_ID = "11111111-2222-4333-8444-555555555555"
_FOLDER = "/home/fixture/projects/made-up"
_WHEN = "2027-01-03T05:30:00+00:00"


def _handle(method="GET", path="/api/saved-starts", *, body=b"", headers=None, **kw):
    h = {"Host": "localhost"}
    if headers:
        h.update(headers)
    kw.setdefault("sessions_provider", lambda: {"contract": 1, "sessions": []})
    return web.handle_request(method, path, h, body, allowed_hosts=ALLOWED,
                              allowed_suffixes=(".ts.net",), **kw)


def _logged_in(**kw):
    """A dashboard whose login is ENABLED, and a browser holding its cookie."""
    return dict(auth_enabled=True, auth_check=lambda cookie: cookie == "good", **kw)


class Actions:
    """A recording action provider: answers ok unless told otherwise."""

    def __init__(self, answer=(True, "done", False, False)):
        self.calls = []
        self.answer = answer

    def __call__(self, op, fields, authenticated):
        self.calls.append((op, dict(fields), authenticated))
        return self.answer


def _post(body, *, actions=None, cookie=False, **kw):
    actions = actions if actions is not None else Actions()
    headers = {**_JSON, **(_COOKIE if cookie else {})}
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    resp = _handle("POST", body=raw, headers=headers,
                   saved_start_action_provider=actions, **kw)
    return resp, actions


def _result(resp):
    out = json.loads(resp.body)
    contracts.validate_action_result(out)
    return out


# --------------------------------------------------------------------------
# The login rules
# --------------------------------------------------------------------------

def test_saving_a_prompt_without_a_login_is_refused_before_the_provider_runs():
    # The login is off or was dismissed: nobody is "authenticated".
    resp, actions = _post({"op": "save", "name": "Made-up", "cwd": _FOLDER,
                           "prompt": "fixture prompt marker-4410"})
    assert resp.status == 403
    out = _result(resp)
    assert out["ok"] is False and out["message"] == saved_starts.LOGIN_SAVE
    assert "marker-4410" not in resp.body.decode()
    assert actions.calls == []


def test_saving_a_prompt_with_a_login_reaches_the_provider_as_authenticated():
    resp, actions = _post({"op": "save", "name": "Made-up", "cwd": _FOLDER,
                           "prompt": "fixture prompt"}, cookie=True, **_logged_in())
    assert resp.status == 200 and _result(resp)["ok"] is True
    assert actions.calls == [("save", {"name": "Made-up", "cwd": _FOLDER,
                                       "prompt": "fixture prompt"}, True)]


@pytest.mark.parametrize("body", [
    {"op": "save", "name": "Made-up", "cwd": _FOLDER},
    {"op": "save", "name": "Made-up", "cwd": _FOLDER, "prompt": ""},
    {"op": "save", "name": "Made-up", "cwd": _FOLDER, "prompt": "  \n\t "},
])
def test_saving_with_no_prompt_needs_no_login(body):
    resp, actions = _post(body)
    assert resp.status == 200
    (op, fields, authenticated), = actions.calls
    # A blank prompt is no prompt, and the provider is told nobody is logged in.
    assert (op, fields["prompt"], authenticated) == ("save", "", False)


def test_scheduling_without_a_login_is_refused_before_the_provider_runs():
    resp, actions = _post({"op": "schedule", "id": _ID, "run_at": _WHEN})
    assert resp.status == 403
    assert _result(resp)["message"] == saved_starts.LOGIN_SCHEDULE
    assert actions.calls == []


def test_scheduling_with_a_login_reaches_the_provider():
    resp, actions = _post({"op": "schedule", "id": _ID, "run_at": _WHEN},
                          cookie=True, **_logged_in())
    assert resp.status == 200
    assert actions.calls == [("schedule", {"id": _ID, "run_at": _WHEN}, True)]


def test_a_wrong_cookie_is_not_a_login():
    # With the login ENABLED the gate answers first: nothing reaches a route.
    actions = Actions()
    resp = _handle("POST", body=json.dumps({"op": "run", "id": _ID}).encode(),
                   headers={**_JSON, "Cookie": "crr_session=forged"},
                   saved_start_action_provider=actions, **_logged_in())
    assert resp.status == 401 and actions.calls == []
    assert _handle(headers={"Cookie": "crr_session=forged"},
                   saved_starts_provider=lambda authenticated: {}, **_logged_in()).status == 401


def test_run_tells_the_provider_whether_the_request_is_logged_in():
    # Whether the entry HAS a prompt is in the store, so that check is the
    # provider's; what the route owes it is the truth about this request.
    _resp, actions = _post({"op": "run", "id": _ID})
    assert actions.calls == [("run", {"id": _ID}, False)]
    _resp, actions = _post({"op": "run", "id": _ID}, cookie=True, **_logged_in())
    assert actions.calls == [("run", {"id": _ID}, True)]


def test_a_providers_login_refusal_is_a_403_and_any_other_refusal_a_409():
    needs_login = Actions((False, saved_starts.LOGIN_RUN, False, True))
    resp, _ = _post({"op": "run", "id": _ID}, actions=needs_login)
    assert resp.status == 403 and _result(resp)["message"] == saved_starts.LOGIN_RUN
    refused = Actions((False, "saved start: made-up refusal", False, False))
    resp, _ = _post({"op": "run", "id": _ID}, actions=refused)
    assert resp.status == 409 and _result(resp)["ok"] is False


@pytest.mark.parametrize("body", [{"op": "delete", "id": _ID}, {"op": "unschedule", "id": _ID}])
def test_deleting_and_unscheduling_need_no_login(body):
    resp, actions = _post(body)
    assert resp.status == 200
    assert actions.calls == [(body["op"], {"id": _ID}, False)]


def test_the_listing_is_told_whether_the_request_is_logged_in():
    seen = []

    def provider(authenticated):
        seen.append(authenticated)
        return {"made-up": "payload"}

    resp = _handle(saved_starts_provider=provider)
    assert resp.status == 200 and json.loads(resp.body) == {"made-up": "payload"}
    assert resp.headers["Cache-Control"] == "no-store"
    resp = _handle(headers=_COOKIE, saved_starts_provider=provider, **_logged_in())
    assert resp.status == 200
    assert seen == [False, True]


# --------------------------------------------------------------------------
# new_session = false: no provider, no surface
# --------------------------------------------------------------------------

def test_the_listing_is_404_when_the_surface_is_off():
    assert _handle().status == 404


@pytest.mark.parametrize("body", [
    {"op": "save", "name": "Made-up", "cwd": _FOLDER},
    {"op": "run", "id": _ID},
    {"op": "delete", "id": _ID},
    {"op": "unschedule", "id": _ID},
])
def test_every_action_is_503_when_the_surface_is_off(body):
    resp = _handle("POST", body=json.dumps(body).encode(), headers=_JSON)
    assert resp.status == 503


def test_scheduling_is_503_when_the_surface_is_off_even_when_logged_in():
    resp = _handle("POST", body=json.dumps({"op": "schedule", "id": _ID,
                                            "run_at": _WHEN}).encode(),
                   headers={**_JSON, **_COOKIE}, **_logged_in())
    assert resp.status == 503


# --------------------------------------------------------------------------
# The body: a JSON object with an exact key set per op
# --------------------------------------------------------------------------

def test_post_needs_a_json_content_type():
    actions = Actions()
    resp = _handle("POST", body=json.dumps({"op": "delete", "id": _ID}).encode(),
                   headers={"Content-Type": "text/plain"},
                   saved_start_action_provider=actions)
    assert resp.status == 415 and actions.calls == []
    resp = _handle("POST", body=json.dumps({"op": "delete", "id": _ID}).encode(),
                   headers={"Content-Type": "application/json; charset=utf-8"},
                   saved_start_action_provider=actions)
    assert resp.status == 200


@pytest.mark.parametrize("body", [
    b"", b"{not json", b"[]", b'"save"', b"null",
    {},
    {"op": "nope", "id": _ID},
    {"op": "edit", "id": _ID, "name": "x"},
    {"id": _ID},
    # save
    {"op": "save"},
    {"op": "save", "name": "Made-up"},
    {"op": "save", "cwd": _FOLDER},
    {"op": "save", "name": "", "cwd": _FOLDER},
    {"op": "save", "name": "Made-up", "cwd": ""},
    {"op": "save", "name": 5, "cwd": _FOLDER},
    {"op": "save", "name": "Made-up", "cwd": ["/x"]},
    {"op": "save", "name": "Made-up", "cwd": _FOLDER, "prompt": 5},
    {"op": "save", "name": "Made-up", "cwd": _FOLDER, "prompt": None},
    {"op": "save", "name": "Made-up", "cwd": _FOLDER, "run_at": _WHEN},
    {"op": "save", "name": "Made-up", "cwd": _FOLDER, "id": _ID},
    {"op": "save", "name": "Made-up", "cwd": _FOLDER, "argv": ["claude", "-p"]},
    # delete / run / unschedule
    {"op": "delete"},
    {"op": "delete", "id": "not-a-uuid"},
    {"op": "delete", "id": 5},
    {"op": "delete", "id": _ID, "name": "Made-up"},
    {"op": "run", "id": _ID, "prompt": "another prompt"},
    {"op": "run", "id": _ID, "cwd": "/elsewhere"},
    {"op": "run", "name": "Made-up"},
    {"op": "unschedule", "id": _ID, "run_at": _WHEN},
    # schedule
    {"op": "schedule", "id": _ID},
    {"op": "schedule", "id": _ID, "run_at": ""},
    {"op": "schedule", "id": _ID, "run_at": 1798954200},
    {"op": "schedule", "id": "nope", "run_at": _WHEN},
    {"op": "schedule", "id": _ID, "run_at": _WHEN, "repeat": "daily"},
])
def test_post_refuses_a_body_that_is_not_exactly_one_op(body):
    resp, actions = _post(body, cookie=True, **_logged_in())
    assert resp.status == 400, resp.body
    assert actions.calls == []


def test_the_ops_are_an_allowlist():
    assert web.SAVED_START_OPS == ("save", "delete", "run", "schedule", "unschedule")


def test_other_methods_and_paths_are_untouched():
    assert _handle("PUT", saved_starts_provider=lambda a: {}).status == 405
    assert _handle(path="/api/saved-starts/x", saved_starts_provider=lambda a: {}).status == 404
