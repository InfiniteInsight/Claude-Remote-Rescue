"""Ports — the narrow interfaces adapters implement (core owns these).

DESIGN.md names five platform adapter interfaces: boot identity, tab
spawn, service manager, diagnostics source, state-dir paths. Phase 0
declares only the boot-identity port so the layering graph is real and
the import-linter has something to enforce; the rest arrive with their
Phase-1+ implementations.

Ports live in core precisely so the dependency arrow points the right
way: adapters import core to implement these, never the reverse.
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping, NamedTuple, Protocol, Sequence, runtime_checkable


class ResumeProcess(NamedTuple):
    """The (pid, ppid, pgid) of a live ``claude --resume <sid>`` process.

    Returned by ``ProcessController.find_resume_process`` — the caller
    (cli) kills by ``pgid`` (never by re-matching the argv pattern) and
    arms the shim close-flag on ``ppid`` before the kill (see
    ``ProcessController.find_resume_process``'s docstring for why this
    argv match is a different specificity class from ``claude_groups``'s
    ancestry selector)."""

    pid: int
    ppid: int
    pgid: int


class RunningSessions(NamedTuple):
    """The conversations a live claude is running right now, kept apart by
    the evidence for each (#160). Returned by
    ``ProcessController.running_sessions``.

    ``named``: a live claude names it on its command line (``--resume <sid>``,
    ``--session-id <sid>``). This is also the set ``find_resume_process`` can
    find, so it is the set Take over can act on.

    ``stated``: a live claude's own state file carries it. That covers what a
    command line cannot show: a plain ``claude``, a ``--continue``, and a
    conversation switched with an in-session ``/resume``. Each file counted
    only after its pid was confirmed to still be the process that wrote it
    (``process_identity.still_the_writer``), so a file left by a crash holds
    nothing. Detection only: nothing is signalled on this evidence.

    A conversation is usually in both. ``sids`` is the union, and is what
    "is it running?" should ask.
    """

    named: frozenset[str]
    stated: frozenset[str]

    @property
    def sids(self) -> frozenset[str]:
        return self.named | self.stated


@runtime_checkable
class BootIdentity(Protocol):
    """Answers 'is this the same boot as when the entry was journaled?'.

    The classifier compares a journaled ``boot_id`` against ``current()``
    to distinguish a live/ghost session (same boot) from a crashed one
    (boot mismatch → the host rebooted).
    """

    def current(self) -> str:
        """Return an opaque, per-boot-stable identifier for this host."""
        ...


@runtime_checkable
class ProcessProbe(Protocol):
    """Answers liveness questions about a pid for the classifier.

    ``has_controlling_tty`` is what separates a ``live`` session from a
    ``ghost`` (pid alive but its terminal was closed). Implementations
    stay portable: DESIGN.md specifies ``ps -o tty= -p <pid>`` rather than
    ``/proc`` so the same adapter works on macOS.
    """

    def is_alive(self, pid: int) -> bool:
        """Return True if a process with ``pid`` currently exists."""
        ...

    def has_controlling_tty(self, pid: int) -> bool:
        """Return True if ``pid`` owns a controlling terminal."""
        ...

    def controlling_ttys(self, pids: Sequence[int]) -> set[int]:
        """Return the subset of ``pids`` that own a controlling terminal.

        One batched query for the poll path, so status assembly costs a
        single subprocess for the whole session list instead of one per card
        (DESIGN 'snap jq' performance requirement). Empty ``pids`` → empty
        set (never a bare ``ps`` that would list every process).
        """
        ...

    def claude_pids(self, shell_pids: Sequence[int]) -> dict[int, list[int]]:
        """The pids of the claude processes running under each journaled
        pid, from ONE process snapshot.

        Every detector asks this: reachability (autokick and the badge
        compare it with the state file's pid), keep-awake's live count, and
        the duplicate-conversation guard. It counts a claude whatever its
        process group. ``ProcessController.claude_groups`` answers a
        narrower question, "which groups may be signalled", and leaves out
        a claude that shares its launcher's group; detection that borrowed
        that answer went blind to such sessions (#184). It is on the probe
        rather than the controller so that detectors get no signalling power.

        A pid with no claude under it maps to an empty list. An inconclusive
        probe returns ``{}``. The caller must read a missing or empty entry
        as "cannot confirm", never as a confirmed mismatch.
        """
        ...


@runtime_checkable
class ProcessController(Protocol):
    """Signal a live session's claude process group (a mutation — kept
    separate from the read-only ProcessProbe so read callers get no signal
    power). Discovery is by ancestry; signalling targets the whole group."""

    def claude_groups(self, shell_pid: int, *, include_shell_group: bool = False) -> list[int]:
        """Process-group ids of the shell's non-shell child jobs (claude).

        Excludes the shell's own group by default, so a returned pgid is
        always safe to signal without killing the shell. Empty when none /
        shell absent.

        ``include_shell_group`` opts the caller into ALSO returning the
        shell's own group when a claude child shares it — true only for a
        reviver-parked entry, whose pane process is a throwaway ``sh -c``
        exit-hook wrapper (no job control, so claude sits in its group), not
        a user shell. A live shell must never pass this."""
        ...

    def terminate_group(self, pgid: int, grace_seconds: float) -> None:
        """SIGTERM the group, then SIGKILL it if still alive after the grace
        window. Raises OSError if the initial signal cannot be delivered."""
        ...

    def running_sessions(self) -> "RunningSessions":
        """Every conversation a live claude is running, from ONE process
        snapshot: those named on a command line, and those a live claude's
        own state file carries (#160).

        One probe answers "already running?" for a whole page of
        discoverable rows, or a whole revive sweep. Tri-state underneath: a
        state file counts only when its pid is CONFIRMED to be the process
        that wrote it, so "dead", "recycled" and "could not tell" all leave
        the conversation out. An inconclusive process snapshot degrades to
        two empty sets, never a fabricated answer, and a caller that revives
        on "not running" then revives as it did before this source existed.
        """
        ...

    def resume_session_ids(self) -> set[str]:
        """``running_sessions().sids`` as a plain set: every session id a
        live claude is running, whichever way it is known.

        The name is from when the command line was the only source. It is
        kept because callers ask exactly this question, "already running?",
        and a caller that needs to know whether Take over could stop the
        process asks ``running_sessions().named`` instead."""
        ...

    def find_resume_process(self, session_id: str) -> "ResumeProcess | None":
        """Locate a live claude running ``session_id`` (`crr adopt
        --takeover`'s live-process resolver), or None if none is running.

        This is a sid-scoped, whole-argv-token match on a specific UUID —
        a DIFFERENT specificity class from ``claude_groups``'s
        ``_is_claude_argv0``-only ancestry selector, which the
        kill-by-ancestry lesson warns is too broad to signal from
        (any process that merely *looks like* claude). One UUID matches
        one conversation; there is no plausible false-positive class the
        way "any argv0 starting with claude" has. The caller still keeps
        two independent guards on top of this match rather than trusting
        it alone: it re-checks that crr doesn't run the sid immediately
        before killing (closing the resolve-to-kill race), and it signals
        by the returned ``pgid`` — never by re-running this pattern match
        at kill time.

        It does NOT find a conversation that only a state file names
        (``RunningSessions.stated``), on purpose. What this returns gets
        killed, and a file's word for which conversation a process is on has
        not been checked against a real Claude Code closely enough for that.
        """
        ...


@runtime_checkable
class TmuxSpawner(Protocol):
    """The revival substrate: detached tmux sessions.

    ``list_sessions`` is a single batched read (one subprocess for all
    names) so the reviver can gate on live sessions without N spawns.
    ``new_detached_session`` takes argv **word-form**, never a shell
    string: a string is wrapped in the login shell, which re-sources the
    shim and double-registers the session ([lesson: word-form exec]).
    """

    def session_pid(self, name: str) -> int | None:
        """The pid running in session ``name``'s first pane, or None.

        None means "could not be determined" and callers must not guess:
        this pid is what the journal is re-keyed onto (#58), so a wrong one
        would point every pid-keyed op at the wrong process.
        """
        ...

    def forward_title(self, name: str) -> None:
        """Have tmux pass session ``name``'s pane title (Claude Code sets it
        to the conversation name) on to the terminal tab attached to it, so
        a reopened tab is named after the conversation instead of the host
        shell. Cosmetic and best-effort: implementations must not raise.
        """
        ...

    def list_sessions(self) -> set[str] | None:
        """Return the set of currently-live tmux session names, or None.

        None means "could not be determined" (audit F16 — a timeout, an
        OSError, or a query exit that isn't tmux's own confident "there is
        no server" signal) — distinct from a genuine empty set (no server
        at all, hence no sessions). Callers must never collapse the two:
        treating an unknown state as "confirmed no sessions" risks a
        revive strike, a give-up archive, or a destructive op against a
        session that may in fact still be alive (spine — null-result
        expressibility).
        """
        ...

    def attached_sessions(self) -> set[str] | None:
        """The subset of live sessions with a client attached, or None if
        undeterminable (#32). Display-only: distinguishes a session the user
        has already reopened (attached) from a merely parked one. None is the
        same F16 "could not tell" as ``list_sessions`` and must not be read
        as "nothing attached" — the badge falls back to "restored".
        """
        ...

    def new_detached_session(self, name: str, cwd: str, argv: Sequence[str]) -> None:
        """Create a detached session ``name`` in ``cwd`` running ``argv``."""
        ...

    def kill_session(self, name: str) -> None:
        """Kill the tmux session ``name``. Raises on failure (e.g. the
        underlying ``tmux kill-session`` exiting nonzero) — callers that
        must not lose bookkeeping on a failed kill catch this themselves."""
        ...

    def current_session_name(self) -> str | None:
        """The tmux session the calling process is in, or None if not in tmux
        / undeterminable. Used to target link-window at the current session."""
        ...


class PaneSnapshot(NamedTuple):
    """What a PaneIO read of one tmux pane returned: its text as plain
    characters (no colours, no cursor addressing) and its size in cells.
    ``cols``/``rows`` are None when tmux did not report them; the text is
    still the pane's."""

    text: str
    cols: int | None
    rows: int | None


class PaneIO(Protocol):
    """Read a tmux session's pane and type into it (the dashboard's Terminal
    and Chat views). A separate port from ``TmuxSpawner`` on purpose: code
    that only revives sessions gets no way to type into one.

    Every method addresses a session by its EXACT name (never a prefix), and
    none raises. The caller passes only a name crr journaled itself and has
    just confirmed live through ``list_sessions``; nothing a client sent is
    ever a tmux target.
    """

    def list_sessions(self) -> set[str] | None:
        """As ``TmuxSpawner.list_sessions``: None is "could not tell"."""
        ...

    def read_pane(self, name: str, scrollback_lines: int) -> PaneSnapshot | None:
        """The pane's visible screen plus up to ``scrollback_lines`` of
        history above it, or None when it could not be read."""
        ...

    def type_text(self, name: str, text: str, *, bracketed: bool) -> bool:
        """Put ``text`` into the pane LITERALLY: no word of it is read as a
        key name, an option or a command. ``bracketed`` pastes it as one
        bracketed paste (when the program in the pane asked for that), so a
        newline inside it is text rather than a submit. True only when tmux
        accepted it."""
        ...

    def press_key(self, name: str, key: str) -> bool:
        """Press one key, named as tmux names it (``crr.core.pane.KEYS``
        holds the only names crr sends). True only when tmux accepted it."""
        ...


class TabSpawnTimeout(Exception):
    """The spawn command did not finish in time — NOT proof no tab opened.

    Distinct from a hard failure on purpose. Launching a cold terminal app
    (Windows Terminal in particular) can outrun the budget while still
    succeeding a moment later, so callers must report this as "could not
    confirm" rather than asserting the tab failed (#53). Adapters raise it
    instead of letting a subprocess timeout surface as a generic error.
    """

    def __init__(self, seconds: float) -> None:
        super().__init__(f"no tab confirmed within {seconds:g}s")
        self.seconds = seconds


@runtime_checkable
class TabSpawner(Protocol):
    """Opens a *visible* terminal tab — the counterpart to detached tmux.

    DESIGN: revival lands in a detached tmux session (durable, survives the
    tab closing); a TabSpawner then attaches to it visibly ``where tabs
    exist`` (macOS Terminal/iTerm now, Linux desktop later). ``open_tab``
    takes argv **word-form**; the adapter is responsible for quoting it into
    whatever its mechanism needs (a shell string for ``osascript``), never
    the caller. It is best-effort: the caller has already made the session
    durable, so a raised error costs convenience, not state.
    """

    def available(self) -> bool:
        """Return True if this spawner's terminal app is present/usable."""
        ...

    def open_tab(self, argv: Sequence[str], cwd: str | None = None) -> None:
        """Open a visible tab running ``argv`` (optionally ``cd`` to cwd)."""
        ...


@runtime_checkable
class TrayQueue(Protocol):
    """The tab requests crr hands to the Windows tray app, and the app's
    heartbeat (#161). The shapes and every state change are pure functions in
    ``crr.core.tray_handoff``; an implementation only has to apply each one
    ATOMICALLY against the others, so that a claim and a withdrawal of the
    same request can never both succeed.

    Two sides use it. crr's spawn tier calls ``heartbeat``, ``enqueue``,
    ``get``, ``withdraw`` and ``forget``; the app, through ``crr tray poll``
    and ``crr tray done``, reaches ``poll`` and ``complete``.

    ``heartbeat`` and ``get`` may raise (``OSError``, ``ContractError``) when
    the store cannot be read; so may every writer. None of them answers a
    guess: a store that cannot be read is an unknown, and the caller decides
    what an unknown means where it stands.
    """

    def heartbeat(self) -> Mapping[str, Any] | None:
        """The app's last recorded poll, or None when there is none."""
        ...

    def enqueue(self, request: Mapping[str, Any], *, now: float, retention: float) -> None:
        """Add a pending request (and drop records older than ``retention``)."""
        ...

    def get(self, request_id: str) -> Mapping[str, Any] | None:
        """The request as it stands now, or None when the queue has none."""
        ...

    def withdraw(self, request_id: str) -> str:
        """Withdraw the request if, and only if, it is still pending. Returns
        the state it is in afterwards (``"missing"`` when it is gone): only
        ``"withdrawn"`` means no app will ever be handed it."""
        ...

    def forget(self, request_id: str) -> None:
        """Remove a request its requester has finished reading."""
        ...

    def poll(self, heartbeat: Mapping[str, Any], *, now: float, claim_timeout: float,
             retention: float) -> list[dict[str, Any]]:
        """Record ``heartbeat`` and claim every pending request, returning
        the claimed ones. A pending request older than ``claim_timeout`` is
        withdrawn instead, never returned."""
        ...

    def complete(self, request_id: str, *, ok: bool | None, detail: str, now: float) -> str:
        """Record the app's answer for a request it claimed. Returns
        ``"recorded"``, or the state that refused it (``"missing"`` when the
        queue has no such request)."""
        ...


class TunnelHealth(NamedTuple):
    """A tunnel provider's liveness, TRI-STATE (F16 — same discipline as
    ``TranscriptProbe.exists`` and ``PowerSource.on_ac``): ``"up"`` (confirmed
    serving), ``"down"`` (confirmed not serving), or ``"unknown"`` (the probe
    itself failed — binary missing, timeout, unparseable output). Callers
    must not collapse ``"unknown"`` into either confirmed state. ``health()``
    and the probes it calls never raise."""

    state: str   # "up" | "down" | "unknown"  (F16 tri-state)
    detail: str  # human-readable ("serve not live", "cloudflared not found")


class TunnelProvider(Protocol):
    """A pluggable remote-access tunnel (tailscale serve, cloudflared, …).

    Mirrors the adapter tri-state discipline used elsewhere in this module:
    lifecycle verbs (``start``/``stop``) report ``(ok, message)`` rather than
    raising, and ``health()`` is F16 tri-state via ``TunnelHealth``.
    """

    def name(self) -> str: ...
    def available(self) -> bool: ...
    def start(self, port: int) -> tuple[bool, str]: ...
    def stop(self) -> tuple[bool, str]: ...
    def health(self) -> TunnelHealth: ...
    def advertise_url(self) -> str | None: ...
    def setup_hint(self) -> str | None: ...


class TranscriptProbe(NamedTuple):
    """What a TranscriptSource learned about one session's transcript.

    ``exists`` is TRI-STATE (F16): True (found), False (CONFIRMED absent —
    the projects dir was readable and no file matched), or None (could not
    determine: unreadable dir, IO error). The distinction is load-bearing:
    the reviver's unresumable pre-flight destroys revival data on False and
    must never do so on None. ``mtime`` is the file's st_mtime when
    ``exists`` is True, else None.
    """

    exists: bool | None
    mtime: float | None


class TranscriptSource(Protocol):
    """Locates a session's Claude Code transcript and reports its state.

    The reviver uses this two ways (spec 2026-08-29 reviver hardening):
    a CONFIRMED-absent transcript means the conversation can never resume
    (pre-flight archives it ``unresumable`` instead of reviving), and an
    mtime that has not advanced past the revival stamp means the session
    is alive-but-frozen (strikes hold instead of resetting).
    """

    def probe(self, session_id: str) -> TranscriptProbe:
        """Never raises — failures degrade to ``TranscriptProbe(None, None)``."""
        ...

    def last_turn(self, session_id: str) -> float | None:
        """Epoch seconds of the newest real turn (a user prompt or assistant
        record), or None when there is none or it can't be read (#167)."""
        ...


class ChatMark(NamedTuple):
    """A place in one session's transcript: a byte ``offset`` on a line
    boundary, and a ``guard`` that identifies the bytes just before it.

    The guard is what makes a mark safe to hand back later: a transcript
    that was replaced, truncated or belongs to another session no longer
    produces the same guard at that offset, and the source then starts over
    from the tail instead of reading from the middle of some other line.
    """

    offset: int
    guard: str


class ChatRead(NamedTuple):
    """One page of a conversation, as a ChatSource read it.

    ``state`` is TRI-STATE about the transcript itself: ``"ok"`` (read),
    ``"missing"`` (CONFIRMED absent: the projects directory is readable and
    holds no file for this session) or ``"unknown"`` (could not tell).
    ``messages`` is oldest first and empty unless ``state`` is ``"ok"``.

    ``newest`` is where a later read continues FORWARD (set on a tail or a
    forward page); ``oldest`` is where one continues BACKWARD (set on a
    tail or a backward page, None once the start of the file was reached).
    ``more``: a forward page stopped at its cap with complete lines still
    unread. ``reset``: a mark was given and did not fit the file, so this
    is a fresh tail page and whatever the caller holds should be dropped.
    """

    state: str
    messages: tuple[Mapping[str, Any], ...] = ()
    newest: ChatMark | None = None
    oldest: ChatMark | None = None
    more: bool = False
    reset: bool = False


class ChatSource(Protocol):
    """Reads a session's transcript as chat messages, a page at a time (the
    dashboard's Chat view). Never raises: failures are ``state="unknown"``."""

    def read(
        self,
        session_id: str,
        *,
        after: ChatMark | None,
        before: ChatMark | None,
        limit: int,
        message_cap: int,
        tool_cap: int,
    ) -> ChatRead:
        """With neither mark: the newest ``limit`` messages. ``after``: the
        messages written since that mark, oldest first, at most ``limit``.
        ``before``: the ``limit`` messages just before that mark. A mark
        that does not fit the file gives the tail page with ``reset``."""
        ...


class ExitLog(Protocol):
    """When the user last typed ``/exit`` in each conversation (#167).

    Read from Claude Code's own command history, which the shims never see,
    so a conversation ended in a tab crr doesn't track still counts.
    """

    def last_exits(self) -> Mapping[str, float]:
        """Session id -> epoch seconds of its newest ``/exit`` or ``/quit``.
        An unreadable log is empty: no claim of an exit."""
        ...


class DiagnosticsSource(Protocol):
    """Platform "why did it die" source (journald / log+pmset / winevent).

    Implemented by adapter *modules* (crr.adapters.diagnostics*), not
    classes. ``collect(config)`` returns
    ``(boots, prev_boot_errors, host_events, degraded)`` and degrades
    per-source rather than raising. ``config`` is typed ``Any`` here to
    avoid widening this module's imports; the real type passed at every
    call site is ``crr.core.config.Config``.
    """

    SOURCE_NAME: str

    def available(self) -> bool: ...

    def collect(self, config: Any) -> tuple[list, list, list, list]: ...


class AuthStatus(NamedTuple):
    """What an AuthStatusSource learned about Claude Code's login.

    ``logged_in`` is TRI-STATE (F16, same discipline as
    ``TranscriptProbe.exists`` and ``PowerSource.on_ac``): True (signed
    in), False (CONFIRMED signed out), or None (the probe itself failed —
    binary missing, timeout, unparseable output, a ``claude`` too old to
    have the subcommand). None must never be collapsed into either
    confident answer: ``crr.core.auth.resolve_auth_state`` leaves a None
    on whatever the credentials file said, and a None that became a False
    would put a "Login expired" badge on a healthy host.

    ``detail`` is human-readable provenance for `crr doctor` and the
    dashboard tooltip ("claude not found", "auth status timed out").
    """

    logged_in: bool | None
    detail: str


@runtime_checkable
class AuthStatusSource(Protocol):
    """Claude Code's OWN answer to "am I signed in?".

    The second auth source (spec 2026-09-17, keychain-blind reauth).
    ``crr.core.auth.auth_state`` parses ``.credentials.json`` and is the
    only source with expiry timestamps — but that file is absent on
    macOS (login Keychain), under a relocated ``$CLAUDE_CONFIG_DIR``, and
    behind an enterprise gateway, and on those hosts the file read can
    only ever say "unknown". This port asks the CLI instead. Coarser (no
    timestamps, so it can never justify an "expiring" warning) and
    authoritative about the one question that matters once the login is
    already gone.

    It sits on the dashboard poll path, so implementations must be
    bounded by a timeout and must never raise.
    """

    def available(self) -> bool:
        """Return True if the ``claude`` binary can be located."""
        ...

    def status(self) -> AuthStatus:
        """Never raises — failures degrade to ``AuthStatus(None, ...)``."""
        ...


class DirListing(NamedTuple):
    """What a DirectoryBrowser learned about one directory.

    ``state`` keeps the three outcomes apart (F16 discipline): ``"ok"``
    (``names`` holds its subdirectories), ``"missing"`` (nothing there, or
    not a directory) and ``"denied"`` (it exists but could not be read).
    ``names`` is empty unless ``state`` is ``"ok"``.
    """

    state: str  # "ok" | "missing" | "denied"
    names: tuple[str, ...]


class DirectoryBrowser(Protocol):
    """The filesystem read behind the dashboard's folder picker (the "New
    session" flow). Directories only: it exists to choose a working
    directory, never to open a file. Implementations never raise."""

    def is_dir(self, path: str) -> bool | None:
        """True (a directory), False (CONFIRMED not one, or absent), or
        None when that could not be determined. None must not be read as
        either answer: a session is started in this path."""
        ...

    def subdirs(self, path: str) -> DirListing:
        """The names of ``path``'s subdirectories, unsorted, hidden ones
        included. A symlink to a directory counts as one."""
        ...


class DirectoryMaker(Protocol):
    """The one filesystem write behind the folder picker: make a single new
    directory (the picker's "New folder"). Implementations never raise."""

    def make_dir(self, path: str) -> str:
        """Create exactly the directory ``path``: no missing parents, and
        never over something that is already there. Returns ``"created"``,
        ``"exists"`` (anything at all is at that path), ``"missing"`` (its
        parent is not a directory), ``"denied"`` (no permission) or
        ``"failed"`` (any other refusal by the OS). Only ``"created"`` means
        the directory is there because of this call."""
        ...


class CloneRun(NamedTuple):
    """What one ``GitCloner.clone`` call did.

    ``status`` is ``"cloned"`` (the repository is at the destination
    because of this call) or the reason it is not: ``"exists"`` (something
    was already at the destination; nothing was run), ``"missing"`` /
    ``"denied"`` (the destination could not be created), ``"no-git"``,
    ``"timeout"`` (stopped after the time allowed) or ``"failed"``.
    ``stderr_tail`` is the raw end of what git wrote, for the core to clean
    and bound. ``removed`` is False only when the folder this call created
    could not be taken away again after a failure.
    """

    status: str
    stderr_tail: bytes = b""
    removed: bool = True


class GitCloner(Protocol):
    """Runs one ``git clone`` for the folder picker. Implementations never
    raise, never prompt, and on any failure remove the destination folder
    if, and only if, this call created it."""

    def available(self) -> bool:
        """Is there a ``git`` to run?"""
        ...

    def clone(self, argv: Sequence[str], dest: str, *, timeout: float) -> CloneRun:
        """Create the directory ``dest`` (refusing if anything is there)
        and run ``argv`` (built by ``crr.core.clone.clone_argv``, which
        ends with ``dest``) for at most ``timeout`` seconds."""
        ...


class NotifyResult(NamedTuple):
    """What one ``Notifier.post`` did. ``kind`` is ``"sent"`` when ``ok``,
    else the reason as one word that is safe to log: ``"refused"`` (an
    address crr does not post to; nothing was sent), ``"timeout"``,
    ``"unreachable"`` (no connection), ``"tls"`` (the certificate was not
    accepted), ``"redirect"`` (the server answered with a redirect, which is
    never followed), ``"http-<status>"`` or ``"failed"``. Never the address,
    a header or anything the server said."""

    ok: bool
    kind: str


class Notifier(Protocol):
    """Sends one phone notification: a single HTTP ``POST`` of ``body`` with
    ``headers`` to ``url`` (built by ``crr.core.notify``). Implementations
    never raise, never follow a redirect (it would carry the token to
    another host), never retry, and give up after ``timeout`` seconds."""

    def post(self, url: str, body: bytes, headers: Mapping[str, str], *,
             timeout: float) -> NotifyResult:
        ...


class GitRun(NamedTuple):
    """How one read-only ``git`` command ended.

    ``status`` is ``"ok"`` (git exited 0, or was stopped because it had
    written more than the caller asked to keep: see ``truncated``),
    ``"failed"`` (git exited with an error), ``"timeout"`` (stopped after
    the time allowed) or ``"no-git"``. ``stdout`` is at most the bytes the
    caller asked for; ``truncated`` says git had more. ``stderr_tail`` is the
    raw end of what git wrote, for the core to clean and bound.
    """

    status: str
    stdout: bytes = b""
    stderr_tail: bytes = b""
    truncated: bool = False


class GitReader(Protocol):
    """Runs one read-only ``git`` command for the "what changed" view
    (``crr.core.changes``, which builds every argv and the environment).
    Implementations never raise, never prompt, give git no input and no
    terminal, and stop it and everything it started at the time limit or
    once it has written ``max_bytes``."""

    def run(self, argv: Sequence[str], *, timeout: float, max_bytes: int) -> GitRun:
        ...


class UploadRun(NamedTuple):
    """How saving one uploaded file ended.

    ``status`` is ``"saved"`` (``name`` is the file that was created, one of
    the names offered), ``"no-folder"`` (the session's folder is not
    there), ``"not-a-folder"`` (it is not a directory), ``"blocked"`` (the
    uploads directory exists as a symlink or as something that is not a
    directory), ``"denied"``, ``"full"`` (no space left), ``"taken"`` (every
    name offered already exists), ``"unsupported"`` (this platform cannot
    open a file relative to a directory handle) or ``"failed"``.
    """

    status: str
    name: str | None = None


class UploadSaver(Protocol):
    """Writes one uploaded file into a session folder's uploads directory
    (``crr.core.upload``, which chooses the folder and cleans the names).
    Implementations never raise, never overwrite, never follow a symlink
    at the uploads directory or at the file, and leave no partial file."""

    def save(self, folder: str, uploads_dir: str, names: Iterable[str],
             data: bytes) -> UploadRun:
        """Create ``uploads_dir`` inside ``folder`` if it is absent and
        write ``data`` to the first of ``names`` that does not exist."""
        ...


class FolderTrust(Protocol):
    """Has Claude Code's folder-trust dialog been accepted for a directory?

    Claude Code shows that dialog first in an interactive session started
    in a folder it has not been trusted in. A session crr starts unattended
    has nobody at the pane to answer it, so the picker says so beforehand.
    """

    def trusted(self, path: str) -> bool | None:
        """True (Claude Code's record covers this folder: its git
        repository root is accepted, or, outside a repository, the folder
        itself), False (the record is readable and does not cover it — a
        git repository is never covered by a trusted folder above it), or
        None (crr cannot tell: the record is unreadable, or outside a
        repository only a parent is accepted). Never raises."""
        ...


@runtime_checkable
class PowerSource(Protocol):
    """Is this machine on mains power?

    Tri-state ON PURPOSE. A machine with no battery device is a desktop —
    that is a known ``True``, not an unknown. ``None`` means the probe
    failed, and per the spine principle that must never be turned into
    either answer by a consumer.
    """

    def on_ac(self) -> bool | None: ...


@runtime_checkable
class PowerHolder(Protocol):
    """Keep the machine awake / un-restartable while held.

    Implementations hold via a CHILD PROCESS whose lifetime is the hold,
    so the hold cannot outlive crr. Same reasoning as
    ``crr.adapters.locking``: crr's whole purpose is surviving processes
    that die badly, and a hold that leaks would block restarts with
    nothing left running to explain why.
    """

    def capabilities(self) -> frozenset[str]:
        """Which of {"sleep", "shutdown"} this platform can actually do."""

    def hold(self, want: frozenset[str], reason: str) -> None:
        """Start (or update) the hold. Idempotent for an unchanged want."""

    def release(self) -> None:
        """Drop the hold. Safe to call when nothing is held."""

    def held(self) -> frozenset[str]:
        """What is currently held."""

    # OPTIONAL, and deliberately not declared as a method here:
    #
    #     def withheld(self) -> str | None
    #
    # "why part of the last request was dropped by THIS HOST's
    # configuration" -- distinct from `capabilities()`, which is what the
    # PLATFORM can do. Only `LinuxPowerHolder` has an answer (the
    # `LidSwitchIgnoreInhibited=no` case, and the unreadable-logind-config
    # case); the Mac and Windows holders have none, and inventing an
    # always-None one for them would be a claim, not an implementation.
    #
    # It is not declared because this Protocol is STRUCTURAL -- nothing
    # subclasses it, so a default body here would never run for the
    # holders that lack the method, and declaring it would make them
    # non-conforming for a method they have nothing to say through.
    # `crr.cli._holder_withheld` is the one reader, and it uses `getattr`.
