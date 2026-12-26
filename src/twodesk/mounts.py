"""Folder mappings: each one is an sshfs process supervised by the user's own systemd."""

from __future__ import annotations

import enum
import os
import re
import secrets
import stat
import time
from dataclasses import dataclass
from pathlib import Path

from . import config as cfg
from . import proc, ssh
from .models import Host, InvalidError, Share, ShareState, TwodeskError, check_path

UNIT = os.environ.get("TWODESK_UNIT", "twodesk")  # tests use their own unit name
EXIT_CONFIG = 78  # a retry cannot help; systemd stops trying
PROBE_TIMEOUT = 4.0

_TEMPLATE = """\
# Written by Twodesk. Changes are overwritten.
[Unit]
Description=Twodesk folder %i
PartOf=graphical-session.target
After=graphical-session.target
StartLimitIntervalSec=0

[Service]
Type=exec
Environment={pythonpath}
Environment={confighome}
ExecStart=/usr/bin/python3 -P -m twodesk.mount_helper start %i
ExecStopPost=/usr/bin/python3 -P -m twodesk.mount_helper cleanup %i
KillMode=mixed
TimeoutStopSec=25
Restart=on-failure
RestartSec=2
RestartSteps=4
RestartMaxDelaySec=30
RestartPreventExitStatus={exit_config}

[Install]
WantedBy=graphical-session.target
"""


class BusyError(TwodeskError):
    def __init__(self) -> None:
        super().__init__("A program is still using this folder")


# --- the mount table (reading it never touches a mount, so it cannot hang) ----------------------


@dataclass(frozen=True, slots=True)
class Mount:
    path: str
    kind: str
    source: str


def _unescape(field: str) -> str:
    return os.fsdecode(re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m[1], 8)]), os.fsencode(field)))


def parse_mounts(text: str) -> list[Mount]:
    mounts = []
    for line in text.splitlines():
        left, _, right = line.partition(" - ")
        kind, source = right.split(" ")[:2]
        mounts.append(Mount(_unescape(left.split(" ")[4]), kind, _unescape(source)))
    return mounts


def mount_table() -> list[Mount]:
    return parse_mounts(Path("/proc/self/mountinfo").read_text(encoding="utf-8", errors="surrogateescape"))


def mounted_at(path: str, table: list[Mount] | None = None) -> Mount | None:
    """The topmost mount exactly at `path`."""
    return next((m for m in reversed(mount_table() if table is None else table) if m.path == path), None)


def source_name(share: Share) -> str:
    """Marks a mount as ours, so mounts made by hand are never touched."""
    return f"twodesk:{share.id}"


# --- rules for the local folder -----------------------------------------------------------------


def check_local(path: str, config: cfg.Config, *, home: Path | None = None, table: list[Mount] | None = None) -> str:
    """Return the real path if a Mac folder may be mapped there, or raise with the reason."""
    home = home or Path.home()
    table = mount_table() if table is None else table
    if mounted_at(check_path(path, "The local folder"), table):
        raise InvalidError("Something else is already mounted on this folder")
    real = Path(path).resolve()
    if real == home or real in home.parents:
        raise InvalidError("Choose a folder inside your home folder, not the home folder itself")
    for s in config.shares:
        if cfg.overlaps(str(real), s.local):
            raise InvalidError(f"This folder overlaps with the one used for “{s.name}”")
    holder = max((m for m in table if real.is_relative_to(m.path)), key=lambda m: len(m.path), default=None)
    if holder and holder.path == str(real):
        raise InvalidError("Something else is already mounted on this folder")
    if holder and holder.kind.startswith(("fuse", "nfs", "cifs")):
        raise InvalidError("Choose a folder on this laptop, not inside a network folder")
    check_empty(real)
    return str(real)


def check_empty(folder: Path) -> None:
    """The folder must be missing (and creatable) or an empty folder of ours: mounting hides what is inside."""
    try:
        info = folder.stat()
        if not stat.S_ISDIR(info.st_mode):
            raise InvalidError("There is a file with this name")
        if info.st_uid != os.getuid():
            raise InvalidError("This folder belongs to another user")
        with os.scandir(folder) as it:
            if next(it, None):
                raise InvalidError("This folder is not empty. Choose an empty or new one")
    except FileNotFoundError:
        parent = next(p for p in folder.parents if p.exists())
        if not os.access(parent, os.W_OK):
            raise InvalidError("You cannot create a folder here") from None
    except OSError as e:
        raise InvalidError("This folder cannot be read") from e


# --- systemd ------------------------------------------------------------------------------------


def _quote(assignment: str) -> str:
    return '"' + assignment.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'


def unit_text() -> str:
    return _TEMPLATE.format(
        pythonpath=_quote(f"PYTHONPATH={Path(__file__).parents[1]}"),
        confighome=_quote(f"XDG_CONFIG_HOME={cfg.config_path().parents[1]}"),
        exit_config=EXIT_CONFIG,
    )


def unit_file() -> Path:
    # systemd reads the real ~/.config even when a test redirects our own settings
    return Path.home() / ".config/systemd/user" / f"{UNIT}@.service"


def _systemctl(*args: str, timeout: float = 25) -> str:
    try:
        r = proc.run(["systemctl", "--user", "--no-ask-password", *args], timeout=timeout)
    except proc.TimedOutError as e:
        raise TwodeskError("The system service manager is not answering") from e
    if r.code:
        raise TwodeskError(r.err.splitlines()[-1] if r.err else "The folder service could not be changed")
    return r.out.decode()


