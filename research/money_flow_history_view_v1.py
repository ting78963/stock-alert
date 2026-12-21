"""Read-only history projection for the existing authenticated History tab.
The caller must enforce its existing user authentication before calling this API.
No card is rebuilt. Opening a missing database never creates one.
"""
from contextlib import closing
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import math
import os
from zoneinfo import ZoneInfo
from pathlib import Path
import json
import re
import sqlite3

TPE = ZoneInfo("Asia/Taipei")
RECOGNITION = {"B","P1","A","C","VCP"}


def load_f11_names(path):
    """Read only the existing local F11 metadata cache; never contact a provider."""
    if path is None:
        return {}
    p=Path(path)
    try:
        if not p.is_file() or p.stat().st_size>32*1024**2:
            return {}
        data=json.loads(p.read_text(encoding="utf-8"))
        symbols=data.get("symbols")
        if not isinstance(symbols,dict):
            return {}
        return {sid:row["name"].strip() for sid,row in symbols.items()
                if isinstance(sid,str) and isinstance(row,dict)
                and str(row.get("symbol") or "")==sid
                and isinstance(row.get("name"),str) and row["name"].strip()
                and row["name"].strip()!=sid}
    except (OSError,ValueError,TypeError,AttributeError):
        return {}


def positive_price(value):
    if isinstance(value,bool) or value is None:
        return None
    try:
        number=float(Decimal(str(value)))
        return number if math.isfinite(number) and number>0 else None
    except (InvalidOperation,ValueError,OverflowError):
        return None


def flex_price(flex, source):
    """Only exact, labeled original recognition prices; never pivot or close."""
    found=[]
    def visit(node):
        if isinstance(node,dict):
            contents=node.get("contents")
            if isinstance(contents,dict): visit(contents)
            for key,value in node.items():
                if key!="contents": visit(value)
            if isinstance(contents,list):
                for i,child in enumerate(contents):
                    if not isinstance(child,dict):
                        continue
                    if source=="VCP" and child.get("text")=="目前成交價" and i+1<len(contents):
                        nxt=contents[i+1]
                        text=nxt.get("text","") if isinstance(nxt,dict) else ""
                        m=re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)\s*元",text)
                        if m and positive_price(m.group(1)) is not None:
                            found.append(positive_price(m.group(1)))
                    spans=child.get("contents")
                    if (source!="VCP" and child.get("type")=="text"
                        and isinstance(spans,list) and len(spans)==4
                        and all(isinstance(v,dict) for v in spans)
                        and spans[0].get("text")=="量化辨識"):
                        text=str(spans[1].get("text","")).strip()
                        if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?",text):
                            price=positive_price(text)
                            if price is not None: found.append(price)
                    visit(child)
        elif isinstance(node,list):
            for child in node: visit(child)
    visit(flex)
    return found[0] if found and len(set(found))==1 else None


def recognition_fields(row, context, flex, names):
    """Display projection only. Original FLEX and stored event stay untouched."""
    result={"stock_name":None,"recognition_price":None,"recognition_time":None,
            "field_sources":{},"missing_fields":[]}
    if row["kind"]!="signal" or row["source"] not in RECOGNITION:
        return result
    context=context if isinstance(context,dict) else {}
    sid=row.get("symbol")
    for key in ("stock_name","name"):
        v=context.get(key)
        if isinstance(v,str) and v.strip() and v.strip()!=sid:
            result["stock_name"]=v.strip()
            result["field_sources"]["stock_name"]="signal_context"
            break
    if result["stock_name"] is None and sid in names:
        result["stock_name"]=names[sid]
        result["field_sources"]["stock_name"]="local_f11_roster"
    key="price" if row["source"]=="VCP" else "recognition_price"
    price=positive_price(context.get(key))
    if price is not None:
        result["recognition_price"]=price
        result["field_sources"]["recognition_price"]="signal_context."+key
    else:
        price=flex_price(flex,row["source"])
        if price is not None:
            result["recognition_price"]=price
            result["field_sources"]["recognition_price"]="original_flex"
    try:
        t=datetime.fromisoformat(row["signal_at"])
        if t.utcoffset() is not None and t.astimezone(TPE).date().isoformat()==row["trade_day"]:
            result["recognition_time"]=t.astimezone(TPE).strftime("%H:%M:%S")
            result["field_sources"]["recognition_time"]="signal_at"
    except (ValueError,TypeError,KeyError):
        pass
    result["missing_fields"]=[k for k in ("stock_name","recognition_price","recognition_time") if result[k] is None]
    return result


