"""Guarded launch and teardown of the test install.

Order of checks in `launch`: run id, run root (exists, owned, outside the live
roots, not on a live root's device), hard limits, disk budgets per mount, the
I/O-weight requirement, the image role. Only then does it touch Docker. A probe
failure tears down everything this run created before raising.
"""
from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from . import iocontrol, isolation, observer
from .disk import MountBudget, check_start
from .docker import DockerCLI, DockerError
from .paths import PathRefused, assert_outside_live_roots, assert_run_root

RUN_ID = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$')
CONTROL_ROLE = 'control'


class Refused(Exception):
    exit_code = 2


class ProbeFailed(Exception):
    exit_code = 4


class PurgeError(Exception):
    exit_code = 1


@dataclass
class LaunchResult:
    run_id: str
    container_id: str
    probes: isolation.ProbeReport
    meta: dict = field(default_factory=dict)


def validate_run_id(run_id):
    if not RUN_ID.match(run_id or ''):
        raise Refused(f'run id {run_id!r} must match {RUN_ID.pattern}')


def check_root(cfg, stat=os.stat):
    try:
        assert_run_root(str(cfg.root), [str(p) for p in cfg.live_roots], stat=stat)
    except PathRefused as exc:
        raise Refused(str(exc)) from exc


def check_limits(cfg):
    missing = [name for name, value in (('memory_limit', cfg.memory_limit), ('cpus', cfg.cpus))
               if not value]
    missing += [f'io_caps.{role}' for role in ('run_root', 'docker_root') if role not in cfg.io_caps]
    if missing:
        raise Refused('refusing to start without hard limits: ' + ', '.join(missing))


def start_budgets(cfg, images_bytes=0):
    """Planned bytes per mount for a start: images on the Docker root, root and copies on the run root."""
    return [
        MountBudget('docker_root', str(cfg.docker_root), images_bytes, cfg.limit('docker_root', 'start')),
        MountBudget('run_root', str(cfg.root), cfg.budget_bytes['root'] + cfg.budget_bytes['copies'],
                    cfg.limit('run_root', 'start')),
    ]


def check_disk(cfg, statvfs, images_bytes=0):
    verdict = check_start(start_budgets(cfg, images_bytes), statvfs=statvfs)
    if not verdict.ok:
        raise Refused('; '.join(str(f) for f in verdict.findings))
    return verdict


def check_docker_root(cfg, docker):
    """Refuse unless the config's docker_root is the daemon's own DockerRootDir (PR 53 advisory A3).

    The Docker-root disk budget and its abort limit are only meaningful on the right disk.
    """
    res = docker.call(['info', '--format', '{{.DockerRootDir}}'], check=False, timeout=30)
    actual = res.stdout.strip()
    if res.returncode != 0 or not actual:
        raise Refused(f'cannot read DockerRootDir from docker info (exit {res.returncode}: '
                      f'{res.stderr.strip()[:200]})')
    if Path(os.path.realpath(actual)) != Path(os.path.realpath(str(cfg.docker_root))):
        raise Refused(f'docker_root {cfg.docker_root} in the config is not the daemon\'s DockerRootDir {actual}')
    return actual


def check_io_weight(cfg, devices, weight_state):
    effective, why = weight_state(cfg, devices)
    if cfg.require_io_weight and not effective:
        raise Refused(f'require_io_weight is true but I/O weights do not act here ({why}); '
                      'set require_io_weight = false only with an io_weight_decision reference (D-1)')
    if not cfg.require_io_weight and not cfg.io_weight_decision:
        raise Refused('require_io_weight = false needs io_weight_decision (the EC-14 record for D-1)')
    return {'weight_effective': effective, 'why': why, 'decision': cfg.io_weight_decision}


