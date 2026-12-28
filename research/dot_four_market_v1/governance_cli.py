"""Local governance operator. Reads a JSON request from stdin. Does not call AI or cloud."""
import argparse,json,sys
from pathlib import Path
from governance_v1 import Budget,Governance

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root",required=True);p.add_argument("--timeline",choices=["HISTORICAL","FORWARD"],required=True)
    p.add_argument("--account",choices=["A1","A2","B1","B2"],required=True)
    p.add_argument("operation",choices=["status","hypothesis","validate","approve","promote","share","receive_case",
                                      "reserve","message","close_discussion","artifact"])
    a=p.parse_args();root=Path(a.root);root.mkdir(parents=True,exist_ok=True)
    d=root/a.timeline;d.mkdir(exist_ok=True)
    budget=Budget(root/"budget.sqlite3");g=Governance(d/(a.account+".sqlite3"),a.timeline,a.account,budget)
    try:
        if a.operation=="status":
            result={"timeline":a.timeline,"account":a.account,"ai_execution":"BLOCKED_NO_AUTHORIZED_RUNNER",
                "counts":{k:len(g.list(a.account,k)) for k in ("hypothesis","validation","promotion","knowledge","reservation","message")}}
        else:
            req=json.load(sys.stdin)
            if a.operation=="hypothesis":result=g.hypothesis(req)
            else:result=getattr(g,a.operation)(a.account,**req)
        print(json.dumps(result,ensure_ascii=False))
    finally:g.close();budget.close()
if __name__=="__main__":main()
