"""The run loop of a window: scheduler, record files, guard effects and teardown.

`WindowRun.run(duration_s)` drives one launched test install for a window:

- a `Scheduler` runs due jobs about once a second: the loop sleeps `tick_s` (1 s) after
  each pass, so a slow job delays the next pass. Driver ticks, planned outages and the
  slow-disk load are pausable jobs; the disk-latency probe, the run tracker, the test
  gateway's log tail (watchdog and park lines), stack samples and extra jobs such as the
  API-recovery observer are observation jobs that the scheduler still runs while paused;
- the liveness probe runs on its own thread, one sample per `liveness_every_s`, and each
  driver tick runs on its own thread (one at a time per driver; a tick due while the last
  one still runs is skipped and counted in `window.json`), so a driver that blocks does
  not hold up the liveness samples or the loop (PR 54 review F2). A probe that itself
  blocks still leaves a gap: each sample is one `docker exec` round trip;
- the live-health guard (`GuardSession`) runs on its own thread. Its events go to a
  `RunControl` whose scheduler is this loop's scheduler, whose load is the running
  `LoadGen` and whose quiet owner is the running outage, so a pause or abort stops
  new work, stops the load and sends CONT before the event is recorded in `guard.jsonl`;
- on every abort (guard abort, failed guard handler, an exception or interrupt in the
  loop) the loop ends and runs `hti stop` for the run; a guard abort that asks for a
  purge runs `hti stop --purge`. A window that ends normally also runs `hti stop`
  without purge. The record is written before either, so a purge removes it too: that
  is what a disk abort asks for.

Record files written here (under `<root>/<run-id>/record/`): `liveness.csv`,
`outages.jsonl` (each row gets an `id`), `slowdisk.csv`, `runs.jsonl`, `hits.json`,
`watchdog.jsonl`, `gateway_events.jsonl`, `stacks/`, `guard.jsonl`, `window.json`
(with `runs_schema`) and `slowdisk.json`; the deciding plan's observer adds `recoveries.jsonl`.
`completed_turns` in `window.json` counts completed Kanban runs plus acknowledged
API-server turns.
"""
from __future__ import annotations

import csv
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import launcher, observer, slowdisk
from .drivers import HitCounter
from .guard import KILL_LINE
from .runcontrol import RunControl
from .runs import RunTracker

RUNS_SCHEMA = 2                     # runs.jsonl carries observed parks and adoptability (WRI-2753)

LOAD_DEADLINE_SLACK_S = 60          # the load's own deadline: phase end + 60 s (plan Task 9)
TICK_S = 1.0
LIVENESS_EVERY_S = 1.0
DISK_PROBE_EVERY_S = slowdisk.PROBE_EVERY_S
RUNS_EVERY_S = 30.0
HITS_EVERY_S = 60.0
WATCHDOG_EVERY_S = 30.0
STACK_EVERY_S = 60.0
# The pin's boot recovery logs this at INFO when it settles a lost card attempt
# (gateway/session_unattended_unknown.py); it names the admission.
PARK_LINE = re.compile(r'Lost automation admission (\S+) on session (\S+) settled interrupted \(not replayed\)')
DRIVER_JOIN_S = 10.0                # at the end, wait this long for a running driver tick or liveness sample


@dataclass
class OutageSpec:
    at_s: float                 # seconds after the window start
    kind: str                   # quiet_owner | stop_restart
    duration_s: float = 0.0


@dataclass
class _Job:
    name: str
    every: float
    fn: object
    pausable: bool
    next_at: float = 0.0


@dataclass
class Scheduler:
    """Runs periodic jobs. `stop_scheduling` holds pausable jobs until `resume_scheduling`."""
    allowed: bool = True
    jobs: list = field(default_factory=list)
    errors: list = field(default_factory=list)

    def every(self, name, period_s, fn, start_at=0.0, pausable=True):
        self.jobs.append(_Job(name, float(period_s), fn, pausable, float(start_at)))

    def at(self, name, at_s, fn):
        """A one-shot pausable job; held while paused and run once scheduling resumes."""
        self.jobs.append(_Job(name, 0.0, fn, True, float(at_s)))

    def stop_scheduling(self):
        self.allowed = False

    def resume_scheduling(self):
        self.allowed = True

    def run_due(self, now):
        for job in list(self.jobs):
            if now < job.next_at or (job.pausable and not self.allowed):
                continue
            try:
                job.fn()
            except Exception as exc:  # one failing job is recorded; the window goes on
                self.errors.append(f'{job.name}: {type(exc).__name__}: {exc}')
            if job.every:
                job.next_at = now + job.every
            else:
                self.jobs.remove(job)


