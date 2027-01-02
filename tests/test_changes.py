"""Changes tests (core/changes) on fakes: a real JournalStore on tmp_path and
a fake git that answers by subcommand and records every argv it was handed.

The real git is in tests/test_changes_git.py. What is pinned here is what
crr asks git for, in what order, and what it makes of each answer.
"""

import pytest

from crr.core import changes, contracts
from crr.core.journal import JournalStore, new_entry
from crr.core.ports import GitRun

_NOW = "2027-01-01T00:00:00+00:00"
_PID = 4242
_FOLDER = "/made-up/home/proj"
_OID = "a" * 40
_STATUS = (f"# branch.oid {_OID}\0# branch.head fixture-branch\0"
           f"1 .M N... 100644 100644 100644 {_OID} {_OID} a.txt\0").encode()


class FakeBrowser:
    def __init__(self, is_dir=True):
        self._is_dir = is_dir

    def is_dir(self, path):
        return self._is_dir


class FakeGit:
    """Answers by the first word after the options. ``answers`` maps a key
    (``probe``, ``top``, ``above``, ``config``, ``status``, ``diff``,
    ``cached``) to a GitRun."""

    def __init__(self, **answers):
        self.answers = {
            "probe": GitRun("ok", f"true\n{_FOLDER}/.git\n".encode()),
            "top": GitRun("ok", f"{_FOLDER}\n\n".encode()),
            "above": GitRun("ok", f"{_FOLDER}/.git\n".encode()),
            "config": GitRun("ok", b"user.name\0core.bare\0"),
            "status": GitRun("ok", _STATUS),
            "diff": GitRun("ok", b"diff --git a/a.txt b/a.txt\n+two\n"),
            "cached": GitRun("ok", b""),
        }
        self.answers.update(answers)
        self.calls = []

    def run(self, argv, *, timeout, max_bytes):
        key = self._key(argv)
        self.calls.append((key, list(argv), timeout, max_bytes))
        return self.answers[key]

    @staticmethod
    def _key(argv):
        if "rev-parse" in argv:
            if "--is-inside-work-tree" in argv:
                return "probe"
            return "top" if "--show-toplevel" in argv else "above"
        if "config" in argv:
            return "config"
        if "status" in argv:
            return "status"
        return "cached" if "--cached" in argv else "diff"

    def keys(self):
        return [c[0] for c in self.calls]


def _store(tmp_path, cwd=_FOLDER, pid=_PID):
    store = JournalStore(tmp_path)
    store.write(new_entry(pid=pid, cwd=cwd, host="tmux", shell="zsh", boot_id="boot", now=_NOW))
    return store


def _read(store, git, pid=_PID, browser=None, clock=None, **kw):
    kw.setdefault("timeout_seconds", 10)
    kw.setdefault("max_files", 200)
    kw.setdefault("max_diff_bytes", 100_000)
    payload = changes.read(store, browser or FakeBrowser(), git, pid,
                           clock=clock or (lambda: 0.0), **kw)
    contracts.validate_changes_payload(payload)
    return payload


# --------------------------------------------------------------------------
# The command line.
# --------------------------------------------------------------------------

def test_every_command_starts_with_the_folder_and_the_fixed_guards(tmp_path):
    git = FakeGit()
    assert _read(_store(tmp_path), git)["state"] == "ok"
    assert git.keys() == ["probe", "top", "config", "status", "diff", "cached"]
    for _key, argv, _timeout, _max in git.calls:
        assert argv[:3] == ["git", "-C", _FOLDER]
        head = argv[3:argv.index(next(w for w in ("rev-parse", "config", "status", "diff")
                                      if w in argv))]
        assert "--no-pager" in head and "--no-optional-locks" in head
        for setting in ("core.fsmonitor=false", "core.pager=cat", "core.hooksPath=/dev/null",
                        "protocol.allow=never", "diff.ignoreSubmodules=all"):
            assert head[head.index(setting) - 1] == "-c", setting


