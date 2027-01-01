"""Claude Code's user settings file, as crr reads and writes it (#170).

``~/.claude/settings.json`` belongs to the user. crr writes it from exactly
one command, ``crr hooks``, and this adapter is the only code that does.
What it must never do: replace a file it could not fully understand, turn a
link into a plain file, widen a file's permissions, write over a change made
since it read, or leave the owner without the bytes they had before.

Every path here is under pytest's ``tmp_path``. Nothing reads or writes the
real ``~/.claude``.
"""

import json
import os
import stat
import sys

import pytest

from crr.adapters import claude_settings
from crr.core import journal

_POSIX = pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes and links")


@pytest.fixture
def home(tmp_path):
    (tmp_path / ".claude").mkdir()
    return tmp_path


def _path(home):
    return home / ".claude" / "settings.json"


def _put(home, text, mode=0o644):
    path = _path(home)
    path.write_bytes(text if isinstance(text, bytes) else text.encode())
    os.chmod(path, mode)
    return path


def _tree(home):
    """Every file under the home with its bytes: what 'nothing changed' means."""
    return {str(p.relative_to(home)): (p.read_bytes() if p.is_file() else None,
                                      p.is_symlink())
            for p in sorted(home.rglob("*"))}


# --- where the file is ----------------------------------------------------------

def test_the_file_is_in_the_users_claude_directory(tmp_path):
    assert claude_settings.settings_path({}, tmp_path) == tmp_path / ".claude" / "settings.json"


def test_claude_config_dir_moves_it(tmp_path):
    env = {"CLAUDE_CONFIG_DIR": str(tmp_path / "elsewhere")}
    assert claude_settings.settings_path(env, tmp_path) == tmp_path / "elsewhere" / "settings.json"


def test_a_blank_claude_config_dir_is_not_a_directory(tmp_path):
    env = {"CLAUDE_CONFIG_DIR": "  "}
    assert claude_settings.settings_path(env, tmp_path) == tmp_path / ".claude" / "settings.json"


# --- reading --------------------------------------------------------------------

def test_no_claude_directory_is_its_own_answer(tmp_path):
    got = claude_settings.read(tmp_path / ".claude" / "settings.json")
    assert got.state == claude_settings.NO_DIR
    assert got.data is None and ".claude" in got.detail


def test_no_file_reads_as_empty_settings(home):
    got = claude_settings.read(_path(home))
    assert (got.state, got.data, got.raw) == (claude_settings.MISSING, {}, None)


def test_a_good_file_is_read_with_its_bytes(home):
    text = '{\n  "model": "opus",\n  "env": {"A": "ü"}\n}\n'
    got = claude_settings.read(_put(home, text))
    assert got.state == claude_settings.OK
    assert got.data == {"model": "opus", "env": {"A": "ü"}}
    assert list(got.data) == ["model", "env"]
    assert got.raw == text.encode()


@pytest.mark.parametrize("text, why", [
    ("", "not valid JSON"),
    ("   ", "not valid JSON"),
    ("{", "not valid JSON"),
    ('{"a": 1,}', "not valid JSON"),
    ('{"a": 1} trailing', "not valid JSON"),
    ('// a comment\n{"a": 1}', "not valid JSON"),
    (b'\xef\xbb\xbf{"a": 1}', "not valid JSON"),             # a BOM
    (b'{"a": "\xff"}', "not UTF-8"),
    ("[]", "not a JSON object"),
    ('"settings"', "not a JSON object"),
    ("null", "not a JSON object"),
    ("3", "not a JSON object"),
    ('{"a": 1, "a": 2}', "twice"),
    ('{"hooks": {"Stop": [], "Stop": []}}', "twice"),
    ('{"a": NaN}', "not valid JSON"),
    ('{"a": Infinity}', "not valid JSON"),
    ('{"a": -Infinity}', "not valid JSON"),
    ('{"a": 1e999}', "written back unchanged"),               # parses as infinity
    ('{"a": "\\ud800"}', "written back unchanged"),            # a lone surrogate
    ('{"a": ' + "[" * 100_000 + "]" * 100_000 + "}", "not valid JSON"),
])
def test_a_file_crr_cannot_fully_understand_is_unusable(home, text, why):
    got = claude_settings.read(_put(home, text))
    assert got.state == claude_settings.UNUSABLE
    assert got.data is None
    assert why in got.detail


def test_a_directory_where_the_file_goes_is_unusable(home):
    _path(home).mkdir()
    got = claude_settings.read(_path(home))
    assert got.state == claude_settings.UNUSABLE and "not a regular file" in got.detail


@_POSIX
def test_a_dangling_link_is_unusable_not_missing(home):
    _path(home).symlink_to(home / "dotfiles" / "gone.json")
    got = claude_settings.read(_path(home))
    assert got.state == claude_settings.UNUSABLE and "link" in got.detail