def gateway_run_argv(cfg, run_id, image, devices, env=None):
    root = str(cfg.root)
    argv = [
        '-d', '--name', f'hti-gw-{run_id}',
        '--label', f'hti.run={run_id}', '--label', 'hti.container=gateway',
        '--read-only', '--tmpfs', '/tmp', '--tmpfs', '/run',
        '--mount', f'type=bind,src={root}/{run_id}/data,dst=/opt/data',
        '--network', f'hti-{run_id}',
        '--memory', str(cfg.memory_limit), '--cpus', str(cfg.cpus),
    ]
    for dev, caps in iocontrol.effective_caps(cfg, devices).values():
        argv += ['--device-read-bps', f'{dev}:{caps["rbps"]}', '--device-write-bps', f'{dev}:{caps["wbps"]}',
                 '--device-read-iops', f'{dev}:{caps["riops"]}', '--device-write-iops', f'{dev}:{caps["wiops"]}']
    if cfg.io_weight is not None:
        argv += ['--blkio-weight', str(cfg.io_weight)]
    for key, value in sorted((env or {}).items()):
        argv += ['--env', f'{key}={value}']
    argv.append(image)
    return argv


def fake_model_run_argv(cfg, run_id, image):
    """The fake model server: read-only, internal network, code mounted read-only from the run folder.

    The caller copies `fake_model/` to <root>/<run-id>/fake_model first.
    """
    root = str(cfg.root)
    return [
        '-d', '--name', f'hti-model-{run_id}',
        '--label', f'hti.run={run_id}', '--label', 'hti.container=fake-model',
        '--read-only', '--tmpfs', '/tmp',
        '--mount', f'type=bind,src={root}/{run_id}/fake_model,dst=/srv/fake_model,readonly',
        '--network', f'hti-{run_id}', '--network-alias', 'fake-model',
        '--memory', '256m', '--cpus', '0.5',
        '--workdir', '/srv', '--entrypoint', 'python3',
        image, '-m', 'fake_model.server', '--port', '8000',
    ]


def image_role_check(docker, image, control):
    info = docker.image_inspect(image)
    if info is None:
        raise Refused(f'image {image} not found')
    role = observer.image_role(info)
    if role == CONTROL_ROLE and not control:
        raise Refused(f'image {image} is labelled hti.role=control; pass --control to run it')
    return info, role


def run_dir(cfg, run_id) -> Path:
    return Path(cfg.root) / run_id


def launch(cfg, run_id, image, *, docker=None, control=False, statvfs=os.statvfs, stat=os.stat,
           devices=None, weight_state=None, network_internal=True, scope_of=None, extra_env=None,
           docker_root_check=check_docker_root, prepare=None) -> LaunchResult:
    """Start the gateway container under every guard; raise Refused (2) or ProbeFailed (4).

    `prepare(data_dir)` runs after the run folder exists and before any container starts;
    the pin binding uses it to write the test install's own config and .env there.
    """
    docker = docker or DockerCLI()
    devices = devices or iocontrol.resolve_devices
    weight_state = weight_state or iocontrol.weight_state
    scope_of = scope_of or iocontrol.container_scope
    validate_run_id(run_id)
    check_root(cfg, stat=stat)
    check_limits(cfg)
    check_disk(cfg, statvfs)
    devs = devices(cfg)
    weight = check_io_weight(cfg, devs, weight_state)
    if docker_root_check is not None:
        docker_root_check(cfg, docker)
    info, role = image_role_check(docker, image, control)

    rdir = run_dir(cfg, run_id)
    if rdir.exists():
        raise Refused(f'run folder {rdir} already exists; pick a new run id or stop --purge the old one')
    rdir.mkdir(mode=0o700)
    data = rdir / 'data'
    data.mkdir()
    os.chmod(data, 0o777)  # the image's own user writes here; the 700 run folder keeps others out
    (rdir / 'record').mkdir()
    if prepare is not None:
        prepare(data)

    labels = [f'hti.run={run_id}']
    try:
        docker.network_create(f'hti-{run_id}', internal=network_internal, labels=labels)
        env = {'HTI_RUN_ID': run_id, 'HERMES_UID': str(os.getuid()), 'HERMES_GID': str(os.getgid()),
               **(extra_env or {})}
        cid = docker.run(gateway_run_argv(cfg, run_id, image, devs, env=env))
        shape = docker.inspect(cid)
        nets = {name: docker.network_internal(name)
                for name in ((shape.get('NetworkSettings') or {}).get('Networks') or {})}
        findings = isolation.host_checks(shape, cfg.root, nets, role='gateway')
        if findings:
            raise ProbeFailed('container shape refused: ' + '; '.join(str(f) for f in findings))
        report = isolation.run_probes(docker, cid)
        if not report.ok:
            raise ProbeFailed('isolation probes failed: ' + '; '.join(report.findings))
        try:
            io_state = iocontrol.read_scope(scope_of(docker, cid))
        except (OSError, iocontrol.DeviceUnknown) as exc:
            raise ProbeFailed(f'cannot read the container io.max: {exc}') from exc
        mismatches = iocontrol.caps_mismatches(io_state, cfg, devs)
        if mismatches:
            raise ProbeFailed('I/O caps not in effect: ' + '; '.join(mismatches))
    except (ProbeFailed, DockerError) as exc:
        _teardown(docker, run_id)
        if isinstance(exc, DockerError):
            raise ProbeFailed(f'launch failed: {exc}') from exc
        raise
    meta = observer.write_meta(cfg.root, run_id, image_tag=image, image_inspect=info, extra={
        'control': bool(control), 'extra_env': dict(extra_env or {}),
        'devices': {k: {'majmin': v.majmin, 'node': v.node} for k, v in devs.items()},
        'io_caps': cfg.io_caps, 'memory_limit': cfg.memory_limit, 'cpus': cfg.cpus,
        'io_weight': weight, 'probes': report.facts, 'io_max': io_state.io_max, 'io_max_verified': True,
    })
    return LaunchResult(run_id, cid, report, meta)


