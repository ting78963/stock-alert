"""BUY-card preview tests for preserving the three quality palettes."""
import unittest
from copy import deepcopy

from abc_buy_flex import abc_buy_flex
from line_indicator_flex_preview_v1 import enrich_preview


def _has_in_order(haystack, needles):
    pos = 0
    for needle in needles:
        while pos < len(haystack) and haystack[pos] != needle:
            pos += 1
        if pos == len(haystack):
            return False
        pos += 1
    return True


def _all_nodes(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _all_nodes(value)
    elif isinstance(node, list):
        for value in node:
            yield from _all_nodes(value)


class PreviewTests(unittest.TestCase):
    def test_all_buy_signal_classes_preserve_original_card(self):
        for cls in ("P1", "A", "B", "C"):
            with self.subTest(signal_class=cls):
                event = {
                    "date": "2026-10-26", "stock_id": "1301",
                    "stock_name": "台塑", "signal_class": cls,
                    "recognition_time": "09:32:00",
                }
                before_event = deepcopy(event)
                original = abc_buy_flex(event)
                original_snapshot = deepcopy(original)
                enriched = enrich_preview(original, {
                    "osc": 0.4, "osc_delta": 0.2,
                    "weekly_kd": "golden_cross",
                    "ma_cross_day": 1, "strong_buy": True,
                })
                self.assertEqual(event, before_event)
                self.assertEqual(original, original_snapshot)
                self.assertEqual(enriched["altText"], original["altText"])
                old_body = original["contents"]["body"]
                new_body = enriched["contents"]["body"]
                self.assertEqual(new_body.get("backgroundColor"),
                                 old_body.get("backgroundColor"))
                self.assertTrue(_has_in_order(
                    new_body["contents"], old_body["contents"]))
                self.assertTrue(any(
                    "OSC" in str(node.get("text", ""))
                    for node in _all_nodes(new_body)))
                self.assertTrue(any(
                    "強勢辨識" in str(node.get("text", ""))
                    for node in _all_nodes(new_body)))

    def test_four_core_splits_at_statistics_section(self):
        original = abc_buy_flex({
            "stock_id": "1301", "stock_name": "台塑",
            "signal_class": "A", "recognition_time": "09:32:00",
        })
        snapshot = deepcopy(original)
        enriched = enrich_preview(original, {
            "quality": {"status": "EVALUATED", "hint": "core"},
        })
        self.assertEqual(original, snapshot)
        body = enriched["contents"]["body"]
        self.assertEqual(body["backgroundColor"], "#FFFFFF")
        self.assertEqual(len(body["contents"]), 2)
        top, bottom = body["contents"]
        self.assertEqual(top["backgroundColor"], "#801B2B")
        self.assertEqual(bottom["backgroundColor"], "#FFFFFF")
        self.assertTrue(any(
            node.get("type") == "text"
            and str(node.get("text", "")).startswith("歷史回測區間")
            for node in bottom["contents"]))
        self.assertTrue(any(
            node.get("type") == "box" and any(
                child.get("type") == "box"
                and child.get("contents")
                and child["contents"][0].get("text") == "統計基準"
                for child in node.get("contents", []))
            for node in bottom["contents"]))

    def test_six_advantage_uses_full_wine_palette(self):
        original = abc_buy_flex({
            "stock_id": "1301", "stock_name": "台塑",
            "signal_class": "A", "recognition_time": "09:32:00",
        })
        snapshot = deepcopy(original)
        enriched = enrich_preview(original, {
            "quality": {"status": "EVALUATED", "hint": "six_advantage"},
        })
        self.assertEqual(original, snapshot)
        self.assertEqual(enriched["contents"]["body"]["backgroundColor"],
                         "#801B2B")

    def test_unknown_quality_does_not_restyle_or_mutate_card(self):
        original = abc_buy_flex({
            "stock_id": "1301", "signal_class": "A",
            "recognition_time": "09:32:00",
        })
        snapshot = deepcopy(original)
        self.assertEqual(enrich_preview(original, {
            "quality": {"status": "UNKNOWN"},
        }), original)
        self.assertEqual(original, snapshot)

    def test_no_indicators_keeps_original(self):
        event = {
            "stock_id": "1301", "signal_class": "A",
            "recognition_time": "09:32:00",
        }
        original = abc_buy_flex(event)
        self.assertEqual(enrich_preview(original, {}), original)
        self.assertEqual(enrich_preview(original, {
            "osc": None, "strong_buy": False,
        }), original)


if __name__ == "__main__":
    unittest.main()
