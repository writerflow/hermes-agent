"""Signed administration and versioned storage for Dashboard Triage release."""

from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass
import hashlib
import json
import logging
import os
from pathlib import Path
import sqlite3
import stat
import sys
import time
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

if TYPE_CHECKING:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

logger = logging.getLogger(__name__)


class ReleaseConflict(RuntimeError):
    """A protected board or hold changed or is incompatible with the operation."""


class ActiveHoldConflict(ReleaseConflict):
    """A generic edit attempted to alter an active planning hold."""


SCHEMA = """
CREATE TABLE IF NOT EXISTS dashboard_triage_holds (
    hold_id TEXT PRIMARY KEY,
    schema_version INTEGER NOT NULL DEFAULT 1 CHECK (schema_version = 1),
    task_id TEXT NOT NULL,
    board_instance TEXT NOT NULL,
    resolver_provider TEXT NOT NULL,
    resolver_issuer TEXT NOT NULL,
    resolver_org_id TEXT NOT NULL,
    resolver_user_id TEXT NOT NULL,
    planning_wait TEXT NOT NULL,
    enrolled_generation INTEGER NOT NULL,
    decision_id TEXT NOT NULL UNIQUE,
    ended_by TEXT CHECK (ended_by IN ('cancel', 'release'))
);
CREATE UNIQUE INDEX IF NOT EXISTS dashboard_triage_active_hold
    ON dashboard_triage_holds(task_id) WHERE ended_by IS NULL;
CREATE TABLE IF NOT EXISTS dashboard_triage_admin_decisions (
    decision_id TEXT PRIMARY KEY,
    document_digest TEXT NOT NULL,
    hold_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS dashboard_triage_pending_reclaims (
    task_id TEXT PRIMARY KEY,
    run_id INTEGER,
    worker_pid INTEGER,
    previous_claim TEXT,
    worker_started_at INTEGER
);
CREATE TABLE IF NOT EXISTS dashboard_triage_release_permits (
    task_id TEXT PRIMARY KEY,
    board_instance TEXT NOT NULL,
    hold_id TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    landing_status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS dashboard_triage_release_receipts (
    operation_id TEXT PRIMARY KEY,
    operation_kind TEXT NOT NULL DEFAULT 'dashboard_triage_release_v1'
        CHECK (operation_kind = 'dashboard_triage_release_v1'),
    board_instance TEXT NOT NULL,
    task_id TEXT NOT NULL,
    hold_id TEXT NOT NULL,
    expected_generation INTEGER NOT NULL,
    resolver_provider TEXT NOT NULL,
    resolver_issuer TEXT NOT NULL,
    resolver_org_id TEXT NOT NULL,
    resolver_user_id TEXT NOT NULL,
    decision TEXT NOT NULL CHECK (decision IN ('committed', 'refused')),
    landing_status TEXT,
    event_id INTEGER,
    refusal TEXT,
    decision_token TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS dashboard_triage_release_readiness (
    operation_id TEXT PRIMARY KEY,
    state TEXT NOT NULL CHECK (state IN ('confirmed', 'warning', 'unverified'))
);
CREATE TABLE IF NOT EXISTS dashboard_triage_release_ack (
    operation_id TEXT PRIMARY KEY
);
"""

_HOLD_FIELDS = (
    "status", "id", "title", "body", "assignee", "block_kind", "block_recurrences",
    "block_identity", "block_identity_state", "claim_lock", "claim_expires",
    "worker_pid", "worker_started_at", "current_run_id", "dispatch_admission_id",
)
_NON_STATUS_CHANGED = " OR ".join(f"NEW.{column} IS NOT OLD.{column}" for column in _HOLD_FIELDS[1:])

