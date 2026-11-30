"""Dispatcher-owned placement records for the exact Kanban board claim."""

from __future__ import annotations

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

    def guard(self, *, event: tuple[str, dict] | None = None):
        """Guard a short gate write or save a placement event on the current claim."""
        # Board storage imports the dispatcher during initialization.
        from hermes_cli.kanban_db_connect import guard_worker_placement

        return guard_worker_placement(self.board_db, self.task, event=event)

    def record_intent(self, data: dict) -> None:
        self._record("scope_placement_intent", data)

    def record_verified(self, data: dict) -> None:
        # Verification is not a statement that the gate opened or that the
        # worker entered its payload. The dispatcher still owns that decision.
        self._record("scope_placement_verified", data)

    def _record(self, kind: str, data: dict) -> None:
        with self.guard(event=(kind, data)):
            pass
