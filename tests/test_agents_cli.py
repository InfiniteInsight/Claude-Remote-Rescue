"""The commands behind the `qwen` shim, and the agent kind in `crr` output (#146).

Driven through ``cli.main`` with every adapter faked: no qwen, no claude and
no tmux is started here. ``qwen_tracking`` is off by default, and these
tests pin both sides of that switch.
"""

import json

import pytest

from conftest import set_home  # tests/ is on sys.path (no __init__.py)
from crr import cli
from crr.adapters import session_state, state_dir
from crr.core import agents, config as cfg, contracts, settings
from crr.core.archive import ArchiveStore
from crr.core.journal import JournalStore, new_entry
from crr.core.ops import OpResult
from crr.core.ports import RunningSessions, TranscriptProbe

SID = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
SID2 = "11111111-2222-4333-8444-555555555555"
BOOT = "current-boot"
NOW = "2026-12-30T00:00:00Z"


class _Boot:
    def current(self):
        return BOOT


def _conv(sid=SID, agent="qwen", source="injected"):
    return {"session_id": sid, "sid_source": source, "started": NOW,
            "skip_permissions": False, "agent": agent}


def _entry(pid, *, agent="qwen", sid=SID, boot=BOOT, claude=True, **kw):
    return new_entry(pid=pid, cwd=f"/home/u/p{pid}", host="tab", shell="bash", boot_id=boot,
                     now=NOW, claude=_conv(sid, agent) if claude else None, **kw)


@pytest.fixture
def sd(tmp_path, monkeypatch):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    set_home(monkeypatch, str(tmp_path / "home"))
    for var in ("QWEN_HOME", "QWEN_RUNTIME_DIR"):
        monkeypatch.delenv(var, raising=False)
    return tmp_path


def _tracking_on(sd):
    (sd / "config.toml").write_text("qwen_tracking = true\n", encoding="utf-8")


def _shell(sd, pid=4242):
    store = JournalStore(sd)
    store.write(_entry(pid, claude=False))
    return store


# --- the switch ----------------------------------------------------------------

def test_qwen_tracking_is_a_versioned_default_and_off():
    assert cfg.CONFIG_DEFAULTS_VERSION == 42
    assert cfg.DEFAULTS["qwen_tracking"] is False
    # Every `qwen` the shim wraps asks a fresh crr, so a change needs no restart.
    assert cfg.APPLY_RULES["qwen_tracking"] == "live"
    with pytest.raises(cfg.ConfigError):
        cfg.check_value("qwen_tracking", "yes")


# --- claude-launch --agent qwen ------------------------------------------------

def test_with_tracking_off_a_qwen_launch_prints_nothing_and_journals_nothing(sd, capsys):
    store = _shell(sd)
    assert cli.main(["claude-launch", "--pid", "4242", "--agent", "qwen"]) == 0
    # An empty answer is what tells the shim to run qwen untouched.
    assert capsys.readouterr().out == ""
    assert store.read(4242)["claude"] is None


def test_with_tracking_off_a_qwen_launch_writes_nothing_at_all(sd, capsys, monkeypatch):
    monkeypatch.setenv("PATH", "/opt/qwen/bin:/usr/bin")
    before = sorted(p.name for p in sd.iterdir())
    cli.main(["claude-launch", "--pid", "4242", "--agent", "qwen"])
    cli.main(["claude-resume", "--pid", "4242", "--cwd", "/p", "--agent", "qwen",
              "--session-id", SID])
    assert sorted(p.name for p in sd.iterdir()) == before


def test_a_tracked_qwen_launch_records_the_shells_path_for_its_revival(
        sd, capsys, monkeypatch):
    # The watchdog's tmux must find `qwen` (and the `node` it runs on).
    _tracking_on(sd)
    _shell(sd)
    monkeypatch.setenv("PATH", "/opt/qwen/bin:/usr/bin")
    recorded = []
    monkeypatch.setattr(cli.interactive_path, "record",
                        lambda state, path, now: recorded.append(path))
    cli.main(["claude-launch", "--pid", "4242", "--agent", "qwen"])
    assert recorded == ["/opt/qwen/bin:/usr/bin"]


