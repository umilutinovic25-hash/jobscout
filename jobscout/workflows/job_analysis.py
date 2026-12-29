"""The explicit P0 LangGraph: extract -> match -> persist_result."""
from __future__ import annotations

import os
import re
from typing import Any, Callable

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from .adapters import ModelAdapter
from pydantic import BaseModel, Field

from .config import (
    APPROVAL_TTL_SECONDS,
    MAX_NODE_ATTEMPTS,
    POLICY_VERSION,
    PROMPT_VERSION,
    REVIEW_POLICY_VERSION,
)
from .repository import BudgetExhausted, WorkflowDB
from .sandbox import LocalSandbox
from .state import JobAnalysisState


class CancelRequested(RuntimeError):
    pass


class ToolOutcomeUnknown(RuntimeError):
    def __init__(self, invocation_id: str, message: str):
        super().__init__(message)
        self.invocation_id = invocation_id


class ExtractionOutput(BaseModel):
    title: str
    company: str
    location: str
    remote: str
    seniority: str
    salary: str
    visa_sponsorship: str
    requirements: list[str]
    nice_to_have: list[str]
    language: str


class MatchOutput(BaseModel):
    score: int = Field(ge=0, le=100)
    verdict: str
    matched_skills: list[str]
    gaps: list[str]
    talking_points: list[str]


def _needs_clarification(posting_text: str, extraction: dict[str, Any]) -> bool:
    if "Clarification:" in posting_text:
        return False
    if "Clarification required: yes" in posting_text:
        return True
    return any(
        str(extraction.get(field, "")).strip().lower() in {"", "unspecified"}
        for field in ("title", "company", "location")
    )


def _cached_or_call(
    *,
    repo: WorkflowDB,
    state: JobAnalysisState,
    node: str,
    producer: Callable[[], dict[str, Any]],
    validator: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    external: bool = True,
) -> dict[str, Any]:
    run_id = state["run_id"]
    revision = state.get("input_revision", 1)
    repo.set_current_node(run_id, node)
    if repo.is_cancel_requested(run_id):
        raise CancelRequested("cancel requested at node boundary")
    cached = repo.get_step_result(run_id, node, revision, PROMPT_VERSION)
    if cached is not None:
        return cached
    last_error: Exception | None = None
    for _ in range(MAX_NODE_ATTEMPTS if external else 1):
        attempt_id = None
        try:
            if external:
                attempt_id, _ = repo.reserve_attempt(run_id, node)
            output = producer()
            if validator:
                output = validator(output)
            repo.save_step_result(run_id, node, revision, PROMPT_VERSION, output)
            if attempt_id:
                repo.finish_attempt(attempt_id, "succeeded")
            if os.getenv("JOBSCOUT_CRASH_AFTER_STEP_RESULT") == node:
                # This is intentionally an actual process crash hook used by F03/F04.
                os._exit(70)
            return output
        except BudgetExhausted:
            raise
        except Exception as exc:
            last_error = exc
            if attempt_id:
                repo.finish_attempt(attempt_id, "failed", str(exc))
    assert last_error is not None
    raise last_error


def _policy_evaluate(extraction: dict[str, Any]) -> dict[str, Any]:
    location = str(extraction.get("location", "")).lower()
    salary = str(extraction.get("salary", "")).strip()
    is_uae = any(place in location for place in ("uae", "dubai", "abu dhabi", "united arab"))
    reasons: list[str] = []
    decision = "reviewable"
    if is_uae:
        amount_match = re.search(r"(?:aed\s*)?(\d[\d,\s]*(?:\.\d+)?)", salary, re.IGNORECASE)
        if "aed" in salary.lower() and amount_match:
            amount = float(re.sub(r"[,\s]", "", amount_match.group(1)))
            if amount < 10_000:
                decision = "blocked"
                reasons.append(f"UAE salary {amount:g} AED is below the 10,000 AED policy minimum")
            else:
                reasons.append("UAE salary is explicitly stated in AED and meets the minimum")
        elif salary in {"", "unspecified"} or "$" in salary:
            reasons.append("UAE salary is missing or uses an ambiguous currency")
    return {
        "decision": decision,
        "policy_version": REVIEW_POLICY_VERSION,
        "reasons": reasons,
        "basis": {"uae_minimum_aed": 10_000, "currency_required": "AED"},
        "legacy_policy_version": POLICY_VERSION,
    }


