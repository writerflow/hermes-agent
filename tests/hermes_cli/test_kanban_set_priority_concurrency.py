"""``hermes kanban set-priority``: real-process races and board replacement (WRI-2670, R3 4.3).

Children run ``kanban_set_priority_entry.py``, a test-only script that wraps named module
functions with file-barrier seams and then calls ``hermes_cli.main``. There is no product hook and
no ``HERMES_*`` test variable. Every board is under ``tmp_path``.
"""

from __future__ import annotations

import sqlite3
import subprocess
from pathlib import Path

import pytest

from tests.hermes_cli.kanban_set_priority_support import (
    ACTIVE, COMPETING, CONNECT, IDENTITY, WRITE_STEP, WRITE_TXN, Board, count, finish, graph, one_json,
    run_child, seam, seam_env, spawn_child, still_blocked, wait_signal,
)


CAS_ROUNDS = 6
MIXED_ROUNDS = 6
CAS_PROCS = 8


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
# CAS races
# --------------------------------------------------------------------------------------------


def test_cas_race_exactly_one_writer_wins(board, tmp_path):
    """T-CAS-RACE: processes released together at the lock; one applied, the rest conflict."""
    for rnd in range(CAS_ROUNDS):
        t = board.create(f"race-{rnd}", priority=5)
        snap = board.snapshot(t)
        d = tmp_path / f"cas{rnd}"
        d.mkdir()
        go_file = d / "GO"
        procs = []
        for i in range(CAS_PROCS):
            seams = [seam(WRITE_TXN, "before", signal=d / f"ready{i}", wait=go_file)]
            argv = board.argv(t, priority=100 + i, op_id=f"cas-{rnd}-{i}")
            procs.append(spawn_child(board, argv, snap, seam_env(seams)))
        for i in range(CAS_PROCS):
            wait_signal(d / f"ready{i}", f"child {i} at the lock")
        go_file.write_text("1")
        outcomes = []
        for p in procs:
            rc, out, _ = finish(p)
            res = one_json(out)
            outcomes.append((res["outcome"], rc))
        assert sorted(o for o, _ in outcomes) == ["applied"] + ["conflict"] * (CAS_PROCS - 1), outcomes
        assert len(board.events(t)) == 1
        assert board.priority(t) in range(100, 100 + CAS_PROCS)


def test_mixed_race_with_edit_is_one_serial_order(board, tmp_path):
    """T-MIXED-RACE: set-priority against ``edit --priority``: the final state is one serial order
    and the event count equals the writers that reported success."""
    for rnd in range(MIXED_ROUNDS):
        t = board.create(f"mixed-{rnd}", priority=5)
        snap = board.snapshot(t)
        d = tmp_path / f"mixed{rnd}"
        d.mkdir()
        go_file = d / "GO"
        sp = spawn_child(board, board.argv(t, priority=900, op_id=f"mx-{rnd}"), snap, seam_env(
            [seam(WRITE_TXN, "before", signal=d / "sp", wait=go_file)]))
        ed = spawn_child(board, ["--board", "default", "edit", t, "--priority", "77"], None, seam_env(
            [seam("hermes_cli.kanban_db:edit_task", "before", signal=d / "ed", wait=go_file)]))
        wait_signal(d / "sp", "set-priority at the lock")
        wait_signal(d / "ed", "edit at the lock")
        go_file.write_text("1")
        _, out_sp, _ = finish(sp)
        rc_ed, _, _ = finish(ed)
        assert rc_ed == 0
        outcome = one_json(out_sp)["outcome"]
        assert outcome in ("applied", "conflict")
        assert board.priority(t) == 77  # the edit is last in both serial orders
        assert len(board.events(t)) == 1 + (1 if outcome == "applied" else 0)


# --------------------------------------------------------------------------------------------
# R-A: a competing writer committed first, one case per competing write
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(COMPETING))
def test_human_first_refuses_with_the_right_diff(board, name):
    """R-A: snapshot S, competing commit, then the real CLI with S."""
    g = graph(board)
    snap = board.snapshot(g["card"])
    mutate, expected_diff = COMPETING[name]
    mutate(board, g)
    done = run_child(board, board.argv(g["card"], priority=900), snap)
    res = one_json(done.stdout)
    assert (done.returncode, res["outcome"]) == (1, "guard_refused")
    assert res["authority_diff"] == expected_diff
    assert board.priority(g["card"]) == 5 and board.events(g["card"]) == []


# --------------------------------------------------------------------------------------------
# R-A': the human holds the lock while the core waits for it (M1)
# --------------------------------------------------------------------------------------------


