"""Tests of the revised close-event policy, using synthetic evidence only."""
import json
import unittest
import tempfile
from pathlib import Path
from engine import at, fee
from policy_close_v2 import CloseMarket
from run_four import force_open
from test_four import fixture

def bars_for(sym,days,values):
    return [dict(symbol=sym,day=d,close=v,available_at=at(d,"14:00:00"),source_ref="synthetic")
            for d,v in zip(days,values)]

def position(m,days,bars,signals,proofs):
    a="B1";sym="1000";t=at(days[0],"09:00:01")
    from engine import known_bars
    m.plan_entry(a,signals[0],t,known_bars(bars,sym,days[0],t))
    m.execute(a,sym,proofs[0]["available_at"],proofs[0])
    return a,sym

class CloseTests(unittest.TestCase):
    def test_edge_reset_and_resume(self):
        days,*_=fixture()
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/"test.db";m=CloseMarket(path,days)
            self.assertTrue(m.edge("B1","STOCK:x",days[0],at(days[0],"23:00:00"),1,-1))
            self.assertFalse(m.edge("B1","STOCK:x",days[1],at(days[1],"23:00:00"),-1,-2))
            m.checkpoint(days[1],at(days[1],"23:00:00"));m.close()
            m=CloseMarket.resume(path)
            try:
                self.assertFalse(m.edge("B1","STOCK:x",days[2],at(days[2],"23:00:00"),-2,-1))
                self.assertFalse(m.edge("B1","STOCK:x",days[3],at(days[3],"23:00:00"),-1,1))
                self.assertTrue(m.edge("B1","STOCK:x",days[4],at(days[4],"23:00:00"),1,-1))
            finally:m.close()
    def test_cycle_net_includes_realized_and_exit_cost(self):
        days,b,s,p,_=fixture();m=CloseMarket(":memory:",days)
        try:
            a,sym=position(m,days,b,s,p);v=m.meta[a][sym]
            v["realized"]=12345
            expected=12345+v["shares"]*10000-fee(v["shares"]*10000,"SELL")-v["basis"]
            self.assertEqual(m.cycle_pnl(a,sym,10000),expected)
        finally:m.close()
    def test_close_10ma_priority_and_next_open(self):
        days,b,s,p,_=fixture();m=CloseMarket(":memory:",days)
        try:
            a,sym=position(m,days,b,s,p)
            history=sorted([r for r in b if r["symbol"]==sym],key=lambda x:x["day"])
            history+=bars_for(sym,[days[1]],[80])
            m.post_close(a,days[1],at(days[1],"23:00:00"),history)
            order=m.pending[a][sym]
            self.assertEqual(order["action"],"SELL")
            self.assertIn("10MA",order["reason"])
            self.assertEqual(order["mode"],"OPEN")
            m.post_close(a,days[1],at(days[1],"23:00:00"),history)
            self.assertEqual(order["id"],m.pending[a][sym]["id"])
        finally:m.close()
    def test_market_cross_and_no_add_conflict(self):
        days,b,s,p,_=fixture();m=CloseMarket(":memory:",days)
        try:
            a,sym=position(m,days,b,s,p)
            prior=sorted([r for r in b if r["symbol"]==sym],key=lambda x:x["day"])[-21:]
            idx=bars_for("INDEX",[r["day"] for r in prior],[99]*20+[100])
            idx+=bars_for("INDEX",[days[1]],[80])
            stock=prior+bars_for(sym,[days[1]],[101.06])
            m.post_close(a,days[1],at(days[1],"23:00:00"),stock,idx)
            self.assertEqual(m.pending[a][sym]["action"],"SELL")
            self.assertIn("大盤",m.pending[a][sym]["reason"])
        finally:m.close()
    def test_profit_flip_cannot_retrigger_same_five_ma_event(self):
        days,b,s,p,_=fixture();m=CloseMarket(":memory:",days)
        try:
            a,sym=position(m,days,b,s,p)
            history=sorted([r for r in b if r["symbol"]==sym],key=lambda x:x["day"])
            history+=bars_for(sym,[days[1]],[101.06])
            m.meta[a][sym]["realized"]=100000
            m.post_close(a,days[1],at(days[1],"23:00:00"),history)
            order=m.pending[a][sym]
            self.assertEqual(order["action"],"SELL")
            m.result(a,order["id"],at(days[1],"23:00:01"),sym,"SELL",0,None,None,"CANCELLED_TEST")
            del m.pending[a][sym]
            m.meta[a][sym]["realized"]=-100000
            history+=bars_for(sym,[days[2]],[101.06])
            m.post_close(a,days[2],at(days[2],"23:00:00"),history)
            self.assertNotIn(sym,m.pending[a])
        finally:m.close()
    def test_expiry_preserves_pending_and_no_release(self):
        days,b,s,p,_=fixture();m=CloseMarket(":memory:",days)
        try:
            a,sym=position(m,days,b,s,p)
            cash=m.state(a)["cash_cents"];qty=m.state(a)["positions"][sym]
            force_open(m,a,days[7],at(days[7],"08:59:00"))
            ident=m.pending[a][sym]["id"]
            self.assertEqual(m.execute(a,sym,at(days[7],"23:00:00"),None),"PENDING")
            force_open(m,a,days[8],at(days[8],"08:59:00"))
            self.assertEqual(m.pending[a][sym]["id"],ident)
            self.assertEqual(m.state(a)["cash_cents"],cash)
            self.assertEqual(m.state(a)["positions"][sym],qty)
        finally:m.close()

if __name__=="__main__":unittest.main()

