"""launchd agents adapter tests (macOS Phase 2).

The launchd analogue of ``test_systemd.py``. Plists are built with
``plistlib`` (stdlib), so the strongest assertions parse the generated
XML back into a dict and check *structure* — these run on every CI
runner, not just macOS. A gated ``plutil -lint`` check is the macOS
real-tool gate (the analogue of ``systemd-analyze verify`` / ``node
--check``); note it only validates well-formedness, so the ``plistlib``
asserts carry the semantic weight.
"""

import os
import plistlib
import shutil
import subprocess

import pytest

from crr.adapters import launchd
from crr.core import artifact_stamp


def _parse(content: str) -> dict:
    return plistlib.loads(content.encode("utf-8"))


def test_revive_agent_runs_crr_revive_on_an_interval():
    plist = _parse(launchd.revive_agent_plist(
        crr_bin="/opt/crr/bin/crr",
        path="/opt/crr/bin:/usr/bin:/bin",
        interval_seconds=30,
    ))
    assert plist["Label"] == launchd.REVIVE_LABEL
    assert plist["ProgramArguments"] == ["/opt/crr/bin/crr", "revive"]
    assert plist["StartInterval"] == 30
    assert plist["RunAtLoad"] is True
    # [lesson: interop PATH] — a launchd agent gets a minimal default PATH
    # that excludes Homebrew, so the resolved PATH must be baked in or every
    # revival execs into a missing `claude`/`tmux` and dies instantly.
    assert plist["EnvironmentVariables"]["PATH"] == "/opt/crr/bin:/usr/bin:/bin"


def test_web_agent_runs_crr_web_and_keeps_alive():
    plist = _parse(launchd.web_agent_plist(
        crr_bin="/opt/crr/bin/crr",
        path="/opt/crr/bin:/usr/bin",
        port=8377,
    ))
    assert plist["Label"] == launchd.WEB_LABEL
    assert plist["ProgramArguments"] == ["/opt/crr/bin/crr", "web", "--port", "8377"]
    # KeepAlive + RunAtLoad keep the dashboard up while logged in and bring
    # it back at login — NOT headless-across-reboot like Linux linger (user
    # agents have no linger equivalent; that would need a LaunchDaemon,
    # which DESIGN.md deliberately did not choose).
    assert plist["KeepAlive"] is True
    assert plist["RunAtLoad"] is True
    assert plist["EnvironmentVariables"]["PATH"] == "/opt/crr/bin:/usr/bin"


def test_generated_plists_have_the_plist_doctype_and_are_wellformed():
    # plistlib emits the Apple DOCTYPE + declaration; a smoke check that we
    # produce a real plist document, not a bare dict dump.
    content = launchd.revive_agent_plist(crr_bin="/c", path="/p", interval_seconds=5)
    assert content.startswith("<?xml")
    assert "<!DOCTYPE plist" in content


def test_mac_path_baseline_includes_homebrew_dirs():
    # Both Homebrew prefixes are in the baseline so a Mac revival resolves
    # `claude`/`tmux` regardless of Apple-Silicon vs Intel install layout.
    assert "/opt/homebrew/bin" in launchd._MAC_PATH_DIRS   # Apple Silicon
    assert "/usr/local/bin" in launchd._MAC_PATH_DIRS       # Intel


@pytest.mark.skipif(
    os.name == "nt",
    reason="asserts on POSIX path literals; os.path.abspath composes "
           "them under ntpath here, so they acquire a drive letter "
           "and the assertion measures path semantics rather than "
           "crr. The unit this PATH goes into targets Linux/macOS",
)
def test_resolve_service_path_includes_crr_dir_and_reports_missing(monkeypatch):
    # crr's own dir always leads the PATH; unresolved service binaries are
    # reported (a silent missing `claude` would kill every revival on exec).
    monkeypatch.setattr(launchd.shutil, "which", lambda name: None)
    path, missing = launchd.resolve_service_path("/opt/crr/bin/crr")
    assert path.split(":")[0] == "/opt/crr/bin"
    assert set(missing) == set(launchd.SERVICE_BINARIES)


