"""Tests for crr.core.rescue — rescued-session selection + per-boot marker.

A "rescued" session is a journal entry from a PREVIOUS boot whose
conversation the reviver parked in a currently-live tmux session: crashed
shell, revived claude, awaiting re-homing (Phase-3 restore prompt / `crr
rescued`). These tests pin the pure selection rule and the atomic
claim/stale-cleanup behavior independent of any adapter.
"""

import threading
from pathlib import Path

from crr.core import rescue

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _entry(pid, boot, claude, tmux):
    return {
        "pid": pid,
        "boot_id": boot,
        "cwd": "/home/u/project",
        "claude": (
            {
                "session_id": "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d",
                "sid_source": "injected",
                "started": "2026-07-24T00:00:00Z",
            }
            if claude
            else None
        ),
        "tmux_session": tmux,
    }


def test_rescued_sessions_selects_parked_and_unattached():
    """A candidate is a conversation the reviver parked in a LIVE tmux
    session that the user has not opened yet (no client attached).

    boot_id is deliberately NOT consulted: the reviver re-keys a restored
    entry onto the live pane and stamps the CURRENT boot (#58), so keying
    on a boot mismatch found nothing after a real reboot (verified: `crr
    rescued` returned empty while 7 conversations sat parked).
    """
    e_ok       = _entry(pid=2, boot="cur", claude=True, tmux="crr-aaaaaaaa")  # parked, unopened
    e_attached = _entry(pid=3, boot="cur", claude=True, tmux="crr-bbbbbbbb")  # parked but opened
    e_noclaude = _entry(pid=4, boot="old", claude=False, tmux="crr-cccccccc")
    e_notmux   = _entry(pid=5, boot="old", claude=True, tmux=None)
    e_deadtmux = _entry(pid=6, boot="old", claude=True, tmux="crr-dddddddd")  # not live
    out = rescue.rescued_sessions(
        [e_deadtmux, e_ok, e_attached, e_noclaude, e_notmux],
        live_tmux={"crr-aaaaaaaa", "crr-bbbbbbbb"},
        attached_tmux={"crr-bbbbbbbb"},
    )
    assert [e["pid"] for e in out] == [2]


def test_rescued_sessions_empty_attached_offers_all_parked_sorted_by_pid():
    e_hi = _entry(pid=9, boot="cur", claude=True, tmux="crr-aaaaaaaa")
    e_lo = _entry(pid=1, boot="cur", claude=True, tmux="crr-bbbbbbbb")
    out = rescue.rescued_sessions(
        [e_hi, e_lo],
        live_tmux={"crr-aaaaaaaa", "crr-bbbbbbbb"},
        attached_tmux=set(),
    )
    assert [e["pid"] for e in out] == [1, 9]


def test_claim_prompt_wins_once_and_stale_cleanup(tmp_path):
    """claim_prompt is the atomic replacement for the old check-then-act
    already_prompted()+mark_prompted() pair (Task-8 fix: two interactive
    shells starting together could both pass the exists() check and both
    prompt/detmux). A second sequential call for the SAME boot loses;
    the stale-marker sweep — moved here from the removed mark_prompted —
    still runs on a win."""
    assert not rescue.already_prompted(tmp_path, "boot-1")
    assert rescue.claim_prompt(tmp_path, "boot-1") is True
    assert rescue.already_prompted(tmp_path, "boot-1")
    assert rescue.claim_prompt(tmp_path, "boot-1") is False  # already claimed

    assert rescue.claim_prompt(tmp_path, "boot-2") is True  # new boot
    assert rescue.already_prompted(tmp_path, "boot-2")
    assert not rescue.already_prompted(tmp_path, "boot-1")  # stale marker swept


def test_claim_prompt_race_exactly_one_winner(tmp_path):
    """The race Task-3 review flagged: N threads (standing in for N shells
    starting together) all call claim_prompt for the same boot_id — the
    O_CREAT|O_EXCL claim must let exactly one through."""
    n = 32
    results: list[bool] = [False] * n
    barrier = threading.Barrier(n)

    def worker(i: int) -> None:
        barrier.wait()
        results[i] = rescue.claim_prompt(tmp_path, "boot-race")

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sum(results) == 1


