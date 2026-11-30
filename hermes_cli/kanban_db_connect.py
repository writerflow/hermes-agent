"""SQLite connection lifecycle for the Kanban DB: open/configure, cross-process init and dispatch-tick locks, WAL checkpoints, corruption detection + quarantine + repair, additive migrations and the busy-retrying ``write_txn`` boundary.

Split out of ``hermes_cli.kanban_db``; origin-resident helpers are reached
late-bound via ``_kb`` (import-cycle breaking) so monkeypatching
``kanban_db.<name>`` keeps working.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import random
import re

import shutil
import sqlite3
import threading
import time
import uuid
import weakref
from dataclasses import dataclass
from dataclasses import field
from enum import Enum
from agent.deadline import poll_until
from hermes_cli.sqlite_util import add_column_if_missing as _add_column_if_missing
from hermes_cli.sqlite_pragmas import IntegerPragma, set_integer_pragma
from hermes_cli.kanban_db_receipts_schema import DRIFT_TABLES, READY_CLAIM_TRIGGER_SQL
from pathlib import Path
from typing import Any
from typing import Optional


# ---------------------------------------------------------------------------
# Connection helpers
# ---------------------------------------------------------------------------

_INITIALIZED_PATHS: set[str] = set()
_INIT_LOCK = threading.RLock()
_SQLITE_HEADER = b"SQLite format 3\x00"
DEFAULT_BUSY_TIMEOUT_MS = 120_000

# Cap on ``<db>.corrupt.<hash>.bak`` quarantines per board: content-addressing
# dedupes identical bytes, but mutating corruption mints a new fingerprint each
# time (one user hit 124). Oldest-by-mtime beyond the cap are pruned after each
# new backup.
_CORRUPT_BACKUP_RETENTION = 10

# Bounded init-lock acquire: a bare blocking flock let a wedged holder block the
# dispatcher's next-tick connect forever. Poll non-blocking until the deadline,
# then proceed without the lock (in-process _INIT_LOCK + idempotent init backstop).
_INIT_LOCK_TIMEOUT_SECONDS = 10.0
_INIT_LOCK_POLL_SECONDS = 0.05


def _resolve_busy_timeout_ms() -> int:
    """Return the SQLite busy timeout for Kanban connections. Kanban is the
    shared cross-profile dispatch bus, so worker stampedes are expected; a
    long timeout lets WAL serialize writers instead of surfacing transient
    ``database is locked`` failures."""
    return _kb._env_int("HERMES_KANBAN_BUSY_TIMEOUT_MS", DEFAULT_BUSY_TIMEOUT_MS, minimum=1)


def _sqlite_connect(
    path: Path, *, cached_statements: int = 128, read_only: bool = False,
    existing_nowait: bool = False,
) -> sqlite3.Connection:
    """Open a Kanban SQLite connection via ``connect_tracked``: while registered,
    byte-level probes of the file are refused because an ``open()``/``close()``
    would cancel this process's POSIX advisory locks (see ``sqlite_safe_read``)."""
    from hermes_cli.sqlite_safe_read import connect_tracked

    busy_timeout_ms = 0 if existing_nowait else _resolve_busy_timeout_ms()
    target = path.resolve().as_uri() + "?mode=ro" if read_only else path
    if existing_nowait and not read_only:
        target = path.as_uri() + "?mode=rw"
    connect_kwargs = {
        "isolation_level": None,
        "timeout": busy_timeout_ms / 1000.0,
        "cached_statements": cached_statements,
    }
    if read_only or existing_nowait:
        connect_kwargs["uri"] = True
    conn = connect_tracked(
        target,
        connect_fn=sqlite3.connect,
        **connect_kwargs,
    )
    try:
        # Explicit PRAGMA (besides connect(timeout=)) so it is observable and
        # survives wrapper changes; PRAGMA assignments can't bind parameters.
        set_integer_pragma(conn, IntegerPragma.BUSY_TIMEOUT, busy_timeout_ms)
    except BaseException:
        # A half-open connection would leak its fd AND leave a stale entry in the
        # connect_tracked registry (cleared only on close), permanently blocking
        # byte-level probes of this file.
        with contextlib.suppress(Exception):
            conn.close()
        raise
    return conn


_PROTECTED_ORDINARY_TABLES = frozenset(
    {
        "tasks",
        "task_links",
        "task_events",
        "task_runs",
        "task_comments",
        "task_attachments",
        "task_transition_receipts",
        "action_receipts",
        "operation_keys",
        "kanban_claim_admissions",
        "kanban_writer_faults",
    }
)
_SCHEMA_ACTIONS = frozenset(
    action
    for name in (
        "SQLITE_ALTER_TABLE",
        "SQLITE_ANALYZE",
        "SQLITE_ATTACH",
        "SQLITE_CREATE_INDEX",
        "SQLITE_CREATE_TABLE",
        "SQLITE_CREATE_TEMP_INDEX",
        "SQLITE_CREATE_TEMP_TABLE",
        "SQLITE_CREATE_TEMP_TRIGGER",
        "SQLITE_CREATE_TEMP_VIEW",
        "SQLITE_CREATE_TRIGGER",
        "SQLITE_CREATE_VIEW",
        "SQLITE_DETACH",
        "SQLITE_DROP_INDEX",
        "SQLITE_DROP_TABLE",
        "SQLITE_DROP_TEMP_INDEX",
        "SQLITE_DROP_TEMP_TABLE",
        "SQLITE_DROP_TEMP_TRIGGER",
        "SQLITE_DROP_TEMP_VIEW",
        "SQLITE_DROP_TRIGGER",
        "SQLITE_DROP_VIEW",
        "SQLITE_REINDEX",
    )
    if (action := getattr(sqlite3, name, None)) is not None
)
_CONTROL_ACTIONS = frozenset(
    action
    for name in ("SQLITE_TRANSACTION", "SQLITE_SAVEPOINT")
    if (action := getattr(sqlite3, name, None)) is not None
)


def _ordinary_authorizer(action, table, argument, _db_name, _trigger):
    if action in _SCHEMA_ACTIONS or action in _CONTROL_ACTIONS:
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_PRAGMA and argument is not None:
        return sqlite3.SQLITE_DENY
    if (
        action in {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE}
        and table in _PROTECTED_ORDINARY_TABLES
    ):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


_RESULT_CURSORS: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_FACADE_CONNECTIONS: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


class OrdinaryRead(Enum):
    """Closed read operations exposed by the not-yet-activated facade."""

    ONE = "one"
    ORDERED_VALUES = "ordered_values"
    TASK_STATUS = "task_status"


def _execute_ordinary_read(executor: Any, operation: OrdinaryRead, parameters: Any = ()):
    if operation is OrdinaryRead.ONE:
        return executor.execute("SELECT 1 AS value", parameters)
    if operation is OrdinaryRead.ORDERED_VALUES:
        return executor.execute(
            "SELECT value FROM (SELECT 2 AS value UNION ALL SELECT 1) ORDER BY value",
            parameters,
        )
    if operation is OrdinaryRead.TASK_STATUS:
        return executor.execute("SELECT status FROM tasks WHERE id=?", parameters)
    raise sqlite3.DatabaseError("not authorized")


class KanbanResult:
    """A SQLite result without a path back to its physical connection."""

    __slots__ = ("__weakref__",)

    def __init__(self, cursor: sqlite3.Cursor) -> None:
        _RESULT_CURSORS[self] = cursor

    def __cursor(self) -> sqlite3.Cursor:
        return _RESULT_CURSORS[self]

    def _physical_cursor(self) -> sqlite3.Cursor:
        return self.__cursor()

    @property
    def description(self):
        return self.__cursor().description

    @property
    def lastrowid(self):
        return self.__cursor().lastrowid

    @property
    def rowcount(self):
        return self.__cursor().rowcount

    def close(self) -> None:
        self.__cursor().close()
        _RESULT_CURSORS.pop(self, None)

    def fetchone(self):
        return self.__cursor().fetchone()

    def fetchmany(self, size: Optional[int] = None):
        cursor = self.__cursor()
        return cursor.fetchmany() if size is None else cursor.fetchmany(size)

    def fetchall(self):
        return self.__cursor().fetchall()

    def __iter__(self):
        return self

    def __next__(self):
        return next(self.__cursor())

class KanbanCursor(KanbanResult):
    """A restricted cursor that returns only safe result wrappers."""

    def execute(self, operation: Any, parameters=()) -> KanbanCursor:
        _execute_ordinary_read(self._physical_cursor(), operation, parameters)
        return self

    def executemany(self, _operation: Any, _parameters: Any) -> KanbanCursor:
        raise sqlite3.DatabaseError("not authorized")


class KanbanConnection:
    """Ordinary reusable Kanban access with permanently denied capabilities."""

    __slots__ = ("__weakref__",)

    def __init__(self, path: str | Path, *, cached_statements: int = 128) -> None:
        physical = _sqlite_connect(Path(path), cached_statements=cached_statements)
        try:
            physical.row_factory = sqlite3.Row
            physical.text_factory = _kb._lossy_text
            physical.set_authorizer(_ordinary_authorizer)
        except BaseException:
            physical.close()
            raise
        _FACADE_CONNECTIONS[self] = physical

    def __physical(self) -> sqlite3.Connection:
        return _FACADE_CONNECTIONS[self]

    @property
    def in_transaction(self) -> bool:
        return self.__physical().in_transaction

    @property
    def total_changes(self) -> int:
        return self.__physical().total_changes

    def close(self) -> None:
        physical = _FACADE_CONNECTIONS.pop(self, None)
        if physical is not None:
            physical.close()

    def cursor(self) -> KanbanCursor:
        return KanbanCursor(self.__physical().cursor())

    def execute(self, operation: Any, parameters=()) -> KanbanResult:
        return KanbanResult(_execute_ordinary_read(self.__physical(), operation, parameters))

    def executemany(self, _operation: Any, _parameters: Any) -> KanbanResult:
        raise sqlite3.DatabaseError("not authorized")

    def __enter__(self) -> KanbanConnection:
        return self

    def __exit__(self, _exc_type, _exc, _traceback) -> None:
        self.close()


@contextlib.contextmanager
def _ordinary_connection(path: str | Path, *, cached_statements: int = 128):
    """Open the non-activated ordinary facade on an initialized board."""
    facade = KanbanConnection(path, cached_statements=cached_statements)
    try:
        yield facade
    finally:
        facade.close()


@contextlib.contextmanager
def _migration_connection(path: str | Path):
    """Open one fresh physical connection reserved for versioned migrations."""
    conn = _sqlite_connect(Path(path), cached_statements=0)
    conn.row_factory = sqlite3.Row
    conn.text_factory = _kb._lossy_text
    try:
        yield conn
    finally:
        conn.close()


def backup_database(source: str | Path, target: str | Path) -> None:
    """Create a consistent snapshot while holding only read authority on source."""
    source_conn = _sqlite_connect(Path(source), cached_statements=0, read_only=True)
    try:
        with _migration_connection(target) as target_conn:
            source_conn.backup(target_conn)
    finally:
        source_conn.close()


