"""Dropdowns must be drawn the way round the theme is.

WebKitGTK - the Linux window since 1.7.3 - ignores an author background
on a <select> and paints its own, light unless the page says it is dark,
while keeping the theme's text colour. Every dropdown on a dark board came
out as light text on white: blank. `color-scheme` is what tells it, and it
follows the theme through `--scheme`.
"""

import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "hamdash" / "static"


def luminance(hex_colour):
    h = hex_colour.lstrip("#")
    r, g, b = (int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


class TestColourScheme(unittest.TestCase):
    def test_the_stylesheet_takes_the_scheme_from_the_theme(self):
        css = (STATIC / "css" / "app.css").read_text()
        root = re.search(r":root\s*\{(.*?)\}", css, re.S).group(1)
        self.assertIn("--scheme: dark;", root)  # the built-in tokens are dark
        self.assertIn("color-scheme: var(--scheme);", root)

    def test_every_theme_says_which_way_round_it_is(self):
        themes = sorted((STATIC / "themes").glob("*.json"))
        self.assertTrue(themes)
        for f in themes:
            vars_ = json.loads(f.read_text())["vars"]
            light = luminance(vars_["--bg"]) > 0.5
            with self.subTest(theme=f.stem):
                self.assertEqual(vars_.get("--scheme", "dark"),
                                 "light" if light else "dark")

    def test_a_new_theme_does_not_inherit_the_last_ones_scheme(self):
        # Applying a theme sets only what it names, so a dark theme after
        # Daylight kept "--scheme: light" unless the old ones are cleared.
        for name in ("hamdash.js", "app.js"):
            src = (STATIC / "js" / name).read_text()
            fn = re.search(r"function applyTheme\(.*?\n  ?\s*\}\n", src, re.S)
            self.assertIsNotNone(fn, name)
            body = fn.group(0)
            with self.subTest(file=name):
                clear = body.find("removeProperty")
                setp = body.find("setProperty(k, v)")
                self.assertNotEqual(clear, -1)
                self.assertLess(clear, setp)


if __name__ == "__main__":
    unittest.main()
