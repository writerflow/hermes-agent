"""Managed-gateway isolation for dispatcher-owned Kanban workers."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli.kanban_db_connect import connect_closing


def _claim_worker():
    with connect_closing() as conn:
        task_id = kb.create_task(conn, title="held worker", assignee="coder")
        task = kb.claim_task(conn, task_id, claimer="test-dispatcher")
        assert task is not None
        return task


@pytest.fixture
def worker_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, kb.Task]:
    root = tmp_path / ".hermes"
    profile = root / "profiles" / "coder"
    profile.mkdir(parents=True)
    root.joinpath("config.yaml").write_text("{}\n", encoding="utf-8")
    profile.joinpath("config.yaml").write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    workspace = tmp_path / "candidate-worktree"
    workspace.mkdir()
    task = kb.Task(
        id="t_candidate_restart",
        title="activate candidate",
        body=None,
        assignee="coder",
        status="running",
        priority=0,
        created_by="test",
        created_at=1,
        started_at=1,
        completed_at=None,
        workspace_kind="worktree",
        workspace_path=str(workspace),
        claim_lock="host:dispatcher",
        claim_expires=999,
        tenant=None,
        branch_name="wt/t_candidate_restart",
        current_run_id=23,
    )
    return workspace, task


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("case", ["current", "write-failed", "replaced"])
def test_kanban_saves_exact_claim_before_placement(worker_setup, monkeypatch, case):
    from tools import process_registry as pr, work_scope_placement as placement

    workspace, _ = worker_setup
    board_db = kb.kanban_db_path()
    task = _claim_worker()
    if case == "write-failed":
        with connect_closing() as conn:
            conn.execute("""CREATE TRIGGER refuse_intent BEFORE INSERT ON task_events
                WHEN NEW.kind = 'scope_placement_intent'
                BEGIN SELECT RAISE(ABORT, 'write failed'); END""")

    marker = workspace / "manager-request.json"
    real_popen = subprocess.Popen
    children = []
    script = """
import json, runpy, sqlite3, sys
from pathlib import Path
entry = runpy.run_path(sys.argv[1])['_run_before_scope']
def request(*args):
    with sqlite3.connect(sys.argv[2]) as conn:
        rows = conn.execute("SELECT task_id, run_id, payload FROM task_events WHERE kind='scope_placement_intent'").fetchall()
    Path(sys.argv[3]).write_text(json.dumps(rows), encoding='utf-8')
    raise OSError('no manager reply')
entry.__globals__['_request_background_job'] = request
if len(sys.argv) == 5:
    request()
