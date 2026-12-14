CREATE FUNCTION public.events_append_only() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        RAISE EXCEPTION 'event log is append-only: UPDATE is not allowed'
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    IF TG_OP = 'DELETE' THEN
        IF current_setting('berry.retention', true) IS DISTINCT FROM 'on' THEN
            RAISE EXCEPTION 'event log is append-only: DELETE is allowed only by the retention policy'
                USING ERRCODE = 'integrity_constraint_violation';
        END IF;
        RETURN OLD;
    END IF;
    RETURN NULL;
END;
$$;

CREATE TABLE public.agent_messages (
    id uuid NOT NULL,
    session_id uuid NOT NULL,
    role character varying(16) NOT NULL,
    content text NOT NULL,
    seq bigint NOT NULL,
    client_message_id character varying(128),
    covers_through_seq bigint,
    turn_id uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    blocks jsonb,
    CONSTRAINT ck_agent_messages_agent_messages_role CHECK (((role)::text = ANY ((ARRAY['user'::character varying, 'assistant'::character varying, 'summary'::character varying, 'tool'::character varying])::text[])))
);

CREATE TABLE public.agent_profiles (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    project_id uuid,
    role_key character varying(32) NOT NULL,
    name character varying(128) NOT NULL,
    purpose text DEFAULT ''::text NOT NULL,
    instructions text DEFAULT ''::text NOT NULL,
    tool_groups jsonb DEFAULT '[]'::jsonb NOT NULL,
    tool_names jsonb DEFAULT '[]'::jsonb NOT NULL,
    allow_mcp boolean DEFAULT false NOT NULL,
    can_request_acceptance boolean DEFAULT false NOT NULL,
    skill_ids jsonb DEFAULT '[]'::jsonb NOT NULL,
    environment_profile character varying(64),
    is_builtin boolean DEFAULT false NOT NULL,
    enabled boolean DEFAULT true NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE public.agent_sessions (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    project_id uuid NOT NULL,
    title character varying(200) NOT NULL,
    status character varying(16) NOT NULL,
    created_by uuid,
    last_stream_seq bigint NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    kind character varying(16) DEFAULT 'main'::character varying NOT NULL,
    parent_session_id uuid,
    parent_turn_id uuid,
    role_key character varying(32),
    task_id uuid,
    step_id uuid,
    assistant_mode character varying(16) DEFAULT 'coordinator'::character varying NOT NULL,
    node_execution_id uuid,
    CONSTRAINT ck_agent_sessions_agent_sessions_assistant_mode CHECK (((assistant_mode)::text = ANY ((ARRAY['coordinator'::character varying, 'pair'::character varying])::text[]))),
    CONSTRAINT ck_agent_sessions_agent_sessions_kind CHECK (((kind)::text = ANY ((ARRAY['main'::character varying, 'subagent'::character varying, 'role'::character varying])::text[]))),
    CONSTRAINT ck_agent_sessions_agent_sessions_status CHECK (((status)::text = ANY ((ARRAY['active'::character varying, 'archived'::character varying])::text[])))
)
WITH (fillfactor='80');

CREATE TABLE public.agent_stream_events (
    id bigint NOT NULL,
    session_id uuid NOT NULL,
    turn_id uuid NOT NULL,
    seq bigint NOT NULL,
    type character varying(32) NOT NULL,
    data jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_agent_stream_events_agent_stream_events_type CHECK (((type)::text = ANY ((ARRAY['turn_started'::character varying, 'delta'::character varying, 'turn_completed'::character varying, 'turn_failed'::character varying, 'turn_cancelled'::character varying, 'tool_call_started'::character varying, 'tool_call_completed'::character varying, 'approval_requested'::character varying, 'approval_resolved'::character varying, 'subagent_started'::character varying, 'subagent_completed'::character varying, 'question_asked'::character varying, 'question_answered'::character varying, 'surface_open'::character varying, 'tool_output_chunk'::character varying, 'thinking_delta'::character varying, 'turn_waiting_human'::character varying])::text[])))
);

ALTER TABLE public.agent_stream_events ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.agent_stream_events_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE public.agent_tool_calls (
    id uuid NOT NULL,
    session_id uuid NOT NULL,
    turn_id uuid NOT NULL,
    seq bigint NOT NULL,
    iteration integer NOT NULL,
    "position" integer NOT NULL,
    name character varying(128) NOT NULL,
    kind character varying(16) DEFAULT 'builtin'::character varying NOT NULL,
    arguments jsonb NOT NULL,
    status character varying(16) DEFAULT 'pending_approval'::character varying NOT NULL,
    result text,
    is_error boolean NOT NULL,
    error_code character varying(64),
    duration_ms integer,
    approval_id uuid,
    sandbox_run_id uuid,
    subagent_session_id uuid,
    started_at timestamp with time zone,
    finished_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    mcp_server_id uuid,
    arguments_redacted jsonb,
    provider_call_id character varying(128),
    CONSTRAINT ck_agent_tool_calls_agent_tool_calls_kind CHECK (((kind)::text = ANY ((ARRAY['builtin'::character varying, 'mcp'::character varying, 'subagent'::character varying])::text[]))),
    CONSTRAINT ck_agent_tool_calls_agent_tool_calls_status CHECK (((status)::text = ANY ((ARRAY['queued'::character varying, 'pending_approval'::character varying, 'running'::character varying, 'succeeded'::character varying, 'failed'::character varying, 'denied'::character varying, 'cancelled'::character varying])::text[])))
);

CREATE TABLE public.agent_turns (
    id uuid NOT NULL,
    session_id uuid NOT NULL,
    status character varying(16) NOT NULL,
    model_id uuid,
    job_id uuid,
    attempts jsonb NOT NULL,
    error_code character varying(64),
    error_message text,
    cancel_requested boolean NOT NULL,
    started_at timestamp with time zone,
    finished_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    served_model character varying(128),
    lease_owner character varying(128),
    lease_expires_at timestamp with time zone,
    current_iteration integer DEFAULT 0 NOT NULL,
    active_elapsed_ms integer DEFAULT 0 NOT NULL,
    wip_ref character varying(256),
    CONSTRAINT ck_agent_turns_agent_turns_status CHECK (((status)::text = ANY ((ARRAY['queued'::character varying, 'running'::character varying, 'waiting_human'::character varying, 'succeeded'::character varying, 'failed'::character varying, 'cancelled'::character varying])::text[])))
);

CREATE TABLE public.agent_usage (
    id uuid NOT NULL,
    session_id uuid NOT NULL,
    turn_id uuid,
    model_id uuid,
    provider_type character varying(32) NOT NULL,
    model_identifier character varying(128) NOT NULL,
    input_tokens integer NOT NULL,
    output_tokens integer NOT NULL,
    cached_tokens integer NOT NULL,
    cost numeric(14,6),
    currency character varying(3),
    purpose character varying(16) NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    served_model_identifier character varying(128),
    subagent_session_id uuid,
    cache_creation_tokens integer DEFAULT 0 NOT NULL,
    reasoning_tokens integer DEFAULT 0 NOT NULL,
    CONSTRAINT ck_agent_usage_agent_usage_purpose CHECK (((purpose)::text = ANY ((ARRAY['turn'::character varying, 'compaction'::character varying, 'subagent'::character varying])::text[])))
);

CREATE TABLE public.approvals (
    id uuid NOT NULL,
    session_id uuid,
    turn_id uuid,
    tool_call_id uuid,
    tool_name character varying(128),
    arguments jsonb,
    status character varying(16) DEFAULT 'pending'::character varying NOT NULL,
    requested_at timestamp with time zone DEFAULT now() NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    decided_at timestamp with time zone,
    decided_by uuid,
    comment text,
    kind character varying(16) DEFAULT 'tool_call'::character varying NOT NULL,
    task_id uuid,
    step_id uuid,
    summary text,
    plan_version_id uuid,
    run_id uuid,
    arguments_redacted jsonb,
    execution_run_id uuid,
    node_execution_id uuid,
    CONSTRAINT ck_approvals_approvals_kind CHECK (((kind)::text = ANY ((ARRAY['tool_call'::character varying, 'task_acceptance'::character varying, 'plan_change'::character varying])::text[]))),
    CONSTRAINT ck_approvals_approvals_plan_change_links CHECK ((((kind)::text <> 'plan_change'::text) OR ((task_id IS NOT NULL) AND (plan_version_id IS NOT NULL) AND ((run_id IS NOT NULL) OR (execution_run_id IS NOT NULL))))),
    CONSTRAINT ck_approvals_approvals_session_required CHECK ((((kind)::text <> 'tool_call'::text) OR ((session_id IS NOT NULL) AND (turn_id IS NOT NULL)))),
    CONSTRAINT ck_approvals_approvals_status CHECK (((status)::text = ANY ((ARRAY['pending'::character varying, 'approved'::character varying, 'denied'::character varying, 'expired'::character varying, 'cancelled'::character varying])::text[])))
);

CREATE TABLE public.artifact_revisions (
    id uuid NOT NULL,
    artifact_id uuid NOT NULL,
    version integer NOT NULL,
    content text NOT NULL,
    edited_by uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_artifact_revisions_artifact_revisions_version CHECK ((version >= 1))
);

CREATE TABLE public.artifacts (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    task_id uuid NOT NULL,
    step_id uuid,
    kind character varying(32) NOT NULL,
    title character varying(500) NOT NULL,
    content text,
    url character varying(2048),
    metadata jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    node_execution_id uuid,
    version integer DEFAULT 1 NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_artifacts_artifacts_content_or_url CHECK (((content IS NOT NULL) OR (url IS NOT NULL))),
    CONSTRAINT ck_artifacts_artifacts_kind CHECK (((kind)::text = ANY ((ARRAY['spec'::character varying, 'report'::character varying, 'diff'::character varying, 'pull_request'::character varying, 'link'::character varying, 'file'::character varying])::text[]))),
    CONSTRAINT ck_artifacts_artifacts_version CHECK ((version >= 1))
);

CREATE TABLE public.coo_analyses (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    project_id uuid NOT NULL,
    window_start timestamp with time zone NOT NULL,
    window_end timestamp with time zone NOT NULL,
    status character varying(32) NOT NULL,
    findings_count integer NOT NULL,
    consistency character varying(16),
    base_seq bigint,
    trigger character varying(16) NOT NULL,
    started_at timestamp with time zone DEFAULT now() NOT NULL,
    finished_at timestamp with time zone,
    session_id uuid,
    turn_id uuid,
    error_code character varying(64),
    CONSTRAINT ck_coo_analyses_coo_analyses_consistency CHECK (((consistency IS NULL) OR ((consistency)::text = ANY ((ARRAY['current'::character varying, 'eventual'::character varying])::text[])))),
    CONSTRAINT ck_coo_analyses_coo_analyses_status CHECK (((status)::text = ANY ((ARRAY['running'::character varying, 'succeeded'::character varying, 'failed'::character varying])::text[]))),
    CONSTRAINT ck_coo_analyses_coo_analyses_trigger CHECK (((trigger)::text = ANY ((ARRAY['periodic'::character varying, 'manual'::character varying])::text[])))
);

CREATE TABLE public.coo_findings (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    project_id uuid NOT NULL,
    analysis_id uuid NOT NULL,
    kind character varying(64) NOT NULL,
    severity character varying(16) NOT NULL,
    status character varying(16) NOT NULL,
    subject_type character varying(32) NOT NULL,
    subject_id character varying(128) NOT NULL,
    task_id uuid,
    run_id uuid,
    metric_key character varying(64),
    observed_value double precision,
    baseline_value double precision,
    threshold double precision,
    evidence jsonb NOT NULL,
    tentative boolean NOT NULL,
    detected_at timestamp with time zone DEFAULT now() NOT NULL,
    dimension character varying(128),
    CONSTRAINT ck_coo_findings_coo_findings_kind CHECK (((kind)::text = ANY ((ARRAY['stuck'::character varying, 'cycle_time_outlier'::character varying, 'rework_spike'::character varying, 'human_wait_overrun'::character varying, 'cost_overrun'::character varying, 'failure_cluster'::character varying, 'imp_triage_stalled'::character varying])::text[]))),
    CONSTRAINT ck_coo_findings_coo_findings_severity CHECK (((severity)::text = ANY ((ARRAY['info'::character varying, 'warning'::character varying, 'critical'::character varying])::text[]))),
    CONSTRAINT ck_coo_findings_coo_findings_status CHECK (((status)::text = ANY ((ARRAY['open'::character varying, 'converted'::character varying, 'dismissed'::character varying])::text[]))),
    CONSTRAINT ck_coo_findings_coo_findings_subject_type CHECK (((subject_type)::text = ANY ((ARRAY['task'::character varying, 'run'::character varying, 'attempt'::character varying, 'question'::character varying, 'approval'::character varying, 'node_type'::character varying, 'role'::character varying, 'node'::character varying, 'model'::character varying, 'project'::character varying, 'imp'::character varying])::text[])))
);

CREATE TABLE public.coo_metric_buckets (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    project_id uuid NOT NULL,
    bucket_start timestamp with time zone NOT NULL,
    metric_key character varying(64) NOT NULL,
    dimension character varying(128) NOT NULL,
    count integer NOT NULL,
    sum_value double precision NOT NULL,
    histogram jsonb NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE public.coo_observations (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    project_id uuid NOT NULL,
    event_seq bigint NOT NULL,
    event_txid bigint DEFAULT '0'::bigint NOT NULL,
    occurred_at timestamp with time zone NOT NULL,
    kind character varying(32) NOT NULL,
    task_id uuid,
    run_id uuid,
    role_key character varying(64),
    node_key character varying(128),
    node_type character varying(32),
    model_id character varying(128),
    outcome character varying(32),
    error_code character varying(64),
    wait_kind character varying(32),
    active_duration_ms bigint,
    wall_duration_ms bigint,
    cost_usd double precision,
    tokens integer,
    CONSTRAINT ck_coo_observations_coo_observations_kind CHECK (((kind)::text = ANY ((ARRAY['node'::character varying, 'run'::character varying, 'run_cancelled'::character varying, 'human_wait'::character varying, 'usage'::character varying])::text[])))
);

CREATE TABLE public.event_idempotency (
    workspace_key uuid NOT NULL,
    idempotency_key character varying(255) NOT NULL,
    event_id uuid NOT NULL,
    event_seq bigint NOT NULL,
    retention_class character varying(16) NOT NULL,
    occurred_at timestamp with time zone NOT NULL
);

CREATE TABLE public.events (
    id uuid NOT NULL,
    seq bigint NOT NULL,
    txid xid8 DEFAULT pg_current_xact_id() NOT NULL,
    occurred_at timestamp with time zone DEFAULT now() NOT NULL,
    workspace_id uuid,
    project_id uuid,
    task_id uuid,
    actor_type character varying(16) NOT NULL,
    actor_id character varying(128),
    type character varying(128) NOT NULL,
    schema_version integer DEFAULT 1 NOT NULL,
    correlation_id character varying(64) NOT NULL,
    idempotency_key character varying(255) NOT NULL,
    retention_class character varying(16) DEFAULT 'default'::character varying NOT NULL,
    payload jsonb DEFAULT '{}'::jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_events_events_actor_type CHECK (((actor_type)::text = ANY ((ARRAY['user'::character varying, 'agent'::character varying, 'system'::character varying])::text[]))),
    CONSTRAINT ck_events_events_retention_class CHECK (((retention_class)::text = ANY ((ARRAY['default'::character varying, 'audit'::character varying, 'metrics'::character varying])::text[])))
)
PARTITION BY LIST (retention_class);

CREATE TABLE public.events_audit (
    id uuid NOT NULL,
    seq bigint NOT NULL,
    txid xid8 DEFAULT pg_current_xact_id() NOT NULL,
    occurred_at timestamp with time zone DEFAULT now() NOT NULL,
    workspace_id uuid,
    project_id uuid,
    task_id uuid,
    actor_type character varying(16) NOT NULL,
    actor_id character varying(128),
    type character varying(128) NOT NULL,
    schema_version integer DEFAULT 1 NOT NULL,
    correlation_id character varying(64) NOT NULL,
    idempotency_key character varying(255) NOT NULL,
    retention_class character varying(16) DEFAULT 'default'::character varying NOT NULL,
    payload jsonb DEFAULT '{}'::jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_events_events_actor_type CHECK (((actor_type)::text = ANY ((ARRAY['user'::character varying, 'agent'::character varying, 'system'::character varying])::text[]))),
    CONSTRAINT ck_events_events_retention_class CHECK (((retention_class)::text = ANY ((ARRAY['default'::character varying, 'audit'::character varying, 'metrics'::character varying])::text[])))
)
PARTITION BY RANGE (occurred_at);

CREATE TABLE public.events_default (
    id uuid NOT NULL,
    seq bigint NOT NULL,
    txid xid8 DEFAULT pg_current_xact_id() NOT NULL,
    occurred_at timestamp with time zone DEFAULT now() NOT NULL,
    workspace_id uuid,
    project_id uuid,
    task_id uuid,
    actor_type character varying(16) NOT NULL,
    actor_id character varying(128),
    type character varying(128) NOT NULL,
    schema_version integer DEFAULT 1 NOT NULL,
    correlation_id character varying(64) NOT NULL,
    idempotency_key character varying(255) NOT NULL,
    retention_class character varying(16) DEFAULT 'default'::character varying NOT NULL,
    payload jsonb DEFAULT '{}'::jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_events_events_actor_type CHECK (((actor_type)::text = ANY ((ARRAY['user'::character varying, 'agent'::character varying, 'system'::character varying])::text[]))),
    CONSTRAINT ck_events_events_retention_class CHECK (((retention_class)::text = ANY ((ARRAY['default'::character varying, 'audit'::character varying, 'metrics'::character varying])::text[])))
)
PARTITION BY RANGE (occurred_at);

CREATE TABLE public.events_metrics (
    id uuid NOT NULL,
    seq bigint NOT NULL,
    txid xid8 DEFAULT pg_current_xact_id() NOT NULL,
    occurred_at timestamp with time zone DEFAULT now() NOT NULL,
    workspace_id uuid,
    project_id uuid,
    task_id uuid,
    actor_type character varying(16) NOT NULL,
    actor_id character varying(128),
    type character varying(128) NOT NULL,
    schema_version integer DEFAULT 1 NOT NULL,
    correlation_id character varying(64) NOT NULL,
    idempotency_key character varying(255) NOT NULL,
    retention_class character varying(16) DEFAULT 'default'::character varying NOT NULL,
    payload jsonb DEFAULT '{}'::jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_events_events_actor_type CHECK (((actor_type)::text = ANY ((ARRAY['user'::character varying, 'agent'::character varying, 'system'::character varying])::text[]))),
    CONSTRAINT ck_events_events_retention_class CHECK (((retention_class)::text = ANY ((ARRAY['default'::character varying, 'audit'::character varying, 'metrics'::character varying])::text[])))
)
PARTITION BY RANGE (occurred_at);

ALTER TABLE public.events ALTER COLUMN seq ADD GENERATED BY DEFAULT AS IDENTITY (
    SEQUENCE NAME public.events_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE public.execution_runs (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    project_id uuid NOT NULL,
    task_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    version_id uuid NOT NULL,
    playbook_slug character varying(64),
    status character varying(16) DEFAULT 'running'::character varying NOT NULL,
    current_node_key character varying(64),
    current_execution_id uuid,
    waiting_nodes_count integer DEFAULT 0 NOT NULL,
    iterations integer DEFAULT 0 NOT NULL,
    rework_count integer DEFAULT 0 NOT NULL,
    spent_cost_usd numeric(14,6) DEFAULT '0'::numeric NOT NULL,
    spent_tokens bigint DEFAULT '0'::bigint NOT NULL,
    limits jsonb DEFAULT '{}'::jsonb NOT NULL,
    error_code character varying(64),
    started_at timestamp with time zone DEFAULT now() NOT NULL,
    finished_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_execution_runs_execution_runs_iterations CHECK ((iterations >= 0)),
    CONSTRAINT ck_execution_runs_execution_runs_rework_count CHECK ((rework_count >= 0)),
    CONSTRAINT ck_execution_runs_execution_runs_spent_cost_usd CHECK ((spent_cost_usd >= (0)::numeric)),
    CONSTRAINT ck_execution_runs_execution_runs_spent_tokens CHECK ((spent_tokens >= 0)),
    CONSTRAINT ck_execution_runs_execution_runs_status CHECK (((status)::text = ANY ((ARRAY['running'::character varying, 'waiting_human'::character varying, 'completed'::character varying, 'failed'::character varying, 'cancelled'::character varying])::text[]))),
    CONSTRAINT ck_execution_runs_execution_runs_waiting_nodes_count CHECK ((waiting_nodes_count >= 0))
);

CREATE TABLE public.improvements (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    project_id uuid NOT NULL,
    title character varying(500) NOT NULL,
    summary text NOT NULL,
    problem text NOT NULL,
    status character varying(16) NOT NULL,
    severity character varying(16) NOT NULL,
    finding_ids jsonb NOT NULL,
    evidence jsonb NOT NULL,
    task_id uuid,
    result_task_id uuid,
    created_by_session_id uuid,
    created_by_user_id uuid,
    decided_by uuid,
    decided_at timestamp with time zone,
    decision_comment text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    category character varying(32),
    proposed_change text,
    dedup_key character varying(255),
    cooldown_until timestamp with time zone,
    metric_snapshot_before jsonb,
    metric_snapshot_after jsonb,
    impact_status character varying(32),
    impact_checked_at timestamp with time zone,
    CONSTRAINT ck_improvements_improvements_category CHECK (((category IS NULL) OR ((category)::text = ANY ((ARRAY['prompt'::character varying, 'playbook'::character varying, 'model'::character varying, 'environment'::character varying, 'policy'::character varying, 'process'::character varying])::text[])))),
    CONSTRAINT ck_improvements_improvements_impact_status CHECK (((impact_status IS NULL) OR ((impact_status)::text = ANY ((ARRAY['pending'::character varying, 'improved'::character varying, 'no_change'::character varying, 'regressed'::character varying, 'insufficient_data'::character varying])::text[])))),
    CONSTRAINT ck_improvements_improvements_severity CHECK (((severity)::text = ANY ((ARRAY['info'::character varying, 'warning'::character varying, 'critical'::character varying])::text[]))),
    CONSTRAINT ck_improvements_improvements_status CHECK (((status)::text = ANY ((ARRAY['proposed'::character varying, 'accepted'::character varying, 'rejected'::character varying, 'converted'::character varying])::text[])))
);

CREATE TABLE public.invites (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    role character varying(16) NOT NULL,
    token_hash character varying(64) NOT NULL,
    created_by uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    used_at timestamp with time zone,
    used_by uuid,
    revoked_at timestamp with time zone,
    CONSTRAINT ck_invites_invites_role CHECK (((role)::text = ANY ((ARRAY['owner'::character varying, 'admin'::character varying, 'member'::character varying, 'viewer'::character varying])::text[])))
);

CREATE TABLE public.jobs (
    id uuid NOT NULL,
    queue character varying(64) DEFAULT 'default'::character varying NOT NULL,
    type character varying(128) NOT NULL,
    payload jsonb DEFAULT '{}'::jsonb NOT NULL,
    status character varying(32) DEFAULT 'queued'::character varying NOT NULL,
    attempts integer DEFAULT 0 NOT NULL,
    max_attempts integer DEFAULT 3 NOT NULL,
    available_at timestamp with time zone DEFAULT now() NOT NULL,
    lease_owner character varying(128),
    lease_expires_at timestamp with time zone,
    last_error text,
    correlation_id character varying(64),
    workspace_id uuid,
    traceparent character varying(255),
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    finished_at timestamp with time zone,
    CONSTRAINT ck_jobs_jobs_status CHECK (((status)::text = ANY ((ARRAY['queued'::character varying, 'running'::character varying, 'done'::character varying, 'failed'::character varying, 'dead_letter'::character varying])::text[])))
);

CREATE TABLE public.login_attempts (
    id uuid NOT NULL,
    username character varying(64) NOT NULL,
    source character varying(64) NOT NULL,
    succeeded boolean DEFAULT false NOT NULL,
    attempted_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE public.mcp_servers (
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    name character varying(128) NOT NULL,
    transport character varying(16) NOT NULL,
    url character varying(1024),
    command character varying(512),
    args jsonb NOT NULL,
    encrypted_headers text,
    encrypted_env text,
    header_names jsonb NOT NULL,
    env_names jsonb NOT NULL,
    enabled boolean NOT NULL,
    requires_approval boolean NOT NULL,
    timeout_seconds integer NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    image character varying(256),
    network_mode character varying(32) DEFAULT 'none'::character varying NOT NULL,
    allowed_domains jsonb DEFAULT '[]'::jsonb NOT NULL,
    discovered_tools jsonb DEFAULT '[]'::jsonb NOT NULL,
    CONSTRAINT ck_mcp_servers_mcp_servers_network_mode CHECK (((network_mode)::text = ANY ((ARRAY['none'::character varying, 'egress_proxy'::character varying])::text[]))),
    CONSTRAINT ck_mcp_servers_mcp_servers_transport CHECK (((transport)::text = ANY ((ARRAY['http'::character varying, 'stdio'::character varying])::text[])))
);

CREATE TABLE public.memberships (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    user_id uuid NOT NULL,
    role character varying(16) NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_memberships_memberships_role CHECK (((role)::text = ANY ((ARRAY['owner'::character varying, 'admin'::character varying, 'member'::character varying, 'viewer'::character varying])::text[])))
);

CREATE TABLE public.model_assignment_targets (
    assignment_id uuid NOT NULL,
    "position" integer NOT NULL,
    model_id uuid NOT NULL,
    CONSTRAINT ck_model_assignment_targets_model_assignment_targets_position CHECK ((("position" >= 1) AND ("position" <= 5)))
);

CREATE TABLE public.model_assignments (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    project_id uuid,
    scope character varying(16) NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    role_key character varying(32),
    CONSTRAINT ck_model_assignments_model_assignments_scope CHECK ((((scope)::text = ANY ((ARRAY['workspace'::character varying, 'project'::character varying, 'role'::character varying])::text[])) AND ((project_id IS NULL) = ((scope)::text = 'workspace'::text)) AND ((role_key IS NOT NULL) = ((scope)::text = 'role'::text))))
);

CREATE TABLE public.model_providers (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    name character varying(128) NOT NULL,
    type character varying(32) NOT NULL,
    base_url character varying(512) NOT NULL,
    encrypted_key text NOT NULL,
    key_mask character varying(32) NOT NULL,
    enabled boolean NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    extra_headers jsonb DEFAULT '{}'::jsonb NOT NULL,
    encrypted_proxy_url text,
    proxy_url_mask character varying(512),
    CONSTRAINT ck_model_providers_model_providers_type CHECK (((type)::text = ANY ((ARRAY['openai_compatible'::character varying, 'anthropic'::character varying])::text[])))
);

CREATE TABLE public.node_attempts (
    id uuid NOT NULL,
    run_id uuid NOT NULL,
    task_id uuid NOT NULL,
    step_id uuid,
    node_key character varying(64) NOT NULL,
    node_type character varying(32) NOT NULL,
    role_key character varying(32),
    attempt integer NOT NULL,
    status character varying(16) DEFAULT 'queued'::character varying NOT NULL,
    outcome character varying(16),
    input_payload jsonb NOT NULL,
    output_payload jsonb,
    error_code character varying(64),
    session_id uuid,
    turn_id uuid,
    lease_owner character varying(128),
    lease_expires_at timestamp with time zone,
    heartbeat_at timestamp with time zone,
    deadline_at timestamp with time zone,
    started_at timestamp with time zone,
    finished_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_node_attempts_node_attempts_attempt CHECK ((attempt >= 1)),
    CONSTRAINT ck_node_attempts_node_attempts_node_type CHECK (((node_type)::text = ANY ((ARRAY['agent'::character varying, 'human_approval'::character varying, 'gate'::character varying, 'question'::character varying])::text[]))),
    CONSTRAINT ck_node_attempts_node_attempts_outcome CHECK (((outcome IS NULL) OR ((outcome)::text = ANY ((ARRAY['success'::character varying, 'rework'::character varying, 'failure'::character varying, 'human_reject'::character varying])::text[])))),
    CONSTRAINT ck_node_attempts_node_attempts_status CHECK (((status)::text = ANY ((ARRAY['queued'::character varying, 'running'::character varying, 'waiting_human'::character varying, 'succeeded'::character varying, 'failed'::character varying, 'cancelled'::character varying])::text[])))
);

CREATE TABLE public.node_executions (
    id uuid NOT NULL,
    run_id uuid NOT NULL,
    task_id uuid NOT NULL,
    plan_version_id uuid,
    node_key character varying(64) NOT NULL,
    node_type character varying(32) NOT NULL,
    role_key character varying(32),
    from_role character varying(32),
    source character varying(8) DEFAULT 'agent'::character varying NOT NULL,
    visit_seq integer DEFAULT 1 NOT NULL,
    retry_seq integer DEFAULT 0 NOT NULL,
    attempt integer DEFAULT 1 NOT NULL,
    fanout_group_id uuid,
    parent_execution_id uuid,
    git_branch character varying(256),
    head_commit_sha character varying(64),
    status character varying(16) DEFAULT 'queued'::character varying NOT NULL,
    outcome character varying(16),
    input_payload jsonb DEFAULT '{}'::jsonb NOT NULL,
    output_payload jsonb,
    error_code character varying(64),
    session_id uuid,
    turn_id uuid,
    lease_owner character varying(128),
    lease_expires_at timestamp with time zone,
    heartbeat_at timestamp with time zone,
    deadline_at timestamp with time zone,
    started_at timestamp with time zone,
    finished_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_node_executions_node_executions_attempt CHECK ((attempt >= 1)),
    CONSTRAINT ck_node_executions_node_executions_node_type CHECK (((node_type)::text = ANY ((ARRAY['agent'::character varying, 'human_approval'::character varying, 'gate'::character varying, 'command_gate'::character varying, 'question'::character varying, 'parallel_fanout'::character varying, 'join'::character varying, 'merge'::character varying])::text[]))),
    CONSTRAINT ck_node_executions_node_executions_outcome CHECK (((outcome IS NULL) OR ((outcome)::text = ANY ((ARRAY['success'::character varying, 'rework'::character varying, 'failure'::character varying, 'human_reject'::character varying, 'conflict'::character varying])::text[])))),
    CONSTRAINT ck_node_executions_node_executions_retry_seq CHECK ((retry_seq >= 0)),
    CONSTRAINT ck_node_executions_node_executions_source CHECK (((source)::text = ANY ((ARRAY['agent'::character varying, 'human'::character varying])::text[]))),
    CONSTRAINT ck_node_executions_node_executions_status CHECK (((status)::text = ANY ((ARRAY['queued'::character varying, 'running'::character varying, 'waiting_human'::character varying, 'succeeded'::character varying, 'failed'::character varying, 'cancelled'::character varying])::text[]))),
    CONSTRAINT ck_node_executions_node_executions_visit_seq CHECK ((visit_seq >= 1))
);

CREATE TABLE public.node_steering_notes (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    task_id uuid NOT NULL,
    run_id uuid NOT NULL,
    node_execution_id uuid NOT NULL,
    turn_id uuid,
    author_id uuid,
    content text NOT NULL,
    delivered_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE public.notifications (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    user_id uuid NOT NULL,
    kind character varying(32) NOT NULL,
    task_id uuid,
    question_id uuid,
    approval_id uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    read_at timestamp with time zone,
    imp_id uuid,
    CONSTRAINT ck_notifications_notifications_kind CHECK (((kind)::text = ANY ((ARRAY['question_asked'::character varying, 'acceptance_requested'::character varying, 'approval_requested'::character varying, 'task_blocked'::character varying, 'task_done'::character varying, 'imp_proposed'::character varying])::text[])))
);

CREATE TABLE public.ops_backup_runs (
    id uuid NOT NULL,
    kind character varying(32) NOT NULL,
    status character varying(32) NOT NULL,
    started_at timestamp with time zone NOT NULL,
    finished_at timestamp with time zone NOT NULL,
    duration_seconds double precision DEFAULT '0'::double precision NOT NULL,
    manifest_sha256 character varying(64),
    detail text,
    CONSTRAINT ck_ops_backup_runs_ck_ops_backup_runs_ops_backup_runs_kind CHECK (((kind)::text = ANY ((ARRAY['backup'::character varying, 'restore_check'::character varying])::text[]))),
    CONSTRAINT ck_ops_backup_runs_ck_ops_backup_runs_ops_backup_runs_status CHECK (((status)::text = ANY ((ARRAY['succeeded'::character varying, 'failed'::character varying])::text[])))
);

CREATE TABLE public.periodic_schedules (
    job_type character varying(128) NOT NULL,
    queue character varying(64) DEFAULT 'default'::character varying NOT NULL,
    interval_seconds integer NOT NULL,
    next_run_at timestamp with time zone DEFAULT now() NOT NULL,
    singleton boolean DEFAULT true NOT NULL,
    last_job_id uuid,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE public.personal_access_tokens (
    id uuid NOT NULL,
    user_id uuid NOT NULL,
    name character varying(128) NOT NULL,
    token_hash character varying(64) NOT NULL,
    scopes character varying(64)[] DEFAULT '{}'::character varying[] NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    expires_at timestamp with time zone,
    revoked_at timestamp with time zone,
    last_used_at timestamp with time zone
)
WITH (fillfactor='80');

CREATE TABLE public.playbook_templates (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    project_id uuid,
    slug character varying(64) NOT NULL,
    name character varying(128) NOT NULL,
    description text DEFAULT ''::text NOT NULL,
    definition jsonb NOT NULL,
    is_builtin boolean DEFAULT false NOT NULL,
    enabled boolean DEFAULT true NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE public.project_environments (
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    base_image character varying(256) DEFAULT 'alpine:3.20'::character varying NOT NULL,
    dockerfile_path character varying(512),
    build_context character varying(512),
    setup_commands jsonb DEFAULT '[]'::jsonb NOT NULL,
    cache_paths jsonb DEFAULT '[]'::jsonb NOT NULL,
    sidecars jsonb DEFAULT '[]'::jsonb NOT NULL,
    cpu_limit character varying(16) DEFAULT '1.0'::character varying NOT NULL,
    memory_mb integer DEFAULT 1024 NOT NULL,
    disk_quota_mb integer DEFAULT 4096 NOT NULL,
    pids_limit integer DEFAULT 256 NOT NULL,
    allowed_domains jsonb DEFAULT '[]'::jsonb NOT NULL,
    built_image_tag character varying(256),
    built_commit_sha character varying(64),
    build_status character varying(32) DEFAULT 'idle'::character varying NOT NULL,
    build_log text,
    approved_by uuid,
    approved_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_project_environments_ck_project_environments_project_a325 CHECK (((build_status)::text = ANY ((ARRAY['idle'::character varying, 'building'::character varying, 'ready'::character varying, 'failed'::character varying])::text[])))
);

CREATE TABLE public.project_members (
    project_id uuid NOT NULL,
    user_id uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE public.project_repositories (
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    provider character varying(32) DEFAULT 'github'::character varying NOT NULL,
    url character varying(1024) NOT NULL,
    default_branch character varying(256) NOT NULL,
    encrypted_token text,
    token_mask character varying(32),
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    api_base_url character varying(512),
    webhook_secret_encrypted text,
    webhook_secret_mask character varying(32)
);

CREATE TABLE public.project_skills (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    project_id uuid,
    slug character varying(64) NOT NULL,
    name character varying(128) NOT NULL,
    description text DEFAULT ''::text NOT NULL,
    content text NOT NULL,
    enabled boolean DEFAULT true NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE public.project_tool_policies (
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    tool_name character varying(128) NOT NULL,
    mode character varying(32) NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    command_rules jsonb,
    CONSTRAINT ck_project_tool_policies_project_tool_policies_mode CHECK (((mode)::text = ANY ((ARRAY['disabled'::character varying, 'allowed'::character varying, 'approval_required'::character varying])::text[])))
);

CREATE TABLE public.projection_checkpoints (
    name character varying(128) NOT NULL,
    last_seq bigint DEFAULT '0'::bigint NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    last_txid xid8 DEFAULT '0'::xid8 NOT NULL
);

CREATE TABLE public.projection_snapshots (
    name character varying(128) NOT NULL,
    base_seq bigint NOT NULL,
    state jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    base_txid xid8 DEFAULT '0'::xid8 NOT NULL
);

CREATE TABLE public.projects (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    name character varying(128) NOT NULL,
    visibility character varying(16) DEFAULT 'workspace'::character varying NOT NULL,
    created_by uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    allow_member_acceptance boolean DEFAULT false NOT NULL,
    CONSTRAINT ck_projects_projects_visibility CHECK (((visibility)::text = ANY ((ARRAY['workspace'::character varying, 'restricted'::character varying])::text[])))
);

CREATE TABLE public.provider_models (
    id uuid NOT NULL,
    provider_id uuid NOT NULL,
    model_id character varying(128) NOT NULL,
    display_name character varying(128) NOT NULL,
    supports_streaming boolean NOT NULL,
    supports_tools boolean NOT NULL,
    supports_images boolean NOT NULL,
    supports_prompt_caching boolean NOT NULL,
    context_window integer NOT NULL,
    max_output_tokens integer NOT NULL,
    input_price_per_million numeric(14,6),
    output_price_per_million numeric(14,6),
    cached_price_per_million numeric(14,6),
    currency character varying(3) NOT NULL,
    enabled boolean NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    supports_extended_thinking boolean DEFAULT false NOT NULL,
    supports_stream_options boolean DEFAULT true NOT NULL,
    supports_temperature boolean DEFAULT true NOT NULL,
    max_tokens_param character varying(32) DEFAULT 'max_tokens'::character varying NOT NULL,
    cache_creation_price_per_million numeric(14,6),
    reasoning_price_per_million numeric(14,6),
    CONSTRAINT ck_provider_models_provider_models_context_window CHECK ((context_window > 0)),
    CONSTRAINT ck_provider_models_provider_models_currency CHECK (((currency)::text = 'USD'::text)),
    CONSTRAINT ck_provider_models_provider_models_max_output_tokens CHECK ((max_output_tokens > 0))
);

CREATE TABLE public.pull_requests (
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    session_id uuid,
    turn_id uuid,
    provider character varying(32) NOT NULL,
    repository character varying(512) NOT NULL,
    number integer,
    url character varying(1024),
    title character varying(512),
    head_branch character varying(256) NOT NULL,
    base_branch character varying(256) NOT NULL,
    status character varying(32) NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    task_id uuid,
    ci_status character varying(32),
    review_summary jsonb,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE public.questions (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    project_id uuid NOT NULL,
    task_id uuid NOT NULL,
    step_id uuid,
    session_id uuid,
    turn_id uuid,
    question text NOT NULL,
    context text,
    status character varying(16) DEFAULT 'pending'::character varying NOT NULL,
    answer text,
    answered_by uuid,
    asked_at timestamp with time zone DEFAULT now() NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    answered_at timestamp with time zone,
    node_execution_id uuid,
    CONSTRAINT ck_questions_questions_status CHECK (((status)::text = ANY ((ARRAY['pending'::character varying, 'answered'::character varying, 'expired'::character varying, 'cancelled'::character varying])::text[])))
);

CREATE TABLE public.sandbox_runs (
    id uuid NOT NULL,
    session_id uuid NOT NULL,
    turn_id uuid NOT NULL,
    status character varying(16) DEFAULT 'creating'::character varying NOT NULL,
    image character varying(256) NOT NULL,
    container_name character varying(128),
    workspace_path character varying(1024) NOT NULL,
    branch character varying(256),
    base_commit character varying(64),
    reason character varying(64),
    started_at timestamp with time zone,
    finished_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    docker_mode character varying(32) DEFAULT 'unknown'::character varying NOT NULL,
    network_mode character varying(32) DEFAULT 'none'::character varying NOT NULL,
    mount_mode character varying(32) DEFAULT 'volume'::character varying NOT NULL,
    workspace_cleaned_at timestamp with time zone,
    CONSTRAINT ck_sandbox_runs_sandbox_runs_status CHECK (((status)::text = ANY ((ARRAY['creating'::character varying, 'running'::character varying, 'stopping'::character varying, 'stopped'::character varying, 'failed'::character varying])::text[])))
);

CREATE TABLE public.sessions (
    id uuid NOT NULL,
    user_id uuid NOT NULL,
    token_hash character varying(64) NOT NULL,
    csrf_token character varying(64) NOT NULL,
    ip_address character varying(64),
    user_agent text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    last_seen_at timestamp with time zone DEFAULT now() NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    revoked_at timestamp with time zone
);

CREATE TABLE public.task_comments (
    id uuid NOT NULL,
    task_id uuid NOT NULL,
    author_id uuid,
    content text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE public.task_steps (
    id uuid NOT NULL,
    task_id uuid NOT NULL,
    seq integer NOT NULL,
    role_key character varying(32) NOT NULL,
    status character varying(16) DEFAULT 'queued'::character varying NOT NULL,
    session_id uuid,
    turn_id uuid,
    from_role character varying(32),
    source character varying(8) DEFAULT 'agent'::character varying NOT NULL,
    input_payload jsonb NOT NULL,
    error_code character varying(64),
    started_at timestamp with time zone,
    finished_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    attempt_id uuid,
    CONSTRAINT ck_task_steps_task_steps_source CHECK (((source)::text = ANY ((ARRAY['agent'::character varying, 'human'::character varying])::text[]))),
    CONSTRAINT ck_task_steps_task_steps_status CHECK (((status)::text = ANY ((ARRAY['queued'::character varying, 'running'::character varying, 'waiting_human'::character varying, 'succeeded'::character varying, 'failed'::character varying, 'cancelled'::character varying])::text[])))
);

CREATE TABLE public.tasks (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    project_id uuid NOT NULL,
    title character varying(500) NOT NULL,
    description text DEFAULT ''::text NOT NULL,
    status character varying(32) DEFAULT 'new'::character varying NOT NULL,
    "current_role" character varying(32),
    created_by uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    imp_id uuid,
    git_branch character varying(256),
    head_commit_sha character varying(64),
    CONSTRAINT ck_tasks_tasks_status CHECK (((status)::text = ANY ((ARRAY['new'::character varying, 'in_progress'::character varying, 'blocked_on_human'::character varying, 'awaiting_acceptance'::character varying, 'blocked'::character varying, 'done'::character varying, 'cancelled'::character varying])::text[]))),
    CONSTRAINT ck_tasks_tasks_title CHECK ((length((title)::text) > 0))
);

CREATE TABLE public.users (
    id uuid NOT NULL,
    username character varying(64) NOT NULL,
    password_hash text NOT NULL,
    is_active boolean DEFAULT true NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    is_superadmin boolean DEFAULT false NOT NULL,
    CONSTRAINT ck_users_users_username_lowercase CHECK (((username)::text = lower((username)::text)))
);

CREATE TABLE public.workflow_plans (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    project_id uuid NOT NULL,
    task_id uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE public.workflow_runs (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    project_id uuid NOT NULL,
    task_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    version_id uuid NOT NULL,
    status character varying(16) DEFAULT 'running'::character varying NOT NULL,
    current_node_key character varying(64),
    current_attempt_id uuid,
    iterations integer DEFAULT 0 NOT NULL,
    rework_count integer DEFAULT 0 NOT NULL,
    spent_cost_usd numeric(14,6) DEFAULT '0'::numeric NOT NULL,
    spent_tokens bigint DEFAULT '0'::bigint NOT NULL,
    limits jsonb NOT NULL,
    error_code character varying(64),
    started_at timestamp with time zone DEFAULT now() NOT NULL,
    finished_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_workflow_runs_workflow_runs_iterations CHECK ((iterations >= 0)),
    CONSTRAINT ck_workflow_runs_workflow_runs_rework_count CHECK ((rework_count >= 0)),
    CONSTRAINT ck_workflow_runs_workflow_runs_spent_cost_usd CHECK ((spent_cost_usd >= (0)::numeric)),
    CONSTRAINT ck_workflow_runs_workflow_runs_spent_tokens CHECK ((spent_tokens >= 0)),
    CONSTRAINT ck_workflow_runs_workflow_runs_status CHECK (((status)::text = ANY ((ARRAY['running'::character varying, 'waiting_human'::character varying, 'completed'::character varying, 'failed'::character varying, 'cancelled'::character varying])::text[])))
);

CREATE TABLE public.workflow_versions (
    id uuid NOT NULL,
    plan_id uuid NOT NULL,
    version integer NOT NULL,
    status character varying(32) DEFAULT 'pending_approval'::character varying NOT NULL,
    definition jsonb NOT NULL,
    created_by_step_id uuid,
    created_by_user_id uuid,
    approval_id uuid,
    decided_by uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    decided_at timestamp with time zone,
    created_by_execution_id uuid,
    CONSTRAINT ck_workflow_versions_workflow_versions_status CHECK (((status)::text = ANY ((ARRAY['pending_approval'::character varying, 'active'::character varying, 'superseded'::character varying, 'rejected'::character varying, 'expired'::character varying])::text[]))),
    CONSTRAINT ck_workflow_versions_workflow_versions_version CHECK ((version >= 1))
);

CREATE TABLE public.workspace_activity (
    workspace_key character varying(64) NOT NULL,
    event_type character varying(128) NOT NULL,
    event_count bigint DEFAULT '0'::bigint NOT NULL,
    last_seq bigint DEFAULT '0'::bigint NOT NULL,
    last_occurred_at timestamp with time zone NOT NULL
);

CREATE TABLE public.workspaces (
    id uuid NOT NULL,
    name character varying(128) NOT NULL,
    slug character varying(64) NOT NULL,
    created_by uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

ALTER TABLE ONLY public.events ATTACH PARTITION public.events_audit FOR VALUES IN ('audit');

ALTER TABLE ONLY public.events ATTACH PARTITION public.events_default FOR VALUES IN ('default');

ALTER TABLE ONLY public.events ATTACH PARTITION public.events_metrics FOR VALUES IN ('metrics');

ALTER TABLE ONLY public.events
    ADD CONSTRAINT pk_events PRIMARY KEY (seq, retention_class, occurred_at);

ALTER TABLE ONLY public.events_audit
    ADD CONSTRAINT events_audit_pkey PRIMARY KEY (seq, retention_class, occurred_at);

ALTER TABLE ONLY public.events_default
    ADD CONSTRAINT events_default_pkey PRIMARY KEY (seq, retention_class, occurred_at);

ALTER TABLE ONLY public.events_metrics
    ADD CONSTRAINT events_metrics_pkey PRIMARY KEY (seq, retention_class, occurred_at);

ALTER TABLE ONLY public.agent_messages
    ADD CONSTRAINT pk_agent_messages PRIMARY KEY (id);

ALTER TABLE ONLY public.agent_profiles
    ADD CONSTRAINT pk_agent_profiles PRIMARY KEY (id);

ALTER TABLE ONLY public.agent_sessions
    ADD CONSTRAINT pk_agent_sessions PRIMARY KEY (id);

ALTER TABLE ONLY public.agent_stream_events
    ADD CONSTRAINT pk_agent_stream_events PRIMARY KEY (id);

ALTER TABLE ONLY public.agent_tool_calls
    ADD CONSTRAINT pk_agent_tool_calls PRIMARY KEY (id);

ALTER TABLE ONLY public.agent_turns
    ADD CONSTRAINT pk_agent_turns PRIMARY KEY (id);

ALTER TABLE ONLY public.agent_usage
    ADD CONSTRAINT pk_agent_usage PRIMARY KEY (id);

ALTER TABLE ONLY public.approvals
    ADD CONSTRAINT pk_approvals PRIMARY KEY (id);

ALTER TABLE ONLY public.artifact_revisions
    ADD CONSTRAINT pk_artifact_revisions PRIMARY KEY (id);

ALTER TABLE ONLY public.artifacts
    ADD CONSTRAINT pk_artifacts PRIMARY KEY (id);

ALTER TABLE ONLY public.coo_analyses
    ADD CONSTRAINT pk_coo_analyses PRIMARY KEY (id);

ALTER TABLE ONLY public.coo_findings
    ADD CONSTRAINT pk_coo_findings PRIMARY KEY (id);

ALTER TABLE ONLY public.coo_metric_buckets
    ADD CONSTRAINT pk_coo_metric_buckets PRIMARY KEY (id);

ALTER TABLE ONLY public.coo_observations
    ADD CONSTRAINT pk_coo_observations PRIMARY KEY (id);

ALTER TABLE ONLY public.event_idempotency
    ADD CONSTRAINT pk_event_idempotency PRIMARY KEY (workspace_key, idempotency_key);

ALTER TABLE ONLY public.execution_runs
    ADD CONSTRAINT pk_execution_runs PRIMARY KEY (id);

ALTER TABLE ONLY public.improvements
    ADD CONSTRAINT pk_improvements PRIMARY KEY (id);

ALTER TABLE ONLY public.invites
    ADD CONSTRAINT pk_invites PRIMARY KEY (id);

ALTER TABLE ONLY public.jobs
    ADD CONSTRAINT pk_jobs PRIMARY KEY (id);

ALTER TABLE ONLY public.login_attempts
    ADD CONSTRAINT pk_login_attempts PRIMARY KEY (id);

ALTER TABLE ONLY public.mcp_servers
    ADD CONSTRAINT pk_mcp_servers PRIMARY KEY (id);

ALTER TABLE ONLY public.memberships
    ADD CONSTRAINT pk_memberships PRIMARY KEY (id);

ALTER TABLE ONLY public.model_assignment_targets
    ADD CONSTRAINT pk_model_assignment_targets PRIMARY KEY (assignment_id, "position");

ALTER TABLE ONLY public.model_assignments
    ADD CONSTRAINT pk_model_assignments PRIMARY KEY (id);

ALTER TABLE ONLY public.model_providers
    ADD CONSTRAINT pk_model_providers PRIMARY KEY (id);

ALTER TABLE ONLY public.node_attempts
    ADD CONSTRAINT pk_node_attempts PRIMARY KEY (id);

ALTER TABLE ONLY public.node_executions
    ADD CONSTRAINT pk_node_executions PRIMARY KEY (id);

ALTER TABLE ONLY public.node_steering_notes
    ADD CONSTRAINT pk_node_steering_notes PRIMARY KEY (id);

ALTER TABLE ONLY public.notifications
    ADD CONSTRAINT pk_notifications PRIMARY KEY (id);

ALTER TABLE ONLY public.ops_backup_runs
    ADD CONSTRAINT pk_ops_backup_runs PRIMARY KEY (id);

ALTER TABLE ONLY public.periodic_schedules
    ADD CONSTRAINT pk_periodic_schedules PRIMARY KEY (job_type);

ALTER TABLE ONLY public.personal_access_tokens
    ADD CONSTRAINT pk_personal_access_tokens PRIMARY KEY (id);

ALTER TABLE ONLY public.playbook_templates
    ADD CONSTRAINT pk_playbook_templates PRIMARY KEY (id);

ALTER TABLE ONLY public.project_environments
    ADD CONSTRAINT pk_project_environments PRIMARY KEY (id);

ALTER TABLE ONLY public.project_members
    ADD CONSTRAINT pk_project_members PRIMARY KEY (project_id, user_id);

ALTER TABLE ONLY public.project_repositories
    ADD CONSTRAINT pk_project_repositories PRIMARY KEY (id);

ALTER TABLE ONLY public.project_skills
    ADD CONSTRAINT pk_project_skills PRIMARY KEY (id);

ALTER TABLE ONLY public.project_tool_policies
    ADD CONSTRAINT pk_project_tool_policies PRIMARY KEY (id);

ALTER TABLE ONLY public.projection_checkpoints
    ADD CONSTRAINT pk_projection_checkpoints PRIMARY KEY (name);

ALTER TABLE ONLY public.projection_snapshots
    ADD CONSTRAINT pk_projection_snapshots PRIMARY KEY (name);

ALTER TABLE ONLY public.projects
    ADD CONSTRAINT pk_projects PRIMARY KEY (id);

ALTER TABLE ONLY public.provider_models
    ADD CONSTRAINT pk_provider_models PRIMARY KEY (id);

ALTER TABLE ONLY public.pull_requests
    ADD CONSTRAINT pk_pull_requests PRIMARY KEY (id);

ALTER TABLE ONLY public.questions
    ADD CONSTRAINT pk_questions PRIMARY KEY (id);

ALTER TABLE ONLY public.sandbox_runs
    ADD CONSTRAINT pk_sandbox_runs PRIMARY KEY (id);

ALTER TABLE ONLY public.sessions
    ADD CONSTRAINT pk_sessions PRIMARY KEY (id);

ALTER TABLE ONLY public.task_comments
    ADD CONSTRAINT pk_task_comments PRIMARY KEY (id);

ALTER TABLE ONLY public.task_steps
    ADD CONSTRAINT pk_task_steps PRIMARY KEY (id);

ALTER TABLE ONLY public.tasks
    ADD CONSTRAINT pk_tasks PRIMARY KEY (id);

ALTER TABLE ONLY public.users
    ADD CONSTRAINT pk_users PRIMARY KEY (id);

ALTER TABLE ONLY public.workflow_plans
    ADD CONSTRAINT pk_workflow_plans PRIMARY KEY (id);

ALTER TABLE ONLY public.workflow_runs
    ADD CONSTRAINT pk_workflow_runs PRIMARY KEY (id);

ALTER TABLE ONLY public.workflow_versions
    ADD CONSTRAINT pk_workflow_versions PRIMARY KEY (id);

ALTER TABLE ONLY public.workspace_activity
    ADD CONSTRAINT pk_workspace_activity PRIMARY KEY (workspace_key, event_type);

ALTER TABLE ONLY public.workspaces
    ADD CONSTRAINT pk_workspaces PRIMARY KEY (id);

ALTER TABLE ONLY public.agent_messages
    ADD CONSTRAINT uq_agent_messages_session_id UNIQUE (session_id, seq);

ALTER TABLE ONLY public.agent_stream_events
    ADD CONSTRAINT uq_agent_stream_events_session_id UNIQUE (session_id, seq);

ALTER TABLE ONLY public.agent_tool_calls
    ADD CONSTRAINT uq_agent_tool_calls_session_id UNIQUE (session_id, seq);

ALTER TABLE ONLY public.artifact_revisions
    ADD CONSTRAINT uq_artifact_revisions_artifact_version UNIQUE (artifact_id, version);

ALTER TABLE ONLY public.coo_analyses
    ADD CONSTRAINT uq_coo_analyses_project_window UNIQUE (project_id, window_start, window_end);

ALTER TABLE ONLY public.coo_metric_buckets
    ADD CONSTRAINT uq_coo_metric_buckets_key UNIQUE (workspace_id, project_id, bucket_start, metric_key, dimension);

ALTER TABLE ONLY public.coo_observations
    ADD CONSTRAINT uq_coo_observations_event_kind UNIQUE (event_seq, kind);

ALTER TABLE ONLY public.invites
    ADD CONSTRAINT uq_invites_token_hash UNIQUE (token_hash);

ALTER TABLE ONLY public.mcp_servers
    ADD CONSTRAINT uq_mcp_servers_project_id UNIQUE (project_id, name);

ALTER TABLE ONLY public.memberships
    ADD CONSTRAINT uq_memberships_workspace_id UNIQUE (workspace_id, user_id);

ALTER TABLE ONLY public.model_assignment_targets
    ADD CONSTRAINT uq_model_assignment_targets_assignment_id UNIQUE (assignment_id, model_id);

ALTER TABLE ONLY public.model_providers
    ADD CONSTRAINT uq_model_providers_workspace_id UNIQUE (workspace_id, name);

ALTER TABLE ONLY public.node_attempts
    ADD CONSTRAINT uq_node_attempts_run_id UNIQUE (run_id, node_key, attempt);

ALTER TABLE ONLY public.node_executions
    ADD CONSTRAINT uq_node_executions_run_node_visit_retry UNIQUE (run_id, node_key, visit_seq, retry_seq);

ALTER TABLE ONLY public.personal_access_tokens
    ADD CONSTRAINT uq_personal_access_tokens_token_hash UNIQUE (token_hash);

ALTER TABLE ONLY public.project_environments
    ADD CONSTRAINT uq_project_environments_project_id UNIQUE (project_id);

ALTER TABLE ONLY public.project_repositories
    ADD CONSTRAINT uq_project_repositories_project_id UNIQUE (project_id);

ALTER TABLE ONLY public.project_tool_policies
    ADD CONSTRAINT uq_project_tool_policies_project_id UNIQUE (project_id, tool_name);

ALTER TABLE ONLY public.projects
    ADD CONSTRAINT uq_projects_workspace_id UNIQUE (workspace_id, name);

ALTER TABLE ONLY public.provider_models
    ADD CONSTRAINT uq_provider_models_provider_id UNIQUE (provider_id, model_id);

ALTER TABLE ONLY public.sessions
    ADD CONSTRAINT uq_sessions_token_hash UNIQUE (token_hash);

ALTER TABLE ONLY public.task_steps
    ADD CONSTRAINT uq_task_steps_task_id UNIQUE (task_id, seq);

ALTER TABLE ONLY public.users
    ADD CONSTRAINT uq_users_username UNIQUE (username);

ALTER TABLE ONLY public.workflow_plans
    ADD CONSTRAINT uq_workflow_plans_task_id UNIQUE (task_id);

ALTER TABLE ONLY public.workflow_versions
    ADD CONSTRAINT uq_workflow_versions_plan_id UNIQUE (plan_id, version);

ALTER TABLE ONLY public.workspaces
    ADD CONSTRAINT uq_workspaces_slug UNIQUE (slug);

CREATE INDEX ix_events_correlation_id ON ONLY public.events USING btree (correlation_id);

CREATE INDEX events_audit_correlation_id_idx ON ONLY public.events_audit USING btree (correlation_id);

CREATE INDEX ix_events_id ON ONLY public.events USING btree (id);

CREATE INDEX events_audit_id_idx ON ONLY public.events_audit USING btree (id);

CREATE INDEX ix_events_entity ON ONLY public.events USING btree (jsonb_extract_path_text(payload, VARIADIC ARRAY['entity_type'::text]), jsonb_extract_path_text(payload, VARIADIC ARRAY['entity_id'::text]), txid, seq);

CREATE INDEX events_audit_jsonb_extract_path_text_jsonb_extract_path_tex_idx ON ONLY public.events_audit USING btree (jsonb_extract_path_text(payload, VARIADIC ARRAY['entity_type'::text]), jsonb_extract_path_text(payload, VARIADIC ARRAY['entity_id'::text]), txid, seq);

CREATE INDEX ix_events_occurred_at ON ONLY public.events USING btree (occurred_at);

CREATE INDEX events_audit_occurred_at_idx ON ONLY public.events_audit USING btree (occurred_at);

CREATE INDEX ix_events_project_txid_seq ON ONLY public.events USING btree (project_id, txid, seq);

CREATE INDEX events_audit_project_id_txid_seq_idx ON ONLY public.events_audit USING btree (project_id, txid, seq);

CREATE INDEX ix_events_retention ON ONLY public.events USING btree (retention_class, occurred_at);

CREATE INDEX events_audit_retention_class_occurred_at_idx ON ONLY public.events_audit USING btree (retention_class, occurred_at);

CREATE INDEX ix_events_task_txid_seq ON ONLY public.events USING btree (task_id, txid, seq);

CREATE INDEX events_audit_task_id_txid_seq_idx ON ONLY public.events_audit USING btree (task_id, txid, seq);

CREATE INDEX ix_events_txid_seq ON ONLY public.events USING btree (txid, seq);

CREATE INDEX events_audit_txid_seq_idx ON ONLY public.events_audit USING btree (txid, seq);

CREATE INDEX ix_events_workspace_txid_seq ON ONLY public.events USING btree (workspace_id, txid, seq);

CREATE INDEX events_audit_workspace_id_txid_seq_idx ON ONLY public.events_audit USING btree (workspace_id, txid, seq);

CREATE INDEX ix_events_workspace_type_txid_seq ON ONLY public.events USING btree (workspace_id, type, txid, seq);

CREATE INDEX events_audit_workspace_id_type_txid_seq_idx ON ONLY public.events_audit USING btree (workspace_id, type, txid, seq);

CREATE INDEX events_default_correlation_id_idx ON ONLY public.events_default USING btree (correlation_id);

CREATE INDEX events_default_id_idx ON ONLY public.events_default USING btree (id);

CREATE INDEX events_default_jsonb_extract_path_text_jsonb_extract_path_t_idx ON ONLY public.events_default USING btree (jsonb_extract_path_text(payload, VARIADIC ARRAY['entity_type'::text]), jsonb_extract_path_text(payload, VARIADIC ARRAY['entity_id'::text]), txid, seq);

CREATE INDEX events_default_occurred_at_idx ON ONLY public.events_default USING btree (occurred_at);

CREATE INDEX events_default_project_id_txid_seq_idx ON ONLY public.events_default USING btree (project_id, txid, seq);

CREATE INDEX events_default_retention_class_occurred_at_idx ON ONLY public.events_default USING btree (retention_class, occurred_at);

CREATE INDEX events_default_task_id_txid_seq_idx ON ONLY public.events_default USING btree (task_id, txid, seq);

CREATE INDEX events_default_txid_seq_idx ON ONLY public.events_default USING btree (txid, seq);

CREATE INDEX events_default_workspace_id_txid_seq_idx ON ONLY public.events_default USING btree (workspace_id, txid, seq);

CREATE INDEX events_default_workspace_id_type_txid_seq_idx ON ONLY public.events_default USING btree (workspace_id, type, txid, seq);

CREATE INDEX events_metrics_correlation_id_idx ON ONLY public.events_metrics USING btree (correlation_id);

CREATE INDEX events_metrics_id_idx ON ONLY public.events_metrics USING btree (id);

CREATE INDEX events_metrics_jsonb_extract_path_text_jsonb_extract_path_t_idx ON ONLY public.events_metrics USING btree (jsonb_extract_path_text(payload, VARIADIC ARRAY['entity_type'::text]), jsonb_extract_path_text(payload, VARIADIC ARRAY['entity_id'::text]), txid, seq);

CREATE INDEX events_metrics_occurred_at_idx ON ONLY public.events_metrics USING btree (occurred_at);

CREATE INDEX events_metrics_project_id_txid_seq_idx ON ONLY public.events_metrics USING btree (project_id, txid, seq);

CREATE INDEX events_metrics_retention_class_occurred_at_idx ON ONLY public.events_metrics USING btree (retention_class, occurred_at);

CREATE INDEX events_metrics_task_id_txid_seq_idx ON ONLY public.events_metrics USING btree (task_id, txid, seq);

CREATE INDEX events_metrics_txid_seq_idx ON ONLY public.events_metrics USING btree (txid, seq);

CREATE INDEX events_metrics_workspace_id_txid_seq_idx ON ONLY public.events_metrics USING btree (workspace_id, txid, seq);

CREATE INDEX events_metrics_workspace_id_type_txid_seq_idx ON ONLY public.events_metrics USING btree (workspace_id, type, txid, seq);

CREATE INDEX ix_agent_profiles_project_id ON public.agent_profiles USING btree (project_id);

CREATE INDEX ix_agent_profiles_workspace_id ON public.agent_profiles USING btree (workspace_id);

CREATE INDEX ix_agent_sessions_project_id ON public.agent_sessions USING btree (project_id);

CREATE INDEX ix_agent_sessions_workspace_id ON public.agent_sessions USING btree (workspace_id);

CREATE INDEX ix_agent_stream_events_created_at ON public.agent_stream_events USING btree (created_at);

CREATE INDEX ix_agent_tool_calls_session_id ON public.agent_tool_calls USING btree (session_id);

CREATE INDEX ix_agent_tool_calls_turn_id ON public.agent_tool_calls USING btree (turn_id);

CREATE INDEX ix_agent_turns_job_id ON public.agent_turns USING btree (job_id);

CREATE INDEX ix_agent_turns_lease ON public.agent_turns USING btree (status, lease_expires_at) WHERE ((status)::text = 'running'::text);

CREATE INDEX ix_agent_turns_session_id ON public.agent_turns USING btree (session_id);

CREATE INDEX ix_agent_usage_session_id ON public.agent_usage USING btree (session_id);

CREATE INDEX ix_approvals_execution_run_id ON public.approvals USING btree (execution_run_id);

CREATE INDEX ix_approvals_node_execution_id ON public.approvals USING btree (node_execution_id);

CREATE INDEX ix_approvals_run_id ON public.approvals USING btree (run_id);

CREATE INDEX ix_approvals_session_id ON public.approvals USING btree (session_id);

CREATE INDEX ix_approvals_status ON public.approvals USING btree (status);

CREATE INDEX ix_approvals_status_expires ON public.approvals USING btree (status, expires_at) WHERE ((status)::text = 'pending'::text);

CREATE INDEX ix_approvals_task_id ON public.approvals USING btree (task_id);

CREATE INDEX ix_artifact_revisions_artifact_id ON public.artifact_revisions USING btree (artifact_id);

CREATE INDEX ix_artifacts_task_id ON public.artifacts USING btree (task_id);

CREATE INDEX ix_coo_analyses_project_started ON public.coo_analyses USING btree (project_id, started_at);

CREATE INDEX ix_coo_analyses_turn_id ON public.coo_analyses USING btree (turn_id);

CREATE INDEX ix_coo_findings_analysis_id ON public.coo_findings USING btree (analysis_id);

CREATE INDEX ix_coo_findings_project_status ON public.coo_findings USING btree (project_id, status);

CREATE INDEX ix_coo_metric_buckets_project_bucket ON public.coo_metric_buckets USING btree (project_id, bucket_start);

CREATE INDEX ix_coo_observations_project_kind_time ON public.coo_observations USING btree (project_id, kind, occurred_at);

CREATE INDEX ix_coo_observations_project_time ON public.coo_observations USING btree (project_id, occurred_at);

CREATE INDEX ix_coo_observations_task ON public.coo_observations USING btree (task_id);

CREATE INDEX ix_event_idempotency_retention ON public.event_idempotency USING btree (retention_class, occurred_at);

CREATE INDEX ix_execution_runs_plan_id ON public.execution_runs USING btree (plan_id);

CREATE INDEX ix_execution_runs_project_id ON public.execution_runs USING btree (project_id);

CREATE INDEX ix_execution_runs_task_created ON public.execution_runs USING btree (task_id, created_at, id);

CREATE INDEX ix_execution_runs_workspace_id ON public.execution_runs USING btree (workspace_id);

CREATE INDEX ix_improvements_project_dedup ON public.improvements USING btree (project_id, dedup_key);

CREATE INDEX ix_improvements_project_status ON public.improvements USING btree (project_id, status);

CREATE INDEX ix_improvements_result_task_id ON public.improvements USING btree (result_task_id);

CREATE INDEX ix_improvements_task_id ON public.improvements USING btree (task_id);

CREATE INDEX ix_invites_workspace_id ON public.invites USING btree (workspace_id);

CREATE INDEX ix_jobs_claim ON public.jobs USING btree (queue, status, available_at);

CREATE INDEX ix_jobs_finished_at ON public.jobs USING btree (finished_at) WHERE ((status)::text = ANY ((ARRAY['done'::character varying, 'failed'::character varying, 'dead_letter'::character varying])::text[]));

CREATE INDEX ix_jobs_lease ON public.jobs USING btree (status, lease_expires_at);

CREATE INDEX ix_jobs_type_status ON public.jobs USING btree (type, status);

CREATE INDEX ix_login_attempts_source ON public.login_attempts USING btree (source, attempted_at);

CREATE INDEX ix_login_attempts_username ON public.login_attempts USING btree (username, attempted_at);

CREATE INDEX ix_mcp_servers_project_id ON public.mcp_servers USING btree (project_id);

CREATE INDEX ix_memberships_user_id ON public.memberships USING btree (user_id);

CREATE INDEX ix_model_assignment_targets_model_id ON public.model_assignment_targets USING btree (model_id);

CREATE INDEX ix_model_providers_workspace_id ON public.model_providers USING btree (workspace_id);

CREATE INDEX ix_node_attempts_task_id ON public.node_attempts USING btree (task_id);

CREATE INDEX ix_node_attempts_turn_id ON public.node_attempts USING btree (turn_id);

CREATE INDEX ix_node_executions_fanout_group_id ON public.node_executions USING btree (fanout_group_id);

CREATE INDEX ix_node_executions_run_id ON public.node_executions USING btree (run_id);

CREATE INDEX ix_node_executions_session_id ON public.node_executions USING btree (session_id);

CREATE INDEX ix_node_executions_task_id ON public.node_executions USING btree (task_id);

CREATE INDEX ix_node_executions_turn_id ON public.node_executions USING btree (turn_id);

CREATE INDEX ix_node_steering_notes_node_execution_id ON public.node_steering_notes USING btree (node_execution_id);

CREATE INDEX ix_node_steering_notes_task_id ON public.node_steering_notes USING btree (task_id);

CREATE INDEX ix_node_steering_notes_turn_id ON public.node_steering_notes USING btree (turn_id);

CREATE INDEX ix_notifications_user_id ON public.notifications USING btree (user_id);

CREATE INDEX ix_notifications_user_unread ON public.notifications USING btree (user_id, created_at) WHERE (read_at IS NULL);

CREATE INDEX ix_notifications_workspace_id ON public.notifications USING btree (workspace_id);

CREATE INDEX ix_ops_backup_runs_kind_finished ON public.ops_backup_runs USING btree (kind, finished_at);

CREATE INDEX ix_periodic_schedules_next_run_at ON public.periodic_schedules USING btree (next_run_at);

CREATE INDEX ix_personal_access_tokens_user_id ON public.personal_access_tokens USING btree (user_id);

CREATE INDEX ix_playbook_templates_project_id ON public.playbook_templates USING btree (project_id);

CREATE INDEX ix_playbook_templates_workspace_id ON public.playbook_templates USING btree (workspace_id);

CREATE INDEX ix_project_environments_project_id ON public.project_environments USING btree (project_id);

CREATE INDEX ix_project_repositories_project_id ON public.project_repositories USING btree (project_id);

CREATE INDEX ix_project_skills_project_id ON public.project_skills USING btree (project_id);

CREATE INDEX ix_project_skills_workspace_id ON public.project_skills USING btree (workspace_id);

CREATE INDEX ix_project_tool_policies_project_id ON public.project_tool_policies USING btree (project_id);

CREATE INDEX ix_provider_models_provider_id ON public.provider_models USING btree (provider_id);

CREATE INDEX ix_pull_requests_project_head ON public.pull_requests USING btree (project_id, head_branch);

CREATE INDEX ix_pull_requests_project_id ON public.pull_requests USING btree (project_id);

CREATE INDEX ix_pull_requests_session_id ON public.pull_requests USING btree (session_id);

CREATE INDEX ix_pull_requests_task_id ON public.pull_requests USING btree (task_id);

CREATE INDEX ix_questions_node_execution_id ON public.questions USING btree (node_execution_id);

CREATE INDEX ix_questions_project_id ON public.questions USING btree (project_id);

CREATE INDEX ix_questions_status_expires ON public.questions USING btree (status, expires_at) WHERE ((status)::text = 'pending'::text);

CREATE INDEX ix_questions_task_id ON public.questions USING btree (task_id);

CREATE INDEX ix_sandbox_runs_session_id ON public.sandbox_runs USING btree (session_id);

CREATE INDEX ix_sessions_user_id ON public.sessions USING btree (user_id);

CREATE INDEX ix_task_comments_task_id ON public.task_comments USING btree (task_id);

CREATE INDEX ix_task_steps_session_id ON public.task_steps USING btree (session_id);

CREATE INDEX ix_tasks_project_id ON public.tasks USING btree (project_id);

CREATE INDEX ix_tasks_project_status ON public.tasks USING btree (project_id, status);

CREATE INDEX ix_tasks_workspace_id ON public.tasks USING btree (workspace_id);

CREATE INDEX ix_workflow_plans_project_id ON public.workflow_plans USING btree (project_id);

CREATE INDEX ix_workflow_plans_workspace_id ON public.workflow_plans USING btree (workspace_id);

CREATE INDEX ix_workflow_runs_plan_id ON public.workflow_runs USING btree (plan_id);

CREATE INDEX ix_workflow_runs_project_id ON public.workflow_runs USING btree (project_id);

CREATE INDEX ix_workflow_runs_workspace_id ON public.workflow_runs USING btree (workspace_id);

CREATE UNIQUE INDEX uq_agent_messages_client_id ON public.agent_messages USING btree (session_id, client_message_id) WHERE (client_message_id IS NOT NULL);

CREATE UNIQUE INDEX uq_agent_profiles_project_role ON public.agent_profiles USING btree (workspace_id, project_id, role_key) WHERE (project_id IS NOT NULL);

CREATE UNIQUE INDEX uq_agent_profiles_workspace_role ON public.agent_profiles USING btree (workspace_id, role_key) WHERE (project_id IS NULL);

CREATE UNIQUE INDEX uq_agent_turns_active ON public.agent_turns USING btree (session_id) WHERE ((status)::text = ANY ((ARRAY['queued'::character varying, 'running'::character varying, 'waiting_human'::character varying])::text[]));

CREATE UNIQUE INDEX uq_approvals_tool_call_id ON public.approvals USING btree (tool_call_id) WHERE (tool_call_id IS NOT NULL);

CREATE UNIQUE INDEX uq_coo_findings_open ON public.coo_findings USING btree (project_id, kind, subject_type, subject_id, metric_key, dimension) NULLS NOT DISTINCT WHERE ((status)::text = 'open'::text);

CREATE UNIQUE INDEX uq_execution_runs_active ON public.execution_runs USING btree (task_id) WHERE ((status)::text = ANY ((ARRAY['running'::character varying, 'waiting_human'::character varying])::text[]));

CREATE UNIQUE INDEX uq_improvements_open_topic ON public.improvements USING btree (project_id, title) WHERE ((status)::text = ANY ((ARRAY['proposed'::character varying, 'accepted'::character varying])::text[]));

CREATE UNIQUE INDEX uq_model_assignments_project ON public.model_assignments USING btree (project_id) WHERE ((project_id IS NOT NULL) AND (role_key IS NULL));

CREATE UNIQUE INDEX uq_model_assignments_role ON public.model_assignments USING btree (project_id, role_key) WHERE (role_key IS NOT NULL);

CREATE UNIQUE INDEX uq_model_assignments_workspace ON public.model_assignments USING btree (workspace_id) WHERE (project_id IS NULL);

CREATE UNIQUE INDEX uq_node_attempts_active ON public.node_attempts USING btree (run_id) WHERE ((status)::text = ANY ((ARRAY['queued'::character varying, 'running'::character varying, 'waiting_human'::character varying])::text[]));

CREATE UNIQUE INDEX uq_node_executions_active_node ON public.node_executions USING btree (run_id, node_key) WHERE ((status)::text = ANY ((ARRAY['queued'::character varying, 'running'::character varying, 'waiting_human'::character varying])::text[]));

CREATE UNIQUE INDEX uq_playbook_templates_project_slug ON public.playbook_templates USING btree (workspace_id, project_id, slug) WHERE (project_id IS NOT NULL);

CREATE UNIQUE INDEX uq_playbook_templates_workspace_slug ON public.playbook_templates USING btree (workspace_id, slug) WHERE (project_id IS NULL);

CREATE UNIQUE INDEX uq_project_skills_project_slug ON public.project_skills USING btree (workspace_id, project_id, slug) WHERE (project_id IS NOT NULL);

CREATE UNIQUE INDEX uq_project_skills_workspace_slug ON public.project_skills USING btree (workspace_id, slug) WHERE (project_id IS NULL);

CREATE UNIQUE INDEX uq_questions_pending_node_execution ON public.questions USING btree (node_execution_id) WHERE (((status)::text = 'pending'::text) AND (node_execution_id IS NOT NULL));

CREATE UNIQUE INDEX uq_questions_pending_step ON public.questions USING btree (step_id) WHERE ((status)::text = 'pending'::text);

CREATE UNIQUE INDEX uq_sandbox_runs_active_turn ON public.sandbox_runs USING btree (turn_id) WHERE ((status)::text = ANY ((ARRAY['creating'::character varying, 'running'::character varying, 'stopping'::character varying])::text[]));

CREATE UNIQUE INDEX uq_task_steps_active ON public.task_steps USING btree (task_id) WHERE ((status)::text = ANY ((ARRAY['queued'::character varying, 'running'::character varying, 'waiting_human'::character varying])::text[]));

CREATE UNIQUE INDEX uq_workflow_runs_active ON public.workflow_runs USING btree (task_id) WHERE ((status)::text = ANY ((ARRAY['running'::character varying, 'waiting_human'::character varying])::text[]));

CREATE UNIQUE INDEX uq_workflow_versions_active ON public.workflow_versions USING btree (plan_id) WHERE ((status)::text = 'active'::text);

ALTER INDEX public.ix_events_correlation_id ATTACH PARTITION public.events_audit_correlation_id_idx;

ALTER INDEX public.ix_events_id ATTACH PARTITION public.events_audit_id_idx;

ALTER INDEX public.ix_events_entity ATTACH PARTITION public.events_audit_jsonb_extract_path_text_jsonb_extract_path_tex_idx;

ALTER INDEX public.ix_events_occurred_at ATTACH PARTITION public.events_audit_occurred_at_idx;

ALTER INDEX public.pk_events ATTACH PARTITION public.events_audit_pkey;

ALTER INDEX public.ix_events_project_txid_seq ATTACH PARTITION public.events_audit_project_id_txid_seq_idx;

ALTER INDEX public.ix_events_retention ATTACH PARTITION public.events_audit_retention_class_occurred_at_idx;

ALTER INDEX public.ix_events_task_txid_seq ATTACH PARTITION public.events_audit_task_id_txid_seq_idx;

ALTER INDEX public.ix_events_txid_seq ATTACH PARTITION public.events_audit_txid_seq_idx;

ALTER INDEX public.ix_events_workspace_txid_seq ATTACH PARTITION public.events_audit_workspace_id_txid_seq_idx;

ALTER INDEX public.ix_events_workspace_type_txid_seq ATTACH PARTITION public.events_audit_workspace_id_type_txid_seq_idx;

ALTER INDEX public.ix_events_correlation_id ATTACH PARTITION public.events_default_correlation_id_idx;

ALTER INDEX public.ix_events_id ATTACH PARTITION public.events_default_id_idx;

ALTER INDEX public.ix_events_entity ATTACH PARTITION public.events_default_jsonb_extract_path_text_jsonb_extract_path_t_idx;

ALTER INDEX public.ix_events_occurred_at ATTACH PARTITION public.events_default_occurred_at_idx;

ALTER INDEX public.pk_events ATTACH PARTITION public.events_default_pkey;

ALTER INDEX public.ix_events_project_txid_seq ATTACH PARTITION public.events_default_project_id_txid_seq_idx;

ALTER INDEX public.ix_events_retention ATTACH PARTITION public.events_default_retention_class_occurred_at_idx;

ALTER INDEX public.ix_events_task_txid_seq ATTACH PARTITION public.events_default_task_id_txid_seq_idx;

ALTER INDEX public.ix_events_txid_seq ATTACH PARTITION public.events_default_txid_seq_idx;

ALTER INDEX public.ix_events_workspace_txid_seq ATTACH PARTITION public.events_default_workspace_id_txid_seq_idx;

ALTER INDEX public.ix_events_workspace_type_txid_seq ATTACH PARTITION public.events_default_workspace_id_type_txid_seq_idx;

ALTER INDEX public.ix_events_correlation_id ATTACH PARTITION public.events_metrics_correlation_id_idx;

ALTER INDEX public.ix_events_id ATTACH PARTITION public.events_metrics_id_idx;

ALTER INDEX public.ix_events_entity ATTACH PARTITION public.events_metrics_jsonb_extract_path_text_jsonb_extract_path_t_idx;

ALTER INDEX public.ix_events_occurred_at ATTACH PARTITION public.events_metrics_occurred_at_idx;

ALTER INDEX public.pk_events ATTACH PARTITION public.events_metrics_pkey;

ALTER INDEX public.ix_events_project_txid_seq ATTACH PARTITION public.events_metrics_project_id_txid_seq_idx;

ALTER INDEX public.ix_events_retention ATTACH PARTITION public.events_metrics_retention_class_occurred_at_idx;

ALTER INDEX public.ix_events_task_txid_seq ATTACH PARTITION public.events_metrics_task_id_txid_seq_idx;

ALTER INDEX public.ix_events_txid_seq ATTACH PARTITION public.events_metrics_txid_seq_idx;

ALTER INDEX public.ix_events_workspace_txid_seq ATTACH PARTITION public.events_metrics_workspace_id_txid_seq_idx;

ALTER INDEX public.ix_events_workspace_type_txid_seq ATTACH PARTITION public.events_metrics_workspace_id_type_txid_seq_idx;

CREATE TRIGGER events_append_only BEFORE DELETE OR UPDATE ON public.events FOR EACH ROW EXECUTE FUNCTION public.events_append_only();

ALTER TABLE ONLY public.agent_messages
    ADD CONSTRAINT fk_agent_messages_session_id_agent_sessions FOREIGN KEY (session_id) REFERENCES public.agent_sessions(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.agent_messages
    ADD CONSTRAINT fk_agent_messages_turn_id_agent_turns FOREIGN KEY (turn_id) REFERENCES public.agent_turns(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.agent_profiles
    ADD CONSTRAINT fk_agent_profiles_project_id_projects FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.agent_profiles
    ADD CONSTRAINT fk_agent_profiles_workspace_id_workspaces FOREIGN KEY (workspace_id) REFERENCES public.workspaces(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.agent_sessions
    ADD CONSTRAINT fk_agent_sessions_created_by_users FOREIGN KEY (created_by) REFERENCES public.users(id);

ALTER TABLE ONLY public.agent_sessions
    ADD CONSTRAINT fk_agent_sessions_parent_session_id_agent_sessions FOREIGN KEY (parent_session_id) REFERENCES public.agent_sessions(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.agent_sessions
    ADD CONSTRAINT fk_agent_sessions_project_id_projects FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.agent_sessions
    ADD CONSTRAINT fk_agent_sessions_task_id_tasks FOREIGN KEY (task_id) REFERENCES public.tasks(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.agent_sessions
    ADD CONSTRAINT fk_agent_sessions_workspace_id_workspaces FOREIGN KEY (workspace_id) REFERENCES public.workspaces(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.agent_stream_events
    ADD CONSTRAINT fk_agent_stream_events_session_id_agent_sessions FOREIGN KEY (session_id) REFERENCES public.agent_sessions(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.agent_stream_events
    ADD CONSTRAINT fk_agent_stream_events_turn_id_agent_turns FOREIGN KEY (turn_id) REFERENCES public.agent_turns(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.agent_tool_calls
    ADD CONSTRAINT fk_agent_tool_calls_mcp_server_id_mcp_servers FOREIGN KEY (mcp_server_id) REFERENCES public.mcp_servers(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.agent_tool_calls
    ADD CONSTRAINT fk_agent_tool_calls_sandbox_run_id_sandbox_runs FOREIGN KEY (sandbox_run_id) REFERENCES public.sandbox_runs(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.agent_tool_calls
    ADD CONSTRAINT fk_agent_tool_calls_session_id_agent_sessions FOREIGN KEY (session_id) REFERENCES public.agent_sessions(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.agent_tool_calls
    ADD CONSTRAINT fk_agent_tool_calls_subagent_session_id_agent_sessions FOREIGN KEY (subagent_session_id) REFERENCES public.agent_sessions(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.agent_tool_calls
    ADD CONSTRAINT fk_agent_tool_calls_turn_id_agent_turns FOREIGN KEY (turn_id) REFERENCES public.agent_turns(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.agent_turns
    ADD CONSTRAINT fk_agent_turns_job_id_jobs FOREIGN KEY (job_id) REFERENCES public.jobs(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.agent_turns
    ADD CONSTRAINT fk_agent_turns_model_id_provider_models FOREIGN KEY (model_id) REFERENCES public.provider_models(id);

ALTER TABLE ONLY public.agent_turns
    ADD CONSTRAINT fk_agent_turns_session_id_agent_sessions FOREIGN KEY (session_id) REFERENCES public.agent_sessions(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.agent_usage
    ADD CONSTRAINT fk_agent_usage_model_id_provider_models FOREIGN KEY (model_id) REFERENCES public.provider_models(id);

ALTER TABLE ONLY public.agent_usage
    ADD CONSTRAINT fk_agent_usage_session_id_agent_sessions FOREIGN KEY (session_id) REFERENCES public.agent_sessions(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.agent_usage
    ADD CONSTRAINT fk_agent_usage_subagent_session_id_agent_sessions FOREIGN KEY (subagent_session_id) REFERENCES public.agent_sessions(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.agent_usage
    ADD CONSTRAINT fk_agent_usage_turn_id_agent_turns FOREIGN KEY (turn_id) REFERENCES public.agent_turns(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.approvals
    ADD CONSTRAINT fk_approvals_decided_by_users FOREIGN KEY (decided_by) REFERENCES public.users(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.approvals
    ADD CONSTRAINT fk_approvals_execution_run_id_execution_runs FOREIGN KEY (execution_run_id) REFERENCES public.execution_runs(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.approvals
    ADD CONSTRAINT fk_approvals_node_execution_id_node_executions FOREIGN KEY (node_execution_id) REFERENCES public.node_executions(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.approvals
    ADD CONSTRAINT fk_approvals_plan_version_id_workflow_versions FOREIGN KEY (plan_version_id) REFERENCES public.workflow_versions(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.approvals
    ADD CONSTRAINT fk_approvals_run_id_workflow_runs FOREIGN KEY (run_id) REFERENCES public.workflow_runs(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.approvals
    ADD CONSTRAINT fk_approvals_session_id_agent_sessions FOREIGN KEY (session_id) REFERENCES public.agent_sessions(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.approvals
    ADD CONSTRAINT fk_approvals_step_id_task_steps FOREIGN KEY (step_id) REFERENCES public.task_steps(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.approvals
    ADD CONSTRAINT fk_approvals_task_id_tasks FOREIGN KEY (task_id) REFERENCES public.tasks(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.approvals
    ADD CONSTRAINT fk_approvals_tool_call_id_agent_tool_calls FOREIGN KEY (tool_call_id) REFERENCES public.agent_tool_calls(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.approvals
    ADD CONSTRAINT fk_approvals_turn_id_agent_turns FOREIGN KEY (turn_id) REFERENCES public.agent_turns(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.artifact_revisions
    ADD CONSTRAINT fk_artifact_revisions_artifact_id_artifacts FOREIGN KEY (artifact_id) REFERENCES public.artifacts(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.artifact_revisions
    ADD CONSTRAINT fk_artifact_revisions_edited_by_users FOREIGN KEY (edited_by) REFERENCES public.users(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.artifacts
    ADD CONSTRAINT fk_artifacts_node_execution_id_node_executions FOREIGN KEY (node_execution_id) REFERENCES public.node_executions(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.artifacts
    ADD CONSTRAINT fk_artifacts_step_id_task_steps FOREIGN KEY (step_id) REFERENCES public.task_steps(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.artifacts
    ADD CONSTRAINT fk_artifacts_task_id_tasks FOREIGN KEY (task_id) REFERENCES public.tasks(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.artifacts
    ADD CONSTRAINT fk_artifacts_workspace_id_workspaces FOREIGN KEY (workspace_id) REFERENCES public.workspaces(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.coo_analyses
    ADD CONSTRAINT fk_coo_analyses_project_id_projects FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.coo_analyses
    ADD CONSTRAINT fk_coo_analyses_workspace_id_workspaces FOREIGN KEY (workspace_id) REFERENCES public.workspaces(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.coo_findings
    ADD CONSTRAINT fk_coo_findings_analysis_id_coo_analyses FOREIGN KEY (analysis_id) REFERENCES public.coo_analyses(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.coo_findings
    ADD CONSTRAINT fk_coo_findings_project_id_projects FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.coo_findings
    ADD CONSTRAINT fk_coo_findings_workspace_id_workspaces FOREIGN KEY (workspace_id) REFERENCES public.workspaces(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.coo_metric_buckets
    ADD CONSTRAINT fk_coo_metric_buckets_project_id_projects FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.coo_metric_buckets
    ADD CONSTRAINT fk_coo_metric_buckets_workspace_id_workspaces FOREIGN KEY (workspace_id) REFERENCES public.workspaces(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.coo_observations
    ADD CONSTRAINT fk_coo_observations_project_id_projects FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.coo_observations
    ADD CONSTRAINT fk_coo_observations_workspace_id_workspaces FOREIGN KEY (workspace_id) REFERENCES public.workspaces(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.execution_runs
    ADD CONSTRAINT fk_execution_runs_plan_id_workflow_plans FOREIGN KEY (plan_id) REFERENCES public.workflow_plans(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.execution_runs
    ADD CONSTRAINT fk_execution_runs_project_id_projects FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.execution_runs
    ADD CONSTRAINT fk_execution_runs_task_id_tasks FOREIGN KEY (task_id) REFERENCES public.tasks(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.execution_runs
    ADD CONSTRAINT fk_execution_runs_version_id_workflow_versions FOREIGN KEY (version_id) REFERENCES public.workflow_versions(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.execution_runs
    ADD CONSTRAINT fk_execution_runs_workspace_id_workspaces FOREIGN KEY (workspace_id) REFERENCES public.workspaces(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.improvements
    ADD CONSTRAINT fk_improvements_created_by_user_id_users FOREIGN KEY (created_by_user_id) REFERENCES public.users(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.improvements
    ADD CONSTRAINT fk_improvements_decided_by_users FOREIGN KEY (decided_by) REFERENCES public.users(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.improvements
    ADD CONSTRAINT fk_improvements_project_id_projects FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.improvements
    ADD CONSTRAINT fk_improvements_workspace_id_workspaces FOREIGN KEY (workspace_id) REFERENCES public.workspaces(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.invites
    ADD CONSTRAINT fk_invites_created_by_users FOREIGN KEY (created_by) REFERENCES public.users(id);

ALTER TABLE ONLY public.invites
    ADD CONSTRAINT fk_invites_used_by_users FOREIGN KEY (used_by) REFERENCES public.users(id);

ALTER TABLE ONLY public.invites
    ADD CONSTRAINT fk_invites_workspace_id_workspaces FOREIGN KEY (workspace_id) REFERENCES public.workspaces(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.mcp_servers
    ADD CONSTRAINT fk_mcp_servers_project_id_projects FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.memberships
    ADD CONSTRAINT fk_memberships_user_id_users FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.memberships
    ADD CONSTRAINT fk_memberships_workspace_id_workspaces FOREIGN KEY (workspace_id) REFERENCES public.workspaces(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.model_assignment_targets
    ADD CONSTRAINT fk_model_assignment_targets_assignment_id_model_assignments FOREIGN KEY (assignment_id) REFERENCES public.model_assignments(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.model_assignment_targets
    ADD CONSTRAINT fk_model_assignment_targets_model_id_provider_models FOREIGN KEY (model_id) REFERENCES public.provider_models(id);

ALTER TABLE ONLY public.model_assignments
    ADD CONSTRAINT fk_model_assignments_project_id_projects FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.model_assignments
    ADD CONSTRAINT fk_model_assignments_workspace_id_workspaces FOREIGN KEY (workspace_id) REFERENCES public.workspaces(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.model_providers
    ADD CONSTRAINT fk_model_providers_workspace_id_workspaces FOREIGN KEY (workspace_id) REFERENCES public.workspaces(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.node_attempts
    ADD CONSTRAINT fk_node_attempts_run_id_workflow_runs FOREIGN KEY (run_id) REFERENCES public.workflow_runs(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.node_attempts
    ADD CONSTRAINT fk_node_attempts_session_id_agent_sessions FOREIGN KEY (session_id) REFERENCES public.agent_sessions(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.node_attempts
    ADD CONSTRAINT fk_node_attempts_task_id_tasks FOREIGN KEY (task_id) REFERENCES public.tasks(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.node_attempts
    ADD CONSTRAINT fk_node_attempts_turn_id_agent_turns FOREIGN KEY (turn_id) REFERENCES public.agent_turns(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.node_executions
    ADD CONSTRAINT fk_node_executions_parent_execution_id_node_executions FOREIGN KEY (parent_execution_id) REFERENCES public.node_executions(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.node_executions
    ADD CONSTRAINT fk_node_executions_plan_version_id_workflow_versions FOREIGN KEY (plan_version_id) REFERENCES public.workflow_versions(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.node_executions
    ADD CONSTRAINT fk_node_executions_run_id_execution_runs FOREIGN KEY (run_id) REFERENCES public.execution_runs(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.node_executions
    ADD CONSTRAINT fk_node_executions_session_id_agent_sessions FOREIGN KEY (session_id) REFERENCES public.agent_sessions(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.node_executions
    ADD CONSTRAINT fk_node_executions_task_id_tasks FOREIGN KEY (task_id) REFERENCES public.tasks(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.node_executions
    ADD CONSTRAINT fk_node_executions_turn_id_agent_turns FOREIGN KEY (turn_id) REFERENCES public.agent_turns(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.node_steering_notes
    ADD CONSTRAINT fk_node_steering_notes_author_id_users FOREIGN KEY (author_id) REFERENCES public.users(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.node_steering_notes
    ADD CONSTRAINT fk_node_steering_notes_node_execution_id_node_executions FOREIGN KEY (node_execution_id) REFERENCES public.node_executions(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.node_steering_notes
    ADD CONSTRAINT fk_node_steering_notes_run_id_execution_runs FOREIGN KEY (run_id) REFERENCES public.execution_runs(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.node_steering_notes
    ADD CONSTRAINT fk_node_steering_notes_task_id_tasks FOREIGN KEY (task_id) REFERENCES public.tasks(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.node_steering_notes
    ADD CONSTRAINT fk_node_steering_notes_turn_id_agent_turns FOREIGN KEY (turn_id) REFERENCES public.agent_turns(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.node_steering_notes
    ADD CONSTRAINT fk_node_steering_notes_workspace_id_workspaces FOREIGN KEY (workspace_id) REFERENCES public.workspaces(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.notifications
    ADD CONSTRAINT fk_notifications_approval_id_approvals FOREIGN KEY (approval_id) REFERENCES public.approvals(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.notifications
    ADD CONSTRAINT fk_notifications_question_id_questions FOREIGN KEY (question_id) REFERENCES public.questions(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.notifications
    ADD CONSTRAINT fk_notifications_task_id_tasks FOREIGN KEY (task_id) REFERENCES public.tasks(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.notifications
    ADD CONSTRAINT fk_notifications_user_id_users FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.notifications
    ADD CONSTRAINT fk_notifications_workspace_id_workspaces FOREIGN KEY (workspace_id) REFERENCES public.workspaces(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.periodic_schedules
    ADD CONSTRAINT fk_periodic_schedules_last_job_id_jobs FOREIGN KEY (last_job_id) REFERENCES public.jobs(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.personal_access_tokens
    ADD CONSTRAINT fk_personal_access_tokens_user_id_users FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.playbook_templates
    ADD CONSTRAINT fk_playbook_templates_project_id_projects FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.playbook_templates
    ADD CONSTRAINT fk_playbook_templates_workspace_id_workspaces FOREIGN KEY (workspace_id) REFERENCES public.workspaces(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.project_environments
    ADD CONSTRAINT fk_project_environments_approved_by_users FOREIGN KEY (approved_by) REFERENCES public.users(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.project_environments
    ADD CONSTRAINT fk_project_environments_project_id_projects FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.project_members
    ADD CONSTRAINT fk_project_members_project_id_projects FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.project_members
    ADD CONSTRAINT fk_project_members_user_id_users FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.project_repositories
    ADD CONSTRAINT fk_project_repositories_project_id_projects FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.project_skills
    ADD CONSTRAINT fk_project_skills_project_id_projects FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.project_skills
    ADD CONSTRAINT fk_project_skills_workspace_id_workspaces FOREIGN KEY (workspace_id) REFERENCES public.workspaces(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.project_tool_policies
    ADD CONSTRAINT fk_project_tool_policies_project_id_projects FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.projects
    ADD CONSTRAINT fk_projects_created_by_users FOREIGN KEY (created_by) REFERENCES public.users(id);

ALTER TABLE ONLY public.projects
    ADD CONSTRAINT fk_projects_workspace_id_workspaces FOREIGN KEY (workspace_id) REFERENCES public.workspaces(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.provider_models
    ADD CONSTRAINT fk_provider_models_provider_id_model_providers FOREIGN KEY (provider_id) REFERENCES public.model_providers(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.pull_requests
    ADD CONSTRAINT fk_pull_requests_project_id_projects FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.pull_requests
    ADD CONSTRAINT fk_pull_requests_session_id_agent_sessions FOREIGN KEY (session_id) REFERENCES public.agent_sessions(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.pull_requests
    ADD CONSTRAINT fk_pull_requests_task_id_tasks FOREIGN KEY (task_id) REFERENCES public.tasks(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.pull_requests
    ADD CONSTRAINT fk_pull_requests_turn_id_agent_turns FOREIGN KEY (turn_id) REFERENCES public.agent_turns(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.questions
    ADD CONSTRAINT fk_questions_answered_by_users FOREIGN KEY (answered_by) REFERENCES public.users(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.questions
    ADD CONSTRAINT fk_questions_node_execution_id_node_executions FOREIGN KEY (node_execution_id) REFERENCES public.node_executions(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.questions
    ADD CONSTRAINT fk_questions_project_id_projects FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.questions
    ADD CONSTRAINT fk_questions_session_id_agent_sessions FOREIGN KEY (session_id) REFERENCES public.agent_sessions(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.questions
    ADD CONSTRAINT fk_questions_step_id_task_steps FOREIGN KEY (step_id) REFERENCES public.task_steps(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.questions
    ADD CONSTRAINT fk_questions_task_id_tasks FOREIGN KEY (task_id) REFERENCES public.tasks(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.questions
    ADD CONSTRAINT fk_questions_turn_id_agent_turns FOREIGN KEY (turn_id) REFERENCES public.agent_turns(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.questions
    ADD CONSTRAINT fk_questions_workspace_id_workspaces FOREIGN KEY (workspace_id) REFERENCES public.workspaces(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.sandbox_runs
    ADD CONSTRAINT fk_sandbox_runs_session_id_agent_sessions FOREIGN KEY (session_id) REFERENCES public.agent_sessions(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.sandbox_runs
    ADD CONSTRAINT fk_sandbox_runs_turn_id_agent_turns FOREIGN KEY (turn_id) REFERENCES public.agent_turns(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.sessions
    ADD CONSTRAINT fk_sessions_user_id_users FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.task_comments
    ADD CONSTRAINT fk_task_comments_author_id_users FOREIGN KEY (author_id) REFERENCES public.users(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.task_comments
    ADD CONSTRAINT fk_task_comments_task_id_tasks FOREIGN KEY (task_id) REFERENCES public.tasks(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.task_steps
    ADD CONSTRAINT fk_task_steps_session_id_agent_sessions FOREIGN KEY (session_id) REFERENCES public.agent_sessions(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.task_steps
    ADD CONSTRAINT fk_task_steps_task_id_tasks FOREIGN KEY (task_id) REFERENCES public.tasks(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.task_steps
    ADD CONSTRAINT fk_task_steps_turn_id_agent_turns FOREIGN KEY (turn_id) REFERENCES public.agent_turns(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.tasks
    ADD CONSTRAINT fk_tasks_created_by_users FOREIGN KEY (created_by) REFERENCES public.users(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.tasks
    ADD CONSTRAINT fk_tasks_project_id_projects FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.tasks
    ADD CONSTRAINT fk_tasks_workspace_id_workspaces FOREIGN KEY (workspace_id) REFERENCES public.workspaces(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.workflow_plans
    ADD CONSTRAINT fk_workflow_plans_project_id_projects FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.workflow_plans
    ADD CONSTRAINT fk_workflow_plans_task_id_tasks FOREIGN KEY (task_id) REFERENCES public.tasks(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.workflow_plans
    ADD CONSTRAINT fk_workflow_plans_workspace_id_workspaces FOREIGN KEY (workspace_id) REFERENCES public.workspaces(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.workflow_runs
    ADD CONSTRAINT fk_workflow_runs_plan_id_workflow_plans FOREIGN KEY (plan_id) REFERENCES public.workflow_plans(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.workflow_runs
    ADD CONSTRAINT fk_workflow_runs_project_id_projects FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.workflow_runs
    ADD CONSTRAINT fk_workflow_runs_task_id_tasks FOREIGN KEY (task_id) REFERENCES public.tasks(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.workflow_runs
    ADD CONSTRAINT fk_workflow_runs_version_id_workflow_versions FOREIGN KEY (version_id) REFERENCES public.workflow_versions(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.workflow_runs
    ADD CONSTRAINT fk_workflow_runs_workspace_id_workspaces FOREIGN KEY (workspace_id) REFERENCES public.workspaces(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.workflow_versions
    ADD CONSTRAINT fk_workflow_versions_created_by_step_id_task_steps FOREIGN KEY (created_by_step_id) REFERENCES public.task_steps(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.workflow_versions
    ADD CONSTRAINT fk_workflow_versions_created_by_user_id_users FOREIGN KEY (created_by_user_id) REFERENCES public.users(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.workflow_versions
    ADD CONSTRAINT fk_workflow_versions_decided_by_users FOREIGN KEY (decided_by) REFERENCES public.users(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.workflow_versions
    ADD CONSTRAINT fk_workflow_versions_plan_id_workflow_plans FOREIGN KEY (plan_id) REFERENCES public.workflow_plans(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.workspaces
    ADD CONSTRAINT fk_workspaces_created_by_users FOREIGN KEY (created_by) REFERENCES public.users(id);
