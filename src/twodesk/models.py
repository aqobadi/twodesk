"""Domain values. Construction validates, so an invalid host or folder pair cannot exist."""

from __future__ import annotations

import enum
import ipaddress
import re
from dataclasses import dataclass
from pathlib import Path

_TAILNET = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))
_USER = re.compile(r"[A-Za-z_][A-Za-z0-9._-]{0,63}")
_ID = re.compile(r"[0-9a-f]{12}")


class TwodeskError(Exception):
    """An expected problem. The message is written for the person using the app."""


class InvalidError(TwodeskError):
    """A value or a combination of values that is not allowed."""


def check_path(path: str, what: str) -> str:
    """Return an absolute, printable path or raise."""
    if not path.startswith("/"):
        raise InvalidError(f"{what} must be a full path")
    if any(ord(c) < 32 or ord(c) == 127 for c in path):
        raise InvalidError(f"{what} contains a control character")
    if ".." in path.split("/"):
        raise InvalidError(f"{what} must not contain “..”")
    return path.rstrip("/") or "/"


@dataclass(frozen=True, slots=True)
class Host:
    """A computer on the user's own tailnet, and the account to use there."""

    name: str
    address: str
    user: str

    def __post_init__(self) -> None:
        try:
            ip = ipaddress.ip_address(self.address)
        except ValueError as e:
            raise InvalidError(f"“{self.address}” is not an IP address") from e
        if not any(ip in net for net in _TAILNET):
            raise InvalidError(f"{self.address} is not a Tailscale address")
        if not _USER.fullmatch(self.user):
            raise InvalidError("Enter the account name used on the Mac")
        if not self.name or not self.name.isprintable():
            raise InvalidError("The computer has no usable name")

    @property
    def target(self) -> str:
        return f"{self.user}@{self.address}"

    def spec(self, path: str) -> str:
        """`user@host:path`, with the brackets that sshfs and rsync need around IPv6."""
        host = f"[{self.address}]" if ":" in self.address else self.address
        return f"{self.user}@{host}:{path}"


@dataclass(frozen=True, slots=True)
class Share:
    """One Mac folder mapped to one local folder."""

    id: str
    remote: str
    local: str
    read_only: bool = False

    def __post_init__(self) -> None:
        if not _ID.fullmatch(self.id):
            raise InvalidError("The mapping has an invalid id")
        object.__setattr__(self, "remote", check_path(self.remote, "The Mac folder"))
        object.__setattr__(self, "local", check_path(self.local, "The local folder"))

    @property
    def name(self) -> str:
        return Path(self.remote).name or "Mac disk"


class ShareState(enum.Enum):
    OFF = "Off"
    CONNECTING = "Connecting"
    CONNECTED = "Connected"
    RECONNECTING = "Reconnecting"
    ATTENTION = "Needs attention"


class LinkState(enum.Enum):
    CHECKING = "Checking"
    LINKED = "Linked"
    BROKEN = "Not connected"


class Problem(enum.Enum):
    """Why the Mac cannot be used right now. The value is what the user reads."""

    TAILSCALE_MISSING = "Tailscale is not installed"
    TAILSCALE_OFF = "Tailscale is off on this laptop"
    MAC_UNKNOWN = "This Mac is no longer in your Tailscale network"
    MAC_OFFLINE = "The Mac is asleep or offline"
    SSH_REFUSED = "Remote Login is off on the Mac"
    HOST_UNKNOWN = "This Mac has not been trusted yet"
    HOST_CHANGED = "The Mac’s identity has changed. Connection stopped"
    KEY_REJECTED = "The Mac did not accept your SSH key"
    TIMEOUT = "The Mac is not answering"
    OTHER = "The connection failed"


def tilde(path: str, home: str) -> str:
    """Shorten a path under `home` for display."""
    if path == home:
        return "~"
    return "~" + path[len(home) :] if home != "/" and path.startswith(home + "/") else path
