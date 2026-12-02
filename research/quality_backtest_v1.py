"""Read-only quality_backtest_v1. Render Worker Shell runner; research only."""
from __future__ import annotations

import csv, json, math, sqlite3
import hashlib, runpy
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from statistics import mean, median
from zoneinfo import ZoneInfo

ROOT = Path('/var/data/stock-alert')
RESEARCH = ROOT / 'research' / 'quality_v1'
F15 = ROOT / 'f15_eod' / 'trajectory_v1'
DB = ROOT / 'shared_history_stage_v1.sqlite3'
TAIEX = ROOT / 'market_data' / 'taiex_daily.json'
ORIGINAL_JSON = Path('/tmp/b_signal_research_v1.json')
ORIGINAL_PY = Path('/tmp/class_research_v2.py')
OUT = Path('/tmp/quality_backtest_v1')
START, END = '2026-09-29', '2026-12-01'
UNKNOWN_IDS = {('7822', '2026-09-30'), ('5438', '2026-11-09')}
TARGET = {'P1': 0.10, 'A': 0.10, 'B': 0.15, 'C': 0.20}
BUY_FEE = SELL_FEE = 0.001425
TAX_DAY, TAX_NORMAL = 0.0015, 0.003
TPE = ZoneInfo('Asia/Taipei')


def identity(row):
    x = row.get('identity', row)
    day = x.get('date', x.get('day', x.get('signal_date')))
    sid = x.get('stock_id', x.get('symbol', x.get('code')))
    cls = x.get('signal_class', x.get('signal_type', x.get('type', x.get('class', x.get('grade')))))
    tm = x.get('signal_time', x.get('recognition_time', x.get('time')))
    if not all((day, sid, cls, tm)):
        return None
    return str(day)[:10], str(sid).zfill(4), str(cls).upper(), str(tm)[:5]


def _pair_research_items(raw_json, items):
    """Established method: entry_time sort, stock/date dedupe, ordered date/class match."""
    raw_rows = list(_raw_rows_with_entry_time(raw_json))
    raw_rows.sort(key=lambda row: str(row['entry_time']))
    unique, seen = [], set()
    for row in raw_rows:
        dedupe_key = (str(row['stock_id']).zfill(4), str(row['date'])[:10])
        if dedupe_key not in seen:
            seen.add(dedupe_key)
            unique.append(row)
    if not isinstance(items, list) or len(unique) != 532 or len(items) != 532:
        raise RuntimeError(
            f'pair count mismatch: deduplicated JSON={len(unique)}, '
            f'items={len(items) if isinstance(items, list) else type(items).__name__}, expected=532'
        )

    paired = {}
    for n, (raw, item) in enumerate(zip(unique, items), 1):
        if not isinstance(item, dict):
            raise RuntimeError(f'items[{n}] is not a dict')
        day = str(raw['date'])[:10]
        cls = str(raw['signal_class'])
        item_class = str(item['signal'])
        if (day, cls) != (str(item['date'])[:10], item_class):
            raise RuntimeError(
                f'pair mismatch #{n}: JSON=({day},{cls}) '
                f'items=({item.get("date")},{item_class})'
            )
        for field in ('core', 'market'):
            if field not in item:
                raise RuntimeError(f'items[{n}] missing {field}')
        sid = str(raw['stock_id']).zfill(4)
        tm = str(raw['signal_time'])[:5]
        gain = _float(raw['signal_gain_pct'])
        if gain is None:
            raise RuntimeError(f'items[{n}] invalid signal_gain_pct')
        core = bool(item['core'])
        ten_am = tm.startswith('10:')
        groups = {
            'A': core and ten_am,
            'B': core and ten_am and 2 <= gain < 5,
            'C': core and ten_am and 4 <= gain < 5,
        }
        key = (day, sid, cls.upper(), tm)
        if key in paired:
            raise RuntimeError(f'duplicate paired key: {key}')
        paired[key] = {
            'row': {**raw, **item}, 'groups': groups,
            'market_regime': str(item['market']),
            'gain': gain, 'entry_time': str(raw['entry_time']),
        }
    counts = {g: sum(x['groups'][g] for x in paired.values()) for g in ('A', 'B', 'C')}
    if counts != {'A': 55, 'B': 22, 'C': 4}:
        raise RuntimeError(f'original item group counts mismatch: {counts}')
    return paired