_PROTECTED_CONNECTION_OPERATIONS: dict[int, str] = {}


def _protected_connection_operation(conn: sqlite3.Connection) -> str | None:
    return _PROTECTED_CONNECTION_OPERATIONS.get(id(conn))


@contextlib.contextmanager
def _claim_connection(conn: sqlite3.Connection):
    """Open a protected claim boundary, retaining in-memory compatibility."""
    db_path = _main_db_file(conn)
    if not db_path:
        _migrate_add_optional_columns(conn)
    connection = (
        _protected_connection(db_path, operation="claim")
        if db_path else contextlib.nullcontext(conn)
    )
    with connection as private:
        nested = not db_path and private.in_transaction
        if nested:
            private.execute("SAVEPOINT protected_claim")
        else:
            _execute_boundary_with_retry(private, "BEGIN IMMEDIATE")
        yield private, nested


def _finish_claim_boundary(private: sqlite3.Connection, nested: bool) -> None:
    if nested:
        private.execute("RELEASE SAVEPOINT protected_claim")
    else:
        _execute_boundary_with_retry(private, "COMMIT")


def _rollback_claim_boundary(private: sqlite3.Connection, nested: bool) -> None:
    if nested:
        private.execute("ROLLBACK TO SAVEPOINT protected_claim")
        private.execute("RELEASE SAVEPOINT protected_claim")
    else:
        with contextlib.suppress(sqlite3.OperationalError):
            private.rollback()


@contextlib.contextmanager
def _protected_connection(path: str | Path, *, operation: str):
    """Yield a short-lived connection for one closed typed operation.

    The connection is never returned to callers and is closed before the
    operation outcome is delivered.  The authorizer is deliberately static;
    ordinary connections cannot acquire this capability.
    """
    placement = operation == "worker_placement"
    if placement:
        conn = _sqlite_connect(Path(path), cached_statements=0, existing_nowait=True)
        try:
            conn.execute("PRAGMA synchronous=FULL")
        except BaseException:
            conn.close()
            raise
    else:
        conn = _sqlite_connect(Path(path), cached_statements=0)
    conn.row_factory = sqlite3.Row
    conn.text_factory = _kb._lossy_text
    _PROTECTED_CONNECTION_OPERATIONS[id(conn)] = operation

    writable_tables = {
        "block": {
            "tasks", "task_runs", "task_events", "task_transition_receipts",
            "kanban_claim_admissions", "kanban_writer_faults",
        },
        "classify_block": {
            "tasks", "task_events", "task_transition_receipts",
            "kanban_claim_admissions", "kanban_writer_faults",
        },
        "archive": {
            "tasks", "task_runs", "task_events", "task_transition_receipts",
            "kanban_claim_admissions", "kanban_writer_faults",
        },
        "delete": {
            "tasks", "task_links", "task_comments", "task_events", "task_runs",
            "kanban_notify_subs", "task_attachments", "task_transition_receipts",
            "kanban_claim_admissions", "kanban_writer_faults",
        },
        "claim": {
            "tasks", "task_runs", "task_events", "task_transition_receipts",
            "kanban_claim_admissions", "kanban_writer_faults",
            "kanban_ready_state", "kanban_ready_episodes",
        },
        "graph": {
            "tasks", "task_links", "task_comments", "task_events",
            "task_transition_receipts", "kanban_notify_subs", "kanban_claim_admissions", "kanban_writer_faults",
        },
        "create": {
            "tasks", "task_runs", "task_links", "task_comments", "task_events",
            "task_transition_receipts", "kanban_notify_subs", "kanban_claim_admissions", "kanban_writer_faults",
        },
        "lifecycle": {
            "tasks", "task_runs", "task_events", "task_attachments",
            "task_transition_receipts", "kanban_claim_admissions", "kanban_writer_faults",
        },
        "direct_status": {
            "tasks", "task_runs", "task_comments", "task_events",
            "task_transition_receipts", "kanban_claim_admissions", "kanban_writer_faults",
        },
        "edit_fields": {
            "tasks", "task_events", "task_transition_receipts",
            "kanban_claim_admissions", "kanban_writer_faults",
        },
        "recovery": {
            "tasks", "task_runs", "task_events", "task_comments", "task_transition_receipts",
            "kanban_claim_admissions", "kanban_writer_faults",
        },
        "authenticated_action": {
            "tasks", "task_events", "task_comments", "action_receipts",
            "operation_keys", "task_transition_receipts", "kanban_claim_admissions",
            "kanban_writer_faults",
        },
    }.get(operation, set())
    schema_actions = {
        sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH, sqlite3.SQLITE_ALTER_TABLE,
        sqlite3.SQLITE_CREATE_INDEX, sqlite3.SQLITE_CREATE_TABLE,
        sqlite3.SQLITE_CREATE_TRIGGER, sqlite3.SQLITE_CREATE_VIEW,
        sqlite3.SQLITE_DROP_INDEX, sqlite3.SQLITE_DROP_TABLE,
        sqlite3.SQLITE_DROP_TRIGGER, sqlite3.SQLITE_DROP_VIEW,
    }

    def _authorize(action, table, _column, _db_name, _trigger):
        safe_control_schema_read = (
            action == sqlite3.SQLITE_PRAGMA
            and table == "table_info"
            and _column in {"kanban_dispatch_control", "kanban_dispatch_control_events"}
        )
        if action in schema_actions or (action == sqlite3.SQLITE_PRAGMA and not safe_control_schema_read):
            return sqlite3.SQLITE_DENY
        if action in {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE}:
            if placement:
                append = action == sqlite3.SQLITE_INSERT and table == "task_events" and _trigger is None
                bump_generation = (
                    action == sqlite3.SQLITE_UPDATE and table == "tasks" and (
                        (_trigger == "task_events_action_generation_insert" and _column == "action_generation")
                        or (_trigger == "tasks_action_generation_update"
                            and _column in {"action_generation", "park_generation"})
                    )
                )
                return sqlite3.SQLITE_OK if append or bump_generation else sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK if table in writable_tables else sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    conn.set_authorizer(_authorize)
    try:
        yield conn
    finally:
        _PROTECTED_CONNECTION_OPERATIONS.pop(id(conn), None)
        with contextlib.suppress(Exception):
            conn.close()


@contextlib.contextmanager
def guard_worker_placement(board_db: Path, task, *, event: tuple[str, dict] | None = None):
    """Hold the exact claim for a gate write, or commit a placement event before returning."""
    _kb._assert_not_delegated_child_mutation(str(board_db))
    try:
        with _protected_connection(board_db, operation="worker_placement") as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute(
                "SELECT 1 FROM tasks t JOIN task_runs r ON r.id=t.current_run_id AND r.task_id=t.id "
                "WHERE t.id=? AND r.id=? AND t.claim_lock=? AND r.claim_lock=t.claim_lock "
                "AND t.status='running' AND r.status='running' AND r.ended_at IS NULL "
                "AND t.claim_expires>? AND t.worker_pid IS NULL AND r.worker_pid IS NULL",
                (task.id, task.current_run_id, task.claim_lock, int(time.time())),
            ).fetchone()
            if not current:
                raise OSError("Kanban worker claim is no longer current")
            if event is not None:
                kind, data = event
                if kind not in {"scope_placement_intent", "scope_placement_verified"}:
                    raise ValueError("unknown Kanban worker placement event")
                _kb._append_event(conn, task.id, kind, {**data, "claim_lock": task.claim_lock},
                                  run_id=task.current_run_id)
                conn.commit()
            yield
    except sqlite3.Error as exc:
        raise OSError("Kanban worker claim could not be recorded or checked") from exc


def _try_lock_nb(handle) -> bool:
    """One non-blocking exclusive lock attempt on ``handle``; False when held elsewhere.
    Windows: 1-byte ``msvcrt.locking`` range at offset 0; POSIX: ``flock``."""
    if _kb._IS_WINDOWS:
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
    return True


