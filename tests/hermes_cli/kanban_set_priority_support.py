"""Shared helpers for the ``hermes kanban set-priority`` tests (WRI-2670).

Everything here runs against a temporary board: ``HERMES_HOME``, ``HERMES_KANBAN_HOME`` and
``HERMES_KANBAN_DB`` all point under ``tmp_path``, never at ``~/.hermes``. The product modules are
imported lazily so that, on a base without the feature, each test fails on its own instead of the
whole file failing at collection.
"""

from __future__ import annotations

import argparse
import importlib
import io
import json
import os
import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import pytest

from tests.waiting import wait_until

ROOT = Path(__file__).parents[2]
FIXTURE_DIR = Path(__file__).parent / "fixtures" / "priority_authority"
ENTRY_SCRIPT = Path(__file__).parent / "kanban_set_priority_entry.py"
SCHEMA_RESULT = "hermes.kanban.set_priority/1"


def prio():
    """The new core module (lazy import)."""
    return importlib.import_module("hermes_cli.kanban_db_priority")


def prio_cli():
    """The new CLI glue module (lazy import)."""
    return importlib.import_module("hermes_cli.kanban_priority_cli")


def clean_env(home: Path, db: Path) -> dict[str, str]:
    """Environment for a child ``hermes`` process: temp board, no worker or delegation markers."""
    env = os.environ.copy()
    for name in list(env):
        if name.startswith(("HERMES_KANBAN_", "HERMES_DELEGATED")) or name in (
            "HERMES_PROFILE", "HERMES_SESSION_ID", "HERMES_AGENT",
        ):
            env.pop(name)
    env["HERMES_HOME"] = str(home)
    env["HERMES_KANBAN_HOME"] = str(home)
    env["HERMES_KANBAN_DB"] = str(db)
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    return env


