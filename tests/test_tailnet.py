import pytest

from crr.core import tailnet
from crr.core.tailnet import MachineRow, plan_launcher

# `tailscale serve status --json` as captured on the live host after
# `crr tunnel up` (2026-12-01): crr's 443 handler beside an unrelated :3080 one.
_HOST = "hedylamarr-1.tail3af2d9.ts.net"
_SERVE_LIVE = {
    "TCP": {"443": {"HTTPS": True}, "3080": {"HTTPS": True}},
    "Web": {
        f"{_HOST}:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8377"}}},
        f"{_HOST}:3080": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:3080"}}},
    },
}
# The same node when the 443 handler is gone (the 2026-12-01 incident).
_SERVE_ONLY_3080 = {
    "TCP": {"3080": {"HTTPS": True}},
    "Web": {f"{_HOST}:3080": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:3080"}}}},
}
_PORT = 8377


def test_url_from_self_dnsname_strips_trailing_dot():
    status = {"Self": {"DNSName": "lovelace.tail3af2d9.ts.net."}}
    assert tailnet.self_dashboard_url(status, _SERVE_LIVE, _PORT) == \
        "https://lovelace.tail3af2d9.ts.net/"


def test_none_status_is_none():
    assert tailnet.self_dashboard_url(None, _SERVE_LIVE, _PORT) is None


def test_missing_dnsname_is_none():
    assert tailnet.self_dashboard_url({"Self": {}}, _SERVE_LIVE, _PORT) is None
    assert tailnet.self_dashboard_url({"Self": {"DNSName": ""}}, _SERVE_LIVE, _PORT) is None


def test_serve_not_live_is_none():
    status = {"Self": {"DNSName": "lovelace.tail3af2d9.ts.net."}}
    assert tailnet.self_dashboard_url(status, None, _PORT) is None
    assert tailnet.self_dashboard_url(status, {}, _PORT) is None


def test_serve_holding_only_another_app_is_none():
    # #199: a non-empty serve config is not crr's handler. The URL would
    # dead-end, so there is none (and `crr qr` falls back to the hint).
    status = {"Self": {"DNSName": f"{_HOST}."}}
    assert tailnet.self_dashboard_url(status, _SERVE_ONLY_3080, _PORT) is None


def test_serve_proxying_443_to_another_port_is_none():
    status = {"Self": {"DNSName": f"{_HOST}."}}
    assert tailnet.self_dashboard_url(status, _SERVE_LIVE, 9000) is None


# -- dashboard_serve(): is crr's 443 handler really there? (#199) --

def _web(proxy, host=_HOST, port="443", path="/"):
    return {"Web": {f"{host}:{port}": {"Handlers": {path: {"Proxy": proxy}}}}}


def test_dashboard_serve_live_shape():
    verdict = tailnet.dashboard_serve(_SERVE_LIVE, _PORT)
    assert verdict.served is True
    assert verdict.detail == "tailscale serve proxies :443 to 127.0.0.1:8377"


@pytest.mark.parametrize("proxy", [
    "http://127.0.0.1:8377", "http://localhost:8377", "127.0.0.1:8377",
    "localhost:8377", "8377", "http://127.0.0.1:8377/", "https://127.0.0.1:8377",
    "https+insecure://127.0.0.1:8377", "http://[::1]:8377", "  http://127.0.0.1:8377 ",
])
def test_dashboard_serve_accepts_every_loopback_spelling(proxy):
    assert tailnet.dashboard_serve(_web(proxy), _PORT).served is True


@pytest.mark.parametrize("proxy", [
    "http://127.0.0.1:8378", "http://10.0.0.5:8377", "http://example.com:8377",
    "8378", "http://127.0.0.1", "", "not a url", 8377, None,
])
def test_dashboard_serve_rejects_other_targets(proxy):
    assert tailnet.dashboard_serve(_web(proxy), _PORT).served is False


def test_dashboard_serve_only_other_app_names_what_it_holds():
    verdict = tailnet.dashboard_serve(_SERVE_ONLY_3080, _PORT)
    assert verdict.served is False
    assert verdict.detail == (
        "tailscale serve holds :3080 only; nothing serves the dashboard on "
        ":443 — run crr tunnel up")


def test_dashboard_serve_lists_several_held_ports_in_order():
    serve = {"Web": {f"{_HOST}:8443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:1"}}},
                     f"{_HOST}:3080": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:2"}}}}}
    assert tailnet.dashboard_serve(serve, _PORT).detail == (
        "tailscale serve holds :3080, :8443 only; nothing serves the dashboard "
        "on :443 — run crr tunnel up")


