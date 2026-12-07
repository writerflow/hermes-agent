"""The window run loop: scheduler, record files, guard effects and `hti stop` on every abort."""
import json
import threading
from pathlib import Path

import pytest

from hti import window
from hti import config as hti_config
from hti.drivers import Driver, HitCounter
from hti.guard import GuardEvent
from hti.window import OutageSpec, Scheduler, WindowRun

from helpers import write_config


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


class FakeGuard:
    """Stands in for GuardSession: the test fires events at chosen loop times."""

    def __init__(self, on_event, script=None, clock=None):
        self.on_event, self.script, self.clock = on_event, dict(script or {}), clock
        self.started = self.stopped = False

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def pause_reason(self):
        return None

    def poll(self, rel):
        for at in sorted(list(self.script)):
            if rel >= at:
                for ev in self.script.pop(at):
                    self.on_event(ev)


class FakeOwner:
    def __init__(self, clock, record):
        self.clock, self.record, self.ended = clock, record, 0

    def run(self, duration_s):
        start = self.clock()
        row = {'kind': 'quiet_owner', 'counts_for_u2': True, 'pid': 70, 'planned_s': duration_s,
               'start': start, 'end': start + duration_s, 'duration_s': duration_s, 'ended_early': False}
        self.record.write(row)
        return row

    def end_now(self):
        self.ended += 1


class FakeLoad:
    def __init__(self, log, deadline):
        self.log, self.deadline = log, deadline

    def start(self):
        self.log.append(('start', self.deadline))
        return self

    def stop(self):
        self.log.append(('stop', self.deadline))


def _cfg(tmp_path):
    root = tmp_path / 'root'
    root.mkdir()
    cfg = hti_config.load(write_config(tmp_path, root, live_roots=[str(tmp_path / 'x')]))
    (root / 'R' / 'record').mkdir(parents=True)
    (root / 'R' / 'data').mkdir()
    return cfg


def _window(tmp_path, clock, *, script=None, stops=None, drivers=None, outages=(), phases=(), loads=None,
            runs_source=None, probe=None, **kw):
    cfg = _cfg(tmp_path)
    stops = stops if stops is not None else []
    guards = []

    def guard_factory(on_event):
        guards.append(FakeGuard(on_event, script, clock))
        return guards[-1]

    loads = loads if loads is not None else []
    w = WindowRun(cfg, 'R', docker=None, drivers=drivers or [], liveness_probe=probe or (lambda: True),
                  outages=list(outages), make_outage=lambda spec, record: FakeOwner(clock, record),
                  slow_phases=list(phases), loadgen_factory=lambda deadline: FakeLoad(loads, deadline),
                  disk_probe=lambda: (clock(), 3.0, 4.0), runs_source=runs_source,
                  guard_factory=guard_factory,
                  stop_fn=lambda cfg, run_id, docker=None, purge=False: stops.append((run_id, purge)),
                  clock=clock, sleep=clock.sleep, threads=kw.pop('threads', False), **kw)
    w._guard_poll = lambda rel: guards[0].poll(rel)   # test hook: deliver scripted events each tick
    return w, cfg, guards, stops


def _record(cfg):
    return Path(cfg.root) / 'R' / 'record'


def test_scheduler_runs_due_jobs_and_stop_scheduling_halts_only_pausable_jobs():
    s, ran = Scheduler(), []
    s.every('drive', 10, lambda: ran.append('drive'))
    s.every('observe', 10, lambda: ran.append('observe'), pausable=False)
    s.run_due(0)
    s.run_due(5)
    assert ran == ['drive', 'observe']
    s.stop_scheduling()
    s.run_due(10)
    assert ran == ['drive', 'observe', 'observe']
    s.resume_scheduling()
    s.run_due(10)
    assert ran[-1] == 'drive'


def test_scheduler_records_a_failing_job_and_keeps_going():
    s, ran = Scheduler(), []
    s.every('bad', 1, lambda: 1 / 0)
    s.every('good', 1, lambda: ran.append(1))
    s.run_due(0)
    assert ran == [1] and 'bad: ZeroDivisionError' in s.errors[0]


