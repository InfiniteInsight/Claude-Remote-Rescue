"""launchd user-agent adapter (macOS) — generates the revive + web + awake
agents.

The macOS analogue of ``systemd.py``. A user agent in
``~/Library/LaunchAgents`` fires ``crr revive`` on an interval, keeps
``crr web`` alive, and keeps ``crr awake`` alive, so revival, the
dashboard, and the keep-awake hold are all autonomous. This adapter only
*builds and writes* the plist files and reports the load commands as data;
running ``launchctl`` (a real change to the live user domain) is the
composition root's job on explicit request, never a side effect of
generation or tests.

Plists are serialized with ``plistlib`` (stdlib — no runtime dep, correct
Apple XML + DOCTYPE + escaping) rather than hand-written strings.

Each plist carries crr's version stamp as an XML comment, the first line
inside the root ``<dict>`` (audit F10, #46). ``plistlib`` writes no
comments, so ``_stamped`` adds it to the serialized text. A comment and not
a key on purpose: the property-list parser drops comments, so launchd is
handed exactly the dictionary it was handed before, and there is no key for
it to reject. What that rests on: macOS CI runs ``plutil`` over the stamped
plists (well-formed, and the same dictionary back); loading one into a real
launchd is still a manual check (``docs/TESTING-macos.md``).

PATH is baked because launchd hands agents a minimal default PATH
(``/usr/bin:/bin:/usr/sbin:/sbin``) that excludes both Homebrew prefixes —
exactly where ``claude`` and ``tmux`` live on a Mac. A missing binary on
that PATH makes every revived session die instantly on exec
([lesson: interop PATH]).

State dir is deliberately NOT baked: ``state_dir.resolve("Darwin", …)`` is
env-independent (always ``~/Library/Application Support/crr``), so the agent
resolves the same dir the shims write to using only HOME, which the agent's
context already carries. Baking anything would be dead code.

Invoked only from crr.cli; no core port (core never spawns services).
"""

from __future__ import annotations

import os
import plistlib
import shutil
from pathlib import Path
from typing import Any
from xml.parsers.expat import ExpatError

from crr.core import artifact_stamp

REVIVE_LABEL = "com.claude-remote-rescue.revive"
WEB_LABEL = "com.claude-remote-rescue.web"
AWAKE_LABEL = "com.claude-remote-rescue.awake"
REVIVE_PLIST = REVIVE_LABEL + ".plist"
WEB_PLIST = WEB_LABEL + ".plist"
AWAKE_PLIST = AWAKE_LABEL + ".plist"

# Binaries `crr revive` shells out to (directly or via the revived command).
SERVICE_BINARIES = ("tmux", "ps", "claude")

# launchd's minimal default PATH plus BOTH Homebrew prefixes, so a revival
# resolves claude/tmux on Apple Silicon (/opt/homebrew) or Intel
# (/usr/local) regardless of the interactive shell's PATH at generate time.
_MAC_PATH_DIRS = (
    "/opt/homebrew/bin", "/opt/homebrew/sbin",   # Apple Silicon Homebrew
    "/usr/local/bin", "/usr/local/sbin",          # Intel Homebrew
    "/usr/bin", "/bin", "/usr/sbin", "/sbin",     # launchd default
)


