"""Offline, read-only MA pressure study for delivered non-VCP B signals.

Run on the Render Worker after market close. The script reads F15 JSON one file
at a time and queries only the required symbol/date windows from SQLite.
"""
from __future__ import annotations

import csv
import json
import math
import runpy
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from statistics import mean, median
from zoneinfo import ZoneInfo

ROOT = Path('/var/data/stock-alert')
APP_ROOT = Path('/opt/render/project/src')
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

F15_ROOT = ROOT / 'f15_eod' / 'trajectory_v1'
DB_PATH = ROOT / 'shared_history_stage_v1.sqlite3'
TAIEX_PATH = ROOT / 'market_data' / 'taiex_daily.json'
RESEARCH_ROOT = ROOT / 'research' / 'quality_v1'
RAW_RESEARCH = RESEARCH_ROOT / 'b_signal_research_v1.json'
ORIGINAL_RESEARCH = RESEARCH_ROOT / 'class_research_v2.py'
OUT = Path('/tmp/ma_pressure_research_v1')
TPE = ZoneInfo('Asia/Taipei')
HORIZONS = (3, 5, 10, 15)
TARGET_PCT = {'P1': 10.0, 'A': 10.0, 'B': 15.0, 'C': 20.0}
MA_PERIODS = (5, 10, 20, 100)
PRESSURE_GROUPS = ('NO_PRESSURE', '5MA', '10MA', '20MA', '100MA')
FOCUS = ('8415', '2026-11-11')


def _float(value):
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def _f15_identity(record):
    identity = record.get('identity') or {}
    required = ('date', 'stock_id', 'signal_class', 'recognition_time')
    if not all(identity.get(key) for key in required):
        return None
    return (str(identity['date'])[:10], str(identity['stock_id']).zfill(4),
            str(identity['signal_class']).upper(), str(identity['recognition_time'])[:5])


def _raw_research_rows(obj):
    if isinstance(obj, dict):
        if all(key in obj for key in ('entry_time', 'stock_id', 'date', 'signal_class')):
            yield obj
        else:
            for value in obj.values():
                if isinstance(value, (dict, list)):
                    yield from _raw_research_rows(value)
    elif isinstance(obj, list):
        for value in obj:
            if isinstance(value, (dict, list)):
                yield from _raw_research_rows(value)


def original_market_labels(raw_json, items):
    """Reuse the established ordered raw-JSON/items pairing; no reclassification."""
    rows = sorted(_raw_research_rows(raw_json), key=lambda row: str(row['entry_time']))
    unique, seen = [], set()
    for row in rows:
        identity = (str(row['stock_id']).zfill(4), str(row['date'])[:10])
        if identity not in seen:
            seen.add(identity)
            unique.append(row)
    if len(unique) != len(items):
        raise RuntimeError(f'original research pairing count mismatch: {len(unique)} != {len(items)}')
    labels = {}
    for index, (raw, item) in enumerate(zip(unique, items), 1):
        day = str(raw['date'])[:10]
        signal = str(raw['signal_class']).upper()
        if day != str(item.get('date', ''))[:10] or signal != str(item.get('signal', '')).upper():
            raise RuntimeError(f'original research pair mismatch at row {index}: {day}/{signal}')
        if 'market' not in item:
            raise RuntimeError(f'original research items[{index}] missing market')
        labels[(day, str(raw['stock_id']).zfill(4), signal)] = str(item['market'])
    return labels


def _weekly_rows(rows):
    """Same ISO-week OHLC aggregation used by quality_v1."""
    from datetime import date
    weeks = {}
    for row in rows:
        key = date.fromisoformat(str(row['date'])).isocalendar()[:2]
        high, low, close = (float(row[name]) for name in ('high', 'low', 'close'))
        if key not in weeks:
            weeks[key] = [high, low, close]
        else:
            weeks[key][0] = max(weeks[key][0], high)
            weeks[key][1] = min(weeks[key][1], low)
            weeks[key][2] = close
    return list(weeks.values())