def test_the_diff_commands_refuse_external_programs_and_submodules(tmp_path):
    git = FakeGit()
    _read(_store(tmp_path), git)
    for key in ("diff", "cached"):
        argv = next(c[1] for c in git.calls if c[0] == key)
        words = argv[argv.index("diff"):]
        for flag in ("--no-ext-diff", "--no-textconv", "--no-color", "--ignore-submodules=all"):
            assert flag in words, (key, flag)
        assert "--binary" not in words and "--text" not in words and "-a" not in words
        assert words[-1] == "--"                 # no path or revision follows
    status = next(c[1] for c in git.calls if c[0] == "status")
    words = status[status.index("status"):]
    assert words == ["status", "--porcelain=v2", "--branch", "-z",
                     "--untracked-files=normal", "--ignore-submodules=all"]


def test_nothing_from_the_repository_is_ever_a_word_of_the_command(tmp_path):
    # The only things that vary between two reads are the folder (from the
    # journal) and the filter names (from git's own listing, checked).
    plain, with_filter = FakeGit(), FakeGit(config=GitRun("ok", b"filter.lfs.clean\0"))
    _read(_store(tmp_path), plain)
    _read(_store(tmp_path), with_filter)
    for (_k, a, _t, _m), (_k2, b, _t2, _m2) in zip(plain.calls[:3], with_filter.calls[:3]):
        assert a == b                            # before the listing: identical
    extra = ["-c", "filter.lfs.clean=", "-c", "filter.lfs.smudge=",
             "-c", "filter.lfs.process=", "-c", "filter.lfs.required=false"]
    for (_k, a, _t, _m), (_k2, b, _t2, _m2) in zip(plain.calls[3:], with_filter.calls[3:]):
        cut = b.index("-c", b.index("core.quotePath=false"))
        assert b[cut:cut + len(extra)] == extra
        assert b[:cut] + b[cut + len(extra):] == a


def test_base_argv_refuses_a_folder_that_is_not_absolute():
    for bad in ("proj", "", "-C", "--git-dir=/x", None, 5):
        with pytest.raises(ValueError):
            changes.base_argv(bad)


# --------------------------------------------------------------------------
# Filter names.
# --------------------------------------------------------------------------

def test_filter_names_come_from_the_listing_once_each():
    listing = (b"user.name\0filter.lfs.clean\0filter.lfs.smudge\0filter.lfs.process\0"
               b"filter.lfs.required\0filter.My Filter.clean\0filter.a.b.smudge\0"
               b"FILTER.Shout.CLEAN\0filter.clean\0filterx.y.clean\0")
    assert changes.filter_names(listing) == ["lfs", "My Filter", "a.b", "Shout"]
    assert changes.filter_names(b"") == []


@pytest.mark.parametrize("name", [
    b"a=b", b"x\ny", b"x\x1by", b"\xff\xfe", b"n" * 201,
])
def test_a_filter_name_that_cannot_be_a_command_line_word_stops_everything(name):
    assert changes.filter_names(b"filter." + name + b".clean\0") is None


def test_too_many_filters_stop_everything():
    listing = b"".join(b"filter.f%d.clean\0" % i for i in range(65))
    assert changes.filter_names(listing) is None
    assert len(changes.filter_names(b"".join(b"filter.f%d.clean\0" % i for i in range(64)))) == 64


def test_filter_overrides_switch_all_three_commands_off_and_required_too():
    assert changes.filter_overrides(["lfs"]) == [
        "-c", "filter.lfs.clean=", "-c", "filter.lfs.smudge=",
        "-c", "filter.lfs.process=", "-c", "filter.lfs.required=false"]
    assert changes.filter_overrides([]) == []


def test_a_filter_that_cannot_be_switched_off_means_status_and_diff_never_run(tmp_path):
    git = FakeGit(config=GitRun("ok", b"filter.a=b.clean\0"))
    view = _read(_store(tmp_path), git)
    assert view["state"] == "unknown" and "filter" in view["detail"]
    assert git.keys() == ["probe", "top", "config"]