SCHEMA += f"""
CREATE TRIGGER IF NOT EXISTS dashboard_triage_hold_task_update
BEFORE UPDATE ON tasks
WHEN ({_NON_STATUS_CHANGED} OR NEW.status IS NOT OLD.status)
  AND EXISTS (
    SELECT 1 FROM dashboard_triage_holds AS hold
    WHERE hold.task_id = OLD.id AND hold.ended_by IS NULL
      AND NOT (
        NOT ({_NON_STATUS_CHANGED}) AND OLD.status = 'triage' AND EXISTS (
          SELECT 1 FROM dashboard_triage_release_permits AS permit
          WHERE permit.task_id = OLD.id AND permit.hold_id = hold.hold_id
            AND permit.board_instance = hold.board_instance AND permit.landing_status = NEW.status
        )
      )
  )
BEGIN SELECT RAISE(ABORT, 'dashboard_triage_hold_active'); END;
CREATE TRIGGER IF NOT EXISTS dashboard_triage_hold_task_insert
BEFORE INSERT ON tasks
WHEN EXISTS (SELECT 1 FROM dashboard_triage_holds WHERE task_id = NEW.id AND ended_by IS NULL)
BEGIN SELECT RAISE(ABORT, 'dashboard_triage_hold_active'); END;
CREATE TRIGGER IF NOT EXISTS dashboard_triage_hold_task_delete
BEFORE DELETE ON tasks
WHEN EXISTS (SELECT 1 FROM dashboard_triage_holds WHERE task_id = OLD.id AND ended_by IS NULL)
BEGIN SELECT RAISE(ABORT, 'dashboard_triage_hold_active'); END;
CREATE TRIGGER IF NOT EXISTS dashboard_triage_unacknowledged_task_delete
BEFORE DELETE ON tasks
WHEN EXISTS (
    SELECT 1 FROM dashboard_triage_release_receipts AS receipt
    WHERE receipt.task_id = OLD.id
      AND NOT EXISTS (SELECT 1 FROM dashboard_triage_release_ack AS ack
                      WHERE ack.operation_id = receipt.operation_id)
)
BEGIN SELECT RAISE(ABORT, 'dashboard_triage_decision_unacknowledged'); END;
CREATE TRIGGER IF NOT EXISTS dashboard_triage_reclaim_claim_fence
BEFORE UPDATE OF status, claim_lock ON tasks
WHEN (NEW.status = 'running' OR NEW.claim_lock IS NOT NULL)
  AND EXISTS (SELECT 1 FROM dashboard_triage_pending_reclaims WHERE task_id = OLD.id)
BEGIN SELECT RAISE(IGNORE); END;
CREATE TRIGGER IF NOT EXISTS dashboard_triage_reclaim_task_delete
BEFORE DELETE ON tasks
WHEN EXISTS (SELECT 1 FROM dashboard_triage_pending_reclaims WHERE task_id = OLD.id)
BEGIN SELECT RAISE(ABORT, 'dashboard_triage_reclaim_pending'); END;
"""


def _fence_graph_changes() -> str:
    statements = []
    for table, endpoints in (("task_links", ("parent_id", "child_id")), ("task_runs", ("task_id",))):
        for operation, rows in (("insert", ("NEW",)), ("delete", ("OLD",)), ("update", ("OLD", "NEW"))):
            ids = ", ".join(f"{row}.{column}" for row in rows for column in endpoints)
            statements.append(f"""
                CREATE TRIGGER IF NOT EXISTS dashboard_triage_hold_{table}_{operation}
                BEFORE {operation.upper()} ON {table}
                WHEN EXISTS (
                    SELECT 1 FROM dashboard_triage_holds
                    WHERE ended_by IS NULL AND task_id IN ({ids})
                )
                BEGIN SELECT RAISE(ABORT, 'dashboard_triage_hold_active'); END;
            """)
    return "\n".join(statements)


SCHEMA += _fence_graph_changes()
for _table in (
    "dashboard_triage_admin_decisions", "dashboard_triage_release_receipts",
    "dashboard_triage_release_readiness", "dashboard_triage_release_ack",
):
    for _verb in ("UPDATE", "DELETE"):
        SCHEMA += f"""
        CREATE TRIGGER IF NOT EXISTS {_table}_immutable_{_verb.lower()}
        BEFORE {_verb} ON {_table}
        BEGIN SELECT RAISE(ABORT, 'immutable_dashboard_triage_decision'); END;
        """



@dataclass(frozen=True)
class AdminConfig:
    database: Path
    board_instance: str
    admin_uid: int
    agent_uids: tuple[int, ...]
    policy_key: Ed25519PublicKey
    enrollment_enabled: bool = True


