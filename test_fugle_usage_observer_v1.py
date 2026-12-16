import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
import fugle_usage_observer_v1 as observer

class UsageObserverTest(unittest.TestCase):
    def test_default_off(self):
        with patch.dict(os.environ, {"FUGLE_USAGE_OBSERVE":"0"}):
            self.assertFalse(observer.install_from_env())
    def test_capture_real_urllib_events_without_network(self):
        with tempfile.TemporaryDirectory() as d:
            env = dict(os.environ, FUGLE_USAGE_OBSERVE="1", FUGLE_USAGE_DIR=d,
                       FUGLE_USAGE_SOURCE="test-worker")
            code = """
import urllib.request
import fugle_usage_observer_v1 as m
assert m.install_from_env()
assert m.install_from_env()
opener = urllib.request.build_opener()
def fake_open(req, data):
    from urllib.response import addinfourl
    from email.message import Message
    import io
    headers=Message()
    code=200
    if req.full_url.endswith('/redirect'):
        headers['Location']='https://api.fugle.tw/marketdata/v1.0/stock/intraday/quote/2330'
        code=302
    result=addinfourl(io.BytesIO(b''),headers,req.full_url,code)
    result.msg='OK'
    return result
opener._open = fake_open
for u in ('https://api.fugle.tw/marketdata/v1.0/stock/intraday/trades/2330?key=SECRET',
          'https://api.fugle.tw/marketdata/v1.0/stock/intraday/trades/2330?key=SECRET',
          'https://api.line.me/v2/bot/message/push',
          'https://api.fugle.tw/marketdata/v1.0/stock/snapshot/quotes/TSE',
          'https://api.fugle.tw/marketdata/v1.0/stock/intraday/redirect'):
    req=urllib.request.Request(u,headers={'X-API-KEY':'VERYSECRET'})
    opener.open(req)
"""
            subprocess.run([sys.executable,"-c",code],env=env,check=True,
                           capture_output=True)
            files=list(Path(d).glob("*.jsonl"))
            self.assertEqual(len(files),1)
            raw=files[0].read_text()
            self.assertNotIn("SECRET", raw)
            self.assertNotIn("2330", raw)
            rows=[json.loads(line) for line in raw.splitlines()]
            self.assertEqual([r["kind"] for r in rows],["start","attempt","attempt","attempt","attempt","attempt","end"])
            self.assertEqual([r["category"] for r in rows[1:6]],["intraday","intraday","snapshot","intraday","intraday"])
            self.assertEqual(rows[-1]["attempts"],5)
            self.assertEqual(rows[-1]["lost"],0)
    def test_log_mode_expires_and_redacts(self):
        env = dict(os.environ,FUGLE_USAGE_OBSERVE="1",FUGLE_USAGE_MODE="logs",
                   FUGLE_USAGE_SOURCE="test-web",FUGLE_USAGE_UNTIL_EPOCH=str(int(time.time())+3600))
        code = """
import sys
import fugle_usage_observer_v1 as m
assert m.install_from_env()
url='https://api.fugle.tw/marketdata/v1.0/stock/intraday/quote/2330?key=SECRET'
sys.audit('urllib.Request',url,None,{'X-API-KEY':'VERYSECRET'},'GET')
m._STATE.until_ns=0
sys.audit('urllib.Request',url,None,{},'GET')
sys.audit('urllib.Request',url,None,{},'GET')
print('normal stdout still open')
"""
        r=subprocess.run([sys.executable,"-c",code],env=env,check=True,capture_output=True,text=True)
        self.assertNotIn("SECRET",r.stdout)
        self.assertNotIn("2330",r.stdout)
        self.assertIn("normal stdout still open",r.stdout)
        rows=[json.loads(x.split(" ",1)[1]) for x in r.stdout.splitlines() if x.startswith("FUGLE_USAGE_V1 ")]
        self.assertEqual([x["kind"] for x in rows],["start","ready","attempt","end"])
        self.assertEqual(rows[-1]["reason"],"expired")
        self.assertEqual(rows[-1]["attempts"],1)
        self.assertEqual(rows[-1]["lost"],0)

    def test_requests_explicit_count_and_uncertainty(self):
        env=dict(os.environ,FUGLE_USAGE_OBSERVE="1",FUGLE_USAGE_MODE="logs",
                 FUGLE_USAGE_SOURCE="test-proxy",FUGLE_USAGE_UNTIL_EPOCH=str(int(time.time())+3600))
        code = """
import fugle_usage_observer_v1 as m
assert m.install_from_env()
m.record_requests_call('https://api.fugle.tw/marketdata/v1.0/stock/intraday/quote/2330')
m.record_requests_call('https://api.fugle.tw/marketdata/v1.0/stock/intraday/quote/2330')
m.mark_requests_uncertain()
"""
        r=subprocess.run([sys.executable,"-c",code],env=env,check=True,capture_output=True,text=True)
        rows=[json.loads(x.split(" ",1)[1]) for x in r.stdout.splitlines() if x.startswith("FUGLE_USAGE_V1 ")]
        self.assertEqual([x["kind"] for x in rows],["start","ready","attempt","attempt","coverage_warning","end"])
        self.assertEqual(rows[2]["transport"],"requests")
        self.assertEqual(rows[-1]["attempts"],2)
        self.assertEqual(rows[-1]["lost"],1)

    @unittest.skipUnless(hasattr(os,"fork"),"requires POSIX fork")
    def test_preloaded_parent_fork_child_has_own_session(self):
        env=dict(os.environ,FUGLE_USAGE_OBSERVE="1",FUGLE_USAGE_MODE="logs",
                 FUGLE_USAGE_SOURCE="test-fork",FUGLE_USAGE_UNTIL_EPOCH=str(int(time.time())+3600))
        code = """
import os
import fugle_usage_observer_v1 as m
assert m.install_from_env()
parent=m._STATE.session
pid=os.fork()
if pid==0:
    assert m._STATE.session != parent
    m.record_requests_call('https://api.fugle.tw/marketdata/v1.0/stock/intraday/quote/2330')
    m._STATE.close()
    os._exit(0)
_, status=os.waitpid(pid,0)
assert status==0
"""
        r=subprocess.run([sys.executable,"-c",code],env=env,check=True,capture_output=True,text=True)
        rows=[json.loads(x.split(" ",1)[1]) for x in r.stdout.splitlines() if x.startswith("FUGLE_USAGE_V1 ")]
        ready=[x for x in rows if x["kind"]=="ready"]
        attempts=[x for x in rows if x["kind"]=="attempt"]
        self.assertEqual(len(ready),2)
        self.assertEqual(len({x["session"] for x in ready}),2)
        self.assertEqual(len(attempts),1)
        self.assertEqual(attempts[0]["session"],ready[1]["session"])

    def test_log_mode_requires_bounded_expiry(self):
        env=dict(os.environ,FUGLE_USAGE_OBSERVE="1",FUGLE_USAGE_MODE="logs",
                 FUGLE_USAGE_SOURCE="test-web",FUGLE_USAGE_UNTIL_EPOCH="0")
        r=subprocess.run([sys.executable,"-c","import fugle_usage_observer_v1 as m; assert not m.install_from_env()"],
                         env=env,check=True,capture_output=True,text=True)
        self.assertNotIn("FUGLE_USAGE_V1",r.stdout)

    def test_bounded_fail_open(self):
        with tempfile.TemporaryDirectory() as d:
            o=observer._Observer(d,"test",max_bytes=1024)
            try:
                o.hook("urllib.Request",("https://api.fugle.tw/marketdata/v1.0/stock/intraday/quote/2330",))
                self.assertEqual(o.lost,1)
                self.assertTrue(o.stopped)
            finally:
                o.close()
    def test_write_failure_fail_open(self):
        with tempfile.TemporaryDirectory() as d:
            o=observer._Observer(d,"test")
            try:
                with patch("os.write",side_effect=OSError("disk full")):
                    o.hook("urllib.Request",("https://api.fugle.tw/marketdata/v1.0/stock/intraday/quote/2330",))
                self.assertEqual(o.lost,1)
                self.assertTrue(o.stopped)
            finally:
                o.close()
    def test_other_is_not_silent(self):
        self.assertEqual(observer._category("https://api.fugle.tw/unknown"),"other")
        self.assertIsNone(observer._category("https://api.line.me/"))
if __name__=="__main__": unittest.main()

