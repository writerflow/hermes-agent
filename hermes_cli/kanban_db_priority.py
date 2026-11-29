"""Guarded (compare-and-set) priority write for the Kanban database (WRI-2670).

Contract: WRI-2660 R3. The write is one ``BEGIN IMMEDIATE`` transaction that checks, in order:
the physical identity of the board file on the writing connection, the op-id replay record, the
task row, the ``priority``/``status`` predicate and the caller's authority snapshot. Only then does
it update the priority and append the ``reprioritized`` event. Any other writer (``edit``, ``link``,
raw SQL) commits strictly before or after, because SQLite admits one writer per file.

The board identity check never ``open()``s the database file or its sidecars. Closing a second
descriptor on a SQLite file cancels the process's POSIX locks (see ``kanban_db_connect``,
``_check_file_length_invariant``), so only ``realpath``, ``readlink``, ``stat`` and a directory
listing of ``/proc/self/fd`` are used. The check is Linux only: where ``/proc/self/fd`` cannot be
listed the write is refused as ``unverifiable``, never accepted unchecked.
"""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass
from typing import Any, Optional

from hermes_cli.kanban_db import _append_event, notify_task_updated
from hermes_cli.kanban_db_connect import _main_db_file, write_txn

SNAPSHOT_SCHEMA = "hermes.kanban.priority_authority/1"
ANCESTOR_LIMIT = 1000
SNAPSHOT_KEYS = ("card", "ancestors", "links", "children")

_CARD_COLUMNS = "id, title, body, status, priority, assignee"
_ANCESTOR_COLUMNS = "id, title, body, status, priority"
_FD_DIR = "/proc/self/fd"


class AuthorityLimitError(Exception):
    """The ancestor closure holds more than ``ANCESTOR_LIMIT`` tasks."""


class CommitUnknown(Exception):
    """COMMIT (or what follows it inside the transaction wrapper) failed: the outcome is unknown."""


@dataclass(frozen=True)
class BoardExpect:
    """The board identity the caller bound: scope UUID and ``(realpath, st_dev, st_ino)``."""

    scope: str
    path: str
    dev: int
    ino: int


@dataclass(frozen=True)
class SetPriorityRequest:
    task_id: str
    priority: int
    expect_priority: int
    expect_status: Optional[str]
    op_id: str
    author: str
    authority: dict
    board: BoardExpect


@dataclass
class SetPriorityResult:
    outcome: str
    task_id: str
    op_id: str
    from_priority: Any
    to_priority: Any
    board_file: dict
    current: Optional[dict] = None
    authority_diff: tuple[str, ...] = ()
    identity_diff: tuple[str, ...] = ()
    event_id: Optional[int] = None
    replayed: bool = False
    wrote: bool = False


# --------------------------------------------------------------------------------------------
# Authority snapshot (R3 3.1)
# --------------------------------------------------------------------------------------------


