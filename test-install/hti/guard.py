"""Live-health guard (TRD r3, "Protecting the live install during the run").

Rules, with TRD r3 values:
- a loop-watchdog kill line, a MainPID change or an NRestarts increase is a strike:
  pause at once; resume after 60 minutes with no further strike; a second strike aborts;
- the live gateway's own cgroup `io.pressure` "some avg60" above the threshold for
  5 minutes pauses; back below for 10 minutes resumes (the host figure is recorded only);
- any watched mount at or above its abort limit (84 % for the Docker root) aborts and
  requests a purge;
- any read failure pauses (fail safe toward the live install); 10 minutes after the last
  failed read the run may resume (starting value, not from the TRD).
Paused time does not count toward the window.

Limit: a watchdog strike that does not kill leaves no log line and no unit change, so
this guard cannot see it.
"""
from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .disk import use_percent

KILL_LINE = re.compile(r'gateway\.shutdown_watchdog: Gateway event loop missed \d+ consecutive liveness probes')
STRIKE_QUIET_S = 60 * 60
PRESSURE_PAUSE_S = 5 * 60
PRESSURE_RESUME_S = 10 * 60
READ_RESUME_S = 10 * 60
OBSERVE_EVERY_S = 10.0


@dataclass
class Thresholds:
    gw_some_avg60: float
    source: str


@dataclass
class GuardConfig:
    disk_abort: dict


@dataclass
class Observation:
    t: float
    log_lines: list = field(default_factory=list)
    main_pid: int | None = None
    n_restarts: int | None = None
    gw_some_avg60: float | None = None
    host_some_avg60: float | None = None
    host_full_avg60: float | None = None
    mounts: dict = field(default_factory=dict)
    read_error: str | None = None


@dataclass
class GuardEvent:
    kind: str          # pause | resume | abort
    reason: str
    t: float
    purge: bool = False


