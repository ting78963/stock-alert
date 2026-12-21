"""Import immutable production receipt objects, using actual acquisition time."""
from datetime import datetime, timezone
import uuid

def import_receipt(archive, receipt, *, received_at=None):
    if receipt.get("schema") != "money_flow_delivery_receipt_v1":
        raise ValueError("unsupported receipt schema")
    source,kind=receipt["source"],receipt["kind"]
    if (source,kind) not in {("VCP","signal"),("VCP","eod"),("F15","eod"),("AI","signal"),("AI","research"),("RPT","eod")}:
        raise ValueError("unsupported receipt source")
    retry=receipt["retry"]
    if str(uuid.UUID(retry))!=retry:
        raise ValueError("invalid operation id")
    offset,total,msgs=receipt["offset"],receipt["total"],receipt["messages"]
    if not isinstance(offset,int) or not isinstance(total,int) or not isinstance(msgs,list) or not 1<=len(msgs)<=5 or not 0<=offset<total or offset+len(msgs)>total:
        raise ValueError("invalid page range")
    if kind=="signal" and (not receipt["symbol"] or (source!="AI" and (offset!=0 or total!=1))):
        raise ValueError("invalid signal")
    if kind=="research" and (source!="AI" or not receipt["symbol"]):
        raise ValueError("invalid research identity")
    if kind=="eod" and receipt["symbol"] is not None:
        raise ValueError("report must not track symbols")
    received_at = received_at or datetime.now(timezone.utc)
    return [archive.capture(event_id=f"{source}:{retry}:{offset+i+1}", source=source,kind=kind,
                  symbol=receipt["symbol"],trade_day=receipt["trade_day"],
                  signal_at=receipt["signal_at"],published_at=receipt["published_at"],received_at=received_at,
                  flex=msg,context={**receipt["context"],"page":offset+i+1,"total_pages":total,"retry":retry})
            for i,msg in enumerate(msgs)]
