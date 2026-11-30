"""Exercise real pipe and PTY children with a substituted scope manager."""

import json
import os
import shlex
import socket
import time
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.waiting import wait_until
from tools import process_registry, work_scope, work_scope_placement

_REFUSED_EVENT_READS = {
    "receipt write failed": True, "empty after refusal": False, "unreadable after refusal": None,
    "member in a child group": True, "member moved out": True,
}
_ADMISSION_HOLDS = {"unresolved prior placement", "unreadable prior placement", "busy admission", "pending drain"}
_OWNER_EXITS = {
    "owner exited before request save", "owner exited after request save", "owner exited after job save",
    "owner exited after cgroup save",
}


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("replace", [False, True], ids=["missing", "replaced"])
def test_admission_refuses_lost_inventory(tmp_path, replace):
    records = tmp_path / "work-scope-placements"
    with ExitStack() as files:
        work_scope_placement._lock_background_admission(records, files)
    records.rename(tmp_path / "saved-placements")
    if replace:
        records.mkdir()
    with ExitStack() as files, pytest.raises(OSError):
        work_scope_placement._lock_background_admission(records, files)
    assert records.exists() == replace


@pytest.mark.platforms("linux")
def test_stop_leaves_receipts_alone_when_inventory_moves(monkeypatch, tmp_path):
    records = tmp_path / "work-scope-placements"
    moved = tmp_path / "saved-placements"
    attempt = "a" * 32
    unit = "hermes-worker-proc_fixture.scope"
    with ExitStack() as files:
        directory = work_scope_placement._lock_background_admission(records, files)
        work_scope_placement._lock_background_attempt(Path(f"{attempt}.json"), files, create=True, directory=directory)
    receipt = records / f"{attempt}.json"
    data = json.dumps({"version": 1, "role": "background_tool", "attempt_id": attempt,
                       "boot_id": work_scope_placement._boot_id(), "session_id": "proc_fixture", "unit": unit})
    receipt.write_text(data)
    monkeypatch.setattr(work_scope_placement, "get_routing_process_hermes_home", lambda: tmp_path)
    read = work_scope_placement._read_scope_receipt

    def read_before_move(*args, **kwargs):
        result = read(*args, **kwargs)
        records.rename(moved)
        records.mkdir()
        receipt.write_text("{}")
        return result

    monkeypatch.setattr(work_scope_placement, "_read_scope_receipt", read_before_move)
    work_scope_placement.request_background_drain(attempt, "proc_fixture", unit)

    assert receipt.read_text() == "{}"
    assert (moved / receipt.name).read_text() == data


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("route", ["stop", "checkpoint", "standalone"])
def test_background_lifecycle_waits_for_transition(tmp_path, monkeypatch, route):
    monkeypatch.setenv("HERMES_GATEWAY_LOCK_DIR", str(tmp_path / "host-locks"))
    monkeypatch.setattr(work_scope_placement, "get_routing_process_hermes_home", lambda: tmp_path)
    records = tmp_path / "work-scope-placements"
    attempt, session, unit = "a" * 32, "proc_fixture", "hermes-worker-proc_fixture.scope"
    receipt = records / f"{attempt}.json"
    with ExitStack() as files:
        directory = work_scope_placement._lock_background_admission(records, files)
        work_scope_placement._lock_background_attempt(Path(receipt.name), files, create=True, directory=directory)
    data = {"version": 1, "role": "background_tool", "attempt_id": attempt,
            "boot_id": work_scope_placement._boot_id(), "session_id": session, "unit": unit,
            "original_cgroup": {"identity": {}}}
    receipt.write_text(json.dumps(data))
    observed = []
    monkeypatch.setattr(work_scope_placement, "_observe_saved_object",
                        lambda _identity, unit, _deadline: observed.append(unit) or [])
    entry = {"scope_placement_id": attempt, "session_id": session, "systemd_unit": unit}

    def act():
        if route == "stop":
            work_scope_placement.request_background_drain(attempt, session, unit)
        elif route == "checkpoint":
            work_scope_placement.observe_checkpoint_scope(entry, time.monotonic() + 3)
        else:
            work_scope_placement.observe_standalone_scopes(set(), time.monotonic() + 3)

    with ExitStack() as files:
        work_scope_placement.lock_scope_transition(files, exclusive=True)
        act()
        assert json.loads(receipt.read_bytes()) == data
        assert observed == []
    act()
    if route == "stop":
        assert json.loads(receipt.read_bytes()) == {**data, "drain_pending": True}
    else:
        assert observed == [unit]
        assert json.loads(receipt.read_bytes()) == data


def _assert_moved_inventory(outcome, records):
    if outcome == "inventory moved":
        assert not list(records.glob("*.json")), "wrote an intent into an unchecked directory"
        saved, = (records.parent / "saved-placements").glob("*.json")
        assert json.loads(saved.read_bytes())["state"] == "unresolved"


def _seed_prior_placement(prior, outcome):
    if outcome == "write failed":
        prior.parent.write_text("not a directory")
    if outcome == "pending drain":
        with ExitStack() as files:
            directory = work_scope_placement._lock_background_admission(prior.parent, files)
            work_scope_placement._lock_background_attempt(
                Path(prior.name), files, create=True, directory=directory,
            )
        unit = "hermes-worker-proc_prior.scope"
        prior.write_text(json.dumps({
            "version": 1, "attempt_id": prior.stem, "session_id": "proc_prior",
            "role": "background_tool", "unit": unit, "state": "verified",
            "boot_id": work_scope_placement._boot_id(),
        }))
        work_scope_placement.request_background_drain(prior.stem, "proc_prior", unit)
        assert json.loads(prior.read_bytes())["drain_pending"] is True
        return prior.read_bytes()
    if outcome not in {"unresolved prior placement", "unreadable prior placement"}:
        return b""
    prior.parent.mkdir()
    prior.write_text(json.dumps({
        "version": 1, "attempt_id": prior.stem, "session_id": "proc_prior",
        "role": "background_tool", "unit": "hermes-worker-proc_prior.scope",
        "state": "unresolved", "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
    }) if outcome == "unresolved prior placement" else "{")
    return prior.read_bytes()


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("hold", ["pending drain", "busy launch"])
def test_scoped_worker_does_not_start_while_launch_is_held(tmp_path, monkeypatch, hold):
    import fcntl

    monkeypatch.setattr(work_scope_placement, "get_routing_process_hermes_home", lambda: tmp_path)
    receipt = tmp_path / "work-scope-placements" / ("a" * 32 + ".json")
    attempts = []

    def spawn(argv, **_kwargs):
        attempts.append(argv)

    dispatch = process_registry.GatewayChildDispatch(
        "scoped", ["systemd-run", "--unit", "hermes-worker-test", "--", "worker"],
    )
    saved = None
    with ExitStack() as files:
        if hold == "pending drain":
            saved = _seed_prior_placement(receipt, hold)
        else:
            lock = files.enter_context((tmp_path / "work-scope-admission.lock").open("xb"))
            fcntl.flock(lock, fcntl.LOCK_EX)
        with pytest.raises(process_registry.RestartSafeScopeUnavailable):
            dispatch.spawn(spawn, env={})

    assert attempts == [], "started a worker while admission was held"
    if saved is not None:
        assert receipt.read_bytes() == saved


