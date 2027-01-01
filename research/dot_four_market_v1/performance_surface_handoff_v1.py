"""Verify a privately delivered Surface batch and map supported evidence to #125.

No network access. Never prints payloads, paths, credentials or source keys.
The caller must independently authenticate the private delivery channel.
"""
import argparse
import base64
import gzip
import hashlib
import json
import os
import sqlite3
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

from performance_center_v1 import TZ, canonical, sha, stamp


def surface_canon(x):
    return json.dumps(x,sort_keys=True,separators=(',',':'),ensure_ascii=True).encode()


def file_sha(path):
    h=hashlib.sha256()
    with open(path,'rb') as f:
        for chunk in iter(lambda:f.read(1024*1024),b''): h.update(chunk)
    return h.hexdigest()


def local_time(day, value):
    if not isinstance(value,str): return None
    try:
        if 'T' in value: return stamp(value).isoformat()
        t=datetime.strptime(value, '%H:%M' if len(value)==5 else '%H:%M:%S').time()
        return datetime.fromisoformat(day).replace(hour=t.hour,minute=t.minute,second=t.second,tzinfo=TZ).isoformat()
    except (ValueError,TypeError): return None


def candidate(value, key, captured):
    """Return a sourced signal candidate; indexes and trajectory files are not signals."""
    if key.startswith('surface/events/'):
        if value.get('kind')!='signal' or value.get('source') not in ('B','VCP'): return None
        ctx=json.loads(value.get('context_json') or '{}')
        if ctx.get('dry_run') is True: return None
        kind=ctx.get('signal_class') or ('VCP' if value['source']=='VCP' else None)
        day=value.get('trade_day'); when=local_time(day,value.get('signal_at'))
        status='FORMAL';price=ctx.get('recognition_price'); origin='SURFACE_RELAY'
        published=value.get('published_at'); received=value.get('received_at')
        original_id=value.get('event_id'); indicators=ctx.get('line_indicator_snapshot_v1') or {}
    elif key.startswith('render/file/'):
        if not key.startswith('render/file/b_live_runner_v2_p1/'): return None
        raw=base64.b64decode(value['raw_b64'],validate=True)
        if hashlib.sha256(raw).hexdigest()!=value['source_sha256']: raise ValueError('raw file hash')
        doc=json.loads(raw)
        if key.startswith('render/file/b_live_runner_v2_p1/'):
            if doc.get('line_sent') is not True or doc.get('dry_run') is True: return None
            day=doc.get('date'); kind=doc.get('signal_class'); symbol=doc.get('stock_id')
            when=local_time(day,doc.get('recognition_time')); status='FORMAL'
            price=doc.get('recognition_price'); published=doc.get('line_sent_at_utc')
            received=None; original_id=None; indicators=doc.get('line_indicator_snapshot_v1') or {}
            origin='B_ARCHIVE'
        else:
            # A suppressed file can hold several events; handled by the caller.
            return None
    else: return None
    if kind not in ('P1','A','B','C','VCP') or not day or not when: return None
    if key.startswith('surface/'): symbol=value.get('symbol')
    if not symbol or stamp(when).date().isoformat()!=day: return None
    # A retrospective capture is never the original receipt or an observed feature.
    features={}
    mapping={'osc':'osc','osc_delta':'osc_direction','weekly_kd':'weekly_kd','ma_cross_day':'daily_ma_cross'}
    if isinstance(indicators,dict):
        for src,dst in mapping.items():
            if indicators.get(src) is not None:
                features[dst]=dict(value=indicators[src],mode='UNKNOWN',source_ref=origin,
                                   available_at=captured)
    return dict(day=day,symbol=str(symbol).zfill(4),kind=kind,status=status,when=when,
        price=price,origin=origin,original_id=original_id,published=local_time(day,published),
        received=local_time(day,received),features=features)


def suppressed(value,key,captured):
    if not key.startswith('render/file/vcp_breakout_suppressed/'): return []
    doc=json.loads(base64.b64decode(value['raw_b64'],validate=True))
    out=[]
    if not isinstance(doc,dict): return out
    for r in doc.values():
        if not isinstance(r,dict) or not r.get('date') or not r.get('stock_id'): continue
        when=local_time(r['date'],r.get('recognition_time'))
        if not when: continue
        out.append(dict(day=r['date'],symbol=str(r['stock_id']).zfill(4),kind='VCP',status='SILENT',
            when=when,price=r.get('recognition_price') or r.get('price'),origin='V_SUPPRESSED',
            original_id=None,published=None,received=None,features={}))
    return out


