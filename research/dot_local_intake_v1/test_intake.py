import json
import tempfile
import unittest
import uuid
from unittest.mock import patch
from pathlib import Path
from intake import AUTHOR, PREFIX, SITE_SCOPE, database, ingest, parse, flush, hidden_run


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

    def test_named_research_operations(self):
        for op in ("HISTORY_PROXY_VERIFY", "HANDOFF_VERIFY"):
            body = PREFIX + json.dumps(dict(self.task, operation=op))
            self.assertEqual(parse(self.comment(body=body), self.armed)["operation"], op)

    def test_windows_children_have_no_console(self):
        with patch("intake.os.name", "nt"), patch("intake.subprocess.run") as run:
            hidden_run(["git", "--version"])
            self.assertTrue(run.call_args.kwargs["creationflags"] & 0x08000000)

    def test_work_requires_scoped_immutable_reference(self):
        task = dict(self.task, operation="WORK_TASK", scope=SITE_SCOPE, comment_id=8284405472)
        comment = self.comment(body=PREFIX+json.dumps(task))
        self.assertEqual(parse(comment, self.armed), task)
        for bad in (dict(task, comment_id="8284405472"), dict(task, scope="shell"),
                    dict(task, prompt="arbitrary"), dict(task, comment_id=-1)):
            self.assertIsNone(parse(self.comment(body=PREFIX+json.dumps(bad)), self.armed))
        ingest(self.db, [comment])
        stored = self.db.execute("select payload from tasks").fetchone()[0]
        self.assertEqual(json.loads(stored), task)


class SharedLoginDraftTests(unittest.TestCase):
    def test_requires_one_shared_login(self):
        from intake import validate_shared_login_draft
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dist = root / "dist"
            dist.mkdir()
            self.assertFalse(validate_shared_login_draft(root))
            files = {
                "index.html": 'id="cloudForm" name="email" name="password"',
                "site-auth.js": "signInWithPassword persistSession autoRefreshToken",
                "cloud.js": "siteAuth.subscribe",
                "dot-dashboard.js": "siteAuth.subscribe",
            }
            for name, content in files.items():
                (dist / name).write_text(content, encoding="utf8")
            self.assertTrue(validate_shared_login_draft(root))
            (dist / "dot-dashboard.js").write_text(
                "siteAuth.subscribe signInWithPassword", encoding="utf8")
            self.assertFalse(validate_shared_login_draft(root))


if __name__ == "__main__":
    unittest.main()
