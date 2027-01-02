"""Upload tests (core/upload): which name a sent file gets, and which folder
it goes to. A real JournalStore on tmp_path and a fake saver that records
what it was handed. The real filesystem is in tests/test_upload_saver.py.
"""

import itertools
import re

import pytest

from crr.core import upload
from crr.core.journal import JournalStore, new_entry
from crr.core.ports import UploadRun

_NOW = "2027-01-01T00:00:00+00:00"
_SID = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
_PID = 4242
_FOLDER = "/made-up/home/proj"
_SAFE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*")


class FakeSaver:
    def __init__(self, status="saved", taken=()):
        self.status = status
        self.taken = set(taken)
        self.calls = []

    def save(self, folder, uploads_dir, names, data):
        offered = list(itertools.islice(names, 50))
        self.calls.append((folder, uploads_dir, offered, data))
        if self.status != "saved":
            return UploadRun(self.status)
        for name in offered:
            if name not in self.taken:
                return UploadRun("saved", name)
        return UploadRun("taken")


def _store(tmp_path, cwd=_FOLDER, tmux_session=None, claude=True):
    store = JournalStore(tmp_path)
    store.write(new_entry(
        pid=_PID, cwd=cwd, host="tmux" if tmux_session else "tab", shell="zsh",
        boot_id="boot", now=_NOW, tmux_session=tmux_session,
        claude={"session_id": _SID, "sid_source": "injected", "started": _NOW,
                "skip_permissions": False} if claude else None))
    return store


def _save(store, saver, *, name="made-up-photo.jpg", data=b"made-up bytes", log=None, **kw):
    kw.setdefault("max_bytes", 1000)
    kw.setdefault("upload_enabled", True)
    kw.setdefault("login_enabled", True)
    return upload.save(store, saver, _PID, name=name, data=data,
                       log=log if log is not None else (lambda line: None), now=_NOW, **kw)


# --------------------------------------------------------------------------
# The name.
# --------------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("photo.jpg", "photo.jpg"),
    ("IMG_1234.JPG", "IMG_1234.JPG"),
    ("Screenshot 2027-01-02 at 10.11.12.png", "Screenshot_2027-01-02_at_10.11.12.png"),
    # Traversal: only the last component is ever used.
    ("../x", "x"),
    ("../../../../etc/passwd", "passwd"),
    ("..\\..\\windows\\system32\\made-up.dll", "made-up.dll"),
    ("/etc/shadow", "shadow"),
    ("/", "upload"),
    ("C:\\Users\\made-up\\notes.txt", "notes.txt"),
    ("a/b/c.txt", "c.txt"),
    ("dir/", "upload"),
    # Dots.
    ("..", "upload"), (".", "upload"), ("...", "upload"), ("....", "upload"),
    (".bashrc", "bashrc"), (".gitignore", "gitignore"), ("..hidden", "hidden"),
    (".git", "git"), (". .", "upload"),
    ("trailing.dot.", "trailing.dot"), ("trailing space ", "trailing_space"),
    # NUL and other control characters.
    ("a\x00b.txt", "a_b.txt"), ("\x00", "upload"), ("x\n.txt", "x_.txt"),
    ("tab\there.txt", "tab_here.txt"), ("esc\x1b[2J.txt", "esc__2J.txt"),
    # Anything outside the conservative set.
    ("né.txt", "n_.txt"), ("日本語.png", "___.png"), ("a b&c;d|e$f`g.txt", "a_b_c_d_e_f_g.txt"),
    ("quote'\".txt", "quote__.txt"), ("per%2Fcent.txt", "per_2Fcent.txt"),
    ("star*.txt", "star_.txt"), ("colon:stream.txt", "colon_stream.txt"),
    # Cannot look like an option.
    ("-rf", "_rf"), ("--help.txt", "_-help.txt"),
    # Unicode look-alikes are folded to what they look like BEFORE the
    # rules above run, so they cannot slip a separator or a dot past them.
    ("\uff0e\uff0e\uff0fx", "x"),                   # fullwidth ../x
    ("\u2024\u2024/etc/made-up", "made-up"),        # one-dot leaders
    ("a\u2215b.txt", "a_b.txt"),                    # division slash: not a separator, not kept
    ("\uff45\uff58\uff45.\uff54\uff58\uff54", "exe.txt"),   # fullwidth letters
    ("e\u0301.txt", "_.txt"),                       # e + combining accent composes to é
    ("a\u202etxt.exe", "a_txt.exe"),                # right-to-left override
    ("\u200bzero-width.txt", "zero-width.txt"),      # invisible at an end: dropped
    ("zero\u200bwidth.txt", "zero_width.txt"),       # invisible inside: replaced
    # Windows device names, whatever their case or extension.
    ("CON", "_CON"), ("nul", "_nul"), ("NUL.txt", "_NUL.txt"), ("aux.tar.gz", "_aux.tar.gz"),
    ("COM1", "_COM1"), ("lpt9.log", "_lpt9.log"), ("PRN.", "_PRN"),
    ("console.txt", "console.txt"), ("COM10.txt", "COM10.txt"),
    # Never empty.
    ("", "upload"), ("   ", "upload"),
    # A name with no letter or digit left says nothing about the file.
    ("___", "upload"), ("-", "upload"), ("_._", "upload"), ("!!!.???", "upload"),
])
def test_clean_name(raw, expected):
    assert upload.clean_name(raw) == expected