def _raw_rows_with_entry_time(obj):
    """Find records using only the known raw JSON field names."""
    if isinstance(obj, dict):
        if all(k in obj for k in ('entry_time', 'stock_id', 'date', 'signal_class')):
            yield obj
        else:
            for value in obj.values():
                if isinstance(value, (dict, list)):
                    yield from _raw_rows_with_entry_time(value)
    elif isinstance(obj, list):
        for value in obj:
            if isinstance(value, (dict, list)):
                yield from _raw_rows_with_entry_time(value)


def _taiex_rows(obj):
    found=[]
    def visit(x):
        if isinstance(x, dict):
            day=x.get('date',x.get('day',x.get('trade_date')))
            close=_float(x.get('close',x.get('收盤價')))
            if day and close is not None:
                found.append({**x,'date':str(day)[:10],'close':close})
            else:
                for value in x.values(): visit(value)
        elif isinstance(x,list):
            for value in x: visit(value)
    visit(obj)
    return sorted({r['date']:r for r in found}.values(),key=lambda r:r['date'])


def _float(value):
    try:
        x = float(value)
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def _ro_db():
    if not DB.is_file():
        raise RuntimeError(f'missing SQLite: {DB}')
    conn = sqlite3.connect(DB.resolve().as_uri() + '?mode=ro', uri=True)
    conn.execute('PRAGMA query_only=ON')
    return conn


def _daily(conn, sid, day, before=True, limit=180):
    op = '<' if before else '>='
    order = 'DESC' if before else 'ASC'
    rows = conn.execute(
        f'SELECT day,open,high,low,close FROM daily_ohlcv '
        f'WHERE symbol=? AND day{op}? ORDER BY day {order} LIMIT ?',
        (sid, day, limit)).fetchall()
    out = [dict(date=r[0], open=float(r[1]), high=float(r[2]),
                low=float(r[3]), close=float(r[4])) for r in rows]
    return list(reversed(out)) if before else out


def _send_minute(event):
    raw = event.get('line_sent_at_utc') or event.get('line_sent_at')
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace('Z', '+00:00'))
        if dt.tzinfo is None:
            return None
        return dt.astimezone(TPE).strftime('%H:%M')
    except (ValueError, TypeError):
        return None


def _entry_and_sessions(traj, event, conn, sid, day, trading_days):
    minutes = sorted(traj.get('trajectory_raw_1m') or [], key=lambda b: str(b.get('minute', ''))[:5])
    sent_minute = _send_minute(event)
    if not sent_minute:
        return None, None, 'LINE_SENT_TIME_MISSING_OR_INVALID'
    # Strictly later minute label prevents using the send minute or earlier bars.
    later = [b for b in minutes if str(b.get('minute', ''))[:5] > sent_minute]
    if not later:
        return None, None, 'NO_MINUTE_AFTER_LINE_SEND'
    entry_bar = later[0]
    entry = _float(entry_bar.get('open'))
    if not entry or entry <= 0:
        return None, None, 'INVALID_ENTRY_OPEN'
    wanted = [day] + [d for d in trading_days if d > day][:15]
    same_day = _daily(conn, sid, day, before=False, limit=180)
    bydate = {r['date']: r for r in same_day}
    d0 = bydate.get(day)
    # Entry-day OHLC high/low are forbidden: only post-entry minute bars are used.
    close0 = d0['close'] if d0 else _float(minutes[-1].get('close'))
    if close0 is None:
        return None, None, 'ENTRY_DAY_CLOSE_MISSING'
    sessions = [{'date': day, 'open': entry, 'close': close0,
                 'minute_bars': later, 'daily': d0}]
    for trade_day in wanted[1:]:
        bar = bydate.get(trade_day)
        sessions.append(bar if bar else {'date': trade_day, 'missing': True})
    prior = _daily(conn, sid, day, before=True, limit=180)
    return entry, (sessions, prior, entry_bar), None


