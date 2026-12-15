-- Live-shaped dashboard-triage hold DDL, copied read-only from sqlite_master of ~/.hermes/kanban.db on 2026-12-15 (OPS-638 test 7 fixture source).

CREATE TABLE dashboard_triage_admin_decisions (
    decision_id TEXT PRIMARY KEY,
    document_digest TEXT NOT NULL,
    hold_id TEXT NOT NULL
);

CREATE TABLE dashboard_triage_holds (
    hold_id TEXT PRIMARY KEY,
    schema_version INTEGER NOT NULL DEFAULT 1 CHECK (schema_version = 1),
    task_id TEXT NOT NULL,
    board_instance TEXT NOT NULL,
    resolver_provider TEXT NOT NULL,
    resolver_issuer TEXT NOT NULL,
    resolver_org_id TEXT NOT NULL,
    resolver_user_id TEXT NOT NULL,
    planning_wait TEXT NOT NULL,
    enrolled_generation INTEGER NOT NULL,
    decision_id TEXT NOT NULL UNIQUE,
    ended_by TEXT CHECK (ended_by IN ('cancel', 'release'))
);

CREATE TABLE dashboard_triage_pending_reclaims (
    task_id TEXT PRIMARY KEY,
    run_id INTEGER,
    worker_pid INTEGER,
    previous_claim TEXT,
    worker_started_at INTEGER
);

CREATE TABLE dashboard_triage_release_ack (
    operation_id TEXT PRIMARY KEY
);

CREATE TABLE dashboard_triage_release_permits (
    task_id TEXT PRIMARY KEY,
    board_instance TEXT NOT NULL,
    hold_id TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    landing_status TEXT NOT NULL
);

CREATE TABLE dashboard_triage_release_readiness (
    operation_id TEXT PRIMARY KEY,
    state TEXT NOT NULL CHECK (state IN ('confirmed', 'warning', 'unverified'))
);

CREATE TABLE dashboard_triage_release_receipts (
    operation_id TEXT PRIMARY KEY,
    operation_kind TEXT NOT NULL DEFAULT 'dashboard_triage_release_v1'
        CHECK (operation_kind = 'dashboard_triage_release_v1'),
    board_instance TEXT NOT NULL,
    task_id TEXT NOT NULL,
    hold_id TEXT NOT NULL,
    expected_generation INTEGER NOT NULL,
    resolver_provider TEXT NOT NULL,
    resolver_issuer TEXT NOT NULL,
    resolver_org_id TEXT NOT NULL,
    resolver_user_id TEXT NOT NULL,
    decision TEXT NOT NULL CHECK (decision IN ('committed', 'refused')),
    landing_status TEXT,
    event_id INTEGER,
    refusal TEXT,
    decision_token TEXT NOT NULL
);

CREATE UNIQUE INDEX dashboard_triage_active_hold
    ON dashboard_triage_holds(task_id) WHERE ended_by IS NULL;

CREATE TRIGGER dashboard_triage_admin_decisions_immutable_delete
        BEFORE DELETE ON dashboard_triage_admin_decisions
        BEGIN SELECT RAISE(ABORT, 'immutable_dashboard_triage_decision'); END;

CREATE TRIGGER dashboard_triage_admin_decisions_immutable_update
        BEFORE UPDATE ON dashboard_triage_admin_decisions
        BEGIN SELECT RAISE(ABORT, 'immutable_dashboard_triage_decision'); END;

CREATE TRIGGER dashboard_triage_hold_task_delete
BEFORE DELETE ON tasks
WHEN EXISTS (SELECT 1 FROM dashboard_triage_holds WHERE task_id = OLD.id AND ended_by IS NULL)
BEGIN SELECT RAISE(ABORT, 'dashboard_triage_hold_active'); END;

