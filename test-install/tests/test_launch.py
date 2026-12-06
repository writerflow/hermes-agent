import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from hti import config as hti_config
from hti import launcher
from hti.docker import DockerCLI
from hti.iocontrol import Device
from hti.launcher import ProbeFailed, Refused

from helpers import FakeRunner, FakeStatvfs, GiB, Result, inspect_json, write_config

HERE = Path(__file__).resolve().parent
TI = HERE.parent

DEVICES = {'run_root': Device('8:48', '/dev/sdd'), 'docker_root': Device('8:0', '/dev/sda')}


def _cfg(tmp_path, **kw):
    root = tmp_path / 'root'
    root.mkdir(exist_ok=True)
    kw.setdefault('live_roots', [str(tmp_path / 'no-such-live')])
    return hti_config.load(write_config(tmp_path, root, **kw))


def _env(**kw):
    """Launch seams that keep L1 tests off the host's real disks and sysfs."""
    base = dict(
        statvfs=lambda p: FakeStatvfs(used=10 * GiB, avail=900 * GiB),
        devices=lambda cfg: DEVICES,
        weight_state=lambda cfg, devs: (False, 'mq-deadline, no iocost'),
        docker_root_check=lambda cfg, docker: None,
    )
    base.update(kw)
    for key in [k for k, v in base.items() if k == 'docker_root_check' and v is None]:
        del base[key]   # None here means: use the real check against the fake runner
    return base


def test_root_must_exist_and_never_auto_created(tmp_path):
    missing = tmp_path / 'missing-root'
    cfg = hti_config.load(write_config(tmp_path, missing, live_roots=[str(tmp_path / 'x')],
                                       require_io_weight=False, io_weight_decision='test'))
    runner = FakeRunner()
    with pytest.raises(Refused) as exc:
        launcher.launch(cfg, 'R', 'img', docker=DockerCLI(runner), **_env())
    assert exc.value.exit_code == 2
    assert not missing.exists()
    assert runner.calls == []
    # Every bind mount uses --mount type=bind (fails on a missing source); never -v.
    argv = launcher.gateway_run_argv(_cfg(tmp_path, require_io_weight=False, io_weight_decision='t'),
                                     'R', 'img', DEVICES)
    assert '-v' not in argv and '--volume' not in argv
    mounts = [argv[i + 1] for i, a in enumerate(argv) if a == '--mount']
    assert mounts and all(m.startswith('type=bind,') for m in mounts)


def test_launch_refuses_missing_memory_or_io_caps(tmp_path):
    for kw in ({'memory_limit': None}, {'cpus': None}):
        cfg = _cfg(tmp_path, require_io_weight=False, io_weight_decision='t', **kw)
        runner = FakeRunner()
        with pytest.raises(Refused, match='memory|cpus'):
            launcher.launch(cfg, 'R', 'img', docker=DockerCLI(runner), **_env())
        assert runner.calls == []
    cfg = _cfg(tmp_path, require_io_weight=False, io_weight_decision='t')
    cfg.io_caps.pop('docker_root')
    with pytest.raises(Refused, match='io_caps'):
        launcher.launch(cfg, 'R', 'img', docker=DockerCLI(FakeRunner()), **_env())


def test_gateway_container_is_read_only(tmp_path):
    cfg = _cfg(tmp_path, require_io_weight=False, io_weight_decision='t')
    argv = launcher.gateway_run_argv(cfg, 'R', 'img', DEVICES)
    root = str(cfg.root)
    assert '--read-only' in argv
    assert ['--tmpfs', '/tmp'] == argv[argv.index('--tmpfs'):argv.index('--tmpfs') + 2]
    assert argv.count('--tmpfs') == 2 and '/run' in argv
    assert f'type=bind,src={root}/R/data,dst=/opt/data' in argv
    assert argv[argv.index('--network') + 1] == 'hti-R'
    assert '--publish' not in argv and '-p' not in argv and '-v' not in argv
    assert argv[argv.index('--memory') + 1] == '6g'
    assert argv[argv.index('--cpus') + 1] == '4.0'


def test_launch_refuses_root_under_live_or_on_live_device(tmp_path):
    live = tmp_path / 'live'
    (live / 'run').mkdir(parents=True)
    cfg = hti_config.load(write_config(tmp_path, live / 'run', live_roots=[str(live)],
                                       require_io_weight=False, io_weight_decision='t'))
    with pytest.raises(Refused):
        launcher.launch(cfg, 'R', 'img', docker=DockerCLI(FakeRunner()), **_env())
    # Same device as an existing live root: refused (tmp_path and live share a device here).
    cfg2 = hti_config.load(write_config(tmp_path, tmp_path / 'root2', live_roots=[str(live)],
                                        require_io_weight=False, io_weight_decision='t'))
    (tmp_path / 'root2').mkdir()
    with pytest.raises(Refused, match='device'):
        launcher.launch(cfg2, 'R', 'img', docker=DockerCLI(FakeRunner()), **_env())