def _weekly_kd_up(rows):
    weeks = _weekly_rows(rows)
    if len(weeks) < 21:
        return None
    k = d = 50.0
    previous_k = None
    for index in range(8, len(weeks)):
        window = weeks[index - 8:index + 1]
        high = max(row[0] for row in window)
        low = min(row[1] for row in window)
        rsv = (weeks[index][2] - low) / (high - low) * 100 if high > low else 50
        previous_k = k
        k = k * 2 / 3 + rsv / 3
        d = d * 2 / 3 + k / 3
    return k > d and k > previous_k


def pressure_features(prior_daily, recognition_price):
    """Compute MA5/10/20/100 using only completed daily closes before signal day."""
    price = _float(recognition_price)
    closes = [_float(row.get('close')) for row in prior_daily]
    closes = [value for value in closes if value is not None]
    mas = {
        period: (mean(closes[-period:]) if price and len(closes) >= period else None)
        for period in MA_PERIODS
    }
    if not price or any(mas[period] is None for period in MA_PERIODS):
        return {
            'status': 'UNKNOWN', 'reason': 'INSUFFICIENT_PRIOR_DAILY_CLOSES_OR_PRICE',
            'recognition_price': price,
            **{f'ma{period}': mas[period] for period in MA_PERIODS},
            'pressure_group': 'UNKNOWN',
        }
    pressured = [period for period in MA_PERIODS if price <= mas[period]]
    group = f'{max(pressured)}MA' if pressured else 'NO_PRESSURE'
    return {
        'status': 'KNOWN', 'reason': None, 'recognition_price': price,
        **{f'ma{period}': mas[period] for period in MA_PERIODS},
        'pressure_flags': {f'ma{period}': price <= mas[period] for period in MA_PERIODS},
        'pressure_group': group,
    }


def _ro_connection(path):
    if not path.is_file():
        raise RuntimeError(f'missing SQLite database: {path}')
    connection = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)
    connection.execute('PRAGMA query_only=ON')
    return connection


def _daily_rows(connection, symbol, day, before, limit):
    if before:
        sql = ('SELECT day,open,high,low,close FROM daily_ohlcv '
               'WHERE symbol=? AND day<? ORDER BY day DESC LIMIT ?')
    else:
        sql = ('SELECT day,open,high,low,close FROM daily_ohlcv '
               'WHERE symbol=? AND day>=? ORDER BY day ASC LIMIT ?')
    rows = connection.execute(sql, (symbol, day, limit)).fetchall()
    out = [dict(date=row[0], open=float(row[1]), high=float(row[2]),
                low=float(row[3]), close=float(row[4])) for row in rows]
    return list(reversed(out)) if before else out


def _line_sent_minute(event):
    value = event.get('line_sent_at_utc') or event.get('line_sent_at')
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        if parsed.tzinfo is None:
            return None
        return parsed.astimezone(TPE).strftime('%H:%M')
    except (TypeError, ValueError):
        return None


def _momentum(record, day, recognition_time, prior_daily):
    """Call the deployed quality formula; expose only OSC and weekly-KD features."""
    from line_quality_hint_v1 import assess_quality
    result = assess_quality(prior_daily, record.get('trajectory_raw_1m') or [], day,
                            recognition_time)
    if result.get('status') != 'EVALUATED':
        return {'osc_positive_rising': None, 'weekly_kd_bullish': None,
                'osc': None, 'osc_delta': None,
                'reason': result.get('reason') or 'QUALITY_FEATURES_UNAVAILABLE'}
    inputs = result.get('inputs') or {}
    osc, delta, weekly = inputs.get('osc'), inputs.get('osc_delta'), inputs.get('weekly_up')
    if osc is None or delta is None or weekly is None:
        return {'osc_positive_rising': None, 'weekly_kd_bullish': None,
                'osc': osc, 'osc_delta': delta, 'reason': 'QUALITY_FEATURES_INCOMPLETE'}
    return {
        'osc_positive_rising': bool(osc > 0 and delta > 0),
        'weekly_kd_bullish': bool(weekly), 'osc': osc, 'osc_delta': delta,
        'reason': None,
    }


