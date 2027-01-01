"""Suite-wide fixtures.

Currently one: a boot-identity stand-in for platforms crr has no adapter
for. See ``_boot_identity_on_unsupported_platforms`` for why that is a test
seam rather than a cover-up.
"""

import os
import platform

import pytest

from crr.adapters import boot_identity


def set_home(monkeypatch, path) -> None:
    """Point home-directory lookups at ``path``, on any platform.

    ``monkeypatch.setenv("HOME", ...)`` is a no-op on Windows:
    ``ntpath.expanduser`` — which is what ``Path.home()`` ends up in —
    consults ``USERPROFILE`` first and ``HOMEDRIVE``/``HOMEPATH`` after,
    and never looks at ``HOME`` at all. So every test that redirected home
    that way was quietly reading the real user profile there, finding no
    seeded transcripts, and failing on an assertion about discovery rather
    than about the environment it thought it had built.

    Both are set rather than branching: the shims read ``$HOME`` directly,
    so a Windows-only ``USERPROFILE`` would drift from what they see.
    """
    monkeypatch.setenv("HOME", str(path))
    monkeypatch.setenv("USERPROFILE", str(path))


def simulate_wsl_uid(monkeypatch, uid: int = 1000) -> None:
    """Give a WSL-simulating test a POSIX uid on a host that has none.

    ``crr reachable-at-boot --install`` under WSL runs inside a Linux
    distro, where ``os.getuid()`` always exists, and bakes it into the
    user-manager fallback unit. Tests drive that path on every runner by
    stubbing ``host.is_wsl``; on the Windows runner ``os`` has no
    ``getuid`` at all, so they failed with an ``AttributeError`` about the
    runner rather than anything about the install (#133).

    Supplied only where missing — on POSIX the real uid is used, exactly as
    before. Deliberately NOT autouse: a suite-wide ``os.getuid`` on Windows
    would hide a genuinely Windows-reachable call to it.
    """
    if not hasattr(os, "getuid"):
        monkeypatch.setattr(os, "getuid", lambda: uid, raising=False)


# Any string works; it only has to be stable within a run, because that is
# the entire contract the tests downstream of it depend on (an entry
# journaled this boot matches, one from a prior boot does not).
_FAKE_BOOT_ID = "conftest-boot-id-0000"


class _FakeBootIdentity:
    def current(self) -> str:
        return _FAKE_BOOT_ID


@pytest.fixture(autouse=True)
def _boot_identity_on_unsupported_platforms(request, monkeypatch):
    """Stand in for ``boot_identity.detect()`` where crr has no adapter.

    ``detect()`` raises ``NotImplementedError`` on anything that is not
    Linux or macOS, and it is reached from ~20 call sites in ``crr.cli`` —
    so on Windows every command exits 2 before it does anything, and 20
    tests fail with the same message about a seam none of them are about.
    ``test_cmd_reopen_stays_quiet_when_the_tab_opened`` already stubs the
    state dir, the tab spawner, ``ops.reopen`` and ``RealTmux``; boot
    identity is the one platform seam it forgot, because on POSIX it
    happened to work. Stubbing it here finishes that list.

    **This fixture does not claim crr works on the platform.** It cannot,
    and the claim would be false today (#75). What holds the honest line is
    ``test_boot_identity.py``, which opts out via the ``real_boot_identity``
    marker and asserts the raise directly. If that ever became a stub too,
    the gap would go silent — which is the whole failure mode this comment
    exists to prevent.
    """
    if "real_boot_identity" in request.keywords:
        return
    if platform.system() in ("Linux", "Darwin"):
        return
    monkeypatch.setattr(boot_identity, "detect", lambda: _FakeBootIdentity())


@pytest.fixture(autouse=True)
def _forbid_unstubbed_exec(monkeypatch):
    """Make a reached-but-unstubbed exec seam fail loudly, not silently.

    ``crr.cli._exec`` is ``os.execvp``: reaching it replaces the running
    process. In a test that means the pytest process itself is overwritten —
    no traceback, no failure summary, the suite just stops mid-run with the
    remaining tests never reported. That is precisely how the Ubuntu CI job
    went dark for days (a rescue-check test drove the real reopen path with
    the seam live). Defaulting the seam to a raise converts that whole failure
    class into an ordinary, named test failure.

    Tests that genuinely exercise exec override this with their own
    ``monkeypatch.setattr(cli, "_exec", ...)``; that runs after this fixture
    and wins for the duration of the test.
    """
    from crr import cli

    def _forbidden(*args, **kwargs):
        raise RuntimeError(
            "cli._exec (os.execvp) reached without being stubbed: this test "
            "drove a real exec path and would have replaced the pytest process. "
            "Stub cli._exec in the test (see the rescue-check tests for the "
            "pattern)."
        )

    monkeypatch.setattr(cli, "_exec", _forbidden)


