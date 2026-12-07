# -*- coding: utf-8 -*-
"""
LINE SIGNAL NOTIFIER v3 | A/B/C/P1 FLEX
=======================================
Notification-only layer. Does NOT change recognition/trading logic.

Dynamic:
- stock_id
- stock_name (if present in event; otherwise stock_id is shown)
- signal_class
- recognition_time

Locked card copy/statistics:
P1 | 當沖首選 | +10% | 約3日 | 7日內 | 約+17% | ⚡ 當沖 +1% 勝率 66.8%
A  | 穩定延伸 | +10% | 約4日 | 7日內 | 約+17%
B  | 高延伸   | +15% | 約4日 | 8日內 | 約+23%
C  | 高爆發・高回吐 | +20% | 約5日 | 10日內 | 約+21%

Default = DRY RUN. Use --send only after preview is confirmed.
"""
from __future__ import annotations
import argparse, json, os, re, uuid, urllib.error, urllib.request
from datetime import datetime, timezone
from pathlib import Path

ENDPOINT = "https://api.line.me/v2/bot/message/push"
C_RED = "#B4232C"
C_RED_DARK = "#981B25"
C_TEXT = "#1F2328"
C_MUTED = "#8A8F98"
C_BORDER = "#ECEDEF"
C_GOLD = "#D9A400"
C_WHITE = "#FFFFFF"

CARD = {
    "P1": {"title":"當沖首選","desc":"當沖優勢明顯，未達標仍具後續延伸性。","target":"+10%","common":"約3日","majority":"7日內","extension":"約+17%","daytrade":"⚡ 當沖 +1% 勝率 66.8%"},
    "A": {"title":"穩定延伸","desc":"走勢相對穩定，具延伸性，適合中短期持有。","target":"+10%","common":"約4日","majority":"7日內","extension":"約+17%"},
    "B": {"title":"高延伸","desc":"具較強延伸動能，趨勢持續性佳。","target":"+15%","common":"約4日","majority":"8日內","extension":"約+23%"},
    "C": {"title":"高爆發・高回吐","desc":"前段爆發力強，但獲利回吐也相對較大，適合積極操作。","target":"+20%","common":"約5日","majority":"10日內","extension":"約+21%"},
}
def stop(msg):
    print("\n"+"="*110); print("NOTIFIER AUDIT FAILED -> STOP -> NO LINE SEND"); print("="*110); print(msg); raise SystemExit(2)
def atomic_json(path,obj):
    tmp=path.with_suffix(path.suffix+".tmp"); tmp.write_text(json.dumps(obj,ensure_ascii=False,indent=2),encoding="utf-8"); tmp.replace(path)
def valid_time(x): return bool(re.fullmatch(r"\d{2}:\d{2}:\d{2}",str(x or "")))
def load_event(path):
    try:e=json.loads(path.read_text(encoding="utf-8"))
    except Exception as ex:stop(f"Cannot read event: {ex!r}")
    common=["schema","date","stock_id","signal_class","discovered_at","recognition_time","live_known_time","late_discovery"]
    miss=[k for k in common if k not in e]
    if miss:stop(f"Missing event fields: {miss}")
    cls=str(e["signal_class"]).upper();e["signal_class"]=cls
    if cls in ("A","B","C"):
        if e["schema"]!="b_signal_event_v1":stop(f"Unsupported ABC schema: {e['schema']}")
        req=["a2_end","a2_vr","early_high_pct"];miss=[k for k in req if k not in e]
        if miss:stop(f"Missing ABC event fields: {miss}")
        times=("discovered_at","recognition_time","live_known_time","a2_end")
    elif cls=="P1":
        if e["schema"]!="b_signal_event_v2":stop(f"Unsupported P1 schema: {e['schema']}")
        req=["a1_time","p1_time","post_p1_entry_time"];miss=[k for k in req if k not in e]
        if miss:stop(f"Missing P1 event fields: {miss}")
        times=("discovered_at","recognition_time","live_known_time","a1_time","p1_time","post_p1_entry_time")
    else:stop(f"Invalid signal class: {cls}")
    if not all(valid_time(e[k]) for k in times):stop("Invalid causal time format.")
    # Normal dedupe is line_sent. A one-time v2->v3 presentation migration may
    # intentionally resend an already-delivered event as the approved Flex card.
    if e.get("line_sent") is True and not getattr(load_event,"allow_flex_migration",False):
        stop("This event is already marked line_sent=true (persistent dedupe).")
    return e
