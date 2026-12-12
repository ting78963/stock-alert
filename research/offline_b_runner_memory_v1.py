"""Four-arm real B/F13 resource benchmark; synthetic candles, NO live I/O.

Run each worker variant in a fresh Linux process:
  python research/offline_b_runner_memory_v1.py WORKER_SOURCE N [--no-auto-gc]
The optional GC switch isolates reference ownership; use defaults for sizing.
"""
import argparse
import contextlib
from datetime import datetime, timedelta
import gc
import hashlib
import importlib
import json
import os
from pathlib import Path
import resource
import runpy
import sys
import tempfile
import threading
import weakref
from unittest.mock import patch
from zoneinfo import ZoneInfo

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
DAY = "2026-12-11"
BASE = datetime.fromisoformat(DAY + "T09:00:00").replace(tzinfo=ZoneInfo("Asia/Taipei"))


def offline_guard(event, args):
    if event in ("socket.connect", "socket.getaddrinfo", "subprocess.Popen"):
        raise RuntimeError(f"Offline replay forbids {event}")


class Venue:
    def __init__(self, worker):
        self.worker = worker
        self.remote = {}
        self.acks = []
        self.sequence = 0
        self.discarded = 0
        self.handler = worker["route_message"]
        self.with_epoch = self.handler.__code__.co_argcount > 1

    def send(self, wire):
        msg = json.loads(wire)
        arg = msg["data"]
        match msg["event"]:
            case "subscribe":
                self.sequence += 1
                ident = f"ack-{self.sequence}"
                rec = dict(arg, id=ident)
                self.remote[ident] = rec
                self.acks.append(dict(event="subscribed", data=rec))
            case "unsubscribe":
                rec = self.remote.pop(arg["id"], None)
                if rec:
                    self.acks.append(dict(event="unsubscribed", data=rec))
            case "subscriptions":
                self.acks.append(dict(event="subscriptions", data=list(self.remote.values())))
            case _:
                raise AssertionError(msg)

    def read(self, msg):
        wire = json.dumps(msg)
        if self.with_epoch:
            self.handler(wire, self)
        else:
            self.handler(wire)

    def flush(self):
        writer = self.worker.get("drain_ws_control_once")
        while True:
            if writer:
                while writer():
                    pass
            if not self.acks:
                break
            for msg in self.acks[:]:
                self.read(msg)
            self.acks.clear()


def close_for(i, style):
    if style == 0:
        return 99.0
    if style >= 2:
        key = 104.0 if style == 2 else 105.5
        if i <= 10: return 102.0
        if i in (11, 14): return key + 0.10
        if i in (12, 15): return 101.0
        if i < 20: return 101.3
        if i < 25: return 102.0
        if i < 30: return 101.5
        return 103.0
    if i <= 10: return 99.0 if i != 3 else 99.5
    if i < 15: return 101.0
    if i < 20: return 102.0
    if i < 25: return 101.5
    if i < 30: return 103.0
    return 103.0 + (0.3 * (i - 31) if i >= 31 else 0.0)


def bar(i, sid):
    style = {"9000": 1, "9002": 1, "9003": 2, "9004": 3, "9005": 4}.get(sid, 0)
    time = (BASE + timedelta(minutes=i)).strftime("%H:%M:%S")
    close = close_for(i, style)
    hi = (100.0 if style == 1 else (104.0 if style == 2 else 105.5)) if i == 3 and style else close + 0.07
    return dict(date=DAY, minute=time, stock_id=sid, symbol=sid,
                open=close - 0.02, high=hi, low=close - 0.08, close=close, volume=100)


