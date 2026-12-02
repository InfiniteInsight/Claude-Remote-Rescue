"""Pure selection/URL logic over parsed `tailscale status` JSON.

No subprocess, no I/O — the crr.adapters.tailscale adapter supplies the
dicts. Provides self_dashboard_url() (this machine's dashboard URL) and
plan_launcher() (the tagged-peer machine list for the launcher panel).
"""

from __future__ import annotations

from typing import NamedTuple


def _dashboard_url(dnsname: str) -> str:
    return "https://" + dnsname.rstrip(".") + "/"


class DashboardServe(NamedTuple):
    """Whether `tailscale serve` really fronts this dashboard, and why not."""

    served: bool
    detail: str


_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "[::1]", "::1")


def _proxy_port_on_loopback(proxy: object) -> int | None:
    """The loopback port a serve ``Proxy`` value points at, else None.

    Tailscale versions spell it ``http://127.0.0.1:8377``, ``http://localhost:8377``,
    ``127.0.0.1:8377`` or a bare ``8377``; other schemes (``https+insecure://``)
    and a trailing path are tolerated. A remote host, or no port, is None.
    """
    if not isinstance(proxy, str):
        return None
    text = proxy.strip()
    if text.isdigit():
        return int(text)
    if "://" in text:
        text = text.split("://", 1)[1]
    text = text.split("/", 1)[0]
    host, sep, port = text.rpartition(":")
    if not sep or host not in _LOOPBACK_HOSTS or not port.isdigit():
        return None
    return int(port)


def _held_ports(serve: dict) -> list[int]:
    """Every port serve listens on: Web handler ports, else TCP ports."""
    ports: set[int] = set()
    for key in (serve.get("Web"), serve.get("TCP")):
        if not isinstance(key, dict):
            continue
        for name in key:
            tail = str(name).rpartition(":")[2]
            if tail.isdigit():
                ports.add(int(tail))
        if ports:
            break
    return sorted(ports)


def _root_proxy_on_443(serve: dict) -> tuple[bool, str | None]:
    """(a Web entry exists for :443, its proxy at ``/`` or None)."""
    web = serve.get("Web")
    if not isinstance(web, dict):
        return False, None
    found, proxy = False, None
    for name, entry in web.items():
        if not str(name).endswith(":443"):
            continue
        found = True
        handlers = entry.get("Handlers") if isinstance(entry, dict) else None
        root = handlers.get("/") if isinstance(handlers, dict) else None
        value = root.get("Proxy") if isinstance(root, dict) else None
        if isinstance(value, str) and proxy is None:
            proxy = value
        if _proxy_port_on_loopback(value) is not None:
            return True, value        # prefer the entry that is on loopback
    return found, proxy


def dashboard_serve(serve_status: dict, dashboard_port: int) -> DashboardServe:
    """Is a :443 web handler at ``/`` proxying to ``127.0.0.1:<dashboard_port>``?

    A non-empty serve config proves nothing: another app's handler (#199, the
    2026-12-01 live case, serve held only an unrelated :3080) is not crr's
    tunnel. ``serve_status`` is the parsed ``tailscale serve status --json``;
    an empty dict is "not configured".
    """
    if not serve_status:
        return DashboardServe(False, "tailscale serve not configured")
    fix = "run crr tunnel up"
    target = f"127.0.0.1:{dashboard_port}"
    has_443, proxy = _root_proxy_on_443(serve_status)
    if has_443 and _proxy_port_on_loopback(proxy) == dashboard_port:
        return DashboardServe(True, f"tailscale serve proxies :443 to {target}")
    if has_443 and proxy is not None:
        return DashboardServe(False, (
            f"tailscale serve :443 proxies to {proxy.strip()}, not the "
            f"dashboard on {target} — {fix}"))
    if has_443:
        return DashboardServe(False, (
            f"tailscale serve :443 has no proxy at /, so nothing serves the "
            f"dashboard on {target} — {fix}"))
    held = ", ".join(f":{p}" for p in _held_ports(serve_status)) or "nothing"
    return DashboardServe(False, (
        f"tailscale serve holds {held} only; nothing serves the dashboard on "
        f":443 — {fix}"))


def self_dashboard_url(status: dict | None, serve_status: dict | None,
                       dashboard_port: int) -> str | None:
    """This machine's dashboard URL, or None if it can't be served/resolved.

    None when: status unavailable; Self.DNSName missing/empty; or serve does
    not front this dashboard (serve_status None or empty, or no :443 handler
    proxying to ``dashboard_port`` — see ``dashboard_serve``). A node can be
    on the tailnet with nothing listening on 443, and a QR to a dead URL is
    worse than a hint.
    """
    if not status or not serve_status:
        return None
    if not dashboard_serve(serve_status, dashboard_port).served:
        return None
    dnsname = (status.get("Self") or {}).get("DNSName") or ""
    if not isinstance(dnsname, str) or not dnsname.strip():
        return None
    return _dashboard_url(dnsname.strip())


class MachineRow(NamedTuple):
    name: str
    url: str
    online: bool
    is_self: bool
    os: str


def plan_launcher(
    status: dict | None,
    *,
    tag: str,
    self_dnsname: str | None,
) -> list[MachineRow]:
    """Select tagged nodes from parsed tailscale status JSON.

    Returns [] when status is unavailable. Only nodes whose Tags list
    contains tag are included — Self and Peers alike.
    is_self is set when self_dnsname matches the node's DNSName.
    Sort: self-first, then online-first, then by name.
    """
    if status is None:
        return []

    rows: list[MachineRow] = []

    def _is_self(node: dict) -> bool:
        if not self_dnsname:
            return False
        dns = (node.get("DNSName") or "").rstrip(".")
        return dns == self_dnsname.rstrip(".")

    # Self — only if tagged
    self_node = status.get("Self") or {}
    if tag in self_node.get("Tags", []):
        rows.append(MachineRow(
            name=self_node.get("HostName", ""),
            url=_dashboard_url(self_node["DNSName"]),
            online=bool(self_node.get("Online")),
            is_self=_is_self(self_node),
            os=self_node.get("OS", ""),
        ))

    # Peers — only tagged ones
    for peer in (status.get("Peer") or {}).values():
        if tag not in peer.get("Tags", []):
            continue
        rows.append(MachineRow(
            name=peer.get("HostName", ""),
            url=_dashboard_url(peer["DNSName"]),
            online=bool(peer.get("Online")),
            is_self=_is_self(peer),
            os=peer.get("OS", ""),
        ))

    rows.sort(key=lambda r: (not r.is_self, not r.online, r.name))
    return rows
