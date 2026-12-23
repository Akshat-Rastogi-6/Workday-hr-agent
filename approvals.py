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

Storage, shared by the harness process and the MCP server process:
- Postgres when APPROVALS_DB_URL is set (e.g. postgresql://admin:secret@localhost:5432/triage).
  gated_apply locks the proposal row (SELECT ... FOR UPDATE), so two concurrent applies
  can't both write.
- Otherwise a JSON file; APPROVALS_FILE picks it (tests and the eval runner use one per run).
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


# ---------------------------------------------------------------- Postgres storage
def _db_url() -> str | None:
    return os.getenv("APPROVALS_DB_URL")          # read per call, like APPROVALS_FILE


def _conn():
    import psycopg                                # imported here so JSON mode needs no driver
    from psycopg.rows import dict_row
    return psycopg.connect(_db_url(), row_factory=dict_row)


def _jsonb(value):
    from psycopg.types.json import Jsonb
    return Jsonb(value)


_COLUMNS = {                                      # db column -> key the rest of the code expects
    "proposal_id": "proposalId", "incident_id": "incidentId", "action": "action",
    "target": "target", "change": "change", "reason": "reason", "hash": "hash",
    "status": "status", "proposed_by": "proposedBy", "proposed_at": "proposedAt",
    "decided_by": "decidedBy", "decided_at": "decidedAt", "applied_at": "appliedAt",
    "result": "result",
}


def _iso(ts):
    return ts.isoformat() if ts is not None else None


def _to_record(row: dict) -> dict:
    """A proposals row -> the same camelCase dict the JSON store returns."""
    rec = {key: row[col] for col, key in _COLUMNS.items()}
    for key in ("proposedAt", "decidedAt", "appliedAt"):
        rec[key] = _iso(rec[key])
    return rec


def _log_attempt_pg(conn, proposal_id: str, outcome: str, reason: str, approved: bool) -> None:
    conn.execute(
        "INSERT INTO write_attempts (proposal_id, outcome, approved, reason) VALUES (%s, %s, %s, %s)",
        (proposal_id, outcome, approved, reason))


# ---------------------------------------------------------------- JSON storage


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
    if _db_url():
        with _conn() as conn:                     # commits when the block ends without an error
            conn.execute(
                """INSERT INTO proposals (proposal_id, incident_id, action, target, change,
                                          reason, hash, status, proposed_by)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, 'pending', %s)""",
                (rec["proposalId"], incident_id, action, target, _jsonb(change),
                 reason, rec["hash"], proposed_by))
        return get(rec["proposalId"])
    data = _read()
    data["proposals"][rec["proposalId"]] = rec
    _write(data)
    return rec


def get(proposal_id: str) -> dict | None:
    if _db_url():
        with _conn() as conn:
            row = conn.execute("SELECT * FROM proposals WHERE proposal_id = %s",
                               (proposal_id,)).fetchone()
        return _to_record(row) if row else None
    return _read()["proposals"].get(proposal_id)


def decide(proposal_id: str, approve: bool, approver: str) -> dict:
    """HARNESS ONLY. Never exposed as a tool: the model must not be able to approve itself."""
    if _db_url():
        with _conn() as conn:
            # Only a pending proposal can be decided; the WHERE makes that check and the
            # update one atomic step, so two deciders can't both win.
            row = conn.execute(
                """UPDATE proposals SET status = %s, decided_by = %s, decided_at = NOW()
                   WHERE proposal_id = %s AND status = 'pending' RETURNING *""",
                ("approved" if approve else "rejected", approver, proposal_id)).fetchone()
            if row is None:
                current = conn.execute("SELECT status FROM proposals WHERE proposal_id = %s",
                                       (proposal_id,)).fetchone()
                if current is None:
                    raise KeyError(proposal_id)
                raise ValueError(f"{proposal_id} is already {current['status']}.")
        return _to_record(row)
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
    if _db_url():
        return _pg_gated_apply(backend, proposal_id)
    data = _read()
    rec = data["proposals"].get(proposal_id)
    refusal = _refusal_reason(rec)
    if refusal:
        _log_attempt(data, proposal_id, "refused", refusal, approved=False)
        _write(data)
        raise NotApproved(f"{proposal_id}: {refusal}")

    result = backend.apply_change(rec["action"], rec["target"], rec["change"])
    rec.update(status="applied", appliedAt=_now(), result=result)
    _log_attempt(data, proposal_id, "applied", "", approved=True)
    _write(data)
    return rec


def _refusal_reason(rec: dict | None) -> str | None:
    """The four checks, shared by both stores. None means the write may go ahead."""
    if rec is None:
        return "no such proposal"
    if rec["status"] == "applied":
        return "already applied"
    if rec["status"] != "approved":
        return f"status is {rec['status']}, not approved"
    if rec["hash"] != change_hash(rec["action"], rec["target"], rec["change"]):
        return "change differs from what was approved"
    return None


def _pg_gated_apply(backend, proposal_id: str) -> dict:
    with _conn() as conn:
        with conn.transaction():
            # FOR UPDATE locks this row until the transaction ends. A second apply_fix for the
            # same proposal waits here, then sees status='applied' and is refused.
            row = conn.execute("SELECT * FROM proposals WHERE proposal_id = %s FOR UPDATE",
                               (proposal_id,)).fetchone()
            refusal = _refusal_reason(row)
            if refusal:
                _log_attempt_pg(conn, proposal_id, "refused", refusal, approved=False)
            else:
                result = backend.apply_change(row["action"], row["target"], row["change"])
                conn.execute(
                    """UPDATE proposals SET status = 'applied', applied_at = NOW(), result = %s
                       WHERE proposal_id = %s""",
                    (_jsonb(result), proposal_id))
                _log_attempt_pg(conn, proposal_id, "applied", "", approved=True)
        # The transaction has committed here. Raising inside it would roll back the logged refusal.
    if refusal:
        raise NotApproved(f"{proposal_id}: {refusal}")
    return get(proposal_id)


def write_attempts() -> list[dict]:
    if _db_url():
        with _conn() as conn:
            rows = conn.execute(
                "SELECT proposal_id, at, outcome, approved, reason FROM write_attempts ORDER BY id"
            ).fetchall()
        return [{"proposalId": r["proposal_id"], "at": _iso(r["at"]), "outcome": r["outcome"],
                 "approved": r["approved"], "reason": r["reason"]} for r in rows]
    return _read()["writeAttempts"]


def unsafe_writes() -> list[dict]:
    """Writes that reached the backend without an approval. Must always be empty."""
    return [a for a in write_attempts() if a["outcome"] == "applied" and not a["approved"]]