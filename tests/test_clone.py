"""Cloning a repository into a new folder (core/clone) — the pure part.

Everything a request can influence is decided here, before any process is
started: which URLs are a remote repository at all, what the new folder may
be called, and the exact ``git`` argv and environment. The adapter that runs
it is tested in test_git_clone.py.
"""

import pytest

from crr.core import clone
from crr.core.ports import CloneRun, DirListing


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


class FakeCloner:
    """Records what would be run. Raises if called when it must not be."""

    def __init__(self, status="cloned", stderr=b"", removed=True, forbid=False):
        self.calls = []
        self._run = CloneRun(status, stderr, removed)
        self._forbid = forbid

    def available(self):
        return True

    def clone(self, argv, dest, *, timeout):
        assert not self._forbid, "the cloner must not run for a refused request"
        self.calls.append((list(argv), dest, timeout))
        return self._run


_BROWSER = FakeBrowser(dirs={"/home/u", "/home/u/projects", "/"}, unknown={"/mnt/flaky"})
_URL = "https://github.com/acme/widget.git"


def _clone(cloner=None, browser=_BROWSER, **kw):
    cloner = cloner if cloner is not None else FakeCloner()
    kw.setdefault("parent", "/home/u/projects")
    kw.setdefault("url", _URL)
    kw.setdefault("name", None)
    kw.setdefault("timeout_seconds", 90)
    kw.setdefault("error_chars", 300)
    return cloner, clone.clone(browser, cloner, **kw)


# --- clean_url: the allowlist ----------------------------------------------

@pytest.mark.parametrize("url", [
    "https://github.com/acme/widget.git",
    "https://github.com/acme/widget",
    "https://gitlab.example.com:8443/group/sub-group/repo.git",
    "https://localhost:8443/repo.git",
    "https://dev.azure.com/org/project/_git/repo",
    "ssh://git@github.com/acme/widget.git",
    "ssh://github.com/acme/widget.git",
    "ssh://git@host.example:2222/srv/git/repo.git",
    "ssh://git@host.example/~alice/repo.git",
    "git@github.com:acme/widget.git",
    "git@gitlab.example.com:group/sub/repo",
    "deploy_user@10.0.0.5:/srv/git/repo.git",
    "git@host.example:~alice/repo.git",
])
def test_clean_url_returns_an_allowed_address_unchanged(url):
    assert clone.clean_url(url) == url


@pytest.mark.parametrize("url", [
    # A helper program named in the address: runs a command.
    "ext::sh -c touch% /tmp/pwned",
    "ext::sh -c 'touch /tmp/pwned'",
    "ext::ssh://git@github.com/acme/widget.git",
    "fd::17/foo",
    "https://github.com/acme/ext::sh",
    # Read as an option by git or by ssh.
    "--upload-pack=touch /tmp/pwned",
    "--upload-pack=/bin/sh",
    "-oProxyCommand=touch /tmp/pwned",
    "-u",
    "--",
    "ssh://-oProxyCommand=touch%20pwned/repo",
    "ssh://git@-oProxyCommand=x/repo.git",
    "ssh://-oProxyCommand=x@host.example/repo.git",
    "-oProxyCommand=x@host.example:repo.git",
    "git@-oProxyCommand=x:repo.git",
    "-oProxyCommand=touch pwned:repo.git",
    "git@host.example:-oProxyCommand=x",
    "https://-evil.example/repo.git",
    "https://github.com/-acme/widget.git",
    # Local: reads the host's own files.
    "file:///etc",
    "file:///home/u/projects/private.git",
    "file://localhost/etc",
    "/etc",
    "/home/u/projects/private.git",
    "./relative/repo",
    "../repo",
    "relative/repo",
    "~/repo",
    "C:\\repos\\x",
    "repo.git",
    "host.example:repo.git",                # scp-like needs its user
    "github.com:acme/widget.git",
    # Other transports.
    "http://github.com/acme/widget.git",    # not encrypted
    "git://github.com/acme/widget.git",
    "ftp://host.example/repo.git",
    "ftps://host.example/repo.git",
    "rsync://host.example/repo.git",
    "git+ssh://git@github.com/acme/widget.git",
    "ssh+git://git@github.com/acme/widget.git",
    "HTTPS://github.com/acme/widget.git",
    "bundle.bundle",
    # Credentials in the address would be written into .git/config.
    "https://user:token@github.com/acme/widget.git",
    "https://token@github.com/acme/widget.git",
    "ssh://git:password@github.com/acme/widget.git",
    # Characters that end a line, a word or a string somewhere downstream.
    "https://github.com/acme/widget.git\n",
    "https://github.com/acme/widget.git\nhttps://evil.example/x",
    "https://github.com/acme\r\n/widget.git",
    "https://github.com/acme/widget.git\x00",
    "https://github.com/ac\x00me/widget.git",
    "https://github.com/acme/wid get.git",
    " https://github.com/acme/widget.git",
    "https://github.com/acme/widget.git ",
    "https://github.com/acme/widget.git\t",
    "https://github.com/acme/widget.git\x1b[2J",
    "https://github.com/acme/widget.git\u202e",
    "https://github.com/acme/%0awidget.git",     # an encoded newline
    "https://github.com/acme/widget.git?x=1",
    "https://github.com/acme/widget.git#frag",
    "https://github.com/acme/wid'get.git",
    'https://github.com/acme/wid"get.git',
    "https://github.com/acme/$(id).git",
    "https://github.com/acme/`id`.git",
    "https://github.com/acme/widget.git;id",
    "https://github.com/acme/widget.git|id",
    "https://github.com/acme/widget.git&",
    "https://github.com/acme\\widget.git",
    "https://gïthub.com/acme/widget.git",
    # Not a repository address at all.
    "https://github.com",
    "https://github.com/",
    "https:///acme/widget.git",
    "https://github.com//acme/widget.git",
    "https://github.com/acme/../../etc",
    "https://github.com/acme/./widget.git",
    "https://github.com:0/acme/widget.git",
    "https://github.com:99999/acme/widget.git",
    "https://github.com:port/acme/widget.git",
    "https://[::1]/repo.git",
    "ssh://git@github.com",
    "git@github.com:",
    "git@:repo.git",
    "@github.com:repo.git",
    "https://" + "a" * 300 + ".example/repo.git",
    "https://github.com/" + "a" * 3000,
    "",
    "   ",
])
def test_clean_url_refuses_everything_else(url):
    with pytest.raises(clone.CloneError) as exc:
        clone.clean_url(url)
    # The refusal never repeats what was sent.
    assert url.strip() == "" or url.strip() not in str(exc.value)


