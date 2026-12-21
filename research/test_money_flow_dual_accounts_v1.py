import unittest
from money_flow_dual_accounts_v1 import DualAccounts

class DualAccountsTests(unittest.TestCase):
    def setUp(self):
        self.a = DualAccounts(capital_cents=100000000)
        self.addCleanup(self.a.close)

    def test_equal_initial_capital(self):
        for name in ("DOTA","DOTB"):
            self.assertEqual(self.a.state(name),{"cash_cents":100000000,"positions":{}})

    def test_anchor_isolation(self):
        self.a.anchor("DOTA","s","2026-12-18")
        with self.assertRaises(ValueError):
            self.a.age("DOTB","s","2026-12-21",["2026-12-18","2026-12-21"])

    def test_anchor_immutable_across_days(self):
        self.a.anchor("DOTA","s","2026-12-18")
        self.a.anchor("DOTA","s","2026-12-18")
        with self.assertRaises(ValueError):
            self.a.anchor("DOTA","s","2026-12-21")
        self.assertEqual(self.a.age("DOTA","s","2026-12-22",
            ["2026-12-18","2026-12-21","2026-12-22"]),2)

    def test_empty_performance(self):
        self.assertEqual(self.a.performance("DOTB")["simulated_fills"],0)
