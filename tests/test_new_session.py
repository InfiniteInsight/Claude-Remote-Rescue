"""New-session tests (core/new_session): pick a folder, start claude in it.

Two halves, both driven by fakes so nothing here touches a real filesystem
or a real tmux:

- ``browse`` — the directory listing behind the dashboard's folder picker
  (``GET /api/dirs``). Directories only, an honest ``truncated`` flag, and
  the three failures kept apart (bad path / not a directory / unreadable).
- ``start`` — a brand-new ``claude --session-id <uuid>`` in a detached tmux
  session, journaled under its live pane pid so every existing card op
  (Kick, Close, Reopen) works on it exactly as on a revived session.

Paths are POSIX strings on every platform: crr's session hosts are POSIX
(Linux, WSL, macOS), and the core uses ``posixpath`` so these tests mean the
same thing on the Windows CI runner.
"""

import pytest

from crr.core import contracts, new_session
from crr.core.archive import ArchiveStore
from crr.core.classifier import LIVE, classify
from crr.core.journal import JournalStore, new_entry
from crr.core.ports import DirListing

_NOW = "2026-12-31T00:00:00+00:00"
_SID = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
_NAME = f"crr-{_SID}"
# The limits ``start`` requires from its caller (config keys in production).
_LIMITS = {"prompt_max_bytes": 8000, "max_live": 8}


class FakeBrowser:
    """A directory tree as ``{path: [child names]}``; ``denied`` paths exist
    but cannot be read, ``unknown`` paths cannot even be stat'ed."""

    def __init__(self, tree, denied=(), unknown=()):
        self._tree = {k: list(v) for k, v in tree.items()}
        self._denied = set(denied)
        self._unknown = set(unknown)

    def is_dir(self, path):
        if path in self._unknown:
            return None
        return path in self._tree or path in self._denied

    def subdirs(self, path):
        if path in self._denied:
            return DirListing("denied", ())
        if path not in self._tree:
            return DirListing("missing", ())
        return DirListing("ok", tuple(self._tree[path]))


class FakeTrust:
    def __init__(self, answers):
        self._answers = dict(answers)

    def trusted(self, path):
        return self._answers.get(path)


class FakeBoot:
    def current(self):
        return "current-boot"


class FakeProbe:
    def is_alive(self, pid):
        return True

    def has_controlling_tty(self, pid):
        return True


class FakeTmux:
    def __init__(self, live=(), fail_spawn=False, session_pids=None):
        self._live = None if live is None else set(live)
        self.created = []
        self._fail_spawn = fail_spawn
        self._session_pids = dict(session_pids or {})

    def list_sessions(self):
        return None if self._live is None else set(self._live)

    def new_detached_session(self, name, cwd, argv):
        if self._live is None:
            raise AssertionError("must not spawn while tmux liveness is unknown")
        if self._fail_spawn:
            raise RuntimeError("tmux new-session boom")
        self.created.append((name, cwd, list(argv)))
        self._live.add(name)

    def session_pid(self, name):
        return self._session_pids.get(name)

    def die(self, name):
        self._live.discard(name)


_TREE = {
    "/": ["home", "srv"],
    "/home": ["u"],
    "/home/u": ["projects", ".config", "Zeta", "alpha"],
    "/home/u/projects": ["crr", "site"],
    "/home/u/projects/crr": [],
    "/home/u/projects/site": [],
    "/home/u/.config": [],
    "/home/u/Zeta": [],
    "/home/u/alpha": [],
    "/srv": [],
}


_DIR_LIMITS = {"prompt_max_bytes": 8000, "max_live": 8, "live": 0}


def _browse(path, **kw):
    kw.setdefault("home", "/home/u")
    kw.setdefault("show_hidden", False)
    kw.setdefault("cap", 500)
    kw.setdefault("limits", _DIR_LIMITS)
    kw.setdefault("prompt", "login-required")
    kw.setdefault("clone", "login-required")
    return new_session.browse(FakeBrowser(_TREE, denied={"/root"}), path, **kw)


# --- normalize_dir ---------------------------------------------------------

@pytest.mark.parametrize("raw, want", [
    ("/home/u", "/home/u"),
    ("/home/u/", "/home/u"),
    ("/home/u/projects/../alpha", "/home/u/alpha"),
    ("//home//u", "/home/u"),
    ("/", "/"),
])
def test_normalize_dir_cleans_an_absolute_path(raw, want):
    assert new_session.normalize_dir(raw) == want


@pytest.mark.parametrize("raw", ["relative/dir", "", "~", "~/projects", "C:\\Users\\u",
                                 "/has\x00nul", 42, None, ["/home"]])
def test_normalize_dir_rejects_anything_but_an_absolute_path(raw):
    with pytest.raises(new_session.PathError) as exc:
        new_session.normalize_dir(raw)
    assert exc.value.status == 400