def stock_display(e):
    sid=str(e["stock_id"]);name=str(e.get("stock_name") or e.get("name") or e.get("stockName") or "").strip();return (name if name else sid,sid)
def stat_cell(label,value,flex=1):
    return {"type":"box","layout":"vertical","flex":flex,"alignItems":"center","contents":[{"type":"text","text":label,"size":"xxs","color":C_MUTED,"align":"center","wrap":True},{"type":"text","text":value,"size":"sm","color":C_RED,"weight":"bold","align":"center","margin":"sm"}]}
def build_flex(e):
    cls=e["signal_class"];spec=CARD[cls];name,sid=stock_display(e);recog=str(e["recognition_time"])[:5]
    contents=[
      {"type":"box","layout":"horizontal","alignItems":"center","contents":[{"type":"text","text":"↗","size":"lg","color":C_RED,"weight":"bold","flex":0},{"type":"text","text":"BUY SIGNAL","size":"xs","color":C_RED,"weight":"bold","margin":"sm","flex":0},{"type":"separator","margin":"md","color":C_BORDER},{"type":"text","text":"趨勢確認","size":"xs","color":C_MUTED,"margin":"md","flex":0}]},
      {"type":"text","text":name,"size":"xxl","weight":"bold","color":C_TEXT,"margin":"xl"},{"type":"text","text":sid,"size":"sm","color":C_MUTED,"margin":"xs"},
      {"type":"box","layout":"horizontal","alignItems":"center","margin":"lg","contents":[{"type":"text","text":cls,"size":"xl","weight":"bold","color":C_RED,"flex":0},{"type":"separator","margin":"md","color":C_RED},{"type":"text","text":spec["title"],"size":"md","weight":"bold","color":C_RED,"margin":"md","flex":0}]}
    ]
    source=str(e.get("recognition_source") or "").strip()
    if source:contents.append({"type":"text","text":f"辨識來源：{source}","size":"sm","color":C_MUTED,"margin":"sm","wrap":True})
    if cls=="P1":contents.append({"type":"text","text":spec["daytrade"],"size":"sm","weight":"bold","color":C_GOLD,"margin":"md"})
    contents += [
      {"type":"text","text":spec["desc"],"size":"sm","color":"#676C75","wrap":True,"margin":"md"},{"type":"separator","color":C_BORDER,"margin":"xl"},
      {"type":"box","layout":"horizontal","margin":"lg","spacing":"sm","contents":[stat_cell("目標漲幅",spec["target"],5),stat_cell("常見達標",spec["common"],5),stat_cell("多數達標",spec["majority"],5),stat_cell("15日最大延伸",spec["extension"],7)]},
      {"type":"box","layout":"vertical","backgroundColor":C_RED_DARK,"cornerRadius":"lg","paddingAll":"md","margin":"xl","contents":[{"type":"text","text":"▲   立即買進","size":"md","weight":"bold","color":C_WHITE,"align":"center"}]},
      {"type":"text","text":f"◷  趨勢已成立  {recog}","size":"sm","color":C_MUTED,"align":"center","margin":"md"},{"type":"separator","color":C_BORDER,"margin":"xl"},
      {"type":"box","layout":"horizontal","margin":"md","contents":[{"type":"text","text":"歷史統計・僅供參考","size":"xxs","color":C_MUTED,"flex":1},{"type":"text","text":"Trade Smart | Your Edge","size":"xxs","color":C_MUTED,"align":"end","flex":1}]}
    ]
    return {"type":"flex","altText":f"BUY SIGNAL｜{name} {sid}｜{cls} {spec['title']}｜立即買進"[:400],"contents":{"type":"bubble","size":"mega","body":{"type":"box","layout":"vertical","paddingAll":"xl","contents":contents}}}
