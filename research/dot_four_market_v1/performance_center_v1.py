"""Offline #125 result builder. Reads authorized local exports; never writes source data.

Daily OHLC is descriptive price evidence, not execution evidence.  No live I/O.
"""
import argparse
import hashlib
import json
import math
import os
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path
from statistics import mean, median
from zoneinfo import ZoneInfo

SCHEMA = 'performance.center.v1'
HORIZONS = (3, 7, 15)
KINDS = ('P1', 'A', 'B', 'C', 'VCP')
TZ = ZoneInfo('Asia/Taipei')


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)


def sha(value):
    return hashlib.sha256(canonical(value).encode('utf-8')).hexdigest()


def stamp(value):
    d = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if d.tzinfo is None:
        raise ValueError('timezone required')
    return d.astimezone(TZ)


def positive(value):
    return type(value) in (float, int) and math.isfinite(value) and value > 0


def feature_view(event, asof):
    """Keep reconstruction separate from observed-at-recognition evidence."""
    result = {k: {'status': 'UNKNOWN', 'value': None} for k in FEATURES}
    cutoff = stamp(event['recognition_at'])
    for name, f in (event.get('features') or {}).items():
        if not isinstance(f, dict) or not f.get('source_ref') or not f.get('available_at'):
            result[name] = {'status': 'UNKNOWN', 'value': None}
            continue
        available = stamp(f['available_at'])
        if available > stamp(asof):
            result[name] = {'status': 'UNKNOWN', 'value': None}
            continue
        mode = f.get('mode', 'UNKNOWN')
        if mode == 'OBSERVED' and available <= cutoff and f.get('observed_at') and stamp(f['observed_at']) <= available:
            result[name] = dict(f, status='KNOWN')
        elif mode == 'RECONSTRUCTED' and f.get('input_cutoff') and stamp(f['input_cutoff']) <= cutoff:
            result[name] = dict(f, status='RECONSTRUCTED')
        else:
            result[name] = {'status': 'UNKNOWN', 'value': None, 'source_ref':f['source_ref'],
                            'reported_value':f.get('value')}
    return result


def outcome(event, sessions, bars, horizon, asof):
    """D0 is post-recognition only; D1..Dn are complete daily bars.

    A missing bar never gets skipped. Same-bar +/-10% ordering is ambiguous.
    """
    anchor = event.get('recognition_price')
    if not positive(anchor):
        return {'status': 'UNKNOWN_ANCHOR'}
    day = stamp(event['recognition_at']).date().isoformat()
    if day not in sessions:
        return {'status': 'UNKNOWN_CALENDAR'}
    i = sessions.index(day)
    if i + horizon >= len(sessions):
        return {'status': 'UNMATURED'}
    target = sessions[i + horizon]
    close_time = stamp(target + 'T13:30:00+08:00')
    if stamp(asof) < close_time:
        return {'status': 'UNMATURED', 'day': target}
    path = []
    # Optional certified post-recognition D0 segments. No full-day D0 OHLC.
    for b in event.get('d0_segments') or []:
        if not b.get('source_ref') or not b.get('start_at') or not b.get('end_at') or not b.get('available_at'):
            continue
        if stamp(event['recognition_at']) < stamp(b['start_at']) < stamp(b['end_at']) <= stamp(b['available_at']) <= stamp(asof):
            if stamp(b['end_at']).date().isoformat() == day and positive(b.get('high')) and positive(b.get('low')) and positive(b.get('close')) and b['low'] <= b['close'] <= b['high']:
                path.append((0, b['high'], b['low'], b['close'], b['end_at']))
    path.sort(key=lambda x: stamp(x[4]))
    d0_coverage = 'PARTIAL' if path else 'UNKNOWN'
    for n in range(1, horizon + 1):
        d = sessions[i+n]
        b = bars.get((event['symbol'], d))
        if not b or not b.get('source_ref') or not b.get('available_at') or not b.get('version'):
            return {'status': 'MISSING_BAR', 'day': d}
        available = stamp(b['available_at'])
        if not stamp(d+'T13:30:00+08:00') <= available <= stamp(asof):
            return {'status': 'MISSING_BAR', 'day': d}
        h, l, c = (b.get(k) for k in ('high', 'low', 'close'))
        if not all(positive(v) for v in (h, l, c)) or not l <= c <= h:
            return {'status': 'INVALID_BAR', 'day': d}
        path.append((n, h, l, c, d))
    peak = max(path, key=lambda x: x[1])
    first = None
    for n, h, l, c, when in path:
        up, down = h >= anchor * 1.1, l <= anchor * .9
        if up or down:
            first = 'AMBIGUOUS' if up and down else 'UP' if up else 'DOWN'
            break
    return dict(status='COMPLETE_DAILY', day=target, d0_coverage=d0_coverage,
                price_basis=event.get('price_basis', 'UNKNOWN'),
                close_return_pct=(path[-1][3]/anchor-1)*100,
                mfe_pct=(peak[1]/anchor-1)*100,
                mae_pct=(min(x[2] for x in path)/anchor-1)*100,
                peak_day=peak[0], first_touch_10=first or 'NEITHER',
                giveback_pp=(peak[1]-path[-1][3])/anchor*100,
                touch_scope='D0_PARTIAL_PLUS_DAILY' if path[0][0] == 0 else 'D1_PLUS_DAILY',
                execution='NOT_ESTABLISHED')


