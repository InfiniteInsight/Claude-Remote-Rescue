#!/usr/bin/python3 -I
"""crr-wsl-repair: heal WSL's interop handler and dead DrvFs mounts (#196).

`crr wsl-repair --install` writes this file's exact text to
/usr/local/libexec/crr-wsl-repair (root:root, 0755), and crr-wsl-repair.service
runs it as root from a timer, at boot and whenever systemd remounts
binfmt_misc. So it imports nothing from crr and only the stdlib, and it takes
no input: no arguments, no environment, nothing read but /proc.

Each run makes two idempotent repairs in PID 1's mount namespace, which the
user manager and crr-web share:

1. If neither WSLInterop nor WSLInterop-late is registered, register
   WSLInterop (the string WSL's own /init uses). systemd can remount
   binfmt_misc over the instance WSL registered into.
2. For each DrvFs mount (9p, aname=drvfs), stat the mountpoint with a bounded
   wait. Only EIO or ENOTCONN means dead: then `umount -l` it and mount the
   same drive again, carrying over only an allowlist of validated options.
   Any other error, or no answer, is logged and left alone.

Every check and action prints one line; journald keeps them, so an incident
can be dated. The exit status is nonzero only when a repair it tried failed.
"""

from __future__ import annotations

import collections
import errno
import os
import posixpath
import re
import subprocess
import sys
import threading

BINFMT_MISC = "/proc/sys/fs/binfmt_misc"
INTEROP_HANDLERS = ("WSLInterop", "WSLInterop-late")
INTEROP_REGISTRATION = ":WSLInterop:M::MZ::/init:FP"
MOUNTINFO = "/proc/self/mountinfo"
UMOUNT = "/bin/umount"
MOUNT = "/bin/mount"

# Judgment calls, pinned by crr's tests to config.DEFAULTS
# (wsl_repair_stat_timeout_seconds, wsl_repair_command_timeout_seconds).
# A healthy stat answers in milliseconds; a stat that has not answered in 5s
# is reported and left for the next run. A cold DrvFs mount asks the Windows
# host for the drive, so umount and mount get longer.
STAT_TIMEOUT_SECONDS = 5
COMMAND_TIMEOUT_SECONDS = 30

# Only these errors mean the mount itself is gone (the 2026-12-01 incident
# was EIO). EACCES, ENOENT and the rest are not this program's business.
DEAD_ERRNOS = (errno.EIO, errno.ENOTCONN)

# The options carried from the dead mount to the new one, each with the only
# value shape accepted. Anything that does not match skips the whole mount:
# remounting without, say, uid= would hand every file to root.
_OPTION_PATTERNS = {
    "uid": r"[0-9]{1,10}",
    "gid": r"[0-9]{1,10}",
    "umask": r"[0-7]{1,4}",
    "fmask": r"[0-7]{1,4}",
    "dmask": r"[0-7]{1,4}",
    "metadata": None,  # a bare flag, never key=value
    "case": r"off|dir|force",
    "symlinkroot": r"/[A-Za-z0-9._/-]{0,255}",
}
_DRIVE = re.compile(r"[A-Za-z]:")
_MOUNTPOINT = re.compile(r"/mnt/[A-Za-z0-9_-]{1,64}")
_ESCAPE = re.compile(r"\\([0-7]{3})")
# What umount/mount run with: no inherited environment.
_ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"}

DrvfsMount = collections.namedtuple("DrvfsMount", "mountpoint mount_options super_options")


def log(line: str) -> None:
    print(line, flush=True)  # flushed: a run killed by its timeout keeps its lines


def _shown(text: str) -> str:
    """``text`` safe for one log line: mountinfo is the kernel's, but a
    mountpoint can hold any byte, a newline included."""
    return "".join(c if c.isprintable() else "?" for c in text)


def unescape(field: str) -> str:
    """Undo mountinfo's octal escapes (a backslash is \\134, a space \\040)."""
    return _ESCAPE.sub(lambda m: chr(int(m.group(1), 8)), field)