def retry_key(e):
    # Stable signal identity: late discovery/replay must not create a new LINE retry key.
    raw=f"{e['date']}|{e['stock_id']}|{e['signal_class']}|{e['recognition_time']}"
    ns="b-signal-flex-v3-migration:" if getattr(retry_key,"flex_migration",False) else "b-signal:"
    return str(uuid.uuid5(uuid.NAMESPACE_URL,ns+raw))
def credentials():
    token=(os.getenv("LINE_CHANNEL_ACCESS_TOKEN","").strip() or os.getenv("LINE_TOKEN","").strip());to=(os.getenv("LINE_TO_ID","").strip() or os.getenv("GROUP_ID","").strip())
    if not token:stop("LINE token is not set (LINE_CHANNEL_ACCESS_TOKEN or LINE_TOKEN).")
    if not to:stop("LINE destination is not set (LINE_TO_ID or GROUP_ID).")
    return token,to
def send(e,flex):
    token,to=credentials();data=json.dumps({"to":to,"messages":[flex],"notificationDisabled":False},ensure_ascii=False).encode("utf-8")
    req=urllib.request.Request(ENDPOINT,data=data,method="POST",headers={"Content-Type":"application/json","Authorization":"Bearer "+token,"X-Line-Retry-Key":retry_key(e)})
    try:
        with urllib.request.urlopen(req,timeout=15) as r:status=r.status;payload=r.read().decode("utf-8",errors="replace")
    except urllib.error.HTTPError as ex:stop(f"LINE HTTP {ex.code}: "+ex.read().decode("utf-8",errors="replace")[:1000])
    except Exception as ex:stop(f"LINE request failed: {ex!r}")
    if status!=200:stop(f"Unexpected LINE status {status}: {payload[:500]}")
    return status

def _market_display_value(value):
    """Return a finite percentage string; NULL/invalid values stay absent."""
    import math
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number):
        return None
    return f"{number:+.2f}%"


def market_data_lines(event, db_path=None):
    """Read optional latest-only chip/revenue rows without network or writes."""
    import re
    import sqlite3
    from datetime import date
    if db_path is None:
        db_path = os.environ.get(
            "SHARED_HISTORY_DB",
            "/var/data/stock-alert/shared_history_stage_v1.sqlite3")
    path = Path(db_path)
    if not path.is_file():
        return []
    stock_id = str(event.get("stock_id") or "").strip()
    if stock_id.isdigit():
        stock_id = stock_id.zfill(4)
    try:
        as_of = date.fromisoformat(str(event.get("date") or "")[:10]).isoformat()
    except (TypeError, ValueError):
        return []
    result = []
    try:
        uri = path.resolve().as_uri() + "?mode=ro"
        with sqlite3.connect(uri, uri=True, timeout=0.35) as conn:
            try:
                row = conn.execute(
                    "SELECT trade_date, concentration_1d, concentration_3d, concentration_5d "
                    "FROM chip_concentration_latest WHERE stock_id=?", (stock_id,)
                ).fetchone()
            except sqlite3.Error:
                row = None
            if row:
                try:
                    chip_day = date.fromisoformat(str(row[0])).isoformat()
                except (TypeError, ValueError):
                    chip_day = ""
                if chip_day and chip_day <= as_of:
                    labels = ("1日", "3日", "5日")
                    values = [_market_display_value(value) for value in row[1:4]]
                    present = [f"{label} {value}" for label, value in zip(labels, values)
                               if value is not None]
                    if present:
                        result.append("籌碼集中度 " + chip_day + "｜" + "｜".join(present))

            try:
                row = conn.execute(
                    "SELECT revenue_period, yoy_pct, mom_pct, months_high, "
                    "high_since_2013, first_observed_date, day_n, data_updated_date "
                    "FROM stock_month_revenue_latest WHERE stock_id=?", (stock_id,)
                ).fetchone()
            except sqlite3.Error:
                row = None
            if row:
                period, yoy, mom, months_high, high_since, first_seen, day_n, updated = row
                try:
                    updated_day = date.fromisoformat(str(updated)).isoformat()
                    if updated_day > as_of:
                        return result
                except (TypeError, ValueError):
                    return result
                if period is not None and re.fullmatch(r"\d{4}-\d{2}", str(period)):
                    try:
                        year, month = (int(part) for part in str(period).split("-", 1))
                        if not (2013 <= year and 1 <= month <= 12
                                and year * 12 + month - 1 <=
                                date.fromisoformat(as_of).year * 12 +
                                date.fromisoformat(as_of).month - 1):
                            raise ValueError
                    except (TypeError, ValueError):
                        period = None
                else:
                    period = None
                if first_seen is not None:
                    try:
                        first_seen = date.fromisoformat(str(first_seen)).isoformat()
                        if first_seen > as_of:
                            return result
                    except (TypeError, ValueError):
                        first_seen = None
                        day_n = None
                if period:
                    parts = ["月營收 " + str(period)]
                    yoy_text = _market_display_value(yoy)
                    mom_text = _market_display_value(mom)
                    if yoy_text is not None:
                        parts.append("YoY " + yoy_text)
                    if mom_text is not None:
                        parts.append("MoM " + mom_text)
                    result.append("｜".join(parts))
                    extras = []
                    if (isinstance(months_high, int) and not isinstance(months_high, bool)
                            and months_high > 0):
                        extras.append(f"🔥 {months_high}個月新高")
                    if high_since in (0, 1):
                        extras.append("2013年以來新高" if high_since == 1
                                      else "2013年以來新高：否")
                    if extras:
                        result.append("｜".join(extras))
                    if first_seen:
                        date_text = first_seen
                        if isinstance(day_n, int) and not isinstance(day_n, bool) and day_n > 0:
                            result.append(f"首次取得 {date_text}｜Day {day_n}")
                        else:
                            result.append("首次取得 " + date_text)
    except (OSError, sqlite3.Error, ValueError):
        return result
    return result


