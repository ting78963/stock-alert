import unittest
from copy import deepcopy
from unittest.mock import patch

from f15_eod_signal_report import MUTED, TEXT, build_report, row
from .eod_preview import sample_report, email_parts
from .preview import FROM, TO
from .render import text_content

class RecognitionTimesTest(unittest.TestCase):
    def setUp(self):
        self.r=next(x for x in sample_report()["rows"] if x["stock_id"]=="0004")

    def test_delayed_row_only_changes_one_single_line_node(self):
        r=dict(self.r,discovered_at="10:40:00")
        old=row(dict(r,live_known_time=None,discovered_at=None))
        new=row(r)
        self.assertEqual(list(text_content(new["contents"][1])),["10:42/09:37","+65m"])
        label=new["contents"][1]["contents"][0]
        self.assertEqual([s["color"] for s in label["contents"]],[TEXT,TEXT,MUTED])
        self.assertEqual(label["size"],"sm")
        self.assertEqual([s["size"] for s in label["contents"]],["13px"]*3)
        self.assertIs(label["wrap"],False)
        normalized=deepcopy(new)
        normalized["contents"][1]["contents"][0]=old["contents"][1]["contents"][0]
        self.assertEqual(old,normalized)

    def test_existing_archive_raw_discovery_and_original_delay_are_independent(self):
        # Arbitrarily different delay is deliberately preserved; times are not derived from it.
        got=row(dict(self.r,live_known_time=None,discovered_at="10:42:59",delay_seconds=180))
        self.assertEqual(list(text_content(got["contents"][1])),["10:42/09:37","+3m"])

    def test_missing_invalid_and_undelayed(self):
        for fields, expected in [
            (dict(live_known_time=None),["09:37","+65m"]),
            (dict(live_known_time="invalid"),["09:37","+65m"]),
            (dict(live_known_time="99:99"),["09:37","+65m"]),
            (dict(delay_seconds=0),["09:37","—"]),
        ]:
            self.assertEqual(list(text_content(row(dict(self.r,**fields))["contents"][1])),expected)

    def test_report_keeps_actual_source_and_the_existing_delay_calculation(self):
        day="2026-12-11"
        event=dict(date=day,stock_id="0004",signal_class="B",recognition_time="09:37:00",
                   live_known_time="10:42:27",discovered_at="10:40:00",late_discovery=True)
        engine=dict(find_key=lambda:("unused",None),fetch=lambda *_:[],
                    adapt=lambda *_:[{"minute":"09:37","close":105.0},{"minute":"13:30","close":106.0}],
                    fetch_prev=lambda *_:(None,100.0,None))
        with (patch("f15_eod_signal_report.load_events",return_value=[event]),
              patch("f15_eod_signal_report.load_vcp_events",return_value=[]),
              patch("f15_eod_signal_report.runpy.run_path",return_value=engine),
              patch("f15_eod_signal_report.atomic"),
              patch("urllib.request.urlopen",side_effect=AssertionError("no network"))):
            report=build_report(day)
        result=report["rows"][0]
        self.assertEqual(result["live_known_time"],"10:42:27")
        self.assertEqual(result["delay_seconds"],63*60)
        self.assertEqual(list(text_content(row(result)["contents"][1])),["10:42/09:37","+63m"])

    def test_full_email_and_plain_text_show_same_pairs(self):
        report=sample_report()
        msg,=email_parts(report,sender=FROM,recipient=TO)
        for text in ["09:57/09:54","10:42/09:37","+3m","+65m"]:
            self.assertIn(text,msg.get_body(preferencelist=("plain",)).get_content())
        html=msg.get_body().get_content()
        self.assertIn("color:#9298A2;\">09:37</span>",html)
        self.assertIn("background-color:#FDE9EB",html)
