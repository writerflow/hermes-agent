"""Host tests on the pin image. They need the image built on this host (sda1 room), the run
root and the D-1 record; until then they are skipped, or fail at the host gate.
The owner and retried-budget tests drive real turns through `hti.pin.PinRun`."""
import os
import subprocess
import time

import pytest

from hti import inject, launcher, observer, owner, pin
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
def test_owner_found_in_live_container(host_gate):
    """D3-A4 on the pin: a slow API-server turn puts a managed worker in flight; its control-pipe
    holder is the owner, and that holder is not an s6 wrapper."""
    with pin.PinRun(host_gate, 'owner') as run:
        pid = run.owner_of_turn_in_flight()
        snap = owner.snapshot_container(run.docker, run.container)
        assert pid in snap and not owner._is_wrapper(snap[pid]['cmdline']), snap.get(pid)


@pytest.mark.host
def test_retried_budgets_do_not_end_submitter(host_gate):
    """A 40 s quiet owner (above 30 s and 10 s, below 180 s) leaves an in-flight Kanban submitter
    alive, confirming the "retried" marks of the budget table."""
    with pin.PinRun(host_gate, 'retried') as run:
        sub = pin.KanbanSubmitter(run.docker, run.run_id, model='hti-card-slow')
        profile = next(p for p in run.profiles if p != 'root')
        assert sub(profile), 'the Kanban card was not created'
        deadline = time.monotonic() + 300
        while not sub.in_flight():
            sub.snapshots()
            assert time.monotonic() < deadline, 'no Kanban run in flight after 300 s'
            time.sleep(5)
        before = _submitters(run)
        assert before, 'no kanban_worker_client process in the container'
        marker = run.data.parent / 'owner-stopped.json'
        quiet = inject.QuietOwner(run.docker, run.container, run.owner_pid,
                                  observer.JsonlRecord(run.record / 'outages.jsonl'), marker,
                                  ready=lambda: bool(sub.in_flight()))
        host_gate.register(quiet_owner=quiet)
        try:
            row = quiet.run(40.0)
        finally:
            host_gate.unregister(quiet_owner=quiet)
        assert row and row['duration_s'] >= 40.0, row
        assert before & _submitters(run), 'the submitter ended during a 40 s quiet owner'
        silent = [s for s in sub.snapshots() if 'Kanban owner silent' in (s.get('error') or '')
                  or any('Kanban owner silent' in line for line in s['log'])]
        assert not silent, silent


def _submitters(run):
    snap = owner.snapshot_container(run.docker, run.container)
    return {pid for pid, info in snap.items() if 'hermes_cli.kanban_worker_client' in ' '.join(info['cmdline'])}
