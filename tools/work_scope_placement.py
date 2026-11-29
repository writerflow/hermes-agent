"""Write-ahead records for held work-scope placement."""

from __future__ import annotations

import json
import logging
import os
import re
import select
import socket
import time
import uuid
from contextlib import ExitStack
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import BinaryIO

from hermes_constants import get_routing_process_hermes_home
from tools import work_scope
from tools.work_scope import ScopeBus, before_scope_payload, read_cgroup_member_handle
from utils.files import atomic_write_text

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ScopeControls:
    directory: int
    events: int
    kill: int
    freeze: int
    _files: ExitStack

    @classmethod
    def pin(cls, fd: int, files: ExitStack) -> ScopeControls:
        def open_file(name: str, mode: int) -> int:
            control = os.open(name, mode | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            files.callback(os.close, control)
            return control

        kind = os.open("cgroup.type", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
        try:
            if os.read(kind, 64).strip() != b"domain":
                raise OSError("scope is not a domain cgroup")
        finally:
            os.close(kind)
        directory = os.dup(fd)
        files.callback(os.close, directory)
        events = open_file("cgroup.events", os.O_RDONLY)
        kill = open_file("cgroup.kill", os.O_WRONLY)
        freeze = open_file("cgroup.freeze", os.O_WRONLY)
        return cls(directory, events, kill, freeze, files)

    def populated(self) -> bool:
        """Read recursive population from the pinned object, not its path."""
        rows = [row.split() for row in os.pread(self.events, 4096, 0).splitlines()]
        state = {key: [row[1:] for row in rows if row and row[0] == key]
                 for key in (b"populated", b"frozen")}
        if any(values not in ([[b"0"]], [[b"1"]]) for values in state.values()):
            raise OSError("scope events were unreadable")
        return state[b"populated"] == [[b"1"]]

    def close(self) -> None:
        self._files.close()


def release_scope_controls(session) -> None:
    with session._lock:
        controls, session._scope_controls = session._scope_controls, None
    if controls is not None:
        controls.close()


def _live_child_birth(pid: int) -> int:
    proc = Path(f"/proc/{pid}")
    stat = (proc / "stat").read_text(encoding="utf-8-sig", errors="replace").rsplit(")", 1)[1].split()
    # The private gate's peer must still be our child, not a reused PID.
    if int(stat[1]) != os.getpid() or stat[0] in {"Z", "X"}:
        raise OSError("scope launcher is not a live child")
    return int(stat[19])


def verify_background_birth(pid: int, birth: int) -> None:
    """Check the held child again after the launcher reports placement."""
    if _live_child_birth(pid) != birth:
        raise OSError("scope launcher birth changed before release")


def _launcher_identity(proc: Path) -> dict:
    return {
        "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip(),
        "pid_namespace": os.readlink(proc / "ns/pid"),
        "uid": proc.stat().st_uid,
    }


def _verify_launcher_identity(proc: Path, data: dict) -> None:
    if any(data[key] != value for key, value in _launcher_identity(proc).items()):
        raise OSError("scope launcher identity changed")
    verify_background_birth(data["pid"], data["start_time"])


def record_background_intent(pid: int, unit: str, session_id: str, bus: ScopeBus, attempt: str) -> tuple[Path, dict]:
    """Persist the held child's origin before it requests placement."""
    proc = Path(f"/proc/{pid}")
    birth = _live_child_birth(pid)
    origin = _unified_membership(proc)

    data = {
        "version": 1,
        "attempt_id": attempt,
        "state": "unresolved",
        "role": "background_tool",
        "session_id": session_id,
        "unit": unit,
        **_launcher_identity(proc),
        "pid": pid,
        "start_time": birth,
        "origin_cgroup": origin,
        "origin_handle": read_cgroup_member_handle(origin, pid),
        "expected_manager": {"bus_id": bus.bus_id, "owner": bus.owner},
    }
    path = get_routing_process_hermes_home() / "work-scope-placements" / f"{attempt}.json"
    _save_placement(path, data)
    return path, data


def verify_background_origin(intent: tuple[Path, dict]) -> None:
    _, data = intent
    pid = data["pid"]
    proc = Path(f"/proc/{pid}")
    origin = _unified_membership(proc)
    if origin != data["origin_cgroup"] or read_cgroup_member_handle(origin, pid) != data["origin_handle"]:
        raise OSError("scope launcher source cgroup changed before placement")
    _verify_launcher_identity(proc, data)


def _unified_membership(proc: Path) -> str:
    membership, = (line[3:] for line in (proc / "cgroup").read_text(encoding="utf-8-sig").splitlines()
                   if line.startswith("0::/"))
    return membership


def _save_placement(path: Path, data: dict) -> None:
    atomic_write_text(path, json.dumps(data), mode=0o600)
    # The normal utility's directory fsync is best effort. Here a failed
    # fsync must keep the gate closed, including on the first mkdir.
    for parent in (path.parent, path.parent.parent):
        fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _read_attempt_report(stream: BinaryIO, attempt: str) -> dict:
    report = stream.readline(8192)
    if not report.endswith(b"\n"):
        raise OSError("launcher did not confirm placement")
    message = json.loads(report)
    if not isinstance(message, dict) or message.get("attempt_id") != attempt:
        raise OSError("launcher reported a different placement attempt")
    return message


def _record_completed_job(intent: tuple[Path, dict], stream: BinaryIO) -> tuple[Path, dict]:
    path, data = intent
    message = _read_attempt_report(stream, data["attempt_id"])
    job = message.get("job")
    if (not isinstance(job, dict) or not isinstance(job.get("path"), str)
            or not re.fullmatch(r"/org/freedesktop/systemd1/job/[0-9]+", job["path"])
            or job != {**data["expected_manager"], "unit": data["unit"], "path": job["path"], "result": "done"}):
        raise OSError("launcher did not report the matching completed scope job")
    # Preserve the matched job even if independent membership verification fails.
    data = {**data, "job": job}
    _save_placement(path, data)
    return path, data


def verify_background_placement(
    intent: tuple[Path, dict], control: socket.socket, bus: ScopeBus,
    files: ExitStack, poller,
) -> ScopeControls:
    with control.makefile("rb") as stream:
        path, data = _record_completed_job(intent, stream)
        remaining = bus.deadline - time.monotonic()
        if remaining <= 0:
            raise OSError("scope launch deadline expired")
        control.settimeout(remaining)
        message = _read_attempt_report(stream, data["attempt_id"])
    pid, birth = data["pid"], data["start_time"]
    verify_background_birth(pid, birth)
    proc = Path(f"/proc/{pid}")
    membership = _unified_membership(proc)

    controls: ScopeControls | None = None

    def pin_controls(fd: int) -> None:
        nonlocal controls
        controls = ScopeControls.pin(fd, files)

    placement = asdict(bus.verify_scope(data["unit"], membership, pid=pid, require_handle=True,
                                       pin_controls=pin_controls))
    if controls is None:
        raise OSError("scope controls were not pinned")
    if message.get("placement") != placement:
        raise OSError("owner and launcher scope observations differed")
    _verify_launcher_identity(proc, data)
    if not controls.populated():
        raise OSError("scope events did not show the held child")
    # Keep the identity and recursive population snapshot if the release fails.
    # This is historical evidence, not a drain or member-ownership check.
    data = {**data, "original_cgroup": {"identity": placement, "populated": True}}
    _save_placement(path, data)
    _release_background(path, data, control, controls, bus.deadline, poller)
    return controls


def _release_background(path, data, control, controls, deadline, poller) -> None:
    # This records launch-time placement, not a durable handle for cleanup.
    placement = data["original_cgroup"]["identity"]
    try:
        _save_placement(path, {**data, "state": "verified", "placement": placement})
        _verify_launcher_identity(Path(f"/proc/{data['pid']}"), data)
        if poller.poll(0) or time.monotonic() >= deadline:
            raise OSError("held launcher did not remain live within the release deadline")
        control.sendall(b"R")
    except (OSError, ValueError, IndexError):
        # Close the gate before waiting on the original launcher, not its PID.
        control.close()
        _record_refused_placement(path, data, controls, deadline, poller)
        raise


def _record_refused_placement(path, data, controls, deadline, poller) -> None:
    observation: dict[str, bool | None] = {"launcher_exited": None, "populated": None}
    try:
        remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
        if any(mask & select.POLLIN for _, mask in poller.poll(remaining_ms)):
            observation["launcher_exited"] = True
            handle = data["original_cgroup"]["identity"]["file_handle"]
            if handle is not None and work_scope._cgroup_file_handle(controls.directory) == handle:
                populated = controls.populated()
                if work_scope._cgroup_file_handle(controls.directory) == handle:
                    observation["populated"] = populated
    except OSError:
        pass  # An unreadable original is unknown, never empty.
    # Neither launcher exit nor a population snapshot proves member ownership.
    try:
        _save_placement(path, {**data, "after_refusal": observation})
    except OSError:
        logger.warning("Could not save the refused background scope observation")


def spawn_verified_background(name, session_id, argv, memory_max, address, spawn, env, kwargs):
    """Hold the child until its original scope controls and receipt are ready."""
    files = ExitStack()
    attempt = uuid.uuid4().hex
    try:
        owner, launcher = socket.socketpair()
        with owner, launcher, ExitStack() as child:
            owner.settimeout(3)
            pending = before_scope_payload(launcher.fileno(), attempt, name, argv)
            proc = spawn(pending, env=env, pass_fds=(launcher.fileno(),), **kwargs)
            launcher.close()
            if owner.recv(1) != b"P":
                raise OSError("launcher did not reach the request gate")
            deadline = time.monotonic() + 3
            # Keep a kernel reference to this child across the /proc reads and
            # placement. A recycled numeric PID cannot clear a ready pidfd.
            pidfd = os.pidfd_open(proc.pid)
            child.callback(os.close, pidfd)
            poller = select.poll()
            poller.register(pidfd, select.POLLIN)
            bus = ScopeBus(f"--address={address}", deadline, env={})
            intent = record_background_intent(proc.pid, name, session_id, bus, attempt)
            bus.verify_owner()
            verify_background_origin(intent)
            if poller.poll(0) or time.monotonic() >= deadline:
                raise OSError("held launcher did not remain live within the request deadline")
            request = {"attempt_id": attempt, "unit": name, "address": address, "deadline": deadline,
                       "bus_id": bus.bus_id, "owner": bus.owner, "memory_max": memory_max}
            owner.sendall(json.dumps(request).encode("ascii") + b"\n")
            controls = verify_background_placement(intent, owner, bus, files, poller)
    except BaseException:
        files.close()
        raise
    return proc, controls, attempt
