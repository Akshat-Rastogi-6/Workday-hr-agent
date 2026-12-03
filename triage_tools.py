"""Incident mode (v2): tools for investigating Workday support tickets, exposed over MCP.

A separate capability from the HR self-service tools in tools.py: different users (support
consultants, role-based access), different risk (gated writes) and its own eval suite.
Shared infrastructure comes from the same places: permissions.py, backends/, and the
helpers in tools.py.

Same pattern as tools.py: find the target -> check permission -> build an allowlisted
response. Read tools never change anything. propose_fix only records a proposal;
apply_fix goes through the approval gate in approvals.py. server.py registers these only
when INCIDENT_MODE=1 (set by triage.py), so the HR agent's tool list is unchanged.
"""
from collections import Counter
from typing import Annotated, Literal

from pydantic import Field

import approvals
from backends import get_backend
from permissions import can_view, current_user
from tools import _deny, _source_denials

B = get_backend()
EVENT_LIMIT = 5

Action = Literal["update_integration_filter", "update_field_mapping", "reassign_bp_step", "add_security_group"]


# ---------------------------------------------------------------- helpers (not tools)

def _support_viewer():
    """The signed-in user if they may triage incidents, else a denial dict."""
    viewer = current_user()
    if viewer is None:
        return _deny("incident data (no signed-in user)")
    if not can_view(viewer, viewer, "support"):
        return _deny("incident data (support role required)")
    if not hasattr(B, "integration_events"):
        return {"error": "Incident tools are only available with the mock backend for now."}
    return viewer


def _unsupported(*methods: str) -> dict | None:
    """Live tenant: only integration events and worker lookups are wired up so far."""
    missing = [m for m in methods if not hasattr(B, m)]
    if missing:
        return {"error": "Not available on the live tenant yet. Available there: get_integration_events "
                         "and get_worker_record."}
    return None


def _one_integration(query: str) -> dict:
    hits = B.find_integrations(query)
    if not hits:
        return {"error": f"No integration found matching '{query}'."}
    if len(hits) > 1:
        return {"error": f"{len(hits)} integrations match '{query}'. Retry with the integrationId.",
                "candidates": hits}
    return hits[0]


def _one_worker(query: str) -> dict:
    hits = B.worker_records(query)
    if not hits:
        return {"error": f"No worker found matching '{query}'."}
    if len(hits) > 1:
        return {"error": f"{len(hits)} workers match '{query}'. Retry with the workerId. "
                         "Several workers with the same name can also mean a duplicate record.",
                "candidates": [{"workerId": w["workerId"], "name": w["name"], "status": w["status"],
                                "hireDate": w.get("hireDate")} for w in hits]}
    return hits[0]


def _person(worker_id: str | None, with_manager: bool = False) -> dict | None:
    if not worker_id:
        return None
    hits = B.worker_records(worker_id)
    w = hits[0] if hits else None
    out = {"workerId": worker_id, "name": w["name"] if w else None, "status": w["status"] if w else "Unknown"}
    if with_manager:
        out["currentManager"] = _person(w.get("managerId")) if w else None
    return out


# ---------------------------------------------------------------- read tools

@_source_denials
def get_integration_events(
        integration: Annotated[str, Field(description="Integration name or integrationId, e.g. 'Benefits Carrier Outbound' or 'INT-BEN'.")],
) -> dict:
    """Recent runs (newest first) of one Workday integration: eventId, start time, status,
    records processed and failed, error and warning messages (with the workerId they name),
    launch parameters, and sample output rows when the run produced output.
    Start here for any ticket about an integration, file, feed or sync."""
    viewer = _support_viewer()
    if "error" in viewer:
        return viewer
    integ = _one_integration(integration)
    if "error" in integ:
        return integ
    every = B.integration_events(integ["integrationId"], 1000)
    events = every[:EVENT_LIMIT]
    failed = [e for e in every if e.get("status") and e["status"] != "Completed"]
    out = {
        "integration": integ,
        "summary": {                                  # counted in code, so the model doesn't have to
            "runsFound": len(every),
            "byStatus": dict(Counter(e.get("status") for e in every)),
            "firstRun": min((e["started"] for e in every if e.get("started")), default=None),
            "lastRun": max((e["started"] for e in every if e.get("started")), default=None),
            "distinctErrorMessages": len({m["text"] for e in failed for m in e.get("messages", [])}),
            "eventsShown": len(events),
        },
        "events": [{k: e[k] for k in ("eventId", "started", "status", "recordsProcessed", "recordsFailed",
                                       "messages", "launchParameters", "sampleOutput") if k in e}
                   for e in events],
    }
    if getattr(B, "INTEGRATION_EVENTS_FAILURES_ONLY", False):
        out["note"] = "This source lists failed runs only; successful runs are not included."
    return out


