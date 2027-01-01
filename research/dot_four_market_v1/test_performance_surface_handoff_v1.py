import gzip
import base64
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

import performance_surface_handoff_v1 as handoff


class HandoffTests(unittest.TestCase):
    def fixture(self, root, duplicate=False):
        batch='12345678-1234-4234-8234-123456789abc'
        captured='2026-12-30T16:00:00+08:00'
        values=[('surface/events/a',dict(kind='signal',source='B',trade_day='2026-12-29',
            symbol='2330',signal_at='2026-12-29T10:00:00+08:00',
            published_at='2026-12-29T10:00:01+08:00',received_at='2026-12-29T10:00:02+08:00',
            event_id='fixture',context_json=json.dumps(dict(signal_class='A',recognition_price=100)))),
            ('render/daily/2330/2026-12-30',dict(symbol='2330',day='2026-12-30',open=100,high=110,low=95,close=105))]
        if duplicate: values.append(values[0])
        rows=[dict(key=k,value=v,sha256=hashlib.sha256(handoff.surface_canon(v)).hexdigest(),captured_at=captured)
              for k,v in values]
        data=root/(batch+'.jsonl.gz')
        with gzip.open(data,'wb') as f:
            for row in rows:f.write(handoff.surface_canon(row)+b'\n')
        digest=handoff.file_sha(data)
        manifest=dict(schema='surface-hw-handoff.v1',batch=batch,sha256=digest,count=len(rows),
            file=data.name,captured_at=captured,available_at=captured)
        path=root/'manifest.json';path.write_text(json.dumps(manifest),encoding='utf8')
        return path,batch,digest,len(rows)

    def test_verified_readback_and_reentry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);m,b,h,n=self.fixture(root)
            cal=dict(source='fixture',sessions=['2026-12-29','2026-12-30'])
            result=handoff.verify_batch(m,b,h,n,root/'out',cal)
            self.assertEqual(result['normalized_events'],1);self.assertEqual(result['bars'],1)
            self.assertEqual(handoff.verify_batch(m,b,h,n,root/'out',cal)['status'],'UNCHANGED')
            data=json.loads((root/'out'/b/'inputs.json').read_text(encoding='utf8'))
            self.assertEqual(data['events'][0]['kind'],'A')
            self.assertEqual(data['events'][0]['received_at'],'2026-12-29T10:00:02+08:00')
            self.assertNotEqual(data['events'][0]['available_at'],data['events'][0]['received_at'])
            with self.assertRaises(ValueError): handoff.verify_batch(m,b,h,n,root/'out',dict(cal,source='other'))

    def test_bad_hash_count_duplicate_and_no_partial_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);m,b,h,n=self.fixture(root,duplicate=True)
            cal=dict(source='fixture',sessions=['2026-12-29'])
            with self.assertRaises(ValueError): handoff.verify_batch(m,b,'0'*64,n,root/'out',cal)
            with self.assertRaises(Exception): handoff.verify_batch(m,b,h,n,root/'out',cal)
            self.assertFalse((root/'out'/b).exists())

    def test_vcp_marker_not_formal(self):
        self.assertIsNone(handoff.candidate({},'render/file/vcp_b_line/index.json','2026-12-30T16:00:00+08:00'))

    def test_f15_proxy_is_separate_and_features_unverified(self):
        doc=dict(schema='f15_trajectory_v1',identity=dict(date='2026-12-29',stock_id='2330',
            signal_class='A',recognition_time='10:00'),causal_anchor=dict(recognition_price=101),
            trajectory_raw_1m=[dict(minute='10:00')],production_event_snapshot=dict(
                line_indicator_snapshot_v1=dict(osc=0.08,weekly_kd='golden_cross')))
        raw=json.dumps(doc).encode();value=dict(raw_b64=base64.b64encode(raw).decode(),
            source_sha256=hashlib.sha256(raw).hexdigest())
        _,f=handoff.f15_features(value,'render/file/f15_eod/trajectory_v1/a.json','2026-12-30T16:00:00+08:00')
        self.assertEqual(f['proxy_price'],101);self.assertEqual(f['proxy_basis'],'F15_T0_MINUTE_CLOSE')
        self.assertEqual(f['features']['osc']['mode'],'UNKNOWN')

    def test_vcp_requires_delivery_evidence(self):
        raw=json.dumps(dict(date='2026-12-29',rows=[dict(signal_class='VCP',stock_id='2330',time='10:00')])).encode()
        value=dict(raw_b64=base64.b64encode(raw).decode(),source_sha256=hashlib.sha256(raw).hexdigest())
        rows,unknown=handoff.vcp_report(value,'render/file/f15_eod/day.json')
        self.assertEqual(rows,[]);self.assertEqual(unknown,1)


if __name__=='__main__':unittest.main()
