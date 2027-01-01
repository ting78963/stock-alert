"""Materialize the existing private handoff into the a967 HistoryReader cache format."""
import argparse,base64,gzip,hashlib,json,sqlite3
from pathlib import Path
from datetime import datetime,timezone

def canon(x):return json.dumps(x,sort_keys=True,separators=(",",":"),ensure_ascii=True).encode()
def sha(x):return hashlib.sha256(x).hexdigest()

def convert(root,output):
    root=Path(root);out=Path(output);out.mkdir(parents=True,exist_ok=True)
    db=sqlite3.connect((root/"handoff-index.sqlite3").resolve().as_uri()+"?mode=ro",uri=True)
    db.execute("pragma query_only=on");db.execute("begin")
    try:
        current=dict(db.execute("select key,sha from current where key like 'render/%' order by key"))
        fingerprint=sha(canon(current))
        state=out/"handoff-source-state.json"
        if state.exists() and json.loads(state.read_text(encoding="utf8")).get("fingerprint")==fingerprint:
            return dict(status="UNCHANGED")
        batches=[r[0] for r in db.execute("select id from batches order by rowid")]
        files={};bars={}
        for batch in batches:
            with gzip.open(root/(batch+".jsonl.gz"),"rb") as f:
                for line in f:
                    r=json.loads(line);key=r["key"]
                    if not key.startswith("render/") or current.get(key)!=r["sha256"]:continue
                    if sha(canon(r["value"]))!=r["sha256"]:raise ValueError("source hash")
                    if key.startswith("render/file/"):
                        v=r["value"];raw=base64.b64decode(v["raw_b64"])
                        if sha(raw)!=v["source_sha256"]:raise ValueError("raw hash")
                        files[key[len("render/file/"):]]=(json.loads(raw),sha(raw))
                    elif key.startswith("render/daily/"):
                        v=r["value"];bars[key]=dict(symbol=str(v["symbol"]),day=v["day"],
                            **{k:v[k] for k in ("open","high","low","close")})
        events=[];f15={};vrows={}
        for name,(x,h) in files.items():
            if name.startswith("f15_eod/trajectory_v1/"):
                try:
                    i=x["identity"];key=(i["date"],str(i["stock_id"]).zfill(4),i.get("signal_class"),
                                         str(i.get("recognition_time",""))[:5])
                    raw_time=key[3]
                    minute=any(z.get("minute")==raw_time for z in x.get("trajectory_raw_1m",[]) if isinstance(z,dict))
                    f15[key]=(h,x.get("built_at_taipei"),x.get("causal_anchor",{}).get("recognition_price"),
                               "F15_T0_MINUTE_CLOSE" if minute else "F15_FROZEN_EARLY")
                except (KeyError,TypeError):pass
            elif name.startswith("f15_eod/") and "/" not in name[len("f15_eod/"):]:
                if isinstance(x,dict) and isinstance(x.get("rows"),list):
                    for r in x["rows"]:
                        if not isinstance(r,dict):continue
                        kind=r.get("signal_class") or r.get("class") or r.get("type")
                        sym=r.get("stock_id") or r.get("symbol")
                        if kind=="VCP" and sym:vrows[(x.get("date"),str(sym).zfill(4))]=(r,h)
        for name,(x,h) in files.items():
            if name.startswith("b_live_runner_v2_p1/") and x.get("line_sent") is True:
                day=x.get("date");sym=str(x.get("stock_id","")).zfill(4);kind=x.get("signal_class")
                if not day or not sym or kind not in ("P1","A","B","C"):continue
                rt=x.get("recognition_time");f=f15.get((day,sym,kind,str(rt)[:5]),(None,None,None,None))
                events.append(dict(day=day,symbol=sym,kind=kind,status="FORMAL",time=rt,
                    price=x.get("recognition_price"),published=x.get("line_sent_at_utc"),dry_run=x.get("dry_run"),
                    source="B_ARCHIVE",sha256=h,f15_sha256=f[0],f15_built_at=f[1],
                    f15_proxy_price=f[2],f15_price_basis=f[3]))
        for (day,sym),(v,h) in vrows.items():
            events.append(dict(day=day,symbol=sym,kind="VCP",status="FORMAL",
                time=v.get("recognition_time") or v.get("time"),price=v.get("recognition_price") or v.get("price"),
                published=v.get("line_sent_at_utc"),source="F15_VCP_REPORT",sha256=h))
        for name,(x,h) in files.items():
            if name.startswith("vcp_breakout_suppressed/") and isinstance(x,dict):
                for v in x.values():
                    if not isinstance(v,dict) or not v.get("date") or not v.get("stock_id"):continue
                    events.append(dict(day=v["date"],symbol=str(v["stock_id"]).zfill(4),kind="VCP",
                        status="SILENT",time=v.get("recognition_time"),price=v.get("recognition_price") or v.get("price"),
                        published=None,source="V_SUPPRESSED",sha256=h))
        stamp=datetime.now(timezone.utc).isoformat(timespec="microseconds")
        doc=dict(schema="dot.recognition-history.v1",captured_at=stamp,source="private-handoff",
                 source_fingerprint=fingerprint,events=events,bars=list(bars.values()))
        raw=canon(doc);h=sha(raw);target=out/("history-"+h+".json.gz")
        if not target.exists():
            with target.open("xb") as f:f.write(gzip.compress(raw))
        tmp=state.with_suffix(".tmp");tmp.write_bytes(canon(dict(fingerprint=fingerprint,sha256=h)))
        tmp.replace(state)
        return dict(status="MATERIALIZED",events=len(events),bars=len(bars),sha256=h)
    finally:db.close()
if __name__=="__main__":
    p=argparse.ArgumentParser();p.add_argument("--handoff",required=True);p.add_argument("--output",required=True)
    a=p.parse_args();print(json.dumps(convert(a.handoff,a.output)))
