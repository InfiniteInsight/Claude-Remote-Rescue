"""The root-run WSL repair program (#196).

Its source is installed verbatim as /usr/local/libexec/crr-wsl-repair and run
as root by a systemd timer, so every side effect is injected here: nothing in
these tests reads the real /proc, stats a real DrvFs mount, mounts anything or
writes to binfmt_misc.
"""

import ast
import errno
import os
import sys
import threading
import time
from pathlib import Path

import pytest

from crr.adapters import wsl_repair_program as prog
from crr.core.config import DEFAULTS

# Live lines from the incident host. OLD is the dead mount systemd's namespace
# held (path=C:\, noatime); NEW is a fresh `mount -t drvfs C: /mnt/c`.
OLD = (r"669 534 0:135 / /mnt/c rw,noatime - 9p C:\134 rw,aname=drvfs;path=C:\;"
       r"uid=1000;gid=1000;symlinkroot=/mnt/,cache=0x5,access=client,msize=65536,"
       r"trans=fd,rfd=13,wfd=13")
NEW = ("163 82 0:200 / /mnt/c rw,relatime - 9p C: rw,aname=drvfs;path=C:;uid=1000;"
       "gid=1000;symlinkroot=/mnt/,cache=0x5,access=client,msize=65536,trans=fd,"
       "rfd=3,wfd=3")
# Neighbours that must never be touched: WSL's own 9p drivers share, the root
# filesystem (with an optional propagation field) and a tmpfs.
DRIVERS = ("30 25 0:27 / /usr/lib/wsl/drivers ro,nosuid,nodev,noatime - 9p none "
           "rw,aname=drivers;fmask=222;dmask=222,mmap,access=client,msize=65536,"
           "trans=fd,rfd=7,wfd=7")
ROOT = "25 1 8:48 / / rw,relatime shared:1 - ext4 /dev/sdd rw,discard,errors=remount-ro"
TMPFS = "40 25 0:30 / /mnt/wsl rw,relatime shared:2 - tmpfs none rw"
# Docker Desktop's DrvFs mount on the same host: its super options hold a RAW
# space (only the earlier fields are octal-escaped).
DOCKER = (r"2898 534 0:187 / /Docker/host rw,noatime - 9p "
          r"C:\134Program\040Files\134Docker\134Docker\134resources rw,aname=drvfs;"
          r"path=C:\Program Files\Docker\Docker\resources;symlinkroot=/mnt/,cache=0x5,"
          r"access=client,msize=65536,trans=fd,rfd=3,wfd=3")

MOUNT_OLD = ["/bin/mount", "-t", "drvfs", "C:", "/mnt/c", "-o",
             "uid=1000,gid=1000,symlinkroot=/mnt/,noatime"]
MOUNT_NEW = ["/bin/mount", "-t", "drvfs", "C:", "/mnt/c", "-o",
             "uid=1000,gid=1000,symlinkroot=/mnt/"]
UMOUNT_C = ["/bin/umount", "-l", "/mnt/c"]


def _drvfs_line(mountpoint="/mnt/c", path="C:", extra="uid=1000;gid=1000",
                mount_opts="rw,noatime"):
    return (f"700 534 0:140 / {mountpoint} {mount_opts} - 9p {path} "
            f"rw,aname=drvfs;path={path};{extra},cache=0x5,access=client")


# --- parsing ------------------------------------------------------------------

def test_parse_finds_only_drvfs_mounts():
    text = "\n".join([ROOT, DRIVERS, TMPFS, OLD, ""])
    (m,) = prog.parse_mountinfo(text)
    assert m.mountpoint == "/mnt/c"
    assert "noatime" in m.mount_options
    assert "aname=drvfs" in m.super_options


def test_parse_splits_the_semicolon_options_inside_one_comma_field():
    (m,) = prog.parse_mountinfo(OLD)
    assert m.super_options[:6] == ["rw", "aname=drvfs", "path=C:\\", "uid=1000",
                                   "gid=1000", "symlinkroot=/mnt/"]
    assert "cache=0x5" in m.super_options


