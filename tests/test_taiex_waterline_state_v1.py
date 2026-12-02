import unittest
from datetime import date, timedelta

from taiex_waterline_state_v1 import _apply_one, baseline_target, replay_waterline


LINES = (5, 10, 20, 100, "week20")


def observation(day, above=None, equal=()):
    above = above or set(LINES)
    equal = set(equal)
    ma = {k: (100.0 if k in equal else 99.0 if k in above else 101.0) for k in LINES}
    return {"date": day, "close": 100.0, "ma": ma}


def replay(states):
    start = date(2026, 1, 5)
    return _apply_one([observation((start + timedelta(days=i)).isoformat(), s)
                       for i, s in enumerate(states)])


ALL = set(LINES)


class BaselineTableTests(unittest.TestCase):
    def test_all_rows_and_short_columns(self):
        self.assertEqual(baseline_target({5: True, 10: True, 20: True, 100: True, "week20": True}), 80)
        self.assertEqual(baseline_target({5: False, 10: True, 20: True, 100: True, "week20": True}), 70)
        self.assertEqual(baseline_target({5: True, 10: False, 20: True, 100: True, "week20": True}), 50)
        self.assertEqual(baseline_target({5: False, 10: False, 20: True, 100: True, "week20": True}), 50)
        self.assertEqual(baseline_target({5: True, 10: True, 20: False, 100: True, "week20": True}), 50)
        self.assertEqual(baseline_target({5: True, 10: True, 20: True, 100: False, "week20": True}), 30)
        self.assertEqual(baseline_target({5: True, 10: True, 20: True, 100: True, "week20": False}), 30)
        self.assertEqual(baseline_target({5: False, 10: False, 20: False, 100: False, "week20": False}), 20)