def priority_authority_snapshot(conn: sqlite3.Connection, task_id: str) -> Optional[dict]:
    """Read-only projection of everything the re-ranker classified from, or ``None`` if the task
    does not exist. Raises ``AuthorityLimitError`` past ``ANCESTOR_LIMIT`` ancestors."""
    card = conn.execute(f"SELECT {_CARD_COLUMNS} FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if card is None:
        return None
    seen = {task_id}
    stack = [task_id]
    ancestors: list[tuple] = []
    links: list[tuple[str, str]] = []
    while stack:
        current = stack.pop()
        for parent_id, child_id in conn.execute(
            "SELECT parent_id, child_id FROM task_links WHERE child_id = ?", (current,)
        ).fetchall():
            links.append((parent_id, child_id))
            if parent_id in seen:
                continue
            seen.add(parent_id)
            row = conn.execute(
                f"SELECT {_ANCESTOR_COLUMNS} FROM tasks WHERE id = ?", (parent_id,)
            ).fetchone()
            if row is None:  # a missing parent row is neither listed nor expanded
                continue
            ancestors.append(tuple(row))
            if len(ancestors) > ANCESTOR_LIMIT:
                raise AuthorityLimitError(f"more than {ANCESTOR_LIMIT} ancestors")
            stack.append(parent_id)
    children = conn.execute(
        "SELECT t.id, t.status FROM task_links l JOIN tasks t ON t.id = l.child_id "
        "WHERE l.parent_id = ? ORDER BY t.id",
        (task_id,),
    ).fetchall()
    return {
        "schema": SNAPSHOT_SCHEMA,
        "card": dict(zip(("id", "title", "body", "status", "priority", "assignee"), tuple(card))),
        "ancestors": [
            dict(zip(("id", "title", "body", "status", "priority"), row))
            for row in sorted(ancestors, key=lambda r: r[0])
        ],
        "links": [list(pair) for pair in sorted(set(links))],
        "children": [{"id": r[0], "status": r[1]} for r in children],
    }


def _authority_diff(conn: sqlite3.Connection, task_id: str, expected: dict) -> list[str]:
    try:
        projected = priority_authority_snapshot(conn, task_id)
    except AuthorityLimitError:
        return ["limit"]
    current = json.loads(json.dumps(projected, allow_nan=False))
    return [key for key in SNAPSHOT_KEYS if current.get(key) != expected.get(key)]


# --------------------------------------------------------------------------------------------
# Physical board identity (R3 3.2 step 1 and the post-COMMIT re-check)
# --------------------------------------------------------------------------------------------


def _scope_of(conn: sqlite3.Connection) -> Optional[str]:
    try:
        row = conn.execute("SELECT board_scope_id FROM kanban_board_identity LIMIT 1").fetchone()
    except sqlite3.Error:
        return None
    return row[0] if row else None


def _physical_identity(conn: sqlite3.Connection, expect: BoardExpect) -> tuple[list[str], dict]:
    """``path``, ``path_inode``, ``fd_inode``, ``no_fd`` and ``unverifiable`` failures plus what
    was observed. Uses ``realpath``/``readlink``/``stat``/``listdir`` only (never ``open``)."""
    diff: list[str] = []
    observed: dict = {"path": None, "dev": None, "ino": None}
    main_file = _main_db_file(conn)
    real = os.path.realpath(main_file) if main_file else None
    observed["path"] = real
    if real != expect.path:
        diff.append("path")
    try:
        st = os.stat(expect.path)
    except OSError:
        diff.append("path_inode")
    else:
        observed["dev"], observed["ino"] = st.st_dev, st.st_ino
        if (st.st_dev, st.st_ino) != (expect.dev, expect.ino):
            diff.append("path_inode")
    try:
        names = os.listdir(_FD_DIR)
    except OSError:
        diff.append("unverifiable")
        return sorted(set(diff)), observed
    matched = 0
    wrong = False
    for name in names:
        link = f"{_FD_DIR}/{name}"
        try:
            target = os.readlink(link)
        except OSError:  # closed meanwhile (for example the directory listing's own descriptor)
            continue
        if target not in (expect.path, expect.path + " (deleted)"):
            continue
        try:
            fst = os.stat(link)
        except OSError:
            continue
        matched += 1
        if (fst.st_dev, fst.st_ino) != (expect.dev, expect.ino):
            wrong = True
    if matched == 0:
        diff.append("no_fd")
    elif wrong:
        diff.append("fd_inode")
    return sorted(set(diff)), observed


def board_identity_check(conn: sqlite3.Connection, expect: BoardExpect) -> tuple[list[str], dict]:
    """Run once per write, after ``BEGIN IMMEDIATE`` and before any other read.

    Returns ``(identity_diff, observed)``; an empty diff means the connection writes the bound
    file. ``observed`` carries ``scope``, ``path``, ``dev`` and ``ino`` (``None`` when unreadable).
    """
    diff, observed = _physical_identity(conn, expect)
    observed["scope"] = _scope_of(conn)
    if observed["scope"] != expect.scope:
        diff.append("scope")
    return sorted(set(diff)), observed


def post_commit_identity_ok(conn: sqlite3.Connection, expect: BoardExpect) -> bool:
    """After COMMIT: is the file still the bound one (``path_inode`` and ``fd_inode``)?"""
    diff, _ = _physical_identity(conn, expect)
    return not diff


# --------------------------------------------------------------------------------------------
# The write
# --------------------------------------------------------------------------------------------


def _board_file(expect: BoardExpect) -> dict:
    return {"path": expect.path, "dev": str(expect.dev), "ino": str(expect.ino)}


def _observed_board_file(observed: dict) -> dict:
    dev, ino = observed.get("dev"), observed.get("ino")
    return {
        "path": observed.get("path"),
        "dev": None if dev is None else str(dev),
        "ino": None if ino is None else str(ino),
    }


def _find_replay(conn: sqlite3.Connection, req: SetPriorityRequest) -> Optional[tuple[int, dict]]:
    rows = conn.execute(
        "SELECT id, payload FROM task_events WHERE task_id = ? AND kind = 'reprioritized' "
        "ORDER BY id",
        (req.task_id,),
    ).fetchall()
    for event_id, raw in rows:
        try:
            payload = json.loads(raw) if raw else {}
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict) and payload.get("op_id") == req.op_id:
            return int(event_id), payload
    return None