def test_with_tracking_on_a_qwen_launch_is_journaled_as_qwen(sd, capsys):
    _tracking_on(sd)
    store = _shell(sd)
    assert cli.main(["claude-launch", "--pid", "4242", "--agent", "qwen"]) == 0
    sid = capsys.readouterr().out.strip()
    assert contracts.valid_session_id(sid)
    conv = store.read(4242)["claude"]
    assert conv["session_id"] == sid and conv["agent"] == "qwen"
    assert conv["sid_source"] == "injected" and conv["skip_permissions"] is False


def test_a_qwen_launch_from_a_shell_crr_does_not_know_stays_untracked(sd, capsys):
    # Claude's launch still prints an id here; for qwen an id nothing
    # journals would only change the command the user typed.
    _tracking_on(sd)
    assert cli.main(["claude-launch", "--pid", "999", "--agent", "qwen"]) == 0
    assert capsys.readouterr().out == ""


def test_a_qwen_launch_with_a_session_id_that_is_not_one_stays_untracked(sd, capsys):
    _tracking_on(sd)
    store = _shell(sd)
    cli.main(["claude-launch", "--pid", "4242", "--agent", "qwen", "--session-id", "../x"])
    assert capsys.readouterr().out == ""
    assert store.read(4242)["claude"] is None


def test_a_qwen_launch_with_the_users_own_session_id_uses_it(sd, capsys):
    _tracking_on(sd)
    store = _shell(sd)
    cli.main(["claude-launch", "--pid", "4242", "--agent", "qwen", "--session-id", SID])
    assert capsys.readouterr().out.strip() == SID
    assert store.read(4242)["claude"]["session_id"] == SID


def test_a_claude_launch_is_exactly_what_it_was(sd, capsys):
    store = _shell(sd)
    assert cli.main(["claude-launch", "--pid", "4242"]) == 0
    sid = capsys.readouterr().out.strip()
    assert store.read(4242)["claude"] == {
        "session_id": sid, "sid_source": "injected",
        "started": store.read(4242)["claude"]["started"],
        "skip_permissions": False, "agent": "claude"}
    # Unregistered, and junk: both still print, as the claude shim relies on.
    cli.main(["claude-launch", "--pid", "999"])
    assert contracts.valid_session_id(capsys.readouterr().out.strip())
    cli.main(["claude-launch", "--pid", "4242", "--session-id", "../x"])
    assert capsys.readouterr().out.strip() == "../x"


def test_the_skip_permissions_flag_is_not_recorded_for_qwen(sd, capsys):
    _tracking_on(sd)
    store = _shell(sd)
    cli.main(["claude-launch", "--pid", "4242", "--agent", "qwen", "--skip-permissions"])
    assert store.read(4242)["claude"]["skip_permissions"] is False


def test_an_agent_crr_does_not_know_is_a_usage_error(sd, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["claude-launch", "--pid", "4242", "--agent", "gemini"])
    assert exc.value.code == 2


# --- claude-resume --agent qwen ------------------------------------------------

def _qwen_transcript(sd, sid=SID):
    path = sd / "home" / ".qwen" / "projects" / "-home-u-p" / "chats" / f"{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")


def _claude_transcript(sd, cwd, sid):
    path = sd / "home" / ".claude" / "projects" / cwd.replace("/", "-") / f"{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"type":"user"}\n', encoding="utf-8")


def _resume(*extra):
    return cli.main(["claude-resume", "--pid", "4242", "--cwd", "/home/u/p4242",
                     "--agent", "qwen", *extra])


