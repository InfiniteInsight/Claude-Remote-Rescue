"""Where a non-Claude agent keeps the transcript for a session id (#146).

Claude Code's transcripts have their own adapter (``transcript_source``),
which also parses them. This one only answers "is there a file for this id,
and when was it last written", from the layout ``crr.core.agents`` records
for the agent. For Qwen Code that is
``<data dir>/projects/<sanitized-cwd>/chats/<sessionId>.jsonl`` (its own
documentation: "project-scoped JSONL under
``~/.qwen/projects/<sanitized-cwd>/chats``").

Nothing is parsed. Only a file's existence and mtime are read; no file is
opened, and nothing else under the agent's directory is touched (Qwen Code's
``sessions/<pid>.json`` files, which hold an IPC token, are never read).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Mapping

from crr.core import agents
from crr.core.ports import TranscriptProbe


class FileTranscriptSource:
    """The reviver's TranscriptSource port for one agent's transcript files.

    ``exists`` is True when the file is found and None otherwise: never
    False. A ``False`` is a CONFIRMED absence, and the reviver archives a
    confirmed-absent conversation as unresumable. Nothing here can confirm
    one: the agent's data directory can be moved by a setting in its own
    config file (Qwen Code's ``advanced.runtimeOutputDir``), which crr does
    not read, and the watchdog's environment need not be the shell's. A
    conversation that really is gone fails its resume instead, and the
    strike cap bounds that. Never raises.
    """

    def __init__(self, agent: agents.Agent, *, env: Mapping[str, str] | None = None,
                 home: Path | None = None) -> None:
        self._agent = agent
        self._env = env
        self._home = home

    def _roots(self) -> list[Path]:
        """Every directory the agent may keep its data under, most specific
        first: the ones its environment variables name, then its default
        under the home directory. All are searched."""
        env = os.environ if self._env is None else self._env
        roots: list[Path] = []
        for var in self._agent.data_dir_env:
            value = env.get(var)
            if value:
                roots.append(Path(value))
        roots.append((self._home or Path.home()) / self._agent.home_dir)
        return roots

    def _find(self, session_id: str) -> Path | None:
        try:
            parts = self._agent.transcript_glob(session_id)
        except ValueError:
            return None  # not a session id: never a glob pattern or a path
        pattern = "/".join(parts)
        for root in self._roots():
            try:
                for path in sorted(root.glob(pattern)):
                    if path.is_file():
                        return path
            except OSError:
                continue
        return None

    def probe(self, session_id: str) -> TranscriptProbe:
        try:
            path = self._find(session_id)
            if path is None:
                return TranscriptProbe(None, None)
            return TranscriptProbe(True, path.stat().st_mtime)
        except Exception:
            return TranscriptProbe(None, None)

    def known(self, session_id: str) -> bool:
        """True only when a transcript for ``session_id`` was found."""
        return self.probe(session_id).exists is True

    def last_turn(self, session_id: str) -> float | None:
        """Always None: crr does not parse this agent's transcript format."""
        return None


def for_kind(kind: str) -> FileTranscriptSource:
    return FileTranscriptSource(agents.get(kind))