@pytest.fixture(autouse=True)
def _forbid_unstubbed_tab_spawn(monkeypatch):
    """Default the tab-spawn adapters' subprocess seam to a loud raise.

    A test that reaches a REAL tab spawn opens an actual Windows Terminal /
    desktop terminal tab on the developer's machine — one leaked tab per
    suite run (the tab outlives its dead `tmux attach` because WT's default
    closeOnExit=graceful keeps nonzero-exit tabs open). That is exactly how
    `crr reopen`'s e2e test papered the user's terminal with dead tabs
    (bug 2026-09-03). Same failure class and same remedy as
    `_forbid_unstubbed_exec` above: convert the escape into a named failure.

    Each adapter module's ``subprocess`` NAME is rebound to a per-module
    shim — never ``subprocess.run`` on the global module object, which every
    test file shares (the tmux e2e tests shell out for real). Tab-spawn unit
    tests keep working unchanged: their ``monkeypatch.setattr(tsw.subprocess,
    "run", ...)`` now lands on the shim instance, replacing the raise for the
    duration of the test. The exception/type attributes the adapters name in
    ``except`` clauses are forwarded so those clauses still resolve.
    """
    import subprocess as _real_subprocess

    from crr.adapters import tab_spawn, tab_spawn_linux, tab_spawn_windows

    class _NoSpawnSubprocess:
        TimeoutExpired = _real_subprocess.TimeoutExpired
        CalledProcessError = _real_subprocess.CalledProcessError
        CompletedProcess = _real_subprocess.CompletedProcess

        def run(self, *args, **kwargs):
            raise RuntimeError(
                "a tab-spawn adapter reached subprocess.run without being "
                "stubbed: this test would open a real terminal tab. Stub the "
                "spawner (monkeypatch cli._tab_spawner, or the adapter "
                "module's subprocess.run — see tests/test_tab_spawn_windows.py)."
            )

    for module in (tab_spawn, tab_spawn_linux, tab_spawn_windows):
        monkeypatch.setattr(module, "subprocess", _NoSpawnSubprocess())


@pytest.fixture(autouse=True)
def _forbid_unstubbed_claude_auth_probe(monkeypatch):
    """Default the `claude auth status --json` probe to a loud raise.

    Same failure class and same remedy as ``_forbid_unstubbed_tab_spawn``
    above. Two reasons this seam needs the guard:

    1. It reads the DEVELOPER's real login. A test that writes an expired
       fixture credentials file and then silently consults the live CLI
       asserts on whatever the machine happens to be logged into — green
       on a signed-in laptop, red in CI, for reasons nothing in the test
       names. That is exactly how the three revive/reauth tests behaved
       when the second auth source first landed (spec 2026-09-17).
    2. It spawns node, per call, on the poll path. Left live it turned a
       23-second suite into a 43-second one.

    Tests that exercise the probe stub it themselves — either
    ``monkeypatch.setattr(claude_auth.subprocess, "run", ...)``, which
    lands on this shim instance and wins for the test's duration, or by
    injecting their own ``status_source`` and never reaching the adapter
    at all (the pattern the ``_resolve_auth`` tests use).
    """
    import subprocess as _real_subprocess

    from crr.adapters import claude_auth

    class _NoProbeSubprocess:
        TimeoutExpired = _real_subprocess.TimeoutExpired
        CalledProcessError = _real_subprocess.CalledProcessError
        CompletedProcess = _real_subprocess.CompletedProcess

        def run(self, *args, **kwargs):
            raise RuntimeError(
                "the claude-auth adapter reached subprocess.run without "
                "being stubbed: this test would read the developer's real "
                "Claude Code login and spawn node. Inject a status_source "
                "(see tests/test_cli.py::TestResolveAuth) or stub "
                "claude_auth.subprocess.run (see tests/test_claude_auth.py)."
            )

    monkeypatch.setattr(claude_auth, "subprocess", _NoProbeSubprocess())