def _validated_minutes(record, recognition_time):
    bars = record.get('trajectory_raw_1m') or []
    by_minute = {}
    for bar in bars:
        minute = str(bar.get('minute', ''))[:5]
        if minute:
            by_minute.setdefault(minute, []).append(bar)
    match = by_minute.get(str(recognition_time)[:5], [])
    price = _float((record.get('causal_anchor') or {}).get('recognition_price'))
    if len(match) != 1 or price is None:
        return None, None, 'RECOGNITION_PRICE_OR_MINUTE_MISSING_AMBIGUOUS'
    minute_close = _float(match[0].get('close'))
    if minute_close is None or not math.isclose(price, minute_close, rel_tol=1e-8, abs_tol=1e-6):
        return None, None, 'CAUSAL_ANCHOR_MINUTE_PRICE_MISMATCH'
    return price, bars, None


def _evaluate_performance(record, event, conn, symbol, day, signal_class, calendar):
    sent = _line_sent_minute(event)
    if sent is None:
        return {'entry_price': None, 'entry_minute': None,
                'reason': 'LINE_SENT_TIME_MISSING_OR_INVALID'}
    bars = record.get('trajectory_raw_1m') or []
    after_send = [bar for bar in bars if str(bar.get('minute', ''))[:5] > sent]
    if not after_send:
        return {'entry_price': None, 'entry_minute': None,
                'reason': 'NO_MINUTE_AFTER_LINE_SEND'}
    entry_bar = after_send[0]
    entry_price = _float(entry_bar.get('open'))
    if not entry_price or entry_price <= 0:
        return {'entry_price': None, 'entry_minute': None, 'reason': 'INVALID_ENTRY_OPEN'}

    entry_minute = str(entry_bar.get('minute', ''))[:5]
    entry_day_bars = [bar for bar in after_send
                      if str(bar.get('minute', ''))[:5] >= entry_minute]
    if not entry_day_bars:
        return {'entry_price': entry_price, 'entry_minute': entry_minute,
                'reason': 'ENTRY_DAY_MINUTES_MISSING'}
    future_days = [date for date in calendar if date > day][:15]
    future_daily = _daily_rows(conn, symbol, day, before=False, limit=16)
    future_by_day = {row['date']: row for row in future_daily}
    prior = _daily_rows(conn, symbol, day, before=True, limit=260)
    day0 = future_by_day.get(day)
    if day0 is None:
        return {'entry_price': entry_price, 'entry_minute': entry_minute,
                'reason': 'ENTRY_DAY_DAILY_CLOSE_MISSING'}

    daily_sequence = []
    missing_dates = []
    for future_day in future_days:
        bar = future_by_day.get(future_day)
        if bar is None:
            missing_dates.append(future_day)
            daily_sequence.append(None)
        else:
            daily_sequence.append(bar)

    target_pct = TARGET_PCT.get(signal_class)
    if target_pct is None:
        return {'entry_price': entry_price, 'entry_minute': entry_minute,
                'reason': 'UNKNOWN_SIGNAL_CLASS'}
    target_price = entry_price * (1 + target_pct / 100)
    first_break = None
    max_gain_before_break = None
    observed = []
    for bar in entry_day_bars:
        high, low = _float(bar.get('high')), _float(bar.get('low'))
        if high is None or low is None:
            return {'entry_price': entry_price, 'entry_minute': entry_minute,
                    'reason': 'INVALID_ENTRY_DAY_MINUTE_BAR'}
        # OHLC minute bars do not establish whether that bar's low preceded its high.
        observed.append((day, high, low, True))
    for future_day, bar in zip(future_days, daily_sequence):
        if bar is not None:
            # Daily OHLC likewise cannot order high and low within the session.
            observed.append((future_day, bar['high'], bar['low'], True))

    result = {
        'entry_price': entry_price, 'entry_minute': entry_minute,
        'target_pct': target_pct, 'target_price': target_price,
        'first_close_below_10ma_date': first_break,
        'max_gain_before_first_10ma_break_pct': max_gain_before_break,
        'performance_reason': None,
    }
    for horizon in HORIZONS:
        required = future_days[:horizon]
        complete = len(required) == horizon and all(day in future_by_day for day in required)
        # Market-session calendar alignment is explicit; no missing stock bar is scored as failure.
        result[f'complete_D{horizon}'] = complete
        if not complete:
            result[f'hit_D{horizon}'] = None
            result[f'days_to_hit_D{horizon}'] = None
            result[f'mae_before_hit_D{horizon}'] = None
            result[f'mae_D{horizon}'] = None
            result[f'mfe_D{horizon}'] = None
            result[f'mae_before_hit_uncertain_D{horizon}'] = None
            continue

        upto_date = required[-1]
        window = [item for item in observed if item[0] <= upto_date]
        # Include entry-day bars, and require every post-signal trading day's daily bar.
        if not window:
            result[f'hit_D{horizon}'] = None
            result[f'days_to_hit_D{horizon}'] = None
            result[f'mae_before_hit_D{horizon}'] = None
            result[f'mae_D{horizon}'] = None
            result[f'mfe_D{horizon}'] = None
            result[f'mae_before_hit_uncertain_D{horizon}'] = None
            continue
        min_low, max_high = entry_price, entry_price
        hit_day_index = None
        mae_at_hit = None
        mae_order_uncertain = None
        for obs_day, high, low, order_uncertain in window:
            max_high = max(max_high, high)
            min_low = min(min_low, low)
            if hit_day_index is None and high >= target_price:
                hit_day_index = 0 if obs_day == day else (future_days.index(obs_day) + 1)
                mae_at_hit = (min_low / entry_price - 1) * 100
                mae_order_uncertain = order_uncertain
        result[f'hit_D{horizon}'] = hit_day_index is not None
        result[f'days_to_hit_D{horizon}'] = hit_day_index
        result[f'mae_before_hit_D{horizon}'] = mae_at_hit
        result[f'mae_before_hit_uncertain_D{horizon}'] = mae_order_uncertain
        result[f'mae_D{horizon}'] = (min_low / entry_price - 1) * 100
        result[f'mfe_D{horizon}'] = (max_high / entry_price - 1) * 100

    # First close below the rolling 10MA and maximum post-entry rise through that close.
    close_history = [row['close'] for row in prior]
    close_history.append(day0['close'])
    first_break = None
    peak = max((float(bar['high']) for bar in entry_day_bars), default=entry_price)
    max_gain_before_break = (peak / entry_price - 1) * 100
    if len(close_history) >= 10 and close_history[-1] < mean(close_history[-10:]):
        first_break = day
    for future_index, future_day in enumerate(future_days):
        bar = future_by_day.get(future_day)
        if bar is None:
            break
        close_history.append(bar['close'])
        peak = max(peak, bar['high'])
        max_gain_before_break = (peak / entry_price - 1) * 100
        if len(close_history) >= 10 and bar['close'] < mean(close_history[-10:]):
            first_break = future_day
            break
    result['first_close_below_10ma_date'] = first_break
    result['max_gain_before_first_10ma_break_pct'] = max_gain_before_break
    result['down_5pct_by_D15'] = (result.get('mae_D15') <= -5
                                  if result.get('mae_D15') is not None else None)
    result['down_10pct_by_D15'] = (result.get('mae_D15') <= -10
                                   if result.get('mae_D15') is not None else None)
    return result