def vcp_report(value,key):
    """Only explicitly delivered VCP rows; an index marker is not a signal."""
    prefix='render/file/f15_eod/'
    if not key.startswith(prefix) or '/' in key[len(prefix):]: return [],0
    raw=base64.b64decode(value['raw_b64'],validate=True)
    if hashlib.sha256(raw).hexdigest()!=value['source_sha256']: raise ValueError('raw file hash')
    doc=json.loads(raw); out=[]; unknown=0
    if not isinstance(doc,dict) or not isinstance(doc.get('rows'),list): return out,unknown
    for r in doc['rows']:
        if not isinstance(r,dict) or (r.get('signal_class') or r.get('class') or r.get('type'))!='VCP': continue
        day=doc.get('date'); sym=r.get('stock_id') or r.get('symbol')
        when=local_time(day,r.get('recognition_time') or r.get('time'))
        published=local_time(day,r.get('line_sent_at_utc'))
        if not day or not sym or not when or not (r.get('line_sent') is True or published):
            unknown+=1; continue
        out.append(dict(day=day,symbol=str(sym).zfill(4),kind='VCP',status='FORMAL',when=when,
            price=r.get('recognition_price'),origin='F15_VCP_REPORT',original_id=None,
            published=published,received=None,features={}))
    return out,unknown


def f15_features(value,key,captured):
    if not key.startswith('render/file/f15_eod/trajectory_v1/'): return None
    raw=base64.b64decode(value['raw_b64'],validate=True); doc=json.loads(raw)
    if doc.get('schema')!='f15_trajectory_v1': return None
    i=doc.get('identity') or {}; when=local_time(i.get('date'),i.get('recognition_time'))
    if not when or not i.get('stock_id') or i.get('signal_class') not in ('P1','A','B','C','VCP'): return None
    ident=sha([i['date'],str(i['stock_id']).zfill(4),i['signal_class'],stamp(when).strftime('%H:%M')])
    snap=(doc.get('production_event_snapshot') or {}).get('line_indicator_snapshot_v1') or {}
    ref='f15:'+value['source_sha256']; features={}
    for src,dst in {'osc':'osc','osc_delta':'osc_direction','weekly_kd':'weekly_kd','ma_cross_day':'daily_ma_cross'}.items():
        if isinstance(snap,dict) and snap.get(src) is not None:
            features[dst]=dict(value=snap[src],mode='UNKNOWN',source_ref=ref,available_at=captured)
    anchor=doc.get('causal_anchor') or {}
    minute=stamp(when).strftime('%H:%M')
    has_minute=any(isinstance(r,dict) and r.get('minute')==minute for r in doc.get('trajectory_raw_1m',[]))
    return ident,dict(features=features,proxy_price=anchor.get('recognition_price'),
        proxy_basis='F15_T0_MINUTE_CLOSE' if has_minute else 'F15_FROZEN_EARLY',source_sha256=value['source_sha256'])


