"""`crr tray poll` and `crr tray done` (#161, step 4): the two commands the
Windows tray app runs through `wsl.exe` to take tab requests from crr and
report what became of them.
"""

import json
import os
import time

import pytest

from crr import cli
from crr.adapters import state_dir, tray_queue
from crr.core import config as cfg
from crr.core import contracts, tray_handoff

ARGV = ["tmux", "attach", "-t", "crr-12345678"]
ID = "ab" * 16


@pytest.fixture
def sd(tmp_path, monkeypatch):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli, "_load_config", lambda: cfg.Config())
    return tmp_path


def _enqueue(sd, request_id=ID, now=None, **over):
    fields = dict(argv=ARGV, cwd="/home/u/proj", title="", distro="Ubuntu", profile="")
    fields.update(over)
    now = time.time() if now is None else now
    request = tray_handoff.new_request(request_id, now=now, **fields)
    tray_queue.FileTrayQueue(sd).enqueue(request, now=now, retention=1e6)
    return request


def _poll(capsys, *extra):
    rc = cli.main(["tray", "poll", "--json", "--app-version", "0.1.0", "--pid", "4242", *extra])
    return rc, capsys.readouterr()


def test_poll_with_nothing_queued(sd, capsys):
    before = time.time()
    rc, cap = _poll(capsys)
    payload = json.loads(cap.out)
    contracts.validate_tray_poll_payload(payload)
    assert rc == 0
    assert payload == {
        "contract": contracts.TRAY_POLL_CONTRACT_VERSION,
        "poll_interval_seconds": cfg.DEFAULTS["tray_poll_interval_seconds"],
        "requests": [],
    }
    assert cap.err == ""
    # Every poll records the heartbeat: app version, its pid, the time.
    beat = tray_queue.FileTrayQueue(sd).heartbeat()
    contracts.validate_tray_heartbeat(beat)
    assert (beat["app_version"], beat["pid"]) == ("0.1.0", 4242)
    assert before <= beat["at"] <= time.time()


def test_poll_claims_a_pending_request_exactly_once(sd, capsys):
    request = _enqueue(sd, profile="Ubuntu (crr)")
    rc, cap = _poll(capsys)
    payload = json.loads(cap.out)
    contracts.validate_tray_poll_payload(payload)
    assert rc == 0
    assert payload["requests"] == [{
        "id": ID, "argv": ARGV, "cwd": "/home/u/proj", "title": "",
        "created_at": request["created_at"], "distro": "Ubuntu", "profile": "Ubuntu (crr)",
    }]
    assert tray_queue.FileTrayQueue(sd).get(ID)["state"] == "claimed"
    rc, cap = _poll(capsys)
    assert json.loads(cap.out)["requests"] == []


def test_poll_never_hands_out_a_withdrawn_request(sd, capsys):
    _enqueue(sd)
    assert tray_queue.FileTrayQueue(sd).withdraw(ID) == "withdrawn"
    rc, cap = _poll(capsys)
    assert json.loads(cap.out)["requests"] == []


def test_poll_expires_a_request_older_than_the_claim_timeout(sd, capsys):
    stale = time.time() - cfg.DEFAULTS["tray_claim_timeout_seconds"] - 5
    _enqueue(sd, now=stale)
    rc, cap = _poll(capsys)
    assert json.loads(cap.out)["requests"] == []
    assert tray_queue.FileTrayQueue(sd).get(ID)["state"] == "withdrawn"


def test_poll_serves_the_configured_interval(sd, capsys, monkeypatch):
    monkeypatch.setattr(cli, "_load_config",
                        lambda: cfg.Config(overrides={"tray_poll_interval_seconds": 3.5}))
    rc, cap = _poll(capsys)
    assert json.loads(cap.out)["poll_interval_seconds"] == 3.5