def test_a_listing_too_long_to_read_whole_is_not_trusted(tmp_path):
    git = FakeGit(config=GitRun("ok", b"user.name\0", truncated=True))
    view = _read(_store(tmp_path), git)
    assert view["state"] == "unknown"
    assert git.keys() == ["probe", "top", "config"]


# --------------------------------------------------------------------------
# The environment.
# --------------------------------------------------------------------------

def test_git_env_drops_every_inherited_git_variable_but_the_users_config_location():
    env = changes.git_env({
        "PATH": "/usr/bin", "HOME": "/made-up/home", "HTTPS_PROXY": "http://proxy.invalid",
        "GIT_DIR": "/elsewhere/.git", "GIT_WORK_TREE": "/elsewhere",
        "GIT_EXTERNAL_DIFF": "/bin/evil", "GIT_PAGER": "/bin/evil", "PAGER": "/bin/evil",
        "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.fsmonitor",
        "GIT_CONFIG_VALUE_0": "/bin/evil", "GIT_CONFIG_PARAMETERS": "'core.fsmonitor=/bin/evil'",
        "GIT_INDEX_FILE": "/elsewhere/index", "GIT_EXEC_PATH": "/elsewhere/libexec",
        "GIT_TRACE": "/made-up/trace", "GIT_SOMETHING_NOT_INVENTED_YET": "1",
        "GIT_ALLOW_PROTOCOL": "ext:file", "GIT_TERMINAL_PROMPT": "1", "GIT_ASKPASS": "/bin/ask",
        "GIT_OPTIONAL_LOCKS": "1", "LC_ALL": "de_DE.UTF-8", "LANGUAGE": "de",
        "GIT_CONFIG_GLOBAL": "/made-up/gitconfig", "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_SYSTEM": "/made-up/system-gitconfig",
    })
    assert {k: v for k, v in env.items() if k.startswith("GIT_")} == {
        "GIT_CONFIG_GLOBAL": "/made-up/gitconfig", "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_SYSTEM": "/made-up/system-gitconfig",
        "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "", "GIT_PAGER": "cat",
        "GIT_OPTIONAL_LOCKS": "0", "GIT_ALLOW_PROTOCOL": "", "GIT_NO_LAZY_FETCH": "1",
    }
    assert "PAGER" not in env and "LANGUAGE" not in env
    assert env["LC_ALL"] == "C"
    assert env["PATH"] == "/usr/bin" and env["HOME"] == "/made-up/home"


# --------------------------------------------------------------------------
# States.
# --------------------------------------------------------------------------

def test_a_pid_with_no_journal_entry_is_gone_and_git_never_runs(tmp_path):
    git = FakeGit()
    view = _read(JournalStore(tmp_path), git)
    assert view["state"] == "gone" and view["folder"] is None
    assert git.calls == []


def test_an_unreadable_journal_entry_is_unknown(tmp_path):
    store = _store(tmp_path)
    store.path_for(_PID).write_text("{ not json")
    git = FakeGit()
    view = _read(store, git)
    assert view["state"] == "unknown" and git.calls == []


def test_the_folder_is_the_journals_and_only_the_journals(tmp_path):
    git = FakeGit()
    view = _read(_store(tmp_path, cwd="/made-up/other/place"), git)
    assert view["folder"] == "/made-up/other/place"
    assert all(c[1][:3] == ["git", "-C", "/made-up/other/place"] for c in git.calls)


@pytest.mark.parametrize("cwd", ["relative/path", "", "~/proj", "-C/x"])
def test_a_journaled_folder_that_is_not_absolute_is_unknown(tmp_path, cwd):
    git = FakeGit()
    view = _read(_store(tmp_path, cwd=cwd), git)
    assert view["state"] == "unknown" and git.calls == []


