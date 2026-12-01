"""Session-operation tests (core/ops) — the single classifier-gated home.

Both the CLI handlers and the web POST endpoint call these, so the
gate lives in one place (a gate that drifts between CLI and web is a
recycled-pid-kills-bystander bug waiting to happen). Driven by fakes, so
no platform gating.
"""

import pytest

from crr.core import contracts, ops
from crr.core.archive import ArchiveStore
from crr.core.journal import JournalStore, new_entry
from crr.core.reviver import revive_crashed

_NOW = "2026-07-24T00:00:00Z"
_SID = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"


def _claude(skip_permissions=False):
    return {"session_id": _SID, "sid_source": "injected", "started": _NOW,
            "skip_permissions": skip_permissions}


def _seed(store, pid, *, boot="entry-boot", claude=None):
    store.write(new_entry(
        pid=pid, cwd=f"/p{pid}", host="tmux", shell="zsh",
        boot_id=boot, now=_NOW, claude=claude,
    ))


class FakeBoot:
    def __init__(self, boot="current-boot"):
        self._boot = boot

    def current(self):
        return self._boot


class FakeProbe:
    def __init__(self, alive=True, tty=True, claude=()):
        self._alive, self._tty = alive, tty
        self._claude = list(claude)   # claude pids running under any shell

    def claude_pids(self, shell_pids):
        return {p: list(self._claude) for p in shell_pids}

    def is_alive(self, pid):
        return self._alive

    def has_controlling_tty(self, pid):
        return self._tty


class FakeTmux:
    def __init__(self, live=(), fail_spawn=False, fail_kill=False, session_pids=None):
        # live=None means "liveness is unknown" (F16 tri-state) — distinct
        # from live=() (genuinely no live sessions).
        self._live = None if live is None else set(live)
        self.created = []
        self.killed = []
        self._fail_spawn = fail_spawn
        self._fail_kill = fail_kill
        self._session_pids = dict(session_pids or {})

    def list_sessions(self):
        return None if self._live is None else set(self._live)

    def new_detached_session(self, name, cwd, argv):
        if self._live is None:
            raise AssertionError("must not spawn while tmux liveness is unknown")
        if self._fail_spawn:
            raise RuntimeError("tmux new-session boom")
        self.created.append((name, cwd, list(argv)))
        self._live.add(name)

    def session_pid(self, name):
        # None = "could not determine". For a LIVE entry that means refuse:
        # we cannot show the journaled pid owns this session (#58).
        return self._session_pids.get(name)

    def kill_session(self, name):
        if self._live is None:
            raise AssertionError("must not kill while tmux liveness is unknown")
        if self._fail_kill:
            raise RuntimeError("tmux kill-session boom")
        self.killed.append(name)
        self._live.discard(name)


class FakeTabSpawner:
    def __init__(self, available=True, fail=False):
        self._available, self._fail = available, fail
        self.opened = []

    def available(self):
        return self._available

    def open_tab(self, argv, cwd=None):
        if self._fail:
            raise RuntimeError("osascript boom")
        self.opened.append((list(argv), cwd))


# --- remove ---------------------------------------------------------------

def test_remove_archives_then_delists(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 42, claude=_claude())
    assert ops.remove(store, archive, 42, _NOW).ok
    assert not store.tabs_dir.joinpath("42.json").exists()
    assert archive.read(_SID)["reason"] == "dismissed"


def test_remove_is_idempotent(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 42, claude=_claude())
    assert ops.remove(store, archive, 42, _NOW).ok
    assert ops.remove(store, archive, 42, _NOW).ok  # idempotent


# --- dismiss --------------------------------------------------------------

def test_dismiss_archives_and_delists_crashed(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 42, boot="entry-boot", claude=_claude())  # boot mismatch => crashed
    res = ops.dismiss(store, archive, FakeBoot(), FakeProbe(), 42, _NOW)
    assert res.ok
    assert not store.tabs_dir.joinpath("42.json").exists()
    assert archive.read(_SID)["reason"] == "dismissed"


def test_dismiss_refuses_live(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 42, boot="same-boot", claude=_claude())
    res = ops.dismiss(store, archive, FakeBoot("same-boot"), FakeProbe(alive=True, tty=True), 42, _NOW)
    assert not res.ok
    assert store.tabs_dir.joinpath("42.json").exists()  # untouched


def test_dismiss_missing_session(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    assert not ops.dismiss(store, archive, FakeBoot(), FakeProbe(), 999, _NOW).ok


# --- reopen ---------------------------------------------------------------
#
# Signature (Task 11): reopen(store, archive, tmux, controller, flags, boot,
# probe, pid, now, *, grace, tab_spawner=None) — CRASHED tests below pass an
# idle FakeController/FakeFlags (grace/kill accounting only matters on the
# GHOST branch, further down).

def _idle_ctrl_flags():
    return FakeController(groups=[]), FakeFlags()


def test_reopen_spawns_for_crashed_claude(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 42, boot="entry-boot", claude=_claude())
    tmux = FakeTmux()
    ctrl, flags = _idle_ctrl_flags()
    res = ops.reopen(store, archive, tmux, ctrl, flags, FakeBoot(), FakeProbe(), 42, _NOW, grace=0.1, remote_control=True)
    assert res.ok
    name = f"crr-{_SID}"
    assert tmux.created and tmux.created[0][0] == name
    assert store.read(42)["tmux_session"] == name


def test_reopen_omits_remote_control_when_disabled(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 42, boot="entry-boot", claude=_claude())
    tmux = FakeTmux()
    ctrl, flags = _idle_ctrl_flags()
    res = ops.reopen(store, archive, tmux, ctrl, flags, FakeBoot(), FakeProbe(), 42, _NOW, grace=0.1, remote_control=False)
    assert res.ok
    assert tmux.created[0][2] == ["claude", "--resume", _SID]


def test_reopen_wraps_the_spawn_with_the_exit_hook(tmp_path):
    # A reopened session runs in tmux with no shell, exactly like a
    # boot-revived one — so its spawn must carry the exit-hook wrapper too,
    # or a clean /exit of the reopened conversation re-revives it [/exit revival 2026-08-24].
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 42, boot="entry-boot", claude=_claude())
    tmux = FakeTmux()
    ctrl, flags = _idle_ctrl_flags()
    res = ops.reopen(store, archive, tmux, ctrl, flags, FakeBoot(), FakeProbe(), 42, _NOW,
                     grace=0.1, remote_control=False, crr_bin="/usr/bin/crr")
    assert res.ok
    assert tmux.created[0][2] == [
        "sh", "-c",
        'set -m; claude "$@"; test $? -eq 0 && /usr/bin/crr deregister --pid $$ --reason closed',
        "sh", "--resume", _SID,
    ]


def test_reopen_refuses_claude_less(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 42, claude=None)
    ctrl, flags = _idle_ctrl_flags()
    res = ops.reopen(store, archive, FakeTmux(), ctrl, flags, FakeBoot(), FakeProbe(), 42, _NOW, grace=0.1, remote_control=True)
    assert not res.ok


def test_reopen_live_bare_shell_signals_and_arms_flag(tmp_path):
    """LIVE without tmux: reopen signals claude groups (like kick) and arms
    the relaunch flag so the shim restarts with current flags."""
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 42, boot="same-boot", claude=_claude())
    ctrl, flags = FakeController(groups=[200]), FakeFlags()
    res = ops.reopen(store, archive, FakeTmux(), ctrl, flags, FakeBoot("same-boot"),
                     FakeProbe(alive=True, tty=True), 42, _NOW, grace=0.1, remote_control=True)
    assert res.ok
    assert "restarted" in res.message
    assert ctrl.terminated == [(200, 0.1)]
    assert 42 in flags.armed
    assert flags.armed[42][1] == _SID


def test_reopen_live_bare_shell_threads_skip_permissions(tmp_path):
    """skip_permissions from the journal is threaded into the relaunch flag."""
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 42, boot="same-boot", claude=_claude(skip_permissions=True))
    ctrl, flags = FakeController(groups=[200]), FakeFlags()
    res = ops.reopen(store, archive, FakeTmux(), ctrl, flags, FakeBoot("same-boot"),
                     FakeProbe(alive=True, tty=True), 42, _NOW, grace=0.1, remote_control=True)
    assert res.ok
    assert flags.armed[42][3] is True  # skip_permissions in flag


def test_reopen_already_running_does_not_respawn(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 42, boot="entry-boot", claude=_claude())
    tmux = FakeTmux(live={f"crr-{_SID}"})
    ctrl, flags = _idle_ctrl_flags()
    res = ops.reopen(store, archive, tmux, ctrl, flags, FakeBoot(), FakeProbe(), 42, _NOW, grace=0.1, remote_control=True)
    assert res.ok
    assert tmux.created == []  # already up


def test_reopen_crashed_path_unchanged(tmp_path):
    """CRASHED keeps its no-flag, no-archive shape: only GHOST touches
    flags/controller/archive."""
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 42, boot="entry-boot", claude=_claude())
    tmux = FakeTmux()
    ctrl, flags = FakeController(groups=[200]), FakeFlags()
    res = ops.reopen(store, archive, tmux, ctrl, flags, FakeBoot(), FakeProbe(), 42, _NOW, grace=0.1, remote_control=True)
    assert res.ok
    assert ctrl.terminated == []
    assert flags.armed == {}
    assert archive.scan().records == []
    assert store.read(42)["tmux_session"] == f"crr-{_SID}"


# --- reopen + visible tab (macOS tab-spawn) -------------------------------

def test_reopen_opens_a_visible_tab_attaching_to_the_revived_session(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 42, boot="entry-boot", claude=_claude())
    tmux, tab = FakeTmux(), FakeTabSpawner()
    ctrl, flags = _idle_ctrl_flags()
    res = ops.reopen(store, archive, tmux, ctrl, flags, FakeBoot(), FakeProbe(), 42, _NOW,
                     grace=0.1, tab_spawner=tab, remote_control=True)
    name = f"crr-{_SID}"
    assert res.ok
    assert tmux.created  # revived detached first (durable)
    # The tab attaches to the tmux session — word-form, no shell string.
    assert tab.opened == [(["tmux", "attach", "-t", name], None)]


def test_reopen_opens_a_tab_even_when_already_running(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 42, boot="entry-boot", claude=_claude())
    name = f"crr-{_SID}"
    tmux, tab = FakeTmux(live={name}), FakeTabSpawner()
    ctrl, flags = _idle_ctrl_flags()
    res = ops.reopen(store, archive, tmux, ctrl, flags, FakeBoot(), FakeProbe(), 42, _NOW,
                     grace=0.1, tab_spawner=tab, remote_control=True)
    assert res.ok
    assert tmux.created == []                 # not respawned
    assert tab.opened[0][0] == ["tmux", "attach", "-t", name]  # but a tab is opened


def test_reopen_tab_failure_does_not_fail_the_op(tmp_path):
    # Revival is primary and already durable; a tab failure is surfaced in
    # the message but must not turn a successful revival into a failure
    # (DESIGN's swallowed-exit-code lesson, inverted — no false failure).
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 42, boot="entry-boot", claude=_claude())
    tmux, tab = FakeTmux(), FakeTabSpawner(fail=True)
    ctrl, flags = _idle_ctrl_flags()
    res = ops.reopen(store, archive, tmux, ctrl, flags, FakeBoot(), FakeProbe(), 42, _NOW,
                     grace=0.1, tab_spawner=tab, remote_control=True)
    assert res.ok
    assert "tab" in res.message.lower() and "fail" in res.message.lower()
    assert store.read(42)["tmux_session"] == f"crr-{_SID}"  # revival persisted


def test_reopen_no_spawner_stays_detached(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 42, boot="entry-boot", claude=_claude())
    tmux = FakeTmux()
    ctrl, flags = _idle_ctrl_flags()
    res = ops.reopen(store, archive, tmux, ctrl, flags, FakeBoot(), FakeProbe(), 42, _NOW,
                     grace=0.1, tab_spawner=None, remote_control=True)
    assert res.ok
    name = f"crr-{_SID}"
    assert f"tmux attach -t {name}" in res.message


def test_reopen_refuses_when_tmux_liveness_is_unknown(tmp_path):
    # F16: an unconfirmed tmux state must refuse honestly, never guess.
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 42, boot="entry-boot", claude=_claude())
    tmux = FakeTmux(live=None)
    ctrl, flags = _idle_ctrl_flags()
    res = ops.reopen(store, archive, tmux, ctrl, flags, FakeBoot(), FakeProbe(), 42, _NOW, grace=0.1, remote_control=True)
    assert not res.ok
    assert "cannot determine" in res.message.lower()
    assert tmux.created == []
    assert store.read(42)  # untouched


