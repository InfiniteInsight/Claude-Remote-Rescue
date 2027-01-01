"""A session carries which agent it is (#146): core behaviour.

The journal's conversation sub-object says which coding agent holds the
conversation; everything that starts, resumes, signals or describes one
asks ``crr.core.agents``. These tests pin three things:

- Claude Code's behaviour is unchanged, argv for argv.
- A qwen session is revived with qwen's own arguments and guarded by the
  same caps.
- What is Claude Code's alone says "not known" for a qwen session. It never
  invents a value, never raises, and never acts on a process of the other
  agent.
"""

import pytest

from crr.core import agents, chat, contracts, ops, pane, reviver, status
from crr.core.archive import ArchiveStore
from crr.core.flags import FlagStore
from crr.core.journal import JournalStore, new_entry, upgrade_entry
from crr.core.ports import TranscriptProbe

_SID = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
_SID2 = "11111111-2222-4333-8444-555555555555"
_ENTRY_BOOT = "entry-boot-0000"
_NOW = "2026-07-24T00:00:00Z"


def _conv(sid=_SID, agent=None, skip_permissions=False, sid_source="injected"):
    conv = {"session_id": sid, "sid_source": sid_source, "started": _NOW,
            "skip_permissions": skip_permissions}
    if agent is not None:
        conv["agent"] = agent
    return conv


def _entry(pid=42, *, agent=None, sid=_SID, boot=_ENTRY_BOOT, tmux_session=None,
           strikes=0, host="tab", shell="bash", skip_permissions=False):
    return new_entry(
        pid=pid, cwd=f"/home/u/p{pid}", host=host, shell=shell, boot_id=boot, now=_NOW,
        claude=_conv(sid, agent, skip_permissions), tmux_session=tmux_session,
        revive_strikes=strikes)


class FakeBoot:
    def __init__(self, current="current-boot-9999"):
        self._current = current

    def current(self):
        return self._current


class FakeProbe:
    def __init__(self, alive=True, tty=True):
        self._alive, self._tty = alive, tty

    def is_alive(self, pid):
        return self._alive

    def has_controlling_tty(self, pid):
        return self._tty

    def controlling_ttys(self, pids):
        return set(pids) if self._tty else set()

    def claude_pids(self, shell_pids):
        return {}


class FakeTmux:
    def __init__(self, live=()):
        self._live = set(live)
        self.created = []
        self.killed = []

    def list_sessions(self):
        return set(self._live)

    def new_detached_session(self, name, cwd, argv):
        self.created.append((name, cwd, list(argv)))
        self._live.add(name)

    def kill_session(self, name):
        self.killed.append(name)
        self._live.discard(name)

    def session_pid(self, name):
        return None


# --- the agent description ---------------------------------------------------

def test_the_registry_and_the_contract_name_the_same_agents():
    assert agents.KINDS == contracts.AGENT_KINDS == ("claude", "qwen")
    for kind in agents.KINDS:
        assert agents.get(kind).kind == kind


def test_an_unknown_agent_is_an_error_not_a_default():
    with pytest.raises(KeyError):
        agents.get("gemini")


def test_claude_argv_is_pinned():
    claude = agents.get("claude")
    assert claude.binary == "claude"
    assert claude.resume_argv(_SID) == ["claude", "--resume", _SID]
    assert claude.resume_argv(_SID, skip_permissions=True) == [
        "claude", "--resume", _SID, "--dangerously-skip-permissions"]
    assert claude.fresh_argv(_SID) == ["claude", "--session-id", _SID]
    assert claude.transcript_glob(_SID) == ("projects", "*", f"{_SID}.jsonl")


def test_qwen_argv_resumes_by_id_and_never_carries_a_claude_flag():
    qwen = agents.get("qwen")
    assert qwen.binary == "qwen"
    assert qwen.resume_argv(_SID) == ["qwen", "--resume", _SID]
    # crr keeps no permission setting for qwen: a revived one asks again.
    assert qwen.resume_argv(_SID, skip_permissions=True) == ["qwen", "--resume", _SID]
    assert qwen.fresh_argv(_SID) == ["qwen", "--session-id", _SID]
    assert qwen.transcript_glob(_SID) == ("projects", "*", "chats", f"{_SID}.jsonl")
    assert qwen.data_dir_env == ("QWEN_RUNTIME_DIR", "QWEN_HOME") and qwen.home_dir == ".qwen"


