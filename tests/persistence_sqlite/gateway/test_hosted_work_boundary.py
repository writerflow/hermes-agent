"""Real SQLite checks for the hosted evidence SQL boundary."""

from __future__ import annotations

from contextlib import closing, nullcontext
import json
import sqlite3

import pytest

from hermes_cli.sqlite_safe_read import connect_tracked
from persistence.gateway.hosted_rooms import HostedTaskIdentity
from persistence.sqlite.gateway import _hosted_work as work
from persistence.sqlite.gateway._hosted_work_sql import install_work_trigger
from persistence_assembly import open_persistence, profile_scope
from session_rules.hosted_rooms import INVALID_TABLE, PENDING_TABLE, SOURCE_TABLE


def _scope(conn):
    # The unguarded baseline must reach SQLite, even before the scope exists.
    return getattr(work, "authorize_hosted_work", nullcontext)(conn)


@pytest.fixture
def conn(tmp_path):
    with closing(connect_tracked(tmp_path / "state.db")) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE tasks (id INTEGER)")
        conn.execute("INSERT INTO tasks VALUES (1)")
        conn.execute("CREATE TABLE hosted_rooms (room_id TEXT PRIMARY KEY, authority_gateway_id TEXT, "
                     "authority_epoch INTEGER, disbanded_at INTEGER)")
        conn.execute("INSERT INTO hosted_rooms VALUES ('room', 'owner', 1, NULL)")
        conn.commit()
        yield conn


@pytest.mark.parametrize("statement", [
    "UPDATE tasks SET id = ?",
    "SELECT id FROM tasks",
    "ATTACH DATABASE ':memory:' AS linked",
    "CREATE TEMP TABLE hidden (id INTEGER)",
    "PRAGMA writable_schema=ON",
    "CREATE TRIGGER direct AFTER UPDATE ON hosted_rooms BEGIN SELECT 1; END",
    "COMMIT",
    "ROLLBACK",
])
def test_evidence_scope_denies_external_objects_and_outer_transaction_control(conn, statement):
    params = (2,) if "?" in statement else ()
    if statement.startswith("UPDATE"):
        conn.execute(statement, (1,))
        conn.commit()
    conn.execute("BEGIN")
    with _scope(conn), pytest.raises(sqlite3.DatabaseError) as denied:
        conn.execute(statement, params)
    assert denied.value.sqlite_errorcode == sqlite3.SQLITE_AUTH
    assert conn.in_transaction
    assert conn.execute("SELECT id FROM tasks").fetchone()[0] == 1
    conn.rollback()


def test_evidence_scope_preserves_prior_ignore_and_restores_exact_callback(conn):
    def prior(action, table, column, _schema, _source):
        if action == sqlite3.SQLITE_READ and (table, column) == ("hosted_rooms", "authority_gateway_id"):
            return sqlite3.SQLITE_IGNORE
        return sqlite3.SQLITE_OK

    conn.set_authorizer(prior)
    conn.execute("BEGIN")
    with _scope(conn):
        assert conn.execute("SELECT authority_gateway_id FROM hosted_rooms").fetchone()[0] is None
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute("DELETE FROM tasks")
    assert conn.in_transaction
    assert conn._hermes_authorizer_callback is prior
    assert conn.execute("SELECT authority_gateway_id FROM hosted_rooms").fetchone()[0] is None
    conn.execute("DELETE FROM tasks")
    conn.rollback()
    assert conn.execute("SELECT id FROM tasks").fetchone()[0] == 1


@pytest.mark.parametrize("sql,parameters", [
    (f"INSERT OR ROLLBACK INTO {SOURCE_TABLE}(value) VALUES (?)", [None]),
    (f"UPDATE OR ROLLBACK {SOURCE_TABLE} SET value=:value", {"value": None}),
    (f"WITH input(value) AS (VALUES (:value)) INSERT OR ROLLBACK INTO {SOURCE_TABLE} "
     "SELECT value FROM input", {"value": None}),
])
def test_evidence_statement_rejects_rollback_and_retains_caller_work(conn, sql, parameters):
    conn.execute(f"CREATE TABLE {SOURCE_TABLE}(value TEXT NOT NULL)")
    conn.execute(f"INSERT INTO {SOURCE_TABLE} VALUES ('source value')")
    conn.commit()
    conn.execute("BEGIN")
    conn.execute("INSERT INTO tasks VALUES (2)")
    with _scope(conn), pytest.raises(sqlite3.DatabaseError, match="may roll back the caller transaction"):
        conn.execute(sql, parameters)
    assert conn.in_transaction
    assert conn.execute("SELECT id FROM tasks ORDER BY id").fetchall()[-1][0] == 2
    assert conn.execute(f"SELECT value FROM {SOURCE_TABLE}").fetchone()[0] == "source value"
    conn.rollback()


