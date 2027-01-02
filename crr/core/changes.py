"""Changes — what git says has changed in a session's folder. Read-only.

A session's folder comes from crr's journal, by pid; nothing a client sends
names a path. The folder itself is NOT something crr controls: it can be a
repository somebody else prepared, and a repository's own configuration can
name programs that git starts while it answers ``status`` and ``diff``.
Everything that keeps that from happening is decided in this module, before
a process exists:

- ``base_argv``   the words every command starts with: the folder, no
                  pager, no optional locks, and ``-c`` settings that win
                  over whatever the repository's configuration says
- ``filter_overrides``  one more set of ``-c`` words per clean/smudge/
                  process filter the configuration names (found with
                  ``git config --list``, which runs nothing)
- ``git_env``     the environment: no inherited ``GIT_*`` at all, no
                  transport allowed, nothing that can ask a question
- ``read``        the order of the commands and what each answer means

The ``GitReader`` port runs those argvs; this module never starts a process
and never touches the filesystem.

What a repository's configuration (or its ``.git`` directory) could start,
and what stops each one. Every line has a test against a real repository
that plants the command (tests/test_changes_git.py):

    core.fsmonitor               -c core.fsmonitor=false
    core.pager / pager.<cmd>     --no-pager, -c core.pager=cat, no terminal
    diff.external,               --no-ext-diff
      diff.<driver>.command
    diff.<driver>.textconv       --no-textconv
    filter.<x>.clean|smudge|     -c filter.<x>.clean= (and smudge, process,
      process                      required=false) for every <x> listed
    hooks (post-index-change)    --no-optional-locks (no index write), and
                                   -c core.hooksPath=/dev/null
    a submodule's own config     --ignore-submodules=all (git never enters one)
    a promisor remote's          GIT_ALLOW_PROTOCOL= (no transport at all),
      transport / uploadpack       GIT_NO_LAZY_FETCH=1, -c protocol.allow=never
    core.worktree pointing       refused: the work tree git reports must be
      outside the folder           where the repository was found

Pure core: the journal, the directory check, git and the clock are passed
in.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Callable, Mapping, NamedTuple, Sequence

from crr.core import contracts
from crr.core.clone import error_tail
from crr.core.journal import JournalStore
from crr.core.ports import DirectoryBrowser, GitReader, GitRun

# View states (contracts.CHANGES_STATES).
OK = "ok"                    # a git work tree, and git answered
NOT_A_REPO = "not-a-repo"    # git confirms the folder is not in a work tree
NO_GIT = "no-git"            # there is no git where the dashboard runs
GONE = "gone"                # no journal entry, or the folder is confirmed absent
UNKNOWN = "unknown"          # the journal, the folder or git could not say

# How much of git's own error line is shown with an `unknown`. A repository
# chooses part of that text (a path, a config value), so it is kept short
# and cleaned (clone.error_tail).
_REASON_MAX_CHARS = 300
# A filter name crr will put on a command line: printable, no "=" (git
# splits a `-c name=value` at the first "="), and short. A name outside
# this is not guessed at: the view answers `unknown`.
_FILTER_NAME_MAX = 200
_FILTERS_MAX = 64
# One status record is a fixed-width prefix plus at most two paths.
_STATUS_RECORD_MAX = 2 * 4096 + 256

# On every command, before the subcommand. A `-c` setting outranks every
# configuration file, so none of these can be undone by the repository.
_FIXED_OPTIONS = (
    # Never a pager, whatever core.pager or pager.<cmd> say. (git starts
    # one only on a terminal, and the adapter gives it none: three layers.)
    "--no-pager",
    # Do not take the index lock to write back a refreshed index. A read
    # must not change the repository, and the write is also what runs the
    # post-index-change hook.
    "--no-optional-locks",
    "-c", "core.pager=cat",
    # core.fsmonitor names a program git runs to ask what changed.
    "-c", "core.fsmonitor=false",
    # No hook directory at all: not .git/hooks, not a configured one.
    "-c", "core.hooksPath=/dev/null",
    # No transport, for a repository that claims to be a partial clone
    # (see _ENV_SET, which says the same thing in the way that outranks
    # protocol.<name>.allow).
    "-c", "protocol.allow=never",
    # Submodules: never entered (each has its own configuration).
    "-c", "diff.ignoreSubmodules=all",
    "-c", "status.submoduleSummary=false",
    "-c", "submodule.recurse=false",
    # File names as they are, not as octal escapes.
    "-c", "core.quotePath=false",
)

_STATUS_WORDS = (
    "status", "--porcelain=v2", "--branch", "-z",
    # An all-new folder is one line, and no file in it is opened.
    "--untracked-files=normal",
    "--ignore-submodules=all",
)

# `--no-ext-diff`: diff.external and a diff driver's `command` are not run.
# `--no-textconv`: a diff driver's `textconv` is not run.
# No `--binary` and no `--text`: a binary file is named, not dumped.
# The prefixes and the context are pinned so the output does not depend on
# diff.noprefix, diff.mnemonicPrefix or diff.context.
_DIFF_WORDS = (
    "diff", "--no-ext-diff", "--no-textconv", "--no-color",
    "--ignore-submodules=all", "--src-prefix=a/", "--dst-prefix=b/", "--unified=3",
)


def base_argv(folder: str, filters: Sequence[str] = ()) -> list[str]:
    """The start of every command: ``git`` pointed at ``folder`` with the
    fixed options, then the overrides for the named filter drivers."""
    if not isinstance(folder, str) or not folder.startswith("/"):
        raise ValueError("the folder must be an absolute path")
    return ["git", "-C", folder, *_FIXED_OPTIONS, *filter_overrides(filters)]


def filter_overrides(names: Sequence[str]) -> list[str]:
    """The ``-c`` words that switch the named filter drivers off.

    git runs a driver's ``clean`` (and ``process``) command on a changed
    file to compare it with the index, during ``status`` and ``diff``
    alike. An empty command is "no command", and ``required=false`` keeps
    git from treating the missing filter as a failed one. The names come
    from ``filter_names``; there is no way to say "every filter" to git.
    """
    words: list[str] = []
    for name in names:
        for key, value in (("clean", ""), ("smudge", ""), ("process", ""),
                           ("required", "false")):
            words += ["-c", f"filter.{name}.{key}={value}"]
    return words


def filter_names(listing: bytes) -> list[str] | None:
    """The filter drivers named in ``git config --list --name-only -z``
    output, or None when one of them cannot be put on a command line (or
    there are too many): the caller must then not run status or diff."""
    names: list[str] = []
    for raw in listing.split(b"\0"):
        key = raw.decode("utf-8", "replace")
        if not key.lower().startswith("filter."):
            continue
        middle = key[len("filter."):].rpartition(".")[0]
        if not middle:
            continue                      # `filter.clean`: no driver name
        if middle in names:
            continue
        if (len(middle) > _FILTER_NAME_MAX or "=" in middle
                or any(unicodedata.category(ch)[0] == "C" for ch in middle)
                or "\ufffd" in middle):
            return None
        names.append(middle)
        if len(names) > _FILTERS_MAX:
            return None
    return names


# The only inherited GIT_* variables that are kept: where the USER's own
# configuration is. Everything else that starts with GIT_ is dropped, named
# or not: GIT_DIR and GIT_WORK_TREE point git at another repository,
# GIT_EXTERNAL_DIFF and GIT_PAGER name programs, GIT_CONFIG_COUNT /
# GIT_CONFIG_KEY_<n> / GIT_CONFIG_PARAMETERS carry settings, GIT_TRACE
# writes files. A list of the dangerous ones would be one short.
_ENV_KEEP_GIT = frozenset({"GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM"})
_ENV_DROP = frozenset({"PAGER", "LANGUAGE", "LC_MESSAGES", "SSH_ASKPASS"})

_ENV_SET = {
    # Nobody is at a terminal, and nothing here should ever need to ask.
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_ASKPASS": "",
    "SSH_ASKPASS_REQUIRE": "never",
    "GIT_PAGER": "cat",
    # --no-optional-locks again, for any git that git itself starts.
    "GIT_OPTIONAL_LOCKS": "0",
    # A repository can claim to be a partial clone; git then FETCHES a
    # missing file's content from its "promisor" remote in the middle of a
    # diff, and a remote can be `ext::<program>` or carry an `uploadpack`
    # command. Set and empty, this allows no transport at all, and it
    # outranks every protocol.<name>.allow setting the repository has.
    "GIT_ALLOW_PROTOCOL": "",
    # The same, said the newer way (git 2.45 and later).
    "GIT_NO_LAZY_FETCH": "1",
    # git's messages in English: "not a git repository" is read below.
    "LC_ALL": "C",
}


def git_env(environ: Mapping[str, str]) -> dict[str, str]:
    """The environment for a read: ``environ`` without any ``GIT_*``
    variable except the three in ``_ENV_KEEP_GIT``, without ``_ENV_DROP``,
    and with ``_ENV_SET`` forced."""
    env = {k: v for k, v in environ.items()
           if k not in _ENV_DROP and (not k.startswith("GIT_") or k in _ENV_KEEP_GIT)}
    env.update(_ENV_SET)
    return env


def _printable(text: str) -> str:
    """``text`` with nothing in it that can move a cursor or hide: a
    carriage return is dropped (a CRLF file reads the same without it) and
    every other control character but newline and tab becomes U+FFFD."""
    out = []
    for ch in text:
        if ch in "\n\t":
            out.append(ch)
        elif ch == "\r":
            continue
        elif unicodedata.category(ch) in ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"):
            out.append("\ufffd")
        else:
            out.append(ch)
    return "".join(out)


def _one_line(text: str) -> str:
    """A path or a name for display: ``_printable``, and no line break."""
    return _printable(text).replace("\n", "\ufffd")


def _reason(run: GitRun) -> str:
    """Git's own reason for a failure, as one short clean line: its first
    ``fatal:`` or ``error:`` line when there is one (the lines after it are
    advice), otherwise the end of what it wrote."""
    text = run.stderr_tail.decode("utf-8", "replace")
    for line in text.splitlines():
        if line.startswith(("fatal:", "error:")):
            return error_tail(line.encode("utf-8"), _REASON_MAX_CHARS)
    return error_tail(run.stderr_tail, _REASON_MAX_CHARS)


class ChangedFile(NamedTuple):
    path: str
    orig_path: str | None
    staged: str | None
    unstaged: str | None


class StatusRead(NamedTuple):
    branch: str | None
    head: str | None
    files: list[ChangedFile]
    truncated: bool


class StatusError(ValueError):
    """``git status`` output that is not the porcelain v2 format."""


_CODE_WORDS = {
    "M": "modified", "T": "type-changed", "A": "added", "D": "deleted",
    "R": "renamed", "C": "copied", "U": "conflicted",
}
_OID_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def _code(ch: str) -> str | None:
    if ch == ".":
        return None
    try:
        return _CODE_WORDS[ch]
    except KeyError:
        raise StatusError(f"unknown status letter {ch!r}") from None


def parse_status(raw: bytes, *, max_files: int, cut: bool = False) -> StatusRead:
    """Read ``git status --porcelain=v2 --branch -z``.

    At most ``max_files`` files are returned, in git's order; ``truncated``
    says there were more. ``cut`` says ``raw`` itself was cut short, so its
    last record is dropped as incomplete. Raises ``StatusError`` for
    anything that is not this format: a record crr cannot read is never
    turned into a guess.
    """
    records = raw.split(b"\0")
    last = records.pop()                  # a whole listing ends with NUL
    if last and not cut:
        raise StatusError("the listing does not end where a record ends")
    branch = head = None
    files: list[ChangedFile] = []
    truncated = cut
    i = 0
    while i < len(records):
        record = records[i].decode("utf-8", "replace")
        i += 1
        kind = record[:2]
        if kind == "# ":
            name, _, value = record[2:].partition(" ")
            if name == "branch.head":
                branch = None if value == "(detached)" else _printable(value)
            elif name == "branch.oid":
                head = value if _OID_RE.fullmatch(value) else None
            continue
        if len(files) >= max_files:
            truncated = True
            break
        orig = None
        if kind in ("1 ", "2 "):
            parts = record.split(" ", 9 if kind == "2 " else 8)
            if len(parts) != (10 if kind == "2 " else 9) or len(parts[1]) != 2:
                raise StatusError("a changed-file record is not in the expected form")
            staged, unstaged = _code(parts[1][0]), _code(parts[1][1])
            path = parts[-1]
            if kind == "2 ":
                if i >= len(records):
                    if cut:
                        break
                    raise StatusError("a rename record has no original path")
                orig = records[i].decode("utf-8", "replace")
                i += 1
        elif kind == "u ":
            parts = record.split(" ", 10)
            if len(parts) != 11:
                raise StatusError("an unmerged record is not in the expected form")
            staged = unstaged = "conflicted"
            path = parts[-1]
        elif kind == "? ":
            staged, unstaged, path = None, "untracked", record[2:]
        elif kind == "! ":
            continue                      # ignored files are not asked for
        else:
            raise StatusError("a status record is not in the expected form")
        if not path or (staged is None and unstaged is None):
            raise StatusError("a status record names no change")
        files.append(ChangedFile(_one_line(path), None if orig is None else _one_line(orig),
                                 staged, unstaged))
    return StatusRead(branch, head, files, truncated)


def _cut_diff(raw: bytes, limit: int, cut: bool = False) -> tuple[str, bool]:
    """``raw`` as text, at most ``limit`` bytes of it, cut at a line end.
    ``cut`` says ``raw`` was already cut short wherever it happened to be."""
    if len(raw) <= limit and not cut:
        return _printable(raw.decode("utf-8", "replace")), False
    kept = raw[:max(0, limit)]
    newline = kept.rfind(b"\n")
    if newline >= 0:
        kept = kept[:newline + 1]
    return _printable(kept.decode("utf-8", "replace")), True


def share_budget(first: int, second: int, budget: int) -> tuple[int, int]:
    """How many bytes each of two diffs may keep out of ``budget``.

    Both whole when they fit. Otherwise each is owed half, and the room one
    of them leaves unused goes to the other, so a small diff is never cut
    to make room for a large one.
    """
    if first + second <= budget:
        return first, second
    half = budget // 2
    if first <= half:
        return first, budget - first
    if second <= half:
        return budget - second, second
    return budget - half, half


def _payload(pid: int, state: str, detail: str, *, folder: str | None = None,
             root: str | None = None, status: StatusRead | None = None,
             unstaged: tuple[str, bool] = ("", False),
             staged: tuple[str, bool] = ("", False)) -> dict[str, Any]:
    payload = {
        "contract": contracts.CHANGES_CONTRACT_VERSION,
        "pid": pid,
        "state": state,
        "detail": detail,
        "folder": folder,
        "root": root,
        "branch": status.branch if status else None,
        "head": status.head if status else None,
        "files": [f._asdict() for f in status.files] if status else [],
        "files_truncated": status.truncated if status else False,
        "unstaged_diff": unstaged[0],
        "unstaged_truncated": unstaged[1],
        "staged_diff": staged[0],
        "staged_truncated": staged[1],
    }
    contracts.validate_changes_payload(payload)
    return payload


def read(
    store: JournalStore,
    browser: DirectoryBrowser,
    git: GitReader,
    pid: int,
    *,
    timeout_seconds: float,
    max_files: int,
    max_diff_bytes: int,
    clock: Callable[[], float],
) -> dict[str, Any]:
    """The ``/api/changes`` body for journal entry ``pid``.

    Always a payload, whatever the state: ``state`` and ``detail`` say why
    there is nothing to show when there is not. ``timeout_seconds`` is for
    the whole read, not for each command. Untracked files are listed by
    name; nothing here ever opens one.
    """
    try:
        entry = store.read(pid)
    except KeyError:
        return _payload(pid, GONE, f"session {pid} is no longer tracked")
    except (contracts.ContractError, OSError):
        return _payload(pid, UNKNOWN,
                        f"the journal entry for session {pid} could not be read")
    folder = entry.get("cwd")
    if not isinstance(folder, str) or not folder.startswith("/") or "\0" in folder:
        return _payload(pid, UNKNOWN, f"session {pid} records no usable folder")
    there = browser.is_dir(folder)
    if there is False:
        return _payload(pid, GONE, f"{folder} is no longer a directory", folder=folder)
    if there is None:
        return _payload(pid, UNKNOWN, f"cannot tell whether {folder} is a directory "
                                      "the dashboard can enter", folder=folder)

    deadline = clock() + timeout_seconds

    class _Stop(Exception):
        def __init__(self, state: str, detail: str) -> None:
            self.state, self.detail = state, detail

    def run(argv: list[str], max_bytes: int, doing: str) -> GitRun:
        left = deadline - clock()
        result = git.run(argv, timeout=left, max_bytes=max_bytes) if left > 0 \
            else GitRun("timeout")
        if result.status == "no-git":
            raise _Stop(NO_GIT, "git is not installed where the dashboard runs")
        if result.status == "timeout":
            raise _Stop(UNKNOWN, f"git did not finish {doing} within {timeout_seconds:g} "
                                 "seconds (session_changes_timeout_seconds)")
        if result.status != "ok" and result.status != "failed":
            raise _Stop(UNKNOWN, f"git could not be run for {doing}")
        return result

    def refused(result: GitRun, doing: str) -> _Stop:
        why = _reason(result)
        return _Stop(UNKNOWN, f"git refused {doing}" + (f": {why}" if why else ""))

    try:
        here = base_argv(folder)
        probe = run([*here, "rev-parse", "--is-inside-work-tree", "--absolute-git-dir"],
                    16384, "looking for a repository")
        if probe.status == "failed":
            if b"not a git repository" in probe.stderr_tail:
                raise _Stop(NOT_A_REPO, f"{folder} is not in a git repository")
            raise refused(probe, "to look at this folder")
        lines = probe.stdout.decode("utf-8", "replace").splitlines()
        if len(lines) != 2 or lines[0] not in ("true", "false"):
            raise _Stop(UNKNOWN, "git's answer about this folder could not be read")
        if lines[0] == "false":
            raise _Stop(NOT_A_REPO, f"{folder} is inside a git directory or a bare "
                                    "repository, not a work tree")
        git_dir = lines[1]

        top = run([*here, "rev-parse", "--show-toplevel", "--show-prefix"],
                  16384, "finding the top of the repository")
        if top.status == "failed":
            raise refused(top, "to say where the repository starts")
        lines = top.stdout.decode("utf-8", "replace").split("\n")
        if len(lines) != 3 or lines[2] != "" or not lines[0].startswith("/"):
            raise _Stop(UNKNOWN, "git's answer about the top of the repository "
                                 "could not be read")
        root, prefix = lines[0], lines[1]
        if prefix:
            # The folder is below the top git reports. That is the everyday
            # case of a session in a subfolder, and it is also what a
            # planted `core.worktree` looks like: a work tree set to some
            # directory ABOVE the repository, whose files a diff would then
            # show. They differ in where the repository is found from the
            # top: the same one, or not.
            above = run([*base_argv(root), "rev-parse", "--absolute-git-dir"],
                        16384, "checking the top of the repository")
            if above.status == "failed" \
                    or above.stdout.decode("utf-8", "replace").splitlines() != [git_dir]:
                raise _Stop(UNKNOWN, "this folder's git configuration places its work "
                                     f"tree at {_one_line(root)}, which is not "
                                     "where its repository is; crr does not read it")

        listing = run([*here, "config", "--list", "--includes", "--name-only", "-z"],
                      1024 * 1024, "reading the repository's configuration")
        if listing.status == "failed":
            raise refused(listing, "to list the repository's configuration")
        filters = None if listing.truncated else filter_names(listing.stdout)
        if filters is None:
            raise _Stop(UNKNOWN, "this repository's configuration names a content filter "
                                 "crr cannot switch off, so its changes were not read")
        guarded = base_argv(folder, filters)

        listed = run([*guarded, *_STATUS_WORDS],
                     max_files * _STATUS_RECORD_MAX + 4096, "listing what changed")
        if listed.status == "failed":
            raise refused(listed, "to list what changed")
        try:
            status = parse_status(listed.stdout, max_files=max_files, cut=listed.truncated)
        except StatusError:
            raise _Stop(UNKNOWN, "git's list of changes was not in the form crr "
                                 "reads") from None

        diffs = []
        for words, doing in (((*_DIFF_WORDS, "--"), "the unstaged changes"),
                             ((*_DIFF_WORDS, "--cached", "--"), "the staged changes")):
            diff = run([*guarded, *words], max_diff_bytes, f"comparing {doing}")
            if diff.status == "failed":
                raise refused(diff, f"to compare {doing}")
            diffs.append(diff)
    except _Stop as stop:
        return _payload(pid, stop.state, stop.detail, folder=folder)

    unstaged_raw, staged_raw = diffs
    keep_u, keep_s = share_budget(len(unstaged_raw.stdout), len(staged_raw.stdout),
                                  max_diff_bytes)
    return _payload(
        pid, OK, "", folder=folder, root=_one_line(root), status=status,
        unstaged=_cut_diff(unstaged_raw.stdout, keep_u, unstaged_raw.truncated),
        staged=_cut_diff(staged_raw.stdout, keep_s, staged_raw.truncated))


def render_text(payload: Mapping[str, Any]) -> str:
    """The same facts as the payload, as the lines ``crr changes`` prints."""
    lines = []
    if payload["state"] != OK:
        return f"{payload['state']}: {payload['detail']}"
    where = payload["branch"] or "(detached HEAD)"
    head = f" at {payload['head'][:12]}" if payload["head"] else " (no commits yet)"
    lines.append(f"{payload['root']}  on {where}{head}")
    files = payload["files"]
    if not files:
        lines.append("no changes")
    for f in files:
        name = f["path"] if not f["orig_path"] else f"{f['orig_path']} -> {f['path']}"
        lines.append(f"  {f['staged'] or '-':<12} {f['unstaged'] or '-':<12} {name}")
    if files:
        lines.insert(1, f"  {'staged':<12} {'unstaged':<12} file")
    if payload["files_truncated"]:
        lines.append("  ... more files changed than are listed "
                     "(session_changes_max_files)")
    for title, key in (("unstaged changes", "unstaged"), ("staged changes", "staged")):
        text = payload[f"{key}_diff"]
        if not text and not payload[f"{key}_truncated"]:
            continue
        lines.append("")
        lines.append(f"--- {title} ---")
        lines.append(text.rstrip("\n"))
        if payload[f"{key}_truncated"]:
            lines.append("... cut short (session_changes_max_diff_bytes)")
    return "\n".join(lines)
