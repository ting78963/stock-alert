"""VCP scan adapter with untouched source-pinned structure and Pivot math.

The legacy analyzer's 1.4x ``justBroke`` result remains visible as a reference;
the intraday time-band volume trigger is evaluated separately and never alters
its inputs or result. No market/API/bridge/LINE calls are made here.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PIN_RELATIVE = Path("research") / "vcp_integration_audit_lab_20261018" / "scanner_7413a49.py.txt"
ROOT = next((p for p in (_HERE, *_HERE.parents) if (p / _PIN_RELATIVE).is_file()), None)
if ROOT is None:
    raise RuntimeError("PINNED_VCP_ROOT_NOT_FOUND")
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import vcp_a

PINNED_VCP_SHA256 = "c1cc4c968c3288c32e167b52a01d34cc260cb02baac4ce7b6ef06f6f37298da7"
PINNED_VCP_FILE = ROOT / "research" / "vcp_integration_audit_lab_20261018" / "scanner_7413a49.py.txt"


class _ManagerClock:
    def __init__(self, clock):
        self._clock = clock
        self.high_seq = {}
        self.submitted = []

    def now(self):
        return self._clock().isoformat(timespec="seconds")

    def submit(self, candidate):
        self.submitted.append(candidate)


class VcpScanOnceRuntime:
    """Stateful isolated runner for the source-pinned VCP scan fragment."""

    def __init__(self, clock, persisted_state=None):
        if hashlib.sha256(PINNED_VCP_FILE.read_bytes()).hexdigest() != PINNED_VCP_SHA256:
            raise RuntimeError("PINNED_VCP_SOURCE_SHA_MISMATCH")
        self.clock = clock
        self.manager = _ManagerClock(clock)
        self.ns = vcp_a.namespace("layered_vcp_scan_once_" + str(id(self)))
        # The original analyzer consumes its inputs directly. Keep no per-scan
        # mirror of the entire market's daily history in this runtime.
        self.engine = vcp_a.engine(self.ns, clock, {}, {})
        self.engine.state = copy.deepcopy(persisted_state.get("watch_state", {
            "discovered": {}, "volume_armed": {}, "queue_waiting": {}, "vcp_near_watch": {}
        }) if isinstance(persisted_state, dict) else {
            "discovered": {}, "volume_armed": {}, "queue_waiting": {}, "vcp_near_watch": {}
        })
        self.engine.state.setdefault("vcp_near_watch", {})
        self.engine.selector.track = copy.deepcopy(persisted_state.get("pivot_track", {}) if isinstance(persisted_state, dict) else {})
        self.fire_ids = copy.deepcopy(persisted_state.get("fire_ids", {}) if isinstance(persisted_state, dict) else {})
        self.handoff_event_ids = copy.deepcopy(
            persisted_state.get("handoff_event_ids", {}) if isinstance(persisted_state, dict) else {}
        )

    def has_pending(self, day, symbol):
        entry = self.engine.state.get("vcp_near_watch", {}).get(day, {}).get(symbol)
        return isinstance(entry, dict) and isinstance(entry.get("pending_breakout"), dict)

    def has_watch(self, day, symbol):
        return isinstance(self.engine.state.get("vcp_near_watch", {}).get(day, {}).get(symbol), dict)

    def has_active_track(self, symbol):
        return isinstance(self.engine.selector.track.get(symbol), dict)

    def has_handoff_event(self, event_id):
        return bool(event_id and self.handoff_event_ids.get(str(event_id)))

    def mark_handoff_event(self, event_id):
        if event_id:
            self.handoff_event_ids[str(event_id)] = True

    @staticmethod
    def intraday_volume_threshold(avg20, hm):
        """Time-band volume guide based on the prior 20 completed sessions."""
        try:
            avg20 = float(avg20)
        except (TypeError, ValueError):
            return None, None
        if not math.isfinite(avg20) or avg20 <= 0:
            return None, None
        reference = math.floor(avg20 * 1.5 + 0.5)
        fraction = 0.18 if hm < "10:00" else 0.55 if hm < "12:00" else 1.0
        return reference, math.floor(reference * fraction + 0.5)

    def evaluate(self, row, bars, metadata, raw_vr5, priority, recognition_time=None):
        day = str(row.get("date") or "")[:10]
        symbol = str(row.get("stock_id") or "")
        empty = {"vcp_state": None, "watch": None, "pivot_track": None,
                 "proposals": [], "fire_event": None, "handoff_ready": False}
        if not day or not symbol or (metadata.get("symbol") and metadata["symbol"] != symbol):
            return {**empty, "status": "UNKNOWN", "reason": "VCP_IDENTITY_MISSING_OR_MISMATCH"}
        if not isinstance(bars, list) or len(bars) < 60:
            return {**empty, "status": "UNKNOWN", "reason": "VCP_PRIOR_60_DAILY_BARS_NOT_READY"}
        dates = [str(getattr(bar, "date", "")) for bar in bars]
        if dates != sorted(set(dates)) or any(d >= day for d in dates):
            return {**empty, "status": "UNKNOWN", "reason": "VCP_HISTORY_IDENTITY_OR_CAUSAL_ORDER"}
        try:
            current_close = float(row["close"])
            today_vol = float(row["total_volume"])
            if not (math.isfinite(current_close) and current_close > 0
                    and math.isfinite(today_vol) and today_vol >= 0):
                raise ValueError("invalid snapshot values")
        except (KeyError, TypeError, ValueError):
            return {**empty, "status": "UNKNOWN", "reason": "VCP_SNAPSHOT_PRICE_OR_VOLUME_INVALID"}

        try:
            prior_closes = [float(bar.close) for bar in bars]
            prior_volumes = [float(bar.volume_zhang) for bar in bars]
            if (any(not math.isfinite(v) or v <= 0 for v in prior_closes)
                    or any(not math.isfinite(v) or v < 0 for v in prior_volumes)):
                raise ValueError("invalid daily history")
        except (TypeError, ValueError, AttributeError):
            return {**empty, "status": "UNKNOWN", "reason": "VCP_DAILY_HISTORY_VALUE_INVALID"}
        closes = prior_closes + [current_close]
        vols = prior_volumes + [today_vol]
        vcp_state = self.engine.selector.analyze_vcp(closes, vols, symbol, dates + [day])
        # Keep analyze_vcp and its original justBroke/1.4x result unchanged.
        # The intraday trigger is a separate decision; never fake its inputs.
        structured = (float(vcp_state.get("s1") or 0) > float(vcp_state.get("s2") or 0)
                      > float(vcp_state.get("s3") or 0))
        try:
            raw_time = str(recognition_time or self.manager.now())
            stamp = raw_time[11:16] if len(raw_time) >= 16 else raw_time[:5]
            hour, minute = map(int, stamp.split(":"))
            if len(stamp) != 5 or not (0 <= hour <= 23 and 0 <= minute <= 59):
                raise ValueError("bad clock")
            hm = stamp
            prior20 = [float(bar.volume_zhang) for bar in bars[-20:]]
            if len(prior20) != 20 or any(not math.isfinite(v) or v < 0 for v in prior20):
                raise ValueError("bad prior20 volumes")
            avg20 = sum(prior20) / 20.0
            full_reference, time_threshold = self.intraday_volume_threshold(avg20, hm)
            pivot = float(vcp_state.get("pivot") or 0)
            price_threshold = pivot * 1.003
            price_ok = math.isfinite(pivot) and pivot > 0 and current_close > price_threshold
            volume_ok = time_threshold is not None and today_vol >= time_threshold
            confirmed = bool(structured and price_ok and volume_ok)
        except (TypeError, ValueError, OverflowError):
            return {**empty, "status": "UNKNOWN", "reason": "VCP_INTRADAY_TRIGGER_INPUT_INVALID",
                    "vcp_state": copy.deepcopy(vcp_state)}

        # Keep the existing Pivot-track schema and lifecycle. Start it when the
        # independent intraday trigger qualifies, without altering raw analyzer
        # fields or presenting its original 1.4x check as satisfied.
        if confirmed:
            active = self.engine.selector.track.get(symbol)
            if not isinstance(active, dict) or float(active.get("pivot") or 0) != pivot:
                self.engine.selector.track[symbol] = {
                    "pivot": pivot, "breakoutDate": day, "highSinceBreak": current_close,
                }
            elif current_close > float(active.get("highSinceBreak", current_close)):
                active["highSinceBreak"] = current_close
                self.engine.selector.track[symbol] = active
            if self.engine.selector.track_path:
                from fugle_a_scanner_v2_4 import save_json_atomic
                save_json_atomic(self.engine.selector.track_path, self.engine.selector.track)
            track = self.engine.selector.track.get(symbol)
        watch = self.engine.state.get("vcp_near_watch", {}).get(day, {}).get(symbol)
        track = self.engine.selector.track.get(symbol)
        fire = None
        proposals = []
        hit = None
        if confirmed:
            hit = {
                "code": symbol,
                "name": str(row.get("name") or symbol),
                "todayVol": today_vol,
                "volRatio": round(float(raw_vr5), 2) if raw_vr5 is not None else None,
                "chgPct": round(float(row.get("change_rate") or 0.0), 2),
                "price": current_close,
                "vcpInfo": {"type": "broke"},
                "source": "VCP",
                "rawVr5": round(float(raw_vr5), 4) if raw_vr5 is not None else None,
                "queuePriority": "SPECIAL" if int(priority) == 0 else f"Q{int(priority)}",
            }
            prior5 = [float(bar.volume_zhang) for bar in bars[-5:]
                      if math.isfinite(float(bar.volume_zhang)) and float(bar.volume_zhang) > 0]
            avg5 = sum(prior5) / len(prior5) if prior5 else None
            required14 = avg5 * 1.4 if avg5 is not None else None
            hit["vcpInfo"].update({
                "recognition_time": hm + ":00",
                "daily_reference_volume_zhang": full_reference,
                "trigger_volume_zhang": time_threshold,
                "today_volume_zhang": today_vol,
                "avg5_volume_zhang": avg5,
                "avg5_required_zhang": required14,
                "volume_ratio_5d": today_vol / avg5 if avg5 else None,
                "volume_14_remaining_zhang": max(0, required14 - today_vol) if required14 is not None else None,
                "volume_14_reached": today_vol >= required14 if required14 is not None else None,
                "original_analyzer_just_broke": bool(vcp_state.get("justBroke")),
                "original_vcp_analysis": copy.deepcopy(vcp_state),
            })
            proposals.append(hit)
            active_track = self.engine.selector.track.get(symbol)
            pivot = float(vcp_state.get("pivot") or 0.0)
            track_breakout_date = (
                str(active_track.get("breakoutDate"))
                if isinstance(active_track, dict)
                and float(active_track.get("pivot") or 0.0) == pivot
                and active_track.get("breakoutDate") else ""
            )
            break_days = max(1, int(vcp_state.get("breakDays") or 1))
            derived_breakout_date = dates[max(0, len(dates) - break_days)]
            breakout_date = track_breakout_date or derived_breakout_date
            identity = {
                "symbol": symbol,
                "pivot": pivot,
                "breakout_date": breakout_date,
                "source_sha": PINNED_VCP_SHA256,
            }
            fire_id = "vcp-fire-" + hashlib.sha256(
                json.dumps(identity, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            hit["vcpEventId"] = fire_id
            if fire_id not in self.fire_ids:
                self.fire_ids[fire_id] = True
                fire = {
                    "event_id": fire_id, "kind": "🔥 VCP", "day": day,
                    "symbol": symbol, "original_pending": None,
                    "watch": copy.deepcopy(watch), "vcp": copy.deepcopy(vcp_state),
                    "hit": copy.deepcopy(hit), "observed_at": self.manager.now(),
                    "received_at": None, "available_at": None,
                    "provenance": "SNAPSHOT_OBSERVATION; SOURCE_RECEIVE_TIME_UNAVAILABLE",
                }
        self.last_decision = {
            "vcp_state": copy.deepcopy(vcp_state), "watch": copy.deepcopy(watch),
            "pivot_track": copy.deepcopy(track), "proposals": copy.deepcopy(proposals),
            "fire_event": copy.deepcopy(fire), "confirmed_breakout": confirmed,
            "intraday_trigger": copy.deepcopy(hit["vcpInfo"] if hit else {
                "pivot": vcp_state.get("pivot"), "price": current_close,
                "recognition_time": hm + ":00", "daily_reference_volume_zhang": full_reference,
                "trigger_volume_zhang": time_threshold, "today_volume_zhang": today_vol,
            }),
        }
        return {
            "status": "PASS" if confirmed else "FAIL",
            "reason": "INTRADAY_PRICE_STRUCTURE_VOLUME_CONFIRMED" if confirmed else "VCP_INTRADAY_TRIGGER_NOT_CONFIRMED",
            "vcp_state": copy.deepcopy(vcp_state), "watch": copy.deepcopy(watch),
            "pivot_track": copy.deepcopy(track), "proposals": proposals,
            "fire_event": fire, "handoff_ready": bool(proposals),
            "intraday_trigger": copy.deepcopy(self.last_decision["intraday_trigger"]),
        }

    def export_state(self):
        return {
            "watch_state": copy.deepcopy(self.engine.state),
            "pivot_track": copy.deepcopy(self.engine.selector.track),
            "fire_ids": copy.deepcopy(self.fire_ids),
            "handoff_event_ids": copy.deepcopy(self.handoff_event_ids),
        }
