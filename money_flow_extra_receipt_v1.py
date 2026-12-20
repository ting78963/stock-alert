"""Optional post-success capture of existing report FLEX. Never sends a message."""
import os
from money_flow_delivery_receipt_v1 import capture_if_enabled

def capture_report(*, report_type, day, retry, messages):
    if os.environ.get("MONEY_FLOW_EXTRA_RECEIPTS_ENABLED") != "1":
        return False
    return capture_if_enabled(source="RPT", kind="eod", report_type=report_type,
                              day=day, retry=retry, messages=messages, total=len(messages))
