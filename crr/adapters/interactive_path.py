"""interactive_path.json in the state dir (#205): the PATH of the shell that
last launched claude through the shim.

``crr claude-launch`` and ``crr claude-resume`` record it; ``cli._real_tmux``
reads it to give revivals the owner's tools after the unit's own dirs. The
shape and the rules for which entries count live in
``crr.core.revive_path``; this module only moves bytes.

The two directions fail differently on purpose. ``read`` sits on every
revival's path and never raises: anything it cannot use is None, and the
revival runs on the unit's PATH as before. ``record`` raises on an I/O
error, and its caller (in front of every claude launch) swallows it.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from crr.core import revive_path


def record(sd: Path, path_env: str | None, now: str) -> bool:
    """Store the usable dirs of ``path_env`` as the current capture, last
    writer wins. False, writing nothing, when no entry is usable: an empty
    capture says nothing and must not replace a good one.

    Atomic through a temp file with its own unique name in the state dir:
    two shells launching claude at once must not share one temp file, as
    ``journal.write_json_atomic``'s fixed ``.<name>.tmp`` would make them.
    """
    dirs = revive_path.dirs_from_path_env(path_env)
    if not dirs:
        return False
    target = Path(sd) / revive_path.FILENAME
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(revive_path.store_document(dirs, now), fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return True


def read(sd: Path) -> list[str] | None:
    """The captured dirs, or None when there is no capture this build can
    use: missing, unreadable, not JSON, or refused by
    ``revive_path.dirs_from_store``.

    Catches every Exception, not a list of them: a revival must not fail
    because an optional file is odd in a way nobody listed (JSON nested deep
    enough raises RecursionError, which is neither OSError nor ValueError).
    """
    try:
        raw = json.loads((Path(sd) / revive_path.FILENAME).read_text(encoding="utf-8"))
        return revive_path.dirs_from_store(raw)
    except Exception:
        return None