def _teardown(docker, run_id):
    label = f'hti.run={run_id}'
    docker.rm_force(docker.ps_ids(label))
    docker.network_rm(docker.network_ids(label))


def _cont_stopped_owner(docker, rdir):
    marker = rdir / 'owner-stopped.json'
    if not marker.exists():
        return None
    import json
    info = json.loads(marker.read_text(encoding='utf-8'))
    res = docker.exec(info['container'], ['kill', '-CONT', str(info['pid'])], user='root', check=False)
    marker.unlink()
    return res.returncode


def purge_run_folder(cfg, run_id, docker, image=None):
    rdir = run_dir(cfg, run_id)
    assert_outside_live_roots(str(rdir), [str(p) for p in cfg.live_roots])
    if rdir.resolve().parent != Path(cfg.root).resolve():
        raise PurgeError(f'{rdir} is not a direct child of the run root')
    if not rdir.exists():
        return
    try:
        shutil.rmtree(rdir)
        return
    except PermissionError:
        pass
    image = image or cfg.purge_image
    if not image:
        raise PurgeError(f'{rdir} holds files this user cannot remove and no purge image is known')
    argv = ['run', '--rm', '--network', 'none', '--user', '0:0',
            '--label', f'hti.run={run_id}', '--label', 'hti.container=purge',
            '--mount', f'type=bind,src={rdir},dst=/purge',
            '--entrypoint', 'find', image, '/purge', '-mindepth', '1', '-delete']
    res = docker.call(argv, check=False, timeout=600)
    if res.returncode != 0:
        raise PurgeError(f'purge container exited {res.returncode}: {res.stderr.strip()[:300]}')
    rdir.rmdir()  # raises if anything is left


def stop(cfg, run_id, *, docker=None, purge=False, purge_images=False, purge_image=None):
    """Send CONT to a stopped owner, stop load, remove containers and network; purge on request."""
    docker = docker or DockerCLI()
    validate_run_id(run_id)
    rdir = run_dir(cfg, run_id)
    notes = []
    if rdir.exists():
        rc = _cont_stopped_owner(docker, rdir)
        if rc is not None:
            notes.append(f'sent CONT to the stopped owner (exit {rc})')
        load = rdir / 'data' / 'hti-load'
        if load.is_dir():
            (load / 'stop').touch()
    image = purge_image
    if image is None and (rdir / 'record' / 'meta.json').exists():
        image = observer.read_meta(rdir / 'record').get('image_tag')
    _teardown(docker, run_id)
    if purge:
        # The folder goes first: its purge container may need the image removed below.
        purge_run_folder(cfg, run_id, docker, image=image)
        if purge_images:
            for role in ('control', 'pin', 'sampler'):
                docker.image_rm(docker.image_ids(f'hti.role={role}'))
            docker.builder_prune()
            docker.builder_rm()
    return notes