def test_parse_unescapes_octal_escapes():
    line = _drvfs_line(mountpoint=r"/mnt/my\040share", path=r"C:\134")
    (m,) = prog.parse_mountinfo(line)
    assert m.mountpoint == "/mnt/my share"
    assert "path=C:\\" in m.super_options


def test_parse_keeps_a_raw_space_inside_the_super_options():
    (m,) = prog.parse_mountinfo(DOCKER)
    assert m.mountpoint == "/Docker/host"
    assert "path=C:\\Program Files\\Docker\\Docker\\resources" in m.super_options
    assert "symlinkroot=/mnt/" in m.super_options


def test_a_dead_subdirectory_mount_outside_mnt_is_not_remounted():
    rec = _Recorder()
    assert _repair(DOCKER, _stat_raising(errno.EIO), rec) is True
    assert rec.ran == []
    (line,) = rec.lines
    assert line.startswith("skip /Docker/host: dead (stat said: Input/output error) but ")


def test_parse_skips_malformed_lines():
    assert prog.parse_mountinfo("garbage\n1 2 3\n\n") == []


def test_a_stacked_mountpoint_is_considered_once_using_the_top_mount():
    # mountinfo lists mounts in mount order, so the later line is on top: it is
    # the one a stat of the mountpoint reaches.
    (m,) = prog.parse_mountinfo("\n".join([OLD, NEW]))
    assert "relatime" in m.mount_options


# --- the remount argv ------------------------------------------------------------

def test_remount_argv_for_the_old_live_line():
    (m,) = prog.parse_mountinfo(OLD)
    assert prog.remount_argv(m) == (MOUNT_OLD, "")


def test_remount_argv_for_the_new_live_line():
    (m,) = prog.parse_mountinfo(NEW)
    assert prog.remount_argv(m) == (MOUNT_NEW, "")


def test_remount_carries_only_the_allowlisted_options():
    line = _drvfs_line(extra="uid=1000;gid=1000;umask=022;fmask=0111;dmask=0;metadata;"
                             "case=dir;symlinkroot=/mnt/;cache=0x5;msize=1;rfd=3;wfd=3",
                       mount_opts="rw,nosuid,noatime")
    (m,) = prog.parse_mountinfo(line)
    argv, why = prog.remount_argv(m)
    assert why == ""
    assert argv[-1] == ("uid=1000,gid=1000,umask=022,fmask=0111,dmask=0,metadata,"
                        "case=dir,symlinkroot=/mnt/,noatime")


def test_remount_carries_each_option_once():
    # Live, 2026-12-01: mount.drvfs adds its own symlinkroot=/mnt/, so a
    # remount that carries one over shows it twice. Carrying both would add
    # another copy on every repair.
    line = ("163 82 0:200 / /mnt/c rw,relatime - 9p C: rw,aname=drvfs;path=C:;uid=1000;"
            "gid=1000;symlinkroot=/mnt/;symlinkroot=/mnt/,cache=0x5,access=client")
    (m,) = prog.parse_mountinfo(line)
    argv, why = prog.remount_argv(m)
    assert why == ""
    assert argv[-1] == "uid=1000,gid=1000,symlinkroot=/mnt/"


def test_remount_skips_a_mount_whose_option_has_two_values():
    # Which uid= mount honoured is not this program's guess to make.
    line = _drvfs_line(extra="uid=1000;uid=0;gid=1000")
    (m,) = prog.parse_mountinfo(line)
    argv, why = prog.remount_argv(m)
    assert argv is None and "uid" in why


def test_remount_without_carried_options_has_no_empty_dash_o():
    line = "700 534 0:140 / /mnt/d rw,relatime - 9p D: rw,aname=drvfs;path=D:,cache=0x5"
    (m,) = prog.parse_mountinfo(line)
    assert prog.remount_argv(m) == (["/bin/mount", "-t", "drvfs", "D:", "/mnt/d"], "")


@pytest.mark.parametrize("path, drive", [
    ("C:", "C:"), ("C:\\", "C:"), ("d:", "d:"), ("Z:\\", "Z:"),
])
def test_drive_from_path_accepts_a_drive_root(path, drive):
    assert prog.drive_from_path(path) == drive