def test_launch_refuses_over_disk_budget(tmp_path):
    cfg = _cfg(tmp_path, require_io_weight=False, io_weight_decision='t')
    full = lambda p: FakeStatvfs(used=830, avail=170)  # 83 % already
    runner = FakeRunner()
    with pytest.raises(Refused, match='disk'):
        launcher.launch(cfg, 'R', 'img', docker=DockerCLI(runner), **_env(statvfs=full))
    assert runner.calls == []


def test_launch_cli_exit_codes(tmp_path):
    cfg_path = write_config(tmp_path, tmp_path / 'absent', live_roots=[str(tmp_path / 'x')])
    out = subprocess.run([sys.executable, '-m', 'hti', 'launch', '--config', str(cfg_path), '--run-id', 'R',
                          '--image', 'img'], cwd=TI, capture_output=True, text=True)
    assert out.returncode == 2, out.stderr
    assert 'does not exist' in out.stderr
    usage = subprocess.run([sys.executable, '-m', 'hti', 'launch'], cwd=TI, capture_output=True, text=True)
    assert usage.returncode == 3


# ---------- T-L2: real Docker with the stand-in image ----------

def _docker_leftovers(run_id):
    ps = subprocess.run(['docker', 'ps', '-aq', '--filter', f'label=hti.run={run_id}'],
                        capture_output=True, text=True, check=True).stdout.split()
    nets = subprocess.run(['docker', 'network', 'ls', '-q', '--filter', f'label=hti.run={run_id}'],
                          capture_output=True, text=True, check=True).stdout.split()
    return ps + nets


def _real_cfg(tmp_path):
    """L2 config. The Docker-root start limit stays 83 % unless HTI_L2_DOCKER_ROOT_START says
    otherwise; the CI workflow raises it because a hosted runner's disk is not the live SSD."""
    root = tmp_path / 'root'
    root.mkdir()
    start = int(os.environ.get('HTI_L2_DOCKER_ROOT_START', '83'))
    return hti_config.load(write_config(
        tmp_path, root, live_roots=[str(tmp_path / 'no-such-live')], require_io_weight=False,
        io_weight_decision='L2 test: weights not required', memory_limit='256m', cpus=1.0,
        docker_root_limits=(start, min(start + 1, 100))))


@pytest.mark.docker
def test_launch_starts_standin_read_only_on_internal_network_and_probes_pass(tmp_path, standin_image):
    cfg = _real_cfg(tmp_path)
    run_id = 'l2-' + uuid.uuid4().hex[:8]
    docker = DockerCLI()
    try:
        res = launcher.launch(cfg, run_id, standin_image, docker=docker)
        report = res.probes
        assert report.ok, report.findings
        assert report.facts['home_absent'] is True
        assert report.facts['root_write_failed'] is True
        assert report.facts['data_write_ok'] is True
        assert report.facts['tcp_failed'] is True
        assert report.facts['dns_failed'] is True
        assert report.facts['bus_absent'] is True
        assert report.facts['docker_sock_absent'] is True
        assert report.facts['unexpected_mounts'] == []
        meta = json.loads((cfg.root / run_id / 'record' / 'meta.json').read_text())
        assert meta['image_tag'] == standin_image and meta['role'] == 'unlabelled'
        assert meta['io_max_verified'] is True
        assert meta['io_max'][meta['devices']['run_root']['majmin']]['wbps'] == cfg.io_caps['run_root']['wbps']
    finally:
        launcher.stop(cfg, run_id, docker=docker, purge=True)
    assert _docker_leftovers(run_id) == []
    assert not (cfg.root / run_id).exists()


@pytest.mark.docker
def test_probe_failure_stops_launch(tmp_path, standin_image):
    cfg = _real_cfg(tmp_path)
    run_id = 'l2-' + uuid.uuid4().hex[:8]
    docker = DockerCLI()
    try:
        with pytest.raises(ProbeFailed) as exc:
            launcher.launch(cfg, run_id, standin_image, docker=docker, network_internal=False)
        assert exc.value.exit_code == 4
        assert 'internal' in str(exc.value)
        assert _docker_leftovers(run_id) == []
    finally:
        launcher.stop(cfg, run_id, docker=docker, purge=True)


