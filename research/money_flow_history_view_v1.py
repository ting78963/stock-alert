"""Read-only history projection for the existing authenticated History tab.
The caller must enforce its existing user authentication before calling this API.
No card is rebuilt. Opening a missing database never creates one.
"""
from contextlib import closing
from datetime import date
from pathlib import Path
import json
import re
import sqlite3

class HistoryReader:
    def __init__(self, path):
        self.path = Path(path).resolve()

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
        return [{**{k:r[k] for k in r.keys() if k not in ("flex_json","context_json")},
                 "flex":json.loads(r["flex_json"]),
                 "context":json.loads(r["context_json"]) if r["context_json"] else None} for r in rows]

    def stock_cards(self, day, symbol):
        if not symbol: raise ValueError("symbol required")
        # Keep all versions; a missing side is explicitly empty.
        self._day(day)
        if not re.fullmatch(r"[0-9A-Z]{4,8}",symbol): raise ValueError("invalid symbol")
        with closing(self._connect()) as db:
            db.row_factory=sqlite3.Row
            rows=db.execute("""SELECT event_id,source,kind,signal_at,published_at,received_at,flex_json
                FROM events WHERE trade_day=? AND symbol=? AND kind IN ('signal','research')
                AND source IN ('B','P1','A','C','VCP','AI')
                ORDER BY signal_at,received_at,event_id""",(day,symbol)).fetchall()
        result={"recognition":[],"topic":[]}
        for r in rows:
            item={k:r[k] for k in r.keys() if k!="flex_json"}
            item["flex"]=json.loads(r["flex_json"])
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