@pytest.mark.platforms("linux")
def test_transition_keeps_worker_in_another_home_from_starting(tmp_path, monkeypatch):
    from hermes_cli import update_downgrade_guard
    import hermes_constants

    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    monkeypatch.setenv("HERMES_GATEWAY_LOCK_DIR", str(tmp_path / "host-locks"))
    monkeypatch.setattr(hermes_constants, "get_routing_process_hermes_home", lambda: first)
    monkeypatch.setattr(work_scope_placement, "get_routing_process_hermes_home", lambda: second)
    monkeypatch.setattr(update_downgrade_guard, "_updater_git", lambda *_: lambda *args: 1)
    dispatch = process_registry.GatewayChildDispatch(
        "scoped", ["systemd-run", "--unit", "hermes-worker-test", "--", "worker"],
    )
    attempts = []
    scanned = []
    scan = work_scope_placement.background_transition_hold

    def spawn(argv, **_kwargs):
        attempts.append(argv)
        raise OSError("test wrapper has no worker")

    def scan_home(home):
        if home == first:
            scanned.append(home)
            with pytest.raises(process_registry.RestartSafeScopeUnavailable):
                dispatch.spawn(spawn, env={})
            assert attempts == [], "started a worker in another home during the transition check"
        return scan(home)

    monkeypatch.setattr(work_scope_placement, "background_transition_hold", scan_home)
    assert update_downgrade_guard.background_scope_refusal("git", tmp_path, "target") is not None
    assert scanned == [first]
    assert not (second / "work-scope-placements").exists()
    # An attempted transition must not leave a launch locked out after refusal.
    with pytest.raises(process_registry.RestartSafeScopeUnavailable):
        dispatch.spawn(spawn, env={})
    assert len(attempts) == 1


@pytest.mark.platforms("linux")
def test_transition_waits_for_a_launch_in_another_home(tmp_path, monkeypatch):
    import hermes_constants
    from hermes_cli import profiles, update_downgrade_guard

    first = tmp_path / "default"
    second = first / "profiles" / "other"
    second.mkdir(parents=True)
    monkeypatch.setenv("HERMES_GATEWAY_LOCK_DIR", str(tmp_path / "host-locks"))
    monkeypatch.setattr(profiles, "_get_default_hermes_home", lambda: first)
    monkeypatch.setattr(hermes_constants, "get_routing_process_hermes_home", lambda: first)
    monkeypatch.setattr(work_scope_placement, "get_routing_process_hermes_home", lambda: second)
    monkeypatch.setattr(update_downgrade_guard, "_updater_git", lambda *_: lambda *args: 1)
    scans = []
    scan = work_scope_placement.background_transition_hold

    def scan_home(home):
        scans.append(home)
        return scan(home)

    monkeypatch.setattr(work_scope_placement, "background_transition_hold", scan_home)
    dispatch = process_registry.GatewayChildDispatch(
        "scoped", ["systemd-run", "--unit", "hermes-worker-test", "--", "worker"],
    )

    def spawn(_argv, **_kwargs):
        reason = update_downgrade_guard.background_scope_refusal("git", tmp_path, "target")
        assert reason and "transition lock is busy" in reason
        assert scans == []
        raise OSError("test wrapper has no worker")

    with pytest.raises(process_registry.RestartSafeScopeUnavailable):
        dispatch.spawn(spawn, env={})
    receipt = second / "work-scope-placements" / ("a" * 32 + ".json")
    saved = _seed_prior_placement(receipt, "pending drain")
    reason = update_downgrade_guard.background_scope_refusal("git", tmp_path, "target")
    assert reason and str(second) in reason
    assert scans == [first, second]
    assert receipt.read_bytes() == saved


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("named_profile", [True, False], ids=["named", "standalone"])
def test_rollback_refuses_with_another_lock_directory(tmp_path, monkeypatch, named_profile):
    import hermes_constants
    from hermes_cli import profiles, update_downgrade_guard

    first = tmp_path / "default"
    second = first / "profiles" / "other" if named_profile else tmp_path / "standalone"
    second.mkdir(parents=True)
    first.mkdir(exist_ok=True)
    monkeypatch.setattr(profiles, "_get_default_hermes_home", lambda: first)
    monkeypatch.setattr(hermes_constants, "get_routing_process_hermes_home", lambda: first)
    monkeypatch.setattr(work_scope_placement, "get_routing_process_hermes_home", lambda: second)
    monkeypatch.setattr(update_downgrade_guard, "_updater_git", lambda *_: lambda *args: 1)
    receipt = second / "work-scope-placements" / ("a" * 32 + ".json")
    monkeypatch.setenv("HERMES_GATEWAY_LOCK_DIR", str(tmp_path / "worker-locks"))
    saved = _seed_prior_placement(receipt, "pending drain")
    with ExitStack() as worker:
        work_scope_placement.lock_scope_transition(worker, exclusive=False)
        monkeypatch.setenv("HERMES_GATEWAY_LOCK_DIR", str(tmp_path / "updater-locks"))
        reason = update_downgrade_guard.background_scope_refusal("git", tmp_path, "target")

    assert reason is not None
    if named_profile:
        assert f"in {second}." in reason
    else:
        assert "cannot close background scope admission" in reason
    assert receipt.read_bytes() == saved


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("replace", [False, True], ids=["same-directory", "replacement-directory"])
def test_waiting_worker_releases_only_with_original_inventory(tmp_path, monkeypatch, replace):
    monkeypatch.setattr(work_scope_placement, "get_routing_process_hermes_home", lambda: tmp_path)
    records = tmp_path / "work-scope-placements"
    original = tmp_path / "saved-placements"
    dispatch = process_registry.GatewayChildDispatch(
        "scoped", ["systemd-run", "--unit", "hermes-worker-test", "--", "worker"],
    )
    worker = object()

    peer = None
    with ExitStack() as files:
        def spawn(_argv, *, pass_fds, **_kwargs):
            nonlocal peer
            peer = files.enter_context(socket.socket(fileno=os.dup(pass_fds[0])))
            peer.settimeout(3)
            if replace:
                records.rename(original)
                records.mkdir()
                (records / "admission.lock").write_bytes((original / "admission.lock").read_bytes())
            peer.sendall(b"V")
            return worker

        if replace:
            with pytest.raises(process_registry.RestartSafeScopeUnavailable):
                dispatch.spawn(spawn, env={})
        else:
            assert dispatch.spawn(spawn, env={}) is worker
        assert peer is not None
        assert peer.recv(1) == (b"" if replace else b"R")


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("entry", [".tmp_interrupted_receipt", "unknown.record", "a" * 32 + ".lock"])
def test_worker_refuses_when_inventory_has_an_unknown_entry(tmp_path, monkeypatch, entry):
    monkeypatch.setattr(work_scope_placement, "get_routing_process_hermes_home", lambda: tmp_path)
    records = tmp_path / "work-scope-placements"
    with ExitStack() as files:
        work_scope_placement._lock_background_admission(records, files)
    (records / entry).write_bytes(b"")
    attempted = []

    def spawn(argv, **_kwargs):
        attempted.append(argv)
        raise OSError("test wrapper has no worker")

    dispatch = process_registry.GatewayChildDispatch(
        "scoped", ["systemd-run", "--unit", "hermes-worker-test", "--", "worker"],
    )
    with pytest.raises(process_registry.RestartSafeScopeUnavailable):
        dispatch.spawn(spawn, env={})
    assert not attempted, "started a worker without a readable placement inventory"
    assert (records / entry).read_bytes() == b""


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("evidence", [{"request_may_have_run": False}, {"manager_rejection": {}},
                                      {"request_may_have_run": 1}])
