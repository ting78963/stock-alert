"""Append-only research governance. No model calls, orders or cloud writes."""
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from engine import ACCOUNTS, TZ, at, ts, canon, digest

REQUIRED=("id","account","strategy","version","source","purpose","control","method",
          "min_samples","sessions","metric","direction","success","failure","counterevidence",
          "cost","risk","efficiency","insufficient","scope")
CASE_FIELDS=("source_account","timeline","cycle","environment","decision","result",
             "counterfactual","success","failure","refutation","version","grade","available_at")
def document(ref):
    import hashlib
    require(isinstance(ref,dict) and ref.get("path") and ref.get("sha256"),"document evidence")
    raw=Path(ref["path"]).read_bytes()
    require(hashlib.sha256(raw).hexdigest()==ref["sha256"],"document hash")
    return json.loads(raw.decode("utf-8-sig"))

def session_window(days):
    calendar=json.loads((Path(__file__).parent/"twse_calendar_2027.json").read_text(encoding="utf-8-sig"))["days"]
    from forward import calendar_2026
    calendar=calendar_2026("2026-01-01")["days"]+calendar
    if not days or days[0] not in calendar:return False
    start=calendar.index(days[0])
    return calendar[start:start+len(days)]==days

def utcnow():return ts(datetime.now(timezone.utc))
def require(ok,msg):
    if not ok:raise ValueError(msg)

