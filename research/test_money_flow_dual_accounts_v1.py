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

    def test_restart_preserves_anchor(self):
        import tempfile
        with tempfile.TemporaryDirectory() as root:
            a = DualAccounts(capital_cents=100000000,research_dir=root)
            a.anchor("DOTA","s","2026-12-18")
            a.close()
            b = DualAccounts(capital_cents=100000000,research_dir=root)
            try:
                self.assertEqual(b.age("DOTA","s","2026-12-21",["2026-12-18","2026-12-21"]),1)
                self.assertEqual(b.state("DOTB")["cash_cents"],100000000)
            finally:
                b.close()

    def test_unrelated_db_rejected(self):
        import tempfile, sqlite3
        from pathlib import Path
        with tempfile.TemporaryDirectory() as root:
            with sqlite3.connect(Path(root)/"dot-dual-offline-v1.sqlite3") as db:
                db.execute("CREATE TABLE unrelated(x)")
            with self.assertRaises(ValueError):
                DualAccounts(capital_cents=100000000,research_dir=root)
