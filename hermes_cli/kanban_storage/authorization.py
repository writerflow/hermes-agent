"""Table permissions for typed Kanban storage operations."""


def writable_tables_for(operation: str) -> set[str]:
    """Return the tables the ordinary protected operation may change."""
    return {
        "block": {
            "tasks", "task_runs", "task_events", "task_transition_receipts",
            "kanban_claim_admissions", "kanban_writer_faults",
        },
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
            "task_transition_receipts", "kanban_claim_admissions", "kanban_writer_faults",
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