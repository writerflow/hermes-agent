"""Behavioral coverage for local Kanban requirements and decision evidence."""

import argparse
import hashlib
import json
from pathlib import Path

import pytest

from hermes_cli import kanban, kanban_parser
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    path = kb.kanban_db_path().resolve()
    assert path.is_relative_to(tmp_path.resolve()) and not path.exists()
    effects = []
    monkeypatch.setattr(kb, "_fire_task_hook", lambda *args, **kw: effects.append(args[0]))
    monkeypatch.setattr(kb, "notify_task_updated", lambda *args, **kw: effects.append("updated"))
    kb.init_db(path)
    with kbc.connect_closing(path) as conn:
        yield conn, effects


def command(*args):
    parser = argparse.ArgumentParser()
    kanban_parser.build_parser(parser.add_subparsers())
    return kanban.kanban_command(parser.parse_args(["kanban", *args]))


def snapshot(board):
    conn, effects = board
    tables = ("tasks", "task_links", "task_comments", "task_events", "task_runs", "kanban_notify_subs")
    return {table: [tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]
            for table in tables} | {"effects": list(effects)}


def pair(conn):
    a = kb.create_task(conn, title="first", assignee="mark")
    b = kb.create_task(conn, title="second", assignee="adrian", parents=[a])
    return a, b


def test_schedule_closes_parent_path(board, capsys):
    a, b = pair(board[0])
    old = snapshot(board)
    rc = command("schedule", a, f"waits_for: {b}")
    out = capsys.readouterr()
    assert rc != 0, out.out
    assert f"{a} -> {b} -> {a}" in out.err
    assert f"edge {a} -> {b}" in out.err
    assert snapshot(board) == old


def test_clear_park_preserves_reason_and_event_order(board):
    conn, _ = board
    a, b = pair(conn)
    assert command("schedule", b, f"waits_for: {a}") == 0
    assert kb.get_task(conn, b).status == "scheduled"
    assert [c.body for c in kb.list_comments(conn, b)] == [f"SCHEDULED: waits_for: {a}"]
    assert [r[0] for r in conn.execute(
        "SELECT kind FROM task_events WHERE task_id=? ORDER BY id", (b,)
    )][-2:] == ["commented", "scheduled"]


