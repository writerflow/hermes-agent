"""Ready and Review claim compatibility adapters.

Protected writes live in :mod:`hermes_cli.kanban_db_task_state`; this module
preserves the established public result types and monkeypatch seams.
"""

from __future__ import annotations

import secrets
import sqlite3
import time
from dataclasses import dataclass
from typing import cast, Literal, Optional, TYPE_CHECKING

from hermes_cli import kanban_db_task_state as task_state

if TYPE_CHECKING:
    from hermes_cli.kanban_db import Task


ClaimReason = Literal[
    "block_identity_unknown",
    "kanban_paused",
    "kanban_control_unknown",
    "parents_not_done",
    "admission_refused",
    "claim_lost",
]


@dataclass(frozen=True)
class ClaimAttemptResult:
    task: Optional[Task]
    reason: Optional[ClaimReason] = None


def _parents_satisfied(conn: sqlite3.Connection, task_id: str) -> bool:
    """Return whether every direct parent is terminal for dependency gating."""
    return conn.execute(
        "SELECT 1 FROM task_links l JOIN tasks p ON p.id=l.parent_id "
        "WHERE l.child_id=? AND p.status NOT IN ('done','archived') LIMIT 1",
        (task_id,),
    ).fetchone() is None


def unsatisfied_parents(conn: sqlite3.Connection, task_id: str) -> list[tuple[str, str]]:
    """``(parent_id, status)`` for each open direct parent, ordered by id."""
    rows = conn.execute(
        "SELECT p.id,p.status FROM task_links l JOIN tasks p ON p.id=l.parent_id "
        "WHERE l.child_id=? AND p.status NOT IN ('done','archived') ORDER BY p.id",
        (task_id,),
    ).fetchall()
    return [(row["id"], row["status"]) for row in rows]


def _operation_id(lane: str, task_id: str) -> str:
    return f"legacy-claim-{lane}:{task_id}:{secrets.token_hex(12)}"


def claim_task_result(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    ttl_seconds: Optional[int] = None,
    claimer: Optional[str] = None,
    monitor_attempt_id: Optional[str] = None,
    admission_id: Optional[str] = None,
    expect_assignee: Optional[str] = None,
) -> ClaimAttemptResult:
    """Return the immutable outcome of one deciding Ready claim operation."""
    if monitor_attempt_id is not None and admission_id is not None:
        raise ValueError("monitor_attempt_id and admission_id are mutually exclusive")
    now = int(time.time())
    outcome = task_state.claim_task_transition(
        conn,
        task_id,
        actor_scope="legacy-claim",
        operation_id=_operation_id("ready", task_id),
        source_status="ready",
        lock=claimer or _kb._claimer_id(),
        expires=now + _kb._resolve_claim_ttl_seconds(ttl_seconds),
        now=now,
        monitor_attempt_id=monitor_attempt_id,
        admission_id=admission_id,
        expect_assignee=expect_assignee,
    )
    return ClaimAttemptResult(
        task=cast("Optional[Task]", outcome.task),
        reason=cast("Optional[ClaimReason]", outcome.reason),
    )


def claim_task(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    ttl_seconds: Optional[int] = None,
    claimer: Optional[str] = None,
    admission_id: Optional[str] = None,
    expect_assignee: Optional[str] = None,
) -> Optional[Task]:
    """Compatibility wrapper returning only the claimed Ready task."""
    return claim_task_result(
        conn,
        task_id,
        ttl_seconds=ttl_seconds,
        claimer=claimer,
        admission_id=admission_id,
        expect_assignee=expect_assignee,
    ).task


def claim_review_task_result(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    ttl_seconds: Optional[int] = None,
    claimer: Optional[str] = None,
    expect_assignee: Optional[str] = None,
) -> ClaimAttemptResult:
    """Return the immutable outcome of one deciding Review claim operation."""
    now = int(time.time())
    outcome = task_state.claim_task_transition(
        conn,
        task_id,
        actor_scope="legacy-claim",
        operation_id=_operation_id("review", task_id),
        source_status="review",
        lock=claimer or _kb._claimer_id(),
        expires=now + _kb._resolve_claim_ttl_seconds(ttl_seconds),
        now=now,
        expect_assignee=expect_assignee,
    )
    return ClaimAttemptResult(
        task=cast("Optional[Task]", outcome.task),
        reason=cast("Optional[ClaimReason]", outcome.reason),
    )


