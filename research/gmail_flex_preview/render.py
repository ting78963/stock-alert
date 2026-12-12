"""Offline conversion of an already-rendered LINE Flex bubble to email.

No credentials, environment settings, network transport or production imports.
"""
import base64
from email.message import EmailMessage
from email.policy import SMTP
from html import escape
import re

PX = dict(none=0, xxs=2, xs=4, sm=6, md=10, lg=14, xl=20, xxl=24)
FONTS = dict(xxs=11, xs=12, sm=14, md=16, lg=19, xl=23, xxl=29)
HEX = re.compile(r"#[a-fA-F0-9]{6}\Z")
EMAIL_FONT = "Arial,'Noto Sans CJK TC','PingFang TC','Microsoft JhengHei',sans-serif"


def color(value, fallback):
    return value if isinstance(value, str) and HEX.fullmatch(value) else fallback


def length(value, presets=PX, default=0):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,2}px", value):
        return int(value[:-2])
    return presets.get(value, default) if isinstance(value, str) else default


def children(node):
    return node.get("contents", [])


def text_content(node):
    if node["type"] == "text":
        value = node.get("text")
        yield str(value) if value is not None else "".join(str(n["text"]) for n in children(node))
    else:
        for n in children(node):
            yield from text_content(n)


def _font(n, fallback=14, weight=None):
    return (f"font-size:{length(n.get('size'), FONTS, fallback)}px;"
            f"font-weight:{weight or ('bold' if n.get('weight') == 'bold' else 'normal')};"
            f"color:{color(n.get('color'), '#1F2328')};")


def _align(node, parent):
    value = node.get("align") or (parent.get("alignItems") if parent.get("layout") == "vertical" else None)
    return {"start":"left","flex-start":"left","center":"center","end":"right","flex-end":"right"}.get(value, "left")


def _margin(node, parent, i):
    return length(node.get("margin", parent.get("spacing"))) if i else 0


def _pad(n):
    basic = n.get("paddingAll")
    return " ".join(f"{length(n.get('padding'+side, basic))}px"
                    for side in ("Top","Right","Bottom","Left"))


def _spans(n):
    if n.get("text") is not None:
        return escape(str(n["text"])).replace("\n", "<br>")
    fallback = length(n.get("size"), FONTS, 14)
    spans = children(n)
    banner = len(spans) == 4 and spans[0].get("text") == "量化辨識"
    return "".join(f'<span style="{_font(k, fallback, (600 if i in (1, 3) else 500) if banner else None)}">'
                   f'{escape(str(k["text"]))}</span>' for i, k in enumerate(spans))


def _render(n, parent=None, reference=False):
    parent = parent or {}
    kind = n["type"]
    if kind == "text":
        white_space = "white-space:nowrap;" if n.get("wrap") is False and n.get("contents") else ""
        return (f'<div style="{_font(n)}text-align:{_align(n,parent)};line-height:1.34;'
                f'{white_space}overflow-wrap:anywhere;">{_spans(n)}</div>')
    if kind == "filler":
        return "<div></div>"
    if kind == "separator":
        paint = color(n.get("color"), "#ECEDEF")
        if parent.get("layout") in ("horizontal", "baseline"):
            return f'<div style="height:15px;width:1px;background-color:{paint};"></div>'
        return f'<div style="height:1px;background-color:{paint};font-size:1px;line-height:1px;">&nbsp;</div>'
    if kind != "box":
        raise ValueError(f"Unsupported Flex component: {kind}")
    style = f"padding:{_pad(n)};"
    if n.get("backgroundColor"):
        style += f"background-color:{color(n['backgroundColor'], '#FFFFFF')};"
    rad = length(n.get("cornerRadius"))
    if rad:
        style += f"border-radius:{rad}px;"
    items = children(n)
    horizontal = n.get("layout") in ("horizontal", "baseline")
    if not horizontal:
        rows = "".join(f'<div style="padding-top:{_margin(k,n,i)}px;">{_render(k,n,reference)}</div>'
                       for i,k in enumerate(items))
        return f'<div style="{style}">{rows}</div>'

    def weight(k):
        if k["type"] == "separator":
            return 0
        w = k.get("flex",1)
        return min(max(w,0),100) if isinstance(w,int) else 1

    total = sum(map(weight,items)) or 1
    cells=[]
    for i,k in enumerate(items):
        spacing = _margin(k,n,i)
        align = _align(k,n)
        vertical = {"start":"top","end":"bottom"}.get(n.get("alignItems"),"middle")
        if reference:
            flex = f"{weight(k)} 1 0" if weight(k) else "0 0 auto"
            cells.append(f'<div style="flex:{flex};min-width:0;padding-left:{spacing}px;text-align:{align};">'
                         f'{_render(k,n,True)}</div>')
        else:
            width = (f"width:{100*weight(k)/total:.2f}%;" if weight(k)
                     and not any(not weight(j) for j in items) else "")
            if k["type"] == "separator":
                width = "width:1px;"
            nowrap = "white-space:nowrap;" if not weight(k) else ""
            cells.append(f'<td valign="{vertical}" align="{align}" style="{width}{nowrap}padding-left:{spacing}px;">'
                         f'{_render(k,n,False)}</td>')
    if reference:
        valign = {"start":"flex-start","end":"flex-end"}.get(n.get("alignItems"),"center")
        return f'<div style="display:flex;align-items:{valign};{style}">{"".join(cells)}</div>'
    layout = "table-layout:fixed;" if items and all(map(weight,items)) else ""
    width_attr, width_css = ('width="100%" ', "width:100%;") if any(map(weight,items)) else ("", "")
    return (f'<div style="{style}"><table role="presentation" {width_attr}'
            f'cellpadding="0" cellspacing="0" style="{width_css}{layout}border-collapse:collapse;"><tr>'
            f'{"".join(cells)}</tr></table></div>')


def _body(flex):
    if flex.get("type") != "flex" or flex.get("contents", {}).get("type") != "bubble":
        raise ValueError("Expected exactly one Flex bubble")
    return flex["contents"]["body"]


def card_html(flex, *, reference=False):
    return (f'<div style="font-family:{EMAIL_FONT};background-color:#FFFFFF;border:1px solid #ECEDEF;'
            f'border-radius:16px;overflow:hidden;">{_render(_body(flex), reference=reference)}</div>')


def render_html(flex):
    return (f'<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{escape(str(flex["altText"]))}</title></head>'
            f'<body style="margin:0;background-color:#F5F6F8;">'
            f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>'
            f'<td align="center" style="padding:12px 6px;"><div style="max-width:410px;margin:0 auto;text-align:left;">'
            f'{card_html(flex)}</div></td></tr></table></body></html>')


def make_message(flex, *, sender, recipient):
    """Construct multipart/alternative bytes for local preview; does not send."""
    msg = EmailMessage(policy=SMTP)
    msg["From"],msg["To"] = sender,recipient
    msg["Subject"] = " ".join(str(flex["altText"]).split())
    msg.set_content("\n".join(text_content(_body(flex))),charset="utf-8")
    msg.add_alternative(render_html(flex),subtype="html",charset="utf-8")
    return msg


def gmail_payload(msg):
    """Google's raw API shape, without any HTTP client or auth."""
    return {"raw":base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")}