def existing_outcome(event, horizon, asof, target):
    """Reuse only a matching, independently verified #125 result, never #102 totals.

    A source adapter must verify the original record before marking it verified.
    Other research definitions remain separate, rather than silently converted.
    """
    x = (event.get('verified_outcomes') or {}).get(str(horizon))
    if not isinstance(x, dict) or x.get('method') != SCHEMA or x.get('verified') is not True:
        return None
    if not x.get('source_ref') or not x.get('sha256') or not x.get('available_at'):
        return None
    value = x.get('result')
    if (not isinstance(value, dict) or value.get('status') != 'COMPLETE_DAILY' or value.get('day') != target
        or not all(type(value.get(k)) in (int,float) and math.isfinite(value[k])
                   for k in ('close_return_pct','mfe_pct','mae_pct','giveback_pp'))
        or value.get('price_basis') != event.get('price_basis')
        or x.get('anchor') != event.get('recognition_price')
        or x.get('event_id') != event['event_id']
        or x.get('price_basis') != event.get('price_basis')
        or stamp(x['available_at']) > stamp(asof)
        or stamp(x['available_at']) < stamp(value['day']+'T13:30:00+08:00')
        or sha(value) != x['sha256']):
        return None
    return value


def build(doc, asof, cache=None):
    if doc.get('schema') != 'performance.inputs.v1' or not doc.get('calendar_source'):
        raise ValueError('input schema and calendar provenance required')
    sessions = doc['sessions']
    if not sessions or sessions != sorted(set(sessions)):
        raise ValueError('ordered verified sessions required')
    bars = {}
    for b in doc['bars']:
        key = (b['symbol'], b['day'])
        if key in bars:
            raise ValueError('duplicate bar; resolve revisions in source export')
        bars[key] = b
    seen, records = {}, []
    for e in doc['events']:
        if e.get('kind') not in KINDS or not e.get('event_id') or not e.get('source_ref') or not e.get('version'):
            raise ValueError('event identity and provenance required')
        if e['kind'] == 'VCP' and e.get('vcp_status') not in ('FORMAL', 'SILENT'):
            raise ValueError('VCP status required')
        if stamp(e['recognition_at']) > stamp(e['available_at']):
            raise ValueError('event available before recognition')
        if stamp(e['available_at']) > stamp(asof):
            continue
        key = (e['event_id'], e['version'])
        fingerprint = sha(e)
        if key in seen:
            if seen[key] != fingerprint:
                raise ValueError('conflicting event revision')
            continue
        seen[key] = fingerprint
        outcomes = {}
        for n in HORIZONS:
            # Only the relevant window enters the cache key. New days outside it
            # do not invalidate a mature result. Corrections inside it do.
            day = stamp(e['recognition_at']).date().isoformat()
            idx = sessions.index(day) if day in sessions else len(sessions)
            window = sessions[idx+1:idx+n+1]
            inputs = [bars.get((e['symbol'], d)) for d in window]
            # A cutoff change may reveal additional evidence. The eligibility
            # mask, rather than the wall clock, determines the reusable key.
            cutoff = stamp(asof)
            eligible = [bool(b and b.get('available_at') and stamp(b['available_at']) <= cutoff) for b in inputs]
            mature = bool(len(window) == n and cutoff >= stamp(window[-1]+'T13:30:00+08:00'))
            d0_eligible = [bool(b.get('available_at') and stamp(b['available_at']) <= cutoff)
                           for b in (e.get('d0_segments') or [])]
            previous = (e.get('verified_outcomes') or {}).get(str(n)) or {}
            reuse_ready = bool(previous.get('available_at') and stamp(previous['available_at']) <= cutoff)
            key_hash = sha([SCHEMA, fingerprint, n, day in sessions, window, inputs, eligible, mature, d0_eligible, reuse_ready])
            cached = cache.get(key_hash) if cache else None
            if cached is None:
                cached = existing_outcome(e, n, asof, window[-1] if len(window)==n and mature else None) or outcome(e, sessions, bars, n, asof)
                if cache:
                    cache.put(key_hash, cached)
            outcomes[str(n)] = cached
        records.append(dict(event_id=e['event_id'], version=e['version'], symbol=e['symbol'],
                            kind=e['kind'], vcp_status=e.get('vcp_status'),
                            supersedes=e.get('supersedes'),
                            recognition_at=e['recognition_at'], available_at=e['available_at'],
                            published_at=e.get('published_at'), received_at=e.get('received_at'),
                            source_metadata=e.get('source_metadata'), price_basis=e.get('price_basis','UNKNOWN'),
                            source_ref=e['source_ref'], source_sha256=fingerprint,
                            recognition_price=e.get('recognition_price'), features=feature_view(e, asof),
                            outcomes=outcomes))
    return sorted(records, key=lambda r:(r['event_id'], r['version']))


