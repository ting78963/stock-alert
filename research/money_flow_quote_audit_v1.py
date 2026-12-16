"""Offline cross-endpoint reconciliation; not an independent minute proof.

Official schema: https://developer.fugle.tw/docs/data/http-api/intraday/quote/
Call only with separately acquired regular-session quote and trade evidence.
No network, no API credentials, no production imports.
"""
from datetime import datetime, timezone, timedelta, time
from decimal import Decimal
from money_flow_v1 import TPE, aware, SIDES

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _integer(value):
    if isinstance(value, bool):
        raise ValueError("boolean is not a count")
    v = Decimal(str(value))
    if not v.is_finite() or v < 0 or v != v.to_integral_value():
        raise ValueError("not a nonnegative integer")
    return int(v)


def _timestamp(value):
    return EPOCH + timedelta(microseconds=_integer(value))


def reconcile_closed_session(ledger, quote, *, symbol, day, quote_observed_at,
                             cutoff, shares_per_unit, units_and_scope_verified=False):
    """Compare regular-session aggregates as observed at cutoff.

    Scope/units require real provider/pilot evidence; the flag is not evidence.
    Quote is an independent endpoint, not an independent exchange feed.
    The result never creates Coverage or validates historical minute counts.
    """
    def result(status, **fields):
        return dict(status=status, minute_proof=False, **fields)

    if (not aware(cutoff) or not aware(quote_observed_at)
            or quote_observed_at > cutoff):
        return result("quote_unavailable_as_of")
    if (units_and_scope_verified is not True or type(shares_per_unit) is not int
            or shares_per_unit <= 0):
        return result("scope_or_units_unverified")
    try:
        d = datetime.strptime(day, "%Y-%m-%d").date()
        if (quote["symbol"] != symbol or quote["date"] != day
                or quote["market"] not in ("TSE", "OTC")):
            return result("identity_mismatch")
        if quote.get("isClose") is not True or quote_observed_at.astimezone(TPE).date() != d:
            return result("closed_session_unverified")
        total = quote["total"]
        ts = _timestamp(total["time"])
        if ts > quote_observed_at or ts.astimezone(TPE).date() != d:
            return result("quote_time_invalid")
        expected = {"count": _integer(total["transaction"]),
                    "shares": _integer(total["tradeVolume"]) * shares_per_unit,
                    "amount": Decimal(str(total["tradeValue"]))}
        if not expected["amount"].is_finite() or expected["amount"] < 0:
            raise ValueError("invalid amount")
        official = {"buy": _integer(total["tradeVolumeAtAsk"]) * shares_per_unit,
                    "sell": _integer(total["tradeVolumeAtBid"]) * shares_per_unit}
        official["unclassified"] = expected["shares"] - sum(official.values())
        if official["unclassified"] < 0:
            return result("quote_side_totals_invalid")
        close = datetime.combine(d, time(13, 30), TPE)
        if quote_observed_at < close:
            return result("closed_session_unverified")
        rows = [r for r in ledger.visible(symbol, cutoff)
                  if r.traded_at.astimezone(TPE).date() == d]
        if any(r.serial == "99999999" or r.traded_at > ts
               or r.traded_at.astimezone(TPE) < datetime.combine(d,time(9),TPE)
               for r in rows):
            return result("trade_session_mismatch")
        if expected["count"] > 0:
            last = quote["lastTrade"]
            last_time = _timestamp(last["time"])
            matching = [r for r in rows if r.serial == str(last["serial"])
                        and r.traded_at == last_time
                        and r.price == Decimal(str(last["price"]))
                        and r.shares == _integer(last["size"]) * shares_per_unit]
            if (len(matching) != 1 or last_time != max(r.traded_at for r in rows)
                    or last_time > ts):
                return result("last_trade_mismatch")
        calculated = {"count": len(rows), "shares": sum(r.shares for r in rows),
                      "amount": sum((r.amount for r in rows), Decimal(0))}
        estimated = {s: sum(r.shares for r in rows if r.side == s) for s in SIDES}
        differences = {k: calculated[k] - expected[k] for k in expected}
        return result("aggregate_match" if all(v == 0 for v in differences.values())
                      else "aggregate_mismatch", expected=expected, calculated=calculated,
                      differences=differences, official_side_shares=official,
                      estimated_side_shares=estimated,
                      side_differences={s: estimated[s]-official[s] for s in ("buy","sell")},
                      quote_stats_at=ts.isoformat(),
                      quote_observed_at=quote_observed_at.isoformat(), as_of=cutoff.isoformat())
    except (KeyError, ValueError, TypeError, ArithmeticError, OverflowError):
        return result("invalid_quote_or_trade_data")
