"""Report-only metrics and fixed-quantity price sensitivity."""
import json
from engine import CAPITAL, fee

def extra_metrics(marks,rows):
    eq=[m["equity_cents"] for _,m in marks]
    valid=bool(eq) and all(v is not None and v>0 for v in eq)
    exposure=[m["invested_cents"]/m["equity_cents"] for _,m in marks] if valid else []
    basis_days=sum(sum(p["basis_cents"] for p in m["positions"]) for _,m in marks)
    costs=gross=0
    for r in rows:
        if r["status"]!="SIMULATED_FILL":continue
        v=json.loads(r["detail"]);costs+=v["cost_cents"];gross+=v["price_cents"]*v["shares"]
    net=eq[-1]-CAPITAL if valid else None
    peak=CAPITAL;dd=0
    if valid:
        for v in eq:peak=max(peak,v);dd=max(dd,(peak-v)/peak)
    return dict(net_return_on_invested=None if not basis_days or net is None else net/(basis_days/max(1,len(marks))),
        mean_exposure=sum(exposure)/len(exposure) if exposure else None,
        max_exposure=max(exposure) if exposure else None,capital_days_cents=basis_days,
        return_per_capital_day=None if not basis_days or net is None else net/basis_days,
        return_over_drawdown=None if not dd or net is None else (net/CAPITAL)/dd,
        transaction_cost_cents=costs,cost_fraction_of_turnover=None if not gross else costs/gross,
        sector_exposure="UNKNOWN",group_exposure="UNKNOWN")

def sensitivity(m,marks,fills):
    """Reprice the same quantities and decisions. No mutation of the source ledger."""
    from datetime import datetime,timedelta,timezone
    tz=timezone(timedelta(hours=8))
    out={}
    for scenario,buy,sell in (("all_minus_1pct",-1,-1),("all_plus_1pct",1,1),("adverse_1pct",1,-1)):
        cash=CAPITAL;delta=0;changes={};feasible=True
        for r in sorted(fills,key=lambda x:(x["result_at"],x["id"])):
            v=json.loads(r["detail"]);q=v["shares"];px=v["price_cents"];side=r["action"]
            sign=buy if side=="BUY" else sell
            altered=max(1,round(px*(100+sign)/100))
            new_fee=fee(altered*q,side)
            old_delta=v["cash_delta_cents"]
            new_delta=(-altered*q if side=="BUY" else altered*q)-new_fee
            cash+=new_delta
            if cash<0:feasible=False
            delta+=new_delta-old_delta
            day=datetime.fromisoformat(r["result_at"]).astimezone(tz).date().isoformat()
            changes[day]=delta
        adjusted=[];delta=0
        for day,mark in marks:
            if day in changes:delta=changes[day]
            eq=mark["equity_cents"]
            adjusted.append(None if eq is None else eq+delta)
        peak=CAPITAL;dd=0
        for eq in adjusted:
            if eq is None:continue
            peak=max(peak,eq);dd=max(dd,(peak-eq)/peak)
        usable=bool(fills) and feasible and adjusted and all(v is not None for v in adjusted)
        out[scenario]=dict(status="OK" if usable else "N/A",cash_feasible=feasible,
            final_equity_cents=adjusted[-1] if usable else None,
            return_pct=(adjusted[-1]/CAPITAL-1)*100 if usable else None,
            max_drawdown_pct=dd*100 if usable else None)
    return out


def counterfactuals(m,a,rows,bars):
    """Same-horizon, report-only proxies. Missing prices remain UNKNOWN."""
    from datetime import datetime
    from engine import TZ, cents
    def close(sym,day):
        found=[b for b in bars if b.get("symbol")==sym and b.get("day")==day
               and b.get("source_ref") and b.get("available_at")]
        if len(found)!=1:return None
        try:
            from engine import ts,at
            if ts(found[0]["available_at"])<at(day,"13:30:00"):return None
            return cents(found[0]["close"])
        except (KeyError,ValueError,TypeError):return None
    byid={r["id"]:r for r in rows}
    rotations=[]
    for row in m.db.execute("SELECT payload FROM dot_journal WHERE account=? AND kind='rotation_review' ORDER BY seq",(a,)):
        v=json.loads(row[0]);sid=v["signal_id"]
        sell=byid.get(f"{a}:rotation_sell:{sid}"); buy=byid.get(f"{a}:rotation_buy:{sid}")
        item={"old":v["old_symbol"],"new":v["new_symbol"],"signal_id":sid,"status":"UNKNOWN"}
        start=v.get("original_cycle_day")
        if start in m.days:
            i=m.days.index(start)+7
            if i<len(m.days) and sell and buy and sell["status"]==buy["status"]=="SIMULATED_FILL":
                day=m.days[i];oldpx=close(v["old_symbol"],day);newpx=close(v["new_symbol"],day)
                if oldpx and newpx:
                    s=json.loads(sell["detail"]);b=json.loads(buy["detail"])
                    oldgross=oldpx*s["shares"];newgross=newpx*b["shares"]
                    forgone=oldgross-fee(oldgross,"SELL")-s["cash_delta_cents"]
                    gained=newgross-fee(newgross,"SELL")+b["cash_delta_cents"]
                    item.update(status="PROXY",horizon=day,old_hold_gain_cents=forgone,
                        new_gain_cents=gained,incremental_cents=gained-forgone,
                        released_cents=s["cash_delta_cents"],invested_cents=-b["cash_delta_cents"],
                        extra_cost_cents=s["cost_cents"]+b["cost_cents"])
        rotations.append(item)
    adds=[]
    for r in rows:
        intent=json.loads(r["intent"])
        if r["action"]!="BUY" or "健康回檔" not in intent.get("reason",""):continue
        item={"id":r["id"],"symbol":r["symbol"],"status":"UNKNOWN"}
        if r["status"]=="SIMULATED_FILL":
            v=json.loads(r["detail"]);d=datetime.fromisoformat(r["result_at"]).astimezone(TZ).date().isoformat()
            if d in m.days and m.days.index(d)+7<len(m.days):
                end=m.days[m.days.index(d)+7];px=close(r["symbol"],end)
                if px:
                    gross=px*v["shares"]
                    item.update(status="PROXY",horizon=end,vs_cash_cents=gross-fee(gross,"SELL")+v["cash_delta_cents"],
                                vs_new_signal="UNKNOWN")
        adds.append(item)
    return {"rotation":rotations,"health_pullback_add":adds}

