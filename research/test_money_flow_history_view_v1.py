import unittest
import json
import tempfile
from pathlib import Path
import sys
from datetime import datetime, timezone
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
sys.path.insert(0,str(Path(__file__).resolve().parent))
from money_flow_delivery_receipt_v1 import make_receipt
from money_flow_handoff_v1 import pack, receive, Outbox
from money_flow_signal_archive_v1 import Archive
from money_flow_history_view_v1 import HistoryReader

DAY="2026-12-18"
PUB="2026-12-18T03:00:00+00:00"
CARD={"type":"flex","altText":"original","contents":{"type":"bubble","body":{"type":"box","layout":"vertical","contents":[]}}}
IDS=["00000000-0000-4000-8000-00000000000"+str(i) for i in range(1,5)]

class HistoryTests(unittest.TestCase):
    def test_extra_roundtrip_and_versions(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"research.sqlite"
            ar=Archive(path)
            for retry in IDS[:2]:
                r=make_receipt(source="AI",kind="signal",day=DAY,retry=retry,
                    messages=[CARD],event={"date":DAY,"stock_id":"2330","recognition_time":"10:00","name":"台積電"},published_at=PUB)
                env=pack("DELIVERY",r)
                self.assertEqual(receive(ar,env),receive(ar,env))
            r=make_receipt(source="RPT",kind="eod",day=DAY,retry=IDS[2],
                messages=[CARD],report_type="premarket",published_at=PUB)
            receive(ar,pack("DELIVERY",r))
            ar.close()
            reader=HistoryReader(path)
            self.assertEqual(reader.days(),[DAY])
            self.assertEqual(len(reader.events(DAY)),3)
            self.assertEqual(len(reader.stock_cards(DAY,"2330")["topic"]),2)
            self.assertEqual(reader.stock_cards(DAY,"2330")["recognition"],[])
            self.assertEqual(reader.events(DAY)[0]["flex"],CARD)

    def test_ai_research_is_not_a_recognition_or_tracking_intent(self):
        r=make_receipt(source="AI",kind="research",day="2026-12-17",retry=IDS[0],
            messages=[CARD],event={"stock_id":"2330","name":"台積電"},published_at=PUB)
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"a.sqlite"
            ar=Archive(path);receive(ar,pack("DELIVERY",r))
            self.assertEqual(ar.tracking_intents(),[]);ar.close()
            cards=HistoryReader(path).stock_cards("2026-12-17","2330")
            self.assertEqual(len(cards["topic"]),1)
            self.assertEqual(cards["recognition"],[])

    def test_invalid_report_context_rejected(self):
        r=make_receipt(source="RPT",kind="eod",day=DAY,retry=IDS[0],
            messages=[CARD],report_type="premarket",published_at=PUB)
        r["context"]["report_type"]="../bad"
        with self.assertRaises(ValueError): pack("DELIVERY",r)

    def test_original_vcp_still_accepted(self):
        r=make_receipt(source="VCP",kind="signal",day=DAY,retry=IDS[0],
            messages=[CARD],event={"date":DAY,"stock_id":"6166","recognition_time":"10:00"},published_at=PUB)
        with tempfile.TemporaryDirectory() as tmp:
            ar=Archive(Path(tmp)/"a.sqlite")
            receive(ar,pack("DELIVERY",r))
            self.assertEqual(len(ar.tracking_intents()),0)
            self.assertEqual(len(ar.events_as_of(DAY,datetime.now(timezone.utc))),1)
            ar.close()

    def test_vcp_then_b_creates_only_b_tracking(self):
        with tempfile.TemporaryDirectory() as tmp:
            ar=Archive(Path(tmp)/"a.sqlite")
            common=dict(kind="signal",symbol="6166",signal_at=PUB,received_at=PUB,flex=CARD)
            ar.capture(event_id="v",source="VCP",**common)
            self.assertEqual(ar.tracking_intents(),[])
            # Simulate an old VCP-only intent without altering the archived card.
            ar.db.execute("INSERT INTO tracking VALUES (?,?,?,?)",(DAY,"6166","v",PUB))
            self.assertEqual(ar.tracking_intents(),[])
            ar.capture(event_id="b",source="B",**common)
            self.assertEqual([r["first_event_id"] for r in ar.tracking_intents()],["b"])
            self.assertEqual(ar.db.execute("SELECT COUNT(*) FROM events").fetchone()[0],2)
            ar.close()

    def test_missing_database_not_created(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/"missing.sqlite"
            with self.assertRaises(Exception): HistoryReader(p).days()
            self.assertFalse(p.exists())

    def test_invalid_query_rejected(self):
        reader=HistoryReader("missing.sqlite")
        with self.assertRaises(ValueError): reader.events("2026-99-99")
        with self.assertRaises(ValueError): reader.stock_cards(DAY,"../x")
        with self.assertRaises(ValueError): reader.days(limit=1000)

    def test_report_not_tracking(self):
        r=make_receipt(source="RPT",kind="eod",day=DAY,retry=IDS[0],
            messages=[CARD],report_type="market_maintenance",published_at=PUB)
        ar=Archive(":memory:")
        receive(ar,pack("DELIVERY",r))
        self.assertEqual(ar.tracking_intents(),[])
        ar.close()

    def test_wsgi_requires_auth_and_readonly(self):
        from money_flow_history_view_v1 import make_history_wsgi
        with self.assertRaises(ValueError): make_history_wsgi(HistoryReader("missing"),authenticated=None)
        app=make_history_wsgi(HistoryReader("missing"),authenticated=lambda env:env.get("allowed") is True)
        statuses=[]
        def call(env):
            return b"".join(app(env,lambda status,headers:statuses.append(status)))
        call({"REQUEST_METHOD":"GET","PATH_INFO":"/days"})
        self.assertEqual(statuses[-1],"401 Unauthorized")
        call({"allowed":True,"REQUEST_METHOD":"POST","PATH_INFO":"/days"})
        self.assertEqual(statuses[-1],"405 Method Not Allowed")
        call({"allowed":True,"REQUEST_METHOD":"GET","PATH_INFO":"/days"})
        self.assertEqual(statuses[-1],"503 Service Unavailable")

    def test_multipage_report_preserves_every_original_message(self):
        r=make_receipt(source="RPT",kind="eod",day=DAY,retry=IDS[0],
            messages=[CARD,CARD],total=2,report_type="premarket",published_at=PUB)
        ar=Archive(":memory:");receive(ar,pack("DELIVERY",r))
        self.assertEqual(ar.db.execute("SELECT count(*) FROM events").fetchone()[0],2)
        ar.close()

    def test_no_extra_capture_by_default(self):
        from money_flow_extra_receipt_v1 import capture_report
        from unittest.mock import patch
        with patch.dict("os.environ",{},clear=True):
            self.assertFalse(capture_report(report_type="premarket",day=DAY,retry=IDS[0],messages=[CARD]))


    def test_recognition_projection_vcp_and_regular(self):
        from a_vcp_flex_v1 import build_vcp_flex
        from line_recognition_banner_v1 import recognition_banner
        from money_flow_history_audit_v1 import audit
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"a.sqlite"
            roster=Path(tmp)/"f11.json"
            roster.write_text(json.dumps({"symbols":{"6166":{"symbol":"6166","name":"凌華"}}},
                                          ensure_ascii=False),encoding="utf-8")
            ar=Archive(path)
            vcp=build_vcp_flex({"stock_id":"6166","name":"凌華","pivot":98.4,
                "price":99.5,"date":DAY,"recognition_time":"10:12"})
            ar.capture(event_id="v",source="VCP",kind="signal",symbol="6166",
                signal_at="2026-12-18T10:12:00+08:00",received_at=PUB,flex=vcp,
                context={})  # original FLEX supplies the labeled price
            regular={"type":"flex","altText":"original","contents":{"type":"bubble",
                "body":recognition_banner(233.5,4,"#FFFFFF")}}
            ar.capture(event_id="b",source="B",kind="signal",symbol="2330",
                signal_at="2026-12-18T10:12:00+08:00",received_at=PUB,flex=regular,
                context={"stock_name":"台積電","recognition_price":233.5})
            ar.close()
            reader=HistoryReader(path,f11_metadata_path=roster)
            v=reader.stock_cards(DAY,"6166")["recognition"][0]
            self.assertEqual(v["stock_name"],"凌華")
            self.assertEqual(v["recognition_price"],99.5)
            self.assertEqual(v["recognition_time"],"10:12:00")
            self.assertEqual(v["field_sources"]["stock_name"],"local_f11_roster")
            self.assertEqual(v["field_sources"]["recognition_price"],"original_flex")
            self.assertEqual(v["flex"],vcp)
            b=reader.events(DAY,symbol="2330")[0]
            self.assertEqual((b["stock_name"],b["recognition_price"]),("台積電",233.5))
            self.assertEqual(audit(reader,DAY)["missing_symbols"],[])

    def test_missing_price_never_uses_close_or_pivot(self):
        from money_flow_history_view_v1 import recognition_fields
        row={"source":"VCP","kind":"signal","symbol":"6166","trade_day":DAY,"signal_at":PUB}
        fields=recognition_fields(row,{"pivot":98.4,"close_price":102.5},CARD,{})
        self.assertIsNone(fields["recognition_price"])
        self.assertIn("recognition_price",fields["missing_fields"])
        self.assertIn("stock_name",fields["missing_fields"])

    def test_banner_price_fallback_and_conflicting_labels(self):
        from money_flow_history_view_v1 import flex_price, positive_price
        from line_recognition_banner_v1 import recognition_banner
        banner=recognition_banner(123.45,1,"#FFFFFF")
        self.assertEqual(flex_price(banner,"B"),123.45)
        self.assertIsNone(flex_price({"contents":[banner,recognition_banner(120,1,"#FFFFFF")]},"B"))
        for v in (0,-1,"NaN","Infinity",True):
            self.assertIsNone(positive_price(v))

    def test_roster_identity_mismatch_is_not_a_name(self):
        from money_flow_history_view_v1 import load_f11_names
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"f11.json"
            path.write_text(json.dumps({"symbols":{"6166":{"symbol":"2330","name":"wrong"}}}),encoding="utf-8")
            self.assertEqual(load_f11_names(path),{})

if __name__=="__main__": unittest.main()