@pytest.mark.parametrize("kind", agents.KINDS)
@pytest.mark.parametrize("junk", ["", "abc123", "--model", f"{_SID}\n", "my chat title"])
def test_no_argv_is_built_around_something_that_is_not_a_session_id(kind, junk):
    # An empty value after --resume opens the agent's picker, and a title is
    # a search: neither may reach a detached pane.
    agent = agents.get(kind)
    for build in (agent.resume_argv, agent.fresh_argv, agent.transcript_glob):
        with pytest.raises(ValueError):
            build(junk)


def test_what_is_claude_codes_alone_is_marked_so():
    claude, qwen = agents.get("claude"), agents.get("qwen")
    for feature in ("remote_control", "claude_login", "claude_state_files",
                    "transcript_reader", "untmux"):
        assert getattr(claude, feature) is True
        assert getattr(qwen, feature) is False


def test_an_entry_that_does_not_say_is_claude():
    old = {"claude": _conv()}  # the pre-v6 sub-object: no agent key
    assert agents.kind_of(old) == "claude"
    assert agents.kind_of({"claude": None}) == "claude"
    assert agents.kind_of({"claude": _conv(agent="qwen")}) == "qwen"
    assert agents.of({"claude": _conv(agent="qwen")}).binary == "qwen"


@pytest.mark.parametrize("line, claude, qwen", [
    ("claude --resume x", True, False),
    ("/home/u/.local/bin/claude --session-id x", True, False),
    ("-claude", True, False),
    ("claude-fake --resume x", True, False),
    ("qwen --resume x", False, True),
    ("/usr/local/bin/qwen", False, True),
    ("node /usr/local/bin/qwen --session-id x", False, True),
    ("node --expose-gc /home/u/.npm-global/bin/qwen -r x", False, True),
    ("bun /opt/qwen-code/qwen.js", False, True),
    # A fork run by its script path is not recognised: crr then finds no
    # process and leaves it alone.
    ("node /home/u/qwen-code/packages/cli/dist/index.js --resume x", False, False),
    # Naming the other agent in an ARGUMENT is not being it.
    ("node /srv/app.js qwen", False, False),
    ("vim claude.md", False, False),
    ("sh -c set -m; qwen \"$@\" sh --resume x", False, False),
    ("tmux new-session -d -s crr-x qwen --resume x", False, False),
    ("", False, False),
])
def test_a_process_match_for_one_agent_never_lands_on_the_other(line, claude, qwen):
    tokens = line.split()
    assert agents.is_command("claude", tokens) is claude
    assert agents.is_command("qwen", tokens) is qwen
    assert agents.is_command("gemini", tokens) is False


# --- journal v6 --------------------------------------------------------------

def test_journal_is_v6_and_a_new_conversation_says_claude_unless_told():
    assert contracts.JOURNAL_SCHEMA_VERSION == 6
    entry = _entry()
    assert entry["v"] == 6 and entry["claude"]["agent"] == "claude"
    assert _entry(agent="qwen")["claude"]["agent"] == "qwen"
    assert new_entry(pid=1, cwd="/", host="tab", shell="bash", boot_id="b",
                     now=_NOW)["claude"] is None


def test_a_v5_entry_without_the_field_is_still_valid_and_reads_as_claude(tmp_path):
    v5 = dict(_entry(), v=5, claude=_conv())
    contracts.validate_journal_entry(v5)  # on-disk v5: unchanged, unmigrated
    store = JournalStore(tmp_path)
    store.write(v5)
    assert agents.kind_of(store.read(42)) == "claude"
    up = upgrade_entry(v5)
    assert up["v"] == 6 and up["claude"]["agent"] == "claude"
    contracts.validate_journal_entry(up)


def test_upgrade_never_overwrites_an_agent_already_recorded():
    assert upgrade_entry(_entry(agent="qwen"))["claude"]["agent"] == "qwen"


@pytest.mark.parametrize("bad", ["gemini", "", None, 3])
def test_a_v6_entry_must_name_a_known_agent(bad):
    entry = _entry()
    entry["claude"]["agent"] = bad
    with pytest.raises(contracts.ContractError):
        contracts.validate_journal_entry(entry)


