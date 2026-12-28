"""Versioned local outbox and receiver contract. No network, no service credentials."""
import json
import sqlite3
from engine import canon,digest,ts,ACCOUNTS
from governance_v1 import require,utcnow

KINDS={"dashboard","summary","position","trade","decision","performance","counterfactual",
       "discussion","hypothesis","validation","knowledge","case","strategy","heartbeat","sync_status"}
FORBIDDEN=("password","private_key","service_role","authorization","access_token","api_key","secret")
def safe(v):
    if isinstance(v,dict):
        for k,x in v.items():
            require(not any(s in k.lower() for s in FORBIDDEN),"credential field")
            safe(x)
    elif isinstance(v,list):
        for x in v:safe(x)
def envelope(*,timeline,account,kind,source_id,revision,occurred_at,available_at,scope,payload,clock=utcnow):
    require(timeline in ("HISTORICAL","FORWARD") and account in ACCOUNTS and kind in KINDS,"contract identity")
    require(source_id and revision and scope in ("PUBLIC","BRIEF"),"contract provenance")
    require(not (account.endswith("1") and scope=="BRIEF"),"brief isolation")
    require(ts(occurred_at)<=ts(available_at)<=clock(),"contract time")
    safe(payload)
    ident=digest([timeline,account,kind,source_id,revision])
    body=dict(schema="dot-projection-v1",id=ident,timeline=timeline,account=account,kind=kind,
              source_id=source_id,revision=revision,occurred_at=ts(occurred_at),
              available_at=ts(available_at),scope=scope,payload=payload)
    return dict(body,sha256=digest(body))
def verify(e,clock=utcnow):
    require(e.get("schema")=="dot-projection-v1","schema")
    body={k:v for k,v in e.items() if k!="sha256"}
    require(e.get("sha256")==digest(body),"digest")
    rebuilt=envelope(**{k:e[k] for k in ("timeline","account","kind","source_id","revision",
                    "occurred_at","available_at","scope","payload")},clock=clock)
    require(rebuilt==e,"identity mismatch")
class Store:
    """Use separate files for the publisher and receiver. Roles are local test capabilities."""
    def __init__(self,path,role,clock=utcnow):
        require(role in ("PUBLISHER","RECEIVER","READER","HAMILTON"),"role")
        self.role=role;self.clock=clock;self.db=sqlite3.connect(path)
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS events(id TEXT PRIMARY KEY,sha TEXT NOT NULL,body TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS acks(id TEXT PRIMARY KEY,sha TEXT NOT NULL,at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS inbox(id TEXT PRIMARY KEY,body TEXT NOT NULL);
        """)
        for table in ("events","acks","inbox"):
            for op in ("UPDATE","DELETE"):
                self.db.execute(f"CREATE TRIGGER IF NOT EXISTS {table}_{op} BEFORE {op} ON {table} BEGIN SELECT RAISE(ABORT,'append only'); END")
        self.db.commit()
    def close(self):self.db.close()
    def append(self,e):
        require(self.role in ("PUBLISHER","RECEIVER"),"write denied")
        verify(e,self.clock)
        old=self.db.execute("SELECT sha FROM events WHERE id=?",(e["id"],)).fetchone()
        if old:
            require(old[0]==e["sha256"],"idempotency conflict")
        else:
            self.db.execute("INSERT INTO events VALUES (?,?,?)",(e["id"],e["sha256"],canon(e)));self.db.commit()
        return dict(id=e["id"],sha256=e["sha256"])
    def ack(self,receipt):
        require(self.role=="PUBLISHER","ack denied")
        row=self.db.execute("SELECT sha FROM events WHERE id=?",(receipt["id"],)).fetchone()
        require(row and row[0]==receipt["sha256"],"receipt mismatch")
        self.db.execute("INSERT OR IGNORE INTO acks VALUES (?,?,?)",(receipt["id"],row[0],self.clock()));self.db.commit()
    def pending(self):
        require(self.role=="PUBLISHER","outbox denied")
        return [json.loads(r[0]) for r in self.db.execute("SELECT body FROM events WHERE id NOT IN (SELECT id FROM acks) ORDER BY rowid")]
    def read(self,brief=False):
        require(self.role in ("READER","RECEIVER"),"read denied")
        rows=[json.loads(r[0]) for r in self.db.execute("SELECT body FROM events ORDER BY rowid")]
        return [r for r in rows if brief or r["scope"]=="PUBLIC"]
    def hamilton(self,*,id,text,source_ref,available_at):
        require(self.role=="HAMILTON","inbox denied")
        require(id and text and source_ref and ts(available_at)<=self.clock(),"message provenance")
        body=canon(dict(id=id,text=text,source_ref=source_ref,available_at=ts(available_at),source="Hamilton"))
        old=self.db.execute("SELECT body FROM inbox WHERE id=?",(id,)).fetchone()
        require(not old or old[0]==body,"message conflict")
        self.db.execute("INSERT OR IGNORE INTO inbox VALUES (?,?)",(id,body));self.db.commit()