def test_awake_agent_runs_the_loop_and_keeps_it_alive():
    import plistlib
    parsed = plistlib.loads(
        launchd.awake_agent_plist("/opt/crr/bin/crr", "/usr/bin").encode("utf-8"))
    assert parsed["Label"] == launchd.AWAKE_LABEL
    assert parsed["ProgramArguments"] == ["/opt/crr/bin/crr", "awake"]
    assert parsed["KeepAlive"] is True
    # RunAtLoad mirrors web_agent_plist: without it, `launchctl load -w`
    # marks the agent enabled but the hold does not actually start until
    # the next login — `crr launchd --install` would silently install a
    # hold that isn't holding.
    assert parsed["RunAtLoad"] is True
    assert parsed["EnvironmentVariables"]["PATH"] == "/usr/bin"


def test_awake_agent_has_no_start_interval():
    # It is a long-running loop, not a periodic job. A StartInterval would
    # spawn a second loop alongside the first, and two holders would fight.
    import plistlib
    parsed = plistlib.loads(
        launchd.awake_agent_plist("/opt/crr/bin/crr", "/usr/bin").encode("utf-8"))
    assert "StartInterval" not in parsed


def test_agent_dir_is_library_launchagents():
    from pathlib import Path
    assert launchd.agent_dir(Path("/Users/u")) == Path("/Users/u/Library/LaunchAgents")


def test_write_agents_writes_all_named_files(tmp_path):
    paths = launchd.write_agents(tmp_path, {
        launchd.REVIVE_PLIST: "REVIVE", launchd.WEB_PLIST: "WEB",
    })
    names = {p.name for p in paths}
    assert names == {launchd.REVIVE_PLIST, launchd.WEB_PLIST}
    assert (tmp_path / launchd.WEB_PLIST).read_text() == "WEB"


def test_enable_commands_load_all_agents(tmp_path):
    cmds = launchd.enable_commands(tmp_path)
    revive = str(tmp_path / launchd.REVIVE_PLIST)
    web = str(tmp_path / launchd.WEB_PLIST)
    awake = str(tmp_path / launchd.AWAKE_PLIST)
    assert ["launchctl", "load", "-w", revive] in cmds
    assert ["launchctl", "load", "-w", web] in cmds
    assert ["launchctl", "load", "-w", awake] in cmds


def test_disable_commands_unload_all_agents(tmp_path):
    cmds = launchd.disable_commands(tmp_path)
    assert cmds == [
        ["launchctl", "unload", "-w", str(tmp_path / launchd.REVIVE_PLIST)],
        ["launchctl", "unload", "-w", str(tmp_path / launchd.WEB_PLIST)],
        ["launchctl", "unload", "-w", str(tmp_path / launchd.AWAKE_PLIST)],
    ]


@pytest.mark.skipif(shutil.which("plutil") is None, reason="plutil not available (non-macOS)")
def test_generated_plists_pass_plutil_lint(tmp_path):
    # macOS real-tool gate: plutil must accept the generated plists. Uses a
    # binary that exists as the stand-in crr_bin; plutil -lint checks
    # well-formedness only, so a runner lacking tmux/claude still passes —
    # those just land in `missing`, which is the behavior we want.
    crr_bin = shutil.which("true")
    path, _ = launchd.resolve_service_path(crr_bin)
    agents = {
        launchd.REVIVE_PLIST: launchd.revive_agent_plist(crr_bin=crr_bin, path=path, interval_seconds=30),
        launchd.WEB_PLIST: launchd.web_agent_plist(crr_bin=crr_bin, path=path, port=8377),
        launchd.AWAKE_PLIST: launchd.awake_agent_plist(crr_bin=crr_bin, path=path),
    }
    for p in launchd.write_agents(tmp_path, agents):
        result = subprocess.run(["plutil", "-lint", str(p)], capture_output=True, text=True)
        assert result.returncode == 0, f"{p.name}: {result.stdout}{result.stderr}"