def _unlock(handle) -> None:
    """Release a lock taken by :func:`_try_lock_nb` (same byte range / flock)."""
    if _kb._IS_WINDOWS:
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextlib.contextmanager
def _cross_process_init_lock(path: Path):
    """Serialize first-connect WAL/schema/integrity setup across processes.

    ``_INIT_LOCK`` only covers one process's threads; a dispatcher burst has
    many worker processes hit a fresh/legacy board with empty
    ``_INITIALIZED_PATHS`` caches. Post-init usage stays concurrent under WAL.

    **Bounded** acquire: a blocking ``flock`` let one stalled/stale holder hang
    every ``connect()`` (the gateway dispatcher's next tick included) with no
    traceback. After the deadline we WARN and proceed WITHOUT the lock — safe
    because ``_INIT_LOCK`` still serializes same-process threads and init is
    idempotent: two racing first-inits mean redundant work, not corruption.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + ".init.lock")
    handle = lock_path.open("a+b")
    acquired = False
    try:
        def _try_lock() -> bool:
            try:
                return _try_lock_nb(handle)
            except OSError:
                return False

        acquired = poll_until(_try_lock, _INIT_LOCK_TIMEOUT_SECONDS, _INIT_LOCK_POLL_SECONDS)
        if not acquired:
            _kb._log.warning(
                "kanban init lock for %s not acquired within %.0fs — proceeding "
                "without the cross-process lock (in-process lock + idempotent "
                "init are the correctness backstop). A stuck holder is no longer "
                "able to block this connect indefinitely (#36644).",
                lock_path, _INIT_LOCK_TIMEOUT_SECONDS,
            )
        yield
    finally:
        try:
            if acquired:
                _unlock(handle)
        finally:
            handle.close()


@contextlib.contextmanager
def _dispatch_tick_lock(db_path: Path):
    """Non-blocking single-writer guard around one dispatcher tick; yields
    ``True`` if this process holds the board's ``.dispatch.lock``, else
    ``False`` (caller skips the tick).

    Two dispatchers (e.g. an orphan gateway escaping its service cgroup) both
    pass ``busy_timeout`` and race on WAL frames — the root cause of
    multi-writer corruption; this is defense-in-depth behind
    ``_guard_supervised_gateway_conflict``. Non-blocking on purpose: the
    gateway's async watcher must never stall; the loser retries next interval.
    Without ``fcntl``/``msvcrt`` it degrades to a no-op (yields ``True``).

    Motivation (issue #35240): a ``hermes gateway run --replace`` / ``gateway restart`` invoked from a shell
    on a systemd/launchd host can leave an orphan gateway whose dispatcher escapes the service cgroup,
    survives ``systemctl restart``, and becomes a *second* long-lived writer on the same ``kanban.db``. The
    startup guard (``_guard_supervised_gateway_conflict``) blocks the common way an orphan is born, but this
    lock is the defense-in-depth that prevents two dispatchers from ever writing concurrently *regardless of
    how the second one got there*.
    """
    lock_path = db_path.with_name(db_path.name + ".dispatch.lock")
    handle = None
    acquired = False
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = lock_path.open("a+b")
        try:
            acquired = _try_lock_nb(handle)
        except (OSError, AttributeError):
            acquired = False
    except OSError:
        # Can't even open the lock file (permissions, read-only FS): degrade to
        # a no-op so a probe failure never blocks dispatch.
        acquired = True
        handle = None
    try:
        yield acquired
    finally:
        if handle is not None:
            try:
                if acquired:
                    _unlock(handle)
            except (OSError, AttributeError):
                pass
            finally:
                handle.close()


# Periodic explicit WAL checkpoint from the dispatcher tick: a passive
# autocheckpoint can be starved on a busy multi-process board (any open reader
# snapshot blocks the WAL reset), letting -wal grow between gateway restarts.
# PASSIVE, not TRUNCATE (same fix class as state.db): the dispatch flock only
# makes this the sole *dispatcher* — CLI kanban commands in other processes
# write to the same board without it, so a TRUNCATE would race live writers.
# PASSIVE never takes the exclusive checkpoint lock; WAL size is bounded by
# ``journal_size_limit`` (set at connection init) on the writer's natural
# post-checkpoint reset. Best-effort, keyed per resolved DB path.
# Once per coarse interval the dispatcher issues an explicit ``wal_checkpoint(PASSIVE)``. Best-effort: a
# busy/locked checkpoint is logged at DEBUG and retried next interval. See #44795, #45383, #80255.
_WAL_CHECKPOINT_INTERVAL_SECONDS = 300.0
_LAST_WAL_CHECKPOINT: dict[str, float] = {}
_WAL_CHECKPOINT_LOCK = threading.Lock()


def _maybe_checkpoint_wal(conn: sqlite3.Connection, db_path: Path) -> None:
    """``PRAGMA wal_checkpoint(PASSIVE)`` at most once per interval per board,
    from the dispatcher tick under the dispatch lock. Never raises: pure
    hygiene, must not fail a tick."""
    try:
        key = str(db_path.resolve())
    except OSError:
        key = str(db_path)
    now = time.monotonic()
    with _WAL_CHECKPOINT_LOCK:
        last = _LAST_WAL_CHECKPOINT.get(key)
        if last is not None and (now - last) < _WAL_CHECKPOINT_INTERVAL_SECONDS:
            return
        # Claim the slot first so concurrent same-process ticks don't
        # double-checkpoint on the boundary.
        _LAST_WAL_CHECKPOINT[key] = now
    try:
        row = conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        _kb._log.debug(
            "kanban WAL checkpoint (PASSIVE) on %s -> %s "
            "(busy, wal_frames, checkpointed_frames)",
            key, tuple(row) if row is not None else None,
        )
    except sqlite3.Error as exc:
        _kb._log.debug("kanban WAL checkpoint on %s skipped: %s", key, exc)


def _looks_like_tls_record_at(data: bytes, offset: int) -> bool:
    """Return True for a TLS record header at ``data[offset:]``."""
    if len(data) < offset + 5:
        return False
    content_type, major, minor = data[offset], data[offset + 1], data[offset + 2]
    length = int.from_bytes(data[offset + 3:offset + 5], "big")
    return (
        content_type in {0x14, 0x15, 0x16, 0x17}
        and major == 0x03
        and minor in {0x00, 0x01, 0x02, 0x03, 0x04}
        and 0 < length <= 18432
    )


def _validate_sqlite_header(path: Path) -> None:
    """Fail early with an actionable error for non-SQLite Kanban DB files.
    ``sqlite3.connect()`` creates missing and zero-byte files, so those pass;
    non-empty files must carry the SQLite header, so a corrupt page 0 isn't
    collapsed into a generic PRAGMA error and the gateway's corrupt-board
    handling can identify the board by fingerprint."""
    try:
        if path.stat().st_size == 0:
            return
    except OSError:
        return
    # Byte-level probe: must run BEFORE any connection to this path exists
    # (read_header_bytes_preopen refuses once one is live, because the close()
    # would cancel this process's POSIX locks).
    from hermes_cli.sqlite_safe_read import read_header_bytes_preopen

    head = read_header_bytes_preopen(path, length=64)
    if head is None or head.startswith(_SQLITE_HEADER):
        return
    signature = ""
    if head.startswith(b"SQLit") and _looks_like_tls_record_at(head, 5):
        signature = " (TLS record header detected at byte offset 5)"
    elif _looks_like_tls_record_at(head, 0):
        signature = " (TLS record header detected at byte offset 0)"
    raise sqlite3.DatabaseError(
        "file is not a database: invalid SQLite header for "
        f"{path}{signature}; first_32={head[:32].hex(' ')}"
    )


class KanbanDbCorruptError(RuntimeError):
    """Raised when an existing kanban DB file fails integrity checks — a
    fail-closed guard against silently recreating a corrupt board (which would
    destroy the user's tasks). Carries the path and the backup made first."""

    def __init__(self, db_path: Path, backup_path: Optional[Path], reason: str):
        self.db_path = db_path
        self.backup_path = backup_path
        self.reason = reason
        super().__init__(
            f"Refusing to open corrupt kanban DB at {db_path}: {reason}. "
            f"Original preserved; backup at {_backup_label(backup_path)}."
        )


def _backup_label(backup_path: Optional[Path]) -> str:
    return str(backup_path) if backup_path is not None else "<backup failed>"


def _prune_corrupt_backups(parent: Path, base_name: str, keep: Optional[Path] = None) -> None:
    """Keep only the ``_CORRUPT_BACKUP_RETENTION`` newest (by mtime)
    ``<db>.corrupt.<hash>.bak`` files plus their ``-wal``/``-shm`` copies.
    ``keep`` (the just-created backup) is never pruned regardless of mtime —
    ``shutil.copy2`` preserves the source timestamp, which may be older than
    existing backups. Best-effort: prune failures never mask the corruption
    error the caller is about to raise."""
    try:
        backups = [
            candidate
            for candidate in parent.glob(f"{base_name}.corrupt.*.bak")
            if candidate.is_file() and candidate != keep
        ]
    except OSError:
        return
    budget = max(_CORRUPT_BACKUP_RETENTION - (1 if keep is not None else 0), 0)
    if len(backups) <= budget:
        return

    def _mtime(item: Path) -> float:
        try:
            return item.stat().st_mtime
        except OSError:
            return 0.0

    backups.sort(key=_mtime, reverse=True)
    for stale in backups[budget:]:
        for victim in (stale, stale.with_name(stale.name + "-wal"), stale.with_name(stale.name + "-shm")):
            with contextlib.suppress(OSError):
                victim.unlink(missing_ok=True)


def _backup_corrupt_db(path: Path) -> Optional[Path]:
    """Copy a corrupt DB (and WAL/SHM sidecars) to a content-addressed backup.
    The name is deterministic in the main DB's sha256, so repeated quarantines
    of the same bytes reuse one backup while changed bytes get a separate one.
    Returns the main backup path, or ``None`` if the copy failed (the caller
    still raises loudly). Writes are confined to the DB's parent directory:
    the basename derives only from ``path.name`` + content hash."""
    # Pin the resolved parent (``resolve()`` collapses ``..`` and symlinks); we
    # only ever write inside it.
    resolved = path.resolve()
    parent = resolved.parent
    base_name = resolved.name  # basename only
    # Fingerprinting reads the whole file — a close()-on-a-database-file hazard
    # (cancels this process's POSIX advisory locks; see sqlite_safe_read), so it
    # must only run once the board is out of service. Another SessionDB/kanban
    # connection in this process would still be at risk — so REFUSE rather than
    # warn-and-proceed: losing a forensic copy beats corrupting the live DB.
    from hermes_cli.sqlite_safe_read import has_live_connection

    if has_live_connection(resolved):
        _kb._log.error(
            "refusing to quarantine %s: a connection to it is still open in "
            "this process, and fingerprinting the file would cancel that "
            "connection's POSIX locks. Close all connections first.",
            resolved,
        )
        return None
    digest = hashlib.sha256()
    try:
        with resolved.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return None
    candidate = parent / f"{base_name}.corrupt.{digest.hexdigest()[:16]}.bak"
    # Defensive: candidate must still be inside parent after construction.
    if candidate.parent != parent:
        return None
    if not candidate.exists():
        try:
            shutil.copy2(resolved, candidate)
        except OSError:
            return None
        # A NEW backup landed — enforce the retention cap so mutating-corruption
        # loops can't accumulate quarantines forever.
        _prune_corrupt_backups(parent, base_name, keep=candidate)
    for suffix in ("-wal", "-shm"):
        sidecar = parent / (base_name + suffix)
        sidecar_backup = parent / (candidate.name + suffix)
        if (
            sidecar.parent != parent or not sidecar.exists()
            or sidecar_backup.parent != parent or sidecar_backup.exists()
        ):
            continue
        with contextlib.suppress(OSError):
            shutil.copy2(sidecar, sidecar_backup)
    return candidate


# Repairable integrity_check error classes — both *index-scoped*: the table
# b-tree is intact and REINDEX rebuilds the index losslessly. The index name is
# parsed generically (no hardcoded list). Anything else (page corruption,
# "malformed", freelist damage, …) keeps the fail-closed behavior.
_REPAIRABLE_INDEX_ERROR_PATTERNS = (
    re.compile(r"^wrong # of entries in index (?P<index>.+)$"),
    re.compile(r"^row \d+ missing from index (?P<index>.+)$"),
)


def _integrity_messages_ok(messages: list[str]) -> bool:
    """True iff ``PRAGMA integrity_check`` output is the single ``ok`` row."""
    return len(messages) == 1 and messages[0].strip().lower() == "ok"


def _run_integrity_check(conn: sqlite3.Connection) -> list[str]:
    """Return all ``PRAGMA integrity_check`` message rows as strings."""
    rows = conn.execute("PRAGMA integrity_check").fetchall()
    return [str(row[0]) for row in rows if row is not None and row[0] is not None]


def _probe_integrity(path: Path) -> list[str]:
    """Open ``path`` read/write (so SQLite can recover/checkpoint a healthy WAL
    / hot-journal DB before we judge it) and return ``integrity_check``
    messages. ``OperationalError`` (locked/busy) propagates raw — not corruption."""
    probe = _sqlite_connect(path)
    try:
        return _run_integrity_check(probe)
    finally:
        probe.close()


def _repairable_index_names(messages: list[str]) -> Optional[list[str]]:
    """Distinct index names iff EVERY message is index-repairable, else ``None``
    (caller fails closed; also ``None`` for no messages). First-appearance
    order is preserved so the REINDEX pass is deterministic."""
    names: list[str] = []
    for raw in messages:
        message = (raw or "").strip()
        if not message:
            continue
        for pattern in _REPAIRABLE_INDEX_ERROR_PATTERNS:
            match = pattern.match(message)
            if match:
                break
        else:
            return None
        name = match.group("index").strip()
        if name and name not in names:
            names.append(name)
    return names or None


def _attempt_index_reindex_repair(path: Path, index_names: list[str]) -> tuple[bool, list[str]]:
    """REINDEX the named indexes (per-index first; bare ``REINDEX`` fallback if
    a parsed name is an internal/auto index), then re-run integrity_check.
    Returns ``(clean, post_repair_messages)``; never raises. Callers must hold
    the board's cross-process init flock so nothing connects mid-repair."""
    try:
        conn = _sqlite_connect(path)
    except sqlite3.Error as exc:
        return False, [f"could not reopen for REINDEX: {exc}"]
    try:
        # Every reported name is already known to be index-only corruption.
        # Bare REINDEX avoids interpolating identifiers and rebuilds the same
        # affected indexes plus any healthy peers before the mandatory recheck.
        conn.execute("REINDEX")
        messages = _run_integrity_check(conn)
    except sqlite3.Error as exc:
        return False, [f"REINDEX failed: {exc}"]
    finally:
        conn.close()
    return _integrity_messages_ok(messages), messages


def _missing_or_empty(resolved: Path) -> bool:
    """True for a missing / zero-byte / unstat-able DB file — nothing to probe."""
    try:
        return not resolved.exists() or resolved.stat().st_size == 0
    except OSError:
        return True


def _probe_for_corruption(resolved: Path) -> tuple[Optional[list[str]], Optional[str]]:
    """``(messages, reason)`` from an integrity probe; ``reason`` is ``None``
    when healthy and ``messages`` is ``None`` when sqlite refused to open the
    file at all. ``OperationalError`` (lock/busy) is NOT corruption and
    propagates raw so a locked healthy DB is never quarantined."""
    try:
        messages = _probe_integrity(resolved)
    except sqlite3.OperationalError:
        raise
    except sqlite3.DatabaseError as exc:
        return None, f"sqlite refused to open file: {exc}"
    if _integrity_messages_ok(messages):
        return messages, None
    return messages, f"integrity_check returned {messages[0] if messages else '<no row>'!r}"


def _guard_existing_db_is_healthy(path: Path) -> None:
    """Run ``PRAGMA integrity_check`` on an existing non-empty DB file.

    Narrow auto-repair when the failure is ONLY index-scoped (table b-trees
    intact): content-addressed corrupt backup FIRST, REINDEX under the
    caller-held init flock, re-check, proceed only if clean. Anything else
    (page corruption, ``malformed``, unclean re-check) fails closed: back up
    the file + sidecars and raise :class:`KanbanDbCorruptError` so callers
    never recreate the schema on top of a damaged DB. ``OperationalError``
    (lock/busy) is NOT corruption and propagates raw (no spurious backup).
    No-op for missing / zero-byte files and paths already proven healthy this
    process. All writes are confined to the resolved path's parent.
    """
    try:
        resolved = path.resolve()
    except OSError:
        return
    if _missing_or_empty(resolved) or str(resolved) in _INITIALIZED_PATHS:
        return
    messages, reason = _probe_for_corruption(resolved)
    if reason is None:
        return
    # Quarantine FIRST — both the repair and fail-closed paths preserve the
    # pre-touch bytes before anything mutates the file.
    backup = _backup_corrupt_db(resolved)
    index_names = _repairable_index_names(messages or [])
    if index_names:
        _kb._log.warning(
            "kanban DB %s failed integrity_check with index-only errors "
            "(%s); pre-repair backup at %s — attempting REINDEX auto-repair.",
            resolved, ", ".join(index_names), _backup_label(backup),
        )
        repaired, post = _attempt_index_reindex_repair(resolved, index_names)
        if repaired:
            _kb._log.warning(
                "kanban DB %s auto-repaired via REINDEX (%s); "
                "integrity_check now clean. Pre-repair copy kept at %s.",
                resolved, ", ".join(index_names), _backup_label(backup),
            )
            return
        reason = (
            f"{reason}; REINDEX auto-repair attempted but integrity_check "
            f"still returned {post[0] if post else '<no row>'!r}"
        )
    raise KanbanDbCorruptError(resolved, backup, reason)


@dataclass
class RepairResult:
    """Outcome of :func:`repair_db`. ``status``: ``"ok"`` (already clean),
    ``"repaired"`` (index-only errors, REINDEX applied, re-check clean;
    ``backup_path`` is the pre-repair copy), ``"corrupt"`` (non-index error
    class, or re-check still dirty), ``"missing"`` (no / zero-byte file)."""

    status: str
    db_path: Path
    messages: list[str] = field(default_factory=list)
    post_repair_messages: list[str] = field(default_factory=list)
    backup_path: Optional[Path] = None
    reindexed: list[str] = field(default_factory=list)


def repair_db(db_path: Optional[Path] = None, *, board: Optional[str] = None) -> RepairResult:
    """Probe a kanban DB and apply the narrow index-REINDEX repair if needed.
    Same policy as :func:`_guard_existing_db_is_healthy` (quarantine BEFORE
    any mutation; REINDEX under the init flock; anything non-index stays
    corrupt), but returns a :class:`RepairResult` instead of raising so
    ``hermes kanban repair`` can pick its exit code. ``OperationalError``
    (locked/busy) still propagates raw: a locked healthy DB must not be
    quarantined."""
    path = db_path if db_path is not None else _kb.kanban_db_path(board=board)
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    if _missing_or_empty(resolved):
        return RepairResult(status="missing", db_path=resolved)

    with _cross_process_init_lock(resolved):
        messages, reason = _probe_for_corruption(resolved)
        if messages is None:
            # Same quarantine the connect-time guard takes when sqlite
            # refuses to open the file at all.
            return RepairResult(
                status="corrupt", db_path=resolved, messages=[str(reason)],
                backup_path=_backup_corrupt_db(resolved),
            )
        if reason is None:
            return RepairResult(status="ok", db_path=resolved, messages=messages)

        # Quarantine FIRST — identical policy to the connect-time guard.
        backup = _backup_corrupt_db(resolved)
        index_names = _repairable_index_names(messages)
        if not index_names:
            return RepairResult(status="corrupt", db_path=resolved, messages=messages, backup_path=backup)
        repaired, post = _attempt_index_reindex_repair(resolved, index_names)
        # The file changed on disk; force the next connect() in this process
        # to re-probe instead of trusting the stale healthy-path cache.
        with _INIT_LOCK:
            _INITIALIZED_PATHS.discard(str(resolved))
        return RepairResult(
            status="repaired" if repaired else "corrupt",
            db_path=resolved,
            messages=messages,
            post_repair_messages=post,
            backup_path=backup,
            reindexed=index_names,
        )


def _schema_is_present(conn: sqlite3.Connection) -> bool:
    """Whether an open connection actually sees the kanban schema. ``tasks`` is
    the sentinel (SCHEMA_SQL always creates it; SQLite loses tables
    all-or-nothing), so one ``sqlite_master`` lookup on the resident page 1
    suffices — cheap by design, it runs on every steady-state connect()."""
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tasks' LIMIT 1"
        ).fetchone()
    except sqlite3.DatabaseError:
        # Unreadable schema table is not this guard's call — the full init
        # path's header/integrity probes classify and quarantine it.
        return False
    return row is not None


def _open_configured(path: Path, under_lock) -> tuple[sqlite3.Connection, Any]:
    """Open ``path`` with the kanban PRAGMA set, then run ``under_lock(conn)``.
    WAL activation and ``under_lock`` share the ``_INIT_LOCK`` critical section:
    WAL setup can take an exclusive lock while SQLite creates sidecars for a
    fresh DB, and concurrent gateway startup threads must not race before
    ``_INITIALIZED_PATHS`` is populated. Closed if anything raises."""
    conn = _sqlite_connect(path)
    try:
        conn.row_factory = sqlite3.Row
        conn.text_factory = _kb._lossy_text
        with _INIT_LOCK:
            # WAL doesn't work on network filesystems; the helper falls back to
            # DELETE with one ERROR log (see hermes_state_wal._WAL_INCOMPAT_MARKERS).
            from hermes_state_wal import apply_wal_with_fallback
            apply_wal_with_fallback(conn, db_label=f"kanban.db ({path.name})")
            # FULL (not NORMAL): fsync before each checkpoint to narrow the
            # crash window that can leave a b-tree page header torn.
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("PRAGMA wal_autocheckpoint=100")
            # Bound the WAL file: the periodic explicit checkpoint is PASSIVE
            # (never truncates), so SQLite trims -wal to this limit on the
            # writer's natural post-checkpoint reset.
            conn.execute("PRAGMA journal_size_limit=8388608")
            conn.execute("PRAGMA foreign_keys=ON")
            # Zero freed pages so a later torn write can't expose stale cells.
            conn.execute("PRAGMA secure_delete=ON")
            # Surface corrupt cells as read errors instead of silent wrong data.
            conn.execute("PRAGMA cell_size_check=ON")
            out = under_lock(conn)
    except Exception:
        conn.close()
        raise
    return conn, out


def _refuse_dead_board_resurrection(path: Path, board: Optional[str]) -> None:
    """Refuse to create a fresh DB for a board that is not live.

    ``board=None`` (or ``default``) is unaffected — except that a None board
    can still *resolve* through the current-board context (``--board`` scope,
    ``HERMES_KANBAN_BOARD``, the ``current`` file) to a named board dir; an
    ``archived`` tombstone in that dir gets the same refusal. For any other
    slug whose DB file does not exist yet, opening it would mkdir the board
    directory and leave an empty DB-only stub — exactly how archived boards
    (moved to ``_archived/`` with an ``archived`` tombstone ``board.json``) and
    hard-deleted boards (no directory left at all) used to reappear as empty
    active boards via stale dashboard/gateway read paths (#43243). Creation
    is the job of :func:`kanban_db.create_board` (which writes the metadata
    first); read paths get an actionable error instead of a resurrected board.
    """
    if path.exists():
        return  # existing DB: a plain open, never a resurrection
    if board is None:
        # Default-DB and env-pinned paths never sit under a board dir, so a
        # board.json here means the current-board context resolved to that
        # board's dir; refuse only the archived case (a fresh home has no
        # board.json next to its kanban.db, so creation still self-heals).
        tombstone = path.parent / "board.json"
        if tombstone.exists():
            import json
            try:
                raw = json.loads(tombstone.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                return
            if isinstance(raw, dict) and raw.get("archived"):
                raise ValueError(
                    f"kanban board {path.parent.name!r} is archived; "
                    "refusing to recreate its database"
                )
        return
    try:
        slug = _kb._normalize_board_slug(board)
    except ValueError:
        return  # malformed slug: let the later open surface the error
    if not slug or slug == _kb.DEFAULT_BOARD:
        return
    meta = _kb.read_board_metadata(slug)
    if meta.get("archived"):
        raise ValueError(f"kanban board {slug!r} is archived; refusing to recreate its database")
    if not _kb.board_metadata_path(slug).exists():
        raise ValueError(f"kanban board {slug!r} does not exist; create it with `hermes kanban boards create {slug}`")


def connect(db_path: Optional[Path] = None, *, board: Optional[str] = None) -> sqlite3.Connection:
    """Open (and initialize if needed) the kanban DB. WAL is (re)enabled on
    every connection so a re-created file stays robust; the first connection
    per path auto-runs :func:`init_db`, later ones skip via
    ``_INITIALIZED_PATHS``. Path: explicit ``db_path``, else ``board``, else
    :func:`kanban_db_path` (``HERMES_KANBAN_DB`` -> ``HERMES_KANBAN_BOARD`` ->
    ``<root>/kanban/current`` -> ``default``)."""
    path = db_path if db_path is not None else _kb.kanban_db_path(board=board)
    from agent.delegation_context import kanban_path_is_fenced
    if kanban_path_is_fenced(path):
        # Reads must not enter schema/backfill write transactions. Never create a
        # missing board or migrate on a descendant's behalf; the owner initializes it.
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        conn.text_factory = _kb._lossy_text
        if not _schema_is_present(conn):
            conn.close()
            raise PermissionError("Kanban descendants require an initialized board; ask its owner to initialize it")
        return conn
    _refuse_dead_board_resurrection(path, board)
    path.parent.mkdir(parents=True, exist_ok=True)

    # Fast path: once THIS process has initialized this path, skip the
    # cross-process init lock. Taking it on every connect let a single stalled
    # holder (e.g. an external `hermes kanban list` mid-integrity-probe) block
    # the gateway dispatcher's next-tick connect() forever, and steady-state has
    # nothing for it to protect (no schema/migration writes).
    resolved = str(path.resolve())
    if resolved in _INITIALIZED_PATHS:
        conn, schema_present = _open_configured(path, _schema_is_present)
        if schema_present:
            try:
                _bind_action_receipt_board(conn, path, board)
            except Exception:
                conn.close()
                raise
            return conn
        # Cache says "initialized", file says otherwise: it was deleted or
        # replaced under a live process and the open silently recreated an empty
        # DB. Left alone, every query fails with "no such table: tasks" for the
        # rest of the process's life. Drop the stale entry and re-init.
        conn.close()
        with _INIT_LOCK:
            # Drop the stale cache entry and fall through to the full init path, which re-runs the header
            # and integrity probes and the schema script under the cross-process lock. See #83445.
            _INITIALIZED_PATHS.discard(resolved)
        _kb._log.warning(
            "kanban DB %s lost its schema after this process initialized it "
            "(deleted or replaced externally); re-initializing.",
            path,
        )

    with _cross_process_init_lock(path):
        # Read-only file/sidecar preflight first, so a stray read-only kanban.db
        # fails actionably instead of "attempt to write a readonly database".
        # See #12508.
        from hermes_state import preflight_db_writability
        preflight_db_writability(path, db_label=f"kanban.db ({path.name})")
        # Cheap byte-level header check before any sqlite connection, then the
        # full integrity probe (cached per path via _INITIALIZED_PATHS).
        _validate_sqlite_header(path)
        _guard_existing_db_is_healthy(path)
        resolved = str(path.resolve())

        def _init_if_needed(conn: sqlite3.Connection) -> None:
            # Idempotent; runs under _INIT_LOCK so same-process dispatcher
            # threads can't race the ALTER TABLE pass with stale PRAGMA snapshots.
            if resolved not in _INITIALIZED_PATHS:
                conn.executescript(_kb.SCHEMA_SQL)
                identity_board = _trusted_board_for_path(path, board) or _kb.DEFAULT_BOARD
                _kb.ensure_board_identity_schema(
                    conn, identity_board=identity_board
                )
                _migrate_add_optional_columns(
                    conn,
                    identity_board=identity_board,
                )
                _bind_action_receipt_board(conn, path, board)
                _INITIALIZED_PATHS.add(resolved)

        conn, _ = _open_configured(path, _init_if_needed)
    return conn


@contextlib.contextmanager
def connect_closing(db_path: Optional[Path] = None, *, board: Optional[str] = None):
    """Open a kanban DB connection and guarantee it is closed on exit. Use
    instead of ``with kb.connect() as conn:`` — sqlite3's context manager only
    commits/rolls back, it does NOT close the fd, so long-lived processes
    (gateway, dashboard) leak FDs until ``[Errno 24] Too many open files``.

    See #33159 for the production incident.
    """
    conn = connect(db_path=db_path, board=board)
    try:
        yield conn
    finally:
        with contextlib.suppress(Exception):
            conn.close()


def init_db(db_path: Optional[Path] = None, *, board: Optional[str] = None) -> Path:
    """Create the schema if it doesn't exist; return the path used. Unlike
    :func:`connect`'s cached first-time auto-init, this always re-runs the
    migration pass — callers that know the on-disk schema may have drifted
    (tests writing legacy event kinds, external upgrades) use it to force it."""
    path = db_path if db_path is not None else _kb.kanban_db_path(board=board)
    _refuse_dead_board_resurrection(path, board)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Clear the cache entry so connect() re-runs schema + migrations.
    with _INIT_LOCK:
        _INITIALIZED_PATHS.discard(str(path.resolve()))
    with contextlib.closing(connect(path, board=board)):
        pass
    return path


# Nullable/defaulted columns of the v1 ``tasks`` CREATE TABLE that external
# harnesses seeding a board with a reduced schema have omitted. Hermes's own
# DBs always carry them, so this is a no-op there; without it a board that
# also has ``task_runs`` fails every ``connect()`` inside
# ``_backfill_legacy_inflight_runs`` ("no such column: claim_lock") — before
# ``_INITIALIZED_PATHS`` caches, so the dispatcher re-raises each tick (#112953).
# DDL must match SCHEMA_SQL exactly.
_BASE_TASK_COLUMNS = (
    ("body", "body TEXT"),
    ("assignee", "assignee TEXT"),
    ("priority", "priority INTEGER DEFAULT 0"),
    ("created_by", "created_by TEXT"),
    ("started_at", "started_at INTEGER"),
    ("completed_at", "completed_at INTEGER"),
    ("workspace_kind", "workspace_kind TEXT NOT NULL DEFAULT 'scratch'"),
    ("workspace_path", "workspace_path TEXT"),
    ("claim_lock", "claim_lock TEXT"),
    ("claim_expires", "claim_expires INTEGER"),
)

# Additive ``tasks`` columns in the order legacy DBs receive them (= physical
# column order for ``SELECT *`` on migrated boards).
_EARLY_TASK_COLUMNS = (
    ("tenant", "tenant TEXT"),
    ("result", "result TEXT"),
    ("branch_name", "branch_name TEXT"),
    ("project_id", "project_id TEXT"),
    ("idempotency_key", "idempotency_key TEXT"),
)

# (new column, ddl, legacy source column, copy statement) — see the
# RENAME-avoidance note in ``_migrate_add_optional_columns``.
_RENAMED_TASK_COLUMNS = (
    (
        "consecutive_failures", "consecutive_failures INTEGER NOT NULL DEFAULT 0",
        "spawn_failures", "UPDATE tasks SET consecutive_failures = COALESCE(spawn_failures, 0)",
    ),
    ("worker_pid", "worker_pid INTEGER", "", ""),
    (
        "last_failure_error", "last_failure_error TEXT",
        "last_spawn_error", "UPDATE tasks SET last_failure_error = last_spawn_error",
    ),
)

# NULL / 0 defaults below reproduce the behaviour existing rows had before the
# column existed.
_LATER_TASK_COLUMNS = (
    ("max_runtime_seconds", "max_runtime_seconds INTEGER"),
    ("last_heartbeat_at", "last_heartbeat_at INTEGER"),
    ("current_run_id", "current_run_id INTEGER"),
    ("workflow_template_id", "workflow_template_id TEXT"),
    ("current_step_key", "current_step_key TEXT"),
    # JSON array of skill names the dispatcher force-loads via --skills.
    ("skills", "skills TEXT"),
    # Per-task override for the consecutive-failure circuit breaker; NULL =
    # ``kanban.failure_limit`` config, then ``DEFAULT_FAILURE_LIMIT``.
    ("max_retries", "max_retries INTEGER"),
    ("model_override", "model_override TEXT"),
    ("provider_override", "provider_override TEXT"),
    ("reasoning_effort", "reasoning_effort TEXT"),
    # Ralph-style goal loop toggle; 0 = classic single-shot worker.
    ("goal_mode", "goal_mode INTEGER NOT NULL DEFAULT 0"),
    ("goal_max_turns", "goal_max_turns INTEGER"),
    ("completion_contract", "completion_contract TEXT"),
    ("session_id", "session_id TEXT"),
    # Typed block reason (VALID_BLOCK_KINDS); NULL = generic human blocker.
    ("block_kind", "block_kind TEXT"),
    ("block_recurrences", "block_recurrences INTEGER NOT NULL DEFAULT 0"),
    ("block_identity", "block_identity TEXT"),
    ("block_identity_state", "block_identity_state TEXT NOT NULL DEFAULT 'none'"),
    # Spawn-time start fingerprint of worker_pid (PID-reuse guard; NULL = legacy row).
    ("worker_started_at", "worker_started_at INTEGER"),
    # Default-inert fencing state for authenticated action receipts.
    ("action_generation", "action_generation INTEGER NOT NULL DEFAULT 0"),
    ("park_generation", "park_generation INTEGER NOT NULL DEFAULT 0"),
)

_NOTIFY_SUB_COLUMNS = (
    ("last_ping_event_id", "last_ping_event_id INTEGER NOT NULL DEFAULT 0"),
    ("notifier_profile", "notifier_profile TEXT"),
    ("delivery_mode", "delivery_mode TEXT NOT NULL DEFAULT 'notify'"),
    ("chat_type", "chat_type TEXT"),
    # Platform-specific stable alt ID (Signal UUID, Feishu union_id, ...)
    # so an active-wake replay reconstructs the SAME ``build_session_key``
    # (which prefers ``user_id_alt``). NULL is inert.
    ("user_id_alt", "user_id_alt TEXT"),
    ("delivery_metadata", "delivery_metadata TEXT"),
)

_TASK_RUN_COLUMNS = (
    # Keep drifted pre-AUTOINCREMENT tables copyable through a fixed, typed
    # rebuild operation. These are nullable additive columns in the canonical
    # schema, so adding an absent column preserves every legacy row.
    ("step_key", "step_key TEXT"),
    ("claim_lock", "claim_lock TEXT"),
    ("claim_expires", "claim_expires INTEGER"),
    ("worker_pid", "worker_pid INTEGER"),
    # Spawn-time start fingerprint of the run's worker_pid (PID-reuse guard for the
    # terminal-worker reaper; NULL = legacy row, never signalled).
    ("worker_started_at", "worker_started_at INTEGER"),
    ("max_runtime_seconds", "max_runtime_seconds INTEGER"),
    ("last_heartbeat_at", "last_heartbeat_at INTEGER"),
    ("ended_at", "ended_at INTEGER"),
    ("outcome", "outcome TEXT"),
    ("summary", "summary TEXT"),
    ("metadata", "metadata TEXT"),
    ("error", "error TEXT"),
)


def _column_names(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in conn.execute("SELECT name FROM pragma_table_info(?)", (table,))}


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone() is not None


def _trusted_board_for_path(path: Path, board: Optional[str]) -> Optional[str]:
    """Derive board identity from the resolved physical database when possible."""
    resolved = path.expanduser().resolve()
    if resolved == (_kb.kanban_home() / "kanban.db").resolve():
        return _kb.DEFAULT_BOARD
    try:
        relative = resolved.relative_to(_kb.boards_root().resolve())
    except ValueError:
        relative = None
    if relative is not None and len(relative.parts) == 2 and relative.name == "kanban.db":
        return _kb._require_slug(relative.parts[0])
    if board is None:
        return None
    return _kb._normalize_board_slug(board) or _kb.DEFAULT_BOARD


def _bind_action_receipt_board(
    conn: sqlite3.Connection, path: Path, board: Optional[str],
) -> None:
    """Persist and verify the board selected by the trusted physical resolver."""
    trusted = _trusted_board_for_path(path, board)
    row = conn.execute("SELECT board FROM kanban_board_identity WHERE singleton = 1").fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO kanban_board_identity (singleton, board, board_scope_id, created_at, identity_version) VALUES (1, ?, ?, ?, 1)",
            (trusted or _kb.DEFAULT_BOARD, str(uuid.uuid4()), int(time.time())),
        )
    elif trusted is not None and row["board"] != trusted:
        # A fenced worker may be routed through a pinned DB whose physical path
        # is not the worker's logical board. Preserve the durable identity in
        # that case; only a missing identity is allowed to be derived from the
        # physical named-board path above.
        if _kb._explicit_board_intent_pinned():
            return
        raise ValueError(
            f"kanban database is bound to board {row['board']!r}, not {trusted!r}"
        )


def _migrate_add_optional_columns(
    conn: sqlite3.Connection, *, identity_board: str = "default",
) -> None:
    """Add columns introduced after v1 to legacy DBs (called via ``init_db``)."""
    cols = _column_names(conn, "tasks")
    for name, ddl in _BASE_TASK_COLUMNS + _EARLY_TASK_COLUMNS:
        if name not in cols:
            _add_column_if_missing(conn, "tasks", name, ddl)
    _add_column_if_missing(conn, "tasks", "dispatch_admission_id", "dispatch_admission_id TEXT")

    # Monitor tables are additive and intentionally inert while the feature is
    # disabled.  Create them after the nullable CAS column exists because the
    # trigger references that column.
    from hermes_cli.kanban_ready_monitor import ensure_schema as ensure_ready_monitor_schema
    ensure_ready_monitor_schema(conn, identity_board=identity_board)
    if _table_exists(conn, "kanban_ready_episodes"):
        _add_column_if_missing(conn, "kanban_ready_episodes", "authority_set_digest", "authority_set_digest TEXT")

    # Re-snapshot: DBs partially migrated by older releases may already carry
    # later columns (e.g. ``consecutive_failures``), keeping the legacy-column
    # migration idempotent.
    cols = _column_names(conn, "tasks")

    # Legacy renames via ADD-then-copy rather than ``RENAME COLUMN``: very old
    # DBs may lack the legacy column entirely (RENAME raises "no such column"),
    # and RENAME reparses the whole schema, failing if views/triggers reference
    # the old name. Historical counter values are preserved when present.
    for name, ddl, legacy, copy_sql in _RENAMED_TASK_COLUMNS:
        if name not in cols:
            added = _add_column_if_missing(conn, "tasks", name, ddl)
            if added and legacy and legacy in cols:
                conn.execute(copy_sql)
    for name, ddl in _LATER_TASK_COLUMNS:
        if name not in cols:
            _add_column_if_missing(conn, "tasks", name, ddl)

    _migrate_legacy_block_identity(conn)

    # Indexes over additive ``tasks`` columns must be created AFTER the columns
    # exist: ``executescript`` parses each statement against the live schema,
    # so a ``CREATE INDEX`` over a missing column in SCHEMA_SQL would abort
    # init on legacy boards before the ALTER TABLE pass runs. ``IF NOT EXISTS``
    # keeps re-running here cheap and correct on fresh DBs.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_assignee_status ON tasks(assignee, status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_tenant ON tasks(tenant)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_idempotency ON tasks(idempotency_key)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_session_id ON tasks(session_id)")

    # task_events.run_id back-fills as NULL for historical events (they predate
    # runs and can't be attributed).
    if "run_id" not in _column_names(conn, "task_events"):
        _add_column_if_missing(conn, "task_events", "run_id", "run_id INTEGER")

    # Same ordering rule as the ``tasks`` indexes above: index after column.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_events_run ON task_events(run_id, id)")

    if _table_exists(conn, "kanban_notify_subs"):
        notify_cols = _column_names(conn, "kanban_notify_subs")
        for name, ddl in _NOTIFY_SUB_COLUMNS:
            if name in notify_cols:
                continue
            _add_column_if_missing(conn, "kanban_notify_subs", name, ddl)
            if name == "delivery_mode":
                # Backfill ONLY on first-add: pre-column gateway subscriptions
                # had de facto active wake; defaulting them to 'notify' would
                # silently disable that on upgrade. TUI/CLI rows keep 'notify'
                # (matches _maybe_auto_subscribe). A later explicit downgrade
                # is never overwritten.
                conn.execute(
                    "UPDATE kanban_notify_subs SET delivery_mode = 'notify+wake' "
                    "WHERE platform != 'tui'"
                )

    if _table_exists(conn, "task_runs"):
        run_cols = _column_names(conn, "task_runs")
        for name, ddl in _TASK_RUN_COLUMNS:
            if name not in run_cols:
                _add_column_if_missing(conn, "task_runs", name, ddl)
        _backfill_legacy_inflight_runs(conn)

    # One-shot event-kind rename: old names still worked but were awkward on
    # the wire. Fires once per DB — after the UPDATE no rows match.
    for old, new in (
        ("ready", "promoted"),
        ("priority", "reprioritized"),
        ("spawn_auto_blocked", "gave_up"),
    ):
        conn.execute("UPDATE task_events SET kind = ? WHERE kind = ?", (new, old))

    _rebuild_drifted_tables(conn)
    _install_action_receipt_guards(conn)

    _migrate_storage_version_fences(conn)


def _migrate_storage_version_fences(conn: sqlite3.Connection) -> None:
    """Add operation/tuple version columns without changing legacy rows."""
    for table, columns in {
        "operation_keys": (("operation_version", "operation_version INTEGER NOT NULL DEFAULT 1"),
                            ("tuple_version", "tuple_version INTEGER NOT NULL DEFAULT 1")),
        "action_receipts": (("operation_version", "operation_version INTEGER NOT NULL DEFAULT 1"),
                            ("tuple_version", "tuple_version INTEGER NOT NULL DEFAULT 1")),
        "task_transition_receipts": (("operation_version", "operation_version INTEGER NOT NULL DEFAULT 1"),
                                     ("tuple_version", "tuple_version INTEGER NOT NULL DEFAULT 1"),
                                     ("result_tuple_hash", "result_tuple_hash TEXT"),
                                     ("result_identity_state", "result_identity_state TEXT")),
    }.items():
        if not _table_exists(conn, table):
            continue
        present = _column_names(conn, table)
        for name, ddl in columns:
            if name not in present:
                _add_column_if_missing(conn, table, name, ddl)


def _migrate_legacy_block_identity(conn: sqlite3.Connection) -> None:
    """Classify legacy blocker evidence conservatively and idempotently.

    Historical prose is never promoted to a known identity.  Rows with a
    blocker-shaped status, recurrence, or malformed event evidence become
    UNKNOWN; ordinary graph-only dependency waits remain ``none``.  A single
    redacted migration event per task makes the decision auditable without
    copying historical reason text into the new identity fields.
    """
    if not _table_exists(conn, "tasks") or not _table_exists(conn, "task_events"):
        return
    conn.execute(
        "CREATE TABLE IF NOT EXISTS kanban_storage_migrations "
        "(name TEXT PRIMARY KEY, applied_at INTEGER NOT NULL)"
    )
    if conn.execute(
        "SELECT 1 FROM kanban_storage_migrations WHERE name = 'block_identity_v1'"
    ).fetchone():
        return
    rows = conn.execute(
        "SELECT id, status, block_kind, block_recurrences, block_identity_state "
        "FROM tasks"
    ).fetchall()
    for row in rows:
        task_id = row["id"]
        state = row["block_identity_state"] or "none"
        malformed = False
        for event in conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ?", (task_id,)
        ):
            payload = event["payload"]
            if payload:
                try:
                    json.loads(payload)
                except (TypeError, ValueError):
                    malformed = True
                    break
        unknown = state == "unknown" or malformed or row["status"] == "blocked" \
            or row["block_kind"] is not None or int(row["block_recurrences"] or 0) > 0
        target = "unknown" if unknown else "none"
        if target != state:
            conn.execute(
                "UPDATE tasks SET block_identity = NULL, block_identity_state = ? WHERE id = ?",
                (target, task_id),
            )
        event_kind = "block_identity_unknown" if target == "unknown" else "block_identity_migrated"
        exists = conn.execute(
            "SELECT 1 FROM task_events WHERE task_id = ? AND kind = ? LIMIT 1",
            (task_id, event_kind),
        ).fetchone()
        if exists is None:
            payload = {"identity_state": target, "source": "legacy_migration"}
            if target == "unknown":
                payload["unknown_cause"] = "legacy_evidence"
            conn.execute(
                "INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?, ?, ?, ?)",
                (task_id, event_kind, json.dumps(payload, sort_keys=True), int(time.time())),
            )
    conn.execute(
        "INSERT INTO kanban_storage_migrations (name, applied_at) VALUES ('block_identity_v1', ?)",
        (int(time.time()),),
    )


