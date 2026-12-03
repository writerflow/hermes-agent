"""SQLite operations confined to hosted work evidence on the caller's transaction."""

from __future__ import annotations

from contextlib import contextmanager
import re
import sqlite3

from hermes_cli.sqlite_safe_read import scoped_authorizer
from session_rules.hosted_rooms import INVALID_TABLE, PENDING_TABLE, SOURCE_TABLE


_WORK_TABLES = {SOURCE_TABLE, PENDING_TABLE, INVALID_TABLE}
_TRIGGER_TABLES = _WORK_TABLES | {"hosted_rooms"}
_SCHEMA_TABLES = {"sqlite_master", "sqlite_schema"}
_READ_TABLES = _TRIGGER_TABLES | _SCHEMA_TABLES | {
    "hosted_room_events", "hosted_room_driver_tasks", "hosted_room_remote_runs",
    "hosted_room_policy_publications",
}
_FUNCTIONS = {"coalesce", "count", "length", "sum"}
_DATA_ACTIONS = {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE}
_SAVEPOINTS = {"work_record_initialize", "work_record_invalidate", "work_transition_capture"}
# SQLite's Halt and HaltIfNull use the OE_Rollback conflict mode from sqliteInt.h.
_ROLLBACK_CONFLICT_MODE = 1


def _evidence_authorizer(action, arg1, arg2, database, _source):
    table = (arg1 or "").casefold()
    if action == sqlite3.SQLITE_SELECT:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_FUNCTION and (arg2 or "").casefold() in _FUNCTIONS:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_TRANSACTION and arg1 == "BEGIN":
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_SAVEPOINT and arg2 in _SAVEPOINTS:
        return sqlite3.SQLITE_OK
    if database != "main":
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_READ and table in _READ_TABLES:
        return sqlite3.SQLITE_OK
    if action in _DATA_ACTIONS and table in _WORK_TABLES | _SCHEMA_TABLES:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_CREATE_TABLE and table in _WORK_TABLES:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_DROP_TABLE and table in {SOURCE_TABLE, PENDING_TABLE}:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_CREATE_INDEX and table.startswith("sqlite_autoindex_") and arg2 in _WORK_TABLES:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_DROP_TRIGGER and arg2 in _WORK_TABLES:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_PRAGMA and table == "table_info" and arg2 in _WORK_TABLES:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _check_connection(conn: sqlite3.Connection) -> None:
    if not conn.in_transaction:
        raise sqlite3.DatabaseError("Hosted evidence authorization denied without a caller transaction")
    writable_schema = conn.execute("PRAGMA writable_schema").fetchone()
    if writable_schema is None or writable_schema[0] != 0:
        raise sqlite3.DatabaseError("Hosted evidence authorization denied: writable_schema is not verified off")
    databases = {row[1] for row in conn.execute("PRAGMA database_list")}
    if "main" not in databases or databases - {"main", "temp"}:
        raise sqlite3.DatabaseError("Hosted evidence authorization denied: unexpected database list")


@contextmanager
def authorize_hosted_work(conn: sqlite3.Connection):
    """Constrain direct evidence statements until their results have been consumed."""
    _check_connection(conn)
    with scoped_authorizer(conn, _evidence_authorizer, verify_statement=_verify_evidence_statement):
        yield


def _explain_rows(conn: sqlite3.Connection, statement: str, parameters=()):
    cursor = sqlite3.Connection.execute(conn, "EXPLAIN " + statement, parameters)
    cursor.row_factory = None
    return cursor.fetchall()


def _reject_transaction_rollback(program, subject: str) -> None:
    if any(opcode in {"Halt", "HaltIfNull"} and p1 != sqlite3.SQLITE_OK and p2 == _ROLLBACK_CONFLICT_MODE
           for _, opcode, p1, p2, *_ in program):
        raise sqlite3.DatabaseError(f"Hosted {subject} authorization denied: {subject} may roll back the caller transaction")


def _verify_evidence_statement(conn: sqlite3.Connection, statement: str, parameters) -> None:
    if isinstance(statement, str) and re.match(r"\s*SELECT\b", statement, flags=re.IGNORECASE):
        return
    _reject_transaction_rollback(_explain_rows(conn, statement, parameters), "statement")