def summary(records):
    # Keep every revision in the snapshot, but count only the visible head.
    revisions = {}
    for r in records:
        revisions.setdefault(r['event_id'], []).append(r)
    current = []
    for group in revisions.values():
        group.sort(key=lambda r: stamp(r['available_at']))
        if len(group) > 1:
            for old, new in zip(group, group[1:]):
                if (new.get('supersedes') != old['version'] or
                    stamp(new['available_at']) <= stamp(old['available_at'])):
                    raise ValueError('ambiguous event revision chain')
        current.append(group[-1])
    result = {}
    for kind in ('ALL', *KINDS):
        group = [r for r in current if kind == 'ALL' or r['kind'] == kind]
        for status in (('FORMAL','SILENT') if kind == 'VCP' else (None,)):
            rows = [r for r in group if status is None or r['vcp_status'] == status]
            result[kind + (':' + status if status else '')] = {}
            for n in HORIZONS:
                out = [r['outcomes'][str(n)] for r in rows]
                ok = [o for o in out if o['status'] == 'COMPLETE_DAILY']
                bases=sorted({o.get('price_basis','UNKNOWN') for o in ok})
                comparable=bool(ok) and len(bases)==1 and bases[0]!='UNKNOWN'
                result[kind + (':' + status if status else '')][str(n)] = dict(
                    total=len(out), complete=len(ok), excluded=len(out)-len(ok),
                    price_bases=bases, comparable=comparable,
                    statuses={s:sum(o['status']==s for o in out) for s in sorted({o['status'] for o in out})},
                    mean_close_return_pct=mean(o['close_return_pct'] for o in ok) if comparable else None,
                    median_mfe_pct=median(o['mfe_pct'] for o in ok) if comparable else None,
                    mean_mae_pct=mean(o['mae_pct'] for o in ok) if comparable else None,
                    median_mae_pct=median(o['mae_pct'] for o in ok) if comparable else None,
                    mean_giveback_pp=mean(o['giveback_pp'] for o in ok) if comparable else None)
    return result


def brief(records, asof, snapshot_sha):
    """Aggregate-only handoff. Surface may read the verified result, not raw records."""
    body = dict(schema='performance.brief.v1', as_of=asof, snapshot_sha256=snapshot_sha,
                summary=summary(records), feature_coverage=feature_coverage(records),
                interpretation='DESCRIPTIVE_PRICE_PATH_NOT_EXECUTION')
    raw = canonical(body)
    return dict(canonical_json=raw, sha256=hashlib.sha256(raw.encode('utf-8')).hexdigest())