def test_normalize_dir_rejects_an_absurdly_long_path():
    with pytest.raises(new_session.PathError):
        new_session.normalize_dir("/" + "a" * 5000)


# --- browse ----------------------------------------------------------------

def test_browse_lists_subdirectories_sorted_case_insensitively():
    out = _browse("/home/u")
    assert out["path"] == "/home/u"
    assert out["parent"] == "/home"
    assert [e["name"] for e in out["entries"]] == ["alpha", "projects", "Zeta"]
    assert out["entries"][1] == {"name": "projects", "path": "/home/u/projects"}
    assert out["truncated"] is False
    contracts.validate_dirs_payload(out)


def test_browse_hides_dot_directories_unless_asked():
    assert ".config" not in [e["name"] for e in _browse("/home/u")["entries"]]
    shown = _browse("/home/u", show_hidden=True)
    assert ".config" in [e["name"] for e in shown["entries"]]
    assert shown["hidden"] is True and _browse("/home/u")["hidden"] is False


def test_browse_defaults_to_home_when_no_path_is_given():
    assert _browse("")["path"] == "/home/u"
    assert _browse(None)["path"] == "/home/u"


def test_browse_root_has_no_parent_and_joins_children_without_a_double_slash():
    out = _browse("/")
    assert out["parent"] is None
    assert out["entries"][0] == {"name": "home", "path": "/home"}


def test_browse_reports_the_home_directory_for_a_shortcut():
    assert _browse("/srv")["home"] == "/home/u"


def test_browse_caps_the_listing_and_says_so():
    tree = {"/big": [f"d{i:03d}" for i in range(30)]}
    out = new_session.browse(FakeBrowser(tree), "/big", home="/big",
                             show_hidden=False, cap=10, limits=_DIR_LIMITS,
                             prompt="login-required", clone="off")
    assert len(out["entries"]) == 10
    assert out["truncated"] is True
    # The cap keeps the FIRST names in sort order, not an arbitrary ten.
    assert out["entries"][0]["name"] == "d000" and out["entries"][-1]["name"] == "d009"


def test_browse_rejects_a_relative_path_as_400():
    with pytest.raises(new_session.PathError) as exc:
        _browse("projects/crr")
    assert exc.value.status == 400


def test_browse_reports_a_missing_path_as_404():
    with pytest.raises(new_session.PathError) as exc:
        _browse("/no/such/dir")
    assert exc.value.status == 404


def test_browse_reports_an_unreadable_directory_as_403_without_os_detail():
    with pytest.raises(new_session.PathError) as exc:
        _browse("/root")
    assert exc.value.status == 403
    assert "errno" not in str(exc.value).lower()


def test_browse_carries_the_folder_trust_answer_tri_state():
    for answer in (True, False, None):
        out = _browse("/home/u", trust=FakeTrust({"/home/u": answer}))
        assert out["trusted"] is answer
    # No trust source wired at all is "unknown", never a fabricated yes/no.
    assert _browse("/home/u")["trusted"] is None


def test_browse_passes_suggestions_through():
    out = _browse("/home/u", suggested=["/home/u/projects/crr"])
    assert out["suggested"] == ["/home/u/projects/crr"]
    contracts.validate_dirs_payload(out)


def test_browse_carries_the_pins_the_limits_and_the_prompt_state():
    pinned = [{"path": "/home/u/projects/crr", "exists": True},
              {"path": "/home/u/gone", "exists": False},
              {"path": "/mnt/flaky", "exists": None}]
    limits = {"prompt_max_bytes": 4000, "max_live": 3, "live": None}
    out = _browse("/home/u", pinned=pinned, pinned_degraded=True, limits=limits,
                  prompt="available")
    contracts.validate_dirs_payload(out)
    assert out["contract"] == 3
    assert out["pinned"] == pinned and out["pinned_degraded"] is True
    assert out["limits"] == limits
    assert out["prompt"] == "available"
    for state in contracts.DIRS_CLONE_STATES:
        assert _browse("/home/u", clone=state)["clone"] == state
    # Nothing to say about pins is an empty list, not a missing key.
    bare = _browse("/home/u")
    assert bare["pinned"] == [] and bare["pinned_degraded"] is False


def test_browse_drops_names_that_could_not_be_a_single_path_component():
    # An adapter bug or a hostile filesystem must not smuggle a separator
    # into a "name" the page will send back as a path.
    tree = {"/x": ["ok", "a/b", "", "..", "."]}
    out = new_session.browse(FakeBrowser(tree), "/x", home="/x", show_hidden=True, cap=50,
                             limits=_DIR_LIMITS, prompt="login-required", clone="off")
    assert [e["name"] for e in out["entries"]] == ["ok"]


# --- clean_name / make_folder ----------------------------------------------

