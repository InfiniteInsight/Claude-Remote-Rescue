"""Which coding agent a journaled conversation belongs to (#146).

crr began as a Claude Code tool, and ``claude`` was written into every argv
it built. A journal entry now says which agent its conversation is
(``entry["claude"]["agent"]``, journal v6), and everything that starts,
resumes or signals one asks this module what that means: the binary, the
argv that resumes a conversation by id, the argv that starts a fresh one
under a chosen id, where the transcript for an id lives, and which of crr's
features are Claude Code's alone.

An entry without the field is a Claude conversation: every entry written
before v6 is one.

Facts about Qwen Code here come from its published package
(``@qwen-code/qwen-code`` 0.25.3 and 0.36.0, read, never run) and its
bundled documentation:

- ``--session-id <uuid>``: "Specify a session ID for this run." It must be a
  UUID, starts a NEW session, is refused together with ``--resume`` or
  ``--continue``, and is refused when that id already exists.
- ``--resume <uuid>`` / ``-r``: "Resume a specific session by its ID." An id
  with no saved session exits 1 ("No saved session found with ID ..."); it
  never falls back to another conversation. With no value it opens a picker,
  so crr never builds it without one.
- Transcripts: "project-scoped JSONL under
  ``~/.qwen/projects/<sanitized-cwd>/chats``", one ``<sessionId>.jsonl``
  each; the base moves with ``QWEN_RUNTIME_DIR``, then ``QWEN_HOME``.

Not measured against a running qwen: nothing here has been.

Pure core: no I/O, no adapter import. Process tables and transcript files
are read by adapters, which take their rules from here.
"""

from __future__ import annotations

from typing import Any, Mapping, NamedTuple, Sequence

from crr.core import contracts

CLAUDE = "claude"
QWEN = "qwen"


class Agent(NamedTuple):
    """One agent crr can journal and revive. See the module docstring."""

    kind: str
    #: The command crr runs. A bare name, resolved on PATH like ``claude``.
    binary: str
    #: Flag that starts a fresh conversation under an id crr chose.
    fresh_flag: str
    #: Flag that resumes one conversation by id.
    resume_flag: str
    #: Flag crr appends when the journal says the session skips permission
    #: prompts, or None: crr keeps no such setting for this agent.
    skip_permissions_flag: str | None
    #: Claude Code's Remote Control link: the ``--remote-control`` argument,
    #: the phone-link reading on a card, its watchdog and autokick.
    remote_control: bool
    #: Claude Code's login: an expired one stops revivals, and the
    #: dashboard's reauth restarts what it stopped.
    claude_login: bool
    #: Claude Code's per-process state files and command history: the
    #: version on a card, "waiting for", an ``/exit`` typed in another tab.
    claude_state_files: bool
    #: crr can read this agent's transcript CONTENT: last prompt and reply,
    #: title, model, context pressure, the Chat view, recall.
    transcript_reader: bool
    #: Un-tmux reopens the conversation in a shell crr tracks, and its way
    #: back after a failure is Discoverable, which lists Claude transcripts.
    untmux: bool
    #: Environment variables naming the directory that holds ``projects/``,
    #: first one set wins, then ``home_dir`` under the user's home.
    data_dir_env: tuple[str, ...]
    home_dir: str
    #: Path parts under that directory matching the transcript of a session
    #: id (``{sid}`` is replaced; ``*`` is one directory, whatever its name).
    transcript_parts: tuple[str, ...]

    def resume_argv(self, session_id: str, *, skip_permissions: bool = False) -> list[str]:
        """Word-form argv that resumes ``session_id``. Never a shell string."""
        _require_sid(session_id)
        argv = [self.binary, self.resume_flag, session_id]
        if skip_permissions and self.skip_permissions_flag:
            argv.append(self.skip_permissions_flag)
        return argv

    def fresh_argv(self, session_id: str) -> list[str]:
        """Word-form argv that starts a new conversation as ``session_id``."""
        _require_sid(session_id)
        return [self.binary, self.fresh_flag, session_id]

    def transcript_glob(self, session_id: str) -> tuple[str, ...]:
        """``transcript_parts`` for ``session_id``."""
        _require_sid(session_id)
        return tuple(part.replace("{sid}", session_id) for part in self.transcript_parts)


