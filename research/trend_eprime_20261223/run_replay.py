"""Read-only adapter to the existing Surface database and XQ projection."""
import argparse
import csv
import hashlib
import html
import json
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from itertools import combinations
from pathlib import Path

from eprime import Point, SERIES, VERSION, replay, relations

TPE = timezone(timedelta(hours=8))
GROUP = dict(price="price", extra="extra", large="large", medium="medium", small="small")


def dt(s):
    return datetime.fromisoformat(s) if s else None


def ro(path):
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)


def decimal(v):
    return Decimal(str(v)) if v is not None else None


def dump(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def input_digest(db, stage, symbol, day):
    """Fingerprint source rows without duplicating raw records or FLEX cards."""
    h=hashlib.sha256()
    def add(label, rows):
        h.update(label.encode()+b"\n")
        for row in rows:
            h.update(json.dumps(row,ensure_ascii=False,separators=(",",":"),default=str).encode()+b"\n")
    with closing(ro(db)) as c:
        add("observations",c.execute("SELECT * FROM observations WHERE symbol=? AND day=? ORDER BY serial,revision",(symbol,day)))
        add("events",c.execute("SELECT * FROM events WHERE symbol=? AND trade_day=? ORDER BY event_id",(symbol,day)))
        add("cursor",c.execute("SELECT * FROM surface_flow_cursor WHERE symbol=? AND day=? ORDER BY symbol",(symbol,day)))
        add("backfill",c.execute("SELECT * FROM surface_backfill_jobs WHERE symbol=? AND day=? ORDER BY symbol",(symbol,day)))
        add("quotes",c.execute("SELECT * FROM flow_live_quotes WHERE symbol=? AND day=? ORDER BY observed_at",(symbol,day)))
    if stage.is_file():
        with closing(ro(stage)) as c:
            add("stage",c.execute("SELECT * FROM raw_responses WHERE symbol=? ORDER BY call_id",(symbol,)))
            add("lot",c.execute("SELECT * FROM lots WHERE symbol=?",(symbol,)))
            add("volume",c.execute("SELECT * FROM state WHERE k=? ORDER BY k",("volume:"+symbol,)))
    return h.hexdigest()


def load_points(db, xq, symbol, day):
    start = dt(day + "T09:00:00+08:00")
    finish = dt(day + "T13:30:00+08:00")
    projection = xq.projection(str(db), symbol, day, finish + timedelta(days=1))
    known = dt(projection.get("known_at"))
    minutes = dict(projection["points"])
    stage = xq.stage_path(db, day)
    quotes = []
    if stage.is_file():
        with closing(ro(stage)) as c:
            for observed, payload in c.execute(
                "SELECT observed,payload FROM raw_responses WHERE symbol=? "
                "AND endpoint='stock/intraday/quote' ORDER BY observed", (symbol,)):
                q = json.loads(payload)
                us = q.get("closeTime")
                if q.get("date") != day or q.get("symbol") != symbol or type(us) is not int:
                    continue
                market = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=us)
                available = dt(observed)
                price = decimal(q.get("closePrice"))
                if price is not None and price > 0 and start <= market <= available:
                    quotes.append((market, available, price))
    reconstructed = {s: [] for s in SERIES}
    live = {s: [] for s in SERIES}
    counts = {s: [] for s in SERIES}
    for i in range(1, 55):
        end = start + timedelta(minutes=5*i)
        begin = end - timedelta(minutes=5)
        if end > finish:
            break
        lo, hi = (i-1)*5, i*5
        window = [(m, v) for m, v in minutes.items() if lo <= m < hi]
        window.sort()
        past = [(m, v) for m, v in minutes.items() if m < hi]
        past.sort()
        last = past[-1][1] if past else {}
        for s in SERIES:
            if s == "price":
                value = decimal(window[-1][1].get("price")) if window else None
                n = sum(sum(v[g][2] for g in ("extra","large","medium","small")) for _,v in window)
            else:
                value = decimal(last.get(GROUP[s], [None,None])[1]) if window and past else None
                n = sum(v[GROUP[s]][2] for _,v in window)
            available = max(end, known) if known else end
            quality = "reconstructed" if known and value is not None else "unknown"
            reconstructed[s].append(Point(end, available, value, quality))
            counts[s].append(n if known else None)
            # Historical XQ values require the recorded reconciliation proof.
            # A later proof cannot make a past decision causal.
            causal_value = value if known and known <= end else None
            live[s].append(Point(end, end, causal_value,
                                 "reconciled" if causal_value is not None else "unknown"))
        candidates = [(m,a,p) for m,a,p in quotes if begin <= m <= end and a <= end]
        if live["price"][-1].value is None and candidates:
            m,a,p = max(candidates, key=lambda q:(q[0],q[1]))
            live["price"][-1] = Point(end, end, p, "sampled_price", m, a)
    return reconstructed, live, counts, projection


