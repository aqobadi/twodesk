"""Settings on disk: which Mac and which folder pairs. Never any secret."""

from __future__ import annotations

import json
import os
import secrets
import tempfile
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from .models import Host, InvalidError, Share

FORMAT = 1


@dataclass(frozen=True, slots=True)
class Config:
    host: Host | None = None
    shares: tuple[Share, ...] = ()

    def __post_init__(self) -> None:
        if len({s.id for s in self.shares}) != len(self.shares):
            raise InvalidError("Two mappings have the same id")
        for i, a in enumerate(self.shares):
            for b in self.shares[i + 1 :]:
                if overlaps(a.local, b.local):
                    raise InvalidError(f"{a.local} and {b.local} overlap")

    def share(self, share_id: str) -> Share:
        for s in self.shares:
            if s.id == share_id:
                return s
        raise InvalidError("This mapping no longer exists")

    def with_share(self, share: Share) -> Config:
        return replace(self, shares=(*self.shares, share))

    def without_share(self, share_id: str) -> Config:
        return replace(self, shares=tuple(s for s in self.shares if s.id != share_id))


def overlaps(a: str, b: str) -> bool:
    """True when one folder is the other, or contains it."""
    pa, pb = Path(a), Path(b)
    return pa == pb or pa in pb.parents or pb in pa.parents


def new_id() -> str:
    return secrets.token_hex(6)


def config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "twodesk" / "config.json"


def load(path: Path | None = None) -> Config:
    """Read the settings. A missing file is a first run; a damaged one is an error, never a silent reset."""
    path = path or config_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return Config()
    except (OSError, ValueError) as e:
        raise InvalidError(f"The settings file cannot be read: {path}") from e
    try:
        if raw["format"] != FORMAT:
            raise InvalidError(f"The settings file is from another version: {path}")
        host = Host(**raw["host"]) if raw["host"] else None
        return Config(host, tuple(Share(**s) for s in raw["shares"]))
    except (KeyError, TypeError, AttributeError) as e:
        raise InvalidError(f"The settings file is damaged: {path}") from e


def save(config: Config, path: Path | None = None) -> None:
    write_private(
        path or config_path(),
        {
            "format": FORMAT,
            "host": asdict(config.host) if config.host else None,
            "shares": [asdict(s) for s in config.shares],
        },
    )


def write_private(path: Path, data: object) -> None:
    """Write JSON atomically with user-only permissions."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".new-")  # created with mode 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        Path(tmp).replace(path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
