"""Contrast of every text and mark color, in both themes (WCAG 2.2 AA)."""

import pytest

gi = pytest.importorskip("gi")
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from twodesk.ui import theme


def luminance(c):
    v = [int(c[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    r, g, b = (x / 12.92 if x <= 0.04045 else ((x + 0.055) / 1.055) ** 2.4 for x in v)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a, b):
    hi, lo = sorted((luminance(a), luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


@pytest.mark.parametrize("p", [theme.DARK, theme.LIGHT], ids=["dark", "light"])
def test_contrast(p):
    for back in (p.bg, p.surface, p.raised):
        for text in (p.text, p.muted, p.warn):
            assert contrast(text, back) >= 4.5, (text, back)
        assert contrast(p.ok, back) >= 3, (p.ok, back)
    assert contrast(p.ok, p.surface) >= 4.5  # the word "Done"
    assert contrast(p.on_accent, p.accent) >= 4.5
    assert contrast(p.accent, p.bg) >= 3


def test_css_has_no_unfilled_placeholders():
    text = theme.css(theme.DARK)
    assert "{{" not in text and "{bg}" not in text
