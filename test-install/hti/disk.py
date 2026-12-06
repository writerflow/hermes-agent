"""Disk use per mount, start budgets and a watcher that aborts at a limit."""
from __future__ import annotations

import os
import threading
from dataclasses import dataclass, field


def _used_avail(st):
    used = (st.f_blocks - st.f_bfree) * st.f_frsize
    avail = st.f_bavail * st.f_frsize
    return used, avail


def use_percent(st, extra_bytes: int = 0) -> int:
    """Use% the way df prints it: used / (used + available), rounded up."""
    used, avail = _used_avail(st)
    used += extra_bytes
    avail = max(avail - extra_bytes, 0)
    total = used + avail
    if total == 0:
        return 0
    return -(-used * 100 // total)


def mount_of(path) -> str:
    path = os.path.realpath(path)
    while not os.path.ismount(path):
        path = os.path.dirname(path)
    return path


@dataclass
class MountBudget:
    name: str
    path: str
    extra_bytes: int
    start_limit: int


@dataclass
class DiskFinding:
    mount: str
    path: str
    current: int
    projected: int
    limit: int

    def __str__(self):
        return (f'disk {self.mount} ({self.path}): {self.current} % now, {self.projected} % with the '
                f'planned budget, limit {self.limit} %')


@dataclass
class DiskVerdict:
    ok: bool
    findings: list = field(default_factory=list)
    readings: dict = field(default_factory=dict)


def check_start(budgets, statvfs=os.statvfs) -> DiskVerdict:
    """Refuse when current use plus the planned bytes would reach a mount's start limit.

    Budgets naming the same mount are added together before the check.
    """
    by_mount: dict[str, list] = {}
    for b in budgets:
        by_mount.setdefault(b.path, []).append(b)
    findings, readings = [], {}
    for path, group in by_mount.items():
        st = statvfs(path)
        extra = sum(b.extra_bytes for b in group)
        current = use_percent(st)
        projected = use_percent(st, extra)
        limit = min(b.start_limit for b in group)
        readings[path] = {'current': current, 'projected': projected, 'limit': limit,
                          'roles': [b.name for b in group]}
        if projected >= limit:
            findings.append(DiskFinding('+'.join(b.name for b in group), path, current, projected, limit))
    return DiskVerdict(not findings, findings, readings)


class DiskWatcher:
    """Polls statvfs of each watched mount; calls on_abort once when one reaches its limit.

    `mounts` maps a name to (path, abort_percent).
    """

    def __init__(self, mounts, on_abort, statvfs=os.statvfs, interval=5.0):
        self.mounts = dict(mounts)
        self.on_abort = on_abort
        self.statvfs = statvfs
        self.interval = interval
        self.aborted = None
        self._stop = threading.Event()
        self._thread = None

    def check_once(self):
        if self.aborted:
            return self.aborted
        for name, (path, limit) in self.mounts.items():
            pct = use_percent(self.statvfs(path))
            if pct >= limit:
                self.aborted = f'disk {name} ({path}) at {pct} %, abort limit {limit} %'
                self.on_abort(self.aborted)
                return self.aborted
        return None

    def _loop(self):
        while not self._stop.is_set():
            try:
                if self.check_once():
                    return
            except OSError as exc:  # an unreadable mount is an abort, not a silent pass
                self.aborted = f'disk watcher could not read a mount: {exc}'
                self.on_abort(self.aborted)
                return
            self._stop.wait(self.interval)

    def start(self):
        self._thread = threading.Thread(target=self._loop, name='hti-disk-watcher', daemon=True)
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=self.interval + 1)