sys.exit(entry(int(sys.argv[4]), sys.argv[5], sys.argv[6], []))
"""

    def popen(argv, **options):
        if case == "replaced":
            with connect_closing() as conn:
                conn.execute("UPDATE tasks SET claim_lock='replacement' WHERE id=?", (task.id,))
        args = argv[argv.index("--before-scope") + 2:][:2] if "--before-scope" in argv else []
        child = real_popen([sys.executable, "-I", "-c", script, placement.work_scope.__file__,
                            str(board_db), str(marker), str(options["pass_fds"][0]), *args], **options)
        children.append(child)
        return child

    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(kbd, "_restart_safe_worker_argv", lambda _task, command: pr.GatewayChildDispatch(
        "scoped", ["systemd-run", "--unit", "hermes-worker-test", "--property", "MemoryMax=67108864", "--", *command],
    ))
    monkeypatch.setattr(pr, "systemd_user_bus_env", lambda env: dict(env, DBUS_SESSION_BUS_ADDRESS="unix:path=/fixture"))
    monkeypatch.setattr(placement, "get_routing_process_hermes_home", lambda: workspace)
    monkeypatch.setattr(placement, "ScopeBus", lambda *a, **kw: Mock(bus_id="bus", owner=":1.2"))
    monkeypatch.setattr(placement, "read_cgroup_member_handle", lambda *a: {"handle": "source"})
    with pytest.raises(pr.RestartSafeScopeUnavailable, match="placement"):
        kbd._default_spawn(task, str(workspace))
    [child] = children
    assert child.wait(timeout=5) == 1
    if case != "current":
        assert not marker.exists()
        return
    [[seen_task, seen_run, payload]] = json.loads(marker.read_text(encoding="utf-8-sig"))
    intent = json.loads(payload)
    assert (seen_task, seen_run) == (task.id, task.current_run_id)
    assert intent["claim_lock"] == task.claim_lock
    assert intent["pid"] == child.pid
    assert intent["role"] == "kanban_worker"
    assert intent["state"] == "unresolved"
    assert intent["origin_handle"] == {"handle": "source"}


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("case", ["current", "write-failed", "replaced", "replaced-after-save"])
def test_held_worker_needs_verified_board_record_to_release(worker_setup, monkeypatch, case):
    from hermes_cli.kanban_worker_placement import KanbanWorkerPlacement
    from tools import work_scope_placement as placement

    workspace, _ = worker_setup
    task = _claim_worker()
    board = KanbanWorkerPlacement(kb.kanban_db_path(), task)
    identity = {"membership": "/fixture.scope", "invocation_id": "fixture"}
    pid = os.getpid()
    monkeypatch.setattr(placement, "_live_child_birth", lambda _: 1)
    data = {
        **board.owner, **placement._launcher_identity(Path(f"/proc/{pid}")),
        "attempt_id": "test-attempt", "pid": pid, "state": "unresolved",
        "start_time": 1,
        "original_cgroup": {"identity": identity, "populated": True},
    }
    board.record_intent(data)
    with connect_closing() as conn:
        if case == "write-failed":
            conn.execute("""CREATE TRIGGER refuse_verification BEFORE INSERT ON task_events
                WHEN NEW.kind = 'scope_placement_verified'
                BEGIN SELECT RAISE(ABORT, 'write failed'); END""")
        elif case == "replaced":
            conn.execute("UPDATE tasks SET claim_lock='replacement' WHERE id=?", (task.id,))

    if case == "replaced-after-save":
        save = placement._save_placement

        def save_after_claim_change(path, record):
            if record["state"] == "verified":
                with connect_closing() as conn:
                    assert conn.execute(
                        "SELECT 1 FROM task_events WHERE run_id=? AND kind='scope_placement_verified'",
                        (task.current_run_id,),
                    ).fetchone(), "the verified event must already be committed"
                    conn.execute("UPDATE tasks SET claim_lock='replacement' WHERE id=?", (task.id,))
            save(path, record)

        monkeypatch.setattr(placement, "_save_placement", save_after_claim_change)

    directory = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY)
    try:
        owner, worker = socket.socketpair()
        with owner, worker:
            def send(value):
                with connect_closing() as conn:
                    rows = conn.execute(
                        "SELECT task_id, run_id, payload FROM task_events WHERE kind='scope_placement_verified'",
                    ).fetchall()
                assert case == "current", "worker was released without a verified board record"
                assert len(rows) == 1, "verified placement was not committed before release"
                seen_task, seen_run, payload = rows[0]
                assert (seen_task, seen_run) == (task.id, task.current_run_id)
                receipt = json.loads(payload)
                assert receipt["claim_lock"] == task.claim_lock
                assert receipt["attempt_id"] == data["attempt_id"]
                assert receipt["pid"] == pid
                assert receipt["placement"] == identity
                owner.sendall(value)

            path = workspace / "receipt.json"
            gate = Mock(settimeout=owner.settimeout, sendall=send, close=owner.close)
            args = (path, data, gate, Mock(), time.monotonic() + 3,
                    Mock(poll=Mock(return_value=[])), (workspace, directory), board)
            worker.settimeout(2)
            if case == "current":
                placement._release_background(*args)
                assert worker.recv(1) == b"R"
            else:
                with pytest.raises(OSError):
                    placement._release_background(*args)
                assert worker.recv(1) == b""
                assert json.loads(path.read_text(encoding="utf-8"))["state"] == "unresolved"
    finally:
        os.close(directory)


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("verified", [False, True], ids=["refused", "verified"])
def test_managed_gateway_worker_is_spawned_in_restart_safe_scope(
    worker_setup: tuple[Path, kb.Task], monkeypatch: pytest.MonkeyPatch, verified: bool,
) -> None:
    from tools import process_registry as pr, work_scope_placement as placement

    workspace, _ = worker_setup
    task = _claim_worker()
    captured_cmd: list[str] = []
    captured_env: dict[str, str] = {}
    captured_cwd: str | None = None
    children = []
    attempts = []

    def fake_popen(cmd, **kwargs):
        nonlocal captured_cwd
        captured_cmd.extend(cmd)
        captured_env.update(kwargs.get("env") or {})
        captured_cwd = kwargs.get("cwd")
        attempts.append(list(cmd))
        fds = kwargs.get("pass_fds", ())
        if fds and verified:
            peer = socket.socket(fileno=os.dup(fds[0]))
            children.append(peer)
            peer.sendall(b"P")
        return Mock(pid=os.getpid())

    def confirm_placement(_intent, gate, *_, **_kwargs):
        with children[0].makefile("rb") as stream:
            request = json.loads(stream.readline())
        assert request["memory_max"] == 536_870_912
        gate.sendall(b"R")

    monkeypatch.setenv("INVOCATION_ID", "managed-gateway-test")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "must-not-cross-profile")
    monkeypatch.setattr("agent.secret_scope.is_multiplex_active", lambda: True)
    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr("tools.process_registry._is_supervised_gateway_process", lambda: True)
    monkeypatch.setattr("tools.process_registry._systemd_run_user_scope_available", lambda: True)
    monkeypatch.setattr("tools.process_registry._worker_memory_max_bytes", lambda: 536_870_912)
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/systemd-run")
    monkeypatch.setattr(pr, "systemd_user_bus_env", lambda env: dict(env, DBUS_SESSION_BUS_ADDRESS="unix:path=/fixture"))
    monkeypatch.setattr(placement, "ScopeBus", lambda *a, **kw: Mock(bus_id="bus", owner=":1.2"))
    monkeypatch.setattr(placement, "read_cgroup_member_handle", lambda *a: {"handle": "source"})
    monkeypatch.setattr(placement, "get_routing_process_hermes_home", lambda: workspace)
    monkeypatch.setattr(placement, "verify_background_placement", confirm_placement)
    monkeypatch.setattr(placement, "_live_child_birth", lambda _: 1)

    try:
        if verified:
            assert kbd._default_spawn(task, str(workspace)) == os.getpid()
            assert children, "worker was not held before placement verification"
            children[0].settimeout(2)
            assert children[0].recv(1) == b"R"
        else:
            with pytest.raises(pr.RestartSafeScopeUnavailable, match="placement"):
                kbd._default_spawn(task, str(workspace))
    finally:
        for peer in children:
            peer.close()
    assert len(attempts) == 1
    unit = f"hermes-worker-kanban-{task.id}-run-{task.current_run_id}.scope"
    assert "--before-scope" in captured_cmd
    assert unit in captured_cmd
    assert captured_cmd[-3:] == [sys.executable, "-m", "hermes_cli.kanban_worker_client"]
    assert "INVOCATION_ID" not in captured_env
    assert task.assignee is not None
    assert captured_env["HERMES_PROFILE"] == task.assignee
    assert captured_env["HERMES_HOME"] == str(workspace.parent / ".hermes" / "profiles" / task.assignee)
    assert captured_cwd == str(workspace)
    assert captured_env["HERMES_KANBAN_TASK"] == task.id
    assert captured_env["HERMES_KANBAN_RUN_ID"] == str(task.current_run_id)
    assert "ANTHROPIC_API_KEY" not in captured_env


@pytest.mark.platforms("linux")
def test_managed_gateway_worker_spawn_fails_closed_without_scope(
    worker_setup: tuple[Path, kb.Task], monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, task = worker_setup
    popen_calls: list[list[str]] = []
    monkeypatch.setenv("INVOCATION_ID", "managed-gateway-test")
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kwargs: popen_calls.append(list(cmd)))
    monkeypatch.setattr("tools.process_registry._is_supervised_gateway_process", lambda: True)
    monkeypatch.setattr("tools.process_registry._systemd_run_user_scope_available", lambda: False)

    with pytest.raises(RuntimeError, match="restart-safe systemd scope"):
        kbd._default_spawn(task, str(workspace))
    assert popen_calls == []


@pytest.mark.platforms("linux")
def test_managed_gateway_scope_builder_fails_closed_if_binary_disappears(
    worker_setup: tuple[Path, kb.Task], monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, task = worker_setup
    monkeypatch.setenv("INVOCATION_ID", "managed-gateway-test")
    monkeypatch.setattr("tools.process_registry._is_supervised_gateway_process", lambda: True)
    monkeypatch.setattr("tools.process_registry._systemd_run_user_scope_available", lambda: True)
    monkeypatch.setattr("shutil.which", lambda _name: None)
    monkeypatch.setattr(subprocess, "Popen", lambda *_args, **_kwargs: pytest.fail("unsafe direct spawn"))

    with pytest.raises(RuntimeError, match="restart-safe systemd scope"):
        kbd._default_spawn(task, str(workspace))


def test_standalone_dispatcher_keeps_direct_worker_spawn(
    worker_setup: tuple[Path, kb.Task], monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, task = worker_setup
    captured_cmd: list[str] = []

    class FakeProc:
        pid = 4243

    # Standalone = no systemd unit at all (CI runners inherit INVOCATION_ID).
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kwargs: captured_cmd.extend(cmd) or FakeProc())
    monkeypatch.setattr("tools.process_registry._is_supervised_gateway_process", lambda: False)
    monkeypatch.setattr(
        "tools.process_registry._systemd_run_user_scope_available",
        lambda: pytest.fail("scope probe must not run outside managed gateway"),
    )

    assert kbd._default_spawn(task, str(workspace)) == 4243
    assert captured_cmd == [sys.executable, "-m", "hermes_cli.kanban_worker_client"]


@pytest.mark.platforms("linux")
def test_oneshot_unit_dispatcher_scope_wraps_or_warns_never_dooms_silently(
    worker_setup: tuple[Path, kb.Task], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A dispatcher under any systemd unit that is NOT the supervised gateway (a
    ``Type=oneshot`` dispatch timer, #113612) loses its cgroup at unit exit. With a
    user bus the worker gets its own ``hermes-worker-*`` scope; without one the
    spawn still happens (the unit's ``KillMode``/lifetime is unknowable, a
    long-lived sequencer keeps working) but the operator is told exactly why the
    workers may die.  A cron caller under the same unit is unchanged."""
    from tools import process_registry, work_scope_placement

    workspace, task = worker_setup
    spawned: list[list[str]] = []

    class FakeProc:
        pid = 4243

    def fake_popen(cmd, **kwargs):
        spawned.append(list(cmd))
        return FakeProc()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setenv("INVOCATION_ID", "oneshot-dispatch-timer")
    monkeypatch.setattr(process_registry, "_is_supervised_gateway_process", lambda: False)
    monkeypatch.setattr(process_registry, "_systemd_run_user_scope_available", lambda: True)
    monkeypatch.setattr("shutil.which", lambda _name: "systemd-run")
    monkeypatch.setattr(process_registry, "systemd_user_bus_env",
                        lambda env: dict(env, DBUS_SESSION_BUS_ADDRESS="unix:path=/fixture"))
    monkeypatch.setattr(work_scope_placement, "_spawn_with_placement_intent",
                        lambda unit, _session, argv, _cap, _address, popen, env, kwargs, *_args, **_opts:
                            (popen([unit, *argv], env=env, **kwargs), None, None))

    kbd._default_spawn(task, str(workspace))
    assert spawned[-1][0] == f"hermes-worker-kanban-{task.id}-run-{task.current_run_id}.scope"

    monkeypatch.setattr(process_registry, "_systemd_run_user_scope_available", lambda: False)
    monkeypatch.setattr(process_registry, "_scope_degraded_warned", False)
    with caplog.at_level("WARNING", logger=process_registry.logger.name):
        kbd._default_spawn(task, str(workspace))
    # Unwrapped: the bare worker argv (the profile owner executes; this client waits for its receipt).
    assert spawned[-1] == [sys.executable, "-m", "hermes_cli.kanban_worker_client"]
    warned = [r.getMessage() for r in caplog.records if "KILLED when the unit exits" in r.getMessage()]
    assert len(warned) == 1 and "KillMode=process" in warned[0]

    cron = process_registry.restart_safe_gateway_child_argv(
        ["hermes", "cron"], unit_suffix="cron-job-1", require_restart_safe_scope=True,
    )
    assert cron.mode == "in_process"


