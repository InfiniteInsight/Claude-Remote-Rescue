"""Pinned folders — the New session picker's own bookmarks.

The picker already offers "recent folders", but those follow where
conversations ran. A pin is the user's own choice: a folder they start in
often, kept at hand on every device because it is stored on the host.

``<state_dir>/pinned_folders.json`` is ``{"v": 1, "dirs": [...]}``: absolute
paths in the order they were pinned. A crr-owned JSON store built like
``exclusions.json``: written atomically (tmp file, fsync, rename), stamped
with ``contracts.PINS_STORE_VERSION``, and read whole or not at all.

A file that EXISTS but cannot be understood (not JSON, the wrong shape, a
version from a later crr, an entry that is not a clean absolute path) is
"degraded": it reads as no pins, the listing says so, and neither ``pin``
nor ``unpin`` will write over it, because replacing a file crr could not
read would destroy pins it never saw.

The store only remembers paths. Whether a pinned folder is still a
directory is asked of the ``DirectoryBrowser`` port when the pins are
listed, and a folder that has gone is still listed (flagged), so the user
can see it and unpin it.

Pure core file I/O, consistent with exclusions.py (core owns the state-dir
filesystem).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, NamedTuple

from crr.core import contracts
from crr.core.journal import read_json_file, write_json_atomic
from crr.core.new_session import PathError, normalize_dir
from crr.core.ports import DirectoryBrowser

FILENAME = "pinned_folders.json"


class PinError(ValueError):
    """A stored pin list this build will not use."""


def _stored(dirs: Any) -> list[str]:
    """The list as it must look ON DISK, or ``PinError``: strings, each
    already in the clean absolute form ``pin`` writes, none twice. Anything
    else means the file was not written by this code, and is not guessed at."""
    if not isinstance(dirs, list):
        raise PinError("pins must be a list of paths")
    out: list[str] = []
    for entry in dirs:
        try:
            clean = normalize_dir(entry)
        except PathError:
            raise PinError("a pin is not an absolute path") from None
        if clean != entry or entry in out:
            raise PinError("a pin is not in stored form")
        out.append(entry)
    return out


class PinStore:
    """Read/write the pinned-folders file."""

    def __init__(self, state_dir: Path) -> None:
        self._path = Path(state_dir) / FILENAME

    def _read_checked(self) -> tuple[list[str], bool]:
        """``(dirs, degraded)``. ``degraded`` is True only when the file
        EXISTS but could not be understood, never for a missing file. Same
        contract as ``ExclusionStore._read_checked``."""
        if not self._path.exists():
            return [], False
        try:
            data = read_json_file(self._path)
        except (OSError, ValueError):
            return [], True
        if not isinstance(data, dict):
            return [], True
        if not contracts.store_version_ok(data, contracts.PINS_STORE_VERSION):
            return [], True
        try:
            return _stored(data.get("dirs")), False
        except PinError:
            return [], True

    def read(self) -> list[str]:
        """The pinned folders in order, or ``[]`` (missing or degraded)."""
        return self._read_checked()[0]

    def is_degraded(self) -> bool:
        return self._read_checked()[1]

    def write(self, dirs: list[str]) -> None:
        """Store ``dirs`` atomically. Callers go through ``pin``/``unpin``,
        which check ``is_degraded`` first."""
        write_json_atomic(self._path, {"v": contracts.PINS_STORE_VERSION,
                                       "dirs": _stored(list(dirs))})


class PinResult(NamedTuple):
    ok: bool
    message: str


_UNREADABLE = (f"pinned folders: {FILENAME} in crr's state directory cannot be read, "
               "so it was left as it is. Repair or delete it on the host")


def pin(store: PinStore, browser: DirectoryBrowser, path: Any, *, cap: int) -> PinResult:
    """Pin ``path`` (added last). A folder that is already pinned is a
    success and keeps its place. Refused: not an absolute path, not a
    directory (or not confirmably one: a pin is for starting sessions in),
    ``cap`` folders pinned already, or a store that cannot be read.

    The caller serializes pin/unpin (they read, then write).
    """
    try:
        folder = normalize_dir(path)
    except PathError as exc:
        return PinResult(False, f"pin: {exc}")
    dirs, degraded = store._read_checked()
    if degraded:
        return PinResult(False, _UNREADABLE)
    if folder in dirs:
        return PinResult(True, f"{folder} is already pinned")
    is_dir = browser.is_dir(folder)
    if is_dir is False:
        return PinResult(False, f"pin: {folder} is not a directory")
    if is_dir is None:
        return PinResult(False, f"pin: cannot confirm {folder} is a directory")
    if len(dirs) >= cap:
        return PinResult(
            False,
            f"pin: {len(dirs)} folders are pinned already and the limit is {cap} "
            "(new_session_pin_cap). Unpin one first")
    store.write(dirs + [folder])
    return PinResult(True, f"pinned {folder}")


def unpin(store: PinStore, path: Any) -> PinResult:
    """Remove ``path`` from the pins. Whether the folder still exists is
    not asked: removing a pin for a folder that has gone is what this is
    for. A path that is not pinned is a success (the page and the store
    agree afterwards either way)."""
    try:
        folder = normalize_dir(path)
    except PathError as exc:
        return PinResult(False, f"unpin: {exc}")
    dirs, degraded = store._read_checked()
    if degraded:
        return PinResult(False, _UNREADABLE)
    if folder not in dirs:
        return PinResult(True, f"{folder} was not pinned")
    store.write([d for d in dirs if d != folder])
    return PinResult(True, f"unpinned {folder}")


def listing(store: PinStore, browser: DirectoryBrowser) -> tuple[list[dict[str, Any]], bool]:
    """``(rows, degraded)`` for ``/api/dirs``: every pin, in order, as
    ``{"path", "exists"}``. ``exists`` is the browser's tri-state answer:
    False keeps the row (flagged, so it can be unpinned) and None is "could
    not tell", which a consumer must not show as gone."""
    dirs, degraded = store._read_checked()
    return [{"path": d, "exists": browser.is_dir(d)} for d in dirs], degraded
