"""Slow-disk phases: a bounded write load inside the gateway container, on the run root.

The cap (`io.max`) is fixed at container creation on the run root's disk (D-1); a phase
adds a write load under that cap so the gateway competes for the capped device. The
load writes only under `/opt/data/hti-load` (the bind-mounted run root). It stops on its
own when the harness heartbeat is older than 30 s, at its deadline (phase end + 60 s),
or when the stop file appears.

Limit: the run root is on a rotational disk, so baseline and slow-phase latency here
are not the live SSD's.
"""
from __future__ import annotations

import math
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

HOUR = 3600.0
MIN_BLOCK_S = HOUR
TOTAL_SLOW_S = 12 * HOUR
HEARTBEAT_EVERY_S = 10.0
HEARTBEAT_STALE_S = 30
PROBE_EVERY_S = 10.0
CONDITION_P99_MS = 100.0      # TRD r3 starting value; re-measure against the unthrottled baseline
LOAD_MARK = 'hti-load-loop'

LOAD_SCRIPT = '''D=/opt/data/hti-load
HB="$D/heartbeat"
DEADLINE={deadline}
BLOCK={block}
mkdir -p "$D"
while :; do
  now=$(date +%s)
  [ "$now" -ge "$DEADLINE" ] && break
  [ -e "$D/stop" ] && break
  hb=$(stat -c %Y "$HB" 2>/dev/null || echo 0)
  [ $((now - hb)) -gt {stale} ] && break
  dd if=/dev/zero of="$D/load.bin" bs=1M count=$BLOCK oflag=direct conv=fsync 2>/dev/null || break
done
rm -f "$D/load.bin"
'''


def phase_schedule(window_s, total_s=TOTAL_SLOW_S, block_s=MIN_BLOCK_S):
    """Evenly spread slow-disk blocks of `block_s` (at least 1 h) adding up to at least `total_s`."""
    if block_s < MIN_BLOCK_S:
        raise ValueError('slow-disk blocks last at least one hour (TRD r3)')
    n = math.ceil(total_s / block_s)
    if window_s < n * block_s:
        raise ValueError(f'a {window_s / HOUR:.0f} h window cannot hold {n} blocks of {block_s / HOUR:.1f} h')
    gap = (window_s - n * block_s) / n
    return [(gap / 2 + i * (block_s + gap), gap / 2 + i * (block_s + gap) + block_s) for i in range(n)]


def should_run(t, schedule, guard_state, gate) -> bool:
    return guard_state == 'running' and gate.allowed and any(a <= t < b for a, b in schedule)


class LoadGen:
    def __init__(self, docker, container, deadline, data_dir, heartbeat_every=HEARTBEAT_EVERY_S, block_mib=64):
        data_dir = Path(data_dir)
        if data_dir.name != 'data':
            raise ValueError(f'{data_dir} is not a run data folder (<root>/<run-id>/data)')
        self.docker, self.container = docker, container
        self.deadline = int(deadline)
        self.dir = data_dir / 'hti-load'
        self.heartbeat_every = heartbeat_every
        self.block = int(block_mib)
        self._stop = threading.Event()
        self._thread = None

    @property
    def heartbeat(self) -> Path:
        return self.dir / 'heartbeat'

    def _beat(self):
        while not self._stop.wait(self.heartbeat_every):
            try:
                self.heartbeat.touch()
            except OSError:
                return  # a missing heartbeat stops the load: the safe direction

    def script(self) -> str:
        return LOAD_SCRIPT.format(deadline=self.deadline, block=self.block, stale=HEARTBEAT_STALE_S)

    def start(self):
        self.dir.mkdir(exist_ok=True)
        os.chmod(self.dir, 0o777)
        (self.dir / 'stop').unlink(missing_ok=True)
        self.heartbeat.touch()
        self._stop.clear()
        self._thread = threading.Thread(target=self._beat, name='hti-load-heartbeat', daemon=True)
        self._thread.start()
        self.docker.exec(self.container, ['sh', '-c', self.script(), LOAD_MARK], detach=True)
        return self

    def stop(self):
        self._stop.set()
        if self.dir.exists():
            (self.dir / 'stop').touch()
            self.heartbeat.unlink(missing_ok=True)
        if self._thread:
            self._thread.join(timeout=self.heartbeat_every + 1)


_RUNNING_CHECK = ("import os\nm=('hti-load'+'-loop').encode()\nme=str(os.getpid())\nfound=False\n"
                  "for p in os.listdir('/proc'):\n"
                  "    if p.isdigit() and p!=me:\n"
                  "        try:\n"
                  "            found = found or m in open('/proc/'+p+'/cmdline','rb').read()\n"
                  "        except OSError:\n"
                  "            pass\n"
                  "print(int(found))\n")


def load_running(docker, container) -> bool:
    res = docker.exec(container, ['python3', '-c', _RUNNING_CHECK], check=False, timeout=30)
    return res.stdout.strip() == '1'


def latency_probe_script() -> str:
    """Python run inside the container with the data folder as argv[1]; prints t,fsync_ms,read_ms."""
    return r'''
import os, sys, time
base = os.path.join(sys.argv[1], "hti-probe")
os.makedirs(base, exist_ok=True)
cold = os.path.join(base, "cold.bin")
if not os.path.exists(cold) or os.path.getsize(cold) != 1048576:
    with open(cold, "wb") as fh:
        fh.write(os.urandom(1048576))
        fh.flush()
        os.fsync(fh.fileno())
t = time.time()
p = os.path.join(base, "w.bin")
s = time.monotonic()
fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
os.write(fd, b"x" * 4096)
os.fsync(fd)
os.close(fd)
fsync_ms = (time.monotonic() - s) * 1000
fd = os.open(cold, os.O_RDONLY)
os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
s = time.monotonic()
while os.read(fd, 65536):
    pass
read_ms = (time.monotonic() - s) * 1000
os.close(fd)
print(f"{t:.3f},{fsync_ms:.3f},{read_ms:.3f}")
'''


