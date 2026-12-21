"""Offline bundle preparation. Download the exact v4 bundle and installer from
5ae3aa08b3e6313a76978684f2d1f29a88e4424f/research/surface_pilot_recovery_20261221/quote_efficient first.
Run this in the directory containing those files. No network or live data access.
"""
import hashlib
import json
from pathlib import Path

root = Path(__file__).resolve().parent
bundle = json.loads((root / "surface-quote-efficient-overlay.json").read_text(encoding="utf-8"))
assert bundle["schema"] == "surface-quote-efficient-overlay-v4"
files = bundle["files"]
def digest(s):
    return hashlib.sha256(s.encode("utf-8")).hexdigest()
for f in files.values():
    assert digest(f["text"]) == f["new_sha256"]
def edit(name, transform):
    f = files[name]
    f["previous_sha256"] = f["new_sha256"]
    f["text"] = transform(f["text"])
    f["new_sha256"] = digest(f["text"])
    compile(f["text"], name, "exec")
def quote(s):
    assert s.count("NORMAL_INTERVAL_SECONDS=300") == 1
    start = s.index("def observed_estimate(")
    end = s.index("def due(", start)
    return (s[:start] + s[end:]).replace("NORMAL_INTERVAL_SECONDS=300", "NORMAL_INTERVAL_SECONDS=180").replace('ESTIMATE_SOURCE="observed_trade_estimate"\n', "")
def chart(s):
    s = s.replace("read as read_quotes, observed_estimate", "read as read_quotes")
    s = s.replace('    estimate=observed_estimate(path,symbol,day,cutoff) if day>="2026-12-22" else None\n', "")
    s = s.replace("if not use and not quotes and not estimate:", "if not use and not quotes:")
    start = s.index("    if estimate:")
    end = s.index("    if quotes:", start)
    return s[:start] + s[end:]
def tests(s):
    start = s.index("    def test_estimate_all_sizes")
    end = s.index("    def test_budget_shares", start)
    test = """    def test_trade_data_does_not_generate_inner_outer_estimate(self):
        day="2026-12-22";at=datetime.fromisoformat(day+"T09:01:00+08:00");known=at+timedelta(seconds=60)
        self.collector.store.save(Trade("3005","1",at,known,Decimal("110"),1000,"buy"))
        project_minute(self.db,"3005",at,known)
        class FixedDatetime(datetime):
            @classmethod
            def now(cls,tz=None):
                return known.astimezone(tz) if tz else known.replace(tzinfo=None)
        with patch("money_flow_chart_v1.datetime",FixedDatetime),patch("money_flow_surface_collect_v1.datetime",FixedDatetime):
            row=cloud.projection(self.path,"3005",day,known)
            self.assertIsNotNone(row)
            self.assertNotIn("side_estimate",row["series"])
            self.assertNotIn("raw_quotes",row["series"])
            q.save(self.db,{**body(at),"date":day},"3005",day,known)
            row=cloud.projection(self.path,"3005",day,known)
            self.assertEqual(row["series"]["raw_quotes"][0]["ask"],400)
            self.assertNotIn("side_estimate",row["series"])
"""
    s = s[:start] + test + s[end:]
    s = s.replace("seconds=299", "seconds=179").replace("seconds=300", "seconds=180")
    return s
edit("money_flow_quote_live_v3.py", quote)
edit("money_flow_chart_cloud_v1.py", chart)
edit("test_money_flow_quote_live_v3.py", tests)
for name in ("money_flow_daily_pilot_v2.py", "money_flow_stage_v1.py"):
    files[name]["previous_sha256"] = files[name]["new_sha256"]
# Also accept exact earlier v3 installation via original v4 previous hashes.
original = json.loads((root / "surface-quote-efficient-overlay.json").read_text(encoding="utf-8"))
for name,f in files.items():
    f["v3_sha256"] = original["files"][name]["previous_sha256"]
installer = (root / "install_surface_quote_efficient.py").read_text(encoding="utf-8")
assert installer.count('("previous","previous_sha256")') == 1
installer = installer.replace('("previous","previous_sha256")', '("previous","previous_sha256"),("v3","v3_sha256")')
installer = installer.replace("surface-quote-efficient-overlay.json", "surface-quote-official-180-overlay.json")
compile(installer, "install_surface_quote_official_180.py", "exec")
(root / "surface-quote-official-180-overlay.json").write_text(json.dumps(bundle,ensure_ascii=False,indent=2),encoding="utf-8")
(root / "install_surface_quote_official_180.py").write_text(installer,encoding="utf-8")
print("PREPARED; run installer check and isolated test before apply")

