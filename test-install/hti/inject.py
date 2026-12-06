"""Owner outages.

Quiet owner (counts for U2): SIGSTOP to the owner process only, wait, SIGCONT. It does
not use `docker pause`, which would freeze the workers too. A marker file records the
stopped owner so `hti stop` can send CONT after a harness crash; `end_now` sends CONT
at once (guard pause or abort). `end_now` also cancels the outage for good: an outage
still waiting for `ready()` returns without sending STOP, even if `ready()` turns true
later (PR 54 review F1). One QuietOwner runs one outage.

Stop and restart (does not count for U2): SIGTERM to the owner; the supervisor restarts it.
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path


def gate_ready(inflight) -> bool:
    """At least three worker turns on at least three profiles are in flight."""
    turns = {t for t, _p in inflight}
    profiles = {p for _t, p in inflight}
    return len(turns) >= 3 and len(profiles) >= 3


class QuietOwner:
    def __init__(self, docker, container, owner_pid, record, marker, ready, wait=None, clock=time.monotonic):
        self.docker = docker
        self.container = container
        self.owner_pid = owner_pid
        self.record = record
        self.marker = Path(marker)
        self.ready = ready
        self._ended = threading.Event()
        self._cancelled = threading.Event()     # set by end_now; never cleared
        self.wait = wait or self._ended.wait
        self.clock = clock
        self._lock = threading.Lock()
        self._stopped_pid = None
        self._ended_early = False

    def _signal(self, sig, pid):
        return self.docker.exec(self.container, ['kill', sig, str(pid)], user='root', check=False)

    def _cont(self):
        with self._lock:
            pid = self._stopped_pid
            if pid is None:
                return False
            self._signal('-CONT', pid)
            self._stopped_pid = None
            try:
                self.marker.unlink()
            except FileNotFoundError:
                pass
            return True

    def end_now(self):
        """Cancel the outage and send CONT now if it is running. Safe to call twice."""
        self._cancelled.set()
        if self._cont():
            self._ended_early = True
        self._ended.set()

    def run(self, duration_s, ready_poll_s=5.0, ready_timeout_s=600.0):
        deadline = self.clock() + ready_timeout_s
        while not self._cancelled.is_set() and not self.ready():
            if self.clock() >= deadline:
                return None
            self._cancelled.wait(ready_poll_s)
        if self._cancelled.is_set():
            return None
        pid = self.owner_pid()
        self._ended_early = False
        with self._lock:
            if self._cancelled.is_set():
                return None
            self.marker.write_text(json.dumps({'container': self.container, 'pid': pid}))
            self._stopped_pid = pid
            res = self._signal('-STOP', pid)
        start = time.time()
        try:
            if res.returncode != 0:
                raise RuntimeError(f'SIGSTOP to {pid} failed: {res.stderr.strip()[:200]}')
            self.wait(duration_s)
        finally:
            self._cont()
            end = time.time()
            row = {'kind': 'quiet_owner', 'counts_for_u2': True, 'pid': pid, 'planned_s': duration_s,
                   'start': start, 'end': end, 'duration_s': round(end - start, 3),
                   'ended_early': self._ended_early}
            self.record.write(row)
        return row


class StopRestart:
    def __init__(self, docker, container, owner_pid, record):
        self.docker, self.container, self.owner_pid, self.record = docker, container, owner_pid, record

    def run(self):
        pid = self.owner_pid()
        t = time.time()
        res = self.docker.exec(self.container, ['kill', '-TERM', str(pid)], user='root', check=False)
        row = {'kind': 'stop_restart', 'counts_for_u2': False, 'pid': pid, 'start': t, 'end': t,
               'signal_exit': res.returncode}
        self.record.write(row)
        return row
