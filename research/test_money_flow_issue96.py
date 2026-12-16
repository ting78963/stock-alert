"""Issue 96 safety tests. All inputs are synthetic; no network."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from datetime import datetime, timezone, timedelta
from money_flow_budget_v1 import Budget, load_evidence
from money_flow_v1 import reconcile_minute

T=datetime(2026,12,16,9,0,tzinfo=timezone.utc)
def evidence():
    return {"reference":"synthetic-fixture","endpoint":"stock/intraday/trades",
            "account_scope":"fixture","scope_verified":True,"quota_reference":"fixture","peak_reference":"fixture","account_rpm":60,"production_peak_rpm":40,
            "reserve_rpm":10,"total_research_requests":3,"shares_per_unit":1000,
            "verified_at":(T-timedelta(hours=1)).isoformat(),
            "expires_at":(T+timedelta(hours=1)).isoformat()}

class BudgetTests(unittest.TestCase):
    def test_evidence_expiry_and_headroom(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/"e.json"
            p.write_text(json.dumps(evidence()))
            self.assertEqual(load_evidence(p,T.timestamp())["account_rpm"],60)
            with self.assertRaises(ValueError): load_evidence(p,(T+timedelta(hours=2)).timestamp())
            e=evidence()
            e["production_peak_rpm"]=50
            p.write_text(json.dumps(e))
            with self.assertRaises(ValueError): load_evidence(p,T.timestamp())

    def test_restart_cooldown_and_total_budget(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/"budget.sqlite"
            b=Budget(path,evidence())
            self.assertEqual(b.reserve(1000)[0],"reserved")
            b.close()
            b=Budget(path,evidence())
            self.assertEqual(b.reserve(1000)[0],"cooldown")
            with self.assertRaises(ValueError): b.reserve(999)
            self.assertEqual(b.reserve(1006)[0],"reserved")
            b.backoff(1006)
            b.close()
            b=Budget(path,evidence())
            self.assertEqual(b.reserve(1012)[0],"cooldown")
            self.assertEqual(b.reserve(1066)[0],"reserved")
            self.assertEqual(b.reserve(2000)[0],"exhausted")
            b.close()

    def test_exclusive_process_and_crash_release(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/"budget.sqlite"
            b=Budget(path,evidence())
            code=("import sys,json; sys.path.insert(0,sys.argv[1]); "
                  "from money_flow_budget_v1 import Budget; "
                  "b=Budget(sys.argv[2],json.loads(sys.argv[3])); b.close()")
            cmd=[sys.executable,"-c",code,str(Path(__file__).resolve().parent),
                 str(path),json.dumps(evidence())]
            p=subprocess.run(cmd,capture_output=True)
            self.assertNotEqual(p.returncode,0)
            b.close()
            p=subprocess.run(cmd,capture_output=True)
            self.assertEqual(p.returncode,0,p.stderr.decode())

    def test_evidence_cannot_change_budget(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/"budget.sqlite"
            b=Budget(path,evidence())
            b.reserve(1000)
            b.close()
            e=evidence()
            e["total_research_requests"]=100
            with self.assertRaises(ValueError): Budget(path,e)

class ReconciliationTests(unittest.TestCase):
    def test_candle_volume_never_proves_count(self):
        a=reconcile_minute("2330",T,2000,"2330",T,2,1000)
        self.assertEqual(a["status"],"volume_match_count_unverified")
        self.assertFalse(a["count_verified"])
        self.assertEqual(reconcile_minute("2330",T,1000,"2330",T,2,1000)["status"],"volume_mismatch")
        self.assertEqual(reconcile_minute("2330",T,0,"6166",T,0,1000)["status"],"invalid")


class CrashRecoveryTests(unittest.TestCase):
    def test_checkpoint_concurrent_then_killed(self):
        from money_flow_fugle_probe_v1 import checkpoint_lock
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/"cursor.json"
            code=("import sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); "
                  "from money_flow_fugle_probe_v1 import checkpoint_lock; "
                  "ctx=checkpoint_lock(Path(sys.argv[2])); ctx.__enter__(); "
                  "print('locked',flush=True); sys.stdin.read()")
            child=subprocess.Popen([sys.executable,"-c",code,str(Path(__file__).resolve().parent),str(path)],
                                   stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
            try:
                self.assertEqual(child.stdout.readline().strip(),"locked")
                with self.assertRaises(ValueError):
                    with checkpoint_lock(path): pass
            finally:
                child.kill()
                child.communicate(timeout=10)
            with checkpoint_lock(path):
                self.assertTrue(Path(str(path)+".lease.sqlite").exists())

    def test_unknown_headroom_is_zero(self):
        from money_flow_budget_v1 import safe_headroom
        self.assertEqual(safe_headroom(600,None,50,True),0)
        self.assertEqual(safe_headroom(600,200,50,False),0)
        self.assertEqual(safe_headroom(600,200,50,True),350)
        self.assertEqual(safe_headroom(600,590,50,True),0)
