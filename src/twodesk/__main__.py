"""Start the app."""

from __future__ import annotations

import logging
import sys

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, Gtk  # noqa: E402

from . import APP_ID, APP_NAME  # noqa: E402
from .models import TwodeskError  # noqa: E402
from .ui import theme  # noqa: E402
from .ui.backend import Backend  # noqa: E402
from .ui.window import Window  # noqa: E402


def activate(app: Adw.Application) -> None:
    if window := app.get_active_window():
        window.present()
        return
    theme.install()
    try:
        backend = Backend()
    except TwodeskError as e:
        problem = Adw.StatusPage(icon_name="dialog-warning-symbolic", title="Settings problem", description=str(e))
        view = Adw.ToolbarView(content=problem)
        view.add_top_bar(Adw.HeaderBar())
        Adw.ApplicationWindow(
            application=app, title=APP_NAME, default_width=640, default_height=420, content=view
        ).present()
        return
    window = Window(app, backend)
    network = Gio.NetworkMonitor.get_default()
    network.connect("network-changed", lambda *_: backend.monitor.wake())
    window.network = network
    backend.start()
    window.present()


def main() -> int:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    Gtk.Window.set_default_icon_name(APP_ID)
    app = Adw.Application(application_id=APP_ID)
    app.connect("activate", activate)
    return int(app.run(sys.argv))


if __name__ == "__main__":
    sys.exit(main())