def unit(share: Share) -> str:
    return f"{UNIT}@{share.id}.service"


def install_unit() -> None:
    path, text = unit_file(), unit_text()
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    _systemctl("daemon-reload")


def connect(share: Share) -> None:
    """Start now and at every login."""
    install_unit()
    _systemctl("enable", unit(share))
    _systemctl("restart", unit(share))


def retry_now(share: Share) -> None:
    """Skip the remaining back-off when the network has just returned. Does nothing if it was turned off meanwhile."""
    _systemctl("try-restart", unit(share))


def disconnect(share: Share, *, force: bool = False) -> None:
    """Unmount cleanly. Refuses while a program has files open, unless forced."""
    m = mounted_at(share.local)
    if m and m.source == source_name(share):
        if force:
            proc.run(["fusermount3", "-uz", "--", share.local], timeout=10)
        else:
            _unmount(share)
    _systemctl("disable", unit(share))
    _systemctl("stop", unit(share), timeout=40)
    # a failed unit keeps its failure after a stop; the next look must say Off
    proc.run(["systemctl", "--user", "reset-failed", unit(share)], timeout=10)


def _unmount(share: Share) -> None:
    """On a dead link the mount looks busy only because requests are stuck in it, our own checks included.

    That clears by itself once the keepalive gives up, so wait for it instead of blaming a program.
    """
    deadline, busy = time.monotonic() + 25, 0
    while time.monotonic() < deadline:
        r = proc.run(["fusermount3", "-u", "--", share.local], timeout=10)
        if r.code == 0 or not mounted_at(share.local):
            return
        busy = busy + 1 if answers(share) else 0
        if busy == 2:
            break
        time.sleep(0.4)
    raise BusyError


class UnitState(enum.Enum):
    STOPPED = enum.auto()
    RUNNING = enum.auto()
    RETRYING = enum.auto()
    REFUSED = enum.auto()


def unit_states(shares: tuple[Share, ...]) -> dict[str, UnitState]:
    if not shares:
        return {}
    out = _systemctl("show", "--property=ActiveState,ExecMainStatus", *(unit(s) for s in shares), timeout=8)
    blocks = [dict(x.split("=", 1) for x in b.splitlines()) for b in out.strip().split("\n\n")]
    return {s.id: _unit_state(b) for s, b in zip(shares, blocks, strict=True)}


def _unit_state(block: dict[str, str]) -> UnitState:
    match block["ActiveState"]:
        case "active":
            return UnitState.RUNNING
        case "failed":
            return UnitState.REFUSED
        case "inactive":
            return UnitState.STOPPED
        case _:
            return UnitState.RETRYING


# --- state of one mapping -----------------------------------------------------------------------


def answers(share: Share) -> bool:
    """Ask the Mac through the mount, with a deadline.

    A name that was never asked for cannot come from any cache, and sshfs invents file system figures while it
    is not connected, so only "no such file" about a fresh name proves that the Mac itself replied.
    """
    name = f"{share.local}/.twodesk-{secrets.token_hex(8)}"
    try:
        r = proc.run(["stat", "--", name], timeout=PROBE_TIMEOUT)
    except proc.TimedOutError:
        return False
    return "No such file or directory" in r.err


def state_of(share: Share, unit_state: UnitState, before: ShareState, table: list[Mount]) -> ShareState:
    match unit_state:
        case UnitState.STOPPED:
            return ShareState.OFF
        case UnitState.REFUSED:
            return ShareState.ATTENTION
        case UnitState.RUNNING:
            m = mounted_at(share.local, table)
            if m and m.source == source_name(share) and answers(share):
                return ShareState.CONNECTED
    lost = before in {ShareState.CONNECTED, ShareState.RECONNECTING}
    return ShareState.RECONNECTING if lost else ShareState.CONNECTING


# --- used by the service itself -----------------------------------------------------------------


def sshfs_argv(host: Host, share: Share) -> list[str]:
    opts = [
        "reconnect",
        "delay_connect",  # mount first, connect after: the unlocked local folder is covered at once
        "idmap=user",
        "nosuid",
        "nodev",
        f"fsname={source_name(share)}",
        "ssh_command=" + " ".join(["ssh", *ssh.options()]),
    ]
    if share.read_only:
        opts.append("ro")
    return ["sshfs", "-f", host.spec(share.remote), share.local, *(a for o in opts for a in ("-o", o))]


def prepare(share: Share) -> None:
    """Make the local folder ready, or raise InvalidError when it is not safe to mount there."""
    release(share)
    if mounted_at(share.local):
        raise InvalidError("Something else is already mounted on this folder")
    folder = Path(share.local)
    check_empty(folder)
    folder.mkdir(parents=True, exist_ok=True)
    set_locked(share, locked=False)  # fusermount3 needs write access


def release(share: Share) -> None:
    """Remove our own leftover mount, then lock the empty folder.

    While disconnected the folder is read-only, so nothing can be saved on the laptop by mistake
    in the belief that it went to the Mac.
    """
    m = mounted_at(share.local)
    if m and m.source == source_name(share):
        proc.run(["fusermount3", "-uz", "--", share.local], timeout=10)
    if not mounted_at(share.local):
        set_locked(share, locked=True)


def set_locked(share: Share, *, locked: bool) -> None:
    """Only an empty folder is locked: if files did end up in it, the user must be able to move them out."""
    folder = Path(share.local)
    if folder.is_dir() and not folder.is_symlink() and folder.stat().st_uid == os.getuid():
        folder.chmod(0o500 if locked and not any(folder.iterdir()) else 0o700)
