"""Drives the real window against the real Mac on an invisible display. See tests/gui.sh.

usage: gui_drive.py SCENARIO OUTPUT_DIR     (TWODESK_TEST_HOST=user@ip)
"""

import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "src"))
WORK = Path(tempfile.mkdtemp(prefix="twodesk-gui-"))
os.environ["XDG_CONFIG_HOME"] = str(WORK / "conf")
os.environ["XDG_STATE_HOME"] = str(WORK / "state")
os.environ["TWODESK_UNIT"] = "twodesk-gui"

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk

from twodesk import __main__ as entry
from twodesk import config as cfg
from twodesk import files, mounts, ssh
from twodesk.models import Host, LinkState, Problem, Share, ShareState
from twodesk.monitor import Snapshot
from twodesk.transfers import Direction as entry_direction
from twodesk.transfers import State

scenario, out = sys.argv[1], Path(sys.argv[2])
user, _, address = os.environ["TWODESK_TEST_HOST"].partition("@")
HOST = Host("mac-mini", address, user)
gaps, results = [0.0], []


def ok(what, passed, extra=""):
    results.append(passed)
    print(f"{'PASS' if passed else 'FAIL'}  {what} {extra}", flush=True)


def shot(win, name):
    if not win.get_mapped():
        return
    paintable = Gtk.WidgetPaintable(widget=win)
    s = Gtk.Snapshot()
    paintable.snapshot(s, win.get_width(), win.get_height())
    win.get_renderer().render_texture(s.to_node(), None).save_to_png(str(out / f"{name}.png"))


def walk(w):
    yield w
    c = w.get_first_child()
    while c:
        yield from walk(c)
        c = c.get_next_sibling()


def find(root, kind, test=lambda _w: True):
    return next((w for w in walk(root) if isinstance(w, kind) and w.get_mapped() and test(w)), None)


def button(root, text):
    def has(b):
        c = b.get_child()
        return text in (b.get_label() or "", b.get_tooltip_text() or "") or (
            isinstance(c, Adw.ButtonContent) and c.get_label() == text
        )

    return find(root, Gtk.Button, has)


def until(test, limit=20):
    end = time.monotonic() + limit
    while time.monotonic() < end:
        if test():
            return True
        yield 0.05
    return False


def pause(seconds):
    yield seconds


def select(pane, *names):
    pane._selection.unselect_all()
    for i in range(pane._store.get_n_items()):
        if pane._store.get_item(i).entry.name in names:
            pane._selection.select_item(i, False)


def mac_temp():
    p = ssh.command(HOST, "/usr/bin/mktemp -d /tmp/twodesk-test.XXXXXX").decode().strip()
    assert p.startswith("/tmp/twodesk-test.")
    return p


def mac_remove(p):
    assert p.startswith("/tmp/twodesk-test.")
    ssh.command(HOST, "IFS= read -r -d '' p; /bin/rm -r -- \"$p\"", p.encode())


