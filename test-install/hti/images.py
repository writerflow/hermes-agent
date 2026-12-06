"""Disk-gated image builds through the dedicated `hti-builder`.

Before a build the Docker root's mount must stay under its start limit with the
planned image bytes added (the config's estimate until a build of that role has
been measured). During the build a watcher polls the mount; at the abort limit
it kills the build, prunes the builder's cache and removes the partial tag.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

from .disk import DiskWatcher, MountBudget, check_start
from .docker import BUILDER, DockerCLI
from .launcher import Refused, check_root
from .observer import append_jsonl, write_json

PIN_TAG = 'v0.23.6'
PIN_COMMIT = 'a6d60eda2aa6d0bf59189a79647ca8e35600a141'
ROLES = ('pin', 'control', 'sampler')
SAMPLER_TAG = f'hti-sampler:{PIN_TAG}'
OBSERVER = Path(__file__).resolve().parent.parent / 'observer'


class DiskAbort(Exception):
    exit_code = 5


class BuildFailed(Exception):
    exit_code = 1


def sizes_path(cfg) -> Path:
    return Path(cfg.root) / 'image-sizes.json'


def read_sizes(cfg) -> dict:
    p = sizes_path(cfg)
    return json.loads(p.read_text(encoding='utf-8')) if p.exists() else {}


def planned_bytes(cfg, role) -> int:
    """Measured size of the last image of this role, else the config's estimate."""
    measured = [v['size'] for v in read_sizes(cfg).values() if v.get('role') == role]
    return measured[-1] if measured else cfg.budget_bytes['images']


def record_size(cfg, role, tag, inspect) -> dict:
    sizes = read_sizes(cfg)
    entry = {'id': inspect.get('Id'), 'role': role, 'size': int(inspect.get('Size') or 0)}
    if role == 'control':
        pins = [v for v in sizes.values() if v.get('role') == 'pin']
        if pins:
            entry['added_over_pin'] = entry['size'] - pins[-1]['size']
    sizes[tag] = entry
    write_json(sizes_path(cfg), sizes)
    return entry


def _log(cfg, **fields):
    append_jsonl(Path(cfg.root) / 'image-builds.jsonl',
                 {'at': datetime.now(timezone.utc).isoformat(timespec='seconds'), **fields})


def build_image(cfg, role, context, tag, *, docker=None, statvfs=os.statvfs, popen=None, sleep=time.sleep,
                dockerfile=None, interval=5.0, build_args=()):
    if role not in ROLES:
        raise Refused(f'unknown image role {role!r}')
    check_root(cfg)
    docker = docker or DockerCLI()
    verdict = check_start([MountBudget('docker_root', str(cfg.docker_root), planned_bytes(cfg, role),
                                       cfg.limit('docker_root', 'start'))], statvfs=statvfs)
    if not verdict.ok:
        raise Refused('; '.join(str(f) for f in verdict.findings))
    argv = docker.build(context, tag, labels=[f'hti.role={role}'], builder=BUILDER, dockerfile=dockerfile,
                        build_args=build_args)
    popen = popen or (lambda a: subprocess.Popen(a, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE))
    reasons = []
    watcher = DiskWatcher({'docker_root': (str(cfg.docker_root), cfg.limit('docker_root', 'abort'))},
                          on_abort=reasons.append, statvfs=statvfs, interval=interval)
    proc = popen(argv)
    while proc.poll() is None:
        if watcher.check_once():
            proc.kill()
            proc.wait(timeout=60)
            docker.builder_prune()
            docker.image_rm([tag])
            _log(cfg, tag=tag, role=role, result='aborted', reason=reasons[0])
            raise DiskAbort(reasons[0])
        sleep(interval)
    if proc.wait() != 0:
        docker.image_rm([tag])
        _log(cfg, tag=tag, role=role, result='failed', exit=proc.wait())
        raise BuildFailed(f'build of {tag} exited {proc.wait()}')
    info = docker.image_inspect(tag)
    if info is None:
        raise BuildFailed(f'build of {tag} left no image')
    entry = record_size(cfg, role, tag, info)
    _log(cfg, tag=tag, result='built', **entry)
    return entry


def ensure_builder(docker):
    res = docker.call(['buildx', 'inspect', BUILDER], check=False)
    if res.returncode != 0:
        docker.call(['buildx', 'create', '--name', BUILDER, '--driver', 'docker-container'])


def _context_dir(cfg, name) -> Path:
    """A fresh build-context path under <root>/build. Only `build` may be created; the root never is."""
    check_root(cfg)
    build = Path(cfg.root) / 'build'
    build.mkdir(mode=0o700, exist_ok=True)
    return build / f'{name}-{int(time.time())}-{os.urandom(3).hex()}'


def export_pin(cfg, pin_clone, dest: Path):
    """`git archive` of the pin from a read-only clone, unpacked into a new folder under <root>/build."""
    dest.mkdir(exist_ok=False)
    commit = subprocess.run(['git', '-C', str(pin_clone), 'rev-parse', f'{PIN_TAG}^{{commit}}'],
                            check=True, capture_output=True, text=True).stdout.strip()
    if commit != PIN_COMMIT:
        raise BuildFailed(f'{PIN_TAG} in {pin_clone} is {commit}, expected {PIN_COMMIT}')
    arch = subprocess.Popen(['git', '-C', str(pin_clone), 'archive', PIN_TAG], stdout=subprocess.PIPE)
    subprocess.run(['tar', '-x', '-C', str(dest)], stdin=arch.stdout, check=True)
    if arch.wait() != 0:
        raise BuildFailed('git archive failed')
    return dest


def build_pin(cfg, pin_clone, docker=None):
    dest = _context_dir(cfg, 'pin')
    docker = docker or DockerCLI()
    try:
        ensure_builder(docker)
        src = export_pin(cfg, pin_clone, dest)
        tag = f'hti-pin:{PIN_TAG}'
        build_image(cfg, 'pin', src, tag, docker=docker)
        return tag
    finally:
        shutil.rmtree(dest, ignore_errors=True)


def build_control(cfg, pin_clone, which, docker=None):
    from . import controls
    dest = _context_dir(cfg, f'control-{which}')
    docker = docker or DockerCLI()
    try:
        ensure_builder(docker)
        src = export_pin(cfg, pin_clone, dest)
        controls.apply_patch(which, src)
        tag = controls.control_tag(which)
        build_image(cfg, 'control', src, tag, docker=docker)
        return tag
    finally:
        shutil.rmtree(dest, ignore_errors=True)


def build_sampler(cfg, docker=None):
    """Build the py-spy sampler (observer/Dockerfile, base image and py-spy pinned there), disk-gated.

    A local build has no registry digest, so its image ID (content-addressed) is the pin to put
    in the run config as `stacks_image`.
    """
    docker = docker or DockerCLI()
    ensure_builder(docker)
    entry = build_image(cfg, 'sampler', OBSERVER, SAMPLER_TAG, docker=docker, dockerfile=OBSERVER / 'Dockerfile')
    return {'tag': SAMPLER_TAG, 'stacks_image': entry['id']}
