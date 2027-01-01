import base64,glob,hashlib,json,sqlite3,sys
from pathlib import Path
def canon(x):
    return json.dumps(x,sort_keys=True,separators=(",",":"),ensure_ascii=True,default=str).encode()
def export(config):
    root=Path(config["root"]); known=config["known"]; symbols=set()
    def emit(key,value):
        raw=canon(value); h=hashlib.sha256(raw).hexdigest()
        if known.get(key)!=h:
            sys.stdout.buffer.write(canon(dict(key=key,sha256=h,value=value))+b"\n")
    patterns=("f15_eod/*.json","f15_eod/trajectory_v1/*/*.json",
              "b_live_runner_v2_p1/*/*/*signal_event.json","vcp_b_line/*.json",
              "vcp_breakout_suppressed/*.json")
    for pattern in patterns:
        for path in sorted(root.glob(pattern)):
            if not path.is_file() or path.is_symlink():continue
            raw=path.read_bytes()
            try:
                doc=json.loads(raw)
                if isinstance(doc,dict):
                    ident=doc.get("identity") or doc
                    symbol=ident.get("stock_id") or ident.get("symbol")
                    if symbol:symbols.add(str(symbol).zfill(4))
                    for row in doc.get("rows",[]) if isinstance(doc.get("rows",[]),list) else []:
                        symbol=row.get("stock_id") or row.get("symbol")
                        if symbol:symbols.add(str(symbol).zfill(4))
            except (ValueError,TypeError,AttributeError):pass
            emit("render/file/"+path.relative_to(root).as_posix(),
                 dict(raw_b64=base64.b64encode(raw).decode(),source_sha256=hashlib.sha256(raw).hexdigest()))
    db=sqlite3.connect((root/"shared_history_stage_v1.sqlite3").resolve().as_uri()+"?mode=ro",uri=True)
    db.row_factory=sqlite3.Row;db.execute("pragma query_only=on");db.execute("begin")
    try:
        syms=sorted(symbols)
        for i in range(0,len(syms),250):
            chunk=syms[i:i+250];marks=",".join("?" for _ in chunk)
            for row in db.execute("select * from daily_ohlcv where symbol in ("+marks+") order by symbol,day",chunk):
                r=dict(row);emit("render/daily/"+str(r["symbol"])+"/"+r["day"],r)
    finally:db.close()
    p=root/"market_data/taiex_daily.json"
    if p.exists():
        for r in json.loads(p.read_text())["rows"]:emit("render/index/"+r["date"],r)
    sys.stdout.buffer.flush()
if __name__=="__main__":export(_REMOTE_CONFIG)