def test_poll_needs_json_the_version_and_the_pid(sd, capsys):
    for argv in (["tray", "poll", "--app-version", "0.1.0", "--pid", "1"],
                 ["tray", "poll", "--json", "--pid", "1"],
                 ["tray", "poll", "--json", "--app-version", "0.1.0"]):
        with pytest.raises(SystemExit) as exc:
            cli.main(argv)
        assert exc.value.code == 2
    capsys.readouterr()
    assert tray_queue.FileTrayQueue(sd).heartbeat() is None


@pytest.mark.parametrize("extra", [["--pid", "0"], ["--pid", "-3"],
                                   ["--app-version", ""], ["--app-version", "x" * 65]])
def test_poll_refuses_a_heartbeat_it_could_not_store(sd, capsys, extra):
    _enqueue(sd)
    rc, cap = _poll(capsys, *extra)
    assert rc == 2
    assert cap.out == ""
    assert "crr tray poll:" in cap.err
    # Nothing was claimed and no heartbeat was recorded.
    queue = tray_queue.FileTrayQueue(sd)
    assert queue.get(ID)["state"] == "pending"
    assert queue.heartbeat() is None


def test_poll_with_an_unreadable_queue_fails_without_a_heartbeat(sd, capsys):
    (sd / tray_handoff.QUEUE_FILENAME).write_text('{"v": 99, "requests": []}', encoding="utf-8")
    rc, cap = _poll(capsys)
    assert rc == 1
    assert cap.out == ""
    assert "crr tray poll:" in cap.err and tray_handoff.QUEUE_FILENAME in cap.err
    assert tray_queue.FileTrayQueue(sd).heartbeat() is None


def test_poll_does_not_take_the_mutation_lock(sd, capsys):
    # The requester waits for this poll while holding the mutation lock.
    with cli.mutation_lock(sd):
        _enqueue(sd)
        rc, cap = _poll(capsys)
    assert [r["id"] for r in json.loads(cap.out)["requests"]] == [ID]


def _done(capsys, *args):
    rc = cli.main(["tray", "done", *args])
    return rc, capsys.readouterr()


@pytest.mark.parametrize("flags,expected", [
    (["--ok"], (True, "")),
    (["--error", "refused: argv[0] 'sh' is not allowed"],
     (False, "refused: argv[0] 'sh' is not allowed")),
    (["--unconfirmed", "wt.exe did not exit within 15s"],
     (None, "wt.exe did not exit within 15s")),
])
def test_done_records_the_answer(sd, capsys, flags, expected):
    _enqueue(sd)
    _poll(capsys)
    before = time.time()
    rc, cap = _done(capsys, "--id", ID, *flags)
    assert rc == 0
    assert cap.err == ""
    record = tray_queue.FileTrayQueue(sd).get(ID)
    assert record["state"] == "done"
    assert (record["result"]["ok"], record["result"]["detail"]) == expected
    assert before <= record["result"]["at"] <= time.time()


def test_done_needs_exactly_one_answer(sd, capsys):
    for flags in ([], ["--ok", "--error", "x"], ["--error", "x", "--unconfirmed", "y"]):
        with pytest.raises(SystemExit) as exc:
            cli.main(["tray", "done", "--id", ID, *flags])
        assert exc.value.code == 2
    capsys.readouterr()


def test_done_for_a_request_the_app_never_claimed_is_refused(sd, capsys):
    _enqueue(sd)
    rc, cap = _done(capsys, "--id", ID, "--ok")
    assert rc == 1
    assert "never claimed" in cap.err
    assert tray_queue.FileTrayQueue(sd).get(ID)["state"] == "pending"


def test_done_for_a_withdrawn_request_is_refused(sd, capsys):
    _enqueue(sd)
    tray_queue.FileTrayQueue(sd).withdraw(ID)
    rc, cap = _done(capsys, "--id", ID, "--ok")
    assert rc == 1
    assert "withdrawn" in cap.err


def test_done_twice_keeps_the_first_answer(sd, capsys):
    _enqueue(sd)
    _poll(capsys)
    assert _done(capsys, "--id", ID, "--ok")[0] == 0
    rc, cap = _done(capsys, "--id", ID, "--error", "late")
    assert rc == 1
    assert "already" in cap.err
    assert tray_queue.FileTrayQueue(sd).get(ID)["result"]["ok"] is True


