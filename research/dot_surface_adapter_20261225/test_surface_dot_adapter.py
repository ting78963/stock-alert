import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from surface_dot_adapter import signal_row, trade_row, quote_proxy, digest

HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parent))
if (HERE/'_test_deps').is_dir(): sys.path.insert(0,str(HERE/'_test_deps'))
from money_flow_dual_replay_v1 import PointInTime
from money_flow_dual_execution_v1 import execution_candidate


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.s=dict(event_id="e",source="B",symbol="2330",trade_day="2026-12-22",digest="d",
            signal_at="2026-12-22T09:10:00+08:00",published_at="2026-12-22T09:10:01+08:00",
            received_at="2026-12-22T09:10:02+08:00")
        t=datetime(2026,12,22,1,10,3,tzinfo=timezone.utc)
        self.q=dict(symbol="2330",date="2026-12-22",isContinuous=True,isTrial=False,
            lastUpdated=int(t.timestamp()*1000000),bids=[dict(price=100,size=2)],
            asks=[dict(price=101,size=3)])
        self.contract=dict(evidence_ref="synthetic-book-contract",size_to_shares=1000,
            book_time_field="lastUpdated",time_unit="us")
        self.limit=dict(evidence_ref="synthetic-limit",locked=False,snapshot_sha256=digest(self.q))
        self.decision=dict(action="BUY",symbol="2330",shares=1000,at=self.s["received_at"])

    def proxy(self,**kw):
        return quote_proxy(self.q,"2026-12-22T09:10:04+08:00",symbol="2330",day="2026-12-22",
            action="BUY",**kw)

    def test_signal_causal_cutoff(self):
        pit=PointInTime([signal_row(self.s)])
        self.assertEqual(pit.before(self.s["received_at"]),[])
        self.assertEqual(len(pit.before("2026-12-22T09:10:03+08:00")),1)

    def test_missing_or_inverted_signal_time(self):
        for change in (dict(received_at=None),dict(published_at="2026-12-22T09:11:00+08:00")):
            pit=PointInTime([signal_row({**self.s,**change})])
            self.assertEqual(len(pit.unknown_ids()),1)

    def test_backfill_not_visible_early(self):
        row=trade_row(dict(day="2026-12-22",symbol="2330",serial=1,revision=0,
            traded="2026-12-22T09:00:00+08:00",observed="2026-12-22T12:00:00+08:00",
            price="100",shares=1000,side="buy"))
        self.assertEqual(PointInTime([row]).before(self.s["received_at"]),[])
        self.assertEqual(execution_candidate(decision=self.decision,observation=row,
            as_of="2026-12-22T12:01:00+08:00"),"UNKNOWN")

    def test_no_contract_or_unbound_limit(self):
        self.assertEqual(self.proxy()["status"],"UNKNOWN")
        self.assertEqual(self.proxy(contract=self.contract,
            limit_evidence={**self.limit,"snapshot_sha256":"wrong"})["status"],"UNKNOWN")

    def test_verified_synthetic_quote_only(self):
        q=self.proxy(contract=self.contract,limit_evidence=self.limit)
        self.assertEqual(q["time_basis"],"quote_snapshot_not_trade")
        self.assertEqual(execution_candidate(decision=self.decision,observation=q,
            as_of="2026-12-22T09:10:04+08:00"),"CANDIDATE_ONLY")
        locked=self.proxy(contract=self.contract,limit_evidence={**self.limit,"locked":True})
        self.assertEqual(execution_candidate(decision=self.decision,observation=locked,
            as_of="2026-12-22T09:10:04+08:00"),"LIMIT_LOCK")
        self.assertEqual(execution_candidate(decision=self.decision,observation=q,
            as_of="2026-12-22T09:10:03+08:00"),"OUTSIDE_WINDOW")

    def test_crossed_or_trial_book(self):
        self.q["bids"][0]["price"]=102
        self.assertEqual(self.proxy(contract=self.contract,
            limit_evidence={**self.limit,"snapshot_sha256":digest(self.q)})["status"],"UNKNOWN")


if __name__=="__main__": unittest.main()

