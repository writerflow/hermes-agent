"""``hermes kanban set-priority``: argument validation, output and exit codes (WRI-2670).

Contract WRI-2660 R3 section 3. Everything that can be rejected without touching the database is
rejected in :func:`prepare_set_priority`, which ``kanban_command`` calls before ``init_db``:
exit 2, no JSON, database never opened. After that the exit code is a function of what is known:

* 0: ``applied`` or ``noop``, with the JSON object on stdout.
* 1 with JSON: known NOT applied (``conflict``, ``guard_refused``, ``not_found``,
  ``board_mismatch``, ``op_id_reused``, ``not_applied``).
* 6: unknown. The COMMIT phase failed, the board file changed under the commit, or the result
  could not be written. Nothing after a COMMIT attempt may reach exit 1.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import unicodedata
from typing import Any, Optional

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_priority as pri

RESULT_SCHEMA = "hermes.kanban.set_priority/1"
EXIT_UNKNOWN = 6
MAX_AUTHORITY_BYTES = 4 * 1024 * 1024
_INT32 = (-(2**31), 2**31 - 1)
_SCOPE_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_OP_ID_RE = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_UINT_RE = re.compile(r"[0-9]{1,20}")
_INT_RE = re.compile(r"-?[0-9]+")

_CARD_KEYS = {"id", "title", "body", "status", "priority", "assignee"}
_ANCESTOR_KEYS = {"id", "title", "body", "status", "priority"}
_CHILD_KEYS = {"id", "status"}


class UsageError(Exception):
    """Invalid input: exit 2 before the database is opened."""


# --------------------------------------------------------------------------------------------
# Validation (no database access)
# --------------------------------------------------------------------------------------------


def _int32(name: str, text: str) -> int:
    if not isinstance(text, str) or not _INT_RE.fullmatch(text):
        raise UsageError(f"{name} must be an integer")
    value = int(text)
    if not _INT32[0] <= value <= _INT32[1]:
        raise UsageError(f"{name} must fit a signed 32-bit integer")
    return value


def _author(text: str) -> str:
    if not 1 <= len(text) <= 64 or any(unicodedata.category(ch) == "Cc" for ch in text):
        raise UsageError("--author must be 1-64 characters with no control characters")
    return text


def _board_expect(args: argparse.Namespace) -> pri.BoardExpect:
    scope = args.expect_board_scope
    if not _SCOPE_RE.fullmatch(scope or ""):
        raise UsageError("--expect-board-scope must be a UUID")
    path = args.expect_board_path
    if not path or "\x00" in path or not os.path.isabs(path) or len(os.fsencode(path)) > 4096:
        raise UsageError("--expect-board-path must be an absolute path of at most 4096 bytes")
    for flag, value in (("--expect-board-dev", args.expect_board_dev),
                        ("--expect-board-ino", args.expect_board_ino)):
        if not _UINT_RE.fullmatch(value or ""):
            raise UsageError(f"{flag} must be an unsigned decimal of at most 20 digits")
    return pri.BoardExpect(scope, path, int(args.expect_board_dev), int(args.expect_board_ino))


def _reject_duplicate_keys(pairs: list) -> dict:
    out: dict = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate key {key!r}")
        out[key] = value
    return out


def _reject_constant(name: str) -> Any:
    raise ValueError(f"{name} is not valid JSON")


def _read_authority(source: str) -> bytes:
    if source == "-":
        data = sys.stdin.buffer.read(MAX_AUTHORITY_BYTES + 1)
    else:
        try:
            with open(source, "rb") as fh:
                data = fh.read(MAX_AUTHORITY_BYTES + 1)
        except OSError as exc:
            raise UsageError(f"cannot read --expect-authority {source!r}: {exc.strerror}") from exc
    if len(data) > MAX_AUTHORITY_BYTES:
        raise UsageError("--expect-authority is larger than 4 MiB")
    return data


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _check_row(row: Any, keys: set, what: str, *, nullable: tuple[str, ...] = ()) -> None:
    if not isinstance(row, dict) or set(row) != keys:
        raise UsageError(f"--expect-authority {what} must have exactly the keys {sorted(keys)}")
    for key, value in row.items():
        if key == "priority":
            ok = _is_number(value)
        else:
            ok = isinstance(value, str) or (value is None and key in nullable)
        if not ok:
            raise UsageError(f"--expect-authority {what}.{key} has the wrong type")


def _parse_authority(raw: bytes, task_id: str, priority: int, status: Optional[str]) -> dict:
    try:
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_reject_duplicate_keys,
                         parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError) as exc:
        raise UsageError(f"--expect-authority is not valid JSON: {exc}") from exc
    if not isinstance(doc, dict) or set(doc) != {"schema", *pri.SNAPSHOT_KEYS}:
        raise UsageError("--expect-authority has the wrong top-level keys")
    if doc["schema"] != pri.SNAPSHOT_SCHEMA:
        raise UsageError(f"--expect-authority schema must be {pri.SNAPSHOT_SCHEMA}")
    _check_row(doc["card"], _CARD_KEYS, "card", nullable=("body", "assignee"))
    if not isinstance(doc["ancestors"], list) or not isinstance(doc["links"], list) \
            or not isinstance(doc["children"], list):
        raise UsageError("--expect-authority ancestors, links and children must be lists")
    for row in doc["ancestors"]:
        _check_row(row, _ANCESTOR_KEYS, "ancestors[]", nullable=("body",))
    for link in doc["links"]:
        if not (isinstance(link, list) and len(link) == 2 and all(isinstance(x, str) for x in link)):
            raise UsageError("--expect-authority links must be [parent_id, child_id] string pairs")
    for row in doc["children"]:
        _check_row(row, _CHILD_KEYS, "children[]")
    card = doc["card"]
    if card["id"] != task_id or card["priority"] != priority \
            or (status is not None and card["status"] != status):
        raise UsageError("--expect-authority card disagrees with task id, --expect-priority or "
                         "--expect-status")
    return doc


def _build_request(args: argparse.Namespace) -> pri.SetPriorityRequest:
    if not _OP_ID_RE.fullmatch(args.op_id or ""):
        raise UsageError("--op-id must be 1-128 characters of [A-Za-z0-9._:-]")
    author = _author(args.author or "")
    new_priority = _int32("--priority", args.priority)
    expect_priority = _int32("--expect-priority", args.expect_priority)
    status = args.expect_status
    if status is not None and status not in kb.VALID_STATUSES:
        raise UsageError(f"--expect-status must be one of {sorted(kb.VALID_STATUSES)}")
    board = _board_expect(args)
    authority = _parse_authority(_read_authority(args.expect_authority), args.task_id,
                                 expect_priority, status)
    return pri.SetPriorityRequest(args.task_id, new_priority, expect_priority, status,
                                  args.op_id, author, authority, board)


# --------------------------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------------------------


def result_payload(result: pri.SetPriorityResult, req: pri.SetPriorityRequest) -> dict:
    return {
        "schema": RESULT_SCHEMA,
        "outcome": result.outcome,
        "task_id": result.task_id,
        "board_scope_id": req.board.scope,
        "op_id": result.op_id,
        "from": result.from_priority,
        "to": result.to_priority,
        "board_file": result.board_file,
        "current": result.current,
        "authority_diff": list(result.authority_diff),
        "identity_diff": list(result.identity_diff),
        "event_id": result.event_id,
        "replayed": result.replayed,
    }


def _encode_result(payload: dict) -> str:
    return json.dumps(payload, allow_nan=False) + "\n"


def _emit(payload: dict) -> bool:
    """Write exactly one JSON object. False if it could not be written."""
    try:
        text = _encode_result(payload)
        sys.stdout.write(text)
        sys.stdout.flush()
    except Exception as exc:
        print(f"kanban set-priority: could not write the result: {exc}", file=sys.stderr)
        return False
    return True


def _exit_code(outcome: str) -> int:
    return 0 if outcome in ("applied", "noop") else 1


def _not_applied(req: pri.SetPriorityRequest, reason: str) -> pri.SetPriorityResult:
    print(f"kanban set-priority: not applied: {reason}", file=sys.stderr)
    return pri.SetPriorityResult(
        outcome="not_applied", task_id=req.task_id, op_id=req.op_id,
        from_priority=req.expect_priority, to_priority=req.priority,
        board_file=pri._board_file(req.board),
    )


# --------------------------------------------------------------------------------------------
# Entry points
# --------------------------------------------------------------------------------------------


def prepare_set_priority(args: argparse.Namespace) -> Optional[int]:
    """Validate everything that needs no database. ``None`` means continue; an int is the exit
    code (2 for bad input, 1 for the pre-open path mismatch). Stores the request on ``args``."""
    try:
        req = _build_request(args)
    except UsageError as exc:
        print(f"kanban set-priority: {exc}", file=sys.stderr)
        return 2
    resolved = os.path.realpath(kb.kanban_db_path())
    if resolved != req.board.path:  # lstat/readlink only: the database is never opened
        payload = result_payload(
            pri.SetPriorityResult(
                outcome="board_mismatch", task_id=req.task_id, op_id=req.op_id,
                from_priority=req.expect_priority, to_priority=req.priority,
                board_file={"path": resolved, "dev": None, "ino": None},
                identity_diff=("path",),
            ),
            req,
        )
        return 1 if _emit(payload) else EXIT_UNKNOWN
    args._set_priority_request = req
    return None


def cmd_set_priority(args: argparse.Namespace) -> int:
    found: Optional[pri.SetPriorityRequest] = getattr(args, "_set_priority_request", None)
    if found is None:
        early = prepare_set_priority(args)
        if early is not None:
            return early
        found = args._set_priority_request
    req: pri.SetPriorityRequest = found
    try:
        conn = kbc.connect()
    except Exception as exc:
        return _finish(_not_applied(req, f"cannot open the board: {exc}"), req, None)
    try:
        try:
            result = pri.set_priority(conn, req)
        except pri.CommitUnknown as exc:
            print(f"kanban set-priority: outcome unknown, COMMIT phase failed: {exc}",
                  file=sys.stderr)
            return EXIT_UNKNOWN
        except Exception as exc:
            result = _not_applied(req, f"{type(exc).__name__}: {exc}")
        return _finish(result, req, conn, board=getattr(args, "board", None))
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _finish(result: pri.SetPriorityResult, req: pri.SetPriorityRequest,
            conn, *, board: Optional[str] = None) -> int:
    """Everything after the transaction. Never raises, never returns 1 after a write."""
    file_changed = False
    if result.wrote and conn is not None:
        try:
            file_changed = not pri.post_commit_identity_ok(conn, req.board)
        except Exception as exc:
            print(f"kanban set-priority: identity re-check failed: {exc}", file=sys.stderr)
            file_changed = True
        try:
            pri.notify_task_updated(conn, req.task_id, ("priority",), board=board)
        except Exception as exc:
            print(f"kanban set-priority: notify failed: {exc}", file=sys.stderr)
        if file_changed:
            print("kanban set-priority: the board file changed under the commit; outcome unknown",
                  file=sys.stderr)
            return EXIT_UNKNOWN
    try:
        payload = result_payload(result, req)
    except Exception as exc:
        print(f"kanban set-priority: could not build the result: {exc}", file=sys.stderr)
        return EXIT_UNKNOWN
    if not _emit(payload):
        return EXIT_UNKNOWN
    return _exit_code(result.outcome)
