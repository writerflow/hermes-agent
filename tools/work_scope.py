"""Internal systemd work-scope policy and readback helpers."""

from __future__ import annotations

import ctypes
import json
import os
import runpy
import socket
import struct
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path

SYSTEMD = "org.freedesktop.systemd1"
MANAGER = SYSTEMD + ".Manager"
MANAGER_PATH = "/org/freedesktop/systemd1"
UNIT = SYSTEMD + ".Unit"
SCOPE = SYSTEMD + ".Scope"
OOM_POLICY = "continue"
_CGROUP_ROOT = Path("/sys/fs/cgroup")


class ScopeVerificationError(RuntimeError):
    """A systemd scope could not be verified; do not release the held work."""


class ScopeProbeFailure(Enum):
    UNVERIFIED_POLICY = "scope probe could not verify OOMPolicy=continue"


@dataclass(frozen=True)
class ScopeObservation:
    bus_id: str
    manager: str
    invocation: str
    membership: str
    device: int
    inode: int
    file_handle: dict[str, int | str] | None = None


class ScopeBus:
    """Bounded reads on one selected bus, addressing the manager by its unique name."""

    def __init__(self, route: str, deadline: float, *, env: dict[str, str] | None = None):
        self.route = route
        self.deadline = deadline
        self.env = env
        self.bus_id = self._bus_call("GetId")
        self.owner = self._bus_call("GetNameOwner", "s", SYSTEMD)
        if not isinstance(self.owner, str) or not self.owner.startswith(":"):
            raise ScopeVerificationError("systemd did not have a unique bus owner")
        if not isinstance(self.bus_id, str) or not self.bus_id:
            raise ScopeVerificationError("systemd bus identity was unreadable")

    def _read(self, signature: str, *args: str):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise ScopeVerificationError("systemd scope verification timed out")
        try:
            result = subprocess.run(
                ["busctl", self.route, "--json=short", *args],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=remaining,
                check=False, env=self.env,
            )
            reply = json.loads(result.stdout) if result.returncode == 0 else None
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            raise ScopeVerificationError("systemd reply was unreadable") from exc
        if not isinstance(reply, dict) or reply.get("type") != signature or "data" not in reply:
            raise ScopeVerificationError("systemd reply was refused or malformed")
        return reply["data"]

    def _call(self, signature: str, *args: str):
        data = self._read(signature, "call", *args)
        if not isinstance(data, list) or len(data) != 1:
            raise ScopeVerificationError("systemd method reply did not have one value")
        return data[0]

    def _bus_call(self, method: str, *args: str):
        return self._call("s", "org.freedesktop.DBus", "/org/freedesktop/DBus",
                          "org.freedesktop.DBus", method, *args)

    def manager_call(self, signature: str, method: str, *args: str):
        return self._call(signature, self.owner, MANAGER_PATH, MANAGER, method, *args)

    def property(self, signature: str, path: str, interface: str, name: str):
        return self._read(signature, "get-property", self.owner, path, interface, name)

    def verify_owner(self):
        if self._bus_call("GetId") != self.bus_id or self._bus_call("GetNameOwner", "s", SYSTEMD) != self.owner:
            raise ScopeVerificationError("systemd manager changed during scope verification")

    def scope_identity(self, name: str, membership: str) -> tuple[str, bytes]:
        path = self.manager_call("o", "GetUnit", "s", name)
        if not isinstance(path, str) or not path.startswith(MANAGER_PATH + "/unit/"):
            raise ScopeVerificationError("systemd scope object path was invalid")
        invocation = self.property("ay", path, UNIT, "InvocationID")
        if (not isinstance(invocation, list) or len(invocation) != 16 or not any(invocation)
                or any(type(n) is not int or not 0 <= n <= 255 for n in invocation)):
            raise ScopeVerificationError("systemd scope invocation was unreadable")
        if self.property("s", path, SCOPE, "ControlGroup") != membership:
            raise ScopeVerificationError("systemd scope membership did not match")
        if self.property("s", path, UNIT, "ActiveState") != "active":
            raise ScopeVerificationError("systemd scope was not active")
        return path, bytes(invocation)

    def verify_scope(self, name: str, membership: str, *, expected_invocation: str | None = None,
                     pid: int | None = None, require_handle: bool = False,
                     pin_controls: Callable[[int], None] | None = None) -> ScopeObservation:
        """Check a process and the manager against the same cgroup."""
        parts = membership.split("/")
        if parts[0] != "" or any(part in {"", ".", ".."} for part in parts[1:]) or parts[-1] != name:
            raise ScopeVerificationError("invalid cgroup path for scope policy readback")
        directory = _CGROUP_ROOT.joinpath(*parts[1:])
        # Pin the directory while reading the unit. The invocation and its
        # path text alone cannot distinguish a replaced kernel directory.
        try:
            fd = os.open(directory, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                file_handle = _cgroup_file_handle(fd) if require_handle else None
                path, invocation = self.scope_identity(name, membership)
                if expected_invocation is not None and invocation.hex() != expected_invocation:
                    raise ScopeVerificationError("systemd scope invocation did not match the launcher")
                if self.property("s", path, SCOPE, "OOMPolicy") != OOM_POLICY:
                    raise ScopeVerificationError("systemd scope OOMPolicy did not equal continue")
                if pin_controls is not None:
                    pin_controls(fd)
                if self.scope_identity(name, membership) != (path, invocation):
                    raise ScopeVerificationError("systemd scope invocation changed during OOMPolicy verification")
                self.verify_owner()
                identity = os.fstat(fd)
                if not os.path.samestat(identity, directory.stat(follow_symlinks=False)):
                    raise ScopeVerificationError("systemd scope cgroup changed during OOMPolicy verification")
                if require_handle and _cgroup_file_handle(fd) != file_handle:
                    raise ScopeVerificationError("systemd scope file handle changed during verification")
                _verify_member_in_cgroup(fd, os.getpid() if pid is None else pid)
                return ScopeObservation(self.bus_id, self.owner, invocation.hex(), membership,
                                        identity.st_dev, identity.st_ino, file_handle)
            finally:
                os.close(fd)
        except OSError as exc:
            raise ScopeVerificationError("systemd scope cgroup identity was unreadable") from exc


def read_cgroup_member_handle(membership: str, pid: int) -> dict[str, int | str]:
    """Identify the cgroup object that currently contains the held process."""
    parts = membership[1:].split("/") if membership != "/" else []
    if not membership.startswith("/") or any(part in {"", ".", ".."} for part in parts):
        raise ScopeVerificationError("invalid source cgroup path")
    directory = _CGROUP_ROOT.joinpath(*parts)
    fd = os.open(directory, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        handle = _cgroup_file_handle(fd)
        _verify_member_in_cgroup(fd, pid)
        if not os.path.samestat(os.fstat(fd), directory.stat(follow_symlinks=False)):
            raise ScopeVerificationError("source cgroup changed during verification")
        return handle
    finally:
        os.close(fd)


def _cgroup_file_handle(directory_fd: int) -> dict[str, int | str]:
    """Read the kernel's generation-bearing identity from the open directory."""
    # struct file_handle: unsigned length, signed type, then the opaque bytes.
    wire = ctypes.create_string_buffer(struct.pack("Ii8x", 8, 0), 16)
    mount_id = ctypes.c_int()
    lookup = getattr(ctypes.CDLL(None, use_errno=True), "name_to_handle_at", None)
    if lookup is None:
        raise ScopeVerificationError("cgroup file handles were unavailable")
    if lookup(directory_fd, b".", ctypes.byref(wire), ctypes.byref(mount_id), 0) != 0:
        raise OSError(ctypes.get_errno(), "cannot read cgroup file handle")
    size, kind = struct.unpack_from("Ii", wire)
    if (size, kind) != (8, 0xFE):  # FILEID_KERNFS
        raise ScopeVerificationError("expected a kernfs file handle")
    with open("/proc/self/mountinfo", encoding="utf-8") as mounts:
        for row in mounts:
            left, _, right = row.partition(" - ")
            fields = left.split()
            if fields[0] == str(mount_id.value) and fields[3:5] == ["/", str(_CGROUP_ROOT)]:
                if right.startswith("cgroup2 "):
                    return {"mount_id": mount_id.value, "handle_type": kind, "handle": wire.raw[8:].hex()}
                break
    raise ScopeVerificationError("scope is not on the canonical cgroup v2 mount")


def _verify_member_in_cgroup(directory_fd: int, pid: int) -> None:
    # A path string from /proc/self/cgroup doesn't establish which directory
    # contained us. Read membership relative to the object we verified.
    fd = os.open("cgroup.procs", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory_fd)
    try:
        member = f"{pid}\n".encode("ascii")
        with open(fd, "rb", closefd=False) as members:
            if not any(line == member for line in members):
                raise ScopeVerificationError("process was not in the verified scope")
    finally:
        os.close(fd)


def probe_payload(name: str) -> list[str]:
    return [sys.executable, "-I", str(Path(__file__).resolve()), name]


def scoped_payload(name: str, command: list[str]) -> list[str]:
    return [*probe_payload(name), *command]


def held_scope_payload(name: str, control_fd: int, command: list[str]) -> list[str]:
    return [*probe_payload(name), "--control-fd", str(control_fd), *command]


def before_scope_payload(control_fd: int, attempt: str, unit: str, command: list[str]) -> list[str]:
    return [*probe_payload("--before-scope"), str(control_fd), attempt, unit, *command]


def _request_background_job(address: str, bus_id: str, owner: str, name: str, memory_max: int,
                            deadline: float) -> tuple[str, str] | None:
    """Return None only for an error reply from the pinned manager."""
    # The isolated entry point must not import from the payload's cwd or PYTHONPATH.
    wire = runpy.run_path(str(Path(__file__).resolve().with_name("work_scope_bus.py")))
    try:
        return wire["request_scope_job"](address, bus_id, owner, name, memory_max, deadline)
    except wire["ScopeRequestRejected"]:
        return None


def _report_background_job(control, request, attempt, name) -> bool:
    address, deadline = request["address"], request["deadline"]
    bus_id, owner = request["bus_id"], request["owner"]
    outcome = _request_background_job(address, bus_id, owner, name, request["memory_max"], deadline)
    manager = {"bus_id": bus_id, "owner": owner, "unit": name}
    if outcome is None:
        report = {"attempt_id": attempt, "manager_rejection": manager}
    else:
        path, result = outcome
        report = {"attempt_id": attempt, "job": {**manager, "path": path, "result": result}}
    # Report the reply before policy readback can fail or the launcher exits.
    control.settimeout(max(0, deadline - time.monotonic()))
    control.sendall(json.dumps(report).encode("ascii") + b"\n")
    return outcome is not None and outcome[1] == "done"


def _run_before_scope(control_fd: int, attempt: str, name: str, command: list[str]) -> int:
    try:
        with socket.socket(fileno=control_fd) as control:
            os.set_inheritable(control_fd, False)
            control.settimeout(3)
            control.sendall(b"P")
            with control.makefile("rb") as stream:
                authorization = stream.readline(8192)
                if not authorization.endswith(b"\n"):
                    return 1
            request = json.loads(authorization)
            if request["attempt_id"] != attempt or request["unit"] != name:
                return 1
            address, deadline = request["address"], request["deadline"]
            bus_id, owner = request["bus_id"], request["owner"]
            if not _report_background_job(control, request, attempt, name):
                return 1
            bus = ScopeBus(f"--address={address}", deadline, env={})
            if (bus.bus_id, bus.owner) != (bus_id, owner):
                return 1
            observed = _verify_scope_launch(name, bus=bus, require_handle=True)
            report = {"attempt_id": attempt, "placement": asdict(observed)}
            control.settimeout(max(0, deadline - time.monotonic()))
            control.sendall(json.dumps(report).encode("ascii") + b"\n")
            if control.recv(1) != b"R" or time.monotonic() >= deadline:
                return 1
        os.environ["INVOCATION_ID"] = observed.invocation
        os.execvpe(command[0], command, os.environ)  # windows-footgun: ok — Linux systemd entry point
    except (OSError, ScopeVerificationError, ValueError, TypeError, KeyError):
        return 1
    return 1


def _verify_scope_launch(name: str, *, expected_invocation: str | None = None,
                         require_handle: bool = False, bus: ScopeBus | None = None) -> ScopeObservation:
    lines = Path("/proc/self/cgroup").read_text(encoding="utf-8").splitlines()
    membership = next((line[3:] for line in lines if line.startswith("0::")), "")
    return (bus or ScopeBus("--user", time.monotonic() + 2)).verify_scope(
        name, membership, expected_invocation=expected_invocation, require_handle=require_handle,
    )


def _run_scope_launcher(name: str, command: list[str]) -> int:
    # v255 waits for the create job and passes the invocation ID of its own
    # unit. The caller clears any inherited ID before launch.
    invocation = os.environ.get("INVOCATION_ID", "") if command else None
    try:
        if command and command[0] == "--control-fd":
            with socket.socket(fileno=int(command[1])) as control:
                os.set_inheritable(control.fileno(), False)
                control.settimeout(3)
                _verify_scope_launch(name, expected_invocation=invocation)
                control.sendall(b"V")
                if control.recv(1) != b"R":
                    return 1
            command = command[2:]
        else:
            _verify_scope_launch(name, expected_invocation=invocation)
        if command:
            os.execvpe(command[0], command, os.environ)  # windows-footgun: ok — Linux systemd entry point
    except (ScopeVerificationError, OSError):
        return 1
    return 0


if __name__ == "__main__":
    if len(sys.argv) >= 6 and sys.argv[1] == "--before-scope":
        sys.exit(_run_before_scope(int(sys.argv[2]), sys.argv[3], sys.argv[4], sys.argv[5:]))
    sys.exit(_run_scope_launcher(sys.argv[1], sys.argv[2:]) if len(sys.argv) >= 2 else 1)