def feature_coverage(records):
    """Coverage of latest revisions; no invented thresholds or missing-as-false."""
    current={}
    for r in records:
        old=current.get(r['event_id'])
        if old is None or stamp(r['available_at'])>stamp(old['available_at']):
            current[r['event_id']]=r
    out={}
    for name in FEATURES:
        groups={}
        for r in current.values():
            f=r['features'].get(name,{})
            status=f.get('status','UNKNOWN')
            # Numeric thresholds must come from a frozen source definition.
            bucket=f.get('bucket') if status in ('KNOWN','RECONSTRUCTED') else None
            key=status if bucket is None else status+':'+str(bucket)
            g=groups.setdefault(key,[])
            g.append(r)
        out[name]={}
        for key,rows in sorted(groups.items()):
            horizons={}
            for n in HORIZONS:
                valid=[r['outcomes'][str(n)] for r in rows
                       if r['outcomes'][str(n)]['status']=='COMPLETE_DAILY']
                bases={v.get('price_basis','UNKNOWN') for v in valid}
                comparable=len(bases)==1 and 'UNKNOWN' not in bases
                horizons[str(n)]=dict(total=len(rows),complete=len(valid),
                    mean_close_return_pct=mean(v['close_return_pct'] for v in valid) if comparable else None,
                    median_mfe_pct=median(v['mfe_pct'] for v in valid) if comparable else None)
            out[name][key]=horizons
    return out


FEATURES = ('recognition_gain_pct','ma3_slope','ma5_slope','ma10_slope','ma20_slope',
            'ma_alignment','ma_overhead','daily_ma_cross','weekly_ma20_cross',
            'weekly_ma100_cross','macd','osc','osc_direction','daily_kd','weekly_kd',
            'volume_ratio','chip_1d','chip_3d','chip_5d','large_order','small_order',
            'vcp_pivot','vcp_contraction','vcp_breakout')


