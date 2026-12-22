"""Offline tests for the Surface long policy. No provider requests."""
import tempfile, unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
import money_flow_long_policy_v1 as p

class PolicyTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory()
  self.path=Path(self.tmp.name)/"budget.sqlite"
  self.limit=patch.object(p,"ceiling",return_value=3);self.limit.start()
  self.notify=patch.object(p,"notify");self.notify.start()
  self.b=p.LongBudget(self.path,p.POLICY)
 def tearDown(self):
  self.b.close();self.limit.stop();self.notify.stop();self.tmp.cleanup()
 def test_rolling_and_restart(self):
  self.assertEqual(self.b.reserve(1000)[0],"reserved")
  self.assertEqual(self.b.reserve(1021)[0],"reserved")
  self.assertEqual(self.b.reserve(1042)[0],"reserved")
  self.assertEqual(self.b.reserve(1060)[0],"cooldown")
  self.b.close();self.b=p.LongBudget(self.path,p.POLICY)
  self.assertEqual(self.b.reserve(1061)[0],"cooldown")
  self.assertEqual(self.b.reserve(1062.01)[0],"reserved")
 def test_429_persists_and_honors_retry_after(self):
  with patch.object(p.time,"time",return_value=1000):
   self.b.reserve(1000);self.b.on_429("120")
  cap,blocked=self.b.db.execute("SELECT cap,blocked_until FROM rate_state JOIN budget USING(id)").fetchone()
  self.assertEqual(cap,1);self.assertGreaterEqual(blocked,1120)
  self.b.close();self.b=p.LongBudget(self.path,p.POLICY)
  self.assertEqual(self.b.reserve(1100)[0],"cooldown")
 def test_three_and_production_never_raise(self):
  with patch.object(p.time,"time",return_value=1000):
   for i in range(3):
    self.b.last_seq=None;self.b.on_429()
   self.b.on_429(production=True)
  cap=self.b.db.execute("SELECT cap FROM rate_state").fetchone()[0]
  self.assertLessEqual(cap,100)
 def test_clock_rollback(self):
  self.b.reserve(1000)
  with self.assertRaises(ValueError):self.b.reserve(999)
 def test_calendar_boundaries(self):
  self.limit.stop()
  try:
   for text,expected in [("2026-12-22T08:30:00+08:00",300),
     ("2026-12-22T09:00:00+08:00",400),("2026-12-22T13:30:00+08:00",450),
     ("2026-12-25T10:00:00+08:00",450),("2026-12-26T10:00:00+08:00",450)]:
    self.assertEqual(p.ceiling(datetime.fromisoformat(text).timestamp()),expected)
  finally:self.limit.start()
 def test_stage_offline_start_and_guard(self):
  with tempfile.TemporaryDirectory() as td:
   base=Path(td);root=base/"long-policy";root.mkdir()
   policy=root/"policy.json";policy.write_text(__import__("json").dumps(p.POLICY))
   with patch.multiple(p,BASE=base,ROOT=root,POLICY_PATH=policy), \
        patch.object(p.surface,"Budget",p.LongBudget), \
        patch.object(p.pilot,"key_load",return_value="offline-placeholder"), \
        patch.object(p.pilot,"health") as local, patch.object(p,"health",return_value={}):
    day=datetime.now(p.TPE).date().isoformat()
    p.bind_day(day)
    s=p.LongStage(day)
    try:
     s.guard()
     local.assert_called_with(require_relay=True,relay_root=base)
     self.assertEqual(s.provider.budget.db.execute("SELECT used FROM budget").fetchone()[0],0)
    finally:s.close()
 def test_raise_requires_evidence(self):
  with self.assertRaises(ValueError):self.b.review_raise({})
 def test_retry_after(self):
  self.assertEqual(p.retry_seconds("90",1000),90)
  self.assertEqual(p.retry_seconds("invalid",1000),0)

if __name__=="__main__":unittest.main()