class FakeMaker:
    """Records what it was asked to create; ``answers`` maps a path to the
    state the real adapter would report (default ``"created"``)."""

    def __init__(self, answers=None):
        self.made = []
        self._answers = dict(answers or {})

    def make_dir(self, path):
        self.made.append(path)
        return self._answers.get(path, "created")


@pytest.mark.parametrize("name", [
    "proj", "my project", "a.b", ".hidden", "naïve-日本語", "x" * 255, "semi;colon",
    "#(touch PWNED)", "$(id)", "a-b", "with'quote",
])
def test_clean_name_returns_one_path_component_unchanged(name):
    assert new_session.clean_name(name) == name


@pytest.mark.parametrize("name", [
    "", ".", "..", "a/b", "/abs", "a/", "../up", "..\x00", "nul\x00byte",
    "new\nline", "tab\tin", "esc\x1b[0m", "del\x7f",
    " leading", "trailing ", "\u00a0nbsp-leading",
    "-rf", "--upload-pack=x",
    "x" * 256, "é" * 128,                    # 256 bytes: the limit is bytes
    "lone\ud800surrogate",
    5, None, ["a"], b"bytes",
])
def test_clean_name_refuses_anything_but_a_plain_single_component(name):
    with pytest.raises(new_session.FolderNameError):
        new_session.clean_name(name)


def _make(parent, name, *, maker=None, browser=None):
    maker = maker or FakeMaker()
    res = new_session.make_folder(browser or FakeBrowser(_TREE, denied={"/root"}),
                                  maker, parent=parent, name=name)
    return maker, res


def test_make_folder_creates_one_directory_inside_an_existing_folder():
    maker, res = _make("/home/u/projects", "new-thing")
    assert res.ok and res.path == "/home/u/projects/new-thing"
    assert maker.made == ["/home/u/projects/new-thing"]
    assert "/home/u/projects/new-thing" in res.message


def test_make_folder_normalizes_the_parent_and_joins_at_the_root():
    maker, res = _make("/home/u/projects/../", "x")
    assert res.ok and maker.made == ["/home/u/x"]
    maker, res = _make("/", "x")
    assert res.ok and res.path == "/x"


@pytest.mark.parametrize("parent", ["relative", "", "~", None, 5, "/has\x00nul",
                                    "/no/such/dir"])
def test_make_folder_refuses_a_parent_that_is_not_an_existing_directory(parent):
    maker, res = _make(parent, "x")
    assert not res.ok and maker.made == [] and res.path is None


def test_make_folder_refuses_when_the_parent_cannot_be_confirmed():
    maker, res = _make("/mnt/flaky", "x", browser=FakeBrowser(_TREE, unknown={"/mnt/flaky"}))
    assert not res.ok and "cannot confirm" in res.message and maker.made == []


@pytest.mark.parametrize("name", ["..", ".", "a/b", "", "../../etc", "x\x00", "-p", " x"])
def test_make_folder_refuses_a_bad_name_before_touching_the_filesystem(name):
    maker, res = _make("/home/u", name)
    assert not res.ok and maker.made == []


@pytest.mark.parametrize("state, says", [
    ("exists", "already"),
    ("missing", "no longer"),
    ("denied", "permission"),
    ("failed", "could not"),
    ("something-new", "could not"),        # an answer this build does not know is not success
])
def test_make_folder_reports_each_failure_without_os_detail(state, says):
    maker, res = _make("/home/u", "x", maker=FakeMaker({"/home/u/x": state}))
    assert not res.ok and says in res.message and res.path is None
    assert "Errno" not in res.message


# --- suggested_dirs --------------------------------------------------------

def _claude(sid=_SID):
    return {"session_id": sid, "sid_source": "injected", "started": _NOW,
            "skip_permissions": False}


def _entry(pid, cwd, updated, claude=True):
    e = new_entry(pid=pid, cwd=cwd, host="tmux", shell="zsh", boot_id="b",
                  now=updated, claude=_claude() if claude else None)
    return e


def test_suggested_dirs_are_recent_first_deduplicated_and_capped():
    entries = [
        _entry(1, "/p/old", "2026-12-01T00:00:00+00:00"),
        _entry(2, "/p/new", "2026-12-30T00:00:00+00:00"),
        _entry(3, "/p/old", "2026-12-20T00:00:00+00:00"),
        _entry(4, "/p/mid", "2026-12-10T00:00:00Z"),
    ]
    assert new_session.suggested_dirs(entries, [], cap=5) == ["/p/new", "/p/old", "/p/mid"]
    assert new_session.suggested_dirs(entries, [], cap=2) == ["/p/new", "/p/old"]


def test_suggested_dirs_include_archived_conversations_and_skip_plain_shells():
    entries = [_entry(1, "/p/shell-only", "2026-12-30T00:00:00+00:00", claude=False)]
    records = [{"v": 1, "reason": "closed", "archived_at": "2026-12-29T00:00:00+00:00",
                "entry": _entry(9, "/p/archived", "2026-11-01T00:00:00+00:00")}]
    assert new_session.suggested_dirs(entries, records, cap=5) == ["/p/archived"]