def vm():
    data = {}
    for name, keys in (("status", {"VmRSS", "VmHWM", "Threads"}),
                       ("smaps_rollup", {"Pss", "Private_Dirty", "Anonymous"})):
        with open(f"/proc/self/{name}") as stream:
            for line in stream:
                key, _, value = line.partition(":")
                if key in keys:
                    data[key] = int(value.split()[0])
    data["ru_maxrss"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return data


def measure(t, w, refs, venue):
    alive = alive_retired = retained_bars = retained_unregistered_bars = 0
    for sid, ref in refs.items():
        runner = ref()
        if runner is None:
            continue
        alive += 1
        retained_bars += len(runner.rows)
        if w["_runners"].get(w["key"](DAY, sid)) is not runner:
            alive_retired += 1
            retained_unregistered_bars += len(runner.rows)
    stats = gc.get_stats()
    return dict(t=t, **vm(), live_index=len(w["_runners"]), weak_alive=alive,
                alive_retired=alive_retired, retained_bars=retained_bars,
                retained_unregistered_bars=retained_unregistered_bars, tracked=len(gc.get_objects()),
                gc_collections=[x["collections"] for x in stats], remote=len(venue.remote),
                queue=sum(q.qsize() for q in w["_queues"].values()))


def replay(source, n, diagnostic):
    clock = [BASE + timedelta(minutes=1, seconds=1)]
    w = {"__name__": "offline_worker", "__file__": str(REPO / "production_worker_v2_shared_ws.py")}
    b = importlib.import_module("fugle_b_live_runner_v2_p1_final")
    exec(compile(source.read_text(), str(source), "exec"), w)
    w["LINE_SEND"] = True
    w["now_tpe"] = lambda: clock[0]
    original = runpy.run_path
    def no_external(path, *a, **kw):
        ns = original(path, *a, **kw)
        if Path(path) == w["BR"]:
            ns["Runner"].__init__.__globals__["now_tpe"] = lambda: clock[0]
        elif Path(path) == b.CORE:
            ns.update(find_key=lambda:("OFFLINE", "OFFLINE"),
                      fetch_prev=lambda key,sid,day:("2026-12-10", 100.0, 2500.0 if sid == "9005" else 400000.0),
                      fetch=lambda key,sid,day:[bar(i, sid) for i in range(int((clock[0]-BASE).total_seconds() // 60))],
                      adapt=lambda rows,day,sid:rows)
        return ns

    events = []
    def notify(cmd, check=False):
        assert Path(cmd[1]).name == "line_signal_notifier_v3.py" and "--send" in cmd
        p = Path(cmd[2])
        item = json.loads(p.read_text())
        item["line_sent"] = True
        p.write_text(json.dumps(item))
        events.append(item)
        return type("Completed", (), {"returncode": 0})()

    venue = Venue(w)
    w["_ws_app"] = venue
    venue.read(dict(event="authenticated", data={}))
    refs = {}
    buckets = {i: [] for i in range(271)}
    closes = {i:[] for i in range(271)}
    for j in range(n):
        sid = str(9000+j)
        if j < 6:
            start, end = 1, 42
        else:
            # Full session (accelerated): recurring waves and deliberate open/late bursts.
            start = 1 if j % 6 == 0 else 225 if j % 6 == 1 else 2 + (j * 17 % 246)
            end = min(270, start+8+j%11)
        buckets[start].append(sid)
        closes[end].append(sid)

    samples = [measure(-1, w, refs, venue)]
    active_seen = hashlib.sha256()
    starts = 0
    elapsed_begin = __import__("time").monotonic()
    cpu_begin = __import__("time").process_time()
    if diagnostic:
        gc.disable()
    with patch.object(b.runpy, "run_path", no_external), patch.object(b.subprocess, "run", notify):
        for minute in range(1, 271):
            clock[0] = BASE + timedelta(minutes=minute, seconds=1)
            for sid in buckets[minute]:
                res = w["launch_b"](dict(stock_id=sid,date=DAY,discovered_at=clock[0].strftime("%H:%M:%S"),
                                          source="FLOW" if sid=="9002" else "SURGE"))
                assert res.get("launched"),res
                starts += 1
                refs[sid] = weakref.ref(w["_runners"][w["key"](DAY,sid)])
                venue.flush()
            if buckets[minute]:
                samples.append(measure(minute, w, refs, venue))
            # Every completed minute for each remotely subscribed symbol, including stale ones.
            i = minute-1
            for ident, rec in list(venue.remote.items()):
                sid = rec["symbol"]
                row = bar(i, sid)
                row["date"] = f"{DAY}T{row['minute']}+08:00"
                key = w["key"](DAY,sid)
                q = w["_queues"].get(key)
                if q is None:
                    venue.discarded += 1
                else:
                    active_seen.update(json.dumps(row,sort_keys=True).encode())
                venue.read(dict(event="data", id=ident, channel="candles", data=row))
                if q is not None:
                    q.join()
                    del q
                venue.flush()
            if closes[minute] or minute % 5 == 0:
                samples.append(measure(minute,w,refs,venue))
            for sid in closes[minute]:
                k = w["key"](DAY,sid)
                owner = w["_runners"].get(k)
                if owner is not None:
                    w["retire_runner"](k,owner,reason="offline_close")
                del owner
            venue.flush()
        for th in threading.enumerate():
            if th is not threading.main_thread():
                th.join(timeout=10)
    cpu = __import__("time").process_time() - cpu_begin
    elapsed = __import__("time").monotonic() - elapsed_begin
    before = measure(271,w,refs,venue)
    ncol = gc.collect()
    after = measure(272,w,refs,venue)
    assert len(events)==5 and {e["signal_class"] for e in events} == {"P1","A","B","C"}, events
    assert starts==n and after["live_index"]==after["weak_alive"]==0 and after["Threads"]==1
    return dict(N=n, diagnostic=diagnostic, starts=starts, peak={k:max(s[k] for s in samples)
                for k in ("VmHWM","VmRSS","Pss","Private_Dirty","tracked","Threads","live_index","remote",
                          "alive_retired","retained_unregistered_bars","queue")},
                cpu_s=cpu, elapsed_s=elapsed, gc_collected=ncol, before=before, after=after,
                samples=samples, events=sorted(events,key=lambda e:e["stock_id"]), input_digest=active_seen.hexdigest(),
                retired_frames=venue.discarded)


if __name__ == "__main__":
    p=argparse.ArgumentParser()
    p.add_argument("worker_source",type=Path)
    p.add_argument("symbols",type=int)
    p.add_argument("--no-auto-gc",action="store_true")
    a=p.parse_args()
    sys.addaudithook(offline_guard)
    with tempfile.TemporaryDirectory(prefix="offline_b_memory_") as tmp, open(os.devnull,"w") as mute, contextlib.redirect_stdout(mute):
        os.environ.update(PRODUCTION_STATE_DIR=tmp,HOME=tmp,AI_MARKET_TOPIC_ENABLED="0")
        os.environ.pop("FUGLE_API_KEY",None)
        out=replay(a.worker_source,a.symbols,a.no_auto_gc)
    print(json.dumps(out,sort_keys=True))
