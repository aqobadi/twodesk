"""Folders tab: every mapping with one switch."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from gi.repository import Adw, Gio, GLib, Gtk

from .. import files, mounts, proc
from ..config import new_id
from ..models import InvalidError, Share, ShareState, TwodeskError, tilde
from ..monitor import ShareView, Snapshot
from .backend import Backend
from .pane import Pane, shown
from .widgets import (
    PLAIN,
    RISKY,
    ask,
    box,
    explain_blocked,
    icon_button,
    in_background,
    label,
    margins,
    name,
    text_button,
)

_LOOK = {
    ShareState.OFF: ("○", "muted"),
    ShareState.CONNECTING: ("○", "warn"),
    ShareState.CONNECTED: ("●", "ok"),
    ShareState.RECONNECTING: ("●", "warn"),
    ShareState.ATTENTION: ("▲", "warn"),
}


class ShareRow(Gtk.ListBoxRow):
    def __init__(self, page: FoldersPage, share: Share) -> None:
        super().__init__(activatable=False, selectable=False)
        self.share, self._page, self._backend = share, page, page.backend
        self._view = ShareView(ShareState.OFF)
        self._busy = False  # a change is being carried out; anything the monitor saw meanwhile is old
        self._from = 0  # first look of the monitor that counts

        self._dot, self._word = label(), label()
        status = box(self._dot, self._word, gap=7, width_request=132)
        self._detail = label("", "warn")
        self._detail.set_visible(False)
        self._detail.set_wrap(True)
        mac = tilde(share.remote, page.mac_home(share))
        here = tilde(share.local, self._backend.home)
        paths = box(
            label(shown(here), "path", ellipsize=True),
            Gtk.Image(icon_name="go-previous-symbolic", pixel_size=12, css_classes=["muted"]),
            label(shown(mac), "path", ellipsize=True),
            gap=8,
        )
        if share.read_only:
            paths.append(label("Read-only", "muted"))
        text = box(
            label(shown(share.name), "name", ellipsize=True),
            paths,
            self._detail,
            vertical=True,
            gap=3,
            hexpand=True,
            valign=Gtk.Align.CENTER,
        )
        self._fix = Gtk.Button(label="How to fix", valign=Gtk.Align.CENTER, visible=False)
        self._fix.connect("clicked", lambda _b: explain_blocked(self))
        self._open = icon_button("folder-open-symbolic", f"Open {shown(share.name)}", self._open_folder)
        self._switch = Gtk.Switch(valign=Gtk.Align.CENTER)
        name(self._switch, f"Connect {shown(share.name)}")
        self._flip = self._switch.connect("state-set", self._flipped)
        more = Gtk.MenuButton(
            icon_name="view-more-symbolic", valign=Gtk.Align.CENTER, css_classes=["flat"], menu_model=self._menu()
        )
        name(more, "More")
        icon = Gtk.Image(icon_name="folder-remote-symbolic", pixel_size=20, css_classes=["muted"])
        self.set_child(margins(box(icon, text, self._fix, status, self._open, more, self._switch, gap=14), 18, 13))
        self.show_view(self._view)

    def _menu(self) -> Gio.Menu:
        actions, menu = Gio.SimpleActionGroup(), Gio.Menu()
        for key, text, fn in (
            ("terminal", "Open terminal here", lambda: self._page.open_terminal(self.share.remote)),
            ("remove", "Remove", self._remove),
        ):
            a = Gio.SimpleAction.new(key, None)
            a.connect("activate", lambda _a, _p, f=fn: f())
            actions.add_action(a)
            menu.append(text, f"row.{key}")
        self.insert_action_group("row", actions)
        return menu

    def show_seen(self, view: ShareView, serial: int) -> None:
        """What the monitor saw. Looks that began before the last change was finished are ignored."""
        if not self._busy and serial >= self._from:
            self.show_view(view)

    def show_view(self, view: ShareView) -> None:
        self._view = view
        dot, css = _LOOK[view.state]
        self._dot.set_text(dot)
        self._dot.set_css_classes([css])
        self._word.set_text(view.state.value)
        self._word.set_css_classes(["muted"] if view.state is ShareState.OFF else [])
        self._detail.set_text(view.detail)
        self._detail.set_visible(bool(view.detail))
        self._fix.set_visible(view.detail == str(files.BlockedError()))
        self._open.set_sensitive(view.state is ShareState.CONNECTED)
        on = view.state is not ShareState.OFF
        self._switch.handler_block(self._flip)
        self._switch.set_active(on)
        self._switch.set_state(on)
        self._switch.handler_unblock(self._flip)

    def _begin(self) -> None:
        self._busy = True
        self._switch.set_sensitive(False)

    def _settle(self) -> None:
        """The change is finished, well or badly: from here on only what the monitor sees next is true."""
        self._busy = False
        self._switch.set_sensitive(True)
        self._from = self._backend.monitor.wake()

    def _flipped(self, _s: Gtk.Switch, on: bool) -> bool:
        if on:
            self.turn_on()
        else:
            self._turn_off()
        return True

    def turn_on(self) -> None:
        self.show_view(ShareView(ShareState.CONNECTING))
        self._begin()

        def failed(message: str) -> None:
            self.show_view(ShareView(ShareState.OFF))
            self._settle()
            self._page.toast(message)

        self._backend.connect(self.share, self._settle, failed)

    def _turn_off(self, *, force: bool = False) -> None:
        before = self._view
        self.show_view(ShareView(ShareState.OFF))
        self._begin()

        def failed(message: str) -> None:
            self.show_view(before)
            self._settle()
            if message == str(mounts.BusyError()):
                ask(
                    self,
                    f"{shown(self.share.name)} is in use",
                    "A program still has files open here. Unsaved changes may be lost.",
                    [("keep", "Keep connected", PLAIN), ("off", "Disconnect anyway", RISKY)],
                    lambda r: self._turn_off(force=True) if r == "off" else None,
                )
            else:
                self._page.toast(message)

        self._backend.disconnect(self.share, force=force, done=self._settle, failed=failed)

    def _open_folder(self) -> None:
        # `gio open` in its own process: resolving the handler reads the folder, which may be on a dead link
        uri = GLib.filename_to_uri(self.share.local, None)
        in_background(lambda: proc.run(["gio", "open", uri], timeout=15), None, self._page.toast)

    def _remove(self) -> None:
        if self._busy:
            return
        was_on = self._view.state is not ShareState.OFF
        self._begin()

        def failed(message: str) -> None:
            self._settle()
            self._page.toast(message)

        self._backend.remove_share(self.share, lambda: self._page.removed(self.share, was_on), failed)


class FoldersPage(Gtk.Box):
    def __init__(self, backend: Backend, open_terminal: Callable[[str], object], toaster: Adw.ToastOverlay) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.backend, self.open_terminal, self._toaster = backend, open_terminal, toaster
        self._rows: dict[str, ShareRow] = {}
        self._count = label("", "muted", "num", expand=True)
        top = box(self._count, text_button("list-add-symbolic", "Add folder", self.add_folder, "suggested-action"))
        self._list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, css_classes=["shares"])
        self._list.update_property([Gtk.AccessibleProperty.LABEL], ["Mapped folders"])
        filled = box(
            top,
            Gtk.ScrolledWindow(child=self._list, vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER),
            vertical=True,
            gap=16,
        )
        empty = Adw.StatusPage(
            icon_name="folder-remote-symbolic",
            title="No folders yet",
            child=box(
                text_button("list-add-symbolic", "Add folder", self.add_folder, "suggested-action", "pill"),
                halign=Gtk.Align.CENTER,
            ),
        )
        self._stack = Gtk.Stack(
            transition_type=Gtk.StackTransitionType.CROSSFADE, transition_duration=200, vexpand=True
        )
        self._stack.add_named(filled, "filled")
        self._stack.add_named(empty, "empty")
        self.append(self._stack)
        backend.on_config.append(self._rebuild)
        backend.on_snapshot.append(self._show)
        self._rebuild()

    @staticmethod
    def mac_home(share: Share) -> str:
        """`/Users/<name>` of the folder, for a short display."""
        parts = share.remote.split("/")
        return "/".join(parts[:3]) if parts[1:2] == ["Users"] and len(parts) > 2 else "/"

    def _rebuild(self) -> None:
        wanted = {s.id: s for s in self.backend.config.shares}
        for gone in set(self._rows) - set(wanted):
            self._list.remove(self._rows.pop(gone))
        for share_id, share in wanted.items():
            if share_id not in self._rows:
                self._rows[share_id] = ShareRow(self, share)
                self._list.append(self._rows[share_id])
        self._stack.set_visible_child_name("filled" if wanted else "empty")
        self._show(self.backend.snapshot)

    def _show(self, snap: Snapshot) -> None:
        for share_id, row in self._rows.items():
            if share_id in snap.shares:
                row.show_seen(snap.shares[share_id], snap.serial)
        on = sum(1 for i, v in snap.shares.items() if i in self._rows and v.state is ShareState.CONNECTED)
        self._count.set_text(f"{on} of {len(self._rows)} connected")

    def toast(self, message: str) -> None:
        self._toaster.add_toast(Adw.Toast(title=GLib.markup_escape_text(message)))

    def add_folder(self) -> None:
        AddDialog(self.backend, self.added).present(self)

    def added(self, share: Share) -> None:
        self.backend.add_share(share)
        self._rows[share.id].turn_on()

    def removed(self, share: Share, was_on: bool) -> None:
        def undo(_t: Adw.Toast) -> None:
            try:
                self.backend.add_share(share)
            except InvalidError as e:
                self.toast(str(e))
                return
            if was_on:
                self._rows[share.id].turn_on()

        t = Adw.Toast(title=GLib.markup_escape_text(f"{shown(share.name)} removed"), button_label="Undo", timeout=8)
        t.connect("button-clicked", undo)
        self._toaster.add_toast(t)


class AddDialog(Adw.Dialog):
    """Pick the Mac folder, confirm where it appears here."""

    def __init__(self, backend: Backend, added: Callable[[Share], object]) -> None:
        super().__init__(title="Add folder", content_width=620, content_height=600)
        self._backend, self._added = backend, added
        self._local, self._chosen_local, self._turn = "", False, 0
        self._pane = Pane(backend, remote=True, title="Mac mini", folders_only=True)
        self._pane.on_change = self._update
        self._add = Gtk.Button(label="Add", css_classes=["suggested-action"], sensitive=False)
        self._add.connect("clicked", lambda _b: self._finish())
        cancel = Gtk.Button(label="Cancel")
        cancel.connect("clicked", lambda _b: self.close())
        head = Adw.HeaderBar(show_end_title_buttons=False, show_start_title_buttons=False)
        head.pack_start(cancel)
        head.pack_end(self._add)
        self._mac_row = Adw.ActionRow(title="Mac folder", css_classes=["property"], subtitle_lines=1)
        self._here_row = Adw.ActionRow(title="Folder on this laptop", css_classes=["property"], subtitle_lines=1)
        change = Gtk.Button(label="Change", valign=Gtk.Align.CENTER)
        change.connect("clicked", lambda _b: self._choose_local())
        self._here_row.add_suffix(change)
        self._read_only = Adw.SwitchRow(title="Read-only")
        group = Adw.PreferencesGroup()
        for r in (self._mac_row, self._here_row, self._read_only):
            group.add(r)
        self._why = label("", "warn")
        self._why.set_wrap(True)
        self._reveal = Gtk.Revealer(child=self._why, transition_type=Gtk.RevealerTransitionType.SLIDE_DOWN)
        body = margins(box(self._pane, group, self._reveal, vertical=True, gap=14), 20, 8, 20)
        view = Adw.ToolbarView(content=body)
        view.add_top_bar(head)
        self.set_child(view)
        self._pane.go(None)

    @property
    def _remote(self) -> str:
        """The highlighted folder, or the one being shown."""
        paths = self._pane.selected_paths()
        return paths[0] if paths else self._pane.path

    def _update(self) -> None:
        if not self._pane.ready:
            self._add.set_sensitive(False)
            self._mac_row.set_subtitle("")
            return
        remote = self._remote
        self._mac_row.set_subtitle(GLib.markup_escape_text(shown(remote)))
        if not self._chosen_local:
            taken = {s.local for s in self._backend.config.shares}
            base = f"{self._backend.home}/Mac/{Path(remote).name or 'Disk'}"
            options = (base, *(f"{base} {i}" for i in range(2, 100)))
            self._local = next(o for o in options if o not in taken)
        self._here_row.set_subtitle(GLib.markup_escape_text(shown(tilde(self._local, self._backend.home))))
        self._check(self._local)

    def _check(self, local: str) -> None:
        self._turn += 1
        turn, config = self._turn, self._backend.config
        self._add.set_sensitive(False)

        def result(reason: str) -> None:
            if turn == self._turn:
                self._add.set_sensitive(not reason)
                if reason:
                    self._why.set_text(reason)
                self._reveal.set_reveal_child(bool(reason))

        in_background(lambda: mounts.check_local(local, config), lambda _real: result(""), result)

    def _choose_local(self) -> None:
        def chosen(d: Gtk.FileDialog, res: Gio.AsyncResult) -> None:
            try:
                folder = d.select_folder_finish(res)
            except GLib.Error:
                return  # dismissed
            if folder.get_path():
                self._local, self._chosen_local = folder.get_path(), True
                self._update()

        dialog = Gtk.FileDialog(
            title="Choose an empty folder", initial_folder=Gio.File.new_for_path(self._backend.home)
        )
        dialog.select_folder(self.get_root(), None, chosen)

    def _finish(self) -> None:
        self._add.set_sensitive(False)
        host = self._backend.host
        remote, local, ro, config = self._remote, self._local, self._read_only.get_active(), self._backend.config

        def done(real: str) -> None:
            try:
                self._added(Share(new_id(), remote, real, ro))
            except TwodeskError as e:
                failed(str(e))
                return
            self.close()

        def failed(message: str) -> None:
            self._why.set_text(message)
            self._reveal.set_reveal_child(True)

        def check() -> str:
            files.check_remote(host, remote)  # a blocked folder would connect and just look empty
            return mounts.check_local(local, config)

        in_background(check, done, failed)