@pytest.fixture(autouse=True)
def _no_real_service_probes(request, monkeypatch):
    """Answer the host probes of crr's own install with "nothing known".

    ``crr service``, ``crr qr`` and ``crr config set`` ask the live user
    manager about crr-web (its loaded KillMode and MainPID, then the running
    process's ``--port`` from ``/proc``). Left live, those tests would read
    whatever crr-web happens to run on the developer's machine: a port test
    green on a host whose dashboard is on 8377 and red on one where it is
    not, and a ``service stop`` test whose outcome depends on the host's
    unit file. ``None`` is exactly what a CI runner without a user manager
    answers, so this makes every host behave like CI.

    The same goes for the Scheduled Task probe (``schtasks.exe /Query``),
    which on a WSL developer machine would ask the real Windows host; "not
    found" is what every non-WSL runner gets.

    The installed watchdog's PATH (#189) is stubbed the same way, to "no
    unit installed". crr.cli gives every tmux session it starts that PATH,
    so a test driving a revival would otherwise run under the developer's
    real unit's PATH, and a stand-in ``claude`` the test put on PATH would
    lose to the real one.

    The crr-wsl-repair timer's state (#196) answers "unknown" the same way:
    the WSL tab-refusal path asks the system manager about it.

    The Scheduled Task install's PATH record (#191) lives in the state dir,
    and not every ``crr schtasks`` test redirects that: reads answer
    "nothing recorded", and the install and uninstall write and remove
    nothing, so the suite cannot touch the developer's own record.

    Tests that need an answer stub ``systemd.web_unit_props``,
    ``scheduled_task.crr_tasks_installed``, ``scheduled_task.task_stamps``,
    ``*.installed_revive_path`` or
    ``systemd.wsl_repair_state`` themselves; the adapter tests of the probes
    opt out with ``real_service_probes``.
    """
    if "real_service_probes" in request.keywords:
        return
    from crr.adapters import launchd, scheduled_task, systemd

    monkeypatch.setattr(systemd, "web_unit_props", lambda timeout: None)
    monkeypatch.setattr(scheduled_task, "crr_tasks_installed", lambda timeout: False)
    monkeypatch.setattr(systemd, "installed_revive_path", lambda home: None)
    monkeypatch.setattr(launchd, "installed_revive_path", lambda home: None)
    monkeypatch.setattr(scheduled_task, "installed_revive_path", lambda sd: None)
    monkeypatch.setattr(scheduled_task, "record_revive_path", lambda sd, path_env, now: True)
    monkeypatch.setattr(scheduled_task, "forget_revive_path", lambda sd: None)
    # The tasks' version stamps (#46), asked of schtasks.exe by `crr doctor`
    # on WSL: "no tasks", as on every non-WSL runner.
    monkeypatch.setattr(scheduled_task, "task_stamps", lambda timeout: [])
    # The crr-wsl-repair timer's install state (#196), asked of the SYSTEM
    # manager whenever a WSL tab refusal is about a dead C:.
    monkeypatch.setattr(systemd, "wsl_repair_state", lambda timeout: "unknown")


@pytest.fixture(autouse=True)
def _no_real_tray_app(request, monkeypatch):
    """Keep the Windows tray app's tab-spawn tier (#161) out of the suite.

    On WSL, ``cli._tab_spawner`` puts the ``tray`` tier first while the tray
    app's heartbeat in the state dir is fresh. A test that selects a spawner
    without isolating the state dir would read the DEVELOPER's heartbeat: on
    a machine with the app running, selection tests would get a different
    spawner than in CI, and a test that then opened a tab would have the
    real app open a real Windows Terminal tab. Same failure class and same
    remedy as ``_forbid_unstubbed_tab_spawn`` above: the tier answers "no
    tray app" unless a test asks for it.

    The tests of the tier's selection opt in with ``real_tray_tier`` and
    point the state dir at a tmp path themselves.
    """
    if "real_tray_tier" in request.keywords:
        return
    from crr import cli

    monkeypatch.setattr(cli, "_tray_tier", lambda *args, **kwargs: None)

