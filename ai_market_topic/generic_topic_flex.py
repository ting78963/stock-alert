"""Research-only adapter. Structural checks are not semantic verification."""
import re
from urllib.parse import urlsplit

FIELDS=("core_topics","recent_catalysts","products_technologies","industry_applications","future_growth","commercial_progress")
def adapt(raw,items):
    issues=[]
    clean={k:[] for k in FIELDS}
    def norm(s): return re.sub(r"\s+","",s).casefold()
    def check(e,keys):
        if not isinstance(e,dict) or any(not isinstance(e.get(k),str) or not e[k].strip() for k in keys): return False
        ids=e.get("evidence_ids")
        if not isinstance(ids,list) or not ids or any(type(i)!=int or not 1<=i<=len(items) for i in ids): return False
        source=norm(" ".join(items[i-1].get("title","")+" "+items[i-1].get("snippet_for_analysis",items[i-1].get("snippet","")) for i in ids))
        prose=" ".join(e[k] for k in keys)
        if re.search(r"股價|漲停|技術分析",prose): return False
        return all(norm(n) in source for n in re.findall(r"\d+(?:\.\d+)?(?:\s*[%％億元萬])?",prose))
    for k in FIELDS:
        entries=raw.get(k)
        if not isinstance(entries,list):
            issues.append(k+":schema"); continue
        keys=("name",) if k=="core_topics" else ("name","detail") if k in ("products_technologies","industry_applications") else ("detail","stage") if k=="commercial_progress" else ("detail",)
        seen=set()
        for e in entries:
            if not check(e,keys):
                issues.append(k+":evidence"); continue
            if k=="recent_catalysts" and not all(items[i-1].get("evidence_kind")=="recent_news" for i in e["evidence_ids"]):
                issues.append("recent_catalysts:not_recent_news"); continue
            key=norm(e[keys[0]])
            if key in seen: continue
            seen.add(key)
            entry={x:e[x] for x in keys}
            entry["evidence_ids"]=list(dict.fromkeys(e["evidence_ids"]))
            if k=="recent_catalysts":
                entry["metrics"]=[]
                for m in e.get("metrics",[]) if isinstance(e.get("metrics"),list) else []:
                    if check(m,("label","value","note")) and all(items[i-1].get("evidence_kind")=="recent_news" for i in m["evidence_ids"]): entry["metrics"].append(m)
                    else: issues.append("metric:evidence")
            clean[k].append(entry)
    return clean,issues

def build_flex(stock_id,company_name,english_name,retrieved_at,data,items):
    navy="#243D56"; gray="#626873"
    def t(s,size="sm",color=navy,**kw): return dict(type="text",text=s,size=size,color=color,wrap=True,**kw)
    def b(c,layout="vertical",**kw): return dict(type="box",layout=layout,contents=c,**kw)
    def pairs(entries):
        return [b(entries[i:i+2]+([dict(type="box",layout="vertical",contents=[],flex=1)] if len(entries[i:i+2])==1 else []),"horizontal",spacing="sm") for i in range(0,len(entries),2)]
    def links(entries):
        ids=list(dict.fromkeys(i for e in entries for i in e["evidence_ids"]))
        result=[]
        for i in ids:
            item=items[i-1]; url=item.get("url","")
            if urlsplit(url).scheme!="https" or not urlsplit(url).netloc: continue
            name=item.get("source") or urlsplit(url).netloc
            name={"money.udn.com":"經濟日報","udn.com":"聯合新聞網","news.cnyes.com":"鉅亨網","www.moneydj.com":"MoneyDJ","moneydj.com":"MoneyDJ","tw.news.yahoo.com":"Yahoo新聞","cmnews.com.tw":"CMoney","readmo.cmoney.tw":"CMoney"}.get(name,name)
            if any(x.get("action",{}).get("label")==name[:40] for x in result): continue
            if result: result.append(t("・","xs",gray,flex=0))
            result.append(t(name,"xs","#71869C",flex=0,decoration="underline",action=dict(type="uri",label=name[:40],uri=url)))
            if len(result)>=3: break
        return [b(result,"horizontal",spacing="xs")] if result else []
    rows=[]
    topics=data["core_topics"][:4]
    if topics:
        rows += [t("核心題材","xs",gray),b([b([t(e["name"],"xs",align="center")],backgroundColor="#EAF0F6",cornerRadius="sm",paddingAll="5px") for e in topics],"horizontal",spacing="xs")]
    recent=data["recent_catalysts"]
    future=data["future_growth"]
    apps=data["industry_applications"][:4]
    if recent:
        rows += [dict(type="separator"),b([t("近期利多","md",weight="bold"),t("近期事件","xs",gray,align="end")],"horizontal")]
        metrics=[m for e in recent for m in e["metrics"]][:2]
        rows += pairs([b([t(m["label"],"xs",gray),t(m["value"],"xl","#C51926",weight="bold"),t(m["note"],"xs",gray)]) for m in metrics])
        rows += [t(e["detail"]) for e in recent[:2]]
        rows += links(recent[:2]+metrics)
    if future or apps:
        rows += [dict(type="separator"),b([t("未來成長動能" if future else "產業應用","md",weight="bold"),t("產業布局" if future else "應用場景","xs",gray,align="end")],"horizontal")]
        rows += [t(e["detail"]) for e in future[:2]]
        rows += pairs([b([t(e["name"],weight="bold"),t(e["detail"],"xs",gray)],backgroundColor="#F0F2F5",cornerRadius="md",paddingAll="10px",spacing="sm") for e in apps])
        rows += links(future[:2]+apps)
    if not rows: rows=[t("目前無足夠產業研究證據","sm",gray)]
    header=[b([t("AI 市場題材研究","sm","#FFFFFF"),t(retrieved_at,"xs","#D5E2F0",align="end")],"horizontal"),t(stock_id+" "+company_name,"xxl","#FFFFFF",weight="bold")]
    if english_name: header.append(t(english_name,"sm","#D5E2F0"))
    return dict(type="flex",altText=("市場題材研究｜"+stock_id+" "+company_name)[:400],contents=dict(type="bubble",size="mega",header=b(header,backgroundColor=navy,paddingAll="16px"),body=b(rows,spacing="md",paddingAll="16px"),footer=b([t(s,"xs",gray,align="center") for s in ("近期新聞 × 公司公開資訊","市場題材研究・非交易建議","新聞題材不代表股價因果")],backgroundColor="#F0F2F5")))
