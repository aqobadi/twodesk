"""Uploads and downloads: one at a time, resumable, never overwriting unless told to."""

from __future__ import annotations

import contextlib
import enum
import json
import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import ssh
from .config import write_private
from .models import Host, TwodeskError

log = logging.getLogger(__name__)

PARTIAL = ".twodesk-partial"
MAX_FAILURES = 8
# socket errors, protocol stream cut, timeouts, ssh itself: worth trying again
_TRANSIENT = {10, 12, 30, 35, 255}
_PROGRESS = re.compile(rb"(\d+)%\s+(\S+/s)\s+(\d+:\d\d:\d\d)")
_FILE_DONE = re.compile(rb"xfr#(\d+)")
_TOTAL = re.compile(rb"Number of files: .*?reg: ([\d,]+)")
_COPIED = re.compile(rb"Number of regular files transferred: ([\d,]+)")
_CLEAN_RETRY = 30.0


class Direction(enum.Enum):
    DOWNLOAD = "download"
    UPLOAD = "upload"


class State(enum.Enum):
    QUEUED = "Waiting"
    RUNNING = "Copying"
    RECONNECTING = "Waiting for the Mac"
    PAUSED = "Paused"
    DONE = "Done"
    FAILED = "Failed"
    CANCELLED = "Cancelled"


FINISHED = {State.DONE, State.CANCELLED, State.FAILED}


@dataclass(slots=True, eq=False)
class Transfer:
    direction: Direction
    sources: tuple[str, ...]
    dest: str
    replace: bool = False
    follow: bool = False  # copy what links point to instead of the links
    state: State = State.QUEUED
    fraction: float = 0.0
    speed: str = ""
    left: str = ""
    error: str = ""
    kept: int = 0  # files left alone because they already existed
    started: bool = field(default=False, repr=False)

    @property
    def title(self) -> str:
        first = Path(self.sources[0]).name
        return first if len(self.sources) == 1 else f"{first} and {len(self.sources) - 1} more"

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(Path(s).name for s in self.sources)


@dataclass(frozen=True, slots=True)
class Cleanup:
    """Partial files of a stopped transfer that still have to be removed."""

    host: Host
    direction: Direction
    dest: str
    names: tuple[str, ...]


def argv(host: Host, t: Transfer) -> list[str]:
    """--old-args turns off rsync's own quoting, which leaves [ ] * ? to the remote shell; we quote fully."""

    def remote(path: str) -> str:
        return host.spec(shlex.quote(path))

    up = t.direction is Direction.UPLOAD
    dest = t.dest.rstrip("/") + "/"
    return [
        "rsync",
        "-rltp",
        "--old-args",
        "--outbuf=N",
        "--info=progress2",
        "--stats",
        "--no-inc-recursive",
        f"--partial-dir={PARTIAL}",
        "--timeout=20",
        *([] if t.replace else ["--ignore-existing"]),
        *(["--copy-links"] if t.follow else []),
        "-e",
        " ".join(["ssh", *ssh.options()]),
        "--",
        *(s if up else remote(s) for s in t.sources),
        remote(dest) if up else dest,
    ]


def duplicates(names: Iterable[str]) -> list[str]:
    """Names that would land on each other. Case and accent form are ignored, as on a Mac disk."""
    seen: set[str] = set()
    twice = []
    for n in names:
        key = unicodedata.normalize("NFC", n).casefold()
        if key in seen:
            twice.append(n)
        seen.add(key)
    return twice


def cleanup_file() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local/state")
    return Path(base) / "twodesk" / "cleanup.json"


def _load_cleanups(path: Path) -> list[Cleanup]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return [Cleanup(Host(**c["host"]), Direction(c["direction"]), c["dest"], tuple(c["names"])) for c in raw]
    except FileNotFoundError:
        return []
    except (OSError, ValueError, KeyError, TypeError, TwodeskError) as e:
        log.warning("list of partial files is unreadable: %s", e)
        return []


def explain(code: int, err: str) -> str:
    low = err.lower()
    for needle, text in (
        ("no space left", "No space left at the destination"),
        ("operation not permitted", "macOS or a permission is blocking a file"),
        ("permission denied", "No permission for a file or folder"),
        ("read-only file system", "The destination is read-only"),
        ("no such file", "A file or folder no longer exists"),
    ):
        if needle in low:
            return text
    if code in {23, 24}:
        return "Some files could not be copied"
    return "The copy failed"


