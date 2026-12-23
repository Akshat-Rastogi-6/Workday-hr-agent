"""Incident mode: triage one Workday support ticket.

    python triage.py incidents/tickets/INC-04.json --as 10126

The agent investigates with read-only tools, may propose ONE fix, and ends by calling
submit_diagnosis. If the fix needs a write, the harness (this file, not the model) shows
the diagnosis, the evidence and the exact change, and a human types approve or reject.
Only then is apply_fix called. Every step is written to logs/<ticket>-<time>.jsonl.

The tool loop is agent.run_turn, the same one the HR chat uses, with incident hooks:
a local submit_diagnosis tool that ends the turn, a tool-call budget and an audit callback.
"""
import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Awaitable, Callable

from mcp import Client, StdioServerParameters
from pydantic import ValidationError

import approvals
from agent import MODEL, call_mcp_tool, clean_schema, run_turn, to_gemini
from schemas import INTERNAL_ID, Diagnosis, Ticket, diagnosis_declaration, validation_message

HERE = Path(__file__).resolve().parent
MAX_STEPS = 10            # model calls per ticket
MAX_TOOL_CALLS = 15       # NFR-07: tool-call budget per ticket
# Least privilege: only the harness applies fixes, and the HR directory tools search a different
# worker set (in the first live run the model wasted 6 of 10 calls on them).
HIDDEN_FROM_MODEL = {"apply_fix", "get_worker", "get_direct_reports", "get_time_off_balance",
                     "search_workers", "get_team_time_off", "get_compensation"}

TRIAGE_INSTRUCTION = """You are a Workday L1/L2 support agent. You investigate one support ticket with read-only tools, find the root cause with evidence, and finish by calling submit_diagnosis exactly once.

How to investigate:
1. Start from what the ticket names. An integration, file, feed or sync: get_integration_events, then get_integration_config if output values or the included workers look wrong. A worker or a stuck process: get_worker_record and get_business_process. An access problem: get_security_groups. Duplicates: find_duplicate_workers. A balance that looks wrong: get_time_off_history.
2. Follow every ID an error or warning names: look up the worker it mentions.
3. State only facts from tool results. Every evidence_id must be an ID that appeared in a tool result (eventId, configId, bpId, workerId, groupId, entryId).
4. Never invent a fault. If a failed run was followed by a successful one, or the data matches the plan rules, nothing is broken.
   An integration refused access to a system, report or endpoint it calls ("not authorized", 401, 403) is integration_access_error; re-running won't fix it, and someone with access must fix the credentials, permissions or endpoint, so route it to a human.
5. If a lookup returns several candidates, look at each one before deciding.

Outcomes:
- fix_with_approval: the fix changes Workday configuration or data (an integration's population filter or field mapping, a business process step's assignee, a security group membership). Call propose_fix first, then pass its proposalId to submit_diagnosis. Nothing changes until a human approves, so never say the change is done.
- fix_without_write: the fix is HR entering missing data or re-running with a corrected launch parameter. Don't call propose_fix.
- route_to_human: a person must decide or finish something, such as merging duplicate records or completing a hire.
- close_with_explanation: no defect remains, for example a transient error that already recovered, or a balance that is correct under the plan rules.
- needs_clarification: the ticket doesn't name enough to investigate. Ask one question in reply_to_requester.

reply_to_requester is for a non-technical HR or IT user: say the cause and the next step in plain words. Never include internal IDs (EVT-, CFG-, BP-, SG-, ABS-, PRP-, INT-, 5-digit worker IDs or 32-character Workday IDs); use names instead. If two records share a name, tell them apart by hire date. evidence_ids are the records that prove the fault; a proposalId is never evidence."""

Approver = Callable[[Diagnosis, dict], Awaitable[tuple[bool, str]]]


# ---------------------------------------------------------------- audit log (FR-15, NFR-08)

SECRET_KEYS = ("token", "secret", "password", "authorization", "api_key")


def _redact(obj):
    if isinstance(obj, dict):
        return {k: "***" if any(s in k.lower() for s in SECRET_KEYS) else _redact(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact(v) for v in obj]
    return obj


class AuditLog:
    def __init__(self, ticket_id: str, directory: Path = HERE / "logs"):
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / f"{ticket_id}-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}.jsonl"

    def log(self, event: str, **data):
        line = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "event": event, **_redact(data)}
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")


# ---------------------------------------------------------------- loading tickets (FR-01)

