"""Four isolated research accounts. No network or production order interfaces."""
import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from pathlib import Path
import sys

RESEARCH = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RESEARCH))
# Windows installations may lack the optional IANA database. Taiwan has no DST
# in the historical sample; scope the fallback to importing the legacy ledger.
import zoneinfo
_original_zoneinfo = zoneinfo.ZoneInfo
try:
    _original_zoneinfo("Asia/Taipei")
except zoneinfo.ZoneInfoNotFoundError:
    zoneinfo.ZoneInfo = lambda key: timezone(timedelta(hours=8)) if key=="Asia/Taipei" else _original_zoneinfo(key)
try:
    from money_flow_paper_v1 import PaperLedger
finally:
    zoneinfo.ZoneInfo = _original_zoneinfo

TZ = timezone(timedelta(hours=8))
CAPITAL = 100_000_000
ACCOUNTS = ("A1", "A2", "B1", "B2")
COST = {"version": "v2-common-assumption", "buy_bps": 15, "sell_bps": 45, "minimum_cents": 2000}
VERSION = "dot-four-v2"
RULES = {"version": VERSION, "B_slots": 5, "B_initial_cents": 5_000_000,
         "B_cumulative_cents": 10_000_000, "B_exit_age": 7,
         "A_initial_cents": 5_000_000, "A_slots": 5,
         "B_risk_proxy": "MA10 defense; overhead MA60/100 within 3%; risk <= 5%",
         "B_market_proxy": "close crosses below MA5/20; prioritize weakest, distance-based exploratory reduction",
    "B_stock_proxy": "close MA10 exit; MA5 crossing uses whole-cycle net PnL; profitable half, loss consider add",
    "execution": "D0 decision receive + 1 microsecond; earliest eligible proxy; daily close decision next open",
    "rotation": "new gates pass, held below MA5 above MA10; release only on confirmed proxy fill",
         "A_learning": "after 3 closed sales, next round size 40k/60k if net negative/positive",
         "A_research_slots": [3, 5, 7, 10],
         "status": "EXPLORATORY_NOT_HAMILTON_APPROVED", "cost": COST}

def canon(v):
    return json.dumps(v, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)

def digest(v):
    return hashlib.sha256(canon(v).encode()).hexdigest()

def ts(s):
    d = datetime.fromisoformat(s) if isinstance(s, str) else s
    if d.utcoffset() is None:
        raise ValueError("timezone required")
    return d.astimezone(timezone.utc).isoformat(timespec="microseconds")

def at(day, clock):
    return ts(day + "T" + clock + "+08:00")

def cents(x):
    n = Decimal(str(x)) * 100
    if not n.is_finite() or n <= 0 or n != n.to_integral_value():
        raise ValueError("invalid price")
    return int(n)

