"""Host predicate tests (crr.adapters.host)."""

from types import SimpleNamespace

import pytest

from crr.adapters import host


def test_is_wsl_reads_proc_version(tmp_path):
    micro = tmp_path / "version_wsl"
    micro.write_text("Linux version 5.15.0-microsoft-standard-WSL2 ...", encoding="utf-8")
    assert host.is_wsl(str(micro)) is True

    native = tmp_path / "version_native"
    native.write_text("Linux version 6.8.0-generic ...", encoding="utf-8")
    assert host.is_wsl(str(native)) is False

    assert host.is_wsl(str(tmp_path / "missing")) is False  # absent -> not WSL


# --- login shell (#152) ------------------------------------------------------
#
# An adopted session has no registration to read a shell from, so Un-tmux
# reopens it in the user's login shell, the one that carries the shim.


def _passwd(monkeypatch, getpwuid):
    # Both are absent on native Windows, where CI also runs this file.
    monkeypatch.setattr(host, "pwd", SimpleNamespace(getpwuid=getpwuid))
    monkeypatch.setattr(host.os, "getuid", lambda: 1000, raising=False)


def _passwd_shell(monkeypatch, shell):
    _passwd(monkeypatch, lambda uid: SimpleNamespace(pw_shell=shell))


@pytest.mark.parametrize("path, expected", [
    ("/usr/bin/fish", "fish"),
    ("/bin/zsh", "zsh"),
    ("/bin/bash", "bash"),
])
def test_login_shell_comes_from_the_passwd_entry(monkeypatch, path, expected):
    _passwd_shell(monkeypatch, path)
    assert host.login_shell() == expected


def test_login_shell_ignores_a_shell_variable_that_disagrees(monkeypatch):
    # $SHELL describes whatever started crr, which need not be the user.
    _passwd_shell(monkeypatch, "/usr/bin/fish")
    monkeypatch.setenv("SHELL", "/bin/zsh")
    assert host.login_shell() == "fish"


@pytest.mark.parametrize("path", ["/usr/sbin/nologin", "/bin/dash", ""])
def test_login_shell_falls_back_to_bash_for_a_shell_the_journal_cannot_hold(monkeypatch, path):
    _passwd_shell(monkeypatch, path)
    assert host.login_shell() == "bash"


def test_login_shell_falls_back_to_bash_without_a_passwd_entry(monkeypatch):
    def missing(uid):
        raise KeyError(uid)

    _passwd(monkeypatch, missing)
    assert host.login_shell() == "bash"


def test_login_shell_falls_back_to_bash_on_a_host_without_pwd(monkeypatch):
    # Native Windows has no pwd module, and crr.cli imports this one.
    monkeypatch.setattr(host, "pwd", None)
    assert host.login_shell() == "bash"


# --- distro name at call time (#54) ---------------------------------------
#
# crr systemd bakes WSL_DISTRO_NAME into the unit because a service inherits
# no such variable. Baked values go stale silently: rename the distro and the
# tab spawner targets a distro that no longer exists. `wslpath -w /` reports
# the CURRENT registered name and needs no interop, so it survives a rename.

def test_distro_name_is_parsed_from_wslpath():
    assert host.distro_name_from_wslpath("\\\\wsl.localhost\\Ubuntu-24.04\\") == "Ubuntu-24.04"


def test_distro_name_handles_the_older_wsl_dollar_form():
    assert host.distro_name_from_wslpath("\\\\wsl$\\Ubuntu-22.04\\") == "Ubuntu-22.04"


def test_distro_name_returns_none_for_anything_unrecognised():
    for junk in ("", "C:\\Users\\Infin", "/home/evan", "\\\\wsl.localhost\\", "garbage"):
        assert host.distro_name_from_wslpath(junk) is None


def test_distro_name_prefers_wslpath_then_env_then_nothing(monkeypatch):
    # wslpath wins: it reflects a rename the baked env var would not.
    monkeypatch.setattr(host, "_wslpath_root", lambda timeout=None: "\\\\wsl.localhost\\Renamed\\")
    assert host.distro_name({"WSL_DISTRO_NAME": "Stale-Name"}) == "Renamed"
    # wslpath unavailable (missing binary, odd output) -> fall back to the env.
    monkeypatch.setattr(host, "_wslpath_root", lambda timeout=None: None)
    assert host.distro_name({"WSL_DISTRO_NAME": "Baked-Name"}) == "Baked-Name"
    # Neither -> None, and the caller omits --distribution as it does today.
    assert host.distro_name({}) is None


def test_systemd_booted_is_sd_booteds_runtime_dir_test(tmp_path):
    # sd_booted(3): systemd is PID 1 exactly when /run/systemd/system exists.
    assert host.systemd_booted(str(tmp_path)) is True
    assert host.systemd_booted(str(tmp_path / "missing")) is False
