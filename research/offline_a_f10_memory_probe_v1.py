"""Isolated capacity research; real A F10 method/SQLite, synthetic histories."""
import argparse
from array import array
from datetime import datetime, timedelta
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from time import process_time as cpu

def deny(event,args):
    if event in ('socket.connect','socket.getaddrinfo','subprocess.Popen'):
        raise AssertionError(event)

def usage():
    out = {}
    for lb, path in [('rss','status'),('pss','smaps_rollup')]:
        for s in Path(f'/proc/self/{path}').read_text().splitlines():
            if s.startswith('VmRSS:' if lb == 'rss' else 'Pss:'):
                out[lb]=int(s.split()[1])
    return out

class CompactPoints:
    __slots__=('times','vol')
    def __init__(self, points):
        self.times=tuple(sys.intern(str(t)) for t,_ in points)
        self.vol=array('d',(float(v) for _,v in points))
    def __len__(self):
        return len(self.times)
    def __iter__(self):
        return zip(self.times,self.vol)
    def __getitem__(self,i):
        return self.times[i],self.vol[i]

a=argparse.ArgumentParser()
a.add_argument('root',type=Path)
a.add_argument('variant',choices=['original','intern','compact'])
a.add_argument('--symbols',type=int,default=1447)
a.add_argument('--minutes',type=int,default=270)
opt=a.parse_args()
sys.addaudithook(deny)
with tempfile.TemporaryDirectory() as tmp:
    os.environ['PRODUCTION_STATE_DIR']=tmp
    db_path = Path(tmp) / 'f10_baseline_v1.sqlite3'
    source=opt.root/'fugle_a_scanner_v2_4.py'
    sys.path.insert(0,str(opt.root.resolve()))
    spec=importlib.util.spec_from_file_location('offline_a',source)
    m=importlib.util.module_from_spec(spec)
    sys.modules[spec.name]=m
    spec.loader.exec_module(m)
    arg = '[(str(tm), float(vol)) for tm, vol in json.loads(points)]'
    repl = {'intern':'[(sys.intern(str(tm)), float(vol)) for tm, vol in json.loads(points)]',
            'compact':'CompactPoints(json.loads(points))'}
    if opt.variant in repl:
        import inspect, textwrap
        loc={}
        content=textwrap.dedent(inspect.getsource(m.FugleAdapter.prepare_f10_cache_only))
        assert content.count(arg)==1
        exec(content.replace(arg,repl[opt.variant]),dict(vars(m),CompactPoints=CompactPoints),loc)
        m.FugleAdapter.prepare_f10_cache_only=loc['prepare_f10_cache_only']
    t0=datetime.fromisoformat('2026-12-11T09:00:00')
    timestamps=[(t0+timedelta(minutes=i)).strftime('%H:%M:%S') for i in range(opt.minutes)]
    symbols=[str(1000+i) for i in range(opt.symbols)]
    day='2026-12-11'
    with sqlite3.connect(db_path) as db:
        db.execute('CREATE TABLE f10_day(symbol text,day text,full real,pts_json text,PRIMARY KEY(symbol,day))')
        for notional in range(10):
            # JSON values are independent when read even if input shapes share repeated minutes.
            last=(datetime.fromisoformat(day)-timedelta(days=notional+1)).date().isoformat()
            noisy=timestamps[:]
            if notional in (1,4):
                noisy[19]='09:19:25'   # non-standard seconds retain exactly the old cutoff semantics
            for sid in symbols:
                mult=1 + int(sid)%23 + notional
                tsvol=[(tm,(i+1)*mult+(i%5)*.125) for i,tm in enumerate(noisy)]
                db.execute('INSERT INTO f10_day VALUES (?,?,?,?)',(sid,last,max(vol for _,vol in tsvol),json.dumps(tsvol)))
    obj=m.FugleAdapter.__new__(m.FugleAdapter)
    obj.history_cache={}
    init=usage()
    t=cpu()
    obj.prepare_f10_cache_only(symbols,day)
    prep=usage()
    prep_cpu=cpu()-t
    checks=hashlib.sha256()
    errors=0
    for sid in symbols:
        for minute in (0,20,85,180,opt.minutes-1):
            chk=t0+timedelta(minutes=minute)
            try: response=obj.estimated_vr5_parts(sid,day,chk)
            except m.AuditStop as e:
                errors+=1
                response=str(e)
            checks.update(json.dumps([sid,minute,response],sort_keys=True).encode())
    print(json.dumps(dict(variant=opt.variant,init=init,prepare=prep,scored=usage(),prepare_cpu_s=prep_cpu,
                          metrics_cpu_s=cpu()-t-prep_cpu,digest=checks.hexdigest(),count=len(obj._estvr5_cache),
                          points=opt.minutes,symbols=opt.symbols,sqlite_mib=db_path.stat().st_size/2**20,errors=errors)))