class Guard:
    def __init__(self, config: GuardConfig, thresholds: Thresholds):
        self.config = config
        self.thresholds = thresholds
        self.state = 'running'
        self.strikes = 0
        self.reasons: dict[str, str] = {}
        self.log: list[dict] = []
        self.start_t = None
        self.paused_total = 0.0
        self.paused_at = None
        self._pid = None
        self._restarts = None
        self._last_strike = None
        self._over_since = None
        self._under_since = None
        self._last_read_error = None

    # ---- helpers
    def _emit(self, events, kind, reason, t, purge=False):
        ev = GuardEvent(kind, reason, t, purge)
        events.append(ev)
        self.log.append({'kind': kind, 'reason': reason, 't': t, 'purge': purge})

    def _pause_reason(self, events, key, reason, t):
        was_running = not self.reasons
        self.reasons[key] = reason
        if was_running:
            self.state = 'paused'
            self.paused_at = t
            self._emit(events, 'pause', reason, t)

    def _abort(self, events, reason, t, purge):
        if self.state == 'paused' and self.paused_at is not None:
            self.paused_total += t - self.paused_at
            self.paused_at = None
        self.state = 'aborted'
        self._emit(events, 'abort', reason, t, purge)

    def _strike_seen(self, obs) -> str | None:
        why = []
        if any(KILL_LINE.search(line) for line in obs.log_lines):
            why.append('watchdog kill line')
        if obs.main_pid is not None:
            if self._pid is not None and obs.main_pid != self._pid:
                why.append(f'MainPID {self._pid} -> {obs.main_pid}')
            self._pid = obs.main_pid
        if obs.n_restarts is not None:
            if self._restarts is not None and obs.n_restarts > self._restarts:
                why.append(f'NRestarts {self._restarts} -> {obs.n_restarts}')
            self._restarts = obs.n_restarts
        return ', '.join(why) or None

    # ---- main step
    def step(self, obs: Observation) -> list[GuardEvent]:
        events: list[GuardEvent] = []
        if self.state == 'aborted':
            return events
        if self.start_t is None:
            self.start_t = obs.t
        t = obs.t

        for name, pct in (obs.mounts or {}).items():
            limit = self.config.disk_abort.get(name)
            if limit is not None and pct >= limit:
                self._abort(events, f'disk {name} at {pct} %, abort limit {limit} %', t, purge=True)
                return events

        strike = self._strike_seen(obs)
        if strike:
            self.strikes += 1
            self._last_strike = t
            if self.strikes >= 2:
                self._abort(events, f'second strike: {strike}', t, purge=False)
                return events
            self._pause_reason(events, 'strike', f'strike: {strike}', t)

        if obs.read_error:
            self._last_read_error = t
            self._pause_reason(events, 'read', f'read failure: {obs.read_error}', t)
        else:
            gw = obs.gw_some_avg60
            if gw is not None and gw > self.thresholds.gw_some_avg60:
                self._under_since = None
                if self._over_since is None:
                    self._over_since = t
                if t - self._over_since >= PRESSURE_PAUSE_S and 'pressure' not in self.reasons:
                    self._pause_reason(events, 'pressure',
                                       f'pressure: gateway io some avg60 {gw} > {self.thresholds.gw_some_avg60} '
                                       'for 5 minutes', t)
            else:
                self._over_since = None
                if 'pressure' in self.reasons:
                    if self._under_since is None:
                        self._under_since = t
                    if t - self._under_since >= PRESSURE_RESUME_S:
                        del self.reasons['pressure']
                        self._under_since = None

        if 'strike' in self.reasons and not strike and t - self._last_strike >= STRIKE_QUIET_S:
            del self.reasons['strike']
        if 'read' in self.reasons and not obs.read_error and t - self._last_read_error >= READ_RESUME_S:
            del self.reasons['read']

        if self.state == 'paused' and not self.reasons:
            self.state = 'running'
            self.paused_total += t - self.paused_at
            self.paused_at = None
            self._emit(events, 'resume', 'all pause reasons cleared', t)
        return events

    def abort(self, reason: str, t: float, purge: bool = False) -> list[GuardEvent]:
        """Abort from outside the readings (a failed event handler). No-op once aborted."""
        events: list[GuardEvent] = []
        if self.state != 'aborted':
            self._abort(events, reason, t, purge)
        return events

    def window_seconds(self, now: float) -> float:
        if self.start_t is None:
            return 0.0
        paused = self.paused_total + ((now - self.paused_at) if self.paused_at is not None else 0.0)
        return now - self.start_t - paused

    def pause_reason(self) -> str | None:
        if self.state == 'aborted':
            return self.log[-1]['reason']
        return '; '.join(self.reasons.values()) or None


# ---------------- live reader ----------------

def parse_pressure(text: str) -> dict:
    out = {}
    for line in text.splitlines():
        parts = line.split()
        if not parts:
            continue
        out[parts[0]] = {k: float(v) for k, _, v in (p.partition('=') for p in parts[1:])}
    return out


def parse_show(text: str) -> dict:
    return dict(line.split('=', 1) for line in text.splitlines() if '=' in line)


def systemctl_runner(argv):
    p = subprocess.run(argv, capture_output=True, text=True, timeout=15)
    return p


def read_text_ro(path, opener=os.open) -> str:
    fd = opener(str(path), os.O_RDONLY)
    with os.fdopen(fd, 'rb') as fh:
        return fh.read().decode('utf-8', 'replace')