def test_window_writes_runs_hits_window_and_slowdisk(tmp_path):
    clock = Clock()
    counter = HitCounter()
    driver = Driver('hosted_rpc', lambda p: True, ['a', 'b'], counter)
    snaps = [{'run_key': 't1:1', 'task_id': 't1', 'card': 'c1', 'profile': 'a', 'outcome': 'completed',
              'error': None, 'started_at': clock.t + 1, 'ended_at': clock.t + 2, 'log': []}]
    w, cfg, guards, stops = _window(tmp_path, clock, drivers=[(driver, 10.0)], counter=counter,
                                    runs_source=lambda: snaps, phases=[(20.0, 40.0)])
    w.run(60.0)
    rec = _record(cfg)
    runs = [json.loads(line) for line in (rec / 'runs.jsonl').read_text().splitlines()]
    assert [r['run_id'] for r in runs] == ['t1:1'] and runs[0]['outcome'] == 'completed'
    hits = json.loads((rec / 'hits.json').read_text())
    assert hits['counts']['hosted_rpc'] == 12        # 6 ticks x 2 profiles in 60 s
    win = json.loads((rec / 'window.json').read_text())
    assert win['unpaused_hours'] == pytest.approx(60 / 3600)
    assert win['completed_turns'] == 1 and win['aborted'] is False
    sd = json.loads((rec / 'slowdisk.json').read_text())
    assert sd['phases'] == [[clock.t - 60 + 20.0, clock.t - 60 + 40.0]]
    assert sd['condition_met'] is False and sd['p99_ms'] == 4.0
    assert (rec / 'liveness.csv').read_text().count('\n') == 61   # header plus one sample a second
    assert stops == [('R', False)], 'the end of a window runs hti stop and keeps the record'


def test_slow_phase_starts_and_stops_the_load_with_a_deadline_past_the_phase_end(tmp_path):
    clock, loads = Clock(), []
    w, cfg, _g, _s = _window(tmp_path, clock, phases=[(20.0, 40.0)], loads=loads)
    t0 = clock.t
    w.run(60.0)
    assert [k for k, _ in loads] == ['start', 'stop']
    assert loads[0][1] == int(t0 + 40.0 + window.LOAD_DEADLINE_SLACK_S)


def test_guard_pause_stops_drivers_and_load_and_paused_time_is_not_counted(tmp_path):
    clock, loads = Clock(), []
    counter = HitCounter()
    driver = Driver('hosted_rpc', lambda p: True, ['a'], counter)
    script = {25.0: [GuardEvent('pause', 'pressure', 0.0)], 45.0: [GuardEvent('resume', 'cleared', 0.0)]}
    w, cfg, _g, stops = _window(tmp_path, clock, script=script, drivers=[(driver, 10.0)], counter=counter,
                                phases=[(20.0, 60.0)], loads=loads)
    w.run(60.0)
    assert counter.counts['hosted_rpc'] == 5          # 0, 10, 20; paused at 25; 45 (overdue) and 55 after the resume
    assert [k for k, _ in loads][:2] == ['start', 'stop'], 'the pause stopped the running load'
    win = json.loads((_record(cfg) / 'window.json').read_text())
    assert win['paused_s'] == pytest.approx(20.0, abs=1.0)
    assert win['unpaused_hours'] == pytest.approx(40 / 3600, abs=1 / 3600)
    guard_rows = [json.loads(x) for x in (_record(cfg) / 'guard.jsonl').read_text().splitlines()]
    assert [r['event'] for r in guard_rows] == ['pause', 'resume']