def test_suggested_dirs_filter_through_the_keep_predicate():
    entries = [_entry(1, "/p/gone", "2026-12-30T00:00:00+00:00"),
               _entry(2, "/p/here", "2026-12-01T00:00:00+00:00")]
    out = new_session.suggested_dirs(entries, [], cap=5, keep=lambda p: p == "/p/here")
    assert out == ["/p/here"]


def test_suggested_dirs_sort_an_unparseable_timestamp_last_never_first():
    entries = [_entry(1, "/p/dated", "2026-12-01T00:00:00+00:00")]
    junk = dict(_entry(2, "/p/junk", "2026-12-30T00:00:00+00:00"), updated="not-a-date")
    assert new_session.suggested_dirs([junk, *entries], [], cap=5) == ["/p/dated", "/p/junk"]


# --- launch_argv -----------------------------------------------------------

def test_launch_argv_injects_the_session_id_and_a_named_remote_control_flag():
    argv = new_session.launch_argv(_SID, "/home/u/projects/crr", remote_control=True)
    assert argv == ["claude", "--session-id", _SID, "--remote-control", "crr"]


def test_launch_argv_without_remote_control():
    assert new_session.launch_argv(_SID, "/p", remote_control=False) == [
        "claude", "--session-id", _SID]


def test_launch_argv_puts_a_first_prompt_last_as_one_element():
    prompt = 'fix "it"; $(rm -rf ~) `id`\nsecond line'
    argv = new_session.launch_argv(_SID, "/home/u/projects/crr", remote_control=True,
                                   prompt=prompt)
    assert argv == ["claude", "--session-id", _SID, "--remote-control", "crr", prompt]
    assert new_session.launch_argv(_SID, "/p", remote_control=False, prompt=prompt) == [
        "claude", "--session-id", _SID, prompt]


# --- clean_prompt ----------------------------------------------------------

@pytest.mark.parametrize("prompt", [
    "hello",
    'quotes "double" and \'single\'',
    "$(id) `id` ${HOME} ; rm -rf / && true | cat > /dev/null",
    "two\nlines\r\nand\ta tab",
    "  leading and trailing space  ",
    "ends with a semicolon;",
    "ends with a backslash\\",
    "#{pane_pid} #(date) %s %%",
    "unicode: naïve 日本語 🙂",
    "a - b (a dash that is not first)",
])
def test_clean_prompt_returns_the_text_unchanged(prompt):
    assert new_session.clean_prompt(prompt, max_bytes=8000) == prompt


@pytest.mark.parametrize("prompt", [None, "", "   ", "\n\t \r\n"])
def test_clean_prompt_reads_an_absent_or_blank_prompt_as_none(prompt):
    assert new_session.clean_prompt(prompt, max_bytes=8000) is None


@pytest.mark.parametrize("prompt", [
    "-p",
    "--dangerously-skip-permissions",
    "--resume 8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d",
    "- a markdown bullet",
    "  --permission-mode bypassPermissions",     # a parser that trims must not see a flag
    "\n-p",
])
def test_clean_prompt_refuses_text_claude_would_read_as_an_option(prompt):
    with pytest.raises(new_session.PromptError) as exc:
        new_session.clean_prompt(prompt, max_bytes=8000)
    assert "-" in str(exc.value) and "option" in str(exc.value)


@pytest.mark.parametrize("prompt", [
    "has\x00nul",
    "escape \x1b[2J sequence",
    "bell\x07",
    "backspace\x08",
    "delete\x7f",
    "c1 csi \x9b31m",
])
def test_clean_prompt_refuses_control_characters(prompt):
    with pytest.raises(new_session.PromptError):
        new_session.clean_prompt(prompt, max_bytes=8000)


@pytest.mark.parametrize("prompt", [5, True, ["hello"], {"text": "hello"}, b"hello"])
def test_clean_prompt_refuses_anything_but_text(prompt):
    with pytest.raises(new_session.PromptError):
        new_session.clean_prompt(prompt, max_bytes=8000)


def test_clean_prompt_refuses_text_that_is_not_encodable():
    # A lone surrogate reaches Python from JSON ("\\ud800") and cannot be
    # an argv element; the surrogateescape range would smuggle raw bytes.
    for bad in ("lone \ud800 surrogate", "escaped \udc80 byte"):
        with pytest.raises(new_session.PromptError):
            new_session.clean_prompt(bad, max_bytes=8000)


def test_clean_prompt_caps_the_length_in_bytes_not_characters():
    assert new_session.clean_prompt("a" * 10, max_bytes=10) == "a" * 10
    with pytest.raises(new_session.PromptError) as exc:
        new_session.clean_prompt("a" * 11, max_bytes=10)
    assert "11" in str(exc.value) and "10" in str(exc.value)
    # Four characters, twelve bytes: the limit is what tmux and the kernel
    # count, which is bytes.
    with pytest.raises(new_session.PromptError):
        new_session.clean_prompt("日本語🙂"[:3] + "é", max_bytes=10)