def claim_review_task(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    ttl_seconds: Optional[int] = None,
    claimer: Optional[str] = None,
    expect_assignee: Optional[str] = None,
) -> Optional[Task]:
    """Compatibility wrapper returning only the claimed Review task."""
    return claim_review_task_result(
        conn,
        task_id,
        ttl_seconds=ttl_seconds,
        claimer=claimer,
        expect_assignee=expect_assignee,
    ).task


# Stable public test seam; the implementation remains in the privileged module.
_claim_and_open_run = task_state._claim_and_open_run


from hermes_cli import kanban_db as _kb


def reclaim_task(
    conn: sqlite3.Connection, task_id: str, *, reason: Optional[str] = None, signal_fn=None,
) -> bool:
    """Operator reclaim regardless of TTL: release the claim, restore the source
    phase, reset the failure counter. False when not running."""
    from hermes_cli import kanban_db as kb

    row = conn.execute(
        "SELECT status, claim_lock, worker_pid, worker_started_at FROM tasks WHERE id = ?", (task_id,),
    ).fetchone()
    if not row:
        return False
    if row["status"] != "running" and row["claim_lock"] is None:
        # Nothing to reclaim — already ready / blocked / done.
        return False
    from hermes_cli.kanban_state_operations.dashboard_edit import current_edit

    prev_lock = row["claim_lock"]
    edit = current_edit(conn)
    worker_pid, started_at = row["worker_pid"], row["worker_started_at"]
    termination = (
        {"termination_pending": True} if edit is not None else
        kb._terminate_reclaimed_worker(worker_pid, prev_lock, signal_fn=signal_fn, started_at=started_at)
    )
    with kb.write_txn(conn):
        retry_status = kb._retry_status_for_run(conn, task_id)
        cur = conn.execute(
            "UPDATE tasks SET status = ?, claim_lock = NULL, "
            "claim_expires = NULL, worker_pid = NULL, worker_started_at = NULL "
            "WHERE id = ? AND status IN ('running', 'ready', 'blocked') "
            "AND claim_lock IS ?", (retry_status, task_id, prev_lock),
        )
        if cur.rowcount != 1:
            return False
        run_id = kb._record_reclaim(
            conn, task_id, termination,
            error=f"manual_reclaim: {reason}" if reason else f"manual_reclaim lock={prev_lock}",
            payload={"manual": True, "reason": reason, "prev_lock": prev_lock, "retry_status": retry_status},
        )
    # Operator intervention = fresh retry budget (own txn, runs after commit).
    if edit is None:
        kb._clear_failure_counter(conn, task_id)
    else:
        def finish_reclaim(committed):
            report = kb._terminate_reclaimed_worker(worker_pid, prev_lock, signal_fn=signal_fn, started_at=started_at)
            with kb.write_txn(committed):
                kb._append_event(committed, task_id, "reclaim_worker_termination", report, run_id=run_id)
            kb._clear_failure_counter(committed, task_id)

        edit.on_commit.append(finish_reclaim)
    return True


def reassign_task(
    conn: sqlite3.Connection, task_id: str, profile: Optional[str], *, reclaim_first: bool = False,
    reason: Optional[str] = None,
) -> bool:
    """Reassign (None unassigns); a running task is refused unless
    ``reclaim_first`` releases its claim — the "this profile's model is broken" path."""
    from hermes_cli import kanban_db as kb

    if reclaim_first:
        # Safe to call even if nothing to reclaim.
        kb.reclaim_task(conn, task_id, reason=reason or "reassign")
    # assign_task handles its own txn + the still-running guard.
    try:
        return kb.assign_task(conn, task_id, profile)
    except RuntimeError:
        # Task is still running and reclaim_first was False; caller
        # needs to decide whether to retry with reclaim.
        return False
