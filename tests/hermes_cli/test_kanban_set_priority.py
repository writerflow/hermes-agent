"""``hermes kanban set-priority``: guarded priority write (WRI-2670, contract WRI-2660 R3).

In-process behaviour tests on a temporary board. Real-process races are in
``test_kanban_set_priority_concurrency.py``, board replacement in
``test_kanban_set_priority_replacement.py``.

Every board here lives under ``tmp_path`` (``HERMES_HOME``, ``HERMES_KANBAN_HOME`` and
``HERMES_KANBAN_DB`` are all explicit); nothing touches ``~/.hermes``. Per-test fixture cost is
high in this suite, so related cases share one board inside a single test and say which plan ID
they cover.

On a base without the feature every test fails (``set-priority`` is not a command).
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Callable

import pytest

from tests.hermes_cli.kanban_set_priority_support import (
    COMPETING, FIXTURE_DIR, Board, graph, one_json, parse_kanban, prio, prio_cli, run_cli,
    run_child,
)


@pytest.fixture
def board(tmp_path, monkeypatch) -> Board:
    home = tmp_path / "home"
    home.mkdir()
    db = home / "kanban.db"
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db))
    monkeypatch.delenv("HERMES_KANBAN_BOARD", raising=False)
    monkeypatch.delenv("HERMES_DELEGATED_CHILD_CONTEXT", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    from hermes_cli import kanban_db as kb

    kb.init_db()
    return Board(home, db)


@pytest.fixture
def go(board, monkeypatch, capsys):
    """``go(task, priority=..., **argv_kw)`` -> ``(rc, json_or_None, out, err)``."""

    def _go(task_id, *, priority, snapshot=None, **kw):
        snap = snapshot if snapshot is not None else board.snapshot(task_id)
        argv = board.argv(task_id, priority=priority, **kw)
        rc, out, err = run_cli(monkeypatch, capsys, argv, snap)
        obj = one_json(out) if out.strip() else None
        return rc, obj, out, err

    return _go


def _stdin(monkeypatch, data: dict) -> None:
    monkeypatch.setattr(sys, "stdin", type("S", (), {"buffer": io.BytesIO(json.dumps(data).encode())})())


# --------------------------------------------------------------------------------------------
# Outcomes
# --------------------------------------------------------------------------------------------


def test_applied_writes_one_update_and_one_event(board, go):
    """T-OK."""
    t = board.create(priority=5)
    before = board.max_event_id()
    rc, res, _, _ = go(t, priority=900, op_id="op-ok", author="office-rerank")
    assert rc == 0
    assert res["outcome"] == "applied"
    assert (res["from"], res["to"], res["replayed"]) == (5, 900, False)
    assert res["authority_diff"] == [] and res["identity_diff"] == []
    path, dev, ino = board.identity()
    assert res["board_file"] == {"path": path, "dev": dev, "ino": ino}
    assert res["board_scope_id"] == board.scope()
    assert board.priority(t) == 900
    events = board.events(t)
    assert len(events) == 1
    assert events[0]["priority"] == 900 and events[0]["from"] == 5
    assert events[0]["op_id"] == "op-ok" and events[0]["author"] == "office-rerank"
    assert events[0]["via"] == "set-priority"
    assert events[0]["id"] > before and res["event_id"] == events[0]["id"]


def test_noop_and_optional_status(board, go):
    """T-NOOP; ``--expect-status`` is optional in the core."""
    t = board.create(priority=5)
    rc, res, _, _ = go(t, priority=5)
    assert (rc, res["outcome"], res["event_id"]) == (0, "noop", None)
    assert board.events(t) == []
    blocked = board.create(priority=5, status="blocked")
    rc, res, _, _ = go(blocked, priority=7, expect_status=None)
    assert (rc, res["outcome"]) == (0, "applied")
    assert board.priority(blocked) == 7


def test_board_identity_mismatches_refuse_without_writing(board, go):
    """T-SCOPE, wrong inode, and T-SCOPE-NOROW (identity row missing, in-process only)."""
    t = board.create()
    rc, res, _, _ = go(t, priority=9, scope="00000000-0000-4000-8000-000000000000")
    assert rc == 1 and res["outcome"] == "board_mismatch"
    assert res["identity_diff"] == ["scope"]

    path, dev, ino = board.identity()
    rc, res, _, _ = go(t, priority=900, identity=(path, dev, str(int(ino) + 1)), op_id="op-ino")
    assert (rc, res["outcome"]) == (1, "board_mismatch")
    assert "path_inode" in res["identity_diff"] and "fd_inode" in res["identity_diff"]
    assert board.priority(t) == 5 and board.events(t) == []

    p = prio()
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        "CREATE TABLE kanban_board_identity (singleton INTEGER PRIMARY KEY, board TEXT,"
        " board_scope_id TEXT NOT NULL, created_at INTEGER, identity_version INTEGER);"
    )
    expect = p.BoardExpect(scope=board.scope(), path=path, dev=int(dev), ino=int(ino))
    diff, observed = p.board_identity_check(conn, expect)
    assert "scope" in diff and observed["scope"] is None


def test_op_id_replay_rules(board, go):
    """T-REPLAY, T-REPLAY-TASK, T-REPLAY-AUTHOR (A3), T-REUSE, T-AUTH-ORDER."""
    t = board.create(priority=5)
    snap = board.snapshot(t)
    rc, first, _, _ = go(t, priority=900, op_id="op-r", author="alice", snapshot=snap)
    assert (rc, first["outcome"]) == (0, "applied")
    board.sql("UPDATE tasks SET priority=3 WHERE id=?", (t,))  # a human moved it meanwhile
    board.sql("UPDATE tasks SET title='moved' WHERE id=?", (t,))  # and the snapshot is stale too
    # T-REPLAY and T-AUTH-ORDER: replay (step 2) wins over conflict (4) and authority (5).
    # T-REPLAY-AUTHOR: a different --author with the same op-id and values still replays.
    rc, again, _, _ = go(t, priority=900, expect_priority=5, op_id="op-r", author="bob", snapshot=snap)
    assert rc == 0 and again["outcome"] == "applied" and again["replayed"] is True
    assert again["event_id"] == first["event_id"]
    assert len(board.events(t)) == 1 and board.priority(t) == 3
    # T-REUSE: same op-id, different values.
    rc, res, _, _ = go(t, priority=11, expect_priority=5, op_id="op-r", snapshot=snap)
    assert (rc, res["outcome"]) == (1, "op_id_reused")
    assert len(board.events(t)) == 1 and board.priority(t) == 3
    # T-REPLAY-TASK: the same op-id on another task is an independent write.
    other = board.create("other", priority=5)
    rc, res, _, _ = go(other, priority=9, op_id="op-r")
    assert (rc, res["outcome"], res["replayed"]) == (0, "applied", False)
    assert board.priority(other) == 9 and len(board.events(other)) == 1


def test_predicate_refusals(board, go):
    """T-CONF-P, T-CONF-S, T-NF."""
    t = board.create(priority=5)
    snap = board.snapshot(t)
    board.sql("UPDATE tasks SET priority=8 WHERE id=?", (t,))
    rc, res, _, _ = go(t, priority=900, expect_priority=5, snapshot=snap)
    assert (rc, res["outcome"]) == (1, "conflict")
    assert res["current"] == {"priority": 8, "status": "ready"}

    s = board.create(priority=5)
    snap_s = board.snapshot(s)
    board.set_status(s, "blocked")
    rc, res, _, _ = go(s, priority=900, snapshot=snap_s)
    assert (rc, res["outcome"]) == (1, "conflict")
    assert res["current"] == {"priority": 5, "status": "blocked"}
    assert board.priority(t) == 8 and board.priority(s) == 5
    assert board.events(t) == [] and board.events(s) == []

    snap["card"]["id"] = "t_missing"
    rc, res, _, _ = go("t_missing", priority=9, expect_priority=5, snapshot=snap)
    assert (rc, res["outcome"]) == (1, "not_found")
    assert res["current"] is None


# --------------------------------------------------------------------------------------------
# Authority snapshot (R3 section 3.1, step 5)
# --------------------------------------------------------------------------------------------


def test_every_competing_write_is_refused_with_its_diff(board, go):
    """T-AUTH-*: any change to a classification input refuses; nothing is written."""
    for name in sorted(COMPETING):
        g = graph(board)
        snap = board.snapshot(g["card"])
        mutate, expected_diff = COMPETING[name]
        mutate(board, g)
        rc, res, _, _ = go(g["card"], priority=900, snapshot=snap, op_id=f"op-{name}")
        assert (rc, res["outcome"]) == (1, "guard_refused"), name
        assert res["authority_diff"] == expected_diff, name
        assert board.priority(g["card"]) == 5, name
        assert board.events(g["card"]) == [], name


def test_authority_ok_limit_and_file_input(board, go, tmp_path, monkeypatch, capsys):
    """T-AUTH-OK, limit (1001 ancestors), and ``--expect-authority <file>``."""
    g = graph(board)
    rc, res, _, _ = go(g["card"], priority=900)
    assert (rc, res["outcome"]) == (0, "applied")

    t = board.create("limit card", priority=5)
    snap = board.snapshot(t)
    ids = [f"a{i:04d}" for i in range(1, 1002)]
    board.sql(
        "INSERT INTO tasks(id,title,status,priority,created_at) VALUES "
        + ",".join("(?,?,?,?,?)" for _ in ids),
        tuple(x for i in ids for x in (i, i, "done", 0, 0)),
    )
    chain = [(ids[0], t)] + [(ids[i + 1], ids[i]) for i in range(len(ids) - 1)]
    board.sql("INSERT INTO task_links(parent_id, child_id) VALUES "
              + ",".join("(?,?)" for _ in chain), tuple(x for pair in chain for x in pair))
    rc, res, _, _ = go(t, priority=900, snapshot=snap)
    assert (rc, res["outcome"]) == (1, "guard_refused") and res["authority_diff"] == ["limit"]
    assert board.priority(t) == 5

    f = board.create("file card", priority=5)
    path = tmp_path / "authority.json"
    path.write_text(json.dumps(board.snapshot(f)))
    argv = board.argv(f, priority=9, authority=str(path))
    rc, out, _ = run_cli(monkeypatch, capsys, argv, None)
    assert (rc, one_json(out)["outcome"]) == (0, "applied")


# --------------------------------------------------------------------------------------------
# COMMIT-phase and post-commit failures: exit 6, never 1 (Maya F2, F3)
# --------------------------------------------------------------------------------------------


def _commit_fails(rolled_back: bool):
    """A ``write_txn`` stand-in whose COMMIT raises: rolled back, or executed then lost."""

    @contextlib.contextmanager
    def fake(conn, *, allow_nested=False):
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except Exception:
            conn.execute("ROLLBACK")
            raise
        if rolled_back:
            conn.execute("ROLLBACK")
        else:
            conn.execute("COMMIT")
        raise sqlite3.OperationalError("disk I/O error")

    return fake


def test_commit_phase_failures_exit_6(board, go, monkeypatch):
    """T-COMMIT-FAIL, T-COMMIT-LOST, T-POSTCOMMIT, T-F2-REPLAY, T-F2-REFUSAL, T-F2-NOOP."""
    from hermes_cli import kanban_db_connect as kbc

    t = board.create(priority=5)
    snap = board.snapshot(t)
    with monkeypatch.context() as m:  # T-COMMIT-FAIL: rolled back
        m.setattr(prio(), "write_txn", _commit_fails(rolled_back=True))
        rc, _, out, _ = go(t, priority=900, snapshot=snap, op_id="c1")
        assert rc == 6 and out == "" and board.priority(t) == 5
    with monkeypatch.context() as m:  # T-COMMIT-LOST: it landed, the call still says unknown
        m.setattr(prio(), "write_txn", _commit_fails(rolled_back=False))
        rc, _, out, _ = go(t, priority=900, snapshot=snap, op_id="c2")
        assert rc == 6 and out == ""
        assert board.priority(t) == 900 and len(board.events(t)) == 1

    u = board.create(priority=5)
    snap_u = board.snapshot(u)
    with monkeypatch.context() as m:  # T-POSTCOMMIT: the length invariant raises after COMMIT

        def boom(conn):
            raise sqlite3.DatabaseError("torn-extend detected")

        m.setattr(kbc, "_check_file_length_invariant", boom)
        rc, _, out, _ = go(u, priority=900, snapshot=snap_u, op_id="c3")
        assert rc == 6 and out == "" and board.priority(u) == 900

    v = board.create(priority=5)
    snap_v = board.snapshot(v)
    assert go(v, priority=9, snapshot=snap_v, op_id="f2")[0] == 0
    with monkeypatch.context() as m:  # T-F2-REPLAY: a replay hit that then fails COMMIT is unknown
        m.setattr(prio(), "write_txn", _commit_fails(rolled_back=True))
        rc, _, out, _ = go(v, priority=9, expect_priority=5, snapshot=snap_v, op_id="f2")
        assert rc == 6 and out == ""
    w = board.create(priority=5)
    snap_w = board.snapshot(w)
    board.sql("UPDATE tasks SET priority=8 WHERE id=?", (w,))
    with monkeypatch.context() as m:  # T-F2-REFUSAL
        m.setattr(prio(), "write_txn", _commit_fails(rolled_back=True))
        rc, _, out, _ = go(w, priority=900, snapshot=snap_w, op_id="f2r")
        assert rc == 6 and out == ""
    x = board.create(priority=5)
    snap_x = board.snapshot(x)
    with monkeypatch.context() as m:  # T-F2-NOOP
        m.setattr(prio(), "write_txn", _commit_fails(rolled_back=True))
        rc, _, out, _ = go(x, priority=5, snapshot=snap_x, op_id="f2n")
        assert rc == 6 and out == ""


def test_failures_after_commit_never_reach_exit_1(board, go, monkeypatch):
    """T-F3-JSON, T-F3-PIPE, T-F3-NOTIFY, T-F3-RECHECK, and a post-commit identity mismatch."""
    def boom(*a, **k):
        raise RuntimeError("hook exploded")

    t = board.create(priority=5)
    snap = board.snapshot(t)
    with monkeypatch.context() as m:  # T-F3-JSON
        m.setattr(prio_cli(), "_encode_result", lambda result: (_ for _ in ()).throw(ValueError("x")))
        rc, _, out, _ = go(t, priority=900, snapshot=snap, op_id="j1")
        assert rc == 6 and out == "" and board.priority(t) == 900

    u = board.create(priority=5)
    snap_u = board.snapshot(u)
    with monkeypatch.context() as m:  # T-F3-NOTIFY: the outcome stays applied
        m.setattr(prio(), "notify_task_updated", boom)
        rc, res, _, err = go(u, priority=900, snapshot=snap_u, op_id="n1")
        assert (rc, res["outcome"]) == (0, "applied") and "hook exploded" in err

    v = board.create(priority=5)
    snap_v = board.snapshot(v)
    with monkeypatch.context() as m:  # T-F3-RECHECK: the helper raises
        m.setattr(prio(), "post_commit_identity_ok", lambda conn, expected: boom())
        rc, _, out, _ = go(v, priority=900, snapshot=snap_v, op_id="r1")
        assert rc == 6 and out == "" and board.priority(v) == 900

    w = board.create(priority=5)
    snap_w = board.snapshot(w)
    with monkeypatch.context() as m:  # the helper says the file changed
        m.setattr(prio(), "post_commit_identity_ok", lambda conn, expected: False)
        rc, _, out, _ = go(w, priority=900, snapshot=snap_w, op_id="r2")
        assert rc == 6 and "applied" not in out

    class Broken:
        def write(self, _s):
            raise BrokenPipeError

        def flush(self):
            raise BrokenPipeError

    z = board.create(priority=5)
    from hermes_cli import kanban as kc

    ns = parse_kanban(board.argv(z, priority=900, op_id="p1"))
    with monkeypatch.context() as m:  # T-F3-PIPE
        _stdin(m, board.snapshot(z))
        m.setattr(sys, "stdout", Broken())
        assert kc.kanban_command(ns) == 6
    assert board.priority(z) == 900


def test_busy_begin_is_not_applied_with_json(board, monkeypatch, capsys):
    """T-BUSY-BEGIN: a held write lock on an initialized connection gives exit 1 with JSON."""
    t = board.create(priority=5)
    snap = board.snapshot(t)
    monkeypatch.setenv("HERMES_KANBAN_BUSY_TIMEOUT_MS", "100")
    _stdin(monkeypatch, snap)
    ns = parse_kanban(board.argv(t, priority=900))
    cli = prio_cli()
    assert cli.prepare_set_priority(ns) is None
    holder = sqlite3.connect(board.db, timeout=5, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        rc = cli.cmd_set_priority(ns)
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    res = one_json(capsys.readouterr().out)
    assert rc == 1 and res["outcome"] == "not_applied"
    assert board.priority(t) == 5 and board.events(t) == []


def test_busy_cli_process_is_unknown_by_contract(board):
    """T-BUSY-CLI: a fresh process meets the lock in init_db: exit 1 and NO JSON. Contract R3
    section 3.3 classes exit 1 without JSON as UNKNOWN, which Office reconciles read-only."""
    t = board.create(priority=5)
    snap = board.snapshot(t)
    holder = sqlite3.connect(board.db, timeout=5, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        done = run_child(board, board.argv(t, priority=900), snap,
                         extra_env={"HERMES_KANBAN_BUSY_TIMEOUT_MS": "200"})
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert done.returncode == 1
    assert done.stdout.strip() == ""
    assert board.priority(t) == 5 and board.events(t) == []


# --------------------------------------------------------------------------------------------
# Input validation: exit 2, no JSON, the database never opened (R3 section 3)
# --------------------------------------------------------------------------------------------


def _argv_with(argv: list[str], flag: str, value: str | None) -> list[str]:
    out = list(argv)
    i = out.index(flag)
    if value is None:
        del out[i:i + 2]
    else:
        out[i + 1] = value
    return out


_BAD_FLAGS = {
    "op-id-charset": ("--op-id", "bad op id"),
    "op-id-empty": ("--op-id", ""),
    "op-id-too-long": ("--op-id", "x" * 129),
    "author-empty": ("--author", ""),
    "author-too-long": ("--author", "a" * 65),
    "author-control-char": ("--author", "bad\x07name"),
    "priority-not-int": ("--priority", "1.5"),
    "priority-too-big": ("--priority", str(2**31)),
    "priority-too-small": ("--priority", str(-(2**31) - 1)),
    "priority-plus-sign": ("--priority", "+5"),
    "expect-priority-not-int": ("--expect-priority", "x"),
    "expect-priority-too-big": ("--expect-priority", str(2**31)),
    "bad-status": ("--expect-status", "weird"),
    "bad-scope-shape": ("--expect-board-scope", "not-a-uuid"),
    "path-relative": ("--expect-board-path", "kanban.db"),
    "path-too-long": ("--expect-board-path", "/" + "a" * 4100),
    "dev-not-decimal": ("--expect-board-dev", "0x10"),
    "dev-too-many-digits": ("--expect-board-dev", "1" * 21),
    "ino-negative": ("--expect-board-ino", "-1"),
    "ino-empty": ("--expect-board-ino", ""),
    "missing-scope": ("--expect-board-scope", None),
    "missing-path": ("--expect-board-path", None),
    "missing-dev": ("--expect-board-dev", None),
    "missing-ino": ("--expect-board-ino", None),
    "missing-expect-priority": ("--expect-priority", None),
    "missing-authority": ("--expect-authority", None),
    "missing-op-id": ("--op-id", None),
    "missing-author": ("--author", None),
}


def test_bad_flags_exit_2_before_the_db_opens(board, monkeypatch, capsys):
    """T-PRE (flags): exit 2, no stdout, the board file untouched."""
    t = board.create(priority=5)
    snap = board.snapshot(t)
    before = os.stat(board.db)
    for name, (flag, value) in sorted(_BAD_FLAGS.items()):
        argv = _argv_with(board.argv(t, priority=900), flag, value)
        rc, out, _ = run_cli(monkeypatch, capsys, argv, snap)
        assert rc == 2 and out.strip() == "", name
    after = os.stat(board.db)
    assert (before.st_mtime_ns, before.st_size) == (after.st_mtime_ns, after.st_size)
    assert board.priority(t) == 5


def _bad_authority_cases() -> dict[str, Callable]:
    def mutate(fn):
        def _make(snap, task):
            snap = json.loads(json.dumps(snap))
            fn(snap, task)
            return json.dumps(snap)
        return _make

    return {
        "not-json": lambda snap, task: "not json",
        "empty": lambda snap, task: "",
        "array": lambda snap, task: "[]",
        "duplicate-key": lambda snap, task: json.dumps(snap).replace(
            '"schema"', '"schema": "x", "schema"', 1),
        "nan": lambda snap, task: json.dumps(snap).replace('"priority": 5', '"priority": NaN', 1),
        "infinity": lambda snap, task: json.dumps(snap).replace('"priority": 5', '"priority": Infinity', 1),
        "bool-priority": mutate(lambda s, t: s["card"].update(priority=True)),
        "unknown-top-key": mutate(lambda s, t: s.update(extra=1)),
        "unknown-card-key": mutate(lambda s, t: s["card"].update(extra=1)),
        "missing-card-key": mutate(lambda s, t: s["card"].pop("assignee")),
        "missing-top-key": mutate(lambda s, t: s.pop("children")),
        "wrong-schema": mutate(lambda s, t: s.update(schema="hermes.kanban.priority_authority/2")),
        "wrong-type-title": mutate(lambda s, t: s["card"].update(title=5)),
        "wrong-type-links": mutate(lambda s, t: s.update(links="x")),
        "link-wrong-arity": mutate(lambda s, t: s.update(links=[["a"]])),
        "card-id-disagrees": mutate(lambda s, t: s["card"].update(id="t_other")),
        "card-priority-disagrees": mutate(lambda s, t: s["card"].update(priority=6)),
        "card-status-disagrees": mutate(lambda s, t: s["card"].update(status="blocked")),
        "over-4-mib": lambda snap, task: json.dumps(snap) + " " * (4 * 1024 * 1024 + 1),
        "invalid-utf8": lambda snap, task: b"\xff\xfe{}",
    }


def test_invalid_authority_exits_2_and_never_opens_the_board(board, monkeypatch, capsys, tmp_path):
    """T-PRE (authority): exit 2, no stdout. The board file is made unreadable first, so an
    open attempt would surface as exit 1 ('could not initialize database'), not 2."""
    t = board.create(priority=5)
    snap = board.snapshot(t)
    argv = board.argv(t, priority=900)
    cases = _bad_authority_cases()
    missing = board.argv(t, priority=900, authority=str(tmp_path / "nope.json"))
    os.chmod(board.db, 0)
    try:
        for name, make in sorted(cases.items()):
            rc, out, _ = run_cli(monkeypatch, capsys, argv, make(snap, t))
            assert rc == 2 and out.strip() == "", name
        rc, out, _ = run_cli(monkeypatch, capsys, missing, None)
        assert rc == 2 and out.strip() == "", "missing authority file"
    finally:
        os.chmod(board.db, 0o600)
    assert board.priority(t) == 5


def test_invalid_input_creates_no_database(tmp_path, monkeypatch, capsys):
    """T-PRE: in an empty home a rejected call must not create ``kanban.db``."""
    prio_cli()  # red on a base without the feature: argparse's unknown-command exit 2 must not pass this
    home = tmp_path / "empty-home"
    home.mkdir()
    db = home / "kanban.db"
    for k, v in (("HERMES_HOME", home), ("HERMES_KANBAN_HOME", home), ("HERMES_KANBAN_DB", db)):
        monkeypatch.setenv(k, str(v))
    monkeypatch.delenv("HERMES_KANBAN_BOARD", raising=False)
    argv = [
        "--board", "default", "set-priority", "t_x",
        "--expect-board-scope", "00000000-0000-4000-8000-000000000000",
        "--expect-board-path", str(db), "--expect-board-dev", "1", "--expect-board-ino", "2",
        "--expect-priority", "5", "--expect-authority", "-", "--priority", "9",
        "--op-id", "bad op id", "--author", "x", "--json",
    ]
    rc, out, _ = run_cli(monkeypatch, capsys, argv, "{}")
    assert rc == 2 and out.strip() == ""
    assert not db.exists()


def test_delegated_child_cannot_set_priority(board):
    """T-DELEG."""
    t = board.create(priority=5)
    snap = board.snapshot(t)
    done = run_child(board, board.argv(t, priority=900), snap,
                     extra_env={"HERMES_DELEGATED_CHILD_CONTEXT": "1"})
    assert done.returncode != 0
    assert board.priority(t) == 5 and board.events(t) == []


# --------------------------------------------------------------------------------------------
# Board-file identity: pre-open path (B-8), unverifiable (B-7)
# --------------------------------------------------------------------------------------------


def test_pre_open_path_mismatch_and_unverifiable(board, go, monkeypatch, capsys):
    """B-8: expected path differs from the resolved realpath: JSON, exit 1, DB never opened.
    B-7: ``/proc/self/fd`` cannot be listed: refused as ``unverifiable``."""
    t = board.create(priority=5)
    snap = board.snapshot(t)
    path, dev, ino = board.identity()
    argv = board.argv(t, priority=900, identity=(path + ".other", dev, ino))
    os.chmod(board.db, 0)
    try:
        rc, out, _ = run_cli(monkeypatch, capsys, argv, snap)
    finally:
        os.chmod(board.db, 0o600)
    res = one_json(out)
    assert rc == 1 and res["outcome"] == "board_mismatch" and res["identity_diff"] == ["path"]

    real = os.listdir

    def listdir(p="."):
        if str(p) == "/proc/self/fd":
            raise OSError("no /proc")
        return real(p)

    with monkeypatch.context() as m:
        m.setattr(prio().os, "listdir", listdir)
        rc, res, _, _ = go(t, priority=900, snapshot=snap, op_id="b7")
    assert (rc, res["outcome"]) == (1, "board_mismatch")
    assert "unverifiable" in res["identity_diff"]
    assert board.priority(t) == 5 and board.events(t) == []


# --------------------------------------------------------------------------------------------
# Parity fixtures (producer RED) and their manifest
# --------------------------------------------------------------------------------------------

_FIXTURES = sorted(FIXTURE_DIR.glob("*.json"))


def test_fixture_manifest_covers_every_file():
    """A7: MANIFEST.sha256 lists exactly the fixture files at their hashes."""
    import hashlib

    manifest = {}
    for line in (FIXTURE_DIR / "MANIFEST.sha256").read_text().splitlines():
        digest, name = line.split("  ", 1)
        manifest[name] = digest
    assert set(manifest) == {p.name for p in _FIXTURES}
    for p in _FIXTURES:
        assert hashlib.sha256(p.read_bytes()).hexdigest() == manifest[p.name], p.name
    assert len(_FIXTURES) == 10


def test_projection_matches_every_fixture_byte_for_byte(board):
    """T-PARITY: ``json.dumps(snapshot, sort_keys=True)`` equals the fixture's ``expected``;
    the over-limit case raises ``AuthorityLimitError``; a missing task projects to None."""
    p = prio()
    conn = sqlite3.connect(board.db)
    conn.row_factory = sqlite3.Row
    try:
        assert p.priority_authority_snapshot(conn, "t_nope") is None
    finally:
        conn.close()
    for path in _FIXTURES:
        case = json.loads(path.read_text(encoding="utf-8"))
        rows = case["rows"]
        board.sql("DELETE FROM task_links")
        board.sql("DELETE FROM tasks")
        board.sql(
            "INSERT INTO tasks(id,title,body,assignee,status,priority,created_at) VALUES "
            + ",".join("(?,?,?,?,?,?,0)" for _ in rows["tasks"]),
            tuple(x for r in rows["tasks"]
                  for x in (r["id"], r["title"], r["body"], r["assignee"], r["status"], r["priority"])),
        )
        if rows["task_links"]:
            board.sql(
                "INSERT INTO task_links(parent_id, child_id) VALUES "
                + ",".join("(?,?)" for _ in rows["task_links"]),
                tuple(x for pair in rows["task_links"] for x in pair),
            )
        conn = sqlite3.connect(board.db)
        conn.row_factory = sqlite3.Row
        try:
            if case["expected"].get("error") == "authority_limit":
                with pytest.raises(p.AuthorityLimitError):
                    p.priority_authority_snapshot(conn, case["task_id"])
                continue
            got = p.priority_authority_snapshot(conn, case["task_id"])
        finally:
            conn.close()
        assert json.dumps(got, sort_keys=True) == json.dumps(case["expected"], sort_keys=True), path.stem
