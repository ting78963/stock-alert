"""Offline RSS/PSS delta in the existing Worker process. No market calls or Gmail."""
import gc
import json
from pathlib import Path
import statistics
import sys
import threading
import time
from datetime import timedelta

def memory():
    stats={}
    for line in Path("/proc/self/smaps_rollup").read_text().splitlines():
        k,_,v=line.partition(":")
        if k in ("Rss","Pss"):stats[k]=round(int(v.split()[0])/1024,3)
    return stats

def make_fixture(dir,n,report_n):
    from .test_integration import Integration
    t=Integration()
    t.setUpClass();t.root=dir;t.close_report(report_n)
    for i in range(n):
        t.live(str(2000+i),("P1","A","B","C")[i%4])

def run(dir,n,baseline=False):
    # App imports only, no worker main/startup or external service I/O.
    import production_worker_v1
    from datetime import datetime,timezone
    gc.collect()
    before=memory()
    roots=dir
    result={}
    errors=[]
    def consumer():
        try:
            from .worker import Worker,Ledger,stamp
            from .transport import Gmail,TOKEN_URL,SCOPE
            from urllib.parse import unquote
            assert n>0
            mem=[]
            c={"sent":0,"token":0}
            class FakeResponse:
                def __init__(self,value):self.value=value
                def __enter__(self):return self
                def __exit__(self,*_):return None
                def read(self,*_):return json.dumps(self.value).encode()
            def http(req,timeout):
                if req.full_url==TOKEN_URL:
                    c["token"]+=1
                    return FakeResponse({"access_token":"simulated","expires_in":3600,"scope":SCOPE})
                elif unquote(req.full_url)=="https://gmail.googleapis.com/gmail/v1/users/benchmark@gmail.com/messages/send":
                    c["sent"]+=1
                    mem.append(memory())
                    return FakeResponse({"id":f"synthetic-{c['sent']}"})
                raise AssertionError("unexpected network")
            from unittest.mock import patch
            act=stamp("2026-12-14T09:00:00+08:00")
            now=stamp("2026-12-14T16:00:00+08:00")
            ledger=Ledger(dir/".bench.sqlite",act)
            w=Worker(roots,roots/"vcp",ledger,Gmail("benchmark@gmail.com","benchmark@gmail.com","x","y","z"),act)
            active=[]
            with patch("urllib.request.urlopen",side_effect=http):
                for i in range((n+100)//4+2):
                    start=time.thread_time()
                    count=w.poll(now+timedelta(seconds=15*i))
                    if count==0:break
                    active.append((time.thread_time()-start)*1000)
                assert c["sent"]>=n
                interval=[]
                for _ in range(10):
                    start=time.thread_time()
                    assert w.poll(now+timedelta(hours=1))==0
                    interval.append((time.thread_time()-start)*1000)
            after=memory()
            peak={k:max([before[k],after[k]]+[x[k] for x in mem]) for k in before}
            result.update(count=c["sent"],token=c["token"],peak=peak,steady=after,
                          active_cpu_ms_median=round(statistics.median(active),2),
                          idle_cpu_ms_median=round(statistics.median(interval),2))
        except BaseException as e:errors.append(e)
    if not baseline:
        th=threading.Thread(target=consumer)
        th.start();th.join()
        if errors:raise errors[0]
    print(json.dumps(dict(before=before,**result)))

if __name__=="__main__":
    mode=sys.argv[1];dir=Path(sys.argv[2]);n=int(sys.argv[3])
    if mode=="fixture":make_fixture(dir,n,int(sys.argv[4]))
    else:run(dir,n,mode=="baseline")
