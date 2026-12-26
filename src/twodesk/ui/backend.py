"""Joins the window to the core. Everything here runs on the window's thread unless said otherwise."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from gi.repository import GLib

from .. import config as cfg
from .. import mounts
from ..models import Host, LinkState, Share
from ..monitor import Monitor, Snapshot
from ..transfers import Queue, Transfer
from .widgets import in_background


class Backend:
    def __init__(self) -> None:
        self.config = cfg.load()
        self.snapshot = Snapshot()
        self.on_snapshot: list[Callable[[Snapshot], object]] = []
        self.on_transfer: list[Callable[[Transfer], object]] = []
        self.on_config: list[Callable[[], object]] = []
        self.home = str(Path.home())
        self.show_hidden = False
        self.queue = Queue(lambda t: GLib.idle_add(self._transfer, t))
        self.monitor = Monitor(lambda: self.config, lambda s: GLib.idle_add(self._snapshot, s))

    @property
    def host(self) -> Host:
        if self.config.host is None:
            raise RuntimeError("no Mac chosen yet")
        return self.config.host

    def _snapshot(self, s: Snapshot) -> bool:
        self.snapshot = s
        self.queue.set_linked(s.link is not LinkState.BROKEN)
        for fn in self.on_snapshot:
            fn(s)
        return GLib.SOURCE_REMOVE

    def _transfer(self, t: Transfer) -> bool:
        for fn in self.on_transfer:
            fn(t)
        return GLib.SOURCE_REMOVE

    def _store(self, config: cfg.Config) -> None:
        cfg.save(config)
        self.config = config
        for fn in self.on_config:
            fn()
        self.monitor.wake()

    def set_host(self, host: Host | None) -> None:
        self._store(replace(self.config, host=host))

    def add_share(self, share: Share) -> None:
        self._store(self.config.with_share(share))

    def connect(self, share: Share, done: Callable[[], object], failed: Callable[[str], object]) -> None:
        in_background(lambda: mounts.connect(share), lambda _r: done(), failed)

    def disconnect(
        self, share: Share, *, force: bool, done: Callable[[], object], failed: Callable[[str], object]
    ) -> None:
        in_background(lambda: mounts.disconnect(share, force=force), lambda _r: done(), failed)

    def remove_share(self, share: Share, done: Callable[[], object], failed: Callable[[str], object]) -> None:
        def work() -> None:
            mounts.disconnect(share)
            mounts.set_locked(share, locked=False)

        def finished(_r: None) -> None:
            self._store(self.config.without_share(share.id))
            done()

        in_background(work, finished, failed)

    def start(self) -> None:
        """After an update the service file may still point at the old version."""
        if self.config.shares:
            in_background(mounts.install_unit)
        self.monitor.start()

    def close(self) -> None:
        self.monitor.close()
        self.queue.close()
