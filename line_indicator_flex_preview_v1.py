"""Preview-only augmentation of existing P1/A/B/C Flex card.

No I/O, no sends, no changes to signal event or retry identity.
Call enrich_preview(base_flex, indicators) on a copy of the original card.
"""
from copy import deepcopy

ORANGE="#E67E22"
GRAY="#8A8F98"
RED="#DC2626"
GREEN="#16A34A"
WINE="#801B2B"
WHITE="#FFFFFF"
LIGHT_SEPARATOR="#D99AA3"

def _text(value,color=ORANGE):
    return {"type":"text","text":value,"size":"xs","weight":"bold",
            "color":color,"wrap":True,"margin":"sm"}

def indicator_lines(indicators):
    """Only render computed, non-null values. Do not imply missing data is zero."""
    if not isinstance(indicators,dict):return []
    result=[]
    osc=indicators.get("osc")
    if isinstance(osc,(float,int)) and not isinstance(osc,bool):
        delta=indicators.get("osc_delta")
        arrow="━" if delta is None or delta==0 else ("▲" if delta>0 else "▼")
        color=GRAY if delta is None or delta==0 else (RED if delta>0 else GREEN)
        result.append(_text(f"OSC {osc:+.2f} {arrow}（盤中估算）",color))
    wk=indicators.get("weekly_kd")
    if wk=="prepare":result.append(_text("週KD✦ 準備黃金交叉"))
    elif wk=="golden_cross":result.append(_text("週KD✦ 黃金交叉"))
    ma=indicators.get("ma_cross_day")
    if ma in (1,2,3,4,5):result.append(_text(f"5、20MA✦ 黃金交叉 Day{ma}"))
    elif indicators.get("ma_prepare") is True:result.append(_text("5、20MA✦ 準備交叉"))
    if indicators.get("ma20_first_above") is True:
        result.append(_text("20MA✦ 今日站上"))
    if indicators.get("strong_buy") is True:
        result.append(_text("🔥 強勢買進訊號 🔥"))
    quality=indicators.get("quality")
    if isinstance(quality,dict) and quality.get("status")=="EVALUATED":
        if quality.get("hint")=="six_advantage":
            result.append(_text("💎 六項優勢符合"))
        elif quality.get("hint")=="core":
            result.append(_text("⭐ 四項核心符合"))
    return result

def enrich_preview(base_flex,indicators):
    """Insert in SAME card immediately above existing buy action; preserve all else."""
    flex=deepcopy(base_flex)
    body=flex["contents"]["body"]["contents"]
    lines=indicator_lines(indicators)
    if lines:
        target=next((i for i,x in enumerate(body)
                     if x.get("type")=="box" and x.get("backgroundColor")=="#981B25"),None)
        if target is None:raise ValueError("existing buy action not found; no enrichment")
        panel={"type":"box","layout":"vertical","margin":"lg","contents":lines}
        body.insert(target,panel)

    quality=indicators.get("quality") if isinstance(indicators,dict) else None
    if not isinstance(quality,dict) or quality.get("status")!="EVALUATED":
        flex["contents"]["body"]["backgroundColor"]=WHITE
        return flex
    if quality.get("six_advantage") is True:
        card_body=flex["contents"]["body"]
        card_body["backgroundColor"]=WINE
        _recolor(card_body,WHITE,LIGHT_SEPARATOR)
        return flex
    if quality.get("core") is True:
        _split_core_card(flex)
    else:
        flex["contents"]["body"]["backgroundColor"]=WHITE
    return flex


def _recolor(node,text_color,separator_color):
    if not isinstance(node,dict):return
    if node.get("type")=="text":node["color"]=text_color
    elif node.get("type")=="separator":node["color"]=separator_color
    for child in node.get("contents",[]):_recolor(child,text_color,separator_color)


def _split_core_card(flex):
    card_body=flex["contents"]["body"]
    contents=card_body["contents"]
    stats_index=next((i for i,node in enumerate(contents)
                      if node.get("type")=="box" and node.get("layout")=="horizontal"
                      and any(child.get("type")=="box" and child.get("contents")
                              and child["contents"][0].get("text")=="目標漲幅"
                              for child in node.get("contents",[]))),None)
    if stats_index is None:raise ValueError("existing statistics section not found")
    upper,lower=contents[:stats_index],contents[stats_index:]
    top={"type":"box","layout":"vertical","backgroundColor":WINE,
         "paddingAll":"xl","contents":upper}
    _recolor(top,WHITE,LIGHT_SEPARATOR)
    bottom={"type":"box","layout":"vertical","backgroundColor":WHITE,
            "paddingAll":"xl","contents":lower}
    card_body["backgroundColor"]=WHITE
    card_body["paddingAll"]="none"
    card_body["spacing"]="none"
    card_body["contents"]=[top,bottom]
