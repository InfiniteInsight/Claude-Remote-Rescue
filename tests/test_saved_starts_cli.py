"""Saved starts through the composition root: the provider closures
``_cmd_web`` builds, ``crr starts``, and the scheduled start in the watchdog
sweep (``crr revive``).

tmux is faked here; the filesystem is a real tmp_path (POSIX only, like the
New session tests in test_cli.py). The same scenarios against a REAL tmux
with a stand-in ``claude`` are at the end of the file.

The sweep tests come first. A scheduled start is an agent started with a
prompt and nobody watching, so what they pin is: at most once, whatever
happens after the attempt is written down; never late; never on a "can't
tell"; and held by everything that holds a revival.
"""

import json
import os
import platform
import shutil
import subprocess
import time

import pytest

from conftest import set_home  # tests/ is on sys.path (no __init__.py)
from crr import cli
from crr.adapters import state_dir
from crr.core import config as cfg
from crr.core import contracts, saved_starts
from crr.core.journal import JournalStore
from test_cli import (  # shared fakes
    FakeNewSessionTmux,
    _enable_login,
    _headless_tabs,
    _new_session_web,
)

pytestmark = pytest.mark.skipif(os.name == "nt", reason="absolute POSIX paths")

_DUE = "2027-01-02T10:00:00+00:00"
_ID = "11111111-2222-4333-8444-555555555555"
_PROMPT = "made-up prompt marker-6161"


class Crash(BaseException):
    """Stands in for the process dying: nothing catches a BaseException."""


