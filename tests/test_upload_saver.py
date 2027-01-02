"""The upload-saver adapter (adapters/upload_saver) on a real filesystem,
and the core + adapter together for the names that try to leave the folder.
Everything is under ``tmp_path``.
"""

import errno
import os
import stat
import sys

import pytest

from crr.adapters import upload_saver
from crr.adapters.upload_saver import OsUploadSaver
from crr.core import upload
from crr.core.journal import JournalStore, new_entry

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX directory handles")

_NOW = "2027-01-01T00:00:00+00:00"
_PID = 4242
_DIR = upload.UPLOADS_DIR


def _folder(tmp_path):
    folder = tmp_path / "made-up-session-folder"
    folder.mkdir()
    return folder


def _save(folder, names=("photo.jpg",), data=b"made-up bytes"):
    return OsUploadSaver().save(str(folder), _DIR, iter(names), data)


def _tree(root):
    """Every path under ``root``, relative, so a test can say exactly what
    exists afterwards."""
    found = set()
    for base, dirs, files in os.walk(root):
        for name in [*dirs, *files]:
            found.add(os.path.relpath(os.path.join(base, name), root))
    return found


# --------------------------------------------------------------------------
# The first upload creates the directory.
# --------------------------------------------------------------------------

def test_the_first_upload_creates_the_directory_private_with_a_gitignore(tmp_path):
    folder = _folder(tmp_path)
    run = _save(folder)
    assert (run.status, run.name) == ("saved", "photo.jpg")
    uploads = folder / _DIR
    assert stat.S_IMODE(uploads.stat().st_mode) == 0o700
    assert (uploads / ".gitignore").read_text() == "*\n"
    assert (uploads / "photo.jpg").read_bytes() == b"made-up bytes"
    assert stat.S_IMODE((uploads / "photo.jpg").stat().st_mode) == 0o600
    assert _tree(folder) == {_DIR, f"{_DIR}/.gitignore", f"{_DIR}/photo.jpg"}


def test_the_modes_do_not_depend_on_the_umask(tmp_path):
    folder = _folder(tmp_path)
    old = os.umask(0o000)
    try:
        assert _save(folder).status == "saved"
    finally:
        os.umask(old)
    assert stat.S_IMODE((folder / _DIR).stat().st_mode) == 0o700
    assert stat.S_IMODE((folder / _DIR / "photo.jpg").stat().st_mode) == 0o600
    other = tmp_path / "made-up-other-folder"
    other.mkdir()
    old = os.umask(0o277)
    try:
        assert _save(other).status == "saved"
    finally:
        os.umask(old)
    assert stat.S_IMODE((other / _DIR).stat().st_mode) == 0o700
    assert stat.S_IMODE((other / _DIR / "photo.jpg").stat().st_mode) == 0o600


def test_the_gitignore_is_written_only_when_the_directory_is_created(tmp_path):
    folder = _folder(tmp_path)
    (folder / _DIR).mkdir()
    assert _save(folder).status == "saved"
    assert not (folder / _DIR / ".gitignore").exists()      # a directory that was there is left as it is
    other = tmp_path / "made-up-other-folder"
    other.mkdir()
    _save(other)
    (other / _DIR / ".gitignore").write_text("# edited by its owner\n")
    _save(other, names=("second.jpg",))
    assert (other / _DIR / ".gitignore").read_text() == "# edited by its owner\n"


def test_an_existing_directory_keeps_its_mode(tmp_path):
    folder = _folder(tmp_path)
    (folder / _DIR).mkdir(mode=0o755)
    os.chmod(folder / _DIR, 0o755)
    assert _save(folder).status == "saved"
    assert stat.S_IMODE((folder / _DIR).stat().st_mode) == 0o755


# --------------------------------------------------------------------------
# Nothing is overwritten.
# --------------------------------------------------------------------------

def test_an_existing_file_of_the_same_name_is_left_alone_and_the_next_name_is_used(tmp_path):
    folder = _folder(tmp_path)
    _save(folder, data=b"the first file")
    run = _save(folder, names=("photo.jpg", "photo-1.jpg", "photo-2.jpg"), data=b"the second")
    assert (run.status, run.name) == ("saved", "photo-1.jpg")
    assert (folder / _DIR / "photo.jpg").read_bytes() == b"the first file"
    assert (folder / _DIR / "photo-1.jpg").read_bytes() == b"the second"


def test_when_every_name_offered_is_taken_nothing_is_written(tmp_path):
    folder = _folder(tmp_path)
    _save(folder, names=("a.jpg",), data=b"one")
    _save(folder, names=("b.jpg",), data=b"two")
    before = _tree(folder)
    run = _save(folder, names=("a.jpg", "b.jpg"), data=b"three")
    assert run.status == "taken" and run.name is None
    assert _tree(folder) == before
    assert (folder / _DIR / "a.jpg").read_bytes() == b"one"


