import os
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

from hti import slowdisk
from hti.baseline import SlowdiskGate
from hti.docker import DockerCLI
from hti.slowdisk import LoadGen

from helpers import FakeRunner

HOUR = 3600.0
TI = Path(__file__).resolve().parents[1]


def test_phase_schedule_blocks_of_at_least_one_hour_total_12():
    sched = slowdisk.phase_schedule(window_s=72 * HOUR)
    assert all(end - start >= HOUR for start, end in sched)
    assert sum(end - start for start, end in sched) >= 12 * HOUR
    assert all(a[1] <= b[0] for a, b in zip(sched, sched[1:]))
    assert sched[0][0] >= 0 and sched[-1][1] <= 72 * HOUR
    with pytest.raises(ValueError):
        slowdisk.phase_schedule(window_s=11 * HOUR)
    with pytest.raises(ValueError):
        slowdisk.phase_schedule(window_s=72 * HOUR, block_s=0.5 * HOUR)


def test_phases_start_only_when_guard_allows():
    sched = [(100.0, 100.0 + HOUR)]
    ok = SlowdiskGate(True, 'x')
    assert slowdisk.should_run(200.0, sched, 'running', ok)
    assert not slowdisk.should_run(50.0, sched, 'running', ok)
    assert not slowdisk.should_run(200.0, sched, 'paused', ok)
    assert not slowdisk.should_run(200.0, sched, 'aborted', ok)
    assert not slowdisk.should_run(200.0, sched, 'running', SlowdiskGate(False, 'calibration pending'))


def test_loadgen_writes_only_under_data_mount_on_run_root(tmp_path):
    data = tmp_path / 'R' / 'data'
    data.mkdir(parents=True)
    runner = FakeRunner()
    lg = LoadGen(DockerCLI(runner), 'gw', deadline=time.time() + 60, data_dir=data, heartbeat_every=3600)
    lg.start()
    try:
        call = runner.find('docker', 'exec')[0]
        assert call[:3] == ['docker', 'exec', '-d']
        assert call[-1] == 'hti-load-loop'
        script = call[-2]
        import re
        assert script.splitlines()[0] == 'D=/opt/data/hti-load'
        targets = re.findall(r'of=(\S+)', script) + re.findall(r'(?:mkdir -p|rm -f) (\S+)', script)
        assert targets and all(t.startswith('"$D') for t in targets), targets
        assert 'oflag=direct' in script and 'conv=fsync' in script
        assert (data / 'hti-load' / 'heartbeat').exists()
    finally:
        lg.stop()
    assert (data / 'hti-load' / 'stop').exists()
    assert not (data / 'hti-load' / 'heartbeat').exists()
    with pytest.raises(ValueError):
        LoadGen(DockerCLI(FakeRunner()), 'gw', deadline=time.time() + 60, data_dir=tmp_path / 'not-data')


def test_latency_probe_measures_fsync_write_and_cold_read_every_10_s(tmp_path):
    script = slowdisk.latency_probe_script()
    assert 'os.fsync' in script and 'POSIX_FADV_DONTNEED' in script
    out = subprocess.run([sys.executable, '-c', script, str(tmp_path)], capture_output=True, text=True, check=True)
    t, fsync_ms, read_ms = out.stdout.strip().split(',')
    assert float(fsync_ms) >= 0 and float(read_ms) >= 0
    assert (tmp_path / 'hti-probe' / 'cold.bin').stat().st_size == 1024 * 1024
    calls, slept = [], []
    loop = slowdisk.ProbeLoop(run_probe=lambda: calls.append(1) or (0.0, 1.0, 2.0), sleep=slept.append,
                              out=tmp_path / 'slowdisk.csv')
    loop.run(count=3)
    assert len(calls) == 3 and slept == [10.0, 10.0, 10.0]
    assert (tmp_path / 'slowdisk.csv').read_text().splitlines()[0] == 't,fsync_ms,read_ms'


def test_condition_met_only_on_measured_p99():
    phases = [(100.0, 200.0)]
    fast = [(float(t), 5.0, 8.0) for t in range(100, 200, 10)]
    slow = fast[:-1] + [(195.0, 150.0, 20.0)]
    met, p99 = slowdisk.condition_met(slow, phases)
    assert met and p99 == 150.0
    assert slowdisk.condition_met(fast, phases) == (False, 8.0)
    outside = fast + [(300.0, 500.0, 500.0)]            # a slow sample outside any phase does not count
    assert not slowdisk.condition_met(outside, phases)[0]
    assert slowdisk.condition_met([], phases) == (False, None)