@pytest.mark.parametrize("path", [
    "C:;x", "C:\\Users", "CC:", "1:", "C", "", "\\\\server\\share", "C:\\\\", "C: ",
    "C:$(reboot)", "-C:",
])
def test_drive_from_path_refuses_anything_else(path):
    assert prog.drive_from_path(path) is None


@pytest.mark.parametrize("token", [
    "uid=1000;rm", "uid=$(reboot)", "uid=", "uid=-1", "uid=1000 0", "gid=10x",
    "umask=0x22", "umask=8", "fmask=99999", "dmask=a",
    "metadata=1", "case=off;x", "case=upper",
    "symlinkroot=/mnt/../etc", "symlinkroot=relative/", "symlinkroot=/mnt/ x",
    "symlinkroot=/mnt/$(x)",
])
def test_an_injection_shaped_option_skips_the_whole_mount(token):
    # Dropping just the bad option would remount with different semantics
    # (no uid= makes every file root's), so the dead mount is left alone.
    argv, why = prog.carried_options(["aname=drvfs", "path=C:", token], ["rw"])
    assert argv is None
    assert token.split("=", 1)[0] in why


@pytest.mark.parametrize("mountpoint", [
    "/etc", "/mnt", "/mnt/", "/mnt/c/../../etc", "/mnt/..", "/mnt/my share",
    "/mnt/c/sub", "/home/evan/c", "/mnt/c;x", "/mnt/.hidden",
])
def test_a_mountpoint_outside_a_single_mnt_entry_is_skipped(mountpoint):
    m = prog.DrvfsMount(mountpoint, ["rw"], ["aname=drvfs", "path=C:", "uid=1000"])
    argv, why = prog.remount_argv(m)
    assert argv is None
    assert "mountpoint" in why


def test_a_non_root_path_is_skipped_with_its_reason():
    m = prog.DrvfsMount("/mnt/c", ["rw"], ["aname=drvfs", "path=C:\\Users", "uid=1000"])
    argv, why = prog.remount_argv(m)
    assert argv is None and "path" in why


def test_a_mount_without_a_path_option_is_skipped():
    m = prog.DrvfsMount("/mnt/c", ["rw"], ["aname=drvfs", "uid=1000"])
    argv, why = prog.remount_argv(m)
    assert argv is None and "path" in why


# --- dead detection and repair ----------------------------------------------------

class _Recorder:
    """Records commands run and log lines; answers each command from a script."""

    def __init__(self, results=None):
        self.ran = []
        self.lines = []
        self._results = list(results or [])

    def run(self, argv, timeout):
        self.ran.append((list(argv), timeout))
        return self._results.pop(0) if self._results else (True, "")

    def log(self, line):
        self.lines.append(line)


def _stat_raising(code):
    def stat(path, timeout):
        return ("error", OSError(code, os.strerror(code)))
    return stat


def _repair(text, stat, rec):
    return prog.repair_mounts(prog.parse_mountinfo(text), stat=stat, run=rec.run, log=rec.log)


@pytest.mark.parametrize("code", [errno.EIO, errno.ENOTCONN])
def test_a_dead_mount_is_lazily_unmounted_then_remounted(code):
    rec = _Recorder()
    assert _repair(OLD, _stat_raising(code), rec) is True
    timeout = prog.COMMAND_TIMEOUT_SECONDS
    assert rec.ran == [(UMOUNT_C, timeout), (MOUNT_OLD, timeout)]
    assert rec.lines == [f"remounted /mnt/c (stat said: {os.strerror(code)})"]


@pytest.mark.parametrize("code", [errno.EACCES, errno.ENOENT, errno.ESTALE, errno.EPERM])
def test_any_other_stat_error_leaves_the_mount_alone(code):
    rec = _Recorder()
    assert _repair(OLD, _stat_raising(code), rec) is True
    assert rec.ran == []
    (line,) = rec.lines
    assert line.startswith("skip /mnt/c") and os.strerror(code) in line


