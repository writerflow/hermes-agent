"""Host tests on the pin image. They need the image built on this host (sda1 room), the run
root and the D-1 record; until then they are skipped, or fail at the host gate."""
import os
import subprocess

import pytest

from hti import launcher, owner
from hti.docker import DockerCLI

HEALTH = ("import urllib.request,sys\n"
          "try:\n print(urllib.request.urlopen('http://127.0.0.1:8642/health', timeout=5).status)\n"
          "except Exception as e:\n print('ERR', e); sys.exit(1)\n")


@pytest.fixture
def pin_run(host_gate):
    run_id = host_gate.run_id('pin')
    docker = DockerCLI()
    try:
        yield launcher.launch(host_gate.config, run_id, host_gate.pin_image, docker=docker), docker
    finally:
        launcher.stop(host_gate.config, run_id, docker=docker, purge=True)


@pytest.mark.host
def test_pin_image_starts_read_only_with_data_mount(pin_run):
    """Unknown made a test: s6-overlay and stage2 under --read-only, including stage2's usermod
    (review advisory 4). Stop: if writes fail, record which paths and route options to the reviewer."""
    res, docker = pin_run
    out = docker.exec(res.container_id, ['python3', '-c', HEALTH], check=False, timeout=60)
    logs = subprocess.run(['docker', 'logs', res.container_id], capture_output=True, text=True).stderr
    assert out.returncode == 0 and out.stdout.strip() == '200', (out.stdout, logs[-2000:])
    uid = docker.exec(res.container_id, ['id', '-u', 'hermes'], check=False).stdout.strip()
    assert 'usermod' not in logs.lower() or 'cannot' not in logs.lower(), logs[-2000:]
    assert uid == str(os.getuid()), f'HERMES_UID remap did not take effect under --read-only (uid {uid})'


@pytest.mark.host
def test_pin_image_isolation_probes(pin_run):
    res, _docker = pin_run
    assert res.probes.ok, res.probes.findings


@pytest.mark.host
@pytest.mark.xfail(strict=True, reason='no driver yet puts a managed worker in flight in the pin container '
                   '(host binding, follow-up WRI-2750 PR)')
def test_owner_found_in_live_container(pin_run):
    res, docker = pin_run
    snap = owner.snapshot_container(docker, res.container_id)
    workers = owner.managed_worker_pids(snap)
    assert workers, 'drive a turn first so a managed worker is in flight'
    assert owner.find_owner(snap, workers)


@pytest.mark.host
@pytest.mark.xfail(strict=True, reason='Kanban submitter driver not bound to the pin yet '
                   '(host binding, follow-up WRI-2750 PR)')
def test_retried_budgets_do_not_end_submitter(pin_run):
    """A 40 s quiet owner (above 30 s and 10 s, below 180 s) leaves an in-flight Kanban submitter
    alive, confirming the "retried" marks of the budget table."""
    pytest.fail('needs a Kanban submitter driver bound to the pin (Task 6 host binding)')