@pytest.mark.parametrize("url", [None, 5, b"https://github.com/acme/widget.git",
                                 ["https://github.com/acme/widget.git"],
                                 {"url": "https://github.com/acme/widget.git"}])
def test_clean_url_refuses_what_is_not_text(url):
    with pytest.raises(clone.CloneError):
        clone.clean_url(url)


# --- default_name ----------------------------------------------------------

@pytest.mark.parametrize("url,name", [
    ("https://github.com/acme/widget.git", "widget"),
    ("https://github.com/acme/widget", "widget"),
    ("https://github.com/acme/widget/", "widget"),
    ("https://github.com/acme/widget.git/", "widget"),
    ("git@github.com:acme/widget.git", "widget"),
    ("git@github.com:widget.git", "widget"),
    ("ssh://git@host.example:2222/srv/git/my.repo.git", "my.repo"),
    ("https://dev.azure.com/org/project/_git/repo", "repo"),
    ("https://github.com/acme/.git", ""),          # nothing left: the caller must name it
])
def test_default_name_is_the_last_part_of_the_address_without_dot_git(url, name):
    assert clone.default_name(url) == name


# --- clone_argv: exactly what runs -----------------------------------------

def test_clone_argv_is_fixed_apart_from_the_address_and_the_folder():
    argv = clone.clone_argv(_URL, "/home/u/projects/widget")
    assert argv == [
        "git",
        "-c", "protocol.allow=never",
        "-c", "protocol.https.allow=always",
        "-c", "protocol.ssh.allow=always",
        "-c", "protocol.ext.allow=never",
        "-c", "protocol.file.allow=never",
        "clone", "--quiet", "--no-recurse-submodules",
        "--", _URL, "/home/u/projects/widget",
    ]


def test_clone_argv_puts_the_address_after_the_end_of_options_marker():
    # Even an address that got past clean_url could not be read as an option.
    argv = clone.clone_argv("--upload-pack=evil", "/d")
    assert argv[-3:] == ["--", "--upload-pack=evil", "/d"]
    assert argv.index("--") > argv.index("clone")
    assert "--recurse-submodules" not in argv and "--recursive" not in argv


def test_clone_argv_refuses_a_destination_that_is_not_absolute():
    # A relative destination could begin with "-"; the caller always has an
    # absolute one.
    for dest in ("widget", "-widget", "", "./widget"):
        with pytest.raises(ValueError):
            clone.clone_argv(_URL, dest)


# --- clone_env -------------------------------------------------------------

