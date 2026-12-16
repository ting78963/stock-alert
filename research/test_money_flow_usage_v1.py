import unittest
from money_flow_usage_v1 import AttemptRecorder, observed_peak, NS

class UsageTest(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.rec = AttemptRecorder("worker","boot1",self.events.append,clock=lambda: 61*NS)
    def test_redacted_event_and_category(self):
        self.rec.record("https://api.fugle.tw/marketdata/v1.0/stock/intraday/trades/2330?key=SECRET")
        self.assertEqual(set(self.events[0]), {"source","session","sequence","at_ns","category"})
        self.assertEqual(self.events[0]["category"],"intraday")
        self.assertNotIn("SECRET",str(self.events))
        self.assertNotIn("2330",str(self.events))
    def test_non_fugle_ignored(self):
        self.assertFalse(self.rec.record("https://api.line.me/v2/bot/message/push"))
        self.assertEqual(self.rec.summary()["attempts"],0)
    def test_two_attempts_count_including_retry(self):
        u="https://api.fugle.tw/marketdata/v1.0/stock/snapshot/quotes/TSE"
        self.rec.record(u);self.rec.record(u)
        self.assertEqual(self.rec.summary()["attempts"],2)
    def test_sink_failure_not_propagated(self):
        def fail(_): raise OSError("sink unavailable")
        r=AttemptRecorder("worker","boot2",fail)
        self.assertFalse(r.record("https://api.fugle.tw/marketdata/v1.0/stock/intraday/quote/2330"))
        self.assertEqual(r.summary()["lost"],1)
    def sample(self):
        return [
          {"source":"a","session":"boot1","sequence":1,"at_ns":59*NS,"category":"snapshot"},
          {"source":"b","session":"boot2","sequence":1,"at_ns":60*NS,"category":"intraday"},
          {"source":"a","session":"boot3","sequence":1,"at_ns":61*NS,"category":"intraday"}]
    def sums(self):
        return [{"source":x["source"],"session":x["session"],"attempts":1,"lost":0}
                for x in self.sample()]
    def test_rolling_cross_minute_and_restart(self):
        r=observed_peak(self.sample(),self.sums(),start_ns=60*NS,end_ns=120*NS)
        self.assertEqual(r["observed_peak_all"],3)
        self.assertEqual(r["observed_peak_by_category"]["intraday"],2)
        self.assertEqual(r["allocatable_rpm"],0)
        self.assertFalse(r["live_authorized"])
    def test_gap(self):
        r=observed_peak(self.sample()[:-1],self.sums(),start_ns=60*NS,end_ns=120*NS)
        self.assertEqual(r["status"],"invalid_capture")
        self.assertIn("sequence_gap",r["issues"])
    def test_duplicate(self):
        r=observed_peak(self.sample()+self.sample()[:1],self.sums(),start_ns=60*NS,end_ns=120*NS)
        self.assertEqual(r["status"],"invalid_capture")
    def test_unmapped(self):
        events=self.sample();events[0]["category"]="other"
        r=observed_peak(events,self.sums(),start_ns=60*NS,end_ns=120*NS)
        self.assertIn("unmapped_endpoint",r["issues"])
    def test_skew(self):
        events=self.sample();events[0]["at_ns"]=1*NS
        r=observed_peak(events,self.sums(),start_ns=60*NS,end_ns=120*NS,clock_skew_bound_ns=NS)
        self.assertEqual(r["observed_peak_all"],3)
    def test_no_terminal_summary(self):
        r=observed_peak([],[],start_ns=60*NS,end_ns=120*NS)
        self.assertEqual(r["status"],"invalid_capture")
if __name__=="__main__": unittest.main()
