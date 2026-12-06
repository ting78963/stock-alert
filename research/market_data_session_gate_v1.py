"""Fail-closed TWSE calendar check for the Actions-only concentration job."""
from __future__ import annotations

from datetime import date, datetime
import json
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

URL = "https://openapi.twse.com.tw/v1/holidaySchedule/holidaySchedule"
TPE = ZoneInfo("Asia/Taipei")


class SessionCalendarError(ValueError):
    pass


def _date(value):
    text = str(value or "").strip().replace("/", "-")
    digits = "".join(c for c in text if c.isdigit())
    try:
        if len(digits) == 7:
            return date(int(digits[:3]) + 1911, int(digits[3:5]), int(digits[5:7]))
        if len(digits) == 8:
            return date(int(digits[:4]), int(digits[4:6]), int(digits[6:8]))
        return date.fromisoformat(text)
    except ValueError:
        return None


def is_trading_day(day: date, *, fetcher=None) -> bool:
    if day.weekday() >= 5:
        return False
    if fetcher is None:
        def fetcher():
            req = Request(URL, headers={"Accept": "application/json",
                                        "User-Agent": "stock-alert-chip-calendar/1.0"})
            with urlopen(req, timeout=10) as response:
                if int(response.status) != 200:
                    raise SessionCalendarError("calendar_http_error")
                raw = response.read(2 * 1024 * 1024 + 1)
            if len(raw) > 2 * 1024 * 1024:
                raise SessionCalendarError("calendar_size_limit")
            return json.loads(raw.decode("utf-8"))
    try:
        rows = fetcher()
    except SessionCalendarError:
        raise
    except Exception:
        raise SessionCalendarError("calendar_unavailable") from None
    if not isinstance(rows, list) or not rows:
        raise SessionCalendarError("calendar_schema_invalid")
    parsed = [(row, _date(row.get("Date"))) for row in rows if isinstance(row, dict)]
    valid = [d for _, d in parsed if d is not None]
    if not valid or day.year not in {d.year for d in valid}:
        raise SessionCalendarError("calendar_year_unavailable")
    same = [row for row, parsed_day in parsed if parsed_day == day]
    if not same:
        return True
    text = " ".join(str(value) for row in same for value in row.values()).lower()
    return any(word in text for word in ("開始交易", "恢復交易", "start trading", "resume trading"))


def main() -> int:
    try:
        day = datetime.now(TPE).date()
        print("true" if is_trading_day(day) else "false")
        return 0
    except SessionCalendarError as exc:
        print("unknown")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