class LiveReader:
    """Reads live state only: the gateway log (tailed), the unit's properties, pressure files, statvfs."""

    UNIT = 'hermes-gateway.service'

    def __init__(self, log_path, mounts, cgroup_root='/sys/fs/cgroup', proc_pressure='/proc/pressure/io',
                 runner=systemctl_runner, statvfs=os.statvfs, opener=os.open, unit=UNIT):
        self.log_path = Path(log_path)
        self.mounts = dict(mounts)
        self.cgroup_root = Path(cgroup_root)
        self.proc_pressure = Path(proc_pressure)
        self.runner = runner
        self.statvfs = statvfs
        self.opener = opener
        self.unit = unit
        self._offset = None

    def show(self) -> dict:
        res = self.runner(['systemctl', '--user', 'show', self.unit, '-p', 'ControlGroup', '-p', 'MainPID',
                           '-p', 'NRestarts'])
        if res.returncode != 0:
            raise OSError(f'systemctl show exited {res.returncode}: {res.stderr.strip()[:200]}')
        return parse_show(res.stdout)

    def _tail(self) -> list[str]:
        fd = self.opener(str(self.log_path), os.O_RDONLY)
        with os.fdopen(fd, 'rb') as fh:
            size = os.fstat(fh.fileno()).st_size
            if self._offset is None or size < self._offset:  # first read, or the log was rotated
                self._offset = size if self._offset is None else 0
                if self._offset == size:
                    return []
            fh.seek(self._offset)
            data = fh.read()
            self._offset += len(data)
        return data.decode('utf-8', 'replace').splitlines()

    def observe(self, t: float) -> Observation:
        obs = Observation(t=t)
        errors = []
        try:
            props = self.show()
            obs.main_pid = int(props.get('MainPID', '0')) or None
            obs.n_restarts = int(props.get('NRestarts', '0'))
            cg = props.get('ControlGroup', '').lstrip('/')
            if not cg:
                raise OSError('unit has no ControlGroup')
            gw = parse_pressure(read_text_ro(self.cgroup_root / cg / 'io.pressure', self.opener))
            obs.gw_some_avg60 = gw['some']['avg60']
        except (OSError, KeyError, ValueError) as exc:
            errors.append(f'systemctl/cgroup: {exc}')
        try:
            host = parse_pressure(read_text_ro(self.proc_pressure, self.opener))
            obs.host_some_avg60 = host['some']['avg60']
            obs.host_full_avg60 = host.get('full', {}).get('avg60')
        except (OSError, KeyError, ValueError) as exc:
            errors.append(f'{self.proc_pressure.name}: {exc}')
        try:
            obs.log_lines = self._tail()
        except OSError as exc:
            errors.append(f'gateway log: {exc}')
        for name, path in self.mounts.items():
            try:
                obs.mounts[name] = use_percent(self.statvfs(path))
            except OSError as exc:
                errors.append(f'statvfs {name}: {exc}')
        obs.read_error = '; '.join(errors) or None
        return obs


class GuardSession:
    """Runs LiveReader + Guard on a thread; `on_event` receives every pause, resume and abort."""

    def __init__(self, reader, guard, on_event=None, interval=OBSERVE_EVERY_S, clock=time.monotonic):
        self.reader, self.guard = reader, guard
        self.on_event = on_event or (lambda ev: None)
        self.interval, self.clock = interval, clock
        self.handler_errors: list[str] = []
        self._stop = threading.Event()
        self._thread = None

    @classmethod
    def for_config(cls, cfg, on_event=None):
        from .baseline import check_thresholds_file
        th = check_thresholds_file(cfg)
        mounts = {'docker_root': str(cfg.docker_root), 'run_root': str(cfg.root)}
        reader = LiveReader(Path(cfg.gateway_log), mounts)
        guard = Guard(GuardConfig({k: cfg.limit(k, 'abort') for k in mounts}),
                      Thresholds(th.threshold, th.rule))
        return cls(reader, guard, on_event)

    def _deliver(self, ev) -> bool:
        try:
            self.on_event(ev)
            return True
        except Exception as exc:  # a failed handler must not end the guard; record it and abort
            self.handler_errors.append(f'{ev.kind} handler: {type(exc).__name__}: {exc}')
            return False

    def tick(self):
        t = self.clock()
        for ev in self.guard.step(self.reader.observe(t)):
            if not self._deliver(ev) and ev.kind != 'abort':
                for ab in self.guard.abort(f'{ev.kind} handler failed: {self.handler_errors[-1]}', t):
                    self._deliver(ab)

    def _loop(self):
        while not self._stop.is_set() and self.guard.state != 'aborted':
            try:
                self.tick()
            except Exception as exc:  # an unexpected reader error: record it and abort, never die silently
                self.handler_errors.append(f'guard tick: {type(exc).__name__}: {exc}')
                for ab in self.guard.abort(f'guard tick failed: {exc}', self.clock()):
                    self._deliver(ab)
            self._stop.wait(self.interval)

    def start(self):
        self.tick()
        self._thread = threading.Thread(target=self._loop, name='hti-guard', daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=self.interval + 5)

    def pause_reason(self):
        return self.guard.pause_reason()
