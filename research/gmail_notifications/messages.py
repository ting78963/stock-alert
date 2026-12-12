"""Approved Flex -> email. Only the card and its ten result fields are sent."""
from html import escape
import math
from research.gmail_flex_preview.render import make_message

FIELDS = ("類型", "日期", "辨識時間", "股票代號", "股票名稱", "辨識價格",
          "當下漲幅", "訊號等級", "辨識來源", "公開狀態")

def number(value, percent=False):
    if isinstance(value,bool):
        return None
    try:
        v=float(value)
    except (ValueError,TypeError,OverflowError):
        return None
    if not math.isfinite(v) or (not percent and v<=0):
        return None
    if percent:
        return f"{v:+.2f}%" if round(v,2) else "0.00%"
    return f"{v:.2f}"

def display_v(value):
    return "V" if value=="VCP" else value

def fields(row, day, report=False):
    source=display_v(row.get("recognition_source"))
    cls=display_v(row.get("signal_class"))
    if cls=="V": source="V"
    gain=row.get("recognition_gain_pct")
    if cls=="V" and gain is None and not report:gain=row.get("change_pct")
    return [f"{label}：{str(val).strip() if val is not None and str(val).strip() else '—'}"
            for label,val in zip(FIELDS,(
                "盤後辨識統計" if report else "盤中辨識",day,
                str(row.get("recognition_time") or "")[:5], row.get("stock_id"),
                row.get("stock_name") or row.get("name"),
                number(row.get("recognition_price") if cls!="V" or report else row.get("price")),
                number(gain,True),cls,source,
                row.get("public_status") if row.get("public_status") in ("公開","未公開") else None,
            ))]

def message(card, rows, *, day, sender, recipient, job, page=None, pages=None):
    msg=make_message(card,sender=sender,recipient=recipient)
    report=page is not None
    if report:
        subject=f"[強勢選股盤後] {day}" + (f" {page}/{pages}" if pages>1 else "")
    else:
        r=rows[0]
        subject=f"[強勢選股訊號] {day} {str(r['recognition_time'])[:5]} {r['stock_id']} {r.get('stock_name') or r.get('name') or ''}"
    msg.replace_header("Subject"," ".join(subject.split()))
    msg["Message-ID"]=f"<{job}@stock-alert.invalid>"
    parts=[fields(r,day,report) for r in rows]
    plain=msg.get_body(preferencelist=("plain",))
    html=msg.get_body(preferencelist=("html",))
    content=html.get_content()
    footer='<div style="padding:0 12px 12px;color:#444;font:14px/1.5 sans-serif;">'+''.join(
        '<p style="margin:12px 0 0;">'+'<br>'.join(map(escape, block))+'</p>' for block in parts
    )+'</div>'
    end='</div></td></tr></table></body></html>'
    if content.count(end)!=1:
        raise ValueError("unexpected Flex email wrapper")
    plain.set_content(plain.get_content().rstrip()+"\n\n"+"\n\n".join(map("\n".join,parts))+"\n",charset="utf-8")
    html.set_content(content.replace(end,footer+end,1),subtype="html",charset="utf-8")
    return msg