def folders(win):
    yield 0.6
    shot(win, "folders-empty")
    mac = mac_temp()
    row = lambda: next(iter(win.folders._rows.values()))
    try:
        button(win, "Add folder").emit("clicked")
        yield 0.5
        dialog = win.get_visible_dialog()
        yield from until(lambda: dialog._pane.ready)
        ok("add dialog lists the Mac home folder", dialog._pane.path == f"/Users/{HOST.user}")
        yield from until(lambda: dialog._add.get_sensitive(), 5)
        shot(win, "folders-add")
        dialog._local, dialog._chosen_local = str(Path.home()), True
        dialog._update()
        yield 0.5
        ok("home folder is refused as a target", not dialog._add.get_sensitive(), dialog._why.get_text())
        shot(win, "folders-add-refused")
        dialog._pane.go(mac)
        yield from until(lambda: dialog._pane.path.endswith(mac), 8)
        dialog._local = str(WORK / "Mapped")
        dialog._update()
        yield from until(lambda: dialog._add.get_sensitive(), 5)
        dialog._add.emit("clicked")
        good = yield from until(lambda: win.folders._rows and row()._view.state is ShareState.CONNECTED)
        ok("mapping connects from the dialog", good)
        (WORK / "Mapped/hi.txt").write_text("hi")
        ok("file written here is on the Mac", [e.name for e in files.list_remote(HOST, mac).entries] == ["hi.txt"])
        yield 0.7
        shot(win, "folders-on")
        group = mounts._systemctl("show", "--property=ControlGroup", "--value", mounts.unit(row().share)).strip()
        link = next(
            p
            for p in Path(f"/sys/fs/cgroup{group}/cgroup.procs").read_text().split()
            if Path(f"/proc/{p}/comm").read_text().strip() == "ssh"
        )
        gaps[0] = 0.0
        os.kill(int(link), signal.SIGSTOP)
        good = yield from until(lambda: row()._view.state is ShareState.RECONNECTING, 15)
        ok("frozen link is noticed", good)
        ok("window stays responsive while the link is frozen", gaps[0] < 0.1, f"longest stall {gaps[0] * 1000:.0f} ms")
        shot(win, "folders-reconnecting")
        os.kill(int(link), signal.SIGCONT)
        ok("and recovers", (yield from until(lambda: row()._view.state is ShareState.CONNECTED, 15)))
        with (WORK / "Mapped/hi.txt").open():
            row()._switch.activate()
            busy = yield from until(lambda: win.get_visible_dialog() is not None, 8)
            ok("switching off while a file is open asks first", busy)
            yield 0.4
            shot(win, "folders-busy")
            win.get_visible_dialog().close()
            yield 0.6
        row()._switch.activate()
        yield from until(lambda: mounts.mounted_at(str(WORK / "Mapped")) is None, 10)
        ok("switch disconnects", (yield from until(lambda: row()._view.state is ShareState.OFF, 8)))
        yield 6
        ok("and stays off", row()._view.state is ShareState.OFF and not row()._switch.get_active())
        # a refused folder says why, again after "off and on", and recovers once the cause is gone
        mapped = WORK / "Mapped"
        mapped.chmod(0o700)
        (mapped / "stray.txt").write_text("x")
        for attempt in ("first", "second"):
            row()._switch.activate()
            refused = yield from until(
                lambda: row()._view.state is ShareState.ATTENTION and row()._detail.get_text(), 12
            )
            ok(f"refused folder is explained, {attempt} time", refused, row()._detail.get_text())
            shot(win, "folders-refused")
            row()._switch.activate()
            ok(
                "and can be switched off",
                (yield from until(lambda: row()._view.state is ShareState.OFF and row()._switch.get_sensitive(), 12)),
            )
        (mapped / "stray.txt").unlink()
        row()._switch.activate()
        ok(
            "connects once the folder is empty",
            (yield from until(lambda: row()._view.state is ShareState.CONNECTED, 15)),
        )
        row()._remove()
        ok("remove empties the list", (yield from until(lambda: not win.folders._rows, 10)))
        ok("the freed folder is writable again", (WORK / "Mapped").stat().st_mode & 0o700 == 0o700)
    finally:
        for s in win.backend.config.shares:
            mounts.disconnect(s, force=True)
        mac_remove(mac)
        mounts.unit_file().unlink(missing_ok=True)
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)


