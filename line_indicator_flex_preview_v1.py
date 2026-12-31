"""Preview-only augmentation of existing P1/A/B/C Flex card.

No I/O, no sends, no changes to signal event or retry identity.
Call enrich_preview(base_flex, indicators) on a copy of the original card.
"""
from copy import deepcopy
from line_recognition_banner_v1 import is_recognition_banner_text

ORANGE="#E67E22"
GRAY="#8A8F98"
RED="#DC2626"
GREEN="#16A34A"
WINE="#801B2B"
WHITE="#FFFFFF"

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
    return result

def advantage_lines(indicators):
    if not isinstance(indicators,dict):return []
    lines=[]
    if indicators.get("strong_buy") is True:
        lines.append(_text("🔥 強勢辨識訊號 🔥"))
    quality=indicators.get("quality")
    if isinstance(quality,dict) and quality.get("status")=="EVALUATED":
        hint=quality.get("hint")
        if hint in ("core","six_advantage"):
            six=hint=="six_advantage"
            lines.append(_text("六項優勢" if six else "💎 四項優勢"))
            descriptions=(
                ("站上20MA・OSC正值上揚・週KD多頭上揚",
                 "無均線壓力・10–11點辨識・漲幅4～5%") if six else
                ("站上20MA・OSC正值上揚",
                 "週KD多頭上揚・無均線壓力"))
            for value in descriptions:
                lines.append({"type":"text","text":value,"size":"xxs",
                              "color":"#FFFFFF" if six else GRAY,
                              "wrap":True,"margin":"xs"})
    return lines

def _special_palette(node):
    if isinstance(node,list):
        for child in node:_special_palette(child)
    elif isinstance(node,dict):
        colors={"#B4232C":"#FFFFFF","#1F2328":"#FFFFFF",
                "#8A8F98":"#DDB7BE","#676C75":"#E4C8CD",
                "#ECEDEF":"#A9515E","#D9A400":"#F4D69B",
                ORANGE:"#F4D69B",RED:"#FFFFFF",GREEN:"#9CE6B5"}
        if node.get("color") in colors:node["color"]=colors[node["color"]]
        if node.get("backgroundColor")=="#981B25":
            if any(is_recognition_banner_text(child) for child in node.get("contents",[])):
                # Keep the recognition banner legible on the wine card.
                node["backgroundColor"]="#FFFFFF"
                for child in node["contents"]:
                    if is_recognition_banner_text(child):
                        child["color"]="#B91C1C"
                        for span in child["contents"]:
                            span["color"]="#B91C1C"
                return
            else:
                node["backgroundColor"]="#FFFFFF"
                for child in node.get("contents",[]):
                    if child.get("type")=="text":child["color"]="#801B2B"
        for child in node.get("contents",[]):_special_palette(child)

def enrich_preview(base_flex,indicators):
    """Preserve base card geometry; insert advantage panel before technical indicators."""
    flex=deepcopy(base_flex)
    body=flex["contents"]["body"]["contents"]
    lines=indicator_lines(indicators)
    advantages=advantage_lines(indicators)
    if not lines and not advantages:return flex
    target=next((i for i,x in enumerate(body)
                 if x.get("type")=="box" and x.get("backgroundColor")=="#981B25"),None)
    if target is None:raise ValueError("existing buy action not found; no enrichment")
    panels=[]
    if advantages:
        panels.append({"type":"separator","color":"#ECEDEF","margin":"lg"})
        panels.append({"type":"box","layout":"vertical","margin":"md","contents":advantages})
        if lines:panels.append({"type":"separator","color":"#ECEDEF","margin":"lg"})
    if lines:panels.append({"type":"box","layout":"vertical","margin":"lg","contents":lines})
    body[target:target]=panels
    quality=indicators.get("quality") if isinstance(indicators,dict) else None
    if isinstance(quality,dict) and quality.get("status")=="EVALUATED":
        if quality.get("hint")=="six_advantage":
            flex["contents"]["body"]["backgroundColor"]=WINE
            _special_palette(flex["contents"]["body"])
        elif quality.get("hint")=="core":
            _split_core_card(flex)
    return flex

def _split_core_card(flex):
    card_body=flex["contents"]["body"]
    contents=card_body["contents"]
    heading_index=next((i for i,node in enumerate(contents)
                        if node.get("type")=="text"
                        and str(node.get("text", "")).startswith("歷史回測區間")),None)
    stats_index=next((i for i,node in enumerate(contents)
                      if node.get("type")=="box" and node.get("layout")=="horizontal"
                      and any(child.get("type")=="box" and child.get("contents")
                              and child["contents"][0].get("text")=="統計基準"
                              for child in node.get("contents",[]))),None)
    explanation_index=next((i for i,node in enumerate(contents)
                            if node.get("type")=="text"
                            and node.get("text")=="最大延伸為15日內歷史樣本最大幅度之平均值"),None)
    if heading_index is None or stats_index is None:
        raise ValueError("existing history statistics section not found")
    if heading_index >= stats_index:
        raise ValueError("history statistics section order is invalid")
    if explanation_index is not None and stats_index >= explanation_index:
        raise ValueError("history statistics explanation order is invalid")
    # The wine-to-white background change separates the sections visually;
    # drop only the separator directly below the description.
    if heading_index > 0 and contents[heading_index - 1].get("type") == "separator":
        del contents[heading_index - 1]
        heading_index -= 1
    upper,lower=contents[:heading_index],contents[heading_index:]
    top={"type":"box","layout":"vertical","backgroundColor":WINE,
         "paddingAll":"xl","paddingBottom":"md","contents":upper}
    _special_palette(top)
    bottom={"type":"box","layout":"vertical","backgroundColor":WHITE,
            "paddingAll":"xl","paddingTop":"md","contents":lower}
    card_body["backgroundColor"]=WHITE
    card_body["paddingAll"]="none"
    card_body["spacing"]="none"
    card_body["contents"]=[top,bottom]