def test_vector_preimages():
    root = Path(__file__).parents[1] / "fixtures/kanban/wait-evidence/v1"
    for name, case in json.loads((root / "inputs.json").read_bytes()).items():
        if "preimage" in case:
            data = json.dumps(case["preimage"], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            envelope = json.loads((root / f"{name}.json").read_bytes())
            assert hashlib.sha256(data.encode()).hexdigest() == envelope["token"]


@pytest.mark.parametrize("suffix, allowed", [
    (" until 2099-05-01T12:00:00Z", True),
    (" until 2099-05-01T12:00:00", False),
    (" until 2000-05-01T12:00:00+00:00", False),
    (" until nonsense", False), ("; discuss until Friday", False),
])
def test_deadline_is_an_explicit_alternative(board, suffix, allowed, monkeypatch):
    conn, _ = board
    a, b = pair(conn)
    old = snapshot(board)
    monkeypatch.setattr("time.time", lambda: 1800000000)
    rc = command("schedule", a, f"WAITS_FOR: {b}{suffix}")
    if allowed:
        assert rc == 0 and kb.get_task(conn, a).status == "scheduled"
    else:
        assert rc != 0
        assert snapshot(board) == old


def test_schedule_refusal_json(board, capsys):
    a, b = pair(board[0])
    old = snapshot(board)
    rc = command("schedule", a, f"waits_for: {b}", "--json")
    assert rc != 0
    reply = json.loads(capsys.readouterr().out)
    assert reply["verdict"] == "cycle" and reply["path"] == [a, b, a]
    assert reply["edge"] == [a, b] and reply["card"] == a
    assert reply["board"] == "default" and len(reply["token"]) == 64
    assert snapshot(board) == old


@pytest.mark.parametrize("mode", ["block", "schedule", "link"])
def test_opposite_writers(board, mode):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    conn, _ = board
    a, b = (kb.create_task(conn, title=name, assignee="mark") for name in ("a", "b"))
    barrier = Barrier(2)

    def attempt(src, dst, verb):
        with kbc.connect_closing() as other:
            barrier.wait(timeout=10)
            try:
                if verb == "link":
                    kb.link_tasks(other, dst, src)
                else:
                    write = kb.block_task if verb == "block" else kb.schedule_task
                    assert write(other, src, reason=f"waits_for: {dst}")
            except ValueError as exc:
                assert f"{src} -> {dst} -> {src}" in str(exc)
                return False
            return True

    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(attempt, a, b, mode)
        second = pool.submit(attempt, b, a, "block")
        assert sorted((first.result(), second.result())) == [False, True]
    assert conn.execute("SELECT count(*) FROM task_events WHERE kind IN ('blocked','scheduled','linked')").fetchone()[0] == 1


@pytest.mark.parametrize("subject", [
    "{a}", "{b}, {a}", "{b},", "{b} or {a}", "{b} waits_for: {a}", "t_1111111111111111",
])
def test_invalid_or_circular_wait_leaves_no_comment(board, subject):
    a, b = pair(board[0])
    old = snapshot(board)
    assert command("block", a, "waits_for: " + subject.format(a=a, b=b)) != 0
    assert snapshot(board) == old


def test_external_person_context_and_optional_waits(board):
    conn, _ = board
    for example in ("adrian/operator — see {b}", "{b} or {free}", "PR 48"):
        a, b = pair(conn)
        free = kb.create_task(conn, title="free")
        assert command("block", a, "waits_for: " + example.format(b=b, free=free)) == 0


def test_refused_park_has_no_residue_or_effect_on_bulk_peer(board):
    conn, _ = board
    a, b = pair(conn)
    peer = kb.create_task(conn, title="peer", assignee="mark")
    assert command("block", a, f"waits_for: {b}", "--ids", peer) == 1
    assert kb.get_task(conn, a).status == "ready" and not kb.list_comments(conn, a)
    assert kb.get_task(conn, peer).status == "blocked"


def read(card, capsys):
    capsys.readouterr()
    assert command("wait-check", card, "--json") == 0
    return json.loads(capsys.readouterr().out)


def test_unmanaged_decision(board, capsys):
    conn, _ = board
    a = kb.create_task(conn, title="first", assignee="mark")
    assert command("schedule", a, "waits_for: adrian/operator — context t_00000003") == 0
    before = read(a, capsys)
    assert before["request"]["resolver"] == "adrian" and not before["warnings"]
    middle = kb.create_task(conn, title="middle", parents=[a])
    b = kb.create_task(conn, title="second", assignee="adrian", parents=[middle])
    after = read(a, capsys)
    assert after["token"] != before["token"]
    assert after["warnings"] == [{**before["request"], "dependents": [b], "action": "answer_on_requester"}]
    assert command("wait-check", "--decisions", "--json") != 0
    assert json.loads(capsys.readouterr().out)["error"] == "denied"
    meta = kb.board_metadata_path("default")
    meta.parent.mkdir(parents=True, exist_ok=True)
    meta.write_text(json.dumps({"wait_operator": kanban._profile_author()}))
    assert command("wait-check", "--decisions", "--json") == 0
    assert after.pop("capabilities") == {"guarded_completion": 1}
    assert json.loads(capsys.readouterr().out) == [after]
    assert command("list") == 0
    rendered = capsys.readouterr().out
    assert "answer on " + a in rendered and b in rendered
    kb.add_comment(conn, a, "adrian", "answer in free text")
    assert read(a, capsys)["warnings"] == after["warnings"]
    assert kb.assign_task(conn, b, "other")
    assert read(a, capsys)["warnings"] == []
    assert kb.unblock_task(conn, a)
    assert read(a, capsys)["request"] is None


def test_legacy_cycle_and_changed_upstream_without_local_event(board, capsys):
    conn, _ = board
    a, b = pair(conn)
    c = kb.create_task(conn, title="consumer", parents=[b])
    clear = read(c, capsys)
    assert clear["verdict"] == "clear"
    # A pre-existing scheduled park from a writer predating mixed-cycle checks.
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='scheduled' WHERE id=?", (a,))
        kb._append_event(conn, a, "scheduled", {"reason": f"waits_for: {b}"})
    cycle = read(c, capsys)
    assert cycle["verdict"] == "cycle" and cycle["path"] == [c, b, a, b]
    assert cycle["edge"] is None and cycle["token"] != clear["token"]
    old = snapshot(board)
    with pytest.raises(ValueError, match="cycle"):
        kb.create_task(conn, title="another", parents=[c])
    assert snapshot(board) == old
    kb.unblock_task(conn, a)
    assert read(c, capsys)["verdict"] == "clear"


def test_explicit_cycle_includes_ordered_witness(board):
    conn, _ = board
    a, b = pair(conn)
    with pytest.raises(ValueError, match=f"{b} -> {a} -> {b}"):
        kb.link_tasks(conn, b, a)


def test_dependency_hook_follows_commit(board, monkeypatch):
    conn, _ = board
    seen = []
    monkeypatch.setattr(kb, "_fire_task_hook", lambda *args, **kw: seen.append(conn.in_transaction))
    a = kb.create_task(conn, title="first", assignee="mark")
    b = kb.create_task(conn, title="second", assignee="adrian")
    assert kb.claim_task(conn, a)
    kb.link_tasks(conn, b, a, expected_child_run_id=kb.get_task(conn, a).current_run_id)
    assert kb.block_task(conn, a, reason="requires input", kind="dependency")
    assert seen[-1] is False


def _write_in_process(path, root, src, dst, verb):
    import time
    from unittest.mock import patch

    assert path.resolve().is_relative_to(root.resolve())
    with kbc.connect_closing(path) as conn, patch.object(kb, "_fire_task_hook"):
        (root / src).touch()
        end = time.monotonic() + 20
        while not (root / dst).exists():
            if time.monotonic() > end:
                raise TimeoutError("Other writer did not reach the barrier")
            time.sleep(0.01)
        try:
            if verb == "link":
                kb.link_tasks(conn, dst, src)
            else:
                assert kb.block_task(conn, src, reason=f"waits_for: {dst}")
        except ValueError as exc:
            assert f"{src} -> {dst} -> {src}" in str(exc)
            return False
        return True


@pytest.mark.parametrize("verb", ["link", "block"])
def test_one_winner_across_processes(board, tmp_path, verb):
    import multiprocessing
    from concurrent.futures import ProcessPoolExecutor

    conn, _ = board
    a, b = (kb.create_task(conn, title=n, assignee="mark") for n in ("a", "b"))
    path = kb.kanban_db_path().resolve()
    with ProcessPoolExecutor(2, mp_context=multiprocessing.get_context("spawn")) as pool:
        left = pool.submit(_write_in_process, path, tmp_path, a, b, verb)
        right = pool.submit(_write_in_process, path, tmp_path, b, a, "block")
        assert sorted([left.result(timeout=45), right.result(timeout=45)]) == [False, True]
    assert conn.execute("SELECT count(*) FROM task_events WHERE kind IN ('blocked','linked')").fetchone()[0] == 1


def move(card, token, owner="adrian", mode="release", carry=None):
    args = ("--carry-park", str(carry)) if carry else ()
    return command("guarded-move", card, "--expect", token, "--owner", owner, "--mode", mode,
                   "--reason", "return to owner", *args, "--json")


def test_stale_move_and_blocked_assignment(board, capsys):
    conn, _ = board
    a, _ = pair(conn)
    assert kb.schedule_task(conn, a, reason="pause")
    token = read(a, capsys)["token"]
    kb.add_comment(conn, a, "operator", "keep parked")
    old = snapshot(board)
    assert move(a, token) != 0
    assert json.loads(capsys.readouterr().out) == {"version": 1, "error": "stale"}
    assert snapshot(board) == old
    new = read(a, capsys)
    assert move(a, new["token"]) == 0
    moved = json.loads(capsys.readouterr().out)
    observed = read(a, capsys)
    assert observed.pop("capabilities") == {"guarded_completion": 1}
    assert moved == observed
    assert kb.get_task(conn, a).status == "ready"
    assert kb.block_task(conn, a, reason="human", kind="needs_input")
    current = read(a, capsys)
    assert move(a, current["token"], "mark") != 0
    assert move(a, current["token"], "mark", "assign") == 0
    assert kb.get_task(conn, a).status == "blocked"
    assert kb.get_task(conn, a).assignee == "mark"
    current = read(a, capsys)
    old = snapshot(board)
    assert move(a, current["token"], "mark", "assign") == 0
    assert snapshot(board) == old


def test_carry_late_link_and_resolution(board, capsys):
    conn, _ = board
    a = kb.create_task(conn, title="waiting", assignee="mark")
    assert kb.schedule_task(conn, a, reason="waits_for: adrian/operator")
    current = read(a, capsys)
    park = current["request"]["park"]
    assert move(a, current["token"], carry=park) == 0
    assert read(a, capsys)["request"] == current["request"]
    b = kb.create_task(conn, title="dependent", assignee="adrian", parents=[a])
    carried = read(a, capsys)
    assert carried["warnings"][0]["dependents"] == [b]
    assert kb.claim_task(conn, a)
    assert read(a, capsys)["request"] == current["request"]
    assert command("resolve-wait", a, "--park", str(park), "--expect", carried["token"], "--json") != 0
    after = read(a, capsys)
    assert command("resolve-wait", a, "--park", str(park), "--expect", after["token"], "--json") == 0
    assert read(a, capsys)["request"] is None
    assert kb.get_task(conn, a).status == "running"
    assert not kb.list_comments(conn, a)
    records = conn.execute("SELECT kind,payload FROM task_events WHERE kind LIKE 'wait_%' ORDER BY id")
    assert [(kind, json.loads(payload)["park"]) for kind, payload in records] == [
        ("wait_carried", park), ("wait_resolved", park)]


def test_hold_and_owner_answer_do_not_release_another_stop(board, capsys):
    conn, _ = board
    task = kb.create_task(conn, title="stop", assignee="mark")
    assert kb.block_task(conn, task, reason="waits_for: adrian/operator", kind="needs_input")
    token = read(task, capsys)
    park = token["request"]["park"]
    assert command("resolve-wait", task, "--park", str(park), "--expect", token["token"], "--json") == 0
    current = read(task, capsys)
    assert current["request"] is None and kb.get_task(conn, task).status == "blocked"
    meta = kb.board_metadata_path("default")
    meta.parent.mkdir(parents=True, exist_ok=True)
    meta.write_text(json.dumps({"wait_holder": "holder"}))
    assert move(task, current["token"], "other", "hold") != 0
    assert move(task, current["token"], "holder", "hold") == 0
    assert kb.get_task(conn, task).status == "blocked" and kb.get_task(conn, task).assignee == "holder"


@pytest.mark.parametrize("status", ["blocked", "scheduled"])
def test_dashboard_refused_park_preserves_assignment(board, status):
    from fastapi import HTTPException
    from plugins.kanban.dashboard import plugin_api as dashboard

    a, b = pair(board[0])
    old = snapshot(board)
    payload = dashboard.UpdateTaskBody(status=status, assignee="other", block_reason=f"waits_for: {b}")
    with pytest.raises(HTTPException):
        dashboard.update_task(a, payload, board="default")
    assert snapshot(board) == old


def test_reopen_does_not_reactivate_cycle(board):
    from plugins.kanban.dashboard import plugin_api as dashboard

    conn, _ = board
    a, b = pair(conn)
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='done' WHERE id=?", (b,))
        kb._append_event(conn, b, "completed")
    assert kb.schedule_task(conn, a, reason=f"waits_for: {b}")
    old = snapshot(board)
    with pytest.raises(ValueError, match="cycle"):
        dashboard._set_status_direct(conn, b, "todo")
    assert snapshot(board) == old


def test_busy_writer_is_bounded_and_restores_timeout(board):
    import time
    from threading import Event, Thread

    conn, _ = board
    a, b = pair(conn)
    old = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    started, stop = Event(), Event()
    path = kb.kanban_db_path()

    def hold_lock():
        with kbc.connect_closing(path) as other, kb.write_txn(other):
            started.set()
            stop.wait(7)

    thread = Thread(target=hold_lock)
    thread.start()
    try:
        assert started.wait(10)
        start = time.monotonic()
        with pytest.raises(ValueError, match="busy"):
            kb.schedule_task(conn, b, reason=f"waits_for: {a}")
        assert time.monotonic() - start < 5.5
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == old
    finally:
        stop.set()
        thread.join(10)
    assert kb.schedule_task(conn, b, reason=f"waits_for: {a}")


def test_no_replacement_or_delegated_release(board, capsys, monkeypatch):
    from agent import delegation_context

    conn, _ = board
    a, _ = pair(conn)
    assert kb.schedule_task(conn, a, reason="waits_for: adrian/operator")
    before = read(a, capsys)
    assert kb.unblock_task(conn, a)
    assert kb.schedule_task(conn, a, reason="waits_for: adrian/operator")
    after = read(a, capsys)
    old = snapshot(board)
    assert move(a, after["token"], carry=before["request"]["park"]) != 0
    assert snapshot(board) == old
    monkeypatch.setattr(delegation_context, "kanban_path_is_fenced", lambda *_: True)
    assert move(a, after["token"]) != 0
    assert command("resolve-wait", a, "--park", str(after["request"]["park"]),
                   "--expect", after["token"], "--json") != 0
    assert snapshot(board) == old


def test_scoped_group_request_is_not_a_proven_local_wait(board, capsys):
    conn, _ = board
    a, b = pair(conn)
    reason = f"waits_for: {b} decision=verify result=plan revision=" + "a"*64
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='scheduled' WHERE id=?", (a,))
        kb._append_event(conn, a, "scheduled", {"reason": reason})
    current = read(a, capsys)
    assert current["verdict"] == "unknown" and current["reason"] == "ambiguous_wait"
    old = snapshot(board)
    assert move(a, current["token"]) != 0
    assert snapshot(board) == old


def test_conditional_release_regates_and_rejects_active_claim(board, capsys):
    conn, _ = board
    a, b = pair(conn)
    assert kb.schedule_task(conn, b, reason="waiting for input")
    assert move(b, read(b, capsys)["token"]) == 0
    assert kb.get_task(conn, b).status == "todo"
    assert kb.claim_task(conn, a)
    running = read(a, capsys)
    old = snapshot(board)
    assert move(a, running["token"], mode="assign") != 0
    assert json.loads(capsys.readouterr().out)["error"] == "busy"
    assert snapshot(board) == old


def test_dashboard_valid_park_assigns_after_validation(board):
    from plugins.kanban.dashboard import plugin_api as dashboard

    conn, _ = board
    a, _ = pair(conn)
    patch = dashboard.UpdateTaskBody(status="scheduled", assignee="other", block_reason="check with team")
    dashboard.update_task(a, patch, board="default")
    task = kb.get_task(conn, a)
    assert (task.assignee, task.status) == ("other", "scheduled")


@pytest.mark.parametrize("status", ["ready", "review"])
def test_claim_with_unreadable_parent_cannot_open_run(board, status):
    conn, _ = board
    task = kb.create_task(conn, title="dangling", assignee="mark")
    control = kb.create_task(conn, title="valid", assignee="owen")
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status=? WHERE id=?", (status, task))
        conn.execute("INSERT INTO task_links VALUES (?,?)", ("t_ffffffffffff", task))
    old = snapshot(board)
    claim = kb.claim_task if status == "ready" else kb.claim_review_task
    assert claim(conn, task) is None
    assert snapshot(board) == old
    assert kb.claim_task(conn, control)


def test_decomposition_with_inherited_cycle_is_atomic(board):
    from hermes_cli.kanban_db_graph import decompose_triage_task
    conn, _ = board
    root = kb.create_task(conn, title="root", triage=True)
    dependency = kb.create_task(conn, title="waiting", assignee="other", parents=[root])
    with kb.write_txn(conn):
        conn.execute("INSERT INTO task_links VALUES (?,?)", (dependency, root))
    old = snapshot(board)
    with pytest.raises(ValueError, match="cycle"):
        decompose_triage_task(conn, root, root_assignee=None, children=[{"title": "one"}, {"title": "two", "parents": [0]}])
    assert snapshot(board) == old


def test_native_future_deadline_preserves_wake(board):
    conn, _ = board
    a, b = pair(conn)
    assert command("schedule", a, f"waits_for: {b}", "--until", "2099-01-01T00:00:00Z") == 0
    assert kb.get_task(conn, a).scheduled_until is not None
    assert kb.get_task(conn, a).status == "scheduled"


def test_json_park_reads_one_snapshot(board, monkeypatch, capsys):
    from hermes_cli import kanban_db_waits as waits

    a, b = pair(board[0])
    reads = []
    observe = waits.evidence

    def check_snapshot(conn, *args, **kwargs):
        if kwargs.get("proposed") is None:
            reads.append(conn.in_transaction)
        return observe(conn, *args, **kwargs)

    monkeypatch.setattr(waits, "evidence", check_snapshot)
    assert command("schedule", b, f"waits_for: {a}", "--json") == 0
    assert json.loads(capsys.readouterr().out)["verdict"] == "clear"
    assert reads and all(reads)


@pytest.mark.parametrize("mode, reason", [
    ("assign", "bad\nreason"), ("assign", "x" + " " * 512), ("unsupported", "test"),
])
def test_invalid_move_preserves_owner(board, mode, reason, capsys):
    from hermes_cli import kanban_park, kanban_db_waits as waits

    conn, _ = board
    a, _ = pair(conn)
    assert kb.schedule_task(conn, a, reason="pause")
    current = read(a, capsys)
    old = snapshot(board)
    args = argparse.Namespace(kanban_action="guarded-move", task_id=a, mode=mode, reason=reason,
                              expect=current["token"], owner="adrian", carry_park=None)
    with pytest.raises(waits.WaitRefused) as refused:
        kanban_park.conditional_change(conn, args)
    assert refused.value.envelope == {"version": 1, "error": "invalid"}
    assert snapshot(board) == old


def test_worker_refused_with_current_proof(board, monkeypatch, capsys):
    import os
    from hermes_cli import kanban_park, kanban_db_waits as waits

    conn, _ = board
    a, _ = pair(conn)
    assert kb.schedule_task(conn, a, reason="waits_for: adrian/operator")
    current = read(a, capsys)
    token, park = current["token"], current["request"]["park"]
    old = snapshot(board)
    assert "HERMES_KANBAN_TASK" not in os.environ
    monkeypatch.setenv("HERMES_KANBAN_TASK", a)
    for action in ("guarded-move", "resolve-wait"):
        args = argparse.Namespace(kanban_action=action, task_id=a, expect=token, park=park,
                                  owner="adrian", mode="release", reason="return", carry_park=park)
        with pytest.raises(waits.WaitRefused) as refused:
            kanban_park.conditional_change(conn, args)
        assert refused.value.envelope == {"version": 1, "error": "denied"}
        rc = move(a, token, carry=park) if action == "guarded-move" else command(
            action, a, "--park", str(park), "--expect", token, "--json")
        assert rc != 0
        assert json.loads(capsys.readouterr().out) == {"version": 1, "error": "denied"}
        assert snapshot(board) == old


def test_timed_question_stays_visible_and_replacement_invalidates_release(board, capsys):
    conn, _ = board
    a, b = pair(conn)
    assert command("schedule", a, "waits_for: adrian/operator", "--until", "2099-01-01T00:00:00Z") == 0
    before = read(a, capsys)
    assert before["warnings"][0]["dependents"] == [b]
    assert kb.unblock_task(conn, a)
    assert kb.schedule_task(conn, a, reason="waits_for: adrian/operator")
    after = read(a, capsys)
    assert after["request"]["park"] != before["request"]["park"]
    old = snapshot(board)
    assert move(a, before["token"], carry=before["request"]["park"]) != 0
    assert snapshot(board) == old


def test_dashboard_reopen_with_assignment_refuses_both_changes(board):
    from fastapi import HTTPException
    from plugins.kanban.dashboard import plugin_api as dashboard

    conn, _ = board
    a, b = pair(conn)
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='done' WHERE id=?", (b,))
        kb._append_event(conn, b, "completed")
    assert kb.schedule_task(conn, a, reason=f"waits_for: {b}")
    old = snapshot(board)
    with pytest.raises(HTTPException):
        dashboard.update_task(b, dashboard.UpdateTaskBody(status="todo", assignee="other"), board="default")
    assert snapshot(board) == old


def test_guarded_transfer_preserves_reason_attribution(board, capsys):
    conn, _ = board
    a, _ = pair(conn)
    assert kb.schedule_task(conn, a, reason="pause")
    assert move(a, read(a, capsys)["token"]) == 0
    note = kb.list_comments(conn, a)[-1]
    assert note.author == kanban._profile_author() and note.body == "UNBLOCK: return to owner"
    metadata = kb.board_metadata_path("default")
    metadata.parent.mkdir(parents=True, exist_ok=True)
    metadata.write_text(json.dumps({"wait_holder": "holder"}))
    assert move(a, read(a, capsys)["token"], "holder", "hold") == 0
    note = kb.list_comments(conn, a)[-1]
    assert note.author == kanban._profile_author() and note.body == "SCHEDULED: return to owner"


def test_guarded_move_checks_the_original_tenant(board, capsys):
    conn, _ = board
    a, _ = pair(conn)
    assert kb.schedule_task(conn, a, reason="pause")
    token = read(a, capsys)["token"]
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET tenant='other' WHERE id=?", (a,))
    before = snapshot(board)
    assert move(a, token) != 0
    assert json.loads(capsys.readouterr().out)["error"] == "stale"
    assert snapshot(board) == before


@pytest.mark.parametrize("name", [
    "clear", "cycle", "unknown", "request", "warning", "carried", "resolved", "refused",
])
def test_producer_matches_published_evidence(board, name, monkeypatch):
    from hermes_cli import kanban_db_waits as waits

    root = Path(__file__).parents[1] / "fixtures/kanban/wait-evidence/v1"
    case = json.loads((root / "inputs.json").read_bytes())[name]
    seed = case["preimage"]
    monkeypatch.setattr(kb, "get_current_board", lambda: seed["board"])
    conn, _ = board
    a, b = seed["card"], "t_00000002"
    with kb.write_txn(conn):
        for cid, fact in seed["facts"].items():
            conn.execute("INSERT INTO tasks(id, title, status, assignee, created_at) VALUES (?, ?, ?, ?, 1)",
                         (cid, cid, fact["phase"], fact["owner"]))
            person = ("scheduled", {"reason": "waits_for: adrian/operator"})
            events = {
                "cycle": ("scheduled", {"reason": f"waits_for: {b}"}),
                "unknown": ("scheduled", {"reason": case.get("proposal")}),
                "request": person, "warning": person,
                "carried": ("wait_carried", seed["request"]),
                "resolved": ("wait_resolved", {"park": 17}),
            }
            kind, payload = events.get(name if cid == a else None, ("created", {}))
            conn.execute("INSERT INTO task_events(id, task_id, kind, payload, created_at) VALUES (?, ?, ?, ?, 1)",
                         (fact["event"], cid, kind, json.dumps(payload)))
        if b in seed["facts"]:
            kb._link(conn, a, b)
    before = snapshot(board)
    if name == "refused":
        with pytest.raises(waits.WaitRefused) as rejected:
            kb.schedule_task(conn, a, reason=case["proposal"])
        result = rejected.value.envelope
    else:
        result = waits.evidence(conn, a)
    assert before == snapshot(board)
    assert waits.canonical(result) == (root / f"{name}.json").read_bytes()


def test_reopen_rolls_back_reactivated_descendant_cycle(board):
    from fastapi import HTTPException
    from plugins.kanban.dashboard import plugin_api as dashboard

    conn, _ = board
    parent = kb.create_task(conn, title="done")
    assert kb.complete_task(conn, parent, summary="parent work recorded")
    child = kb.create_task(conn, title="dependent", parents=[parent])
    assert kb.complete_task(conn, child, summary="child work recorded")
    other = kb.create_task(conn, title="waiting")
    kb.link_tasks(conn, other, child)
    assert kb.schedule_task(conn, other, reason=f"waits_for: {child}")
    old = snapshot(board)
    with pytest.raises(HTTPException) as exc:
        dashboard.update_task(parent, dashboard.UpdateTaskBody(status="todo"), board="default")
    assert child in str(exc.value.detail) and other in str(exc.value.detail)
    assert snapshot(board) == old


@pytest.mark.parametrize("value", ["2099-03-12T12:00:00Z", "bad", "2001-01-01T00:00:00Z"])
def test_combined_assignment_preserves_native_schedule(board, value):
    from fastapi import HTTPException
    from hermes_cli.kanban_db_schedule import resolve_deadline
    from plugins.kanban.dashboard import plugin_api as dashboard

    conn, _ = board
    card = kb.create_task(conn, title="deadline", assignee="mark")
    reason = f"waits_for: adrian/operator; SCHEDULED_UNTIL={value}"
    patch = dashboard.UpdateTaskBody(status="scheduled", assignee="other", block_reason=reason)
    old = snapshot(board)
    if value.startswith("2099"):
        dashboard.update_task(card, patch, board="default")
        expected = resolve_deadline(reason, None)
        assert expected and kb.get_task(conn, card).scheduled_until == expected
        event = conn.execute("SELECT payload FROM task_events WHERE kind='scheduled' AND task_id=?", (card,)).fetchone()
        assert json.loads(event[0])["scheduled_until"] == expected
    else:
        with pytest.raises(HTTPException):
            dashboard.update_task(card, patch, board="default")
        assert snapshot(board) == old


def test_parent_demotion_retains_carried_question(board, capsys):
    conn, _ = board
    a, b = pair(conn)
    assert kb.schedule_task(conn, a, reason="waits_for: adrian/operator")
    before = read(a, capsys)
    assert move(a, before["token"], carry=before["request"]["park"]) == 0
    parent = kb.create_task(conn, title="new parent")
    assert kb.link_tasks(conn, parent, a)
    after = read(a, capsys)
    assert after["request"] == before["request"]
    assert after["warnings"][0]["dependents"] == [b]
    assert kb.schedule_task(conn, a, reason="new request")
    assert read(a, capsys)["request"] is None


def test_cli_busy_includes_initialization(board, capsys):
    import time
    from threading import Event, Thread

    conn, _ = board
    a, _ = pair(conn)
    before = snapshot(board)
    ready, release = Event(), Event()
    path = kb.kanban_db_path()

    def busy():
        with kbc.connect_closing(path) as peer, kb.write_txn(peer):
            ready.set()
            release.wait(7)

    worker = Thread(target=busy)
    worker.start()
    try:
        assert ready.wait(10)
        start = time.monotonic()
        assert command("schedule", a, "pause", "--json") != 0
        assert time.monotonic() - start < 5.5
        assert json.loads(capsys.readouterr().out) == {"version": 1, "error": "busy"}
        assert snapshot(board) == before
    finally:
        release.set()
        worker.join(10)
    assert command("schedule", a, "pause", "--json") == 0


def test_invalid_until_returns_a_structured_error(board, capsys):
    a, _ = pair(board[0])
    old = snapshot(board)
    assert command("schedule", a, "test", "--until", "bad", "--json") != 0
    assert json.loads(capsys.readouterr().out) == {"version": 1, "error": "invalid"}
    assert snapshot(board) == old


def test_question_ignores_disconnected_cards(board, capsys):
    from hermes_cli.kanban_db_waits import _LIMIT_CARDS

    conn, _ = board
    a, b = pair(conn)
    with kb.write_txn(conn):
        conn.executemany(
            "INSERT INTO tasks(id, title, status, created_at) VALUES (?, 'other', 'ready', 1)",
            [(f"other_{i}",) for i in range(_LIMIT_CARDS + 1)],
        )
    assert command("schedule", a, "waits_for: adrian/operator", "--json") == 0
    assert json.loads(capsys.readouterr().out)["warnings"][0]["dependents"] == [b]
    assert read(a, capsys)["warnings"][0]["dependents"] == [b]


def test_incomplete_json_park_evidence_rolls_back(board, monkeypatch, capsys):
    from hermes_cli import kanban_db_waits as waits
    a, _ = pair(board[0])
    old = snapshot(board)
    observe = waits.evidence

    def unavailable(conn, *args, **kwargs):
        if kwargs.get("proposed") is None:
            raise waits.WaitRefused("Incomplete", {"version": 1, "error": "incomplete"})
        return observe(conn, *args, **kwargs)

    monkeypatch.setattr(waits, "evidence", unavailable)
    assert command("schedule", a, "pause", "--json") != 0
    assert snapshot(board) == old
    assert json.loads(capsys.readouterr().out)["error"] == "incomplete"


def test_decompose_identifies_ordered_sibling_loop(board):
    from hermes_cli.kanban_db_graph import decompose_triage_task

    conn, _ = board
    root = kb.create_task(conn, title="root", triage=True)
    old = snapshot(board)
    children = [{"title": "first", "parents": [1]}, {"title": "second", "parents": [0]}]
    with pytest.raises(ValueError) as exc:
        decompose_triage_task(conn, root, root_assignee=None, children=children)
    assert "child[0] -> child[1] -> child[0]" in str(exc.value)
    assert snapshot(board) == old


def test_impossible_offset_is_not_a_deadline(board):
    a, b = pair(board[0])
    old = snapshot(board)
    with pytest.raises(ValueError):
        kb.schedule_task(board[0], a, reason=f"waits_for: {b} until 2099-01-01T00:00:00+00:99")
    assert snapshot(board) == old


def test_unbacked_timer_does_not_break_a_cycle(board, capsys):
    conn, _ = board
    a, b = pair(conn)
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='scheduled' WHERE id=?", (a,))
        kb._append_event(conn, a, "scheduled", {"reason": f"waits_for: {b}", "scheduled_until": "bad"})
    assert read(a, capsys)["verdict"] in ("cycle", "unknown")


def test_decision_list_discloses_damaged_history(board, capsys):
    conn, _ = board
    a, _ = pair(conn)
    assert kb.schedule_task(conn, a, reason="waits_for: adrian/operator")
    with kb.write_txn(conn):
        conn.execute("UPDATE task_events SET payload='{' WHERE kind='scheduled' AND task_id=?", (a,))
    meta = kb.board_metadata_path("default")
    meta.parent.mkdir(parents=True, exist_ok=True)
    meta.write_text(json.dumps({"wait_operator": kanban._profile_author()}))
    assert command("wait-check", "--decisions", "--json") != 0
    assert json.loads(capsys.readouterr().out)["error"] == "incomplete"


def test_dashboard_drag_does_not_reactivate_a_superseded_park(board, capsys):
    from plugins.kanban.dashboard import plugin_api as dashboard

    conn, _ = board
    a = kb.create_task(conn, title="first")
    b = kb.create_task(conn, title="second")
    for attempt in range(kb.BLOCK_RECURRENCE_LIMIT):
        if attempt:
            assert kb.unblock_task(conn, a)
        assert kb.block_task(conn, a, reason=f"waits_for: {b}", kind="needs_input")
    assert kb.get_task(conn, a).status == "triage"
    dashboard.update_task(a, dashboard.UpdateTaskBody(status="ready"), board="default")
    assert kb.schedule_task(conn, b, reason=f"waits_for: {a}")
    dashboard.update_task(a, dashboard.UpdateTaskBody(status="triage"), board="default")
    assert read(a, capsys)["verdict"] == "clear"


def test_same_phase_dashboard_update_preserves_pending_prerequisite(board):
    from fastapi import HTTPException
    from plugins.kanban.dashboard import plugin_api as dashboard

    conn, _ = board
    a = kb.create_task(conn, title="first")
    b = kb.create_task(conn, title="second")
    for attempt in range(kb.BLOCK_RECURRENCE_LIMIT):
        if attempt:
            assert kb.unblock_task(conn, a)
        assert kb.block_task(conn, a, reason=f"waits_for: {b}", kind="needs_input")
    assert kb.get_task(conn, a).status == "triage"
    closing = dashboard.UpdateTaskBody(status="scheduled", block_reason=f"waits_for: {a}")
    with pytest.raises(HTTPException):
        dashboard.update_task(b, closing, board="default")
    change = dashboard.UpdateTaskBody(status="triage", priority=7)
    dashboard.update_task(a, change, board="default")
    assert kb.get_task(conn, a).priority == 7
    old = snapshot(board)
    with pytest.raises(HTTPException) as exc:
        dashboard.update_task(b, closing, board="default")
    assert a in str(exc.value.detail) and b in str(exc.value.detail)
    assert snapshot(board) == old


def test_warning_member_missing_its_own_target_does_not_block_requester(board, capsys):
    conn, _ = board
    a, b = pair(conn)
    assert kb.schedule_task(conn, a, reason="waits_for: adrian/operator")
    initial = read(a, capsys)
    assert move(a, initial["token"], carry=initial["request"]["park"]) == 0
    target = kb.create_task(conn, title="later removed")
    assert kb.schedule_task(conn, b, reason=f"waits_for: {target}")
    assert kb.delete_task(conn, target)
    after = read(a, capsys)
    assert after["verdict"] == "clear"
    assert after["warnings"][0]["dependents"] == [b]
    assert command("wait-check", b, "--json") != 0
    assert kb.claim_task(conn, a)


@pytest.mark.parametrize("marker", ["2020-01-01T00:00:00Z", "2099-01-01T00:00:00Z"])
def test_guarded_hold_reason_cannot_arm_a_native_timer(board, capsys, marker):
    conn, _ = board
    a, _ = pair(conn)
    metadata = kb.board_metadata_path("default")
    metadata.parent.mkdir(parents=True, exist_ok=True)
    metadata.write_text(json.dumps({"wait_holder": "holder"}))
    reason = f"waiting for approval; old reminder SCHEDULED_UNTIL={marker}"
    assert command("guarded-move", a, "--expect", read(a, capsys)["token"], "--owner", "holder",
                   "--mode", "hold", "--reason", reason, "--json") == 0
    kb.recompute_ready(conn)
    held = kb.get_task(conn, a)
    assert held.status == "scheduled" and held.scheduled_until is None
    assert kb.claim_task(conn, a) is None


def guarded_completion_request(conn, card, capsys):
    task = kb.get_task(conn, card)
    notes = sorted(kb.list_comments(conn, card), key=lambda note: (note.created_at, note.author, note.body))
    projection = {"title": task.title or "", "body": task.body or "",
                  "comments": [[note.author, note.body, note.created_at] for note in notes]}
    revision = hashlib.sha256(json.dumps(projection, sort_keys=True, ensure_ascii=False,
                                         separators=(",", ":")).encode()).hexdigest()
    evidence = read(card, capsys)
    assert evidence["capabilities"] == {"guarded_completion": 1}
    token = evidence["token"]
    attempt = "f01" * 10 + "ab"
    summary = f"conveyor-finish {attempt} OPS-593 done"
    args = ("guarded-complete", card, "--expect", token, "--revision", revision, "--tenant",
            "conveyor", "--attempt", attempt, "--summary", summary, "--json")
    receipt = {"version": 1, "attempt": attempt, "revision": revision, "wait_token": token}
    return args, receipt, summary


def test_guarded_complete_records_matching_receipt(board, capsys):
    conn, effects = board
    card = kb.create_task(conn, title="Résumé", body="Signed task", tenant="conveyor", assignee="conveyor")
    kb.add_comment(conn, card, "conveyor", "signed terminal fixture")
    args, receipt, summary = guarded_completion_request(conn, card, capsys)
    assert command(*args) == 0
    reply = json.loads(capsys.readouterr().out)
    assert reply == {"version": 1, "board": kb.get_current_board(), "card": card,
                     "guarded_completion": receipt}
    assert kb.get_task(conn, card).status == "done"
    [event] = [event for event in kb.list_events(conn, card) if event.kind == "completed"]
    assert event.payload["guarded_completion"] == receipt
    assert event.payload["summary"] == summary
    assert effects.count("kanban_task_completed") == 1
    assert command("show", card, "--json") == 0
    history = json.loads(capsys.readouterr().out)["events"]
    assert any(row["id"] == event.id and row["payload"]["guarded_completion"] == receipt for row in history)
    before_retry = snapshot(board)
    assert command(*args) == 1
    assert json.loads(capsys.readouterr().out) == {"version": 1, "error": "stale"}
    assert snapshot(board) == before_retry


@pytest.mark.parametrize("change", ["in-place-comment", "link", "repark", "owner", "tenant", "pr-contract"])
def test_guarded_complete_refuses_without_side_effects(board, capsys, change):
    conn, _ = board
    contract = "https://github.com/org/repo/pull/1" if change == "pr-contract" else None
    card = kb.create_task(conn, title="Card", tenant="conveyor", assignee="conveyor",
                          completion_contract=contract)
    kb.add_comment(conn, card, "conveyor", "signed terminal fixture")
    args, _, _ = guarded_completion_request(conn, card, capsys)
    def edit_comment():
        with kbc.write_txn(conn):
            conn.execute("UPDATE task_comments SET body = ? WHERE task_id = ?", ("changed", card))

    def add_parent():
        parent = kb.create_task(conn, title="New prerequisite")
        kb.link_tasks(conn, parent, card)

    def repark():
        assert kb.schedule_task(conn, card, reason="independent hold")

    def reassign():
        assert kb.reassign_task(conn, card, "adrian")

    mutate = {"in-place-comment": edit_comment, "link": add_parent, "repark": repark, "owner": reassign}
    if change in mutate:
        mutate[change]()
    if change == "tenant":
        args = (*args[:7], "other", *args[8:])
    before = snapshot(board)
    assert command(*args) == 1
    refusal = json.loads(capsys.readouterr().out)
    assert refusal == {"version": 1, "error": "denied" if change == "pr-contract" else "stale"}
    assert snapshot(board) == before


def test_guarded_completion_rolls_back_when_completion_event_cannot_be_written(board, capsys, monkeypatch):
    conn, _ = board
    card = kb.create_task(conn, title="Card", tenant="conveyor", assignee="conveyor")
    args, _, _ = guarded_completion_request(conn, card, capsys)
    before = snapshot(board)
    append_event = kb._append_event

    def fail_completion(conn, task_id, kind, *args, **kwargs):
        if kind == "completed":
            raise RuntimeError("completion event write interrupted")
        return append_event(conn, task_id, kind, *args, **kwargs)

    monkeypatch.setattr(kb, "_append_event", fail_completion)
    assert command(*args) == 1
    assert json.loads(capsys.readouterr().out) == {"version": 1, "error": "internal"}
    assert snapshot(board) == before


@pytest.mark.parametrize("worker", [True, False])
def test_schedule_proves_run_only_when_the_caller_supplies_its_run(board, capsys, monkeypatch, worker):
    conn, _ = board
    monkeypatch.setattr(kb.time, "time", lambda: 1797060004)
    card = kb.create_task(conn, title="Card", assignee="adrian")
    claim = kb.claim_task(conn, card, expect_assignee="adrian")
    assert claim is not None and claim.current_run_id is not None
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_RUN_ID", raising=False)
    if worker:
        monkeypatch.setenv("HERMES_KANBAN_TASK", card)
        monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(claim.current_run_id))
    assert command("schedule", card, "implement done") == 0
    capsys.readouterr()
    [park] = [event for event in kb.list_events(conn, card) if event.kind == "scheduled"]
    assert park.run_id == claim.current_run_id
    if worker:
        root = Path(__file__).resolve().parents[1] / "fixtures/kanban/guarded-completion/v1"
        expected = json.loads((root / "example.json").read_bytes())["verified_worker_park"]
        assert command("show", card, "--json") == 0
        [event] = [row for row in json.loads(capsys.readouterr().out)["events"] if row["kind"] == "scheduled"]
        assert event == expected
    else:
        assert "verified_run" not in park.payload