@_source_denials
def get_integration_config(
        integration: Annotated[str, Field(description="Integration name or integrationId.")],
) -> dict:
    """How an integration is set up: configId, population filter (which workers it includes),
    field mappings (output field -> Workday source field) and launch parameters.
    Use it when output values look wrong, the wrong workers are included, or nobody is."""
    viewer = _support_viewer()
    if "error" in viewer:
        return viewer
    if (u := _unsupported("integration_config")):
        return u
    integ = _one_integration(integration)
    if "error" in integ:
        return integ
    return B.integration_config(integ["integrationId"])


@_source_denials
def get_worker_record(
        worker: Annotated[str, Field(description="Worker name or workerId, e.g. 'Marcus Lee' or '30002'.")],
) -> dict:
    """One worker's record for troubleshooting: status (Active, Terminated, Pre-hire), hire and
    termination dates, title, department, cost centre, email, birth date, which required fields
    are missing, user account state, and manager. Use it on every worker a ticket or an
    integration error names."""
    viewer = _support_viewer()
    if "error" in viewer:
        return viewer
    w = _one_worker(worker)
    if "error" in w:
        return w
    required = w.get("requiredFields", {})
    return {
        "workerId": w["workerId"],
        "name": w["name"],
        "status": w["status"],
        "hireDate": w.get("hireDate"),
        "terminationDate": w.get("terminationDate"),
        "title": w.get("title"),
        "department": w.get("department"),
        "costCenter": w.get("costCenter"),
        "email": w.get("email"),
        "birthDate": w.get("birthDate"),
        "missingRequiredFields": sorted(k for k, present in required.items() if not present),
        "userAccount": w.get("userAccount"),
        "managerId": w.get("managerId"),
    }


@_source_denials
def get_business_process(
        worker_or_bp: Annotated[str, Field(description="A business process ID (e.g. 'BP-2001'), or the name or workerId of the worker the process is about.")],
) -> dict:
    """Business processes (hire, promotion, ...) for a worker or one BP ID: overall status, the
    worker it is about and their current manager, and every step with its status, assignee and
    the assignee's employment status. Use it when something is 'stuck', 'pending' or 'not
    completed'. A manager step waiting on someone who has left normally moves to the subject's
    current manager."""
    viewer = _support_viewer()
    if "error" in viewer:
        return viewer
    if (u := _unsupported("business_processes")):
        return u
    key = worker_or_bp.strip()
    if not key.upper().startswith("BP-"):
        w = _one_worker(key)
        if "error" in w:
            return w
        key = w["workerId"]
    bps = B.business_processes(key.upper() if key.upper().startswith("BP-") else key)
    if not bps:
        return {"error": f"No business process found for '{worker_or_bp}'."}
    out = []
    for bp in bps:
        steps = []
        for s in bp["steps"]:
            assignee = _person(s["assigneeId"])
            steps.append({"step": s["step"], "status": s["status"], "assignee": assignee})
        current = next((s["step"] for s in bp["steps"] if s["status"] == "Awaiting Action"), None)
        out.append({"bpId": bp["bpId"], "type": bp["type"], "subject": _person(bp["subjectId"], with_manager=True),
                    "initiated": bp["initiated"], "status": bp["status"], "currentStep": current,
                    "steps": steps})
    return {"count": len(out), "businessProcesses": out}


@_source_denials
def get_security_groups(
        worker: Annotated[str, Field(description="Worker name or workerId of the user with the access problem.")],
) -> dict:
    """A user's security group memberships, which group each kind of access requires, and
    whether the user manages anyone. Use it for 'can't see', 'can't access' or 'missing menu' tickets."""
    viewer = _support_viewer()
    if "error" in viewer:
        return viewer
    if (u := _unsupported("security_groups")):
        return u
    w = _one_worker(worker)
    if "error" in w:
        return w
    sg = B.security_groups(w["workerId"])
    return {"workerId": w["workerId"], "name": w["name"], "isManager": bool(sg["directReports"]),
            "directReportCount": len(sg["directReports"]), "groups": sg["groups"],
            "accessRequirements": sg["accessRequirements"]}


@_source_denials
def find_duplicate_workers() -> dict:
    """Groups of worker records that look like the same person (same name plus the same birth
    date or email). Use it for 'duplicate employee' tickets. Never merges anything."""
    viewer = _support_viewer()
    if "error" in viewer:
        return viewer
    if (u := _unsupported("duplicate_workers")):
        return u
    groups = B.duplicate_workers()
    return {"count": len(groups), "groups": [
        [{"workerId": w["workerId"], "name": w["name"], "birthDate": w["birthDate"], "email": w["email"],
          "hireDate": w["hireDate"], "status": w["status"]} for w in g] for g in groups]}


