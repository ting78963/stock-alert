"""Offline SQLite/cache parity and lifecycle tests for F10's RAM-only preload."""
from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import f10_baseline_store_v1 as writer
import fugle_a_scanner_v2_4 as a


SNAP = '2026-12-11'


def adapter(persisted=None):
    instance = a.FugleAdapter.__new__(a.FugleAdapter)
    instance.history_cache = {} if persisted is None else persisted
    instance.historical_json = lambda *x: (_ for _ in ()).throw(AssertionError('unexpected Fugle fallback'))
    return instance


def at(date, hm):
    return datetime.fromisoformat(f'{date}T{hm}')


class F10Memory(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dbfile = Path(self.tmp.name) / 'f10_baseline_v1.sqlite3'
        for manager in (patch.dict(a.os.environ, {'PRODUCTION_STATE_DIR':self.tmp.name}),
                        patch.object(writer, 'ROOT', Path(self.tmp.name)),
                        patch.object(writer, 'DB',self.dbfile)):
            manager.start()
            self.addCleanup(manager.stop)
        with writer.db() as con:
            con.execute("INSERT INTO member VALUES ('2330','2026-12-01','test')")
            con.execute("INSERT INTO member VALUES ('2331','2026-12-01','test')")

    def seed(self, stock='2330', count=10):
        days = []
        with sqlite3.connect(self.dbfile) as con:
            for i in range(count):
                ds = (datetime.fromisoformat(SNAP)-timedelta(days=10-i)).date().isoformat()
                full = 8.0 + i*0.125
                pts = [['09:00:17', 1 + 0.1*i], ['09:19:00', 3+i*.125],
                       ['09:19:25',4+i*.125], ['13:30:00',full]]
                days.append(dict(date=ds,full=full,pts=pts))
                con.execute('INSERT OR REPLACE INTO f10_day VALUES (?,?,?,?)',(stock,ds,full,json.dumps(pts)))
        return days

    def test_exact_cutoffs_and_precision(self):
        rows = self.seed()
        compact = adapter()
        compact.prepare_f10_cache_only(['2330'],SNAP)
        self.assertTrue(compact.has_complete_f10_cache_only('2330',SNAP))
        self.assertFalse(compact.history_cache)
        series=[d['pts'] for d in compact._estvr5_cache['estvr5|2330|'+SNAP]]
        self.assertIs(series[0].times[0],series[1].times[0])
        self.assertEqual(series[0].volumes.typecode,'d')
        self.assertEqual(series[0].volumes.itemsize,8)
        legacy = adapter({'estvr5|2330|'+SNAP: rows})
        for clock, point in [('09:01:00',0),('09:19:59',1),('09:20:00',2),('13:30:00',3)]:
            expected = (sum(day['pts'][point][1]/day['full'] for day in rows)/10,
                        sum(day['full'] for day in rows[-5:])/5,rows[-1]['full'],10)
            for obj in (compact,legacy):
                self.assertEqual(obj.estimated_vr5_parts('2330',SNAP,at(SNAP,clock)),expected)
        for obj in (compact,legacy):
            with self.assertRaisesRegex(a.AuditStop,'invalid Estimated VR5 F10/avg5'):
                obj.estimated_vr5_parts('2330',SNAP,at(SNAP,'09:00:59'))

    def test_duplicate_and_disordered_input_not_rewritten_by_preload(self):
        rows=self.seed()
        # The bulk SQL reader historically does not validate ordering or sort these.
        rows[0]['pts']=[['09:19:25',1.3],['09:00:17',1.7],['09:19:25',2.1],['13:30:00',8.0]]
        with sqlite3.connect(self.dbfile) as db:
            db.execute('UPDATE f10_day SET pts_json=? WHERE symbol=? AND day=?',
                       (json.dumps(rows[0]['pts']),'2330',rows[0]['date']))
        c=adapter(); c.prepare_f10_cache_only(['2330'],SNAP)
        l=adapter({'estvr5|2330|'+SNAP:rows})
        for t in ('09:01:00','09:19:00','09:20:00','13:30:00'):
            self.assertEqual(c.estimated_vr5_parts('2330',SNAP,at(SNAP,t)),
                             l.estimated_vr5_parts('2330',SNAP,at(SNAP,t)))
        with self.assertRaisesRegex(a.AuditStop,'duplicate minute'):
            adapter().estimated_vr5_parts('2330',SNAP,at(SNAP,'09:20:00'))

    def test_missing_malformed_and_persisted_priority(self):
        rows = self.seed('2330')
        self.seed('2331',9)
        obj=adapter()
        obj.prepare_f10_cache_only(['2330','2331','9999'],SNAP)
        self.assertEqual(obj._surge_f10_ready,{'2330':True,'2331':False,'9999':False})
        with sqlite3.connect(self.dbfile) as db:
            db.execute("UPDATE f10_day SET pts_json='[[\"09:01:00\", null]]' WHERE symbol='2330'")
        broken=adapter()
        broken.prepare_f10_cache_only(['2330','2331'],SNAP)
        self.assertEqual(broken._surge_f10_ready,{'2330':False,'2331':False})
        old_schema=json.loads(json.dumps({'estvr5|2330|'+SNAP:rows}))
        persisted=adapter(old_schema)
        persisted.prepare_f10_cache_only(['2330'],SNAP)
        self.assertIs(persisted._estvr5_cache['estvr5|2330|'+SNAP],old_schema['estvr5|2330|'+SNAP])
        self.assertTrue(persisted.has_complete_f10_cache_only('2330',SNAP))
        json.dumps(persisted.history_cache)
        missing=adapter()
        for f in Path(self.tmp.name).glob('f10_baseline_v1.sqlite3*'):
            f.unlink()
        missing.prepare_f10_cache_only(['2330'],SNAP)
        self.assertFalse(missing.has_complete_f10_cache_only('2330',SNAP))

    def test_maintenance_write_next_day_rebuild_and_trim(self):
        self.seed()
        previous=adapter()
        previous.prepare_f10_cache_only(['2330'],SNAP)
        base=previous.estimated_vr5_parts('2330',SNAP,at(SNAP,'13:30:00'))
        class ClosedClock(datetime):
            @classmethod
            def now(cls,tz=None):
                return cls.fromisoformat(SNAP+'T15:31:00+08:00')
        def payload(s,fr,to,key):
            self.assertEqual((s,to),('2330',SNAP))
            return dict(symbol=s,timeframe='1',data=[{'date':SNAP+'T09:01:05+08:00','volume':71.25},
                                                        {'date':SNAP+'T13:30:00+08:00','volume':12.5}])
        with patch.object(writer,'datetime',ClosedClock), patch.object(writer,'is_scheduled_open',return_value=True),                 patch.object(writer,'seed_members'),patch.object(writer,'api_key',return_value='OFFLINE'),                 patch.object(writer,'fetch',side_effect=payload),patch.object(writer.time,'sleep'):
            with sqlite3.connect(self.dbfile) as db:
                db.execute("DELETE FROM member WHERE symbol='2331'")
            self.assertEqual(writer.build('update',0.0),0)
        with sqlite3.connect(self.dbfile) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM f10_day").fetchone()[0],11)
            self.assertEqual(json.loads(db.execute("SELECT pts_json FROM f10_day WHERE day=?",(SNAP,)).fetchone()[0]),
                             [['09:01:05',71.25],['13:30:00',83.75]])
            db.execute("INSERT INTO f10_day VALUES('2330','2026-11-01',1,'[[\"09:00:00\",1]]')")
            writer.trim(db,'2330')
            self.assertEqual(db.execute("SELECT count(*) FROM f10_day").fetchone()[0],11)
        previous.prepare_f10_cache_only(['2330'],SNAP)
        self.assertEqual(previous.estimated_vr5_parts('2330',SNAP,at(SNAP,'13:30:00')),base)
        restarted=adapter()
        restarted.prepare_f10_cache_only(['2330'],SNAP)
        self.assertEqual(restarted.estimated_vr5_parts('2330',SNAP,at(SNAP,'13:30:00')),base)
        following='2026-12-14'
        restarted.prepare_f10_cache_only(['2330'],following)
        self.assertEqual(restarted.estimated_vr5_parts('2330',following,at(following,'13:30:00'))[2:],(83.75,10))


if __name__=='__main__':
    unittest.main()
