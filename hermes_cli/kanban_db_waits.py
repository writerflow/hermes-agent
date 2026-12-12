"""Local prerequisite graph, read on the caller's board transaction."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime

deadline: ContextVar[float | None] = ContextVar("kanban_wait_deadline", default=None)
_TERMINAL = {"done", "archived"}
_PARKS = {"blocked": "blocked", "scheduled": "scheduled",
          "dependency_wait": "todo", "block_loop_detected": "triage"}
_MARKER = re.compile(r"waits_for:", re.IGNORECASE)
_CARD = re.compile(r"t_[a-f0-9]{8,}")
_PERSON = re.compile(r"([a-zA-Z0-9_-]+)/([a-zA-Z0-9_-]+)(?=\s|$)")
_DEADLINE = re.compile(r"(.+?)\s+until\s+(.+)", re.IGNORECASE)
_LIMIT_CARDS = 4096
_LIMIT_EDGES = 16384


class WaitRefused(ValueError):
    def __init__(self, message, envelope=None):
        super().__init__(message)
        self.envelope = envelope or {"version": 1, "error": "invalid"}


@dataclass(frozen=True)
class Wait:
    required: tuple[str, ...] = ()
    alternatives: tuple[str, ...] = ()
    person: tuple[str, str] | None = None
    error: str | None = None


def _future(value, now):
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.tzinfo is not None and stamp.timestamp() > now
    except (ValueError, OSError, OverflowError):
        return False


def parse_wait(reason: str | None, now: float, *, proposal=False) -> Wait:
    if not reason:
        return Wait()
    first = reason.splitlines()[0].strip()
    if not _MARKER.match(first):
        return Wait()
    clause = first.split(":", 1)[1].split(";", 1)[0].strip()
    if not clause or len(_MARKER.findall(reason)) != 1:
        return Wait(error="ambiguous_wait")
    if person := _PERSON.match(clause):
        return Wait(person=(person[1].lower(), person[2].lower()))
    deadline = _DEADLINE.fullmatch(clause)
    subject = deadline[1].strip() if deadline else clause
    if not re.search(r"\bt_", subject, re.IGNORECASE):
        return Wait()
    parts = re.split(r"\s+or\s+", subject, flags=re.IGNORECASE)
    ids = [s.strip() for s in (parts if len(parts) > 1 else subject.split(","))]
    if not all(_CARD.fullmatch(s) for s in ids):
        return Wait(error="ambiguous_wait")
    if deadline:
        if _future(deadline[2], now):
            return Wait()
        # Expiry ends the declared requirement. It does not wake the card.
        if not proposal and _future(deadline[2], float("-inf")):
            return Wait()
        return Wait(error="invalid_deadline")
    targets = tuple(sorted(set(ids)))
    return Wait(alternatives=targets) if len(parts) > 1 else Wait(required=targets)


def _park(conn, card, phase, now):
    if phase not in _PARKS.values():
        return None, Wait()
    event = conn.execute(
        """SELECT id, kind, payload FROM task_events WHERE task_id=?
           AND kind IN ('blocked','scheduled','dependency_wait','block_loop_detected',
                        'unblocked','promoted','completed','archived','specified','review_reopened')
           ORDER BY id DESC LIMIT 1""", (card,)
    ).fetchone()
    if not event or _PARKS.get(event["kind"]) != phase:
        return None, Wait()
    try:
        payload = json.loads(event["payload"] or "{}")
    except json.JSONDecodeError:
        return None, Wait(error="invalid_history")
    if not isinstance(payload, dict) or not isinstance(payload.get("reason", ""), (str, type(None))):
        return None, Wait(error="invalid_history")
    wait = parse_wait(payload.get("reason"), now)
    if phase == "scheduled" and payload.get("scheduled_until") is not None:
        # A timed wake ends a mandatory dependency, not the operator's question.
        wait = Wait(person=wait.person)
    return event["id"], wait


def _current_wait(conn, card, phase, now):
    return _park(conn, card, phase, now)[1]


def _cycle(graph, root):
    """Iterative DFS keeps the checked card's route to a back edge."""
    active, done = {root}, set()
    stack = [(root, iter(graph.get(root, ())))]
    while stack:
        card, edges = stack[-1]
        child = next(edges, None)
        if child is None:
            stack.pop()
            active.remove(card)
            done.add(card)
        elif child in active:
            return [node for node, _ in stack] + [child]
        elif child not in done:
            active.add(child)
            stack.append((child, iter(graph.get(child, ()))))
    return []