def test_a_stat_that_does_not_answer_leaves_the_mount_alone():
    rec = _Recorder()
    assert _repair(OLD, lambda p, t: ("timeout", None), rec) is True
    assert rec.ran == []
    assert rec.lines == [f"skip /mnt/c: stat did not answer within "
                         f"{prog.STAT_TIMEOUT_SECONDS}s; leaving it alone"]


def test_a_healthy_mount_is_left_alone_and_says_so():
    rec = _Recorder()
    assert _repair(OLD, lambda p, t: ("ok", None), rec) is True
    assert rec.ran == []
    assert rec.lines == ["/mnt/c ok"]


def test_the_stat_is_bounded_by_the_named_timeout():
    seen = []
    rec = _Recorder()
    _repair(OLD, lambda p, t: seen.append((p, t)) or ("ok", None), rec)
    assert seen == [("/mnt/c", prog.STAT_TIMEOUT_SECONDS)]


def test_a_dead_mount_with_unsafe_options_is_logged_and_not_touched():
    line = _drvfs_line(extra="uid=1000;gid=$(reboot)")
    rec = _Recorder()
    assert _repair(line, _stat_raising(errno.EIO), rec) is True
    assert rec.ran == []
    (msg,) = rec.lines
    assert msg.startswith("skip /mnt/c") and "gid" in msg


def test_a_dead_mount_outside_mnt_is_never_remounted():
    line = _drvfs_line(mountpoint="/etc")
    rec = _Recorder()
    assert _repair(line, _stat_raising(errno.EIO), rec) is True
    assert rec.ran == []
    (msg,) = rec.lines
    assert msg.startswith("skip /etc: dead") and "mountpoint" in msg


def test_a_healthy_mount_outside_mnt_just_reports_ok():
    # Statting is harmless anywhere; a skip line every run for a healthy
    # Docker Desktop mount would be noise.
    rec = _Recorder()
    _repair(DOCKER, lambda p, t: ("ok", None), rec)
    assert rec.lines == ["/Docker/host ok"] and rec.ran == []


def test_a_mountpoint_is_shown_without_control_characters():
    line = _drvfs_line(mountpoint=r"/mnt/c\012FAKE")
    rec = _Recorder()
    _repair(line, _stat_raising(errno.EIO), rec)
    (msg,) = rec.lines
    assert "\n" not in msg and msg.startswith("skip /mnt/c?FAKE: dead")


def test_a_failed_umount_skips_the_mount_and_reports_failure():
    rec = _Recorder(results=[(False, "umount said: target is busy")])
    assert _repair(OLD, _stat_raising(errno.EIO), rec) is False
    assert [argv for argv, _ in rec.ran] == [UMOUNT_C]
    (line,) = rec.lines
    assert line.startswith("FAILED to remount /mnt/c") and "target is busy" in line


def test_a_failed_mount_names_the_manual_command():
    rec = _Recorder(results=[(True, ""), (False, "exited 32: mount failed")])
    assert _repair(OLD, _stat_raising(errno.EIO), rec) is False
    (line,) = rec.lines
    assert line.startswith("FAILED to remount /mnt/c")
    assert "now unmounted" in line
    assert "mount -t drvfs C: /mnt/c -o uid=1000,gid=1000,symlinkroot=/mnt/,noatime" in line


def test_one_failed_mount_does_not_stop_the_others():
    text = "\n".join([OLD, _drvfs_line(mountpoint="/mnt/d", path="D:")])
    rec = _Recorder(results=[(False, "busy"), (True, ""), (True, "")])
    assert _repair(text, _stat_raising(errno.EIO), rec) is False
    assert [argv[-1] for argv, _ in rec.ran] == ["/mnt/c", "/mnt/d", "uid=1000,gid=1000,noatime"]


# --- interop --------------------------------------------------------------------

def _interop(present, register=True, write_error=None):
    written, lines = [], []

    def exists(path):
        name = os.path.basename(path)
        return name in present or (name == "register" and register)

    def write(path, data):
        if write_error:
            raise write_error
        written.append((path, data))

    ok = prog.repair_interop("/bfm", exists=exists, write=write, log=lines.append)
    return ok, written, lines


def test_interop_is_registered_when_both_handlers_are_absent():
    ok, written, lines = _interop(present=())
    assert ok is True
    assert written == [("/bfm/register", ":WSLInterop:M::MZ::/init:FP\n")]
    assert lines == ["registered WSLInterop"]


