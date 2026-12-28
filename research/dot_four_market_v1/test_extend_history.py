import sqlite3
import tempfile
import unittest
from pathlib import Path
from policy_close_v2 import CloseMarket
from run_four import simulate
from test_four import fixture
from extend_history import extend

class ExtensionTests(unittest.TestCase):
    def test_only_new_sessions_and_original_unchanged(self):
        days,*_=fixture()
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);old=root/"old.db";surface=root/"surface.db";inp=root/"in";inp.mkdir()
            m=CloseMarket(old,days[:2])
            try:simulate(m,[],[],[],{},[])
            finally:m.close()
            d=sqlite3.connect(surface)
            d.execute("""CREATE TABLE events(event_id TEXT,source TEXT,kind TEXT,trade_day TEXT,
                symbol TEXT,signal_at TEXT,published_at TEXT,received_at TEXT,context_json TEXT)""")
            d.commit();d.close()
            self.assertEqual(extend(old,root/"new",days[2:3],surface,inp),0)
            for path,count in ((old,8),(root/"new"/"dot-four.sqlite3",12)):
                d=sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)
                try:self.assertEqual(d.execute("SELECT COUNT(*) FROM dot_marks").fetchone()[0],count)
                finally:d.close()
if __name__=="__main__":unittest.main()

