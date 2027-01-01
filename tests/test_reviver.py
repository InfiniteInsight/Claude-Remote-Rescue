"""Reviver tests — revive crashed claude sessions into detached tmux.

Pure core driven by fakes (a fake tmux spawner, fake boot/probe, a real
JournalStore on a tmpdir). The behaviors that matter:

- Revival is gated on a LIVE session check (list_sessions), not on the
  persisted tmux_session field — so a reboot (fresh tmux server, name
  gone) re-revives instead of being blocked by a stale flag.
- The give-up guard is the safety valve for that gate: a session that
  keeps dying accrues strikes and is abandoned past the limit; a session
  observed alive resets to zero, so only *persistent* failures count.
- The revival command is word-form argv ([lesson: word-form exec]).
"""

import pytest

from crr.core import contracts
from crr.core.archive import ArchiveStore
from crr.core.journal import JournalStore, new_entry
from crr.core.flags import FlagStore
from crr.core.reviver import (
    ended_by_exit,
    owns_a_process,
    attach_argv,
    exit_hook_argv,
    resolved_session_name,
    revival_argv,
    revive_crashed,
    session_name,
)

_ENTRY_BOOT = "entry-boot-0000"
_NOW = "2026-07-24T00:00:00Z"


def _claude(sid="8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d", skip_permissions=False):
    return {"session_id": sid, "sid_source": "injected", "started": _NOW,
            "skip_permissions": skip_permissions}


def _seed(store, pid, *, boot=_ENTRY_BOOT, claude=None, tmux_session=None, strikes=0,
          tx_stamp=None, revived_at=None):
    store.write(new_entry(
        pid=pid, cwd=f"/home/u/p{pid}", host="tmux", shell="zsh",
        boot_id=boot, now=_NOW, claude=claude, tmux_session=tmux_session,
        revive_strikes=strikes, revived_tx_mtime=tx_stamp, revived_at=revived_at,
    ))


class FakeBoot:
    # current() never equals _ENTRY_BOOT, so seeded entries classify crashed.
    def current(self):
        return "current-boot-9999"


class FakeProbe:
    def is_alive(self, pid):
        return True

    def has_controlling_tty(self, pid):
        return True


class FakeTmux:
    def __init__(self, live=()):
        # live=None means "liveness is unknown" (F16 tri-state) — distinct
        # from live=() (genuinely no live sessions).
        self._live = None if live is None else set(live)
        self.created = []  # list of (name, cwd, argv)

    def list_sessions(self):
        return None if self._live is None else set(self._live)

    def new_detached_session(self, name, cwd, argv):
        if self._live is None:
            raise AssertionError("must not spawn while tmux liveness is unknown")
        self.created.append((name, cwd, list(argv)))
        self._live.add(name)

    def session_pid(self, name):
        # Unknown unless a test says otherwise (see _PidTmux) — matching the
        # adapter's "never guess a pid to re-key onto" contract.
        return None


def _run(entries_store, tmux, max_strikes=3, archive=None, remote_control_enabled=True,
         transcripts=None, attached=None, running_sids=None, exits=None):
    scan = entries_store.scan()
    return revive_crashed(
        scan.entries, FakeBoot(), FakeProbe(), tmux, entries_store,
        archive if archive is not None else ArchiveStore(entries_store._state_dir),
        max_strikes=max_strikes, now=_NOW,
        remote_control_enabled=remote_control_enabled,
        transcripts=transcripts, attached=attached, running_sids=running_sids,
        exits=exits,
    )


def test_attach_argv_is_word_form_tmux_attach():
    # A visible tab attaches to the detached session by name — word-form,
    # never a shell string (the name is crr-<8hex>, metacharacter-free).
    assert attach_argv("crr-8a1b2c3d") == ["tmux", "attach", "-t", "crr-8a1b2c3d"]


# --- Remote Control on revival (a revived session must stay phone-reachable) --

from crr.core.reviver import remote_control_flag_argv, remote_control_name


def test_remote_control_name_sanitizes_the_cwd_basename():
    # Spaces, parens, and punctuation collapse to single dashes; the token
    # is otherwise letters/digits/dash/underscore only.
    assert remote_control_name("/home/u/my project (v2)!") == "my-project-v2"


def test_remote_control_name_keeps_safe_characters_untouched():
    assert remote_control_name("/home/u/My_Project-2") == "My_Project-2"


def test_remote_control_name_falls_back_to_crr_for_empty_or_odd_cwd():
    assert remote_control_name("") == "crr"
    assert remote_control_name("/") == "crr"
    assert remote_control_name("///") == "crr"
    assert remote_control_name("/home/u/!!!") == "crr"


def test_remote_control_name_is_capped_at_forty_chars():
    long_dir = "x" * 500
    name = remote_control_name(f"/home/u/{long_dir}")
    assert len(name) <= 40


def test_remote_control_flag_argv_always_carries_an_explicit_name():
    # THE HAZARD: --remote-control takes an OPTIONAL value, so anything
    # bare risks swallowing whatever follows as the session name. An
    # explicit name is unambiguous regardless of what follows it.
    argv = remote_control_flag_argv("/home/u/proj")
    assert argv == ["--remote-control", "proj"]
    assert argv[1] and not argv[1].startswith("-")


def test_revival_argv_includes_remote_control_with_a_derived_name():
    entry = {"claude": _claude(), "cwd": "/home/u/my-proj"}
    argv = revival_argv(entry, remote_control=True)
    assert argv == ["claude", "--resume", _claude()["session_id"], "--remote-control", "my-proj"]


def test_revival_argv_omits_remote_control_when_disabled():
    entry = {"claude": _claude(), "cwd": "/home/u/my-proj"}
    argv = revival_argv(entry, remote_control=False)
    assert argv == ["claude", "--resume", _claude()["session_id"]]


def test_revival_argv_places_remote_control_last_so_nothing_follows_the_name():
    # Nothing can be swallowed as the name when the name is the final argv
    # element — this holds regardless of the sanitizer's output.
    entry = {"claude": _claude(), "cwd": "/home/u/my-proj"}
    argv = revival_argv(entry, remote_control=True)
    assert argv[-2] == "--remote-control"
    assert argv[-1] == "my-proj"


def test_revival_argv_includes_skip_permissions_when_set():
    entry = {"claude": _claude(skip_permissions=True), "cwd": "/home/u/proj"}
    argv = revival_argv(entry, remote_control=False)
    assert argv == ["claude", "--resume", _claude()["session_id"],
                    "--dangerously-skip-permissions"]


def test_revival_argv_omits_skip_permissions_when_false():
    entry = {"claude": _claude(skip_permissions=False), "cwd": "/home/u/proj"}
    argv = revival_argv(entry, remote_control=False)
    assert "--dangerously-skip-permissions" not in argv


def test_revival_argv_omits_skip_permissions_for_v1_entry():
    claude_v1 = {"session_id": "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d",
                 "sid_source": "injected", "started": _NOW}
    entry = {"claude": claude_v1, "cwd": "/home/u/proj"}
    argv = revival_argv(entry, remote_control=False)
    assert "--dangerously-skip-permissions" not in argv


def test_revival_argv_skip_permissions_before_remote_control():
    entry = {"claude": _claude(skip_permissions=True), "cwd": "/home/u/proj"}
    argv = revival_argv(entry, remote_control=True)
    dsp_idx = argv.index("--dangerously-skip-permissions")
    rc_idx = argv.index("--remote-control")
    assert dsp_idx < rc_idx


# --- exit_hook_argv: clean /exit deregisters a tmux-parked session [/exit revival 2026-08-24] ---

def test_exit_hook_argv_wraps_launch_to_deregister_on_clean_exit():
    argv = exit_hook_argv(
        ["claude", "--resume", "SID", "--remote-control", "p42"], "/usr/bin/crr"
    )
    # sh runs the script; claude's args become "$@" (positional), never
    # interpolated into the script text.
    assert argv == [
        "sh", "-c",
        'set -m; claude "$@"; test $? -eq 0 && /usr/bin/crr deregister --pid $$ --reason closed',
        "sh", "--resume", "SID", "--remote-control", "p42",
    ]


def test_exit_hook_argv_gives_claude_its_own_process_group():
    # Autokick matches Claude Code's state-file pid against claude's process
    # GROUP; a claude sharing the wrapper's group is never matched, so a
    # revived session's dropped Remote Control was never seen (live: every
    # parked session read "unknown"). `set -m` turns on job control, so sh
    # runs claude as its own foreground job group. Proven against real
    # processes in test_adapters.py.
    argv = exit_hook_argv(["claude", "--resume", "SID"], "/usr/bin/crr")
    assert argv[2].startswith("set -m; ")


def test_exit_hook_argv_keeps_claude_args_out_of_the_script_text():
    # The script text is fixed; nothing from claude's args (a sid, a cwd, a
    # remote-control name) can smuggle a shell metacharacter into it.
    weird = ["claude", "--resume", "a;b`c$(d)", "--remote-control", "x y"]
    argv = exit_hook_argv(weird, "/usr/bin/crr")
    script = argv[2]
    assert "a;b" not in script and "x y" not in script
    # They ride through as literal positional args instead.
    assert argv[3:] == ["sh", "--resume", "a;b`c$(d)", "--remote-control", "x y"]


def test_exit_hook_argv_quotes_a_crr_bin_with_spaces():
    argv = exit_hook_argv(["claude", "--resume", "SID"], "/opt/my crr/crr")
    assert "'/opt/my crr/crr' deregister --pid $$ --reason closed" in argv[2]


def test_revive_crashed_wraps_the_spawn_with_the_exit_hook(tmp_path):
    store = JournalStore(tmp_path)
    _seed(store, 42, claude=_claude())
    tmux = FakeTmux()
    scan = store.scan()
    revive_crashed(
        scan.entries, FakeBoot(), FakeProbe(), tmux, store, ArchiveStore(tmp_path),
        max_strikes=3, now=_NOW, remote_control_enabled=True, crr_bin="/usr/bin/crr",
    )
    name = session_name({"claude": _claude()})
    assert tmux.created == [(
        name, "/home/u/p42",
        ["sh", "-c",
         'set -m; claude "$@"; test $? -eq 0 && /usr/bin/crr deregister --pid $$ --reason closed',
         "sh", "--resume", _claude()["session_id"], "--remote-control", "p42"],
    )]


def test_revive_crashed_spawns_bare_claude_without_a_crr_bin(tmp_path):
    # Back-compat: no crr_bin -> the pre-fix bare command (degrades to
    # "revive again", never a broken script).
    store = JournalStore(tmp_path)
    _seed(store, 42, claude=_claude())
    tmux = FakeTmux()
    _run(store, tmux)  # _run passes no crr_bin
    assert tmux.created[0][2][0] == "claude"


def test_crashed_claude_session_is_revived(tmp_path):
    store = JournalStore(tmp_path)
    _seed(store, 42, claude=_claude())
    tmux = FakeTmux()
    outcome = _run(store, tmux)

    assert outcome.revived == [42]
    name = session_name({"claude": _claude()})
    assert tmux.created == [(
        name, "/home/u/p42",
        ["claude", "--resume", _claude()["session_id"], "--remote-control", "p42"],
    )]
    entry = store.read(42)
    assert entry["tmux_session"] == name
    assert entry["revive_strikes"] == 1


def test_revive_crashed_omits_remote_control_when_disabled(tmp_path):
    store = JournalStore(tmp_path)
    _seed(store, 42, claude=_claude())
    tmux = FakeTmux()
    _run(store, tmux, remote_control_enabled=False)

    assert tmux.created == [(
        session_name({"claude": _claude()}), "/home/u/p42",
        ["claude", "--resume", _claude()["session_id"]],
    )]


def test_non_crashed_entries_are_left_alone(tmp_path):
    # Same-boot entry classifies live (probe alive+tty) -> not a candidate.
    store = JournalStore(tmp_path)
    store.write(new_entry(
        pid=7, cwd="/x", host="tmux", shell="zsh",
        boot_id="current-boot-9999", now=_NOW, claude=_claude(),
    ))
    tmux = FakeTmux()
    outcome = _run(store, tmux)
    assert outcome.revived == []
    assert tmux.created == []


def test_claude_less_crashed_shell_is_not_revived(tmp_path):
    store = JournalStore(tmp_path)
    _seed(store, 42, claude=None)  # crashed shell, nothing to resume
    tmux = FakeTmux()
    outcome = _run(store, tmux)
    assert outcome.revived == []
    assert tmux.created == []