def _stats_for(rows, group_name):
    result = {'group': group_name, 'n': len(rows),
              'distinct_signal_dates': len({row['date'] for row in rows})}
    for horizon in HORIZONS:
        complete = [row for row in rows if row.get(f'complete_D{horizon}') is True]
        hits = [row for row in complete if row.get(f'hit_D{horizon}') is True]
        mae = [row[f'mae_D{horizon}'] for row in complete if row.get(f'mae_D{horizon}') is not None]
        mfe = [row[f'mfe_D{horizon}'] for row in complete if row.get(f'mfe_D{horizon}') is not None]
        mae_to_hit = [row[f'mae_before_hit_D{horizon}'] for row in hits
                      if row.get(f'mae_before_hit_D{horizon}') is not None]
        hit_days = [row[f'days_to_hit_D{horizon}'] for row in hits
                    if row.get(f'days_to_hit_D{horizon}') is not None]
        result.update({
            f'n_complete_D{horizon}': len(complete),
            f'hit_rate_D{horizon}': len(hits) / len(complete) if complete else None,
            f'mean_mae_before_hit_D{horizon}': mean(mae_to_hit) if mae_to_hit else None,
            f'mean_mae_D{horizon}': mean(mae) if mae else None,
            f'mean_mfe_D{horizon}': mean(mfe) if mfe else None,
            f'down5_rate_D{horizon}': mean(value <= -5 for value in mae) if mae else None,
            f'down10_rate_D{horizon}': mean(value <= -10 for value in mae) if mae else None,
            f'mean_days_to_hit_D{horizon}': mean(hit_days) if hit_days else None,
            f'median_days_to_hit_D{horizon}': median(hit_days) if hit_days else None,
        })
    first_break_gains = [row['max_gain_before_first_10ma_break_pct'] for row in rows
                         if row.get('max_gain_before_first_10ma_break_pct') is not None]
    result['mean_max_gain_before_10ma_break_pct'] = (
        mean(first_break_gains) if first_break_gains else None
    )
    result['median_max_gain_before_10ma_break_pct'] = (
        median(first_break_gains) if first_break_gains else None
    )
    return result


