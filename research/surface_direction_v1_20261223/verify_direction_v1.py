"""Run against Surface installed source and SQLite, without writes or network.
python -B verify_direction_v1.py <installed research directory> <research.sqlite>
"""
import json, sys
from pathlib import Path
from datetime import datetime, timezone
from decimal import Decimal
from types import ModuleType

def load(path, name):
    m=ModuleType(name)
    exec(compile(path.read_text(encoding="utf-8"),str(path),"exec"),m.__dict__)
    return m

def main():
    if len(sys.argv)!=3:raise SystemExit(__doc__)
    root=Path(sys.argv[1]);db=Path(sys.argv[2]);here=Path(__file__).parent
    sys.path.insert(0,str(root))
    import money_flow_xq_v1 as old
    import money_flow_chart_cloud_v1 as old_pub
    candidate=load(here/"money_flow_xq_v1.py","money_flow_xq_v1")
    sys.modules["money_flow_xq_v1"]=candidate
    new_pub=load(here/"money_flow_chart_cloud_v1.py","candidate_publisher")
    before=old_pub.revisions(db);after=new_pub.revisions(db)
    assert set(before)==set(after)
    assert all((before[k]!=after[k])==(k[0]>="2026-12-22") for k in before)
    cutoff=datetime.now(timezone.utc);n=0;largest=0;other=0
    for day,symbol in sorted(k for k in before if k[0] in ("2026-12-22","2026-12-23")):
        a=old.projection(db,symbol,day,cutoff);b=candidate.projection(db,symbol,day,cutoff)
        assert a["status"]==b["status"]
        if a["status"]!="OBSERVED_FILL":
            assert a==b;other+=1;continue
        copy=json.loads(json.dumps(b));d=copy.pop("direction_v1")
        for m,point in copy["points"]:point.pop("direction_unknown",None)
        assert copy==a,(day,symbol,"strict changed")
        for g in old.GROUPS:
            known=Decimal(0);gross=Decimal(0);kc=uc=um=0
            for m,v in b["points"]:
                arr=v[g];u=v.get("direction_unknown",{}).get(g)
                if u:
                    assert arr[0] is None and u[2]>0 and Decimal(u[1])>0
                    uc+=u[2];um+=1;gross+=Decimal(u[1]);kc+=arr[2]-u[2]
                    if u[0] is not None:known+=Decimal(u[0])
                elif arr[2]:
                    assert arr[0] is not None;known+=Decimal(arr[0]);kc+=arr[2]
                else:assert arr[0] is None
            q=d["groups"][g]
            assert (q["known_count"],q["unknown_count"],q["unknown_minutes"])==(kc,uc,um)
            assert (Decimal(q["known_net"]) if q["known_net"] is not None else None)==(known if kc else None)
            assert (Decimal(q["unknown_gross"]) if q["unknown_gross"] is not None else None)==(gross if kc+uc else None)
        row=new_pub.projection(db,symbol,day,cutoff)
        assert row["series"]["summary"]["xq"]["direction_v1"]==d
        size=len(json.dumps(row,separators=(",",":"),ensure_ascii=False).encode())
        assert size<=400000,(symbol,size)
        largest=max(largest,size);n+=1
        print("PASS",day,symbol,flush=True)
    assert n>0
    print("PASS",n,"OTHER",other,"MAX_BYTES",largest)
if __name__=="__main__":main()
