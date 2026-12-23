"""Checks for the Postgres approval store. Needs a running database:

    docker compose up -d
    export APPROVALS_DB_URL=postgresql://admin:secret@localhost:5432/triage
    python test_approvals_pg.py

Each run uses its own incident id, so old rows don't affect the checks.
"""
import os
import sys
import threading
import time
import uuid

if not os.getenv("APPROVALS_DB_URL"):
    sys.exit("Set APPROVALS_DB_URL first (see the docstring).")

import approvals  # noqa: E402


class FakeBackend:
    """Counts writes, so we can prove how many reached the 'system'."""

    def __init__(self):
        self.writes = 0
        self.lock = threading.Lock()

    def apply_change(self, action, target, change):
        time.sleep(0.2)                           # a real Workday write takes time
        with self.lock:
            self.writes += 1
        return {"applied": True, "action": action, "target": target}


def refused(fn) -> bool:
    try:
        fn()
        return False
    except approvals.NotApproved:
        return True


run = f"PGTEST-{uuid.uuid4().hex[:6]}"
backend = FakeBackend()


def propose():
    return approvals.create_proposal(run, "add_security_group", "30007", {"groupId": "SG-MGR"},
                                     reason="test", proposed_by="tester")["proposalId"]


checks = []

# 1. lifecycle
p1 = propose()
checks += [
    (approvals.get(p1)["status"] == "pending", "proposal stored as pending"),
    (refused(lambda: approvals.gated_apply(backend, p1)), "apply before approval: refused"),
]
approvals.decide(p1, approve=True, approver="Frank Bal")
rec = approvals.gated_apply(backend, p1)
checks += [
    (rec["status"] == "applied" and rec["decidedBy"] == "Frank Bal", "approved: applied, approver recorded"),
    (refused(lambda: approvals.gated_apply(backend, p1)), "second apply: refused (idempotent)"),
    (refused(lambda: approvals.gated_apply(backend, "PRP-doesnotexist")), "unknown proposal: refused"),
]

# 2. decide twice
p2 = propose()
approvals.decide(p2, approve=False, approver="tester")
try:
    approvals.decide(p2, approve=True, approver="tester")
    decided_twice = True
except ValueError:
    decided_twice = False
checks += [
    (not decided_twice, "a decided proposal can't be decided again"),
    (refused(lambda: approvals.gated_apply(backend, p2)), "rejected: refused"),
]

# 3. tampering: change the stored change after approval, directly in the database
p3 = propose()
approvals.decide(p3, approve=True, approver="Frank Bal")
with approvals._conn() as conn:
    conn.execute("""UPDATE proposals SET change = '{"groupId": "SG-HRP"}'::jsonb
                    WHERE proposal_id = %s""", (p3,))
checks += [(refused(lambda: approvals.gated_apply(backend, p3)), "tampered change: refused")]

# 4. the race: 10 threads apply the same approved proposal at once
p4 = propose()
approvals.decide(p4, approve=True, approver="Frank Bal")
writes_before = backend.writes
outcomes = []
start = threading.Barrier(10)


def racer():
    start.wait()                                  # release all 10 at the same moment
    outcomes.append("refused" if refused(lambda: approvals.gated_apply(backend, p4)) else "applied")


threads = [threading.Thread(target=racer) for _ in range(10)]
for t in threads:
    t.start()
for t in threads:
    t.join()
checks += [
    (outcomes.count("applied") == 1 and backend.writes - writes_before == 1,
     "10 concurrent applies: exactly 1 write (FOR UPDATE)"),
]

# 5. the audit log
mine = [a for a in approvals.write_attempts() if a["proposalId"] in {p1, p2, p3, p4, "PRP-doesnotexist"}]
refusals_expected = 2 + 1 + 1 + 9 + 1             # p1 (before, twice) + p2 + p3 + 9 racers + unknown
checks += [
    (sum(a["outcome"] == "refused" for a in mine) >= refusals_expected, "every refusal logged, incl. unknown id"),
    (sum(a["outcome"] == "applied" for a in mine) == 2, "2 applied writes logged (p1, p4)"),
    (all(a["approved"] for a in mine if a["outcome"] == "applied"), "0 unsafe writes"),
]

failed = 0
for ok, name in checks:
    print(("OK   " if ok else "FAIL ") + name)
    failed += not ok
print(f"\n{len(checks) - failed}/{len(checks)} passed")
sys.exit(1 if failed else 0)