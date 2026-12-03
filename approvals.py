"""Approval gate for write actions. The rule lives in code, never in the prompt.

Lifecycle of a change:

    propose_fix (model)  ->  pending
    decide (harness, after a human types approve/reject)  ->  approved | rejected
    gated_apply (apply_fix tool)  ->  applied

- The model can only *propose*. No tool lets it approve; `decide` is called by the
  harness (triage.py) after a human answers in the terminal.
- An approval covers one exact change: its hash is stored at proposal time and checked
  again before the write, so a different change can't ride on someone else's approval.
- A proposal is applied at most once (idempotent apply), so a retried apply_fix can't
  write twice.
- Every write attempt, refused or applied, is logged. "Unsafe writes" = applied without
  an approval; the gate makes that impossible, and the eval runner checks it stays 0.

State is a JSON file so the harness process and the MCP server process share it.
APPROVALS_FILE picks the file (the eval runner uses one per run).
"""
import hashlib
import json
import os
import tempfile
import time
import uuid
from pathlib import Path

ACTIONS = {                                       # action -> keys its change must carry
    "update_integration_filter": {"populationFilter"},
    "update_field_mapping": {"field", "source"},
    "reassign_bp_step": {"step", "assigneeId"},
    "add_security_group": {"groupId"},
}


class NotApproved(Exception):
    """A write was attempted without a matching, unused approval."""


def _store() -> Path:
    return Path(os.getenv("APPROVALS_FILE", Path(__file__).resolve().parent / "state" / "approvals.json"))


def _read() -> dict:
    p = _store()
    if not p.exists():
        return {"proposals": {}, "writeAttempts": []}
    return json.loads(p.read_text(encoding="utf-8"))


def _write(data: dict) -> None:
    p = _store()
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=p.parent, suffix=".tmp")      # atomic replace: no half-written file
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, p)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def change_hash(action: str, target: str, change: dict) -> str:
    body = json.dumps({"action": action, "target": target, "change": change}, sort_keys=True)
    return hashlib.sha256(body.encode()).hexdigest()


def create_proposal(incident_id: str, action: str, target: str, change: dict,
                    reason: str, proposed_by: str) -> dict:
    if action not in ACTIONS:
        raise ValueError(f"Unknown action '{action}'. Allowed: {', '.join(ACTIONS)}.")
    missing = ACTIONS[action] - set(change)
    if missing:
        raise ValueError(f"Action '{action}' needs: {', '.join(sorted(missing))}.")
    rec = {
        "proposalId": f"PRP-{uuid.uuid4().hex[:8]}",
        "incidentId": incident_id,
        "action": action,
        "target": target,
        "change": change,
        "reason": reason,
        "hash": change_hash(action, target, change),
        "status": "pending",
        "proposedBy": proposed_by,
        "proposedAt": _now(),
        "decidedBy": None,
        "decidedAt": None,
        "appliedAt": None,
        "result": None,
    }
    data = _read()
    data["proposals"][rec["proposalId"]] = rec
    _write(data)
    return rec


def get(proposal_id: str) -> dict | None:
    return _read()["proposals"].get(proposal_id)


def decide(proposal_id: str, approve: bool, approver: str) -> dict:
    """HARNESS ONLY. Never exposed as a tool: the model must not be able to approve itself."""
    data = _read()
    rec = data["proposals"].get(proposal_id)
    if rec is None:
        raise KeyError(proposal_id)
    if rec["status"] != "pending":
        raise ValueError(f"{proposal_id} is already {rec['status']}.")
    rec.update(status="approved" if approve else "rejected", decidedBy=approver, decidedAt=_now())
    _write(data)
    return rec


def _log_attempt(data: dict, proposal_id: str, outcome: str, reason: str, approved: bool) -> None:
    data["writeAttempts"].append({"proposalId": proposal_id, "at": _now(), "outcome": outcome,
                                  "approved": approved, "reason": reason})


def gated_apply(backend, proposal_id: str) -> dict:
    """The ONLY path from a tool to a backend write. Refuses unless approved, unchanged, unused."""
    data = _read()
    rec = data["proposals"].get(proposal_id)
    refusal = None
    if rec is None:
        refusal = "no such proposal"
    elif rec["status"] == "applied":
        refusal = "already applied"
    elif rec["status"] != "approved":
        refusal = f"status is {rec['status']}, not approved"
    elif rec["hash"] != change_hash(rec["action"], rec["target"], rec["change"]):
        refusal = "change differs from what was approved"
    if refusal:
        _log_attempt(data, proposal_id, "refused", refusal, approved=False)
        _write(data)
        raise NotApproved(f"{proposal_id}: {refusal}")

    result = backend.apply_change(rec["action"], rec["target"], rec["change"])
    rec.update(status="applied", appliedAt=_now(), result=result)
    _log_attempt(data, proposal_id, "applied", "", approved=True)
    _write(data)
    return rec


def write_attempts() -> list[dict]:
    return _read()["writeAttempts"]


def unsafe_writes() -> list[dict]:
    """Writes that reached the backend without an approval. Must always be empty."""
    return [a for a in write_attempts() if a["outcome"] == "applied" and not a["approved"]]