def _write_priority_and_event(conn: sqlite3.Connection, req: SetPriorityRequest) -> Optional[int]:
    """Steps 7 and 8. Returns the new event id, or ``None`` if the guarded UPDATE matched no row."""
    sql = "UPDATE tasks SET priority = ? WHERE id = ? AND priority = ?"
    params: list[Any] = [req.priority, req.task_id, req.expect_priority]
    if req.expect_status is not None:
        sql += " AND status = ?"
        params.append(req.expect_status)
    if conn.execute(sql, params).rowcount != 1:
        return None
    _append_event(
        conn,
        req.task_id,
        "reprioritized",
        {
            "priority": req.priority,
            "from": req.expect_priority,
            "op_id": req.op_id,
            "author": req.author,
            "via": "set-priority",
        },
    )
    return int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])


def _apply(conn: sqlite3.Connection, req: SetPriorityRequest) -> SetPriorityResult:
    def result(outcome: str, **kw: Any) -> SetPriorityResult:
        kw.setdefault("board_file", _board_file(req.board))
        return SetPriorityResult(
            outcome=outcome, task_id=req.task_id, op_id=req.op_id,
            from_priority=req.expect_priority, to_priority=req.priority, **kw,
        )

    diff, observed = board_identity_check(conn, req.board)  # 1: exactly one call per write
    if diff:
        return result("board_mismatch", identity_diff=tuple(diff),
                      board_file=_observed_board_file(observed))
    replay = _find_replay(conn, req)  # 2
    if replay is not None:
        event_id, payload = replay
        if payload.get("from") == req.expect_priority and payload.get("priority") == req.priority:
            row = conn.execute("SELECT priority, status FROM tasks WHERE id = ?",
                               (req.task_id,)).fetchone()
            current = None if row is None else {"priority": row[0], "status": row[1]}
            return result("applied", event_id=event_id, replayed=True, current=current)
        return result("op_id_reused")
    row = conn.execute("SELECT priority, status FROM tasks WHERE id = ?", (req.task_id,)).fetchone()
    if row is None:  # 3
        return result("not_found")
    current = {"priority": row[0], "status": row[1]}
    if row[0] != req.expect_priority or (
        req.expect_status is not None and row[1] != req.expect_status
    ):  # 4
        return result("conflict", current=current)
    authority = _authority_diff(conn, req.task_id, req.authority)  # 5
    if authority:
        return result("guard_refused", current=current, authority_diff=tuple(authority))
    if req.priority == req.expect_priority:  # 6
        return result("noop", current=current)
    event_id = _write_priority_and_event(conn, req)  # 7, 8
    if event_id is None:
        return result("conflict", current=current)
    return result("applied", event_id=event_id, wrote=True,
                  current={"priority": req.priority, "status": row[1]})


def set_priority(conn: sqlite3.Connection, req: SetPriorityRequest) -> SetPriorityResult:
    """Run the guarded write. A failure before the body finishes (including a busy ``BEGIN``)
    propagates unchanged and means nothing was written. A failure after the body finished is the
    COMMIT phase and raises ``CommitUnknown``: the write may or may not be durable."""
    outcome: Optional[SetPriorityResult] = None
    body_finished = False
    try:
        with write_txn(conn):
            outcome = _apply(conn, req)
            body_finished = True
    except Exception as exc:
        if body_finished:
            raise CommitUnknown(str(exc)) from exc
        raise
    assert outcome is not None
    return outcome
