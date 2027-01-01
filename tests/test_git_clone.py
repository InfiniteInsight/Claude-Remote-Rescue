"""The git-clone adapter (adapters/git_clone): the process and the folder.

Three groups:

- a stand-in ``git`` (a shell script first on PATH) pins what the adapter
  does around the process: claiming the destination, the environment, no
  input, the time limit, cleaning up after a failure;
- the real ``git`` proves its protocol policy refuses the dangerous
  transports even for an address that never went through the allowlist;
- the real ``git`` clones a real repository over ``https://localhost``,
  served here with a throwaway certificate, through the unmodified
  allowlist.
"""

import functools
import http.server
import os
import shutil
import ssl
import stat
import subprocess
import sys
import threading
import time

import pytest

from crr.adapters.dir_browser import OsDirectoryBrowser
from crr.adapters.git_clone import SubprocessGitCloner
from crr.core import clone

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")

_URL = "https://example.invalid/acme/widget.git"


def _fake_git(tmp_path, monkeypatch, script):
    """Put a stand-in ``git`` first on PATH. It is told where the test's
    scratch directory is through CRR_TEST_OUT."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    path = bindir / "git"
    path.write_text("#!/bin/sh\n" + script)
    path.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.setenv("CRR_TEST_OUT", str(out))
    return out


def _run(tmp_path, timeout=20, name="widget"):
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    dest = str(work / name)
    return dest, SubprocessGitCloner().clone(clone.clone_argv(_URL, dest), dest, timeout=timeout)


# --- with a stand-in git ----------------------------------------------------

def test_the_argv_reaches_git_word_for_word(tmp_path, monkeypatch):
    out = _fake_git(tmp_path, monkeypatch,
                    'for a in "$@"; do printf "%s\\n" "$a"; done > "$CRR_TEST_OUT/argv"\n')
    dest, run = _run(tmp_path)
    assert run.status == "cloned"
    assert (out / "argv").read_text().splitlines() == clone.clone_argv(_URL, dest)[1:]


def test_the_destination_is_created_before_git_runs_and_kept_on_success(tmp_path, monkeypatch):
    _fake_git(tmp_path, monkeypatch,
              'for last; do :; done\n[ -d "$last" ] || exit 9\necho data > "$last/file"\n')
    dest, run = _run(tmp_path)
    assert run.status == "cloned" and run.removed is True
    assert open(os.path.join(dest, "file")).read() == "data\n"


def test_git_runs_with_the_hardened_environment(tmp_path, monkeypatch):
    out = _fake_git(tmp_path, monkeypatch, 'env > "$CRR_TEST_OUT/env"\npwd > "$CRR_TEST_OUT/cwd"\n')
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file:ext")
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "1")
    monkeypatch.setenv("GIT_ASKPASS", "/usr/bin/some-askpass")
    monkeypatch.setenv("SSH_ASKPASS", "/usr/bin/some-askpass")
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "elsewhere"))
    _dest, run = _run(tmp_path)
    assert run.status == "cloned"
    env = dict(line.split("=", 1) for line in (out / "env").read_text().splitlines()
               if "=" in line)
    assert env["GIT_ALLOW_PROTOCOL"] == "https:ssh"
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GIT_ASKPASS"] == ""
    assert "SSH_ASKPASS" not in env and "GIT_DIR" not in env
    # Not run from inside whatever repository the service was started in.
    assert (out / "cwd").read_text().strip() == "/"


def test_git_has_no_input_to_read(tmp_path, monkeypatch):
    out = _fake_git(tmp_path, monkeypatch,
                    'if read answer; then echo got > "$CRR_TEST_OUT/stdin"; '
                    'else echo eof > "$CRR_TEST_OUT/stdin"; fi\n')
    _dest, run = _run(tmp_path)
    assert run.status == "cloned"
    assert (out / "stdin").read_text().strip() == "eof"


def test_git_leads_its_own_session_away_from_any_terminal(tmp_path, monkeypatch):
    # Asked through Python, not `ps -o sid=`: macOS's ps has no such column.
    # `exec` keeps the shell's pid, so these are the ids of the process the
    # cloner started.
    out = _fake_git(tmp_path, monkeypatch,
                    'echo $$ > "$CRR_TEST_OUT/pid"\n'
                    f'exec "{sys.executable}" -c "import os; print(os.getsid(0), os.getpgid(0))" '
                    '> "$CRR_TEST_OUT/ids"\n')
    _dest, run = _run(tmp_path)
    assert run.status == "cloned"
    pid = (out / "pid").read_text().strip()
    assert (out / "ids").read_text().split() == [pid, pid]
    assert int(pid) != os.getpid() and os.getsid(0) != int(pid)


def test_a_failed_clone_removes_the_folder_it_created(tmp_path, monkeypatch):
    _fake_git(tmp_path, monkeypatch,
              'for last; do :; done\nmkdir -p "$last/.git/objects"\necho partial > "$last/.git/objects/x"\n'
              'chmod 444 "$last/.git/objects/x"\necho "fatal: repository not found" >&2\nexit 128\n')
    dest, run = _run(tmp_path)
    assert run.status == "failed" and run.removed is True
    assert not os.path.lexists(dest)
    assert run.stderr_tail == b"fatal: repository not found\n"
    # Nothing else in the parent was touched.
    assert os.listdir(os.path.dirname(dest)) == []


def test_an_existing_destination_is_refused_and_git_never_runs(tmp_path, monkeypatch):
    out = _fake_git(tmp_path, monkeypatch, 'echo ran > "$CRR_TEST_OUT/ran"\n')
    work = tmp_path / "work"
    (work / "widget").mkdir(parents=True)
    (work / "widget" / "keep.txt").write_text("keep")
    dest, run = _run(tmp_path)
    assert run.status == "exists"
    assert not (out / "ran").exists()
    assert (work / "widget" / "keep.txt").read_text() == "keep"      # and not removed


@pytest.mark.parametrize("kind", ["file", "symlink", "dangling-symlink"])
def test_anything_at_the_destination_is_a_refusal(tmp_path, monkeypatch, kind):
    out = _fake_git(tmp_path, monkeypatch, 'echo ran > "$CRR_TEST_OUT/ran"\n')
    work = tmp_path / "work"
    work.mkdir()
    target = tmp_path / "target"
    target.mkdir()
    if kind == "file":
        (work / "widget").write_text("a file")
    elif kind == "symlink":
        (work / "widget").symlink_to(target)
    else:
        (work / "widget").symlink_to(tmp_path / "nowhere")
    _dest, run = _run(tmp_path)
    assert run.status == "exists" and not (out / "ran").exists()
    assert os.path.lexists(work / "widget") and os.listdir(target) == []


def test_a_parent_that_has_gone_is_missing_not_created(tmp_path, monkeypatch):
    _fake_git(tmp_path, monkeypatch, "exit 0\n")
    dest = str(tmp_path / "no" / "such" / "widget")
    run = SubprocessGitCloner().clone(clone.clone_argv(_URL, dest), dest, timeout=5)
    assert run.status == "missing"
    assert not (tmp_path / "no").exists()


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0,
                    reason="root is not stopped by directory permissions")
def test_a_parent_that_cannot_be_written_is_denied(tmp_path, monkeypatch):
    _fake_git(tmp_path, monkeypatch, "exit 0\n")
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o555)
    try:
        dest = str(locked / "widget")
        run = SubprocessGitCloner().clone(clone.clone_argv(_URL, dest), dest, timeout=5)
    finally:
        locked.chmod(0o755)
    assert run.status == "denied"


def test_no_git_on_the_path_creates_nothing(tmp_path, monkeypatch):
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    cloner = SubprocessGitCloner()
    assert cloner.available() is False
    dest, run = _run(tmp_path)
    assert run.status == "no-git"
    assert not os.path.lexists(dest)


def test_the_time_limit_stops_git_and_everything_it_started(tmp_path, monkeypatch):
    out = _fake_git(tmp_path, monkeypatch,
                    'for last; do :; done\necho partial > "$last/partial"\n'
                    'sleep 300 &\necho $! > "$CRR_TEST_OUT/child"\necho $$ > "$CRR_TEST_OUT/pid"\n'
                    'echo "still going" >&2\nwait\n')
    started = time.monotonic()
    dest, run = _run(tmp_path, timeout=1.5)
    elapsed = time.monotonic() - started
    assert run.status == "timeout" and run.removed is True
    assert elapsed < 10
    assert not os.path.lexists(dest)
    assert run.stderr_tail == b"still going\n"
    # The helper it left in the background is gone too, not orphaned.
    for name in ("pid", "child"):
        pid = int((out / name).read_text())
        for _ in range(50):
            if not _alive(pid):
                break
            time.sleep(0.1)
        assert not _alive(pid), f"{name} {pid} survived the time limit"


def _alive(pid):
    try:
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def test_a_flood_of_output_is_kept_to_its_last_few_kilobytes(tmp_path, monkeypatch):
    _fake_git(tmp_path, monkeypatch,
              'i=0\nwhile [ $i -lt 400 ]; do\n'
              '  printf "%01024d\\n" $i >&2\n  i=$((i+1))\ndone\n'
              'echo "fatal: the end" >&2\nexit 1\n')
    _dest, run = _run(tmp_path)
    assert run.status == "failed"
    assert len(run.stderr_tail) <= 16 * 1024
    assert run.stderr_tail.endswith(b"fatal: the end\n")


def test_cleanup_leaves_a_folder_it_did_not_create(tmp_path, monkeypatch):
    # Something replaced the destination while git ran. It is not the
    # directory this call made, so it is not removed.
    _fake_git(tmp_path, monkeypatch,
              'for last; do :; done\nmv "$last" "$last.moved"\nmkdir "$last"\n'
              'echo precious > "$last/precious"\nexit 1\n')
    dest, run = _run(tmp_path)
    assert run.status == "failed" and run.removed is False
    assert open(os.path.join(dest, "precious")).read() == "precious\n"


def test_cleanup_does_not_follow_a_symlink_put_in_place_of_the_folder(tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious").write_text("precious")
    monkeypatch.setenv("CRR_TEST_OUTSIDE", str(outside))
    _fake_git(tmp_path, monkeypatch,
              'for last; do :; done\nrmdir "$last"\nln -s "$CRR_TEST_OUTSIDE" "$last"\nexit 1\n')
    dest, run = _run(tmp_path)
    assert run.status == "failed" and run.removed is False
    assert (outside / "precious").read_text() == "precious"
    assert os.path.islink(dest)


def test_cleanup_removes_symlinks_inside_the_clone_without_following_them(tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious").write_text("precious")
    monkeypatch.setenv("CRR_TEST_OUTSIDE", str(outside))
    _fake_git(tmp_path, monkeypatch,
              'for last; do :; done\nln -s "$CRR_TEST_OUTSIDE" "$last/link"\nexit 1\n')
    dest, run = _run(tmp_path)
    assert run.status == "failed" and run.removed is True
    assert not os.path.lexists(dest)
    assert (outside / "precious").read_text() == "precious"


# --- with the real git ------------------------------------------------------

_GIT = shutil.which("git")
_OPENSSL = shutil.which("openssl")
needs_git = pytest.mark.skipif(_GIT is None, reason="git is not installed")
needs_https = pytest.mark.skipif(_GIT is None or _OPENSSL is None,
                                 reason="needs git and openssl")


def _git_env(monkeypatch, home):
    """Run the real git as a user with no configuration and no proxy."""
    home.mkdir(exist_ok=True)
    (home / "gitconfig").write_text("")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(home / "gitconfig"))
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy",
                 "ALL_PROXY", "all_proxy", "GIT_ALLOW_PROTOCOL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1")
    monkeypatch.setenv("no_proxy", "localhost,127.0.0.1")


def _bare_repo(root):
    """A bare repository with one commit, ready for dumb-HTTP serving."""
    env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
           "HOME": str(root)}
    ident = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    seed, bare = root / "seed", root / "src.git"

    def git(*args, cwd=None):
        subprocess.run([_GIT, *args], cwd=cwd, env=env, check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)

    git("init", "-q", "--bare", "-b", "main", str(bare))
    git("init", "-q", "-b", "main", str(seed))
    (seed / "f.txt").write_text("from the repository\n")
    git("add", "f.txt", cwd=seed)
    git(*ident, "commit", "-q", "-m", "first", cwd=seed)
    git("push", "-q", str(bare), "main", cwd=seed)
    git("update-server-info", cwd=bare)
    return bare


@needs_git
@pytest.mark.parametrize("make_url", [
    lambda root: "ext::sh -c touch% " + str(root / "PWNED"),
    lambda root: str(root / "src.git"),                     # a local path
    lambda root: "file://" + str(root / "src.git"),
], ids=["ext", "local-path", "file-url"])
@pytest.mark.parametrize("inherited", [None, "file:ext:https:ssh"],
                         ids=["clean-env", "hostile-GIT_ALLOW_PROTOCOL"])
def test_git_itself_refuses_the_dangerous_transports(tmp_path, monkeypatch, make_url, inherited):
    # Defense in depth: these addresses never get past clone.clean_url. Here
    # they are handed straight to the argv builder, as if the allowlist had
    # a hole, and git's protocol policy (-c and GIT_ALLOW_PROTOCOL) must
    # still refuse them, whatever the service inherited.
    _git_env(monkeypatch, tmp_path / "home")
    _bare_repo(tmp_path)
    if inherited:
        monkeypatch.setenv("GIT_ALLOW_PROTOCOL", inherited)
    url = make_url(tmp_path)
    with pytest.raises(clone.CloneError):
        clone.clean_url(url)
    dest = str(tmp_path / "dest")
    run = SubprocessGitCloner().clone(clone.clone_argv(url, dest), dest, timeout=30)
    assert run.status == "failed" and run.removed is True
    assert b"not allowed" in run.stderr_tail
    assert not os.path.lexists(dest)
    assert not (tmp_path / "PWNED").exists()


@needs_git
@pytest.mark.parametrize("url", [
    "--upload-pack=touch PWNED",
    "-oProxyCommand=touch PWNED",
    "--config=core.sshCommand=touch PWNED",
])
def test_git_reads_nothing_after_the_marker_as_an_option(tmp_path, monkeypatch, url):
    _git_env(monkeypatch, tmp_path / "home")
    monkeypatch.chdir(tmp_path)
    dest = str(tmp_path / "dest")
    run = SubprocessGitCloner().clone(clone.clone_argv(url, dest), dest, timeout=30)
    assert run.status == "failed"
    assert not os.path.lexists(dest)
    assert not (tmp_path / "PWNED").exists() and not os.path.exists("/PWNED")


class _PlainHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


class _RepoHandler(http.server.SimpleHTTPRequestHandler):
    plain_port = 0

    def do_GET(self):
        if self.path.startswith("/redirect.git"):
            # Send the client to the same repository over plain http.
            self.send_response(302)
            self.send_header("Location", f"http://localhost:{self.plain_port}/src.git"
                                         + self.path[len("/redirect.git"):])
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path.startswith("/private.git"):
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="private"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        super().do_GET()

    def log_message(self, *args):
        pass


@pytest.fixture
def https_repo(tmp_path, monkeypatch):
    """Serve a bare repository at https://localhost:<port>/src.git with a
    certificate made for this test, and make the real git trust exactly
    that certificate. The allowlist is not touched. (The same files are
    also served over plain http on another port, for the redirect test.)"""
    root = tmp_path / "served"
    root.mkdir()
    _bare_repo(root)
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(
        [_OPENSSL, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key),
         "-out", str(cert), "-days", "2", "-subj", "/CN=localhost",
         "-addext", "subjectAltName=DNS:localhost"],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
    plain = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(_PlainHandler, directory=str(root)))
    handler_cls = type("_Handler", (_RepoHandler,), {"plain_port": plain.server_address[1]})
    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(handler_cls, directory=str(root)))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(cert), str(key))
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    threads = [threading.Thread(target=srv.serve_forever, daemon=True)
               for srv in (server, plain)]
    for thread in threads:
        thread.start()
    _git_env(monkeypatch, tmp_path / "home")
    monkeypatch.setenv("GIT_SSL_CAINFO", str(cert))
    try:
        yield f"https://localhost:{server.server_address[1]}"
    finally:
        for srv in (server, plain):
            srv.shutdown()
            srv.server_close()
        for thread in threads:
            thread.join(5)


def _real_clone(tmp_path, url, name=None, timeout=60):
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    return work, clone.clone(OsDirectoryBrowser(), SubprocessGitCloner(), parent=str(work),
                             url=url, name=name, timeout_seconds=timeout, error_chars=300)


@needs_https
def test_a_real_clone_over_https_lands_in_a_new_folder(tmp_path, https_repo):
    url = https_repo + "/src.git"
    work, res = _real_clone(tmp_path, url)
    assert res.ok, res.message
    assert res.path == str(work / "src") and res.message == f"cloned into {work}/src"
    assert (work / "src" / "f.txt").read_text() == "from the repository\n"
    assert (work / "src" / ".git").is_dir()
    remote = subprocess.run([_GIT, "-C", res.path, "remote", "get-url", "origin"],
                            capture_output=True, text=True, timeout=30).stdout.strip()
    assert remote == url
    # A second clone to the same place is refused and changes nothing.
    (work / "src" / "mine.txt").write_text("mine")
    _work, again = _real_clone(tmp_path, url)
    assert not again.ok and "already exists" in again.message
    assert (work / "src" / "mine.txt").read_text() == "mine"
    # ...while another name is another clone.
    _work, named = _real_clone(tmp_path, url, name="second copy")
    assert named.ok and (work / "second copy" / "f.txt").is_file()


@needs_https
def test_a_real_clone_that_fails_leaves_no_folder_and_says_why(tmp_path, https_repo):
    work, res = _real_clone(tmp_path, https_repo + "/nope.git")
    assert not res.ok and res.path is None
    assert res.message.startswith("clone: git could not clone it: ")
    assert "not found" in res.message
    assert all(ch.isprintable() for ch in res.message)
    assert os.listdir(work) == []


@needs_https
def test_a_repository_that_wants_a_password_fails_at_once_and_asks_nobody(
        tmp_path, https_repo, monkeypatch):
    # The user has an askpass program configured three ways. None may run:
    # it would open a dialog on the host, or block until the time limit.
    marker = tmp_path / "ASKED"
    askpass = tmp_path / "askpass.sh"
    askpass.write_text(f"#!/bin/sh\necho asked >> '{marker}'\necho secret\n")
    askpass.chmod(askpass.stat().st_mode | stat.S_IXUSR)
    (tmp_path / "home" / "gitconfig").write_text(f"[core]\n\taskPass = {askpass}\n")
    monkeypatch.setenv("GIT_ASKPASS", str(askpass))
    monkeypatch.setenv("SSH_ASKPASS", str(askpass))
    monkeypatch.setenv("DISPLAY", ":0")
    started = time.monotonic()
    work, res = _real_clone(tmp_path, https_repo + "/private.git", timeout=30)
    assert not res.ok
    assert time.monotonic() - started < 20          # failed, did not wait for the limit
    assert "new_session_clone_timeout_seconds" not in res.message
    assert not marker.exists()
    assert os.listdir(work) == []


@needs_https
def test_the_server_cannot_send_the_clone_to_another_transport(tmp_path, https_repo):
    # The address is https and passes the allowlist; the server then
    # redirects to plain http. git's protocol policy refuses to follow.
    url = https_repo + "/redirect.git"
    # The redirect itself works: an unrestricted git follows it and clones.
    control = tmp_path / "control"
    done = subprocess.run([_GIT, "clone", "--quiet", "--", url, str(control)],
                          capture_output=True, timeout=60)
    assert done.returncode == 0 and (control / "f.txt").is_file(), done.stderr
    work, res = _real_clone(tmp_path, url)
    assert not res.ok and res.path is None
    assert os.listdir(work) == []


@needs_https
def test_a_url_rewrite_in_the_users_git_config_cannot_reach_a_local_path(
        tmp_path, https_repo):
    # url.<base>.insteadOf is the user's own configuration and is honoured,
    # but the protocol policy applies to the address AFTER the rewrite.
    served = tmp_path / "served"
    (tmp_path / "home" / "gitconfig").write_text(
        f'[url "{served}/"]\n\tinsteadOf = https://rewritten.invalid/\n')
    work, res = _real_clone(tmp_path, "https://rewritten.invalid/src.git")
    assert not res.ok and "not allowed" in res.message
    assert os.listdir(work) == []