def test_a_prompt_error_never_repeats_the_prompt():
    secret = "-the-secret-plan " + "x" * 50
    with pytest.raises(new_session.PromptError) as exc:
        new_session.clean_prompt(secret, max_bytes=8000)
    assert "secret" not in str(exc.value)


# --- start -----------------------------------------------------------------

def _start(tmp_path, tmux, *, cwd="/home/u/projects/crr", browser=None, **kw):
    store = JournalStore(tmp_path)
    kw.setdefault("remote_control", True)
    kw.setdefault("crr_bin", "/opt/crr/bin/crr")
    for key, value in _LIMITS.items():
        kw.setdefault(key, value)
    res = new_session.start(
        store, tmux, FakeBoot(), browser or FakeBrowser(_TREE),
        cwd=cwd, sid=_SID, now=_NOW, shell="zsh", **kw)
    return store, res


def test_start_spawns_claude_in_the_chosen_folder_under_the_exit_hook(tmp_path):
    tmux = FakeTmux(session_pids={_NAME: 4242})
    _store, res = _start(tmp_path, tmux)
    assert res.ok, res.message
    (name, cwd, argv), = tmux.created
    assert name == _NAME and cwd == "/home/u/projects/crr"
    # Word-form, exit-hook wrapped: claude's own args ride through "$@".
    assert argv[:2] == ["sh", "-c"]
    assert "deregister --pid $$ --reason closed" in argv[2]
    assert argv[4:] == ["--session-id", _SID, "--remote-control", "crr"]
    assert res.session_id == _SID and res.tmux_session == _NAME


def test_start_journals_the_session_under_its_live_pane_pid(tmp_path):
    tmux = FakeTmux(session_pids={_NAME: 4242})
    store, res = _start(tmp_path, tmux)
    entry = store.read(4242)
    assert entry["cwd"] == "/home/u/projects/crr"
    assert entry["host"] == "tmux" and entry["tmux_session"] == _NAME
    assert entry["boot_id"] == "current-boot"
    assert entry["claude"] == {"session_id": _SID, "sid_source": "injected",
                               "started": _NOW, "skip_permissions": False,
                               "agent": "claude"}
    # Marked as started by crr: what the new-session limit counts.
    assert entry["origin"] == "new-session"
    contracts.validate_journal_entry(entry)
    # Journaled on a real pid of this boot, so the card reads live and the
    # pid-keyed ops (Kick, Close) can reach it.
    assert classify(entry, FakeBoot(), FakeProbe()) == LIVE
    assert len(store.scan().entries) == 1


def test_start_without_a_known_pane_pid_still_journals_the_conversation(tmp_path):
    # tmux could not say which pid runs the pane. Never guess one: the entry
    # takes a placeholder slot, and the watchdog re-keys it on its next pass
    # (reviver._rekey_onto_live_pid) because the session name is recorded.
    tmux = FakeTmux(session_pids={})
    store, res = _start(tmp_path, tmux)
    assert res.ok
    (entry,) = store.scan().entries
    assert entry["tmux_session"] == _NAME
    assert entry["claude"]["session_id"] == _SID
    assert entry["pid"] >= 100_000_000


def test_start_message_names_the_folder_and_carries_the_attach_command(tmp_path):
    _store, res = _start(tmp_path, FakeTmux(session_pids={_NAME: 7}))
    assert "/home/u/projects/crr" in res.message
    assert f"tmux attach -t {_NAME}" in res.message
    assert res.degraded is False


def test_start_normalizes_the_folder_before_using_it(tmp_path):
    tmux = FakeTmux(session_pids={_NAME: 7})
    store, res = _start(tmp_path, tmux, cwd="/home/u/projects/site/../crr/")
    assert res.ok
    assert tmux.created[0][1] == "/home/u/projects/crr"
    assert store.read(7)["cwd"] == "/home/u/projects/crr"


_HOSTILE_PROMPT = 'say "hi"; $(touch /tmp/pwned) `id` && rm -rf ~ #{pane_pid}\nline two;'


def test_start_hands_claude_the_first_prompt_as_its_last_argument(tmp_path):
    tmux = FakeTmux(session_pids={_NAME: 4242})
    _store, res = _start(tmp_path, tmux, prompt=_HOSTILE_PROMPT)
    assert res.ok, res.message
    (_name, _cwd, argv), = tmux.created
    # One element, unchanged, after the flags; never part of the sh script.
    assert argv[4:] == ["--session-id", _SID, "--remote-control", "crr", _HOSTILE_PROMPT]
    assert "pwned" not in argv[2]
    bare = FakeTmux(session_pids={_NAME: 4242})
    _store, res = _start(tmp_path / "bare", bare, prompt=_HOSTILE_PROMPT, crr_bin=None)
    assert bare.created[0][2] == ["claude", "--session-id", _SID, "--remote-control", "crr",
                                  _HOSTILE_PROMPT]


