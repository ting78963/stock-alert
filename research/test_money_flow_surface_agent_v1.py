from contextlib import closing
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, Mock

from money_flow_surface_agent_v1 import (
    configure,load,dpapi,exclusive,run_loop,PROFILE,STATUS,FIELDS)
import sqlite3

class AgentTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)/"surface";self.root.mkdir()
        (self.root/"read.token").write_text("a"*64,encoding="ascii")
        with sqlite3.connect(self.root/"research.sqlite") as db:
            for table in ("events","tracking","flow_jobs","flow_trends","observations",
                          "minute_proofs","paper_decisions","paper_results"):
                db.execute("CREATE TABLE "+table+" (id INTEGER)")
    def test_profile_encrypted_and_verified(self):
        config={k:"test-"+k for k in FIELDS}
        mb=Mock();mb.call.return_value=(200,[])
        with patch.dict(os.environ,{"MONEY_FLOW_RELAY_"+k:v for k,v in config.items()}):
            configure(self.root,protect=lambda pw:b"encrypted-fixture",
                      prompt=lambda:"test-password",make=lambda *a:lambda:mb)
        self.assertNotIn("test-password",(self.root/PROFILE).read_text())
        self.assertEqual(load(self.root,unprotect=lambda blob,**kw:b"test-password"),(config,"test-password"))
        mb.call.assert_called_once()
    def test_failed_verification_no_profile(self):
        with patch.dict(os.environ,{"MONEY_FLOW_RELAY_"+k:"x" for k in FIELDS}):
            mb=Mock();mb.call.return_value=(403,None);mb._one.side_effect=ValueError
            with self.assertRaises(ValueError):
                configure(self.root,protect=lambda pw:b"x",prompt=lambda:"pw",make=lambda *a:lambda:mb)
        self.assertFalse((self.root/PROFILE).exists())
    def test_reconnect_and_bounded_backoff(self):
        factory=Mock(return_value=Mock());delays=[]
        pull=Mock(side_effect=[OSError("secret"),OSError(),OSError(),OSError(),OSError(),OSError(),
                               {"status":"LIMIT","acknowledged":20},{"status":"EMPTY","acknowledged":0}])
        run_loop(self.root,factory,sleep=delays.append,pull=pull,rounds=8)
        self.assertEqual(delays,[30,60,120,240,300,300,2])
        self.assertEqual(factory.call_count,7)
        state=json.loads((self.root/STATUS).read_text())
        self.assertEqual(state["state"],"HEALTHY")
        self.assertNotIn("secret",str(state))
    def test_exclusive_releases(self):
        with exclusive(self.root):
            with self.assertRaises(OSError):
                with exclusive(self.root):pass
        with exclusive(self.root):pass
    @unittest.skipUnless(os.name=="nt","Windows DPAPI only")
    def test_real_dpapi_roundtrip(self):
        raw=b"fixture-not-a-secret"
        encrypted=dpapi(raw)
        self.assertNotEqual(raw,encrypted)
        self.assertEqual(dpapi(encrypted,decrypt=True),raw)