def _install_action_receipt_guards(conn: sqlite3.Connection) -> None:
    """Install additive generation and immutable-record guards.

    Direct migration tests and recovery tools may intentionally supply only the
    legacy ``tasks``/``task_events`` subset. The normal initializer creates the
    complete schema before this pass; partial schemas get columns only and will
    receive guards when a full initialization is later performed.
    """
    required = (
        "kanban_board_identity",
        "tasks",
        "task_comments",
        "task_events",
        "task_links",
        "task_runs",
        "principal_registry_events",
        "kanban_capability_events",
        "operation_keys",
        "action_receipts",
        "advisory_notices",
    )
    if not all(_table_exists(conn, table) for table in required):
        return
    conn.executescript(
        """
        CREATE TRIGGER IF NOT EXISTS kanban_board_identity_immutable_update
        BEFORE UPDATE ON kanban_board_identity
        BEGIN SELECT RAISE(ABORT, 'immutable_board_identity'); END;
        CREATE TRIGGER IF NOT EXISTS kanban_board_identity_immutable_delete
        BEFORE DELETE ON kanban_board_identity
        BEGIN SELECT RAISE(ABORT, 'immutable_board_identity'); END;

        CREATE TRIGGER IF NOT EXISTS tasks_action_generation_update
        AFTER UPDATE ON tasks
        WHEN NEW.action_generation = OLD.action_generation
        BEGIN
            UPDATE tasks
               SET action_generation = action_generation + 1,
                   park_generation = park_generation +
                       CASE WHEN OLD.status = 'scheduled' OR NEW.status = 'scheduled'
                            THEN 1 ELSE 0 END
             WHERE id = NEW.id;
        END;

        CREATE TRIGGER IF NOT EXISTS task_comments_action_generation_insert
        AFTER INSERT ON task_comments
        BEGIN
            UPDATE tasks SET action_generation = action_generation + 1 WHERE id = NEW.task_id;
        END;
        CREATE TRIGGER IF NOT EXISTS task_comments_action_generation_update
        AFTER UPDATE ON task_comments
        BEGIN
            UPDATE tasks SET action_generation = action_generation + 1
             WHERE id IN (OLD.task_id, NEW.task_id);
        END;
        CREATE TRIGGER IF NOT EXISTS task_comments_action_generation_delete
        AFTER DELETE ON task_comments
        BEGIN
            UPDATE tasks SET action_generation = action_generation + 1 WHERE id = OLD.task_id;
        END;

        CREATE TRIGGER IF NOT EXISTS task_events_action_generation_insert
        AFTER INSERT ON task_events
        BEGIN
            UPDATE tasks SET action_generation = action_generation + 1 WHERE id = NEW.task_id;
        END;
        CREATE TRIGGER IF NOT EXISTS task_events_action_generation_update
        AFTER UPDATE ON task_events
        BEGIN
            UPDATE tasks SET action_generation = action_generation + 1
             WHERE id IN (OLD.task_id, NEW.task_id);
        END;
        CREATE TRIGGER IF NOT EXISTS task_events_action_generation_delete
        AFTER DELETE ON task_events
        BEGIN
            UPDATE tasks SET action_generation = action_generation + 1 WHERE id = OLD.task_id;
        END;

        CREATE TRIGGER IF NOT EXISTS task_links_action_generation_insert
        AFTER INSERT ON task_links
        BEGIN
            UPDATE tasks SET action_generation = action_generation + 1
             WHERE id IN (NEW.parent_id, NEW.child_id);
        END;
        CREATE TRIGGER IF NOT EXISTS task_links_action_generation_delete
        AFTER DELETE ON task_links
        BEGIN
            UPDATE tasks SET action_generation = action_generation + 1
             WHERE id IN (OLD.parent_id, OLD.child_id);
        END;
        CREATE TRIGGER IF NOT EXISTS task_links_action_generation_update
        AFTER UPDATE ON task_links
        BEGIN
            UPDATE tasks SET action_generation = action_generation + 1
             WHERE id IN (OLD.parent_id, OLD.child_id, NEW.parent_id, NEW.child_id);
        END;

        CREATE TRIGGER IF NOT EXISTS task_runs_action_generation_insert
        AFTER INSERT ON task_runs
        BEGIN
            UPDATE tasks SET action_generation = action_generation + 1 WHERE id = NEW.task_id;
        END;
        CREATE TRIGGER IF NOT EXISTS task_runs_action_generation_update
        AFTER UPDATE ON task_runs
        BEGIN
            UPDATE tasks SET action_generation = action_generation + 1
             WHERE id IN (OLD.task_id, NEW.task_id);
        END;
        CREATE TRIGGER IF NOT EXISTS task_runs_action_generation_delete
        AFTER DELETE ON task_runs
        BEGIN
            UPDATE tasks SET action_generation = action_generation + 1 WHERE id = OLD.task_id;
        END;

        CREATE TRIGGER IF NOT EXISTS receipt_bound_task_preserved
        BEFORE DELETE ON tasks
        WHEN EXISTS (SELECT 1 FROM action_receipts WHERE task_id = OLD.id)
          OR EXISTS (SELECT 1 FROM advisory_notices WHERE task_id = OLD.id)
        BEGIN SELECT RAISE(ABORT, 'receipt_bound_task'); END;
        CREATE TRIGGER IF NOT EXISTS receipt_bound_event_preserved_delete
        BEFORE DELETE ON task_events
        WHEN EXISTS (SELECT 1 FROM action_receipts WHERE event_id = OLD.id)
          OR EXISTS (SELECT 1 FROM advisory_notices WHERE event_id = OLD.id)
        BEGIN SELECT RAISE(ABORT, 'receipt_bound_event'); END;
        CREATE TRIGGER IF NOT EXISTS receipt_bound_event_preserved_update
        BEFORE UPDATE ON task_events
        WHEN EXISTS (SELECT 1 FROM action_receipts WHERE event_id = OLD.id)
          OR EXISTS (SELECT 1 FROM advisory_notices WHERE event_id = OLD.id)
        BEGIN SELECT RAISE(ABORT, 'receipt_bound_event'); END;
        CREATE TRIGGER IF NOT EXISTS receipt_bound_comment_preserved_delete
        BEFORE DELETE ON task_comments
        WHEN EXISTS (SELECT 1 FROM action_receipts WHERE projection_comment_id = OLD.id)
          OR EXISTS (SELECT 1 FROM advisory_notices WHERE projection_comment_id = OLD.id)
        BEGIN SELECT RAISE(ABORT, 'receipt_bound_comment'); END;
        CREATE TRIGGER IF NOT EXISTS receipt_bound_comment_preserved_update
        BEFORE UPDATE ON task_comments
        WHEN EXISTS (SELECT 1 FROM action_receipts WHERE projection_comment_id = OLD.id)
          OR EXISTS (SELECT 1 FROM advisory_notices WHERE projection_comment_id = OLD.id)
        BEGIN SELECT RAISE(ABORT, 'receipt_bound_comment'); END;

        CREATE TRIGGER IF NOT EXISTS principal_registry_events_immutable_update
        BEFORE UPDATE ON principal_registry_events BEGIN SELECT RAISE(ABORT, 'immutable_principal_event'); END;
        CREATE TRIGGER IF NOT EXISTS principal_registry_events_immutable_delete
        BEFORE DELETE ON principal_registry_events BEGIN SELECT RAISE(ABORT, 'immutable_principal_event'); END;
        CREATE TRIGGER IF NOT EXISTS kanban_capability_events_immutable_update
        BEFORE UPDATE ON kanban_capability_events BEGIN SELECT RAISE(ABORT, 'immutable_capability_event'); END;
        CREATE TRIGGER IF NOT EXISTS kanban_capability_events_immutable_delete
        BEFORE DELETE ON kanban_capability_events BEGIN SELECT RAISE(ABORT, 'immutable_capability_event'); END;

        CREATE TRIGGER IF NOT EXISTS operation_keys_immutable_update
        BEFORE UPDATE ON operation_keys BEGIN SELECT RAISE(ABORT, 'immutable_operation_key'); END;
        CREATE TRIGGER IF NOT EXISTS operation_keys_immutable_delete
        BEFORE DELETE ON operation_keys BEGIN SELECT RAISE(ABORT, 'immutable_operation_key'); END;
        CREATE TRIGGER IF NOT EXISTS action_receipts_immutable_update
        BEFORE UPDATE ON action_receipts BEGIN SELECT RAISE(ABORT, 'immutable_action_receipt'); END;
        CREATE TRIGGER IF NOT EXISTS action_receipts_immutable_delete
        BEFORE DELETE ON action_receipts BEGIN SELECT RAISE(ABORT, 'immutable_action_receipt'); END;
        CREATE TRIGGER IF NOT EXISTS advisory_notices_immutable_update
        BEFORE UPDATE ON advisory_notices BEGIN SELECT RAISE(ABORT, 'immutable_advisory_notice'); END;
        CREATE TRIGGER IF NOT EXISTS advisory_notices_immutable_delete
        BEFORE DELETE ON advisory_notices BEGIN SELECT RAISE(ABORT, 'immutable_advisory_notice'); END;
        """
    )


