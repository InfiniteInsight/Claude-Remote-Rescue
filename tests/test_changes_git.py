"""The "what changed" view against the real ``git`` (core/changes through
adapters/git_changes).

Every repository here is made up, under ``tmp_path``, with no remote that
exists. The first group is the reason the module is written the way it is:
each test plants a command in a repository's OWN configuration (or its
``.git`` directory) that creates a marker file when git runs it, then reads
the view and asserts the marker is not there.

A plant that never fires proves nothing, so each of those tests first runs
an ordinary ``git status`` / ``git diff`` on a COPY of the planted
repository and requires the marker to appear there (``_assert_live``). If a
future git stops honouring one of these settings the control fails, not the
guard, and the test says which.
"""

import os
import shlex
import shutil
import subprocess
import sys

import pytest

from crr.adapters.dir_browser import OsDirectoryBrowser
from crr.adapters.git_changes import SubprocessGitReader
from crr.core import changes, contracts
from crr.core.journal import JournalStore, new_entry

pytestmark = [
    pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups"),
    pytest.mark.skipif(shutil.which("git") is None, reason="git not installed"),
]

_NOW = "2027-01-01T00:00:00+00:00"
_PID = 4242


@pytest.fixture(autouse=True)
def _own_git_world(tmp_path, monkeypatch):
    """No developer or system git configuration reaches these tests: the
    only settings in play are the ones a test plants."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in list(os.environ):
        if name.startswith("GIT_") and name not in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM"):
            monkeypatch.delenv(name)


def _git(repo, *args, check=True, **kw):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=fixture",
         "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false", *args],
        check=check, capture_output=True, **kw)


def _repo(tmp_path, name="made-up-repo", files=None):
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "fixture-branch")
    for rel, text in (files or {"a.txt": "one\n"}).items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "made-up first commit")
    return repo


def _marker(tmp_path, name):
    return tmp_path / f"marker-{name}"


def _touch(marker):
    return f"touch {shlex.quote(str(marker))}"


def _view(tmp_path, folder, **kw):
    store = JournalStore(tmp_path / "state")
    store.write(new_entry(pid=_PID, cwd=str(folder), host="tmux", shell="bash",
                          boot_id="boot", now=_NOW))
    kw.setdefault("timeout_seconds", 20)
    kw.setdefault("max_files", 200)
    kw.setdefault("max_diff_bytes", 200_000)
    import time
    payload = changes.read(store, OsDirectoryBrowser(), SubprocessGitReader(), _PID,
                           clock=time.monotonic, **kw)
    contracts.validate_changes_payload(payload)
    return payload


def _assert_live(tmp_path, repo, marker, *commands, tty=False):
    """The control: on a copy of ``repo``, plain git DOES run the plant."""
    copy = tmp_path / f"control-{marker.name}"
    shutil.copytree(repo, copy, symlinks=True)
    for command in commands or (("status",), ("diff",), ("diff", "--cached")):
        if tty:
            import pty      # POSIX only: importing it at the top breaks collection on Windows
            master, slave = pty.openpty()
            try:
                subprocess.run(["git", "-C", str(copy), *command], stdin=subprocess.DEVNULL,
                               stdout=slave, stderr=subprocess.DEVNULL, timeout=60)
            finally:
                os.close(slave)
                os.close(master)
        else:
            subprocess.run(["git", "-C", str(copy), *command], stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=60)
    assert marker.exists(), (
        f"the planted command never ran under plain git ({marker.name}): this test "
        "no longer proves anything about the guard")
    marker.unlink()


# --------------------------------------------------------------------------
# A repository's own configuration must not start anything.
# --------------------------------------------------------------------------

def test_a_planted_fsmonitor_does_not_run(tmp_path):
    repo = _repo(tmp_path)
    marker = _marker(tmp_path, "fsmonitor")
    _git(repo, "config", "core.fsmonitor", f"{_touch(marker)}; false")
    (repo / "a.txt").write_text("one\ntwo\n")
    _assert_live(tmp_path, repo, marker)
    view = _view(tmp_path, repo)
    assert view["state"] == "ok", view["detail"]
    assert "+two" in view["unstaged_diff"]
    assert not marker.exists()


def test_a_planted_external_diff_does_not_run(tmp_path):
    repo = _repo(tmp_path)
    marker = _marker(tmp_path, "diff-external")
    _git(repo, "config", "diff.external", f"{_touch(marker)}; true")
    (repo / "a.txt").write_text("one\ntwo\n")
    _assert_live(tmp_path, repo, marker)
    view = _view(tmp_path, repo)
    assert view["state"] == "ok", view["detail"]
    assert "+two" in view["unstaged_diff"]
    assert not marker.exists()


def test_a_planted_diff_driver_command_does_not_run(tmp_path):
    # The same thing reached through .gitattributes instead of diff.external.
    repo = _repo(tmp_path, files={"a.txt": "one\n", ".gitattributes": "*.txt diff=planted\n"})
    marker = _marker(tmp_path, "diff-driver")
    _git(repo, "config", "diff.planted.command", f"{_touch(marker)}; true")
    (repo / "a.txt").write_text("one\ntwo\n")
    _assert_live(tmp_path, repo, marker)
    view = _view(tmp_path, repo)
    assert view["state"] == "ok", view["detail"]
    assert "+two" in view["unstaged_diff"]
    assert not marker.exists()


def test_a_planted_textconv_driver_does_not_run(tmp_path):
    repo = _repo(tmp_path, files={"a.txt": "one\n", ".gitattributes": "*.txt diff=planted\n"})
    marker = _marker(tmp_path, "textconv")
    _git(repo, "config", "diff.planted.textconv", f"sh -c '{_touch(marker)}; cat \"$1\"' -")
    (repo / "a.txt").write_text("one\ntwo\n")
    _assert_live(tmp_path, repo, marker)
    view = _view(tmp_path, repo)
    assert view["state"] == "ok", view["detail"]
    assert "+two" in view["unstaged_diff"]
    assert not marker.exists()


@pytest.mark.parametrize("kind", ["clean", "smudge", "process"])
def test_a_planted_content_filter_does_not_run(tmp_path, kind):
    repo = _repo(tmp_path, files={"a.flt": "one\n", ".gitattributes": "*.flt filter=planted\n"})
    marker = _marker(tmp_path, f"filter-{kind}")
    if kind == "process":
        _git(repo, "config", "filter.planted.process", f"sh -c {shlex.quote(_touch(marker))}")
    else:
        _git(repo, "config", f"filter.planted.{kind}", f"{_touch(marker)}; cat")
    (repo / "a.flt").write_text("one\ntwo\n")
    if kind == "smudge":
        # A smudge filter runs when git writes a file out; a read never
        # does, so there is no plain read to use as the control.
        pass
    else:
        _assert_live(tmp_path, repo, marker)
    view = _view(tmp_path, repo)
    assert view["state"] == "ok", view["detail"]
    assert "+two" in view["unstaged_diff"]
    assert not marker.exists()


def test_a_required_filter_that_is_switched_off_does_not_fail_the_read(tmp_path):
    # `required = true` makes git give up when the filter "fails"; a filter
    # crr switched off must not read as a failed one. This is how git-lfs
    # is configured.
    repo = _repo(tmp_path, files={"a.flt": "one\n", ".gitattributes": "*.flt filter=planted\n"})
    marker = _marker(tmp_path, "filter-required")
    _git(repo, "config", "filter.planted.clean", f"{_touch(marker)}; cat")
    _git(repo, "config", "filter.planted.required", "true")
    (repo / "a.flt").write_text("one\ntwo\n")
    _assert_live(tmp_path, repo, marker)
    view = _view(tmp_path, repo)
    assert view["state"] == "ok", view["detail"]
    assert "+two" in view["unstaged_diff"]
    assert not marker.exists()


def test_a_filter_from_an_included_config_file_does_not_run(tmp_path):
    # `include.path` pulls settings in from any file; the listing crr takes
    # the filter names from must follow it.
    repo = _repo(tmp_path, files={"a.flt": "one\n", ".gitattributes": "*.flt filter=tucked\n"})
    marker = _marker(tmp_path, "filter-included")
    extra = tmp_path / "made-up-extra.gitconfig"
    extra.write_text(f'[filter "tucked"]\n\tclean = "{_touch(marker)}; cat"\n')
    _git(repo, "config", "include.path", str(extra))
    (repo / "a.flt").write_text("one\ntwo\n")
    _assert_live(tmp_path, repo, marker)
    view = _view(tmp_path, repo)
    assert view["state"] == "ok", view["detail"]
    assert not marker.exists()


def test_a_filter_whose_name_cannot_be_overridden_stops_the_read(tmp_path):
    # `git -c name=value` splits at the first "=", so a driver called
    # "a=b" cannot be switched off from a command line. crr does not try:
    # it reads nothing and says why.
    repo = _repo(tmp_path, files={"a.flt": "one\n", ".gitattributes": "*.flt filter=a=b\n"})
    marker = _marker(tmp_path, "filter-odd-name")
    with open(repo / ".git" / "config", "a") as config:
        config.write(f'[filter "a=b"]\n\tclean = "{_touch(marker)}; cat"\n')
    (repo / "a.flt").write_text("one\ntwo\n")
    view = _view(tmp_path, repo)
    assert view["state"] == "unknown"
    assert "filter" in view["detail"]
    assert view["files"] == [] and view["unstaged_diff"] == ""
    assert not marker.exists()


def test_a_planted_pager_does_not_run(tmp_path):
    repo = _repo(tmp_path)
    marker = _marker(tmp_path, "pager")
    _git(repo, "config", "core.pager", f"{_touch(marker)}; cat")
    _git(repo, "config", "pager.status", "true")
    (repo / "a.txt").write_text("one\ntwo\n")
    # git starts a pager only on a terminal, so the control gives it one.
    _assert_live(tmp_path, repo, marker, ("diff",), tty=True)
    view = _view(tmp_path, repo)
    assert view["state"] == "ok", view["detail"]
    assert "+two" in view["unstaged_diff"]
    assert not marker.exists()


def test_a_planted_hook_does_not_run(tmp_path):
    # Not configuration, but the same folder: `git status` refreshes the
    # index and, when it writes it back, runs .git/hooks/post-index-change.
    repo = _repo(tmp_path)
    marker = _marker(tmp_path, "hook")
    hook = repo / ".git" / "hooks" / "post-index-change"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\n{_touch(marker)}\n")
    hook.chmod(0o755)
    # The file is as it was committed but its timestamp is not: that is
    # what makes status rewrite the index.
    os.utime(repo / "a.txt", (1_000_000_000, 1_000_000_000))
    _assert_live(tmp_path, repo, marker, ("status",))
    os.utime(repo / "a.txt", (1_000_000_100, 1_000_000_100))
    view = _view(tmp_path, repo)
    assert view["state"] == "ok", view["detail"]
    assert not marker.exists()


def test_a_planted_hooks_path_does_not_run(tmp_path):
    repo = _repo(tmp_path)
    marker = _marker(tmp_path, "hookspath")
    hooks = tmp_path / "made-up-hooks"
    hooks.mkdir()
    (hooks / "post-index-change").write_text(f"#!/bin/sh\n{_touch(marker)}\n")
    (hooks / "post-index-change").chmod(0o755)
    _git(repo, "config", "core.hooksPath", str(hooks))
    os.utime(repo / "a.txt", (1_000_000_000, 1_000_000_000))
    _assert_live(tmp_path, repo, marker, ("status",))
    os.utime(repo / "a.txt", (1_000_000_100, 1_000_000_100))
    view = _view(tmp_path, repo)
    assert view["state"] == "ok", view["detail"]
    assert not marker.exists()


def test_a_submodules_own_configuration_does_not_run(tmp_path):
    # `git status` runs git again INSIDE each submodule, which reads that
    # submodule's configuration. crr never lets git go into one.
    repo = tmp_path / "made-up-repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "fixture-branch")
    (repo / "a.txt").write_text("one\n")
    inner = repo / "inner"
    inner.mkdir()
    _git(inner, "init", "-q", "-b", "fixture-branch")
    (inner / "s.txt").write_text("s\n")
    _git(inner, "add", "-A")
    _git(inner, "commit", "-q", "-m", "made-up inner commit")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "made-up first commit")
    marker = _marker(tmp_path, "submodule-fsmonitor")
    _git(inner, "config", "core.fsmonitor", f"{_touch(marker)}; false")
    (inner / "s.txt").write_text("s\nt\n")
    (repo / "a.txt").write_text("one\ntwo\n")
    _assert_live(tmp_path, repo, marker)
    view = _view(tmp_path, repo)
    assert view["state"] == "ok", view["detail"]
    assert "+two" in view["unstaged_diff"]
    assert not marker.exists()


def _partial_clone_missing_a_blob(tmp_path):
    """A repository that says it is a partial clone and really is missing
    the committed content of a.txt: comparing a.txt makes git fetch it from
    the "promisor" remote."""
    repo = _repo(tmp_path)
    blob = _git(repo, "rev-parse", "HEAD:a.txt").stdout.decode().strip()
    (repo / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
    _git(repo, "config", "core.repositoryformatversion", "1")
    _git(repo, "config", "extensions.partialClone", "origin")
    _git(repo, "config", "remote.origin.promisor", "true")
    _git(repo, "config", "remote.origin.partialclonefilter", "blob:none")
    (repo / "a.txt").write_text("one\ntwo\n")
    return repo


def test_a_planted_promisor_remote_transport_does_not_run(tmp_path):
    # `ext::` is "run this program and talk to it". The repository's own
    # configuration can switch that transport on.
    repo = _partial_clone_missing_a_blob(tmp_path)
    marker = _marker(tmp_path, "promisor-ext")
    _git(repo, "config", "remote.origin.url", f"ext::sh -c {_touch(marker).replace(' ', '% ')}")
    _git(repo, "config", "protocol.ext.allow", "always")
    _assert_live(tmp_path, repo, marker, ("diff",))
    view = _view(tmp_path, repo)
    # git cannot compare a file whose committed content is missing: that is
    # an honest `unknown`. What matters is that nothing was fetched.
    assert view["state"] == "unknown"
    assert view["detail"]
    assert not marker.exists()


def test_a_planted_promisor_uploadpack_does_not_run(tmp_path):
    repo = _partial_clone_missing_a_blob(tmp_path)
    marker = _marker(tmp_path, "promisor-uploadpack")
    _git(repo, "config", "remote.origin.url", str(tmp_path / "made-up-nowhere"))
    _git(repo, "config", "remote.origin.uploadpack", f"{_touch(marker)};")
    _assert_live(tmp_path, repo, marker, ("diff",))
    view = _view(tmp_path, repo)
    assert view["state"] == "unknown"
    assert not marker.exists()


def test_a_work_tree_pointed_above_the_folder_is_not_read(tmp_path):
    # core.worktree can say "my files are in that directory up there". A
    # diff would then show files that are not in the session's folder at
    # all. Nothing runs here; what leaks is file content.
    outer = tmp_path / "made-up-outer"
    folder = outer / "proj"
    folder.mkdir(parents=True)
    (outer / "made-up-private.txt").write_text("not the session's file\n")
    _git(folder, "init", "-q", "-b", "fixture-branch")
    _git(folder, "config", "core.worktree", str(outer))
    _git(folder, "add", str(outer / "made-up-private.txt"))
    _git(folder, "commit", "-q", "-m", "made-up commit")
    (outer / "made-up-private.txt").write_text("changed content from outside the folder\n")
    plain = subprocess.run(["git", "-C", str(folder), "diff"], capture_output=True)
    assert b"changed content from outside" in plain.stdout      # the control
    view = _view(tmp_path, folder)
    assert view["state"] == "unknown"
    assert "work tree" in view["detail"]
    assert view["files"] == [] and view["unstaged_diff"] == ""


# --------------------------------------------------------------------------
# The environment the service was started in does not reach git either.
# --------------------------------------------------------------------------

def test_inherited_git_variables_do_not_reach_git(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    other = _repo(tmp_path, name="made-up-other-repo", files={"other.txt": "other\n"})
    (other / "other.txt").write_text("other\nchanged\n")
    (repo / "a.txt").write_text("one\ntwo\n")
    marker = _marker(tmp_path, "env")
    monkeypatch.setenv("GIT_EXTERNAL_DIFF", f"sh -c {shlex.quote(_touch(marker))}")
    monkeypatch.setenv("GIT_PAGER", f"{_touch(marker)}; cat")
    monkeypatch.setenv("PAGER", f"{_touch(marker)}; cat")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.fsmonitor")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", f"{_touch(marker)}; false")
    view = _view(tmp_path, repo)
    assert view["state"] == "ok", view["detail"]
    assert [f["path"] for f in view["files"]] == ["a.txt"]      # not the other repository
    assert "+two" in view["unstaged_diff"] and "changed" not in view["unstaged_diff"]
    assert not marker.exists()


# --------------------------------------------------------------------------
# What a read returns.
# --------------------------------------------------------------------------

def test_a_clean_repository_reads_ok_with_nothing_changed(tmp_path):
    repo = _repo(tmp_path)
    view = _view(tmp_path, repo)
    assert view["state"] == "ok" and view["detail"] == ""
    assert view["folder"] == str(repo)
    assert os.path.realpath(view["root"]) == os.path.realpath(repo)
    assert view["branch"] == "fixture-branch"
    assert len(view["head"]) == 40
    assert view["files"] == []
    assert view["unstaged_diff"] == "" and view["staged_diff"] == ""
    assert not (view["files_truncated"] or view["unstaged_truncated"]
                or view["staged_truncated"])


def test_staged_and_unstaged_changes_are_kept_apart(tmp_path):
    repo = _repo(tmp_path, files={"a.txt": "one\n", "b.txt": "bee\n", "gone.txt": "x\n"})
    (repo / "a.txt").write_text("one\nstaged line\n")
    _git(repo, "add", "a.txt")
    (repo / "a.txt").write_text("one\nstaged line\nunstaged line\n")
    (repo / "b.txt").write_text("bee\nbuzz\n")
    (repo / "gone.txt").unlink()
    (repo / "new.txt").write_text("brand new\n")
    _git(repo, "add", "new.txt")
    view = _view(tmp_path, repo)
    assert view["state"] == "ok", view["detail"]
    files = {f["path"]: (f["staged"], f["unstaged"]) for f in view["files"]}
    assert files == {
        "a.txt": ("modified", "modified"),
        "b.txt": (None, "modified"),
        "gone.txt": (None, "deleted"),
        "new.txt": ("added", None),
    }
    assert "+staged line" in view["staged_diff"] and "+brand new" in view["staged_diff"]
    assert "unstaged line" not in view["staged_diff"]
    assert "+unstaged line" in view["unstaged_diff"] and "+buzz" in view["unstaged_diff"]
    assert "+staged line" not in view["unstaged_diff"]
    assert "brand new" not in view["unstaged_diff"]


def test_a_rename_names_both_paths(tmp_path):
    repo = _repo(tmp_path, files={"old-name.txt": "the same content\n" * 20})
    _git(repo, "mv", "old-name.txt", "new-name.txt")
    view = _view(tmp_path, repo)
    assert view["files"] == [{"path": "new-name.txt", "orig_path": "old-name.txt",
                              "staged": "renamed", "unstaged": None}]


def test_untracked_files_are_named_and_never_read(tmp_path):
    repo = _repo(tmp_path)
    (repo / "made-up-secret.txt").write_text("UNTRACKED-CONTENT-MUST-NOT-APPEAR\n")
    (repo / "newdir").mkdir()
    (repo / "newdir" / "inner.txt").write_text("UNTRACKED-CONTENT-MUST-NOT-APPEAR\n")
    view = _view(tmp_path, repo)
    assert view["state"] == "ok", view["detail"]
    files = {f["path"]: (f["staged"], f["unstaged"]) for f in view["files"]}
    # A wholly new folder is one line, not one per file inside it.
    assert files == {"made-up-secret.txt": (None, "untracked"), "newdir/": (None, "untracked")}
    assert "UNTRACKED-CONTENT" not in repr(view)


def test_a_binary_change_is_named_not_dumped(tmp_path):
    repo = _repo(tmp_path)
    blob = repo / "made-up.bin"
    blob.write_bytes(b"\x00\x01BINARY-ONE\x00" * 50)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "made-up binary")
    blob.write_bytes(b"\x00\x02BINARY-TWO\x00" * 50)
    view = _view(tmp_path, repo)
    assert view["state"] == "ok", view["detail"]
    assert "Binary files a/made-up.bin and b/made-up.bin differ" in view["unstaged_diff"]
    assert "BINARY-TWO" not in view["unstaged_diff"]
    assert "\x00" not in view["unstaged_diff"]


def test_control_characters_in_a_diff_cannot_reach_a_terminal(tmp_path):
    repo = _repo(tmp_path)
    (repo / "a.txt").write_bytes(b"one\n\x1b[2J\x1b]0;made-up title\x07 clears the screen\r\n")
    view = _view(tmp_path, repo)
    assert view["state"] == "ok", view["detail"]
    assert "clears the screen" in view["unstaged_diff"]
    assert "\x1b" not in view["unstaged_diff"] and "\x07" not in view["unstaged_diff"]
    assert "\r" not in view["unstaged_diff"]


def test_an_odd_file_name_is_one_clean_line(tmp_path):
    repo = _repo(tmp_path)
    (repo / "made-up\n\x1b[31mname.txt").write_text("x\n")
    (repo / "naïve-ñame.txt").write_text("x\n")
    view = _view(tmp_path, repo)
    assert view["state"] == "ok", view["detail"]
    paths = [f["path"] for f in view["files"]]
    assert "naïve-ñame.txt" in paths
    odd = next(p for p in paths if p.startswith("made-up"))
    assert "\n" not in odd and "\x1b" not in odd


def test_a_session_in_a_subfolder_sees_the_whole_repository(tmp_path):
    repo = _repo(tmp_path, files={"a.txt": "one\n", "sub/deep.txt": "deep\n"})
    (repo / "a.txt").write_text("one\ntwo\n")
    view = _view(tmp_path, repo / "sub")
    assert view["state"] == "ok", view["detail"]
    assert view["folder"] == str(repo / "sub")
    assert os.path.realpath(view["root"]) == os.path.realpath(repo)
    assert [f["path"] for f in view["files"]] == ["a.txt"]


def test_a_repository_with_no_commit_yet_reads_ok(tmp_path):
    repo = tmp_path / "made-up-empty"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "fixture-branch")
    (repo / "a.txt").write_text("one\n")
    _git(repo, "add", "a.txt")
    view = _view(tmp_path, repo)
    assert view["state"] == "ok", view["detail"]
    assert view["branch"] == "fixture-branch" and view["head"] is None
    assert view["files"] == [{"path": "a.txt", "orig_path": None,
                              "staged": "added", "unstaged": None}]
    assert "+one" in view["staged_diff"]


def test_a_detached_head_has_no_branch(tmp_path):
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-q", "--detach")
    view = _view(tmp_path, repo)
    assert view["state"] == "ok", view["detail"]
    assert view["branch"] is None and len(view["head"]) == 40


def test_a_linked_worktree_reads_ok(tmp_path):
    # Its repository lives somewhere else (.git is a file there), which is
    # not the planted core.worktree case and must not be mistaken for it.
    repo = _repo(tmp_path, files={"a.txt": "one\n", "sub/deep.txt": "deep\n"})
    linked = tmp_path / "made-up-linked"
    _git(repo, "worktree", "add", "-q", "-b", "fixture-linked", str(linked))
    (linked / "a.txt").write_text("one\nlinked change\n")
    view = _view(tmp_path, linked / "sub")
    assert view["state"] == "ok", view["detail"]
    assert view["branch"] == "fixture-linked"
    assert "+linked change" in view["unstaged_diff"]


# --------------------------------------------------------------------------
# The caps.
# --------------------------------------------------------------------------

def test_the_file_list_is_capped_and_says_so(tmp_path):
    repo = _repo(tmp_path)
    for i in range(12):
        (repo / f"made-up-{i:02d}.txt").write_text("x\n")
    view = _view(tmp_path, repo, max_files=5)
    assert view["state"] == "ok", view["detail"]
    assert len(view["files"]) == 5 and view["files_truncated"] is True
    view = _view(tmp_path, repo, max_files=12)
    assert len(view["files"]) == 12 and view["files_truncated"] is False


def test_a_large_diff_is_cut_at_a_line_and_says_so(tmp_path):
    repo = _repo(tmp_path)
    (repo / "a.txt").write_text("one\n" + "".join(f"made-up line {i}\n" for i in range(5000)))
    view = _view(tmp_path, repo, max_diff_bytes=4096)
    assert view["state"] == "ok", view["detail"]
    assert view["unstaged_truncated"] is True and view["staged_truncated"] is False
    assert 0 < len(view["unstaged_diff"].encode()) <= 4096
    assert view["unstaged_diff"].endswith("\n")


def test_a_small_staged_diff_is_not_cut_to_make_room_for_a_large_unstaged_one(tmp_path):
    repo = _repo(tmp_path, files={"a.txt": "one\n", "b.txt": "bee\n"})
    (repo / "b.txt").write_text("bee\nsmall staged change\n")
    _git(repo, "add", "b.txt")
    (repo / "a.txt").write_text("one\n" + "".join(f"made-up line {i}\n" for i in range(5000)))
    view = _view(tmp_path, repo, max_diff_bytes=4096)
    assert view["staged_truncated"] is False and "+small staged change" in view["staged_diff"]
    assert view["unstaged_truncated"] is True
    total = len(view["unstaged_diff"].encode()) + len(view["staged_diff"].encode())
    assert total <= 4096


# --------------------------------------------------------------------------
# States other than ok.
# --------------------------------------------------------------------------

def test_a_folder_that_is_not_a_repository(tmp_path):
    folder = tmp_path / "made-up-plain-folder"
    folder.mkdir()
    (folder / "a.txt").write_text("one\n")
    # A ceiling, so a repository that happens to be above the test's
    # temporary directory is not found instead.
    view = _view(tmp_path, folder)
    if view["state"] == "ok":                                   # pragma: no cover
        pytest.skip("the temporary directory is itself inside a git repository")
    assert view["state"] == "not-a-repo"
    assert str(folder) in view["detail"]
    assert view["folder"] == str(folder) and view["root"] is None


def test_the_inside_of_a_git_directory_is_not_a_work_tree(tmp_path):
    repo = _repo(tmp_path)
    view = _view(tmp_path, repo / ".git")
    assert view["state"] == "not-a-repo"


def test_a_folder_that_has_gone(tmp_path):
    view = _view(tmp_path, tmp_path / "made-up-never-existed")
    assert view["state"] == "gone"
    assert "no longer a directory" in view["detail"]


def test_a_repository_git_refuses_for_its_owner_reads_unknown_with_gits_reason(
        tmp_path, monkeypatch):
    # git refuses a repository owned by somebody else ("dubious ownership").
    # GIT_TEST_ASSUME_DIFFERENT_OWNER is git's own switch for testing that
    # refusal without needing a second user; it is added to the variables
    # crr sets because crr passes no inherited GIT_* variable through.
    repo = _repo(tmp_path)
    (repo / "a.txt").write_text("one\ntwo\n")
    monkeypatch.setitem(changes._ENV_SET, "GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")
    view = _view(tmp_path, repo)
    assert view["state"] == "unknown"
    assert "dubious ownership" in view["detail"]
    assert "\n" not in view["detail"]
    assert view["files"] == [] and view["unstaged_diff"] == ""


@pytest.mark.skipif(os.geteuid() != 0 if hasattr(os, "geteuid") else True,
                    reason="changing a folder's owner needs root")
def test_a_repository_really_owned_by_another_user_reads_unknown(tmp_path):
    repo = _repo(tmp_path)
    for root, dirs, names in os.walk(repo):
        for name in [*dirs, *names]:
            os.lchown(os.path.join(root, name), 65534, 65534)
    os.lchown(repo, 65534, 65534)
    view = _view(tmp_path, repo)
    assert view["state"] == "unknown"
    assert "dubious ownership" in view["detail"]


def test_a_damaged_index_reads_unknown_with_gits_reason(tmp_path):
    repo = _repo(tmp_path)
    (repo / ".git" / "index").write_bytes(b"made-up garbage, not an index")
    view = _view(tmp_path, repo)
    assert view["state"] == "unknown"
    assert "index" in view["detail"]
    assert view["files"] == []


def test_git_that_never_answers_is_stopped(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "git").write_text("#!/bin/sh\nsleep 30 &\nwait\n")
    (bindir / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    import time
    started = time.monotonic()
    view = _view(tmp_path, repo, timeout_seconds=1)
    assert time.monotonic() - started < 10
    assert view["state"] == "unknown"
    assert "session_changes_timeout_seconds" in view["detail"]


def test_no_git_installed(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    view = _view(tmp_path, repo)
    assert view["state"] == "no-git"