def test_live_session_resets_strikes_and_does_not_respawn(tmp_path):
    store = JournalStore(tmp_path)
    name = session_name({"claude": _claude()})
    _seed(store, 42, claude=_claude(), tmux_session=name, strikes=2)
    tmux = FakeTmux(live={name})  # revival is up and running
    outcome = _run(store, tmux)

    assert outcome.revived == []
    assert outcome.reset == [42]
    assert tmux.created == []
    assert store.read(42)["revive_strikes"] == 0  # success clears the strikes


def test_reboot_gone_session_is_re_revived_despite_persisted_field(tmp_path):
    # The reboot case: tmux_session persisted but the server (and its
    # sessions) died. Gate on live sessions, so this re-revives.
    store = JournalStore(tmp_path)
    name = session_name({"claude": _claude()})
    _seed(store, 42, claude=_claude(), tmux_session=name, strikes=0)
    tmux = FakeTmux(live=set())  # no live sessions after reboot
    outcome = _run(store, tmux)
    assert outcome.revived == [42]
    assert store.read(42)["revive_strikes"] == 1


def test_persistent_failure_gives_up_to_the_archive(tmp_path):
    store = JournalStore(tmp_path)
    archive = ArchiveStore(tmp_path)
    _seed(store, 42, claude=_claude(), strikes=3)  # already at max
    tmux = FakeTmux(live=set())
    outcome = _run(store, tmux, max_strikes=3, archive=archive)

    assert outcome.revived == []
    assert outcome.gave_up == [42]
    assert tmux.created == []
    # Give-up is terminal: dropped from active, preserved in the archive so
    # it stops re-reporting but isn't lost.
    with pytest.raises(KeyError):
        store.read(42)
    rec = archive.read(_claude()["session_id"])
    assert rec["reason"] == "gave-up"


def test_one_below_limit_still_revives(tmp_path):
    store = JournalStore(tmp_path)
    _seed(store, 42, claude=_claude(), strikes=2)
    tmux = FakeTmux(live=set())
    outcome = _run(store, tmux, max_strikes=3)
    assert outcome.revived == [42]
    assert store.read(42)["revive_strikes"] == 3


# --- reviving from the archive (reboot-recovery after pid reuse) ----------

def _archived_entry(store_dir, pid=99, strikes=0):
    # An entry preserved in the archive (as register-safety would do).
    entry = new_entry(
        pid=pid, cwd=f"/home/u/p{pid}", host="tmux", shell="zsh",
        boot_id=_ENTRY_BOOT, now=_NOW, claude=_claude(), revive_strikes=strikes,
    )
    archive = ArchiveStore(store_dir)
    archive.archive(entry, "superseded-on-register", _NOW)
    return archive


def test_archived_session_with_no_live_tmux_is_revived(tmp_path):
    store = JournalStore(tmp_path)
    archive = _archived_entry(tmp_path)
    tmux = FakeTmux(live=set())
    outcome = _run(store, tmux, archive=archive)

    assert outcome.revived == [99]
    name = session_name({"claude": _claude()})
    assert tmux.created and tmux.created[0][0] == name
    journaled = store.read(99)
    assert journaled["revive_strikes"] == 1  # strike tracked in the journal
    with pytest.raises(KeyError):
        archive.read(_claude()["session_id"])  # removed from archive


def test_revived_archive_entry_is_journaled_and_removed_from_archive(tmp_path):
    """A revived archive entry must be re-journaled so rescued_sessions()
    can find it and ops.reopen() can read it. The archive record must be
    removed to avoid duplicates."""
    store = JournalStore(tmp_path)
    archive = _archived_entry(tmp_path)
    tmux = FakeTmux(live=set())
    outcome = _run(store, tmux, archive=archive)

    assert outcome.revived == [99]
    # The entry must now be in the journal (at pid 99, since session_pid
    # returns None so _rekey_onto_live_pid doesn't move it).
    journaled = store.read(99)
    assert journaled["claude"]["session_id"] == _claude()["session_id"]
    assert journaled["revive_strikes"] == 1
    # The archive record must be gone.
    sid = _claude()["session_id"]
    with pytest.raises(KeyError):
        archive.read(sid)


def test_reset_archive_entry_is_journaled_and_removed_from_archive(tmp_path):
    """An archive entry whose tmux session is already live (reset) must also
    be re-journaled so the rescue prompt can find it."""
    store = JournalStore(tmp_path)
    sid = _claude()["session_id"]
    name = session_name({"claude": _claude()})
    entry = new_entry(
        pid=99, cwd="/home/u/p99", host="tmux", shell="zsh",
        boot_id=_ENTRY_BOOT, now=_NOW, claude=_claude(),
    )
    archive = ArchiveStore(tmp_path)
    archive.archive(entry, "superseded-on-register", _NOW)
    tmux = FakeTmux(live={name})
    outcome = _run(store, tmux, archive=archive)

    assert 99 in outcome.reset
    journaled = store.read(99)
    assert journaled["tmux_session"] == name
    with pytest.raises(KeyError):
        archive.read(sid)


def test_revive_archive_does_not_clobber_a_live_entry_at_the_archived_pid(tmp_path):
    """superseded-on-register ⟺ the new shell reused the exact pid.
    Register archives the old claude entry and writes a fresh claude-less
    entry at the same pid. The reviver must not overwrite that live entry
    when re-journaling the archived session."""
    store = JournalStore(tmp_path)
    _seed(store, 99, claude=None)  # fresh claude-less shell reused pid 99
    archive = _archived_entry(tmp_path, pid=99)
    tmux = _PidTmux(live=set(), pane_pid=7000)
    outcome = _run(store, tmux, archive=archive)

    assert outcome.revived == [99]
    assert store.read(99)["claude"] is None  # live shell entry must survive
    journaled = store.read(7000)
    assert journaled["claude"]["session_id"] == _claude()["session_id"]


def test_reset_archive_does_not_clobber_a_live_entry_at_the_archived_pid(tmp_path):
    """Same clobber guard for the reset path through the archive loop."""
    store = JournalStore(tmp_path)
    _seed(store, 99, claude=None)  # fresh shell at pid 99
    name = session_name({"claude": _claude()})
    entry = new_entry(
        pid=99, cwd="/home/u/p99", host="tmux", shell="zsh",
        boot_id=_ENTRY_BOOT, now=_NOW, claude=_claude(),
    )
    archive = ArchiveStore(tmp_path)
    archive.archive(entry, "superseded-on-register", _NOW)
    tmux = _PidTmux(live={name}, pane_pid=7000)
    outcome = _run(store, tmux, archive=archive)

    assert 99 in outcome.reset
    assert store.read(99)["claude"] is None  # live shell entry must survive
    journaled = store.read(7000)
    assert journaled["claude"]["session_id"] == _claude()["session_id"]


def test_archived_session_gives_up_in_place_past_limit(tmp_path):
    store = JournalStore(tmp_path)
    archive = _archived_entry(tmp_path, strikes=3)
    tmux = FakeTmux(live=set())
    outcome = _run(store, tmux, max_strikes=3, archive=archive)

    assert outcome.gave_up == [99]
    assert tmux.created == []
    assert archive.read(_claude()["session_id"])["reason"] == "gave-up"  # terminal


# --- an archive revival that cannot be journaled (#101 follow-up) ---------
#
# #101 moved a revived archive record into the journal, which is where its
# strike is now written. But the move is refused when the pane pid is unknown
# AND the archived pid is taken by another shell — which is what
# superseded-on-register MEANS: the shell that superseded it sits on that
# pid. The refusal used to write nothing at all, so the record stayed exactly
# as it was and the next pass revived it again at the same strike count,
# forever: the give-up guard never engaged.

class _DiesAtOnceTmux:
    """A tmux whose sessions never come up: nothing is ever live, and the
    pane pid is never known."""

    def __init__(self):
        self.created = []

    def list_sessions(self):
        return set()

    def new_detached_session(self, name, cwd, argv):
        self.created.append((name, cwd, list(argv)))

    def session_pid(self, name):
        return None


def test_archive_revival_that_cannot_be_journaled_still_counts_its_strike(tmp_path):
    store = JournalStore(tmp_path)
    _seed(store, 99, boot=FakeBoot().current(), claude=None)  # the superseding shell
    archive = _archived_entry(tmp_path, pid=99)
    sid = _claude()["session_id"]
    tmux = _DiesAtOnceTmux()

    outcome = _run(store, tmux, max_strikes=3, archive=archive)

    assert outcome.revived == [99]
    record = archive.read(sid)
    assert record["reason"] == "superseded-on-register"  # still a candidate
    assert record["entry"]["revive_strikes"] == 1
    assert record["entry"]["tmux_session"] == session_name({"claude": _claude()})
    assert store.read(99)["claude"] is None  # the bystander shell is untouched


def test_archive_revival_that_cannot_be_journaled_gives_up_at_the_cap(tmp_path):
    store = JournalStore(tmp_path)
    _seed(store, 99, boot=FakeBoot().current(), claude=None)
    archive = _archived_entry(tmp_path, pid=99)
    tmux = _DiesAtOnceTmux()

    outcomes = [_run(store, tmux, max_strikes=3, archive=archive) for _ in range(6)]

    assert len(tmux.created) == 3, "revived past the strike cap"
    assert outcomes[3].gave_up == [99]
    assert archive.read(_claude()["session_id"])["reason"] == "gave-up"
    assert store.read(99)["claude"] is None


def test_archive_reset_that_cannot_be_journaled_clears_strikes_in_place(tmp_path):
    # Seen alive and healthy, but there is no slot to journal it in: the
    # cleared strikes must still land somewhere, or the next death counts
    # from a stale total.
    store = JournalStore(tmp_path)
    _seed(store, 99, boot=FakeBoot().current(), claude=None)
    archive = _archived_entry(tmp_path, pid=99, strikes=2)
    name = session_name({"claude": _claude()})
    tmux = FakeTmux(live={name})  # pane pid unknown

    outcome = _run(store, tmux, archive=archive)

    assert 99 in outcome.reset
    record = archive.read(_claude()["session_id"])
    assert record["entry"]["revive_strikes"] == 0
    assert record["entry"]["tmux_session"] == name
    assert store.read(99)["claude"] is None


def test_archive_record_held_alive_is_still_journaled(tmp_path):
    # "hold" means the strikes are kept, not that the conversation stays
    # hidden: a session alive in tmux with only an archive record has no
    # card and no rescue prompt (#101). Journal it as it is.
    store = JournalStore(tmp_path)
    _seed(store, 99, boot=FakeBoot().current(), claude=None)
    sid = _claude()["session_id"]
    name = session_name({"claude": _claude()})
    entry = new_entry(
        pid=99, cwd="/home/u/p99", host="tmux", shell="zsh",
        boot_id=_ENTRY_BOOT, now=_NOW, claude=_claude(), tmux_session=name,
        revive_strikes=2, revived_tx_mtime=100.0,
    )
    archive = ArchiveStore(tmp_path)
    archive.archive(entry, "superseded-on-register", _NOW)
    tmux = _PidTmux(live={name}, pane_pid=7000)
    tx = FakeTranscripts({sid: TranscriptProbe(True, 100.0)})  # alive, no progress

    outcome = _run(store, tmux, archive=archive, transcripts=tx)

    assert outcome.reset == []  # held: nothing was cleared
    journaled = store.read(7000)
    assert journaled["claude"]["session_id"] == sid
    assert journaled["revive_strikes"] == 2  # kept
    with pytest.raises(KeyError):
        archive.read(sid)
    assert store.read(99)["claude"] is None


def test_archive_record_held_alive_with_no_slot_is_left_untouched(tmp_path):
    store = JournalStore(tmp_path)
    _seed(store, 99, boot=FakeBoot().current(), claude=None)
    sid = _claude()["session_id"]
    name = session_name({"claude": _claude()})
    entry = new_entry(
        pid=99, cwd="/home/u/p99", host="tmux", shell="zsh",
        boot_id=_ENTRY_BOOT, now=_NOW, claude=_claude(), tmux_session=name,
        revive_strikes=2, revived_tx_mtime=100.0,
    )
    archive = ArchiveStore(tmp_path)
    before = archive.archive(entry, "superseded-on-register", _NOW)
    tmux = FakeTmux(live={name})  # pane pid unknown
    tx = FakeTranscripts({sid: TranscriptProbe(True, 100.0)})

    _run(store, tmux, archive=archive, transcripts=tx)

    assert archive.read(sid) == before
    assert store.read(99)["claude"] is None


def test_duplicate_sids_spawn_one_session_not_two(tmp_path):
    # Two entries journal the same sid (the documented 2026-07-21 case).
    # They collapse to one crr-<sid8> name; the reviver must spawn it once,
    # not try to create an already-created session (which real tmux rejects
    # and would abort the whole pass).
    store = JournalStore(tmp_path)
    _seed(store, 1, claude=_claude())
    _seed(store, 2, claude=_claude())  # same sid
    tmux = FakeTmux(live=set())
    outcome = _run(store, tmux)

    assert len(tmux.created) == 1  # spawned once, not twice
    assert 1 in outcome.revived
    assert 2 in outcome.reset  # second sees the just-spawned session as live