def parse_mountinfo(text: str) -> list:
    """The DrvFs mounts in /proc/self/mountinfo, one per mountpoint.

    A line is ``id parent dev root mountpoint options [optional...] - fstype
    source superoptions``, split on single spaces. Every field but the last
    escapes its spaces; the superoptions can hold a raw one (Docker Desktop
    mounts ``path=C:\\Program Files\\...``), so they are the whole rest.
    DrvFs is fstype 9p with aname=drvfs; its options sit ``;``-separated
    inside one comma field. When mounts stack, the later line is on top, and
    that is the one a stat of the mountpoint reaches.
    """
    found = {}
    for line in text.splitlines():
        fields = line.split(" ")
        try:
            sep = fields.index("-", 6)
            fstype, superopts = fields[sep + 1], " ".join(fields[sep + 3:])
        except (ValueError, IndexError):
            continue
        tokens = [unescape(t) for f in superopts.split(",") for t in f.split(";")]
        if fstype != "9p" or "aname=drvfs" not in tokens:
            continue
        mountpoint = unescape(fields[4])
        found[mountpoint] = DrvfsMount(mountpoint, fields[5].split(","), tokens)
    return list(found.values())


def drive_from_path(path: str):
    """``C:`` from a ``path=`` value of ``C:`` or ``C:\\``; None for anything
    else (a subdirectory, a UNC path, an injection)."""
    drive = path[:-1] if path.endswith("\\") else path
    return drive if _DRIVE.fullmatch(drive) else None


def valid_mountpoint(mountpoint: str) -> bool:
    return _MOUNTPOINT.fullmatch(mountpoint) is not None


def carried_options(super_options: list, mount_options: list):
    """(options to remount with, "") or (None, why the mount is skipped).

    Each option is carried once: mount.drvfs adds its own symlinkroot=, so a
    remounted drive lists it twice, and carrying both would add a copy per
    repair. One key with two different values skips the mount instead of
    guessing which one mount honoured.
    """
    carried = []
    seen = {}
    for token in super_options:
        key, sep, value = token.partition("=")
        if key not in _OPTION_PATTERNS:
            continue
        if key in seen:
            if seen[key] != token:
                return None, f"option {key} has two values ({_shown(seen[key])}, {_shown(token)})"
            continue
        seen[key] = token
        pattern = _OPTION_PATTERNS[key]
        if pattern is None:
            ok = not sep
        else:
            ok = bool(sep) and re.fullmatch(pattern, value) is not None
            if ok and key == "symlinkroot":
                ok = ".." not in value.split("/")
        if not ok:
            return None, f"option {_shown(token)} is not an accepted {key} value"
        carried.append(token)
    if "noatime" in mount_options:
        carried.append("noatime")
    return carried, ""


def remount_argv(mount):
    """(the mount argv that brings ``mount`` back, "") or (None, why not)."""
    if not valid_mountpoint(mount.mountpoint):
        return None, "mountpoint is not a single directory under /mnt/"
    paths = [t[len("path="):] for t in mount.super_options if t.startswith("path=")]
    if not paths:
        return None, "no path= option names the drive"
    drive = drive_from_path(paths[-1])
    if drive is None:
        return None, f"path={_shown(paths[-1])} is not a drive root"
    options, why = carried_options(mount.super_options, mount.mount_options)
    if options is None:
        return None, why
    argv = [MOUNT, "-t", "drvfs", drive, mount.mountpoint]
    if options:
        argv += ["-o", ",".join(options)]
    return argv, ""


def bounded_stat(path: str, timeout: float, stat=os.stat):
    """("ok", None), ("error", exc) or ("timeout", None).

    The stat runs on a daemon thread, so a hung DrvFs mount costs this run
    ``timeout`` seconds instead of hanging the unit until systemd kills it.
    """
    result = []

    def target():
        try:
            stat(path)
            result.append(("ok", None))
        except Exception as exc:  # noqa: BLE001 - reported, never raised
            result.append(("error", exc))

    worker = threading.Thread(target=target, daemon=True)
    worker.start()
    worker.join(timeout)
    return result[0] if result else ("timeout", None)


def run_command(argv: list, timeout: float):
    """(True, "") or (False, what went wrong). An argv, never a shell string.

    On a timeout the child is killed and not waited for: a process stuck in
    the kernel on a dead mount would make the wait hang too.
    """
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, env=_ENV, close_fds=True)
    except OSError as exc:
        return False, f"could not run {argv[0]}: {exc.strerror}"
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        return False, f"did not finish within {timeout}s"
    if proc.returncode == 0:
        return True, ""
    said = " ".join(out.decode("utf-8", "replace").split())
    return False, f"exited {proc.returncode}" + (f": {_shown(said)}" if said else "")