def test_a_qwen_resume_by_id_is_journaled_and_says_so(sd, capsys):
    _tracking_on(sd)
    store = _shell(sd)
    _qwen_transcript(sd)
    assert _resume("--session-id", SID) == 0
    assert capsys.readouterr().out.strip() == SID
    conv = store.read(4242)["claude"]
    assert (conv["session_id"], conv["agent"], conv["sid_source"]) == (SID, "qwen", "verified")


def test_a_qwen_resume_whose_transcript_crr_cannot_find_is_marked_guessed(sd, capsys):
    # The id is the user's own word; crr just could not confirm a file for it.
    _tracking_on(sd)
    store = _shell(sd)
    assert _resume("--session-id", SID) == 0
    assert capsys.readouterr().out.strip() == SID
    assert store.read(4242)["claude"]["sid_source"] == "guessed"


def test_a_qwen_resume_is_never_guessed_from_a_transcript(sd, capsys):
    # `qwen --continue` and the picker hand crr no id. Claude's newest
    # transcript in this directory is not qwen's conversation.
    _tracking_on(sd)
    store = _shell(sd)
    _claude_transcript(sd, "/home/u/p4242", SID2)
    _qwen_transcript(sd)
    assert _resume() == 0
    assert capsys.readouterr().out == ""
    assert store.read(4242)["claude"] is None


@pytest.mark.parametrize("junk", ["my chat title", "abc", "../x"])
def test_a_qwen_resume_by_title_stays_untracked(junk, sd, capsys):
    _tracking_on(sd)
    store = _shell(sd)
    assert _resume("--session-id", junk) == 0
    assert capsys.readouterr().out == ""
    assert store.read(4242)["claude"] is None


def test_with_tracking_off_a_qwen_resume_journals_nothing(sd, capsys):
    store = _shell(sd)
    _qwen_transcript(sd)
    assert _resume("--session-id", SID) == 0
    assert capsys.readouterr().out == ""
    assert store.read(4242)["claude"] is None


def test_a_claude_resume_still_prints_nothing(sd, capsys):
    store = _shell(sd)
    _claude_transcript(sd, "/home/u/p4242", SID2)
    assert cli.main(["claude-resume", "--pid", "4242", "--cwd", "/home/u/p4242",
                     "--session-id", SID2]) == 0
    assert capsys.readouterr().out == ""
    assert store.read(4242)["claude"]["agent"] == "claude"


# --- claude-exit ---------------------------------------------------------------

def test_a_clean_qwen_exit_clears_the_entry_and_retires_its_crashed_copy(sd, monkeypatch):
    store = JournalStore(sd)
    store.write(_entry(4242))                       # this shell, live
    store.write(_entry(7, boot="an-earlier-boot"))  # a crashed copy of it
    monkeypatch.setattr(cli.boot_identity, "detect", lambda: _Boot())
    assert cli.main(["claude-exit", "--pid", "4242", "--clean"]) == 0
    assert store.read(4242)["claude"] is None
    assert [e["pid"] for e in store.scan().entries] == [4242]
    (record,) = ArchiveStore(sd).scan().records
    assert record["reason"] == "closed" and agents.kind_of(record["entry"]) == "qwen"


# --- conflict-check ------------------------------------------------------------

class _Probe:
    """Says which journaled pids hold a live process, per agent."""

    def __init__(self, claude=None, qwen=None):
        self._by_kind = {"claude": claude or {}, "qwen": qwen or {}}
        self.asked = []

    def claude_pids(self, pids):
        self.asked.append(("claude", sorted(pids)))
        return {p: self._by_kind["claude"].get(p, []) for p in pids}

    def agent_pids(self, pids, kind):
        self.asked.append((kind, sorted(pids)))
        return {p: self._by_kind[kind].get(p, []) for p in pids}

    def is_alive(self, pid):
        return True

    def has_controlling_tty(self, pid):
        return True

    def controlling_ttys(self, pids):
        return set(pids)


def _use_probe(monkeypatch, probe):
    monkeypatch.setattr(cli.process_probe, "PsProcessProbe", lambda t: probe)
    return probe