def resolve_service_path(crr_bin: str) -> tuple[str, list[str]]:
    """Return (PATH string, list of unresolved SERVICE_BINARIES names).

    Dirs are ordered: crr's own dir, then the dirs of each resolved service
    binary in the order the current PATH has them (``_in_shell_order``),
    then existing macOS dirs — deduped. Parallel to (not shared with)
    systemd's resolver: the baseline dirs differ.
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
    for name in SERVICE_BINARIES:
        found = shutil.which(name)
        if found:
            found_dirs.append(os.path.dirname(os.path.abspath(found)))
            resolved[name] = os.path.abspath(found)
        else:
            missing.append(name)
    for d in _in_shell_order(found_dirs, os.environ.get("PATH", "")):
        add(d)
    for d in _MAC_PATH_DIRS:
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


_ROOT_DICT_OPEN = "<dict>\n"


def _stamped(plist: dict[str, Any]) -> str:
    """``plist`` as XML text, with the version stamp as a comment.

    ``--`` may not appear inside an XML comment, so any in the stamp is
    thinned to ``-``: a stamp must never make the plist unloadable. If
    ``plistlib`` ever stops opening the root dict on its own line, the plist
    goes out unstamped (and the stamp tests fail) rather than malformed.
    """
    text = plistlib.dumps(plist).decode("utf-8")
    words = artifact_stamp.current().text()
    while "--" in words:
        words = words.replace("--", "-")
    head, opened, rest = text.partition(_ROOT_DICT_OPEN)
    if not opened:
        return text
    return f"{head}{opened}\t<!-- {words} -->\n{rest}"


def revive_agent_plist(crr_bin: str, path: str, interval_seconds: int) -> str:
    # NOTE: systemd needed KillMode=process here (its cgroup cleanup reaps the
    # detached tmux the revive spawns). launchd is process-group based, not
    # cgroup based, and `tmux new-session -d` setsid-daemonizes into its own
    # session — so it should survive the agent exiting without an equivalent
    # directive. This must be confirmed on the macOS hardware acceptance test;
    # if a revived session dies when the agent finishes, add
    # AbandonProcessGroup here (the launchd analogue of KillMode=process).
    return _stamped({
        "Label": REVIVE_LABEL,
        "ProgramArguments": [crr_bin, "revive"],
        "StartInterval": interval_seconds,
        "RunAtLoad": True,
        "EnvironmentVariables": {"PATH": path},
    })


def web_agent_plist(crr_bin: str, path: str, port: int) -> str:
    """The dashboard agent (loopback; tailnet-served).

    KeepAlive + RunAtLoad keep the dashboard up while logged in and bring it
    back at login. This is NOT headless-across-reboot like Linux linger:
    user agents run only in the Aqua login session, and DESIGN.md
    deliberately chose user agents over a LaunchDaemon.
    """
    return _stamped({
        "Label": WEB_LABEL,
        "ProgramArguments": [crr_bin, "web", "--port", str(port)],
        "KeepAlive": True,
        "RunAtLoad": True,
        "EnvironmentVariables": {"PATH": path},
    })


def awake_agent_plist(crr_bin: str, path: str) -> str:
    """The loop that holds the machine awake while a session is live.

    Its own agent rather than a job inside the web agent: the hold is a
    child of whatever process owns it, and tying that to the dashboard
    would couple "am I serving a page" to "may this machine sleep".

    KeepAlive + RunAtLoad keep the loop running while logged in and bring
    it back at login — same rationale as ``web_agent_plist``. No
    StartInterval: `crr awake` is a long-running loop, not a periodic job,
    and a StartInterval would spawn a second loop alongside the first, with
    two holders fighting over the same machine.
    """
    return _stamped({
        "Label": AWAKE_LABEL,
        "ProgramArguments": [crr_bin, "awake"],
        "KeepAlive": True,
        "RunAtLoad": True,
        "EnvironmentVariables": {"PATH": path},
    })


def agent_dir(home: Path) -> Path:
    return home / "Library" / "LaunchAgents"


def installed_revive_path(home: Path) -> str | None:
    """The PATH the INSTALLED revive agent runs ``crr revive`` with; None
    when no agent is installed or its plist carries no readable PATH (#189).

    The launchd twin of ``systemd.installed_revive_path``: the PATH
    ``crr launchd --install`` resolved, read back rather than recomputed
    from the caller's PATH.
    """
    try:
        data = plistlib.loads((agent_dir(home) / REVIVE_PLIST).read_bytes())
    except (OSError, ValueError, ExpatError):  # InvalidFileException is a ValueError
        return None
    env = data.get("EnvironmentVariables") if isinstance(data, dict) else None
    path = env.get("PATH") if isinstance(env, dict) else None
    return path if isinstance(path, str) and path else None


def installed_stamps(home: Path) -> list[tuple[str, artifact_stamp.Stamp | None]]:
    """``(plist name, stamp)`` for each of crr's agents that is installed
    (#46). The stamp is None for a plist that carries none (written before
    #46, or rewritten by a tool that drops comments) or that cannot be read
    as text: installed, but it cannot say which crr generated it.
    """
    found = []
    for name in (REVIVE_PLIST, WEB_PLIST, AWAKE_PLIST):
        path = agent_dir(home) / name
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, ValueError):
            text = None
        found.append((name, artifact_stamp.parse(text)))
    return found


def write_agents(target_dir: Path, agents: dict[str, str]) -> list[Path]:
    """Write ``{filename: content}`` plists; return their paths."""
    target_dir = Path(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for name, content in agents.items():
        p = target_dir / name
        p.write_text(content, encoding="utf-8")
        paths.append(p)
    return paths


def enable_commands(target_dir: Path) -> list[list[str]]:
    """The commands that load all agents (data, not run).

    ``launchctl load -w`` marks the agents enabled and starts them; they
    then reload automatically at each login.
    """
    target_dir = Path(target_dir)
    return [
        ["launchctl", "load", "-w", str(target_dir / REVIVE_PLIST)],
        ["launchctl", "load", "-w", str(target_dir / WEB_PLIST)],
        ["launchctl", "load", "-w", str(target_dir / AWAKE_PLIST)],
    ]


def disable_commands(target_dir: Path) -> list[list[str]]:
    """The commands that unload all agents (data, not run).

    Callers must unload BEFORE removing the plist files — launchctl needs
    the plist present on disk to unload it.
    """
    target_dir = Path(target_dir)
    return [
        ["launchctl", "unload", "-w", str(target_dir / REVIVE_PLIST)],
        ["launchctl", "unload", "-w", str(target_dir / WEB_PLIST)],
        ["launchctl", "unload", "-w", str(target_dir / AWAKE_PLIST)],
    ]
