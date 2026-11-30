"""Exercise the scope request on a private D-Bus broker and substitute manager."""

import os
import select
import shutil
import subprocess
import time
import uuid
from contextlib import ExitStack
from pathlib import Path

import pytest

from tools.work_scope_bus import ScopeRequestRejected, request_scope_job


def _line(proc):
    assert proc.stdout is not None
    assert select.select([proc.stdout], [], [], 15)[0], "private bus fixture did not respond"
    line = proc.stdout.readline().decode().strip()
    assert line, "private bus fixture exited"
    return line


def _reap(proc):
    if proc.poll() is None:
        proc.terminate()
    proc.communicate(timeout=5)


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("case", [
    "done", "late signal", "other job", "other unit", "failed", "wrong sender", "wrong bus", "wrong manager",
    "rejected", "no reply", "manager left",
])
def test_scope_request_needs_the_matching_finished_job(case):
    daemon = shutil.which("dbus-daemon")
    python = Path("/usr/bin/python3")
    if daemon is None or not python.exists() or not Path("/usr/lib/python3/dist-packages/gi").exists():
        pytest.skip("private bus fixture needs dbus-daemon and system Python Gio")
    assert daemon is not None
    with ExitStack() as cleanup:
        address_arg = f"--address=unix:abstract=hermes-job-test-{uuid.uuid4().hex}"
        broker = subprocess.Popen(
            [daemon, "--session", "--nofork", "--print-address=1", address_arg],
            stdout=subprocess.PIPE, bufsize=0,
        )
        cleanup.callback(_reap, broker)
        address = _line(broker)
        peer = subprocess.Popen(
            [str(python), str(Path(__file__).with_name("work_scope_bus_peer.py")), case],
            env={**os.environ, "DBUS_SESSION_BUS_ADDRESS": address}, stdout=subprocess.PIPE, bufsize=0,
        )
        cleanup.callback(_reap, peer)
        bus_id, owner = _line(peer).split()
        args = (address, "0" * 32 if case == "wrong bus" else bus_id,
                ":1.999" if case == "wrong manager" else owner, "test.scope", 67108864, time.monotonic() + 2)
        if case in {"done", "late signal", "failed"}:
            assert request_scope_job(*args) == ("/org/freedesktop/systemd1/job/17", "failed" if case == "failed" else "done")
        elif case in {"rejected", "no reply", "manager left"}:
            with pytest.raises(OSError) as exc:
                request_scope_job(*args)
            assert isinstance(exc.value, ScopeRequestRejected) == (case == "rejected")
        else:
            expected = {
                "wrong bus": "identity", "wrong manager": "identity", "other job": "timed out",
                "other unit": "timed out", "wrong sender": "timed out",
            }
            with pytest.raises(OSError, match=expected[case]):
                request_scope_job(*args)
        if case not in {"wrong bus", "wrong manager"}:
            assert _line(peer) == "request"
        assert peer.stdout is not None
        if case != "manager left":
            assert not select.select([peer.stdout], [], [], 0)[0], "unexpected extra request"