def test_start_without_a_prompt_runs_the_same_command_as_before(tmp_path):
    # A numbered scratch folder each: repr("  \n") holds a backslash and
    # quotes, which is not a folder name on Windows.
    for n, prompt in enumerate((None, "", "  \n")):
        tmux = FakeTmux(session_pids={_NAME: 4242})
        _store, res = _start(tmp_path / f"case{n}", tmux, prompt=prompt)
        assert res.ok
        assert tmux.created[0][2][4:] == ["--session-id", _SID, "--remote-control", "crr"]


def test_start_never_journals_or_echoes_the_prompt(tmp_path):
    marker = "zebra-crossing-7731"
    tmux = FakeTmux(session_pids={_NAME: 4242})
    store, res = _start(tmp_path, tmux, prompt=f"remember {marker}")
    assert res.ok
    assert marker not in res.message
    assert "first prompt" in res.message        # it says one was sent, not what
    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert marker not in path.read_text(encoding="utf-8")
    assert store.read(4242)["last_cmd"] == ""


@pytest.mark.parametrize("prompt", ["-p", "--dangerously-skip-permissions", "has\x00nul",
                                    "x" * 8001, 5, ["a"]])
def test_start_refuses_a_bad_prompt_before_any_spawn(tmp_path, prompt):
    tmux = FakeTmux()
    store, res = _start(tmp_path, tmux, prompt=prompt)
    assert not res.ok and "prompt" in res.message
    assert tmux.created == []
    assert store.scan().entries == []


def test_start_takes_the_prompt_limit_from_its_caller(tmp_path):
    tmux = FakeTmux()
    _store, res = _start(tmp_path, tmux, prompt="x" * 21, prompt_max_bytes=20)
    assert not res.ok and "20" in res.message and tmux.created == []


@pytest.mark.parametrize("cwd", ["relative", "", "/no/such/dir"])
def test_start_refuses_a_bad_folder_before_any_spawn(tmp_path, cwd):
    tmux = FakeTmux()
    store, res = _start(tmp_path, tmux, cwd=cwd)
    assert not res.ok
    assert tmux.created == [] and store.scan().entries == []


def test_start_refuses_when_the_folder_cannot_be_checked(tmp_path):
    # Unknown is not "exists": tmux falls back to another directory when -c
    # names one it cannot enter, and that wrong cwd would be journaled.
    tmux = FakeTmux()
    browser = FakeBrowser(_TREE, unknown={"/mnt/flaky"})
    _store, res = _start(tmp_path, tmux, cwd="/mnt/flaky", browser=browser)
    assert not res.ok and tmux.created == []


def test_start_refuses_when_tmux_liveness_is_unknown(tmp_path):
    tmux = FakeTmux(live=None)
    store, res = _start(tmp_path, tmux)
    assert not res.ok and "tmux" in res.message
    assert store.scan().entries == []


def test_start_refuses_an_invalid_session_id(tmp_path):
    store = JournalStore(tmp_path)
    tmux = FakeTmux()
    res = new_session.start(store, tmux, FakeBoot(), FakeBrowser(_TREE),
                            cwd="/home/u", sid="not-a-uuid", now=_NOW, shell="zsh",
                            remote_control=True, crr_bin=None, **_LIMITS)
    assert not res.ok and tmux.created == []


def test_start_refuses_a_session_id_that_is_already_journaled(tmp_path):
    store = JournalStore(tmp_path)
    store.write(new_entry(pid=5, cwd="/p", host="tab", shell="zsh", boot_id="b",
                          now=_NOW, claude=_claude()))
    tmux = FakeTmux()
    res = new_session.start(store, tmux, FakeBoot(), FakeBrowser(_TREE),
                            cwd="/home/u", sid=_SID, now=_NOW, shell="zsh",
                            remote_control=True, crr_bin=None, **_LIMITS)
    assert not res.ok and tmux.created == []


def test_start_refuses_when_its_tmux_session_name_is_already_live(tmp_path):
    tmux = FakeTmux(live={_NAME})
    store, res = _start(tmp_path, tmux)
    assert not res.ok and tmux.created == []
    assert store.scan().entries == []


def test_start_reports_a_failed_spawn_and_journals_nothing(tmp_path):
    tmux = FakeTmux(fail_spawn=True)
    store, res = _start(tmp_path, tmux)
    assert not res.ok and "boom" in res.message
    assert store.scan().entries == []