def test_invalidate_markers_clears_both_prompt_and_revive_markers(tmp_path):
    """invalidate_markers must delete ALL rescue-prompted-* and
    rescue-revived-* files so the next shell start re-scans and re-prompts."""
    rescue.claim_prompt(tmp_path, "boot-1")
    rescue.mark_revived(tmp_path, "boot-1")
    assert rescue.already_prompted(tmp_path, "boot-1")
    assert rescue.already_revived(tmp_path, "boot-1")

    rescue.invalidate_markers(tmp_path)

    assert not rescue.already_prompted(tmp_path, "boot-1")
    assert not rescue.already_revived(tmp_path, "boot-1")


def test_invalidate_markers_is_idempotent(tmp_path):
    """Calling invalidate_markers on a dir with no markers must not raise."""
    rescue.invalidate_markers(tmp_path)  # no markers exist yet


def test_docs_no_longer_say_shim_wiring_is_pending():
    """Task 3 landed the shim wiring (crr.bash/zsh/fish all call `crr
    rescue-check` on interactive startup) — CHANGELOG.md and DESIGN.md must
    not still claim it's a future task."""
    changelog = (_REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    design = (_REPO_ROOT / "DESIGN.md").read_text(encoding="utf-8")
    for name, text in (("CHANGELOG.md", changelog), ("DESIGN.md", design)):
        assert "pending a later task" not in text, name
        assert "nothing invokes it yet" not in text, name


# --- upgrade-aware markers (#138) -----------------------------------------
#
# Before #138 markers were named by the bare kernel boot_id; the Linux
# identity is now `<kernel>@<init start>`. A bare marker for this kernel is
# adopted as THIS boot's marker exactly once (renamed to the compound
# name), so the upgrade itself doesn't re-fire the prompt or revive pass —
# and the next real distro restart (a new compound id) still does.

_K = "246dbdec-2257-41b7-8fea-e8e719c41c0a"


def test_legacy_prompt_marker_counts_as_this_boot_after_upgrade(tmp_path):
    (tmp_path / f"rescue-prompted-{_K}").touch()
    assert rescue.already_prompted(tmp_path, f"{_K}@100")
    assert rescue.claim_prompt(tmp_path, f"{_K}@100") is False
    assert (tmp_path / f"rescue-prompted-{_K}@100").exists()
    assert not (tmp_path / f"rescue-prompted-{_K}").exists()


def test_legacy_revive_marker_counts_as_this_boot_after_upgrade(tmp_path):
    (tmp_path / f"rescue-revived-{_K}").touch()
    assert rescue.already_revived(tmp_path, f"{_K}@100")
    assert (tmp_path / f"rescue-revived-{_K}@100").exists()


def test_adopted_legacy_marker_does_not_cover_the_next_distro_restart(tmp_path):
    (tmp_path / f"rescue-prompted-{_K}").touch()
    assert rescue.already_prompted(tmp_path, f"{_K}@100")   # adopted by life 100
    assert not rescue.already_prompted(tmp_path, f"{_K}@9000")
    assert rescue.claim_prompt(tmp_path, f"{_K}@9000") is True


def test_legacy_marker_for_another_kernel_is_not_adopted(tmp_path):
    (tmp_path / "rescue-prompted-other-kernel").touch()
    assert not rescue.already_prompted(tmp_path, f"{_K}@100")
    assert rescue.claim_prompt(tmp_path, f"{_K}@100") is True


# --- #100: archived sessions nothing can revive (tmux is not installed) --------

_NOW_BOOT = "boot-now@100"
_OLD_BOOT = "boot-before@100"


def _archived(n: int, reason: str, boot_id: str = _OLD_BOOT) -> dict:
    sid = f"{n:08d}-1111-4111-8111-111111111111"
    return {"v": 1, "reason": reason, "archived_at": "2026-11-06T00:00:00+00:00",
            "entry": {"pid": 100 + n, "boot_id": boot_id, "cwd": f"/home/u/p{n}",
                      "claude": {"session_id": sid}}}


def test_awaiting_revival_is_the_revivers_candidates_from_an_earlier_boot():
    records = [
        _archived(1, "superseded-on-register"),
        _archived(2, "superseded-on-launch"),
        _archived(3, "shell-exited"),
        _archived(4, "ghost-restored"),
        # Terminal homes: the reviver never touches these, so they wait for nothing.
        _archived(5, "closed"), _archived(6, "dismissed"), _archived(7, "gave-up"),
        _archived(8, "untracked"), _archived(9, "exited"), _archived(10, "host-crash-loop"),
        # This boot's: not "from before the reboot".
        _archived(11, "shell-exited", boot_id=_NOW_BOOT),
    ]
    waiting = rescue.awaiting_revival(records, _NOW_BOOT)
    assert [r["entry"]["pid"] for r in waiting] == [101, 102, 103, 104]


def test_awaiting_revival_reads_every_terminal_reason_from_the_reviver():
    # One list of terminal reasons, the reviver's own: a reason added there
    # must stop counting here without a second edit.
    from crr.core import contracts, reviver
    for reason in contracts.ARCHIVE_REASONS:
        waiting = rescue.awaiting_revival([_archived(1, reason)], _NOW_BOOT)
        assert bool(waiting) == (reason not in reviver.TERMINAL_ARCHIVE_REASONS), reason


def test_awaiting_revival_compares_boots_the_one_way():
    # A record journaled before #138 carries the bare kernel id; it is this
    # boot's record, as classifier.same_boot says.
    legacy = _archived(1, "shell-exited", boot_id="boot-now")
    assert rescue.awaiting_revival([legacy], _NOW_BOOT) == []


def test_awaiting_revival_claims_nothing_without_a_boot_identity():
    # Unknown boot: "from before the reboot" cannot be said of any record.
    assert rescue.awaiting_revival([_archived(1, "superseded-on-register")], None) == []


def test_stranded_notice_is_one_line_naming_the_cause_and_the_listing_command():
    line = rescue.stranded_notice(3)
    assert "\n" not in line
    assert line.startswith("crr: 3 conversation(s) from before the last reboot")
    assert "tmux is not installed" in line
    assert "crr archive --list" in line


def _check(records, **kw):
    kw.setdefault("current_boot", _NOW_BOOT)
    kw.setdefault("tmux_available", False)
    kw.setdefault("unreadable", 0)
    return rescue.stranded_check(records, **kw)


def test_stranded_check_warns_when_sessions_wait_and_tmux_is_missing():
    ok, detail = _check([_archived(1, "superseded-on-register"),
                         _archived(2, "shell-exited"), _archived(3, "closed")])
    assert ok is False
    assert "2 session(s) from before the last reboot" in detail
    assert "tmux is not installed" in detail and "crr archive --list" in detail


def test_stranded_check_is_ok_when_nothing_waits():
    assert _check([]) == (True, "none waiting")
    assert _check([_archived(1, "closed")])[0] is True


def test_stranded_check_is_ok_with_tmux_and_says_how_many_wait():
    ok, detail = _check([_archived(1, "superseded-on-register")], tmux_available=True)
    assert ok is True
    assert "1 session(s) from before the last reboot" in detail
    assert "next revive pass" in detail
    assert _check([], tmux_available=True) == (True, "none waiting")


def test_stranded_check_is_unknown_without_a_boot_identity():
    ok, detail = _check([_archived(1, "superseded-on-register")], current_boot=None)
    assert ok is None
    assert "boot identity" in detail


def test_stranded_check_never_says_ok_over_archive_files_it_could_not_read():
    # Nothing readable waits, but two files could not be read: one of them
    # may be a waiting session. Not ok.
    ok, detail = _check([], unreadable=2)
    assert ok is None
    assert "2 archive file(s) could not be read" in detail
    # A warning it can already stand behind stays a warning, and says more
    # may be waiting.
    ok, detail = _check([_archived(1, "superseded-on-register")], unreadable=1)
    assert ok is False
    assert "at least 1 session(s)" in detail and "1 archive file(s) could not be read" in detail
    # With tmux present the reviver will find whatever is there, but the
    # count is still not a count.
    ok, detail = _check([], tmux_available=True, unreadable=1)
    assert ok is None
