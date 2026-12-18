"""Bounded, observational liquidity evidence from A's already-fetched snapshots.

No market requests. Never use a snapshot received after the recognition cutoff.
Only rows meeting both absolute gates are retained, so an absent row means
unconfirmed, not necessarily below threshold. At most three minute-slot files.
"""
from datetime import datetime, timedelta
from math import isfinite
from pathlib import Path
from zoneinfo import ZoneInfo
import json
import os
import sqlite3
import tempfile

TZ = ZoneInfo("Asia/Taipei")
MIN_LOTS = 4000
MIN_AMOUNT = 50_000_000
MIN_RATIO = 1.5
SLOTS = 3
MAX_AGE_SECONDS = 60
DEFAULT_DB = "/var/data/stock-alert/shared_history_stage_v1.sqlite3"


def cache_root():
    return Path(os.environ.get("PRODUCTION_STATE_DIR",
        str(Path(__file__).resolve().parent / "_production_output"))) / "strong_liquidity_v1"


def _slot(root, ts):
    return root / ("slot-%d.json" % ((ts.hour * 60 + ts.minute) % SLOTS))


def _number(value):
    if isinstance(value, bool):
        raise ValueError("boolean is not a market value")
    x = float(value)
    if not isfinite(x) or x < 0:
        raise ValueError("invalid market value")
    return x


def publish_snapshot(rows, observed_at, root=None):
    if observed_at.tzinfo is None:
        raise ValueError("timezone required")
    observed = observed_at.astimezone(TZ)
    day = observed.date().isoformat()
    if not ("09:00" <= observed.strftime("%H:%M") <= "13:30"):
        return
    candidates = {}
    seen = set()
    for row in rows:
        try:
            symbol = str(row["stock_id"])
            if str(row["date"]) != day or not symbol.isdigit():
                continue
            if symbol in seen:
                candidates.pop(symbol, None)
                continue
            seen.add(symbol)
            lots = _number(row["total_volume"])
            amount = _number(row["total_amount"])
            if lots >= MIN_LOTS and amount >= MIN_AMOUNT:
                candidates[symbol] = [lots, amount]
        except (KeyError, ValueError, TypeError, OverflowError):
            continue
    root = Path(root) if root is not None else cache_root()
    root.mkdir(parents=True, exist_ok=True)
    payload = {"schema": "strong_liquidity_v1", "observed_at": observed.isoformat(),
               "day": day, "candidates": candidates}
    # Atomic replace: readers never receive partial JSON. Only one A scanner
    # publishes; old slots are overwritten, not appended. Clean failed writes.
    tmp = None
    try:
        with tempfile.NamedTemporaryFile("w", dir=root, prefix=".slot-", delete=False, encoding="utf-8") as f:
            tmp = Path(f.name)
            json.dump(payload, f, separators=(",", ":"), allow_nan=False)
        os.replace(tmp, _slot(root, observed))
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def _latest_snapshot(day, cutoff, root):
    # The existing recognition contract uses completed minute end (:59).
    # Treat subsecond observations within that second as causal, never the
    # next minute. This is not a historical replay data store.
    end = datetime.fromisoformat(day + "T" + cutoff).replace(tzinfo=TZ)
    end_exclusive = end + timedelta(seconds=1)
    latest = None
    for offset in (0, 1):
        slot_time = end - timedelta(minutes=offset)
        try:
            obj = json.loads(_slot(root, slot_time).read_text(encoding="utf-8"))
            ts = datetime.fromisoformat(obj["observed_at"])
            if ts.tzinfo is None or obj["schema"] != "strong_liquidity_v1" or obj["day"] != day:
                continue
            ts = ts.astimezone(TZ)
            if not (ts.date().isoformat() == day and
                    timedelta(0) < end_exclusive - ts <= timedelta(seconds=MAX_AGE_SECONDS)):
                continue
            if _slot(root, ts) != _slot(root, slot_time):
                continue
            if not isinstance(obj["candidates"], dict):
                continue
            if latest is None or ts > latest[0]:
                latest = (ts, obj)
        except (OSError, ValueError, TypeError, KeyError):
            continue
    return latest


def _prior5(symbol, day, db_path, expected_days):
    path = Path(db_path)
    if not path.is_file():
        return None
    try:
        with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2) as db:
            records = db.execute(
                "SELECT day,volume_zhang FROM daily_ohlcv WHERE symbol=? AND day<? "
                "ORDER BY day DESC LIMIT 5", (str(symbol), day)).fetchall()
        if len(records) != 5 or [x[0] for x in records] != list(reversed(expected_days)):
            return None
        values = [_number(x[1]) for x in records]
        avg = sum(values) / 5
        return avg if avg > 0 and isfinite(avg) else None
    except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError):
        return None


def assess_liquidity(symbol, day, cutoff, history, db_path=None, root=None):
    result = {"version": "strong_liquidity_v1", "status": "UNKNOWN",
              "reason": "no_causal_snapshot", "cutoff": cutoff}
    root = Path(root) if root is not None else cache_root()
    snapshot = _latest_snapshot(day, cutoff, root)
    if snapshot is None:
        return result
    ts, obj = snapshot
    result["observed_at"] = ts.isoformat()
    pair = obj["candidates"].get(str(symbol))
    if pair is None:
        result["reason"] = "absolute_gates_unconfirmed"
        return result
    try:
        lots, amount = map(_number, pair)
    except (ValueError, TypeError, OverflowError):
        result["reason"] = "invalid_snapshot_values"
        return result
    result.update(volume_zhang=lots, amount_twd=amount)
    if lots < MIN_LOTS or amount < MIN_AMOUNT:
        result.update(status="NOT_PASS", reason="absolute_gate")
        return result
    avg = _prior5(symbol, day, db_path if db_path is not None else DEFAULT_DB,
                  [r["date"] for r in history[-5:]])
    if avg is None:
        result["reason"] = "prior5_unavailable"
        return result
    ratio = lots / avg
    result.update(prior5_average_lots=avg, raw_volume_ratio=ratio,
                  status="PASS" if ratio >= MIN_RATIO else "NOT_PASS",
                  reason="all_liquidity_gates" if ratio >= MIN_RATIO else "ratio_gate")
    return result
