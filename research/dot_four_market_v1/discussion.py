"""Append-only Hamilton/DOT discussion, using the existing transparency mechanism."""
import argparse
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"dot_trade_transparency_v1"))
from ledger_report import add_note, respond
from engine import ACCOUNTS

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--ledger",required=True);p.add_argument("--discussion",required=True)
    sub=p.add_subparsers(dest="command",required=True)
    n=sub.add_parser("note");n.add_argument("--account",choices=ACCOUNTS,required=True)
    n.add_argument("--decision",required=True);n.add_argument("--author",required=True)
    n.add_argument("--kind",choices=("opinion","response","hypothesis","approval"),required=True)
    n.add_argument("--message",required=True);n.add_argument("--reply-to")
    r=sub.add_parser("respond");r.add_argument("--account",choices=ACCOUNTS,required=True)
    r.add_argument("--reply-to",required=True);r.add_argument("--message")
    a=p.parse_args()
    if Path(a.ledger).resolve()==Path(a.discussion).resolve():raise ValueError("separate discussion required")
    print(add_note(a) if a.command=="note" else respond(a))
if __name__=="__main__":main()