def test_start_does_not_clobber_a_live_entry_already_on_the_pane_pid(tmp_path):
    # The pane's pid slot holds another conversation from THIS boot. Refuse to
    # overwrite it; the new session still gets journaled, in a placeholder slot.
    store = JournalStore(tmp_path)
    other = "11111111-2222-4333-8444-555555555555"
    store.write(new_entry(pid=4242, cwd="/p", host="tab", shell="zsh",
                          boot_id="current-boot", now=_NOW, claude=_claude(other)))
    tmux = FakeTmux(session_pids={_NAME: 4242})
    res = new_session.start(store, tmux, FakeBoot(), FakeBrowser(_TREE),
                            cwd="/home/u", sid=_SID, now=_NOW, shell="zsh",
                            remote_control=True, crr_bin=None, **_LIMITS)
    assert res.ok
    assert store.read(4242)["claude"]["session_id"] == other
    sids = {e["claude"]["session_id"] for e in store.scan().entries}
    assert sids == {other, _SID}


def test_start_takes_over_a_stale_shell_slot_from_an_earlier_boot(tmp_path):
    store = JournalStore(tmp_path)
    store.write(new_entry(pid=4242, cwd="/old", host="tab", shell="zsh",
                          boot_id="previous-boot", now=_NOW, claude=None))
    tmux = FakeTmux(session_pids={_NAME: 4242})
    res = new_session.start(store, tmux, FakeBoot(), FakeBrowser(_TREE),
                            cwd="/home/u", sid=_SID, now=_NOW, shell="zsh",
                            remote_control=True, crr_bin=None, **_LIMITS)
    assert res.ok
    assert store.read(4242)["claude"]["session_id"] == _SID


def test_start_without_a_crr_binary_runs_claude_bare(tmp_path):
    tmux = FakeTmux(session_pids={_NAME: 7})
    _store, res = _start(tmp_path, tmux, crr_bin=None)
    assert res.ok
    assert tmux.created[0][2] == ["claude", "--session-id", _SID, "--remote-control", "crr"]


def test_start_in_an_untrusted_folder_succeeds_but_says_claude_will_wait(tmp_path):
    tmux = FakeTmux(session_pids={_NAME: 7})
    _store, res = _start(tmp_path, tmux,
                         trust=FakeTrust({"/home/u/projects/crr": False}))
    assert res.ok and res.degraded is True
    assert "trust" in res.message.lower()
    assert f"tmux attach -t {_NAME}" in res.message


@pytest.mark.parametrize("answer", [True, None])
def test_start_makes_no_trust_claim_it_cannot_back(tmp_path, answer):
    tmux = FakeTmux(session_pids={_NAME: 7})
    _store, res = _start(tmp_path, tmux,
                         trust=FakeTrust({"/home/u/projects/crr": answer}))
    assert res.ok and res.degraded is False


# --- the limit on live new sessions (new_session_max_live) -------------------

def _sid(n):
    return f"00000000-0000-4000-8000-{n:012d}"


def _started(store, n, *, origin="new-session", tmux_session="default"):
    """Journal conversation ``n`` the way ``start`` leaves one."""
    name = f"crr-{_sid(n)}" if tmux_session == "default" else tmux_session
    store.write(new_entry(
        pid=1000 + n, cwd="/home/u", host="tmux", shell="zsh", boot_id="current-boot",
        now=_NOW, tmux_session=name, origin=origin,
        claude={"session_id": _sid(n), "sid_source": "injected", "started": _NOW,
                "skip_permissions": False}))
    return name


def test_live_new_sessions_counts_only_marked_entries_tmux_confirms_live(tmp_path):
    store = JournalStore(tmp_path)
    live = {_started(store, 1), _started(store, 2)}
    _started(store, 3)                                    # started by crr, tmux session gone
    live.add(_started(store, 4, origin=None))             # live, but not started by crr
    _started(store, 5, tmux_session=None)                 # re-homed into a tab
    live.add("someone-elses-session")
    assert new_session.live_new_sessions(store.scan().entries, live) == 2


def test_start_refuses_at_the_limit_before_any_spawn(tmp_path):
    store = JournalStore(tmp_path)
    live = {_started(store, n) for n in (1, 2)}
    tmux = FakeTmux(live=live)
    _store, res = _start(tmp_path, tmux, max_live=2)
    assert not res.ok and tmux.created == []
    assert "2" in res.message and "new_session_max_live" in res.message
    assert len(store.scan().entries) == 2


def test_start_is_allowed_below_the_limit_and_then_counts_itself(tmp_path):
    store = JournalStore(tmp_path)
    live = {_started(store, 1)}
    tmux = FakeTmux(live=live, session_pids={_NAME: 4242})
    _store, res = _start(tmp_path, tmux, max_live=2)
    assert res.ok, res.message
    entries = store.scan().entries
    assert new_session.live_new_sessions(entries, tmux.list_sessions()) == 2
    # ...so the next one is refused.
    other = "9a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
    res = new_session.start(store, tmux, FakeBoot(), FakeBrowser(_TREE),
                            cwd="/home/u", sid=other, now=_NOW, shell="zsh",
                            remote_control=True, crr_bin=None,
                            **{**_LIMITS, "max_live": 2})
    assert not res.ok and len(tmux.created) == 1


