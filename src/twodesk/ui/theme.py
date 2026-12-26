"""Palette and styling. Colors live here only."""

from __future__ import annotations

from dataclasses import dataclass

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gtk


@dataclass(frozen=True, slots=True)
class Palette:
    bg: str
    surface: str
    raised: str
    line: str
    text: str
    muted: str
    accent: str
    on_accent: str
    ok: str
    warn: str


# Warm neutrals and brass, hue 80 in OKLCH. Contrast is checked in tests/test_theme.py.
DARK = Palette(
    "#13110e", "#211f1b", "#2b2824", "#383530", "#fbf9f5", "#aeaaa5", "#cba462", "#13110e", "#5fae78", "#d98a4b"
)
LIGHT = Palette(
    "#fffdfa", "#f6f3ef", "#ece8e2", "#d7d4cf", "#211f1b", "#625e59", "#896100", "#fffdfa", "#2c7044", "#9c4d0c"
)

_CSS = """
window, dialog {{
  --accent-bg-color:{accent}; --accent-fg-color:{on_accent}; --accent-color:{accent};
  --window-bg-color:{bg}; --window-fg-color:{text}; --view-bg-color:{bg}; --view-fg-color:{text};
  --headerbar-bg-color:{bg}; --headerbar-fg-color:{text}; --headerbar-backdrop-color:{bg};
  --dialog-bg-color:{bg}; --dialog-fg-color:{text}; --popover-bg-color:{raised}; --popover-fg-color:{text};
  --card-bg-color:{surface}; --card-fg-color:{text};
}}
.muted {{ color:{muted}; }}
.path {{ font-family:monospace; font-size:0.88em; color:{muted}; }}
.num {{ font-feature-settings:"tnum"; }}
.name {{ font-weight:600; }}
.ok {{ color:{ok}; }}
.warn {{ color:{warn}; }}
.shares {{ background:transparent; }}
.shares > row {{
  padding:0; border-radius:10px; margin-bottom:6px; background:{surface}; transition:background 120ms ease-out;
}}
.shares > row:hover {{ background:{raised}; }}
.files {{ background:transparent; }}
.files > row {{ border-radius:7px; min-height:34px; padding:0 10px; transition:background 120ms ease-out; }}
.files > row:hover {{ background:{surface}; }}
.files > row:selected {{ background:alpha({accent},0.20); color:{text}; }}
.pane.drop {{ box-shadow:inset 0 0 0 2px {accent}; border-radius:10px; }}
.transfers {{ background:transparent; }}
.transfers > row {{ background:{surface}; border-radius:10px; margin-top:6px; padding:0; }}
.transfers progressbar trough, .transfers progressbar progress {{ min-height:4px; border-radius:2px; }}
.term {{ background:{surface}; border-radius:10px; }}
.ended {{ background:{raised}; padding:8px 8px 8px 16px; }}
.link-problem {{ background:{bg}; color:{text}; padding:0 14px; }}
tabbar {{ margin-left:-5px; }}
tabbar .box {{ background:transparent; box-shadow:none; padding:0; }}
"""

_provider = Gtk.CssProvider()


def palette() -> Palette:
    return DARK if Adw.StyleManager.get_default().get_dark() else LIGHT


def css(p: Palette) -> str:
    return _CSS.format(**{f: getattr(p, f) for f in p.__slots__})


def install() -> None:
    manager = Adw.StyleManager.get_default()

    def apply(*_: object) -> None:
        _provider.load_from_string(css(palette()))

    manager.connect("notify::dark", apply)
    apply()
    Gtk.StyleContext.add_provider_for_display(
        Gdk.Display.get_default(), _provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
    )


def rgba(value: str) -> Gdk.RGBA:
    c = Gdk.RGBA()
    c.parse(value)
    return c