def _solvable(graph, choices, unavailable):
    """A choice needs one independent exit. Propagate proof from leaves."""
    dependents = {}
    needed = {}
    for card, parents in graph.items():
        needed[card] = len(parents) + int(card in choices)
        for other in parents:
            dependents.setdefault(other, []).append((card, False))
        for other in choices.get(card, ()):
            dependents.setdefault(other, []).append((card, True))
    solved = {c for c, n in needed.items() if n == 0 and c not in unavailable}
    queue = deque(solved)
    satisfied = set()
    while queue:
        for card, optional in dependents.get(queue.popleft(), ()):
            if optional:
                if card in satisfied:
                    continue
                satisfied.add(card)
            needed[card] -= 1
            if not needed[card] and card not in unavailable:
                queue.append(card)
                solved.add(card)
    return solved


def _row(conn, card):
    return conn.execute(
        """SELECT status AS phase, assignee AS owner, current_run_id AS run, block_kind AS hold, tenant,
           (SELECT coalesce(max(id),0) FROM task_comments WHERE task_id=tasks.id) AS comment,
           (SELECT coalesce(max(id),0) FROM task_events WHERE task_id=tasks.id) AS event
           FROM tasks WHERE id=?""", (card,)
    ).fetchone()


def _native(conn, card):
    return {r[0] for r in conn.execute(
        "SELECT parent_id FROM task_links WHERE child_id=? LIMIT ?", (card, _LIMIT_EDGES + 1)
    )}


def _snapshot(conn, root, proposed, added, now):
    facts, choices, errors = {}, {}, {}
    queue = deque([root])
    count = 0
    end = deadline.get() or time.monotonic() + 5
    while queue:
        card = queue.popleft()
        if card in facts:
            continue
        if len(facts) >= _LIMIT_CARDS or time.monotonic() >= end:
            raise WaitRefused("Wait graph exceeds the verification budget", {"version": 1, "error": "incomplete"})
        row = _row(conn, card)
        if not row:
            raise WaitRefused("Required card unavailable")
        fact = facts[card] = dict(row)
        if fact["tenant"] is None:
            del fact["tenant"]
        fact["requires"] = []
        if row["phase"] in _TERMINAL:
            continue
        wait = proposed if card == root and proposed is not None else _current_wait(conn, card, row["phase"], now)
        parents = _native(conn, card) | set(wait.required)
        if card == root:
            parents.update(added)
        if wait.error:
            errors[card] = wait.error
        if wait.alternatives:
            choices[card] = wait.alternatives
            fact["alternatives"] = list(wait.alternatives)
        count += len(parents) + len(wait.alternatives)
        if count > _LIMIT_EDGES:
            raise WaitRefused("Too many requirements", {"version": 1, "error": "incomplete"})
        fact["requires"] = sorted(parents)
        queue.extend(fact["requires"])
        queue.extend(wait.alternatives)
    for fact in facts.values():
        fact["requires"] = [p for p in fact["requires"] if facts[p]["phase"] not in _TERMINAL]
    return facts, choices, errors


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def evidence(conn, card, *, proposed=None, added=(), index=None):
    from hermes_cli import kanban_db as kb

    facts, choices, errors = _snapshot(conn, card, proposed, added, time.time())
    graph = {k: f["requires"] for k, f in facts.items()}
    path = _cycle(graph, card)
    edge = path[:2] if path and path[-1] == card and (proposed is not None or added) else None
    reason = None
    if not path and (choices or errors) and card not in _solvable(graph, choices, errors):
        reason = errors.get(card, "unresolved_wait")
    request, warnings = None, []
    if proposed is None and not added:
        request = _request(conn, card, facts[card]["phase"])
        if request:
            index = index if index is not None else _dependents(conn)
            members = index.members(card, request["resolver"])
            if members:
                warnings = [dict(request, dependents=members, action="answer_on_requester")]
    data = dict(board=kb.get_current_board(), card=card, request=request, warnings=warnings)
    token = hashlib.sha256(canonical(dict(data, facts=facts))).hexdigest()
    verdict = "cycle" if path else "unknown" if reason else "clear"
    return dict(data, version=1, token=token, verdict=verdict, reason=reason, path=path, edge=edge)