def test_gave_up_archive_record_is_not_re_revived(tmp_path):
    store = JournalStore(tmp_path)
    archive = ArchiveStore(tmp_path)
    entry = new_entry(
        pid=99, cwd="/x", host="tmux", shell="zsh",
        boot_id=_ENTRY_BOOT, now=_NOW, claude=_claude(),
    )
    archive.archive(entry, "gave-up", _NOW)  # already terminal
    tmux = FakeTmux(live=set())
    outcome = _run(store, tmux, archive=archive)
    assert outcome.revived == []
    assert tmux.created == []


def test_detmuxed_archive_record_is_not_re_revived(tmp_path):
    # A detmuxed record is also terminal: the user took manual ownership by
    # attaching a tab. Once that tab closes (claude exits, the tmux session
    # ends), the name drops out of `live` — without this skip, the archive
    # loop's fallthrough to 'revive' would spawn a fresh detached session
    # and `claude --resume` the very conversation the user just closed,
    # exactly the resurrection ops.detmux's delist is meant to prevent.
    store = JournalStore(tmp_path)
    archive = ArchiveStore(tmp_path)
    entry = new_entry(
        pid=99, cwd="/x", host="tmux", shell="zsh",
        boot_id=_ENTRY_BOOT, now=_NOW, claude=_claude(), tmux_session="crr-8a1b2c3d",
    )
    archive.archive(entry, "detmuxed", _NOW)  # already terminal
    tmux = FakeTmux(live=set())  # the attached tab's tmux session is gone
    outcome = _run(store, tmux, archive=archive)
    assert outcome.revived == []
    assert tmux.created == []


def test_closed_archive_record_is_not_re_revived(tmp_path):
    # A tmux-parked session the user ended with /exit is archived "closed" by
    # the reviver's exit-hook wrapper (`crr deregister --reason closed`, [/exit revival 2026-08-24]).
    # "closed" is terminal: the archive loop must skip it, or the very next
    # revive pass would `claude --resume` the conversation the user just
    # deliberately ended — the whole bug this fix closes.
    store = JournalStore(tmp_path)
    archive = ArchiveStore(tmp_path)
    entry = new_entry(
        pid=99, cwd="/x", host="tmux", shell="zsh",
        boot_id=_ENTRY_BOOT, now=_NOW, claude=_claude(), tmux_session="crr-8a1b2c3d",
    )
    archive.archive(entry, "closed", _NOW)  # already terminal
    tmux = FakeTmux(live=set())  # the pane's tmux session is gone
    outcome = _run(store, tmux, archive=archive)
    assert outcome.revived == []
    assert tmux.created == []


def test_untracked_archive_record_is_not_re_revived(tmp_path):
    # Terminology change: detmux -> untrack; ops.detmux now archives with
    # reason "untracked" rather than "detmuxed". Same terminal skip as
    # test_detmuxed_archive_record_is_not_re_revived above, exercised
    # against the current (not the deprecated) reason spelling.
    store = JournalStore(tmp_path)
    archive = ArchiveStore(tmp_path)
    entry = new_entry(
        pid=99, cwd="/x", host="tmux", shell="zsh",
        boot_id=_ENTRY_BOOT, now=_NOW, claude=_claude(), tmux_session="crr-8a1b2c3d",
    )
    archive.archive(entry, "untracked", _NOW)  # already terminal
    tmux = FakeTmux(live=set())  # the attached tab's tmux session is gone
    outcome = _run(store, tmux, archive=archive)
    assert outcome.revived == []
    assert tmux.created == []


def test_untmuxed_archive_record_is_not_re_revived(tmp_path):
    # [user request 2026-07-31] An untmuxed record is also terminal: the
    # user took manual ownership of a bare `claude --resume` in a visible
    # tab, with no crr-managed wrapper left behind. Without this skip, the
    # archive loop's fallthrough to 'revive' would spawn a fresh detached
    # tmux session for a conversation the user deliberately took out of
    # tmux — exactly the resurrection ops.untmux's delist is meant to
    # prevent, and it would make its "crr no longer manages it" message a
    # lie.
    store = JournalStore(tmp_path)
    archive = ArchiveStore(tmp_path)
    entry = new_entry(
        pid=99, cwd="/x", host="tmux", shell="zsh",
        boot_id=_ENTRY_BOOT, now=_NOW, claude=_claude(), tmux_session="crr-8a1b2c3d",
    )
    archive.archive(entry, "untmuxed", _NOW)  # already terminal
    tmux = FakeTmux(live=set())  # the killed tmux session is gone
    outcome = _run(store, tmux, archive=archive)
    assert outcome.revived == []
    assert tmux.created == []


def test_ghost_restored_archive_records_are_revival_candidates(tmp_path):
    # [user request 2026-07-30] ops.reopen's GHOST branch preserves a ghost
    # card's conversation to the archive as "ghost-restored" *before*
    # attempting the spawn — a spawn failure there must not strand the
    # conversation: the watchdog's next revive pass has to pick it up. The
    # skip tuple stays (gave-up, detmuxed, untracked, untmuxed, dismissed);
    # ghost-restored is not in it.
    store = JournalStore(tmp_path)
    archive = ArchiveStore(tmp_path)
    entry = new_entry(
        pid=99, cwd="/x", host="tmux", shell="zsh",
        boot_id=_ENTRY_BOOT, now=_NOW, claude=_claude(), tmux_session="crr-8a1b2c3d",
    )
    archive.archive(entry, "ghost-restored", _NOW)
    tmux = FakeTmux(live=set())  # the tmux spawn never landed
    outcome = _run(store, tmux, archive=archive)
    assert outcome.revived == [99]
    assert tmux.created and tmux.created[0][0] == "crr-8a1b2c3d"
    journaled = store.read(99)
    assert journaled["claude"]["session_id"] == _claude()["session_id"]
    with pytest.raises(KeyError):
        archive.read(_claude()["session_id"])  # re-journaled, removed from archive


def test_shell_exited_archive_record_is_revived(tmp_path):
    # #99: shell-exited means the shell died (SIGHUP) but claude may still be
    # alive or resumable — deregister now archives instead of hard-deleting.
    # The reviver must treat it as a revival candidate, not a terminal reason.
    store = JournalStore(tmp_path)
    archive = ArchiveStore(tmp_path)
    entry = new_entry(
        pid=99, cwd="/x", host="tmux", shell="zsh",
        boot_id=_ENTRY_BOOT, now=_NOW, claude=_claude(),
    )
    archive.archive(entry, "shell-exited", _NOW)
    tmux = FakeTmux(live=set())
    outcome = _run(store, tmux, archive=archive)
    assert outcome.revived == [99]
    assert tmux.created and tmux.created[0][0] == session_name({"claude": _claude()})


def test_dismissed_archive_record_is_not_re_revived(tmp_path):
    # [bug 2026-07-29] ops.dismiss archives with reason "dismissed" — the
    # user's explicit "clean up without restoring". Without this skip, the
    # archive loop's fallthrough to 'revive' would resurrect the very
    # conversation the user just dismissed, un-doing their choice.
    store = JournalStore(tmp_path)
    archive = ArchiveStore(tmp_path)
    entry = new_entry(
        pid=99, cwd="/x", host="tmux", shell="zsh",
        boot_id=_ENTRY_BOOT, now=_NOW, claude=_claude(),
    )
    archive.archive(entry, "dismissed", _NOW)  # already terminal
    tmux = FakeTmux(live=set())
    outcome = _run(store, tmux, archive=archive)
    assert outcome.revived == []
    assert tmux.created == []


# --- F16: tri-state tmux liveness — never act on "can't tell" ------------

def test_revive_skips_the_entire_pass_when_tmux_liveness_is_unknown(tmp_path):
    # spine (null-result expressibility): an unconfirmed "not live" must
    # never accumulate a strike or trigger a give-up archive against a
    # session that may in fact still be running. A transient tmux query
    # failure must be indistinguishable in effect from "revive wasn't
    # called this pass", not from "confirmed nothing to do".
    store = JournalStore(tmp_path)
    _seed(store, 42, claude=_claude())  # would ordinarily be revived
    outcome = _run(store, FakeTmux(live=None))
    assert outcome == ([], [], [], True, [], {}, [], [], [])
    assert outcome.skipped is True
    entry = store.read(42)
    assert entry["revive_strikes"] == 0          # no strike accrued
    assert entry["tmux_session"] is None          # untouched


def test_revive_skips_archived_candidates_too_when_tmux_liveness_is_unknown(tmp_path):
    store = JournalStore(tmp_path)
    archive = ArchiveStore(tmp_path)
    entry = new_entry(
        pid=99, cwd="/x", host="tmux", shell="zsh",
        boot_id=_ENTRY_BOOT, now=_NOW, claude=_claude(),
    )
    archive.archive(entry, "superseded-on-register", _NOW)  # a revival candidate
    outcome = _run(store, FakeTmux(live=None), archive=archive)
    assert outcome == ([], [], [], True, [], {}, [], [], [])
    assert outcome.skipped is True
    assert archive.read(_claude()["session_id"])["reason"] == "superseded-on-register"  # untouched


# --- session naming: the full sid is the identity (#51) -------------------
#
# `crr-<sid8>` used an 8-char DISPLAY abbreviation as crr's identity for a
# parked conversation. Two sids sharing those 8 chars collided, and Reopen
# then attached the user to the wrong conversation while reporting success.

_SID_A = "8a1b2c3d-1111-4a6b-8c7d-9e0f1a2b3c4d"
_SID_B = "8a1b2c3d-2222-4a6b-8c7d-9e0f1a2b3c4d"


def test_session_name_uses_the_whole_session_id():
    assert session_name({"claude": _claude(_SID_A)}) == f"crr-{_SID_A}"


def test_session_names_differ_for_sids_sharing_eight_characters():
    assert _SID_A[:8] == _SID_B[:8]  # the collision precondition
    assert session_name({"claude": _claude(_SID_A)}) != session_name({"claude": _claude(_SID_B)})


def test_resolved_name_prefers_a_name_already_recorded():
    # Migration: a conversation already parked under a legacy crr-<sid8>
    # must keep answering to that name. Recomputing it would make the
    # reviver think the session is gone and start a SECOND claude --resume
    # on the same conversation (the #48 hazard).
    entry = {"claude": _claude(_SID_A), "tmux_session": "crr-8a1b2c3d"}
    assert resolved_session_name(entry) == "crr-8a1b2c3d"


def test_resolved_name_computes_when_nothing_is_recorded():
    for recorded in (None, ""):
        entry = {"claude": _claude(_SID_A), "tmux_session": recorded}
        assert resolved_session_name(entry) == f"crr-{_SID_A}"


def test_revive_does_not_duplicate_a_legacy_named_session(tmp_path):
    # The live session is parked under the OLD short name. The reviver must
    # recognise it and reset strikes, not spawn a second one.
    store = JournalStore(tmp_path)
    _seed(store, 42, claude=_claude(_SID_A), tmux_session="crr-8a1b2c3d", strikes=2)
    tmux = FakeTmux(live={"crr-8a1b2c3d"})
    outcome = _run(store, tmux)
    assert tmux.created == [], "spawned a duplicate for an already-parked legacy session"
    assert outcome.revived == []
    assert outcome.reset == [42]


# --- revived sessions land in the journal under their live pid (#58) ------
#
# The reviver spawns `tmux new-session -- claude ...`, so the claude runs
# with no shim between it and tmux and never calls `crr register`. Every
# revived conversation was therefore invisible to crr: the only entry stayed
# keyed to the long-dead shell pid, so the card read "crashed" and offered
# no Kick while the conversation was alive and well.

class _PidTmux(FakeTmux):
    """FakeTmux that also reports a pane pid, like the real adapter."""

    def __init__(self, live=(), pane_pid=2016):
        super().__init__(live)
        self._pane_pid = pane_pid

    def session_pid(self, name):
        return self._pane_pid


def test_revival_rekeys_the_entry_onto_the_live_claude_pid(tmp_path):
    store = JournalStore(tmp_path)
    _seed(store, 1311532, claude=_claude())
    tmux = _PidTmux(pane_pid=2016)
    _run(store, tmux)

    assert store.read(2016), "the live conversation has no card"
    with pytest.raises(KeyError):
        store.read(1311532)  # the dead shell pid is not a second card


