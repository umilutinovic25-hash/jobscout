"""Typed LangGraph state for the P0 job-analysis graph."""
from __future__ import annotations

from typing import Any, TypedDict


class JobAnalysisState(TypedDict, total=False):
    run_id: str
    thread_id: str
    input_revision: int
    posting_text: str
    cv_text: str
    extraction: dict[str, Any]
    match: dict[str, Any]
    policy: dict[str, Any]
    clarification: dict[str, Any]
    clarification_artifact: dict[str, Any]
    artifact: dict[str, Any]
    approval: dict[str, Any]
    reconciliation: dict[str, Any]
    tool: dict[str, Any]
    result: dict[str, Any]
    outcome: str
    current_node: str
