"""Tailscale CLI adapter — reads `tailscale status`/`serve status` as JSON.

Mirrors crr/adapters/tmux.py: a class holding a timeout, pure command
builders, and tri-state wrappers that return None on missing binary /
timeout / OSError / nonzero exit / unparseable output (never raise). All
interpretation of the parsed JSON lives in pure core (crr.core.tailnet).

Note: `tailscale serve status --json` may exit nonzero or emit non-dict
output when serve is unconfigured — both collapse to None here, which the
core treats as "serve not live." That is the intended degrade.
"""

from __future__ import annotations

import json
import shutil
import subprocess

from crr.core import tailnet
from crr.core.ports import TunnelHealth


def _status_cmd() -> list[str]:
    return ["tailscale", "status", "--json"]


def _serve_status_cmd() -> list[str]:
    return ["tailscale", "serve", "status", "--json"]


class RealTailscale:
    def __init__(self, timeout: float, dashboard_port: int = 8377) -> None:
        self._timeout = timeout
        self._dashboard_port = dashboard_port

    def name(self) -> str:
        return "tailscale"

    def available(self) -> bool:
        return shutil.which("tailscale") is not None

    def _run_json(self, argv: list[str]) -> dict | None:
        if shutil.which("tailscale") is None:
            return None
        try:
            result = subprocess.run(
                argv, capture_output=True, text=True, timeout=self._timeout,
            )
        except (subprocess.TimeoutExpired, OSError):
            return None
        if result.returncode != 0:
            return None
        try:
            data = json.loads(result.stdout)
        except (ValueError, TypeError):
            return None
        return data if isinstance(data, dict) else None

    def status(self) -> dict | None:
        return self._run_json(_status_cmd())

    def serve_status(self) -> dict | None:
        return self._run_json(_serve_status_cmd())

    def _run_ok(self, argv: list[str]) -> tuple[bool, str]:
        """Tri-state command runner for the lifecycle verbs: (ok, message).
        Never raises — same degrade contract as _run_json."""
        if shutil.which("tailscale") is None:
            return False, "tailscale binary not found on PATH"
        try:
            result = subprocess.run(argv, capture_output=True, text=True,
                                    timeout=self._timeout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, f"{argv[0]} failed: {exc}"
        if result.returncode != 0:
            return False, (result.stderr or result.stdout or "").strip() or \
                f"{' '.join(argv)} exited {result.returncode}"
        return True, "ok"

    def start(self, port: int) -> tuple[bool, str]:
        return self._run_ok(["tailscale", "serve", "--bg", str(port)])

    def stop(self) -> tuple[bool, str]:
        # Only the 443 handler — `serve reset` would clobber unrelated
        # serve config on this node (spec 2026-09-02).
        return self._run_ok(["tailscale", "serve", "--https=443", "off"])

    def health(self) -> TunnelHealth:
        serve = self.serve_status()
        if serve is None:
            return TunnelHealth("unknown", "tailscale serve status unavailable")
        # "Up" means a :443 handler proxies to THIS dashboard, not merely that
        # serve holds something: another app's handler is not crr's tunnel (#199).
        verdict = tailnet.dashboard_serve(serve, self._dashboard_port)
        return TunnelHealth("up" if verdict.served else "down", verdict.detail)

    def advertise_url(self) -> str | None:
        return tailnet.self_dashboard_url(
            self.status(), self.serve_status(), self._dashboard_port)

    def setup_hint(self) -> str | None:
        return f"tailscale serve --bg {self._dashboard_port}"