class _OutageRecord:
    """Gives every outage row an id (o1, o2, …) before it is appended to outages.jsonl."""

    def __init__(self, path, oid):
        self.inner, self.oid = observer.JsonlRecord(path), oid

    def write(self, row):
        self.inner.write({'id': self.oid, **row})


class WindowRun:
    def __init__(self, cfg, run_id, *, docker, drivers=(), counter=None, liveness_probe=None,
                 outages=(), make_outage=None, slow_phases=(), loadgen_factory=None, disk_probe=None,
                 runs_source=None, side_effects=None, stack_sampler=None, stack_every_s=STACK_EVERY_S,
                 guard_factory=None, stop_fn=launcher.stop, clock=time.time, sleep=time.sleep,
                 tick_s=TICK_S, extra_jobs=(), liveness_every_s=LIVENESS_EVERY_S, threads=True, state=None):
        self.cfg, self.run_id, self.docker = cfg, run_id, docker
        self.drivers = list(drivers)                 # [(Driver, period_s)]
        self.counter = counter or HitCounter()
        self.liveness_probe = liveness_probe
        self.outages = list(outages)
        self.make_outage = make_outage               # (spec, record) -> object with run() / end_now()
        self.slow_phases = list(slow_phases)         # [(start_s, end_s)] relative to the window start
        self.loadgen_factory = loadgen_factory       # deadline (epoch s) -> LoadGen
        self.disk_probe = disk_probe                 # () -> (t, fsync_ms, read_ms)
        self.runs_source = runs_source               # () -> [run snapshot]
        self.stack_sampler = stack_sampler           # () -> (dump text, start, end, nonblocking)
        self.stack_every_s = stack_every_s
        self.guard_factory = guard_factory
        self.extra_jobs = list(extra_jobs)          # [(name, period_s, fn)], observation jobs (not paused)
        self.stop_fn = stop_fn
        self.clock, self.sleep, self.tick_s = clock, sleep, tick_s
        self.liveness_every_s = liveness_every_s
        self.threads = threads                       # False: liveness and driver ticks on the loop (tests)
        self._halt = threading.Event()
        self._liveness_thread = None
        self._driver_threads = {}
        self._driver_skips = {}
        self.record = observer.record_dir(cfg.root, run_id)
        self.data = Path(cfg.root) / run_id / 'data'
        self.side_effects = Path(side_effects) if side_effects else self.data / 'hti-side-effects.log'
        self.scheduler = Scheduler()
        self.tracker = RunTracker(self.record / 'runs.jsonl', self.record / 'outages.jsonl',
                                  side_effects=self.side_effects, clock=clock, state=state,
                                  events_path=self.record / 'gateway_events.jsonl')
        self.control = RunControl(self.scheduler, self, self, observer.JsonlRecord(self.record / 'guard.jsonl'),
                                  purge=self._request_purge, teardown=self._request_teardown)
        self._lock = threading.RLock()
        self._load = None
        self._outage = None
        self._outage_thread = None
        self._outage_busy_until = 0.0
        self._outage_n = 0
        self._skipped = []
        self._stop_requested = False
        self._purge_requested = False
        self._abort_reason = None
        self._paused_at = None
        self._paused_s = 0.0
        self._started = None
        self._log_offset = 0
        self._stack_n = 0
        self._guard_poll = lambda rel: None          # tests deliver scripted guard events here

    # ---- RunControl's load and quiet-owner sides
    # `stop` and `_slow_phase` share self._lock: a pause that lands while the phase job
    # decides waits for it, then stops the load it started (PR 54 review F6).
    def stop(self):
        """RunControl's loadgen.stop: stop the running slow-disk load, if any."""
        with self._lock:
            load, self._load = self._load, None
        if load is not None:
            load.stop()

    def end_now(self):
        """RunControl's quiet_owner.end_now: end the running outage (SIGCONT) at once."""
        with self._lock:
            outage = self._outage
        if outage is not None:
            outage.end_now()

    def _request_teardown(self, reason):
        self._stop_requested = True

    def _request_purge(self, reason):
        self._stop_requested = True
        self._purge_requested = True

    def request_stop(self, reason, purge=False):
        """End the window from outside (a host-gate abort): `hti stop`, with purge if asked."""
        (self._request_purge if purge else self._request_teardown)(reason)

    def on_guard_event(self, ev):
        now = self.clock()
        if ev.kind == 'pause' and self._paused_at is None:
            self._paused_at = now
        elif ev.kind == 'resume' and self._paused_at is not None:
            self._paused_s += now - self._paused_at
            self._paused_at = None
        if ev.kind == 'abort':
            self._abort_reason = self._abort_reason or ev.reason
        self.control.apply([ev])

    # ---- jobs
    def _rel(self):
        return self.clock() - self._started

    def _liveness(self):
        observer.LivenessProbe(self.record / 'liveness.csv', self.liveness_probe, clock=self.clock,
                               sleep=lambda s: None).run(count=1)

    def _disk(self):
        slowdisk.ProbeLoop(self.disk_probe, self.record / 'slowdisk.csv', sleep=lambda s: None).run(count=1)

    def _liveness_loop(self):
        probe = observer.LivenessProbe(self.record / 'liveness.csv', self.liveness_probe, clock=self.clock,
                                       sleep=lambda s: None)
        while not self._halt.is_set():
            t0 = time.monotonic()
            probe.run(count=1)
            self._halt.wait(max(0.0, self.liveness_every_s - (time.monotonic() - t0)))

    def _driver_tick(self, driver):
        if not self.threads:
            driver.tick()
            return
        t = self._driver_threads.get(driver.site)
        if t is not None and t.is_alive():
            self._driver_skips[driver.site] = self._driver_skips.get(driver.site, 0) + 1
            return

        def body():
            try:
                driver.tick()
            except Exception as exc:  # recorded like a scheduler job error; the window goes on
                self.scheduler.errors.append(f'driver-{driver.site}: {type(exc).__name__}: {exc}')
        t = threading.Thread(target=body, name=f'hti-driver-{driver.site}', daemon=True)
        self._driver_threads[driver.site] = t
        t.start()

    def _slow_phase(self):
        with self._lock:
            rel = self._rel()
            phase = next(((a, b) for a, b in self.slow_phases if a <= rel < b), None)
            want = phase is not None and self.scheduler.allowed and not self.control.paused
            running = self._load is not None
            if want and not running:
                deadline = self._started + phase[1] + LOAD_DEADLINE_SLACK_S
                self._load = self.loadgen_factory(int(deadline)).start()
            elif not want and running:
                self.stop()

    def _start_outage(self, spec):
        now = self.clock()
        alive = self._outage_thread is not None and self._outage_thread.is_alive()
        if alive or now < self._outage_busy_until:
            self._skipped.append({'at_s': spec.at_s, 'kind': spec.kind, 'duration_s': spec.duration_s,
                                  'why': 'another outage was still running'})
            return
        self._outage_n += 1
        inj = self.make_outage(spec, _OutageRecord(self.record / 'outages.jsonl', f'o{self._outage_n}'))
        inner_ready = getattr(inj, 'ready', None)
        if inner_ready is not None:      # a paused window never reports ready (PR 54 review F1)
            inj.ready = lambda: not self.control.paused and not self.control.aborted and inner_ready()
        with self._lock:
            self._outage = inj
        self._outage_busy_until = now + spec.duration_s

        def body():
            try:
                inj.run(spec.duration_s) if spec.kind == 'quiet_owner' else inj.run()
            finally:
                with self._lock:
                    if self._outage is inj:
                        self._outage = None
        self._outage_thread = threading.Thread(target=body, name=f'hti-outage-o{self._outage_n}', daemon=True)
        self._outage_thread.start()

    def _runs(self):
        self._log_tail()       # park lines first, so a row written now can see the line naming its admission
        self.tracker.update(self.runs_source())

    def _hits(self):
        observer.write_json(self.record / 'hits.json', self.counter.snapshot())

    def _log_tail(self):
        """Watchdog kill lines to watchdog.jsonl and boot-recovery park lines to gateway_events.jsonl."""
        log = self.data / 'logs' / 'gateway.log'
        if not log.exists():
            return
        with open(log, 'rb') as fh:
            fh.seek(self._log_offset)
            data = fh.read()
        self._log_offset += len(data)
        for line in data.decode('utf-8', 'replace').splitlines():
            if KILL_LINE.search(line):
                observer.append_jsonl(self.record / 'watchdog.jsonl', {'t': self.clock(), 'line': line.strip()})
            m = PARK_LINE.search(line)
            if m:
                observer.append_jsonl(self.record / 'gateway_events.jsonl', {
                    'kind': 'boot_park', 'admission_id': m.group(1), 'session_id': m.group(2),
                    't': self.clock(), 'line': line.strip()})

    def _stack(self):
        text, start, end, nonblocking = self.stack_sampler()
        self._stack_n += 1
        name = f'stack-{self._stack_n:05d}.txt'
        (self.record / 'stacks').mkdir(exist_ok=True)
        (self.record / 'stacks' / name).write_text(text, encoding='utf-8')
        observer.append_jsonl(self.record / 'stacks' / 'index.jsonl',
                              {'file': name, 'start': start, 'end': end, 'nonblocking': nonblocking})

    def _plan(self):
        s = self.scheduler
        if self.liveness_probe is not None and not self.threads:
            s.every('liveness', self.liveness_every_s, self._liveness, pausable=False)
        if self.disk_probe is not None:
            s.every('disk-probe', DISK_PROBE_EVERY_S, self._disk, pausable=False)
        if self.slow_phases and self.loadgen_factory is not None:
            s.every('slow-phase', DISK_PROBE_EVERY_S, self._slow_phase, pausable=False)
        for driver, period in self.drivers:
            s.every(f'driver-{driver.site}', period, lambda d=driver: self._driver_tick(d))
        for spec in self.outages:
            s.at(f'outage-{spec.kind}-{spec.at_s:g}', spec.at_s, lambda spec=spec: self._start_outage(spec))
        if self.runs_source is not None:
            s.every('runs', RUNS_EVERY_S, self._runs, pausable=False)
        s.every('hits', HITS_EVERY_S, self._hits, start_at=HITS_EVERY_S, pausable=False)
        s.every('log-tail', WATCHDOG_EVERY_S, self._log_tail, pausable=False)
        if self.stack_sampler is not None:
            s.every('stacks', self.stack_every_s, self._stack, pausable=False)
        for name, period, fn in self.extra_jobs:
            s.every(name, period, fn, pausable=False)

    # ---- the loop
    def run(self, duration_s):
        self.record.mkdir(parents=True, exist_ok=True)
        self._started = self.clock()
        guard, exc_seen = None, None
        try:
            self._plan()
            guard = self.guard_factory(self.on_guard_event)
            guard.start()
            if self.threads and self.liveness_probe is not None:
                self._liveness_thread = threading.Thread(target=self._liveness_loop, name='hti-liveness',
                                                         daemon=True)
                self._liveness_thread.start()
            end = self._started + duration_s
            while self.clock() < end and not self.control.aborted and not self._stop_requested:
                rel = self._rel()
                self._guard_poll(rel)
                if self.control.aborted or self._stop_requested:
                    break
                self.scheduler.run_due(rel)
                self.sleep(self.tick_s)
        except BaseException as exc:  # an interrupt or a bug: record it, tear down, re-raise
            exc_seen = exc
            self._abort_reason = self._abort_reason or f'window loop: {type(exc).__name__}: {exc}'
            self._stop_requested = True
            raise
        finally:
            self._finish(guard, exc_seen)

    def _finish(self, guard, exc_seen):
        errors = []

        def attempt(fn):
            try:
                fn()
            except Exception as exc:  # every step runs; the first failure is raised at the end
                errors.append(exc)

        if guard is not None:
            attempt(guard.stop)
        self.scheduler.stop_scheduling()
        attempt(self.stop)
        attempt(self.end_now)
        self._halt.set()
        if self._outage_thread is not None:
            self._outage_thread.join(timeout=30)    # end_now cancels a waiting outage; this is a backstop
        for t in [self._liveness_thread, *self._driver_threads.values()]:
            if t is not None:
                t.join(timeout=DRIVER_JOIN_S)
        if self._paused_at is not None:
            self._paused_s += self.clock() - self._paused_at
            self._paused_at = None
        if self.runs_source is not None:
            attempt(self._runs)
        attempt(self.tracker.flush)
        attempt(self._hits)
        attempt(self._write_window)
        attempt(self._write_slowdisk)
        aborted = self.control.aborted or exc_seen is not None or self._stop_requested
        attempt(lambda: self.stop_fn(self.cfg, self.run_id, docker=self.docker,
                                     purge=bool(aborted and self._purge_requested)))
        if errors and exc_seen is None:
            raise errors[0]

    def _write_window(self):
        ended = self.clock()
        elapsed = ended - self._started
        unpaused = max(0.0, elapsed - self._paused_s)
        aborted = self.control.aborted or self._abort_reason is not None
        observer.write_json(self.record / 'window.json', {
            'run_id': self.run_id, 'started': self._started, 'ended': ended, 'elapsed_s': round(elapsed, 3),
            'paused_s': round(self._paused_s, 3), 'unpaused_hours': unpaused / 3600.0,
            'completed_turns': self.tracker.completed + self.counter.counts.get('api_turn', 0),
            'aborted': bool(aborted), 'abort_reason': self._abort_reason,
            'purge_requested': self._purge_requested, 'outages_started': self._outage_n,
            'driver_ticks_skipped': dict(self._driver_skips),
            'outages_skipped': self._skipped, 'scheduler_errors': list(self.scheduler.errors),
            'runs_schema': RUNS_SCHEMA,
        })

    def _write_slowdisk(self):
        phases = [[self._started + a, self._started + b] for a, b in self.slow_phases]
        samples = []
        path = self.record / 'slowdisk.csv'
        if path.exists():
            with open(path, encoding='utf-8') as fh:
                rows = (line for line in fh if not line.startswith('#'))
                for row in csv.DictReader(rows):
                    samples.append((float(row['t']), float(row['fsync_ms']), float(row['read_ms'])))
        met, p99 = slowdisk.condition_met(samples, phases)
        observer.write_json(self.record / 'slowdisk.json', {
            'condition_met': bool(met), 'p99_ms': p99, 'threshold_ms': slowdisk.CONDITION_P99_MS,
            'phases': phases, 'samples': len(samples),
            'limit': 'run root on a rotational disk: not the live SSD latency',
        })