@dataclass(frozen=True)
class Resolver:
    provider: str
    issuer: str
    org_id: str
    user_id: str

    def values(self) -> tuple[str, str, str, str]:
        return self.provider, self.issuer, self.org_id, self.user_id


@dataclass(frozen=True)
class Decision:
    board: str
    board_instance: str
    task: str
    generation: int
    planning_wait: str
    resolver: Resolver
    decision_id: str
    expires_at: int
    hold_id: str | None


def effective_uid() -> int:
    if os.name != "posix":
        raise PermissionError("Dashboard hold administration requires POSIX")
    return os.geteuid()  # windows-footgun: ok — guarded by the POSIX check above


def _closed_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def parse_object(raw: bytes) -> dict:
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=_closed_object)
    if not isinstance(data, dict):
        raise ValueError("expected a JSON object")
    return data


def _identifier(value) -> str:
    if not isinstance(value, str) or not value or value.strip() != value:
        raise ValueError("expected a nonempty identifier")
    return value


def canonical_board(board: str) -> str:
    from hermes_cli import kanban_db as kb

    if board != kb._require_slug(board):
        raise ValueError("Dashboard release requires a canonical board slug")
    return board


def canonical_uuid(value) -> str:
    value = _identifier(value)
    if str(UUID(value)) != value:
        raise ValueError("expected a canonical UUID")
    return value


def generation(value) -> int:
    if type(value) is not int or not 0 <= value <= 2**63 - 1:
        raise ValueError("expected a nonnegative integer")
    return value


def _config_directory() -> Path:
    system_config = "/private/etc" if sys.platform == "darwin" else "/etc"
    return Path(system_config) / "hermes/kanban-triage-release"


def _trusted_config_bytes(board: str) -> bytes:
    current = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in (*_config_directory().parts[1:], f"{board}.json"):
            last = part == f"{board}.json"
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            descriptor = os.open(part, flags if last else flags | os.O_DIRECTORY, dir_fd=current)
            os.close(current)
            current = descriptor
            metadata = os.fstat(current)
            if metadata.st_uid != 0 or metadata.st_mode & 0o022:
                raise PermissionError("Dashboard hold configuration requires root-owned protected paths")
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > 16384:
            raise PermissionError("Dashboard hold configuration must be a small regular file")
        config_fd = os.dup(current)
        with os.fdopen(config_fd, "rb") as stream:
            return stream.read(16385)
    finally:
        os.close(current)


def load_admin_config(board: str) -> AdminConfig:
    try:
        data = parse_object(_trusted_config_bytes(board))
    except FileNotFoundError as exc:
        raise PermissionError("Dashboard hold administration is disabled") from exc
    required = {"database", "board_instance", "admin_uid", "agent_uids", "policy_key", "enrollment_enabled"}
    if data.keys() != required or type(data["enrollment_enabled"]) is not bool:
        raise ValueError("invalid Dashboard hold configuration")
    if not isinstance(data["agent_uids"], list) or not data["agent_uids"]:
        raise ValueError("configure the agent OS UIDs before enabling Dashboard holds")
    database = Path(_identifier(data["database"]))
    if not database.is_absolute():
        raise ValueError("Dashboard hold configuration requires a canonical database path")
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    return AdminConfig(
        database, canonical_uuid(data["board_instance"]), generation(data["admin_uid"]),
        tuple(map(generation, data["agent_uids"])),
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(_identifier(data["policy_key"]))),
        data["enrollment_enabled"],
    )


def optional_admin_config(board: str) -> AdminConfig | None:
    try:
        return load_admin_config(board)
    except PermissionError as exc:
        if isinstance(exc.__cause__, FileNotFoundError):
            return None
        raise