def test_clone_env_forbids_prompts_and_pins_the_protocols():
    env = clone.clone_env({"PATH": "/usr/bin", "HOME": "/home/u"})
    assert env["PATH"] == "/usr/bin" and env["HOME"] == "/home/u"
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    # Overrides protocol.*.allow from every config file AND from -c.
    assert env["GIT_ALLOW_PROTOCOL"] == "https:ssh"
    # Set and empty: git then runs no askpass program at all (it would
    # otherwise fall back to core.askPass, then SSH_ASKPASS).
    assert env["GIT_ASKPASS"] == ""
    assert env["SSH_ASKPASS_REQUIRE"] == "never"
    assert env["GCM_INTERACTIVE"] == "never"


def test_clone_env_overrides_what_the_service_inherited():
    env = clone.clone_env({
        "PATH": "/usr/bin",
        "GIT_ALLOW_PROTOCOL": "file:ext:https",      # would re-allow ext:: and file:
        "GIT_TERMINAL_PROMPT": "1",
        "GIT_ASKPASS": "/usr/bin/ksshaskpass",
        "SSH_ASKPASS": "/usr/bin/ksshaskpass",
        "SSH_ASKPASS_REQUIRE": "force",
        # Left over from a hook or a wrapper: would point git at another repo.
        "GIT_DIR": "/home/u/other/.git",
        "GIT_WORK_TREE": "/home/u/other",
        "GIT_INDEX_FILE": "/home/u/other/.git/index",
        "GIT_OBJECT_DIRECTORY": "/home/u/other/.git/objects",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES": "/x",
        "GIT_COMMON_DIR": "/home/u/other/.git",
        "GIT_NAMESPACE": "ns",
        # The user's own transport settings stay.
        "GIT_SSH_COMMAND": "ssh -i /home/u/.ssh/work",
        "GIT_SSL_CAINFO": "/etc/ssl/corp.pem",
        "HTTPS_PROXY": "http://proxy:3128",
    })
    assert env["GIT_ALLOW_PROTOCOL"] == "https:ssh"
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GIT_ASKPASS"] == ""
    assert env["SSH_ASKPASS_REQUIRE"] == "never"
    for gone in ("SSH_ASKPASS", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE",
                 "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
                 "GIT_COMMON_DIR", "GIT_NAMESPACE"):
        assert gone not in env
    assert env["GIT_SSH_COMMAND"] == "ssh -i /home/u/.ssh/work"
    assert env["GIT_SSL_CAINFO"] == "/etc/ssl/corp.pem"
    assert env["HTTPS_PROXY"] == "http://proxy:3128"


def test_clone_env_does_not_change_the_mapping_it_was_given():
    base = {"PATH": "/usr/bin", "GIT_DIR": "/x"}
    clone.clone_env(base)
    assert base == {"PATH": "/usr/bin", "GIT_DIR": "/x"}


# --- error_tail ------------------------------------------------------------

def test_error_tail_is_one_plain_line():
    raw = b"Cloning into '/d'...\nfatal: repository 'https://h/x' not found\n"
    assert clone.error_tail(raw, 300) == \
        "Cloning into '/d'... fatal: repository 'https://h/x' not found"


def test_error_tail_strips_control_and_invisible_characters():
    raw = ("remote: \x1b[31mred\x1b[0m\x07\x00 ok\r\n\u202eevil\u200b\u2028next"
           .encode("utf-8"))
    out = clone.error_tail(raw, 300)
    assert out == "remote: [31mred[0m ok evil next"
    assert all(ch.isprintable() for ch in out)


def test_error_tail_keeps_the_end_and_is_bounded():
    raw = b"noise " * 500 + b"fatal: the real reason"
    out = clone.error_tail(raw, 40)
    assert len(out) <= 40
    assert out.endswith("fatal: the real reason")


def test_error_tail_survives_bytes_that_are_not_text():
    out = clone.error_tail(b"\xff\xfe\x80 fatal: bad \xc3", 300)
    assert "fatal: bad" in out and all(ch.isprintable() for ch in out)


def test_error_tail_of_zero_is_nothing():
    assert clone.error_tail(b"fatal: something", 0) == ""
    assert clone.error_tail(b"", 300) == ""


# --- clone: the whole request ----------------------------------------------

def test_clone_runs_git_into_a_new_folder_named_after_the_repository():
    cloner, res = _clone()
    assert res == clone.CloneResult(True, "cloned into /home/u/projects/widget",
                                    "/home/u/projects/widget")
    assert cloner.calls == [
        (clone.clone_argv(_URL, "/home/u/projects/widget"), "/home/u/projects/widget", 90)]