@pytest.mark.platforms("linux")
def test_real_user_systemd_scope_preserves_worker_context(
    request,
    worker_setup: tuple[Path, kb.Task], monkeypatch: pytest.MonkeyPatch
) -> None:
    from tools import process_registry

    if not process_registry._systemd_run_user_scope_available():
        pytest.skip("systemd-run --user --scope is unavailable on this host")

    workspace, _ = worker_setup
    # A fresh board claim also gives the native scope a fresh unit name.
    task = _claim_worker()
    unit = f"hermes-worker-kanban-{task.id}-run-{task.current_run_id}.scope"
    # Only this freshly named scope is test-owned; the live-system guard still refuses every other unit.
    request.node.live_system_guard_owned_units = {unit}
    receipt = workspace / "worker-receipt.json"
    script = (
        "import json, os, pathlib, sys, time; "
        "p = pathlib.Path(sys.argv[1]); t = p.with_suffix('.tmp'); "
        "t.write_text(json.dumps({"
        "'pid': os.getpid(), 'cwd': os.getcwd(), "
        "'task': os.environ.get('HERMES_KANBAN_TASK'), "
        "'run': os.environ.get('HERMES_KANBAN_RUN_ID'), "
        "'claim': os.environ.get('HERMES_KANBAN_CLAIM_LOCK'), "
        "'board': os.environ.get('HERMES_KANBAN_BOARD'), "
        "'home': os.environ.get('HERMES_HOME'), "
        "'profile': os.environ.get('HERMES_PROFILE'), "
        "'source': os.environ.get('HERMES_SESSION_SOURCE'), "
        "'terminal_cwd': os.environ.get('TERMINAL_CWD'), "
        "'cgroup': pathlib.Path('/proc/self/cgroup').read_text()})); os.replace(t, p); time.sleep(0.5)"
    )
    # Replace only the worker payload; keep real scope creation and env handoff.
    monkeypatch.setattr(
        kbd, "_worker_argv",
        lambda task, profile_arg, hermes_home: [sys.executable, "-c", script, str(receipt)],
    )
    monkeypatch.setenv("INVOCATION_ID", "managed-gateway-test")
    monkeypatch.setattr(process_registry, "_is_supervised_gateway_process", lambda: True)

    pid = kbd._default_spawn(task, str(workspace))
    try:
        deadline = time.monotonic() + 15
        while not receipt.exists() and time.monotonic() < deadline:
            time.sleep(0.05)

        log_path = kb.worker_logs_dir() / f"{task.id}.log"
        assert receipt.exists(), log_path.read_text(encoding="utf-8", errors="replace")
        payload = json.loads(receipt.read_text(encoding="utf-8"))
        assert payload["pid"] == pid
        assert payload["cwd"] == str(workspace)
        assert payload["task"] == task.id
        assert payload["run"] == str(task.current_run_id)
        assert payload["claim"] == task.claim_lock
        assert payload["board"] == kb.get_current_board()
        assert payload["home"] == str(workspace.parent / '.hermes' / 'profiles' / task.assignee)
        assert payload["profile"] == task.assignee
        assert payload["source"] == 'kanban'
        assert payload["terminal_cwd"] == str(workspace)
        assert unit in payload["cgroup"]
        assert "hermes-gateway.service" not in payload["cgroup"]
        import psutil
        assert psutil.Process(pid).wait(timeout=5) == 0
    finally:
        # Stop only this test's freshly named scope, never the historical fixed
        # name or another producer's unit. The live-system guard stays enabled.
        subprocess.run(["systemctl", "--user", "stop", unit], stdin=subprocess.DEVNULL,
                       capture_output=True, timeout=10, check=False,
                       env=process_registry.systemd_user_bus_env())
        state = subprocess.run(["systemctl", "--user", "show", unit, "--property=ActiveState", "--value"],
                               stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10,
                               env=process_registry.systemd_user_bus_env(), check=False)
        assert state.stdout.strip() in ('inactive', 'failed'), state.stdout + state.stderr
    print(json.dumps({'worker': payload, 'scope_after_cleanup': state.stdout.strip()}))