def test_a_v6_entry_may_not_omit_the_agent_and_a_v5_entry_may_not_carry_it():
    missing = _entry()
    del missing["claude"]["agent"]
    with pytest.raises(contracts.ContractError):
        contracts.validate_journal_entry(missing)
    with pytest.raises(contracts.ContractError):
        contracts.validate_journal_entry(dict(_entry(), v=5))


def test_an_archive_record_carries_the_agent_with_its_entry(tmp_path):
    archive = ArchiveStore(tmp_path)
    archive.archive(_entry(agent="qwen"), "superseded-on-launch", _NOW)
    (record,) = archive.scan().records
    assert agents.kind_of(record["entry"]) == "qwen"
    contracts.validate_archive_record(record)


# --- reviver -----------------------------------------------------------------

def test_revival_argv_for_claude_is_byte_for_byte_what_it_was():
    plain = _entry()
    assert reviver.revival_argv(plain, remote_control=False) == ["claude", "--resume", _SID]
    assert reviver.revival_argv(plain, remote_control=True) == [
        "claude", "--resume", _SID, "--remote-control", "p42"]
    skipping = _entry(skip_permissions=True)
    assert reviver.revival_argv(skipping, remote_control=True) == [
        "claude", "--resume", _SID, "--dangerously-skip-permissions",
        "--remote-control", "p42"]
    # And an entry from before v6, which names no agent at all.
    assert reviver.revival_argv(dict(plain, v=5, claude=_conv()), remote_control=True) == [
        "claude", "--resume", _SID, "--remote-control", "p42"]


def test_revival_argv_for_qwen_runs_qwen_and_no_remote_control():
    entry = _entry(agent="qwen", skip_permissions=True)
    # Remote Control is Claude Code's: on for the machine, absent here.
    assert reviver.revival_argv(entry, remote_control=True) == ["qwen", "--resume", _SID]


def test_the_exit_hook_wraps_whichever_agent_it_is_given():
    argv = reviver.exit_hook_argv(["qwen", "--resume", _SID], "/opt/crr")
    assert argv[:2] == ["sh", "-c"] and argv[3:] == ["sh", "--resume", _SID]
    assert argv[2].startswith('set -m; qwen "$@"; test $? -eq 0 && /opt/crr deregister')


def _revive(store, tmux, **kw):
    return reviver.revive_crashed(
        store.scan().entries, FakeBoot(), FakeProbe(), tmux, store,
        ArchiveStore(store._state_dir), max_strikes=kw.pop("max_strikes", 3), now=_NOW,
        remote_control_enabled=True, **kw)


class _Transcripts:
    """A TranscriptSource that records what it was asked."""

    def __init__(self, exists, mtime=None, last_turn=None):
        self._probe = TranscriptProbe(exists, mtime)
        self._last_turn = last_turn
        self.asked = []

    def probe(self, session_id):
        self.asked.append(session_id)
        return self._probe

    def last_turn(self, session_id):
        return self._last_turn


def test_a_crashed_qwen_session_is_revived_with_qwen(tmp_path):
    store = JournalStore(tmp_path)
    store.write(_entry(agent="qwen"))
    tmux = FakeTmux()
    outcome = _revive(store, tmux, crr_bin="/opt/crr")
    assert outcome.revived == [42]
    ((name, cwd, argv),) = tmux.created
    assert name == f"crr-{_SID}" and cwd == "/home/u/p42"
    assert argv[:2] == ["sh", "-c"] and 'qwen "$@"' in argv[2] and "claude" not in argv[2]
    assert argv[3:] == ["sh", "--resume", _SID]
    assert store.read(42)["revive_strikes"] == 1
    assert store.read(42)["claude"]["agent"] == "qwen"


def test_the_strike_cap_gives_up_on_a_qwen_session_like_any_other(tmp_path):
    store = JournalStore(tmp_path)
    store.write(_entry(agent="qwen", strikes=3))
    tmux = FakeTmux()
    outcome = _revive(store, tmux, max_strikes=3)
    assert outcome.gave_up == [42] and tmux.created == []
    (record,) = ArchiveStore(tmp_path).scan().records
    assert record["reason"] == "gave-up" and agents.kind_of(record["entry"]) == "qwen"


