-- Generated from jobscout.workflows.postgres_schema.render_postgres_schema().
-- This file is mounted by docker-compose.postgres.yml for a local fresh DB.
BEGIN;

CREATE TABLE IF NOT EXISTS schema_migrations (
    version integer PRIMARY KEY,
    applied_at timestamptz NOT NULL DEFAULT now()
);

-- jobscout migration 1
CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TABLE workflow_runs (
    id uuid PRIMARY KEY,
    thread_id uuid NOT NULL UNIQUE,
    owner text NOT NULL,
    workflow text NOT NULL,
    status text NOT NULL CHECK (status IN ('queued', 'running', 'waiting_for_human', 'waiting_approval', 'retry_scheduled', 'cancel_requested', 'completed', 'failed', 'cancelled')),
    outcome text,
    current_node text,
    error text,
    workflow_version text NOT NULL,
    schema_version text NOT NULL,
    prompt_version text NOT NULL,
    model_config_version text NOT NULL,
    policy_version text NOT NULL,
    input_revision integer NOT NULL DEFAULT 1 CHECK (input_revision > 0),
    checkpoint_ref text,
    cancel_requested_at timestamptz,
    llm_attempts_used integer NOT NULL DEFAULT 0 CHECK (llm_attempts_used >= 0),
    llm_attempt_budget integer NOT NULL DEFAULT 8 CHECK (llm_attempt_budget >= 0),
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    started_at timestamptz,
    completed_at timestamptz
);

CREATE TABLE workflow_commands (
    id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES workflow_runs(id),
    kind text NOT NULL,
    payload_json jsonb NOT NULL,
    dedupe_key text NOT NULL UNIQUE,
    available_at timestamptz NOT NULL,
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'processing', 'consumed', 'failed')),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    processing_started_at timestamptz,
    consumed_at timestamptz,
    last_error text
);
CREATE INDEX workflow_commands_ready ON workflow_commands(status, available_at);
CREATE INDEX workflow_commands_by_run ON workflow_commands(run_id, status, available_at);

CREATE TABLE request_receipts (
    owner text NOT NULL,
    route text NOT NULL,
    idempotency_key text NOT NULL,
    body_hash text NOT NULL,
    response_json jsonb NOT NULL,
    status_code integer NOT NULL,
    run_id uuid REFERENCES workflow_runs(id),
    created_at timestamptz NOT NULL,
    PRIMARY KEY (owner, route, idempotency_key)
);
CREATE INDEX request_receipts_by_run ON request_receipts(run_id);

CREATE TABLE input_snapshots (
    id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES workflow_runs(id),
    owner text NOT NULL,
    kind text NOT NULL,
    content text NOT NULL,
    content_hash text NOT NULL,
    version integer NOT NULL CHECK (version > 0),
    created_at timestamptz NOT NULL,
    UNIQUE (run_id, kind, version)
);
CREATE INDEX input_snapshots_by_run ON input_snapshots(run_id, kind, version);

CREATE TABLE step_results (
    id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES workflow_runs(id),
    node text NOT NULL,
    input_revision integer NOT NULL CHECK (input_revision > 0),
    node_version text NOT NULL,
    output_json jsonb NOT NULL,
    output_hash text NOT NULL,
    created_at timestamptz NOT NULL,
    UNIQUE (run_id, node, input_revision, node_version)
);
CREATE INDEX step_results_lookup ON step_results(run_id, node, input_revision, node_version);

CREATE TABLE call_attempts (
    id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES workflow_runs(id),
    node text NOT NULL,
    attempt_number integer NOT NULL CHECK (attempt_number > 0),
    status text NOT NULL,
    reserved_budget integer NOT NULL DEFAULT 1 CHECK (reserved_budget >= 0),
    provider_request_id text,
    tokens_in integer,
    tokens_out integer,
    cost_usd numeric,
    error text,
    started_at timestamptz NOT NULL,
    completed_at timestamptz,
    UNIQUE (run_id, node, attempt_number)
);
CREATE INDEX call_attempts_by_run ON call_attempts(run_id, started_at);

CREATE TABLE workflow_results (
    run_id uuid PRIMARY KEY REFERENCES workflow_runs(id),
    outcome text NOT NULL,
    result_json jsonb NOT NULL,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL
);

CREATE TABLE audit_events (
    id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES workflow_runs(id),
    sequence_no bigint NOT NULL CHECK (sequence_no > 0),
    actor text NOT NULL,
    event_type text NOT NULL,
    event_key text NOT NULL UNIQUE,
    payload_json jsonb NOT NULL,
    created_at timestamptz NOT NULL,
    UNIQUE (run_id, sequence_no)
);
CREATE INDEX audit_events_timeline ON audit_events(run_id, sequence_no);

CREATE TABLE fake_provider_counters (
    provider text NOT NULL,
    node text NOT NULL,
    count integer NOT NULL DEFAULT 0 CHECK (count >= 0),
    PRIMARY KEY (provider, node)
);

