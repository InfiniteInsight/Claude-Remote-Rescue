"""Does a pid still name the claude that wrote a state file? (#160, #103)

Claude Code writes ``~/.claude/sessions/<pid>.json`` for each process and
carries the conversation it is on in ``sessionId``, however it was started.
That makes the files the one place a plain ``claude``, a ``--continue`` and an
in-session ``/resume`` can be seen. But a file outlives its process: a crash
leaves it behind, and the pid can then be handed to something else. Measured
on the author's machine, 117 of 133 files had dead pids and 2 had recycled
ones (see ``reachability.reachability``). So a file speaks for a running
conversation only while its pid is still the process that wrote it.

Pure core: one tri-state predicate over facts an adapter sampled. No I/O.
"""

from __future__ import annotations


def still_the_writer(
    *,
    in_process_table: bool | None,
    recorded_start: str | None,
    live_start: str | None,
    looks_like_claude: bool,
) -> bool | None:
    """Is the process at a state file's pid the one that wrote the file?

    ``True`` confirmed, ``False`` confirmed not (dead, or the pid was
    recycled), ``None`` could not tell. Callers must keep the three apart:
    only ``True`` may hold a revival back, and only ``True`` may be shown as
    "running". In order:

    - ``in_process_table`` None: the process snapshot itself failed. Unknown.
      Nothing about any pid was learned.
    - ``in_process_table`` False: no such pid. Dead.
    - Both start times known: they decide, alone. ``recorded_start`` is the
      file's ``procStart``, Claude Code's own note of when its process began,
      and ``live_start`` is the same reading taken now from the pid. Equal is
      the same process whatever its command line says (a claude run as
      ``node cli.js`` fails the command check). Different is a recycled pid
      even when it looks like claude: a ``claude mcp serve`` that inherited
      the pid writes no file of its own, so the stale one would speak for it.
      The values are opaque here. Equality is the only claim made.
    - Otherwise the command check, the guard every other probe in crr uses
      (``process_probe._is_claude_argv0``): a live pid that is claude is
      taken as the writer, because the file is keyed by pid and an
      interactive claude at that pid overwrites it when it starts. That is
      weaker than a start time, which is why this result is used to hold a
      revival back and to label a card, and never to pick a process to
      signal. A live pid that is not claude, with nothing to compare, is
      unknown: neither "running" nor "recycled" has been earned.
    """
    if in_process_table is None:
        return None
    if not in_process_table:
        return False
    recorded = (recorded_start or "").strip()
    live = (live_start or "").strip()
    if recorded and live:
        return recorded == live
    return True if looks_like_claude else None