@pytest.mark.parametrize("raw", [None, 5, b"bytes.txt", ["a"], {"name": "x"}])
def test_clean_name_of_something_that_is_not_text_is_the_fallback(raw):
    assert upload.clean_name(raw) == "upload"


def test_a_very_long_name_is_capped_and_keeps_its_extension():
    name = upload.clean_name("a" * 5000 + ".jpeg")
    assert len(name) == upload.NAME_MAX_CHARS and name.endswith(".jpeg")
    assert name.startswith("aaaa")
    # A "extension" that is itself enormous is not kept whole.
    name = upload.clean_name("x." + "e" * 5000)
    assert len(name) <= upload.NAME_MAX_CHARS
    assert len(upload.clean_name("z" * 100_000)) == upload.NAME_MAX_CHARS


def test_whatever_goes_in_what_comes_out_is_one_safe_component():
    # The property the adapter relies on, over a spread of hostile input.
    pieces = ["..", ".", "/", "\\", "\x00", "\n", " ", "-", "a", "Z", "9", "_", "é",
              "\uff0f", "\u2024", "\u202e", "CON", ".git", "~", "$(x)", ":", "*"]
    for combo in itertools.product(pieces, repeat=3):
        name = upload.clean_name("".join(combo))
        assert _SAFE.fullmatch(name), (combo, name)
        assert name not in (".", "..") and "/" not in name and "\\" not in name
        assert not name.endswith(".") and len(name) <= upload.NAME_MAX_CHARS
        assert name.split(".")[0].upper() not in upload.DEVICE_NAMES


def test_candidates_number_a_clash_before_the_extension():
    names = list(itertools.islice(upload.candidates("photo.jpg"), 4))
    assert names == ["photo.jpg", "photo-1.jpg", "photo-2.jpg", "photo-3.jpg"]
    names = list(itertools.islice(upload.candidates("archive.tar.gz"), 2))
    assert names == ["archive.tar.gz", "archive.tar-1.gz"]
    names = list(itertools.islice(upload.candidates("README"), 2))
    assert names == ["README", "README-1"]


def test_candidates_stop_and_stay_within_the_length_cap():
    names = list(upload.candidates("photo.jpg"))
    assert len(names) == upload.CLASH_TRIES + 1
    longest = upload.clean_name("a" * 5000 + ".jpeg")
    for name in upload.candidates(longest):
        assert len(name) <= upload.NAME_MAX_CHARS and name.endswith(".jpeg")
        assert _SAFE.fullmatch(name)


# --------------------------------------------------------------------------
# Saving.
# --------------------------------------------------------------------------

def test_the_file_goes_to_the_uploads_directory_of_the_journals_folder(tmp_path):
    saver = FakeSaver()
    res = _save(_store(tmp_path), saver, name="../../made-up photo.jpg", data=b"12345")
    assert res.ok is True
    assert res.name == "made-up_photo.jpg"
    assert res.path == f"{_FOLDER}/.crr-uploads/made-up_photo.jpg"
    assert res.bytes == 5
    folder, uploads_dir, offered, data = saver.calls[0]
    assert (folder, uploads_dir, data) == (_FOLDER, ".crr-uploads", b"12345")
    assert offered[0] == "made-up_photo.jpg"
    assert all(_SAFE.fullmatch(name) for name in offered)


def test_a_taken_name_gets_a_number(tmp_path):
    saver = FakeSaver(taken={"photo.jpg", "photo-1.jpg"})
    res = _save(_store(tmp_path), saver, name="photo.jpg")
    assert res.ok and res.name == "photo-2.jpg"
    assert res.path == f"{_FOLDER}/.crr-uploads/photo-2.jpg"
    assert "photo-2.jpg" in res.message