def _signed_decision(raw: bytes, signature: bytes, action: str, config: AdminConfig) -> Decision:
    from cryptography.exceptions import InvalidSignature

    try:
        config.policy_key.verify(signature, raw)
    except InvalidSignature as exc:
        raise PermissionError("Dashboard hold decision signature is invalid") from exc
    data = parse_object(raw)
    keys = {
        "version", "action", "board", "board_instance", "task", "expected_action_generation",
        "planning_wait", "resolver", "decision_id", "expires_at",
    }
    if action == "cancel":
        keys.add("hold_id")
    if data.keys() != keys or type(data["version"]) is not int or data["version"] != 1 or data["action"] != action:
        raise ValueError("invalid signed Dashboard hold decision")
    resolver = data["resolver"]
    if not isinstance(resolver, dict) or resolver.keys() != {"provider", "issuer", "org_id", "user_id"}:
        raise ValueError("invalid signed Dashboard resolver")
    return Decision(
        _identifier(data["board"]), canonical_uuid(data["board_instance"]), _identifier(data["task"]),
        generation(data["expected_action_generation"]), _identifier(data["planning_wait"]),
        Resolver(**{field: value if field == "org_id" and value == "" else _identifier(value)
                    for field, value in resolver.items()}),
        canonical_uuid(data["decision_id"]), generation(data["expires_at"]),
        canonical_uuid(data["hold_id"]) if action == "cancel" else None,
    )


def _board_location(board: str, trusted_database: Path | None) -> tuple[Path, Path]:
    from hermes_cli import kanban_db as kb

    if trusted_database is None:
        root = kb.boards_root().resolve()
        expected = (kb.kanban_home().resolve() / "kanban.db" if board == kb.DEFAULT_BOARD
                    else root / board / "kanban.db")
        if kb.kanban_db_path(board).resolve() != expected:
            raise ReleaseConflict("ambiguous physical Dashboard board")
    else:
        expected = trusted_database
        root = _configured_board_root(board, expected)
    if expected.resolve() != expected:
        raise ReleaseConflict("ambiguous physical Dashboard board")
    if expected.exists() and expected.stat().st_nlink != 1:
        raise ReleaseConflict("ambiguous physical Dashboard database link")
    return root, expected


def _configured_board_root(board: str, database: Path) -> Path:
    if database.name != "kanban.db":
        raise ReleaseConflict("invalid physical Dashboard database")
    if board == "default":
        return database.parent / "kanban" / "boards"
    root = database.parent.parent
    if database.parent.name != board or root.name != "boards" or root.parent.name != "kanban":
        raise ReleaseConflict("invalid physical Dashboard board location")
    return root


@contextmanager
def board_lock(board: str, *, trusted_database: Path | None = None):
    """Serialize protected operations and board removal on the physical root and slug."""
    if os.name != "posix":
        raise PermissionError("Dashboard hold operations require POSIX")
    import fcntl

    root, database = _board_location(board, trusted_database)
    root.mkdir(parents=True, exist_ok=True)
    flags = os.O_NOFOLLOW | os.O_DIRECTORY | os.O_RDONLY
    directory = os.open(root, flags)
    try:
        try:
            os.mkdir(".triage-release-locks", mode=0o755, dir_fd=directory)
        except FileExistsError:
            pass
        lock_dir = os.open(".triage-release-locks", flags, dir_fd=directory)
        try:
            trusted_owners = {0, os.fstat(directory).st_uid}
            info = os.fstat(lock_dir)
            if info.st_uid not in trusted_owners or info.st_mode & 0o022:
                raise ReleaseConflict("unsafe Dashboard board lock directory")
            flags = os.O_NOFOLLOW | os.O_RDONLY | os.O_NONBLOCK
            try:
                lock = os.open(board, flags, dir_fd=lock_dir)
            except FileNotFoundError:
                lock = os.open(board, flags | os.O_CREAT, mode=0o644, dir_fd=lock_dir)
            try:
                info = os.fstat(lock)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid not in trusted_owners:
                    raise ReleaseConflict("unsafe Dashboard board lock file")
                fcntl.flock(lock, fcntl.LOCK_EX)
                if _board_location(board, trusted_database) != (root, database):
                    raise ReleaseConflict("Dashboard board location changed")
                yield database
            finally:
                os.close(lock)
        finally:
            os.close(lock_dir)
    finally:
        os.close(directory)


