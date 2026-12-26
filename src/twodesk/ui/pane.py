"""A folder on one of the two machines."""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk

from .. import files
from ..models import tilde
from .backend import Backend
from .widgets import MAIN, PLAIN, ask, box, explain_blocked, icon_button, in_background, label, name

_ANSWER_LIMIT_MS = 25_000


class Item(GObject.Object):
    def __init__(self, entry: files.Entry) -> None:
        super().__init__()
        self.entry = entry


def when(stamp: float) -> str:
    d = dt.datetime.fromtimestamp(stamp).astimezone()
    recent = abs((dt.datetime.now().astimezone() - d).days) < 180
    return d.strftime("%b %-d") if recent else d.strftime("%b %Y")


def shown(text: str) -> str:
    """File names may hold line breaks or broken bytes; keep each on one readable line."""
    return "".join(c if c.isprintable() else "\N{REPLACEMENT CHARACTER}" for c in text)


class Pane(Gtk.Box):
    """Lists a folder, lets the user walk around and select. `remote` decides which machine."""

    def __init__(self, backend: Backend, *, remote: bool, title: str, folders_only: bool = False) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8, hexpand=True, css_classes=["pane"])
        self.remote, self.path = remote, ""
        self.on_change: Callable[[], object] = lambda: None
        self._backend, self._folders_only = backend, folders_only
        self._home, self._turn = "" if remote else backend.home, 0
        self._listing: files.Listing | None = None

        self._path = label("", "path", expand=True, ellipsize=True)
        self._spinner = Adw.Spinner(visible=False)
        self._up = icon_button("go-up-symbolic", "Up one folder", self.go_up)
        self._new = icon_button("folder-new-symbolic", "New folder", self._new_folder)
        again = icon_button("view-refresh-symbolic", "Refresh", self.refresh)
        head = box(label(title, "name"), self._path, self._spinner, gap=10)
        head.append(box(self._up, again, self._new, gap=2))
        self.append(head)

        self._store = Gio.ListStore(item_type=Item)
        self._selection = (
            Gtk.SingleSelection(model=self._store, autoselect=False, can_unselect=True)
            if folders_only
            else Gtk.MultiSelection(model=self._store)
        )
        self._selection.connect("selection-changed", lambda *_: self.on_change())
        factory = Gtk.SignalListItemFactory()
        factory.connect("setup", self._setup)
        factory.connect("bind", self._bind)
        self.view = Gtk.ListView(
            model=self._selection, factory=factory, css_classes=["files"], tab_behavior=Gtk.ListTabBehavior.ITEM
        )
        self.view.update_property([Gtk.AccessibleProperty.LABEL], [title])
        self.view.connect("activate", self._activate)
        self._stack = Gtk.Stack(
            vexpand=True, transition_type=Gtk.StackTransitionType.CROSSFADE, transition_duration=200
        )
        self._stack.add_named(Gtk.ScrolledWindow(child=self.view, hscrollbar_policy=Gtk.PolicyType.NEVER), "list")
        self._message = label("", "muted", x=0.5)
        self._message.set_wrap(True)
        self._message.set_justify(Gtk.Justification.CENTER)
        self._action = Gtk.Button(halign=Gtk.Align.CENTER)
        self._action.connect("clicked", lambda _b: self._act())
        self._act: Callable[[], object] = self.refresh
        self._stack.add_named(box(self._message, self._action, vertical=True, valign=Gtk.Align.CENTER), "message")
        self.append(self._stack)

        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._key)
        self.add_controller(keys)

    # --- moving around ---

    def go(self, path: str | None) -> None:
        self._turn += 1
        turn, host = self._turn, self._backend.host if self.remote else None
        self._spinner.set_visible(True)

        def current(fn: Callable[[], object]) -> None:
            if turn == self._turn:
                self._turn += 1  # later answers, and the time limit, no longer apply
                self._spinner.set_visible(False)
                fn()

        in_background(
            lambda: files.list_remote(host, path) if host else files.list_local(path),
            lambda listing: current(lambda: self._show(listing)),
            lambda message: current(lambda: self._fail(message, path)),
        )

        def late() -> bool:
            current(lambda: self._fail("This folder is not answering", path))
            return GLib.SOURCE_REMOVE

        GLib.timeout_add(_ANSWER_LIMIT_MS, late)

    def refresh(self) -> None:
        self.go(self.path or None)

    def reset(self) -> None:
        """Forget everything, for example because another Mac was chosen."""
        self._turn += 1
        self._spinner.set_visible(False)
        self._home, self.path, self._listing = "" if self.remote else self._backend.home, "", None
        self._path.set_text("")
        self._store.remove_all()
        self.on_change()

    @property
    def loading(self) -> bool:
        return bool(self._spinner.get_visible())

    def go_up(self) -> None:
        if self.path not in {"", "/"}:
            self.go(self.path.rpartition("/")[0] or "/")

    def _show(self, listing: files.Listing) -> None:
        moved = listing.path != self.path
        self.path, self._listing = listing.path, listing
        if self.remote and not self._home:
            self._home = listing.path
        self.redraw(keep=not moved)

    def redraw(self, *, keep: bool = True) -> None:
        """Fill the list from the last listing; selection survives a refresh of the same folder."""
        if self._listing is None:
            return
        chosen = {e.name for e in self.selected()} if keep else set()
        entries = [
            e
            for e in self._listing.entries
            if (self._backend.show_hidden or not e.name.startswith(".")) and (e.is_dir or not self._folders_only)
        ]
        self._store.splice(0, self._store.get_n_items(), [Item(e) for e in entries])
        for i, e in enumerate(entries):
            if e.name in chosen:
                self._selection.select_item(i, False)
        self._path.set_text("Home" if self.path == self._home else shown(tilde(self.path, self._home)))
        self._path.set_tooltip_text(self.path)
        self._up.set_sensitive(self.path != "/")
        self._new.set_sensitive(True)
        if entries:
            self._stack.set_visible_child_name("list")
            if self._listing.truncated:
                self._path.set_text(f"{self._path.get_text()}  (first {files.LIMIT:,})")
        else:
            self._say("No folders inside" if self._folders_only else "Empty folder")
        self.on_change()

    def _fail(self, message: str, path: str | None) -> None:
        if path:
            self.path = path
            self._path.set_text(shown(tilde(path, self._home)))
        self._listing = None
        self._store.remove_all()
        self._new.set_sensitive(False)
        if message == str(files.BlockedError()):
            self._say(message, "How to fix", lambda: explain_blocked(self))
        else:
            self._say(message, "Try again", self.refresh)
        self.on_change()

    def _say(self, message: str, action: str = "", act: Callable[[], object] | None = None) -> None:
        self._message.set_text(message)
        self._action.set_visible(bool(action))
        self._action.set_label(action)
        self._act = act or self.refresh
        self._stack.set_visible_child_name("message")

    @property
    def ready(self) -> bool:
        """True when the folder is on screen and usable as a source or destination."""
        return self._listing is not None

    # --- selection ---

    def selected(self) -> list[files.Entry]:
        bits = self._selection.get_selection()
        return [self._store.get_item(bits.get_nth(i)).entry for i in range(bits.get_size())]

    def selected_paths(self) -> tuple[str, ...]:
        return tuple(self.path.rstrip("/") + "/" + e.name for e in self.selected())

    def _activate(self, _v: Gtk.ListView, position: int) -> None:
        e = self._store.get_item(position).entry
        if e.is_dir:
            self.go(self.path.rstrip("/") + "/" + e.name)

    def _key(self, _c: Gtk.EventControllerKey, key: int, _code: int, mods: Gdk.ModifierType) -> bool:
        if key == Gdk.KEY_BackSpace or (key == Gdk.KEY_Up and mods & Gdk.ModifierType.ALT_MASK):
            self.go_up()
            return True
        if key == Gdk.KEY_F5:
            self.refresh()
            return True
        return False

    # --- rows ---

    def _setup(self, _f: Gtk.SignalListItemFactory, li: Gtk.ListItem) -> None:
        size, date = label("", "muted", "num", x=1), label("", "muted", "num", x=1)
        size.set_size_request(74, -1)
        date.set_size_request(66, -1)
        li.set_child(box(Gtk.Image(css_classes=["muted"]), label("", expand=True, ellipsize=True), size, date))

    def _bind(self, _f: Gtk.SignalListItemFactory, li: Gtk.ListItem) -> None:
        e = li.get_item().entry
        icon = li.get_child().get_first_child()
        title = icon.get_next_sibling()
        size = title.get_next_sibling()
        icon.set_from_icon_name("folder-symbolic" if e.is_dir else "text-x-generic-symbolic")
        title.set_text(shown(e.name))
        size.set_text("" if e.is_dir else GLib.format_size(e.size))
        size.get_next_sibling().set_text(when(e.modified))
        li.set_accessible_label(f"{'Folder' if e.is_dir else 'File'} {shown(e.name)}")

    # --- new folder ---

    def _new_folder(self) -> None:
        entry = Gtk.Entry(placeholder_text="Name", activates_default=True)
        name(entry, "Folder name")
        parent, host = self.path, self._backend.host if self.remote else None

        def answered(r: str) -> None:
            text = entry.get_text().strip()
            if r == "make" and text:
                in_background(
                    lambda: files.make_remote_dir(host, parent, text) if host else files.make_local_dir(parent, text),
                    lambda _r: self.refresh(),
                    self._toast,
                )

        d = ask(self, "New folder", "", [("no", "Cancel", PLAIN), ("make", "Create", MAIN)], answered, entry)
        d.set_default_response("make")
        d.set_response_enabled("make", False)
        entry.connect("changed", lambda e: d.set_response_enabled("make", bool(e.get_text().strip())))
        entry.grab_focus()

    def _toast(self, message: str) -> None:
        self.activate_action("win.toast", GLib.Variant("s", message))
