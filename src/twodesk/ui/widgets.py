"""Small shared pieces."""

from __future__ import annotations

import logging
import math
import threading
from collections.abc import Callable
from typing import Any

from gi.repository import Adw, Gdk, GLib, Gtk, Pango

from ..models import LinkState, TwodeskError
from ..proc import TimedOutError
from . import theme

log = logging.getLogger(__name__)


def in_background[T](
    work: Callable[[], T], done: Callable[[T], object] | None = None, failed: Callable[[str], object] | None = None
) -> None:
    """Run `work` on its own thread; report back on the window's thread. A stuck call never blocks another."""

    def deliver(fn: Callable[[Any], object], value: object) -> bool:
        fn(value)
        return GLib.SOURCE_REMOVE

    def body() -> None:
        try:
            value = work()
        except TwodeskError as e:
            message = str(e)
        except TimedOutError:
            message = "The Mac is not answering"
        except Exception:  # shown to the user as well as logged
            log.exception("background work failed")
            message = "Something went wrong"
        else:
            if done:
                GLib.idle_add(deliver, done, value)
            return
        if failed:
            GLib.idle_add(deliver, failed, message)

    threading.Thread(target=body, daemon=True).start()


def label(text: str = "", *css: str, x: float = 0.0, expand: bool = False, ellipsize: bool = False) -> Gtk.Label:
    w = Gtk.Label(label=text, xalign=x, hexpand=expand, css_classes=list(css))
    if ellipsize:
        w.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
    return w


def box(*children: Gtk.Widget, gap: int = 12, vertical: bool = False, **props: Any) -> Gtk.Box:
    o = Gtk.Orientation.VERTICAL if vertical else Gtk.Orientation.HORIZONTAL
    b = Gtk.Box(spacing=gap, orientation=o, **props)
    for c in children:
        b.append(c)
    return b


def margins(w: Gtk.Widget, x: int, top: int, bottom: int | None = None) -> Gtk.Widget:
    w.set_margin_start(x)
    w.set_margin_end(x)
    w.set_margin_top(top)
    w.set_margin_bottom(top if bottom is None else bottom)
    return w


def name(w: Gtk.Widget, text: str) -> None:
    """Tooltip and screen-reader name in one."""
    w.set_tooltip_text(text)
    w.update_property([Gtk.AccessibleProperty.LABEL], [text])


def icon_button(icon: str, tip: str, clicked: Callable[[], object] | None = None) -> Gtk.Button:
    b = Gtk.Button(icon_name=icon, valign=Gtk.Align.CENTER, css_classes=["flat"])
    name(b, tip)
    if clicked:
        b.connect("clicked", lambda _b: clicked())
    return b


def text_button(icon: str, text: str, clicked: Callable[[], object], *css: str) -> Gtk.Button:
    b = Gtk.Button(child=Adw.ButtonContent(icon_name=icon, label=text), css_classes=list(css))
    b.connect("clicked", lambda _b: clicked())
    return b


def ask(
    parent: Gtk.Widget,
    heading: str,
    body: str,
    choices: list[tuple[str, str, Adw.ResponseAppearance]],
    answered: Callable[[str], object],
    extra: Gtk.Widget | None = None,
) -> Adw.AlertDialog:
    """A question with explicit verbs. Escape always means the first, safe choice."""
    d = Adw.AlertDialog(heading=heading, body=body, close_response=choices[0][0], extra_child=extra)
    for key, text, look in choices:
        d.add_response(key, text)
        d.set_response_appearance(key, look)
    d.connect("response", lambda _d, r: answered(r))
    d.present(parent)
    return d


PLAIN = Adw.ResponseAppearance.DEFAULT
MAIN = Adw.ResponseAppearance.SUGGESTED
RISKY = Adw.ResponseAppearance.DESTRUCTIVE

FULL_DISK_STEPS = (
    "On the Mac, open System Settings, General, Sharing. Click the ⓘ next to Remote Login and turn on "
    "“Allow full disk access for remote users”.\n\nThis lets anyone who logs in to the Mac over SSH with your account "
    "read Desktop, Documents and Downloads."
)


