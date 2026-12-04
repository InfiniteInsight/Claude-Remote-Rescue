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

Pure: the store is read and written by ``crr.adapters.interactive_path``.
Revive PATHs are POSIX (only the Linux and macOS units have one), so the
separator is ``:`` on every platform this runs on, tests included.
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping, Sequence

from crr.core import contracts

FILENAME = "interactive_path.json"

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
