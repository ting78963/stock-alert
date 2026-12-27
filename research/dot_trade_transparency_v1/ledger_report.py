"""Local read-only DOT reports and separate append-only discussion records."""
import argparse,sqlite3,json,hashlib,uuid
from pathlib import Path
from datetime import datetime,timezone,timedelta
from collections import defaultdict,deque
from fractions import Fraction

TPE=timezone(timedelta(hours=8))
ACCOUNTS=('DOTA','DOTB')
def ro(path):
    db=sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True)
    db.row_factory=sqlite3.Row
    db.execute('PRAGMA query_only=ON')
    return db
def local(s):
    return datetime.fromisoformat(s).astimezone(TPE).isoformat(timespec='seconds')
def day(s):return local(s)[:10]
def money(c):
    return 'UNKNOWN' if c is None else f'{float(c)/100:,.2f}'
def canonical(x):return json.dumps(x,ensure_ascii=False,sort_keys=True,separators=(',',':'))
def load_ledger(path):
    db=ro(path)
    try:
        accounts={r['account']:dict(r) for r in db.execute('SELECT * FROM paper_accounts ORDER BY account')}
        rows=[dict(r) for r in db.execute("""SELECT d.*,r.at AS result_at,r.status,r.detail
            FROM paper_decisions d LEFT JOIN paper_results r ON r.account=d.account AND r.id=d.id
            ORDER BY d.at,d.account,d.id""")]
        digest=hashlib.sha256(canonical([accounts,rows]).encode()).hexdigest()
        return accounts,rows,digest
    finally:db.close()
def references(roots):
    names={}
    for root in roots:
        for f in Path(root).rglob('*.json'):
            try:
                j=json.loads(f.read_bytes());i=j.get('identity',{})
                if i.get('stock_id') and i.get('stock_name'):names[str(i['stock_id'])]=i['stock_name']
            except (ValueError,AttributeError):continue
    return names
def prices(paths):
    out={}
    for p in paths:
        for r in json.loads(Path(p).read_text(encoding='utf-8-sig')):
            k=(r['symbol'],r['day'])
            if k in out and out[k]!=r:raise ValueError('conflicting price records')
            out[k]=r
    return out
def price_cents(v):
    from decimal import Decimal
    n=Decimal(str(v))*100
    if not n.is_finite() or n<=0 or n!=n.to_integral_value():raise ValueError('invalid price')
    return int(n)
REASONS={
 'first eligible signal in receipt order':'依實際收件順序，當時仍有持股名額',
 'position capacity':'已達同時持有或等待的檔數上限',
 'outside observed session':'收件時間不在本輪採用的交易時段',
 'already held or pending':'已持有或已有待處理決策',
 'hold':'依當輪規則續抱',
 'D2 reduce or exit':'依當輪 D2 規則減碼或出場',
 'D3 exit':'依當輪 D3 規則出場',
 'D1 exploratory add: D0 proxy below signal price':'D0 代理價低於訊號價，依探索規則加碼',
 'UNKNOWN: Hamilton strategy not confirmed':'Hamilton 核心策略尚未確認，無法做交易決策'
}
def reason(intent):
    x=intent.get('reason','UNKNOWN')
    return REASONS.get(x,x)