CREATE TABLE artifacts (
    id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES workflow_runs(id),
    kind text NOT NULL,
    version integer NOT NULL CHECK (version > 0),
    content text NOT NULL,
    content_hash text NOT NULL,
    metadata_json jsonb NOT NULL,
    created_at timestamptz NOT NULL,
    UNIQUE (run_id, kind, version)
);
CREATE INDEX artifacts_by_run ON artifacts(run_id, kind, version);

CREATE TABLE human_requests (
    id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES workflow_runs(id),
    request_key text NOT NULL,
    kind text NOT NULL,
    status text NOT NULL DEFAULT 'pending',
    version integer NOT NULL DEFAULT 1 CHECK (version > 0),
    artifact_id uuid NOT NULL REFERENCES artifacts(id),
    binding_json jsonb NOT NULL,
    preview_json jsonb NOT NULL,
    expires_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL,
    decided_at timestamptz,
    decision_id uuid,
    UNIQUE (run_id, request_key)
);
CREATE INDEX human_requests_by_run ON human_requests(run_id, status);
CREATE INDEX human_requests_expiry ON human_requests(status, expires_at);

CREATE TABLE human_decisions (
    id uuid PRIMARY KEY,
    request_id uuid NOT NULL REFERENCES human_requests(id),
    run_id uuid NOT NULL REFERENCES workflow_runs(id),
    actor text NOT NULL,
    actor_role text NOT NULL DEFAULT 'approver',
    decision text NOT NULL,
    reason text,
    payload_hash text NOT NULL,
    decision_payload_json jsonb,
    expected_request_version integer NOT NULL CHECK (expected_request_version > 0),
    created_at timestamptz NOT NULL,
    UNIQUE (request_id, expected_request_version)
);
CREATE INDEX human_decisions_by_run ON human_decisions(run_id, created_at);

CREATE TABLE tool_invocations (
    id uuid PRIMARY KEY,
    owner text NOT NULL,
    run_id uuid NOT NULL REFERENCES workflow_runs(id),
    action_id text NOT NULL,
    idempotency_key text NOT NULL,
    tool_name text NOT NULL,
    tool_version text NOT NULL,
    target_identity text NOT NULL,
    input_hash text NOT NULL,
    input_json jsonb NOT NULL,
    status text NOT NULL,
    provider_ref text,
    output_json jsonb,
    error text,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    UNIQUE (owner, action_id),
    UNIQUE (owner, idempotency_key)
);
CREATE INDEX tool_invocations_by_run ON tool_invocations(run_id, created_at);

CREATE OR REPLACE FUNCTION jobscout_reject_immutable_mutation()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION '% is immutable', TG_TABLE_NAME; END;
$$;

CREATE TRIGGER input_snapshots_immutable_update BEFORE UPDATE ON input_snapshots FOR EACH ROW EXECUTE FUNCTION jobscout_reject_immutable_mutation();
CREATE TRIGGER input_snapshots_immutable_delete BEFORE DELETE ON input_snapshots FOR EACH ROW EXECUTE FUNCTION jobscout_reject_immutable_mutation();
CREATE TRIGGER artifacts_immutable_update BEFORE UPDATE ON artifacts FOR EACH ROW EXECUTE FUNCTION jobscout_reject_immutable_mutation();
CREATE TRIGGER artifacts_immutable_delete BEFORE DELETE ON artifacts FOR EACH ROW EXECUTE FUNCTION jobscout_reject_immutable_mutation();
CREATE TRIGGER human_decisions_immutable_update BEFORE UPDATE ON human_decisions FOR EACH ROW EXECUTE FUNCTION jobscout_reject_immutable_mutation();
CREATE TRIGGER human_decisions_immutable_delete BEFORE DELETE ON human_decisions FOR EACH ROW EXECUTE FUNCTION jobscout_reject_immutable_mutation();
CREATE TRIGGER audit_events_append_only_update BEFORE UPDATE ON audit_events FOR EACH ROW EXECUTE FUNCTION jobscout_reject_immutable_mutation();
CREATE TRIGGER audit_events_append_only_delete BEFORE DELETE ON audit_events FOR EACH ROW EXECUTE FUNCTION jobscout_reject_immutable_mutation();

-- jobscout migration 2
CREATE TABLE worker_heartbeats (
    worker_id text PRIMARY KEY,
    pid integer NOT NULL,
    state text NOT NULL,
    active_command_id uuid,
    last_seen_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL
);
CREATE INDEX worker_heartbeats_last_seen ON worker_heartbeats(last_seen_at);

INSERT INTO schema_migrations(version) VALUES (1) ON CONFLICT (version) DO NOTHING;
INSERT INTO schema_migrations(version) VALUES (2) ON CONFLICT (version) DO NOTHING;
COMMIT;