@pytest.mark.parametrize("invalid", ["already-ended", "missing", "other-task", "ignored-update"])
def test_worker_schedule_requires_closing_its_own_run(board, capsys, monkeypatch, invalid):
    conn, _ = board
    card = kb.create_task(conn, title="Card", assignee="adrian")
    claim = kb.claim_task(conn, card, expect_assignee="adrian")
    assert claim is not None and claim.current_run_id is not None
    run = claim.current_run_id
    other = kb.create_task(conn, title="Other card", assignee="adrian")
    with kbc.write_txn(conn):
        if invalid == "already-ended":
            conn.execute("UPDATE task_runs SET ended_at = 1797060004 WHERE id = ?", (run,))
        elif invalid == "missing":
            conn.execute("DELETE FROM task_runs WHERE id = ?", (run,))
        elif invalid == "other-task":
            conn.execute("UPDATE task_runs SET task_id = ? WHERE id = ?", (other, run))
        else:
            conn.execute(
                "CREATE TRIGGER skip_close BEFORE UPDATE OF ended_at ON task_runs "
                "BEGIN SELECT RAISE(IGNORE); END"
            )
    monkeypatch.setenv("HERMES_KANBAN_TASK", card)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run))
    before = snapshot(board)
    assert command("schedule", card, "implement done") == 1
    capsys.readouterr()
    assert snapshot(board) == before