# --- _open_tab (honesty when no spawner is available) ----------------------

def test_open_tab_no_spawner_gives_the_attach_command():
    msg, _landed = ops._open_tab(None, "crr-8a1b2c3d")
    assert msg == " (no tab spawner on this host — attach with: tmux attach -t crr-8a1b2c3d)"


def test_open_tab_does_not_reprobe_availability():
    """_open_tab must NOT call available() — the caller already checked.

    Re-probing on every invocation caused N wt.exe --version calls (one per
    session), each opening a GUI help window on Windows Terminal (#100).
    """
    spawner = FakeTabSpawner(available=False)
    suffix, landed = ops._open_tab(spawner, "crr-8a1b2c3d")
    assert landed is True
    assert "opened in a new tab" in suffix


def test_open_tab_reports_whether_a_tab_actually_landed():
    # [user request, 2026-08-09] "the tab is not convenience — if I am clicking
    # reopen I want the tab." Callers cannot honour that while _open_tab only
    # returns prose; it must say whether one appeared.
    spawner = FakeTabSpawner()
    suffix, landed = ops._open_tab(spawner, "crr-8a1b2c3d")
    assert landed is True
    assert "opened in a new tab" in suffix

    suffix, landed = ops._open_tab(FakeTabSpawner(fail=True), "crr-8a1b2c3d")
    assert landed is False

    suffix, landed = ops._open_tab(None, "crr-8a1b2c3d")
    assert landed is False


class _TitleTmux(FakeTmux):
    def __init__(self, events, live=()):
        super().__init__(live=live)
        self.events = events

    def forward_title(self, name):
        self.events.append(("forward_title", name))


class _OrderedTab(FakeTabSpawner):
    def __init__(self, events):
        super().__init__()
        self.events = events

    def open_tab(self, argv, cwd=None):
        self.events.append(("open_tab", argv[-1]))
        super().open_tab(argv, cwd)


def test_open_tab_forwards_the_conversation_title_first():
    # A reopened tab should carry the conversation's name, not "wsl.exe":
    # tmux must be told to pass the pane title out BEFORE the tab attaches
    # (this also covers sessions that were already running).
    events = []
    ops._open_tab(_OrderedTab(events), "crr-8a1b2c3d", tmux=_TitleTmux(events))
    assert events == [("forward_title", "crr-8a1b2c3d"), ("open_tab", "crr-8a1b2c3d")]


def test_open_tab_survives_a_failing_forward_title():
    # Cosmetic only: a failing forward_title must not stop the tab.
    class _Boom(FakeTmux):
        def forward_title(self, name):
            raise RuntimeError("tmux gone")

    suffix, landed = ops._open_tab(FakeTabSpawner(), "crr-8a1b2c3d", tmux=_Boom())
    assert landed is True


# --- Finding 5: unconfirmed launches must not read as verified successes --
#
# The spec's bolded constraint: "Do not let a fire-and-forget launch
# masquerade as a verified success." The store already honors it
# (launched, unconfirmed); the user-facing MESSAGE did not. landed/degraded
# must stay unchanged — rescue-check disables the spawner after the first
# degraded result, which would kill tabs for every remaining session.

def test_open_tab_confirmed_launch_reports_plain_success():
    class _ConfirmedTabSpawner(FakeTabSpawner):
        last_confirmed = True

    suffix, landed = ops._open_tab(_ConfirmedTabSpawner(), "crr-8a1b2c3d")
    assert landed is True
    assert suffix == " (opened in a new tab)"


def test_open_tab_unconfirmed_launch_says_so_but_still_lands():
    class _UnconfirmedTabSpawner(FakeTabSpawner):
        last_confirmed = False

    suffix, landed = ops._open_tab(_UnconfirmedTabSpawner(), "crr-8a1b2c3d")
    assert landed is True  # NOT flipped — rescue-check would disable the spawner
    assert "could not confirm" in suffix
    assert "tmux attach -t crr-8a1b2c3d" in suffix


def test_open_tab_success_survives_a_tab_health_write_failure(tmp_path):
    """Finding 1: record_from_spawner's OSError (read-only/full state dir)
    sat INSIDE the success try-block, so it fell into `except Exception`,
    which recorded again (raising again, propagating) instead of reporting
    the tab that actually opened. Swallowing OSError in record_from_spawner
    must restore the honest "opened in a new tab" success message."""
    from crr.core import tab_health

    class _TieredTabSpawner(FakeTabSpawner):
        last_tier = tab_health.TIER_WT
        last_confirmed = True

    class _RaisingStore:
        def record(self, tier, detail="", *, now, boot_id):
            raise OSError("no space left on device")

    suffix, landed = ops._open_tab(_TieredTabSpawner(), "crr-8a1b2c3d",
                                    tab_health=_RaisingStore(), now=_NOW, boot_id="b1")
    assert landed is True
    assert "opened in a new tab" in suffix


def test_open_tab_generic_failure_records_the_error_as_the_detail(tmp_path):
    """Finding 7: a total-failure record's detail must name the real error,
    not stay forced-empty — that is what makes doctor's "[warn] naming the
    last error" branch reachable in production."""
    from crr.core import tab_health

    class _FailingTieredSpawner(FakeTabSpawner):
        last_tier = tab_health.TIER_NONE
        last_confirmed = False

        def open_tab(self, argv, cwd=None):
            raise OSError("wt.exe ENOEXEC")

    store = tab_health.TabHealthStore(tmp_path)
    ops._open_tab(_FailingTieredSpawner(), "crr-8a1b2c3d",
                  tab_health=store, now=_NOW, boot_id="b1")
    assert store.read()["detail"] == "wt.exe ENOEXEC"


def test_reopen_is_degraded_when_a_tab_was_expected_and_missed(tmp_path):
    # A revival with no tab, on a host that HAS tabs, is not a plain success.
    store, archive, tmux = JournalStore(tmp_path), ArchiveStore(tmp_path), FakeTmux()
    _seed(store, 42, boot="OLD", claude=_claude())
    ctrl, flags = _idle_ctrl_flags()
    res = ops.reopen(store, archive, tmux, ctrl, flags, FakeBoot("NEW"), FakeProbe(alive=False),
                     42, _NOW, grace=0.1, remote_control=True,
                     tab_spawner=FakeTabSpawner(fail=True), tabs_expected=True)
    assert res.ok is True          # the session IS alive — never report otherwise
    assert res.degraded is True
    assert "tmux attach -t" in res.message


def test_reopen_is_not_degraded_where_the_host_has_no_tabs(tmp_path):
    # Headless Linux / SSH / a systemd timer can never open a tab; saying
    # "degraded" every time would make the signal meaningless.
    store, archive, tmux = JournalStore(tmp_path), ArchiveStore(tmp_path), FakeTmux()
    _seed(store, 42, boot="OLD", claude=_claude())
    ctrl, flags = _idle_ctrl_flags()
    res = ops.reopen(store, archive, tmux, ctrl, flags, FakeBoot("NEW"), FakeProbe(alive=False),
                     42, _NOW, grace=0.1, remote_control=True,
                     tab_spawner=None, tabs_expected=False)
    assert res.ok is True
    assert res.degraded is False


def test_reopen_is_not_degraded_when_the_tab_opens(tmp_path):
    store, archive, tmux = JournalStore(tmp_path), ArchiveStore(tmp_path), FakeTmux()
    _seed(store, 42, boot="OLD", claude=_claude())
    ctrl, flags = _idle_ctrl_flags()
    res = ops.reopen(store, archive, tmux, ctrl, flags, FakeBoot("NEW"), FakeProbe(alive=False),
                     42, _NOW, grace=0.1, remote_control=True,
                     tab_spawner=FakeTabSpawner(), tabs_expected=True)
    assert res.ok is True
    assert res.degraded is False


def test_ghost_reopen_with_no_tmux_session_at_all_is_degraded(tmp_path):
    # Getting NEITHER a tmux session nor a tab is worse than losing only the
    # tab, so it must not be the one outcome that still reads as plain green.
    # Not gated on tabs_expected: a missing tmux session matters on every
    # host, headless included.
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    boot, probe = _ghost(store, 42)
    tmux = FakeTmux(fail_spawn=True)
    ctrl, flags = FakeController(groups=[]), FakeFlags()
    res = ops.reopen(store, archive, tmux, ctrl, flags, boot, probe, 42, _NOW,
                     grace=0.1, remote_control=True, tab_spawner=None, tabs_expected=False)
    assert res.ok is True          # the conversation IS preserved in the archive
    assert res.degraded is True    # ...but nothing the user clicked for happened
    assert "watchdog will revive it" in res.message


def test_opresult_defaults_to_not_degraded():
    # Every other op constructs OpResult(ok, message) — none of them regress.
    assert ops.OpResult(True, "x").degraded is False


# --- reopen LIVE-with-tmux (tab attach, no revival) -----------------------

def test_reopen_live_with_tmux_kills_and_relaunches(tmp_path):
    """A LIVE session with a tmux_session kills the old session and relaunches."""
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 42, boot="same-boot", claude=_claude())
    name = f"crr-{_SID}"
    entry = store.read(42)
    entry["tmux_session"] = name
    store.write(entry)
    tmux = FakeTmux(live={name}, session_pids={name: 42})
    tab = FakeTabSpawner()
    ctrl, flags = _idle_ctrl_flags()
    res = ops.reopen(store, archive, tmux, ctrl, flags, FakeBoot("same-boot"),
                     FakeProbe(alive=True, tty=True), 42, _NOW,
                     grace=0.1, remote_control=True,
                     tab_spawner=tab, tabs_expected=True,
                     crr_bin="/usr/bin/crr")
    assert res.ok is True
    assert tmux.killed == [name]
    assert len(tmux.created) == 1
    assert tab.opened


def test_reopen_live_with_tmux_relaunches_with_skip_permissions(tmp_path):
    """Reopen on LIVE+tmux with skip_permissions includes the flag in argv."""
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 42, boot="same-boot", claude=_claude(skip_permissions=True))
    name = f"crr-{_SID}"
    entry = store.read(42)
    entry["tmux_session"] = name
    store.write(entry)
    tmux = FakeTmux(live={name}, session_pids={name: 42})
    tab = FakeTabSpawner()
    ctrl, flags = _idle_ctrl_flags()
    res = ops.reopen(store, archive, tmux, ctrl, flags, FakeBoot("same-boot"),
                     FakeProbe(alive=True, tty=True), 42, _NOW,
                     grace=0.1, remote_control=True,
                     tab_spawner=tab, tabs_expected=True,
                     crr_bin="/usr/bin/crr")
    assert res.ok
    _, _, argv = tmux.created[0]
    assert "--dangerously-skip-permissions" in argv


def test_reopen_live_with_tmux_works_even_when_pid_mismatches(tmp_path):
    """The pid-ownership check was dropped — reopen works even when the tmux
    session's pid doesn't match the journaled pid."""
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 42, boot="same-boot", claude=_claude())
    name = f"crr-{_SID}"
    entry = store.read(42)
    entry["tmux_session"] = name
    store.write(entry)
    # session_pids says 999, journaled pid is 42 — mismatch
    tmux = FakeTmux(live={name}, session_pids={name: 999})
    tab = FakeTabSpawner()
    ctrl, flags = _idle_ctrl_flags()
    res = ops.reopen(store, archive, tmux, ctrl, flags, FakeBoot("same-boot"),
                     FakeProbe(alive=True, tty=True), 42, _NOW,
                     grace=0.1, remote_control=True,
                     tab_spawner=tab, tabs_expected=True,
                     crr_bin="/usr/bin/crr")
    assert res.ok is True
    assert tab.opened


def test_reopen_live_without_tmux_no_groups_fails(tmp_path):
    """LIVE bare shell with no claude groups found fails gracefully."""
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 42, boot="same-boot", claude=_claude())
    ctrl, flags = _idle_ctrl_flags()  # groups=[]
    res = ops.reopen(store, archive, FakeTmux(), ctrl, flags, FakeBoot("same-boot"),
                     FakeProbe(alive=True, tty=True), 42, _NOW,
                     grace=0.1, remote_control=True)
    assert not res.ok
    assert "no running claude" in res.message


