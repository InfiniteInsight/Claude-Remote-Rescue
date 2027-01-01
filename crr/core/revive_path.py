"""The PATH a revived Claude session runs with (#189, #205).

A tmux session runs with the PATH of the process that creates it, so crr
chooses that PATH for every session it starts (``cli._real_tmux``).

#189 made it the PATH ``crr systemd --install`` / ``crr launchd --install``
baked into the watchdog unit: crr's dir, the dirs of tmux/ps/claude in the
order the installing shell found them, then the system dirs. That keeps the
Linux ``claude`` the unit resolved ahead of WSL's appended Windows dirs,
whose npm ``claude`` shim exits at once (on 2026-11-12 it killed every
revived session). It also left out every other dir of the owner's login
PATH, so a revived session could not find ``gh``, ``bun``, ``deno``...

#205 adds those dirs back from the PATH of the shell that last launched
claude through the shim (recorded by ``crr claude-launch`` /
``crr claude-resume``, which run in the fully started interactive shell;
login-time startup is too early, ~/.local/bin is not on PATH yet). The rule
that keeps #189's guarantee is ``compose_revive_path``: the unit's PATH
first and unchanged, captured dirs only after it. A PATH lookup takes the
first match, so no appended dir can shadow a binary the unit's dirs hold,
the resolved ``claude`` included.

#191 covers the third watchdog. On WSL without systemd it is a Windows
Scheduled Task running ``wsl.exe -e crr revive``: no unit file, and a
fresh ``wsl.exe`` PATH in which ``claude`` can be that same Windows shim.
``crr schtasks --install`` resolves the PATH as ``crr systemd --install``
does and records it in ``revive_task_path.json``; revivals read it back
when no unit carries one. It is a file and not part of the task's command
line because schtasks caps ``/TR`` at 261 characters and a PATH is longer,
and because a dir with a space in it would have to survive schtasks'
quoting and then ``wsl.exe``'s.

Pure: the stores are read and written by ``crr.adapters.interactive_path``
and ``crr.adapters.scheduled_task``. Revive PATHs are POSIX (they are used
inside Linux and macOS only), so the separator is ``:`` on every platform
this runs on, tests included.
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping, Sequence

from crr.core import contracts

FILENAME = "interactive_path.json"
TASK_FILENAME = "revive_task_path.json"

PATH_SEP = ":"


def usable_dir(entry: Any) -> bool:
    """Can ``entry`` go on a revive PATH?

    Only an absolute directory. An empty entry means the current directory
    to a PATH lookup, and a relative one resolves against it; a pane starts
    in the session's cwd, so either would make a ``claude`` (or anything
    else) sitting in a project directory runnable. An entry holding the
    separator would split into several when joined, and a NUL byte would
    make the exec of tmux fail outright, so both are refused too.
    """
    return (
        isinstance(entry, str)
        and entry.startswith("/")
        and PATH_SEP not in entry
        and "\x00" not in entry
    )


def clean_dirs(entries: Iterable[Any]) -> list[str]:
    """The usable entries of ``entries``, first occurrence kept, in order."""
    out: list[str] = []
    for entry in entries:
        if usable_dir(entry) and entry not in out:
            out.append(entry)
    return out


def dirs_from_path_env(path_env: str | None) -> list[str]:
    """The dirs worth keeping from a ``PATH`` value (``[]`` for none).

    Entries are kept as written, not normalized: rewriting ``/a/../b`` to
    ``/b`` can name a different directory when ``a`` is a symlink.
    """
    if not path_env:
        return []
    return clean_dirs(path_env.split(PATH_SEP))


def compose_revive_path(unit_path: str, captured: Sequence[str] | None) -> str:
    """The PATH a revival runs with: ``unit_path``, then each captured dir
    it lacks, in captured order.

    ``unit_path`` comes first and exactly as installed: it is the PATH the
    resolver chose so the unit runs the same ``claude`` as the installing
    shell (#165, #189), and that guarantee is about this string. Captured
    entries pass ``usable_dir`` here as well, since this is the last step
    before the PATH reaches a pane. With no capture, or an empty
    ``unit_path`` (no resolved ``claude`` to keep first, so a capture must
    not become the whole PATH), ``unit_path`` is returned unchanged.
    """
    if not unit_path or not captured:
        return unit_path
    present = set(unit_path.split(PATH_SEP))
    extra = [d for d in clean_dirs(captured) if d not in present]
    if not extra:
        return unit_path
    return PATH_SEP.join([unit_path, *extra])


def store_document(dirs: Sequence[str], captured_at: str) -> dict[str, Any]:
    """The ``interactive_path.json`` document for one capture."""
    return {
        "v": contracts.INTERACTIVE_PATH_STORE_VERSION,
        "path": list(dirs),
        "captured_at": captured_at,
    }


def dirs_from_store(raw: Any) -> list[str] | None:
    """The captured dirs in a stored document, or None when it is not one
    this build wrote.

    Refused whole rather than half-read (#36): a version from the future, a
    missing or mistyped field, or any entry ``usable_dir`` rejects. A crr
    writes only clean entries, so a bad one means the file is not what it
    claims, and a revival then runs on the unit's PATH alone, as before
    #205.
    """
    if not isinstance(raw, Mapping):
        return None
    if not contracts.store_version_ok(raw, contracts.INTERACTIVE_PATH_STORE_VERSION):
        return None
    path = raw.get("path")
    if not isinstance(path, list) or not all(usable_dir(d) for d in path):
        return None
    if not isinstance(raw.get("captured_at"), str):
        return None
    return clean_dirs(path)


# `crr doctor`'s label for the check below (#169).
CLAUDE_CHECK_LABEL = "revival claude"


def claude_check(
    *, path_known: bool, revival: str | None, shell: str | None, same: bool,
    unit: str, install: str, then: str,
) -> tuple[bool | None, str]:
    """Does a revival run the ``claude`` the owner's shell runs? (#169)

    Returns ``(ok, detail)`` for doctor's renderer. ``ok`` is tri-state:
    True for the same binary, False for a difference or no ``claude`` at
    all, None when there is nothing to compare.

    ``path_known``: the installed unit gave a PATH to resolve on. ``revival``
    and ``shell``: the ``claude`` each PATH finds, as text to show (the
    caller appends the real path when the name is a symlink), or None for
    none. ``same``: the two are one file, decided by the caller on resolved
    paths, so two names for one binary are not a difference. ``unit``,
    ``install`` and ``then`` name the unit that was read, the command that
    rewrites it, and the command to run after that (``""`` for none).

    A revival that finds no ``claude`` is a failure whatever the shell
    finds: its session exits at once. A shell that finds none is different.
    The unit may be right, and the install command is left out on purpose,
    because run from that shell it would bake in a PATH with no ``claude``.
    """
    fix = f"run `{install}`" + (f", then `{then}`" if then else "")
    if not path_known:
        return None, (
            f"no PATH to read from {unit} (not installed, or it sets none), "
            "so a revival runs whatever claude its caller's PATH finds")
    if revival is None:
        where = (f"this shell runs {shell} — {fix}" if shell is not None else
                 f"this shell finds none either — install Claude Code, then {fix}")
        return False, (
            f"no claude on the PATH {unit} gives revivals, so a revived "
            f"session exits at once; {where}")
    if shell is None:
        return None, (
            f"revivals run {revival}; this shell's PATH has no claude to "
            "compare it with (run crr doctor from the shell you start claude in)")
    if same:
        return True, (f"revivals run {revival}, the same claude as this shell"
                      + ("" if shell == revival else f" ({shell})"))
    return False, (
        f"revivals run {revival}, but this shell runs {shell} — if this "
        f"shell's is the one you want, {fix}")


def task_store_document(dirs: Sequence[str], installed_at: str) -> dict[str, Any]:
    """The ``revive_task_path.json`` document for one install (#191)."""
    return {
        "v": contracts.REVIVE_TASK_PATH_STORE_VERSION,
        "path": list(dirs),
        "installed_at": installed_at,
    }


def path_from_task_store(raw: Any) -> str | None:
    """The PATH a stored task document holds, or None when it is not one
    this build wrote.

    Refused whole on the same grounds as ``dirs_from_store``, and for an
    empty list too: this PATH is used alone, ahead of any captured dirs, and
    an empty one would find no ``claude`` at all. None means "nothing baked",
    and the revival runs on its caller's PATH as before #191.
    """
    if not isinstance(raw, Mapping):
        return None
    if not contracts.store_version_ok(raw, contracts.REVIVE_TASK_PATH_STORE_VERSION):
        return None
    path = raw.get("path")
    if not isinstance(path, list) or not path or not all(usable_dir(d) for d in path):
        return None
    if not isinstance(raw.get("installed_at"), str):
        return None
    return PATH_SEP.join(clean_dirs(path))