def check(conn, card, *, park=False, reason=None, added=()):
    wait = parse_wait(reason, time.time(), proposal=True) if park else None
    result = evidence(conn, card, proposed=wait, added=added)
    if result["verdict"] == "cycle":
        edge = result["edge"]
        label = f"edge {edge[0]} -> {edge[1]} closes a cycle" if edge else "reachable cycle"
        raise WaitRefused(f"{label}: {' -> '.join(result['path'])}", result)
    if result["verdict"] == "unknown":
        raise WaitRefused(f"Cannot verify local wait ({result['reason']})", result)


def validate_park(conn, card, reason, author, label, *, deadline=None):
    """After the run/status CAS, before events, hooks or leaving the write transaction."""
    from hermes_cli import kanban_db as kb

    if deadline is not None and deadline <= time.time():
        raise WaitRefused("The wait deadline has passed")
    check(conn, card, park=True, reason=None if deadline is not None else reason)
    if author and reason:
        kb.add_comment(conn, card, author, f"{label}: {reason}")


def _request(conn, card, phase):
    if phase in _TERMINAL:
        return None
    latest = conn.execute(
        """SELECT kind, payload FROM task_events WHERE task_id=?
           AND kind IN ('blocked','scheduled','dependency_wait','block_loop_detected',
                        'wait_carried','wait_resolved','completed','archived') ORDER BY id DESC LIMIT 1""",
        (card,),
    ).fetchone()
    if latest and latest["kind"] == "wait_carried":
        carried = json.loads(latest["payload"])
        return {key: carried[key] for key in ("park", "topic", "resolver")}
    if latest and latest["kind"] == "wait_resolved":
        return None
    park, wait = _park(conn, card, phase, time.time())
    if park and wait.person:
        resolver, topic = wait.person
        return dict(park=park, resolver=resolver, topic=topic)
    return None


@dataclass
class _Index:
    owners: dict
    children: dict

    def members(self, root, resolver):
        seen = {root}
        todo = [root]
        while todo:
            for child in self.children.get(todo.pop(), ()):
                if child not in seen:
                    seen.add(child)
                    todo.append(child)
        return sorted(c for c in seen - {root} if self.owners[c] == resolver)


def _dependents(conn):
    """Build the reverse mandatory graph once per operator listing."""
    rows = conn.execute(
        "SELECT id, assignee, status FROM tasks WHERE status NOT IN ('done','archived') LIMIT ?",
        (_LIMIT_CARDS + 1,),
    ).fetchall()
    if len(rows) > _LIMIT_CARDS:
        raise WaitRefused("Decision coverage incomplete", {"version": 1, "error": "incomplete"})
    owners = {r["id"]: r["assignee"] for r in rows}
    children = {}
    now = time.time()
    count = 0
    for row in rows:
        card = row["id"]
        wait = _current_wait(conn, card, row["status"], now)
        for parent in (_native(conn, card) | set(wait.required)) & owners.keys():
            count += 1
            if count > _LIMIT_EDGES:
                raise WaitRefused("Decision coverage incomplete", {"version": 1, "error": "incomplete"})
            children.setdefault(parent, set()).add(card)
    return _Index(owners, children)


def decisions(conn):
    index = _dependents(conn)
    results = []
    for card in sorted(index.owners):
        if _request(conn, card, _row(conn, card)["phase"]):
            observation = evidence(conn, card, index=index)
            if observation["warnings"]:
                results.append(observation)
    return results


def link_parents(conn, child, parents):
    from hermes_cli import kanban_db as kb

    if parents:
        check(conn, child, added=parents)
    for parent in parents:
        kb._link(conn, parent, child)


