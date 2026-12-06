"""I/O controls: which disk a path is on, what a container's cgroup holds, whether weights act.

Docker sets `io.max` from `--device-*-bps/-iops` at container creation; macpro
cannot change it later (the files are root-owned). Per the kernel's cgroup-v2
documentation (relayed, not measured here) `io.weight` acts only under BFQ or
iocost, while `io.max` throttling works with any scheduler.
"""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path


class DeviceUnknown(Exception):
    exit_code = 2


@dataclass(frozen=True)
class Device:
    majmin: str
    node: str


def device_of(path, sys_root='/sys', stat=os.stat) -> Device:
    """The whole disk holding `path`, as major:minor and its /dev node."""
    st_dev = stat(os.path.realpath(path)).st_dev
    majmin = f'{os.major(st_dev)}:{os.minor(st_dev)}'
    link = Path(sys_root) / 'dev' / 'block' / majmin
    if not link.exists():
        raise DeviceUnknown(f'{path}: no block device for {majmin} (overlay or virtual file system?)')
    real = Path(os.path.realpath(link))
    if (real / 'partition').exists():
        real = real.parent
    disk_majmin = (real / 'dev').read_text().strip()
    return Device(disk_majmin, f'/dev/{real.name}')


def resolve_devices(cfg, sys_root='/sys') -> dict:
    return {'run_root': device_of(cfg.root, sys_root), 'docker_root': device_of(cfg.docker_root, sys_root)}


def _active(scheduler_text: str) -> str:
    m = re.search(r'\[([^\]]+)\]', scheduler_text)
    return m.group(1) if m else scheduler_text.strip()


def weight_effective(scheduler_text: str, iocost_qos: str, majmin: str | None = None):
    """(effective, why) for io.weight on a disk with this scheduler and root io.cost.qos."""
    sched = _active(scheduler_text)
    if sched == 'bfq':
        return True, 'scheduler bfq'
    for line in iocost_qos.splitlines():
        parts = line.split()
        if parts and 'enable=1' in parts and (majmin is None or parts[0] == majmin):
            return True, f'iocost enabled on {parts[0]}'
    return False, f'scheduler {sched}, no iocost'


def weight_state(cfg, devices, sys_root='/sys'):
    """Whether io.weight acts on the run root's disk. Reads sysfs only."""
    dev = devices['run_root']
    name = dev.node.rsplit('/', 1)[-1]
    link = Path(sys_root) / 'dev' / 'block' / dev.majmin
    base = Path(os.path.realpath(link)) if link.exists() else Path(sys_root) / 'block' / name
    try:
        sched = (base / 'queue' / 'scheduler').read_text()
    except OSError as exc:
        return False, f'run_root: scheduler unreadable ({exc.strerror})'
    try:
        qos = (Path(sys_root) / 'fs' / 'cgroup' / 'io.cost.qos').read_text()
    except OSError:
        qos = ''
    ok, why = weight_effective(sched, qos, dev.majmin)
    return ok, f'run_root: {why}'


@dataclass
class IoState:
    io_max: dict = field(default_factory=dict)
    io_weight: str | None = None


def read_scope(scope_dir) -> IoState:
    scope = Path(scope_dir)
    state = IoState()
    for line in (scope / 'io.max').read_text().splitlines():
        parts = line.split()
        if not parts:
            continue
        vals = {}
        for kv in parts[1:]:
            k, _, v = kv.partition('=')
            vals[k] = None if v == 'max' else int(v)
        state.io_max[parts[0]] = vals
    w = scope / 'io.weight'
    state.io_weight = w.read_text().strip() if w.exists() else None
    return state


def effective_caps(cfg, devices) -> dict:
    """{majmin: (node, caps)}; a disk shared by both roles gets the smaller value of each cap."""
    out = {}
    for role in ('run_root', 'docker_root'):
        dev, caps = devices[role], cfg.io_caps[role]
        if dev.majmin in out:
            node, prev = out[dev.majmin]
            caps = {k: min(prev[k], caps[k]) for k in caps}
        out[dev.majmin] = (dev.node, dict(caps))
    return out


def caps_mismatches(state: IoState, cfg, devices) -> list[str]:
    out = []
    for majmin, (_node, want) in effective_caps(cfg, devices).items():
        have = state.io_max.get(majmin)
        if have is None:
            out.append(f'{majmin}: no io.max line')
            continue
        for key, value in want.items():
            if have.get(key) != value:
                out.append(f'{majmin}: {key} is {have.get(key)}, configured {value}')
    return out


def container_scope(docker, cid, cgroup_root='/sys/fs/cgroup') -> Path:
    """The container's cgroup folder: systemd driver (docker-<id>.scope) or cgroupfs (docker/<id>)."""
    full = docker.inspect(cid)['Id']
    root = Path(cgroup_root)
    hits = [p for p in (root / 'system.slice' / f'docker-{full}.scope', root / 'docker' / full) if p.is_dir()]
    if not hits:
        raise DeviceUnknown(f'no cgroup scope found for container {full[:12]}')
    return hits[0]


THROTTLE_SCRIPT = (
    'import os,sys,time\n'
    'p=sys.argv[1]; b=b"x"*1048576\n'
    't=time.monotonic()\n'
    'fd=os.open(p,os.O_WRONLY|os.O_CREAT|os.O_TRUNC,0o600)\n'
    'for _ in range(64):\n'
    '    os.write(fd,b); os.fsync(fd)\n'
    'os.close(fd); os.unlink(p)\n'
    'print(time.monotonic()-t)\n'
)


def measure_throttle(cfg, image, run_id, docker=None):
    """Host only: time 64 MiB of fsync writes on the run root, capped and uncapped."""
    from .docker import DockerCLI
    docker = docker or DockerCLI()
    devs = resolve_devices(cfg)
    rdir = Path(cfg.root) / run_id
    rdir.mkdir(mode=0o700)
    data = rdir / 'data'
    data.mkdir()
    os.chmod(data, 0o777)
    results = {}
    try:
        for label, caps in (('capped_s', True), ('uncapped_s', False)):
            argv = ['run', '--rm', '--network', 'none', '--read-only', '--label', f'hti.run={run_id}',
                    '--mount', f'type=bind,src={data},dst=/opt/data', '--entrypoint', 'python3']
            if caps:
                dev, c = devs['run_root'].node, cfg.io_caps['run_root']
                argv += ['--device-write-bps', f'{dev}:{c["wbps"]}', '--device-write-iops', f'{dev}:{c["wiops"]}']
            argv += [image, '-c', THROTTLE_SCRIPT, f'/opt/data/throttle-{label}']
            started = time.monotonic()
            out = docker.call(argv, timeout=1800).stdout.strip()
            results[label] = float(out.splitlines()[-1]) if out else time.monotonic() - started
    finally:
        import shutil
        shutil.rmtree(rdir, ignore_errors=False)
    return results
