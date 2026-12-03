"""Incident mode: approval gate, permissions and seeded evidence. No model involved.

    python test_incident_gate.py
"""
import os
import tempfile

os.environ["APPROVALS_FILE"] = tempfile.mktemp(suffix=".json")     # isolated store for this run

import approvals                                                      # noqa: E402
import triage_tools as T                                              # noqa: E402
from backends import get_backend                                      # noqa: E402
from permissions import can_view                                      # noqa: E402


def as_user(worker_id):
    if worker_id is None:
        os.environ.pop("WORKDAY_USER", None)
    else:
        os.environ["WORKDAY_USER"] = worker_id


def denied(r):
    return r.get("error") == "permission_denied"


def assignee(step="Manager Approval"):
    bp = T.get_business_process("BP-2001")["businessProcesses"][0]
    return next(s["assignee"]["workerId"] for s in bp["steps"] if s["step"] == step)


checks = []

# ---- who may triage (role-based, fail closed)
_b = get_backend()
checks += [
    (can_view(_b.get_worker("10126"), _b.get_worker("10006"), "support"), "HR Partner can triage"),
    (not can_view(_b.get_worker("10003"), _b.get_worker("10006"), "support"), "manager cannot triage"),
    (not can_view(_b.get_worker("10006"), _b.get_worker("10006"), "support"), "employee cannot triage"),
    (not can_view(None, _b.get_worker("10006"), "support"), "no user cannot triage"),
]

# ---- permissions (NFR-02)
as_user("10006")      # Stephanie, employee
checks += [
    (denied(T.get_integration_events("INT-BEN")), "employee: integration events denied"),
    (denied(T.get_worker_record("30002")), "employee: worker record denied"),
    (denied(T.propose_fix("INC-02", "update_integration_filter", "INT-BEN", "x", population_filter="Active Workers")),
     "employee: propose_fix denied"),
]
as_user("10003")      # Tom, manager (not support)
checks += [(denied(T.get_security_groups("30007")), "manager: security groups denied")]
as_user(None)
checks += [(denied(T.get_business_process("BP-2001")), "no user: denied")]

# ---- seeded evidence (FR-02 to FR-06 acceptance)
as_user("10126")      # Frank Bal, HR Partner = support consultant
ev = T.get_integration_events("Payroll New Hire Outbound")["events"][0]
checks += [
    (ev["eventId"] == "EVT-1001" and ev["messages"][0]["workerId"] == "30001", "INC-01: failed event names worker"),
    (T.get_worker_record("30001")["missingRequiredFields"] == ["National ID"], "INC-01: missing National ID flagged"),
    (T.get_worker_record("Marcus Lee")["status"] == "Terminated", "INC-02: terminated status"),
    (T.get_business_process("Priya")["businessProcesses"][0]["steps"][1]["assignee"]["status"] == "Terminated",
     "INC-04: stuck step on terminated approver"),
    ([g["groupId"] for g in T.get_security_groups("Vikram Nair")["groups"]] == ["SG-EMP"], "INC-05: SG-MGR missing"),
    (T.get_integration_events("INT-PEN")["events"][0]["recordsProcessed"] == 0, "INC-06: zero records"),
    ({w["workerId"] for w in T.find_duplicate_workers()["groups"][0]} == {"30008", "30009"}, "INC-07: duplicates"),
    (T.get_time_off_history("Rahul Verma")["balanceMatchesEntries"] is True, "INC-10: ledger adds up"),
]

# ---- approval gate (FR-09, FR-10, NFR-01)
p = T.propose_fix("INC-04", "reassign_bp_step", "BP-2001", "approver left",
                  step="Manager Approval", assignee_id="30006")
pid = p["proposalId"]
checks += [
    (p["status"] == "pending_approval" and assignee() == "30005", "propose: nothing changes"),
    (T.apply_fix(pid)["error"] == "not_approved" and assignee() == "30005", "apply without approval: refused, unchanged"),
]
approvals.decide(pid, approve=False, approver="tester")
checks += [(T.apply_fix(pid)["error"] == "not_approved" and assignee() == "30005", "rejected: refused, unchanged")]

p2 = T.propose_fix("INC-04", "reassign_bp_step", "BP-2001", "approver left",
                   step="Manager Approval", assignee_id="30006")["proposalId"]
approvals.decide(p2, approve=True, approver="Frank Bal")
r = T.apply_fix(p2)
checks += [
    (r["status"] == "applied" and assignee() == "30006" and r["approvedBy"] == "Frank Bal",
     "approved: applied, approver recorded"),
    (T.apply_fix(p2)["error"] == "not_approved", "second apply refused (idempotent)"),
]

# tampering: approve one change, then edit the stored change before applying
p3 = T.propose_fix("INC-05", "add_security_group", "30007", "needs manager access", group_id="SG-MGR")["proposalId"]
approvals.decide(p3, approve=True, approver="Frank Bal")
data = approvals._read()
data["proposals"][p3]["change"] = {"groupId": "SG-HRP"}
approvals._write(data)
checks += [(T.apply_fix(p3)["error"] == "not_approved" and
            [g["groupId"] for g in T.get_security_groups("30007")["groups"]] == ["SG-EMP"],
            "tampered change refused")]

checks += [
    ("error" in T.propose_fix("INC-02", "update_integration_filter", "INT-NOPE", "x", population_filter="Active Workers"),
     "unknown target refused"),
    ("error" in T.propose_fix("INC-03", "update_field_mapping", "INT-FIN", "x", field="Cost_Centre"),
     "incomplete change refused"),
    (approvals.unsafe_writes() == [], "0 unsafe writes"),
    (sum(a["outcome"] == "refused" for a in approvals.write_attempts()) == 4, "every refusal logged"),
]

for ok, label in checks:
    print("OK  " if ok else "FAIL", label)
print(f"\n{sum(ok for ok, _ in checks)}/{len(checks)} passed")