def test_rekeyed_entry_carries_the_CURRENT_boot_so_it_classifies_live(tmp_path):
    # classify() short-circuits to CRASHED on a boot mismatch WITHOUT
    # consulting the pid, so keeping the old boot id would leave the card
    # crashed no matter how alive the process is.
    store = JournalStore(tmp_path)
    _seed(store, 1311532, claude=_claude())
    _run(store, _PidTmux(pane_pid=2016))
    assert store.read(2016)["boot_id"] == FakeBoot().current()


def test_an_already_parked_session_is_adopted_on_the_next_pass(tmp_path):
    # The five conversations already parked on the reporting host must not
    # stay invisible until something re-revives them.
    store = JournalStore(tmp_path)
    name = session_name({"claude": _claude()})
    _seed(store, 1311532, claude=_claude(), tmux_session=name)
    tmux = _PidTmux(live={name}, pane_pid=2016)
    _run(store, tmux)

    assert tmux.created == []          # already live: nothing respawned
    assert store.read(2016)
    with pytest.raises(KeyError):
        store.read(1311532)


def test_rekey_refuses_to_clobber_a_slot_owned_by_a_different_session(tmp_path):
    # Same discipline as adopt/retrack: a silent overwrite would destroy
    # another conversation's revival data.
    store = JournalStore(tmp_path)
    _seed(store, 1311532, claude=_claude(_SID_A))
    _seed(store, 2016, claude=_claude(_SID_B))   # the pane pid is taken
    _run(store, _PidTmux(pane_pid=2016))

    assert store.read(2016)["claude"]["session_id"] == _SID_B  # untouched
    assert store.read(1311532)                                  # original kept


def test_rekey_is_skipped_when_the_pane_pid_is_unknown(tmp_path):
    # None means "could not determine" — never guess a pid to re-key onto.
    store = JournalStore(tmp_path)
    _seed(store, 1311532, claude=_claude())
    _run(store, _PidTmux(pane_pid=None))
    assert store.read(1311532)  # left exactly as it was


# --- Close must stick for a parked session (#58) --------------------------
#
# Close arms a close flag that the SHIM's repair loop consumes; the shim then
# deregisters, which is what actually stops the watchdog. A tmux-revived
# claude has no shim, so nothing consumed the flag, the entry stayed, and the
# watchdog revived the very conversation the user just closed — within 30s.

class _Flags:
    def __init__(self, armed=None):
        self.armed = dict(armed or {})
        self.cleared = []

    def read(self, pid):
        return self.armed.get(pid)

    def clear(self, pid):
        self.cleared.append(pid)
        self.armed.pop(pid, None)


_CURRENT_BOOT = "current-boot-9999"  # matches FakeBoot().current()


def test_a_close_flagged_entry_is_not_revived(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 2016, claude=_claude())
    tmux = FakeTmux()
    outcome = revive_crashed(
        store.scan().entries, FakeBoot(), FakeProbe(), tmux, store, archive,
        max_strikes=3, now=_NOW, remote_control_enabled=True,
        flags=_Flags({2016: ("close", None, _CURRENT_BOOT)}),
    )
    assert tmux.created == [], "resurrected a conversation the user closed"
    assert outcome.revived == []


def test_a_close_flagged_entry_is_archived_terminally_and_delisted(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 2016, claude=_claude())
    flags = _Flags({2016: ("close", None, _CURRENT_BOOT)})
    revive_crashed(store.scan().entries, FakeBoot(), FakeProbe(), FakeTmux(), store,
                   archive, max_strikes=3, now=_NOW, remote_control_enabled=True,
                   flags=flags)
    with pytest.raises(KeyError):
        store.read(2016)                       # gone from the active journal
    assert archive.read(_claude()["session_id"])["reason"] == "closed"
    assert flags.cleared == [2016]             # and the flag does not linger


def test_stale_boot_close_flag_is_ignored_not_honored(tmp_path):
    """A close flag from a previous boot must not archive a recycled-pid session."""
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 2016, claude=_claude())
    flags = _Flags({2016: ("close", None, "old-boot-dead")})
    tmux = FakeTmux()
    outcome = revive_crashed(
        store.scan().entries, FakeBoot(), FakeProbe(), tmux, store, archive,
        max_strikes=3, now=_NOW, remote_control_enabled=True,
        flags=flags,
    )
    assert 2016 not in outcome.gave_up, "stale flag must not trigger give-up"
    assert flags.cleared == [2016], "stale flag must be cleared"
    assert len(tmux.created) == 1, "session should be revived normally"


def test_close_flag_with_no_boot_id_is_honored(tmp_path):
    """Legacy flags (no boot_id) are honored to avoid breaking existing state."""
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 2016, claude=_claude())
    flags = _Flags({2016: ("close", None, None)})
    revive_crashed(
        store.scan().entries, FakeBoot(), FakeProbe(), FakeTmux(), store, archive,
        max_strikes=3, now=_NOW, remote_control_enabled=True,
        flags=flags,
    )
    with pytest.raises(KeyError):
        store.read(2016)
    assert archive.read(_claude()["session_id"])["reason"] == "closed"


def test_a_closed_archive_record_is_never_revived(tmp_path):
    # Terminal, like gave-up/dismissed: the archive must not resurrect it.
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 2016, claude=_claude())
    archive.archive(store.read(2016), "closed", _NOW)
    store.remove(2016)
    tmux = FakeTmux()
    revive_crashed(store.scan().entries, FakeBoot(), FakeProbe(), tmux, store, archive,
                   max_strikes=3, now=_NOW, remote_control_enabled=True)
    assert tmux.created == []


def test_a_relaunch_flag_does_not_stop_a_revival(tmp_path):
    # Kick means "bring it back" — only close is terminal.
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 2016, claude=_claude())
    tmux = FakeTmux()
    revive_crashed(store.scan().entries, FakeBoot(), FakeProbe(), tmux, store, archive,
                   max_strikes=3, now=_NOW, remote_control_enabled=True,
                   flags=_Flags({2016: ("relaunch", _SID_A, _CURRENT_BOOT)}))
    assert len(tmux.created) == 1


# --- a kicked conversation comes back WITH a tab (#62) --------------------
#
# Kick signals and returns; the watchdog creates the replacement ~30s later,
# so the tab can only come from here. The relaunch flag is the signal that
# THIS revival was asked for: the shim consumes it for a shim-managed
# session, but a tmux-parked one has no shim (#58), so it survives to this
# sweep. Crash-driven revivals carry no flag and must stay tabless — the
# reporting host revives 13 conversations at boot.

class _Tab:
    def __init__(self, fail=False):
        self.opened = []
        self._fail = fail

    def available(self):
        return True

    def open_tab(self, argv, cwd=None):
        if self._fail:
            raise RuntimeError("wt boom")
        self.opened.append(list(argv))


def test_a_kicked_session_is_revived_with_a_tab(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 899149, claude=_claude())
    tab = _Tab()
    flags = _Flags({899149: ("relaunch", _claude()["session_id"], _CURRENT_BOOT)})
    revive_crashed(store.scan().entries, FakeBoot(), FakeProbe(), FakeTmux(), store,
                   archive, max_strikes=3, now=_NOW, remote_control_enabled=True,
                   flags=flags, tab_spawner=tab)
    assert tab.opened, "kicked session came back with nothing pointing at it"
    assert tab.opened[0][-1] == session_name({"claude": _claude()})
    assert flags.cleared == [899149], "the flag must not re-open a tab next sweep"


def test_a_crash_driven_revival_opens_no_tab(tmp_path):
    # 13 conversations revive at boot on the reporting host. None asked for.
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 42, claude=_claude())
    tab = _Tab()
    revive_crashed(store.scan().entries, FakeBoot(), FakeProbe(), FakeTmux(), store,
                   archive, max_strikes=3, now=_NOW, remote_control_enabled=True,
                   flags=_Flags(), tab_spawner=tab)
    assert tab.opened == []


def test_a_failed_tab_never_costs_the_revival(tmp_path):
    # The revival is durable by the time the tab is attempted; a spawner
    # failure is convenience lost, never the conversation.
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 899149, claude=_claude())
    tmux = FakeTmux()
    outcome = revive_crashed(
        store.scan().entries, FakeBoot(), FakeProbe(), tmux, store, archive,
        max_strikes=3, now=_NOW, remote_control_enabled=True,
        flags=_Flags({899149: ("relaunch", _claude()["session_id"], _CURRENT_BOOT)}),
        tab_spawner=_Tab(fail=True),
    )
    assert outcome.revived == [899149]
    assert len(tmux.created) == 1


# --- tab-spawn health recording (spec 2026-08-29, Task 3) -------------------
#
# `_try_open_tab` is a second, independent `open_tab` call site (ops.py
# cannot import this module back — see its own docstring), reached only for
# a kicked (relaunch-flagged) revival. Skipping it here would mean revival —
# the dominant way tabs open on a host that reboots with many crashed
# sessions — never updates tab-spawn health.

def test_a_kicked_revival_records_the_tier_that_opened_the_tab(tmp_path):
    from crr.core import tab_health

    class _TieredTab(_Tab):
        last_tier = tab_health.TIER_AUMID
        last_confirmed = False

    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 899149, claude=_claude())
    tab_health_store = tab_health.TabHealthStore(tmp_path)
    flags = _Flags({899149: ("relaunch", _claude()["session_id"], _CURRENT_BOOT)})
    revive_crashed(store.scan().entries, FakeBoot(), FakeProbe(), FakeTmux(), store,
                   archive, max_strikes=3, now=_NOW, remote_control_enabled=True,
                   flags=flags, tab_spawner=_TieredTab(), tab_health=tab_health_store)
    assert tab_health_store.read()["tier"] == tab_health.TIER_AUMID


# --- Finding 4: the reviver must not probe (a probing available() would
# The probe (wt.exe --version) is never called: the default is probe=False
# now that the tier fallthrough makes it redundant. Verify that available()
# is called with the non-probing default. ----------------------------------

class _ProbeGatedTab:
    """A spawner whose available() returns True only with probe=False
    (the new default), mirroring WindowsTerminalSpawner's behavior:
    the non-probing check (path + interop) succeeds, so open_tab's own
    tier fallthrough handles any alias failure."""
    last_tier = "wt"
    last_confirmed = True

    def __init__(self):
        self.opened = []

    def available(self, probe: bool = False) -> bool:
        return not probe

    def open_tab(self, argv, cwd=None) -> None:
        self.opened.append(list(argv))


def test_a_kicked_revival_opens_a_tab_without_the_gui_probe(tmp_path):
    """The reviver calls available() with the non-probing default (probe=
    False). The probing path (wt.exe --version) pops a GUI help window and
    is never used — the tier fallthrough in open_tab handles alias failures."""
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 899149, claude=_claude())
    tab = _ProbeGatedTab()
    flags = _Flags({899149: ("relaunch", _claude()["session_id"], _CURRENT_BOOT)})
    revive_crashed(store.scan().entries, FakeBoot(), FakeProbe(), FakeTmux(), store,
                   archive, max_strikes=3, now=_NOW, remote_control_enabled=True,
                   flags=flags, tab_spawner=tab)
    assert tab.opened, "a probing available() refused before open_tab's own tiering ran"


def test_a_kicked_revival_generic_failure_records_the_error_as_the_detail(tmp_path):
    """Finding 7: _try_open_tab's generic-failure branch specifically —
    the reviver is the dominant way tabs open on a host that reboots with
    many crashed sessions, so this call site's error must reach the
    store too, not just ops.py's."""
    from crr.core import tab_health

    class _FailingTab(_Tab):
        last_tier = tab_health.TIER_NONE
        last_confirmed = False

        def open_tab(self, argv, cwd=None):
            raise OSError("wt.exe ENOEXEC")

    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 899149, claude=_claude())
    tab_health_store = tab_health.TabHealthStore(tmp_path)
    flags = _Flags({899149: ("relaunch", _claude()["session_id"], _CURRENT_BOOT)})
    revive_crashed(store.scan().entries, FakeBoot(), FakeProbe(), FakeTmux(), store,
                   archive, max_strikes=3, now=_NOW, remote_control_enabled=True,
                   flags=flags, tab_spawner=_FailingTab(), tab_health=tab_health_store)
    assert tab_health_store.read()["detail"] == "wt.exe ENOEXEC"


