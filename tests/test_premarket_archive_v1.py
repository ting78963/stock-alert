import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from email.message import Message
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from zoneinfo import ZoneInfo

from premarket_market_flex_v1 import build_premarket_flex
from research.premarket_archive_v1 import BriefObserver, BriefStore, digest
from research.premarket_sox_delivery_v1 import deliver_premarket_once
from research.premarket_sox_sender_v1 import send_premarket_flex


NOW = datetime(2026, 12, 30, 8, 55, tzinfo=ZoneInfo('Asia/Taipei'))


def card():
    value = build_premarket_flex({'tx': {'value': '40,500'}})
    value['altText'] = '2026-12-30 08:55 盤前簡報'
    return value


class Response:
    status = 200

    def __enter__(self): return self
    def __exit__(self, *args): pass


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {'LINE_CHANNEL_ACCESS_TOKEN': 'fake-token', 'LINE_TO_ID': 'fake-to'})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_delivery_unchanged_and_append_only(self):
        with tempfile.TemporaryDirectory() as directory:
            dbpath = Path(directory) / 'archive.sqlite'
            requests = []
            def opener(req, **kwargs):
                requests.append(req)
                return Response()
            original = card()
            send_premarket_flex(original, opener)
            observer = BriefObserver(lambda _: original, send_premarket_flex, BriefStore(dbpath),
                                     'test-source', 'v1', opener=opener)
            marker = Path(directory) / 'sent.json'
            self.assertEqual(deliver_premarket_once(NOW, observer.send, marker, observer.build, lambda _: True), 'sent')
            observer.flush()
            self.assertEqual(len(requests), 2)
            self.assertEqual(requests[0].data, requests[1].data)
            self.assertEqual(requests[0].get_header('X-line-retry-key'), requests[1].get_header('X-line-retry-key'))
            self.assertEqual(deliver_premarket_once(NOW, observer.send, marker, observer.build, lambda _: True), 'already_sent')
            with closing(sqlite3.connect(dbpath)) as db:
                rows = db.execute('SELECT kind,digest,payload FROM evidence').fetchall()
                self.assertEqual({r[0] for r in rows}, {'brief_generated', 'brief_transport', 'brief'})
                for _, sha, payload in rows:
                    self.assertEqual(sha, digest(json.loads(payload)))
                    self.assertNotIn('fake-token', payload)
                    self.assertNotIn('fake-to', payload)
                transport = json.loads(next(r[2] for r in rows if r[0] == 'brief_transport'))
                self.assertEqual(transport['messages'], json.loads(requests[1].data)['messages'])
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute('DELETE FROM evidence')

    def test_archive_failure_does_not_resend_or_block_marker(self):
        class BrokenStore:
            def save(self, entries): raise OSError('disk unavailable')
        with tempfile.TemporaryDirectory() as directory:
            requests, errors = [], []
            def opener(req, **kwargs):
                requests.append(req)
                return Response()
            observer = BriefObserver(lambda _: card(), send_premarket_flex, BrokenStore(),
                                     'test-source', 'v1', opener=opener, on_error=errors.append)
            marker = Path(directory) / 'sent.json'
            self.assertEqual(deliver_premarket_once(NOW, observer.send, marker, observer.build, lambda _: True), 'sent')
            observer.flush()
            self.assertTrue(marker.exists())
            self.assertEqual(len(requests), 1)
            self.assertEqual(errors, ['OSError'])

    def test_retry_acceptance_does_not_claim_payload_was_sent(self):
        headers = Message()
        headers['x-line-accepted-request-id'] = 'accepted'
        def opener(req, **kwargs):
            raise HTTPError(req.full_url, 409, 'Conflict', headers, None)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'archive.sqlite'
            observer = BriefObserver(lambda _: card(), send_premarket_flex, BriefStore(path),
                                     'test-source', 'v1', opener=opener)
            self.assertTrue(observer.send(observer.build(NOW)))
            observer.flush()
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute('SELECT kind FROM evidence').fetchall(), [('brief_generated',)])

    def test_send_failure_propagates_without_sent_marker(self):
        def opener(req, **kwargs): raise OSError('network')
        with tempfile.TemporaryDirectory() as directory:
            observer = BriefObserver(lambda _: card(), send_premarket_flex, BriefStore(Path(directory) / 'archive.sqlite'),
                                     'test-source', 'v1', opener=opener)
            marker = Path(directory) / 'sent.json'
            with self.assertRaises(OSError):
                deliver_premarket_once(NOW, observer.send, marker, observer.build, lambda _: True)
            observer.flush()
            self.assertFalse(marker.exists())
