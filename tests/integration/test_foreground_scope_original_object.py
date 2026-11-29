"""WRI-2592 native acceptance; never run this workload on a serving host.

The VM operator opts in with a root-owned /run/hermes-foreground-scope-test
containing '<boot-id> <test-uid>' for this disposable boot and unprivileged
account. The marker deliberately does not survive a reboot or the VM's teardown.
"""

from contextlib import ExitStack, contextmanager
import errno
import json
import os
import select
import shlex
import signal
import stat
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from tests.waiting import wait_until
from tools import foreground_scope, process_registry
from tools.environments import base
from tools.terminal_tool import terminal_tool
from tools.terminal_tool_lifecycle import cleanup_vm

pytestmark = pytest.mark.platforms("linux")


@pytest.fixture
def disposable_vm(tmp_path, monkeypatch):
    marker = Path("/run/hermes-foreground-scope-test")
    try:
        details = marker.lstat()
    except FileNotFoundError:
        raise pytest.skip.Exception("native scope acceptance requires a disposable VM authorization marker")
    assert stat.S_ISREG(details.st_mode) and details.st_uid == 0 and not details.st_mode & 0o022
    uid = os.getuid()
    assert uid != 0 and os.geteuid() == uid, "native acceptance must use an unprivileged account"
    boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    assert marker.read_text().split() == [boot_id, str(uid)], "marker is not for this boot and user"
    assert Path("/sys/fs/cgroup/cgroup.controllers").is_file(), "unified cgroup v2 required"
    assert process_registry._systemd_run_user_scope_available(), "test account needs a working user manager"

    monkeypatch.setenv("TERMINAL_ENV", "local")
    monkeypatch.setenv("TERMINAL_CWD", str(tmp_path))
    monkeypatch.setenv("_HERMES_GATEWAY", "1")
    monkeypatch.setenv("HERMES_SUPERVISED_CHILD", "1")
    monkeypatch.setenv("INVOCATION_ID", "test-supervisor")
    monkeypatch.setattr("agent.runtime_session_store._worker_process", True)
    # Enable only the test process's settings reader, not any persisted config.
    monkeypatch.setattr(foreground_scope, "read_raw_config_readonly", lambda: {
        "terminal": {"foreground_scope": {"enabled": True}},
    })
    task = f"scope-vm-{uuid.uuid4().hex}"
    try:
        yield task
    finally:
        cleanup_vm(task)


def _process_birth(pid):
    fields = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()
    return int(fields[19])


@pytest.fixture
def sibling(disposable_vm):
    # A new process outside the scope that can answer a fresh challenge.
    script = "import sys\nfor line in sys.stdin: print(line.strip(), flush=True)"
    with subprocess.Popen([sys.executable, "-u", "-c", script], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, start_new_session=True) as proc:
        assert proc.stdin is not None and proc.stdout is not None
        try:
            yield proc
        finally:
            proc.stdin.close()
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=5)


def _responsive(proc, challenge):
    assert proc.stdin is not None and proc.stdout is not None
    proc.stdin.write(challenge + b"\n")
    proc.stdin.flush()
    assert select.select([proc.stdout], [], [], 5)[0], "sibling did not answer"
    assert proc.stdout.readline() == challenge + b"\n"


def _original_empty(directory, events):
    try:
        if b"populated 0" in os.pread(events, 4096, 0).splitlines():
            return True
    except OSError:
        # An invalidated events descriptor is not success by itself.
        pass
    try:
        directory.stat()
    except FileNotFoundError:
        return True
    return False


