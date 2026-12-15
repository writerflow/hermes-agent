"""Complete one controller-held card against an observed revision and wait token."""

import hashlib
import re
import time
from typing import NoReturn

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_waits as waits
from hermes_cli.kanban_completion.transition import _after_completion, _write_completion_locked


_REVISION_BYTES = 1024 * 1024


class CompletionUncertain(RuntimeError):
    """The caller must reconcile the durable receipt before another attempt."""


def _refuse(code: str) -> NoReturn:
    raise waits.WaitRefused("Guarded completion refused", {"version": 1, "error": code})


def _revision(conn, card, title, body):
    comments = []
    deadline = waits.deadline.get()
    text_bytes = len(title.encode()) + len(body.encode())
    for row in conn.execute(
        """SELECT author, body, created_at FROM task_comments WHERE task_id = ?""", (card,),
    ):
        author, note, created_at = row
        author, note = author or "", note or ""
        if type(created_at) is not int:
            _refuse("incomplete")
        text_bytes += len(author.encode()) + len(note.encode()) + 8
        if text_bytes >= _REVISION_BYTES or (deadline is not None and time.monotonic() >= deadline):
            _refuse("incomplete")
        comments.append((author, note, created_at))
    comments.sort(key=lambda note: (note[2], note[0], note[1]))
    canonical = waits.canonical(dict(title=title, body=body, comments=comments))
    if len(canonical) >= _REVISION_BYTES:
        _refuse("incomplete")
    return hashlib.sha256(canonical).hexdigest()


def _has_ordered_events(conn):
    columns = conn.execute("PRAGMA table_info(task_events)").fetchall()
    primary_key = [(column["name"], column["type"].upper())
                   for column in columns if column["pk"]]
    schema = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'task_events'"
    ).fetchone()
    return primary_key == [("id", "INTEGER")] and bool(
        schema and re.search(r"\bAUTOINCREMENT\b", schema[0], flags=re.IGNORECASE)
    )


def complete(conn, args):
    if not re.fullmatch(r"[0-9a-f]{64}", args.expect) or not re.fullmatch(r"[0-9a-f]{64}", args.revision):
        _refuse("invalid")
    if not re.fullmatch(r"[0-9a-f]{32}", args.attempt) or not args.tenant:
        _refuse("invalid")
    if len(args.summary) > 400 or not re.fullmatch(
        rf"conveyor-finish {args.attempt} [A-Z][A-Z0-9]*-[0-9]+ done", args.summary,
    ):
        _refuse("invalid")

    card = args.task_id
    receipt = dict(version=1, attempt=args.attempt, revision=args.revision, wait_token=args.expect)
    applied = False
    try:
        with waits.writer(conn):
            if not _has_ordered_events(conn):
                _refuse("incomplete")
            task = kb.get_task(conn, card)
            if (not task or task.status != "ready" or task.tenant != args.tenant
                    or task.assignee != "conveyor" or task.claim_lock is not None
                    or task.current_run_id is not None):
                _refuse("stale")
            if task.goal_mode or task.completion_contract not in (None, "", "local-only"):
                _refuse("denied")
            before = waits.evidence(conn, card)
            if args.expect != before["token"] or args.revision != _revision(conn, card, task.title or "", task.body or ""):
                _refuse("stale")
            if before["verdict"] != "clear" or before["request"] is not None or not kb._parents_satisfied(conn, card):
                _refuse("denied")
            applied, run_id = _write_completion_locked(
                conn, card, now=int(time.time()), result=None, handoff_summary=args.summary,
                summary=args.summary, metadata=None, verified_cards=[], guarded_receipt=receipt,
            )
            if not applied:
                _refuse("stale")
        _after_completion(conn, card, run_id, summary=args.summary, result=None, verified_cards=[],
                             handoff_summary=args.summary, fire_lifecycle_hook=True)
    except Exception as exc:
        if applied:
            raise CompletionUncertain from exc
        raise
    return dict(version=1, board=before["board"], card=card, guarded_completion=receipt)