def test_a_qwen_session_is_never_judged_by_claudes_transcripts(tmp_path):
    # The Claude transcript source would CONFIRM a qwen id absent, and the
    # pre-flight archives a confirmed-absent conversation as unresumable.
    store = JournalStore(tmp_path)
    store.write(_entry(agent="qwen"))
    claude_tx = _Transcripts(exists=False)
    tmux = FakeTmux()
    outcome = _revive(store, tmux, transcripts=claude_tx)
    assert claude_tx.asked == []
    assert outcome.unresumable == [] and outcome.revived == [42]
    # Nothing could be read, so nothing is stamped as read.
    assert store.read(42)["revived_tx_mtime"] is None


def test_a_qwen_session_uses_its_own_transcript_source_when_given_one(tmp_path):
    store = JournalStore(tmp_path)
    store.write(_entry(agent="qwen"))
    store.write(_entry(43, sid=_SID2))
    claude_tx = _Transcripts(exists=True, mtime=10.0)
    qwen_tx = _Transcripts(exists=True, mtime=77.0)
    _revive(store, FakeTmux(), transcripts=claude_tx, agent_transcripts={"qwen": qwen_tx})
    assert qwen_tx.asked == [_SID] and claude_tx.asked == [_SID2]
    assert store.read(42)["revived_tx_mtime"] == 77.0
    assert store.read(43)["revived_tx_mtime"] == 10.0


def test_a_claude_exit_history_never_closes_a_qwen_session(tmp_path):
    class Exits:
        def last_exits(self):
            return {_SID: 9e12}  # "the user typed /exit", far in the future

    store = JournalStore(tmp_path)
    store.write(_entry(agent="qwen"))
    outcome = _revive(store, FakeTmux(), exits=Exits(),
                      transcripts=_Transcripts(exists=True, mtime=1.0, last_turn=1.0))
    assert outcome.closed == [] and outcome.revived == [42]


def test_a_running_claude_does_not_hold_back_a_qwen_session_and_a_running_qwen_does(tmp_path):
    store = JournalStore(tmp_path)
    store.write(_entry(agent="qwen"))
    # Claude's running set naming this id says nothing about a qwen.
    assert _revive(store, FakeTmux(), running_sids={_SID}).revived == [42]

    store2 = JournalStore(tmp_path / "two")
    store2.write(_entry(agent="qwen"))
    tmux = FakeTmux()
    outcome = _revive(store2, tmux, agent_running_sids={"qwen": {_SID}})
    assert outcome.running_elsewhere == [42] and tmux.created == []
    assert store2.read(42)["revive_strikes"] == 0


def test_a_qwen_conversation_held_by_a_live_shell_is_not_started_a_second_time(tmp_path):
    # The process may be one crr cannot recognise (a wrapper under another
    # name). The journal still knows a live shell is holding this id.
    store = JournalStore(tmp_path)
    store.write(_entry(42, agent="qwen"))                              # crashed copy
    store.write(_entry(43, agent="qwen", boot="current-boot-9999"))    # live, same id
    tmux = FakeTmux()
    outcome = _revive(store, tmux)
    assert outcome.running_elsewhere == [42] and tmux.created == []


def test_a_claude_session_beside_a_live_copy_revives_as_it_always_did(tmp_path):
    # Claude Code's rule is unchanged: its running set decides, not the journal.
    store = JournalStore(tmp_path)
    store.write(_entry(42))
    store.write(_entry(43, boot="current-boot-9999"))
    assert _revive(store, FakeTmux()).revived == [42]


def test_a_running_qwen_does_not_hold_back_a_claude_session(tmp_path):
    store = JournalStore(tmp_path)
    store.write(_entry())
    assert _revive(store, FakeTmux(), agent_running_sids={"qwen": {_SID}}).revived == [42]


def test_skip_agents_leaves_those_sessions_exactly_as_they_were(tmp_path):
    # Claude Code's login has expired: its sessions wait, qwen's do not.
    store = JournalStore(tmp_path)
    store.write(_entry(42))
    store.write(_entry(43, agent="qwen", sid=_SID2))
    archive = ArchiveStore(tmp_path)
    archived_claude = _entry(44, sid="99999999-9999-4999-8999-999999999999")
    archive.archive(archived_claude, "superseded-on-launch", _NOW)
    before = store.read(42)
    tmux = FakeTmux()
    outcome = _revive(store, tmux, skip_agents=frozenset({"claude"}))
    assert outcome.revived == [43]
    assert [c[2][:1] for c in tmux.created] == [["qwen"]]
    assert store.read(42) == before
    assert [r["reason"] for r in archive.scan().records] == ["superseded-on-launch"]


