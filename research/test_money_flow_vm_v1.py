import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from money_flow_vm_v1 import initialize, make_vm_app

READ = "r" * 32
INGEST = "i" * 32


def request(app, route, *, token=None, method="GET", body=b""):
    status = []
    env = {"PATH_INFO": route, "REQUEST_METHOD": method,
           "QUERY_STRING": "day=2026-12-17", "CONTENT_TYPE": "application/json",
           "CONTENT_LENGTH": str(len(body)), "wsgi.input": io.BytesIO(body),
           "HTTP_AUTHORIZATION": "" if token is None else "Bearer " + token}
    response = b"".join(app(env, lambda code, headers: status.append(code)))
    return status[0].split()[0], json.loads(response)


class VMTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "research.sqlite"

    def test_cold_boot_and_restart_without_fake_account(self):
        initialize(self.path)
        for attempt in range(2):
            app = make_vm_app(self.path, read_bearer=READ)
            for route in ["/signals", "/jobs", "/paper"]:
                self.assertEqual(request(app, route, token=READ), ("200", {"items": []}))
            self.assertEqual(request(app, "/signals")[0], "401")
            self.assertEqual(request(app, "/signals", method="POST", token=READ)[0], "405")
            self.assertEqual(request(app, "/receipts", method="POST", token=READ)[0], "404")
            initialize(self.path)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM paper_accounts").fetchone(), (0,))

    def test_receiver_explicit_and_distinct_credentials(self):
        initialize(self.path)
        app = make_vm_app(self.path, read_bearer=READ,
                          ingest_enabled=True, ingest_bearer=INGEST)
        self.assertEqual(request(app, "/receipts", token=READ, method="POST")[0], "401")
        self.assertEqual(request(app, "/signals", token=INGEST)[0], "401")
        self.assertEqual(request(app, "/receipts", token=INGEST, method="POST", body=b"{}")[0], "400")
        with self.assertRaises(ValueError):
            make_vm_app(self.path, read_bearer=READ, ingest_enabled=True, ingest_bearer=READ)

    def test_startup_does_not_create_storage(self):
        with self.assertRaises(ValueError):
            make_vm_app(self.path, read_bearer=READ)
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
