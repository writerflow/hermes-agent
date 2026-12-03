"""Dashboard routes and edit errors for policy-authorized Triage release."""

from contextlib import contextmanager
import logging
import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from hermes_cli.dashboard_auth.middleware import VerifiedDashboardSession
from hermes_cli.install_identity import get_install_id as release_install_id
from hermes_cli.kanban_state_operations.dashboard_edit import generic_task_edit
from hermes_cli.kanban_state_operations.dashboard_triage_release import (
    ActiveHoldConflict, ReleaseConflict, ReleaseRequest, Resolver, canonical_board,
    canonical_uuid, hold_view, parse_object, recover_release, release_hold,
)

log = logging.getLogger(__name__)
router = APIRouter()


def protected_hold_conflict() -> HTTPException:
    return HTTPException(409, detail={
        "code": "dashboard_triage_hold_active",
        "message": "This planning hold requires the dedicated release action in the updated Dashboard.",
    })


def release_board(conn: sqlite3.Connection) -> str:
    return conn.execute("SELECT board FROM kanban_board_identity WHERE singleton = 1").fetchone()[0]


def active_release_hold(conn: sqlite3.Connection, task_id: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM dashboard_triage_holds WHERE task_id = ? AND ended_by IS NULL", (task_id,),
    ).fetchone() is not None


@contextmanager
def generic_edit(conn, task_id: str, protected_fields: bool):
    try:
        with generic_task_edit(conn, release_board(conn), task_id, protected_fields=protected_fields) as writer:
            yield writer
    except ActiveHoldConflict as exc:
        raise protected_hold_conflict() from exc
    except ReleaseConflict as exc:
        raise HTTPException(409, str(exc)) from exc


@contextmanager
def removal_errors():
    try:
        yield
    except (ReleaseConflict, OSError) as exc:
        raise HTTPException(409, str(exc)) from exc


async def _closed_request_body(request: Request) -> None:
    try:
        parse_object(await request.body())
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


class TriageReleaseBody(BaseModel, extra="forbid"):
    operation_id: str
    hold_id: str
    expected_action_generation: int = Field(strict=True, ge=0, le=2**63 - 1)


class TriageReleaseAck(BaseModel, extra="forbid"):
    decision_token: str


def _triage_release_ingress(
    request: Request, board: str, server: str, instance: str | None,
) -> tuple[str, str | None, Resolver]:
    context = getattr(request.state, "verified_dashboard_session", None)
    if not isinstance(context, VerifiedDashboardSession):
        raise HTTPException(403, "Verified Dashboard sign-in required for Triage release")
    if any(len(request.query_params.getlist(key)) > 1 for key in (
        "board", "expected_server_install_id", "expected_board_instance",
    )):
        raise HTTPException(400, "Duplicate Dashboard release scope")
    if not server or release_install_id() != server:
        raise HTTPException(409, "Dashboard server identity changed")
    canonical_board(board)
    return board, canonical_uuid(instance) if instance is not None else None, (
        Resolver(context.provider, context.issuer, context.org_id, context.user_id)
    )


@contextmanager
def _triage_release_errors():
    try:
        yield
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except (ReleaseConflict, sqlite3.Error, OSError) as exc:
        log.info("Dashboard Triage release could not establish protected scope: %s", exc)
        raise HTTPException(409, "Dashboard release scope or operation conflict") from exc


@router.get("/tasks/{task_id}/triage-release")
def dashboard_triage_hold_view(
    request: Request, task_id: str, board: str, expected_server_install_id: str,
    expected_board_instance: str | None = None,
):
    with _triage_release_errors():
        board, instance, resolver = _triage_release_ingress(
            request, board, expected_server_install_id, expected_board_instance,
        )
        return hold_view(board, instance, task_id, resolver)


@router.post("/tasks/{task_id}/triage-release", dependencies=[Depends(_closed_request_body)])
def dashboard_triage_release(
    request: Request, task_id: str, payload: TriageReleaseBody, board: str,
    expected_server_install_id: str, expected_board_instance: str,
):
    with _triage_release_errors():
        board, instance, resolver = _triage_release_ingress(
            request, board, expected_server_install_id, expected_board_instance,
        )
        action = ReleaseRequest(
            task_id, canonical_uuid(payload.operation_id),
            canonical_uuid(payload.hold_id), payload.expected_action_generation,
        )
        return release_hold(board, instance, action, resolver)


@router.get("/tasks/{task_id}/triage-release/{operation_id}")
def dashboard_triage_release_receipt(
    request: Request, task_id: str, operation_id: str, board: str,
    expected_server_install_id: str, expected_board_instance: str,
):
    with _triage_release_errors():
        board, instance, resolver = _triage_release_ingress(
            request, board, expected_server_install_id, expected_board_instance,
        )
        return recover_release(
            board, instance, task_id, canonical_uuid(operation_id), resolver,
        )


@router.post(
    "/tasks/{task_id}/triage-release/{operation_id}/acknowledge",
    dependencies=[Depends(_closed_request_body)],
)
def dashboard_triage_release_acknowledge(
    request: Request, task_id: str, operation_id: str, payload: TriageReleaseAck, board: str,
    expected_server_install_id: str, expected_board_instance: str,
):
    with _triage_release_errors():
        board, instance, resolver = _triage_release_ingress(
            request, board, expected_server_install_id, expected_board_instance,
        )
        return recover_release(
            board, instance, task_id, canonical_uuid(operation_id), resolver,
            decision_token=canonical_uuid(payload.decision_token),
        )
