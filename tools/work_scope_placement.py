"""Write-ahead records for held work-scope placement."""

from __future__ import annotations

import json
import logging
import os
import re
import select
import socket
import stat
import sys
import time
import uuid
from contextlib import ExitStack, closing, nullcontext
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import BinaryIO, Generator

from hermes_constants import get_routing_process_hermes_home
from tools import work_scope
from tools.work_scope import OOM_POLICY, ScopeBus, before_scope_payload, held_scope_payload, read_cgroup_member_handle
from utils.files import atomic_write_text

if sys.platform == "linux":
    import fcntl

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

        _require_domain(fd)
        directory = os.open(".", os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=fd)
        files.callback(os.close, directory)
        events = open_file("cgroup.events", os.O_RDONLY)
        kill = open_file("cgroup.kill", os.O_WRONLY)
        freeze = open_file("cgroup.freeze", os.O_WRONLY)
        return cls(directory, events, kill, freeze, files)

    def populated(self) -> bool:
        """Read recursive population from the pinned object, not its path."""
        return _scope_populated(self.events)

    def close(self) -> None:
        self._files.close()


def _require_domain(directory: int) -> None:
    kind = os.open("cgroup.type", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory)
    try:
        if os.read(kind, 64).strip() != b"domain":
            raise OSError("scope is not a domain cgroup")
    finally:
        os.close(kind)


def _scope_populated(events: int) -> bool:
    rows = [row.split() for row in os.pread(events, 4096, 0).splitlines()]
    state = {key: [row[1:] for row in rows if row and row[0] == key]
             for key in (b"populated", b"frozen")}
    if any(values not in ([[b"0"]], [[b"1"]]) for values in state.values()):
        raise OSError("scope events were unreadable")
    return state[b"populated"] == [[b"1"]]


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
        "boot_id": _boot_id(),
        "pid_namespace": os.readlink(proc / "ns/pid"),
        "uid": proc.stat().st_uid,
    }


def _boot_id() -> str:
    boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    if not boot:
        raise OSError("boot identity was unreadable")
    return boot


def _verify_launcher_identity(proc: Path, data: dict) -> None:
    if any(data[key] != value for key, value in _launcher_identity(proc).items()):
        raise OSError("scope launcher identity changed")
    verify_background_birth(data["pid"], data["start_time"])


def record_background_intent(pid: int, unit: str, session_id: str, bus: ScopeBus, attempt: str,
                             directory: int) -> tuple[Path, dict]:
    """Persist the held child's origin before it requests placement."""
    return _record_placement_intent(pid, unit, bus, attempt, directory,
                                    {"role": "background_tool", "session_id": session_id,
                                     "request_may_have_run": False})


def _record_placement_intent(pid: int, unit: str, bus: ScopeBus, attempt: str, directory: int,
                             owner: dict[str, str | bool]) -> tuple[Path, dict]:
    proc = Path(f"/proc/{pid}")
    birth = _live_child_birth(pid)
    origin = _unified_membership(proc)

    data = {
        "version": 1,
        "attempt_id": attempt,
        "state": "unresolved",
        **owner,
        "unit": unit,
        **_launcher_identity(proc),
        "pid": pid,
        "start_time": birth,
        "origin_cgroup": origin,
        "origin_handle": read_cgroup_member_handle(origin, pid),
        "expected_manager": {"bus_id": bus.bus_id, "owner": bus.owner},
    }
    path = Path(f"/proc/self/fd/{directory}/{attempt}.json")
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
    # Admission syncs directory creation; the receipt itself needs a
    # mandatory directory fsync before the launch gate can open.
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _lock_background_attempt(path: Path, files: ExitStack, *, create: bool = False,
                             directory: int | None = None) -> None:
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    if create:
        flags |= os.O_CREAT | os.O_EXCL
    # Never replace or unlink this inode while the receipt can be used.
    fd = os.open(path.with_suffix(".lock"), flags, 0o600, dir_fd=directory)
    files.callback(os.close, fd)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        raise OSError("scope attempt lock is not a regular file")
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def request_background_drain(attempt: str, session_id: str, unit: str) -> None:
    """Record a drain request without authorizing signals."""
    if sys.platform != "linux" or not re.fullmatch(r"[0-9a-f]{32}", attempt):
        return
    records = get_routing_process_hermes_home() / "work-scope-placements"
    name = f"{attempt}.json"
    try:
        with ExitStack() as files:
            lock_scope_transition(files, exclusive=False)
            directory = _lock_background_admission(records, files, initialize=False)
            _lock_background_attempt(Path(name), files, directory=directory)
            data = _read_scope_receipt(attempt, directory)
            if (data["version"], data["role"], data["attempt_id"], data["boot_id"],
                    data["session_id"], data["unit"]) != (1, "background_tool", attempt, _boot_id(), session_id, unit):
                raise ValueError("scope receipt does not match the stop request")
            if data.get("drain_pending") is not True:
                closure = _unreleased_request_closure(data)
                if closure is not None:
                    data["placement_request_closed"] = closure
                _require_named_inventory(records, directory)
                _save_placement(Path(f"/proc/self/fd/{directory}/{name}"), {**data, "drain_pending": True})
    except (OSError, ValueError, KeyError):
        logger.info("Scope attempt %s: could not record drain request; checkpoint retained", attempt)