@_POSIX
def test_a_fifo_is_refused_without_being_opened(home):
    os.mkfifo(_path(home))
    got = claude_settings.read(_path(home))      # opening it would block forever
    assert got.state == claude_settings.UNUSABLE and "not a regular file" in got.detail


@_POSIX
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads anything")
def test_a_file_that_cannot_be_read_is_unusable(home):
    path = _put(home, "{}", mode=0o000)
    got = claude_settings.read(path)
    assert got.state == claude_settings.UNUSABLE and "could not be read" in got.detail


# --- writing --------------------------------------------------------------------

def test_write_replaces_the_file_and_keeps_one_backup_of_the_original(home):
    original = '{"model": "opus"}\n'
    path = _put(home, original)
    got = claude_settings.read(path)
    backup = claude_settings.write(got, {"model": "opus", "hooks": {"SessionEnd": []}})
    assert backup == home / ".claude" / "settings.json.crr-backup"
    assert backup.read_text() == original
    assert json.loads(path.read_text()) == {"model": "opus", "hooks": {"SessionEnd": []}}
    assert sorted(p.name for p in (home / ".claude").iterdir()) == [
        "settings.json", "settings.json.crr-backup"]          # no temp file left


def test_the_backup_is_made_once_and_never_overwritten(home):
    path = _put(home, '{"first": true}')
    claude_settings.write(claude_settings.read(path), {"second": True})
    again = claude_settings.write(claude_settings.read(path), {"third": True})
    assert again is None
    assert json.loads((home / ".claude" / "settings.json.crr-backup").read_text()) == {"first": True}
    assert json.loads(path.read_text()) == {"third": True}


def test_key_order_and_non_ascii_text_survive(home):
    path = _put(home, "{}")
    data = {"zeta": 1, "alpha": {"naïve": "日本語", "b": [3, 1, 2]}, "mid": None}
    claude_settings.write(claude_settings.read(path), data)
    text = path.read_text(encoding="utf-8")
    assert "日本語" in text and "naïve" in text                 # not \\u-escaped
    back = json.loads(text)
    assert back == data and list(back) == ["zeta", "alpha", "mid"]


@_POSIX
@pytest.mark.parametrize("mode", [0o600, 0o640, 0o644])
def test_the_files_permissions_are_kept(home, mode):
    path = _put(home, '{"env": {"TOKEN": "secret"}}', mode=mode)
    old_umask = os.umask(0o000)                  # a loose umask must not widen it
    try:
        backup = claude_settings.write(claude_settings.read(path), {"x": 1})
    finally:
        os.umask(old_umask)
    assert stat.S_IMODE(path.stat().st_mode) == mode
    assert stat.S_IMODE(backup.stat().st_mode) == mode     # the backup holds the same secrets


@_POSIX
def test_a_tight_umask_does_not_narrow_the_file_either(home):
    # Kept means kept: a 0644 file other tools read stays readable to them.
    path = _put(home, "{}", mode=0o644)
    old_umask = os.umask(0o077)
    try:
        backup = claude_settings.write(claude_settings.read(path), {"x": 1})
    finally:
        os.umask(old_umask)
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    assert stat.S_IMODE(backup.stat().st_mode) == 0o644


@_POSIX
def test_a_read_only_file_is_refused_and_untouched(home):
    # The owner marked it read-only. A rename would replace it anyway (that
    # needs only the directory), so this has to be checked, not attempted.
    path = _put(home, '{"model": "opus"}', mode=0o444)
    before = _tree(home)
    with pytest.raises(claude_settings.SettingsError, match="read-only"):
        claude_settings.write(claude_settings.read(path), {"x": 1})
    assert _tree(home) == before
    assert stat.S_IMODE(path.stat().st_mode) == 0o444


@_POSIX
def test_a_linked_file_stays_a_link_and_its_target_is_what_changes(home):
    # A dotfiles manager keeps the real file elsewhere.
    real = home / "dotfiles" / "claude-settings.json"
    real.parent.mkdir()
    real.write_text('{"model": "opus"}')
    os.chmod(real, 0o600)
    _path(home).symlink_to(real)

    got = claude_settings.read(_path(home))
    assert got.state == claude_settings.OK and got.data == {"model": "opus"}
    backup = claude_settings.write(got, {"model": "opus", "x": 1})

    assert _path(home).is_symlink() and os.readlink(_path(home)) == str(real)
    assert json.loads(real.read_text()) == {"model": "opus", "x": 1}
    assert stat.S_IMODE(real.stat().st_mode) == 0o600
    # The backup sits beside the name the user knows, not in their dotfiles.
    assert backup == home / ".claude" / "settings.json.crr-backup"
    assert not backup.is_symlink() and json.loads(backup.read_text()) == {"model": "opus"}
    assert sorted(p.name for p in real.parent.iterdir()) == ["claude-settings.json"]


