# Stateful Agent P0 runbook

P0 uses the existing JobScout package plus a separate durable workflow store. It does not read `profile/cv.md` or `jobscout.db` for the synthetic demo.

## Install and test

```bash
cd ~/jobscout
uv sync --extra dev
uv run pytest -q
```

The pinned runtime is `langgraph==1.2.11` with `langgraph-checkpoint-sqlite==3.1.1`. Each run directory contains `workflow.sqlite3`, `checkpoints.sqlite3`, `sandbox.sqlite3` (review workflow only), and the worker lock file.

## Offline demo

```bash
export DATA_DIR="$(mktemp -d)"
uv run python -m jobscout.workflows.demo --data-dir "$DATA_DIR"
```

The demo creates a synthetic posting/CV snapshot, enqueues the start command, runs one worker, and prints the completed result and durable fake call counters.

## API and worker

Terminal 1:

```bash
export JOBSCOUT_WORKFLOW_DATA_DIR="$(mktemp -d)"
JOBSCOUT_LOCAL_NO_AUTH=1 uv run uvicorn jobscout.api:app --host 127.0.0.1 --port 8000
```

Terminal 2:

```bash
uv run python -m jobscout.workflows.worker \
  --data-dir "$JOBSCOUT_WORKFLOW_DATA_DIR"
```

Health checks:

```bash
curl http://127.0.0.1:8000/health/live
curl http://127.0.0.1:8000/health/ready
curl http://127.0.0.1:8000/metrics
```

`/health/live` is process liveness. `/health/ready` checks the workflow DB and,
when a worker has started, includes its low-cardinality heartbeat state, age,
and freshness flag. The
Prometheus-compatible `/metrics` response reports lifecycle counts, durable
attempts, unknown tool outcomes, and heartbeat-row count without run IDs as
metric labels.

## Consistent SQLite backup/restore

Do not copy a live SQLite file directly. The backup utility uses SQLite's
consistent backup API and restores only into an empty target directory:

```bash
uv run python -m jobscout.workflows.backup backup \
  --data-dir "$JOBSCOUT_WORKFLOW_DATA_DIR" \
  --output-dir "$(mktemp -d)"

uv run python -m jobscout.workflows.backup restore \
  --backup-dir /path/to/backup \
  --data-dir /path/to/empty-restore-dir
```

After restoring, reconcile domain and checkpoint stores before starting a
worker; the restore command intentionally refuses to overwrite an existing
database.

Create a synthetic run from a third terminal:

```bash
curl -i -X POST http://127.0.0.1:8000/runs \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: demo-1' \
  -d '{"workflow":"job_analysis_v1","posting_text":"Title: Python Engineer\nCompany: Synthetic\nRequirements:\n- Python\n- FastAPI\n","cv_text":"Python and FastAPI engineer"}'
```

Use the returned `run_id` with:

```bash
curl http://127.0.0.1:8000/runs/<run_id>
curl http://127.0.0.1:8000/runs/<run_id>/result
curl 'http://127.0.0.1:8000/runs/<run_id>/events?after=0'
```

For a single command instead of a long-running worker, add `--once`.

## Reproducible crash/resume

This deliberately exits the worker after the extraction `step_result` transaction and before LangGraph can write its checkpoint:

```bash
export DATA_DIR="$(mktemp -d)"
uv run python - <<'PY'
import os
from jobscout.workflows.config import WorkflowPaths
from jobscout.workflows.service import WorkflowService

paths = WorkflowPaths.from_env(os.environ["DATA_DIR"])
response, _ = WorkflowService(paths).create_run(
    {"workflow":"job_analysis_v1", "posting_text":"Title: Python\nCompany: Synthetic\nRequirements:\n- Python\n", "cv_text":"Python engineer"},
    "crash-demo-1",
)
print(response["run_id"])
PY
JOBSCOUT_CRASH_AFTER_STEP_RESULT=extract \
  uv run python -m jobscout.workflows.worker --data-dir "$DATA_DIR" --once || test "$?" -eq 70
uv run python -m jobscout.workflows.worker --data-dir "$DATA_DIR" --once
```

After the second command, the run is `completed`; the durable `fake_provider_counters` table reports `extract=1, match=1`. The second process reuses the saved extraction result even though the first process never wrote the extraction checkpoint.

The guarantee is at-least-once around provider calls. If a provider responds and the process dies before the local receipt/step-result transaction, a repeat provider call and unknown usage remain possible; P0 does not claim exactly-once external execution.

## P1 review demo

The review workflow is server-defined as `job_analysis_review_v1`. It creates a
versioned draft artifact, applies the deterministic policy gate, pauses at a
LangGraph approval interrupt, and resumes the same thread after the decision:

```bash
DATA_DIR="$(mktemp -d)"
uv run python -m jobscout.workflows.demo \
  --data-dir "$DATA_DIR" --review --decision approve
```

For an API-driven review, create the run with
`{"workflow":"job_analysis_review_v1", ...}`, run the worker once, inspect
`GET /runs/<run_id>/requests`, then submit
`POST /runs/<run_id>/approvals/<request_id>/decision` with an
`Idempotency-Key` and `expected_request_version`. Run the worker again to
materialize `applied` or `rejected`. Approval dispatches the draft to the local
offline sandbox; the result and audit events include the durable tool invocation
and provider reference.

The offline sandbox is an allowlisted typed action boundary: only the
`artifact-apply` action for target `local-review` and the exact artifact
binding payload are accepted. Arbitrary tool/action instructions are rejected
before a sandbox case or receipt is written.

