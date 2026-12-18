import sqlite3
import tempfile
import unittest
from pathlib import Path
from contextlib import closing

from money_flow_daily_backup_v1 import daily_backup
from money_flow_backup_v1 import sha256_file, restore


class DailyBackupTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "research.sqlite"
        self.backups = self.root / "backups"
        self.backups.mkdir()
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("CREATE TABLE signals (id INTEGER)")
            conn.execute("INSERT INTO signals VALUES (7)")
            conn.commit()

    def test_unique_complete_bundles(self):
        first = daily_backup(self.db, self.backups, reserve_bytes=0)
        second = daily_backup(self.db, self.backups, reserve_bytes=0)
        self.assertNotEqual(first, second)
        digest = (first / "SHA256").read_text().split()[0]
        self.assertEqual(digest, sha256_file(first / "research.sqlite"))
        restored = self.root / "restore.sqlite"
        restore(first / "research.sqlite", restored, digest)
        with closing(sqlite3.connect(restored)) as conn:
            self.assertEqual(conn.execute("SELECT id FROM signals").fetchall(), [(7,)])
        self.assertFalse(list(self.backups.glob(".pending-*")))

    def test_budget_stop_keeps_existing_backup(self):
        first = daily_backup(self.db, self.backups, reserve_bytes=0)
        with self.assertRaises(RuntimeError):
            daily_backup(self.db, self.backups, budget_bytes=1, reserve_bytes=0)
        self.assertEqual([p.resolve() for p in self.backups.iterdir()], [first.resolve()])

if __name__ == "__main__":
    unittest.main()

