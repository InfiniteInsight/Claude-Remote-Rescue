"""Adapters behind the "New session" folder picker.

``OsDirectoryBrowser`` is the real filesystem read (``DirectoryBrowser``
port); ``ClaudeFolderTrust`` reads Claude Code's own record of which folders
its trust dialog was accepted in (``FolderTrust`` port). Both are tri-state
and never raise: every failure degrades to "missing"/"denied"/None rather
than to a fabricated answer.
"""

import json
import os

import pytest

from crr.adapters import claude_trust, dir_browser, dir_maker
from crr.core.ports import DirListing

_POSIX_ONLY = pytest.mark.skipif(os.name == "nt", reason="POSIX permissions and symlinks")


# --- OsDirectoryBrowser ----------------------------------------------------

def test_subdirs_lists_directories_and_leaves_files_out(tmp_path):
    (tmp_path / "proj").mkdir()
    (tmp_path / ".hidden").mkdir()
    (tmp_path / "notes.txt").write_text("x")
    out = dir_browser.OsDirectoryBrowser().subdirs(str(tmp_path))
    assert out.state == "ok"
    assert sorted(out.names) == [".hidden", "proj"]


def test_subdirs_of_an_empty_directory_is_ok_and_empty(tmp_path):
    assert dir_browser.OsDirectoryBrowser().subdirs(str(tmp_path)) == DirListing("ok", ())


def test_subdirs_of_a_missing_path_or_a_file_is_missing(tmp_path):
    browser = dir_browser.OsDirectoryBrowser()
    assert browser.subdirs(str(tmp_path / "nope")).state == "missing"
    f = tmp_path / "file"
    f.write_text("x")
    assert browser.subdirs(str(f)).state == "missing"


@_POSIX_ONLY
def test_subdirs_counts_a_symlink_to_a_directory_and_skips_a_dangling_one(tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    (tmp_path / "dangling").symlink_to(tmp_path / "gone")
    out = dir_browser.OsDirectoryBrowser().subdirs(str(tmp_path))
    assert sorted(out.names) == ["link", "real"]


@_POSIX_ONLY
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0,
                    reason="root reads through permission bits")
def test_subdirs_of_an_unreadable_directory_is_denied(tmp_path):
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o000)
    try:
        assert dir_browser.OsDirectoryBrowser().subdirs(str(locked)).state == "denied"
    finally:
        locked.chmod(0o700)


def test_subdirs_reports_denied_when_the_listing_raises_permission_error(tmp_path, monkeypatch):
    # The branch the chmod test cannot reach when the suite runs as root.
    def boom(_path):
        raise PermissionError(13, "Permission denied")
    monkeypatch.setattr(dir_browser.os, "scandir", boom)
    assert dir_browser.OsDirectoryBrowser().subdirs(str(tmp_path)) == DirListing("denied", ())


def test_is_dir_is_tri_state(tmp_path, monkeypatch):
    browser = dir_browser.OsDirectoryBrowser()
    assert browser.is_dir(str(tmp_path)) is True
    assert browser.is_dir(str(tmp_path / "nope")) is False
    f = tmp_path / "file"
    f.write_text("x")
    assert browser.is_dir(str(f)) is False

    def boom(_path):
        raise PermissionError(13, "Permission denied")
    monkeypatch.setattr(dir_browser.os, "stat", boom)
    # Could not look: that is "unknown", never "not a directory".
    assert browser.is_dir(str(tmp_path)) is None


def test_is_dir_is_unknown_for_a_directory_that_cannot_be_entered(tmp_path, monkeypatch):
    # tmux would start the pane somewhere else; don't call that a usable folder.
    monkeypatch.setattr(dir_browser.os, "access", lambda _p, _m: False)
    assert dir_browser.OsDirectoryBrowser().is_dir(str(tmp_path)) is None


# --- OsDirectoryMaker ------------------------------------------------------

def test_make_dir_creates_exactly_one_directory(tmp_path):
    target = tmp_path / "new"
    assert dir_maker.OsDirectoryMaker().make_dir(str(target)) == "created"
    assert target.is_dir() and list(target.iterdir()) == []
    assert sorted(p.name for p in tmp_path.iterdir()) == ["new"]