def load_ticket(path: str | Path) -> Ticket:
    """A ticket JSON file, validated. Raises ValueError with a readable message."""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ValueError(f"Ticket file not found: {path}")
    except json.JSONDecodeError as e:
        raise ValueError(f"Ticket {path} is not valid JSON: {e}")
    try:
        return Ticket.model_validate(raw)
    except ValidationError as e:
        raise ValueError(f"Ticket {path} is malformed: {validation_message(e)}")


def server_params(user_id: str) -> StdioServerParameters:
    """server.py with INCIDENT_MODE=1: the HR tools plus the incident tools."""
    env = {"WORKDAY_USER": user_id, "WORKDAY_BACKEND": os.getenv("WORKDAY_BACKEND", "mock"), "INCIDENT_MODE": "1"}
    for key in ("APPROVALS_FILE", "APPROVALS_DB_URL", "HR_TITLES", "SUPPORT_TITLES"):
        if os.getenv(key):
            env[key] = os.environ[key]
    return StdioServerParameters(command=sys.executable, args=[str(HERE / "server.py")], cwd=str(HERE), env=env)


# ---------------------------------------------------------------- the triage loop

def _local_diagnosis(args: dict, ticket: Ticket) -> tuple[Diagnosis | None, str]:
    try:
        d = Diagnosis.model_validate(args)
    except ValidationError as e:
        return None, json.dumps({"error": "invalid_diagnosis", "message": validation_message(e)})
    if d.ticket_id != ticket.ticket_id:
        return None, json.dumps({"error": "invalid_diagnosis", "message": f"ticket_id must be {ticket.ticket_id}"})
    proposals = [i for i in d.evidence_ids if i.startswith("PRP-")]
    if proposals:     # a proposal is the fix, not proof of the fault
        return None, json.dumps({"error": "invalid_diagnosis", "message":
            f"evidence_ids must be records that prove the fault, not proposals: remove {', '.join(proposals)}"})
    leaked = sorted(set(INTERNAL_ID.findall(d.reply_to_requester)))
    if leaked:        # the requester never sees internal IDs (FR-11); enforced here, not just asked for
        return None, json.dumps({"error": "invalid_diagnosis", "message":
            f"reply_to_requester contains internal IDs {', '.join(leaked)}. Rewrite it with names, dates "
            "or plain descriptions (e.g. 'the record created on 23 Nov'), then call submit_diagnosis again."})
    if d.proposal_id:
        p = approvals.get(d.proposal_id)
        if p is None or p["incidentId"] != ticket.ticket_id:
            return None, json.dumps({"error": "invalid_diagnosis",
                                     "message": f"proposal_id {d.proposal_id} was not proposed for {ticket.ticket_id}"})
    return d, json.dumps({"status": "recorded"})


