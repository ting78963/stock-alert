from collections import Counter
from copy import deepcopy
from email import policy
from email.parser import BytesParser
import unittest
from unittest.mock import patch

from f15_eod_signal_report import flex_messages
from .eod_preview import email_parts, sample_report
from .preview import FROM, TO
from .render import text_content
from .test_preview import BodyText


class F15EmailTests(unittest.TestCase):
    def rendered(self, r):
        with (
            patch("f15_eod_signal_report.build_report", side_effect=AssertionError("rebuild forbidden")),
            patch("f15_eod_signal_report.send", side_effect=AssertionError("LINE send forbidden")),
            patch("urllib.request.urlopen", side_effect=AssertionError("network forbidden")),
        ):
            return [BytesParser(policy=policy.default).parsebytes(m.as_bytes())
                    for m in email_parts(r,sender=FROM,recipient=TO)]

    def test_same_columns_order_and_summary_in_mime(self):
        for count in (6,54,120):
            with self.subTest(count=count):
                report=sample_report(count)
                before=deepcopy(report)
                expected=flex_messages(report)
                actual=self.rendered(report)
                self.assertEqual(report,before)
                self.assertEqual(len(actual),len(expected))
                if count>6:
                    self.assertGreater(len(expected),1)
                all_text=[]
                for card,msg in zip(expected,actual):
                    target=list(text_content(card["contents"]["body"]))
                    plain=msg.get_body(preferencelist=("plain",)).get_content()
                    html=msg.get_body(preferencelist=("html",)).get_content()
                    self.assertEqual(target,plain.splitlines())
                    self.assertEqual("".join("".join(BodyText(html).parts).split()),"".join("".join(target).split()))
                    self.assertEqual(str(msg["Subject"])," ".join(card["altText"].split()))
                    self.assertNotRegex(html,r"買進訊號|BUY SIGNAL|\bVCP\b|https?://")
                    all_text.extend(target)
                self.assertEqual(sum(t.startswith("V 為獨立") for t in all_text),1)
                for name,occurrences in Counter(row["stock_name"] for row in report["rows"]).items():
                    self.assertEqual(all_text.count(name),occurrences)
                if count == 6:
                    self.assertIn("訊號 6 筆｜不重複 5 檔",all_text)
                    self.assertIn("V 不重複 1 檔",all_text)
                    self.assertIn("漲幅 / 收盤",all_text)

    def test_no_signal_means_no_mail_like_existing_line(self):
        self.assertEqual(self.rendered(None),[])
        self.assertEqual(self.rendered(sample_report(0)),[])
