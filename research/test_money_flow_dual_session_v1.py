import sqlite3
import unittest
from money_flow_dual_session_v1 import SessionAudit

class SessionTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.audit=SessionAudit(self.db)
    def test_missing_and_failed_days(self):
        self.audit.record("DOTA","2026-12-22","a"*64,"FAILED",{"reason":"fixture"})
        self.assertEqual(self.audit.missing(["2026-12-22"]),[("DOTB","2026-12-22")])
    def test_immutable(self):
        args=("DOTA","2026-12-22","a"*64,"MISSING",{"reason":"fixture"})
        self.assertTrue(self.audit.record(*args))
        self.assertFalse(self.audit.record(*args))
        with self.assertRaises(ValueError):
            self.audit.record(*args[:3],"COMPLETED",args[4])
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("DELETE FROM dual_session_audit")
