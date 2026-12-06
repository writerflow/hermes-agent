import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from hti import config as hti_config
from hti import iocontrol, launcher
from hti.docker import DockerCLI
from hti.iocontrol import Device
from hti.launcher import Refused

from helpers import FakeRunner, FakeStatvfs, GiB, Result, write_config


def _sys_tree(tmp_path):
    """A fake /sys with sdd (8:48) holding partition sdd1 (8:49) under mq-deadline."""
    sys_root = tmp_path / 'sys'
    disk = sys_root / 'devices' / 'pci0000:00' / 'ata3' / 'block' / 'sdd'
    part = disk / 'sdd1'
    part.mkdir(parents=True)
    (disk / 'dev').write_text('8:48\n')
    (part / 'dev').write_text('8:49\n')
    (part / 'partition').write_text('1\n')
    (disk / 'queue').mkdir()
    (disk / 'queue' / 'scheduler').write_text('none [mq-deadline] \n')
    links = sys_root / 'dev' / 'block'
    links.mkdir(parents=True)
    (links / '8:49').symlink_to(os.path.relpath(part, links))
    (links / '8:48').symlink_to(os.path.relpath(disk, links))
    (sys_root / 'fs' / 'cgroup').mkdir(parents=True)
    (sys_root / 'fs' / 'cgroup' / 'io.cost.qos').write_text('')
    return sys_root


def test_device_of_resolves_partition_to_whole_disk(tmp_path):
    sys_root = _sys_tree(tmp_path)
    stat = lambda p: SimpleNamespace(st_dev=os.makedev(8, 49))
    dev = iocontrol.device_of('/mnt/scratch/x', sys_root=sys_root, stat=stat)
    assert dev == Device('8:48', '/dev/sdd')
    whole = iocontrol.device_of('/x', sys_root=sys_root, stat=lambda p: SimpleNamespace(st_dev=os.makedev(8, 48)))
    assert whole == Device('8:48', '/dev/sdd')
    with pytest.raises(iocontrol.DeviceUnknown):
        iocontrol.device_of('/x', sys_root=sys_root, stat=lambda p: SimpleNamespace(st_dev=os.makedev(0, 51)))


def _cfg(tmp_path, **kw):
    root = tmp_path / 'root'
    root.mkdir(exist_ok=True)
    kw.setdefault('live_roots', [str(tmp_path / 'no-such-live')])
    return hti_config.load(write_config(tmp_path, root, **kw))


DEVICES = {'run_root': Device('8:48', '/dev/sdd'), 'docker_root': Device('8:0', '/dev/sda')}


def test_caps_set_on_run_root_device_and_backstop_on_docker_root_device(tmp_path):
    cfg = _cfg(tmp_path, require_io_weight=False, io_weight_decision='t')
    argv = launcher.gateway_run_argv(cfg, 'R', 'img', DEVICES)
    pairs = [(argv[i], argv[i + 1]) for i in range(len(argv) - 1) if argv[i].startswith('--device-')]
    assert ('--device-write-bps', '/dev/sdd:20971520') in pairs
    assert ('--device-read-bps', '/dev/sdd:52428800') in pairs
    assert ('--device-read-iops', '/dev/sdd:400') in pairs
    assert ('--device-write-iops', '/dev/sdd:200') in pairs
    assert ('--device-write-bps', '/dev/sda:52428800') in pairs
    assert ('--device-write-iops', '/dev/sda:500') in pairs
    assert len(pairs) == 8


def test_io_max_line_matches_configured_caps(tmp_path):
    cfg = _cfg(tmp_path, require_io_weight=False, io_weight_decision='t')
    scope = tmp_path / 'scope'
    scope.mkdir()
    (scope / 'io.max').write_text('8:48 rbps=52428800 wbps=20971520 riops=400 wiops=200\n'
                                  '8:0 rbps=104857600 wbps=52428800 riops=1000 wiops=500\n')
    (scope / 'io.weight').write_text('default 100\n')
    state = iocontrol.read_scope(scope)
    assert state.io_max['8:48'] == {'rbps': 52428800, 'wbps': 20971520, 'riops': 400, 'wiops': 200}
    assert iocontrol.caps_mismatches(state, cfg, DEVICES) == []
    (scope / 'io.max').write_text('8:48 rbps=max wbps=20971520 riops=400 wiops=200\n')
    bad = iocontrol.caps_mismatches(iocontrol.read_scope(scope), cfg, DEVICES)
    assert any('8:48' in m and 'rbps' in m for m in bad)
    assert any('8:0' in m for m in bad)


