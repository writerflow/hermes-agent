import json
import re
import shutil
from pathlib import Path

import pytest

import pinsource
from hti import config as hti_config
from hti import controls, launcher
from hti.docker import DockerCLI
from hti.iocontrol import Device, IoState
from hti.launcher import Refused

from helpers import FakeRunner, FakeStatvfs, GiB, Result, inspect_json, write_config

HTI = Path(__file__).resolve().parents[1] / 'hti'


def test_control_patches_apply_to_pin_archive(tmp_path):
    path_of = pinsource.reader(tmp_path / 'cache')
    src = tmp_path / 'src'
    for rel in controls.PATCHED_FILES.values():
        (src / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(path_of(rel), src / rel)
    controls.apply_patch('u1', src)
    controls.apply_patch('u2', src)
    rpc = (src / 'gateway/session_hosted_rpc.py').read_text()
    assert 'config = _hti_u1_delayed_profile_read(_load_gateway_config)' in rpc
    assert "os.environ.get('HTI_U1_DELAY_S', '0')" in rpc
    assert re.search(r'^OWNER_WAIT_S = 30\.0', (src / 'hermes_cli/kanban_worker_client.py').read_text(), re.M)
    with pytest.raises(controls.PatchFailed):
        controls.apply_patch('u2', src)        # already applied: refuses instead of half-applying


def test_control_images_labelled_role_control_and_never_pushed(tmp_path):
    assert controls.control_tag('u1') == 'hti-control-u1:v0.23.6'
    assert controls.control_tag('u2') == 'hti-control-u2:v0.23.6'
    for py in HTI.rglob('*.py'):
        assert not re.search(r"['\"]push['\"]", py.read_text()), f'{py} has a push path'
    root = tmp_path / 'root'
    root.mkdir()
    cfg = hti_config.load(write_config(tmp_path, root, live_roots=[str(tmp_path / 'x')]))
    runner = FakeRunner(answers=[(['docker', 'image', 'ls', '-q', '--filter', 'label=hti.role=control'],
                                  Result(0, 'img1\nimg2\n', ''))])
    launcher.stop(cfg, 'R', docker=DockerCLI(runner), purge=True, purge_images=True)
    assert ['docker', 'image', 'rm', '-f', 'img1', 'img2'] in runner.calls


def _launch_runner(role, data_src='/srv/run/R/data'):
    image = json.dumps([{'Id': 'sha256:c', 'Config': {'Labels': {'hti.role': role}}}])
    shape = json.dumps([inspect_json(Mounts=[{'Type': 'bind', 'Source': str(data_src), 'Destination': '/opt/data'}])])
    probe = json.dumps({'home_absent': True, 'root_write_failed': True, 'data_write_ok': True,
                        'tcp_failed': True, 'dns_failed': True, 'bus_absent': True,
                        'docker_sock_absent': True, 'unexpected_mounts': []})
    return FakeRunner(answers=[
        (['docker', 'image', 'inspect'], Result(0, image, '')),
        (['docker', 'run'], Result(0, 'c0ffee\n', '')),
        (['docker', 'inspect'], Result(0, shape, '')),
        (['docker', 'network', 'inspect'], Result(0, 'true\n', '')),
        (['docker', 'exec'], Result(0, probe, '')),
    ])


def test_launch_refuses_control_tag_without_control_flag(tmp_path, monkeypatch):
    root = tmp_path / 'root'
    root.mkdir()
    cfg = hti_config.load(write_config(tmp_path, root, live_roots=[str(tmp_path / 'x')],
                                       require_io_weight=False, io_weight_decision='t'))
    devs = {'run_root': Device('8:48', '/dev/sdd'), 'docker_root': Device('8:0', '/dev/sda')}
    caps = {'8:48': cfg.io_caps['run_root'], '8:0': cfg.io_caps['docker_root']}
    monkeypatch.setattr(launcher.iocontrol, 'read_scope', lambda scope: IoState(io_max=caps))
    env = dict(statvfs=lambda p: FakeStatvfs(used=10 * GiB, avail=900 * GiB), devices=lambda c: devs,
               weight_state=lambda c, d: (False, 'x'), scope_of=lambda d, c: tmp_path,
               docker_root_check=lambda c, d: None)
    runner = _launch_runner('control', root / 'R' / 'data')
    with pytest.raises(Refused, match='--control') as exc:
        launcher.launch(cfg, 'R', 'hti-control-u1:v0.23.6', docker=DockerCLI(runner), **env)
    assert exc.value.exit_code == 2 and not runner.find('docker', 'run')
    res = launcher.launch(cfg, 'R2', 'hti-control-u1:v0.23.6', docker=DockerCLI(_launch_runner('control', root / 'R2' / 'data')),
                          control=True, extra_env={'HTI_U1_DELAY_S': '10.0'}, **env)
    assert res.meta['role'] == 'control' and res.meta['control'] is True
    assert json.loads((root / 'R2' / 'record' / 'meta.json').read_text())['role'] == 'control'
    assert res.meta['extra_env'] == {'HTI_U1_DELAY_S': '10.0'}


def test_u1_control_delay_is_twice_threshold_and_below_control_is_half():
    assert controls.control_delays(5.0) == (10.0, 2.5)
    assert controls.launch_env('u1', 'fire', threshold_s=5.0) == {'HTI_U1_DELAY_S': '10.0'}
    assert controls.launch_env('u1', 'below', threshold_s=5.0) == {'HTI_U1_DELAY_S': '2.5'}
    assert controls.launch_env('u2', 'fire') == {}


def test_control_image_added_size_measured(tmp_path):
    """Advisory A5: image-sizes.json records what each control image adds over the pin image."""
    from hti import images
    root = tmp_path / 'root'
    root.mkdir()
    cfg = hti_config.load(write_config(tmp_path, root, live_roots=[str(tmp_path / 'x')]))
    images.record_size(cfg, 'pin', 'hti-pin:v0.23.6', {'Id': 'p', 'Size': 1000})
    entry = images.record_size(cfg, 'control', controls.control_tag('u1'), {'Id': 'c', 'Size': 1250})
    assert entry['added_over_pin'] == 250


@pytest.mark.host
def test_u1_positive_control_fires(host_gate):
    assert controls.run_positive_control(host_gate, 'u1', 'fire')['u1']['result'] == 'fired'


@pytest.mark.host
def test_u1_below_threshold_control_does_not_fire(host_gate):
    assert controls.run_positive_control(host_gate, 'u1', 'below')['u1']['result'] == 'not_fired'


@pytest.mark.host
def test_u2_positive_control_fires(host_gate):
    dec = controls.run_positive_control(host_gate, 'u2', 'fire')
    assert dec['u2']['result'] == 'fired'
    assert all('Kanban owner silent for' in e['reason'] for e in dec['u2']['evidence']['rule2_exits'])


class _ControlRun:
    """A fake PinRun for the control flows."""

    def __init__(self, tmp_path, log, gate, name, image=None, control=False, extra_env=None, model='hti-text'):
        self.run_id, self.docker, self.container = f'host-1-{name}', 'docker', f'hti-gw-host-1-{name}'
        self.cfg = gate.config
        self.data = tmp_path / self.run_id / 'data'
        self.record = tmp_path / self.run_id / 'record'
        self.record.mkdir(parents=True)
        self.profiles = ['root', 'adrian', 'theo', 'maya']
        self.api_key = 'k'
        self.health = lambda p='root': 200
        log.append(('launch', name, image, control, dict(extra_env or {}), model))
        self.log = log

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.log.append(('exit',))

    def owner_pid(self):
        return 70

    def stack_sampler(self):
        return lambda: ('', 0.0, 0.1, True)


def _control(tmp_path, which, kind, **kw):
    from types import SimpleNamespace
    log, seen = [], {}
    gate = SimpleNamespace(config=SimpleNamespace(root=tmp_path, stacks_image='sha256:' + 'a' * 64))

    class FakeWindow:
        def __init__(self, cfg, run_id, **wkw):
            seen.update(wkw, run_id=run_id)

        def run(self, duration_s):
            seen['duration'] = duration_s

    def decide_fn(record, mode, controls=None):
        seen['decide'] = (str(record), mode, controls)
        return {'u1': {'result': 'fired'}, 'u2': {'result': 'not_fired'}}

    dec = controls.run_positive_control(gate, which, kind,
                                        pin_run=lambda g, name, **k: _ControlRun(tmp_path, log, g, name, **k),
                                        window_factory=FakeWindow, decide_fn=decide_fn, **kw)
    return dec, log, seen


def test_u1_control_launches_the_control_image_with_the_delay_and_decides_in_control_mode(tmp_path):
    dec, log, seen = _control(tmp_path, 'u1', 'fire')
    assert log[0] == ('launch', 'control-u1-fire', 'hti-control-u1:v0.23.6', True, {'HTI_U1_DELAY_S': '10.0'},
                      'hti-text')
    assert log[-1] == ('exit',)
    assert [d.site for d, _ in seen['drivers']] == ['hosted_rpc']
    assert seen['stack_sampler'] is not None and seen['liveness_probe']() is True
    assert seen['decide'][1] == 'control' and seen['decide'][0].endswith('host-1-control-u1-fire/record')
    assert seen['duration'] <= 2 * 3600 and dec['u1']['result'] == 'fired'


def test_u1_below_control_uses_half_the_threshold(tmp_path):
    _dec, log, _seen = _control(tmp_path, 'u1', 'below')
    assert log[0][4] == {'HTI_U1_DELAY_S': '2.5'}


def test_u2_control_drives_kanban_cards_with_quiet_owner_outages_of_60_s(tmp_path):
    from hti.window import OutageSpec
    _dec, log, seen = _control(tmp_path, 'u2', 'fire')
    assert log[0][2] == 'hti-control-u2:v0.23.6' and log[0][3] is True
    assert [d.site for d, _ in seen['drivers']] == ['kanban_card']
    assert seen['outages'] and all(o.kind == 'quiet_owner' and o.duration_s == 60.0 for o in seen['outages'])
    assert all(isinstance(o, OutageSpec) for o in seen['outages'])
    assert seen['runs_source'] is not None
    assert max(o.at_s + o.duration_s for o in seen['outages']) < seen['duration'] <= 2 * 3600


def test_positive_control_refuses_an_unknown_kind(tmp_path):
    with pytest.raises(ValueError, match='kind'):
        _control(tmp_path, 'u2', 'below')
