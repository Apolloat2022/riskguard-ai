"""Pure LangGraph node functions — each takes AgentState and returns the
(partial) state update. No DB access here: node functions are unit-testable
in isolation, and audit logging / status persistence is handled by the
run_case wrapper in app/agent/graph.py, which observes which nodes ran via
LangGraph's per-node update stream.
"""

from __future__ import annotations

import re

from langgraph.types import interrupt

from app.agent.llm import draft_remediation_plan
from app.agent.state import AgentState
from app.rag.retriever import retrieve_policies

_MAX_REVISIONS = 3

# Mirrors the numeric limits authored in app/rag/documents/*.md. Kept as a
# small lookup (rather than regex-parsed from the markdown prose) so
# compliance_check stays cheap and deterministic; a production system might
# instead extract these as structured policy metadata.
_STATE_RATE_CAP_BPS = {"CA": 400, "NY": 350, "TX": 300}
_STATE_FORBEARANCE_CAP_MONTHS = {"CA": 15, "NY": 12, "TX": 12}
_DEFAULT_RATE_CAP_BPS = 300
_DEFAULT_FORBEARANCE_CAP_MONTHS = 12
_TERM_EXTENSION_CAP_MONTHS = 24  # underwriting_general.md section 2, all states

_RETRIEVAL_QUERY = "loan restructuring rate reduction forbearance disclosure requirements"

_SECTION_PATTERN = re.compile(
    r"^(RATE_REDUCTION_BPS|FORBEARANCE_MONTHS|TERM_EXTENSION_MONTHS|POLICY_CITATION|SUMMARY):\s*(.*)$",
    re.MULTILINE,
)


# The whole value must be one number, optionally with its unit. "4,500" or
# "400-600" must not be read as 4 or 400 and slip under a cap.
_LIMIT_PATTERN = re.compile(r"(\d+)\s*(?:bps|basis points?|months?)?\.?", re.IGNORECASE)


def retrieve_context(state: AgentState) -> AgentState:
    parents = retrieve_policies(_RETRIEVAL_QUERY, state["state_code"], k=3)
    state["retrieved_policies"] = [f"[{p.heading}]\n{p.text}" for p in parents]
    return state


def plan_remediation(state: AgentState) -> AgentState:
    is_revision = state["generated_remediation_plan"] is not None
    plan_text = draft_remediation_plan(
        risk_features=state["risk_features"],
        policies=state["retrieved_policies"],
        prior_draft=state["generated_remediation_plan"] if is_revision else None,
        revision_feedback=state["compliance_notes"] if is_revision else None,
    )
    state["generated_remediation_plan"] = plan_text
    if is_revision:
        state["revision_count"] += 1
    state["compliance_status"] = "pending"
    state["compliance_notes"] = None
    return state


def _parse_plan(plan_text: str | None) -> dict | None:
    if not plan_text:
        return None
    matches = [(m.group(1), m.group(2).strip()) for m in _SECTION_PATTERN.finditer(plan_text)]
    fields: dict[str, str] = dict(matches)
    if not fields:
        return None

    def _to_int(key: str) -> int | None:
        match = _LIMIT_PATTERN.fullmatch(fields.get(key, ""))
        return int(match.group(1)) if match else None

    return {
        "rate_reduction_bps": _to_int("RATE_REDUCTION_BPS"),
        "forbearance_months": _to_int("FORBEARANCE_MONTHS"),
        "term_extension_months": _to_int("TERM_EXTENSION_MONTHS"),
        "repeated_fields": sorted({k for k, _ in matches if [m[0] for m in matches].count(k) > 1}),
        "policy_citation": fields.get("POLICY_CITATION", "").strip() or None,
        "summary": fields.get("SUMMARY", "").strip() or None,
    }


def compliance_check(state: AgentState) -> AgentState:
    parsed = _parse_plan(state["generated_remediation_plan"])
    issues: list[str] = []

    if parsed is None:
        issues.append("Draft is not in the required 5-line format.")
    else:
        if not parsed.get("policy_citation"):
            issues.append("Draft is missing a POLICY_CITATION.")
        if not parsed.get("summary"):
            issues.append("Draft is missing a customer-facing SUMMARY.")

        if parsed["repeated_fields"]:
            issues.append(f"Draft repeats fields: {', '.join(parsed['repeated_fields'])}.")

        # Fail closed: a limit that cannot be read has not been checked.
        for key in ("rate_reduction_bps", "forbearance_months", "term_extension_months"):
            if parsed[key] is None:
                issues.append(f"{key.upper()} must be a single whole number, 0 or greater.")

        rate_cap = _STATE_RATE_CAP_BPS.get(state["state_code"], _DEFAULT_RATE_CAP_BPS)
        rate_bps = parsed.get("rate_reduction_bps")
        if rate_bps is not None and rate_bps > rate_cap:
            issues.append(
                f"Proposed rate reduction {rate_bps}bps exceeds the {state['state_code']} "
                f"cap of {rate_cap}bps."
            )

        forbearance_cap = _STATE_FORBEARANCE_CAP_MONTHS.get(
            state["state_code"], _DEFAULT_FORBEARANCE_CAP_MONTHS
        )
        forbearance_months = parsed.get("forbearance_months")
        if forbearance_months is not None and forbearance_months > forbearance_cap:
            issues.append(
                f"Proposed forbearance {forbearance_months} months exceeds the "
                f"{state['state_code']} cap of {forbearance_cap} months."
            )

        term_months = parsed["term_extension_months"]
        if term_months is not None and term_months > _TERM_EXTENSION_CAP_MONTHS:
            issues.append(
                f"Proposed term extension {term_months} months exceeds the general "
                f"cap of {_TERM_EXTENSION_CAP_MONTHS} months."
            )

    if not issues:
        state["compliance_status"] = "passed"
        state["compliance_notes"] = None
    elif state["revision_count"] >= _MAX_REVISIONS:
        state["compliance_status"] = "rejected"
        state["compliance_notes"] = "Max revisions exhausted: " + "; ".join(issues)
    else:
        state["compliance_status"] = "needs_revision"
        state["compliance_notes"] = "; ".join(issues)

    return state


def route_compliance(state: AgentState) -> str:
    return state["compliance_status"]


def human_review(state: AgentState) -> AgentState:
    """No side effects before interrupt() — LangGraph re-runs this whole
    function from the top on resume, so anything before the interrupt call
    would otherwise execute twice."""
    decision = interrupt(
        {
            "case_id": state["case_id"],
            "customer_id": state["customer_id"],
            "generated_remediation_plan": state["generated_remediation_plan"],
        }
    )
    state["human_approved"] = bool(decision.get("approved", False))
    if not state["human_approved"]:
        state["compliance_notes"] = decision.get("notes") or "Reviewer requested revisions."
    return state


def route_human_decision(state: AgentState) -> str:
    if state["human_approved"]:
        return "approved"
    # Same bound as the compliance loop: every redraft is a paid model call.
    return "exhausted" if state["revision_count"] >= _MAX_REVISIONS else "denied"


def finalize(state: AgentState) -> AgentState:
    return state


def escalate(state: AgentState) -> AgentState:
    return state
