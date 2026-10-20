"""Single-owner durable worker for P0 workflow commands."""
from __future__ import annotations

import argparse
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from langgraph.types import Command

from .adapters import OfflineAdapter
from .backend import open_workflow_db, workflow_checkpointer
from .config import REVIEW_WORKFLOW_NAME, WorkflowPaths
from .job_analysis import CancelRequested, build_graph
from .sandbox import LocalSandbox


class WorkerAlreadyRunning(RuntimeError):
    pass


@contextmanager
def worker_lock(path: Path) -> Iterator[None]:
    import fcntl

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise WorkerAlreadyRunning(f"worker lock is held: {path}") from exc
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class WorkflowWorker:
    def __init__(self, paths: WorkflowPaths):
        self.paths = paths

    def run_once(self) -> bool:
        db = open_workflow_db(self.paths)
        sandbox: LocalSandbox | None = None
        worker_id = f"{self.paths.workflow_db.resolve()}"
        try:
            db.record_worker_heartbeat(worker_id, state="starting")
            db.recover_processing_commands()
            db.recover_expired_human_requests()
            # A crash after the terminal checkpoint/result but before the domain
            # projection is repaired on the next startup without model work.
            with workflow_checkpointer(self.paths) as recovery_checkpointer:
                for incomplete in db.incomplete_result_runs():
                    recovery_config = {"configurable": {"thread_id": incomplete["thread_id"]}}
                    terminal = recovery_checkpointer.get_tuple(recovery_config)
                    if terminal:
                        ref = terminal.config["configurable"].get("checkpoint_id", "unknown")
                        db.reconcile_completed_projection(incomplete["id"], ref)
            command = db.claim_next_command()
            if not command:
                db.record_worker_heartbeat(worker_id, state="idle")
                return False
            run_id = command["run_id"]
            db.record_worker_heartbeat(worker_id, state="processing", active_command_id=command["id"])
            run = db.get_run(run_id)
            if not run:
                db.mark_failed(command["id"], run_id, "command references missing run")
                return True
            if run["status"] == "completed" and db.get_result(run_id):
                # A crash after the terminal projection but before command ack is
                # acknowledged without replaying the graph or provider calls.
                db.command_done(command["id"])
                return True
            if db.is_cancel_requested(run_id):
                db.cancel_run(run_id, command["id"])
                return True
            db.set_running(run_id)
            inputs = db.get_inputs(run_id)
            adapter = OfflineAdapter(db)
            require_approval = run["workflow"] == REVIEW_WORKFLOW_NAME
            if require_approval:
                sandbox = LocalSandbox(self.paths.sandbox_db)
            command_payload = json.loads(command["payload_json"])
            with workflow_checkpointer(self.paths) as checkpointer:
                graph = build_graph(
                    db, adapter, require_approval=require_approval, sandbox=sandbox
                ).compile(checkpointer=checkpointer)
                config = {"configurable": {"thread_id": run["thread_id"]}}
                checkpoint = checkpointer.get_tuple(config)
                initial = None
                if command["kind"] in {
                    "resume_approval", "resume_reconciliation", "resume_clarification",
                }:
                    initial = Command(resume=command_payload["resume"])
                elif checkpoint is None:
                    initial = {
                        "run_id": run_id,
                        "thread_id": run["thread_id"],
                        "input_revision": run["input_revision"],
                        "posting_text": inputs["posting"],
                        "cv_text": inputs["cv"],
                    }
                graph_result = graph.invoke(initial, config=config, durability="sync")
                latest = checkpointer.get_tuple(config)
                if latest is None:
                    raise RuntimeError("graph completed without a terminal checkpoint")
                checkpoint_ref = latest.config["configurable"].get("checkpoint_id", "unknown")
                interrupts = graph_result.get("__interrupt__") if isinstance(graph_result, dict) else None
            if interrupts:
                interrupt_value = interrupts[0].value
                db.mark_waiting_approval(
                    run_id, command["id"], checkpoint_ref, interrupt_value["request_id"],
                    current_node=(
                        "dispatch_tool"
                        if interrupt_value.get("type") == "reconciliation_request"
                        else "clarification_interrupt"
                        if interrupt_value.get("type") == "clarification_request"
                        else "approval_interrupt"
                    ),
                )
                return True
            if os.getenv("JOBSCOUT_CRASH_AFTER_TERMINAL_CHECKPOINT") == "1":
                # The terminal checkpoint and workflow result are durable; the
                # next worker must repair the projection and command ack.
                os._exit(70)
            if db.is_cancel_requested(run_id):
                db.cancel_run(run_id, command["id"])
            else:
                db.finalize_run(run_id, command["id"], checkpoint_ref)
            return True
        except CancelRequested:
            db.cancel_run(command["run_id"], command["id"])  # type: ignore[name-defined]
            return True
        except BaseException as exc:
            # os._exit crash hooks intentionally bypass this path, leaving command=processing.
            if "command" in locals():
                db.mark_failed(command["id"], command["run_id"], f"{type(exc).__name__}: {exc}")
            raise
        finally:
            if "db" in locals():
                try:
                    db.record_worker_heartbeat(worker_id, state="idle")
                except Exception:
                    pass
            if sandbox is not None:
                sandbox.close()
            db.close()

    def run_forever(self, poll_seconds: float = 0.25) -> None:
        while True:
            did_work = self.run_once()
            if not did_work:
                time.sleep(poll_seconds)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the JobScout durable P0 worker")
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--once", action="store_true", help="process at most one command")
    args = parser.parse_args(argv)
    paths = WorkflowPaths.from_env(args.data_dir)
    worker = WorkflowWorker(paths)
    try:
        with worker_lock(paths.worker_lock):
            if args.once:
                worker.run_once()
            else:
                worker.run_forever()
    except WorkerAlreadyRunning as exc:
        print(str(exc), file=os.sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
