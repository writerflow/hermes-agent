"""Preserve per-card outcomes for bulk parks, including rejected waits."""

import sys
import time

from hermes_cli import kanban_db_waits as waits


def apply_parks(conn, ids, as_json, park, success, failure):
    if as_json and len(ids) != 1:
        raise ValueError("--json requires a single task")
    failed = False
    for card in ids:
        output = []
        capture = waits.park_reply.set((card, output) if as_json else None)
        try:
            if not park(card):
                raise waits.WaitRefused(failure(card))
        except waits.WaitRefused as exc:
            if as_json:
                print(waits.canonical(exc.envelope).decode())
            else:
                print(str(exc), file=sys.stderr)
            failed = True
        else:
            if as_json:
                print(output[0])
            else:
                print(success(card))
        finally:
            waits.park_reply.reset(capture)
    return int(failed)


def _operator():
    import os
    from hermes_cli import kanban, kanban_db as kb

    owner = kb.read_board_metadata(kb.get_current_board()).get("wait_operator")
    return bool(owner and not os.environ.get("HERMES_KANBAN_TASK") and owner == kanban._profile_author())


def observe(conn, card=None):
    conn.execute("BEGIN")
    try:
        if card is not None:
            return waits.evidence(conn, card)
        if not _operator():
            raise waits.WaitRefused("An operator is required", {"version": 1, "error": "denied"})
        return waits.decisions(conn)
    finally:
        conn.rollback()


def wait_check(args):
    from hermes_cli import kanban_db_connect as kbc

    try:
        if bool(args.task_id) == args.decisions:
            raise waits.WaitRefused("Choose one task or --decisions")
        with kbc.connect_closing() as conn:
            observed = observe(conn, args.task_id)
            if args.task_id:
                observed["capabilities"] = {"guarded_completion": 1}
            result = waits.canonical(observed)
        if len(result) > 1024 * 1024:
            raise waits.WaitRefused("Response too large", {"version": 1, "error": "incomplete"})
        print(result.decode())
        return 0
    except waits.WaitRefused as exc:
        print(waits.canonical(exc.envelope).decode())
        return 1


def display_decisions(conn):
    if not _operator():
        return
    for item in observe(conn):
        for warning in item["warnings"]:
            print(f"Decision for {warning['resolver']}/{warning['topic']} — answer on {item['card']}"
                  f" or nominate an independent resolver. Waiting: {', '.join(warning['dependents'])}")


def privileged():
    import os
    return not os.environ.get("HERMES_KANBAN_TASK")


def _reject(code):
    raise waits.WaitRefused("Move refused", {"version": 1, "error": code})


def _match_park(before, park):
    if not before["request"] or park != before["request"]["park"]:
        _reject("stale")


def _validate_move(args):
    import re

    if args.mode not in ("assign", "release", "hold"):
        _reject("invalid")
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", args.owner):
        _reject("invalid")
    if not args.reason.strip() or len(args.reason) > 512 or not args.reason.isprintable():
        _reject("invalid")


def _move_locked(conn, args, before):
    from hermes_cli import kanban, kanban_db as kb

    _validate_move(args)
    card = args.task_id
    row = conn.execute("SELECT status, claim_lock, current_run_id, assignee FROM tasks WHERE id=?", (card,)).fetchone()
    status = row["status"]
    if row["claim_lock"] is not None or row["current_run_id"] is not None:
        _reject("busy")
    if status not in ("scheduled", "blocked", "todo", "ready"):
        _reject("invalid")
    owner = kb._canonical_assignee(args.owner)
    if args.mode == "hold":
        if owner != kb.read_board_metadata(kb.get_current_board()).get("wait_holder"):
            _reject("denied")
    elif before["verdict"] != "clear":
        raise waits.WaitRefused("Unsafe handoff", before)
    if args.mode == "release" and status != "scheduled":
        _reject("invalid")
    if args.carry_park is not None:
        _match_park(before, args.carry_park)
        _carry_once(conn, card, before["request"])
    changed = owner != row["assignee"]
    if changed:
        kb._assign_locked(conn, card, owner)
    if args.mode == "release":
        if not waits.unblock_locked(conn, card, int(time.time())):
            _reject("stale")
        if args.carry_park is None:
            kb.add_comment(conn, card, kanban._profile_author(), f"UNBLOCK: {args.reason}")
    elif args.mode == "hold" and status in ("todo", "ready"):
        # The controller releases this hold explicitly. Its explanatory text
        # must not opt the card into native timer scheduling.
        if not waits.schedule_locked(conn, card, args.reason, kanban._profile_author(), None, native_timer=False):
            _reject("stale")
    return changed


def _carry_once(conn, card, request):
    from hermes_cli import kanban_db as kb

    prior = conn.execute(
        "SELECT 1 FROM task_events WHERE task_id=? AND kind='wait_carried' AND id>? LIMIT 1",
        (card, request["park"]),
    ).fetchone()
    if not prior:
        kb._append_event(conn, card, "wait_carried", request)


def conditional_change(conn, args):
    from hermes_cli import kanban_db as kb

    if not privileged():
        _reject("denied")
    card = args.task_id
    changed = False
    with waits.writer(conn):
        before = waits.evidence(conn, card)
        if before["token"] != args.expect:
            _reject("stale")
        if args.kanban_action == "resolve-wait":
            _match_park(before, args.park)
            from hermes_cli import kanban
            kb._append_event(conn, card, "wait_resolved", {"park": args.park, "actor": kanban._profile_author()})
        elif args.kanban_action == "guarded-move":
            changed = _move_locked(conn, args, before)
        else:
            _reject("invalid")
        result = waits.evidence(conn, card)
    if changed:
        kb.notify_task_updated(conn, card, ("assignee",))
    return result


def mutate_wait(args):
    from hermes_cli import kanban_db_connect as kbc

    from hermes_cli.kanban_completion import guarded

    try:
        if args.kanban_action == "guarded-complete":
            with kbc.connect_initialized_board() as conn:
                result = guarded.complete(conn, args)
        else:
            with kbc.connect_closing() as conn:
                result = conditional_change(conn, args)
        print(waits.canonical(result).decode())
        return 0
    except guarded.CompletionUncertain:
        print("Guarded completion outcome uncertain; check the completion receipt.", file=sys.stderr)
        return 2
    except waits.WaitRefused as exc:
        print(waits.canonical(exc.envelope).decode())
        return 1
    except PermissionError:
        print('{"version":1,"error":"denied"}')
        return 1
