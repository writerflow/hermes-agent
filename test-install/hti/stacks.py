"""Stack samples of the owner process from a hardened py-spy sidecar (D-3, advisory A3).

The sidecar shares the gateway container's PID namespace and nothing else: no network,
every capability dropped except SYS_PTRACE, read-only root, image pinned by digest (a registry digest, or for a locally built sampler its
content-addressed image ID).
`py-spy dump --nonblocking` does not pause the target. If a build without that flag is
used, probe stalls that overlap a sample are excluded from U1 stall counts and logged.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

THREAD = re.compile(r'^Thread (\S+) \(([^)]*)\): "(.*)"\s*$')
FRAME = re.compile(r'^\s+(\S+) \(([^:)]+)(?::(\d+))?\)\s*$')
PROCESS = re.compile(r'^Process (\d+):')
LOOP_FUNCS = ('run_forever', '_run_once', 'run_until_complete')


@dataclass
class Frame:
    function: str
    file: str
    line: int | None = None


@dataclass
class Thread:
    ident: str
    state: str
    name: str
    frames: list = field(default_factory=list)

    @property
    def loop(self) -> bool:
        return any(f.function in LOOP_FUNCS and 'asyncio' in f.file for f in self.frames)


@dataclass
class StackSample:
    pid: int
    start: float
    end: float
    threads: list = field(default_factory=list)
    nonblocking: bool = True

    def loop_thread(self):
        return next((t for t in self.threads if t.loop), None)


def parse_dump(text: str, start: float, end: float, nonblocking: bool = True) -> StackSample:
    pid, threads, cur = 0, [], None
    for line in text.splitlines():
        m = PROCESS.match(line)
        if m:
            pid = int(m.group(1))
            continue
        m = THREAD.match(line)
        if m:
            cur = Thread(m.group(1), m.group(2), m.group(3))
            threads.append(cur)
            continue
        m = FRAME.match(line)
        if m and cur is not None:
            cur.frames.append(Frame(m.group(1), m.group(2), int(m.group(3)) if m.group(3) else None))
    return StackSample(pid, start, end, threads, nonblocking)


def sidecar_argv(gateway_container, image, owner_pid, run_id, nonblocking=True):
    from .config import pinned_by_digest
    if not pinned_by_digest(image):
        raise ValueError('the stack sampler image must be pinned by digest (name@sha256:<64 hex> or a local '
                         'image ID sha256:<64 hex>)')
    argv = ['run', '--rm', '--network', 'none', '--cap-drop', 'ALL', '--cap-add', 'SYS_PTRACE',
            '--read-only', '--security-opt', 'no-new-privileges', '--memory', '128m',
            '--label', f'hti.run={run_id}', '--label', 'hti.container=stacks',
            '--pid', f'container:{gateway_container}', image, 'py-spy', 'dump']
    if nonblocking:
        argv.append('--nonblocking')
    return argv + ['--pid', str(owner_pid)]


def sample(docker, gateway_container, image, owner_pid, run_id, clock=time.time) -> StackSample:
    start = clock()
    res = docker.call(sidecar_argv(gateway_container, image, owner_pid, run_id), timeout=60, check=False)
    end = clock()
    if res.returncode != 0:
        raise RuntimeError(f'py-spy dump exited {res.returncode}: {res.stderr.strip()[:300]}')
    return parse_dump(res.stdout, start, end)


def exclude_sample_overlaps(stalls, samples):
    """Drop stalls that overlap a blocking sample's start-to-end interval; return (kept, excluded)."""
    blocking = [s for s in samples if not s.nonblocking]
    kept, excluded = [], []
    for st in stalls:
        hit = next((s for s in blocking if st[0] <= s.end and s.start <= st[1]), None)
        if hit:
            excluded.append({'stall': st, 'sample': (hit.start, hit.end), 'why': 'blocking py-spy sample'})
        else:
            kept.append(st)
    return kept, excluded


def sample_running(gate, pin_run=None):
    """Host: start the pin image, put a turn in flight, sample its owner once (Task 7 host test).

    Unknown made a test: whether py-spy reads the pin image's Python. Refuses without a
    sampler image in the config (`hti image build-sampler` prints the image ID to use).
    """
    image = getattr(gate.config, 'stacks_image', None)
    if not image:
        raise ValueError('stacks_image is not set in the run config; build it with hti image build-sampler')
    if pin_run is None:
        from .pin import PinRun as pin_run
    with pin_run(gate, 'stacks') as run:
        owner_pid = run.owner_of_turn_in_flight()
        return sample(run.docker, run.container, image, owner_pid, run.run_id)