def test_worker_refuses_conflicting_placement_receipt(tmp_path, monkeypatch, evidence):
    monkeypatch.setattr(work_scope_placement, "get_routing_process_hermes_home", lambda: tmp_path)
    records = tmp_path / "work-scope-placements"
    attempt = "a" * 32
    receipt = records / f"{attempt}.json"
    with ExitStack() as files:
        directory = work_scope_placement._lock_background_admission(records, files)
        work_scope_placement._lock_background_attempt(receipt, files, create=True, directory=directory)
    recorded = json.dumps({"version": 1, "attempt_id": attempt, "role": "background_tool",
                           "state": "verified", **evidence})
    receipt.write_text(recorded)

    def spawn(*_args, **_kwargs):
        pytest.fail("started a worker while the previous placement was unresolved")

    dispatch = process_registry.GatewayChildDispatch(
        "scoped", ["systemd-run", "--unit", "hermes-worker-test", "--", "worker"],
    )
    with pytest.raises(process_registry.RestartSafeScopeUnavailable):
        dispatch.spawn(spawn, env={})
    assert receipt.read_text() == recorded


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("outcome", ["missing", "failed", "other attempt", "done"])
def test_worker_checks_saved_job_for_sent_request(tmp_path, monkeypatch, outcome):
    monkeypatch.setattr(work_scope_placement, "get_routing_process_hermes_home", lambda: tmp_path)
    records = tmp_path / "work-scope-placements"
    attempt = "a" * 32
    receipt = records / f"{attempt}.json"
    with ExitStack() as files:
        directory = work_scope_placement._lock_background_admission(records, files)
        work_scope_placement._lock_background_attempt(receipt, files, create=True, directory=directory)
    manager = {"bus_id": "bus-test", "owner": ":1.1"}
    unit = "hermes-background-test.scope"
    data = {"version": 1, "attempt_id": attempt, "role": "background_tool", "state": "verified",
            "request_may_have_run": True, "expected_manager": manager, "unit": unit}
    if outcome != "missing":
        data["job"] = {**manager, "unit": unit, "path": "/org/freedesktop/systemd1/job/1",
                       "result": "failed" if outcome == "failed" else "done",
                       "attempt_id": "b" * 32 if outcome == "other attempt" else attempt}
    recorded = json.dumps(data)
    receipt.write_text(recorded)
    spawns = []

    def spawn(argv, **_kwargs):
        spawns.append(argv)
        raise OSError("test wrapper has no worker")

    dispatch = process_registry.GatewayChildDispatch(
        "scoped", ["systemd-run", "--unit", "hermes-worker-test", "--", "worker"],
    )
    with pytest.raises(process_registry.RestartSafeScopeUnavailable):
        dispatch.spawn(spawn, env={})
    assert bool(spawns) is (outcome == "done")
    assert receipt.read_text() == recorded


@pytest.mark.platforms("linux")
def test_transition_holds_when_attempt_receipt_is_missing(tmp_path):
    records = tmp_path / "work-scope-placements"
    lock = Path("a" * 32 + ".lock")
    with ExitStack() as files:
        directory = work_scope_placement._lock_background_admission(records, files)
        work_scope_placement._lock_background_attempt(lock, files, create=True, directory=directory)

    assert work_scope_placement.background_transition_hold(tmp_path) is not None
    assert (records / lock).is_file()


def _assert_scope_launch_refused(registry, command, tmp_path, use_pty, outcome, marker):
    try:
        session = registry.spawn_local(command, cwd=str(tmp_path), use_pty=use_pty)
    except process_registry.RestartSafeScopeUnavailable as exc:
        if outcome in _REFUSED_EVENT_READS:
            assert isinstance(exc.__cause__, OSError), repr(exc.__cause__)
    else:
        session._reader_thread.join(timeout=5)
        assert not marker.exists(), "payload ran without verified placement"
        pytest.fail("launch did not report the refusal")
    assert not marker.exists()
    assert not registry._running


def _assert_admission_refused(registry, command, use_pty, prior, prior_bytes, marker, manager_log, outcome):
    import fcntl

    records = prior.parent
    requests = manager_log.read_bytes() if manager_log.exists() else None
    with ExitStack() as files:
        if outcome == "busy admission":
            records.mkdir()
            lock = files.enter_context((records / "admission.lock").open("xb"))
            fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            session = registry.spawn_local(command, cwd=str(records.parent), use_pty=use_pty)
        except process_registry.RestartSafeScopeUnavailable:
            pass
        else:
            assert session._reader_thread is not None
            session._reader_thread.join(timeout=5)
            assert not marker.exists(), "command ran while admission was held"
            pytest.fail("launch did not report the admission refusal")
    assert not registry._running
    assert not marker.exists()
    assert (manager_log.read_bytes() if manager_log.exists() else None) == requests
    if outcome == "busy admission":
        assert not list(records.glob("*.json"))
    else:
        assert list(records.glob("*.json")) == [prior]
        assert prior.read_bytes() == prior_bytes


def _assert_request_rejection(outcome, receipt, record_file, spawn_again):
    if outcome == "manager rejected":
        assert receipt["manager_rejection"] == {
            **receipt["expected_manager"], "unit": receipt["unit"],
            "attempt_id": receipt["attempt_id"],
        }
        assert "job" not in receipt
        assert "placement" not in receipt
        with pytest.raises(RuntimeError):
            spawn_again()
        assert json.loads(record_file.read_text()) == receipt
    else:
        assert "manager_rejection" not in receipt


def _save_request_with_fault(outcome, write_record, path, content, kwargs):
    if outcome == "request record write failed":
        raise OSError("could not save request authorization")
    if outcome == "owner exited before request save":
        os._exit(73)
    if outcome == "owner exited after request save":
        write_record(path, content, **kwargs)
        os._exit(73)


def _assert_owner_exit_retains_attempt(registry, command, tmp_path, use_pty, outcome, caplog):
    from multiprocessing import get_context

    def launch():
        registry.spawn_local(command, cwd=str(tmp_path), use_pty=use_pty)

    owner = get_context("fork").Process(target=launch)
    owner.start()
    try:
        owner.join(timeout=8)
        assert owner.exitcode == 73
    finally:
        if owner.is_alive():
            owner.kill()
            owner.join(timeout=3)
        owner.close()

    exit_marker = tmp_path / "launcher-result"
    wait_until(exit_marker.exists, timeout=6, what="launcher exit")
    assert exit_marker.read_text() == "1\n"
    manager_log = tmp_path / "manager"
    assert not (tmp_path / "payload").exists()
    record, = (tmp_path / "work-scope-placements").glob("*.json")
    saved = record.read_bytes()
    receipt = json.loads(saved)
    assert receipt["attempt_id"] == record.stem
    assert receipt["state"] == "unresolved"
    may_have_run = outcome != "owner exited before request save"
    assert receipt["request_may_have_run"] is may_have_run
    with caplog.at_level("INFO", logger=work_scope_placement.__name__):
        work_scope_placement.observe_standalone_scopes(set(), time.monotonic() + 3)
    if outcome in {"owner exited after job save", "owner exited after cgroup save"}:
        assert manager_log.read_text().splitlines().count("requested") == 1
        assert receipt["job"] == {
            "attempt_id": record.stem, "unit": receipt["unit"], **receipt["expected_manager"],
            "path": "/org/freedesktop/systemd1/job/17", "result": "done",
        }
        if outcome == "owner exited after cgroup save":
            assert receipt["original_cgroup"]["populated"] is True
            assert (
                f"Scope attempt {record.stem}: original cgroup observed empty; "
                "admission closure unproved; checkpoint retained"
            ) in caplog.text
        else:
            assert "original_cgroup" not in receipt
        message = "manager job done"
    else:
        assert not manager_log.exists()
        message = ("manager job outcome unknown" if may_have_run
                   else "launcher was not authorized to request placement")
    assert f"Scope attempt {record.stem}: {message}" in caplog.text
    assert record.read_bytes() == saved
    with ExitStack() as files:
        work_scope_placement._lock_background_attempt(record, files)
        work_scope_placement.request_background_drain(record.stem, receipt["session_id"], receipt["unit"])
        assert record.read_bytes() == saved
    work_scope_placement.request_background_drain(record.stem, receipt["session_id"], receipt["unit"])
    expected = {**receipt, "drain_pending": True}
    if not may_have_run:
        expected["placement_request_closed"] = "not sent"
    elif "job" in receipt:
        expected["placement_request_closed"] = "job done"
    assert json.loads(record.read_bytes()) == expected
    _assert_admission_refused(registry, command, use_pty, record, record.read_bytes(), tmp_path / "payload",
                              tmp_path / "manager", outcome)