def test_guarded_completion_refuses_a_worker_invocation(board, capsys, monkeypatch):
    conn, _ = board
    card = kb.create_task(conn, title="Card", tenant="conveyor", assignee="conveyor")
    args, _, _ = guarded_completion_request(conn, card, capsys)
    before = snapshot(board)
    monkeypatch.setenv("HERMES_KANBAN_TASK", card)
    assert command(*args) == 1
    assert json.loads(capsys.readouterr().out) == {"version": 1, "error": "denied"}
    assert snapshot(board) == before


def test_guarded_completion_uses_the_shared_revision_bytes(board, capsys, monkeypatch):
    conn, _ = board
    monkeypatch.setattr(kb.time, "time", lambda: 1797060004)
    root = Path(__file__).resolve().parents[1] / "fixtures/kanban/guarded-completion/v1"
    preimage = (root / "revision-preimage.json").read_bytes()
    projection = json.loads(preimage)
    fixture = json.loads((root / "example.json").read_bytes())
    assert hashlib.sha256(preimage).hexdigest() == fixture["revision"]
    assert projection["comments"][0][2] == projection["comments"][1][2]
    monkeypatch.setattr(kb, "_new_task_id", lambda: fixture["card"])
    task = kb.create_task(conn, tenant=fixture["tenant"], assignee=fixture["holder"],
                          title=projection["title"], body=projection["body"])
    with kbc.write_txn(conn):
        for author, body, timestamp in reversed(projection["comments"]):
            kb._insert_comment(conn, task, author, body, timestamp)
    token = read(task, capsys)["token"]
    assert command("guarded-complete", task, "--expect", token, "--tenant", fixture["tenant"],
                   "--revision", fixture["revision"], "--attempt", fixture["attempt"],
                   "--summary", fixture["summary"], "--json") == 0
    assert json.loads(capsys.readouterr().out) == fixture["success"]
    assert command("show", task, "--json") == 0
    [event] = [row for row in json.loads(capsys.readouterr().out)["events"] if row["kind"] == "completed"]
    assert event == fixture["completed_event"]


