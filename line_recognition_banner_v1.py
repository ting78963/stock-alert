"""Formatting only: one LINE banner reused by Gmail's Flex renderer."""
import math

LABEL = "量化辨識"

def number(value):
    if isinstance(value, bool):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return v if math.isfinite(v) else None


def recognition_quote(price, previous_close):
    """Use the already-known recognition minute and previous close; no I/O."""
    price, previous_close = number(price), number(previous_close)
    price = price if price is not None and price > 0 else None
    gain = (price / previous_close - 1) * 100 if (
        price is not None and previous_close is not None and previous_close > 0
    ) else None
    return {"recognition_price": price, "recognition_gain_pct": number(gain)}


def is_recognition_banner_text(node):
    spans = node.get("contents") or []
    return node.get("type") == "text" and len(spans) == 4 and spans[0].get("text") == LABEL


def recognition_banner(price, gain, background):
    price, gain = number(price), number(gain)
    price_text = f"{price:.2f}" if price is not None and price > 0 else "—"
    if gain is None:
        gain_text = "—"
    else:
        gain = round(gain, 2)
        gain_text = f"{gain:+.2f}%" if gain != 0 else "0.00%"
    def span(text, size, weight):
        return {"type":"span","text":text,"size":size,"weight":weight,"color":"#FFFFFF"}
    return {"type":"box","layout":"vertical","backgroundColor":background,"cornerRadius":"lg",
            "paddingAll":"md","margin":"xl","contents":[
        {"type":"text","size":"md","align":"center","color":"#FFFFFF","wrap":False,
         "contents":[span(LABEL,"sm","regular"),span("\u2002"+price_text,"lg","bold"),
                     span("\u2002│\u2002","sm","regular"),span(gain_text,"lg","bold")]}]}
