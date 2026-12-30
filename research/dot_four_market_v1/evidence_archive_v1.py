"""Local append-only evidence capture. No network or production sender changes."""
import json
import sqlite3
from pathlib import Path
from engine import ts, digest, canon
from governance_v1 import utcnow, require

class Archive:
    def __init__(self,path,clock=utcnow):
        self.clock=clock
        self.db=sqlite3.connect(path)
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS evidence (
          id TEXT PRIMARY KEY, kind TEXT NOT NULL, available_at TEXT NOT NULL,
          digest TEXT NOT NULL, payload TEXT NOT NULL);
        CREATE TRIGGER IF NOT EXISTS evidence_u BEFORE UPDATE ON evidence BEGIN SELECT RAISE(ABORT,'append only'); END;
        CREATE TRIGGER IF NOT EXISTS evidence_d BEFORE DELETE ON evidence BEGIN SELECT RAISE(ABORT,'append only'); END;
        """)
    def close(self):self.db.close()
    def append(self,key,kind,payload):
        h=digest(payload)
        old=self.db.execute("SELECT digest FROM evidence WHERE id=?",(key,)).fetchone()
        if old:
            require(old[0]==h,"immutable evidence conflict")
            return False
        self.db.execute("INSERT INTO evidence VALUES (?,?,?,?,?)",
            (key,kind,self.clock(),h,canon(payload)))
        self.db.commit()
        return True
    def brief(self,*,day,flex,generated_at,published_at,source_ref,version,target):
        now=self.clock()
        require(source_ref and version and flex and
                (target is None or (type(target) in (int,float) and 0<=target<=100)),"brief evidence")
        require(ts(generated_at)<=ts(published_at)<=now,"brief timestamps")
        payload={"flex":flex,"trend":{"waterline":{"target":target}}}
        envelope=dict(day=day,payload=payload,generated_at=ts(generated_at),
            published_at=ts(published_at),available_at=now,source_ref=source_ref,
            version=version,sha256=digest(payload))
        key="brief:"+day+":"+version
        old=self.db.execute("SELECT payload FROM evidence WHERE id=?",(key,)).fetchone()
        if old:
            prior=json.loads(old[0])
            require(all(prior[k]==envelope[k] for k in envelope if k!="available_at"),"brief revision required")
            return prior
        self.append(key,"brief",envelope)
        return envelope
    def bar(self,*,kind,record):
        require(kind in ("bar","index"),"market kind")
        require(record.get("source_ref") and record.get("version") and record.get("day"),"market provenance")
        require(kind=="index" or record.get("symbol"),"symbol")
        require(ts(record["available_at"])<=self.clock(),"future observation")
        from engine import at
        require(ts(record["available_at"])>=at(record["day"],"13:30:00"),"incomplete close")
        key=":".join((kind,record["day"],record.get("symbol","INDEX"),record["version"]))
        return self.append(key,kind,record)
    def export(self,cutoff=None):
        cutoff=ts(cutoff) if cutoff else self.clock()
        out={"briefs":{},"bars":[],"index":[]}
        selected={}
        for kind,raw in self.db.execute("SELECT kind,payload FROM evidence ORDER BY rowid"):
            if kind not in ("brief", "bar", "index"):continue
            r=json.loads(raw)
            if ts(r["available_at"])>cutoff:continue
            if kind=="brief":
                from engine import at
                if ts(r["available_at"])>=at(r["day"],"09:00:00"):continue
                prev=out["briefs"].get(r["day"])
                if not prev or prev["available_at"]<r["available_at"]:out["briefs"][r["day"]]=r
            elif kind in ("bar", "index"):
                key=(kind,r["day"],r.get("symbol","INDEX"))
                if key not in selected or ts(selected[key]["available_at"])<ts(r["available_at"]):selected[key]=r
        for (kind,_,_),r in selected.items():out["bars" if kind=="bar" else "index"].append(r)
        return out
