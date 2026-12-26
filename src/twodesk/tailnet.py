"""What Tailscale knows: is it running, and which computers are ours."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from . import proc
from .models import Problem


@dataclass(frozen=True, slots=True)
class Device:
    name: str
    address: str
    os: str
    online: bool


@dataclass(frozen=True, slots=True)
class Tailnet:
    problem: Problem | None
    devices: tuple[Device, ...] = ()

    def find(self, address: str) -> Device | None:
        return next((d for d in self.devices if d.address == address), None)


def status() -> Tailnet:
    try:
        r = proc.run(["tailscale", "status", "--json"], timeout=5)
    except FileNotFoundError:
        return Tailnet(Problem.TAILSCALE_MISSING)
    except proc.TimedOutError:
        return Tailnet(Problem.TAILSCALE_OFF)
    return parse(r.out)


def parse(raw: bytes) -> Tailnet:
    """Only devices owned by the same Tailscale user are listed; shared-in machines are left out."""
    try:
        data: dict[str, Any] = json.loads(raw)
    except ValueError:
        return Tailnet(Problem.TAILSCALE_OFF)
    if data.get("BackendState") != "Running":
        return Tailnet(Problem.TAILSCALE_OFF)
    me = (data.get("Self") or {}).get("UserID")
    devices = []
    for p in (data.get("Peer") or {}).values():
        ips = p.get("TailscaleIPs") or []
        if ips and p.get("UserID") == me:
            name = (p.get("DNSName") or p.get("HostName") or ips[0]).split(".")[0]
            devices.append(Device(name, ips[0], p.get("OS") or "", bool(p.get("Online"))))
    return Tailnet(None, tuple(sorted(devices, key=lambda d: (d.os != "macOS", d.name))))
