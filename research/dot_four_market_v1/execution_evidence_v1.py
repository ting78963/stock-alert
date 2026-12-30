"""Validate an already source-verified execution record. No price inference.

References must be checked by the source custodian before calling this adapter.
Ordinary prints and aggregate bid/ask counts do not meet this contract.
"""
from engine import at, cents, ts
from governance_v1 import require

PROXY_MODEL = "REGULAR_PRICE_INTEGER_SHARES_V1"


def execution_evidence(row, observed_at, now):
    observed_at = ts(observed_at)
    require(observed_at <= ts(now), "future observation")
    if row.get("proxy_model") == PROXY_MODEL:
        require(all(row.get(k) for k in ("source_ref", "source_record_id", "price_evidence_ref",
                                         "status_evidence_ref")), "missing proxy evidence")
        require(row.get("regular_market") is True and row.get("limit_locked") is False
                and row.get("halted") is False, "proxy execution unavailable")
        require(row.get("symbol") and row.get("day") and row.get("phase") in ("D0", "OPEN")
                and row.get("action") in ("BUY", "SELL"), "proxy identity")
        market, known = ts(row["market_at"]), ts(row["available_at"])
        require(market <= known <= observed_at, "proxy source clock")
        if row["phase"] == "D0":
            require(row.get("signal_id") and (row.get("sequence_complete") is True
                    or row.get("selection_basis") == "FIRST_LOCALLY_OBSERVED")
                    and row.get("sequence_evidence_ref")
                    and at(row["day"], "09:00:00") <= market < at(row["day"], "13:30:00"),
                    "first proxy price sequence unknown")
        else:
            require(market == at(row["day"], "09:00:00"), "opening proxy time")
        cents(row["price"])
        return dict(row, lot_type="PROXY_INTEGER", market_at=market,
                    source_available_at=known, available_at=observed_at,
                    execution_label="代理模擬成交")
    require(all(row.get(k) for k in ("source_ref", "source_record_id", "execution_evidence_ref",
                                     "lot_evidence_ref", "status_evidence_ref")), "missing proof")
    require(row.get("phase") in ("D0", "OPEN") and row.get("action") in ("BUY", "SELL"),
            "phase or action")
    require(row.get("symbol") and row.get("day") and row.get("lot_type") in ("ODD", "REGULAR"),
            "lot identity")
    require(type(row.get("executable_shares")) is int and row["executable_shares"] > 0
            and row.get("limit_locked") is False and row.get("halted") is False,
            "execution unavailable")
    require(row["lot_type"] != "REGULAR" or row["executable_shares"] >= 1000, "lot size")
    market, source_known = ts(row["market_at"]), ts(row["available_at"])
    require(market <= source_known <= observed_at, "source clock")
    if row["phase"] == "D0":
        require(row.get("signal_id") and row.get("sequence_complete") is True
                and row.get("sequence_evidence_ref"), "first-price sequence unknown")
        require(at(row["day"], "09:00:00") <= market < at(row["day"], "13:30:00"),
                "D0 session")
    else:
        require(market == at(row["day"], "09:00:00"), "opening evidence")
    cents(row["price"])
    return dict(row, market_at=market, source_available_at=source_known, available_at=observed_at)
