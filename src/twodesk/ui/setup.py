"""First run: choose the Mac, confirm its identity, make sure key login works."""

from __future__ import annotations

import getpass
from collections.abc import Callable

from gi.repository import Adw, Gtk

from .. import ssh, tailnet
from ..models import Host, InvalidError, Problem
from .terminal import make_terminal, spawn
from .widgets import MAIN, PLAIN, ask, box, in_background, label, margins

_HELP = {
    Problem.SSH_REFUSED: "On the Mac, open System Settings, General, Sharing and turn on Remote Login.",
    Problem.MAC_OFFLINE: "Wake the Mac and check that Tailscale is connected there.",
    Problem.TAILSCALE_OFF: "Turn on Tailscale on this laptop.",
    Problem.TAILSCALE_MISSING: "Install Tailscale and sign in first.",
    Problem.HOST_CHANGED: "This happens after reinstalling macOS, or when another computer answers in its place. "
    "If you did not reinstall it, do not connect.",
}


class SetupPage(Gtk.Box):
    def __init__(self, ready: Callable[[Host], object]) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self._ready = ready
        self._devices: list[tailnet.Device] = []
        self._pick = Adw.ComboRow(title="Mac")
        self._user = Adw.EntryRow(title="Account name on the Mac", text=getpass.getuser())
        self._user.connect("entry-activated", lambda _r: self._connect())
        group = Adw.PreferencesGroup()
        group.add(self._pick)
        group.add(self._user)
        self._why = label("", "warn")
        self._why.set_wrap(True)
        self._reveal = Gtk.Revealer(child=self._why)
        self._go = Gtk.Button(label="Connect", css_classes=["suggested-action", "pill"], halign=Gtk.Align.CENTER)
        self._go.connect("clicked", lambda _b: self._connect())
        self._again = Gtk.Button(label="Look again", css_classes=["pill"], halign=Gtk.Align.CENTER, visible=False)
        self._again.connect("clicked", lambda _b: self.look())
        content = box(group, self._reveal, box(self._again, self._go, halign=Gtk.Align.CENTER), vertical=True, gap=18)
        self.append(
            Adw.StatusPage(
                icon_name="computer-symbolic",
                title="Choose your Mac",
                child=Adw.Clamp(child=content, maximum_size=460),
                vexpand=True,
                css_classes=["compact"],
            )
        )
        self.look()

    def look(self) -> None:
        self._busy(True)
        in_background(tailnet.status, self._found, lambda m: self._stop(m))

    def _found(self, net: tailnet.Tailnet) -> None:
        self._devices = [d for d in net.devices if d.os == "macOS"]
        self._pick.set_model(Gtk.StringList.new([d.name for d in self._devices]))
        if net.problem:
            self._stop(f"{net.problem.value}. {_HELP.get(net.problem, '')}", again=True)
        elif not self._devices:
            self._stop(
                "No Mac of yours was found in Tailscale. Install Tailscale on it and sign in with the same account.",
                again=True,
            )
        else:
            self._busy(False)

    def _busy(self, busy: bool) -> None:
        self._go.set_sensitive(not busy and bool(self._devices))
        self._go.set_label("Checking" if busy else "Connect")
        self._again.set_visible(False)
        self._reveal.set_reveal_child(False)

    def _stop(self, message: str, *, again: bool = False) -> None:
        self._busy(False)
        self._again.set_visible(again)
        self._why.set_text(message)
        self._reveal.set_reveal_child(True)

    def _connect(self) -> None:
        if not self._devices:
            return
        d = self._devices[self._pick.get_selected()]
        try:
            host = Host(d.name, d.address, self._user.get_text().strip())
        except InvalidError as e:
            self._stop(str(e))
            return
        self._busy(True)
        in_background(lambda: ssh.check(host), lambda p: self._checked(host, p), self._stop)

    def _checked(self, host: Host, problem: Problem | None) -> None:
        match problem:
            case None:
                self._busy(False)
                self._ready(host)
            case Problem.HOST_UNKNOWN:
                in_background(lambda: ssh.scan(host), lambda r: self._confirm(host, *r), self._stop)
            case Problem.KEY_REJECTED:
                self._busy(False)
                KeyDialog(host, self._connect).present(self)
            case _:
                self._stop(f"{problem.value}. {_HELP.get(problem, '')}".strip())

    def _confirm(self, host: Host, line: str, fingerprint: str) -> None:
        shown = label(fingerprint, "path", x=0.5)
        shown.set_selectable(True)
        shown.set_wrap(True)

        def answered(r: str) -> None:
            if r == "trust":
                in_background(lambda: ssh.trust(line), lambda _r: self._connect(), self._stop)
            else:
                self._busy(False)

        ask(
            self,
            f"Is this your {host.name}?",
            "To be sure, run this on the Mac and compare the code:\nssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub",
            [("no", "Cancel", PLAIN), ("trust", "It matches", MAIN)],
            answered,
            shown,
        )


class KeyDialog(Adw.Dialog):
    """Runs ssh-copy-id in a visible terminal, so the Mac password goes to ssh and never to this app."""

    def __init__(self, host: Host, done: Callable[[], object]) -> None:
        super().__init__(title="Allow this laptop on the Mac", content_width=640, content_height=380)
        view = make_terminal()
        hint = label("Type your Mac password once. It goes directly to the Mac and is not saved.", "muted")
        hint.set_wrap(True)
        bar = Adw.ToolbarView(content=margins(box(hint, view, vertical=True), 20, 8, 20))
        bar.add_top_bar(Adw.HeaderBar())
        self.set_child(bar)

        def ended(_v: object, status: int) -> None:
            if status == 0:
                self.close()
                done()
            else:
                hint.set_text("That did not work. Close this window and try again.")

        view.connect("child-exited", ended)
        spawn(view, ssh.key_setup_argv(host), hint.set_text)
        view.grab_focus()
