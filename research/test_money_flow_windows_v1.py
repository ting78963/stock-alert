import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from money_flow_windows_v1 import bootstrap, local_app, read_token, root_path
from money_flow_daily_backup_v1 import daily_backup
from money_flow_backup_v1 import restore, sha256_file
from test_money_flow_vm_v1 import request


class SurfaceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "研究室"

    def test_init_restart_and_auth(self):
        with self.assertRaises(ValueError):
            local_app(self.root)
        bootstrap(self.root)
        key = read_token(self.root)
        bootstrap(self.root)
        self.assertEqual(read_token(self.root), key)
        app = local_app(self.root)
        self.assertEqual(request(app, "/signals", token=key), ("200", {"items":[]}))
        self.assertEqual(request(app, "/signals")[0], "401")
        self.assertEqual(request(app, "/receipts", method="POST", token=key)[0], "404")

    def test_backup_restore_and_no_overwrite(self):
        bootstrap(self.root)
        batch = daily_backup(self.root / "research.sqlite", self.root / "backups", reserve_bytes=0)
        digest = (batch / "SHA256").read_text().split()[0]
        self.assertEqual(sha256_file(batch / "research.sqlite"), digest)
        dest = self.root / "restored.sqlite"
        restore(batch / "research.sqlite", dest, digest)
        with self.assertRaises(FileExistsError):
            restore(batch / "research.sqlite", self.root / "research.sqlite", digest)

    def test_default_private_location(self):
        with patch.dict("os.environ", {"LOCALAPPDATA": str(self.root)}):
            self.assertEqual(root_path(), self.root / "MoneyFlowResearch")
        with self.assertRaises(ValueError):
            root_path("relative")


if __name__ == "__main__":
    unittest.main()
