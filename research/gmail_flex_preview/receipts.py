"""Read-only projection of successful LINE receipts; no production integration."""
from a_vcp_flex_v1 import build_vcp_flex


def card_from_receipt(event):
    if event.get("line_sent") is not True:
        return None
    cls = event.get("signal_class")
    if cls in ("P1", "A", "B", "C"):
        card = event.get("line_flex_v3_snapshot")
        if (
            isinstance(card, dict)
            and card.get("type") == "flex"
            and isinstance(card.get("contents"), dict)
            and card["contents"].get("type") == "bubble"
        ):
            return card  # Use exactly the delivered card, not recomputed indicators.
    if cls == "VCP" and event.get("schema") == "vcp_signal_event_v1":
        try:
            if float(event["price"]) > float(event["pivot"]):
                return build_vcp_flex(event)  # Legacy incomplete receipts must not be filled with guesses.
        except (KeyError, ValueError, TypeError, OverflowError):
            return None
    return None
