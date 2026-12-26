"""List folders on either machine."""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path

from . import ssh
from .models import Host, TwodeskError, check_path

LIMIT = 10_000

# Exit codes shared by the scripts below.
_MISSING, _BLOCKED, _EXISTS = 3, 4, 5

# macOS privacy protection lets `cd` succeed and globs come back empty, so readability is tested with ls.
_LIST = f"""
zmodload -F zsh/stat b:zstat
IFS= read -r -d '' p
cd -- "${{p:-$HOME}}" 2>/dev/null || exit {_MISSING}
/bin/ls -f . >/dev/null 2>&1 || exit {_BLOCKED}
printf '%s\\0' "$PWD"
for f in *(DN[1,{LIMIT}]); do
  zstat -L -H s -- "$f" 2>/dev/null || continue
  d=0; [[ -d "$f" ]] && d=1; [[ -L "$f" ]] && d=$((d+2))
  printf '%s %s %s %s\\0' "$d" "$s[size]" "$s[mtime]" "$f"
done
"""

_MKDIR = f"""
IFS= read -r -d '' p; IFS= read -r -d '' n
cd -- "$p" 2>/dev/null || exit {_MISSING}
[[ -e "$n" || -L "$n" ]] && exit {_EXISTS}
/bin/mkdir -- "$n" 2>/dev/null || exit {_BLOCKED}
"""

# Readable or not, without listing anything.
_CHECK = f"""
IFS= read -r -d '' p
cd -- "$p" 2>/dev/null || exit {_MISSING}
/bin/ls -f . >/dev/null 2>&1 || exit {_BLOCKED}
"""

_EXISTING = f"""
IFS= read -r -d '' p
cd -- "$p" 2>/dev/null || exit {_MISSING}
while IFS= read -r -d '' n; do
  [[ -e "./$n" || -L "./$n" ]] && printf '%s\\0' "$n"
done
exit 0
"""


class BlockedError(TwodeskError):
    def __init__(self) -> None:
        super().__init__("macOS is blocking this folder")


@dataclass(frozen=True, slots=True)
class Entry:
    name: str
    is_dir: bool
    size: int
    modified: float
    is_link: bool = False


@dataclass(frozen=True, slots=True)
class Listing:
    path: str
    entries: tuple[Entry, ...]

    @property
    def truncated(self) -> bool:
        return len(self.entries) >= LIMIT


def _sorted(entries: list[Entry]) -> tuple[Entry, ...]:
    return tuple(sorted(entries, key=lambda e: (not e.is_dir, e.name.casefold(), e.name)))


def list_remote(host: Host, path: str | None) -> Listing:
    """List a Mac folder; None means the home folder."""
    try:
        out = ssh.command(host, _LIST, (path or "").encode())
    except ssh.RemoteError as e:
        raise _explain(e) from e
    return parse_listing(out)


def parse_listing(out: bytes) -> Listing:
    head, *rows = out.split(b"\0")
    entries = []
    for row in rows:
        if row:
            kind, size, mtime, name = row.split(b" ", 3)
            flags = int(kind)
            entries.append(Entry(os.fsdecode(name), bool(flags & 1), int(size), float(mtime), bool(flags & 2)))
    return Listing(os.fsdecode(head), _sorted(entries))


def make_remote_dir(host: Host, parent: str, name: str) -> None:
    _check_name(name)
    try:
        ssh.command(host, _MKDIR, parent.encode(), name.encode())
    except ssh.RemoteError as e:
        raise _explain(e) from e


def check_remote(host: Host, path: str, *, shared: bool = True) -> None:
    """Raise when a Mac folder is missing, or blocked by macOS (which otherwise just looks empty)."""
    try:
        ssh.command(host, _CHECK, path.encode(), shared=shared)
    except ssh.RemoteError as e:
        raise _explain(e) from e


def existing_remote(host: Host, folder: str, names: list[str]) -> set[str]:
    """Which of `names` exist there. Asked of the disk itself, so its own idea of upper and lower case applies."""
    try:
        out = ssh.command(host, _EXISTING, folder.encode(), *(os.fsencode(n) for n in names))
    except ssh.RemoteError as e:
        raise _explain(e) from e
    return {os.fsdecode(n) for n in out.split(b"\0") if n}


def existing_local(folder: str, names: list[str]) -> set[str]:
    if not Path(folder).is_dir():
        raise TwodeskError("This folder does not exist")
    return {n for n in names if os.path.lexists(Path(folder) / n)}


def _explain(e: ssh.RemoteError) -> TwodeskError:
    if e.code == _MISSING:
        return TwodeskError("This folder does not exist")
    if e.code == _BLOCKED:
        return BlockedError()
    if e.code == _EXISTS:
        return TwodeskError("That name is already used")
    return e


def list_local(path: str | None) -> Listing:
    """List a folder here. May block on a dead mount, so call it from a worker."""
    folder = Path(check_path(path, "The folder")) if path else Path.home()
    entries = []
    try:
        with os.scandir(folder) as it:
            for d in it:
                try:
                    s = d.stat(follow_symlinks=False)
                    is_dir = stat.S_ISDIR(s.st_mode) or (d.is_symlink() and d.is_dir())
                except OSError:
                    continue  # vanished while listing
                entries.append(Entry(d.name, is_dir, s.st_size, s.st_mtime, d.is_symlink()))
                if len(entries) >= LIMIT:
                    break
    except FileNotFoundError as e:
        raise TwodeskError("This folder does not exist") from e
    except PermissionError as e:
        raise TwodeskError("You do not have access to this folder") from e
    except OSError as e:
        raise TwodeskError("This folder cannot be read right now") from e
    return Listing(str(folder), _sorted(entries))


def make_local_dir(parent: str, name: str) -> None:
    _check_name(name)
    try:
        (Path(parent) / name).mkdir()
    except FileExistsError as e:
        raise TwodeskError("That name is already used") from e
    except OSError as e:
        raise TwodeskError("The folder could not be created here") from e


def _check_name(name: str) -> None:
    if not name or name in {".", ".."} or "/" in name or any(ord(c) < 32 for c in name):
        raise TwodeskError("Use a name without slashes")
