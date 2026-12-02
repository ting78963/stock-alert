import copy
import unittest

from line_indicator_flex_preview_v1 import (
    ORANGE, RED, GREEN, advantage_lines, enrich_preview, indicator_lines,
)
from line_signal_notifier_v3 import build_flex


def event():
    return {
        "date": "2026-12-02", "stock_id": "2330", "stock_name": "台積電",
        "signal_class": "A", "recognition_time": "10:12:00",
    }


def rich_indicators(hint):
    return {
        "osc": 0.08,
        "osc_delta": 0.02,
        "weekly_kd": "golden_cross",
        "ma_cross_day": 1,
        "strong_buy": True,
        "quality": {
            "status": "EVALUATED",
            "core": hint in ("core", "six_advantage"),
            "six_advantage": hint == "six_advantage",
            "hint": hint,
        },
    }


def texts(node):
    if isinstance(node, dict):
        result = [node["text"]] if node.get("type") == "text" else []
        for key, value in node.items():
            if key != "text":result.extend(texts(value))
        return result
    if isinstance(node, list):
        return [text for child in node for text in texts(child)]
    return []


def walk(node):
    if isinstance(node, dict):
        yield node
        for key, value in node.items():
            if key != "text":yield from walk(value)
    elif isinstance(node, list):
        for child in node:yield from walk(child)


def main_wine_palette(node):
    colors = {
        "#B4232C": "#FFFFFF", "#1F2328": "#FFFFFF",
        "#8A8F98": "#DDB7BE", "#676C75": "#E4C8CD",
        "#ECEDEF": "#A9515E", "#D9A400": "#F4D69B",
        ORANGE: "#F4D69B", RED: "#FFFFFF", GREEN: "#9CE6B5",
    }
    for item in walk(node):
        if item.get("color") in colors:
            item["color"] = colors[item["color"]]
        if item.get("backgroundColor") == "#981B25":
            item["backgroundColor"] = "#FFFFFF"
            for child in item.get("contents", []):
                if child.get("type") == "text":
                    child["color"] = "#801B2B"


def main_reference(base, indicators, wine=False):
    """Reference the 4b29bdd main insertion and semantic wine palette."""
    flex = copy.deepcopy(base)
    body = flex["contents"]["body"]["contents"]
    lines = indicator_lines(indicators)
    advantages = advantage_lines(indicators)
    if lines or advantages:
        target = next(i for i, node in enumerate(body)
                      if node.get("type") == "box"
                      and node.get("backgroundColor") == "#981B25")
        panels = []
        if advantages:
            panels.append({"type": "separator", "color": "#ECEDEF", "margin": "lg"})
            panels.append({"type": "box", "layout": "vertical", "margin": "md",
                           "contents": advantages})
            if lines:
                panels.append({"type": "separator", "color": "#ECEDEF", "margin": "lg"})
        if lines:
            panels.append({"type": "box", "layout": "vertical", "margin": "lg",
                           "contents": lines})
        body[target:target] = panels
    if wine:
        card_body = flex["contents"]["body"]
        card_body["backgroundColor"] = "#801B2B"
        main_wine_palette(card_body)
    return flex


class QualityFlexStyleTests(unittest.TestCase):
    def test_general_signal_matches_main_and_stays_all_white(self):
        base = build_flex(event())
        indicators = rich_indicators(None)
        styled = enrich_preview(base, indicators)
        expected = main_reference(base, indicators)
        self.assertEqual(styled, expected)
        self.assertNotEqual(styled["contents"]["body"].get("backgroundColor"), "#801B2B")
        self.assertIn("🔥 強勢買進訊號 🔥", texts(styled))

    def test_four_core_split_starts_at_original_statistics_section(self):
        base = build_flex(event())
        indicators = rich_indicators("core")
        styled = enrich_preview(base, indicators)
        body = styled["contents"]["body"]
        self.assertEqual(body["backgroundColor"], "#FFFFFF")
        self.assertEqual(len(body["contents"]), 2)
        top, bottom = body["contents"]
        self.assertEqual(top["backgroundColor"], "#801B2B")
        self.assertEqual(bottom["backgroundColor"], "#FFFFFF")

        expected = main_reference(base, indicators)
        expected_body = expected["contents"]["body"]["contents"]
        stats_index = next(i for i, node in enumerate(expected_body)
                           if node.get("type") == "box" and node.get("layout") == "horizontal"
                           and any(child.get("type") == "box" and child.get("contents")
                                   and child["contents"][0].get("text") == "目標漲幅"
                                   for child in node.get("contents", [])))
        expected_top = {"type": "box", "backgroundColor": "#801B2B",
                        "contents": copy.deepcopy(expected_body[:stats_index])}
        main_wine_palette(expected_top)
        self.assertEqual(top["contents"], expected_top["contents"])
        self.assertEqual(bottom["contents"], expected_body[stats_index:])

        expected_texts = (
            "OSC +0.08 ▲（盤中估算）", "週KD✦ 黃金交叉",
            "5、20MA✦ 黃金交叉 Day1", "🔥 強勢買進訊號 🔥",
            "💎 四項優勢", "站上20MA・OSC正值上揚", "週KD多頭上揚・無均線壓力",
        )
        rendered = texts(styled)
        for value in expected_texts:
            self.assertIn(value, rendered)

    def test_six_advantage_matches_main_color_hierarchy_not_uniform_white(self):
        base = build_flex(event())
        indicators = rich_indicators("six_advantage")
        styled = enrich_preview(base, indicators)
        expected = main_reference(base, indicators, wine=True)
        self.assertEqual(styled, expected)
        body = styled["contents"]["body"]
        self.assertEqual(body["backgroundColor"], "#801B2B")
        self.assertGreater(len({n["color"] for n in walk(body)
                                if n.get("type") == "text" and n.get("color")}), 1)
        self.assertIn("#DDB7BE", {n.get("color") for n in walk(body)})
        self.assertIn("#E4C8CD", {n.get("color") for n in walk(body)})
        self.assertIn("#F4D69B", {n.get("color") for n in walk(body)})
        self.assertIn("OSC +0.08 ▲（盤中估算）", texts(styled))
        self.assertIn("週KD✦ 黃金交叉", texts(styled))
        self.assertIn("5、20MA✦ 黃金交叉 Day1", texts(styled))
        self.assertIn("🔥 強勢買進訊號 🔥", texts(styled))

    def test_unknown_quality_keeps_unmodified_main_card(self):
        base = build_flex(event())
        styled = enrich_preview(base, {"quality": {"status": "UNKNOWN"}})
        self.assertEqual(styled, base)


if __name__ == "__main__":
    unittest.main()
