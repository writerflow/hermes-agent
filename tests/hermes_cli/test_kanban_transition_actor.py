"""OPS-638: archive/block/unblock/promote (and the dashboard drag path) record WHO did it.

Each transition writes the actor into its event payload and one row into
``task_transition_receipts`` in the same transaction as the status flip. The
receipt ``operation_kind`` vocabulary is the live one (read from the board DB on
2026-12-15): ``archive``, ``block``, ``unblock``, ``classify_block`` already
exist there; ``promote`` and ``status`` are NEW kinds introduced here.
"""
import json
import sqlite3
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc

LIVE_HOLD_DDL = Path(__file__).parent / "fixtures" / "live_hold_ddl.sql"
FUTURE = "2099-01-01T00:00:00+00:00"


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_PROFILE_NAME", "ops-tester")
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_RUN_ID", raising=False)
    kb.init_db()
    return home


def _events(conn, tid, kind=None):
    return [e for e in kb.list_events(conn, tid) if kind is None or e.kind == kind]


def _receipts(conn, tid, kind=None):
    sql = "SELECT * FROM task_transition_receipts WHERE task_id = ?"
    args = [tid]
    if kind:
        sql += " AND operation_kind = ?"
        args.append(kind)
    return conn.execute(sql + " ORDER BY committed_at, operation_id", args).fetchall()


def _event_row_id(conn, tid, kind):
    return conn.execute(
        "SELECT MAX(id) FROM task_events WHERE task_id = ? AND kind = ?", (tid, kind)
    ).fetchone()[0]


def _assert_one_receipt(conn, tid, op_kind, event_kind, actor):
    """One receipt of ``op_kind`` whose event_id is the newest ``event_kind`` event, actor in payload."""
    rows = _receipts(conn, tid, op_kind)
    assert len(rows) == 1, f"expected one {op_kind} receipt, got {len(rows)}"
    assert rows[0]["outcome_code"] == "committed"
    assert rows[0]["event_id"] == _event_row_id(conn, tid, event_kind)
    ev = _events(conn, tid, event_kind)[-1]
    assert ev.payload["actor"] == actor
    return ev


def _no_transition_rows(conn, tid):
    assert _receipts(conn, tid) == []


# --- 0. schema ----------------------------------------------------------------

def test_fresh_db_has_the_receipts_table_with_the_live_columns(kanban_home):
    with kbc.connect() as conn:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(task_transition_receipts)")}
    assert {"operation_id", "task_id", "operation_kind", "request_hash", "outcome_code",
            "event_id", "committed_at", "operation_version", "tuple_version",
            "result_tuple_hash", "result_identity_state"} <= cols


# --- 1. CLI --------------------------------------------------------------------

def test_cli_archive_records_actor_and_one_receipt(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="a", assignee="w")
    kc.run_slash(f"archive {tid}")
    with kbc.connect() as conn:
        ev = _assert_one_receipt(conn, tid, "archive", "archived", "ops-tester")
        assert ev.payload["via"] == "cli"


def test_cli_archive_from_a_worker_shell_carries_the_task_suffix(kanban_home, monkeypatch):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="a", assignee="w")
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_workerzz")
    kc.run_slash(f"archive {tid}")
    with kbc.connect() as conn:
        _assert_one_receipt(conn, tid, "archive", "archived", "ops-tester#t_workerzz")


def test_cli_block_and_unblock_record_actor(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="b", assignee="w")
    kc.run_slash(f"block {tid} need-a-human --kind needs_input")
    kc.run_slash(f"unblock {tid}")
    with kbc.connect() as conn:
        _assert_one_receipt(conn, tid, "block", "blocked", "ops-tester")
        _assert_one_receipt(conn, tid, "unblock", "unblocked", "ops-tester")


