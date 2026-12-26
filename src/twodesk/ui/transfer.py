"""Files tab: both machines side by side, and what is being copied."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from gi.repository import Adw, Gdk, GLib, Gtk

from .. import files
from ..transfers import Direction, State, Transfer, duplicates
from .backend import Backend
from .pane import Pane, shown
from .widgets import MAIN, PLAIN, RISKY, ask, box, icon_button, in_background, label, margins, name, text_button

_ARROW = {Direction.DOWNLOAD: "go-previous-symbolic", Direction.UPLOAD: "go-next-symbolic"}
_VERB = {Direction.DOWNLOAD: "Downloading", Direction.UPLOAD: "Uploading"}


class TransferRow(Gtk.ListBoxRow):
    def __init__(self, backend: Backend, t: Transfer, dismissed: Callable[[TransferRow], object]) -> None:
        super().__init__(activatable=False, selectable=False)
        self.transfer, self._queue, self._dismissed = t, backend.queue, dismissed
        arrow = Gtk.Image(icon_name=_ARROW[t.direction], css_classes=["muted"])
        name(arrow, _VERB[t.direction])
        title = label(shown(t.title), ellipsize=True)
        title.set_width_chars(26)  # fixed, so the bars of all rows line up
        title.set_max_width_chars(26)
        self._bar = Gtk.ProgressBar(hexpand=True, valign=Gtk.Align.CENTER)
        self._bar.update_property([Gtk.AccessibleProperty.LABEL], [f"{_VERB[t.direction]} {shown(t.title)}"])
        self._percent = label("", "num", x=1)
        self._percent.set_size_request(40, -1)
        self._info = label("", "muted", "num", x=1)
        self._info.set_size_request(150, -1)
        self._go = icon_button("media-playback-pause-symbolic", "Pause", self._toggle)
        self._stop = icon_button("window-close-symbolic", "Cancel", self._end)
        self.set_child(
            margins(box(arrow, title, self._bar, self._percent, self._info, box(self._go, self._stop, gap=2)), 16, 5)
        )
        self.get_child().set_margin_end(6)
        self.update()

    def update(self) -> None:
        t = self.transfer
        # rsync counts bytes as sent while they are still in buffers; only Done means 100%
        share = 1.0 if t.state is State.DONE else min(t.fraction, 0.99)
        self._bar.set_fraction(share)
        self._percent.set_text(f"{share:.0%}")
        moving = f"{t.speed}   {t.left}" if t.speed else t.state.value
        if t.state is State.DONE and t.kept:
            moving = f"Done, {t.kept:,} already there"
        self._info.set_text(t.error or (moving if t.state in {State.RUNNING, State.DONE} else t.state.value))
        self._info.set_css_classes(
            ["warn"] if t.state is State.FAILED else ["ok"] if t.state is State.DONE else ["muted", "num"]
        )
        stopped = t.state in {State.PAUSED, State.FAILED}
        self._go.set_visible(t.state not in {State.DONE, State.CANCELLED})
        self._go.set_icon_name(
            "view-refresh-symbolic"
            if t.state is State.FAILED
            else "media-playback-start-symbolic"
            if stopped
            else "media-playback-pause-symbolic"
        )
        name(self._go, "Try again" if t.state is State.FAILED else "Continue" if stopped else "Pause")
        name(self._stop, "Dismiss" if t.state is State.DONE else "Cancel")

    def _toggle(self) -> None:
        if self.transfer.state in {State.PAUSED, State.FAILED}:
            self._queue.resume(self.transfer)
        else:
            self._queue.pause(self.transfer)

    def _end(self) -> None:
        if self.transfer.state is not State.DONE:
            self._queue.cancel(self.transfer)
        self._dismissed(self)


class FilesPage(Gtk.Box):
    def __init__(self, backend: Backend, toaster: Adw.ToastOverlay, finished: Callable[[], object]) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self._backend, self._toaster, self._finished = backend, toaster, finished
        self._rows: dict[int, TransferRow] = {}
        self._loaded, self._host = False, backend.config.host
        self.here = Pane(backend, remote=False, title="This laptop")
        self.mac = Pane(backend, remote=True, title="Mac mini")
        self._buttons = {
            Direction.DOWNLOAD: text_button("go-previous-symbolic", "Download", lambda: self.copy(Direction.DOWNLOAD)),
            Direction.UPLOAD: text_button("go-next-symbolic", "Upload", lambda: self.copy(Direction.UPLOAD)),
        }
        middle = box(*self._buttons.values(), vertical=True, gap=10, valign=Gtk.Align.CENTER)
        panes = box(self.here, middle, self.mac, gap=20, vexpand=True)
        self._same_width = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
        for p, d in ((self.here, Direction.DOWNLOAD), (self.mac, Direction.UPLOAD)):
            self._same_width.add_widget(p)
            p.on_change = self._selection_changed
            self._accept_drops(p, d)
        self._list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, css_classes=["transfers"])
        self._list.update_property([Gtk.AccessibleProperty.LABEL], ["Transfers"])
        scroller = Gtk.ScrolledWindow(
            child=self._list,
            propagate_natural_height=True,
            max_content_height=170,
            hscrollbar_policy=Gtk.PolicyType.NEVER,
        )
        self._reveal = Gtk.Revealer(child=scroller, transition_type=Gtk.RevealerTransitionType.SLIDE_UP)
        self.append(panes)
        self.append(self._reveal)
        backend.on_transfer.append(self._changed)
        backend.on_config.append(self._host_changed)
        self._selection_changed()

    def load(self) -> None:
        """First visit only; afterwards the user's place is kept."""
        if not self._loaded:
            self._loaded = True
            self.here.go(None)
            self.mac.go(None)

    def _host_changed(self) -> None:
        """Another Mac must never be shown with the folders of the previous one."""
        if self._backend.config.host != self._host:
            self._host = self._backend.config.host
            self.mac.reset()
            self._loaded = False

    def redraw(self) -> None:
        self.here.redraw()
        self.mac.redraw()

    def _ends(self, d: Direction) -> tuple[Pane, Pane]:
        return (self.mac, self.here) if d is Direction.DOWNLOAD else (self.here, self.mac)

    def _selection_changed(self) -> None:
        for d, b in self._buttons.items():
            source, target = self._ends(d)
            can = source.ready and target.ready and bool(source.selected())
            b.set_sensitive(can)
            b.set_css_classes(["suggested-action"] if can else [])
            where = "on the Mac" if d is Direction.DOWNLOAD else "on this laptop"
            b.set_tooltip_text(f"To {target.path}" if can else f"Select files {where} first")

    def _accept_drops(self, pane: Pane, d: Direction) -> None:
        """Files dragged in from GNOME Files: onto the Mac side they are uploaded."""
        if d is not Direction.UPLOAD:
            return
        drop = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        drop.connect("enter", lambda *_: pane.add_css_class("drop") or Gdk.DragAction.COPY)
        drop.connect("leave", lambda *_: pane.remove_css_class("drop"))

        def dropped(_t: Gtk.DropTarget, value: Gdk.FileList, _x: float, _y: float) -> bool:
            pane.remove_css_class("drop")
            paths = tuple(p for f in value.get_files() if (p := f.get_path()))
            if paths and pane.ready:
                self._start(d, paths, pane, None)
            return bool(paths)

        drop.connect("drop", dropped)
        pane.add_controller(drop)

    def copy(self, d: Direction) -> None:
        source, target = self._ends(d)
        self._start(d, source.selected_paths(), target, source.selected())

    def _start(self, d: Direction, sources: tuple[str, ...], target: Pane, entries: list[files.Entry] | None) -> None:
        """`entries` describes the sources; None (dropped files) means find out."""
        host, dest = self._backend.host, target.path
        names = [Path(s).name for s in sources]

        def say(message: str) -> None:
            self._toaster.add_toast(Adw.Toast(title=GLib.markup_escape_text(message)))

        if twice := duplicates(names):
            say(f"More than one item is named “{shown(twice[0])}”. Copy them one at a time")
            return

        def compared(found: tuple[set[str], set[str], set[str]]) -> None:
            present, folders, links = found

            def add(*, replace: bool = False, skip: frozenset[str] = frozenset()) -> None:
                left = [s for s in sources if Path(s).name not in skip]
                # a selected link means the thing it points to; links inside folders stay links
                for follow in (False, True):
                    part = tuple(s for s in left if (Path(s).name in links) is follow)
                    if part:
                        self._backend.queue.add(host, Transfer(d, part, dest, replace, follow))
                if not left:
                    say("Nothing copied")

            if not present:
                add()
                return

            def answered(r: str) -> None:
                if r == "replace":
                    add(replace=True)
                elif r == "keep":  # existing files are left out; existing folders are filled up
                    add(skip=frozenset(present - folders))

            one = shown(next(iter(present)))
            what = f"“{one}” is" if len(present) == 1 else f"{len(present)} of these are"
            place = "on this laptop" if d is Direction.DOWNLOAD else "on the Mac"
            ask(
                self,
                "Replace existing files?",
                f"{what} already {place}, in {shown(dest)}. Replaced files cannot be brought back.",
                [("no", "Cancel", PLAIN), ("keep", "Keep existing", MAIN), ("replace", "Replace", RISKY)],
                answered,
            )

        def look() -> tuple[set[str], set[str], set[str]]:
            if entries is None:
                folders = {Path(s).name for s in sources if Path(s).is_dir()}
                links = {Path(s).name for s in sources if Path(s).is_symlink()}
            else:
                folders, links = {e.name for e in entries if e.is_dir}, {e.name for e in entries if e.is_link}
            down = d is Direction.DOWNLOAD
            return (
                files.existing_local(dest, names) if down else files.existing_remote(host, dest, names),
                folders,
                links,
            )

        in_background(look, compared, say)

    def _changed(self, t: Transfer) -> None:
        row = self._rows.get(id(t))
        if row is None:
            if t.state is State.CANCELLED:
                return
            row = self._rows[id(t)] = TransferRow(self._backend, t, self._dismiss)
            self._list.append(row)
            self._reveal.set_reveal_child(True)
        before_done = row.has_css_class("finished")
        row.update()
        if t.state is State.DONE and not before_done:
            row.add_css_class("finished")
            self._finished()
            target = self._ends(t.direction)[1]
            if target.path == str(Path(t.dest)) and not target.loading:
                target.refresh()
            GLib.timeout_add_seconds(6, self._dismiss, row)

    def _dismiss(self, row: TransferRow) -> bool:
        if self._rows.pop(id(row.transfer), None):
            self._backend.queue.forget(row.transfer)
            self._list.remove(row)
            self._reveal.set_reveal_child(bool(self._rows))
        return GLib.SOURCE_REMOVE
