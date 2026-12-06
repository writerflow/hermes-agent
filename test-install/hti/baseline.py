"""`hti baseline`: sample the live gateway's I/O pressure (read only) and derive the guard threshold.

Starting rules (re-measure; WRI-2748 runs the day-long baseline):
- deciding threshold from a day baseline: max(2 x p99, p99 + 5.0) of "some avg60";
- interim threshold for host tests from a 10-minute sample: max(2 x p95, 5.0), and the
  host test does not start when that p95 is already above 5.0;
- if the gateway's cgroup pressure cannot be read, slow-disk phases stay off until a
  15-minute calibration at the planned load keeps the host "full avg60" under 10 (the
  host notes' 10 % rule, via TRD r3). That is a host-wide proxy, not the gateway's own latency.
"""
from __future__ import annotations

import math
import os
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path

from .guard import parse_pressure, parse_show, read_text_ro, systemctl_runner
from .paths import is_within

INTERVAL_S = 10.0
INTERIM_SAMPLES = 60          # 10 minutes at 10 s
INTERIM_P95_CEILING = 5.0
INTERIM_FLOOR = 5.0
DAY_MARGIN = 5.0
CALIBRATION_S = 15 * 60
HOST_FULL_LIMIT = 10.0


class BaselineRefused(Exception):
    exit_code = 2


@dataclass
class PressureSample:
    t: float
    gw_some_avg60: float | None
    host_some_avg60: float | None
    host_full_avg60: float | None


class PressureReader:
    UNIT = 'hermes-gateway.service'

    def __init__(self, cgroup_root='/sys/fs/cgroup', proc_pressure='/proc/pressure/io',
                 runner=systemctl_runner, opener=os.open, unit=UNIT):
        self.cgroup_root = Path(cgroup_root)
        self.proc_pressure = Path(proc_pressure)
        self.runner, self.opener, self.unit = runner, opener, unit

    def cgroup_path(self) -> Path:
        res = self.runner(['systemctl', '--user', 'show', self.unit, '-p', 'ControlGroup'])
        if res.returncode != 0:
            raise OSError(f'systemctl show exited {res.returncode}')
        cg = parse_show(res.stdout).get('ControlGroup', '').lstrip('/')
        if not cg:
            raise OSError('unit has no ControlGroup')
        return self.cgroup_root / cg / 'io.pressure'

    def sample(self, t) -> PressureSample:
        try:
            gw = parse_pressure(read_text_ro(self.cgroup_path(), self.opener))['some']['avg60']
        except (OSError, KeyError):
            gw = None
        host = parse_pressure(read_text_ro(self.proc_pressure, self.opener))
        return PressureSample(t, gw, host['some']['avg60'], host.get('full', {}).get('avg60'))


