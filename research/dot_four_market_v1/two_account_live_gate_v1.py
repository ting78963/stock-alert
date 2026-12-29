"""Record the actual research cutover; never replay signals missed during downtime."""
import hashlib
import json
import sys
from pathlib import Path
import forward
import two_account_forward_v1 as two
from engine import digest, ts
from governance_v1 import require


def code_hash():
    return hashlib.sha256(Path(__file__).read_text(encoding="utf-8-sig").encode()).hexdigest()


def create(path, policy):
    two.verify_seal(policy)
    body = dict(cutover_at=forward.now_stamp(), code_sha256=code_hash(),
                policy_sha256=hashlib.sha256(Path(policy).read_bytes()).hexdigest())
    with Path(path).open("x", encoding="utf8") as f:
        json.dump(dict(body=body, sha256=digest(body)), f, indent=2)


def install(path, policy):
    doc = json.loads(Path(path).read_text(encoding="utf8"))
    b = doc["body"]
    require(doc["sha256"] == digest(b) and b["code_sha256"] == code_hash()
            and b["policy_sha256"] == hashlib.sha256(Path(policy).read_bytes()).hexdigest(),
            "cutover seal mismatch")
    original = forward.surface_signals
    def after_cutover(*args, **kwargs):
        return [s for s in original(*args, **kwargs) if ts(s["received_at"]) >= b["cutover_at"]]
    forward.surface_signals = after_cutover


if __name__ == "__main__":
    # The gate lives beside the policy manifest in the private research root.
    i = sys.argv.index("--manifest")
    policy = Path(sys.argv[i + 1])
    install(policy.with_name("two-account-cutover-v1.json"), policy)
    two.main()