def test_a_folder_confirmed_absent_is_gone_and_one_crr_cannot_check_is_unknown(tmp_path):
    git = FakeGit()
    view = _read(_store(tmp_path), git, browser=FakeBrowser(is_dir=False))
    assert view["state"] == "gone" and view["folder"] == _FOLDER
    view = _read(_store(tmp_path), git, browser=FakeBrowser(is_dir=None))
    assert view["state"] == "unknown"
    assert git.calls == []


def test_no_git(tmp_path):
    view = _read(_store(tmp_path), FakeGit(probe=GitRun("no-git")))
    assert view["state"] == "no-git" and view["detail"]


def test_git_saying_not_a_repository_is_not_a_repo(tmp_path):
    git = FakeGit(probe=GitRun("failed", b"", b"fatal: not a git repository (or any of "
                                            b"the parent directories): .git\n"))
    view = _read(_store(tmp_path), git)
    assert view["state"] == "not-a-repo" and _FOLDER in view["detail"]
    assert git.keys() == ["probe"]


def test_inside_a_git_directory_is_not_a_repo(tmp_path):
    git = FakeGit(probe=GitRun("ok", b"false\n/made-up/home/proj\n"))
    assert _read(_store(tmp_path), git)["state"] == "not-a-repo"
    assert git.keys() == ["probe"]


def test_any_other_refusal_is_unknown_with_gits_first_fatal_line(tmp_path):
    err = (b"fatal: detected dubious ownership in repository at '/made-up/home/proj'\n"
           b"To add an exception for this directory, call:\n\n"
           b"\tgit config --global --add safe.directory /made-up/home/proj\n")
    git = FakeGit(probe=GitRun("failed", b"", err))
    view = _read(_store(tmp_path), git)
    assert view["state"] == "unknown"
    assert view["detail"].endswith(
        "fatal: detected dubious ownership in repository at '/made-up/home/proj'")
    assert git.keys() == ["probe"]


def test_gits_reason_is_one_clean_short_line(tmp_path):
    err = b"warning: made-up\nerror: bad \x1b[31mthing\x1b[0m " + b"x" * 1000 + b"\nhint: more\n"
    git = FakeGit(status=GitRun("failed", b"", err))
    view = _read(_store(tmp_path), git)
    assert view["state"] == "unknown"
    assert "\x1b" not in view["detail"] and "\n" not in view["detail"]
    assert len(view["detail"]) < 400
    assert view["files"] == [] and view["unstaged_diff"] == ""


@pytest.mark.parametrize("step", ["top", "config", "status", "diff", "cached"])
def test_a_failure_at_any_step_is_unknown_and_carries_nothing(tmp_path, step):
    git = FakeGit(**{step: GitRun("failed", b"partial output", b"fatal: made-up failure\n")})
    view = _read(_store(tmp_path), git)
    assert view["state"] == "unknown" and "made-up failure" in view["detail"]
    assert view["files"] == [] and view["branch"] is None and view["root"] is None
    assert view["unstaged_diff"] == "" and view["staged_diff"] == ""
    assert git.keys()[-1] == step                # and nothing after it ran


@pytest.mark.parametrize("step", ["probe", "top", "config", "status", "diff", "cached"])
def test_a_timeout_at_any_step_is_unknown_and_names_the_setting(tmp_path, step):
    git = FakeGit(**{step: GitRun("timeout")})
    view = _read(_store(tmp_path), git, timeout_seconds=7)
    assert view["state"] == "unknown"
    assert "7 seconds" in view["detail"]
    assert "session_changes_timeout_seconds" in view["detail"]


def test_an_answer_crr_does_not_know_is_never_a_success(tmp_path):
    view = _read(_store(tmp_path), FakeGit(status=GitRun("something-new")))
    assert view["state"] == "unknown"


def test_status_output_that_is_not_porcelain_v2_is_unknown(tmp_path):
    view = _read(_store(tmp_path), FakeGit(status=GitRun("ok", b"On branch main\n")))
    assert view["state"] == "unknown" and view["files"] == []


