"""Reproducible offline synthetic demo for the P0 workflow."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from .config import REVIEW_WORKFLOW_NAME, WorkflowPaths
from .repository import WorkflowDB
from .service import WorkflowService
from .worker import WorkflowWorker, worker_lock


POSTING = """Title: Senior Python Engineer
Company: Synthetic Labs
Location: Belgrade
Remote: hybrid
Seniority: senior
Salary: 3000 EUR monthly
Requirements:
- Python
- FastAPI
- SQLite
Nice to have:
- LangGraph
Language: en
"""

CV = """Ana is a Python engineer. Built production FastAPI services and SQLite-backed tools.
Experience includes durable background workers and testing."""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the offline JobScout P0 demo")
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--review", action="store_true", help="run the P1 approval workflow")
    parser.add_argument("--decision", choices=["approve", "reject"], help="decision for --review")
    parser.add_argument(
        "--crash-after-sandbox-effect", action="store_true",
        help="exit after the offline sandbox commits its effect (review only)",
    )
    args = parser.parse_args(argv)
    paths = WorkflowPaths.from_env(args.data_dir)
    service = WorkflowService(paths)
    workflow = REVIEW_WORKFLOW_NAME if args.review else "job_analysis_v1"
    response, reused = service.create_run(
        {"workflow": workflow, "posting_text": POSTING, "cv_text": CV},
        "synthetic-demo",
    )
    with worker_lock(paths.worker_lock):
        WorkflowWorker(paths).run_once()
        if args.review and args.decision:
            request = service.get_requests(response["run_id"])[0]
            if request["status"] == "pending":
                service.decide_approval(
                    run_id=response["run_id"], request_id=request["id"],
                    idempotency_key="synthetic-demo-decision", decision=args.decision,
                    reason="synthetic demo decision", expected_request_version=request["version"],
                )
            if args.crash_after_sandbox_effect:
                os.environ["JOBSCOUT_CRASH_AFTER_SANDBOX_EFFECT"] = "1"
            WorkflowWorker(paths).run_once()
    run = service.get_run(response["run_id"])
    result = service.get_result(response["run_id"])
    db = WorkflowDB(paths.workflow_db)
    try:
        counts = db.fake_counts()
    finally:
        db.close()
    print(json.dumps({"response": response, "reused": reused, "run": run, "result": result, "fake_calls": counts}, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