def _board_identity(conn: sqlite3.Connection, board: str, instance: str) -> None:
    row = conn.execute(
        "SELECT board, board_scope_id FROM kanban_board_identity WHERE singleton = 1"
    ).fetchone()
    if row is None or tuple(row) != (board, instance):
        raise ReleaseConflict("Dashboard board identity changed")


def _eligible(conn: sqlite3.Connection, task_id: str, planning_wait: str, expected: int) -> bool:
    from hermes_cli import kanban_db as kb

    row = conn.execute(
        """SELECT status, action_generation, block_identity_state, block_identity,
                  claim_lock, claim_expires, worker_pid, current_run_id, block_kind
           FROM tasks WHERE id = ?""",
        (task_id,),
    ).fetchone()
    if row is None or tuple(row[:4]) != ("triage", expected, "known", planning_wait):
        return False
    if any(value is not None for value in row[4:8]) or row["block_kind"] not in {None, "needs_input"}:
        return False
    live_run = conn.execute(
        "SELECT 1 FROM task_runs WHERE task_id = ? AND ended_at IS NULL LIMIT 1", (task_id,)
    ).fetchone()
    return live_run is None and kb._resume_status_from_events(conn, task_id) != "review"


def _apply_decision(conn: sqlite3.Connection, decision: Decision, digest: str, *, enabled: bool) -> str:
    _board_identity(conn, decision.board, decision.board_instance)
    prior = conn.execute(
        "SELECT document_digest, hold_id FROM dashboard_triage_admin_decisions WHERE decision_id = ?",
        (decision.decision_id,),
    ).fetchone()
    if prior is not None:
        if prior["document_digest"] != digest:
            raise ReleaseConflict("Dashboard hold decision identifier is already in use")
        return prior["hold_id"]
    if decision.expires_at <= time.time():
        raise ReleaseConflict("Dashboard hold decision expired")
    if decision.hold_id is None:
        if not enabled or not _eligible(conn, decision.task, decision.planning_wait, decision.generation):
            raise ReleaseConflict("Dashboard hold enrollment is disabled or the task is ineligible")
        hold_id = _enroll(conn, decision)
    else:
        hold_id = _cancel(conn, decision)
    conn.execute(
        "INSERT INTO dashboard_triage_admin_decisions VALUES (?, ?, ?)",
        (decision.decision_id, digest, hold_id),
    )
    return hold_id