def transfer(win):
    mac = mac_temp()
    here = WORK / "here"
    here.mkdir()
    (here / "clip[1].bin").write_bytes(os.urandom(5_000_000))
    (here / "notes.md").write_text("one")
    (here / "sub").mkdir()
    (here / "sub/in.txt").write_text("in")
    (here / ".secret").write_text("x")
    f = win.files
    try:
        win.pages.set_visible_child_name("files")
        ok("both sides load", (yield from until(lambda: f.here.ready and f.mac.ready)))
        yield 0.5
        shot(win, "files-home")
        f.here.go(str(here))
        f.mac.go(mac)
        yield from until(lambda: f.here.path == str(here) and f.mac.path.endswith(mac), 8)
        ok("nothing selected: both buttons off", not any(b.get_sensitive() for b in f._buttons.values()))
        ok(
            "hidden files are hidden",
            ".secret" not in {f.here._store.get_item(i).entry.name for i in range(f.here._store.get_n_items())},
        )
        select(f.here, "clip[1].bin", "notes.md", "sub")
        button(win, "Upload").emit("clicked")
        yield from until(lambda: any(0 < t.fraction < 1 for t in win.backend.queue.items), 15)
        yield 0.3
        shot(win, "files-uploading")
        t = win.backend.queue.items[0]
        ok("upload completes", (yield from until(lambda: t.state is State.DONE, 45)), t.error)
        ok("Mac side refreshes by itself", (yield from until(lambda: f.mac._store.get_n_items() == 3, 8)))
        yield 0.4
        shot(win, "files-done")
        (here / "notes.md").write_text("two!")
        select(f.here, "notes.md")
        button(win, "Upload").emit("clicked")
        ok("existing file: asks", (yield from until(lambda: win.get_visible_dialog() is not None, 8)))
        yield 0.4
        shot(win, "files-replace")
        before = len(win.backend.queue.items)
        button(win.get_visible_dialog(), "Keep existing").emit("clicked")
        yield 1.5
        ok("keep existing with nothing left to copy starts no transfer", len(win.backend.queue.items) <= before)
        size = next(e.size for e in files.list_remote(HOST, mac).entries if e.name == "notes.md")
        ok("keep existing leaves the Mac file alone", size == 3)
        n = len(win.backend.queue.items)
        f._start(entry_direction.UPLOAD, (str(here / "notes.md"), str(here / "sub/notes.md")), f.mac, None)
        yield 0.6
        ok("two files with one name are refused", len(win.backend.queue.items) == n)
        f.mac.go(f"/Users/{HOST.user}/Documents")
        yield from until(lambda: not f.mac.ready, 8)
        yield 0.4
        ok(
            "blocked folder is explained",
            f.mac._message.get_text() == str(files.BlockedError()),
            f.mac._message.get_text(),
        )
        shot(win, "files-blocked")
        win.backend.set_host(Host("other", "100.64.0.9", "someone"))
        ok(
            "another Mac never shows the previous one's folders",
            not f.mac.ready and f.mac.path == "" and f.mac._store.get_n_items() == 0,
        )
        ok("and nothing can be copied until it answers", not any(b.get_sensitive() for b in f._buttons.values()))
    finally:
        mac_remove(mac)


def terminal(win):
    win.pages.set_visible_child_name("terminal")
    yield 0.2
    s = win.terminal.current()
    text = lambda v: v.get_text_format(1)
    ok("opening the tab starts a shell", s is not None and s.alive)
    yield 2
    s.view.feed_child(b"sw_vers; echo ds_$((40+2))\r")
    ok("commands run on macOS", (yield from until(lambda: "ds_42" in text(s.view) and "macOS" in text(s.view), 10)))
    win.terminal.new("/Library/Application Support")
    yield 1.8
    two = win.terminal.current()
    two.view.feed_child(b"pwd\r")
    ok("a tab opens in its folder", (yield from until(lambda: "/Library/Application Support" in text(two.view), 8)))
    button(win, "Copy command").emit("clicked")
    got = []
    win.get_clipboard().read_text_async(None, lambda c, r: got.append(c.read_text_finish(r)))
    yield from until(lambda: got, 5)
    ok(
        "copy button gives the command for that folder",
        got and got[0] == ssh.copy_command(HOST, two.path),
        got[0] if got else "",
    )
    yield 0.3
    shot(win, "terminal")
    # only the terminals use -tt; the app's own short status checks are ssh processes too
    found = subprocess.run(
        ["pgrep", "-P", str(os.getpid()), "-f", "^ssh -tt .*Application Support"], capture_output=True, text=True
    )
    os.kill(int(found.stdout.split()[0]), signal.SIGKILL)
    yield from until(lambda: not two.alive, 5)
    print("      after kill:", two._why.get_text(), "| tabs:", win.terminal._tabs.get_n_pages())
    ok(
        "a killed connection keeps the tab and offers Reconnect",
        two._ended.get_reveal_child() and win.terminal._tabs.get_n_pages() == 2,
    )
    yield 0.5
    shot(win, "terminal-lost")
    two.start()
    yield 2
    two.view.feed_child(b"echo again_$((1+1))\r")
    ok("reconnect works", (yield from until(lambda: "again_2" in text(two.view), 8)))
    two.view.feed_child(b"exit\r")
    ok("exit closes the tab", (yield from until(lambda: win.terminal._tabs.get_n_pages() == 1, 8)))
    win.close()
    yield 0.6
    ok("closing with a running terminal asks first", win.get_visible_dialog() is not None)
    shot(win, "terminal-close")
    dialog = win.get_visible_dialog()
    button(dialog, "Close").emit("clicked")
    yield from until(lambda: False, 12)  # the app ends here by itself; main() checks that it did