def _quoted(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _canonical_trigger_sql(statement: str) -> str:
    # SQLite omits IF NOT EXISTS and a final semicolon from sqlite_schema.sql.
    return re.sub(r"^CREATE\s+TRIGGER(?:\s+IF\s+NOT\s+EXISTS)?\s+",
                  "CREATE TRIGGER ", statement.strip().rstrip(";"), flags=re.IGNORECASE)


def _trigger_catalog_row(conn: sqlite3.Connection, name: str):
    return conn.execute(
        "SELECT name, tbl_name, sql FROM main.sqlite_schema WHERE type='trigger' AND name=? COLLATE NOCASE",
        (name,),
    ).fetchone()


def _declare_trigger(conn: sqlite3.Connection, table: str, name: str, statement: str) -> None:
    declarations = []

    def authorize(action, arg1, arg2, database, source):
        if database == "main" and source is None:
            if action == sqlite3.SQLITE_CREATE_TRIGGER and (arg1, arg2) == (name, table):
                declarations.append(name)
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_INSERT and arg1 in _SCHEMA_TABLES:
                return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    with scoped_authorizer(conn, authorize):
        conn.execute(statement)
    if declarations != [name]:
        raise sqlite3.DatabaseError("Hosted trigger authorization denied: declaration did not match")


def _verify_trigger_body(conn: sqlite3.Connection, table: str, name: str,
                         update_columns: tuple[str, ...]) -> None:
    target = f"main.{_quoted(table)}"
    if not update_columns:
        update_columns = tuple(row[1] for row in conn.execute(f"PRAGMA main.table_info({_quoted(table)})"))
    columns = [_quoted(column) for column in update_columns]
    assignments = ", ".join(f"{column}={column}" for column in columns)
    observed = False
    for probe in (f"INSERT INTO {target} DEFAULT VALUES", f"DELETE FROM {target}",
                  f"UPDATE {target} SET {assignments}"):
        seen = set()

        def authorize(action, arg1, arg2, database, source):
            if source is not None:
                seen.add(source)
            if source is None and database == "main" and arg1 == table and action in _DATA_ACTIONS:
                return sqlite3.SQLITE_OK
            return _evidence_authorizer(action, arg1, arg2, database, source)

        try:
            with scoped_authorizer(conn, authorize, require_unmasked=True):
                program = _explain_rows(conn, probe)
        except sqlite3.DatabaseError:
            continue
        _reject_transaction_rollback(program, "trigger")
        # SQLite prepares the applicable trigger program while explaining the
        # statement. CREATE alone authorizes only the trigger declaration.
        observed |= name in seen
    if not observed:
        raise sqlite3.DatabaseError("Hosted trigger authorization denied: body was not verified")


def install_work_trigger(conn: sqlite3.Connection, table: str, name: str, statement: str, *,
                         update_columns: tuple[str, ...] = ()) -> None:
    """Install or verify a named work trigger inside the caller's transaction."""
    if table not in _TRIGGER_TABLES:
        raise sqlite3.DatabaseError("Hosted trigger authorization denied: unexpected target table")
    _check_connection(conn)
    # SQLite reports a trigger source name without its schema. A prior callback
    # can mask the type column, which makes those catalog rows unclassified.
    temp_triggers = conn.execute("SELECT COUNT(*) FROM temp.sqlite_schema WHERE type='trigger' OR type IS NULL").fetchone()
    if temp_triggers is None or temp_triggers[0] != 0:
        raise sqlite3.DatabaseError("Hosted trigger authorization denied: temporary trigger catalog is not clear")
    conn.execute("SAVEPOINT work_trigger_install")
    try:
        row = _trigger_catalog_row(conn, name)
        if row is None:
            _declare_trigger(conn, table, name, statement)
            row = _trigger_catalog_row(conn, name)
        if row is None or row[0] != name or row[1] != table or row[2] != _canonical_trigger_sql(statement):
            raise sqlite3.DatabaseError("Hosted trigger authorization denied: catalog definition did not match")
        _verify_trigger_body(conn, table, name, update_columns)
    except BaseException:
        conn.execute("ROLLBACK TO work_trigger_install")
        raise
    finally:
        conn.execute("RELEASE work_trigger_install")
