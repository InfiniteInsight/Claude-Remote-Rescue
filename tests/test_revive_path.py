"""The PATH a revived session runs with (#189, #205) — the pure policy.

#189 made every revival run under the PATH the installed watchdog unit was
given, so the Linux `claude` the unit resolved wins over the Windows npm
shim that WSL's appended PATH would otherwise find (that shim exits at once:
on 2026-11-12 it killed every revived session). #205 gives revivals the rest
of the owner's interactive PATH back, captured from the shell that last
launched claude. These tests pin the rule that makes that safe: the unit's
PATH comes first, unchanged, and nothing appended can shadow its `claude`.
"""

import os
import shutil
import stat

import pytest

from crr.core import contracts
from crr.core import revive_path as rp


# --- what a capture keeps --------------------------------------------------

def test_dirs_from_path_env_keeps_absolute_dirs_in_order():
    assert rp.dirs_from_path_env("/home/u/.local/bin:/snap/bin:/usr/bin") == [
        "/home/u/.local/bin", "/snap/bin", "/usr/bin",
    ]


@pytest.mark.parametrize("raw, kept", [
    # An empty entry means the current directory to a PATH lookup.
    ("/usr/bin::/snap/bin", ["/usr/bin", "/snap/bin"]),
    (":/usr/bin:", ["/usr/bin"]),
    # Relative entries resolve against whatever cwd the pane starts in.
    (".:/usr/bin:bin:./node_modules/.bin", ["/usr/bin"]),
    # Duplicates: the first one wins, as it does in a lookup.
    ("/a:/b:/a:/b:/c", ["/a", "/b", "/c"]),
    # WSL's appended Windows dirs are absolute Linux paths and are kept.
    ("/usr/bin:/mnt/c/Program Files/Git/cmd", ["/usr/bin", "/mnt/c/Program Files/Git/cmd"]),
])
def test_dirs_from_path_env_drops_empty_relative_and_duplicate_entries(raw, kept):
    assert rp.dirs_from_path_env(raw) == kept


@pytest.mark.parametrize("raw", [None, "", ":", ".:bin", r"C:\Windows;C:\bin"])
def test_dirs_from_path_env_is_empty_when_nothing_usable(raw):
    assert rp.dirs_from_path_env(raw) == []


# --- composing the revive PATH ---------------------------------------------

UNIT = "/home/u/.venvs/crr/bin:/home/u/.local/bin:/usr/bin:/bin"


@pytest.mark.parametrize("captured", [None, []])
def test_compose_without_a_capture_is_the_unit_path(captured):
    assert rp.compose_revive_path(UNIT, captured) == UNIT


def test_compose_puts_the_unit_path_first_then_new_dirs_in_captured_order():
    captured = ["/home/u/.local/bin", "/home/u/.bun/bin", "/usr/bin",
                "/snap/bin", "/home/u/.deno/bin"]
    assert rp.compose_revive_path(UNIT, captured) == (
        UNIT + ":/home/u/.bun/bin:/snap/bin:/home/u/.deno/bin"
    )


def test_compose_leaves_the_unit_path_exactly_as_installed():
    # Even an odd unit PATH (a repeated dir) is the unit's business: the
    # resolver wrote it, and #189's guarantee is about that string.
    unit = "/svc/bin:/usr/bin:/svc/bin"
    composed = rp.compose_revive_path(unit, ["/snap/bin"])
    assert composed.startswith(unit + ":")
    assert composed == unit + ":/snap/bin"


def test_compose_adds_nothing_when_every_captured_dir_is_already_there():
    assert rp.compose_revive_path(UNIT, ["/usr/bin", "/bin"]) == UNIT


def test_compose_never_appends_an_empty_or_relative_entry():
    # compose is the last gate before the PATH reaches a pane, so it applies
    # the capture rules itself rather than trusting its caller.
    composed = rp.compose_revive_path(UNIT, ["", ".", "bin", "/snap/bin", "/snap/bin"])
    assert composed == UNIT + ":/snap/bin"


def test_compose_onto_an_empty_unit_path_adds_nothing():
    # No unit PATH means no resolved `claude` to keep first, so the capture
    # alone must not become the PATH.
    assert rp.compose_revive_path("", ["/snap/bin"]) == ""


