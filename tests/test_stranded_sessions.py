"""#100's remaining gap: pre-reboot sessions nothing can revive.

After a reboot a new shell registers on a reused pid and the conversation
that pid used to hold is archived as ``superseded-on-register``. The revive
pass at shell start brings it back, but only with tmux. Without tmux it sat
in the archive unseen: off the journal, off every card, off ``crr status``.

Two places now say so where a person looks without the dashboard: the shell
start itself (``crr rescue-check``, one line, every start) and ``crr
doctor``. The pure rules are tested in ``test_rescue.py``; these drive the
two commands.
"""

import sys

import pytest

from crr import cli
from crr.adapters import state_dir
from crr.core import rescue
from crr.core.archive import ArchiveStore
from crr.core.journal import JournalStore, new_entry

_BOOT = "current-boot"


class _Boot:
    def current(self):
        return _BOOT


class _NoTmux:
    """tmux is not installed. Asking it anything else is a bug: there is
    nothing to ask, and each question would be a failed spawn at every
    shell start."""

    def __init__(self, *a, **k):
        pass

    def available(self):
        return False

    def __getattr__(self, name):
        raise AssertionError(f"tmux is not installed, yet crr called tmux.{name}")


class _Tmux:
    """tmux is installed and holds nothing."""

    def __init__(self, *a, **k):
        pass

    def available(self):
        return True

    def list_sessions(self):
        return set()

    def attached_sessions(self):
        return set()


def _sid(n: int) -> str:
    return f"{n:08d}-1111-4111-8111-111111111111"


def _archive(sd, n: int, reason: str = "superseded-on-register",
             boot_id: str = "boot-before-the-reboot") -> None:
    entry = new_entry(
        pid=4000 + n, cwd=f"/home/u/proj{n}", host="tab", shell="zsh", boot_id=boot_id,
        now="2026-11-05T00:00:00+00:00",
        claude={"session_id": _sid(n), "sid_source": "injected",
                "started": "2026-11-05T00:00:00+00:00", "skip_permissions": False})
    ArchiveStore(sd).archive(entry, reason, "2026-11-06T00:00:00+00:00")


@pytest.fixture
def shell_start(tmp_path, monkeypatch):
    """The state dir of a host with no tmux."""
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.boot_identity, "detect", lambda: _Boot())
    monkeypatch.setattr(cli.tmux, "RealTmux", _NoTmux)
    return tmp_path


def _rescue_check(monkeypatch, *, interactive: bool = True) -> int:
    """What the shim runs at a shell start. The tty patches are made here,
    in the test's call phase: pytest gives the setup phase a different
    ``sys.stdout``, so a fixture's patch would land on the wrong stream."""
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: interactive)
    return cli.main(["rescue-check"])


# --- the shell start ------------------------------------------------------------

def test_shell_start_says_sessions_wait_and_tmux_is_missing(shell_start, monkeypatch, capsys):
    _archive(shell_start, 1)
    _archive(shell_start, 2)
    _archive(shell_start, 3, reason="closed")      # the user's own close: not waiting
    assert _rescue_check(monkeypatch) == 0
    out, err = capsys.readouterr()
    # The shims run `crr rescue-check 2>/dev/null`: it must be on stdout.
    assert out == rescue.stranded_notice(2) + "\n"
    assert out.count("\n") == 1
    assert "tmux is not installed" in out and "crr archive --list" in out
    assert err == ""


def test_shell_start_says_it_again_at_the_next_shell_start(shell_start, monkeypatch, capsys):
    # Not once per boot: nothing has changed, and the sessions are still on
    # no card. The restore prompt's per-boot marker is not this notice's.
    _archive(shell_start, 1)
    for _ in range(2):
        assert _rescue_check(monkeypatch) == 0
        assert capsys.readouterr().out == rescue.stranded_notice(1) + "\n"
    assert rescue.already_prompted(shell_start, _BOOT) is False
    assert rescue.already_revived(shell_start, _BOOT) is False


def test_shell_start_is_silent_when_nothing_waits(shell_start, monkeypatch, capsys):
    _archive(shell_start, 1, reason="dismissed")
    _archive(shell_start, 2, reason="shell-exited", boot_id=_BOOT)   # this boot's
    assert _rescue_check(monkeypatch) == 0
    assert capsys.readouterr() == ("", "")


def test_shell_start_is_silent_with_no_archive_at_all(shell_start, monkeypatch, capsys):
    assert _rescue_check(monkeypatch) == 0
    assert capsys.readouterr() == ("", "")


def test_shell_start_without_tmux_reads_the_archive_and_nothing_else(
        shell_start, monkeypatch, capsys):
    # This runs at every shell start. With no tmux there is no session to
    # offer and no revival to make, so the journal, the process table and
    # the tab spawner are all left alone (tmux itself: see _NoTmux).
    _archive(shell_start, 1)

    def _not_needed(name):
        def boom(*a, **k):
            raise AssertionError(f"the no-tmux path touched {name}")
        return boom

    monkeypatch.setattr(cli, "JournalStore", _not_needed("the journal"))
    monkeypatch.setattr(cli.process_probe, "PsProcessProbe", _not_needed("ps"))
    monkeypatch.setattr(cli.process_probe, "PsProcessController", _not_needed("ps"))
    monkeypatch.setattr(cli, "_tab_spawner", _not_needed("the tab spawner"))
    monkeypatch.setattr(cli.reviver, "revive_crashed", _not_needed("the reviver"))
    # _cmd_rescue_check swallows every exception, so prove it by the output.
    assert _rescue_check(monkeypatch) == 0
    assert capsys.readouterr().out == rescue.stranded_notice(1) + "\n"