@pytest.mark.docker
def test_purge_removes_files_owned_by_container_uid(tmp_path, standin_image):
    """Review advisory 1: files the container writes as uid 10000 are removed by purge."""
    cfg = _real_cfg(tmp_path)
    run_id = 'l2-' + uuid.uuid4().hex[:8]
    data = cfg.root / run_id / 'data'
    data.mkdir(parents=True)
    os.chmod(data, 0o777)
    subprocess.run(['docker', 'run', '--rm', '--user', '10000:10000', '--network', 'none',
                    '--mount', f'type=bind,src={data},dst=/opt/data', standin_image,
                    'sh', '-c', 'mkdir -p /opt/data/a/b && echo x > /opt/data/a/b/f && chmod 700 /opt/data/a'],
                   check=True)
    assert (data / 'a').stat().st_uid == 10000
    launcher.stop(cfg, run_id, docker=DockerCLI(), purge=True, purge_image=standin_image)
    assert not (cfg.root / run_id).exists()


def test_purge_raises_when_the_purge_container_fails(tmp_path):
    """Review m2: a non-zero purge container is a PurgeError, and the run folder is left in place."""
    root = tmp_path / 'root'
    root.mkdir()
    cfg = hti_config.load(write_config(tmp_path, root, live_roots=[str(tmp_path / 'x')]))
    locked = root / 'R' / 'data' / 'locked'
    locked.mkdir(parents=True)
    (locked / 'f').write_text('x')
    os.chmod(locked, 0o500)
    runner = FakeRunner(answers=[(['docker', 'run'], Result(1, '', 'permission denied'))])
    try:
        with pytest.raises(launcher.PurgeError, match='exited 1'):
            launcher.purge_run_folder(cfg, 'R', DockerCLI(runner), image='img@sha256:x')
        assert runner.find('docker', 'run') and (locked / 'f').exists()
    finally:
        os.chmod(locked, 0o700)


def test_docker_root_must_match_docker_info(tmp_path):
    """PR 53 advisory A3: the config's docker_root is checked against the daemon's DockerRootDir."""
    cfg = _cfg(tmp_path)
    same = DockerCLI(FakeRunner([(['docker', 'info'], Result(0, '/var/lib/docker\n'))]))
    launcher.check_docker_root(cfg, same)
    assert same.runner.calls == [['docker', 'info', '--format', '{{.DockerRootDir}}']]
    other = DockerCLI(FakeRunner([(['docker', 'info'], Result(0, '/mnt/ssd/docker\n'))]))
    with pytest.raises(Refused, match='docker_root /var/lib/docker .* DockerRootDir /mnt/ssd/docker'):
        launcher.check_docker_root(cfg, other)
    broken = DockerCLI(FakeRunner([(['docker', 'info'], Result(1, '', 'Cannot connect'))]))
    with pytest.raises(Refused, match='cannot read DockerRootDir'):
        launcher.check_docker_root(cfg, broken)
    empty = DockerCLI(FakeRunner([(['docker', 'info'], Result(0, '\n'))]))
    with pytest.raises(Refused, match='cannot read DockerRootDir'):
        launcher.check_docker_root(cfg, empty)


def test_launch_refuses_a_docker_root_mismatch_before_creating_anything(tmp_path):
    cfg = _cfg(tmp_path, require_io_weight=False, io_weight_decision='t')
    runner = FakeRunner([(['docker', 'info'], Result(0, '/somewhere/else\n'))])
    with pytest.raises(Refused, match='DockerRootDir'):
        launcher.launch(cfg, 'R', 'img', docker=DockerCLI(runner), **_env(docker_root_check=None))
    assert [c[:2] for c in runner.calls] == [['docker', 'info']]
    assert not (cfg.root / 'R').exists()


def test_preflight_reports_a_docker_root_mismatch(tmp_path):
    from hti.preflight import preflight
    cfg = _cfg(tmp_path, require_io_weight=False, io_weight_decision='t', thresholds_file='t.toml')
    ok, reasons, _ = preflight(cfg, statvfs=lambda p: FakeStatvfs(used=10 * GiB, avail=900 * GiB),
                               devices=lambda c: DEVICES, weight_state=lambda c, d: (False, 'x'),
                               thresholds_check=lambda c: None,
                               docker_root_check=lambda c: (_ for _ in ()).throw(
                                   Refused('docker_root /var/lib/docker is not DockerRootDir /x')))
    assert not ok and any(r.startswith('docker root: ') for r in reasons)
