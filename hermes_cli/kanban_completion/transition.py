"""Shared transaction and post-commit processing for Kanban completion."""

import sqlite3
from typing import Optional

def _write_completion_locked(
    conn: sqlite3.Connection, task_id: str, *, now: int, result: Optional[str],
    handoff_summary: Optional[str], summary: Optional[str], metadata: Optional[dict],
    verified_cards: list[str], expected_run_id: Optional[int] = None, force: bool = False,
    guarded_receipt: Optional[dict] = None,
) -> tuple[bool, Optional[int]]:
    """Write the done state, closing run and event in the caller's transaction."""
    from hermes_cli import kanban_db as kb

    trow = conn.execute(
        "SELECT status, claim_lock, worker_pid, worker_started_at FROM tasks WHERE id = ?",
        (task_id,),
    ).fetchone()
    prior_status = trow["status"] if trow else None
    # Refuse to close a LIVE worker's run without proof of ownership
    # (expected_run_id) or an explicit human override (force=True); see
    # kb._claim_is_live for what "live" means.
    if expected_run_id is None and not force and trow and kb._claim_is_live(trow):
        raise kb.LiveClaimError(task_id)
    sql = """
            UPDATE tasks
               SET status       = 'done',
                   result       = ?,
                   completed_at = ?,
                   claim_lock   = NULL,
                   claim_expires= NULL,
                   worker_pid   = NULL,
                   block_kind   = NULL,
                   block_recurrences = 0
             WHERE id = ?
               AND status IN ('running', 'ready', 'blocked', 'review')
            """
    params: tuple = (result, now, task_id)
    if expected_run_id is not None:
        sql += " AND current_run_id = ?"
        params = (*params, int(expected_run_id))
    if conn.execute(sql, params).rowcount != 1:
        return False, None
    if isinstance(metadata, dict):
        kb._stage_completion_artifacts(conn, task_id, metadata, now)
    run_id = kb._end_run(
        conn, task_id, outcome="completed", status="done", summary=handoff_summary,
        metadata=metadata,
    )
    # Never-claimed task: synthesize a run so the handoff fields survive.
    if run_id is None and (summary or metadata or result or prior_status == "review"):
        synth_summary, synth_metadata = handoff_summary, metadata
        if prior_status == "review" and not synth_summary and not synth_metadata:
            synth_summary = kb._REVIEW_APPROVED_NOTE
            synth_metadata = {"source_status": "review", "approval": "manual"}
        run_id = kb._synthesize_ended_run(
            conn, task_id, outcome="completed", summary=synth_summary, metadata=synth_metadata,
        )
    event_summary = handoff_summary
    if prior_status == "review" and not event_summary:
        event_summary = kb._REVIEW_APPROVED_NOTE
    payload = kb._completed_event_payload(result, event_summary, verified_cards, metadata)
    if guarded_receipt is not None:
        payload["guarded_completion"] = guarded_receipt
    kb._append_event(conn, task_id, "completed", payload, run_id=run_id)
    return True, run_id


def _after_completion(
    conn: sqlite3.Connection, task_id: str, run_id: Optional[int], *, summary: Optional[str],
    result: Optional[str], verified_cards: list[str], handoff_summary: Optional[str],
    fire_lifecycle_hook: bool,
) -> None:
    from hermes_cli import kanban_db as kb

    kb._flag_phantom_prose_refs(conn, task_id, run_id, summary, result, verified_cards)
    # Success wipes the breaker counter (history stays on the event log).
    kb._clear_failure_counter(conn, task_id)
    kb.recompute_ready(conn)  # separate txn so children see ``done``
    kb._cleanup_workspace(conn, task_id)
    _done_task = kb.get_task(conn, task_id)
    if fire_lifecycle_hook:
        kb._fire_task_hook("kanban_task_completed", _done_task, task_id, run_id, summary=handoff_summary)