# --------------------------------------------------------------------------
# The time limit is for the whole read.
# --------------------------------------------------------------------------

def test_each_command_gets_only_the_time_that_is_left(tmp_path):
    now = [100.0]
    git = FakeGit()
    real_run = git.run

    def slow_run(argv, *, timeout, max_bytes):
        result = real_run(argv, timeout=timeout, max_bytes=max_bytes)
        now[0] += 1.5
        return result

    git.run = slow_run
    view = _read(_store(tmp_path), git, clock=lambda: now[0], timeout_seconds=10)
    assert view["state"] == "ok"
    assert [c[2] for c in git.calls] == [10.0, 8.5, 7.0, 5.5, 4.0, 2.5]


def test_when_the_time_is_used_up_no_further_command_starts(tmp_path):
    now = [0.0]
    git = FakeGit()
    real_run = git.run

    def slow_run(argv, *, timeout, max_bytes):
        now[0] += 4
        return real_run(argv, timeout=timeout, max_bytes=max_bytes)

    git.run = slow_run
    view = _read(_store(tmp_path), git, clock=lambda: now[0], timeout_seconds=10)
    assert view["state"] == "unknown" and "session_changes_timeout_seconds" in view["detail"]
    assert git.keys() == ["probe", "top", "config"]


# --------------------------------------------------------------------------
# A work tree that is not where the repository is.
# --------------------------------------------------------------------------

def test_a_session_in_a_subfolder_checks_the_top_finds_the_same_repository(tmp_path):
    git = FakeGit(top=GitRun("ok", b"/made-up/home\nproj/\n"),
                  probe=GitRun("ok", b"true\n/made-up/home/.git\n"),
                  above=GitRun("ok", b"/made-up/home/.git\n"))
    view = _read(_store(tmp_path), git)
    assert view["state"] == "ok" and view["root"] == "/made-up/home"
    assert git.keys() == ["probe", "top", "above", "config", "status", "diff", "cached"]
    assert git.calls[2][1][:3] == ["git", "-C", "/made-up/home"]


@pytest.mark.parametrize("above", [
    GitRun("failed", b"", b"fatal: not a git repository\n"),
    GitRun("ok", b"/made-up/some-other/.git\n"),
    GitRun("ok", b""),
])
def test_a_work_tree_above_the_repository_is_refused_before_anything_is_read(tmp_path, above):
    git = FakeGit(top=GitRun("ok", b"/made-up/home\nproj/\n"), above=above)
    view = _read(_store(tmp_path), git)
    assert view["state"] == "unknown" and "work tree" in view["detail"]
    assert git.keys() == ["probe", "top", "above"]


@pytest.mark.parametrize("top", [b"", b"/made-up/home\n", b"relative\n\n",
                                 b"/a\nb/\nextra\n", b"/made-up/with\nnewline\nproj/\n"])
def test_an_answer_about_the_top_that_is_not_two_lines_is_unknown(tmp_path, top):
    git = FakeGit(top=GitRun("ok", top))
    assert _read(_store(tmp_path), git)["state"] == "unknown"


# --------------------------------------------------------------------------
# Reading git status.
# --------------------------------------------------------------------------

def _rec(*records):
    return b"".join(r.encode() + b"\0" for r in records)