def test_evidence_statement_preserves_abort_and_named_parameters(conn):
    conn.execute(f"CREATE TABLE {SOURCE_TABLE}(value TEXT NOT NULL)")
    conn.execute("BEGIN")
    conn.execute("INSERT INTO tasks VALUES (2)")
    with _scope(conn):
        conn.execute(f"INSERT INTO {SOURCE_TABLE} VALUES (:value)", {"value": "kept"})
        with pytest.raises(sqlite3.IntegrityError, match="NOT NULL constraint failed"):
            conn.execute(f"INSERT OR ABORT INTO {SOURCE_TABLE} VALUES (?)", (None,))
    assert conn.in_transaction
    assert conn.execute("SELECT id FROM tasks ORDER BY id").fetchall()[-1][0] == 2
    assert conn.execute(f"SELECT value FROM {SOURCE_TABLE}").fetchone()[0] == "kept"
    conn.rollback()


def _seed_legacy(conn, body):
    conn.execute(f"CREATE TABLE {SOURCE_TABLE} (room_id TEXT PRIMARY KEY, revision INTEGER, "
                 "digest TEXT, record_json TEXT)")
    conn.execute(f"INSERT INTO {SOURCE_TABLE} VALUES ('room', 1, 'old', 'opaque old bytes')")
    conn.execute(body)
    old = conn.execute("SELECT sql FROM sqlite_master WHERE name='legacy_cleanup'").fetchone()[0]
    conn.commit()
    conn.execute("BEGIN")
    return old


@pytest.mark.parametrize("header,body", [
    ("AFTER INSERT", "UPDATE tasks SET id=99"),
    ("AFTER UPDATE OF no_such_column", "SELECT 1"),
])
def test_unproved_legacy_trigger_preserves_old_schema_and_rows(conn, header, body):
    original = _seed_legacy(
        conn, f"CREATE TRIGGER legacy_cleanup {header} ON {SOURCE_TABLE} BEGIN {body}; END",
    )
    with pytest.raises((sqlite3.DatabaseError, work.WorkRecordError)):
        work.initialize(conn)
    assert conn.in_transaction
    assert conn.execute(f"SELECT * FROM {SOURCE_TABLE}").fetchone()[:] == ("room", 1, "old", "opaque old bytes")
    assert conn.execute("SELECT sql FROM sqlite_master WHERE name='legacy_cleanup'").fetchone()[0] == original
    assert conn.execute("SELECT id FROM tasks").fetchone()[0] == 1
    conn.rollback()


@pytest.mark.parametrize("body", [
    "SELECT RAISE(ROLLBACK, 'legacy rollback')",
    f"INSERT OR ROLLBACK INTO {PENDING_TABLE}(room_id) VALUES (NULL)",
])
def test_legacy_trigger_cannot_roll_back_caller_work(conn, body):
    original = _seed_legacy(
        conn, f"CREATE TRIGGER legacy_cleanup AFTER INSERT ON {SOURCE_TABLE} BEGIN {body}; END",
    )
    conn.execute("INSERT INTO tasks VALUES (2)")
    with pytest.raises(sqlite3.DatabaseError, match="trigger may roll back the caller transaction"):
        work.initialize(conn)
    assert conn.in_transaction
    assert conn.execute("SELECT id FROM tasks ORDER BY id").fetchall()[-1][0] == 2
    assert conn.execute("SELECT sql FROM sqlite_master WHERE name='legacy_cleanup'").fetchone()[0] == original
    assert conn.execute(f"SELECT record_json FROM {SOURCE_TABLE}").fetchone()[0] == "opaque old bytes"
    conn.rollback()


def test_prior_ignore_cannot_mask_a_trigger_rollback_opcode(conn):
    original = _seed_legacy(conn, f"CREATE TRIGGER legacy_cleanup AFTER INSERT ON {SOURCE_TABLE} BEGIN "
                            f"SELECT 1; INSERT OR ROLLBACK INTO {PENDING_TABLE}(room_id) VALUES (NULL); END")

    def prior(action, table, _column, _database, source):
        if (action, table, source) == (sqlite3.SQLITE_INSERT, PENDING_TABLE, "legacy_cleanup"):
            return sqlite3.SQLITE_IGNORE
        return sqlite3.SQLITE_OK

    conn.set_authorizer(prior)
    conn.execute("INSERT INTO tasks VALUES (2)")
    with pytest.raises(sqlite3.DatabaseError, match="trigger authorization denied"):
        work.initialize(conn)
    assert conn.in_transaction
    assert conn._hermes_authorizer_callback is prior
    assert conn.execute("SELECT id FROM tasks ORDER BY id").fetchall()[-1][0] == 2
    assert conn.execute("SELECT sql FROM sqlite_master WHERE name='legacy_cleanup'").fetchone()[0] == original
    conn.rollback()


