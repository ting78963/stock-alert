"""Research-only single-stock monthly-revenue Flex preview.

This is a data/presentation prototype. It is not wired into formal buy cards.
"""
from __future__ import annotations

from datetime import date
from pathlib import Path
import sqlite3
from contextlib import closing

from research.month_revenue_daily_v1 import acquisition_day_number


def load_revenue_display(db_path: str | Path, stock_id: str, period: str,
                         as_of_date: str) -> dict:
    year, month = (int(value) for value in period.split("-", 1))
    with closing(sqlite3.connect(str(db_path), timeout=3)) as conn:
        row = conn.execute(
            "SELECT first_observed_date,yoy_pct,mom_pct,months_high "
            "FROM stock_month_revenue WHERE stock_id=? AND revenue_year=? AND revenue_month=?",
            (str(stock_id), year, month),
        ).fetchone()
    if row is None:
        return {"status": "UNKNOWN", "period_label": f"{month}月營收",
                "acquired_label": "取得日期待確認｜Day N —", "growth_label": "YoY —　MoM —",
                "high_label": "新高資料待確認", "source_label": "資料來源：FinMind"}
    first, yoy, mom, months_high = row
    day_n = acquisition_day_number(first, as_of_date)
    try:
        first_day = date.fromisoformat(first) if first else None
    except (TypeError, ValueError):
        first_day = None
    acquired = (f"{first_day.month:02d}/{first_day.day:02d}｜Day {day_n}"
                if first_day and day_n is not None else "取得日期待確認｜Day N —")
    def pct(value):
        if value is None:
            return "—"
        return f"{float(value):+.1f}%"
    high = (f"🔥 {int(months_high)}個月新高" if months_high is not None and int(months_high) > 0
            else "新高月份資料不足" if months_high is None else "未創月營收新高")
    return {"status": "OK", "period_label": f"{month}月營收",
            "acquired_label": acquired, "growth_label": f"YoY {pct(yoy)}　MoM {pct(mom)}",
            "high_label": high, "source_label": "資料來源：FinMind"}


def build_flex_preview(db_path: str | Path, stock_id: str, period: str,
                       as_of_date: str) -> dict:
    data = load_revenue_display(db_path, stock_id, period, as_of_date)
    def text(value, size="sm", color="#26384D", weight="regular"):
        return {"type": "text", "text": value, "size": size, "color": color,
                "weight": weight, "wrap": True}
    return {"type": "flex", "altText": f"{stock_id} 月營收資料預覽",
            "contents": {"type": "bubble", "size": "kilo",
                         "body": {"type": "box", "layout": "vertical", "spacing": "sm",
                                  "paddingAll": "16px", "contents": [
                                      text(data["period_label"], "md", "#26384D", "bold"),
                                      text(data["acquired_label"], "sm", "#26384D", "bold"),
                                      text(data["growth_label"]),
                                      text(data["high_label"], "sm", "#C26A12", "bold"),
                                      text(data["source_label"], "xs", "#687386"),
                                      text("日期代表系統首次取得日，非官方公告日。", "xs", "#687386"),
                                  ]}}}
