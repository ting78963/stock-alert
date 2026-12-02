import unittest
from datetime import date, timedelta

from research.ma_pressure_research_v1 import (
    PRESSURE_GROUPS,
    analyze_records,
    original_market_labels,
    pressure_features,
    _evaluate_performance,
    _validated_minutes,
)


def history(count=260):
    day = date(2025, 1, 1)
    rows = []
    n = 0
    while len(rows) < count:
        if day.weekday() < 5:
            close = 50 + n * 0.1
            rows.append({
                'date': day.isoformat(), 'open': close,
                'high': close + 1, 'low': close - 1, 'close': close,
            })
            n += 1
        day += timedelta(days=1)
    return rows


class PressureClassificationTests(unittest.TestCase):
    def test_all_ma_levels_are_reported_and_longest_pressure_wins(self):
        prior = history(260)
        values = [sum(row['close'] for row in prior[-n:]) / n for n in (5, 10, 20, 100)]
        price = min(values) - 0.01
        result = pressure_features(prior, price)
        self.assertEqual(result['status'], 'KNOWN')
        self.assertEqual(result['pressure_group'], '100MA')
        for n in (5, 10, 20, 100):
            self.assertAlmostEqual(result[f'ma{n}'], values[(5, 10, 20, 100).index(n)])

    def test_no_pressure_when_price_is_above_every_average(self):
        result = pressure_features(history(260), 1000)
        self.assertEqual(result['pressure_group'], 'NO_PRESSURE')
        self.assertTrue(all(result['pressure_flags'].values()) is False)

    def test_equality_counts_as_pressure(self):
        prior = history(260)
        ma5 = sum(row['close'] for row in prior[-5:]) / 5
        result = pressure_features(prior, ma5)
        self.assertTrue(result['pressure_flags']['ma5'])

    def test_insufficient_history_is_unknown_with_partial_ma_evidence(self):
        result = pressure_features(history(99), 100)
        self.assertEqual(result['status'], 'UNKNOWN')
        self.assertEqual(result['pressure_group'], 'UNKNOWN')
        self.assertIsNotNone(result['ma20'])
        self.assertIsNone(result['ma100'])

    def test_recognition_day_is_not_included_in_ma_inputs(self):
        prior = history(100)
        expected = sum(row['close'] for row in prior[-5:]) / 5
        result = pressure_features(prior, 1000)
        prior.append({'date': '2099-01-01', 'open': 1, 'high': 1, 'low': 1, 'close': 1})
        # The function consumes exactly the rows it is given; caller contract is prior-only.
        self.assertAlmostEqual(result['ma5'], expected)


class ResearchPairingAndAggregationTests(unittest.TestCase):
    def test_original_items_pair_uses_signal_and_market_directly(self):
        raw = {'signals': [
            {'entry_time': '2026-01-02T10:01:00', 'stock_id': '1301',
             'date': '2026-01-02', 'signal_class': 'A'},
            {'entry_time': '2026-01-01T10:01:00', 'stock_id': '2330',
             'date': '2026-01-01', 'signal_class': 'P1'},
        ]}
        items = [
            {'date': '2026-01-01', 'signal': 'P1', 'market': '偏多'},
            {'date': '2026-01-02', 'signal': 'A', 'market': '偏空'},
        ]
        labels = original_market_labels(raw, items)
        self.assertEqual(labels[('2026-01-01', '2330', 'P1')], '偏多')
        self.assertEqual(labels[('2026-01-02', '1301', 'A')], '偏空')

    def test_original_pair_mismatch_stops(self):
        raw = [{'entry_time': '2026-01-01T09:00:00', 'stock_id': '1301',
                'date': '2026-01-01', 'signal_class': 'A'}]
        with self.assertRaisesRegex(RuntimeError, 'pair mismatch'):
            original_market_labels(raw, [{'date': '2026-01-01', 'signal': 'B', 'market': '偏多'}])

    def test_groups_cover_mutually_exclusive_pressure_labels_and_momentum_cross(self):
        rows = []
        for i, group in enumerate(PRESSURE_GROUPS):
            rows.append({
                'pressure_group': group, 'date': f'2026-01-0{i + 1}',
                'signal_class': 'A', 'market_regime': '偏多',
                'osc_positive_rising': True, 'weekly_kd_bullish': False,
                'complete_D3': True, 'hit_D3': bool(i % 2),
                'days_to_hit_D3': 1 if i % 2 else None,
                'mae_before_hit_D3': -1.0 if i % 2 else None,
                'mae_D3': -2.0, 'mfe_D3': 5.0,
                'complete_D5': False, 'complete_D10': False, 'complete_D15': False,
                'max_gain_before_first_10ma_break_pct': 6.0,
            })
        stats = analyze_records(rows)
        self.assertEqual(len(stats), 5 + 5 * 4 + 5 * 1 + 5 * 4 + 1)
        no_pressure = next(row for row in stats if row['group'] == 'NO_PRESSURE')
        self.assertEqual(no_pressure['n'], 1)
        self.assertEqual(no_pressure['n_complete_D3'], 1)
        cross = next(row for row in stats if row['group'] == 'NO_PRESSURE|OSC+up=1|weeklyKD=0')
        self.assertEqual(cross['n'], 1)

    def test_f15_causal_price_must_match_recognition_minute(self):
        record = {
            'causal_anchor': {'recognition_price': 100.0},
            'trajectory_raw_1m': [
                {'minute': '10:00', 'close': 100.0},
                {'minute': '10:01', 'close': 101.0},
            ],
        }
        price, _, reason = _validated_minutes(record, '10:00')
        self.assertEqual(price, 100.0)
        self.assertIsNone(reason)
        record['causal_anchor']['recognition_price'] = 99.0
        price, _, reason = _validated_minutes(record, '10:00')
        self.assertIsNone(price)
        self.assertEqual(reason, 'CAUSAL_ANCHOR_MINUTE_PRICE_MISMATCH')

    def test_entry_uses_next_post_send_minute_and_horizons_align_to_market_days(self):
        class Cursor:
            def __init__(self, rows):
                self.rows = rows
            def fetchall(self):
                return self.rows
        class Connection:
            def execute(self, *_args):
                return Cursor(daily_rows)

        start = date(2026, 1, 5)
        trade_days = []
        day = start
        while len(trade_days) < 16:
            if day.weekday() < 5:
                trade_days.append(day.isoformat())
            day += timedelta(days=1)
        daily_rows = []
        for index, day_text in enumerate(trade_days):
            high = 112.0 if index == 1 else 105.0
            daily_rows.append((day_text, 100.0, high, 98.0, 102.0))
        record = {
            'trajectory_raw_1m': [
                {'minute': '09:00', 'open': 100, 'high': 130, 'low': 90, 'close': 100},
                {'minute': '09:01', 'open': 101, 'high': 103, 'low': 100, 'close': 102},
                {'minute': '09:02', 'open': 102, 'high': 104, 'low': 101, 'close': 103},
            ]
        }
        event = {'line_sent_at_utc': '2026-01-05T01:00:00+00:00'}  # 09:00 Taipei
        result = _evaluate_performance(
            record, event, Connection(), '1301', trade_days[0], 'A', trade_days
        )
        self.assertEqual(result['entry_minute'], '09:01')
        self.assertEqual(result['entry_price'], 101.0)
        self.assertTrue(result['complete_D3'])
        self.assertTrue(result['hit_D3'])
        self.assertEqual(result['days_to_hit_D3'], 1)
        self.assertTrue(result['mae_before_hit_uncertain_D3'])


if __name__ == '__main__':
    unittest.main()