class HistoryReader:
    def __init__(self, path, *, f11_metadata_path=None):
        self.path = Path(path).resolve()
        self.names = load_f11_names(f11_metadata_path or os.environ.get("MONEY_FLOW_F11_METADATA_PATH"))

    def _connect(self):
        return sqlite3.connect(self.path.as_uri()+"?mode=ro", uri=True, timeout=3)

    @staticmethod
    def _day(day):
        if not isinstance(day,str) or date.fromisoformat(day).isoformat()!=day:
            raise ValueError("invalid day")
        return day

    def days(self, limit=100, before=None):
        if type(limit) is not int or not 1<=limit<=366:
            raise ValueError("invalid limit")
        if before is not None: self._day(before)
        with closing(self._connect()) as db:
            return [r[0] for r in db.execute(
                "SELECT DISTINCT trade_day FROM events WHERE (? IS NULL OR trade_day<?) ORDER BY trade_day DESC LIMIT ?",
                (before,before,limit))]

    def events(self, day, symbol=None, limit=200, offset=0):
        self._day(day)
        if symbol is not None and (not isinstance(symbol,str) or not re.fullmatch(r"[0-9A-Z]{4,8}",symbol)):
            raise ValueError("invalid symbol")
        if type(limit) is not int or not 1<=limit<=500 or type(offset) is not int or offset<0:
            raise ValueError("invalid page")
        with closing(self._connect()) as db:
            db.row_factory=sqlite3.Row
            rows=db.execute("""SELECT event_id,source,kind,trade_day,symbol,signal_at,
                published_at,received_at,flex_json,context_json FROM events
                WHERE trade_day=? AND (? IS NULL OR symbol=?)
                ORDER BY signal_at,received_at,event_id LIMIT ? OFFSET ?""",
                (day,symbol,symbol,limit,offset)).fetchall()
        return [self._project(r) for r in rows]

    def _project(self, row):
        row=dict(row)
        flex=json.loads(row.pop("flex_json"))
        raw=row.pop("context_json",None)
        context=json.loads(raw) if raw else None
        row.update(recognition_fields(row,context,flex,self.names))
        return {**row,"flex":flex,"context":context}

    def stock_cards(self, day, symbol):
        if not symbol: raise ValueError("symbol required")
        # Keep all versions; a missing side is explicitly empty.
        self._day(day)
        if not re.fullmatch(r"[0-9A-Z]{4,8}",symbol): raise ValueError("invalid symbol")
        with closing(self._connect()) as db:
            db.row_factory=sqlite3.Row
            rows=db.execute("""SELECT event_id,source,kind,trade_day,symbol,signal_at,published_at,received_at,flex_json,context_json
                FROM events WHERE trade_day=? AND symbol=? AND kind IN ('signal','research')
                AND source IN ('B','P1','A','C','VCP','AI')
                ORDER BY signal_at,received_at,event_id""",(day,symbol)).fetchall()
        result={"recognition":[],"topic":[]}
        for r in rows:
            item=self._project(r)
            item.pop("context",None)
            result["topic" if r["source"]=="AI" else "recognition"].append(item)
        return result

def make_history_wsgi(reader, *, authenticated):
    """Mount under an existing private site route. The host must authenticate
    every request; there is deliberately no default authentication policy."""
    from urllib.parse import parse_qs
    if not callable(authenticated):
        raise ValueError("existing authentication callback required")
    def app(environ, start_response):
        def reply(status, value):
            data=json.dumps(value,ensure_ascii=False,allow_nan=False).encode("utf-8")
            start_response(status,[("Content-Type","application/json; charset=utf-8"),
                                   ("Cache-Control","no-store"),("Content-Length",str(len(data)))])
            return [data]
        if not authenticated(environ):
            return reply("401 Unauthorized",{"error":"unauthorized"})
        if environ.get("REQUEST_METHOD")!="GET":
            return reply("405 Method Not Allowed",{"error":"method"})
        try:
            query=environ.get("QUERY_STRING","")
            params=parse_qs(query,strict_parsing=True,max_num_fields=6) if query else {}
            if any(len(v)!=1 for v in params.values()): raise ValueError("duplicate parameter")
            q={k:v[0] for k,v in params.items()}
            path=environ.get("PATH_INFO","")
            if path=="/days" and not set(q)-{"before"}:
                return reply("200 OK",{"days":reader.days(before=q.get("before"))})
            if path=="/events" and not set(q)-{"day","offset"}:
                offset=int(q.get("offset","0"))
                rows=reader.events(q["day"],limit=200,offset=offset)
                return reply("200 OK",{"events":rows,"next_offset":offset+200 if len(rows)==200 else None})
            if path=="/cards" and not set(q)-{"day","symbol"}:
                return reply("200 OK",reader.stock_cards(q["day"],q["symbol"]))
            return reply("404 Not Found",{"error":"route"})
        except (ValueError,KeyError,TypeError):
            return reply("400 Bad Request",{"error":"invalid query"})
        except sqlite3.Error:
            return reply("503 Service Unavailable",{"error":"history unavailable"})
    return app