def _unreleased_request_closure(data: dict) -> str | None:
    # The writer closes the one-shot gate before dropping the attempt lock.
    # It persists verified state before release. This accounts for this
    # request only, not cgroup drain or other possible sources of admission.
    if data.get("state") != "unresolved" or {"placement", "after_refusal", "manager_rejection"} & data.keys():
        return None
    sent = data.get("request_may_have_run")
    if sent is False and not {"job", "original_cgroup"} & data.keys():
        return "not sent"
    job = data.get("job")
    if sent is True and isinstance(job, dict) and job.get("result") == "done" and _matches_completed_job(job, data):
        return "job done"
    return None


def _read_attempt_report(stream: BinaryIO, attempt: str) -> dict:
    report = stream.readline(8192)
    if not report.endswith(b"\n"):
        raise OSError("launcher did not confirm placement")
    message = json.loads(report)
    if not isinstance(message, dict) or message.get("attempt_id") != attempt:
        raise OSError("launcher reported a different placement attempt")
    return message


def _matches_completed_job(job: object, data: dict) -> bool:
    manager = data.get("expected_manager")
    if not isinstance(job, dict) or not isinstance(manager, dict):
        return False
    path, bus_id, owner, unit = job.get("path"), manager.get("bus_id"), manager.get("owner"), data.get("unit")
    result = job.get("result")
    return (isinstance(path, str) and re.fullmatch(r"/org/freedesktop/systemd1/job/[0-9]+", path) is not None
            and isinstance(bus_id, str) and bool(bus_id)
            and isinstance(owner, str) and owner.startswith(":")
            and isinstance(unit, str) and unit.endswith(".scope")
            and isinstance(result, str) and re.fullmatch(r"[a-z][a-z0-9-]{0,63}", result) is not None
            and job == {"bus_id": bus_id, "owner": owner, "unit": unit, "path": path,
                        "result": result, "attempt_id": data["attempt_id"]})


def _record_completed_job(intent: tuple[Path, dict], stream: BinaryIO) -> tuple[Path, dict]:
    path, data = intent
    message = _read_attempt_report(stream, data["attempt_id"])
    if "manager_rejection" in message:
        expected = {**data["expected_manager"], "unit": data["unit"]}
        if message != {"attempt_id": data["attempt_id"], "manager_rejection": expected}:
            raise OSError("launcher did not report the matching scope request rejection")
        # An error reply does not prove placement had no side effects.
        _save_placement(path, {**data, "manager_rejection": {**expected, "attempt_id": data["attempt_id"]}})
        raise OSError("systemd manager rejected the scope request")
    reported_job = message.get("job")
    if not isinstance(reported_job, dict) or "attempt_id" in reported_job:
        raise OSError("launcher did not report the matching completed scope job")
    job = {**reported_job, "attempt_id": message["attempt_id"]}
    if not _matches_completed_job(job, data):
        raise OSError("launcher did not report the matching completed scope job")
    # Preserve the matched job even if independent membership verification fails.
    data = {**data, "job": job}
    _save_placement(path, data)
    return path, data