class FakeTmux(FakeNewSessionTmux):
    """tmux for the sweep: every session it starts gets its own pane pid,
    and ``before_spawn`` runs at the moment a start would happen."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.before_spawn = None
        self.unknown = False

    def list_sessions(self):
        return None if self.unknown else set(self._live)

    def new_detached_session(self, name, cwd, argv):
        if self.before_spawn is not None:
            self.before_spawn()
        self._pane_pid += 1
        super().new_detached_session(name, cwd, argv)

    @property
    def starts(self):
        return self.new_session_calls


class Sweep:
    """One host: a state dir, a home, a fake tmux, a clock, and `crr revive`."""

    def __init__(self, monkeypatch, tmp_path, overrides=None):
        self.monkeypatch = monkeypatch
        self.home = tmp_path / "home"
        self.folder = self.home / "projects" / "made-up"
        self.folder.mkdir(parents=True)
        set_home(monkeypatch, str(self.home))
        monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
        self.sd = tmp_path / "state"
        self.sd.mkdir()
        monkeypatch.setattr(state_dir, "state_dir", lambda: self.sd)
        self.overrides = dict(overrides or {})
        monkeypatch.setattr(cli, "_load_config", lambda: cfg.Config(self.overrides))
        self.tmux = FakeTmux()
        monkeypatch.setattr(cli.tmux, "RealTmux", lambda *a, **k: self.tmux)
        self.sleeps = []
        monkeypatch.setattr(cli.time, "sleep", self.sleeps.append)
        monkeypatch.setattr(cli, "_resolve_service_bin", lambda _explicit: "/opt/crr/bin/crr")
        self.clock = "2027-01-01T12:00:00+00:00"
        monkeypatch.setattr(cli, "_now", lambda: self.clock)
        _headless_tabs(monkeypatch)
        # The sweep under test is the scheduled-start step; the two passes
        # before it have their own tests.
        monkeypatch.setattr(cli.reviver, "revive_crashed",
                            lambda *a, **k: cli.reviver.RevivalOutcome([], [], []))
        monkeypatch.setattr(cli, "_kick_dropped_bridges", lambda *a, **k: None)
        self.store = saved_starts.SavedStartStore(self.sd)

    def save(self, name="Made-up triage", prompt=_PROMPT, run_at=_DUE, cwd=None):
        res = cli._saved_start_action(
            cfg.Config(), self.sd, "save",
            {"name": name, "cwd": str(cwd or self.folder), "prompt": prompt},
            login=True, boot=None, tmux_spawner=None)
        assert res.ok, res.message
        if run_at is not None:
            res2 = cli._saved_start_action(
                cfg.Config(), self.sd, "schedule", {"id": res.id, "run_at": run_at},
                login=True, boot=None, tmux_spawner=None)
            assert res2.ok, res2.message
        return res.id

    def revive(self, at):
        self.clock = at
        return cli.main(["revive"])

    def entry(self, index=0):
        return self.store.read()[index]


@pytest.fixture
def sweep(monkeypatch, tmp_path):
    return Sweep(monkeypatch, tmp_path)


# --------------------------------------------------------------------------
# The sweep: at most once
# --------------------------------------------------------------------------

def test_a_start_that_is_due_is_started_once_with_its_prompt(sweep, capsys):
    sweep.save()
    assert sweep.revive("2027-01-02T09:59:45+00:00") == 0
    assert sweep.tmux.starts == []                      # not yet
    assert sweep.revive("2027-01-02T10:00:15+00:00") == 0
    (name, cwd, argv), = sweep.tmux.starts
    assert cwd == str(sweep.folder) and name.startswith("crr-")
    # The stored prompt is claude's last argument, one element, unchanged.
    assert argv[-1] == _PROMPT and "marker-6161" not in argv[2]
    run = sweep.entry()["last_run"]
    assert run["ok"] is True and run["scheduled"] is True and run["missed"] is False
    assert run["at"] == "2027-01-02T10:00:15+00:00"
    assert sweep.entry()["run_at"] is None
    out = capsys.readouterr()
    assert "Made-up triage" in out.out and "marker-6161" not in out.out + out.err
    # Every later pass: nothing more.
    for later in ("2027-01-02T10:00:45+00:00", "2027-01-02T10:30:00+00:00"):
        assert sweep.revive(later) == 0
    assert len(sweep.tmux.starts) == 1


def test_the_attempt_is_on_disk_before_anything_is_started(sweep):
    sweep.save()
    seen = []

    def at_spawn():
        seen.append(json.loads((sweep.sd / saved_starts.FILENAME).read_text())["starts"][0])

    sweep.tmux.before_spawn = at_spawn
    sweep.revive("2027-01-02T10:00:15+00:00")
    (on_disk,) = seen
    assert on_disk["run_at"] is None
    assert on_disk["last_run"]["ok"] is None
    assert on_disk["last_run"]["message"] == saved_starts.INTERRUPTED


def test_a_crash_between_the_write_ahead_and_the_start_never_starts_it_twice(sweep):
    sweep.save()

    def die():
        raise Crash("made-up: power cut")

    sweep.tmux.before_spawn = die
    with pytest.raises(Crash):
        sweep.revive("2027-01-02T10:00:15+00:00")
    assert sweep.tmux.starts == []
    # The machine comes back. Pass after pass, it is never started.
    sweep.tmux.before_spawn = None
    for later in ("2027-01-02T10:00:45+00:00", "2027-01-02T10:01:15+00:00",
                  "2027-01-02T10:59:00+00:00", "2027-01-03T10:00:15+00:00"):
        assert sweep.revive(later) == 0
    assert sweep.tmux.starts == []
    entry = sweep.entry()
    assert entry["run_at"] is None
    assert entry["last_run"]["ok"] is None          # neither "started" nor "failed"
    assert JournalStore(sweep.sd).scan().entries == []


def test_a_crash_right_after_the_start_never_starts_it_twice(sweep, monkeypatch):
    sweep.save()
    record_run = cli.saved_starts.record_run
    dying = [True]

    def die_after_start(*a, **k):
        if dying[0]:
            raise Crash("made-up: killed before the outcome was written")
        return record_run(*a, **k)

    monkeypatch.setattr(cli.saved_starts, "record_run", die_after_start)
    with pytest.raises(Crash):
        sweep.revive("2027-01-02T10:00:15+00:00")
    assert len(sweep.tmux.starts) == 1
    dying[0] = False
    for later in ("2027-01-02T10:00:45+00:00", "2027-01-02T10:30:00+00:00"):
        assert sweep.revive(later) == 0
    assert len(sweep.tmux.starts) == 1
    # Started, but crr cannot say so: the record stays "outcome unknown".
    assert sweep.entry()["last_run"]["ok"] is None


def test_a_refused_start_is_recorded_and_not_tried_again(sweep):
    sweep.save()
    shutil.rmtree(sweep.folder)                         # confirmed gone at run time
    sweep.revive("2027-01-02T10:00:15+00:00")
    assert sweep.tmux.starts == []
    run = sweep.entry()["last_run"]
    assert run["ok"] is False and run["missed"] is False and run["scheduled"] is True
    assert "not a directory" in run["message"]
    sweep.folder.mkdir()
    sweep.revive("2027-01-02T10:00:45+00:00")
    assert sweep.tmux.starts == []


def test_a_session_that_dies_at_once_is_recorded_as_a_failure(sweep):
    sweep.save()
    sweep.tmux._dies_at_once = True
    sweep.revive("2027-01-02T10:00:15+00:00")
    assert len(sweep.tmux.starts) == 1
    run = sweep.entry()["last_run"]
    assert run["ok"] is False and "exited as soon as it started" in run["message"]
    # The settle wait is the configured prior. (`sleeps` also holds the
    # short waits of the ps calls a revive pass makes.)
    assert sweep.sleeps.count(cfg.DEFAULTS["new_session_settle_seconds"]) == 1
    sweep.tmux._dies_at_once = False
    sweep.revive("2027-01-02T10:00:45+00:00")
    assert len(sweep.tmux.starts) == 1


def test_two_due_starts_both_run_in_one_pass(sweep):
    sweep.save()
    sweep.save(name="Made-up second", prompt="")
    sweep.revive("2027-01-02T10:00:15+00:00")
    assert len(sweep.tmux.starts) == 2
    assert [e["last_run"]["ok"] for e in sweep.store.read()] == [True, True]
    entries = JournalStore(sweep.sd).scan().entries
    # Journaled exactly like a New session start: the same origin, no prompt.
    assert [e["origin"] for e in entries] == ["new-session", "new-session"]
    assert "marker-6161" not in json.dumps(entries)


def test_a_pass_with_nothing_scheduled_asks_tmux_nothing_and_writes_nothing(sweep):
    sweep.save(run_at=None)
    before = (sweep.sd / saved_starts.FILENAME).read_bytes()
    asked = []
    sweep.tmux.list_sessions = lambda: asked.append(1) or set()
    assert sweep.revive("2027-01-02T10:00:15+00:00") == 0
    assert asked == [] and sweep.tmux.starts == []
    assert (sweep.sd / saved_starts.FILENAME).read_bytes() == before


# --------------------------------------------------------------------------
# The sweep: late
# --------------------------------------------------------------------------

def test_a_start_found_late_but_inside_the_grace_still_runs(sweep):
    sweep.save()
    sweep.revive("2027-01-02T10:59:30+00:00")           # the machine woke 59 minutes late
    assert len(sweep.tmux.starts) == 1 and sweep.entry()["last_run"]["ok"] is True


def test_a_start_found_later_than_the_grace_is_missed_and_never_run(sweep, capsys):
    sweep.save()
    sweep.revive("2027-01-02T11:00:30+00:00")           # 60 minutes 30 seconds late
    assert sweep.tmux.starts == []
    run = sweep.entry()["last_run"]
    assert run["ok"] is False and run["missed"] is True
    assert "saved_start_late_grace_minutes" in run["message"]
    assert "Made-up triage" in capsys.readouterr().err
    sweep.revive("2027-01-02T11:01:00+00:00")
    assert sweep.tmux.starts == []


def test_the_grace_is_read_from_config_on_each_pass(monkeypatch, tmp_path):
    sweep = Sweep(monkeypatch, tmp_path, overrides={"saved_start_late_grace_minutes": 5})
    sweep.save()
    sweep.revive("2027-01-02T10:05:30+00:00")
    assert sweep.tmux.starts == [] and sweep.entry()["last_run"]["missed"] is True


# --------------------------------------------------------------------------
# The sweep: "not now"
# --------------------------------------------------------------------------

def test_at_the_session_limit_it_waits_and_runs_when_a_place_frees(monkeypatch, tmp_path):
    sweep = Sweep(monkeypatch, tmp_path, overrides={"new_session_max_live": 1})
    assert cli.main(["new", str(sweep.folder)]) == 0    # the one allowed session
    sweep.save()
    sweep.revive("2027-01-02T10:00:15+00:00")
    assert len(sweep.tmux.starts) == 1                  # only `crr new`'s
    entry = sweep.entry()
    assert entry["run_at"] == _DUE and entry["last_run"] is None
    assert "new_session_max_live" in entry["waiting"]
    # That session ends; the next pass runs the start.
    sweep.tmux._live.clear()
    sweep.revive("2027-01-02T10:20:00+00:00")
    assert len(sweep.tmux.starts) == 2
    assert sweep.entry()["last_run"]["ok"] is True and sweep.entry()["waiting"] is None


def test_held_at_the_limit_past_the_grace_it_is_missed_and_says_why(monkeypatch, tmp_path):
    sweep = Sweep(monkeypatch, tmp_path, overrides={"new_session_max_live": 1})
    assert cli.main(["new", str(sweep.folder)]) == 0
    sweep.save()
    sweep.revive("2027-01-02T10:00:15+00:00")
    sweep.revive("2027-01-02T11:00:30+00:00")
    assert len(sweep.tmux.starts) == 1
    run = sweep.entry()["last_run"]
    assert run["missed"] is True and "new_session_max_live" in run["message"]


def test_new_session_false_holds_every_scheduled_start(monkeypatch, tmp_path):
    sweep = Sweep(monkeypatch, tmp_path)
    sweep.save()
    sweep.overrides["new_session"] = False
    sweep.revive("2027-01-02T10:00:15+00:00")
    assert sweep.tmux.starts == []
    assert "new_session = false" in sweep.entry()["waiting"]
    assert sweep.entry()["run_at"] == _DUE
    # Switched back on inside the grace: it runs.
    sweep.overrides["new_session"] = True
    sweep.revive("2027-01-02T10:10:00+00:00")
    assert len(sweep.tmux.starts) == 1


def test_new_session_false_past_the_grace_is_a_miss_not_a_start(monkeypatch, tmp_path):
    sweep = Sweep(monkeypatch, tmp_path, overrides={"new_session": False})
    sweep.save()
    sweep.revive("2027-01-02T10:00:15+00:00")
    sweep.revive("2027-01-02T11:00:30+00:00")
    assert sweep.tmux.starts == []
    assert "new_session = false" in sweep.entry()["last_run"]["message"]


def test_an_expired_claude_login_holds_it_like_it_holds_a_revival(sweep, monkeypatch, capsys):
    sweep.save()
    creds = sweep.sd / ".credentials.json"
    now = 1_800_000_000.0
    creds.write_text(json.dumps({"expiresAt": int((now - 3600) * 1000),
                                 "refreshTokenExpiresAt": int((now - 7200) * 1000)}))
    monkeypatch.setattr(cli, "_credentials_path", lambda _cfg: creds)
    monkeypatch.setattr(cli.time, "time", lambda: now)
    assert sweep.revive("2027-01-02T10:00:15+00:00") == 0
    assert sweep.tmux.starts == []
    assert "login" in sweep.entry()["waiting"] and "expired" in sweep.entry()["waiting"]
    assert "auth expired" in capsys.readouterr().err
    # Logged in again inside the grace.
    creds.write_text(json.dumps({"expiresAt": int((now + 86400) * 1000),
                                 "refreshTokenExpiresAt": int((now + 864000) * 1000)}))
    sweep.revive("2027-01-02T10:05:00+00:00")
    assert len(sweep.tmux.starts) == 1


def test_no_tmux_holds_it_and_the_pass_still_reports_the_failure(sweep, capsys):
    sweep.save()
    sweep.tmux.available_ = False
    assert sweep.revive("2027-01-02T10:00:15+00:00") == 2   # as before: revive needs tmux
    assert sweep.tmux.starts == []
    assert "tmux" in sweep.entry()["waiting"]
    assert "tmux is required" in capsys.readouterr().err
    # And with no tmux for the whole grace, it is a miss that says so.
    sweep.revive("2027-01-02T11:00:30+00:00")
    assert sweep.entry()["last_run"]["missed"] is True
    assert "tmux" in sweep.entry()["last_run"]["message"]


def test_an_unknown_tmux_state_holds_it(sweep):
    sweep.save()
    sweep.tmux.unknown = True
    sweep.revive("2027-01-02T10:00:15+00:00")
    assert sweep.tmux.starts == []
    assert sweep.entry()["run_at"] == _DUE and "tmux" in sweep.entry()["waiting"]
    sweep.tmux.unknown = False
    sweep.revive("2027-01-02T10:00:45+00:00")
    assert len(sweep.tmux.starts) == 1


def test_an_unsupported_platform_holds_it(sweep, monkeypatch):
    sweep.save()

    def no_boot():
        raise NotImplementedError("made-up: no boot identity on this platform")

    monkeypatch.setattr(cli.boot_identity, "detect", no_boot)
    assert sweep.revive("2027-01-02T10:00:15+00:00") == 2
    assert sweep.tmux.starts == []
    assert "no boot identity" in sweep.entry()["waiting"]


def test_an_unreadable_store_runs_nothing_and_says_so(sweep, capsys):
    (sweep.sd / saved_starts.FILENAME).write_text("{not json")
    assert sweep.revive("2027-01-02T10:00:15+00:00") == 0
    assert sweep.tmux.starts == []
    assert saved_starts.FILENAME in capsys.readouterr().err
    assert (sweep.sd / saved_starts.FILENAME).read_text() == "{not json"


def test_a_fault_in_the_scheduled_start_step_does_not_fail_the_watchdog(sweep, monkeypatch, capsys):
    sweep.save()

    def broken(*a, **k):
        raise RuntimeError("made-up fault")

    monkeypatch.setattr(cli.saved_starts, "claim_due", broken)
    assert sweep.revive("2027-01-02T10:00:15+00:00") == 0
    assert "scheduled starts" in capsys.readouterr().err and sweep.tmux.starts == []


def test_the_revival_pass_runs_before_the_scheduled_starts(sweep, monkeypatch):
    sweep.save()
    order = []
    monkeypatch.setattr(cli.reviver, "revive_crashed",
                        lambda *a, **k: order.append("revive")
                        or cli.reviver.RevivalOutcome([], [], []))
    sweep.tmux.before_spawn = lambda: order.append("scheduled start")
    sweep.revive("2027-01-02T10:00:15+00:00")
    assert order == ["revive", "scheduled start"]


# --------------------------------------------------------------------------
# The dashboard's providers (the real closures `_cmd_web` builds)
# --------------------------------------------------------------------------

def _web(monkeypatch, tmp_path, overrides=None):
    captured, _fake, home, sd, sleeps = _new_session_web(
        monkeypatch, tmp_path, fake_tmux=FakeTmux(), overrides=overrides)
    return captured, _fake, home, sd, sleeps


def _act(captured, op, fields, authenticated=False):
    return captured["saved_start_action_provider"](op, fields, authenticated)


def _request(captured, method, body=None, cookie=None):
    """A request through web.handle_request with the real closures and the
    real login store, as `make_web_handler` would make it."""
    from crr.core import web
    headers = {"Host": "localhost", "Content-Type": "application/json"}
    if cookie:
        headers["Cookie"] = cookie
    return web.handle_request(
        method, "/api/saved-starts", headers,
        json.dumps(body).encode() if body is not None else b"",
        sessions_provider=captured["provider"],
        saved_starts_provider=captured["saved_starts_provider"],
        saved_start_action_provider=captured["saved_start_action_provider"],
        auth_enabled=bool(captured["auth_enabled_fn"]()) and captured["auth_check"] is not None,
        auth_check=captured["auth_check"],
        setup_mode=bool(captured["setup_mode_fn"]()),
        allowed_hosts={"localhost"}, allowed_suffixes=(".ts.net",))


def _login(captured, passphrase="correct horse"):
    _enable_login(captured, passphrase)
    ok, _error, headers = captured["login_provider"](passphrase)
    assert ok
    return headers["Set-Cookie"].split(";", 1)[0]


def test_web_save_list_and_run_a_start_with_no_prompt_without_a_login(tmp_path, monkeypatch):
    captured, fake, home, sd, _sleeps = _web(monkeypatch, tmp_path)
    assert captured["dashboard_auth_provider"]({"op": "dismiss-bootstrap"})[0]
    proj = str(home / "projects" / "crr")
    resp = _request(captured, "POST", {"op": "save", "name": "Made-up plain", "cwd": proj})
    assert resp.status == 200, resp.body
    listed = json.loads(_request(captured, "GET").body)
    contracts.validate_saved_starts_payload(listed)
    (row,) = listed["starts"]
    assert (row["name"], row["cwd"], row["exists"], row["has_prompt"], row["prompt"]) == (
        "Made-up plain", proj, True, False, None)
    assert listed["prompt"] == "login-required"
    assert listed["limits"] == {"max": 20, "name_max_chars": 80, "prompt_max_bytes": 8000,
                                "late_grace_minutes": 60}
    resp = _request(captured, "POST", {"op": "run", "id": row["id"]})
    assert resp.status == 200, resp.body
    (name, cwd, argv), = fake.starts
    assert cwd == proj and argv[-2:] == ["--remote-control", "crr"]     # no prompt argument
    (entry,) = JournalStore(sd).scan().entries
    assert entry["origin"] == "new-session" and entry["tmux_session"] == name
    (row,) = json.loads(_request(captured, "GET").body)["starts"]
    assert row["last_run"]["ok"] is True and row["last_run"]["scheduled"] is False
    assert f"tmux attach -t {name}" in row["last_run"]["message"]


def test_web_a_prompt_and_a_schedule_need_the_login_end_to_end(tmp_path, monkeypatch):
    captured, fake, home, sd, _sleeps = _web(monkeypatch, tmp_path)
    assert captured["dashboard_auth_provider"]({"op": "dismiss-bootstrap"})[0]
    proj = str(home / "projects" / "crr")
    save = {"op": "save", "name": "Made-up triage", "cwd": proj, "prompt": _PROMPT}
    # Login dismissed: a prompt cannot be saved, a start cannot be scheduled.
    resp = _request(captured, "POST", save)
    assert resp.status == 403 and "marker-6161" not in resp.body.decode()
    assert not (sd / saved_starts.FILENAME).exists()
    plain = _request(captured, "POST", {"op": "save", "name": "Made-up plain", "cwd": proj})
    plain_id = json.loads(_request(captured, "GET").body)["starts"][0]["id"]
    assert plain.status == 200
    resp = _request(captured, "POST", {"op": "schedule", "id": plain_id,
                                       "run_at": "2099-01-01T00:00:00+00:00"})
    assert resp.status == 403
    assert saved_starts.SavedStartStore(sd).read()[0]["run_at"] is None

    # Login enabled, and this browser logged in: both work.
    cookie = _login(captured)
    assert _request(captured, "POST", save).status == 401           # no cookie: the gate
    assert _request(captured, "POST", save, cookie).status == 200
    listed = json.loads(_request(captured, "GET", cookie=cookie).body)
    contracts.validate_saved_starts_payload(listed)
    assert listed["prompt"] == "available"
    assert [r["prompt"] for r in listed["starts"]] == ["", _PROMPT]
    triage_id = listed["starts"][1]["id"]
    resp = _request(captured, "POST", {"op": "schedule", "id": triage_id,
                                       "run_at": "2099-01-01T00:00:00Z"}, cookie)
    assert resp.status == 200, resp.body
    assert saved_starts.SavedStartStore(sd).read()[1]["run_at"] == "2099-01-01T00:00:00+00:00"
    resp = _request(captured, "POST", {"op": "run", "id": triage_id}, cookie)
    assert resp.status == 200 and fake.starts[-1][2][-1] == _PROMPT

    # The login is switched off again: the text is hidden, the entry is not
    # runnable from here, and what was scheduled stays as its owner set it.
    ok, message = captured["dashboard_auth_provider"](
        {"op": "disable", "current": "correct horse"})
    assert ok, message
    listed = json.loads(_request(captured, "GET").body)
    contracts.validate_saved_starts_payload(listed)
    assert listed["prompt"] == "login-required"
    assert [(r["has_prompt"], r["prompt"]) for r in listed["starts"]] == [
        (False, None), (True, None)]
    assert "marker-6161" not in json.dumps(listed)
    starts_before = len(fake.starts)
    resp = _request(captured, "POST", {"op": "run", "id": triage_id})
    assert resp.status == 403 and json.loads(resp.body)["message"] == saved_starts.LOGIN_RUN
    assert len(fake.starts) == starts_before
    # A stale cookie from the disabled login is not a login either.
    resp = _request(captured, "POST", {"op": "run", "id": triage_id}, cookie)
    assert resp.status == 403 and len(fake.starts) == starts_before
    assert saved_starts.SavedStartStore(sd).read()[1]["run_at"] == "2099-01-01T00:00:00+00:00"


def test_web_the_providers_check_the_login_store_again(tmp_path, monkeypatch):
    # The routes pass `authenticated`; the closures do not take its word
    # while there is no passphrase, so no path into them can store a prompt,
    # arm a schedule or read a prompt back.
    captured, fake, home, sd, _sleeps = _web(monkeypatch, tmp_path)
    proj = str(home / "projects" / "crr")
    ok, message, _degraded, needs_login = _act(
        captured, "save", {"name": "Made-up", "cwd": proj, "prompt": _PROMPT}, True)
    assert not ok and needs_login and not (sd / saved_starts.FILENAME).exists()
    assert _act(captured, "save", {"name": "Made-up", "cwd": proj, "prompt": ""}, True)[0]
    start_id = saved_starts.SavedStartStore(sd).read()[0]["id"]
    ok, _message, _degraded, needs_login = _act(
        captured, "schedule", {"id": start_id, "run_at": "2099-01-01T00:00:00+00:00"}, True)
    assert not ok and needs_login
    assert captured["saved_starts_provider"](True)["prompt"] == "login-required"


def test_web_new_session_false_removes_saved_starts_too(tmp_path, monkeypatch):
    captured, _fake, _home, _sd, _sleeps = _web(
        monkeypatch, tmp_path, overrides={"new_session": False})
    assert captured["saved_starts_provider"] is None
    assert captured["saved_start_action_provider"] is None
    assert captured["dashboard_auth_provider"]({"op": "dismiss-bootstrap"})[0]
    assert _request(captured, "GET").status == 404
    assert _request(captured, "POST", {"op": "run", "id": _ID}).status == 503


@pytest.mark.parametrize("prompt", [
    'quotes "double" and \'single\'',
    "$(touch made-up-pwned) `id` ${HOME} ; rm -rf / && true | cat > /dev/null",
    "two\nlines\r\nand\ta tab",
    "  leading and trailing space  ",
    "ends with a backslash\\",
    "#{pane_pid} #(date) %s %%",
    "unicode: naïve 日本語 🙂",
])
def test_web_run_hands_claude_the_saved_prompt_as_one_unchanged_argument(
        tmp_path, monkeypatch, prompt):
    captured, fake, home, _sd, _sleeps = _web(monkeypatch, tmp_path)
    _enable_login(captured)
    proj = str(home / "projects" / "crr")
    assert _act(captured, "save", {"name": "Made-up", "cwd": proj, "prompt": prompt}, True)[0]
    (row,) = captured["saved_starts_provider"](True)["starts"]
    assert row["prompt"] == prompt
    ok, message, _degraded, _needs_login = _act(captured, "run", {"id": row["id"]}, True)
    assert ok, message
    (_name, _cwd, argv), = fake.starts
    assert argv[-1] == prompt and prompt not in argv[2]
    assert prompt not in message


@pytest.mark.parametrize("prompt", ["--dangerously-skip-permissions", "-p hi", "esc \x1b[2J",
                                    "x" * 8001])
def test_web_save_refuses_a_prompt_the_picker_refuses(tmp_path, monkeypatch, prompt):
    captured, _fake, home, sd, _sleeps = _web(monkeypatch, tmp_path)
    _enable_login(captured)
    ok, message, _degraded, needs_login = _act(
        captured, "save", {"name": "Made-up", "cwd": str(home / "projects"),
                           "prompt": prompt}, True)
    assert not ok and not needs_login and "prompt" in message
    assert not (sd / saved_starts.FILENAME).exists()


def test_web_run_applies_the_rules_again_at_run_time(tmp_path, monkeypatch):
    captured, fake, home, sd, _sleeps = _web(
        monkeypatch, tmp_path, overrides={"new_session_max_live": 1})
    doomed = home / "projects" / "doomed"
    doomed.mkdir()
    assert _act(captured, "save", {"name": "Made-up doomed", "cwd": str(doomed),
                                   "prompt": ""})[0]
    assert _act(captured, "save", {"name": "Made-up kept",
                                   "cwd": str(home / "projects" / "crr"), "prompt": ""})[0]
    doomed_id, kept_id = [e["id"] for e in saved_starts.SavedStartStore(sd).read()]
    doomed.rmdir()
    # The folder went away after it was saved: listed as gone, refused at run.
    rows = captured["saved_starts_provider"](False)["starts"]
    assert [r["exists"] for r in rows] == [False, True]
    ok, message, _degraded, _needs_login = _act(captured, "run", {"id": doomed_id})
    assert not ok and "not a directory" in message and fake.starts == []
    assert saved_starts.SavedStartStore(sd).read()[0]["last_run"]["ok"] is False
    # The session limit counts a saved start like any New session start.
    assert _act(captured, "run", {"id": kept_id})[0]
    ok, message, _degraded, _needs_login = _act(captured, "run", {"id": kept_id})
    assert not ok and "new_session_max_live" in message and len(fake.starts) == 1


def test_web_the_cap_the_name_limit_and_delete(tmp_path, monkeypatch):
    captured, _fake, home, sd, _sleeps = _web(
        monkeypatch, tmp_path,
        overrides={"saved_starts_max": 1, "saved_start_name_max_chars": 10})
    proj = str(home / "projects" / "crr")
    ok, message, *_ = _act(captured, "save", {"name": "Made-up too long", "cwd": proj,
                                              "prompt": ""})
    assert not ok and "10" in message
    assert _act(captured, "save", {"name": "Made-up", "cwd": proj, "prompt": ""})[0]
    ok, message, *_ = _act(captured, "save", {"name": "Made-up 2", "cwd": proj, "prompt": ""})
    assert not ok and "saved_starts_max" in message
    start_id = saved_starts.SavedStartStore(sd).read()[0]["id"]
    assert _act(captured, "delete", {"id": start_id})[0]
    assert captured["saved_starts_provider"](False)["starts"] == []
    assert not _act(captured, "delete", {"id": start_id})[0]


def test_the_http_adapter_forwards_both_saved_start_providers():
    # Real socket, real HTTP, made-up providers: `make_web_handler` hands
    # web.handle_request both of them, and the request's login fact with it
    # (no login configured here, so it is False).
    import threading
    import urllib.error
    import urllib.request
    from http.server import ThreadingHTTPServer

    seen = []
    payload = {"contract": 1, "starts": [], "made-up": True}

    def listing(authenticated):
        seen.append(("list", authenticated))
        return payload

    def act(op, fields, authenticated):
        seen.append((op, dict(fields), authenticated))
        return True, "made-up done", False, False

    handler = cli.make_web_handler(
        lambda: {}, {"localhost", "127.0.0.1"}, (".ts.net",),
        saved_starts_provider=listing, saved_start_action_provider=act)
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{port}/api/saved-starts"
    try:
        req = urllib.request.Request(url, headers={"Host": "localhost"})
        with urllib.request.urlopen(req, timeout=5) as r:
            assert r.status == 200 and json.loads(r.read()) == payload
        req = urllib.request.Request(
            url, data=json.dumps({"op": "delete", "id": _ID}).encode(), method="POST",
            headers={"Host": "localhost", "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as r:
            assert r.status == 200 and json.loads(r.read())["message"] == "made-up done"
        # Without the JSON content type the POST never reaches the provider.
        req = urllib.request.Request(
            url, data=json.dumps({"op": "delete", "id": _ID}).encode(), method="POST",
            headers={"Host": "localhost", "Content-Type": "text/plain"})
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(req, timeout=5)
        assert err.value.code == 415
    finally:
        server.shutdown()
        server.server_close()
    assert seen == [("list", False), ("delete", {"id": _ID}, False)]


# --------------------------------------------------------------------------
# `crr starts`
# --------------------------------------------------------------------------

@pytest.fixture
def host(monkeypatch, tmp_path):
    """`crr starts` on a host whose local time is UTC+3 (a made-up zone, as
    a POSIX TZ string, so no zone database is needed)."""
    sweep = Sweep(monkeypatch, tmp_path)
    monkeypatch.setenv("TZ", "FXT-3")
    time.tzset()
    yield sweep
    monkeypatch.undo()
    time.tzset()


def test_starts_save_list_delete(host, capsys):
    assert cli.main(["starts", "save", "Made-up triage", str(host.folder),
                     "--prompt", _PROMPT]) == 0
    assert "Made-up triage" in capsys.readouterr().out
    (entry,) = host.store.read()
    assert entry["cwd"] == str(host.folder) and entry["prompt"] == _PROMPT
    assert cli.main(["starts", "list"]) == 0
    out = capsys.readouterr().out
    assert "Made-up triage" in out and str(host.folder) in out and entry["id"][:8] in out
    # The list says a prompt exists and how big it is, not what it says.
    assert "marker-6161" not in out and f"{len(_PROMPT)} bytes" in out
    assert cli.main(["starts"]) == 0                       # bare `crr starts` lists
    assert "Made-up triage" in capsys.readouterr().out
    assert cli.main(["starts", "delete", "Made-up triage"]) == 0
    assert host.store.read() == []
    assert cli.main(["starts", "list"]) == 0
    assert "no saved starts" in capsys.readouterr().out


def test_starts_save_defaults_to_the_current_directory_and_takes_a_relative_one(
        host, monkeypatch, capsys):
    monkeypatch.chdir(host.folder)
    assert cli.main(["starts", "save", "Made-up here"]) == 0
    (host.folder / "sub").mkdir()
    assert cli.main(["starts", "save", "Made-up sub", "sub"]) == 0
    assert [e["cwd"] for e in host.store.read()] == [
        str(host.folder), str(host.folder / "sub")]


def test_starts_list_json_is_the_contracted_payload_with_prompts(host, capsys):
    host.save(run_at=None)
    assert cli.main(["starts", "list", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    contracts.validate_saved_starts_payload(payload)
    # The host's own command line is its owner: prompts are shown.
    assert payload["prompt"] == "available" and payload["starts"][0]["prompt"] == _PROMPT


def test_starts_schedule_takes_local_time_stores_utc_and_shows_both(host, capsys):
    start_id = host.save(run_at=None)
    assert cli.main(["starts", "schedule", "Made-up triage", "--at", "2027-01-03 05:30"]) == 0
    out = capsys.readouterr().out
    # 05:30 at UTC+3 is 02:30 UTC.
    assert host.entry()["run_at"] == "2027-01-03T02:30:00+00:00"
    assert "2027-01-03 05:30" in out and "2027-01-03T02:30:00+00:00" in out
    assert cli.main(["starts", "list"]) == 0
    out = capsys.readouterr().out
    assert "2027-01-03 05:30" in out and "2027-01-03T02:30:00+00:00" in out and "FXT" in out
    # An explicit offset is taken as given; an id prefix names the entry.
    assert cli.main(["starts", "schedule", start_id[:8], "--at",
                     "2027-01-04T05:30:00+00:00"]) == 0
    assert host.entry()["run_at"] == "2027-01-04T05:30:00+00:00"
    capsys.readouterr()
    assert cli.main(["starts", "unschedule", "Made-up triage"]) == 0
    assert host.entry()["run_at"] is None


@pytest.mark.parametrize("when", ["2027-01-03", "tomorrow", "05:30", "", "2026-12-31 05:30"])
def test_starts_schedule_refuses_a_time_it_cannot_place_in_the_future(host, capsys, when):
    host.save(run_at=None)
    assert cli.main(["starts", "schedule", "Made-up triage", "--at", when]) == 2
    assert capsys.readouterr().err.startswith("crr starts")
    assert host.entry()["run_at"] is None


def test_starts_schedule_is_refused_while_new_session_is_off(host, capsys):
    host.save(run_at=None)
    host.overrides["new_session"] = False
    assert cli.main(["starts", "schedule", "Made-up triage", "--at", "2027-01-03 05:30"]) == 2
    assert "new_session" in capsys.readouterr().err
    assert host.entry()["run_at"] is None


def test_starts_run_starts_it_now_and_records_the_outcome(host, capsys):
    host.save(run_at="2027-01-03T02:30:00+00:00")
    assert cli.main(["starts", "run", "Made-up triage"]) == 0
    out = capsys.readouterr().out
    assert "started a new session" in out and "marker-6161" not in out
    (_name, cwd, argv), = host.tmux.starts
    assert cwd == str(host.folder) and argv[-1] == _PROMPT
    entry = host.entry()
    assert entry["last_run"]["ok"] is True and entry["last_run"]["scheduled"] is False
    assert entry["run_at"] == "2027-01-03T02:30:00+00:00"     # a tap leaves the schedule


def test_starts_run_needs_tmux_and_a_known_start(host, capsys):
    host.save(run_at=None)
    assert cli.main(["starts", "run", "made-up nobody"]) == 2
    assert "no saved start" in capsys.readouterr().err
    host.tmux.available_ = False
    assert cli.main(["starts", "run", "Made-up triage"]) == 2
    assert "tmux" in capsys.readouterr().err and host.tmux.starts == []


def test_starts_list_shows_a_missing_folder_a_wait_and_a_miss(host, capsys):
    host.save()
    host.save(name="Made-up parent", prompt="", run_at=None, cwd=host.folder.parent)
    host.tmux.unknown = True
    host.revive("2027-01-02T10:00:15+00:00")
    capsys.readouterr()
    shutil.rmtree(host.folder)
    assert cli.main(["starts", "list"]) == 0
    out = capsys.readouterr().out
    assert "folder is missing" in out and "waiting" in out and "tmux" in out
    host.revive("2027-01-02T11:00:30+00:00")
    capsys.readouterr()
    assert cli.main(["starts", "list"]) == 0
    assert "missed" in capsys.readouterr().out


def test_doctor_gets_one_line_only_when_a_start_is_pending_or_missed(host):
    assert cli._saved_starts_doctor(cfg.Config(), host.sd) is None
    host.save()
    host.clock = "2027-01-02T09:00:00+00:00"
    ok, detail = cli._saved_starts_doctor(cfg.Config(), host.sd)
    assert ok is True and "Made-up triage" in detail
    # Past its time and past the grace with nothing having handled it: the
    # watchdog is not running.
    host.clock = "2027-01-02T12:00:00+00:00"
    ok, detail = cli._saved_starts_doctor(cfg.Config(), host.sd)
    assert ok is False and "watchdog" in detail
    host.revive("2027-01-02T12:00:00+00:00")
    ok, detail = cli._saved_starts_doctor(cfg.Config(), host.sd)
    assert ok is False and "missed" in detail


# --------------------------------------------------------------------------
# Real tmux, stand-in claude
# --------------------------------------------------------------------------

_needs_tmux = pytest.mark.skipif(
    platform.system() != "Linux" or shutil.which("tmux") is None,
    reason="needs Linux + tmux")


class RealHost:
    """A scratch host with a REAL tmux server of its own and a stand-in
    ``claude`` first on PATH. The stand-in writes its argv, NUL-separated,
    to a file and sleeps; asked for ``auth status`` it prints ``{}`` and
    exits 1. Nothing here can reach a real claude or another tmux server."""

    def __init__(self, monkeypatch, tmp_path, overrides=None):
        self.home = tmp_path / "home"
        self.folder = self.home / "projects" / "made-up"
        self.folder.mkdir(parents=True)
        self.sd = tmp_path / "state"
        self.sd.mkdir()
        self.argv_dir = tmp_path / "argv"
        self.argv_dir.mkdir()
        bindir = tmp_path / "bin"
        bindir.mkdir()
        stand_in = bindir / "claude"
        stand_in.write_text(
            "#!/usr/bin/env bash\n"
            "# A made-up stand-in for claude: records its arguments and waits.\n"
            'if [ "$1" = auth ]; then echo "{}"; exit 1; fi\n'
            f'out="{self.argv_dir}/$$"\n'
            'for a in "$@"; do printf "%s\\0" "$a"; done > "$out.tmp"\n'
            'mv "$out.tmp" "$out.argv"\n'
            "exec sleep 300\n", encoding="utf-8")
        stand_in.chmod(0o755)
        self.tmux_dir = tmp_path / "tmux"
        self.tmux_dir.mkdir()
        monkeypatch.setattr(state_dir, "state_dir", lambda: self.sd)
        monkeypatch.setenv("HOME", str(self.home))
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
        monkeypatch.setenv("TMUX_TMPDIR", str(self.tmux_dir))
        monkeypatch.delenv("TMUX", raising=False)
        monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
        monkeypatch.setenv("PATH", f"{bindir}:{os.environ.get('PATH', '/usr/bin:/bin')}")
        assert shutil.which("claude") == str(stand_in)
        self.overrides = {"new_session_settle_seconds": 0.3, **(overrides or {})}
        monkeypatch.setattr(cli, "_load_config", lambda: cfg.Config(self.overrides))
        monkeypatch.setattr(cli, "_resolve_service_bin", lambda _explicit: "/bin/true")
        self.clock = "2027-01-01T12:00:00+00:00"
        monkeypatch.setattr(cli, "_now", lambda: self.clock)
        _headless_tabs(monkeypatch)
        self.store = saved_starts.SavedStartStore(self.sd)

    def _tmux(self, *args):
        return subprocess.run(["tmux", *args], capture_output=True, text=True,
                              env={**os.environ, "TMUX_TMPDIR": str(self.tmux_dir)})

    def sessions(self):
        out = self._tmux("list-sessions", "-F", "#{session_name}")
        return sorted(out.stdout.split()) if out.returncode == 0 else []

    def argvs(self, count, timeout=10.0):
        """The argument lists of the stand-ins that have started."""
        deadline = time.monotonic() + timeout
        while True:
            files = sorted(self.argv_dir.glob("*.argv"))
            if len(files) >= count or time.monotonic() > deadline:
                break
            time.sleep(0.05)
        out = []
        for path in files:
            parts = path.read_bytes().split(b"\0")
            assert parts[-1] == b""
            out.append([p.decode("utf-8") for p in parts[:-1]])
        return out

    def save(self, name="Made-up triage", prompt=_PROMPT, run_at=_DUE):
        args = ["starts", "save", name, str(self.folder)]
        if prompt:
            args.append(f"--prompt={prompt}")
        assert cli.main(args) == 0
        if run_at is not None:
            assert cli.main(["starts", "schedule", name, "--at", run_at]) == 0
        return self.store.read()[-1]["id"]

    def revive(self, at):
        self.clock = at
        return cli.main(["revive"])

    def close(self):
        self._tmux("kill-server")


@pytest.fixture
def real(monkeypatch, tmp_path):
    host = RealHost(monkeypatch, tmp_path)
    yield host
    host.close()


_HOSTILE = ('fix "the" bug; $(touch made-up-pwned) `id` ${HOME} && true | cat\n'
            "second line\twith a tab, a trailing backslash\\ and #{pane_pid} 日本語 🙂")


@_needs_tmux
def test_real_tmux_save_and_run_hand_the_stand_in_the_prompt_as_one_argument(real, capsys):
    real.save(prompt=_HOSTILE, run_at=None)
    assert cli.main(["starts", "run", "Made-up triage"]) == 0
    (argv,) = real.argvs(1)
    (session,) = real.sessions()
    sid = session[len("crr-"):]
    assert argv == ["--session-id", sid, "--remote-control", "made-up", _HOSTILE]
    assert not (real.folder / "made-up-pwned").exists()
    (entry,) = JournalStore(real.sd).scan().entries
    assert entry["origin"] == "new-session" and entry["cwd"] == str(real.folder)
    assert entry["claude"]["session_id"] == sid
    assert _HOSTILE not in json.dumps(entry)
    assert real.store.read()[0]["last_run"]["ok"] is True


@_needs_tmux
def test_real_tmux_a_scheduled_start_runs_on_time_and_only_once(real):
    real.save(prompt=_HOSTILE)
    assert real.revive("2027-01-02T09:59:45+00:00") == 0
    assert real.sessions() == []
    assert real.revive("2027-01-02T10:00:15+00:00") == 0
    (argv,) = real.argvs(1)
    assert argv[-1] == _HOSTILE and len(real.sessions()) == 1
    for later in ("2027-01-02T10:00:45+00:00", "2027-01-02T10:30:00+00:00"):
        assert real.revive(later) == 0
    assert len(real.sessions()) == 1 and len(real.argvs(1, timeout=0.5)) == 1
    run = real.store.read()[0]["last_run"]
    assert run["ok"] is True and run["scheduled"] is True


@_needs_tmux
def test_real_tmux_late_inside_the_grace_runs_and_outside_it_does_not(real):
    real.save(name="Made-up inside", run_at="2027-01-02T10:00:00+00:00")
    real.save(name="Made-up outside", prompt="made-up other prompt",
              run_at="2027-01-02T09:00:00+00:00")
    # One pass, 59 minutes after the first and 119 after the second.
    assert real.revive("2027-01-02T10:59:00+00:00") == 0
    (argv,) = real.argvs(1)
    assert argv[-1] == _PROMPT and len(real.sessions()) == 1
    inside, outside = real.store.read()
    assert inside["last_run"]["ok"] is True
    assert outside["last_run"]["missed"] is True and outside["run_at"] is None
    assert real.revive("2027-01-02T10:59:30+00:00") == 0
    assert len(real.sessions()) == 1


@_needs_tmux
def test_real_tmux_at_the_session_limit_it_waits_then_runs(monkeypatch, tmp_path):
    real = RealHost(monkeypatch, tmp_path, overrides={"new_session_max_live": 1})
    try:
        assert cli.main(["new", str(real.folder)]) == 0
        (first,) = real.sessions()
        real.save()
        assert real.revive("2027-01-02T10:00:15+00:00") == 0
        assert real.sessions() == [first]
        assert "new_session_max_live" in real.store.read()[0]["waiting"]
        # That session ends for good (a merely killed one would be revived,
        # and would then still hold the only place).
        real._tmux("kill-session", "-t", first)
        (journaled,) = JournalStore(real.sd).scan().entries
        assert cli.main(["remove", "--pid", str(journaled["pid"])]) == 0
        assert real.revive("2027-01-02T10:05:00+00:00") == 0
        (second,) = real.sessions()
        assert second != first and real.store.read()[0]["last_run"]["ok"] is True
        assert sorted(argv[-1] == _PROMPT for argv in real.argvs(2)) == [False, True]
    finally:
        real.close()


@_needs_tmux
def test_real_tmux_new_session_false_starts_nothing(monkeypatch, tmp_path):
    real = RealHost(monkeypatch, tmp_path)
    try:
        real.save()
        real.overrides["new_session"] = False
        assert real.revive("2027-01-02T10:00:15+00:00") == 0
        assert real.revive("2027-01-02T11:00:30+00:00") == 0
        assert real.sessions() == [] and real.argvs(1, timeout=0.5) == []
        run = real.store.read()[0]["last_run"]
        assert run["missed"] is True and "new_session = false" in run["message"]
    finally:
        real.close()


@_needs_tmux
def test_real_tmux_a_crash_after_the_write_ahead_never_becomes_a_second_start(
        real, monkeypatch):
    real.save()
    real_start = cli.new_session.start

    def die(*a, **k):
        raise Crash("made-up: killed between the write-ahead and the start")

    monkeypatch.setattr(cli.new_session, "start", die)
    with pytest.raises(Crash):
        real.revive("2027-01-02T10:00:15+00:00")
    monkeypatch.setattr(cli.new_session, "start", real_start)
    on_disk = json.loads((real.sd / saved_starts.FILENAME).read_text())["starts"][0]
    assert on_disk["run_at"] is None and on_disk["last_run"]["ok"] is None
    for later in ("2027-01-02T10:00:45+00:00", "2027-01-02T10:01:15+00:00",
                  "2027-01-02T10:30:00+00:00"):
        assert real.revive(later) == 0
    assert real.sessions() == [] and real.argvs(1, timeout=0.5) == []
    assert JournalStore(real.sd).scan().entries == []
