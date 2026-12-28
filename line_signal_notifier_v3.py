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

Locked card statistics (presentation labels only):
P1 | 日內動能型 | +10% | 約3日 | 7日內 | 約+17% | ⚡ 日內歷史統計 +1%｜66.8%
A  | 穩定延伸型 | +10% | 約4日 | 7日內 | 約+17%
B  | 動能延伸型 | +15% | 約4日 | 8日內 | 約+23%
C  | 爆發波動型 | +20% | 約5日 | 10日內 | 約+21%

Default = DRY RUN. Use --send only after preview is confirmed.
"""
from __future__ import annotations
import argparse, json, os, re, uuid, urllib.error, urllib.request
from datetime import datetime, timezone
from pathlib import Path
from line_recognition_banner_v1 import recognition_banner, is_recognition_banner_text

ENDPOINT = "https://api.line.me/v2/bot/message/push"
C_RED = "#B4232C"
C_RED_DARK = "#981B25"
C_TEXT = "#1F2328"
C_MUTED = "#8A8F98"
C_BORDER = "#ECEDEF"
C_GOLD = "#D9A400"
C_WHITE = "#FFFFFF"

CARD = {
    "P1": {"title":"日內動能型","desc":"日內量價動能明顯，歷史樣本呈現延伸特徵。","target":"+10%","common":"約3日","majority":"7日內","extension":"約+17%","daytrade":"⚡ 日內歷史統計 +1%｜66.8%"},
    "A": {"title":"穩定延伸型","desc":"歷史樣本呈現穩定量價與循序延伸特徵。","target":"+10%","common":"約4日","majority":"7日內","extension":"約+17%"},
    "B": {"title":"動能延伸型","desc":"歷史樣本呈現較強量價動能與價格延伸。","target":"+15%","common":"約4日","majority":"8日內","extension":"約+23%"},
    "C": {"title":"爆發波動型","desc":"歷史樣本前段動能集中，波動及回撤較大。","target":"+20%","common":"約5日","majority":"10日內","extension":"約+21%"},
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
      {"type":"box","layout":"horizontal","alignItems":"center","contents":[{"type":"text","text":"↗","size":"lg","color":C_RED,"weight":"bold","flex":0},{"type":"text","text":"TREND SIGNAL","size":"xs","color":C_RED,"weight":"bold","margin":"sm","flex":0},{"type":"separator","margin":"md","color":C_BORDER},{"type":"text","text":"趨勢辨識","size":"xs","color":C_MUTED,"margin":"md","flex":0}]},
      {"type":"text","text":name,"size":"xxl","weight":"bold","color":C_TEXT,"margin":"xl"},{"type":"text","text":sid,"size":"sm","color":C_MUTED,"margin":"xs"},
      {"type":"box","layout":"horizontal","alignItems":"center","margin":"lg","contents":[{"type":"text","text":cls,"size":"xl","weight":"bold","color":C_RED,"flex":0},{"type":"separator","margin":"md","color":C_RED},{"type":"text","text":spec["title"],"size":"md","weight":"bold","color":C_RED,"margin":"md","flex":0}]}
    ]
    source=str(e.get("recognition_source") or "").strip()
    if source.upper() == "VCP":source="V"  # Display alias only; keep event data unchanged.
    if source:contents.append({"type":"text","text":f"辨識來源：{source}","size":"sm","color":C_MUTED,"margin":"sm","wrap":True})
    if cls=="P1":contents.append({"type":"text","contents":[{"type":"span","text":spec["daytrade"],"size":"xs","weight":"bold","color":C_GOLD},{"type":"span","text":"（漲幅非獲利）","size":"10px","weight":"regular","color":C_MUTED}],"size":"xs","weight":"bold","color":C_GOLD,"margin":"md","wrap":False})
    contents += [
      {"type":"text","text":spec["desc"],"size":"xs","color":"#676C75","wrap":False,"margin":"md"},{"type":"separator","color":C_BORDER,"margin":"xl"},
      {"type":"text","text":"歷史回測區間","size":"xxs","color":C_MUTED,"margin":"sm","wrap":True},
      {"type":"box","layout":"horizontal","margin":"lg","spacing":"sm","contents":[stat_cell("統計基準",spec["target"],5),stat_cell("常見天數",spec["common"],5),stat_cell("多數天數",spec["majority"],5),stat_cell("最大延伸",spec["extension"],7)]},
      {"type":"text","text":"最大延伸為15日內歷史樣本最大幅度之平均值","size":"xxs","color":C_MUTED,"margin":"sm","wrap":True},
      recognition_banner(e.get("recognition_price"),e.get("recognition_gain_pct"),C_RED_DARK),
      {"type":"text","text":f"◷  辨識時間  {recog}","size":"sm","color":C_MUTED,"align":"center","margin":"md"},{"type":"separator","color":C_BORDER,"margin":"xl"},
      {"type":"box","layout":"horizontal","margin":"md","contents":[{"type":"text","text":"歷史統計・非交易建議","size":"xxs","color":C_MUTED,"flex":1},{"type":"text","text":"歷史統計不代表未來表現","size":"xxs","color":C_MUTED,"align":"end","flex":1}]}
    ]
    return {"type":"flex","altText":f"TREND SIGNAL｜{name} {sid}｜{cls} {spec['title']}｜量化趨勢辨識"[:400],"contents":{"type":"bubble","size":"mega","body":{"type":"box","layout":"vertical","paddingAll":"xl","contents":contents}}}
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


def _market_latest_completed_day(as_of_day):
    """Return the locally covered latest completed TAIEX day before signal day.

    This is read-only and never calls Fugle. A stale/missing coverage cursor
    makes chip data unavailable instead of letting an older row look current.
    """
    import json
    from datetime import date, timedelta
    path = Path(os.environ.get(
        "TAIEX_HISTORY_PATH",
        "/var/data/stock-alert/market_data/taiex_daily.json"))
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload.get("schema") != "taiex_daily_v1":
            return None
        covered = date.fromisoformat(str(payload.get("covered_through") or ""))
        signal_day = date.fromisoformat(as_of_day)
        rows = payload.get("rows")
        if not isinstance(rows, list):
            return None
        completed = [
            date.fromisoformat(str(row.get("date")))
            for row in rows if isinstance(row, dict)
            and str(row.get("date", "")) < signal_day.isoformat()
        ]
        if not completed:
            return None
        latest = max(completed)
        if covered < latest:
            return None
        # Reuse the existing frozen official calendar without network calls.
        # Unknown weekdays (including unsupported years) remain fail-closed.
        from twse_session_gate_v1 import TWSE_FROZEN_CLOSED, EXTRAORDINARY_CLOSED_DAYS
        required_through = signal_day - timedelta(days=1)
        cursor = covered + timedelta(days=1)
        while cursor <= required_through:
            if (cursor.weekday() < 5 and cursor not in TWSE_FROZEN_CLOSED
                    and cursor not in EXTRAORDINARY_CLOSED_DAYS):
                return None
            cursor += timedelta(days=1)
        return latest.isoformat()
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def _market_text(value, *, six_advantage=False):
    if value is None or isinstance(value, bool):
        return None
    try:
        import math
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number):
        return None
    if six_advantage:
        color = "#FFFFFF"
    else:
        color = "#B4232C" if number > 0 else "#16804A" if number < 0 else C_MUTED
    return f"{number:+.2f}%", color


def _market_empty_cell():
    return {"type": "box", "layout": "horizontal", "flex": 1,
            "justifyContent": "center", "alignItems": "center",
            "contents": [{"type": "filler"}]}


def _market_value_cell(label, value, *, flex=1, six_advantage=False):
    rendered = _market_text(value, six_advantage=six_advantage)
    if rendered is None:
        return None
    value_text, color = rendered
    label_color = "#DDB3BB" if six_advantage else C_MUTED
    return {
        "type": "box", "layout": "horizontal", "flex": flex,
        "justifyContent": "center", "alignItems": "center", "spacing": "xs",
        "contents": [
            {"type": "text", "text": label, "size": "xxs", "color": label_color,
             "weight": "regular", "wrap": False, "flex": 0},
            {"type": "text", "text": value_text, "size": "xs", "color": color,
             "weight": "regular", "wrap": False, "flex": 0},
        ],
    }


def _concentration_direction(values, *, six_advantage=False):
    """Classify strictly ordered 1/3/5-day concentration values for display only."""
    import math
    if not isinstance(values, (list, tuple)) or len(values) != 3:
        return None
    numbers = []
    for value in values:
        if value is None or isinstance(value, bool):
            return None
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if not math.isfinite(number):
            return None
        numbers.append(number)
    one_day, three_day, five_day = numbers
    if one_day > three_day > five_day:
        label = "遽增 🔥" if one_day - five_day >= 10 else "遞增 ↗"
        return label, "#FFFFFF" if six_advantage else "#B4232C"
    if one_day < three_day < five_day:
        label = "遽減 ❗" if five_day - one_day >= 10 else "遞減 ↘"
        return label, "#FFFFFF" if six_advantage else "#16804A"
    return None


def market_data_sections(event, db_path=None, *, six_advantage=False):
    """Build compact optional chip/revenue sections from latest-only SQLite."""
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
    sections = []
    title_color = "#FFFFFF" if six_advantage else "#555B63"
    aux_color = "#DDB3BB" if six_advantage else C_MUTED
    chip_added = False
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
            expected_chip_day = _market_latest_completed_day(as_of)
            if row and expected_chip_day:
                try:
                    chip_day = date.fromisoformat(str(row[0])).isoformat()
                except (TypeError, ValueError):
                    chip_day = None
                if chip_day == expected_chip_day:
                    direction = _concentration_direction(
                        row[1:4], six_advantage=six_advantage)
                    value_cells = [
                        _market_value_cell(label, value, six_advantage=six_advantage)
                        for label, value in zip(("1日", "3日", "5日"), row[1:4])
                    ]
                    if any(cell is not None for cell in value_cells):
                        cells = [cell if cell is not None else _market_empty_cell()
                                 for cell in value_cells]
                        title_group_contents = [{
                            "type": "text", "text": "籌碼集中度",
                            "size": "sm", "weight": "regular", "color": title_color,
                            "flex": 0, "wrap": False,
                        }]
                        if direction:
                            title_group_contents.append({
                                "type": "text", "text": direction[0],
                                "size": "xs", "weight": "regular", "color": direction[1],
                                "flex": 0, "wrap": False,
                            })
                        sections.append({
                            "type": "box", "layout": "vertical", "spacing": "xs",
                            "margin": "sm",
                            "contents": [
                                {"type": "box", "layout": "horizontal",
                                 "justifyContent": "space-between", "alignItems": "center",
                                 "contents": [
                                     {"type": "box", "layout": "horizontal", "flex": 0,
                                      "spacing": "sm", "alignItems": "center",
                                      "contents": title_group_contents},
                                     {"type": "text", "text": date.fromisoformat(chip_day).strftime("%m/%d") + " 資料",
                                      "size": "xs", "weight": "regular", "color": aux_color, "align": "end",
                                      "flex": 0, "wrap": False},
                                 ]},
                                {"type": "box", "layout": "horizontal", "spacing": "xs",
                                 "contents": cells},
                            ],
                        })
                        chip_added = True

            try:
                row = conn.execute(
                    "SELECT revenue_period, yoy_pct, mom_pct, months_high, "
                    "high_since_2013, first_observed_date, data_updated_date "
                    "FROM stock_month_revenue_latest WHERE stock_id=?", (stock_id,)
                ).fetchone()
            except sqlite3.Error:
                row = None
            if row:
                period, yoy, mom, months_high, high_since, first_seen, updated = row
                try:
                    if date.fromisoformat(str(updated)).isoformat() > as_of:
                        return sections
                except (TypeError, ValueError):
                    return sections
                if not isinstance(period, str) or not re.fullmatch(r"\d{4}-\d{2}", period):
                    period = None
                if period:
                    try:
                        year, month = (int(part) for part in period.split("-", 1))
                        as_of_date = date.fromisoformat(as_of)
                        if (year < 2013 or not 1 <= month <= 12
                                or year * 12 + month - 1 >
                                as_of_date.year * 12 + as_of_date.month - 1):
                            period = None
                    except (TypeError, ValueError):
                        period = None
                if period:
                    try:
                        observed = date.fromisoformat(str(first_seen))
                        if observed.isoformat() > as_of:
                            observed = None
                    except (TypeError, ValueError):
                        observed = None
                    header_contents = [
                        {"type": "text", "text": f"{int(period[5:])}月營收",
                         "size": "sm", "weight": "regular", "color": title_color,
                         "flex": 1, "wrap": False}
                    ]
                    if observed:
                        header_contents.append({
                            "type": "text", "text": observed.strftime("%m/%d") + " 取得",
                            "size": "xs", "weight": "regular", "color": aux_color, "align": "end",
                            "flex": 0, "wrap": False,
                        })
                    revenue_contents = [{
                        "type": "box", "layout": "horizontal",
                        "justifyContent": "space-between", "alignItems": "center",
                        "contents": header_contents,
                    }]
                    high_labels = []
                    if isinstance(months_high, int) and not isinstance(months_high, bool) and months_high > 0:
                        high_labels.append(f"🔥 {months_high}個月新高")
                    if high_since in (1, True):
                        high_labels.append("2013年以來新高")
                    if high_labels:
                        revenue_contents.append({
                            "type": "text", "text": "｜".join(high_labels),
                            "size": "xs", "weight": "regular",
                            "color": "#FFE1B3" if six_advantage else "#D68A39",
                            "wrap": True, "margin": "xs",
                        })
                    yoy_cell = _market_value_cell("YoY", yoy, six_advantage=six_advantage)
                    mom_cell = _market_value_cell("MoM", mom, six_advantage=six_advantage)
                    if yoy_cell is not None or mom_cell is not None:
                        revenue_contents.append({
                            "type": "box", "layout": "horizontal", "spacing": "xs",
                            "margin": "xs", "contents": [
                                yoy_cell if yoy_cell is not None else _market_empty_cell(),
                                mom_cell if mom_cell is not None else _market_empty_cell(),
                                _market_empty_cell(),
                            ],
                        })
                    sections.append({
                        "type": "box", "layout": "vertical", "spacing": "xs",
                        "margin": "lg" if chip_added else "sm", "contents": revenue_contents,
                    })
    except (OSError, sqlite3.Error, ValueError):
        return sections
    return sections


def market_data_lines(event, db_path=None):
    """Compatibility helper returning display text; never exposes Day N."""
    result = []
    for section in market_data_sections(event, db_path):
        def visit(node):
            if isinstance(node, dict):
                if node.get("type") == "text":
                    result.append(node["text"])
                for key, value in node.items():
                    if key != "text":
                        visit(value)
            elif isinstance(node, list):
                for value in node:
                    visit(value)
        visit(section)
    return result


def add_market_data_to_flex(flex, event, db_path=None):
    """Insert optional chip/revenue rows before the existing trend action."""
    is_six = flex.get("contents", {}).get("body", {}).get("backgroundColor") == "#801B2B"
    sections = market_data_sections(event, db_path, six_advantage=is_six)
    if not sections:
        return flex


    def contains_text(node, expected):
        if isinstance(node, dict):
            if node.get("type") == "text" and node.get("text") == expected:
                return True
            return any(contains_text(value, expected) for key, value in node.items()
                       if key != "text")
        if isinstance(node, list):
            return any(contains_text(value, expected) for value in node)
        return False

    has_chip = any(contains_text(section, "籌碼集中度") for section in sections)

    def is_buy_action_box(node):
        if not isinstance(node, dict) or node.get("type") != "box":
            return False
        return any(
            isinstance(child, dict) and child.get("type") == "text"
            and (is_recognition_banner_text(child) or "量化趨勢辨識" in str(child.get("text", "")))
            for child in node.get("contents", [])
        )

    def insert(node):
        if isinstance(node, list):
            for index, child in enumerate(node):
                if is_buy_action_box(child):
                    additions = []
                    if has_chip:
                        additions.append({
                            "type": "separator",
                            "color": "#A95561" if is_six else "#ECEDEF",
                            "margin": "lg",
                        })
                    additions.extend(sections)
                    node[index:index] = additions
                    return True
                if insert(child):
                    return True
        elif isinstance(node, dict):
            return insert(node.get("contents"))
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
