import copy
import unittest
from money_flow_dual_replay_v1 import (
    build_commitment, digest, PointInTime, replay_views, signal_age, verify_commitment,
)

DAY = "2026-12-22"
H = "a" * 64
T = DAY + "T09:10:00+08:00"


def row(ident="s", event="09:00:00", available="09:01:00", **kwargs):
    return dict(id=ident, event_time=DAY+"T"+event+"+08:00",
                available_at=DAY+"T"+available+"+08:00",
                kind="tick", source_evidence="fixture", payload={"price": 100}, **kwargs)


def seal():
    return build_commitment(
        trade_day=DAY, locked_at=DAY+"T08:40:00+08:00", engine_sha256=H, seed=42,
        common_rules={"fixture": True},
        accounts={"DOTA": {"strategy": {"x": 1}, "knowledge": []},
                  "DOTB": {"strategy": {"x": 2}, "knowledge": []}},
        prior_manifest=[],
    )


def views(rows, times=(T,), s=None):
    s = s or seal()
    return list(replay_views(s, rows, times, engine_sha256=H, expected_sha256=s["sha256"]))


class FoundationTests(unittest.TestCase):
    def test_late_data_cannot_change_previous_views(self):
        self.assertEqual(views([row()]), views([row(), row("late", available="09:11:00")]))

    def test_equal_available_at_is_excluded(self):
        self.assertEqual(views([row(available="09:10:00")])[0]["observations"], [])

    def test_d0_daily_ohlc_not_visible_even_with_bad_timestamp(self):
        daily = row()
        daily["kind"] = "daily_ohlc"
        self.assertEqual(views([daily])[0]["observations"], [])

    def test_unknown_quarantined(self):
        unknown = row()
        unknown["available_at"] = "UNKNOWN"
        data = PointInTime([unknown])
        self.assertEqual(data.unknown_ids(), ("s",))
        self.assertEqual(data.before(T), [])

    def test_missing_signal_times_quarantined(self):
        signal = row()
        signal["kind"] = "signal"
        self.assertEqual(PointInTime([signal]).unknown_ids(), ("s",))

    def test_signal_only_visible_after_received(self):
        s = row(available="09:11:00")
        s.update(kind="signal", signal_at=s["event_time"],
                 published_at=DAY+"T09:00:05+08:00", received_at=s["available_at"])
        self.assertEqual(views([s])[0]["observations"], [])

    def test_duplicate_identical_and_conflict(self):
        self.assertEqual(views([row(), row()]), views([row()]))
        modified = row()
        modified["payload"]["price"] = 999
        with self.assertRaises(ValueError):
            views([row(), modified])

    def test_unknown_and_known_conflict(self):
        a = row()
        a["available_at"] = None
        for rows in ([a, row()], [row(), a]):
            with self.assertRaises(ValueError):
                PointInTime(rows)

    def test_seal_tamper_and_engine_mismatch(self):
        s = seal()
        original = s["sha256"]
        s["body"]["seed"] = 43
        with self.assertRaises(ValueError):
            verify_commitment(s, engine_sha256=H, expected_sha256=original)
        s["sha256"] = digest(s["body"])
        with self.assertRaises(ValueError):
            verify_commitment(s, engine_sha256=H, expected_sha256=original)
        with self.assertRaises(ValueError):
            verify_commitment(seal(), engine_sha256="b"*64, expected_sha256=seal()["sha256"])

    def test_late_lock_and_knowledge(self):
        b = seal()["body"]
        kwargs = {k:v for k,v in b.items() if k != "version"}
        kwargs["locked_at"] = DAY+"T09:00:00+08:00"
        with self.assertRaises(ValueError):
            build_commitment(**kwargs)
        kwargs["locked_at"] = b["locked_at"]
        kwargs["accounts"]["DOTA"]["knowledge"] = [{
            "id":"test", "status":"validated", "data_cutoff":DAY+"T08:00:00+08:00",
            "available_at":DAY+"T09:00:00+08:00",
        }]
        with self.assertRaises(ValueError):
            build_commitment(**kwargs)

    def test_same_input_same_hash_and_order(self):
        rows = [row("b"), row("a")]
        self.assertEqual(views(rows), views(list(reversed(rows))))
        self.assertEqual(seal(), seal())

    def test_account_and_observation_isolation(self):
        out = views([row()])
        out[0]["account_policy"]["strategy"]["x"] = 999
        out[0]["observations"][0]["payload"]["price"] = 0
        self.assertEqual(out[1]["account_policy"]["strategy"]["x"], 2)
        self.assertEqual(out[1]["observations"][0]["payload"]["price"], 100)
        self.assertEqual(views([row()])[0]["account_policy"]["strategy"]["x"], 1)

    def test_age_uses_original_signal_and_trading_calendar(self):
        days = ["2026-12-18", "2026-12-21", "2026-12-22"]
        self.assertEqual(signal_age(days[0], days[0], days), 0)
        self.assertEqual(signal_age(days[0], days[2], days), 2)
        with self.assertRaises(ValueError):
            signal_age(days[0], "2026-12-19", days)

    def test_prior_manifest_must_precede_seal(self):
        kwargs = {k:v for k,v in seal()["body"].items() if k != "version"}
        kwargs["prior_manifest"] = [{"sha256": H, "available_at": DAY+"T10:00:00+08:00"}]
        with self.assertRaises(ValueError):
            build_commitment(**kwargs)

    def test_no_flow_requirement_for_view(self):
        v = views([row()])[0]
        self.assertEqual(len(v["observations"]), 1)
        self.assertNotIn("flow_ready", v)

    def test_time_zone_boundary(self):
        self.assertEqual(views([row(available="09:10:00")], ("2026-12-22T01:10:00+00:00",))[0]["observations"], [])


if __name__ == "__main__":
    unittest.main()