def _enroll(conn: sqlite3.Connection, decision: Decision) -> str:
    if conn.execute(
        "SELECT 1 FROM dashboard_triage_holds WHERE task_id = ? AND ended_by IS NULL",
        (decision.task,),
    ).fetchone():
        raise ReleaseConflict("Dashboard hold is already active")
    hold_id = str(uuid4())
    conn.execute(
        """INSERT INTO dashboard_triage_holds (
               hold_id, task_id, board_instance, resolver_provider, resolver_issuer,
               resolver_org_id, resolver_user_id, planning_wait, enrolled_generation, decision_id
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (hold_id, decision.task, decision.board_instance, *decision.resolver.values(),
         decision.planning_wait, decision.generation, decision.decision_id),
    )
    return hold_id


def _cancel(conn: sqlite3.Connection, decision: Decision) -> str:
    result = conn.execute(
        """UPDATE dashboard_triage_holds SET ended_by = 'cancel'
           WHERE hold_id = ? AND task_id = ? AND board_instance = ? AND planning_wait = ?
             AND resolver_provider = ? AND resolver_issuer = ? AND resolver_org_id = ?
             AND resolver_user_id = ? AND ended_by IS NULL
             AND EXISTS (SELECT 1 FROM tasks WHERE id = ? AND status = 'triage'
                         AND action_generation = ?)""",
        (decision.hold_id, decision.task, decision.board_instance, decision.planning_wait,
         *decision.resolver.values(), decision.task, decision.generation),
    )
    if result.rowcount != 1:
        raise ReleaseConflict("Dashboard hold is no longer eligible for that cancellation")
    return decision.hold_id


def assert_board_removable(database: Path, board: str) -> None:
    """Check the physical board under its removal lock before any filesystem effect."""
    config = optional_admin_config(board) if os.name == "posix" else None
    if config is not None and config.database == database and config.enrollment_enabled:
        raise ReleaseConflict("Disable Dashboard hold enrollment before removing this board")
    if not database.exists():
        return  # Metadata-only board.
    try:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as reader:
            tables = {row[0] for row in reader.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            if "kanban_board_identity" in tables:
                expected = config.board_instance if config is not None and config.database == database else None
                _read_board_instance(reader, board, expected)
            if "dashboard_triage_holds" in tables and reader.execute(
                "SELECT 1 FROM dashboard_triage_holds WHERE ended_by IS NULL LIMIT 1",
            ).fetchone():
                raise ReleaseConflict("Cancel or release active Dashboard holds before removing this board")
            if "dashboard_triage_release_receipts" in tables and reader.execute(
                """SELECT 1 FROM dashboard_triage_release_receipts AS receipt
                   WHERE NOT EXISTS (SELECT 1 FROM dashboard_triage_release_ack AS ack
                                     WHERE ack.operation_id = receipt.operation_id)
                   LIMIT 1""",
            ).fetchone():
                raise ReleaseConflict("Acknowledge pending Dashboard release decisions before removing this board")
    except sqlite3.Error as exc:
        raise ReleaseConflict("Could not read Dashboard hold state before removing this board") from exc


def administer_hold(args) -> int:
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import _protected_connection

    board = kb._require_slug(args.board)
    if args.board != board or args.hold_action is None:
        raise ValueError("specify an explicit board and enroll or cancel")
    uid = effective_uid()
    config = load_admin_config(board)
    if uid != config.admin_uid or uid in config.agent_uids:
        raise PermissionError("Dashboard hold administration requires a separate configured OS administrator")
    with Path(args.decision).open("rb") as stream:
        raw = stream.read(65537)
    with Path(args.signature).open("rb") as stream:
        signature = stream.read(65)
    if len(raw) > 65536 or len(signature) != 64:
        raise ValueError("invalid Dashboard hold decision or signature length")
    decision = _signed_decision(raw, signature, args.hold_action, config)
    if (decision.board, decision.board_instance) != (board, config.board_instance):
        raise PermissionError("signed Dashboard decision targets a different board installation")
    with board_lock(board, trusted_database=config.database) as database:
        current = load_admin_config(board)
        if (uid != current.admin_uid or uid in current.agent_uids or database != current.database
                or current.board_instance != config.board_instance or not database.is_file()):
            raise ReleaseConflict("Dashboard board does not match its trusted configuration")
        _signed_decision(raw, signature, args.hold_action, current)
        _open_locked_board(database, board, config.board_instance)
        with _protected_connection(database, operation="dashboard_triage_admin") as conn:
            conn.execute("BEGIN IMMEDIATE")
            hold = _apply_decision(
                conn, decision, hashlib.sha256(raw).hexdigest(), enabled=current.enrollment_enabled,
            )
            conn.commit()
    print(hold)
    return 0

@dataclass(frozen=True)
class ReleaseRequest:
    task_id: str
    operation_id: str
    hold_id: str
    expected_generation: int


def _open_locked_board(database: Path, board: str, expected_instance: str | None) -> str:
    if not database.is_file():
        raise ReleaseConflict("Dashboard board is unavailable")
    if board != "default":
        metadata = database.with_name("board.json")
        if metadata.exists() and parse_object(metadata.read_bytes()).get("archived"):
            raise ReleaseConflict("Dashboard board is unavailable")
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as reader:
        return _read_board_instance(reader, board, expected_instance)


def _read_board_instance(conn: sqlite3.Connection, board: str, expected: str | None) -> str:
    row = conn.execute("SELECT board, board_scope_id FROM kanban_board_identity WHERE singleton = 1").fetchone()
    if row is None or row[0] != board or (expected is not None and row[1] != expected):
        raise ReleaseConflict("Dashboard board identity changed")
    try:
        return canonical_uuid(row[1])
    except ValueError as exc:
        raise ReleaseConflict("Dashboard board identity is invalid") from exc


_HOLD_RESOLVER = ("resolver_provider", "resolver_issuer", "resolver_org_id", "resolver_user_id")


def _same_resolver(row: sqlite3.Row, resolver: Resolver) -> bool:
    return tuple(row[field] for field in _HOLD_RESOLVER) == resolver.values()


def hold_view(board: str, expected_instance: str | None, task_id: str, resolver: Resolver) -> dict:
    from hermes_cli.kanban_db_connect import _protected_connection

    with board_lock(board) as database:
        instance = _open_locked_board(database, board, expected_instance)
        with _protected_connection(database, operation="dashboard_triage_read") as conn:
            _board_identity(conn, board, instance)
            row = conn.execute(
                """SELECT h.*, t.action_generation FROM dashboard_triage_holds AS h
                   JOIN tasks AS t ON t.id = h.task_id
                   WHERE h.task_id = ? AND h.ended_by IS NULL""",
                (task_id,),
            ).fetchone()
        response = {"board_instance": instance, "covered": row is not None}
        if row is not None and _same_resolver(row, resolver):
            config = optional_admin_config(board)
            if config is not None and config.enrollment_enabled and (config.database, config.board_instance) == (database, instance):
                response.update(hold_id=row["hold_id"], action_generation=row["action_generation"])
        return response


def _receipt(conn: sqlite3.Connection, operation_id: str):
    return conn.execute(
        """SELECT decision.*, readiness.state AS readiness_state
           FROM dashboard_triage_release_receipts AS decision
           LEFT JOIN dashboard_triage_release_readiness AS readiness USING (operation_id)
           WHERE decision.operation_id = ?""",
        (operation_id,),
    ).fetchone()


def _result(row: sqlite3.Row | None) -> dict:
    if row is None:
        return {"decision": "unknown"}
    result = {"decision": row["decision"], "operation_id": row["operation_id"],
              "decision_token": row["decision_token"]}
    if row["decision"] == "refused":
        result["reason"] = row["refusal"]
    else:
        result.update(landing_status=row["landing_status"], event_id=row["event_id"],
                      readiness=row["readiness_state"] or "unverified")
        if row["readiness_state"] == "warning":
            result["readiness_reason"] = "recompute_failed"
    return result


def _record_release(conn, board, instance, request, resolver, *, enabled):
    from hermes_cli.kanban_db_claim import _parents_satisfied

    _board_identity(conn, board, instance)
    prior = _receipt(conn, request.operation_id)
    if prior is not None:
        if ((prior["task_id"], prior["hold_id"], prior["expected_generation"])
                != (request.task_id, request.hold_id, request.expected_generation)
                or not _same_resolver(prior, resolver)):
            raise ReleaseConflict("Dashboard release operation identifier conflict")
        return False, _result(prior)
    hold = conn.execute(
        "SELECT * FROM dashboard_triage_holds WHERE hold_id = ? AND task_id = ? AND board_instance = ?",
        (request.hold_id, request.task_id, instance),
    ).fetchone()
    if hold is None or not _same_resolver(hold, resolver):
        raise PermissionError("Dashboard release is unavailable to this resolver")
    if conn.execute("SELECT 1 FROM tasks WHERE id = ?", (request.task_id,)).fetchone() is None:
        raise ReleaseConflict("Dashboard release task no longer exists")
    eligible = enabled and hold["ended_by"] is None and _eligible(
        conn, request.task_id, hold["planning_wait"], request.expected_generation,
    )
    landing = None
    event_id = None
    if eligible:
        landing = "ready" if _parents_satisfied(conn, request.task_id) else "todo"
        event_id = _apply_release(conn, instance, request, landing)
    conn.execute(
        """INSERT INTO dashboard_triage_release_receipts
           (operation_id, board_instance, task_id, hold_id, expected_generation,
            resolver_provider, resolver_issuer, resolver_org_id, resolver_user_id,
            decision, landing_status, event_id, refusal, decision_token)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (request.operation_id, instance, request.task_id, request.hold_id, request.expected_generation,
         *resolver.values(), "committed" if eligible else "refused", landing, event_id,
         None if eligible else "hold_ineligible", str(uuid4())),
    )
    return eligible, _result(_receipt(conn, request.operation_id))


