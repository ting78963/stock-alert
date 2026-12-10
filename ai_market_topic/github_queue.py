import os,json,re,urllib.request,uuid
from .service import research_stock

PREFIX="AI_TOPIC_QUEUE "
def api(path,method="GET",payload=None):
    req=urllib.request.Request("https://api.github.com/repos/"+os.environ["GITHUB_REPOSITORY"]+path,data=None if payload is None else json.dumps(payload).encode(),headers={"Authorization":"Bearer "+os.environ["GITHUB_TOKEN"],"Accept":"application/vnd.github+json","Content-Type":"application/json"},method=method)
    with urllib.request.urlopen(req,timeout=20) as r:
        return json.load(r)

def pending(state='open'):
    page=1
    while True:
        rows=api("/issues?state="+state+"&sort=created&direction=asc&per_page=100&page="+str(page))
        for row in rows:
            if "pull_request" not in row and row["title"].startswith(PREFIX):
                yield row
        if len(rows)<100: break
        page+=1

def close(row,reason):
    api("/issues/"+str(row["number"]),"PATCH",{"state":"closed","state_reason":reason})

def main():
    rows=list(pending())
    live=os.getenv('AI_MARKET_TOPIC_SEND_ENABLED','0')=='1'
    seen={row['title'][len(PREFIX):] for row in pending('closed')} if live else set()
    for row in rows:
        try:
            job=json.loads(row["body"])
            code=job["stock_id"]; day=job["signal_date"]; name=job["stock_name"]
            if not re.fullmatch(r"[0-9A-Za-z]{1,12}",code) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}",day) or not name or row["title"]!=PREFIX+day+":"+code: continue
            key=day+":"+code
            if key in seen:
                if live: close(row,'not_planned')
                continue
            result=research_stock(code,name)
            if result.get("error"): print("research failed",key); continue
            if not any(result["clean"].get(k) for k in ("core_topics","recent_catalysts","future_growth","industry_applications")): print("no displayable evidence",key); continue
            print("research completed",key)
            if not live: seen.add(key)
            if live:
                from .hook import deliver
                result['retry_key']=str(uuid.uuid5(uuid.NAMESPACE_URL,'stock-alert/ai-topic/'+key))
                deliver(result)
                seen.add(key)
                close(row,'completed')
        except Exception as exc:
            print("isolated queue failure",row["number"],type(exc).__name__)

if __name__=="__main__": main()