def _walk(strategy, sessions, prior, entry, cls, horizon):
    # Dn means n complete trading sessions AFTER the entry date (T+1..T+n).
    if len(sessions) < horizon + 1:
        return {'complete': False, 'reason': 'HORIZON_NOT_MATURE'}
    if any(s.get('missing') for s in sessions[:horizon + 1]):
        return {'complete': False, 'reason': 'MISSING_STOCK_BAR_ON_TAIEX_SESSION'}
    target = entry * (1 + TARGET.get(cls, 0.10))
    reached = lambda value: float(value) >= target - max(1e-9, abs(target) * 1e-12)
    closes = [x['close'] for x in prior]
    peak, max_dd, max_up, mae = entry, 0.0, 0.0, 0.0
    target_hit = False
    down5_before_target = False
    exit_date = exit_price = exit_reason = None
    exit_day = None
    pending_ma_exit = False
    risk_path_uncertain = False
    for idx, sess in enumerate(sessions[:horizon + 1]):
        # A prior close-below-10MA signal executes at this session's OPEN.
        if pending_ma_exit:
            exit_date, exit_price, exit_reason, exit_day = sess['date'], sess['open'], 'CLOSE_BELOW_10MA_NEXT_OPEN', idx
            mae = min(mae, (exit_price / entry - 1) * 100)
            max_dd = min(max_dd, (exit_price / peak - 1) * 100)
            break
        # Stop/take-profit gap opens are handled at the open before intraday data.
        if reached(sess['open']):
            target_hit = True
            if strategy == 'target_or_10ma':
                exit_date, exit_price, exit_reason, exit_day = sess['date'], sess['open'], 'TARGET_GAP_OPEN', idx
                break
        if idx == 0:
            bars = sess['minute_bars']
            for bar in bars:
                o, hi, lo = (_float(bar.get(k)) for k in ('open', 'high', 'low'))
                if None in (o, hi, lo):
                    return {'complete': False, 'reason': 'INVALID_MINUTE_BAR'}
                peak = max(peak, hi); max_up = max(max_up, (hi / entry - 1) * 100)
                dd = (lo / peak - 1) * 100; max_dd = min(max_dd, dd)
                mae = min(mae, (lo / entry - 1) * 100)
                if not target_hit and dd <= -5:
                    down5_before_target = True
                if reached(hi):
                    target_hit = True
                    if strategy == 'target_or_10ma':
                        risk_path_uncertain = risk_path_uncertain or lo < hi
                        px = o if o >= target else target
                        exit_date, exit_price, exit_reason, exit_day = sess['date'], px, 'TARGET_INTRADAY', idx
                        break
            if exit_date:
                break
        else:
            d = sess
            o, hi, lo, close = (d[k] for k in ('open', 'high', 'low', 'close'))
            peak = max(peak, hi); max_up = max(max_up, (hi / entry - 1) * 100)
            dd = (lo / peak - 1) * 100; max_dd = min(max_dd, dd)
            mae = min(mae, (lo / entry - 1) * 100)
            if not target_hit and dd <= -5:
                down5_before_target = True
            if reached(hi):
                target_hit = True
                if strategy == 'target_or_10ma':
                    risk_path_uncertain = True
                    px = o if o >= target else target
                    exit_date, exit_price, exit_reason, exit_day = d['date'], px, 'TARGET_DAILY', idx
                    break
        close = sess['close']
        closes.append(close)
        if len(closes) >= 10 and close < mean(closes[-10:]):
            pending_ma_exit = True
    last = sessions[horizon]
    if exit_date is None:
        mark = last['close']
        state = 'OPEN_AT_HORIZON'
        if pending_ma_exit:
            state = 'MA_EXIT_PENDING_NEXT_OPEN'
    else:
        mark = exit_price
        state = 'CLOSED'
    sell_day = exit_date or last['date']
    tax = TAX_DAY if exit_date and exit_date == sessions[0]['date'] else TAX_NORMAL
    net = ((mark * (1 - SELL_FEE - tax)) / (entry * (1 + BUY_FEE)) - 1) * 100
    return {'complete': True, 'state': state, 'entry': entry,
            'sell_date': exit_date, 'sell_price': exit_price,
            'mark_date': None if exit_date else last['date'],
            'mark_price': None if exit_date else mark,
            'exit_reason': exit_reason or state,
            'held_days': (0 if exit_day == 0 else exit_day) if exit_day is not None else horizon,
            'mdd_from_peak_pct': max_dd, 'mae_from_entry_pct': mae,
            'max_drawdown_pct': max_dd, 'max_adverse_from_entry_pct': mae,
            'max_favorable_pct': max_up, 'target_hit': target_hit,
            'risk_path_uncertain': risk_path_uncertain,
            'risk_uncertainty_reason': 'OHLC_HIGH_LOW_ORDER_UNKNOWN' if risk_path_uncertain else None,
            'down5_before_target': down5_before_target,
            'net_return_pct': net, 'tax_rate': tax}


