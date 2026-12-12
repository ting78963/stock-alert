"""Generate five actual HTML/MIME previews and a side-by-side offline gallery."""
import argparse
from html import escape
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import zipfile

from a_vcp_flex_v1 import build_vcp_flex
from line_signal_notifier_v3 import add_market_data_to_flex, build_flex
from line_indicator_flex_preview_v1 import enrich_preview
from .render import card_html, make_message, render_html

FROM = "stock-preview@example.invalid"
TO = "layout-review@example.invalid"


def fixtures():
    cards = {}
    with TemporaryDirectory() as tmp:
        taiex = Path(tmp)/"taiex.json"
        taiex.write_text('{"schema":"taiex_daily_v1","covered_through":"2026-12-04",'
                         '"rows":[{"date":"2026-12-04","close":28000}]}')
        db = Path(tmp)/"sample.db"
        with sqlite3.connect(db) as conn:
            conn.executescript("""
            CREATE TABLE chip_concentration_latest (
              stock_id TEXT PRIMARY KEY, trade_date TEXT, concentration_1d REAL, concentration_3d REAL, concentration_5d REAL
            );
            CREATE TABLE stock_month_revenue_latest (
              stock_id TEXT PRIMARY KEY, revenue_period TEXT, yoy_pct REAL, mom_pct REAL, months_high INTEGER,
              high_since_2013 INTEGER, first_observed_date TEXT, data_updated_date TEXT
            );
            INSERT INTO chip_concentration_latest VALUES ('0001','2026-12-04',-3.8,0,2.45);
            INSERT INTO stock_month_revenue_latest VALUES ('0001','2026-11',18.6,-4.20,12,0,'2026-12-06','2026-12-07');
            """)
        old = os.environ.get("TAIEX_HISTORY_PATH")
        os.environ["TAIEX_HISTORY_PATH"] = str(taiex)
        try:
            for i,(cls,hint,source) in enumerate(zip(("P1","A","B","C"),(None,"core","six_advantage",None),
                                                       ("SURGE","FLOW","SURGE","FLOW")),1):
                e = dict(date="2026-12-07",stock_id="0001", stock_name=f"示例股票 {i}", signal_class=cls,
                         recognition_time=f"10:{11+i}:00", recognition_source=source,
                         recognition_price=115.0, recognition_gain_pct=5.0)
                f = build_flex(e)
                if cls != "C":
                    f = enrich_preview(f,dict(osc=.08,osc_delta=.03,weekly_kd="golden_cross",
                                               ma_cross_day=1,strong_buy=True,
                                               quality=dict(status="EVALUATED",hint=hint)))
                cards[cls] = add_market_data_to_flex(f,e,db) if cls in ("A","B") else f
        finally:
            if old is None:
                os.environ.pop("TAIEX_HISTORY_PATH",None)
            else:
                os.environ["TAIEX_HISTORY_PATH"] = old
    v = dict(stock_id="0005",name="示例股票 5",date="2026-12-07",recognition_time="09:26:00",
             price=115.0,pivot=113.2,change_pct=5.0,volume_zhang=468,
             vcp=dict(pivot=113.2,price=115.0,trigger_volume_zhang=249,
                      today_volume_zhang=468,avg5_required_zhang=1574.9,volume_ratio_5d=.416,
                      volume_14_reached=False,volume_14_remaining_zhang=1106.9,
                      original_analyzer_just_broke=False))
    cards["V"] = build_vcp_flex(v)
    return cards,v


def gallery(cards):
    captions = {"P1":"日內動能型","A":"四項優勢｜上下分色","B":"六項優勢｜酒紅底色",
                "C":"爆發波動型｜缺值不顯示","V":"獨立型態突破｜分時量能"}
    sections=[]
    for i,(cls,f) in enumerate(cards.items(),1):
        sections.append(f'<section><div class="index">GMAIL / LINE　·　離線驗證　/　{i:02d}—05</div>'
                        f'<h1>{cls} <span>{captions[cls]}</span></h1>'
                        f'<div class="subject">Email 主旨｜{escape(f["altText"])}</div>'
                        '<table class="compare"><tr><td><h2>LINE FLEX <small>原卡重繪</small></h2>'
                        f'{card_html(f,reference=True)}</td><td><h2>Email <small>HTML 正文</small></h2>'
                        f'{card_html(f)}</td></tr></table>'
                        '<div class="note">C 方案｜範例數字 115.00、+5.00%，不是真實訊號。左右用同一份 FLEX；未發送。</div></section>')
    return """<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8"><title>量化辨識橫條 C 方案｜LINE／Gmail</title>
    <style>
    @page { size: 820px 1170px; margin: 0; }
    * { box-sizing:border-box; } body { margin:0; background:#f1f3f6; color:#172331; font-family:'Noto Sans CJK TC',sans-serif; }
    section { margin:0 auto; padding:26px 28px 20px; max-width:820px; break-after:page; }
    section:last-child { break-after:auto; }
    .index {color:#64758b; font:bold 12px sans-serif; letter-spacing:1px;}
    h1 { font-size:29px; margin:8px 0 7px; color:#801b2b; }
    h1 span { font-size:19px; color:#172331; margin-left:8px; }
    .subject {background:#fff; border-left:3px solid #b4232c; padding:7px 10px; font-size:12px;}
    .compare { width:100%; table-layout:fixed; border-collapse:collapse; border-spacing:0; margin-top:9px; }
    .compare > tbody > tr > td { width:50%; padding:0 7px; vertical-align:top; }
    h2 {font-size:14px; margin:8px 2px; } small {font-size:10px;color:#677990;}
    .note {font-size:10px; color:#5f6d7f; margin:10px 7px;}
    @media screen and (max-width:600px) {.compare > tbody > tr > td {width:auto; display:block;} section {padding:16px 8px;} }
    </style></head><body>"""+"".join(sections)+"</body></html>"


def main():
    p = argparse.ArgumentParser()
    p.add_argument("out",type=Path)
    args = p.parse_args()
    args.out.mkdir(exist_ok=True,parents=True)
    cards,_=fixtures()
    (args.out/"FLEX_vs_Email.html").write_text(gallery(cards),encoding="utf-8")
    with zipfile.ZipFile(args.out/"Gmail_FLEX_五款離線樣本.zip","w",zipfile.ZIP_DEFLATED) as z:
        z.write(args.out/"FLEX_vs_Email.html", "FLEX_vs_Email.html")
        for label,f in cards.items():
            z.writestr(f"{label}.eml",make_message(f,sender=FROM,recipient=TO).as_bytes())
            z.writestr(f"{label}.html",render_html(f))


if __name__ == "__main__":
    main()