@contextmanager
def _owned_pidfd(pid, birth):
    fd = os.pidfd_open(pid)
    try:
        assert _process_birth(pid) == birth
        try:
            yield fd
        finally:
            if not select.select([fd], [], [], 0)[0]:
                try:
                    signal.pidfd_send_signal(fd, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                assert select.select([fd], [], [], 5)[0], "fixture descendant did not exit"
    finally:
        os.close(fd)


@pytest.fixture
def original_tree(disposable_vm, tmp_path, monkeypatch):
    ready = tmp_path / "ready.json"
    # The fixture child has a separate session and a bounded lifetime even if
    # the terminal itself cannot clean up. Publish readiness atomically.
    payload = tmp_path / "owned_tree.py"
    payload.write_text(
        "import json, subprocess, sys\n"
        "from pathlib import Path\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], "
        "start_new_session=True)\n"
        "raw = Path(f'/proc/{child.pid}/stat').read_text().rpartition(')')[2].split()\n"
        "group = Path(f'/proc/{child.pid}/cgroup').read_text().strip().removeprefix('0::')\n"
        "ready = Path(sys.argv[1])\n"
        "staging = ready.with_suffix('.tmp')\n"
        "staging.write_text(json.dumps([child.pid, int(raw[19]), group]))\n"
        "staging.replace(ready)\n"
        "sys.exit(child.wait(timeout=35))\n"
    )
    monkeypatch.setattr(base, "consume_yield", lambda _: ready.is_file())

    command = shlex.join([sys.executable, str(payload), str(ready)])
    yielded = json.loads(terminal_tool(command=command, timeout=15, task_id=disposable_vm))
    assert yielded["status"] == "yielded_to_background", yielded
    pid, birth, group = json.loads(ready.read_text())
    assert group.startswith("/") and Path(group).name.startswith("hermes-worker-fg-")
    assert Path(group).suffix == ".scope" and ".." not in Path(group).parts
    assert _process_birth(pid) == birth
    with _owned_pidfd(pid, birth) as child_fd:
        assert os.getsid(pid) == pid, "child must be outside the cooperative process group"
        directory = Path("/sys/fs/cgroup") / group.lstrip("/")
        with (directory / "cgroup.events").open("rb") as events:
            assert b"populated 1" in events.read().splitlines()
            yield yielded["session_id"], pid, child_fd, directory, events.fileno()


def test_yielded_stop_drains_the_original_tree(original_tree, sibling):
    session_id, _, child_fd, directory, events = original_tree
    sibling_birth = _process_birth(sibling.pid)
    _responsive(sibling, b"before")
    result = process_registry.process_registry.kill_process(session_id)
    assert result["status"] == "killed", result
    assert select.select([child_fd], [], [], 5)[0], "the original descendant did not exit"
    assert wait_until(lambda: _original_empty(directory, events), timeout=5)
    assert _process_birth(sibling.pid) == sibling_birth
    _responsive(sibling, b"after")


def test_stale_original_control_cannot_kill_same_name_replacement(original_tree, monkeypatch):
    session_id, child, child_fd, directory, _ = original_tree
    unit = directory.name
    env = process_registry.systemd_user_bus_env(os.environ.copy())
    old = foreground_scope._read_placement(child, unit, env)
    real_write = foreground_scope._write_control
    stale_errors = []
    replacement = None
    birth = None

    with ExitStack() as fixture:
        def replace_before_write(fd, value):
            nonlocal replacement, birth
            if value != b"1" or Path(os.readlink(f"/proc/self/fd/{fd}")).name != "cgroup.kill":
                return real_write(fd, value)

            # Fixture, not product cleanup: empty the verified old object, then
            # wait for systemd to remove it before creating the exact same name.
            real_write(fd, value)
            assert select.select([child_fd], [], [], 5)[0]
            assert wait_until(lambda: not directory.exists(), timeout=5)
            script = "import signal, sys\nsignal.alarm(30)\nfor line in sys.stdin: print(line.strip(), flush=True)"
            replacement = fixture.enter_context(subprocess.Popen(
                ["systemd-run", "--user", "--scope", "--quiet", "--collect", "--unit", unit,
                 "--", sys.executable, "-u", "-c", script], env=env, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, start_new_session=True,
            ))
            fixture.callback(_finish_fixture_process, replacement)
            _responsive(replacement, b"replacement-ready")
            birth = _process_birth(replacement.pid)
            current = foreground_scope._read_placement(replacement.pid, unit, env)
            assert current[2] == old[2] and current[3] != old[3] and current[4] != old[4]
            try:
                real_write(fd, value)
            except OSError as error:
                stale_errors.append(error.errno)
                raise

        with monkeypatch.context() as race:
            race.setattr(foreground_scope, "_write_control", replace_before_write)
            result = process_registry.process_registry.kill_process(session_id)
        assert result["status"] == "error" and "Cleanup incomplete" in result["error"], result
        assert stale_errors, "the stale original descriptor must have reached the kernel and failed"
        assert replacement is not None and _process_birth(replacement.pid) == birth
        _responsive(replacement, b"survived-stale-write")


def test_unwritable_original_control_refuses_stop_and_thaws(original_tree, monkeypatch):
    session_id, _, child_fd, directory, events = original_tree
    real_write = foreground_scope._write_control
    rejected = []

    # Inject fault at the syscall boundary without changing cgroup ownership
    # or permissions. Linux must reject writes through this path-only FD.
    with ExitStack() as files:
        no_write = os.open(directory / "cgroup.kill", os.O_PATH | os.O_CLOEXEC)
        files.callback(os.close, no_write)

        def refuse_control(fd, value):
            if value != b"1" or Path(os.readlink(f"/proc/self/fd/{fd}")).name != "cgroup.kill":
                return real_write(fd, value)
            assert os.path.samestat(os.fstat(no_write), os.fstat(fd))
            try:
                real_write(no_write, value)
            except OSError as error:
                rejected.append(error.errno)
                raise

        with monkeypatch.context() as denied:
            denied.setattr(foreground_scope, "_write_control", refuse_control)
            denied.setattr(process_registry, "_stop_systemd_unit", lambda *_: pytest.fail("name-based stop"))
            result = process_registry.process_registry.kill_process(session_id)
        assert result["status"] == "error" and "stop control write failed" in result["error"], result
        assert rejected == [errno.EBADF]
        assert wait_until(lambda: b"frozen 0" in os.pread(events, 4096, 0).splitlines(), timeout=5)
        assert not select.select([child_fd], [], [], 0)[0], "refusal must leave the descendant alive"


@pytest.mark.parametrize("fault", ["missing-freeze", "object-id-mismatch"])
def test_native_admission_holds_without_original_controls_or_identity(disposable_vm, tmp_path, monkeypatch, fault):
    marker = tmp_path / "payload-ran"
    seen = []

    if fault == "missing-freeze":
        real_open = os.open

        def open_without_freeze(path, flags, *args, **kwargs):
            if path == "cgroup.freeze" and kwargs.get("dir_fd") is not None:
                seen.append(path)
                raise FileNotFoundError(errno.ENOENT, "fixture: missing cgroup.freeze")
            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(os, "open", open_without_freeze)
    else:
        real_handle = foreground_scope._kernel_handle

        def different_handle(fd):
            mount, generation = real_handle(fd)
            seen.append(generation)
            return mount, generation ^ 1

        monkeypatch.setattr(foreground_scope, "_kernel_handle", different_handle)

    monkeypatch.setattr(foreground_scope, "_write_control", lambda *_: pytest.fail("scope control write"))
    monkeypatch.setattr(process_registry, "_stop_systemd_unit", lambda *_: pytest.fail("name-based stop"))
    command = shlex.join([sys.executable, "-c", "from pathlib import Path; import sys; Path(sys.argv[1]).touch()",
                          str(marker)])
    result = json.loads(terminal_tool(command=command, timeout=15, task_id=disposable_vm))
    assert seen, "test did not reach the kernel admission boundary"
    assert result["exit_code"] == 125 and not marker.exists(), result


def _finish_fixture_process(proc):
    if proc.poll() is None:
        proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def test_successor_without_original_descriptor_holds_live_tree(original_tree):
    session_id, _, child_fd, _, events = original_tree
    # A fresh interpreter sees the checkpoint but none of the owner's
    # control FDs. Keep the fixture parent alive for independent cleanup.
    script = """
import json, sys
from tools.process_registry import ProcessRegistry
successor = ProcessRegistry()
assert successor.recover_from_checkpoint() >= 1
assert successor.get(sys.argv[1]) is not None
print(json.dumps(successor.kill_process(sys.argv[1])))
"""
    successor = subprocess.run([sys.executable, "-c", script, session_id],
                               capture_output=True, text=True, check=True, timeout=10)
    result = json.loads(successor.stdout)
    assert result["status"] == "error" and "original scope handle unavailable" in result["error"], result
    assert b"populated 1" in os.pread(events, 4096, 0).splitlines()
    assert not select.select([child_fd], [], [], 0)[0]