def verify_background_placement(
    intent: tuple[Path, dict], control: socket.socket, bus: ScopeBus,
    files: ExitStack, poller, inventory: tuple[Path, int], *, kanban_placement=None,
) -> ScopeControls:
    with control.makefile("rb") as stream:
        path, data = _record_completed_job(intent, stream)
        if data["job"]["result"] != "done":
            raise OSError("systemd scope job did not finish successfully")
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
    _release_background(path, data, control, controls, bus.deadline, poller, inventory, kanban_placement)
    return controls


def _release_background(path, data, control, controls, deadline, poller, inventory, kanban_placement=None) -> None:
    # This records launch-time placement, not a durable handle for cleanup.
    verified = {**data, "state": "verified", "placement": data["original_cgroup"]["identity"]}
    try:
        if kanban_placement is not None:
            kanban_placement.record_verified(verified)
        _save_placement(path, verified)
        _verify_launcher_identity(Path(f"/proc/{data['pid']}"), data)
        _require_named_inventory(*inventory)
        with kanban_placement.guard() if kanban_placement else nullcontext():
            remaining = deadline - time.monotonic()
            if poller.poll(0) or remaining <= 0:
                raise OSError("held launcher did not remain live within the release deadline")
            control.settimeout(remaining)
            control.sendall(b"R")
    except (OSError, ValueError, IndexError):
        # Close the gate before waiting on the original launcher, not its PID.
        control.close()
        _record_refused_placement(path, data, controls, deadline, poller)
        raise