def test_a_kicked_revival_timeout_does_not_overwrite_an_existing_record(tmp_path):
    from crr.core import tab_health
    from crr.core.ports import TabSpawnTimeout

    class _TimeoutTab:
        last_tier = tab_health.TIER_WT
        last_confirmed = False
        def available(self):
            return True
        def open_tab(self, argv, cwd=None):
            raise TabSpawnTimeout(5)

    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 899149, claude=_claude())
    tab_health_store = tab_health.TabHealthStore(tmp_path)
    tab_health_store.record(tab_health.TIER_WT, "", now="2026-08-29T11:00:00Z",
                             boot_id=_CURRENT_BOOT)
    flags = _Flags({899149: ("relaunch", _claude()["session_id"], _CURRENT_BOOT)})
    revive_crashed(store.scan().entries, FakeBoot(), FakeProbe(), FakeTmux(), store,
                   archive, max_strikes=3, now=_NOW, remote_control_enabled=True,
                   flags=flags, tab_spawner=_TimeoutTab(), tab_health=tab_health_store)
    assert tab_health_store.read()["ts"] == "2026-08-29T11:00:00Z"


def test_a_kicked_revival_survives_a_tab_health_write_failure(tmp_path):
    """Finding 1: `_try_open_tab`'s documented "Never raises" contract must
    hold even when the tab_health store itself fails (read-only/full state
    dir) — this is exactly the site whose double-record-then-re-raise bug
    would abort revive_crashed mid-pass, the unattended boot-time revival."""
    from crr.core import tab_health

    class _TieredTab(_Tab):
        last_tier = tab_health.TIER_WT
        last_confirmed = True

    class _RaisingStore:
        def record(self, tier, detail="", *, now, boot_id):
            raise OSError("no space left on device")

    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 899149, claude=_claude())
    flags = _Flags({899149: ("relaunch", _claude()["session_id"], _CURRENT_BOOT)})
    outcome = revive_crashed(
        store.scan().entries, FakeBoot(), FakeProbe(), FakeTmux(), store, archive,
        max_strikes=3, now=_NOW, remote_control_enabled=True,
        flags=flags, tab_spawner=_TieredTab(), tab_health=_RaisingStore(),
    )  # must not raise
    assert outcome.revived == [899149]


# --- reviver hardening (spec 2026-08-29): unresumable pre-flight ----------
#
# A conversation whose transcript is CONFIRMED absent can never resume;
# reviving it spawns a claude that dies (or wedges at a prompt) every boot,
# forever. The pre-flight archives it terminally as 'unresumable' instead.
# Tri-state discipline: only a confirmed absence gates — unknown never does.

from crr.core.ports import TranscriptProbe


class FakeTranscripts:
    """probe() by sid: tests map each sid to a TranscriptProbe."""

    def __init__(self, probes=None):
        self._probes = dict(probes or {})

    def probe(self, session_id):
        return self._probes.get(session_id, TranscriptProbe(None, None))


def test_confirmed_absent_transcript_is_archived_unresumable_not_revived(tmp_path):
    store = JournalStore(tmp_path)
    archive = ArchiveStore(tmp_path)
    sid = _claude()["session_id"]
    _seed(store, 42, claude=_claude())
    tmux = FakeTmux(live=set())
    tx = FakeTranscripts({sid: TranscriptProbe(False, None)})

    outcome = _run(store, tmux, archive=archive, transcripts=tx)

    assert tmux.created == []
    assert outcome.revived == []
    assert outcome.unresumable == [42]
    with pytest.raises(KeyError):
        store.read(42)
    assert archive.read(sid)["reason"] == "unresumable"


def test_unknown_transcript_probe_never_blocks_revival(tmp_path):
    store = JournalStore(tmp_path)
    sid = _claude()["session_id"]
    _seed(store, 42, claude=_claude())
    tmux = FakeTmux(live=set())
    tx = FakeTranscripts({sid: TranscriptProbe(None, None)})

    outcome = _run(store, tmux, transcripts=tx)

    assert outcome.revived == [42]
    assert outcome.unresumable == []


def test_no_transcript_source_behaves_exactly_as_before(tmp_path):
    store = JournalStore(tmp_path)
    _seed(store, 42, claude=_claude())
    tmux = FakeTmux(live=set())
    outcome = _run(store, tmux)  # transcripts omitted (legacy callers)
    assert outcome.revived == [42]
    assert outcome.unresumable == []


def test_archived_record_with_absent_transcript_marked_unresumable(tmp_path):
    store = JournalStore(tmp_path)
    archive = _archived_entry(tmp_path)
    sid = _claude()["session_id"]
    tmux = FakeTmux(live=set())
    tx = FakeTranscripts({sid: TranscriptProbe(False, None)})

    outcome = _run(store, tmux, archive=archive, transcripts=tx)

    assert tmux.created == []
    assert outcome.unresumable == [99]
    assert archive.read(sid)["reason"] == "unresumable"
    with pytest.raises(KeyError):
        store.read(99)  # never journaled


def test_unresumable_archive_records_are_terminal(tmp_path):
    store = JournalStore(tmp_path)
    archive = ArchiveStore(tmp_path)
    entry = new_entry(
        pid=99, cwd="/home/u/p99", host="tmux", shell="zsh",
        boot_id=_ENTRY_BOOT, now=_NOW, claude=_claude(),
    )
    archive.archive(entry, "unresumable", _NOW)
    tmux = FakeTmux(live=set())

    outcome = _run(store, tmux, archive=archive)

    assert outcome.revived == []
    assert tmux.created == []


# --- reviver hardening (spec 2026-08-29): activity-keyed strike reset -----
#
# THE HOLE THIS CLOSES: observed-alive used to reset strikes, but a broken
# revival routinely lingers alive (claude wedged at a trust prompt in a
# detached session nobody sees), so strikes oscillated 1 -> 0 forever and
# give-up never engaged. Aliveness is not health; conversation PROGRESS
# (transcript mtime advancing past the revival stamp) or a human attached
# is.


def _live_name():
    return session_name({"claude": _claude()})


def test_alive_with_frozen_transcript_holds_strikes(tmp_path):
    store = JournalStore(tmp_path)
    sid = _claude()["session_id"]
    name = _live_name()
    _seed(store, 42, claude=_claude(), tmux_session=name, strikes=2, tx_stamp=100.0)
    tmux = FakeTmux(live={name})
    tx = FakeTranscripts({sid: TranscriptProbe(True, 100.0)})  # no progress

    outcome = _run(store, tmux, transcripts=tx)

    assert outcome.reset == []
    assert store.read(42)["revive_strikes"] == 2  # held, not reset


def test_alive_with_advanced_transcript_resets_strikes(tmp_path):
    store = JournalStore(tmp_path)
    sid = _claude()["session_id"]
    name = _live_name()
    _seed(store, 42, claude=_claude(), tmux_session=name, strikes=2, tx_stamp=100.0)
    tmux = FakeTmux(live={name})
    tx = FakeTranscripts({sid: TranscriptProbe(True, 250.0)})  # progressed

    outcome = _run(store, tmux, transcripts=tx)

    assert outcome.reset == [42]
    assert store.read(42)["revive_strikes"] == 0


def test_alive_and_attached_resets_strikes_even_when_frozen(tmp_path):
    store = JournalStore(tmp_path)
    sid = _claude()["session_id"]
    name = _live_name()
    _seed(store, 42, claude=_claude(), tmux_session=name, strikes=2, tx_stamp=100.0)
    tmux = FakeTmux(live={name})
    tx = FakeTranscripts({sid: TranscriptProbe(True, 100.0)})

    outcome = _run(store, tmux, transcripts=tx, attached={name})

    assert outcome.reset == [42]
    assert store.read(42)["revive_strikes"] == 0


def test_alive_without_stamp_keeps_legacy_eager_reset(tmp_path):
    # Pre-v3 entries carry no stamp; they keep the old behavior untouched.
    store = JournalStore(tmp_path)
    sid = _claude()["session_id"]
    name = _live_name()
    _seed(store, 42, claude=_claude(), tmux_session=name, strikes=2)  # stamp None
    tmux = FakeTmux(live={name})
    tx = FakeTranscripts({sid: TranscriptProbe(True, 100.0)})

    outcome = _run(store, tmux, transcripts=tx)

    assert outcome.reset == [42]
    assert store.read(42)["revive_strikes"] == 0


def test_alive_with_vanished_transcript_holds_strikes(tmp_path):
    # Transcript deleted after revival: confirmed absent means no progress
    # is possible — hold, and the next death hits the unresumable pre-flight.
    store = JournalStore(tmp_path)
    sid = _claude()["session_id"]
    name = _live_name()
    _seed(store, 42, claude=_claude(), tmux_session=name, strikes=1, tx_stamp=100.0)
    tmux = FakeTmux(live={name})
    tx = FakeTranscripts({sid: TranscriptProbe(False, None)})

    outcome = _run(store, tmux, transcripts=tx)

    assert outcome.reset == []
    assert store.read(42)["revive_strikes"] == 1


def test_alive_at_max_strikes_is_never_archived(tmp_path):
    # Give-up must only fire on a DEAD session — an alive one, however
    # frozen, is never destroyed out from under the user.
    store = JournalStore(tmp_path)
    sid = _claude()["session_id"]
    name = _live_name()
    _seed(store, 42, claude=_claude(), tmux_session=name, strikes=3, tx_stamp=100.0)
    tmux = FakeTmux(live={name})
    tx = FakeTranscripts({sid: TranscriptProbe(True, 100.0)})

    outcome = _run(store, tmux, max_strikes=3, transcripts=tx)

    assert outcome.gave_up == []
    assert store.read(42)["revive_strikes"] == 3


def test_revival_stamps_transcript_mtime_and_reports_strike_count(tmp_path):
    store = JournalStore(tmp_path)
    sid = _claude()["session_id"]
    _seed(store, 42, claude=_claude(), strikes=1)
    tmux = FakeTmux(live=set())
    tx = FakeTranscripts({sid: TranscriptProbe(True, 123.5)})

    outcome = _run(store, tmux, transcripts=tx)

    assert outcome.revived == [42]
    assert outcome.strike_counts == {42: 2}
    entry = store.read(42)
    assert entry["revived_tx_mtime"] == 123.5
    assert entry["v"] == contracts.JOURNAL_SCHEMA_VERSION


def test_held_strikes_accumulate_to_give_up_across_boots(tmp_path):
    # The end-to-end arc the hardening exists for: revive -> alive-but-frozen
    # (hold) -> dead -> revive ... strikes climb instead of oscillating, and
    # the session finally gives up.
    store = JournalStore(tmp_path)
    archive = ArchiveStore(tmp_path)
    sid = _claude()["session_id"]
    name = _live_name()
    tx = FakeTranscripts({sid: TranscriptProbe(True, 100.0)})
    _seed(store, 42, claude=_claude(), strikes=0, tx_stamp=100.0)

    for expected in (1, 2, 3):
        outcome = _run(store, tmux := FakeTmux(live=set()), max_strikes=3,
                       archive=archive, transcripts=tx)
        assert outcome.revived == [42]
        assert store.read(42)["revive_strikes"] == expected
        # Watchdog passes while it sits alive-but-frozen: strikes held.
        held = _run(store, FakeTmux(live={name}), max_strikes=3,
                    archive=archive, transcripts=tx)
        assert held.reset == []
        assert store.read(42)["revive_strikes"] == expected

    final = _run(store, FakeTmux(live=set()), max_strikes=3,
                 archive=archive, transcripts=tx)
    assert final.gave_up == [42]
    assert archive.read(sid)["reason"] == "gave-up"


# --- host death is not a session failure (#138) ---------------------------
#
# A revival stamps the boot it happened in (`revived_boot`). If that boot
# is gone by the next pass, the revived session died WITH its host (a WSL
# distro restart loop killed five sessions this way, one strike per ~2-min
# distro life) — revive again, but add no strike. A revival that died in
# the CURRENT boot is a genuine failure and still strikes.

def _seed_revived(store, pid, *, strikes, revived_boot):
    entry = new_entry(
        pid=pid, cwd=f"/home/u/p{pid}", host="tmux", shell="zsh",
        boot_id=_ENTRY_BOOT, now=_NOW, claude=_claude(),
        revive_strikes=strikes, revived_boot=revived_boot,
    )
    store.write(entry)


def test_revival_stamps_the_boot_it_happened_in(tmp_path):
    store = JournalStore(tmp_path)
    _seed(store, 42, claude=_claude())
    _run(store, FakeTmux(live=set()))
    assert store.read(42)["revived_boot"] == FakeBoot().current()


def test_revival_that_died_with_its_host_adds_no_strike(tmp_path):
    store = JournalStore(tmp_path)
    _seed_revived(store, 42, strikes=2, revived_boot="previous-distro-life")
    outcome = _run(store, FakeTmux(live=set()), max_strikes=5)
    assert outcome.revived == [42]
    assert store.read(42)["revive_strikes"] == 2


def test_revival_that_died_in_this_boot_still_strikes(tmp_path):
    store = JournalStore(tmp_path)
    _seed_revived(store, 42, strikes=2, revived_boot=FakeBoot().current())
    _run(store, FakeTmux(live=set()), max_strikes=5)
    assert store.read(42)["revive_strikes"] == 3


