"""Run configuration (schema 1), read from a TOML file.

The config names where the test install keeps its data (the run root), which
paths count as the live install, and the limits the launcher enforces. Missing
limits load as None; the launcher refuses to start without them.
"""
from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_LIVE_ROOTS = ('/home/macpro/.hermes', '/mnt/ssd/hermes')
DEFAULT_DOCKER_ROOT = '/var/lib/docker'
DEFAULT_GATEWAY_LOG = '/home/macpro/.hermes/logs/gateway.log'
LIVE_DISK_DOCKER_LIMITS = {'start': 83, 'abort': 84}   # TRD r3: the Docker root on the live SSD
CAP_KEYS = ('rbps', 'wbps', 'riops', 'wiops')
DEVICE_ROLES = ('run_root', 'docker_root')


_DIGEST = re.compile(r'^(?:[^@\s]+@)?sha256:[0-9a-f]{64}$')


def pinned_by_digest(image: str) -> bool:
    """`name@sha256:<64 hex>` or a bare content-addressed image ID `sha256:<64 hex>`."""
    return bool(_DIGEST.match(image or ''))


class ConfigError(Exception):
    exit_code = 3


@dataclass
class RunConfig:
    root: Path
    live_roots: list[Path]
    docker_root: Path = Path(DEFAULT_DOCKER_ROOT)
    memory_limit: str | None = None
    cpus: float | None = None
    io_caps: dict = field(default_factory=dict)
    io_weight: int | None = None
    budget_bytes: dict = field(default_factory=dict)
    disk_limits: dict = field(default_factory=dict)
    require_io_weight: bool = True
    io_weight_decision: str | None = None
    thresholds_file: Path | None = None
    gateway_log: Path = Path(DEFAULT_GATEWAY_LOG)
    stacks_image: str | None = None
    purge_image: str | None = None
    source: Path | None = None

    def limit(self, mount_role: str, kind: str) -> int:
        return int(self.disk_limits[mount_role][kind])


def _int_map(raw, name, keys):
    if not isinstance(raw, dict):
        raise ConfigError(f'{name} must be a table')
    out = {}
    for key in keys:
        if key not in raw:
            raise ConfigError(f'{name}.{key} is missing')
        value = raw[key]
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ConfigError(f'{name}.{key} must be a non-negative integer')
        out[key] = value
    return out


def parse(data: dict, source: Path | None = None) -> RunConfig:
    if data.get('schema') != 1:
        raise ConfigError('schema must be 1')
    if 'root' not in data:
        raise ConfigError('root is missing')
    root = Path(data['root'])
    if not root.is_absolute():
        raise ConfigError('root must be an absolute path')
    live_roots = []
    for p in (*DEFAULT_LIVE_ROOTS, *(data.get('live_roots') or [])):
        if Path(p) not in live_roots:   # the defaults are always kept; a config only adds roots
            live_roots.append(Path(p))
    gateway_log = Path(data.get('gateway_log', DEFAULT_GATEWAY_LOG))
    if not gateway_log.is_absolute():
        raise ConfigError('gateway_log must be an absolute path')

    io_caps = {}
    for role, raw in (data.get('io_caps') or {}).items():
        if role not in DEVICE_ROLES:
            raise ConfigError(f'io_caps.{role}: unknown device role')
        io_caps[role] = _int_map(raw, f'io_caps.{role}', CAP_KEYS)

    budget = _int_map(data.get('budget_bytes') or {}, 'budget_bytes', ('images', 'root', 'copies'))

    limits = {'docker_root': {'start': 83, 'abort': 84}}
    for role, raw in (data.get('disk_limits') or {}).items():
        if role not in DEVICE_ROLES:
            raise ConfigError(f'disk_limits.{role}: unknown mount role')
        limits[role] = _int_map(raw, f'disk_limits.{role}', ('start', 'abort'))
    if 'run_root' not in limits:
        raise ConfigError('disk_limits.run_root is missing')
    for role, lim in limits.items():
        if not 0 < lim['start'] < lim['abort'] <= 100:
            raise ConfigError(f'disk_limits.{role}: need 0 < start < abort <= 100')

    require = data.get('require_io_weight', True)
    if not isinstance(require, bool):
        raise ConfigError('require_io_weight must be true or false')
    cpus = data.get('cpus')
    if cpus is not None and (not isinstance(cpus, (int, float)) or isinstance(cpus, bool) or cpus <= 0):
        raise ConfigError('cpus must be a positive number')
    stacks_image = data.get('stacks_image')
    if stacks_image is not None and not pinned_by_digest(stacks_image):
        raise ConfigError('stacks_image must be pinned by digest (name@sha256:<64 hex>) or be a local '
                          'image ID (sha256:<64 hex>, printed by hti image build-sampler)')
    thresholds = data.get('thresholds_file')

    return RunConfig(
        root=root,
        live_roots=live_roots,
        docker_root=Path(data.get('docker_root', DEFAULT_DOCKER_ROOT)),
        memory_limit=data.get('memory_limit'),
        cpus=float(cpus) if cpus is not None else None,
        io_caps=io_caps,
        io_weight=data.get('io_weight'),
        budget_bytes=budget,
        disk_limits=limits,
        require_io_weight=require,
        io_weight_decision=data.get('io_weight_decision') or None,
        thresholds_file=Path(thresholds) if thresholds else None,
        gateway_log=gateway_log,
        stacks_image=stacks_image,
        purge_image=data.get('purge_image'),
        source=source,
    )


def check_docker_root_limits(cfg: RunConfig, stat=os.stat) -> None:
    """Refuse Docker-root limits above 83/84 when the Docker root shares a disk with an existing live root."""
    lim = cfg.disk_limits['docker_root']
    if all(lim[k] <= v for k, v in LIVE_DISK_DOCKER_LIMITS.items()):
        return
    try:
        dev = stat(str(cfg.docker_root)).st_dev
    except OSError:
        dev = None
    for live in cfg.live_roots:
        try:
            shared = dev is None or stat(str(live)).st_dev == dev
        except FileNotFoundError:
            continue
        except PermissionError as exc:
            raise ConfigError(f'cannot check live root {live}: {exc}') from exc
        if shared:
            raise ConfigError(f'disk_limits.docker_root {lim["start"]}/{lim["abort"]} is above 83/84 and the '
                              f'Docker root may share a disk with live root {live}')


def load(path, stat=os.stat) -> RunConfig:
    path = Path(path)
    try:
        data = tomllib.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError as exc:
        raise ConfigError(f'config not found: {path}') from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f'config is not valid TOML: {exc}') from exc
    cfg = parse(data, source=path)
    check_docker_root_limits(cfg, stat=stat)
    return cfg