def test_cli_promote_records_actor_and_a_refusal_writes_nothing(kanban_home):
    with kbc.connect() as conn:
        parent = kb.create_task(conn, title="p", assignee="w")
        tid = kb.create_task(conn, title="t", assignee="w", parents=[parent])
    kc.run_slash(f"promote {tid}")  # parent open: refused
    with kbc.connect() as conn:
        _no_transition_rows(conn, tid)
        assert kb.archive_task(conn, parent, actor="x")
        conn.execute("UPDATE tasks SET status='todo' WHERE id=?", (tid,))
        conn.commit()
    kc.run_slash(f"promote {tid} --reason testing")
    with kbc.connect() as conn:
        ev = _assert_one_receipt(conn, tid, "promote", "promoted_manual", "ops-tester")
        assert ev.payload["reason"] == "testing"


# --- 3/4. block_task event kinds -------------------------------------------------

def test_block_records_actor_on_a_plain_blocked_event(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="b", assignee="w")
        assert kb.block_task(conn, tid, reason="r", kind="needs_input", actor="alice", via="test")
        ev = _assert_one_receipt(conn, tid, "block", "blocked", "alice")
        assert ev.payload["via"] == "test"


def test_dependency_wait_event_carries_actor(kanban_home):
    with kbc.connect() as conn:
        parent = kb.create_task(conn, title="p", assignee="w")
        tid = kb.create_task(conn, title="c", assignee="w", parents=[parent])
        conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (tid,))
        conn.commit()
        assert kb.block_task(conn, tid, reason="r", kind="dependency", actor="alice")
        assert kb.get_task(conn, tid).status == "todo"
        _assert_one_receipt(conn, tid, "block", "dependency_wait", "alice")


def test_loop_to_triage_event_carries_actor(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="b", assignee="w")
        for i in range(kb.BLOCK_RECURRENCE_LIMIT):
            assert kb.block_task(conn, tid, reason="r", kind="needs_input", actor=f"a{i}")
            if i < kb.BLOCK_RECURRENCE_LIMIT - 1:
                assert kb.unblock_task(conn, tid, actor="alice")
        assert kb.get_task(conn, tid).status == "triage"
        ev = _events(conn, tid, "block_loop_detected")[-1]
        assert ev.payload["actor"] == f"a{kb.BLOCK_RECURRENCE_LIMIT - 1}"
        last = _receipts(conn, tid, "block")[-1]
        assert last["event_id"] == _event_row_id(conn, tid, "block_loop_detected")
        assert len(_receipts(conn, tid, "block")) == kb.BLOCK_RECURRENCE_LIMIT


def test_classify_in_place_carries_actor_and_uses_classify_block_kind(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="b", assignee="w")
        # An untyped breaker park: blocked, no block_kind, no live run.
        conn.execute("UPDATE tasks SET status='blocked', block_kind=NULL, current_run_id=NULL WHERE id=?", (tid,))
        conn.commit()
        assert kb.block_task(conn, tid, reason="r", kind="needs_input", actor="alice")
        ev = _assert_one_receipt(conn, tid, "classify_block", "blocked", "alice")
        assert ev.payload["classified_in_place"] is True
        assert _receipts(conn, tid, "block") == []


def test_dependency_with_no_open_parent_is_rekinded_and_still_carries_actor(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="b", assignee="w")
        assert kb.block_task(conn, tid, reason="r", kind="dependency", actor="alice")
        ev = _assert_one_receipt(conn, tid, "block", "blocked", "alice")
        assert ev.payload["rekind_reason"] == "no_open_parent"


# --- 6. refusals write nothing ---------------------------------------------------

def test_refused_transitions_write_no_event_and_no_receipt(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="x", assignee="w")
        parent = kb.create_task(conn, title="p", assignee="w")
        child = kb.create_task(conn, title="c", assignee="w", parents=[parent])
        assert kb.archive_task(conn, tid, actor="a")
        before = len(_receipts(conn, tid))
        assert kb.archive_task(conn, tid, actor="a") is False          # already archived
        assert kb.archive_task(conn, "t_nope", actor="a") is False     # unknown id
        assert kb.unblock_task(conn, parent, actor="a") is False       # not blocked
        assert kb.block_task(conn, tid, reason="r", actor="a") is False  # archived
        assert kb.promote_task(conn, child, actor="a")[0] is False     # open parent
        assert len(_receipts(conn, tid)) == before
        _no_transition_rows(conn, parent)
        _no_transition_rows(conn, child)