def _ra_prime(board: Board, tmp_path: Path, holder_edit) -> tuple[int, str, dict]:
    """Child paused after the handler's connect; holder takes the lock and edits; child signals
    from the write_txn seam; holder commits. Returns (rc, stdout, seam-files dict)."""
    g = graph(board)
    card = g["card"]
    snap = board.snapshot(card)
    d = tmp_path / "ra"
    d.mkdir()
    conn_count = d / "connect.count"
    seams = [
        # A9: init_db's own connect is call 1; the handler's is call 2. Pause after call 2 returns.
        seam(CONNECT, "after", nth=2, signal=d / "POST_CONNECT", wait=d / "RELEASE", count_file=conn_count),
        seam(WRITE_TXN, "before", signal=d / "ENTERING_WRITE_TXN"),
    ]
    proc = spawn_child(board, board.argv(card, priority=900), snap, seam_env(seams))
    wait_signal(d / "POST_CONNECT", "child past the handler's connect")
    holder = sqlite3.connect(board.db, timeout=30, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    holder_edit(holder, board, g)
    (d / "RELEASE").write_text("1")
    wait_signal(d / "ENTERING_WRITE_TXN", "child entering write_txn")
    assert proc.poll() is None, "child finished before the holder committed"
    still_blocked(proc)
    holder.execute("COMMIT")
    holder.close()
    rc, out, _ = finish(proc)
    assert count(conn_count) == 2, "the pause must be on the handler's connect, not init_db's"
    return rc, out, g


def test_human_holds_the_lock_title_edit(board, tmp_path):
    """R-A': a title edit committed while the core waits for the lock is seen by the guard."""
    rc, out, g = _ra_prime(
        board, tmp_path,
        lambda h, b, g: h.execute("UPDATE tasks SET title='held edit' WHERE id=?", (g["card"],)))
    res = one_json(out)
    assert (rc, res["outcome"]) == (1, "guard_refused")
    assert res["authority_diff"] == ["card"]
    assert board.priority(g["card"]) == 5
    assert board.events(g["card"]) == []


def test_human_holds_the_lock_link_added(board, tmp_path):
    """R-A'-link: the holder adds a parent link instead; ancestors and links differ."""
    extra = board.create("extra parent", priority=1)

    def add_link(h, b, g):
        h.execute("INSERT INTO task_links(parent_id, child_id) VALUES (?, ?)", (extra, g["card"]))

    rc, out, g = _ra_prime(board, tmp_path, add_link)
    res = one_json(out)
    assert (rc, res["outcome"]) == (1, "guard_refused")
    assert res["authority_diff"] == ["ancestors", "links"]
    assert board.priority(g["card"]) == 5 and board.events(g["card"]) == []


# --------------------------------------------------------------------------------------------
# R-B: Office first, deterministic
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("variant", ["title", "link"])
def test_office_first_then_competing_write(board, tmp_path, variant):
    g = graph(board)
    card = g["card"]
    extra = board.create("extra parent", priority=1)
    snap = board.snapshot(card)
    d = tmp_path / "rb"
    d.mkdir()
    sp = spawn_child(board, board.argv(card, priority=900, op_id="rb"), snap, seam_env(
        [seam(WRITE_STEP, "before", signal=d / "HOLDING", wait=d / "GO")]))
    wait_signal(d / "HOLDING", "set-priority holding the lock after the guard checks")
    if variant == "title":
        argv = ["--board", "default", "edit", card, "--title", "competing title"]
        target = "hermes_cli.kanban_db:edit_task"
    else:
        argv = ["--board", "default", "link", extra, card]
        target = "hermes_cli.kanban_db:link_tasks"
    other = spawn_child(board, argv, None, seam_env([seam(target, "before", signal=d / "OTHER")]))
    wait_signal(d / "OTHER", "competing writer reached its write")
    still_blocked(other)
    (d / "GO").write_text("1")
    rc, out, _ = finish(sp)
    rc2, _, _ = finish(other)
    res = one_json(out)
    assert (rc, rc2, res["outcome"]) == (0, 0, "applied")
    assert board.priority(card) == 900
    if variant == "title":
        assert board.task(card)["title"] == "competing title"
        later = board.events(card, "edited")
    else:
        assert board.sql("SELECT 1 FROM task_links WHERE parent_id=? AND child_id=?", (extra, card))
        later = board.sql("SELECT id FROM task_events WHERE task_id=? AND kind='linked' ORDER BY id",
                          (card,))
        later = [{"id": r["id"]} for r in later]
    assert later, "the competing write left no event to order against"
    assert board.events(card)[0]["id"] < later[-1]["id"]
    assert board.snapshot(card) != snap