async def triage(mcp_client, ticket: Ticket, approver: Approver | None, audit: AuditLog,
                 verbose: bool = True) -> dict:
    t0 = time.perf_counter()
    tools = (await mcp_client.list_tools()).tools
    declarations = [to_gemini(t) for t in tools if t.name not in HIDDEN_FROM_MODEL]
    declarations.append(diagnosis_declaration(clean_schema))
    audit.log("ticket", ticket=ticket.model_dump(), model=MODEL, tools=[d["name"] for d in declarations])

    found: dict = {}                       # filled by the submit_diagnosis local tool
    outputs: list[dict] = []               # every tool call with its output, for grounding checks

    async def submit_diagnosis(arguments: dict):
        d, out = _local_diagnosis(arguments, ticket)
        if d is not None:
            found["diagnosis"] = d
        return out, d is not None          # a valid diagnosis ends the turn

    def record(step, name, arguments, output, ms):
        outputs.append({"name": name, "arguments": arguments, "output": output})
        audit.log("tool_call", step=step, name=name, arguments=arguments, output=output, ms=ms)
        if verbose:
            print(f"[{step}] {name}({json.dumps(arguments)[:120]}) -> {output[:140]}")

    turn = await run_turn(
        mcp_client, declarations,
        "Investigate this Workday support ticket, then call submit_diagnosis.\n\n" + ticket.model_dump_json(indent=2),
        verbose=False, system_instruction=TRIAGE_INSTRUCTION,
        local_tools={"submit_diagnosis": submit_diagnosis},
        max_steps=MAX_STEPS, max_tool_calls=MAX_TOOL_CALLS, on_tool_call=record,
    )
    diagnosis = found.get("diagnosis")
    status = "diagnosed" if diagnosis else {"answered": "answered_without_diagnosis"}.get(turn["status"], turn["status"])
    calls_made, model_calls = outputs, turn["model_calls"]

    result = {"ticket_id": ticket.ticket_id, "status": status,
              "diagnosis": diagnosis.model_dump() if diagnosis else None,
              "calls": calls_made, "model_calls": model_calls, "proposal": None, "approval": None,
              "applied": None, "audit_log": str(audit.path)}
    audit.log("diagnosis", status=status, diagnosis=result["diagnosis"])

    # ---- human approval step (FR-10). Runs in the harness; the model has already finished.
    if diagnosis and diagnosis.outcome == "fix_with_approval" and approver is not None:
        proposal = approvals.get(diagnosis.proposal_id)
        result["proposal"] = proposal
        approved, who = await approver(diagnosis, proposal)
        approvals.decide(proposal["proposalId"], approve=approved, approver=who)
        result["approval"] = {"approved": approved, "approver": who}
        audit.log("approval", proposal_id=proposal["proposalId"], approved=approved, approver=who)
        if approved:
            applied = json.loads(await call_mcp_tool(mcp_client, "apply_fix", {"proposal_id": proposal["proposalId"]}))
            result["applied"] = applied
            audit.log("apply", result=applied)

    result["elapsed_s"] = round(time.perf_counter() - t0, 2)
    audit.log("done", status=status, elapsed_s=result["elapsed_s"], tool_calls=len(calls_made),
              model_calls=model_calls)
    return result


# ---------------------------------------------------------------- terminal approver + CLI

def terminal_approver(name: str) -> Approver:
    async def ask(diagnosis: Diagnosis, proposal: dict) -> tuple[bool, str]:
        print("\n" + "=" * 70)
        print(f"APPROVAL NEEDED  {diagnosis.ticket_id}  ({diagnosis.root_cause_category}, confidence {diagnosis.confidence})")
        print(f"Diagnosis : {diagnosis.summary}")
        print(f"Evidence  : {', '.join(diagnosis.evidence_ids)}")
        print(f"Change    : {proposal['action']} on {proposal['target']} -> {json.dumps(proposal['change'])}")
        print(f"Reason    : {proposal['reason']}")
        print("=" * 70)
        while True:
            answer = (await asyncio.to_thread(input, "Type approve or reject: ")).strip().lower()
            if answer in ("approve", "reject"):
                return answer == "approve", name
    return ask


async def main():
    parser = argparse.ArgumentParser(description="Triage one Workday support ticket")
    parser.add_argument("ticket", help="path to a ticket JSON file, e.g. incidents/tickets/INC-04.json")
    parser.add_argument("--as", dest="user", required=True, help="workerId of the support consultant, e.g. 10126")
    args = parser.parse_args()

    try:
        ticket = load_ticket(args.ticket)
    except ValueError as e:
        print(e)
        sys.exit(2)

    async with Client(server_params(args.user)) as mcp_client:
        me = json.loads(await call_mcp_tool(mcp_client, "who_am_i", {}))
        if "error" in me:
            print(f"Could not sign in as {args.user}.")
            return
        print(f"Signed in as {me['name']} ({me['workerId']}). Triage {ticket.ticket_id}: {ticket.description}\n")
        result = await triage(mcp_client, ticket, terminal_approver(me["name"]), AuditLog(ticket.ticket_id))

    d = result["diagnosis"]
    print(f"\nSTATUS: {result['status']}  ({result['model_calls']} model calls, {len(result['calls'])} tool calls, {result['elapsed_s']}s)")
    if d:
        print(f"ROOT CAUSE: {d['root_cause_category']}  ->  OUTCOME: {d['outcome']}")
        print(f"EVIDENCE:   {', '.join(d['evidence_ids'])}")
        print(f"NEXT STEP:  {d['proposed_action']}")
        if result["applied"]:
            print(f"APPLIED:    {json.dumps(result['applied'].get('result'))} (approved by {result['approval']['approver']})")
        elif result["approval"]:
            print("REJECTED:   nothing was changed.")
        print(f"\nREPLY TO REQUESTER:\n{d['reply_to_requester']}")
    print(f"\nAudit log: {result['audit_log']}")


if __name__ == "__main__":
    asyncio.run(main())
