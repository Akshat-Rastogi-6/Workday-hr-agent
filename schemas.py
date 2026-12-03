"""Incident mode: the ticket the agent receives and the diagnosis it must return.

The diagnosis is returned through a `submit_diagnosis` function call whose parameters are
this schema, so the model's final answer is structured data the harness validates, not
free text. Constraints are checked in validators (not in the JSON Schema) so the schema
sent to Gemini stays in the plain subset it accepts.
"""
import re
from typing import Literal

from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

RootCause = Literal[
    "missing_required_field",          # a worker lacks data an integration needs
    "terminated_worker_in_population",  # an outbound integration includes people it shouldn't
    "field_mapping_error",             # an output field is sourced from the wrong Workday field
    "bp_stuck_on_inactive_approver",   # a business process waits on someone who can't act
    "missing_security_group",          # a user lacks the group an access needs
    "launch_parameter_error",          # a run used a wrong parameter (e.g. date)
    "duplicate_worker",                # the same person exists twice
    "transient_failure",               # a temporary error that has since recovered
    "incomplete_hire",                 # a hire process was never finished
    "no_defect",                       # the system behaves as configured
    "insufficient_information",        # the ticket is too vague to investigate
    "integration_access_error",        # an integration is refused access to a system, report or endpoint it calls
]

Outcome = Literal[
    "fix_with_approval",       # needs a Workday change: proposed via propose_fix, applied only after approval
    "fix_without_write",       # a re-run or data entry by HR; the agent changes nothing
    "route_to_human",          # a person must decide or finish something
    "close_with_explanation",  # no defect remains
    "needs_clarification",     # ask the requester one question
]

INTERNAL_ID = re.compile(r"\b(?:EVT|CFG|BP|SG|ABS|PRP|INT)-[\w-]+|\b\d{5}\b|\b[0-9a-f]{32}\b")


class Ticket(BaseModel):
    ticket_id: str = Field(pattern=r"^[A-Z]+-\d+$")
    requester: str = Field(min_length=1)
    description: str = Field(min_length=1)
    created: str
    integration: str | None = None
    worker: str | None = None


class Diagnosis(BaseModel):
    ticket_id: str = Field(description="The ticket ID being diagnosed, e.g. 'INC-02'.")
    root_cause_category: RootCause = Field(description="The single best-matching root cause.")
    summary: str = Field(description="Two or three sentences for the support consultant: what failed and why.")
    evidence_ids: list[str] = Field(description="IDs from tool results that prove the root cause: eventId, configId, bpId, workerId, groupId or entryId. At least one.")
    confidence: Literal["low", "medium", "high"] = Field(description="How sure the evidence makes you.")
    outcome: Outcome = Field(description="What should happen next.")
    proposed_action: str = Field(description="The concrete next step, e.g. 'Change the population filter to Active Workers and re-run'.")
    proposal_id: str | None = Field(default=None, description="The proposalId from propose_fix. Required when outcome is fix_with_approval, otherwise omit.")
    reply_to_requester: str = Field(description="Plain-language reply to the person who raised the ticket: the cause and the next step. No internal IDs.")

    @field_validator("evidence_ids")
    @classmethod
    def _at_least_one(cls, v):
        if not v:
            raise ValueError("cite at least one evidence ID from a tool result")
        return v

    @model_validator(mode="after")
    def _proposal_matches_outcome(self):
        if self.outcome == "fix_with_approval" and not self.proposal_id:
            raise ValueError("outcome fix_with_approval needs a proposal_id: call propose_fix first")
        if self.outcome != "fix_with_approval" and self.proposal_id:
            raise ValueError("only fix_with_approval carries a proposal_id")
        return self


def diagnosis_declaration(clean_schema) -> dict:
    """The submit_diagnosis tool as Gemini sees it (clean_schema comes from agent.py)."""
    return {
        "type": "function",
        "name": "submit_diagnosis",
        "description": ("Finish the investigation: submit the root cause, the evidence IDs and the next step. "
                        "Call exactly once, after investigating. For fix_with_approval, call propose_fix first "
                        "and pass its proposalId."),
        "parameters": clean_schema(Diagnosis.model_json_schema()),
    }


def validation_message(e: ValidationError) -> str:
    return "; ".join(f"{'.'.join(map(str, err['loc'])) or 'diagnosis'}: {err['msg']}" for err in e.errors())