def test_guard_abort_ends_the_window_and_runs_hti_stop_once(tmp_path):
    clock = Clock()
    script = {15.0: [GuardEvent('abort', 'second strike: watchdog kill line', 0.0)]}
    w, cfg, guards, stops = _window(tmp_path, clock, script=script)
    w.run(3600.0)
    assert clock.t < 1_000_000.0 + 60, 'the loop stops soon after the abort'
    assert stops == [('R', False)]
    win = json.loads((_record(cfg) / 'window.json').read_text())
    assert win['aborted'] is True and win['abort_reason'].startswith('second strike')
    assert guards[0].stopped


def test_purge_abort_writes_the_record_first_then_runs_hti_stop_with_purge(tmp_path):
    clock = Clock()
    seen = {}
    script = {5.0: [GuardEvent('abort', 'disk docker_root at 84 %', 0.0, purge=True)]}
    w, cfg, _g, stops = _window(tmp_path, clock, script=script)
    w.stop_fn = lambda cfg_, run_id, docker=None, purge=False: (
        seen.setdefault('window_written', (_record(cfg) / 'window.json').exists()), stops.append((run_id, purge)))
    w.run(3600.0)
    assert stops == [('R', True)] and seen['window_written']


def test_an_exception_in_the_loop_runs_hti_stop_and_is_raised(tmp_path):
    clock = Clock()
    w, cfg, _g, stops = _window(tmp_path, clock)

    def boom(rel):
        if rel >= 3:
            raise KeyboardInterrupt
    w._guard_poll = boom
    with pytest.raises(KeyboardInterrupt):
        w.run(3600.0)
    assert stops == [('R', False)]
    win = json.loads((_record(cfg) / 'window.json').read_text())
    assert win['aborted'] is True and 'KeyboardInterrupt' in win['abort_reason']


def test_failed_hti_stop_is_raised_after_the_record_is_written(tmp_path):
    clock = Clock()
    w, cfg, _g, _s = _window(tmp_path, clock)

    def failing_stop(cfg_, run_id, docker=None, purge=False):
        raise RuntimeError('docker rm failed')
    w.stop_fn = failing_stop
    with pytest.raises(RuntimeError, match='docker rm failed'):
        w.run(5.0)
    assert (_record(cfg) / 'window.json').exists()


def test_outages_get_ids_and_never_overlap(tmp_path):
    clock = Clock()
    specs = [OutageSpec(10.0, 'quiet_owner', 30.0), OutageSpec(20.0, 'quiet_owner', 30.0),
             OutageSpec(50.0, 'quiet_owner', 10.0)]
    started = threading.Event()

    class SlowOwner(FakeOwner):
        def run(self, duration_s):
            started.set()
            return super().run(duration_s)

    w, cfg, _g, _s = _window(tmp_path, clock, outages=specs)
    w.make_outage = lambda spec, record: SlowOwner(clock, record)

    def sleep(s):     # fake time moves on only after a started outage thread has finished (no CI race)
        if w._outage_thread is not None:
            w._outage_thread.join(5)
        clock.sleep(s)
    w.sleep = sleep
    w.run(80.0)
    rows = [json.loads(x) for x in (_record(cfg) / 'outages.jsonl').read_text().splitlines()]
    assert [r['id'] for r in rows] == ['o1', 'o2']
    win = json.loads((_record(cfg) / 'window.json').read_text())
    assert win['outages_skipped'] == [{'at_s': 20.0, 'kind': 'quiet_owner', 'duration_s': 30.0,
                                       'why': 'another outage was still running'}]


def test_abort_ends_a_running_outage_at_once(tmp_path):
    """M2 through the window: an abort sends CONT (end_now) to the outage that is running."""
    clock = Clock()
    ended = []
    release = threading.Event()

    class BlockingOwner(FakeOwner):
        def run(self, duration_s):
            release.wait(5)
            return super().run(duration_s)

        def end_now(self):
            ended.append(1)
            release.set()

    script = {15.0: [GuardEvent('abort', 'second strike', 0.0)]}
    w, cfg, _g, stops = _window(tmp_path, clock, script=script, outages=[OutageSpec(5.0, 'quiet_owner', 600.0)])
    w.make_outage = lambda spec, record: BlockingOwner(clock, record)
    w.run(3600.0)
    assert ended and stops == [('R', False)]


