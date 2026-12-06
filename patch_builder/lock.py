"""One build per clone: `<git common dir>/patch-build.lock`, created with O_EXCL."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

LOCK_NAME = "patch-build.lock"


def process_start_time(pid: int) -> str | None:
    """Field 22 of /proc/<pid>/stat (start time in clock ticks), or None if the process is gone."""
    try:
        text = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    # The command name (field 2) is in parentheses and may contain spaces.
    rest = text.rsplit(")", 1)[1].split()
    return rest[19]


@dataclass
class Lock:
    path: Path
    run_id: str


@dataclass
class Busy:
    holder: dict


@dataclass
class Stale:
    """The lock names a process that is gone (or a reused PID with another start time)."""
    prior: dict


def lock_body(run_id: str) -> dict:
    pid = os.getpid()
    return {"run_id": run_id, "pid": pid, "start_time": process_start_time(pid)}


def _create(path: Path, run_id: str) -> bool:
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w") as fh:
        json.dump(lock_body(run_id), fh)
    return True


def read_holder(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def holder_alive(holder: dict) -> bool:
    pid = holder.get("pid")
    if not isinstance(pid, int) or pid <= 0:
        return False
    started = process_start_time(pid)
    return started is not None and started == holder.get("start_time")


def acquire(git_dir: Path, run_id: str):
    """Lock, Busy (live holder, or a lock we cannot read yet) or Stale (holder gone)."""
    path = Path(git_dir) / LOCK_NAME
    if _create(path, run_id):
        return Lock(path, run_id)
    holder = read_holder(path)
    if not holder or holder_alive(holder):
        return Busy(holder)
    return Stale(holder)


def release(lock: Lock) -> None:
    try:
        holder = read_holder(lock.path)
        if holder.get("run_id") == lock.run_id:
            lock.path.unlink()
    except FileNotFoundError:
        pass


def break_stale(git_dir: Path, run_id: str, prior: dict):
    """Rename the stale lock to `patch-build.lock.stale-<run-id>`, then take a new lock with O_EXCL.

    `prior` is the stale holder read by acquire(). If the renamed file holds anything else,
    another run broke the stale lock first and the file is its live lock: put it back and
    report Busy. Returns (Lock, renamed path) or (Busy, None). Call only after the prior
    outcome is recorded.
    """
    path = Path(git_dir) / LOCK_NAME
    renamed = path.with_name(f"{LOCK_NAME}.stale-{run_id}")
    try:
        os.rename(path, renamed)
    except FileNotFoundError:
        return Busy(read_holder(path)), None
    taken = read_holder(renamed)
    if taken != prior:
        try:
            os.link(renamed, path)  # restore, unless yet another run has created a lock meanwhile
            renamed.unlink()
        except FileExistsError:
            pass  # keep the renamed file as evidence rather than delete a live holder's lock
        return Busy(taken), None
    if not _create(path, run_id):
        return Busy(read_holder(path)), renamed
    return Lock(path, run_id), renamed
