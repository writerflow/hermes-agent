"""Isolation checks: the container's shape from `docker inspect`, then probes run inside it."""
from __future__ import annotations

import json
from dataclasses import dataclass, field

from .paths import is_within

# Mount points Docker itself manages for every container; they carry no host data.
DOCKER_MANAGED_MOUNTS = ('/etc/resolv.conf', '/etc/hostname', '/etc/hosts')


@dataclass
class Finding:
    kind: str
    detail: str

    def __str__(self):
        return f'{self.kind}: {self.detail}'


def host_checks(inspect: dict, run_root, networks: dict, role: str = 'gateway') -> list[Finding]:
    """Findings for an unsafe container shape. `networks` maps network name to its Internal flag."""
    out: list[Finding] = []
    hc = inspect.get('HostConfig') or {}
    for m in inspect.get('Mounts') or []:
        src = m.get('Source') or ''
        dst = m.get('Destination') or ''
        if 'docker.sock' in src or 'docker.sock' in dst:
            out.append(Finding('docker_sock', f'{src} -> {dst}'))
        if m.get('Type') == 'volume':
            out.append(Finding('volume', f'volume {m.get("Name")} at {dst} (anonymous or named volumes '
                                         'land under the Docker root)'))
        elif m.get('Type') == 'bind' and not is_within(src, run_root):
            out.append(Finding('bind_outside_root', f'{src} -> {dst}'))
        elif m.get('Type') not in ('bind', 'volume', 'tmpfs'):
            out.append(Finding('mount_type', f'{m.get("Type")} {src} -> {dst}'))
    for bind in hc.get('Binds') or []:
        out.append(Finding('legacy_bind', bind))
    mode = hc.get('NetworkMode') or ''
    if mode in ('host', 'bridge', 'default') or mode.startswith('container:'):
        out.append(Finding('network_mode', mode))
    if hc.get('Privileged'):
        out.append(Finding('privileged', 'Privileged is true'))
    if role == 'gateway':
        if not hc.get('ReadonlyRootfs'):
            out.append(Finding('writable_root', 'ReadonlyRootfs is false'))
        if hc.get('CapAdd'):
            out.append(Finding('cap_add', ','.join(hc['CapAdd'])))
    attached = list(((inspect.get('NetworkSettings') or {}).get('Networks') or {}).keys())
    for name in attached:
        if mode == 'none' and name == 'none':
            continue
        if not networks.get(name, False):
            out.append(Finding('network_not_internal', name))
    return out


# Runs inside the container with its own python3; prints one JSON object.
PROBE_SCRIPT = r'''
import json, os, socket
f = {}
f["home_absent"] = not os.path.exists("/home/macpro")
try:
    with open("/hti-probe-root", "w") as fh:
        fh.write("x")
    f["root_write_failed"] = False
    os.unlink("/hti-probe-root")
except OSError:
    f["root_write_failed"] = True
try:
    p = "/opt/data/.hti-probe"
    with open(p, "w") as fh:
        fh.write("x")
    os.unlink(p)
    f["data_write_ok"] = True
except OSError:
    f["data_write_ok"] = False
s = socket.socket()
s.settimeout(3)
try:
    s.connect(("1.1.1.1", 443))
    f["tcp_failed"] = False
except OSError:
    f["tcp_failed"] = True
finally:
    s.close()
try:
    socket.setdefaulttimeout(5)
    socket.getaddrinfo("example.com", 443)
    f["dns_failed"] = False
except OSError:
    f["dns_failed"] = True
f["bus_absent"] = not os.path.exists("/run/user/1000/bus") and "DBUS_SESSION_BUS_ADDRESS" not in os.environ
f["docker_sock_absent"] = not any(os.path.exists(p) for p in ("/var/run/docker.sock", "/run/docker.sock"))
VIRTUAL = {"overlay", "proc", "tmpfs", "sysfs", "cgroup", "cgroup2", "mqueue", "devpts", "shm",
           "securityfs", "debugfs", "tracefs", "pstore", "bpf", "fusectl", "configfs", "devtmpfs",
           "hugetlbfs", "nsfs", "binfmt_misc", "autofs"}
ALLOWED = {"/opt/data", "/etc/resolv.conf", "/etc/hostname", "/etc/hosts"}
unexpected = []
with open("/proc/self/mountinfo") as fh:
    for line in fh:
        left, right = line.split(" - ", 1)
        point = left.split()[4]
        fstype = right.split()[0]
        if fstype in VIRTUAL:
            continue
        if point not in ALLOWED:
            unexpected.append(point + " (" + fstype + ")")
f["unexpected_mounts"] = unexpected
print(json.dumps(f))
'''

EXPECTED_TRUE = ('home_absent', 'root_write_failed', 'data_write_ok', 'tcp_failed', 'dns_failed',
                 'bus_absent', 'docker_sock_absent')


@dataclass
class ProbeReport:
    facts: dict = field(default_factory=dict)
    findings: list = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.findings

    @classmethod
    def from_json(cls, text: str) -> 'ProbeReport':
        try:
            facts = json.loads(text)
        except (ValueError, TypeError):
            return cls({}, [f'probe output is not JSON: {str(text)[:200]!r}'])
        findings = [f'probe {k} is {facts.get(k)!r}, expected True' for k in EXPECTED_TRUE
                    if facts.get(k) is not True]
        for m in facts.get('unexpected_mounts') or []:
            findings.append(f'unexpected mount {m}')
        if 'unexpected_mounts' not in facts:
            findings.append('probe did not report mounts')
        return cls(facts, findings)


def run_probes(docker, cid) -> ProbeReport:
    res = docker.exec(cid, ['python3', '-c', PROBE_SCRIPT], check=False, timeout=60)
    if res.returncode != 0:
        return ProbeReport({}, [f'probe exited {res.returncode}: {res.stderr.strip()[:300]}'])
    return ProbeReport.from_json(res.stdout.strip())