def test_watchdog_lines_of_the_test_gateway_are_recorded(tmp_path):
    clock = Clock()
    w, cfg, _g, _s = _window(tmp_path, clock)
    log = Path(cfg.root) / 'R' / 'data' / 'logs' / 'gateway.log'
    log.parent.mkdir()
    log.write_text('x\n2026-12-06 CRITICAL gateway.shutdown_watchdog: Gateway event loop missed 3 consecutive '
                   'liveness probes; exiting\n')
    w.run(40.0)
    rows = [json.loads(x) for x in (_record(cfg) / 'watchdog.jsonl').read_text().splitlines()]
    assert len(rows) == 1 and 'missed 3 consecutive' in rows[0]['line']


def test_stack_samples_written_with_an_index(tmp_path):
    clock = Clock()
    dump = 'Process 70: python\n\nThread 70 (active): "MainThread"\n    run_forever (asyncio/base_events.py:641)\n'
    w, cfg, _g, _s = _window(tmp_path, clock, stack_sampler=lambda: (dump, clock(), clock() + 0.2, True),
                             stack_every_s=30.0)
    w.run(61.0)
    idx = [json.loads(x) for x in (_record(cfg) / 'stacks' / 'index.jsonl').read_text().splitlines()]
    assert len(idx) == 3 and (_record(cfg) / 'stacks' / idx[0]['file']).read_text() == dump


# ---------- the deciding window plan (used by `hti window`, run by WRI-2748) ----------

class _PlanRun:
    run_id, docker, container = 'R', None, 'hti-gw-R'
    profiles = ['root'] + [f'p{i}' for i in range(14)]
    api_key = 'k'
    data = Path('/nonexistent/R/data')
    record = Path('/nonexistent/R/record')
    cfg = None
    health = staticmethod(lambda p='root': 200)

    def owner_pid(self):
        return 70

    def stack_sampler(self):
        return lambda: ('', 0.0, 0.1, True)


def test_deciding_plan_meets_the_trd_floors_on_paper():
    """Rates x 72 h against the TRD r3 floors; whether the pin acknowledges them is the window's job."""
    plan = window.deciding_plan(_PlanRun(), 72 * 3600, stacks=True)
    per_site = {}
    for driver, period in plan['drivers']:
        per_site[driver.site] = per_site.get(driver.site, 0) + len(driver.profiles) * (72 * 3600 / period)
    assert per_site['hosted_rpc'] >= 10_000 and per_site['websocket'] >= 1_000
    assert per_site['cron_submit'] >= 500 and per_site['api_turn'] >= 2_000
    assert per_site['kanban_card'] / 15 / 3 >= 144, 'cards per profile per day'
    quiet = [o for o in plan['outages'] if o.kind == 'quiet_owner']
    for budget in (30, 75, 180):
        assert sum(1 for o in quiet if o.duration_s < budget) >= 20, budget
    assert sorted({o.duration_s for o in quiet}) == [10.0, 60.0, 150.0]
    assert sum(b - a for a, b in plan['slow_phases']) >= 12 * 3600
    assert all(b - a >= 3600 for a, b in plan['slow_phases'])
    assert plan['stack_sampler'] is not None and plan['runs_source'] is not None
    assert any(name == 'cron-deliveries' for name, _p, _f in plan['extra_jobs'])
    # api_turn_recovery (WRI-2753): on paper; H1 measures the yield. Seeding at every restart with a yield
    # of 1.0 gives restarts x sessions x followers; the floor of 20 then needs a yield of at least 20 / that.
    from hti import recovery
    restarts = sum(1 for o in plan['outages'] if o.kind == 'stop_restart')
    seeded = restarts * recovery.RECOVERY_SESSIONS_PER_RESTART * recovery.RECOVERY_FOLLOWERS * 1.0
    assert restarts == 8 and seeded >= 20
    assert any(name == 'api-recovery' for name, _p, _f in plan['extra_jobs'])
    assert plan['state'] is not None