@pytest.mark.parametrize("change", ["claim", "unsatisfied-parent", "oversize"])
def test_guarded_completion_refuses_ineligible_matching_card(board, capsys, change):
    conn, _ = board
    card = kb.create_task(conn, title="Card", tenant="conveyor", assignee="conveyor")
    if change == "claim":
        assert kb.claim_task(conn, card, expect_assignee="conveyor") is not None
    elif change == "unsatisfied-parent":
        parent = kb.create_task(conn, title="Unfinished parent")
        kb.link_tasks(conn, parent, card)
        with kbc.write_txn(conn):
            conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (card,))
    else:
        kb.add_comment(conn, card, "conveyor", "x" * (1024 * 1024))
    args, _, _ = guarded_completion_request(conn, card, capsys)
    before = snapshot(board)
    assert command(*args) == 1
    refusal = {"claim": "stale", "unsatisfied-parent": "denied", "oversize": "incomplete"}
    assert json.loads(capsys.readouterr().out) == {"version": 1, "error": refusal[change]}
    assert snapshot(board) == before


def test_guarded_completion_refuses_while_another_writer_holds_the_board(board, capsys, monkeypatch):
    from contextlib import contextmanager

    conn, _ = board
    card = kb.create_task(conn, title="Card", tenant="conveyor", assignee="conveyor")
    args, _, _ = guarded_completion_request(conn, card, capsys)
    before = snapshot(board)
    write_txn = kb.write_txn

    @contextmanager
    def short_transaction(connection, **kwargs):
        connection.execute("PRAGMA busy_timeout=10")
        with write_txn(connection, **kwargs):
            yield connection

    with kbc.write_txn(conn):
        monkeypatch.setattr(kb, "write_txn", short_transaction)
        assert command(*args) == 1
        assert json.loads(capsys.readouterr().out) == {"version": 1, "error": "busy"}
    assert snapshot(board) == before