# --- PATH order (#165) ----------------------------------------------------------------

def _install(directory, *names):
    directory.mkdir(parents=True, exist_ok=True)
    for name in names:
        binary = directory / name
        binary.write_text("#!/bin/sh\n")
        binary.chmod(0o755)
    return directory


@pytest.mark.skipif(os.name == "nt", reason="POSIX PATH semantics; the unit targets macOS")
def test_every_service_binary_resolves_to_what_the_shell_found(tmp_path, monkeypatch):
    # tmux and ps live in /usr/bin, claude in ~/.local/bin, and an old claude
    # sits in /usr/bin too. Adding dirs per binary put /usr/bin first, so the
    # service ran the old claude while the shell ran the new one.
    local = _install(tmp_path / "home" / ".local" / "bin", "claude")
    system = _install(tmp_path / "usr" / "bin", "tmux", "ps", "claude")
    monkeypatch.setenv("PATH", f"{local}{os.pathsep}{system}")

    path, missing = launchd.resolve_service_path("/opt/crr/bin/crr")

    assert missing == []
    for name in launchd.SERVICE_BINARIES:
        assert shutil.which(name, path=path) == shutil.which(name), name


@pytest.mark.skipif(os.name == "nt", reason="POSIX PATH semantics")
def test_crrs_own_dir_never_shadows_the_shells_claude(tmp_path, monkeypatch):
    # crr installed beside an old claude (npm's /usr/local prefix) must not
    # put that claude ahead of the one the shell runs.
    local = _install(tmp_path / "home" / ".local" / "bin", "claude")
    own = _install(tmp_path / "usr" / "local" / "bin", "crr", "claude")
    system = _install(tmp_path / "usr" / "bin", "tmux", "ps")
    monkeypatch.setenv("PATH", os.pathsep.join(map(str, (local, own, system))))

    path, _ = launchd.resolve_service_path(str(own / "crr"))

    for name in launchd.SERVICE_BINARIES:
        assert shutil.which(name, path=path) == shutil.which(name), name
    assert str(own) in path.split(os.pathsep)


# --- the installed watchdog's PATH (#189) ------------------------------------

@pytest.mark.real_service_probes
def test_installed_revive_path_reads_the_revive_agent(tmp_path):
    assert launchd.installed_revive_path(tmp_path) is None      # nothing installed
    launchd.write_agents(launchd.agent_dir(tmp_path), {
        launchd.REVIVE_PLIST: launchd.revive_agent_plist("/x/crr", "/opt/homebrew/bin:/usr/bin", 60)})
    assert launchd.installed_revive_path(tmp_path) == "/opt/homebrew/bin:/usr/bin"


@pytest.mark.real_service_probes
@pytest.mark.parametrize("content", [
    b"not a plist",
    b'<?xml version="1.0"?><plist><dict><key>Label</key>',      # cut short
    plistlib.dumps(["not", "a", "dict"]),
    plistlib.dumps({"Label": "x"}),                              # no EnvironmentVariables
    plistlib.dumps({"EnvironmentVariables": {"HOME": "/h"}}),    # no PATH
    plistlib.dumps({"EnvironmentVariables": {"PATH": ""}}),
    plistlib.dumps({"EnvironmentVariables": "PATH=/x"}),
])
def test_installed_revive_path_is_none_for_a_malformed_agent(tmp_path, content):
    ad = launchd.agent_dir(tmp_path)
    ad.mkdir(parents=True)
    (ad / launchd.REVIVE_PLIST).write_bytes(content)
    assert launchd.installed_revive_path(tmp_path) is None


# --- version stamp (audit F10, #46) -------------------------------------------
# plistlib writes no comments, so the stamp is put in as an XML comment
# after serializing. A comment is dropped by the plist parser, so launchd
# is handed the same dictionary as before: no key it could object to.

