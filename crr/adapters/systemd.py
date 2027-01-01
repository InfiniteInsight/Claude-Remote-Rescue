"""systemd watchdog adapter (Linux) — generates the revive timer + service.

A user timer fires ``crr revive`` on a fixed interval so revival is
autonomous. This adapter only *builds and writes* the unit files and
reports the enable/linger commands as data; running them (a real change to
the live user manager) is the composition root's job on explicit request,
never a side effect of generation or tests.

The unit environment is made self-sufficient because a user service does
NOT inherit the interactive shell's exported vars:

- ``XDG_STATE_HOME`` is baked from the resolved value, or the service would
  fall back to the default and watch the wrong (empty) state dir — silently
  reviving nothing ([lesson: interop PATH], generalized to state).
- ``PATH`` is derived from the resolved locations of the binaries
  ``crr revive`` actually calls (tmux, ps, claude) plus system dirs — not a
  blanket copy of the current $PATH, which carries venv/ephemeral entries
  absent at service runtime. A missing ``claude`` on PATH would make every
  revived session die instantly on exec.

Invoked only from crr.cli; no core port (core never spawns services).
"""

from __future__ import annotations

import base64
import hashlib
import os
import shlex
import shutil
import subprocess
from pathlib import Path

from crr.adapters import wsl_repair_program
from crr.core import artifact_stamp
from crr.core.config import DEFAULTS
from crr.core.service import UnitState


def _stamp() -> str:
    """Version stamp for generated artifacts (audit P7): every STORED crr
    artifact carries a version so a stale shape is distinguishable later;
    generated install artifacts get the same discipline."""
    return f"# {artifact_stamp.current().text()}\n"

SERVICE_NAME = "crr-revive.service"
TIMER_NAME = "crr-revive.timer"
USER_MANAGER_FALLBACK_UNIT = "crr-user-manager.service"
WEB_SERVICE_NAME = "crr-web.service"
AWAKE_SERVICE_NAME = "crr-awake.service"

# crr's three units under the names the user sees (`crr service status`).
CRR_UNITS = (
    ("watchdog", TIMER_NAME),
    ("dashboard", WEB_SERVICE_NAME),
    ("keep-awake", AWAKE_SERVICE_NAME),
)

# Binaries `crr revive` shells out to (directly or via the revived command).
SERVICE_BINARIES = ("tmux", "ps", "claude")

_SYSTEM_PATH_DIRS = (
    "/usr/local/sbin", "/usr/local/bin",
    "/usr/sbin", "/usr/bin", "/sbin", "/bin",
)


def resolve_service_path(
    crr_bin: str, extra_binaries: tuple[str, ...] = ()
) -> tuple[str, list[str]]:
    """Return (PATH string, list of unresolved binary names).

    Dirs are ordered: crr's own dir, then the dirs of each resolved binary
    (SERVICE_BINARIES followed by any caller-supplied ``extra_binaries``) in
    the order the current PATH has them, then existing system dirs —
    deduped. That order is what makes the unit run the same ``claude`` the
    shell does (``_in_shell_order``).

    ``extra_binaries`` exists for host-specific extras a caller wants baked
    in without touching SERVICE_BINARIES itself — e.g. the CLI passes
    ``("wt.exe", "wsl.exe")`` on WSL, since a service's PATH does not
    inherit the interactive shell's Windows-appended entries and the tab
    spawner shells out to them directly ([lesson: interop PATH]).
    """
    dirs: list[str] = []

    def add(d: str) -> None:
        if d and d not in dirs:
            dirs.append(d)

    own_dir = os.path.dirname(os.path.abspath(crr_bin))
    add(own_dir)
    missing: list[str] = []
    found_dirs: list[str] = []
    resolved: dict[str, str] = {}
    for name in (*SERVICE_BINARIES, *extra_binaries):
        found = shutil.which(name)
        if found:
            found_dirs.append(os.path.dirname(os.path.abspath(found)))
            resolved[name] = os.path.abspath(found)
        else:
            missing.append(name)
    for d in _in_shell_order(found_dirs, os.environ.get("PATH", "")):
        add(d)
    for d in _SYSTEM_PATH_DIRS:
        if os.path.isdir(d):
            add(d)
    # crr's own dir leads, unless it holds a different copy of a binary the
    # shell resolves elsewhere: crr beside an old npm claude in /usr/local/bin.
    # Nothing calls crr by name on this PATH, so moving it back costs nothing.
    if any(first_on_path(name, own_dir) not in (None, where) for name, where in resolved.items()):
        dirs.remove(own_dir)
        dirs.append(own_dir)
    return ":".join(dirs), missing