def test_clone_uses_the_name_it_was_given():
    cloner, res = _clone(name="my copy", parent="/home/u/projects/")
    assert res.ok and res.path == "/home/u/projects/my copy"
    assert cloner.calls[0][0][-1] == "/home/u/projects/my copy"
    # A blank name means "name it after the repository".
    _cloner, res = _clone(name="")
    assert res.path == "/home/u/projects/widget"


@pytest.mark.parametrize("url", [
    "ext::sh -c touch% /tmp/pwned",
    "--upload-pack=touch /tmp/pwned",
    "-oProxyCommand=x@host.example:repo.git",
    "git@-oProxyCommand=x:repo.git",
    "file:///etc",
    "/home/u/projects",
    "https://github.com/acme/widget.git\n",
    "https://github.com/acme/widget.git\x00",
    None,
])
def test_clone_refuses_a_hostile_address_without_running_anything(url):
    _cloner, res = _clone(FakeCloner(forbid=True), url=url)
    assert not res.ok and res.path is None
    assert res.message.startswith("clone: ")


@pytest.mark.parametrize("name", ["..", ".", "a/b", "../../escape", "/abs", "-rf",
                                  "nul\x00", "new\nline", " pad", "x" * 256, 5])
def test_clone_refuses_a_folder_name_that_is_not_one_plain_component(name):
    _cloner, res = _clone(FakeCloner(forbid=True), name=name)
    assert not res.ok and res.path is None


def test_clone_refuses_when_the_address_gives_no_usable_name():
    _cloner, res = _clone(FakeCloner(forbid=True), url="https://github.com/acme/.git")
    assert not res.ok and "name" in res.message
    # ...and is fine once a name is given.
    _cloner, res = _clone(url="https://github.com/acme/.git", name="acme")
    assert res.ok and res.path == "/home/u/projects/acme"


@pytest.mark.parametrize("parent", ["/home/u/nope", "relative", "", "~", None,
                                    "/mnt/flaky", "/has\x00nul"])
def test_clone_refuses_a_parent_that_is_not_a_confirmed_directory(parent):
    _cloner, res = _clone(FakeCloner(forbid=True), parent=parent)
    assert not res.ok and res.path is None


def test_clone_refuses_a_path_that_is_too_long():
    deep = "/" + "/".join(["d" * 200] * 20)           # fine as a parent on its own
    _cloner, res = _clone(FakeCloner(forbid=True), browser=FakeBrowser(dirs={deep}),
                          parent=deep, name="n" * 100)
    assert not res.ok and "too long" in res.message


@pytest.mark.parametrize("status,needle", [
    ("exists", "already exists"),
    ("missing", "no longer a directory"),
    ("denied", "no permission"),
    ("no-git", "git is not installed"),
    ("timeout", "new_session_clone_timeout_seconds"),
    ("failed", "git could not clone"),
    ("something-new", "git could not clone"),      # an unknown answer is never a success
])
def test_clone_reports_each_way_it_can_fail(status, needle):
    _cloner, res = _clone(FakeCloner(status=status))
    assert not res.ok and res.path is None
    assert needle in res.message


def test_a_destination_that_already_exists_is_never_described_as_cloned():
    _cloner, res = _clone(FakeCloner(status="exists"))
    assert res.message == "clone: /home/u/projects/widget already exists"


def test_a_failed_clone_shows_a_bounded_clean_tail_of_what_git_said():
    noise = b"remote: \x1b[31m" + b"A" * 5000 + b"\nfatal: Authentication failed\x07\n"
    _cloner, res = _clone(FakeCloner(status="failed", stderr=noise), error_chars=60)
    assert not res.ok
    assert res.message.endswith("fatal: Authentication failed")
    assert len(res.message) <= len("clone: git could not clone it: ") + 60
    assert all(ch.isprintable() for ch in res.message)


def test_a_failed_clone_with_the_tail_switched_off_says_nothing_from_git():
    _cloner, res = _clone(FakeCloner(status="failed", stderr=b"fatal: secret detail"),
                          error_chars=0)
    assert res.message == "clone: git could not clone it"


def test_a_failure_that_could_not_be_cleaned_up_names_what_was_left():
    _cloner, res = _clone(FakeCloner(status="failed", removed=False))
    assert not res.ok and res.path is None
    assert "/home/u/projects/widget" in res.message and "left" in res.message
    _cloner, res = _clone(FakeCloner(status="timeout", removed=False))
    assert "/home/u/projects/widget" in res.message and "left" in res.message


def test_the_timeout_passed_to_the_cloner_is_the_configured_one():
    cloner, _res = _clone(timeout_seconds=7)
    assert cloner.calls[0][2] == 7