def test_a_symlink_where_the_file_would_go_is_not_followed_and_not_replaced(tmp_path):
    folder = _folder(tmp_path)
    (folder / _DIR).mkdir()
    victim = tmp_path / "made-up-victim.txt"
    victim.write_text("must not change\n")
    (folder / _DIR / "photo.jpg").symlink_to(victim)
    (folder / _DIR / "dangling.jpg").symlink_to(tmp_path / "made-up-nowhere")
    run = _save(folder, names=("photo.jpg", "dangling.jpg", "photo-1.jpg"), data=b"new bytes")
    assert (run.status, run.name) == ("saved", "photo-1.jpg")
    assert victim.read_text() == "must not change\n"
    assert (folder / _DIR / "photo.jpg").is_symlink()
    assert not (tmp_path / "made-up-nowhere").exists()


# --------------------------------------------------------------------------
# The uploads directory must be a real directory.
# --------------------------------------------------------------------------

def test_a_symlinked_uploads_directory_is_refused(tmp_path):
    folder = _folder(tmp_path)
    elsewhere = tmp_path / "made-up-elsewhere"
    elsewhere.mkdir()
    (folder / _DIR).symlink_to(elsewhere, target_is_directory=True)
    run = _save(folder)
    assert run.status == "blocked" and run.name is None
    assert list(elsewhere.iterdir()) == []


def test_a_dangling_symlink_as_the_uploads_directory_is_refused(tmp_path):
    folder = _folder(tmp_path)
    (folder / _DIR).symlink_to(tmp_path / "made-up-not-there-yet")
    assert _save(folder).status == "blocked"
    assert not (tmp_path / "made-up-not-there-yet").exists()


def test_a_file_where_the_uploads_directory_should_be_is_refused(tmp_path):
    folder = _folder(tmp_path)
    (folder / _DIR).write_text("made-up file in the way\n")
    assert _save(folder).status == "blocked"
    assert (folder / _DIR).read_text() == "made-up file in the way\n"


def test_a_path_swapped_for_a_link_after_the_directory_was_opened_cannot_redirect_the_write(
        tmp_path, monkeypatch):
    # The file is created relative to the directory HANDLE. Replace the
    # path with a symlink between the open and the create: the bytes still
    # land in the directory that was opened, not where the link points.
    folder = _folder(tmp_path)
    (folder / _DIR).mkdir()
    elsewhere = tmp_path / "made-up-elsewhere"
    elsewhere.mkdir()
    real_open = os.open
    swapped = []

    def swapping_open(path, flags, mode=0o777, *, dir_fd=None):
        fd = real_open(path, flags, mode, dir_fd=dir_fd)
        if path == _DIR and not swapped:
            swapped.append(True)
            os.rename(folder / _DIR, folder / "moved-aside")
            (folder / _DIR).symlink_to(elsewhere, target_is_directory=True)
        return fd

    # The stand-in takes dir_fd like the real one; say so, or the saver
    # would (rightly) call the platform unsupported.
    monkeypatch.setattr(upload_saver.os, "supports_dir_fd",
                        os.supports_dir_fd | {swapping_open})
    monkeypatch.setattr(upload_saver.os, "open", swapping_open)
    run = _save(folder)
    assert swapped and run.status == "saved"
    assert list(elsewhere.iterdir()) == []
    assert (folder / "moved-aside" / "photo.jpg").read_bytes() == b"made-up bytes"


# --------------------------------------------------------------------------
# The folder.
# --------------------------------------------------------------------------

def test_a_folder_that_is_not_there(tmp_path):
    assert _save(tmp_path / "made-up-missing").status == "no-folder"
    assert not (tmp_path / "made-up-missing").exists()


def test_a_folder_that_is_a_file(tmp_path):
    target = tmp_path / "made-up-file"
    target.write_text("x")
    assert _save(target).status == "not-a-folder"


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0,
                    reason="root can write anywhere")
def test_a_folder_that_cannot_be_written(tmp_path):
    folder = _folder(tmp_path)
    folder.chmod(0o555)
    try:
        assert _save(folder).status == "denied"
    finally:
        folder.chmod(0o755)


# --------------------------------------------------------------------------
# A write that does not finish leaves nothing.
# --------------------------------------------------------------------------

def test_a_write_in_several_pieces_is_completed(tmp_path, monkeypatch):
    folder = _folder(tmp_path)
    real_write = os.write
    monkeypatch.setattr(upload_saver.os, "write", lambda fd, data: real_write(fd, data[:3]))
    run = _save(folder, data=b"0123456789")
    assert run.status == "saved"
    assert (folder / _DIR / "photo.jpg").read_bytes() == b"0123456789"