def test_reopen_live_with_tmux_degraded_when_tab_fails(tmp_path):
    """Tab failure on a LIVE-with-tmux is degraded, not a hard failure."""
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 42, boot="same-boot", claude=_claude())
    name = f"crr-{_SID}"
    entry = store.read(42)
    entry["tmux_session"] = name
    store.write(entry)
    tmux = FakeTmux(live={name}, session_pids={name: 42})
    tab = FakeTabSpawner(fail=True)
    ctrl, flags = _idle_ctrl_flags()
    res = ops.reopen(store, archive, tmux, ctrl, flags, FakeBoot("same-boot"),
                     FakeProbe(alive=True, tty=True), 42, _NOW,
                     grace=0.1, remote_control=True,
                     tab_spawner=tab, tabs_expected=True,
                     crr_bin="/usr/bin/crr")
    assert res.ok is True
    assert res.degraded is True
    assert "tmux attach -t" in res.message


def test_reopen_live_with_tmux_does_not_archive_or_touch_flags(tmp_path):
    """LIVE-with-tmux restart does not archive, touch flags, or signal groups."""
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 42, boot="same-boot", claude=_claude())
    name = f"crr-{_SID}"
    entry = store.read(42)
    entry["tmux_session"] = name
    store.write(entry)
    tmux = FakeTmux(live={name}, session_pids={name: 42})
    tab = FakeTabSpawner()
    ctrl, flags = FakeController(groups=[200]), FakeFlags()
    res = ops.reopen(store, archive, tmux, ctrl, flags, FakeBoot("same-boot"),
                     FakeProbe(alive=True, tty=True), 42, _NOW,
                     grace=0.1, remote_control=True,
                     tab_spawner=tab, tabs_expected=True,
                     crr_bin="/usr/bin/crr")
    assert res.ok
    assert ctrl.terminated == []
    assert flags.armed == {}
    assert archive.scan().records == []
    assert store.read(42)  # entry still exists


# --- reopen restart=False (#189: the login restore attaches, never restarts)
#
# [live bug, 2026-11-12] After a reboot the watchdog revived 8 sessions into
# detached tmux, healthy. At login `crr rescue-check` reopened each one, and
# the LIVE-with-tmux branch (#117) killed the session and spawned a new one.
# The login restore only needs a tab on what is already running.

def _live_in_tmux(store, name=f"crr-{_SID}"):
    _seed(store, 42, boot="same-boot", claude=_claude())
    entry = store.read(42)
    entry["tmux_session"] = name
    store.write(entry)
    return name


def test_reopen_without_restart_opens_a_tab_on_the_running_session(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    name = _live_in_tmux(store)
    before = store.read(42)
    tmux = FakeTmux(live={name}, session_pids={name: 42})
    tab = FakeTabSpawner()
    ctrl, flags = FakeController(groups=[200]), FakeFlags()
    res = ops.reopen(store, archive, tmux, ctrl, flags, FakeBoot("same-boot"),
                     FakeProbe(alive=True, tty=True), 42, _NOW,
                     grace=0.1, remote_control=True,
                     tab_spawner=tab, tabs_expected=True,
                     crr_bin="/usr/bin/crr", restart=False)
    assert res.ok is True
    assert res.degraded is False
    assert tmux.killed == []          # the running claude is left alone
    assert tmux.created == []         # and no second one is started
    assert tab.opened == [(["tmux", "attach", "-t", name], None)]
    assert ctrl.terminated == [] and flags.armed == {}
    assert archive.scan().records == []
    assert store.read(42) == before   # nothing to record: nothing changed
    assert "restarted" not in res.message
    assert name in res.message


def test_reopen_without_restart_is_degraded_when_the_tab_fails(tmp_path):
    # Same tab honesty as every other reopen: the session is there, the tab
    # isn't, so say how to get in.
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    name = _live_in_tmux(store)
    tmux = FakeTmux(live={name}, session_pids={name: 42})
    ctrl, flags = _idle_ctrl_flags()
    res = ops.reopen(store, archive, tmux, ctrl, flags, FakeBoot("same-boot"),
                     FakeProbe(alive=True, tty=True), 42, _NOW,
                     grace=0.1, remote_control=True,
                     tab_spawner=FakeTabSpawner(fail=True), tabs_expected=True,
                     restart=False)
    assert res.ok is True
    assert res.degraded is True
    assert f"tmux attach -t {name}" in res.message
    assert tmux.killed == [] and tmux.created == []


@pytest.mark.parametrize("tmux_session", [None, f"crr-{_SID}"])
def test_reopen_without_restart_never_signals_a_live_claude_outside_tmux(tmp_path, tmux_session):
    # LIVE with no live tmux session (none recorded, or it vanished between
    # rescue-check's scan and this call): the restart path would signal
    # claude. Without restart there is nothing to attach to, so refuse and
    # leave it running.
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 42, boot="same-boot", claude=_claude())
    if tmux_session:
        entry = store.read(42)
        entry["tmux_session"] = tmux_session
        store.write(entry)
    before = store.read(42)
    tmux = FakeTmux(live=())
    tab = FakeTabSpawner()
    ctrl, flags = FakeController(groups=[200]), FakeFlags()
    res = ops.reopen(store, archive, tmux, ctrl, flags, FakeBoot("same-boot"),
                     FakeProbe(alive=True, tty=True), 42, _NOW,
                     grace=0.1, remote_control=True,
                     tab_spawner=tab, tabs_expected=True, restart=False)
    assert res.ok is False
    assert ctrl.terminated == [] and ctrl.group_calls == []
    assert flags.armed == {}
    assert tmux.killed == [] and tmux.created == [] and tab.opened == []
    assert store.read(42) == before
    assert "left it running" in res.message


def test_open_tab_failed_spawn_still_gives_the_attach_command():
    # [live bug, 2026-08-09] On WSL with the WSLInterop binfmt handler
    # unregistered, wt.exe is on PATH but cannot exec: the spawn raises
    # OSError(errno 8) and reopen reported only "(tab spawn failed: [Errno 8]
    # Exec format error: 'wt.exe')". The revival was durable and the session
    # attachable the whole time, so this branch owes the same manual fallback
    # the unavailable-spawner branch gives — the errno alone reads as a dead end.
    msg, _landed = ops._open_tab(FakeTabSpawner(fail=True), "crr-8a1b2c3d")
    assert "osascript boom" in msg  # the cause is still reported, never swallowed
    assert "tmux attach -t crr-8a1b2c3d" in msg


# --- reopen (GHOST) — user request 2026-07-30 mobile rescue path ----------

def _ghost(store, pid):
    # same boot + alive + no controlling tty -> classify ghost
    _seed(store, pid, boot="B", claude=_claude())
    return FakeBoot("B"), FakeProbe(alive=True, tty=False)


def _ghost_in_tmux(store, pid, name=f"crr-{_SID}"):
    boot, probe = _ghost(store, pid)
    entry = store.read(pid)
    entry["tmux_session"] = name
    store.write(entry)
    return boot, probe, name


def test_reopen_ghost_without_restart_only_opens_a_tab(tmp_path):
    # (#189) has_controlling_tty answers "no tty" when `ps` times out, so a
    # slow ps at login turns a healthy revived session into a GHOST. The
    # login restore must not kill or archive on that say-so.
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    boot, probe, name = _ghost_in_tmux(store, 42)
    before = store.read(42)
    tmux = FakeTmux(live={name})
    tab = FakeTabSpawner()
    ctrl, flags = FakeController(groups=[200]), FakeFlags()
    res = ops.reopen(store, archive, tmux, ctrl, flags, boot, probe, 42, _NOW,
                     grace=0.1, remote_control=True,
                     tab_spawner=tab, tabs_expected=True, restart=False)
    assert res.ok is True and res.degraded is False
    assert tab.opened == [(["tmux", "attach", "-t", name], None)]
    assert ctrl.terminated == [] and ctrl.group_calls == []
    assert flags.armed == {}
    assert archive.scan().records == []
    assert store.read(42) == before
    assert tmux.killed == [] and tmux.created == []
    assert name in res.message