def test_deciding_plan_outages_never_overlap_and_end_inside_the_window():
    plan = window.deciding_plan(_PlanRun(), 72 * 3600, stacks=False)
    spans = sorted((o.at_s, o.at_s + max(o.duration_s, 1.0)) for o in plan['outages'])
    assert all(a2 >= b1 for (_a1, b1), (a2, _b2) in zip(spans, spans[1:]))
    assert spans[-1][1] < 72 * 3600 and plan['stack_sampler'] is None


def test_window_cli_is_registered():
    import subprocess
    import sys
    here = Path(__file__).resolve().parents[1]
    out = subprocess.run([sys.executable, '-m', 'hti', 'window', '--help'], cwd=here, capture_output=True, text=True)
    assert out.returncode == 0 and '--hours' in out.stdout and '--run-id' in out.stdout


# ---------- review round 1 ----------

def _quiet_owner(clock, record, ready, runner, marker):
    from hti import inject
    from hti.docker import DockerCLI
    return inject.QuietOwner(DockerCLI(runner), 'gw', owner_pid=lambda: 70, record=record,
                             marker=marker, ready=ready,
                             wait=lambda s: False)


def test_pause_while_an_outage_waits_for_ready_sends_no_stop(tmp_path):
    """Review F1: ready() turning true during a pause must not stop the owner."""
    from helpers import FakeRunner
    clock, runner = Clock(), FakeRunner()
    became_ready = threading.Event()
    script = {8.0: [GuardEvent('pause', 'pressure', 0.0)]}
    w, cfg, _g, _s = _window(tmp_path, clock, script=script, outages=[OutageSpec(5.0, 'quiet_owner', 30.0)])

    def ready():
        return became_ready.is_set()
    w.make_outage = lambda spec, record: _quiet_owner(clock, record, ready, runner, tmp_path / 'marker.json')
    orig_poll = w._guard_poll

    def poll(rel):
        orig_poll(rel)
        if rel >= 10:
            became_ready.set()     # in_flight refreshed by the runs job during the pause
    w._guard_poll = poll
    w.run(40.0)
    assert not [c for c in runner.calls if '-STOP' in c]
    assert not (_record(cfg) / 'outages.jsonl').exists()


def test_window_gates_ready_on_the_pause(tmp_path):
    """Review F1: the window wraps ready() so a paused window never reports ready."""
    clock = Clock()
    seen = []
    script = {3.0: [GuardEvent('pause', 'pressure', 0.0)]}

    class Probe:
        def __init__(self, record):
            self.ready = lambda: True

        def run(self, duration_s):
            seen.append(self.ready())

        def end_now(self):
            pass
    w, cfg, _g, _s = _window(tmp_path, clock, script=script, outages=[OutageSpec(1.0, 'quiet_owner', 1.0)])
    w.make_outage = lambda spec, record: Probe(record)
    w.control.paused = True
    w.run(5.0)
    assert seen == [False]


def test_abort_while_an_outage_waits_for_ready_stops_at_once(tmp_path):
    """Review F1: an abort during the ready wait ends the outage thread at once, not after a 30 s join."""
    import time as _time
    from helpers import FakeRunner
    clock, runner = Clock(), FakeRunner()
    script = {8.0: [GuardEvent('abort', 'second strike', 0.0)]}
    w, cfg, _g, stops = _window(tmp_path, clock, script=script, outages=[OutageSpec(5.0, 'quiet_owner', 30.0)])
    w.make_outage = lambda spec, record: _quiet_owner(clock, record, lambda: False, runner,
                                                      tmp_path / 'marker.json')
    start = _time.monotonic()
    w.run(3600.0)
    assert _time.monotonic() - start < 5.0
    assert stops == [('R', False)] and not [c for c in runner.calls if '-STOP' in c]