def _apply_release(conn, instance, request, landing):
    conn.execute(
        "INSERT INTO dashboard_triage_release_permits VALUES (?, ?, ?, ?, ?)",
        (request.task_id, instance, request.hold_id, request.operation_id, landing),
    )
    conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (landing, request.task_id))
    conn.execute("DELETE FROM dashboard_triage_release_permits WHERE task_id = ?", (request.task_id,))
    conn.execute("UPDATE dashboard_triage_holds SET ended_by = 'release' WHERE hold_id = ?", (request.hold_id,))
    event_id = conn.execute(
        "INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?, ?, ?, ?)",
        (request.task_id, "dashboard_triage_released", json.dumps({
            "hold_id": request.hold_id, "operation_id": request.operation_id,
            "landing_status": landing,
        }), int(time.time())),
    ).lastrowid
    if landing == "ready":
        from hermes_cli import kanban_db as kb

        # The dispatcher derives its Ready generation from the existing status event vocabulary.
        kb._append_event(conn, request.task_id, "status", {
            "status": landing, "requested_status": landing, "release_event_id": event_id,
        })
    return event_id


def _record_readiness(database: Path, board: str, instance: str, operation_id: str) -> str:
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import _protected_connection, connect_closing

    readiness = "confirmed"
    try:
        with connect_closing(database, board=board) as conn:
            _board_identity(conn, board, instance)
            kb.recompute_ready(conn)
    except Exception:
        logger.exception("Readiness recomputation failed after Dashboard Triage release")
        readiness = "warning"
    with _protected_connection(database, operation="dashboard_triage_readiness") as conn:
        conn.execute("BEGIN IMMEDIATE")
        _board_identity(conn, board, instance)
        conn.execute("INSERT INTO dashboard_triage_release_readiness VALUES (?, ?)",
                     (operation_id, readiness))
        conn.commit()
    return readiness


