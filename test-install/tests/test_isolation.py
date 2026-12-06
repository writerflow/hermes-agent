import json

from hti import isolation

from helpers import inspect_json

ROOT = '/srv/run'


def _kinds(findings):
    return sorted(f.kind for f in findings)


def test_host_checks_accept_safe_gateway_shape():
    assert isolation.host_checks(inspect_json(), ROOT, networks={'hti-R': True}) == []


def test_host_checks_reject_unsafe_container_shapes():
    cases = {
        'bind_outside_root': inspect_json(Mounts=[
            {'Type': 'bind', 'Source': '/home/macpro', 'Destination': '/h', 'RW': True}]),
        'bind_prefix_sibling': inspect_json(Mounts=[
            {'Type': 'bind', 'Source': '/srv/run-other/x', 'Destination': '/h', 'RW': True}]),
        'anonymous_volume': inspect_json(Mounts=[
            {'Type': 'volume', 'Name': '3f2a', 'Source': '/var/lib/docker/volumes/3f2a/_data',
             'Destination': '/opt/data', 'RW': True}]),
        'docker_sock': inspect_json(Mounts=[
            {'Type': 'bind', 'Source': '/srv/run/R/docker.sock', 'Destination': '/var/run/docker.sock',
             'RW': True}]),
        'host_network': inspect_json(HostConfig={'NetworkMode': 'host'}),
        'privileged': inspect_json(HostConfig={'Privileged': True}),
        'writable_root': inspect_json(HostConfig={'ReadonlyRootfs': False}),
        'cap_add': inspect_json(HostConfig={'CapAdd': ['SYS_ADMIN']}),
        'legacy_binds': inspect_json(HostConfig={'Binds': ['/home/macpro:/h']}),
    }
    for name, shape in cases.items():
        assert isolation.host_checks(shape, ROOT, networks={'hti-R': True}), name
    # A network that is not internal is a finding.
    assert 'network_not_internal' in _kinds(isolation.host_checks(inspect_json(), ROOT,
                                                                  networks={'hti-R': False}))
    # Read-only root and no added capability are gateway rules; a sidecar role is checked without them.
    side = inspect_json(HostConfig={'ReadonlyRootfs': True, 'CapAdd': ['SYS_PTRACE']})
    assert isolation.host_checks(side, ROOT, networks={'hti-R': True}, role='sidecar') == []


def test_probe_report_parses_facts_and_flags_failures():
    good = {'home_absent': True, 'root_write_failed': True, 'data_write_ok': True, 'tcp_failed': True,
            'dns_failed': True, 'bus_absent': True, 'docker_sock_absent': True, 'unexpected_mounts': []}
    assert isolation.ProbeReport.from_json(json.dumps(good)).ok
    bad = dict(good, tcp_failed=False, unexpected_mounts=['/x'])
    rep = isolation.ProbeReport.from_json(json.dumps(bad))
    assert not rep.ok
    assert any('tcp' in f for f in rep.findings) and any('/x' in f for f in rep.findings)
    assert not isolation.ProbeReport.from_json('not json').ok
