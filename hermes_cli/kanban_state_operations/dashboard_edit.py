"""Compose an enabled Dashboard's generic edit in one Kanban write transaction."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import logging
import os
from pathlib import Path
import sqlite3

from hermes_cli.kanban_state_operations import dashboard_triage_release as release

logger = logging.getLogger(__name__)


@dataclass
class _EditTransaction:
    connection: sqlite3.Connection
    on_commit: list[Callable[[sqlite3.Connection], None]] = field(default_factory=list)
    on_rollback: list[Callable[[], None]] = field(default_factory=list)


_current: ContextVar[_EditTransaction | None] = ContextVar("dashboard_edit_transaction", default=None)


def current_edit(conn: sqlite3.Connection) -> _EditTransaction | None:
    operation = _current.get()
    return operation if operation is not None and operation.connection is conn else None


def after_commit(conn: sqlite3.Connection, effect: Callable[[sqlite3.Connection], None]) -> None:
    operation = current_edit(conn)
    if operation is None:
        effect(conn)
    else:
        operation.on_commit.append(effect)


def discard_artifacts_on_edit_rollback(conn: sqlite3.Connection, paths: tuple[Path, ...]) -> None:
    operation = current_edit(conn)
    if operation is not None and paths:
        from hermes_cli import kanban_db as kb

        operation.on_rollback.append(lambda: kb._discard_staged_copies(list(paths), paths[0].parent))


def _reject_active_hold(conn: sqlite3.Connection, task_id: str) -> None:
    if conn.execute(
        "SELECT 1 FROM dashboard_triage_holds WHERE task_id = ? AND ended_by IS NULL", (task_id,),
    ).fetchone():
        raise release.ActiveHoldConflict()


@contextmanager
def generic_task_edit(
    ordinary: sqlite3.Connection, board: str, task_id: str, *, protected_fields: bool,
) -> Iterator[sqlite3.Connection]:
    from hermes_cli import kanban_db_connect as kbc

    if not protected_fields:
        yield ordinary
        return
    if os.name != "posix":
        _reject_active_hold(ordinary, task_id)
        yield ordinary
        return
    with release.board_lock(board) as database:
        config = release.optional_admin_config(board)
        if config is None or not config.enrollment_enabled or config.database != database:
            _reject_active_hold(ordinary, task_id)
            yield ordinary
            return
        physical = kbc._main_db_file(ordinary)
        if physical is None or Path(physical).resolve() != database:
            raise release.ReleaseConflict("Generic Dashboard edit reached an ambiguous board")
        with kbc._protected_connection(database, operation="dashboard_triage_edit") as private:
            operation = _EditTransaction(private)
            token = _current.set(operation)
            try:
                with kbc.write_txn(private):
                    release._board_identity(private, board, config.board_instance)
                    _reject_active_hold(private, task_id)
                    yield private
            except BaseException:
                for cleanup in reversed(operation.on_rollback):
                    cleanup()
                raise
            finally:
                _current.reset(token)
    for effect in operation.on_commit:
        try:
            effect(ordinary)
        except Exception:
            logger.exception("Post-commit Dashboard task edit effect failed")



def record_pending_reclaim(conn, task_id, run_id, worker_pid, previous_claim, worker_started_at) -> None:
    conn.execute(
        "INSERT INTO dashboard_triage_pending_reclaims VALUES (?, ?, ?, ?, ?)",
        (task_id, run_id, worker_pid, previous_claim, worker_started_at),
    )


def resume_pending_reclaim(conn: sqlite3.Connection, task_id: str, signal_fn=None) -> bool:
    from hermes_cli.kanban_db_connect import _table_exists

    if not _table_exists(conn, "dashboard_triage_pending_reclaims"):
        return False
    exists = conn.execute(
        "SELECT 1 FROM dashboard_triage_pending_reclaims WHERE task_id = ?", (task_id,),
    ).fetchone()
    if exists is None:
        return False
    after_commit(conn, lambda committed: finish_pending_reclaim(committed, task_id, signal_fn))
    return True


def finish_pending_reclaim(conn: sqlite3.Connection, task_id: str, signal_fn=None) -> None:
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc

    row = conn.execute(
        """SELECT run_id, worker_pid, previous_claim, worker_started_at
           FROM dashboard_triage_pending_reclaims WHERE task_id = ?""",
        (task_id,),
    ).fetchone()
    if row is None:
        return
    database = kbc._main_db_file(conn)
    if not database:
        raise release.ReleaseConflict("Pending Dashboard reassignment requires a physical database")
    report = kb._terminate_reclaimed_worker(
        row["worker_pid"], row["previous_claim"], signal_fn=signal_fn, started_at=row["worker_started_at"],
    )
    if row["worker_pid"] is not None and not report.get("terminated"):
        logger.warning("Dashboard reclaim remains pending for %s until its previous worker exits", task_id)
        return
    with kbc._protected_connection(database, operation="dashboard_triage_reclaim") as writer:
        writer.execute("BEGIN IMMEDIATE")
        deleted = writer.execute(
            "DELETE FROM dashboard_triage_pending_reclaims WHERE task_id = ? AND previous_claim IS ? AND run_id IS ?",
            (task_id, row["previous_claim"], row["run_id"]),
        )
        if deleted.rowcount:
            kb._append_event(writer, task_id, "reclaim_worker_termination", report, run_id=row["run_id"])
            writer.execute(
                "UPDATE tasks SET consecutive_failures = 0, last_failure_error = NULL WHERE id = ?", (task_id,),
            )
        writer.commit()