def _open_scope_files(cgroup_root):
    return {path: fd for descriptor in Path("/proc/self/fd").iterdir()
            if (fd := int(descriptor.name)) >= 0
            and (path := Path(os.path.realpath(descriptor))).is_relative_to(cgroup_root)}


def _use_fixture_manager(monkeypatch):
    monkeypatch.setattr(process_registry, "systemd_user_bus_env", lambda env: dict(env))
    monkeypatch.setattr(process_registry, "_worker_memory_max_bytes", lambda: 67108864)
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/fixture-bus")
    monkeypatch.setattr(process_registry, "_is_supervised_gateway_process", lambda: True)
    monkeypatch.setattr(process_registry, "_systemd_run_user_scope_available", lambda: True)
    monkeypatch.setattr(process_registry, "worker_output_log", lambda _: None)
    monkeypatch.setattr(process_registry.ProcessRegistry, "_spawn_env", staticmethod(lambda _: dict(os.environ)))
    monkeypatch.setenv("INVOCATION_ID", "parent")


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("use_pty", [False, True], ids=["pipe", "pty"])
@pytest.mark.parametrize("outcome", [
    "refused", "admitted", "write failed", "birth changed", "manager changed",
    "invocation changed", "cgroup changed", *_REFUSED_EVENT_READS,
    "cgroup handle changed", "cgroup handle unreadable", "missing kill file",
    "lost reply", "manager rejected", "rejection manager changed", "job failed",
    "manager unreadable", "origin changed", "attempt changed", "no pidfd",
    "launch identity changed before request", "launch identity changed before release",
    "missing job", "job manager changed", "launcher exited after job", "empty scope events", "inventory moved",
    "request gate expired", "request record write failed", *sorted(_OWNER_EXITS),
    *sorted(_ADMISSION_HOLDS),
])
def test_background_payload_waits_for_scope_verification(monkeypatch, tmp_path, use_pty, outcome, caplog):
    launcher_admits = outcome not in {"refused", "write failed"}
    verified = outcome == "admitted"
    if outcome == "birth changed":
        original_read_text = Path.read_text

        def read_stat(path, *args, **kwargs):
            contents = original_read_text(path, *args, **kwargs)
            if path.parent.parent == Path("/proc") and path.name == "stat" and manager_log.exists():
                prefix, fields = contents.rsplit(")", 1)
                values = fields.split()
                values[19] = str(int(values[19]) + 1)
                return prefix + ") " + " ".join(values)
            return contents

        monkeypatch.setattr(Path, "read_text", read_stat)
    placement_dir = tmp_path / "work-scope-placements"
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    prior = placement_dir / f"{'a' * 32}.json"
    prior_bytes = _seed_prior_placement(prior, outcome)
    if outcome == "no pidfd":
        def deny_pidfd(pid):
            raise OSError("cannot open the held child")
        monkeypatch.setattr(os, "pidfd_open", deny_pidfd)
    marker = tmp_path / "payload"
    manager_log = tmp_path / "manager"
    request_record = tmp_path / "request-record"
    released_record = tmp_path / "released-record"
    if outcome.startswith("launch identity changed"):
        readlink = os.readlink

        def read_namespace(path, *args, **kwargs):
            value = readlink(path, *args, **kwargs)
            if isinstance(path, Path) and path.match("/proc/*/ns/pid"):
                records = [json.loads(p.read_text()) for p in placement_dir.glob("*.json")]
                state = "unresolved" if outcome.endswith("request") else "verified"
                if any(record["state"] == state for record in records):
                    return "pid:[123456789]"
            return value

        monkeypatch.setattr(os, "readlink", read_namespace)
    cgroup_root = tmp_path / "cgroups"
    cgroup_root.mkdir()
    origin = cgroup_root / "origin"
    origin.mkdir()
    monkeypatch.setattr(work_scope, "_CGROUP_ROOT", cgroup_root)

    def read_handle(fd):
        directory = Path(os.readlink(f"/proc/self/fd/{fd}"))
        assert directory.parent == cgroup_root
        if directory == origin:
            changed = outcome == "origin changed" and any(placement_dir.glob("*.json"))
            return {"mount_id": 12, "handle_type": 254,
                    "handle": "0400000000000000" if changed else "0300000000000000"}
        if outcome == "cgroup handle unreadable":
            raise OSError("no cgroup handle")
        return {"mount_id": 12, "handle_type": 254,
                "handle": "0200000000000000" if outcome == "cgroup handle changed" else "0100000000000000"}

    monkeypatch.setattr(work_scope, "_cgroup_file_handle", read_handle, raising=False)
    unit_file = tmp_path / "unit"
    read_text = Path.read_text
    member_birth = int(Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19])

    def read_membership(path, *args, **kwargs):
        if path.name == "cgroup" and path.parent.parent == Path("/proc/self/fd"):
            if path.parent.resolve() == Path(f"/proc/{os.getpid()}"):
                group = f"/{unit_file.read_text()}/child" if outcome == "member in a child group" else "/origin"
                return f"0::{group}\n"
        if path.parent.parent == Path("/proc") and path.name == "cgroup":
            if unit_file.exists():
                return f"0::/{unit_file.read_text()}\n"
            (origin / "cgroup.procs").write_text(f"{path.parent.name}\n")
            return "0::/origin\n"
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_membership)

    def bus_read(bus, signature, operation, *args):
        assert not marker.exists()
        if operation == "call":
            method = args[3]
            if outcome == "inventory moved" and method == "GetId":
                placement_dir.rename(tmp_path / "saved-placements")
                placement_dir.mkdir()
            owner = ":1.9" if outcome == "manager changed" and manager_log.exists() else ":1.2"
            if outcome == "manager unreadable" and method == "GetNameOwner":
                owner = None
            return [{"GetId": "bus", "GetNameOwner": owner,
                     "GetUnit": "/org/freedesktop/systemd1/unit/test"}[method]]
        return {"InvocationID": [2 if outcome == "invocation changed" else 1] * 16,
                "ControlGroup": f"/{unit_file.read_text()}", "ActiveState": "active",
                "OOMPolicy": "continue"}[args[-1]]

    monkeypatch.setattr(work_scope.ScopeBus, "_read", bus_read)
    write_record = work_scope_placement.atomic_write_text
    recovery_pid = os.getpid()

    def write_with_fault(path, content, **kwargs):
        if outcome in _OWNER_EXITS and os.getpid() == recovery_pid:
            return write_record(path, content, **kwargs)
        receipt = json.loads(content)
        if outcome == "owner exited after job save" and "job" in receipt:
            write_record(path, content, **kwargs)
            os._exit(73)
        if outcome == "owner exited after cgroup save" and "original_cgroup" in receipt:
            write_record(path, content, **kwargs)
            directory = cgroup_root / receipt["unit"]
            # Model the held launcher leaving the saved cgroup as its owner exits.
            (directory / "cgroup.procs").write_text("")
            (directory / "cgroup.events").write_text("populated 0\nfrozen 0\n")
            os._exit(73)
        if receipt.get("request_may_have_run") is True:
            _save_request_with_fault(outcome, write_record, path, content, kwargs)
        if outcome in _REFUSED_EVENT_READS and json.loads(content)["state"] == "verified":
            events = cgroup_root / unit_file.read_text() / "cgroup.events"
            if outcome == "empty after refusal":
                events.write_text("populated 0\nfrozen 0\n")
                (events.parent / "cgroup.procs").write_text("")
            elif outcome == "unreadable after refusal":
                events.write_text("not a population reading\n")
            elif outcome in {"member in a child group", "member moved out"}:
                (events.parent / "cgroup.procs").write_text("")
                child = events.parent / "child"
                child.mkdir()
                (child / "cgroup.procs").write_text(f"{os.getpid()}\n")
            raise OSError("could not save receipt")
        return write_record(path, content, **kwargs)

    monkeypatch.setattr(work_scope_placement, "atomic_write_text", write_with_fault)
    launcher = tmp_path / "launcher.py"
    launcher.write_text(f"""
import json
import os
import runpy
import signal
import sys
from pathlib import Path

if {outcome in _OWNER_EXITS!r}:
    # In the PTY case, exercise control-channel EOF even after the master closes.
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
entry = runpy.run_path({str(Path(work_scope.__file__).resolve())!r})['_run_before_scope']
log = Path({str(manager_log)!r})

def request(address, bus_id, owner, unit, memory_max, deadline):
    assert (address, bus_id, owner) == ('unix:path=/fixture-bus', 'bus', ':1.2')
    assert memory_max == 67108864
    with log.open('a') as stream:
        stream.write('requested\\n')
    record_file, = (p for p in Path({str(placement_dir)!r}).glob('*.json') if p != Path({str(prior)!r}))
    receipt = json.loads(record_file.read_text())
    assert receipt['state'] == 'unresolved'
    assert receipt['pid'] == os.getpid()
    assert receipt['start_time'] == int(Path('/proc/self/stat').read_text().rsplit(')', 1)[1].split()[19])
    assert receipt['unit'] == unit
    Path({str(request_record)!r}).write_text(record_file.read_text())
    with log.open('a') as stream:
        stream.write('intent found\\n')
    if {outcome == 'lost reply'!r}:
        raise OSError('reply lost')
    if {outcome in {'manager rejected', 'rejection manager changed'}!r}:
        return None
    return '/org/freedesktop/systemd1/job/17', {'failed' if outcome == 'job failed' else 'done'!r}

class Bus:
    bus_id = 'bus'
    owner = ':1.2'

    def __init__(self, route, deadline, *, env):
        assert route == '--address=unix:path=/fixture-bus'
        assert env == {{}}

def verify(*args, **kwargs):
        assert not Path({str(marker)!r}).exists()
        assert 'INVOCATION_ID' not in os.environ
        with log.open('a') as stream:
            stream.write('checked\\n')
        if {outcome == 'launcher exited after job'!r}:
            os._exit(1)
        if not {launcher_admits!r}:
            raise entry.__globals__['ScopeVerificationError']('scope policy refused')
        unit = args[0]
        directory = Path({str(cgroup_root)!r}) / unit
        directory.mkdir()
        (directory / 'cgroup.procs').write_text(str(os.getpid()) + '\\n')
        st = directory.stat()
        if {outcome == 'cgroup changed'!r}:
            directory.rename(directory.with_suffix('.old'))
            directory.mkdir()
            (directory / 'cgroup.procs').write_text(str(os.getpid()) + '\\n')
        (directory / 'cgroup.type').write_text('domain\\n')
        populated = 0 if {outcome == 'empty scope events'!r} else 1
        (directory / 'cgroup.events').write_text(f'populated {{populated}}\\nfrozen 0\\n')
        (directory / 'cgroup.freeze').write_text('0\\n')
        if {outcome != 'missing kill file'!r}:
            (directory / 'cgroup.kill').touch()
        Path({str(unit_file)!r}).write_text(unit)
        observation = entry.__globals__['ScopeObservation'](
            'bus', ':1.2', '01' * 16, '/' + unit, st.st_dev, st.st_ino,
        )
        if hasattr(observation, 'file_handle'):
            from dataclasses import replace
            observation = replace(observation, file_handle={{
                'mount_id': 12, 'handle_type': 254, 'handle': '0100000000000000',
            }})
        return observation
def report_json(value):
    if 'manager_rejection' in value and {outcome == 'rejection manager changed'!r}:
        value['manager_rejection']['owner'] = ':1.999'
    if 'job' in value:
        if {outcome == 'attempt changed'!r}:
            value['attempt_id'] = '0' * 32
        if {outcome == 'missing job'!r}:
            del value['job']
        if {outcome == 'job manager changed'!r}:
            value['job']['owner'] = ':1.999'
    return json.dumps(value)

from types import SimpleNamespace
entry.__globals__.update(_request_background_job=request, ScopeBus=Bus, _verify_scope_launch=verify,
                         json=SimpleNamespace(loads=json.loads, dumps=report_json))
result = entry(int(sys.argv[2]), sys.argv[3], sys.argv[4], sys.argv[5:])
if {outcome in _OWNER_EXITS!r}:
    marker = Path({str(tmp_path / 'launcher-result')!r})
    marker.with_suffix('.tmp').write_text(str(result) + '\\n')
    marker.with_suffix('.tmp').rename(marker)
sys.exit(result)
""", encoding="utf-8")
    before_scope = work_scope_placement.before_scope_payload
    elapsed = 0
    if outcome == "request gate expired":
        monkeypatch.setattr(work_scope_placement, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + elapsed))

    def fixture_launcher(*args):
        nonlocal elapsed
        argv = before_scope(*args)
        argv[2] = str(launcher)
        elapsed = 4
        return argv

    monkeypatch.setattr(work_scope_placement, "before_scope_payload", fixture_launcher)
    _use_fixture_manager(monkeypatch)
    stops = []
    monkeypatch.setattr(process_registry, "_stop_systemd_unit", lambda name: stops.append(name))
    registry = process_registry.ProcessRegistry()

    if verified:
        track = registry._track_started

        def track_with_controls(*args, **kwargs):
            directory = cgroup_root / unit_file.read_text()
            files = _open_scope_files(cgroup_root)
            assert files.keys() == {directory, *(directory / f"cgroup.{name}" for name in ("events", "kill", "freeze"))}
            assert not any(os.get_inheritable(fd) for fd in files.values())
            return track(*args, **kwargs)

        monkeypatch.setattr(registry, "_track_started", track_with_controls)
    command = (f"cp {shlex.quote(str(placement_dir))}/*.json {shlex.quote(str(released_record))}; "
               f"printf x >> {shlex.quote(str(marker))}; printf 'output\\n'; exit 23")

    if outcome in _OWNER_EXITS:
        _assert_owner_exit_retains_attempt(registry, command, tmp_path, use_pty, outcome, caplog)
        assert not stops
        return
    if outcome in _ADMISSION_HOLDS:
        _assert_admission_refused(registry, command, use_pty, prior, prior_bytes, marker, manager_log, outcome)
        assert not stops
        return

    if verified:
        import fcntl

        session = registry.spawn_local(command, cwd=str(tmp_path), use_pty=use_pty)
        session._reader_thread.join(timeout=5)
        assert not session._reader_thread.is_alive()
        assert session.exit_code == 23
        assert "output" in session.output_buffer
        assert marker.read_text() == "x"
        attempt_record = placement_dir / f"{session.scope_placement_id}.json"
        with attempt_record.with_suffix(".lock").open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            assert registry.kill_process(session.id)["status"] == "error"
            assert attempt_record.read_bytes() == released_record.read_bytes()
        result = registry.kill_process(session.id)
        assert not stops, "stop used the unit name, not the original scope"
        assert result["status"] == "error"
        assert json.loads(attempt_record.read_text()).get("drain_pending") is True
        assert registry.kill_process(session.id)["status"] == "error"  # Still not drained.
        assert not stops
        assert (cgroup_root / session.systemd_unit / "cgroup.kill").read_bytes() == b""
    else:
        _assert_scope_launch_refused(registry, command, tmp_path, use_pty, outcome, marker)
    _assert_moved_inventory(outcome, placement_dir)
    if outcome in {"write failed", "manager unreadable", "origin changed", "no pidfd",
                   "launch identity changed before request", "inventory moved", "request gate expired",
                   "request record write failed"}:
        assert not manager_log.exists(), "manager was called without a usable placement record"
        if outcome in {"origin changed", "launch identity changed before request", "request record write failed"}:
            record_file, = placement_dir.glob("*.json")
            receipt = json.loads(record_file.read_text())
            assert receipt["state"] == "unresolved"
            assert receipt.get("request_may_have_run") is False
    else:
        requested = "requested\nintent found\n"
        log = manager_log.read_text(encoding="utf-8-sig")
        if outcome in {"attempt changed", "missing job", "job manager changed"}:
            # The owner may close the channel before the launcher reads back placement.
            assert log in {requested, requested + "checked\n"}
        else:
            refused_request = {"lost reply", "job failed", "manager rejected", "rejection manager changed"}
            assert log == requested + ("" if outcome in refused_request else "checked\n")
        record_file, = placement_dir.glob("*.json")
        receipt = json.loads(record_file.read_text())
        before_request = json.loads(request_record.read_text(encoding="utf-8"))
        assert before_request.get("request_may_have_run") is True
        assert receipt.get("request_may_have_run") is True
        assert before_request.get("expected_manager") == {"bus_id": "bus", "owner": ":1.2"}
        assert before_request.get("origin_handle") == {
            "mount_id": 12, "handle_type": 254, "handle": "0300000000000000",
        }
        assert receipt.get("origin_handle") == before_request["origin_handle"]
        assert receipt.get("expected_manager") == before_request["expected_manager"]
        assert receipt["attempt_id"] == record_file.stem
        assert receipt["version"] == 1
        if outcome in {"admitted", "launch identity changed before release", *_REFUSED_EVENT_READS}:
            observation = receipt["original_cgroup"]
            assert observation["identity"]["membership"] == f"/{receipt['unit']}"
            assert observation["identity"]["file_handle"]["handle"] == "0100000000000000"
            assert observation["populated"] is True
        else:
            assert "original_cgroup" not in receipt
        if verified:
            assert json.loads(released_record.read_text()) == {
                key: value for key, value in receipt.items() if key != "drain_pending"
            }
            assert receipt["state"] == "verified"
            assert receipt["job"] == {
                "bus_id": "bus", "owner": ":1.2", "unit": receipt["unit"],
                "path": "/org/freedesktop/systemd1/job/17", "result": "done",
                "attempt_id": receipt["attempt_id"],
            }
            assert receipt["placement"]["invocation"] == "01" * 16
            assert receipt["placement"]["membership"] == f"/{receipt['unit']}"
            assert receipt["placement"]["file_handle"] == {
                "mount_id": 12, "handle_type": 254, "handle": "0100000000000000",
            }
        else:
            assert receipt["state"] == "unresolved"
            _assert_request_rejection(outcome, receipt, record_file,
                                      lambda: registry.spawn_local(command, cwd=str(tmp_path), use_pty=use_pty))
            if outcome in {"launch identity changed before release", *_REFUSED_EVENT_READS}:
                observation = receipt["after_refusal"]
                assert observation["launcher_exited"] is True
                assert observation["populated"] == _REFUSED_EVENT_READS.get(outcome, True)
                expected_members = None
                if outcome == "empty after refusal":
                    expected_members = []
                elif outcome == "member in a child group":
                    expected_members = [{
                        "pid": os.getpid(), "start_time": member_birth,
                        "pid_namespace": os.readlink("/proc/self/ns/pid"), "uid": os.getuid(),
                        "membership": f"/{receipt['unit']}/child",
                    }]
                assert observation["members"] == expected_members
                directory = cgroup_root / receipt["unit"]
                assert (directory / "cgroup.kill").read_text() == ""
                assert (directory / "cgroup.freeze").read_text() == "0\n"
            if outcome in {"missing job", "job manager changed", "lost reply", "attempt changed"}:
                assert "job" not in receipt
            if outcome == "job failed":
                assert receipt["job"] == {
                    **receipt["expected_manager"], "unit": receipt["unit"],
                    "path": "/org/freedesktop/systemd1/job/17", "result": "failed",
                    "attempt_id": receipt["attempt_id"],
                }
            if outcome in {"cgroup changed", "refused", "launcher exited after job", *_REFUSED_EVENT_READS}:
                assert receipt["job"]["path"] == "/org/freedesktop/systemd1/job/17"
                assert receipt["job"]["attempt_id"] == receipt["attempt_id"]
        assert record_file.stat().st_mode & 0o777 == 0o600
    assert not stops
    assert not _open_scope_files(cgroup_root)


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("fate", ["dead", "reused", "no pid"])
def test_checkpoint_keeps_scoped_attempt_without_signalling(monkeypatch, tmp_path, fate):
    checkpoint = tmp_path / "processes.json"
    entry = {
        "session_id": "proc_fixture",
        "scope_placement_id": "f" * 32,
        "systemd_unit": "hermes-worker-proc_fixture.scope",
        "pid": None if fate == "no pid" else 12345,
    }
    checkpoint.write_text(json.dumps([entry]))
    registry = process_registry.ProcessRegistry()
    stops = []
    monkeypatch.setattr(process_registry, "_checkpoint_path", lambda: checkpoint)
    monkeypatch.setattr(process_registry, "_stop_systemd_unit", lambda name: stops.append(name) or True)
    monkeypatch.setattr(registry, "_detached_host_fate", lambda *args: fate)

    assert registry.recover_from_checkpoint() == 0
    assert not stops, "recovery stopped a scope by name"
    assert json.loads(checkpoint.read_text()) == [entry]
    registry._write_checkpoint()
    assert json.loads(checkpoint.read_text()) == [entry]


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("change", ["none", "new handle", "other boot", "symlink parent",
                                     "no checkpoint", "bad checkpoint", "intent only",
                                     "completed job", "unreadable subtree", "population changed", "late placement",
                                     "closed request", "closed request new handle", "closed request missing scope",
                                     "closed request population changed",
                                     "busy checkpoint", "busy standalone", "missing lock",
                                     "replaced checkpoint inventory", "replaced standalone inventory"])
