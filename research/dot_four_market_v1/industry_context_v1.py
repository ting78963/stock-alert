"""Read-only, time-bounded objective industry facts; never read private proposals."""
import json,sqlite3
from pathlib import Path
from engine import digest,ts
from governance_v1 import require

class IndustryReader:
    def __init__(self,path):self.path=Path(path) if path else None
    def __call__(self,signal,cutoff):
        items=[]
        if self.path and self.path.is_file():
            db=sqlite3.connect(self.path.resolve().as_uri()+"?mode=ro",uri=True)
            db.execute("pragma query_only=on")
            try:
                owner=db.execute("select value from config where key='owner'").fetchone()
                require(owner and owner[0]=="OBJECTIVE","objective journal required")
                for raw,h in db.execute("select body,sha256 from records where kind='objective' "
                    "and available_at<=? and recorded_at<=? order by seq",(ts(cutoff),ts(cutoff))):
                    item=json.loads(raw)
                    require(digest(item)==h,"industry evidence hash")
                    if signal["symbol"] in item.get("symbols",[]) and ts(item["expiry"])>ts(cutoff):
                        items.append(item)
            finally:db.close()
        body=dict(version="dot.industry-context.v1",symbol=signal["symbol"],asof=ts(cutoff),
                  status="AVAILABLE" if items else "UNKNOWN",facts=items)
        return dict(body,sha256=digest(body))

def verify_industry(body,symbol,cutoff):
    require(body["symbol"]==symbol and ts(body["asof"])<=ts(cutoff) and
            digest({k:v for k,v in body.items() if k!="sha256"})==body["sha256"],"industry snapshot")