def test_parse_status_reads_every_kind_of_record():
    raw = _rec(
        f"# branch.oid {_OID}", "# branch.head fixture-branch",
        "# branch.upstream origin/fixture-branch", "# branch.ab +2 -1",
        f"1 M. N... 100644 100644 100644 {_OID} {_OID} staged only.txt",
        f"1 .M N... 100644 100644 100644 {_OID} {_OID} unstaged.txt",
        f"1 MM N... 100644 100644 100644 {_OID} {_OID} both.txt",
        f"1 A. N... 000000 100644 100644 {_OID} {_OID} added.txt",
        f"1 .D N... 100644 100644 000000 {_OID} {_OID} deleted.txt",
        f"1 .T N... 100644 100644 120000 {_OID} {_OID} type.txt",
        f"2 R. N... 100644 100644 100644 {_OID} {_OID} R100 new name.txt", "old name.txt",
        f"2 C. N... 100644 100644 100644 {_OID} {_OID} C75 copy.txt", "source.txt",
        f"u UU N... 100644 100644 100644 100644 {_OID} {_OID} {_OID} conflict.txt",
        "? untracked.txt", "? newdir/", "! ignored.txt",
    )
    read = changes.parse_status(raw, max_files=100)
    assert read.branch == "fixture-branch" and read.head == _OID and read.truncated is False
    assert [tuple(f) for f in read.files] == [
        ("staged only.txt", None, "modified", None),
        ("unstaged.txt", None, None, "modified"),
        ("both.txt", None, "modified", "modified"),
        ("added.txt", None, "added", None),
        ("deleted.txt", None, None, "deleted"),
        ("type.txt", None, None, "type-changed"),
        ("new name.txt", "old name.txt", "renamed", None),
        ("copy.txt", "source.txt", "copied", None),
        ("conflict.txt", None, "conflicted", "conflicted"),
        ("untracked.txt", None, None, "untracked"),
        ("newdir/", None, None, "untracked"),
    ]


def test_parse_status_before_the_first_commit_and_on_a_detached_head():
    read = changes.parse_status(_rec("# branch.oid (initial)", "# branch.head fixture"),
                                max_files=10)
    assert read.head is None and read.branch == "fixture" and read.files == []
    read = changes.parse_status(_rec(f"# branch.oid {_OID}", "# branch.head (detached)"),
                                max_files=10)
    assert read.head == _OID and read.branch is None


def test_parse_status_caps_the_list_and_says_so():
    raw = _rec(*[f"? made-up-{i}.txt" for i in range(5)])
    read = changes.parse_status(raw, max_files=3)
    assert [f.path for f in read.files] == [f"made-up-{i}.txt" for i in range(3)]
    assert read.truncated is True
    assert changes.parse_status(raw, max_files=5).truncated is False


def test_parse_status_of_cut_output_drops_the_unfinished_record():
    raw = _rec("? whole.txt") + b"? half-a-na"
    read = changes.parse_status(raw, max_files=10, cut=True)
    assert [f.path for f in read.files] == ["whole.txt"] and read.truncated is True
    # A rename whose second path was cut off is dropped whole.
    raw = _rec("? whole.txt") + \
        f"2 R. N... 100644 100644 100644 {_OID} {_OID} R100 new.txt".encode() + b"\0old.tx"
    read = changes.parse_status(raw, max_files=10, cut=True)
    assert [f.path for f in read.files] == ["whole.txt"] and read.truncated is True


@pytest.mark.parametrize("raw", [
    b"On branch main\nnothing to commit\n",
    b"? no-terminator.txt",
    b"1 .M short record\0",
    b"1 .Z N... 100644 100644 100644 " + b"a" * 40 + b" " + b"a" * 40 + b" letter.txt\0",
    b"1 .. N... 100644 100644 100644 " + b"a" * 40 + b" " + b"a" * 40 + b" nochange.txt\0",
    b"2 R. N... 100644 100644 100644 " + b"a" * 40 + b" " + b"a" * 40 + b" R100 lone.txt\0",
    b"x what\0", b"? \0",
])
def test_parse_status_refuses_what_it_cannot_read(raw):
    with pytest.raises(changes.StatusError):
        changes.parse_status(raw, max_files=10)


def test_parse_status_cleans_names_for_display():
    raw = b"? bad\xff\xfename\0? esc\x1b[2Jape\0? line\nbreak\0"
    read = changes.parse_status(raw, max_files=10)
    assert [f.path for f in read.files] == [
        "bad\ufffd\ufffdname", "esc\ufffd[2Jape", "line\ufffdbreak"]


# --------------------------------------------------------------------------
# The diff budget.
# --------------------------------------------------------------------------

