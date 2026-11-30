import json
import sqlite3
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

import line_signal_notifier_v3 as notifier
from line_indicator_snapshot_v1 import compute_indicators
from line_indicator_flex_preview_v1 import enrich_preview
from line_quality_hint_v1 import assess_quality


def rising_history(count=180):
    day = date(2025, 1, 2)
    rows = []
    week_index = -1
    last_week = None
    while len(rows) < count:
        if day.weekday() < 5:
            week = day.isocalendar()[:2]
            if week != last_week:
                week_index += 1
                last_week = week
            close = 80 + week_index * 2.0
            rows.append({"date": day.isoformat(), "open": close-.2,
                         "high": close+1, "low": close-(1+week_index*.2),
                         "close": close})
        day += timedelta(days=1)
    return rows


class QualityHintTests(unittest.TestCase):
    def test_quality_core_and_six_use_recognition_price_and_prior_minute_osc(self):
        history = rising_history()
        prior = history[-1]["close"]
        mins = [
            {"date":"2026-10-26", "minute":"09:59:00", "open":prior,
             "high":prior+1, "low":prior, "close":prior+.8},
            {"date":"2026-10-26", "minute":"10:00:00", "open":prior+.8,
             "high":prior*1.045, "low":prior+.8, "close":prior*1.045},
        ]
        quality = assess_quality(history, mins, "2026-10-26", "10:00:59")
        self.assertEqual(quality["status"], "EVALUATED")
        self.assertTrue(quality["core"], quality)
        self.assertTrue(quality["six_advantage"], quality)
        self.assertEqual(quality["hint"], "six_advantage")
        self.assertEqual(quality["inputs"]["osc_time_policy"], "strictly_before_recognition_minute")
        self.assertAlmostEqual(quality["inputs"]["gain_pct"], 4.5)

    def test_six_is_lower_inclusive_upper_exclusive_and_hour_10(self):
        history = rising_history()
        prior = history[-1]["close"]
        for tm, pct, expected in (("10:05:00",4.0,True),
                                  ("10:05:00",5.0,False),
                                  ("09:59:00",4.5,False)):
            mins = [{"date":"2026-10-26", "minute":"09:58:00",
                     "open":prior, "high":prior+1, "low":prior,
                     "close":prior+.8},
                    {"date":"2026-10-26", "minute":tm,
                     "open":prior, "high":prior*(1+pct/100),
                     "low":prior, "close":prior*(1+pct/100)}]
            result = assess_quality(history, mins, "2026-10-26", tm[:5]+":59")
            self.assertEqual(result["six_advantage"], expected, (tm,pct,result))

    def test_missing_price_or_short_history_is_unknown(self):
        history = rising_history()
        self.assertEqual(assess_quality(history[:100], [], "2026-10-26", "10:00:59")["status"], "UNKNOWN")
        self.assertEqual(assess_quality(history, [], "2026-10-26", "10:00:59")["reason"],
                         "recognition_minute_price_missing_or_ambiguous")

    def test_quality_adds_only_one_line_and_preserves_existing_fire_line(self):
        base = notifier.build_flex({"stock_id":"1301", "signal_class":"A",
                                    "recognition_time":"10:00:00"})
        indicators = {"osc":.4, "osc_delta":.2, "strong_buy":True,
                      "quality":{"status":"EVALUATED", "hint":"six_advantage"}}
        enriched = enrich_preview(base, indicators)
        body = enriched["contents"]["body"]["contents"]
        panel = next(x for x in body if x.get("type")=="box" and
                     any("OSC" in y.get("text","") for y in x.get("contents",[])))
        texts = [x["text"] for x in panel["contents"]]
        self.assertIn("🔥 強勢買進訊號 🔥", texts)
        self.assertEqual(sum("六項優勢符合" in t or "四項核心符合" in t for t in texts), 1)
        self.assertEqual(len(body), len(base["contents"]["body"]["contents"])+1)

    def test_core_hint_and_unknown_do_not_add_extra_lines(self):
        base = notifier.build_flex({"stock_id":"1301", "signal_class":"A",
                                    "recognition_time":"10:00:00"})
        core = enrich_preview(base, {"quality":{"status":"EVALUATED","hint":"core"}})
        unknown = enrich_preview(base, {"quality":{"status":"UNKNOWN","hint":None}})
        self.assertIn("四項核心符合", str(core))
        self.assertEqual(len(core["contents"]["body"]["contents"]),
                         len(base["contents"]["body"]["contents"])+1)
        self.assertEqual(unknown, base)

    def test_sent_event_persists_exact_flex_and_quality_snapshot(self):
        event = {"schema":"b_signal_event_v1", "date":"2026-10-26",
                 "stock_id":"1301", "stock_name":"台塑", "signal_class":"A",
                 "discovered_at":"10:01:00", "recognition_time":"10:00:00",
                 "live_known_time":"10:00:00", "late_discovery":False,
                 "a2_end":"09:59:00", "a2_vr":2.0, "early_high_pct":4.5}
        indicators = {"osc":.5,"osc_delta":.2,"quality":{"schema":"line_quality_v1",
                      "status":"EVALUATED","reason":None,"core":True,
                      "six_advantage":True,"hint":"six_advantage"}}
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as temp:
            path=Path(temp)/"event.json"
            path.write_text(json.dumps(event),encoding="utf-8")
            minute_dir=Path(temp)/"b_live_runner_v2_p1"/"2026-10-26"/"1301"
            minute_dir.mkdir(parents=True)
            (minute_dir/"canonical_minutes.jsonl").write_text(
                json.dumps({"date":"2026-10-26","minute":"10:00:00",
                            "open":10,"high":11,"low":10,"close":10.5})+"\n",
                encoding="utf-8")
            import line_indicator_snapshot_v1 as snapshot
            with patch("sys.argv",["notifier",str(path),"--send"]), \
                 patch.dict("os.environ",{"PRODUCTION_STATE_DIR":temp}), \
                 patch.object(snapshot,"compute_indicators",return_value=indicators), \
                 patch.object(notifier,"send",return_value=200) as send:
                notifier.main()
            saved=json.loads(path.read_text(encoding="utf-8"))
            self.assertTrue(saved["line_sent"])
            self.assertEqual(saved["line_flex_v3_snapshot"],send.call_args.args[1])
            self.assertEqual(saved["line_indicator_snapshot_v1"],
                             {k:v for k,v in indicators.items() if k!="quality"})
            self.assertEqual(saved["line_quality_assessment_v1"],indicators["quality"])
            from f15_trajectory_store import event_meta
            archived=event_meta(saved)
            self.assertEqual(archived["line_flex_v3_snapshot"],saved["line_flex_v3_snapshot"])
            self.assertEqual(archived["line_quality_assessment_v1"],saved["line_quality_assessment_v1"])

    def test_missing_quality_inputs_still_send_original_card_and_persist_unknown(self):
        event = {"schema":"b_signal_event_v1", "date":"2026-10-26",
                 "stock_id":"1301", "signal_class":"A",
                 "discovered_at":"10:01:00", "recognition_time":"10:00:00",
                 "live_known_time":"10:00:00", "late_discovery":False,
                 "a2_end":"09:59:00", "a2_vr":2.0, "early_high_pct":4.5}
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as temp:
            path=Path(temp)/"event.json"
            path.write_text(json.dumps(event),encoding="utf-8")
            minute_dir=Path(temp)/"b_live_runner_v2_p1"/"2026-10-26"/"1301"
            minute_dir.mkdir(parents=True)
            (minute_dir/"canonical_minutes.jsonl").write_text(
                json.dumps({"date":"2026-10-26","minute":"10:00:00",
                            "open":10,"high":11,"low":10,"close":10.5})+"\n",
                encoding="utf-8")
            import line_indicator_snapshot_v1 as snapshot
            with patch("sys.argv",["notifier",str(path),"--send"]), \
                 patch.dict("os.environ",{"PRODUCTION_STATE_DIR":temp}), \
                 patch.object(snapshot,"compute_indicators",return_value={}), \
                 patch.object(notifier,"send",return_value=200) as send:
                notifier.main()
            saved=json.loads(path.read_text(encoding="utf-8"))
            self.assertTrue(saved["line_sent"])
            self.assertEqual(saved["line_quality_assessment_v1"]["status"],"UNKNOWN")
            self.assertNotIn("四項核心符合",str(send.call_args.args[1]))


if __name__ == "__main__":
    unittest.main()