def test_reopen_ghost_without_restart_is_degraded_when_the_tab_fails(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    boot, probe, name = _ghost_in_tmux(store, 42)
    ctrl, flags = FakeController(groups=[200]), FakeFlags()
    res = ops.reopen(store, archive, FakeTmux(live={name}), ctrl, flags, boot, probe, 42,
                     _NOW, grace=0.1, remote_control=True,
                     tab_spawner=FakeTabSpawner(fail=True), tabs_expected=True,
                     restart=False)
    assert res.ok is True and res.degraded is True
    assert f"tmux attach -t {name}" in res.message
    assert ctrl.terminated == [] and flags.armed == {}


@pytest.mark.parametrize("in_tmux", [False, True])
def test_reopen_ghost_without_restart_and_no_live_tmux_is_refused(tmp_path, in_tmux):
    # No tmux session to attach to (none recorded, or not running): refuse
    # and touch nothing.
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    if in_tmux:
        boot, probe, _name = _ghost_in_tmux(store, 42)
    else:
        boot, probe = _ghost(store, 42)
    before = store.read(42)
    tmux = FakeTmux(live=())
    tab = FakeTabSpawner()
    ctrl, flags = FakeController(groups=[200]), FakeFlags()
    res = ops.reopen(store, archive, tmux, ctrl, flags, boot, probe, 42, _NOW,
                     grace=0.1, remote_control=True,
                     tab_spawner=tab, tabs_expected=True, restart=False)
    assert res.ok is False
    assert ctrl.terminated == [] and ctrl.group_calls == []
    assert flags.armed == {}
    assert archive.scan().records == []
    assert store.read(42) == before
    assert tmux.killed == [] and tmux.created == [] and tab.opened == []


def test_reopen_ghost_kills_flags_archives_and_spawns(tmp_path):
    """[user request 2026-07-30] a ghost's conversation must be rescuable
    from the dashboard: close-flag the orphan wrapper, kill claude's group,
    preserve to archive as ghost-restored, revive into detached tmux."""
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    boot, probe = _ghost(store, 42)
    ctrl, flags, tmux = FakeController(groups=[200]), FakeFlags(), FakeTmux()
    res = ops.reopen(store, archive, tmux, ctrl, flags, boot, probe, 42, _NOW, grace=0.1, remote_control=True)
    assert res.ok, res.message
    assert flags.read(42)[:2] == ("close", None)       # armed and retained
    assert ctrl.terminated == [(200, 0.1)]
    rec = archive.read(_SID)
    assert rec["reason"] == "ghost-restored"
    assert rec["entry"]["tmux_session"] == f"crr-{_SID}"
    with pytest.raises(KeyError):
        store.read(42)                                # delisted
    assert tmux.created == [(
        f"crr-{_SID}", "/p42",
        ["claude", "--resume", _SID, "--remote-control", "p42"],
    )]


def test_reopen_ghost_without_claude_group_spawns_without_flag(tmp_path):
    # groups=[] -> claude is already dead: no flag armed, still archived +
    # delisted + spawned (never arm a flag without a landing kill).
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    boot, probe = _ghost(store, 42)
    ctrl, flags, tmux = FakeController(groups=[]), FakeFlags(), FakeTmux()
    res = ops.reopen(store, archive, tmux, ctrl, flags, boot, probe, 42, _NOW, grace=0.1, remote_control=True)
    assert res.ok, res.message
    assert flags.read(42) is None
    assert archive.read(_SID)["reason"] == "ghost-restored"
    with pytest.raises(KeyError):
        store.read(42)
    assert tmux.created


def test_reopen_ghost_kill_failure_leaves_everything_untouched(tmp_path):
    # groups=[200], terminate raises OSError -> not ok, flag cleared,
    # entry still present, nothing archived, nothing spawned.
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    boot, probe = _ghost(store, 42)
    ctrl = FakeController(groups=[200], raise_for={200: OSError("nope")})
    flags, tmux = FakeFlags(), FakeTmux()
    res = ops.reopen(store, archive, tmux, ctrl, flags, boot, probe, 42, _NOW, grace=0.1, remote_control=True)
    assert not res.ok
    assert flags.read(42) is None            # rolled back: no kill landed
    assert store.read(42)                    # entry untouched
    with pytest.raises(KeyError):
        archive.read(_SID)                   # nothing archived
    assert tmux.created == []                # nothing spawned


def test_reopen_ghost_spawn_failure_still_preserves(tmp_path):
    # tmux.new_detached_session raises -> res.ok is True (preservation
    # succeeded), message mentions the watchdog will revive; archive record
    # exists.
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    boot, probe = _ghost(store, 42)
    ctrl, flags = FakeController(groups=[200]), FakeFlags()
    tmux = FakeTmux(fail_spawn=True)
    res = ops.reopen(store, archive, tmux, ctrl, flags, boot, probe, 42, _NOW, grace=0.1, remote_control=True)
    assert res.ok is True
    assert "watchdog" in res.message.lower()
    assert archive.read(_SID)["reason"] == "ghost-restored"
    with pytest.raises(KeyError):
        store.read(42)


def test_reopen_ghost_already_running_does_not_respawn(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    boot, probe = _ghost(store, 42)
    name = f"crr-{_SID}"
    ctrl, flags, tmux = FakeController(groups=[200]), FakeFlags(), FakeTmux(live={name})
    res = ops.reopen(store, archive, tmux, ctrl, flags, boot, probe, 42, _NOW, grace=0.1, remote_control=True)
    assert res.ok, res.message
    assert tmux.created == []  # already up, not respawned
    assert archive.read(_SID)["reason"] == "ghost-restored"


def test_reopen_ghost_refuses_when_tmux_liveness_is_unknown(tmp_path):
    # F16: the unknown-liveness refusal must happen BEFORE the ghost
    # branch's kill+archive steps, not after — those are irreversible
    # (a kill can't be undone), so the refusal has to land earlier.
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    boot, probe = _ghost(store, 42)
    ctrl, flags, tmux = FakeController(groups=[200]), FakeFlags(), FakeTmux(live=None)
    res = ops.reopen(store, archive, tmux, ctrl, flags, boot, probe, 42, _NOW, grace=0.1, remote_control=True)
    assert not res.ok
    assert "cannot determine" in res.message.lower()
    assert ctrl.terminated == []          # never reached the kill step
    assert flags.armed == {}
    assert store.read(42)                 # entry untouched
    with pytest.raises(KeyError):
        archive.read(_SID)                # nothing archived


# --- detmux ----------------------------------------------------------------

def _seed_parked(store, pid, name, *, boot="entry-boot"):
    _seed(store, pid, boot=boot, claude=_claude())
    e = store.read(pid)
    e["tmux_session"] = name
    store.write(e)


def test_detmux_archives_and_delists_the_entry(tmp_path):
    # The reviver owns tmux_session (its reset branch re-parks a cleared
    # field within one watchdog pass and would later resurrect the
    # conversation) — successful detmux must take the entry out of crr's
    # management entirely: archive (reason "untracked" — terminology change:
    # detmux -> untrack), then delist.
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed_parked(store, 42, "crr-8a1b2c3d")
    tab = FakeTabSpawner()
    res = ops.detmux(store, archive, FakeTmux(live={"crr-8a1b2c3d"}), FakeBoot(), FakeProbe(),
                     42, _NOW, tab_spawner=tab)
    assert res.ok, res.message
    assert tab.opened == [(["tmux", "attach", "-t", "crr-8a1b2c3d"], None)]
    with pytest.raises(KeyError):
        store.read(42)
    records = archive.scan().records
    assert len(records) == 1
    assert records[0]["reason"] == "untracked"
    assert records[0]["entry"]["pid"] == 42


def test_detmux_delists_a_claude_less_parked_entry_without_archiving(tmp_path):
    # pid-reuse shape: an entry can carry a tmux_session with no claude
    # session attached. Mirrors dismiss's claude-less delist-without-archive.
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 42, claude=None)
    e = store.read(42)
    e["tmux_session"] = "crr-8a1b2c3d"
    store.write(e)
    tab = FakeTabSpawner()
    res = ops.detmux(store, archive, FakeTmux(live={"crr-8a1b2c3d"}), FakeBoot(), FakeProbe(),
                     42, _NOW, tab_spawner=tab)
    assert res.ok, res.message
    with pytest.raises(KeyError):
        store.read(42)
    assert archive.scan().records == []


def test_detmux_leaves_the_reviver_nothing_to_repark(tmp_path):
    # Locks the finding's regression: after a successful detmux, the
    # reviver must find nothing to re-park or resurrect for this session.
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed_parked(store, 42, "crr-8a1b2c3d")
    tab = FakeTabSpawner()
    res = ops.detmux(store, archive, FakeTmux(live={"crr-8a1b2c3d"}), FakeBoot(), FakeProbe(),
                     42, _NOW, tab_spawner=tab)
    assert res.ok, res.message

    tmux = FakeTmux(live={"crr-8a1b2c3d"})
    outcome = revive_crashed(
        store.scan().entries, FakeBoot(), FakeProbe(), tmux, store, archive,
        max_strikes=3, now=_NOW, remote_control_enabled=True,
    )
    assert outcome.revived == []
    assert tmux.created == []


def test_detmux_refuses_missing_entry(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    res = ops.detmux(store, archive, FakeTmux(), FakeBoot(), FakeProbe(), 999, _NOW,
                     tab_spawner=FakeTabSpawner())
    assert not res.ok and "no session" in res.message


def test_detmux_refuses_a_live_shell_wearing_an_inherited_tmux_name(tmp_path):
    """[bug 2026-07-29] DESIGN: ALL session ops are classifier-gated. A live
    shell that inherited tmux_session via same-boot pid preservation must not
    be archived+delisted out of crr management."""
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed_parked(store, 42, "crr-8a1b2c3d", boot="same-boot")
    tab = FakeTabSpawner()
    res = ops.detmux(store, archive, FakeTmux(live={"crr-8a1b2c3d"}),
                     FakeBoot("same-boot"), FakeProbe(alive=True, tty=True),
                     42, _NOW, tab_spawner=tab)
    assert not res.ok
    assert "not parked" in res.message
    assert store.read(42)                  # entry untouched
    assert tab.opened == []                # no tab opened


def test_detmux_refuses_unparked_session(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 42, claude=_claude())
    res = ops.detmux(store, archive, FakeTmux(), FakeBoot(), FakeProbe(), 42, _NOW,
                     tab_spawner=FakeTabSpawner())
    assert not res.ok and "not tmux-parked" in res.message


def test_detmux_refuses_when_tmux_session_is_gone(tmp_path):
    # Liveness comes from tmux, never the stored field (reviver lesson);
    # a stale field refuses and mutates nothing.
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed_parked(store, 42, "crr-8a1b2c3d")
    res = ops.detmux(store, archive, FakeTmux(live=set()), FakeBoot(), FakeProbe(), 42, _NOW,
                     tab_spawner=FakeTabSpawner())
    assert not res.ok and "gone" in res.message
    assert store.read(42)["tmux_session"] == "crr-8a1b2c3d"


def test_detmux_refuses_when_tmux_liveness_is_unknown(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed_parked(store, 42, "crr-8a1b2c3d")
    tab = FakeTabSpawner()
    res = ops.detmux(store, archive, FakeTmux(live=None), FakeBoot(), FakeProbe(), 42, _NOW,
                     tab_spawner=tab)
    assert not res.ok
    assert "cannot determine" in res.message.lower()
    assert store.read(42)["tmux_session"] == "crr-8a1b2c3d"  # untouched
    assert tab.opened == []


def test_detmux_requires_a_tab_spawner(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed_parked(store, 42, "crr-8a1b2c3d")
    res = ops.detmux(store, archive, FakeTmux(live={"crr-8a1b2c3d"}), FakeBoot(), FakeProbe(),
                     42, _NOW, tab_spawner=None)
    assert not res.ok and "no terminal tab spawner" in res.message
    assert store.read(42)["tmux_session"] == "crr-8a1b2c3d"


def test_detmux_spawn_failure_keeps_bookkeeping(tmp_path):
    # The tab IS the operation: a spawn failure fails the op and the card
    # must keep offering the button.
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed_parked(store, 42, "crr-8a1b2c3d")
    res = ops.detmux(store, archive, FakeTmux(live={"crr-8a1b2c3d"}), FakeBoot(), FakeProbe(),
                     42, _NOW, tab_spawner=FakeTabSpawner(fail=True))
    assert not res.ok and "failed to open a tab" in res.message
    assert store.read(42)["tmux_session"] == "crr-8a1b2c3d"


# --- tracked_resume_argv (pure) ----------------------------------------------
#
# untmux relaunches through a crr-shimmed INTERACTIVE shell so the shell
# self-registers and the conversation is tracked again as a plain (non-tmux)
# window (#33). The command is `claude --resume <sid>` run as the shim's own
# `claude` function (which fires claude-resume + injects the rc args), NOT
# `command claude` — so no --remote-control is baked in here.

def test_tracked_resume_argv_fish_stays_interactive_after_the_command():
    e = {"claude": {"session_id": _SID}, "shell": "fish"}
    assert ops.tracked_resume_argv(e) == [
        "fish", "-i", "-C", f"status job-control full; claude --resume {_SID}",
    ]


def test_tracked_resume_argv_fish_gives_claude_its_own_process_group():
    # fish runs a -C command before it turns job control on, so claude
    # landed in fish's own group: autokick never matched it (read "unknown")
    # and kick found "no running claude process". The prefix is proven
    # against a real fish in test_adapters.py.
    e = {"claude": {"session_id": _SID}, "shell": "fish"}
    assert ops.tracked_resume_argv(e)[3].startswith(ops.FISH_OWN_JOB_GROUP)


def test_tracked_resume_argv_bash_runs_in_an_interactive_shell():
    e = {"claude": {"session_id": _SID}, "shell": "bash"}
    assert ops.tracked_resume_argv(e) == ["bash", "-i", "-c", f"claude --resume {_SID}"]


def test_tracked_resume_argv_zsh_runs_in_an_interactive_shell():
    e = {"claude": {"session_id": _SID}, "shell": "zsh"}
    assert ops.tracked_resume_argv(e) == ["zsh", "-i", "-c", f"claude --resume {_SID}"]


def test_tracked_resume_argv_defaults_to_bash_for_an_unknown_shell():
    # An adopted/filler shell must still produce a runnable, shim-sourcing
    # shell rather than exec a shell named "" or "tab".
    for shell in ("", "tab", None):
        e = {"claude": {"session_id": _SID}, "shell": shell}
        assert ops.tracked_resume_argv(e)[0] == "bash"


def test_tracked_resume_argv_includes_skip_permissions_when_set():
    e = {"claude": {"session_id": _SID, "skip_permissions": True}, "shell": "fish"}
    assert ops.tracked_resume_argv(e) == [
        "fish", "-i", "-C",
        f"status job-control full; claude --resume {_SID} --dangerously-skip-permissions",
    ]


def test_tracked_resume_argv_omits_skip_permissions_when_false():
    e = {"claude": {"session_id": _SID, "skip_permissions": False}, "shell": "fish"}
    argv = ops.tracked_resume_argv(e)
    assert "--dangerously-skip-permissions" not in " ".join(argv)


def test_tracked_resume_argv_omits_skip_permissions_for_v1_entry():
    e = {"claude": {"session_id": _SID}, "shell": "bash"}
    argv = ops.tracked_resume_argv(e)
    assert "--dangerously-skip-permissions" not in " ".join(argv)


# --- untmux ------------------------------------------------------------------
#
# Real un-tmux: kill the parked tmux session and relaunch the conversation in
# a crr-shimmed interactive shell (a plain, tracked, non-tmux window — #33).
# Same classifier/parked/live/spawner gates as detmux, same order — spawner
# refusal BEFORE the kill, so a missing spawner never destroys the tmux
# session. The old entry is archived+delisted BEFORE the spawn: leaving it
# journaled across the multi-second cold-terminal spawn would let a reviver
# pass re-park it into a fresh tmux session — a duplicate claude.

def test_untmux_kills_spawns_a_tracked_shell_and_delists_the_old_entry(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed_parked(store, 42, "crr-8a1b2c3d")  # _seed writes shell="zsh"
    tmux = FakeTmux(live={"crr-8a1b2c3d"})
    tab = FakeTabSpawner()
    res = ops.untmux(store, archive, tmux, FakeBoot(), FakeProbe(), 42, _NOW, tab_spawner=tab)
    assert res.ok, res.message
    assert tmux.killed == ["crr-8a1b2c3d"]
    # The tab runs a shimmed interactive shell resuming the sid — the new
    # shell self-registers, so crr tracks it again as a plain window.
    assert tab.opened == [(["zsh", "-i", "-c", f"claude --resume {_SID}"], "/p42")]
    # The dead parked entry is archived + delisted (the new tracked entry
    # arrives independently when the shimmed shell registers).
    with pytest.raises(KeyError):
        store.read(42)
    records = archive.scan().records
    assert len(records) == 1
    assert records[0]["reason"] == "untmuxed"
    assert records[0]["entry"]["pid"] == 42
    assert "un-tmuxed 42" in res.message
    assert "crr no longer manages it" not in res.message  # it DOES, now


def test_untmux_delists_before_it_spawns(tmp_path):
    # Ordering is load-bearing (#33): the old entry must be gone from the
    # journal BEFORE open_tab, or a reviver pass firing during the multi-
    # second terminal spawn would re-park it and create a duplicate claude.
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed_parked(store, 42, "crr-8a1b2c3d")
    tmux = FakeTmux(live={"crr-8a1b2c3d"})

    class _AssertDelistedTab(FakeTabSpawner):
        def open_tab(self, argv, cwd=None):
            with pytest.raises(KeyError):
                store.read(42)  # already delisted by the time we spawn
            super().open_tab(argv, cwd)

    res = ops.untmux(store, archive, tmux, FakeBoot(), FakeProbe(), 42, _NOW,
                     tab_spawner=_AssertDelistedTab())
    assert res.ok, res.message


def test_untmux_refuses_missing_entry(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    res = ops.untmux(store, archive, FakeTmux(), FakeBoot(), FakeProbe(), 999, _NOW,
                      tab_spawner=FakeTabSpawner())
    assert not res.ok and "no session" in res.message


def test_untmux_refuses_a_live_shell_wearing_an_inherited_tmux_name(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed_parked(store, 42, "crr-8a1b2c3d", boot="same-boot")
    tmux = FakeTmux(live={"crr-8a1b2c3d"})
    res = ops.untmux(store, archive, tmux, FakeBoot("same-boot"),
                      FakeProbe(alive=True, tty=True), 42, _NOW, tab_spawner=FakeTabSpawner())
    assert not res.ok
    assert "not parked" in res.message
    assert tmux.killed == []
    assert store.read(42)


def test_untmux_refuses_unparked_session(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 42, claude=_claude())
    res = ops.untmux(store, archive, FakeTmux(), FakeBoot(), FakeProbe(), 42, _NOW,
                      tab_spawner=FakeTabSpawner())
    assert not res.ok and "not tmux-parked" in res.message


def test_untmux_refuses_when_tmux_session_is_gone(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed_parked(store, 42, "crr-8a1b2c3d")
    res = ops.untmux(store, archive, FakeTmux(live=set()), FakeBoot(), FakeProbe(), 42, _NOW,
                      tab_spawner=FakeTabSpawner())
    assert not res.ok and "gone" in res.message
    assert store.read(42)["tmux_session"] == "crr-8a1b2c3d"


def test_untmux_refuses_when_tmux_liveness_is_unknown(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed_parked(store, 42, "crr-8a1b2c3d")
    tmux = FakeTmux(live=None)
    res = ops.untmux(store, archive, tmux, FakeBoot(), FakeProbe(), 42, _NOW,
                      tab_spawner=FakeTabSpawner())
    assert not res.ok
    assert "cannot determine" in res.message.lower()
    assert store.read(42)["tmux_session"] == "crr-8a1b2c3d"


def test_untmux_requires_a_tab_spawner_before_killing(tmp_path):
    # A missing spawner must refuse BEFORE any destructive step, so the
    # tmux session survives the refusal.
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed_parked(store, 42, "crr-8a1b2c3d")
    tmux = FakeTmux(live={"crr-8a1b2c3d"})
    res = ops.untmux(store, archive, tmux, FakeBoot(), FakeProbe(), 42, _NOW, tab_spawner=None)
    assert not res.ok and "no terminal tab spawner" in res.message
    assert tmux.killed == []
    assert store.read(42)["tmux_session"] == "crr-8a1b2c3d"


def test_untmux_kill_failure_leaves_entry_untouched(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed_parked(store, 42, "crr-8a1b2c3d")
    tmux = FakeTmux(live={"crr-8a1b2c3d"}, fail_kill=True)
    res = ops.untmux(store, archive, tmux, FakeBoot(), FakeProbe(), 42, _NOW,
                      tab_spawner=FakeTabSpawner())
    assert not res.ok
    assert "failed to kill" in res.message
    assert store.read(42)["tmux_session"] == "crr-8a1b2c3d"
    assert archive.scan().records == []


def test_untmux_spawn_failure_after_kill_delists_to_discoverable(tmp_path):
    # The entry is archived+delisted BEFORE the spawn (so a reviver pass
    # can't re-park it mid-spawn). If open_tab then fails, the conversation
    # is already archived "untmuxed" — which drops it out of the active
    # journal and back into Discoverable, where `discover --adopt` brings
    # it back. NOT retrack (refuses an "untmuxed" record).
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed_parked(store, 42, "crr-8a1b2c3d")
    tmux = FakeTmux(live={"crr-8a1b2c3d"})
    tab = FakeTabSpawner(fail=True)
    res = ops.untmux(store, archive, tmux, FakeBoot(), FakeProbe(), 42, _NOW, tab_spawner=tab)
    assert not res.ok
    assert tmux.killed == ["crr-8a1b2c3d"]
    assert "discoverable" in res.message.lower() and "adopt" in res.message.lower()
    assert "retrack" not in res.message.lower()
    with pytest.raises(KeyError):
        store.read(42)
    records = archive.scan().records
    assert len(records) == 1 and records[0]["reason"] == "untmuxed"


# --- tab-spawn health recording (spec 2026-08-29, Task 3) -------------------

def test_untmux_records_the_tier_that_opened_the_tab(tmp_path):
    """After untmux opens a tab, the tier it used is persisted."""
    from crr.core import tab_health
    tab_health_store = tab_health.TabHealthStore(tmp_path)

    class _TieredTabSpawner(FakeTabSpawner):
        last_tier = tab_health.TIER_AUMID
        last_confirmed = False

    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed_parked(store, 42, "crr-8a1b2c3d")
    tmux = FakeTmux(live={"crr-8a1b2c3d"})
    res = ops.untmux(store, archive, tmux, FakeBoot(), FakeProbe(), 42, _NOW,
                     tab_spawner=_TieredTabSpawner(), tab_health=tab_health_store)
    assert res.ok, res.message
    assert tab_health_store.read()["tier"] == tab_health.TIER_AUMID


def test_untmux_confirmed_launch_reports_plain_success(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed_parked(store, 42, "crr-8a1b2c3d")
    tmux = FakeTmux(live={"crr-8a1b2c3d"})
    res = ops.untmux(store, archive, tmux, FakeBoot(), FakeProbe(), 42, _NOW,
                     tab_spawner=FakeTabSpawner())
    assert res.ok, res.message
    assert "resumed in a tracked terminal window" in res.message


def test_untmux_unconfirmed_launch_says_so_but_still_succeeds(tmp_path):
    class _UnconfirmedTabSpawner(FakeTabSpawner):
        last_confirmed = False

    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed_parked(store, 42, "crr-8a1b2c3d")
    tmux = FakeTmux(live={"crr-8a1b2c3d"})
    res = ops.untmux(store, archive, tmux, FakeBoot(), FakeProbe(), 42, _NOW,
                     tab_spawner=_UnconfirmedTabSpawner())
    assert res.ok, res.message
    assert "could not confirm" in res.message


def test_recording_is_a_no_op_when_no_tab_health_store_is_given(tmp_path):
    """tab_health is optional — every existing ops.py caller/test that omits
    it keeps working exactly as before, and nothing is written to disk."""
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed_parked(store, 42, "crr-8a1b2c3d")
    tmux = FakeTmux(live={"crr-8a1b2c3d"})
    res = ops.untmux(store, archive, tmux, FakeBoot(), FakeProbe(), 42, _NOW,
                     tab_spawner=FakeTabSpawner())
    assert res.ok, res.message
    assert not (tmp_path / "tab_health.json").exists()


def test_detmux_records_the_tier_that_opened_the_tab(tmp_path):
    from crr.core import tab_health
    tab_health_store = tab_health.TabHealthStore(tmp_path)

    class _TieredTabSpawner(FakeTabSpawner):
        last_tier = tab_health.TIER_WT
        last_confirmed = True

    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed_parked(store, 42, "crr-8a1b2c3d")
    res = ops.detmux(store, archive, FakeTmux(live={"crr-8a1b2c3d"}), FakeBoot(), FakeProbe(),
                     42, _NOW, tab_spawner=_TieredTabSpawner(), tab_health=tab_health_store)
    assert res.ok, res.message
    assert tab_health_store.read()["tier"] == tab_health.TIER_WT


def test_detmux_confirmed_launch_reports_plain_success(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed_parked(store, 42, "crr-8a1b2c3d")
    res = ops.detmux(store, archive, FakeTmux(live={"crr-8a1b2c3d"}), FakeBoot(), FakeProbe(),
                     42, _NOW, tab_spawner=FakeTabSpawner())
    assert res.ok, res.message
    assert "attached crr-8a1b2c3d in a tab" in res.message


def test_detmux_unconfirmed_launch_says_so_but_still_succeeds(tmp_path):
    # Finding 5: a tier 2/3 fire-and-forget launch must not read as a
    # verified success. Only the message changes — ok/degraded stay as
    # they are today.
    class _UnconfirmedTabSpawner(FakeTabSpawner):
        last_confirmed = False

    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed_parked(store, 42, "crr-8a1b2c3d")
    res = ops.detmux(store, archive, FakeTmux(live={"crr-8a1b2c3d"}), FakeBoot(), FakeProbe(),
                     42, _NOW, tab_spawner=_UnconfirmedTabSpawner())
    assert res.ok, res.message
    assert "could not confirm" in res.message


def test_detmux_generic_failure_records_the_error_as_the_detail(tmp_path):
    """Finding 7, detmux's generic-failure branch specifically."""
    from crr.core import tab_health
    tab_health_store = tab_health.TabHealthStore(tmp_path)

    class _FailingTieredSpawner(FakeTabSpawner):
        last_tier = tab_health.TIER_NONE
        last_confirmed = False

        def open_tab(self, argv, cwd=None):
            raise OSError("wt.exe ENOEXEC")

    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed_parked(store, 42, "crr-8a1b2c3d")
    ops.detmux(store, archive, FakeTmux(live={"crr-8a1b2c3d"}), FakeBoot(), FakeProbe(),
               42, _NOW, tab_spawner=_FailingTieredSpawner(), tab_health=tab_health_store)
    assert tab_health_store.read()["detail"] == "wt.exe ENOEXEC"


def test_untmux_generic_failure_records_the_error_as_the_detail(tmp_path):
    """Finding 7, untmux's generic-failure branch specifically."""
    from crr.core import tab_health
    tab_health_store = tab_health.TabHealthStore(tmp_path)

    class _FailingTieredSpawner(FakeTabSpawner):
        last_tier = tab_health.TIER_NONE
        last_confirmed = False

        def open_tab(self, argv, cwd=None):
            raise OSError("wt.exe ENOEXEC")

    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed_parked(store, 42, "crr-8a1b2c3d")
    tmux = FakeTmux(live={"crr-8a1b2c3d"})
    ops.untmux(store, archive, tmux, FakeBoot(), FakeProbe(), 42, _NOW,
               tab_spawner=_FailingTieredSpawner(), tab_health=tab_health_store)
    assert tab_health_store.read()["detail"] == "wt.exe ENOEXEC"


def test_untmux_a_timed_out_spawn_does_not_overwrite_an_existing_record(tmp_path):
    """A TabSpawnTimeout's fate is unknown (#53) — it must not clobber the
    last known-good record with a same-shaped one from an unconfirmed spawn."""
    from crr.core import tab_health
    from crr.core.ports import TabSpawnTimeout
    tab_health_store = tab_health.TabHealthStore(tmp_path)
    tab_health_store.record(tab_health.TIER_WT, "", now="2026-08-29T11:00:00Z",
                             boot_id="b1")

    class _TimeoutSpawner(FakeTabSpawner):
        last_tier = tab_health.TIER_WT
        last_confirmed = False
        def open_tab(self, argv, cwd=None) -> None:
            raise TabSpawnTimeout(5)

    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed_parked(store, 42, "crr-8a1b2c3d")
    tmux = FakeTmux(live={"crr-8a1b2c3d"})
    ops.untmux(store, archive, tmux, FakeBoot(), FakeProbe(), 42, _NOW,
               tab_spawner=_TimeoutSpawner(), tab_health=tab_health_store)
    assert tab_health_store.read()["ts"] == "2026-08-29T11:00:00Z"


def test_detmux_a_timed_out_spawn_does_not_overwrite_an_existing_record(tmp_path):
    """Same hazard as above, but against detmux's NEW except-TabSpawnTimeout
    clause specifically — this must fail if that clause is missing or is
    placed after the broad `except Exception`."""
    from crr.core import tab_health
    from crr.core.ports import TabSpawnTimeout
    tab_health_store = tab_health.TabHealthStore(tmp_path)
    tab_health_store.record(tab_health.TIER_WT, "", now="2026-08-29T11:00:00Z",
                             boot_id="b1")

    class _TimeoutSpawner(FakeTabSpawner):
        last_tier = tab_health.TIER_WT
        last_confirmed = False
        def open_tab(self, argv, cwd=None) -> None:
            raise TabSpawnTimeout(5)

    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed_parked(store, 42, "crr-8a1b2c3d")
    ops.detmux(store, archive, FakeTmux(live={"crr-8a1b2c3d"}), FakeBoot(), FakeProbe(),
               42, _NOW, tab_spawner=_TimeoutSpawner(), tab_health=tab_health_store)
    assert tab_health_store.read()["ts"] == "2026-08-29T11:00:00Z"


# --- Finding 6: reopen is the busiest _open_tab call site (serves the
# CRASHED, GHOST, and LIVE-with-tmux branches) but had no tab-health tests
# of its own — mirroring the detmux/untmux pair above.

def test_reopen_records_the_tier_that_opened_the_tab(tmp_path):
    from crr.core import tab_health
    tab_health_store = tab_health.TabHealthStore(tmp_path)

    class _TieredTabSpawner(FakeTabSpawner):
        last_tier = tab_health.TIER_AUMID
        last_confirmed = False

    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 42, boot="entry-boot", claude=_claude())
    tmux = FakeTmux()
    ctrl, flags = _idle_ctrl_flags()
    res = ops.reopen(store, archive, tmux, ctrl, flags, FakeBoot(), FakeProbe(), 42, _NOW,
                     grace=0.1, tab_spawner=_TieredTabSpawner(), remote_control=True,
                     tab_health=tab_health_store)
    assert res.ok, res.message
    assert tab_health_store.read()["tier"] == tab_health.TIER_AUMID


def test_reopen_a_timed_out_spawn_does_not_overwrite_an_existing_record(tmp_path):
    """A TabSpawnTimeout's fate is unknown (#53) — it must not clobber the
    last known-good record with a same-shaped one from an unconfirmed
    spawn. Mirrors the detmux/untmux timeout tests above."""
    from crr.core import tab_health
    from crr.core.ports import TabSpawnTimeout
    tab_health_store = tab_health.TabHealthStore(tmp_path)
    tab_health_store.record(tab_health.TIER_WT, "", now="2026-08-29T11:00:00Z",
                             boot_id="b1")

    class _TimeoutSpawner(FakeTabSpawner):
        last_tier = tab_health.TIER_WT
        last_confirmed = False
        def open_tab(self, argv, cwd=None) -> None:
            raise TabSpawnTimeout(5)

    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 42, boot="entry-boot", claude=_claude())
    tmux = FakeTmux()
    ctrl, flags = _idle_ctrl_flags()
    ops.reopen(store, archive, tmux, ctrl, flags, FakeBoot(), FakeProbe(), 42, _NOW,
              grace=0.1, tab_spawner=_TimeoutSpawner(), remote_control=True,
              tab_health=tab_health_store)
    assert tab_health_store.read()["ts"] == "2026-08-29T11:00:00Z"


# --- retrack ------------------------------------------------------------------
#
# The undo of untrack/detmux: read the archive record, re-journal its entry,
# remove the record. Only records archived for that reason are eligible.

def _archive_untracked(archive, pid=42, reason="untracked", now=_NOW):
    entry = new_entry(
        pid=pid, cwd=f"/p{pid}", host="tmux", shell="zsh",
        boot_id="entry-boot", now=now, claude=_claude(),
    )
    archive.archive(entry, reason, now)
    return entry


def test_retrack_rejournals_and_removes_the_archive_record(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _archive_untracked(archive)
    res = ops.retrack(store, archive, _SID, _NOW)
    assert res.ok, res.message
    entry = store.read(42)
    assert entry["claude"]["session_id"] == _SID
    with pytest.raises(KeyError):
        archive.read(_SID)


def test_retrack_stamps_updated_with_now(tmp_path):
    # Re-journaling is itself a change to the entry — a stale `updated`
    # (still the pre-untrack timestamp) would misrepresent when the entry
    # last changed.
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _archive_untracked(archive, now=_NOW)
    later = "2026-07-25T00:00:00Z"
    ops.retrack(store, archive, _SID, later)
    assert store.read(42)["updated"] == later


def test_retrack_message_reports_the_sid8(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _archive_untracked(archive)
    res = ops.retrack(store, archive, _SID, _NOW)
    assert res.message == f"retracked {_SID[:8]}"


def test_retrack_accepts_the_deprecated_detmuxed_reason(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _archive_untracked(archive, reason="detmuxed")
    res = ops.retrack(store, archive, _SID, _NOW)
    assert res.ok, res.message
    assert store.read(42)["claude"]["session_id"] == _SID
    with pytest.raises(KeyError):
        archive.read(_SID)


def test_retrack_entry_becomes_a_valid_journal_entry(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _archive_untracked(archive)
    ops.retrack(store, archive, _SID, _NOW)
    contracts.validate_journal_entry(store.read(42))  # raises if invalid


def test_retrack_refuses_a_missing_archive_record(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    res = ops.retrack(store, archive, _SID, _NOW)
    assert not res.ok
    assert "no archived session" in res.message
    with pytest.raises(KeyError):
        store.read(42)


def test_retrack_refuses_a_malformed_sid(tmp_path):
    # archive.read raises ContractError (not KeyError) for a non-UUID sid —
    # both must refuse the same honest way, never let a bad sid reach a
    # path/glob.
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    res = ops.retrack(store, archive, "not-a-uuid", _NOW)
    assert not res.ok
    assert "no archived session" in res.message


@pytest.mark.parametrize("reason", [
    "dismissed", "gave-up", "ghost-restored", "untmuxed",
    "superseded-on-register", "superseded-on-launch",
])
def test_retrack_refuses_non_untracked_reasons(tmp_path, reason):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _archive_untracked(archive, reason=reason)
    res = ops.retrack(store, archive, _SID, _NOW)
    assert not res.ok
    assert "not untracked" in res.message
    # untouched: the record stays archived, nothing is journaled.
    assert archive.read(_SID)["reason"] == reason
    with pytest.raises(KeyError):
        store.read(42)


_OTHER_SID = "1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"


def test_retrack_works_when_the_pid_slot_is_free(tmp_path):
    # The recycled-pid guard must not block the ordinary case: nothing
    # occupies pid 42 in the journal, so retrack proceeds exactly as before.
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _archive_untracked(archive)
    with pytest.raises(KeyError):
        store.read(42)
    res = ops.retrack(store, archive, _SID, _NOW)
    assert res.ok, res.message
    assert store.read(42)["claude"]["session_id"] == _SID
    with pytest.raises(KeyError):
        archive.read(_SID)


def test_retrack_refuses_when_pid_slot_now_belongs_to_a_different_live_session(tmp_path):
    # A recycled pid: the OS handed 42 to a different, currently-tracked
    # session before retrack ran. Writing the archived entry there would
    # clobber the live one AND then archive.remove would destroy the only
    # remaining record of the conversation being retracked.
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _archive_untracked(archive, pid=42)
    live_claude = {
        "session_id": _OTHER_SID, "sid_source": "injected", "started": _NOW,
        "skip_permissions": False,
    }
    _seed(store, 42, claude=live_claude)
    res = ops.retrack(store, archive, _SID, _NOW)
    assert not res.ok
    assert "42" in res.message
    assert "different session" in res.message
    # The live entry must survive untouched.
    assert store.read(42)["claude"]["session_id"] == _OTHER_SID
    # The archive record must survive — refusing must not destroy it.
    assert archive.read(_SID)["reason"] == "untracked"


def test_retrack_refuses_when_the_pid_slot_is_already_this_sid(tmp_path):
    # Already tracked under that pid (e.g. a duplicate retrack request) —
    # refuse without touching the archive record.
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _archive_untracked(archive, pid=42)
    _seed(store, 42, claude=_claude())
    res = ops.retrack(store, archive, _SID, _NOW)
    assert not res.ok
    assert "already tracked" in res.message
    assert archive.read(_SID)["reason"] == "untracked"


def test_retrack_refuses_when_the_pid_slot_is_unreadable(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _archive_untracked(archive, pid=42)
    tabs_dir = tmp_path / "tabs"
    tabs_dir.mkdir(parents=True, exist_ok=True)
    (tabs_dir / "42.json").write_text("not json", encoding="utf-8")
    res = ops.retrack(store, archive, _SID, _NOW)
    assert not res.ok
    assert "42" in res.message
    # Refusing must not destroy the archive record.
    assert archive.read(_SID)["reason"] == "untracked"
    # The unreadable file itself must be left untouched — refusing must
    # not have written the archived entry over it.
    assert (tabs_dir / "42.json").read_text(encoding="utf-8") == "not json"


# --- restore_host_crash_loop (#147) ------------------------------------------
#
# The host-death cap parks sessions as `host-crash-loop`: terminal for the
# automatic reviver, restorable by a human once the host is stable. Restore
# re-journals the preserved entry with BOTH counters zeroed — a fresh start,
# not the tail of the loop — and hands it back to the watchdog.

def _archive_crash_looped(archive, pid=42, host_deaths=10, strikes=2):
    entry = new_entry(
        pid=pid, cwd=f"/p{pid}", host="tmux", shell="zsh",
        boot_id="entry-boot", now=_NOW, claude=_claude(),
        revive_strikes=strikes, revived_boot="kernel@7", host_deaths=host_deaths,
    )
    archive.archive(entry, "host-crash-loop", _NOW)
    return entry


_LATER = "2026-10-09T13:00:00+00:00"


def test_restore_host_crash_loop_rejournals_with_both_counters_reset(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _archive_crash_looped(archive, host_deaths=10, strikes=2)
    res = ops.restore_host_crash_loop(store, archive, _SID, _LATER)
    assert res.ok, res.message
    e = store.read(42)
    assert e["claude"]["session_id"] == _SID
    assert e["host_deaths"] == 0
    assert e["revive_strikes"] == 0
    assert e["updated"] == _LATER
    contracts.validate_journal_entry(e)
    with pytest.raises(KeyError):
        archive.read(_SID)  # restored: no longer parked


def test_restore_host_crash_loop_message_names_the_session_and_what_happens_next(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _archive_crash_looped(archive)
    res = ops.restore_host_crash_loop(store, archive, _SID, _LATER)
    assert _SID[:8] in res.message
    assert "/p42" in res.message
    assert "next pass" in res.message


@pytest.mark.parametrize("reason", [
    "gave-up", "untracked", "dismissed", "closed", "unresumable",
    "superseded-on-register", "ghost-restored",
])
def test_restore_host_crash_loop_refuses_every_other_reason(tmp_path, reason):
    # "gave-up" in particular stays the strike cap's terminal verdict.
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _archive_untracked(archive, reason=reason)
    res = ops.restore_host_crash_loop(store, archive, _SID, _LATER)
    assert not res.ok
    assert reason in res.message
    assert archive.read(_SID)["reason"] == reason
    with pytest.raises(KeyError):
        store.read(42)


@pytest.mark.parametrize("sid", [_SID, "not-a-uuid"])
def test_restore_host_crash_loop_refuses_a_missing_or_malformed_record(tmp_path, sid):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    res = ops.restore_host_crash_loop(store, archive, sid, _LATER)
    assert not res.ok
    assert "no archived session" in res.message


def test_restore_host_crash_loop_refuses_when_the_sid_is_already_tracked(tmp_path):
    # Adopted again from Discoverable, or resumed by hand, under another
    # pid: a second journal entry would be a second card (and a second
    # revival candidate) for one conversation.
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _archive_crash_looped(archive, pid=42)
    _seed(store, 77, claude=_claude())
    res = ops.restore_host_crash_loop(store, archive, _SID, _LATER)
    assert not res.ok
    assert "already tracked" in res.message
    assert archive.read(_SID)["reason"] == "host-crash-loop"
    with pytest.raises(KeyError):
        store.read(42)


def test_restore_host_crash_loop_refuses_a_pid_slot_owned_by_another_session(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _archive_crash_looped(archive, pid=42)
    _seed(store, 42, claude=_claude_for(_OTHER_SID))
    res = ops.restore_host_crash_loop(store, archive, _SID, _LATER)
    assert not res.ok
    assert "different session" in res.message
    assert store.read(42)["claude"]["session_id"] == _OTHER_SID
    assert archive.read(_SID)["reason"] == "host-crash-loop"


def test_a_restored_session_is_revived_by_the_next_watchdog_pass(tmp_path):
    # Restore hands the session back to the watchdog: on a healthy boot the
    # very next pass revives it, and the zeroed counter means the cap no
    # longer stands in the way (left at 10, the same pass would re-park it).
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _archive_crash_looped(archive, host_deaths=10)
    assert ops.restore_host_crash_loop(store, archive, _SID, _LATER).ok
    tmux = FakeTmux(live=set())
    outcome = revive_crashed(
        store.scan().entries, FakeBoot("kernel@8"), FakeProbe(), tmux, store, archive,
        max_strikes=5, now=_LATER, remote_control_enabled=False,
        max_host_deaths=10, host_death_stable_seconds=600,
    )
    assert outcome.revived == [42]
    assert outcome.host_crash_loop == []
    assert [name for name, _cwd, _argv in tmux.created] == [f"crr-{_SID}"]


def test_clean_exit_closes_a_host_crash_loop_record(tmp_path):
    # Terminal for the reviver, but still on offer for restore — so a
    # conversation the user since resumed by hand and /exit-ed must not
    # stay restorable, or the bulk restore would resurrect what they ended.
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _archive_crash_looped(archive, pid=40)
    ops.retire_conversation(store, archive, FakeBoot(), _PerPidProbe(alive=()),
                            _SID, keep_pid=10, now=_NOW)
    assert archive.read(_SID)["reason"] == "closed"


# --- kick / close -----------------------------------------------------------

class FakeController:
    def __init__(self, groups, raise_for=None):
        self.groups = groups
        self.terminated = []          # (pgid, grace) per call
        self.raise_on_terminate = False   # legacy: raise OSError for every pgid
        self.raise_for = dict(raise_for or {})  # pgid -> exception, per-pgid failure
        self.group_calls = []         # (shell_pid, include_shell_group) per call

    def claude_groups(self, shell_pid, *, include_shell_group=False):
        self.group_calls.append((shell_pid, include_shell_group))
        return list(self.groups)

    def terminate_group(self, pgid, grace_seconds):
        if self.raise_on_terminate:
            raise OSError("no such process group")
        if pgid in self.raise_for:
            raise self.raise_for[pgid]
        self.terminated.append((pgid, grace_seconds))


class FakeFlags:
    def __init__(self):
        self.armed = {}               # pid -> (kind, sid|None, boot_id, skip_perms)
    def arm_relaunch(self, pid, sid, *, boot_id, skip_permissions=False):
        self.armed[pid] = ("relaunch", sid, boot_id, skip_permissions)
    def arm_close(self, pid, *, boot_id):
        self.armed[pid] = ("close", None, boot_id)
    def clear(self, pid):
        self.armed.pop(pid, None)
    def read(self, pid):
        return self.armed.get(pid)


def _live(store, pid):
    # same boot + alive + tty  -> classify live
    _seed(store, pid, boot="B", claude=_claude())
    return FakeBoot("B"), FakeProbe(alive=True, tty=True)


def _crashed(store, pid):
    # boot mismatch -> classify crashed (regardless of pid liveness)
    _seed(store, pid, boot="B", claude=_claude())
    return FakeBoot("other"), FakeProbe(alive=True, tty=True)


# --- close ---------------------------------------------------------------

def test_close_terminates_and_arms_the_close_flag(tmp_path):
    store = JournalStore(tmp_path)
    boot, probe = _live(store, 10)
    ctrl, flags = FakeController(groups=[555]), FakeFlags()
    res = ops.close(store, ctrl, flags, boot, probe, 10, grace=5)
    assert res.ok is True
    assert ctrl.terminated == [(555, 5)]
    assert flags.armed[10][:2] == ("close", None)


def test_close_opts_into_the_shell_group_for_a_parked_wrapper(tmp_path):
    # Remote exit on a tmux-parked session must find claude inside the
    # reviver's `sh -c` wrapper group, same opt-in as kick [/exit revival 2026-08-24].
    store = JournalStore(tmp_path)
    boot, probe = _live(store, 10)
    e = store.read(10)
    e["tmux_session"] = f"crr-{_SID}"
    store.write(e)
    ctrl, flags = FakeController(groups=[100]), FakeFlags()
    res = ops.close(store, ctrl, flags, boot, probe, 10, grace=5)
    assert res.ok is True
    assert ctrl.group_calls == [(10, True)]


def test_close_rolls_the_flag_back_when_the_signal_fails(tmp_path):
    store = JournalStore(tmp_path)
    boot, probe = _live(store, 10)
    ctrl, flags = FakeController(groups=[555]), FakeFlags()
    ctrl.raise_on_terminate = True
    res = ops.close(store, ctrl, flags, boot, probe, 10, grace=5)
    assert res.ok is False
    assert 10 not in flags.armed          # flag survives only if the kill landed


def test_close_keeps_flag_when_any_group_kill_lands(tmp_path):
    """[bug 2026-07-29] one landed kill + one OSError used to clear the flag —
    the wrapper then showed the crash prompt instead of silently closing."""
    store = JournalStore(tmp_path)
    boot, probe = _live(store, 10)
    ctrl = FakeController(groups=[200, 300], raise_for={300: OSError("gone")})
    flags = FakeFlags()
    res = ops.close(store, ctrl, flags, boot, probe, 10, grace=0.1)
    assert res.ok is True
    assert 10 in flags.armed              # flag survives: a kill landed
    assert ctrl.terminated == [(200, 0.1)]


def test_close_clears_flag_when_no_kill_lands(tmp_path):
    store = JournalStore(tmp_path)
    boot, probe = _live(store, 10)
    ctrl = FakeController(groups=[200], raise_for={200: OSError("nope")})
    flags = FakeFlags()
    res = ops.close(store, ctrl, flags, boot, probe, 10, grace=0.1)
    assert res.ok is False
    assert 10 not in flags.armed          # nothing landed: flag rolled back


def test_close_refuses_a_crashed_session(tmp_path):
    store = JournalStore(tmp_path)
    boot, probe = _crashed(store, 10)
    ctrl, flags = FakeController(groups=[555]), FakeFlags()
    res = ops.close(store, ctrl, flags, boot, probe, 10, grace=5)
    assert res.ok is False
    assert flags.armed == {}
    assert ctrl.terminated == []


def test_close_reports_when_no_running_claude_group(tmp_path):
    store = JournalStore(tmp_path)
    boot, probe = _live(store, 10)
    ctrl, flags = FakeController(groups=[]), FakeFlags()
    res = ops.close(store, ctrl, flags, boot, probe, 10, grace=5)
    assert res.ok is False
    assert flags.armed == {}


# --- kick ----------------------------------------------------------------

def test_kick_arms_the_flag_then_terminates(tmp_path):
    store = JournalStore(tmp_path)
    boot, probe = _live(store, 10)
    ctrl, flags = FakeController(groups=[555]), FakeFlags()
    res = ops.kick(store, ctrl, flags, boot, probe, 10, grace=5)
    assert res.ok is True
    assert flags.armed[10][:2] == ("relaunch", _SID)  # sid armed
    assert ctrl.terminated == [(555, 5)]


def test_kick_opts_into_the_shell_group_for_a_parked_wrapper(tmp_path):
    # A tmux-parked entry's pane is the reviver's `sh -c` exit-hook wrapper
    # [/exit revival 2026-08-24]; its claude child shares the wrapper's own group, so kick must let
    # claude_groups return that group (include_shell_group=True).
    store = JournalStore(tmp_path)
    boot, probe = _live(store, 10)
    e = store.read(10)
    e["tmux_session"] = f"crr-{_SID}"
    store.write(e)
    ctrl, flags = FakeController(groups=[100]), FakeFlags()
    res = ops.kick(store, ctrl, flags, boot, probe, 10, grace=5)
    assert res.ok is True
    assert ctrl.group_calls == [(10, True)]


def test_kick_does_not_opt_into_the_shell_group_for_a_live_shim_shell(tmp_path):
    # A live shim shell (no tmux_session) must NEVER opt in — signalling its
    # own group would kill the user's shell.
    store = JournalStore(tmp_path)
    boot, probe = _live(store, 10)  # _live seeds no tmux_session
    ctrl, flags = FakeController(groups=[555]), FakeFlags()
    ops.kick(store, ctrl, flags, boot, probe, 10, grace=5)
    assert ctrl.group_calls == [(10, False)]


def test_kick_rolls_the_flag_back_when_the_signal_fails(tmp_path):
    store = JournalStore(tmp_path)
    boot, probe = _live(store, 10)
    ctrl, flags = FakeController(groups=[555]), FakeFlags()
    ctrl.raise_on_terminate = True
    res = ops.kick(store, ctrl, flags, boot, probe, 10, grace=5)
    assert res.ok is False
    assert 10 not in flags.armed          # flag survives only if the kill landed


def test_kick_keeps_flag_when_any_group_kill_lands(tmp_path):
    """[bug 2026-07-29] one landed kill + one OSError used to clear the flag —
    the wrapper then showed the crash prompt instead of silently resuming."""
    store = JournalStore(tmp_path)
    boot, probe = _live(store, 10)
    ctrl = FakeController(groups=[200, 300], raise_for={300: OSError("gone")})
    flags = FakeFlags()
    res = ops.kick(store, ctrl, flags, boot, probe, 10, grace=0.1)
    assert res.ok is True
    assert flags.armed.get(10, (None,))[:2] == ("relaunch", _SID)  # flag survives: a kill landed
    assert ctrl.terminated == [(200, 0.1)]


def test_kick_clears_flag_when_no_kill_lands(tmp_path):
    store = JournalStore(tmp_path)
    boot, probe = _live(store, 10)
    ctrl = FakeController(groups=[200], raise_for={200: OSError("nope")})
    flags = FakeFlags()
    res = ops.kick(store, ctrl, flags, boot, probe, 10, grace=0.1)
    assert res.ok is False
    assert 10 not in flags.armed          # nothing landed: flag rolled back


def test_kick_refuses_a_crashed_session(tmp_path):
    store = JournalStore(tmp_path)
    boot, probe = _crashed(store, 10)
    ctrl, flags = FakeController(groups=[555]), FakeFlags()
    res = ops.kick(store, ctrl, flags, boot, probe, 10, grace=5)
    assert res.ok is False
    assert flags.armed == {}
    assert ctrl.terminated == []


def test_kick_says_why_when_claude_shares_a_live_shells_group(tmp_path):
    # #184: claude IS running, but in the live shell's own process group
    # (launched without job control). The only group signal that reaches it
    # would also kill the user's shell, so kick refuses. It must say that,
    # not "no running claude process found", which would be false.
    store = JournalStore(tmp_path)
    _seed(store, 10, boot="B", claude=_claude())
    probe = FakeProbe(alive=True, tty=True, claude=[5150])
    ctrl, flags = FakeController(groups=[]), FakeFlags()
    res = ops.kick(store, ctrl, flags, FakeBoot("B"), probe, 10, grace=5)
    assert res.ok is False
    assert "no running claude" not in res.message
    assert "shell's own process group" in res.message
    assert flags.armed == {} and ctrl.terminated == []


def test_kick_still_says_no_claude_when_none_is_running(tmp_path):
    store = JournalStore(tmp_path)
    boot, probe = _live(store, 10)
    ctrl, flags = FakeController(groups=[]), FakeFlags()
    res = ops.kick(store, ctrl, flags, boot, probe, 10, grace=5)
    assert res.ok is False
    assert "no running claude process found" in res.message


def test_kick_refuses_a_claude_less_shell(tmp_path):
    store = JournalStore(tmp_path)
    _seed(store, 11, boot="B", claude=None)   # registered shell, no claude
    ctrl, flags = FakeController(groups=[555]), FakeFlags()
    res = ops.kick(store, ctrl, flags, FakeBoot("B"), FakeProbe(), 11, grace=5)
    assert res.ok is False
    assert flags.armed == {}


# --- cold start: a timeout is not a failure (#53) -------------------------

def test_open_tab_does_not_claim_failure_when_it_merely_timed_out():
    from crr.core.ports import TabSpawnTimeout

    class SlowSpawner:
        def available(self): return True
        def open_tab(self, argv, cwd=None): raise TabSpawnTimeout(30)

    msg, landed = ops._open_tab(SlowSpawner(), "crr-8a1b2c3d")
    assert landed is False                       # still degraded: we don't KNOW
    assert "failed" not in msg.lower()           # ...but we must not assert it failed
    assert "30" in msg
    assert "tmux attach -t crr-8a1b2c3d" in msg


# --- detmux/untmux guard on PARKED, not on CRASHED (#58) ------------------
#
# Those two re-home a conversation out of tmux. They guarded on CRASHED, but
# CRASHED was only ever a proxy for "parked in tmux" — and after #58 a
# revived entry is re-keyed onto its live claude, so it classifies LIVE and
# the proxy stops holding. They must ask the thing they actually mean.

def _parked(store, pid, name):
    _seed(store, pid, boot="same-boot", claude=_claude())
    e = store.read(pid)
    e["tmux_session"] = name
    e["host"] = "tmux"
    store.write(e)
    return FakeBoot("same-boot"), FakeProbe(alive=True, tty=True)   # a pane HAS a tty


def test_detmux_accepts_a_live_entry_parked_in_tmux(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    name = f"crr-{_SID}"
    boot, probe = _parked(store, 2016, name)
    tmux = FakeTmux(live={name}, session_pids={name: 2016})
    res = ops.detmux(store, archive, tmux, boot, probe, 2016, _NOW,
                     tab_spawner=FakeTabSpawner())
    assert res.ok, res.message


def test_untmux_accepts_a_live_entry_parked_in_tmux(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    name = f"crr-{_SID}"
    boot, probe = _parked(store, 2016, name)
    tmux = FakeTmux(live={name}, session_pids={name: 2016})
    res = ops.untmux(store, archive, tmux, boot, probe, 2016, _NOW,
                     tab_spawner=FakeTabSpawner())
    assert res.ok, res.message


def test_detmux_still_refuses_a_session_running_in_your_own_terminal(tmp_path):
    # The protective half: never re-home a session the user is using.
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 500, boot="same-boot", claude=_claude())
    res = ops.detmux(store, archive, FakeTmux(live=set()), FakeBoot("same-boot"),
                     FakeProbe(alive=True, tty=True), 500, _NOW,
                     tab_spawner=FakeTabSpawner())
    assert not res.ok
    assert "not tmux-parked" in res.message


def test_reopen_restarts_a_parked_session(tmp_path):
    """Reopen on a parked (LIVE+tmux) session kills and relaunches with
    current flags, then opens a tab."""
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    name = f"crr-{_SID}"
    boot, probe = _parked(store, 2016, name)
    tmux = FakeTmux(live={name}, session_pids={name: 2016})
    ctrl, flags = _idle_ctrl_flags()
    tab = FakeTabSpawner()
    res = ops.reopen(store, archive, tmux, ctrl, flags, boot, probe, 2016, _NOW,
                     grace=0.1, remote_control=True, tab_spawner=tab, tabs_expected=True,
                     crr_bin="/usr/bin/crr")
    assert res.ok, res.message
    assert tmux.killed == [name]
    assert len(tmux.created) == 1
    assert tab.opened


def test_reopen_live_bare_shell_restarts_via_signal(tmp_path):
    """LIVE session in a bare shell (no tmux) restarts via signal + flag."""
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 500, boot="same-boot", claude=_claude())
    ctrl, flags = FakeController(groups=[200]), FakeFlags()
    res = ops.reopen(store, archive, FakeTmux(), ctrl, flags, FakeBoot("same-boot"),
                     FakeProbe(alive=True, tty=True), 500, _NOW, grace=0.1,
                     remote_control=True)
    assert res.ok
    assert "restarted" in res.message
    assert ctrl.terminated == [(200, 0.1)]


# --- set_skip_permissions ---------------------------------------------------

def test_set_skip_permissions_enables_flag(tmp_path):
    store = JournalStore(tmp_path)
    _seed(store, 42, claude=_claude(skip_permissions=False))
    res = ops.set_skip_permissions(store, _SID, True, _NOW)
    assert res.ok
    assert store.read(42)["claude"]["skip_permissions"] is True


def test_set_skip_permissions_disables_flag(tmp_path):
    store = JournalStore(tmp_path)
    _seed(store, 42, claude=_claude(skip_permissions=True))
    res = ops.set_skip_permissions(store, _SID, False, _NOW)
    assert res.ok
    assert store.read(42)["claude"]["skip_permissions"] is False


def test_set_skip_permissions_stamps_updated(tmp_path):
    store = JournalStore(tmp_path)
    _seed(store, 42, claude=_claude())
    later = "2026-08-01T12:00:00Z"
    ops.set_skip_permissions(store, _SID, True, later)
    assert store.read(42)["updated"] == later


def test_set_skip_permissions_message_reports_sid8(tmp_path):
    store = JournalStore(tmp_path)
    _seed(store, 42, claude=_claude())
    res = ops.set_skip_permissions(store, _SID, True, _NOW)
    assert _SID[:8] in res.message
    assert "enabled" in res.message


def test_set_skip_permissions_upgrades_v1_entry_to_current_schema(tmp_path):
    import json
    store = JournalStore(tmp_path)
    v1_entry = {
        "v": 1, "pid": 42, "boot_id": "entry-boot", "cwd": "/p42",
        "host": "tmux", "shell": "zsh",
        "claude": {"session_id": _SID, "sid_source": "injected", "started": _NOW},
        "last_cmd": "claude", "tmux_session": None, "revive_strikes": 0,
        "updated": _NOW,
    }
    tabs = tmp_path / "tabs"
    tabs.mkdir(exist_ok=True)
    (tabs / "42.json").write_text(json.dumps(v1_entry))
    res = ops.set_skip_permissions(store, _SID, True, _NOW)
    assert res.ok
    assert store.read(42)["v"] == contracts.JOURNAL_SCHEMA_VERSION
    assert store.read(42)["claude"]["skip_permissions"] is True


def test_set_skip_permissions_refuses_unknown_sid(tmp_path):
    store = JournalStore(tmp_path)
    res = ops.set_skip_permissions(store, _SID, True, _NOW)
    assert not res.ok
    assert "no session" in res.message


# --- a clean exit retires the whole conversation (#144) -------------------
#
# 827f363d kept coming back after a clean /exit: the exit cleared only the
# entry of the shell it ran in, while another crashed entry for the SAME
# conversation stayed a revival candidate. A clean exit ends the
# conversation, so every non-running copy of it is retired.

_OTHER = "bbbbbbbb-2222-4222-8222-222222222222"


def _claude_for(sid):
    return {"session_id": sid, "sid_source": "verified", "started": _NOW,
            "skip_permissions": False}


class _PerPidProbe:
    def __init__(self, alive):
        self._alive = set(alive)

    def is_alive(self, pid):
        return pid in self._alive

    def has_controlling_tty(self, pid):
        return True


def test_clean_exit_retires_crashed_copies_of_the_same_conversation(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 10, boot="current-boot", claude=_claude())   # the exiting shell
    _seed(store, 20, boot="current-boot", claude=_claude())   # stale crashed copy
    _seed(store, 30, boot="old-boot", claude=_claude())       # copy from a past boot
    retired = ops.retire_conversation(
        store, archive, FakeBoot(), _PerPidProbe(alive={10}), _SID,
        keep_pid=10, now=_NOW)
    assert sorted(retired) == [20, 30]
    assert [e["pid"] for e in store.scan().entries] == [10]
    assert archive.read(_SID)["reason"] == "closed"


def test_clean_exit_never_touches_a_running_copy(tmp_path):
    # Another LIVE agent on the same conversation is not ours to end.
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 10, boot="current-boot", claude=_claude())
    _seed(store, 20, boot="current-boot", claude=_claude())
    retired = ops.retire_conversation(
        store, archive, FakeBoot(), _PerPidProbe(alive={10, 20}), _SID,
        keep_pid=10, now=_NOW)
    assert retired == []
    assert sorted(e["pid"] for e in store.scan().entries) == [10, 20]


def test_clean_exit_leaves_other_conversations_alone(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 10, boot="current-boot", claude=_claude())
    _seed(store, 20, boot="current-boot", claude=_claude_for(_OTHER))
    ops.retire_conversation(store, archive, FakeBoot(), _PerPidProbe(alive={10}),
                            _SID, keep_pid=10, now=_NOW)
    assert sorted(e["pid"] for e in store.scan().entries) == [10, 20]


def test_clean_exit_closes_a_revivable_archive_record(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    archived = new_entry(pid=40, cwd="/p40", host="tmux", shell="zsh",
                         boot_id="old-boot", now=_NOW, claude=_claude())
    archive.archive(archived, "superseded-on-register", _NOW)
    ops.retire_conversation(store, archive, FakeBoot(), _PerPidProbe(alive=()),
                            _SID, keep_pid=10, now=_NOW)
    assert archive.read(_SID)["reason"] == "closed"


def test_clean_exit_keeps_a_terminal_archive_reason(tmp_path):
    # gave-up / untracked / dismissed already stop revival and say why;
    # don't rewrite their history.
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    archived = new_entry(pid=40, cwd="/p40", host="tmux", shell="zsh",
                         boot_id="old-boot", now=_NOW, claude=_claude())
    archive.archive(archived, "untracked", _NOW)
    ops.retire_conversation(store, archive, FakeBoot(), _PerPidProbe(alive=()),
                            _SID, keep_pid=10, now=_NOW)
    assert archive.read(_SID)["reason"] == "untracked"


def test_after_a_clean_exit_the_reviver_has_nothing_to_revive(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 20, boot="current-boot", claude=_claude())
    ops.retire_conversation(store, archive, FakeBoot(), _PerPidProbe(alive=()),
                            _SID, keep_pid=10, now=_NOW)
    outcome = revive_crashed(
        store.scan().entries, FakeBoot(), _PerPidProbe(alive=()), FakeTmux(),
        store, archive, max_strikes=5, now=_NOW, remote_control_enabled=False)
    assert outcome.revived == []


# --- the no-spawner reason (#195) -------------------------------------------

_REASON = "the C: drive (/mnt/c) is unreadable from this process (Input/output error)"


def test_detmux_no_spawner_message_carries_the_reason(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed_parked(store, 42, "crr-8a1b2c3d")
    res = ops.detmux(store, archive, FakeTmux(live={"crr-8a1b2c3d"}), FakeBoot(), FakeProbe(),
                     42, _NOW, tab_spawner=None, tab_unavailable_reason=_REASON)
    assert not res.ok
    assert res.message == f"no terminal tab spawner available on this host: {_REASON}"


def test_detmux_no_spawner_message_is_unchanged_without_a_reason(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed_parked(store, 42, "crr-8a1b2c3d")
    res = ops.detmux(store, archive, FakeTmux(live={"crr-8a1b2c3d"}), FakeBoot(), FakeProbe(),
                     42, _NOW, tab_spawner=None)
    assert res.message == "no terminal tab spawner available on this host"


def test_untmux_no_spawner_message_carries_the_reason(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed_parked(store, 42, "crr-8a1b2c3d")
    tmux = FakeTmux(live={"crr-8a1b2c3d"})
    res = ops.untmux(store, archive, tmux, FakeBoot(), FakeProbe(), 42, _NOW,
                     tab_spawner=None, tab_unavailable_reason=_REASON)
    assert not res.ok
    assert res.message == f"no terminal tab spawner available on this host: {_REASON}"
    assert tmux.killed == []


def test_untmux_no_spawner_message_is_unchanged_without_a_reason(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed_parked(store, 42, "crr-8a1b2c3d")
    res = ops.untmux(store, archive, FakeTmux(live={"crr-8a1b2c3d"}), FakeBoot(), FakeProbe(),
                     42, _NOW, tab_spawner=None)
    assert res.message == "no terminal tab spawner available on this host"


def test_open_tab_no_spawner_suffix_carries_the_reason():
    msg, landed = ops._open_tab(None, "crr-8a1b2c3d", unavailable_reason=_REASON)
    assert landed is False
    assert msg == (f" (no tab spawner on this host: {_REASON} — "
                   "attach with: tmux attach -t crr-8a1b2c3d)")


def test_reopen_crashed_threads_the_reason_into_the_suffix(tmp_path):
    store, archive = JournalStore(tmp_path), ArchiveStore(tmp_path)
    _seed(store, 42, boot="old-boot", claude=_claude())
    ctrl, flags = _idle_ctrl_flags()
    res = ops.reopen(store, archive, FakeTmux(live=set()), ctrl, flags, FakeBoot(), FakeProbe(),
                     42, _NOW, grace=0.1, remote_control=True, tab_spawner=None,
                     tabs_expected=True, tab_unavailable_reason=_REASON)
    assert res.ok and _REASON in res.message
    assert "attach with: tmux attach -t" in res.message