class WaterlineStateTests(unittest.TestCase):
    def test_scenario_a_stepwise_reductions(self):
        s = [ALL, ALL - {5}, ALL - {5}, ALL - {5}, ALL - {5, 10},
             ALL - {5, 10}, ALL - {5, 10}, ALL - {5, 10, 20}, ALL - {5, 10, 20}]
        targets = [x["target"] for x in replay(s)["history"]]
        self.assertEqual(targets, [80, 80, 70, 70, 70, 50, 50, 50, 30])

    def test_scenario_b_multiple_short_breaks_are_immediate(self):
        out2 = replay([ALL, ALL - {5, 10}])["history"]
        out3 = replay([ALL, ALL - {5, 10, 20}])["history"]
        self.assertEqual(out2[-1]["target"], 50)
        self.assertEqual(out3[-1]["target"], 30)
        self.assertEqual(out2[-1]["delta"], -30)

    def test_scenario_c_cancel_recovery_then_confirm(self):
        states = [ALL, ALL - {5, 10}, ALL, ALL - {5, 10}, ALL - {5, 10}, ALL, ALL]
        history = replay(states)["history"]
        self.assertEqual([x["target"] for x in history], [80, 50, 50, 50, 50, 50, 80])
        self.assertEqual(history[2]["pending_up"], [5, 10])
        self.assertEqual(history[3]["pending_up"], [])

    def test_scenario_d_long_term_limit_needs_three_days_both(self):
        states = [ALL, ALL - {"week20"}, ALL, ALL, ALL]
        history = replay(states)["history"]
        self.assertEqual([x["target"] for x in history], [80, 30, 30, 30, 80])
        self.assertEqual([x["long_recovery_days"] for x in history[1:]], [0, 1, 2, 3])

    def test_daily_100_break_also_immediately_caps(self):
        history = replay([ALL, ALL - {100}])["history"]
        self.assertEqual([x["target"] for x in history], [80, 30])
        self.assertTrue(history[-1]["long_restricted"])

    def test_long_lines_recover_on_different_days(self):
        states = [ALL, ALL - {100, "week20"}, ALL - {100}, ALL, ALL, ALL]
        history = replay(states)["history"]
        self.assertEqual([x["target"] for x in history], [80, 30, 30, 30, 30, 80])
        self.assertEqual(history[-2]["long_recovery_days"], 2)

    def test_single_short_break_on_long_release_waits_two_days_then_rebases(self):
        states = [ALL, ALL - {"week20"}, ALL, ALL,
                  ALL - {5}, ALL - {5}, ALL - {5}]
        history = replay(states)["history"]
        self.assertEqual([x["target"] for x in history], [80, 30, 30, 30, 30, 70, 70])
        self.assertFalse(history[4]["long_restricted"])
        self.assertEqual(history[4]["pending_down"], [5])
        self.assertIn("短線事件確認完成", history[5]["reason"])

    def test_multi_short_break_on_long_release_keeps_risk_day_then_rebases(self):
        states = [ALL, ALL - {"week20"}, ALL, ALL,
                  ALL - {5, 10}, ALL - {5, 10}]
        history = replay(states)["history"]
        self.assertEqual([x["target"] for x in history], [80, 30, 30, 30, 30, 50])
        self.assertFalse(history[4]["long_restricted"])
        self.assertEqual(history[4]["pending_down"], [])
        self.assertIn("短線事件確認完成", history[5]["reason"])

    def test_single_5ma_recovery_never_adds(self):
        history = replay([ALL - {5}, ALL, ALL, ALL])["history"]
        self.assertEqual([x["target"] for x in history], [70, 70, 70, 70])

    def test_short_add_under_long_cap_cannot_exceed_30_or_release_cap(self):
        states = [ALL - {5, 10, 100}, ALL - {100}, ALL - {100}]
        history = replay(states)["history"]
        self.assertEqual([x["target"] for x in history], [20, 20, 30])
        self.assertTrue(history[-1]["long_restricted"])
        self.assertLessEqual(history[-1]["target"], 30)

    def test_simultaneous_add_and_breakdown_keeps_risk_priority(self):
        states = [ALL - {5, 10}, ALL - {5, 20}, ALL - {5, 20}]
        history = replay(states)["history"]
        self.assertEqual([x["target"] for x in history], [50, 50, 30])
        self.assertEqual(history[1]["pending_up"], [])

    def test_single_10ma_add_requires_two_closes(self):
        start = ALL - {10}
        history = replay([start, ALL, ALL])["history"]
        self.assertEqual([x["target"] for x in history], [50, 50, 80])

    def test_single_20ma_add_requires_three_closes(self):
        start = ALL - {20}
        history = replay([start, ALL, ALL, ALL])["history"]
        self.assertEqual([x["target"] for x in history], [50, 50, 50, 80])

    def test_same_day_two_short_lines_up_require_two_closes(self):
        states = [ALL - {5, 10}, ALL, ALL]
        history = replay(states)["history"]
        self.assertEqual([x["target"] for x in history], [50, 50, 80])
        self.assertEqual(history[1]["pending_up"], [5, 10])

    def test_new_20ma_cross_does_not_reset_confirmed_10ma_progress(self):
        # 11/27: D10 first valid close above. 11/30: D10 confirms while D20
        # starts its own three-day confirmation; the long cap permits 30%.
        states = [ALL - {10, 20, 100}, ALL - {20, 100}, ALL - {100}]
        history = _apply_one([
            observation(day, state) for day, state in zip(
                ("2026-11-26", "2026-11-27", "2026-11-30"), states)
        ])["history"]
        self.assertEqual([x["target"] for x in history], [20, 20, 30])
        self.assertEqual(history[1]["pending_up"], [10])
        self.assertEqual(history[2]["pending_up"], [20])

    def test_unconfirmed_20ma_does_not_raise_baseline_until_its_own_third_close(self):
        states = [ALL - {10, 20}, ALL - {20}, ALL, ALL, ALL]
        days = ("2026-11-26", "2026-11-27", "2026-11-30", "2026-12-01", "2026-12-02")
        history = _apply_one([
            observation(day, state) for day, state in zip(days, states)
        ])["history"]
        self.assertEqual([x["target"] for x in history], [30, 30, 50, 50, 80])
        self.assertEqual(history[2]["raw_target"], 50)
        self.assertEqual(history[2]["pending_up"], [20])
        self.assertEqual(history[3]["pending_up"], [20])

    def test_pending_single_break_plus_new_break_is_immediate(self):
        states = [ALL, ALL - {5}, ALL - {5, 10}]
        self.assertEqual([x["target"] for x in replay(states)["history"]], [80, 80, 50])

    def test_already_confirmed_line_does_not_count_as_new_cross(self):
        states = [ALL, ALL - {5}, ALL - {5}, ALL - {5, 10}, ALL - {5, 10}]
        self.assertEqual([x["target"] for x in replay(states)["history"]], [80, 80, 70, 70, 50])

    def test_equal_close_freezes_state_and_does_not_advance_confirmation(self):
        rows = [observation("2026-01-05", ALL), observation("2026-01-06", ALL - {5}),
                observation("2026-01-07", ALL - {5}, equal={5}),
                observation("2026-01-08", ALL - {5})]
        history = _apply_one(rows)["history"]
        self.assertEqual([x["target"] for x in history], [80, 80, 80, 70])
        self.assertEqual(history[2]["above"][5], False)
        self.assertEqual(history[2]["pending_down"], [5])

    def test_initial_equal_has_no_prior_side_and_waits_without_initializing(self):
        rows = [observation("2026-01-05", ALL, equal={10}), observation("2026-01-06", ALL)]
        history = _apply_one(rows)["history"]
        self.assertEqual(history[0]["status"], "pending")
        self.assertIsNone(history[0]["target"])
        self.assertEqual(history[1]["status"], "ok")

    def test_missing_ma_does_not_adjust_and_resets_confirmation_proof(self):
        rows = [observation("2026-01-05", ALL), observation("2026-01-06", ALL - {5}),
                {"date": "2026-01-07", "close": 100, "ma": {5: None}},
                observation("2026-01-08", ALL - {5})]
        history = _apply_one(rows)["history"]
        self.assertEqual([x["target"] for x in history], [80, 80, 80, 80])
        self.assertEqual(history[2]["status"], "pending")

    def test_duplicate_same_date_does_not_count_twice(self):
        a = observation("2026-01-05", ALL)
        b = observation("2026-01-06", ALL - {5})
        result = _apply_one([a, b, b])
        self.assertEqual(len(result["history"]), 2)
        self.assertEqual(result["target"], 80)

    def test_replay_is_restart_deterministic_and_excludes_asof_bar(self):
        start = date(2025, 1, 1)
        rows = []
        d = start
        i = 0
        while len(rows) < 600:
            if d.weekday() < 5:
                rows.append({"date": d.isoformat(), "close": 20000 + i * 2})
                i += 1
            d += timedelta(days=1)
        rows.append({"date": d.isoformat(), "close": 999999})
        first = replay_waterline(rows, d.isoformat(), include_history=True)
        second = replay_waterline(rows, d.isoformat(), include_history=True)
        self.assertEqual(first, second)
        self.assertNotEqual(first["ma"][5], 999999)
        self.assertEqual(first["target"] + first["cash"], 100)

    def test_weekly_cross_and_market_holiday_gap_count_as_next_observation(self):
        # State-machine confirmation is based on supplied trading observations,
        # not calendar-day deltas; a long market closure inserts no fake sessions.
        rows = [observation("2026-02-12", ALL - {"week20"}),
                observation("2026-02-23", ALL), observation("2026-02-24", ALL),
                observation("2026-02-25", ALL)]
        history = _apply_one(rows)["history"]
        self.assertEqual([x["target"] for x in history], [30, 30, 30, 80])


if __name__ == "__main__":
    unittest.main()