def test_it_works_for_a_session_that_is_not_in_tmux_and_one_with_no_conversation(tmp_path):
    assert _save(_store(tmp_path, tmux_session=None), FakeSaver()).ok
    assert _save(_store(tmp_path, claude=False), FakeSaver()).ok


def test_one_log_line_per_saved_file_without_its_content(tmp_path):
    lines = []
    _save(_store(tmp_path), FakeSaver(), name="photo.jpg", data=b"SECRET-BYTES",
          log=lines.append)
    assert lines == [f"session-upload {_NOW} pid={_PID} sid={_SID[:8]} "
                     "name=photo.jpg bytes=12"]
    lines.clear()
    _save(_store(tmp_path), FakeSaver(status="denied"), log=lines.append)
    assert lines == []


@pytest.mark.parametrize("kw,needle", [
    ({"upload_enabled": False}, "session_upload"),
    ({"login_enabled": False}, "dashboard login"),
])
def test_the_switch_and_the_login_are_checked_before_anything_else(tmp_path, kw, needle):
    saver = FakeSaver()
    res = _save(_store(tmp_path), saver, **kw)
    assert res.ok is False and needle in res.message
    assert (res.path, res.name, res.bytes) == (None, None, None)
    assert saver.calls == []


def test_the_login_refusal_is_the_one_the_route_gives(tmp_path):
    res = _save(_store(tmp_path), FakeSaver(), login_enabled=False)
    assert res.message == upload.LOGIN_REQUIRED


@pytest.mark.parametrize("data,needle", [
    (b"", "empty"),
    (b"x" * 1001, "1001 bytes"),
    ("text", "bytes"),
    (None, "bytes"),
])
def test_the_size_is_checked_again_here(tmp_path, data, needle):
    saver = FakeSaver()
    res = _save(_store(tmp_path), saver, data=data, max_bytes=1000)
    assert res.ok is False and needle in res.message
    assert saver.calls == []
    assert _save(_store(tmp_path), FakeSaver(), data=b"x" * 1000, max_bytes=1000).ok


def test_the_size_refusal_names_the_setting(tmp_path):
    res = _save(_store(tmp_path), FakeSaver(), data=b"x" * 1001, max_bytes=1000)
    assert "upload_max_bytes" in res.message and "1000" in res.message


def test_a_pid_with_no_journal_entry_is_refused(tmp_path):
    saver = FakeSaver()
    res = _save(JournalStore(tmp_path), saver)
    assert res.ok is False and "no longer tracked" in res.message
    assert saver.calls == []


def test_an_unreadable_journal_entry_is_refused(tmp_path):
    store = _store(tmp_path)
    store.path_for(_PID).write_text("{ not json")
    saver = FakeSaver()
    res = _save(store, saver)
    assert res.ok is False and "could not be read" in res.message
    assert saver.calls == []


@pytest.mark.parametrize("cwd", ["relative/path", "", "~/proj"])
def test_a_journaled_folder_that_is_not_absolute_is_refused(tmp_path, cwd):
    saver = FakeSaver()
    res = _save(_store(tmp_path, cwd=cwd), saver)
    assert res.ok is False and saver.calls == []


@pytest.mark.parametrize("status,needle", [
    ("no-folder", "no longer there"),
    ("not-a-folder", "not a directory"),
    ("blocked", ".crr-uploads"),
    ("denied", "permission"),
    ("full", "space"),
    ("taken", "already"),
    ("unsupported", "cannot"),
    ("failed", "could not be written"),
    ("something-new", "could not be written"),   # an answer this build does not know
])
def test_every_way_the_write_can_end_without_a_file_is_a_refusal(tmp_path, status, needle):
    res = _save(_store(tmp_path), FakeSaver(status=status))
    assert res.ok is False and needle in res.message
    assert (res.path, res.name, res.bytes) == (None, None, None)


def test_a_saver_that_names_a_file_it_was_not_offered_is_not_believed(tmp_path):
    class Lying(FakeSaver):
        def save(self, folder, uploads_dir, names, data):
            return UploadRun("saved", "../../elsewhere")

    res = _save(_store(tmp_path), Lying())
    assert res.ok is False and res.path is None


def test_no_refusal_repeats_the_name_that_was_sent(tmp_path):
    hostile = "<script>made-up</script>\x1b[2J.txt"
    for saver in (FakeSaver(status="denied"), FakeSaver(status="blocked")):
        res = _save(_store(tmp_path), saver, name=hostile)
        assert "<script>" not in res.message and "\x1b" not in res.message