def _stats(rows):
    rs = [r['net_return_pct'] for r in rows if r.get('complete')]
    if not rs:
        return {'n_complete': 0, 'n_censored': len(rows)}
    wins = [x for x in rs if x > 0]; losses = [x for x in rs if x < 0]
    return {'n_complete': len(rs), 'n_censored': len(rows)-len(rs),
            'avg_mdd_from_peak_pct': mean(r['mdd_from_peak_pct'] for r in rows if r.get('complete')),
            'avg_mae_from_entry_pct': mean(r['mae_from_entry_pct'] for r in rows if r.get('complete')),
            'avg_max_drawdown_pct': mean(r['mdd_from_peak_pct'] for r in rows if r.get('complete')),
            'avg_max_adverse_pct': mean(r['mae_from_entry_pct'] for r in rows if r.get('complete')),
            'avg_max_favorable_pct': mean(r['max_favorable_pct'] for r in rows if r.get('complete')),
            'mae_down_5pct_rate': mean(r['mae_from_entry_pct'] <= -5 for r in rows if r.get('complete')),
            'mae_down_10pct_rate': mean(r['mae_from_entry_pct'] <= -10 for r in rows if r.get('complete')),
            'mdd_down_5pct_rate': mean(r['mdd_from_peak_pct'] <= -5 for r in rows if r.get('complete')),
            'mdd_down_10pct_rate': mean(r['mdd_from_peak_pct'] <= -10 for r in rows if r.get('complete')),
            'down_5pct_rate': mean(r['mae_from_entry_pct'] <= -5 for r in rows if r.get('complete')),
            'down_10pct_rate': mean(r['mae_from_entry_pct'] <= -10 for r in rows if r.get('complete')),
            'loss_rate': sum(x < 0 for x in rs)/len(rs),
            'avg_net_pct': mean(rs), 'median_net_pct': median(rs),
            'avg_win_pct': mean(wins) if wins else None,
            'avg_loss_pct': mean(losses) if losses else None,
            'profit_factor': sum(wins)/abs(sum(losses)) if losses else None,
            'avg_hold_days': mean(r['held_days'] for r in rows if r.get('complete')),
            'target_hit_rate': mean(bool(r['target_hit']) for r in rows if r.get('complete')),
            'no_down5_before_target_rate': (mean(not r['down5_before_target'] for r in rows
                if r.get('complete') and r['target_hit'])
                if any(r.get('complete') and r['target_hit'] for r in rows) else None)}


