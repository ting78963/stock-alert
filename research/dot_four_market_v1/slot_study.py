"""Research-only sensitivity study. No additional persistent trading accounts."""
import argparse
import json
from pathlib import Path
from policy_close_v2 import CloseMarket as FourMarket
from engine import canon
from run_four import load_surface, simulate

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--surface-db",required=True);p.add_argument("--days",nargs="+",required=True)
    p.add_argument("--bars",action="append",default=[]);p.add_argument("--output",required=True)
    p.add_argument("--proofs");p.add_argument("--index")
    a=p.parse_args()
    def read(f,default):return json.loads(Path(f).read_text(encoding="utf-8-sig")) if f else default
    signals,_=load_surface(a.surface_db)
    bars=[row for f in a.bars for row in read(f,[])]
    proofs=read(a.proofs,[]); index=read(a.index,[])
    out={}
    for slots in (3,5,7,10):
        m=FourMarket(":memory:",a.days,slots=slots)
        try:
            result=simulate(m,signals,bars,index,{},proofs,active=("A1",))
            metrics=result["metrics"]["A1"]
            cap=sum(1 for d in result["details"]["A1"] if d["intent"].get("reason")=="持股名額已滿")
            marks=[json.loads(r[0]) for r in m.db.execute("SELECT payload FROM dot_marks WHERE account='A1'")]
            conc=[max((p["value_cents"] for p in x["positions"]),default=0)/x["equity_cents"]
                for x in marks if x["equity_cents"] and all(p["value_cents"] is not None for p in x["positions"])]
            out[str(slots)]={"metrics":metrics,"capacity_rejections":cap,
                "max_single_position_fraction":max(conc) if conc else None,
                "missed_profit_from_capacity":"UNKNOWN"}
        finally:m.close()
    target=Path(a.output)
    with target.open("x",encoding="utf8") as f:
        json.dump({"status":"EXPLORATORY; same inputs and rules except slot cap",
                   "scenarios":out},f,ensure_ascii=False,indent=2)
if __name__=="__main__":main()

