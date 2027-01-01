"""Claude Code's user settings file (#170): read it, and write it back.

``~/.claude/settings.json`` is the user's, not crr's. crr writes it from one
command only, ``crr hooks --install`` / ``--uninstall``, to add or remove its
own ``SessionEnd`` hook entry, and this module is the only code that opens
the file for writing. What to change is decided on the parsed JSON by
``crr.core.claude_hooks``; this module only moves bytes, and refuses
whenever moving them could lose something:

- a file that is not strict JSON holding one object is never replaced. That
  includes a key given twice (a rewrite would silently keep one) and
  ``NaN``/``Infinity`` (a rewrite would not be JSON);
- a link stays a link: the file it points to is what gets rewritten, since
  a dotfiles manager may own the real one;
- a file with no write permission is left alone, although the rename that
  makes a write atomic would go through (it needs only the directory);
- the file's permission bits are kept, since settings can hold secrets;
- a file that changed between the read and the write is not overwritten;
- the first time crr changes the file, the bytes it had are copied beside it
  as ``settings.json.crr-backup``, and that copy is never overwritten.

Which files Claude Code reads is documented at
https://code.claude.com/docs/en/hooks.md#hook-locations and
https://code.claude.com/docs/en/settings.md (read 2027-01-01): the user file
is ``~/.claude/settings.json``, or under ``$CLAUDE_CONFIG_DIR`` when that is
set. crr never writes the project or managed files.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any, Mapping, NamedTuple

from crr.core.journal import write_json_atomic

FILENAME = "settings.json"
BACKUP_SUFFIX = ".crr-backup"
# A settings file Claude Code did not have: created for the owner alone.
_NEW_FILE_MODE = 0o600

OK = "ok"                # read and understood
MISSING = "missing"      # the directory is there, the file is not
NO_DIR = "no-dir"        # no Claude Code config directory at all
UNUSABLE = "unusable"    # there, but not something crr will rewrite


class SettingsError(Exception):
    """The settings file was not written. The message says why."""


class Settings(NamedTuple):
    path: Path                     # as named; may be a link
    state: str                     # OK, MISSING, NO_DIR or UNUSABLE
    data: dict[str, Any] | None    # the parsed object (OK), {} (MISSING), else None
    raw: bytes | None              # the bytes read (OK only)
    detail: str                    # why, for NO_DIR and UNUSABLE


def settings_path(env: Mapping[str, str], home: Path) -> Path:
    """Where Claude Code keeps the user's settings."""
    configured = env.get("CLAUDE_CONFIG_DIR", "").strip()
    base = Path(configured) if configured else Path(home) / ".claude"
    return base / FILENAME


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise _Twice(key)
        out[key] = value
    return out


class _Twice(ValueError):
    pass


def _no_constants(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")


def read(path: Path) -> Settings:
    """Read the settings file at ``path``. Never raises."""
    path = Path(path)

    def unusable(detail: str) -> Settings:
        return Settings(path, UNUSABLE, None, None, detail)

    try:
        if not path.parent.is_dir():
            return Settings(path, NO_DIR, None, None,
                            f"{path.parent} does not exist")
        try:
            st = os.stat(path)
        except FileNotFoundError:
            if os.path.islink(path):
                return unusable("it is a link to a file that does not exist")
            return Settings(path, MISSING, {}, None, "")
        if not stat.S_ISREG(st.st_mode):          # before any open: a FIFO would block
            return unusable("it is not a regular file")
        raw = path.read_bytes()
    except OSError as exc:
        return unusable(f"it could not be read ({exc.strerror or type(exc).__name__})")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return unusable("it is not UTF-8")
    try:
        data = json.loads(text, object_pairs_hook=_no_duplicate_keys,
                          parse_constant=_no_constants)
    except _Twice as exc:
        return unusable(f"it gives the key {str(exc)!r} twice")
    except (ValueError, RecursionError):
        return unusable("it is not valid JSON")
    if not isinstance(data, dict):
        return unusable("it is not a JSON object")
    try:
        # What a rewrite would have to produce. A number past a float's
        # range parses as infinity and a lone surrogate escape parses as
        # text UTF-8 cannot hold; neither would come back out as it went in.
        json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (ValueError, RecursionError):
        return unusable("it holds a value that could not be written back unchanged")
    return Settings(path, OK, data, raw, "")


def _make_backup(path: Path, raw: bytes, mode: int) -> Path | None:
    """Copy ``raw`` to the backup beside ``path`` unless something is already
    at that name. Returns the backup's path only when this call made it."""
    backup = path.with_name(path.name + BACKUP_SUFFIX)
    if os.path.lexists(backup):
        return None
    fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "wb") as fh:
            if hasattr(os, "fchmod"):
                os.fchmod(fh.fileno(), mode)
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
    except BaseException:
        try:
            os.unlink(backup)
        except OSError:
            pass
        raise
    return backup


def write(settings: Settings, data: Any) -> Path | None:
    """Replace the file ``settings`` was read from with ``data``.

    Returns the backup's path if this write made one. ``SettingsError``,
    with the file as it was, for every refusal listed in the module
    docstring and for any I/O failure.
    """
    if settings.state not in (OK, MISSING):
        raise SettingsError(f"{settings.path}: {settings.detail or 'not readable'}")
    if not isinstance(data, dict):
        raise SettingsError("settings must be a JSON object")
    path = settings.path
    backup = None
    try:
        if settings.state == MISSING:
            if os.path.lexists(path):
                raise SettingsError(f"{path} changed while crr was working on it")
            target, mode = path, _NEW_FILE_MODE
        else:
            target = Path(os.path.realpath(path))
            st = os.stat(target)
            mode = stat.S_IMODE(st.st_mode)
            if not stat.S_ISREG(st.st_mode):
                raise SettingsError(f"{path} is not a regular file")
            if not mode & 0o222 or not os.access(target, os.W_OK):
                raise SettingsError(f"{path} is read-only")
            if target.read_bytes() != settings.raw:
                raise SettingsError(f"{path} changed while crr was working on it")
            try:
                backup = _make_backup(path, settings.raw, mode)
            except OSError as exc:
                raise SettingsError(
                    f"could not keep a backup of {path} ({exc.strerror or exc})") from exc
        write_json_atomic(target, data, mode=mode)
    except (OSError, ValueError) as exc:
        detail = exc.strerror if isinstance(exc, OSError) and exc.strerror else exc
        raise SettingsError(f"could not write {path} ({detail})") from exc
    return backup