def first_on_path(name: str, path: str) -> str | None:
    """The executable ``name`` a lookup through ``path`` runs, or None."""
    for directory in path.split(os.pathsep):
        candidate = os.path.join(directory or ".", name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _in_shell_order(dirs: list[str], shell_path: str) -> list[str]:
    """``dirs`` reordered as they appear in ``shell_path``.

    ``which`` found each binary by walking that PATH, so any subset of its
    dirs kept in the same order resolves every binary to the same file. Any
    other order lets the dir found for one binary shadow another: adding dirs
    per binary put tmux's /usr/bin ahead of claude's ~/.local/bin, and an old
    /usr/bin/claude then ran in every revival (#165). Dirs not on that PATH
    keep their place after the rest.
    """
    rank: dict[str, int] = {}
    for i, entry in enumerate(shell_path.split(os.pathsep)):
        if entry:
            rank.setdefault(os.path.abspath(entry), i)
    return sorted(dirs, key=lambda d: rank.get(d, len(rank)))


def revive_service_unit(crr_bin: str, path: str, state_home: str) -> str:
    # KillMode=process is load-bearing, not a nicety: this is a Type=oneshot
    # service whose whole job is to spawn DETACHED tmux sessions and exit.
    # Under the default KillMode=control-group, systemd reaps every process in
    # the service's cgroup when the oneshot finishes — including the tmux
    # server it just started — so the revived sessions die the instant the
    # watchdog completes (a silent, total failure of revival). KillMode=process
    # kills only crr itself on stop and leaves the tmux server alone.
    # (Found on real systemd during the hardware acceptance test.)
    return (
        _stamp()
        + "[Unit]\n"
        "Description=Claude-Remote-Rescue watchdog (revive crashed claude sessions)\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        "KillMode=process\n"
        f"Environment=PATH={path}\n"
        f"Environment=XDG_STATE_HOME={state_home}\n"
        f"ExecStart={crr_bin} revive\n"
    )


def revive_timer_unit(interval_seconds: int) -> str:
    return (
        _stamp()
        + "[Unit]\n"
        "Description=Claude-Remote-Rescue watchdog timer\n"
        "\n"
        "[Timer]\n"
        f"OnBootSec={interval_seconds}s\n"
        f"OnUnitActiveSec={interval_seconds}s\n"
        "Persistent=true\n"
        "\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )


def web_service_unit(
    crr_bin: str, path: str, state_home: str, port: int, wsl_distro: str = "",
    *, restart_seconds: int = DEFAULTS["web_restart_seconds"],
) -> str:
    """A long-running dashboard service (loopback; tailnet-served).

    Type=simple + Restart so the dashboard stays up across crashes, and
    WantedBy=default.target + linger so it survives logout and comes back
    at (re)boot — the ROADMAP's "dashboard reachable after reboot".

    ``wsl_distro``, when given, bakes ``WSL_DISTRO_NAME`` the same way
    ``XDG_STATE_HOME`` is baked above: the service does not inherit the
    interactive shell's exported vars, and cli.py's tab-spawner selection
    reads ``os.environ.get("WSL_DISTRO_NAME")`` at request time to target
    ``wsl.exe --distribution <name>`` — unbaked, a multi-distro host would
    silently open the tab in the *default* distro instead of this one.

    ``restart_seconds`` (audit P5) is the same judgment call as the watchdog
    interval — a named config default (``web_restart_seconds``), not a
    baked literal; the default here only covers callers with no Config to
    hand.

    KillMode=process (#140), for the same reason as the revive unit: a
    dashboard Reopen/Restore starts the tmux server from this process, so
    it lands in this unit's cgroup. Under the default control-group mode
    every web restart — a deploy, a crash-restart — killed those sessions.
    """
    distro_line = f"Environment=WSL_DISTRO_NAME={wsl_distro}\n" if wsl_distro else ""
    return (
        _stamp()
        + "[Unit]\n"
        "Description=Claude-Remote-Rescue dashboard (loopback; tailnet-served)\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        "KillMode=process\n"
        f"Environment=PATH={path}\n"
        f"Environment=XDG_STATE_HOME={state_home}\n"
        f"{distro_line}"
        f"ExecStart={crr_bin} web --port {port}\n"
        "Restart=on-failure\n"
        f"RestartSec={restart_seconds}\n"
        "\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def awake_service_unit(
    crr_bin: str, path: str, state_home: str,
    *, restart_seconds: int = DEFAULTS["web_restart_seconds"],
) -> str:
    """The loop that holds the machine awake while a session is live.

    Its own unit rather than a job inside crr-web: the hold is a child of
    whatever process owns it, and tying that to the dashboard would couple
    "am I serving a page" to "may this machine sleep".

    No ``KillSignal=`` override — the default SIGTERM is what lets the loop
    release the hold in its ``finally`` before exiting.
    """
    return (
        _stamp()
        + "[Unit]\n"
        "Description=Claude-Remote-Rescue keep-awake\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        f"Environment=PATH={path}\n"
        f"Environment=XDG_STATE_HOME={state_home}\n"
        f"ExecStart={crr_bin} awake\n"
        "Restart=on-failure\n"
        f"RestartSec={restart_seconds}\n"
        "\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def stop_awake_command() -> list[str]:
    """Stop the keep-awake loop, which IS how the hold is released."""
    return ["systemctl", "--user", "stop", AWAKE_SERVICE_NAME]


# crr-web as the user manager has it LOADED (#161). `crr service stop`,
# `crr deploy` (#181) and `crr config set`'s restart hint read KillMode; the
# dashboard port reads MainPID. The loaded values, not the unit file: the
# file on disk can be newer than what systemd loaded (no daemon-reload yet),
# and the loaded unit is what a stop or restart acts on.
WEB_RUNTIME_PROPS = ("LoadState", "ActiveState", "KillMode", "MainPID")


def web_unit_props(timeout: float) -> dict[str, str] | None:
    """crr-web.service's ``WEB_RUNTIME_PROPS`` from ``systemctl --user show``.

    None when the user manager can't answer: no systemctl, no user bus, a
    timeout, or no output. A unit that isn't installed still answers (with
    LoadState=not-found); the helpers below read that as unknown.
    """
    if shutil.which("systemctl") is None:
        return None
    try:
        r = subprocess.run(
            ["systemctl", "--user", "show", WEB_SERVICE_NAME,
             "-p", ",".join(WEB_RUNTIME_PROPS)],
            capture_output=True, text=True, timeout=timeout,
        )
    except (subprocess.SubprocessError, OSError):
        return None
    if r.returncode != 0:
        return None
    props: dict[str, str] = {}
    for line in (r.stdout or "").splitlines():
        key, sep, value = line.partition("=")
        if sep:
            props[key.strip()] = value.strip()
    return props or None


def loaded_kill_mode(props: dict[str, str] | None) -> str | None:
    """crr-web's loaded KillMode, or None when it is unknown.

    Unknown covers no answer and a unit that isn't loaded: systemd reports
    the default ``control-group`` for a unit it could not find, which says
    nothing about any unit file. Only ``process`` (#140) spares the tmux
    servers a dashboard Reopen/Restore started in crr-web's cgroup.
    """
    if not props or props.get("LoadState") != "loaded":
        return None
    return props.get("KillMode") or None


def _port_from_words(words: list[str]) -> int | None:
    """The valid ``--port N`` / ``--port=N`` in an argv, or None."""
    for i, word in enumerate(words):
        if word == "--port" and i + 1 < len(words):
            raw = words[i + 1]
        elif word.startswith("--port="):
            raw = word[len("--port="):]
        else:
            continue
        if raw.isdigit() and 0 < int(raw) < 65536:
            return int(raw)
    return None


def parse_web_port(unit_text: str) -> int | None:
    """The ``--port`` in a crr-web unit's ExecStart, or None if it has none
    or it isn't a valid port. Reads what ``web_service_unit`` writes."""
    for line in unit_text.splitlines():
        if not line.startswith("ExecStart="):
            continue
        port = _port_from_words(line[len("ExecStart="):].split())
        if port is not None:
            return port
    return None


# Where running_web_port reads a process's argv; a test seam.
PROC_ROOT = Path("/proc")


def running_main_pid(props: dict[str, str] | None) -> int | None:
    """crr-web's main pid from ``web_unit_props``, or None unless it is
    active with a main process (systemd reports MainPID=0 for none)."""
    if not props or props.get("ActiveState") != "active":
        return None
    raw = props.get("MainPID", "")
    return int(raw) if raw.isdigit() and int(raw) > 0 else None


def parse_cmdline_port(raw: bytes) -> int | None:
    """The ``--port`` of a ``crr web`` process from its ``/proc/<pid>/cmdline``
    (NUL-separated argv), or None when it isn't ``crr web`` or has no valid
    port. NULs, not spaces, separate the words, so a path with a space in it
    stays one word."""
    words = [w.decode("utf-8", "replace") for w in raw.split(b"\0") if w]
    if "web" not in words:
        return None
    return _port_from_words(words)


def running_web_port(props: dict[str, str] | None,
                     proc_root: Path | None = None) -> int | None:
    """The port the RUNNING crr-web listens on, from its main process's argv.

    This beats the unit file: ``crr systemd --install`` rewrites the unit but
    its ``enable --now`` does not restart a running crr-web, so until a
    restart the process is still on the port it started with. None when
    crr-web isn't active, or its argv can't be read or carries no port.
    """
    pid = running_main_pid(props)
    if pid is None:
        return None
    try:
        raw = ((proc_root or PROC_ROOT) / str(pid) / "cmdline").read_bytes()
    except OSError:
        return None
    return parse_cmdline_port(raw)


def installed_web_port(home: Path) -> int | None:
    """The port the INSTALLED crr-web unit serves on; None when no unit is
    installed or its ExecStart carries no readable port. This, not config, is
    where the running dashboard is until `crr systemd --install` is re-run."""
    try:
        text = (unit_dir(home) / WEB_SERVICE_NAME).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    return parse_web_port(text)


def parse_unit_path(unit_text: str) -> str | None:
    """The PATH a unit's ``Environment=`` lines give its service, or None.

    Reads what ``revive_service_unit`` writes (``Environment=PATH=...``)
    with systemd's rules around it: a line holds space-separated
    assignments, quoted or not; a later assignment wins; an empty
    ``Environment=`` resets them; a line that can't be split is ignored.
    None when that leaves no PATH, or an empty one.
    """
    path = None
    for line in unit_text.splitlines():
        line = line.strip()
        if not line.startswith("Environment="):
            continue
        try:
            words = shlex.split(line[len("Environment="):])
        except ValueError:
            continue
        if not words:
            path = None
        for word in words:
            if word.startswith("PATH="):
                path = word[len("PATH="):]
    return path or None


def installed_revive_path(home: Path) -> str | None:
    """The PATH the INSTALLED watchdog unit runs ``crr revive`` with; None
    when no unit is installed or it sets no readable PATH (#189).

    ``crr systemd --install`` resolved it (#165), and every watchdog
    revival runs under it. crr.cli hands it to revivals started anywhere
    else too. It is read back, never recomputed: the resolver reads the
    caller's PATH, and the caller's PATH is the one that can't be trusted
    (a login shell before its PATH is set up).
    """
    try:
        text = (unit_dir(home) / SERVICE_NAME).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    return parse_unit_path(text)


def installed_stamps(home: Path) -> list[tuple[str, artifact_stamp.Stamp | None]]:
    """``(unit name, stamp)`` for each of crr's user units that is installed
    (#46). The stamp is None for a unit that carries none, or that cannot be
    read as text: installed, but it cannot say which crr generated it.
    """
    found = []
    for name in (SERVICE_NAME, TIMER_NAME, WEB_SERVICE_NAME, AWAKE_SERVICE_NAME):
        path = unit_dir(home) / name
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, ValueError):
            text = None
        found.append((name, artifact_stamp.parse(text)))
    return found


def unit_dir(home: Path) -> Path:
    return home / ".config" / "systemd" / "user"


def write_units(target_dir: Path, units: dict[str, str]) -> list[Path]:
    """Write ``{filename: content}`` units; return their paths."""
    target_dir = Path(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for name, content in units.items():
        p = target_dir / name
        p.write_text(content, encoding="utf-8")
        paths.append(p)
    return paths


def critical_enable_commands() -> list[list[str]]:
    """The enable commands whose failure means the install genuinely failed.

    Split from linger ([Task 7], live evidence 2026-07-31): on WSL2,
    `loginctl enable-linger` reliably exits 1 (a benign dbus quirk) even
    though the services run fine — the user manager starts with the
    session regardless. Only these four (data-writing, real service
    activation) are load-bearing for "is the watchdog/dashboard/keep-awake
    running".
    """
    return [
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", "--now", TIMER_NAME],
        ["systemctl", "--user", "enable", "--now", WEB_SERVICE_NAME],
        ["systemctl", "--user", "enable", "--now", AWAKE_SERVICE_NAME],
    ]


def linger_command() -> list[str]:
    """The linger-enable command, run and judged separately from the above.

    linger lets the user manager run the timer and the dashboard without an
    active login — essential on a headless box reached only by SSH. Its
    failure is downgraded to a warning by the caller (see
    critical_enable_commands' docstring) rather than failing the install.
    """
    return ["loginctl", "enable-linger"]


def enable_commands() -> list[list[str]]:
    """The full activation sequence (data, not run) — print-mode output.

    Unchanged by the critical/linger split: still critical_enable_commands()
    plus linger, in the same order, for `crr systemd` (no --install) to
    display verbatim.
    """
    return critical_enable_commands() + [linger_command()]


def disable_commands() -> list[list[str]]:
    """The commands that deactivate the watchdog + dashboard + keep-awake
    (data, not run).

    Mirror of enable_commands; linger is left alone (other services may
    rely on it — enabling it was additive, so removal is the user's call).
    """
    return [
        ["systemctl", "--user", "disable", "--now", TIMER_NAME],
        ["systemctl", "--user", "disable", "--now", WEB_SERVICE_NAME],
        ["systemctl", "--user", "disable", "--now", AWAKE_SERVICE_NAME],
        ["systemctl", "--user", "daemon-reload"],
    ]

# --- user-manager fallback (2026-09-08: WSL logind/linger race) -----------
#
# logind is supposed to start user@<uid> at boot for lingering users and
# silently did not at the 2026-09-05 boot — three days with crr-web and the
# revive watchdog down. The fallback is a SYSTEM-level oneshot (root's
# systemd, not --user) that starts the user manager with the same ordering
# user@.service itself carries; starting an already-active unit is a no-op,
# so it never conflicts with a boot where logind behaves.
#
# Root is reached through Windows-side WSL interop (`wsl.exe -u root`),
# which WSL grants without a password — the same door `crr
# reachable-at-boot --install`'s elevated PowerShell uses on the Windows
# side. Builders are pure so tests pin the exact argv; only the cli runs
# them, inside --install's existing consent prompt.

_WSL_EXE = "/mnt/c/Windows/System32/wsl.exe"


def user_manager_fallback_unit(uid: int) -> str:
    """The crr-user-manager.service unit text for ``uid``."""
    return (
        "[Unit]\n"
        f"Description=Start user manager for UID {uid} at boot "
        "(crr linger fallback — WSL logind race, 2026-09-08)\n"
        "After=systemd-user-sessions.service systemd-logind.service\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"ExecStart=/usr/bin/systemctl start user@{uid}.service\n"
        "RemainAfterExit=yes\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


def user_manager_fallback_state(timeout_seconds: float) -> str:
    """Tri-state install probe: "installed" | "missing" | "unknown".

    Querying needs no root (`systemctl is-enabled` on the SYSTEM manager).
    Only a confident "enabled" counts as installed: a present-but-disabled
    unit will not fire at boot, which is the failure this exists to stop.
    Every probe failure degrades to "unknown" (F16), never a guess.
    """
    if shutil.which("systemctl") is None:
        return "unknown"
    try:
        r = subprocess.run(
            ["systemctl", "is-enabled", USER_MANAGER_FALLBACK_UNIT],
            capture_output=True, text=True, timeout=timeout_seconds,
        )
    except (subprocess.SubprocessError, OSError):
        return "unknown"
    answer = (r.stdout or "").strip()
    if answer == "enabled":
        return "installed"
    if answer in ("not-found", "disabled", "masked", "static", ""):
        return "missing"
    return "unknown"


def user_manager_fallback_install_argv(uid: int) -> list[str]:
    """Word-form argv installing + enabling the fallback unit as root."""
    unit_path = f"/etc/systemd/system/{USER_MANAGER_FALLBACK_UNIT}"
    script = (
        f"printf '%s' {_shq(user_manager_fallback_unit(uid))} > {unit_path} "
        f"&& systemctl daemon-reload "
        f"&& systemctl enable --now {USER_MANAGER_FALLBACK_UNIT}"
    )
    return [_WSL_EXE, "-u", "root", "--", "bash", "-c", script]


def user_manager_fallback_uninstall_argv() -> list[str]:
    """Word-form argv disabling + removing the fallback unit as root."""
    unit_path = f"/etc/systemd/system/{USER_MANAGER_FALLBACK_UNIT}"
    script = (
        f"systemctl disable {USER_MANAGER_FALLBACK_UNIT}; "
        f"rm -f {unit_path} && systemctl daemon-reload"
    )
    return [_WSL_EXE, "-u", "root", "--", "bash", "-c", script]


def _shq(text: str) -> str:
    """Single-quote ``text`` for the bash -c script (no shlex import churn)."""
    return "'" + text.replace("'", "'\\''") + "'"


# --- WSL self-repair (#196: systemd's namespace lost its DrvFs C:) ---------
#
# On 2026-12-01 the mount namespace PID 1, the user manager and crr-web share
# lost its C: mount (stat answered EIO) while terminal shells' /mnt/c was
# fine, so crr-web could find no Windows launcher. Separately, systemd can
# shadow the WSLInterop binfmt handler. A root timer heals both whether or
# not anyone is looking, and gives the tailnet-reachable dashboard no root
# reach. The repair program is wsl_repair_program.py, installed verbatim;
# these build its two units and the root install/uninstall around it, the
# same wsl.exe -u root door as the user-manager fallback above.

WSL_REPAIR_SERVICE = "crr-wsl-repair.service"
WSL_REPAIR_TIMER = "crr-wsl-repair.timer"
WSL_REPAIR_PROGRAM = "/usr/local/libexec/crr-wsl-repair"
_SYSTEM_UNIT_DIR = "/etc/systemd/system"
_STAGED_SUFFIX = ".crr-new"


def wsl_repair_program_source() -> bytes:
    """The exact bytes ``--install`` writes to ``WSL_REPAIR_PROGRAM``."""
    return Path(wsl_repair_program.__file__).read_bytes()


def wsl_repair_service_unit(
    run_timeout_seconds: int = DEFAULTS["wsl_repair_run_timeout_seconds"],
) -> str:
    """crr-wsl-repair.service: one root run of the repair program."""
    return (
        _stamp()
        + "# Runs as root in PID 1's mount namespace, which crr-web shares. Give it\n"
        "# no namespace of its own (PrivateMounts=, ProtectSystem= and the like),\n"
        "# or every repair lands in a private copy nobody else sees.\n"
        "[Unit]\n"
        "Description=crr: re-register WSL interop and remount dead DrvFs drives (#196)\n"
        "ConditionVirtualization=wsl\n"
        "# Register into the binfmt_misc instance systemd left in place, not one\n"
        "# it is about to mount over.\n"
        "After=proc-sys-fs-binfmt_misc.mount\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        "# Not yes: a unit stuck in active (exited) is never run again when the\n"
        "# timer or a binfmt_misc remount wants it a second time.\n"
        "RemainAfterExit=no\n"
        f"TimeoutStartSec={run_timeout_seconds}s\n"
        f"ExecStart=/usr/bin/python3 -I {WSL_REPAIR_PROGRAM}\n"
        "\n"
        "[Install]\n"
        "# multi-user.target covers boot. Wanting the mount unit re-runs the repair\n"
        "# whenever systemd remounts binfmt_misc, which is what drops WSLInterop.\n"
        "WantedBy=multi-user.target proc-sys-fs-binfmt_misc.mount\n"
    )


def wsl_repair_timer_unit(
    interval_seconds: int = DEFAULTS["wsl_repair_interval_seconds"],
) -> str:
    """crr-wsl-repair.timer: the periodic backstop (#196)."""
    return (
        _stamp()
        + "[Unit]\n"
        f"Description=crr: run crr-wsl-repair every {interval_seconds}s (#196)\n"
        "ConditionVirtualization=wsl\n"
        "\n"
        "[Timer]\n"
        "# An OnBootSec already past when the timer starts fires at once, so\n"
        "# --install usually runs the first repair straight away.\n"
        f"OnBootSec={interval_seconds}s\n"
        "# Not OnUnitActiveSec: the oneshot never stays active, so that would\n"
        "# schedule one run and then none (learned on a hand-made interop timer).\n"
        f"OnUnitInactiveSec={interval_seconds}s\n"
        "# The interval is the judgment call; the timer keeps to it.\n"
        "AccuracySec=1s\n"
        f"Unit={WSL_REPAIR_SERVICE}\n"
        "\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )


def wsl_repair_files(
    interval_seconds: int, run_timeout_seconds: int,
) -> list[tuple[str, bytes, str]]:
    """(path, exact content, mode) for each file ``--install`` writes."""
    return [
        (WSL_REPAIR_PROGRAM, wsl_repair_program_source(), "0755"),
        (f"{_SYSTEM_UNIT_DIR}/{WSL_REPAIR_SERVICE}",
         wsl_repair_service_unit(run_timeout_seconds).encode("utf-8"), "0644"),
        (f"{_SYSTEM_UNIT_DIR}/{WSL_REPAIR_TIMER}",
         wsl_repair_timer_unit(interval_seconds).encode("utf-8"), "0644"),
    ]


def _install_file_steps(path: str, content: bytes, mode: str) -> list[str]:
    """Write ``content`` to ``path`` as root:root ``mode``, verified first.

    The content travels as base64, which no quoting layer can alter: wsl.exe
    hands the command line to root's shell inside interop's double quotes,
    where ``$``, backquotes and backslashes in the program's source would be
    expanded before bash -c saw them. The sha256 check proves the bytes on
    disk are crr's before the file is renamed into place.
    """
    staged = path + _STAGED_SUFFIX
    payload = base64.b64encode(content).decode("ascii")
    digest = hashlib.sha256(content).hexdigest()
    return [
        f"printf '%s' {_shq(payload)} | base64 -d > {_shq(staged)}",
        f"echo {_shq(f'{digest}  {staged}')} | sha256sum -c --status",
        f"chown root:root {_shq(staged)}",
        f"chmod {mode} {_shq(staged)}",
        f"mv -f {_shq(staged)} {_shq(path)}",
    ]


def wsl_repair_install_script(
    interval_seconds: int, run_timeout_seconds: int, *, root: str = "",
) -> str:
    """The bash script ``wsl_repair_install_argv`` runs as root.

    ``root`` prefixes every path; tests run the script against a scratch
    root. Each step runs only if the one before succeeded.
    """
    steps = ["umask 022", f"mkdir -p {_shq(root + os.path.dirname(WSL_REPAIR_PROGRAM))}"]
    for path, content, mode in wsl_repair_files(interval_seconds, run_timeout_seconds):
        steps += _install_file_steps(root + path, content, mode)
    steps += [
        "systemctl daemon-reload",
        # The service is enabled for its own WantedBy: boot, and the
        # binfmt_misc mount. --now on the timer runs the first repair at once.
        f"systemctl enable {WSL_REPAIR_SERVICE}",
        f"systemctl enable --now {WSL_REPAIR_TIMER}",
    ]
    return " && ".join(steps)


def wsl_repair_install_argv(interval_seconds: int, run_timeout_seconds: int) -> list[str]:
    """Word-form argv installing + enabling crr-wsl-repair as root."""
    script = wsl_repair_install_script(interval_seconds, run_timeout_seconds)
    return [_WSL_EXE, "-u", "root", "--", "bash", "-c", script]


def wsl_repair_uninstall_script(*, root: str = "") -> str:
    """The bash script ``wsl_repair_uninstall_argv`` runs as root."""
    paths = [root + path for path, _content, _mode in wsl_repair_files(
        DEFAULTS["wsl_repair_interval_seconds"], DEFAULTS["wsl_repair_run_timeout_seconds"])]
    doomed = " ".join(_shq(p) for path in paths for p in (path, path + _STAGED_SUFFIX))
    return (
        f"systemctl disable --now {WSL_REPAIR_TIMER}; "
        f"systemctl disable {WSL_REPAIR_SERVICE}; "
        f"rm -f {doomed} && systemctl daemon-reload"
    )


def wsl_repair_uninstall_argv() -> list[str]:
    """Word-form argv disabling + removing crr-wsl-repair as root."""
    return [_WSL_EXE, "-u", "root", "--", "bash", "-c", wsl_repair_uninstall_script()]


def wsl_repair_state(timeout_seconds: float) -> str:
    """Tri-state install probe: "installed" | "missing" | "unknown".

    Installed means the timer AND the service are enabled: the service's own
    enablement is the binfmt_misc hook. Needs no root. Every probe failure
    degrades to "unknown", never a guess (F16).
    """
    if shutil.which("systemctl") is None:
        return "unknown"
    try:
        r = subprocess.run(
            ["systemctl", "is-enabled", WSL_REPAIR_TIMER, WSL_REPAIR_SERVICE],
            capture_output=True, text=True, timeout=timeout_seconds,
        )
    except (subprocess.SubprocessError, OSError):
        return "unknown"
    answers = (r.stdout or "").split()
    if len(answers) != 2:
        return "unknown"
    if answers == ["enabled", "enabled"]:
        return "installed"
    known = ("enabled", "not-found", "disabled", "masked", "static")
    return "missing" if all(a in known for a in answers) else "unknown"


def wsl_repair_program_state(path: str = WSL_REPAIR_PROGRAM) -> str:
    """Is the installed program this build's? "current" | "differs" |
    "missing" | "unreadable". A crr upgrade leaves the old copy running
    until ``crr wsl-repair --install`` is run again."""
    try:
        installed = Path(path).read_bytes()
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "unreadable"
    return "current" if installed == wsl_repair_program_source() else "differs"


def unit_states(timeout: float) -> list[UnitState] | None:
    """Installed/enabled/active for each of ``CRR_UNITS``, in that order.

    None when the user manager can't answer: no systemctl, no user bus (WSL
    without systemd, a bare SSH session), a timeout, or output that doesn't
    cover every unit. A unit that isn't installed still gets a row.
    """
    if shutil.which("systemctl") is None:
        return None
    try:
        r = subprocess.run(
            ["systemctl", "--user", "show", *(unit for _, unit in CRR_UNITS),
             "-p", "Id,LoadState,UnitFileState,ActiveState"],
            capture_output=True, text=True, timeout=timeout,
        )
    except (subprocess.SubprocessError, OSError):
        return None
    if r.returncode != 0:
        return None
    props: dict[str, dict[str, str]] = {}
    block: dict[str, str] = {}
    for line in [*(r.stdout or "").splitlines(), ""]:
        if line.strip():
            key, _, value = line.partition("=")
            block[key] = value
        elif block:
            if "Id" in block:
                props[block["Id"]] = block
            block = {}
    states = []
    for name, unit in CRR_UNITS:
        found = props.get(unit)
        if found is None:
            return None
        states.append(UnitState(
            name, unit,
            installed=found.get("LoadState") not in (None, "", "not-found"),
            enabled=found.get("UnitFileState") in ("enabled", "enabled-runtime"),
            active=found.get("ActiveState") == "active",
        ))
    return states


def start_argv() -> list[str]:
    """``crr service start``: bring crr's three units up now (enable is untouched)."""
    return ["systemctl", "--user", "start", *(unit for _, unit in CRR_UNITS)]


def stop_argv() -> list[str]:
    """``crr service stop``: a runtime stop only. The units stay enabled, so a
    WSL restart, a reboot or ``crr service start`` brings crr back. Running
    sessions keep running."""
    return ["systemctl", "--user", "stop", *(unit for _, unit in CRR_UNITS)]


# `crr logs --service`: the units that have a journal worth reading. The timer
# has none of its own; its service (`crr-revive.service`) is the one that logs.
LOG_UNITS = {"revive": SERVICE_NAME, "web": WEB_SERVICE_NAME, "awake": AWAKE_SERVICE_NAME}


# `crr service restart --service`: the two long-running services, by the same
# names `crr logs` uses. The watchdog is a timer firing a oneshot, so there is
# nothing of it to restart.
RESTART_UNITS = {name: LOG_UNITS[name] for name in ("web", "awake")}


def restart_argv(unit: str) -> list[str]:
    """``crr service restart``: restart one user unit now."""
    return ["systemctl", "--user", "restart", unit]


def journal_argv(unit: str, lines: int, follow: bool) -> list[str]:
    """``crr logs``: the last ``lines`` journal lines of a user unit, plus
    ``-f`` to keep following it."""
    argv = ["journalctl", "--user", "-u", unit, "-n", str(lines),
            "--no-pager", "-o", "short-iso"]
    if follow:
        argv.append("-f")
    return argv
