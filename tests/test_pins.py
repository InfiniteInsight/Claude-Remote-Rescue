"""Pinned folders (core/pins): the New session picker's own bookmarks.

A crr-owned JSON store in the state dir, like ``exclusions.json``: an
ordered list of absolute paths, stamped with a version, written atomically,
and never half-read. The store only remembers; whether a pinned folder is
still there is asked of the ``DirectoryBrowser`` port each time it is
listed, and a folder that has gone stays listed so it can be unpinned.
"""

import json

import pytest

from crr.core import contracts, pins
from crr.core.ports import DirListing


class FakeBrowser:
    def __init__(self, dirs=(), unknown=()):
        self._dirs = set(dirs)
        self._unknown = set(unknown)

    def is_dir(self, path):
        if path in self._unknown:
            return None
        return path in self._dirs

    def subdirs(self, path):
        return DirListing("ok", ())


_DIRS = FakeBrowser(dirs={"/home/u/a", "/home/u/b", "/home/u/c", "/srv/x", "/"})


def _raw(tmp_path):
    return json.loads((tmp_path / pins.FILENAME).read_text(encoding="utf-8"))


# --- the store -------------------------------------------------------------

def test_store_version_constant_is_declared_in_contracts():
    assert contracts.PINS_STORE_VERSION == 1


def test_an_absent_file_is_no_pins_and_not_degraded(tmp_path):
    store = pins.PinStore(tmp_path)
    assert store.read() == []
    assert store.is_degraded() is False


def test_pin_appends_in_order_and_stamps_the_version(tmp_path):
    store = pins.PinStore(tmp_path)
    for path in ("/home/u/b", "/home/u/a", "/srv/x"):
        res = pins.pin(store, _DIRS, path, cap=20)
        assert res.ok, res.message
    assert store.read() == ["/home/u/b", "/home/u/a", "/srv/x"]
    assert _raw(tmp_path) == {"v": contracts.PINS_STORE_VERSION,
                              "dirs": ["/home/u/b", "/home/u/a", "/srv/x"]}
    # A second store object reads the same file.
    assert pins.PinStore(tmp_path).read() == ["/home/u/b", "/home/u/a", "/srv/x"]


def test_pin_stores_the_normalized_path_once(tmp_path):
    store = pins.PinStore(tmp_path)
    assert pins.pin(store, _DIRS, "/home/u/c/../a/", cap=20).ok
    res = pins.pin(store, _DIRS, "//home//u/a", cap=20)
    assert res.ok and "already" in res.message
    assert store.read() == ["/home/u/a"]


@pytest.mark.parametrize("path", ["relative", "", "~", "~/a", None, 5, ["/home/u/a"],
                                  "/has\x00nul", "/" + "x" * 5000])
def test_pin_refuses_anything_but_an_absolute_path(tmp_path, path):
    store = pins.PinStore(tmp_path)
    res = pins.pin(store, _DIRS, path, cap=20)
    assert not res.ok
    assert not (tmp_path / pins.FILENAME).exists()


def test_pin_refuses_a_folder_that_is_not_there_or_cannot_be_confirmed(tmp_path):
    store = pins.PinStore(tmp_path)
    assert not pins.pin(store, _DIRS, "/home/u/gone", cap=20).ok
    res = pins.pin(store, FakeBrowser(unknown={"/mnt/flaky"}), "/mnt/flaky", cap=20)
    assert not res.ok and "cannot confirm" in res.message
    assert store.read() == []


def test_pin_refuses_past_the_cap_and_names_the_setting(tmp_path):
    store = pins.PinStore(tmp_path)
    assert pins.pin(store, _DIRS, "/home/u/a", cap=2).ok
    assert pins.pin(store, _DIRS, "/home/u/b", cap=2).ok
    res = pins.pin(store, _DIRS, "/home/u/c", cap=2)
    assert not res.ok and "new_session_pin_cap" in res.message and "2" in res.message
    assert store.read() == ["/home/u/a", "/home/u/b"]
    # Re-pinning one that is already there is still fine at the cap.
    assert pins.pin(store, _DIRS, "/home/u/a", cap=2).ok