def test_done_for_an_unknown_id_is_refused(sd, capsys):
    rc, cap = _done(capsys, "--id", ID, "--ok")
    assert rc == 1
    assert "no request" in cap.err


@pytest.mark.parametrize("bad", ["nope", "AB" * 16, "ab" * 15, "../../etc/passwd"])
def test_done_refuses_an_id_that_is_not_one(sd, capsys, bad):
    rc, cap = _done(capsys, "--id", bad, "--ok")
    assert rc == 2
    assert "crr tray done:" in cap.err


@pytest.mark.parametrize("flag, ok", [("--error", False), ("--unconfirmed", None)])
@pytest.mark.parametrize("text", ["--ok", "-x", "--id 00", "refused: a; b"])
def test_done_takes_a_reason_in_the_equals_form_the_app_sends(sd, capsys, flag, ok, text):
    # The app sends `--error=TEXT` as ONE argv item, so a reason that starts
    # with `-` (an argument crr itself echoed back, say) stays a reason and
    # can never be read as `--ok`.
    _enqueue(sd)
    _poll(capsys)
    assert cli.main(["tray", "done", "--id", ID, f"{flag}={text}"]) == 0
    assert tray_queue.FileTrayQueue(sd).get(ID)["result"]["ok"] is ok
    assert tray_queue.FileTrayQueue(sd).get(ID)["result"]["detail"] == text


def test_the_apps_fixture_is_a_payload_this_crr_would_serve():
    # tray/src/main/fixtures/tray-poll.json is what the app's parser is tested
    # against. It must stay a valid `crr tray poll --json` body, or the two
    # sides have drifted apart without a test noticing.
    from pathlib import Path

    fixture = (Path(__file__).resolve().parent.parent
               / "tray" / "src" / "main" / "fixtures" / "tray-poll.json")
    if not fixture.is_file():
        pytest.skip("no tray/ checkout beside the tests")
    payload = json.loads(fixture.read_text(encoding="utf-8"))
    contracts.validate_tray_poll_payload(payload)
    assert payload["requests"], "the fixture should carry requests"


def test_tray_without_a_subcommand_is_a_usage_error(sd, capsys):
    assert cli.main(["tray"]) == 2
    assert "usage: crr tray" in capsys.readouterr().err


# --- selecting the tray tier (crr.cli is the composition root) -------------

def _wsl_host(monkeypatch, *, interop=True, distro="Ubuntu"):
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    monkeypatch.setattr(cli.host, "distro_name", lambda env, timeout=None: distro)
    monkeypatch.setattr(cli.tab_spawn_windows.shutil, "which",
                        lambda b: "/mnt/c/wt.exe" if b == "wt.exe" else None)
    monkeypatch.setattr(cli.tab_spawn_windows, "interop_registered", lambda: interop)


def _heartbeat(sd, age=0.0):
    (sd / tray_handoff.HEARTBEAT_FILENAME).write_text(
        json.dumps(tray_handoff.heartbeat_document("0.1.0", 4242, time.time() - age)),
        encoding="utf-8")


def test_the_conftest_guard_keeps_the_tray_tier_out_of_other_tests(sd, monkeypatch):
    # No marker on this test: even with a fresh heartbeat in the state dir,
    # selection answers as it did before the tier existed.
    _wsl_host(monkeypatch)
    _heartbeat(sd)
    spawner, _expected = cli._tab_spawner(cfg.Config())
    assert isinstance(spawner, cli.tab_spawn_windows.WindowsTerminalSpawner)


@pytest.mark.real_tray_tier
def test_without_a_heartbeat_selection_is_unchanged(sd, monkeypatch):
    _wsl_host(monkeypatch)
    spawner, expected, reason = cli._tab_spawner_with_reason(cfg.Config())
    assert isinstance(spawner, cli.tab_spawn_windows.WindowsTerminalSpawner)
    assert (expected, reason) == (True, "")