CREATE TRIGGER dashboard_triage_hold_task_insert
BEFORE INSERT ON tasks
WHEN EXISTS (SELECT 1 FROM dashboard_triage_holds WHERE task_id = NEW.id AND ended_by IS NULL)
BEGIN SELECT RAISE(ABORT, 'dashboard_triage_hold_active'); END;

CREATE TRIGGER dashboard_triage_hold_task_links_delete
                BEFORE DELETE ON task_links
                WHEN EXISTS (
                    SELECT 1 FROM dashboard_triage_holds
                    WHERE ended_by IS NULL AND task_id IN (OLD.parent_id, OLD.child_id)
                )
                BEGIN SELECT RAISE(ABORT, 'dashboard_triage_hold_active'); END;

CREATE TRIGGER dashboard_triage_hold_task_links_insert
                BEFORE INSERT ON task_links
                WHEN EXISTS (
                    SELECT 1 FROM dashboard_triage_holds
                    WHERE ended_by IS NULL AND task_id IN (NEW.parent_id, NEW.child_id)
                )
                BEGIN SELECT RAISE(ABORT, 'dashboard_triage_hold_active'); END;

CREATE TRIGGER dashboard_triage_hold_task_links_update
                BEFORE UPDATE ON task_links
                WHEN EXISTS (
                    SELECT 1 FROM dashboard_triage_holds
                    WHERE ended_by IS NULL AND task_id IN (OLD.parent_id, OLD.child_id, NEW.parent_id, NEW.child_id)
                )
                BEGIN SELECT RAISE(ABORT, 'dashboard_triage_hold_active'); END;

CREATE TRIGGER dashboard_triage_hold_task_runs_delete
                BEFORE DELETE ON task_runs
                WHEN EXISTS (
                    SELECT 1 FROM dashboard_triage_holds
                    WHERE ended_by IS NULL AND task_id IN (OLD.task_id)
                )
                BEGIN SELECT RAISE(ABORT, 'dashboard_triage_hold_active'); END;

CREATE TRIGGER dashboard_triage_hold_task_runs_insert
                BEFORE INSERT ON task_runs
                WHEN EXISTS (
                    SELECT 1 FROM dashboard_triage_holds
                    WHERE ended_by IS NULL AND task_id IN (NEW.task_id)
                )
                BEGIN SELECT RAISE(ABORT, 'dashboard_triage_hold_active'); END;

CREATE TRIGGER dashboard_triage_hold_task_runs_update
                BEFORE UPDATE ON task_runs
                WHEN EXISTS (
                    SELECT 1 FROM dashboard_triage_holds
                    WHERE ended_by IS NULL AND task_id IN (OLD.task_id, NEW.task_id)
                )
                BEGIN SELECT RAISE(ABORT, 'dashboard_triage_hold_active'); END;

CREATE TRIGGER dashboard_triage_hold_task_update
BEFORE UPDATE ON tasks
WHEN (NEW.id IS NOT OLD.id OR NEW.title IS NOT OLD.title OR NEW.body IS NOT OLD.body OR NEW.assignee IS NOT OLD.assignee OR NEW.block_kind IS NOT OLD.block_kind OR NEW.block_recurrences IS NOT OLD.block_recurrences OR NEW.block_identity IS NOT OLD.block_identity OR NEW.block_identity_state IS NOT OLD.block_identity_state OR NEW.claim_lock IS NOT OLD.claim_lock OR NEW.claim_expires IS NOT OLD.claim_expires OR NEW.worker_pid IS NOT OLD.worker_pid OR NEW.worker_started_at IS NOT OLD.worker_started_at OR NEW.current_run_id IS NOT OLD.current_run_id OR NEW.dispatch_admission_id IS NOT OLD.dispatch_admission_id OR NEW.status IS NOT OLD.status)
  AND EXISTS (
    SELECT 1 FROM dashboard_triage_holds AS hold
    WHERE hold.task_id = OLD.id AND hold.ended_by IS NULL
      AND NOT (
        NOT (NEW.id IS NOT OLD.id OR NEW.title IS NOT OLD.title OR NEW.body IS NOT OLD.body OR NEW.assignee IS NOT OLD.assignee OR NEW.block_kind IS NOT OLD.block_kind OR NEW.block_recurrences IS NOT OLD.block_recurrences OR NEW.block_identity IS NOT OLD.block_identity OR NEW.block_identity_state IS NOT OLD.block_identity_state OR NEW.claim_lock IS NOT OLD.claim_lock OR NEW.claim_expires IS NOT OLD.claim_expires OR NEW.worker_pid IS NOT OLD.worker_pid OR NEW.worker_started_at IS NOT OLD.worker_started_at OR NEW.current_run_id IS NOT OLD.current_run_id OR NEW.dispatch_admission_id IS NOT OLD.dispatch_admission_id) AND OLD.status = 'triage' AND EXISTS (
          SELECT 1 FROM dashboard_triage_release_permits AS permit
          WHERE permit.task_id = OLD.id AND permit.hold_id = hold.hold_id
            AND permit.board_instance = hold.board_instance AND permit.landing_status = NEW.status
        )
      )
  )
