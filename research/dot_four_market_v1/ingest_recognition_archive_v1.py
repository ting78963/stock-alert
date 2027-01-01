"""Save a private read-only archive export with the actual local capture timestamp."""
import argparse,gzip,hashlib,json,os,sys
from datetime import datetime,timezone
from pathlib import Path

def main():
    p=argparse.ArgumentParser();p.add_argument("--output",required=True);a=p.parse_args()
    data=json.load(gzip.GzipFile(fileobj=sys.stdin.buffer))
    if set(data)!={"events","bars"}:raise ValueError("archive schema")
    now=datetime.now(timezone.utc).isoformat(timespec="microseconds")
    data.update(schema="dot.recognition-history.v1",captured_at=now,source="read-only-archive-and-daily-ohlcv")
    raw=json.dumps(data,ensure_ascii=False,sort_keys=True,separators=(",",":")).encode()
    sha=hashlib.sha256(raw).hexdigest();out=Path(a.output);out.mkdir(parents=True,exist_ok=True)
    target=out/("history-"+sha+".json.gz")
    if not target.exists():
        with target.open("xb") as f:f.write(gzip.compress(raw))
    temp=out/"latest.tmp";temp.write_text(json.dumps(dict(file=target.name,sha256=sha,captured_at=now)),encoding="utf8")
    os.replace(temp,out/"latest.json")
if __name__=="__main__":main()
