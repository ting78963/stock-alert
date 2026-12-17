import sqlite3
import tempfile
import unittest
from pathlib import Path
from contextlib import closing

from money_flow_backup_v1 import backup, restore, sha256_file


class BackupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / "research.sqlite"

    def test_wal_snapshot_and_restore(self):
        with closing(sqlite3.connect(self.source)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE signal (value TEXT)")
            db.execute("INSERT INTO signal VALUES ('known-at-cutoff')")
            db.commit()
            db.execute("INSERT INTO signal VALUES ('uncommitted')")
            snap = self.root / "backup.sqlite"
            digest = backup(self.source, snap)
            self.assertEqual(sha256_file(snap), digest)
            db.rollback()
            db.execute("INSERT INTO signal VALUES ('later')")
            db.commit()
            restored = self.root / "restore.sqlite"
            restore(snap, restored, digest)
            with closing(sqlite3.connect(restored)) as out:
                self.assertEqual(out.execute("SELECT value FROM signal").fetchall(),
                                 [("known-at-cutoff",)])
            self.assertEqual(db.execute("SELECT count(*) FROM signal").fetchone()[0], 2)

    def test_never_overwrite_or_restore_with_bad_hash(self):
        with closing(sqlite3.connect(self.source)) as db:
            db.execute("CREATE TABLE t (x)")
        snap = self.root / "backup.sqlite"
        digest = backup(self.source, snap)
        with self.assertRaises(FileExistsError):
            backup(self.source, snap)
        with self.assertRaises(FileExistsError):
            restore(snap, self.source, digest)
        with self.assertRaises(ValueError):
            restore(snap, self.root / "bad.sqlite", "0" * 64)
        self.assertFalse((self.root / "bad.sqlite").exists())
        self.assertEqual(sha256_file(snap), digest)

    def test_missing_or_corrupt_source_never_published(self):
        target = self.root / "backup.sqlite"
        with self.assertRaises(FileNotFoundError):
            backup(self.source, target)
        self.source.write_bytes(b"not a sqlite database")
        with self.assertRaises(sqlite3.DatabaseError):
            backup(self.source, target)
        self.assertFalse(target.exists())
        self.assertEqual(list(self.root.glob(".money-flow-*")), [])

if __name__ == "__main__":
    unittest.main()