def test_io_weight_reported_ineffective_under_mq_deadline_without_iocost():
    assert iocontrol.weight_effective('none [mq-deadline] ', '') == (False, 'scheduler mq-deadline, no iocost')
    assert iocontrol.weight_effective('mq-deadline [bfq] none', '')[0] is True
    assert iocontrol.weight_effective('[none] mq-deadline', '8:48 enable=1 ctrl=auto rpct=95.00')[0] is True
    assert iocontrol.weight_effective('[none] mq-deadline', '8:0 enable=1 ctrl=auto', majmin='8:48')[0] is False


def test_weight_state_reads_scheduler_and_iocost(tmp_path):
    sys_root = _sys_tree(tmp_path)
    devs = {'run_root': Device('8:48', '/dev/sdd')}
    assert iocontrol.weight_state(None, devs, sys_root=sys_root) == (False, 'run_root: scheduler mq-deadline, no iocost')


def test_launch_refuses_when_weight_required_but_ineffective(tmp_path):
    env = dict(statvfs=lambda p: FakeStatvfs(used=10 * GiB, avail=900 * GiB), devices=lambda c: DEVICES,
               weight_state=lambda c, d: (False, 'mq-deadline, no iocost'),
               docker_root_check=lambda c, d: None)
    cfg = _cfg(tmp_path)  # require_io_weight defaults to true until Adrian records D-1
    assert cfg.require_io_weight is True
    runner = FakeRunner()
    with pytest.raises(Refused, match='require_io_weight') as exc:
        launcher.launch(cfg, 'R', 'img', docker=DockerCLI(runner), **env)
    assert exc.value.exit_code == 2 and runner.calls == []
    # false without a decision reference also refuses
    cfg2 = _cfg(tmp_path, require_io_weight=False)
    with pytest.raises(Refused, match='io_weight_decision'):
        launcher.launch(cfg2, 'R', 'img', docker=DockerCLI(FakeRunner()), **env)
    # false plus a reference proceeds past the check (the fake Docker then has no image)
    cfg3 = _cfg(tmp_path, require_io_weight=False, io_weight_decision='EC-14 D-1 record')
    runner3 = FakeRunner(answers=[(['docker', 'image', 'inspect'], Result(1, '', 'no such image'))])
    with pytest.raises(Refused, match='not found'):
        launcher.launch(cfg3, 'R', 'img', docker=DockerCLI(runner3), **env)
    assert runner3.find('docker', 'image', 'inspect')


@pytest.mark.host
def test_measured_throttle_slows_fsync_writes(host_gate):
    """On the run root's device, 64 MiB written with fsync in a capped container takes at least
    80 % of 64 MiB / wbps (starting tolerance, re-measure); uncapped is faster."""
    cfg = host_gate.config
    res = iocontrol.measure_throttle(cfg, host_gate.pin_image, run_id=host_gate.run_id('throttle'))
    expected = 64 * 1024 * 1024 / cfg.io_caps['run_root']['wbps']
    assert res['capped_s'] >= 0.8 * expected, res
    assert res['uncapped_s'] < res['capped_s'], res


def test_one_disk_for_both_roles_gets_the_tighter_cap_once(tmp_path):
    """When the run root and the Docker root share a disk (CI runners), each cap is set once at the
    smaller of the two configured values, and io.max is checked against that."""
    cfg = _cfg(tmp_path, require_io_weight=False, io_weight_decision='t')
    same = {'run_root': Device('8:0', '/dev/sda'), 'docker_root': Device('8:0', '/dev/sda')}
    argv = launcher.gateway_run_argv(cfg, 'R', 'img', same)
    pairs = [(argv[i], argv[i + 1]) for i in range(len(argv) - 1) if argv[i].startswith('--device-')]
    assert sorted(pairs) == sorted([('--device-read-bps', '/dev/sda:52428800'),
                                    ('--device-write-bps', '/dev/sda:20971520'),
                                    ('--device-read-iops', '/dev/sda:400'),
                                    ('--device-write-iops', '/dev/sda:200')])
    state = iocontrol.IoState(io_max={'8:0': {'rbps': 52428800, 'wbps': 20971520, 'riops': 400, 'wiops': 200}})
    assert iocontrol.caps_mismatches(state, cfg, same) == []


def test_container_scope_found_under_either_cgroup_driver(tmp_path):
    full = 'f' * 64
    runner = FakeRunner(answers=[(['docker', 'inspect'], Result(0, '[{"Id": "%s"}]' % full, ''))])
    (tmp_path / 'docker' / full).mkdir(parents=True)
    assert iocontrol.container_scope(DockerCLI(runner), 'x', cgroup_root=tmp_path) == tmp_path / 'docker' / full
    (tmp_path / 'system.slice' / f'docker-{full}.scope').mkdir(parents=True)
    assert iocontrol.container_scope(DockerCLI(runner), 'x', cgroup_root=tmp_path).name == f'docker-{full}.scope'
