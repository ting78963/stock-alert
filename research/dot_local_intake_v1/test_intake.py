import json
import tempfile
import unittest
import uuid
from pathlib import Path
from intake import AUTHOR, PREFIX, database, ingest, parse, flush


class IntakeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = database(Path(self.tmp.name), True)
        self.armed = "2027-01-01T00:00:00Z"
        self.task = dict(schema="dot-intake.v1", target="HW", id=str(uuid.uuid4()),
                         scope="stock-alert-dot-research", operation="SELF_TEST")

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def comment(self, ident=1, **changes):
        c = dict(id=ident, user={"id": AUTHOR}, created_at="2027-01-02T00:00:00Z",
                 updated_at="2027-01-02T00:00:00Z", body=PREFIX+json.dumps(self.task))
        c.update(changes)
        return c

    def test_author_scope_and_edit(self):
        self.assertIsNotNone(parse(self.comment(), self.armed))
        for c in (self.comment(user={"id": 1}), self.comment(updated_at="2027-01-03T00:00:00Z"),
                  self.comment(body="run a command"), self.comment(body=PREFIX+json.dumps(
                      dict(self.task, operation="shell")))):
            self.assertIsNone(parse(c, self.armed))

    def test_deduplicate_and_reject(self):
        ingest(self.db, [self.comment(), self.comment(2)])
        ingest(self.db, [self.comment(), self.comment(2)])
        self.assertEqual(self.db.execute("select count(*) from tasks").fetchone()[0], 1)
        self.assertEqual(self.db.execute("select count(*) from outbox where status='REJECTED_DUPLICATE'").fetchone()[0], 1)

    def test_bounded_delivery_failures(self):
        class Fail:
            def receipt(self, *args):
                raise OSError()
        ingest(self.db, [self.comment()])
        for _ in range(5):
            self.assertFalse(flush(self.db, Fail()))
        self.assertEqual(self.db.execute("select attempts from outbox").fetchone()[0], 3)

    def test_old_comment_rejected(self):
        self.assertIsNone(parse(self.comment(), "2027-01-03T00:00:00Z"))


if __name__ == "__main__":
    unittest.main()
