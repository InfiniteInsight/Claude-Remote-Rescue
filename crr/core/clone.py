"""Clone a repository into a new folder — the picker's "Clone".

A request names a parent folder, a repository address and, optionally, a
name for the new folder. Everything the request can influence is decided in
this module, before a process exists:

- ``clean_url``   which addresses are a remote repository at all
- ``clean_name``  (new_session) what the new folder may be called
- ``clone_argv``  the one ``git`` command line, fixed apart from the
                  address and the destination
- ``clone_env``   the environment it runs in

The ``GitCloner`` port runs that argv; this module never starts a process
and never touches the filesystem.

Why an allowlist and not "whatever git accepts": ``git clone`` treats its
argument as far more than a URL. ``ext::<command>`` runs a program,
``file://`` and a bare path read the host's own disk, a word that starts
with ``-`` is an option (``--upload-pack=<command>`` runs a program), and a
host that starts with ``-`` has been an ``ssh`` option before
(``-oProxyCommand=``). So an address is accepted only when it IS one of
three shapes, character by character, and is then passed on unchanged:

    https://host[:port]/path
    ssh://[user@]host[:port]/path
    user@host:path                    (the scp-like form ``git@host:a/b``)

Three independent layers hold the same line, so one mistake is not enough:
the allowlist here, ``--`` before the address in the argv, and git's own
protocol policy pinned to https and ssh both by ``-c protocol.*`` and by
``GIT_ALLOW_PROTOCOL`` (an inherited ``GIT_ALLOW_PROTOCOL`` would otherwise
override the ``-c`` settings).
"""

from __future__ import annotations

import posixpath
import re
import unicodedata
from typing import Any, Mapping, NamedTuple

from crr.core.new_session import (
    FolderNameError,
    PathError,
    _PATH_MAX,
    checked_parent,
    clean_name,
)
from crr.core.ports import DirectoryBrowser, GitCloner

# Longer than any real repository address; short enough that the whole
# command line stays far below the OS limit.
_URL_MAX = 2048

# One DNS name or IPv4 address: starts and ends with a letter or digit, so
# it can never begin with "-" (an ssh option) or be empty. No brackets (no
# IPv6 literal: "::" is also how a transport helper is named).
_HOST = r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?"
# A login name. Never begins with "-".
_USER = r"[A-Za-z0-9_][A-Za-z0-9._-]{0,63}"
_PORT = r"[0-9]{1,5}"
# The repository path: letters, digits and "._~+-" between slashes. No
# "%" (an encoded newline is still a newline to whatever decodes it), no
# "?", "#", "@", ":" or quote, and it cannot begin with "-" or "/".
_PATH = r"[A-Za-z0-9._~][A-Za-z0-9._~+/-]*"

_FORMS = (
    re.compile(rf"https://(?P<host>{_HOST})(?::(?P<port>{_PORT}))?/(?P<path>{_PATH})"),
    re.compile(rf"ssh://(?:{_USER}@)?(?P<host>{_HOST})(?::(?P<port>{_PORT}))?/(?P<path>{_PATH})"),
    # scp-like. The user is required: without it "word:path" is also how a
    # transport helper or a drive letter looks.
    re.compile(rf"{_USER}@(?P<host>{_HOST}):/?(?P<path>{_PATH})"),
)

_ALLOWED = ("only addresses like https://host/path, ssh://user@host/path "
            "and user@host:path can be cloned")


class CloneError(ValueError):
    """An address crr will not hand to git. The message is safe to show and
    never repeats the address."""


def clean_url(url: Any) -> str:
    """``url`` unchanged, or ``CloneError``.

    Never repaired: an address with a space at the end is refused, not
    trimmed, so what was checked is exactly what git is given.
    """
    if not isinstance(url, str) or not url.strip():
        raise CloneError("give the address of the repository to clone")
    if len(url) > _URL_MAX:
        raise CloneError("that address is too long")
    # Printable ASCII only: no space, no control character, no NUL, nothing
    # that can be displayed as something other than what it is.
    if any(not ("!" <= ch <= "~") for ch in url):
        raise CloneError("the address has a space, a line break or a character "
                         "that is not plain ASCII")
    if url.startswith("-"):
        raise CloneError(_ALLOWED)
    if "::" in url:
        # <transport>::<address> names a helper program (ext::, fd::).
        raise CloneError(_ALLOWED)
    for form in _FORMS:
        match = form.fullmatch(url)
        if match is not None:
            break
    else:
        raise CloneError(_ALLOWED)
    port = match.group("port") if "port" in match.re.groupindex else None
    if port is not None and not (1 <= int(port) <= 65535):
        raise CloneError("the port in that address is not a port number")
    segments = match.group("path").rstrip("/").split("/")
    if any(seg in ("", ".", "..") for seg in segments):
        raise CloneError("the path in that address is not a repository path")
    return url


def default_name(url: str) -> str:
    """The folder ``git clone`` itself would pick for a CLEAN ``url``: the
    last part of its path without a trailing ``.git``. May be empty or
    unusable; the caller passes it through ``clean_name`` like any other."""
    tail = url.rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1]
    if tail.endswith(".git"):
        tail = tail[:-len(".git")]
    return tail