class Budget:
    """Shared counters only. No account knowledge or trade data is stored here."""
    def __init__(self,path):
        self.db=sqlite3.connect(path,timeout=15)
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS budget (id TEXT PRIMARY KEY,kind TEXT,day TEXT,week TEXT,tokens INTEGER,hamilton INTEGER);
        CREATE TABLE IF NOT EXISTS seen (sample_hash TEXT PRIMARY KEY,source TEXT NOT NULL);
        CREATE TRIGGER IF NOT EXISTS seen_no_update BEFORE UPDATE ON seen BEGIN SELECT RAISE(ABORT,'append only'); END;
        CREATE TRIGGER IF NOT EXISTS seen_no_delete BEFORE DELETE ON seen BEGIN SELECT RAISE(ABORT,'append only'); END;
        CREATE TRIGGER IF NOT EXISTS budget_no_update BEFORE UPDATE ON budget BEGIN SELECT RAISE(ABORT,'append only'); END;
        CREATE TRIGGER IF NOT EXISTS budget_no_delete BEFORE DELETE ON budget BEGIN SELECT RAISE(ABORT,'append only'); END;
        """)
    def take(self,key,kind,day,tokens=0,hamilton=False):
        week="%04d-W%02d"%datetime.fromisoformat(day).date().isocalendar()[:2]
        self.db.execute("BEGIN IMMEDIATE")
        try:
            old=self.db.execute("SELECT kind,day,week,tokens,hamilton FROM budget WHERE id=?",(key,)).fetchone()
            row=(kind,day,week,tokens,int(hamilton))
            if old:
                require(tuple(old)==row,"budget conflict");self.db.commit();return
            weekrows=self.db.execute("SELECT kind,tokens,hamilton FROM budget WHERE week=?",(week,)).fetchall()
            if kind=="hypothesis":
                require(sum(r[0]==kind for r in weekrows)<4,"weekly hypothesis limit")
            elif kind=="discussion":
                daily=self.db.execute("SELECT COUNT(*) FROM budget WHERE kind='discussion' AND day=?",(day,)).fetchone()[0]
                require(hamilton or (daily<2 and sum(r[0]==kind for r in weekrows)<10),"discussion limit")
                require(sum(r[1] for r in weekrows)+tokens<=100000,"token budget")
            else:raise ValueError("budget kind")
            self.db.execute("INSERT INTO budget VALUES (?,?,?,?,?,?)",(key,*row))
            self.db.commit()
        except BaseException:self.db.rollback();raise
    def mark_seen(self,ids,source):
        for i in ids:self.db.execute("INSERT OR IGNORE INTO seen VALUES (?,?)",(digest(i),source))
        self.db.commit()
    def unseen(self,ids):
        return all(not self.db.execute("SELECT 1 FROM seen WHERE sample_hash=?",(digest(i),)).fetchone() for i in ids)
    def close(self):self.db.close()

class Governance:
    def __init__(self,path,timeline,owner,budget,clock=utcnow):
        require(timeline in ("HISTORICAL","FORWARD"),"timeline")
        require(owner in ACCOUNTS,"owner")
        self.timeline=timeline;self.owner=owner;self.budget=budget;self.clock=clock
        self.db=sqlite3.connect(path);self.db.row_factory=sqlite3.Row
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS config (key TEXT PRIMARY KEY,value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS records (seq INTEGER PRIMARY KEY,id TEXT UNIQUE NOT NULL,
          account TEXT NOT NULL,kind TEXT NOT NULL,at TEXT NOT NULL,payload TEXT NOT NULL);
        CREATE TRIGGER IF NOT EXISTS rec_no_update BEFORE UPDATE ON records BEGIN SELECT RAISE(ABORT,'append only'); END;
        CREATE TRIGGER IF NOT EXISTS rec_no_delete BEFORE DELETE ON records BEGIN SELECT RAISE(ABORT,'append only'); END;
        CREATE TRIGGER IF NOT EXISTS cfg_no_update BEFORE UPDATE ON config BEGIN SELECT RAISE(ABORT,'append only'); END;
        CREATE TRIGGER IF NOT EXISTS cfg_no_delete BEFORE DELETE ON config BEGIN SELECT RAISE(ABORT,'append only'); END;
        """)
        self.db.execute("INSERT OR IGNORE INTO config VALUES ('timeline',?)",(timeline,))
        require(self.db.execute("SELECT value FROM config WHERE key='timeline'").fetchone()[0]==timeline,"timeline mismatch")
        self.db.execute("INSERT OR IGNORE INTO config VALUES ('owner',?)",(owner,))
        require(self.db.execute("SELECT value FROM config WHERE key='owner'").fetchone()[0]==owner,"owner mismatch")
        self.db.commit()
    def close(self):self.db.close()
    def put(self,a,kind,key,payload):
        require(a==self.owner,"account isolation")
        ident=a+":"+kind+":"+key;raw=canon(payload)
        old=self.db.execute("SELECT payload FROM records WHERE id=?",(ident,)).fetchone()
        if old:
            require(old[0]==raw,"immutable conflict");return ident
        self.db.execute("INSERT INTO records(id,account,kind,at,payload) VALUES (?,?,?,?,?)",
                        (ident,a,kind,self.clock(),raw));self.db.commit();return ident
    def get(self,a,kind,key):
        require(a==self.owner,"account isolation")
        r=self.db.execute("SELECT payload FROM records WHERE id=? AND account=? AND kind=?",
                          (a+":"+kind+":"+key,a,kind)).fetchone()
        require(r is not None,"record missing");return json.loads(r[0])
    def list(self,a,kind):
        require(a==self.owner,"account isolation")
        return [json.loads(r[0]) for r in self.db.execute(
            "SELECT payload FROM records WHERE account=? AND kind=? ORDER BY seq",(a,kind))]
    def hypothesis(self,h):
        require(all(k in h for k in REQUIRED),"hypothesis fields")
        require(h["account"]==self.owner and h.get("research_key") and h.get("novelty_ref"),"owner and novelty evidence")
        require(h["success"]>h["failure"] if h["direction"]=="HIGH" else h["success"]<h["failure"],"threshold order")
        require(h["account"] in ACCOUNTS and h["scope"] in ("PUBLIC","BRIEF"),"scope")
        require(not (h["account"].endswith("1") and h["scope"]=="BRIEF"),"brief isolation")
        days=h["sessions"]
        require(len(days)>=20 and session_window(days) and h["min_samples"]>0,"20 sessions and sample floor")
        require(h["direction"] in ("HIGH","LOW") and h["counterevidence"] and h["insufficient"],"falsifiability")
        require(all(h[k] for k in ("source","purpose","control","method","cost","risk","efficiency","strategy","version")),"empty evidence")
        now=self.clock()
        if self.timeline=="FORWARD":
            require(now<at(days[0],"09:00:00"),"register before first session")
            from seal import verify
            require(h.get("seal_path") and h.get("seal_sha256")==verify(h["seal_path"],days[0],
                    h.get("learning_path"),h.get("slots",5)),"sealed policy required")
        for v in self.list(h["account"],"hypothesis"):
            require(v["id"]!=h["id"] and v["research_key"]!=h["research_key"],"duplicate hypothesis")
            require(digest({k:v[k] for k in ("strategy","purpose","control","method")})!=
                    digest({k:h[k] for k in ("strategy","purpose","control","method")}),"duplicate research")
        if h["source"]!="Hamilton":
            self.budget.take(self.timeline+":"+self.owner+":hypothesis:"+h["id"],"hypothesis",
                             datetime.fromisoformat(now).astimezone(TZ).date().isoformat())
        self.put(h["account"],"hypothesis",h["id"],dict(h,registered_at=now,timeline=self.timeline,grade="E0"))
    def validate(self,a,hid,*,samples,metric_value,counterexample,evidence_ref,unseen_ref):
        h=self.get(a,"hypothesis",hid);days=h["sessions"];now=self.clock()
        require(now>=at(days[-1],"13:30:00"),"cycle not completed")
        require(evidence_ref and type(counterexample) is bool,"evidence required")
        require(all(ts(x["available_at"])>=at(x["day"],"09:00:00") for x in samples),"sample availability")
        ids=[x["id"] for x in samples]
        proof=document(evidence_ref)
        require(proof.get("version")==h["version"] and proof.get("sample_ids")==[x["id"] for x in samples]
                and proof.get("metric_value")==metric_value and proof.get("counterexample")==counterexample
                and proof.get("source_ref") and ts(proof["available_at"])<=now,"validation evidence mismatch")
        if self.timeline=="FORWARD":
            att=document(unseen_ref)
            require(h.get("seal_sha256") and att.get("hypothesis")==hid and att.get("sample_ids")==[x["id"] for x in samples]
                    and att.get("source_ref") and ts(att["recorded_at"])<at(days[0],"09:00:00")
                    and self.budget.unseen(ids),"forward unseen evidence required")
            require(all(ts(x["available_at"])>=h["registered_at"] for x in samples),"pre-registration sample")
        require(len(set(ids))==len(ids) and all(x["day"] in days and ts(x["available_at"])<=now for x in samples),"sample clocks")
        used={i for v in self.list(a,"validation") if v["version"]==h["version"] for i in v["sample_ids"]}
        require(not used.intersection(ids),"replayed samples are not independent")
        enough=len(ids)>=h["min_samples"]
        success=metric_value>=h["success"] if h["direction"]=="HIGH" else metric_value<=h["success"]
        failure=metric_value<=h["failure"] if h["direction"]=="HIGH" else metric_value>=h["failure"]
        outcome="INSUFFICIENT" if not enough else "FAIL" if counterexample or failure else "PASS" if success else "INCONCLUSIVE"
        grade="E3" if self.timeline=="FORWARD" and unseen_ref and enough else (
            "E2" if self.timeline=="HISTORICAL" and enough and proof.get("method")=="walk_forward"
            and proof.get("split_ref") else "E1" if self.timeline=="HISTORICAL" else "E0")
        self.budget.mark_seen(ids,self.timeline+":"+h["version"])
        v=dict(hid=hid,version=h["version"],sample_ids=ids,metric_value=metric_value,
               counterexample=counterexample,evidence_ref=evidence_ref,unseen_ref=unseen_ref,
               outcome=outcome,grade=grade,available_at=now)
        self.put(a,"validation",hid,v);return v
    def approve(self,a,version,*,hamilton_ref):
        require(hamilton_ref,"Hamilton approval evidence required")
        return self.put(a,"approval",version,dict(version=version,source=hamilton_ref))
    def promote(self,a,hid,new_version,*,knowledge="I0"):
        h=self.get(a,"hypothesis",hid);v=self.get(a,"validation",hid)
        require(v["grade"]=="E3" and v["outcome"]=="PASS","E3 PASS required")
        require(knowledge in ("I0","I1","I2"),"independence")
        if knowledge!="I0":require(self.list(a,"knowledge"),"shared knowledge evidence required")
        require(new_version!=h["version"],"new version required")
        if a.startswith("B"):self.get(a,"approval",new_version)
        return self.put(a,"promotion",new_version,dict(hid=hid,version=new_version,
            previous=h["version"],grade="E3",independence=knowledge,scope=h["scope"],
            effective="next sealed cycle",evidence=v["evidence_ref"]))
    def share(self,a,case):
        require(all(k in case for k in CASE_FIELDS),"case fields")
        require(case["source_account"]==a and case["timeline"]==self.timeline,"source mismatch")
        require(case["grade"] in ("E0","E1","E2","E3"),"grade")
        require(self.clock()>=ts(case["available_at"])>=at(case["cycle_end"],"13:30:00"),"cycle not finished")
        require(case.get("session_count",0)>=20 and case.get("sessions") and
                session_window(case["sessions"]) and len(case["sessions"])==case["session_count"] and
                case["sessions"][-1]==case["cycle_end"],"full cycle required")
        require(case.get("scope")==("BRIEF" if a.endswith("2") else "PUBLIC"),"scope")
        require(case.get("refutation"),"refutation required")
        return self.put(a,"case",case["id"],dict(case,sha256=digest(case)))
    def receive_case(self,to,case,*,independence="I1"):
        require(case.get("sha256")==digest({k:v for k,v in case.items() if k!="sha256"}),"case digest")
        src=case["source_account"]
        require(to in ACCOUNTS and src in ACCOUNTS and src!=to,"case destination")
        require(self.timeline!="HISTORICAL" or case["timeline"]=="HISTORICAL","future leakage")
        require(not (to.endswith("1") and (src.endswith("2") or case.get("scope")=="BRIEF")),"brief leakage")
        require(ts(case["available_at"])<=self.clock() and self.clock()>=at(case["cycle_end"],"13:30:00"),"not available")
        require(case.get("session_count",0)>=20 and session_window(case.get("sessions",[])) and
                len(case["sessions"])==case["session_count"] and case["sessions"][-1]==case["cycle_end"]
                and independence in ("I1","I2"),"delayed sharing")
        if independence=="I2":require(case.get("joint_ref"),"joint research evidence required")
        return self.put(to,"knowledge",case["id"],dict(case,independence=independence))
    def reserve(self,a,*,grant,topic,scene,day,tokens,hamilton=False,evidence_ref=None):
        require(grant and grant.get("authorized_by")=="Hamilton" and grant.get("id"),"AI authorization BLOCKED")
        require(type(tokens) is int and tokens>0,"token reservation")
        d=datetime.fromisoformat(self.clock()).astimezone(TZ).date()
        require(day==d.isoformat(),"budget day")
        rows=self.list(a,"reservation")
        existing=[r for r in rows if r["scene"]==scene]
        if existing:
            require(existing[0]["topic"]==topic and existing[0]["tokens"]==tokens and existing[0]["grant_id"]==grant["id"],"duplicate scene conflict")
            return self.owner+":reservation:"+scene
        for closed in self.list(a,"discussion_close"):
            if closed["topic"]==topic and closed["closed"] and self.clock()<closed["until"]:
                require(evidence_ref and evidence_ref!=closed["evidence"],"topic cooldown")
        week=d.isocalendar()[:2]
        self.budget.take(self.timeline+":"+a+":discussion:"+scene,"discussion",day,tokens,hamilton)
        return self.put(a,"reservation",scene,dict(scene=scene,topic=topic,day=day,
            week=week,tokens=tokens,grant_id=grant["id"],hamilton=hamilton))
    def message(self,a,scene,*,number,text,evidence,conclusion):
        self.get(a,"reservation",scene)
        require(type(number) is int and 1<=number<=6 and text,"message limit")
        return self.put(a,"message",scene+":"+str(number),dict(scene=scene,number=number,
            text=text,evidence=evidence,conclusion=conclusion))
    def close_discussion(self,a,scene,*,outputs,evidence,conclusion):
        r=self.get(a,"reservation",scene)
        for x in outputs:
            require(isinstance(x,dict) and x.get("kind") in ("HYPOTHESIS","RETIRE","MEASURABLE_CHANGE")
                    and x.get("ref"),"output type")
            kind={"HYPOTHESIS":"hypothesis","RETIRE":"artifact","MEASURABLE_CHANGE":"artifact"}[x["kind"]]
            self.get(a,kind,x["ref"])
        history=[x for x in self.list(a,"discussion_close") if x["topic"]==r["topic"]]
        same=0
        for x in reversed(history):
            if x["evidence"]!=evidence or x["conclusion"]!=conclusion:break
            same+=1
        end=self.clock()
        cooldown=not outputs or same>=2
        until=ts(datetime.fromisoformat(end)+timedelta(days=30)) if cooldown else None
        return self.put(a,"discussion_close",scene,dict(topic=r["topic"],outputs=outputs,
            evidence=evidence,conclusion=conclusion,closed=bool(cooldown),until=until))
    def artifact(self,a,key,*,kind,source,refutation,evidence):
        require(kind in ("RETIRE","MEASURABLE_CHANGE") and source and refutation and evidence,"artifact evidence")
        return self.put(a,"artifact",key,dict(kind=kind,source=source,refutation=refutation,evidence=evidence))
    def hypothesis_budget(self,a):
        d=datetime.fromisoformat(self.clock()).astimezone(TZ).date()
        return sum(1 for h in self.list(a,"hypothesis")
            if datetime.fromisoformat(h["registered_at"]).astimezone(TZ).date().isocalendar()[:2]==d.isocalendar()[:2])
