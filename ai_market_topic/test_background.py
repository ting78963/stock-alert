import unittest
import threading
from unittest.mock import patch
from .background import ResearchWorker

class BackgroundTests(unittest.TestCase):
    def test_disabled(self):
        with patch.dict("os.environ",{"AI_MARKET_TOPIC_ENABLED":"0"}):
            w=ResearchWorker(lambda r: None)
            self.assertFalse(w.submit("2330","台積電"))
            self.assertIsNone(w.thread)

    def test_nonblocking_and_failure_isolation(self):
        started=threading.Event()
        release=threading.Event()
        delivered=threading.Event()
        def research(code,*args):
            if code=="bad":
                started.set()
                if not release.wait(3): raise RuntimeError("timeout")
                raise RuntimeError("test failure")
            return {"flex":{"type":"flex"},"clean":{"core_topics":[1]}}
        w=ResearchWorker(lambda r: delivered.set(),research=research,capacity=1)
        with patch.dict("os.environ",{"AI_MARKET_TOPIC_ENABLED":"1"}):
            try:
                self.assertTrue(w.submit("bad","test"))
                self.assertTrue(started.wait(2))
                self.assertTrue(w.submit("good","test"))
                self.assertFalse(w.submit("overflow","test"))
            finally:
                release.set()
            self.assertTrue(delivered.wait(3))

if __name__=="__main__": unittest.main()