def verify_batch(manifest_path, expected_batch, expected_sha, expected_count, output_dir, calendar):
    """Write a new private staging directory only after all integrity checks pass."""
    if str(uuid.UUID(expected_batch))!=expected_batch: raise ValueError('batch identity')
    manifest_path=Path(manifest_path)
    m=json.loads(manifest_path.read_text(encoding='utf-8-sig'))
    if (m.get('schema')!='surface-hw-handoff.v1' or m.get('batch')!=expected_batch or
        m.get('sha256')!=expected_sha or m.get('count')!=expected_count):
        raise ValueError('manifest identity')
    name=m.get('file','')
    if not name or Path(name).name!=name or name!=expected_batch+'.jsonl.gz': raise ValueError('file name')
    data=manifest_path.parent/name
    if file_sha(data)!=expected_sha: raise ValueError('compressed hash')
    now=datetime.now(timezone.utc).isoformat(timespec='microseconds')
    if not stamp(m['captured_at'])<=stamp(m['available_at'])<=stamp(now): raise ValueError('manifest time')
    if not calendar.get('source') or calendar['sessions']!=sorted(set(calendar['sessions'])):
        raise ValueError('calendar provenance')
    root=Path(output_dir);root.mkdir(parents=True,exist_ok=True)
    final=root/expected_batch
    if final.exists():
        receipt=json.loads((final/'receipt.json').read_text(encoding='utf8'))
        if (receipt['batch']!=expected_batch or receipt['sha256']!=expected_sha or receipt['count']!=expected_count
            or receipt.get('calendar_sha256')!=sha(calendar)
            or file_sha(final/'inputs.json')!=receipt['inputs_sha256']): raise ValueError('existing receipt conflict')
        return dict(receipt,status='UNCHANGED')
    with tempfile.TemporaryDirectory(dir=root,prefix='.handoff-') as tmp:
        tmp=Path(tmp); db=sqlite3.connect(tmp/'stage.sqlite3')
        db.executescript('''CREATE TABLE seen(k TEXT PRIMARY KEY,h TEXT NOT NULL);
          CREATE TABLE bars(k TEXT PRIMARY KEY,body TEXT NOT NULL);
          CREATE TABLE signals(k TEXT PRIMARY KEY,body TEXT NOT NULL,conflict INTEGER NOT NULL DEFAULT 0);
          CREATE TABLE features(k TEXT PRIMARY KEY,body TEXT NOT NULL);
          CREATE TABLE counts(kind TEXT PRIMARY KEY,n INTEGER NOT NULL);''')
        count=0; unknown_vcp=0; unmapped=0
        try:
            with gzip.open(data,'rb') as stream, db:
                for line in stream:
                    r=json.loads(line); key=r['key']; value=r['value']; h=r['sha256']
                    if hashlib.sha256(surface_canon(value)).hexdigest()!=h: raise ValueError('row hash')
                    if key.startswith('render/file/'):
                        raw=base64.b64decode(value['raw_b64'],validate=True)
                        if hashlib.sha256(raw).hexdigest()!=value['source_sha256']: raise ValueError('raw file hash')
                    feat=f15_features(value,key,now) if key.startswith('render/file/f15_eod/trajectory_v1/') else None
                    if feat: db.execute('INSERT INTO features VALUES (?,?)',(feat[0],canonical(feat[1])))
                    if not stamp(m['captured_at'])<=stamp(r['captured_at'])<=stamp(m['available_at']):
                        raise ValueError('row time')
                    db.execute('INSERT INTO seen VALUES (?,?)',(hashlib.sha256(key.encode()).hexdigest(),h))
                    category=key.split('/',2)[:2]; category='/'.join(category)
                    db.execute('INSERT INTO counts VALUES (?,1) ON CONFLICT(kind) DO UPDATE SET n=n+1',(category,))
                    count+=1
                    if key.startswith('render/daily/'):
                        day=value['day'];sym=str(value['symbol']).zfill(4)
                        b=dict(symbol=sym,day=day,**{k:value.get(k) for k in ('open','high','low','close')},
                            source_ref='render-daily:'+h,version=h,available_at=now)
                        db.execute('INSERT INTO bars VALUES (?,?)',(canonical([sym,day]),canonical(b)))
                    candidates=suppressed(value,key,now) if key.startswith('render/file/vcp_breakout_suppressed/') else []
                    if key.startswith('render/file/f15_eod/'):
                        extra,unverified=vcp_report(value,key); candidates.extend(extra); unknown_vcp+=unverified
                    c=candidate(value,key,now)
                    if c: candidates.append(c)
                    elif key.startswith('surface/events/') and value.get('kind')=='signal' and value.get('source') in ('B','VCP'):
                        unmapped+=1
                    elif key.startswith('render/file/b_live_runner_v2_p1/'):
                        source=json.loads(base64.b64decode(value['raw_b64']))
                        if source.get('line_sent') is True and source.get('dry_run') is not True: unmapped+=1
                    for c in candidates:
                        c['evidence_sha256']=h
                        for feature in c['features'].values(): feature['source_ref']='handoff:'+h
                        minute=stamp(c['when']).strftime('%H:%M')
                        ident=sha([c['day'],c['symbol'],c['kind'],c['status'],minute])
                        old=db.execute('SELECT body,conflict FROM signals WHERE k=?',(ident,)).fetchone()
                        if old:
                            prior=json.loads(old[0]); conflict=bool(old[1])
                            if prior.get('price') is not None and c.get('price') is not None and prior['price']!=c['price']: conflict=True
                            if prior.get('original_id') and c.get('original_id') and prior['original_id']!=c['original_id']: conflict=True
                            if prior['origin']==c['origin'] and prior.get('evidence_sha256')!=h: conflict=True
                            if c['origin']=='SURFACE_RELAY' and prior['origin']!='SURFACE_RELAY': prior=c
                            db.execute('UPDATE signals SET body=?,conflict=? WHERE k=?',(canonical(prior),int(conflict),ident))
                        else: db.execute('INSERT INTO signals(k,body) VALUES (?,?)',(ident,canonical(c)))
            if count!=expected_count or db.execute('SELECT count(*) FROM seen').fetchone()[0]!=count:
                raise ValueError('count or dedup')
            verified_at=datetime.now(timezone.utc).isoformat(timespec='microseconds')
            conflicts=db.execute('SELECT count(*) FROM signals WHERE conflict=1').fetchone()[0]
            def events():
                for ident,body in db.execute('SELECT k,body FROM signals WHERE conflict=0 ORDER BY k'):
                    c=json.loads(body)
                    feature_key=sha([c['day'],c['symbol'],c['kind'],stamp(c['when']).strftime('%H:%M')])
                    fr=db.execute('SELECT body FROM features WHERE k=?',(feature_key,)).fetchone()
                    ft=json.loads(fr[0]) if fr else {}
                    features=dict(ft.get('features') or {}); features.update(c['features'])
                    published,received=c['published'],c['received']; clock_ok=True
                    if published and stamp(published)<stamp(c['when']): clock_ok=False
                    if received and (stamp(received)<stamp(c['when']) or
                                     (published and stamp(received)<stamp(published))): clock_ok=False
                    if any(t and stamp(t)>stamp(verified_at) for t in (published,received)): clock_ok=False
                    yield dict(event_id=ident,version=c['evidence_sha256'],symbol=c['symbol'],kind=c['kind'],
                        vcp_status=c['status'] if c['kind']=='VCP' else None,recognition_at=c['when'],
                        recognition_price=c['price'],price_basis='SOURCE_REPORTED_UNADJUSTED',
                        available_at=verified_at,published_at=published if clock_ok else None,
                        received_at=received if clock_ok else None,
                        source_ref='handoff:'+c['evidence_sha256'],features=features,
                        source_metadata=dict(origin=c['origin'],original_id=c['original_id'],
                            time_quality='CONSISTENT' if clock_ok and published and received else 'UNKNOWN_OR_CONFLICT',
                            reported_published_at=published,reported_received_at=received,
                            f15_proxy_price=ft.get('proxy_price'),f15_price_basis=ft.get('proxy_basis'),
                            f15_source_sha256=ft.get('source_sha256')))
            output=tmp/'inputs.json'
            with output.open('w',encoding='utf8') as f:
                f.write('{"schema":"performance.inputs.v1","calendar_source":'+canonical(calendar['source'])+
                        ',"sessions":'+canonical(calendar['sessions'])+',"events":[')
                for i,e in enumerate(events()):
                    if i:f.write(',')
                    f.write(canonical(e))
                f.write('],"bars":[')
                for i,(body,) in enumerate(db.execute('SELECT body FROM bars ORDER BY k')):
                    if i:f.write(',')
                    bar=json.loads(body);bar['available_at']=verified_at;f.write(canonical(bar))
                f.write(']}')
            receipt=dict(batch=expected_batch,sha256=expected_sha,count=count,verified_at=verified_at,
                calendar_sha256=sha(calendar),
                normalized_events=db.execute('SELECT count(*) FROM signals WHERE conflict=0').fetchone()[0],
                unresolved_conflicts=conflicts,unverified_vcp=unknown_vcp,unmapped_signal_rows=unmapped,
                bars=db.execute('SELECT count(*) FROM bars').fetchone()[0],
                inputs_sha256=file_sha(output))
            readback=json.loads(output.read_text(encoding='utf8'))
            if (len(readback['events'])!=receipt['normalized_events'] or len(readback['bars'])!=receipt['bars']):
                raise ValueError('normalized readback')
            receipt['readback_at']=datetime.now(timezone.utc).isoformat(timespec='microseconds')
            db.close();(tmp/'stage.sqlite3').unlink()
            (tmp/'receipt.json').write_text(canonical(receipt),encoding='utf8')
            os.replace(tmp,final)
            return dict(receipt,status='VERIFIED')
        finally:
            db.close()


def main():
    p=argparse.ArgumentParser(description=__doc__)
    for name in ('manifest','expected-batch','expected-sha256','output','calendar'): p.add_argument('--'+name,required=True)
    p.add_argument('--expected-count',required=True,type=int);a=p.parse_args()
    try:
        cal=json.loads(Path(a.calendar).read_text(encoding='utf-8-sig'))
        print(canonical(verify_batch(a.manifest,a.expected_batch,a.expected_sha256,a.expected_count,a.output,cal)))
    except Exception as exc:
        print(canonical(dict(status='BLOCKED',error_type=type(exc).__name__)))
        raise SystemExit(1) from None


if __name__=='__main__':main()
