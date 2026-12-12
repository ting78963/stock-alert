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

    def test_archive_minute_format_matches_live_and_invalid_prefix_is_unknown(self):
        history = rising_history()
        prior = history[-1]["close"]
        mins = [
            {"minute":"09:59:00", "open":prior, "high":prior+1,
             "low":prior, "close":prior+.8},
            {"minute":"10:00:00", "open":prior, "high":prior*1.045,
             "low":prior, "close":prior*1.045},
        ]
        live = assess_quality(history, mins, "2026-10-26", "10:00:59")
        archive = [dict(r, minute=r["minute"][:5]) for r in mins]
        self.assertTrue(live["six_advantage"])
        self.assertEqual(live, assess_quality(history, archive, "2026-10-26", "10:00"))
        invalid = [dict(mins[0], high=0), mins[1]]
        self.assertEqual(assess_quality(history, invalid, "2026-10-26", "10:00")["status"], "UNKNOWN")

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

    def test_three_card_variants_preserve_original_stat_geometry(self):
        for cls in ("P1","A","B","C"):
            base = notifier.build_flex({"stock_id":"1301","signal_class":cls,
                                        "recognition_time":"10:00:00"})
            original = json.loads(json.dumps(base))
            def stats(card):
                return next(x for x in card["contents"]["body"]["contents"]
                            if x.get("layout")=="horizontal" and len(x.get("contents",[]))==4
                            and all(y.get("layout")=="vertical" for y in x["contents"]))
            for hint in (None,"core","six_advantage"):
                indicators={"osc":.4,"osc_delta":.2,"strong_buy":True,
                            "quality":{"status":"EVALUATED","hint":hint}}
                card=enrich_preview(base,indicators)
                body=card["contents"]["body"]
                texts=[y["text"] for x in body["contents"] for y in x.get("contents",[])
                       if y.get("type")=="text"]
                self.assertLess(texts.index("🔥 強勢辨識訊號 🔥"),
                                next(i for i,t in enumerate(texts) if t.startswith("OSC +")))
                self.assertEqual("💎 四項優勢" in texts,hint=="core")
                self.assertEqual("六項優勢" in texts,hint=="six_advantage")
                self.assertEqual(body.get("backgroundColor"),
                                 "#801B2B" if hint=="six_advantage" else None)
                def geometry(node):
                    if isinstance(node,list):return [geometry(x) for x in node]
                    if isinstance(node,dict):return {k:geometry(v) for k,v in node.items() if k!="color"}
                    return node
                self.assertEqual(geometry(stats(card)),geometry(stats(base)))
                self.assertEqual(base,original)
                self.assertEqual(card["contents"]["size"],base["contents"]["size"])
                if hint=="six_advantage":
                    self.assertIn("無均線壓力・10–11點辨識・漲幅4～5%",texts)
                    self.assertTrue(any(x.get("backgroundColor")=="#FFFFFF" for x in body["contents"]))
            self.assertEqual(enrich_preview(base,{"quality":{"status":"UNKNOWN"}}),base)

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
            self.assertNotIn("四項優勢",str(send.call_args.args[1]))


if __name__ == "__main__":
    unittest.main()