def sample_series(reader, duration_s, interval_s=INTERVAL_S, sleep=time.sleep, clock=time.monotonic):
    n = int(duration_s // interval_s)
    out = []
    for i in range(n):
        out.append(reader.sample(clock()))
        if i < n - 1:
            sleep(interval_s)
    return out


def percentile(values, p) -> float:
    """Nearest-rank percentile."""
    vals = sorted(v for v in values if v is not None)
    if not vals:
        raise BaselineRefused('no samples')
    k = max(1, math.ceil(p / 100 * len(vals)))
    return float(vals[k - 1])


def _gw(samples):
    vals = [s.gw_some_avg60 for s in samples if s.gw_some_avg60 is not None]
    if not vals:
        raise BaselineRefused('no readable gateway pressure samples')
    return vals


def derive_threshold(samples) -> float:
    p99 = percentile(_gw(samples), 99)
    return max(2 * p99, p99 + DAY_MARGIN)


@dataclass
class Interim:
    allowed: bool
    threshold: float | None
    p95: float | None
    reason: str = ''


def interim_threshold(samples) -> Interim:
    if len(samples) < INTERIM_SAMPLES:
        return Interim(False, None, None, f'need 10 minutes of samples ({INTERIM_SAMPLES}), have {len(samples)}')
    p95 = percentile(_gw(samples), 95)
    if p95 > INTERIM_P95_CEILING:
        return Interim(False, None, p95, f'gateway some avg60 p95 {p95} is above 5.0; the host is busy')
    return Interim(True, max(2 * p95, INTERIM_FLOOR), p95)


def _toml_value(v):
    if isinstance(v, str):
        return '"' + v.replace('\\', '\\\\').replace('"', '\\"') + '"'
    if isinstance(v, bool):
        return 'true' if v else 'false'
    return repr(float(v)) if isinstance(v, float) else str(v)


def write_thresholds(cfg, out_name, samples, rule) -> Path:
    out = Path(cfg.root) / out_name
    if not is_within(out, cfg.root) or Path(os.path.realpath(out)).parent != Path(os.path.realpath(cfg.root)):
        raise BaselineRefused(f'{out_name} must be a file directly under the run root {cfg.root}')
    gw = _gw(samples)
    stats = {k: percentile(gw, p) for k, p in (('p50', 50), ('p95', 95), ('p99', 99))}
    if rule == 'day':
        threshold = derive_threshold(samples)
        allowed, why = True, ''
    elif rule == 'interim':
        res = interim_threshold(samples)
        threshold, allowed, why = res.threshold, res.allowed, res.reason
    else:
        raise BaselineRefused(f'unknown rule {rule!r}')
    host = [s.host_some_avg60 for s in samples if s.host_some_avg60 is not None]
    lines = [f'rule = {_toml_value(rule)}', f'samples = {len(samples)}',
             f'interval_s = {_toml_value(INTERVAL_S)}', f'allowed = {_toml_value(allowed)}',
             f'threshold = {_toml_value(threshold) if threshold is not None else -1.0}']
    if why:
        lines.append(f'reason = {_toml_value(why)}')
    lines.append('[gateway_some_avg60]')
    lines += [f'{k} = {_toml_value(v)}' for k, v in stats.items()]
    if host:
        lines.append('[host_some_avg60]')
        lines += [f'{k} = {_toml_value(percentile(host, p))}' for k, p in (('p50', 50), ('p95', 95), ('p99', 99))]
    out.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return out


@dataclass
class ThresholdFile:
    rule: str
    threshold: float


def check_thresholds_file(cfg) -> ThresholdFile:
    path = cfg.thresholds_file
    if path is None:
        raise BaselineRefused('no thresholds_file in the config; run hti baseline first')
    path = Path(path) if Path(path).is_absolute() else Path(cfg.root) / path
    if not path.exists():
        raise BaselineRefused(f'thresholds file {path} not found; run hti baseline first')
    data = tomllib.loads(path.read_text(encoding='utf-8'))
    if data.get('rule') == 'interim':
        p95 = data.get('gateway_some_avg60', {}).get('p95', math.inf)
        if not data.get('allowed') or p95 > INTERIM_P95_CEILING:
            raise BaselineRefused(f'interim baseline p95 {p95} is above 5.0; host tests do not start')
    if data.get('threshold', -1) <= 0:
        raise BaselineRefused('thresholds file has no usable threshold')
    return ThresholdFile(data.get('rule', ''), float(data['threshold']))


@dataclass
class SlowdiskGate:
    allowed: bool
    reason: str


def slowdisk_gate(cgroup_readable: bool, calibration) -> SlowdiskGate:
    if cgroup_readable:
        return SlowdiskGate(True, 'gateway cgroup pressure readable; the guard threshold applies')
    if not calibration:
        return SlowdiskGate(False, 'gateway cgroup pressure unreadable; slow-disk phases wait for a '
                                   '15-minute calibration at the planned load')
    span = calibration[-1].t - calibration[0].t
    if span < CALIBRATION_S:
        return SlowdiskGate(False, f'calibration lasted {span:.0f} s; it needs {CALIBRATION_S} s')
    worst = max((s.host_full_avg60 or 0.0) for s in calibration)
    if worst >= HOST_FULL_LIMIT:
        return SlowdiskGate(False, f'host full avg60 reached {worst} during calibration (limit {HOST_FULL_LIMIT:.0f})')
    return SlowdiskGate(True, f'calibration held host full avg60 at or below {worst} for {span:.0f} s '
                              '(host-wide proxy, not the gateway latency)')