def report(ledger,out,price_paths,roots,discussion=None):
    accounts,rows,digest=load_ledger(ledger)
    names=references(roots); bars=prices(price_paths)
    days=sorted({day(r['at']) for r in rows}|{day(r['result_at']) for r in rows if r['result_at']})
    calendar_db=ro(ledger)
    try:
        if calendar_db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='exploration_marks'").fetchone():
            days=sorted(set(days)|{r[0] for r in calendar_db.execute('SELECT DISTINCT day FROM exploration_marks')})
    finally:calendar_db.close()
    out=Path(out)
    if out.exists():raise ValueError('output must be a new directory')
    out.mkdir(parents=True)
    all_details=[];summaries={}
    notes=read_notes(discussion,digest) if discussion and Path(discussion).exists() else []
    for account in ACCOUNTS:
        capital=accounts[account]['capital_cents']; cash=capital
        lots=defaultdict(deque);realized=Fraction(0);total_cost=0
        selected=[r for r in rows if r['account']==account]
        result_order=sorted((r for r in selected if r['result_at']),key=lambda r:(r['result_at'],r['id']))
        for r in selected:
            i=json.loads(r['intent']); detail=json.loads(r['detail']) if r['detail'] else {}
            all_details.append(dict(account=account,id=r['id'],symbol=r['symbol'],name=names.get(r['symbol'],'UNKNOWN'),
                decision_at=local(r['at']),result_at=local(r['result_at']) if r['result_at'] else None,
                action=r['action'],shares=r['shares'],status=r['status'] or 'PENDING',
                price_cents=detail.get('price_cents'),cost_cents=detail.get('cost_cents'),
                reason=reason(i),model=detail.get('model'),realized_cents=None))
        lookup={(x['account'],x['id']):x for x in all_details}
        daily=[]
        for d in days:
            for r in result_order:
                if day(r['result_at'])!=d or r['status']!='SIMULATED_FILL':continue
                v=json.loads(r['detail']);sym=r['symbol'];qty=v['shares'];px=v['price_cents'];fee=v['cost_cents']
                cash+=v['cash_delta_cents'];total_cost+=fee
                item=lookup[(account,r['id'])]
                before=sum(x[0] for x in lots[sym])
                item['action_label']=('加碼' if before else '買進') if r['action']=='BUY' else ('減碼' if qty<before else '賣出')
                if r['action']=='BUY':lots[sym].append([qty,Fraction(px*qty+fee,qty)])
                elif r['action']=='SELL':
                    remain=qty;basis=Fraction(0)
                    while remain:
                        if not lots[sym]:raise ValueError('sale exceeds recorded position')
                        n=min(remain,lots[sym][0][0]);basis+=n*lots[sym][0][1]
                        lots[sym][0][0]-=n;remain-=n
                        if not lots[sym][0][0]:lots[sym].popleft()
                    pnl=px*qty-fee-basis;realized+=pnl
                    lookup[(account,r['id'])]['realized_cents']=float(pnl)
            positions=[]
            for sym,queue in sorted(lots.items()):
                qty=sum(x[0] for x in queue)
                if not qty:continue
                b=bars.get((sym,d));close=price_cents(b['close']) if b else None
                basis=sum(n*p for n,p in queue);value=None if close is None else qty*close
                positions.append(dict(symbol=sym,name=names.get(sym,'UNKNOWN'),shares=qty,close_cents=close,
                    basis_cents=float(basis),value_cents=value,
                    unrealized_cents=None if value is None else float(value-basis),
                    hold_reason=next((reason(json.loads(r['intent'])) for r in reversed(selected)
                        if r['symbol']==sym and day(r['at'])<=d and r['action']=='SKIP'),
                        '已建立持股，尚無後續出場決策')))
            value=None if any(x['value_cents'] is None for x in positions) else sum(x['value_cents'] for x in positions)
            daily.append(dict(day=d,cash_cents=cash,positions=positions,equity_cents=None if value is None else cash+value,
                realized_cents=float(realized),cost_cents=total_cost))
        summaries[account]=daily
        sections=[f'# {account} 交易報告',f'帳本識別 {digest}',f'初始資金 {money(capital)} 元',
                  '本報告使用歷史價格代理，成交及歷史可用時間依原帳本證據狀態判讀。']
        for d in daily:
            sections.extend([f"## {d['day']}",f"現金 {money(d['cash_cents'])} 元，代理總資產 {money(d['equity_cents'])} 元，累計已實現 {money(d['realized_cents'])} 元"])
            decisions=[x for x in all_details if x['account']==account and x['decision_at'][:10]==d['day']]
            trades=[x for x in all_details if x['account']==account and x['result_at'] and x['result_at'][:10]==d['day'] and x['status']=='SIMULATED_FILL']
            sections.append('### 交易')
            if not trades:sections.append('本日無已記錄的代理成交。')
            for x in trades:
                act=x.get('action_label',x['action'])
                sections.append(f"- {x['symbol']} {x['name']} {act}，決策 {x['decision_at']}，代理結果 {x['result_at']}，每股 {money(x['price_cents'])} 元，{x['shares']} 股，成本 {money(x['cost_cents'])} 元，已實現 {money(x['realized_cents'])} 元。理由 {x['reason']}。識別 {x['id']}")
            sections.append('### 持股與續抱')
            if not d['positions']:sections.append('無持股。')
            for x in d['positions']:
                sections.append(f"- {x['symbol']} {x['name']}，{x['shares']} 股，收盤代理 {money(x['close_cents'])} 元，未實現代理 {money(x['unrealized_cents'])} 元。{x['hold_reason']}。")
            sections.append('### 決策與反思')
            for x in decisions:
                if x['status']!='SIMULATED_FILL':
                    sections.append(f"- {x['symbol']} {x['name']} {x['decision_at']} {x['action']}，{x['reason']}，狀態 {x['status']}。識別 {x['id']}")
            sections.append('反思須在本輪結束後另行記錄，後續討論不改寫交易。')
        completed=[x for x in all_details if x['account']==account and x['realized_cents'] is not None]
        sections.append('## 本輪交易反思')
        sections.append(f'已結束的賣出或減碼共 {len(completed)} 筆。')
        if completed:
            best=max(completed,key=lambda x:x['realized_cents']);worst=min(completed,key=lambda x:x['realized_cents'])
            sections.append(f"本輪最高已實現代理損益為 {best['symbol']} {money(best['realized_cents'])} 元。最低為 {worst['symbol']} {money(worst['realized_cents'])} 元。樣本不足時不推論策略優勢。")
        sections.append('## Hamilton 與 DOT 討論')
        for n in notes:
            if n['account']==account:sections.append(f"- {n['created_at']} {n['author']} {n['kind']} {n['decision_id']} {n['message']}")
        (out/(account+'.md')).write_text('\n\n'.join(sections)+'\n',encoding='utf8')
    (out/'decisions.json').write_text(json.dumps(dict(ledger_sha256=digest,decisions=all_details,
        daily=summaries,discussion=notes),ensure_ascii=False,indent=2),encoding='utf8')
    return digest