def test_an_archived_qwen_session_is_revived_with_qwen(tmp_path):
    store = JournalStore(tmp_path)
    ArchiveStore(tmp_path).archive(_entry(agent="qwen"), "superseded-on-register", _NOW)
    tmux = FakeTmux()
    outcome = _revive(store, tmux)
    assert outcome.revived == [42]
    assert tmux.created[0][2] == ["qwen", "--resume", _SID]


# --- ops ---------------------------------------------------------------------

class FakeController:
    """Finds a process group only for the agent it was built with."""

    def __init__(self, claude=(), qwen=()):
        self._groups = {"claude": list(claude), "qwen": list(qwen)}
        self.terminated = []
        self.asked = []

    def claude_groups(self, shell_pid, *, include_shell_group=False):
        self.asked.append(("claude", shell_pid, include_shell_group))
        return list(self._groups["claude"])

    def agent_groups(self, shell_pid, kind, *, include_shell_group=False):
        self.asked.append((kind, shell_pid, include_shell_group))
        return list(self._groups[kind])

    def terminate_group(self, pgid, grace_seconds):
        self.terminated.append(pgid)


def _live_store(tmp_path, **kw):
    store = JournalStore(tmp_path)
    store.write(_entry(boot="current-boot-9999", **kw))
    return store


@pytest.mark.parametrize("op", [ops.kick, ops.close])
def test_kick_and_close_signal_the_qwen_under_a_qwen_session(op, tmp_path):
    store = _live_store(tmp_path, agent="qwen")
    controller = FakeController(claude=[111], qwen=[222])
    flags = FlagStore(tmp_path)
    res = op(store, controller, flags, FakeBoot(), FakeProbe(), 42, grace=0.1)
    assert res.ok, res.message
    # The claude group under the same shell is not this session's process.
    assert controller.terminated == [222]
    assert [a[0] for a in controller.asked] == ["qwen"]
    assert flags.read(42)[0] == ("relaunch" if op is ops.kick else "close")


@pytest.mark.parametrize("op", [ops.kick, ops.close])
def test_kick_and_close_on_a_claude_session_never_touch_a_qwen(op, tmp_path):
    store = _live_store(tmp_path)
    controller = FakeController(claude=[111], qwen=[222])
    res = op(store, controller, FlagStore(tmp_path), FakeBoot(), FakeProbe(), 42, grace=0.1)
    assert res.ok, res.message
    assert controller.terminated == [111]
    assert controller.asked == [("claude", 42, False)]


@pytest.mark.parametrize("op", [ops.kick, ops.close])
def test_a_qwen_session_whose_process_cannot_be_found_is_refused_with_the_reason(op, tmp_path):
    store = _live_store(tmp_path, agent="qwen")
    controller = FakeController(claude=[111])  # only a claude is running there
    flags = FlagStore(tmp_path)
    res = op(store, controller, flags, FakeBoot(), FakeProbe(), 42, grace=0.1)
    assert not res.ok and "no running qwen process found" in res.message
    assert controller.terminated == [] and flags.read(42) is None


def test_a_controller_that_cannot_look_for_other_agents_refuses_rather_than_guess(tmp_path):
    class OldController:
        def claude_groups(self, shell_pid, *, include_shell_group=False):
            return [111]

        def terminate_group(self, pgid, grace_seconds):
            raise AssertionError("must not signal a claude for a qwen session")

    store = _live_store(tmp_path, agent="qwen")
    res = ops.kick(store, OldController(), FlagStore(tmp_path), FakeBoot(), FakeProbe(),
                   42, grace=0.1)
    assert not res.ok and "qwen" in res.message


def test_reopen_of_a_crashed_qwen_session_spawns_qwen(tmp_path):
    store = JournalStore(tmp_path)
    store.write(_entry(agent="qwen"))
    tmux = FakeTmux()
    res = ops.reopen(store, ArchiveStore(tmp_path), tmux, FakeController(), FlagStore(tmp_path),
                     FakeBoot(), FakeProbe(), 42, _NOW, grace=0.1, remote_control=True,
                     tab_spawner=None, crr_bin="/opt/crr")
    assert res.ok, res.message
    ((_name, _cwd, argv),) = tmux.created
    assert argv[3:] == ["sh", "--resume", _SID] and 'qwen "$@"' in argv[2]