def _scope_tree(fd: int, membership: str, deadline: float, depth: int = 0) -> Generator[tuple[int, str], None, None]:
    if depth >= 32 or time.monotonic() >= deadline:
        raise OSError("scope member scan exceeded its bounds")
    yield fd, membership
    with os.scandir(fd) as entries:
        for entry in entries:
            if time.monotonic() >= deadline:
                raise OSError("scope member scan timed out")
            if entry.is_dir(follow_symlinks=False):
                child = os.open(entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
                try:
                    yield from _scope_tree(child, f"{membership}/{entry.name}", deadline, depth + 1)
                finally:
                    os.close(child)


def _scope_member(pid: int, membership: str) -> dict:
    fd = os.open(f"/proc/{pid}", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        # A pinned proc directory cannot silently follow a recycled numeric PID.
        proc = Path(f"/proc/self/fd/{fd}")
        stat = proc / "stat"
        birth = int(stat.read_text(encoding="utf-8-sig", errors="replace").rsplit(")", 1)[1].split()[19])
        if _unified_membership(proc) != membership:
            raise OSError("scope member moved during observation")
        namespace = os.readlink(proc / "ns/pid")
        uid = os.fstat(fd).st_uid
        fields = stat.read_text(encoding="utf-8-sig", errors="replace").rsplit(")", 1)[1].split()
        if fields[0] in {"Z", "X"} or int(fields[19]) != birth:
            raise OSError("scope member identity changed during observation")
        return {"pid": pid, "start_time": birth, "pid_namespace": namespace,
                "uid": uid, "membership": membership}
    finally:
        os.close(fd)


def _scan_scope_members(directory: int, membership: str, deadline: float) -> tuple[dict, dict]:
    groups, members = {}, {}
    with ExitStack() as files:
        root = os.open(".", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=directory)
        files.callback(os.close, root)
        device = os.fstat(root).st_dev
        tree = files.enter_context(closing(_scope_tree(root, membership, deadline)))
        for fd, group in tree:
            st = os.fstat(fd)
            if st.st_dev != device or len(groups) >= 1024:
                raise OSError("scope member scan left its bounds")
            groups[group] = st.st_ino
            for pid in _scope_pids(fd):
                if pid <= 0 or pid in members or len(members) >= 1024 or time.monotonic() >= deadline:
                    raise OSError("scope process list changed or exceeded its bounds")
                members[pid] = _scope_member(pid, group)
    return groups, members


def _scope_pids(fd: int) -> list[int]:
    procs = os.open("cgroup.procs", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
    with os.fdopen(procs, "rb") as stream:
        rows = stream.read(32768)
    if len(rows) == 32768 or (rows and not rows.endswith(b"\n")):
        raise OSError("scope process list was incomplete")
    return [int(row) for row in rows.splitlines()]


def _observe_scope_members(directory: int, events: int, membership: str, populated: bool, deadline: float) -> list | None:
    try:
        snapshot = _scan_scope_members(directory, membership, deadline)
        _, members = snapshot
        if (bool(members) == populated and snapshot == _scan_scope_members(directory, membership, deadline)
                and _scope_populated(events) == populated and time.monotonic() < deadline):
            return [members[pid] for pid in sorted(members)]
    except (OSError, ValueError, IndexError):
        pass  # A vanished or inconsistent member must not be treated as absence.
    return None


def _record_refused_placement(path, data, controls, deadline, poller) -> None:
    observation: dict[str, bool | list | None] = {"launcher_exited": None, "populated": None, "members": None}
    try:
        remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
        if any(mask & select.POLLIN for _, mask in poller.poll(remaining_ms)):
            observation["launcher_exited"] = True
            original = data["original_cgroup"]["identity"]
            handle = original["file_handle"]
            if handle is not None and work_scope._cgroup_file_handle(controls.directory) == handle:
                populated = controls.populated()
                members = _observe_scope_members(controls.directory, controls.events, original["membership"], populated, deadline)
                if work_scope._cgroup_file_handle(controls.directory) == handle:
                    observation.update(populated=populated, members=members)
    except OSError:
        pass  # An unreadable original is unknown, never empty.
    # An unfrozen observation, even if empty, is not permission to clean up.
    try:
        _save_placement(path, {**data, "after_refusal": observation})
    except OSError:
        logger.warning("Could not save the refused background scope observation")


def _read_scope_receipt(attempt: str, directory: int | None = None) -> dict:
    name = f"{attempt}.json"
    path = get_routing_process_hermes_home() / "work-scope-placements" / name if directory is None else name
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise OSError("scope receipt is not a regular file")
        data = json.loads(stream.read(32768))
    if not isinstance(data, dict):
        raise ValueError("invalid scope receipt")
    return data


def _lock_inventory_file(
    name: str, directory: int, files: ExitStack, *, create: bool, exclusive: bool = True,
) -> int:
    flags = (os.O_RDWR if create else os.O_RDONLY) | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    lock = os.open(name, flags | (os.O_CREAT if create else 0), 0o600, dir_fd=directory)
    files.callback(os.close, lock)
    if not stat.S_ISREG(os.fstat(lock).st_mode):
        raise OSError("scope admission lock is not a regular file")
    mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
    fcntl.flock(lock, mode | fcntl.LOCK_NB)
    return lock


def lock_scope_transition(files: ExitStack, *, exclusive: bool) -> None:
    """Fence participating homes in the same OS-user gateway lock domain."""
    from gateway.status import _get_lock_dir

    root = _get_lock_dir()
    if not root.is_absolute():
        raise OSError("scope transition lock directory is not absolute")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    files.callback(os.close, directory)
    name = "work-scope-transition.lock"
    lock = _lock_inventory_file(name, directory, files, create=True, exclusive=exclusive)
    if not os.path.samestat((root / name).lstat(), os.fstat(lock)):
        raise OSError("scope transition lock moved")


def _write_inventory_id(fd: int, identity: bytes) -> None:
    if os.pwrite(fd, identity, 0) != len(identity):
        raise OSError("scope inventory identity write was incomplete")
    os.fsync(fd)


def _require_named_inventory(records: Path, directory: int) -> None:
    if not os.path.samestat(records.lstat(), os.fstat(directory)):
        raise OSError("scope placement inventory moved")


def _lock_background_admission(records: Path, files: ExitStack, *, initialize: bool = True) -> int:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    home = os.open(records.parent, flags)
    files.callback(os.close, home)
    # The outer identity survives loss of the inventory directory.
    binding = _lock_inventory_file("work-scope-admission.lock", home, files, create=initialize)
    expected = os.pread(binding, 33, 0)
    if not expected and initialize:
        try:
            os.mkdir(records.name, mode=0o700, dir_fd=home)
        except FileExistsError:
            pass  # An existing, unbound inventory is checked in place.
    directory = os.open(records.name, flags, dir_fd=home)
    files.callback(os.close, directory)
    marker = _lock_inventory_file("admission.lock", directory, files, create=initialize and not expected)
    actual = os.pread(marker, 33, 0)
    if not expected and not actual and initialize:
        identity = uuid.uuid4().hex.encode("ascii")
        # Commit the outer identity first so interrupted initialization
        # leaves a mismatch rather than authorizing an empty replacement.
        _write_inventory_id(binding, identity)
        os.fsync(home)
        _write_inventory_id(marker, identity)
        os.fsync(directory)
    elif expected != actual or not re.fullmatch(rb"[0-9a-f]{32}", expected):
        raise OSError("scope placement inventory identity did not match")
    _require_named_inventory(records, directory)
    return directory


def background_transition_hold(home: Path) -> str | None:
    """Find a reason to refuse a transition; absence here is not drain proof."""
    records = home / "work-scope-placements"
    try:
        for path in (home / "work-scope-admission.lock", records):
            try:
                path.lstat()
                break
            except FileNotFoundError:
                continue
        else:
            return None  # Nothing initialized in this home at the time of the check.
        deadline = time.monotonic() + 3
        with ExitStack() as files:
            directory = _lock_background_admission(records, files, initialize=False)
            for item in files.enter_context(os.scandir(directory)):
                if time.monotonic() >= deadline:
                    raise OSError("scope inventory scan timed out")
                if item.name == "admission.lock":
                    continue
                # An attempt lock alone is incomplete evidence, not an empty inventory.
                return "background scope inventory has records without drain proof"
            _require_named_inventory(records, directory)
    except OSError:
        return "background scope inventory could not be verified"
    return None


def _require_background_admission_open(directory: int, deadline: float) -> None:
    with os.scandir(directory) as inventory:
        for item in inventory:
            if time.monotonic() >= deadline:
                raise OSError("scope placement inventory was not fully checked")
            if item.name == "admission.lock":
                continue
            attempt, suffix = os.path.splitext(item.name)
            if suffix not in {".json", ".lock"} or not re.fullmatch(r"[0-9a-f]{32}", attempt):
                raise OSError("scope placement inventory contains an unknown record")
            if suffix == ".lock":
                receipt = os.stat(f"{attempt}.json", dir_fd=directory, follow_symlinks=False)
                if not stat.S_ISREG(receipt.st_mode):
                    raise OSError("scope attempt has no regular placement receipt")
                continue
            data = _read_scope_receipt(attempt, directory)
            role = data.get("role")
            execution = data.get("execution_id")
            known_role = (role == "background_tool"
                          or (role == "cron_worker" and isinstance(execution, str) and execution)
                          or (role == "kanban_worker" and isinstance(data.get("board_db"), str)
                              and isinstance(data.get("task_id"), str) and type(data.get("run_id")) is int))
            if ((data.get("version"), data.get("attempt_id"), data.get("state")) != (1, attempt, "verified")
                    or not known_role):
                raise OSError("a previous background scope placement is unresolved")
            if role == "background_tool" and not _background_verification_is_consistent(data):
                raise OSError("a previous background scope placement receipt conflicts with verification")
            if data.get("drain_pending", False) is not False:
                raise OSError("a previous background scope drain is pending")


def _background_verification_is_consistent(data: dict) -> bool:
    if _background_request_hold(data) is not None or "manager_rejection" in data:
        return False
    # Older receipts did not record send intent. Current writers save the
    # matching successful job before marking a sent request verified.
    if "request_may_have_run" not in data:
        return True
    job = data.get("job")
    return isinstance(job, dict) and job.get("result") == "done" and _matches_completed_job(job, data)


def _claim_scope_launch_admission(files: ExitStack) -> tuple[Path, int]:
    """Check pending placements under the transition and launch-home locks."""
    lock_scope_transition(files, exclusive=False)
    records = get_routing_process_hermes_home() / "work-scope-placements"
    directory = _lock_background_admission(records, files)
    _require_background_admission_open(directory, time.monotonic() + 3)
    return records, directory


def spawn_scoped_worker(argv, popen, env, kwargs, *, cron_execution_id: str | None = None, kanban_placement=None):
    """Hold launch admission through the Cron or Kanban worker's release gate."""
    if cron_execution_id is not None or kanban_placement is not None:
        return _spawn_recorded_worker(argv, popen, env, kwargs, cron_execution_id, kanban_placement)
    separator = argv.index("--")
    unit = argv[argv.index("--unit") + 1] + ".scope"
    scoped_env = dict(env)
    scoped_env.pop("INVOCATION_ID", None)
    with ExitStack() as admission:
        inventory = _claim_scope_launch_admission(admission)
        owner, launcher = socket.socketpair()
        with owner, launcher:
            command = [
                *argv[:separator], "--property", f"OOMPolicy={OOM_POLICY}", "--",
                *held_scope_payload(unit, launcher.fileno(), argv[separator + 1:]),
            ]
            owner.settimeout(3)
            proc = popen(command, env=scoped_env, pass_fds=(launcher.fileno(),), **kwargs)
            launcher.close()
            if owner.recv(1) != b"V":
                raise OSError("launcher did not confirm placement")
            _require_named_inventory(*inventory)
            owner.sendall(b"R")
            return proc


def _spawn_recorded_worker(argv, popen, env, kwargs, execution_id, kanban_placement):
    """Keep workers held while their launch owner saves the placement intent."""
    separator = argv.index("--")
    unit = argv[argv.index("--unit") + 1] + ".scope"
    scoped_env = dict(env)
    scoped_env.pop("INVOCATION_ID", None)
    address = scoped_env.get("DBUS_SESSION_BUS_ADDRESS")
    if not address or not (execution_id or kanban_placement):
        raise OSError("worker scope request identity was unavailable")
    memory_max, = (int(value.removeprefix("MemoryMax=")) for value in argv[:separator]
                   if value.startswith("MemoryMax="))
    with ExitStack() as files:
        proc, _, _ = _spawn_with_placement_intent(
            unit, "", argv[separator + 1:], memory_max, address, popen, scoped_env, kwargs, files,
            cron_execution_id=execution_id, kanban_placement=kanban_placement,
        )
        # The durable record is retained; workers do not yet own live drain controls.
        return proc


def _open_original_directory(parts: list[str], files: ExitStack) -> int:
    flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    parent = os.open(work_scope._CGROUP_ROOT, flags)
    files.callback(os.close, parent)
    for part in parts:
        parent = os.open(part, flags, dir_fd=parent)
        files.callback(os.close, parent)
    return parent


def _verify_original_object(directory: int, saved: dict) -> None:
    current = os.fstat(directory)
    if ((current.st_dev, current.st_ino) != (saved["device"], saved["inode"])
            or work_scope._cgroup_file_handle(directory) != saved["file_handle"]):
        raise OSError("scope is not the original cgroup object")


def _observe_saved_object(saved: dict, unit: str, deadline: float) -> list:
    membership = saved["membership"]
    parts = membership.split("/")
    if (parts[0] or parts[-1] != unit or not 2 <= len(parts) <= 33
            or any(part in {"", ".", ".."} for part in parts[1:]) or not saved["file_handle"]):
        raise ValueError("invalid saved scope identity")
    with ExitStack() as files:
        directory = _open_original_directory(parts[1:], files)
        _verify_original_object(directory, saved)
        _require_domain(directory)
        events = os.open("cgroup.events", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory)
        files.callback(os.close, events)
        populated = _scope_populated(events)
        members = _observe_scope_members(directory, events, membership, populated, deadline)
        _verify_original_object(directory, saved)
        if members is None or _scope_populated(events) != populated or time.monotonic() >= deadline:
            raise OSError("original cgroup observation did not stabilize")
        return members


def _observe_scope_receipt(attempt: str, deadline: float, *, entry: dict | None = None,
                           inventory: tuple[Path, int] | None = None) -> None:
    if (sys.platform != "linux" or time.monotonic() >= deadline
            or not isinstance(attempt, str) or not re.fullmatch(r"[0-9a-f]{32}", attempt)):
        return
    try:
        with ExitStack() as files:
            if inventory is None:
                lock_scope_transition(files, exclusive=False)
                records = get_routing_process_hermes_home() / "work-scope-placements"
                directory = _lock_background_admission(records, files, initialize=False)
            else:
                # Standalone scanning already holds the transition and inventory locks.
                records, directory = inventory
            # Use the same inventory directory for the lock and the receipt.
            # A missing lock cannot be recreated by a successor.
            _lock_background_attempt(Path(f"{attempt}.json"), files, directory=directory)
            _observe_locked_scope(attempt, (records, directory), entry, deadline)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, work_scope.ScopeVerificationError):
        logger.info("Scope attempt %s: original cgroup observation unknown; checkpoint retained", attempt)


def _observe_locked_scope(attempt: str, inventory: tuple[Path, int], entry: dict | None, deadline: float) -> None:
    records, directory = inventory
    _require_named_inventory(records, directory)
    data = _read_scope_receipt(attempt, directory)
    _require_named_inventory(records, directory)
    if (data["version"] != 1 or data["role"] != "background_tool" or data["attempt_id"] != attempt
            or data["boot_id"] != _boot_id()):
        raise ValueError("scope receipt does not match the attempt and boot")
    if entry is not None and (data["session_id"] != entry["session_id"] or data["unit"] != entry["systemd_unit"]):
        raise ValueError("scope receipt does not match the checkpoint")
    request_closed = "placement_request_closed" in data
    if request_closed:
        closure = _unreleased_request_closure(data)
        if closure is None or data.get("drain_pending") is not True or data["placement_request_closed"] != closure:
            logger.info("Scope attempt %s: placement closure record is invalid; checkpoint retained", attempt)
            return
        logger.info("Scope attempt %s: placement request closed (%s); checkpoint retained", attempt, closure)
    if (request_hold := _background_request_hold(data)) is not None:
        logger.info("Scope attempt %s: %s; checkpoint retained", attempt, request_hold)
        return
    if "manager_rejection" in data:
        hold = ("manager rejected placement; admission closure unproved" if _matches_saved_rejection(data)
                else "manager rejection record is invalid or conflicts with placement evidence")
        logger.info("Scope attempt %s: %s; checkpoint retained", attempt, hold)
        return
    # A current unit or a missing job cannot establish what happened to
    # this request. Use only the result captured on the launch connection.
    job = data.get("job")
    job_status = job["result"] if isinstance(job, dict) and _matches_completed_job(job, data) else "outcome unknown"
    logger.info("Scope attempt %s: manager job %s; checkpoint retained", attempt, job_status)
    members = _observe_saved_object(data["original_cgroup"]["identity"], data["unit"], deadline)
    _require_named_inventory(records, directory)
    if members:
        logger.info("Scope attempt %s: original cgroup has %s members; checkpoint retained", attempt, len(members))
    elif request_closed:
        # Closure accounts for this request, not all admission to the cgroup.
        logger.info("Scope attempt %s: original cgroup observed empty after placement request closed; checkpoint retained", attempt)
    else:
        # This read-only pass does not close admission or authorize cleanup.
        hold = "manager job outcome unknown" if job_status == "outcome unknown" else "admission closure unproved"
        logger.info("Scope attempt %s: original cgroup observed empty; %s; checkpoint retained", attempt, hold)


def _background_request_hold(data: dict) -> str | None:
    # Older receipts lack this field. Absence cannot establish a no-send.
    may_have_run = data.get("request_may_have_run", True)
    if may_have_run is True:
        return None
    if may_have_run is not False:
        return "request record is invalid"
    if data["state"] != "unresolved" or {"job", "original_cgroup", "placement", "manager_rejection"} & data.keys():
        return "request record conflicts with placement evidence"
    return "launcher was not authorized to request placement"


def _matches_saved_rejection(data: dict) -> bool:
    # The writer saves a rejection before any job or cgroup evidence. A
    # matching error reply is not proof that the manager had no side effects.
    if (data.get("request_may_have_run") is not True or data["state"] != "unresolved"
            or {"job", "original_cgroup", "placement"} & data.keys()):
        return False
    manager = data.get("expected_manager")
    if not isinstance(manager, dict) or manager.keys() != {"bus_id", "owner"}:
        return False
    bus_id, owner, unit = manager["bus_id"], manager["owner"], data.get("unit")
    return (isinstance(bus_id, str) and bool(bus_id)
            and isinstance(owner, str) and owner.startswith(":")
            and isinstance(unit, str) and unit.endswith(".scope")
            and data["manager_rejection"] == {**manager, "unit": unit, "attempt_id": data["attempt_id"]})


def observe_checkpoint_scope(entry: dict, deadline: float) -> None:
    """Report a read-only observation; neither adopt nor authorize drain."""
    _observe_scope_receipt(entry["scope_placement_id"], deadline, entry=entry)


def observe_standalone_scopes(linked: set[str], deadline: float) -> None:
    """Inspect the launch home's receipts even if registry publication never happened."""
    if sys.platform != "linux":
        return
    path = get_routing_process_hermes_home() / "work-scope-placements"
    try:
        with ExitStack() as files:
            lock_scope_transition(files, exclusive=False)
            directory = _lock_background_admission(path, files, initialize=False)
            for item in files.enter_context(os.scandir(directory)):
                if time.monotonic() >= deadline:
                    logger.info("Standalone scope inventory not fully observed; holds unchanged")
                    return
                attempt, suffix = os.path.splitext(item.name)
                if suffix == ".json" and attempt not in linked:
                    _observe_scope_receipt(attempt, deadline, inventory=(path, directory))
    except OSError:
        logger.debug("Standalone scope inventory unavailable; holds unchanged")


def spawn_verified_background(name, session_id, argv, memory_max, address, spawn, env, kwargs):
    """Hold the child until its original scope controls and receipt are ready."""
    files = ExitStack()
    try:
        return _spawn_with_placement_intent(name, session_id, argv, memory_max, address, spawn, env, kwargs, files)
    except BaseException:
        files.close()
        raise


def _spawn_with_placement_intent(name, session_id, argv, memory_max, address, spawn, env, kwargs, files,
                                 *, cron_execution_id: str | None = None, kanban_placement=None):
    attempt = uuid.uuid4().hex
    with ExitStack() as admission, ExitStack() as child:
        # A successor must see the prior intent, not race its publication.
        # Keep this guard until the private gate is closed on either outcome.
        records, directory = _claim_scope_launch_admission(admission)
        owner, launcher = socket.socketpair()
        child.enter_context(owner)
        child.enter_context(launcher)
        deadline = time.monotonic() + 3
        pending = before_scope_payload(launcher.fileno(), attempt, name, argv)
        proc = spawn(pending, env=env, pass_fds=(launcher.fileno(),), **kwargs)
        launcher.close()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise OSError("scope launch deadline expired")
        owner.settimeout(remaining)
        if owner.recv(1) != b"P":
            raise OSError("launcher did not reach the request gate")
        # Keep a kernel reference to this child across the /proc reads and
        # placement. A recycled numeric PID cannot clear a ready pidfd.
        pidfd = os.pidfd_open(proc.pid)
        child.callback(os.close, pidfd)
        poller = select.poll()
        poller.register(pidfd, select.POLLIN)
        bus = ScopeBus(f"--address={address}", deadline, env={})
        _lock_background_attempt(Path(f"{attempt}.json"), admission, create=True, directory=directory)
        if kanban_placement is not None:
            intent = _record_placement_intent(proc.pid, name, bus, attempt, directory, kanban_placement.owner)
            kanban_placement.record_intent(intent[1])
        elif cron_execution_id is None:
            intent = record_background_intent(proc.pid, name, session_id, bus, attempt, directory)
        else:
            intent = _record_placement_intent(proc.pid, name, bus, attempt, directory,
                                              {"role": "cron_worker", "execution_id": cron_execution_id})
        bus.verify_owner()
        verify_background_origin(intent)
        _require_named_inventory(records, directory)
        request = {"attempt_id": attempt, "unit": name, "address": address, "deadline": deadline,
                   "bus_id": bus.bus_id, "owner": bus.owner, "memory_max": memory_max}
        path, data = intent
        if data["role"] == "background_tool":
            # A crash after this save can leave an outstanding request, even
            # if the owner never receives a reply. Keep that case ambiguous.
            intent = path, {**data, "request_may_have_run": True}
            _save_placement(*intent)
            _require_named_inventory(records, directory)
        with kanban_placement.guard() if kanban_placement else nullcontext():
            remaining = deadline - time.monotonic()
            if poller.poll(0) or remaining <= 0:
                raise OSError("held launcher did not remain live within the request deadline")
            owner.settimeout(remaining)
            owner.sendall(json.dumps(request).encode("ascii") + b"\n")
        controls = verify_background_placement(intent, owner, bus, files, poller, (records, directory),
                                               kanban_placement=kanban_placement)
    return proc, controls, attempt
