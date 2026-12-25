import sys
import unittest
import hashlib
import json
from pathlib import Path
HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parent))
if (HERE/"_test_deps").is_dir(): sys.path.insert(0,str(HERE/"_test_deps"))
from money_flow_dual_replay_v1 import build_commitment,digest
from money_flow_dual_accounts_v1 import DualAccounts
from daily_proxy import Sessions,d0_print,daily_price,execute
from f15_daily_adapter import adapt_f15

def t(day,clock): return f"2026-12-{day:02d}T{clock}+08:00"

class ProxyTests(unittest.TestCase):
    def setUp(self):
        self.days=[22,23,24]
        self.cal=Sessions([dict(day=f"2026-12-{d}",open_at=t(d,"09:00:00"),
            close_at=t(d,"13:30:00")) for d in self.days],evidence_ref="fixture",complete=True)
        self.signal=dict(id="s",kind="signal",symbol="2330",trade_day="2026-12-22",
            signal_at=t(22,"09:00:00"),published_at=t(22,"09:00:01"),received_at=t(22,"09:00:02"),
            event_time=t(22,"09:00:00"),available_at=t(22,"09:00:02"),source_evidence="fixture")
        self.trade=dict(id="p",kind="trade",symbol="2330",revision=0,price="100",shares=1000,
            event_time=t(22,"09:01:01"),available_at=t(22,"09:01:02"),source_evidence="fixture",
            origin="LIVE",origin_evidence="fixture")
        self.bar=dict(symbol="2330",day="2026-12-23",open_cents=10100,close_cents=10200,
            open_available_at=t(23,"09:00:02"),close_available_at=t(23,"13:30:02"),
            complete=True,source_evidence="fixture")
        self.strategy={"version":"fixture"}
        self.cost=dict(version="fixture",buy_bps=10,sell_bps=40,minimum_cents=0)
        self.accounts=DualAccounts(capital_cents=100000000)

    def tearDown(self): self.accounts.close()

    def seal(self,day):
        return build_commitment(trade_day=f"2026-12-{day}",locked_at=t(day,"08:00:00"),
            engine_sha256="a"*64,seed=1,common_rules=dict(cost_policy=self.cost),
            accounts={a:dict(strategy=self.strategy,knowledge=[]) for a in ("DOTA","DOTB")},prior_manifest=[])

    def decision(self,day=22,mode="D0_PRINT",action="BUY",shares=1000):
        return dict(id=f"{day}-{mode}-{action}",at=t(day,"09:01:00"),symbol="2330",action=action,
            shares=shares,mode=mode,signal_id="s",entry_refs=["s"],strategy_hash=digest(self.strategy))

    def run_order(self,d,asof,trades=(),bars=(),account="DOTA",evidence=None,final=False):
        day=int(d["at"][8:10]);seal=self.seal(day)
        return execute(self.accounts,account=account,seal=seal,engine_sha256="a"*64,
            expected_sha256=seal["sha256"],decision=d,evidence_rows=evidence or [self.signal],
            trades=trades,bars=bars,sessions=self.cal,as_of=asof,final=final)

    def test_delayed_and_backfilled_print(self):
        d=self.decision()
        self.assertEqual(d0_print(d,[self.trade],sessions=self.cal,as_of=t(22,"09:01:01"))["status"],"PENDING")
        self.assertEqual(d0_print(d,[{**self.trade,"origin":"BACKFILL"}],sessions=self.cal,
            as_of=t(22,"13:30:00"))["status"],"UNKNOWN")
        self.assertEqual(d0_print(d,[{**self.trade,"locked":True}],sessions=self.cal,
            as_of=t(22,"09:02:00"))["status"],"REJECTED_LOCK_OR_HALT")
        unverified={**self.trade,"origin":"UNKNOWN"}
        self.assertEqual(d0_print(d,[unverified],sessions=self.cal,as_of=t(22,"09:02:00"))["status"],"PENDING")
        self.assertEqual(d0_print(d,[unverified],sessions=self.cal,as_of=t(22,"09:02:00"),
            audit_unverified=True)["status"],"HISTORICAL_PROXY_ONLY")

    def test_close_and_next_open(self):
        d=self.decision(23,"PRE_CLOSE","SELL"); d["at"]=t(23,"13:00:00")
        self.assertEqual(daily_price(d,[self.bar],sessions=self.cal,as_of=t(23,"13:29:00"))["status"],"PENDING")
        self.assertEqual(daily_price(d,[self.bar],sessions=self.cal,as_of=t(23,"13:31:00"))["price_cents"],10200)
        post={**d,"mode":"POST_CLOSE","at":t(23,"13:31:00")}
        b={**self.bar,"day":"2026-12-24","open_available_at":t(24,"09:00:02")}
        self.assertEqual(daily_price(post,[b],sessions=self.cal,as_of=t(24,"09:00:03"))["price_cents"],10100)
        self.assertEqual(daily_price(post,[],sessions=self.cal,as_of=t(24,"09:01:00"))["status"],"UNKNOWN")

    def test_future_bar_rejected(self):
        bar=dict(id="b",kind="daily_bar",symbol="2330",event_time=t(23,"13:30:00"),
            available_at=t(23,"13:30:02"),complete=True,source_evidence="fixture")
        d={**self.decision(23,"PRE_CLOSE"),"entry_refs":["s","b"]}
        with self.assertRaises(ValueError): self.run_order(d,t(23,"13:31:00"),bars=[self.bar],evidence=[self.signal,bar])
        post={**d,"mode":"POST_CLOSE","at":t(23,"13:31:00")}
        self.assertEqual(self.run_order(post,t(23,"13:32:00"),evidence=[self.signal,bar])["status"],"PENDING")

    def test_cross_day_isolation_cost_and_idempotency(self):
        d=self.decision()
        fill=self.run_order(d,t(22,"09:02:00"),[self.trade])
        self.assertEqual(fill["status"],"SIMULATED_FILL")
        self.assertEqual(fill["cost_cents"],10000)
        self.assertEqual(self.run_order(d,t(22,"09:03:00"),[self.trade]),fill)
        self.assertEqual(self.accounts.state("DOTB")["positions"],{})
        sell={**self.decision(23,"PRE_CLOSE","SELL"),"at":t(23,"13:00:00")}
        out=self.run_order(sell,t(23,"13:31:00"),bars=[self.bar])
        self.assertEqual(out["status"],"SIMULATED_FILL")
        self.assertEqual(self.accounts.state("DOTA")["positions"],{})
        self.assertGreater(self.accounts._accounts["DOTA"].performance()["realized_net_cents"],0)
        with self.assertRaises(ValueError): self.run_order({**d,"shares":500},t(22,"09:02:00"),[self.trade])

    def test_pending_hold_and_missing_window(self):
        d=self.decision()
        self.assertEqual(self.run_order(d,t(22,"09:01:00"))["status"],"PENDING")
        with self.assertRaises(ValueError): self.run_order(d,t(22,"09:02:00"),final=True)
        self.assertEqual(self.run_order(d,t(22,"13:30:00"),final=True)["status"],"UNKNOWN_OR_UNFILLED")
        hold={**self.decision(23,"PRE_CLOSE","SKIP",0),"at":t(23,"12:00:00")}
        self.assertEqual(self.run_order(hold,t(23,"12:00:00"))["status"],"NO_TRADE")

    def test_equal_costs_and_determinism(self):
        d=self.decision()
        a=self.run_order(d,t(22,"09:02:00"),[self.trade],account="DOTA")
        b=self.run_order(d,t(22,"09:02:00"),[self.trade],account="DOTB")
        self.assertEqual(a,b)

    def test_f15_requires_verified_artifact_and_actual_release(self):
        obj=dict(schema="f15_trajectory_v1",identity=dict(date="2026-12-23",stock_id="2330"),
            built_at_taipei=t(23,"14:00:00"),trajectory_raw_1m=[
                dict(minute="09:00",open=101),dict(minute="13:30",close=102)])
        raw=json.dumps(obj).encode()
        manifest=dict(sha256=hashlib.sha256(raw).hexdigest(),evidence_ref="fixture",
            session_complete=True,price_endpoints_verified=True,available_at=t(23,"14:01:00"),
            open_minute="09:00",close_minute="13:30")
        result=adapt_f15(raw,manifest,self.cal)
        self.assertEqual(result["status"],"ADAPTED")
        self.assertEqual(result["bar"]["open_available_at"],"2026-12-23T06:01:00.000000+00:00")
        self.assertEqual(adapt_f15(raw,{**manifest,"available_at":t(23,"13:31:00")},self.cal)["status"],"UNKNOWN")
        self.assertEqual(adapt_f15(raw,{**manifest,"sha256":"wrong"},self.cal)["status"],"UNKNOWN")
        self.assertEqual(adapt_f15(raw,{**manifest,"session_complete":False},self.cal)["status"],"UNKNOWN")

if __name__=="__main__": unittest.main()

