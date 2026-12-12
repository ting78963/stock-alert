"""Real frozen B recognition; synthetic bars, fake transport and fake LINE.

Usage: python research/offline_b_ws_runner_parity_v1.py REPO WORKER_SOURCE
Run on the base Git source and patched source in separate processes. Compare
the JSON events and runner_rows, leaving the differing remote counts intact.
"""
import contextlib
from datetime import datetime, timedelta
import importlib
import io
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

REPO=Path(sys.argv[1]).resolve()
VARIANT=Path(sys.argv[2]).resolve()
sys.path.insert(0,str(REPO))
TPE=ZoneInfo("Asia/Taipei")
DAY="2026-12-11"

class Venue:
    def __init__(self, w):
        self.w=w;self.remote={};self.acks=[];self.seq=0
    def send(self, data):
        packet=json.loads(data); action=packet["event"]; q=packet.get("data") or {}
        if action=="subscribe":
            self.seq+=1
            row={"id":f"sid-{self.seq}", "symbol":q["symbol"],"channel":"candles"}
            self.remote[row["id"]]=row
            self.acks.append({"event":"subscribed","data":row})
        elif action=="unsubscribe":
            row=self.remote.pop(q["id"],None)
            if row is not None:self.acks.append({"event":"unsubscribed","data":row})
        elif action=="subscriptions":
            self.acks.append({"event":"subscriptions","data":list(self.remote.values())})
        else: raise AssertionError(packet)
    def read(self, msg):
        s=json.dumps(msg)
        self.w["route_message"](s,self) if arg_count(self.w["route_message"])>1 else self.w["route_message"](s)
    def flush(self):
        for _ in range(6):
            # Tests call the connector's offline drain when present; never open a socket.
            writer=self.w.get("drain_ws_control_once")
            if writer is not None:
                while writer(): pass
            while self.acks:self.read(self.acks.pop(0))

def arg_count(fn):return fn.__code__.co_argcount

def profile(i,style):
    if style==0:return 99.0
    if style>=2:
        key=104.0 if style==2 else 105.5
        if i<=10:return 102.0
        if i in (11,14):return key+0.10
        if i in (12,15):return 101.0
        if i<20:return 101.3
        if i<25:return 102.0
        if i<30:return 101.5
        return 103.0
    if i<=10:return 99.0 if i!=3 else 99.5
    if i<15:return 101.0
    if i<20:return 102.0
    if i<25:return 101.5
    if i<30:return 103.0
    return 103.0 + (0.3*(i-31) if i>=31 else 0.0)

def row(i,sid,style):
    t=(datetime.fromisoformat(DAY+"T09:00:00").replace(tzinfo=TPE)+timedelta(minutes=i))
    close=profile(i,style); hi=(100.0 if style==1 else (104.0 if style==2 else 105.5)) if i==3 and style else close+0.07
    return {"date":DAY,"minute":t.strftime("%H:%M:%S"),"stock_id":sid,"symbol":sid,
            "open":close-0.02,"high":hi,"low":close-0.08,"close":close,"volume":100}

def assert_offline(e,args):
    if e in ("socket.connect","socket.getaddrinfo","subprocess.Popen"):raise AssertionError(e+" not allowed")

# No network or subprocess can be called after the single Python harness starts.
sys.addaudithook(assert_offline)
with tempfile.TemporaryDirectory(prefix="b_ws_engine_parity_") as tmp, contextlib.redirect_stdout(io.StringIO()) as captured:
    os.environ["PRODUCTION_STATE_DIR"]=tmp
    os.environ["HOME"]=tmp
    os.environ["AI_MARKET_TOPIC_ENABLED"]="0"
    os.environ.pop("FUGLE_API_KEY",None)
    b=importlib.import_module("fugle_b_live_runner_v2_p1_final")
    def loud_stop(s): raise RuntimeError(s)
    b.stop=loud_stop
    w={"__name__":"offline_worker","__file__":str(REPO/"production_worker_v2_shared_ws.py")}
    exec(compile(VARIANT.read_text(),str(VARIANT),"exec"),w)
    base=datetime.fromisoformat(DAY+"T09:00:00").replace(tzinfo=TPE)
    fixture_clock=[base+timedelta(minutes=1,seconds=1)]
    w["now_tpe"]=lambda:fixture_clock[0]
    b.now_tpe=lambda:fixture_clock[0]
    symbols={"9001":1,"9002":0,"9003":1,"9004":2,"9005":3,"9006":4}
    original=runpy.run_path
    def rp(path,*args,**kwargs):
        ns=original(path,*args,**kwargs)
        if Path(path)==b.CORE:
            ns.update(find_key=lambda:("NO-REAL-KEY","OFFLINE"),
                fetch_prev=lambda key,sid,day:("2026-12-10",100.0,2500.0 if symbols[sid]==4 else 400000.0),
                fetch=lambda key,sid,day:[row(i,sid,symbols[sid]) for i in range(int((fixture_clock[0]-base).total_seconds()//60))],
                adapt=lambda rows,day,sid:rows)
        return ns
    accepted=[]
    def fake_notifier(cmd,check=False):
        assert Path(cmd[1]).name=="line_signal_notifier_v3.py"
        p=Path(cmd[2]); item=json.loads(p.read_text())
        assert "--send" in cmd
        item["line_sent"]=True
        p.write_text(json.dumps(item))
        accepted.append(item.copy())
        return SimpleNamespace(returncode=0)
    w["runner_module"]=lambda:{"Runner":b.Runner}
    w["LINE_SEND"]=True
    venue=Venue(w)
    w["_ws_app"]=venue
    venue.read({"event":"authenticated","data":{}})
    runners={}
    with patch.object(b.runpy,"run_path",rp),patch.object(b.subprocess,"run",fake_notifier):
        # Exercise real launch, startup merge, live worker threads, core F13 and event writer.
        for sid in symbols:
            result=w["launch_b"]({"date":DAY,"stock_id":sid,"discovered_at":"09:00:32",
                                  "source":"FLOW" if sid=="9003" else "SURGE"})
            assert result["launched"]
            runners[sid]=w["_runners"][w["key"](DAY,sid)]
            venue.flush()
        for i in range(1,41):
            fixture_clock[0]=base+timedelta(minutes=i+1,seconds=1)
            for ident, rec in list(venue.remote.items()):
                sid=rec["symbol"]; z=row(i,sid,symbols[sid]); z["date"]=DAY+"T"+z["minute"]+"+08:00"
                venue.read({"event":"data","id":ident,"channel":"candles","data":z})
                q=w["_queues"].get(w["key"](DAY,sid))
                if q is not None:
                    q.join()
                venue.flush()
        assert {x["stock_id"]:x["signal_class"] for x in accepted}=={
            "9001":"P1","9003":"P1","9004":"A","9005":"B","9006":"C"}, accepted
        assert len(accepted)==5
        assert all(x["signal_emitted_at_feed_through"]==x["recognition_time"] for x in accepted)
        assert not runners["9002"].p1sig.exists()
        for sid,r in runners.items():
            if not r.retired:w["retire_runner"](w["key"](DAY,sid),r,reason="offline_close")
        venue.flush()
        out={"events":sorted(accepted,key=lambda x:x["stock_id"]),
             "runner_rows":{s:len(r.rows) for s,r in runners.items()},
             "remote":len(venue.remote),"errors":[l for l in captured.getvalue().splitlines() if "FAIL CLOSED" in l]}
    assert not out["errors"],out["errors"]
print(json.dumps(out,sort_keys=True))