def test_dashboard_serve_443_proxying_elsewhere_says_where():
    verdict = tailnet.dashboard_serve(_web("http://127.0.0.1:3080"), _PORT)
    assert verdict.served is False
    assert verdict.detail == (
        "tailscale serve :443 proxies to http://127.0.0.1:3080, not the "
        "dashboard on 127.0.0.1:8377 — run crr tunnel up")


def test_dashboard_serve_443_without_a_root_proxy_says_so():
    verdict = tailnet.dashboard_serve(
        _web("http://127.0.0.1:8377", path="/api"), _PORT)
    assert verdict.served is False
    assert verdict.detail == (
        "tailscale serve :443 has no proxy at /, so nothing serves the "
        "dashboard on 127.0.0.1:8377 — run crr tunnel up")


def test_dashboard_serve_empty_and_webless_configs():
    assert tailnet.dashboard_serve({}, _PORT) == tailnet.DashboardServe(
        False, "tailscale serve not configured")
    # Only raw TCP forwarding: still no web handler for the dashboard.
    verdict = tailnet.dashboard_serve({"TCP": {"22": {"TCPForward": "127.0.0.1:22"}}}, _PORT)
    assert verdict.served is False
    assert verdict.detail == (
        "tailscale serve holds :22 only; nothing serves the dashboard on "
        ":443 — run crr tunnel up")


def test_dashboard_serve_tolerates_malformed_shapes():
    for serve in ({"Web": None}, {"Web": []}, {"Web": {"x": 1}},
                  {"Web": {"x:443": {"Handlers": None}}},
                  {"Web": {"x:443": {"Handlers": {"/": "nope"}}}},
                  {"TCP": 5}):
        assert tailnet.dashboard_serve(serve, _PORT).served is False


def test_dashboard_serve_on_a_non_443_port_is_not_the_dashboard():
    assert tailnet.dashboard_serve(
        _web("http://127.0.0.1:8377", port="8443"), _PORT).served is False


# -- plan_launcher() --

_SELF_DNS = "hedylamarr-1.tail3af2d9.ts.net."

_STATUS_WITH_TAGGED_SELF = {
    "Self": {
        "HostName": "HedyLamarr",
        "DNSName": _SELF_DNS,
        "Online": True,
        "OS": "linux",
        "Tags": ["tag:crr"],
    },
    "Peer": {
        "nodekey:abc123": {
            "HostName": "Lovelace",
            "DNSName": "lovelace.tail3af2d9.ts.net.",
            "Online": True,
            "OS": "linux",
            "Tags": ["tag:crr"],
        },
        "nodekey:def456": {
            "HostName": "Turing",
            "DNSName": "turing.tail3af2d9.ts.net.",
            "Online": False,
            "OS": "macOS",
            "Tags": ["tag:crr", "tag:server"],
        },
        "nodekey:ghi789": {
            "HostName": "Babbage",
            "DNSName": "babbage.tail3af2d9.ts.net.",
            "Online": True,
            "OS": "windows",
            # No Tags key — untagged node
        },
    },
}

_STATUS_UNTAGGED_SELF = {
    "Self": {
        "HostName": "HedyLamarr",
        "DNSName": _SELF_DNS,
        "Online": True,
        "OS": "linux",
        # No Tags — Self is not tagged
    },
    "Peer": {
        "nodekey:abc123": {
            "HostName": "Lovelace",
            "DNSName": "lovelace.tail3af2d9.ts.net.",
            "Online": True,
            "OS": "linux",
            "Tags": ["tag:crr"],
        },
    },
}

_STATUS_SELF_ONLY = {
    "Self": {
        "HostName": "HedyLamarr",
        "DNSName": _SELF_DNS,
        "Online": True,
        "OS": "linux",
    },
    "Peer": {},
}