# --- the #189 guarantee, checked by a real lookup ---------------------------

def _exe(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(path)


@pytest.mark.skipif(os.name != "posix", reason="POSIX PATH lookup (':' separator, exec bits)")
def test_no_captured_claude_can_shadow_the_units_claude(tmp_path):
    """The live failure, rebuilt: the interactive PATH puts a Windows npm
    `claude` shim (and another Linux copy) AHEAD of the one the unit
    resolved. The composed PATH must still run the unit's."""
    crr_dir = tmp_path / "venv" / "bin"
    unit_claude_dir = tmp_path / "home" / ".local" / "bin"
    system_dir = tmp_path / "usr" / "bin"
    windows_npm = tmp_path / "mnt" / "c" / "Users" / "u" / "AppData" / "Roaming" / "npm"
    npm_global = tmp_path / "home" / ".npm-global" / "bin"
    snap = tmp_path / "snap" / "bin"
    bun = tmp_path / "home" / ".bun" / "bin"

    _exe(crr_dir / "crr")
    unit_claude = _exe(unit_claude_dir / "claude")
    _exe(system_dir / "tmux")
    _exe(windows_npm / "claude")
    _exe(npm_global / "claude")
    gh = _exe(snap / "gh")
    bun_exe = _exe(bun / "bun")

    unit = ":".join(map(str, (crr_dir, unit_claude_dir, system_dir)))
    captured = [str(d) for d in (windows_npm, npm_global, unit_claude_dir, bun, system_dir, snap)]
    # The capture on its own runs the wrong claude: that is the hazard.
    assert shutil.which("claude", path=":".join(captured)) == str(windows_npm / "claude")

    composed = rp.compose_revive_path(unit, captured)

    assert composed.split(":")[:3] == unit.split(":")
    assert shutil.which("claude", path=composed) == unit_claude
    # ...and the point of #205: the owner's own tools are found again.
    assert shutil.which("gh", path=composed) == gh
    assert shutil.which("bun", path=composed) == bun_exe


@pytest.mark.skipif(os.name != "posix", reason="POSIX PATH lookup (':' separator, exec bits)")
def test_a_relative_captured_entry_cannot_bring_in_a_claude_from_the_cwd(tmp_path, monkeypatch):
    # A pane starts in the session's cwd; a "." or empty entry in the PATH
    # would make a `claude` there runnable. The capture rules drop them.
    unit_dir = tmp_path / "unit"
    _exe(unit_dir / "tmux")
    cwd = tmp_path / "project"
    _exe(cwd / "claude")
    monkeypatch.chdir(cwd)
    composed = rp.compose_revive_path(str(unit_dir), rp.dirs_from_path_env(".::bin"))
    assert composed == str(unit_dir)
    assert shutil.which("claude", path=composed) is None


# --- the stored shape: interactive_path.json --------------------------------

def test_store_version_is_declared_in_contracts():
    assert contracts.INTERACTIVE_PATH_STORE_VERSION == 1


def test_store_document_has_the_v1_shape():
    doc = rp.store_document(["/usr/bin", "/snap/bin"], "2026-12-04T10:00:00+00:00")
    assert doc == {
        "v": contracts.INTERACTIVE_PATH_STORE_VERSION,
        "path": ["/usr/bin", "/snap/bin"],
        "captured_at": "2026-12-04T10:00:00+00:00",
    }


def test_dirs_from_store_reads_a_v1_document():
    doc = rp.store_document(["/usr/bin", "/snap/bin"], "2026-12-04T10:00:00+00:00")
    assert rp.dirs_from_store(doc) == ["/usr/bin", "/snap/bin"]


@pytest.mark.parametrize("raw", [
    None,
    [],
    "/usr/bin:/snap/bin",
    {"v": 99, "path": ["/usr/bin"], "captured_at": "t"},       # from the future
    {"v": "1", "path": ["/usr/bin"], "captured_at": "t"},
    {"v": True, "path": ["/usr/bin"], "captured_at": "t"},
    {"v": 1, "captured_at": "t"},                                # no path
    {"v": 1, "path": "/usr/bin:/snap/bin", "captured_at": "t"},  # a string, not a list
    {"v": 1, "path": ["/usr/bin", 7], "captured_at": "t"},
    {"v": 1, "path": ["/usr/bin", "bin"], "captured_at": "t"},   # relative
    {"v": 1, "path": ["/usr/bin", ""], "captured_at": "t"},
    {"v": 1, "path": ["/usr/bin:."], "captured_at": "t"},        # smuggles "." in
    {"v": 1, "path": ["/usr/b\x00in"], "captured_at": "t"},      # would break exec
    {"v": 1, "path": ["/usr/bin"]},                              # no captured_at
    {"v": 1, "path": ["/usr/bin"], "captured_at": 1733306400},
])
def test_dirs_from_store_refuses_what_this_build_did_not_write(raw):
    # Refused whole, never half-read: a revival then runs on the unit's
    # PATH alone, exactly as before #205.
    assert rp.dirs_from_store(raw) is None


# --- the Scheduled Task watchdog's PATH: revive_task_path.json (#191) -------
# On WSL without systemd the watchdog is a Windows Scheduled Task running
# `wsl.exe -e crr revive`. It has no unit file to carry a PATH, so
# `crr schtasks --install` records one in the state dir.

def test_task_store_version_is_declared_in_contracts():
    assert contracts.REVIVE_TASK_PATH_STORE_VERSION == 1
    assert rp.TASK_FILENAME == "revive_task_path.json"


def test_task_store_document_has_the_v1_shape():
    doc = rp.task_store_document(["/home/u/.local/bin", "/usr/bin"], "2027-01-01T10:00:00+00:00")
    assert doc == {
        "v": contracts.REVIVE_TASK_PATH_STORE_VERSION,
        "path": ["/home/u/.local/bin", "/usr/bin"],
        "installed_at": "2027-01-01T10:00:00+00:00",
    }


def test_path_from_task_store_joins_a_v1_document():
    doc = rp.task_store_document(["/home/u/.local/bin", "/usr/bin"], "2027-01-01T10:00:00+00:00")
    assert rp.path_from_task_store(doc) == "/home/u/.local/bin:/usr/bin"


def test_path_from_task_store_keeps_a_dir_with_a_space():
    # The reason the PATH is not on the task's command line: a Windows dir
    # such as "/mnt/c/Program Files/x" would need quoting through schtasks.
    doc = rp.task_store_document(["/mnt/c/Program Files/Git/cmd", "/usr/bin"], "t")
    assert rp.path_from_task_store(doc) == "/mnt/c/Program Files/Git/cmd:/usr/bin"


@pytest.mark.parametrize("raw", [
    None,
    [],
    "/usr/bin",
    {"v": 99, "path": ["/usr/bin"], "installed_at": "t"},       # from the future
    {"v": "1", "path": ["/usr/bin"], "installed_at": "t"},
    {"v": True, "path": ["/usr/bin"], "installed_at": "t"},
    {"v": 1, "installed_at": "t"},                                # no path
    {"v": 1, "path": [], "installed_at": "t"},                    # an empty PATH finds nothing
    {"v": 1, "path": "/usr/bin:/bin", "installed_at": "t"},       # a string, not a list
    {"v": 1, "path": ["/usr/bin", 7], "installed_at": "t"},
    {"v": 1, "path": ["/usr/bin", "bin"], "installed_at": "t"},   # relative
    {"v": 1, "path": ["/usr/bin", ""], "installed_at": "t"},
    {"v": 1, "path": ["/usr/bin:."], "installed_at": "t"},        # smuggles "." in
    {"v": 1, "path": ["/usr/b\x00in"], "installed_at": "t"},      # would break exec
    {"v": 1, "path": ["/usr/bin"]},                               # no installed_at
    {"v": 1, "path": ["/usr/bin"], "installed_at": 1733306400},
])
def test_path_from_task_store_refuses_what_this_build_did_not_write(raw):
    # Refused whole: the revival then runs on its caller's PATH, exactly as
    # a task installed before #191 does.
    assert rp.path_from_task_store(raw) is None
