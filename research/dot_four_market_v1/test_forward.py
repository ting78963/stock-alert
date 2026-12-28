"""Synthetic prospective-clock checks. No external requests."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import forward
from engine import at, digest
from test_four import fixture

class ForwardTests(unittest.TestCase):
    def test_tick_is_causal_idempotent_and_separate(self):
        days,bars,signals,proofs,briefs=fixture()
        day=days[0]
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); ledger=root/"forward.db"; surface=root/"source.db"; inp=root/"inputs";inp.mkdir()
            d=sqlite3.connect(surface)
            d.execute("""CREATE TABLE events(event_id TEXT,source TEXT,kind TEXT,trade_day TEXT,
              symbol TEXT,signal_at TEXT,published_at TEXT,received_at TEXT,context_json TEXT)""")
            d.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?)",("1","B","signal",day,"1000",
              at(day,"09:00:00"),at(day,"09:00:00"),at(day,"09:00:01"),
              json.dumps(dict(recognition_price=101.2,recognition_gain_pct=1.2))))
            d.commit();d.close()
            (inp/"bars.json").write_text(json.dumps(bars),encoding="utf8")
            (inp/"briefs.json").write_text(json.dumps(briefs),encoding="utf8")
            q={**proofs[0],"signal_id":"signal:1","sequence_complete":True,
               "market_at":at(day,"09:01:30"),"available_at":at(day,"09:02:00")}
            (inp/"proofs.json").write_text(json.dumps([q]),encoding="utf8")
            cal=dict(days=days,complete=True,source_ref="synthetic",source_sha256="synthetic",
                     available_at=at(days[0],"08:00:00"))
            with patch.object(forward,"now_stamp",return_value=at(day,"08:30:00")), \
                 patch.object(forward,"verify",return_value="synthetic-seal"):
                forward.init(ledger,cal,"synthetic")
            forward.tick(ledger,surface,inp,at(day,"08:59:00"))
            forward.tick(ledger,surface,inp,at(day,"09:01:00"))
            forward.tick(ledger,surface,inp,at(day,"09:02:00"))
            forward.tick(ledger,surface,inp,at(day,"09:02:00"))
            d=sqlite3.connect(ledger)
            try:
                self.assertEqual(d.execute("SELECT COUNT(*) FROM paper_results WHERE status='SIMULATED_FILL' AND account='A1'").fetchone()[0],1)
                self.assertEqual(d.execute("SELECT COUNT(*) FROM paper_results WHERE status='SIMULATED_FILL' AND account='A2'").fetchone()[0],0)
                self.assertEqual(d.execute("SELECT COUNT(*) FROM dot_journal WHERE kind='brief_archive' AND account='A1'").fetchone()[0],0)
            finally:d.close()
    def test_late_brief_never_becomes_preopen(self):
        days,bars,signals,proofs,briefs=fixture()
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);ledger=root/"forward.db";surface=root/"source.db";inp=root/"in";inp.mkdir()
            d=sqlite3.connect(surface)
            d.execute("""CREATE TABLE events(event_id TEXT,source TEXT,kind TEXT,trade_day TEXT,
              symbol TEXT,signal_at TEXT,published_at TEXT,received_at TEXT,context_json TEXT)""")
            d.commit();d.close()
            (inp/"briefs.json").write_text(json.dumps(briefs),encoding="utf8")
            cal=dict(days=days,complete=True,source_ref="synthetic",source_sha256="synthetic",
                     available_at=at(days[0],"08:00:00"))
            with patch.object(forward,"now_stamp",return_value=at(days[0],"08:30:00")), \
                 patch.object(forward,"verify",return_value="synthetic"):
                forward.init(ledger,cal,"synthetic")
            forward.tick(ledger,surface,inp,at(days[0],"09:01:00"))
            d=sqlite3.connect(ledger)
            try:self.assertEqual(d.execute("SELECT COUNT(*) FROM dot_journal WHERE kind='brief_archive'").fetchone()[0],0)
            finally:d.close()
if __name__=="__main__":unittest.main()