def test_liveness_keeps_its_rate_while_drivers_block(tmp_path):
    """Review F2: a blocking driver does not starve the liveness probe (real clock, about 3 s)."""
    import csv
    import time as _time
    cfg = _cfg(tmp_path)
    counter = HitCounter()
    driver = Driver('hosted_rpc', lambda p: (_time.sleep(2.5), True)[1], ['a'], counter)
    w = WindowRun(cfg, 'R', docker=None, drivers=[(driver, 0.5)], counter=counter, liveness_probe=lambda: True,
                  guard_factory=lambda on_event: FakeGuard(on_event),
                  stop_fn=lambda *a, **k: None, tick_s=0.05, liveness_every_s=0.25)
    w.run(3.0)
    with open(_record(cfg) / 'liveness.csv') as fh:
        ts = [float(r['t']) for r in csv.DictReader(fh)]
    gaps = [b - a for a, b in zip(ts, ts[1:])]
    assert len(ts) >= 8 and max(gaps) <= 2.0, gaps


def test_guard_factory_failure_still_runs_hti_stop(tmp_path):
    """Review F4: building the guard happens inside the try, so its failure tears down."""
    clock = Clock()
    w, cfg, _g, stops = _window(tmp_path, clock)

    def bad(on_event):
        raise OSError('thresholds file missing')
    w.guard_factory = bad
    with pytest.raises(OSError):
        w.run(10.0)
    assert stops == [('R', False)]


def test_run_window_refuses_before_any_launch_when_preflight_fails(tmp_path):
    """Review F4: `hti window` runs preflight and builds the guard before PinRun launches anything."""
    from hti.launcher import Refused
    cfg = _cfg(tmp_path)
    launched = []
    with pytest.raises(Refused, match='thresholds'):
        window.run_window(cfg, 'R2', 'img', 1.0, preflight_fn=lambda c: (False, ['thresholds: missing'], {}),
                          pin_run=lambda *a, **k: launched.append(1))
    assert launched == []
    with pytest.raises(OSError, match='guard'):
        window.run_window(cfg, 'R3', 'img', 1.0, preflight_fn=lambda c: (True, [], {}),
                          guard_builder=lambda c, on_event: (_ for _ in ()).throw(OSError('guard: no thresholds')),
                          pin_run=lambda *a, **k: launched.append(1))
    assert launched == []


def test_slow_phase_decides_under_the_same_lock_as_stop(tmp_path):
    """Review F6: a pause that lands while the phase job runs stops the load it started."""
    clock, loads = Clock(), []
    w, cfg, _g, _s = _window(tmp_path, clock, phases=[(0.0, 100.0)], loads=loads)
    w._started = clock()
    entered = []
    real_factory = w.loadgen_factory

    def factory(deadline):
        entered.append(1)
        t = threading.Thread(target=lambda: (w.control.pause('pressure', 0.0)))
        t.start()
        t.join(0.2)               # the pause must wait for the lock the phase job holds
        assert t.is_alive(), 'the pause path did not wait for the phase lock'
        w._pending = t
        return real_factory(deadline)
    w.loadgen_factory = factory
    w._slow_phase()
    w._pending.join(5)
    assert [k for k, _ in loads] == ['start', 'stop']


# ---------- WRI-2753: boot-recovery park lines ----------

def test_gateway_park_lines_are_recorded(tmp_path):
    clock = Clock()
    w, cfg, _g, _s = _window(tmp_path, clock)
    log = Path(cfg.root) / 'R' / 'data' / 'logs' / 'gateway.log'
    log.parent.mkdir()
    park = ('2026-12-07 INFO gateway.session_unattended_unknown: Lost automation admission adm-1 on session '
            's-9 settled interrupted (not replayed)')
    log.write_text('unrelated line\n' + park + '\n')
    w.run(40.0)
    rows = [json.loads(x) for x in (_record(cfg) / 'gateway_events.jsonl').read_text().splitlines()]
    assert len(rows) == 1
    assert rows[0]['kind'] == 'boot_park' and rows[0]['admission_id'] == 'adm-1'
    assert rows[0]['session_id'] == 's-9' and rows[0]['line'] == park and 't' in rows[0]
    assert not (_record(cfg) / 'watchdog.jsonl').exists(), 'a park line is not a watchdog line'