def test_sessions_crr_did_not_start_do_not_use_up_the_limit(tmp_path):
    # Shim-hosted, adopted and revived conversations are the user's own
    # work; only sessions started here are capped.
    store = JournalStore(tmp_path)
    live = {_started(store, n, origin=None) for n in range(1, 6)}
    tmux = FakeTmux(live=live, session_pids={_NAME: 4242})
    _store, res = _start(tmp_path, tmux, max_live=1)
    assert res.ok, res.message


def test_a_session_that_ended_frees_its_place(tmp_path):
    store = JournalStore(tmp_path)
    _started(store, 1)                    # journaled, but tmux no longer has it
    tmux = FakeTmux(live=set(), session_pids={_NAME: 4242})
    _store, res = _start(tmp_path, tmux, max_live=1)
    assert res.ok, res.message


def test_the_mark_survives_the_watchdogs_re_key_and_a_schema_upgrade(tmp_path):
    # A session journaled under the placeholder slot is moved onto its pane
    # pid by the watchdog; it must still count afterwards.
    from crr.core import reviver
    from crr.core.journal import upgrade_entry
    tmux = FakeTmux(session_pids={})
    store, res = _start(tmp_path, tmux)
    (entry,) = store.scan().entries
    tmux._session_pids[_NAME] = 4242
    assert reviver._rekey_onto_live_pid(store, tmux, FakeBoot(), entry, _NAME, _NOW)
    (moved,) = store.scan().entries
    assert moved["pid"] == 4242 and moved["origin"] == "new-session"
    assert upgrade_entry(moved)["origin"] == "new-session"
    assert new_session.live_new_sessions([moved], tmux.list_sessions()) == 1


def test_zero_means_no_limit(tmp_path):
    store = JournalStore(tmp_path)
    live = {_started(store, n) for n in range(1, 30)}
    tmux = FakeTmux(live=live, session_pids={_NAME: 4242})
    _store, res = _start(tmp_path, tmux, max_live=0)
    assert res.ok, res.message


def test_the_limit_never_acts_on_an_unknown_tmux_state(tmp_path):
    # tmux could not say what is live: the count is unknown, so is "under
    # the limit". Refused (FakeTmux raises if a spawn is attempted).
    store = JournalStore(tmp_path)
    _started(store, 1)
    _store, res = _start(tmp_path, FakeTmux(live=None), max_live=8)
    assert not res.ok and "tmux" in res.message


# --- confirm_started -------------------------------------------------------

def test_confirm_started_keeps_a_session_that_is_still_up(tmp_path):
    tmux = FakeTmux(session_pids={_NAME: 7})
    store, res = _start(tmp_path, tmux)
    out = new_session.confirm_started(store, tmux, res)
    assert out is res
    assert len(store.scan().entries) == 1


def test_confirm_started_withdraws_a_session_that_died_at_once(tmp_path):
    # claude missing from the service's PATH: the pane exits immediately. A
    # card for a conversation that never existed would only be archived
    # "unresumable" by the watchdog later — say so now instead.
    tmux = FakeTmux(session_pids={_NAME: 7})
    store, res = _start(tmp_path, tmux)
    tmux.die(_NAME)
    out = new_session.confirm_started(store, tmux, res)
    assert not out.ok
    assert "exited" in out.message and "PATH" in out.message
    assert store.scan().entries == []
    # Nothing to preserve: no conversation was ever written.
    assert ArchiveStore(tmp_path).scan().records == []


def test_confirm_started_makes_no_claim_when_tmux_cannot_say(tmp_path):
    tmux = FakeTmux(session_pids={_NAME: 7})
    store, res = _start(tmp_path, tmux)
    tmux._live = None
    assert new_session.confirm_started(store, tmux, res) is res
    assert len(store.scan().entries) == 1


def test_confirm_started_never_removes_another_conversations_entry(tmp_path):
    # The dead pane's pid slot was re-used by a different conversation between
    # the start and the check: leave it alone.
    tmux = FakeTmux(session_pids={_NAME: 7})
    store, res = _start(tmp_path, tmux)
    other = "11111111-2222-4333-8444-555555555555"
    store.write(new_entry(pid=7, cwd="/p", host="tab", shell="zsh",
                          boot_id="current-boot", now=_NOW, claude=_claude(other)))
    tmux.die(_NAME)
    out = new_session.confirm_started(store, tmux, res)
    assert not out.ok
    assert store.read(7)["claude"]["session_id"] == other


def test_confirm_started_passes_a_failed_start_through(tmp_path):
    tmux = FakeTmux(fail_spawn=True)
    store, res = _start(tmp_path, tmux)
    assert new_session.confirm_started(store, tmux, res) is res