def test_checkpoint_observes_only_the_original_scope(monkeypatch, tmp_path, caplog, change):
    attempt = "a" * 32
    unit = "hermes-worker-proc_fixture.scope"
    entry = {"session_id": "proc_fixture", "scope_placement_id": attempt, "systemd_unit": unit}
    checkpoint = tmp_path / "processes.json"
    standalone = {"no checkpoint", "intent only", "busy standalone", "missing lock", "replaced standalone inventory"}
    checkpoint_bytes = None if change in standalone else (
        "{" if change == "bad checkpoint" else json.dumps([entry]))
    if checkpoint_bytes is not None:
        checkpoint.write_text(checkpoint_bytes)
    records = tmp_path / "work-scope-placements"
    moved = tmp_path / "saved-placements"
    replaced = change.startswith("replaced ")
    with ExitStack() as files:
        work_scope_placement._lock_background_admission(records, files)
    if replaced:
        records.rename(moved)
        records.mkdir()
    root = tmp_path / "cgroups"
    parent = root / "work.slice"
    scope = parent / unit
    scope.mkdir(parents=True)
    (scope / "cgroup.type").write_text("domain\n")
    (scope / "cgroup.events").write_text("populated 0\nfrozen 0\n")
    (scope / "cgroup.procs").write_text("")
    st = scope.stat()
    handle = {"mount_id": 12, "handle_type": 254, "handle": "0100000000000000"}
    wrong_handle = change in {"new handle", "closed request new handle"}
    saved_handle = {**handle, "handle": "0200000000000000"} if wrong_handle else handle
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    data = {
        "version": 1, "attempt_id": attempt, "session_id": "proc_fixture", "role": "background_tool",
        "unit": unit, "state": "unresolved", "boot_id": "other" if change == "other boot" else boot,
        "original_cgroup": {"identity": {
            "device": st.st_dev, "inode": st.st_ino, "file_handle": saved_handle,
            "membership": f"/work.slice/{unit}",
        }},
    }
    receipt = records / f"{attempt}.json"
    deferred = change in {"busy checkpoint", "busy standalone", "missing lock"}
    if deferred or change == "late placement":
        data["drain_pending"] = True
    closed_request = change.startswith("closed request")
    if deferred or closed_request or change in {"completed job", "unreadable subtree", "population changed"}:
        manager = {"bus_id": "bus-fixture", "owner": ":1.7"}
        data["expected_manager"] = manager
        data["job"] = {**manager, "unit": unit, "attempt_id": attempt,
                       "path": "/org/freedesktop/systemd1/job/17", "result": "done"}
    if closed_request:
        data.update(request_may_have_run=True, drain_pending=True, placement_request_closed="job done")
    if change == "closed request missing scope":
        scope.rename(parent / "removed.scope")
    if change == "unreadable subtree":
        (scope / "child").mkdir()  # A sample of the root alone is not enough.

    if change == "intent only":
        del data["original_cgroup"]
    receipt.write_text(json.dumps(data))
    if change == "symlink parent":
        moved = root / "moved.slice"
        parent.rename(moved)
        parent.symlink_to(moved, target_is_directory=True)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(process_registry, "_checkpoint_path", lambda: checkpoint)
    monkeypatch.setattr(work_scope, "_CGROUP_ROOT", root)
    reads = 0

    def read_handle(fd):
        nonlocal reads
        reads += 1
        if change in {"population changed", "closed request population changed"} and reads == 2:
            (scope / "cgroup.events").write_text("populated 1\nfrozen 0\n")
        return handle

    monkeypatch.setattr(work_scope, "_cgroup_file_handle", read_handle)
    named_stops = []
    monkeypatch.setattr(process_registry, "_stop_systemd_unit", lambda name: named_stops.append(name))

    lock_path = receipt.with_suffix(".lock")
    with ExitStack() as files, caplog.at_level("INFO", logger="tools.work_scope_placement"):
        if change != "missing lock":
            lock = files.enter_context(lock_path.open("xb"))
            if deferred:
                work_scope_placement.fcntl.flock(lock.fileno(), work_scope_placement.fcntl.LOCK_EX)
        assert process_registry.ProcessRegistry().recover_from_checkpoint() == 0

    if deferred or replaced:
        assert reads == 0, "recovery read the cgroup without the original inventory and attempt locks"
        assert not any("manager job" in msg for msg in caplog.messages)
        assert lock_path.exists() == (change != "missing lock")
    closed_empty = "original cgroup observed empty after placement request closed; checkpoint retained"
    expected = {
        "none": "original cgroup observed empty; manager job outcome unknown; checkpoint retained",
        "no checkpoint": "original cgroup observed empty; manager job outcome unknown; checkpoint retained",
        "bad checkpoint": "original cgroup observed empty; manager job outcome unknown; checkpoint retained",
        "late placement": "original cgroup observed empty; manager job outcome unknown; checkpoint retained",
        "completed job": "original cgroup observed empty; admission closure unproved; checkpoint retained",
        "closed request": closed_empty,
    }.get(change, "original cgroup observation unknown; checkpoint retained")
    if not (replaced and checkpoint_bytes is None):
        assert sum(attempt in msg and expected in msg for msg in caplog.messages) == 1
    if change != "closed request":
        assert not any(closed_empty in msg for msg in caplog.messages)
    if replaced:
        assert not (records / "admission.lock").exists()
        assert (moved / "admission.lock").is_file()
    assert not named_stops
    if checkpoint_bytes is None:
        assert not checkpoint.exists()
    elif change == "bad checkpoint":
        assert checkpoint.read_text() == checkpoint_bytes
    else:
        assert json.loads(checkpoint.read_text()) == [entry]
    assert json.loads(receipt.read_text()) == data
    if change == "late placement" or closed_request:
        if change == "late placement":
            # A delayed manager effect can arrive after even a stable empty read.
            (scope / "cgroup.events").write_text("populated 1\nfrozen 0\n")
        with pytest.raises(OSError, match="previous background scope placement is unresolved"):
            work_scope_placement.spawn_verified_background(
                "replacement.scope", "replacement", ["unused"], 64, "unused",
                lambda *args, **kwargs: pytest.fail("replacement reached spawn"), {}, {},
            )
        _assert_held_scope_unchanged(change, unit, receipt, data)