# ---------- the deciding window (WRI-2748 runs it with `hti window`) ----------

DECIDING_RATES = {               # (period s, profiles): starting rates chosen here, sized against the TRD r3 floors
    'hosted_rpc': (60.0, 3),
    'websocket': (300.0, 3),
    'api_turn': (60.0, 3),
    'cron_submit': (1800.0, 15),
    'kanban_card': (600.0, 15),  # one card per profile per 10 minutes (drivers.card_rate_floor)
}
QUIET_ROTATION_S = (10.0, 60.0, 150.0)
QUIET_EVERY_S = 3600.0
QUIET_FIRST_S = 1800.0
STOP_RESTART_EVERY_S = 8 * 3600.0


def deciding_plan(run, window_s, stacks=True, state=None) -> dict:
    """WindowRun keyword arguments for a deciding window on a PinRun `run`.

    Quiet-owner outages rotate 10/60/150 s once an hour (72 in 72 h, so each worker-ending
    budget sees at least 20 shorter outages); a stop-and-restart outage every 8 h, between
    them; slow-disk blocks per `slowdisk.phase_schedule`.

    API-turn recovery (WRI-2753): every stop-and-restart outage is wrapped in a
    `recovery.RecoveryRestart` that seeds queued API turns on the root profile first, and an
    observation job confirms the ones the restarted owner runs. With the starting values that
    is 8 restarts x 2 sessions x 2 followers = 32 seeded turns in 72 h on paper; the floor of
    20 needs a yield of at least 0.625, which is unproven until the host check (Task H1).
    Quiet-owner outages are not seeded. One `state.StateReader` (or `state`, for tests)
    serves the run tracker and the recovery observer.
    """
    from . import inject, pin, recovery
    from .drivers import Driver
    from .state import StateReader
    counter = HitCounter()
    reader = state or StateReader(run.docker, run.run_id)
    named = [p for p in run.profiles if p != 'root'] or list(run.profiles)
    key = lambda: run.api_key  # noqa: E731
    clients = {
        'hosted_rpc': pin.WsRpc(run.docker, run.run_id, 'session.create', params=pin.hosted_rpc_params),
        'websocket': pin.WsRpc(run.docker, run.run_id, 'session.list'),
        'api_turn': pin.ApiTurn(run.docker, run.run_id, key),
        'cron_submit': pin.CronDriver(run.docker, run.run_id, run.data),
        'kanban_card': pin.KanbanSubmitter(run.docker, run.run_id, model='hti-card'),
    }
    drivers = [(Driver(site, clients[site], (list(run.profiles) if n >= len(run.profiles) else named[:n]),
                       counter), period) for site, (period, n) in DECIDING_RATES.items()]
    sub, cron = clients['kanban_card'], clients['cron_submit']
    marker = Path(run.data).parent / 'owner-stopped.json'
    record = Path(run.data).parent / 'record'
    observer_ = recovery.ApiRecoveryObserver(reader, counter, record / 'recoveries.jsonl')
    seeder = recovery.ApiRecoverySeeder(run.docker, run.run_id, key, list(run.profiles)[:1], reader, counter,
                                        observer=observer_)
    outages, i, t = [], 0, QUIET_FIRST_S
    while t + max(QUIET_ROTATION_S) < window_s:
        outages.append(OutageSpec(t, 'quiet_owner', QUIET_ROTATION_S[i % len(QUIET_ROTATION_S)]))
        i += 1
        t += QUIET_EVERY_S
    t = STOP_RESTART_EVERY_S
    while t < window_s - 60:
        outages.append(OutageSpec(t, 'stop_restart', 0.0))
        t += STOP_RESTART_EVERY_S
    outages.sort(key=lambda o: o.at_s)

    def make_outage(spec, record):
        if spec.kind == 'stop_restart':
            return recovery.RecoveryRestart(inject.StopRestart(run.docker, run.container, run.owner_pid, record),
                                            seeder)
        return inject.QuietOwner(run.docker, run.container, run.owner_pid, record, marker,
                                 ready=lambda: inject.gate_ready(sub.in_flight()))

    def cron_deliveries():
        counter.counts['cron_delivery'] = sum(cron.deliveries().values())

    return dict(
        drivers=drivers, counter=counter, liveness_probe=lambda: run.health('root') == 200,
        outages=outages, make_outage=make_outage,
        slow_phases=slowdisk.phase_schedule(window_s),
        loadgen_factory=lambda deadline: slowdisk.LoadGen(run.docker, run.container, deadline, run.data),
        disk_probe=lambda: slowdisk.run_probe_in(run.docker, run.container),
        runs_source=sub.snapshots, stack_sampler=run.stack_sampler() if stacks else None,
        stack_every_s=STACK_EVERY_S, state=reader,
        extra_jobs=[('cron-deliveries', 300.0, cron_deliveries), ('api-recovery', 30.0, observer_.poll)],
    )


