"""Fixed all-signal baseline, separate from the four persistent accounts."""
import argparse
import json
from pathlib import Path
from policy_close_v2 import CloseMarket
from engine import COST, CAPITAL, canon
from run_four import load_surface, simulate

class FixedBaseline(CloseMarket):
    def plan_entry(self,a,signal,t,rows,brief=None):
        sym=signal["symbol"];state=self.state(a)
        if sym in state["positions"] or sym in self.pending[a] or len(set(state["positions"])|set(self.pending[a]))>=5:
            self.record(a,f"{a}:baseline:{signal['id']}",t,sym,"SKIP",0,"固定基準名額不足或已有持股",
                        {"signal_id":signal["id"]})
            return False
        budget=min(5_000_000,state["cash_cents"])
        if budget<=COST["minimum_cents"]:return False
        ident=f"{a}:baseline:{signal['id']}"
        self.record(a,ident,t,sym,"BUY",0,"固定基準接受每筆可執行 B 訊號",
                    {"signal_id":signal["id"],"budget":budget})
        self.pending[a][sym]=dict(id=ident,action="BUY",budget=budget,day=signal["day"],
                                  decision_at=t,signal_id=signal["id"])
        return True
    def rotation_review(self,*args,**kwargs):return None
    def post_close(self,a,day,t,*args,**kwargs):return None

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--surface-db",required=True);p.add_argument("--days",nargs="+",required=True)
    p.add_argument("--proofs");p.add_argument("--output",required=True)
    a=p.parse_args()
    def read(f):return json.loads(Path(f).read_text(encoding="utf-8-sig")) if f else []
    signals,_=load_surface(a.surface_db);proofs=read(a.proofs)
    m=FixedBaseline(":memory:",a.days)
    try:
        res=simulate(m,signals,[],[],{},proofs,active=("B1",))
        output={"executable_fixed_5_slots_D7":res["metrics"]["B1"],
                "status":"EXPLORATORY; first receipt order, 50k initial, D7 exit; no selection filter",
                "unrestricted_signal_statistics":"UNKNOWN without mature verified entry and exit proxies"}
        with Path(a.output).open("x",encoding="utf8") as f:json.dump(output,f,ensure_ascii=False,indent=2)
    finally:m.close()
if __name__=="__main__":main()