# ---------- WRI-2753: API-turn recovery in the deciding window ----------

class _RecDocker:
    """Answers the restart's kill; everything else succeeds with no output."""

    def __init__(self):
        self.kills = []

    def exec(self, container, argv, **kw):
        from types import SimpleNamespace
        if argv[:1] == ['kill']:
            self.kills.append(argv)
        return SimpleNamespace(returncode=0, stdout='', stderr='')


class _RecState:
    """Per seeded session: a head and two followers. Before the restart's SIGTERM the epoch is 3, the head
    started and the followers queued; after it the epoch is 4 and the followers ran under epoch 4."""

    def __init__(self, docker):
        self.docker = docker

    def __call__(self, db, *, request_id=None, session_ids=(), payload_like=None, principal_id=None):
        restarted = bool(self.docker.kills)
        rows = []
        for sid in session_ids:
            rows.append({'admission_id': f'h-{sid}', 'target_session_id': sid, 'text': 'head',
                         'status': 'terminal' if restarted else 'started', 'owner_epoch': 3})
            for j in (1, 2):
                rows.append({'admission_id': f'f{j}-{sid}', 'target_session_id': sid, 'text': 'follower',
                             'status': 'terminal' if restarted else 'queued', 'owner_epoch': 4 if restarted else None})
        if payload_like is not None:
            rows = [r for r in rows if r['text'] in payload_like]
        return {'epoch': 4 if restarted else 3, 'workers': [], 'error': None,
                'admissions': [{'request_id': 'r', 'principal_id': 'api', 'outcome': None, 'generation': 1,
                                **{k: v for k, v in r.items() if k != 'text'}} for r in rows]}


def test_deciding_plan_wires_api_turn_recovery_confirmation(tmp_path, monkeypatch):
    import time as _time
    from hti import pin, recovery
    monkeypatch.setattr(pin, 'http_call', lambda docker, driver, url, key=None, body=None, timeout=60: (200, {}))
    cfg = _cfg(tmp_path)
    docker = _RecDocker()

    class Run(_PlanRun):
        pass
    run = Run()
    run.docker = docker
    run.data = Path(cfg.root) / 'R' / 'data'
    plan = window.deciding_plan(run, 72 * 3600, stacks=False, state=_RecState(docker))
    # only restart specs are wrapped: seeding never rides a quiet-owner outage
    rec = window._OutageRecord(tmp_path / 'o.jsonl', 'o1')
    assert isinstance(plan['make_outage'](OutageSpec(1.0, 'stop_restart'), rec), recovery.RecoveryRestart)
    assert not isinstance(plan['make_outage'](OutageSpec(1.0, 'quiet_owner', 10.0), rec), recovery.RecoveryRestart)
    clock = Clock()

    def sleep(s):                     # fake time for the loop; a little real time for the outage thread
        clock.sleep(s)
        _time.sleep(0.005)
    plan.update(drivers=[], outages=[OutageSpec(5.0, 'stop_restart')], slow_phases=[], disk_probe=None,
                stack_sampler=None, liveness_probe=lambda: True, runs_source=lambda: [],
                extra_jobs=[j for j in plan['extra_jobs'] if j[0] == 'api-recovery'])
    w = WindowRun(cfg, 'R', docker=docker, guard_factory=lambda on_event: FakeGuard(on_event),
                  stop_fn=lambda *a, **k: None, clock=clock, sleep=sleep, threads=False, **plan)
    w.run(120.0)
    rec_dir = _record(cfg)
    assert len(docker.kills) == 1
    hits = json.loads((rec_dir / 'hits.json').read_text())
    # starting values: 2 sessions x 2 followers on the root profile
    assert hits['counts'].get('api_turn_recovery') == 4
    all_rows = [json.loads(x) for x in (rec_dir / 'recoveries.jsonl').read_text().splitlines()]
    assert [r['queued'] for r in all_rows if r['result'] == 'seeded'] == [2, 2]
    rows = [r for r in all_rows if r['result'] != 'seeded']
    assert [r['result'] for r in rows] == ['confirmed'] * 4
    assert sorted(r['admission_id'] for r in rows) == ['f1-hti-rec-R-1', 'f1-hti-rec-R-2', 'f2-hti-rec-R-1',
                                                       'f2-hti-rec-R-2']
    assert json.loads((rec_dir / 'window.json').read_text())['runs_schema'] == 2
    outages = [json.loads(x) for x in (rec_dir / 'outages.jsonl').read_text().splitlines()]
    assert [o['kind'] for o in outages] == ['stop_restart'] and outages[0]['id'] == 'o1'