def release_hold(board: str, instance: str, request: ReleaseRequest, resolver: Resolver) -> dict:
    from hermes_cli.kanban_db_connect import _protected_connection

    with board_lock(board) as database:
        _open_locked_board(database, board, instance)
        config = optional_admin_config(board)
        enabled = config is not None and config.enrollment_enabled and (
            config.database, config.board_instance
        ) == (database, instance)
        with _protected_connection(database, operation="dashboard_triage_release_v1") as conn:
            conn.execute("BEGIN IMMEDIATE")
            applied, result = _record_release(conn, board, instance, request, resolver, enabled=enabled)
            try:
                conn.commit()
            except sqlite3.Error:
                logger.exception("Could not confirm the Dashboard Triage release commit")
                return {"decision": "unknown", "operation_id": request.operation_id}
        if applied:
            try:
                result["readiness"] = _record_readiness(database, board, instance, request.operation_id)
            except (sqlite3.Error, OSError, ReleaseConflict):
                logger.exception("Could not persist readiness for Dashboard Triage release")
            if result["readiness"] == "warning":
                result["readiness_reason"] = "recompute_failed"
        return result


def recover_release(board: str, instance: str, task_id: str, operation_id: str, resolver: Resolver,
                    *, decision_token: str | None = None) -> dict:
    from hermes_cli.kanban_db_connect import _protected_connection

    acknowledge = decision_token is not None
    operation = "dashboard_triage_ack" if acknowledge else "dashboard_triage_read"
    with board_lock(board) as database:
        _open_locked_board(database, board, instance)
        with _protected_connection(database, operation=operation) as conn:
            if acknowledge:
                conn.execute("BEGIN IMMEDIATE")
            _board_identity(conn, board, instance)
            row = _receipt(conn, operation_id)
            if row is not None and (row["task_id"] != task_id or not _same_resolver(row, resolver)):
                raise PermissionError("Dashboard release receipt is unavailable to this resolver")
            if acknowledge:
                if row is None or row["decision_token"] != decision_token:
                    raise PermissionError("Dashboard release acknowledgment requires the terminal decision token")
                if row["decision"] == "committed" and row["readiness_state"] is None:
                    conn.execute("INSERT INTO dashboard_triage_release_readiness VALUES (?, 'unverified')",
                                 (operation_id,))
                conn.execute("INSERT OR IGNORE INTO dashboard_triage_release_ack VALUES (?)", (operation_id,))
                conn.commit()
            return _result(row)