def test_safe_legacy_trigger_keeps_bytes_and_executes_after_migration(conn):
    original = _seed_legacy(
        conn, f"CREATE TRIGGER legacy_cleanup AFTER INSERT ON {SOURCE_TABLE} BEGIN "
        f"DELETE FROM {PENDING_TABLE} WHERE room_id=NEW.room_id AND status='pending'; END",
    )
    work.initialize(conn)
    assert conn.in_transaction
    assert conn.execute("SELECT sql FROM sqlite_master WHERE name='legacy_cleanup'").fetchone()[0] == original
    assert conn.execute(f"SELECT record_json FROM {SOURCE_TABLE}").fetchone()[0] == "opaque old bytes"
    conn.execute(f"INSERT INTO {PENDING_TABLE} (room_id,producer_gateway_id,producer_epoch,revision,digest,"
                 "record_json,disposition,target_install_id,route_generation,status) "
                 "VALUES ('room','owner',1,1,'one','{}','current','peer','route','pending')")
    conn.execute(f"INSERT INTO {SOURCE_TABLE} (room_id,producer_gateway_id,producer_epoch,revision,digest,"
                 "record_json,disposition) VALUES ('room','owner',2,1,'two','{}','current')")
    assert conn.execute(f"SELECT COUNT(*) FROM {PENDING_TABLE}").fetchone()[0] == 0
    with pytest.raises(sqlite3.IntegrityError, match="invalid work evidence is immutable"):
        conn.execute(f"INSERT INTO {INVALID_TABLE} "
                     "(source_table,room_id,revision,digest,record_json,disposition) "
                     "VALUES ('source','orphan',1,'digest','{}','invalid')")
    conn.rollback()
    assert conn.execute(f"SELECT * FROM {SOURCE_TABLE}").fetchone()[:] == ("room", 1, "old", "opaque old bytes")


@pytest.mark.parametrize("mask_temp_type", [False, True])
def test_temp_trigger_cannot_witness_an_inert_main_trigger(conn, mask_temp_type):
    conn.execute("CREATE TEMP TRIGGER shadow AFTER UPDATE ON main.hosted_rooms BEGIN SELECT 1; END")
    if mask_temp_type:
        def prior(action, _table, column, database, _source):
            if action == sqlite3.SQLITE_READ and database == "temp" and column == "type":
                return sqlite3.SQLITE_IGNORE
            return sqlite3.SQLITE_OK

        conn.set_authorizer(prior)
    conn.execute("BEGIN")
    with pytest.raises(sqlite3.DatabaseError, match="authorization denied"):
        install_work_trigger(conn, "hosted_rooms", "shadow", """
            CREATE TRIGGER shadow AFTER UPDATE OF missing ON hosted_rooms BEGIN SELECT 1; END
        """)
    assert conn.in_transaction
    conn.set_authorizer(None)
    assert conn.execute("SELECT name FROM main.sqlite_schema WHERE type='trigger'").fetchall() == []
    assert conn.execute("SELECT name FROM temp.sqlite_schema WHERE type='trigger'").fetchone()[0] == "shadow"
    conn.rollback()


@pytest.mark.parametrize("placement,filename", [("profile", "state.db"), ("shared", "shared-state.db")])
def test_real_hosted_store_captures_evidence_on_both_placements(tmp_path, placement, filename):
    with closing(open_persistence(profile_scope(home=tmp_path))) as store:
        store.hosted_rooms.create_room(placement=placement, room_id="room", name="Evidence",
                                       members=[{"profile": "ops", "handle": "ops"}],
                                       authority_gateway_id="owner", now=10)
        store.hosted_rooms.append_event(placement=placement, room_id="room", event_id="input",
                                        kind="message.user", actor={"kind": "user", "id": "alice"},
                                        payload={"text": "hello"}, authority_gateway_id="owner",
                                        authority_epoch=1)
        store.hosted_room_driver.admit_task(
            placement=placement, identity=HostedTaskIdentity("room", "task", "thread", "turn"),
            payload={"target_profile": "ops", "prompt": "private prompt", "source_event_seq": 1}, now=10,
        )
    with closing(sqlite3.connect(tmp_path / filename)) as reader:
        raw = reader.execute(f"SELECT record_json FROM {SOURCE_TABLE}").fetchone()[0]
    assert json.loads(raw)["tasks"][0]["task_id"] == "task"
    assert "private prompt" not in raw
