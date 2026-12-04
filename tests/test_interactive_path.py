"""interactive_path.json in the state dir (#205) — the adapter.

`crr claude-launch` / `crr claude-resume` run from the shim's `claude`
wrapper in a fully started interactive shell, and record that shell's PATH
here. `_real_tmux` reads it back to give revivals the owner's tools. The
read sits on every revival's path, so it must never raise; the write sits in
front of every claude launch, so a failure there is the caller's to swallow.
"""

import json
import os

import pytest

from crr.adapters import interactive_path
from crr.core import contracts
from crr.core import revive_path

NOW = "2026-12-04T10:00:00+00:00"


def _stored(sd):
    return json.loads((sd / revive_path.FILENAME).read_text(encoding="utf-8"))


def test_record_writes_the_v1_document(tmp_path):
    assert interactive_path.record(tmp_path, "/home/u/.local/bin:.:/snap/bin::/snap/bin", NOW)
    assert _stored(tmp_path) == {
        "v": contracts.INTERACTIVE_PATH_STORE_VERSION,
        "path": ["/home/u/.local/bin", "/snap/bin"],
        "captured_at": NOW,
    }


def test_record_then_read_round_trips(tmp_path):
    interactive_path.record(tmp_path, "/usr/bin:/snap/bin", NOW)
    assert interactive_path.read(tmp_path) == ["/usr/bin", "/snap/bin"]


def test_last_writer_wins(tmp_path):
    interactive_path.record(tmp_path, "/usr/bin:/snap/bin", NOW)
    interactive_path.record(tmp_path, "/usr/bin:/home/u/.bun/bin", "2026-12-04T11:00:00+00:00")
    assert interactive_path.read(tmp_path) == ["/usr/bin", "/home/u/.bun/bin"]
    assert _stored(tmp_path)["captured_at"] == "2026-12-04T11:00:00+00:00"


@pytest.mark.parametrize("path_env", [None, "", ".:bin:"])
def test_record_with_nothing_usable_keeps_the_previous_capture(tmp_path, path_env):
    interactive_path.record(tmp_path, "/usr/bin:/snap/bin", NOW)
    assert interactive_path.record(tmp_path, path_env, "later") is False
    assert interactive_path.read(tmp_path) == ["/usr/bin", "/snap/bin"]


def test_record_leaves_no_temp_files_behind(tmp_path):
    for i in range(3):
        interactive_path.record(tmp_path, f"/usr/bin:/opt/{i}/bin", NOW)
    assert sorted(p.name for p in tmp_path.iterdir()) == [revive_path.FILENAME]


def test_record_creates_a_missing_state_dir(tmp_path):
    sd = tmp_path / "state" / "crr"
    interactive_path.record(sd, "/usr/bin", NOW)
    assert interactive_path.read(sd) == ["/usr/bin"]


def test_record_raises_when_the_state_dir_cannot_be_written(tmp_path):
    # Raises rather than swallowing: the CLI owns the best-effort policy,
    # and a test of the adapter should see a real failure as one.
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    with pytest.raises(OSError):
        interactive_path.record(blocker, "/usr/bin", NOW)


def test_read_is_none_without_a_capture(tmp_path):
    assert interactive_path.read(tmp_path) is None
    assert interactive_path.read(tmp_path / "missing") is None


@pytest.mark.parametrize("content", [
    "",
    "{not json",
    "[" * 100_000,                                  # nests deeper than json can parse
    json.dumps({"v": 99, "path": ["/usr/bin"], "captured_at": NOW}),
    json.dumps({"v": 1, "path": ["bin"], "captured_at": NOW}),
])
def test_read_is_none_for_a_capture_it_cannot_use(tmp_path, content):
    (tmp_path / revive_path.FILENAME).write_text(content, encoding="utf-8")
    assert interactive_path.read(tmp_path) is None


def test_read_is_none_for_undecodable_bytes(tmp_path):
    (tmp_path / revive_path.FILENAME).write_bytes(b"\xff\xfe\x00garbage")
    assert interactive_path.read(tmp_path) is None


def test_read_is_none_when_the_store_is_a_directory(tmp_path):
    (tmp_path / revive_path.FILENAME).mkdir()
    assert interactive_path.read(tmp_path) is None


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0,
                    reason="file modes (root reads anything)")
def test_read_is_none_for_an_unreadable_file(tmp_path):
    interactive_path.record(tmp_path, "/usr/bin", NOW)
    target = tmp_path / revive_path.FILENAME
    target.chmod(0)
    try:
        assert interactive_path.read(tmp_path) is None
    finally:
        target.chmod(0o600)
