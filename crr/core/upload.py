"""Upload — put a file sent from the dashboard into a session's folder.

A phone has a screenshot or a PDF; the session that should look at it runs
on the host. This writes the file to ``.crr-uploads/`` inside the folder
that session runs in and says where it is. Nothing is typed into the
session: the page puts the path in the message box for the person to send.

What a request can influence is decided here, before the filesystem is
touched:

- the folder is the one crr's journal records for the pid. No request
  field is a path;
- the name the file gets is ``clean_name`` of the name that was sent: one
  path component, from a small character set, never hidden, never a device
  name, never empty. A name is cleaned, not refused, so a photo called
  ``../../x`` is saved as ``x``;
- a name that is taken gets a number (``candidates``); nothing is ever
  overwritten.

The ``UploadSaver`` port does the writing (exclusive create, relative to a
directory handle, no symlink followed); this module never opens a file.

Pure core: the journal, the saver, the clock and the log are passed in.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Callable, Iterator, NamedTuple

from crr.core import contracts
from crr.core.journal import JournalStore
from crr.core.ports import UploadSaver

# The directory, inside a session's folder, that uploads go to. A fixed
# name: a request cannot choose another.
UPLOADS_DIR = ".crr-uploads"
# The name a file gets when nothing usable is left of the one it was sent
# with.
FALLBACK_NAME = "upload"
# Longest name a saved file may have, in characters (all ASCII, so bytes
# too). Far under every filesystem's 255-byte limit, and short enough to
# read in a message box on a phone.
NAME_MAX_CHARS = 100
# An extension longer than this is not treated as one when a name is cut
# or numbered.
_EXT_MAX_CHARS = 16
# How many numbered names are tried after the plain one before the upload
# is refused. A folder holding a hundred files of one name needs tidying,
# not a hundred-and-first.
CLASH_TRIES = 99
# Names Windows gives to devices, with or without an extension. The host is
# not Windows, but the folder can be a Windows drive seen from WSL, or be
# copied to one.
DEVICE_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(10)} | {f"LPT{i}" for i in range(10)})

_KEEP = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")
_HAS_ALNUM = re.compile(r"[A-Za-z0-9]")

LOGIN_REQUIRED = ("Sending a file to a session needs the dashboard login. Open Settings, "
                  "set a passphrase under Dashboard Login, and sign in.")
DISABLED = ("Sending files to a session is turned off on this machine "
            "(session_upload = false in crr's config).")


def _split_ext(name: str) -> tuple[str, str]:
    """``(stem, ".ext")``; no extension when there is no stem before the
    dot or the part after it is too long to be one."""
    stem, dot, ext = name.rpartition(".")
    if not dot or not stem or not ext or len(ext) > _EXT_MAX_CHARS:
        return name, ""
    return stem, "." + ext


def clean_name(raw: Any) -> str:
    """The name an uploaded file is saved under. Never raises, never empty.

    In this order:

    1. Unicode compatibility folding (NFKC), FIRST, so a look-alike is
       judged as what it looks like: a fullwidth ``／`` is a ``/`` and a
       one-dot leader is a ``.`` before the next steps run, not after.
    2. Only the last path component, with ``\\`` counted as a separator.
    3. Invisible and blank characters at either end are dropped.
    4. Every character outside ``A-Z a-z 0-9 . _ -`` becomes ``_``.
    5. No leading dot (never a hidden file, never ``.`` or ``..``), no
       trailing dot, and no leading ``-`` (never an option to a command).
    6. A Windows device name gets a ``_`` in front.
    7. At most ``NAME_MAX_CHARS`` characters, keeping the extension.
    8. If no letter or digit is left, the name is ``FALLBACK_NAME``.
    """
    if not isinstance(raw, str):
        return FALLBACK_NAME
    name = unicodedata.normalize("NFKC", raw)
    name = name.replace("\\", "/").rsplit("/", 1)[-1]
    start, end = 0, len(name)
    while start < end and unicodedata.category(name[start])[0] in "ZC":
        start += 1
    while end > start and unicodedata.category(name[end - 1])[0] in "ZC":
        end -= 1
    name = "".join(ch if ch in _KEEP else "_" for ch in name[start:end])
    name = name.lstrip(".").rstrip(".")
    if name.startswith("-"):
        name = "_" + name[1:]
    if name.split(".", 1)[0].upper() in DEVICE_NAMES:
        name = "_" + name
    if len(name) > NAME_MAX_CHARS:
        stem, ext = _split_ext(name)
        name = (stem[:NAME_MAX_CHARS - len(ext)] + ext).rstrip(".")
    if not _HAS_ALNUM.search(name):
        return FALLBACK_NAME
    return name


def candidates(name: str) -> Iterator[str]:
    """``name``, then ``name`` numbered before its extension (``photo-1.jpg``
    … ``photo-99.jpg``), each within the length cap. ``name`` must be a
    ``clean_name`` result."""
    yield name
    stem, ext = _split_ext(name)
    for n in range(1, CLASH_TRIES + 1):
        suffix = f"-{n}"
        yield stem[:NAME_MAX_CHARS - len(ext) - len(suffix)] + suffix + ext


class UploadResult(NamedTuple):
    ok: bool
    message: str
    path: str | None = None
    name: str | None = None
    bytes: int | None = None


def _refuse(message: str) -> UploadResult:
    return UploadResult(False, message)


def save(
    store: JournalStore,
    saver: UploadSaver,
    pid: int,
    *,
    name: Any,
    data: Any,
    max_bytes: int,
    upload_enabled: bool,
    login_enabled: bool,
    log: Callable[[str], None],
    now: str,
) -> UploadResult:
    """Write ``data`` into the uploads directory of journal entry ``pid``'s
    folder, under ``clean_name(name)`` or a numbered form of it.

    Every check comes before the saver is called, in this order: the config
    switch, the dashboard login being enabled, the size (not empty, at most
    ``max_bytes``), and the journal entry and its folder. Whether the
    session is in tmux, or has a conversation yet, does not matter: the
    file is for whatever runs in that folder.

    One line goes to ``log`` per saved file: the time, pid, sid8, the final
    name and the size. Never the content. No refusal repeats the name that
    was sent.
    """
    if not upload_enabled:
        return _refuse(DISABLED)
    if not login_enabled:
        return _refuse(LOGIN_REQUIRED)
    if not isinstance(data, (bytes, bytearray)):
        return _refuse("upload: the file must arrive as bytes")
    if not data:
        return _refuse("upload: the file is empty")
    if len(data) > max_bytes:
        return _refuse(f"upload: the file is {len(data)} bytes; the limit is {max_bytes} "
                       "(upload_max_bytes)")
    try:
        entry = store.read(pid)
    except KeyError:
        return _refuse(f"upload: session {pid} is no longer tracked")
    except (contracts.ContractError, OSError):
        return _refuse(f"upload: the journal entry for session {pid} could not be read")
    folder = entry.get("cwd")
    if not isinstance(folder, str) or not folder.startswith("/") or "\0" in folder:
        return _refuse(f"upload: session {pid} records no usable folder")

    offered: list[str] = []

    def names() -> Iterator[str]:
        for candidate in candidates(clean_name(name)):
            offered.append(candidate)
            yield candidate

    run = saver.save(folder, UPLOADS_DIR, names(), bytes(data))
    if run.status == "saved" and run.name in offered:
        path = f"{folder.rstrip('/')}/{UPLOADS_DIR}/{run.name}"
        sid = (entry.get("claude") or {}).get("session_id")
        log(f"session-upload {now} pid={pid} sid={sid[:8] if sid else '-'} "
            f"name={run.name} bytes={len(data)}")
        return UploadResult(True, f"saved {len(data)} bytes as {path}", path, run.name,
                            len(data))
    reason = {
        "no-folder": f"{folder} is no longer there",
        "not-a-folder": f"{folder} is not a directory",
        "blocked": f"{folder}/{UPLOADS_DIR} exists and is a link or is not a directory; "
                   "crr will not write through it",
        "denied": f"no permission to write in {folder}",
        "full": f"no space left where {folder} is",
        "taken": f"{CLASH_TRIES + 1} files with that name are already there; remove some "
                 "or send it under another name",
        "unsupported": "this system cannot open a file inside a directory safely, so "
                       "nothing was written",
    }.get(run.status)
    # "failed", a "saved" that names a file crr did not offer, and anything
    # this build does not know: never a success.
    return _refuse("upload: " + (reason or "the file could not be written; nothing was "
                                           "left behind"))
