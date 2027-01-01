import unittest
from historical_test_proxy_v1 import prepare


class ProxyTests(unittest.TestCase):
    def event(self):
        return dict(date="2026-12-10", stock_id="2330", signal_class="A",
                    recognition_time="09:30:00", live_known_time="09:35:00",
                    signal_emitted_at_feed_through="09:35:00")

    def test_future_open_never_used_as_decision_price(self):
        e = self.event()
        tr = {("2026-12-10", "2330", "A"): (dict(trajectory_raw_1m=[
            dict(minute="09:35", open=10), dict(minute="09:36", open=20),
            dict(minute="09:37", open=30)]), "trajectory-hash")}
        signals, proof = prepare([(e, "signal-hash")], tr)
        self.assertIsNone(signals[0]["price_cents"])
        self.assertIsNone(signals[0]["gain_pct"])
        self.assertEqual(proof[0]["next_minute_open"], 30)
        self.assertEqual(proof[0]["execution"], "PRICE_PROXY_ONLY_NO_FILL_EVIDENCE")

    def test_missing_trajectory_does_not_invent_price(self):
        signals, proof = prepare([(self.event(), "hash")], {})
        self.assertEqual(len(signals), 1)
        self.assertEqual(proof[0]["execution"], "UNKNOWN")
        self.assertNotIn("next_minute_open", proof[0])

    def test_duplicate_rejected(self):
        with self.assertRaises(ValueError):
            prepare([(self.event(), "a"), (self.event(), "b")], {})

    def test_inconsistent_clock_rejected(self):
        e = self.event()
        e["live_known_time"] = "09:29:00"
        with self.assertRaises(ValueError):
            prepare([(e, "hash")], {})


if __name__ == "__main__":
    unittest.main()