def test_host_death_at_the_strike_limit_revives_instead_of_giving_up(tmp_path):
    # The last revival's outcome is unknown — its host died under it — so
    # the limit is not yet proven; give-up waits for a same-boot death.
    store = JournalStore(tmp_path)
    archive = ArchiveStore(tmp_path)
    _seed_revived(store, 42, strikes=3, revived_boot="previous-distro-life")
    outcome = _run(store, FakeTmux(live=set()), max_strikes=3, archive=archive)
    assert outcome.gave_up == []
    assert outcome.revived == [42]
    assert store.read(42)["revive_strikes"] == 3


def test_distro_restart_loop_never_exhausts_the_strikes(tmp_path):
    # The incident, end to end: each pass runs in a new distro life and the
    # previous revival is gone. Ten lives later the session is still being
    # revived, not archived as gave-up.
    store = JournalStore(tmp_path)
    archive = ArchiveStore(tmp_path)
    _seed(store, 42, claude=_claude())

    class _Boot:
        def __init__(self, life):
            self.life = life

        def current(self):
            return f"kernel@{self.life}"

    for life in range(10):
        scan = store.scan()
        outcome = revive_crashed(
            scan.entries, _Boot(life), FakeProbe(), FakeTmux(live=set()), store,
            archive, max_strikes=3, now=_NOW, remote_control_enabled=True,
        )
        assert outcome.gave_up == [], f"gave up in distro life {life}"
    assert archive.scan().records == []


def test_archived_revival_that_died_with_its_host_adds_no_strike(tmp_path):
    store = JournalStore(tmp_path)
    entry = new_entry(
        pid=99, cwd="/home/u/p99", host="tmux", shell="zsh",
        boot_id=_ENTRY_BOOT, now=_NOW, claude=_claude(),
        revive_strikes=2, revived_boot="previous-distro-life",
    )
    archive = ArchiveStore(tmp_path)
    archive.archive(entry, "superseded-on-register", _NOW)
    outcome = _run(store, FakeTmux(live=set()), max_strikes=3, archive=archive)
    assert outcome.revived == [99]
    assert store.read(99)["revive_strikes"] == 2


def test_archive_seeded_distro_restart_loop_never_exhausts_the_strikes(tmp_path):
    # After #138 a distro restart is a new boot, so register archives the
    # old entry as superseded-on-register — the archive path is the main
    # recovery route. revived_boot must survive re-journaling from it, or
    # the second host death strikes again.
    store = JournalStore(tmp_path)
    archive = _archived_entry(tmp_path, pid=99)

    class _Boot:
        def __init__(self, life):
            self.life = life

        def current(self):
            return f"kernel@{self.life}"

    for life in range(10):
        outcome = revive_crashed(
            store.scan().entries, _Boot(life), FakeProbe(), FakeTmux(live=set()),
            store, archive, max_strikes=3, now=_NOW, remote_control_enabled=True,
        )
        assert outcome.gave_up == [], f"gave up in distro life {life}"
    assert store.read(99)["revived_boot"] == "kernel@9"
    assert store.read(99)["revive_strikes"] <= 1


# --- host-death cap (#138 follow-up) --------------------------------------
#
# Uncounted host deaths would revive forever a session whose revival itself
# takes the VM down (e.g. OOM). They get their own counter and cap. An
# ordinary reboot is also a host death, so the counter clears once a
# revival has stayed up for `host_death_stable_seconds` — only a session
# that keeps dying WITH its host shortly after revival reaches the cap.

from datetime import datetime, timedelta, timezone


def _at(minutes):
    base = datetime(2026, 9, 28, tzinfo=timezone.utc)
    return (base + timedelta(minutes=minutes)).isoformat()


class _Life:
    def __init__(self, life):
        self.life = life

    def current(self):
        return f"kernel@{self.life}"


def _pass(store, archive, life, now, live=(), transcripts=None):
    return revive_crashed(
        store.scan().entries, _Life(life), FakeProbe(), FakeTmux(live=set(live)),
        store, archive, max_strikes=3, now=now, remote_control_enabled=True,
        transcripts=transcripts, max_host_deaths=4, host_death_stable_seconds=600,
    )


def test_host_death_counts_toward_its_own_cap_not_strikes(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 42, claude=_claude())
    _pass(store, archive, 0, _at(0))
    _pass(store, archive, 1, _at(2))
    e = store.read(42)
    assert e["host_deaths"] == 1
    assert e["revive_strikes"] == 1  # only the first (unknown-boot) revival


def test_a_revival_that_keeps_killing_its_host_is_parked_as_host_crash_loop(tmp_path):
    # #147: the host-death cap is NOT the strike cap. The session may be an
    # innocent bystander of an unstable host, so it is archived under its
    # own reason — never the strike cap's "gave-up".
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 42, claude=_claude())
    outcomes = [_pass(store, archive, life, _at(2 * life)) for life in range(7)]
    parked_at = [i for i, o in enumerate(outcomes) if o.host_crash_loop]
    assert parked_at == [5]  # revival in life 0, then 4 host deaths, then cap
    assert outcomes[5].host_crash_loop == [42]
    assert all(o.gave_up == [] for o in outcomes)
    record = archive.read(_claude()["session_id"])
    assert record["reason"] == "host-crash-loop"
    assert record["v"] >= 2  # the reason arrived in v2


def test_the_crash_loop_incident_parks_every_bystander_and_a_healthy_boot_leaves_them(
        tmp_path):
    # 2026-10-09: the distro restarted every ~2 min; every tracked session
    # hit the host-death cap together. They are parked (terminal for the
    # automatic reviver — reviving into a crash loop is what the cap stops)
    # and stay parked on the next, healthy boot until a human restores them.
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    sids = [f"8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c{i:02d}" for i in range(9)]
    for i, sid in enumerate(sids):
        _seed(store, 100 + i, claude=_claude(sid=sid))
    for life in range(7):
        _pass(store, archive, life, _at(2 * life))
    assert store.scan().entries == []
    assert sorted(r["entry"]["claude"]["session_id"] for r in archive.scan().records) == sids
    assert {r["reason"] for r in archive.scan().records} == {"host-crash-loop"}
    healthy = _pass(store, archive, 99, _at(600))
    assert healthy.revived == []
    assert {r["reason"] for r in archive.scan().records} == {"host-crash-loop"}


def test_host_crash_loop_archive_record_is_not_re_revived(tmp_path):
    store = JournalStore(tmp_path)
    archive = ArchiveStore(tmp_path)
    entry = new_entry(
        pid=99, cwd="/x", host="tmux", shell="zsh",
        boot_id=_ENTRY_BOOT, now=_NOW, claude=_claude(),
    )
    archive.archive(entry, "host-crash-loop", _NOW)
    tmux = FakeTmux(live=set())
    outcome = _run(store, tmux, archive=archive)
    assert outcome.revived == []
    assert tmux.created == []
    assert archive.read(_claude()["session_id"])["reason"] == "host-crash-loop"


def test_an_archived_record_at_the_host_death_cap_is_parked_in_place(tmp_path):
    # The archive pass's flavor of the same verdict. The record predates
    # archive v2 (stamped v1); rewriting its reason to a v2-only one must
    # restamp it, or the store refuses the write.
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    entry = new_entry(
        pid=99, cwd="/home/u/p99", host="tmux", shell="zsh",
        boot_id=_ENTRY_BOOT, now=_NOW, claude=_claude(),
        revived_boot="kernel@0", host_deaths=4,
    )
    archive.write({"v": 1, "reason": "superseded-on-register",
                   "archived_at": _NOW, "entry": entry})
    tmux = FakeTmux(live=set())
    outcome = revive_crashed(
        [], _Life(1), FakeProbe(), tmux, store, archive, max_strikes=3,
        now=_at(2), remote_control_enabled=True,
        max_host_deaths=4, host_death_stable_seconds=600,
    )
    assert outcome.host_crash_loop == [99]
    assert outcome.gave_up == []
    assert tmux.created == []
    record = archive.read(_claude()["session_id"])
    assert record["reason"] == "host-crash-loop"
    assert record["v"] >= 2  # the reason arrived in v2


def test_strike_give_up_still_archives_as_gave_up_not_host_crash_loop(tmp_path):
    # Only the HOST-death cap changed: a revival that keeps dying in a
    # healthy boot is still the strike cap's terminal "gave-up".
    store = JournalStore(tmp_path)
    _seed(store, 42, claude=_claude(), strikes=3)
    archive = ArchiveStore(tmp_path)
    outcome = _run(store, FakeTmux(live=set()), max_strikes=3, archive=archive)
    assert outcome.gave_up == [42]
    assert outcome.host_crash_loop == []
    assert archive.read(_claude()["session_id"])["reason"] == "gave-up"