@pytest.mark.parametrize("first,second,budget,expected", [
    (10, 20, 100, (10, 20)),         # both fit
    (500, 20, 100, (80, 20)),        # the small one is whole; the rest goes to the large
    (20, 500, 100, (20, 80)),
    (500, 500, 100, (50, 50)),       # both large: half each
    (500, 500, 101, (51, 50)),
    (0, 500, 100, (0, 100)),
])
def test_share_budget(first, second, budget, expected):
    assert changes.share_budget(first, second, budget) == expected
    assert sum(changes.share_budget(first, second, budget)) <= budget


def test_the_diffs_are_asked_for_with_the_byte_cap_and_cut_at_a_line(tmp_path):
    big = b"".join(b"+made-up line %d\n" % i for i in range(1000))
    git = FakeGit(diff=GitRun("ok", big[:1000], truncated=True), cached=GitRun("ok", b"+s\n"))
    view = _read(_store(tmp_path), git, max_diff_bytes=1000)
    assert [c[3] for c in git.calls if c[0] in ("diff", "cached")] == [1000, 1000]
    assert view["unstaged_truncated"] is True and view["unstaged_diff"].endswith("\n")
    assert view["staged_truncated"] is False and view["staged_diff"] == "+s\n"
    assert len(view["unstaged_diff"].encode()) + len(view["staged_diff"].encode()) <= 1000


def test_a_diff_cut_inside_a_character_is_still_text(tmp_path):
    git = FakeGit(diff=GitRun("ok", "+é\n+ééé".encode()[:-1], truncated=True))
    view = _read(_store(tmp_path), git)
    assert view["unstaged_diff"] == "+é\n" and view["unstaged_truncated"] is True


def test_diff_text_has_no_control_characters_but_newline_and_tab(tmp_path):
    git = FakeGit(diff=GitRun("ok", b"+a\tb\r\n+\x1b[2J\x00\x07\xe2\x80\xae\n"))
    view = _read(_store(tmp_path), git)
    assert view["unstaged_diff"] == "+a\tb\n+\ufffd[2J\ufffd\ufffd\ufffd\n"


# --------------------------------------------------------------------------
# `crr changes` prints the same facts.
# --------------------------------------------------------------------------

def test_render_text_ok(tmp_path):
    git = FakeGit(cached=GitRun("ok", b"diff --git a/b.txt b/b.txt\n+staged\n"),
                  status=GitRun("ok", _STATUS + f"2 R. N... 100644 100644 100644 {_OID} "
                                                f"{_OID} R100 new.txt\0old.txt\0".encode()))
    text = changes.render_text(_read(_store(tmp_path), git))
    lines = text.splitlines()
    assert lines[0] == f"{_FOLDER}  on fixture-branch at {_OID[:12]}"
    assert "a.txt" in text and "old.txt -> new.txt" in text
    assert lines.index("--- unstaged changes ---") < lines.index("--- staged changes ---")
    assert "+two" in text and "+staged" in text


def test_render_text_says_when_a_list_or_a_diff_was_cut(tmp_path):
    git = FakeGit(diff=GitRun("ok", b"+x\n", truncated=True))
    text = changes.render_text(_read(_store(tmp_path), git, max_files=1))
    assert "session_changes_max_diff_bytes" in text
    git = FakeGit(status=GitRun("ok", _rec("? a", "? b")))
    text = changes.render_text(_read(_store(tmp_path), git, max_files=1))
    assert "session_changes_max_files" in text


def test_render_text_of_a_clean_repository_and_of_a_refusal(tmp_path):
    git = FakeGit(status=GitRun("ok", _rec(f"# branch.oid {_OID}", "# branch.head (detached)")),
                  diff=GitRun("ok", b""))
    text = changes.render_text(_read(_store(tmp_path), git))
    assert "(detached HEAD)" in text and "no changes" in text
    text = changes.render_text(_read(JournalStore(tmp_path / "empty"), FakeGit()))
    assert text == f"gone: session {_PID} is no longer tracked"
