import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from eprime import Point, replay, relations, SERIES

T = datetime(2026, 12, 23, 9, 0, tzinfo=timezone(timedelta(hours=8)))


def points(values, late=None):
    return [Point(T + timedelta(minutes=5*i), T + timedelta(minutes=5*i + (1 if i == late else 0)),
                  None if v is None else Decimal(v)) for i, v in enumerate(values)]


def events(values, causal=True):
    return [e for s in replay(points(values), causal=causal) for e in s["events"]]


def front(values, direction=None, scale=None):
    return [e for e in events(values) if e["kind"] == "frontier"
            and (direction is None or e["direction"] == direction)
            and (scale is None or e["scale"] == scale)]


class GrammarTests(unittest.TestCase):
    def test_up_pullbacks(self):
        a = [0, 200, 140, 300, 240, 400, 340]
        self.assertTrue(front(a, 1, "local"))
        self.assertFalse(front(a, -1))

    def test_range(self):
        self.assertFalse(front([0, 200, 0, 200, 0, 200, 0]))

    def test_reversal_confirmation(self):
        a = [0, 200, 140, 340, 500, 360, 200, 100]
        down = front(a, -1, "local")
        self.assertEqual(len(down), 1)
        self.assertEqual(down[0]["market_at"], points(a)[7].market_at.isoformat())
        self.assertFalse(front(a, -1, "global"))

    def test_local_only(self):
        a = [0, 200, 140, 180, 160, 190]
        self.assertTrue(front(a, 1, "local"))
        self.assertFalse(front(a, 1, "global"))

    def test_expansion(self):
        a = [0, 200, 0, 300, -100, 400, -200]
        self.assertEqual({e["direction"] for e in front(a, scale="global")}, {-1, 1})

    def test_monotonic(self):
        for a in ([0, 1, 2, 3], [0, -1, -2, -3]):
            ev = events(a)
            self.assertTrue(any(e["kind"] == "generation" for e in ev))
            self.assertFalse(any(e["kind"] == "recurrence" for e in ev))
            self.assertFalse(front(a))

    def test_flat_and_sparse(self):
        self.assertFalse(events([0, 0, 0, 0]))
        self.assertTrue(any(e["kind"] == "pause" for e in events([0, 1, 1, 1, 2])))

    def test_gap(self):
        a = [0, 200, None, 300, 250, 400]
        self.assertFalse(front(a))
        self.assertTrue(replay(points(a))[-1]["global_uncertain"])
        with self.assertRaises(ValueError):
            replay([points(a)[0], points(a)[2]])
        self.assertFalse(any(e["kind"] == "direction" and e["direction"] == -1
                             for e in events([0, 200, None, -100, -200])))

    def test_future_injection(self):
        a = points([0, 2, 1, 3])
        before = replay(a)
        after = replay(a + points([0, 2, 1, 3, 500])[4:])
        self.assertEqual(before, after[:4])
        delayed = points([0, 2, 1, 3], late=2)
        self.assertEqual(replay(delayed)[2]["state"], "unknown")
        self.assertFalse(replay(delayed)[3]["events"])

    def test_reproducible(self):
        a = points([0, 200, 140, 300, 240, 400])
        self.assertEqual(replay(a), replay(a))
        self.assertEqual(replay(a), replay(a, causal=False))

    def test_pairwise_no_vote(self):
        states = {s: replay(points([0, 1]))[-1] for s in SERIES}
        self.assertEqual(len(relations(states)), 15)


if __name__ == "__main__":
    unittest.main()
