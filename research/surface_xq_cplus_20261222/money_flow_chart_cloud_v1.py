"""Surface -> private Supabase chart projection. No Fugle, no LINE, no trades.
Run explicitly with existing DPAPI relay profile. SQLite is read-only.
"""
import argparse
import hashlib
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
from money_flow_quote_live_v3 import read as read_quotes
from money_flow_surface_collect_v1 import observed_series
from money_flow_mailbox_v1 import NoRedirect
from money_flow_xq_v1 import projection as xq_projection, VERSION as XQ_VERSION

def projection(path,symbol,day,cutoff):
    verified=read_chart(path,symbol=symbol,day=day,cutoff=cutoff)["items"]
    observed=observed_series(path,symbol=symbol,day=day,cutoff=cutoff)
    valid=[p for p in verified if p["status"]=="complete"]
    provisional=[p for p in observed if p["status"]=="UNVERIFIED"]
    use=valid or provisional
    quotes=read_quotes(path,symbol,day,cutoff)
    xq=xq_projection(path,symbol,day,cutoff) if day>="2026-12-22" else None
    if not use and not quotes and not (xq and xq["status"]=="OBSERVED_FILL" and xq["points"]):return None
    last=use[-1] if use else {"groups":{"large":{},"small":{}},"minute":None};status="complete" if valid else "UNVERIFIED" if provisional else "UNKNOWN"
    field="cumulative_net" if valid else "observed_cumulative_net"
    summary={"status":status,"price":last.get("price"),"known":len(use),
      "large":last["groups"]["large"].get(field),"small":last["groups"]["small"].get(field),
      "large_trend":(last["groups"]["large"].get("trend") or {}).get("state"),
      "small_trend":(last["groups"]["small"].get("trend") or {}).get("state"),
      "market_minute":last["minute"],"last_known_at":max((p["known_at"] for points in (verified,observed) for p in points if p.get("known_at")),default=None),
      "large_observation_status":last["groups"]["large"].get("group_observation_status"),
      "small_observation_status":last["groups"]["small"].get("group_observation_status")}
    result={"items":verified,"observed_series":observed,"summary":summary}
    if day>="2026-12-22":
        result["xq_v1"]=xq
        if xq["points"] and not use:
            summary["price"]=xq["points"][-1][1]["price"]
            summary["known"]=len(xq["points"])
            summary["status"]="UNVERIFIED"
            summary["last_known_at"]=xq["known_at"]
        tail=xq["points"][-1][1] if xq["points"] else {}
        summary["xq"]={"status":xq["status"],**{g:tail.get(g,[None,None])[1]
            for g in ("small","medium","large","extra")}}
        if xq.get("known_at"):
            summary["last_known_at"]=max(summary["last_known_at"] or "",xq["known_at"])
    if quotes:
        result["raw_quotes"]=quotes
        summary["quote_observed_at"]=quotes[-1]["observed_at"]
        summary["last_known_at"]=max(summary["last_known_at"] or "",quotes[-1]["observed_at"])
    return {"trade_day":day,"symbol":symbol,"observed_at":cutoff.isoformat(),"series":result}

def revisions(path):
    from contextlib import closing
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)) as db:
        # A page is projected one minute at a time. Include row counts so a
        # publication made during that page cannot acknowledge the final state.
        db.execute("BEGIN")
        tables={r[0] for r in db.execute("select name from sqlite_master where type='table'")}
        parts={}
        for table,daycol,ts in (("surface_minute_provisional","substr(minute,1,10)","observed"),
                                ("flow_group_chart","substr(minute,1,10)","cutoff"),
                                ("flow_live_quotes","day","observed_at")):
            if table not in tables:continue
            for day,symbol,rev,count in db.execute(
                f"SELECT {daycol},symbol,max({ts}),count(*) FROM {table} GROUP BY 1,2"):
                parts.setdefault((day,symbol),{})[table]=(rev,count)
        return {key:max(v[0] for v in part.values())+"|"+
                hashlib.sha256((json.dumps(part,sort_keys=True)+(XQ_VERSION if key[0]>="2026-12-22" else "")).encode()).hexdigest()
                for key,part in parts.items()}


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

def series_hash(series):
    return hashlib.sha256(json.dumps(series,sort_keys=True,separators=(",",":"),ensure_ascii=False).encode("utf-8")).hexdigest()


def read_projection(mb,day,symbol):
    t=mb.call
    url=t.url.rsplit("/",1)[0]+"/money_flow_chart_projection_v1?"+urlencode({
        "select":"trade_day,symbol,observed_at,series","trade_day":"eq."+day,"symbol":"eq."+symbol,"limit":"1"})
    req=Request(url,headers={"apikey":t.key,"Authorization":"Bearer "+t.token(),"Accept":"application/json"})
    with build_opener(NoRedirect()).open(req,timeout=8) as res:
        raw=res.read(500001)
        if res.status!=200:raise ValueError("cloud_http")
        if len(raw)>500000:raise ValueError("cloud_size")
        result=json.loads(raw)
    if not isinstance(result,list) or len(result)>1:raise ValueError("cloud_shape")
    if not result:return None
    row=result[0]
    if row.get("trade_day")!=day or row.get("symbol")!=symbol:raise ValueError("cloud_identity")
    return row