def analyze(points, counts, causal):
    states = {s: replay(points[s], causal=causal) for s in SERIES}
    events = []
    metrics = {}
    for s in SERIES:
        flips = pauses = sparse = 0
        last_sign = 0
        recurrence = {}
        delays = {"local": [], "global": []}
        for i, state in enumerate(states[s]):
            if state["state"] == "unknown":
                last_sign = 0
                recurrence.clear()
            sign = state["push"]
            if sign:
                if last_sign and sign != last_sign:
                    flips += 1
                last_sign = sign
            for e in state["events"]:
                events.append(dict(series=s, **e))
                if e["kind"] == "pause":
                    pauses += 1
                    if counts[s][i] == 0:
                        sparse += 1
                    recurrence.pop(e["direction"], None)
                if e["kind"] == "recurrence":
                    recurrence[e["direction"]] = dt(e["market_at"])
                if e["kind"] == "frontier" and e["direction"] in recurrence:
                    delays[e["scale"]].append((dt(e["market_at"])-recurrence[e["direction"]]).total_seconds()/60)
        metrics[s] = dict(flips=flips, pauses=pauses, pauses_in_zero_trade_windows=sparse,
                          unknown_points=sum(x["state"]=="unknown" for x in states[s]),
                          total_points=len(states[s]), confirmation_delay_minutes=delays,
                          events=dict(Counter(e["kind"] + (":"+e["scale"] if e["kind"]=="frontier" else "")
                                              for e in events if e["series"]==s)))
    relationships = []
    for i, p in enumerate(points["price"]):
        relationships.append(dict(market_at=p.market_at.isoformat(),
                                  pairs=relations({s:states[s][i] for s in SERIES})))
    for s in SERIES:
        metrics[s]["unknown_fraction"] = metrics[s]["unknown_points"]/max(len(states[s]),1)
        metrics[s]["scale_divergence_points"] = sum(
            r["pairs"][s+":scales"]["local_vs_global"] == "divergent" for r in relationships)
    return states, events, metrics, relationships


def activity(points, counts, causal):
    result={}
    for s in SERIES:
        result[s]=[]
        prev=None
        for p,n in zip(points[s],counts[s]):
            if p.value is None:
                label="unknown"
            elif n is None:
                label="unverified"
            elif n == 0:
                label="no_observed_trades"
            elif prev is not None and p.value == prev:
                label="net_unchanged_with_trades"
            else:
                label="trades_observed"
            result[s].append(dict(trade_count=n,activity=label))
            prev=p.value
    return result


def gap_intervals(points):
    out={}
    for s in SERIES:
        spans=[]
        first=None
        for i,p in enumerate(points[s]):
            if p.value is None and first is None:
                first=i
            if p.value is not None and first is not None:
                spans.append(dict(first_unknown=points[s][first].market_at,
                    last_unknown=points[s][i-1].market_at,
                    before=points[s][first-1].market_at if first else None,
                    after=p.market_at,break_time="interval_censored"))
                first=None
        if first is not None:
            spans.append(dict(first_unknown=points[s][first].market_at,last_unknown=points[s][-1].market_at,
                before=points[s][first-1].market_at if first else None,after=None,break_time="unknown"))
        out[s]=spans
    return out


def event_order(events):
    """First observed events only; equal grid points have no intra-point order."""
    first={}
    for e in sorted(events,key=lambda e:dt(e["market_at"])):
        key=(e["kind"],e.get("scale"),e["direction"])
        first.setdefault(key,{}).setdefault(e["series"],e)
    out=[]
    for (kind,scale,direction), by_series in first.items():
        for a,b in combinations(SERIES,2):
            x,y=by_series.get(a),by_series.get(b)
            if x is None or y is None:
                order="unconfirmed"
            else:
                tx,ty=dt(x["market_at"]),dt(y["market_at"])
                order="same_grid_unordered" if tx==ty else "first_before" if tx<ty else "second_before"
            out.append(dict(kind=kind,scale=scale,direction=direction,first=a,second=b,order=order,
                first_market_at=x["market_at"] if x else None,second_market_at=y["market_at"] if y else None))
    return out