# --- 8. legacy callers -------------------------------------------------------------

def test_legacy_call_without_actor_records_unattributed(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="x", assignee="w")
        assert kb.archive_task(conn, tid)
        _assert_one_receipt(conn, tid, "archive", "archived", "unattributed")
        t2 = kb.create_task(conn, title="y", assignee="w")
        assert kb.block_task(conn, t2, reason="r", kind="needs_input")
        assert kb.unblock_task(conn, t2)
        _assert_one_receipt(conn, t2, "block", "blocked", "unattributed")
        ev = _assert_one_receipt(conn, t2, "unblock", "unblocked", "unattributed")
        assert ev.payload["actor"] == "unattributed"


def test_unblock_payload_is_a_dict_in_the_ready_ready_case_and_readers_cope(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="x", assignee="w")
        assert kb.block_task(conn, tid, reason="r", kind="needs_input", actor="a")
        assert kb.unblock_task(conn, tid, actor="b")
        ev = _events(conn, tid, "unblocked")[-1]
        assert isinstance(ev.payload, dict) and ev.payload["actor"] == "b"
        assert kb._has_sticky_block(conn, tid) is False
        assert kb._resume_status_from_events(conn, tid) == "ready"


# --- 7. held children must not wake or release ----------------------------------------

def _held_family(conn):
    parent = kb.create_task(conn, title="P", assignee="w")
    other = kb.create_task(conn, title="Q", assignee="w")           # stays unfinished
    a = kb.create_task(conn, title="a-second-parent", assignee="w", parents=[parent, other])
    b = kb.create_task(conn, title="b-sticky", assignee="w")
    assert kb.block_task(conn, b, reason="r", kind="needs_input", actor="x")
    conn.execute("INSERT OR IGNORE INTO task_links (parent_id, child_id) VALUES (?, ?)", (parent, b))
    c = kb.create_task(conn, title="c-future-wake", assignee="w")
    assert kb.schedule_task(conn, c, until=FUTURE)
    conn.execute("INSERT OR IGNORE INTO task_links (parent_id, child_id) VALUES (?, ?)", (parent, c))
    conn.commit()
    return parent, a, b, c


def _snapshot(conn, ids):
    out = {}
    for t in ids:
        task = kb.get_task(conn, t)
        out[t] = (task.status, task.block_kind, len(kb.list_runs(conn, t)),
                  [e.kind for e in kb.list_events(conn, t)])
    return out


def test_archive_does_not_wake_or_release_held_children_via_api(kanban_home):
    with kbc.connect() as conn:
        parent, a, b, c = _held_family(conn)
        before = _snapshot(conn, (a, b, c))
        assert kb.archive_task(conn, parent, actor="alice")
        assert _snapshot(conn, (a, b, c)) == before
        for t in (a, b, c):
            kinds = {e.kind for e in kb.list_events(conn, t)}
            assert not kinds & {"promoted", "woke"} and "unblocked" not in kinds


def test_archive_does_not_wake_or_release_held_children_via_cli(kanban_home):
    with kbc.connect() as conn:
        parent, a, b, c = _held_family(conn)
        before = _snapshot(conn, (a, b, c))
    kc.run_slash(f"archive {parent}")
    with kbc.connect() as conn:
        assert _snapshot(conn, (a, b, c)) == before
        _assert_one_receipt(conn, parent, "archive", "archived", "ops-tester")


def test_refused_archive_never_runs_recompute_ready(kanban_home, monkeypatch):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="x", assignee="w")
        assert kb.archive_task(conn, tid, actor="a")
        calls = []
        monkeypatch.setattr(kb, "recompute_ready", lambda *a, **k: calls.append(1) or 0)
        assert kb.archive_task(conn, tid, actor="a") is False
        assert calls == []