def _backfill_legacy_inflight_runs(conn: sqlite3.Connection) -> None:
    """One-shot backfill: tasks 'running' before runs existed carried
    claim_lock / claim_expires / worker_pid on the task row; synthesize a
    matching task_runs row so end-run / heartbeat have something to write.
    write_txn serializes against concurrent dispatchers, and the per-row
    UPDATE uses ``current_run_id IS NULL`` as a CAS guard so a racing claim
    can't produce an orphaned row."""
    with write_txn(conn, allow_nested=True):
        inflight = conn.execute(
            "SELECT id, assignee, claim_lock, claim_expires, worker_pid, "
            "       max_runtime_seconds, last_heartbeat_at, started_at "
            "FROM tasks "
            "WHERE status = 'running' AND current_run_id IS NULL"
        ).fetchall()
        for row in inflight:
            started = row["started_at"] or int(time.time())
            cur = conn.execute(
                """
                INSERT INTO task_runs (
                    task_id, profile, status,
                    claim_lock, claim_expires, worker_pid,
                    max_runtime_seconds, last_heartbeat_at,
                    started_at
                ) VALUES (?, ?, 'running', ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["id"], row["assignee"], row["claim_lock"],
                    row["claim_expires"], row["worker_pid"],
                    row["max_runtime_seconds"], row["last_heartbeat_at"],
                    started,
                ),
            )
            # CAS: only install the pointer if nothing claimed the task
            # since our SELECT (belt-and-suspenders under write_txn). On
            # failure mark the orphan run row reclaimed so it doesn't
            # look in-flight.
            upd = conn.execute(
                "UPDATE tasks SET current_run_id = ? "
                "WHERE id = ? AND current_run_id IS NULL",
                (cur.lastrowid, row["id"]),
            )
            if upd.rowcount != 1:
                conn.execute(
                    "UPDATE task_runs SET status = 'reclaimed', "
                    "    outcome = 'reclaimed', ended_at = ? "
                    "WHERE id = ?",
                    (int(time.time()), cur.lastrowid),
                )


def _table_has_drifted(conn: sqlite3.Connection, table: str) -> bool:
    """True when ``table`` still carries the legacy (pre-AUTOINCREMENT) shape."""
    info = conn.execute("SELECT name,type,pk FROM pragma_table_info(?)", (table,)).fetchall()
    if not info:
        return False  # table absent — nothing to rebuild
    if table == "kanban_notify_subs":
        lei = next((c for c in info if c["name"] == "last_event_id"), None)
        return lei is not None and (lei["type"] or "").upper() != "INTEGER"
    # task_events / task_comments / task_runs: id must be INTEGER and a PK.
    id_col = next((c for c in info if c["name"] == "id"), None)
    if id_col is None:
        return False
    return not ((id_col["type"] or "").upper() == "INTEGER" and id_col["pk"])


def _rebuild_drifted_tables(conn: sqlite3.Connection) -> None:
    """Rebuild any kanban table whose column types drifted from SCHEMA_SQL.

    Drifted boards crash the gateway notifier (``int(None)`` on a NULL id) and
    never match ``id > cursor``, silently losing every notification. Legacy
    TEXT ids are dropped (AUTOINCREMENT reassigns) and cursors reset to 0, so
    the first post-migration tick replays history once — safe for a feature
    that was already fully broken. One transaction under ``connect()``'s init
    locks so an interruption can't leave a table half-renamed. Idempotent.

    Each affected table is rebuilt with the standard SQLite pattern — CREATE new → INSERT shared columns →
    DROP old → RENAME — recreating its indexes too (DROP TABLE takes them down). See #35096.
    """
    drifted = [t for t in DRIFT_TABLES if _table_has_drifted(conn, t)]
    if not drifted:
        return

    had_ready_claim_trigger = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='kanban_ready_claim_admission'"
    ).fetchone() is not None
    conn.execute("BEGIN IMMEDIATE")
    try:
        if had_ready_claim_trigger:
            conn.execute("DROP TRIGGER kanban_ready_claim_admission")
        for table in drifted:
            _kb._log.info("kanban migration: rebuilding %s to match current schema", table)
            if table == "task_events":  # health: allow HX011 -- each branch owns fixed migration SQL.
                conn.execute("ALTER TABLE task_events RENAME TO task_events_legacy")
                conn.execute(
                    "CREATE TABLE task_events (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "task_id TEXT NOT NULL, run_id INTEGER, kind TEXT NOT NULL, payload TEXT, "
                    "created_at INTEGER NOT NULL)"
                )
                conn.execute(
                    "INSERT INTO task_events (task_id, run_id, kind, payload, created_at) "
                    "SELECT task_id, run_id, kind, payload, created_at FROM task_events_legacy"
                )
                conn.execute("DROP TABLE task_events_legacy")
                conn.execute("CREATE INDEX idx_events_task ON task_events(task_id, created_at)")
                conn.execute("CREATE INDEX idx_events_run ON task_events(run_id, id)")
            elif table == "task_comments":
                conn.execute("ALTER TABLE task_comments RENAME TO task_comments_legacy")
                conn.execute(
                    "CREATE TABLE task_comments (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "task_id TEXT NOT NULL, author TEXT NOT NULL, body TEXT NOT NULL, "
                    "created_at INTEGER NOT NULL)"
                )
                conn.execute(
                    "INSERT INTO task_comments (task_id, author, body, created_at) "
                    "SELECT task_id, author, body, created_at FROM task_comments_legacy"
                )
                conn.execute("DROP TABLE task_comments_legacy")
                conn.execute("CREATE INDEX idx_comments_task ON task_comments(task_id, created_at)")
            elif table == "task_runs":
                conn.execute("ALTER TABLE task_runs RENAME TO task_runs_legacy")
                conn.execute(
                    "CREATE TABLE task_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, "
                    "profile TEXT, step_key TEXT, status TEXT NOT NULL, claim_lock TEXT, claim_expires INTEGER, "
                    "worker_pid INTEGER, worker_started_at INTEGER, max_runtime_seconds INTEGER, "
                    "last_heartbeat_at INTEGER, started_at INTEGER NOT NULL, ended_at INTEGER, outcome TEXT, "
                    "summary TEXT, metadata TEXT, error TEXT)"
                )
                conn.execute(
                    "INSERT INTO task_runs (task_id, profile, step_key, status, claim_lock, claim_expires, "
                    "worker_pid, worker_started_at, max_runtime_seconds, last_heartbeat_at, started_at, ended_at, "
                    "outcome, summary, metadata, error) SELECT task_id, profile, step_key, status, claim_lock, "
                    "claim_expires, worker_pid, worker_started_at, max_runtime_seconds, last_heartbeat_at, "
                    "started_at, ended_at, outcome, summary, metadata, error FROM task_runs_legacy"
                )
                conn.execute("DROP TABLE task_runs_legacy")
                conn.execute("CREATE INDEX idx_runs_task ON task_runs(task_id, started_at)")
                conn.execute("CREATE INDEX idx_runs_status ON task_runs(status)")
            elif table == "kanban_notify_subs":
                conn.execute("ALTER TABLE kanban_notify_subs RENAME TO kanban_notify_subs_legacy")
                conn.execute(
                    "CREATE TABLE kanban_notify_subs (task_id TEXT NOT NULL, platform TEXT NOT NULL, "
                    "chat_id TEXT NOT NULL, thread_id TEXT NOT NULL DEFAULT '', user_id TEXT, user_id_alt TEXT, "
                    "chat_type TEXT, notifier_profile TEXT, delivery_mode TEXT NOT NULL DEFAULT 'notify', "
                    "delivery_metadata TEXT, created_at INTEGER NOT NULL, last_event_id INTEGER NOT NULL DEFAULT 0, "
                    "last_ping_event_id INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (task_id, platform, chat_id, thread_id))"
                )
                conn.execute(
                    "INSERT INTO kanban_notify_subs (task_id, platform, chat_id, thread_id, user_id, user_id_alt, "
                    "chat_type, notifier_profile, delivery_mode, delivery_metadata, created_at, last_event_id, "
                    "last_ping_event_id) SELECT task_id, platform, chat_id, thread_id, user_id, user_id_alt, "
                    "chat_type, notifier_profile, delivery_mode, delivery_metadata, created_at, "
                    "COALESCE(CAST(last_event_id AS INTEGER), 0), last_ping_event_id FROM kanban_notify_subs_legacy"
                )
                conn.execute("DROP TABLE kanban_notify_subs_legacy")
                conn.execute("CREATE INDEX idx_notify_task ON kanban_notify_subs(task_id)")
        if had_ready_claim_trigger:
            conn.execute(READY_CLAIM_TRIGGER_SQL)
        conn.execute("COMMIT")
    except Exception:
        with contextlib.suppress(sqlite3.OperationalError):
            conn.execute("ROLLBACK")
        raise


def _check_file_length_invariant(conn: sqlite3.Connection) -> None:
    """Raise ``sqlite3.DatabaseError`` if the file is shorter than its header
    page count claims (torn-extend). Both sides are read WITHOUT opening the
    database file (``PRAGMA page_count`` on the existing connection; ``stat()``
    for disk): an earlier bare ``open(path,"rb")`` probe was wrong because
    ``close()`` cancels every POSIX advisory lock this process holds on the
    file, silently dropping concurrent writers' (and a running VACUUM's) locks
    and letting other processes write into a database a writer still believed
    it owned (sqlite.org/howtocorrupt.html §2.2)."""
    from hermes_cli.sqlite_safe_read import file_length_matches_header

    # In WAL mode a just-committed page can still live in -wal, so the main
    # file legitimately lags its page count; only enforce under a rollback
    # journal, where every committed page must already be in the main file.
    try:
        row = conn.execute("PRAGMA journal_mode").fetchone()
        journal_mode = str(row[0]).lower() if row and row[0] is not None else ""
    except sqlite3.Error:
        return
    if journal_mode == "wal":
        return

    if file_length_matches_header(conn) is False:
        raise sqlite3.DatabaseError(
            "torn-extend detected: the database file is shorter than its "
            "header page count claims"
        )


# SQLite's busy_timeout backoff is near-deterministic, so stampeding writers
# re-collide in lockstep; a jittered 20-150ms retry on the transaction boundary
# breaks the convoy (mirrors state.db). Only BEGIN IMMEDIATE and COMMIT are
# retried — idempotent re-issues, so a CAS inside write_txn is never replayed.
# 5 retries (not state.db's 15): the 120s busy_timeout absorbs most waits.
_BUSY_MAX_RETRIES = 5
_BUSY_RETRY_MIN_S = 0.020  # 20ms
_BUSY_RETRY_MAX_S = 0.150  # 150ms


def _is_busy_error(exc: BaseException) -> bool:
    return isinstance(exc, sqlite3.OperationalError) and (
        "database is locked" in str(exc).lower()
        or "database is busy" in str(exc).lower()
    )


def _execute_boundary_with_retry(conn: sqlite3.Connection, sql: str) -> None:
    for attempt in range(_BUSY_MAX_RETRIES + 1):
        try:
            conn.execute(sql)
            return
        except sqlite3.OperationalError as exc:
            if not _is_busy_error(exc) or attempt == _BUSY_MAX_RETRIES:
                raise
            time.sleep(random.uniform(_BUSY_RETRY_MIN_S, _BUSY_RETRY_MAX_S))


def _main_db_file(conn: sqlite3.Connection) -> Optional[str]:
    """Filesystem path of *conn*'s main database (None for in-memory / unreadable)."""
    try:
        for _seq, name, file in conn.execute("PRAGMA database_list") or ():
            if name == "main":
                return file or None
    except (sqlite3.Error, TypeError, ValueError):
        pass
    return None


