"""Dispatcher-owned placement records for the exact Kanban board claim."""

from __future__ import annotations

import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from hermes_cli.kanban_db import Task


@dataclass(frozen=True)
class KanbanWorkerPlacement:
    board_db: Path
    task: Task

    @property
    def owner(self) -> dict:
        return {"role": "kanban_worker", "board_db": str(self.board_db),
                "task_id": self.task.id, "run_id": self.task.current_run_id}

    @contextmanager
    def guard(self):
        """Exclude a claim change through one private gate write, not a manager wait."""
        from hermes_cli import kanban_db as kb

        task = self.task
        kb._assert_not_delegated_child_mutation(str(self.board_db))
        try:
            # Open the already initialized board. Do not create a replacement
            # or wait on a busy writer while the launcher is held.
            with closing(sqlite3.connect(self.board_db.as_uri() + "?mode=rw", uri=True, timeout=0)) as conn:
                conn.execute("PRAGMA synchronous=FULL")
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT 1 FROM tasks t JOIN task_runs r ON r.id=t.current_run_id AND r.task_id=t.id "
                    "WHERE t.id=? AND r.id=? AND t.claim_lock=? AND r.claim_lock=t.claim_lock "
                    "AND t.status='running' AND r.status='running' AND r.ended_at IS NULL "
                    "AND t.claim_expires>? AND t.worker_pid IS NULL AND r.worker_pid IS NULL",
                    (task.id, task.current_run_id, task.claim_lock, int(time.time())),
                ).fetchone()
                if not row:
                    raise OSError("Kanban worker claim is no longer current")
                yield conn
                # Gate checks close with no changes. Event writers commit
                # before the corresponding gate can open.
        except sqlite3.Error as exc:
            raise OSError("Kanban worker claim could not be recorded or checked") from exc

    def record_intent(self, data: dict) -> None:
        self._record("scope_placement_intent", data)

    def record_verified(self, data: dict) -> None:
        # Verification is not a statement that the gate opened or that the
        # worker entered its payload. The dispatcher still owns that decision.
        self._record("scope_placement_verified", data)

    def _record(self, kind: str, data: dict) -> None:
        from hermes_cli import kanban_db as kb

        with self.guard() as conn:
            kb._append_event(conn, self.task.id, kind, {**data, "claim_lock": self.task.claim_lock},
                             run_id=self.task.current_run_id)
            conn.commit()