class Queue:
    """Runs transfers on one worker thread. `on_change` is called from that thread or the caller's.

    Partial files are removed by the same worker, so a cleanup can never touch a copy that is running.
    What is still to be cleaned is kept on disk: it survives a lost link and closing the app.
    """

    def __init__(
        self, on_change: Callable[[Transfer], None], *, backoff: float = 2.0, store: Path | None = None
    ) -> None:
        self._on_change = on_change
        self._backoff = backoff
        self._store = store or cleanup_file()
        self._cond = threading.Condition()
        self._items: list[tuple[Host, Transfer]] = []
        self._cleanups = _load_cleanups(self._store)
        self._clean_at = 0.0
        self._process: subprocess.Popen[bytes] | None = None
        self._linked = True
        self._closed = False
        self._thread = threading.Thread(target=self._work, name="transfers", daemon=True)
        self._thread.start()

    @property
    def items(self) -> list[Transfer]:
        with self._cond:
            return [t for _, t in self._items]

    @property
    def busy(self) -> bool:
        return any(t.state not in FINISHED for t in self.items)

    def add(self, host: Host, t: Transfer) -> None:
        with self._cond:
            self._items.append((host, t))
            self._cond.notify_all()
        self._on_change(t)

    def set_linked(self, linked: bool) -> None:
        with self._cond:
            if linked and not self._linked:
                self._clean_at = 0.0
            self._linked = linked
            self._cond.notify_all()

    def pause(self, t: Transfer) -> None:
        self._move(t, State.PAUSED, {State.QUEUED, State.RUNNING, State.RECONNECTING})

    def resume(self, t: Transfer) -> None:
        self._move(t, State.QUEUED, {State.PAUSED, State.FAILED})

    def cancel(self, t: Transfer) -> None:
        self._move(t, State.CANCELLED, set(State) - FINISHED | {State.FAILED})

    def forget(self, t: Transfer) -> None:
        with self._cond:
            if t.state in FINISHED:
                self._items = [(h, x) for h, x in self._items if x is not t]

    def close(self) -> None:
        """Stop, then try once to remove partial files; what cannot be removed now is done at the next start.

        May take a while on a dead link, so it is not for the window's thread.
        """
        with self._cond:
            self._closed = True
            self._stop_process()
            for host, t in self._items:
                if t.started and t.state not in {State.DONE, State.CANCELLED}:
                    self._remember(host, t)
            self._cond.notify_all()
        self._thread.join(timeout=15)
        if not self._thread.is_alive() and self._linked:
            for c in list(self._cleanups):
                self._clean(c)

    def _move(self, t: Transfer, to: State, allowed: set[State]) -> None:
        with self._cond:
            if t.state not in allowed:
                return
            if t.state is State.RUNNING:
                self._stop_process()
            t.state, t.speed, t.left = to, "", ""
            if to is State.QUEUED:
                t.error = ""
            host = next((h for h, x in self._items if x is t), None)
            if to is State.CANCELLED and t.started and host:
                self._remember(host, t)
            self._cond.notify_all()
        self._on_change(t)

    def _stop_process(self) -> None:
        """SIGTERM lets rsync keep the partial file, which is what makes resuming possible."""
        if self._process and self._process.poll() is None:
            self._process.send_signal(signal.SIGTERM)

    def _next(self) -> tuple[Host, Transfer] | Cleanup | None:
        with self._cond:
            while not self._closed:
                item = next(((h, t) for h, t in self._items if t.state is State.QUEUED), None)
                if item:
                    return item
                wait = None
                if self._cleanups and self._linked:
                    wait = self._clean_at - time.monotonic()
                    if wait <= 0:
                        return self._cleanups[0]
                self._cond.wait(wait)
        return None

    def _work(self) -> None:
        while item := self._next():
            if isinstance(item, Cleanup):
                self._clean(item)
                continue
            host, t = item
            try:
                self._transfer(host, t)
            except Exception:  # the worker must outlive any single transfer
                log.exception("transfer failed unexpectedly")
                self._finish(t, State.FAILED, "The copy failed")

    def _transfer(self, host: Host, t: Transfer) -> None:
        failures, best, earlier = 0, -1.0, 0
        while self._begin(t):
            code, err, out = self._run(host, t)
            with self._cond:
                finished = code == 0 and t.state is not State.CANCELLED  # even if paused at the last moment
                if not finished and (t.state is not State.RUNNING or self._closed):
                    return
            if finished:
                t.fraction = 1.0
                t.kept = 0 if t.replace else max(0, _count(_TOTAL, out) - _count(_COPIED, out) - earlier)
                self._finish(t, State.DONE)
                return
            earlier += max((int(n) for n in _FILE_DONE.findall(out)), default=0)
            log.warning("rsync exit %s: %s", code, err[-300:])
            failures = 0 if t.fraction > best else failures + 1
            best = max(best, t.fraction)
            if code not in _TRANSIENT or failures >= MAX_FAILURES:
                self._finish(t, State.FAILED, explain(code, err))
                return
            self._wait_retry(t, failures)

    def _begin(self, t: Transfer) -> bool:
        """Wait for the link, then claim the transfer. False when the user stopped it meanwhile."""
        with self._cond:
            while not self._linked and not self._closed and t.state in {State.QUEUED, State.RECONNECTING}:
                if t.state is not State.RECONNECTING:
                    t.state = State.RECONNECTING
                    self._on_change(t)
                self._cond.wait()
            if self._closed or t.state not in {State.QUEUED, State.RECONNECTING}:
                return False
            t.state, t.started = State.RUNNING, True
        self._on_change(t)
        return True

    def _wait_retry(self, t: Transfer, failures: int) -> None:
        with self._cond:
            if t.state is not State.RUNNING:
                return
            t.state, t.speed, t.left = State.RECONNECTING, "", ""
        self._on_change(t)
        with self._cond:
            self._cond.wait(min(self._backoff * 2**failures, 30))

    def _run(self, host: Host, t: Transfer) -> tuple[int, str, bytes]:
        env = {**os.environ, "LC_ALL": "C.UTF-8"}
        kept = b""
        with tempfile.TemporaryFile() as err:
            with self._cond:
                if t.state is not State.RUNNING or self._closed:
                    return 20, "", b""
                p = subprocess.Popen(
                    argv(host, t), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=err, env=env
                )
                self._process = p
            assert p.stdout is not None  # noqa: S101 -- narrows the type; PIPE was requested
            with p, p.stdout as out:
                while chunk := os.read(out.fileno(), 4096):
                    kept = (kept + chunk)[-8192:]
                    found = _PROGRESS.findall(chunk)
                    if found and t.state is State.RUNNING:
                        percent, speed, left = found[-1]
                        t.fraction = int(percent) / 100
                        t.speed = re.sub(r"(?<=\d)(?=[kMG]?B)", " ", speed.decode())
                        t.left = left.decode().removeprefix("0:")
                        self._on_change(t)
            err.seek(0)
            return p.returncode, err.read().decode(errors="replace"), kept

    def _finish(self, t: Transfer, state: State, error: str = "") -> None:
        with self._cond:
            if state is State.FAILED and t.state in {State.CANCELLED, State.PAUSED}:
                return  # the user's own decision stands
            t.state, t.error, t.speed, t.left = state, error, "", ""
        self._on_change(t)

    # --- partial files ---

    def _remember(self, host: Host, t: Transfer) -> None:
        """Call with the lock held."""
        self._cleanups.append(Cleanup(host, t.direction, t.dest, t.names))
        self._save()

    def _save(self) -> None:
        data = [asdict(c) | {"direction": c.direction.value} for c in self._cleanups]
        try:
            write_private(self._store, data)
        except OSError as e:
            log.warning("list of partial files not saved: %s", e)

    def _clean(self, c: Cleanup) -> None:
        with self._cond:
            wanted = {
                n
                for _, t in self._items
                if not self._closed and (t.state not in FINISHED or t.state is State.FAILED)
                if t.direction is c.direction and t.dest == c.dest
                for n in t.names
            }
        names = [n for n in c.names if n not in wanted]  # another copy will go on from that part
        try:
            if names and c.direction is Direction.DOWNLOAD:
                _clean_local(Path(c.dest), names)
            elif names:
                ssh.command(c.host, _CLEAN, c.dest.encode(), PARTIAL.encode(), *(n.encode() for n in names))
        except ssh.ConnectionProblem:
            with self._cond:
                self._clean_at = time.monotonic() + _CLEAN_RETRY
            return
        except (OSError, TwodeskError) as e:
            log.warning("partial files were left in %s: %s", c.dest, e)
        with self._cond:
            self._cleanups = [x for x in self._cleanups if x is not c]
            self._save()