def clone_argv(url: str, dest: str) -> list[str]:
    """The command line for one clone. Fixed apart from its last two words.

    - ``protocol.allow=never`` and then https and ssh alone switched on:
      every other transport is refused by git itself, including the ones a
      server could redirect to. ``ext`` and ``file`` are named as well so
      the two that matter most do not depend on the default.
    - ``--no-recurse-submodules``: only the repository that was asked for
      is fetched; a ``.gitmodules`` in it cannot name more addresses.
    - ``--``: nothing after it is an option, whatever it looks like.
    - ``dest`` is absolute, so it cannot look like an option either.
    """
    if not isinstance(dest, str) or not dest.startswith("/"):
        raise ValueError("the clone destination must be an absolute path")
    return [
        "git",
        "-c", "protocol.allow=never",
        "-c", "protocol.https.allow=always",
        "-c", "protocol.ssh.allow=always",
        "-c", "protocol.ext.allow=never",
        "-c", "protocol.file.allow=never",
        "clone", "--quiet", "--no-recurse-submodules",
        "--", url, dest,
    ]


# Variables that point git at some OTHER repository. Set by a hook or a
# wrapper the service may have been started from; a clone must not inherit
# them.
_ENV_DROP = frozenset({
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_NAMESPACE",
    "SSH_ASKPASS",
})

_ENV_SET = {
    # Nobody is at a terminal: a question about a username, a password or a
    # host key must fail at once, not wait for the timeout.
    "GIT_TERMINAL_PROMPT": "0",
    # Set AND empty: git runs no askpass program (unset, it would fall back
    # to core.askPass and then SSH_ASKPASS, and could open a dialog on the
    # host's desktop).
    "GIT_ASKPASS": "",
    "SSH_ASKPASS_REQUIRE": "never",
    "GCM_INTERACTIVE": "never",
    # The protocol policy again. This variable outranks every
    # protocol.*.allow setting, the -c ones included, so it is set here
    # rather than left to whatever the service inherited.
    "GIT_ALLOW_PROTOCOL": "https:ssh",
}


def clone_env(environ: Mapping[str, str]) -> dict[str, str]:
    """The environment for the clone: ``environ`` (the user's proxy, CA
    bundle, ssh command and credential helpers keep working) without the
    variables in ``_ENV_DROP`` and with ``_ENV_SET`` forced."""
    env = {k: v for k, v in environ.items() if k not in _ENV_DROP}
    env.update(_ENV_SET)
    return env


def error_tail(stderr: bytes, max_chars: int) -> str:
    """The end of what git wrote, as one plain line of at most
    ``max_chars`` characters.

    A server chooses part of this text (``remote: ...``), so it is treated
    as hostile: line breaks and tabs become spaces, every other control or
    invisible formatting character (escape sequences, NUL, bidirectional
    overrides) is dropped, and bytes that are not UTF-8 become U+FFFD.
    """
    if max_chars <= 0 or not stderr:
        return ""
    out = []
    for ch in stderr.decode("utf-8", "replace"):
        category = unicodedata.category(ch)
        if ch in "\t\n\r" or category in ("Zl", "Zp", "Zs"):
            out.append(" ")
        elif category[0] == "C":          # Cc, Cf, Co, Cs, Cn
            continue
        else:
            out.append(ch)
    text = " ".join("".join(out).split())
    return text[-max_chars:].lstrip()


class CloneResult(NamedTuple):
    ok: bool
    message: str
    path: str | None = None


def clone(browser: DirectoryBrowser, cloner: GitCloner, *, parent: Any, url: Any,
          name: Any, timeout_seconds: float, error_chars: int) -> CloneResult:
    """Clone ``url`` into a new folder directly inside ``parent``.

    The folder is ``name``, or the repository's own name when ``name`` is
    None or blank. Refused before anything runs: an address ``clean_url``
    rejects, a name ``clean_name`` rejects, a ``parent`` that is not a
    confirmed directory ("could not tell" refuses), a path that is too
    long. The cloner refuses a destination that already exists and removes
    what it created if the clone does not finish.

    ``path`` is set only when the repository is there because of this call.
    """
    try:
        address = clean_url(url)
    except CloneError as exc:
        return CloneResult(False, f"clone: {exc}")
    wanted = default_name(address) if name is None or name == "" else name
    try:
        component = clean_name(wanted)
    except FolderNameError as exc:
        if name is None or name == "":
            return CloneResult(False, "clone: that address does not give a usable "
                                      "folder name; give the new folder a name")
        return CloneResult(False, f"clone: {exc}")
    try:
        folder = checked_parent(browser, parent, "clone")
    except PathError as exc:
        return CloneResult(False, str(exc))
    dest = posixpath.join(folder, component)
    if len(dest) > _PATH_MAX:
        return CloneResult(False, "clone: that path is too long")

    run = cloner.clone(clone_argv(address, dest), dest, timeout=timeout_seconds)
    if run.status == "cloned":
        return CloneResult(True, f"cloned into {dest}", dest)
    leftover = "" if run.removed else f". A partial folder was left at {dest}"
    if run.status == "timeout":
        return CloneResult(
            False,
            f"clone: stopped after {timeout_seconds:g} seconds "
            f"(new_session_clone_timeout_seconds){leftover}")
    reason = {
        "exists": f"{dest} already exists",
        "missing": f"{folder} is no longer a directory",
        "denied": f"no permission to create a folder in {folder}",
        "no-git": "git is not installed where the dashboard runs",
    }.get(run.status)
    if reason is not None:
        return CloneResult(False, f"clone: {reason}")
    # "failed", and anything this build does not know: never a success.
    tail = error_tail(run.stderr_tail, error_chars)
    return CloneResult(
        False, "clone: git could not clone it" + leftover + (f": {tail}" if tail else ""))