def _default_guard(cfg, on_event):
    from .guard import GuardSession
    return GuardSession.for_config(cfg, on_event=on_event)


def _default_preflight(cfg):
    from .preflight import preflight
    return preflight(cfg)


def run_window(cfg, run_id, image, hours, control=False, docker=None, *, preflight_fn=None,
               guard_builder=None, pin_run=None):
    """`hti window`: launch the image, run a deciding window under the live guard, keep the record.

    Before anything is launched it runs `hti preflight` (thresholds, io weight, docker root,
    disk budgets) and builds the live guard, so a missing thresholds file
    refuses with no container started (PR 54 review F4). Every abort the loop sees runs
    `hti stop` (purge only when the guard asks for it); a normal end runs `hti stop` and
    keeps `<root>/<run-id>/record/` for `hti decide`.
    """
    from . import pin
    ok, reasons, _ = (preflight_fn or _default_preflight)(cfg)
    if not ok:
        raise launcher.Refused('preflight refused: ' + '; '.join(reasons))
    holder = {}
    guard = (guard_builder or _default_guard)(cfg, lambda ev: holder['w'].on_guard_event(ev))
    gate = pin.StandaloneGate(cfg, image, run_id)
    with (pin_run or pin.PinRun)(gate, run_id, image=image, control=control, docker=docker,
                                 purge_on_exit=False) as run:
        w = holder['w'] = WindowRun(cfg, run.run_id, docker=run.docker, guard_factory=lambda on_event: guard,
                                    **deciding_plan(run, hours * 3600.0, stacks=bool(cfg.stacks_image)))
        w.run(hours * 3600.0)
    return {'run_id': run_id, 'record': str(observer.record_dir(cfg.root, run_id))}