def states(win):
    yield 0.8
    win.backend.monitor.close()
    shares = [
        Share(f"{i:012x}", f"/Users/{HOST.user}/Works/{n}", f"{Path.home()}/Mac/{n}", i == 1)
        for i, n in enumerate(("Projects", "Photos", "Private", "Archive"))
    ]
    from twodesk.monitor import ShareView

    win.backend.config = cfg.Config(HOST, tuple(shares))
    win.folders._rebuild()
    looks = (
        ShareView(ShareState.CONNECTED),
        ShareView(ShareState.RECONNECTING),
        ShareView(ShareState.ATTENTION, str(files.BlockedError())),
        ShareView(ShareState.OFF),
    )
    views = {s.id: v for s, v in zip(shares, looks, strict=True)}
    win.backend._snapshot(Snapshot(LinkState.LINKED, None, views))
    yield 1
    shot(win, "states-linked")
    win.backend._snapshot(Snapshot(LinkState.BROKEN, Problem.MAC_OFFLINE, views))
    yield 0.6
    shot(win, "states-offline")
    ok("reason is shown on the link", win.link._reason.get_text() == Problem.MAC_OFFLINE.value)
    unnamed = [
        type(w).__name__
        for w in walk(win)
        if isinstance(w, Gtk.Button | Gtk.MenuButton)
        and w.get_mapped()
        and not (
            w.get_tooltip_text()
            or getattr(w, "get_label", lambda: "")()
            or isinstance(w.get_child(), Adw.ButtonContent)
        )
        and not isinstance(w.get_parent(), Gtk.MenuButton)
        and "WindowControls" not in type(w.get_parent()).__name__
        and "ViewSwitcherButton" not in type(w).__name__
    ]
    ok("every icon button has a name", not unnamed, str(unnamed))
    win.set_default_size(820, 480)
    yield 0.6
    shot(win, "states-small")
    ok("fits the smallest size", win.get_width() <= 830, str(win.get_width()))
    win.set_default_size(1120, 700)
    win._choose_mac()
    yield 1.5
    shot(win, "setup")
    page = win._setup.get_child()
    ok("setup finds the Mac", [d.name for d in page._devices] == ["mac-mini"])
    page._connect()
    ok(
        "setup accepts a working key without questions",
        (yield from until(lambda: win._body.get_visible_child_name() == "main", 10)),
    )


def main():
    if scenario != "none":
        cfg.save(cfg.Config(HOST))
    Adw.init()
    dark = os.environ.get("THEME", "dark") == "dark"
    Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_DARK if dark else Adw.ColorScheme.FORCE_LIGHT)
    app = Adw.Application(application_id=None)
    beat = [time.monotonic()]

    def pulse():
        now = time.monotonic()
        gaps[0] = max(gaps[0], now - beat[0] - 0.02)
        beat[0] = now
        return True

    def begin(a):
        entry.activate(a)
        win = a.get_active_window()
        steps = globals()[scenario](win)
        GLib.timeout_add(20, pulse)

        def step():
            try:
                delay = next(steps)
            except StopIteration:
                a.quit()
            except Exception:
                traceback.print_exc()
                results.append(False)
                shot(win, f"{scenario}-error")
                a.quit()
            else:
                GLib.timeout_add(int(delay * 1000), step)
            return False

        GLib.timeout_add(700, step)

    app.connect("activate", begin)
    windows = []
    app.connect("window-added", lambda _a, w: windows.append(w))
    started = time.monotonic()
    app.run([])
    if scenario == "terminal":
        ok("the app then really closes", windows[0]._gone, f"after {time.monotonic() - started:.0f}s in total")
    if not any(m.path.startswith(str(WORK)) for m in mounts.mount_table()):  # never delete through a mount
        shutil.rmtree(WORK, ignore_errors=True)
    print(f"{scenario}: {sum(results)}/{len(results)} passed", flush=True)
    os._exit(0 if all(results) and results else 1)


main()
