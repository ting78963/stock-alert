import unittest

from line_indicator_flex_preview_v1 import enrich_preview
from line_signal_notifier_v3 import build_flex


def event():
    return {
        "date": "2026-12-02", "stock_id": "2330", "stock_name": "台積電",
        "signal_class": "A", "recognition_time": "10:12:00",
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


class QualityFlexStyleTests(unittest.TestCase):
    def test_general_signal_remains_all_white(self):
        base = build_flex(event())
        styled = enrich_preview(base, {"quality": {"status": "EVALUATED", "core": False,
                                                    "six_advantage": False}})
        self.assertEqual(styled["contents"]["body"]["backgroundColor"], "#FFFFFF")
        self.assertEqual(texts(base), texts(styled))

    def test_four_core_uses_wine_upper_half_and_white_lower_half(self):
        base = build_flex(event())
        styled = enrich_preview(base, {"quality": {"status": "EVALUATED", "core": True,
                                                    "six_advantage": False, "hint": "core"}})
        body = styled["contents"]["body"]
        self.assertEqual(body["backgroundColor"], "#FFFFFF")
        top, bottom = body["contents"]
        self.assertEqual(top["backgroundColor"], "#801B2B")
        self.assertEqual(bottom["backgroundColor"], "#FFFFFF")
        self.assertEqual(texts(base), [x for x in texts(styled)
                                       if x not in ("⭐ 四項核心符合",)])
        self.assertIn("⭐ 四項核心符合", texts(styled))

    def test_six_advantage_uses_full_wine_background(self):
        base = build_flex(event())
        styled = enrich_preview(base, {"quality": {"status": "EVALUATED", "core": True,
                                                    "six_advantage": True,
                                                    "hint": "six_advantage"}})
        body = styled["contents"]["body"]
        self.assertEqual(body["backgroundColor"], "#801B2B")
        self.assertEqual(texts(base), [x for x in texts(styled)
                                       if x not in ("💎 六項優勢符合",)])
        self.assertIn("💎 六項優勢符合", texts(styled))
        self.assertTrue(all(node.get("color") == "#FFFFFF"
                            for node in _walk(body) if node.get("type") == "text"))

    def test_unknown_quality_keeps_general_white_card(self):
        styled = enrich_preview(build_flex(event()), {"quality": {"status": "UNKNOWN",
                                                                   "core": False,
                                                                   "six_advantage": False}})
        self.assertEqual(styled["contents"]["body"]["backgroundColor"], "#FFFFFF")


def _walk(node):
    if isinstance(node, dict):
        yield node
        for key, value in node.items():
            if key != "text":yield from _walk(value)
    elif isinstance(node, list):
        for child in node:
            yield from _walk(child)


if __name__ == "__main__":
    unittest.main()