def run_probe_in(docker, container, data='/opt/data'):
    out = docker.exec(container, ['python3', '-c', latency_probe_script(), data], timeout=120).stdout
    t, f, r = out.strip().split(',')
    return float(t), float(f), float(r)


class ProbeLoop:
    def __init__(self, run_probe, out, sleep=time.sleep, every=PROBE_EVERY_S):
        self.run_probe, self.out, self.sleep, self.every = run_probe, Path(out), sleep, every

    def run(self, count=None, stop=None):
        new = not self.out.exists()
        with open(self.out, 'a', encoding='utf-8') as fh:
            if new:
                fh.write('t,fsync_ms,read_ms\n')
            i = 0
            while (count is None or i < count) and not (stop and stop.is_set()):
                try:
                    t, f, r = self.run_probe()
                    fh.write(f'{t},{f},{r}\n')
                    fh.flush()
                except Exception as exc:  # a failed probe is recorded, the loop goes on
                    fh.write(f'# probe failed: {type(exc).__name__}: {exc}\n')
                i += 1
                self.sleep(self.every)


def condition_met(samples, phases, threshold_ms=CONDITION_P99_MS):
    """(met, p99) of every fsync and cold-read time measured inside a slow phase."""
    vals = sorted(v for t, f, r in samples if any(a <= t < b for a, b in phases) for v in (f, r))
    if not vals:
        return False, None
    p99 = vals[max(1, math.ceil(0.99 * len(vals))) - 1]
    return p99 >= threshold_ms, p99


HOST_BASELINE_S = 600
HOST_PHASE_S = 3600


def _read_samples(path):
    import csv
    out = []
    if Path(path).exists():
        with open(path, encoding='utf-8') as fh:
            for row in csv.DictReader(line for line in fh if not line.startswith('#')):
                out.append((float(row['t']), float(row['fsync_ms']), float(row['read_ms'])))
    return out


def host_reachability(gate, pin_run=None, window_factory=None, pressure_reader=None, threshold=None,
                      baseline_s=HOST_BASELINE_S, phase_s=HOST_PHASE_S):
    """Host (Task 9, at most 2 h): one slow phase on the run root's disk after an unloaded baseline.

    Reports whether the in-container probe's p99 reached the condition and whether the live
    gateway's own `io.pressure` "some avg60" stayed under the interim threshold. Both series
    are in the run's record, which `PinRun` keeps under <root>/evidence/<run-id>/.
    Limit: the run root is a rotational disk, so this is not the live SSD's latency.
    """
    import json
    from . import baseline, pin, window as W
    if baseline_s + phase_s + W.LOAD_DEADLINE_SLACK_S > 2 * HOUR:
        raise ValueError('the slow-disk host test is bounded at 2 h')
    pin_run = pin_run or pin.PinRun
    window_factory = window_factory or W.WindowRun
    reader = pressure_reader or baseline.PressureReader()
    if threshold is None:
        threshold = baseline.check_thresholds_file(gate.config).threshold
    phases = [(baseline_s, baseline_s + phase_s)]
    with pin_run(gate, 'slowdisk') as run:
        series, holder = [], {}

        def sample_pressure():
            now = time.time()
            s = reader.sample(now)
            series.append({'t': now, 'gw_some_avg60': s.gw_some_avg60, 'host_some_avg60': s.host_some_avg60,
                           'host_full_avg60': s.host_full_avg60})

        w = window_factory(
            run.cfg, run.run_id, docker=run.docker, slow_phases=phases,
            loadgen_factory=lambda deadline: LoadGen(run.docker, run.container, deadline, run.data),
            disk_probe=lambda: run_probe_in(run.docker, run.container),
            guard_factory=lambda on_event: pin.GateGuard(
                gate, on_event, teardown=lambda purge: holder['w'].request_stop('host gate abort', purge=purge)),
            extra_jobs=[('gateway-pressure', PROBE_EVERY_S, sample_pressure)])
        holder['w'] = w
        w.run(baseline_s + phase_s + W.LOAD_DEADLINE_SLACK_S)
        summary = json.loads((run.record / 'slowdisk.json').read_text(encoding='utf-8'))
        start = summary['phases'][0][0] if summary.get('phases') else float('inf')
        base = sorted(v for t, f, r in _read_samples(run.record / 'slowdisk.csv') if t < start for v in (f, r))
        gw = [s['gw_some_avg60'] for s in series if s['gw_some_avg60'] is not None]
        result = {
            'condition_met': bool(summary.get('condition_met')), 'p99_ms': summary.get('p99_ms'),
            'baseline_p99_ms': base[max(1, math.ceil(0.99 * len(base))) - 1] if base else None,
            'threshold': threshold, 'gateway_some_avg60_max': max(gw) if gw else None,
            'gateway_pressure_ok': bool(gw) and max(gw) <= threshold, 'pressure_samples': len(series),
            'limit': 'rotational run-root disk; not the live SSD',
        }
        (run.record / 'gateway-pressure.jsonl').write_text(''.join(json.dumps(s) + '\n' for s in series),
                                                           encoding='utf-8')
        (run.record / 'host-reachability.json').write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
        return result