def fee(amount, action):
    return max(COST["minimum_cents"], (amount * COST["buy_bps" if action == "BUY" else "sell_bps"] + 9999) // 10000)

def affordable(budget, price, lot=1):
    if budget <= 0 or price <= 0 or lot <= 0:
        return 0
    lo, hi = 0, budget // (price * lot)
    while lo < hi:
        m = (lo + hi + 1) // 2
        amount = m * lot * price
        if amount + fee(amount, "BUY") <= budget:
            lo = m
        else:
            hi = m - 1
    return lo * lot

def brief_view(envelope, day, cutoff):
    """Only original archived content with pre-open availability is admissible."""
    if not envelope:
        return None
    try:
        if envelope["day"] != day or not envelope["source_ref"]:
            return None
        generated=ts(envelope["generated_at"])
        published, known = ts(envelope["published_at"]), ts(envelope["available_at"])
        if not envelope.get("version") or not generated<=published:
            return None
        if not published <= known <= cutoff < at(day, "09:00:00"):
            return None
        payload = envelope["payload"]
        if digest(payload) != envelope["sha256"]:
            return None
        target = payload["trend"]["waterline"]["target"]
        if type(target) not in (int, float) or not 0 <= target <= 100:
            return None
        return {"target_pct": target, "available_at": known, "source_ref": envelope["source_ref"],
                "sha256": envelope["sha256"], "version":envelope["version"], "generated_at":generated, "field": "trend.waterline.target"}
    except (ValueError, TypeError, KeyError):
        return None

def known_bars(bars, symbol, day, cutoff):
    rows = []
    for b in bars:
        if b.get("symbol") != symbol or b.get("day", day) >= day:
            continue
        try:
            if not b.get("source_ref") or ts(b["available_at"]) > cutoff:
                continue
            if ts(b["available_at"]) < at(b["day"], "13:30:00"):
                continue
            cents(b["close"])
            rows.append(b)
        except (ValueError, TypeError, KeyError):
            continue
    if len({b["day"] for b in rows}) != len(rows):
        raise ValueError("duplicate bar")
    return sorted(rows, key=lambda b: b["day"])

def features(rows, price):
    if price is None or len(rows) < 20:
        return {"status": "UNKNOWN", "reason": "可用時間可驗證的前20日資料不足"}
    c = [cents(b["close"]) for b in rows]
    ns = (3, 5, 10, 20)
    prev = {n: sum(c[-n:]) / n for n in ns}
    live = {n: (sum(c[-(n-1):]) + price) / n for n in ns}
    gates = {"above": all(price > live[n] for n in (5,10,20)),
             "bull": live[5] > live[10] > live[20],
             "rising": all(live[n] > prev[n] for n in ns)}
    overhead = [sum(c[-n:]) / n for n in (60,100) if len(c) >= n]
    return {"status": "PASS" if all(gates.values()) else "FAIL", "gates": gates,
            "ma": live, "prior_ma": prev, "overhead": overhead,
            "prior_close": c[-1], "prior_high20": max(c[-20:]),
            "prior_volume": rows[-1].get("volume_zhang")}

class FourMarket:
    def __init__(self, path, days, *, slots=5, version=VERSION):
        if slots not in (3,5,7,10) or days != sorted(set(days)) or not days:
            raise ValueError("invalid session calendar or research slot count")
        if path != ":memory:" and Path(path).exists():
            raise ValueError("preserve existing ledger; use a new file")
        self.days = days
        self.slots = slots
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.ledgers = {a: PaperLedger(SimpleNamespace(db=self.db), None, account=a,
                        capital_cents=CAPITAL, mode="offline_replay") for a in ACCOUNTS}
        self.db.executescript("""
        CREATE TABLE dot_config (id TEXT PRIMARY KEY, payload TEXT NOT NULL);
        CREATE TABLE dot_journal (seq INTEGER PRIMARY KEY, account TEXT NOT NULL,
            at TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL);
        CREATE TABLE dot_marks (account TEXT, day TEXT, payload TEXT, PRIMARY KEY(account,day));
        CREATE TABLE dot_versions (account TEXT, version TEXT, at TEXT, payload TEXT,
            PRIMARY KEY(account,version));
        CREATE TABLE dot_discussion (seq INTEGER PRIMARY KEY, account TEXT NOT NULL,
            at TEXT NOT NULL, author TEXT NOT NULL, payload TEXT NOT NULL);
        """)
        for table in ("paper_accounts","paper_decisions","paper_results","dot_config","dot_journal",
                      "dot_marks","dot_versions","dot_discussion"):
            for op in ("UPDATE","DELETE"):
                self.db.execute(f"CREATE TRIGGER immutable_{table}_{op} BEFORE {op} ON {table} "
                                "BEGIN SELECT RAISE(ABORT,'append only'); END")
        self.db.execute("INSERT INTO dot_config VALUES (?,?)", ("rules", canon({**RULES,"slots":slots})))
        self.db.execute("INSERT INTO dot_config VALUES (?,?)", ("created_at", ts(datetime.now(timezone.utc))))
        self.db.execute("INSERT INTO dot_config VALUES (?,?)", ("calendar",canon({"days":days,"slots":slots})))
        self.meta = {a: {} for a in ACCOUNTS}
        self.pending = {a: {} for a in ACCOUNTS}
        self.learn = {a: {"closed": 0, "net": 0, "budget": 5_000_000, "variant": "initial"} for a in ACCOUNTS}
        self.versions = {a: 1 for a in ACCOUNTS}
        for a in ACCOUNTS:
            self.db.execute("INSERT INTO dot_versions VALUES (?,?,?,?)",
                (a, self.version(a), ts(datetime.now(timezone.utc)), canon({"rules": RULES,
                 "slots": self.cap(a), "historical_commitment": "UNKNOWN", "initial": True})))
        self.db.commit()

    def version(self, a):
        return f"{a[0]}-{VERSION}-{self.versions[a]}"

    def cap(self, a):
        return 5 if a.startswith("B") else self.slots

    def journal(self, a, t, kind, payload):
        self.db.execute("INSERT INTO dot_journal(account,at,kind,payload) VALUES (?,?,?,?)",
                        (a, t, kind, canon(payload)))

    def state(self, a):
        return self.ledgers[a].account_state()

    def record(self, a, ident, t, symbol, action, qty, reason, evidence):
        intent = {"reason": reason, "strategy_version": self.version(a), **evidence}
        self.db.execute("INSERT INTO paper_decisions VALUES (?,?,?,?,?,?,?,?)",
            (a, ident, t, symbol, action, qty, canon(intent), canon(evidence)))
        if action == "SKIP":
            self.db.execute("INSERT INTO paper_results VALUES (?,?,?,?,?)",
                (a, ident, t, "NO_TRADE", canon({"symbol":symbol,"reason":reason})))
        return ident

    def result(self, a, ident, t, symbol, action, qty, price, proof, status):
        detail = {"symbol":symbol, "model":"historical_proxy", "proof":proof, "cost_model":COST["version"]}
        if proof and proof.get("proxy_model") == "REGULAR_PRICE_INTEGER_SHARES_V1":
            detail["model"] = "regular_price_integer_shares_proxy"
            detail["execution_label"] = "代理模擬成交"
        if status == "SIMULATED_FILL":
            state = self.state(a)
            amount = price * qty
            cost = fee(amount, action)
            delta = qty if action == "BUY" else -qty
            cash = (-amount if action == "BUY" else amount) - cost
            if state["cash_cents"] + cash < 0:
                status = "REJECTED_CAPITAL"
            elif state["positions"].get(symbol, 0) + delta < 0:
                status = "REJECTED_POSITION"
            else:
                detail.update(price_cents=price, shares=qty, cost_cents=cost,
                              cash_delta_cents=cash, share_delta=delta)
        self.db.execute("INSERT INTO paper_results VALUES (?,?,?,?,?)",
                        (a, ident, t, status, canon(detail)))
        self.journal(a,t,"result",{"id":ident,"status":status,**detail})
        return status

    def plan_entry(self, a, signal, t, rows, brief=None):
        day, sym, sid = signal["day"], signal["symbol"], signal["id"]
        if not a.endswith("2"):
            brief = None
        state = self.state(a)
        f = features(rows, signal.get("price_cents"))
        reason, budget = "", self.learn[a]["budget"] if a.startswith("A") else 5_000_000
        used = sum(v["spent"] for v in self.meta[a].values())
        if sym in state["positions"] or sym in self.pending[a]:
            reason = "已有持股或待處理決策"
        elif len(set(state["positions"]) | set(self.pending[a])) >= self.cap(a):
            reason = "持股名額已滿"
        elif a.startswith("A") and not (signal.get("price_cents") and signal.get("gain_pct") is not None and signal["gain_pct"] > 0):
            reason = "自主探索要求當時已知的正向辨識漲幅"
        elif a.startswith("B") and f["status"] != "PASS":
            reason = f.get("reason","均線條件未通過")
        elif a.startswith("B"):
            px = signal["price_cents"]
            risk = px - f["ma"][10]
            if risk <= 0 or risk > px * .05:
                reason = "探索代理的 MA10 停損風險超限"
            elif any(0 < m-px <= px*.03 for m in f["overhead"]):
                reason = "探索代理判定上方均線壓力接近"
            elif len(f["overhead"]) < 2:
                reason = "長期均線壓力資料 UNKNOWN"
            else:
                reason = "B 均線條件與探索風險代理通過"
        else:
            # The autonomous hypothesis does not cap upside at the old high.
            reason = "自主訊號動能代理通過；突破前高仍可參與"
        eligible = reason.startswith(("B 均線", "自主訊號"))
        baseline_action="BUY" if eligible else "SKIP"
        baseline_reason=reason
        if a.endswith("2") and brief is None:
            eligible=False
            reason="盤前簡報原文或可用時間 UNKNOWN，暫不新建倉"
        original = budget
        if brief and eligible:
            remaining = max(0, int(CAPITAL*brief["target_pct"]/100)-used)
            budget = min(budget, remaining)
            if budget <= COST["minimum_cents"]:
                eligible = False
                reason = "盤前簡報曝險上限無新增空間"
            elif budget < original:
                reason += "；依盤前建議持股比例縮減預算"
        budget = min(budget, state["cash_cents"])
        if budget <= COST["minimum_cents"]:
            eligible = False
            reason = "可用現金不足"
        ident = a+":"+sid
        evidence = {"signal_id":sid,"signal_at":signal.get("signal_at"),
            "published_at":signal.get("published_at"),"received_at":signal.get("received_at"),
            "decision_at":t,"features":f,"brief":brief,"baseline_budget":original,
            "baseline_action":baseline_action,"baseline_reason":baseline_reason,
            "budget":budget if eligible else 0,"mode":"D0","reason":reason}
        # The quantity is determined only when a verified proxy price is available.
        self.record(a,ident,t,sym,"BUY" if eligible else "SKIP",0,reason,evidence)
        self.journal(a,t,"plan",{"id":ident,"symbol":sym,"eligible":eligible,**evidence})
        if eligible:
            self.pending[a][sym] = {"id":ident,"action":"BUY","budget":budget,"day":day,
                                    "decision_at":t,"reason":reason}
        return eligible

    def execute(self, a, sym, t, proof):
        p = self.pending[a].get(sym)
        if not p:
            return "NO_PENDING"
        status = "UNKNOWN_OR_UNFILLED"
        price = qty = None
        try:
            if not proof or not proof.get("source_ref") or proof.get("symbol")!=sym or proof.get("action")!=p["action"] or proof["limit_locked"] is not False or proof["halted"] is not False:
                raise ValueError()
            market, known = ts(proof["market_at"]), ts(proof["available_at"])
            if not p["decision_at"] < market <= known <= t:
                raise ValueError()
            price = cents(proof["price"])
            proxy = proof.get("lot_type") == "PROXY_INTEGER"
            if proxy:
                from execution_evidence_v1 import execution_evidence, PROXY_MODEL
                if proof.get("proxy_model") != PROXY_MODEL:
                    raise ValueError()
                execution_evidence(proof, known, t)
                lot, liquidity = 1, None
            else:
                lot = {"ODD":1, "REGULAR":1000}[proof["lot_type"]]
                liquidity = proof["executable_shares"]
                if type(liquidity) is not int or liquidity <= 0:
                    raise ValueError()
            if p["action"] == "BUY":
                state=self.state(a)
                cap=p["budget"]
                if a.startswith("B"):
                    previous=self.meta[a].get(sym)
                    cap=min(cap,10_000_000-previous["spent"] if previous else 5_000_000)
                    if not previous and len(state["positions"])>=5:
                        cap=0
                qty = affordable(min(cap,state["cash_cents"]), price, lot)
                if qty <= 0 or (liquidity is not None and qty > liquidity):
                    status = "REJECTED_LIQUIDITY"
                else:
                    status = "SIMULATED_FILL"
            else:
                qty = p["qty"]
                if qty % lot or (liquidity is not None and qty > liquidity):
                    status = "REJECTED_LIQUIDITY"
                else:
                    status = "SIMULATED_FILL"
        except (KeyError, ValueError, TypeError, ArithmeticError):
            pass
        status = self.result(a,p["id"],t,sym,p["action"],qty or 0,price,proof,status)
        if status == "SIMULATED_FILL":
            if p["action"] == "BUY":
                amount = price*qty
                old = self.meta[a].get(sym)
                if old:
                    old["spent"] += amount + fee(amount,"BUY")
                else:
                    self.meta[a][sym] = {"day":p["day"],"spent":amount+fee(amount,"BUY"),
                                          "basis":amount+fee(amount,"BUY"),"shares":qty}
                if old:
                    old["basis"] += amount+fee(amount,"BUY")
                    old["shares"] += qty
            else:
                m = self.meta[a][sym]
                basis = m["basis"] * qty // m["shares"]
                pnl = price*qty-fee(price*qty,"SELL")-basis
                m["basis"] -= basis
                m["shares"] -= qty
                self.learn[a]["closed"] += 1
                self.learn[a]["net"] += pnl
                self.journal(a,t,"learning",{"symbol":sym,"realized_cents":pnl,"state":dict(self.learn[a])})
                if not m["shares"]:
                    del self.meta[a][sym]
            del self.pending[a][sym]
        elif p["action"] == "BUY":
            del self.pending[a][sym]
        else:
            # A failed exit remains pending; the next attempt gets a new decision.
            p["retry"] = True
        return status

    def manage(self, a, day, t, histories, index_rows, brief=None):
        if not a.endswith("2"):
            brief = None
        state = self.state(a)
        idx = sorted((r for r in index_rows if r.get("day",day)<day and r.get("source_ref")
                      and r.get("available_at") and ts(r["available_at"])<=t),
                     key=lambda r:r["day"])
        market_down = None
        if len(idx)>=20:
            close = [cents(r["close"]) for r in idx[-20:]]
            market_down = close[-1] < sum(close)/20
        ranked = []
        for sym, qty in state["positions"].items():
            rows = known_bars(histories,sym,day,t)
            strength = None if len(rows)<10 else cents(rows[-1]["close"])/(sum(cents(r["close"]) for r in rows[-10:])/10)
            ranked.append((strength if strength is not None else float("inf"),sym,qty,rows))
        exposure = sum(v["spent"] for v in self.meta[a].values())
        for rank, (_,sym,qty,rows) in enumerate(sorted(ranked)):
            if sym in self.pending[a]:
                continue
            m = self.meta[a][sym]
            age = self.days.index(day)-self.days.index(m["day"])
            action,n,reason,budget = "SKIP",0,"續抱，尚無可確認出場條件",0
            c = [cents(r["close"]) for r in rows]
            if a.startswith("B") and age>=7:
                action,n,reason = "SELL",qty,"D7 第八交易日出場，等待開盤執行"
            elif a.endswith("2") and brief and exposure>CAPITAL*brief["target_pct"]/100 and rank==0:
                action,n,reason = "SELL",max(1,qty//2),"盤前曝險目標低於目前投入，探索代理減碼最弱持股"
            elif a.startswith("B") and market_down and rank==0:
                action,n,reason = "SELL",max(1,qty//2),"大盤低於20MA，探索代理先減最弱持股一半"
            elif len(c)>=20 and c[-1]<sum(c[-(10 if a.startswith("B") or self.learn[a].get("variant")=="defensive" else 20):])/(10 if a.startswith("B") or self.learn[a].get("variant")=="defensive" else 20):
                action,n,reason = "SELL",qty,"前日收盤跌破防守均線，依代理規則出場"
            elif len(c)>=20 and not (a.endswith("2") and brief is None):
                ma5,ma10,ma20=sum(c[-5:])/5,sum(c[-10:])/10,sum(c[-20:])/20
                if a.startswith("B") and ma10<c[-1]<=ma5 and m["spent"]<10_000_000:
                    budget=min(10_000_000-m["spent"],state["cash_cents"])
                    if budget>COST["minimum_cents"]:
                        action,n,reason="BUY",0,"健康回檔且守住10MA，依剩餘額度加碼"
                elif a.startswith("A"):
                    if c[-1]<ma10:
                        action,n,reason="SELL",max(1,qty//2),"自主探索：跌破10MA先降低曝險"
                    elif self.learn[a].get("variant")!="defensive" and c[-1]>ma5>ma10>ma20 and m["spent"]<2*self.learn[a]["budget"]:
                        budget=min(self.learn[a]["budget"],state["cash_cents"])
                        if budget>COST["minimum_cents"]:
                            action,n,reason="BUY",0,"自主探索：趨勢延續，依預算分批加碼"
            if action=="BUY" and a.endswith("2"):
                if brief is None:
                    action,n,budget,reason="SKIP",0,0,"盤前簡報 UNKNOWN，暫不加碼"
                else:
                    budget=min(budget,max(0,int(CAPITAL*brief["target_pct"]/100-exposure)))
                    if budget<=COST["minimum_cents"]:
                        action,n,budget,reason="SKIP",0,0,"盤前曝險上限無加碼空間"
            ident=f"{a}:manage:{day}:{sym}"
            self.record(a,ident,t,sym,action,n,reason,{"age":age,"brief":brief,"market_down":market_down,
                         "budget":budget,"mode":"PRE_CLOSE"})
            if action != "SKIP":
                self.pending[a][sym] = dict(id=ident,action=action,qty=n,budget=budget,day=day,
                                          decision_at=t,reason=reason)
        self.db.commit()

    def post_close(self, a, day, t, histories):
        # Decisions based on today's completed close may execute only at the next open.
        for sym,qty in sorted(self.state(a)["positions"].items()):
            if sym in self.pending[a]:
                continue
            rows=known_bars(histories,sym,"9999-12-31",t)
            if len(rows)<20 or rows[-1]["day"]!=day:
                continue
            closes=[cents(r["close"]) for r in rows]
            n=10 if a.startswith("B") else 20
            if closes[-1]>=sum(closes[-n:])/n:
                continue
            ident=f"{a}:post:{day}:{sym}"
            reason="收盤後確認跌破防守均線，下一交易日開盤嘗試出場"
            self.record(a,ident,t,sym,"SELL",qty,reason,{"mode":"POST_CLOSE","data_available_at":rows[-1]["available_at"]})
            self.pending[a][sym]=dict(id=ident,action="SELL",qty=qty,day=day,decision_at=t,
                                      reason=reason,retry=True)

    def next_round(self, a, t):
        if not a.startswith("A"):
            return
        s=self.learn[a]
        if s["closed"]<3:
            return
        budget=4_000_000 if s["net"]<0 else 6_000_000 if s["net"]>0 else 5_000_000
        self.versions[a]+=1
        s["budget"]=budget
        s["variant"]="defensive" if s["net"]<0 else "trend_hold" if s["net"]>0 else "initial"
        payload={"learning":dict(s),"hypothesis":"依本帳戶已結算損益，下一輪調整預算及防守線；虧損時禁加碼",
                 "previous_version":self.versions[a]-1}
        self.db.execute("INSERT INTO dot_versions VALUES (?,?,?,?)",(a,self.version(a),t,canon(payload)))
        self.journal(a,t,"next_round_hypothesis",payload)
        self.db.commit()

    def import_learning(self, path):
        """Carry only each account's own finalized learning into a later round."""
        source=sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)
        source.execute("PRAGMA query_only=ON")
        try:
            last=source.execute("SELECT MAX(day) FROM dot_marks").fetchone()[0]
            if not last or last>=self.days[0]:
                raise ValueError("prior round must end before the new round")
            for a in ("A1","A2"):
                row=source.execute("""SELECT payload FROM dot_journal WHERE account=?
                    AND kind='next_round_hypothesis' ORDER BY seq DESC LIMIT 1""",(a,)).fetchone()
                if not row:continue
                data=json.loads(row[0]); learning=data["learning"]
                if not isinstance(learning,dict) or "budget" not in learning:continue
                self.learn[a]=dict(learning)
                self.versions[a]=2
                payload={"learning":dict(learning),"prior_round_end":last,
                         "prior_hypothesis_sha256":digest(data),"status":"EXPLORATORY_CARRY"}
                self.db.execute("INSERT INTO dot_versions VALUES (?,?,?,?)",
                    (a,self.version(a),at(self.days[0],"08:58:00"),canon(payload)))
                self.journal(a,at(self.days[0],"08:58:00"),"learning_import",payload)
            self.db.commit()
        finally:source.close()

    def close(self):
        self.db.commit()
        self.db.close()

