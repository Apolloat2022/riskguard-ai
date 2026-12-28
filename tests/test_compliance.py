"""Unit tests for the deterministic compliance gate. No database, no LLM."""

from __future__ import annotations

import re

import pytest

from app.agent import nodes
from app.agent.nodes import compliance_check, route_human_decision
from app.rag.retriever import get_state_policies


def _plan(rate="200", forbearance="6", term="12", extra="") -> str:
    return (
        f"RATE_REDUCTION_BPS: {rate}\n"
        f"FORBEARANCE_MONTHS: {forbearance}\n"
        f"TERM_EXTENSION_MONTHS: {term}\n"
        "POLICY_CITATION: CA-1. Rate Reduction Cap\n"
        "SUMMARY: We are reducing your rate.\n"
        f"{extra}"
    )


def _check(plan: str, *, state: str = "CA", revisions: int = 0) -> dict:
    return compliance_check(
        {"generated_remediation_plan": plan, "state_code": state, "revision_count": revisions}
    )


@pytest.mark.parametrize("rate", ["400", "0", "400 bps", "400 basis points"])
def test_values_within_the_cap_pass(rate):
    assert _check(_plan(rate=rate))["compliance_status"] == "passed"


@pytest.mark.parametrize("rate", ["", "4,500", "400-600", "-50", "about 200", "4.5", "none"])
def test_unreadable_limits_fail_closed(rate):
    result = _check(_plan(rate=rate))
    assert result["compliance_status"] == "needs_revision"
    assert "RATE_REDUCTION_BPS" in result["compliance_notes"]


@pytest.mark.parametrize(
    "field", ["RATE_REDUCTION_BPS", "FORBEARANCE_MONTHS", "TERM_EXTENSION_MONTHS"]
)
def test_missing_limit_fails_closed(field):
    plan = "".join(line for line in _plan().splitlines(True) if not line.startswith(field))
    assert _check(plan)["compliance_status"] == "needs_revision"


def test_term_extension_over_24_months_is_rejected():
    assert _check(_plan(term="24"))["compliance_status"] == "passed"
    assert "term extension" in _check(_plan(term="36"))["compliance_notes"]


def test_repeated_field_cannot_hide_a_violation():
    result = _check(_plan(rate="1000", extra="RATE_REDUCTION_BPS: 100\n"))
    assert "repeats fields" in result["compliance_notes"]


def test_human_rejections_are_bounded():
    denied = {"human_approved": False}
    assert route_human_decision({**denied, "revision_count": 2}) == "denied"
    assert route_human_decision({**denied, "revision_count": 3}) == "exhausted"
    assert route_human_decision({"human_approved": True, "revision_count": 3}) == "approved"


@pytest.mark.parametrize("state", ["CA", "NY", "TX"])
def test_rate_caps_match_the_policy_documents(state):
    """The caps are hand-copied from the markdown; this fails if either side moves."""
    text = " ".join(p.text for p in get_state_policies(state) if p.heading.startswith(f"{state}-1"))
    documented = int(re.search(r"up to (\d+)\s+basis\s+points", text).group(1))
    assert nodes._STATE_RATE_CAP_BPS[state] == documented
