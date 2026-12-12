from copy import deepcopy
from email import policy
from email.parser import BytesParser
from html.parser import HTMLParser
from threading import Event, Thread
import base64
import socket
import unittest
from unittest.mock import patch

from .preview import fixtures, FROM, TO
from .receipts import card_from_receipt
from .render import gmail_payload, make_message, text_content


class BodyText(HTMLParser):
    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.body = False
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        if tag == "body":
            self.body = True

    def handle_endtag(self, tag):
        if tag == "body":
            self.body = False

    def handle_data(self, data):
        if self.body:
            self.parts.append(data)


class PreviewTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.samples, cls.v = fixtures()

    def test_same_text_order_exactly_in_all_five_cards_and_plain_fallback(self):
        for key,f in self.samples.items():
            with self.subTest(key=key):
                before = deepcopy(f)
                expected = list(text_content(f["contents"]["body"]))
                with patch.object(socket, "create_connection", side_effect=AssertionError("network disallowed")):
                    msg = make_message(f,sender=FROM,recipient=TO)
                    raw = base64.urlsafe_b64decode(gmail_payload(msg)["raw"])
                parsed = BytesParser(policy=policy.default).parsebytes(raw)
                self.assertEqual(str(parsed["Subject"]), " ".join(f["altText"].split()))
                self.assertEqual(parsed.get_content_type(),"multipart/alternative")
                html = parsed.get_body(preferencelist=("html",)).get_content()
                plain = parsed.get_body(preferencelist=("plain",)).get_content()
                self.assertEqual(plain.splitlines(),expected)
                self.assertEqual("".join("".join(BodyText(html).parts).split()),"".join("".join(expected).split()))
                self.assertEqual(f,before)
                self.assertNotRegex(html+r" "+plain,r"買進訊號|建議買進|優先買進|BUY SIGNAL|\bVCP\b")
                self.assertNotRegex(html,r"<script|<img|https?://")
                self.assertLess(len(raw),32*1024)

    def test_presentation_preserves_existing_groups_colours_and_missing_values(self):
        for key,wanted in {"P1":("日內歷史統計","強勢辨識訊號"),
                           "A":("四項優勢","#801B2B","籌碼集中度","11月營收"),
                           "B":("六項優勢","#801B2B","籌碼集中度","11月營收"),
                           "C":("+20%","10日內"),"V":("V 突破確認","Pivot","分時成交量門檻")}.items():
            html=make_message(self.samples[key],sender=FROM,recipient=TO).get_body().get_content()
            for text in wanted:
                self.assertIn(text, html)
        c=make_message(self.samples["C"],sender=FROM,recipient=TO).get_body().get_content()
        for missing in ("OSC","籌碼集中度","月營收","四項優勢","六項優勢"):
            self.assertNotIn(missing,c)

    def test_only_confirmed_receipts_and_no_placeholder_for_legacy_v(self):
        for key in ("P1","A","B","C"):
            f = self.samples[key]
            self.assertIs(card_from_receipt(dict(signal_class=key,line_sent=True,line_flex_v3_snapshot=f)),f)
            self.assertIsNone(card_from_receipt(dict(signal_class=key,line_sent=False,line_flex_v3_snapshot=f)))
            self.assertIsNone(card_from_receipt(dict(signal_class=key,line_sent=True)))
        v = {**self.v,"signal_class":"VCP","schema":"vcp_signal_event_v1","line_sent":True}
        self.assertEqual(card_from_receipt(v),self.samples["V"])
        self.assertIsNone(card_from_receipt({**v,"price":None}))
        self.assertIsNone(card_from_receipt({**v,"line_sent":False}))
        self.assertIsNone(card_from_receipt({**v,"price":90}))

    def test_flex_values_are_escaped_not_executed(self):
        card = deepcopy(self.samples["P1"])
        special = "<svg onload=alert(1)> & 測試"
        card["contents"]["body"]["contents"].append(dict(type="text",text=special))
        html=make_message(card,sender=FROM,recipient=TO).get_body().get_content()
        self.assertNotIn(special,html)
        self.assertIn(special,"".join(BodyText(html).parts))

    def test_offline_consumer_transport_stall_does_not_hold_the_line_path(self):
        # This demonstrates the isolated consumer pattern, not a production hook.
        entered,complete,release=Event(),Event(),Event()
        p = self.samples["P1"]
        def fake_transport():
            card_from_receipt(dict(signal_class="P1",line_sent=True,line_flex_v3_snapshot=p))
            entered.set()
            release.wait(5)
            complete.set()
        consumer=Thread(target=fake_transport,daemon=True)
        consumer.start()
        try:
            self.assertTrue(entered.wait(2))
            line_count=0
            for _ in range(200):
                card_from_receipt(dict(signal_class="A",line_sent=True,line_flex_v3_snapshot=self.samples["A"]))
                line_count+=1
            self.assertEqual(line_count,200)
            self.assertFalse(complete.is_set())
        finally:
            release.set()
            consumer.join(2)
        self.assertTrue(complete.is_set())