def test_with_tracking_off_a_qwen_conflict_check_is_clear_and_looks_at_nothing(
        sd, monkeypatch, capsys):
    JournalStore(sd).write(_entry(1687))
    probe = _use_probe(monkeypatch, _Probe(qwen={1687: [99]}))
    assert cli.main(["conflict-check", "--sid", SID, "--agent", "qwen"]) == 0
    assert probe.asked == [] and capsys.readouterr().err == ""


def test_a_second_qwen_on_a_live_qwen_conversation_is_refused(sd, monkeypatch, capsys):
    _tracking_on(sd)
    JournalStore(sd).write(_entry(1687))
    _use_probe(monkeypatch, _Probe(qwen={1687: [99]}))
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
    assert cli.main(["conflict-check", "--sid", SID, "--agent", "qwen"]) == 3
    err = capsys.readouterr().err
    assert "already live" in err and "another qwen" in err and "claude" not in err


def test_ending_the_other_qwen_closes_that_session_and_no_claude(sd, monkeypatch, capsys):
    _tracking_on(sd)
    store = JournalStore(sd)
    store.write(_entry(1687))
    store.write(_entry(1700, agent="claude", sid=SID2))
    _use_probe(monkeypatch, _Probe(qwen={1687: [99]}, claude={1700: [55]}))
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda *a: "k")
    monkeypatch.setattr(cli.boot_identity, "detect", lambda: _Boot())
    closed = []
    monkeypatch.setattr(cli.ops, "close",
                        lambda *a, **k: closed.append(a[5]) or OpResult(True, "closed"))
    assert cli.main(["conflict-check", "--sid", SID, "--agent", "qwen"]) == 0
    assert closed == [1687]


def test_a_claude_conflict_check_does_not_count_a_qwen_session(sd, monkeypatch, capsys):
    # The two agents' ids are separate spaces; an equal one is not a conflict.
    JournalStore(sd).write(_entry(1687))
    probe = _use_probe(monkeypatch, _Probe(qwen={1687: [99]}, claude={1687: [99]}))
    assert cli.main(["conflict-check", "--sid", SID]) == 0
    assert ("claude", [1687]) not in probe.asked


def test_a_qwen_conflict_check_does_not_count_a_claude_session(sd, monkeypatch, capsys):
    _tracking_on(sd)
    JournalStore(sd).write(_entry(1687, agent="claude"))
    _use_probe(monkeypatch, _Probe(claude={1687: [99]}, qwen={1687: [99]}))
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
    assert cli.main(["conflict-check", "--sid", SID, "--agent", "qwen"]) == 0


def test_there_is_no_conflict_check_by_directory_for_qwen(sd, monkeypatch, capsys):
    # --cwd predicts from Claude's newest transcript: not qwen's conversation.
    _tracking_on(sd)
    _claude_transcript(sd, "/home/u/p", SID)
    JournalStore(sd).write(_entry(1687))
    _use_probe(monkeypatch, _Probe(qwen={1687: [99]}))
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
    assert cli.main(["conflict-check", "--cwd", "/home/u/p", "--agent", "qwen"]) == 0


# --- crr status ----------------------------------------------------------------

def _status_fakes(monkeypatch, probe):
    monkeypatch.setattr(cli.boot_identity, "detect", lambda: _Boot())
    _use_probe(monkeypatch, probe)

    class Controller:
        def __init__(self, t):
            pass

        def running_sessions(self):
            return RunningSessions(named=frozenset({SID}), stated=frozenset())

        def agent_running_sids(self, kind):
            return set()

    monkeypatch.setattr(cli.process_probe, "PsProcessController", Controller)
    monkeypatch.setattr(cli, "_live_tmux_sessions", lambda config: set())
    monkeypatch.setattr(cli, "_attached_tmux_sessions", lambda config: set())
    monkeypatch.setattr(cli.session_state, "read_all", lambda: {
        SID: session_state.SessionState(pid=99, bridge_session_id="b", field_present=True,
                                        status="idle", waiting_for="", version="2.1.358")})
    monkeypatch.setattr(cli.transcript_source, "read_tail_facts", _must_not_read)