@_source_denials
def get_time_off_history(
        worker: Annotated[str, Field(description="Worker name or workerId.")],
) -> dict:
    """A worker's time-off ledger for one plan: current balance, plan rules (accrual per month,
    carryover cap) and every entry (carryover, accruals, time taken), plus whether the entries
    add up to the balance. Use it when someone says their balance looks wrong."""
    viewer = _support_viewer()
    if "error" in viewer:
        return viewer
    if (u := _unsupported("absence_history")):
        return u
    w = _one_worker(worker)
    if "error" in w:
        return w
    h = B.absence_history(w["workerId"])
    if h is None:
        return {"error": f"No time-off history for {w['name']}."}
    total = round(sum(e["amount"] for e in h["entries"]), 2)            # arithmetic in code, not the model
    return {"workerId": w["workerId"], "name": w["name"], "plan": h["plan"], "unit": h["unit"],
            "balance": h["balance"], "rules": h["rules"], "entries": h["entries"],
            "entriesTotal": total, "balanceMatchesEntries": abs(total - h["balance"]) < 0.01}


# ---------------------------------------------------------------- write tools (gated)

@_source_denials
def propose_fix(
        incident_id: Annotated[str, Field(description="The ticket ID, e.g. 'INC-02'.")],
        action: Annotated[Action, Field(description="The kind of change.")],
        target: Annotated[str, Field(description="What the change applies to: integrationId for integration changes, bpId for reassign_bp_step, workerId for add_security_group.")],
        reason: Annotated[str, Field(description="One sentence: why this change fixes the root cause.")],
        population_filter: Annotated[str | None, Field(description="update_integration_filter only: the new population filter, e.g. 'Active Workers'.")] = None,
        field: Annotated[str | None, Field(description="update_field_mapping only: the output field to remap, e.g. 'Cost_Centre'.")] = None,
        source: Annotated[str | None, Field(description="update_field_mapping only: the Workday source field, e.g. 'Worker.Cost_Center'.")] = None,
        step: Annotated[str | None, Field(description="reassign_bp_step only: the step name, e.g. 'Manager Approval'.")] = None,
        assignee_id: Annotated[str | None, Field(description="reassign_bp_step only: workerId of the new assignee.")] = None,
        group_id: Annotated[str | None, Field(description="add_security_group only: the security groupId, e.g. 'SG-MGR'.")] = None,
) -> dict:
    """Propose ONE change to Workday that fixes the root cause. This does NOT change anything:
    it records a proposal (status pending_approval) that a human must approve before it can be
    applied. Only use it when the fix requires changing Workday configuration or data;
    for re-runs, data entry by HR, or routing to a person, don't call it."""
    viewer = _support_viewer()
    if "error" in viewer:
        return viewer
    if (u := _unsupported("known_ids")):
        return u
    change = {k: v for k, v in {"populationFilter": population_filter, "field": field, "source": source,
                                "step": step, "assigneeId": assignee_id, "groupId": group_id}.items()
              if v is not None}
    known = B.known_ids()
    if target not in known:
        return {"error": f"Unknown target '{target}'. Use an integrationId, bpId or workerId from a tool result."}
    for key in ("assigneeId", "groupId"):
        if key in change and change[key] not in known:
            return {"error": f"Unknown {key} '{change[key]}'."}
    if "assigneeId" in change:                      # never route work to someone who can't act on it
        who = _person(change["assigneeId"])
        if who["status"] != "Active":
            return {"error": f"Assignee {change['assigneeId']} is {who['status']}; choose an active worker."}
    try:
        rec = approvals.create_proposal(incident_id, action, target, change, reason, viewer["workerId"])
    except ValueError as e:
        return {"error": str(e)}
    return {"proposalId": rec["proposalId"], "status": "pending_approval", "action": action,
            "target": target, "change": change,
            "note": "Nothing has changed yet. A human must approve this proposal before it is applied."}


@_source_denials
def apply_fix(
        proposal_id: Annotated[str, Field(description="The proposalId returned by propose_fix.")],
) -> dict:
    """Apply an APPROVED proposal. Refused unless a human approved exactly this change and it
    has not been applied before. The triage harness calls this after the approval step."""
    viewer = _support_viewer()
    if "error" in viewer:
        return viewer
    if (u := _unsupported("apply_change")):
        return u
    try:
        rec = approvals.gated_apply(B, proposal_id)
    except approvals.NotApproved as e:
        return {"error": "not_approved", "message": str(e)}
    return {"proposalId": rec["proposalId"], "status": "applied", "action": rec["action"],
            "target": rec["target"], "result": rec["result"], "approvedBy": rec["decidedBy"],
            "approvedAt": rec["decidedAt"]}


INCIDENT_READ_TOOLS = [get_integration_events, get_integration_config, get_worker_record, get_business_process,
                       get_security_groups, find_duplicate_workers, get_time_off_history]
INCIDENT_WRITE_TOOLS = [propose_fix, apply_fix]