def known_at(row):
    summary=row["series"].get("summary",{})
    known=summary.get("last_known_at")
    if not known:
        known=max((p["known_at"] for key in ("items","observed_series") for p in row["series"].get(key,[]) if p.get("known_at")),default=None)
    return datetime.fromisoformat(known) if known else None


def publish_verified(mb,row,*,read=read_projection,send=publish):
    existing=read(mb,row["trade_day"],row["symbol"])
    candidate_time=datetime.fromisoformat(row["observed_at"])
    candidate_known=known_at(row)
    if candidate_known is None:raise ValueError("missing_candidate_known_at")
    if existing:
        existing_known=known_at(existing)
        if datetime.fromisoformat(existing["observed_at"])>candidate_time or (existing_known and existing_known>candidate_known):
            raise ValueError("newer_cloud_revision")
        if series_hash(existing["series"])==series_hash(row["series"]):
            return
    send(mb,row)
    actual=read(mb,row["trade_day"],row["symbol"])
    if actual is None:raise ValueError("cloud_no_row")
    if datetime.fromisoformat(actual["observed_at"])!=candidate_time:raise ValueError("cloud_cutoff_mismatch")
    if series_hash(actual["series"])!=series_hash(row["series"]):raise ValueError("cloud_series_mismatch")


class PublicationJournal:
    """One independent local writer; durable per-symbol revision and retry state."""
    def __init__(self,path):
        self.lease=sqlite3.connect(str(path)+".lease",isolation_level=None,timeout=0)
        try:
            self.lease.execute("BEGIN EXCLUSIVE")
            self.db=sqlite3.connect(path,isolation_level=None)
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.execute("""CREATE TABLE IF NOT EXISTS publication(
                day TEXT,symbol TEXT,acked_revision TEXT,failures INTEGER NOT NULL,
                retry_at REAL NOT NULL,last_error TEXT,last_attempt REAL NOT NULL,PRIMARY KEY(day,symbol))""")
        except BaseException:
            self.lease.close()
            raise

    def pending(self,revisions,now):
        jobs=[]
        for (day,symbol),rev in revisions.items():
            state=self.db.execute("SELECT acked_revision,failures,retry_at,last_attempt FROM publication WHERE day=? AND symbol=?",(day,symbol)).fetchone()
            if state and (state[0]==rev or state[2]>now):continue
            jobs.append((day,symbol,rev,state[1] if state else 0,state[3] if state else 0))
        # Current date first, then fair order among ready jobs.
        return sorted(jobs,key=lambda x:(-int(x[0].replace("-","")),x[4],x[3],x[1]))

    def success(self,day,symbol,rev,now):
        self.db.execute("INSERT INTO publication VALUES(?,?,?,0,0,NULL,?) ON CONFLICT(day,symbol) DO UPDATE SET acked_revision=excluded.acked_revision,failures=0,retry_at=0,last_error=NULL,last_attempt=excluded.last_attempt",(day,symbol,rev,now))

    def failure(self,day,symbol,failures,now,reason):
        delay=min(300,15*2**min(failures,5))
        self.db.execute("INSERT INTO publication VALUES(?,?,NULL,?,?,?,?) ON CONFLICT(day,symbol) DO UPDATE SET failures=excluded.failures,retry_at=excluded.retry_at,last_error=excluded.last_error,last_attempt=excluded.last_attempt",(day,symbol,failures+1,now+delay,reason,now))

    def close(self):
        self.db.close();self.lease.close()


CLOUD_REASONS={"cloud_http","cloud_size","cloud_shape","cloud_identity","cloud_no_row",
               "cloud_cutoff_mismatch","cloud_series_mismatch","newer_cloud_revision","missing_candidate_known_at","projection too large"}


def publish_round(path,factory,journal,*,limit=15,now=lambda:datetime.now(timezone.utc),
                  verify=publish_verified,make_projection=projection,discover=revisions):
    count=0;mb=None
    # Prior 12/18 and older snapshots are intentionally not rewritten by this repair.
    dirty={key:rev for key,rev in discover(path).items() if key[0]>="2026-12-21"}
    for day,symbol,rev,failures,_ in journal.pending(dirty,now().timestamp())[:limit]:
        try:
            row=make_projection(path,symbol,day,now())
            if row is None:raise ValueError("projection_empty")
            if mb is None:mb=factory()
            verify(mb,row)
            journal.success(day,symbol,rev,now().timestamp())
            count+=1
            print("CHART_ACK",day,symbol,rev,flush=True)
        except Exception as exc:
            # Don't log secrets, URLs, or response bodies.
            reason=str(exc) if str(exc) in CLOUD_REASONS|{"projection_empty"} else type(exc).__name__
            journal.failure(day,symbol,failures,now().timestamp(),reason)
            print("CHART_RETRY",day,symbol,reason,flush=True)
            if reason=="AuthError":break
    return count


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root");p.add_argument("--loop",action="store_true")
    args=p.parse_args();root=root_path(args.root);path=root/"research.sqlite"
    journal=PublicationJournal(root/"chart-publication.sqlite")
    try:
        # Reacquire credentials as needed without leaking errors or blocking collector.
        cfg,pw=load(root);factory=mailbox_factory(cfg,pw)
        while True:
            try:print("CHART_PUBLISHED",publish_round(path,factory,journal),flush=True)
            except Exception:print("CHART_RETRY_WAIT",flush=True)
            if not args.loop:break
            time.sleep(30)
    finally:journal.close()


if __name__=="__main__":main()

