import unittest
from datetime import datetime, timedelta
from decimal import Decimal
from money_flow_v1 import Ledger, Trade, TPE
from money_flow_quote_audit_v1 import reconcile_closed_session

class QuoteAuditTest(unittest.TestCase):
    def setUp(self):
        self.t = datetime(2026,12,16,13,30,tzinfo=TPE)
        self.observed = self.t + timedelta(seconds=5)
        self.ledger = Ledger()
        self.ledger.add(Trade("2330","1",self.t-timedelta(minutes=1),self.observed,Decimal("100"),1000,"buy"))
        self.ledger.add(Trade("2330","2",self.t,self.observed,Decimal("101"),2000,"unknown"))
        self.quote = {"symbol":"2330","date":"2026-12-16","market":"TSE","isClose":True,
                      "total":{"transaction":2,"tradeVolume":3,"tradeValue":302000,
                               "tradeVolumeAtAsk":1,"tradeVolumeAtBid":2,"time":int(self.t.timestamp()*1e6)},
                      "lastTrade":{"serial":2,"time":int(self.t.timestamp()*1e6),"price":101,"size":2}}
    def audit(self, **kwargs):
        args=dict(symbol="2330",day="2026-12-16",quote_observed_at=self.observed,
                  cutoff=self.observed,shares_per_unit=1000,units_and_scope_verified=True)
        args.update(kwargs)
        return reconcile_closed_session(self.ledger,self.quote,**args)
    def test_match_side_is_separate(self):
        r=self.audit()
        self.assertEqual(r["status"],"aggregate_match")
        self.assertEqual(r["side_differences"]["sell"],-2000)
        self.assertEqual(r["estimated_side_shares"]["unknown"],2000)
        self.assertFalse(r["minute_proof"])
    def test_count_discrepancy(self):
        self.quote["total"]["transaction"]=3
        self.assertEqual(self.audit()["status"],"aggregate_mismatch")
    def test_amount_discrepancy(self):
        self.quote["total"]["tradeValue"]+=1
        self.assertEqual(self.audit()["status"],"aggregate_mismatch")
    def test_volume_discrepancy(self):
        self.quote["total"]["tradeVolume"]=4
        self.assertEqual(self.audit()["status"],"aggregate_mismatch")
    def test_future_quote(self):
        self.assertEqual(self.audit(cutoff=self.t)["status"],"quote_unavailable_as_of")
    def test_unverified_units(self):
        self.assertEqual(self.audit(units_and_scope_verified=False)["status"],"scope_or_units_unverified")
    def test_last_trade_mismatch(self):
        self.quote["lastTrade"]["serial"]=3
        self.assertEqual(self.audit()["status"],"last_trade_mismatch")
    def test_future_revision_ignored(self):
        self.ledger.add(Trade("2330","1",self.t-timedelta(minutes=1),self.observed+timedelta(seconds=1),Decimal("99"),1000,"sell",1))
        self.assertEqual(self.audit()["status"],"aggregate_match")
    def test_not_closed(self):
        self.quote["isClose"]=False
        self.assertEqual(self.audit()["status"],"closed_session_unverified")
    def test_wrong_day(self):
        self.quote["date"]="2026-12-15"
        self.assertEqual(self.audit()["status"],"identity_mismatch")
if __name__=="__main__":
    unittest.main()