@_POSIX
def test_a_linked_claude_directory_works_like_a_plain_one(tmp_path):
    real = tmp_path / "config" / "claude"
    real.mkdir(parents=True)
    (real / "settings.json").write_text("{}")
    (tmp_path / ".claude").symlink_to(real)
    path = tmp_path / ".claude" / "settings.json"
    claude_settings.write(claude_settings.read(path), {"x": 1})
    assert (tmp_path / ".claude").is_symlink()
    assert json.loads((real / "settings.json").read_text()) == {"x": 1}


def test_a_file_changed_since_it_was_read_is_refused(home):
    path = _put(home, '{"model": "opus"}')
    got = claude_settings.read(path)
    path.write_text('{"model": "sonnet"}')        # Claude Code, or the owner, got there first
    before = _tree(home)
    with pytest.raises(claude_settings.SettingsError, match="changed"):
        claude_settings.write(got, {"model": "opus", "x": 1})
    assert _tree(home) == before


def test_a_missing_file_is_created_private_with_no_backup(home):
    got = claude_settings.read(_path(home))
    assert claude_settings.write(got, {"hooks": {}}) is None
    assert json.loads(_path(home).read_text()) == {"hooks": {}}
    assert [p.name for p in (home / ".claude").iterdir()] == ["settings.json"]
    if sys.platform != "win32":
        assert stat.S_IMODE(_path(home).stat().st_mode) == 0o600


def test_a_file_that_appeared_since_the_read_is_refused(home):
    got = claude_settings.read(_path(home))
    _put(home, '{"made": "meanwhile"}')
    before = _tree(home)
    with pytest.raises(claude_settings.SettingsError, match="changed"):
        claude_settings.write(got, {"x": 1})
    assert _tree(home) == before


def test_nothing_is_written_where_nothing_usable_was_read(home, tmp_path):
    unusable = claude_settings.read(_put(home, "not json"))
    no_dir = claude_settings.read(tmp_path / "nowhere" / "settings.json")
    before = _tree(home)
    for got in (unusable, no_dir):
        with pytest.raises(claude_settings.SettingsError):
            claude_settings.write(got, {"x": 1})
    assert _tree(home) == before
    assert not (tmp_path / "nowhere").exists()              # and no directory is created


def test_only_an_object_is_ever_written(home):
    got = claude_settings.read(_put(home, "{}"))
    for bad in ([], "x", None):
        with pytest.raises(claude_settings.SettingsError):
            claude_settings.write(got, bad)
    assert _path(home).read_text() == "{}"


def test_a_failed_write_leaves_the_original_and_says_so(home, monkeypatch):
    path = _put(home, '{"model": "opus"}')
    got = claude_settings.read(path)

    def full_disk(*a, **k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(claude_settings, "write_json_atomic", full_disk)
    with pytest.raises(claude_settings.SettingsError, match="No space left"):
        claude_settings.write(got, {"x": 1})
    assert path.read_text() == '{"model": "opus"}'


def test_no_backup_means_no_write(home, monkeypatch):
    path = _put(home, '{"model": "opus"}')
    got = claude_settings.read(path)

    def refuse(*a, **k):
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(claude_settings.os, "open", refuse)
    with pytest.raises(claude_settings.SettingsError, match="backup"):
        claude_settings.write(got, {"x": 1})
    monkeypatch.undo()
    assert path.read_text() == '{"model": "opus"}'
    assert [p.name for p in (home / ".claude").iterdir()] == ["settings.json"]


def test_something_else_at_the_backups_name_is_left_alone(home):
    # Whatever is there, it is not crr's to replace. The write goes ahead:
    # the owner already has a file by that name to go back to.
    path = _put(home, '{"model": "opus"}')
    theirs = home / ".claude" / "settings.json.crr-backup"
    theirs.write_text("the owner's own copy")
    assert claude_settings.write(claude_settings.read(path), {"x": 1}) is None
    assert theirs.read_text() == "the owner's own copy"
    assert json.loads(path.read_text()) == {"x": 1}


# --- the shared atomic writer's new argument ------------------------------------

@_POSIX
def test_write_json_atomic_can_fix_the_mode_whatever_the_umask(tmp_path):
    target = tmp_path / "x.json"
    old_umask = os.umask(0o000)
    try:
        journal.write_json_atomic(target, {"a": 1}, mode=0o600)
        plain = tmp_path / "y.json"
        journal.write_json_atomic(plain, {"a": 1})
    finally:
        os.umask(old_umask)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert stat.S_IMODE(plain.stat().st_mode) == 0o666       # unchanged: the umask decides
    assert json.loads(target.read_text()) == {"a": 1}
    assert sorted(p.name for p in tmp_path.iterdir()) == ["x.json", "y.json"]


@_POSIX
def test_write_json_atomic_with_a_mode_does_not_write_through_a_planted_link(tmp_path):
    victim = tmp_path / "victim.txt"
    victim.write_text("precious")
    (tmp_path / ".x.json.tmp").symlink_to(victim)
    with pytest.raises(OSError):
        journal.write_json_atomic(tmp_path / "x.json", {"a": 1}, mode=0o600)
    assert victim.read_text() == "precious"
