"""Fail-open quality hints ported from the supplied quality_v1 research formulas.

Inputs are the already-loaded, completed daily history and canonical minute rows.
No network, persistent cache, or signal decision is performed here.
"""
from datetime import date
from math import isfinite
from statistics import mean

from line_indicator_calculations_v1 import macd
from line_indicator_partial_day_v1 import append_partial_day


def _weekly_rows(rows):
    weeks = {}
    for row in rows:
        day = str(row["date"])
        key = date.fromisoformat(day).isocalendar()[:2]
        high, low, close = (float(row[k]) for k in ("high", "low", "close"))
        if key not in weeks:
            weeks[key] = [high, low, close]
        else:
            week = weeks[key]
            week[0] = max(week[0], high)
            week[1] = min(week[1], low)
            week[2] = close
    return list(weeks.values())


def _weekly_up(weeks):
    if len(weeks) < 12:
        return None
    k = d = 50.0
    pk = None
    for j in range(8, len(weeks)):
        window = weeks[j - 8:j + 1]
        hi = max(row[0] for row in window)
        lo = min(row[1] for row in window)
        rsv = (weeks[j][2] - lo) / (hi - lo) * 100 if hi > lo else 50
        pk = k
        k = k * 2 / 3 + rsv / 3
        d = d * 2 / 3 + k / 3
    return k > d and k > pk


def _pressure(closes, n, price):
    if len(closes) < n + 1:
        return None
    current = mean(closes[-n:])
    previous = mean(closes[-n - 1:-1])
    return price < current and current < previous


def _unknown(reason):
    return {"schema": "line_quality_v1", "status": "UNKNOWN", "reason": reason,
            "core": False, "six_advantage": False, "hint": None}


def assess_quality(history, minute_rows, day, recognition_minute):
    """Evaluate exactly the supplied four-core and 10:xx/4-5% six rules.

    The gain price is the canonical close for the recognition minute, matching
    the existing F15 recognition-price anchor. OSC is deliberately computed
    only from completed prior daily rows plus minute rows strictly before the
    recognition minute; the recognition minute is excluded.
    """
    try:
        if not isinstance(history, list) or len(history) < 101:
            return _unknown("daily_history_lt_101")
        if any(str(row.get("date", "")) >= str(day) for row in history):
            return _unknown("daily_history_contains_asof_or_future")
        closes = [float(row["close"]) for row in history]
        if not all(isfinite(v) and v > 0 for v in closes):
            return _unknown("invalid_daily_close")
        weeks = _weekly_rows(history)
        if len(weeks) < 21:
            return _unknown("weekly_history_lt_21")

        # F15 archives use HH:MM; live canonical bars use HH:MM:SS.
        minute_rows = [
            dict(row, minute=str(row["minute"]) + ":00")
            if len(str(row["minute"])) == 5 else row
            for row in minute_rows
        ]
        rec_minute = str(recognition_minute)[:5]
        matching = [r for r in minute_rows
                    if str(r.get("date", day))[:10] == str(day)
                    and str(r.get("minute", ""))[:5] == rec_minute]
        if len(matching) != 1:
            return _unknown("recognition_minute_price_missing_or_ambiguous")
        price = float(matching[0]["close"])
        prior_close = closes[-1]
        if not isfinite(price) or price <= 0:
            return _unknown("invalid_recognition_price")
        gain = (price / prior_close - 1) * 100

        prior_minutes = [r for r in minute_rows
                         if str(r.get("date", day))[:10] == str(day)
                         and str(r.get("minute", ""))[:5] < rec_minute]
        prefix_rows = append_partial_day(history, prior_minutes, str(day)) if prior_minutes else None
        if prior_minutes and prefix_rows is None:
            return _unknown("invalid_partial_day")
        osc_rows = prefix_rows if prefix_rows is not None else history
        osc_result = macd([row["close"] for row in osc_rows])
        osc = osc_result.get("hist")
        previous_osc = osc_result.get("prev_hist")
        osc_delta = (round(osc - previous_osc, 4)
                     if osc is not None and previous_osc is not None else None)
        weekly_up = _weekly_up(weeks)
        daily_pressure = _pressure(closes, 100, price)
        weekly_pressure = _pressure([row[2] for row in weeks], 20, price)
        if (osc is None or osc_delta is None or weekly_up is None
                or daily_pressure is None or weekly_pressure is None):
            return _unknown("indicator_inputs_insufficient")

        core = (price >= mean(closes[-20:])
                and osc > 0 and osc_delta > 0 and weekly_up
                and daily_pressure is False and weekly_pressure is False)
        six = (core and rec_minute[:2] == "10" and 4 <= gain < 5)
        return {
            "schema": "line_quality_v1", "status": "EVALUATED",
            "reason": None, "core": bool(core), "six_advantage": bool(six),
            "hint": "six_advantage" if six else ("core" if core else None),
            "inputs": {
                "daily_rows": len(history), "iso_weeks": len(weeks),
                "recognition_minute": rec_minute,
                "recognition_price": price,
                "recognition_price_source": "canonical_minutes.close@recognition_minute",
                "prior_close": prior_close,
                "gain_pct": gain,
                "gain_source": "recognition_price/prior_completed_daily_close",
                "osc": osc, "osc_delta": osc_delta,
                "osc_time_policy": "strictly_before_recognition_minute",
                "weekly_up": bool(weekly_up),
                "daily_100ma_pressure": daily_pressure,
                "weekly_20ma_pressure": weekly_pressure,
            },
        }
    except (KeyError, TypeError, ValueError, OverflowError, ZeroDivisionError):
        return _unknown("invalid_or_missing_quality_input")