def analyze_records(records):
    """Pure aggregation entry point used by tests and the Render runner."""
    output = []
    for group in PRESSURE_GROUPS:
        group_rows = [row for row in records if row.get('pressure_group') == group]
        output.append(_stats_for(group_rows, group))
        for signal_class in ('P1', 'A', 'B', 'C'):
            output.append(_stats_for(
                [row for row in group_rows if row.get('signal_class') == signal_class],
                f'{group}|class={signal_class}',
            ))
        market_values = sorted({str(row.get('market_regime') or 'UNKNOWN')
                                for row in group_rows}) or ['UNKNOWN']
        for market in market_values:
            output.append(_stats_for(
                [row for row in group_rows if row.get('market_regime', 'UNKNOWN') == market],
                f'{group}|market={market}',
            ))

    # Second pass: 2x2 momentum cross within each mutually exclusive pressure group.
    for group in PRESSURE_GROUPS:
        group_rows = [row for row in records if row.get('pressure_group') == group]
        for osc in (False, True):
            for weekly in (False, True):
                selected = [row for row in group_rows
                            if row.get('osc_positive_rising') is osc
                            and row.get('weekly_kd_bullish') is weekly]
                output.append(_stats_for(
                    selected, f'{group}|OSC+up={int(osc)}|weeklyKD={int(weekly)}'
                ))
    output.append(_stats_for(
        [row for row in records if row.get('pressure_group') == 'UNKNOWN'], 'UNKNOWN'
    ))
    return output


def _load_market_labels():
    raw = json.loads(RAW_RESEARCH.read_text(encoding='utf-8'))
    namespace = runpy.run_path(str(ORIGINAL_RESEARCH), run_name='_ma_pressure_original_items')
    items = namespace.get('items')
    if not isinstance(items, list):
        raise RuntimeError('class_research_v2.py did not expose original items list')
    return original_market_labels(raw, items)


