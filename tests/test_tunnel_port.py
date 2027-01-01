"""The tunnel follows the port the dashboard really answers on (#182).

``dashboard_port`` in settings only reaches the dashboard after
``crr systemd --install`` and a crr-web restart. Until then the running
dashboard is on its old port, and a tunnel pointed at the settings value
serves a port where nothing answers. ``crr service status`` and ``crr qr``
already resolve the real port (running process, then installed unit, then
settings); these tests pin that everything that starts, judges or advertises
the tunnel uses the same answer.
"""

from __future__ import annotations

from conftest import set_home  # tests/ is on sys.path (no __init__.py)
from crr import cli
from crr.adapters import state_dir, systemd
from crr.core import config as cfg
from crr.core.ports import TunnelHealth


class _Provider:
    """A tunnel provider that records what it was asked to start on."""

    def __init__(self, name="tailscale"):
        self._name = name
        self.started_with = None

    def name(self):
        return self._name

    def available(self):
        return True

    def start(self, port):
        self.started_with = port
        return True, "started"

    def stop(self):
        return True, "stopped"

    def health(self):
        return TunnelHealth("down", "fake down")

    def advertise_url(self):
        return "https://box.example.ts.net/"

    def setup_hint(self):
        return "run the setup"


def _providers(monkeypatch):
    """Fake ``cli._tunnel_provider``; returns (provider, the ports it was built with)."""
    fake, built = _Provider(), []

    def build(config, sel, dashboard_port=None):
        built.append(dashboard_port)
        return fake

    monkeypatch.setattr(cli, "_tunnel_provider", build)
    return fake, built


def _host(monkeypatch, tmp_path, *, settings_port=None, installed=None, running=None):
    """A host whose settings, installed crr-web unit and running crr-web may
    each name a different dashboard port (None: that source has no answer)."""
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    set_home(monkeypatch, tmp_path)
    if settings_port is not None:
        (tmp_path / "config.toml").write_text(
            f"dashboard_port = {settings_port}\n", encoding="utf-8")
    if installed is not None:
        systemd.write_units(systemd.unit_dir(tmp_path), {
            systemd.WEB_SERVICE_NAME:
                systemd.web_service_unit("/x/crr", "/bin", "/s", installed)})
    if running is not None:
        proc = tmp_path / "proc"
        (proc / "4242").mkdir(parents=True)
        (proc / "4242" / "cmdline").write_bytes(
            f"/app/bin/python3\0/app/bin/crr\0web\0--port\0{running}\0".encode())
        monkeypatch.setattr(systemd, "PROC_ROOT", proc)
        monkeypatch.setattr(systemd, "web_unit_props", lambda timeout: {
            "LoadState": "loaded", "ActiveState": "active",
            "KillMode": "process", "MainPID": "4242"})


# --- crr tunnel up ----------------------------------------------------------

def test_tunnel_up_points_at_the_running_dashboards_port(monkeypatch, tmp_path, capsys):
    # The window the issue describes: settings and the unit file already say
    # 9000, the crr-web that was never restarted still listens on 8377.
    _host(monkeypatch, tmp_path, settings_port=9000, installed=9000, running=8377)
    fake, built = _providers(monkeypatch)
    assert cli.main(["tunnel", "up"]) == 0
    cap = capsys.readouterr()
    assert fake.started_with == 8377
    assert built == [8377]                 # health and the URL judge the same port
    assert ("crr tunnel up: dashboard_port is 9000 in settings but the running "
            "dashboard uses 8377") in cap.err


def test_tunnel_up_points_at_the_installed_units_port_when_nothing_runs(
        monkeypatch, tmp_path, capsys):
    _host(monkeypatch, tmp_path, settings_port=9000, installed=8377)
    fake, built = _providers(monkeypatch)
    assert cli.main(["tunnel", "up"]) == 0
    cap = capsys.readouterr()
    assert fake.started_with == 8377
    assert built == [8377]
    assert "the installed dashboard uses 8377" in cap.err


def test_tunnel_up_is_quiet_when_settings_and_the_dashboard_agree(
        monkeypatch, tmp_path, capsys):
    _host(monkeypatch, tmp_path, settings_port=9000, installed=9000, running=9000)
    fake, _ = _providers(monkeypatch)
    assert cli.main(["tunnel", "up"]) == 0
    assert fake.started_with == 9000
    assert capsys.readouterr().err == ""


def test_tunnel_up_says_so_when_it_cannot_tell_where_the_dashboard_is(
        monkeypatch, tmp_path, capsys):
    # No running crr-web and no installed unit (macOS, or `crr web` by hand):
    # the settings value is all there is. It is used, and named as unconfirmed
    # rather than passed off as the dashboard's port.
    _host(monkeypatch, tmp_path, settings_port=9000)
    fake, built = _providers(monkeypatch)
    assert cli.main(["tunnel", "up"]) == 0
    cap = capsys.readouterr()
    assert fake.started_with == 9000
    assert built == [9000]
    assert ("crr tunnel up: could not tell which port the dashboard is running on "
            "(no running or installed crr-web unit to read it from); "
            "using dashboard_port 9000 from settings") in cap.err
    assert "https://box.example.ts.net/" in cap.out     # the tunnel still came up


