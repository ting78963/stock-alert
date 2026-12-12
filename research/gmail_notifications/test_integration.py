from collections import Counter
from datetime import datetime,timedelta
from email import policy
from email.parser import BytesParser
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event,Thread
from unittest import TestCase
from unittest.mock import patch
import base64
import json
import subprocess
import sys
import urllib.error

from research.gmail_flex_preview.preview import fixtures
from research.gmail_flex_preview.eod_preview import sample_report
from .messages import fields
from .transport import Gmail, SendFailure, TokenFailure, SCOPE, TOKEN_URL
from .worker import Ledger, Worker, run, stamp

ACT=stamp("2026-12-14T09:00:00+08:00")
NOW=stamp("2026-12-14T16:00:00+08:00")
DAY="2026-12-14"
ADDR="unit@gmail.com"

def write(path,obj):
    path.parent.mkdir(exist_ok=True,parents=True)
    path.write_text(json.dumps(obj,ensure_ascii=False),encoding="utf-8")

class Provider:
    def __init__(self,fail=None):
        self.fail=fail
        self.messages=[]
        self.posts=0
        self.refreshes=0
        self.clock=0

    def http(self,url,body,headers):
        if url==TOKEN_URL:
            self.refreshes+=1
            if self.fail=="refresh": raise RuntimeError("refresh unavailable")
            return dict(access_token="token-test",expires_in=3600,scope=SCOPE)
        assert url=="https://gmail.googleapis.com/gmail/v1/users/unit%40gmail.com/messages/send"
        self.posts+=1
        if self.fail=="network":raise TimeoutError()
        if isinstance(self.fail,int):
            raise urllib.error.HTTPError(url,self.fail,"test",None,None)
        if self.fail=="malformed":return {}
        self.messages.append(BytesParser(policy=policy.default).parsebytes(
            base64.urlsafe_b64decode(json.loads(body)["raw"])))
        return {"id":f"mock-{self.posts}"}

    def transport(self):
        return Gmail(ADDR,ADDR,"id","secret","refresh",http=self.http,clock=lambda:self.clock)