def note_db(path):
    path=Path(path)
    if path.exists():
        probe=ro(path)
        try:
            if probe.execute('PRAGMA application_id').fetchone()[0]!=0x44544E31:
                raise ValueError('existing file is not a DOT discussion database')
        finally:probe.close()
    db=sqlite3.connect(path)
    db.execute('PRAGMA application_id=1146375729')
    db.row_factory=sqlite3.Row
    db.executescript("""
    CREATE TABLE IF NOT EXISTS discussion(id TEXT PRIMARY KEY, ledger_sha256 TEXT NOT NULL,
      account TEXT NOT NULL, decision_id TEXT NOT NULL, author TEXT NOT NULL, kind TEXT NOT NULL,
      message TEXT NOT NULL, reply_to TEXT, created_at TEXT NOT NULL);
    CREATE TRIGGER IF NOT EXISTS discussion_no_update BEFORE UPDATE ON discussion
      BEGIN SELECT RAISE(ABORT,'append only'); END;
    CREATE TRIGGER IF NOT EXISTS discussion_no_delete BEFORE DELETE ON discussion
      BEGIN SELECT RAISE(ABORT,'append only'); END;
    """)
    return db
def read_notes(path,digest):
    db=ro(path)
    try:return [dict(r) for r in db.execute('SELECT * FROM discussion WHERE ledger_sha256=? ORDER BY created_at,id',(digest,))]
    finally:db.close()