def run():
    for path in (F15_ROOT, DB_PATH, TAIEX_PATH, RAW_RESEARCH, ORIGINAL_RESEARCH):
        if not path.exists():
            raise SystemExit(f'STOP_MISSING_SOURCE {path}')
    OUT.mkdir(parents=True, exist_ok=True)
    market_labels = _load_market_labels()
    calendar_data = json.loads(TAIEX_PATH.read_text(encoding='utf-8'))
    calendar = sorted({str(row.get('date', row.get('day', row.get('trade_date')))[:10])
                       for row in _walk_dicts(calendar_data)
                       if row.get('date', row.get('day', row.get('trade_date')))})
    if not calendar:
        raise SystemExit('STOP: no TAIEX trading calendar dates')

    conn = _ro_connection(DB_PATH)
    records, unknowns, seen = [], [], set()
    scanned = 0
    try:
        for day_dir in sorted(F15_ROOT.iterdir()):
            if not day_dir.is_dir():
                continue
            for path in sorted(day_dir.glob('*.json')):
                if path.name == 'manifest.json':
                    continue
                scanned += 1
                try:
                    record = json.loads(path.read_text(encoding='utf-8'))
                    key = _f15_identity(record)
                    if not key:
                        unknowns.append({'file': path.name, 'reason': 'INVALID_F15_IDENTITY'})
                        continue
                    day, symbol, signal_class, recognition_time = key
                    event = record.get('production_event_snapshot') or {}
                    if signal_class == 'VCP' or event.get('line_sent') is not True:
                        continue
                    if signal_class not in TARGET_PCT:
                        unknowns.append({'date': day, 'stock_id': symbol,
                                         'reason': 'UNKNOWN_SIGNAL_CLASS', 'file': path.name})
                        continue
                    if key in seen:
                        unknowns.append({'date': day, 'stock_id': symbol,
                                         'reason': 'DUPLICATE_F15_IDENTITY', 'file': path.name})
                        continue
                    seen.add(key)

                    recognition_price, bars, price_error = _validated_minutes(record, recognition_time)
                    prior = _daily_rows(conn, symbol, day, before=True, limit=260)
                    features = pressure_features(prior, recognition_price)
                    momentum = _momentum(record, day, recognition_time, prior)
                    if momentum.get('reason'):
                        unknowns.append({'date': day, 'stock_id': symbol,
                                         'signal_class': signal_class,
                                         'reason': momentum['reason'],
                                         'component': 'MOMENTUM_CROSS'})
                    row = {
                        'date': day, 'stock_id': symbol,
                        'stock_name': (record.get('identity') or {}).get('stock_name', symbol),
                        'signal_class': signal_class,
                        'recognition_time': recognition_time,
                        'recognition_price': recognition_price,
                        'market_regime': market_labels.get((day, symbol, signal_class), 'UNKNOWN'),
                        'prior_daily_rows': len(prior),
                        **features, **momentum,
                    }
                    if price_error:
                        row.update(status='UNKNOWN', reason=price_error,
                                   pressure_group='UNKNOWN')
                    if row.get('pressure_group') == 'UNKNOWN':
                        unknowns.append({'date': day, 'stock_id': symbol,
                                         'signal_class': signal_class,
                                         'reason': row.get('reason') or price_error or 'MA_INPUTS_INSUFFICIENT'})
                    performance = _evaluate_performance(
                        record, event, conn, symbol, day, signal_class, calendar
                    )
                    row.update(performance)
                    records.append(row)
                except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
                    unknowns.append({'file': path.name,
                                     'reason': f'RECORD_ERROR:{type(exc).__name__}'})
    finally:
        conn.close()

    fields = sorted({key for row in records for key in row})
    with (OUT / 'signals.csv').open('w', newline='', encoding='utf-8-sig') as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(records)

    stats = analyze_records(records)
    stat_fields = sorted({key for row in stats for key in row})
    with (OUT / 'statistics.csv').open('w', newline='', encoding='utf-8-sig') as handle:
        writer = csv.DictWriter(handle, fieldnames=stat_fields)
        writer.writeheader()
        writer.writerows(stats)

    focus_rows = [row for row in records if row['stock_id'] == FOCUS[0] and row['date'] == FOCUS[1]]
    if not focus_rows:
        focus_rows = [{'date': FOCUS[1], 'stock_id': FOCUS[0], 'status': 'UNKNOWN',
                       'reason': 'FOCUS_SIGNAL_NOT_FOUND_IN_DELIVERED_NON_VCP_F15'}]
    focus_fields = sorted({key for row in focus_rows for key in row})
    with (OUT / 'focus_8415_20261111.csv').open('w', newline='', encoding='utf-8-sig') as handle:
        writer = csv.DictWriter(handle, fieldnames=focus_fields)
        writer.writeheader()
        writer.writerows(focus_rows)

    with (OUT / 'unknown.csv').open('w', newline='', encoding='utf-8-sig') as handle:
        fields = sorted({key for row in unknowns for key in row}) or ['reason']
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(unknowns)

    counts = {group: sum(row.get('pressure_group') == group for row in records)
              for group in PRESSURE_GROUPS + ('UNKNOWN',)}
    summary = {
        'status': 'PASS_WITH_UNKNOWN' if unknowns else 'PASS',
        'f15_json_files_scanned': scanned,
        'delivered_non_vcp_b_signals': len(records),
        'pressure_group_counts': counts,
        'unknown_records': len(unknowns),
        'focus_8415_2026_11_11': focus_rows,
        'definitions': {
            'ma': 'means of the N completed daily closes strictly before recognition date',
            'pressure': 'recognition price <= MA; no slope restriction',
            'grouping': 'assign the longest MA among pressured 5/10/20/100; otherwise NO_PRESSURE',
            'target': TARGET_PCT,
        'market_label_source': 'original quality_v1 items[*].market ordered-paired to raw research JSON; unmatched=UNKNOWN; labels are not reclassified',
            'osc_weekly_kd_source': 'line_quality_hint_v1.assess_quality inputs at recognition cutoff',
            'entry': 'first archived 1m bar strictly after LINE sent minute; entry at its open',
            'horizons': 'D3/D5/D10/D15 are subsequent TAIEX market sessions; entry-day post-entry bars are included in excursion and target scan',
            'sqlite_mode': 'read-only URI and PRAGMA query_only=ON',
            'network_requests': 0,
        },
        'outputs': str(OUT),
    }
    (OUT / 'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf-8')
    (OUT / 'report.txt').write_text(
        'ma_pressure_research_v1\n'
        f"F15 scanned={scanned}; delivered non-VCP B signals={len(records)}\n"
        f"pressure groups={counts}; unknown records={len(unknowns)}\n"
        'No strategy filters were applied. SQLite was read-only; no API calls were made.\n'
        f'Outputs: {OUT}\n', encoding='utf-8')
    print('MA pressure / OSC / weekly-KD research summary')
    print('group,n,dates,hit_D3,hit_D5,hit_D10,hit_D15,mean_MAE_D15,mean_MFE_D15,down5_D15,down10_D15')
    for row in stats:
        if row['group'] in PRESSURE_GROUPS + ('UNKNOWN',):
            print(','.join(str(value) for value in (
                row['group'], row['n'], row['distinct_signal_dates'],
                row.get('hit_rate_D3'), row.get('hit_rate_D5'),
                row.get('hit_rate_D10'), row.get('hit_rate_D15'),
                row.get('mean_mae_D15'), row.get('mean_mfe_D15'),
                row.get('down5_rate_D15'), row.get('down10_rate_D15'),
            )))
    print(json.dumps({key: summary[key] for key in (
        'status', 'delivered_non_vcp_b_signals', 'pressure_group_counts', 'unknown_records'
    )}, ensure_ascii=False, indent=2))
    print('Focus 8415 / 2026-11-11:')
    print(json.dumps(focus_rows, ensure_ascii=False, indent=2))
    print(f'Wrote signals.csv, statistics.csv, unknown.csv, focus CSV, summary.json, report.txt to {OUT}')


def _walk_dicts(obj):
    if isinstance(obj, dict):
        yield obj
        for value in obj.values():
            if isinstance(value, (dict, list)):
                yield from _walk_dicts(value)
    elif isinstance(obj, list):
        for value in obj:
            if isinstance(value, (dict, list)):
                yield from _walk_dicts(value)


if __name__ == '__main__':
    run()

