import unittest
from strategy_v2 import screen,hamilton_screen,hamilton_instruction,dota_manage
class Tests(unittest.TestCase):
 def test_future_rows_do_not_change_screen(self):
  h=[dict(day=f'2026-11-{i:02d}',close=100+i,high=102+i,volume_zhang=100) for i in range(1,22)]
  self.assertEqual(screen(h,'2026-12-01',130),screen(h+[dict(day='2026-12-02',close=99999)],'2026-12-01',130))
 def test_manual_rules_fail_closed(self):
  self.assertEqual(hamilton_screen(dict(status='PASS',gates={}))['status'],'REVIEW_REQUIRED')
  self.assertIsNone(hamilton_instruction(None,'s','2026-12-22T10:00:00+08:00'))
  self.assertIsNone(hamilton_instruction(dict(signal_id='s',approved_by='Hamilton',version='v',available_at='2026-12-23T10:00:00+08:00',action='BUY',shares=1000,reason='x'), 's','2026-12-22T10:00:00+08:00'))
 def test_missing_history(self):
  self.assertEqual(screen([],'2026-12-22',100)['status'],'UNKNOWN')
  self.assertEqual(dota_manage([],'2026-12-22',1000)[0],'SKIP')
if __name__=='__main__':unittest.main()
