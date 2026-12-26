"""Terminal tab: shells that run on the Mac."""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from pathlib import Path

import gi

gi.require_version("Vte", "3.91")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango, Vte

from .. import ssh
from ..config import new_id
from ..models import TwodeskError
from . import theme
from .backend import Backend
from .pane import shown
from .widgets import box, icon_button, in_background, label, margins, name, text_button

log = logging.getLogger(__name__)


def make_terminal() -> Vte.Terminal:
    """A terminal in the app's colors, with the usual copy and paste keys."""
    v = Vte.Terminal(
        hexpand=True, vexpand=True, scrollback_lines=20_000, scroll_on_keystroke=True, scroll_on_output=False
    )
    v.set_audible_bell(False)
    font = Gio.Settings.new("org.gnome.desktop.interface").get_string("monospace-font-name")
    v.set_font(Pango.FontDescription(font))

    def recolor(*_: object) -> None:
        p = theme.palette()
        v.set_colors(theme.rgba(p.text), theme.rgba(p.surface), None)
        v.set_color_cursor(theme.rgba(p.accent))

    manager = Adw.StyleManager.get_default()
    handler = manager.connect("notify::dark", recolor)
    v.connect("destroy", lambda _v: manager.disconnect(handler))
    recolor()

    def pressed(_c: Gtk.EventControllerKey, key: int, _code: int, mods: Gdk.ModifierType) -> bool:
        want = Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK
        if mods & want != want:
            return False
        match Gdk.keyval_to_lower(key):
            case Gdk.KEY_c:
                v.copy_clipboard_format(Vte.Format.TEXT)
            case Gdk.KEY_v:
                v.paste_clipboard()
            case _:
                return False
        return True

    keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
    keys.connect("key-pressed", pressed)
    v.add_controller(keys)
    menu = Gio.Menu()
    actions = Gio.SimpleActionGroup()
    for key, text, fn in (
        ("copy", "Copy", lambda: v.copy_clipboard_format(Vte.Format.TEXT)),
        ("paste", "Paste", v.paste_clipboard),
        ("all", "Select all", v.select_all),
    ):
        a = Gio.SimpleAction.new(key, None)
        a.connect("activate", lambda _a, _p, f=fn: f())
        actions.add_action(a)
        menu.append(text, f"term.{key}")
    v.insert_action_group("term", actions)
    v.set_context_menu_model(menu)
    return v


def spawn(v: Vte.Terminal, argv: list[str], failed: Callable[[str], object]) -> None:
    def started(_v: Vte.Terminal, _pid: int, error: GLib.Error | None) -> None:
        if error:
            failed(error.message)

    v.spawn_async(
        Vte.PtyFlags.DEFAULT, str(Path.home()), argv, None, GLib.SpawnFlags.SEARCH_PATH, None, None, -1, None, started
    )


class Session(Gtk.Box):
    """One shell on the Mac."""

    def __init__(self, backend: Backend, path: str | None, closed: Callable[[Session], object]) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, css_classes=["term"], overflow=Gtk.Overflow.HIDDEN)
        self.path, self.alive, self.finished = path, False, False
        self._host, self._closed, self._id = backend.host, closed, f"twodesk-{new_id()}"
        self._since = 0.0
        self.view = make_terminal()
        self.view.connect("child-exited", self._exited)
        self._why = label("", expand=True)
        again = Gtk.Button(label="Reconnect", css_classes=["suggested-action"])
        again.connect("clicked", lambda _b: self.start())
        self._ended = Gtk.Revealer(
            child=box(self._why, again, css_classes=["ended"]), transition_type=Gtk.RevealerTransitionType.SLIDE_UP
        )
        self.append(margins(self.view, 16, 14, 10))
        self.append(self._ended)
        self.start()

    @property
    def title(self) -> str:
        return (Path(self.path).name or "/") if self.path else "Home"

    def start(self) -> None:
        self._ended.set_reveal_child(False)
        self.alive, self._since = True, time.monotonic()
        spawn(self.view, ssh.terminal_argv(self._host, self.path, self._id), self._stopped)
        self.view.grab_focus()

    def _exited(self, _v: Vte.Terminal, status: int) -> None:
        code = os.waitstatus_to_exitcode(status)
        if code == 255 or code < 0:  # ssh reports 255 for a lost link; negative means it was killed
            self._stopped("Connection lost")
        elif code and time.monotonic() - self._since < 3:
            self._stopped("The session ended at once")
        else:
            self.alive, self.finished = False, True
            self._closed(self)

    def _stopped(self, message: str) -> None:
        self.alive = False
        self._why.set_text(message)
        self._ended.set_reveal_child(True)

    def leave(self) -> Callable[[], None] | None:
        """Closed on purpose: returns the work that stops a tmux session left on the Mac, if there can be one."""
        if self.finished:
            return None
        host, session = self._host, self._id
        self.alive, self.finished = False, True

        def work() -> None:
            try:
                ssh.end_session(host, session)
            except TwodeskError as e:
                log.info("session cleanup: %s", e)

        return work