class ResultCache:
    """Derived research data only. Append-only results retain old source revisions."""
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.executescript('''CREATE TABLE IF NOT EXISTS results
            (input_sha256 TEXT PRIMARY KEY, result TEXT NOT NULL);
            CREATE TRIGGER IF NOT EXISTS no_update BEFORE UPDATE ON results
            BEGIN SELECT RAISE(ABORT,'append only'); END;
            CREATE TRIGGER IF NOT EXISTS no_delete BEFORE DELETE ON results
            BEGIN SELECT RAISE(ABORT,'append only'); END;''')

    def get(self, key):
        row = self.db.execute('SELECT result FROM results WHERE input_sha256=?', (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def put(self, key, result):
        self.db.execute('INSERT OR IGNORE INTO results VALUES (?,?)', (key, canonical(result)))
        if self.get(key) != result:
            raise ValueError('cached result conflict')
        self.db.commit()

    def close(self):
        self.db.close()


class InputLedger:
    """Private HW copy of authorized exports. Source revisions remain append-only."""
    def __init__(self, path):
        self.db=sqlite3.connect(path)
        self.db.executescript('''CREATE TABLE IF NOT EXISTS inputs (
          kind TEXT, identity TEXT, version TEXT, available_at TEXT, body TEXT, sha256 TEXT,
          PRIMARY KEY(kind,identity,version));
          CREATE TRIGGER IF NOT EXISTS input_u BEFORE UPDATE ON inputs
          BEGIN SELECT RAISE(ABORT,'append only'); END;
          CREATE TRIGGER IF NOT EXISTS input_d BEFORE DELETE ON inputs
          BEGIN SELECT RAISE(ABORT,'append only'); END;''')

    def ingest(self, doc):
        if doc.get('schema')!='performance.inputs.v1' or not doc.get('calendar_source'):
            raise ValueError('input schema and calendar provenance required')
        days=doc['sessions']
        if not days or days!=sorted(set(days)): raise ValueError('ordered sessions required')
        rows=[('calendar',d,doc['calendar_source'],d+'T00:00:00+08:00',{'day':d}) for d in days]
        rows += [('event',e['event_id'],e['version'],e['available_at'],e) for e in doc['events']]
        rows += [('bar',canonical([b['symbol'],b['day']]),b['version'],b['available_at'],b) for b in doc['bars']]
        with self.db:
            for kind,key,version,available,body in rows:
                available=stamp(available).isoformat()
                raw=canonical(body); h=sha(body)
                old=self.db.execute('SELECT sha256 FROM inputs WHERE kind=? AND identity=? AND version=?',
                                    (kind,key,version)).fetchone()
                if old:
                    if old[0]!=h: raise ValueError('immutable input revision conflict')
                    continue
                if kind=='bar':
                    prev=self.db.execute('SELECT version,available_at FROM inputs WHERE kind=? AND identity=? ORDER BY available_at DESC LIMIT 1',(kind,key)).fetchone()
                    if prev and (body.get('supersedes')!=prev[0] or stamp(available)<=stamp(prev[1])):
                        raise ValueError('bar correction requires prior version and later availability')
                self.db.execute('INSERT INTO inputs VALUES (?,?,?,?,?,?)',(kind,key,version,available,raw,h))

    def export(self, asof):
        cutoff=stamp(asof)
        events=[]; bars={}; days=set()
        for kind,key,version,available,raw,h in self.db.execute('SELECT * FROM inputs ORDER BY available_at,version'):
            if stamp(available)>cutoff: continue
            value=json.loads(raw)
            if sha(value)!=h: raise ValueError('input integrity')
            if kind=='calendar': days.add(key)
            elif kind=='event': events.append(value)
            elif kind=='bar': bars[key]=value
        return dict(schema='performance.inputs.v1',calendar_source='private-input-ledger',
                    sessions=sorted(days),events=events,bars=list(bars.values()))

    def close(self): self.db.close()


def save_snapshot(records, asof, directory):
    """Content-addressed immutable output; never overwrite a previous version."""
    body = dict(schema=SCHEMA, as_of=asof, records=records, summary=summary(records))
    digest = sha(body)
    envelope = dict(body=body, sha256=digest)
    folder = Path(directory)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / ('performance-' + digest + '.json')
    raw = canonical(envelope).encode('utf-8')
    if path.exists():
        if path.read_bytes() != raw:
            raise ValueError('snapshot collision')
    else:
        fd, temporary = tempfile.mkstemp(dir=folder, prefix='.pending-')
        try:
            with os.fdopen(fd, 'wb') as f:
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    return path, digest


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--input', required=True, help='authorized local JSON export')
    p.add_argument('--as-of', required=True, help='timezone-aware evidence cutoff')
    p.add_argument('--output', required=True, help='private output directory, distinct from source')
    p.add_argument('--state', help='private HW input ledger for incremental authorized exports')
    args = p.parse_args()
    source = Path(args.input).resolve()
    if source.parent == Path(args.output).resolve():
        p.error('use a separate output directory')
    folder = Path(args.output)
    folder.mkdir(parents=True, exist_ok=True)
    cache = ResultCache(folder / 'derived-results.sqlite3')
    try:
        doc=json.loads(source.read_text(encoding='utf-8-sig'))
        if args.state:
            if Path(args.state).resolve()==source: p.error('state must not be the source')
            ledger=InputLedger(args.state)
            try:
                ledger.ingest(doc)
                doc=ledger.export(args.as_of)
            finally: ledger.close()
        records = build(doc, args.as_of, cache)
    finally:
        cache.close()
    _, digest = save_snapshot(records, args.as_of, args.output)
    # The brief contains aggregates only; retain the same immutable write path.
    b = brief(records, args.as_of, digest)
    bp = folder / ('brief-' + b['sha256'] + '.json')
    raw = canonical(b).encode('utf-8')
    if bp.exists() and bp.read_bytes() != raw:
        raise ValueError('brief collision')
    if not bp.exists():
        fd, tmp = tempfile.mkstemp(dir=folder, prefix='.brief-')
        try:
            with os.fdopen(fd, 'wb') as f:
                f.write(raw); f.flush(); os.fsync(f.fileno())
            os.replace(tmp, bp)
        finally:
            if os.path.exists(tmp): os.unlink(tmp)
    print(canonical(dict(schema=SCHEMA, records=len(records), sha256=digest, brief_sha256=b['sha256'])))


if __name__ == '__main__':
    main()
