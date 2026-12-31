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

from crr.adapters import claude_trust, dir_browser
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
    # Whether a parent's acceptance covers a subfolder is not documented, so
    # crr claims neither answer.
    trust = _trust(tmp_path, {"projects": {"/home/u": {"hasTrustDialogAccepted": True}}})
    assert trust.trusted("/home/u/p/deep") is None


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