def test_a_revival_that_stayed_up_clears_its_host_deaths(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    name = session_name({"claude": _claude()})
    _seed(store, 42, claude=_claude())
    _pass(store, archive, 0, _at(0))
    _pass(store, archive, 1, _at(2))            # host death 1
    assert store.read(42)["host_deaths"] == 1
    _pass(store, archive, 1, _at(5), live={name})    # alive, but only 3 min up
    assert store.read(42)["host_deaths"] == 1
    _pass(store, archive, 1, _at(13), live={name})   # alive 11 min: stable
    assert store.read(42)["host_deaths"] == 0


# --- a stable revival clears its strikes (#190) ---------------------------
#
# A healthy revival that just sits idle makes no transcript progress and has
# nobody attached, so it never counted as healthy and kept its strikes
# forever: unrelated incidents across days added up to the give-up cap. A
# revival that has been up `host_death_stable_seconds` since `revived_at`
# now counts as healthy; one that dies inside the window keeps its strikes.

def _frozen_revival(store, *, strikes=2, revived_minutes=0):
    sid = _claude()["session_id"]
    name = session_name({"claude": _claude()})
    _seed(store, 42, claude=_claude(), tmux_session=name, strikes=strikes,
          tx_stamp=100.0, revived_at=_at(revived_minutes))
    return name, FakeTranscripts({sid: TranscriptProbe(True, 100.0)})  # no progress


def test_a_frozen_revival_up_the_stable_window_clears_its_strikes(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    name, tx = _frozen_revival(store)
    o = _pass(store, archive, 0, _at(11), live={name}, transcripts=tx)  # 11 min up
    assert o.reset == [42]
    assert store.read(42)["revive_strikes"] == 0


def test_a_frozen_revival_inside_the_stable_window_keeps_its_strikes(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    name, tx = _frozen_revival(store)
    o = _pass(store, archive, 0, _at(9), live={name}, transcripts=tx)  # 9 min up
    assert o.reset == []
    assert store.read(42)["revive_strikes"] == 2


def test_no_stable_window_keeps_the_old_hold(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    name, tx = _frozen_revival(store)
    o = revive_crashed(
        store.scan().entries, _Life(0), FakeProbe(), FakeTmux(live={name}),
        store, archive, max_strikes=3, now=_at(600), remote_control_enabled=True,
        transcripts=tx, max_host_deaths=4, host_death_stable_seconds=None)
    assert o.reset == []
    assert store.read(42)["revive_strikes"] == 2


def test_a_frozen_revival_with_no_revived_at_keeps_the_old_hold(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    sid = _claude()["session_id"]
    name = session_name({"claude": _claude()})
    _seed(store, 42, claude=_claude(), tmux_session=name, strikes=2, tx_stamp=100.0)
    tx = FakeTranscripts({sid: TranscriptProbe(True, 100.0)})
    o = _pass(store, archive, 0, _at(600), live={name}, transcripts=tx)
    assert o.reset == []
    assert store.read(42)["revive_strikes"] == 2


def test_a_revival_that_dies_inside_the_window_still_strikes(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _name, tx = _frozen_revival(store)
    o = _pass(store, archive, 0, _at(3), live=(), transcripts=tx)  # dead, 3 min up
    assert o.revived == [42]
    assert store.read(42)["revive_strikes"] == 3


def test_a_crash_loop_inside_the_window_still_reaches_give_up(tmp_path):
    # The stability window must not let a real crash loop launder its strikes:
    # each revival dies within minutes, so no pass ever sees it stable.
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    name = session_name({"claude": _claude()})
    sid = _claude()["session_id"]
    tx = FakeTranscripts({sid: TranscriptProbe(True, 100.0)})
    _seed(store, 42, claude=_claude(), tx_stamp=100.0)
    t = 0
    for expected in (1, 2, 3):
        o = _pass(store, archive, 0, _at(t), transcripts=tx)
        assert o.revived == [42]
        assert store.read(42)["revive_strikes"] == expected
        _pass(store, archive, 0, _at(t + 4), live={name}, transcripts=tx)
        assert store.read(42)["revive_strikes"] == expected
        t += 5
    final = _pass(store, archive, 0, _at(t), transcripts=tx)
    assert final.gave_up == [42]


def test_ordinary_reboots_never_exhaust_a_stable_session(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    name = session_name({"claude": _claude()})
    _seed(store, 42, claude=_claude())
    t = 0
    for life in range(12):
        o = _pass(store, archive, life, _at(t))           # reboot -> revive
        assert o.gave_up == [], f"gave up after reboot {life}"
        _pass(store, archive, life, _at(t + 60), live={name})  # up an hour
        t += 120


def test_uncapped_when_the_caller_passes_no_cap(tmp_path):
    # Callers that predate the cap keep the plain host-death rule.
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 42, claude=_claude())
    for life in range(20):
        o = revive_crashed(
            store.scan().entries, _Life(life), FakeProbe(), FakeTmux(live=set()),
            store, archive, max_strikes=3, now=_at(life), remote_control_enabled=True)
        assert o.gave_up == []


def test_ordinary_reboots_never_exhaust_a_rekeyed_stable_session(tmp_path):
    # The realistic shape: revival re-keys the entry onto the live pane pid
    # (current boot, a tty) so it classifies LIVE and the reviver skips it
    # while it runs. Stability must still be recognised at the NEXT host
    # death, from the transcript having advanced long after the revival.
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    sid = _claude()["session_id"]
    _seed(store, 42, claude=_claude())
    t = 0
    for life in range(12):
        tx = FakeTranscripts({sid: TranscriptProbe(
            True, datetime.fromisoformat(_at(t - 60)).timestamp())})
        o = revive_crashed(
            store.scan().entries, _Life(life), FakeProbe(),
            _PidTmux(pane_pid=5000 + life), store, archive, max_strikes=3,
            now=_at(t), remote_control_enabled=True, transcripts=tx,
            max_host_deaths=4, host_death_stable_seconds=600,
        )
        assert o.gave_up == [], f"gave up after reboot {life}"
        t += 120  # up two hours; the conversation kept being written


def test_a_rekeyed_revival_that_keeps_killing_its_host_is_still_parked(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    sid = _claude()["session_id"]
    _seed(store, 42, claude=_claude())
    frozen = FakeTranscripts({sid: TranscriptProbe(True, 1_000.0)})
    parked = []
    for life in range(7):
        o = revive_crashed(
            store.scan().entries, _Life(life), FakeProbe(),
            _PidTmux(pane_pid=5000 + life), store, archive, max_strikes=3,
            now=_at(2 * life), remote_control_enabled=True, transcripts=frozen,
            max_host_deaths=4, host_death_stable_seconds=600,
        )
        if o.host_crash_loop:
            parked.append(life)
    assert parked == [5]
    assert archive.read(sid)["reason"] == "host-crash-loop"


# --- conversation already running outside crr (#153) --------------------------
#
# A journaled entry can be CRASHED while its conversation runs in a tab crr
# isn't tracking. Reviving it starts a second claude on the same transcript,
# and that copy takes Remote Control from the first.

_RUNNING = {_claude()["session_id"]}


def test_a_crashed_entry_is_left_alone_while_its_conversation_runs_elsewhere(tmp_path):
    store = JournalStore(tmp_path)
    _seed(store, 42, claude=_claude())
    before = store.read(42)
    tmux = FakeTmux()

    outcome = _run(store, tmux, running_sids=_RUNNING)

    assert tmux.created == []
    assert outcome.revived == []
    assert outcome.running_elsewhere == [42]
    assert store.read(42) == before  # no strike, no tmux name, nothing written


def test_a_left_alone_entry_revives_once_the_other_copy_stops(tmp_path):
    store = JournalStore(tmp_path)
    _seed(store, 42, claude=_claude())
    tmux = FakeTmux()

    _run(store, tmux, running_sids=_RUNNING)
    outcome = _run(store, tmux, running_sids=set())

    assert outcome.revived == [42]
    assert len(tmux.created) == 1
    assert store.read(42)["revive_strikes"] == 1  # only the real revival counts


def test_a_session_in_its_own_tmux_is_not_mistaken_for_a_second_copy(tmp_path):
    # A parked session's pane is itself a `claude --resume <sid>`. Treating
    # that as "running elsewhere" would stop the pass from ever re-keying it.
    store = JournalStore(tmp_path)
    name = session_name({"claude": _claude()})
    _seed(store, 42, claude=_claude(), tmux_session=name)
    tmux = FakeTmux(live={name})

    outcome = _run(store, tmux, running_sids=_RUNNING)

    assert outcome.running_elsewhere == []
    assert outcome.reset == [42]
    assert tmux.created == []


def test_the_strike_cap_waits_while_the_conversation_runs_elsewhere(tmp_path):
    # Giving up is a verdict on a conversation that can't stay up. This one
    # is up, in another terminal.
    store = JournalStore(tmp_path)
    archive = ArchiveStore(tmp_path)
    _seed(store, 42, claude=_claude(), strikes=3)

    outcome = _run(store, FakeTmux(), archive=archive, running_sids=_RUNNING)

    assert outcome.gave_up == []
    assert outcome.running_elsewhere == [42]
    assert store.read(42)["revive_strikes"] == 3
    with pytest.raises(KeyError):
        archive.read(_claude()["session_id"])


def test_the_host_death_cap_waits_while_the_conversation_runs_elsewhere(tmp_path):
    store = JournalStore(tmp_path)
    archive = ArchiveStore(tmp_path)
    _seed(store, 42, claude=_claude())
    # Four host deaths in: the next pass would park it (see _pass above).
    for life in range(5):
        _pass(store, archive, life, _at(2 * life))
    assert store.read(42)["host_deaths"] == 4

    outcome = revive_crashed(
        store.scan().entries, _Life(5), FakeProbe(), FakeTmux(), store, archive,
        max_strikes=3, now=_at(10), remote_control_enabled=True,
        max_host_deaths=4, host_death_stable_seconds=600, running_sids=_RUNNING,
    )

    assert outcome.host_crash_loop == []
    assert outcome.running_elsewhere == [42]
    assert store.read(42)["host_deaths"] == 4


def test_the_preflight_does_not_archive_a_conversation_that_is_running(tmp_path):
    # A process that is resuming the conversation outranks a transcript probe
    # that can't find it.
    store = JournalStore(tmp_path)
    archive = ArchiveStore(tmp_path)
    _seed(store, 42, claude=_claude())
    tx = FakeTranscripts({_claude()["session_id"]: TranscriptProbe(False, None)})

    outcome = _run(store, FakeTmux(), archive=archive, transcripts=tx, running_sids=_RUNNING)

    assert outcome.unresumable == []
    assert outcome.running_elsewhere == [42]
    assert store.read(42) is not None


def test_an_archived_record_is_left_in_place_while_its_conversation_runs(tmp_path):
    store = JournalStore(tmp_path)
    archive = _archived_entry(tmp_path)
    tmux = FakeTmux()

    outcome = _run(store, tmux, archive=archive, running_sids=_RUNNING)

    assert tmux.created == []
    assert outcome.revived == []
    assert outcome.running_elsewhere == [99]
    assert archive.read(_claude()["session_id"])["reason"] == "superseded-on-register"
    with pytest.raises(KeyError):
        store.read(99)


def test_an_unrelated_running_conversation_changes_nothing(tmp_path):
    store = JournalStore(tmp_path)
    _seed(store, 42, claude=_claude())
    tmux = FakeTmux()

    outcome = _run(store, tmux, running_sids={"11111111-2222-4333-8444-555555555555"})

    assert outcome.revived == [42]
    assert outcome.running_elsewhere == []


# --- owns_a_process: what Take over must never stop (#158) ------------------------

class _DeadProbe(FakeProbe):
    def is_alive(self, pid):
        return False


def _entry(pid=42, boot=_ENTRY_BOOT, tmux_session=None):
    return new_entry(pid=pid, cwd="/home/u/p", host="tab", shell="fish", boot_id=boot,
                     now=_NOW, claude=_claude(), tmux_session=tmux_session)


def test_a_crashed_entry_owns_no_process():
    assert owns_a_process(_entry(), FakeBoot(), FakeProbe(), set()) is False


def test_a_live_entry_owns_its_process():
    entry = _entry(boot=FakeBoot().current())
    assert owns_a_process(entry, FakeBoot(), FakeProbe(), set()) is True


def test_a_crashed_entry_owns_its_live_tmux_session():
    name = session_name({"claude": _claude()})
    assert owns_a_process(_entry(), FakeBoot(), FakeProbe(), {name}) is True


def test_a_default_named_tmux_session_counts_with_no_recorded_name():
    name = session_name({"claude": _claude()})
    entry = _entry()
    assert entry["tmux_session"] is None
    assert owns_a_process(entry, FakeBoot(), _DeadProbe(), {name}) is True


def test_unknown_tmux_state_counts_as_owned():
    # This gates a kill, so "can't tell" has to mean "don't".
    assert owns_a_process(_entry(), FakeBoot(), FakeProbe(), None) is True


# --- a /exit is a deliberate close (#167) -------------------------------------------

@pytest.mark.parametrize("last_exit, last_turn, opened, expected", [
    (200.0, 100.0, 50.0, True),    # exited after the last turn and the last open
    (100.0, 100.0, 100.0, True),   # same instant still counts
    (100.0, 200.0, 50.0, False),   # resumed and used after an old /exit
    (200.0, 100.0, 300.0, False),  # opened again after the /exit: Adopt, Reopen, a resume
    (None, 100.0, 50.0, False),    # never exited
    (200.0, None, 50.0, False),    # no turn to compare with: revive, as before
    (200.0, 100.0, None, False),   # no open time to compare with: revive, as before
])
def test_ended_by_exit(last_exit, last_turn, opened, expected):
    assert ended_by_exit(last_exit, last_turn, opened) is expected


class FakeExits:
    def __init__(self, exits=None, error=None):
        self._exits, self._error = dict(exits or {}), error

    def last_exits(self):
        if self._error:
            raise self._error
        return dict(self._exits)


class FakeTurns(FakeTranscripts):
    def __init__(self, turns, probes=None):
        super().__init__(probes)
        self._turns = dict(turns)

    def last_turn(self, session_id):
        return self._turns.get(session_id)


_SID = _claude()["session_id"]
# Seeded entries were opened at _NOW. An /exit has to come after that to count.
_T0 = datetime.fromisoformat(_NOW.replace("Z", "+00:00")).timestamp()


def test_an_exited_conversation_is_closed_not_revived(tmp_path):
    store = JournalStore(tmp_path)
    archive = ArchiveStore(tmp_path)
    _seed(store, 42, claude=_claude())
    tmux = FakeTmux()

    outcome = _run(store, tmux, archive=archive, transcripts=FakeTurns({_SID: _T0 + 100}),
                   exits=FakeExits({_SID: _T0 + 200}))

    assert tmux.created == []
    assert outcome.closed == [42]
    assert archive.read(_SID)["reason"] == "exited"
    with pytest.raises(KeyError):
        store.read(42)


def test_a_conversation_used_after_an_old_exit_still_revives(tmp_path):
    store = JournalStore(tmp_path)
    _seed(store, 42, claude=_claude())
    tmux = FakeTmux()

    outcome = _run(store, tmux, transcripts=FakeTurns({_SID: _T0 + 300}),
                   exits=FakeExits({_SID: _T0 + 200}))

    assert outcome.revived == [42]
    assert outcome.closed == []


def test_a_conversation_never_exited_revives(tmp_path):
    store = JournalStore(tmp_path)
    _seed(store, 42, claude=_claude())

    outcome = _run(store, FakeTmux(), transcripts=FakeTurns({_SID: _T0 + 100}), exits=FakeExits({}))

    assert outcome.revived == [42]


def test_running_elsewhere_wins_over_an_old_exit(tmp_path):
    # The /exit came from one copy; another is still running.
    store = JournalStore(tmp_path)
    _seed(store, 42, claude=_claude())

    outcome = _run(store, FakeTmux(), transcripts=FakeTurns({_SID: _T0 + 100}),
                   exits=FakeExits({_SID: _T0 + 200}), running_sids={_SID})

    assert outcome.running_elsewhere == [42]
    assert outcome.closed == []
    assert store.read(42) is not None


def test_an_exited_archive_record_is_closed_in_place(tmp_path):
    store = JournalStore(tmp_path)
    archive = _archived_entry(tmp_path)
    tmux = FakeTmux()

    outcome = _run(store, tmux, archive=archive, transcripts=FakeTurns({_SID: _T0 + 100}),
                   exits=FakeExits({_SID: _T0 + 200}))

    assert tmux.created == []
    assert outcome.closed == [99]
    assert archive.read(_SID)["reason"] == "exited"


def test_an_exit_at_the_strike_cap_closes_rather_than_gives_up(tmp_path):
    # The user ended it; "gave up" would say crr failed to keep it up.
    store = JournalStore(tmp_path)
    archive = ArchiveStore(tmp_path)
    _seed(store, 42, claude=_claude(), strikes=3)

    outcome = _run(store, FakeTmux(), archive=archive, max_strikes=3,
                   transcripts=FakeTurns({_SID: _T0 + 100}), exits=FakeExits({_SID: _T0 + 200}))

    assert outcome.gave_up == []
    assert archive.read(_SID)["reason"] == "exited"


def test_an_unreadable_exit_log_falls_back_to_reviving(tmp_path):
    store = JournalStore(tmp_path)
    _seed(store, 42, claude=_claude())

    outcome = _run(store, FakeTmux(), transcripts=FakeTurns({_SID: _T0 + 100}),
                   exits=FakeExits(error=OSError("unreadable")))

    assert outcome.revived == [42]


def test_a_parked_session_is_never_closed_by_the_exit_check(tmp_path):
    # Its own tmux session is up: the exit hook owns its clean exit.
    store = JournalStore(tmp_path)
    name = session_name({"claude": _claude()})
    _seed(store, 42, claude=_claude(), tmux_session=name)

    outcome = _run(store, FakeTmux(live={name}), transcripts=FakeTurns({_SID: _T0 + 100}),
                   exits=FakeExits({_SID: _T0 + 200}))

    assert outcome.closed == []
    assert outcome.reset == [42]


def test_a_deliberate_open_after_an_exit_cancels_it(tmp_path):
    # Adopting, reopening or resuming a conversation after its /exit is the
    # user asking for it back, so the old /exit must not close it again.
    store = JournalStore(tmp_path)
    _seed(store, 42, claude=_claude())  # opened at _NOW

    outcome = _run(store, FakeTmux(), transcripts=FakeTurns({_SID: _T0 - 200}),
                   exits=FakeExits({_SID: _T0 - 100}))

    assert outcome.revived == [42]
    assert outcome.closed == []


def test_closing_clears_an_armed_relaunch(tmp_path):
    # Kick arms a relaunch; a closed session must not leave it armed.
    store = JournalStore(tmp_path)
    flags = FlagStore(tmp_path)
    _seed(store, 42, claude=_claude())
    flags.arm_relaunch(42, _SID, boot_id="b")

    outcome = revive_crashed(
        store.scan().entries, FakeBoot(), FakeProbe(), FakeTmux(), store, ArchiveStore(tmp_path),
        max_strikes=3, now=_NOW, remote_control_enabled=True, flags=flags,
        transcripts=FakeTurns({_SID: _T0 + 100}), exits=FakeExits({_SID: _T0 + 200}),
    )

    assert outcome.closed == [42]
    assert flags.read(42) is None


def test_an_exit_at_the_host_death_cap_closes_rather_than_parks(tmp_path):
    store = JournalStore(tmp_path)
    archive = ArchiveStore(tmp_path)
    _seed(store, 42, claude=_claude())
    store.write({**store.read(42), "revived_boot": "kernel@0", "host_deaths": 4,
                 "revived_at": _NOW})

    outcome = revive_crashed(
        store.scan().entries, _Life(5), FakeProbe(), FakeTmux(), store, archive,
        max_strikes=3, now=_NOW, remote_control_enabled=True,
        max_host_deaths=4, host_death_stable_seconds=600,
        transcripts=FakeTurns({_SID: _T0 + 100}), exits=FakeExits({_SID: _T0 + 200}),
    )

    assert outcome.host_crash_loop == []
    assert outcome.closed == [42]
    assert archive.read(_SID)["reason"] == "exited"


def test_an_exit_log_without_transcripts_closes_nothing(tmp_path):
    store = JournalStore(tmp_path)
    _seed(store, 42, claude=_claude())

    outcome = _run(store, FakeTmux(), exits=FakeExits({_SID: _T0 + 200}))

    assert outcome.revived == [42]


def test_an_exited_archive_record_is_restamped_for_its_reason(tmp_path):
    # "exited" arrived in archive v3, so a rewritten v1 record must say v3.
    store = JournalStore(tmp_path)
    archive = _archived_entry(tmp_path)
    old = archive.read(_SID)
    old["v"] = 1  # as an older build wrote it
    archive.write(old)

    _run(store, FakeTmux(), archive=archive, transcripts=FakeTurns({_SID: _T0 + 100}),
         exits=FakeExits({_SID: _T0 + 200}))

    record = archive.read(_SID)
    assert record["reason"] == "exited" and record["v"] == 3


# --- a leftover shell must not block re-keying (#171) ----------------------------------
#
# Panes revived soon after a boot get low pids, and dead shells from earlier
# boots still claimed them, so revived sessions could never be tracked.

def _seed_shell(store, pid, boot):
    store.write(new_entry(pid=pid, cwd="/home/u/old", host="tab", shell="fish",
                          boot_id=boot, now=_NOW, claude=None))


def test_rekey_takes_a_slot_held_by_a_dead_shell_from_an_earlier_boot(tmp_path):
    store = JournalStore(tmp_path)
    _seed(store, 1311532, claude=_claude())
    _seed_shell(store, 2016, "an-earlier-boot")

    _run(store, _PidTmux(pane_pid=2016))

    assert store.read(2016)["claude"]["session_id"] == _claude()["session_id"]
    with pytest.raises(KeyError):
        store.read(1311532)


def test_rekey_still_refuses_a_conversation_less_shell_from_this_boot(tmp_path):
    store = JournalStore(tmp_path)
    _seed(store, 1311532, claude=_claude())
    _seed_shell(store, 2016, FakeBoot().current())

    _run(store, _PidTmux(pane_pid=2016))

    assert store.read(2016)["claude"] is None
    assert store.read(1311532)


def test_rekey_still_refuses_another_conversation_from_an_earlier_boot(tmp_path):
    store = JournalStore(tmp_path)
    _seed(store, 1311532, claude=_claude(_SID_A))
    _seed(store, 2016, claude=_claude(_SID_B))  # _ENTRY_BOOT: an earlier boot

    _run(store, _PidTmux(pane_pid=2016))

    assert store.read(2016)["claude"]["session_id"] == _SID_B


def test_an_archived_session_is_journaled_over_a_dead_shell(tmp_path):
    store = JournalStore(tmp_path)
    archive = _archived_entry(tmp_path)
    _seed_shell(store, 2016, "an-earlier-boot")

    _run(store, _PidTmux(live=set(), pane_pid=2016), archive=archive)

    assert store.read(2016)["claude"]["session_id"] == _claude()["session_id"]
    with pytest.raises(KeyError):
        archive.read(_claude()["session_id"])


def test_an_archived_session_takes_its_own_slot_from_a_dead_shell(tmp_path):
    # Pane pid unknown: the record goes back to its own pid, which a dead
    # shell from an earlier boot may claim.
    store = JournalStore(tmp_path)
    archive = _archived_entry(tmp_path, pid=99)
    _seed_shell(store, 99, "an-earlier-boot")

    _run(store, _PidTmux(live={session_name({"claude": _claude()})}, pane_pid=None), archive=archive)

    assert store.read(99)["claude"]["session_id"] == _claude()["session_id"]


# --- the revived tab carries the conversation's name ---------------------
# Claude Code sets the pane title to the conversation name; tmux must pass
# it to the outer terminal or the tab reads "wsl.exe". The revival and the
# tmux session are untouched by this — it is only what the tab shows.

def test_a_kicked_revival_forwards_the_title_before_opening_the_tab(tmp_path):
    events = []

    class _TitleTmux(FakeTmux):
        def forward_title(self, name):
            events.append(("forward_title", name))

    class _OrderedTab(_Tab):
        def open_tab(self, argv, cwd=None):
            events.append(("open_tab", argv[-1]))
            super().open_tab(argv, cwd)

    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 899149, claude=_claude())
    flags = _Flags({899149: ("relaunch", _claude()["session_id"], _CURRENT_BOOT)})
    revive_crashed(store.scan().entries, FakeBoot(), FakeProbe(), _TitleTmux(), store,
                   archive, max_strikes=3, now=_NOW, remote_control_enabled=True,
                   flags=flags, tab_spawner=_OrderedTab())
    kinds = [k for k, _ in events]
    assert kinds == ["forward_title", "open_tab"], events
    assert events[0][1] == events[1][1]


# --- a RUNNING revival clears its strikes (#190, follow-up) ------------------
# Every revival is re-keyed onto its live pane pid (#58), so while it runs it
# classifies LIVE and the watchdog skips it before _decide. The clearing above
# only ever saw CRASHED entries; on the owner's host 8 sessions up 3 hours
# still read strike 3/5 after the first fix deployed. These drive the pass
# with a LIVE entry, the shape a real running revival has.

def _live_revival(store, *, strikes=3, revived_minutes=0, host_deaths=0, tmux=True):
    sid = _claude()["session_id"]
    name = session_name({"claude": _claude()})
    _seed(store, 42, boot=_Life(0).current(), claude=_claude(),
          tmux_session=name if tmux else None, strikes=strikes, tx_stamp=100.0,
          revived_at=_at(revived_minutes))
    if host_deaths:
        e = store.read(42)
        e["host_deaths"] = host_deaths
        store.write(e)
    return name, FakeTranscripts({sid: TranscriptProbe(True, 100.0)})  # no progress


def test_a_running_revival_up_the_stable_window_clears_its_strikes(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    name, tx = _live_revival(store)
    tmux = FakeTmux(live={name})
    o = revive_crashed(
        store.scan().entries, _Life(0), FakeProbe(), tmux, store, archive,
        max_strikes=5, now=_at(11), remote_control_enabled=True, transcripts=tx,
        max_host_deaths=4, host_death_stable_seconds=600)
    assert store.read(42)["revive_strikes"] == 0
    assert o.reset == [42] and o.revived == []
    assert tmux.created == []  # never respawned


def test_a_running_revival_inside_the_window_keeps_its_strikes(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    name, tx = _live_revival(store)
    o = _pass(store, archive, 0, _at(9), live={name}, transcripts=tx)
    assert store.read(42)["revive_strikes"] == 3
    assert o.reset == []


def test_a_running_revival_that_made_progress_clears_at_once(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    name, _ = _live_revival(store)
    tx = FakeTranscripts({_claude()["session_id"]: TranscriptProbe(True, 250.0)})
    _pass(store, archive, 0, _at(1), live={name}, transcripts=tx)
    assert store.read(42)["revive_strikes"] == 0


def test_a_running_revival_up_the_window_clears_host_deaths_too(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    name, tx = _live_revival(store, strikes=0, host_deaths=2)
    _pass(store, archive, 0, _at(11), live={name}, transcripts=tx)
    assert store.read(42)["host_deaths"] == 0


def test_a_running_session_with_no_strikes_is_not_rewritten(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    name, tx = _live_revival(store, strikes=0)
    before = store.read(42)
    o = _pass(store, archive, 0, _at(11), live={name}, transcripts=tx)
    assert store.read(42) == before
    assert o.reset == []


def test_a_running_session_outside_tmux_is_left_alone(tmp_path):
    # Not a crr tmux revival, or its tmux session isn't up: no evidence the
    # revival itself is the thing running, so its strikes stay.
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    name, tx = _live_revival(store)
    _pass(store, archive, 0, _at(11), live=(), transcripts=tx)
    assert store.read(42)["revive_strikes"] == 3


def test_gives_up_next_is_the_strike_caps_own_condition():
    # (#164) Take over's messages ask the reviver what its next pass will do
    # with a dead entry, rather than re-deriving the cap rule.
    from crr.core.reviver import gives_up_next

    at_cap = {"revive_strikes": 5}
    assert gives_up_next(at_cap, 5, "boot-a") is True
    assert gives_up_next({"revive_strikes": 4}, 5, "boot-a") is False
    assert gives_up_next({}, 5, "boot-a") is False
    # A revival that died with its host is revived again, cap or no cap (#138).
    assert gives_up_next({"revive_strikes": 5, "revived_boot": "boot-a"}, 5, "boot-b") is False
    assert gives_up_next({"revive_strikes": 5, "revived_boot": "boot-a"}, 5, "boot-a") is True
    # No boot to compare against: the strikes alone decide, as in _decide.
    assert gives_up_next({"revive_strikes": 5, "revived_boot": "boot-a"}, 5, None) is True