@pytest.mark.parametrize("error,status", [
    (OSError(errno.ENOSPC, "made-up: no space"), "full"),
    (OSError(errno.EDQUOT, "made-up: quota"), "full"),
    (OSError(errno.EIO, "made-up: io error"), "failed"),
])
def test_a_failed_write_leaves_no_partial_file(tmp_path, monkeypatch, error, status):
    folder = _folder(tmp_path)
    real_write = os.write
    calls = []

    def failing_write(fd, data):
        calls.append(len(data))
        if len(calls) > 1:
            raise error
        return real_write(fd, data[:4])            # a first, short, successful piece

    _save(folder, names=("earlier.jpg",))           # the directory exists already
    monkeypatch.setattr(upload_saver.os, "write", failing_write)
    run = _save(folder, data=b"0123456789")
    assert run.status == status and run.name is None
    assert len(calls) == 2
    assert _tree(folder) == {_DIR, f"{_DIR}/.gitignore", f"{_DIR}/earlier.jpg"}


def test_a_write_that_makes_no_progress_leaves_no_partial_file(tmp_path, monkeypatch):
    folder = _folder(tmp_path)
    monkeypatch.setattr(upload_saver.os, "write", lambda fd, data: 0)
    run = _save(folder, data=b"0123456789")
    assert run.status == "failed"
    assert not (folder / _DIR / "photo.jpg").exists()


def test_a_system_without_directory_handles_writes_nothing(tmp_path, monkeypatch):
    folder = _folder(tmp_path)
    monkeypatch.setattr(upload_saver.os, "supports_dir_fd", set())
    assert _save(folder).status == "unsupported"
    assert _tree(folder) == set()


def test_the_saver_never_raises_on_a_hostile_name(tmp_path):
    # The core never hands these over (see below); the adapter still must
    # not write outside the directory if something else did.
    # Every name here would land inside tmp_path if the guard failed: a
    # test of a write guard must not be able to write anywhere else.
    folder = _folder(tmp_path)
    for name in ("../escape.txt", f"{tmp_path}/made-up-absolute.txt", "a/b.txt", "", ".",
                 "..", "nul\x00byte", "x" * 5000):
        run = _save(folder, names=(name,))
        assert run.status != "saved", name
    assert _tree(folder) <= {_DIR, f"{_DIR}/.gitignore"}
    assert _tree(tmp_path) <= {"made-up-session-folder", f"made-up-session-folder/{_DIR}",
                               f"made-up-session-folder/{_DIR}/.gitignore"}


# --------------------------------------------------------------------------
# Core and adapter together: names that try to leave the folder.
# --------------------------------------------------------------------------

# Every traversal here points INSIDE tmp_path ("{tmp}" is filled in by the
# test): if the guards ever failed, the stray file would land in the test's
# own directory and nowhere else on the machine.
@pytest.mark.parametrize("sent", [
    "../x", "../../made-up-x", "{tmp}/made-up-absolute-x", "..\\..\\x", "..", ".", "....",
    "a\x00b", "\x00", "x" * 100_000, "\uff0e\uff0e\uff0fx", "\u2024\u2024/x",
    "NUL", "con.txt", ".crr-uploads/../../x", ".gitignore", "-rf", "", "  ",
])
def test_no_sent_name_writes_outside_the_uploads_directory(tmp_path, sent):
    folder = _folder(tmp_path)
    store = JournalStore(tmp_path / "state")
    store.write(new_entry(pid=_PID, cwd=str(folder), host="tab", shell="bash",
                          boot_id="boot", now=_NOW))
    before = _tree(tmp_path) | {"made-up-session-folder/.crr-uploads",
                                "made-up-session-folder/.crr-uploads/.gitignore"}
    res = upload.save(store, OsUploadSaver(), _PID, name=sent.replace("{tmp}", str(tmp_path)),
                      data=b"made-up bytes", max_bytes=1000, upload_enabled=True,
                      login_enabled=True, log=lambda line: None, now=_NOW)
    assert res.ok, res.message
    new = _tree(tmp_path) - before
    assert new == {f"made-up-session-folder/{_DIR}/{res.name}"}
    assert res.path == str(folder / _DIR / res.name)
    assert os.path.dirname(os.path.realpath(res.path)) == os.path.realpath(folder / _DIR)
    assert open(res.path, "rb").read() == b"made-up bytes"
    # The directory's own .gitignore was not replaced by an upload called that.
    assert (folder / _DIR / ".gitignore").read_text() == "*\n"


def test_sending_the_same_name_twice_keeps_both(tmp_path):
    folder = _folder(tmp_path)
    store = JournalStore(tmp_path / "state")
    store.write(new_entry(pid=_PID, cwd=str(folder), host="tab", shell="bash",
                          boot_id="boot", now=_NOW))

    def send(data):
        return upload.save(store, OsUploadSaver(), _PID, name="photo.jpg", data=data,
                           max_bytes=1000, upload_enabled=True, login_enabled=True,
                           log=lambda line: None, now=_NOW)

    first, second = send(b"first"), send(b"second")
    assert (first.name, second.name) == ("photo.jpg", "photo-1.jpg")
    assert open(first.path, "rb").read() == b"first"
    assert open(second.path, "rb").read() == b"second"