def _assert_held_scope_unchanged(change, unit, receipt, data):
    if change == "closed request":
        _assert_workers_cannot_enter_retained_scope(unit)
    assert json.loads(receipt.read_text()) == data


def _assert_workers_cannot_enter_retained_scope(unit):
    dispatch = process_registry.GatewayChildDispatch(
        "scoped", ["systemd-run", "--unit", unit.removesuffix(".scope"),
                   "--property", "MemoryMax=64", "--", "worker"],
    )

    def no_spawn(*_args, **_kwargs):
        pytest.fail("worker reached spawn while the original scope was on hold")

    env = {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/unused"}
    for options in ({}, {"cron_execution_id": "execution"}, {"kanban_placement": object()}):
        with pytest.raises(process_registry.RestartSafeScopeUnavailable) as exc:
            dispatch.spawn(no_spawn, env=env, **options)
        assert "previous background scope placement is unresolved" in str(exc.value.__cause__)


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("change", ["none", "missing job", "wrong attempt", "wrong owner",
                                     "wrong unit", "wrong bus", "bad path", "no result",
                                     "not sent", "may have sent", "job despite no send", "bad request record",
                                     "rejected", "rejection wrong attempt", "rejection wrong owner",
                                     "rejection wrong bus", "rejection wrong unit", "rejection malformed",
                                     "rejection without send record", "rejection despite no send",
                                     "rejection with job", "rejection with cgroup", "rejection with placement",
                                     "rejection after placement"])
def test_recovery_checks_saved_job_without_retrying(monkeypatch, tmp_path, caplog, change):
    attempt = "a" * 32
    unit = "hermes-worker-proc_fixture.scope"
    manager = {"bus_id": "bus-fixture", "owner": ":1.7"}
    data = {
        "version": 1, "attempt_id": attempt, "session_id": "proc_fixture", "role": "background_tool",
        "unit": unit, "state": "unresolved",
        "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        "expected_manager": manager,
    }
    has_rejection = change == "rejected" or change.startswith("rejection ")
    if has_rejection:
        rejection = {**manager, "unit": unit, "attempt_id": attempt}
        rejection.update({
            "rejection wrong attempt": {"attempt_id": "b" * 32}, "rejection wrong owner": {"owner": ":1.8"},
            "rejection wrong bus": {"bus_id": "other-bus"}, "rejection wrong unit": {"unit": "other.scope"},
        }.get(change, {}))
        data["manager_rejection"] = [] if change == "rejection malformed" else rejection
        if change != "rejection without send record":
            data["request_may_have_run"] = change != "rejection despite no send"
        if change == "rejection with cgroup":
            data["original_cgroup"] = {"identity": {}}
        if change == "rejection with placement":
            data["placement"] = {}
        if change == "rejection after placement":
            data["state"] = "verified"
    if (not has_rejection and change not in {"missing job", "not sent", "may have sent"}) or change == "rejection with job":
        job = {**manager, "unit": unit, "attempt_id": attempt,
               "path": "/org/freedesktop/systemd1/job/17", "result": "done"}
        job.update({
            "wrong attempt": {"attempt_id": "b" * 32}, "wrong owner": {"owner": ":1.8"},
            "wrong unit": {"unit": "other.scope"}, "wrong bus": {"bus_id": "other-bus"},
            "bad path": {"path": "/other/job/17"}, "no result": {"result": None},
        }.get(change, {}))
        data["job"] = job
    if change in {"not sent", "job despite no send", "bad request record", "may have sent"}:
        data["request_may_have_run"] = {"bad request record": 0, "may have sent": True}.get(change, False)
    receipt = tmp_path / "work-scope-placements" / f"{attempt}.json"
    with ExitStack() as files:
        work_scope_placement._lock_background_admission(receipt.parent, files)
    receipt.write_text(json.dumps(data))
    receipt.with_suffix(".lock").touch()
    checkpoint = tmp_path / "processes.json"
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(process_registry, "_checkpoint_path", lambda: checkpoint)

    def unexpected_operation(*args, **kwargs):
        pytest.fail("recovery must not contact systemd")

    monkeypatch.setattr(process_registry, "_stop_systemd_unit", unexpected_operation)
    monkeypatch.setattr(work_scope_placement, "ScopeBus", unexpected_operation)
    with caplog.at_level("INFO", logger="tools.work_scope_placement"):
        assert process_registry.ProcessRegistry().recover_from_checkpoint() == 0

    expected = {
        "none": "manager job done",
        "not sent": "launcher was not authorized to request placement",
        "job despite no send": "request record conflicts with placement evidence",
        "bad request record": "request record is invalid",
    }.get(change, "manager job outcome unknown")
    if has_rejection:
        expected = {
            "rejected": "manager rejected placement; admission closure unproved",
            "rejection despite no send": "request record conflicts with placement evidence",
        }.get(change, "manager rejection record is invalid or conflicts with placement evidence")
    assert any(attempt in msg and expected in msg and "checkpoint retained" in msg for msg in caplog.messages)
    assert any("original cgroup observation unknown" in msg for msg in caplog.messages) == (
        not has_rejection and change not in {"not sent", "job despite no send", "bad request record"}
    )
    assert not checkpoint.exists()
    assert json.loads(receipt.read_text()) == data


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("case,closed", [
    ("not sent", "not sent"), ("job done", "job done"),
    ("job failed", None), ("wrong attempt", None), ("wrong manager", None),
    ("manager rejected", None), ("job and rejection", None), ("job despite no send", None),
    ("wrong closure", None), ("no drain request", None),
])
def test_recovery_checks_stop_receipt(monkeypatch, tmp_path, caplog, case, closed):
    attempt = "a" * 32
    unit = "hermes-worker-proc_fixture.scope"
    manager = {"bus_id": "bus-fixture", "owner": ":1.7"}
    binding = {**manager, "attempt_id": attempt, "unit": unit}
    data = {
        "version": 1, "attempt_id": attempt, "session_id": "proc_fixture",
        "unit": unit, "state": "unresolved", "role": "background_tool",
        "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        "expected_manager": manager, "request_may_have_run": case not in {"not sent", "job despite no send"},
    }
    if case not in {"not sent", "manager rejected"}:
        data["job"] = {**binding, "path": "/org/freedesktop/systemd1/job/17", "result": "done"}
        data["job"].update({
            "job failed": {"result": "failed"}, "wrong attempt": {"attempt_id": "b" * 32},
            "wrong manager": {"owner": ":1.8"},
        }.get(case, {}))
    if case in {"manager rejected", "job and rejection"}:
        data["manager_rejection"] = binding

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    receipt = tmp_path / "work-scope-placements" / f"{attempt}.json"
    with ExitStack() as files:
        work_scope_placement._lock_background_admission(receipt.parent, files)
    receipt.with_suffix(".lock").touch()
    receipt.write_text(json.dumps(data))

    def unexpected_operation(*args, **kwargs):
        pytest.fail("Stop and recovery must not contact systemd")

    checkpoint = tmp_path / "processes.json"
    monkeypatch.setattr(process_registry, "_checkpoint_path", lambda: checkpoint)
    monkeypatch.setattr(process_registry, "_stop_systemd_unit", unexpected_operation)
    monkeypatch.setattr(work_scope_placement, "ScopeBus", unexpected_operation)

    if case not in {"wrong closure", "no drain request"}:
        work_scope_placement.request_background_drain(attempt, "proc_fixture", unit)
        data["drain_pending"] = True
        if closed:
            data["placement_request_closed"] = closed
        assert json.loads(receipt.read_bytes()) == data

    if not closed:
        # A closure label alone cannot substitute for the underlying evidence.
        if case == "wrong closure":
            data["drain_pending"] = True
        data["placement_request_closed"] = "not sent" if case == "wrong closure" else "job done"
        receipt.write_text(json.dumps(data))
    saved = receipt.read_bytes()

    with caplog.at_level("INFO", logger="tools.work_scope_placement"):
        assert process_registry.ProcessRegistry().recover_from_checkpoint() == 0
    message = (f"placement request closed ({closed}); checkpoint retained" if closed
               else "placement closure record is invalid; checkpoint retained")
    assert any(attempt in msg and message in msg for msg in caplog.messages)
    assert receipt.read_bytes() == saved
    assert not checkpoint.exists()
    with pytest.raises(OSError, match="previous background scope placement is unresolved"):
        work_scope_placement.spawn_verified_background(
            "replacement.scope", "replacement", ["unused"], 64, "unused",
            lambda *args, **kwargs: pytest.fail("replacement reached spawn"), {}, {},
        )