def test_untmux_refuses_a_qwen_session_and_changes_nothing(tmp_path):
    name = f"crr-{_SID}"
    store = JournalStore(tmp_path)
    store.write(_entry(agent="qwen", tmux_session=name, host="tmux"))
    tmux = FakeTmux(live=[name])

    class Spawner:
        def open_tab(self, argv, cwd=None):
            raise AssertionError("must not open a tab")

    res = ops.untmux(store, ArchiveStore(tmp_path), tmux, FakeBoot(), FakeProbe(), 42, _NOW,
                     tab_spawner=Spawner())
    assert not res.ok and "qwen" in res.message and "Untrack" in res.message
    assert tmux.killed == [] and store.read(42)["tmux_session"] == name


def test_tracked_resume_argv_for_claude_is_what_it_was():
    entry = _entry(shell="fish", skip_permissions=True)
    assert ops.tracked_resume_argv(entry) == [
        "fish", "-i", "-C",
        f"status job-control full; claude --resume {_SID} --dangerously-skip-permissions"]
    assert ops.tracked_resume_argv(_entry(shell="zsh")) == [
        "zsh", "-i", "-c", f"claude --resume {_SID}"]


def test_skip_permissions_is_refused_for_a_qwen_session(tmp_path):
    store = _live_store(tmp_path, agent="qwen")
    res = ops.set_skip_permissions(store, _SID, True, _NOW)
    assert not res.ok and "qwen" in res.message
    assert store.read(42)["claude"]["skip_permissions"] is False


def test_a_clean_qwen_exit_retires_its_other_crashed_copy_like_144(tmp_path):
    store = JournalStore(tmp_path)
    store.write(_entry(42, agent="qwen"))               # the crashed copy
    store.write(_entry(43, sid=_SID2))                   # someone else's session
    archive = ArchiveStore(tmp_path)
    retired = ops.retire_conversation(store, archive, FakeBoot(), FakeProbe(), _SID,
                                      keep_pid=1, now=_NOW)
    assert retired == [42]
    assert [e["pid"] for e in store.scan().entries] == [43]
    (record,) = archive.scan().records
    assert record["reason"] == "closed" and agents.kind_of(record["entry"]) == "qwen"


def test_dismiss_untrack_and_retrack_treat_a_qwen_session_like_any_other(tmp_path):
    name = f"crr-{_SID}"
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    store.write(_entry(42, agent="qwen", tmux_session=name, host="tmux"))

    class Tabs:
        opened = []

        def open_tab(self, argv, cwd=None):
            self.opened.append(list(argv))

    # Untrack attaches the tmux session in a tab: nothing in it names an agent.
    res = ops.detmux(store, archive, FakeTmux(live=[name]), FakeBoot(), FakeProbe(), 42, _NOW,
                     tab_spawner=Tabs())
    assert res.ok, res.message
    assert Tabs.opened == [["tmux", "attach", "-t", name]]
    (record,) = archive.scan().records
    assert record["reason"] == "untracked" and agents.kind_of(record["entry"]) == "qwen"

    # Retrack brings it back still a qwen session.
    res = ops.retrack(store, archive, _SID, _NOW)
    assert res.ok, res.message
    (back,) = store.scan().entries
    assert agents.kind_of(back) == "qwen"

    res = ops.dismiss(store, archive, FakeBoot(), FakeProbe(), back["pid"], _NOW)
    assert res.ok, res.message
    assert store.scan().entries == []
    assert agents.kind_of(archive.read(_SID)["entry"]) == "qwen"


# --- the card ----------------------------------------------------------------

def _facts_that_would_be_a_lie(_entry):
    return {"last_prompt": "CLAUDE PROMPT", "last_reply": "CLAUDE REPLY", "title": "T",
            "slug": "s", "model": "claude-opus-4-8", "last_active": "2026-01-01T00:00:00Z",
            "transcript_bytes": 10_000_000}


