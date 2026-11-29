"""``hermes kanban set-priority``: board-file replacement and no-open() checks (WRI-2670, R3 B-1..B-6).

Real ``os.replace`` of a byte copy that keeps the scope UUID, real CLI children through the
test-only entry script (``kanban_set_priority_entry.py``). Every board is under ``tmp_path``.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from tests.hermes_cli.kanban_set_priority_support import (
    ACTIVE, CONNECT, ENTRY_SCRIPT, IDENTITY, POST_IDENTITY, WRITE_STEP, Board, count, finish, one_json,
    run_child, seam, seam_env, spawn_child, wait_signal,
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
    ACTIVE.clear()
    return Board(home, db)



# --------------------------------------------------------------------------------------------
# Board replacement (real os.replace of a byte copy that keeps the scope UUID)
# --------------------------------------------------------------------------------------------


def prepare_replacement(board: Board) -> tuple[Path, Path]:
    """Checkpoint and close the bound board (so its -wal is not applied to the copy), keep the
    original inode reachable under ``.orig`` (A11), and stage a byte copy. Returns (orig, copy)."""
    conn = sqlite3.connect(board.db)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    assert not Path(str(board.db) + "-wal").exists(), "a -wal file is left before the replace"
    orig = board.db.with_name("kanban.db.orig")
    copy = board.db.with_name("kanban.db.copy")
    os.link(board.db, orig)
    shutil.copyfile(board.db, copy)
    return orig, copy


def read_priority(db: Path, task_id: str) -> tuple:
    conn = sqlite3.connect(db)
    try:
        prio = conn.execute("SELECT priority FROM tasks WHERE id=?", (task_id,)).fetchone()[0]
        events = conn.execute("SELECT COUNT(*) FROM task_events WHERE task_id=? AND kind='reprioritized'",
                              (task_id,)).fetchone()[0]
    finally:
        conn.close()
    return prio, events


def test_b1_replaced_before_the_core_opens(board):
    """B-1: bound identity, replace the file, run the CLI: refused, neither file changed."""
    t = board.create(priority=5)
    snap = board.snapshot(t)
    identity = board.identity()
    argv = board.argv(t, priority=900, identity=identity)
    orig, copy = prepare_replacement(board)
    os.replace(copy, board.db)
    done = run_child(board, argv, snap)
    res = one_json(done.stdout)
    assert (done.returncode, res["outcome"]) == (1, "board_mismatch")
    assert {"path_inode", "fd_inode"} <= set(res["identity_diff"])
    assert read_priority(orig, t) == (5, 0)
    assert read_priority(board.db, t) == (5, 0)


def test_b2_replaced_after_open_before_the_check(board, tmp_path):
    """B-2: replaced inside BEGIN IMMEDIATE, before step 1."""
    t = board.create(priority=5)
    snap = board.snapshot(t)
    argv = board.argv(t, priority=900)
    orig, copy = prepare_replacement(board)
    seams = [seam(IDENTITY, "before", actions=[{"op": "replace", "src": str(copy), "dst": str(board.db)}])]
    done = run_child(board, argv, snap, entry=True, extra_env=seam_env(seams))
    res = one_json(done.stdout)
    assert (done.returncode, res["outcome"]) == (1, "board_mismatch")
    assert "path_inode" in res["identity_diff"]
    assert read_priority(orig, t) == (5, 0)
    assert read_priority(board.db, t) == (5, 0)


def test_b3_aba_is_caught_by_the_descriptor_check(board):
    """B-3: replaced before open, the original put back after connect: fd_inode only."""
    t = board.create(priority=5)
    snap = board.snapshot(t)
    argv = board.argv(t, priority=900)
    orig, copy = prepare_replacement(board)
    os.replace(copy, board.db)
    # A9: pause on the handler's connect (call 2), not init_db's (call 1).
    seams = [seam(CONNECT, "after", nth=2,
                  actions=[{"op": "replace", "src": str(orig), "dst": str(board.db)}])]
    done = run_child(board, argv, snap, entry=True, extra_env=seam_env(seams))
    res = one_json(done.stdout)
    assert (done.returncode, res["outcome"]) == (1, "board_mismatch")
    assert res["identity_diff"] == ["fd_inode"]
    assert read_priority(board.db, t) == (5, 0)


def test_b4_replaced_between_check_and_commit_is_unknown(board):
    """B-4: replaced after the write, before COMMIT: exit 6, never applied."""
    t = board.create(priority=5)
    snap = board.snapshot(t)
    argv = board.argv(t, priority=900)
    _orig, copy = prepare_replacement(board)
    seams = [seam(WRITE_STEP, "after", actions=[{"op": "replace", "src": str(copy), "dst": str(board.db)}])]
    done = run_child(board, argv, snap, entry=True, extra_env=seam_env(seams))
    assert done.returncode == 6
    assert "applied" not in done.stdout


def test_b5_unreplaced_board_applies_and_keeps_the_locks(board, tmp_path):
    """B-5 and A10: applied with the identity echoed; one identity check per run; while the
    check has passed, a second connection still cannot take the write lock."""
    t = board.create(priority=5)
    snap = board.snapshot(t)
    d = tmp_path / "b5"
    d.mkdir()
    seams = [
        seam(IDENTITY, "after", signal=d / "CHECKED", wait=d / "GO", count_file=d / "identity.count"),
        seam(POST_IDENTITY, "before", count_file=d / "post.count"),
    ]
    proc = spawn_child(board, board.argv(t, priority=900), snap, seam_env(seams))
    wait_signal(d / "CHECKED", "paused after the identity check")
    probe = sqlite3.connect(board.db, timeout=0.2, isolation_level=None)
    with pytest.raises(sqlite3.OperationalError, match="locked|busy"):
        probe.execute("BEGIN IMMEDIATE")
    probe.close()
    (d / "GO").write_text("1")
    rc, out, _ = finish(proc)
    res = one_json(out)
    path, dev, ino = board.identity()
    assert (rc, res["outcome"]) == (0, "applied")
    assert res["board_file"] == {"path": path, "dev": dev, "ino": ino}
    assert count(d / "identity.count") == 1  # A10
    assert count(d / "post.count") == 1


def test_non_writing_outcomes_skip_the_post_commit_check(board, tmp_path):
    t = board.create(priority=5)
    snap = board.snapshot(t)
    board.sql("UPDATE tasks SET priority=8 WHERE id=?", (t,))
    d = tmp_path / "nw"
    d.mkdir()
    seams = [seam(IDENTITY, "before", count_file=d / "identity.count"),
             seam(POST_IDENTITY, "before", count_file=d / "post.count")]
    done = run_child(board, board.argv(t, priority=900, expect_priority=5), snap, entry=True,
                     extra_env=seam_env(seams))
    assert one_json(done.stdout)["outcome"] == "conflict"
    assert count(d / "identity.count") == 1 and count(d / "post.count") == 0


# --------------------------------------------------------------------------------------------
# B-6: no open() of the board file or its sidecars while the write transaction is held
# --------------------------------------------------------------------------------------------


def test_b6_audit_hook_sees_every_path_type(board, tmp_path):
    """A12 positive control: the hook flags str, bytes, PathLike and int-fd opens when armed."""
    log = tmp_path / "audit.log"
    done = subprocess.run(
        [sys.executable, str(ENTRY_SCRIPT), "kanban", "list"], cwd=board.home,
        env={**os.environ, "HERMES_HOME": str(board.home), "PYTHONPATH": str(Path(ENTRY_SCRIPT).parents[2]),
             "WRI2670_AUDIT_BOARD": str(board.db), "WRI2670_AUDIT_LOG": str(log),
             "WRI2670_MODE": "audit-selftest"},
        capture_output=True, text=True, timeout=60, check=False)
    assert done.returncode == 0, done.stderr
    assert sorted(log.read_text().split()) == sorted(["str", "bytes", "PosixPath", "int"])


def test_b6_no_open_during_the_write_transaction(board, tmp_path):
    """B-6: the whole transaction body (not only step 1) opens neither the board nor a sidecar."""
    t = board.create(priority=5)
    snap = board.snapshot(t)
    log = tmp_path / "audit.log"
    done = run_child(board, board.argv(t, priority=900), snap, entry=True, extra_env={
        "WRI2670_AUDIT_BOARD": str(board.db), "WRI2670_AUDIT_LOG": str(log)})
    assert one_json(done.stdout)["outcome"] == "applied"
    assert not log.exists() or log.read_text() == ""