@pytest.mark.real_tray_tier
def test_a_stale_heartbeat_selects_the_existing_tiers(sd, monkeypatch):
    _wsl_host(monkeypatch)
    fresh = tray_handoff.fresh_seconds(cfg.DEFAULTS["tray_poll_interval_seconds"],
                                       cfg.DEFAULTS["tray_heartbeat_fresh_polls"])
    _heartbeat(sd, age=fresh + 5)
    spawner, _expected = cli._tab_spawner(cfg.Config())
    assert isinstance(spawner, cli.tab_spawn_windows.WindowsTerminalSpawner)


@pytest.mark.real_tray_tier
def test_a_fresh_heartbeat_puts_the_tray_tier_first(sd, monkeypatch):
    _wsl_host(monkeypatch)
    _heartbeat(sd)
    config = cfg.Config(overrides={"wt_profile": "Ubuntu (crr)"})
    spawner, expected, reason = cli._tab_spawner_with_reason(config)
    assert isinstance(spawner, tray_handoff.TraySpawner)
    assert (expected, reason) == (True, "")
    assert spawner.tray_alive() is True
    # The existing tiers are still behind it.
    assert isinstance(spawner._fallback, cli.tab_spawn_windows.WindowsTerminalSpawner)
    assert (spawner._distro, spawner._profile) == ("Ubuntu", "Ubuntu (crr)")
    assert spawner._claim_timeout == cfg.DEFAULTS["tray_claim_timeout_seconds"]
    assert spawner._result_timeout == cfg.DEFAULTS["tray_result_timeout_seconds"]
    assert spawner._wait_step == cfg.DEFAULTS["tray_wait_step_seconds"]


@pytest.mark.real_tray_tier
def test_the_tray_tier_alone_is_a_spawner_when_interop_is_gone(sd, monkeypatch):
    # Without the app this host has no spawner at all (and says why); with
    # it, the tab can still be opened from the Windows side.
    _wsl_host(monkeypatch, interop=False)
    spawner, expected, reason = cli._tab_spawner_with_reason(cfg.Config())
    assert spawner is None and expected is True
    assert "WSLInterop" in reason
    _heartbeat(sd)
    spawner, expected, reason = cli._tab_spawner_with_reason(cfg.Config())
    assert isinstance(spawner, tray_handoff.TraySpawner)
    assert spawner._fallback is None
    assert "WSLInterop" in spawner._fallback_reason
    assert (expected, reason) == (True, "")


@pytest.mark.real_tray_tier
def test_zero_fresh_polls_switches_the_tier_off(sd, monkeypatch):
    _wsl_host(monkeypatch)
    _heartbeat(sd)
    config = cfg.Config(overrides={"tray_heartbeat_fresh_polls": 0})
    spawner, _expected = cli._tab_spawner(config)
    assert isinstance(spawner, cli.tab_spawn_windows.WindowsTerminalSpawner)


@pytest.mark.real_tray_tier
def test_the_tray_tier_is_wsl_only(sd, monkeypatch):
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli.host, "is_wsl", lambda: False)
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setattr(cli.tab_spawn_linux, "detect", lambda *a, **k: None)
    _heartbeat(sd)
    assert cli._tab_spawner(cfg.Config())[0] is None


@pytest.mark.skipif(
    os.name == "nt",
    reason="the tray tier runs only inside WSL; on Windows a reader that has the "
           "queue file open makes the writer's os.replace fail, which POSIX never does")