class Integration(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cards,cls.v=fixtures()

    def setUp(self):
        self.tmp=TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.vroot=self.root/"vcp_b_line"
        self.path=self.root/"test.sqlite3"
        self.ledger=Ledger(self.path,ACT)
        self.addCleanup(self.ledger.db.close)

    def worker(self,provider,ledger=None):
        return Worker(self.root,self.vroot,ledger or self.ledger,provider.transport(),ACT)

    def live(self, sid="6752",cls="P1",**values):
        event=dict(schema="b_signal_event_v2" if cls=="P1" else "b_signal_event_v1",
                   date=DAY,stock_id=sid,stock_name="示例股票",signal_class=cls,
                   recognition_time="10:42:00",live_known_time="10:42:00",
                   line_sent_at_utc="2026-12-14T02:42:24+00:00",line_sent=True,
                   recognition_price=115,recognition_gain_pct=5,recognition_source="SURGE",
                   line_flex_v3_snapshot=self.cards[cls],internal_secret="NEVER_SEND")
        event.update(values)
        write(self.root/"b_live_runner_v2_p1"/event["date"]/sid/
              ("p1_signal_event.json" if cls=="P1" else "signal_event.json"),event)

    def close_report(self,n=6,confirm=True):
        report=dict(sample_report(n),date=DAY)
        write(self.root/"f15_eod"/f"{DAY}.json",report)
        if confirm:
            write(self.root/"f15_eod"/"sent_registry.json",{"dates":{DAY:{
                "sent_at_taipei":f"{DAY}T15:29:00+08:00","total":n}}})
        return report

    def test_confirmed_live_and_eod_only_all_types_use_fixed_addresses_and_fields(self):
        provider=Provider(); w=self.worker(provider)
        for i,cls in enumerate(("P1","A","B","C")):self.live(str(6752+i),cls)
        write(self.vroot/f"{DAY}.json",{"v":dict(self.v,date=DAY,recognition_time="10:42:00",
               signal_class="VCP",schema="vcp_signal_event_v1",line_sent=True,
               line_success_at_taipei=f"{DAY}T10:43:00+08:00")})
        self.live("6799","P1",line_sent=False)
        self.live("6800","B",recognition_time="08:42:00",live_known_time="08:42:00")
        self.live("6801","A",date="2026-12-13")
        self.close_report(confirm=False)
        for _ in range(2):w.poll(NOW)
        self.assertEqual(provider.posts,5)
        self.close_report()
        w.poll(NOW);w.poll(NOW)
        self.assertEqual(provider.posts,6)
        self.assertEqual(provider.refreshes,1)
        self.assertEqual(len(set(str(m["Message-ID"]) for m in provider.messages)),6)
        roles=set()
        for m in provider.messages:
            self.assertEqual(str(m["To"]),ADDR); self.assertEqual(str(m["From"]),ADDR)
            self.assertFalse(list(m.iter_attachments()))
            payload=m.get_body(preferencelist=("plain",)).get_content()
            self.assertNotIn("NEVER_SEND",payload)
            self.assertNotIn("訊號等級：VCP",payload)
            self.assertIn("公開狀態：—",payload)
            if "[強勢選股盤後]" in str(m["Subject"]):
                self.assertIn("09:57/09:54",payload)
                self.assertEqual(payload.count("股票代號："),6)
            else:
                roles.update(l for l in payload.splitlines() if l.startswith("訊號等級："))
        self.assertEqual(roles,{f"訊號等級：{cls}" for cls in ("P1","A","B","C","V")})
        self.assertTrue(all("115.00" in m.get_body().get_content()
                            for m in provider.messages if "[強勢選股訊號]" in str(m["Subject"])))

    def test_pagination_contains_only_corresponding_rows_once(self):
        provider=Provider(); w=self.worker(provider)
        r=self.close_report(54)
        for _ in range(6):w.poll(NOW)
        self.assertGreater(len(provider.messages),1)
        names=Counter(l for m in provider.messages for l in m.get_body(preferencelist=("plain",)).get_content().splitlines()
                      if l.startswith("股票名稱："))
        self.assertEqual(names,Counter(f"股票名稱：{a['stock_name']}" for a in r["rows"]))
        self.assertTrue(all("/" in str(m["Subject"]) for m in provider.messages))

    def test_first_start_never_backfills_today_and_restart_keeps_cutoff(self):
        self.live()
        path=self.root/"new.sqlite"
        ledger=Ledger(path,NOW)
        provider=Provider()
        self.assertEqual(self.worker(provider,ledger).poll(NOW),0)
        ledger.db.close()
        ledger=Ledger(path,NOW+timedelta(minutes=10));self.addCleanup(ledger.db.close)
        self.live("9999","P1",recognition_time="16:01",live_known_time="16:01",
                  line_sent_at_utc=f"{DAY}T16:01:30+08:00")
        self.assertEqual(self.worker(provider,ledger).poll(NOW+timedelta(minutes=10)),1)

    def test_explicit_429_and_401_retries_are_bounded_and_token_refreshed(self):
        self.live()
        provider=Provider(429);w=self.worker(provider)
        w.poll(NOW);w.poll(NOW+timedelta(seconds=20))
        self.assertEqual(provider.posts,1)
        provider.fail=401
        t=NOW+timedelta(minutes=2);w.poll(t)
        self.assertEqual(provider.posts,2)
        provider.fail=None
        w.poll(t+timedelta(minutes=3));w.poll(t+timedelta(minutes=4))
        self.assertEqual((provider.posts,provider.refreshes,len(provider.messages)),(3,2,1))

    def test_oauth_failure_does_not_claim_and_can_resume_without_backfill(self):
        self.live()
        p=Provider("refresh");w=self.worker(p);w.poll(NOW)
        self.assertEqual(p.posts,0)
        self.assertEqual(self.ledger.db.execute("SELECT count(*) FROM mail").fetchone()[0],0)
        p.fail=None
        w.poll(NOW+timedelta(minutes=6));self.assertEqual(p.posts,1)

    def test_timeout_or_malformed_google_response_is_quarantined_on_restart(self):
        for index,fail in enumerate(("network","malformed",503,403)):
            with self.subTest(fail=fail):
                self.live(str(6700+index))
                p=Provider(fail); w=self.worker(p);w.poll(NOW)
                reopened=Ledger(self.path,NOW+timedelta(seconds=1))
                p.fail=None
                self.assertEqual(self.worker(p,reopened).poll(NOW+timedelta(minutes=2)),0)
                reopened.db.close()
                self.assertEqual(p.posts,1)
        self.assertEqual(dict(self.ledger.db.execute("select status,count(*) from mail group by status")),
                         {"uncertain":3,"rejected":1})

    def test_abrupt_process_exit_mid_send_is_not_retried_but_pending_is(self):
        self.live()
        p=Provider();w=self.worker(p)
        key=next(w.candidates(NOW))[0]
        self.live("6753")
        script="""import os, sys
from pathlib import Path
from research.gmail_notifications.worker import Ledger,stamp
a=stamp('2026-12-14T16:00:00+08:00')
l=Ledger(Path(sys.argv[1]),a)
l.claim(sys.argv[2],a.timestamp(),1)
os._exit(9)
"""
        r=subprocess.run([sys.executable,"-c",script,str(self.path),key],check=False)
        self.assertEqual(r.returncode,9)
        ledger=Ledger(self.path,NOW);self.addCleanup(ledger.db.close)
        self.assertEqual(self.worker(p,ledger).poll(NOW),1)
        self.assertEqual(ledger.db.execute("SELECT status FROM mail WHERE k=?",(key,)).fetchone()[0],"uncertain")

    def test_hanging_transport_isolated_in_background(self):
        self.live()
        started,release=Event(),Event()
        p=Provider()
        previous=p.http
        def hold(url,body,headers):
            if url!=TOKEN_URL:
                started.set()
                if not release.wait(3):raise TimeoutError
            return previous(url,body,headers)
        p.http=hold
        done=Event()
        def background():
            l=Ledger(self.path,NOW)
            try:self.worker(p,l).poll(NOW)
            finally:l.db.close();done.set()
        t=Thread(target=background,daemon=True);t.start()
        try:
            self.assertTrue(started.wait(2))
            # Simulated existing LINE callback and state write proceed while Gmail waits.
            self.live("6788")
            self.assertFalse(done.is_set())
        finally:
            release.set();t.join(4)
        self.assertTrue(done.is_set())

    def test_off_is_no_io_and_access_refreshes_after_token_expiry(self):
        with (patch.dict("os.environ",{"GMAIL_NOTIFICATIONS_ENABLED":"0"}),
              patch("research.gmail_notifications.worker.Path",side_effect=AssertionError("must not read"))):
            self.assertIsNone(run())
        p=Provider(); t=p.transport(); t.access(); p.clock=3650;t.access()
        self.assertEqual((p.refreshes,p.posts),(2,0))

    def test_missing_values_are_not_made_up_and_receive_fields_are_sanitized(self):
        f=fields(dict(signal_class="A",recognition_price=float("nan"),recognition_gain_pct=None),DAY)
        for s in ("辨識價格：—","當下漲幅：—","辨識來源：—","公開狀態：—"):self.assertIn(s,f)
