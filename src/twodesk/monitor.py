"""Watches the link and every mapping, away from the window's thread."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace

from . import files, mounts, ssh, tailnet
from .config import Config
from .models import Host, LinkState, Problem, Share, ShareState, TwodeskError

log = logging.getLogger(__name__)

INTERVAL = 5.0


@dataclass(frozen=True, slots=True)
class ShareView:
    state: ShareState
    detail: str = ""


@dataclass(frozen=True, slots=True)
class Snapshot:
    link: LinkState = LinkState.CHECKING
    problem: Problem | None = None
    shares: dict[str, ShareView] = field(default_factory=dict)
    serial: int = field(default=0, compare=False)  # which look this came from


def check_link(host: Host) -> Problem | None:
    net = tailnet.status()
    if net.problem:
        return net.problem
    device = net.find(host.address)
    if device is None:
        return Problem.MAC_UNKNOWN
    if not device.online:
        return Problem.MAC_OFFLINE
    return ssh.check(host)


class Monitor:
    """Calls `publish` from its own thread whenever something changed."""

    def __init__(self, get_config: Callable[[], Config], publish: Callable[[Snapshot], None]) -> None:
        self._get_config = get_config
        self._publish = publish
        self._wake = threading.Event()
        self._closed = False
        self._lock = threading.Lock()
        self._serial, self._asked = 0, False
        self._last = Snapshot()
        self._thread = threading.Thread(target=self._work, name="monitor", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def wake(self) -> int:
        """Look again now and report even if nothing changed. Returns the serial of the first look after this."""
        with self._lock:
            self._asked = True
            self._wake.set()
            return self._serial + 1

    def close(self) -> None:
        self._closed = True
        self._wake.set()

    def _work(self) -> None:
        with ThreadPoolExecutor(8, thread_name_prefix="probe") as pool:
            while not self._closed:
                with self._lock:
                    self._wake.clear()
                    asked, self._asked = self._asked, False
                    self._serial += 1
                try:
                    new = replace(self._look(pool, self._get_config()), serial=self._serial)
                except Exception:  # monitoring must go on; the last known state stays visible
                    log.exception("status check failed")
                    new = replace(self._last, serial=self._serial)
                if (asked or new != self._last) and not self._closed:
                    self._last = new
                    self._publish(new)
                self._wake.wait(INTERVAL)

    def _look(self, pool: ThreadPoolExecutor, config: Config) -> Snapshot:
        host = config.host
        if host is None:
            return Snapshot()
        problem = check_link(host)
        units = mounts.unit_states(config.shares)
        came_back = problem is None and self._last.link is LinkState.BROKEN
        if came_back:
            for s in config.shares:
                if units[s.id] is mounts.UnitState.RETRYING:
                    mounts.retry_now(s)
        table = mounts.mount_table()

        def view(share: Share) -> ShareView:
            before = self._last.shares.get(share.id, ShareView(ShareState.OFF)).state
            state = mounts.state_of(share, units[share.id], before, table)
            return self._explain(host, config, share, state, problem, retrying=units[share.id])

        views = dict(zip((s.id for s in config.shares), pool.map(view, config.shares), strict=True))
        return Snapshot(LinkState.BROKEN if problem else LinkState.LINKED, problem, views)

    @staticmethod
    def _explain(
        host: Host,
        config: Config,
        share: Share,
        state: ShareState,
        problem: Problem | None,
        *,
        retrying: mounts.UnitState,
    ) -> ShareView:
        """Turn a mapping that cannot connect into a reason the user can act on."""
        if state is ShareState.ATTENTION:
            try:
                mounts.check_local(share.local, config.without_share(share.id))
            except TwodeskError as e:
                return ShareView(state, str(e))
            return ShareView(state, "Turn it off and on again")
        if retrying is mounts.UnitState.RETRYING and problem is None:
            try:
                files.check_remote(host, share.remote)
            except (files.BlockedError, TwodeskError) as e:
                if not isinstance(e, ssh.ConnectionProblem):
                    return ShareView(ShareState.ATTENTION, str(e))
        return ShareView(state)