def chart(path, symbol, day, points, events):
    width, height = 1000, 760
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}">',
             '<rect width="100%" height="100%" fill="#fff"/>',
             f'<text x="45" y="28" font-size="19">{html.escape(symbol)} · {day} · E′ reconstructed</text>',
             '<text x="45" y="48" font-size="12" fill="#666">Retrospective; gaps are not joined. Small dot: local / large dot: global</text>']
    n = len(points["price"])
    for j, s in enumerate(SERIES):
        top = 65+j*133
        vals = [p.value for p in points[s] if p.value is not None]
        low, high = (min(vals),max(vals)) if vals else (Decimal(0),Decimal(1))
        if low == high:
            high = low + 1
        def x(i): return 110+850*(i+1)/max(n,1)
        def y(v): return top+100-90*float((v-low)/(high-low))
        parts.append(f'<text x="12" y="{top+17}" font-size="14">{s}</text>')
        for v in (low, high):
            yy=y(v)
            parts.append(f'<path d="M110 {yy:.1f}H960" stroke="#ddd"/><text x="105" y="{yy+4:.1f}" text-anchor="end" font-size="10">{float(v):.2g}</text>')
        line = []
        def flush():
            if line:
                parts.append('<polyline fill="none" stroke="#2563a6" stroke-width="1.7" points="'+" ".join(line)+'"/>')
                line.clear()
        for i,p in enumerate(points[s]):
            if p.value is None:
                flush()
            else:
                line.append(f"{x(i):.1f},{y(p.value):.1f}")
        flush()
        for e in events:
            if e["series"] != s or e["kind"] != "frontier":
                continue
            i=next((i for i,p in enumerate(points[s]) if p.market_at.isoformat()==e["market_at"]),None)
            if i is not None and points[s][i].value is not None:
                parts.append(f'<circle cx="{x(i):.1f}" cy="{y(points[s][i].value):.1f}" r="{4 if e["scale"]=="global" else 2.5}" fill="{("#c0392b" if e["direction"]>0 else "#168052")}"/>')
    for minute in (0,60,120,180,240,270):
        xx=110+850*minute/270
        parts.append(f'<text x="{xx:.1f}" y="730" text-anchor="middle" font-size="12">{9+minute//60:02d}:{minute%60:02d}</text>')
    parts.append('</svg>')
    path.write_text("".join(parts), encoding="utf-8")


def main():
    p=argparse.ArgumentParser()
    p.add_argument("--db", required=True)
    p.add_argument("--source", required=True, help="directory containing existing money_flow_xq_v1.py")
    p.add_argument("--day", default="2026-12-23")
    p.add_argument("--symbols", nargs="+", required=True)
    p.add_argument("--out", required=True)
    args=p.parse_args()
    sys.path.insert(0,args.source)
    import money_flow_xq_v1 as xq
    out=Path(args.out)
    out.mkdir(parents=True,exist_ok=True)
    summary={}
    for symbol in args.symbols:
        (out/symbol).mkdir(parents=True,exist_ok=True)
        fingerprint=dict(version=VERSION,symbol=symbol,day=args.day,
            source_digest=input_digest(args.db,xq.stage_path(args.db,args.day),symbol,args.day),
            xq_source_sha256=hashlib.sha256(Path(xq.__file__).read_bytes()).hexdigest(),
            research_source_sha256=hashlib.sha256(
                Path(__file__).read_bytes()+Path(__file__).with_name("eprime.py").read_bytes()).hexdigest())
        manifest=out/symbol/"manifest.json"
        if manifest.exists():
            old=json.loads(manifest.read_text(encoding="utf-8"))
            if any(k in old and old[k]!=v for k,v in fingerprint.items()):
                raise ValueError("archived input or code changed; use a new output directory")
        reconstructed, live, counts, projection=load_points(args.db,xq,symbol,args.day)
        dump(manifest,dict(**fingerprint,classification=projection["version"],
            proof_available_at=projection.get("known_at"),status=projection["status"],
            note="Reconstructed values use later reconciliation; causal output uses only information available at each grid point."))
        for label, points, causal in (("reconstructed",reconstructed,False),("causal",live,True)):
            metric_counts = {s:[None]*len(counts[s]) for s in SERIES} if causal else counts
            states,events,metrics,pairs=analyze(points,metric_counts,causal)
            folder=out / symbol / label
            folder.mkdir(parents=True,exist_ok=True)
            dump(folder/"observations.json", {s:[dict(market_at=q.market_at,available_at=q.available_at,
                  value=q.value,quality=q.quality,source_market_at=q.source_market_at,
                  source_available_at=q.source_available_at) for q in points[s]] for s in SERIES})
            dump(folder/"activity.json",activity(points,metric_counts,causal))
            dump(folder/"gaps.json",gap_intervals(points))
            dump(folder/"event_order.json",event_order(events))
            dump(folder/"states.json",states)
            dump(folder/"relations.json",pairs)
            dump(folder/"metrics.json",metrics)
            with (folder/"events.csv").open("w",encoding="utf-8-sig",newline="") as f:
                w=csv.DictWriter(f,fieldnames=["series","kind","direction","scale","level","market_at","available_at"])
                w.writeheader()
                w.writerows(sorted(events,key=lambda e:(dt(e["market_at"]),e["series"],e["kind"],e.get("scale",""))))
            chart(folder/"trends.svg",symbol,args.day,points,events)
            summary[symbol+":"+label]=dict(projection_status=projection["status"],
                proof_available_at=projection.get("known_at"),metrics=metrics)
    dump(out/"summary.json",dict(version=VERSION,day=args.day,results=summary))


if __name__=="__main__":
    main()

