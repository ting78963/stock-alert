"""Create and verify a prospective local policy seal. No market access."""
import argparse
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from engine import RULES, digest, ts, at

ROOT=Path(__file__).resolve().parent
FILES=("engine.py","policy_close_v2.py","run_four.py","metrics_v2.py","benchmark.py","slot_study.py","seal.py")
def code_hash():
    return {f:hashlib.sha256((ROOT/f).read_text(encoding="utf-8-sig").encode("utf8")).hexdigest() for f in FILES}
def file_hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest() if path else None
def verify(path,first_day,learning=None,slots=5):
    doc=json.loads(Path(path).read_text(encoding="utf8"))
    body=doc["seal"]
    if digest(body)!=doc["sha256"] or body["code"]!=code_hash() or body["rules"]!=RULES:
        raise ValueError("seal or policy mismatch")
    if body.get("slots")!=slots:raise ValueError("slot policy differs from seal")
    if ts(body["created_at"])>=at(first_day,"09:00:00"):
        raise ValueError("seal must precede the first market session")
    if body.get("learning_sha256")!=file_hash(learning):
        raise ValueError("learning source differs from sealed source")
    return doc["sha256"]
def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--output",required=True);p.add_argument("--learning-from");p.add_argument("--slots",type=int,choices=[3,5,7,10],default=5)
    a=p.parse_args()
    body=dict(created_at=ts(datetime.now(timezone.utc)),code=code_hash(),rules=RULES,
              learning_sha256=file_hash(a.learning_from),slots=a.slots,scope="prospective candidate; not proof of unseen data")
    with Path(a.output).open("x",encoding="utf8") as f:
        json.dump(dict(seal=body,sha256=digest(body)),f,ensure_ascii=False,indent=2)
if __name__=="__main__":main()