def test_proc_paths_are_posix_whatever_the_host(monkeypatch):
    # Windows CI: os.path.join wrote '/bfm\\register'. The paths are Linux's.
    import ntpath
    monkeypatch.setattr(prog.os, "path", ntpath)
    _ok, written, _lines = _interop(present=())
    assert written == [("/bfm/register", ":WSLInterop:M::MZ::/init:FP\n")]


def test_the_registration_string_is_the_one_the_existing_unit_uses():
    assert prog.INTEROP_REGISTRATION == ":WSLInterop:M::MZ::/init:FP"
    cli_src = (Path(prog.__file__).parent.parent / "cli.py").read_text(encoding="utf-8")
    assert prog.INTEROP_REGISTRATION in cli_src


@pytest.mark.parametrize("present", [("WSLInterop",), ("WSLInterop-late",),
                                     ("WSLInterop", "WSLInterop-late")])
def test_interop_is_left_alone_when_a_handler_exists(present):
    ok, written, lines = _interop(present=present)
    assert ok is True and written == []
    assert lines == ["WSLInterop present"]


def test_interop_is_skipped_when_binfmt_misc_is_not_mounted():
    ok, written, lines = _interop(present=(), register=False)
    assert ok is True and written == []
    assert lines and lines[0].startswith("skip WSLInterop")


def test_a_failed_interop_registration_is_reported():
    ok, written, lines = _interop(present=(), write_error=OSError(errno.EINVAL, "Invalid argument"))
    assert ok is False
    assert lines == ["FAILED to register WSLInterop: Invalid argument"]


# --- one whole run ---------------------------------------------------------------

def _run_once(text, stat, results=None, present=("WSLInterop",), geteuid=lambda: 0, argv=()):
    rec = _Recorder(results)
    written = []
    rc = prog.repair(
        argv=list(argv),
        read_mountinfo=lambda: text,
        exists=lambda p: os.path.basename(p) in present or p.endswith("register"),
        write=lambda p, d: written.append((p, d)),
        stat=stat, run=rec.run, log=rec.log, geteuid=geteuid,
    )
    return rc, rec, written


def test_a_healthy_run_exits_zero_and_logs_each_check():
    rc, rec, written = _run_once(OLD, lambda p, t: ("ok", None))
    assert rc == 0 and rec.ran == [] and written == []
    assert rec.lines == ["WSLInterop present", "/mnt/c ok"]


def test_a_successful_repair_exits_zero():
    rc, rec, written = _run_once(OLD, _stat_raising(errno.EIO), present=())
    assert rc == 0
    assert written == [(prog.BINFMT_MISC + "/register", ":WSLInterop:M::MZ::/init:FP\n")]
    assert [argv for argv, _ in rec.ran] == [UMOUNT_C, MOUNT_OLD]


def test_skips_alone_exit_zero():
    rc, _rec, _written = _run_once(OLD, lambda p, t: ("timeout", None))
    assert rc == 0


def test_a_failed_repair_exits_nonzero():
    rc, _rec, _written = _run_once(OLD, _stat_raising(errno.EIO), results=[(False, "busy")])
    assert rc == 1


def test_no_drvfs_mounts_is_said_plainly():
    rc, rec, _written = _run_once(ROOT, lambda p, t: ("ok", None))
    assert rc == 0
    assert rec.lines == ["WSLInterop present", "no DrvFs mounts found"]


def test_an_unreadable_mountinfo_is_a_failure():
    rec = _Recorder()

    def boom():
        raise OSError(errno.EACCES, "Permission denied")

    rc = prog.repair(argv=[], read_mountinfo=boom, exists=lambda p: True,
                     write=lambda p, d: None, stat=lambda p, t: ("ok", None),
                     run=rec.run, log=rec.log, geteuid=lambda: 0)
    assert rc == 1
    assert rec.lines[-1] == "FAILED to read /proc/self/mountinfo: Permission denied"


