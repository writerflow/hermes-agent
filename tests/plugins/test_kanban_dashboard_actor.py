"""OPS-638: dashboard writers (PATCH, bulk, drag) record the verified actor and a receipt.

The actor is ``_dashboard_author(request)``: a provider-verified session wins and
cannot be overridden by the client; loopback and the shared session-token
provider name the host OS user (not a person). ``via`` is ``dashboard``.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc

API = "/api/plugins/kanban"
FUTURE = "2099-01-01T00:00:00+00:00"
LIVE_HOLD_DDL = Path(__file__).resolve().parents[1] / "hermes_cli" / "fixtures" / "live_hold_ddl.sql"


def _plugin_module():
    repo_root = Path(__file__).resolve().parents[2]
    plugin_file = repo_root / "plugins" / "kanban" / "dashboard" / "plugin_api.py"
    spec = importlib.util.spec_from_file_location("hermes_dashboard_plugin_kanban_actor_test", plugin_file)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


@pytest.fixture
def plugin(kanban_home, monkeypatch):
    mod = _plugin_module()
    monkeypatch.setattr(mod, "_host_user", lambda: "hostuser")
    return mod


def _client(plugin, session=None):
    app = FastAPI()

    if session is not None:
        @app.middleware("http")
        async def _fake_auth(request, call_next):
            request.state.session = session
            return await call_next(request)

    app.include_router(plugin.router, prefix=API)
    return TestClient(app)


def _person(name="Mani"):
    return SimpleNamespace(display_name=name, email=f"{name}@example.com", user_id="u-1",
                           provider="self-hosted", issuer="")


def _token_session():
    return SimpleNamespace(display_name="Deployment session token", email="", user_id="deployment-token",
                           provider="session-token", issuer="")


def _receipts(conn, tid, kind=None):
    sql, args = "SELECT * FROM task_transition_receipts WHERE task_id = ?", [tid]
    if kind:
        sql, args = sql + " AND operation_kind = ?", args + [kind]
    return conn.execute(sql, args).fetchall()


def _last_event(conn, tid, kind):
    evs = [e for e in kb.list_events(conn, tid) if e.kind == kind]
    return evs[-1], conn.execute(
        "SELECT MAX(id) FROM task_events WHERE task_id=? AND kind=?", (tid, kind)).fetchone()[0]


def _expect(conn, tid, op_kind, event_kind, actor):
    rows = _receipts(conn, tid, op_kind)
    assert len(rows) == 1, f"{op_kind}: {len(rows)} receipts"
    ev, ev_id = _last_event(conn, tid, event_kind)
    assert rows[0]["event_id"] == ev_id
    assert ev.payload["actor"] == actor
    assert ev.payload["via"] == "dashboard"


def _new(status=None, **kw):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="t", assignee="w", **kw)
        if status:
            conn.execute("UPDATE tasks SET status=? WHERE id=?", (status, tid))
            conn.commit()
    return tid


# --- 2. archive: PATCH and bulk ----------------------------------------------------

@pytest.mark.parametrize("route", ["patch", "bulk"])
def test_archive_by_verified_session_records_that_person(plugin, route):
    c = _client(plugin, _person("Mani"))
    tid = _new()
    if route == "patch":
        r = c.patch(f"{API}/tasks/{tid}", json={"status": "archived"})
    else:
        r = c.post(f"{API}/tasks/bulk", json={"ids": [tid], "archive": True})
    assert r.status_code == 200, r.text
    with kbc.connect() as conn:
        _expect(conn, tid, "archive", "archived", "Mani")


@pytest.mark.parametrize("route", ["patch", "bulk"])
def test_archive_on_loopback_records_the_host_user(plugin, route):
    c = _client(plugin)
    tid = _new()
    r = (c.patch(f"{API}/tasks/{tid}", json={"status": "archived"}) if route == "patch"
         else c.post(f"{API}/tasks/bulk", json={"ids": [tid], "archive": True}))
    assert r.status_code == 200, r.text
    with kbc.connect() as conn:
        _expect(conn, tid, "archive", "archived", "hostuser")


def test_archive_on_the_shared_token_session_records_the_host_user(plugin):
    c = _client(plugin, _token_session())
    tid = _new()
    assert c.patch(f"{API}/tasks/{tid}", json={"status": "archived"}).status_code == 200
    with kbc.connect() as conn:
        _expect(conn, tid, "archive", "archived", "hostuser")


def test_client_supplied_name_cannot_override_a_verified_session(plugin):
    c = _client(plugin, _person("Mani"))
    tid = _new()
    r = c.patch(f"{API}/tasks/{tid}", json={"status": "archived", "author": "mallory", "actor": "mallory"})
    assert r.status_code == 200, r.text
    with kbc.connect() as conn:
        _expect(conn, tid, "archive", "archived", "Mani")


# --- 3. block / unblock / drag ---------------------------------------------------------

@pytest.mark.parametrize("route", ["patch", "bulk"])
def test_block_via_dashboard_records_actor(plugin, route):
    c = _client(plugin, _person("Mani"))
    tid = _new()
    r = (c.patch(f"{API}/tasks/{tid}", json={"status": "blocked"}) if route == "patch"
         else c.post(f"{API}/tasks/bulk", json={"ids": [tid], "status": "blocked"}))
    assert r.status_code == 200, r.text
    with kbc.connect() as conn:
        assert kb.get_task(conn, tid).status == "blocked"
        _expect(conn, tid, "block", "blocked", "Mani")


def test_drag_blocked_to_ready_goes_through_unblock_with_actor(plugin):
    c = _client(plugin, _person("Mani"))
    tid = _new()
    with kbc.connect() as conn:
        assert kb.block_task(conn, tid, reason="r", kind="needs_input", actor="x")
    assert c.patch(f"{API}/tasks/{tid}", json={"status": "ready"}).status_code == 200
    with kbc.connect() as conn:
        _expect(conn, tid, "unblock", "unblocked", "Mani")


# --- 5. drag path _set_status_direct ----------------------------------------------------------

def test_drag_todo_to_ready_is_a_promote_receipt(plugin):
    c = _client(plugin, _person("Mani"))
    tid = _new(status="todo")
    assert c.patch(f"{API}/tasks/{tid}", json={"status": "ready"}).status_code == 200
    with kbc.connect() as conn:
        assert kb.get_task(conn, tid).status == "ready"
        _expect(conn, tid, "promote", "status", "Mani")


@pytest.mark.parametrize("target", ["todo", "triage"])
def test_drag_blocked_to_todo_or_triage_is_an_unblock_receipt(plugin, target):
    c = _client(plugin)
    tid = _new()
    with kbc.connect() as conn:
        assert kb.block_task(conn, tid, reason="r", kind="needs_input", actor="x")
    assert c.patch(f"{API}/tasks/{tid}", json={"status": target}).status_code == 200
    with kbc.connect() as conn:
        assert kb.get_task(conn, tid).status == target
        _expect(conn, tid, "unblock", "status", "hostuser")


def test_drag_archived_to_ready_is_a_status_receipt(plugin):
    c = _client(plugin, _person("Mani"))
    tid = _new()
    with kbc.connect() as conn:
        assert kb.archive_task(conn, tid, actor="x")
    assert c.patch(f"{API}/tasks/{tid}", json={"status": "ready"}).status_code == 200
    with kbc.connect() as conn:
        _expect(conn, tid, "status", "status", "Mani")


def test_refused_drag_with_an_open_parent_writes_no_event_and_no_receipt(plugin):
    c = _client(plugin, _person("Mani"))
    parent = _new()
    child = _new(status="todo", parents=[parent])
    r = c.patch(f"{API}/tasks/{child}", json={"status": "ready"})
    assert r.status_code == 409
    with kbc.connect() as conn:
        assert _receipts(conn, child) == []
        assert [e.kind for e in kb.list_events(conn, child) if e.kind == "status"] == []


def test_reopening_an_archived_parent_names_the_actor_not_the_constant(plugin, monkeypatch):
    seen = {}
    real = kb.invalidate_descendants_for_parent_reopen

    def spy(conn, task_id, *, author, **kw):
        seen["author"] = author
        return real(conn, task_id, author=author, **kw)

    monkeypatch.setattr(kb, "invalidate_descendants_for_parent_reopen", spy)
    c = _client(plugin, _person("Mani"))
    tid = _new()
    with kbc.connect() as conn:
        assert kb.archive_task(conn, tid, actor="x")
    assert c.patch(f"{API}/tasks/{tid}", json={"status": "ready"}).status_code == 200
    assert seen["author"] == "Mani"


# --- 7. dashboard archive must not wake or release held children -------------------------------------

def test_dashboard_archive_does_not_wake_or_release_held_children(plugin):
    c = _client(plugin, _person("Mani"))
    with kbc.connect() as conn:
        parent = kb.create_task(conn, title="P", assignee="w")
        other = kb.create_task(conn, title="Q", assignee="w")
        a = kb.create_task(conn, title="a", assignee="w", parents=[parent, other])
        b = kb.create_task(conn, title="b", assignee="w")
        assert kb.block_task(conn, b, reason="r", kind="needs_input", actor="x")
        conn.execute("INSERT INTO task_links (parent_id, child_id) VALUES (?, ?)", (parent, b))
        cc = kb.create_task(conn, title="c", assignee="w")
        assert kb.schedule_task(conn, cc, until=FUTURE)
        conn.execute("INSERT INTO task_links (parent_id, child_id) VALUES (?, ?)", (parent, cc))
        conn.commit()
        before = {t: (kb.get_task(conn, t).status, kb.get_task(conn, t).block_kind,
                      len(kb.list_runs(conn, t)), [e.kind for e in kb.list_events(conn, t)])
                  for t in (a, b, cc)}
    assert c.patch(f"{API}/tasks/{parent}", json={"status": "archived"}).status_code == 200
    with kbc.connect() as conn:
        after = {t: (kb.get_task(conn, t).status, kb.get_task(conn, t).block_kind,
                     len(kb.list_runs(conn, t)), [e.kind for e in kb.list_events(conn, t)])
                 for t in (a, b, cc)}
        assert after == before
        _expect(conn, parent, "archive", "archived", "Mani")