def test_unpin_removes_exactly_that_path_and_keeps_the_order(tmp_path):
    store = pins.PinStore(tmp_path)
    for path in ("/home/u/a", "/home/u/b", "/home/u/c"):
        pins.pin(store, _DIRS, path, cap=20)
    res = pins.unpin(store, "/home/u/b/")
    assert res.ok
    assert store.read() == ["/home/u/a", "/home/u/c"]


def test_unpin_works_for_a_folder_that_no_longer_exists(tmp_path):
    # The whole reason a vanished pin stays listed.
    store = pins.PinStore(tmp_path)
    store.write(["/home/u/gone", "/home/u/a"])
    assert pins.unpin(store, "/home/u/gone").ok
    assert store.read() == ["/home/u/a"]


def test_unpin_of_a_path_that_is_not_pinned_is_a_quiet_success(tmp_path):
    store = pins.PinStore(tmp_path)
    store.write(["/home/u/a"])
    res = pins.unpin(store, "/home/u/b")
    assert res.ok and "not pinned" in res.message
    assert store.read() == ["/home/u/a"]


@pytest.mark.parametrize("path", ["relative", "", None, 5, "/has\x00nul"])
def test_unpin_refuses_a_path_it_cannot_read_as_one(tmp_path, path):
    store = pins.PinStore(tmp_path)
    store.write(["/home/u/a"])
    assert not pins.unpin(store, path).ok
    assert store.read() == ["/home/u/a"]


# --- listing: a pin that has gone is still shown, flagged -----------------

def test_listing_flags_each_pin_with_whether_the_folder_is_still_there(tmp_path):
    store = pins.PinStore(tmp_path)
    store.write(["/home/u/a", "/home/u/gone", "/mnt/flaky"])
    rows, degraded = pins.listing(store, FakeBrowser(dirs={"/home/u/a"}, unknown={"/mnt/flaky"}))
    assert rows == [
        {"path": "/home/u/a", "exists": True},
        {"path": "/home/u/gone", "exists": False},      # still listed, so it can be unpinned
        {"path": "/mnt/flaky", "exists": None},         # could not tell is not "gone"
    ]
    assert degraded is False


# --- a file crr cannot understand -----------------------------------------

@pytest.mark.parametrize("content", [
    "{not json",
    "[]",
    '"a string"',
    json.dumps({"v": 99, "dirs": ["/home/u/a"]}),            # from the future
    json.dumps({"v": True, "dirs": ["/home/u/a"]}),
    json.dumps({"v": 1}),                                     # no list at all
    json.dumps({"v": 1, "dirs": "/home/u/a"}),
    json.dumps({"v": 1, "dirs": ["relative"]}),
    json.dumps({"v": 1, "dirs": ["/home/u/a", 5]}),
    json.dumps({"v": 1, "dirs": ["/home/u/a/../b"]}),         # not in stored (normal) form
    json.dumps({"v": 1, "dirs": ["/home/u/a", "/home/u/a"]}),
])
def test_an_unreadable_file_is_degraded_reads_empty_and_is_never_overwritten(tmp_path, content):
    path = tmp_path / pins.FILENAME
    path.write_text(content, encoding="utf-8")
    store = pins.PinStore(tmp_path)
    assert store.is_degraded() is True
    assert store.read() == []
    rows, degraded = pins.listing(store, _DIRS)
    assert rows == [] and degraded is True
    # Neither a pin nor an unpin may replace a file crr could not read: it
    # would destroy pins it never saw.
    for res in (pins.pin(store, _DIRS, "/home/u/a", cap=20), pins.unpin(store, "/home/u/a")):
        assert not res.ok and pins.FILENAME in res.message
    assert path.read_text(encoding="utf-8") == content


def test_an_unstamped_file_reads_as_version_one(tmp_path):
    # The rule every dashboard store follows (contracts.store_version_ok).
    (tmp_path / pins.FILENAME).write_text(json.dumps({"dirs": ["/home/u/a"]}), encoding="utf-8")
    store = pins.PinStore(tmp_path)
    assert store.is_degraded() is False and store.read() == ["/home/u/a"]


def test_a_write_leaves_no_temp_file_behind(tmp_path):
    store = pins.PinStore(tmp_path)
    pins.pin(store, _DIRS, "/home/u/a", cap=20)
    assert sorted(p.name for p in tmp_path.iterdir()) == [pins.FILENAME]