def test_it_takes_no_arguments():
    rc, rec, written = _run_once(OLD, _stat_raising(errno.EIO), argv=["--now"])
    assert rc == 2 and rec.ran == [] and written == []
    assert "takes no arguments" in rec.lines[0]


def test_it_refuses_to_run_as_a_normal_user():
    rc, rec, written = _run_once(OLD, _stat_raising(errno.EIO), geteuid=lambda: 1000)
    assert rc == 2 and rec.ran == [] and written == []
    assert "root" in rec.lines[0]


def test_it_imports_where_os_has_no_geteuid():
    # crr.cli and the systemd adapter import this module on every platform,
    # and Windows' os has no geteuid: binding it at import broke crr there.
    import subprocess
    code = ("import os, runpy; os.__dict__.pop('geteuid', None); "
            f"ns = runpy.run_path({str(Path(prog.__file__))!r}, run_name='crr_probe'); "
            "print(ns['repair'](argv=[], log=lambda line: None))")
    r = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True,
                       text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "2"  # and with no way to tell, it refuses to run


# --- the real side-effect primitives, on harmless targets ------------------------

def test_bounded_stat_reports_ok_and_errors(tmp_path):
    assert prog.bounded_stat(str(tmp_path), 5) == ("ok", None)
    kind, exc = prog.bounded_stat(str(tmp_path / "missing"), 5)
    assert kind == "error" and exc.errno == errno.ENOENT


def test_bounded_stat_gives_up_on_a_stat_that_hangs():
    release = threading.Event()
    start = time.monotonic()
    try:
        result = prog.bounded_stat("/mnt/c", 0.2, stat=lambda p: release.wait(30))
    finally:
        release.set()
    assert result == ("timeout", None)
    assert time.monotonic() - start < 5


@pytest.mark.skipif(os.name != "posix", reason="runs real POSIX tools (true, sh, sleep)")
def test_run_command_reports_success_failure_and_timeout():
    assert prog.run_command(["true"], 5) == (True, "")
    ok, detail = prog.run_command(["sh", "-c", "echo no such device >&2; exit 32"], 5)
    assert ok is False and detail == "exited 32: no such device"
    ok, detail = prog.run_command(["/nonexistent/mount"], 5)
    assert ok is False and "could not run" in detail
    start = time.monotonic()
    ok, detail = prog.run_command(["sleep", "30"], 0.2)
    assert ok is False and "did not finish within 0.2s" in detail
    assert time.monotonic() - start < 5


@pytest.mark.skipif(os.name != "posix", reason="runs real POSIX tools (true, sh, sleep)")
def test_run_command_does_not_inherit_the_callers_environment(monkeypatch):
    monkeypatch.setenv("CRR_LEAK", "yes")
    ok, detail = prog.run_command(["sh", "-c", 'test -z "$CRR_LEAK" || exit 3'], 5)
    assert ok is True, detail


# --- the program is self-contained ------------------------------------------------

_SRC = Path(prog.__file__).read_text(encoding="utf-8")
_STDLIB_ALLOWED = {"__future__", "errno", "os", "posixpath", "re", "subprocess", "sys", "threading",
                   "collections"}


def test_the_program_imports_only_the_stdlib_and_nothing_from_crr():
    tree = ast.parse(_SRC)
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "relative import in the installed program"
            names.add(node.module.split(".")[0])
    assert names <= _STDLIB_ALLOWED, names - _STDLIB_ALLOWED


def test_the_program_parses_on_older_system_pythons():
    # /usr/bin/python3 runs it, not crr's venv: Ubuntu 22.04 ships 3.10.
    ast.parse(_SRC, feature_version=(3, 8))


def test_the_program_has_a_main_guard():
    assert 'if __name__ == "__main__":' in _SRC
    assert callable(prog.main)


def test_the_program_timeouts_are_the_named_config_defaults():
    # The program cannot read crr config (it imports nothing from crr), so its
    # two waits are pinned to their versioned defaults here instead.
    assert prog.STAT_TIMEOUT_SECONDS == DEFAULTS["wsl_repair_stat_timeout_seconds"]
    assert prog.COMMAND_TIMEOUT_SECONDS == DEFAULTS["wsl_repair_command_timeout_seconds"]