def unblock_locked(conn, task_id, now) -> bool:
    from hermes_cli import kanban_db as kb

    resume_status = (
        kb._resume_status_from_events(conn, task_id)
        if kb._task_status(conn, task_id) == "blocked"
        else "ready"
    )
    kb._reclaim_dangling_run(
        conn, task_id, statuses=("blocked", "scheduled"), now=now,
        note="invariant recovery on unblock",
    )
    # Re-gate on parent completion before restoring the source phase.
    landing_status = kb._landing_status_after_parents(conn, task_id)
    new_status = (
        "review"
        if landing_status == "ready" and resume_status == "review"
        else landing_status
    )
    # ``block_kind``/``block_recurrences`` deliberately survive the unblock:
    # resetting them is the amnesia that let cron-unblock <-> re-block loop
    # unbounded; only complete_task clears them. ``consecutive_failures``
    # (the dispatcher's spawn/crash counter) IS reset — a deliberate unblock
    # is a fresh start for the retry budget.
    cur = conn.execute(
        "UPDATE tasks SET status = ?, current_run_id = NULL, scheduled_until = NULL, "
        "consecutive_failures = 0, last_failure_error = NULL "
        "WHERE id = ? AND status IN ('blocked', 'scheduled')", (new_status, task_id),
    )
    if cur.rowcount != 1:
        return False
    kb._append_event(
        conn, task_id, "unblocked",
        (
            {"status": new_status, "resume_status": resume_status}
            if new_status != "ready" or resume_status != "ready"
            else None
        ),
    )
    return True


def park_and_assign(conn, card, owner, status, reason):
    """Apply a combined assignment and park, publishing hooks after commit."""
    from hermes_cli import kanban_db as kb

    blocked = None
    with writer(conn):
        if not kb._assign_locked(conn, card, kb._canonical_assignee(owner)):
            raise WaitRefused("Task unavailable")
        if status == "blocked":
            blocked = kb._block_locked(conn, card, reason, None, None, None)
            ok = bool(blocked)
        elif status == "scheduled":
            ok = schedule_locked(conn, card, reason, None, None)
        else:
            raise WaitRefused("Invalid park status")
        if not ok:
            raise WaitRefused("Task cannot be parked from this phase")
    kb.notify_task_updated(conn, card, ("assignee",))
    if blocked and blocked[0]:
        kb._fire_task_hook("kanban_task_blocked", blocked[0], card, blocked[1], reason=reason)


@contextmanager
def writer(conn, *, allow_nested=False):
    """Bound contention without changing timeouts of unrelated board operations."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc

    original = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    scope = deadline.set(deadline.get() or time.monotonic() + 5)
    try:
        with kb.write_txn(conn, allow_nested=allow_nested):
            yield
    except sqlite3.OperationalError as exc:
        if kbc._is_busy_error(exc):
            raise WaitRefused("Board busy", {"version": 1, "error": "busy"}) from exc
        raise
    finally:
        deadline.reset(scope)
        conn.execute(f"PRAGMA busy_timeout={original}")


def schedule_locked(conn, task_id, reason, comment_author, expected_run_id) -> bool:
    from hermes_cli import kanban_db as kb

    params: list = [task_id]
    sql = """
        UPDATE tasks
           SET status       = 'scheduled',
               claim_lock   = NULL,
               claim_expires= NULL,
               worker_pid   = NULL
         WHERE id = ?
           AND status IN ('todo', 'ready', 'running', 'blocked')
    """
    if expected_run_id is not None:
        sql += " AND current_run_id = ?"
        params.append(int(expected_run_id))
    if conn.execute(sql, params).rowcount != 1:
        return False
    validate_park(conn, task_id, reason, comment_author, "SCHEDULED")
    run_id = kb._end_or_synthesize_run(
        conn, task_id, outcome="scheduled", status="scheduled", summary=reason, synthesize=bool(reason),
    )
    kb._append_event(conn, task_id, "scheduled", {"reason": reason}, run_id=run_id)
    return True