def main():
    for p in (F15, DB, TAIEX, ORIGINAL_JSON, ORIGINAL_PY):
        if not p.exists():
            raise SystemExit(f'STOP_MISSING_SOURCE {p}')
    OUT.mkdir(parents=True, exist_ok=True)
    research_obj = json.loads(ORIGINAL_JSON.read_text(encoding='utf-8'))
    try:
        original_ns = runpy.run_path(
            str(ORIGINAL_PY), run_name='_quality_backtest_original_research'
        )
        if 'items' not in original_ns:
            raise RuntimeError('class_research_v2.py does not expose items')
        originals = _pair_research_items(research_obj, original_ns['items'])
    except Exception as exc:
        raise SystemExit(
            f'STOP: original ordered pairing failed: {type(exc).__name__}: {exc}'
        )
    taiex_obj = json.loads(TAIEX.read_text(encoding='utf-8'))
    taiex_rows = _taiex_rows(taiex_obj)
    # Map only the requested research sample identities to F15. Each JSON is released immediately.
    target_ids = {k for k, row in originals.items()
                  if any(row['groups'].get(g) for g in ('A', 'B', 'C'))}
    trajectories = {}
    for daydir in sorted(F15.iterdir()):
        if not daydir.is_dir() or not START <= daydir.name <= END:
            continue
        for path in daydir.glob('*.json'):
            if path.name == 'manifest.json':
                continue
            try:
                x = json.loads(path.read_text(encoding='utf-8'))
                ident = x.get('identity', {})
                key = identity(ident)
                if key in target_ids and key not in trajectories:
                    ev = x.get('production_event_snapshot') or {}
                    if ev.get('line_sent') is True and key[2] != 'VCP':
                        trajectories[key] = x
            except (OSError, ValueError, TypeError):
                continue
    if not trajectories:
        raise SystemExit('STOP: no original sample identities matched delivered F15 trajectories')
    conn = sqlite3.connect(DB.resolve().as_uri()+'?mode=ro', uri=True)
    conn.execute('PRAGMA query_only=ON')
    trades, memberships, unknown_rows, market_labels = [], {}, [], {}
    taiex_calendar = [r['date'] for r in taiex_rows]
    if not taiex_calendar:
        raise SystemExit('STOP: TAIEX file contains no usable trading calendar dates')
    for key, research_row in originals.items():
        if key[0] < START or key[0] > END or key[2] == 'VCP':
            continue
        traj = trajectories.get(key)
        if not traj:
            unknown_rows.append({'key': key, 'reason': 'F15_IDENTITY_NOT_FOUND_OR_NOT_LINE_SENT'})
            continue
        day, sid, cls, recog = key
        event = traj.get('production_event_snapshot') or {}
        minutes = traj.get('trajectory_raw_1m') or []
        source_groups = research_row['groups']
        gain = research_row['gain']
        is_unknown = (sid, day) in UNKNOWN_IDS
        market_label = research_row['market_regime']
        group_a, group_b, group_c = (bool(source_groups.get(g)) for g in ('A', 'B', 'C'))
        entry, built, entry_error = _entry_and_sessions(traj, event, conn, sid, day, taiex_calendar)
        if is_unknown:
            unknown_rows.append({'date': day, 'stock_id': sid, 'signal_class': cls,
                                 'recognition_time': recog,
                                 'reason': 'KNOWN_UNKNOWN_7822_5438'})
        memberships[key] = {'A': group_a, 'B': group_b, 'C': group_c,
                            'unknown': is_unknown, 'gain': gain}
        market_labels[key]=market_label
        if entry is None:
            unknown_rows.append({'date': day, 'stock_id': sid, 'signal_class': cls,
                                 'recognition_time': recog, 'reason': entry_error})
            base = {'stock_id': sid, 'name': event.get('stock_name') or sid,
                    'date': day, 'signal_class': cls, 'recognition_gain_pct': gain,
                    'recognition_time': recog, 'entry_minute': None, 'buy_price': None,
                    'groups': ','.join(g for g in ('A','B','C') if memberships[key][g]),
                    'new_logic_unknown': is_unknown, 'entry_error': entry_error,
                    'market_regime': market_label or 'UNCLASSIFIED'}
            for strat in ('target_or_10ma', '10ma_only'):
                for h in (3,5,10,15):
                    trades.append({**base, 'strategy': strat, 'horizon_days': h,
                                   'complete': False, 'reason': entry_error})
            continue
        sessions, prior, entry_bar = built
        name = (event.get('stock_name') or traj.get('identity', {}).get('stock_name') or sid)
        base = {'stock_id': sid, 'name': name, 'date': day, 'signal_class': cls,
                'recognition_gain_pct': gain, 'recognition_time': recog,
                'entry_minute': entry_bar.get('minute'), 'buy_price': entry,
                'groups': ','.join(g for g in ('A','B','C') if memberships[key][g]),
                'new_logic_unknown': is_unknown,
                'market_regime': market_label or 'UNCLASSIFIED'}
        for strat in ('target_or_10ma', '10ma_only'):
            for h in (3,5,10,15):
                result = _walk(strat, sessions, prior, entry, cls, h)
                trades.append({**base, 'strategy': strat, 'horizon_days': h, **result})
    conn.close()
    counts = {g: sum(bool(m[g]) for m in memberships.values()) for g in ('A','B','C')}
    selected = {k for k,m in memberships.items() if m['A'] or m['B'] or m['C']}
    missing_selected = sorted(k for k in selected if k not in trajectories)
    if counts != {'A':55,'B':22,'C':4}:
        (OUT/'preflight.json').write_text(json.dumps({'status':'BLOCKED_GROUP_COUNTS', 'counts':counts,
            'matched_trajectories':len(trajectories), 'original_records':len(originals)}, ensure_ascii=False,indent=2),encoding='utf-8')
        raise SystemExit(f'STOP: group counts differ from locked sample expectations: {counts}; see {OUT}/preflight.json')
    if missing_selected:
        (OUT/'preflight.json').write_text(json.dumps({'status':'BLOCKED_SELECTED_F15_MISSING',
            'missing_selected_identities':missing_selected, 'counts':counts}, ensure_ascii=False,indent=2),encoding='utf-8')
        raise SystemExit(f'STOP: {len(missing_selected)} selected original signals have no delivered F15 trajectory; see {OUT}/preflight.json')
    unclassified_selected=[k for k in selected if not market_labels.get(k)]
    if unclassified_selected:
        (OUT/'preflight.json').write_text(json.dumps({'status':'BLOCKED_ORIGINAL_MARKET_CLASSIFIER_UNRESOLVED',
            'unclassified_selected_identities':unclassified_selected,
            'market_source':'class_research_v2.py items[*].market'}, ensure_ascii=False,indent=2),encoding='utf-8')
        raise SystemExit('STOP: original items market label missing for selected signals; see preflight.json')
    # Exclusion sensitivity: 7822/9-30 and 5438/11-09 remain in base, removed only here.
    for row in trades:
        row['sensitivity_excluded_unknown'] = (row['stock_id'], row['date']) in UNKNOWN_IDS
    fields = sorted({k for r in trades for k in r})
    with (OUT/'trades.csv').open('w', newline='', encoding='utf-8-sig') as f:
        w=csv.DictWriter(f,fieldnames=fields); w.writeheader(); w.writerows(trades)
    stats_rows=[]
    sets={'A':lambda m:m['A'], 'B':lambda m:m['B'], 'C':lambda m:m['C'],
          'A_minus_B':lambda m:m['A'] and not m['B'],
          'B_minus_C':lambda m:m['B'] and not m['C'], 'C_exclusive':lambda m:m['C']}
    trade_by_key={(r['date'],r['stock_id'],r['signal_class'],r['recognition_time'],r['strategy'],r['horizon_days']):r for r in trades}
    for group, pred in sets.items():
        keys=[k for k,m in memberships.items() if pred(m)]
        for strategy in ('target_or_10ma','10ma_only'):
            for h in (3,5,10,15):
                vals=[trade_by_key[(k[0],k[1],k[2],k[3],strategy,h)] for k in keys
                      if (k[0],k[1],k[2],k[3],strategy,h) in trade_by_key]
                stats_rows.append({'group':group,'strategy':strategy,'horizon_days':h,
                                   **_stats(vals)})
                kept=[r for r in vals if not r['sensitivity_excluded_unknown']]
                stats_rows.append({'group':group+'_exclude_known_unknowns','strategy':strategy,
                                   'horizon_days':h,**_stats(kept)})
    # P1/A/B/C, market-state and signal-month splits are descriptive only.
    for base_group, pred in sets.items():
        selected_keys = [k for k,m in memberships.items() if pred(m)]
        for split_name, split_fn in (
            ('signal_class', lambda k: k[2]),
            ('market_regime', lambda k: market_labels.get(k,'UNCLASSIFIED')),
            ('signal_month', lambda k: k[0][:7])):
            labels=defaultdict(list)
            for k in selected_keys:
                labels[str(split_fn(k))].append(k)
            for label, keys in labels.items():
                for strategy in ('target_or_10ma','10ma_only'):
                    for h in (3,5,10,15):
                        vals=[trade_by_key[(k[0],k[1],k[2],k[3],strategy,h)] for k in keys
                              if (k[0],k[1],k[2],k[3],strategy,h) in trade_by_key]
                        stats_rows.append({'group':base_group+'_'+split_name+':'+label,
                                           'strategy':strategy,'horizon_days':h, **_stats(vals)})
    if stats_rows:
        with (OUT/'statistics.csv').open('w',newline='',encoding='utf-8-sig') as f:
            w=csv.DictWriter(f,fieldnames=sorted({k for r in stats_rows for k in r}));w.writeheader();w.writerows(stats_rows)
    print('GROUP / STRATEGY / Dn | N complete/censored | avg net | median net | loss | PF | target hit')
    for r in stats_rows:
        if r['group'] in ('A','B','C','A_minus_B','B_minus_C','C_exclusive'):
            print(f"{r['group']} / {r['strategy']} / D{r['horizon_days']} | "
                  f"{r.get('n_complete',0)}/{r.get('n_censored',0)} | "
                  f"{r.get('avg_net_pct')} | {r.get('median_net_pct')} | "
                  f"{r.get('loss_rate')} | {r.get('profit_factor')} | {r.get('target_hit_rate')}")
    (OUT/'unknown.csv').write_text('date,stock_id,signal_class,recognition_time,reason\n' + ''.join(
        f"{r.get('date','')},{r.get('stock_id','')},{r.get('signal_class','')},{r.get('recognition_time','')},{r.get('reason','')}\n" for r in unknown_rows),encoding='utf-8')
    # Record original research artifacts and expose the available market-label schema.
    sha = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
    market_keys=sorted({k for r in taiex_rows for k in r.keys()})
    summary={'status':'PASS', 'original_json_records':len(originals), 'matched_F15':len(trajectories),
             'base_group_counts':counts, 'known_unknowns':sorted([list(x) for x in UNKNOWN_IDS]),
             'outputs':str(OUT), 'source_limits':{'market_regime':'class_research_v2.py items[*].market; missing labels stop preflight',
             'market_fields_in_taiex_file':market_keys,
             'group_membership_source':'entry_time-sorted, stock/date-deduplicated JSON paired in order with class_research_v2.py::items; date and signal_class checked',
             'no_live_api':True,'sqlite_read_only':True},
             'source_sha256':{'research_json':sha(ORIGINAL_JSON),'research_python':sha(ORIGINAL_PY),
                              'taiex_daily':sha(TAIEX)}}
    (OUT/'summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf-8')
    (OUT/'report.txt').write_text(
        'quality_backtest_v1\n'
        f"range={START}..{END}\n"
        f"research identities={len(originals)}; F15 matched={len(trajectories)}\n"
        f"groups={counts}; unknown records={len(unknown_rows)}\n"
        'D3/D5/D10/D15 count subsequent complete trading sessions after entry date.\n'
        'No complete future horizon is scored as a failure.\n'
        'Market regime follows original per-signal labels; missing labels are UNKNOWN.\n'
        f"Outputs: {OUT}\n", encoding='utf-8')
    print(json.dumps(summary,ensure_ascii=False,indent=2))
    print('Wrote trades.csv, statistics.csv, unknown.csv, summary.json under',OUT)


if __name__ == '__main__':
    main()