BEGIN SELECT RAISE(ABORT, 'dashboard_triage_hold_active'); END;

CREATE TRIGGER dashboard_triage_reclaim_claim_fence
BEFORE UPDATE OF status, claim_lock ON tasks
WHEN (NEW.status = 'running' OR NEW.claim_lock IS NOT NULL)
  AND EXISTS (SELECT 1 FROM dashboard_triage_pending_reclaims WHERE task_id = OLD.id)
BEGIN SELECT RAISE(IGNORE); END;

CREATE TRIGGER dashboard_triage_reclaim_task_delete
BEFORE DELETE ON tasks
WHEN EXISTS (SELECT 1 FROM dashboard_triage_pending_reclaims WHERE task_id = OLD.id)
BEGIN SELECT RAISE(ABORT, 'dashboard_triage_reclaim_pending'); END;

CREATE TRIGGER dashboard_triage_release_ack_immutable_delete
        BEFORE DELETE ON dashboard_triage_release_ack
        BEGIN SELECT RAISE(ABORT, 'immutable_dashboard_triage_decision'); END;

CREATE TRIGGER dashboard_triage_release_ack_immutable_update
        BEFORE UPDATE ON dashboard_triage_release_ack
        BEGIN SELECT RAISE(ABORT, 'immutable_dashboard_triage_decision'); END;

CREATE TRIGGER dashboard_triage_release_readiness_immutable_delete
        BEFORE DELETE ON dashboard_triage_release_readiness
        BEGIN SELECT RAISE(ABORT, 'immutable_dashboard_triage_decision'); END;

CREATE TRIGGER dashboard_triage_release_readiness_immutable_update
        BEFORE UPDATE ON dashboard_triage_release_readiness
        BEGIN SELECT RAISE(ABORT, 'immutable_dashboard_triage_decision'); END;

CREATE TRIGGER dashboard_triage_release_receipts_immutable_delete
        BEFORE DELETE ON dashboard_triage_release_receipts
        BEGIN SELECT RAISE(ABORT, 'immutable_dashboard_triage_decision'); END;

CREATE TRIGGER dashboard_triage_release_receipts_immutable_update
        BEFORE UPDATE ON dashboard_triage_release_receipts
        BEGIN SELECT RAISE(ABORT, 'immutable_dashboard_triage_decision'); END;

CREATE TRIGGER dashboard_triage_unacknowledged_task_delete
BEFORE DELETE ON tasks
WHEN EXISTS (
    SELECT 1 FROM dashboard_triage_release_receipts AS receipt
    WHERE receipt.task_id = OLD.id
      AND NOT EXISTS (SELECT 1 FROM dashboard_triage_release_ack AS ack
                      WHERE ack.operation_id = receipt.operation_id)
)
BEGIN SELECT RAISE(ABORT, 'dashboard_triage_decision_unacknowledged'); END;
