"""SQLite write permissions for the closed Kanban operation connections."""

import sqlite3


def protected_authorizer(operation: str):
    writable_tables = {
        "dashboard_triage_release_v1": {
            "tasks", "task_events", "dashboard_triage_holds", "dashboard_triage_release_receipts",
            "dashboard_triage_release_permits",
        },
        "dashboard_triage_edit": {
            "tasks", "task_events", "task_runs", "task_comments", "task_attachments", "task_transition_receipts",
            "dashboard_triage_pending_reclaims",
        },
        "dashboard_triage_reclaim": {"tasks", "task_events", "dashboard_triage_pending_reclaims"},
        "dashboard_triage_readiness": {"dashboard_triage_release_readiness"},
        "dashboard_triage_ack": {"dashboard_triage_release_ack", "dashboard_triage_release_readiness"},
        "dashboard_triage_admin": {"dashboard_triage_holds", "dashboard_triage_admin_decisions"},
        "block": {
            "tasks", "task_runs", "task_events", "task_transition_receipts",
            "kanban_claim_admissions", "kanban_writer_faults", "task_wakes",
        },
        "wake": {"tasks", "task_events", "task_transition_receipts", "task_wakes", "kanban_writer_faults"},
        "classify_block": {
            "tasks", "task_events", "task_transition_receipts",
            "kanban_claim_admissions", "kanban_writer_faults",
        },
        "archive": {
            "tasks", "task_runs", "task_events", "task_transition_receipts",
            "kanban_claim_admissions", "kanban_writer_faults",
        },
        "delete": {
            "tasks", "task_links", "task_comments", "task_events", "task_runs",
            "kanban_notify_subs", "task_attachments", "task_transition_receipts",
            "kanban_claim_admissions", "kanban_writer_faults",
        },
        "claim": {
            "tasks", "task_runs", "task_events", "task_transition_receipts",
            "kanban_claim_admissions", "kanban_writer_faults",
            "kanban_ready_state", "kanban_ready_episodes",
        },
        "graph": {
            "tasks", "task_links", "task_comments", "task_events",
            "task_transition_receipts", "kanban_notify_subs", "kanban_claim_admissions", "kanban_writer_faults",
        },
        "create": {
            "tasks", "task_runs", "task_links", "task_comments", "task_events",
            "task_transition_receipts", "kanban_notify_subs", "kanban_claim_admissions", "kanban_writer_faults",
        },
        "lifecycle": {
            "tasks", "task_runs", "task_events", "task_attachments",
            "task_transition_receipts", "kanban_claim_admissions", "kanban_writer_faults",
        },
        "direct_status": {
            "tasks", "task_runs", "task_comments", "task_events",
            "task_transition_receipts", "kanban_claim_admissions", "kanban_writer_faults",
        },
        "edit_fields": {
            "tasks", "task_events", "task_transition_receipts",
            "kanban_claim_admissions", "kanban_writer_faults",
        },
        "recovery": {
            "tasks", "task_runs", "task_events", "task_comments", "task_transition_receipts",
            "kanban_claim_admissions", "kanban_writer_faults",
        },
        "authenticated_action": {
            "tasks", "task_events", "task_comments", "action_receipts",
            "operation_keys", "task_transition_receipts", "kanban_claim_admissions",
            "kanban_writer_faults",
        },
    }.get(operation, set())
    schema_actions = {
        sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH, sqlite3.SQLITE_ALTER_TABLE,
        sqlite3.SQLITE_CREATE_INDEX, sqlite3.SQLITE_CREATE_TABLE,
        sqlite3.SQLITE_CREATE_TRIGGER, sqlite3.SQLITE_CREATE_VIEW,
        sqlite3.SQLITE_DROP_INDEX, sqlite3.SQLITE_DROP_TABLE,
        sqlite3.SQLITE_DROP_TRIGGER, sqlite3.SQLITE_DROP_VIEW,
    }

    def _authorize(action, table, _column, _db_name, _trigger):
        safe_control_schema_read = (
            action == sqlite3.SQLITE_PRAGMA
            and table == "table_info"
            and _column in {"kanban_dispatch_control", "kanban_dispatch_control_events"}
        )
        edit_schema_read = operation == "dashboard_triage_edit" and _column is None and table in {
            "database_list", "page_count", "page_size",
        }
        if action in schema_actions or (
            action == sqlite3.SQLITE_PRAGMA and not (safe_control_schema_read or edit_schema_read)
        ):
            return sqlite3.SQLITE_DENY
        if action in {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE}:
            claim_trigger = (
                operation in {"dashboard_triage_release_v1", "dashboard_triage_edit"}
                and _trigger == "kanban_ready_claim_admission"
                and table in {"kanban_claim_admissions", "kanban_writer_faults"}
            )
            return sqlite3.SQLITE_OK if table in writable_tables or claim_trigger else sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    return _authorize