@dataclass
class Board:
    """A temp board with a real initialized kanban DB."""

    home: Path
    db: Path

    # -- raw sqlite access (never the product code under test) -------------------------------

    def sql(self, query: str, params: tuple = ()) -> list[sqlite3.Row]:
        conn = sqlite3.connect(self.db, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(query, params).fetchall()
            conn.commit()
            return rows
        finally:
            conn.close()

    def scope(self) -> str:
        return self.sql("SELECT board_scope_id FROM kanban_board_identity")[0][0]

    def task(self, task_id: str) -> sqlite3.Row:
        return self.sql("SELECT * FROM tasks WHERE id=?", (task_id,))[0]

    def priority(self, task_id: str):
        return self.task(task_id)["priority"]

    def events(self, task_id: str, kind: str = "reprioritized") -> list[dict]:
        rows = self.sql(
            "SELECT id, payload FROM task_events WHERE task_id=? AND kind=? ORDER BY id",
            (task_id, kind),
        )
        return [{"id": r["id"], **(json.loads(r["payload"]) if r["payload"] else {})} for r in rows]

    def max_event_id(self) -> int:
        return self.sql("SELECT COALESCE(MAX(id),0) FROM task_events")[0][0]

    # -- product helpers used only to arrange fixtures ---------------------------------------

    def create(self, title: str = "card", *, priority: int = 5, status: str = "ready",
               parents: tuple[str, ...] = (), body: Optional[str] = None,
               assignee: Optional[str] = None) -> str:
        from hermes_cli import kanban_db as kb
        from hermes_cli import kanban_db_connect as kbc

        with kbc.connect_closing() as conn:
            task_id = kb.create_task(
                conn, title=title, body=body, priority=priority, parents=parents,
                assignee=assignee,
            )
        self.sql("UPDATE tasks SET status=? WHERE id=?", (status, task_id))
        return task_id

    def set_status(self, task_id: str, status: str) -> None:
        self.sql("UPDATE tasks SET status=? WHERE id=?", (status, task_id))

    def identity(self) -> tuple[str, str, str]:
        """``(realpath, dev, ino)`` of the board file, decimal strings (what Office binds)."""
        real = os.path.realpath(self.db)
        st = os.stat(real)
        return real, str(st.st_dev), str(st.st_ino)

    def snapshot(self, task_id: str) -> dict:
        conn = sqlite3.connect(self.db, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            snap = prio().priority_authority_snapshot(conn, task_id)
        finally:
            conn.close()
        assert snap is not None
        return json.loads(json.dumps(snap))

    def argv(self, task_id: str, *, priority: int, expect_priority: Optional[int] = None,
             expect_status: Optional[str] = "ready", op_id: str = "op-1",
             author: str = "office-rerank", scope: Optional[str] = None,
             identity: Optional[tuple[str, str, str]] = None, authority: str = "-",
             board: str = "default") -> list[str]:
        path, dev, ino = identity or self.identity()
        if expect_priority is None:
            expect_priority = int(self.priority(task_id))
        out = [
            "--board", board, "set-priority", task_id,
            "--expect-board-scope", scope or self.scope(),
            "--expect-board-path", path, "--expect-board-dev", dev, "--expect-board-ino", ino,
            "--expect-priority", str(expect_priority),
        ]
        if expect_status is not None:
            out += ["--expect-status", expect_status]
        out += [
            "--expect-authority", authority, "--priority", str(priority),
            "--op-id", op_id, "--author", author, "--json",
        ]
        return out


def parse_kanban(argv: list[str]) -> argparse.Namespace:
    from hermes_cli.kanban_parser import build_parser

    top = argparse.ArgumentParser(prog="hermes")
    build_parser(top.add_subparsers(dest="command"))
    return top.parse_args(["kanban", *argv])


class _FakeStdin:
    def __init__(self, data: bytes):
        self.buffer = io.BytesIO(data)

    def read(self, *a):
        return self.buffer.read(*a).decode("utf-8")


def run_cli(monkeypatch, capsys, argv: list[str], stdin: Optional[Any] = None):
    """Run ``hermes kanban <argv>`` in-process through the real dispatcher.

    Returns ``(rc, stdout, stderr)``. ``stdin`` may be a dict (JSON-encoded), str or bytes.
    """
    from hermes_cli import kanban as kc

    if isinstance(stdin, dict):
        stdin = json.dumps(stdin)
    if isinstance(stdin, str):
        stdin = stdin.encode("utf-8")
    monkeypatch.setattr(sys, "stdin", _FakeStdin(stdin or b""))
    try:
        ns = parse_kanban(argv)
    except SystemExit as exc:  # argparse usage error
        err = capsys.readouterr()
        return int(exc.code or 0), err.out, err.err
    rc = kc.kanban_command(ns)
    cap = capsys.readouterr()
    return rc, cap.out, cap.err


def one_json(out: str) -> dict:
    """Exactly one JSON object on stdout; anything else fails the test."""
    assert out.strip(), "stdout is empty"
    obj = json.loads(out)
    assert isinstance(obj, dict)
    assert obj["schema"] == SCHEMA_RESULT
    return obj


def run_child(board: Board, argv: list[str], stdin: Optional[dict] = None, *,
              extra_env: Optional[dict] = None, entry: bool = False, timeout: int = 60
              ) -> subprocess.CompletedProcess:
    """Real ``hermes kanban`` process (``python -m hermes_cli.main``) or the test entry script."""
    env = clean_env(board.home, board.db)
    env.update(extra_env or {})
    cmd = ([sys.executable, str(ENTRY_SCRIPT)] if entry else [sys.executable, "-m", "hermes_cli.main"])
    return subprocess.run(
        [*cmd, "kanban", *argv], cwd=ROOT, env=env, input=json.dumps(stdin) if stdin else "",
        capture_output=True, text=True, timeout=timeout, check=False,
    )


ACTIVE: list[subprocess.Popen] = []  # children of the running test; a board fixture clears it


def spawn_child(board: Board, argv: list[str], stdin: Optional[dict], extra_env: dict
                ) -> subprocess.Popen:
    """Test entry script child, stdin already written and closed, not yet finished."""
    env = clean_env(board.home, board.db)
    env.update(extra_env)
    proc = subprocess.Popen(
        [sys.executable, str(ENTRY_SCRIPT), "kanban", *argv], cwd=ROOT, env=env,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    ACTIVE.append(proc)
    assert proc.stdin is not None
    proc.stdin.write(json.dumps(stdin) if stdin else "")
    proc.stdin.close()
    return proc


def graph(board: Board) -> dict[str, str]:
    """grandparent -> parent -> card -> child, all ready."""
    gp = board.create("grandparent", priority=1)
    p = board.create("parent", priority=2, parents=(gp,))
    card = board.create("card", priority=5, parents=(p,), body="card body", assignee="owen")
    child = board.create("child", priority=3, parents=(card,))
    for tid in (gp, p, card, child):
        board.set_status(tid, "ready")
    return {"gp": gp, "p": p, "card": card, "child": child}


COMPETING = {
    "card-title": (lambda b, g: b.sql("UPDATE tasks SET title='changed' WHERE id=?", (g["card"],)),
                   ["card"]),
    "card-body": (lambda b, g: b.sql("UPDATE tasks SET body='changed' WHERE id=?", (g["card"],)),
                  ["card"]),
    "card-assignee": (lambda b, g: b.sql("UPDATE tasks SET assignee='mark' WHERE id=?", (g["card"],)),
                      ["card"]),
    "parent-link-added": (
        lambda b, g: b.sql("INSERT INTO task_links(parent_id, child_id) VALUES (?, ?)",
                           (b.create("new parent"), g["card"])),
        ["ancestors", "links"]),
    "parent-link-removed": (
        lambda b, g: b.sql("DELETE FROM task_links WHERE parent_id=? AND child_id=?",
                           (g["p"], g["card"])),
        ["ancestors", "links"]),
    "grandparent-title": (
        lambda b, g: b.sql("UPDATE tasks SET title='changed' WHERE id=?", (g["gp"],)), ["ancestors"]),
    "direct-parent-status": (
        lambda b, g: b.sql("UPDATE tasks SET status='review' WHERE id=?", (g["p"],)), ["ancestors"]),
    "direct-child-status": (
        lambda b, g: b.sql("UPDATE tasks SET status='blocked' WHERE id=?", (g["child"],)), ["children"]),
}


LONG_BUSY_MS = "120000"


def seam(target: str, when: str, *, nth: int | None = None, signal: Path | None = None,
         wait: Path | None = None, actions: list[dict] | None = None,
         count_file: Path | None = None) -> dict:
    spec: dict = {"target": target, "when": when}
    for key, val in (("nth", nth), ("signal", signal), ("wait", wait), ("count_file", count_file)):
        if val is not None:
            spec[key] = str(val) if isinstance(val, Path) else val
    if actions:
        spec["actions"] = actions
    return spec


def seam_env(seams: list[dict], **extra: str) -> dict[str, str]:
    return {"WRI2670_SEAMS": json.dumps(seams), "HERMES_KANBAN_BUSY_TIMEOUT_MS": LONG_BUSY_MS,
            **extra}


def seen(path: Path) -> bool:
    return path.exists()


def wait_signal(path: Path, what: str) -> None:
    def ready() -> bool:
        if seen(path):
            return True
        for proc in ACTIVE:  # a child that died before the seam fails fast with its stderr
            if proc.returncode not in (None, 0):
                _, err = proc.communicate()
                pytest.fail(f"child exited {proc.returncode} while waiting for {what}: {err[-600:]}")
        return False

    wait_until(ready, timeout=60, what=what)


def count(path: Path) -> int:
    return len(path.read_text().splitlines()) if path.exists() else 0


def finish(proc: subprocess.Popen, timeout: int = 90) -> tuple[int, str, str]:
    out, err = proc.communicate(timeout=timeout)
    return proc.returncode, out, err


def still_blocked(proc: subprocess.Popen) -> None:
    """The child has not finished: it is held behind a lock (a bounded negative check)."""
    with pytest.raises(subprocess.TimeoutExpired):
        proc.wait(timeout=2)


CONNECT = "hermes_cli.kanban_db_connect:connect"
WRITE_TXN = "hermes_cli.kanban_db_priority:write_txn"
IDENTITY = "hermes_cli.kanban_db_priority:board_identity_check"
POST_IDENTITY = "hermes_cli.kanban_db_priority:post_commit_identity_ok"
WRITE_STEP = "hermes_cli.kanban_db_priority:_write_priority_and_event"
