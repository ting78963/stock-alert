"""Offline account adapter. No production DB, strategy execution or network.
Reuse PaperLedger accounting; do not bypass its existing evidence checks.
"""
import sqlite3
from types import SimpleNamespace
from money_flow_paper_v1 import PaperLedger
from money_flow_dual_replay_v1 import ACCOUNTS, signal_age, require_date

class DualAccounts:
    def __init__(self, *, capital_cents):
        self._db = sqlite3.connect(":memory:")
        self._db.row_factory = sqlite3.Row
        archive = SimpleNamespace(db=self._db)
        self._accounts = {name: PaperLedger(archive, None, account=name,
            capital_cents=capital_cents, mode="offline_replay") for name in ACCOUNTS}
        self._db.execute("""CREATE TABLE signal_anchors (
            account TEXT NOT NULL, signal_id TEXT NOT NULL, signal_day TEXT NOT NULL,
            PRIMARY KEY(account,signal_id))""")
        self._db.commit()

    def state(self, account):
        return self._accounts[account].account_state()

    def performance(self, account):
        return self._accounts[account].performance()

    def anchor(self, account, signal_id, signal_day):
        if account not in ACCOUNTS or not isinstance(signal_id,str) or not signal_id:
            raise ValueError("invalid account or signal")
        require_date(signal_day)
        with self._db:
            self._db.execute("INSERT OR IGNORE INTO signal_anchors VALUES (?,?,?)",
                             (account,signal_id,signal_day))
            old = self._db.execute("SELECT signal_day FROM signal_anchors WHERE account=? AND signal_id=?",
                                   (account,signal_id)).fetchone()[0]
            if old != signal_day:
                raise ValueError("original signal day is immutable")

    def age(self, account, signal_id, current_day, trading_days):
        row = self._db.execute("SELECT signal_day FROM signal_anchors WHERE account=? AND signal_id=?",
                               (account,signal_id)).fetchone()
        if row is None:
            raise ValueError("unknown signal anchor")
        return signal_age(row[0],current_day,trading_days)

    def close(self):
        self._db.close()