def _draft_content(extraction: dict[str, Any], match: dict[str, Any]) -> str:
    title = extraction.get("title", "this role")
    company = extraction.get("company", "the company")
    points = match.get("talking_points") or match.get("matched_skills") or ["relevant engineering experience"]
    evidence = "; ".join(points[:3])
    return (
        f"Dear Hiring Team,\n\n"
        f"I am interested in the {title} position at {company}. "
        f"My relevant experience includes {evidence}.\n\n"
        f"The match score is {match.get('score', 0)}/100; identified gaps are "
        f"{', '.join(match.get('gaps') or ['none'])}.\n\n"
        "Best regards,\nSynthetic Candidate"
    )


def build_graph(
    repo: WorkflowDB,
    adapter: ModelAdapter,
    require_approval: bool = False,
    sandbox: LocalSandbox | None = None,
):
    graph = StateGraph(JobAnalysisState)

    def extract(state: JobAnalysisState) -> dict[str, Any]:
        output = _cached_or_call(
            repo=repo, state=state, node="extract",
            producer=lambda: adapter.extract(state["posting_text"]),
            validator=lambda value: ExtractionOutput.model_validate(value).model_dump(),
        )
        return {"extraction": output, "current_node": "extract"}

    def match(state: JobAnalysisState) -> dict[str, Any]:
        output = _cached_or_call(
            repo=repo, state=state, node="match",
            producer=lambda: adapter.match(state["extraction"], state["cv_text"]),
            validator=lambda value: MatchOutput.model_validate(value).model_dump(),
        )
        return {"match": output, "current_node": "match"}

    def persist_result(state: JobAnalysisState) -> dict[str, Any]:
        is_review = require_approval
        approval = state.get("approval") or {}
        policy = state.get("policy") or {}
        if is_review and policy.get("decision") == "blocked":
            outcome = "policy_blocked"
        elif is_review and approval.get("decision") == "reject":
            outcome = "rejected"
        elif is_review and approval.get("decision") == "approve":
            tool_status = (state.get("tool") or {}).get("status")
            outcome = "applied" if tool_status == "succeeded" else "outcome_unknown"
        else:
            outcome = "completed"
        result = _cached_or_call(
            repo=repo, state=state, node="persist_result",
            producer=lambda: {
                "run_id": state["run_id"],
                "workflow": "job_analysis_review_v1" if is_review else "job_analysis_v1",
                "extraction": state["extraction"],
                "match": state["match"],
                **({
                    "policy": policy,
                    "clarification": state.get("clarification"),
                    "artifact": state.get("artifact"),
                    "approval": approval,
                    "reconciliation": state.get("reconciliation"),
                    "tool": state.get("tool"),
                } if is_review else {}),
            },
            external=False,
        )
        repo.persist_result(state["run_id"], result, outcome=outcome)
        return {"result": result, "outcome": outcome, "current_node": "persist_result"}

    graph.add_node("extract", extract)
    graph.add_node("match", match)
    graph.add_node("persist_result", persist_result)
    graph.add_edge(START, "extract")
    graph.add_edge("extract", "match")
    if not require_approval:
        graph.add_edge("match", "persist_result")
    else:
        def policy_gate(state: JobAnalysisState) -> dict[str, Any]:
            output = _cached_or_call(
                repo=repo, state=state, node="policy_gate",
                producer=lambda: _policy_evaluate(state["extraction"]), external=False,
            )
            return {"policy": output, "current_node": "policy_gate"}

        def draft_artifact(state: JobAnalysisState) -> dict[str, Any]:
            def create() -> dict[str, Any]:
                artifact = repo.save_artifact(
                    state["run_id"], "cover_letter_draft",
                    _draft_content(state["extraction"], state["match"]),
                    {"input_revision": state.get("input_revision", 1), "policy_version": REVIEW_POLICY_VERSION},
                )
                return artifact

            output = _cached_or_call(
                repo=repo, state=state, node="draft_artifact", producer=create, external=False,
            )
            return {"artifact": output, "current_node": "draft_artifact"}

        def approval_interrupt(state: JobAnalysisState) -> dict[str, Any]:
            repo.set_current_node(state["run_id"], "approval_interrupt")
            artifact = state["artifact"]
            request = repo.ensure_human_request(
                run_id=state["run_id"],
                request_key=f"approval:{artifact['id']}:{artifact['version']}",
                kind="artifact_approval",
                artifact=artifact,
                binding={
                    "action_id": f"artifact-approval:{artifact['id']}:{artifact['version']}",
                    "artifact_id": artifact["id"],
                    "artifact_version": artifact["version"],
                    "artifact_hash": artifact["content_hash"],
                    "input_revision": state.get("input_revision", 1),
                    "policy_version": REVIEW_POLICY_VERSION,
                    "target_identity": "local-review",
                },
                preview={
                    "title": state["extraction"].get("title"),
                    "company": state["extraction"].get("company"),
                    "artifact_excerpt": artifact["content"][:500],
                },
                ttl_seconds=APPROVAL_TTL_SECONDS,
            )
            if request["status"] == "pending":
                interrupt({
                    "type": "approval_request",
                    "request_id": request["id"],
                    "request_version": request["version"],
                    "kind": request["kind"],
                    "binding": request["binding"],
                    "preview": request["preview"],
                    "expires_at": request["expires_at"],
                })
            decision = repo.get_request_decision(request["id"])
            if not decision:
                raise RuntimeError("approval interrupt resumed without a durable decision")
            approval = {
                "request_id": request["id"],
                "decision_id": decision["id"],
                "decision": decision["decision"],
                "actor": decision["actor"],
            }
            repo.save_step_result(state["run_id"], "approval_interrupt", state.get("input_revision", 1), PROMPT_VERSION, approval)
            return {"approval": approval, "current_node": "approval_interrupt"}

        def clarification_interrupt(state: JobAnalysisState) -> dict[str, Any]:
            context_artifact = repo.save_artifact(
                state["run_id"], "clarification_context", state["posting_text"],
                {"input_revision": state.get("input_revision", 1)},
            )
            request = repo.ensure_human_request(
                run_id=state["run_id"],
                request_key=f"clarification:{context_artifact['id']}:{context_artifact['version']}",
                kind="clarification",
                artifact=context_artifact,
                binding={
                    "artifact_id": context_artifact["id"],
                    "artifact_version": context_artifact["version"],
                    "artifact_hash": context_artifact["content_hash"],
                    "input_revision": state.get("input_revision", 1),
                    "policy_version": REVIEW_POLICY_VERSION,
                },
                preview={
                    "title": state["extraction"].get("title"),
                    "company": state["extraction"].get("company"),
                    "missing_fields": [
                        field for field in ("title", "company", "location")
                        if str(state["extraction"].get(field, "")).strip().lower() in {"", "unspecified"}
                    ],
                    "prompt": "Provide bounded clarification for the synthetic posting.",
                },
                ttl_seconds=APPROVAL_TTL_SECONDS,
            )
            if request["status"] == "pending":
                interrupt({
                    "type": "clarification_request",
                    "request_id": request["id"],
                    "request_version": request["version"],
                    "kind": request["kind"],
                    "binding": request["binding"],
                    "preview": request["preview"],
                    "expires_at": request["expires_at"],
                })
            decision = repo.get_request_decision(request["id"])
            if not decision:
                raise RuntimeError("clarification interrupt resumed without a durable decision")
            inputs = repo.get_inputs(state["run_id"])
            run = repo.get_run(state["run_id"])
            clarification = {
                "request_id": request["id"],
                "decision_id": decision["id"],
                "actor": decision["actor"],
                "response": (decision.get("payload") or {}).get("response"),
            }
            return {
                "clarification": clarification,
                "clarification_artifact": context_artifact,
                "posting_text": inputs["posting"],
                "input_revision": run["input_revision"] if run else state.get("input_revision", 1),
                "current_node": "clarification_interrupt",
            }

        def dispatch_tool(state: JobAnalysisState) -> dict[str, Any]:
            if sandbox is None:
                raise RuntimeError("review workflow requires an offline sandbox")
            artifact = state["artifact"]
            action_id = f"artifact-apply:{artifact['id']}:{artifact['version']}"
            idempotency_key = f"run:{state['run_id']}:artifact:{artifact['id']}:{artifact['version']}:apply"
            payload = {
                "artifact_id": artifact["id"],
                "artifact_version": artifact["version"],
                "artifact_hash": artifact["content_hash"],
                "artifact_content": artifact["content"],
                "input_revision": state.get("input_revision", 1),
                "target_identity": "local-review",
            }

            def apply(*, allow_unknown_retry: bool = False) -> dict[str, Any]:
                invocation = repo.start_tool_invocation(
                    owner="local", run_id=state["run_id"], action_id=action_id,
                    idempotency_key=idempotency_key, tool_name="local_sandbox",
                    tool_version="sandbox-1", target_identity="local-review", payload=payload,
                )
                if invocation["status"] == "succeeded":
                    return invocation
                receipt = sandbox.lookup(idempotency_key)
                if invocation["status"] == "outcome_unknown" and not receipt and not allow_unknown_retry:
                    raise ToolOutcomeUnknown(
                        invocation["id"], "tool invocation requires reconciliation before dispatch"
                    )
                try:
                    output = receipt or sandbox.dispatch(
                        action_id=action_id, idempotency_key=idempotency_key,
                        target_identity="local-review", payload=payload,
                    )
                except Exception as exc:
                    repo.mark_tool_invocation_unknown(invocation["id"], str(exc))
                    raise ToolOutcomeUnknown(invocation["id"], str(exc)) from exc
                return repo.complete_tool_invocation(
                    invocation["id"], output=output, provider_ref=output.get("provider_ref")
                )

            try:
                output = _cached_or_call(
                    repo=repo, state=state, node="dispatch_tool",
                    producer=lambda: apply(allow_unknown_retry=False), external=False,
                )
                return {"tool": output, "current_node": "dispatch_tool"}
            except ToolOutcomeUnknown as unknown:
                invocation = repo.get_tool_invocation(unknown.invocation_id)
                if not invocation:
                    raise RuntimeError("unknown tool outcome lost its invocation record") from unknown
                request = repo.ensure_human_request(
                    run_id=state["run_id"],
                    request_key=f"reconciliation:{invocation['id']}",
                    kind="tool_reconciliation",
                    artifact=artifact,
                    binding={
                        "action_id": action_id,
                        "invocation_id": invocation["id"],
                        "idempotency_key": idempotency_key,
                        "input_hash": invocation["input_hash"],
                        "artifact_id": artifact["id"],
                        "artifact_version": artifact["version"],
                        "artifact_hash": artifact["content_hash"],
                        "input_revision": state.get("input_revision", 1),
                        "policy_version": REVIEW_POLICY_VERSION,
                        "target_identity": "local-review",
                    },
                    preview={
                        "title": state["extraction"].get("title"),
                        "company": state["extraction"].get("company"),
                        "invocation_id": invocation["id"],
                        "idempotency_key": idempotency_key,
                        "error": invocation.get("error") or str(unknown),
                    },
                    ttl_seconds=APPROVAL_TTL_SECONDS,
                )
                if request["status"] == "pending":
                    interrupt({
                        "type": "reconciliation_request",
                        "request_id": request["id"],
                        "request_version": request["version"],
                        "kind": request["kind"],
                        "binding": request["binding"],
                        "preview": request["preview"],
                        "expires_at": request["expires_at"],
                    })
                decision = repo.get_request_decision(request["id"])
                if not decision:
                    raise RuntimeError("reconciliation interrupt resumed without a durable decision")
                resolution = decision["decision"]
                resolution_payload = decision.get("payload") or {}
                reconciliation = {
                    "request_id": request["id"],
                    "decision_id": decision["id"],
                    "resolution": resolution,
                    "actor": decision["actor"],
                }
                if resolution == "verified_success":
                    confirmed_output = resolution_payload.get("output") or {
                        "status": "succeeded",
                        "provider_ref": resolution_payload["provider_ref"],
                    }
                    output = repo.complete_tool_invocation(
                        invocation["id"], output=confirmed_output,
                        provider_ref=resolution_payload["provider_ref"],
                    )
                elif resolution == "verified_not_executed":
                    output = _cached_or_call(
                        repo=repo, state=state, node="dispatch_tool",
                        producer=lambda: apply(allow_unknown_retry=True), external=False,
                    )
                elif resolution != "unresolved":
                    raise RuntimeError(f"unexpected reconciliation resolution: {resolution}")
                else:
                    output = repo.get_tool_invocation(invocation["id"])
                    assert output is not None
                    repo.save_step_result(
                        state["run_id"], "dispatch_tool", state.get("input_revision", 1),
                        PROMPT_VERSION, output,
                    )
                return {
                    "tool": output, "reconciliation": reconciliation,
                    "current_node": "dispatch_tool",
                }

        graph.add_node("policy_gate", policy_gate)
        graph.add_node("draft_artifact", draft_artifact)
        graph.add_node("approval_interrupt", approval_interrupt)
        graph.add_node("clarification_interrupt", clarification_interrupt)
        graph.add_node("dispatch_tool", dispatch_tool)
        graph.add_conditional_edges(
            "match",
            lambda state: "clarify" if _needs_clarification(state["posting_text"], state["extraction"]) else "policy",
            {"clarify": "clarification_interrupt", "policy": "policy_gate"},
        )
        graph.add_conditional_edges(
            "policy_gate",
            lambda state: "blocked" if state["policy"]["decision"] == "blocked" else "review",
            {"blocked": "persist_result", "review": "draft_artifact"},
        )
        graph.add_edge("clarification_interrupt", "extract")
        graph.add_edge("draft_artifact", "approval_interrupt")
        graph.add_conditional_edges(
            "approval_interrupt",
            lambda state: "dispatch" if state["approval"]["decision"] == "approve" else "persist",
            {"dispatch": "dispatch_tool", "persist": "persist_result"},
        )
        graph.add_edge("dispatch_tool", "persist_result")
    graph.add_edge("persist_result", END)
    return graph
