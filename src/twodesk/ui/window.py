"""The main window."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from gi.repository import Adw, Gio, GLib, Gtk

from .. import APP_ID, APP_NAME, VERSION
from ..models import Host
from ..monitor import Snapshot
from .backend import Backend
from .folders import FoldersPage
from .setup import SetupPage
from .terminal import TerminalPage
from .transfer import FilesPage
from .widgets import PLAIN, RISKY, LinkLine, ask, box, in_background, margins, name


class Window(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application, backend: Backend) -> None:
        super().__init__(application=app, title=APP_NAME, default_width=1120, default_height=700, icon_name=APP_ID)
        self.set_size_request(820, 480)
        self.backend, self._leaving, self._gone = backend, False, False
        self.toaster = Adw.ToastOverlay()
        self.link = LinkLine()
        self.terminal = TerminalPage(backend)
        self.folders = FoldersPage(backend, self._terminal_at, self.toaster)
        self.files = FilesPage(backend, self.toaster, self.link.pulse)
        self.pages = Adw.ViewStack(vexpand=True, enable_transitions=True)
        for key, title, icon, page in (
            ("folders", "Folders", "folder-remote-symbolic", self.folders),
            ("files", "Files", "mail-send-receive-symbolic", self.files),
            ("terminal", "Terminal", "utilities-terminal-symbolic", self.terminal),
        ):
            self.pages.add_titled_with_icon(margins(page, 28, 8, 24), key, title, icon)
        self.pages.connect("notify::visible-child-name", lambda *_: self._visited())
        self._switcher = Adw.ViewSwitcher(stack=self.pages, policy=Adw.ViewSwitcherPolicy.WIDE)
        self._head = Adw.HeaderBar(title_widget=self._switcher)
        menu = Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=self._menu(), primary=True)
        name(menu, "Menu")
        self._head.pack_end(menu)
        self._setup = Adw.Bin()
        self._body = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, transition_duration=320)
        self._body.add_named(box(margins(self.link, 28, 0), self.pages, vertical=True, gap=0), "main")
        self._body.add_named(self._setup, "setup")
        self.toaster.set_child(self._body)
        view = Adw.ToolbarView(content=self.toaster)
        view.add_top_bar(self._head)
        self.set_content(view)
        self._actions()
        backend.on_snapshot.append(self._show)
        self.connect("close-request", self._closing)
        if backend.config.host:
            self._enter()
        else:
            self._choose_mac()

    def _enter(self) -> None:
        self._switcher.set_visible(True)
        self._body.set_visible_child_name("main")

    def _choose_mac(self) -> None:
        self._setup.set_child(SetupPage(self._chosen))
        self._switcher.set_visible(False)
        self._body.set_visible_child_name("setup")

    def _chosen(self, host: Host) -> None:
        self.backend.set_host(host)
        self._enter()

    def _show(self, s: Snapshot) -> None:
        self.link.show_state(s.link, s.problem.value if s.problem else "")

    def _visited(self) -> None:
        match self.pages.get_visible_child_name():
            case "files":
                self.files.load()
            case "terminal":
                self.terminal.load()

    def _terminal_at(self, path: str) -> None:
        self.terminal.new(path)
        self.pages.set_visible_child_name("terminal")

    # --- menu and keys ---

    def _menu(self) -> Gio.Menu:
        m = Gio.Menu()
        m.append("Show hidden files", "win.hidden")
        m.append("Change Mac", "win.change-mac")
        m.append(f"About {APP_NAME}", "win.about")
        return m

    def _actions(self) -> None:
        hidden = Gio.SimpleAction.new_stateful("hidden", None, GLib.Variant("b", False))

        def toggle(a: Gio.SimpleAction, _p: object) -> None:
            on = not a.get_state().get_boolean()
            a.set_state(GLib.Variant("b", on))
            self.backend.show_hidden = on
            self.files.redraw()

        hidden.connect("activate", toggle)
        self.add_action(hidden)
        toast = Gio.SimpleAction.new("toast", GLib.VariantType.new("s"))
        toast.connect("activate", lambda _a, p: self.folders.toast(p.get_string()))
        self.add_action(toast)
        for key, fn, *keys in (
            ("change-mac", self._change_mac),
            ("about", self._about),
            ("new-terminal", self._new_terminal, "<Control><Shift>t"),
            ("close-terminal", self.terminal.close_current, "<Control><Shift>w"),
            ("folders", lambda: self.pages.set_visible_child_name("folders"), "<Alt>1"),
            ("files", lambda: self.pages.set_visible_child_name("files"), "<Alt>2"),
            ("terminal", lambda: self.pages.set_visible_child_name("terminal"), "<Alt>3"),
        ):
            a = Gio.SimpleAction.new(key, None)
            a.connect("activate", lambda _a, _p, f=fn: self.backend.config.host and f())
            self.add_action(a)
            self.get_application().set_accels_for_action(f"win.{key}", list(keys))
        self.get_application().set_accels_for_action("win.hidden", ["<Control>h"])

    def _new_terminal(self) -> None:
        self.terminal.new()
        self.pages.set_visible_child_name("terminal")

    def _change_mac(self) -> None:
        if self.backend.config.shares or self.backend.queue.busy or self.terminal.running:
            todo = "Remove the mapped folders, stop transfers and close terminals, then change the Mac."
            ask(self, "Finish here first", todo, [("ok", "OK", PLAIN)], lambda _r: None)
        else:
            self._choose_mac()

    def _about(self) -> None:
        Adw.AboutDialog(
            application_name=APP_NAME,
            application_icon=APP_ID,
            version=VERSION,
            comments="Your Mac’s folders, files and terminal, over Tailscale",
        ).present(self)

    # --- closing ---

    def _closing(self, _w: Gtk.Window) -> bool:
        busy = sum(1 for t in self.backend.queue.items if t.state.value not in {"Done", "Cancelled", "Failed"})
        open_terminals = self.terminal.running
        if self._gone:
            return False
        if self._leaving or not (busy or open_terminals):
            self._finish()
            return True
        counts = ((busy, "stop", "transfer"), (open_terminals, "close", "terminal"))
        parts = [f"{verb} {n} {word}{'' if n == 1 else 's'}" for n, verb, word in counts if n]
        question = " and ".join(parts).capitalize() + "?"

        def answered(r: str) -> None:
            if r == "quit":
                self._leaving = True
                self.close()

        ask(
            self,
            question,
            "Mapped folders stay connected.",
            [("stay", "Stay", PLAIN), ("quit", "Close", RISKY)],
            answered,
        )
        return True

    def _finish(self) -> None:
        """Hide at once, tidy up away from the window's thread, then really close."""
        self.set_visible(False)
        ends = self.terminal.leave_all()

        def work() -> None:
            with ThreadPoolExecutor(8) as pool:
                for w in ends:
                    pool.submit(w)
            self.backend.close()

        def gone(_r: object) -> None:
            self._gone = True
            self.destroy()

        in_background(work, gone, gone)