def _agents():
    return {
        launchd.REVIVE_PLIST: launchd.revive_agent_plist("/x/crr", "/usr/bin:/bin", 30),
        launchd.WEB_PLIST: launchd.web_agent_plist("/x/crr", "/usr/bin:/bin", 8377),
        launchd.AWAKE_PLIST: launchd.awake_agent_plist("/x/crr", "/usr/bin:/bin"),
    }


def test_generated_plists_carry_a_version_stamp():
    stamp = artifact_stamp.current()
    for name, content in _agents().items():
        assert f"<!-- {stamp.text()} -->" in content, name
        assert artifact_stamp.parse(content) == stamp
        # Where `head` shows it: the first line inside the root dict.
        lines = content.splitlines()
        assert lines[lines.index("<dict>") + 1].strip() == f"<!-- {stamp.text()} -->"


def test_the_stamp_adds_no_key_to_the_plist():
    keys = {
        launchd.REVIVE_PLIST: {"Label", "ProgramArguments", "StartInterval", "RunAtLoad", "EnvironmentVariables"},
        launchd.WEB_PLIST: {"Label", "ProgramArguments", "KeepAlive", "RunAtLoad", "EnvironmentVariables"},
        launchd.AWAKE_PLIST: {"Label", "ProgramArguments", "KeepAlive", "RunAtLoad", "EnvironmentVariables"},
    }
    for name, content in _agents().items():
        plist = _parse(content)
        assert set(plist) == keys[name]
        assert set(plist["EnvironmentVariables"]) == {"PATH"}


def test_a_stamp_cannot_break_the_comment_it_sits_in(monkeypatch):
    # "--" is not allowed inside an XML comment; a version string holding
    # one must not cost a Mac its watchdog.
    monkeypatch.setattr(artifact_stamp, "current", lambda: artifact_stamp.Stamp("1.0--x-->", 3))
    plist = _parse(launchd.revive_agent_plist("/x/crr", "/usr/bin", 30))
    assert plist["ProgramArguments"] == ["/x/crr", "revive"]


def test_installed_stamps_reads_the_agents_that_exist(tmp_path):
    assert launchd.installed_stamps(tmp_path) == []          # nothing installed
    agents = _agents()
    del agents[launchd.AWAKE_PLIST]
    agents[launchd.WEB_PLIST] = plistlib.dumps({"Label": launchd.WEB_LABEL}).decode()   # pre-#46
    launchd.write_agents(launchd.agent_dir(tmp_path), agents)
    assert launchd.installed_stamps(tmp_path) == [
        (launchd.REVIVE_PLIST, artifact_stamp.current()),
        (launchd.WEB_PLIST, None),
    ]


def test_installed_stamps_reads_an_undecodable_agent_as_unstamped(tmp_path):
    launchd.agent_dir(tmp_path).mkdir(parents=True)
    (launchd.agent_dir(tmp_path) / launchd.REVIVE_PLIST).write_bytes(b"bplist00\xff\xfe")
    assert launchd.installed_stamps(tmp_path) == [(launchd.REVIVE_PLIST, None)]


@pytest.mark.skipif(shutil.which("plutil") is None, reason="plutil not available (non-macOS)")
def test_apples_parser_reads_the_stamped_plists_as_the_same_dictionary(tmp_path):
    # The macOS real-tool gate for the stamp: Apple's own property-list
    # parser must hand back exactly the dictionary plistlib wrote, comment
    # gone. (`plutil -lint` above checks they are well-formed.)
    import json
    for p in launchd.write_agents(tmp_path, _agents()):
        result = subprocess.run(["plutil", "-convert", "json", "-o", "-", str(p)],
                                capture_output=True, text=True)
        assert result.returncode == 0, f"{p.name}: {result.stdout}{result.stderr}"
        assert json.loads(result.stdout) == _parse(p.read_text(encoding="utf-8"))
