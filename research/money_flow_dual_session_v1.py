"""Offline session audit; no strategy execution or formal account activation."""
from money_flow_dual_replay_v1 import ACCOUNTS, require_date, check_digest
from money_flow_signal_archive_v1 import canonical

class SessionAudit:
    def __init__(self, db):
        self.db=db
        db.executescript("""
        CREATE TABLE IF NOT EXISTS dual_session_audit(
          account TEXT NOT NULL, day TEXT NOT NULL, strategy_hash TEXT NOT NULL,
          status TEXT NOT NULL, detail TEXT NOT NULL, PRIMARY KEY(account,day));
        CREATE TRIGGER IF NOT EXISTS dual_session_no_update
          BEFORE UPDATE ON dual_session_audit BEGIN SELECT RAISE(ABORT,'immutable'); END;
        CREATE TRIGGER IF NOT EXISTS dual_session_no_delete
          BEFORE DELETE ON dual_session_audit BEGIN SELECT RAISE(ABORT,'immutable'); END;
        """)

    def record(self, account, day, strategy_hash, status, detail):
        if account not in ACCOUNTS or status not in {
            "COMPLETED","NO_TRADE","MISSING","FAILED","UNFILLED"}:
            raise ValueError("invalid session outcome")
        require_date(day)
        check_digest(strategy_hash)
        if not isinstance(detail,dict) or not detail.get("reason"):
            raise ValueError("explicit reason required")
        row=(account,day,strategy_hash,status,canonical(detail))
        with self.db:
            old=self.db.execute("SELECT * FROM dual_session_audit WHERE account=? AND day=?",
                                (account,day)).fetchone()
            if old is not None:
                if tuple(old)!=row:
                    raise ValueError("immutable session conflict")
                return False
            self.db.execute("INSERT INTO dual_session_audit VALUES (?,?,?,?,?)",row)
        return True

    def missing(self, trading_days):
        days=[require_date(d).isoformat() for d in trading_days]
        if days!=sorted(set(days)):
            raise ValueError("calendar must be ordered and unique")
        recorded={(r[0],r[1]) for r in self.db.execute("SELECT account,day FROM dual_session_audit")}
        return [(a,d) for d in days for a in ACCOUNTS if (a,d) not in recorded]