def explain_blocked(parent: Gtk.Widget) -> None:
    ask(parent, "macOS is blocking this folder", FULL_DISK_STEPS, [("ok", "OK", PLAIN)], lambda _r: None)


class LinkLine(Gtk.Overlay):
    """The cable between the two machines: lit when linked, open with the reason when not."""

    def __init__(self) -> None:
        super().__init__(hexpand=True)
        self._state, self._lit = LinkState.CHECKING, 0.0
        self._area = Gtk.DrawingArea(content_height=56, hexpand=True, accessible_role=Gtk.AccessibleRole.IMG)
        self._area.set_draw_func(self._draw)
        self._reason = label("", "link-problem")
        self._reason.set_halign(Gtk.Align.CENTER)
        self._reason.set_valign(Gtk.Align.CENTER)
        self._reason.set_visible(False)
        self.set_child(self._area)
        self.add_overlay(self._reason)
        self._anim = Adw.TimedAnimation.new(self._area, 0, 1, 520, Adw.CallbackAnimationTarget.new(self._step))
        Adw.StyleManager.get_default().connect("notify::dark", lambda *_: self._area.queue_draw())

    def show_state(self, state: LinkState, reason: str = "") -> None:
        self._reason.set_text(reason)
        self._reason.set_visible(bool(reason))
        self._area.update_property([Gtk.AccessibleProperty.LABEL], [f"Mac mini: {reason or state.value}"])
        if state is self._state:
            return
        self._state = state
        if state is LinkState.LINKED:
            self.pulse()
        else:
            self._anim.reset()
            self._step(0.0)

    def pulse(self) -> None:
        """Light runs from this laptop to the Mac: on connect, and when a transfer completes."""
        self._anim.reset()
        self._anim.play()

    def _step(self, value: float) -> None:
        self._lit = value
        self._area.queue_draw()

    def _draw(self, area: Gtk.DrawingArea, cr: Any, w: int, h: int) -> None:
        from gi.repository import PangoCairo

        p = theme.palette()
        y = h / 2
        cr.set_line_cap(1)
        cr.set_line_join(1)

        def color(value: str) -> None:
            Gdk.cairo_set_source_rgba(cr, theme.rgba(value))

        def rounded(x: float, top: float, ww: float, hh: float, r: float) -> None:
            cr.new_sub_path()
            for cx, cy, a in (
                (x + ww - r, top + r, -90),
                (x + ww - r, top + hh - r, 0),
                (x + r, top + hh - r, 90),
                (x + r, top + r, 180),
            ):
                cr.arc(cx, cy, r, math.radians(a), math.radians(a + 90))
            cr.close_path()

        def write(text: str, x: float, *, right: bool = False) -> int:
            layout = area.create_pango_layout(text)
            tw, th = layout.get_pixel_size()
            cr.move_to(x - tw if right else x, y - th / 2)
            PangoCairo.show_layout(cr, layout)
            return int(tw)

        color(p.text)
        cr.set_line_width(1.6)
        rounded(5, y - 12, 26, 18, 2.5)  # laptop
        cr.stroke()
        cr.move_to(1, y + 10)
        cr.line_to(35, y + 10)
        cr.stroke()
        rounded(w - 35, y - 6, 34, 15, 4.5)  # Mac mini
        cr.stroke()
        cr.arc(w - 8, y + 4, 1.3, 0, math.tau)
        cr.fill()
        left = 47 + write("This laptop", 47) + 16
        right = w - 47 - write("Mac mini", w - 47, right=True) - 16
        cr.set_line_width(2)
        color(p.line)
        if self._state is LinkState.BROKEN:
            cr.set_dash([2, 7])
        cr.move_to(left, y)
        cr.line_to(right, y)
        cr.stroke()
        cr.set_dash([])
        if self._lit > 0:
            end = left + (right - left) * self._lit
            color(p.accent)
            cr.move_to(left, y)
            cr.line_to(end, y)
            cr.stroke()
        else:
            end = right
            color(p.muted)
        for x in (left, end):
            cr.arc(x, y, 3.5, 0, math.tau)
            cr.fill()
