import json
import os
import sys
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from premarket_market_flex_v1 import build_premarket_flex
from research.premarket_sox_sender_v1 import send_premarket_flex
from brief_observer_v1 import BriefObserver, card_target
from evidence_archive_v1 import Archive

T = "2026-12-29T00:55:00.000000+00:00"


class Response:
    status = 200
    def __enter__(self): return self
    def __exit__(self, *args): pass


def card():
    water = dict(status="ok", target=60, cash=40, delta=0, events={}, caps={},
                 above={5: True, 10: True, 20: True, 100: True}, action="維持")
    c = build_premarket_flex({}, trend=dict(waterline=water))
    c["altText"] = "2026-12-29 08:55 盤前簡報"
    return c


class ObserverTests(unittest.TestCase):
    def run_observer(self, status):
        with tempfile.TemporaryDirectory() as d:
            archive = Archive(Path(d) / "evidence.db", lambda: T)
            calls, errors = [], []
            def fake_open(req, timeout):
                calls.append(json.loads(req.data)["messages"])
                if status == 409:
                    headers = Message(); headers["x-line-accepted-request-id"] = "fixture"
                    raise HTTPError(req.full_url, 409, "fixture", headers, None)
                return Response()
            try:
                observer = BriefObserver(lambda _: card(), send_premarket_flex, archive,
                    "fixture:premarket", "fixture-v1", lambda: T, fake_open, errors.append)
                with patch.dict(os.environ, {"LINE_CHANNEL_ACCESS_TOKEN": "fixture",
                                             "LINE_TO_ID": "fixture"}):
                    c = observer.build(None)
                    self.assertTrue(observer.send(c))
                exported = archive.export()["briefs"]
                self.assertEqual(len(calls), 1)
                self.assertEqual(len(calls[0]), 2)
                self.assertEqual(card_target(c), 60)
                if status == 200:
                    self.assertEqual(exported["2026-12-29"]["payload"]["trend"]["waterline"]["target"], 60)
                    self.assertFalse(errors)
                    raw = archive.db.execute("SELECT payload FROM evidence WHERE kind='brief_transport'").fetchone()[0]
                    self.assertEqual(json.loads(raw)["messages"], calls[0])
                    self.assertNotIn("LINE_CHANNEL_ACCESS_TOKEN", raw)
                else:
                    self.assertFalse(exported)
                    self.assertTrue(errors)
            finally: archive.close()

    def test_accepted_payload_is_archived_without_extra_send(self): self.run_observer(200)
    def test_retry_conflict_does_not_claim_new_payload_sent(self): self.run_observer(409)
    def test_missing_or_ambiguous_target_is_unknown(self):
        self.assertIsNone(card_target({}))
        self.assertIsNone(card_target([card(), card()]))


if __name__ == "__main__": unittest.main()