def write_register(path: str, data: str) -> None:
    """One write(2), as binfmt_misc's register file requires."""
    fd = os.open(path, os.O_WRONLY)
    try:
        os.write(fd, data.encode("ascii"))
    finally:
        os.close(fd)


def read_mountinfo() -> str:
    with open(MOUNTINFO, encoding="utf-8", errors="surrogateescape") as fh:
        return fh.read()


def repair_interop(binfmt_misc: str, *, exists, write, log) -> bool:
    """Register WSLInterop if no interop handler exists. False if that failed."""
    if any(exists(posixpath.join(binfmt_misc, name)) for name in INTEROP_HANDLERS):
        log("WSLInterop present")
        return True
    register = posixpath.join(binfmt_misc, "register")  # Linux paths, on any host
    if not exists(register):
        log("skip WSLInterop: binfmt_misc is not mounted (no register file)")
        return True
    try:
        write(register, INTEROP_REGISTRATION + "\n")
    except OSError as exc:
        log(f"FAILED to register WSLInterop: {exc.strerror or exc}")
        return False
    log("registered WSLInterop")
    return True


def repair_mounts(mounts: list, *, stat, run, log) -> bool:
    """Remount each dead DrvFs mount. False if any remount it tried failed."""
    ok = True
    for mount in mounts:
        # Statting is harmless anywhere; remount_argv decides what may be
        # touched, so only a valid /mnt/<name> ever reaches umount below.
        mp = _shown(mount.mountpoint)
        kind, exc = stat(mount.mountpoint, STAT_TIMEOUT_SECONDS)
        if kind == "ok":
            log(f"{mp} ok")
            continue
        if kind == "timeout":
            log(f"skip {mp}: stat did not answer within {STAT_TIMEOUT_SECONDS}s; "
                "leaving it alone")
            continue
        said = getattr(exc, "strerror", None) or str(exc)
        if getattr(exc, "errno", None) not in DEAD_ERRNOS:
            log(f"skip {mp}: stat said: {said}; only EIO or ENOTCONN means a dead mount")
            continue
        argv, why = remount_argv(mount)
        if argv is None:
            log(f"skip {mp}: dead (stat said: {said}) but {why}")
            continue
        done, detail = run([UMOUNT, "-l", mount.mountpoint], COMMAND_TIMEOUT_SECONDS)
        if not done:
            log(f"FAILED to remount {mp}: umount -l {mp} {detail}; left it as it was")
            ok = False
            continue
        done, detail = run(argv, COMMAND_TIMEOUT_SECONDS)
        if not done:
            manual = " ".join(["mount"] + argv[1:])
            log(f"FAILED to remount {mp}: mount {detail}; it is now unmounted, "
                f"so run as root: {manual}")
            ok = False
            continue
        log(f"remounted {mp} (stat said: {said})")
    return ok


def repair(*, argv, read_mountinfo=read_mountinfo, exists=os.path.exists,
           write=write_register, stat=bounded_stat, run=run_command, log=log,
           geteuid=None, binfmt_misc=BINFMT_MISC) -> int:
    """One run. 0 when nothing it tried failed, 1 when something did, 2 when
    it refused to run at all.

    ``geteuid`` is looked up per call, never bound at import: crr imports
    this module on every platform, and Windows' os has no geteuid.
    """
    if argv:
        log("crr-wsl-repair takes no arguments (crr-wsl-repair.service runs it)")
        return 2
    geteuid = geteuid or getattr(os, "geteuid", None)
    if geteuid is None or geteuid() != 0:
        log("crr-wsl-repair must run as root")
        return 2
    ok = repair_interop(binfmt_misc, exists=exists, write=write, log=log)
    try:
        mounts = parse_mountinfo(read_mountinfo())
    except OSError as exc:
        log(f"FAILED to read {MOUNTINFO}: {exc.strerror or exc}")
        return 1
    if not mounts:
        log("no DrvFs mounts found")
    if not repair_mounts(mounts, stat=stat, run=run, log=log):
        ok = False
    return 0 if ok else 1


def main() -> int:
    return repair(argv=sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
