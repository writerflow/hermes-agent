"""worker.persist's claim and verify reads run off the owner loop: a slow SQLite read in
worker_claim_origin / worker_retry_target must not stall every other session, timer and socket
(a stalled loop drops every managed worker). A profile that retires while those reads wait must
refuse the write. Covers all three call-site modules (session_worker, session_worker_child,
session_worker_delegation). Real live child process, real psutil checks."""
import asyncio
import contextlib
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

from persistence.core.errors import AuthorityRefusal

# The blocking read asks the loop to set an event and waits for it. A loop that is blocked by
# the read itself never runs the callback, so the wait times out. No wall-clock threshold.
LOOP_TURN_TIMEOUT_S = 5.0
OPERATIONS = ['tool.x', 'child.reserve', 'delegation.x']


@contextlib.contextmanager
def _worker_process():
    import psutil
    from hermes_cli.process_identity import worker_birth
    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
    try:
        yield child.pid, worker_birth(psutil.Process(child.pid))
    finally:
        child.kill()
        child.wait(timeout=10)


class _Workers:
    """A worker lookup with no receipt or execution, at the current storage interface."""

    def claim_origin(self, *, session_id, **kwargs):
        return session_id

    def publication_target(self, *, session_id, **kwargs):
        return session_id

    def verify_claim(self, **kwargs):
        raise AuthorityRefusal('not_found')


def _connection():
    workers = _Workers()
    store = SimpleNamespace(worker_executions=workers, aio=SimpleNamespace(worker_executions=workers))
    authority = SimpleNamespace(profile_id='p', persistence=store, epoch=1, retired=False,
                                authorize=lambda *args: None, _require_admission_open=lambda: None)
    return SimpleNamespace(authority=authority,
                           actor=SimpleNamespace(profile_id='p', capabilities=frozenset({'worker:adopt'}),
                                                 subject='s'))


def _params(pid, birth, operation):
    return dict(profile_id='p', session_id='s', execution_id='e', generation=1, pid=pid,
                birth=birth, secret='x' * 32, epoch=1, sequence=1, operation=operation, payload={})


@pytest.mark.platforms("linux")
@pytest.mark.parametrize('operation', OPERATIONS)
@pytest.mark.parametrize('slow', ['claim_origin', 'publication_target'])
def test_worker_persist_reads_never_block_the_loop(monkeypatch, slow, operation):
    from gateway import session_worker

    turns, loop_holder = [], []

    def blocking(real):
        def read(**params):
            turned = threading.Event()
            loop_holder[0].call_soon_threadsafe(turned.set)  # runs only if the loop is free
            turns.append(turned.wait(LOOP_TURN_TIMEOUT_S))
            return real(**params)
        return read
    connection = _connection()
    workers = connection.authority.persistence.worker_executions
    monkeypatch.setattr(workers, slow, blocking(getattr(workers, slow)))

    async def scenario(pid, birth):
        loop_holder.append(asyncio.get_running_loop())
        with pytest.raises(AuthorityRefusal, match='not_found'):
            await session_worker.worker_request(connection, None, _params(pid, birth, operation),
                                                operation='persist')

    with _worker_process() as (pid, birth):
        asyncio.run(scenario(pid, birth))
    assert turns, 'the slow read never ran; the test proves nothing'
    assert turns == [True], f'{slow} ({operation}) stalled the event loop'


def _spy_writes(monkeypatch, workers, writes):
    """Every write entry point of the three call sites records instead of writing."""
    from gateway import session_worker_child, session_worker_delegation

    def record(name):
        def write(*args, **kwargs):
            writes.append(name)
            return {}
        return write

    for name in ('persist_operation', 'reserve_child', 'adopt', 'register'):
        monkeypatch.setattr(workers, name, record(name), raising=False)
    monkeypatch.setattr(session_worker_delegation, 'persist_worker_delegation', record('delegation'))
    monkeypatch.setattr(session_worker_child, 'delegation_limits', lambda *args: (0, 0))


@pytest.mark.platforms("linux")
@pytest.mark.parametrize('operation', ['tool.x', 'child.reserve', 'delegation.x', 'adopt', 'register'])
def test_worker_persist_refuses_write_when_profile_retires_during_reads(monkeypatch, operation):
    from gateway import session_worker

    connection = _connection()
    writes = []
    workers = connection.authority.persistence.worker_executions
    _spy_writes(monkeypatch, workers, writes)

    def retiring_read(**params):
        connection.authority.retired = True  # retirement completes while the claim read waits
        return params['session_id']
    monkeypatch.setattr(workers, 'claim_origin', retiring_read)
    monkeypatch.setattr(session_worker, '_verify', lambda *args: None)  # the verify read passes

    async def scenario(pid, birth):
        params = _params(pid, birth, operation)
        verb = 'persist'
        if operation in ('adopt', 'register'):
            verb = operation
            params = {key: value for key, value in params.items()
                      if key not in ('epoch', 'sequence', 'operation', 'payload')}
        if operation == 'register':
            params['kind'] = 'compute'
        with pytest.raises(AuthorityRefusal, match='runtime_retired'):
            await session_worker.worker_request(connection, None, params, operation=verb)

    with _worker_process() as (pid, birth):
        asyncio.run(scenario(pid, birth))
    assert writes == [], f'a write went out after the profile retired: {writes}'