def test_make_dir_never_creates_parents(tmp_path):
    assert dir_maker.OsDirectoryMaker().make_dir(str(tmp_path / "a" / "b")) == "missing"
    assert list(tmp_path.iterdir()) == []


def test_make_dir_under_a_file_is_missing(tmp_path):
    (tmp_path / "file").write_text("x")
    assert dir_maker.OsDirectoryMaker().make_dir(str(tmp_path / "file" / "sub")) == "missing"


def test_make_dir_never_overwrites_anything_already_there(tmp_path):
    maker = dir_maker.OsDirectoryMaker()
    (tmp_path / "dir").mkdir()
    (tmp_path / "dir" / "keep.txt").write_text("keep")
    (tmp_path / "file").write_text("keep")
    assert maker.make_dir(str(tmp_path / "dir")) == "exists"
    assert maker.make_dir(str(tmp_path / "file")) == "exists"
    assert (tmp_path / "dir" / "keep.txt").read_text() == "keep"
    assert (tmp_path / "file").read_text() == "keep"


@_POSIX_ONLY
def test_make_dir_does_not_follow_a_symlink_at_the_destination(tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    (tmp_path / "dangling").symlink_to(tmp_path / "gone")
    maker = dir_maker.OsDirectoryMaker()
    assert maker.make_dir(str(tmp_path / "link")) == "exists"
    assert maker.make_dir(str(tmp_path / "dangling")) == "exists"
    assert not (tmp_path / "gone").exists()


@_POSIX_ONLY
def test_make_dir_takes_its_mode_from_the_umask(tmp_path):
    old = os.umask(0o027)
    try:
        assert dir_maker.OsDirectoryMaker().make_dir(str(tmp_path / "new")) == "created"
    finally:
        os.umask(old)
    assert (tmp_path / "new").stat().st_mode & 0o777 == 0o750


def test_make_dir_reports_denied_and_failed_without_raising(tmp_path, monkeypatch):
    maker = dir_maker.OsDirectoryMaker()

    def boom(exc):
        def _mkdir(path):
            raise exc
        return _mkdir

    monkeypatch.setattr(dir_maker.os, "mkdir", boom(PermissionError(13, "denied")))
    assert maker.make_dir(str(tmp_path / "x")) == "denied"
    monkeypatch.setattr(dir_maker.os, "mkdir", boom(OSError(28, "No space left on device")))
    assert maker.make_dir(str(tmp_path / "x")) == "failed"
    monkeypatch.setattr(dir_maker.os, "mkdir", boom(ValueError("embedded null byte")))
    assert maker.make_dir(str(tmp_path / "x")) == "failed"


# --- ClaudeFolderTrust -----------------------------------------------------

def _trust(tmp_path, data):
    path = tmp_path / ".claude.json"
    if data is not None:
        path.write_text(data if isinstance(data, str) else json.dumps(data))
    return claude_trust.ClaudeFolderTrust(path)


def test_trusted_is_true_for_a_folder_whose_dialog_was_accepted(tmp_path):
    trust = _trust(tmp_path, {"projects": {"/home/u/p": {"hasTrustDialogAccepted": True}}})
    assert trust.trusted("/home/u/p") is True


def test_trusted_is_false_when_neither_the_folder_nor_a_parent_is_accepted(tmp_path):
    trust = _trust(tmp_path, {"projects": {
        "/home/u/p": {"hasTrustDialogAccepted": False},
        "/home/u/other": {"hasTrustDialogAccepted": True},
    }})
    assert trust.trusted("/home/u/p") is False
    assert trust.trusted("/home/u/never-seen") is False


def test_trusted_is_unknown_when_only_a_parent_is_accepted(tmp_path):
    # Claude Code's docs say a trusted parent covers a plain subfolder, but
    # also that the dialog "appears again" when the subfolder carries its own
    # allow rules. crr does not read those, so it claims neither answer.
    trust = _trust(tmp_path, {"projects": {"/home/u": {"hasTrustDialogAccepted": True}}})
    assert trust.trusted("/home/u/p/deep") is None


def _accepted(*folders):
    return {"projects": {str(f): {"hasTrustDialogAccepted": True} for f in folders}}


# The reader walks absolute POSIX paths (the only kind crr's web surface
# accepts, `new_session.normalize_dir`), and these tests feed it real
# tmp_path folders, which are drive-letter paths on Windows.
_posix_paths = pytest.mark.skipif(os.name == "nt", reason="absolute POSIX paths")


@_posix_paths
def test_a_git_repository_under_a_trusted_parent_is_not_trusted(tmp_path):
    # Claude Code's permissions docs: a parent's trust covers its subfolders
    # "apart from a git repository nested inside it, such as a clone".
    projects = tmp_path / "projects"
    clone = projects / "clone"
    (clone / ".git").mkdir(parents=True)
    (projects / "plain").mkdir()
    trust = _trust(tmp_path, _accepted(projects))
    assert trust.trusted(str(clone)) is False
    assert trust.trusted(str(projects / "plain")) is None  # unchanged


@_posix_paths
def test_a_folder_inside_a_nested_repository_follows_that_repository(tmp_path):
    projects = tmp_path / "projects"
    deep = projects / "clone" / "src" / "pkg"
    deep.mkdir(parents=True)
    (projects / "clone" / ".git").mkdir()
    assert _trust(tmp_path, _accepted(projects)).trusted(str(deep)) is False


@_posix_paths
def test_a_git_file_marks_a_repository_too(tmp_path):
    # A submodule or a linked worktree has a `.git` FILE, not a directory.
    projects = tmp_path / "projects"
    sub = projects / "repo" / "vendor" / "sub"
    sub.mkdir(parents=True)
    (projects / "repo" / ".git").mkdir()
    (sub / ".git").write_text("gitdir: ../../.git/modules/sub\n")
    trust = _trust(tmp_path, _accepted(projects / "repo"))
    assert trust.trusted(str(sub)) is False


@_posix_paths
def test_trust_in_a_repository_is_keyed_on_its_root(tmp_path):
    # "In a repository, Claude Code keys the trust on the git repository
    # root, so the trust covers the whole repository".
    repo = tmp_path / "repo"
    inner = repo / "src"
    inner.mkdir(parents=True)
    (repo / ".git").mkdir()
    trust = _trust(tmp_path, _accepted(repo))
    assert trust.trusted(str(repo)) is True
    assert trust.trusted(str(inner)) is True


@_posix_paths
def test_a_record_for_a_folder_inside_an_untrusted_repository_is_unknown(tmp_path):
    # The record names this folder, but the documented key is the repository
    # root, which is not accepted: two readings, so crr claims neither.
    repo = tmp_path / "repo"
    inner = repo / "src"
    inner.mkdir(parents=True)
    (repo / ".git").mkdir()
    assert _trust(tmp_path, _accepted(inner)).trusted(str(inner)) is None


@_posix_paths
def test_trust_is_unknown_when_a_git_marker_cannot_be_checked(tmp_path, monkeypatch):
    projects = tmp_path / "projects"
    (projects / "p").mkdir(parents=True)

    def denied(_path):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(claude_trust.os, "lstat", denied)
    # Even for a folder the record accepts by name: whether it sits inside a
    # repository is part of the answer.
    assert _trust(tmp_path, _accepted(projects)).trusted(str(projects / "p")) is None
    assert _trust(tmp_path, {"projects": {}}).trusted(str(projects / "p")) is None


def test_trusted_is_false_when_the_record_has_no_projects_at_all(tmp_path):
    assert _trust(tmp_path, {"numStartups": 3}).trusted("/home/u/p") is False


@pytest.mark.parametrize("data", [
    None,                        # no file: Claude Code's record cannot be read
    "{not json",
    "[]",
    {"projects": []},
    {"projects": {"/home/u/p": "yes"}},
])
def test_trusted_is_unknown_when_the_record_cannot_be_read(tmp_path, data):
    assert _trust(tmp_path, data).trusted("/home/u/p") is None


def test_trusted_only_accepts_a_real_true(tmp_path):
    trust = _trust(tmp_path, {"projects": {"/home/u/p": {"hasTrustDialogAccepted": "true"}}})
    assert trust.trusted("/home/u/p") is False


def test_default_path_follows_claude_config_dir(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    assert claude_trust.default_path(tmp_path) == tmp_path / ".claude.json"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    assert claude_trust.default_path(tmp_path) == tmp_path / "cfg" / ".claude.json"