@contextlib.contextmanager
def write_txn(conn: sqlite3.Connection, *, allow_nested: bool = False):
    """IMMEDIATE write transaction; a claim CAS inside is atomic — at most one
    concurrent writer succeeds.

    Nesting is an explicit opt-in (``allow_nested=True`` → savepoint; otherwise
    a loud ``RuntimeError``). Only composition primitives (``create_task``,
    ``add_comment``) opt in — helpers with post-commit side effects
    (``complete_task`` & co.) must never run under an open outer transaction,
    since those side effects would fire while the outer txn can still roll back.
    """
    _kb._assert_not_delegated_child_mutation(_main_db_file(conn))
    if getattr(conn, "in_transaction", False):
        if not allow_nested:
            raise RuntimeError(
                "write_txn: already inside a transaction. Nested composition "
                "must opt in explicitly with write_txn(conn, allow_nested=True) "
                "(savepoint semantics; the inner RELEASE is not durable until "
                "the outer transaction commits)."
            )
        conn.execute("SAVEPOINT hermes_nested")
        try:
            yield conn
        except Exception:
            with contextlib.suppress(sqlite3.OperationalError):
                conn.execute("ROLLBACK TO hermes_nested")
                conn.execute("RELEASE hermes_nested")
            raise
        else:
            conn.execute("RELEASE hermes_nested")
        return

    _execute_boundary_with_retry(conn, "BEGIN IMMEDIATE")
    try:
        yield conn
    except Exception:
        # SQLite may already have auto-rolled-back (EIO, contention, corruption);
        # don't let this secondary failure shadow the real one.
        with contextlib.suppress(sqlite3.OperationalError):
            conn.execute("ROLLBACK")
        raise
    else:
        try:
            _execute_boundary_with_retry(conn, "COMMIT")
        except Exception:
            # COMMIT exhausted retries with the txn still open; roll back so the
            # connection isn't poisoned for the next BEGIN IMMEDIATE.
            with contextlib.suppress(sqlite3.OperationalError):
                conn.execute("ROLLBACK")
            raise
        # Post-commit torn-extend check — raise now rather than silently corrupt.
        _check_file_length_invariant(conn)


# Late-bound origin namespace (see module docstring); imported LAST so this
# module is fully populated before ``kanban_db`` imports from it.
from hermes_cli import kanban_db as _kb