def test_guarded_completion_preserves_goal_judge_gate(board, capsys):
    conn, _ = board
    card = kb.create_task(conn, title="Goal", tenant="conveyor", assignee="conveyor", goal_mode=True)
    args, _, _ = guarded_completion_request(conn, card, capsys)
    before = snapshot(board)
    assert command(*args) == 1
    assert json.loads(capsys.readouterr().out) == {"version": 1, "error": "denied"}
    assert snapshot(board) == before


def test_guarded_completion_reports_uncertainty_after_commit(board, capsys, monkeypatch):
    from hermes_cli.kanban_completion import guarded

    conn, _ = board
    card = kb.create_task(conn, title="Card", tenant="conveyor", assignee="conveyor")
    args, receipt, _ = guarded_completion_request(conn, card, capsys)

    def fail_after_commit(*args, **kwargs):
        raise PermissionError("post-commit cleanup unavailable")

    monkeypatch.setattr(guarded, "_after_completion", fail_after_commit)
    assert command(*args) != 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "check the completion receipt" in captured.err
    assert command("show", card, "--json") == 0
    observed = json.loads(capsys.readouterr().out)
    assert observed["task"]["status"] == "done"
    [event] = [event for event in observed["events"] if event["kind"] == "completed"]
    assert event["payload"]["guarded_completion"] == receipt


