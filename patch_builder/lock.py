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


def acquire(git_dir: Path, run_id: str):
    path = Path(git_dir) / LOCK_NAME
    if _create(path, run_id):
        return Lock(path, run_id)
    return Busy(read_holder(path))


def release(lock: Lock) -> None:
    try:
        holder = read_holder(lock.path)
        if holder.get("run_id") == lock.run_id:
            lock.path.unlink()
    except FileNotFoundError:
        pass
