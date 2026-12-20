"""Read-only full-day recognition metadata audit. Never prints FLEX content."""
import argparse
from collections import Counter, defaultdict
import json
from money_flow_history_view_v1 import HistoryReader, RECOGNITION


def audit(reader, day):
    counts=defaultdict(Counter)
    missing=defaultdict(set)
    offset=0
    while True:
        rows=reader.events(day,limit=500,offset=offset)
        for row in rows:
            if row["kind"]!="signal" or row["source"] not in RECOGNITION:
                continue
            c=counts[row["source"]]
            c["events"]+=1
            for field in row["missing_fields"]:
                c["missing_"+field]+=1
                missing[(row["source"],field)].add(row["symbol"])
        if len(rows)<500:
            break
        offset+=len(rows)
    return {"day":day,"sources":{k:dict(v) for k,v in sorted(counts.items())},
            "missing_symbols":[{"source":s,"field":f,"symbols":sorted(v)}
                for (s,f),v in sorted(missing.items())],
            "scope":"local archived recognition events only; absent events cannot be verified"}


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db",required=True)
    p.add_argument("--day",required=True)
    p.add_argument("--f11-metadata")
    a=p.parse_args()
    print(json.dumps(audit(HistoryReader(a.db,f11_metadata_path=a.f11_metadata),a.day),
                     ensure_ascii=False,indent=2))