def test_guarded_completion_does_not_initialize_missing_board(tmp_path, monkeypatch, capsys):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    path = kb.kanban_db_path()
    assert path.is_relative_to(home)
    attempt = "a" * 32
    assert command("guarded-complete", "t_0123456789abcdef", "--expect", "a" * 64,
                   "--revision", "b" * 64, "--attempt", attempt, "--tenant", "conveyor",
                   "--summary", f"conveyor-finish {attempt} OPS-593 done", "--json") != 0
    assert json.loads(capsys.readouterr().out)["error"] == "internal"
    assert not path.exists()


def test_guarded_completion_serializes_a_competing_writer_and_exposes_committed_receipt(
    board, capsys, monkeypatch,
):
    import sqlite3
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing
    from threading import Event

    from hermes_cli.kanban_completion import guarded

    conn, _ = board
    card = kb.create_task(conn, title="Card", tenant="conveyor", assignee="conveyor")
    args, receipt, _ = guarded_completion_request(conn, card, capsys)
    written, attempting = Event(), Event()
    complete_locked = guarded._write_completion_locked
    observed = []

    def checkpoint(*args, **kwargs):
        result = complete_locked(*args, **kwargs)
        written.set()
        assert attempting.wait(timeout=10)
        return result

    def competing_writer():
        assert written.wait(timeout=10)
        with kbc.connect_initialized_board() as other:
            attempting.set()
            with kbc.write_txn(other):
                return other.execute("UPDATE tasks SET status = 'blocked' WHERE id = ? AND status = 'ready'",
                                     (card,)).rowcount

    def read_committed_hook(kind, *_args, **_kwargs):
        if kind == "kanban_task_completed":
            path = kb.kanban_db_path()
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as observer:
                status = observer.execute("SELECT status FROM tasks WHERE id=?", (card,)).fetchone()[0]
                payload = observer.execute(
                    "SELECT payload FROM task_events WHERE task_id=? AND kind='completed'", (card,)
                ).fetchone()[0]
                observed.append((status, json.loads(payload)["guarded_completion"]))

    monkeypatch.setattr(guarded, "_write_completion_locked", checkpoint)
    monkeypatch.setattr(kb, "_fire_task_hook", read_committed_hook)
    with ThreadPoolExecutor(max_workers=1) as executor:
        competing = executor.submit(competing_writer)
        assert command(*args) == 0
        assert competing.result(timeout=10) == 0
    assert observed == [("done", receipt)]