def add_market_data_to_flex(flex, event, db_path=None):
    """Append available latest data immediately before the existing buy action."""
    lines = market_data_lines(event, db_path)
    if not lines:
        return flex

    def contains_buy_action(node):
        if isinstance(node, dict):
            if node.get("type") == "text" and "立即買進" in str(node.get("text", "")):
                return True
            return any(contains_buy_action(value) for key, value in node.items()
                       if key != "text")
        if isinstance(node, list):
            return any(contains_buy_action(value) for value in node)
        return False

    panel = {
        "type": "box", "layout": "vertical", "spacing": "xs", "margin": "lg",
        "contents": [
            {"type": "separator", "color": C_BORDER, "margin": "sm"},
            *[{"type": "text", "text": line, "size": "xs", "color": C_MUTED,
               "wrap": True, "margin": "xs"} for line in lines],
        ],
    }

    def insert(contents):
        if not isinstance(contents, list):
            return False
        for index, child in enumerate(contents):
            if (isinstance(child, dict) and child.get("type") == "box"
                    and contains_buy_action(child)):
                contents.insert(index, panel)
                return True
            if isinstance(child, dict):
                for key, value in child.items():
                    if key != "text" and insert(value):
                        return True
            elif isinstance(child, list) and insert(child):
                return True
        return False

    if not insert(flex.get("contents", {}).get("body", {}).get("contents")):
        return flex
    return flex


