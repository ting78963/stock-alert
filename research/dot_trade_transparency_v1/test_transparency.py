import sqlite3,tempfile,unittest
from pathlib import Path
from types import SimpleNamespace
from ledger_report import add_note,load_ledger,note_db,report,respond,read_notes
class Tests(unittest.TestCase):
 def setUp(self):
  self.t=tempfile.TemporaryDirectory();self.p=Path(self.t.name)
  self.ledger=self.p/'ledger.sqlite';self.notes=self.p/'notes.sqlite'
  db=sqlite3.connect(self.ledger)
  db.executescript("""
   CREATE TABLE paper_accounts(account TEXT,capital_cents INTEGER,mode TEXT);
   CREATE TABLE paper_decisions(account TEXT,id TEXT,at TEXT,symbol TEXT,action TEXT,shares INTEGER,intent TEXT,evidence TEXT);
   CREATE TABLE paper_results(account TEXT,id TEXT,at TEXT,status TEXT,detail TEXT);
   INSERT INTO paper_accounts VALUES('DOTA',100000,'offline_replay'),('DOTB',100000,'offline_replay');
   INSERT INTO paper_decisions VALUES('DOTA','d','2026-12-22T01:00:00+00:00','1234','SKIP',0,'{"reason":"hold"}','{}');
   INSERT INTO paper_results VALUES('DOTA','d','2026-12-22T01:00:00+00:00','NO_TRADE','{}');
  """);db.close()
 def tearDown(self):self.t.cleanup()
 def note(self,author,kind,reply=None):
  return add_note(SimpleNamespace(ledger=str(self.ledger),discussion=str(self.notes),account='DOTA',
       decision='d',author=author,kind=kind,message='fixture',reply_to=reply))
 def test_append_only_and_attribution(self):
  before=load_ledger(self.ledger)[2]
  opinion=self.note('Hamilton','opinion')
  self.note('DOTA','response',opinion)
  with self.assertRaises(ValueError):self.note('DOTA','approval',opinion)
  db=note_db(self.notes)
  with self.assertRaises(sqlite3.IntegrityError):db.execute("UPDATE discussion SET message='changed'")
  with self.assertRaises(sqlite3.IntegrityError):db.execute('DELETE FROM discussion')
  db.close()
  self.assertEqual(load_ledger(self.ledger)[2],before)
 def test_factual_response(self):
  opinion=self.note('Hamilton','opinion')
  response=respond(SimpleNamespace(ledger=str(self.ledger),discussion=str(self.notes),
       account='DOTA',reply_to=opinion,message=None))
  notes=read_notes(self.notes,load_ledger(self.ledger)[2])
  self.assertTrue(any(n['id']==response and n['reply_to']==opinion for n in notes))
 def test_report_preserves_ledger(self):
  before=load_ledger(self.ledger)[2]
  report(self.ledger,self.p/'report',[],[])
  self.assertTrue((self.p/'report'/'DOTA.md').exists())
  self.assertTrue((self.p/'report'/'DOTB.md').exists())
  self.assertEqual(load_ledger(self.ledger)[2],before)
if __name__=='__main__':unittest.main()