def test_tunnel_up_with_no_provider_resolves_nothing(monkeypatch, tmp_path, capsys):
    _host(monkeypatch, tmp_path, settings_port=9000, installed=8377)
    (tmp_path / "config.toml").write_text(
        'dashboard_port = 9000\ntunnel_provider = "none"\n', encoding="utf-8")
    assert cli.main(["tunnel", "up"]) == 0
    cap = capsys.readouterr()
    assert "nothing to manage" in cap.out
    assert cap.err == ""


# --- crr tunnel status / down -----------------------------------------------

def test_tunnel_status_judges_health_against_the_running_port(
        monkeypatch, tmp_path, capsys):
    _host(monkeypatch, tmp_path, settings_port=9000, installed=9000, running=8377)
    _, built = _providers(monkeypatch)
    assert cli.main(["tunnel", "status"]) == 0
    # The active provider, and the "is another provider also up" check.
    assert built and set(built) == {8377}


def test_tunnel_status_does_not_call_an_unconfirmed_port_out(
        monkeypatch, tmp_path, capsys):
    # A report, not an action: the note belongs to `up`, which acts on the port.
    _host(monkeypatch, tmp_path, settings_port=9000)
    _, built = _providers(monkeypatch)
    assert cli.main(["tunnel", "status"]) == 0
    assert set(built) == {9000}
    assert capsys.readouterr().err == ""


def test_tunnel_down_needs_no_port(monkeypatch, tmp_path, capsys):
    _host(monkeypatch, tmp_path, settings_port=9000, installed=8377)
    monkeypatch.setattr(
        systemd, "installed_web_port",
        lambda home: (_ for _ in ()).throw(AssertionError("down resolved a port")))
    _, built = _providers(monkeypatch)
    assert cli.main(["tunnel", "down"]) == 0
    assert built == [None]
    assert capsys.readouterr().err == ""


# --- the dashboard's own tunnel controls ------------------------------------

def test_tunnel_action_starts_on_the_port_it_is_given(monkeypatch, tmp_path):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    fake, built = _providers(monkeypatch)
    result = cli._tunnel_action(cfg.Config(), tmp_path, "up", dashboard_port=8444)
    assert result["ok"] is True
    assert fake.started_with == 8444
    assert set(built) == {8444}            # the action and the payload it returns


def test_tunnel_payload_judges_health_against_the_port_it_is_given(monkeypatch, tmp_path):
    monkeypatch.setattr(state_dir, "state_dir", lambda: tmp_path)
    _, built = _providers(monkeypatch)
    cli._tunnel_payload(cfg.Config(), tmp_path, dashboard_port=8444)
    assert built == [8444]


def _web_closures(monkeypatch, tmp_path, argv):
    """Run ``crr web`` far enough to capture the provider closures it builds."""
    from crr.adapters import tmux

    class _Tmux:
        def available(self):
            return True

        def list_sessions(self):
            return set()

        def attached_sessions(self):
            return set()

    monkeypatch.setattr(tmux, "RealTmux", lambda *a, **k: _Tmux())
    captured = {}

    def fake_make_web_handler(sessions_provider, allowed, suffixes, **kw):
        captured.update(kw)
        return object()

    class _Server:
        def __init__(self, addr, handler):
            captured["bound"] = addr

        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            pass

    monkeypatch.setattr(cli, "make_web_handler", fake_make_web_handler)
    monkeypatch.setattr(cli, "ThreadingHTTPServer", _Server)
    assert cli.main(argv) == 0
    return captured


def test_the_dashboard_tunnels_the_port_it_is_itself_serving_on(monkeypatch, tmp_path):
    # crr-web started by a unit that still says `--port 8377` after settings
    # moved to 9000. The dashboard knows its own port for certain: it bound it.
    _host(monkeypatch, tmp_path, settings_port=9000)
    fake, built = _providers(monkeypatch)
    captured = _web_closures(monkeypatch, tmp_path, ["web", "--port", "8377"])
    assert captured["bound"] == ("127.0.0.1", 8377)

    result = captured["tunnel_action_provider"]("up")
    assert result["ok"] is True
    assert fake.started_with == 8377

    captured["tunnel_provider_fn"]()
    captured["qr_svg_provider"]()
    assert built and set(built) == {8377}


def test_the_dashboard_without_a_port_flag_tunnels_the_settings_port(monkeypatch, tmp_path):
    _host(monkeypatch, tmp_path, settings_port=9000)
    fake, built = _providers(monkeypatch)
    captured = _web_closures(monkeypatch, tmp_path, ["web"])
    assert captured["bound"] == ("127.0.0.1", 9000)
    assert captured["tunnel_action_provider"]("up")["ok"] is True
    assert fake.started_with == 9000
    assert set(built) == {9000}


# --- crr reachable-at-boot's tunnel line ------------------------------------

def test_reachable_at_boot_judges_the_tunnel_against_the_running_port(
        monkeypatch, tmp_path, capsys):
    import platform

    from crr.adapters import boot_linux

    _host(monkeypatch, tmp_path, settings_port=9000, installed=9000, running=8377)
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli.host, "is_wsl", lambda: False)
    monkeypatch.setattr(boot_linux, "read_facts",
                        lambda user: cli.boot_windows.BootFacts(None, None, None, None, None))
    _, built = _providers(monkeypatch)
    assert cli.main(["reachable-at-boot"]) == 0
    assert built == [8377]
    assert "tunnel: tailscale — down (fake down)" in capsys.readouterr().out
