import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import performance_center_v1 as pc


def fixture():
    days = [f'2026-01-{i:02d}' for i in range(1, 18)]  # synthetic sessions only
    e = dict(event_id='e1', version='1', symbol='2330', kind='A', source_ref='fixture',
             recognition_at=days[0]+'T10:00:00+08:00', available_at=days[0]+'T10:01:00+08:00',
             recognition_price=100, price_basis='RAW', features={})
    bars = [dict(symbol='2330', day=d, high=112, low=91, close=105,
                 available_at=d+'T13:31:00+08:00', source_ref='fixture', version='1') for d in days[1:]]
    return dict(schema='performance.inputs.v1', calendar_source='synthetic fixture',
                sessions=days, events=[e], bars=bars), days[-1]+'T14:00:00+08:00'


class CenterTests(unittest.TestCase):
    def test_horizons_and_scopes(self):
        doc, now = fixture()
        r = pc.build(doc, now)[0]['outcomes']
        self.assertEqual(set(r), {'3','7','15'})
        self.assertEqual(r['3']['first_touch_10'], 'UP')
        self.assertAlmostEqual(r['3']['mfe_pct'], 12)
        self.assertEqual(r['3']['touch_scope'], 'D1_PLUS_DAILY')
        self.assertEqual(r['3']['execution'], 'NOT_ESTABLISHED')

    def test_unknown_missing_and_immature(self):
        doc, now = fixture()
        doc['bars'].pop(1)
        self.assertEqual(pc.build(doc, now)[0]['outcomes']['3']['status'], 'MISSING_BAR')
        early = doc['sessions'][1]+'T14:00:00+08:00'
        self.assertEqual(pc.build(doc, early)[0]['outcomes']['3']['status'], 'UNMATURED')
        doc['events'][0]['recognition_price'] = None
        self.assertEqual(pc.build(doc, now)[0]['outcomes']['3']['status'], 'UNKNOWN_ANCHOR')

    def test_same_bar_ambiguous(self):
        doc, now = fixture()
        doc['bars'][0]['low'] = 85
        self.assertEqual(pc.build(doc, now)[0]['outcomes']['3']['first_touch_10'], 'AMBIGUOUS')

    def test_features_no_future(self):
        doc, now = fixture()
        e = doc['events'][0]
        e['features'] = dict(x=dict(value=1, mode='OBSERVED', source_ref='x',
            observed_at=e['recognition_at'], available_at=now),
            y=dict(value=2, mode='RECONSTRUCTED', source_ref='x',
                   input_cutoff=e['recognition_at'], available_at=now))
        f = pc.build(doc, now)[0]['features']
        self.assertEqual(f['x']['status'], 'UNKNOWN')
        self.assertEqual(f['y']['status'], 'RECONSTRUCTED')

    def test_vcp_split_and_duplicate(self):
        doc, now = fixture()
        e = doc['events'][0]
        doc['events'] += [copy.deepcopy(e), dict(e, event_id='v1', kind='VCP', vcp_status='FORMAL'),
                          dict(e, event_id='v2', kind='VCP', vcp_status='SILENT')]
        rows = pc.build(doc, now)
        self.assertEqual(len(rows), 3)
        self.assertEqual(pc.summary(rows)['VCP:SILENT']['3']['complete'], 1)
        doc['events'][1]['recognition_price'] = 101
        with self.assertRaises(ValueError): pc.build(doc, now)

    def test_cache_reuses_and_invalidates_corrections(self):
        doc, now = fixture()
        with tempfile.TemporaryDirectory() as tmp:
            cache = pc.ResultCache(Path(tmp)/'derived.sqlite3')
            try:
                pc.build(doc, now, cache)
                with patch.object(pc, 'outcome', side_effect=AssertionError('recalculated')):
                    pc.build(doc, now, cache)
                doc['bars'][0]['high'] = 115
                self.assertAlmostEqual(pc.build(doc, now, cache)[0]['outcomes']['3']['mfe_pct'], 15)
            finally: cache.close()

    def test_snapshot_integrity_and_idempotence(self):
        doc, now = fixture()
        with tempfile.TemporaryDirectory() as tmp:
            rows = pc.build(doc, now)
            p, h = pc.save_snapshot(rows, now, tmp)
            self.assertEqual(pc.save_snapshot(rows, now, tmp), (p, h))
            env = pc.json.loads(p.read_text(encoding='utf-8'))
            self.assertEqual(pc.sha(env['body']), h)

    def test_invalid_or_future_inputs(self):
        doc, now = fixture()
        doc['bars'].append(doc['bars'][0])
        with self.assertRaises(ValueError): pc.build(doc, now)
        doc, now = fixture()
        doc['events'][0]['available_at'] = '2027-01-01T00:00:00+08:00'
        self.assertEqual(pc.build(doc, now), [])

    def test_no_d0_full_day_or_pre_signal(self):
        doc, now = fixture()
        e = doc['events'][0]
        e['d0_segments'] = [dict(start_at=e['recognition_at'], end_at=e['available_at'],
            available_at=e['available_at'], source_ref='fixture', high=150, low=50, close=100)]
        self.assertAlmostEqual(pc.build(doc, now)[0]['outcomes']['3']['mfe_pct'], 12)

    def test_revision_chain_counts_once(self):
        doc, now = fixture()
        e = doc['events'][0]
        doc['events'].append(dict(e, version='2', supersedes='1',
                                 available_at='2026-01-02T14:00:00+08:00'))
        rows = pc.build(doc, now)
        self.assertEqual(len(rows), 2)
        self.assertEqual(pc.summary(rows)['ALL']['3']['total'], 1)
        rows[0]['supersedes'] = None
        rows[1]['supersedes'] = None
        with self.assertRaises(ValueError): pc.summary(rows)

    def test_verified_existing_result_is_reused(self):
        doc, now = fixture()
        e = doc['events'][0]
        value = pc.build(doc, now)[0]['outcomes']['3']
        e['verified_outcomes'] = {'3': dict(method=pc.SCHEMA, verified=True,
            source_ref='fixture', sha256=pc.sha(value), available_at=now, result=value,
            anchor=100, event_id='e1', price_basis='RAW')}
        original = pc.outcome
        def only_other(event, sessions, bars, n, cutoff):
            if n == 3: raise AssertionError('recomputed verified result')
            return original(event, sessions, bars, n, cutoff)
        with patch.object(pc, 'outcome', side_effect=only_other):
            self.assertEqual(pc.build(doc, now)[0]['outcomes']['3'], value)

    def test_brief_contains_no_event_rows(self):
        doc, now = fixture()
        b = pc.brief(pc.build(doc, now), now, 'a'*64)
        self.assertEqual(pc.hashlib.sha256(b['canonical_json'].encode()).hexdigest(), b['sha256'])
        self.assertNotIn('event_id', b['canonical_json'])

    def test_feature_buckets_separate_unknown_and_reconstruction(self):
        doc, now = fixture()
        e=doc['events'][0]
        e['features']={'weekly_kd':dict(value='golden_cross',bucket='golden_cross',
            source_ref='fixture',mode='RECONSTRUCTED',input_cutoff=e['recognition_at'],available_at=now)}
        cov=pc.feature_coverage(pc.build(doc,now))
        self.assertEqual(cov['weekly_kd']['RECONSTRUCTED:golden_cross']['7']['complete'],1)
        self.assertEqual(cov['osc']['UNKNOWN']['7']['total'],1)

    def test_incremental_input_ledger_and_correction(self):
        doc, now = fixture()
        with tempfile.TemporaryDirectory() as tmp:
            ledger=pc.InputLedger(Path(tmp)/'input.sqlite3')
            try:
                ledger.ingest(doc); ledger.ingest(doc)
                delta=dict(doc, events=[], bars=[dict(doc['bars'][0], version='2', supersedes='1',
                    high=120, available_at=now)])
                ledger.ingest(delta)
                self.assertEqual(len(ledger.export(now)['bars']),len(doc['bars']))
                self.assertEqual(ledger.export(now)['bars'][0]['high'],120)
                with self.assertRaises(ValueError): ledger.ingest(dict(delta,bars=[dict(delta['bars'][0], high=121)]))
            finally: ledger.close()

    def test_archive_hash_and_unknown_identity(self):
        import gzip, hashlib
        import performance_archive_adapter_v1 as adapter
        doc=dict(schema='dot.recognition-history.v1',captured_at='2026-01-17T15:00:00+08:00',
                 events=[dict(day='2026-01-01',symbol='2330',kind='VCP',status='SILENT',time=None)],bars=[])
        raw=pc.canonical(doc).encode(); h=hashlib.sha256(raw).hexdigest()
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/('history-'+h+'.json.gz');path.write_bytes(gzip.compress(raw))
            out,_=adapter.adapt(path,dict(source='fixture',sessions=['2026-01-01']))
            self.assertEqual(len(out['unresolved']),1);self.assertEqual(out['events'],[])
            path.write_bytes(gzip.compress(raw+b' '))
            with self.assertRaises(ValueError): adapter.adapt(path,dict(source='fixture',sessions=['2026-01-01']))


if __name__ == '__main__': unittest.main()