def test_guarded_completion_refuses_a_carried_decision(board, capsys):
    conn, _ = board
    card = kb.create_task(conn, title="Card", tenant="conveyor", assignee="conveyor")
    assert kb.schedule_task(conn, card, reason="waits_for: adrian/operator")
    parked = read(card, capsys)
    assert move(card, parked["token"], owner="conveyor", carry=parked["request"]["park"]) == 0
    capsys.readouterr()
    assert kb.get_task(conn, card).status == "ready"
    args, _, _ = guarded_completion_request(conn, card, capsys)
    before = snapshot(board)
    assert command(*args) == 1
    root = Path(__file__).resolve().parents[1] / "fixtures/kanban/guarded-completion/v1"
    expected = json.loads((root / "example.json").read_bytes())["active_decision_refusal"]
    assert json.loads(capsys.readouterr().out) == expected
    assert snapshot(board) == before


def test_guarded_completion_refuses_legacy_event_ids_without_migrating(board, capsys):
    from hermes_cli import kanban_db_waits as waits

    conn, _ = board
    card = kb.create_task(conn, title="Card", assignee="conveyor", tenant="conveyor")
    args, _, _ = guarded_completion_request(conn, card, capsys)
    with kbc.write_txn(conn):
        conn.execute("ALTER TABLE task_events RENAME TO modern_events")
        conn.execute("CREATE TABLE task_events (id TEXT PRIMARY KEY, task_id TEXT NOT NULL, "
                     "run_id INTEGER, kind TEXT NOT NULL, payload TEXT, created_at INTEGER NOT NULL)")
        conn.execute("INSERT INTO task_events SELECT * FROM modern_events")
        conn.execute("DROP TABLE modern_events")
    token = waits.evidence(conn, card)["token"]
    args = (*args[:3], token, *args[4:])
    schema = conn.execute("SELECT sql FROM sqlite_master WHERE name='task_events'").fetchone()[0]
    before = snapshot(board)
    assert command(*args) == 1
    assert json.loads(capsys.readouterr().out) == {"version": 1, "error": "incomplete"}
    assert snapshot(board) == before
    assert conn.execute("SELECT sql FROM sqlite_master WHERE name='task_events'").fetchone()[0] == schema


def test_resolve_wait_records_who_resolved_it(board, capsys, monkeypatch):
    conn, _ = board
    monkeypatch.setattr(kanban, "_profile_author", lambda: "claude-code-seth")
    task = kb.create_task(conn, title="stop", assignee="mark")
    assert kb.block_task(conn, task, reason="waits_for: adrian/operator", kind="needs_input")
    token = read(task, capsys)
    park = token["request"]["park"]
    assert command("resolve-wait", task, "--park", str(park), "--expect", token["token"], "--json") == 0
    payloads = [json.loads(p) for (p,) in conn.execute(
        "SELECT payload FROM task_events WHERE task_id=? AND kind='wait_resolved'", (task,))]
    assert payloads == [{"park": park, "actor": "claude-code-seth"}]


def test_refused_resolve_wait_records_no_event(board, capsys, monkeypatch):
    conn, _ = board
    monkeypatch.setattr(kanban, "_profile_author", lambda: "claude-code-seth")
    task = kb.create_task(conn, title="stop", assignee="mark")
    assert kb.block_task(conn, task, reason="waits_for: adrian/operator", kind="needs_input")
    token = read(task, capsys)
    assert command("resolve-wait", task, "--park", str(token["request"]["park"] + 1),
                   "--expect", token["token"], "--json") != 0
    assert not conn.execute("SELECT 1 FROM task_events WHERE task_id=? AND kind='wait_resolved'", (task,)).fetchone()


PERSON_STYLE = ("waits_for: adrian: D-1 \u2014 where to publish. writerflow/hermes-agent is public and no branch "
                "has the live head. Recommend: push the carry base. Plan and runbook are with Theo ({card}).")


def _park_by_events(board, card, kind, reason):
    """Park a card the way a pre-install board holds it: raw events, no new-code validation."""
    conn, _ = board
    status = {"blocked": "blocked", "scheduled": "scheduled"}[kind]
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status=? WHERE id=?", (status, card))
        kb._append_event(conn, card, kind, {"reason": reason})


def test_usual_person_wait_wording_is_accepted_when_it_names_a_card(board):
    conn, _ = board
    other = kb.create_task(conn, title="review", assignee="theo")
    reason = PERSON_STYLE.format(card=other)
    blocked = kb.create_task(conn, title="blocked", assignee="owen")
    assert kb.block_task(conn, blocked, reason=reason, kind="needs_input")
    scheduled = kb.create_task(conn, title="scheduled", assignee="owen")
    assert kb.schedule_task(conn, scheduled, reason=reason)


def test_card_wait_with_a_parenthetical_note_is_accepted(board, capsys):
    conn, _ = board
    dep = kb.create_task(conn, title="dep", assignee="maya")
    card = kb.create_task(conn, title="waiting", assignee="owen")
    assert kb.schedule_task(conn, card, reason=f"waits_for: {dep} (re-check on the reworded head)")
    current = read(card, capsys)
    assert dep in current["path"] or current["verdict"] != "unknown", current


@pytest.mark.parametrize("clause", ["{a} and {b}", "{a} {b}", "{a} (then {b})"])
def test_card_list_that_hides_a_second_card_is_still_refused(board, clause):
    conn, _ = board
    a = kb.create_task(conn, title="a", assignee="maya")
    b = kb.create_task(conn, title="b", assignee="maya")
    card = kb.create_task(conn, title="waiting", assignee="owen")
    with pytest.raises(Exception) as refused:
        assert kb.schedule_task(conn, card, reason="waits_for: " + clause.format(a=a, b=b))
    assert "ambiguous_wait" in str(refused.value) or "ambiguous" in repr(getattr(refused.value, "envelope", ""))


def test_card_parked_in_person_wording_before_install_accepts_children_and_links(board):
    conn, _ = board
    other = kb.create_task(conn, title="review", assignee="theo")
    parked = kb.create_task(conn, title="parked", assignee="owen")
    _park_by_events(board, parked, "blocked", PERSON_STYLE.format(card=other))
    child = kb.create_task(conn, title="child", assignee="mark", parents=[parked])
    assert child
    late = kb.create_task(conn, title="late", assignee="mark")
    assert kb.link_tasks(conn, parked, late) is not False


def test_unreadable_wait_text_stops_only_its_own_card(board, capsys):
    conn, _ = board
    a = kb.create_task(conn, title="a", assignee="maya")
    b = kb.create_task(conn, title="b", assignee="maya")
    parked = kb.create_task(conn, title="parked", assignee="owen")
    _park_by_events(board, parked, "blocked", f"waits_for: {a} and {b}")
    assert read(parked, capsys)["verdict"] == "unknown"
    child = kb.create_task(conn, title="child", assignee="mark", parents=[parked])
    assert child
    assert read(child, capsys)["verdict"] in ("clear", "wait")