class TerminalPage(Gtk.Box):
    def __init__(self, backend: Backend) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self._backend, self._confirmed = backend, 0
        self._tabs = Adw.TabView(vexpand=True, menu_model=None)
        self._tabs.connect("close-page", self._close_page)
        self._tabs.connect("notify::selected-page", lambda *_: self._selected())
        bar = Adw.TabBar(view=self._tabs, autohide=False, expand_tabs=False, hexpand=True)
        self._places = Gtk.MenuButton(icon_name="pan-down-symbolic", css_classes=["flat"], valign=Gtk.Align.CENTER)
        name(self._places, "New terminal in a folder")
        self._face = Adw.ButtonContent(icon_name="edit-copy-symbolic", label="Copy command")
        self._copy = Gtk.Button(child=self._face, css_classes=["flat"], valign=Gtk.Align.CENTER)
        self._copy.connect("clicked", lambda _b: self.copy_command())
        top = box(bar, icon_button("tab-new-symbolic", "New terminal", self.new), self._places, self._copy, gap=6)
        empty = Adw.StatusPage(
            icon_name="utilities-terminal-symbolic",
            title="No open terminal",
            child=box(
                text_button("tab-new-symbolic", "New terminal", self.new, "suggested-action", "pill"),
                halign=Gtk.Align.CENTER,
            ),
        )
        self._stack = Gtk.Stack(
            transition_type=Gtk.StackTransitionType.CROSSFADE, transition_duration=200, vexpand=True
        )
        self._stack.add_named(self._tabs, "tabs")
        self._stack.add_named(empty, "empty")
        self.append(top)
        self.append(self._stack)
        self.set_spacing(12)
        actions = Gio.SimpleActionGroup()
        at = Gio.SimpleAction.new("new-at", GLib.VariantType.new("s"))
        at.connect("activate", lambda _a, p: self.new(p.get_string()))
        actions.add_action(at)
        self.insert_action_group("tabs", actions)
        backend.on_config.append(self._fill_places)
        self._fill_places()
        self._selected()

    def _fill_places(self) -> None:
        menu = Gio.Menu()
        for s in self._backend.config.shares:
            item = Gio.MenuItem.new(shown(s.name).replace("_", "__"), None)
            item.set_action_and_target_value("tabs.new-at", GLib.Variant("s", s.remote))
            menu.append_item(item)
        self._places.set_menu_model(menu)
        self._places.set_visible(menu.get_n_items() > 0)

    @property
    def running(self) -> int:
        return sum(self._tabs.get_nth_page(i).get_child().alive for i in range(self._tabs.get_n_pages()))

    def current(self) -> Session | None:
        page = self._tabs.get_selected_page()
        return page.get_child() if page else None

    def load(self) -> None:
        """Opening the tab the first time should land in a working shell."""
        if self._tabs.get_n_pages() == 0:
            self.new()

    def new(self, path: str | None = None) -> None:
        session = Session(self._backend, path, self._remove)
        page = self._tabs.append(session)
        page.set_title(shown(session.title))
        page.set_tooltip(GLib.markup_escape_text(shown(path or "Home folder")))
        self._tabs.set_selected_page(page)
        session.view.grab_focus()

    def close_current(self) -> None:
        page = self._tabs.get_selected_page()
        if page:
            self._tabs.close_page(page)

    def _remove(self, session: Session) -> None:
        self._tabs.close_page(self._tabs.get_page(session))

    def _close_page(self, tabs: Adw.TabView, page: Adw.TabPage) -> bool:
        if work := page.get_child().leave():
            in_background(work)
        tabs.close_page_finish(page, True)
        return True

    def leave_all(self) -> list[Callable[[], None]]:
        sessions = [self._tabs.get_nth_page(i).get_child() for i in range(self._tabs.get_n_pages())]
        return [work for s in sessions if (work := s.leave())]

    def _selected(self) -> None:
        s = self.current()
        self._stack.set_visible_child_name("tabs" if s else "empty")
        self._copy.set_sensitive(s is not None)
        if s:
            self._copy.set_tooltip_text(ssh.copy_command(self._backend.host, s.path))
            s.view.grab_focus()

    def copy_command(self) -> None:
        """For any other terminal: the same Mac folder, no secret inside."""
        s = self.current()
        if s is None:
            return
        self.get_clipboard().set(ssh.copy_command(self._backend.host, s.path))
        self._face.set_icon_name("object-select-symbolic")
        self._face.set_label("Copied")
        self._confirmed += 1
        turn = self._confirmed

        def back() -> bool:
            if turn == self._confirmed:
                self._face.set_icon_name("edit-copy-symbolic")
                self._face.set_label("Copy command")
            return GLib.SOURCE_REMOVE

        GLib.timeout_add(1600, back)