@pytest.mark.docker
def test_loadgen_self_terminates_without_heartbeat(tmp_path, standin_image):
    tag = standin_image
    run_id = 'l2-' + uuid.uuid4().hex[:8]
    data = tmp_path / 'data'
    data.mkdir()
    os.chmod(data, 0o777)
    from hti.iocontrol import device_of
    dev = device_of(data).node
    cid = subprocess.run(['docker', 'run', '-d', '--rm', '--network', 'none', '--read-only', '--tmpfs', '/tmp',
                          '--label', f'hti.run={run_id}', '--device-write-bps', f'{dev}:10485760',
                          '--mount', f'type=bind,src={data},dst=/opt/data', tag],
                         check=True, capture_output=True, text=True).stdout.strip()
    harness = None
    try:
        code = (f'import sys, time; sys.path.insert(0, {str(TI)!r})\n'
                'from hti.slowdisk import LoadGen\nfrom hti.docker import DockerCLI\n'
                f'LoadGen(DockerCLI(), {cid!r}, deadline=time.time() + 3600, data_dir={str(data)!r}, '
                'block_mib=4).start()\ntime.sleep(3600)\n')
        harness = subprocess.Popen([sys.executable, '-c', code])
        deadline = time.time() + 30
        while not slowdisk.load_running(DockerCLI(), cid):
            assert time.time() < deadline, 'load never started'
            time.sleep(1)
        harness.send_signal(signal.SIGKILL)        # the harness dies without stopping the load
        harness.wait()
        killed_at = time.time()
        while slowdisk.load_running(DockerCLI(), cid):
            assert time.time() - killed_at < 30 + 30, 'load still running 60 s after the harness died'
            time.sleep(2)
        assert time.time() - killed_at >= 15     # it ran on until the heartbeat went stale
    finally:
        if harness and harness.poll() is None:
            harness.kill()
        subprocess.run(['docker', 'rm', '-f', cid], capture_output=True)


@pytest.mark.host
def test_slow_disk_condition_reachable_on_host(host_gate):
    """At most 2 h: on the run root's disk, load under the cap raises the probe p99 past the threshold
    while the live gateway's io.pressure stays under the interim threshold. Limit: rotational disk."""
    res = slowdisk.host_reachability(host_gate)
    assert res['condition_met'] and res['gateway_pressure_ok'], res


@pytest.mark.docker
def test_loadgen_stops_at_its_deadline_while_the_heartbeat_stays_fresh(tmp_path, standin_image):
    """Review m1: the DEADLINE check alone ends the load; the heartbeat keeps beating throughout."""
    run_id = 'l2-' + uuid.uuid4().hex[:8]
    data = tmp_path / 'data'
    data.mkdir()
    os.chmod(data, 0o777)
    cid = subprocess.run(['docker', 'run', '-d', '--rm', '--network', 'none', '--read-only', '--tmpfs', '/tmp',
                          '--label', f'hti.run={run_id}', '--mount', f'type=bind,src={data},dst=/opt/data',
                          standin_image], check=True, capture_output=True, text=True).stdout.strip()
    gen = None
    try:
        start = time.time()
        gen = LoadGen(DockerCLI(), cid, deadline=start + 5, data_dir=data, heartbeat_every=1.0, block_mib=1)
        gen.start()
        while not slowdisk.load_running(DockerCLI(), cid):
            assert time.time() - start < 4, 'load did not start before its deadline'
            time.sleep(0.2)
        while slowdisk.load_running(DockerCLI(), cid):
            assert time.time() - start < 25, 'load still running 20 s after its 5 s deadline'
            time.sleep(0.5)
        stopped = time.time()
        age = stopped - gen.heartbeat.stat().st_mtime
        assert age < 5, f'heartbeat was {age:.1f} s old: the load stopped for a stale heartbeat, not the deadline'
        assert not (gen.dir / 'stop').exists(), 'the stop file was not used'
        assert stopped - start >= 4, 'the load stopped before its deadline'
    finally:
        if gen:
            gen.stop()
        subprocess.run(['docker', 'rm', '-f', cid], capture_output=True)


def test_host_reachability_runs_a_window_with_one_slow_phase_and_reports_both_series(tmp_path):
    from types import SimpleNamespace
    from hti import slowdisk as sd
    record = tmp_path / 'record'
    record.mkdir()
    made = {}

    class Run:
        run_id, docker, container = 'host-1-slowdisk', None, 'hti-gw-host-1-slowdisk'
        data = tmp_path / 'data'
        cfg = SimpleNamespace(root=tmp_path)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            made['exited'] = True

    Run.record = record

    class FakeWindow:
        def __init__(self, cfg, run_id, **kw):
            made.update(kw)
            made['run_id'] = run_id

        def run(self, duration_s):
            made['duration'] = duration_s
            for job in made['extra_jobs']:
                job[2]()
            (record / 'slowdisk.csv').write_text('t,fsync_ms,read_ms\n100,5,6\n700,150,160\n')
            (record / 'slowdisk.json').write_text('{"condition_met": true, "p99_ms": 160.0, '
                                                  '"phases": [[600, 4200]]}')

    pressure = iter([1.0, 2.0, 9.0])
    reader = SimpleNamespace(sample=lambda t: SimpleNamespace(gw_some_avg60=next(pressure), host_some_avg60=0,
                                                              host_full_avg60=0))
    gate = SimpleNamespace(config=SimpleNamespace(root=tmp_path))
    res = sd.host_reachability(gate, pin_run=lambda g, n: Run(), window_factory=FakeWindow,
                               pressure_reader=reader, threshold=5.0, baseline_s=600, phase_s=3600)
    assert made['slow_phases'] == [(600, 4200)] and made['duration'] == 600 + 3600 + 60
    assert made['duration'] <= 2 * 3600, 'the host test is bounded at 2 h'
    assert res['condition_met'] is True and res['p99_ms'] == 160.0 and res['baseline_p99_ms'] == 6.0
    assert res['gateway_some_avg60_max'] == 1.0 and res['gateway_pressure_ok'] is True
    assert made['exited']