def main():
    ap=argparse.ArgumentParser();ap.add_argument("event");ap.add_argument("--send",action="store_true");ap.add_argument("--preview-json",action="store_true");ap.add_argument("--stock-name",default="");ap.add_argument("--flex-migration",action="store_true");a=ap.parse_args()
    path=Path(a.event)
    if not path.is_file():stop(f"Event not found: {path}")
    load_event.allow_flex_migration=bool(a.flex_migration)
    retry_key.flex_migration=bool(a.flex_migration)
    e=load_event(path)
    if a.stock_name.strip():e["stock_name"]=a.stock_name.strip()
    flex=build_flex(e);spec=CARD[e["signal_class"]];name,sid=stock_display(e)
    indicator_snapshot={}
    quality_snapshot={"schema":"line_quality_v1","status":"UNKNOWN",
                      "reason":"indicator_or_enrichment_unavailable",
                      "core":False,"six_advantage":False,"hint":None}
    # Presentation only: fail open, preserve original signal and LINE dedupe.
    try:
        from line_indicator_snapshot_v1 import compute_indicators
        from line_indicator_flex_preview_v1 import enrich_preview
        cutoff=str(e["recognition_time"])[:5]+":59"
        state_root=Path(os.environ.get("PRODUCTION_STATE_DIR",str(Path(__file__).resolve().parent/"_production_output")))
        minute_file=state_root/"b_live_runner_v2_p1"/str(e["date"])/str(e["stock_id"]).zfill(4)/"canonical_minutes.jsonl"
        minutes=[]
        with minute_file.open(encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():continue
                bar=json.loads(line)
                if str(bar.get("date",""))[:10]!=str(e["date"]):continue
                if str(bar.get("minute",""))[:8]<=cutoff:minutes.append(bar)
        indicators=compute_indicators(str(e["stock_id"]),str(e["date"]),minutes,cutoff)
        if not indicators:
            print(f"[LINE INDICATOR DATA MISSING] {e['stock_id']} canonical_rows={len(minutes)} history_or_intraday_insufficient",flush=True)
        else:
            from line_indicator_flex_preview_v1 import indicator_lines
            print(f"[LINE INDICATOR READY] {e['stock_id']} canonical_rows={len(minutes)} displayed_lines={len(indicator_lines(indicators))}",flush=True)
        enriched_flex=enrich_preview(flex,indicators)
        if isinstance(indicators,dict):
            indicator_snapshot={k:v for k,v in indicators.items() if k!="quality"}
            if isinstance(indicators.get("quality"),dict):
                quality_snapshot=indicators["quality"]
        flex=enriched_flex
        try:
            flex=add_market_data_to_flex(flex,e)
        except Exception as exc:
            print(f"[LINE MARKET DATA SKIP] {e['stock_id']} {type(exc).__name__}",flush=True)
    except Exception as exc:
        print(f"[LINE INDICATOR SKIP] {e['stock_id']} {type(exc).__name__}: {exc}",flush=True)
        # Keep the original card and persist only a non-sensitive failure class.
        indicator_snapshot={}
        quality_snapshot={"schema":"line_quality_v1","status":"UNKNOWN",
                          "reason":"indicator_or_enrichment_unavailable",
                          "error_type":type(exc).__name__,
                          "core":False,"six_advantage":False,"hint":None}
    print("="*110);print("LINE SIGNAL NOTIFIER v3 | A/B/C/P1 FLEX");print("="*110);print("Mode:","REAL SEND" if a.send else "DRY RUN");print("Event:",path);print("Stock:",f"{name} {sid}");print("Signal:",f"{e['signal_class']} | {spec['title']}");print("Recognition:",e["recognition_time"]);print("Retry key:",retry_key(e))
    if a.preview_json:print(json.dumps(flex,ensure_ascii=False,indent=2))
    if not a.send:print("\nDRY RUN PASS -> NO LINE SEND");return
    status=send(e,flex)
    e["line_sent"]=True
    e["line_sent_at_utc"]=datetime.now(timezone.utc).isoformat(timespec="seconds")
    e["line_retry_key"]=retry_key(e)
    e["flex_v3_sent"]=True
    e["flex_v3_sent_at_utc"]=e["line_sent_at_utc"]
    # Persist the exact Flex object passed to send(), along with the computed
    # indicator/quality evidence. Existing F15 event snapshots copy these keys.
    e["line_flex_v3_snapshot"]=flex
    e["line_indicator_snapshot_v1"]=indicator_snapshot
    e["line_quality_assessment_v1"]=quality_snapshot
    atomic_json(path,e)
    print(f"\nLINE FLEX SEND PASS | HTTP {status}")
    print("Event atomically updated: line_sent=true, flex_v3_sent=true, Flex/indicator/quality snapshot saved")
if __name__=="__main__":main()
