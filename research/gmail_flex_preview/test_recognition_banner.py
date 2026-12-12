import ast
from pathlib import Path
from types import SimpleNamespace
import unittest

from line_recognition_banner_v1 import (
    is_recognition_banner_text, recognition_banner, recognition_quote,
)
from .preview import fixtures
from .render import render_html, text_content

class BannerTest(unittest.TestCase):
    def test_all_five_layouts_share_numeric_text(self):
        cards, _ = fixtures()
        for grade, card in cards.items():
            def find(node):
                if is_recognition_banner_text(node):
                    yield node
                for child in node.get("contents", []):
                    if isinstance(child, dict):
                        yield from find(child)
            with self.subTest(grade=grade):
                row, = find(card["contents"]["body"])
                self.assertEqual(list(text_content(row)), ["量化辨識\u2002115.00\u2002│\u2002+5.00%"])
                self.assertEqual(row["align"], "center")
                self.assertTrue(all(z["color"] == "#FFFFFF" for z in row["contents"]))
                html = render_html(card)
                self.assertIn("font-size:14px;font-weight:500;color:#FFFFFF", html)
                self.assertIn("font-size:19px;font-weight:600;color:#FFFFFF", html)

    def test_format_missing_signed_and_non_finite(self):
        for price, gain, expected in [(0, float("inf"), "—\u2002│\u2002—"),
                                    (None,-2.123,"—\u2002│\u2002-2.12%"),
                                    (115,-0.001,"115.00\u2002│\u20020.00%"),
                                    (115,5,"115.00\u2002│\u2002+5.00%")]:
            self.assertTrue(next(text_content(recognition_banner(price,gain,"#981B25"))).endswith(expected))
        self.assertAlmostEqual(recognition_quote(115,100)["recognition_gain_pct"],15)
        self.assertIsNone(recognition_quote(115,0)["recognition_gain_pct"])

    def test_runner_reads_exact_bar_and_does_not_substitute_later_quote(self):
        path = Path(__file__).resolve().parents[2] / "fugle_b_live_runner_v2_p1_final.py"
        tree = ast.parse(path.read_text())
        method = next(x for x in ast.walk(tree) if isinstance(x,ast.FunctionDef) and x.name == "_recognition_quote")
        ns = {"nt":lambda x:x}
        exec(compile(ast.Module(body=[method],type_ignores=[]), str(path), "exec"), ns)
        tick = ns["_recognition_quote"]
        runner = SimpleNamespace(pc=100.0, rows={"09:36:00":{"close":105}, "10:42:00":{"close":115}})
        early = tick(runner,"09:36:00")
        self.assertEqual(early["recognition_price"],105)
        self.assertAlmostEqual(early["recognition_gain_pct"],5)
        self.assertIsNone(tick(runner,"09:37:00")["recognition_price"])
