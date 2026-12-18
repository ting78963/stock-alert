import unittest
from unittest.mock import Mock
from datetime import datetime,timezone,timedelta
import uuid
from money_flow_delivery_receipt_v1 import make_receipt
from money_flow_handoff_v1 import pack, Conflict
from money_flow_mailbox_v1 import Mailbox, MailboxHTTP
from money_flow_signal_archive_v1 import TPE, canonical


class MailboxTests(unittest.TestCase):
    def setUp(self):
        t=datetime.now(timezone.utc)-timedelta(minutes=1)
        day=t.astimezone(TPE).date().isoformat()
        self.e=pack("DELIVERY",make_receipt(source="F15",kind="eod",day=day,
            retry=str(uuid.uuid4()),messages=[{"type":"flex","altText":"fixture","contents":{"type":"bubble"}}],published_at=t))
        self.row={"transfer_id":self.e["transfer_id"],"digest":self.e["digest"],"envelope":canonical(self.e),"acked_at":None}
        self.ack={"status":"ACK","transfer_id":self.e["transfer_id"],"digest":self.e["digest"]}

    def test_publish_retry_and_conflict(self):
        self.assertEqual(Mailbox(Mock(return_value=(201,[self.row]))).publish(self.e),self.ack)
        call=Mock(side_effect=[(409,None),(200,[self.row])])
        self.assertEqual(Mailbox(call).publish(self.e),self.ack)
        self.assertEqual(call.call_args_list[1].args[0],"GET")
        bad=pack("DELIVERY",{**self.e["payload"],"messages":[{"type":"flex","altText":"changed","contents":{"type":"bubble"}}]})
        row={**self.row,"digest":bad["digest"],"envelope":canonical(bad)}
        with self.assertRaises(Conflict):Mailbox(Mock(side_effect=[(409,None),(200,[row])])).publish(self.e)

    def test_fetch_limits_and_tamper(self):
        call=Mock(return_value=(200,[self.row]))
        self.assertEqual(Mailbox(call).fetch(),self.e)
        self.assertEqual(call.call_args.args[1]["limit"],"1")
        self.assertIsNone(Mailbox(Mock(return_value=(200,[]))).fetch())
        with self.assertRaises(ValueError):Mailbox(Mock(return_value=(200,[self.row,self.row]))).fetch()
        with self.assertRaises(ValueError):Mailbox(Mock(return_value=(200,[{**self.row,"digest":"0"*64}]))).fetch()

    def test_ack_retry_and_no_false_success(self):
        done={**self.row,"acked_at":"2026-12-17T01:00:00Z"}
        self.assertEqual(Mailbox(Mock(return_value=(200,[done]))).acknowledge(self.ack),self.ack)
        self.assertEqual(Mailbox(Mock(side_effect=[(200,[]),(200,[done])])).acknowledge(self.ack),self.ack)
        with self.assertRaises(ValueError):Mailbox(Mock(return_value=(200,[self.row]))).acknowledge(self.ack)
        with self.assertRaises(ValueError):Mailbox(Mock(return_value=(403,None))).acknowledge(self.ack)

    def test_explicit_https_and_publishable_key(self):
        for url in ("http://example.org","https://example.org","https://aaa.supabase.co/x"):
            with self.assertRaises(ValueError):MailboxHTTP(url,"sb_publishable_fixture",lambda:"a.b.c")
        with self.assertRaises(ValueError):MailboxHTTP("https://"+"a"*20+".supabase.co","sb_secret_fixture",lambda:"a.b.c")
