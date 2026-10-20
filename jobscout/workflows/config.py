"""Configuration for the P0 workflow data and pinned runtime versions."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


WORKFLOW_NAME = "job_analysis_v1"
REVIEW_WORKFLOW_NAME = "job_analysis_review_v1"
WORKFLOW_VERSION = "job-analysis-1"
REVIEW_WORKFLOW_VERSION = "job-analysis-review-1"
SCHEMA_VERSION = "p2-ops-1"
PROMPT_VERSION = "offline-heuristic-1"
MODEL_CONFIG_VERSION = "offline-1"
POLICY_VERSION = "local-p0-1"
REVIEW_POLICY_VERSION = "job-review-policy-1"
APPROVAL_TTL_SECONDS = 24 * 60 * 60
MAX_INPUT_CHARS = 200_000
MAX_CLARIFICATION_CHARS = 8_000
MAX_NODE_ATTEMPTS = 3
MAX_LLM_ATTEMPTS = 8
WORKER_HEARTBEAT_STALE_SECONDS = 30


@dataclass(frozen=True)
class WorkflowPaths:
    """The two durable stores used by the workflow runtime."""

    data_dir: Path

    @property
    def workflow_db(self) -> Path:
        return self.data_dir / "workflow.sqlite3"

    @property
    def checkpoint_db(self) -> Path:
        return self.data_dir / "checkpoints.sqlite3"

    @property
    def sandbox_db(self) -> Path:
        return self.data_dir / "sandbox.sqlite3"

    @property
    def worker_lock(self) -> Path:
        return self.data_dir / "workflow.worker.lock"

    @classmethod
    def from_env(cls, data_dir: str | Path | None = None) -> "WorkflowPaths":
        configured = data_dir or os.getenv("JOBSCOUT_WORKFLOW_DATA_DIR")
        if configured:
            root = Path(configured)
        else:
            root = Path(__file__).resolve().parents[2] / ".jobscout-workflow"
        root.mkdir(parents=True, exist_ok=True)
        return cls(root.resolve())