def test_archive_with_live_shaped_hold_tables_and_triggers_does_not_fail_after_commit(kanban_home):
    """DDL source: ``tests/hermes_cli/fixtures/live_hold_ddl.sql`` = the old fork's
    ``dashboard_triage_*`` tables, indexes and triggers copied read-only from
    ``sqlite_master`` of the live board DB (0 rows, 0 open holds there today).
    ``dashboard_triage_hold_task_update`` aborts a status change of a held task, and
    that aborts ``recompute_ready``'s WHOLE transaction, not only the held child."""
    with kbc.connect() as conn:
        conn.executescript(LIVE_HOLD_DDL.read_text())
        parent = kb.create_task(conn, title="P", assignee="w")
        held = kb.create_task(conn, title="held-child", assignee="w", parents=[parent])
        free = kb.create_task(conn, title="free-child", assignee="w", parents=[parent])
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(dashboard_triage_holds)")]
        assert "task_id" in cols and "ended_by" in cols
        # An open hold on `held` (ended_by NULL). Fill remaining NOT NULL columns generically.
        vals = {}
        for r in conn.execute("PRAGMA table_info(dashboard_triage_holds)"):
            if r["name"] == "ended_by":
                continue
            if r["name"] == "task_id":
                vals["task_id"] = held
            elif r["notnull"] and r["dflt_value"] is None and not r["pk"] == 1:
                vals[r["name"]] = 1 if (r["type"] or "").upper().startswith("INT") else "x"
            elif r["pk"] and (r["type"] or "").upper().startswith("INT"):
                continue
            elif r["notnull"] and r["dflt_value"] is None:
                vals[r["name"]] = "x"
        conn.execute(
            f"INSERT INTO dashboard_triage_holds ({', '.join(vals)}) VALUES ({', '.join('?' * len(vals))})",
            tuple(vals.values()))
        conn.commit()
        held_status = kb.get_task(conn, held).status
        # The archive must complete and the receipt must exist even though the held
        # child's promotion is blocked by the trigger.
        assert kb.archive_task(conn, parent, actor="alice") is True
        assert kb.get_task(conn, parent).status == "archived"
        assert kb.get_task(conn, held).status == held_status
        _assert_one_receipt(conn, parent, "archive", "archived", "alice")


# --- 9. fresh DB and live-shaped DB, idempotent -------------------------------------------

def test_live_shaped_db_with_existing_table_and_alter_columns_works_and_is_idempotent(kanban_home):
    with kbc.connect() as conn:
        # Live table was created by an older fork and ALTERed; same columns as SCHEMA_SQL.
        conn.execute("DELETE FROM task_transition_receipts")
        tid = kb.create_task(conn, title="x", assignee="w")
        assert kb.archive_task(conn, tid, actor="alice")
    kb.init_db()  # second schema pass: CREATE TABLE IF NOT EXISTS is a no-op, rows stay
    kb.init_db()
    with kbc.connect() as conn:
        assert len(_receipts(conn, tid, "archive")) == 1
        row = _receipts(conn, tid, "archive")[0]
        assert row["operation_id"] == f"archive:{tid}:{row['event_id']}"
        assert len(row["request_hash"]) == 64
        assert row["operation_version"] == 1 and row["tuple_version"] == 1


def test_receipt_failure_rolls_back_the_transition(kanban_home, monkeypatch):
    """Event, receipt and status flip are one transaction."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="x", assignee="w")

        def boom(*a, **k):
            raise sqlite3.OperationalError("receipt insert failed")

        monkeypatch.setattr(kb, "_record_receipt", boom)
        with pytest.raises(sqlite3.OperationalError):
            kb.archive_task(conn, tid, actor="a")
        assert kb.get_task(conn, tid).status != "archived"
        assert _events(conn, tid, "archived") == []