def test_shell_start_that_is_not_interactive_prints_nothing(shell_start, monkeypatch, capsys):
    _archive(shell_start, 1)
    assert _rescue_check(monkeypatch, interactive=False) == 0
    assert capsys.readouterr() == ("", "")


def test_shell_start_counts_what_it_could_read(shell_start, monkeypatch, capsys):
    # A corrupt archive file is not a reason to say nothing about the
    # sessions that were read.
    _archive(shell_start, 1)
    (shell_start / "archive" / f"{_sid(9)}.json").write_text("{not json", encoding="utf-8")
    assert _rescue_check(monkeypatch) == 0
    assert capsys.readouterr().out == rescue.stranded_notice(1) + "\n"


def test_shell_start_with_tmux_prints_no_stranded_notice(shell_start, monkeypatch, capsys):
    # With tmux the revive pass is what handles a waiting session; a record
    # it leaves in the archive is not "cannot be revived".
    monkeypatch.setattr(cli.tmux, "RealTmux", _Tmux)
    monkeypatch.setattr(cli.reviver, "revive_crashed", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_verify_guessed_sids", lambda *a, **k: None)
    monkeypatch.setattr(cli.process_probe, "PsProcessProbe", lambda t: object())
    monkeypatch.setattr(cli.process_probe, "PsProcessController",
                        lambda t: type("C", (), {"resume_session_ids": lambda s: set()})())
    _archive(shell_start, 1)
    assert _rescue_check(monkeypatch) == 0
    assert "tmux is not installed" not in capsys.readouterr().out


# --- crr doctor -----------------------------------------------------------------

def _doctor_line(capsys) -> str:
    out = capsys.readouterr().out
    lines = [line for line in out.splitlines() if rescue.STRANDED_LABEL in line]
    assert len(lines) == 1, out
    return lines[0]


@pytest.fixture
def doctor_host(tmp_path, monkeypatch):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.boot_identity, "detect", lambda: _Boot())
    real_which = cli.shutil.which

    def set_tmux(installed: bool) -> None:
        monkeypatch.setattr(
            cli.shutil, "which",
            lambda name, *a, **k: (("/usr/bin/tmux" if installed else None)
                                   if name == "tmux" else real_which(name, *a, **k)))

    set_tmux(False)
    return tmp_path, set_tmux


def test_doctor_warns_when_sessions_wait_and_tmux_is_missing(doctor_host, capsys):
    sd, _ = doctor_host
    _archive(sd, 1)
    _archive(sd, 2, reason="shell-exited")
    _archive(sd, 3, reason="gave-up")
    assert cli.main(["doctor"]) == 0
    line = _doctor_line(capsys)
    assert line.startswith(f"  [WARN] {rescue.STRANDED_LABEL} — 2 session(s) from before the last reboot")
    assert "tmux is not installed" in line and "`crr archive --list` lists them" in line


def test_doctor_is_ok_when_nothing_waits(doctor_host, capsys):
    sd, _ = doctor_host
    _archive(sd, 1, reason="closed")
    assert cli.main(["doctor"]) == 0
    assert _doctor_line(capsys) == f"  [ok  ] {rescue.STRANDED_LABEL} — none waiting"


def test_doctor_is_ok_with_tmux_and_counts_what_waits(doctor_host, capsys):
    sd, set_tmux = doctor_host
    set_tmux(True)
    _archive(sd, 1)
    assert cli.main(["doctor"]) == 0
    line = _doctor_line(capsys)
    assert line.startswith(f"  [ok  ] {rescue.STRANDED_LABEL} — 1 session(s)")
    assert "next revive pass" in line


def test_doctor_is_unknown_without_a_boot_identity(doctor_host, monkeypatch, capsys):
    sd, _ = doctor_host
    _archive(sd, 1)

    class _Raises:
        def current(self):
            raise OSError("no boot_id here")

    monkeypatch.setattr(cli.boot_identity, "detect", lambda: _Raises())
    assert cli.main(["doctor"]) == 0
    line = _doctor_line(capsys)
    assert line.startswith(f"  [unkn] {rescue.STRANDED_LABEL}")
    assert "boot identity" in line


def test_doctor_is_unknown_over_an_archive_file_it_could_not_read(doctor_host, capsys):
    sd, _ = doctor_host
    (sd / "archive").mkdir()
    (sd / "archive" / f"{_sid(9)}.json").write_text("{not json", encoding="utf-8")
    assert cli.main(["doctor"]) == 0
    line = _doctor_line(capsys)
    assert line.startswith(f"  [unkn] {rescue.STRANDED_LABEL}")
    assert "1 archive file(s) could not be read" in line


def test_doctor_does_not_repeat_what_the_tmux_line_already_says(doctor_host, capsys):
    # The tmux line says tmux is missing; this one says what that costs
    # right now. Neither is printed twice.
    sd, _ = doctor_host
    _archive(sd, 1)
    assert cli.main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert out.count("MISSING — revival unavailable") == 1
    assert out.count("cannot be revived") == 1


def test_the_journal_is_where_a_tracked_session_lives(doctor_host, capsys):
    # A crashed session still in the JOURNAL is on a card and in
    # `crr status`; it is not what this line counts.
    sd, _ = doctor_host
    JournalStore(sd).write(new_entry(
        pid=4242, cwd="/home/u/proj", host="tab", shell="zsh",
        boot_id="boot-before-the-reboot", now="2026-11-05T00:00:00+00:00",
        claude={"session_id": _sid(1), "sid_source": "injected",
                "started": "2026-11-05T00:00:00+00:00", "skip_permissions": False}))
    assert cli.main(["doctor"]) == 0
    assert _doctor_line(capsys) == f"  [ok  ] {rescue.STRANDED_LABEL} — none waiting"