def test_a_claude_card_says_claude_and_reads_everything_it_did(tmp_path):
    payload = status.assemble_sessions(
        [_entry(boot="current-boot-9999")], FakeBoot(), FakeProbe(),
        tail_facts=_facts_that_would_be_a_lie,
        reachability_by_sid={_SID: ("reachable", "input needed")},
        claude_versions={42: "2.1.358"}, autokick_config_default=True)
    contracts.validate_sessions_payload(payload)
    (card,) = payload["sessions"]
    assert payload["contract"] == 23
    assert card["agent"] == "claude"
    assert card["last_prompt"] == "CLAUDE PROMPT" and card["model"] == "claude-opus-4-8"
    assert card["remote_control"] == "reachable" and card["waiting_for"] == "input needed"
    assert card["claude_version"] == "2.1.358" and card["autokick"] == "on"
    assert card["context_pressure"] != "unknown"


def test_a_qwen_card_says_qwen_and_invents_nothing(tmp_path):
    asked = []

    def tail_facts(entry):
        asked.append(entry["pid"])
        return _facts_that_would_be_a_lie(entry)

    payload = status.assemble_sessions(
        [_entry(agent="qwen")], FakeBoot(), FakeProbe(), tail_facts=tail_facts,
        # Every Claude-side reading below names this id. None may reach the card.
        reachability_by_sid={_SID: ("reachable", "input needed")},
        claude_versions={42: "2.1.358"}, autokick_config_default=True,
        running_sids={_SID}, stoppable_sids={_SID}, live_tmux_sessions=set())
    contracts.validate_sessions_payload(payload)
    (card,) = payload["sessions"]
    assert asked == []  # Claude's transcript reader was never pointed at it
    assert card["agent"] == "qwen" and card["state"] == "crashed"
    assert card["session_id"] == _SID and card["sid_source"] == "injected"
    for field in ("last_prompt", "last_reply", "title", "slug", "model", "last_active",
                  "waiting_for"):
        assert card[field] == "", field
    assert card["context_pressure"] == "unknown"
    assert card["remote_control"] == "unknown"
    assert card["claude_version"] is None
    assert card["autokick"] == "off"
    assert card["running_elsewhere"] is False and card["can_take_over"] is False
    assert card["skip_permissions"] is False
    assert card["revive_strikes"] == 0


def test_a_qwen_card_is_held_when_a_qwen_runs_its_conversation_elsewhere():
    payload = status.assemble_sessions(
        [_entry(agent="qwen")], FakeBoot(), FakeProbe(),
        agent_running_sids={"qwen": {_SID}}, live_tmux_sessions=set())
    (card,) = payload["sessions"]
    assert card["running_elsewhere"] is True
    # Take over stops a `claude --resume` it found on a command line.
    assert card["can_take_over"] is False


def test_a_card_must_name_a_known_agent():
    payload = status.assemble_sessions([_entry()], FakeBoot(), FakeProbe())
    payload["sessions"][0]["agent"] = "gemini"
    with pytest.raises(contracts.ContractError):
        contracts.validate_sessions_payload(payload)
    del payload["sessions"][0]["agent"]
    with pytest.raises(contracts.ContractError):
        contracts.validate_sessions_payload(payload)


# --- the Chat view -----------------------------------------------------------

class _ChatSource:
    def read(self, *a, **kw):
        raise AssertionError("Claude's transcript reader must not be asked about a qwen id")


class _PaneIO:
    def list_sessions(self):
        return set()


def test_the_chat_view_says_why_it_has_nothing_for_a_qwen_session(tmp_path):
    store = JournalStore(tmp_path)
    store.write(_entry(agent="qwen"))
    assert pane.resolve(store, _PaneIO(), 42).agent == "qwen"
    payload = chat.page(store, _ChatSource(), _PaneIO(), 42, after=None, before=None,
                        limit=10, message_cap=100, tool_cap=100, input_enabled=False,
                        login_enabled=False, input_max_chars=100)
    assert payload["state"] == "no-transcript" and payload["messages"] == []
    assert "qwen" in payload["detail"] and "Terminal" in payload["detail"]
    assert "Claude Code writes it" not in payload["detail"]


# --- New session -------------------------------------------------------------

def test_new_session_starts_claude_with_the_argv_it_always_did():
    from crr.core import new_session
    assert new_session.launch_argv(_SID, "/home/u/proj", remote_control=False) == [
        "claude", "--session-id", _SID]
    assert new_session.launch_argv(_SID, "/home/u/proj", remote_control=True,
                                   prompt="fix it") == [
        "claude", "--session-id", _SID, "--remote-control", "proj", "fix it"]