def add_note(a):
    if Path(a.ledger).resolve()==Path(a.discussion).resolve():raise ValueError('separate discussion database required')
    _,rows,digest=load_ledger(a.ledger)
    if not any(r['account']==a.account and r['id']==a.decision for r in rows):raise ValueError('unknown decision')
    if a.author not in ('Hamilton',a.account):raise ValueError('author must match account or Hamilton')
    if a.kind=='approval' and a.author!='Hamilton':raise ValueError('only Hamilton may record approval')
    if a.kind=='response' and (a.author!=a.account or not a.reply_to):raise ValueError('response requires DOT and parent')
    if a.kind in ('opinion','approval') and a.author!='Hamilton':raise ValueError('Hamilton attribution required')
    if a.kind=='hypothesis' and a.author!=a.account:raise ValueError('hypothesis must be attributed to its DOT account')
    if a.kind=='approval' and not a.reply_to:raise ValueError('approval must reference a hypothesis')
    if not a.message.strip():raise ValueError('message required')
    db=note_db(a.discussion)
    try:
        if a.reply_to:
            parent=db.execute('SELECT * FROM discussion WHERE id=?',(a.reply_to,)).fetchone()
            if a.kind=='approval' and parent and parent['kind']!='hypothesis':raise ValueError('approval requires hypothesis')
            if a.kind=='response' and parent and parent['author']!='Hamilton':raise ValueError('response requires Hamilton message')
            if not parent or (parent['ledger_sha256'],parent['account'],parent['decision_id'])!=(digest,a.account,a.decision):
                raise ValueError('reply must reference same ledger, account and decision')
        ident=str(uuid.uuid4())
        db.execute('INSERT INTO discussion VALUES (?,?,?,?,?,?,?,?,?)',(ident,digest,a.account,a.decision,
            a.author,a.kind,a.message,a.reply_to,datetime.now(timezone.utc).isoformat()))
        db.commit();return ident
    finally:db.close()
def respond(a):
    _,rows,digest=load_ledger(a.ledger)
    notes=read_notes(a.discussion,digest)
    parent=next((n for n in notes if n['id']==a.reply_to),None)
    if not parent or parent['author']!='Hamilton' or parent['account']!=a.account:
        raise ValueError('Hamilton opinion for the same account required')
    row=next((r for r in rows if r['account']==a.account and r['id']==parent['decision_id']),None)
    if not row:raise ValueError('decision missing')
    from types import SimpleNamespace
    detail=json.loads(row['detail']) if row['detail'] else {}
    intent=json.loads(row['intent'])
    msg=a.message or (f"帳本記錄 {row['symbol']} 在 {local(row['at'])} 決定 {row['action']}，"
        f"數量 {row['shares']} 股。理由 {reason(intent)}。結果 {row['status'] or 'PENDING'}，"
        f"代理價格 {money(detail.get('price_cents'))} 元，成本 {money(detail.get('cost_cents'))} 元。"
        "此為依原帳本產生的說明。新假設需另開版本，不改寫本筆決策。")
    return add_note(SimpleNamespace(ledger=a.ledger,discussion=a.discussion,account=a.account,
        decision=parent['decision_id'],author=a.account,kind='response',message=msg,reply_to=a.reply_to))
def main():
    p=argparse.ArgumentParser(description=__doc__);sub=p.add_subparsers(dest='cmd',required=True)
    r=sub.add_parser('report');r.add_argument('--ledger',required=True);r.add_argument('--out',required=True)
    r.add_argument('--prices',action='append',default=[]);r.add_argument('--f15-root',action='append',default=[])
    r.add_argument('--discussion')
    n=sub.add_parser('note');n.add_argument('--ledger',required=True);n.add_argument('--discussion',required=True)
    n.add_argument('--account',choices=ACCOUNTS,required=True);n.add_argument('--decision',required=True)
    n.add_argument('--author',choices=('Hamilton','DOTA','DOTB'),required=True)
    n.add_argument('--kind',choices=('opinion','response','hypothesis','approval'),required=True)
    n.add_argument('--message',required=True);n.add_argument('--reply-to')
    q=sub.add_parser('respond');q.add_argument('--ledger',required=True);q.add_argument('--discussion',required=True)
    q.add_argument('--account',choices=ACCOUNTS,required=True);q.add_argument('--reply-to',required=True)
    q.add_argument('--message',help='optional supplied DOT response; default is a factual ledger explanation')
    a=p.parse_args()
    print(report(a.ledger,a.out,a.prices,a.f15_root,a.discussion) if a.cmd=='report'
          else respond(a) if a.cmd=='respond' else add_note(a))
if __name__=='__main__':main()