def _count(pattern: re.Pattern[bytes], text: bytes) -> int:
    m = pattern.search(text)
    return int(m[1].replace(b",", b"")) if m else 0


# Removes only parts belonging to the given names, and only inside folders this app creates.
_CLEAN = """
IFS= read -r -d '' p; IFS= read -r -d '' x
[[ -n "$p" && "$x" == .twodesk-partial ]] || exit 3
cd -- "$p" || exit 3
while IFS= read -r -d '' n; do
  [[ -n "$n" && "$n" != */* && "$n" != . && "$n" != .. ]] || continue
  /bin/rm -rf -- "./$x/$n"
  [[ -d "./$n" && ! -L "./$n" ]] && /usr/bin/find "./$n" -type d -name "$x" -prune -exec /bin/rm -rf -- {} +
done
/bin/rmdir -- "./$x" 2>/dev/null
exit 0
"""


def _clean_local(dest: Path, names: list[str]) -> None:
    top = dest / PARTIAL
    for n in names:
        part, folder = top / n, dest / n
        if part.is_dir() and not part.is_symlink():
            shutil.rmtree(part)
        else:
            part.unlink(missing_ok=True)
        if folder.is_dir() and not folder.is_symlink():
            for inner in [x for x in folder.rglob(PARTIAL) if x.is_dir() and not x.is_symlink()]:
                shutil.rmtree(inner)
    with contextlib.suppress(OSError):  # still holds parts of another copy
        top.rmdir()