The standalone offline OpenAPI contract can be inspected on an isolated data
directory with:

```bash
export JOBSCOUT_SANDBOX_DATA_DIR="$(mktemp -d)"
export JOBSCOUT_SANDBOX_TOKEN="$(openssl rand -hex 32)"  # bearer token for /v1/dispatch
uv run uvicorn jobscout.workflows.sandbox_api:app \
  --host 127.0.0.1 --port 8010
```

The workflow worker uses the in-process adapter for a network-free demo; the
OpenAPI app is the typed separate-process boundary for the next deployment
profile.

The API rejects every request except the health checks until one of two modes is
configured. `JOBSCOUT_LOCAL_NO_AUTH=1` maps same-origin loopback requests to the
synthetic `local` owner with the combined operator/approver role. Do not use it
behind a reverse proxy, because proxied requests also arrive from loopback.
Otherwise set `JOBSCOUT_API_TOKENS` to a JSON object that maps each bearer token
(at least 32 characters) to its principal; tokens take precedence over local mode:

```bash
TOKEN="$(openssl rand -hex 32)"
export JOBSCOUT_API_TOKENS="{\"$TOKEN\": {\"owner\": \"alice\", \"role\": \"approver\"}}"
curl -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8000/runs/<run_id>
```

The `/jobs` tracker is a single-user database: only tokens with owner `local` can
use it. Owner and role are never read from other headers or the request body. `viewer`
can read, `operator` can create/retry/cancel, and `approver` can decide approval
or reconciliation.

If a tool response is unknown, the run remains paused and exposes a
`tool_reconciliation` request. Resolve it through
`POST /runs/<run_id>/reconciliations/<request_id>/resolution` with one of
`verified_success`, `verified_not_executed`, or `unresolved`. Workers never
automatically retry an unknown mutation.

## Sandbox response-loss recovery

The automated acceptance test `test_f14_sandbox_effect_is_reconciled_after_worker_crash`
exercises this mutation boundary without network access. It proves that the
first process can commit one sandbox case and its receipt, exit before returning
the response, and that the next process reconciles that receipt, completes the
same run, and creates no duplicate case or extraction/matching call. This is an
offline idempotency demonstration; a real provider still needs its own receipt
and reconciliation contract.

The same path is reproducible with the synthetic demo. The first command exits
with code 70 after committing the sandbox effect; rerunning it without the crash
flag resumes the run and prints `outcome: applied`.

```bash
DATA_DIR="$(mktemp -d)"
uv run python -m jobscout.workflows.demo \
  --data-dir "$DATA_DIR" --review --decision approve \
  --crash-after-sandbox-effect || test "$?" -eq 70
uv run python -m jobscout.workflows.demo \
  --data-dir "$DATA_DIR" --review --decision approve
```

The acceptance test `test_f20_terminal_checkpoint_crash_after_resume_is_reconciled`
covers the later boundary where the sandbox effect, terminal checkpoint, and
workflow result are already durable but the worker dies before command ack.
Startup reconciliation completes the run without another approval or mutation.

## P2 PostgreSQL profile

The default offline runtime remains SQLite. The repository also contains an
isolated PostgreSQL schema contract for the next shared-storage deployment
profile. It covers the P0/P1 domain tables, JSON payload columns, foreign-key
indexes, idempotency constraints, and append-only guards for immutable snapshots,
artifacts, human decisions, and audit events.

Inspect the versioned contract without a database:

```bash
uv run python -m jobscout.workflows.postgres_schema
uv run python -m jobscout.workflows.postgres_schema --print-sql > /tmp/jobscout-postgres-schema.sql
```

Start a disposable local PostgreSQL profile (requires Docker):

```bash
docker compose -f docker-compose.postgres.yml up -d
uv run python -m jobscout.workflows.postgres_schema \
  --dsn 'postgresql://jobscout:jobscout-local-only@127.0.0.1:54329/jobscout'
docker compose -f docker-compose.postgres.yml down -v
```

Run the opt-in PostgreSQL contract test against that local profile:

```bash
export JOBSCOUT_POSTGRES_TEST_DSN='postgresql://jobscout:jobscout-local-only@127.0.0.1:54329/jobscout'
uv run --extra postgres pytest -q tests/test_postgres_integration.py
```

Without `JOBSCOUT_POSTGRES_TEST_DSN`, the integration test is skipped and the
normal offline suite remains fully self-contained.

The Compose profile is intentionally not selected by the SQLite API or worker.
Set `JOBSCOUT_POSTGRES_DSN` to opt the API and worker into the PostgreSQL domain
repository and LangGraph `PostgresSaver` checkpoint store. The same synthetic
workflow then runs against both durable stores; the normal functional demo
without that variable remains the SQLite path above.

## Optional MCP sandbox contract

The sandbox can also be exposed through the official MCP Python SDK v2. The
MCP surface registers one typed `apply_artifact` tool, reuses the exact
allowlist/idempotency checks from the OpenAPI sandbox, and rejects missing or
invalid bearer tokens. The HTTP and SSE transports do not start without
`JOBSCOUT_MCP_SHARED_TOKEN`; only stdio works without it:

```bash
uv sync --extra mcp
JOBSCOUT_MCP_SHARED_TOKEN="$(openssl rand -hex 32)" \
  uv run python -m jobscout.workflows.mcp_server \
  --transport streamable-http --sandbox-db "$(mktemp -u).sqlite3"
```

The in-memory contract test is offline; a networked MCP auth/timeout test still
requires launching the server and an MCP client in an integration environment.
