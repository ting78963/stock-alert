"""Surface -> private Supabase chart projection. No Fugle, no LINE, no trades.
Run explicitly with existing DPAPI relay profile. SQLite is read-only.
"""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import time
from urllib.request import Request, build_opener
from urllib.parse import urlencode
from money_flow_surface_agent_v1 import load, mailbox_factory
from money_flow_windows_v1 import root_path
from money_flow_chart_v1 import read_chart
from money_flow_surface_collect_v1 import observed_series
from money_flow_mailbox_v1 import NoRedirect

def projection(path,symbol,day,cutoff):
    verified=read_chart(path,symbol=symbol,day=day,cutoff=cutoff)["items"]
    observed=observed_series(path,symbol=symbol,day=day,cutoff=cutoff)
    valid=[p for p in verified if p["status"]=="complete"]
    provisional=[p for p in observed if p["status"]=="UNVERIFIED"]
    use=valid or provisional
    if not use:return None
    last=use[-1];status="complete" if valid else "UNVERIFIED"
    field="cumulative_net" if valid else "observed_cumulative_net"
    summary={"status":status,"price":last.get("price"),"known":len(use),
      "large":last["groups"]["large"].get(field),"small":last["groups"]["small"].get(field),
      "large_trend":(last["groups"]["large"].get("trend") or {}).get("state"),
      "small_trend":(last["groups"]["small"].get("trend") or {}).get("state")}
    return {"trade_day":day,"symbol":symbol,"observed_at":cutoff.isoformat(),
       "series":{"items":verified,"observed_series":observed,"summary":summary}}

def revisions(path):
    from contextlib import closing
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)) as db:
        tables={r[0] for r in db.execute("select name from sqlite_master where type='table'")}
        result={}
        for table,ts in (("surface_minute_provisional","observed"),("flow_group_chart","cutoff")):
            if table not in tables:continue
            # timestamps are canonical UTC; trading day is Taipei (09:00-13:30 also same UTC date).
            for day,symbol,rev in db.execute(f"SELECT substr(minute,1,10),symbol,max({ts}) FROM {table} GROUP BY 1,2"):
                result[(day,symbol)]=max(rev,result.get((day,symbol),""))
        return result

def publish(mb,row):
    # reuse scoped transport; never print token or Supabase response body
    t=mb.call
    raw=json.dumps(row,separators=(",",":"),ensure_ascii=False).encode()
    if len(raw)>400000:raise ValueError("projection too large")
    url=t.url.rsplit("/",1)[0]+"/money_flow_chart_projection_v1?"+urlencode({"on_conflict":"trade_day,symbol"})
    req=Request(url,data=raw,method="POST",headers={"apikey":t.key,"Authorization":"Bearer "+t.token(),
       "Content-Type":"application/json","Prefer":"resolution=merge-duplicates,return=minimal"})
    with build_opener(NoRedirect()).open(req,timeout=8) as res:
        if res.status not in (200,201,204):raise ValueError("projection not accepted")

def run_round(path,mb,seen,limit=5,*,send=publish,now=lambda:datetime.now(timezone.utc)):
    count=0
    for (day,symbol),rev in sorted(revisions(path).items(),key=lambda item:(seen.get(item[0],""),item[1])):
        if seen.get((day,symbol))==rev:continue
        if count>=limit:break
        cutoff=now()
        row=projection(path,symbol,day,cutoff)
        if row is None:continue
        send(mb,row)
        seen[(day,symbol)]=rev
        count+=1
    return count

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root");p.add_argument("--loop",action="store_true")
    args=p.parse_args();root=root_path(args.root);path=root/"research.sqlite"
    cfg,pw=load(root);factory=mailbox_factory(cfg,pw);mb=None;seen={}
    while True:
        try:
            if mb is None:mb=factory()
            n=run_round(path,mb,seen)
            print("CHART_PUBLISHED",n,flush=True)
        except Exception:
            mb=None
            print("CHART_RETRY_WAIT",flush=True)
            if not args.loop:raise SystemExit(1)
        if not args.loop:break
        time.sleep(30)

if __name__=="__main__":main()