@pytest.mark.real_tray_tier
def test_end_to_end_a_tab_goes_through_the_queue_and_the_two_commands(sd, monkeypatch, capsys):
    # The spawner cli builds, against the real file queue, with a thread
    # playing the tray app through the real commands' own code paths.
    import threading

    _wsl_host(monkeypatch)
    _heartbeat(sd)
    config = cfg.Config(overrides={"tray_wait_step_seconds": 0.02})
    spawner, _expected = cli._tab_spawner(config)
    queue = tray_queue.FileTrayQueue(sd)
    seen = []

    def app():
        deadline = time.time() + 10
        while time.time() < deadline:
            now = time.time()
            claimed = queue.poll(tray_handoff.heartbeat_document("0.1.0", 4242, now), now=now,
                                 claim_timeout=8.0, retention=1e6)
            if claimed:
                seen.extend(claimed)
                queue.complete(claimed[0]["id"], ok=True, detail="", now=time.time())
                return
            time.sleep(0.02)

    thread = threading.Thread(target=app, daemon=True)
    with cli.mutation_lock(sd):                    # as every real caller does
        thread.start()
        spawner.open_tab(["tmux", "attach", "-t", "crr-12345678"], cwd="/home/u")
    thread.join(timeout=10)
    assert [r["argv"] for r in seen] == [["tmux", "attach", "-t", "crr-12345678"]]
    assert (seen[0]["cwd"], seen[0]["distro"]) == ("/home/u", "Ubuntu")
    assert contracts.valid_tray_request_id(seen[0]["id"])
    assert (spawner.last_tier, spawner.last_confirmed) == ("tray", True)
    assert queue.get(seen[0]["id"]) is None        # read, then forgotten


# --- crr doctor -------------------------------------------------------------

def _doctor(sd, monkeypatch, capsys, config_toml=None):
    monkeypatch.setattr(cli.host, "is_wsl", lambda: True)
    if config_toml is not None:
        (sd / "config.toml").write_text(config_toml, encoding="utf-8")
    cli.main(["doctor"])
    return [line for line in capsys.readouterr().out.splitlines() if "tray app" in line]


def test_doctor_says_the_tray_app_has_never_polled(sd, monkeypatch, capsys):
    lines = _doctor(sd, monkeypatch, capsys)
    assert len(lines) == 1
    assert "[ok  ] tray app" in lines[0] and "never polled" in lines[0]


def test_doctor_says_the_tray_app_is_running(sd, monkeypatch, capsys):
    _heartbeat(sd, age=1.0)
    lines = _doctor(sd, monkeypatch, capsys)
    assert "[ok  ] tray app" in lines[0]
    assert "running" in lines[0] and "0.1.0" in lines[0] and "4242" in lines[0]


def test_doctor_says_the_tray_app_stopped_polling(sd, monkeypatch, capsys):
    _heartbeat(sd, age=3600.0)
    lines = _doctor(sd, monkeypatch, capsys)
    assert "[ok  ] tray app" in lines[0]
    assert "not running" in lines[0] and "60 minutes ago" in lines[0]


def test_doctor_says_the_tier_is_switched_off(sd, monkeypatch, capsys):
    _heartbeat(sd)
    lines = _doctor(sd, monkeypatch, capsys, "tray_heartbeat_fresh_polls = 0\n")
    assert "switched off" in lines[0] and "tray_heartbeat_fresh_polls" in lines[0]


def test_doctor_does_not_guess_about_a_heartbeat_it_cannot_read(sd, monkeypatch, capsys):
    (sd / tray_handoff.HEARTBEAT_FILENAME).write_text('{"v": 99}', encoding="utf-8")
    lines = _doctor(sd, monkeypatch, capsys)
    assert "[unkn] tray app" in lines[0]


def test_doctor_warns_about_a_queue_it_cannot_read(sd, monkeypatch, capsys):
    _heartbeat(sd)
    (sd / tray_handoff.QUEUE_FILENAME).write_text("{not json", encoding="utf-8")
    lines = _doctor(sd, monkeypatch, capsys)
    assert "[WARN] tray app" in lines[0]
    assert tray_handoff.QUEUE_FILENAME in lines[0]


def test_doctor_has_no_tray_line_off_wsl(sd, monkeypatch, capsys):
    monkeypatch.setattr(cli.host, "is_wsl", lambda: False)
    cli.main(["doctor"])
    assert "tray app" not in capsys.readouterr().out