def _must_not_read(*a, **k):
    raise AssertionError("Claude's transcript reader was pointed at a qwen session")


def test_status_json_carries_the_agent_and_no_claude_reading_for_a_qwen_card(
        sd, monkeypatch, capsys):
    JournalStore(sd).write(_entry(4242))
    # Everything Claude-side names this very id and pid: none of it is qwen's.
    _status_fakes(monkeypatch, _Probe(claude={4242: [99]}, qwen={4242: [99]}))
    assert cli.main(["status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    (card,) = payload["sessions"]
    assert payload["contract"] == 23
    assert card["agent"] == "qwen" and card["state"] == "live"
    assert card["remote_control"] == "unknown" and card["claude_version"] is None
    assert card["model"] == "" and card["context_pressure"] == "unknown"
    assert card["running_elsewhere"] is False and card["conflict"] is False


def test_status_marks_a_qwen_session_in_the_human_listing(sd, monkeypatch, capsys):
    JournalStore(sd).write(_entry(4242))
    _status_fakes(monkeypatch, _Probe(qwen={4242: [99]}))
    assert cli.main(["status"]) == 0
    assert capsys.readouterr().out.strip() == f"#4242 · {SID[:8]} [live] [qwen] /home/u/p4242"


def test_the_status_line_for_a_claude_card_is_unchanged():
    card = {"pid": 7, "sid8": "8a1b2c3d", "state": "live", "cwd": "/p", "model": "m",
            "duplicate_group": None, "sid_source": "injected", "revive_strikes": 0,
            "running_elsewhere": False, "attached": False, "agent": "claude"}
    assert cli._status_line(card) == "#7 · 8a1b2c3d [live] m /p"
    del card["agent"]  # a payload from before v23
    assert cli._status_line(card) == "#7 · 8a1b2c3d [live] m /p"


def test_two_qwen_processes_on_one_conversation_are_a_conflict(sd, monkeypatch, capsys):
    store = JournalStore(sd)
    store.write(_entry(4242))
    store.write(_entry(4243))
    _status_fakes(monkeypatch, _Probe(qwen={4242: [98], 4243: [99]}))
    assert cli.main(["status", "--json"]) == 0
    cards = json.loads(capsys.readouterr().out)["sessions"]
    assert [c["conflict"] for c in cards] == [True, True]


# --- Claude-only machinery leaves a qwen session alone --------------------------

def _state(pid=99, bridge=None, sid=SID):
    return {sid: session_state.SessionState(pid=pid, bridge_session_id=bridge,
                                            field_present=True, status="idle",
                                            waiting_for="")}


def test_reachability_and_versions_are_never_read_for_a_qwen_session(sd):
    entries = [_entry(4242)]
    probe = _Probe(claude={4242: [99]}, qwen={4242: [99]})
    assert cli._reachability_by_sid(entries, probe, cfg.Config(),
                                    read_session_state=lambda: _state()) == {}
    assert probe.asked == []
    states = {SID: session_state.SessionState(pid=99, bridge_session_id="b",
                                              field_present=True, status="idle",
                                              waiting_for="", version="2.1.358")}
    assert cli._claude_versions(entries, {4242: [99]}, states) == {}


def test_doctor_does_not_count_a_qwen_session_as_an_unreadable_phone_link(sd):
    ok, detail = cli._autokick_coverage(
        [_entry(4242)], _Boot(), _Probe(qwen={4242: [99]}), cfg.Config(),
        read_session_state=lambda: {})
    assert (ok, detail) == cli.reachability.coverage_check(0, {})


def test_the_bridge_watchdog_never_kicks_a_qwen_session(sd):
    kicked = []
    store = JournalStore(sd)
    store.write(_entry(4242))
    cli._kick_dropped_bridges(
        store.scan().entries, _Boot(), _Probe(claude={4242: [99]}, qwen={4242: [99]}),
        cfg.Config(), settings.SettingsStore(sd), store, sd, object(), None,
        # Claude Code "says" this very id's phone link is down.
        read_session_state=lambda: _state(99, None),
        read_takeover_signal=lambda sid: {"mtime": 0.0, "tail_kind": "assistant-end"},
        kick=lambda *a, **k: kicked.append(a[5]) or OpResult(True, "kicked"),
        clock=lambda: 10_000.0, credentials_path=sd / "no-credentials.json")
    assert kicked == []


def test_guessed_id_verification_leaves_a_qwen_entry_alone(sd, monkeypatch):
    store = JournalStore(sd)
    entry = _entry(4242)
    entry["claude"]["sid_source"] = "guessed"
    store.write(entry)
    monkeypatch.setattr(cli.transcript_source, "list_transcripts", _must_not_read)
    assert cli._guessed_upgradable(store, NOW) is False
    cli._verify_guessed_sids(store, NOW)
    assert store.read(4242)["claude"]["sid_source"] == "guessed"


def test_take_over_refuses_a_qwen_session_before_looking_for_any_process(sd):
    store = JournalStore(sd)
    store.write(_entry(4242, boot="an-earlier-boot"))

    class Controller:
        def find_resume_process(self, sid):
            raise AssertionError("must not look for a claude to stop")

        def running_sessions(self):
            raise AssertionError("must not look for a claude to stop")

    ok, message = cli._takeover(store, sd, cfg.Config(), Controller(), None, SID,
                                max_wait=0.0, boot_id=BOOT)
    assert ok is False
    assert "qwen session" in message and "Take over" in message


def test_recall_says_it_cannot_search_a_qwen_session(sd, monkeypatch, capsys):
    JournalStore(sd).write(_entry(4242))
    monkeypatch.setattr(cli.transcript_source, "search_transcript", _must_not_read)
    assert cli.main(["recall", "anything", "--pid", "4242"]) == 2
    err = capsys.readouterr().err
    assert "qwen session" in err and "Claude Code transcripts only" in err


# --- the dashboard's providers ---------------------------------------------------

def _web(sd, monkeypatch):
    from test_cli import _web_captured  # the real `crr web` closures, no socket

    monkeypatch.setattr(cli.boot_identity, "detect", lambda: _Boot())
    monkeypatch.setattr(cli, "_live_tmux_sessions", lambda config: set())
    monkeypatch.setattr(cli, "_attached_tmux_sessions", lambda config: set())
    monkeypatch.setattr(cli.session_state, "read_all", lambda: {})
    monkeypatch.setattr(cli.transcript_source, "read_tail_facts", _must_not_read)
    return _web_captured(monkeypatch, sd)


def test_the_dashboard_poll_carries_the_agent(sd, monkeypatch):
    store = JournalStore(sd)
    store.write(_entry(41, agent="claude", sid=SID, boot="an-earlier-boot", claude=False))
    store.write(_entry(42, sid=SID2, boot="an-earlier-boot"))
    captured = _web(sd, monkeypatch)
    payload = captured["provider"]()
    contracts.validate_sessions_payload(payload)
    (card,) = payload["sessions"]
    assert card["agent"] == "qwen" and card["remote_control"] == "unknown"
    assert card["autokick"] == "off" and card["can_take_over"] is False


@pytest.mark.parametrize("op, word", [
    ("takeover", "Take over"),
    ("autokick-on", "auto-kick"),
    ("autokick-off", "auto-kick"),
    ("skip-permissions-on", "--dangerously-skip-permissions"),
])
def test_claude_only_card_actions_refuse_a_qwen_session_with_the_reason(
        op, word, sd, monkeypatch):
    JournalStore(sd).write(_entry(42, boot="an-earlier-boot"))
    captured = _web(sd, monkeypatch)
    ok, message, _degraded = captured["sid_action_provider"](op, SID)
    assert ok is False
    assert "qwen session" in message and word in message
    assert settings.SettingsStore(sd).read_session_overrides() == {}
    assert JournalStore(sd).read(42)["claude"]["skip_permissions"] is False


# --- crr revive ----------------------------------------------------------------

class _Tmux:
    def __init__(self, *a, **k):
        self._live = set()
        self.created = []

    def available(self):
        return True

    def list_sessions(self):
        return set(self._live)

    def attached_sessions(self):
        return set()

    def new_detached_session(self, name, cwd, argv):
        self._live.add(name)
        self.created.append((name, cwd, list(argv)))

    def session_pid(self, name):
        return None

    def kill_session(self, name):
        self._live.discard(name)


class _UnknownTranscripts:
    def probe(self, session_id):
        return TranscriptProbe(None, None)

    def last_turn(self, session_id):
        return None


def _revive_fakes(monkeypatch, sd, *, expired, qwen_running=()):
    tmux = _Tmux()
    monkeypatch.setattr(cli.tmux, "RealTmux", lambda *a, **k: tmux)
    monkeypatch.setattr(cli.boot_identity, "detect", lambda: _Boot())
    monkeypatch.setattr(cli, "_tab_spawner", lambda config, **k: (None, False))
    monkeypatch.setattr(cli, "_resolve_service_bin", lambda _x: "/opt/crr")
    monkeypatch.setattr(cli.transcript_source, "RealTranscriptSource", _UnknownTranscripts)
    monkeypatch.setattr(cli.transcript_source, "RealExitLog",
                        lambda: type("E", (), {"last_exits": lambda s: {}})())
    monkeypatch.setattr(cli, "_resolve_auth", lambda config: type(
        "A", (), {"state": "expired" if expired else "valid"})())
    asked = []

    class Controller:
        def __init__(self, t):
            pass

        def resume_session_ids(self):
            return set()

        def agent_running_sids(self, kind):
            asked.append(kind)
            return set(qwen_running)

    monkeypatch.setattr(cli.process_probe, "PsProcessController", Controller)

    class Probe(_Probe):
        def is_alive(self, pid):
            return False

    _use_probe(monkeypatch, Probe())
    monkeypatch.setattr(cli, "_kick_dropped_bridges", lambda *a, **k: None)
    return tmux, asked


def _crashed(sd, pid, agent, sid):
    JournalStore(sd).write(_entry(pid, agent=agent, sid=sid, boot="an-earlier-boot"))


def test_revive_relaunches_each_session_with_its_own_agent(sd, monkeypatch, capsys):
    _crashed(sd, 41, "claude", SID)
    _crashed(sd, 42, "qwen", SID2)
    tmux, _asked = _revive_fakes(monkeypatch, sd, expired=False)
    assert cli.main(["revive"]) == 0
    by_name = {name: argv for name, _cwd, argv in tmux.created}
    claude_argv, qwen_argv = by_name[f"crr-{SID}"], by_name[f"crr-{SID2}"]
    assert 'claude "$@"' in claude_argv[2] and claude_argv[3:5] == ["sh", "--resume"]
    assert "--remote-control" in claude_argv
    assert 'qwen "$@"' in qwen_argv[2] and qwen_argv[3:] == ["sh", "--resume", SID2]
    assert "revived 2" in capsys.readouterr().out


def test_revive_holds_back_a_qwen_session_a_live_qwen_already_runs(sd, monkeypatch, capsys):
    _crashed(sd, 42, "qwen", SID2)
    tmux, asked = _revive_fakes(monkeypatch, sd, expired=False, qwen_running={SID2})
    assert cli.main(["revive"]) == 0
    assert tmux.created == [] and asked == ["qwen"]
    assert "conversation already running" in capsys.readouterr().out


def test_revive_takes_no_extra_process_snapshot_when_every_session_is_claude(
        sd, monkeypatch, capsys):
    _crashed(sd, 41, "claude", SID)
    _tmux, asked = _revive_fakes(monkeypatch, sd, expired=False)
    assert cli.main(["revive"]) == 0
    assert asked == []


def test_an_expired_claude_login_still_revives_a_qwen_session_and_only_that(
        sd, monkeypatch, capsys):
    _crashed(sd, 41, "claude", SID)
    _crashed(sd, 42, "qwen", SID2)
    before = JournalStore(sd).read(41)
    tmux, _asked = _revive_fakes(monkeypatch, sd, expired=True)
    assert cli.main(["revive"]) == 0
    assert [name for name, _c, _a in tmux.created] == [f"crr-{SID2}"]
    assert JournalStore(sd).read(41) == before  # no strike, no stamp
    cap = capsys.readouterr()
    assert "auth expired" in cap.err and "Claude" in cap.err
    assert "revived 1" in cap.out


def test_an_expired_claude_login_with_only_claude_sessions_skips_the_pass_as_before(
        sd, monkeypatch, capsys):
    _crashed(sd, 41, "claude", SID)
    tmux, _asked = _revive_fakes(monkeypatch, sd, expired=True)
    called = []
    monkeypatch.setattr(cli.reviver, "revive_crashed",
                        lambda *a, **k: called.append(1) or cli.reviver.RevivalOutcome([], [], []))
    assert cli.main(["revive"]) == 0
    assert called == [] and tmux.created == []
    assert ("crr revive: auth expired — skipping revival pass "
            "(strikes frozen until auth is restored)") in capsys.readouterr().err


def test_an_archived_qwen_session_counts_when_the_claude_login_has_expired(
        sd, monkeypatch, capsys):
    ArchiveStore(sd).archive(_entry(42, sid=SID2, boot="an-earlier-boot"),
                             "superseded-on-register", NOW)
    tmux, _asked = _revive_fakes(monkeypatch, sd, expired=True)
    assert cli.main(["revive"]) == 0
    assert [name for name, _c, _a in tmux.created] == [f"crr-{SID2}"]


# --- after a dashboard reauth ---------------------------------------------------

def test_post_reauth_recovery_leaves_a_qwen_session_to_the_ordinary_sweep(sd, monkeypatch):
    # That recovery exists because CLAUDE's login was just renewed.
    store = JournalStore(sd)
    store.write(_entry(42, boot="an-earlier-boot"))
    reopened = []
    monkeypatch.setattr(cli.ops, "reopen", lambda *a, **k: reopened.append(a[7]))
    monkeypatch.setattr(cli.session_state, "read_all", lambda: {})
    monkeypatch.setattr(cli.transcript_source, "RealExitLog",
                        lambda: type("E", (), {"last_exits": lambda s: {}})())
    monkeypatch.setattr(cli.transcript_source, "RealTranscriptSource", _UnknownTranscripts)

    class Controller:
        def resume_session_ids(self):
            return set()

    class DeadProbe(_Probe):
        def is_alive(self, pid):
            return False

    cli._post_reauth_recovery(store, ArchiveStore(sd), _Boot(), DeadProbe(), Controller(),
                              None, cfg.Config(), sd, _Tmux())
    assert reopened == []



# --- keep-awake ------------------------------------------------------------------

def test_keep_awake_counts_a_live_qwen_session_by_its_own_process(sd):
    store = JournalStore(sd)
    store.write(_entry(41, agent="claude", sid=SID))
    store.write(_entry(42, sid=SID2))
    # A claude under the qwen session's shell is not that session's process.
    probe = _Probe(claude={41: [1], 42: [2]}, qwen={42: []})
    entries, owners = cli._power_entries_and_owners(store, probe)
    assert cli._live_claude_count(entries, owners) == 1
    probe = _Probe(claude={41: [1]}, qwen={42: [7]})
    entries, owners = cli._power_entries_and_owners(store, probe)
    assert cli._live_claude_count(entries, owners) == 2
