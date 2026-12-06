import os
import shutil
import tomllib
from pathlib import Path

import pytest

from hti import baseline
from hti import config as hti_config
from hti.baseline import PressureSample

from helpers import Result, tree_hash, write_config

FIX = Path(__file__).resolve().parent / 'fixtures' / 'live'


def _live(tmp_path):
    live = tmp_path / 'live'
    cg = live / 'cgroup' / 'user.slice/user-1000.slice/user@1000.service/app.slice/hermes-gateway.service'
    cg.mkdir(parents=True)
    shutil.copy(FIX / 'io.pressure', cg / 'io.pressure')
    (live / 'proc').mkdir()
    shutil.copy(FIX / 'proc-pressure-io', live / 'proc' / 'io')
    return live


def _cfg(tmp_path):
    root = tmp_path / 'root'
    root.mkdir(exist_ok=True)
    return hti_config.load(write_config(tmp_path, root, live_roots=[str(tmp_path / 'x')]))


def test_baseline_samples_read_only_and_writes_threshold_file(tmp_path):
    live = _live(tmp_path)
    cfg = _cfg(tmp_path)
    before = tree_hash(live)
    opened, slept = [], []

    def opener(path, flags, *a):
        opened.append(flags)
        return os.open(path, flags, *a)

    reader = baseline.PressureReader(
        cgroup_root=live / 'cgroup', proc_pressure=live / 'proc' / 'io',
        runner=lambda argv: Result(0, (FIX / 'systemctl-show.txt').read_text(), ''), opener=opener)
    clock = iter(range(0, 10_000, 10))
    samples = baseline.sample_series(reader, duration_s=600, interval_s=10, sleep=slept.append,
                                     clock=lambda: next(clock))
    assert len(samples) == 60
    assert set(slept) == {10}
    out = baseline.write_thresholds(cfg, 'thresholds.toml', samples, rule='interim')
    assert out.parent == cfg.root
    data = tomllib.loads(out.read_text())
    assert data['samples'] == 60
    for key in ('p50', 'p95', 'p99'):
        assert key in data['gateway_some_avg60']
    assert data['rule'] == 'interim' and data['threshold'] == 5.0
    assert tree_hash(live) == before
    write_bits = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
    assert opened and all(f & write_bits == 0 for f in opened)
    with pytest.raises(baseline.BaselineRefused):
        baseline.write_thresholds(cfg, '../escape.toml', samples, rule='interim')


def _series(values):
    return [PressureSample(t=i * 10.0, gw_some_avg60=v, host_some_avg60=0.0, host_full_avg60=0.0)
            for i, v in enumerate(values)]


def test_threshold_rule_from_day_baseline():
    # p99 of 0..99 by nearest rank is 98
    samples = _series([float(i) for i in range(100)])
    assert baseline.percentile([s.gw_some_avg60 for s in samples], 99) == 98.0
    assert baseline.derive_threshold(samples) == 196.0          # 2 x p99 wins
    low = _series([0.0] * 50 + [1.0] * 50)
    assert baseline.derive_threshold(low) == 6.0                # p99 + 5.0 wins


def test_interim_threshold_for_host_tests():
    ok = baseline.interim_threshold(_series([0.5] * 50 + [3.0] * 10))
    assert ok.allowed and ok.threshold == 6.0 and ok.p95 == 3.0   # max(2 x 3.0, 5.0)
    floor = baseline.interim_threshold(_series([0.0] * 60))
    assert floor.allowed and floor.threshold == 5.0
    busy = baseline.interim_threshold(_series([6.0] * 60))
    assert not busy.allowed and 'above 5.0' in busy.reason
    # fewer than 10 minutes of samples cannot set an interim threshold
    short = baseline.interim_threshold(_series([0.0] * 30))
    assert not short.allowed and '10 minutes' in short.reason


def test_check_thresholds_file(tmp_path):
    cfg = _cfg(tmp_path)
    cfg.thresholds_file = cfg.root / 'thresholds.toml'
    with pytest.raises(baseline.BaselineRefused, match='not found'):
        baseline.check_thresholds_file(cfg)
    baseline.write_thresholds(cfg, 'thresholds.toml', _series([1.0] * 60), rule='interim')
    assert baseline.check_thresholds_file(cfg).threshold == 5.0
    baseline.write_thresholds(cfg, 'thresholds.toml', _series([7.0] * 60), rule='interim')
    with pytest.raises(baseline.BaselineRefused, match='above 5.0'):
        baseline.check_thresholds_file(cfg)


def test_fallback_calibration_when_cgroup_pressure_unreadable():
    # cgroup readable: slow-disk phases follow the gateway threshold, no calibration needed
    assert baseline.slowdisk_gate(cgroup_readable=True, calibration=None).allowed
    # cgroup unreadable and no calibration yet: phases stay off
    off = baseline.slowdisk_gate(cgroup_readable=False, calibration=None)
    assert not off.allowed and 'calibration' in off.reason
    good = [PressureSample(t=i * 10.0, gw_some_avg60=None, host_some_avg60=5.0, host_full_avg60=4.0)
            for i in range(91)]   # 15 minutes at 10 s
    assert baseline.slowdisk_gate(cgroup_readable=False, calibration=good).allowed
    hot = good[:50] + [PressureSample(t=500.0, gw_some_avg60=None, host_some_avg60=30.0, host_full_avg60=12.0)] + good[51:]
    res = baseline.slowdisk_gate(cgroup_readable=False, calibration=hot)
    assert not res.allowed and '10' in res.reason and 'full avg60' in res.reason
    short = good[:60]
    assert not baseline.slowdisk_gate(cgroup_readable=False, calibration=short).allowed
