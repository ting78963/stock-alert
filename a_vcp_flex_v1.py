# -*- coding: utf-8 -*-
"""A-only VCP FLEX presentation. Reuses the approved B v3 bubble structure.

No sending, trading decision or A->B handoff is performed here.
"""
from __future__ import annotations
import copy
import math
from line_signal_notifier_v3 import build_flex, C_MUTED, C_BORDER, C_TEXT

ORANGE = "#E87900"
RED = "#B4232C"


def _text(value, *, color=C_TEXT, size="sm", weight=None):
    node = {"type": "text", "text":str(value), "size":size, "color":color, "wrap":True}
    if weight:
        node["weight"] = weight
    return node


def build_vcp_flex(event):
    """Return a LINE Flex message for a confirmed A VCP breakout.

    Required fields: stock_id, name, pivot, price, date, recognition_time.
    Additional optional fields: change_pct, vol_ratio, volume_zhang,
    osc_label, indicator_labels. Never invent unavailable indicators.
    """
    for key in ("stock_id", "name", "pivot", "price", "date", "recognition_time"):
        if event.get(key) is None or str(event[key]).strip() == "":
            raise ValueError(f"VCP FLEX missing {key}")
    pivot = float(event["pivot"])
    price = float(event["price"])
    if not math.isfinite(pivot) or not math.isfinite(price) or pivot <= 0 or price <= 0:
        raise ValueError("VCP FLEX requires positive pivot and price")
    # Derive from the existing approved v3 template, not a separate visual system.
    base = build_flex({
        "signal_class":"A", "stock_id":str(event["stock_id"]),
        "stock_name":str(event["name"]),
        "recognition_time":str(event["recognition_time"]),
        "recognition_source":"VCP",
    })
    result = copy.deepcopy(base)
    contents = result["contents"]["body"]["contents"]
    contents[0]["contents"][0]["text"] = "◆"
    contents[0]["contents"][0]["color"] = ORANGE
    contents[0]["contents"][1]["text"] = "VCP SIGNAL"
    contents[0]["contents"][1]["color"] = ORANGE
    contents[0]["contents"][3]["text"] = "突破確認"
    contents[3]["contents"][0]["text"] = "VCP"
    contents[3]["contents"][0]["size"] = "lg"
    contents[3]["contents"][0]["color"] = ORANGE
    contents[3]["contents"][1]["color"] = ORANGE
    contents[3]["contents"][2]["text"] = "型態突破"
    contents[3]["contents"][2]["color"] = ORANGE
    # Replace B-only historical return statistics with actual A snapshot values.
    del contents[5:]
    contents.extend([
        _text("股價觸及 VCP 整理型態關鍵突破價位。", color=C_MUTED),
        {"type":"separator","color":C_BORDER,"margin":"xl"},
        {"type":"box","layout":"horizontal","spacing":"sm","margin":"lg","contents":[
            {"type":"box","layout":"vertical","flex":1,"backgroundColor":"#FFFFFF",
             "cornerRadius":"lg","paddingAll":"md","contents":[
                _text("突破門檻 · Pivot",color=C_MUTED,size="xs"),
                _text(f"{pivot:g} 元",color=ORANGE,size="xl",weight="bold")]},
            {"type":"box","layout":"vertical","flex":1,"backgroundColor":"#FFFFFF",
             "cornerRadius":"lg","paddingAll":"md","contents":[
                _text("目前成交價",color=C_MUTED,size="xs"),
                _text(f"{price:g} 元",color=ORANGE,size="xl",weight="bold")]},
        ]},
        {"type":"box","layout":"vertical","backgroundColor":"#F5F5F5",
         "cornerRadius":"md","paddingAll":"md","margin":"sm","contents":[
            _text("↗ 已突破 Pivot" if price > pivot else
                  ("＝ 位於突破門檻" if price == pivot else "↘ 回落至突破價下方"),
                  color=ORANGE,weight="bold"),
            _text(f"{price-pivot:+.2f} 元  ({(price-pivot)/pivot*100:+.2f}%)",
                  color=ORANGE,weight="bold"),
        ]},
    ])
    info = event.get("vcp") if isinstance(event.get("vcp"), dict) else event
    threshold = info.get("trigger_volume_zhang")
    cumulative = info.get("today_volume_zhang", event.get("volume_zhang"))
    required14 = info.get("avg5_required_zhang")
    ratio5 = info.get("volume_ratio_5d")
    details = []
    if info.get("pivot") is not None:
        details.append(_text(f"Pivot：{float(info['pivot']):g} 元｜0.3% 突破價：{float(info['pivot'])*1.003:.4f} 元",color=C_MUTED))
    if threshold is not None:
        details.append(_text(f"當前分時成交量門檻：{float(threshold):,.0f} 張",color=RED,weight="bold"))
    for key,label,suffix in (("change_pct","漲跌幅","%"),("vol_ratio","量比","x"),("volume_zhang","目前成交量"," 張")):
        if key == "volume_zhang" and cumulative is not None:
            details.append(_text(f"累積成交量：{float(cumulative):,.0f} 張",color=RED,weight="bold"))
        elif key == "vol_ratio" and ratio5 is not None:
            details.append(_text(f"目前量能倍率：{float(ratio5):.2f} 倍",color=RED,weight="bold"))
        elif key == "vol_ratio" and event.get(key) is not None:
            details.append(_text(f"原始前5日量比：{event[key]}{suffix}",color=RED,weight="bold"))
        elif key == "volume_zhang" and cumulative is None and event.get(key) is not None:
            details.append(_text(f"累積成交量：{float(event[key]):,.0f} 張",color=RED,weight="bold"))
        elif key not in ("volume_zhang", "vol_ratio") and event.get(key) is not None:
            details.append(_text(f"{label}：{event[key]}{suffix}",color=RED,weight="bold"))
    if required14 is not None:
        details.append(_text(f"前5日均量1.4倍參考：{float(required14):,.1f} 張",color=C_MUTED))
        if info.get("volume_14_reached") is True:
            details.append(_text("已達原1.4倍參考量（非觸發條件）",color=C_MUTED))
        elif info.get("volume_14_remaining_zhang") is not None:
            details.append(_text(f"距原1.4倍參考量尚差：{float(info['volume_14_remaining_zhang']):,.1f} 張（非觸發條件）",color=C_MUTED))
    if info.get("original_analyzer_just_broke") is not None:
        details.append(_text("原始1.4倍VCP確認：" + ("是" if info["original_analyzer_just_broke"] else "否"),color=C_MUTED))
    contents.extend(details)
    if event.get("osc_label"):
        contents.append(_text(str(event["osc_label"]),color=RED,weight="bold"))
    for label in event.get("indicator_labels") or []:
        contents.append(_text(str(label),color=ORANGE if ("黃金交叉" in str(label) or "準備交叉" in str(label)) else RED,weight="bold"))
    contents.extend([
        {"type":"box","layout":"vertical","backgroundColor":ORANGE,"cornerRadius":"lg",
         "paddingAll":"md","margin":"xl","contents":[
            {"type":"text","text":"◆  VCP 突破確認","size":"md","weight":"bold","color":"#FFFFFF","align":"center"}]},
        {**_text(f"◷  VCP 辨識成立  {str(event['recognition_time'])[:5]}",color=C_MUTED), "align":"center"},
        {"type":"separator","color":C_BORDER,"margin":"xl"},
        {"type":"box","layout":"horizontal","contents":[
            {"type":"text","text":"辨識訊號・僅供參考","size":"xxs","color":C_MUTED,"flex":1},
            {"type":"text","text":"Trade Smart | Your Edge","size":"xxs","color":C_MUTED,"align":"end","flex":1}]}
    ])
    result["altText"] = f"VCP 突破｜{event['name']} {event['stock_id']}｜Pivot {pivot:g}"
    return result
