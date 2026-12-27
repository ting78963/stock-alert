"""Frozen exploratory policy. Hamilton discretionary decisions remain external."""
from fractions import Fraction
from decimal import Decimal
import hashlib,json
VERSION='dot-market-v2-exploration'
RULES=dict(version=VERSION,lot=1000,max_symbols=2,max_shares_per_symbol=2000,
    risk_budget_cents=1000000,reward_risk_num=3,reward_risk_den=2,
    market_down_slots=1,volume_rule='prior_volume_at_least_prior_20_mean',
    timing='provisional intraday SMA from prior closes plus signal price',
    source_availability='historical prior daily availability UNKNOWN',
    hamilton_manual=['overhead pressure','stop risk and upside room','staged sizing',
                     'MA defense','limit-up continuation','weakness exit'])
def fingerprint():
    return hashlib.sha256(json.dumps(RULES,sort_keys=True,separators=(',',':')).encode()).hexdigest()
def value(x):return Fraction(str(x))
def screen(history,day,price):
    # Filter before sorting or inspecting values so future rows never affect the result.
    past=sorted((r for r in history if r['day']<day),key=lambda r:r['day'])
    if price is None or len(past)<20 or len({r['day'] for r in past})!=len(past):
        return dict(status='UNKNOWN',reason='前 20 個交易日或訊號價格不足')
    past=past[-20:]
    try:
        close=[value(r['close']) for r in past];high=[value(r['high']) for r in past]
        vol=[value(r['volume_zhang']) for r in past];px=value(price)
        if min(close+high+[px])<=0 or min(vol)<0:raise ValueError()
        prev={n:sum(close[-n:])/n for n in (3,5,10,20)}
        live={n:(sum(close[-(n-1):])+px)/n for n in prev}
    except (KeyError,ValueError,ZeroDivisionError,TypeError):return dict(status='UNKNOWN',reason='歷史欄位不足')
    gates=dict(price_above_ma20=px>live[20],ma_bull=live[5]>live[10]>live[20],
               ma_rising=all(live[n]>prev[n] for n in prev))
    return dict(status='PASS' if all(gates.values()) else 'FAIL',gates=gates,
        ma={str(n):str(v) for n,v in live.items()},stop=str(live[20]),target=str(max(high)),
        volume_ok=vol[-1]>=sum(vol)/20,prior_close=str(close[-1]),
        availability='UNKNOWN',basis='prior dated bars and received signal price')
def dota_entry(s,price,market_up):
    if s.get('status')!='PASS':return ('SKIP',0,s.get('reason','均線條件未通過'))
    if market_up is None:return ('SKIP',0,'大盤前期資料不足')
    if not s['volume_ok']:return ('SKIP',0,'前日量低於前 20 日均量')
    px=value(price);stop=value(s['stop']);target=value(s['target'])
    risk=px-stop;reward=target-px
    if risk<=0 or reward*RULES['reward_risk_den']<risk*RULES['reward_risk_num']:
        return ('SKIP',0,'探索假設的風險報酬比不足')
    qty=min(RULES['lot'],int(Fraction(RULES['risk_budget_cents'],100)/risk)//1000*1000)
    return ('BUY',qty,'均線、前日量及探索風險規則通過') if qty else ('SKIP',0,'一張超過探索風險預算')
def hamilton_screen(s):
    if s.get('status')=='UNKNOWN':return dict(status='UNKNOWN',reason=s['reason'])
    if s.get('status')!='PASS':return dict(status='RULE_FAIL',gates=s.get('gates'))
    return dict(status='REVIEW_REQUIRED',gates=s['gates'],manual=RULES['hamilton_manual'])
def dota_manage(history,day,qty):
    past=sorted((r for r in history if r['day']<day),key=lambda r:r['day'])
    if len(past)<20:return ('SKIP',0,'歷史不足，維持持股並標記 UNKNOWN')
    c=[value(r['close']) for r in past[-20:]]
    m5=sum(c[-5:])/5;m10=sum(c[-10:])/10;m20=sum(c)/20
    if c[-1]<m20:return ('SELL',qty,'前日收盤跌破 MA20，依探索規則出場')
    if c[-1]<m10:return ('SELL',min(qty,1000),'前日收盤低於 MA10，依探索規則減碼或出場')
    if qty<2000 and c[-1]>m5>m10>m20:
        return ('BUY',1000,'前日均線延續多頭，依探索規則加碼')
    return ('SKIP',0,'前日均線未觸發探索出場條件，續抱')
def hamilton_instruction(review,signal_id,at):
    # Operator supplied Hamilton instruction, never inferred from price or future data.
    if not review:return None
    from datetime import datetime
    try:
        if review['signal_id']!=signal_id or review['approved_by']!='Hamilton' or not review['version']:return None
        if datetime.fromisoformat(review['available_at'])>datetime.fromisoformat(at):return None
        if review['action'] not in ('BUY','SELL','SKIP') or type(review['shares']) is not int:return None
        if (review['action']=='SKIP' and review['shares']!=0) or (review['action']!='SKIP' and review['shares']<=0):return None
        if review['action']=='BUY' and not all(review.get(k) is True for k in ('overhead_reviewed','risk_reviewed','sizing_reviewed')):return None
        return (review['action'],review['shares'],review['reason'])
    except (KeyError,ValueError,TypeError):return None
