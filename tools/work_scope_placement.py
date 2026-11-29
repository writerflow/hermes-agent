"""Write-ahead records for held work-scope placement."""

from __future__ import annotations

import json
import os
import time
import uuid
from dataclasses import asdict
from pathlib import Path
from socket import socket

from hermes_constants import get_routing_process_hermes_home
from tools.work_scope import ScopeBus
from utils.files import atomic_write_text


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


def record_background_intent(pid: int, unit: str, session_id: str) -> tuple[Path, dict]:
    """Persist the held child's origin before it requests placement."""
    proc = Path(f"/proc/{pid}")
    birth = _live_child_birth(pid)
    origin = _unified_membership(proc)
    attempt = uuid.uuid4().hex
    data = {
        "version": 1,
        "attempt_id": attempt,
        "state": "unresolved",
        "role": "background_tool",
        "session_id": session_id,
        "unit": unit,
        "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip(),
        "pid_namespace": os.readlink(proc / "ns/pid"),
        "uid": proc.stat().st_uid,
        "pid": pid,
        "start_time": birth,
        "origin_cgroup": origin,
    }
    path = get_routing_process_hermes_home() / "work-scope-placements" / f"{attempt}.json"
    _save_placement(path, data)
    return path, data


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


def verify_background_placement(
    intent: tuple[Path, dict], control: socket, env: dict[str, str], deadline: float,
) -> None:
    with control.makefile("rb") as stream:
        report = stream.readline(8192)
    if not report.endswith(b"\n"):
        raise OSError("launcher did not confirm placement")
    path, data = intent
    pid, birth = data["pid"], data["start_time"]
    verify_background_birth(pid, birth)
    proc = Path(f"/proc/{pid}")
    membership = _unified_membership(proc)
    bus_env = {k: env[k] for k in ("DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR") if k in env}
    bus = ScopeBus("--user", deadline, env=bus_env)
    placement = asdict(bus.verify_scope(data["unit"], membership, pid=pid, require_handle=True))
    if json.loads(report) != placement:
        raise OSError("owner and launcher scope observations differed")
    if os.readlink(proc / "ns/pid") != data["pid_namespace"] or proc.stat().st_uid != data["uid"]:
        raise OSError("scope launcher identity changed before release")
    verify_background_birth(pid, birth)
    # This records launch-time placement, not a durable handle for cleanup.
    _save_placement(path, {**data, "state": "verified", "placement": placement})
    verify_background_birth(pid, birth)
    if time.monotonic() >= deadline:
        raise OSError("scope launch deadline expired")