def test_plan_launcher_none_status_returns_empty():
    assert plan_launcher(None, tag="tag:crr", self_dnsname=_SELF_DNS) == []


def test_plan_launcher_untagged_self_excluded():
    """Self is only included when it carries the tag."""
    rows = plan_launcher(_STATUS_SELF_ONLY, tag="tag:crr", self_dnsname=_SELF_DNS)
    assert len(rows) == 0


def test_plan_launcher_tagged_self_included():
    rows = plan_launcher(_STATUS_WITH_TAGGED_SELF, tag="tag:crr", self_dnsname=_SELF_DNS)
    self_rows = [r for r in rows if r.is_self]
    assert len(self_rows) == 1
    assert self_rows[0].name == "HedyLamarr"
    assert self_rows[0].url == "https://hedylamarr-1.tail3af2d9.ts.net/"
    assert self_rows[0].online is True
    assert self_rows[0].os == "linux"


def test_plan_launcher_untagged_self_peers_still_shown():
    """When Self is untagged, tagged peers are still returned."""
    rows = plan_launcher(_STATUS_UNTAGGED_SELF, tag="tag:crr", self_dnsname=_SELF_DNS)
    assert len(rows) == 1
    assert rows[0].name == "Lovelace"
    assert rows[0].is_self is False


def test_plan_launcher_filters_tagged_peers():
    rows = plan_launcher(_STATUS_WITH_TAGGED_SELF, tag="tag:crr", self_dnsname=_SELF_DNS)
    names = [r.name for r in rows]
    assert "Lovelace" in names
    assert "Turing" in names
    assert "Babbage" not in names  # untagged


def test_plan_launcher_url_from_dnsname_not_hostname():
    """DNSName (hedylamarr-1) differs from HostName (HedyLamarr) — URL must use DNSName."""
    rows = plan_launcher(_STATUS_WITH_TAGGED_SELF, tag="tag:crr", self_dnsname=_SELF_DNS)
    self_row = [r for r in rows if r.is_self][0]
    assert self_row.url == "https://hedylamarr-1.tail3af2d9.ts.net/"
    assert self_row.name == "HedyLamarr"  # display from HostName


def test_plan_launcher_sort_self_first_online_first_then_name():
    rows = plan_launcher(_STATUS_WITH_TAGGED_SELF, tag="tag:crr", self_dnsname=_SELF_DNS)
    assert rows[0].is_self is True
    non_self = rows[1:]
    assert non_self[0].name == "Lovelace"   # online
    assert non_self[1].name == "Turing"     # offline


def test_plan_launcher_online_offline_from_node():
    rows = plan_launcher(_STATUS_WITH_TAGGED_SELF, tag="tag:crr", self_dnsname=_SELF_DNS)
    by_name = {r.name: r for r in rows}
    assert by_name["Lovelace"].online is True
    assert by_name["Turing"].online is False


def test_plan_launcher_no_self_dnsname_no_is_self():
    """If self_dnsname is None, no row gets is_self=True."""
    rows = plan_launcher(_STATUS_WITH_TAGGED_SELF, tag="tag:crr", self_dnsname=None)
    assert all(not r.is_self for r in rows)


def test_plan_launcher_self_dnsname_not_in_status():
    """self_dnsname doesn't match any node's DNSName — no is_self row."""
    rows = plan_launcher(_STATUS_WITH_TAGGED_SELF, tag="tag:crr", self_dnsname="other.ts.net.")
    assert all(not r.is_self for r in rows)


def test_plan_launcher_os_field():
    rows = plan_launcher(_STATUS_WITH_TAGGED_SELF, tag="tag:crr", self_dnsname=_SELF_DNS)
    by_name = {r.name: r for r in rows}
    assert by_name["HedyLamarr"].os == "linux"
    assert by_name["Turing"].os == "macOS"


def test_plan_launcher_returns_namedtuple():
    rows = plan_launcher(_STATUS_WITH_TAGGED_SELF, tag="tag:crr", self_dnsname=_SELF_DNS)
    row = rows[0]
    assert isinstance(row, MachineRow)
    assert hasattr(row, "name")
    assert hasattr(row, "url")
    assert hasattr(row, "online")
    assert hasattr(row, "is_self")
    assert hasattr(row, "os")
