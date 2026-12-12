"""F15 post-close report preview; no production state access or mail transport."""
import argparse
from collections import Counter
from html import escape
from pathlib import Path
import zipfile

from f15_eod_signal_report import ORDER, flex_messages
from .preview import FROM, TO
from .render import card_html, make_message, render_html


def email_parts(report, *, sender, recipient):
    """Preserve the completed F15 report's LINE pagination.

    No mail for an empty report, matching the current LINE workflow.
    One MIME at a time; caller decides what to do with preview bytes.
    """
    if not report or not report.get("rows"):
        return
    for card in flex_messages(report):
        yield make_message(card, sender=sender, recipient=recipient)


def sample_report(n=6):
    """Synthetic fixture only; the renderer does not rederive these statistics."""
    values = (
        ("P1","0001","示例甲","09:54",180,4.25,6.85),
        ("P1","0002","示例乙","10:08",0,5.20,3.15),
        ("A","0003","示例丙","09:41",0,3.42,1.80),
        ("B","0004","示例丁","09:37",3900,5.16,7.12),
        ("C","0005","示例戊","11:25",0,6.22,4.03),
        ("VCP","0001","示例甲","11:40",0,7.54,6.85),
    )
    rows = []
    for i in range(n):
        cls,sid,name,t,delay,rg,cg = values[i % len(values)]
        if n > len(values):
            sid,name = f"{i+1000:04d}",f"長版測試 {i+1:03d}"
        rows.append(dict(signal_class=cls,stock_id=sid,stock_name=name,recognition_time=t,
                         delay_seconds=delay,recognition_gain_pct=rg,close_gain_pct=cg,
                         live_known_time={"09:54":"09:57:00","09:37":"10:42:00"}.get(t)))
    rows.sort(key=lambda r:(ORDER.index(r["signal_class"]),r["recognition_time"],r["stock_id"]))
    counts = Counter(x["signal_class"] for x in rows)
    return dict(schema="f15_eod_v1",date="2026-12-11",rows=rows,total=len(rows),
                counts={c:counts[c] for c in ORDER},
                unique_stocks_by_class={c:len({x["stock_id"] for x in rows if x["signal_class"]==c}) for c in ORDER},
                unique_stock_count=len({x["stock_id"] for x in rows}),
                delayed=sum(x["delay_seconds"]>0 for x in rows),limit_up_like=0)


def gallery(card):
    style = '''<style>
    @page { size: 814px 1220px; margin:0; }
    * { box-sizing:border-box; }
    body { margin:0; color:#172331; background:#f1f3f6; font-family:"Noto Sans CJK TC",sans-serif; }
    main { max-width:814px; margin:auto; padding:24px 24px; }
    .label { color:#64758b; font:bold 12px sans-serif; letter-spacing:1.3px; }
    h1 { font-size:29px; margin:8px 0; color:#801b2b; }
    .subject { background:white; border-left:3px solid #b4232c; padding:8px 10px; font-size:12px; }
    .compare { width:100%; table-layout:fixed; border-collapse:collapse; margin-top:10px; }
    .compare > tbody > tr > td { width:50%; padding:0 6px; vertical-align:top; }
    h2 { font-size:14px; margin:6px 2px; }
    small { font-size:10px;color:#677990; }
    footer { font-size:10px;color:#5f6d7f;margin:12px 6px; }
    @media screen and (max-width:600px) {
      .compare > tbody > tr > td { display:block; width:100%; padding:0; }
      main { padding:15px 10px; }
    }
    </style>'''
    return ('<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>盤後辨識統計｜LINE／Email</title>'+style+'</head><body><main>'
            '<div class="label">F15　/　LINE FLEX × EMAIL　/　離線驗證</div>'
            '<h1>盤後辨識統計</h1>'
            f'<div class="subject">Email 主旨｜{escape(card["altText"])}</div>'
            '<table class="compare" role="presentation"><tr>'
            '<td><h2>LINE FLEX <small>原卡重繪</small></h2>'
            f'{card_html(card,reference=True)}</td>'
            '<td><h2>Email <small>HTML 正文</small></h2>'
            f'{card_html(card)}</td></tr></table>'
            '<footer>示例資料，非實際市場報告。時間左為實際、右為回放。左右使用同一份 F15 FLEX；未發送。</footer>'
            '</main></body></html>')


def main():
    p=argparse.ArgumentParser()
    p.add_argument("out",type=Path)
    args=p.parse_args()
    args.out.mkdir(exist_ok=True,parents=True)
    r=sample_report()
    main_card=flex_messages(r)[0]
    g=args.out/"F15_LINE_vs_Email.html"
    g.write_text(gallery(main_card),encoding="utf-8")
    with zipfile.ZipFile(args.out/"盤後辨識統計_Email離線樣本.zip","w",zipfile.ZIP_DEFLATED) as z:
        z.write(g,g.name)
        for name,data in (("標準版",r),("多頁版",sample_report(54))):
            for i,card in enumerate(flex_messages(data),1):
                z.writestr(f"{name}-{i:02d}.html",render_html(card))
            for i,msg in enumerate(email_parts(data,sender=FROM,recipient=TO),1):
                z.writestr(f"{name}-{i:02d}.eml",msg.as_bytes())


if __name__ == "__main__":
    main()
