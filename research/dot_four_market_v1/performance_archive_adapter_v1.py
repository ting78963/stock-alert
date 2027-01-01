"""Read an existing private dot.recognition-history.v1 cache into #125 inputs.

No network access. The capture time is not the original signal receipt time.
"""
import argparse
import gzip
import hashlib
import json
from datetime import datetime
from pathlib import Path

from performance_center_v1 import SCHEMA, TZ, build, save_snapshot, brief, canonical, ResultCache, stamp
import tempfile
import os


def f15_features(root, captured):
    """Match archived snapshots only. Unproven feature timing remains UNKNOWN."""
    index = {}
    if not root: return index
    for p in Path(root).glob('*/*.json'):
        raw=p.read_bytes(); x=json.loads(raw); i=x.get('identity') or {}
        if x.get('schema')!='f15_trajectory_v1': continue
        key=(i.get('date'),str(i.get('stock_id','')).zfill(4),i.get('signal_class'),
             str(i.get('recognition_time',''))[:5])
        if key in index: raise ValueError('ambiguous F15 identity')
        snap=x.get('production_event_snapshot') or {}
        ind=snap.get('line_indicator_snapshot_v1') or {}
        mapping={'osc':'osc','osc_delta':'osc_direction','weekly_kd':'weekly_kd',
                 'ma_cross_day':'daily_ma_cross'}
        ref='f15:'+hashlib.sha256(raw).hexdigest()
        index[key]={dst:dict(value=ind[src],source_ref=ref,available_at=captured,mode='UNKNOWN')
                    for src,dst in mapping.items() if src in ind and ind[src] is not None}
    return index


def adapt(path, calendar, f15_root=None):
    path = Path(path)
    raw = gzip.decompress(path.read_bytes())
    fingerprint = hashlib.sha256(raw).hexdigest()
    if path.name != 'history-' + fingerprint + '.json.gz':
        raise ValueError('archive content hash mismatch')
    doc = json.loads(raw)
    if doc.get('schema') != 'dot.recognition-history.v1' or not calendar.get('source'):
        raise ValueError('archive schema or calendar provenance')
    captured = doc['captured_at']
    features = f15_features(f15_root, captured)
    events, unresolved = [], []
    def original_time(v):
        try:
            return stamp(v).isoformat() if isinstance(v,str) else None
        except (ValueError,TypeError): return None
    for r in doc['events']:
        try:
            day = r['day']; t = r['time']
            # The archive contains HH:MM or HH:MM:SS. Never invent a clock time.
            clock = datetime.strptime(t, '%H:%M' if len(t)==5 else '%H:%M:%S').time()
            recognition = datetime.fromisoformat(day).replace(hour=clock.hour, minute=clock.minute,
                second=clock.second, tzinfo=TZ).isoformat()
            if r.get('kind') not in ('P1','A','B','C','VCP') or not r.get('sha256'):
                raise ValueError('identity')
            identity = [day,r['symbol'],r['kind'],r['status'],t,r['source']]
            ident = hashlib.sha256(canonical(identity).encode()).hexdigest()
            events.append(dict(event_id=ident, version=r['sha256'], symbol=r['symbol'], kind=r['kind'],
                vcp_status=r['status'] if r['kind']=='VCP' else None, recognition_at=recognition,
                available_at=captured, recognition_price=r.get('price'),
                published_at=original_time(r.get('published')), received_at=None,
                source_metadata=dict(source=r['source'],dry_run=r.get('dry_run'),
                    f15_proxy_price=r.get('f15_proxy_price'),f15_price_basis=r.get('f15_price_basis'),
                    f15_built_at=r.get('f15_built_at'), f15_sha256=r.get('f15_sha256')),
                price_basis='SOURCE_REPORTED_UNADJUSTED', source_ref=r['source']+':'+r['sha256'],
                features=features.get((day,str(r['symbol']).zfill(4),r['kind'],t[:5]), {})))
        except (KeyError, ValueError, TypeError):
            unresolved.append(dict(kind=r.get('kind'), status=r.get('status'), reason='UNKNOWN_IDENTITY_OR_TIME'))
    bars = [dict(b, source_ref='archive:'+fingerprint, version=fingerprint, available_at=captured)
            for b in doc['bars']]
    return dict(schema='performance.inputs.v1', calendar_source=calendar['source'],
                sessions=calendar['sessions'], events=events, bars=bars, unresolved=unresolved), captured


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--archive',required=True);p.add_argument('--calendar',required=True)
    p.add_argument('--f15-root',help='optional authorized f15_eod/trajectory_v1 directory')
    p.add_argument('--as-of',required=True);p.add_argument('--output',required=True)
    a=p.parse_args()
    source=Path(a.archive).resolve(); out=Path(a.output).resolve()
    if out==source.parent: p.error('output must be separate from source')
    doc,_=adapt(source,json.loads(Path(a.calendar).read_text(encoding='utf-8-sig')),a.f15_root)
    out.mkdir(parents=True,exist_ok=True)
    cache=ResultCache(out/'derived-results.sqlite3')
    try: rows=build(doc,a.as_of,cache)
    finally: cache.close()
    _,digest=save_snapshot(rows,a.as_of,out)
    b=brief(rows,a.as_of,digest)
    target=out/('brief-'+b['sha256']+'.json')
    raw=canonical(b).encode()
    if target.exists():
        if target.read_bytes()!=raw: raise ValueError('brief collision')
    else:
        fd,tmp=tempfile.mkstemp(dir=out,prefix='.brief-')
        try:
            with os.fdopen(fd,'wb') as f: f.write(raw);f.flush();os.fsync(f.fileno())
            os.replace(tmp,target)
        finally:
            if os.path.exists(tmp):os.unlink(tmp)
    print(canonical(dict(schema=SCHEMA, records=len(rows), unresolved=len(doc['unresolved']),
                         snapshot_sha256=digest, brief_sha256=b['sha256'])))


if __name__=='__main__':main()
