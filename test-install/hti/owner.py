"""Find the owner process: the one process holding the other end of every in-flight
managed worker's control pipe (review advisory D3-A4).

At the pin a managed worker reads its control pipe on stdin (fd 0). In the image the
gateway runs under s6, so wrappers sit above the real owner; a wrapper holding the pipe
is refused rather than signalled.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

WRAPPERS = ('s6-svscan', 's6-supervise', 's6-setuidgid', 's6-envdir', 'with-contenv', 'tini', '/init',
            'main-wrapper.sh', 'entrypoint.sh', 'tini-shim.sh')
WORKER_MARK = 'agent.managed_worker'


class OwnerAmbiguous(Exception):
    exit_code = 4


class OwnerIsWrapper(Exception):
    exit_code = 4


def load_proc_tree(proc_root) -> dict:
    """{pid: {'cmdline': [...], 'fds': {fd: target}}} from a /proc-shaped folder."""
    snap = {}
    for d in Path(proc_root).iterdir():
        if not d.name.isdigit():
            continue
        try:
            raw = (d / 'cmdline').read_bytes()
            fds = {}
            fd_dir = d / 'fd'
            if fd_dir.is_dir():
                for f in fd_dir.iterdir():
                    try:
                        fds[f.name] = os.readlink(f)
                    except OSError:
                        pass
        except OSError:
            continue
        snap[int(d.name)] = {'cmdline': [a.decode('utf-8', 'replace') for a in raw.split(b'\0') if a],
                             'fds': fds}
    return snap


# Run inside the gateway container as root: `docker exec -u root -i <gw> python3 -`.
SNAPSHOT_SCRIPT = r'''
import json, os
out = {}
for pid in os.listdir("/proc"):
    if not pid.isdigit():
        continue
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            cmd = [a.decode("utf-8", "replace") for a in fh.read().split(b"\0") if a]
        fds = {}
        for fd in os.listdir(f"/proc/{pid}/fd"):
            try:
                fds[fd] = os.readlink(f"/proc/{pid}/fd/{fd}")
            except OSError:
                pass
    except OSError:
        continue
    out[pid] = {"cmdline": cmd, "fds": fds}
print(json.dumps(out))
'''


def parse_snapshot(text) -> dict:
    return {int(k): v for k, v in json.loads(text).items()}


def snapshot_container(docker, cid) -> dict:
    res = docker.exec(cid, ['python3', '-'], user='root', input=SNAPSHOT_SCRIPT, timeout=30)
    return parse_snapshot(res.stdout)


def managed_worker_pids(snap) -> list[int]:
    return sorted(pid for pid, info in snap.items() if WORKER_MARK in ' '.join(info['cmdline']))


def _is_wrapper(cmdline) -> bool:
    joined = ' '.join(cmdline)
    return any(w in joined for w in WRAPPERS) or (cmdline and Path(cmdline[0]).name in ('sh', 'bash', 'dash'))


def find_owner(proc, worker_pids) -> int:
    snap = proc if isinstance(proc, dict) else load_proc_tree(proc)
    if not worker_pids:
        raise OwnerAmbiguous('no in-flight managed worker to find the owner from')
    owners = set()
    for wpid in worker_pids:
        pipe = snap.get(wpid, {}).get('fds', {}).get('0', '')
        if not pipe.startswith('pipe:'):
            raise OwnerAmbiguous(f'worker {wpid} has no control pipe on fd 0 ({pipe or "missing"})')
        holders = {pid for pid, info in snap.items() if pid != wpid and pipe in info['fds'].values()}
        if not holders:
            raise OwnerAmbiguous(f'no process holds the other end of worker {wpid} control pipe {pipe}')
        if len(holders) > 1:
            raise OwnerAmbiguous(f'worker {wpid} control pipe {pipe} is held by {sorted(holders)}')
        owners |= holders
    if len(owners) != 1:
        raise OwnerAmbiguous(f'workers {worker_pids} have different pipe holders {sorted(owners)}')
    pid = owners.pop()
    if _is_wrapper(snap[pid]['cmdline']):
        raise OwnerIsWrapper(f'pipe holder {pid} is a wrapper: {" ".join(snap[pid]["cmdline"])}')
    return pid
