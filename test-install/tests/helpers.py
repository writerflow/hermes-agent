"""Shared test helpers: config files, fake statvfs, fake Docker runner."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

GiB = 1024 ** 3


def config_text(root, *, live_roots=None, require_io_weight=True, io_weight_decision=None,
                images=8 * GiB, root_budget=50 * GiB, copies=1 * GiB, run_root_limits=(90, 95),
                memory_limit='6g', cpus=4.0, thresholds_file=None, extra='', docker_root_limits=(83, 84)):
    live_roots = live_roots if live_roots is not None else ['/home/macpro/.hermes', '/mnt/ssd/hermes']
    lines = [
        'schema = 1',
        f'root = "{root}"',
        'live_roots = [' + ', '.join(f'"{p}"' for p in live_roots) + ']',
        'docker_root = "/var/lib/docker"',
    ]
    if memory_limit is not None:
        lines.append(f'memory_limit = "{memory_limit}"')
    if cpus is not None:
        lines.append(f'cpus = {cpus}')
    lines.append(f'require_io_weight = {"true" if require_io_weight else "false"}')
    if io_weight_decision:
        lines.append(f'io_weight_decision = "{io_weight_decision}"')
    if thresholds_file:
        lines.append(f'thresholds_file = "{thresholds_file}"')
    lines += [
        extra,
        '[io_caps.run_root]', 'rbps = 52428800', 'wbps = 20971520', 'riops = 400', 'wiops = 200',
        '[io_caps.docker_root]', 'rbps = 104857600', 'wbps = 52428800', 'riops = 1000', 'wiops = 500',
        '[budget_bytes]', f'images = {images}', f'root = {root_budget}', f'copies = {copies}',
        '[disk_limits.docker_root]', f'start = {docker_root_limits[0]}', f'abort = {docker_root_limits[1]}',
        '[disk_limits.run_root]', f'start = {run_root_limits[0]}', f'abort = {run_root_limits[1]}',
    ]
    return '\n'.join(lines) + '\n'


def write_config(tmp_path, root, **kw) -> Path:
    path = Path(tmp_path) / 'run.toml'
    path.write_text(config_text(root, **kw), encoding='utf-8')
    return path


@dataclass
class FakeStatvfs:
    """A statvfs result with a 1-byte fragment size so counts are bytes."""
    used: int
    avail: int
    reserved: int = 0

    @property
    def f_frsize(self):
        return 1

    @property
    def f_blocks(self):
        return self.used + self.avail + self.reserved

    @property
    def f_bfree(self):
        return self.avail + self.reserved

    @property
    def f_bavail(self):
        return self.avail


@dataclass
class Result:
    returncode: int = 0
    stdout: str = ''
    stderr: str = ''


@dataclass
class FakeRunner:
    """Records every argv; answers by the first matching prefix in `answers`."""
    answers: list = field(default_factory=list)
    calls: list = field(default_factory=list)

    def __call__(self, argv, input=None, timeout=None):
        self.calls.append(list(argv))
        for prefix, result in self.answers:
            if list(argv[:len(prefix)]) == list(prefix):
                return result(argv) if callable(result) else result
        return Result(0, '', '')

    def find(self, *prefix):
        return [c for c in self.calls if c[:len(prefix)] == list(prefix)]


def inspect_json(**over):
    base = {
        'Id': 'c0ffee',
        'Name': '/hti-gw-R',
        'Config': {'Labels': {'hti.run': 'R'}, 'Env': []},
        'HostConfig': {'NetworkMode': 'hti-R', 'Privileged': False, 'ReadonlyRootfs': True,
                       'CapAdd': None, 'Binds': None},
        'Mounts': [{'Type': 'bind', 'Source': '/srv/run/R/data', 'Destination': '/opt/data', 'RW': True}],
        'NetworkSettings': {'Networks': {'hti-R': {}}},
    }
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            base[key] = {**base[key], **value}
        else:
            base[key] = value
    return base


def dump(path, obj):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(obj), encoding='utf-8')


def tree_hash(root) -> str:
    import hashlib
    h = hashlib.sha256()
    for dirpath, _dirs, files in sorted(os.walk(root)):
        for name in sorted(files):
            p = Path(dirpath) / name
            h.update(str(p.relative_to(root)).encode())
            h.update(p.read_bytes())
    return h.hexdigest()