def test_runs_job_passes_state_and_events_to_the_tracker(tmp_path):
    clock = Clock()

    def state(db, **kw):
        return {'epoch': 1, 'admissions': [], 'workers': [], 'error': None}
    w, cfg, _g, _s = _window(tmp_path, clock, state=state)
    assert w.tracker.state is state
    assert w.tracker.events_path == _record(cfg) / 'gateway_events.jsonl'


# ---------- PR 54 advisory R2-2 (WRI-2753) ----------

def test_slow_phase_reads_want_under_the_lock(tmp_path):
    """The phase job decides `want` after it takes the lock, so a pause that lands just before
    the acquire is seen and no load starts. The race point is the lock: on the phase thread's
    first acquire, the wrapper runs the pause on that thread before it acquires."""
    clock, loads = Clock(), []
    w, cfg, _g, _s = _window(tmp_path, clock, phases=[(0.0, 100.0)], loads=loads)
    w._started = clock()
    real = w._lock
    phase_thread = threading.get_ident()

    class PauseOnFirstAcquire:
        first = True

        def __enter__(self):
            if self.first and threading.get_ident() == phase_thread:
                self.first = False                   # set before pause: pause takes this lock again
                w.control.pause('pressure', 0.0)
            return real.__enter__()

        def __exit__(self, *exc):
            return real.__exit__(*exc)
    w._lock = PauseOnFirstAcquire()
    w._slow_phase()
    assert w.control.paused
    assert w._load is None, 'a load started after the pause'
    starts = sum(1 for k, _ in loads if k == 'start')
    stops = sum(1 for k, _ in loads if k == 'stop')
    assert starts == stops


def test_runs_job_reads_park_lines_before_it_writes_rows(tmp_path):
    """Review round 1, advisory 5: a row written by the runs job sees a park line logged before that pass."""
    clock = Clock()
    owner = {'db': '/opt/data/state.db', 'session_id': 's1', 'request_id': 'r1'}

    def state(db, **kw):
        return {'epoch': 5, 'workers': [], 'error': None, 'admissions': [
            {'admission_id': 'a1', 'request_id': 'r1', 'principal_id': 'kanban', 'target_session_id': 's1',
             'status': 'terminal', 'outcome': 'interrupted', 'owner_epoch': 4, 'generation': 1}]}
    snap = {'run_key': 't1:1', 'task_id': 't1', 'card': 'c1', 'profile': 'a', 'outcome': 'crashed',
            'status': 'crashed', 'error': None, 'started_at': clock.t - 10, 'ended_at': clock.t - 5, 'log': [],
            'owner_admitted': owner}
    w, cfg, _g, _s = _window(tmp_path, clock, state=state, runs_source=lambda: [snap])
    log = Path(cfg.root) / 'R' / 'data' / 'logs' / 'gateway.log'
    log.parent.mkdir()
    log.write_text('Lost automation admission a1 on session s1 settled interrupted (not replayed)\n')
    w._started = clock()
    w._runs()
    (row,) = [json.loads(x) for x in (_record(cfg) / 'runs.jsonl').read_text().splitlines()]
    assert row['intended_park'] is True and row['park_kind'] == 'boot'