def _require_sid(session_id: str) -> None:
    # Both agents read an empty or missing value after their resume flag as
    # "open the picker", and anything else may be read as a flag or a title.
    if not contracts.valid_session_id(session_id):
        raise ValueError(f"not a session id: {session_id!r}")


_AGENTS: dict[str, Agent] = {
    CLAUDE: Agent(
        kind=CLAUDE, binary="claude",
        fresh_flag="--session-id", resume_flag="--resume",
        skip_permissions_flag="--dangerously-skip-permissions",
        remote_control=True, claude_login=True, claude_state_files=True,
        transcript_reader=True, untmux=True,
        data_dir_env=("CLAUDE_CONFIG_DIR",), home_dir=".claude",
        transcript_parts=("projects", "*", "{sid}.jsonl"),
    ),
    QWEN: Agent(
        kind=QWEN, binary="qwen",
        fresh_flag="--session-id", resume_flag="--resume",
        # qwen's own switch is --yolo / --approval-mode. crr records neither,
        # so a revived qwen asks for approvals again: the safe direction.
        skip_permissions_flag=None,
        remote_control=False, claude_login=False, claude_state_files=False,
        transcript_reader=False, untmux=False,
        data_dir_env=("QWEN_RUNTIME_DIR", "QWEN_HOME"), home_dir=".qwen",
        transcript_parts=("projects", "*", "chats", "{sid}.jsonl"),
    ),
}

KINDS: tuple[str, ...] = tuple(_AGENTS)


def get(kind: str) -> Agent:
    """The agent called ``kind``. KeyError for a kind crr does not know."""
    return _AGENTS[kind]


def kind_of(entry: Mapping[str, Any]) -> str:
    """Which agent ``entry``'s conversation is.

    ``"claude"`` for an entry that does not say (written before journal v6)
    and for one with no conversation at all: callers ask this about entries
    they are about to act on, and a shell with nothing in it is acted on by
    none of them.
    """
    return (entry.get("claude") or {}).get("agent", CLAUDE)


def of(entry: Mapping[str, Any]) -> Agent:
    """The agent behind ``entry``'s conversation (see ``kind_of``)."""
    return get(kind_of(entry))


# Programs that run a script named on their command line. Qwen Code is a
# Node program (``#!/usr/bin/env node``), so its process reads
# ``node /usr/local/bin/qwen --resume <id>``, not ``qwen ...``.
_INTERPRETERS = ("node", "nodejs", "bun")


def _basename(token: str) -> str:
    return token.rsplit("/", 1)[-1]


def is_command(kind: str, tokens: Sequence[str]) -> bool:
    """Is this command line (split into words) a running ``kind``?

    The rule behind every process match crr makes for an agent, so that a
    search for one can never land on the other:

    - claude: the first word's basename starts with ``claude`` (``claude``,
      ``/path/claude``, a login ``-claude``). Nothing else.
    - qwen: the first word's basename starts with ``qwen``, or the first
      word is a JavaScript runtime and the script it runs (the first later
      word that is not an option) has a basename starting with ``qwen``.

    A qwen started through a wrapper whose script has another name (a fork
    run as ``node .../dist/index.js``) is NOT matched: crr then finds no
    process, and every caller reads that as "leave it alone".
    """
    if not tokens:
        return False
    first = _basename(tokens[0]).lstrip("-")  # login shells prefix '-'
    if kind == CLAUDE:
        return first.startswith("claude")
    if kind == QWEN:
        if first.startswith("qwen"):
            return True
        if first in _INTERPRETERS:
            script = next((t for t in tokens[1:] if not t.startswith("-")), "")
            return _basename(script).startswith("qwen")
        return False
    return False


def tracked_command(entry: Mapping[str, Any]) -> str:
    """The command line a crr-shimmed interactive shell runs to resume
    ``entry``'s conversation under the shim's own wrapper function.

    A string because the shell is handed one (``fish -C``, ``bash -c``).
    Every word is fixed or a validated session id.
    """
    agent = of(entry)
    claude = entry["claude"]
    return " ".join(agent.resume_argv(
        claude["session_id"], skip_permissions=claude.get("skip_permissions", False)))
